"""The only way backend tests obtain a PostgreSQL database.

PostgreSQL-backed tests truncate authority tables, rewrite ``alembic_version``
and run ``alembic downgrade base``.  Their target is therefore selected by one
explicit variable naming a disposable database, never by a runtime variable or
a built-in address.  Without it they skip before opening a connection.

``tests/conftest.py`` imports this module, which is what places ``tests/`` on
``sys.path`` for the test modules that import it by its top-level name.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import os
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import pytest


TEST_DATABASE_ENV = "INVOICEFLOW_TEST_DATABASE_URL"
RUNTIME_DATABASE_ENVS = ("INVOICEFLOW_DATABASE_URL", "DATABASE_URL")
# Refused on every host; the bounded wait keeps a refused connect from blocking.
CLOSED_DATABASE_URL = (
    "postgresql://tests-disabled@127.0.0.1:1/set-INVOICEFLOW_TEST_DATABASE_URL"
    "?connect_timeout=1"
)
_CONNECT_TIMEOUT_SECONDS = 5
_SKIP_REASON = f"requires an explicitly allocated disposable PostgreSQL in {TEST_DATABASE_ENV}"


def configured_test_database_url(environ: Mapping[str, str]) -> str | None:
    """Return the explicit test database as a libpq URL, or ``None`` when unset.

    Runtime variables are deliberately not consulted.  A connect timeout is
    added when the caller gave none: a loopback address without a listener can
    otherwise block a psycopg connect indefinitely instead of failing.
    """
    value = environ.get(TEST_DATABASE_ENV, "").strip()
    if not value:
        return None
    if value.startswith("postgresql+psycopg://"):
        value = "postgresql://" + value[len("postgresql+psycopg://"):]
    if not value.startswith("postgresql://"):
        # The value may carry a password and is never echoed.
        raise ValueError(f"{TEST_DATABASE_ENV} must be a postgresql:// URL")
    parts = urlsplit(value)
    if "connect_timeout" not in dict(parse_qsl(parts.query, keep_blank_values=True)):
        timeout = f"connect_timeout={_CONNECT_TIMEOUT_SECONDS}"
        parts = parts._replace(query=f"{parts.query}&{timeout}" if parts.query else timeout)
    return urlunsplit(parts)


def isolate_runtime_database_variables(environ: MutableMapping[str, str]) -> None:
    """Stop ambient runtime database settings from reaching any test.

    Inside the test process ``DATABASE_URL`` names the explicit test database
    or an address that refuses connections, and ``INVOICEFLOW_DATABASE_URL`` is
    absent.  A test that still reads a runtime variable, and every subprocess
    inheriting this environment, can then reach nothing but the test database.
    A malformed explicit value closes the boundary too; ``conftest`` reports it.
    """
    try:
        explicit = configured_test_database_url(environ)
    except ValueError:
        explicit = None
    for name in RUNTIME_DATABASE_ENVS:
        environ.pop(name, None)
    environ["DATABASE_URL"] = explicit or CLOSED_DATABASE_URL


def require_test_database_url() -> str:
    """Return the libpq URL of the explicit test database, or skip the caller."""
    database_url = configured_test_database_url(os.environ)
    if database_url is None:
        pytest.skip(_SKIP_REASON, allow_module_level=True)
    return database_url


def sqlalchemy_url(database_url: str) -> str:
    """Render a libpq URL from this module for SQLAlchemy's psycopg dialect."""
    return database_url.replace("postgresql://", "postgresql+psycopg://", 1)
