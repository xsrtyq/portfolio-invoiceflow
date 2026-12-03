"""Production proof consumers exercised with synthetic identities and PostgreSQL."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from huey import MemoryHuey

from api.review_fixtures import migrated_engine, seed_review_invoice
from api.test_sheets_configuration import MAPPING, ORIGIN, PASSWORD, PATH
from app.application.integration_config import SheetsConfigurationChange, SheetsConfigurationService
from app.application.process_invoice import ProcessingPipeline
from app.core.config import load_sheets_production_settings
from app.documents.conversion import ConvertedDocument
from app.domain.effects import SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES
from app.main import app
from app.persistence.models.core import document_asset, invoice, operator_account
from app.persistence.models.effects import (
    external_effect,
    integration_configuration_version,
    sheets_verification,
    sheets_verification_production_binding,
)
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.repositories.effects import EffectWriteResult, configuration_execution_ready
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture
from app.security.passwords import hash_password
from app.workers import sheets_verification_task
from app.workers.effect_dispatcher import dispatch_due_effects
from app.workers.effect_task import register_effect_consumer
from app.workers.sheets_verification_task import CredentialedVerificationResult, process_sheets_verification
from isolated_postgres import require_test_database_url

_PRODUCTION = {"spreadsheet_id": "production-book", "worksheet_id": "0"}
_SANDBOX = {"spreadsheet_id": "sandbox-book", "worksheet_id": "3"}
_PRODUCTION_ENV = {
    "PRODUCTION_ENABLED": "1",
    "PRODUCTION_PRINCIPAL": "production@invoiceflow-test.iam.gserviceaccount.com",
    "PRODUCTION_SPREADSHEET_ID": _PRODUCTION["spreadsheet_id"],
    "PRODUCTION_SHEET_ID": _PRODUCTION["worksheet_id"],
    "SANDBOX_PRINCIPAL": "sandbox@invoiceflow-test.iam.gserviceaccount.com",
    "SANDBOX_SPREADSHEET_ID": _SANDBOX["spreadsheet_id"],
    "SANDBOX_SHEET_ID": _SANDBOX["worksheet_id"],
    "FAULT_EVIDENCE_SHA256": "a" * 64,
    "FAULT_SOURCE_SHA256": "b" * 64,
}


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def start_case(engine, monkeypatch, tmp_path):
    actor, invoice_id, revision, workspace, etag = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(
            operator_account.c.id == actor,
        ).values(password_hash=hash_password(PASSWORD)))
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    return actor, invoice_id, revision, workspace, etag


@pytest.fixture
def binding(monkeypatch, tmp_path):
    monkeypatch.setenv("INVOICEFLOW_SHEETS_DEPLOYMENT_EPOCH", uuid4().hex)
    monkeypatch.setenv("INVOICEFLOW_SHEETS_FAULT_EVIDENCE_PATH", str(tmp_path / "not-opened-by-api.json"))
    for name, value in _PRODUCTION_ENV.items():
        monkeypatch.setenv(f"INVOICEFLOW_SHEETS_{name}", value)
    return load_sheets_production_settings().binding


def _login(client):
    response = client.post("/api/v1/session/login", headers={"Origin": ORIGIN}, json={
        "operator_identifier": "operator", "password": PASSWORD,
    })
    assert response.status_code == 200
    return response.json()["csrf_token"]


def _headers(csrf):
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf, "X-Idempotency-Key": str(uuid4())}


def _stage_live(actor, *, target=_PRODUCTION, version=0, mapping=MAPPING):
    # The public API rejects live commands. Exercise proof consumers with
    # historical state created through the same transactional service.
    service = SheetsConfigurationService(app.state.database_engine)
    service.save(actor_id=actor, idempotency_key=str(uuid4()), change=SheetsConfigurationChange(
        version, "live", True, target, mapping,
    ))


def _request(actor, *, version=1, key=None):
    service = SheetsConfigurationService(app.state.database_engine)
    return jsonable_encoder(service.request_verification(
        actor_id=actor, idempotency_key=key or str(uuid4()), configuration_version=version,
    ))


def _save(client, csrf, *, version, mode):
    enabled = mode == "mock"
    response = client.put(PATH, headers=_headers(csrf), json={
        "base_version": version, "mode": mode, "enabled": enabled,
        "target": _PRODUCTION if enabled else None, "column_mapping": MAPPING if enabled else None,
    })
    assert response.status_code == 200, response.text


def _projection(client, expected):
    integration = client.get(PATH)
    dashboard = client.get("/api/v1/dashboard/summary")
    health = client.get("/health")
    assert integration.status_code == dashboard.status_code == 200
    assert health.json()["schema"] == "ready"
    result = integration.json()["verification"]
    assert result["state"] == dashboard.json()["sheets_evidence_state"] == health.json()["sheets_evidence_state"] == expected
    return result


def _stage_result(engine, record, digest, *, missing_lane=False):
    verification_id = UUID(record["verification_id"])
    with engine.begin() as connection:
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == verification_id,
        ).values(
            state="verified", verified_at=datetime.now(UTC),
            evidence_scopes_completed=sorted(SHEETS_VERIFICATION_SCOPES),
            credentialed_checks=sorted(SHEETS_CREDENTIAL_CHECKS),
            deterministic_fault_checks=[] if missing_lane else sorted(SHEETS_FAULT_CHECKS),
        ))
        if digest is not None:
            connection.execute(sa.insert(sheets_verification_production_binding).values(
                verification_id=verification_id, binding_digest=digest,
            ))


def _ready(workspace):
    with app.state.database_engine.connect() as connection:
        config = connection.execute(sa.select(integration_configuration_version).where(
            integration_configuration_version.c.workspace_id == workspace,
        )).mappings().one()
        return configuration_execution_ready(connection, config)


@pytest.mark.parametrize("scenario", [
    "old", "wrong_digest", "wrong_book", "wrong_tab", "principal_changed", "epoch_changed",
    "fault_artifact_changed", "missing_lane", "exact",
])
def test_production_consumers_require_current_exact_proof(engine, start_case, binding, scenario):
    actor, _, _, workspace, _ = start_case
    target = {**_PRODUCTION}
    if scenario == "wrong_book":
        target["spreadsheet_id"] = "Production-book"
    if scenario == "wrong_tab":
        target["worksheet_id"] = "3"
    with TestClient(app, base_url=ORIGIN) as client:
        _login(client)
        _stage_live(actor, target=target)
        receipt = _request(actor)
        old_proof = {
            "old": None,
            "wrong_digest": "c" * 64,
            "principal_changed": binding.model_copy(update={
                "production": binding.production.model_copy(update={
                    "principal": "old-production@invoiceflow-test.iam.gserviceaccount.com",
                }),
            }).digest,
            "epoch_changed": binding.model_copy(update={"deployment_epoch": "previous-epoch"}).digest,
            "fault_artifact_changed": binding.model_copy(update={"fault_evidence_sha256": "d" * 64}).digest,
        }
        digest = old_proof.get(scenario, binding.digest)
        _stage_result(engine, receipt, digest, missing_lane=scenario == "missing_lane")
        expected = "verified" if scenario == "exact" else "live_verification_pending"
        projected = _projection(client, expected)
        assert _ready(workspace) is (scenario == "exact")
        if scenario in old_proof or scenario in {"wrong_book", "wrong_tab"}:
            assert projected["verification_id"] is None
            assert projected["request_id"] is None
            assert projected["verified_at"] is None
        if scenario == "exact":
            assert projected["verification_id"] == receipt["verification_id"]


def test_legacy_accepts_unstamped_result_but_never_downgrades_stamped_proof(engine, start_case):
    actor, _, _, workspace, _ = start_case
    with TestClient(app, base_url=ORIGIN) as client:
        _login(client)
        _stage_live(actor, target=_SANDBOX)
        baseline = _request(actor)
        _stage_result(engine, baseline, None)
        assert _projection(client, "verified")["verification_id"] == baseline["verification_id"]
        assert _ready(workspace)
        stamped = _request(actor)
        _stage_result(engine, stamped, "a" * 64)
        assert _projection(client, "live_verification_pending")["verification_id"] is None
        assert not _ready(workspace)


def test_worker_disposes_of_a_late_production_composite(engine, start_case, binding, monkeypatch):
    actor, *_ = start_case
    with TestClient(app, base_url=ORIGIN) as client:
        _login(client)
        _stage_live(actor)
        receipt = _request(actor)
        verification_id = UUID(receipt["verification_id"])
        times = iter((1.0, 1.0, 1.0, 1000.0))
        monkeypatch.setattr(sheets_verification_task, "monotonic", lambda: next(times))
        calls = []

        def verifier(grant):
            calls.append(grant.verification_id)
            return CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)

        assert process_sheets_verification(
            engine, verification_id, verifier=verifier, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
            expected_binding=binding,
        ) == "failed"
        assert calls == [verification_id]
        with engine.connect() as connection:
            assert connection.scalar(sa.select(sheets_verification_production_binding.c.binding_digest).where(
                sheets_verification_production_binding.c.verification_id == verification_id,
            )) is None
        assert _projection(client, "failed")["failure_category"] == "AMBIGUOUS"


def _automatic_approval(engine, workspace):
    invoice_id, intent_id, run_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace))
        connection.execute(sa.insert(document_asset).values(
            id=uuid4(), invoice_id=invoice_id, media_type="application/pdf",
            byte_size=10, sha256="a" * 64, storage_key=uuid4(),
            retention_state="retained", validation_metadata={},
        ))
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id))
    result = ProcessingPipeline(
        engine, convert=lambda *_args: ConvertedDocument("# synthetic fixture"),
        extractor=DeterministicExtractionFake(FakeFixture.SAFE),
    ).process(run_id)
    assert result.disposition == "published"
    with engine.connect() as connection:
        assert connection.execute(sa.select(invoice.c.review_state, invoice.c.approved_revision_id).where(
            invoice.c.id == invoice_id,
        )).one() == ("approved_auto", result.revision_id)
    return invoice_id


def _process_proof(engine, receipt, binding, *, faults=SHEETS_FAULT_CHECKS, verifier=None):
    def valid(_grant):
        return CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)

    return process_sheets_verification(
        engine, UUID(receipt["verification_id"]), verifier=verifier or valid,
        deterministic_fault_checks=faults, expected_binding=binding,
    )


def test_manual_and_auto_effects_wait_for_proof_and_explicit_retry_rechecks_it(start_case, binding):
    actor, manual_id, revision, workspace, etag = start_case
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = _login(client)
        _stage_live(actor)
        approved = client.post(
            f"/api/v1/invoices/{manual_id}/approve", headers={**_headers(csrf), "If-Match": etag},
            json={"revision_id": str(revision)},
        )
        assert approved.status_code == 200, approved.text
        engine = app.state.database_engine
        automatic_id = _automatic_approval(engine, workspace)
        with engine.connect() as connection:
            rows = connection.execute(sa.select(
                external_effect.c.invoice_id, external_effect.c.effect_id, external_effect.c.state,
            ).where(external_effect.c.workspace_id == workspace)).all()
        assert {row.state for row in rows} == {"intended"}
        effects = {row.invoice_id: row.effect_id for row in rows}
        assert set(effects) == {manual_id, automatic_id}

        calls = []

        class Writer:
            def write(self, grant, *, begin_write):
                begin_write()
                calls.append((grant.invoice_id, grant.spreadsheet_id, grant.worksheet_id))
                if grant.invoice_id == manual_id:
                    return EffectWriteResult(failure_category="TRANSIENT")
                return EffectWriteResult(
                    remote_invoice_id=grant.invoice_id, remote_revision_id=grant.revision_id,
                    remote_effect_id=grant.effect_id, remote_payload_hash=grant.payload_hash,
                )

        huey = MemoryHuey(immediate=True)
        task = register_effect_consumer(huey, engine, Writer(), mode="live")

        def dispatch():
            return set(dispatch_due_effects(engine, huey, task, mode="live")) & set(effects.values())

        assert dispatch() == set()
        for effect_id in effects.values():
            task(effect_id)
        assert calls == []

        mismatched = _request(actor)
        _stage_result(engine, mismatched, "c" * 64)
        assert dispatch() == set()
        for effect_id in effects.values():
            task(effect_id)
        assert calls == []

        valid = _request(actor)
        assert _process_proof(engine, valid, binding) == "verified"
        assert _projection(client, "verified")["verification_id"] == valid["verification_id"]
        assert dispatch() == set(effects.values())
        assert sorted(calls) == sorted([
            (manual_id, "production-book", "0"), (automatic_id, "production-book", "0"),
        ])
        invoice_path = f"/api/v1/invoices/{manual_id}"
        retry_path = f"{invoice_path}/effects/{effects[manual_id]}"

        def retry():
            headers = {**_headers(csrf), "If-Match": client.get(invoice_path).headers["etag"]}
            return client.post(f"{retry_path}/retry", headers=headers, json={"reason": "synthetic retry"})

        new = _request(actor)
        assert _projection(client, "live_verification_pending")["verification_id"] == new["verification_id"]
        assert client.get(retry_path).json()["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}
        rejected = retry()
        assert (rejected.status_code, rejected.json()["code"]) == (409, "RETRY_NOT_ALLOWED")
        assert _process_proof(engine, new, binding, faults=None) == "failed"
        assert _projection(client, "failed")["verification_id"] == new["verification_id"]
        assert retry().status_code == 409
        assert dispatch() == set()
        fresh = _request(actor)
        assert _process_proof(engine, fresh, binding) == "verified"
        assert retry().status_code == 202


def test_mapping_save_between_claim_and_finalize_keeps_original_receipt(start_case, binding):
    actor, *_ = start_case
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = _login(client)
        _stage_live(actor)
        verification_key = str(uuid4())
        receipt = _request(actor, key=verification_key)

        def save_while_claimed(grant):
            assert grant.configuration_version == 1 and grant.column_mapping == MAPPING
            _stage_live(actor, version=1, mapping={**MAPPING, "total": "new total"})
            return CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)

        engine = app.state.database_engine
        assert _process_proof(engine, receipt, binding, verifier=save_while_claimed) == "stale"
        assert _request(actor, key=verification_key) == receipt
        assert _projection(client, "live_verification_pending")["verification_id"] is None
        fresh = _request(actor, version=2)
        assert _process_proof(engine, fresh, binding) == "verified"
        assert _projection(client, "verified")["verification_id"] == fresh["verification_id"]
        with engine.connect() as connection:
            assert connection.scalars(sa.select(sheets_verification_production_binding.c.verification_id).where(
                sheets_verification_production_binding.c.verification_id.in_([
                    UUID(receipt["verification_id"]), UUID(fresh["verification_id"]),
                ]),
            )).all() == [UUID(fresh["verification_id"])]

        _save(client, csrf, version=2, mode="disabled")
        assert _projection(client, "not_applicable")["verification_id"] is None
        _save(client, csrf, version=3, mode="mock")
        assert _projection(client, "mock_demo")["verification_id"] is None
