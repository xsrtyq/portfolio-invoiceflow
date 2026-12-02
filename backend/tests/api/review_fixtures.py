"""Database setup and seed rows shared by the read-model and review tests.

A plain module, imported as ``api.review_fixtures`` by the test modules that
need it (``tests/conftest.py`` places ``tests/`` on ``sys.path``).  It is not a
pytest plugin and defines no fixture: each test module declares its own
``engine`` fixture around ``migrated_engine``, so nothing here can reach a test
module that did not ask for it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.application.review_commands import ReviewCommandService
from app.persistence.models.core import extraction_revision, invoice, operator_account, workspace
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def migrated_engine() -> Iterator[Engine]:
    """Lend an engine on the explicit test database, migrated to head.

    Skips the calling test before any connection or subprocess when the test
    database is not configured.
    """
    database_url = require_test_database_url()
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND_ROOT, env=os.environ | {"DATABASE_URL": database_url},
        check=True, timeout=60,
    )
    value = sa.create_engine(sqlalchemy_url(database_url), pool_pre_ping=True)
    try:
        yield value
    finally:
        value.dispose()


def seed_review_invoice(engine: Engine) -> tuple[UUID, UUID, UUID, UUID, str]:
    """Insert a fresh workspace, operator and review-required invoice.

    Returns ``(actor_id, invoice_id, revision_id, workspace_id, etag)``.
    """
    workspace_id, actor_id, invoice_id, revision_id = uuid4(), uuid4(), uuid4(), uuid4()
    fields = {"vendor_name": "Acme", "invoice_number": "A-1", "invoice_date": "2026-08-30", "currency": "USD", "total": "12.00"}
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(sa.insert(operator_account).values(id=actor_id, workspace_id=workspace_id, login_name="operator", password_hash="test"))
        connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id, lifecycle="active", review_state="review_required", state_version=1))
        connection.execute(sa.insert(extraction_revision).values(id=revision_id, invoice_id=invoice_id, revision_sequence=1, origin="human", run_id=None, fields=fields, normalized_vendor_name="acme", normalized_invoice_number="a-1"))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(current_revision_id=revision_id))
        row = connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).mappings().one()
        etag = ReviewCommandService(engine)._etag(connection, row)
    return actor_id, invoice_id, revision_id, workspace_id, etag
