"""Preserve immutable audit identifiers when local invoice data is erased."""

from alembic import op


revision = "0007_audit_history_refs"
down_revision = "0005_review_approval_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION validate_new_audit_event_links()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.run_id IS NOT NULL THEN
                PERFORM 1 FROM processing_run WHERE id = NEW.run_id FOR KEY SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'audit processing run does not exist'
                        USING ERRCODE = '23503', CONSTRAINT = 'fk_audit_event_run';
                END IF;
            END IF;
            IF NEW.effect_id IS NOT NULL THEN
                PERFORM 1 FROM external_effect WHERE effect_id = NEW.effect_id FOR KEY SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'audit external effect does not exist'
                        USING ERRCODE = '23503', CONSTRAINT = 'fk_audit_event_effect';
                END IF;
            END IF;
            RETURN NULL;
        END $function$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER ck_new_audit_event_links
        AFTER INSERT ON audit_event
        NOT DEFERRABLE
        FOR EACH ROW EXECUTE FUNCTION validate_new_audit_event_links()
    """)
    # The retention trigger still prevents changing either recorded identifier.
    op.drop_constraint("fk_audit_event_effect", "audit_event", type_="foreignkey")
    op.drop_constraint("fk_audit_event_run", "audit_event", type_="foreignkey")


def downgrade() -> None:
    op.execute("""
        DO $block$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM audit_event AS event
                LEFT JOIN processing_run AS run ON run.id = event.run_id
                LEFT JOIN external_effect AS effect ON effect.effect_id = event.effect_id
                WHERE (event.run_id IS NOT NULL AND run.id IS NULL)
                   OR (event.effect_id IS NOT NULL AND effect.effect_id IS NULL)
            ) THEN
                RAISE EXCEPTION 'erased invoice history prevents restoring live audit foreign keys';
            END IF;
        END $block$
    """)
    op.create_foreign_key(
        "fk_audit_event_run", "audit_event", "processing_run",
        ["run_id"], ["id"], ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_audit_event_effect", "audit_event", "external_effect",
        ["effect_id"], ["effect_id"], ondelete="RESTRICT",
    )
    op.execute("DROP TRIGGER ck_new_audit_event_links ON audit_event")
    op.execute("DROP FUNCTION validate_new_audit_event_links()")
