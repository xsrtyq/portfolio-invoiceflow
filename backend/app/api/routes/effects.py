"""Authenticated Sheets synchronization and retry commands."""

import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.api.routes.invoices_read import read_service
from app.api.routes.reprocess import RunAttempt, RunEligibility
from app.api.routes.review_commands import _error
from app.api.schemas.invoices import ErrorResponse
from app.application.effect_reconciliation import EffectReconciliationService
from app.application.effects import EffectCommandService
from app.application.queries import QueryError
from app.application.review_commands import ReviewCommandError
from app.domain.effects import RecoveryIntent
from app.domain.states import ExternalEffectState
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


_SHA256 = r"^[a-f0-9]{64}$"
Sha256Hex = Annotated[str, Field(pattern=_SHA256)]


class SynchronizeInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved_revision_id: UUID


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


class ReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["ambiguous_reconcile", "conflict_recheck"]
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


class ExternalEffect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effect_id: Sha256Hex
    effect_kind: Literal["google_sheets"]
    invoice_id: UUID
    revision_id: UUID
    configuration_id: UUID
    configuration_version: Annotated[int, Field(ge=1)]
    configuration_status: Literal["current_enabled", "current_disabled", "superseded"]
    state: ExternalEffectState
    payload_hash: Sha256Hex
    mapping_version: Annotated[int, Field(ge=1)]
    attempts: list[RunAttempt]
    retry_eligible: RunEligibility
    reconcile_eligible: RunEligibility
    conflict_recheck_eligible: RunEligibility
    active_reconciliation_intent: Literal["ambiguous_reconcile", "conflict_recheck"] | None
    last_failure_category: str | None = None


def _parameter(name: str, location: str, **schema: str) -> dict:
    return {"name": name, "in": location, "required": True, "schema": {"type": "string", **schema}}


_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}}}
_RESPONSES = {
    202: {"headers": _ETAG_HEADER},
    **{
        status: {"model": ErrorResponse, **({"headers": _ETAG_HEADER} if status in {409, 412} else {})}
        for status in (400, 401, 403, 404, 409, 412, 503)
    },
}
_PARAMETERS = [
    _parameter("invoice_id", "path", format="uuid"),
    _parameter("X-CSRF-Token", "header"),
    _parameter("X-Idempotency-Key", "header", format="uuid"),
    _parameter("If-Match", "header"),
]
_COMMON_ERRORS = ["INVALID_FIELD", "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT", "DATABASE_UNAVAILABLE"]
router = APIRouter(prefix="/api/v1/invoices", tags=["Runs"])


def _api_metadata(request_model: type[BaseModel], errors: list[str], *, effect_path: bool = False) -> dict:
    return {
        "parameters": [
            *_PARAMETERS,
            *([_parameter("effect_id", "path", pattern=_SHA256)] if effect_path else []),
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": request_model.model_json_schema()}},
        },
        "x-error-codes": [*_COMMON_ERRORS, *errors],
    }


@router.post(
    "/{invoice_id}/synchronize", status_code=202, operation_id="synchronizeInvoice",
    response_model=ExternalEffect, responses=_RESPONSES,
    openapi_extra=_api_metadata(SynchronizeInvoiceRequest, [
        "INVOICE_NOT_FOUND", "REVISION_NOT_APPROVED", "CONFIGURATION_NOT_READY",
        "AMBIGUOUS_EXTERNAL_EFFECT", "REMOTE_CONFLICT",
    ]),
)
async def synchronize_invoice(request: Request) -> JSONResponse:
    return await _execute(request, SynchronizeInvoiceRequest)


@router.post(
    "/{invoice_id}/effects/{effect_id}/retry", status_code=202, operation_id="retryExternalEffect",
    response_model=ExternalEffect, responses=_RESPONSES,
    openapi_extra=_api_metadata(RetryRequest, [
        "EFFECT_NOT_FOUND", "RETRY_NOT_ALLOWED", "AMBIGUOUS_EXTERNAL_EFFECT", "RETRY_BUDGET_EXHAUSTED",
    ], effect_path=True),
)
async def retry_external_effect(request: Request) -> JSONResponse:
    return await _execute(request, RetryRequest)


