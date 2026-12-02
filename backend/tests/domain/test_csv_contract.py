from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.domain.csv_contract import CSV_HEADER, CsvRow, eligible_rows, frozen_membership, render_csv
from app.domain.states import InvoiceLifecycle


def row(invoice_id: str, revision: str, **changes) -> CsvRow:
    values = dict(invoice_id=invoice_id, revision_id=revision, lifecycle=InvoiceLifecycle.ACTIVE,
                  accepted_decision=True, unresolved_blocking_finding=False, vendor_name="＝unsafe",
                  invoice_number="INV-1", invoice_date=date(2026, 1, 2), due_date=None,
                  currency="USD", subtotal=Decimal("1.2"), tax=None, total=Decimal("1.2"),
                  approved_at=datetime(2026, 1, 3, 4, 5, tzinfo=timezone.utc))
    values.update(changes)
    return CsvRow(**values)


def test_inv18_csv_selection_membership_and_golden_bytes():
    approved = row("b", "r1")
    newer_candidate = row("b", "r2")
    excluded = row("a", "r3", lifecycle=InvoiceLifecycle.REJECTED)
    selected = eligible_rows([newer_candidate, excluded, approved], {"b": "r1", "a": "r3"})
    assert selected == (approved,)
    assert frozen_membership("snapshot", selected)[0].approved_revision_id == "r1"
    assert CSV_HEADER[0] == "invoice_id"
    assert render_csv(selected, {"USD": 2}) == (b"\xef\xbb\xbf"
        b"invoice_id,vendor_name,invoice_number,invoice_date,due_date,currency,subtotal,tax,total,approved_at\r\n"
        b"b,'=unsafe,INV-1,2026-01-02,,USD,1.20,,1.20,2026-01-03T04:05:00Z\r\n")


def test_csv_rejects_duplicate_members_naive_timestamps_and_invalid_decimals():
    approved = row("b", "r1")
    duplicate = row("b", "r1")
    with pytest.raises(ValueError, match="at most one"):
        eligible_rows([approved, duplicate], {"b": "r1"})
    with pytest.raises(ValueError, match="timezone-aware"):
        render_csv([row("b", "r1", approved_at=datetime(2026, 1, 3, 4, 5))], {"USD": 2})
    with pytest.raises(ValueError, match="finite"):
        render_csv([row("b", "r1", total=Decimal("NaN"))], {"USD": 2})
    with pytest.raises(ValueError, match="minor-unit"):
        render_csv([row("b", "r1", total=Decimal("1.234"))], {"USD": 2})
