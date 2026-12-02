"""PostgreSQL clock authority for processing claims, completion and recovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from app.application.process_invoice import ProcessingPipeline
from app.core.config import Settings
from app.documents.conversion import ConvertedDocument
from app.domain.routing import ReviewRoute, RoutingDecision
from app.domain.validation import FindingSeverity, ValidationFinding, ValidationResult
from app.persistence.models.core import document_asset, extraction_revision, invoice, workspace
from app.persistence.models.processing import processing_attempt, processing_intent, processing_run
from app.persistence.models.review import audit_event, field_evidence, review_decision, validation_finding
from app.persistence.repositories.processing import claim_processing_context, publish_candidate, publish_failure
from app.workers.claims import CompletionResult, claim_processing_run, complete_processing_attempt
from app.workers.heartbeat import heartbeat_attempt
from app.workers.huey_app import CallableDeliveryAdapter
from app.workers.recovery import recover_startup, reap_expired_processing_attempts
from isolated_postgres import require_test_database_url, sqlalchemy_url


@pytest.fixture(scope="module")
def engine():
    database_url = require_test_database_url()
    backend_root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(backend_root / "alembic.ini"), "upgrade", "head"],
        cwd=backend_root,
        env=os.environ | {"DATABASE_URL": database_url},
        check=True,
        timeout=60,
    )
    value = sa.create_engine(sqlalchemy_url(database_url))
    yield value
    value.dispose()


@pytest.fixture
def run_id(engine) -> UUID:
    """Recovery scans all runs, so each test starts with a single committed run."""
    workspace_id, invoice_id, asset_id, intent_id, run_id = (uuid4() for _ in range(5))
    with engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE workspace CASCADE")
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=f"clock-{workspace_id}"))
        connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id))
        connection.execute(
            sa.insert(document_asset).values(
                id=asset_id, invoice_id=invoice_id, media_type="application/pdf",
                byte_size=10, sha256="a" * 64, storage_key=uuid4(),
                retention_state="retained", validation_metadata={},
            )
        )
        connection.execute(
            sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial")
        )
        connection.execute(
            sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id)
        )
    return run_id


def _offset_application_clock(monkeypatch, seconds: int) -> None:
    class OffsetDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=seconds)

    for name, module in tuple(sys.modules.items()):
        if name.startswith("app.") and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", OffsetDatetime)


def _database_time(connection) -> datetime:
    return connection.exec_driver_sql("SELECT clock_timestamp()").scalar_one()


def _run(connection, run_id):
    return connection.execute(sa.select(processing_run).where(processing_run.c.id == run_id)).one()


def _attempt(connection, run_id):
    return connection.execute(
        sa.select(processing_attempt).where(processing_attempt.c.processing_run_id == run_id)
    ).one()


@pytest.mark.parametrize("offset", [-60, 60])
def test_claim_uses_database_time_for_timestamps_and_intervals(engine, run_id, monkeypatch, offset):
    _offset_application_clock(monkeypatch, offset)
    with engine.begin() as connection:
        before = _database_time(connection)
        context = claim_processing_context(connection, run_id)
        after = _database_time(connection)
        assert context is not None
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == "claimed"
        assert run.current_attempt_token == attempt.attempt_token == context.claim.attempt_token
        assert before <= attempt.claimed_at <= after
        assert run.updated_at == attempt.claimed_at
        assert run.lease_expires_at == attempt.lease_expires_at == attempt.claimed_at + timedelta(seconds=480)
        assert run.attempt_deadline_at == attempt.attempt_deadline_at == attempt.claimed_at + timedelta(seconds=420)


def test_conversion_failure_persists_with_slow_application_clock(engine, run_id, monkeypatch):
    class NeverExtract:
        async def extract(self, _request):
            pytest.fail("empty conversion reached extraction")

    _offset_application_clock(monkeypatch, -60)
    pipeline = ProcessingPipeline(engine, convert=lambda *_: ConvertedDocument(""), extractor=NeverExtract())
    assert pipeline.process(run_id).disposition == "failed_permanent"
    with engine.connect() as connection:
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == "failed_permanent"
        assert run.created_at <= attempt.claimed_at <= run.finished_at == attempt.finished_at == run.updated_at


@pytest.mark.parametrize("offset", [-60, 600])
def test_retry_write_and_claim_share_database_time(engine, run_id, monkeypatch, offset):
    _offset_application_clock(monkeypatch, offset)
    with engine.begin() as connection:
        context = claim_processing_context(connection, run_id)
        assert context is not None
    with engine.begin() as connection:
        before = _database_time(connection)
        assert publish_failure(
            connection, context=context, retryable=True, failure_category="TIMEOUT"
        ) == "retry_wait"
        after = _database_time(connection)
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert before <= attempt.finished_at <= after
        assert run.state == attempt.state == "retry_wait"
        assert run.updated_at == attempt.finished_at
        assert timedelta(seconds=2) <= run.next_attempt_at - attempt.finished_at <= timedelta(seconds=3.1)
        assert claim_processing_context(connection, run_id) is None
        retry = claim_processing_context(connection, run_id, now=run.next_attempt_at)
        assert retry is not None
        assert retry.claim.attempt_no == context.claim.attempt_no + 1


@pytest.mark.parametrize("success", [True, False], ids=["candidate", "failure"])
def test_publication_rolled_back_if_persistence_crosses_attempt_deadline(engine, run_id, success):
    with engine.begin() as connection:
        # Keep the production 420 second interval, with only a few seconds left.
        claimed_at = _database_time(connection) - timedelta(seconds=416)
        connection.execute(
            sa.update(processing_run).where(processing_run.c.id == run_id)
            .values(created_at=claimed_at, updated_at=claimed_at)
        )
        context = claim_processing_context(connection, run_id, now=claimed_at)
        assert context is not None
        invoice_before = _invoice(connection, context.claim.invoice_id)

    deadline = context.claim.attempt_deadline_at
    writer_pid: Queue[int] = Queue()

    def publish():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            writer_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            if success:
                return _publish_test_candidate(connection, context).disposition
            return publish_failure(
                connection, context=context, retryable=True, failure_category="TIMEOUT"
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as blocker:
            blocker.exec_driver_sql("LOCK TABLE audit_event IN SHARE MODE")
            publishing = pool.submit(publish)
            pid = writer_pid.get(timeout=5)
            assert _wait_for_postgres_lock(blocker, pid) < deadline
            blocker.execute(
                sa.text("SELECT pg_sleep_until(:resume_at)"),
                {"resume_at": deadline + timedelta(milliseconds=30)},
            )
            assert _database_time(blocker) > deadline
        disposition = publishing.result(timeout=10)

    assert disposition == "stale"
    with engine.connect() as connection:
        assert _invoice(connection, context.claim.invoice_id) == invoice_before
        for table in (extraction_revision, field_evidence, validation_finding, review_decision, audit_event):
            assert connection.scalar(
                sa.select(sa.func.count()).select_from(table).where(table.c.invoice_id == context.claim.invoice_id)
            ) == 0, table.name
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == "stale"
        assert attempt.attempt_token == context.claim.attempt_token
        assert run.current_attempt_token is run.next_attempt_at is None
        assert run.lease_expires_at is run.attempt_deadline_at is None
        assert deadline < run.finished_at == attempt.finished_at == run.updated_at


@pytest.mark.parametrize("success", [True, False], ids=["candidate", "failure"])
def test_publication_preserves_explicit_attempt_deadline_boundary(engine, run_id, success):
    with engine.begin() as connection:
        context = claim_processing_context(connection, run_id)
        assert context is not None
    deadline = context.claim.attempt_deadline_at
    with engine.begin() as connection:
        if success:
            result = _publish_test_candidate(connection, context, now=deadline)
            assert result.disposition == "published"
            assert _invoice(connection, context.claim.invoice_id).current_revision_id == result.revision_id
            expected_state = "succeeded"
        else:
            assert publish_failure(
                connection, context=context, retryable=True, failure_category="TIMEOUT", now=deadline
            ) == "failed_permanent"
            expected_state = "failed_permanent"
    with engine.connect() as connection:
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == expected_state
        assert run.finished_at == attempt.finished_at == run.updated_at == deadline
        assert run.next_attempt_at is None


def _publish_test_candidate(connection, context, *, now=None):
    return publish_candidate(
        connection,
        context=context,
        fields={"vendor_name": "ACME", "invoice_number": "INV-7"},
        evidence={"vendor_name": {"text": "ACME"}},
        validation=ValidationResult(
            (ValidationFinding("test_warning", FindingSeverity.WARNING, False, "fixture"),),
            required_evidence_complete=True,
        ),
        routing=RoutingDecision(ReviewRoute.APPROVED_AUTO, (), "safe-fake-v1"),
        now=now,
    )


def _invoice(connection, invoice_id):
    return connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).one()


def _wait_for_postgres_lock(observer, pid: int) -> datetime:
    wait_limit = monotonic() + 5
    blocking_pids = sa.text("SELECT pg_blocking_pids(:pid)")
    while not observer.scalar(blocking_pids, {"pid": pid}):
        assert monotonic() < wait_limit, "writer never waited for a PostgreSQL lock"
        sleep(0.01)
    return _database_time(observer)


def _startup(engine, **kwargs):
    return recover_startup(
        engine, CallableDeliveryAdapter(lambda _: None), worker_id=uuid4(),
        unclaimed_republish_seconds=Settings().unclaimed_republish_seconds, **kwargs,
    )


def _assert_recovery(engine, run_id, token, *, recovery_time=None):
    with engine.connect() as connection:
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert attempt.attempt_token == token
        if recovery_time is None:
            assert run.state == attempt.state == "claimed"
            assert run.current_attempt_token == token
            assert run.next_attempt_at is None
            assert attempt.finished_at is None
        else:
            assert run.state == "failed_permanent"
            assert attempt.state == "stale"
            assert run.current_attempt_token is None
            assert run.lease_expires_at is None
            assert run.attempt_deadline_at is None
            assert run.next_attempt_at is None
            assert attempt.finished_at == run.updated_at == run.finished_at == recovery_time
        events = connection.execute(sa.text("SELECT actor_origin, action, result, safe_detail, run_id, occurred_at FROM audit_event WHERE run_id = :run_id"), {"run_id": run_id}).mappings().all()
        if recovery_time is None:
            assert events == []
        else:
            assert len(events) == 1
            event = events[0]
            assert event["actor_origin"] == "system"
            assert event["action"] == "processing.recovered"
            assert event["result"] == "failed_permanent"
            assert event["safe_detail"]["failure_category"] == "WORKER_INTERRUPTED"
            assert event["safe_detail"]["reason"] == "RETRY_BUDGET_EXHAUSTED"
            assert event["safe_detail"]["attempt_id"] == str(attempt.id)
            assert event["occurred_at"] == recovery_time


@pytest.mark.parametrize("startup", [False, True], ids=["reaper", "startup"])
def test_default_recovery_does_not_reap_on_a_fast_application_clock(engine, run_id, monkeypatch, startup):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
        assert claim is not None
    _offset_application_clock(monkeypatch, 600)
    if startup:
        assert _startup(engine).reaped_attempts == 0
    else:
        with engine.begin() as connection:
            assert reap_expired_processing_attempts(connection) == 0
    _assert_recovery(engine, run_id, claim.attempt_token)


@pytest.mark.parametrize("heartbeat", [False, True], ids=["original-lease", "heartbeat-lease"])
@pytest.mark.parametrize("before_boundary", [1, 0], ids=["before", "at"])
def test_explicit_recovery_respects_lease_and_deadline_boundaries(engine, run_id, heartbeat, before_boundary):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
        assert claim is not None
        attempt = _attempt(connection, run_id)
        assert claim.lease_expires_at == attempt.claimed_at + timedelta(seconds=480)
        assert claim.attempt_deadline_at == attempt.claimed_at + timedelta(seconds=420)
        if heartbeat:
            assert heartbeat_attempt(
                connection, run_id, claim.attempt_token, now=attempt.claimed_at + timedelta(seconds=15)
            )
            lease = _run(connection, run_id).lease_expires_at
            assert lease == _attempt(connection, run_id).lease_expires_at == claim.attempt_deadline_at
        else:
            lease = claim.lease_expires_at
            assert reap_expired_processing_attempts(
                connection, now=claim.attempt_deadline_at + timedelta(seconds=30)
            ) == 0
    recovery_time = lease + timedelta(seconds=30, microseconds=-before_boundary)
    # Exercise explicit injection via the production startup caller as well as via the reaper.
    if heartbeat:
        with engine.begin() as connection:
            count = reap_expired_processing_attempts(connection, now=recovery_time)
    else:
        count = _startup(engine, now=recovery_time).reaped_attempts
    assert count == int(before_boundary == 0)
    _assert_recovery(engine, run_id, claim.attempt_token, recovery_time=None if before_boundary else recovery_time)


def test_default_reaper_writes_database_time_for_an_expired_attempt(engine, run_id, monkeypatch):
    with engine.begin() as connection:
        # Create an already expired attempt while keeping created_at <= claimed_at.
        started_at = _database_time(connection) - timedelta(seconds=600)
        connection.execute(
            sa.update(processing_run).where(processing_run.c.id == run_id)
            .values(created_at=started_at, updated_at=started_at)
        )
        claim = claim_processing_run(connection, run_id, now=started_at)
        assert claim is not None
    _offset_application_clock(monkeypatch, -600)
    with engine.begin() as connection:
        before = _database_time(connection)
        assert reap_expired_processing_attempts(connection) == 1
        after = _database_time(connection)
        reaped_at = _attempt(connection, run_id).finished_at
        assert before <= reaped_at <= after
    _assert_recovery(engine, run_id, claim.attempt_token, recovery_time=reaped_at)


def test_heartbeat_reads_clock_after_waiting_for_the_run_lock(engine, run_id):
    waiter_pid: Queue[int] = Queue()

    def heartbeat(token: UUID):
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            waiter_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            return heartbeat_attempt(connection, run_id, token)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as connection:
            claim = claim_processing_run(connection, run_id, now=_database_time(connection))
            assert claim is not None
            waiting = pool.submit(heartbeat, claim.attempt_token)
            pid = waiter_pid.get(timeout=5)
            # The blocked command has already started when we take this database reading.
            before_unlock = _wait_for_postgres_lock(connection, pid)
        assert waiting.result(timeout=10)
    with engine.connect() as connection:
        attempt = _attempt(connection, run_id)
        run = _run(connection, run_id)
        assert run.updated_at >= max(attempt.claimed_at, before_unlock)
        assert run.lease_expires_at == attempt.lease_expires_at == attempt.attempt_deadline_at


def test_direct_completion_uses_database_time(engine, run_id, monkeypatch):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
        assert claim is not None
    _offset_application_clock(monkeypatch, 600)
    with engine.begin() as connection:
        before = _database_time(connection)
        assert complete_processing_attempt(connection, run_id, claim.attempt_token).accepted
        after = _database_time(connection)
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == "succeeded"
        assert before <= run.finished_at == attempt.finished_at == run.updated_at <= after


@pytest.mark.parametrize("blocked_table", ["processing_attempt", "processing_run"])
def test_direct_completion_rolls_back_if_persistence_crosses_attempt_deadline(engine, run_id, blocked_table):
    with engine.begin() as connection:
        claimed_at = _database_time(connection) - timedelta(seconds=416)
        connection.execute(
            sa.update(processing_run).where(processing_run.c.id == run_id)
            .values(created_at=claimed_at, updated_at=claimed_at)
        )
        claim = claim_processing_run(connection, run_id, now=claimed_at)
        assert claim is not None
        run_before = _run(connection, run_id)
        attempt_before = _attempt(connection, run_id)

    writer_pid: Queue[int] = Queue()
    deadline = claim.attempt_deadline_at

    def complete():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            writer_pid.put(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            return complete_processing_attempt(connection, run_id, claim.attempt_token)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as blocker:
            blocker.exec_driver_sql(f"LOCK TABLE {blocked_table} IN SHARE MODE")
            completing = pool.submit(complete)
            pid = writer_pid.get(timeout=5)
            assert _wait_for_postgres_lock(blocker, pid) < deadline
            blocked_sql = blocker.scalar(sa.text("SELECT query FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid})
            assert f"UPDATE {blocked_table}" in blocked_sql
            blocker.execute(
                sa.text("SELECT pg_sleep_until(:resume_at)"),
                {"resume_at": deadline + timedelta(milliseconds=30)},
            )
            assert _database_time(blocker) > deadline
        result = completing.result(timeout=10)

    assert result == CompletionResult(False, "stale")
    with engine.connect() as connection:
        assert _run(connection, run_id) == run_before
        assert _attempt(connection, run_id) == attempt_before


@pytest.mark.parametrize("outcome", ["succeeded", "retry_wait", "failed_permanent"])
def test_direct_completion_preserves_explicit_attempt_deadline_boundary(engine, run_id, outcome):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id)
        assert claim is not None
    deadline = claim.attempt_deadline_at
    with engine.begin() as connection:
        assert complete_processing_attempt(
            connection, run_id, claim.attempt_token, outcome=outcome, now=deadline
        ) == CompletionResult(True, "completed")
    with engine.connect() as connection:
        run = _run(connection, run_id)
        attempt = _attempt(connection, run_id)
        assert run.state == attempt.state == outcome
        assert run.current_attempt_token is None
        assert run.updated_at == attempt.finished_at == deadline
        assert run.finished_at == (None if outcome == "retry_wait" else deadline)
        assert run.next_attempt_at == (deadline if outcome == "retry_wait" else None)


def test_recovery_audit_failure_rolls_back_and_retry_closes(engine, run_id, monkeypatch):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
    at = claim.lease_expires_at + timedelta(seconds=30)
    import app.workers.recovery as recovery
    original = recovery.append_audit_event
    def fail(*args, **kwargs):
        raise RuntimeError("injected audit failure")
    monkeypatch.setattr(recovery, "append_audit_event", fail)
    with engine.begin() as connection:
        with pytest.raises(RuntimeError, match="injected audit failure"):
            recovery.reap_expired_processing_attempts(connection, now=at)
    _assert_recovery(engine, run_id, claim.attempt_token)
    monkeypatch.setattr(recovery, "append_audit_event", original)
    with engine.begin() as connection:
        assert recovery.reap_expired_processing_attempts(connection, now=at) == 1
    _assert_recovery(engine, run_id, claim.attempt_token, recovery_time=at)


def test_concurrent_and_repeated_reapers_write_one_audit(engine, run_id):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
    at = claim.lease_expires_at + timedelta(seconds=30)
    def scan(_):
        with engine.begin() as connection:
            return reap_expired_processing_attempts(connection, now=at)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(scan, range(2))) == 1
    assert scan(0) == 0
    _assert_recovery(engine, run_id, claim.attempt_token, recovery_time=at)


def test_startup_publishes_normal_classified_retry(engine, run_id):
    with engine.begin() as connection:
        context = claim_processing_context(connection, run_id)
        assert publish_failure(connection, context=context, retryable=True, failure_category="TIMEOUT") == "retry_wait"
        due = _run(connection, run_id).next_attempt_at
    deliveries = []
    result = recover_startup(engine, CallableDeliveryAdapter(deliveries.append), worker_id=uuid4(), unclaimed_republish_seconds=Settings().unclaimed_republish_seconds, now=due)
    assert result.reaped_attempts == 0
    assert len(result.publications) == len(deliveries) == 1


def test_recovery_waits_for_deadline_even_when_lease_and_grace_elapsed(engine, run_id):
    with engine.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=_database_time(connection))
        early_lease = claim.attempt_deadline_at - timedelta(seconds=60)
        connection.execute(sa.update(processing_run).where(processing_run.c.id == run_id).values(lease_expires_at=early_lease))
        connection.execute(sa.update(processing_attempt).where(processing_attempt.c.processing_run_id == run_id).values(lease_expires_at=early_lease))
        assert reap_expired_processing_attempts(connection, now=claim.attempt_deadline_at - timedelta(microseconds=1)) == 0
    _assert_recovery(engine, run_id, claim.attempt_token)
    with engine.begin() as connection:
        assert reap_expired_processing_attempts(connection, now=claim.attempt_deadline_at) == 1
    _assert_recovery(engine, run_id, claim.attempt_token, recovery_time=claim.attempt_deadline_at)


def test_reaped_token_cannot_publish_candidate(engine, run_id):
    with engine.begin() as connection:
        context = claim_processing_context(connection, run_id)
        invoice_before = _invoice(connection, context.claim.invoice_id)
    at = context.claim.lease_expires_at + timedelta(seconds=30)
    with engine.begin() as connection:
        assert reap_expired_processing_attempts(connection, now=at) == 1
    with engine.begin() as connection:
        assert _publish_test_candidate(connection, context, now=at).disposition == "stale"
    with engine.connect() as connection:
        assert _invoice(connection, context.claim.invoice_id) == invoice_before
        assert connection.scalar(sa.select(sa.func.count()).select_from(extraction_revision)) == 0
    _assert_recovery(engine, run_id, context.claim.attempt_token, recovery_time=at)
