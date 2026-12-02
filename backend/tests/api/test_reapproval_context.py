"""Same-revision approval after an explicit reject and reopen."""

from datetime import date
from decimal import Decimal
import os
import subprocess
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
import sqlalchemy as sa

from api.review_fixtures import BACKEND_ROOT, seed_review_invoice
from api.test_review_commands import _enable_mock_sheets, _headers, engine, review_http
from app.application.lifecycle_commands import LifecycleCommandService
from app.application.queries import ReadProjectionService
from app.application.review_commands import ReviewCommandService
from app.domain.csv_contract import CsvRow, eligible_rows
from app.domain.states import InvoiceLifecycle
from app.persistence.models.core import command_receipt, invoice
from app.persistence.models.effects import (
    external_effect, external_effect_attempt, integration_configuration,
    integration_configuration_version,
)
from app.persistence.models.review import review_decision
from isolated_postgres import require_test_database_url, sqlalchemy_url


def _eligible_csv_count(engine, projector, invoice_id, revision_id):
    with engine.connect() as connection:
        row = connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).mappings().one()
        accepted_at = connection.scalar(sa.select(sa.func.max(review_decision.c.created_at)).where(
            review_decision.c.invoice_id == invoice_id,
            review_decision.c.revision_id == revision_id,
            review_decision.c.accepted.is_(True),
        ))
        candidate = CsvRow(
            str(invoice_id), str(revision_id), InvoiceLifecycle(row["lifecycle"]),
            projector._approved_context(connection, row), False,
            "Acme", "A-1", date(2026, 8, 30), None, "USD", None, None, Decimal("12.00"), accepted_at,
        )
    pointer = row["approved_revision_id"]
    return len(eligible_rows([candidate], {str(invoice_id): str(pointer) if pointer else None}))


def _set_new_sheet_version(engine, workspace_id, *, enabled, new_destination):
    configuration = integration_configuration.c
    version = integration_configuration_version.c
    with engine.begin() as connection:
        old = connection.execute(sa.select(integration_configuration_version).where(
            version.workspace_id == workspace_id, version.version == 1,
        )).mappings().one()
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=old["configuration_id"], workspace_id=workspace_id, version=2,
            mode="mock" if enabled else "disabled", enabled=enabled,
            spreadsheet_id=old["spreadsheet_id"],
            worksheet_id="synthetic-other-tab" if new_destination else old["worksheet_id"],
            mapping_version=old["mapping_version"], column_mapping=old["column_mapping"],
        ))
        connection.execute(sa.update(integration_configuration).where(
            configuration.id == old["configuration_id"],
        ).values(current_version=2))


