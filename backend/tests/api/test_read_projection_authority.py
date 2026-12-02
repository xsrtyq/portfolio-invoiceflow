from datetime import UTC, datetime, timedelta
import os
import subprocess
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import BACKEND_ROOT, migrated_engine, seed_review_invoice
from app.application.queries import QueryError, ReadProjectionService
from app.application.review_commands import ReviewCommandService
from app.persistence.models.core import document_asset, extraction_revision, invoice
from app.persistence.models.deletion import deletion_tombstone
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.models.effects import external_effect, integration_configuration, integration_configuration_version, sheets_destination
from app.persistence.models.review import review_decision, validation_finding
from app.persistence.repositories.audit import append_audit_event
from app.workers.claims import claim_processing_run, complete_processing_attempt
from app.workers.recovery import reap_expired_processing_attempts
from isolated_postgres import require_test_database_url, sqlalchemy_url


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


def test_partial_candidate_completed_and_shared_etag(engine):
    actor, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    revision_id, intent_id, run_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="pending"))
        connection.execute(sa.insert(extraction_revision).values(id=revision_id, invoice_id=invoice_id, revision_sequence=2, origin="machine", run_id=run_id, fields={"vendor_name": "Acme"}))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=revision_id))
        row = connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).mappings().one()
        command_etag = ReviewCommandService(engine)._etag(connection, row)
    detail, read_etag = ReadProjectionService(engine, cursor_key=b"x" * 32).get_invoice(workspace_id, invoice_id)
    assert detail["current_revision"]["fields"] == {"vendor_name": "Acme", "invoice_number": None, "invoice_date": None, "currency": None, "total": None}
    assert detail["completed"] is False
    assert detail["action_eligibility"]["approve"]["allowed"] is False
    assert read_etag == command_etag


def test_read_etag_allows_actual_approval_and_completed_requires_processing(engine):
    actor, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    detail, etag = service.get_invoice(workspace_id, invoice_id)
    assert detail["action_eligibility"]["approve"]["allowed"] is True
    result = ReviewCommandService(engine).approve(actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, revision_id=revision_id, decision_note=None)
    detail, current_etag = service.get_invoice(workspace_id, invoice_id)
    assert current_etag == result.etag
    assert detail["completed"] is False
    intent_id, run_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="succeeded", finished_at=sa.func.now()))
    detail, _ = service.get_invoice(workspace_id, invoice_id)
    assert detail["state_axes"]["external_effect_state"] == "not_required"
    assert detail["completed"] is True


def test_new_current_revision_can_be_approved_over_old_approved_pointer(engine):
    actor, invoice_id, old_revision, workspace_id, etag = seed_review_invoice(engine)
    command = ReviewCommandService(engine)
    command.approve(actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, revision_id=old_revision, decision_note=None)
    new_revision = uuid4()
    with engine.begin() as connection:
        fields = connection.execute(sa.select(extraction_revision.c.fields).where(extraction_revision.c.id == old_revision)).scalar_one()
        connection.execute(sa.insert(extraction_revision).values(id=new_revision, invoice_id=invoice_id, revision_sequence=2, origin="human", fields=fields))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=new_revision, state_version=invoice.c.state_version + 1))
    detail, etag = ReadProjectionService(engine, cursor_key=b"x" * 32).get_invoice(workspace_id, invoice_id)
    assert detail["action_eligibility"]["approve"]["allowed"] is True
    result = command.approve(actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, revision_id=new_revision, decision_note=None)
    assert result.approved_revision_id == new_revision


def test_completed_follows_intent_order_and_rejects_tied_mixed_outcomes(engine):
    actor, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
    ReviewCommandService(engine).approve(actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag, revision_id=revision_id, decision_note=None)
    base = datetime.now(UTC) - timedelta(minutes=5)
    with engine.begin() as connection:
        old_intent, new_intent = uuid4(), uuid4()
        connection.execute(sa.insert(processing_intent), [{"id": old_intent, "invoice_id": invoice_id, "intent_kind": "initial", "created_at": base}, {"id": new_intent, "invoice_id": invoice_id, "intent_kind": "reprocess", "created_at": base + timedelta(minutes=1)}])
        connection.execute(sa.insert(processing_run), [{"id": uuid4(), "invoice_id": invoice_id, "processing_intent_id": old_intent, "state": "succeeded", "created_at": base + timedelta(minutes=2), "updated_at": base + timedelta(minutes=2), "finished_at": base + timedelta(minutes=2)}, {"id": uuid4(), "invoice_id": invoice_id, "processing_intent_id": new_intent, "state": "pending", "created_at": base + timedelta(minutes=1), "updated_at": base + timedelta(minutes=1), "finished_at": None}])
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    assert service.get_invoice(workspace_id, invoice_id)[0]["completed"] is False
    with engine.begin() as connection:
        connection.execute(sa.update(processing_intent).where(processing_intent.c.id == old_intent).values(created_at=base + timedelta(minutes=1)))
    assert service.get_invoice(workspace_id, invoice_id)[0]["completed"] is False


