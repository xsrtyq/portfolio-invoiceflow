"""Dashboard stored-state projection endpoint."""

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


router = APIRouter(prefix="/api/v1/dashboard", tags=["Dashboard"], route_class=ReadRoute)


@router.get(
    "/summary",
    operation_id="getDashboardSummary",
    responses=read_error_responses(401, 503, unavailable_description="Service Unavailable"),
    openapi_extra=read_openapi_extra("DATABASE_UNAVAILABLE", "PARTIAL_PROJECTION_UNAVAILABLE"),
)
def get_dashboard_summary(request: Request) -> JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        evidence = getattr(request.app.state, "runtime_evidence", None)
        body = service.dashboard(
            workspace_id,
            extraction_evidence_state=getattr(evidence, "extraction_evidence_state", "deterministic_demo"),
            sheets_evidence_state=getattr(evidence, "sheets_evidence_state", "not_configured"),
        )
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body)
