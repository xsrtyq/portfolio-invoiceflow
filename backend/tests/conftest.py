"""Database boundary for the whole backend test process.

Loaded before any test module beneath ``tests/`` is imported, so no module can
observe an ambient runtime database setting.  See ``isolated_postgres``.
"""

from __future__ import annotations

import os

import pytest

from isolated_postgres import configured_test_database_url, isolate_runtime_database_variables


isolate_runtime_database_variables(os.environ)


def pytest_configure(config: pytest.Config) -> None:
    try:
        configured_test_database_url(os.environ)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
