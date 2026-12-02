"""Authenticated invoice read endpoints backed by T18 stored projections."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import OperationalError

from app.api.schemas.invoices import ErrorResponse
from app.application.queries import QueryError, ReadProjectionService
from app.documents.local_volume import AssetNotFound, StorageUnavailable
from app.security.sessions import SessionExpiredError, SessionRequiredError


class ReadRoute(APIRoute):
    """Apply the read contract to validation and database availability."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                locations = {tuple(issue["loc"]) for issue in error.errors()}
                if ("path", "run_id") in locations:
                    return error_response("RUN_NOT_FOUND", 404, "run was not found")
                if ("path", "invoice_id") in locations:
                    return error_response("INVOICE_NOT_FOUND", 404, "invoice was not found")
                if locations and all(location and location[0] == "query" for location in locations):
                    return error_response("INVALID_FILTER", 400, "query parameters are invalid")
                raise
            except OperationalError as error:
                sqlstate = getattr(error.orig, "sqlstate", None)
                # Connection errors without a server reply lack SQLSTATE.
                if (error.connection_invalidated or sqlstate is None or sqlstate.startswith("08")
                        or sqlstate in {"57P01", "57P02", "57P03"}):
                    return error_response("DATABASE_UNAVAILABLE", 503, "database is unavailable")
                raise

        return handle


router = APIRouter(prefix="/api/v1/invoices", tags=["Invoices"], route_class=ReadRoute)

def read_error_responses(
    *status_codes: int, unavailable_description: str = "PostgreSQL connection is unavailable.",
) -> dict[int, dict[str, Any]]:
    responses: dict[int, dict[str, Any]] = {code: {"model": ErrorResponse} for code in status_codes}
    if 503 in responses:
        responses[503]["description"] = unavailable_description
    return responses


def read_openapi_extra(*error_codes: str) -> dict[str, Any]:
    return {"security": [{"cookieAuth": []}], "x-error-codes": list(error_codes)}


def error_response(code: str, status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "code": code,
            "message": message,
            "request_id": str(uuid4()),
            "field_errors": [],
            "retry": {"disposition": "reauthenticate" if code.startswith("SESSION_") else "none", "retry_after_seconds": None},
            "current_etag": None,
        },
    )


def read_service(request: Request) -> ReadProjectionService:
    service = getattr(request.app.state, "read_projection_service", None)
    if service is None:
        raise QueryError("DATABASE_UNAVAILABLE", 503, "read service is unavailable")
    return service


def authenticated_workspace(request: Request) -> UUID:
    security = request.app.state.session_security
    try:
        return security.authenticate_read(request.cookies.get(security.cookie_name))
    except SessionRequiredError:
        raise QueryError("SESSION_REQUIRED", 401, "session is required") from None
    except SessionExpiredError:
        raise QueryError("SESSION_EXPIRED", 401, "session has expired") from None


def execute_read(callback: Any) -> JSONResponse:
    try:
        body, headers = callback()
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body, headers=headers)


@router.get(
    "",
    operation_id="listInvoices",
    responses=read_error_responses(400, 401, 503),
    openapi_extra=read_openapi_extra("INVALID_CURSOR", "INVALID_FILTER", "DATABASE_UNAVAILABLE"),
)
def list_invoices(
    request: Request,
    cursor: str | None = None,
    page_size: int = 25,
    q: str | None = None,
    lifecycle: str | None = None,
    processing_state: str | None = None,
    review_state: str | None = None,
    external_effect_state: str | None = None,
) -> JSONResponse:
    def callback() -> tuple[dict[str, Any], dict[str, str]]:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        return service.list_invoices(workspace_id, cursor=cursor, page_size=page_size, q=q, lifecycle=lifecycle, processing_state=processing_state, review_state=review_state, external_effect_state=external_effect_state), {}
    return execute_read(callback)


@router.get(
    "/{invoice_id}",
    operation_id="getInvoice",
    responses={
        200: {"headers": {"ETag": {"schema": {"type": "string"}}}},
        **read_error_responses(401, 404, 503),
    },
    openapi_extra=read_openapi_extra("INVOICE_NOT_FOUND", "INVOICE_DELETED", "DATABASE_UNAVAILABLE"),
)
def get_invoice(request: Request, invoice_id: UUID) -> JSONResponse:
    def callback() -> tuple[dict[str, Any], dict[str, str]]:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        body, etag = service.get_invoice(workspace_id, invoice_id)
        return body, {"ETag": etag}
    return execute_read(callback)


@router.get(
    "/{invoice_id}/history",
    operation_id="listInvoiceHistory",
    responses=read_error_responses(400, 401, 404, 503),
    openapi_extra=read_openapi_extra("INVALID_CURSOR", "INVALID_FILTER", "INVOICE_NOT_FOUND", "DATABASE_UNAVAILABLE"),
)
def list_invoice_history(request: Request, invoice_id: UUID, cursor: str | None = None, page_size: int = 25) -> JSONResponse:
    def callback() -> tuple[dict[str, Any], dict[str, str]]:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        return service.list_history(workspace_id, invoice_id, cursor=cursor, page_size=page_size), {}
    return execute_read(callback)


@router.get(
    "/{invoice_id}/document",
    operation_id="getInvoiceDocument",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "description": "PDF, JPEG, or PNG source stream",
            "content": {
                media_type: {"schema": {"type": "string", "format": "binary"}}
                for media_type in ("application/pdf", "image/jpeg", "image/png")
            },
            "headers": {
                "Cache-Control": {"schema": {"type": "string"}, "description": "private, no-store"},
                "X-Content-Type-Options": {"schema": {"type": "string", "enum": ["nosniff"]}},
                "Content-Disposition": {"schema": {"type": "string"}},
            },
        },
        **read_error_responses(
            401, 404, 503,
            unavailable_description="Required PostgreSQL or document-storage boundary is unavailable.",
        ),
    },
    openapi_extra=read_openapi_extra("INVOICE_NOT_FOUND", "DOCUMENT_NOT_RETAINED", "STORAGE_UNAVAILABLE", "DATABASE_UNAVAILABLE"),
)
def get_invoice_document(request: Request, invoice_id: UUID) -> StreamingResponse | JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        asset = service.document_asset(workspace_id, invoice_id)
        stream = request.app.state.document_store.open_read(asset["id"])
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    except AssetNotFound:
        return error_response("DOCUMENT_NOT_RETAINED", 404, "document is not retained")
    except (AttributeError, StorageUnavailable):
        return error_response("STORAGE_UNAVAILABLE", 503, "document storage is unavailable")
    return StreamingResponse(
        stream,
        media_type=asset["media_type"],
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"},
    )
