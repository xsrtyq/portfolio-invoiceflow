"""SQLAlchemy Core definitions for InvoiceFlow's T07 authority records."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
metadata = sa.MetaData(naming_convention=NAMING_CONVENTION)
uuid_type = sa.Uuid(as_uuid=True)
timestamp_type = sa.DateTime(timezone=True)

workspace = sa.Table(
    "workspace", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("slug", sa.String(100), nullable=False, unique=True),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
)

operator_account = sa.Table(
    "operator_account", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, sa.ForeignKey("workspace.id", ondelete="RESTRICT"), nullable=False),
    sa.Column("login_name", sa.String(200), nullable=False),
    sa.Column("password_hash", sa.Text(), nullable=False),
    sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("workspace_id", name="uq_operator_account_workspace"),
    sa.UniqueConstraint("workspace_id", "id", name="uq_operator_account_workspace_id"),
)

session = sa.Table(
    "session", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("operator_id", uuid_type, nullable=False),
    sa.Column("token_digest", sa.String(64), nullable=False, unique=True),
    sa.Column("csrf_digest", sa.String(64), nullable=False),
    sa.Column("idle_expires_at", timestamp_type, nullable=False),
    sa.Column("absolute_expires_at", timestamp_type, nullable=False),
    sa.Column("revoked_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["workspace_id", "operator_id"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="CASCADE", name="fk_session_workspace_operator",
    ),
    sa.CheckConstraint(
        "char_length(token_digest) = 64 AND char_length(csrf_digest) = 64",
        name="digest_lengths",
    ),
    sa.CheckConstraint("idle_expires_at <= absolute_expires_at", name="expiry_order"),
)

login_attempt = sa.Table(
    "login_attempt", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, sa.ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False),
    sa.Column("login_fingerprint", sa.String(64), nullable=False),
    sa.Column("request_id", uuid_type, nullable=False),
    sa.Column("outcome", sa.String(32), nullable=False),
    sa.Column("attempted_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("outcome IN ('success', 'invalid', 'rate_limited')", name="outcome"),
)

command_receipt = sa.Table(
    "command_receipt", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("actor_id", uuid_type, nullable=False),
    sa.Column("operation", sa.String(100), nullable=False),
    sa.Column("idempotency_key", sa.String(200), nullable=False),
    sa.Column("request_hash", sa.String(64), nullable=False),
    sa.Column("state", sa.String(20), nullable=False),
    sa.Column("response_identity", sa.String(200)),
    sa.Column("response_status", sa.SmallInteger()),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("expires_at", timestamp_type, nullable=False),
    sa.ForeignKeyConstraint(
        ["workspace_id", "actor_id"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT", name="fk_command_receipt_workspace_actor",
    ),
    sa.UniqueConstraint(
        "workspace_id", "actor_id", "operation", "idempotency_key",
        name="uq_command_receipt_replay",
    ),
    sa.CheckConstraint("operation NOT IN ('login', 'logout')", name="business_operation"),
    sa.CheckConstraint("request_hash ~ '^[a-f0-9]{64}$'", name="request_hash"),
    sa.CheckConstraint("state IN ('reserved', 'completed', 'failed')", name="state"),
    sa.CheckConstraint("expires_at > created_at", name="retention"),
)

invoice = sa.Table(
    "invoice", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("workspace_id", uuid_type, sa.ForeignKey("workspace.id", ondelete="RESTRICT"), nullable=False),
    sa.Column("lifecycle", sa.String(32), nullable=False, server_default="active"),
    sa.Column("review_state", sa.String(32), nullable=False, server_default="not_ready"),
    sa.Column("state_version", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("current_revision_id", uuid_type),
    sa.Column("approved_revision_id", uuid_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("id", "workspace_id", name="uq_invoice_id_workspace"),
    sa.CheckConstraint(
        "lifecycle IN ('active', 'rejected', 'deletion_pending', 'deleted')",
        name="lifecycle",
    ),
    sa.CheckConstraint(
        "review_state IN ('not_ready', 'review_required', 'approved_auto', "
        "'approved_manual', 'rejected', 'duplicate_confirmed')",
        name="review_state",
    ),
    sa.CheckConstraint("state_version >= 0", name="state_version"),
)

document_asset = sa.Table(
    "document_asset", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, sa.ForeignKey("invoice.id", ondelete="RESTRICT"), nullable=False, unique=True),
    sa.Column("media_type", sa.String(100), nullable=False),
    sa.Column("byte_size", sa.BigInteger(), nullable=False),
    sa.Column("sha256", sa.String(64), nullable=False),
    sa.Column("storage_key", uuid_type, nullable=False, unique=True),
    sa.Column("retention_state", sa.String(32), nullable=False),
    sa.Column("validation_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("byte_size > 0 AND byte_size <= 5242880", name="byte_size"),
    sa.CheckConstraint("sha256 ~ '^[a-f0-9]{64}$'", name="sha256"),
    sa.CheckConstraint("media_type IN ('application/pdf', 'image/jpeg', 'image/png')", name="media_type"),
    sa.CheckConstraint(
        "retention_state IN ('staged', 'retained', 'deletion_pending', 'deleted', 'deletion_failed')",
        name="retention_state",
    ),
)

extraction_revision = sa.Table(
    "extraction_revision", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, sa.ForeignKey("invoice.id", ondelete="RESTRICT"), nullable=False),
    sa.Column("revision_sequence", sa.Integer(), nullable=False),
    sa.Column("origin", sa.String(16), nullable=False),
    sa.Column("run_id", uuid_type),
    sa.Column("fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column("normalized_vendor_name", sa.Text()),
    sa.Column("normalized_invoice_number", sa.Text()),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("invoice_id", "id", name="uq_extraction_revision_invoice_id"),
    sa.UniqueConstraint("invoice_id", "revision_sequence", name="uq_extraction_revision_sequence"),
    sa.CheckConstraint("revision_sequence > 0", name="sequence"),
    sa.CheckConstraint("origin IN ('machine', 'human')", name="origin"),
    sa.CheckConstraint("(origin = 'human') OR (run_id IS NOT NULL)", name="machine_run"),
)

invoice.append_constraint(sa.ForeignKeyConstraint(
    ["id", "current_revision_id"],
    ["extraction_revision.invoice_id", "extraction_revision.id"],
    name="fk_invoice_current_revision_same_invoice",
    deferrable=True, initially="DEFERRED", use_alter=True,
))
invoice.append_constraint(sa.ForeignKeyConstraint(
    ["id", "approved_revision_id"],
    ["extraction_revision.invoice_id", "extraction_revision.id"],
    name="fk_invoice_approved_revision_same_invoice",
    deferrable=True, initially="DEFERRED", use_alter=True,
))

sa.Index("ix_invoice_workspace_axes_updated", invoice.c.workspace_id, invoice.c.lifecycle, invoice.c.review_state, invoice.c.updated_at, invoice.c.id)
sa.Index("ix_invoice_current_revision", invoice.c.current_revision_id)
sa.Index("ix_invoice_approved_revision", invoice.c.approved_revision_id)
sa.Index(
    "ix_extraction_revision_duplicate_candidate",
    extraction_revision.c.normalized_vendor_name,
    extraction_revision.c.normalized_invoice_number,
    extraction_revision.c.invoice_id,
    postgresql_where=sa.and_(
        extraction_revision.c.normalized_vendor_name.is_not(None),
        extraction_revision.c.normalized_invoice_number.is_not(None),
    ),
)
