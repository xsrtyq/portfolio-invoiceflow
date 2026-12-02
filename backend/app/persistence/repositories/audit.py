"""Safe, append-only audit writes including the T08 extension columns."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.models.core import timestamp_type, uuid_type


# Migration 0001 creates the review model's original table directly from
# metadata. Share this projection for reads and writes on schemas from 0002 on.
audit_event_with_refs = sa.table(
    "audit_event",
    sa.column("id", uuid_type),
    sa.column("workspace_id", uuid_type),
    sa.column("invoice_id", uuid_type),
    sa.column("actor_id", uuid_type),
    sa.column("actor_origin", sa.String(16)),
    sa.column("action", sa.String(100)),
    sa.column("result", sa.String(64)),
    sa.column("safe_detail", postgresql.JSONB(astext_type=sa.Text())),
    sa.column("occurred_at", timestamp_type),
    sa.column("run_id", uuid_type),
    sa.column("effect_id", sa.CHAR(64)),
)


def append_audit_event(
    connection: Connection,
    *,
    event_id: UUID,
    workspace_id: UUID,
    actor_origin: str,
    action: str,
    result: str,
    safe_detail: Mapping[str, Any] | None = None,
    invoice_id: UUID | None = None,
    actor_id: UUID | None = None,
    run_id: UUID | None = None,
    effect_id: str | None = None,
    occurred_at: datetime | None = None,
) -> RowMapping:
    """Append one audit event using only safe structured detail.

    ``run_id`` and ``effect_id`` map to the nullable physical columns added by
    migration 0002.  This helper does not commit; it participates in the
    caller's single transaction with aggregate changes and command receipts.
    """
    if safe_detail is not None and not isinstance(safe_detail, Mapping):
        raise TypeError("safe_detail must be a mapping or None")
    if effect_id is not None and (len(effect_id) != 64 or any(char not in "0123456789abcdef" for char in effect_id)):
        raise ValueError("effect_id must be a 64-character lowercase SHA-256 hex value")

    values = dict(
        id=event_id,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        actor_id=actor_id,
        actor_origin=actor_origin,
        action=action,
        result=result,
        safe_detail=dict(safe_detail or {}),
        run_id=run_id,
        effect_id=effect_id,
    )
    if occurred_at is not None:
        values["occurred_at"] = occurred_at
    statement = sa.insert(audit_event_with_refs).values(**values).returning(*audit_event_with_refs.c)
    return connection.execute(statement).mappings().one()
