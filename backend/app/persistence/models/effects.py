"""Versioned Google Sheets configuration and external-effect authority tables."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.persistence.models.core import metadata, timestamp_type, uuid_type


_MAPPING_KEYS = (
    "invoice_id",
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "subtotal",
    "tax",
    "total",
    "approved_at",
)
_mapping_key_sql = ", ".join(f"'{key}'" for key in _MAPPING_KEYS)
_mapping_value_checks = " AND ".join(
    f"jsonb_typeof(column_mapping -> '{key}') = 'string' "
    f"AND char_length(column_mapping ->> '{key}') BETWEEN 1 AND 200"
    for key in _MAPPING_KEYS
)


integration_configuration = sa.Table(
    "integration_configuration", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column(
        "workspace_id", uuid_type,
        sa.ForeignKey("workspace.id", ondelete="RESTRICT"),
        nullable=False, unique=True,
    ),
    sa.Column("current_version", sa.Integer(), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("id", "workspace_id", name="uq_integration_configuration_id_workspace"),
    sa.CheckConstraint("current_version > 0", name="current_version"),
)

integration_configuration_version = sa.Table(
    "integration_configuration_version", metadata,
    sa.Column("configuration_id", uuid_type, nullable=False),
    sa.Column("version", sa.Integer(), nullable=False),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("mode", sa.String(16), nullable=False),
    sa.Column("enabled", sa.Boolean(), nullable=False),
    sa.Column("spreadsheet_id", sa.String(512)),
    sa.Column("worksheet_id", sa.String(512)),
    sa.Column("mapping_version", sa.Integer()),
    sa.Column("column_mapping", postgresql.JSONB(astext_type=sa.Text())),
    sa.Column("created_by", uuid_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.PrimaryKeyConstraint("configuration_id", "version"),
    sa.ForeignKeyConstraint(
        ["configuration_id", "workspace_id"],
        ["integration_configuration.id", "integration_configuration.workspace_id"],
        ondelete="RESTRICT", name="fk_integration_configuration_version_authority_owner",
    ),
    sa.ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["operator_account.workspace_id", "operator_account.id"],
        ondelete="RESTRICT", name="fk_integration_configuration_version_actor_owner",
    ),
    sa.UniqueConstraint(
        "configuration_id", "version", "workspace_id",
        name="uq_integration_configuration_version_owner",
    ),
    sa.UniqueConstraint(
        "configuration_id", "version", "workspace_id", "mapping_version",
        "spreadsheet_id", "worksheet_id",
        name="uq_integration_configuration_version_effect_binding",
    ),
    sa.CheckConstraint("version > 0", name="version"),
    sa.CheckConstraint("mode IN ('disabled', 'mock', 'live')", name="mode"),
    sa.CheckConstraint(
        "(mode = 'disabled' AND enabled IS FALSE) OR "
        "(mode IN ('mock', 'live') AND enabled IS TRUE)",
        name="mode_enabled",
    ),
    sa.CheckConstraint(
        "(spreadsheet_id IS NULL AND worksheet_id IS NULL) OR "
        "(spreadsheet_id IS NOT NULL AND btrim(spreadsheet_id) <> '' "
        "AND worksheet_id IS NOT NULL AND btrim(worksheet_id) <> '')",
        name="target_shape",
    ),
    sa.CheckConstraint(
        "(mapping_version IS NULL AND column_mapping IS NULL) OR "
        "(mapping_version > 0 AND column_mapping IS NOT NULL)",
        name="mapping_identity",
    ),
    sa.CheckConstraint(
        "enabled IS FALSE OR "
        "(spreadsheet_id IS NOT NULL AND worksheet_id IS NOT NULL "
        "AND mapping_version IS NOT NULL AND column_mapping IS NOT NULL)",
        name="enabled_shape",
    ),
    sa.CheckConstraint(
        "column_mapping IS NULL OR ("
        "jsonb_typeof(column_mapping) = 'object' AND "
        f"column_mapping ?& ARRAY[{_mapping_key_sql}] AND "
        f"(column_mapping - ARRAY[{_mapping_key_sql}]) = '{{}}'::jsonb AND "
        f"{_mapping_value_checks})",
        name="column_mapping",
    ),
)

integration_configuration.append_constraint(sa.ForeignKeyConstraint(
    ["id", "current_version"],
    [
        "integration_configuration_version.configuration_id",
        "integration_configuration_version.version",
    ],
    name="fk_integration_configuration_current_version",
    deferrable=True, initially="DEFERRED", use_alter=True,
))

sheets_verification = sa.Table(
    "sheets_verification", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("configuration_id", uuid_type, nullable=False),
    sa.Column("configuration_version", sa.Integer(), nullable=False),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("request_id", uuid_type),
    sa.Column("state", sa.String(32), nullable=False),
    sa.Column(
        "evidence_scopes_completed", postgresql.JSONB(astext_type=sa.Text()),
        nullable=False, server_default=sa.text("'[]'::jsonb"),
    ),
    sa.Column(
        "credentialed_checks", postgresql.JSONB(astext_type=sa.Text()),
        nullable=False, server_default=sa.text("'[]'::jsonb"),
    ),
    sa.Column(
        "deterministic_fault_checks", postgresql.JSONB(astext_type=sa.Text()),
        nullable=False, server_default=sa.text("'[]'::jsonb"),
    ),
    sa.Column("failure_category", sa.String(32)),
    sa.Column("claim_token", uuid_type),
    sa.Column("lease_expires_at", timestamp_type),
    sa.Column("verified_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["configuration_id", "configuration_version", "workspace_id"],
        [
            "integration_configuration_version.configuration_id",
            "integration_configuration_version.version",
            "integration_configuration_version.workspace_id",
        ],
        ondelete="RESTRICT", name="fk_sheets_verification_configuration_owner",
    ),
    sa.UniqueConstraint("configuration_id", "configuration_version", "id", name="uq_sheets_verification_version_id"),
    sa.CheckConstraint(
        "state IN ('live_verification_pending', 'claimed', 'verified', 'failed')",
        name="state",
    ),
    sa.CheckConstraint(
        "failure_category IS NULL OR failure_category IN "
        "('AUTHENTICATION', 'PERMISSION', 'MAPPING', 'TRANSIENT', "
        "'REMOTE_CONFLICT', 'AMBIGUOUS')",
        name="failure_category",
    ),
    sa.CheckConstraint(
        "jsonb_typeof(evidence_scopes_completed) = 'array' "
        "AND jsonb_typeof(credentialed_checks) = 'array' "
        "AND jsonb_typeof(deterministic_fault_checks) = 'array'",
        name="evidence_arrays",
    ),
    sa.CheckConstraint(
        "(claim_token IS NULL AND lease_expires_at IS NULL) OR "
        "(claim_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
        name="claim_lease",
    ),
    sa.CheckConstraint(
        "(state = 'verified' AND verified_at IS NOT NULL AND failure_category IS NULL) OR "
        "(state = 'failed' AND verified_at IS NULL AND failure_category IS NOT NULL) OR "
        "(state IN ('live_verification_pending', 'claimed') "
        "AND verified_at IS NULL AND failure_category IS NULL)",
        name="result_shape",
    ),
)

sheets_verification_production_binding = sa.Table(
    "sheets_verification_production_binding", metadata,
    sa.Column(
        "verification_id", uuid_type,
        sa.ForeignKey(
            "sheets_verification.id", ondelete="RESTRICT",
            name="fk_sheets_verification_production_binding_verification",
        ),
        primary_key=True,
    ),
    sa.Column("binding_digest", sa.String(64), nullable=False),
    sa.CheckConstraint("binding_digest ~ '^[0-9a-f]{64}$'", name="binding_digest"),
)

sheets_destination = sa.Table(
    "sheets_destination", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("configuration_id", uuid_type, nullable=False),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("spreadsheet_id", sa.String(512), nullable=False),
    sa.Column("worksheet_id", sa.String(512), nullable=False),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["configuration_id", "workspace_id"],
        ["integration_configuration.id", "integration_configuration.workspace_id"],
        ondelete="RESTRICT", name="fk_sheets_destination_configuration_owner",
    ),
    sa.ForeignKeyConstraint(
        ["invoice_id", "workspace_id"],
        ["invoice.id", "invoice.workspace_id"],
        ondelete="RESTRICT", name="fk_sheets_destination_invoice_owner",
    ),
    sa.UniqueConstraint(
        "configuration_id", "spreadsheet_id", "worksheet_id", "invoice_id",
        name="uq_sheets_destination_logical_row",
    ),
    sa.UniqueConstraint(
        "id", "configuration_id", "invoice_id", "workspace_id",
        "spreadsheet_id", "worksheet_id",
        name="uq_sheets_destination_effect_owner",
    ),
    sa.CheckConstraint(
        "btrim(spreadsheet_id) <> '' AND btrim(worksheet_id) <> ''",
        name="target_identity",
    ),
)

external_effect = sa.Table(
    "external_effect", metadata,
    sa.Column("effect_id", sa.CHAR(64), primary_key=True),
    sa.Column("effect_kind", sa.String(32), nullable=False, server_default="google_sheets"),
    sa.Column("workspace_id", uuid_type, nullable=False),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("revision_id", uuid_type, nullable=False),
    sa.Column("configuration_id", uuid_type, nullable=False),
    sa.Column("configuration_version", sa.Integer(), nullable=False),
    sa.Column("destination_id", uuid_type, nullable=False),
    sa.Column("mapping_version", sa.Integer(), nullable=False),
    sa.Column("spreadsheet_id", sa.String(512), nullable=False),
    sa.Column("worksheet_id", sa.String(512), nullable=False),
    sa.Column("payload_hash", sa.CHAR(64), nullable=False),
    sa.Column("state", sa.String(32), nullable=False, server_default="intended"),
    sa.Column("current_attempt_no", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("current_attempt_token", uuid_type),
    sa.Column("lease_expires_at", timestamp_type),
    sa.Column("next_attempt_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["invoice_id", "workspace_id"],
        ["invoice.id", "invoice.workspace_id"],
        ondelete="RESTRICT", name="fk_external_effect_invoice_owner",
    ),
    sa.ForeignKeyConstraint(
        ["invoice_id", "revision_id"],
        ["extraction_revision.invoice_id", "extraction_revision.id"],
        ondelete="RESTRICT", name="fk_external_effect_revision_owner",
    ),
    sa.ForeignKeyConstraint(
        [
            "configuration_id", "configuration_version", "workspace_id",
            "mapping_version", "spreadsheet_id", "worksheet_id",
        ],
        [
            "integration_configuration_version.configuration_id",
            "integration_configuration_version.version",
            "integration_configuration_version.workspace_id",
            "integration_configuration_version.mapping_version",
            "integration_configuration_version.spreadsheet_id",
            "integration_configuration_version.worksheet_id",
        ],
        ondelete="RESTRICT", name="fk_external_effect_configuration_binding",
    ),
    sa.ForeignKeyConstraint(
        [
            "destination_id", "configuration_id", "invoice_id", "workspace_id",
            "spreadsheet_id", "worksheet_id",
        ],
        [
            "sheets_destination.id",
            "sheets_destination.configuration_id",
            "sheets_destination.invoice_id",
            "sheets_destination.workspace_id",
            "sheets_destination.spreadsheet_id",
            "sheets_destination.worksheet_id",
        ],
        ondelete="RESTRICT", name="fk_external_effect_destination_binding",
    ),
    sa.UniqueConstraint(
        "effect_id", "configuration_id", "configuration_version", "destination_id",
        "mapping_version", "spreadsheet_id", "worksheet_id", "payload_hash",
        name="uq_external_effect_frozen_binding",
    ),
    sa.CheckConstraint("effect_id ~ '^[a-f0-9]{64}$'", name="effect_id_sha256"),
    sa.CheckConstraint("payload_hash ~ '^[a-f0-9]{64}$'", name="payload_hash_sha256"),
    sa.CheckConstraint("effect_kind = 'google_sheets'", name="kind"),
    sa.CheckConstraint(
        "state IN ('intended', 'claimed', 'retry_wait', 'succeeded', "
        "'failed_permanent', 'ambiguous', 'reconciling', 'conflict', 'cancelled')",
        name="state",
    ),
    sa.CheckConstraint(
        "configuration_version > 0 AND mapping_version > 0",
        name="versions",
    ),
    sa.CheckConstraint(
        "btrim(spreadsheet_id) <> '' AND btrim(worksheet_id) <> ''",
        name="target_identity",
    ),
    sa.CheckConstraint("current_attempt_no >= 0", name="current_attempt_no"),
    sa.CheckConstraint(
        "(state = 'claimed' AND current_attempt_no > 0 "
        "AND current_attempt_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
        "OR (state <> 'claimed' AND current_attempt_token IS NULL "
        "AND lease_expires_at IS NULL)",
        name="current_attempt_grant",
    ),
    sa.CheckConstraint(
        "(state = 'retry_wait' AND next_attempt_at IS NOT NULL) OR "
        "(state <> 'retry_wait' AND next_attempt_at IS NULL)",
        name="retry_schedule",
    ),
)

external_effect_attempt = sa.Table(
    "external_effect_attempt", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("effect_id", sa.CHAR(64), nullable=False),
    sa.Column("attempt_no", sa.Integer(), nullable=False),
    sa.Column("attempt_token", uuid_type, nullable=False),
    sa.Column("configuration_id", uuid_type, nullable=False),
    sa.Column("configuration_version", sa.Integer(), nullable=False),
    sa.Column("destination_id", uuid_type, nullable=False),
    sa.Column("mapping_version", sa.Integer(), nullable=False),
    sa.Column("spreadsheet_id", sa.String(512), nullable=False),
    sa.Column("worksheet_id", sa.String(512), nullable=False),
    sa.Column("payload_hash", sa.CHAR(64), nullable=False),
    sa.Column("state", sa.String(32), nullable=False, server_default="claimed"),
    sa.Column("lease_expires_at", timestamp_type, nullable=False),
    sa.Column("started_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("ended_at", timestamp_type),
    sa.ForeignKeyConstraint(
        [
            "effect_id", "configuration_id", "configuration_version", "destination_id",
            "mapping_version", "spreadsheet_id", "worksheet_id", "payload_hash",
        ],
        [
            "external_effect.effect_id",
            "external_effect.configuration_id",
            "external_effect.configuration_version",
            "external_effect.destination_id",
            "external_effect.mapping_version",
            "external_effect.spreadsheet_id",
            "external_effect.worksheet_id",
            "external_effect.payload_hash",
        ],
        ondelete="RESTRICT", name="fk_external_effect_attempt_frozen_binding",
    ),
    sa.UniqueConstraint("effect_id", "attempt_no", name="uq_external_effect_attempt_number"),
    sa.UniqueConstraint(
        "effect_id", "attempt_no", "attempt_token", "lease_expires_at",
        name="uq_external_effect_attempt_current_grant",
    ),
    sa.UniqueConstraint("effect_id", "id", "attempt_token", name="uq_external_effect_attempt_token_fence"),
    sa.UniqueConstraint("attempt_token", name="uq_external_effect_attempt_token"),
    sa.CheckConstraint("attempt_no > 0", name="attempt_number"),
    sa.CheckConstraint("payload_hash ~ '^[a-f0-9]{64}$'", name="payload_hash_sha256"),
    sa.CheckConstraint(
        "btrim(spreadsheet_id) <> '' AND btrim(worksheet_id) <> ''",
        name="target_identity",
    ),
    sa.CheckConstraint(
        "state IN ('claimed', 'succeeded', 'failed_retryable', "
        "'failed_permanent', 'ambiguous', 'stale')",
        name="state",
    ),
    sa.CheckConstraint("lease_expires_at > started_at", name="lease_window"),
    sa.CheckConstraint(
        "(state = 'claimed' AND ended_at IS NULL) OR "
        "(state <> 'claimed' AND ended_at IS NOT NULL AND ended_at >= started_at)",
        name="completion",
    ),
)

external_effect.append_constraint(sa.ForeignKeyConstraint(
    [
        "effect_id", "current_attempt_no", "current_attempt_token",
        "lease_expires_at",
    ],
    [
        "external_effect_attempt.effect_id",
        "external_effect_attempt.attempt_no",
        "external_effect_attempt.attempt_token",
        "external_effect_attempt.lease_expires_at",
    ],
    ondelete="RESTRICT",
    name="fk_external_effect_current_attempt_grant",
    deferrable=True,
    initially="DEFERRED",
    use_alter=True,
))

external_effect_result = sa.Table(
    "external_effect_result", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("effect_id", sa.CHAR(64), nullable=False),
    sa.Column("attempt_id", uuid_type, nullable=False),
    sa.Column("attempt_token", uuid_type, nullable=False),
    sa.Column("outcome", sa.String(32), nullable=False),
    sa.Column("failure_category", sa.String(32)),
    sa.Column("retry_disposition", sa.String(32), nullable=False),
    sa.Column("remote_invoice_id", uuid_type),
    sa.Column("remote_revision_id", uuid_type),
    sa.Column("remote_effect_id", sa.CHAR(64)),
    sa.Column("remote_payload_hash", sa.CHAR(64)),
    sa.Column(
        "safe_detail", postgresql.JSONB(astext_type=sa.Text()),
        nullable=False, server_default=sa.text("'{}'::jsonb"),
    ),
    sa.Column("recorded_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["effect_id", "attempt_id", "attempt_token"],
        [
            "external_effect_attempt.effect_id",
            "external_effect_attempt.id",
            "external_effect_attempt.attempt_token",
        ],
        ondelete="RESTRICT", name="fk_external_effect_result_attempt_token_fence",
    ),
    sa.UniqueConstraint("effect_id", "attempt_id", name="uq_external_effect_result_attempt"),
    sa.CheckConstraint(
        "outcome IN ('succeeded', 'failed_retryable', 'failed_permanent', 'ambiguous', 'stale')",
        name="outcome",
    ),
    sa.CheckConstraint(
        "failure_category IS NULL OR failure_category IN "
        "('TRANSIENT', 'AUTHENTICATION', 'PERMISSION', 'MAPPING', "
        "'REMOTE_CONFLICT', 'AMBIGUOUS')",
        name="failure_category",
    ),
    sa.CheckConstraint(
        "retry_disposition IN ('none', 'retry', 'reconcile', 'operator_action', 'stale')",
        name="retry_disposition",
    ),
    sa.CheckConstraint(
        "(outcome = 'succeeded' AND failure_category IS NULL "
        "AND retry_disposition = 'none') OR "
        "(outcome = 'stale' AND retry_disposition = 'stale') OR "
        "(outcome NOT IN ('succeeded', 'stale') AND failure_category IS NOT NULL)",
        name="result_shape",
    ),
    sa.CheckConstraint(
        "remote_effect_id IS NULL OR remote_effect_id ~ '^[a-f0-9]{64}$'",
        name="remote_effect_id_sha256",
    ),
    sa.CheckConstraint(
        "remote_payload_hash IS NULL OR remote_payload_hash ~ '^[a-f0-9]{64}$'",
        name="remote_payload_hash_sha256",
    ),
    sa.CheckConstraint("jsonb_typeof(safe_detail) = 'object'", name="safe_detail"),
)

effect_reconciliation = sa.Table(
    "effect_reconciliation", metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("effect_id", sa.CHAR(64), nullable=False),
    sa.Column("intent", sa.String(32), nullable=False),
    sa.Column("request_id", uuid_type, nullable=False),
    sa.Column("state", sa.String(32), nullable=False, server_default="pending"),
    sa.Column("read_count", sa.SmallInteger(), nullable=False, server_default="0"),
    sa.Column("claim_token", uuid_type),
    sa.Column("lease_expires_at", timestamp_type),
    sa.Column("next_read_at", timestamp_type),
    sa.Column("remote_invoice_id", uuid_type),
    sa.Column("remote_revision_id", uuid_type),
    sa.Column("remote_effect_id", sa.CHAR(64)),
    sa.Column("remote_payload_hash", sa.CHAR(64)),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("completed_at", timestamp_type),
    sa.ForeignKeyConstraint(
        ["effect_id"], ["external_effect.effect_id"],
        ondelete="RESTRICT", name="fk_effect_reconciliation_effect",
    ),
    sa.UniqueConstraint(
        "effect_id", "intent", "request_id",
        name="uq_effect_reconciliation_typed_request",
    ),
    sa.UniqueConstraint("claim_token", name="uq_effect_reconciliation_claim_token"),
    sa.CheckConstraint(
        "intent IN ('ambiguous_reconcile', 'conflict_recheck')",
        name="intent",
    ),
    sa.CheckConstraint(
        "state IN ('pending', 'claimed', 'matched', 'conflict', 'unknown', 'failed')",
        name="state",
    ),
    sa.CheckConstraint(
        "read_count >= 0 AND ((intent = 'ambiguous_reconcile' AND read_count <= 6) "
        "OR (intent = 'conflict_recheck' AND read_count <= 1))",
        name="read_budget",
    ),
    sa.CheckConstraint(
        "(claim_token IS NULL AND lease_expires_at IS NULL) OR "
        "(claim_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
        name="claim_lease",
    ),
    sa.CheckConstraint(
        "(state IN ('pending', 'claimed') AND completed_at IS NULL) OR "
        "(state NOT IN ('pending', 'claimed') AND completed_at IS NOT NULL)",
        name="completion",
    ),
    sa.CheckConstraint(
        "remote_effect_id IS NULL OR remote_effect_id ~ '^[a-f0-9]{64}$'",
        name="remote_effect_id_sha256",
    ),
    sa.CheckConstraint(
        "remote_payload_hash IS NULL OR remote_payload_hash ~ '^[a-f0-9]{64}$'",
        name="remote_payload_hash_sha256",
    ),
)


sa.Index(
    "uq_sheets_verification_active_version",
    sheets_verification.c.configuration_id,
    sheets_verification.c.configuration_version,
    unique=True,
    postgresql_where=sheets_verification.c.state.in_((
        "live_verification_pending", "claimed",
    )),
)
sa.Index(
    "ix_sheets_verification_due",
    sheets_verification.c.state,
    sheets_verification.c.lease_expires_at,
    sheets_verification.c.created_at,
    sheets_verification.c.id,
    postgresql_where=sheets_verification.c.state.in_((
        "live_verification_pending", "claimed",
    )),
)
sa.Index(
    "uq_external_effect_destination_remote_risk",
    external_effect.c.destination_id,
    unique=True,
    postgresql_where=external_effect.c.state.in_((
        "claimed", "ambiguous", "reconciling", "conflict",
    )),
)
sa.Index(
    "ix_external_effect_dispatch_due",
    external_effect.c.state,
    external_effect.c.next_attempt_at,
    external_effect.c.created_at,
    external_effect.c.effect_id,
    postgresql_where=external_effect.c.state.in_(("intended", "retry_wait")),
)
sa.Index(
    "ix_external_effect_invoice_history",
    external_effect.c.invoice_id,
    external_effect.c.created_at,
    external_effect.c.effect_id,
)
sa.Index(
    "uq_effect_reconciliation_active_effect",
    effect_reconciliation.c.effect_id,
    unique=True,
    postgresql_where=effect_reconciliation.c.state.in_(("pending", "claimed")),
)
sa.Index(
    "ix_effect_reconciliation_due",
    effect_reconciliation.c.state,
    effect_reconciliation.c.next_read_at,
    effect_reconciliation.c.created_at,
    effect_reconciliation.c.id,
    postgresql_where=effect_reconciliation.c.state.in_(("pending", "claimed")),
)
