from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application.effects import EffectCommandService
from app.application.queries import ReadProjectionService
from app.application.read_contracts import QueryError
from app.application.review_commands import ReviewCommandService
from app.persistence.models.core import invoice
from app.persistence.models.effects import integration_configuration, integration_configuration_version
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.repositories.audit import append_audit_event


def test_dashboard_and_invoice_history_project_recorded_operation_ids():
    with migrated_engine() as engine:
        actor, invoice_id, revision_id, workspace_id, etag = seed_review_invoice(engine)
        _, other_invoice, _, other_workspace, _ = seed_review_invoice(engine)
        service = ReadProjectionService(engine, cursor_key=b"x" * 32)
        ReviewCommandService(engine).approve(
            actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()), if_match=etag,
            revision_id=revision_id, decision_note=None,
        )
        config_id, intent_id, run_id = uuid4(), uuid4(), uuid4()
        with engine.begin() as connection:
            connection.execute(sa.insert(processing_intent).values(
                id=intent_id, invoice_id=invoice_id, intent_kind="initial",
            ))
            connection.execute(sa.insert(processing_run).values(
                id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
                state="failed_permanent", finished_at=sa.func.now(),
            ))
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
                run_id=run_id, actor_origin="system", action="processing.failed", result="failed_permanent",
                safe_detail={"reason": "private diagnostics", "effect_id": "f" * 64},
            )
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=other_workspace, invoice_id=other_invoice,
                actor_origin="system", action="foreign_event", result="accepted",
            )
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=workspace_id,
                actor_origin="system", action="no_entity", result="accepted",
                safe_detail={"invoice_id": str(invoice_id), "run_id": str(run_id)},
            )
            connection.execute(sa.insert(integration_configuration).values(
                id=config_id, workspace_id=workspace_id, current_version=1,
            ))
            fields = ("invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
                      "currency", "subtotal", "tax", "total", "approved_at")
            connection.execute(sa.insert(integration_configuration_version).values(
                configuration_id=config_id, version=1, workspace_id=workspace_id, mode="mock",
                enabled=True, created_by=actor, spreadsheet_id="synthetic", worksheet_id="tab",
                mapping_version=1, column_mapping={field: field for field in fields},
            ))
        _, etag = service.get_invoice(workspace_id, invoice_id)
        effect = EffectCommandService(engine).synchronize(
            actor_id=actor, invoice_id=invoice_id, idempotency_key=str(uuid4()),
            if_match=etag, approved_revision_id=revision_id,
        )

        dashboard = service.dashboard(
            workspace_id, extraction_evidence_state="deterministic_demo", sheets_evidence_state="mock_demo",
        )
        visible = {event["action"]: event for event in dashboard["recent_activity"]}
        assert "foreign_event" not in visible
        assert visible["processing.failed"]["run_id"] == str(run_id)
        assert visible["processing.failed"]["effect_id"] is None
        assert visible["processing.failed"]["reason"] is None
        assert "safe_detail" not in visible["processing.failed"]
        assert visible["no_entity"]["invoice_id"] is None
        assert visible["no_entity"]["run_id"] is None
        assert visible["invoice.approved"]["effect_id"] is None
        effect_events = [event for event in visible.values() if event["effect_id"] == effect.effect_id]
        assert effect_events
        assert all(event["invoice_id"] == str(invoice_id) for event in effect_events)

        history = []
        cursor = None
        while True:
            page = service.list_history(workspace_id, invoice_id, cursor=cursor, page_size=1)
            history.extend(page["items"])
            cursor = page["page"]["next_cursor"]
            if not cursor:
                break
        assert history == [event for event in dashboard["recent_activity"] if event["invoice_id"] == str(invoice_id)]
        assert len({event["event_id"] for event in history}) == len(history)
        assert service.get_run(workspace_id, run_id)["state"] == "failed_permanent"
        assert service.get_effect(workspace_id, invoice_id, effect.effect_id)["effect_id"] == effect.effect_id


def test_invoice_history_only_exposes_the_recorded_safe_auto_policy_summary():
    summary = "complete deterministic fake evidence with no blocking finding"
    hostile_text = "<strong>Private diagnostic</strong>"
    policy = {"policy_version": "safe-fake-v1", "policy_summary": summary}

    with migrated_engine() as engine:
        actor, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
        _, _, _, foreign_workspace, _ = seed_review_invoice(engine)
        service = ReadProjectionService(engine, cursor_key=b"x" * 32)
        assert service.list_history(workspace_id, invoice_id, cursor=None, page_size=10)["items"] == []
        with engine.begin() as connection:
            event_args = {
                "workspace_id": workspace_id, "invoice_id": invoice_id,
                "actor_origin": "system", "action": "invoice.auto_approved",
                "result": "accepted", "safe_detail": policy,
            }
            accepted = str(append_audit_event(connection, event_id=uuid4(), **event_args)["id"])
            for overrides in (
                {"safe_detail": {"policy_version": "safe-fake-v1", "policy_summary": hostile_text}},
                {"safe_detail": {"policy_version": hostile_text, "policy_summary": summary}},
                {"safe_detail": {"policy_version": "safe-fake-v1"}},
                {"action": "processing.failed", "safe_detail": {**policy, "reason": hostile_text}},
                {"actor_origin": "operator", "actor_id": actor},
                {"actor_id": actor},
                {"result": "failed"},
                {"workspace_id": foreign_workspace},
            ):
                append_audit_event(connection, event_id=uuid4(), **(event_args | overrides))

        history = service.list_history(workspace_id, invoice_id, cursor=None, page_size=10)["items"]
        by_id = {item["event_id"]: item for item in history}
        assert len(by_id) == 8
        assert by_id[accepted]["reason"] == summary
        assert all(item["reason"] is None for event_id, item in by_id.items() if event_id != accepted)
        assert all("safe_detail" not in item for item in history)

        dashboard = service.dashboard(
            workspace_id, extraction_evidence_state="deterministic_demo", sheets_evidence_state="mock_demo",
        )
        assert accepted in {item["event_id"] for item in dashboard["recent_activity"]}
        assert all(item["reason"] is None for item in dashboard["recent_activity"])

        def assert_hidden(request_workspace):
            with pytest.raises(QueryError) as error:
                service.list_history(request_workspace, invoice_id, cursor=None, page_size=10)
            assert (error.value.status_code, error.value.code) == (404, "INVOICE_NOT_FOUND")

        assert_hidden(foreign_workspace)
        with engine.begin() as connection:
            connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle="rejected"))
        assert service.list_history(workspace_id, invoice_id, cursor=None, page_size=10)["items"] == history
        for lifecycle in ("deletion_pending", "deleted"):
            with engine.begin() as connection:
                connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(lifecycle=lifecycle))
            assert_hidden(workspace_id)
