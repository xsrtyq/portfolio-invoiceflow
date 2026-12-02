"""Orthogonal workflow states and the derived completed projection."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class InvoiceLifecycle(StrEnum):
    ACTIVE = "active"
    REJECTED = "rejected"
    DELETION_PENDING = "deletion_pending"
    DELETED = "deleted"


class ProcessingState(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    FAILED_PERMANENT = "failed_permanent"
    STALE = "stale"
    CANCELLED = "cancelled"


class ReviewState(StrEnum):
    NOT_READY = "not_ready"
    REVIEW_REQUIRED = "review_required"
    APPROVED_AUTO = "approved_auto"
    APPROVED_MANUAL = "approved_manual"
    REJECTED = "rejected"
    DUPLICATE_CONFIRMED = "duplicate_confirmed"


class DownstreamEffectState(StrEnum):
    NOT_REQUIRED = "not_required"
    REQUIRED_NOT_CREATED = "required_not_created"
    INTENDED = "intended"
    CLAIMED = "claimed"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    FAILED_PERMANENT = "failed_permanent"
    AMBIGUOUS = "ambiguous"
    RECONCILING = "reconciling"
    CONFLICT = "conflict"
    CANCELLED = "cancelled"


class ExternalEffectState(StrEnum):
    INTENDED = "intended"
    CLAIMED = "claimed"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    FAILED_PERMANENT = "failed_permanent"
    AMBIGUOUS = "ambiguous"
    RECONCILING = "reconciling"
    CONFLICT = "conflict"
    CANCELLED = "cancelled"


class DocumentRetentionState(StrEnum):
    STAGED = "staged"
    RETAINED = "retained"
    DELETION_PENDING = "deletion_pending"
    DELETED = "deleted"
    DELETION_FAILED = "deletion_failed"


class IntegrationEvidenceState(StrEnum):
    NOT_CONFIGURED = "not_configured"
    NOT_APPLICABLE = "not_applicable"
    MOCK_DEMO = "mock_demo"
    LIVE_VERIFICATION_PENDING = "live_verification_pending"
    VERIFIED = "verified"
    FAILED = "failed"


class CsvSnapshotState(StrEnum):
    GENERATING = "generating"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"
    INVALIDATED = "invalidated"


@dataclass(frozen=True)
class CompletedContext:
    lifecycle: InvoiceLifecycle
    review_state: ReviewState
    approved_revision_id: str | None
    approved_revision_has_matching_accepted_decision: bool
    approved_revision_has_unresolved_blocking_finding: bool
    required_processing_state: ProcessingState
    downstream_effect_state: DownstreamEffectState
    downstream_effect_matches_current_approved_context: bool = False


def is_completed(context: CompletedContext) -> bool:
    """Evaluate the frozen completed projection without collapsing state axes."""
    if context.lifecycle is not InvoiceLifecycle.ACTIVE:
        return False
    if context.review_state not in {ReviewState.APPROVED_AUTO, ReviewState.APPROVED_MANUAL}:
        return False
    if context.approved_revision_id is None:
        return False
    if not context.approved_revision_has_matching_accepted_decision:
        return False
    if context.approved_revision_has_unresolved_blocking_finding:
        return False
    if context.required_processing_state is not ProcessingState.SUCCEEDED:
        return False
    return context.downstream_effect_state is DownstreamEffectState.NOT_REQUIRED or (
        context.downstream_effect_state is DownstreamEffectState.SUCCEEDED
        and context.downstream_effect_matches_current_approved_context
    )
