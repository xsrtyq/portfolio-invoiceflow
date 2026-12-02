"""Verify Sheets intent ownership and evidence against disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.integration_config import SheetsConfigurationChange, SheetsConfigurationService
from app.domain.effects import SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES
from app.persistence.clock import database_now
from app.persistence.models.effects import sheets_verification
from app.persistence.models.review import audit_event
from app.persistence.repositories import sheets_verification as repository
from app.workers.sheets_verification_task import (
    CredentialedVerificationResult,
    process_due_sheets_verifications,
    process_sheets_verification,
)
from isolated_postgres import require_test_database_url, sqlalchemy_url

_MAPPING = {name: name for name in (
    "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
    "currency", "subtotal", "tax", "total", "approved_at",
)}
_TARGET = {"spreadsheet_id": "synthetic-book", "worksheet_id": "synthetic-tab"}
_FULL_RESULT = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS)
_PRIVATE = "synthetic-transport-detail"


@pytest.fixture(scope="module")
def engine():
    # Scans must not pick up pending rows left by other modules or earlier runs.
    database_url = require_test_database_url()
    admin = sa.create_engine(sqlalchemy_url(database_url))
    schema = f"t23_verification_{uuid4().hex}"
    try:
        with admin.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
        try:
            with pytest.MonkeyPatch.context() as patch:
                # Use libpq's schema option to keep percent escapes out of Alembic config.
                url = sa.make_url(database_url).difference_update_query(("options",))
                patch.setenv("INVOICEFLOW_TEST_DATABASE_URL", url.render_as_string(hide_password=False))
                patch.setenv("PGOPTIONS", f"-csearch_path={schema}")
                with migrated_engine() as isolated:
                    yield isolated
        finally:
            with admin.begin() as connection:
                connection.execute(sa.schema.DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


def _save(service, actor, base_version, mode="live"):
    enabled = mode != "disabled"
    return service.save(
        actor_id=actor, idempotency_key=str(uuid4()),
        change=SheetsConfigurationChange(
            base_version, mode, enabled, _TARGET if enabled else None, _MAPPING if enabled else None,
        ),
    )


def _request(service, actor, version=1):
    return service.request_verification(
        actor_id=actor, idempotency_key=str(uuid4()), configuration_version=version,
    )


def _intent(engine):
    service = SheetsConfigurationService(engine)
    actor, _, _, workspace, _ = seed_review_invoice(engine)
    _save(service, actor, 0)
    return service, actor, workspace, _request(service, actor)


def _row(engine, verification_id):
    with engine.connect() as connection:
        return connection.execute(sa.select(sheets_verification).where(
            sheets_verification.c.id == verification_id,
        )).mappings().one()


def _expire(engine, verification_id):
    with engine.begin() as connection:
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == verification_id,
        ).values(lease_expires_at=database_now(connection) - timedelta(seconds=1)))


def _no_remote(_grant):
    pytest.fail("only a current, committed and unexpired grant may enter the verifier")


def test_duplicate_wakeups_observe_one_committed_grant_and_verified_projection(engine):
    service, _, workspace, request = _intent(engine)
    verification_id = request["verification_id"]
    entered, release = Event(), Event()

    def verify(grant):
        assert engine.pool.checkedout() == 0
        row = _row(engine, verification_id)
        assert row["state"] == "claimed"
        assert (row["claim_token"], row["lease_expires_at"]) == (grant.claim_token, grant.lease_expires_at)
        assert (grant.verification_id, grant.workspace_id, grant.configuration_version) == (
            verification_id, workspace, 1,
        )
        assert (grant.spreadsheet_id, grant.worksheet_id, grant.column_mapping) == (
            _TARGET["spreadsheet_id"], _TARGET["worksheet_id"], _MAPPING,
        )
        with pytest.raises(TypeError):
            grant.column_mapping["total"] = "changed"
        entered.set()
        assert release.wait(15)
        return _FULL_RESULT

    with ThreadPoolExecutor(max_workers=1) as executor:
        original = executor.submit(
            process_sheets_verification, engine, verification_id, verifier=verify,
            deterministic_fault_checks=SHEETS_FAULT_CHECKS,
        )
        try:
            assert entered.wait(15)
            assert process_sheets_verification(
                engine, verification_id, verifier=_no_remote, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
            ) == "not_due"
            assert service.get(workspace).body["verification"] == request
        finally:
            release.set()
        assert original.result(timeout=15) == "verified"

    final = service.get(workspace).body["verification"]
    assert final["verification_id"] == verification_id and final["request_id"] == request["request_id"]
    assert final["state"] == "verified" and final["verified_at"] is not None
    assert final["evidence_scopes_completed"] == sorted(SHEETS_VERIFICATION_SCOPES)
    assert final["credentialed_checks"] == sorted(SHEETS_CREDENTIAL_CHECKS)
    assert final["deterministic_fault_checks"] == sorted(SHEETS_FAULT_CHECKS)


def test_scan_orders_due_intents_and_skips_old_pending_and_configuration_without_intent(engine):
    service, old_actor, _, old_request = _intent(engine)
    _save(service, old_actor, 1, "disabled")
    not_requested_actor, _, _, not_requested_workspace, _ = seed_review_invoice(engine)
    _save(service, not_requested_actor, 0)
    _, _, _, first = _intent(engine)
    _, _, _, second = _intent(engine)
    old_id, first_id, second_id = (
        intent["verification_id"] for intent in (old_request, first, second)
    )
    with engine.begin() as connection:
        # Force a tie in the primary order so stable verification identity decides.
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id.in_((first_id, second_id)),
        ).values(created_at=database_now(connection) - timedelta(days=1)))

    calls = []

    def verify(grant):
        calls.append(grant.verification_id)
        return _FULL_RESULT

    for count in (1, 2):
        process_due_sheets_verifications(
            engine, verifier=verify, deterministic_fault_checks=SHEETS_FAULT_CHECKS, batch_size=1,
        )
        assert calls == sorted((first_id, second_id))[:count]
    assert process_sheets_verification(
        engine, old_id, verifier=_no_remote, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
    ) == "not_due"
    assert _row(engine, old_id)["state"] == "live_verification_pending"
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sheets_verification).where(
            sheets_verification.c.workspace_id == not_requested_workspace,
        )) == 0
    assert service.get(not_requested_workspace).body["verification"]["verification_id"] is None


def test_supersession_during_verifier_rejects_finish_and_reaps_the_old_grant(engine):
    service, actor, workspace, request = _intent(engine)
    verification_id = request["verification_id"]

    def verify(_grant):
        assert engine.pool.checkedout() == 0
        _save(service, actor, 1)
        return _FULL_RESULT

    assert process_sheets_verification(
        engine, verification_id, verifier=verify, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
    ) == "stale"
    assert _row(engine, verification_id)["state"] == "claimed"
    assert service.get(workspace).body["verification"]["verification_id"] is None
    _expire(engine, verification_id)
    process_due_sheets_verifications(
        engine, verifier=_no_remote, deterministic_fault_checks=SHEETS_FAULT_CHECKS, batch_size=10,
    )
    assert _row(engine, verification_id)["failure_category"] == "AMBIGUOUS"
    assert _row(engine, verification_id)["verified_at"] is None


def test_finish_requires_matching_token_and_expiration_drops_late_evidence(engine):
    service, _, workspace, request = _intent(engine)
    verification_id = request["verification_id"]

    def verify(grant):
        for impostor in (replace(grant, claim_token=uuid4()), replace(grant, configuration_version=2)):
            with engine.begin() as connection:
                assert repository.finalize_verification(
                    connection, impostor, _FULL_RESULT, SHEETS_FAULT_CHECKS,
                ) == "stale"
        assert _row(engine, verification_id)["state"] == "claimed"
        _expire(engine, verification_id)
        return _FULL_RESULT

    assert process_sheets_verification(
        engine, verification_id, verifier=verify, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
    ) == "failed"
    result = service.get(workspace).body["verification"]
    assert result["state"] == "failed" and result["failure_category"] == "AMBIGUOUS"
    assert result["credentialed_checks"] == result["deterministic_fault_checks"] == []
    assert result["verified_at"] is None
    assert process_sheets_verification(
        engine, verification_id, verifier=_no_remote, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
    ) == "not_due"


def test_grant_expired_before_verifier_is_never_used(engine):
    _, _, _, request = _intent(engine)
    verification_id = request["verification_id"]
    assert process_sheets_verification(
        engine, verification_id, verifier=_no_remote, deterministic_fault_checks=SHEETS_FAULT_CHECKS,
        lease_duration=timedelta(microseconds=1),
    ) == "failed"
    row = _row(engine, verification_id)
    assert (row["state"], row["failure_category"]) == ("failed", "AMBIGUOUS")
    assert row["verified_at"] is None


@pytest.mark.parametrize(
    ("observed", "faults", "expected"),
    [
        (CredentialedVerificationResult(failure_category="AUTHENTICATION"), SHEETS_FAULT_CHECKS, "AUTHENTICATION"),
        (CredentialedVerificationResult(failure_category="PERMISSION"), SHEETS_FAULT_CHECKS, "PERMISSION"),
        (CredentialedVerificationResult(failure_category="MAPPING"), SHEETS_FAULT_CHECKS, "MAPPING"),
        (CredentialedVerificationResult(("authentication",)), SHEETS_FAULT_CHECKS, "AMBIGUOUS"),
        (_FULL_RESULT, SHEETS_FAULT_CHECKS - {"safe_reconciliation"}, "AMBIGUOUS"),
        (_FULL_RESULT, SHEETS_FAULT_CHECKS | {_PRIVATE}, "AMBIGUOUS"),
        (_FULL_RESULT, (*SHEETS_FAULT_CHECKS, "timeout"), "AMBIGUOUS"),
        (CredentialedVerificationResult([*SHEETS_CREDENTIAL_CHECKS, {"private": _PRIVATE}]), SHEETS_FAULT_CHECKS, "AMBIGUOUS"),
        (CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, _PRIVATE), SHEETS_FAULT_CHECKS, "AMBIGUOUS"),
        (False, SHEETS_FAULT_CHECKS, "AMBIGUOUS"),
        (RuntimeError(_PRIVATE), SHEETS_FAULT_CHECKS, "AMBIGUOUS"),
    ],
)
def test_worker_failures_preserve_only_allowlisted_evidence(engine, observed, faults, expected):
    service, actor, workspace, request = _intent(engine)
    verification_id = request["verification_id"]

    def verify(_grant):
        if isinstance(observed, Exception):
            raise observed
        return observed

    assert process_sheets_verification(
        engine, verification_id, verifier=verify, deterministic_fault_checks=faults,
    ) == "failed"
    row = _row(engine, verification_id)
    assert row["failure_category"] == expected and row["verified_at"] is None
    assert set(row["credentialed_checks"]) <= SHEETS_CREDENTIAL_CHECKS
    assert set(row["deterministic_fault_checks"]) <= SHEETS_FAULT_CHECKS
    assert set(row["evidence_scopes_completed"]) <= SHEETS_VERIFICATION_SCOPES
    if expected in ("AUTHENTICATION", "PERMISSION", "MAPPING"):
        assert row["evidence_scopes_completed"] == ["deterministic_fault_evidence"]
    final = service.get(workspace).body["verification"]
    assert (final["state"], final["failure_category"]) == ("failed", expected)
    assert final["verification_id"] == verification_id
    with engine.connect() as connection:
        terminal_audit = connection.execute(sa.select(audit_event.c.safe_detail).where(
            audit_event.c.workspace_id == workspace, audit_event.c.result == "failed",
        )).scalar_one()
    assert _PRIVATE not in repr(terminal_audit)
    if expected == "PERMISSION":
        next_id = _request(service, actor)["verification_id"]
        assert next_id != verification_id
        assert process_sheets_verification(
            engine, next_id, verifier=lambda _grant: _FULL_RESULT,
            deterministic_fault_checks=SHEETS_FAULT_CHECKS,
        ) == "verified"
