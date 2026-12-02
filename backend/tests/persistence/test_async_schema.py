"""PostgreSQL acceptance tests for the T08 asynchronous authority schema."""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from alembic.script import ScriptDirectory
import psycopg
from psycopg import errors
import pytest

from isolated_postgres import require_test_database_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()

T08_TABLES = {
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
}


def _run_alembic(*arguments: str) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(BACKEND_ROOT / "alembic.ini"),
            *arguments,
        ],
        cwd=BACKEND_ROOT,
        env=environment,
        check=True,
        timeout=60,
    )


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    _run_alembic("upgrade", "head")


def _seed_workspace(connection: psycopg.Connection, *, prefix: str = "t08") -> dict[str, object]:
    identities = {"workspace": uuid4(), "operator": uuid4(), "invoice": uuid4(), "revision": uuid4()}
    connection.execute("INSERT INTO workspace (id, slug) VALUES (%s, %s)", (identities["workspace"], f"{prefix}-{identities['workspace']}"))
    connection.execute("INSERT INTO operator_account (id, workspace_id, login_name, password_hash) VALUES (%s, %s, %s, 'test-hash')", (identities["operator"], identities["workspace"], f"{identities['operator']}@example.invalid"))
    connection.execute("INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)", (identities["invoice"], identities["workspace"]))
    connection.execute("INSERT INTO extraction_revision (id, invoice_id, revision_sequence, origin, fields) VALUES (%s, %s, 1, 'human', '{}'::jsonb)", (identities["revision"], identities["invoice"]))
    return identities


def _sheets_mapping() -> dict[str, str]:
    return {
        key: key
        for key in (
            "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
            "currency", "subtotal", "tax", "total", "approved_at",
        )
    }


def _seed_effect_authority(connection: psycopg.Connection) -> dict[str, object]:
    identities = _seed_workspace(connection, prefix="effects")
    identities.update({"configuration": uuid4(), "destination": uuid4()})
    connection.execute(
        "INSERT INTO integration_configuration (id, workspace_id, current_version) VALUES (%s, %s, 1)",
        (identities["configuration"], identities["workspace"]),
    )
    connection.execute(
        """
        INSERT INTO integration_configuration_version
            (configuration_id, version, workspace_id, mode, enabled,
             spreadsheet_id, worksheet_id, mapping_version, column_mapping, created_by)
        VALUES (%s, 1, %s, 'live', TRUE, 'sheet-1', 'tab-1', 1, %s::jsonb, %s)
        """,
        (identities["configuration"], identities["workspace"], json.dumps(_sheets_mapping()), identities["operator"]),
    )
    connection.execute(
        """
        INSERT INTO sheets_destination
            (id, configuration_id, workspace_id, spreadsheet_id, worksheet_id, invoice_id)
        VALUES (%s, %s, %s, 'sheet-1', 'tab-1', %s)
        """,
        (identities["destination"], identities["configuration"], identities["workspace"], identities["invoice"]),
    )
    return identities


def _index_names(plan: object) -> set[str]:
    if isinstance(plan, str):
        plan = json.loads(plan)
    names: set[str] = set()

    def visit(node: dict[str, object]) -> None:
        index_name = node.get("Index Name")
        if isinstance(index_name, str):
            names.add(index_name)
        for child in node.get("Plans", []):
            visit(child)

    visit(plan[0]["Plan"])
    return names


def test_t08_authority_tables_are_present_at_the_current_head() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
        tables = {
            row[0]
            for row in connection.execute(
                """
                SELECT tablename FROM pg_tables
                WHERE schemaname = 'public'
                """
            )
        }

    head = ScriptDirectory(str(BACKEND_ROOT / "migrations")).get_current_head()
    assert head is not None and revision == (head,)
    assert T08_TABLES <= tables


def test_audit_references_are_nullable_and_typed() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        columns = {
            row[0]: (row[1], row[2])
            for row in connection.execute(
                """
                SELECT column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'audit_event'
                  AND column_name IN ('run_id', 'effect_id')
                """
            )
        }
        reference_guard = connection.execute(
            """
            SELECT pg_get_triggerdef(oid)
            FROM pg_trigger
            WHERE tgrelid = 'audit_event'::regclass
              AND tgname = 'ck_new_audit_event_links'
            """
        ).fetchone()

    assert columns == {
        "run_id": ("uuid", "YES"),
        "effect_id": ("character", "YES"),
    }
    assert reference_guard is not None
    assert "AFTER INSERT ON public.audit_event" in reference_guard[0]


