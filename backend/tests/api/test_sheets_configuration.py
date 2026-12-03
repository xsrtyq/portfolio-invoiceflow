"""T23 Product API tests using the real session and PostgreSQL authority."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Queue
from threading import Barrier, Event
from time import monotonic
from uuid import UUID, uuid4

from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.main import app
from app.application import integration_config
from app.application.review_commands import ReviewCommandError
from app.persistence.models.core import command_receipt, extraction_revision, invoice, operator_account
from app.persistence.models.effects import (
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
    sheets_destination,
    sheets_verification,
)
from app.persistence.models.review import audit_event
from app.persistence.repositories.effects import (
    EffectWriteResult, claim_effect, create_effect_intent, finalize_effect,
)
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import lock_invoice
from app.security.passwords import hash_password
from isolated_postgres import require_test_database_url


ORIGIN = "https://sheets-config.test"
PASSWORD = "synthetic-sheets-config-password"
PATH = "/api/v1/integrations/sheets"
RISK_HEADER = "X-Sheets-Superseded-Remote-Risk"
TARGET = {"spreadsheet_id": "synthetic-book", "worksheet_id": "synthetic-tab"}
MAPPING = {
    name: name for name in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )
}
CREDENTIALS = ["authentication", "permissions", "mapping", "create", "update", "read", "write", "reconciliation_read"]
FAULTS = ["quota_or_rate_limit", "timeout", "transient_failure", "ambiguous_response", "remote_conflict", "safe_reconciliation"]


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@dataclass(frozen=True)
class Case:
    client: TestClient
    actor: UUID
    workspace: UUID
    revision: UUID
    csrf: str

    def headers(self, key=None):
        return {"Origin": ORIGIN, "X-CSRF-Token": self.csrf, "X-Idempotency-Key": str(key or uuid4())}

    def save(self, base, mode="mock", *, headers=None, **fields):
        enabled = mode != "disabled"
        return self.client.put(PATH, headers=self.headers() if headers is None else headers, json={
            "base_version": base, "mode": mode, "enabled": enabled,
            "target": TARGET if enabled else None, "column_mapping": MAPPING if enabled else None,
            **fields,
        })

    def verify(self, version, *, headers=None):
        return self.client.post(
            f"{PATH}/verify", headers=self.headers() if headers is None else headers,
            json={"configuration_version": version},
        )


@pytest.fixture
def case(engine, monkeypatch, tmp_path):
    actor, _, revision, workspace, _ = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(
            operator_account.c.id == actor,
        ).values(password_hash=hash_password(PASSWORD)))
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post("/api/v1/session/login", headers={"Origin": ORIGIN}, json={
            "operator_identifier": "operator", "password": PASSWORD,
        })
        assert login.status_code == 200
        yield Case(client, actor, workspace, revision, login.json()["csrf_token"])


def _rows(connection, table, case):
    return connection.execute(
        sa.select(table).where(table.c.workspace_id == case.workspace)
    ).mappings().all()


def _state_keys(response):
    data = response.json()
    return data["mode"], data["version"], data["verification"]["state"], data["verification"]["verification_id"]


def test_first_start_disabled_and_mock_are_truthful_read_projections(engine, case):
    first = case.client.get(PATH)
    assert first.status_code == 200
    assert _state_keys(first) == ("not_configured", 0, "not_configured", None)
    assert all(first.json()[field] is None for field in ("configuration_id", "target", "column_mapping"))
    assert first.headers[RISK_HEADER] == "false"
    assert case.verify(1).json()["code"] == "LIVE_SHEETS_UNAVAILABLE"

    assert _state_keys(case.save(0, "disabled")) == ("disabled", 1, "not_applicable", None)
    assert case.client.get(PATH).json()["target"] is None
    assert case.verify(1).json()["code"] == "LIVE_SHEETS_UNAVAILABLE"

    mock = case.save(1)
    assert _state_keys(mock) == ("mock", 2, "mock_demo", None)
    assert mock.json() == case.client.get(PATH).json()
    assert mock.json()["verification"]["evidence_scopes_completed"] == []
    assert (mock.json()["target"], mock.json()["column_mapping"]) == (TARGET, MAPPING)
    assert case.verify(2).json()["code"] == "LIVE_SHEETS_UNAVAILABLE"
    with engine.connect() as connection:
        for table in (sheets_destination, external_effect, sheets_verification):
            assert not _rows(connection, table, case)
        assert len(_rows(connection, integration_configuration, case)) == 1


def test_auth_csrf_mapping_and_secret_fields_fail_before_write(engine, case, caplog):
    headers = case.headers()
    assert case.save(0, headers={**headers, "X-CSRF-Token": "wrong"}).json()["code"] == "CSRF_INVALID"
    assert case.verify(1, headers={**headers, "Origin": "https://untrusted.test"}).status_code == 403
    sentinel = "synthetic-secret-fixture-should-not-appear"
    secret = case.save(0, target={**TARGET, "private_key": sentinel})
    assert secret.status_code == 400 and secret.json()["code"] == "SECRET_FIELD_FORBIDDEN"
    assert sentinel not in secret.text and sentinel not in caplog.text
    for fields in (
        {"column_mapping": {**MAPPING, "total": MAPPING["subtotal"]}},
        {"column_mapping": {**MAPPING, "total": "_invoiceflow_effect_id"}},
        {"column_mapping": {**MAPPING, "total": "  "}},
        {"column_mapping": {key: value for key, value in MAPPING.items() if key != "approved_at"}},
        {"target": None},
        {"enabled": False},
    ):
        response = case.save(0, **fields)
        assert (response.status_code, response.json()["code"]) == (422, "INVALID_MAPPING")
    case.client.cookies.clear()
    assert case.client.get(PATH).status_code == 401
    assert case.save(0).status_code == 401
    assert case.verify(1).status_code == 401
    with engine.connect() as connection:
        for table in (integration_configuration, integration_configuration_version, sheets_verification, command_receipt):
            assert not _rows(connection, table, case)


def test_first_save_race_and_receipts_preserve_original_version(engine, case):
    start = Barrier(2, timeout=10)
    commands = [case.headers(), case.headers()]

    def compete(headers):
        start.wait()
        return case.save(0, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(compete, commands))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(index for index, response in enumerate(responses) if response.status_code == 200)
    assert responses[1 - winner].json()["code"] == "CONFIGURATION_CONFLICT"
    assert case.save(1, "disabled", target=TARGET, column_mapping=MAPPING).status_code == 200
    assert case.save(0, headers=commands[winner]).json() == responses[winner].json()
    assert case.save(0, "disabled", headers=commands[winner]).json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert case.save(0, headers=commands[1 - winner]).json()["code"] == "CONFIGURATION_CONFLICT"
    assert _state_keys(case.client.get(PATH)) == ("disabled", 2, "not_applicable", None)
    with engine.connect() as connection:
        assert {row["version"] for row in _rows(connection, integration_configuration_version, case)} == {1, 2}
        assert len({row["configuration_id"] for row in _rows(connection, integration_configuration_version, case)}) == 1


def _seed_legacy_live(engine, case, base):
    # Recreate a version written by an older edition without reopening the public command.
    return integration_config.SheetsConfigurationService(engine).save(
        actor_id=case.actor, idempotency_key=str(uuid4()),
        change=integration_config.SheetsConfigurationChange(base, "live", True, TARGET, MAPPING),
    )


def _legacy_verify(engine, case, version, headers=None):
    service = integration_config.SheetsConfigurationService(
        engine, verification_delivery=getattr(case.client.app.state, "sheets_verification_delivery", None),
    )
    return jsonable_encoder(service.request_verification(
        actor_id=case.actor, idempotency_key=(headers or case.headers())["X-Idempotency-Key"],
        configuration_version=version,
    ))


def test_verification_acceptance_receipt_and_evidence_are_version_bound(engine, case, monkeypatch):
    published = []

    def inspect_committed_intent(verification_id):
        with engine.connect() as connection:
            row = connection.execute(sa.select(sheets_verification).where(
                sheets_verification.c.id == verification_id,
            )).mappings().one()
        assert row["state"] == "live_verification_pending"
        published.append(verification_id)

    monkeypatch.setattr(case.client.app.state, "sheets_verification_delivery", inspect_committed_intent, raising=False)
    _seed_legacy_live(engine, case, 0)
    with pytest.raises(ReviewCommandError, match="CONFIGURATION_CONFLICT"):
        _legacy_verify(engine, case, 2)
    headers = case.headers()
    pending = _legacy_verify(engine, case, 1, headers)
    verification_id = UUID(pending["verification_id"])
    assert published == [verification_id]
    assert pending["state"] == "live_verification_pending"
    assert pending["credentialed_checks"] == pending["deterministic_fault_checks"] == pending["evidence_scopes_completed"] == []
    assert case.client.get(PATH).json()["verification"] == pending
    assert _legacy_verify(engine, case, 1, headers) == pending
    with pytest.raises(ReviewCommandError, match="VERIFICATION_IN_PROGRESS"):
        _legacy_verify(engine, case, 1)
    with pytest.raises(ReviewCommandError, match="IDEMPOTENCY_CONFLICT"):
        _legacy_verify(engine, case, 2, headers)
    assert published == [verification_id]

    with engine.begin() as connection:
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == verification_id,
        ).values(state="failed", failure_category="PERMISSION"))
    failed = case.client.get(PATH).json()["verification"]
    assert (failed["verification_id"], failed["failure_category"], failed["state"], failed["request_id"]) == (
        str(verification_id), "PERMISSION", "failed", pending["request_id"],
    )
    assert _legacy_verify(engine, case, 1, headers) == pending

    second = _legacy_verify(engine, case, 1)
    assert second["verification_id"] != pending["verification_id"]
    with engine.begin() as connection:
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == UUID(second["verification_id"]),
        ).values(
            state="verified", verified_at=datetime.now(UTC), credentialed_checks=CREDENTIALS,
            evidence_scopes_completed=["credentialed_sandbox"],
        ))
    partial = case.client.get(PATH).json()["verification"]
    assert partial["state"] == "live_verification_pending" and partial["verified_at"] is None
    with engine.begin() as connection:
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == UUID(second["verification_id"]),
        ).values(
            deterministic_fault_checks=FAULTS,
            evidence_scopes_completed=["credentialed_sandbox", "deterministic_fault_evidence"],
        ))
    verified = case.client.get(PATH).json()["verification"]
    assert verified["state"] == "verified" and verified["verified_at"] is not None
    assert set(verified["deterministic_fault_checks"]) == set(FAULTS)
    _seed_legacy_live(engine, case, 1)
    assert _state_keys(case.client.get(PATH)) == ("live", 2, "live_verification_pending", None)


def test_failed_wakeup_keeps_pending_intent_replayable(engine, case, monkeypatch, caplog):
    secret = "synthetic-provider-failure-context"

    def failed_delivery(_verification_id):
        raise RuntimeError(secret)

    monkeypatch.setattr(case.client.app.state, "sheets_verification_delivery", failed_delivery, raising=False)
    _seed_legacy_live(engine, case, 0)
    headers = case.headers()
    response = _legacy_verify(engine, case, 1, headers)
    assert _legacy_verify(engine, case, 1, headers) == response
    assert case.client.get(PATH).json()["verification"] == response
    assert secret not in caplog.text
    with engine.connect() as connection:
        assert len(_rows(connection, sheets_verification, case)) == 1


def test_reconnect_resolves_committed_verification_and_replay_keeps_the_receipt(engine, case, monkeypatch):
    _seed_legacy_live(engine, case, 0)

    class UnacknowledgedVerificationCommit(integration_config.UnitOfWork):
        def commit(self):
            super().commit()
            raise RuntimeError("synthetic lost commit acknowledgement")

    headers = case.headers()
    with monkeypatch.context() as patch:
        patch.setattr(integration_config, "UnitOfWork", UnacknowledgedVerificationCommit)
        accepted = _legacy_verify(engine, case, 1, headers)
    assert accepted == _legacy_verify(engine, case, 1, headers)
    assert accepted == case.client.get(PATH).json()["verification"]
    with engine.connect() as connection:
        assert len(_rows(connection, sheets_verification, case)) == 1
        verify_receipts = [
            row for row in _rows(connection, command_receipt, case)
            if row["operation"] == "verifySheetsConfiguration"
        ]
        assert len(verify_receipts) == 1 and verify_receipts[0]["response_status"] == 202


def _approved_invoice(engine, case):
    invoice_id, revision_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(invoice).values(
            id=invoice_id, workspace_id=case.workspace, lifecycle="active", review_state="review_required", state_version=1,
        ))
        fields = connection.scalar(sa.select(extraction_revision.c.fields).where(extraction_revision.c.id == case.revision))
        fields = {**fields, "invoice_number": str(invoice_id)}
        connection.execute(sa.insert(extraction_revision).values(
            id=revision_id, invoice_id=invoice_id, revision_sequence=1, origin="human", fields=fields,
            normalized_vendor_name="acme", normalized_invoice_number=str(invoice_id),
        ))
        row = connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            current_revision_id=revision_id,
        ).returning(*invoice.c)).mappings().one()
        etag = invoice_authority_etag(connection, row)
    approved = case.client.post(
        f"/api/v1/invoices/{invoice_id}/approve",
        headers={**case.headers(), "If-Match": etag}, json={"revision_id": str(revision_id)},
    )
    assert approved.status_code == 200
    return invoice_id, revision_id


def _intent(engine, case, approved):
    invoice_id, revision_id = approved
    with engine.begin() as connection:
        owner = lock_invoice(connection, workspace_id=case.workspace, invoice_id=invoice_id)
        result = create_effect_intent(connection, owner, revision_id=revision_id, actor_id=case.actor)
        assert result.effect is not None and result.created
        return result.effect["effect_id"]


def test_policy_b_rolls_back_cancellation_and_preserves_frozen_history(engine, case, monkeypatch):
    owners = [_approved_invoice(engine, case) for _ in range(5)]
    assert case.save(0).status_code == 200
    intended, retry_wait, claimed, ambiguous, succeeded = [_intent(engine, case, owner) for owner in owners]
    with engine.begin() as connection:
        for effect_id, result in (
            (retry_wait, EffectWriteResult(failure_category="TRANSIENT")),
            (ambiguous, EffectWriteResult(failure_category="AMBIGUOUS")),
            (succeeded, EffectWriteResult()),
        ):
            grant = claim_effect(connection, effect_id=effect_id)
            assert grant is not None
            assert finalize_effect(connection, grant=grant, result=result)
        before_attempts = connection.execute(sa.select(external_effect_attempt).where(
            external_effect_attempt.c.effect_id.in_([retry_wait, ambiguous, succeeded]),
        )).mappings().all()
        before_results = connection.execute(sa.select(external_effect_result).where(
            external_effect_result.c.attempt_id.in_([row["id"] for row in before_attempts]),
        )).mappings().all()

    def state():
        with engine.connect() as connection:
            return {row["effect_id"]: row for row in _rows(connection, external_effect, case)}

    def fail_audit(*args, **kwargs):
        raise RuntimeError("synthetic audit failure after cancellation")

    before = state()
    headers = case.headers()
    with monkeypatch.context() as patch:
        patch.setattr(integration_config, "append_audit_event", fail_audit)
        with pytest.raises(RuntimeError, match="after cancellation"):
            case.save(1, "disabled", headers=headers)
    assert state() == before
    assert _state_keys(case.client.get(PATH))[:2] == ("mock", 1)
    with engine.connect() as connection:
        assert {row["version"] for row in _rows(connection, integration_configuration_version, case)} == {1}
        assert str(headers["X-Idempotency-Key"]) not in {row["idempotency_key"] for row in _rows(connection, command_receipt, case)}

    save_backend = Queue()
    current_configuration = integration_config._current_configuration

    def observe_authority(connection, workspace_id, *, lock):
        save_backend.put(connection.scalar(sa.select(sa.func.pg_backend_pid())))
        return current_configuration(connection, workspace_id, lock=lock)

    monkeypatch.setattr(integration_config, "_current_configuration", observe_authority)
    pause = Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as connection:
            frozen = claim_effect(connection, effect_id=claimed)
            assert frozen is not None
            claim_backend = connection.scalar(sa.select(sa.func.pg_backend_pid()))
            saved_future = executor.submit(case.save, 1, "disabled", headers=headers)
            saver = save_backend.get(timeout=10)
            deadline = monotonic() + 10
            while claim_backend not in connection.scalar(sa.select(sa.func.pg_blocking_pids(saver))):
                assert monotonic() < deadline and not saved_future.done()
                pause.wait(0.01)
        saved = saved_future.result(timeout=10)

    assert saved.status_code == 200 and saved.headers[RISK_HEADER] == "true"
    assert _state_keys(case.client.get(PATH))[:2] == ("disabled", 2)
    assert case.client.get(PATH).headers[RISK_HEADER] == "true"
    after = state()
    assert {key: row["state"] for key, row in after.items()} == {
        intended: "cancelled", retry_wait: "cancelled", claimed: "claimed",
        ambiguous: "ambiguous", succeeded: "succeeded",
    }
    assert after[retry_wait]["next_attempt_at"] is None
    assert after[claimed]["current_attempt_token"] == frozen.attempt_token
    assert after[ambiguous] == before[ambiguous]
    assert after[succeeded] == before[succeeded]
    with engine.begin() as connection:
        assert claim_effect(connection, effect_id=intended) is None
        assert finalize_effect(connection, grant=frozen, result=EffectWriteResult())
        for row in before_attempts:
            assert connection.execute(sa.select(external_effect_attempt).where(
                external_effect_attempt.c.id == row["id"],
            )).mappings().one() == row
        for row in before_results:
            assert connection.execute(sa.select(external_effect_result).where(
                external_effect_result.c.id == row["id"],
            )).mappings().one() == row
        summaries = connection.scalars(sa.select(audit_event.c.safe_detail).where(
            audit_event.c.workspace_id == case.workspace,
            audit_event.c.action == "integration.sheets.configuration_saved",
        )).all()
        assert {entry["configuration_version"]: entry["cancelled_unclaimed_count"] for entry in summaries} == {1: 0, 2: 2}
        assert any(entry["configuration_version"] == 2 and entry["superseded_remote_risk"] for entry in summaries)

    reenabling = case.save(2)
    assert reenabling.status_code == 200
    assert reenabling.json()["configuration_id"] == saved.json()["configuration_id"]
    replacement = _intent(engine, case, owners[0])
    assert replacement != intended
    assert state()[replacement]["mapping_version"] != after[intended]["mapping_version"]
    replayed = case.save(1, "disabled", headers=headers)
    assert replayed.json() == saved.json() and replayed.headers[RISK_HEADER] == "true"


def test_public_live_rejections_and_return_to_mock_keep_committed_effect(engine, case):
    approved = _approved_invoice(engine, case)
    assert case.save(0).status_code == 200
    effect_id = _intent(engine, case, approved)
    with engine.begin() as connection:
        grant = claim_effect(connection, effect_id=effect_id)
        assert grant is not None
        assert finalize_effect(connection, grant=grant, result=EffectWriteResult())

    def snapshot():
        with engine.connect() as connection:
            effect = dict(connection.execute(sa.select(external_effect).where(
                external_effect.c.effect_id == effect_id,
            )).mappings().one())
            attempt = dict(connection.execute(sa.select(external_effect_attempt).where(
                external_effect_attempt.c.effect_id == effect_id,
            )).mappings().one())
            return effect, attempt

    saved = case.client.get(PATH).json()
    original = snapshot()
    attempted = case.save(1, "live")
    assert (attempted.status_code, attempted.json()["code"]) == (409, "LIVE_SHEETS_UNAVAILABLE")
    assert case.client.get(PATH).json() == saved

    _seed_legacy_live(engine, case, 1)
    legacy = case.client.get(PATH).json()
    assert (legacy["mode"], legacy["version"]) == ("live", 2)
    verified = case.verify(2)
    assert (verified.status_code, verified.json()["code"]) == (409, "LIVE_SHEETS_UNAVAILABLE")
    assert case.client.get(PATH).json() == legacy
    with engine.connect() as connection:
        assert not _rows(connection, sheets_verification, case)
        assert {row["version"] for row in _rows(connection, integration_configuration_version, case)} == {1, 2}
        assert all(row["operation"] != "verifySheetsConfiguration" for row in _rows(connection, command_receipt, case))

    assert _state_keys(case.save(2))[:2] == ("mock", 3)
    assert snapshot() == original
    detail = case.client.get(f"/api/v1/invoices/{approved[0]}").json()
    assert detail["approved_revision_id"] == str(approved[1])
    assert len(detail["external_effects"]) == 1


def test_openapi_preserves_closed_body_and_declares_the_risk_header():
    document = app.openapi()
    # FastAPI emits request-model references into the document components shared with the response.
    expected_components = {"SheetsTarget", "SheetsColumnMapping", "SheetsConfiguration", "SheetsVerification"}
    assert expected_components <= document["components"]["schemas"].keys()
    resources = document["paths"][PATH]
    assert resources["get"]["operationId"] == "getSheetsConfiguration"
    assert resources["put"]["operationId"] == "updateSheetsConfiguration"
    for method in ("get", "put"):
        header = resources[method]["responses"]["200"]["headers"][RISK_HEADER]
        assert header["schema"] == {"type": "string", "enum": ["true", "false"]}
    assert document["components"]["schemas"]["SheetsConfiguration"]["additionalProperties"] is False
    verify = document["paths"][f"{PATH}/verify"]["post"]
    assert verify["operationId"] == "verifySheetsConfiguration"
    assert set(verify["responses"]) == {"400", "401", "403", "409", "500", "503"}
    assert "LIVE_SHEETS_UNAVAILABLE" in verify["x-error-codes"]
