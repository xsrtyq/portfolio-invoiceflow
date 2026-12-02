"""Shared persisted authority for invoice read and review preconditions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.application.read_contracts import etag_from_snapshot
from app.domain.validation import InvoiceFields, ValidationInput, validate_invoice
from app.persistence.models.core import document_asset, extraction_revision
from app.persistence.models.review import duplicate_disposition, review_decision, validation_finding


@dataclass(frozen=True)
class ApprovedContext:
    revision_id: UUID | None = None
    fields: dict[str, Any] | None = None
    decision_id: UUID | None = None
    approved_at: datetime | None = None
    reason: str | None = None
    revision_sequence: int | None = None

    @property
    def eligible(self) -> bool:
        return self.reason is None


def current_duplicate(connection, row):
    return _revision_duplicate(connection, row["id"], row["current_revision_id"])


def _revision_duplicate(
    connection: Connection, invoice_id: UUID, revision_id: UUID | None,
) -> RowMapping | None:
    if revision_id is None:
        return None
    return connection.execute(sa.select(validation_finding).where(
        validation_finding.c.invoice_id == invoice_id,
        validation_finding.c.revision_id == revision_id,
        validation_finding.c.finding_type == "possible_duplicate",
    ).order_by(
        validation_finding.c.created_at.desc(), validation_finding.c.id.desc(),
    ).limit(1)).mappings().one_or_none()


def invoice_authority_etag(connection, row):
    duplicate = current_duplicate(connection, row)
    retention = connection.execute(sa.select(document_asset.c.retention_state).where(
        document_asset.c.invoice_id == row["id"]
    )).scalar_one_or_none()
    return etag_from_snapshot(row, duplicate_evidence_hash=duplicate["evidence_hash"] if duplicate else None,
                              deletion_state=retention or "missing")


def approval_block_reason(connection, row):
    revision_id = row["current_revision_id"]
    if row["lifecycle"] != "active" or revision_id is None:
        return "APPROVAL_BLOCKED"
    revision = _read_revision(connection, row["id"], revision_id)
    fields = revision["fields"] if revision is not None else None
    return _revision_block_reason(connection, row["id"], revision_id, fields)


def approved_context(
    connection: Connection,
    invoice_row: Mapping[str, Any],
    *,
    revision_id: UUID | None = None,
) -> ApprovedContext:
    """Resolve an active revision from its approved pointer, accepted decision and findings."""
    approved = invoice_row["approved_revision_id"]
    if (
        invoice_row["lifecycle"] != "active"
        or approved is None
        or (revision_id is not None and approved != revision_id)
    ):
        return ApprovedContext(reason="REVISION_NOT_APPROVED")
    invoice_id = invoice_row["id"]
    decision = accepted_approval_decision(connection, invoice_id, approved)
    if decision is None:
        return ApprovedContext(reason="REVISION_NOT_APPROVED")
    revision = _read_revision(connection, invoice_id, approved)
    if revision is None:
        return ApprovedContext(reason="APPROVAL_BLOCKED")
    reason = _revision_block_reason(connection, invoice_id, approved, revision["fields"])
    if reason is not None:
        return ApprovedContext(reason=reason)
    return ApprovedContext(
        revision_id=approved,
        fields=revision["fields"],
        decision_id=decision["id"],
        approved_at=decision["created_at"],
        revision_sequence=revision["revision_sequence"],
    )


def accepted_approval_decision(
    connection: Connection,
    invoice_id: UUID,
    revision_id: UUID,
    *,
    not_after: datetime | None = None,
) -> RowMapping | None:
    """Select the latest matching positive decision with a deterministic tie break."""
    query = sa.select(review_decision.c.id, review_decision.c.created_at).where(
        review_decision.c.invoice_id == invoice_id,
        review_decision.c.revision_id == revision_id,
        review_decision.c.accepted.is_(True),
        review_decision.c.decision.in_(("approved_auto", "approved_manual")),
    )
    if not_after is not None:
        query = query.where(review_decision.c.created_at <= not_after)
    return connection.execute(query.order_by(
        review_decision.c.created_at.desc(),
        review_decision.c.approval_context_version.desc(),
        review_decision.c.id.desc(),
    ).limit(1)).mappings().one_or_none()


def _read_revision(
    connection: Connection, invoice_id: UUID, revision_id: UUID,
) -> RowMapping | None:
    return connection.execute(sa.select(
        extraction_revision.c.fields, extraction_revision.c.revision_sequence,
    ).where(
        extraction_revision.c.invoice_id == invoice_id,
        extraction_revision.c.id == revision_id,
    )).mappings().one_or_none()


def _revision_block_reason(
    connection: Connection, invoice_id: UUID, revision_id: UUID, fields: dict[str, Any] | None,
) -> str | None:
    try:
        if fields is None or validate_invoice(ValidationInput(fields=InvoiceFields(**fields))).has_blocking_finding:
            return "APPROVAL_BLOCKED"
    except (TypeError, ValueError):
        return "APPROVAL_BLOCKED"
    blocker = connection.execute(sa.select(validation_finding.c.id).where(
        validation_finding.c.invoice_id == invoice_id,
        validation_finding.c.revision_id == revision_id,
        validation_finding.c.blocking.is_(True),
        validation_finding.c.disposition == "unresolved",
        validation_finding.c.finding_type != "possible_duplicate",
    ).limit(1)).scalar_one_or_none()
    if blocker is not None:
        return "APPROVAL_BLOCKED"
    duplicate = _revision_duplicate(connection, invoice_id, revision_id)
    if duplicate is None:
        return None
    resolution = connection.execute(sa.select(duplicate_disposition.c.resolution).where(
        duplicate_disposition.c.invoice_id == invoice_id,
        duplicate_disposition.c.revision_id == revision_id,
        duplicate_disposition.c.duplicate_evidence_hash == duplicate["evidence_hash"],
    )).scalar_one_or_none()
    return "DUPLICATE_UNRESOLVED" if resolution != "mark_distinct" else None
