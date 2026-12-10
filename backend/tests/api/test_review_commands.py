from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
import sqlalchemy as sa
import pytest

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.queries import ReadProjectionService
from app.application.review_commands import ReviewCommandError, ReviewCommandService
from app.main import app
from app.persistence.models.core import command_receipt, extraction_revision, invoice, operator_account
from app.persistence.models.effects import (
    external_effect, external_effect_attempt, integration_configuration, integration_configuration_version,
)
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.models.review import audit_event, duplicate_disposition, review_decision, validation_finding
from app.security.passwords import hash_password
from isolated_postgres import require_test_database_url


EDIT_FIELDS = {
    "vendor_name": "Acme", "invoice_number": "A-2", "invoice_date": "2026-08-30",
    "currency": "USD", "total": "12.00",
}


@pytest.fixture
def review_http(engine, monkeypatch, tmp_path):
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    password = "synthetic-review-test-password"
    with engine.begin() as connection:
        connection.execute(
            sa.update(operator_account).where(operator_account.c.id == actor_id)
            .values(password_hash=hash_password(password))
        )
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", "https://review.test")
    monkeypatch.setenv("INVOICEFLOW_READ_CURSOR_SIGNING_KEY", "synthetic-review-cursor-key-32-bytes-long")
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(app, base_url="https://review.test") as client:
        login = client.post("/api/v1/session/login", headers={"Origin": "https://review.test"}, json={
            "operator_identifier": "operator", "password": password,
        })
        assert login.status_code == 200
        yield client, invoice_id, revision_id, workspace_id, etag, login.json()["csrf_token"]


def _headers(etag: str, csrf: str, key: str | None = None) -> dict[str, str]:
    return {"Origin": "https://review.test", "If-Match": etag, "X-CSRF-Token": csrf,
            "X-Idempotency-Key": str(uuid4()) if key is None else key}


@pytest.mark.parametrize("endpoint", ["approve", "duplicate-resolution"])
def test_mounted_review_invalid_header_and_body_use_frozen_errors(review_http, engine, endpoint):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    headers = _headers(etag, csrf)
    body = {"revision_id": str(revision_id)}
    if endpoint == "duplicate-resolution":
        body.update(finding_id=str(uuid4()), duplicate_evidence_hash="a" * 64, resolution="confirm_duplicate")
    missing_header = dict(headers)
    del missing_header["If-Match"]
    response = client.post(f"/api/v1/invoices/{invoice_id}/{endpoint}", headers=missing_header, json=body)
    assert (response.status_code, response.json()["code"]) == (400, "INVALID_FIELD")
    malformed_header = {**headers, "X-Idempotency-Key": "not-a-uuid"}
    response = client.post(f"/api/v1/invoices/{invoice_id}/{endpoint}", headers=malformed_header, json=body)
    assert (response.status_code, response.json()["code"]) == (400, "INVALID_FIELD")
    response = client.post(f"/api/v1/invoices/{invoice_id}/{endpoint}", headers=headers, json={})
    assert (response.status_code, response.json()["code"]) == (422, "INVALID_FIELD")
    with engine.connect() as connection:
        assert connection.execute(sa.select(sa.func.count()).select_from(command_receipt).where(
            command_receipt.c.workspace_id == workspace_id,
        )).scalar_one() == 0


def test_mounted_history_invalid_page_size_uses_frozen_error(review_http):
    client, invoice_id, _, _, _, _ = review_http
    response = client.get(f"/api/v1/invoices/{invoice_id}/history", params={"page_size": "invalid"})
    assert (response.status_code, response.json()["code"]) == (400, "INVALID_FILTER")


def _enable_mock_sheets(engine, workspace_id):
    configuration_id = uuid4()
    mapping = {key: key for key in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )}
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(
            id=configuration_id, workspace_id=workspace_id, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=configuration_id, version=1, workspace_id=workspace_id, mode="mock",
            enabled=True, spreadsheet_id="synthetic-sheet", worksheet_id="synthetic-tab",
            mapping_version=1, column_mapping=mapping,
        ))


