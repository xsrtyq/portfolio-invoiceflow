"""Append-only human extraction revision persistence helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.models.core import extraction_revision
from app.persistence.repositories.invoices import lock_invoice


def append_human_revision(
    connection: Connection,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
    revision_id: UUID,
    fields: Mapping[str, Any],
    normalized_vendor_name: str | None = None,
    normalized_invoice_number: str | None = None,
) -> RowMapping | None:
    """Append a human revision with the next sequence under the invoice lock.

    ``None`` means the invoice was not found in the supplied workspace.  The
    caller can subsequently use ``cas_update_invoice`` in the same transaction
    to advance the current pointer and aggregate version.
    """
    locked_invoice = lock_invoice(
        connection,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
    )
    if locked_invoice is None:
        return None

    next_sequence = connection.execute(
        sa.select(sa.func.coalesce(sa.func.max(extraction_revision.c.revision_sequence), 0) + 1)
        .where(extraction_revision.c.invoice_id == invoice_id)
    ).scalar_one()
    statement = (
        sa.insert(extraction_revision)
        .values(
            id=revision_id,
            invoice_id=invoice_id,
            revision_sequence=next_sequence,
            origin="human",
            run_id=None,
            fields=dict(fields),
            normalized_vendor_name=normalized_vendor_name,
            normalized_invoice_number=normalized_invoice_number,
        )
        .returning(*extraction_revision.c)
    )
    return connection.execute(statement).mappings().one()
