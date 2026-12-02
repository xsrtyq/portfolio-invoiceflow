"""Pure edit, duplicate-resolution and approval transitions."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from app.domain.duplicates import (
    DuplicateDisposition,
    DuplicateFinding,
    DuplicateResolution,
    bind_disposition,
    disposition_is_current,
)
from app.domain.revisions import (
    RevisionHistory,
    RevisionOrigin,
    append_revision,
    clear_approved_pointer,
    set_approved_pointer,
)
from app.domain.routing import ReviewRoute, RoutingDecision
from app.domain.states import InvoiceLifecycle, ReviewState
from app.domain.validation import ValidationResult


class ApprovalOrigin(StrEnum):
    SYSTEM = "system"
    OPERATOR = "operator"


@dataclass(frozen=True)
class ReviewAggregate:
    history: RevisionHistory
    lifecycle: InvoiceLifecycle
    review_state: ReviewState
    state_version: int
    duplicate_finding: DuplicateFinding | None = None
    duplicate_disposition: DuplicateDisposition | None = None

    def __post_init__(self) -> None:
        if self.state_version < 0:
            raise ValueError("state version cannot be negative")


@dataclass(frozen=True)
class ReviewDecision:
    revision_id: str
    review_state: ReviewState
    actor_origin: ApprovalOrigin
    policy_reference: str | None = None


@dataclass(frozen=True)
class TransitionOutcome:
    aggregate: ReviewAggregate
    cancel_unclaimed_effects: bool = False
    decision: ReviewDecision | None = None


def _require_current(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    expected_revision_id: str | None,
) -> None:
    if aggregate.state_version != expected_state_version:
        raise ValueError("stale state version")
    if aggregate.history.current_revision_id != expected_revision_id:
        raise ValueError("stale current revision")


def edit_revision(
    aggregate: ReviewAggregate,
    *,
    new_revision_id: str,
    expected_state_version: int,
    expected_revision_id: str,
    duplicate_finding: DuplicateFinding | None = None,
) -> TransitionOutcome:
    _require_current(
        aggregate,
        expected_state_version=expected_state_version,
        expected_revision_id=expected_revision_id,
    )
    if aggregate.lifecycle is not InvoiceLifecycle.ACTIVE:
        raise ValueError("invoice is not editable")
    history = append_revision(
        aggregate.history,
        revision_id=new_revision_id,
        origin=RevisionOrigin.HUMAN,
        expected_current_revision_id=expected_revision_id,
    )
    if duplicate_finding is not None and duplicate_finding.revision_id != new_revision_id:
        raise ValueError("duplicate finding must bind the new revision")
    return TransitionOutcome(
        replace(
            aggregate,
            history=history,
            review_state=ReviewState.REVIEW_REQUIRED,
            state_version=aggregate.state_version + 1,
            duplicate_finding=duplicate_finding,
            duplicate_disposition=None,
        )
    )


def resolve_duplicate(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    expected_revision_id: str,
    duplicate_evidence_hash: str,
    resolution: DuplicateResolution,
    reason: str | None = None,
) -> TransitionOutcome:
    _require_current(
        aggregate,
        expected_state_version=expected_state_version,
        expected_revision_id=expected_revision_id,
    )
    if aggregate.lifecycle is not InvoiceLifecycle.ACTIVE or aggregate.duplicate_finding is None:
        raise ValueError("no current duplicate finding")
    disposition = bind_disposition(
        finding=aggregate.duplicate_finding,
        revision_id=expected_revision_id,
        duplicate_evidence_hash=duplicate_evidence_hash,
        resolution=resolution,
        reason=reason,
    )
    history = aggregate.history
    review_state = ReviewState.REVIEW_REQUIRED
    cancel = False
    if resolution is DuplicateResolution.CONFIRM_DUPLICATE:
        history = clear_approved_pointer(history)
        review_state = ReviewState.DUPLICATE_CONFIRMED
        cancel = True
    return TransitionOutcome(
        replace(
            aggregate,
            history=history,
            review_state=review_state,
            state_version=aggregate.state_version + 1,
            duplicate_disposition=disposition,
        ),
        cancel_unclaimed_effects=cancel,
    )


def approve_revision(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    expected_revision_id: str,
    validation: ValidationResult,
    actor_origin: ApprovalOrigin,
    policy_reference: str | None = None,
    routing_decision: RoutingDecision | None = None,
) -> TransitionOutcome:
    _require_current(
        aggregate,
        expected_state_version=expected_state_version,
        expected_revision_id=expected_revision_id,
    )
    if aggregate.lifecycle is not InvoiceLifecycle.ACTIVE:
        raise ValueError("invoice is not approvable")
    if validation.has_blocking_finding:
        raise ValueError("approval is blocked by validation")
    if aggregate.duplicate_finding is not None:
        if not disposition_is_current(aggregate.duplicate_disposition, aggregate.duplicate_finding):
            raise ValueError("duplicate finding is unresolved")
        assert aggregate.duplicate_disposition is not None
        if aggregate.duplicate_disposition.resolution is not DuplicateResolution.MARK_DISTINCT:
            raise ValueError("confirmed duplicate cannot be approved")
    if actor_origin is ApprovalOrigin.SYSTEM:
        if (
            routing_decision is None
            or routing_decision.route is not ReviewRoute.APPROVED_AUTO
            or not routing_decision.policy_version
        ):
            raise ValueError("automatic approval requires a safe-auto routing decision")
        if policy_reference != routing_decision.policy_version:
            raise ValueError("automatic approval policy reference is stale")
    review_state = (
        ReviewState.APPROVED_AUTO
        if actor_origin is ApprovalOrigin.SYSTEM
        else ReviewState.APPROVED_MANUAL
    )
    history = set_approved_pointer(aggregate.history, expected_revision_id)
    decision = ReviewDecision(
        revision_id=expected_revision_id,
        review_state=review_state,
        actor_origin=actor_origin,
        policy_reference=policy_reference,
    )
    return TransitionOutcome(
        replace(
            aggregate,
            history=history,
            review_state=review_state,
            state_version=aggregate.state_version + 1,
        ),
        decision=decision,
    )