def test_required_fencing_and_append_only_backstops_are_registered() -> None:
    expected = {
        "ck_processing_attempt_sequence",
        "ck_processing_run_fence",
        "ck_external_effect_attempt_sequence",
        "ck_external_effect_binding_immutable",
        "ck_effect_reconciliation_identity",
        "ck_integration_configuration_version_append_only",
        "ck_processing_attempt_transition",
        "ck_external_effect_attempt_transition",
        "ck_external_effect_result_current_attempt",
        "ck_external_effect_result_retention",
        "ck_audit_event_retention",
        "ck_csv_membership_cleanup",
        "ck_deletion_target_owner",
        "ck_deletion_target_absence",
        "ck_deletion_tombstone_absence",
    }
    with psycopg.connect(DATABASE_URL) as connection:
        triggers = {
            row[0]: row[1]
            for row in connection.execute(
                """
                SELECT trigger_name, action_condition
                FROM information_schema.triggers
                WHERE trigger_schema = 'public'
                """
            )
        }
        deferred = connection.execute(
            """
            SELECT tgdeferrable, tginitdeferred
            FROM pg_trigger
            WHERE tgname = 'ck_csv_membership_cleanup'
            """
        ).fetchone()

    assert expected <= set(triggers)
    assert deferred == (True, True)


def test_effect_result_guard_keeps_non_stale_results_on_the_current_attempt() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        definition = connection.execute(
            """
            SELECT pg_get_functiondef(
                'enforce_external_effect_result_insert()'::regprocedure
            )
            """
        ).fetchone()

    assert definition is not None
    assert "NEW.outcome <> 'stale'" in definition[0]
    assert "current_attempt_token = NEW.attempt_token" in definition[0]
    assert "current_attempt_no" in definition[0]


def test_processing_has_one_initial_intent_but_allows_multiple_reprocess_intents() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_workspace(connection, prefix="processing-intent")
        connection.execute(
            "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, 'initial')",
            (uuid4(), identities["invoice"]),
        )
        for kind in ("reprocess", "reprocess"):
            connection.execute(
                "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, %s)",
                (uuid4(), identities["invoice"], kind),
            )
        count = connection.execute(
            "SELECT count(*) FROM processing_intent WHERE invoice_id = %s",
            (identities["invoice"],),
        ).fetchone()
    assert count == (3,)

    with pytest.raises(errors.UniqueViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, 'initial')",
                (uuid4(), identities["invoice"]),
            )


def test_processing_attempts_are_sequential_and_run_keeps_current_attempt_fk() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_workspace(connection, prefix="processing-fence")
        intent_id, run_id = uuid4(), uuid4()
        connection.execute(
            "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, 'initial')",
            (intent_id, identities["invoice"]),
        )
        connection.execute(
            "INSERT INTO processing_run (id, invoice_id, processing_intent_id) VALUES (%s, %s, %s)",
            (run_id, identities["invoice"], intent_id),
        )
        first_token, second_token = uuid4(), uuid4()
        for attempt_no, token in ((1, first_token), (2, second_token)):
            connection.execute(
                """
                INSERT INTO processing_attempt
                    (id, invoice_id, processing_intent_id, processing_run_id, attempt_no,
                     attempt_token, lease_expires_at, attempt_deadline_at)
                VALUES (%s, %s, %s, %s, %s, %s,
                        now() + interval '1 hour', now() + interval '2 hours')
                """,
                (uuid4(), identities["invoice"], intent_id, run_id, attempt_no, token),
            )
            connection.execute(
                """
                UPDATE processing_run
                SET state = 'claimed', current_attempt_no = %s, current_attempt_token = %s,
                    lease_expires_at = now() + interval '1 hour',
                    attempt_deadline_at = now() + interval '2 hours'
                WHERE id = %s
                """,
                (attempt_no, token, run_id),
            )

    with pytest.raises(errors.CheckViolation, match="sequential"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO processing_attempt
                    (id, invoice_id, processing_intent_id, processing_run_id, attempt_no,
                     attempt_token, lease_expires_at, attempt_deadline_at)
                VALUES (%s, %s, %s, %s, 4, %s,
                        now() + interval '1 hour', now() + interval '2 hours')
                """,
                (uuid4(), identities["invoice"], intent_id, run_id, uuid4()),
            )

    with pytest.raises(errors.CheckViolation, match="advance by one"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "UPDATE processing_run SET current_attempt_no = 4 WHERE id = %s",
                (run_id,),
            )

    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                UPDATE processing_run
                SET current_attempt_no = 3, current_attempt_token = %s,
                    lease_expires_at = now() + interval '1 hour',
                    attempt_deadline_at = now() + interval '2 hours'
                WHERE id = %s
                """,
                (uuid4(), run_id),
            )

    with psycopg.connect(DATABASE_URL) as connection:
        assert connection.execute(
            "SELECT current_attempt_no FROM processing_run WHERE id = %s", (run_id,)
        ).fetchone() == (2,)