def test_http_lost_edit_response_replays_latest_detail_and_keeps_original_receipt(review_http, engine):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    path = f"/api/v1/invoices/{invoice_id}"
    operations = client.get("/openapi.json").json()["paths"]
    assert operations["/api/v1/invoices/{invoice_id}/revision"]["patch"]["operationId"] == "editInvoiceRevision"
    assert operations["/api/v1/invoices/{invoice_id}/duplicate-resolution"]["post"]["operationId"] == "resolveDuplicate"
    assert operations["/api/v1/invoices/{invoice_id}/approve"]["post"]["operationId"] == "approveInvoice"
    key = str(uuid4())
    original_headers = _headers(etag, csrf, key)
    original_body = {"base_revision_id": str(revision_id), "fields": EDIT_FIELDS}
    first = client.patch(f"{path}/revision", headers=original_headers, json=original_body)
    assert first.status_code == 200
    original_detail = client.get(path).json()
    original_revision = original_detail["current_revision_id"]
    assert first.json() == original_detail
    assert first.json()["current_revision"]["fields"]["invoice_number"] == "A-2"

    changed = client.patch(f"{path}/revision", headers=_headers(first.headers["etag"], csrf), json={
        "base_revision_id": original_revision, "fields": {**EDIT_FIELDS, "invoice_number": "A-3"},
    })
    assert changed.status_code == 200
    latest = client.get(path)
    replay = client.patch(f"{path}/revision", headers=original_headers, json=original_body)
    assert replay.status_code == first.status_code
    assert replay.json() == latest.json() == changed.json()
    assert replay.headers["etag"] == latest.headers["etag"] != first.headers["etag"]
    assert replay.json()["current_revision"]["fields"]["invoice_number"] == "A-3"
    stale = client.patch(f"{path}/revision", headers=_headers(etag, csrf), json=original_body)
    assert stale.status_code == 412
    assert stale.json()["code"] == "REVISION_CONFLICT"
    assert stale.headers["etag"] == stale.json()["current_etag"] == latest.headers["etag"]
    mismatch = client.patch(f"{path}/revision", headers=original_headers, json={
        **original_body, "fields": {**EDIT_FIELDS, "invoice_number": "unmatched"},
    })
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert mismatch.headers["etag"] == latest.headers["etag"]
    another_target = client.patch(f"/api/v1/invoices/{uuid4()}/revision",
                                  headers=original_headers, json=original_body)
    assert another_target.status_code == 409
    assert another_target.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert "etag" not in another_target.headers

    with engine.connect() as connection:
        receipt = connection.execute(sa.select(command_receipt).where(
            command_receipt.c.workspace_id == workspace_id, command_receipt.c.idempotency_key == key,
        )).mappings().one()
        count = connection.execute(sa.text("SELECT count(*) FROM extraction_revision WHERE invoice_id = :id"), {"id": invoice_id}).scalar_one()
    assert receipt["response_identity"] == f"invoice:{invoice_id}:revision:{original_revision}"
    assert receipt["response_status"] == 200
    assert count == 3


@pytest.mark.parametrize("invalid", [
    "missing_total", "null_total", "number_total", "numeric_exponent", "timestamp_date",
    "bad_key", "compact_key", "wildcard", "weak_etag", "list_etag",
])
def test_http_contract_rejects_invalid_body_or_precondition_without_receipt(review_http, engine, invalid):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    headers = _headers(etag, csrf)
    fields = dict(EDIT_FIELDS)
    if invalid == "missing_total":
        del fields["total"]
    elif invalid == "null_total":
        fields["total"] = None
    elif invalid == "number_total":
        fields["total"] = 12
    elif invalid == "numeric_exponent":
        fields["total"] = "1.2e1"
    elif invalid == "timestamp_date":
        fields["invoice_date"] = "2026-08-30T00:00:00Z"
    elif invalid == "bad_key":
        headers["X-Idempotency-Key"] = "not-a-uuid"
    elif invalid == "compact_key":
        headers["X-Idempotency-Key"] = uuid4().hex
    elif invalid == "wildcard":
        headers["If-Match"] = "*"
    elif invalid == "weak_etag":
        headers["If-Match"] = f"W/{etag}"
    else:
        headers["If-Match"] = f'{etag}, "another"'
    response = client.patch(f"/api/v1/invoices/{invoice_id}/revision", headers=headers, json={
        "base_revision_id": str(revision_id), "fields": fields,
    })
    assert response.status_code == (400 if invalid in {"bad_key", "compact_key", "wildcard", "weak_etag", "list_etag"} else 422)
    assert response.json()["code"] == "INVALID_FIELD"
    with engine.connect() as connection:
        count = connection.execute(sa.select(sa.func.count()).select_from(command_receipt).where(
            command_receipt.c.workspace_id == workspace_id,
        )).scalar_one()
    assert count == 0


