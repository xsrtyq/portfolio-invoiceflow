"""Authenticated HTTP boundary for invoice rejection and reopening."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as DatabaseTimeout

from app.api.routes.invoices_read import read_service
from app.api.routes.review_commands import CsrfHeader, IdempotencyHeader, IfMatchHeader, _error
from app.api.schemas.invoices import ErrorResponse
from app.api.schemas.review import ReasonRequest
from app.application.lifecycle_commands import (
    LifecycleCommandError,
    LifecycleCommandResult,
    LifecycleCommandService,
)
from app.application.queries import QueryError
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


class LifecycleRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()
        reject = self.operation_id == "rejectInvoice"

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                issues = {tuple(str(part).lower() for part in issue["loc"]): issue["type"] for issue in error.errors()}
                if ("header", "x-csrf-token") in issues:
                    return _error("CSRF_INVALID", 403)
                if ("path", "invoice_id") in issues:
                    return _error("INVOICE_NOT_FOUND", 404)
                if any(location[0] == "header" for location in issues) or "json_invalid" in issues.values():
                    return _error("INVALID_FIELD", 400)
                if reject and issues in (
                    {("body",): "missing"}, {("body", "reason"): "missing"}, {("body", "reason"): "string_too_short"},
                ):
                    return _error("REASON_REQUIRED", 422)
                return _error("INVALID_FIELD", 422)

        return handle


router = APIRouter(prefix="/api/v1/invoices", tags=["Review"], route_class=LifecycleRoute)
_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}}}
_RESPONSES = {
    200: {"description": "Durable current invoice state after mutation", "headers": _ETAG_HEADER},
    **{
        status: {"model": ErrorResponse, **({"headers": _ETAG_HEADER} if status in {409, 412} else {})}
        for status in (400, 401, 403, 404, 409, 412, 422)
    },
    503: {"model": ErrorResponse, "description": "Required PostgreSQL boundary is unavailable."},
}
_COMMON_ERRORS = [
    "INVALID_FIELD", "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT",
    "STATE_CONFLICT", "INVOICE_NOT_FOUND", "DATABASE_UNAVAILABLE",
]


def _execute(
    request: Request, csrf_token: str, command: Callable[[LifecycleCommandService, UUID], LifecycleCommandResult],
) -> JSONResponse:
    try:
        if request.headers.get("Origin") not in request.app.state.settings.auth_allowed_origins:
            raise CsrfInvalidError()
        security = request.app.state.session_security
        actor = security.authenticate_mutation(request.cookies.get(security.cookie_name), csrf_token).operator_id
        service = LifecycleCommandService(request.app.state.database_engine, projector=read_service(request))
        result = command(service, actor)
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error("CSRF_INVALID", 403)
    except LifecycleCommandError as error:
        return _error(error.code, error.status_code, etag=error.current_etag)
    except QueryError as error:
        return _error(error.code, error.status_code)
    except (OperationalError, InterfaceError, DatabaseTimeout):
        return _error("DATABASE_UNAVAILABLE", 503)
    return JSONResponse(status_code=result.status_code, content=result.detail, headers={"ETag": result.etag})


@router.post(
    "/{invoice_id}/reject",
    operation_id="rejectInvoice",
    responses=_RESPONSES,
    openapi_extra={"x-error-codes": [*_COMMON_ERRORS, "REASON_REQUIRED"]},
)
def reject_invoice(
    invoice_id: UUID, payload: ReasonRequest, request: Request,
    csrf_token: CsrfHeader, idempotency_key: IdempotencyHeader, if_match: IfMatchHeader,
) -> JSONResponse:
    return _execute(request, csrf_token, lambda service, actor: service.reject(
        actor_id=actor, invoice_id=invoice_id, idempotency_key=idempotency_key, if_match=if_match,
        reason=payload.reason,
    ))


@router.post(
    "/{invoice_id}/reopen",
    operation_id="reopenInvoice",
    responses=_RESPONSES,
    openapi_extra={"x-error-codes": [*_COMMON_ERRORS, "REOPEN_NOT_ALLOWED"]},
)
def reopen_invoice(
    invoice_id: UUID, payload: ReasonRequest, request: Request,
    csrf_token: CsrfHeader, idempotency_key: IdempotencyHeader, if_match: IfMatchHeader,
) -> JSONResponse:
    return _execute(request, csrf_token, lambda service, actor: service.reopen(
        actor_id=actor, invoice_id=invoice_id, idempotency_key=idempotency_key, if_match=if_match,
        reason=payload.reason,
    ))
