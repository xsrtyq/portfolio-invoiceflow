"""Automation run and external-effect stored-state read endpoints."""

from __future__ import annotations

from uuid import UUID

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


router = APIRouter(tags=["Runs"], route_class=ReadRoute)


@router.get(
    "/api/v1/automation-runs",
    operation_id="listAutomationRuns",
    responses=read_error_responses(400, 401, 503),
    openapi_extra=read_openapi_extra("INVALID_CURSOR", "INVALID_FILTER", "DATABASE_UNAVAILABLE"),
)
def list_automation_runs(request: Request, cursor: str | None = None, page_size: int = 25, kind: str | None = None, state: str | None = None, invoice_id: UUID | None = None) -> JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        body = service.list_runs(workspace_id, cursor=cursor, page_size=page_size, kind=kind, state=state, invoice_id=invoice_id)
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body)


@router.get(
    "/api/v1/automation-runs/{run_id}",
    operation_id="getAutomationRun",
    responses=read_error_responses(401, 404, 503),
    openapi_extra=read_openapi_extra("RUN_NOT_FOUND", "DATABASE_UNAVAILABLE"),
)
def get_automation_run(request: Request, run_id: UUID) -> JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        body = service.get_run(workspace_id, run_id)
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body)


@router.get(
    "/api/v1/invoices/{invoice_id}/effects/{effect_id}",
    operation_id="getExternalEffect",
    responses=read_error_responses(401, 404, 503),
    openapi_extra=read_openapi_extra("INVOICE_NOT_FOUND", "EFFECT_NOT_FOUND", "DATABASE_UNAVAILABLE"),
)
def get_external_effect(request: Request, invoice_id: UUID, effect_id: str) -> JSONResponse:
    try:
        service = read_service(request)
        workspace_id = authenticated_workspace(request)
        body = service.get_effect(workspace_id, invoice_id, effect_id)
    except QueryError as error:
        return error_response(error.code, error.status_code, error.message)
    return JSONResponse(status_code=200, content=body)
