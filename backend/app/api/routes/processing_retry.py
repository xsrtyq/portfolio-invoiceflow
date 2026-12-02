"""Authenticated boundary for a safe wake-up of an existing processing run."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.api.routes.invoices_read import read_service
from app.api.routes.reprocess import AutomationRun, _ERROR_RESPONSES, _ETAG_HEADER, _parameter
from app.api.routes.review_commands import _error
from app.application.processing_retry import ProcessingRetryService
from app.application.queries import QueryError
from app.application.review_commands import ReviewCommandError
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


router = APIRouter(prefix="/api/v1/invoices", tags=["Runs"])


@router.post(
    "/{invoice_id}/runs/{run_id}/retry",
    status_code=202,
    operation_id="retryProcessing",
    response_model=AutomationRun,
    responses={202: {"description": "Durable retry accepted", "headers": _ETAG_HEADER}, **_ERROR_RESPONSES},
    openapi_extra={
        "parameters": [
            _parameter("invoice_id", "path", format="uuid"),
            _parameter("run_id", "path", format="uuid"),
            _parameter("X-CSRF-Token", "header", minLength=32, maxLength=256),
            _parameter("X-Idempotency-Key", "header", format="uuid"),
            _parameter("If-Match", "header", minLength=3, maxLength=256),
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": RetryRequest.model_json_schema()}},
        },
        "x-error-codes": [
            "INVALID_FIELD", "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT",
            "RUN_NOT_FOUND", "RETRY_NOT_ALLOWED", "RETRY_BUDGET_EXHAUSTED", "DATABASE_UNAVAILABLE",
        ],
    },
)
async def retry_processing(request: Request) -> JSONResponse:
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
            run_id = UUID(request.path_params["run_id"])
        except ValueError:
            return _error("RUN_NOT_FOUND", 404)
        idempotency_key, if_match = request.headers.get("X-Idempotency-Key"), request.headers.get("If-Match")
        if idempotency_key is None or if_match is None:
            return _error("INVALID_FIELD", 400)
        if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            return _error("INVALID_FIELD", 400)
        try:
            payload = RetryRequest.model_validate_json(await request.body())
        except ValidationError:
            return _error("INVALID_FIELD", 400)
        projection = read_service(request)
        service = ProcessingRetryService(
            request.app.state.database_engine, unclaimed_republish_seconds=settings.unclaimed_republish_seconds,
            delivery=getattr(request.app.state, "processing_delivery", None),
        )
        accepted = await run_in_threadpool(
            service.retry, actor_id=actor.operator_id, invoice_id=invoice_id, run_id=run_id,
            idempotency_key=idempotency_key, if_match=if_match, reason=payload.reason,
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
