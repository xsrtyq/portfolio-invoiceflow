"""Allow new manual approvals of one revision in different invoice contexts.

Revision ID: 0005_review_approval_context
Revises: 0004_lifecycle_decisions
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0005_review_approval_context"
down_revision = "0004_lifecycle_decisions"
branch_labels = None
depends_on = None

_TABLE = "review_decision"
_LEGACY_KEY = "uq_review_decision_invoice_revision_kind"
_CONTEXT_KEY = "uq_review_decision_approval_context"
_CONTEXT_COLUMN = "approval_context_version"
_CONTEXT_CHECK = "ck_review_decision_approval_context_version"
_KEY_COLUMNS = ("invoice_id", "revision_id", "decision")


def upgrade() -> None:
    connection = op.get_bind()
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    op.add_column(
        _TABLE, sa.Column(_CONTEXT_COLUMN, sa.BigInteger(), nullable=False, server_default="0"), schema=schema,
    )
    op.create_check_constraint(
        op.f(_CONTEXT_CHECK), _TABLE,
        "approval_context_version >= 0 AND (approval_context_version = 0 OR decision = 'approved_manual')",
        schema=schema,
    )
    op.drop_constraint(_LEGACY_KEY, _TABLE, type_="unique", schema=schema)
    op.create_unique_constraint(_CONTEXT_KEY, _TABLE, [*_KEY_COLUMNS, _CONTEXT_COLUMN], schema=schema)


def downgrade() -> None:
    connection = op.get_bind()
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    quoted_schema = connection.dialect.identifier_preparer.quote_schema(schema)
    connection.exec_driver_sql(f"LOCK TABLE {quoted_schema}.{_TABLE} IN ACCESS EXCLUSIVE MODE")
    recorded = connection.exec_driver_sql(f"""
        SELECT EXISTS (SELECT 1 FROM {quoted_schema}.{_TABLE} WHERE {_CONTEXT_COLUMN} <> 0)
    """).scalar_one()
    if recorded:
        raise RuntimeError(f"{revision}: cannot discard recorded approval contexts")
    op.drop_constraint(_CONTEXT_KEY, _TABLE, type_="unique", schema=schema)
    op.create_unique_constraint(_LEGACY_KEY, _TABLE, list(_KEY_COLUMNS), schema=schema)
    op.drop_constraint(op.f(_CONTEXT_CHECK), _TABLE, type_="check", schema=schema)
    op.drop_column(_TABLE, _CONTEXT_COLUMN, schema=schema)
