"""Classify a read against the immutable Sheets effect without a write capability."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID

from .base import (
    EFFECT_ID_COLUMN,
    INVOICE_ID_COLUMN,
    REVISION_ID_COLUMN,
    TECHNICAL_COLUMNS,
    SheetsCell,
    SheetsReadResult,
)


_BUSINESS_FIELDS = (
    "vendor_name", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "total",
)
_SHA256 = re.compile(r"[a-f0-9]{64}")


class ReadOutcome(StrEnum):
    MATCHED = "matched"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ReadObservation:
    outcome: ReadOutcome
    failure_category: str | None = None
    remote_invoice_id: UUID | None = None
    remote_revision_id: UUID | None = None
    remote_effect_id: str | None = None
    remote_payload_hash: str | None = None


@dataclass(frozen=True)
class ExpectedSheetsRow:
    invoice_id: UUID
    revision_id: UUID
    effect_id: str
    payload_hash: str
    cells: Mapping[str, SheetsCell]


def expected_sheets_row(
    *,
    invoice_id: UUID,
    revision_id: UUID,
    effect_id: str,
    payload_hash: str,
    mapping: Mapping[str, str],
    fields: Mapping[str, SheetsCell],
    approved_at: datetime,
) -> ExpectedSheetsRow | None:
    """Resolve mapped values from the stored revision and original approval."""
    columns = set(mapping.values())
    if len(columns) != len(mapping) or columns & TECHNICAL_COLUMNS:
        return None
    values: dict[str, SheetsCell] = {field: fields.get(field) for field in _BUSINESS_FIELDS}
    values["invoice_id"] = str(invoice_id)
    values["approved_at"] = approved_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if values.keys() != mapping.keys():
        return None
    cells = {column: values[field] for field, column in mapping.items()}
    cells.update({
        INVOICE_ID_COLUMN: str(invoice_id),
        REVISION_ID_COLUMN: str(revision_id),
        EFFECT_ID_COLUMN: effect_id,
    })
    return ExpectedSheetsRow(invoice_id, revision_id, effect_id, payload_hash, MappingProxyType(cells))


def classify_read(expected: ExpectedSheetsRow | None, read: SheetsReadResult) -> ReadObservation:
    if expected is None:
        return ReadObservation(ReadOutcome.UNKNOWN, "MAPPING")
    if read.failure_category is not None:
        return ReadObservation(ReadOutcome.UNKNOWN, read.failure_category)
    if not read.rows:
        return ReadObservation(ReadOutcome.UNKNOWN)
    if len(read.rows) != 1:
        return ReadObservation(ReadOutcome.CONFLICT, "REMOTE_CONFLICT")

    row = read.rows[0]
    matches = (
        row.invoice_id == expected.invoice_id
        and row.revision_id == expected.revision_id
        and row.effect_id == expected.effect_id
        and row.payload_hash == expected.payload_hash
        and all(row.cells.get(column) == value for column, value in expected.cells.items())
    )
    return ReadObservation(
        ReadOutcome.MATCHED if matches else ReadOutcome.CONFLICT,
        failure_category=None if matches else "REMOTE_CONFLICT",
        remote_invoice_id=row.invoice_id if isinstance(row.invoice_id, UUID) else None,
        remote_revision_id=row.revision_id if isinstance(row.revision_id, UUID) else None,
        remote_effect_id=_safe_digest(row.effect_id),
        remote_payload_hash=_safe_digest(row.payload_hash),
    )


def _safe_digest(value: str | None) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None
