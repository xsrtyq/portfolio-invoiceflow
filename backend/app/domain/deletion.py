"""Pure deletion guards, managed-artifact cleanup planning, and tombstones."""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Iterable

from .states import CsvSnapshotState, ExternalEffectState, ProcessingState


class DeletionBlocker(StrEnum):
    ACTIVE_PROCESSING = "active_processing"
    ACTIVE_EXTERNAL_WRITE = "active_external_write"
    ACTIVE_CSV_LEASE = "active_csv_lease"
    REMOTE_AMBIGUITY_ACKNOWLEDGEMENT = "remote_ambiguity_acknowledgement"


_ACTIVE_PROCESSING = frozenset({ProcessingState.PENDING, ProcessingState.CLAIMED, ProcessingState.RETRY_WAIT})
_ACTIVE_WRITE = frozenset({ExternalEffectState.CLAIMED})
_REMOTE_UNKNOWN = frozenset({ExternalEffectState.AMBIGUOUS, ExternalEffectState.RECONCILING, ExternalEffectState.CONFLICT})
_CLEANUP_STATES = frozenset({CsvSnapshotState.READY, CsvSnapshotState.EXPIRED, CsvSnapshotState.FAILED, CsvSnapshotState.INVALIDATED})


@dataclass(frozen=True)
class ManagedCsvArtifact:
    csv_snapshot_id: str
    state: CsvSnapshotState
    contains_invoice: bool
    artifact_present: bool
    active_lease: bool = False


def deletion_blockers(
    processing_states: Iterable[ProcessingState],
    effect_states: Iterable[ExternalEffectState],
    artifacts: Iterable[ManagedCsvArtifact],
    *,
    accept_local_only_if_remote_unknown: bool,
) -> frozenset[DeletionBlocker]:
    artifacts = tuple(artifacts)
    blockers: set[DeletionBlocker] = set()
    if any(state in _ACTIVE_PROCESSING for state in processing_states):
        blockers.add(DeletionBlocker.ACTIVE_PROCESSING)
    if any(state in _ACTIVE_WRITE for state in effect_states):
        blockers.add(DeletionBlocker.ACTIVE_EXTERNAL_WRITE)
    if any(
        artifact.contains_invoice
        and (artifact.active_lease or artifact.state is CsvSnapshotState.GENERATING)
        for artifact in artifacts
    ):
        blockers.add(DeletionBlocker.ACTIVE_CSV_LEASE)
    if any(state in _REMOTE_UNKNOWN for state in effect_states) and not accept_local_only_if_remote_unknown:
        blockers.add(DeletionBlocker.REMOTE_AMBIGUITY_ACKNOWLEDGEMENT)
    return frozenset(blockers)


def cleanup_plan(artifacts: Iterable[ManagedCsvArtifact]) -> tuple[ManagedCsvArtifact, ...]:
    """Return all containing artifact identities; missing artifacts remain idempotent work."""
    return tuple(
        artifact for artifact in artifacts
        if artifact.contains_invoice and artifact.state in _CLEANUP_STATES
    )


def invalidate_ready_snapshots(artifacts: Iterable[ManagedCsvArtifact]) -> tuple[ManagedCsvArtifact, ...]:
    return tuple(
        ManagedCsvArtifact(artifact.csv_snapshot_id, CsvSnapshotState.INVALIDATED, artifact.contains_invoice,
                           artifact.artifact_present, artifact.active_lease)
        if artifact.contains_invoice and artifact.state is CsvSnapshotState.READY else artifact
        for artifact in artifacts
    )


def may_clear_membership(plan: Iterable[ManagedCsvArtifact]) -> bool:
    """Membership clears only after every containing managed artifact is absent."""
    return all(not artifact.artifact_present for artifact in plan)


@dataclass(frozen=True)
class DeletionTombstone:
    invoice_id: str
    workspace_id: str
    deleted_at: str
    actor_id: str
    reason_code: str
    deletion_request_id: str
    remote_state_unknown: bool


def validate_tombstone(tombstone: DeletionTombstone) -> None:
    if tuple(field.name for field in fields(tombstone)) != (
        "invoice_id", "workspace_id", "deleted_at", "actor_id", "reason_code",
        "deletion_request_id", "remote_state_unknown",
    ):
        raise ValueError("tombstone fields do not match the frozen contract")
    if not all(getattr(tombstone, name) for name in ("invoice_id", "workspace_id", "deleted_at", "actor_id", "reason_code", "deletion_request_id")):
        raise ValueError("tombstone non-boolean fields must be present")