def test_configuration_allows_no_config_and_disabled_nullable_version_but_rejects_incomplete_enabled() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_workspace(connection, prefix="config-disabled")
        assert connection.execute(
            "SELECT count(*) FROM integration_configuration WHERE workspace_id = %s",
            (identities["workspace"],),
        ).fetchone() == (0,)
        configuration_id = uuid4()
        connection.execute(
            "INSERT INTO integration_configuration (id, workspace_id, current_version) VALUES (%s, %s, 1)",
            (configuration_id, identities["workspace"]),
        )
        connection.execute(
            """
            INSERT INTO integration_configuration_version
                (configuration_id, version, workspace_id, mode, enabled, created_by)
            VALUES (%s, 1, %s, 'disabled', FALSE, %s)
            """,
            (configuration_id, identities["workspace"], identities["operator"]),
        )
        assert connection.execute(
            "SELECT current_version FROM integration_configuration WHERE id = %s",
            (configuration_id,),
        ).fetchone() == (1,)

    with pytest.raises(errors.CheckViolation, match="enabled_shape"):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_workspace(connection, prefix="config-incomplete")
            configuration_id = uuid4()
            connection.execute(
                "INSERT INTO integration_configuration (id, workspace_id, current_version) VALUES (%s, %s, 1)",
                (configuration_id, identities["workspace"]),
            )
            connection.execute(
                """
                INSERT INTO integration_configuration_version
                    (configuration_id, version, workspace_id, mode, enabled, mapping_version)
                VALUES (%s, 1, %s, 'live', TRUE, 1)
                """,
                (configuration_id, identities["workspace"]),
            )


