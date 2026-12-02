"""Thread-safe, deterministic Sheets substitute for synthetic execution."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC
from enum import StrEnum
from threading import Lock

from app.domain.identities import SheetsDestinationIdentity
from app.persistence.repositories.effects import EffectGrant, EffectWriteResult

from .base import (
    EFFECT_ID_COLUMN,
    INVOICE_ID_COLUMN,
    REVISION_ID_COLUMN,
    TECHNICAL_COLUMNS,
    SheetsCell,
    SheetsReadFailure,
    SheetsReadResult,
    SheetsRow,
)


_INVOICE_FIELDS = (
    "vendor_name", "invoice_number", "invoice_date", "due_date",
    "currency", "subtotal", "tax", "total",
)
_MAPPED_FIELDS = frozenset((*_INVOICE_FIELDS, "invoice_id", "approved_at"))


class MockSheetsWriteFault(StrEnum):
    PRE_COMMIT_TRANSIENT = "pre_commit_transient"
    RATE_LIMIT = "rate_limit"
    COMMITTED_TIMEOUT = "committed_timeout"
    AMBIGUOUS = "ambiguous"
    CONFLICT = "conflict"
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    MAPPING = "mapping"


_FAULT_CATEGORIES = {
    MockSheetsWriteFault.PRE_COMMIT_TRANSIENT: "TRANSIENT",
    MockSheetsWriteFault.RATE_LIMIT: "TRANSIENT",
    MockSheetsWriteFault.COMMITTED_TIMEOUT: "AMBIGUOUS",
    MockSheetsWriteFault.AMBIGUOUS: "AMBIGUOUS",
    MockSheetsWriteFault.CONFLICT: "REMOTE_CONFLICT",
    MockSheetsWriteFault.AUTHENTICATION: "AUTHENTICATION",
    MockSheetsWriteFault.PERMISSION: "PERMISSION",
    MockSheetsWriteFault.MAPPING: "MAPPING",
}


@dataclass(frozen=True)
class _KnownWrite:
    revision_sequence: int
    row: SheetsRow


class MockSheetsAdapter:
    """Perform at most one local mutation per invocation of a frozen grant."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._rows: dict[SheetsDestinationIdentity, tuple[SheetsRow, ...]] = {}
        self._known_writes: dict[tuple[SheetsDestinationIdentity, str], _KnownWrite] = {}
        self._write_faults: deque[MockSheetsWriteFault] = deque()
        self._read_failures: deque[SheetsReadFailure] = deque()

    def queue_write_fault(self, fault: MockSheetsWriteFault) -> None:
        """Inject one fault at the next admitted mutation boundary."""
        with self._lock:
            self._write_faults.append(MockSheetsWriteFault(fault))

    def queue_read_failure(self, category: SheetsReadFailure) -> None:
        """Fail the next lookup, including a write's preflight lookup."""
        with self._lock:
            self._read_failures.append(category)

    def set_remote_rows(
        self, destination: SheetsDestinationIdentity, rows: Iterable[SheetsRow],
    ) -> None:
        """Seed synthetic remote observations without granting revision authority."""
        snapshot = tuple(rows)
        with self._lock:
            self._rows[destination] = tuple(self._observe_payload(destination, row) for row in snapshot)

    def _observe_payload(self, destination: SheetsDestinationIdentity, row: SheetsRow) -> SheetsRow:
        known = self._known_writes.get((destination, row.effect_id))
        if known is not None and known.row.cells != row.cells and known.row.payload_hash == row.payload_hash:
            # A fixture can edit visible cells while leaving their old digest.
            return replace(row, payload_hash=None)
        return row

    def read(self, destination: SheetsDestinationIdentity) -> SheetsReadResult:
        with self._lock:
            return self._read(destination)

    def _read(self, destination: SheetsDestinationIdentity) -> SheetsReadResult:
        if self._read_failures:
            return SheetsReadResult(failure_category=self._read_failures.popleft())
        return SheetsReadResult(rows=self._rows.get(destination, ()))

    def write(self, grant: EffectGrant, *, begin_write: Callable[[], float]) -> EffectWriteResult:
        row = _mapped_row(grant)
        if row is None:
            return EffectWriteResult(failure_category="MAPPING")

        destination = SheetsDestinationIdentity(
            str(grant.configuration_id), grant.spreadsheet_id, grant.worksheet_id, str(grant.invoice_id),
        )
        with self._lock:
            observation = self._read(destination)
            if observation.failure_category is not None:
                return EffectWriteResult(failure_category=observation.failure_category)
            if len(observation.rows) > 1:
                return EffectWriteResult(failure_category="REMOTE_CONFLICT")
            if observation.rows:
                existing = observation.rows[0]
                if existing == row:
                    return _success(existing)
                known = self._known_writes.get((destination, existing.effect_id))
                if (
                    known is None
                    or known.row != existing
                    or existing.revision_id == row.revision_id
                    or known.revision_sequence >= grant.revision_sequence
                ):
                    return EffectWriteResult(failure_category="REMOTE_CONFLICT")

            # The callback authorizes a synchronous in-memory attempt. There is
            # no transport to configure with its returned timeout.
            begin_write()
            fault = self._write_faults.popleft() if self._write_faults else None
            if fault is None or fault is MockSheetsWriteFault.COMMITTED_TIMEOUT:
                self._rows[destination] = (row,)
                self._known_writes[destination, row.effect_id] = _KnownWrite(grant.revision_sequence, row)
            if fault is not None:
                return EffectWriteResult(failure_category=_FAULT_CATEGORIES[fault])
            return _success(row)


def _mapped_row(grant: EffectGrant) -> SheetsRow | None:
    mapping = grant.column_mapping
    columns = set(mapping.values())
    if (
        grant.mode != "mock"
        or mapping.keys() != _MAPPED_FIELDS
        or len(columns) != len(mapping)
        or columns & TECHNICAL_COLUMNS
        or any(not column.strip() or len(column) > 200 for column in columns)
    ):
        return None
    invoice_id = str(grant.invoice_id)
    cells: dict[str, SheetsCell] = {mapping[field]: grant.fields.get(field) for field in _INVOICE_FIELDS}
    cells[mapping["invoice_id"]] = invoice_id
    cells[mapping["approved_at"]] = grant.approved_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    cells[INVOICE_ID_COLUMN] = invoice_id
    cells[REVISION_ID_COLUMN] = str(grant.revision_id)
    cells[EFFECT_ID_COLUMN] = grant.effect_id
    return SheetsRow(grant.invoice_id, grant.revision_id, grant.effect_id, grant.payload_hash, cells)


def _success(row: SheetsRow) -> EffectWriteResult:
    return EffectWriteResult(
        remote_invoice_id=row.invoice_id,
        remote_revision_id=row.revision_id,
        remote_effect_id=row.effect_id,
        remote_payload_hash=row.payload_hash,
    )
