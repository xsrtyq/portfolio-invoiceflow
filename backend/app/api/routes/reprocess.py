"""Authenticated boundary for the frozen reprocessInvoice command."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.api.routes.invoices_read import read_service
from app.api.routes.review_commands import _error
from app.api.schemas.invoices import ErrorResponse
from app.application.queries import QueryError
from app.application.reprocess_commands import ReprocessCommandService
from app.application.review_commands import ReviewCommandError
from app.domain.states import ProcessingState
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


class ReprocessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    mode: Literal["configured"] = "configured"


class RunAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    attempt_no: Annotated[int, Field(ge=1)]
    state: str
    started_at: datetime
    ended_at: datetime | None = None
    failure_category: str | None = None
    retry_disposition: Literal["none", "retry_after", "reload_current", "operator_action", "reconcile_only", "reauthenticate"]
    recovery_event: str | None = None


class RunEligibility(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: bool
    reason_code: str | None


class AutomationRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    invoice_id: UUID
    processing_intent_id: UUID
    state: ProcessingState
    attempts: list[RunAttempt]
    created_at: datetime
    ended_at: datetime | None = None
    retry_eligible: RunEligibility


def _parameter(name: str, location: str, **schema: object) -> dict:
    return {"name": name, "in": location, "required": True, "schema": {"type": "string", **schema}}


router = APIRouter(prefix="/api/v1/invoices", tags=["Review"])
_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}}}
_ERROR_RESPONSES = {
    status: {"model": ErrorResponse, **({"headers": _ETAG_HEADER} if status in {409, 412} else {})}
    for status in (400, 401, 403, 404, 409, 412)
}
_ERROR_RESPONSES[503] = {"model": ErrorResponse, "description": "Required PostgreSQL boundary is unavailable."}


@router.post(
    "/{invoice_id}/reprocess",
    status_code=202,
    operation_id="reprocessInvoice",
    response_model=AutomationRun,
    responses={202: {"description": "Durable processing intent/run accepted", "headers": _ETAG_HEADER}, **_ERROR_RESPONSES},
    openapi_extra={
        "parameters": [
            _parameter("invoice_id", "path", format="uuid"),
            _parameter("X-CSRF-Token", "header", minLength=32, maxLength=256),
            _parameter("X-Idempotency-Key", "header", format="uuid"),
            _parameter("If-Match", "header", minLength=3, maxLength=256),
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ReprocessRequest.model_json_schema()}},
        },
        "x-error-codes": [
            "INVALID_FIELD", "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT",
            "SOURCE_NOT_RETAINED", "REPROCESS_NOT_ALLOWED", "INVOICE_NOT_FOUND", "DATABASE_UNAVAILABLE",
        ],
    },
)
async def reprocess_invoice(request: Request) -> JSONResponse:
    # The frozen operation reports malformed mutation input as 400. Parsing
    # here also avoids FastAPI advertising an automatic 422 for this operation.
    settings = request.app.state.settings
    security = request.app.state.session_security
    try:
        if request.headers.get("Origin") not in settings.auth_allowed_origins:
            raise CsrfInvalidError()
        actor = await run_in_threadpool(
            security.authenticate_mutation, request.cookies.get(security.cookie_name), request.headers.get("X-CSRF-Token"),
        )
        try:
            invoice_id = UUID(request.path_params["invoice_id"])
        except ValueError:
            return _error("INVOICE_NOT_FOUND", 404)
        idempotency_key, if_match = request.headers.get("X-Idempotency-Key"), request.headers.get("If-Match")
        if idempotency_key is None or if_match is None:
            return _error("INVALID_FIELD", 400)
        if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            return _error("INVALID_FIELD", 400)
        try:
            payload = ReprocessRequest.model_validate_json(await request.body())
        except ValidationError:
            return _error("INVALID_FIELD", 400)
        projection = read_service(request)
        service = ReprocessCommandService(
            request.app.state.database_engine, unclaimed_republish_seconds=settings.unclaimed_republish_seconds,
            delivery=getattr(request.app.state, "processing_delivery", None),
        )
        accepted = await run_in_threadpool(
            service.reprocess, actor_id=actor.operator_id, invoice_id=invoice_id,
            idempotency_key=idempotency_key, if_match=if_match, reason=payload.reason, mode=payload.mode,
        )
        body = await run_in_threadpool(projection.get_run, accepted.workspace_id, accepted.run_id)
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error("CSRF_INVALID", 403)
    except ReviewCommandError as error:
        return _error(error.code, error.status_code, etag=error.current_etag)
    except QueryError as error:
        return _error(error.code, error.status_code)
    except (DBAPIError, DatabaseTimeout):
        return _error("DATABASE_UNAVAILABLE", 503)
    return JSONResponse(status_code=202, content=body, headers={"ETag": accepted.etag})
