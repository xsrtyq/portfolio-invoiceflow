"""Strong opaque invoice ETags for stale-context protection."""

from __future__ import annotations

from dataclasses import dataclass

from .identities import canonical_hash
from .states import InvoiceLifecycle, ReviewState


@dataclass(frozen=True)
class InvoiceEtagContext:
    invoice_id: str
    state_version: int
    current_revision_id: str | None
    duplicate_evidence_hash: str | None
    review_state: ReviewState
    lifecycle: InvoiceLifecycle
    deletion_state: str


def invoice_etag(context: InvoiceEtagContext) -> str:
    """Return a quoted, strong, opaque deterministic ETag for an invoice read."""
    digest = canonical_hash("invoiceflow.invoice-etag.v1", context)
    return f'"ifv1-{digest}"'
