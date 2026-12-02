"""T20 lifecycle command and mounted HTTP behavior against isolated PostgreSQL."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.queries import ReadProjectionService
from app.application.review_commands import ReviewCommandService
from app.main import app
from app.persistence.models.core import command_receipt, extraction_revision, invoice, operator_account
from app.persistence.models.deletion import deletion_intent
from app.persistence.models.effects import (
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
)
from app.persistence.models.review import audit_event, invoice_lifecycle_decision, review_decision
from app.security.passwords import hash_password
from isolated_postgres import CLOSED_DATABASE_URL, require_test_database_url, sqlalchemy_url


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def service(engine):
    from app.application.lifecycle_commands import LifecycleCommandService

    projector = ReadProjectionService(engine, cursor_key=b"synthetic-lifecycle-cursor-test-key")
    return LifecycleCommandService(engine, projector=projector), projector


def _arguments(actor, invoice_id, etag, reason="private synthetic reason", *, key=None):
    return dict(actor_id=actor, invoice_id=invoice_id, if_match=etag, reason=reason, idempotency_key=key or str(uuid4()))


def _owned_rows(engine, table, key, value):
    with engine.connect() as connection:
        return connection.execute(sa.select(table).where(table.c[key] == value)).mappings().all()


def _approve(engine, actor, invoice_id, revision, workspace_id, etag):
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
    approved = ReviewCommandService(engine).approve(
        actor_id=actor, invoice_id=invoice_id, if_match=etag, idempotency_key=str(uuid4()),
        revision_id=revision, decision_note=None,
    )
    return approved.etag, _owned_rows(engine, external_effect, "invoice_id", invoice_id)[0]


def test_reject_and_reopen_replay_current_authority_with_fixed_outcome(engine, service):
    from app.application.lifecycle_commands import LifecycleCommandError

    commands, projector = service
    actor, invoice_id, revision, workspace_id, etag = seed_review_invoice(engine)
    approved_etag, original_effect = _approve(engine, actor, invoice_id, revision, workspace_id, etag)
    original_approval = _owned_rows(engine, review_decision, "invoice_id", invoice_id)
    arguments = _arguments(actor, invoice_id, approved_etag)
    rejected = commands.reject(**arguments)
    rejected_detail, rejected_etag = projector.get_invoice(workspace_id, invoice_id)
    assert (rejected.detail, rejected.etag) == (rejected_detail, rejected_etag)
    assert rejected_detail["state_axes"]["lifecycle"] == "rejected"
    assert rejected_detail["state_axes"]["review_state"] == "rejected"
    assert rejected_detail["approved_revision_id"] is None
    assert rejected_detail["current_revision_id"] == str(revision)
    effect = _owned_rows(engine, external_effect, "invoice_id", invoice_id)[0]
    assert (effect["effect_id"], effect["payload_hash"], effect["state"]) == (
        original_effect["effect_id"], original_effect["payload_hash"], "cancelled",
    )

    reopened = commands.reopen(**_arguments(actor, invoice_id, rejected.etag, "a second private reason"))
    assert reopened.detail["state_axes"]["lifecycle"] == "active"
    assert reopened.detail["state_axes"]["review_state"] == "review_required"
    assert reopened.detail["approved_revision_id"] is None
    replay = commands.reject(**arguments)
    assert replay.replayed and replay.decision_id == rejected.decision_id
    assert replay.status_code == rejected.status_code == 200
    assert (replay.detail, replay.etag) == (reopened.detail, reopened.etag)

    with pytest.raises(LifecycleCommandError) as changed:
        commands.reject(**(arguments | {"reason": "changed reason"}))
    assert (changed.value.code, changed.value.current_etag) == ("IDEMPOTENCY_CONFLICT", reopened.etag)
    with pytest.raises(LifecycleCommandError) as stale:
        commands.reject(**_arguments(actor, invoice_id, approved_etag))
    assert (stale.value.code, stale.value.status_code, stale.value.current_etag) == ("REVISION_CONFLICT", 412, reopened.etag)

    repeated = commands.reject(**_arguments(actor, invoice_id, reopened.etag))
    decisions = sorted(_owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id),
                       key=lambda row: row["resulting_state_version"])
    assert [(row["id"], row["decision"], row["revision_id"], row["resulting_state_version"]) for row in decisions] == [
        (rejected.decision_id, "reject", revision, rejected.detail["state_version"]),
        (reopened.decision_id, "reopen", revision, reopened.detail["state_version"]),
        (repeated.decision_id, "reject", revision, repeated.detail["state_version"]),
    ]
    assert [row["reason"] for row in decisions] == [arguments["reason"], "a second private reason", arguments["reason"]]
    events = [row for row in _owned_rows(engine, audit_event, "invoice_id", invoice_id)
              if row["action"] in {"invoice.rejected", "invoice.reopened"}]
    assert len(events) == 3
    assert {row["safe_detail"]["decision_id"] for row in events} == {str(row["id"]) for row in decisions}
    assert all(set(row["safe_detail"]) == {"decision_id"} for row in events)
    receipt = _owned_rows(engine, command_receipt, "idempotency_key", arguments["idempotency_key"])[0]
    assert receipt["response_identity"] == rejected.response_identity
    assert receipt["response_status"] == 200 and receipt["state"] == "completed"
    assert _owned_rows(engine, review_decision, "invoice_id", invoice_id) == original_approval
    assert _owned_rows(engine, external_effect, "invoice_id", invoice_id)[0] == effect


def test_no_candidate_required_and_failed_reopen_receipt_remains_fixed(engine, service):
    from app.application.lifecycle_commands import LifecycleCommandError

    commands, projector = service
    actor, invoice_id, revision, workspace_id, _ = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=None))
        connection.execute(sa.delete(extraction_revision).where(extraction_revision.c.id == revision))
    _, etag = projector.get_invoice(workspace_id, invoice_id)
    invalid = _arguments(actor, invoice_id, etag)
    with pytest.raises(LifecycleCommandError) as failure:
        commands.reopen(**invalid)
    assert (failure.value.code, failure.value.status_code) == ("REOPEN_NOT_ALLOWED", 409)
    rejected = commands.reject(**_arguments(actor, invoice_id, etag))
    with pytest.raises(LifecycleCommandError) as replay:
        commands.reopen(**invalid)
    assert (replay.value.code, replay.value.current_etag) == ("REOPEN_NOT_ALLOWED", rejected.etag)
    reopened = commands.reopen(**_arguments(actor, invoice_id, rejected.etag))
    assert reopened.detail["current_revision"] is None
    decisions = _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)
    assert len(decisions) == 2 and all(row["revision_id"] is None for row in decisions)


@pytest.mark.parametrize("operation,reason,code", [
    ("reject", None, "REASON_REQUIRED"),
    ("reject", "\u3000\t", "REASON_REQUIRED"),
    ("reject", "审" * 1001, "INVALID_FIELD"),
    ("reopen", None, "INVALID_FIELD"),
    ("reopen", "", "INVALID_FIELD"),
    ("reopen", "审" * 1001, "INVALID_FIELD"),
])
def test_reasons_are_required_before_a_receipt(engine, service, operation, reason, code):
    from app.application.lifecycle_commands import LifecycleCommandError

    commands, _ = service
    actor, invoice_id, _, _, etag = seed_review_invoice(engine)
    arguments = _arguments(actor, invoice_id, etag, reason)
    with pytest.raises(LifecycleCommandError) as invalid:
        getattr(commands, operation)(**arguments)
    assert (invalid.value.code, invalid.value.status_code) == (code, 422)
    assert _owned_rows(engine, command_receipt, "idempotency_key", arguments["idempotency_key"]) == []
    assert _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id) == []


def test_authenticated_actor_workspace_and_live_invoice_state_are_rechecked(engine, service):
    from app.application.lifecycle_commands import LifecycleCommandError

    commands, projector = service
    actor, invoice_id, _, workspace_id, etag = seed_review_invoice(engine)
    other_actor, _, _, other_workspace, _ = seed_review_invoice(engine)
    arguments = _arguments(other_actor, invoice_id, etag)
    with pytest.raises(LifecycleCommandError) as unauthorized:
        commands.reject(**arguments)
    assert (unauthorized.value.code, unauthorized.value.status_code, unauthorized.value.current_etag) == (
        "INVOICE_NOT_FOUND", 404, None,
    )
    assert _owned_rows(engine, command_receipt, "idempotency_key", arguments["idempotency_key"])[0]["workspace_id"] == other_workspace
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(operator_account.c.id == other_actor).values(active=False))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle="deletion_pending"))
    _, current = projector.get_invoice(workspace_id, invoice_id)
    with pytest.raises(LifecycleCommandError) as inactive:
        commands.reject(**_arguments(other_actor, invoice_id, current))
    assert (inactive.value.code, inactive.value.status_code) == ("SESSION_REQUIRED", 401)
    with pytest.raises(LifecycleCommandError) as pending:
        commands.reject(**_arguments(actor, invoice_id, current))
    assert (pending.value.code, pending.value.status_code) == ("STATE_CONFLICT", 409)
    assert not _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)


@pytest.mark.parametrize("state", ["retry_wait", "claimed", "ambiguous", "reconciling", "conflict", "succeeded", "failed_permanent"])
def test_reject_only_cancels_effects_without_current_write_grants(engine, service, state):
    commands, _ = service
    actor, invoice_id, revision, workspace_id, etag = seed_review_invoice(engine)
    current, effect = _approve(engine, actor, invoice_id, revision, workspace_id, etag)
    effect_id = effect["effect_id"]
    now = datetime.now(UTC)
    values = {"state": state}
    with engine.begin() as connection:
        if state == "retry_wait":
            values["next_attempt_at"] = now + timedelta(minutes=5)
        if state in {"claimed", "succeeded"}:
            attempt_id, token, expires = uuid4(), uuid4(), now + timedelta(minutes=5)
            fields = ("effect_id", "configuration_id", "configuration_version", "destination_id",
                      "mapping_version", "spreadsheet_id", "worksheet_id", "payload_hash")
            connection.execute(sa.insert(external_effect_attempt).values(
                **{field: effect[field] for field in fields}, id=attempt_id, attempt_no=1, attempt_token=token,
                started_at=now, lease_expires_at=expires,
            ))
            values.update(current_attempt_no=1, current_attempt_token=token, lease_expires_at=expires)
            connection.execute(sa.update(external_effect).where(external_effect.c.effect_id == effect_id).values(
                **(values | {"state": "claimed"}),
            ))
        if state == "succeeded":
            connection.execute(sa.update(external_effect_attempt).where(external_effect_attempt.c.id == attempt_id).values(
                state="succeeded", ended_at=now,
            ))
            connection.execute(sa.insert(external_effect_result).values(
                id=uuid4(), effect_id=effect_id, attempt_id=attempt_id, attempt_token=token,
                outcome="succeeded", retry_disposition="none",
            ))
            values.update(current_attempt_token=None, lease_expires_at=None)
        connection.execute(sa.update(external_effect).where(external_effect.c.effect_id == effect_id).values(**values))
    old_effect = _owned_rows(engine, external_effect, "effect_id", effect_id)[0]
    old_attempts = _owned_rows(engine, external_effect_attempt, "effect_id", effect_id)
    old_results = _owned_rows(engine, external_effect_result, "effect_id", effect_id)
    commands.reject(**_arguments(actor, invoice_id, current))
    updated = _owned_rows(engine, external_effect, "effect_id", effect_id)[0]
    if state == "retry_wait":
        assert (updated["effect_id"], updated["state"], updated["next_attempt_at"]) == (effect_id, "cancelled", None)
    else:
        assert updated == old_effect
    assert _owned_rows(engine, external_effect_attempt, "effect_id", effect_id) == old_attempts
    assert _owned_rows(engine, external_effect_result, "effect_id", effect_id) == old_results


def test_audit_failure_rolls_back_decision_invoice_receipt_and_effect(engine, service, monkeypatch):
    import app.application.lifecycle_commands as implementation

    commands, projector = service
    actor, invoice_id, revision, workspace_id, etag = seed_review_invoice(engine)
    current, effect = _approve(engine, actor, invoice_id, revision, workspace_id, etag)
    arguments = _arguments(actor, invoice_id, current)

    def fail_audit(*args, **kwargs):
        raise RuntimeError("synthetic audit failure before commit")

    with monkeypatch.context() as patch:
        patch.setattr(implementation, "append_audit_event", fail_audit)
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            commands.reject(**arguments)
    assert not _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)
    assert not _owned_rows(engine, command_receipt, "idempotency_key", arguments["idempotency_key"])
    assert _owned_rows(engine, external_effect, "effect_id", effect["effect_id"])[0] == effect
    assert projector.get_invoice(workspace_id, invoice_id)[1] == current
    assert commands.reject(**arguments).status_code == 200


def test_acknowledged_commit_loss_reads_existing_decision_with_no_second_mutation(engine, service, monkeypatch):
    import app.application.lifecycle_commands as implementation

    commands, _ = service
    actor, invoice_id, _, _, etag = seed_review_invoice(engine)
    arguments = _arguments(actor, invoice_id, etag)
    original_commit = implementation.UnitOfWork.commit

    def lose_ack(uow):
        original_commit(uow)
        raise ConnectionError("synthetic loss of commit acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(implementation.UnitOfWork, "commit", lose_ack)
        result = commands.reject(**arguments)
    assert result.replayed
    assert [row["id"] for row in _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)] == [result.decision_id]
    replay = commands.reject(**arguments)
    assert (replay.decision_id, replay.etag) == (result.decision_id, result.etag)


def test_concurrent_same_key_writes_one_decision(engine, service):
    commands, _ = service
    actor, invoice_id, _, _, etag = seed_review_invoice(engine)
    arguments = _arguments(actor, invoice_id, etag)
    barrier = Barrier(2)

    def reject():
        barrier.wait(timeout=5)
        return commands.reject(**arguments)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(reject), executor.submit(reject)]
        first, second = [item.result(timeout=10) for item in results]
    assert first.decision_id == second.decision_id
    assert {first.replayed, second.replayed} == {True, False}
    assert len(_owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)) == 1



@pytest.fixture
def lifecycle_http(engine, monkeypatch, tmp_path):
    actor, invoice_id, revision, workspace_id, etag = seed_review_invoice(engine)
    password = "synthetic-lifecycle-test-password"
    with engine.begin() as connection:
        connection.execute(
            sa.update(operator_account).where(operator_account.c.id == actor)
            .values(password_hash=hash_password(password))
        )
    origin = "https://invoice-lifecycle.test"
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", origin)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))

    with TestClient(app, base_url=origin) as client:
        login = client.post("/api/v1/session/login", headers={"Origin": origin}, json={
            "operator_identifier": "operator", "password": password,
        })
        assert login.status_code == 200
        yield client, invoice_id, revision, workspace_id, {
            "Origin": origin,
            "X-CSRF-Token": login.json()["csrf_token"],
            "X-Idempotency-Key": str(uuid4()),
            "If-Match": etag,
        }


def _assert_safe_error(response, status, code, *, etag=None):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"code", "message", "request_id", "field_errors", "retry", "current_etag"}
    assert (body["code"], body["current_etag"], response.headers.get("ETag")) == (code, etag, etag)
    assert body["message"] == "The request could not be accepted."


@pytest.mark.parametrize("operation", ["reject", "reopen"])
def test_http_lifecycle_validates_required_headers_and_reason(lifecycle_http, engine, operation):
    client, invoice_id, _, workspace_id, headers = lifecycle_http
    path = f"/api/v1/invoices/{invoice_id}/{operation}"
    missing_reason = "REASON_REQUIRED" if operation == "reject" else "INVALID_FIELD"

    for missing in ("If-Match", "X-Idempotency-Key"):
        incomplete = {key: value for key, value in headers.items() if key != missing}
        _assert_safe_error(client.post(path, headers=incomplete, json={"reason": "test"}), 400, "INVALID_FIELD")
    for invalid in ({"If-Match": "*"}, {"X-Idempotency-Key": "not-a-uuid"}):
        response = client.post(path, headers=headers | invalid, json={"reason": "test"})
        _assert_safe_error(response, 400, "INVALID_FIELD")
    for invalid in ({"Origin": "https://elsewhere.test"}, {"X-CSRF-Token": "x" * 32}):
        response = client.post(path, headers=headers | invalid, json={"reason": "test"})
        _assert_safe_error(response, 403, "CSRF_INVALID")
    incomplete = {key: value for key, value in headers.items() if key != "X-CSRF-Token"}
    _assert_safe_error(client.post(path, headers=incomplete, json={"reason": "test"}), 403, "CSRF_INVALID")
    for invalid in ({}, {"reason": ""}, {"reason": "\u3000\t"}):
        _assert_safe_error(client.post(path, headers=headers, json=invalid), 422, missing_reason)
    for invalid in ({"reason": "审" * 1001}, {"reason": "a\x00b"}, {"reason": 42}, {"reason": "test", "extra": "no"}):
        _assert_safe_error(client.post(path, headers=headers, json=invalid), 422, "INVALID_FIELD")
    _assert_safe_error(
        client.post(path, headers=headers | {"Content-Type": "application/json"}, content="{"),
        400, "INVALID_FIELD",
    )
    assert _owned_rows(engine, command_receipt, "workspace_id", workspace_id) == []
    assert _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id) == []


def test_http_lifecycle_changes_current_authority_and_replays_without_writes(lifecycle_http, engine):
    client, invoice_id, revision, workspace_id, headers = lifecycle_http
    invoice_path = f"/api/v1/invoices/{invoice_id}"
    reason = "审" * 1000
    rejected = client.post(f"{invoice_path}/reject", headers=headers, json={"reason": reason})
    assert rejected.status_code == 200
    assert rejected.json()["state_axes"]["lifecycle"] == rejected.json()["state_axes"]["review_state"] == "rejected"
    assert rejected.json()["approved_revision_id"] is None

    reopen_headers = headers | {"X-Idempotency-Key": str(uuid4())}
    stale = client.post(f"{invoice_path}/reopen", headers=reopen_headers, json={"reason": "restore review"})
    _assert_safe_error(stale, 412, "REVISION_CONFLICT", etag=rejected.headers["ETag"])
    reopened = client.post(
        f"{invoice_path}/reopen",
        headers=reopen_headers | {"X-Idempotency-Key": str(uuid4()), "If-Match": rejected.headers["ETag"]},
        json={"reason": "restore review"},
    )
    assert reopened.status_code == 200
    body = reopened.json()
    assert (body["state_axes"]["lifecycle"], body["state_axes"]["review_state"]) == ("active", "review_required")
    assert body["approved_revision_id"] is None and body["current_revision_id"] == str(revision)
    assert reopened.headers["ETag"] == client.get(invoice_path).headers["ETag"]

    replay = client.post(f"{invoice_path}/reject", headers=headers, json={"reason": reason})
    assert (replay.status_code, replay.json(), replay.headers["ETag"]) == (200, body, reopened.headers["ETag"])
    _assert_safe_error(
        client.post(f"{invoice_path}/reject", headers=headers, json={"reason": "different"}),
        409, "IDEMPOTENCY_CONFLICT", etag=reopened.headers["ETag"],
    )
    decisions = _owned_rows(engine, invoice_lifecycle_decision, "invoice_id", invoice_id)
    assert {row["decision"]: row["reason"] for row in decisions} == {"reject": reason, "reopen": "restore review"}
    assert len(decisions) == 2
    assert sorted(row["response_status"] for row in _owned_rows(engine, command_receipt, "workspace_id", workspace_id)) == [
        200, 200, 412,
    ]


@pytest.mark.parametrize("operation", ["reject", "reopen"])
def test_http_lifecycle_reports_unreachable_database_safely(lifecycle_http, engine, monkeypatch, operation):
    client, invoice_id, _, workspace_id, headers = lifecycle_http
    unavailable = sa.create_engine(sqlalchemy_url(CLOSED_DATABASE_URL))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(app.state, "database_engine", unavailable)
            response = client.post(f"/api/v1/invoices/{invoice_id}/{operation}", headers=headers, json={"reason": "test"})
        _assert_safe_error(response, 503, "DATABASE_UNAVAILABLE")
    finally:
        unavailable.dispose()
    assert _owned_rows(engine, command_receipt, "workspace_id", workspace_id) == []


def test_lifecycle_decision_is_append_only_until_invoice_deletion(engine, service):
    commands, _ = service
    actor, invoice_id, _, workspace_id, etag = seed_review_invoice(engine)
    rejected = commands.reject(**_arguments(actor, invoice_id, etag))
    row = invoice_lifecycle_decision.c.id == rejected.decision_id
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(sa.update(invoice_lifecycle_decision).where(row).values(reason="replacement"))
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(sa.delete(invoice_lifecycle_decision).where(row))
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle="deletion_pending"))
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(sa.delete(invoice_lifecycle_decision).where(row))
        connection.execute(sa.insert(deletion_intent).values(
            id=uuid4(), invoice_id=invoice_id, workspace_id=workspace_id, actor_id=actor,
            reason_code="synthetic", deletion_token=uuid4(), state="claimed", lease_token=uuid4(),
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        ))
        connection.execute(sa.delete(invoice_lifecycle_decision).where(row))
