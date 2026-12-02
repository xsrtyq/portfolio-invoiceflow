from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.review_commands import ReviewCommandError, ReviewCommandService
from app.persistence.repositories.invoices import InvoiceCasOutcome, InvoiceCasResult
from app.persistence.uow import UnitOfWork


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.mark.parametrize("same_key", [False, True])
def test_two_postgresql_sessions_have_one_durable_edit(engine, same_key: bool) -> None:
    # This test is intentionally task-local and uses a fresh, random aggregate.
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    key = str(uuid4())
    barrier = Barrier(2, timeout=10)
    backend_pids = []

    def synchronize_receipt(connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("INSERT INTO command_receipt"):
            backend_pids.append(connection.connection.driver_connection.info.backend_pid)
            barrier.wait()

    def edit(arguments):
        number, receipt_key = arguments
        try:
            return ReviewCommandService(engine).edit(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=receipt_key, if_match=etag, base_revision_id=revision_id, fields={"vendor_name": "Acme", "invoice_number": number, "invoice_date": "2026-08-30", "currency": "USD", "total": "12.00"}, edit_reason=None)
        except ReviewCommandError as error:
            return error

    sa.event.listen(engine, "before_cursor_execute", synchronize_receipt)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(edit, (
                ("A-2", key),
                ("A-2", key) if same_key else ("A-3", str(uuid4())),
            )))
    finally:
        sa.event.remove(engine, "before_cursor_execute", synchronize_receipt)
    assert len(set(backend_pids)) == 2
    if same_key:
        first, second = outcomes
        assert first.response_identity == second.response_identity
        assert first.etag == second.etag
        assert first.replayed != second.replayed
    else:
        winner, = [value for value in outcomes if not isinstance(value, ReviewCommandError)]
        stale, = [value for value in outcomes if isinstance(value, ReviewCommandError)]
        assert stale.status_code == 412
        assert stale.current_etag == winner.etag
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM extraction_revision WHERE invoice_id = :invoice_id"), {"invoice_id": invoice_id}).scalar_one() == 2
        assert connection.execute(sa.text(
            "SELECT count(*) FROM command_receipt WHERE workspace_id = :id AND state = 'completed'",
        ), {"id": workspace_id}).scalar_one() == 1


def test_failed_cas_rolls_back_appended_revision_and_replays_original_failure(engine, monkeypatch):
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    service = ReviewCommandService(engine)
    key = str(uuid4())
    monkeypatch.setattr("app.application.review_commands.cas_update_invoice",
                        lambda *args, **kwargs: InvoiceCasResult(InvoiceCasOutcome.STALE))
    for _ in range(2):
        with pytest.raises(ReviewCommandError) as conflict:
            service.edit(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=key,
                         if_match=etag, base_revision_id=revision_id, edit_reason=None,
                         fields={"vendor_name": "Acme", "invoice_number": "new", "invoice_date": "2026-08-30",
                                 "currency": "USD", "total": "12.00"})
        assert (conflict.value.status_code, conflict.value.code, conflict.value.current_etag) == (409, "REVISION_CONFLICT", etag)
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM extraction_revision WHERE invoice_id = :id"), {"id": invoice_id}).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM validation_finding WHERE invoice_id = :id"), {"id": invoice_id}).scalar_one() == 0
        assert connection.execute(sa.text("SELECT state, response_identity FROM command_receipt WHERE workspace_id = :id"), {"id": workspace_id}).one() == ("failed", "REVISION_CONFLICT")


def test_lost_postgresql_commit_acknowledgement_recovers_one_decision_from_receipt(engine, monkeypatch):
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    commit = UnitOfWork.commit
    calls = 0

    def lose_ack(uow):
        nonlocal calls
        commit(uow)
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic loss after durable commit")

    monkeypatch.setattr(UnitOfWork, "commit", lose_ack)
    service = ReviewCommandService(engine)
    arguments = dict(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()),
                     if_match=etag, revision_id=revision_id, decision_note=None)
    recovered = service.approve(**arguments)
    retried = service.approve(**arguments)
    assert recovered.replayed and retried.replayed
    assert recovered.response_identity == retried.response_identity
    assert recovered.etag == retried.etag
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM review_decision WHERE invoice_id = :id"), {"id": invoice_id}).scalar_one() == 1
        assert connection.execute(sa.text("SELECT state, response_status FROM command_receipt WHERE workspace_id = :id"), {"id": workspace_id}).one() == ("completed", 200)
