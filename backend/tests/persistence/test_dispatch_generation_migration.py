"""Exercise the 0003 migration against an explicitly disposable PostgreSQL."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
from isolated_postgres import require_test_database_url


BACKEND = Path(__file__).resolve().parents[2]
OLD = "0002_async_effects_deletion"
NEW = "0003_dispatch_generation"
HEAD = "0008_sheets_production_binding"


def _alembic(
    *arguments: str, schema: str | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if schema is not None:
        environment.update(
            DATABASE_URL=require_test_database_url(),
            PGOPTIONS=f"-csearch_path={schema}",
        )
    return subprocess.run(
        [sys.executable, "-B", "-m", "alembic", *arguments],
        cwd=BACKEND, env=environment, check=False, capture_output=True,
        encoding="utf-8", errors="replace", timeout=30,
    )


def _migrate(*arguments: str, schema: str) -> None:
    result = _alembic(*arguments, schema=schema)
    assert result.returncode == 0, result.stderr


@contextmanager
def _schema():
    database_url = require_test_database_url()
    schema = f"p2_m6_{uuid4().hex}"
    with psycopg.connect(database_url, autocommit=True) as administrator:
        administrator.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield schema
        finally:
            administrator.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _connect(schema: str) -> psycopg.Connection:
    return psycopg.connect(require_test_database_url(), options=f"-csearch_path={schema}")


def _head(connection: psycopg.Connection) -> str:
    return connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def _column(connection: psycopg.Connection) -> tuple | None:
    return connection.execute(
        """
        SELECT data_type, is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'queue_publication'
          AND column_name = 'reserved_attempt_no'
        """
    ).fetchone()


def _seed_legacy_publication(connection: psycopg.Connection) -> None:
    workspace, invoice, intent = uuid4(), uuid4(), uuid4()
    connection.execute("INSERT INTO workspace (id, slug) VALUES (%s, %s)", (workspace, str(workspace)))
    connection.execute("INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)", (invoice, workspace))
    connection.execute(
        "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, 'initial')",
        (intent, invoice),
    )
    connection.execute(
        """
        INSERT INTO queue_publication
            (id, invoice_id, processing_intent_id, publication_sequence, publication_token)
        VALUES (%s, %s, %s, 1, %s)
        """,
        (uuid4(), invoice, intent, uuid4()),
    )


def _old_rows(connection: psycopg.Connection) -> list[tuple]:
    return connection.execute(
        """
        SELECT id, invoice_id, processing_intent_id, publication_sequence, publication_token,
               state, created_at, published_at, completed_at
        FROM queue_publication ORDER BY publication_sequence
        """
    ).fetchall()


def _write_generations(connection: psycopg.Connection) -> None:
    invoice, intent = connection.execute(
        "SELECT invoice_id, processing_intent_id FROM queue_publication WHERE publication_sequence = 1"
    ).fetchone()
    for sequence, generation in ((2, 0), (3, 7)):
        connection.execute(
            """
            INSERT INTO queue_publication
                (id, invoice_id, processing_intent_id, publication_sequence, publication_token,
                 reserved_attempt_no)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (uuid4(), invoice, intent, sequence, uuid4(), generation),
        )
    assert connection.execute(
        "SELECT reserved_attempt_no FROM queue_publication ORDER BY publication_sequence"
    ).fetchall() == [(None,), (0,), (7,)]


def _install_pre_0003(schema: str) -> None:
    _migrate("upgrade", OLD, schema=schema)
    with _connect(schema) as connection:
        assert _head(connection) == OLD
        fixture = BACKEND / "tests/fixtures/migrations/pre_0003.sql"
        connection.execute(fixture.read_text(encoding="utf-8"))
        assert _head(connection) == OLD and _column(connection) is None


@pytest.mark.parametrize("direction,target", [
    ("upgrade", "head"),
    ("upgrade", f"{OLD}:head"),
    ("upgrade", NEW),
    ("upgrade", f"{OLD}:{NEW}"),
    ("downgrade", f"{NEW}:{OLD}"),
])
def test_offline_rejects_0003_before_sql(direction: str, target: str) -> None:
    result = _alembic(direction, target, "--sql")
    diagnosis = "0003_dispatch_generation requires an online database connection; remove --sql"
    assert result.returncode != 0
    # Alembic sends its CLI diagnostic to stdout as well as the error log.
    assert result.stdout.strip() == f"FAILED: {diagnosis}"
    assert diagnosis in result.stderr


def test_current_artifact_has_single_head() -> None:
    result = _alembic("heads")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"{HEAD} (head)"]


