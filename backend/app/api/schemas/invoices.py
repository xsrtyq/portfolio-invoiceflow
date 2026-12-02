"""Wire schemas owned by the durable invoice-intake endpoint."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class UploadAcceptedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_id: UUID
    processing_intent_id: UUID
    run_id: UUID
    processing_state: Literal["pending"] = "pending"


class RetryInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disposition: str
    retry_after_seconds: int | None


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    request_id: UUID
    field_errors: list[dict[str, str]]
    retry: RetryInfo
    current_etag: str | None
