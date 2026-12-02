from datetime import date

import pytest

from app.domain.duplicates import (
    DuplicateCandidate,
    DuplicateResolution,
    find_duplicate,
)
from app.domain.review import (
    ApprovalOrigin,
    ReviewAggregate,
    approve_revision,
    edit_revision,
    resolve_duplicate,
)
from app.domain.revisions import RevisionHistory, RevisionOrigin, append_revision
from app.domain.routing import ProcessingMode, ProviderPolicy, RoutingInput, route_invoice
from app.domain.states import InvoiceLifecycle, ReviewState
from app.domain.validation import InvoiceFields, ValidationInput, validate_invoice


def aggregate() -> ReviewAggregate:
    history = append_revision(
        RevisionHistory("invoice"),
        revision_id="r1",
        origin=RevisionOrigin.MACHINE,
        expected_current_revision_id=None,
        run_id="run-1",
    )
    return ReviewAggregate(history, InvoiceLifecycle.ACTIVE, ReviewState.REVIEW_REQUIRED, 1)


def valid_result():
    return validate_invoice(
        ValidationInput(
            InvoiceFields("Acme", "INV-1", date(2026, 8, 1), "USD", "12.00"),
            frozenset({"vendor_name", "invoice_number", "invoice_date", "currency", "total"}),
        )
    )


def test_edit_is_append_only_preserves_approved_pointer_and_invalidates_disposition():
    approved = approve_revision(
        aggregate(),
        expected_state_version=1,
        expected_revision_id="r1",
        validation=valid_result(),
        actor_origin=ApprovalOrigin.OPERATOR,
    ).aggregate
    edited = edit_revision(
        approved,
        new_revision_id="r2",
        expected_state_version=2,
        expected_revision_id="r1",
    ).aggregate
    assert [revision.revision_id for revision in edited.history.revisions] == ["r1", "r2"]
    assert edited.history.current_revision_id == "r2"
    assert edited.history.approved_revision_id == "r1"
    assert edited.review_state is ReviewState.REVIEW_REQUIRED
    with pytest.raises(ValueError, match="stale"):
        edit_revision(edited, new_revision_id="r3", expected_state_version=2, expected_revision_id="r1")


def test_duplicate_confirm_clears_approval_while_reasoned_distinct_can_approve():
    base = aggregate()
    finding = find_duplicate(
        revision_id="r1",
        invoice_id="invoice",
        vendor_name="Acme",
        invoice_number="INV-1",
        candidates=(DuplicateCandidate("other", "ACME", "INV-1"),),
    )
    assert finding is not None
    with_finding = ReviewAggregate(
        base.history, base.lifecycle, base.review_state, base.state_version, finding
    )
    confirmed = resolve_duplicate(
        with_finding,
        expected_state_version=1,
        expected_revision_id="r1",
        duplicate_evidence_hash=finding.evidence_hash,
        resolution=DuplicateResolution.CONFIRM_DUPLICATE,
    )
    assert confirmed.aggregate.review_state is ReviewState.DUPLICATE_CONFIRMED
    assert confirmed.aggregate.history.approved_revision_id is None
    assert confirmed.cancel_unclaimed_effects
    with pytest.raises(ValueError, match="confirmed duplicate"):
        approve_revision(
            confirmed.aggregate,
            expected_state_version=2,
            expected_revision_id="r1",
            validation=valid_result(),
            actor_origin=ApprovalOrigin.OPERATOR,
        )

    distinct = resolve_duplicate(
        with_finding,
        expected_state_version=1,
        expected_revision_id="r1",
        duplicate_evidence_hash=finding.evidence_hash,
        resolution=DuplicateResolution.MARK_DISTINCT,
        reason="Different purchase order",
    ).aggregate
    approved = approve_revision(
        distinct,
        expected_state_version=2,
        expected_revision_id="r1",
        validation=valid_result(),
        actor_origin=ApprovalOrigin.OPERATOR,
    ).aggregate
    assert approved.history.approved_revision_id == "r1"
    assert approved.review_state is ReviewState.APPROVED_MANUAL


def test_auto_and_manual_share_guards_but_auto_requires_policy_reference():
    base = aggregate()
    route = route_invoice(
        RoutingInput(
            ProcessingMode.SAFE_AUTO,
            valid_result(),
            ProviderPolicy("safe-auto-v1", True),
        )
    )
    with pytest.raises(ValueError, match="safe-auto"):
        approve_revision(
            base,
            expected_state_version=1,
            expected_revision_id="r1",
            validation=valid_result(),
            actor_origin=ApprovalOrigin.SYSTEM,
        )
    auto = approve_revision(
        base,
        expected_state_version=1,
        expected_revision_id="r1",
        validation=valid_result(),
        actor_origin=ApprovalOrigin.SYSTEM,
        policy_reference="safe-auto-v1",
        routing_decision=route,
    )
    assert auto.aggregate.review_state is ReviewState.APPROVED_AUTO
    assert auto.decision is not None and auto.decision.policy_reference == "safe-auto-v1"
