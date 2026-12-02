"""T07 review, evidence, disposition and audit authority tables."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.persistence.models.core import metadata, timestamp_type, uuid_type


def _revision_owner_fk(name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["invoice_id", "revision_id"],
        ["extraction_revision.invoice_id", "extraction_revision.id"],
        ondelete="RESTRICT", name=name,
    )


field_evidence = sa.Table(
    "field_evidence", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type, nullable=False),
    sa.Column("field_name", sa.String(64), nullable=False),
    sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text())),
    sa.Column("provider_signal", postgresql.JSONB(astext_type=sa.Text())),
    sa.Column("parser_warnings", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    _revision_owner_fk("fk_field_evidence_revision_owner"),
)

validation_finding = sa.Table(
    "validation_finding", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type, nullable=False),
    sa.Column("finding_type", sa.String(100), nullable=False),
    sa.Column("severity", sa.String(16), nullable=False),
    sa.Column("blocking", sa.Boolean(), nullable=False),
    sa.Column("disposition", sa.String(32), nullable=False, server_default="unresolved"),
    sa.Column("evidence_hash", sa.String(64), nullable=False),
    sa.Column("message", sa.String(1000), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    _revision_owner_fk("fk_validation_finding_revision_owner"),
    sa.CheckConstraint("severity IN ('info', 'warning', 'error')", name="severity"),
    sa.CheckConstraint(
        "disposition IN ('unresolved', 'accepted', 'corrected', 'duplicate_confirmed', 'marked_distinct', 'not_applicable')",
        name="disposition",
    ),
    sa.CheckConstraint("evidence_hash ~ '^[a-f0-9]{64}$'", name="evidence_hash"),
)

duplicate_disposition = sa.Table(
    "duplicate_disposition", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type, nullable=False),
    sa.Column("duplicate_evidence_hash", sa.String(64), nullable=False),
    sa.Column("resolution", sa.String(32), nullable=False),
    sa.Column("reason", sa.String(1000)),
    sa.Column("actor_id", uuid_type, sa.ForeignKey("operator_account.id", ondelete="RESTRICT"), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    _revision_owner_fk("fk_duplicate_disposition_revision_owner"),
    sa.UniqueConstraint("revision_id", "duplicate_evidence_hash", name="uq_duplicate_disposition_revision_evidence"),
    sa.CheckConstraint("duplicate_evidence_hash ~ '^[a-f0-9]{64}$'", name="evidence_hash"),
    sa.CheckConstraint("resolution IN ('confirm_duplicate', 'mark_distinct')", name="resolution"),
    sa.CheckConstraint(
        "(resolution = 'confirm_duplicate') OR (reason IS NOT NULL AND btrim(reason) <> '')",
        name="distinct_reason",
    ),
)

review_decision = sa.Table(
    "review_decision", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type, nullable=False),
    # Legacy decisions and automatic approvals have no operator context version.
    sa.Column("approval_context_version", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("decision", sa.String(32), nullable=False),
    sa.Column("accepted", sa.Boolean(), nullable=False),
    sa.Column("actor_origin", sa.String(16), nullable=False),
    sa.Column("actor_id", uuid_type, sa.ForeignKey("operator_account.id", ondelete="RESTRICT")),
    sa.Column("reason", sa.String(1000)),
    sa.Column("policy_reference", sa.String(200)),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    _revision_owner_fk("fk_review_decision_revision_owner"),
    sa.UniqueConstraint(
        "invoice_id", "revision_id", "decision", "approval_context_version",
        name="uq_review_decision_approval_context",
    ),
    sa.CheckConstraint(
        "approval_context_version >= 0 AND (approval_context_version = 0 OR decision = 'approved_manual')",
        name="approval_context_version",
    ),
    sa.CheckConstraint(
        "decision IN ('approved_auto', 'approved_manual', 'rejected', 'duplicate_confirmed', 'marked_distinct')",
        name="decision",
    ),
    sa.CheckConstraint("actor_origin IN ('system', 'operator')", name="actor_origin"),
    sa.CheckConstraint(
        "(actor_origin = 'system' AND actor_id IS NULL AND policy_reference IS NOT NULL) "
        "OR (actor_origin = 'operator' AND actor_id IS NOT NULL)",
        name="actor_shape",
    ),
)

invoice_lifecycle_decision = sa.Table(
    "invoice_lifecycle_decision", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("actor_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type),
    sa.Column("decision", sa.String(32), nullable=False),
    sa.Column("reason", sa.String(1000), nullable=False),
    sa.Column("resulting_state_version", sa.BigInteger(), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["invoice_id", "workspace_id"], ["invoice.id", "invoice.workspace_id"],
        ondelete="RESTRICT", name="fk_lifecycle_decision_invoice_owner",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "actor_id"], ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT", name="fk_lifecycle_decision_actor_owner",
    ),
    _revision_owner_fk("fk_lifecycle_decision_revision_owner"),
    sa.UniqueConstraint("invoice_id", "resulting_state_version", name="uq_lifecycle_decision_invoice_version"),
    sa.CheckConstraint("decision IN ('reject', 'reopen')", name="decision"),
    sa.CheckConstraint("reason ~ '[^[:space:]]'", name="reason"),
    sa.CheckConstraint("resulting_state_version > 0", name="resulting_state_version"),
)


audit_event = sa.Table(
    "audit_event", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, sa.ForeignKey("workspace.id", ondelete="RESTRICT"), nullable=False),
    sa.Column("invoice_id", uuid_type, sa.ForeignKey("invoice.id", ondelete="SET NULL")),
    sa.Column("actor_id", uuid_type, sa.ForeignKey("operator_account.id", ondelete="SET NULL")),
    sa.Column("actor_origin", sa.String(16), nullable=False),
    sa.Column("action", sa.String(100), nullable=False),
    sa.Column("result", sa.String(64), nullable=False),
    sa.Column("safe_detail", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("occurred_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("actor_origin IN ('system', 'operator')", name="actor_origin"),
)

sa.Index(
    "ix_validation_finding_review_queue",
    validation_finding.c.invoice_id,
    validation_finding.c.revision_id,
    validation_finding.c.blocking,
    validation_finding.c.disposition,
)
sa.Index("ix_audit_event_workspace_chronology", audit_event.c.workspace_id, audit_event.c.occurred_at, audit_event.c.id)
sa.Index("ix_audit_event_invoice_chronology", audit_event.c.invoice_id, audit_event.c.occurred_at, audit_event.c.id)
