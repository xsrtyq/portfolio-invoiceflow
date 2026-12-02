"""CSV artifact and invoice-deletion authority tables for T08."""

from __future__ import annotations

import sqlalchemy as sa

from app.persistence.models.core import metadata, timestamp_type, uuid_type


csv_snapshot = sa.Table(
    "csv_snapshot",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column(
        "workspace_id",
        uuid_type,
        sa.ForeignKey("workspace.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    sa.Column("actor_id", uuid_type, nullable=False),
    sa.Column("state", sa.String(20), nullable=False, server_default="generating"),
    sa.Column("selection_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("expires_at", timestamp_type, nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("artifact_absence_confirmed_at", timestamp_type),
    sa.ForeignKeyConstraint(
        ["workspace_id", "actor_id"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT",
        name="fk_csv_snapshot_workspace_actor",
    ),
    sa.UniqueConstraint("id", "workspace_id", name="uq_csv_snapshot_id_workspace"),
    sa.CheckConstraint(
        "state IN ('generating', 'ready', 'failed', 'expired', 'invalidated')",
        name="state",
    ),
    sa.CheckConstraint("row_count >= 0", name="row_count"),
    sa.CheckConstraint("expires_at > selection_at", name="expiry"),
    sa.CheckConstraint(
        "artifact_absence_confirmed_at IS NULL OR "
        "state IN ('failed', 'expired', 'invalidated')",
        name="never_created_artifact_absence_state",
    ),
)

csv_snapshot_membership = sa.Table(
    "csv_snapshot_membership",
    metadata,
    sa.Column(
        "csv_snapshot_id",
        uuid_type,
        primary_key=True,
    ),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column(
        "invoice_id",
        uuid_type,
        primary_key=True,
    ),
    sa.Column("revision_id", uuid_type, nullable=False),
    sa.Column("row_ordinal", sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(
        ["csv_snapshot_id", "workspace_id"],
        ["csv_snapshot.id", "csv_snapshot.workspace_id"],
        ondelete="RESTRICT",
        name="fk_csv_snapshot_membership_snapshot_workspace",
    ),
    sa.ForeignKeyConstraint(
        ["invoice_id", "workspace_id"],
        ["invoice.id", "invoice.workspace_id"],
        ondelete="RESTRICT",
        name="fk_csv_snapshot_membership_invoice_workspace",
    ),
    sa.ForeignKeyConstraint(
        ["invoice_id", "revision_id"],
        ["extraction_revision.invoice_id", "extraction_revision.id"],
        ondelete="RESTRICT",
        name="fk_csv_snapshot_membership_revision_owner",
    ),
    sa.UniqueConstraint(
        "csv_snapshot_id",
        "revision_id",
        name="uq_csv_snapshot_membership_snapshot_revision",
    ),
    sa.UniqueConstraint(
        "csv_snapshot_id",
        "row_ordinal",
        name="uq_csv_snapshot_membership_snapshot_ordinal",
    ),
    sa.UniqueConstraint(
        "csv_snapshot_id", "workspace_id", "invoice_id",
        name="uq_csv_snapshot_membership_snapshot_workspace_invoice",
    ),
    sa.CheckConstraint("row_ordinal > 0", name="row_ordinal"),
)

csv_protected_artifact = sa.Table(
    "csv_protected_artifact",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column(
        "csv_snapshot_id",
        uuid_type,
        sa.ForeignKey("csv_snapshot.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    ),
    sa.Column("storage_key", uuid_type, nullable=False, unique=True),
    sa.Column("sha256", sa.String(64), nullable=False),
    sa.Column("byte_size", sa.BigInteger(), nullable=False),
    sa.Column("state", sa.String(16), nullable=False, server_default="present"),
    sa.Column("absence_confirmed_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint(
        "id", "csv_snapshot_id",
        name="uq_csv_protected_artifact_id_snapshot",
    ),
    sa.CheckConstraint("sha256 ~ '^[a-f0-9]{64}$'", name="sha256"),
    sa.CheckConstraint("byte_size > 0", name="byte_size"),
    sa.CheckConstraint("state IN ('present', 'deleting', 'absent')", name="state"),
    sa.CheckConstraint(
        "(state = 'absent' AND absence_confirmed_at IS NOT NULL) "
        "OR (state <> 'absent' AND absence_confirmed_at IS NULL)",
        name="absence_evidence",
    ),
)

csv_snapshot_lease = sa.Table(
    "csv_snapshot_lease",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column(
        "csv_snapshot_id",
        uuid_type,
        sa.ForeignKey("csv_snapshot.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("lease_kind", sa.String(16), nullable=False),
    sa.Column("lease_token", uuid_type, nullable=False, unique=True),
    sa.Column("holder_id", sa.String(200), nullable=False),
    sa.Column("expires_at", timestamp_type, nullable=False),
    sa.Column("released_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("lease_kind IN ('generation', 'download')", name="kind"),
    sa.CheckConstraint("expires_at > created_at", name="expiry"),
    sa.CheckConstraint(
        "released_at IS NULL OR released_at >= created_at",
        name="release_chronology",
    ),
)

deletion_intent = sa.Table(
    "deletion_intent",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("actor_id", uuid_type, nullable=False),
    sa.Column("reason_code", sa.String(100), nullable=False),
    sa.Column("deletion_token", uuid_type, nullable=False, unique=True),
    sa.Column("state", sa.String(20), nullable=False, server_default="pending"),
    sa.Column("remote_state_unknown_accepted", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("lease_token", uuid_type, unique=True),
    sa.Column("lease_expires_at", timestamp_type),
    sa.Column("due_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["invoice_id", "workspace_id"],
        ["invoice.id", "invoice.workspace_id"],
        ondelete="RESTRICT",
        name="fk_deletion_intent_invoice_workspace",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "actor_id"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT",
        name="fk_deletion_intent_workspace_actor",
    ),
    sa.UniqueConstraint(
        "id", "invoice_id", "workspace_id",
        name="uq_deletion_intent_id_invoice_workspace",
    ),
    sa.CheckConstraint(
        "state IN ('pending', 'claimed', 'retry_wait', 'failed')",
        name="state",
    ),
    sa.CheckConstraint(
        "(state = 'claimed' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
        "OR (state <> 'claimed' AND lease_token IS NULL AND lease_expires_at IS NULL)",
        name="claim_shape",
    ),
    sa.CheckConstraint(
        "lease_expires_at IS NULL OR lease_expires_at > created_at",
        name="lease_expiry",
    ),
)

deletion_artifact_target = sa.Table(
    "deletion_artifact_target",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("deletion_intent_id", uuid_type, nullable=False),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("document_asset_id", uuid_type),
    sa.Column("csv_snapshot_id", uuid_type),
    sa.Column("csv_artifact_id", uuid_type),
    sa.Column("absence_confirmed_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["deletion_intent_id", "invoice_id", "workspace_id"],
        ["deletion_intent.id", "deletion_intent.invoice_id", "deletion_intent.workspace_id"],
        ondelete="CASCADE",
        name="fk_deletion_artifact_target_intent_owner",
    ),
    sa.ForeignKeyConstraint(
        ["csv_snapshot_id", "workspace_id", "invoice_id"],
        [
            "csv_snapshot_membership.csv_snapshot_id",
            "csv_snapshot_membership.workspace_id",
            "csv_snapshot_membership.invoice_id",
        ],
        ondelete="RESTRICT",
        name="fk_deletion_artifact_target_csv_membership",
    ),
    sa.ForeignKeyConstraint(
        ["csv_artifact_id", "csv_snapshot_id"],
        ["csv_protected_artifact.id", "csv_protected_artifact.csv_snapshot_id"],
        ondelete="RESTRICT",
        name="fk_deletion_artifact_target_csv_artifact",
    ),
    sa.CheckConstraint(
        "(document_asset_id IS NOT NULL AND csv_snapshot_id IS NULL "
        "AND csv_artifact_id IS NULL) OR "
        "(document_asset_id IS NULL AND csv_snapshot_id IS NOT NULL "
        "AND csv_artifact_id IS NOT NULL)",
        name="exact_target",
    ),
)

deletion_tombstone = sa.Table(
    "deletion_tombstone",
    metadata,
    sa.Column("invoice_id", uuid_type, primary_key=True),
    sa.Column(
        "workspace_id",
        uuid_type,
        sa.ForeignKey("workspace.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    sa.Column("deleted_at", timestamp_type, nullable=False),
    sa.Column("actor_id", uuid_type, nullable=False),
    sa.Column("reason_code", sa.String(100), nullable=False),
    sa.Column("deletion_request_id", uuid_type, nullable=False, unique=True),
    sa.Column("remote_state_unknown", sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "actor_id"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT",
        name="fk_deletion_tombstone_workspace_actor",
    ),
)

sa.Index(
    "ix_csv_snapshot_workspace_state_expiry",
    csv_snapshot.c.workspace_id,
    csv_snapshot.c.state,
    csv_snapshot.c.expires_at,
    csv_snapshot.c.id,
)
sa.Index(
    "ix_csv_snapshot_membership_invoice",
    csv_snapshot_membership.c.invoice_id,
    csv_snapshot_membership.c.csv_snapshot_id,
)
sa.Index(
    "uq_csv_snapshot_active_generation_lease",
    csv_snapshot_lease.c.csv_snapshot_id,
    unique=True,
    postgresql_where=sa.and_(
        csv_snapshot_lease.c.lease_kind == "generation",
        csv_snapshot_lease.c.released_at.is_(None),
    ),
)
sa.Index(
    "ix_csv_snapshot_active_lease",
    csv_snapshot_lease.c.csv_snapshot_id,
    csv_snapshot_lease.c.lease_kind,
    csv_snapshot_lease.c.released_at,
    csv_snapshot_lease.c.expires_at,
)
sa.Index(
    "uq_deletion_intent_active_invoice",
    deletion_intent.c.invoice_id,
    unique=True,
    postgresql_where=deletion_intent.c.state.in_(
        ("pending", "claimed", "retry_wait", "failed")
    ),
)
sa.Index(
    "ix_deletion_intent_due",
    deletion_intent.c.state,
    deletion_intent.c.due_at,
    deletion_intent.c.id,
)
sa.Index(
    "uq_deletion_artifact_target_document",
    deletion_artifact_target.c.deletion_intent_id,
    deletion_artifact_target.c.document_asset_id,
    unique=True,
    postgresql_where=deletion_artifact_target.c.document_asset_id.is_not(None),
)
sa.Index(
    "uq_deletion_artifact_target_csv",
    deletion_artifact_target.c.deletion_intent_id,
    deletion_artifact_target.c.csv_artifact_id,
    unique=True,
    postgresql_where=deletion_artifact_target.c.csv_artifact_id.is_not(None),
)
sa.Index(
    "ix_deletion_tombstone_workspace_chronology",
    deletion_tombstone.c.workspace_id,
    deletion_tombstone.c.deleted_at,
    deletion_tombstone.c.invoice_id,
)
