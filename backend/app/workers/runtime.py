"""Controlled worker lifecycle for a PostgreSQL-authoritative processing queue."""

from __future__ import annotations

from collections.abc import Callable
import logging
from math import floor
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.documents.local_volume import StorageUnavailable
from app.persistence.repositories.effects import EffectAdapterMode
from app.workers.dispatcher import dispatch_due
from app.workers.effect_dispatcher import dispatch_due_effects, reap_expired_effect_claims
from app.workers.effect_task import EffectWriter, register_effect_consumer
from app.workers.heartbeat import record_worker_heartbeat
from app.workers.huey_app import PostgresHueyDeliveryAdapter, ProcessingEntrypoint, register_processing_consumer
from app.workers.recovery import reap_expired_processing_attempts, recover_startup


logger = logging.getLogger(__name__)


def _run_periodic(stop: Event, action: Callable[[], object], interval: float) -> None:
    deadline = monotonic() + interval
    while not stop.wait(max(0.0, deadline - monotonic())):
        if stop.is_set():
            return
        if monotonic() < deadline:
            continue
        action()
        # Keep the nominal start-to-start schedule; skip slots that have
        # already elapsed instead of running back-to-back catch-up actions.
        elapsed_slots = max(1, floor((monotonic() - deadline) / interval) + 1)
        deadline += elapsed_slots * interval


