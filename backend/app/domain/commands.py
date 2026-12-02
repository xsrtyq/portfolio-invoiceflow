"""Framework-free input contracts for business commands."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

from .identities import BusinessCommandReplayIdentity, canonical_request_hash


class DuplicateResolution(StrEnum):
    CONFIRM_DUPLICATE = "confirm_duplicate"
    MARK_DISTINCT = "mark_distinct"


class ReprocessMode(StrEnum):
    CONFIGURED = "configured"


class ReconciliationIntent(StrEnum):
    AMBIGUOUS_RECONCILE = "ambiguous_reconcile"
    CONFLICT_RECHECK = "conflict_recheck"


@dataclass(frozen=True)
class BusinessCommand:
    replay_identity: BusinessCommandReplayIdentity
    payload: Mapping[str, Any]

    @property
    def request_hash(self) -> str:
        return canonical_request_hash(self.payload)


@dataclass(frozen=True)
class EditRevisionInput:
    base_revision_id: str
    fields: Mapping[str, Any]
    edit_reason: str | None = None


@dataclass(frozen=True)
class ApproveInvoiceInput:
    revision_id: str
    decision_note: str | None = None


@dataclass(frozen=True)
class ReasonInput:
    reason: str


@dataclass(frozen=True)
class DuplicateResolutionInput:
    revision_id: str
    finding_id: str
    duplicate_evidence_hash: str
    resolution: DuplicateResolution
    reason: str | None = None


@dataclass(frozen=True)
class ReprocessInput:
    reason: str
    mode: ReprocessMode = ReprocessMode.CONFIGURED


@dataclass(frozen=True)
class SynchronizeInvoiceInput:
    approved_revision_id: str


@dataclass(frozen=True)
class ReconcileInput:
    intent: ReconciliationIntent
    reason: str


@dataclass(frozen=True)
class DeleteInvoiceInput:
    confirmation: str
    reason_code: str
    accept_local_only_if_remote_unknown: bool = False


@dataclass(frozen=True)
class CreateCsvSnapshotInput:
    scope: str = "all_current_approved"
