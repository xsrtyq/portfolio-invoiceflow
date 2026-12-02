from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.cli import provision_operator as provision_cli
from app.core.config import load_settings
from app.persistence.models.core import operator_account, session, workspace
from app.security.csrf import token_digest
from app.security.sessions import InvalidCredentialsError, SessionSecurityService
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
SLUG = "configured-workspace"
LOGIN = "operator"
PASSWORD = "disposable-first-secret"
ROTATED_PASSWORD = "disposable-rotated-secret"
ORIGIN = "http://localhost:5173"


@pytest.fixture
def migrated_empty_engine() -> Iterator[Engine]:
    database_url = require_test_database_url()
    schema = f"provision_test_{uuid4().hex}"
    admin = sa.create_engine(sqlalchemy_url(database_url))
    engine = sa.create_engine(
        admin.url.update_query_dict({"options": f"-csearch_path={schema}"})
    )
    try:
        with admin.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
        subprocess.run(
            [sys.executable, "-B", "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
            cwd=BACKEND_ROOT,
            env=os.environ | {"DATABASE_URL": database_url, "PGOPTIONS": f"-csearch_path={schema}"},
            check=True,
            timeout=60,
        )
        yield engine
    finally:
        engine.dispose()
        try:
            with admin.begin() as connection:
                connection.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
        finally:
            admin.dispose()


def _read_authority(engine: Engine):
    with engine.connect() as connection:
        return (
            connection.execute(sa.select(workspace).order_by(workspace.c.slug)).mappings().all(),
            connection.execute(sa.select(operator_account).order_by(operator_account.c.workspace_id)).mappings().all(),
        )


def _run_cli(
    engine: Engine, password: str, *, login: str = " Operator ",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "app.cli.provision_operator",
         "--login-name", login, "--password-env", "PROVISION_TEST_SECRET"],
        cwd=BACKEND_ROOT,
        env=os.environ | {
            "INVOICEFLOW_DATABASE_URL": engine.url.render_as_string(hide_password=False),
            "INVOICEFLOW_AUTH_WORKSPACE_SLUG": SLUG,
            "PROVISION_TEST_SECRET": password,
        },
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )


def _provision(engine: Engine, slug: str, *, login: str = LOGIN, password: str = PASSWORD) -> None:
    provision_cli.provision_operator(
        database_url=engine.url.render_as_string(hide_password=False),
        workspace_slug=slug,
        login_name=login,
        password=password,
    )


def test_deployment_cli_creates_one_workspace_and_rotates_existing_operator(migrated_empty_engine):
    engine = migrated_empty_engine
    service = SessionSecurityService(
        engine,
        load_settings({
            "INVOICEFLOW_DATABASE_URL": engine.url.render_as_string(hide_password=False),
            "INVOICEFLOW_AUTH_WORKSPACE_SLUG": SLUG,
        }),
    )

    def login(password: str):
        return service.login(
            origin=ORIGIN, operator_identifier="Operator", password=password, source_ip="127.0.0.1",
        )

    with pytest.raises(InvalidCredentialsError):
        login(PASSWORD)
    assert _read_authority(engine) == ([], [])

    _run_cli(engine, PASSWORD)

    workspaces, operators = _read_authority(engine)
    workspace_row, = workspaces
    operator_row, = operators
    assert workspace_row["slug"] == SLUG
    assert operator_row["workspace_id"] == workspace_row["id"]
    assert operator_row["login_name"] == LOGIN
    assert operator_row["active"]
    assert operator_row["password_hash"].startswith("$argon2id$")
    first_session = login(PASSWORD)
    assert first_session.session.operator_id == operator_row["id"]
    with engine.connect() as connection:
        assert connection.scalar(sa.select(session.c.token_digest)) == token_digest(first_session.cookie_value)

    _run_cli(engine, ROTATED_PASSWORD)

    after_workspaces, after_operators = _read_authority(engine)
    after_operator, = after_operators
    assert after_workspaces == workspaces
    assert after_operator["id"] == operator_row["id"]
    assert after_operator["created_at"] == operator_row["created_at"]
    assert after_operator["workspace_id"] == workspace_row["id"]
    assert after_operator["password_hash"] != operator_row["password_hash"]
    with pytest.raises(InvalidCredentialsError):
        login(PASSWORD)
    assert login(ROTATED_PASSWORD).session.operator_id == operator_row["id"]


