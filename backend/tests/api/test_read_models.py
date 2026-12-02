from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.engine import Engine

from api.review_fixtures import migrated_engine
from app.api.schemas.invoices import ErrorResponse
from app.api.schemas.review import EditRevisionRequest
from app.main import app
from app.persistence.models.core import document_asset, extraction_revision, invoice, operator_account, workspace
from app.persistence.models.deletion import deletion_tombstone
from app.persistence.models.effects import (
    external_effect,
    integration_configuration,
    integration_configuration_version,
    sheets_destination,
)
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.clock import database_now
from app.persistence.repositories.processing import claim_processing_context, publish_failure
from app.workers.recovery import reap_expired_processing_attempts
from app.workers.claims import complete_processing_attempt
from app.persistence.models.review import validation_finding
from app.persistence.repositories.audit import append_audit_event
from app.security.passwords import hash_password


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture(autouse=True)
def _document_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))


@contextmanager
def _client(monkeypatch: pytest.MonkeyPatch, workspace_id: UUID) -> Iterator[TestClient]:
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", "https://testserver")
    monkeypatch.setenv("INVOICEFLOW_AUTH_COOKIE_MODE", "https")
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/session/login",
            headers={"Origin": "https://testserver"},
            json={"operator_identifier": "operator", "password": "synthetic-test-password"},
        )
        assert response.status_code == 200
        yield client


def _seed_invoice(
    engine: Engine, *, workspace_id: UUID, vendor: str, number: str, updated_at: datetime,
    missing: tuple[str, ...] = (),
) -> UUID:
    invoice_id, revision_id, intent_id, run_id = uuid4(), uuid4(), uuid4(), uuid4()
    fields = {"vendor_name": vendor, "invoice_number": number, "invoice_date": "2026-08-01", "currency": "USD", "total": "10.00"}
    for field in missing:
        del fields[field]
    with engine.begin() as connection:
        connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id, lifecycle="active", review_state="review_required", state_version=1, created_at=updated_at, updated_at=updated_at))
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial", created_at=updated_at))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="pending", created_at=updated_at, updated_at=updated_at))
        connection.execute(sa.insert(extraction_revision).values(id=revision_id, invoice_id=invoice_id, revision_sequence=1, origin="machine", run_id=run_id, fields=fields, created_at=updated_at))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=revision_id))
        if missing:
            connection.execute(sa.insert(validation_finding).values(
                id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, finding_type="missing_required_fields",
                severity="error", blocking=True, evidence_hash="1" * 64, message="Required fields are missing",
            ))
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
                actor_origin="system", action="extraction_finished", result="review_required",
                safe_detail={"internal_test_marker": "not-a-public-history-field"},
            )
    return invoice_id


def _seed_operator(engine: Engine) -> tuple[UUID, UUID]:
    workspace_id, operator_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(sa.insert(operator_account).values(
            id=operator_id, workspace_id=workspace_id, login_name="operator",
            password_hash=hash_password("synthetic-test-password"),
        ))
    return workspace_id, operator_id



def _seed_run_attempt(engine: Engine, workspace_id: UUID, category: str | None = None, *, at=None):
    invoice_id = _seed_invoice(engine, workspace_id=workspace_id, vendor="Synthetic", number=str(uuid4()), updated_at=datetime.now(UTC) - timedelta(minutes=1))
    with engine.begin() as connection:
        run_id = connection.scalar(sa.select(processing_run.c.id).where(processing_run.c.invoice_id == invoice_id))
        connection.execute(sa.insert(document_asset).values(id=uuid4(), invoice_id=invoice_id, storage_key=uuid4(), byte_size=10, media_type="application/pdf", sha256="a" * 64, validation_metadata={}, retention_state="retained"))
        context = claim_processing_context(connection, run_id, now=at)
        assert context is not None
        outcome = None
        if category is not None:
            outcome = publish_failure(connection, context=context, failure_category=category,
                                      retryable=category == "TIMEOUT", retry_jitter=lambda _: 0, now=at)
    return invoice_id, context, outcome