def test_blocking_finding_denies_approval_and_preserves_command_etag(engine):
    actor, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(validation_finding).values(id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, finding_type="missing_field", severity="error", blocking=True, evidence_hash="a" * 64, message="Missing"))
        row = connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).mappings().one()
        command_etag = ReviewCommandService(engine)._etag(connection, row)
    detail, read_etag = ReadProjectionService(engine, cursor_key=b"x" * 32).get_invoice(workspace_id, invoice_id)
    assert detail["action_eligibility"]["approve"]["allowed"] is False
    assert read_etag == command_etag
    queue = ReadProjectionService(engine, cursor_key=b"x" * 32).list_review_queue(workspace_id, cursor=None, page_size=10, finding_type=None, severity=None)
    assert queue["items"][0]["duplicate_state"] == "none"


def test_permanent_processing_failure_is_not_retryable(engine):
    _, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
    intent_id, run_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="failed_permanent", finished_at=sa.func.now()))
    run = ReadProjectionService(engine, cursor_key=b"x" * 32).get_run(workspace_id, run_id)
    assert run["retry_eligible"]["allowed"] is False


def test_recovery_projection_requires_exact_run_and_attempt(engine):
    _, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
    intent_id, run_id = uuid4(), uuid4()
    now = datetime.now(UTC) - timedelta(minutes=20)
    with engine.begin() as connection:
        connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial", created_at=now))
        connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="pending", created_at=now, updated_at=now))
        claim = claim_processing_run(connection, run_id, now=now)
        assert claim is not None
        assert reap_expired_processing_attempts(connection, now=now + timedelta(minutes=10)) >= 1
        event_id = connection.execute(sa.text("SELECT id FROM audit_event WHERE run_id=:run_id AND action='processing.recovered'"), {"run_id": run_id}).scalar_one()
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, run_id=run_id, actor_origin="system", action="processing.recovered", result="failed_permanent", safe_detail={"attempt_id": str(uuid4()), "failure_category": "WRONG", "reason": "WRONG"})
        other_intent, other_run = uuid4(), uuid4()
        connection.execute(sa.insert(processing_intent).values(id=other_intent, invoice_id=invoice_id, intent_kind="reprocess", created_at=now))
        connection.execute(sa.insert(processing_run).values(id=other_run, invoice_id=invoice_id, processing_intent_id=other_intent, state="pending", created_at=now, updated_at=now))
        other_claim = claim_processing_run(connection, other_run, now=now)
        assert other_claim is not None
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, run_id=run_id, actor_origin="system", action="processing.recovered", result="failed_permanent", safe_detail={"attempt_id": str(other_claim.attempt_id), "failure_category": "WRONG", "reason": "WRONG"})
        assert complete_processing_attempt(connection, other_run, other_claim.attempt_token, now=now + timedelta(seconds=1)).accepted
    run = ReadProjectionService(engine, cursor_key=b"x" * 32).get_run(workspace_id, run_id)
    attempt = run["attempts"][0]
    assert attempt["attempt_id"] == str(claim.attempt_id)
    assert attempt["failure_category"] == "WORKER_INTERRUPTED"
    assert attempt["retry_disposition"] == "operator_action"
    assert attempt["recovery_event"] == "RETRY_BUDGET_EXHAUSTED"
    assert run["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_BUDGET_EXHAUSTED"}
    assert ReadProjectionService(engine, cursor_key=b"x" * 32).get_run(workspace_id, other_run)["attempts"][0]["recovery_event"] is None
    assert event_id is not None