@pytest.mark.parametrize("slugs", [("another-workspace",), (SLUG, "another-workspace")])
def test_rejects_wrong_or_multiple_workspaces_without_changes(migrated_empty_engine, slugs):
    engine = migrated_empty_engine
    with engine.begin() as connection:
        for slug in slugs:
            workspace_id = uuid4()
            connection.execute(sa.insert(workspace).values(id=workspace_id, slug=slug))
            connection.execute(sa.insert(operator_account).values(
                id=uuid4(), workspace_id=workspace_id, login_name=LOGIN, password_hash="existing-hash",
            ))
    before = _read_authority(engine)

    with pytest.raises(RuntimeError, match="configured workspace is not available|multiple workspaces"):
        _provision(engine, SLUG, password=ROTATED_PASSWORD)

    assert _read_authority(engine) == before


def test_operator_write_failure_rolls_back_new_workspace(migrated_empty_engine):
    engine = migrated_empty_engine
    with engine.begin() as connection:
        connection.execute(sa.text(
            "ALTER TABLE operator_account ADD CONSTRAINT provision_test_rejected_login "
            "CHECK (login_name <> 'rejected')"
        ))

    with pytest.raises(subprocess.CalledProcessError) as error:
        _run_cli(engine, PASSWORD, login="rejected")

    assert error.value.stderr.strip() == "operator provisioning failed in the database"
    assert _read_authority(engine) == ([], [])
    _provision(engine, SLUG)
    workspaces, operators = _read_authority(engine)
    assert len(workspaces) == len(operators) == 1


@pytest.mark.parametrize("second_slug", [SLUG, "another-workspace"])
def test_concurrent_first_provisions_serialize(migrated_empty_engine, monkeypatch, second_slug):
    engine = migrated_empty_engine
    first_wrote = Event()
    release_first = Event()
    first_name = f"provision-first-{uuid4().hex}"
    second_name = f"provision-second-{uuid4().hex}"
    create_engine = provision_cli.create_engine

    def hold_uncommitted_operator(_conn, _cursor, statement, _params, _context, _many):
        if statement.startswith("INSERT INTO operator_account"):
            first_wrote.set()
            assert release_first.wait(timeout=15), "first provision was never released"

    def track_first_engine(database_url, **kwargs):
        writer = create_engine(database_url, **kwargs)
        if writer.url.query.get("application_name") == first_name:
            sa.event.listen(writer, "after_cursor_execute", hold_uncommitted_operator)
        return writer

    def provision(name: str, slug: str, login: str, password: str) -> None:
        database_url = engine.url.update_query_dict({"application_name": name})
        provision_cli.provision_operator(
            database_url=database_url.render_as_string(hide_password=False),
            workspace_slug=slug,
            login_name=login,
            password=password,
        )

    monkeypatch.setattr(provision_cli, "create_engine", track_first_engine)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(provision, first_name, SLUG, LOGIN, PASSWORD)
        try:
            assert first_wrote.wait(timeout=8), "first provision never staged its operator"
            second = pool.submit(provision, second_name, second_slug, "second-operator", ROTATED_PASSWORD)
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    is_blocked = connection.scalar(sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity AS first "
                        "CROSS JOIN pg_stat_activity AS second "
                        "WHERE first.application_name = :first_name "
                        "AND second.application_name = :second_name "
                        "AND first.pid = ANY(pg_blocking_pids(second.pid)))"
                    ), {"first_name": first_name, "second_name": second_name})
                    if is_blocked:
                        break
                    sleep(0.02)
                assert is_blocked, "PostgreSQL never observed the second provision waiting on the first"
        finally:
            release_first.set()
        first.result(timeout=5)
        if second_slug == SLUG:
            second.result(timeout=5)
        else:
            with pytest.raises(RuntimeError, match="configured workspace is not available"):
                second.result(timeout=5)

    workspaces, operators = _read_authority(engine)
    workspace_row, = workspaces
    operator_row, = operators
    assert workspace_row["slug"] == SLUG
    assert operator_row["workspace_id"] == workspace_row["id"]
    assert operator_row["login_name"] == ("second-operator" if second_slug == SLUG else LOGIN)
