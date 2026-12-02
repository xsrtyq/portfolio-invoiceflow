"""Add asynchronous processing, effects, CSV, and deletion authority records.

Revision ID: 0002_async_effects_deletion
Revises: 0001_core_authority
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from app.persistence.models.core import metadata, uuid_type


revision = "0002_async_effects_deletion"
down_revision = "0001_core_authority"
branch_labels = None
depends_on = None

_TABLE_NAMES = (
    "processing_intent",
    "processing_run",
    "processing_attempt",
    "queue_publication",
    "worker_heartbeat",
    "integration_configuration",
    "integration_configuration_version",
    "sheets_verification",
    "sheets_destination",
    "external_effect",
    "external_effect_attempt",
    "external_effect_result",
    "effect_reconciliation",
    "csv_snapshot",
    "csv_snapshot_membership",
    "csv_protected_artifact",
    "csv_snapshot_lease",
    "deletion_intent",
    "deletion_artifact_target",
    "deletion_tombstone",
)


def _revision_tables() -> list[sa.Table]:
    # Import only while applying 0002: processing attaches a future FK to the
    # 0001 extraction_revision table, so importing it while Alembic discovers
    # revision modules would leak that FK into the historical 0001 DDL.
    from app.persistence.models import deletion as _deletion  # noqa: F401
    from app.persistence.models import effects as _effects  # noqa: F401
    from app.persistence.models import processing as _processing  # noqa: F401

    return [metadata.tables[name] for name in _TABLE_NAMES]


def _create_backstops() -> None:
    for statement in (
        """
        CREATE FUNCTION enforce_processing_attempt_sequence()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        DECLARE expected_attempt integer;
        BEGIN
            SELECT COALESCE(MAX(attempt_no), 0) + 1 INTO expected_attempt
            FROM processing_attempt
            WHERE processing_intent_id = NEW.processing_intent_id;
            IF NEW.attempt_no <> expected_attempt THEN
                RAISE EXCEPTION 'processing attempts must be sequential'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_processing_attempt_sequence';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_processing_attempt_sequence
        BEFORE INSERT ON processing_attempt
        FOR EACH ROW EXECUTE FUNCTION enforce_processing_attempt_sequence()
        """,
        """
        CREATE FUNCTION enforce_processing_run_fence()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
               OR NEW.processing_intent_id IS DISTINCT FROM OLD.processing_intent_id THEN
                RAISE EXCEPTION 'processing run ownership and attempt fence are immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_processing_run_fence';
            END IF;
            IF NEW.current_attempt_no IS DISTINCT FROM OLD.current_attempt_no
               AND NOT (
                    (OLD.current_attempt_no IS NULL AND NEW.current_attempt_no = 1)
                    OR NEW.current_attempt_no = OLD.current_attempt_no + 1
               ) THEN
                RAISE EXCEPTION 'processing current attempt must advance by one'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_processing_run_attempt_advance';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_processing_run_fence
        BEFORE UPDATE ON processing_run
        FOR EACH ROW EXECUTE FUNCTION enforce_processing_run_fence()
        """,
        """
        CREATE FUNCTION enforce_effect_attempt_sequence()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        DECLARE expected_attempt integer;
        BEGIN
            SELECT COALESCE(MAX(attempt_no), 0) + 1 INTO expected_attempt
            FROM external_effect_attempt WHERE effect_id = NEW.effect_id;
            IF NEW.attempt_no <> expected_attempt THEN
                RAISE EXCEPTION 'effect attempts must be sequential'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_attempt_sequence';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_external_effect_attempt_sequence
        BEFORE INSERT ON external_effect_attempt
        FOR EACH ROW EXECUTE FUNCTION enforce_effect_attempt_sequence()
        """,
        """
        CREATE FUNCTION enforce_external_effect_binding()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.effect_id IS DISTINCT FROM OLD.effect_id
               OR NEW.effect_kind IS DISTINCT FROM OLD.effect_kind
               OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
               OR NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
               OR NEW.revision_id IS DISTINCT FROM OLD.revision_id
               OR NEW.configuration_id IS DISTINCT FROM OLD.configuration_id
               OR NEW.configuration_version IS DISTINCT FROM OLD.configuration_version
               OR NEW.destination_id IS DISTINCT FROM OLD.destination_id
               OR NEW.mapping_version IS DISTINCT FROM OLD.mapping_version
               OR NEW.spreadsheet_id IS DISTINCT FROM OLD.spreadsheet_id
               OR NEW.worksheet_id IS DISTINCT FROM OLD.worksheet_id
               OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'external effect binding is immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_binding_immutable';
            END IF;
            IF NEW.current_attempt_no <> OLD.current_attempt_no
               AND NEW.current_attempt_no <> OLD.current_attempt_no + 1 THEN
                RAISE EXCEPTION 'effect current attempt must advance by one'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_attempt_advance';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_external_effect_binding_immutable
        BEFORE UPDATE ON external_effect
        FOR EACH ROW EXECUTE FUNCTION enforce_external_effect_binding()
        """,
        """
        CREATE FUNCTION enforce_effect_reconciliation_identity()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.effect_id IS DISTINCT FROM OLD.effect_id
               OR NEW.intent IS DISTINCT FROM OLD.intent
               OR NEW.request_id IS DISTINCT FROM OLD.request_id
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'effect reconciliation identity is immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_effect_reconciliation_identity';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_effect_reconciliation_identity
        BEFORE UPDATE ON effect_reconciliation
        FOR EACH ROW EXECUTE FUNCTION enforce_effect_reconciliation_identity()
        """,
        """
        CREATE FUNCTION enforce_integration_configuration_version_append_only()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            RAISE EXCEPTION 'integration configuration versions are append-only'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ck_integration_configuration_version_append_only';
        END $function$
        """,
        """
        CREATE TRIGGER ck_integration_configuration_version_append_only
        BEFORE UPDATE OR DELETE ON integration_configuration_version
        FOR EACH ROW EXECUTE FUNCTION enforce_integration_configuration_version_append_only()
        """,
        """
        CREATE FUNCTION enforce_processing_attempt_transition()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF NOT EXISTS (
                    SELECT 1 FROM deletion_intent
                    WHERE invoice_id = OLD.invoice_id
                ) THEN
                    RAISE EXCEPTION 'processing attempts may be deleted only during invoice deletion'
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'ck_processing_attempt_deletion';
                END IF;
                RETURN OLD;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
               OR NEW.processing_intent_id IS DISTINCT FROM OLD.processing_intent_id
               OR NEW.processing_run_id IS DISTINCT FROM OLD.processing_run_id
               OR NEW.attempt_no IS DISTINCT FROM OLD.attempt_no
               OR NEW.attempt_token IS DISTINCT FROM OLD.attempt_token
               OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
               OR NEW.attempt_deadline_at IS DISTINCT FROM OLD.attempt_deadline_at THEN
                RAISE EXCEPTION 'processing attempt identity is immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_processing_attempt_identity';
            END IF;
            IF OLD.state = 'claimed' AND NEW.state = 'claimed'
               AND NEW.finished_at IS NULL THEN
                RETURN NEW;
            END IF;
            IF OLD.state = 'claimed' AND NEW.state <> 'claimed'
               AND NEW.finished_at IS NOT NULL THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'processing attempt transition is invalid'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ck_processing_attempt_transition';
        END $function$
        """,
        """
        CREATE TRIGGER ck_processing_attempt_transition
        BEFORE UPDATE OR DELETE ON processing_attempt
        FOR EACH ROW EXECUTE FUNCTION enforce_processing_attempt_transition()
        """,
        """
        CREATE FUNCTION enforce_external_effect_attempt_transition()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF NOT EXISTS (
                    SELECT 1
                    FROM external_effect AS effect
                    JOIN deletion_intent AS intent ON intent.invoice_id = effect.invoice_id
                    WHERE effect.effect_id = OLD.effect_id
                ) THEN
                    RAISE EXCEPTION 'effect attempts may be deleted only during invoice deletion'
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'ck_external_effect_attempt_deletion';
                END IF;
                RETURN OLD;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.effect_id IS DISTINCT FROM OLD.effect_id
               OR NEW.attempt_no IS DISTINCT FROM OLD.attempt_no
               OR NEW.attempt_token IS DISTINCT FROM OLD.attempt_token
               OR NEW.configuration_id IS DISTINCT FROM OLD.configuration_id
               OR NEW.configuration_version IS DISTINCT FROM OLD.configuration_version
               OR NEW.destination_id IS DISTINCT FROM OLD.destination_id
               OR NEW.mapping_version IS DISTINCT FROM OLD.mapping_version
               OR NEW.spreadsheet_id IS DISTINCT FROM OLD.spreadsheet_id
               OR NEW.worksheet_id IS DISTINCT FROM OLD.worksheet_id
               OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
               OR NEW.started_at IS DISTINCT FROM OLD.started_at THEN
                RAISE EXCEPTION 'effect attempt identity is immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_attempt_identity';
            END IF;
            IF OLD.state = 'claimed' AND NEW.state = 'claimed'
               AND NEW.ended_at IS NULL THEN
                RETURN NEW;
            END IF;
            IF OLD.state = 'claimed' AND NEW.state <> 'claimed'
               AND NEW.ended_at IS NOT NULL THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'effect attempt transition is invalid'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ck_external_effect_attempt_transition';
        END $function$
        """,
        """
        CREATE TRIGGER ck_external_effect_attempt_transition
        BEFORE UPDATE OR DELETE ON external_effect_attempt
        FOR EACH ROW EXECUTE FUNCTION enforce_external_effect_attempt_transition()
        """,
        """
        CREATE FUNCTION enforce_external_effect_result_insert()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.outcome <> 'stale' AND NOT EXISTS (
                SELECT 1 FROM external_effect
                WHERE effect_id = NEW.effect_id
                  AND current_attempt_token = NEW.attempt_token
                  AND current_attempt_no = (
                      SELECT attempt_no FROM external_effect_attempt
                      WHERE id = NEW.attempt_id
                  )
            ) THEN
                RAISE EXCEPTION 'non-stale effect result requires the current attempt token'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_result_current_attempt';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_external_effect_result_current_attempt
        BEFORE INSERT ON external_effect_result
        FOR EACH ROW EXECUTE FUNCTION enforce_external_effect_result_insert()
        """,
        """
        CREATE FUNCTION enforce_external_effect_result_retention()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                RAISE EXCEPTION 'external effect results are immutable'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_result_immutable';
            END IF;
            IF NOT EXISTS (
                SELECT 1
                FROM external_effect AS effect
                JOIN deletion_intent AS intent ON intent.invoice_id = effect.invoice_id
                WHERE effect.effect_id = OLD.effect_id
            ) THEN
                RAISE EXCEPTION 'effect results may be deleted only during invoice deletion'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_external_effect_result_deletion';
            END IF;
            RETURN OLD;
        END $function$
        """,
        """
        CREATE TRIGGER ck_external_effect_result_retention
        BEFORE UPDATE OR DELETE ON external_effect_result
        FOR EACH ROW EXECUTE FUNCTION enforce_external_effect_result_retention()
        """,
        """
        CREATE FUNCTION enforce_audit_event_retention()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'audit events are never deleted'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_audit_event_delete';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
               OR NEW.actor_id IS DISTINCT FROM OLD.actor_id
               OR NEW.actor_origin IS DISTINCT FROM OLD.actor_origin
               OR NEW.action IS DISTINCT FROM OLD.action
               OR NEW.result IS DISTINCT FROM OLD.result
               OR NEW.occurred_at IS DISTINCT FROM OLD.occurred_at
               OR NEW.run_id IS DISTINCT FROM OLD.run_id
               OR NEW.effect_id IS DISTINCT FROM OLD.effect_id
               OR NOT (
                   NEW.invoice_id IS NOT DISTINCT FROM OLD.invoice_id
                   OR (OLD.invoice_id IS NOT NULL AND NEW.invoice_id IS NULL)
               )
               OR NOT (
                   NEW.safe_detail IS NOT DISTINCT FROM OLD.safe_detail
                   OR NEW.safe_detail = '{}'::jsonb
               ) THEN
                RAISE EXCEPTION 'audit retention may only detach invoice and scrub detail'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_audit_event_retention';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_audit_event_retention
        BEFORE UPDATE OR DELETE ON audit_event
        FOR EACH ROW EXECUTE FUNCTION enforce_audit_event_retention()
        """,
        """
        CREATE FUNCTION enforce_csv_membership_cleanup()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM csv_protected_artifact
                WHERE csv_snapshot_id = OLD.csv_snapshot_id AND state <> 'absent'
            ) THEN
                RAISE EXCEPTION 'CSV membership requires confirmed artifact absence'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_csv_membership_artifact_absence';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM csv_protected_artifact
                WHERE csv_snapshot_id = OLD.csv_snapshot_id
            ) AND NOT EXISTS (
                SELECT 1 FROM csv_snapshot
                WHERE id = OLD.csv_snapshot_id
                  AND workspace_id = OLD.workspace_id
                  AND artifact_absence_confirmed_at IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'CSV membership requires never-created artifact absence proof'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_csv_membership_never_created_absence';
            END IF;
            IF EXISTS (
                SELECT 1 FROM csv_snapshot_membership
                WHERE csv_snapshot_id = OLD.csv_snapshot_id
                  AND workspace_id = OLD.workspace_id
            ) THEN
                RAISE EXCEPTION 'CSV membership must be cleared all-or-none'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_csv_membership_all_or_none';
            END IF;
            RETURN NULL;
        END $function$
        """,
        """
        CREATE CONSTRAINT TRIGGER ck_csv_membership_cleanup
        AFTER DELETE ON csv_snapshot_membership
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION enforce_csv_membership_cleanup()
        """,
        """
        CREATE FUNCTION enforce_deletion_target_owner()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF NEW.document_asset_id IS NOT NULL
               AND NOT EXISTS (
                    SELECT 1 FROM document_asset
                    WHERE id = NEW.document_asset_id
                      AND invoice_id = NEW.invoice_id
               ) THEN
                RAISE EXCEPTION 'document target must belong to deletion intent invoice'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_deletion_target_document_owner';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_deletion_target_owner
        BEFORE INSERT OR UPDATE ON deletion_artifact_target
        FOR EACH ROW EXECUTE FUNCTION enforce_deletion_target_owner()
        """,
        """
        CREATE FUNCTION enforce_deletion_target_absence()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF OLD.document_asset_id IS NOT NULL
               AND OLD.absence_confirmed_at IS NULL THEN
                RAISE EXCEPTION 'document target requires explicit absence confirmation'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_deletion_target_document_absence';
            END IF;
            IF OLD.csv_artifact_id IS NOT NULL
               AND (
                    OLD.absence_confirmed_at IS NULL
                    OR NOT EXISTS (
                        SELECT 1 FROM csv_protected_artifact
                        WHERE id = OLD.csv_artifact_id
                          AND csv_snapshot_id = OLD.csv_snapshot_id
                          AND state = 'absent'
                          AND absence_confirmed_at IS NOT NULL
                    )
               ) THEN
                RAISE EXCEPTION 'CSV target requires protected artifact absence confirmation'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_deletion_target_csv_absence';
            END IF;
            RETURN OLD;
        END $function$
        """,
        """
        CREATE TRIGGER ck_deletion_target_absence
        BEFORE DELETE ON deletion_artifact_target
        FOR EACH ROW EXECUTE FUNCTION enforce_deletion_target_absence()
        """,
        """
        CREATE FUNCTION enforce_deletion_tombstone_absence()
        RETURNS trigger LANGUAGE plpgsql AS $function$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM invoice
                WHERE id = NEW.invoice_id AND workspace_id = NEW.workspace_id
            ) THEN
                RAISE EXCEPTION 'tombstone requires invoice absence'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_deletion_tombstone_invoice_absence';
            END IF;
            IF EXISTS (
                SELECT 1 FROM document_asset
                WHERE invoice_id = NEW.invoice_id
            ) OR EXISTS (
                SELECT 1 FROM extraction_revision
                WHERE invoice_id = NEW.invoice_id
            ) OR EXISTS (
                SELECT 1 FROM csv_snapshot_membership
                WHERE invoice_id = NEW.invoice_id
                  AND workspace_id = NEW.workspace_id
            ) OR EXISTS (
                SELECT 1 FROM deletion_artifact_target
                WHERE invoice_id = NEW.invoice_id
                  AND workspace_id = NEW.workspace_id
            ) THEN
                RAISE EXCEPTION 'tombstone requires content and targets absent'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_deletion_tombstone_content_absence';
            END IF;
            RETURN NEW;
        END $function$
        """,
        """
        CREATE TRIGGER ck_deletion_tombstone_absence
        BEFORE INSERT ON deletion_tombstone
        FOR EACH ROW EXECUTE FUNCTION enforce_deletion_tombstone_absence()
        """,
    ):
        op.execute(statement)


def _drop_backstops() -> None:
    for trigger, table in (
        ("ck_deletion_tombstone_absence", "deletion_tombstone"),
        ("ck_deletion_target_absence", "deletion_artifact_target"),
        ("ck_deletion_target_owner", "deletion_artifact_target"),
        ("ck_csv_membership_cleanup", "csv_snapshot_membership"),
        ("ck_audit_event_retention", "audit_event"),
        ("ck_external_effect_result_retention", "external_effect_result"),
        ("ck_external_effect_result_current_attempt", "external_effect_result"),
        ("ck_external_effect_attempt_transition", "external_effect_attempt"),
        ("ck_processing_attempt_transition", "processing_attempt"),
        ("ck_integration_configuration_version_append_only", "integration_configuration_version"),
        ("ck_effect_reconciliation_identity", "effect_reconciliation"),
        ("ck_external_effect_binding_immutable", "external_effect"),
        ("ck_external_effect_attempt_sequence", "external_effect_attempt"),
        ("ck_processing_run_fence", "processing_run"),
        ("ck_processing_attempt_sequence", "processing_attempt"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {table}")
    for function in (
        "enforce_deletion_tombstone_absence()",
        "enforce_deletion_target_absence()",
        "enforce_deletion_target_owner()",
        "enforce_csv_membership_cleanup()",
        "enforce_audit_event_retention()",
        "enforce_external_effect_result_retention()",
        "enforce_external_effect_result_insert()",
        "enforce_external_effect_attempt_transition()",
        "enforce_processing_attempt_transition()",
        "enforce_integration_configuration_version_append_only()",
        "enforce_effect_reconciliation_identity()",
        "enforce_external_effect_binding()",
        "enforce_effect_attempt_sequence()",
        "enforce_processing_run_fence()",
        "enforce_processing_attempt_sequence()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {function}")


def upgrade() -> None:
    op.add_column("audit_event", sa.Column("run_id", uuid_type))
    op.add_column("audit_event", sa.Column("effect_id", sa.CHAR(64)))
    metadata.create_all(bind=op.get_bind(), tables=_revision_tables(), checkfirst=False)
    op.create_foreign_key(
        "fk_extraction_revision_same_invoice_run",
        "extraction_revision", "processing_run",
        ["invoice_id", "run_id"], ["invoice_id", "id"],
        ondelete="RESTRICT", deferrable=True, initially="DEFERRED",
    )
    op.create_foreign_key(
        "fk_audit_event_run", "audit_event", "processing_run",
        ["run_id"], ["id"], ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_audit_event_effect", "audit_event", "external_effect",
        ["effect_id"], ["effect_id"], ondelete="RESTRICT",
    )
    op.create_index(
        "ix_audit_event_run_chronology", "audit_event",
        ["run_id", "occurred_at", "id"],
    )
    op.create_index(
        "ix_audit_event_effect_chronology", "audit_event",
        ["effect_id", "occurred_at", "id"],
    )
    _create_backstops()


def downgrade() -> None:
    _drop_backstops()
    op.drop_index("ix_audit_event_effect_chronology", table_name="audit_event")
    op.drop_index("ix_audit_event_run_chronology", table_name="audit_event")
    op.drop_constraint("fk_audit_event_effect", "audit_event", type_="foreignkey")
    op.drop_constraint("fk_audit_event_run", "audit_event", type_="foreignkey")
    op.drop_constraint(
        "fk_extraction_revision_same_invoice_run",
        "extraction_revision", type_="foreignkey",
    )
    metadata.drop_all(bind=op.get_bind(), tables=_revision_tables(), checkfirst=True)
    op.drop_column("audit_event", "effect_id")
    op.drop_column("audit_event", "run_id")
