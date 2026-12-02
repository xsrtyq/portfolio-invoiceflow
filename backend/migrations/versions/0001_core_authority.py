"""Create the core InvoiceFlow authority records.

Revision ID: 0001_core_authority
Revises:
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from app.persistence.models.core import metadata
from app.persistence.models import review as _review  # noqa: F401


revision = "0001_core_authority"
down_revision = None
branch_labels = None
depends_on = None

_TABLE_NAMES = (
    "workspace",
    "operator_account",
    "session",
    "login_attempt",
    "command_receipt",
    "invoice",
    "document_asset",
    "extraction_revision",
    "field_evidence",
    "validation_finding",
    "duplicate_disposition",
    "audit_event",
)


def _revision_tables() -> list[sa.Table]:
    # Keep this revision isolated from tables registered by future model modules.
    return [metadata.tables[name] for name in _TABLE_NAMES]


def _create_review_decision() -> None:
    # Revision 0005 changes the live model. Keep this revision's historical DDL.
    op.create_table(
        "review_decision",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.Column("actor_origin", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.Uuid()),
        sa.Column("reason", sa.String(1000)),
        sa.Column("policy_reference", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_decision")),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["operator_account.id"], ondelete="RESTRICT",
            name=op.f("fk_review_decision_actor_id_operator_account"),
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id", "revision_id"], ["extraction_revision.invoice_id", "extraction_revision.id"],
            ondelete="RESTRICT", name="fk_review_decision_revision_owner",
        ),
        sa.UniqueConstraint("invoice_id", "revision_id", "decision", name="uq_review_decision_invoice_revision_kind"),
        sa.CheckConstraint(
            "decision IN ('approved_auto', 'approved_manual', 'rejected', 'duplicate_confirmed', 'marked_distinct')",
            name=op.f("ck_review_decision_decision"),
        ),
        sa.CheckConstraint("actor_origin IN ('system', 'operator')", name=op.f("ck_review_decision_actor_origin")),
        sa.CheckConstraint(
            "(actor_origin = 'system' AND actor_id IS NULL AND policy_reference IS NOT NULL) "
            "OR (actor_origin = 'operator' AND actor_id IS NOT NULL)",
            name=op.f("ck_review_decision_actor_shape"),
        ),
    )


def upgrade() -> None:
    metadata.create_all(
        bind=op.get_bind(),
        tables=_revision_tables(),
        checkfirst=False,
    )
    _create_review_decision()
    op.execute(
        """
        CREATE FUNCTION enforce_invoice_approved_revision_decision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        BEGIN
            IF NEW.approved_revision_id IS NOT NULL
               AND NOT EXISTS (
                    SELECT 1
                    FROM review_decision AS decision
                    WHERE decision.invoice_id = NEW.id
                      AND decision.revision_id = NEW.approved_revision_id
                      AND decision.accepted IS TRUE
                      AND decision.decision IN ('approved_auto', 'approved_manual')
               )
            THEN
                RAISE EXCEPTION
                    'approved revision requires a matching accepted approval decision'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_invoice_approved_revision_decision';
            END IF;
            RETURN NEW;
        END
        $function$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER ck_invoice_approved_revision_decision
        AFTER INSERT OR UPDATE OF approved_revision_id ON invoice
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION enforce_invoice_approved_revision_decision()
        """
    )
    op.execute(
        """
        CREATE FUNCTION enforce_extraction_revision_append_only()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        BEGIN
            RAISE EXCEPTION 'extraction revisions are append-only'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ck_extraction_revision_append_only';
        END
        $function$
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_extraction_revision_append_only
        BEFORE UPDATE ON extraction_revision
        FOR EACH ROW
        EXECUTE FUNCTION enforce_extraction_revision_append_only()
        """
    )
    op.execute(
        """
        CREATE FUNCTION enforce_review_decision_append_only()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                RAISE EXCEPTION 'review decisions are append-only'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_review_decision_append_only';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM invoice
                WHERE id = OLD.invoice_id
                  AND approved_revision_id = OLD.revision_id
            )
            THEN
                RAISE EXCEPTION
                    'an accepted approval decision is still referenced'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_review_decision_approved_reference';
            END IF;
            RETURN OLD;
        END
        $function$
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_review_decision_append_only
        BEFORE UPDATE OR DELETE ON review_decision
        FOR EACH ROW
        EXECUTE FUNCTION enforce_review_decision_append_only()
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS ck_review_decision_append_only "
        "ON review_decision"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS enforce_review_decision_append_only()"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS ck_extraction_revision_append_only "
        "ON extraction_revision"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS enforce_extraction_revision_append_only()"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS ck_invoice_approved_revision_decision ON invoice"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS enforce_invoice_approved_revision_decision()"
    )
    op.drop_table("review_decision")
    metadata.drop_all(
        bind=op.get_bind(),
        tables=_revision_tables(),
        checkfirst=True,
    )