class WorkerRuntime:
    """Own a consumer and maintenance threads until the caller requests stop.

    The caller provides an already-configured nonblocking PostgresHuey instance;
    this lifecycle closes its per-thread storage connections, not the engine.
    """

    def __init__(self, engine: Engine, huey: Any, pipeline: ProcessingEntrypoint, *,
                 scan_seconds: float = 2, heartbeat_seconds: float = 15,
                 batch_size: int = 100, unclaimed_republish_seconds: int = 30,
                 poll_seconds: float = 0.1,
                 artifact_cleanup: Callable[[], int] | None = None,
                 deletion_cleanup: Callable[[], None] | None = None,
                 effect_huey: Any | None = None,
                 effect_writer: EffectWriter | None = None,
                 effect_mode: EffectAdapterMode = 'mock',
                 effect_recovery: Callable[[], int] | None = None,
                 sheets_verification: Callable[[], None] | None = None) -> None:
        if not 0 < scan_seconds <= 2 or not 0 < heartbeat_seconds <= 15 or not 1 <= batch_size <= 100:
            raise ValueError('invalid worker timing or batch bounds')
        if unclaimed_republish_seconds < 1 or poll_seconds <= 0:
            raise ValueError('invalid republish or polling interval')
        if (effect_huey is None) != (effect_writer is None):
            raise ValueError('Sheets effects require a queue and a writer')
        if effect_huey is not None and effect_huey.name == huey.name:
            raise ValueError('processing and Sheets effects require distinct queues')
        self._start_lock = Lock()
        self._started = False
        self.worker_id: UUID = uuid4()
        self._engine = engine
        self._huey = huey
        self._pipeline = pipeline
        self._scan_seconds = scan_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._batch_size = batch_size
        self._republish_seconds = unclaimed_republish_seconds
        self._poll_seconds = poll_seconds
        self._artifact_cleanup = artifact_cleanup
        self._deletion_cleanup = deletion_cleanup
        self._effect_huey = effect_huey
        self._effect_writer = effect_writer
        self._effect_mode: EffectAdapterMode = effect_mode
        self._effect_recovery = effect_recovery
        self._sheets_verification = sheets_verification

    def _consume(self, huey: Any, stop: Event) -> None:
        while not stop.is_set():
            queued = huey.dequeue()
            if queued is None:
                stop.wait(self._poll_seconds)
            else:
                huey.execute(queued)

    def _clean_artifacts(self) -> None:
        if self._artifact_cleanup is None:
            return
        try:
            self._artifact_cleanup()
        except StorageUnavailable:
            logger.warning("Artifact cleanup will retry after storage becomes available")
        except (sa.exc.DBAPIError, sa.exc.TimeoutError):
            logger.warning("Artifact cleanup will retry after its database becomes available")

    def _retire_heartbeat(self) -> None:
        """Remove only this worker's ephemeral row, if startup created it."""
        with self._engine.begin() as connection:
            present = connection.execute(sa.text(
                "SELECT 1 FROM worker_heartbeat WHERE worker_id=:id AND worker_role='processing'"
            ), {"id": self.worker_id}).scalar_one_or_none()
            if present is not None:
                connection.execute(sa.text(
                    "DELETE FROM worker_heartbeat WHERE worker_id=:id AND worker_role='processing'"
                ), {"id": self.worker_id})

    def run(self, stop: Event, *, ready: Event) -> None:
        with self._start_lock:
            if self._started:
                raise RuntimeError('worker runtime is single-use')
            self._started = True
        ready.clear()
        errors: SimpleQueue[BaseException] = SimpleQueue()
        cleanup_errors: list[BaseException] = []
        maintenance: list[Thread] = []
        startup_entered = False
        primary: BaseException | None = None
        try:
            if not stop.is_set():
                task = register_processing_consumer(self._huey, self._engine, self._pipeline)
                delivery = PostgresHueyDeliveryAdapter(self._huey, task)
                startup_entered = True
                recover_startup(self._engine, delivery, worker_id=self.worker_id,
                                unclaimed_republish_seconds=self._republish_seconds,
                                batch_size=self._batch_size)
                if not stop.is_set():
                    self._clean_artifacts()

                    def supervise(action, interval: float | None = None, *, owns_huey_connection: bool = False) -> None:
                        try:
                            if interval is None:
                                action()
                            else:
                                _run_periodic(stop, action, interval)
                        except BaseException as error:
                            errors.put(error)
                            stop.set()
                        finally:
                            ready.clear()
                            if owns_huey_connection:
                                try:
                                    self._huey.storage.close()
                                except BaseException as error:
                                    errors.put(error)
                                    stop.set()

                    def scan() -> None:
                        with self._engine.begin() as connection:
                            reap_expired_processing_attempts(connection, batch_size=self._batch_size)
                        dispatch_due(self._engine, delivery, unclaimed_republish_seconds=self._republish_seconds,
                                     batch_size=self._batch_size)

                    def heartbeat() -> None:
                        with self._engine.begin() as connection:
                            record_worker_heartbeat(connection, self.worker_id, worker_role='processing')

                    maintenance = [
                        Thread(target=supervise, args=(scan, self._scan_seconds),
                               kwargs={'owns_huey_connection': True}, name='invoiceflow-worker-dispatch'),
                        Thread(target=supervise, args=(heartbeat, self._heartbeat_seconds),
                               name='invoiceflow-worker-heartbeat'),
                    ]
                    if self._artifact_cleanup is not None:
                        maintenance.append(Thread(
                            target=supervise,
                            args=(self._clean_artifacts, self._heartbeat_seconds),
                            name='invoiceflow-worker-artifact-cleanup',
                        ))
                    if self._deletion_cleanup is not None:
                        maintenance.append(Thread(
                            target=supervise,
                            args=(self._deletion_cleanup, self._scan_seconds),
                            name='invoiceflow-worker-deletion',
                        ))
                    if self._effect_huey is not None:
                        effect_queue = self._effect_huey
                        assert self._effect_writer is not None
                        effect_task = register_effect_consumer(
                            effect_queue, self._engine, self._effect_writer, mode=self._effect_mode,
                        )

                        def maintain_effects() -> None:
                            reap_expired_effect_claims(self._engine, batch_size=self._batch_size)
                            dispatch_due_effects(
                                self._engine, effect_queue, effect_task,
                                batch_size=self._batch_size, mode=self._effect_mode,
                            )

                        maintain_effects()
                        maintenance.extend((
                            Thread(target=supervise, args=(maintain_effects, self._scan_seconds),
                                   name='invoiceflow-worker-effect-dispatch'),
                            Thread(target=supervise, args=(lambda: self._consume(effect_queue, stop),),
                                   name='invoiceflow-worker-effect-consumer'),
                        ))
                    if (recovery := self._effect_recovery) is not None:
                        def recover_effects() -> None:
                            recovery()
                            _run_periodic(stop, recovery, self._scan_seconds)

                        maintenance.append(Thread(
                            target=supervise, args=(recover_effects,),
                            name='invoiceflow-worker-effect-recovery',
                        ))
                    if (verification := self._sheets_verification) is not None:
                        def verify_sheets() -> None:
                            if not stop.is_set():
                                verification()
                                _run_periodic(stop, verification, self._scan_seconds)

                        maintenance.append(Thread(
                            target=supervise, args=(verify_sheets,),
                            name='invoiceflow-worker-sheets-verification',
                        ))
                    for thread in maintenance:
                        thread.start()
                    ready.set()
                    if stop.is_set():
                        ready.clear()
                    self._consume(self._huey, stop)
        except BaseException as error:
            primary = error
        finally:
            ready.clear()
            stop.set()
            for thread in maintenance:
                if thread.ident is not None:
                    try:
                        thread.join()
                    except BaseException as error:
                        cleanup_errors.append(error)
            if startup_entered and all(not thread.is_alive() for thread in maintenance):
                try:
                    self._retire_heartbeat()
                except BaseException as error:
                    cleanup_errors.append(error)
            elif startup_entered:
                cleanup_errors.append(RuntimeError('worker threads still active; heartbeat retained'))
            try:
                self._huey.storage.close()
            except BaseException as error:
                cleanup_errors.append(error)
            if self._effect_huey is not None:
                try:
                    self._effect_huey.storage.close()
                except BaseException as error:
                    cleanup_errors.append(error)
        while True:
            try:
                error = errors.get_nowait()
            except Empty:
                break
            if primary is None:
                primary = error
            else:
                cleanup_errors.append(error)
        if primary is None and cleanup_errors:
            primary = cleanup_errors.pop(0)
        if primary is not None:
            for error in cleanup_errors:
                primary.add_note(f'worker cleanup failed: {type(error).__name__}')
            raise primary
