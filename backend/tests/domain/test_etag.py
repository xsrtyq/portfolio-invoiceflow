from dataclasses import replace
import re

import pytest

from app.domain.etag import InvoiceEtagContext, invoice_etag
from app.domain.states import InvoiceLifecycle, ReviewState


def _context() -> InvoiceEtagContext:
    return InvoiceEtagContext(
        invoice_id="invoice-1",
        state_version=1,
        current_revision_id="revision-1",
        duplicate_evidence_hash="evidence-1",
        review_state=ReviewState.APPROVED_MANUAL,
        lifecycle=InvoiceLifecycle.ACTIVE,
        deletion_state="not_requested",
    )


def test_invoice_etag_is_strong_opaque_quoted_and_deterministic() -> None:
    etag = invoice_etag(_context())
    assert etag == invoice_etag(_context())
    assert re.fullmatch(r'"ifv1-[0-9a-f]{64}"', etag)
    assert not etag.startswith("W/")


@pytest.mark.parametrize(
    "change",
    [
        {"invoice_id": "invoice-2"},
        {"state_version": 2},
        {"current_revision_id": "revision-2"},
        {"duplicate_evidence_hash": "evidence-2"},
        {"review_state": ReviewState.APPROVED_AUTO},
        {"lifecycle": InvoiceLifecycle.REJECTED},
        {"deletion_state": "deletion_pending"},
    ],
)
def test_each_frozen_etag_input_independently_changes_value(change: dict[str, object]) -> None:
    assert invoice_etag(_context()) != invoice_etag(replace(_context(), **change))
