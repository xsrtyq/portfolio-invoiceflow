"""Authenticated, stored-state projections used by the T18 read APIs.

The module deliberately keeps read-model authority on PostgreSQL.  It does not
create placeholder effects or infer approval/workflow state in a client.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.application.read_contracts import CursorCodec, QueryError, automation_item_id, candidate_fields, run_order_key
from app.domain.states import CompletedContext, DownstreamEffectState, InvoiceLifecycle, ProcessingState, ReviewState, is_completed
from app.health.runtime import current_sheets_evidence_state
from app.persistence.models.core import document_asset, extraction_revision, invoice, operator_account, workspace
from app.persistence.models.deletion import deletion_tombstone
from app.persistence.models.effects import (
    effect_reconciliation,
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
)
from app.persistence.models.processing import processing_attempt, processing_intent, processing_run
from app.persistence.models.review import duplicate_disposition, field_evidence, validation_finding
from app.persistence.repositories.audit import audit_event_with_refs as audit_event
from app.persistence.repositories.deletion import has_active_deletion_work
from app.persistence.repositories.effects import (
    REMOTE_RISK_STATES, configuration_execution_ready, retry_block_reason,
)
from app.persistence.repositories.invoice_authority import (
    approval_block_reason, approved_context, current_duplicate, invoice_authority_etag,
)
from app.persistence.repositories.processing_retry import NOT_ALLOWED, processing_retry_block_reason, retained_retry_due_at


def _json_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _uuid(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _eligibility(allowed: bool, reason_code: str | None = None) -> dict[str, Any]:
    return {"allowed": allowed, "reason_code": None if allowed else reason_code}


_EFFECT_RETRY_DISPOSITIONS = {
    "retry": "retry_after", "reconcile": "reconcile_only",
    "operator_action": "operator_action", "stale": "reload_current",
}
_CONTENT_VISIBLE_LIFECYCLES = ("active", "rejected")
_DUPLICATE_FINDING_DISPOSITIONS = {
    "confirm_duplicate": "duplicate_confirmed",
    "mark_distinct": "marked_distinct",
}


def _effect_disposition(result_disposition: str | None, state: str) -> str:
    if result_disposition is not None:
        return _EFFECT_RETRY_DISPOSITIONS.get(result_disposition, "none")
    return "reconcile_only" if state == "ambiguous" else "none"


def _error_if_bad_page(page_size: int) -> None:
    if isinstance(page_size, bool) or not 1 <= page_size <= 100:
        raise QueryError("INVALID_FILTER", 400, "page_size must be between 1 and 100")


_AUDIT_PUBLIC_COLUMNS = (
    audit_event.c.id, audit_event.c.occurred_at, audit_event.c.actor_origin,
    audit_event.c.action, audit_event.c.result, audit_event.c.invoice_id,
    audit_event.c.run_id, audit_event.c.effect_id,
)
# Only this recorded, versioned system summary is displayable in invoice history.
_POLICY_SUMMARY = audit_event.c.safe_detail["policy_summary"].astext
_INVOICE_HISTORY_REASON = sa.case(
    (
        sa.and_(
            audit_event.c.action == "invoice.auto_approved",
            audit_event.c.result == "accepted",
            audit_event.c.actor_origin == "system",
            audit_event.c.actor_id.is_(None),
            audit_event.c.safe_detail["policy_version"].astext == "safe-fake-v1",
            _POLICY_SUMMARY == "complete deterministic fake evidence with no blocking finding",
        ),
        _POLICY_SUMMARY,
    ),
).label("reason")


def _history_item(row: sa.RowMapping, *, reason: str | None = None) -> dict[str, Any]:
    return {
        "event_id": str(row["id"]),
        "occurred_at": _json_time(row["occurred_at"]),
        "actor_origin": row["actor_origin"],
        "action": row["action"],
        "result": row["result"],
        "invoice_id": _uuid(row["invoice_id"]),
        "run_id": _uuid(row["run_id"]),
        "effect_id": row["effect_id"],
        "reason": reason,
    }


class ReadProjectionService:
    def __init__(self, engine: Engine, *, cursor_key: bytes) -> None:
        self._engine = engine
        self._cursor = CursorCodec(cursor_key)

    def workspace_for_operator(self, operator_id: UUID) -> UUID:
        with self._engine.connect() as connection:
            workspace_id = connection.execute(
                sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == operator_id,
                    operator_account.c.active.is_(True),
                )
            ).scalar_one_or_none()
        if workspace_id is None:
            raise QueryError("SESSION_EXPIRED", 401, "session has expired")
        return workspace_id

    def list_invoices(
        self,
        workspace_id: UUID,
        *,
        cursor: str | None,
        page_size: int,
        q: str | None,
        lifecycle: str | None,
        processing_state: str | None,
        review_state: str | None,
        external_effect_state: str | None,
    ) -> dict[str, Any]:
        _error_if_bad_page(page_size)
        filters = {
            "workspace_id": str(workspace_id),
            "q": q or None,
            "lifecycle": lifecycle or None,
            "processing_state": processing_state or None,
            "review_state": review_state or None,
            "external_effect_state": external_effect_state or None,
        }
        position = self._cursor.decode(cursor, kind="invoices", filters=filters)
        with self._engine.connect() as connection:
            rows = self._invoice_rows(connection, workspace_id, position=position)
            items: list[dict[str, Any]] = []
            for row in rows:
                item = self._invoice_summary(connection, row, workspace_id)
                if not self._matches_invoice_filters(item, filters):
                    continue
                items.append(item)
                if len(items) == page_size + 1:
                    break
        return self._page(items, page_size, kind="invoices", filters=filters)

    def get_invoice(self, workspace_id: UUID, invoice_id: UUID) -> tuple[dict[str, Any], str]:
        # Findings, eligibility, and the ETag describe the same committed invoice version.
        with self._engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection:
            row = self._invoice_row(connection, workspace_id, invoice_id)
            if row is None:
                self._raise_invoice_absent(connection, workspace_id, invoice_id)
            assert row is not None
            if row["lifecycle"] == "deleted":
                raise QueryError("INVOICE_DELETED", 404, "invoice has been deleted")
            summary = self._invoice_summary(connection, row, workspace_id)
            visible = row["lifecycle"] in _CONTENT_VISIBLE_LIFECYCLES
            runs = self._runs_for_invoice(connection, row["id"]) if visible else []
            retry = next(
                (run["retry_eligible"] for run in runs if run["retry_eligible"]["allowed"]),
                runs[0]["retry_eligible"] if runs else _eligibility(False, NOT_ALLOWED),
            )
            detail = {
                **summary,
                "state_version": int(row["state_version"]),
                "current_revision": self._revision(connection, row["current_revision_id"], row["id"]) if visible else None,
                "findings": self._findings(connection, row["id"], row["current_revision_id"]) if visible else [],
                "evidence": self._evidence(connection, row["id"], row["current_revision_id"]) if visible else [],
                "runs": runs,
                "external_effects": self._effects_for_invoice(connection, row) if visible else [],
                "action_eligibility": self._action_eligibility(connection, row, workspace_id, retry),
            }
            return detail, self._etag(connection, row)

    def list_history(self, workspace_id: UUID, invoice_id: UUID, *, cursor: str | None, page_size: int) -> dict[str, Any]:
        _error_if_bad_page(page_size)
        filters: dict[str, Any] = {"workspace_id": str(workspace_id), "invoice_id": str(invoice_id)}
        position = self._cursor.decode(cursor, kind="history", filters=filters)
        audit_page = sa.select(*_AUDIT_PUBLIC_COLUMNS, _INVOICE_HISTORY_REASON).where(
            audit_event.c.workspace_id == workspace_id,
            audit_event.c.invoice_id == invoice_id,
        )
        if position is not None:
            timestamp = datetime.fromisoformat(position["updated_at"])
            audit_page = audit_page.where(
                sa.or_(
                    audit_event.c.occurred_at < timestamp,
                    sa.and_(audit_event.c.occurred_at == timestamp, audit_event.c.id < UUID(position["id"])),
                ),
            )
        page = audit_page.order_by(audit_event.c.occurred_at.desc(), audit_event.c.id.desc()).limit(page_size + 1).subquery()
        # Check visibility in the page's snapshot. An available invoice with no
        # matching events still has an outer-joined row.
        statement = (
            sa.select(page)
            .select_from(invoice.outerjoin(page, invoice.c.id == page.c.invoice_id))
            .where(
                invoice.c.workspace_id == workspace_id,
                invoice.c.id == invoice_id,
                invoice.c.lifecycle.in_(_CONTENT_VISIBLE_LIFECYCLES),
            )
            .order_by(page.c.occurred_at.desc(), page.c.id.desc())
        )
        with self._engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        if not rows:
            raise QueryError("INVOICE_NOT_FOUND", 404, "invoice is not available")
        items = [
            {
                **_history_item(row, reason=row["reason"]),
                "_cursor_updated_at": _json_time(row["occurred_at"]),
                "_cursor_id": str(row["id"]),
            }
            for row in rows
            if row["id"] is not None
        ]
        return self._page(items, page_size, kind="history", filters=filters)

    def list_review_queue(
        self,
        workspace_id: UUID,
        *,
        cursor: str | None,
        page_size: int,
        finding_type: str | None,
        severity: str | None,
    ) -> dict[str, Any]:
        _error_if_bad_page(page_size)
        filters = {"workspace_id": str(workspace_id), "finding_type": finding_type or None, "severity": severity or None}
        position = self._cursor.decode(cursor, kind="review", filters=filters)
        # A disposition must not appear halfway through building a page.
        with self._engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection:
            rows = self._invoice_rows(connection, workspace_id, position=position)
            items: list[dict[str, Any]] = []
            for row in rows:
                if row["lifecycle"] != "active" or row["current_revision_id"] is None:
                    continue
                findings = self._findings(connection, row["id"], row["current_revision_id"], blocking_only=True)
                if finding_type is not None and not any(item["finding_type"] == finding_type for item in findings):
                    continue
                if severity is not None and not any(item["severity"] == severity for item in findings):
                    continue
                if row["review_state"] not in {"review_required", "duplicate_confirmed"} and not findings:
                    continue
                duplicate = current_duplicate(connection, row)
                duplicate_state = "confirmed" if row["review_state"] == "duplicate_confirmed" else "none"
                if duplicate is not None and duplicate_state != "confirmed":
                    resolution = self._duplicate_resolution(connection, duplicate)
                    duplicate_state = "marked_distinct" if resolution == "mark_distinct" else "confirmed" if resolution == "confirm_duplicate" else "unresolved"
                item = {
                    **self._invoice_summary(connection, row, workspace_id),
                    "blocking_findings": findings,
                    "duplicate_state": duplicate_state,
                    "review_age_seconds": max(0, int((datetime.now(UTC) - row["updated_at"].astimezone(UTC)).total_seconds())),
                }
                items.append(item)
                if len(items) == page_size + 1:
                    break
        return self._page(items, page_size, kind="review", filters=filters)

    def dashboard(self, workspace_id: UUID, *, extraction_evidence_state: str, sheets_evidence_state: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            rows = self._invoice_rows(connection, workspace_id, position=None)
            summaries = [self._invoice_summary(connection, row, workspace_id) for row in rows]
            sheets_evidence_state = current_sheets_evidence_state(connection, workspace.c.id == workspace_id)
            counts = {
                "review_required": sum(item["state_axes"]["review_state"] == "review_required" for item in summaries),
                "processing_or_recoverable": sum(item["state_axes"]["processing_state"] in {"pending", "claimed", "retry_wait", "failed_permanent"} for item in summaries),
                "approved": sum(item["state_axes"]["review_state"] in {"approved_auto", "approved_manual"} for item in summaries),
                "external_action_required": sum(item["state_axes"]["external_effect_state"] in {"required_not_created", "failed_permanent", "ambiguous", "conflict"} for item in summaries),
            }
            recent_rows = connection.execute(
                sa.select(*_AUDIT_PUBLIC_COLUMNS)
                .where(audit_event.c.workspace_id == workspace_id)
                .order_by(audit_event.c.occurred_at.desc(), audit_event.c.id.desc())
                .limit(10)
            ).mappings().all()
        return {
            "generated_at": _json_time(datetime.now(UTC)),
            "counts": counts,
            "unavailable_sections": [],
            "recent_activity": [_history_item(row) for row in recent_rows],
            "extraction_evidence_state": extraction_evidence_state,
            "sheets_evidence_state": sheets_evidence_state,
        }

    def list_runs(self, workspace_id: UUID, *, cursor: str | None, page_size: int, kind: str | None, state: str | None, invoice_id: UUID | None) -> dict[str, Any]:
        _error_if_bad_page(page_size)
        if kind not in {None, "processing", "external_effect"}:
            raise QueryError("INVALID_FILTER", 400, "kind is invalid")
        filters = {"workspace_id": str(workspace_id), "kind": kind, "state": state, "invoice_id": _uuid(invoice_id)}
        position = self._cursor.decode(cursor, kind="runs", filters=filters)
        with self._engine.connect() as connection:
            items = self._run_items(connection, workspace_id, kind=kind, state=state, invoice_id=invoice_id)
            items.sort(key=lambda item: run_order_key(item["_cursor_updated_at"], item["_cursor_id"], item["kind"]), reverse=True)
            if position is not None:
                boundary = run_order_key(position["updated_at"], position["id"], position["item_kind"])
                items = [item for item in items if run_order_key(item["_cursor_updated_at"], item["_cursor_id"], item["kind"]) < boundary]
            for item in items[:page_size]:
                row = item.pop("_processing_row", None)
                if row is None:
                    continue
                attempts = self._run_projection(connection, row)["attempts"]
                latest = next((attempt for attempt in reversed(attempts) if attempt["attempt_no"] == row["current_attempt_no"]), None)
                if latest is not None:
                    item["failure_category"] = latest["failure_category"]
                    item["retry_disposition"] = latest["retry_disposition"]
            return self._page(items[: page_size + 1], page_size, kind="runs", filters=filters)

    def get_run(self, workspace_id: UUID, run_id: UUID) -> dict[str, Any]:
        with self._engine.connect() as connection:
            row = connection.execute(
                sa.select(processing_run).join(invoice, invoice.c.id == processing_run.c.invoice_id).where(
                    processing_run.c.id == run_id, invoice.c.workspace_id == workspace_id,
                    invoice.c.lifecycle.in_(_CONTENT_VISIBLE_LIFECYCLES),
                )
            ).mappings().one_or_none()
            if row is None:
                raise QueryError("RUN_NOT_FOUND", 404, "run was not found")
            return self._run_projection(connection, row)

    def get_effect(self, workspace_id: UUID, invoice_id: UUID, effect_id: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            owner = self._invoice_row(connection, workspace_id, invoice_id)
            if owner is None or owner["lifecycle"] not in _CONTENT_VISIBLE_LIFECYCLES:
                raise QueryError("INVOICE_NOT_FOUND", 404, "invoice is not available")
            row = connection.execute(sa.select(external_effect).where(
                external_effect.c.effect_id == effect_id,
                external_effect.c.invoice_id == invoice_id,
                external_effect.c.workspace_id == workspace_id,
            )).mappings().one_or_none()
            if row is None:
                raise QueryError("EFFECT_NOT_FOUND", 404, "external effect was not found")
            return self._effect_projection(connection, owner, row)

    def document_asset(self, workspace_id: UUID, invoice_id: UUID) -> dict[str, Any]:
        with self._engine.connect() as connection:
            row = connection.execute(
                sa.select(document_asset, invoice.c.lifecycle.label("_invoice_lifecycle")).join(invoice, invoice.c.id == document_asset.c.invoice_id).where(
                    invoice.c.id == invoice_id, invoice.c.workspace_id == workspace_id
                )
            ).mappings().one_or_none()
            if row is None:
                raise QueryError("INVOICE_NOT_FOUND", 404, "invoice is not available")
            assert row is not None
            if row["_invoice_lifecycle"] not in _CONTENT_VISIBLE_LIFECYCLES or row["retention_state"] != "retained":
                raise QueryError("DOCUMENT_NOT_RETAINED", 404, "document is not retained")
            return {key: value for key, value in row.items() if key != "_invoice_lifecycle"}

    def _invoice_rows(self, connection: sa.Connection, workspace_id: UUID, *, position: dict[str, str] | None) -> list[sa.RowMapping]:
        statement = sa.select(invoice).where(invoice.c.workspace_id == workspace_id, invoice.c.lifecycle != "deleted")
        if position is not None:
            timestamp = datetime.fromisoformat(position["updated_at"])
            statement = statement.where(sa.or_(invoice.c.updated_at < timestamp, sa.and_(invoice.c.updated_at == timestamp, invoice.c.id < UUID(position["id"]))))
        return connection.execute(statement.order_by(invoice.c.updated_at.desc(), invoice.c.id.desc())).mappings().all()

    @staticmethod
    def _invoice_row(connection: sa.Connection, workspace_id: UUID, invoice_id: UUID) -> sa.RowMapping | None:
        return connection.execute(sa.select(invoice).where(invoice.c.workspace_id == workspace_id, invoice.c.id == invoice_id)).mappings().one_or_none()

    @staticmethod
    def _raise_invoice_absent(connection: sa.Connection, workspace_id: UUID, invoice_id: UUID) -> None:
        tombstone = connection.execute(sa.select(deletion_tombstone.c.invoice_id).where(
            deletion_tombstone.c.workspace_id == workspace_id, deletion_tombstone.c.invoice_id == invoice_id
        )).scalar_one_or_none()
        code = "INVOICE_DELETED" if tombstone is not None else "INVOICE_NOT_FOUND"
        raise QueryError(code, 404, "invoice is not available")

    def _invoice_summary(self, connection: sa.Connection, row: sa.RowMapping, workspace_id: UUID) -> dict[str, Any]:
        visible = row["lifecycle"] in _CONTENT_VISIBLE_LIFECYCLES
        revision = self._revision(connection, row["current_revision_id"], row["id"]) if visible else None
        fields = revision["fields"] if revision is not None else {}
        vendor = fields.get("vendor_name") if isinstance(fields, dict) else None
        number = fields.get("invoice_number") if isinstance(fields, dict) else None
        display_identity = " · ".join(part for part in (vendor, number) if part) or f"Invoice {row['id']}"
        approved = visible and self._approved_context(connection, row)
        axes = self._state_axes(connection, row, workspace_id, approved=approved)
        completed = is_completed(CompletedContext(
            lifecycle=InvoiceLifecycle(axes["lifecycle"]), review_state=ReviewState(axes["review_state"]),
            approved_revision_id=_uuid(row["approved_revision_id"]),
            approved_revision_has_matching_accepted_decision=approved,
            approved_revision_has_unresolved_blocking_finding=not approved,
            required_processing_state=ProcessingState.SUCCEEDED if self._required_processing_succeeded(connection, row["id"]) else ProcessingState.PENDING,
            downstream_effect_state=DownstreamEffectState(axes["external_effect_state"]),
            downstream_effect_matches_current_approved_context=approved and axes["external_effect_state"] == "succeeded",
        ))
        return {
            "invoice_id": str(row["id"]), "current_revision_id": _uuid(row["current_revision_id"]) if visible else None,
            "approved_revision_id": _uuid(row["approved_revision_id"]) if visible else None, "display_identity": display_identity,
            "vendor_name": vendor, "invoice_number": number, "state_axes": axes, "completed": completed,
            "created_at": _json_time(row["created_at"]), "updated_at": _json_time(row["updated_at"]),
            "_cursor_updated_at": _json_time(row["updated_at"]), "_cursor_id": str(row["id"]),
        }

    @staticmethod
    def _revision(connection: sa.Connection, revision_id: UUID | None, invoice_id: UUID) -> dict[str, Any] | None:
        if revision_id is None:
            return None
        row = connection.execute(sa.select(extraction_revision).where(
            extraction_revision.c.id == revision_id, extraction_revision.c.invoice_id == invoice_id
        )).mappings().one_or_none()
        if row is None:
            return None
        return {"revision_id": str(row["id"]), "invoice_id": str(row["invoice_id"]), "run_id": _uuid(row["run_id"]), "origin": row["origin"], "fields": candidate_fields(row["fields"]), "created_at": _json_time(row["created_at"]), "is_current": True, "supersedes_revision_id": None}

    def _state_axes(
        self, connection: sa.Connection, row: sa.RowMapping, workspace_id: UUID, *, approved: bool,
    ) -> dict[str, str]:
        run = connection.execute(sa.select(processing_run.c.state).where(processing_run.c.invoice_id == row["id"]).order_by(processing_run.c.created_at.desc(), processing_run.c.id.desc()).limit(1)).scalar_one_or_none()
        return {"lifecycle": row["lifecycle"], "processing_state": run or "pending", "review_state": row["review_state"], "external_effect_state": self._external_projection(connection, row, workspace_id, approved=approved)}

    @staticmethod
    def _required_processing_succeeded(connection: sa.Connection, invoice_id: UUID) -> bool:
        latest = connection.execute(sa.select(sa.func.max(processing_intent.c.created_at)).where(
            processing_intent.c.invoice_id == invoice_id,
        )).scalar_one()
        if latest is None:
            return False
        states = connection.execute(sa.select(processing_run.c.state).select_from(
            processing_intent.outerjoin(processing_run, processing_run.c.processing_intent_id == processing_intent.c.id),
        ).where(processing_intent.c.invoice_id == invoice_id, processing_intent.c.created_at == latest)).scalars().all()
        return bool(states) and all(state == "succeeded" for state in states)

    def _approved_context(self, connection: sa.Connection, row: sa.RowMapping) -> bool:
        return approved_context(connection, row).eligible

    def _configuration(self, connection: sa.Connection, workspace_id: UUID) -> sa.RowMapping | None:
        return connection.execute(sa.select(integration_configuration_version).join(
            integration_configuration,
            sa.and_(integration_configuration.c.id == integration_configuration_version.c.configuration_id,
                    integration_configuration.c.current_version == integration_configuration_version.c.version),
        ).where(integration_configuration.c.workspace_id == workspace_id)).mappings().one_or_none()

    def _configuration_ready(self, connection: sa.Connection, config: sa.RowMapping | None, workspace_id: UUID) -> bool:
        if config is None or not config["enabled"] or not config["spreadsheet_id"] or not config["worksheet_id"]:
            return False
        return config["workspace_id"] == workspace_id and configuration_execution_ready(connection, config)

    @staticmethod
    def _required_effect(
        connection: sa.Connection, row: sa.RowMapping, config: sa.RowMapping,
    ) -> sa.RowMapping | None:
        # Configuration version is a frozen binding, but it is not an identity
        # component. A version bump alone cannot replace a cancelled identity.
        return connection.execute(sa.select(
            external_effect.c.state, external_effect.c.configuration_version,
        ).where(
            external_effect.c.workspace_id == row["workspace_id"],
            external_effect.c.invoice_id == row["id"],
            external_effect.c.revision_id == row["approved_revision_id"],
            external_effect.c.configuration_id == config["configuration_id"],
            external_effect.c.spreadsheet_id == config["spreadsheet_id"],
            external_effect.c.worksheet_id == config["worksheet_id"],
            external_effect.c.mapping_version == config["mapping_version"],
        ).order_by(
            external_effect.c.configuration_version.desc(), external_effect.c.effect_id.desc(),
        ).limit(1)).mappings().one_or_none()

    def _external_projection(
        self, connection: sa.Connection, row: sa.RowMapping, workspace_id: UUID, *, approved: bool,
    ) -> str:
        config = self._configuration(connection, workspace_id)
        ready = approved and config is not None and self._configuration_ready(connection, config, workspace_id)
        risk_query = sa.select(external_effect.c.state).where(
            external_effect.c.workspace_id == workspace_id,
            external_effect.c.invoice_id == row["id"],
            external_effect.c.state.in_(REMOTE_RISK_STATES),
        )
        if ready and config is not None:
            risk_query = risk_query.where(
                external_effect.c.configuration_id == config["configuration_id"],
                external_effect.c.spreadsheet_id == config["spreadsheet_id"],
                external_effect.c.worksheet_id == config["worksheet_id"],
            )
        risk = connection.scalar(risk_query.order_by(
            external_effect.c.updated_at.desc(), external_effect.c.effect_id.desc(),
        ).limit(1))
        if risk is not None:
            return risk
        if not ready or config is None:
            return "not_required"
        effect = self._required_effect(connection, row, config)
        if effect is None or effect["configuration_version"] != config["version"]:
            return "required_not_created"
        return effect["state"]

    @staticmethod
    def _duplicate_resolution(connection: sa.Connection, finding: sa.RowMapping) -> str | None:
        return connection.scalar(sa.select(duplicate_disposition.c.resolution).where(
            duplicate_disposition.c.invoice_id == finding["invoice_id"],
            duplicate_disposition.c.revision_id == finding["revision_id"],
            duplicate_disposition.c.duplicate_evidence_hash == finding["evidence_hash"],
        ))

    def _action_eligibility(
        self, connection: sa.Connection, row: sa.RowMapping, workspace_id: UUID, processing_retry: dict[str, Any],
    ) -> dict[str, Any]:
        if row["lifecycle"] not in _CONTENT_VISIBLE_LIFECYCLES:
            return dict.fromkeys(
                ("edit", "approve", "reject", "resolve_duplicate", "reopen", "reprocess",
                 "synchronize", "retry_processing", "delete"),
                _eligibility(False, "STATE_CONFLICT"),
            )
        active = row["lifecycle"] == "active"
        approved = self._approved_context(connection, row)
        config = self._configuration(connection, workspace_id)
        if config is None or not self._configuration_ready(connection, config, workspace_id):
            sync_reason = "CONFIGURATION_NOT_READY"
        elif not approved:
            sync_reason = "REVISION_NOT_APPROVED"
        else:
            effect = self._required_effect(connection, row, config)
            sync_reason = None if effect is None else "STATE_CONFLICT"
        duplicate = current_duplicate(connection, row)
        resolve_duplicate = (
            active and row["review_state"] == "review_required"
            and duplicate is not None and duplicate["disposition"] == "unresolved"
            and self._duplicate_resolution(connection, duplicate) is None
        )
        return {
            "edit": _eligibility(active and row["current_revision_id"] is not None, "INVOICE_NOT_EDITABLE"),
            "approve": _eligibility((not approved or row["approved_revision_id"] != row["current_revision_id"]) and approval_block_reason(connection, row) is None, "APPROVAL_BLOCKED"),
            "reject": _eligibility(active, "REJECT_NOT_ALLOWED"),
            "resolve_duplicate": _eligibility(resolve_duplicate, "DUPLICATE_FINDING_NOT_CURRENT"),
            "reopen": _eligibility(row["lifecycle"] == "rejected", "REOPEN_NOT_ALLOWED"),
            "reprocess": _eligibility(row["lifecycle"] in {"active", "rejected"}, "REPROCESS_NOT_ALLOWED"),
            "synchronize": _eligibility(sync_reason is None, sync_reason),
            "retry_processing": processing_retry,
            "delete": _eligibility(not has_active_deletion_work(connection, workspace_id, row["id"]), "ACTIVE_WORK"),
        }

    @staticmethod
    def _findings(connection: sa.Connection, invoice_id: UUID, revision_id: UUID | None, *, blocking_only: bool = False) -> list[dict[str, Any]]:
        if revision_id is None:
            return []
        resolution = duplicate_disposition.c.resolution
        statement = sa.select(validation_finding, resolution.label("duplicate_resolution")).outerjoin(
            duplicate_disposition,
            sa.and_(
                validation_finding.c.finding_type == "possible_duplicate",
                duplicate_disposition.c.invoice_id == validation_finding.c.invoice_id,
                duplicate_disposition.c.revision_id == validation_finding.c.revision_id,
                duplicate_disposition.c.duplicate_evidence_hash == validation_finding.c.evidence_hash,
            ),
        ).where(
            validation_finding.c.invoice_id == invoice_id,
            validation_finding.c.revision_id == revision_id,
        )
        if blocking_only:
            statement = statement.where(
                validation_finding.c.blocking.is_(True),
                validation_finding.c.disposition == "unresolved",
                resolution.is_(None),
            )
        rows = connection.execute(statement.order_by(validation_finding.c.created_at, validation_finding.c.id)).mappings().all()
        return [{
            "finding_id": str(row["id"]),
            "revision_id": str(row["revision_id"]),
            "finding_type": row["finding_type"],
            "severity": row["severity"],
            "blocking": row["blocking"] and row["duplicate_resolution"] != "mark_distinct",
            "disposition": _DUPLICATE_FINDING_DISPOSITIONS.get(row["duplicate_resolution"], row["disposition"]),
            "evidence_hash": row["evidence_hash"],
            "message": row["message"],
            "evidence_ids": [],
        } for row in rows]

    @staticmethod
    def _evidence(connection: sa.Connection, invoice_id: UUID, revision_id: UUID | None) -> list[dict[str, Any]]:
        if revision_id is None:
            return []
        rows = connection.execute(sa.select(field_evidence).where(field_evidence.c.invoice_id == invoice_id, field_evidence.c.revision_id == revision_id).order_by(field_evidence.c.created_at, field_evidence.c.id)).mappings().all()
        return [{"evidence_id": str(row["id"]), "revision_id": str(row["revision_id"]), "field_name": row["field_name"], "evidence_kind": "provider_signal" if row["provider_signal"] else "source_region" if row["evidence"] else "missing", "payload": row["provider_signal"] or row["evidence"], "parser_warnings": row["parser_warnings"]} for row in rows]

    def _runs_for_invoice(self, connection: sa.Connection, invoice_id: UUID) -> list[dict[str, Any]]:
        rows = connection.execute(sa.select(processing_run).where(processing_run.c.invoice_id == invoice_id).order_by(processing_run.c.created_at.desc(), processing_run.c.id.desc())).mappings().all()
        return [self._run_projection(connection, row) for row in rows]

    def _run_projection(self, connection: sa.Connection, row: sa.RowMapping) -> dict[str, Any]:
        attempts = connection.execute(sa.select(processing_attempt).where(processing_attempt.c.processing_run_id == row["id"]).order_by(processing_attempt.c.attempt_no)).mappings().all()
        events = connection.execute(sa.text(
            "SELECT action, safe_detail FROM audit_event WHERE run_id = :run_id AND invoice_id = :invoice_id "
            "AND workspace_id = (SELECT workspace_id FROM invoice WHERE id = :invoice_id) "
            "AND action IN ('processing.recovered', 'processing.failure') AND actor_origin = 'system' "
            "ORDER BY occurred_at DESC, id DESC"
        ), {"run_id": row["id"], "invoice_id": row["invoice_id"]}).mappings().all()
        events_by_attempt = {}
        for event in events:
            detail = event["safe_detail"]
            if isinstance(detail, dict) and isinstance(detail.get("attempt_id"), str):
                events_by_attempt.setdefault((detail["attempt_id"], event["action"]), detail)
        projected = []
        due_at = retained_retry_due_at(connection, row)
        retry_reason = processing_retry_block_reason(connection, row, due_at=due_at)
        # The installed legacy scheduler recorded the schedule without an
        # attempt-bound failure event. That schedule is read-only evidence.
        legacy_schedule = (
            due_at is None
            and row["state"] == "retry_wait"
            and row["next_attempt_at"] is not None
            and connection.scalar(sa.text("""
                SELECT EXISTS (
                    SELECT 1 FROM alembic_version
                    WHERE version_num IN ('0002_async_effects_deletion', '0003_dispatch_generation')
                )
            """))
        )
        for item in attempts:
            recovery = events_by_attempt.get((str(item["id"]), "processing.recovered"))
            failure = events_by_attempt.get((str(item["id"]), "processing.failure"))
            event = recovery or failure
            reason = event.get("reason") if event and isinstance(event.get("reason"), str) else None
            category = event.get("failure_category") if event and isinstance(event.get("failure_category"), str) else None
            if category is None and failure and isinstance(failure.get("failure_category"), str):
                category = failure["failure_category"]
            disposition = "none"
            if reason == "RETRY_BUDGET_EXHAUSTED" and row["state"] == "failed_permanent":
                disposition = "operator_action"
            elif ((due_at is not None or legacy_schedule)
                  and item["state"] == "retry_wait" and item["attempt_no"] == row["current_attempt_no"]):
                disposition = "retry_after"
            projected.append({"attempt_id": str(item["id"]), "attempt_no": item["attempt_no"], "state": item["state"], "started_at": _json_time(item["claimed_at"]), "ended_at": _json_time(item["finished_at"]) if item["finished_at"] else None, "failure_category": category, "retry_disposition": disposition, "recovery_event": reason})
        return {"run_id": str(row["id"]), "invoice_id": str(row["invoice_id"]), "processing_intent_id": str(row["processing_intent_id"]), "state": row["state"], "attempts": projected, "created_at": _json_time(row["created_at"]), "ended_at": _json_time(row["finished_at"]) if row["finished_at"] else None, "retry_eligible": _eligibility(retry_reason is None, retry_reason)}

    def _effects_for_invoice(self, connection: sa.Connection, owner: sa.RowMapping) -> list[dict[str, Any]]:
        rows = connection.execute(sa.select(external_effect).where(
            external_effect.c.invoice_id == owner["id"], external_effect.c.workspace_id == owner["workspace_id"],
        ).order_by(external_effect.c.created_at.desc(), external_effect.c.effect_id.desc())).mappings().all()
        return [self._effect_projection(connection, owner, row) for row in rows]

    def _effect_projection(self, connection: sa.Connection, owner: sa.RowMapping, row: sa.RowMapping) -> dict[str, Any]:
        current = self._configuration(connection, owner["workspace_id"])
        status = "superseded"
        if current is not None and row["configuration_id"] == current["configuration_id"] and row["configuration_version"] == current["version"]:
            status = "current_enabled" if current["enabled"] else "current_disabled"
        attempts = connection.execute(sa.select(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == row["effect_id"],
        ).order_by(external_effect_attempt.c.attempt_no)).mappings().all()
        result_by_attempt = {
            item["attempt_id"]: item for item in connection.execute(sa.select(external_effect_result).where(
                external_effect_result.c.effect_id == row["effect_id"],
            )).mappings().all()
        }
        recovery = connection.execute(sa.select(effect_reconciliation).where(
            effect_reconciliation.c.effect_id == row["effect_id"],
            effect_reconciliation.c.state.in_(("pending", "claimed")),
        ).order_by(effect_reconciliation.c.created_at.desc()).limit(1)).mappings().one_or_none()
        projected_attempts = []
        for item in attempts:
            result = result_by_attempt.get(item["id"])
            detail = result["safe_detail"] if result is not None else {}
            projected_attempts.append({
                "attempt_id": str(item["id"]), "attempt_no": item["attempt_no"], "state": item["state"],
                "started_at": _json_time(item["started_at"]),
                "ended_at": _json_time(item["ended_at"]) if item["ended_at"] else None,
                "failure_category": result["failure_category"] if result is not None else None,
                "retry_disposition": _effect_disposition(
                    result["retry_disposition"] if result is not None else None, item["state"],
                ),
                "recovery_event": "grant_expired" if detail.get("reason") == "grant_expired" else None,
            })
        retry_reason = retry_block_reason(connection, owner, row)
        recovery_allowed = owner["lifecycle"] not in {"deletion_pending", "deleted"}
        last_failure = next(
            (item["failure_category"] for item in reversed(projected_attempts) if item["failure_category"]),
            None,
        )
        return {
            "effect_id": row["effect_id"], "effect_kind": row["effect_kind"], "invoice_id": str(row["invoice_id"]),
            "revision_id": str(row["revision_id"]), "configuration_id": str(row["configuration_id"]),
            "configuration_version": row["configuration_version"], "configuration_status": status,
            "state": row["state"], "payload_hash": row["payload_hash"], "mapping_version": row["mapping_version"],
            "attempts": projected_attempts, "retry_eligible": _eligibility(retry_reason is None, retry_reason),
            "reconcile_eligible": _eligibility(recovery_allowed and row["state"] == "ambiguous", "RECONCILIATION_NOT_ALLOWED"),
            "conflict_recheck_eligible": _eligibility(recovery_allowed and row["state"] == "conflict", "RECONCILIATION_NOT_ALLOWED"),
            "active_reconciliation_intent": recovery["intent"] if recovery else None,
            "last_failure_category": "REMOTE_CONFLICT" if row["state"] == "conflict" else last_failure,
        }

    def _run_items(self, connection: sa.Connection, workspace_id: UUID, *, kind: str | None, state: str | None, invoice_id: UUID | None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if kind in {None, "processing"}:
            rows = connection.execute(
                sa.select(processing_run).join(invoice, invoice.c.id == processing_run.c.invoice_id).where(
                    invoice.c.workspace_id == workspace_id, invoice.c.lifecycle.in_(_CONTENT_VISIBLE_LIFECYCLES),
                )
            ).mappings().all()
            for row in rows:
                if (state is not None and row["state"] != state) or (invoice_id is not None and row["invoice_id"] != invoice_id):
                    continue
                items.append({"item_id": str(row["id"]), "kind": "processing", "invoice_id": str(row["invoice_id"]), "state": row["state"], "occurred_at": _json_time(row["updated_at"]), "phase": "processing", "attempt_no": row["current_attempt_no"] or 0, "failure_category": None, "retry_disposition": "none", "_cursor_updated_at": _json_time(row["updated_at"]), "_cursor_id": str(row["id"]), "_processing_row": row})
        if kind in {None, "external_effect"}:
            rows = connection.execute(sa.select(
                external_effect, external_effect_result.c.failure_category,
                external_effect_result.c.retry_disposition,
            ).select_from(
                external_effect.outerjoin(external_effect_attempt, sa.and_(
                    external_effect_attempt.c.effect_id == external_effect.c.effect_id,
                    external_effect_attempt.c.attempt_no == external_effect.c.current_attempt_no,
                )).outerjoin(external_effect_result, sa.and_(
                    external_effect_result.c.effect_id == external_effect.c.effect_id,
                    external_effect_result.c.attempt_id == external_effect_attempt.c.id,
                )),
            ).join(invoice, sa.and_(
                invoice.c.id == external_effect.c.invoice_id, invoice.c.workspace_id == external_effect.c.workspace_id,
            )).where(
                external_effect.c.workspace_id == workspace_id, invoice.c.lifecycle.in_(_CONTENT_VISIBLE_LIFECYCLES),
            )).mappings().all()
            for row in rows:
                if (state is not None and row["state"] != state) or (invoice_id is not None and row["invoice_id"] != invoice_id):
                    continue
                item_id = automation_item_id("external_effect", row["effect_id"])
                failure_category = row["failure_category"]
                retry_disposition = _effect_disposition(row["retry_disposition"], row["state"])
                if row["state"] == "conflict":
                    failure_category, retry_disposition = "REMOTE_CONFLICT", "operator_action"
                elif row["state"] == "succeeded":
                    failure_category, retry_disposition = None, "none"
                items.append({
                    "item_id": item_id, "kind": "external_effect", "invoice_id": str(row["invoice_id"]),
                    "state": row["state"], "occurred_at": _json_time(row["updated_at"]), "phase": "external_effect",
                    "attempt_no": row["current_attempt_no"], "failure_category": failure_category,
                    "retry_disposition": retry_disposition,
                    "_cursor_updated_at": _json_time(row["updated_at"]), "_cursor_id": item_id,
                })
        return items

    @staticmethod
    def _matches_invoice_filters(item: dict[str, Any], filters: dict[str, Any]) -> bool:
        axes = item["state_axes"]
        if filters["lifecycle"] is not None and axes["lifecycle"] != filters["lifecycle"]:
            return False
        if filters["processing_state"] is not None and axes["processing_state"] != filters["processing_state"]:
            return False
        if filters["review_state"] is not None and axes["review_state"] != filters["review_state"]:
            return False
        if filters["external_effect_state"] is not None and axes["external_effect_state"] != filters["external_effect_state"]:
            return False
        query = filters["q"]
        if query is not None:
            searchable = " ".join(value for value in (item["vendor_name"], item["invoice_number"], item["display_identity"]) if value).casefold()
            return query.casefold() in searchable
        return True

    def _page(self, items: list[dict[str, Any]], page_size: int, *, kind: str, filters: dict[str, Any]) -> dict[str, Any]:
        has_next = len(items) > page_size
        visible = items[:page_size]
        next_cursor = None
        if has_next:
            last = visible[-1]
            position = {"updated_at": last["_cursor_updated_at"], "id": last["_cursor_id"]}
            if kind == "runs":
                position["item_kind"] = last["kind"]
            next_cursor = self._cursor.encode(kind=kind, filters=filters, position=position)
        cleaned = [{key: value for key, value in item.items() if not key.startswith("_cursor_")} for item in visible]
        return {"items": cleaned, "page": {"next_cursor": next_cursor, "page_size": page_size}}

    def _etag(self, connection: sa.Connection, row: sa.RowMapping) -> str:
        return invoice_authority_etag(connection, row)
