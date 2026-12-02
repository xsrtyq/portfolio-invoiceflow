"""SQLAlchemy Core definitions for durable processing authority."""

from __future__ import annotations

import sqlalchemy as sa

from app.persistence.models.core import (
    metadata,
    timestamp_type,
    uuid_type,
)


processing_intent = sa.Table(
    "processing_intent",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("intent_kind", sa.String(16), nullable=False),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["invoice_id"],
        ["invoice.id"],
        ondelete="RESTRICT",
        name="fk_processing_intent_invoice",
    ),
    sa.UniqueConstraint("invoice_id", "id", name="uq_processing_intent_invoice_id"),
    sa.CheckConstraint(
        "intent_kind IN ('initial', 'reprocess')",
        name="intent_kind",
    ),
)

processing_run = sa.Table(
    "processing_run",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("processing_intent_id", uuid_type, nullable=False),
    sa.Column("state", sa.String(32), nullable=False, server_default="pending"),
    sa.Column("current_attempt_no", sa.Integer()),
    sa.Column("current_attempt_token", uuid_type),
    sa.Column("lease_expires_at", timestamp_type),
    sa.Column("attempt_deadline_at", timestamp_type),
    sa.Column("next_attempt_at", timestamp_type),
    sa.Column("finished_at", timestamp_type),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.ForeignKeyConstraint(
        ["invoice_id", "processing_intent_id"],
        ["processing_intent.invoice_id", "processing_intent.id"],
        ondelete="RESTRICT",
        name="fk_processing_run_same_invoice_intent",
    ),
    sa.UniqueConstraint("processing_intent_id", name="uq_processing_run_intent"),
    sa.UniqueConstraint("invoice_id", "id", name="uq_processing_run_invoice_id"),
    sa.UniqueConstraint(
        "invoice_id",
        "processing_intent_id",
        "id",
        name="uq_processing_run_owner_id",
    ),
    sa.CheckConstraint(
        "state IN ('pending', 'claimed', 'retry_wait', 'succeeded', "
        "'failed_permanent', 'stale', 'cancelled')",
        name="state",
    ),
    sa.CheckConstraint(
        "current_attempt_no IS NULL OR current_attempt_no > 0",
        name="attempt_no",
    ),
    sa.CheckConstraint(
        "(state = 'claimed' AND current_attempt_no IS NOT NULL "
        "AND current_attempt_no > 0 "
        "AND current_attempt_token IS NOT NULL "
        "AND lease_expires_at IS NOT NULL "
        "AND attempt_deadline_at IS NOT NULL) "
        "OR (state <> 'claimed' AND current_attempt_token IS NULL "
        "AND lease_expires_at IS NULL AND attempt_deadline_at IS NULL)",
        name="claim_shape",
    ),
    sa.CheckConstraint(
        "(state = 'retry_wait') = (next_attempt_at IS NOT NULL)",
        name="retry_due_shape",
    ),
    sa.CheckConstraint(
        "(state IN ('succeeded', 'failed_permanent', 'stale', 'cancelled')) "
        "= (finished_at IS NOT NULL)",
        name="terminal_shape",
    ),
    sa.CheckConstraint(
        "finished_at IS NULL OR finished_at >= created_at",
        name="finished_chronology",
    ),
    sa.CheckConstraint("updated_at >= created_at", name="updated_chronology"),
)

