from dataclasses import replace

import pytest

from app.domain.commands import BusinessCommand
from app.domain.identities import (
    BusinessCommandReplayIdentity,
    DuplicateDispositionIdentity,
    SheetsDestinationIdentity,
    SheetsEffectIdentity,
    canonical_hash,
    canonical_request_hash,
)
from app.domain.states import (
    CompletedContext,
    DownstreamEffectState,
    ExternalEffectState,
    InvoiceLifecycle,
    ProcessingState,
    ReviewState,
    is_completed,
)


def test_request_hash_is_stable_across_mapping_order_and_changes_with_payload() -> None:
    first = {"fields": {"vendor": "Acme", "total": "10.00"}, "revision_id": "r1"}
    second = {"revision_id": "r1", "fields": {"total": "10.00", "vendor": "Acme"}}
    assert canonical_request_hash(first) == canonical_request_hash(second)
    assert canonical_request_hash(first) != canonical_request_hash(
        {"fields": {"vendor": "Acme", "total": "11.00"}, "revision_id": "r1"}
    )


def test_identity_hashes_are_domain_separated_and_deterministic() -> None:
    destination = SheetsDestinationIdentity("config", "sheet", "tab", "invoice")
    effect = SheetsEffectIdentity(destination, "revision", 1)
    replay = BusinessCommandReplayIdentity("workspace", "actor", "approveInvoice", "key")
    assert destination.digest() == destination.digest()
    assert destination.digest() != effect.digest()
    assert replay.digest() != canonical_hash("invoiceflow.other.v1", replay)


def test_command_binds_replay_identity_to_a_non_secret_canonical_request_hash() -> None:
    replay = BusinessCommandReplayIdentity("workspace", "actor", "approveInvoice", "key")
    command = BusinessCommand(replay, {"revision_id": "revision"})
    assert command.request_hash == canonical_request_hash({"revision_id": "revision"})
    assert DuplicateDispositionIdentity("revision", "evidence").digest() != replay.digest()


@pytest.mark.parametrize(
    "payload",
    [
        {"password": "must-not-hash"},
        {"auth": {"authorization": "Bearer must-not-hash"}},
        {"provider": {"provider_payload": {"raw": "must-not-hash"}}},
        {"items": [{"session-token": "must-not-hash"}]},
    ],
)
def test_request_hash_rejects_secret_and_provider_payload_fields(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="forbidden field") as error:
        canonical_request_hash(payload)
    assert "must-not-hash" not in str(error.value)


def _completed_context() -> CompletedContext:
    return CompletedContext(
        lifecycle=InvoiceLifecycle.ACTIVE,
        review_state=ReviewState.APPROVED_MANUAL,
        approved_revision_id="revision",
        approved_revision_has_matching_accepted_decision=True,
        approved_revision_has_unresolved_blocking_finding=False,
        required_processing_state=ProcessingState.SUCCEEDED,
        downstream_effect_state=DownstreamEffectState.SUCCEEDED,
        downstream_effect_matches_current_approved_context=True,
    )


def test_completed_positive_cases() -> None:
    assert is_completed(_completed_context())
    assert is_completed(
        replace(_completed_context(), downstream_effect_state=DownstreamEffectState.NOT_REQUIRED)
    )


@pytest.mark.parametrize(
    "change",
    [
        {"lifecycle": InvoiceLifecycle.REJECTED},
        {"lifecycle": InvoiceLifecycle.DELETION_PENDING},
        {"lifecycle": InvoiceLifecycle.DELETED},
        {"review_state": ReviewState.NOT_READY},
        {"review_state": ReviewState.REVIEW_REQUIRED},
        {"review_state": ReviewState.REJECTED},
        {"review_state": ReviewState.DUPLICATE_CONFIRMED},
        {"approved_revision_id": None},
        {"approved_revision_has_matching_accepted_decision": False},
        {"approved_revision_has_unresolved_blocking_finding": True},
        {"required_processing_state": ProcessingState.PENDING},
        {"required_processing_state": ProcessingState.CLAIMED},
        {"required_processing_state": ProcessingState.RETRY_WAIT},
        {"required_processing_state": ProcessingState.FAILED_PERMANENT},
        {"required_processing_state": ProcessingState.STALE},
        {"required_processing_state": ProcessingState.CANCELLED},
        {"downstream_effect_state": DownstreamEffectState.REQUIRED_NOT_CREATED},
        {"downstream_effect_state": DownstreamEffectState.FAILED_PERMANENT},
        {"downstream_effect_state": DownstreamEffectState.AMBIGUOUS},
        {"downstream_effect_state": DownstreamEffectState.RECONCILING},
        {"downstream_effect_state": DownstreamEffectState.CONFLICT},
        {"downstream_effect_state": DownstreamEffectState.CANCELLED},
        {"downstream_effect_matches_current_approved_context": False},
    ],
)
def test_completed_excludes_every_frozen_negative_case(change: dict[str, object]) -> None:
    assert not is_completed(replace(_completed_context(), **change))


def test_effect_states_exclude_projection_only_values() -> None:
    assert "not_required" not in {state.value for state in ExternalEffectState}
    assert "required_not_created" not in {state.value for state in ExternalEffectState}


def test_wire_visible_state_enums_are_exact() -> None:
    assert {state.value for state in InvoiceLifecycle} == {
        "active",
        "rejected",
        "deletion_pending",
        "deleted",
    }
    assert {state.value for state in ProcessingState} == {
        "pending",
        "claimed",
        "retry_wait",
        "succeeded",
        "failed_permanent",
        "stale",
        "cancelled",
    }
    assert {state.value for state in ReviewState} == {
        "not_ready",
        "review_required",
        "approved_auto",
        "approved_manual",
        "rejected",
        "duplicate_confirmed",
    }
    assert {state.value for state in DownstreamEffectState} == {
        "not_required",
        "required_not_created",
        "intended",
        "claimed",
        "retry_wait",
        "succeeded",
        "failed_permanent",
        "ambiguous",
        "reconciling",
        "conflict",
        "cancelled",
    }
    assert {state.value for state in ExternalEffectState} == {
        "intended",
        "claimed",
        "retry_wait",
        "succeeded",
        "failed_permanent",
        "ambiguous",
        "reconciling",
        "conflict",
        "cancelled",
    }
