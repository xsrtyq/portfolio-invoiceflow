"""Protected HTTP boundary for the confirmed invoice deletion command."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as DatabaseTimeout

from app.api.routes.review_commands import _error
from app.api.schemas.invoices import ErrorResponse
from app.application.deletion import DeletionCommandService
from app.application.review_commands import ReviewCommandError
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


class DeleteInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    confirmation: Literal["delete_local_invoice_content"]
    reason_code: Annotated[str, Field(min_length=1, max_length=64)]
    accept_local_only_if_remote_unknown: StrictBool


class DeletionStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deletion_request_id: UUID
    invoice_id: UUID
    state: Literal["deletion_pending", "deletion_failed", "deleted"]
    remote_state_unknown: bool
    failure_code: str | None = None


router = APIRouter(prefix="/api/v1/invoices", tags=["Invoices"])
_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}}}
_ERROR_RESPONSES = {
    code: {"model": ErrorResponse, **({"headers": _ETAG_HEADER} if code in {409, 412} else {})}
    for code in (400, 401, 403, 404, 409, 412)
}


def _required_parameter(name: str, location: str, **schema: object) -> dict:
    return {"name": name, "in": location, "required": True, "schema": {"type": "string", **schema}}


@router.delete(
    "/{invoice_id}",
    status_code=202,
    operation_id="deleteInvoice",
    response_model=DeletionStatus,
    responses={
        202: {"description": "Deletion accepted; the body reflects its current state.", "headers": _ETAG_HEADER},
        **_ERROR_RESPONSES,
        503: {"model": ErrorResponse, "description": "Required PostgreSQL boundary is unavailable."},
    },
    openapi_extra={
        # Read the body after authentication, and report malformed commands with the common 400 envelope.
        "parameters": [
            _required_parameter("invoice_id", "path", format="uuid"),
            _required_parameter("X-CSRF-Token", "header", minLength=32, maxLength=256),
            _required_parameter("X-Idempotency-Key", "header", format="uuid"),
            _required_parameter("If-Match", "header", minLength=3, maxLength=256),
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": DeleteInvoiceRequest.model_json_schema()}},
        },
        "x-error-codes": [
            "INVALID_FIELD", "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT",
            "ACTIVE_WORK", "AMBIGUOUS_EXTERNAL_EFFECT", "INVOICE_NOT_FOUND", "DATABASE_UNAVAILABLE",
        ],
    },
)
async def delete_invoice(request: Request) -> JSONResponse:
    security = request.app.state.session_security
    try:
        if request.headers.get("Origin") not in request.app.state.settings.auth_allowed_origins:
            raise CsrfInvalidError()
        actor = await run_in_threadpool(
            security.authenticate_mutation, request.cookies.get(security.cookie_name), request.headers.get("X-CSRF-Token"),
        )
        try:
            invoice_id = UUID(request.path_params["invoice_id"])
        except ValueError:
            return _error("INVOICE_NOT_FOUND", 404)
        key, if_match = request.headers.get("X-Idempotency-Key"), request.headers.get("If-Match")
        if key is None or if_match is None:
            return _error("INVALID_FIELD", 400)
        if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            return _error("INVALID_FIELD", 400)
        try:
            payload = DeleteInvoiceRequest.model_validate_json(await request.body())
        except ValidationError:
            return _error("INVALID_FIELD", 400)
        service = DeletionCommandService(request.app.state.database_engine)
        result = await run_in_threadpool(
            service.delete, actor_id=actor.operator_id, invoice_id=invoice_id,
            idempotency_key=key, if_match=if_match, **payload.model_dump(),
        )
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error("CSRF_INVALID", 403)
    except ReviewCommandError as error:
        return _error(error.code, error.status_code, etag=error.current_etag)
    except (OperationalError, InterfaceError, DatabaseTimeout):
        return _error("DATABASE_UNAVAILABLE", 503)
    body = DeletionStatus(
        deletion_request_id=result.deletion_request_id, invoice_id=result.invoice_id,
        state=result.state, remote_state_unknown=result.remote_state_unknown, failure_code=result.failure_code,
    )
    return JSONResponse(
        status_code=202, content=body.model_dump(mode="json"),
        headers={"ETag": result.etag, "Cache-Control": "private, no-store"},
    )