processing_attempt = sa.Table(
    "processing_attempt",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("processing_intent_id", uuid_type, nullable=False),
    sa.Column("processing_run_id", uuid_type, nullable=False),
    sa.Column("attempt_no", sa.Integer(), nullable=False),
    sa.Column("attempt_token", uuid_type, nullable=False),
    sa.Column("state", sa.String(32), nullable=False, server_default="claimed"),
    sa.Column("claimed_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("lease_expires_at", timestamp_type, nullable=False),
    sa.Column("attempt_deadline_at", timestamp_type, nullable=False),
    sa.Column("finished_at", timestamp_type),
    sa.ForeignKeyConstraint(
        ["invoice_id", "processing_intent_id", "processing_run_id"],
        [
            "processing_run.invoice_id",
            "processing_run.processing_intent_id",
            "processing_run.id",
        ],
        ondelete="RESTRICT",
        name="fk_processing_attempt_same_invoice_run",
    ),
    sa.UniqueConstraint(
        "processing_intent_id",
        "attempt_no",
        name="uq_processing_attempt_intent_no",
    ),
    sa.UniqueConstraint("attempt_token", name="uq_processing_attempt_token"),
    sa.UniqueConstraint(
        "invoice_id",
        "processing_intent_id",
        "processing_run_id",
        "attempt_no",
        name="uq_processing_attempt_current_number",
    ),
    sa.UniqueConstraint(
        "invoice_id",
        "processing_intent_id",
        "processing_run_id",
        "attempt_no",
        "attempt_token",
        name="uq_processing_attempt_current_identity",
    ),
    sa.CheckConstraint("attempt_no > 0", name="attempt_no"),
    sa.CheckConstraint(
        "state IN ('claimed', 'retry_wait', 'succeeded', 'failed_permanent', "
        "'stale', 'cancelled')",
        name="state",
    ),
    sa.CheckConstraint(
        "(state = 'claimed') = (finished_at IS NULL)",
        name="state_finished_shape",
    ),
    sa.CheckConstraint("lease_expires_at > claimed_at", name="lease_chronology"),
    sa.CheckConstraint(
        "attempt_deadline_at > claimed_at",
        name="deadline_chronology",
    ),
    sa.CheckConstraint(
        "finished_at IS NULL OR finished_at >= claimed_at",
        name="finished_chronology",
    ),
)

processing_run.append_constraint(sa.ForeignKeyConstraint(
    [
        "invoice_id",
        "processing_intent_id",
        "id",
        "current_attempt_no",
    ],
    [
        "processing_attempt.invoice_id",
        "processing_attempt.processing_intent_id",
        "processing_attempt.processing_run_id",
        "processing_attempt.attempt_no",
    ],
    ondelete="RESTRICT",
    name="fk_processing_run_current_attempt_number",
    deferrable=True,
    initially="DEFERRED",
    use_alter=True,
))

processing_run.append_constraint(sa.ForeignKeyConstraint(
    [
        "invoice_id",
        "processing_intent_id",
        "id",
        "current_attempt_no",
        "current_attempt_token",
    ],
    [
        "processing_attempt.invoice_id",
        "processing_attempt.processing_intent_id",
        "processing_attempt.processing_run_id",
        "processing_attempt.attempt_no",
        "processing_attempt.attempt_token",
    ],
    ondelete="RESTRICT",
    name="fk_processing_run_current_attempt",
    deferrable=True,
    initially="DEFERRED",
    use_alter=True,
))

queue_publication = sa.Table(
    "queue_publication",
    metadata,
    sa.Column("id", uuid_type, primary_key=True),
    sa.Column("invoice_id", uuid_type, nullable=False),
    sa.Column("processing_intent_id", uuid_type, nullable=False),
    sa.Column("publication_sequence", sa.Integer(), nullable=False),
    sa.Column("publication_token", uuid_type, nullable=False),
    # NULL identifies a legacy reservation whose generation was not recorded.
    sa.Column("reserved_attempt_no", sa.Integer()),
    sa.Column("state", sa.String(16), nullable=False, server_default="reserved"),
    sa.Column("created_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("published_at", timestamp_type),
    sa.Column("completed_at", timestamp_type),
    sa.ForeignKeyConstraint(
        ["invoice_id", "processing_intent_id"],
        ["processing_intent.invoice_id", "processing_intent.id"],
        ondelete="RESTRICT",
        name="fk_queue_publication_same_invoice_intent",
    ),
    sa.UniqueConstraint(
        "processing_intent_id",
        "publication_sequence",
        name="uq_queue_publication_intent_sequence",
    ),
    sa.UniqueConstraint("publication_token", name="uq_queue_publication_token"),
    sa.CheckConstraint("publication_sequence > 0", name="publication_sequence"),
    sa.CheckConstraint(
        "state IN ('reserved', 'published', 'failed')",
        name="state",
    ),
    sa.CheckConstraint(
        "(state = 'reserved' AND published_at IS NULL AND completed_at IS NULL) "
        "OR (state = 'published' AND published_at IS NOT NULL "
        "AND completed_at IS NOT NULL) "
        "OR (state = 'failed' AND published_at IS NULL "
        "AND completed_at IS NOT NULL)",
        name="state_timestamp_shape",
    ),
    sa.CheckConstraint(
        "published_at IS NULL OR published_at >= created_at",
        name="published_chronology",
    ),
    sa.CheckConstraint(
        "completed_at IS NULL OR completed_at >= created_at",
        name="completed_chronology",
    ),
)

worker_heartbeat = sa.Table(
    "worker_heartbeat",
    metadata,
    sa.Column("worker_id", uuid_type, primary_key=True),
    sa.Column("worker_role", sa.String(64), nullable=False),
    sa.Column("started_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("last_seen_at", timestamp_type, nullable=False, server_default=sa.func.now()),
    sa.Column("lease_expires_at", timestamp_type, nullable=False),
    sa.CheckConstraint("char_length(worker_role) > 0", name="worker_role"),
    sa.CheckConstraint("last_seen_at >= started_at", name="seen_chronology"),
    sa.CheckConstraint("lease_expires_at > last_seen_at", name="lease_chronology"),
)

sa.Index(
    "uq_processing_intent_initial_invoice",
    processing_intent.c.invoice_id,
    unique=True,
    postgresql_where=processing_intent.c.intent_kind == "initial",
)
sa.Index(
    "ix_processing_run_due",
    processing_run.c.state,
    processing_run.c.next_attempt_at,
    processing_run.c.created_at,
    processing_run.c.id,
    postgresql_where=processing_run.c.state.in_(("pending", "retry_wait")),
)
sa.Index(
    "ix_processing_run_claimed_lease",
    processing_run.c.lease_expires_at,
    processing_run.c.id,
    postgresql_where=processing_run.c.state == "claimed",
)
sa.Index(
    "ix_processing_attempt_intent_chronology",
    processing_attempt.c.processing_intent_id,
    processing_attempt.c.claimed_at,
    processing_attempt.c.attempt_no,
)
sa.Index(
    "ix_queue_publication_recovery",
    queue_publication.c.state,
    queue_publication.c.created_at,
    queue_publication.c.id,
    postgresql_where=queue_publication.c.state.in_(("reserved", "failed")),
)
sa.Index(
    "ix_queue_publication_intent_chronology",
    queue_publication.c.processing_intent_id,
    queue_publication.c.created_at,
    queue_publication.c.publication_sequence,
)
sa.Index(
    "ix_worker_heartbeat_expiry",
    worker_heartbeat.c.lease_expires_at,
    worker_heartbeat.c.worker_id,
)
