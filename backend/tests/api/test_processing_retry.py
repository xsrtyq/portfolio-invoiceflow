"""Exercise the mounted processing retry command and its PostgreSQL authority."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from huey import PostgresHuey
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import TimeoutError as DatabaseTimeout

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.process_invoice import ProcessingPipeline
from app.documents.conversion import ConvertedDocument
from app.main import app
from app.persistence.clock import database_now
from app.persistence.models.core import command_receipt, document_asset, invoice, operator_account
from app.persistence.models.processing import (
    processing_attempt, processing_intent, processing_run, queue_publication,
)
from app.persistence.models.review import review_decision
from app.persistence.repositories.processing import claim_processing_context
from app.workers.claims import complete_processing_attempt
from app.providers.extraction.fake import failure_fixture, safe_fixture
from app.providers.extraction.schema import ExtractionFailureCategory
from app.security.passwords import hash_password
from app.workers.dispatcher import publish_reservations, reserve_due_publications
from app.workers.huey_app import PostgresHueyDeliveryAdapter, register_processing_consumer
from app.workers.processing_task import process_processing_run
from isolated_postgres import require_test_database_url


ORIGIN = "https://processing-retry.test"
PASSWORD = "synthetic-processing-retry-test-password"
REASON = "Resume the classified extraction failure"
RETRY_PATH = "/api/v1/invoices/{invoice_id}/runs/{run_id}/retry"


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@dataclass
class Case:
    client: TestClient
    invoice_id: UUID
    actor_id: UUID
    workspace_id: UUID
    asset_id: UUID
    revision_id: UUID
    intent_id: UUID
    run_id: UUID
    csrf: str

    @property
    def invoice_path(self):
        return f"/api/v1/invoices/{self.invoice_id}"

    @property
    def run_path(self):
        return f"/api/v1/automation-runs/{self.run_id}"

    def headers(self, *, key=None, etag=None):
        return {
            "Origin": ORIGIN,
            "X-CSRF-Token": self.csrf,
            "X-Idempotency-Key": str(key or uuid4()),
            "If-Match": etag or self.client.get(self.invoice_path).headers["ETag"],
        }

    def retry(self, *, headers=None, reason=REASON, run_id=None, invoice_id=None):
        return self.client.post(
            RETRY_PATH.format(invoice_id=invoice_id or self.invoice_id, run_id=run_id or self.run_id),
            headers=self.headers() if headers is None else headers, json={"reason": reason},
        )


@pytest.fixture
def case(engine, monkeypatch, tmp_path: Path):
    actor_id, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    asset_id, intent_id, run_id = (uuid4() for _ in range(3))
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(
            operator_account.c.id == actor_id,
        ).values(password_hash=hash_password(PASSWORD)))
        connection.execute(sa.insert(review_decision).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, accepted=True,
            decision="approved_manual", actor_origin="operator", actor_id=actor_id,
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            review_state="approved_manual", approved_revision_id=revision_id,
        ))
        connection.execute(sa.insert(document_asset).values(
            id=asset_id, invoice_id=invoice_id, storage_key=asset_id, byte_size=5,
            media_type="application/pdf", sha256=sha256(b"asset").hexdigest(),
            validation_metadata={}, retention_state="retained",
        ))
        connection.execute(sa.insert(processing_intent).values(
            id=intent_id, invoice_id=invoice_id, intent_kind="initial",
        ))
        connection.execute(sa.insert(processing_run).values(
            id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
        ))
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post("/api/v1/session/login", headers={"Origin": ORIGIN}, json={
            "operator_identifier": "operator", "password": PASSWORD,
        })
        assert login.status_code == 200, login.text
        yield Case(
            client, invoice_id, actor_id, workspace_id, asset_id, revision_id, intent_id, run_id,
            login.json()["csrf_token"],
        )


def _rows(connection, table, column, identity):
    return connection.execute(sa.select(table).where(column == identity)).mappings().all()


def _wait_until_due(engine, case):
    with engine.connect() as connection:
        due = connection.scalar(sa.select(processing_run.c.next_attempt_at).where(processing_run.c.id == case.run_id))
        connection.execute(sa.text("SELECT pg_sleep_until(:due)"), {"due": due})


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code


@pytest.fixture
def worker(engine, case, monkeypatch):
    calls = []
    categories = [ExtractionFailureCategory.TIMEOUT]

    def convert(asset_id, _media_type):
        assert asset_id == case.asset_id
        calls.append("converted")
        return ConvertedDocument("synthetic retry invoice")

    class Extractor:
        async def extract(self, request):
            calls.append(request.document.text)
            if categories:
                return failure_fixture(categories.pop(0))
            return safe_fixture(request)

    huey = PostgresHuey(f"invoiceflow_t20_{uuid4().hex}", dsn=require_test_database_url(), blocking=False, results=False)
    try:
        pipeline = ProcessingPipeline(engine, convert=convert, extractor=Extractor())
        consume = register_processing_consumer(huey, engine, pipeline)
        monkeypatch.setattr(app.state, "processing_delivery", PostgresHueyDeliveryAdapter(huey, consume), raising=False)
        yield pipeline, huey, calls, categories
    finally:
        huey.storage.close()


def test_retry_openapi_exposes_frozen_operation():
    operation = app.openapi()["paths"][RETRY_PATH]["post"]
    assert operation["operationId"] == "retryProcessing"
    assert set(operation["responses"]) == {"202", "400", "401", "403", "404", "409", "412", "500", "503"}
    assert {"INVALID_FIELD", "DATABASE_UNAVAILABLE"} <= set(operation["x-error-codes"])
    assert "Retry-After" not in operation["responses"]["503"].get("headers", {})
    assert operation["requestBody"]["content"]["application/json"]["schema"]["required"] == ["reason"]
    assert operation["responses"]["202"]["content"]["application/json"]["schema"]["$ref"].endswith("/AutomationRun")


@pytest.mark.parametrize("submitted_reason", [REASON, REASON + "\0and a bounded suffix"], ids=["text", "nul"])
def test_retry_reserves_same_generation_after_backoff_and_worker_claims_once(
    engine, case, worker, monkeypatch, caplog, submitted_reason,
):
    pipeline, huey, calls, _ = worker
    etag = case.client.get(case.invoice_path).headers["ETag"]
    assert process_processing_run(pipeline, case.run_id).disposition == "retry_wait"
    with engine.connect() as connection:
        first, = _rows(connection, processing_attempt, processing_attempt.c.processing_run_id, case.run_id)
        due = connection.scalar(sa.select(processing_run.c.next_attempt_at).where(processing_run.c.id == case.run_id))
        assert due - first["finished_at"] >= timedelta(seconds=2)
        assert first["state"] == "retry_wait"
    with monkeypatch.context() as before_due:
        before_due.setattr(
            "app.persistence.repositories.processing_retry.database_now",
            lambda connection: due - timedelta(microseconds=1),
        )
        _assert_error(case.retry(), 409, "RETRY_NOT_ALLOWED")
        assert huey.pending() == []
    _wait_until_due(engine, case)
    before = case.client.get(case.run_path).json()
    assert before["retry_eligible"] == {"allowed": True, "reason_code": None}
    assert case.client.get(case.invoice_path).json()["action_eligibility"]["retry_processing"] == before["retry_eligible"]
    headers = case.headers(etag=etag)
    response = case.retry(headers=headers, reason=submitted_reason)
    assert response.status_code == 202, response.text
    assert REASON not in response.text
    accepted = response.json()
    assert accepted["run_id"] == str(case.run_id)
    assert accepted["processing_intent_id"] == str(case.intent_id)
    assert accepted["state"] == "retry_wait"
    assert accepted["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}
    assert response.headers["ETag"] == etag
    assert len(huey.pending()) == 1
    assert case.retry(headers=headers, reason=submitted_reason).json() == accepted
    conflict = case.retry(headers=headers, reason="Changed reason")
    _assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
    assert REASON not in conflict.text and "Changed reason" not in conflict.text
    _assert_error(case.retry(), 409, "RETRY_NOT_ALLOWED")
    assert len(huey.pending()) == 1
    with engine.connect() as connection:
        publication, = _rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id)
        assert publication["reserved_attempt_no"] == 1 and publication["state"] == "published"
        assert _rows(connection, processing_attempt, processing_attempt.c.processing_run_id, case.run_id) == [first]
        assert connection.scalar(sa.select(processing_run.c.next_attempt_at).where(processing_run.c.id == case.run_id)) == due
        audit, = connection.execute(sa.text("""
            SELECT actor_id, safe_detail FROM audit_event
            WHERE run_id = :run_id AND action = 'processing.retry_requested'
        """), {"run_id": case.run_id}).mappings().all()
        assert audit["actor_id"] == case.actor_id
        detail = audit["safe_detail"]
        assert detail["reason_present"] is True
        if "\0" in submitted_reason:
            assert detail["operator_reason_encoding"] == "json"
            assert json.loads(detail["operator_reason"]) == submitted_reason
        else:
            assert detail["operator_reason"] == submitted_reason
            assert "operator_reason_encoding" not in detail
        assert len(_rows(connection, processing_run, processing_run.c.invoice_id, case.invoice_id)) == 1
        assert len(_rows(connection, processing_intent, processing_intent.c.invoice_id, case.invoice_id)) == 1
        assert connection.scalar(sa.select(invoice.c.approved_revision_id).where(invoice.c.id == case.invoice_id)) == case.revision_id
    message = huey.dequeue()
    huey.execute(message)
    huey.execute(message)
    with engine.connect() as connection:
        first_after, second = sorted(_rows(connection, processing_attempt, processing_attempt.c.processing_run_id, case.run_id), key=lambda row: row["attempt_no"])
        assert first_after == first and second["attempt_no"] == 2
        assert second["attempt_deadline_at"] > first["attempt_deadline_at"]
        assert second["state"] == "succeeded"
    assert calls == ["converted", "synthetic retry invoice", "converted", "synthetic retry invoice"]
    assert case.retry(headers=headers, reason=submitted_reason).json()["run_id"] == str(case.run_id)
    assert huey.pending() == []
    history = case.client.get(f"{case.invoice_path}/history")
    assert history.status_code == 200
    assert REASON not in history.text
    assert REASON not in caplog.text


def test_retry_preserves_guards_and_fails_closed_for_legacy_wait(engine, case):
    good = case.headers()
    _assert_error(case.retry(headers=good | {"Origin": "https://elsewhere.test"}), 403, "CSRF_INVALID")
    _assert_error(case.retry(headers=good | {"X-CSRF-Token": "a" * 64}), 403, "CSRF_INVALID")
    _assert_error(case.retry(headers=good | {"If-Match": '"other"'}), 412, "REVISION_CONFLICT")
    _assert_error(case.retry(headers=good | {"If-Match": "*"}), 400, "INVALID_FIELD")
    _assert_error(case.retry(headers=good, reason=""), 400, "INVALID_FIELD")
    _assert_error(case.retry(run_id=uuid4()), 404, "RUN_NOT_FOUND")
    _, other_invoice, _, _, _ = seed_review_invoice(engine)
    _assert_error(case.retry(invoice_id=other_invoice), 404, "RUN_NOT_FOUND")
    other_intent, other_run = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(
            id=other_intent, invoice_id=other_invoice, intent_kind="initial",
        ))
        connection.execute(sa.insert(processing_run).values(
            id=other_run, invoice_id=other_invoice, processing_intent_id=other_intent,
        ))
        context = claim_processing_context(connection, case.run_id)
        assert context is not None
        now = database_now(connection)
        assert complete_processing_attempt(
            connection, case.run_id, context.claim.attempt_token, outcome="retry_wait", now=now, retry_at=now,
        ).accepted
    _assert_error(case.retry(invoice_id=other_invoice, run_id=other_run), 404, "RUN_NOT_FOUND")
    _assert_error(case.retry(), 409, "RETRY_NOT_ALLOWED")
    assert case.client.get(case.run_path).json()["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}
    with engine.connect() as connection:
        assert _rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id) == []


@pytest.mark.parametrize("category", ["INVALID_SCHEMA", "UNKNOWN_PROVIDER_OUTCOME"])
def test_retry_refuses_permanent_and_ambiguous_provider_outcomes(engine, case, worker, category):
    pipeline, huey, calls, categories = worker
    categories[:] = [ExtractionFailureCategory[category]]
    assert process_processing_run(pipeline, case.run_id).disposition == "failed_permanent"
    _assert_error(case.retry(), 409, "RETRY_NOT_ALLOWED")
    assert len(calls) == 2 and huey.pending() == []

    attempt, = case.client.get(case.run_path).json()["attempts"]
    assert (attempt["state"], attempt["failure_category"]) == ("failed_permanent", category)


def test_distinct_keys_compete_for_one_retry_wakeup(engine, case, worker):
    pipeline, huey, _, _ = worker
    assert process_processing_run(pipeline, case.run_id).disposition == "retry_wait"
    _wait_until_due(engine, case)
    keys = [case.headers(), case.headers()]
    start = Barrier(2, timeout=5)

    def request(headers):
        start.wait()
        return case.retry(headers=headers)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(request, keys))
    assert sorted(response.status_code for response in responses) == [202, 409]
    _assert_error(next(response for response in responses if response.status_code == 409), 409, "RETRY_NOT_ALLOWED")
    assert len(huey.pending()) == 1
    with engine.connect() as connection:
        receipts = _rows(connection, command_receipt, command_receipt.c.workspace_id, case.workspace_id)
        assert sorted(row["response_status"] for row in receipts if row["operation"] == "retryProcessing") == [202, 409]
        assert len(_rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id)) == 1


def test_failed_audit_rolls_back_reservation_and_returns_safe_database_error(engine, case, worker, monkeypatch):
    pipeline, huey, _, _ = worker
    assert process_processing_run(pipeline, case.run_id).disposition == "retry_wait"
    _wait_until_due(engine, case)
    headers = case.headers()

    def unavailable(*args, **kwargs):
        raise DatabaseTimeout("private connection detail")

    with monkeypatch.context() as failed_audit:
        failed_audit.setattr("app.application.processing_retry.append_audit_event", unavailable)
        response = case.retry(headers=headers)
    _assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert "private connection detail" not in response.text and "Retry-After" not in response.headers
    assert huey.pending() == []
    with engine.connect() as connection:
        assert _rows(connection, command_receipt, command_receipt.c.workspace_id, case.workspace_id) == []
        assert _rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id) == []
    response = case.retry(headers=headers)
    assert response.status_code == 202, response.text
    assert len(huey.pending()) == 1


def test_lost_commit_ack_recovers_reservation_for_the_dispatcher(engine, case, worker, monkeypatch):
    from app.application import processing_retry

    class LostAck(processing_retry.UnitOfWork):
        def commit(self):
            super().commit()
            raise RuntimeError("synthetic committed response loss")

    pipeline, huey, _, _ = worker
    assert process_processing_run(pipeline, case.run_id).disposition == "retry_wait"
    _wait_until_due(engine, case)
    monkeypatch.setattr(processing_retry, "UnitOfWork", LostAck)
    headers = case.headers()
    first = case.retry(headers=headers)
    assert first.status_code == 202, first.text
    assert case.retry(headers=headers).json() == first.json()
    assert huey.pending() == []
    with engine.begin() as connection:
        publication, = _rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id)
        receipt, = _rows(connection, command_receipt, command_receipt.c.workspace_id, case.workspace_id)
        assert (receipt["response_identity"], receipt["response_status"]) == (str(case.run_id), 202)
        assert publication["state"] == "reserved"
        reservations = reserve_due_publications(
            connection, run_id=case.run_id, unclaimed_republish_seconds=30,
        )
        assert [reservation.publication_id for reservation in reservations] == [publication["id"]]
    publish_reservations(engine, app.state.processing_delivery, reservations)
    assert len(huey.pending()) == 1
    huey.execute(huey.dequeue())
    assert case.client.get(case.run_path).json()["state"] == "succeeded"


def test_retry_waits_for_database_lock_then_observes_superseded_run(engine, case, worker):
    pipeline, huey, _, _ = worker
    assert process_processing_run(pipeline, case.run_id).disposition == "retry_wait"
    _wait_until_due(engine, case)
    headers = case.headers()
    locking_run = Event()

    def observe_run_lock(connection, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE OF processing_run" in statement:
            locking_run.set()

    api_engine = app.state.database_engine
    sa.event.listen(api_engine, "before_cursor_execute", observe_run_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with engine.begin() as connection:
                connection.execute(sa.select(processing_run.c.id).where(
                    processing_run.c.id == case.run_id,
                ).with_for_update())
                response = executor.submit(case.retry, headers=headers)
                assert locking_run.wait(timeout=5)
                now = database_now(connection)
                connection.execute(sa.update(processing_run).where(
                    processing_run.c.id == case.run_id,
                ).values(state="stale", updated_at=now, finished_at=now, next_attempt_at=None))
            _assert_error(response.result(timeout=10), 409, "RETRY_NOT_ALLOWED")
    finally:
        sa.event.remove(api_engine, "before_cursor_execute", observe_run_lock)
    assert huey.pending() == []
    with engine.connect() as connection:
        assert _rows(connection, queue_publication, queue_publication.c.processing_intent_id, case.intent_id) == []
