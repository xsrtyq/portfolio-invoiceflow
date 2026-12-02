"""Safe diagnostics for unexpected HTTP exceptions at the FastAPI boundary."""

import logging
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.exc import SQLAlchemyError

from app.api.schemas.invoices import ErrorResponse, RetryInfo


_logger = logging.getLogger("invoiceflow")


async def unexpected_http_error(request: Request, error: Exception) -> JSONResponse | PlainTextResponse:
    request_id = uuid4()
    category = "DATABASE_ERROR" if isinstance(error, SQLAlchemyError) else "UNEXPECTED_ERROR"
    _logger.error(
        "http_request_failed",
        extra={"event_fields": {
            "level": "ERROR",
            "service": "invoiceflow",
            "event_name": "http_request_failed",
            "request_id": str(request_id),
            "error_category": category,
            "result": "failure",
        }},
    )
    headers = {"X-Request-ID": str(request_id)}
    path = request.url.path
    if path != "/health" and not path.startswith("/api/v1/"):
        return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)
    body = ErrorResponse(
        code="INTERNAL_ERROR",
        message="An unexpected error occurred.",
        request_id=request_id,
        field_errors=[],
        retry=RetryInfo(disposition="none", retry_after_seconds=None),
        current_etag=None,
    )
    return JSONResponse(
        content=body.model_dump(mode="json"),
        status_code=500,
        headers=headers,
    )