def test_effect_identity_and_owner_bindings_are_enforced_and_intended_effects_can_coexist() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_effect_authority(connection)

    with pytest.raises(errors.CheckViolation, match="effect_id_sha256"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO external_effect
                    (effect_id, workspace_id, invoice_id, revision_id, configuration_id,
                     configuration_version, destination_id, mapping_version,
                     spreadsheet_id, worksheet_id, payload_hash)
                VALUES (%s, %s, %s, %s, %s, 1, %s, 1, 'sheet-1', 'tab-1', %s)
                """,
                (
                    "A" * 64, identities["workspace"], identities["invoice"], identities["revision"],
                    identities["configuration"], identities["destination"], "c" * 64,
                ),
            )

    with psycopg.connect(DATABASE_URL) as connection:
        other = _seed_workspace(connection, prefix="effects-owner")
    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO sheets_destination
                    (id, configuration_id, workspace_id, spreadsheet_id, worksheet_id, invoice_id)
                VALUES (%s, %s, %s, 'sheet-1', 'tab-1', %s)
                """,
                (uuid4(), identities["configuration"], identities["workspace"], other["invoice"]),
            )

    effect_a, effect_b = uuid4().hex * 2, uuid4().hex * 2
    token_a = uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        for effect_id, payload_hash, state, attempt_token in (
            (effect_a, "d" * 64, "claimed", token_a),
            (effect_b, "e" * 64, "intended", None),
        ):
            connection.execute(
                """
                INSERT INTO external_effect
                    (effect_id, workspace_id, invoice_id, revision_id, configuration_id,
                     configuration_version, destination_id, mapping_version,
                     spreadsheet_id, worksheet_id, payload_hash, state,
                     current_attempt_no, current_attempt_token, lease_expires_at)
                VALUES (%s, %s, %s, %s, %s, 1, %s, 1, 'sheet-1', 'tab-1', %s, %s, %s, %s,
                        CASE WHEN %s = 'claimed' THEN now() + interval '1 hour' ELSE NULL END)
                """,
                (
                    effect_id, identities["workspace"], identities["invoice"], identities["revision"],
                    identities["configuration"], identities["destination"], payload_hash, state,
                    1 if state == "claimed" else 0, attempt_token, state,
                ),
            )
            if state == "claimed":
                connection.execute(
                    """
                    INSERT INTO external_effect_attempt
                        (id, effect_id, attempt_no, attempt_token, configuration_id,
                         configuration_version, destination_id, mapping_version,
                         spreadsheet_id, worksheet_id, payload_hash, lease_expires_at)
                    VALUES (%s, %s, 1, %s, %s, 1, %s, 1, 'sheet-1', 'tab-1', %s,
                            now() + interval '1 hour')
                    """,
                    (
                        uuid4(), effect_id, attempt_token, identities["configuration"],
                        identities["destination"], payload_hash,
                    ),
                )
        assert connection.execute(
            "SELECT count(*) FROM external_effect WHERE destination_id = %s",
            (identities["destination"],),
        ).fetchone() == (2,)

    with pytest.raises(errors.UniqueViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                UPDATE external_effect
                SET state = 'claimed', current_attempt_no = 1,
                    current_attempt_token = %s, lease_expires_at = now() + interval '1 hour'
                WHERE effect_id = %s
                """,
                (uuid4(), effect_b),
            )


def test_snapshot_actor_membership_and_tombstone_reject_cross_workspace_identity() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        first = _seed_workspace(connection, prefix="snapshot-owner-a")
        second = _seed_workspace(connection, prefix="snapshot-owner-b")

    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO csv_snapshot (id, workspace_id, actor_id, expires_at)
                VALUES (%s, %s, %s, now() + interval '1 day')
                """,
                (uuid4(), first["workspace"], second["operator"]),
            )

    snapshot_id = uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            """
            INSERT INTO csv_snapshot (id, workspace_id, actor_id, expires_at)
            VALUES (%s, %s, %s, now() + interval '1 day')
            """,
            (snapshot_id, first["workspace"], first["operator"]),
        )
    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO csv_snapshot_membership
                    (csv_snapshot_id, workspace_id, invoice_id, revision_id, row_ordinal)
                VALUES (%s, %s, %s, %s, 1)
                """,
                (snapshot_id, first["workspace"], second["invoice"], second["revision"]),
            )

    with pytest.raises(errors.CheckViolation, match="tombstone requires"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO deletion_tombstone
                    (invoice_id, workspace_id, deleted_at, actor_id, reason_code,
                     deletion_request_id, remote_state_unknown)
                VALUES (%s, %s, now(), %s, 'cross-workspace', %s, FALSE)
                """,
                (second["invoice"], first["workspace"], first["operator"], uuid4()),
            )


def test_shared_csv_membership_requires_all_rows_deleted_after_artifact_absence() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_workspace(connection, prefix="snapshot-shared")
        second_invoice, second_revision = uuid4(), uuid4()
        connection.execute(
            "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
            (second_invoice, identities["workspace"]),
        )
        connection.execute(
            """
            INSERT INTO extraction_revision (id, invoice_id, revision_sequence, origin, fields)
            VALUES (%s, %s, 1, 'human', '{}'::jsonb)
            """,
            (second_revision, second_invoice),
        )
        snapshot_id, artifact_id = uuid4(), uuid4()
        connection.execute(
            """
            INSERT INTO csv_snapshot (id, workspace_id, actor_id, expires_at)
            VALUES (%s, %s, %s, now() + interval '1 day')
            """,
            (snapshot_id, identities["workspace"], identities["operator"]),
        )
        for invoice_id, revision_id, ordinal in (
            (identities["invoice"], identities["revision"], 1),
            (second_invoice, second_revision, 2),
        ):
            connection.execute(
                """
                INSERT INTO csv_snapshot_membership
                    (csv_snapshot_id, workspace_id, invoice_id, revision_id, row_ordinal)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (snapshot_id, identities["workspace"], invoice_id, revision_id, ordinal),
            )
        connection.execute(
            """
            INSERT INTO csv_protected_artifact
                (id, csv_snapshot_id, storage_key, sha256, byte_size, state, absence_confirmed_at)
            VALUES (%s, %s, %s, %s, 1, 'absent', now())
            """,
            (artifact_id, snapshot_id, uuid4(), "f" * 64),
        )

    with pytest.raises(errors.CheckViolation, match="all-or-none"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "DELETE FROM csv_snapshot_membership WHERE csv_snapshot_id = %s AND invoice_id = %s",
                (snapshot_id, identities["invoice"]),
            )

    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            "DELETE FROM csv_snapshot_membership WHERE csv_snapshot_id = %s",
            (snapshot_id,),
        )
        assert connection.execute(
            "SELECT count(*) FROM csv_snapshot_membership WHERE csv_snapshot_id = %s",
            (snapshot_id,),
        ).fetchone() == (0,)


def test_csv_has_no_external_effect_fk_and_tombstone_has_exact_fields() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        effect_fk_count = connection.execute(
            """
            SELECT count(*)
            FROM pg_constraint
            WHERE conrelid IN (
                'csv_snapshot'::regclass,
                'csv_snapshot_membership'::regclass,
                'csv_protected_artifact'::regclass,
                'csv_snapshot_lease'::regclass
            )
              AND confrelid = 'external_effect'::regclass
            """
        ).fetchone()
        tombstone_columns = {
            row[0]
            for row in connection.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'deletion_tombstone'
                """
            )
        }

    assert effect_fk_count == (0,)
    assert tombstone_columns == {
        "invoice_id",
        "workspace_id",
        "deleted_at",
        "actor_id",
        "reason_code",
        "deletion_request_id",
        "remote_state_unknown",
    }