@pytest.mark.parametrize(("category", "expected_state", "disposition"), [
    ("TIMEOUT", "retry_wait", "retry_after"),
    ("UNKNOWN_PROVIDER_OUTCOME", "failed_permanent", "none"),
    ("AUTHENTICATION", "failed_permanent", "none"),
])
def test_run_projection_uses_attempt_identity_and_persisted_outcome(engine, monkeypatch, category, expected_state, disposition):
    workspace_id, _ = _seed_operator(engine)
    invoice_id, context, outcome = _seed_run_attempt(engine, workspace_id, category)
    assert outcome == expected_state
    if category == "TIMEOUT":
        monkeypatch.setattr("app.persistence.repositories.processing_retry.database_now",
                            lambda connection: context.claim.attempt_deadline_at - timedelta(seconds=419))
    with _client(monkeypatch, workspace_id) as client:
        run = client.get(f"/api/v1/automation-runs/{context.claim.run_id}").json()
        attempt, = run["attempts"]
        assert (attempt["failure_category"], attempt["retry_disposition"], attempt["recovery_event"]) == (category, disposition, None)
        assert run["retry_eligible"]["allowed"] is False
        invoice_run, = client.get(f"/api/v1/invoices/{invoice_id}").json()["runs"]
        assert invoice_run["attempts"] == run["attempts"]
        item, = client.get("/api/v1/automation-runs", params={"invoice_id": str(invoice_id)}).json()["items"]
        assert (item["failure_category"], item["retry_disposition"]) == (category, disposition)


def test_run_projection_recovery_uses_exact_attempt_and_preserves_category(engine, monkeypatch):
    workspace_id, _ = _seed_operator(engine)
    invoice_id, context, _ = _seed_run_attempt(engine, workspace_id)
    with engine.begin() as connection:
        assert reap_expired_processing_attempts(connection, now=context.claim.lease_expires_at + timedelta(seconds=31)) >= 1
    with _client(monkeypatch, workspace_id) as client:
        run = client.get(f"/api/v1/automation-runs/{context.claim.run_id}").json()
        attempt, = run["attempts"]
        assert attempt["failure_category"] == "WORKER_INTERRUPTED"
        assert attempt["recovery_event"] == "RETRY_BUDGET_EXHAUSTED"
        assert attempt["retry_disposition"] == "operator_action"
        assert run["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_BUDGET_EXHAUSTED"}
        item, = client.get("/api/v1/automation-runs", params={"invoice_id": str(invoice_id)}).json()["items"]
        assert (item["failure_category"], item["retry_disposition"]) == ("WORKER_INTERRUPTED", "operator_action")


def test_run_projection_when_source_is_not_retained_does_not_offer_retry_wait(engine, monkeypatch):
    workspace_id, _ = _seed_operator(engine)
    invoice_id, context, _ = _seed_run_attempt(engine, workspace_id, "TIMEOUT")
    with engine.begin() as connection:
        connection.execute(sa.update(document_asset).where(document_asset.c.invoice_id == invoice_id).values(retention_state="deleted"))
    with _client(monkeypatch, workspace_id) as client:
        attempt, = client.get(f"/api/v1/automation-runs/{context.claim.run_id}").json()["attempts"]
        assert (attempt["failure_category"], attempt["retry_disposition"]) == ("TIMEOUT", "none")


def test_run_projection_legacy_retry_does_not_invent_classification_or_budget(engine, monkeypatch):
    workspace_id, _ = _seed_operator(engine)
    invoice_id = _seed_invoice(engine, workspace_id=workspace_id, vendor="Legacy", number="L-1", updated_at=datetime.now(UTC) - timedelta(minutes=1))
    with engine.begin() as connection:
        run_id = connection.scalar(sa.select(processing_run.c.id).where(processing_run.c.invoice_id == invoice_id))
        connection.execute(sa.insert(document_asset).values(id=uuid4(), invoice_id=invoice_id, storage_key=uuid4(), byte_size=10, media_type="application/pdf", sha256="a" * 64, validation_metadata={}, retention_state="retained"))
        context = claim_processing_context(connection, run_id)
        assert context is not None
        now = database_now(connection)
        assert complete_processing_attempt(connection, run_id, context.claim.attempt_token,
                                           outcome="retry_wait", now=now, retry_at=now).accepted
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, run_id=run_id,
            actor_origin="system", action="processing.failure", result="failed_permanent",
            safe_detail={"attempt_id": str(uuid4()), "reason": "RETRY_BUDGET_EXHAUSTED", "failure_category": "RATE_LIMIT"})
    with _client(monkeypatch, workspace_id) as client:
        run = client.get(f"/api/v1/automation-runs/{run_id}").json()
        attempt, = run["attempts"]
        assert (attempt["failure_category"], attempt["retry_disposition"], attempt["recovery_event"]) == (None, "none", None)
        assert run["retry_eligible"]["allowed"] is False


