"""PostgreSQL acceptance tests for core authority at the current migration head."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

from alembic.script import ScriptDirectory
import psycopg
from psycopg import errors, sql
import pytest

from isolated_postgres import require_test_database_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()

CORE_TABLES = (
    "audit_event",
    "duplicate_disposition",
    "review_decision",
    "validation_finding",
    "field_evidence",
    "document_asset",
    "command_receipt",
    "login_attempt",
    "session",
    "extraction_revision",
    "invoice",
    "operator_account",
    "workspace",
)


def _run_alembic(*arguments: str, database_url: str = DATABASE_URL) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = database_url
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


@pytest.fixture(autouse=True)
def clean_core_tables(migrated_database: None) -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        table_list = sql.SQL(", ").join(map(sql.Identifier, CORE_TABLES))
        connection.execute(
            sql.SQL("TRUNCATE {} CASCADE").format(table_list)
        )


def _seed_authority(connection: psycopg.Connection) -> dict[str, object]:
    identities = {
        "workspace": uuid4(),
        "operator": uuid4(),
        "invoice": uuid4(),
        "revision": uuid4(),
    }
    connection.execute(
        "INSERT INTO workspace (id, slug) VALUES (%s, %s)",
        (identities["workspace"], f"workspace-{identities['workspace']}"),
    )
    connection.execute(
        """
        INSERT INTO operator_account
            (id, workspace_id, login_name, password_hash)
        VALUES (%s, %s, %s, %s)
        """,
        (
            identities["operator"],
            identities["workspace"],
            "operator@example.invalid",
            "test-password-hash",
        ),
    )
    connection.execute(
        "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
        (identities["invoice"], identities["workspace"]),
    )
    connection.execute(
        """
        INSERT INTO extraction_revision
            (id, invoice_id, revision_sequence, origin, run_id, fields)
        VALUES (%s, %s, 1, 'human', NULL, '{}'::jsonb)
        """,
        (identities["revision"], identities["invoice"]),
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


def test_migration_round_trip_with_percent_encoded_url() -> None:
    parts = urlsplit(DATABASE_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["application_name"] = "invoiceflow/migration-test"
    encoded_url = parts._replace(query=urlencode(query)).geturl()

    _run_alembic("downgrade", "base")
    _run_alembic("upgrade", "head", database_url=encoded_url)
    with psycopg.connect(DATABASE_URL) as connection:
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
        tables = {
            row[0]
            for row in connection.execute(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = current_schema()
                """
            )
        }
    head = ScriptDirectory(str(BACKEND_ROOT / "migrations")).get_current_head()
    assert head is not None and revision == (head,)
    assert set(CORE_TABLES) <= tables


def test_current_revision_pointer_rejects_cross_invoice_revision() -> None:
    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            first = _seed_authority(connection)
            second_invoice = uuid4()
            connection.execute(
                "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
                (second_invoice, first["workspace"]),
            )
            connection.execute(
                """
                UPDATE invoice
                SET current_revision_id = %s
                WHERE id = %s
                """,
                (first["revision"], second_invoice),
            )


def test_approved_pointer_requires_matching_accepted_decision() -> None:
    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_authority(connection)
            connection.execute(
                """
                UPDATE invoice
                SET current_revision_id = %s, approved_revision_id = %s
                WHERE id = %s
                """,
                (
                    identities["revision"],
                    identities["revision"],
                    identities["invoice"],
                ),
            )


def test_matching_accepted_approval_allows_approved_pointer() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_authority(connection)
        connection.execute(
            """
            INSERT INTO review_decision
                (id, invoice_id, revision_id, decision, accepted,
                 actor_origin, actor_id, reason)
            VALUES (%s, %s, %s, 'approved_manual', TRUE,
                    'operator', %s, 'reviewed')
            """,
            (
                uuid4(),
                identities["invoice"],
                identities["revision"],
                identities["operator"],
            ),
        )
        connection.execute(
            """
            UPDATE invoice
            SET current_revision_id = %s,
                approved_revision_id = %s,
                review_state = 'approved_manual',
                state_version = state_version + 1
            WHERE id = %s
            """,
            (
                identities["revision"],
                identities["revision"],
                identities["invoice"],
            ),
        )

    with psycopg.connect(DATABASE_URL) as connection:
        pointer = connection.execute(
            "SELECT approved_revision_id FROM invoice WHERE id = %s",
            (identities["invoice"],),
        ).fetchone()
    assert pointer == (identities["revision"],)


