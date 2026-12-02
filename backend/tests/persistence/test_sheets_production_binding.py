"""Check additive Sheets proof storage and authoritative verification finalization."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine, RowMapping

from app.core.config import SheetsProductionBinding
from app.domain.effects import SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES
from app.persistence.clock import database_now
from app.persistence.models.core import workspace
from app.persistence.models.effects import (
    integration_configuration,
    integration_configuration_version,
    sheets_verification,
    sheets_verification_production_binding,
)
from app.persistence.repositories.sheets_verification import (
    CredentialedVerificationResult,
    VerificationGrant,
    claim_verification,
    finalize_verification,
)
from isolated_postgres import require_test_database_url, sqlalchemy_url

_BACKEND = Path(__file__).resolve().parents[2]
_PREDECESSOR = "0007_audit_history_refs"
_REVISION = "0008_sheets_production_binding"
_TARGET = ("Prod-Book", "0")
_MAPPING = {name: name for name in (
    "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
    "currency", "subtotal", "tax", "total", "approved_at",
)}
_EVIDENCE = {
    "credentialed_checks": sorted(SHEETS_CREDENTIAL_CHECKS),
    "deterministic_fault_checks": sorted(SHEETS_FAULT_CHECKS),
    "evidence_scopes_completed": sorted(SHEETS_VERIFICATION_SCOPES),
}


@contextmanager
def _disposable_schema() -> Iterator[tuple[Engine, str]]:
    test_url = require_test_database_url()
    schema = f"t23_binding_{uuid4().hex}"
    admin = sa.create_engine(sqlalchemy_url(test_url))
    try:
        with admin.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
        engine = sa.create_engine(sqlalchemy_url(test_url), connect_args={"options": f"-csearch_path={schema}"})
        try:
            yield engine, schema
        finally:
            engine.dispose()
            with admin.begin() as connection:
                connection.execute(sa.schema.DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


def _migrate(schema: str, action: str, target: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", action, target],
        cwd=_BACKEND, capture_output=True, text=True, check=check, timeout=60,
        env={
            **os.environ, "DATABASE_URL": require_test_database_url(),
            "PGOPTIONS": f"-csearch_path={schema}",
        },
    )


@pytest.fixture(scope="module")
def binding() -> SheetsProductionBinding:
    return SheetsProductionBinding.model_validate({
        "production": {
            "spreadsheet_id": _TARGET[0], "sheet_id": _TARGET[1],
            "principal": "writer@fixture.iam.gserviceaccount.com",
        },
        "sandbox": {
            "spreadsheet_id": "sandbox-book", "sheet_id": "1",
            "principal": "sandbox@fixture.iam.gserviceaccount.com",
        },
        "deployment_epoch": "release.1",
        "fault_evidence_sha256": "a" * 64,
        "fault_source_sha256": "b" * 64,
    })


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    with _disposable_schema() as (value, schema):
        _migrate(schema, "upgrade", "head")
        yield value


def _version_values(
    workspace_id: UUID, configuration_id: UUID, version: int, target: tuple[str, str],
) -> dict[str, object]:
    return {
        "workspace_id": workspace_id, "configuration_id": configuration_id, "version": version,
        "mode": "live", "enabled": True, "spreadsheet_id": target[0], "worksheet_id": target[1],
        "mapping_version": 1, "column_mapping": _MAPPING,
    }


def _seed_verification(
    engine: Engine, *, target: tuple[str, str] = _TARGET, predecessor_verified: bool = False,
) -> UUID:
    workspace_id, configuration_id, verification_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(sa.insert(integration_configuration).values(
            id=configuration_id, workspace_id=workspace_id, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            **_version_values(workspace_id, configuration_id, 1, target),
        ))
        fields = (
            {"state": "verified", "verified_at": database_now(connection), **_EVIDENCE}
            if predecessor_verified else {"state": "live_verification_pending"}
        )
        connection.execute(sa.insert(sheets_verification).values(
            id=verification_id, configuration_id=configuration_id, configuration_version=1,
            workspace_id=workspace_id, request_id=uuid4(), **fields,
        ))
    return verification_id


def _claim(engine: Engine, verification_id: UUID) -> VerificationGrant:
    with engine.begin() as connection:
        grant = claim_verification(connection, verification_id, lease_duration=timedelta(minutes=1))
    assert isinstance(grant, VerificationGrant)
    return grant


def _row(engine: Engine, verification_id: UUID, *, include_binding: bool = True) -> RowMapping:
    statement = sa.select(sheets_verification)
    if include_binding:
        proof = sheets_verification_production_binding
        statement = statement.add_columns(proof.c.binding_digest).outerjoin(
            proof, proof.c.verification_id == sheets_verification.c.id,
        )
    with engine.connect() as connection:
        return connection.execute(statement.where(sheets_verification.c.id == verification_id)).mappings().one()


def test_additive_migration_preserves_predecessor_verification_without_a_proof():
    with _disposable_schema() as (engine, schema):
        proof_name = "sheets_verification_production_binding"
        _migrate(schema, "upgrade", _PREDECESSOR)
        assert not sa.inspect(engine).has_table(proof_name)
        verification_id = _seed_verification(engine, predecessor_verified=True)
        predecessor = dict(_row(engine, verification_id, include_binding=False))

        _migrate(schema, "upgrade", _REVISION)
        inspector = sa.inspect(engine)
        assert {column["name"] for column in inspector.get_columns(proof_name)} == {
            "verification_id", "binding_digest",
        }
        assert inspector.get_pk_constraint(proof_name)["constrained_columns"] == ["verification_id"]
        owner, = inspector.get_foreign_keys(proof_name)
        assert (owner["constrained_columns"], owner["referred_table"], owner["referred_columns"]) == (
            ["verification_id"], "sheets_verification", ["id"],
        )
        assert dict(_row(engine, verification_id)) == {**predecessor, "binding_digest": None}

        _migrate(schema, "downgrade", _PREDECESSOR)
        assert not sa.inspect(engine).has_table(proof_name)
        assert dict(_row(engine, verification_id, include_binding=False)) == predecessor


def test_success_persists_digest_once_and_refuses_destructive_downgrade(binding):
    with _disposable_schema() as (engine, schema):
        _migrate(schema, "upgrade", "head")
        verification_id = _seed_verification(engine)
        grant = _claim(engine, verification_id)
        observed = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)

        with engine.begin() as connection:
            assert finalize_verification(
                connection, grant, observed, SHEETS_FAULT_CHECKS, expected_binding=binding,
            ) == "verified"
            assert finalize_verification(
                connection, grant, observed, SHEETS_FAULT_CHECKS, expected_binding=binding,
            ) == "stale"
        row = _row(engine, verification_id)
        assert (row["state"], row["binding_digest"]) == ("verified", binding.digest)
        assert all(row[name] == expected for name, expected in _EVIDENCE.items())
        assert row["claim_token"] is row["lease_expires_at"] is row["failure_category"] is None

        result = _migrate(schema, "downgrade", _PREDECESSOR, check=False)
        assert result.returncode != 0 and "production Sheets binding evidence exists" in result.stderr
        assert dict(_row(engine, verification_id)) == dict(row)


def test_uncommitted_proof_and_result_roll_back_together(engine, binding):
    verification_id = _seed_verification(engine)
    grant = _claim(engine, verification_id)
    observed = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)
    with engine.connect() as connection:
        transaction = connection.begin()
        assert finalize_verification(
            connection, grant, observed, SHEETS_FAULT_CHECKS, expected_binding=binding,
        ) == "verified"
        transaction.rollback()
    row = _row(engine, verification_id)
    assert (row["state"], row["binding_digest"], row["claim_token"]) == ("claimed", None, grant.claim_token)


def _install_proof_insert_probe(connection, body: str) -> None:
    connection.exec_driver_sql(f"""
        CREATE FUNCTION t23_proof_insert_probe() RETURNS trigger LANGUAGE plpgsql AS $probe$
        BEGIN
            {body}
            RETURN NEW;
        END
        $probe$
    """)
    connection.exec_driver_sql("""
        CREATE TRIGGER t23_proof_insert_probe
        BEFORE INSERT ON sheets_verification_production_binding
        FOR EACH ROW EXECUTE FUNCTION t23_proof_insert_probe()
    """)


def test_proof_insert_failure_keeps_claim_and_does_not_publish_result(engine, binding):
    verification_id = _seed_verification(engine)
    grant = _claim(engine, verification_id)
    observed = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)
    with pytest.raises(sa.exc.IntegrityError, match="synthetic proof insert failure"), engine.begin() as connection:
        _install_proof_insert_probe(
            connection, "RAISE EXCEPTION 'synthetic proof insert failure' USING ERRCODE = '23514';",
        )
        finalize_verification(connection, grant, observed, SHEETS_FAULT_CHECKS, expected_binding=binding)
    row = _row(engine, verification_id)
    assert (row["state"], row["binding_digest"], row["claim_token"]) == ("claimed", None, grant.claim_token)


def test_proof_write_crossing_database_deadline_rolls_back_and_expires_grant(engine, binding):
    verification_id = _seed_verification(engine)
    grant = _claim(engine, verification_id)
    observed = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SEQUENCE t23_proof_insert_attempts")
        _install_proof_insert_probe(
            connection, "PERFORM nextval('t23_proof_insert_attempts'); PERFORM pg_sleep(1.3);",
        )
        # The clock here is the same database authority as the repository's fence.
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.id == verification_id,
        ).values(lease_expires_at=database_now(connection) + timedelta(seconds=1)))
        assert finalize_verification(
            connection, grant, observed, SHEETS_FAULT_CHECKS, expected_binding=binding,
        ) == "failed"
        assert connection.exec_driver_sql("SELECT is_called FROM t23_proof_insert_attempts").scalar_one()
        connection.exec_driver_sql("DROP TRIGGER t23_proof_insert_probe ON sheets_verification_production_binding")
        connection.exec_driver_sql("DROP FUNCTION t23_proof_insert_probe()")
        connection.exec_driver_sql("DROP SEQUENCE t23_proof_insert_attempts")
    row = _row(engine, verification_id)
    assert (row["state"], row["binding_digest"], row["failure_category"]) == ("failed", None, "AMBIGUOUS")
    assert row["verified_at"] is None


def test_proof_table_rejects_noncanonical_digest(engine):
    verification_id = _seed_verification(engine, predecessor_verified=True)
    proof = sheets_verification_production_binding
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(sa.insert(proof).values(verification_id=verification_id, binding_digest="A" * 64))
    assert _row(engine, verification_id)["binding_digest"] is None


@pytest.mark.parametrize(("change", "expected_status", "category"), [
    ("legacy", "verified", None),
    ("missing_observed_digest", "failed", "AMBIGUOUS"),
    ("bad_observed_digest", "failed", "AMBIGUOUS"),
    ("changed_epoch", "failed", "AMBIGUOUS"),
    ("no_expected_binding", "failed", "AMBIGUOUS"),
    ("missing_faults", "failed", "AMBIGUOUS"),
    ("incomplete_credentials", "failed", "AMBIGUOUS"),
    ("permission_denial", "failed", "PERMISSION"),
    ("wrong_workbook", "failed", "MAPPING"),
    ("wrong_tab", "failed", "MAPPING"),
    ("changed_claim_mapping", "failed", "MAPPING"),
    ("wrong_token", "stale", None),
    ("new_version", "stale", None),
    ("expired", "failed", "AMBIGUOUS"),
])
def test_only_current_timely_matching_two_evidence_success_stamps_database(
    engine, binding, change, expected_status, category,
):
    target = {
        "wrong_workbook": ("prod-book", "0"),
        "wrong_tab": ("Prod-Book", "1"),
    }.get(change, _TARGET)
    verification_id = _seed_verification(engine, target=target)
    grant = _claim(engine, verification_id)
    expected_binding = None if change in {"legacy", "no_expected_binding"} else binding
    observed = CredentialedVerificationResult(SHEETS_CREDENTIAL_CHECKS, binding_digest=binding.digest)
    faults = SHEETS_FAULT_CHECKS
    if change in {"legacy", "missing_observed_digest"}:
        observed = replace(observed, binding_digest=None)
    elif change == "bad_observed_digest":
        observed = replace(observed, binding_digest=binding.digest.upper())
    elif change == "changed_epoch":
        expected_binding = binding.model_copy(update={"deployment_epoch": "release.2"})
    elif change == "missing_faults":
        faults = None
    elif change == "incomplete_credentials":
        observed = replace(observed, checks=())
    elif change == "permission_denial":
        observed = replace(observed, failure_category="PERMISSION")
    elif change == "changed_claim_mapping":
        grant = replace(grant, column_mapping={**grant.column_mapping, "total": "other_total"})
    elif change == "wrong_token":
        grant = replace(grant, claim_token=uuid4())
    elif change == "new_version":
        with engine.begin() as connection:
            connection.execute(sa.insert(integration_configuration_version).values(
                **_version_values(grant.workspace_id, grant.configuration_id, 2, _TARGET),
            ))
            connection.execute(sa.update(integration_configuration).where(
                integration_configuration.c.id == grant.configuration_id,
            ).values(current_version=2))
    elif change == "expired":
        with engine.begin() as connection:
            connection.execute(sa.update(sheets_verification).where(
                sheets_verification.c.id == verification_id,
            ).values(lease_expires_at=database_now(connection) - timedelta(seconds=1)))

    with engine.begin() as connection:
        assert finalize_verification(
            connection, grant, observed, faults, expected_binding=expected_binding,
        ) == expected_status
    row = _row(engine, verification_id)
    state = "claimed" if expected_status == "stale" else expected_status
    assert (row["state"], row["binding_digest"], row["failure_category"]) == (state, None, category)
    assert (row["verified_at"] is not None) == (change == "legacy")
