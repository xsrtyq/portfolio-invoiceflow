"""Translate the frozen approved facts into the domain CSV representation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any

from app.domain.csv_contract import CsvRow, render_csv
from app.domain.currency import currency_metadata, parse_decimal
from app.domain.states import InvoiceLifecycle


def render_exact_contract(selected: Iterable[Mapping[str, Any]]) -> bytes:
    rows = []
    for selection in selected:
        fields = selection["fields"]
        vendor, number = fields["vendor_name"], fields["invoice_number"]
        if not isinstance(vendor, str) or not isinstance(number, str):
            raise ValueError("approved CSV text fields must be strings")
        rows.append(
            CsvRow(
                invoice_id=str(selection["invoice_id"]),
                revision_id=str(selection["revision_id"]),
                lifecycle=InvoiceLifecycle.ACTIVE,
                accepted_decision=True,
                unresolved_blocking_finding=False,
                vendor_name=vendor,
                invoice_number=number,
                invoice_date=date.fromisoformat(fields["invoice_date"]),
                due_date=None
                if fields.get("due_date") is None
                else date.fromisoformat(fields["due_date"]),
                currency=fields["currency"],
                subtotal=None
                if fields.get("subtotal") is None
                else parse_decimal(fields["subtotal"]),
                tax=None if fields.get("tax") is None else parse_decimal(fields["tax"]),
                total=parse_decimal(fields["total"]),
                approved_at=selection["approved_at"],
            )
        )
    scales = {
        currency: currency_metadata(currency).minor_units
        for currency in {row.currency for row in rows}
    }
    return render_csv(rows, scales)
