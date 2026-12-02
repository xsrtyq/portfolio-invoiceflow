"""Effect commands through the real HTTP and disposable PostgreSQL boundaries."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import Event
from time import monotonic
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from huey import PostgresHuey
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.main import app
from app.persistence.models.core import command_receipt, extraction_revision, invoice, operator_account
from app.persistence.models.effects import (
    external_effect, external_effect_attempt, integration_configuration, integration_configuration_version,
)
from app.persistence.models.review import audit_event, validation_finding
from app.persistence.repositories.effects import (
    EffectWriteResult, cancel_superseded_effects, claim_effect, finalize_effect,
)
from app.security.passwords import hash_password
from app.workers.effect_dispatcher import EFFECT_QUEUE_NAME
from app.workers.runtime import WorkerRuntime
from isolated_postgres import CLOSED_DATABASE_URL, require_test_database_url, sqlalchemy_url


ORIGIN = "https://effect-commands.test"
PASSWORD = "synthetic-effect-commands-password"
MAPPING = {
    name: name for name in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )
}


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture(scope="module")
def mounted_app():
    return app


@dataclass(frozen=True)
class InvoiceCase:
    client: TestClient
    actor: UUID
    invoice: UUID
    revision: UUID
    workspace: UUID
    config: UUID
    csrf: str

    @property
    def path(self):
        return f"/api/v1/invoices/{self.invoice}"

    def headers(self, *, key=None, etag=None):
        return {
            "Origin": ORIGIN, "X-CSRF-Token": self.csrf, "X-Idempotency-Key": str(key or uuid4()),
            "If-Match": self.client.get(self.path).headers["etag"] if etag is None else etag,
        }

    def approve(self, revision=None):
        return self.client.post(
            f"{self.path}/approve", headers=self.headers(), json={"revision_id": str(revision or self.revision)},
        )

    def sync(self, revision=None, *, headers=None):
        return self.client.post(
            f"{self.path}/synchronize", headers=self.headers() if headers is None else headers,
            json={"approved_revision_id": str(revision or self.revision)},
        )

    def retry(self, effect_id, *, headers=None, reason="Operator confirmed the local follow-up"):
        return self.client.post(
            f"{self.path}/effects/{effect_id}/retry", headers=self.headers() if headers is None else headers,
            json={"reason": reason},
        )

    def effects(self, connection):
        return connection.execute(sa.select(external_effect).where(
            external_effect.c.invoice_id == self.invoice,
        )).mappings().all()


@pytest.fixture
def case(engine, mounted_app, monkeypatch, tmp_path):
    actor, invoice_id, revision, workspace, _ = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(
            operator_account.c.id == actor,
        ).values(password_hash=hash_password(PASSWORD)))
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(mounted_app, base_url=ORIGIN) as client:
        response = client.post("/api/v1/session/login", headers={"Origin": ORIGIN}, json={
            "operator_identifier": "operator", "password": PASSWORD,
        })
        assert response.status_code == 200, response.text
        yield InvoiceCase(client, actor, invoice_id, revision, workspace, uuid4(), response.json()["csrf_token"])


def _configure(connection, case, *, version=1, enabled=True, worksheet="synthetic-tab", mapping=MAPPING):
    if version == 1:
        connection.execute(sa.insert(integration_configuration).values(
            id=case.config, workspace_id=case.workspace, current_version=version,
        ))
    else:
        connection.execute(sa.select(integration_configuration.c.id).where(
            integration_configuration.c.id == case.config,
        ).with_for_update()).scalar_one()
    connection.execute(sa.insert(integration_configuration_version).values(
        configuration_id=case.config, workspace_id=case.workspace, version=version,
        enabled=enabled, mode="mock" if enabled else "disabled", created_by=case.actor,
        spreadsheet_id="synthetic-book" if enabled else None, worksheet_id=worksheet if enabled else None,
        mapping_version=1 if enabled else None, column_mapping=mapping if enabled else sa.null(),
    ))
    if version != 1:
        connection.execute(sa.update(integration_configuration).where(
            integration_configuration.c.id == case.config,
        ).values(current_version=version))
        cancel_superseded_effects(connection, configuration_id=case.config, current_version=version)


def test_application_wakeup_reaches_worker_effect_queue(engine, case):
    assert case.approve().status_code == 200
    with engine.begin() as connection:
        _configure(connection, case)
    effect_id = _digest(case, case.revision)
    options = {
        "dsn": require_test_database_url().replace("postgresql+psycopg://", "postgresql://", 1),
        "blocking": False,
        "results": False,
        "immediate": False,
    }
    processing = PostgresHuey(f"test-processing-{uuid4().hex}", **options)
    effects = PostgresHuey(EFFECT_QUEUE_NAME, **options)
    previous_hints = effects.pending_count()
    response = case.sync()
    assert response.status_code == 202 and response.json()["effect_id"] == effect_id
    assert effects.pending_count() > previous_hints

    physical_calls = []

    class SyntheticWriter:
        def write(self, grant, *, begin_write):
            assert begin_write() == 15
            physical_calls.append(grant.effect_id)
            return EffectWriteResult(
                remote_invoice_id=grant.invoice_id,
                remote_revision_id=grant.revision_id,
                remote_effect_id=grant.effect_id,
                remote_payload_hash=grant.payload_hash,
            )

    class UnusedProcessingPipeline:
        def process(self, _run_id):
            return None

    worker = WorkerRuntime(
        engine, processing, UnusedProcessingPipeline(),
        effect_huey=effects, effect_writer=SyntheticWriter(), scan_seconds=0.1,
    )
    stop, ready = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker_run = executor.submit(worker.run, stop, ready=ready)
        try:
            assert ready.wait(5)
            deadline = monotonic() + 8
            while monotonic() < deadline:
                body = case.client.get(f"{case.path}/effects/{effect_id}").json()
                if body.get("state") == "succeeded":
                    break
                stop.wait(0.05)
            assert body.get("state") == "succeeded", body
            assert physical_calls.count(effect_id) == 1
        finally:
            stop.set()
            worker_run.result(timeout=8)


def test_database_unavailability_matches_both_effect_contracts(case, monkeypatch):
    headers = case.headers()
    unavailable = sa.create_engine(sqlalchemy_url(CLOSED_DATABASE_URL))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(app.state, "database_engine", unavailable)
            responses = (case.sync(headers=headers), case.retry("a" * 64, headers=headers))
    finally:
        unavailable.dispose()
    for response in responses:
        assert (response.status_code, response.json()["code"]) == (503, "DATABASE_UNAVAILABLE")
        assert "Retry-After" not in response.headers


def _candidate(connection, case):
    revision_id = uuid4()
    fields = connection.scalar(sa.select(extraction_revision.c.fields).where(
        extraction_revision.c.id == case.revision,
    ))
    connection.execute(sa.insert(extraction_revision).values(
        id=revision_id, invoice_id=case.invoice, revision_sequence=2, origin="human",
        fields={**fields, "invoice_number": "R2"}, normalized_vendor_name="acme", normalized_invoice_number="r2",
    ))
    connection.execute(sa.update(invoice).where(invoice.c.id == case.invoice).values(
        current_revision_id=revision_id, review_state="review_required", state_version=invoice.c.state_version + 1,
    ))
    return revision_id


def _digest(case, revision):
    identity = {
        "domain": "invoiceflow.sheets-effect.v1", "version": 1,
        "value": {
            "destination": {
                "integration_configuration_id": str(case.config), "spreadsheet_id": "synthetic-book",
                "worksheet_id": "synthetic-tab", "invoice_id": str(case.invoice),
            },
            "approved_revision_id": str(revision), "mapping_version": 1,
        },
    }
    return sha256(json.dumps(identity, separators=(",", ":"), sort_keys=True).encode("ascii")).hexdigest()


def test_sync_uses_old_approved_pointer_replays_before_stale_etag_and_retains_identity(engine, case):
    assert case.approve().status_code == 200
    assert case.client.get(case.path).json()["state_axes"]["external_effect_state"] == "not_required"
    with engine.begin() as connection:
        assert case.effects(connection) == []
        _configure(connection, case)
        newer_revision = _candidate(connection, case)
    detail = case.client.get(case.path).json()
    assert detail["current_revision_id"] == str(newer_revision)
    assert detail["approved_revision_id"] == str(case.revision)
    assert detail["state_axes"]["external_effect_state"] == "required_not_created"
    assert detail["action_eligibility"]["synchronize"]["allowed"] is True
    wrong = case.sync(newer_revision)
    assert (wrong.status_code, wrong.json()["code"]) == (409, "REVISION_NOT_APPROVED")
    headers = case.headers()
    response = case.sync(headers=headers)
    assert response.status_code == 202, response.text
    effect = response.json()
    effect_id = _digest(case, case.revision)
    assert effect["effect_id"] == effect_id
    assert effect["revision_id"] == str(case.revision)
    assert effect["state"] == "intended" and effect["attempts"] == []
    assert response.headers["etag"] == case.client.get(case.path).headers["etag"]
    assert case.client.get(f"{case.path}/effects/{effect_id}").json() == effect
    with engine.begin() as connection:
        assert [row["effect_id"] for row in case.effects(connection)] == [effect_id]
        connection.execute(sa.update(invoice).where(invoice.c.id == case.invoice).values(
            state_version=invoice.c.state_version + 1,
        ))
    stale = case.sync(headers={**headers, "X-Idempotency-Key": str(uuid4())})
    assert (stale.status_code, stale.json()["code"]) == (412, "REVISION_CONFLICT")
    replay = case.sync(headers=headers)
    assert replay.status_code == 202 and replay.json()["effect_id"] == effect_id
    assert replay.headers["etag"] == stale.headers["etag"] != headers["If-Match"]
    mismatch = case.sync(newer_revision, headers=headers)
    assert (mismatch.status_code, mismatch.json()["code"]) == (409, "IDEMPOTENCY_CONFLICT")


def test_approval_creates_intent_while_older_revision_is_claimed_and_disable_keeps_risk(engine, case):
    with engine.begin() as connection:
        _configure(connection, case)
    approved = case.approve()
    assert approved.status_code == 200, approved.text
    first = _digest(case, case.revision)
    assert approved.json()["external_effects"][0]["effect_id"] == first
    with engine.begin() as connection:
        assert claim_effect(connection, effect_id=first) is not None
        newer_revision = _candidate(connection, case)
    approved = case.approve(newer_revision)
    assert approved.status_code == 200, approved.text
    second = _digest(case, newer_revision)
    detail = approved.json()
    assert detail["approved_revision_id"] == str(newer_revision)
    assert detail["state_axes"]["external_effect_state"] == "claimed"
    assert detail["action_eligibility"]["synchronize"]["allowed"] is False
    assert {item["effect_id"]: item["state"] for item in detail["external_effects"]} == {
        first: "claimed", second: "intended",
    }
    with engine.begin() as connection:
        assert claim_effect(connection, effect_id=second) is None
        assert connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == second,
        )) == 0
        _configure(connection, case, version=2, enabled=False)
    detail = case.client.get(case.path).json()
    assert detail["state_axes"]["external_effect_state"] == "claimed"
    assert detail["approved_revision_id"] == str(newer_revision)
    effects = {item["effect_id"]: item for item in detail["external_effects"]}
    assert (effects[first]["configuration_status"], effects[first]["state"]) == ("superseded", "claimed")
    assert (effects[second]["configuration_status"], effects[second]["state"]) == ("superseded", "cancelled")


def test_retry_auth_receipt_classification_and_disable_guard(engine, case):
    with engine.begin() as connection:
        _configure(connection, case)
    assert case.approve().status_code == 200
    effect_id = _digest(case, case.revision)
    with engine.begin() as connection:
        grant = claim_effect(connection, effect_id=effect_id)
        assert grant is not None
    with engine.begin() as connection:
        assert finalize_effect(connection, grant=grant, result=EffectWriteResult(failure_category="TRANSIENT"))
    headers = case.headers()
    denied = case.client.post(
        f"{case.path}/effects/{effect_id}/retry", headers={**headers, "Cookie": ""}, json={"reason": "again"},
    )
    assert (denied.status_code, denied.json()["code"]) == (401, "SESSION_REQUIRED")
    denied = case.retry(effect_id, headers={**headers, "X-CSRF-Token": "invalid"})
    assert (denied.status_code, denied.json()["code"]) == (403, "CSRF_INVALID")
    denied = case.retry(effect_id, headers={**headers, "Origin": "https://other.test"})
    assert (denied.status_code, denied.json()["code"]) == (403, "CSRF_INVALID")
    foreign_actor, foreign_invoice, _, _, _ = seed_review_invoice(engine)
    not_owned = case.client.post(
        f"/api/v1/invoices/{foreign_invoice}/effects/{effect_id}/retry", headers=headers, json={"reason": "again"},
    )
    assert (not_owned.status_code, not_owned.json()["code"]) == (404, "EFFECT_NOT_FOUND")
    assert foreign_actor != case.actor
    accepted = case.retry(effect_id, headers={**headers, "X-Idempotency-Key": str(uuid4())})
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["retry_eligible"] == {"allowed": True, "reason_code": None}
    assert accepted.json()["attempts"][0]["retry_disposition"] == "retry_after"
    assert accepted.json()["last_failure_category"] == "TRANSIENT"
    assert accepted.json()["attempts"][0]["state"] == "failed_retryable"
    automation = case.client.get("/api/v1/automation-runs", params={
        "kind": "external_effect", "invoice_id": str(case.invoice),
    }).json()["items"]
    assert len(automation) == 1
    assert automation[0]["item_id"] == effect_id
    assert automation[0]["failure_category"] == "TRANSIENT"
    assert automation[0]["retry_disposition"] == "retry_after"
    retry_headers = case.headers()
    reason = "The temporary synthetic service failure has cleared"
    first = case.retry(effect_id, headers=retry_headers, reason=reason)
    replay = case.retry(effect_id, headers=retry_headers, reason=reason)
    assert first.status_code == replay.status_code == 202
    assert replay.json() == first.json()
    assert reason not in first.text
    history = case.client.get(f"{case.path}/history")
    assert history.status_code == 200 and reason not in history.text
    mismatch = case.retry(effect_id, headers=retry_headers, reason="Different reason")
    assert (mismatch.status_code, mismatch.json()["code"]) == (409, "IDEMPOTENCY_CONFLICT")
    with engine.connect() as connection:
        reasons = connection.scalars(sa.select(audit_event.c.safe_detail["operator_reason"].astext).where(
            sa.column("effect_id") == effect_id, audit_event.c.action == "effect.retry_scheduled",
        )).all()
        assert sorted(reasons) == sorted([reason, "Operator confirmed the local follow-up"])
        assert connection.scalar(sa.select(sa.func.count()).select_from(command_receipt).where(
            command_receipt.c.workspace_id == case.workspace, command_receipt.c.operation == "retryExternalEffect",
            command_receipt.c.state == "completed",
        )) == 2
        assert connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == effect_id,
        )) == 1
    with engine.begin() as connection:
        _configure(connection, case, version=2, enabled=False)
    denied = case.retry(effect_id)
    assert (denied.status_code, denied.json()["code"]) == (409, "RETRY_NOT_ALLOWED")
    assert case.client.get(f"{case.path}/effects/{effect_id}").json()["retry_eligible"] == {
        "allowed": False, "reason_code": "RETRY_NOT_ALLOWED",
    }


def test_distinct_disposition_removes_action_and_keeps_findings_and_approval(engine, case):
    finding_id, evidence_hash = uuid4(), "a" * 64
    with engine.begin() as connection:
        _configure(connection, case)
        connection.execute(sa.insert(validation_finding).values(
            id=finding_id, invoice_id=case.invoice, revision_id=case.revision, finding_type="possible_duplicate",
            severity="error", blocking=True, disposition="unresolved", evidence_hash=evidence_hash,
            message="Synthetic duplicate signal",
        ))
    before = case.client.get(case.path).json()["action_eligibility"]
    assert before["resolve_duplicate"]["allowed"] is True and before["approve"]["allowed"] is False
    response = case.client.post(f"{case.path}/duplicate-resolution", headers=case.headers(), json={
        "revision_id": str(case.revision), "finding_id": str(finding_id),
        "duplicate_evidence_hash": evidence_hash, "resolution": "mark_distinct", "reason": "Different invoices",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action_eligibility"]["resolve_duplicate"]["allowed"] is False
    assert body["action_eligibility"]["approve"]["allowed"] is True
    assert body["findings"][0]["finding_id"] == str(finding_id)
    approved = case.approve()
    assert approved.status_code == 200, approved.text
    assert approved.json()["state_axes"]["external_effect_state"] == "intended"
    assert approved.json()["external_effects"][0]["effect_id"] == _digest(case, case.revision)



def test_wakeup_observes_committed_effect_and_receipt_and_replay_does_not_repeat(engine, case, monkeypatch, caplog):
    assert case.approve().status_code == 200
    with engine.begin() as connection:
        _configure(connection, case)
    wakes = []
    readiness = []
    headers = case.headers()

    def broken_publish(effect_id):
        wakes.append(effect_id)
        with engine.connect() as connection:
            effects = case.effects(connection)
            receipt_state = connection.scalar(sa.select(command_receipt.c.state).where(
                command_receipt.c.workspace_id == case.workspace,
                command_receipt.c.idempotency_key == headers["X-Idempotency-Key"],
            ))
        readiness.append(([effect["effect_id"] for effect in effects], receipt_state))
        raise RuntimeError("synthetic downstream diagnostics")

    monkeypatch.setattr(case.client.app.state, "effect_delivery", broken_publish, raising=False)
    first = case.sync(headers=headers)
    replay = case.sync(headers=headers)
    effect_id = _digest(case, case.revision)
    assert first.status_code == replay.status_code == 202
    assert first.json()["effect_id"] == replay.json()["effect_id"] == effect_id
    assert readiness == [([effect_id], "completed")]
    assert wakes == [effect_id]
    assert "durable intent remains discoverable" in caplog.text
    assert "synthetic downstream diagnostics" not in caplog.text


def test_same_identity_supersession_keeps_cancelled_row_and_payload_mismatch_is_visible(engine, case):
    with engine.begin() as connection:
        _configure(connection, case)
    assert case.approve().status_code == 200
    effect_id = _digest(case, case.revision)
    original = case.headers()
    assert case.sync(headers=original).status_code == 202
    with engine.begin() as connection:
        _configure(connection, case, version=2)
    detail = case.client.get(case.path).json()
    assert detail["action_eligibility"]["synchronize"]["allowed"] is False
    stale_binding = case.sync()
    assert (stale_binding.status_code, stale_binding.json()["code"]) == (409, "STATE_CONFLICT")
    retained = case.sync(headers=original)
    assert retained.status_code == 202, retained.text
    effect = retained.json()
    assert (effect["effect_id"], effect["state"], effect["configuration_version"]) == (effect_id, "cancelled", 1)
    with engine.begin() as connection:
        _configure(connection, case, version=3, mapping={**MAPPING, "total": "Different amount column"})
    collision = case.sync()
    assert (collision.status_code, collision.json()["code"]) == (409, "STATE_CONFLICT")
    with engine.connect() as connection:
        assert len(case.effects(connection)) == 1
        assert case.effects(connection)[0]["payload_hash"] == effect["payload_hash"]
        assert case.effects(connection)[0]["state"] == "cancelled"
        assert claim_effect(connection, effect_id=effect_id) is None


@pytest.mark.parametrize(("category", "error_code", "disposition"), [
    ("AMBIGUOUS", "AMBIGUOUS_EXTERNAL_EFFECT", "reconcile_only"),
    ("PERMISSION", "RETRY_NOT_ALLOWED", "operator_action"),
    ("REMOTE_CONFLICT", "RETRY_NOT_ALLOWED", "operator_action"),
])
def test_uncertain_and_definite_permanent_effects_expose_recovery_without_write_retry(engine, case, category, error_code, disposition):
    with engine.begin() as connection:
        _configure(connection, case)
    assert case.approve().status_code == 200
    effect_id = _digest(case, case.revision)
    with engine.begin() as connection:
        grant = claim_effect(connection, effect_id=effect_id)
        assert grant is not None
    with engine.begin() as connection:
        assert finalize_effect(connection, grant=grant, result=EffectWriteResult(failure_category=category))
    effect = case.client.get(f"{case.path}/effects/{effect_id}").json()
    assert effect["retry_eligible"] == {"allowed": False, "reason_code": error_code}
    assert effect["reconcile_eligible"]["allowed"] is (category == "AMBIGUOUS")
    assert effect["conflict_recheck_eligible"]["allowed"] is (category == "REMOTE_CONFLICT")
    assert (effect["last_failure_category"], effect["attempts"][0]["retry_disposition"]) == (category, disposition)
    response = case.retry(effect_id)
    assert (response.status_code, response.json()["code"]) == (409, error_code)
    assert case.client.get(case.path).json()["approved_revision_id"] == str(case.revision)


def test_effect_command_openapi_requires_exact_routes_payloads_and_preconditions(mounted_app):
    paths = mounted_app.openapi()["paths"]
    for suffix, operation, required in (
        ("/synchronize", "synchronizeInvoice", "approved_revision_id"),
        ("/effects/{effect_id}/retry", "retryExternalEffect", "reason"),
    ):
        endpoint = paths[f"/api/v1/invoices/{{invoice_id}}{suffix}"]["post"]
        assert endpoint["operationId"] == operation
        assert {header["name"] for header in endpoint["parameters"] if header["in"] == "header"} == {
            "X-CSRF-Token", "X-Idempotency-Key", "If-Match",
        }
        body = endpoint["requestBody"]["content"]["application/json"]["schema"]
        assert body["required"] == [required] and body["additionalProperties"] is False
        response = endpoint["responses"]["202"]
        assert "ETag" in response["headers"]
        assert response["content"]["application/json"]["schema"]["$ref"].endswith("/ExternalEffect")
        assert "422" not in endpoint["responses"]


def test_retry_uses_existing_attempt_budget_and_preserves_exhausted_failure(engine, case):
    with engine.begin() as connection:
        _configure(connection, case)
    assert case.approve().status_code == 200
    effect_id = _digest(case, case.revision)
    for number in range(1, 4):
        with engine.begin() as connection:
            if number > 1:
                connection.execute(sa.update(external_effect).where(
                    external_effect.c.effect_id == effect_id,
                ).values(next_attempt_at=sa.func.clock_timestamp()))
            grant = claim_effect(connection, effect_id=effect_id)
            assert grant is not None and grant.attempt_no == number
        with engine.begin() as connection:
            assert finalize_effect(connection, grant=grant, result=EffectWriteResult(failure_category="TRANSIENT"))
        if number < 3:
            assert case.retry(effect_id).status_code == 202
    effect = case.client.get(f"{case.path}/effects/{effect_id}").json()
    assert effect["state"] == "failed_permanent"
    assert effect["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_BUDGET_EXHAUSTED"}
    assert [attempt["attempt_no"] for attempt in effect["attempts"]] == [1, 2, 3]
    exhausted = case.retry(effect_id)
    assert (exhausted.status_code, exhausted.json()["code"]) == (409, "RETRY_BUDGET_EXHAUSTED")
    assert case.client.get(case.path).json()["approved_revision_id"] == str(case.revision)