def test_http_nullable_machine_candidate_cannot_approve_or_create_effect(review_http, engine):
    client, invoice_id, _, workspace_id, _, csrf = review_http
    _enable_mock_sheets(engine, workspace_id)
    revision_id, intent_id, run_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(
            id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="pending",
        ))
        connection.execute(sa.insert(extraction_revision).values(
            id=revision_id, invoice_id=invoice_id, revision_sequence=2, origin="machine",
            run_id=run_id, fields={**EDIT_FIELDS, "total": None},
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=revision_id))
    path = f"/api/v1/invoices/{invoice_id}"
    detail = client.get(path)
    assert detail.status_code == 200
    assert detail.json()["current_revision"]["fields"]["total"] is None
    headers = _headers(detail.headers["etag"], csrf)
    for _ in range(2):
        blocked = client.post(f"{path}/approve", headers=headers, json={"revision_id": str(revision_id)})
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "APPROVAL_BLOCKED"
        assert blocked.headers["etag"] == blocked.json()["current_etag"] == detail.headers["etag"]
    with engine.connect() as connection:
        assert connection.execute(sa.select(review_decision.c.id).where(review_decision.c.invoice_id == invoice_id)).all() == []
        assert connection.execute(sa.select(external_effect.c.effect_id).where(external_effect.c.invoice_id == invoice_id)).all() == []


