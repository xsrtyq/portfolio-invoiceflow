"""Authenticated deletion and current receipt replay on synthetic PostgreSQL data."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application import deletion as deletion_service
from app.main import app
from isolated_postgres import require_test_database_url
from app.persistence.models.core import command_receipt, document_asset, invoice, operator_account, session
from app.persistence.models.deletion import deletion_intent, deletion_tombstone
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.models.review import audit_event
from app.security.passwords import hash_password


ORIGIN = "https://deletion.test"
PASSWORD = "synthetic-deletion-test-password"
PAYLOAD = {
    "confirmation": "delete_local_invoice_content",
    "reason_code": "synthetic sensitive reason",
    "accept_local_only_if_remote_unknown": False,
}


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as database:
        yield database


@pytest.fixture
def case(engine, tmp_path: Path, monkeypatch):
    actor, invoice_id, _, workspace_id, etag = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.update(operator_account).where(operator_account.c.id == actor).values(password_hash=hash_password(PASSWORD))
        )
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login", headers={"Origin": ORIGIN},
            json={"operator_identifier": "operator", "password": PASSWORD},
        )
        assert login.status_code == 200, login.text
        path = f"/api/v1/invoices/{invoice_id}"
        read = client.get(path)
        assert read.status_code == 200 and read.headers["etag"] == etag
        yield SimpleNamespace(
            app=app, client=client, actor=actor, invoice_id=invoice_id, workspace_id=workspace_id,
            path=path, headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": login.json()["csrf_token"],
                "X-Idempotency-Key": str(uuid4()),
                "If-Match": read.headers["etag"],
            },
        )


def _delete(case, *, path=None, headers=None, payload=None):
    return case.client.request(
        "DELETE", case.path if path is None else path,
        headers=case.headers if headers is None else headers,
        json=PAYLOAD if payload is None else payload,
    )


def _receipt(connection, case):
    return connection.execute(sa.select(command_receipt).where(
        command_receipt.c.workspace_id == case.workspace_id,
        command_receipt.c.operation == "deleteInvoice",
    )).mappings().one_or_none()


@pytest.mark.parametrize(("header", "value", "status", "code"), [
    ("Origin", "https://other.test", 403, "CSRF_INVALID"),
    ("Origin", None, 403, "CSRF_INVALID"),
    ("X-CSRF-Token", "wrong", 403, "CSRF_INVALID"),
    ("X-CSRF-Token", None, 403, "CSRF_INVALID"),
    ("X-Idempotency-Key", None, 400, "INVALID_FIELD"),
    ("X-Idempotency-Key", "bad-key", 400, "INVALID_FIELD"),
    ("If-Match", None, 400, "INVALID_FIELD"),
    ("If-Match", 'W/"weak"', 400, "INVALID_FIELD"),
])
def test_mutation_guards_reject_without_receipt(engine, case, header, value, status, code):
    headers = case.headers.copy()
    if value is None:
        del headers[header]
    else:
        headers[header] = value
    response = _delete(case, headers=headers)
    assert (response.status_code, response.json()["code"]) == (status, code)
    with engine.connect() as connection:
        assert _receipt(connection, case) is None


def test_missing_and_expired_sessions_cannot_admit(engine, case):
    with TestClient(case.app, base_url=ORIGIN) as anonymous:
        response = anonymous.request("DELETE", case.path, headers=case.headers, json=PAYLOAD)
    assert (response.status_code, response.json()["code"]) == (401, "SESSION_REQUIRED")
    with engine.begin() as connection:
        connection.execute(sa.update(session).where(
            session.c.operator_id == case.actor,
        ).values(revoked_at=sa.func.now()))
    response = _delete(case)
    assert (response.status_code, response.json()["code"]) == (401, "SESSION_EXPIRED")
    with engine.connect() as connection:
        assert _receipt(connection, case) is None


@pytest.mark.parametrize("payload", [
    {**PAYLOAD, "confirmation": "DELETE"},
    {**PAYLOAD, "reason_code": ""},
    {**PAYLOAD, "reason_code": "x" * 65},
    {**PAYLOAD, "accept_local_only_if_remote_unknown": "false"},
    {**PAYLOAD, "unexpected": True},
    {key: value for key, value in PAYLOAD.items() if key != "accept_local_only_if_remote_unknown"},
])
def test_delete_body_is_exact_and_strict(engine, case, payload):
    response = _delete(case, payload=payload)
    assert (response.status_code, response.json()["code"]) == (400, "INVALID_FIELD")
    with engine.connect() as connection:
        assert _receipt(connection, case) is None


def test_stale_etag_returns_real_current_validator(engine, case):
    response = _delete(case, headers={**case.headers, "If-Match": '"stale"'})
    assert (response.status_code, response.json()["code"]) == (412, "REVISION_CONFLICT")
    assert response.headers["etag"] == response.json()["current_etag"] == case.headers["If-Match"]
    with engine.connect() as connection:
        assert _receipt(connection, case)["response_identity"] == "REVISION_CONFLICT"
        assert connection.scalar(sa.select(invoice.c.lifecycle).where(invoice.c.id == case.invoice_id)) == "active"
        assert connection.scalar(sa.select(deletion_intent.c.id).where(
            deletion_intent.c.invoice_id == case.invoice_id,
        )) is None


def test_cross_workspace_invoice_cannot_be_admitted(engine, case):
    _, other_id, _, _, other_etag = seed_review_invoice(engine)
    response = _delete(case, path=f"/api/v1/invoices/{other_id}", headers={**case.headers, "If-Match": other_etag})
    assert (response.status_code, response.json()["code"]) == (404, "INVOICE_NOT_FOUND")
    assert "etag" not in response.headers
    with engine.connect() as connection:
        assert connection.scalar(sa.select(invoice.c.lifecycle).where(invoice.c.id == other_id)) == "active"


def test_active_processing_is_rejected_by_durable_guard(engine, case):
    with engine.begin() as connection:
        intent_id = uuid4()
        connection.execute(sa.insert(processing_intent).values(
            id=intent_id, invoice_id=case.invoice_id, intent_kind="initial",
        ))
        connection.execute(sa.insert(processing_run).values(
            id=uuid4(), invoice_id=case.invoice_id, processing_intent_id=intent_id, state="pending",
        ))
    current = case.client.get(case.path)
    assert current.json()["action_eligibility"]["delete"] == {"allowed": False, "reason_code": "ACTIVE_WORK"}
    response = _delete(case, headers={**case.headers, "If-Match": current.headers["etag"]})
    assert (response.status_code, response.json()["code"]) == (409, "ACTIVE_WORK")
    with engine.connect() as connection:
        assert _receipt(connection, case)["response_identity"] == "ACTIVE_WORK"
        assert connection.scalar(sa.select(invoice.c.lifecycle).where(invoice.c.id == case.invoice_id)) == "active"


def test_acceptance_has_safe_receipt_and_pending_reads_are_redacted(engine, case, tmp_path):
    asset_id, intent_id, run_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(document_asset).values(
            id=asset_id, invoice_id=case.invoice_id, storage_key=asset_id,
            media_type="application/pdf", byte_size=1, sha256="d" * 64,
            validation_metadata={}, retention_state="retained",
        ))
        connection.execute(sa.insert(processing_intent).values(
            id=intent_id, invoice_id=case.invoice_id, intent_kind="initial",
        ))
        connection.execute(sa.insert(processing_run).values(
            id=run_id, invoice_id=case.invoice_id, processing_intent_id=intent_id,
            state="succeeded", finished_at=sa.func.now(),
        ))
    (tmp_path / "documents" / "assets" / str(asset_id)).write_bytes(b"x")
    assert case.client.get(f"{case.path}/document").content == b"x"
    run_path = f"/api/v1/automation-runs/{run_id}"
    assert case.client.get(run_path).status_code == 200
    headers = {**case.headers, "If-Match": case.client.get(case.path).headers["etag"]}

    response = _delete(case, headers=headers)
    assert response.status_code == 202, response.text
    accepted = response.json()
    request_id = UUID(accepted["deletion_request_id"])
    assert accepted == {
        "deletion_request_id": str(request_id), "invoice_id": str(case.invoice_id),
        "state": "deletion_pending", "remote_state_unknown": False, "failure_code": None,
    }
    assert response.headers["cache-control"] == "private, no-store"

    with engine.connect() as connection:
        intent = connection.execute(sa.select(deletion_intent).where(
            deletion_intent.c.invoice_id == case.invoice_id,
        )).mappings().one()
        receipt = _receipt(connection, case)
        audit = connection.execute(sa.select(audit_event).where(
            audit_event.c.invoice_id == case.invoice_id,
        )).mappings().one()
        assert intent["reason_code"] == "operator_requested" and intent["id"] == request_id
        assert receipt["response_identity"] == str(request_id) and receipt["response_status"] == 202
        assert len(receipt["request_hash"]) == 64 and PAYLOAD["reason_code"] not in str(audit)
        assert connection.scalar(sa.select(document_asset.c.retention_state).where(
            document_asset.c.id == asset_id,
        )) == "deletion_pending"

    current = case.client.get(case.path)
    assert current.headers["etag"] == response.headers["etag"] != headers["If-Match"]
    detail = current.json()
    assert detail["state_axes"]["lifecycle"] == "deletion_pending"
    assert detail["current_revision_id"] is detail["approved_revision_id"] is detail["current_revision"] is None
    assert detail["findings"] == detail["evidence"] == detail["runs"] == detail["external_effects"] == []
    assert detail["completed"] is False and not any(value["allowed"] for value in detail["action_eligibility"].values())
    assert "Acme" not in current.text and "A-1" not in current.text
    listing = case.client.get("/api/v1/invoices", params={"lifecycle": "deletion_pending"}).json()
    pending, = listing["items"]
    assert pending["vendor_name"] is pending["invoice_number"] is None
    assert case.client.get("/api/v1/invoices", params={"q": "Acme"}).json()["items"] == []
    assert case.client.get(f"{case.path}/history").status_code == 404
    assert case.client.get(f"{case.path}/document").json()["code"] == "DOCUMENT_NOT_RETAINED"
    assert case.client.get(run_path).json()["code"] == "RUN_NOT_FOUND"
    assert case.client.get("/api/v1/automation-runs", params={"invoice_id": str(case.invoice_id)}).json()["items"] == []
    assert (tmp_path / "documents" / "assets" / str(asset_id)).read_bytes() == b"x"

    replay = _delete(case, headers=headers)
    assert replay.status_code == 202 and replay.json() == accepted
    assert replay.headers["etag"] == current.headers["etag"]
    conflict = _delete(case, headers=headers, payload={**PAYLOAD, "reason_code": "different"})
    assert (conflict.status_code, conflict.json()["code"]) == (409, "IDEMPOTENCY_CONFLICT")
    new_key = _delete(case, headers={**headers, "If-Match": current.headers["etag"], "X-Idempotency-Key": str(uuid4())})
    assert (new_key.status_code, new_key.json()["code"]) == (409, "STATE_CONFLICT")


def test_replay_observes_retry_and_final_tombstone(engine, case):
    from app.persistence.repositories.deletion import claim_deletion, finish_deletion, retry_deletion

    first = _delete(case)
    assert first.status_code == 202, first.text
    request_id = UUID(first.json()["deletion_request_id"])
    with engine.begin() as connection:
        claim = claim_deletion(connection, deletion_request_id=request_id, lease_duration=timedelta(seconds=30))
        assert claim is not None and retry_deletion(connection, claim, delay=timedelta())
    failed = _delete(case)
    assert failed.status_code == 202
    assert failed.json() == {**first.json(), "state": "deletion_failed", "failure_code": "DELETION_FAILED"}

    with engine.begin() as connection:
        claim = claim_deletion(connection, deletion_request_id=request_id, lease_duration=timedelta(seconds=30))
        assert claim is not None and finish_deletion(connection, claim, absent_target_ids=[])
    done = _delete(case)
    assert done.status_code == 202
    assert done.json() == {**first.json(), "state": "deleted"}
    assert done.headers["etag"] != first.headers["etag"]
    assert _delete(case).headers["etag"] == done.headers["etag"]
    assert case.client.get(case.path).json()["code"] == "INVOICE_DELETED"
    assert case.client.get("/api/v1/invoices").json()["items"] == []
    fresh = _delete(case, headers={**case.headers, "If-Match": done.headers["etag"], "X-Idempotency-Key": str(uuid4())})
    assert (fresh.status_code, fresh.json()["code"]) == (404, "INVOICE_NOT_FOUND")
    with engine.connect() as connection:
        tombstone = connection.execute(sa.select(deletion_tombstone).where(
            deletion_tombstone.c.invoice_id == case.invoice_id,
        )).mappings().one()
        assert tombstone["reason_code"] == "operator_requested"


def test_lost_commit_acknowledgement_recovers_one_accepted_deletion(engine, case, monkeypatch):
    class CommitThenDisconnect(deletion_service.UnitOfWork):
        def commit(self):
            super().commit()
            raise ConnectionError("synthetic lost acknowledgement")

    monkeypatch.setattr(deletion_service, "UnitOfWork", CommitThenDisconnect)
    first = _delete(case)
    assert first.status_code == 202, first.text
    replay = _delete(case)
    assert replay.json() == first.json()
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(deletion_intent).where(
            deletion_intent.c.invoice_id == case.invoice_id,
        )) == 1
    assert case.client.get(case.path).json()["state_version"] == 2


def test_concurrent_same_key_returns_one_durable_request(engine, case):
    start = Barrier(2)

    def delete_together():
        start.wait(timeout=5)
        return _delete(case)

    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(delete_together)
        second = threads.submit(delete_together)
        responses = first.result(timeout=10), second.result(timeout=10)
    assert {result.status_code for result in responses} == {202}
    assert responses[0].json() == responses[1].json()
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(deletion_intent).where(
            deletion_intent.c.invoice_id == case.invoice_id,
        )) == 1
    assert case.client.get(case.path).json()["state_version"] == 2


def test_unknown_commit_without_receipt_reports_503(engine, case, monkeypatch):
    class CommitNeverReachedDatabase(deletion_service.UnitOfWork):
        def commit(self):
            self.rollback()
            raise ConnectionError("synthetic failure before commit submission")

    with monkeypatch.context() as fault:
        fault.setattr(deletion_service, "UnitOfWork", CommitNeverReachedDatabase)
        unavailable = _delete(case)
    assert (unavailable.status_code, unavailable.json()["code"]) == (503, "DATABASE_UNAVAILABLE")
    with engine.connect() as connection:
        assert _receipt(connection, case) is None
        assert connection.scalar(sa.select(invoice.c.lifecycle).where(invoice.c.id == case.invoice_id)) == "active"
    retry = _delete(case)
    assert retry.status_code == 202 and retry.json()["state"] == "deletion_pending"


def test_deletion_openapi_declares_request_and_operational_errors(case):
    operation = case.app.openapi()["paths"]["/api/v1/invoices/{invoice_id}"]["delete"]
    assert operation["operationId"] == "deleteInvoice"
    assert set(operation["responses"]) == {"202", "400", "401", "403", "404", "409", "412", "500", "503"}
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["required"]) == set(PAYLOAD)
    assert schema["properties"]["accept_local_only_if_remote_unknown"]["type"] == "boolean"
    assert operation["responses"]["202"]["content"]["application/json"]["schema"]["$ref"].endswith("/DeletionStatus")
    assert "ETag" in operation["responses"]["202"]["headers"]
