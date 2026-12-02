"""PostgreSQL acceptance tests for T13 dispatch, fencing and recovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from uuid import UUID, uuid4

from huey import PostgresHuey
import pytest
import sqlalchemy as sa

from app.core.config import Settings
from app.core.logging import configure_logging
from app.workers.claims import claim_processing_run, complete_processing_attempt
from app.workers.dispatcher import dispatch_due, observe_owed_publications, reserve_due_publications
from app.workers.heartbeat import heartbeat_attempt
from app.workers.huey_app import CallableDeliveryAdapter, PostgresHueyDeliveryAdapter
from app.workers.recovery import recover_startup, reap_expired_processing_attempts
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()
ENGINE = sa.create_engine(sqlalchemy_url(DATABASE_URL))
# The frozen default of tech-solution.md section 8.1, read from validated settings.
REPUBLISH_SECONDS = Settings().unclaimed_republish_seconds


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND_ROOT,
        env=environment,
        check=True,
        timeout=60,
    )


@pytest.fixture(autouse=True)
def only_this_test_has_unfinished_work(migrated_database: None) -> None:
    """Dispatch and reaper scans are global: start without any other run.

    Pending, waiting and still-claimed runs left by an earlier test or module
    would be published or reaped by the scans asserted here.
    """
    with ENGINE.begin() as connection:
        connection.exec_driver_sql("TRUNCATE workspace CASCADE")


def _seed_run(at: datetime | None = None) -> tuple[object, object, datetime]:
    now = datetime.now(UTC) + timedelta(seconds=2) if at is None else at
    workspace_id, operator_id, invoice_id, intent_id, run_id = (uuid4() for _ in range(5))
    with ENGINE.begin() as connection:
        connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": workspace_id, "slug": f"t13-{workspace_id}"})
        connection.execute(sa.text("INSERT INTO operator_account (id, workspace_id, login_name, password_hash) VALUES (:id, :workspace_id, :login, 'test-hash')"), {"id": operator_id, "workspace_id": workspace_id, "login": f"{operator_id}@example.invalid"})
        connection.execute(sa.text("INSERT INTO invoice (id, workspace_id) VALUES (:id, :workspace_id)"), {"id": invoice_id, "workspace_id": workspace_id})
        connection.execute(sa.text("INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (:id, :invoice_id, 'initial')"), {"id": intent_id, "invoice_id": invoice_id})
        connection.execute(sa.text("INSERT INTO processing_run (id, invoice_id, processing_intent_id, created_at, updated_at) VALUES (:id, :invoice_id, :intent_id, :now, :now)"), {"id": run_id, "invoice_id": invoice_id, "intent_id": intent_id, "now": now})
    return run_id, intent_id, now


def test_reserved_publication_survives_crash_before_publish() -> None:
    run_id, intent_id, now = _seed_run()
    with ENGINE.begin() as connection:
        first = reserve_due_publications(
            connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS
        )
    assert len(first) == 1
    with ENGINE.begin() as connection:
        repeated = reserve_due_publications(
            connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS
        )
    assert repeated == first

    delivered: list[object] = []
    # A new dispatcher process resumes the committed reservation after a crash
    # before its predecessor called Huey.
    recovered = dispatch_due(
        ENGINE, CallableDeliveryAdapter(delivered.append), now=now,
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    assert recovered == first
    assert delivered == first
    with ENGINE.begin() as connection:
        assert connection.execute(sa.text("SELECT state FROM queue_publication WHERE processing_intent_id = :intent_id"), {"intent_id": intent_id}).scalar_one() == "published"
        assert reserve_due_publications(
            connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS
        ) == []


def test_due_retry_epoch_is_published_once_until_a_later_durable_update() -> None:
    run_id, _, now = _seed_run()
    initial_deliveries: list[object] = []
    assert len(dispatch_due(
        ENGINE, CallableDeliveryAdapter(initial_deliveries.append), now=now,
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )) == 1
    with ENGINE.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
        retry_due_at = now + timedelta(seconds=2)
        assert complete_processing_attempt(connection, run_id, claim.attempt_token, outcome="retry_wait", now=now + timedelta(seconds=1), retry_at=retry_due_at).accepted
    retry_deliveries: list[object] = []
    first_retry = dispatch_due(
        ENGINE, CallableDeliveryAdapter(retry_deliveries.append), now=retry_due_at,
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    repeated_scan = dispatch_due(
        ENGINE,
        CallableDeliveryAdapter(retry_deliveries.append),
        now=retry_due_at + timedelta(seconds=2),
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    assert len(first_retry) == 1
    assert repeated_scan == []
    assert len(retry_deliveries) == 1


def test_dequeued_unclaimed_work_is_republished_and_duplicate_delivery_is_fenced() -> None:
    run_id, intent_id, now = _seed_run()
    huey = PostgresHuey(
        f"repair-{uuid4().hex}", dsn=DATABASE_URL, blocking=False,
        results=False, immediate=False,
    )

    @huey.task()
    def claim_delivery(invoice_id: str, processing_intent_id: str, publication_token: str):
        assert UUID(processing_intent_id) == intent_id
        with ENGINE.begin() as connection:
            return claim_processing_run(
                connection, run_id,
                now=now + timedelta(seconds=REPUBLISH_SECONDS),
            )

    delivery = PostgresHueyDeliveryAdapter(huey, claim_delivery)
    try:
        first = dispatch_due(
            ENGINE, delivery, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS
        )
        removed = huey.dequeue()
        assert removed is not None and huey.dequeue() is None
        # The real Huey DELETE RETURNING has committed, but application claim
        # has not run: dropping this task models a consumer death in that gap.
        with ENGINE.connect() as connection:
            assert connection.execute(sa.text("SELECT state FROM processing_run WHERE id = :id"), {"id": run_id}).scalar_one() == "pending"
            assert connection.execute(sa.text("SELECT count(*) FROM processing_attempt WHERE processing_run_id = :id"), {"id": run_id}).scalar_one() == 0
        assert dispatch_due(
            ENGINE, delivery,
            now=now + timedelta(seconds=REPUBLISH_SECONDS - 1),
            unclaimed_republish_seconds=REPUBLISH_SECONDS,
        ) == []
        recovered = dispatch_due(
            ENGINE, delivery, now=now + timedelta(seconds=REPUBLISH_SECONDS),
            unclaimed_republish_seconds=REPUBLISH_SECONDS,
        )
        assert len(first) == len(recovered) == 1
        assert recovered[0].processing_intent_id == first[0].processing_intent_id == intent_id
        assert recovered[0].publication_id != first[0].publication_id
        assert recovered[0].publication_token != first[0].publication_token
        resumed = huey.dequeue()
        assert resumed is not None
        claim = huey.execute(resumed)
        assert claim is not None
        assert huey.execute(removed) is None
        with ENGINE.begin() as connection:
            assert connection.execute(sa.text("SELECT count(*) FROM processing_attempt WHERE processing_run_id = :id"), {"id": run_id}).scalar_one() == 1
            assert complete_processing_attempt(connection, run_id, claim.attempt_token, now=claim.attempt_deadline_at - timedelta(seconds=1)).accepted
        assert dispatch_due(
            ENGINE, delivery, now=now + timedelta(seconds=2 * REPUBLISH_SECONDS),
            unclaimed_republish_seconds=REPUBLISH_SECONDS,
        ) == []
    finally:
        huey.storage.close()


def test_unclaimed_republish_follows_the_interval_supplied_by_the_caller() -> None:
    _, intent_id, now = _seed_run()
    narrowed = Settings(unclaimed_republish_seconds=10).unclaimed_republish_seconds
    assert narrowed < REPUBLISH_SECONDS
    delivered: list[object] = []
    delivery = CallableDeliveryAdapter(delivered.append)
    first = dispatch_due(ENGINE, delivery, now=now, unclaimed_republish_seconds=narrowed)
    assert len(first) == 1
    assert dispatch_due(
        ENGINE, delivery, now=now + timedelta(seconds=narrowed - 1),
        unclaimed_republish_seconds=narrowed,
    ) == []
    # Under the frozen default the same publication still covers the run here.
    assert dispatch_due(
        ENGINE, delivery, now=now + timedelta(seconds=narrowed),
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    ) == []
    republished = dispatch_due(
        ENGINE, delivery, now=now + timedelta(seconds=narrowed),
        unclaimed_republish_seconds=narrowed,
    )
    assert [item.processing_intent_id for item in republished] == [intent_id]
    assert republished[0].publication_token != first[0].publication_token
    assert len(delivered) == 2


@pytest.mark.parametrize("interval", [0, -1])
def test_dispatcher_rejects_an_interval_that_would_republish_on_every_scan(interval: int) -> None:
    with ENGINE.begin() as connection:
        with pytest.raises(ValueError):
            reserve_due_publications(connection, unclaimed_republish_seconds=interval)
        with pytest.raises(ValueError):
            observe_owed_publications(
                connection, now=datetime.now(UTC), unclaimed_republish_seconds=interval, limit=1,
            )


def _seed_publication(intent_id: object, *, state: str, at: datetime, sequence: int = 1, generation: int | None = 0) -> None:
    with ENGINE.begin() as connection:
        invoice_id = connection.execute(
            sa.text("SELECT invoice_id FROM processing_intent WHERE id = :id"), {"id": intent_id}
        ).scalar_one()
        connection.execute(
            sa.text(
                "INSERT INTO queue_publication (id, invoice_id, processing_intent_id, "
                "publication_sequence, publication_token, state, created_at, published_at, completed_at, reserved_attempt_no) "
                "VALUES (:id, :invoice_id, :intent_id, :sequence, :token, :state, :at, :published_at, :completed_at, :generation)"
            ),
            {
                "id": uuid4(), "invoice_id": invoice_id, "intent_id": intent_id,
                "sequence": sequence, "token": uuid4(), "state": state, "at": at, "generation": generation,
                "published_at": at if state == "published" else None,
                "completed_at": None if state == "reserved" else at,
            },
        )


def _owed_to_both_readers(now: datetime) -> tuple[set[object], int, datetime | None]:
    """Read one instant through the dispatcher scan and the health observation.

    The scan's reservations are rolled back, so the durable state is the same
    for the next instant that is compared.
    """
    with ENGINE.connect() as connection:
        transaction = connection.begin()
        try:
            observed = observe_owed_publications(
                connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=100,
            )
            reserved = reserve_due_publications(
                connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS,
            )
        finally:
            transaction.rollback()
    return {item.processing_intent_id for item in reserved}, observed.count, observed.oldest_owed_since


def test_health_observation_and_dispatcher_scan_select_the_same_owed_work() -> None:
    base = datetime.now(UTC).replace(microsecond=0)
    scan_at = base + timedelta(seconds=100)
    # One run per publication state the dispatcher can meet.
    never_published, covered, cover_expired, reserved, failed, stale_cover, retry_not_due, claimed = (
        _seed_run(base) for _ in range(8)
    )
    _seed_publication(covered[1], state="published", at=scan_at - timedelta(seconds=REPUBLISH_SECONDS - 1))
    _seed_publication(cover_expired[1], state="published", at=scan_at - timedelta(seconds=REPUBLISH_SECONDS))
    _seed_publication(reserved[1], state="reserved", at=base)
    _seed_publication(failed[1], state="failed", at=base)
    # A retry whose only publication predates its current due state.
    _seed_publication(stale_cover[1], state="published", at=base + timedelta(seconds=1))
    with ENGINE.begin() as connection:
        earlier = claim_processing_run(connection, stale_cover[0], now=base + timedelta(seconds=2))
        assert earlier is not None
        assert complete_processing_attempt(
            connection, stale_cover[0], earlier.attempt_token, outcome="retry_wait",
            now=base + timedelta(seconds=3), retry_at=base + timedelta(seconds=5),
        ).accepted
        waiting = claim_processing_run(connection, retry_not_due[0], now=base)
        assert waiting is not None
        assert complete_processing_attempt(
            connection, retry_not_due[0], waiting.attempt_token, outcome="retry_wait",
            now=base + timedelta(seconds=1), retry_at=scan_at + timedelta(seconds=1),
        ).accepted
        assert claim_processing_run(connection, claimed[0], now=base) is not None

    owed, observed_count, oldest_owed_since = _owed_to_both_readers(scan_at)
    assert owed == {never_published[1], cover_expired[1], reserved[1], failed[1], stale_cover[1]}
    assert observed_count == len(owed)
    # Work that was never published has been owed since it became due.
    assert oldest_owed_since == base

    # One second earlier the 30-second-old publication still covered its run.
    owed, observed_count, _ = _owed_to_both_readers(scan_at - timedelta(seconds=1))
    assert owed == {never_published[1], reserved[1], failed[1], stale_cover[1]}
    assert observed_count == len(owed)
    # One second later the other publication has aged out and the retry is due.
    owed, observed_count, _ = _owed_to_both_readers(scan_at + timedelta(seconds=1))
    assert owed == {
        never_published[1], covered[1], cover_expired[1], reserved[1], failed[1],
        stale_cover[1], retry_not_due[1],
    }
    assert observed_count == len(owed)


def test_a_covering_publication_is_owed_again_from_the_end_of_the_republish_interval() -> None:
    _, _, now = _seed_run()
    delivered: list[object] = []
    dispatch_due(
        ENGINE, CallableDeliveryAdapter(delivered.append), now=now,
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    later = now + timedelta(seconds=REPUBLISH_SECONDS + 7)
    with ENGINE.connect() as connection:
        before = observe_owed_publications(
            connection, now=now + timedelta(seconds=REPUBLISH_SECONDS - 1),
            unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=100,
        )
        after = observe_owed_publications(
            connection, now=later, unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=100,
        )
    assert (before.count, before.oldest_owed_since) == (0, None)
    assert len(delivered) == after.count == 1
    # Owed since the instant the publication stopped covering the run: neither
    # since the run first became due nor since this observation.
    assert after.oldest_owed_since == now + timedelta(seconds=REPUBLISH_SECONDS)


@pytest.mark.parametrize("undelivered", ["reserved", "failed"])
def test_a_run_being_republished_is_owed_from_the_end_of_its_last_coverage(undelivered: str) -> None:
    base = datetime.now(UTC).replace(microsecond=0)
    _, intent_id, _ = _seed_run(base)
    published_at = base + timedelta(seconds=100)
    coverage_ended = published_at + timedelta(seconds=REPUBLISH_SECONDS)
    _seed_publication(intent_id, state="published", at=published_at)
    # The next scan reserved a republication whose delivery has not succeeded.
    scan_at = coverage_ended + timedelta(seconds=1)
    _seed_publication(intent_id, state=undelivered, at=scan_at, sequence=2)
    owed, observed_count, oldest_owed_since = _owed_to_both_readers(scan_at)
    assert owed == {intent_id}
    assert observed_count == 1
    # Not owed since the run was created: it was covered until a second ago.
    assert oldest_owed_since == coverage_ended


def test_owed_work_observation_is_capped_at_the_requested_limit() -> None:
    base = datetime.now(UTC).replace(microsecond=0)
    for _ in range(3):
        _seed_run(base)
    with ENGINE.connect() as connection:
        capped = observe_owed_publications(
            connection, now=base, unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=2,
        )
        complete = observe_owed_publications(
            connection, now=base, unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=4,
        )
    assert (capped.count, complete.count) == (2, 3)


def test_recent_publications_do_not_consume_the_unpublished_batch_limit() -> None:
    _, first_intent, _ = _seed_run()
    # Scan at the later seed's timestamp.  A publication stamped before a run's
    # last durable update does not cover that run and is correctly repeated.
    _, second_intent, now = _seed_run()
    delivered: list[object] = []
    delivery = CallableDeliveryAdapter(delivered.append)
    first_batch = dispatch_due(
        ENGINE, delivery, now=now, batch_size=1, unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    second_batch = dispatch_due(
        ENGINE, delivery, now=now, batch_size=1, unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    assert [item.processing_intent_id for item in first_batch] == [first_intent]
    assert [item.processing_intent_id for item in second_batch] == [second_intent]
    assert dispatch_due(
        ENGINE, delivery, now=now, batch_size=1, unclaimed_republish_seconds=REPUBLISH_SECONDS,
    ) == []


def test_failed_publication_is_recorded_then_retried_from_durable_state() -> None:
    _, intent_id, now = _seed_run()

    def fail_delivery(_: object) -> None:
        raise RuntimeError("simulated Huey outage")

    with pytest.raises(RuntimeError, match="Huey outage"):
        dispatch_due(
            ENGINE, CallableDeliveryAdapter(fail_delivery), now=now,
            unclaimed_republish_seconds=REPUBLISH_SECONDS,
        )
    with ENGINE.begin() as connection:
        assert connection.execute(
            sa.text("SELECT state FROM queue_publication WHERE processing_intent_id = :intent_id"),
            {"intent_id": intent_id},
        ).scalar_one() == "failed"

    delivered: list[object] = []
    retried = dispatch_due(
        ENGINE, CallableDeliveryAdapter(delivered.append), now=now + timedelta(seconds=1),
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    assert len(retried) == len(delivered) == 1
    assert dispatch_due(
        ENGINE, CallableDeliveryAdapter(delivered.append), now=now + timedelta(seconds=2),
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    ) == []


def test_claim_heartbeat_reap_and_stale_completion_are_fenced() -> None:
    run_id, _, now = _seed_run()
    with ENGINE.begin() as connection:
        first = claim_processing_run(connection, run_id, now=now)
        assert first is not None
        assert claim_processing_run(connection, run_id, now=now) is None
    with ENGINE.begin() as connection:
        assert heartbeat_attempt(connection, run_id, first.attempt_token, now=now + timedelta(seconds=15))
        lease = connection.execute(sa.text("SELECT lease_expires_at FROM processing_run WHERE id = :id"), {"id": run_id}).scalar_one()
    assert lease == first.attempt_deadline_at
    with ENGINE.begin() as connection:
        assert complete_processing_attempt(connection, run_id, first.attempt_token, now=first.attempt_deadline_at + timedelta(seconds=1)).disposition == "stale"
        assert reap_expired_processing_attempts(connection, now=first.attempt_deadline_at + timedelta(seconds=29)) == 0
        assert reap_expired_processing_attempts(connection, now=first.attempt_deadline_at + timedelta(seconds=30)) == 1
        assert claim_processing_run(connection, run_id, now=first.attempt_deadline_at + timedelta(seconds=30)) is None
        assert complete_processing_attempt(connection, run_id, first.attempt_token, now=first.attempt_deadline_at + timedelta(seconds=30)).disposition == "stale"


def test_two_concurrent_consumers_create_exactly_one_current_claim() -> None:
    run_id, _, now = _seed_run()

    def claim_in_own_transaction() -> object:
        with ENGINE.begin() as connection:
            return claim_processing_run(connection, run_id, now=now)

    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda _: claim_in_own_transaction(), range(2)))
    accepted = [claim for claim in claims if claim is not None]
    assert len(accepted) == 1
    with ENGINE.begin() as connection:
        assert connection.execute(
            sa.text("SELECT count(*) FROM processing_attempt WHERE processing_run_id = :run_id"),
            {"run_id": run_id},
        ).scalar_one() == 1


def test_startup_recovery_persists_liveness_and_does_not_republish_reaped_work() -> None:
    run_id, intent_id, now = _seed_run()
    with ENGINE.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
    deliveries: list[object] = []
    result = recover_startup(
        ENGINE,
        CallableDeliveryAdapter(deliveries.append),
        worker_id=uuid4(),
        now=claim.lease_expires_at + timedelta(seconds=30),
        unclaimed_republish_seconds=REPUBLISH_SECONDS,
    )
    assert result.reaped_attempts >= 1
    assert all(item.processing_intent_id != intent_id for item in result.publications)
    assert len(result.publications) == len(deliveries)
    with ENGINE.begin() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM worker_heartbeat WHERE worker_role = 'processing'")).scalar_one() >= 1


@pytest.mark.parametrize("concurrent_delivery_fails", [False, True], ids=["published", "failed-receipt"])
def test_startup_recovery_waits_for_dispatch(concurrent_delivery_fails: bool) -> None:
    expired_run, _, claimed_at = _seed_run()
    with ENGINE.begin() as connection:
        claim = claim_processing_run(connection, expired_run, now=claimed_at)
        assert claim is not None
    _, pending_intent, _ = _seed_run(at=claimed_at)
    now = claim.lease_expires_at + timedelta(seconds=30)
    worker_id = uuid4()
    heartbeat = sa.text("SELECT worker_role, started_at FROM worker_heartbeat WHERE worker_id = :id")
    publication = sa.text("SELECT state FROM queue_publication WHERE processing_intent_id = :id")
    delivery_started, resume_delivery = Event(), Event()

    def pause_delivery(_: object) -> None:
        delivery_started.set()
        assert resume_delivery.wait(timeout=10)

    def fail_delivery(_: object) -> None:
        raise RuntimeError("competing delivery failed")

    # Keep the observer checked out so its reads use a separate PostgreSQL connection.
    with ENGINE.connect() as observer, ThreadPoolExecutor(max_workers=1) as executor:
        startup = executor.submit(
            recover_startup, ENGINE, CallableDeliveryAdapter(pause_delivery),
            worker_id=worker_id, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS,
        )
        try:
            assert delivery_started.wait(timeout=5)
            assert observer.scalar(publication, {"id": pending_intent}) == "reserved"
            assert observer.scalar(
                sa.text("SELECT state FROM processing_run WHERE id = :id"), {"id": expired_run},
            ) == "failed_permanent"
            assert observer.execute(heartbeat, {"id": worker_id}).one_or_none() is None

            if concurrent_delivery_fails:
                # The competing dispatcher reuses this committed reservation and marks it failed.
                with pytest.raises(RuntimeError, match="competing delivery failed"):
                    dispatch_due(
                        ENGINE, CallableDeliveryAdapter(fail_delivery), now=now,
                        unclaimed_republish_seconds=REPUBLISH_SECONDS,
                    )
                assert observer.scalar(publication, {"id": pending_intent}) == "failed"
                assert observer.execute(heartbeat, {"id": worker_id}).one_or_none() is None
        finally:
            resume_delivery.set()
        result = startup.result(timeout=5)
        assert result.reaped_attempts == 1
        assert [item.processing_intent_id for item in result.publications] == [pending_intent]
        expected_state = "failed" if concurrent_delivery_fails else "published"
        assert observer.scalar(publication, {"id": pending_intent}) == expected_state
        assert observer.execute(heartbeat, {"id": worker_id}).all() == [("processing", now)]


def test_startup_recovery_dispatch_failure_leaves_no_heartbeat() -> None:
    _, intent_id, now = _seed_run()
    worker_id = uuid4()

    def fail_delivery(_: object) -> None:
        raise RuntimeError("startup delivery failed")

    with ENGINE.connect() as observer:
        with pytest.raises(RuntimeError, match="startup delivery failed"):
            recover_startup(
                ENGINE, CallableDeliveryAdapter(fail_delivery), worker_id=worker_id,
                now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS,
            )
        assert observer.execute(sa.text("""
            SELECT state, published_at, completed_at
            FROM queue_publication WHERE processing_intent_id = :id
        """), {"id": intent_id}).one() == ("failed", None, now)
        assert observer.scalar(
            sa.text("SELECT worker_id FROM worker_heartbeat WHERE worker_id = :id"), {"id": worker_id},
        ) is None


def test_startup_recovery_republishes_unclaimed_work_after_the_configured_interval() -> None:
    _, intent_id, now = _seed_run()
    narrowed = Settings(unclaimed_republish_seconds=10).unclaimed_republish_seconds
    assert narrowed < REPUBLISH_SECONDS
    delivered: list[object] = []
    delivery = CallableDeliveryAdapter(delivered.append)
    first = dispatch_due(ENGINE, delivery, now=now, unclaimed_republish_seconds=narrowed)
    assert len(first) == 1

    def restart(at: datetime, interval: int) -> tuple[object, ...]:
        return recover_startup(
            ENGINE, delivery, worker_id=uuid4(), now=at, unclaimed_republish_seconds=interval,
        ).publications

    assert restart(now + timedelta(seconds=narrowed - 1), narrowed) == ()
    # Under the frozen default the same publication still covers the run here.
    assert restart(now + timedelta(seconds=narrowed), REPUBLISH_SECONDS) == ()
    republished = restart(now + timedelta(seconds=narrowed), narrowed)
    assert [item.processing_intent_id for item in republished] == [intent_id]
    assert republished[0].publication_token != first[0].publication_token
    assert len(delivered) == 2


def test_a_scan_without_a_republish_interval_fails_at_the_call_instead_of_assuming_one() -> None:
    _, intent_id, now = _seed_run()
    delivered: list[object] = []
    delivery = CallableDeliveryAdapter(delivered.append)
    with pytest.raises(TypeError, match="unclaimed_republish_seconds"):
        dispatch_due(ENGINE, delivery, now=now)
    with pytest.raises(TypeError, match="unclaimed_republish_seconds"):
        recover_startup(ENGINE, delivery, worker_id=uuid4(), now=now)
    assert delivered == []
    with ENGINE.connect() as connection:
        assert connection.execute(
            sa.text("SELECT count(*) FROM queue_publication WHERE processing_intent_id = :intent_id"),
            {"intent_id": intent_id},
        ).scalar_one() == 0


def test_late_initial_receipt_never_covers_due_retry_generation() -> None:
    from app.workers.dispatcher import publish_reservations
    run_id, intent_id, now = _seed_run()
    with ENGINE.begin() as connection:
        initial = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS)
    with ENGINE.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
        assert complete_processing_attempt(connection, run_id, claim.attempt_token, outcome='retry_wait', now=now, retry_at=now).accepted
    publish_reservations(ENGINE, CallableDeliveryAdapter(lambda _: None), initial, now=now)
    with ENGINE.begin() as connection:
        owed = observe_owed_publications(connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS, limit=101)
        retry = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS)
    assert owed.count == 1
    assert len(retry) == 1 and retry[0].publication_id != initial[0].publication_id
    with ENGINE.connect() as connection:
        rows = connection.execute(sa.text('SELECT publication_sequence FROM queue_publication WHERE processing_intent_id=:id ORDER BY publication_sequence'), {'id': intent_id}).scalars().all()
    assert rows == [1, 2]


def test_unknown_generation_is_never_reused_or_covering() -> None:
    run_id, intent_id, now = _seed_run()
    _seed_publication(intent_id, state='reserved', at=now, generation=None)
    with ENGINE.begin() as connection:
        rows = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=REPUBLISH_SECONDS)
        assert len(rows) == 1
        records = connection.execute(sa.text('SELECT publication_sequence, reserved_attempt_no FROM queue_publication WHERE processing_intent_id=:id ORDER BY publication_sequence'), {'id':intent_id}).all()
        assert records == [(1, None), (2, 0)]


def test_coverage_boundaries_and_owed_since_exclude_other_generation() -> None:
    run_id, intent_id, now = _seed_run()
    _seed_publication(intent_id, state='published', at=now, generation=0)
    with ENGINE.begin() as connection:
        before = observe_owed_publications(connection, now=now + timedelta(seconds=30, microseconds=-1), unclaimed_republish_seconds=30, limit=100)
        at = observe_owed_publications(connection, now=now + timedelta(seconds=30), unclaimed_republish_seconds=30, limit=100)
        assert before.count == 0
        assert (at.count, at.oldest_owed_since) == (1, now + timedelta(seconds=30))
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
        assert complete_processing_attempt(connection, run_id, claim.attempt_token, outcome='retry_wait', now=now, retry_at=now).accepted
    _seed_publication(intent_id, state='published', at=now + timedelta(seconds=20), sequence=2, generation=0)
    with ENGINE.begin() as connection:
        owed = observe_owed_publications(connection, now=now + timedelta(seconds=31), unclaimed_republish_seconds=30, limit=100)
        assert (owed.count, owed.oldest_owed_since) == (1, now)
        reserved = reserve_due_publications(connection, now=now + timedelta(seconds=31), unclaimed_republish_seconds=30)
        assert len(reserved) == 1
        assert connection.execute(sa.text('SELECT reserved_attempt_no FROM queue_publication WHERE id=:id'), {'id':reserved[0].publication_id}).scalar_one() == 1


@pytest.fixture
def invoiceflow_log_stream():
    logger = logging.getLogger("invoiceflow")
    handlers, level, propagate = logger.handlers, logger.level, logger.propagate
    configure_logging()
    (handler,) = logger.handlers
    stream = StringIO()
    handler.setStream(stream)
    try:
        yield stream
    finally:
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        handler.close()


def test_invalid_generation_does_not_occupy_batch(invoiceflow_log_stream: StringIO) -> None:
    bad, good = _seed_run(), _seed_run()
    with ENGINE.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(sa.text('UPDATE processing_run SET current_attempt_no=1 WHERE id=:id'), {'id':bad[0]})
            rows = reserve_due_publications(connection, now=good[2], unclaimed_republish_seconds=30, batch_size=1)
        finally:
            transaction.rollback()
    assert [item.processing_intent_id for item in rows] == [good[1]]
    (line,) = invoiceflow_log_stream.getvalue().splitlines()
    event = json.loads(line)
    assert datetime.fromisoformat(event.pop("timestamp")).utcoffset() == timedelta(0)
    assert event == {
        "level": "WARNING",
        "service": "invoiceflow",
        "event_name": "invalid_processing_generation",
        "run_id": str(bad[0]),
    }


def test_default_publish_time_observed_after_each_delivery() -> None:
    from app.workers.dispatcher import publish_reservations
    import time
    _seed_run(datetime.now(UTC) - timedelta(seconds=1))
    with ENGINE.begin() as connection:
        reserved = reserve_due_publications(connection, unclaimed_republish_seconds=30)
    def delay(_):
        time.sleep(0.05)
    with ENGINE.connect() as connection:
        before = connection.scalar(sa.text('SELECT clock_timestamp()'))
    publish_reservations(ENGINE, CallableDeliveryAdapter(delay), reserved)
    with ENGINE.connect() as connection:
        after = connection.scalar(sa.text('SELECT clock_timestamp()'))
        created, published, completed = connection.execute(sa.text('SELECT created_at,published_at,completed_at FROM queue_publication WHERE id=:id'), {'id':reserved[0].publication_id}).one()
    assert created <= before < published == completed <= after


def test_worker_heartbeat_same_id_never_moves_backwards() -> None:
    from app.workers.heartbeat import record_worker_heartbeat
    worker = uuid4()
    now = datetime.now(UTC)
    with ENGINE.begin() as connection:
        record_worker_heartbeat(connection, worker, worker_role='processing', now=now)
    with ENGINE.begin() as connection:
        record_worker_heartbeat(connection, worker, worker_role='processing', now=now - timedelta(seconds=10))
        row = connection.execute(sa.text('SELECT started_at,last_seen_at,lease_expires_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker}).one()
    assert row.started_at == row.last_seen_at == now
    assert row.lease_expires_at == now + timedelta(seconds=480)


def test_late_old_receipt_after_new_reservation_updates_only_original() -> None:
    from app.workers.dispatcher import publish_reservations
    run_id, intent_id, now = _seed_run()
    with ENGINE.begin() as connection:
        old = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30)
    with ENGINE.begin() as connection:
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
        assert complete_processing_attempt(connection, run_id, claim.attempt_token, outcome='retry_wait', now=now, retry_at=now).accepted
    with ENGINE.begin() as connection:
        new = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30)
    assert len(new) == 1 and new[0] != old[0]
    publish_reservations(ENGINE, CallableDeliveryAdapter(lambda _: None), old, now=now)
    with ENGINE.begin() as connection:
        rows = connection.execute(sa.text('SELECT id,state,reserved_attempt_no FROM queue_publication WHERE processing_intent_id=:id ORDER BY publication_sequence'), {'id':intent_id}).all()
        assert rows == [(old[0].publication_id, 'published', 0), (new[0].publication_id, 'reserved', 1)]
        assert reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30) == new
        assert observe_owed_publications(connection, now=now, unclaimed_republish_seconds=30, limit=100).count == 1


def test_repeatable_read_stale_reservation_snapshot_retries_whole_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.dispatcher as module
    run_id, intent_id, now = _seed_run()
    snapshot_engine = ENGINE.execution_options(isolation_level='REPEATABLE READ')
    reserve = module.reserve_due_publications
    first = True
    attempts = []
    def raced(connection, **kwargs):
        nonlocal first
        attempts.append(1)
        if first:
            first = False
            connection.execute(sa.text('SELECT count(*) FROM queue_publication')).scalar_one()
            with ENGINE.begin() as winner:
                reserved = reserve(winner, now=now, unclaimed_republish_seconds=30)
                assert len(reserved) == 1
        return reserve(connection, **kwargs)
    monkeypatch.setattr(module, 'reserve_due_publications', raced)
    delivered = []
    result = module.dispatch_due(snapshot_engine, CallableDeliveryAdapter(delivered.append), now=now, unclaimed_republish_seconds=30)
    assert len(result) == len(delivered) == 1
    assert len(attempts) >= 2
    with ENGINE.connect() as connection:
        rows = connection.execute(sa.text('SELECT publication_sequence,state FROM queue_publication WHERE processing_intent_id=:id'), {'id':intent_id}).all()
    assert rows == [(1, 'published')]


def test_result_serialization_retry_does_not_repeat_delivery() -> None:
    from app.workers.dispatcher import publish_reservations
    run_id, intent_id, now = _seed_run()
    with ENGINE.begin() as connection:
        reserved = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30)
    snapshot_engine = ENGINE.execution_options(isolation_level='REPEATABLE READ')
    deliveries = []
    armed = True
    attempts = []
    def inject(connection, cursor, statement, parameters, context, executemany):
        nonlocal armed
        if 'SELECT id FROM queue_publication' in statement and 'FOR UPDATE' in statement:
            attempts.append(1)
        if armed and 'SELECT id FROM queue_publication' in statement and 'FOR UPDATE' in statement:
            armed = False
            connection.execute(sa.text('SELECT count(*) FROM queue_publication')).scalar_one()
            with ENGINE.begin() as other:
                other.execute(sa.text('UPDATE queue_publication SET created_at=created_at WHERE id=:id'), {'id': reserved[0].publication_id})
    sa.event.listen(snapshot_engine, 'before_cursor_execute', inject)
    try:
        publish_reservations(snapshot_engine, CallableDeliveryAdapter(deliveries.append), reserved, now=now)
    finally:
        sa.event.remove(snapshot_engine, 'before_cursor_execute', inject)
    assert not armed and len(deliveries) == 1 and len(attempts) >= 2
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text('SELECT state FROM queue_publication WHERE processing_intent_id=:id'), {'id':intent_id}).scalar_one() == 'published'


def test_concurrent_heartbeat_uses_serialized_nondecreasing_time() -> None:
    from app.workers.heartbeat import record_worker_heartbeat
    from queue import Queue
    import time
    worker = uuid4()
    worker_pid = Queue()
    def second():
        with ENGINE.begin() as connection:
            worker_pid.put(connection.scalar(sa.text('SELECT pg_backend_pid()')))
            record_worker_heartbeat(connection, worker, worker_role='processing')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ENGINE.begin() as connection:
            record_worker_heartbeat(connection, worker, worker_role='processing')
            initial = connection.execute(sa.text('SELECT last_seen_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker}).scalar_one()
            pending = pool.submit(second)
            pid = worker_pid.get(timeout=5)
            deadline = time.monotonic() + 5
            while not connection.scalar(sa.text('SELECT pg_blocking_pids(:pid)'), {'pid':pid}):
                assert time.monotonic() < deadline
                time.sleep(0.01)
        pending.result(timeout=5)
    with ENGINE.connect() as connection:
        row = connection.execute(sa.text('SELECT started_at,last_seen_at,lease_expires_at FROM worker_heartbeat WHERE worker_id=:id'), {'id':worker}).one()
    assert row.started_at == initial <= row.last_seen_at < row.lease_expires_at
    assert row.lease_expires_at == row.last_seen_at + timedelta(seconds=480)


def test_health_collect_uses_database_time_for_worker_and_backlog() -> None:
    from app.workers.heartbeat import record_worker_heartbeat
    from app.health.runtime import RuntimeHealthProbe
    run_id, _, _ = _seed_run(datetime.now(UTC) - timedelta(seconds=1))
    with ENGINE.begin() as connection:
        connection.execute(sa.text('DELETE FROM worker_heartbeat'))
        record_worker_heartbeat(connection, uuid4(), worker_role='processing')
    calls = []
    assert len(dispatch_due(ENGINE, CallableDeliveryAdapter(calls.append), unclaimed_republish_seconds=30)) == 1
    assert dispatch_due(ENGINE, CallableDeliveryAdapter(calls.append), unclaimed_republish_seconds=30) == []
    probe = RuntimeHealthProbe(ENGINE, Settings(), None)
    try:
        evidence = probe.collect()
    finally:
        probe.dispose()
    assert evidence.worker == 'ready'
    assert evidence.dispatcher == 'ready'
    assert len(calls) == 1


def test_locked_run_is_skipped_then_reservation_reused_after_commit() -> None:
    _, _, now = _seed_run()
    with ENGINE.connect() as first, ENGINE.connect() as second:
        first_tx = first.begin()
        initial = reserve_due_publications(first, now=now, unclaimed_republish_seconds=30)
        with second.begin():
            assert reserve_due_publications(second, now=now, unclaimed_republish_seconds=30) == []
        first_tx.commit()
        with second.begin():
            repeated = reserve_due_publications(second, now=now, unclaimed_republish_seconds=30)
    assert len(initial) == 1 and repeated == initial


def test_worker_health_reads_clock_after_heartbeat_in_older_transaction() -> None:
    from app.workers.heartbeat import record_worker_heartbeat
    from app.health.runtime import RuntimeHealthProbe
    with ENGINE.begin() as connection:
        connection.execute(sa.text('DELETE FROM worker_heartbeat'))
    with ENGINE.connect() as observer:
        with observer.begin():
            observer.execute(sa.text('SELECT 1'))
            with ENGINE.begin() as writer:
                record_worker_heartbeat(writer, uuid4(), worker_role='processing')
            assert RuntimeHealthProbe._worker_state(observer) == 'ready'


def test_actual_retry_due_uses_database_clock() -> None:
    from app.persistence.repositories.processing import claim_processing_context, publish_failure
    run_id, _, _ = _seed_run(datetime.now(UTC) - timedelta(seconds=1))
    with ENGINE.begin() as connection:
        context = claim_processing_context(connection, run_id)
        assert context is not None
        assert publish_failure(connection, context=context, retryable=True, failure_category='TIMEOUT', retry_jitter=lambda _: 0) == 'retry_wait'
        due = connection.scalar(sa.text('SELECT next_attempt_at FROM processing_run WHERE id=:id'), {'id':run_id})
        before = connection.scalar(sa.text('SELECT clock_timestamp()'))
    deliveries = []
    assert before < due
    assert dispatch_due(ENGINE, CallableDeliveryAdapter(deliveries.append), unclaimed_republish_seconds=30) == []
    with ENGINE.connect() as connection:
        connection.execute(sa.text('SELECT pg_sleep_until(:at)'), {'at':due + timedelta(milliseconds=30)})
        after = connection.scalar(sa.text('SELECT clock_timestamp()'))
    assert after >= due
    assert len(dispatch_due(ENGINE, CallableDeliveryAdapter(deliveries.append), unclaimed_republish_seconds=30)) == 1
    with ENGINE.connect() as connection:
        generation, published = connection.execute(sa.text('SELECT reserved_attempt_no,published_at FROM queue_publication WHERE processing_intent_id=:id'), {'id':context.claim.processing_intent_id}).one()
    assert generation == 1 and published >= due and len(deliveries) == 1


def test_after_waiting_for_publication_lock_scan_rereads_committed_result() -> None:
    from queue import Queue
    import time
    _, _, now = _seed_run()
    with ENGINE.begin() as connection:
        reserved = reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30)
    pids = Queue()
    def reserve_again():
        with ENGINE.begin() as connection:
            pids.put(connection.scalar(sa.text('SELECT pg_backend_pid()')))
            return reserve_due_publications(connection, now=now, unclaimed_republish_seconds=30)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ENGINE.begin() as writer:
            writer.execute(sa.text("UPDATE queue_publication SET state='published',published_at=:now,completed_at=:now WHERE id=:id"), {'id':reserved[0].publication_id, 'now':now})
            pending = pool.submit(reserve_again)
            pid = pids.get(timeout=5)
            until = time.monotonic() + 5
            while not writer.scalar(sa.text('SELECT pg_blocking_pids(:pid)'), {'pid':pid}):
                assert time.monotonic() < until
                time.sleep(0.01)
        assert pending.result(timeout=5) == []