@pytest.mark.parametrize("change_evidence", [False, True])
def test_http_edit_recomputes_duplicate_and_invalidates_previous_disposition(review_http, engine, change_evidence):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    other_invoice, other_revision = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(invoice).values(id=other_invoice, workspace_id=workspace_id))
        connection.execute(sa.insert(extraction_revision).values(
            id=other_revision, invoice_id=other_invoice, revision_sequence=1, origin="human",
            fields=EDIT_FIELDS, normalized_vendor_name="acme", normalized_invoice_number="a-2",
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == other_invoice).values(current_revision_id=other_revision))
    path = f"/api/v1/invoices/{invoice_id}"
    edited = client.patch(f"{path}/revision", headers=_headers(etag, csrf), json={
        "base_revision_id": str(revision_id), "fields": EDIT_FIELDS,
    })
    assert edited.status_code == 200
    edited_revision = edited.json()["current_revision_id"]
    finding, = [f for f in edited.json()["findings"] if f["finding_type"] == "possible_duplicate"]
    assert finding["blocking"]
    assert finding["disposition"] == "unresolved"
    assert not edited.json()["action_eligibility"]["approve"]["allowed"]
    pending_queue = _review_queue_item(client, invoice_id, finding_type="possible_duplicate")
    assert pending_queue["duplicate_state"] == "unresolved"
    assert pending_queue["blocking_findings"] == [finding]
    distinct_payload = {
        "revision_id": edited_revision, "finding_id": finding["finding_id"],
        "duplicate_evidence_hash": finding["evidence_hash"],
        "resolution": "mark_distinct", "reason": "Two legitimate synthetic invoices",
    }
    distinct = client.post(f"{path}/duplicate-resolution", headers=_headers(edited.headers["etag"], csrf), json=distinct_payload)
    assert distinct.status_code == 200
    assert distinct.json()["approved_revision_id"] is None
    assert distinct.json()["action_eligibility"]["approve"]["allowed"]
    assert not distinct.json()["action_eligibility"]["resolve_duplicate"]["allowed"]
    current = client.get(path)
    assert current.status_code == 200
    assert current.json() == distinct.json()
    assert current.json()["findings"] == [
        {**item, "disposition": "marked_distinct", "blocking": False}
        if item["finding_id"] == finding["finding_id"] else item
        for item in edited.json()["findings"]
    ]
    distinct_queue = _review_queue_item(client, invoice_id)
    assert distinct_queue["duplicate_state"] == "marked_distinct"
    assert distinct_queue["blocking_findings"] == []
    assert _review_queue_item(client, invoice_id, finding_type="possible_duplicate") is None

    if change_evidence:
        added_invoice = uuid4()
        with engine.begin() as connection:
            connection.execute(sa.insert(invoice).values(id=added_invoice, workspace_id=workspace_id))
            connection.execute(sa.insert(extraction_revision).values(
                id=uuid4(), invoice_id=added_invoice, revision_sequence=1, origin="human",
                fields=EDIT_FIELDS, normalized_vendor_name="acme", normalized_invoice_number="a-2",
            ))

    later = client.patch(f"{path}/revision", headers=_headers(distinct.headers["etag"], csrf), json={
        "base_revision_id": edited_revision, "fields": {**EDIT_FIELDS, "total": "13.00"},
    })
    assert later.status_code == 200
    later_revision = later.json()["current_revision_id"]
    later_finding, = [f for f in later.json()["findings"] if f["finding_type"] == "possible_duplicate"]
    assert later_finding["revision_id"] == later_revision != edited_revision
    assert (later_finding["evidence_hash"] != finding["evidence_hash"]) == change_evidence
    assert later_finding["disposition"] == "unresolved"
    assert later_finding["blocking"]
    assert not later.json()["action_eligibility"]["approve"]["allowed"]
    assert later.json()["action_eligibility"]["resolve_duplicate"]["allowed"]
    later_queue = _review_queue_item(client, invoice_id, finding_type="possible_duplicate")
    assert later_queue["duplicate_state"] == "unresolved"
    assert later_queue["blocking_findings"] == [later_finding]
    stale = client.post(f"{path}/duplicate-resolution", headers=_headers(later.headers["etag"], csrf), json=distinct_payload)
    assert stale.status_code == 409
    assert stale.json()["code"] == "DUPLICATE_FINDING_NOT_CURRENT"
    blocked = client.post(f"{path}/approve", headers=_headers(later.headers["etag"], csrf),
                          json={"revision_id": later_revision})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "DUPLICATE_UNRESOLVED"
    with engine.connect() as connection:
        original = connection.execute(sa.select(
            validation_finding.c.blocking, validation_finding.c.disposition,
        ).where(validation_finding.c.id == finding["finding_id"])).one()
        assert original == (True, "unresolved")
        disposition = connection.execute(sa.select(
            duplicate_disposition.c.revision_id, duplicate_disposition.c.duplicate_evidence_hash,
            duplicate_disposition.c.resolution,
        ).where(duplicate_disposition.c.invoice_id == invoice_id)).one()
        assert (str(disposition.revision_id), disposition.duplicate_evidence_hash, disposition.resolution) == (
            edited_revision, finding["evidence_hash"], "mark_distinct",
        )


def _review_queue_item(client, invoice_id, **filters):
    response = client.get("/api/v1/review-queue", params=filters)
    assert response.status_code == 200
    return next((item for item in response.json()["items"] if item["invoice_id"] == str(invoice_id)), None)


