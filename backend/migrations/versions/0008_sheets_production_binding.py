"""Add deployment proof for successful production Sheets verification."""

from alembic import op
import sqlalchemy as sa

revision = "0008_sheets_production_binding"
down_revision = "0007_audit_history_refs"
branch_labels = None
depends_on = None

_TABLE = "sheets_verification_production_binding"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        _TABLE,
        sa.Column("verification_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("binding_digest", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("verification_id", name="pk_sheets_verification_production_binding"),
        sa.ForeignKeyConstraint(
            ["verification_id"], ["sheets_verification.id"], ondelete="RESTRICT",
            name="fk_sheets_verification_production_binding_verification",
        ),
        sa.CheckConstraint(
            "binding_digest ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_sheets_verification_production_binding_binding_digest"),
        ),
    )


def downgrade() -> None:
    # Hold the write lock across the proof-preservation check and DDL.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $block$
        BEGIN
            IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
                RAISE EXCEPTION 'production Sheets binding evidence exists';
            END IF;
        END $block$
    """)
    op.drop_table(_TABLE)
