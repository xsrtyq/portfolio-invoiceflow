"""Append-only invoice revision history and explicit current/approved pointers."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum


class RevisionOrigin(StrEnum):
    MACHINE = "machine"
    HUMAN = "human"


@dataclass(frozen=True)
class RevisionRecord:
    revision_id: str
    invoice_id: str
    sequence: int
    origin: RevisionOrigin
    run_id: str | None = None

    def __post_init__(self) -> None:
        if not self.revision_id or not self.invoice_id or self.sequence < 1:
            raise ValueError("revision identity, invoice identity and positive sequence are required")
        if self.origin is RevisionOrigin.MACHINE and not self.run_id:
            raise ValueError("machine revisions require a run identity")


@dataclass(frozen=True)
class RevisionHistory:
    invoice_id: str
    revisions: tuple[RevisionRecord, ...] = ()
    current_revision_id: str | None = None
    approved_revision_id: str | None = None

    def __post_init__(self) -> None:
        ids = [revision.revision_id for revision in self.revisions]
        if len(ids) != len(set(ids)):
            raise ValueError("revision identities must be unique")
        if any(revision.invoice_id != self.invoice_id for revision in self.revisions):
            raise ValueError("every revision must belong to the invoice")
        if [revision.sequence for revision in self.revisions] != list(range(1, len(self.revisions) + 1)):
            raise ValueError("revision sequence must be append-only and contiguous")
        if self.current_revision_id is not None and self.current_revision_id not in ids:
            raise ValueError("current revision must belong to the invoice")
        if self.approved_revision_id is not None and self.approved_revision_id not in ids:
            raise ValueError("approved revision must belong to the invoice")


def append_revision(
    history: RevisionHistory,
    *,
    revision_id: str,
    origin: RevisionOrigin,
    expected_current_revision_id: str | None,
    run_id: str | None = None,
) -> RevisionHistory:
    """Append one revision after a current-pointer precondition; never overwrite history."""
    if expected_current_revision_id != history.current_revision_id:
        raise ValueError("stale current revision")
    if any(revision.revision_id == revision_id for revision in history.revisions):
        raise ValueError("revision identity already exists")
    record = RevisionRecord(
        revision_id=revision_id,
        invoice_id=history.invoice_id,
        sequence=len(history.revisions) + 1,
        origin=origin,
        run_id=run_id,
    )
    return replace(history, revisions=history.revisions + (record,), current_revision_id=revision_id)


def set_approved_pointer(history: RevisionHistory, revision_id: str) -> RevisionHistory:
    if revision_id != history.current_revision_id:
        raise ValueError("only the current revision may become approved")
    return replace(history, approved_revision_id=revision_id)


def clear_approved_pointer(history: RevisionHistory) -> RevisionHistory:
    return replace(history, approved_revision_id=None)
