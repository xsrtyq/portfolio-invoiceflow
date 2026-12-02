"""Allowlisted JSON events for safe operational logging."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


ALLOWED_LOG_KEYS = frozenset({"timestamp", "level", "service", "event_name", "request_id", "invoice_id", "run_id", "effect_id", "attempt_number", "error_category", "duration_ms", "result"})
_OPAQUE_ID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{64})$")
_SAFE_ERROR_CATEGORIES = frozenset({
    "DATABASE_UNAVAILABLE", "SCHEMA_NOT_READY", "STORAGE_UNAVAILABLE",
    "INVALID_CONFIGURATION", "INVALID_LOG_EVENT", "DATABASE_ERROR", "UNEXPECTED_ERROR",
})


class SafeLoggingError(ValueError):
    def __init__(self) -> None:
        super().__init__("unsafe log event rejected")


class StructuredLogEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timestamp: datetime
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    service: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    event_name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    request_id: str | None = None
    invoice_id: str | None = None
    run_id: str | None = None
    effect_id: str | None = None
    attempt_number: int | None = Field(default=None, ge=1)
    error_category: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    result: Literal["success", "failure", "accepted", "rejected"] | None = None

    def model_post_init(self, __context: Any) -> None:
        for opaque_id in (self.request_id, self.invoice_id, self.run_id, self.effect_id):
            if opaque_id is not None and not _OPAQUE_ID.fullmatch(opaque_id):
                raise ValueError("opaque IDs must be UUIDs or SHA-256 values")
        if self.error_category is not None and self.error_category not in _SAFE_ERROR_CATEGORIES:
            raise ValueError("error category is not stable")


def serialize_event(fields: Mapping[str, Any]) -> str:
    safe_fields = {key: value for key, value in fields.items() if key in ALLOWED_LOG_KEYS}
    safe_fields.setdefault("timestamp", datetime.now(UTC))
    try:
        event = StructuredLogEvent.model_validate(safe_fields)
    except ValidationError:
        raise SafeLoggingError() from None
    return event.model_dump_json(exclude_none=True)


class AllowlistedJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "event_fields", {})
        if not isinstance(fields, Mapping):
            fields = {}
        try:
            return serialize_event(fields)
        except SafeLoggingError:
            return serialize_event({"level": "ERROR", "service": "invoiceflow", "event_name": "log_event_rejected", "error_category": "INVALID_LOG_EVENT", "result": "rejected"})


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(AllowlistedJsonFormatter())
    logger = logging.getLogger("invoiceflow")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _keep_uvicorn_record(record: logging.LogRecord) -> bool:
    # Starlette re-raises HTTP failures after the safe response and log event.
    # Uvicorn still handles the transport failure without logging the raw exception.
    return not (record.exc_info and record.msg == "Exception in ASGI application\n")


def configure_api_exception_logging() -> None:
    logging.getLogger("uvicorn.error").addFilter(_keep_uvicorn_record)
