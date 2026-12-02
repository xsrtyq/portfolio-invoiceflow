import pytest

from app.domain.lifecycle import (
    begin_reprocess,
    publish_reprocessed_candidate,
    reject_invoice,
    reopen_invoice,
)
from app.domain.review import ReviewAggregate
from app.domain.revisions import RevisionHistory, RevisionOrigin, append_revision, set_approved_pointer
from app.domain.states import InvoiceLifecycle, ReviewState


def aggregate(*, lifecycle=InvoiceLifecycle.ACTIVE, review=ReviewState.APPROVED_MANUAL):
    history = append_revision(
        RevisionHistory("invoice"),
        revision_id="r1",
        origin=RevisionOrigin.MACHINE,
        expected_current_revision_id=None,
        run_id="run-1",
    )
    history = set_approved_pointer(history, "r1")
    return ReviewAggregate(history, lifecycle, review, 1)


def test_reject_and_reopen_have_exact_pointer_and_cancellation_results():
    rejected = reject_invoice(aggregate(), expected_state_version=1, reason="Not payable")
    assert rejected.aggregate.lifecycle is InvoiceLifecycle.REJECTED
    assert rejected.aggregate.review_state is ReviewState.REJECTED
    assert rejected.aggregate.history.approved_revision_id is None
    assert rejected.cancel_unclaimed_effects
    reopened = reopen_invoice(rejected.aggregate, expected_state_version=2).aggregate
    assert reopened.lifecycle is InvoiceLifecycle.ACTIVE
    assert reopened.review_state is ReviewState.REVIEW_REQUIRED
    assert reopened.history.approved_revision_id is None
    with pytest.raises(ValueError):
        reopen_invoice(reopened, expected_state_version=3)


def test_active_reprocess_preserves_approval_until_candidate_publish():
    current = aggregate()
    started = begin_reprocess(
        current, expected_state_version=1, processing_intent_id="intent-2"
    ).aggregate
    assert started.history.approved_revision_id == "r1"
    assert started.review_state is ReviewState.APPROVED_MANUAL
    published = publish_reprocessed_candidate(
        started,
        expected_state_version=2,
        expected_current_revision_id="r1",
        revision_id="r2",
        run_id="run-2",
        review_state=ReviewState.REVIEW_REQUIRED,
    ).aggregate
    assert published.history.current_revision_id == "r2"
    assert published.history.approved_revision_id == "r1"
    assert published.review_state is ReviewState.REVIEW_REQUIRED


def test_rejected_reprocess_reopens_not_ready_and_candidate_never_auto_approves():
    rejected = reject_invoice(aggregate(), expected_state_version=1, reason="Check again").aggregate
    started = begin_reprocess(
        rejected, expected_state_version=2, processing_intent_id="intent-2"
    ).aggregate
    assert started.lifecycle is InvoiceLifecycle.ACTIVE
    assert started.review_state is ReviewState.NOT_READY
    assert started.history.approved_revision_id is None
    with pytest.raises(ValueError, match="cannot approve"):
        publish_reprocessed_candidate(
            started,
            expected_state_version=3,
            expected_current_revision_id="r1",
            revision_id="r2",
            run_id="run-2",
            review_state=ReviewState.APPROVED_AUTO,
        )


def test_illegal_or_stale_lifecycle_actions_fail_closed():
    current = aggregate()
    with pytest.raises(ValueError, match="reason"):
        reject_invoice(current, expected_state_version=1, reason=" ")
    rejected = reject_invoice(current, expected_state_version=1, reason="No").aggregate
    with pytest.raises(ValueError, match="active"):
        reject_invoice(rejected, expected_state_version=2, reason="Again")
    with pytest.raises(ValueError, match="stale"):
        begin_reprocess(current, expected_state_version=0, processing_intent_id="intent")
    deleting = ReviewAggregate(
        current.history,
        InvoiceLifecycle.DELETION_PENDING,
        current.review_state,
        current.state_version,
    )
    with pytest.raises(ValueError):
        begin_reprocess(deleting, expected_state_version=1, processing_intent_id="intent")
