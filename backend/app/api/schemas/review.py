from __future__ import annotations

from datetime import date
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _wire_date(value: object) -> object:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("expected an ISO calendar date")
    return value


WireDate = Annotated[date, BeforeValidator(_wire_date)]
DecimalMoney = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")]


class InvoiceFieldsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vendor_name: str = Field(min_length=1, max_length=500)
    invoice_number: str = Field(min_length=1, max_length=200)
    invoice_date: WireDate
    due_date: WireDate | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    subtotal: DecimalMoney | None = None
    tax: DecimalMoney | None = None
    total: DecimalMoney


class EditRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision_id: UUID
    fields: InvoiceFieldsPayload
    edit_reason: str | None = Field(default=None, max_length=1000)


class ApproveInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision_id: UUID
    decision_note: str | None = Field(default=None, max_length=1000)


class DuplicateResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision_id: UUID
    finding_id: UUID
    duplicate_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    resolution: Literal["confirm_duplicate", "mark_distinct"]
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


class ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=1000)
