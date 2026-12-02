"""Pure Google Sheets effect state and remote-risk contracts."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Iterable

from .identities import SheetsDestinationIdentity, SheetsEffectIdentity, canonical_hash
from .states import DownstreamEffectState, ExternalEffectState


SHEETS_VERIFICATION_SCOPES = frozenset({"credentialed_sandbox", "deterministic_fault_evidence"})
SHEETS_CREDENTIAL_CHECKS = frozenset({
    "authentication", "permissions", "mapping", "create", "update", "read", "write",
    "reconciliation_read",
})
SHEETS_FAULT_CHECKS = frozenset({
    "quota_or_rate_limit", "timeout", "transient_failure", "ambiguous_response",
    "remote_conflict", "safe_reconciliation",
})


class RecoveryIntent(StrEnum):
    AMBIGUOUS_RECONCILE = "ambiguous_reconcile"
    CONFLICT_RECHECK = "conflict_recheck"


_REMOTE_RISK = frozenset(
    {
        ExternalEffectState.CLAIMED,
        ExternalEffectState.AMBIGUOUS,
        ExternalEffectState.RECONCILING,
        ExternalEffectState.CONFLICT,
    }
)
_CLAIMABLE = frozenset({ExternalEffectState.INTENDED, ExternalEffectState.RETRY_WAIT})


@dataclass(frozen=True)
class SheetsEffectBinding:
    """Immutable configuration, destination and mapping context of one effect."""

    destination: SheetsDestinationIdentity
    approved_revision_id: str
    configuration_version: int
    mapping_version: int

    def __post_init__(self) -> None:
        if self.configuration_version < 1 or self.mapping_version < 1:
            raise ValueError("configuration and mapping versions must be positive")

    @property
    def effect_id(self) -> str:
        return SheetsEffectIdentity(
            self.destination, self.approved_revision_id, self.mapping_version
        ).digest()

    @property
    def logical_destination(self) -> str:
        return self.destination.digest()


def sheets_payload_hash(payload: object) -> str:
    """Hash a non-secret, deterministic Sheets payload independently of its identity."""
    return canonical_hash("invoiceflow.sheets-effect-payload.v1", payload)


@dataclass(frozen=True)
class SheetsEffect:
    """A persisted Google Sheets effect; CSV snapshots are never represented here."""

    binding: SheetsEffectBinding
    payload_hash: str
    state: ExternalEffectState
    configuration_current_and_enabled: bool
    frozen_write_grant: bool = False

    @property
    def effect_id(self) -> str:
        return self.binding.effect_id

    @property
    def logical_destination(self) -> str:
        return self.binding.logical_destination


def is_remote_risk(effect: SheetsEffect) -> bool:
    return effect.state in _REMOTE_RISK


def downstream_projection(
    *,
    current_invoice_id: str,
    current_context_requires_write: bool,
    sheets_current_and_enabled: bool,
    current_destination: SheetsDestinationIdentity | None,
    current_effect: SheetsEffect | None,
    effects: Iterable[SheetsEffect],
) -> DownstreamEffectState:
    """Project one invoice without hiding an older grant after config changes."""
    all_effects = tuple(effects)
    destination_key = None if current_destination is None else current_destination.digest()
    for effect in all_effects:
        if (
            effect.binding.destination.invoice_id == current_invoice_id
            and is_remote_risk(effect)
        ):
            return DownstreamEffectState(effect.state.value)
    if not current_context_requires_write or not sheets_current_and_enabled:
        return DownstreamEffectState.NOT_REQUIRED
    if current_effect is None:
        return DownstreamEffectState.REQUIRED_NOT_CREATED
    if current_effect.binding.destination.invoice_id != current_invoice_id:
        raise ValueError("current effect does not belong to the current invoice")
    if current_effect.logical_destination != destination_key:
        raise ValueError("current effect does not belong to the current logical destination")
    return DownstreamEffectState(current_effect.state.value)


def can_claim(effect: SheetsEffect, effects: Iterable[SheetsEffect]) -> bool:
    """Determine whether one new, frozen Sheets write grant may be issued."""
    if effect.state not in _CLAIMABLE or not effect.configuration_current_and_enabled:
        return False
    return not any(
        other.effect_id != effect.effect_id
        and other.logical_destination == effect.logical_destination
        and is_remote_risk(other)
        for other in effects
    )


def claim(effect: SheetsEffect, effects: Iterable[SheetsEffect]) -> SheetsEffect:
    if not can_claim(effect, effects):
        raise ValueError("Sheets effect is not eligible for a write grant")
    return replace(effect, state=ExternalEffectState.CLAIMED, frozen_write_grant=True)


def expire_grant(effect: SheetsEffect) -> SheetsEffect:
    if effect.state is not ExternalEffectState.CLAIMED:
        raise ValueError("only a claimed grant may expire")
    return replace(effect, state=ExternalEffectState.AMBIGUOUS, frozen_write_grant=False)


def apply_policy_b(
    effect: SheetsEffect, *, configuration_disabled_or_superseded: bool
) -> SheetsEffect:
    """Cancel only unclaimed obsolete work; preserve every remote-risk history."""
    if configuration_disabled_or_superseded and effect.state in _CLAIMABLE:
        return replace(effect, state=ExternalEffectState.CANCELLED)
    return effect


def begin_recovery(effect: SheetsEffect, intent: RecoveryIntent, *, human_triggered: bool = False) -> SheetsEffect:
    """Begin a read-only recovery path; conflict recheck requires a Human action."""
    if intent is RecoveryIntent.AMBIGUOUS_RECONCILE:
        if effect.state is not ExternalEffectState.AMBIGUOUS:
            raise ValueError("ordinary reconciliation requires an ambiguous effect")
        return replace(effect, state=ExternalEffectState.RECONCILING, frozen_write_grant=False)
    if effect.state is not ExternalEffectState.CONFLICT or not human_triggered:
        raise ValueError("conflict recheck requires an explicit Human action")
    return effect


def finish_recovery(effect: SheetsEffect, *, exact_remote_match: bool | None) -> SheetsEffect:
    """Apply a read result; no branch here authorizes a remote write."""
    if effect.state not in {ExternalEffectState.AMBIGUOUS, ExternalEffectState.RECONCILING, ExternalEffectState.CONFLICT}:
        raise ValueError("effect is not awaiting read-only recovery")
    if exact_remote_match is True:
        return replace(effect, state=ExternalEffectState.SUCCEEDED, frozen_write_grant=False)
    if effect.state is ExternalEffectState.CONFLICT:
        return effect
    if exact_remote_match is False:
        return replace(effect, state=ExternalEffectState.CONFLICT, frozen_write_grant=False)
    return replace(effect, state=ExternalEffectState.AMBIGUOUS, frozen_write_grant=False)
