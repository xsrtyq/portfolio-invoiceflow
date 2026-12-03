"""HTTP boundary for T19 human review commands."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from app.api.routes.invoices_read import read_service
from app.api.schemas.invoices import ErrorResponse, RetryInfo
from app.api.schemas.review import ApproveInvoiceRequest, DuplicateResolutionRequest, EditRevisionRequest
from app.application.queries import QueryError
from app.application.review_commands import ReviewCommandError, ReviewCommandResult, ReviewCommandService
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


class ReviewRoute(APIRoute):
    """Map this router's request parsing errors to the public safe envelope."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                locations = {tuple(str(part).lower() for part in issue["loc"]) for issue in error.errors()}
                if ("header", "x-csrf-token") in locations:
                    return _error("CSRF_INVALID", 403)
                if ("path", "invoice_id") in locations:
                    return _error("INVOICE_NOT_FOUND", 404)
                if any(location and location[0] == "header" for location in locations):
                    return _error("INVALID_FIELD", 400)
                return _error("INVALID_FIELD", 422)

        return handle


router = APIRouter(prefix="/api/v1/invoices", tags=["Review"], route_class=ReviewRoute)
CsrfHeader = Annotated[str, Header(alias="X-CSRF-Token", min_length=32, max_length=256)]
IdempotencyHeader = Annotated[str, Header(alias="X-Idempotency-Key")]
IfMatchHeader = Annotated[str, Header(alias="If-Match")]

_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}, "description": "Strong validator for the current invoice context."}}
_REVIEW_RESPONSES = {
    200: {"description": "Durable current invoice state after mutation", "headers": _ETAG_HEADER},
    400: {"model": ErrorResponse, "description": "A required precondition or idempotency header is missing or invalid."},
    401: {"model": ErrorResponse, "description": "The operator session is missing, invalid, or expired."},
    403: {"model": ErrorResponse, "description": "CSRF or same-origin validation failed."},
    404: {"model": ErrorResponse, "description": "The invoice is unavailable in this workspace."},
    409: {
        "model": ErrorResponse,
        "description": "The command conflicts with the current invoice or idempotency record. ETag is returned when available.",
        "headers": _ETAG_HEADER,
    },
    412: {
        "model": ErrorResponse,
        "description": "If-Match does not match the current invoice context.",
        "headers": _ETAG_HEADER,
    },
    422: {"model": ErrorResponse, "description": "The request body or review input failed validation."},
}
_REVIEW_SECURITY = [{"cookieAuth": []}]
# Session failures are inherited through cookieAuth in the frozen contract.
_COMMON_ERROR_CODES = [
    "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT",
    "INVALID_FIELD", "INVOICE_NOT_FOUND",
]


def _error(
    code: str, status: int, *, etag: str | None = None,
    message: str = "The request could not be accepted.",
) -> JSONResponse:
    disposition = "reauthenticate" if code.startswith("SESSION_") else "reload_current" if etag else "none"
    body = ErrorResponse(
        code=code, message=message, request_id=uuid4(), field_errors=[],
        retry=RetryInfo(disposition=disposition, retry_after_seconds=None), current_etag=etag,
    )
    return JSONResponse(
        status_code=status, content=body.model_dump(mode="json"), headers={} if etag is None else {"ETag": etag},
    )


def _execute_review(
    request: Request, csrf_token: str,
    command: Callable[[ReviewCommandService, UUID], ReviewCommandResult],
) -> JSONResponse:
    try:
        if request.headers.get("Origin") not in request.app.state.settings.auth_allowed_origins:
            raise CsrfInvalidError()
        security = request.app.state.session_security
        actor = security.authenticate_mutation(request.cookies.get(security.cookie_name), csrf_token).operator_id
        service = ReviewCommandService(request.app.state.database_engine, projector=read_service(request))
        result = command(service, actor)
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error("CSRF_INVALID", 403)
    except QueryError as error:
        return _error(error.code, error.status_code)
    except ReviewCommandError as error:
        return _error(error.code, error.status_code, etag=error.current_etag)
    assert result.detail is not None
    return JSONResponse(status_code=result.status_code, content=result.detail, headers={"ETag": result.etag})


@router.patch(
    "/{invoice_id}/revision",
    operation_id="editInvoiceRevision",
    responses=_REVIEW_RESPONSES,
    openapi_extra={"security": _REVIEW_SECURITY, "x-error-codes": _COMMON_ERROR_CODES},
)
def edit_invoice_revision(
    invoice_id: UUID, payload: EditRevisionRequest, request: Request,
    csrf_token: CsrfHeader, idempotency_key: IdempotencyHeader, if_match: IfMatchHeader,
) -> JSONResponse:
    return _execute_review(request, csrf_token, lambda service, actor: service.edit(
        actor_id=actor, invoice_id=invoice_id, idempotency_key=idempotency_key, if_match=if_match,
        base_revision_id=payload.base_revision_id, fields=payload.fields.model_dump(mode="json"),
        edit_reason=payload.edit_reason,
    ))


@router.post(
    "/{invoice_id}/duplicate-resolution",
    operation_id="resolveDuplicate",
    responses=_REVIEW_RESPONSES,
    openapi_extra={
        "security": _REVIEW_SECURITY,
        "x-error-codes": [*_COMMON_ERROR_CODES, "DUPLICATE_FINDING_NOT_CURRENT", "REASON_REQUIRED"],
    },
)
def resolve_duplicate(
    invoice_id: UUID, payload: DuplicateResolutionRequest, request: Request,
    csrf_token: CsrfHeader, idempotency_key: IdempotencyHeader, if_match: IfMatchHeader,
) -> JSONResponse:
    return _execute_review(request, csrf_token, lambda service, actor: service.resolve_duplicate(
        actor_id=actor, invoice_id=invoice_id, idempotency_key=idempotency_key, if_match=if_match,
        revision_id=payload.revision_id, finding_id=payload.finding_id,
        duplicate_evidence_hash=payload.duplicate_evidence_hash,
        resolution=payload.resolution, reason=payload.reason,
    ))


@router.post(
    "/{invoice_id}/approve",
    operation_id="approveInvoice",
    responses=_REVIEW_RESPONSES,
    openapi_extra={
        "security": _REVIEW_SECURITY,
        "x-error-codes": [*_COMMON_ERROR_CODES, "APPROVAL_BLOCKED", "DUPLICATE_UNRESOLVED"],
    },
)
def approve_invoice(
    invoice_id: UUID, payload: ApproveInvoiceRequest, request: Request,
    csrf_token: CsrfHeader, idempotency_key: IdempotencyHeader, if_match: IfMatchHeader,
) -> JSONResponse:
    return _execute_review(request, csrf_token, lambda service, actor: service.approve(
        actor_id=actor, invoice_id=invoice_id, idempotency_key=idempotency_key, if_match=if_match,
        revision_id=payload.revision_id, decision_note=payload.decision_note,
    ))