def test_run_projection_consumes_only_bound_failure_audit(engine, monkeypatch):
    workspace_id, _ = _seed_operator(engine)
    invoice_id, context, outcome = _seed_run_attempt(engine, workspace_id, "AUTHENTICATION")
    assert outcome == "failed_permanent"
    with engine.begin() as connection:
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, run_id=context.claim.run_id,
            actor_origin="system", action="processing.failure", result="failed_permanent",
            safe_detail={"attempt_id": str(uuid4()), "failure_category": "RATE_LIMIT", "reason": "UNRELATED_ATTEMPT"},
        )
    with _client(monkeypatch, workspace_id) as client:
        run = client.get(f"/api/v1/automation-runs/{context.claim.run_id}").json()
        attempt, = run["attempts"]
        assert (attempt["failure_category"], attempt["retry_disposition"], attempt["recovery_event"]) == ("AUTHENTICATION", "none", None)
        assert run["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}


def _seed_mock_effects(
    engine: Engine, *, workspace_id: UUID, invoice_id: UUID, effect_ids: tuple[str, ...],
    updated_at: datetime,
) -> None:
    configuration_id, destination_id = uuid4(), uuid4()
    target = {"spreadsheet_id": "synthetic-sheet", "worksheet_id": "synthetic-tab"}
    mapping = {key: key for key in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )}
    with engine.begin() as connection:
        revision_id = connection.execute(
            sa.select(invoice.c.current_revision_id).where(invoice.c.id == invoice_id)
        ).scalar_one()
        connection.execute(sa.insert(integration_configuration).values(
            id=configuration_id, workspace_id=workspace_id, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=configuration_id, version=1, workspace_id=workspace_id,
            mode="mock", enabled=True, mapping_version=1, column_mapping=mapping, **target,
        ))
        connection.execute(sa.insert(sheets_destination).values(
            id=destination_id, configuration_id=configuration_id, workspace_id=workspace_id,
            invoice_id=invoice_id, **target,
        ))
        connection.execute(sa.insert(external_effect), [
            dict(
                effect_id=effect_id, workspace_id=workspace_id, invoice_id=invoice_id,
                revision_id=revision_id, configuration_id=configuration_id,
                configuration_version=1, destination_id=destination_id, mapping_version=1,
                payload_hash=effect_id, state="intended", created_at=updated_at, updated_at=updated_at,
                **target,
            )
            for effect_id in effect_ids
        ])