def test_deletion_and_csv_absence_backstops_are_enforced() -> None:
    ids = {
        "workspace": uuid4(),
        "operator": uuid4(),
        "invoice": uuid4(),
        "other_invoice": uuid4(),
        "intent": uuid4(),
        "run": uuid4(),
        "revision": uuid4(),
        "deletion_intent": uuid4(),
        "document": uuid4(),
        "other_document": uuid4(),
        "snapshot": uuid4(),
        "artifact": uuid4(),
        "never_created_snapshot": uuid4(),
        "csv_target_snapshot": uuid4(),
        "csv_target_artifact": uuid4(),
    }
    digest = "a" * 64
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            "INSERT INTO workspace (id, slug) VALUES (%s, %s)",
            (ids["workspace"], f"t08-{ids['workspace']}"),
        )
        connection.execute(
            """
            INSERT INTO operator_account (id, workspace_id, login_name, password_hash)
            VALUES (%s, %s, %s, 'test-hash')
            """,
            (ids["operator"], ids["workspace"], f"{ids['operator']}@example.invalid"),
        )
        for name in ("invoice", "other_invoice"):
            connection.execute(
                "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
                (ids[name], ids["workspace"]),
            )
        connection.execute(
            """
            INSERT INTO processing_intent (id, invoice_id, intent_kind)
            VALUES (%s, %s, 'initial')
            """,
            (ids["intent"], ids["invoice"]),
        )
        connection.execute(
            """
            INSERT INTO processing_run (id, invoice_id, processing_intent_id)
            VALUES (%s, %s, %s)
            """,
            (ids["run"], ids["invoice"], ids["intent"]),
        )
        connection.execute(
            """
            INSERT INTO extraction_revision
                (id, invoice_id, revision_sequence, origin, run_id, fields)
            VALUES (%s, %s, 1, 'machine', %s, '{}'::jsonb)
            """,
            (ids["revision"], ids["invoice"], ids["run"]),
        )
        for document_id, invoice_id in (
            (ids["document"], ids["invoice"]),
            (ids["other_document"], ids["other_invoice"]),
        ):
            connection.execute(
                """
                INSERT INTO document_asset
                    (id, invoice_id, media_type, byte_size, sha256, storage_key,
                     retention_state, validation_metadata)
                VALUES (%s, %s, 'application/pdf', 1, %s, %s, 'retained', '{}'::jsonb)
                """,
                (document_id, invoice_id, digest, uuid4()),
            )
        connection.execute(
            """
            INSERT INTO deletion_intent
                (id, invoice_id, workspace_id, actor_id, reason_code, deletion_token)
            VALUES (%s, %s, %s, %s, 'test', %s)
            """,
            (
                ids["deletion_intent"],
                ids["invoice"],
                ids["workspace"],
                ids["operator"],
                uuid4(),
            ),
        )
        for snapshot_id, state, absence_at in (
            (ids["snapshot"], "generating", None),
            (ids["never_created_snapshot"], "failed", "now()"),
            (ids["csv_target_snapshot"], "generating", None),
        ):
            absence_sql = "NULL" if absence_at is None else absence_at
            connection.execute(
                f"""
                INSERT INTO csv_snapshot
                    (id, workspace_id, actor_id, state, expires_at, artifact_absence_confirmed_at)
                VALUES (%s, %s, %s, '{state}', now() + interval '1 day', {absence_sql})
                """,
                (snapshot_id, ids["workspace"], ids["operator"]),
            )
            connection.execute(
                """
                INSERT INTO csv_snapshot_membership
                    (csv_snapshot_id, workspace_id, invoice_id, revision_id, row_ordinal)
                VALUES (%s, %s, %s, %s, 1)
                """,
                (snapshot_id, ids["workspace"], ids["invoice"], ids["revision"]),
            )
        for artifact_id, snapshot_id in (
            (ids["artifact"], ids["snapshot"]),
            (ids["csv_target_artifact"], ids["csv_target_snapshot"]),
        ):
            connection.execute(
                """
                INSERT INTO csv_protected_artifact
                    (id, csv_snapshot_id, storage_key, sha256, byte_size)
                VALUES (%s, %s, %s, %s, 1)
                """,
                (artifact_id, snapshot_id, uuid4(), digest),
            )

    with pytest.raises(errors.CheckViolation, match="document target"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO deletion_artifact_target
                    (id, deletion_intent_id, invoice_id, workspace_id, document_asset_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    uuid4(),
                    ids["deletion_intent"],
                    ids["invoice"],
                    ids["workspace"],
                    ids["other_document"],
                ),
            )

    processing_attempt_id = uuid4()
    processing_attempt_token = uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            """
            INSERT INTO processing_attempt
                (id, invoice_id, processing_intent_id, processing_run_id, attempt_no,
                 attempt_token, lease_expires_at, attempt_deadline_at)
            VALUES (%s, %s, %s, %s, 1, %s,
                    now() + interval '1 hour', now() + interval '2 hours')
            """,
            (
                processing_attempt_id,
                ids["invoice"],
                ids["intent"],
                ids["run"],
                processing_attempt_token,
            ),
        )
        connection.execute(
            """
            UPDATE processing_attempt
            SET state = 'succeeded', finished_at = now()
            WHERE id = %s
            """,
            (processing_attempt_id,),
        )
        connection.execute(
            "DELETE FROM processing_attempt WHERE id = %s",
            (processing_attempt_id,),
        )

    audit_id = uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            """
            INSERT INTO audit_event
                (id, workspace_id, invoice_id, actor_id, actor_origin, action, result,
                 safe_detail, run_id)
            VALUES (%s, %s, %s, %s, 'operator', 'test', 'ok', '{"before": true}'::jsonb, %s)
            """,
            (audit_id, ids["workspace"], ids["invoice"], ids["operator"], ids["run"]),
        )
        connection.execute(
            """
            UPDATE audit_event
            SET invoice_id = NULL, safe_detail = '{}'::jsonb
            WHERE id = %s
            """,
            (audit_id,),
        )
    with pytest.raises(errors.CheckViolation, match="audit retention"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "UPDATE audit_event SET action = 'changed' WHERE id = %s",
                (audit_id,),
            )

    with pytest.raises(errors.CheckViolation, match="artifact absence"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "DELETE FROM csv_snapshot_membership WHERE csv_snapshot_id = %s",
                (ids["snapshot"],),
            )

    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            """
            UPDATE csv_protected_artifact
            SET state = 'absent', absence_confirmed_at = now()
            WHERE id = %s
            """,
            (ids["artifact"],),
        )
        connection.execute(
            "DELETE FROM csv_snapshot_membership WHERE csv_snapshot_id = %s",
            (ids["snapshot"],),
        )
        connection.execute(
            "DELETE FROM csv_snapshot_membership WHERE csv_snapshot_id = %s",
            (ids["never_created_snapshot"],),
        )
        target_id = uuid4()
        connection.execute(
            """
            INSERT INTO deletion_artifact_target
                (id, deletion_intent_id, invoice_id, workspace_id, document_asset_id)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                target_id,
                ids["deletion_intent"],
                ids["invoice"],
                ids["workspace"],
                ids["document"],
            ),
        )
        connection.commit()

    with pytest.raises(errors.CheckViolation, match="document target requires"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "DELETE FROM deletion_artifact_target WHERE document_asset_id = %s",
                (ids["document"],),
            )

    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            """
            UPDATE deletion_artifact_target
            SET absence_confirmed_at = now()
            WHERE document_asset_id = %s
            """,
            (ids["document"],),
        )
        connection.execute(
            "DELETE FROM deletion_artifact_target WHERE document_asset_id = %s",
            (ids["document"],),
        )
        csv_target_id = uuid4()
        connection.execute(
            """
            INSERT INTO deletion_artifact_target
                (id, deletion_intent_id, invoice_id, workspace_id, csv_snapshot_id, csv_artifact_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                csv_target_id,
                ids["deletion_intent"],
                ids["invoice"],
                ids["workspace"],
                ids["csv_target_snapshot"],
                ids["csv_target_artifact"],
            ),
        )
        connection.execute(
            "UPDATE deletion_artifact_target SET absence_confirmed_at = now() WHERE id = %s",
            (csv_target_id,),
        )
        connection.commit()

    with pytest.raises(errors.CheckViolation, match="CSV target"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "DELETE FROM deletion_artifact_target WHERE csv_artifact_id = %s",
                (ids["csv_target_artifact"],),
            )

    tombstone_invoice = uuid4()
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute(
            "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
            (tombstone_invoice, ids["workspace"]),
        )
        connection.commit()

    tombstone_values = (
        tombstone_invoice,
        ids["workspace"],
        ids["operator"],
        uuid4(),
    )
    with pytest.raises(errors.CheckViolation, match="invoice absence"):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                """
                INSERT INTO deletion_tombstone
                    (invoice_id, workspace_id, deleted_at, actor_id, reason_code,
                     deletion_request_id, remote_state_unknown)
                VALUES (%s, %s, now(), %s, 'test', %s, false)
                """,
                tombstone_values,
            )

    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute("DELETE FROM invoice WHERE id = %s", (tombstone_invoice,))
        connection.execute(
            """
            INSERT INTO deletion_tombstone
                (invoice_id, workspace_id, deleted_at, actor_id, reason_code,
                 deletion_request_id, remote_state_unknown)
            VALUES (%s, %s, now(), %s, 'test', %s, false)
            """,
            tombstone_values,
        )