@router.post(
    "/{invoice_id}/effects/{effect_id}/reconcile", status_code=202, operation_id="reconcileExternalEffect",
    response_model=ExternalEffect, responses=_RESPONSES,
    openapi_extra=_api_metadata(ReconcileRequest, ["EFFECT_NOT_FOUND", "RECONCILIATION_NOT_ALLOWED"], effect_path=True),
)
async def reconcile_external_effect(request: Request) -> JSONResponse:
    return await _execute(request, ReconcileRequest)


async def _execute(
    request: Request, request_model: type[SynchronizeInvoiceRequest | RetryRequest | ReconcileRequest],
) -> JSONResponse:
    effect_command = request_model is not SynchronizeInvoiceRequest
    not_found = "EFFECT_NOT_FOUND" if effect_command else "INVOICE_NOT_FOUND"
    try:
        state = request.app.state
        if request.headers.get("Origin") not in state.settings.auth_allowed_origins:
            raise CsrfInvalidError()
        security = state.session_security
        actor = await run_in_threadpool(
            security.authenticate_mutation, request.cookies.get(security.cookie_name), request.headers.get("X-CSRF-Token"),
        )
        try:
            invoice_id = UUID(request.path_params["invoice_id"])
        except ValueError:
            return _error(not_found, 404)
        effect_id = request.path_params.get("effect_id")
        if effect_command and (effect_id is None or re.fullmatch(_SHA256, effect_id) is None):
            return _error("INVALID_FIELD", 400)
        if_match = request.headers.get("If-Match")
        key = request.headers.get("X-Idempotency-Key")
        content_type = request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if if_match is None or key is None or content_type != "application/json":
            return _error("INVALID_FIELD", 400)
        try:
            payload = request_model.model_validate_json(await request.body())
        except ValidationError:
            return _error("INVALID_FIELD", 400)
        projector = read_service(request)
        if isinstance(payload, ReconcileRequest):
            assert effect_id is not None
            reconciliation = EffectReconciliationService(state.database_engine)
            accepted = await run_in_threadpool(
                reconciliation.reconcile, actor_id=actor.operator_id, invoice_id=invoice_id,
                idempotency_key=key, if_match=if_match, effect_id=effect_id,
                intent=RecoveryIntent(payload.intent), reason=payload.reason,
            )
        else:
            service = EffectCommandService(state.database_engine, effect_delivery=getattr(state, "effect_delivery", None))
            if isinstance(payload, SynchronizeInvoiceRequest):
                accepted = await run_in_threadpool(
                    service.synchronize, actor_id=actor.operator_id, invoice_id=invoice_id, idempotency_key=key,
                    if_match=if_match, approved_revision_id=payload.approved_revision_id,
                )
            else:
                assert effect_id is not None
                accepted = await run_in_threadpool(
                    service.retry, actor_id=actor.operator_id, invoice_id=invoice_id, idempotency_key=key,
                    if_match=if_match, effect_id=effect_id, reason=payload.reason,
                )
        body = await run_in_threadpool(projector.get_effect, accepted.workspace_id, invoice_id, accepted.effect_id)
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error("CSRF_INVALID", 403)
    except QueryError as error:
        return _error(not_found if error.code == "INVOICE_NOT_FOUND" else error.code, error.status_code)
    except ReviewCommandError as error:
        return _error(not_found if error.code == "INVOICE_NOT_FOUND" else error.code, error.status_code, etag=error.current_etag)
    except (DBAPIError, DatabaseTimeout):
        return _error("DATABASE_UNAVAILABLE", 503)
    return JSONResponse(status_code=202, content=body, headers={"ETag": accepted.etag})