def test_scheduled_processing_retry_is_visible_but_not_a_manual_retry(engine):
    # The historical scheduler recorded a due time without recording an
    # attempt-bound classification that could authorize a manual wake-up.
    url = require_test_database_url()
    schema = f"legacy_retry_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(sa.schema.CreateSchema(schema))
    options = f"-csearch_path={schema}"
    legacy = sa.create_engine(sqlalchemy_url(url), connect_args={"options": options})
    try:
        subprocess.run(
            [sys.executable, "-B", "-m", "alembic", "upgrade", "0003_dispatch_generation"],
            cwd=BACKEND_ROOT,
            env=os.environ | {"DATABASE_URL": url, "PGOPTIONS": options},
            check=True,
            timeout=60,
        )
        _, invoice_id, _, workspace_id, _ = seed_review_invoice(legacy)
        intent_id, run_id = uuid4(), uuid4()
        now = datetime.now(UTC) - timedelta(minutes=1)
        with legacy.begin() as connection:
            connection.execute(sa.insert(processing_intent).values(id=intent_id, invoice_id=invoice_id, intent_kind="initial", created_at=now))
            connection.execute(sa.insert(processing_run).values(id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id, state="pending", created_at=now, updated_at=now))
            claim = claim_processing_run(connection, run_id, now=now)
            assert claim is not None
            result = complete_processing_attempt(connection, run_id, claim.attempt_token, outcome="retry_wait", now=now + timedelta(seconds=1), retry_at=now + timedelta(seconds=3))
            assert result.accepted
        service = ReadProjectionService(legacy, cursor_key=b"x" * 32)
        run = service.get_run(workspace_id, run_id)
        assert run["attempts"][0]["retry_disposition"] == "retry_after"
        assert run["attempts"][0]["failure_category"] is None
        assert run["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}
        detail, _ = service.get_invoice(workspace_id, invoice_id)
        assert detail["runs"] == [run]
        assert detail["action_eligibility"]["retry_processing"] == run["retry_eligible"]
        listed, = service.list_runs(
            workspace_id, cursor=None, page_size=10, kind="processing", state="retry_wait", invoice_id=invoice_id,
        )["items"]
        assert (listed["failure_category"], listed["retry_disposition"]) == (None, "retry_after")
    finally:
        legacy.dispose()
        with engine.begin() as connection:
            connection.execute(sa.schema.DropSchema(schema, cascade=True))


def test_etag_distinguishes_missing_and_retained_asset(engine):
    _, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    _, missing_etag = service.get_invoice(workspace_id, invoice_id)
    with engine.begin() as connection:
        connection.execute(sa.insert(document_asset).values(id=uuid4(), invoice_id=invoice_id, media_type="application/pdf", byte_size=1, sha256="d" * 64, storage_key=uuid4(), retention_state="retained", validation_metadata={}))
    _, retained_etag = service.get_invoice(workspace_id, invoice_id)
    assert missing_etag != retained_etag


@pytest.mark.parametrize("lifecycle", ["active", "rejected", "deletion_pending", "deleted"])
def test_document_access_respects_deletion_lifecycle_and_workspace(engine, lifecycle):
    _, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
    asset_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(document_asset).values(id=asset_id, invoice_id=invoice_id, media_type="application/pdf", byte_size=1, sha256="d" * 64, storage_key=uuid4(), retention_state="retained", validation_metadata={}))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle=lifecycle))
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    if lifecycle in {"deletion_pending", "deleted"}:
        with pytest.raises(QueryError) as error:
            service.document_asset(workspace_id, invoice_id)
        assert error.value.code in {"INVOICE_NOT_FOUND", "DOCUMENT_NOT_RETAINED"}
    else:
        asset = service.document_asset(workspace_id, invoice_id)
        assert asset["id"] == asset_id
        assert "_invoice_lifecycle" not in asset
    with pytest.raises(QueryError) as error:
        service.document_asset(uuid4(), invoice_id)
    assert error.value.code == "INVOICE_NOT_FOUND"


def test_document_tombstone_and_pending_nonretained(engine):
    actor, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
    tombstone_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(document_asset).values(id=uuid4(), invoice_id=invoice_id, media_type="application/pdf", byte_size=1, sha256="d" * 64, storage_key=uuid4(), retention_state="deletion_pending", validation_metadata={}))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle="deletion_pending"))
        connection.execute(sa.insert(deletion_tombstone).values(invoice_id=tombstone_id, workspace_id=workspace_id, deleted_at=datetime.now(UTC), actor_id=actor, reason_code="test", deletion_request_id=uuid4(), remote_state_unknown=False))
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    with pytest.raises(QueryError) as pending:
        service.document_asset(workspace_id, invoice_id)
    assert pending.value.code == "DOCUMENT_NOT_RETAINED"
    with pytest.raises(QueryError) as deleted:
        service.document_asset(workspace_id, tombstone_id)
    assert deleted.value.code == "INVOICE_NOT_FOUND"
    for missing_workspace, missing_invoice in ((uuid4(), tombstone_id), (workspace_id, uuid4())):
        with pytest.raises(QueryError) as missing:
            service.document_asset(missing_workspace, missing_invoice)
        assert missing.value.code == "INVOICE_NOT_FOUND"