def test_explicit_old_offline_target_remains_available() -> None:
    result = _alembic("upgrade", OLD, "--sql")
    assert result.returncode == 0, result.stderr
    assert "CREATE TABLE queue_publication" in result.stdout and OLD in result.stdout
    assert NEW not in result.stdout


@pytest.mark.parametrize("installed", ["0004_lifecycle_decisions", "0005_review_approval_context"])
def test_public_head_preserves_history_from_lifecycle_and_review_revisions(installed: str) -> None:
    with _schema() as schema:
        _migrate("upgrade", installed, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == installed
            _seed_legacy_publication(connection)
            original_publications = _old_rows(connection)

        _migrate("upgrade", "head", schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == HEAD
            assert _old_rows(connection) == original_publications
            assert connection.execute(
                "SELECT to_regclass('invoice_lifecycle_decision') IS NOT NULL, "
                "to_regclass('processing_run_budget') IS NULL"
            ).fetchone() == (True, True)


def test_synthetic_installed_0002_exposes_legacy_schema() -> None:
    with _schema() as schema:
        _install_pre_0003(schema)
        with _connect(schema) as connection:
            assert _head(connection) == OLD
            assert _column(connection) is None
            _seed_legacy_publication(connection)
            assert len(_old_rows(connection)) == 1


def _assert_down_up(schema: str) -> None:
    with _connect(schema) as connection:
        _write_generations(connection)
        all_rows = _old_rows(connection)
    _migrate("downgrade", OLD, schema=schema)
    with _connect(schema) as connection:
        assert _head(connection) == OLD and _column(connection) is None
        assert _old_rows(connection) == all_rows
    _migrate("upgrade", NEW, schema=schema)
    with _connect(schema) as connection:
        assert _head(connection) == NEW
        assert _old_rows(connection) == all_rows
        assert connection.execute(
            "SELECT reserved_attempt_no FROM queue_publication ORDER BY publication_sequence"
        ).fetchall() == [(None,), (None,), (None,)]


def test_upgrade_existing_0002_keeps_legacy_data() -> None:
    with _schema() as schema:
        _install_pre_0003(schema)
        with _connect(schema) as connection:
            assert _head(connection) == OLD and _column(connection) is None
            _seed_legacy_publication(connection)
            old_rows = _old_rows(connection)
        _migrate("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == NEW
            assert _column(connection) == ("integer", "YES", None, "NO", "NEVER")
            assert _old_rows(connection) == old_rows
        _assert_down_up(schema)


def test_upgrade_empty_current_artifact_reuses_the_column_created_by_0002() -> None:
    with _schema() as schema:
        _migrate("upgrade", OLD, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == OLD
            assert _column(connection) == ("integer", "YES", None, "NO", "NEVER")
            _seed_legacy_publication(connection)
        _migrate("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == NEW
            assert _column(connection) == ("integer", "YES", None, "NO", "NEVER")
        _assert_down_up(schema)


def test_fresh_current_artifact_reaches_actual_head() -> None:
    with _schema() as schema:
        _migrate("upgrade", "head", schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == HEAD
            assert _column(connection) == ("integer", "YES", None, "NO", "NEVER")
            for table in ("processing_run_budget", "processing_checkpoint", "processing_provider_attempt"):
                assert connection.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)


@pytest.mark.parametrize("divergence,diagnosis", [
    ("ALTER TABLE queue_publication ALTER COLUMN reserved_attempt_no TYPE bigint", "reserved_attempt_no"),
    ("ALTER TABLE queue_publication ADD CHECK (reserved_attempt_no > 0)", "constraints"),
    ("ALTER TABLE queue_publication ADD CHECK (reserved_attempt_no > 0) NOT VALID", "constraints"),
    (
        "ALTER TABLE queue_publication DROP CONSTRAINT ck_queue_publication_publication_sequence, "
        "ADD CONSTRAINT ck_queue_publication_publication_sequence CHECK (publication_sequence > 0) NOT ENFORCED",
        "constraints",
    ),
    ("ALTER TABLE queue_publication DROP CONSTRAINT uq_queue_publication_token", "constraints"),
    (
        "ALTER TABLE queue_publication RENAME CONSTRAINT queue_publication_invoice_id_not_null "
        "TO unknown_invoice_not_null",
        "constraints",
    ),
    ("CREATE UNIQUE INDEX unexpected_generation_key ON queue_publication (reserved_attempt_no)", "indexes"),
    ("UPDATE queue_publication SET reserved_attempt_no = 0", "provenance"),
])
def test_upgrade_rejects_drift_without_advancing_or_rewriting_rows(
    divergence: str, diagnosis: str,
) -> None:
    with _schema() as schema:
        _migrate("upgrade", OLD, schema=schema)
        with _connect(schema) as connection:
            _seed_legacy_publication(connection)
            connection.execute(divergence)
            old_rows = _old_rows(connection)
            before_column = _column(connection)
            before_generation = connection.execute(
                "SELECT reserved_attempt_no FROM queue_publication"
            ).fetchone()
        result = _alembic("upgrade", NEW, schema=schema)
        assert result.returncode != 0 and diagnosis in result.stderr
        with _connect(schema) as connection:
            assert _head(connection) == OLD and _column(connection) == before_column
            assert _old_rows(connection) == old_rows
            assert connection.execute(
                "SELECT reserved_attempt_no FROM queue_publication"
            ).fetchone() == before_generation


def test_upgrade_rejects_unvalidated_not_null_without_rewriting_legacy_row() -> None:
    not_null_state = """
        SELECT a.attnotnull, c.convalidated, c.conenforced
        FROM pg_attribute AS a
        JOIN pg_constraint AS c ON c.conrelid = a.attrelid AND c.conkey = ARRAY[a.attnum]
        WHERE a.attrelid = 'queue_publication'::regclass
          AND a.attname = 'invoice_id' AND c.contype = 'n'
    """
    with _schema() as schema:
        _migrate("upgrade", OLD, schema=schema)
        with _connect(schema) as connection:
            _seed_legacy_publication(connection)
            connection.execute("ALTER TABLE queue_publication ALTER COLUMN invoice_id DROP NOT NULL")
            connection.execute("UPDATE queue_publication SET invoice_id = NULL")
            connection.execute(
                "ALTER TABLE queue_publication ADD CONSTRAINT queue_publication_invoice_id_not_null "
                "NOT NULL invoice_id NOT VALID"
            )
            assert connection.execute(not_null_state).fetchone() == (True, False, True)
            old_rows = _old_rows(connection)
            assert old_rows[0][1] is None
        result = _alembic("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _old_rows(connection) == old_rows
            assert connection.execute(not_null_state).fetchone() == (True, False, True)
            assert (result.returncode != 0, _head(connection)) == (True, OLD), result.stderr
        assert "constraints differ from the 0002 authority" in result.stderr


def test_upgrade_rejects_a_shadowing_schema() -> None:
    with _schema() as authority, _schema() as shadow:
        _migrate("upgrade", OLD, schema=authority)
        with _connect(authority) as connection:
            _seed_legacy_publication(connection)
            old_rows = _old_rows(connection)
        with _connect(shadow) as connection:
            connection.execute("CREATE TABLE queue_publication (id integer)")
        result = _alembic("upgrade", NEW, schema=f"{shadow},{authority}")
        assert result.returncode != 0 and "target schema" in result.stderr
        with _connect(authority) as connection:
            assert _head(connection) == OLD and _old_rows(connection) == old_rows
        with _connect(shadow) as connection:
            assert _column(connection) is None


def test_upgrade_rejects_a_view_at_the_authority_name() -> None:
    with _schema() as schema:
        _migrate("upgrade", OLD, schema=schema)
        with _connect(schema) as connection:
            _seed_legacy_publication(connection)
            old_rows = _old_rows(connection)
            connection.execute("ALTER TABLE queue_publication RENAME TO retained_queue_publication")
            connection.execute("CREATE VIEW queue_publication AS SELECT * FROM retained_queue_publication")
        result = _alembic("upgrade", NEW, schema=schema)
        assert result.returncode != 0
        assert "queue_publication does not resolve to an ordinary table in the target schema" in result.stderr
        with _connect(schema) as connection:
            assert _head(connection) == OLD and _old_rows(connection) == old_rows


def test_upgrade_lock_timeout_retains_0002_and_allows_retry() -> None:
    with _schema() as schema:
        _install_pre_0003(schema)
        with _connect(schema) as lock_holder:
            _seed_legacy_publication(lock_holder)
            old_rows = _old_rows(lock_holder)
            lock_holder.commit()
            lock_holder.execute("LOCK TABLE queue_publication IN ACCESS SHARE MODE")
            result = _alembic("upgrade", NEW, schema=schema)
            assert result.returncode != 0 and "lock timeout" in result.stderr
            assert _head(lock_holder) == OLD and _column(lock_holder) is None
            assert _old_rows(lock_holder) == old_rows
        _migrate("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == NEW and _old_rows(connection) == old_rows
