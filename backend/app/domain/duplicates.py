"""Exact duplicate candidate and disposition rules."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import unicodedata

from app.domain.identities import DuplicateDispositionIdentity, canonical_hash


class DuplicateResolution(StrEnum):
    CONFIRM_DUPLICATE = "confirm_duplicate"
    MARK_DISTINCT = "mark_distinct"


def normalize_duplicate_component(value: str) -> str:
    """Use the frozen NFKC/trim/collapse/case-fold normalization without stripping punctuation."""
    if not isinstance(value, str):
        raise ValueError("duplicate components must be strings")
    return " ".join(unicodedata.normalize("NFKC", value).strip().split()).casefold()


@dataclass(frozen=True)
class DuplicateKey:
    vendor_name: str
    invoice_number: str

    @classmethod
    def from_fields(cls, vendor_name: str, invoice_number: str) -> "DuplicateKey":
        vendor = normalize_duplicate_component(vendor_name)
        invoice = normalize_duplicate_component(invoice_number)
        if not vendor or not invoice:
            raise ValueError("duplicate key requires vendor_name and invoice_number")
        return cls(vendor, invoice)


@dataclass(frozen=True)
class DuplicateCandidate:
    invoice_id: str
    vendor_name: str
    invoice_number: str
    is_deleted: bool = False

    @property
    def key(self) -> DuplicateKey:
        return DuplicateKey.from_fields(self.vendor_name, self.invoice_number)


@dataclass(frozen=True)
class DuplicateFinding:
    revision_id: str
    evidence_hash: str
    matching_invoice_ids: tuple[str, ...]

    @property
    def is_possible_duplicate(self) -> bool:
        return bool(self.matching_invoice_ids)


@dataclass(frozen=True)
class DuplicateDisposition:
    revision_id: str
    duplicate_evidence_hash: str
    resolution: DuplicateResolution
    reason: str | None = None

    def identity(self) -> DuplicateDispositionIdentity:
        return DuplicateDispositionIdentity(self.revision_id, self.duplicate_evidence_hash)


def duplicate_evidence_hash(key: DuplicateKey, matching_invoice_ids: tuple[str, ...]) -> str:
    """Hash only the candidate identity and matching invoice IDs, never volatile fields."""
    return canonical_hash(
        "invoiceflow.duplicate-evidence.v1",
        {"key": {"vendor_name": key.vendor_name, "invoice_number": key.invoice_number}, "matching_invoice_ids": matching_invoice_ids},
    )


def find_duplicate(
    *,
    revision_id: str,
    invoice_id: str,
    vendor_name: str,
    invoice_number: str,
    candidates: tuple[DuplicateCandidate, ...],
) -> DuplicateFinding | None:
    """Return a blocking candidate finding for other, non-deleted exact matches."""
    key = DuplicateKey.from_fields(vendor_name, invoice_number)
    matches = tuple(
        sorted(
            candidate.invoice_id
            for candidate in candidates
            if candidate.invoice_id != invoice_id and not candidate.is_deleted and candidate.key == key
        )
    )
    if not matches:
        return None
    return DuplicateFinding(revision_id, duplicate_evidence_hash(key, matches), matches)


def bind_disposition(
    *,
    finding: DuplicateFinding,
    revision_id: str,
    duplicate_evidence_hash: str,
    resolution: DuplicateResolution,
    reason: str | None = None,
) -> DuplicateDisposition:
    """Create a current disposition; stale revision/evidence and reasonless distinct marks fail closed."""
    if revision_id != finding.revision_id or duplicate_evidence_hash != finding.evidence_hash:
        raise ValueError("duplicate disposition is not bound to the current finding")
    if resolution is DuplicateResolution.MARK_DISTINCT and not (reason and reason.strip()):
        raise ValueError("mark_distinct requires a reason")
    return DuplicateDisposition(revision_id, duplicate_evidence_hash, resolution, reason.strip() if reason else None)


def disposition_is_current(disposition: DuplicateDisposition | None, finding: DuplicateFinding | None) -> bool:
    """A disposition survives only the exact revision and evidence it was made against."""
    return disposition is not None and finding is not None and (
        disposition.revision_id == finding.revision_id
        and disposition.duplicate_evidence_hash == finding.evidence_hash
    )