@pytest.mark.parametrize(("mode", "expected"), [(None, "not_configured"), ("disabled", "not_applicable"), ("mock", "mock_demo"), ("live", "live_verification_pending")])
def test_dashboard_uses_workspace_configuration_authority(engine, mode, expected):
    actor, _, _, workspace_id, _ = seed_review_invoice(engine)
    if mode is not None:
        config_id = uuid4()
        values = {"configuration_id": config_id, "version": 1, "workspace_id": workspace_id, "mode": mode, "enabled": mode != "disabled", "created_by": actor}
        if mode != "disabled":
            keys = ("invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "total", "approved_at")
            values.update(spreadsheet_id="test-sheet", worksheet_id="test-tab", mapping_version=1, column_mapping={key: key for key in keys})
        with engine.begin() as connection:
            connection.execute(sa.insert(integration_configuration).values(id=config_id, workspace_id=workspace_id, current_version=1))
            connection.execute(sa.insert(integration_configuration_version).values(**values))
    dashboard = ReadProjectionService(engine, cursor_key=b"x" * 32).dashboard(workspace_id, extraction_evidence_state="credentialed_pending", sheets_evidence_state="not_configured")
    assert dashboard["sheets_evidence_state"] == expected


def test_disabled_configuration_without_target_preserves_old_remote_risk(engine):
    actor, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    config_id, destination_id = uuid4(), uuid4()
    effect_id = uuid4().hex + uuid4().hex
    keys = ("invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "total", "approved_at")
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(id=config_id, workspace_id=workspace_id, current_version=2))
        connection.execute(sa.insert(integration_configuration_version).values(configuration_id=config_id, version=1, workspace_id=workspace_id, mode="mock", enabled=True, created_by=actor, spreadsheet_id="old", worksheet_id="tab", mapping_version=1, column_mapping={key: key for key in keys}))
        connection.execute(sa.insert(integration_configuration_version).values(configuration_id=config_id, version=2, workspace_id=workspace_id, mode="disabled", enabled=False, created_by=actor))
        connection.execute(sa.insert(sheets_destination).values(id=destination_id, configuration_id=config_id, workspace_id=workspace_id, spreadsheet_id="old", worksheet_id="tab", invoice_id=invoice_id))
        connection.execute(sa.insert(external_effect).values(effect_id=effect_id, workspace_id=workspace_id, invoice_id=invoice_id, revision_id=revision_id, configuration_id=config_id, configuration_version=1, destination_id=destination_id, mapping_version=1, spreadsheet_id="old", worksheet_id="tab", payload_hash="c" * 64, state="ambiguous"))
    detail, _ = ReadProjectionService(engine, cursor_key=b"x" * 32).get_invoice(workspace_id, invoice_id)
    assert detail["state_axes"]["external_effect_state"] == "ambiguous"
    with engine.begin() as connection:
        connection.execute(sa.update(external_effect).where(external_effect.c.effect_id == effect_id).values(state="failed_permanent"))
    effect = ReadProjectionService(engine, cursor_key=b"x" * 32).get_effect(workspace_id, invoice_id, effect_id)
    assert effect["retry_eligible"]["allowed"] is False
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle="deleted"))
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    with pytest.raises(QueryError) as history_error:
        service.list_history(workspace_id, invoice_id, cursor=None, page_size=10)
    assert history_error.value.code == "INVOICE_NOT_FOUND"
    with pytest.raises(QueryError) as effect_error:
        service.get_effect(workspace_id, invoice_id, effect_id)
    assert effect_error.value.code == "INVOICE_NOT_FOUND"


def test_history_and_effect_hide_owned_tombstone(engine):
    actor, _, _, workspace_id, _ = seed_review_invoice(engine)
    tombstone_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(deletion_tombstone).values(invoice_id=tombstone_id, workspace_id=workspace_id, deleted_at=datetime.now(UTC), actor_id=actor, reason_code="test", deletion_request_id=uuid4(), remote_state_unknown=False))
    service = ReadProjectionService(engine, cursor_key=b"x" * 32)
    with pytest.raises(QueryError) as history:
        service.list_history(workspace_id, tombstone_id, cursor=None, page_size=10)
    assert history.value.code == "INVOICE_NOT_FOUND"
    with pytest.raises(QueryError) as effect:
        service.get_effect(workspace_id, tombstone_id, "a" * 64)
    assert effect.value.code == "INVOICE_NOT_FOUND"
    for foreign_workspace in (workspace_id, uuid4()):
        with pytest.raises(QueryError) as history:
            service.list_history(foreign_workspace, uuid4(), cursor=None, page_size=10)
        assert history.value.code == "INVOICE_NOT_FOUND"
        with pytest.raises(QueryError) as effect:
            service.get_effect(foreign_workspace, tombstone_id, "a" * 64)
        assert effect.value.code == "INVOICE_NOT_FOUND"