def test_revisions_and_decisions_are_append_only() -> None:
    with psycopg.connect(DATABASE_URL) as connection:
        identities = _seed_authority(connection)
        decision_id = uuid4()
        connection.execute(
            """
            INSERT INTO review_decision
                (id, invoice_id, revision_id, decision, accepted,
                 actor_origin, actor_id, reason)
            VALUES (%s, %s, %s, 'approved_manual', TRUE,
                    'operator', %s, 'reviewed')
            """,
            (
                decision_id,
                identities["invoice"],
                identities["revision"],
                identities["operator"],
            ),
        )
        connection.execute(
            """
            UPDATE invoice
            SET current_revision_id = %s, approved_revision_id = %s
            WHERE id = %s
            """,
            (
                identities["revision"],
                identities["revision"],
                identities["invoice"],
            ),
        )

    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "UPDATE extraction_revision SET fields = '{\"changed\": true}'::jsonb "
                "WHERE id = %s",
                (identities["revision"],),
            )

    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "UPDATE review_decision SET accepted = FALSE WHERE id = %s",
                (decision_id,),
            )

    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            connection.execute(
                "DELETE FROM review_decision WHERE id = %s",
                (decision_id,),
            )


def test_duplicate_disposition_is_bound_to_revision_owner_and_evidence() -> None:
    with pytest.raises(errors.ForeignKeyViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_authority(connection)
            other_invoice = uuid4()
            connection.execute(
                "INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)",
                (other_invoice, identities["workspace"]),
            )
            connection.execute(
                """
                INSERT INTO duplicate_disposition
                    (id, invoice_id, revision_id, duplicate_evidence_hash,
                     resolution, actor_id)
                VALUES (%s, %s, %s, %s, 'confirm_duplicate', %s)
                """,
                (
                    uuid4(),
                    other_invoice,
                    identities["revision"],
                    "a" * 64,
                    identities["operator"],
                ),
            )

    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_authority(connection)
            connection.execute(
                """
                INSERT INTO duplicate_disposition
                    (id, invoice_id, revision_id, duplicate_evidence_hash,
                     resolution, reason, actor_id)
                VALUES (%s, %s, %s, %s, 'mark_distinct', NULL, %s)
                """,
                (
                    uuid4(),
                    identities["invoice"],
                    identities["revision"],
                    "b" * 64,
                    identities["operator"],
                ),
            )


def test_command_receipt_identity_and_auth_exclusion_are_enforced() -> None:
    with pytest.raises(errors.CheckViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_authority(connection)
            connection.execute(
                """
                INSERT INTO command_receipt
                    (id, workspace_id, actor_id, operation, idempotency_key,
                     request_hash, state, expires_at)
                VALUES (%s, %s, %s, 'login', 'key', %s, 'reserved',
                        now() + interval '30 days')
                """,
                (
                    uuid4(),
                    identities["workspace"],
                    identities["operator"],
                    "c" * 64,
                ),
            )

    with pytest.raises(errors.UniqueViolation):
        with psycopg.connect(DATABASE_URL) as connection:
            identities = _seed_authority(connection)
            receipt = (
                identities["workspace"],
                identities["operator"],
                "approveInvoice",
                "same-key",
                "d" * 64,
            )
            connection.execute(
                """
                INSERT INTO command_receipt
                    (id, workspace_id, actor_id, operation, idempotency_key,
                     request_hash, state, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'reserved',
                        now() + interval '30 days')
                """,
                (uuid4(), *receipt),
            )
            connection.execute(
                """
                INSERT INTO command_receipt
                    (id, workspace_id, actor_id, operation, idempotency_key,
                     request_hash, state, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'reserved',
                        now() + interval '30 days')
                """,
                (uuid4(), *receipt),
            )


@pytest.mark.parametrize(
    ("query", "parameters", "expected_index"),
    (
        (
            """
            SELECT id FROM invoice
            WHERE workspace_id = %s
              AND lifecycle = 'active'
              AND review_state = 'review_required'
            ORDER BY updated_at, id
            LIMIT 25
            """,
            (uuid4(),),
            "ix_invoice_workspace_axes_updated",
        ),
        (
            "SELECT id FROM invoice WHERE current_revision_id = %s",
            (uuid4(),),
            "ix_invoice_current_revision",
        ),
        (
            "SELECT id FROM invoice WHERE approved_revision_id = %s",
            (uuid4(),),
            "ix_invoice_approved_revision",
        ),
        (
            """
            SELECT invoice_id FROM extraction_revision
            WHERE normalized_vendor_name = %s
              AND normalized_invoice_number = %s
            """,
            ("vendor", "inv-001"),
            "ix_extraction_revision_duplicate_candidate",
        ),
        (
            """
            SELECT id FROM validation_finding
            WHERE invoice_id = %s
              AND revision_id = %s
              AND blocking IS TRUE
              AND disposition = 'unresolved'
            """,
            (uuid4(), uuid4()),
            "ix_validation_finding_review_queue",
        ),
        (
            """
            SELECT id FROM audit_event
            WHERE workspace_id = %s
            ORDER BY occurred_at, id
            LIMIT 25
            """,
            (uuid4(),),
            "ix_audit_event_workspace_chronology",
        ),
    ),
)
def test_required_lookup_plan_uses_intended_index(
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
