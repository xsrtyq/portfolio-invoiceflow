"""Server-authoritative review queue read endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.routes.invoices_read import (
    ReadRoute,
    authenticated_workspace,
    error_response,
    read_error_responses,
    read_openapi_extra,
    read_service,
)
from app.application.queries import QueryError


router = APIRouter(prefix="/api/v1/review-queue", tags=["Review"], route_class=ReadRoute)


@router.get(
    "",
    operation_id="listReviewQueue",
    responses=read_error_responses(400, 401, 503),
    openapi_extra=read_openapi_extra("INVALID_CURSOR", "INVALID_FILTER", "DATABASE_UNAVAILABLE"),
)
def list_review_queue(request: Request, cursor: str | None = None, page_size: int = 25, finding_type: str | None = None, severity: str | None = None) -> JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        body = service.list_review_queue(workspace_id, cursor=cursor, page_size=page_size, finding_type=finding_type, severity=severity)
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body)
