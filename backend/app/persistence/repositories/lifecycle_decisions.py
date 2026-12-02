"""Append-only access to the invoice-level lifecycle decision authority."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.persistence.models.review import invoice_lifecycle_decision


def append_lifecycle_decision(
    connection: Connection,
    *,
    decision_id: UUID,
    workspace_id: UUID,
    invoice_id: UUID,
    actor_id: UUID,
    decision: Literal["reject", "reopen"],
    reason: str,
    resulting_state_version: int,
    revision_id: UUID | None = None,
) -> UUID:
    """Append a decision to the caller's locked invoice transaction.

    The caller validates lifecycle and applies the version CAS, audit and
    receipt in that transaction. Reasons are stored only in the decision.
    """
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValueError("decision reason must be nonblank and contain 1 to 1000 characters")
    connection.execute(sa.insert(invoice_lifecycle_decision).values(
        id=decision_id,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        actor_id=actor_id,
        revision_id=revision_id,
        decision=decision,
        reason=reason,
        resulting_state_version=resulting_state_version,
    ))
    return decision_id
