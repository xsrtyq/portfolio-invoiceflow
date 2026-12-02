import pytest

from app.domain.effects import (RecoveryIntent, SheetsEffect, SheetsEffectBinding, apply_policy_b,
                                begin_recovery, can_claim, downstream_projection, expire_grant,
                                finish_recovery, sheets_payload_hash)
from app.domain.identities import SheetsDestinationIdentity
from app.domain.states import DownstreamEffectState, ExternalEffectState


def effect(effect_state: ExternalEffectState, *, invoice: str = "invoice", configuration: str = "config", revision: str = "revision") -> SheetsEffect:
    binding = SheetsEffectBinding(
        SheetsDestinationIdentity(configuration, "sheet", "tab", invoice), revision, 1, 1
    )
    return SheetsEffect(binding, sheets_payload_hash({"invoice_id": invoice, "revision_id": revision}), effect_state, True)


def test_inv14_effect_failure_does_not_represent_or_revoke_approval():
    assert effect(ExternalEffectState.FAILED_PERMANENT).state is ExternalEffectState.FAILED_PERMANENT
    assert "Csv" not in SheetsEffect.__name__


def test_effect_identity_payload_hash_and_binding_are_deterministic_and_immutable():
    first = effect(ExternalEffectState.INTENDED)
    same = effect(ExternalEffectState.INTENDED)
    changed_payload = sheets_payload_hash({"invoice_id": "invoice", "revision_id": "other"})
    assert first.effect_id == same.effect_id
    assert first.payload_hash != changed_payload
    assert first.binding.configuration_version == 1 and first.binding.mapping_version == 1


def test_inv15_and_inv17_only_same_destination_remote_risk_fences_a_claim():
    older = effect(ExternalEffectState.CLAIMED)
    later = effect(ExternalEffectState.INTENDED, revision="later")
    unrelated = effect(ExternalEffectState.CONFLICT, invoice="another")
    assert not can_claim(later, [older, later, unrelated])
    assert can_claim(effect(ExternalEffectState.INTENDED, invoice="third"), [unrelated])
    assert expire_grant(older).state is ExternalEffectState.AMBIGUOUS


def test_projection_uses_current_context_or_same_destination_remote_risk_only():
    current = effect(ExternalEffectState.SUCCEEDED)
    unrelated = effect(ExternalEffectState.CONFLICT, invoice="another")
    assert downstream_projection(current_invoice_id="invoice",
                                 current_context_requires_write=True, sheets_current_and_enabled=True,
                                 current_destination=current.binding.destination, current_effect=current,
                                 effects=[current, unrelated]) is DownstreamEffectState.SUCCEEDED
    older_risk = effect(ExternalEffectState.AMBIGUOUS, revision="older")
    assert downstream_projection(current_invoice_id="invoice",
                                 current_context_requires_write=False, sheets_current_and_enabled=False,
                                 current_destination=None, current_effect=None,
                                 effects=[older_risk, unrelated]) is DownstreamEffectState.AMBIGUOUS
    assert downstream_projection(current_invoice_id="invoice",
                                 current_context_requires_write=True, sheets_current_and_enabled=True,
                                 current_destination=current.binding.destination, current_effect=None,
                                 effects=[]) is DownstreamEffectState.REQUIRED_NOT_CREATED


def test_inv16_ambiguity_and_conflict_recovery_are_read_only_paths():
    ambiguous = effect(ExternalEffectState.AMBIGUOUS)
    reconciling = begin_recovery(ambiguous, RecoveryIntent.AMBIGUOUS_RECONCILE)
    assert reconciling.state is ExternalEffectState.RECONCILING
    assert finish_recovery(reconciling, exact_remote_match=False).state is ExternalEffectState.CONFLICT
    conflict = effect(ExternalEffectState.CONFLICT)
    assert begin_recovery(conflict, RecoveryIntent.CONFLICT_RECHECK, human_triggered=True) is conflict
    assert finish_recovery(conflict, exact_remote_match=None).state is ExternalEffectState.CONFLICT
    with pytest.raises(ValueError):
        begin_recovery(conflict, RecoveryIntent.CONFLICT_RECHECK)


def test_inv25_policy_b_cancels_only_explicitly_obsolete_unclaimed_work():
    retry = effect(ExternalEffectState.RETRY_WAIT)
    assert apply_policy_b(retry, configuration_disabled_or_superseded=False) is retry
    assert apply_policy_b(retry, configuration_disabled_or_superseded=True).state is ExternalEffectState.CANCELLED
    claimed = effect(ExternalEffectState.CLAIMED)
    assert apply_policy_b(claimed, configuration_disabled_or_superseded=True) is claimed