@pytest.mark.parametrize("read_path", ["detail", "queue"])
def test_http_read_keeps_one_snapshot_when_duplicate_is_resolved_mid_read(
    review_http, engine, monkeypatch, read_path,
):
    client, invoice_id, revision_id, workspace_id, _, _ = review_http
    finding_id, evidence_hash = uuid4(), "3" * 64
    with engine.begin() as connection:
        actor_id = connection.scalar(sa.select(operator_account.c.id).where(
            operator_account.c.workspace_id == workspace_id,
        ))
        connection.execute(sa.insert(validation_finding).values(
            id=finding_id, invoice_id=invoice_id, revision_id=revision_id, finding_type="possible_duplicate",
            severity="error", blocking=True, evidence_hash=evidence_hash, message="Synthetic duplicate evidence",
        ))
    endpoint = f"/api/v1/invoices/{invoice_id}"
    before = client.get(endpoint)
    assert before.status_code == 200
    before_etag = before.headers["etag"]
    (finding,) = before.json()["findings"]
    assert finding["disposition"] == "unresolved"

    read_findings = ReadProjectionService._findings
    applied = False

    def findings_then_resolve(connection, owner_id, current_revision, *, blocking_only=False):
        nonlocal applied
        findings = read_findings(connection, owner_id, current_revision, blocking_only=blocking_only)
        if owner_id == invoice_id and not applied:
            ReviewCommandService(engine).resolve_duplicate(
                actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=before_etag,
                revision_id=revision_id, finding_id=finding_id, duplicate_evidence_hash=evidence_hash,
                resolution="mark_distinct", reason="Different synthetic purchases",
            )
            applied = True
        return findings

    monkeypatch.setattr(ReadProjectionService, "_findings", staticmethod(findings_then_resolve))
    if read_path == "detail":
        result = client.get(endpoint)
        assert result.status_code == 200
        assert result.headers["etag"] == before_etag
        assert result.json()["findings"] == [finding]
        assert not result.json()["action_eligibility"]["approve"]["allowed"]
        assert result.json()["action_eligibility"]["resolve_duplicate"]["allowed"]
    else:
        result = _review_queue_item(client, invoice_id)
        assert result["blocking_findings"] == [finding]
        assert result["duplicate_state"] == "unresolved"
    assert applied
    refreshed = client.get(endpoint)
    assert refreshed.status_code == 200
    assert refreshed.headers["etag"] != before_etag
    assert refreshed.json()["findings"] == [{**finding, "disposition": "marked_distinct", "blocking": False}]
    assert refreshed.json()["action_eligibility"]["approve"]["allowed"]


@pytest.mark.parametrize("effect_state", ["intended", "retry_wait", "claimed"])
def test_http_confirm_duplicate_preserves_history_and_cancels_only_unclaimed(review_http, engine, effect_state):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    _enable_mock_sheets(engine, workspace_id)
    path = f"/api/v1/invoices/{invoice_id}"
    approve_headers = _headers(etag, csrf)
    approved = client.post(f"{path}/approve", headers=approve_headers, json={"revision_id": str(revision_id)})
    assert approved.status_code == 200
    assert approved.json() == client.get(path).json()
    assert approved.json()["approved_revision_id"] == str(revision_id)
    (effect,) = approved.json()["external_effects"]
    assert effect["state"] == "intended"
    finding_id, finding_hash = uuid4(), "1" * 64
    with engine.begin() as connection:
        connection.execute(sa.insert(validation_finding).values(
            id=finding_id, invoice_id=invoice_id, revision_id=revision_id, finding_type="possible_duplicate",
            severity="error", blocking=True, evidence_hash=finding_hash, message="Synthetic duplicate evidence",
        ))
        effect_row = connection.execute(sa.select(external_effect).where(
            external_effect.c.effect_id == effect["effect_id"],
        )).mappings().one()
        due = datetime.now(UTC) + timedelta(minutes=1)
        if effect_state == "retry_wait":
            connection.execute(sa.update(external_effect).where(
                external_effect.c.effect_id == effect["effect_id"],
            ).values(state="retry_wait", next_attempt_at=due))
        elif effect_state == "claimed":
            token = uuid4()
            frozen = {key: effect_row[key] for key in (
                "effect_id", "configuration_id", "configuration_version", "destination_id",
                "mapping_version", "spreadsheet_id", "worksheet_id", "payload_hash",
            )}
            connection.execute(sa.insert(external_effect_attempt).values(
                id=uuid4(), attempt_no=1, attempt_token=token, lease_expires_at=due, **frozen,
            ))
            connection.execute(sa.update(external_effect).where(
                external_effect.c.effect_id == effect["effect_id"],
            ).values(state="claimed", current_attempt_no=1, current_attempt_token=token, lease_expires_at=due))
    before = client.get(path)
    headers = _headers(before.headers["etag"], csrf)
    payload = {"revision_id": str(revision_id), "finding_id": str(finding_id),
               "duplicate_evidence_hash": finding_hash, "resolution": "confirm_duplicate"}
    confirmed = client.post(f"{path}/duplicate-resolution", headers=headers, json=payload)
    assert confirmed.status_code == 200
    current = client.get(path)
    assert confirmed.json() == current.json()
    assert confirmed.headers["etag"] == current.headers["etag"]
    assert current.json()["approved_revision_id"] is None
    assert current.json()["current_revision_id"] == str(revision_id)
    assert current.json()["state_axes"]["review_state"] == "duplicate_confirmed"
    assert not current.json()["action_eligibility"]["approve"]["allowed"]
    assert not current.json()["action_eligibility"]["resolve_duplicate"]["allowed"]
    duplicate, = current.json()["findings"]
    assert duplicate["finding_id"] == str(finding_id)
    assert duplicate["disposition"] == "duplicate_confirmed"
    assert duplicate["blocking"]
    confirmed_queue = _review_queue_item(client, invoice_id)
    assert confirmed_queue["duplicate_state"] == "confirmed"
    assert confirmed_queue["blocking_findings"] == []
    replayed = client.post(f"{path}/duplicate-resolution", headers=headers, json=payload)
    assert replayed.status_code == 200
    assert replayed.json() == current.json()
    approval_replay = client.post(f"{path}/approve", headers=approve_headers, json={"revision_id": str(revision_id)})
    assert approval_replay.status_code == 200
    assert approval_replay.json() == current.json()
    rejected = client.post(f"{path}/duplicate-resolution", headers=_headers(current.headers["etag"], csrf), json=payload)
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "DUPLICATE_FINDING_NOT_CURRENT"
    assert rejected.headers["etag"] == current.headers["etag"]
    blocked = client.post(f"{path}/approve", headers=_headers(current.headers["etag"], csrf),
                          json={"revision_id": str(revision_id)})
    assert (blocked.status_code, blocked.json()["code"]) == (409, "DUPLICATE_UNRESOLVED")
    with engine.connect() as connection:
        states = connection.execute(sa.select(external_effect.c.state, external_effect.c.next_attempt_at).where(
            external_effect.c.effect_id == effect["effect_id"],
        )).one()
        assert states == ("claimed" if effect_state == "claimed" else "cancelled", None)
        disposition_id = connection.execute(sa.select(duplicate_disposition.c.id).where(
            duplicate_disposition.c.invoice_id == invoice_id,
        )).scalar_one()
        decision_id = connection.execute(sa.select(review_decision.c.id).where(
            review_decision.c.invoice_id == invoice_id,
        )).scalar_one()
        receipts = dict(connection.execute(sa.select(command_receipt.c.operation, command_receipt.c.response_identity).where(
            command_receipt.c.workspace_id == workspace_id, command_receipt.c.state == "completed",
        )).all())
        identity = f"invoice:{invoice_id}:revision:{revision_id}"
        assert receipts == {
            "resolveDuplicate": f"{identity}:disposition:{disposition_id}",
            "approveInvoice": f"{identity}:decision:{decision_id}",
        }
        assert len(connection.execute(sa.select(audit_event.c.id).where(
            audit_event.c.invoice_id == invoice_id, audit_event.c.action == "invoice.duplicate_resolved",
        )).all()) == 1


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


