"""Explicit SQLAlchemy Core access for invoice aggregate locks and CAS updates."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.models.core import extraction_revision, invoice


class InvoiceCasOutcome(StrEnum):
    """Stable persistence outcomes for an invoice state-version write."""

    APPLIED = "applied"
    STALE = "stale"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class InvoiceCasResult:
    outcome: InvoiceCasOutcome
    invoice: RowMapping | None = None

    @property
    def applied(self) -> bool:
        return self.outcome is InvoiceCasOutcome.APPLIED


_MUTABLE_COLUMNS = frozenset(
    {
        "lifecycle",
        "review_state",
        "current_revision_id",
        "approved_revision_id",
    }
)
_REVISION_POINTER_COLUMNS = frozenset({"current_revision_id", "approved_revision_id"})


def read_invoice(
    connection: Connection,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
) -> RowMapping | None:
    """Read one invoice only when it belongs to ``workspace_id``."""
    statement = sa.select(invoice).where(
        invoice.c.id == invoice_id,
        invoice.c.workspace_id == workspace_id,
    )
    return connection.execute(statement).mappings().one_or_none()


def lock_invoice(
    connection: Connection,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
) -> RowMapping | None:
    """Lock and read one workspace-owned invoice for the caller's transaction."""
    statement = (
        sa.select(invoice)
        .where(
            invoice.c.id == invoice_id,
            invoice.c.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    return connection.execute(statement).mappings().one_or_none()


def cas_update_invoice(
    connection: Connection,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
    expected_state_version: int,
    changes: Mapping[str, Any],
) -> InvoiceCasResult:
    """Apply one state-version guarded aggregate update.

    The caller owns domain predicate validation.  This helper only protects
    workspace ownership, revision-pointer ownership, and optimistic update
    semantics.  A zero-row update is resolved to a stable ``stale`` or
    ``not_found`` outcome before returning.
    """
    unknown_columns = set(changes).difference(_MUTABLE_COLUMNS)
    if unknown_columns:
        raise ValueError(f"invoice changes contain immutable or unknown columns: {sorted(unknown_columns)}")
    if not changes:
        raise ValueError("invoice changes cannot be empty")
    if (
        not isinstance(expected_state_version, int)
        or isinstance(expected_state_version, bool)
        or expected_state_version < 0
    ):
        raise ValueError("expected_state_version must be a non-negative integer")

    current = lock_invoice(
        connection,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
    )
    if current is None:
        return InvoiceCasResult(InvoiceCasOutcome.NOT_FOUND)
    if current["state_version"] != expected_state_version:
        return InvoiceCasResult(InvoiceCasOutcome.STALE, current)

    _validate_revision_pointers(
        connection,
        invoice_id=invoice_id,
        changes=changes,
    )

    values = dict(changes)
    values.update(
        state_version=invoice.c.state_version + 1,
        updated_at=sa.func.now(),
    )
    statement = (
        sa.update(invoice)
        .where(
            invoice.c.id == invoice_id,
            invoice.c.workspace_id == workspace_id,
            invoice.c.state_version == expected_state_version,
        )
        .values(**values)
        .returning(*invoice.c)
    )
    updated = connection.execute(statement).mappings().one_or_none()
    if updated is not None:
        return InvoiceCasResult(InvoiceCasOutcome.APPLIED, updated)

    current = read_invoice(
        connection,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
    )
    if current is None:
        return InvoiceCasResult(InvoiceCasOutcome.NOT_FOUND)
    return InvoiceCasResult(InvoiceCasOutcome.STALE, current)


def _validate_revision_pointers(
    connection: Connection,
    *,
    invoice_id: UUID,
    changes: Mapping[str, Any],
) -> None:
    for column_name in _REVISION_POINTER_COLUMNS.intersection(changes):
        revision_id = changes[column_name]
        if revision_id is None:
            continue
        belongs_to_invoice = connection.execute(
            sa.select(extraction_revision.c.id).where(
                extraction_revision.c.id == revision_id,
                extraction_revision.c.invoice_id == invoice_id,
            )
        ).scalar_one_or_none()
        if belongs_to_invoice is None:
            raise ValueError(f"{column_name} must reference a revision of the invoice")
