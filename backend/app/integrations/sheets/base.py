"""Read-side Sheets evidence shared by adapters and reconciliation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Protocol
from uuid import UUID

from app.domain.identities import SheetsDestinationIdentity


INVOICE_ID_COLUMN = "_invoiceflow_invoice_id"
REVISION_ID_COLUMN = "_invoiceflow_revision_id"
EFFECT_ID_COLUMN = "_invoiceflow_effect_id"
TECHNICAL_COLUMNS = frozenset({INVOICE_ID_COLUMN, REVISION_ID_COLUMN, EFFECT_ID_COLUMN})

SheetsCell = str | int | None
SheetsReadFailure = Literal["AUTHENTICATION", "PERMISSION", "MAPPING", "TRANSIENT", "AMBIGUOUS"]


@dataclass(frozen=True)
class SheetsRow:
    """Technical identity and payload evidence for one observed row."""

    invoice_id: UUID
    revision_id: UUID
    effect_id: str
    payload_hash: str | None
    cells: Mapping[str, SheetsCell]

    def __post_init__(self) -> None:
        cells = MappingProxyType(dict(self.cells))
        object.__setattr__(self, "cells", cells)
        if (
            cells.get(INVOICE_ID_COLUMN) != str(self.invoice_id)
            or cells.get(REVISION_ID_COLUMN) != str(self.revision_id)
            or cells.get(EFFECT_ID_COLUMN) != self.effect_id
        ):
            object.__setattr__(self, "payload_hash", None)


@dataclass(frozen=True)
class SheetsReadResult:
    """An empty successful lookup means absence. Failure leaves it unknown."""

    rows: tuple[SheetsRow, ...] = ()
    failure_category: SheetsReadFailure | None = None

    def __post_init__(self) -> None:
        if self.failure_category is not None and self.rows:
            raise ValueError("failed Sheets read cannot contain observed rows")


class SheetsReader(Protocol):
    """Read by technical invoice identity within the complete destination."""

    def read(self, destination: SheetsDestinationIdentity) -> SheetsReadResult: ...