@pytest.mark.parametrize("configuration_after_reopen", ["unchanged", "version_only", "new_destination", "disabled"])
def test_same_revision_reapproval_preserves_history_and_effect_fencing(
    review_http, engine, configuration_after_reopen,
):
    client, invoice_id, revision_id, workspace_id, etag, csrf = review_http
    projector = client.app.state.read_projection_service
    _enable_mock_sheets(engine, workspace_id)
    path = f"/api/v1/invoices/{invoice_id}"
    body = {"revision_id": str(revision_id), "decision_note": "Reviewed"}
    first_headers = _headers(etag, csrf)
    first = client.post(f"{path}/approve", headers=first_headers, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["approved_revision_id"] == str(revision_id)
    assert _eligible_csv_count(engine, projector, invoice_id, revision_id) == 1
    with engine.connect() as connection:
        decision = review_decision.c
        initial_decision_id = connection.scalar(sa.select(decision.id).where(decision.invoice_id == invoice_id))
        effect = external_effect.c
        initial_effect_id = connection.scalar(sa.select(effect.effect_id).where(effect.invoice_id == invoice_id))
    assert initial_decision_id is not None
    assert initial_effect_id is not None

    rejected = client.post(f"{path}/reject", headers=_headers(first.headers["ETag"], csrf), json={"reason": "Reject"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["approved_revision_id"] is None
    assert _eligible_csv_count(engine, projector, invoice_id, revision_id) == 0
    reopened = client.post(f"{path}/reopen", headers=_headers(rejected.headers["ETag"], csrf), json={"reason": "Review again"})
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["approved_revision_id"] is None
    assert reopened.json()["current_revision_id"] == str(revision_id)
    assert reopened.json()["action_eligibility"]["approve"]["allowed"] is True
    assert _eligible_csv_count(engine, projector, invoice_id, revision_id) == 0

    first_replay = client.post(f"{path}/approve", headers=first_headers, json=body)
    assert first_replay.status_code == 200, first_replay.text
    assert first_replay.json() == reopened.json()
    assert first_replay.headers["ETag"] == reopened.headers["ETag"]
    if configuration_after_reopen != "unchanged":
        _set_new_sheet_version(
            engine, workspace_id, enabled=configuration_after_reopen != "disabled",
            new_destination=configuration_after_reopen == "new_destination",
        )

    latest = client.get(path)
    second_headers = _headers(latest.headers["ETag"], csrf)
    second = client.post(f"{path}/approve", headers=second_headers, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["approved_revision_id"] == str(revision_id)
    assert second.json()["action_eligibility"]["approve"]["allowed"] is False
    assert _eligible_csv_count(engine, projector, invoice_id, revision_id) == 1
    second_replay = client.post(f"{path}/approve", headers=second_headers, json=body)
    assert second_replay.status_code == 200, second_replay.text
    assert second_replay.json() == second.json()
    assert second_replay.headers["ETag"] == second.headers["ETag"]
    duplicate = client.post(f"{path}/approve", headers=_headers(second.headers["ETag"], csrf), json=body)
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "STATE_CONFLICT")

    with engine.connect() as connection:
        decisions = connection.execute(sa.select(review_decision).where(
            decision.invoice_id == invoice_id,
        ).order_by(decision.created_at)).mappings().all()
        receipts = connection.execute(sa.select(command_receipt).where(
            command_receipt.c.workspace_id == workspace_id,
            command_receipt.c.operation == "approveInvoice",
        )).mappings().all()
        effects = connection.execute(sa.select(external_effect).where(
            effect.invoice_id == invoice_id,
        ).order_by(effect.configuration_version)).mappings().all()
        attempts = connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id.in_([item["effect_id"] for item in effects]),
        ))
    assert len(decisions) == 2
    assert decisions[0]["id"] == initial_decision_id
    assert all(item["accepted"] and item["revision_id"] == revision_id for item in decisions)
    assert [item["approval_context_version"] for item in decisions] == [
        first.json()["state_version"] - 1, latest.json()["state_version"],
    ]
    assert len(receipts) == 3
    by_key = {item["idempotency_key"]: item for item in receipts}
    for headers, stored in zip((first_headers, second_headers), decisions, strict=True):
        receipt = by_key[headers["X-Idempotency-Key"]]
        assert receipt["response_identity"] == f"invoice:{invoice_id}:revision:{revision_id}:decision:{stored['id']}"
        assert receipt["response_status"] == 200
    assert effects[0]["effect_id"] == initial_effect_id
    assert effects[0]["state"] == "cancelled"
    expected = [(1, "cancelled")]
    if configuration_after_reopen == "new_destination":
        expected.append((2, "intended"))
    assert [(item["configuration_version"], item["state"]) for item in effects] == expected
    if configuration_after_reopen == "new_destination":
        assert effects[1]["effect_id"] != initial_effect_id
        assert effects[1]["worksheet_id"] == "synthetic-other-tab"
    assert attempts == 0


def test_migration_preserves_legacy_decision_and_blocks_lossy_downgrade(monkeypatch):
    database_url = require_test_database_url()
    schema = f"t20_approval_{uuid4().hex}"
    monkeypatch.setenv("PGOPTIONS", f"-csearch_path={schema}")
    engine = sa.create_engine(sqlalchemy_url(database_url))
    historical = "0004_lifecycle_decisions"
    approval_head = "0005_review_approval_context"

    def migrate(direction, target, *, error=None):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "alembic", direction, target],
            cwd=BACKEND_ROOT, env=os.environ | {"DATABASE_URL": database_url},
            check=False, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if error is None:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode != 0 and error in result.stderr, result.stderr

    with psycopg.connect(database_url, autocommit=True) as administrator:
        administrator.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            migrate("upgrade", "0001_core_authority")
            with engine.connect() as connection:
                columns = {column["name"] for column in sa.inspect(connection).get_columns("review_decision")}
                assert "approval_context_version" not in columns
            migrate("upgrade", historical)
            actor_id, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
            legacy_id = uuid4()
            with engine.begin() as connection:
                legacy = connection.execute(sa.text("""
                    INSERT INTO review_decision
                        (id, invoice_id, revision_id, decision, accepted, actor_origin, actor_id, reason)
                    VALUES (:id, :invoice, :revision, 'approved_manual', true, 'operator', :actor, 'legacy')
                    RETURNING id, reason, created_at
                """), {"id": legacy_id, "invoice": invoice_id, "revision": revision_id, "actor": actor_id}).one()
                connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
                    approved_revision_id=revision_id, review_state="approved_manual", state_version=2,
                ))
            migrate("upgrade", approval_head)
            decision = review_decision.c
            with engine.connect() as connection:
                assert connection.execute(sa.select(
                    decision.id, decision.reason, decision.created_at, decision.approval_context_version,
                ).where(decision.id == legacy_id)).one() == (*legacy, 0)
            migrate("downgrade", historical)
            with engine.connect() as connection:
                assert connection.execute(sa.select(decision.id, decision.reason, decision.created_at).where(
                    decision.id == legacy_id,
                )).one() == legacy
            migrate("upgrade", approval_head)
            projector = ReadProjectionService(engine, cursor_key=b"t20-approval-test-cursor-signing-key")
            detail, etag = projector.get_invoice(workspace_id, invoice_id)
            assert detail["approved_revision_id"] == str(revision_id)
            lifecycle = LifecycleCommandService(engine, projector=projector)
            rejected = lifecycle.reject(
                actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, reason="Reject",
            )
            reopened = lifecycle.reopen(
                actor_id=actor_id, invoice_id=invoice_id, idempotency_key=str(uuid4()),
                if_match=rejected.etag, reason="Review again",
            )
            result = ReviewCommandService(engine, projector=projector).approve(
                actor_id=actor_id, invoice_id=invoice_id, revision_id=revision_id,
                idempotency_key=str(uuid4()), if_match=reopened.etag, decision_note="new",
            )
            assert result.approved_revision_id == revision_id
            migrate("downgrade", historical, error="cannot discard recorded approval contexts")
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == approval_head
                assert connection.execute(sa.select(
                    decision.id, decision.reason, decision.created_at, decision.approval_context_version,
                ).where(decision.id == legacy_id)).one() == (*legacy, 0)
                assert connection.scalar(sa.select(decision.approval_context_version).where(
                    decision.invoice_id == invoice_id, decision.id != legacy_id,
                )) == reopened.detail["state_version"]
        finally:
            engine.dispose()
            administrator.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
