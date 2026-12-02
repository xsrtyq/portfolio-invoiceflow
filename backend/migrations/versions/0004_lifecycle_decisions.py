"""Add a separate authority for prompted invoice rejection and reopen decisions.

Revision ID: 0004_lifecycle_decisions
Revises: 0003_dispatch_generation
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0004_lifecycle_decisions"
down_revision = "0003_dispatch_generation"
branch_labels = None
depends_on = None

_TABLE = "invoice_lifecycle_decision"
_APPEND_ONLY = "ck_invoice_lifecycle_decision_append_only"
_APPEND_ONLY_FUNCTION = "enforce_invoice_lifecycle_decision_append_only"


def upgrade() -> None:
    connection = op.get_bind()
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    quoted_schema = connection.dialect.identifier_preparer.quote_schema(schema)
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid()),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("resulting_state_version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invoice_lifecycle_decision")),
        sa.ForeignKeyConstraint(
            ["invoice_id", "workspace_id"], [f"{schema}.invoice.id", f"{schema}.invoice.workspace_id"],
            ondelete="RESTRICT", name="fk_lifecycle_decision_invoice_owner",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "actor_id"], [f"{schema}.operator_account.workspace_id", f"{schema}.operator_account.id"],
            ondelete="RESTRICT", name="fk_lifecycle_decision_actor_owner",
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id", "revision_id"], [f"{schema}.extraction_revision.invoice_id", f"{schema}.extraction_revision.id"],
            ondelete="RESTRICT", name="fk_lifecycle_decision_revision_owner",
        ),
        sa.UniqueConstraint("invoice_id", "resulting_state_version", name="uq_lifecycle_decision_invoice_version"),
        sa.CheckConstraint("decision IN ('reject', 'reopen')", name=op.f("ck_invoice_lifecycle_decision_decision")),
        sa.CheckConstraint("reason ~ '[^[:space:]]'", name=op.f("ck_invoice_lifecycle_decision_reason")),
        sa.CheckConstraint("resulting_state_version > 0", name=op.f("ck_invoice_lifecycle_decision_resulting_state_version")),
        schema=schema,
    )
    connection.exec_driver_sql(f"""
        CREATE FUNCTION {quoted_schema}.{_APPEND_ONLY_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog
        AS $function$
        BEGIN
            IF TG_OP = 'DELETE' AND EXISTS (
                SELECT 1
                FROM {quoted_schema}.invoice AS invoice
                JOIN {quoted_schema}.deletion_intent AS intent
                  ON intent.invoice_id = invoice.id AND intent.workspace_id = invoice.workspace_id
                WHERE invoice.id = OLD.invoice_id AND invoice.workspace_id = OLD.workspace_id
                  AND invoice.lifecycle = 'deletion_pending' AND intent.state = 'claimed'
            ) THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'invoice lifecycle decisions are append-only'
                USING ERRCODE = '23514', CONSTRAINT = '{_APPEND_ONLY}';
        END
        $function$
    """)
    connection.exec_driver_sql(f"""
        CREATE TRIGGER {_APPEND_ONLY}
        BEFORE UPDATE OR DELETE ON {quoted_schema}.{_TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {quoted_schema}.{_APPEND_ONLY_FUNCTION}()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    quoted_schema = connection.dialect.identifier_preparer.quote_schema(schema)
    connection.exec_driver_sql(f"LOCK TABLE {quoted_schema}.{_TABLE} IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql(f"SELECT EXISTS (SELECT FROM {quoted_schema}.{_TABLE})").scalar_one():
        raise RuntimeError(f"{revision}: downgrade would remove retained lifecycle decisions")
    op.drop_table(_TABLE, schema=schema)
    connection.exec_driver_sql(f"DROP FUNCTION {quoted_schema}.{_APPEND_ONLY_FUNCTION}()")
