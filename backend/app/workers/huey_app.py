"""Huey delivery adapter; queue messages never decide processing state."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.workers.dispatcher import ProcessingDelivery, PublicationReservation


class PostgresHueyDeliveryAdapter(ProcessingDelivery):
    """Adapt a configured PostgresHuey task to durable publication reservations.

    ``task`` is a Huey task wrapper exposing ``.s`` and ``huey`` exposes
    ``enqueue``.  Keeping those two dependencies injected makes the adapter
    testable and prevents it from owning any in-memory workflow state.
    """

    def __init__(self, huey: Any, task: Any) -> None:
        self._huey = huey
        self._task = task

    def publish(self, reservation: PublicationReservation) -> None:
        self._huey.enqueue(
            self._task.s(
                str(reservation.invoice_id),
                str(reservation.processing_intent_id),
                str(reservation.publication_token),
            )
        )


class CallableDeliveryAdapter(ProcessingDelivery):
    """Small deterministic delivery adapter for local tests and composition."""

    def __init__(self, callback: Callable[[PublicationReservation], None]) -> None:
        self._callback = callback

    def publish(self, reservation: PublicationReservation) -> None:
        self._callback(reservation)


class ProcessingEntrypoint(Protocol):
    def process(self, run_id: UUID) -> object: ...


def register_processing_consumer(huey: Any, engine: Engine, pipeline: ProcessingEntrypoint) -> Any:
    """Register a wake-up task; durable claim and result fences remain in the pipeline.

    A known publication may be delivered late, even after a retry is due.  It
    may wake that intent again; the processing run's current state decides if
    there is work, not the publication's state or generation.
    """
    @huey.task(name="invoiceflow_process_invoice", retries=0)
    def consume(invoice_id: str, processing_intent_id: str, publication_token: str) -> None:
        if not all(isinstance(value, str) for value in (invoice_id, processing_intent_id, publication_token)):
            return
        try:
            invoice, intent, token = (UUID(value) for value in (invoice_id, processing_intent_id, publication_token))
        except ValueError:
            return
        with engine.connect() as connection:
            run_id = connection.execute(sa.text("""
                SELECT run.id FROM processing_run AS run
                JOIN queue_publication AS publication
                  ON publication.invoice_id = run.invoice_id
                 AND publication.processing_intent_id = run.processing_intent_id
                WHERE run.invoice_id = :invoice_id
                  AND run.processing_intent_id = :intent_id
                  AND publication.publication_token = :token
            """), {"invoice_id": invoice, "intent_id": intent, "token": token}).scalar_one_or_none()
        if run_id is not None:
            pipeline.process(run_id)

    return consume
