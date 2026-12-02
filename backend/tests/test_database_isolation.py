"""PostgreSQL-backed tests may only reach an explicitly allocated database."""

from __future__ import annotations

from configparser import ConfigParser
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from isolated_postgres import (
    CLOSED_DATABASE_URL,
    TEST_DATABASE_ENV,
    configured_test_database_url,
    isolate_runtime_database_variables,
)


TESTS_ROOT = Path(__file__).resolve().parent
RUNTIME_ONLY = {
    "DATABASE_URL": "postgresql://runtime:secret@runtime.invalid/runtime",
    "INVOICEFLOW_DATABASE_URL": "postgresql+psycopg://runtime:secret@runtime.invalid/runtime",
}


def test_runtime_variables_never_select_the_test_database() -> None:
    assert configured_test_database_url(RUNTIME_ONLY) is None
    assert configured_test_database_url({**RUNTIME_ONLY, TEST_DATABASE_ENV: "  "}) is None


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("postgresql://u:p@127.0.0.1:5/db", "postgresql://u:p@127.0.0.1:5/db?connect_timeout=5"),
        ("postgresql+psycopg://u:p@127.0.0.1:5/db", "postgresql://u:p@127.0.0.1:5/db?connect_timeout=5"),
        (
            "postgresql://u:p%40q@127.0.0.1:5/db?options=-csearch_path%3Dprivate",
            "postgresql://u:p%40q@127.0.0.1:5/db?options=-csearch_path%3Dprivate&connect_timeout=5",
        ),
        ("postgresql://u:p@127.0.0.1:5/db?connect_timeout=1", "postgresql://u:p@127.0.0.1:5/db?connect_timeout=1"),
    ],
)
def test_explicit_database_keeps_its_identity_and_gets_a_bounded_connect(supplied: str, expected: str) -> None:
    assert configured_test_database_url({TEST_DATABASE_ENV: supplied}) == expected


def test_malformed_explicit_database_is_rejected_without_echoing_it() -> None:
    with pytest.raises(ValueError) as rejected:
        configured_test_database_url({TEST_DATABASE_ENV: "mysql://user:secret@db.invalid/name"})
    assert "secret" not in str(rejected.value)
    assert TEST_DATABASE_ENV in str(rejected.value)


@pytest.mark.parametrize(
    ("explicit", "expected"),
    [
        ({}, CLOSED_DATABASE_URL),
        ({TEST_DATABASE_ENV: "mysql://user:secret@db.invalid/name"}, CLOSED_DATABASE_URL),
        (
            {TEST_DATABASE_ENV: "postgresql://u:p@127.0.0.1:5/db"},
            "postgresql://u:p@127.0.0.1:5/db?connect_timeout=5",
        ),
    ],
)
def test_process_boundary_replaces_ambient_runtime_settings(explicit: dict[str, str], expected: str) -> None:
    environment = {**RUNTIME_ONLY, **explicit, "UNRELATED": "kept"}
    isolate_runtime_database_variables(environment)
    assert environment == {**explicit, "UNRELATED": "kept", "DATABASE_URL": expected}


def test_this_process_runs_inside_the_boundary() -> None:
    assert "INVOICEFLOW_DATABASE_URL" not in os.environ
    assert os.environ["DATABASE_URL"] == (
        configured_test_database_url(os.environ) or CLOSED_DATABASE_URL
    )


def test_no_test_module_carries_the_development_database_address() -> None:
    # ``alembic.ini`` holds the Compose development database that an
    # unconfigured ``alembic`` command, and formerly these tests, would reach.
    configuration = ConfigParser(interpolation=None)
    configuration.read(TESTS_ROOT.parent / "alembic.ini", encoding="utf-8")
    development_port = urlsplit(configuration["alembic"]["sqlalchemy.url"]).port
    assert development_port is not None
    carriers = {
        path.relative_to(TESTS_ROOT).as_posix()
        for path in TESTS_ROOT.rglob("*.py")
        if f":{development_port}/" in path.read_text(encoding="utf-8")
    }
    assert carriers == set()
