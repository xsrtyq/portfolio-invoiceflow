"""Prove 0004 against disposable PostgreSQL and its synthetic predecessor."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

from isolated_postgres import require_test_database_url


BACKEND = Path(__file__).resolve().parents[2]
OLD = "0003_dispatch_generation"
NEW = "0004_lifecycle_decisions"
LEDGERS = ("processing_run_budget", "processing_checkpoint", "processing_provider_attempt")


def _alembic(*args: str, schema: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=require_test_database_url(),
        PGOPTIONS=f"-csearch_path={schema}",
    )
    return subprocess.run(
        [sys.executable, "-B", "-m", "alembic", *args],
        cwd=BACKEND, env=environment, check=False, capture_output=True,
        encoding="utf-8", errors="replace", timeout=45,
    )


def _migrate(*args: str, schema: str) -> None:
    result = _alembic(*args, schema=schema)
    assert result.returncode == 0, result.stderr


@contextmanager
def _schema():
    schema = f"public_migration_{uuid4().hex}"
    with psycopg.connect(require_test_database_url(), autocommit=True) as administrator:
        administrator.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield schema
        finally:
            administrator.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _connect(schema: str) -> psycopg.Connection:
    return psycopg.connect(require_test_database_url(), options=f"-csearch_path={schema}")


def _head(connection: psycopg.Connection) -> str:
    return connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]


@dataclass(frozen=True)
class Run:
    run_id: UUID
    invoice_id: UUID
    intent_id: UUID
    asset_id: UUID


def _seed(connection: psycopg.Connection) -> Run:
    workspace, invoice, asset, intent, run = (uuid4() for _ in range(5))
    connection.execute("INSERT INTO workspace (id, slug) VALUES (%s, %s)", (workspace, str(workspace)))
    connection.execute("INSERT INTO invoice (id, workspace_id) VALUES (%s, %s)", (invoice, workspace))
    connection.execute(
        """
        INSERT INTO document_asset
            (id, invoice_id, media_type, byte_size, sha256, storage_key, retention_state, validation_metadata)
        VALUES (%s, %s, 'application/pdf', 10, %s, %s, 'retained', '{}'::jsonb)
        """,
        (asset, invoice, "a" * 64, uuid4()),
    )
    connection.execute(
        "INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (%s, %s, 'initial')",
        (intent, invoice),
    )
    connection.execute(
        "INSERT INTO processing_run (id, invoice_id, processing_intent_id) VALUES (%s, %s, %s)",
        (run, invoice, intent),
    )
    return Run(run, invoice, intent, asset)


def _claim(
    connection: psycopg.Connection, run: Run, number: int, started_at: datetime, deadline_at: datetime,
    *, token: UUID | None = None,
) -> UUID:
    token = token or uuid4()
    lease = started_at + timedelta(seconds=480)
    connection.execute(
        """
        INSERT INTO processing_attempt
            (id, invoice_id, processing_intent_id, processing_run_id, attempt_no, attempt_token,
             claimed_at, lease_expires_at, attempt_deadline_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (uuid4(), run.invoice_id, run.intent_id, run.run_id, number, token, started_at, lease, deadline_at),
    )
    connection.execute(
        """
        UPDATE processing_run SET state = 'claimed', current_attempt_no = %s, current_attempt_token = %s,
            next_attempt_at = NULL, lease_expires_at = %s, attempt_deadline_at = %s
        WHERE id = %s
        """,
        (number, token, lease, deadline_at, run.run_id),
    )
    return token


def _end_claim(
    connection: psycopg.Connection, run: Run, token: UUID, at: datetime,
    *, state: str = "failed_permanent", retry_at: datetime | None = None,
) -> None:
    connection.execute(
        "UPDATE processing_attempt SET state = %s, finished_at = %s WHERE attempt_token = %s",
        (state, at, token),
    )
    connection.execute(
        """
        UPDATE processing_run SET state = %s, current_attempt_token = NULL, lease_expires_at = NULL,
            attempt_deadline_at = NULL, next_attempt_at = %s, finished_at = %s
        WHERE id = %s
        """,
        (state, retry_at, at if retry_at is None else None, run.run_id),
    )


def _clock(connection: psycopg.Connection, seconds: int = 0) -> datetime:
    return connection.execute("SELECT clock_timestamp()").fetchone()[0] + timedelta(seconds=seconds)


def _install_pre_0004(schema: str) -> None:
    predecessor = "0002_async_effects_deletion"
    _migrate("upgrade", predecessor, schema=schema)
    fixture_root = BACKEND / "tests/fixtures/migrations"
    with _connect(schema) as connection:
        assert _head(connection) == predecessor
        connection.execute((fixture_root / "pre_0004.sql").read_text(encoding="utf-8"))
        assert _head(connection) == OLD
        assert connection.execute(
            """
            SELECT data_type, is_nullable, column_default, is_identity, is_generated
            FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = 'queue_publication'
              AND column_name = 'reserved_attempt_no'
            """
        ).fetchone() == ("integer", "YES", None, "NO", "NEVER")
        for table in LEDGERS:
            assert connection.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)


def test_fresh_database_reaches_0004_lifecycle_and_downgrade_is_reversible() -> None:
    with _schema() as schema:
        _migrate("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == NEW
            assert connection.execute("SELECT to_regclass('invoice_lifecycle_decision')").fetchone()[0]
        _migrate("downgrade", OLD, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == OLD
            for table in LEDGERS:
                assert connection.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)
        _migrate("upgrade", NEW, schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == NEW


def test_deployed_0003_rows_and_generation_survive_to_public_head() -> None:
    with _schema() as schema:
        _install_pre_0004(schema)
        with _connect(schema) as connection:
            assert _head(connection) == OLD
            pending, claimed, retry = (_seed(connection) for _ in range(3))
            start = _clock(connection, -30)
            deadline = start + timedelta(seconds=420)
            _claim(connection, claimed, 1, start, deadline)
            token = _claim(connection, retry, 1, start, deadline)
            _end_claim(connection, retry, token, _clock(connection), state="retry_wait", retry_at=_clock(connection, 2))
            for run, generation in ((pending, 0), (retry, 1)):
                connection.execute(
                    """
                    INSERT INTO queue_publication
                        (id, invoice_id, processing_intent_id, publication_sequence, publication_token, reserved_attempt_no)
                    VALUES (%s, %s, %s, 1, %s, %s)
                    """,
                    (uuid4(), run.invoice_id, run.intent_id, uuid4(), generation),
                )
            tracked = ("processing_run", "processing_attempt", "document_asset", "queue_publication")

            def snapshot(reader: psycopg.Connection):
                return [
                    reader.execute(
                        sql.SQL("SELECT * FROM {} ORDER BY id").format(sql.Identifier(table)),
                    ).fetchall()
                    for table in tracked
                ]

            old_rows = snapshot(connection)
        _migrate("upgrade", "head", schema=schema)
        with _connect(schema) as connection:
            assert _head(connection) == "0008_sheets_production_binding"
            assert snapshot(connection) == old_rows
            for table in LEDGERS:
                assert connection.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)
