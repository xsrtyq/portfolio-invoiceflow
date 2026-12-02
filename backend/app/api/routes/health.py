"""Unauthenticated, non-sensitive health route."""

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.health.service import HealthResponse, HealthService, RuntimeEvidence


router = APIRouter(tags=["Health"])


def get_health_service(request: Request) -> HealthService:
    return request.app.state.health_service


@router.get(
    "/health",
    operation_id="getHealth",
    response_model=HealthResponse,
    response_model_exclude_none=True,
    responses={
        503: {
            "model": HealthResponse,
            "description": "PostgreSQL/schema or required document storage is unavailable",
        },
    },
    openapi_extra={
        "security": [],
        "x-error-codes": ["DATABASE_UNAVAILABLE", "SCHEMA_NOT_READY", "STORAGE_UNAVAILABLE"],
    },
)
def get_health(request: Request) -> JSONResponse:
    probe = getattr(request.app.state, "health_probe", None)
    evidence = probe.collect() if probe is not None else RuntimeEvidence()
    health = get_health_service(request).project(evidence)
    response_status = status.HTTP_503_SERVICE_UNAVAILABLE if health.status == "not_ready" else status.HTTP_200_OK
    return JSONResponse(
        status_code=response_status,
        content=health.model_dump(mode="json", by_alias=True),
    )