@pytest.mark.parametrize(
    ("query", "parameters", "expected_index"),
    (
        (
            """
            SELECT id FROM processing_run
            WHERE state = 'retry_wait' AND next_attempt_at <= now()
            ORDER BY next_attempt_at, created_at, id LIMIT 100
            """,
            (),
            "ix_processing_run_due",
        ),
        (
            """
            SELECT id FROM processing_run
            WHERE state = 'claimed' AND lease_expires_at <= now()
            ORDER BY lease_expires_at, id LIMIT 100
            """,
            (),
            "ix_processing_run_claimed_lease",
        ),
        (
            """
            SELECT effect_id FROM external_effect
            WHERE state = 'retry_wait' AND next_attempt_at <= now()
            ORDER BY next_attempt_at, created_at, effect_id LIMIT 100
            """,
            (),
            "ix_external_effect_dispatch_due",
        ),
        (
            """
            SELECT effect_id FROM external_effect
            WHERE destination_id = %s AND state = 'claimed'
            """,
            (uuid4(),),
            "uq_external_effect_destination_remote_risk",
        ),
        (
            """
            SELECT csv_snapshot_id FROM csv_snapshot_membership
            WHERE invoice_id = %s
            """,
            (uuid4(),),
            "ix_csv_snapshot_membership_invoice",
        ),
        (
            """
            SELECT id FROM audit_event
            WHERE run_id = %s ORDER BY occurred_at, id LIMIT 100
            """,
            (uuid4(),),
            "ix_audit_event_run_chronology",
        ),
        (
            """
            SELECT id FROM deletion_intent
            WHERE state = 'retry_wait' AND due_at <= now()
            ORDER BY due_at, id LIMIT 100
            """,
            (),
            "ix_deletion_intent_due",
        ),
    ),
)
def test_required_async_lookup_plan_uses_intended_index(
    query: str,
    parameters: tuple[object, ...],
    expected_index: str,
) -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        connection.execute("SET LOCAL enable_seqscan = off")
        plan = connection.execute(
            f"EXPLAIN (FORMAT JSON, COSTS OFF) {query}",
            parameters,
        ).fetchone()[0]
    assert expected_index in _index_names(plan)