def test_read_operation_ids_and_stable_invoice_cursor(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id, operator_id = _seed_operator(engine)
    foreign_workspace, _ = _seed_operator(engine)
    base = datetime.now(UTC) - timedelta(minutes=10)
    oldest = _seed_invoice(engine, workspace_id=workspace_id, vendor="Oldest Vendor", number="A-1", updated_at=base)
    tied_at = base + timedelta(minutes=2)
    tied = sorted((
        _seed_invoice(engine, workspace_id=workspace_id, vendor="First Vendor", number="A-2", updated_at=tied_at),
        _seed_invoice(engine, workspace_id=workspace_id, vendor="Second Vendor", number="A-3", updated_at=tied_at),
    ), reverse=True)
    newest = _seed_invoice(engine, workspace_id=workspace_id, vendor="Newest Vendor", number="B-2", updated_at=base + timedelta(minutes=3))
    foreign_invoice = _seed_invoice(engine, workspace_id=foreign_workspace, vendor="Foreign Vendor", number="D-4", updated_at=base + timedelta(minutes=5))
    with _client(monkeypatch, workspace_id) as client:
        session = client.get("/api/v1/session")
        assert session.status_code == 200
        assert session.json()["operator"]["operator_id"] == str(operator_id)
        routes = client.get("/openapi.json").json()["paths"]
        operation_ids = {operation["operationId"] for path in routes.values() for operation in path.values()}
        assert {"getDashboardSummary", "listInvoices", "getInvoice", "getInvoiceDocument", "listInvoiceHistory", "listReviewQueue", "listAutomationRuns", "getAutomationRun", "getExternalEffect"} <= operation_ids
        assert routes["/api/v1/invoices"]["post"]["operationId"] == "uploadInvoice"
        detail_route = routes["/api/v1/invoices/{invoice_id}"]
        assert detail_route["get"]["operationId"] == "getInvoice"
        assert detail_route["delete"]["operationId"] == "deleteInvoice"
        assert client.get("/").status_code == 200
        assert "/health" in routes

        first = client.get("/api/v1/invoices", params={"page_size": 1})
        assert first.status_code == 200
        assert first.json()["items"][0]["invoice_id"] == str(newest)
        assert first.json()["items"][0]["state_axes"]["external_effect_state"] == "not_required"
        cursor = first.json()["page"]["next_cursor"]
        assert isinstance(cursor, str)
        inserted_ahead = _seed_invoice(
            engine, workspace_id=workspace_id, vendor="Ahead Vendor", number="C-1", updated_at=base + timedelta(minutes=4),
        )
        inserted_behind = _seed_invoice(
            engine, workspace_id=workspace_id, vendor="Behind Vendor", number="C-2", updated_at=base + timedelta(minutes=1),
        )
        # Each writer above commits while the cursor is live. Newer rows are
        # visible from a new scan, and only rows below the boundary are eligible here.
        expected_continuation = [*tied, inserted_behind, oldest]
        continuation = cursor
        for expected in expected_continuation:
            assert isinstance(continuation, str)
            page = client.get("/api/v1/invoices", params={"page_size": 1, "cursor": continuation})
            assert page.status_code == 200
            assert [item["invoice_id"] for item in page.json()["items"]] == [str(expected)]
            continuation = page.json()["page"]["next_cursor"]
        assert continuation is None
        fresh = client.get("/api/v1/invoices", params={"page_size": 1})
        assert fresh.status_code == 200
        assert [item["invoice_id"] for item in fresh.json()["items"]] == [str(inserted_ahead)]
        _assert_error(client.get("/api/v1/invoices", params={"cursor": "not-a-cursor"}), 400, "INVALID_CURSOR")
        _assert_error(client.get("/api/v1/invoices", params={"cursor": cursor, "q": "Older"}), 400, "INVALID_CURSOR")
        _assert_error(client.get("/api/v1/review-queue", params={"cursor": cursor}), 400, "INVALID_CURSOR")
        _assert_error(client.get(f"/api/v1/invoices/{foreign_invoice}"), 404, "INVOICE_NOT_FOUND")

    with _client(monkeypatch, foreign_workspace) as foreign_client:
        _assert_error(foreign_client.get("/api/v1/invoices", params={"cursor": cursor}), 400, "INVALID_CURSOR")

    with _client(monkeypatch, workspace_id) as restarted:
        reused = restarted.get("/api/v1/invoices", params={"page_size": 1, "cursor": cursor})
        assert reused.status_code == 200
        assert [item["invoice_id"] for item in reused.json()["items"]] == [str(tied[0])]

    monkeypatch.setenv("INVOICEFLOW_READ_CURSOR_SIGNING_KEY", token_urlsafe(32))
    with _client(monkeypatch, workspace_id) as restarted:
        _assert_error(restarted.get("/api/v1/invoices", params={"cursor": cursor}), 400, "INVALID_CURSOR")


def test_automation_run_cursor_round_trips_uuid_and_full_effect_hash_during_inserts(
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, _ = _seed_operator(engine)
    base = datetime.now(UTC) - timedelta(minutes=10)

    def seed_processing_invoice(number: str, minute: int) -> tuple[UUID, UUID]:
        invoice_id = _seed_invoice(
            engine, workspace_id=workspace_id, vendor="Synthetic Vendor",
            number=number, updated_at=base + timedelta(minutes=minute),
        )
        with engine.connect() as connection:
            run_id = connection.execute(
                sa.select(processing_run.c.id).where(processing_run.c.invoice_id == invoice_id)
            ).scalar_one()
        return invoice_id, run_id

    old_invoice, oldest_run = seed_processing_invoice("R-1", 0)
    _, first_run = seed_processing_invoice("R-2", 4)
    # Equal timestamps and IDs differing only in their last nibble require
    # the full hash for ordering and continuation across the effect boundary.
    prefix = sha256(old_invoice.bytes).hexdigest()[:-1]
    effect_low, effect_high = prefix + "1", prefix + "2"
    _seed_mock_effects(
        engine, workspace_id=workspace_id, invoice_id=old_invoice,
        effect_ids=(effect_low, effect_high), updated_at=base + timedelta(minutes=3),
    )

    path = "/api/v1/automation-runs"
    with _client(monkeypatch, workspace_id) as client:
        first = client.get(path, params={"page_size": 1})
        assert first.status_code == 200
        item, = first.json()["items"]
        assert (item["kind"], item["item_id"]) == ("processing", str(first_run))
        cursor = first.json()["page"]["next_cursor"]

        _, inserted_ahead = seed_processing_invoice("R-3", 5)
        _, inserted_behind = seed_processing_invoice("R-4", 1)
        for expected in (
            ("external_effect", effect_high),
            ("external_effect", effect_low),
            ("processing", str(inserted_behind)),
            ("processing", str(oldest_run)),
        ):
            assert isinstance(cursor, str)
            page = client.get(path, params={"page_size": 1, "cursor": cursor})
            assert page.status_code == 200
            item, = page.json()["items"]
            assert (item["kind"], item["item_id"]) == expected
            cursor = page.json()["page"]["next_cursor"]
        assert cursor is None
        fresh = client.get(path, params={"page_size": 1})
        assert fresh.status_code == 200
        assert [item["item_id"] for item in fresh.json()["items"]] == [str(inserted_ahead)]
        effect = client.get(f"/api/v1/invoices/{old_invoice}/effects/{effect_high}")
        assert effect.status_code == 200
        assert effect.json()["effect_id"] == effect_high


def _assert_error(response, status: int, code: str) -> None:
    assert response.status_code == status
    error = ErrorResponse.model_validate(response.json())
    assert error.code == code
    assert error.message


def test_invoice_detail_dashboard_review_and_deleted_tombstone_are_truthful(
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, operator_id = _seed_operator(engine)
    invoice_id = _seed_invoice(engine, workspace_id=workspace_id, vendor="Acme", number="INV-1", updated_at=datetime.now(UTC))
    deleted_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(deletion_tombstone).values(invoice_id=deleted_id, workspace_id=workspace_id, deleted_at=datetime.now(UTC), actor_id=operator_id, reason_code="test", deletion_request_id=uuid4(), remote_state_unknown=False))
    with _client(monkeypatch, workspace_id) as client:
        detail = client.get(f"/api/v1/invoices/{invoice_id}")
        assert detail.status_code == 200
        assert detail.headers["etag"].startswith('"')
        assert detail.json()["current_revision"]["fields"]["vendor_name"] == "Acme"
        assert detail.json()["action_eligibility"]["synchronize"] == {"allowed": False, "reason_code": "CONFIGURATION_NOT_READY"}
        assert client.get("/api/v1/dashboard/summary").json()["counts"]["review_required"] == 1
        assert client.get("/api/v1/review-queue").json()["items"][0]["invoice_id"] == str(invoice_id)
        runs = client.get("/api/v1/automation-runs", params={"invoice_id": str(invoice_id)})
        assert runs.status_code == 200
        item, = runs.json()["items"]
        assert item["kind"] == "processing"
        run = client.get(f"/api/v1/automation-runs/{item['item_id']}")
        assert run.status_code == 200
        assert run.json()["invoice_id"] == str(invoice_id)
        _assert_error(client.get(f"/api/v1/invoices/{invoice_id}/effects/{'1' * 64}"), 404, "EFFECT_NOT_FOUND")
        deleted = client.get(f"/api/v1/invoices/{deleted_id}")
        _assert_error(deleted, 404, "INVOICE_DELETED")
        assert "vendor_name" not in deleted.json()


@pytest.mark.parametrize("missing", [("vendor_name",), ("vendor_name", "invoice_date", "total")])
def test_incomplete_machine_revision_is_visible_but_never_editable_as_is(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, missing: tuple[str, ...],
) -> None:
    workspace_id, _ = _seed_operator(engine)
    invoice_id = _seed_invoice(
        engine, workspace_id=workspace_id, vendor="Partial Vendor", number="P-1", updated_at=datetime.now(UTC), missing=missing,
    )
    with _client(monkeypatch, workspace_id) as client:
        detail = client.get(f"/api/v1/invoices/{invoice_id}")
        assert detail.status_code == 200
        body = detail.json()
        fields = body["current_revision"]["fields"]
        core = {"vendor_name": "Partial Vendor", "invoice_number": "P-1", "invoice_date": "2026-08-01", "currency": "USD", "total": "10.00"}
        assert {key: fields[key] for key in core} == {key: None if key in missing else value for key, value in core.items()}
        with pytest.raises(ValidationError):
            EditRevisionRequest.model_validate({"base_revision_id": body["current_revision_id"], "fields": fields})

        history = client.get(f"/api/v1/invoices/{invoice_id}/history")
        assert history.status_code == 200
        assert [event["action"] for event in history.json()["items"]] == ["extraction_finished"]
        assert "internal_test_marker" not in history.text
        assert "Partial Vendor" not in history.text

        queue = client.get("/api/v1/review-queue")
        assert queue.status_code == 200
        assert len(queue.json()["items"]) == 1
        item = queue.json()["items"][0]
        assert item["invoice_id"] == str(invoice_id)
        assert item["vendor_name"] is None
        assert item["invoice_number"] == "P-1"
        assert item["blocking_findings"][0]["finding_type"] == "missing_required_fields"
        assert body["action_eligibility"]["approve"]["allowed"] is False