def test_approve_replays_one_durable_decision_and_preserves_strong_etag(engine) -> None:
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    service = ReviewCommandService(engine)
    key = str(uuid4())
    first = service.approve(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=key, if_match=etag, revision_id=revision_id, decision_note="checked")
    replay = service.approve(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=key, if_match=etag, revision_id=revision_id, decision_note="checked")
    assert first.revision_id == replay.revision_id == revision_id
    assert replay.replayed is True
    assert first.etag == replay.etag
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM review_decision WHERE invoice_id = :invoice_id"), {"invoice_id": invoice_id}).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM command_receipt WHERE workspace_id = :workspace_id AND state = 'completed'"), {"workspace_id": workspace_id}).scalar_one() == 1


def test_edit_requires_current_etag_and_preserves_the_old_revision(engine) -> None:
    actor_id, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    service = ReviewCommandService(engine)
    result = service.edit(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, base_revision_id=revision_id, fields={"vendor_name": "Acme", "invoice_number": "A-2", "invoice_date": "2026-08-30", "currency": "USD", "total": "12.00"}, edit_reason="corrected")
    assert result.revision_id != revision_id
    with pytest.raises(ReviewCommandError) as stale:
        service.edit(actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, base_revision_id=revision_id, fields={"vendor_name": "Acme", "invoice_number": "A-3", "invoice_date": "2026-08-30", "currency": "USD", "total": "12.00"}, edit_reason=None)
    assert stale.value.status_code == 412
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM extraction_revision WHERE invoice_id = :invoice_id"), {"invoice_id": invoice_id}).scalar_one() == 2
