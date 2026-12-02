"""Pure reject, reopen and reprocess lifecycle transitions."""

from __future__ import annotations

from dataclasses import dataclass, replace

from app.domain.review import ReviewAggregate, TransitionOutcome
from app.domain.revisions import RevisionOrigin, append_revision, clear_approved_pointer
from app.domain.states import InvoiceLifecycle, ReviewState


def _require_version(aggregate: ReviewAggregate, expected_state_version: int) -> None:
    if aggregate.state_version != expected_state_version:
        raise ValueError("stale state version")


def reject_invoice(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    reason: str,
) -> TransitionOutcome:
    _require_version(aggregate, expected_state_version)
    if aggregate.lifecycle is not InvoiceLifecycle.ACTIVE:
        raise ValueError("only an active invoice may be rejected")
    if not reason.strip():
        raise ValueError("rejection requires a reason")
    return TransitionOutcome(
        replace(
            aggregate,
            history=clear_approved_pointer(aggregate.history),
            lifecycle=InvoiceLifecycle.REJECTED,
            review_state=ReviewState.REJECTED,
            state_version=aggregate.state_version + 1,
        ),
        cancel_unclaimed_effects=True,
    )


def reopen_invoice(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
) -> TransitionOutcome:
    _require_version(aggregate, expected_state_version)
    if aggregate.lifecycle is not InvoiceLifecycle.REJECTED:
        raise ValueError("only a rejected invoice may be reopened")
    return TransitionOutcome(
        replace(
            aggregate,
            history=clear_approved_pointer(aggregate.history),
            lifecycle=InvoiceLifecycle.ACTIVE,
            review_state=ReviewState.REVIEW_REQUIRED,
            state_version=aggregate.state_version + 1,
        )
    )


@dataclass(frozen=True)
class ReprocessOutcome:
    aggregate: ReviewAggregate
    processing_intent_id: str


def begin_reprocess(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    processing_intent_id: str,
) -> ReprocessOutcome:
    _require_version(aggregate, expected_state_version)
    if aggregate.lifecycle not in {InvoiceLifecycle.ACTIVE, InvoiceLifecycle.REJECTED}:
        raise ValueError("invoice cannot be reprocessed")
    if not processing_intent_id:
        raise ValueError("reprocess requires a new intent identity")
    if aggregate.lifecycle is InvoiceLifecycle.ACTIVE:
        updated = replace(aggregate, state_version=aggregate.state_version + 1)
    else:
        updated = replace(
            aggregate,
            history=clear_approved_pointer(aggregate.history),
            lifecycle=InvoiceLifecycle.ACTIVE,
            review_state=ReviewState.NOT_READY,
            state_version=aggregate.state_version + 1,
        )
    return ReprocessOutcome(updated, processing_intent_id)


def publish_reprocessed_candidate(
    aggregate: ReviewAggregate,
    *,
    expected_state_version: int,
    expected_current_revision_id: str | None,
    revision_id: str,
    run_id: str,
    review_state: ReviewState,
) -> TransitionOutcome:
    _require_version(aggregate, expected_state_version)
    if aggregate.lifecycle is not InvoiceLifecycle.ACTIVE:
        raise ValueError("candidate cannot publish to an inactive invoice")
    if review_state not in {ReviewState.NOT_READY, ReviewState.REVIEW_REQUIRED}:
        raise ValueError("candidate publication cannot approve or reject by itself")
    history = append_revision(
        aggregate.history,
        revision_id=revision_id,
        origin=RevisionOrigin.MACHINE,
        expected_current_revision_id=expected_current_revision_id,
        run_id=run_id,
    )
    return TransitionOutcome(
        replace(
            aggregate,
            history=history,
            review_state=review_state,
            state_version=aggregate.state_version + 1,
            duplicate_finding=None,
            duplicate_disposition=None,
        )
    )
