"""Lifecycle tests with an isolated real PostgreSQL-backed Huey queue."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa
from huey import PostgresHuey

from api.review_fixtures import seed_review_invoice
from app.application.integration_config import SheetsConfigurationChange, SheetsConfigurationService
from app.application.process_invoice import ProcessingPipeline
from app.documents.conversion import ConvertedDocument
from app.documents.local_volume import StorageUnavailable
from app.domain.effects import SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture
from app.workers.runtime import WorkerRuntime
from app.workers.sheets_verification_task import CredentialedVerificationResult, process_due_sheets_verifications
from isolated_postgres import require_test_database_url, sqlalchemy_url

DATABASE_URL = require_test_database_url()
ENGINE = sa.create_engine(sqlalchemy_url(DATABASE_URL))
BACKEND_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope='module', autouse=True)
def database() -> None:
    env = os.environ.copy()
    env['DATABASE_URL'] = DATABASE_URL
    subprocess.run([sys.executable, '-m', 'alembic', '-c', str(BACKEND_ROOT / 'alembic.ini'), 'upgrade', 'head'], cwd=BACKEND_ROOT, env=env, check=True, timeout=60)


@pytest.fixture(autouse=True)
def clean(database: None) -> None:
    with ENGINE.begin() as connection:
        connection.exec_driver_sql('TRUNCATE workspace CASCADE')
        connection.execute(sa.text('DELETE FROM worker_heartbeat'))


def seed() -> dict[str, object]:
    ids = {name: uuid4() for name in ('workspace','invoice','asset','intent','run')}
    with ENGINE.begin() as connection:
        connection.execute(sa.text('INSERT INTO workspace (id,slug) VALUES (:id,:slug)'), {'id':ids['workspace'],'slug':f"runtime-{ids['workspace']}"})
        connection.execute(sa.text('INSERT INTO invoice (id,workspace_id) VALUES (:invoice,:workspace)'), ids)
        connection.execute(sa.text("INSERT INTO document_asset (id,invoice_id,media_type,byte_size,sha256,storage_key,retention_state,validation_metadata) VALUES (:asset,:invoice,'application/pdf',10,:hash,:key,'retained','{}'::jsonb)"), ids | {'hash':'a'*64,'key':uuid4()})
        connection.execute(sa.text("INSERT INTO processing_intent (id,invoice_id,intent_kind) VALUES (:intent,:invoice,'initial')"), ids)
        connection.execute(sa.text('INSERT INTO processing_run (id,invoice_id,processing_intent_id) VALUES (:run,:invoice,:intent)'), ids)
    return ids


def wait_for(predicate, timeout: float = 6):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = predicate()
        if result:
            return result
        sleep(0.025)
    pytest.fail('timed out waiting for expected state')


def test_runtime_startup_and_continuous_dispatch_consume_real_queue_and_stop() -> None:
    initial = seed()
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline)
    stop, ready = Event(), Event()
    errors = []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5)
        def succeeded(run_id):
            with ENGINE.connect() as connection:
                return connection.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':run_id}) == 'succeeded'
        wait_for(lambda: succeeded(initial['run']))
        later = seed()
        wait_for(lambda: succeeded(later['run']))
        with ENGINE.connect() as connection:
            assert connection.scalar(sa.text('SELECT count(*) FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker.worker_id}) == 1
            assert connection.scalar(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id IN (:a,:b)'), {'a':initial['invoice'],'b':later['invoice']}) == 2
    finally:
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and not ready.is_set() and errors == []


def test_local_readiness_waits_for_startup_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    seed()
    blocked, resume = Event(), Event()
    real_recover = module.recover_startup
    def blocked_recover(engine, delivery, **kwargs):
        class BlockedDelivery:
            def publish(self, reservation):
                blocked.set()
                assert resume.wait(5)
                delivery.publish(reservation)
        return real_recover(engine, BlockedDelivery(), **kwargs)
    monkeypatch.setattr(module, 'recover_startup', blocked_recover)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline)
    stop, ready = Event(), Event()
    errors = []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert blocked.wait(5)
        assert not ready.is_set()
        resume.set()
        assert ready.wait(5)
    finally:
        resume.set()
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and not ready.is_set() and errors == []


@pytest.mark.parametrize("failure", [
    StorageUnavailable(),
    sa.exc.OperationalError("private-statement", None, RuntimeError("private-value")),
])
def test_artifact_cleanup_retries_unavailable_authority_on_the_worker_schedule(caplog, failure) -> None:
    attempted, retried = Event(), Event()

    def cleanup() -> int:
        if not attempted.is_set():
            attempted.set()
            raise failure
        retried.set()
        return 1

    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'),
                                  extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline, heartbeat_seconds=0.1, artifact_cleanup=cleanup)
    stop, ready = Event(), Event()
    thread = Thread(target=worker.run, args=(stop,), kwargs={'ready': ready})
    thread.start()
    try:
        assert ready.wait(5) and attempted.is_set()
        assert retried.wait(5) and ready.is_set()
        assert "Artifact cleanup will retry" in caplog.text
        assert "private-statement" not in caplog.text and "private-value" not in caplog.text
    finally:
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and not ready.is_set()


def test_artifact_maintenance_runs_upload_recovery_at_startup_daily_and_retries_failed_scan(monkeypatch):
    from app.workers import artifact_cleanup

    now = 100.0
    callbacks = []
    unavailable = True

    def clean_csv(_engine, _store, *, batch_size):
        callbacks.append(("csv", batch_size))
        return 1

    def clean_uploads(_engine, _store):
        callbacks.append(("uploads", None))
        if unavailable:
            raise StorageUnavailable()
        return 2

    monkeypatch.setattr(artifact_cleanup, "monotonic", lambda: now)
    monkeypatch.setattr(artifact_cleanup, "cleanup_csv_artifacts", clean_csv)
    monkeypatch.setattr(artifact_cleanup, "cleanup_upload_orphans", clean_uploads)
    maintenance = artifact_cleanup.ArtifactMaintenance(None, None, batch_size=10)
    with pytest.raises(StorageUnavailable):
        maintenance()
    unavailable = False
    assert maintenance() == 3
    now += 86_399
    assert maintenance() == 1
    now += 1
    assert maintenance() == 3
    assert callbacks == [
        ("csv", 10), ("uploads", None),
        ("csv", 10), ("uploads", None),
        ("csv", 10),
        ("csv", 10), ("uploads", None),
    ]


def test_periodic_heartbeat_continues_while_consumer_is_busy_and_stop_joins() -> None:
    initial = seed()
    in_conversion, release = Event(), Event()
    def convert(*_):
        in_conversion.set()
        assert release.wait(8)
        return ConvertedDocument('# fixture')
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=convert, extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline, scan_seconds=0.1, heartbeat_seconds=0.1)
    stop, ready = Event(), Event()
    errors = []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5) and in_conversion.wait(5)
        def heartbeat():
            with ENGINE.connect() as connection:
                return connection.scalar(sa.text('SELECT last_seen_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker.worker_id})
        initial_seen = heartbeat()
        wait_for(lambda: heartbeat() > initial_seen)
        stop.set()
        thread.join(0.1)
        assert thread.is_alive()
    finally:
        release.set()
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and not ready.is_set() and errors == []
    with ENGINE.connect() as connection:
        assert connection.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':initial['run']}) == 'succeeded'


def test_failed_startup_never_marks_local_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    def fail(*args, **kwargs):
        raise RuntimeError('startup failed')
    monkeypatch.setattr(module, 'recover_startup', fail)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    worker = WorkerRuntime(ENGINE, huey, object())
    stop, ready = Event(), Event()
    with pytest.raises(RuntimeError, match='startup failed'):
        worker.run(stop, ready=ready)
    assert stop.is_set() and not ready.is_set()


def test_slow_periodic_dispatch_does_not_block_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    entered, resume = Event(), Event()
    actual_dispatch = module.dispatch_due
    def slow_dispatch(*args, **kwargs):
        entered.set()
        assert resume.wait(8)
        return actual_dispatch(*args, **kwargs)
    monkeypatch.setattr(module, 'dispatch_due', slow_dispatch)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline, scan_seconds=0.1, heartbeat_seconds=0.1)
    stop, ready = Event(), Event()
    errors = []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5) and entered.wait(5)
        def heartbeat():
            with ENGINE.connect() as connection:
                return connection.scalar(sa.text('SELECT last_seen_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker.worker_id})
        previous = heartbeat()
        wait_for(lambda: heartbeat() > previous)
    finally:
        resume.set()
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and errors == []


def test_failed_maintenance_stops_and_propagates_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    def fail(*args, **kwargs):
        raise RuntimeError('periodic dispatch failed')
    monkeypatch.setattr(module, 'dispatch_due', fail)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline, scan_seconds=0.1)
    stop, ready = Event(), Event()
    with pytest.raises(RuntimeError, match='periodic dispatch failed'):
        worker.run(stop, ready=ready)
    assert stop.is_set() and not ready.is_set()
    with pytest.raises(RuntimeError, match='single-use'):
        worker.run(Event(), ready=Event())


def test_startup_reaps_expired_claim_before_reporting_ready() -> None:
    from datetime import timedelta
    from app.workers.claims import claim_processing_run
    ids = seed()
    with ENGINE.begin() as connection:
        old = connection.scalar(sa.text('SELECT clock_timestamp()')) - timedelta(seconds=600)
        connection.execute(sa.text('UPDATE processing_run SET created_at=:old,updated_at=:old WHERE id=:id'), {'old':old, 'id':ids['run']})
        claim = claim_processing_run(connection, ids['run'], now=old)
        assert claim is not None
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: pytest.fail('expired attempt must not convert'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline)
    stop, ready, errors = Event(), Event(), []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5)
        with ENGINE.connect() as connection:
            assert connection.execute(sa.text('SELECT state,current_attempt_token FROM processing_run WHERE id=:id'), {'id':ids['run']}).one() == ('failed_permanent', None)
            assert connection.scalar(sa.text('SELECT state FROM processing_attempt WHERE processing_run_id=:id'), {'id':ids['run']}) == 'stale'
            assert connection.scalar(sa.text("SELECT count(*) FROM audit_event WHERE run_id=:id AND action='processing.recovered'"), {'id':ids['run']}) == 1
    finally:
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and errors == []


def test_clean_stop_retires_only_this_worker_after_threads_end() -> None:
    from app.workers.heartbeat import record_worker_heartbeat
    other = uuid4()
    with ENGINE.begin() as connection:
        record_worker_heartbeat(connection, other, worker_role='processing')
        before = connection.execute(sa.text('SELECT last_seen_at,lease_expires_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':other}).one()
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline, heartbeat_seconds=0.1)
    stop, ready, errors = Event(), Event(), []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5)
    finally:
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and errors == []
    sleep(0.25)
    with ENGINE.connect() as connection:
        assert connection.scalar(sa.text('SELECT count(*) FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker.worker_id}) == 0
        after = connection.execute(sa.text('SELECT last_seen_at,lease_expires_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':other}).one()
    assert after == before


def test_cleanup_error_does_not_mask_original_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    def fail(*args, **kwargs):
        raise RuntimeError('startup primary')
    def fail_retire(*args, **kwargs):
        raise RuntimeError('retirement cleanup')
    monkeypatch.setattr(module, 'recover_startup', fail)
    monkeypatch.setattr(WorkerRuntime, '_retire_heartbeat', fail_retire)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    worker = WorkerRuntime(ENGINE, huey, object())
    with pytest.raises(RuntimeError, match='startup primary') as caught:
        worker.run(Event(), ready=Event())
    assert 'worker cleanup failed: RuntimeError' in caught.value.__notes__


def test_cleanup_error_surfaces_after_clean_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_retire(*args, **kwargs):
        raise RuntimeError('retirement cleanup')
    monkeypatch.setattr(WorkerRuntime, '_retire_heartbeat', fail_retire)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    worker = WorkerRuntime(ENGINE, huey, pipeline)
    stop, ready, errors = Event(), Event(), []
    def run():
        try:
            worker.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5)
    finally:
        stop.set()
        thread.join(8)
    assert not thread.is_alive() and len(errors) == 1 and str(errors[0]) == 'retirement cleanup'


def test_startup_failure_before_heartbeat_does_not_delete_any_row(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    def fail(*args, **kwargs):
        raise RuntimeError('before heartbeat')
    monkeypatch.setattr(module, 'recover_startup', fail)
    statements = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    sa.event.listen(ENGINE, 'before_cursor_execute', capture)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        worker = WorkerRuntime(ENGINE, huey, object())
        with pytest.raises(RuntimeError, match='before heartbeat'):
            worker.run(Event(), ready=Event())
    finally:
        sa.event.remove(ENGINE, 'before_cursor_execute', capture)
    assert not any('DELETE FROM worker_heartbeat' in statement for statement in statements)


def test_close_error_does_not_mask_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    def fail(*args, **kwargs):
        raise RuntimeError('startup primary')
    monkeypatch.setattr(module, 'recover_startup', fail)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    original_close = huey.storage.close
    def fail_close():
        raise RuntimeError('close cleanup')
    monkeypatch.setattr(huey.storage, 'close', fail_close)
    worker = WorkerRuntime(ENGINE, huey, object())
    try:
        with pytest.raises(RuntimeError, match='startup primary') as caught:
            worker.run(Event(), ready=Event())
        assert 'worker cleanup failed: RuntimeError' in caught.value.__notes__
    finally:
        original_close()


def test_secondary_cleanup_note_never_contains_sensitive_details(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    marker = 'private-test-marker-4c31f'
    def fail_startup(*args, **kwargs):
        raise ValueError('startup primary')
    def fail_retirement(*args, **kwargs):
        raise RuntimeError(f'database text {marker}')
    monkeypatch.setattr(module, 'recover_startup', fail_startup)
    monkeypatch.setattr(WorkerRuntime, '_retire_heartbeat', fail_retirement)
    huey = PostgresHuey(f'runtime-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    worker = WorkerRuntime(ENGINE, huey, object())
    with pytest.raises(ValueError, match='startup primary') as caught:
        worker.run(Event(), ready=Event())
    assert caught.value.__notes__
    assert all(marker not in note for note in caught.value.__notes__)


@pytest.mark.parametrize('interval', [2.0, 15.0])
def test_periodic_cadence_uses_planned_start_times(monkeypatch: pytest.MonkeyPatch, interval: float) -> None:
    import app.workers.runtime as module
    clock = [0.0]
    starts = []
    class FakeStop:
        stopped = False
        def wait(self, seconds):
            assert seconds >= 0
            clock[0] += seconds
            return self.stopped
        def is_set(self):
            return self.stopped
        def set(self):
            self.stopped = True
    stop = FakeStop()
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0], raising=False)
    def action():
        starts.append(clock[0])
        clock[0] += interval * 0.4
        if len(starts) == 3:
            stop.set()
    module._run_periodic(stop, action, interval)
    assert starts == [interval, 2 * interval, 3 * interval]


def test_periodic_cadence_skips_missed_slots_and_honors_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    clock = [0.0]
    starts = []
    class FakeStop:
        stopped = False
        def wait(self, seconds):
            assert seconds >= 0
            clock[0] += seconds
            return self.stopped
        def is_set(self):
            return self.stopped
        def set(self):
            self.stopped = True
    stop = FakeStop()
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0], raising=False)
    def action():
        starts.append(clock[0])
        clock[0] += 5.3 if len(starts) == 1 else 0.1
        if len(starts) == 3:
            stop.set()
    module._run_periodic(stop, action, 2.0)
    assert starts == [2.0, 8.0, 10.0]
    stop = FakeStop()
    stop.set()
    module._run_periodic(stop, lambda: pytest.fail('stop must prevent action'), 2.0)


def test_periodic_cadence_skips_slot_equal_to_action_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.runtime as module
    clock = [0.0]
    starts = []
    class FakeStop:
        stopped = False
        def wait(self, seconds):
            clock[0] += seconds
            return self.stopped
        def is_set(self):
            return self.stopped
        def set(self):
            self.stopped = True
    stop = FakeStop()
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    def action():
        starts.append(clock[0])
        if len(starts) == 1:
            clock[0] += 2.0
        else:
            stop.set()
    module._run_periodic(stop, action, 2.0)
    assert starts == [2.0, 6.0]


@pytest.mark.parametrize(("verifier_result", "fault_checks", "state", "failure"), [
    (CredentialedVerificationResult(failure_category="AUTHENTICATION"), None, "failed", "AUTHENTICATION"),
    (CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS), None, "failed", "AMBIGUOUS"),
    (CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS), SHEETS_FAULT_CHECKS, "verified", None),
])
def test_verification_thread_drains_only_inflight_scan_on_stop(verifier_result, fault_checks, state, failure) -> None:
    service = SheetsConfigurationService(ENGINE)
    mapping = {key: key for key in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )}

    def request():
        actor, _, _, workspace, _ = seed_review_invoice(ENGINE)
        service.save(actor_id=actor, idempotency_key=str(uuid4()), change=SheetsConfigurationChange(
            0, "live", True, {"spreadsheet_id": "synthetic-book", "worksheet_id": "0"}, mapping,
        ))
        pending = service.request_verification(actor_id=actor, idempotency_key=str(uuid4()), configuration_version=1)
        assert pending["state"] == "live_verification_pending"
        return workspace

    first, second = request(), request()
    entered, release, stop, ready = Event(), Event(), Event(), Event()
    seen = []

    def verify(grant):
        seen.append(grant.workspace_id)
        entered.set()
        assert release.wait(5)
        return verifier_result

    def scan():
        process_due_sheets_verifications(ENGINE, verifier=verify, deterministic_fault_checks=fault_checks, batch_size=1)

    huey = PostgresHuey(f"runtime-{uuid4().hex}", dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    runtime = WorkerRuntime(ENGINE, huey, object(), scan_seconds=0.1, heartbeat_seconds=0.1,
                            sheets_verification=scan)
    errors = []

    def run():
        try:
            runtime.run(stop, ready=ready)
        except BaseException as error:
            errors.append(error)

    def heartbeat():
        with ENGINE.connect() as connection:
            return connection.scalar(sa.text("SELECT last_seen_at FROM worker_heartbeat WHERE worker_id=:id"),
                                     {"id": runtime.worker_id})

    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5) and entered.wait(5)
        previous = heartbeat()
        wait_for(lambda: heartbeat() > previous)
        stop.set()
        thread.join(0.1)
        assert thread.is_alive()
    finally:
        stop.set()
        release.set()
        thread.join(8)
    assert not thread.is_alive() and not ready.is_set() and errors == []
    assert seen == [first]
    result = service.get(first).body["verification"]
    assert result["state"] == state and result["failure_category"] == failure
    assert (result["verified_at"] is not None) == (state == "verified")
    assert service.get(second).body["verification"]["state"] == "live_verification_pending"
