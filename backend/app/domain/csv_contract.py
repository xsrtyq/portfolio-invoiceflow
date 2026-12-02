"""Pure, byte-stable CSV snapshot selection and rendering rules."""

from __future__ import annotations

import csv
import io
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Iterable, Mapping

from .states import InvoiceLifecycle


CSV_HEADER = (
    "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
    "currency", "subtotal", "tax", "total", "approved_at",
)
_FORMULA_PREFIXES = frozenset({"=", "+", "-", "@", "\t", "\r"})


@dataclass(frozen=True)
class CsvSnapshotMembership:
    csv_snapshot_id: str
    invoice_id: str
    approved_revision_id: str


@dataclass(frozen=True)
class CsvRow:
    invoice_id: str
    revision_id: str
    lifecycle: InvoiceLifecycle
    accepted_decision: bool
    unresolved_blocking_finding: bool
    vendor_name: str
    invoice_number: str
    invoice_date: date
    due_date: date | None
    currency: str
    subtotal: Decimal | None
    tax: Decimal | None
    total: Decimal
    approved_at: datetime


def eligible_rows(rows: Iterable[CsvRow], current_approved_revisions: Mapping[str, str | None]) -> tuple[CsvRow, ...]:
    eligible = [
        row for row in rows
        if row.lifecycle is InvoiceLifecycle.ACTIVE
        and current_approved_revisions.get(row.invoice_id) == row.revision_id
        and row.accepted_decision
        and not row.unresolved_blocking_finding
    ]
    invoice_ids = [row.invoice_id for row in eligible]
    if len(invoice_ids) != len(set(invoice_ids)):
        raise ValueError("a CSV snapshot may contain at most one row per invoice")
    return tuple(sorted(eligible, key=lambda row: (row.approved_at, row.invoice_id)))


def frozen_membership(csv_snapshot_id: str, rows: Iterable[CsvRow]) -> tuple[CsvSnapshotMembership, ...]:
    return tuple(CsvSnapshotMembership(csv_snapshot_id, row.invoice_id, row.revision_id) for row in rows)


def _safe_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return "'" + normalized if normalized and normalized[0] in _FORMULA_PREFIXES else normalized


def _decimal(value: Decimal | None, scale: int) -> str:
    if value is None:
        return ""
    if not value.is_finite():
        raise ValueError("CSV decimals must be finite")
    if -value.as_tuple().exponent > scale:
        raise ValueError("CSV decimal exceeds the currency minor-unit scale")
    return f"{value:.{scale}f}"


def render_csv(rows: Iterable[CsvRow], currency_scales: Mapping[str, int]) -> bytes:
    """Render RFC-4180 CRLF, UTF-8-BOM CSV using already-frozen membership rows."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    for row in rows:
        if row.currency not in currency_scales:
            raise ValueError("currency requires versioned minor-unit metadata")
        if row.approved_at.tzinfo is None or row.approved_at.utcoffset() is None:
            raise ValueError("CSV timestamps must be timezone-aware")
        timestamp = row.approved_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        writer.writerow((
            row.invoice_id, _safe_text(row.vendor_name), _safe_text(row.invoice_number),
            row.invoice_date.isoformat(), "" if row.due_date is None else row.due_date.isoformat(),
            row.currency, _decimal(row.subtotal, currency_scales[row.currency]),
            _decimal(row.tax, currency_scales[row.currency]), _decimal(row.total, currency_scales[row.currency]), timestamp,
        ))
    return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")
