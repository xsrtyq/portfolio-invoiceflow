"""Authenticated HTTP boundary for protected CSV snapshots."""

from __future__ import annotations

from base64 import b64encode
from collections.abc import Awaitable, Callable, Iterator
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4

from anyio import CancelScope, fail_after
from fastapi import APIRouter, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout
from starlette.types import Receive, Scope, Send

from app.api.routes.invoices import _error as _retryable_error
from app.api.routes.invoices_read import authenticated_workspace
from app.api.routes.review_commands import CsrfHeader, _error
from app.api.schemas.invoices import ErrorResponse
from app.application.csv_snapshots import (
    CsvDownload,
    CsvSnapshotError,
    CsvSnapshotService,
    SnapshotStatus,
)
from app.application.queries import QueryError
from app.security.sessions import (
    CsrfInvalidError,
    SessionExpiredError,
    SessionRequiredError,
)


_UNAVAILABLE_RESPONSE = {
    "model": ErrorResponse,
    "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
}


class CreateCsvSnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all_current_approved"]


class CsvRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                locations = {
                    tuple(str(part).lower() for part in issue["loc"])
                    for issue in error.errors()
                }
                if ("header", "x-csrf-token") in locations:
                    return _error("CSRF_INVALID", 403)
                if ("path", "csv_snapshot_id") in locations:
                    return _error("CSV_SNAPSHOT_NOT_FOUND", 404)
                if any(location[0] == "header" for location in locations):
                    return _error("INVALID_FIELD", 400)
                return _error("INVALID_FILTER", 400)
            except SessionRequiredError:
                return _error("SESSION_REQUIRED", 401)
            except SessionExpiredError:
                return _error("SESSION_EXPIRED", 401)
            except CsrfInvalidError:
                return _error("CSRF_INVALID", 403)
            except (CsvSnapshotError, QueryError) as error:
                if error.status_code == 503:
                    return _retryable_error(uuid4(), error.code, 503, retry_after=1)
                return _error(error.code, error.status_code)
            except (DBAPIError, DatabaseTimeout):
                return _retryable_error(uuid4(), "DATABASE_UNAVAILABLE", 503, retry_after=1)

        return handle


class CsvDownloadResponse(StreamingResponse):
    def __init__(self, service: CsvSnapshotService, download: CsvDownload) -> None:
        self._service = service
        self._download = download
        digest = b64encode(bytes.fromhex(download.sha256)).decode("ascii")
        super().__init__(
            self._chunks(),
            media_type="text/csv",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": 'attachment; filename="approved-invoices.csv"',
                "Content-Length": str(download.byte_size),
                "Digest": f"SHA-256={digest}",
            },
        )

    def _chunks(self) -> Iterator[bytes]:
        while chunk := self._download.stream.read(64 * 1024):
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            with fail_after(max(0, self._download.deadline - monotonic())):
                await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await run_in_threadpool(self._service.close_download, self._download)


router = APIRouter(prefix="/api/v1/csv-snapshots", tags=["CSV"], route_class=CsvRoute)
CsvIdempotencyKey = Annotated[UUID, Header(alias="X-Idempotency-Key")]


def _service(request: Request) -> CsvSnapshotService:
    return CsvSnapshotService(
        request.app.state.database_engine,
        request.app.state.document_store,
        lifetime_seconds=request.app.state.settings.csv_artifact_lifetime_seconds,
    )


@router.post(
    "",
    operation_id="createCsvSnapshot",
    status_code=202,
    responses={
        **{status: {"model": ErrorResponse} for status in (400, 401, 403, 409)},
        503: _UNAVAILABLE_RESPONSE,
    },
    openapi_extra={
        "x-error-codes": [
            "CSRF_INVALID",
            "IDEMPOTENCY_CONFLICT",
            "INVALID_FIELD",
            "INVALID_FILTER",
            "DATABASE_UNAVAILABLE",
            "STORAGE_UNAVAILABLE",
        ]
    },
)
def create_csv_snapshot(
    request: Request,
    payload: CreateCsvSnapshotRequest,
    csrf_token: CsrfHeader,
    idempotency_key: CsvIdempotencyKey,
) -> SnapshotStatus:
    if (
        request.headers.get("Origin")
        not in request.app.state.settings.auth_allowed_origins
    ):
        raise CsrfInvalidError()
    security = request.app.state.session_security
    actor = security.authenticate_mutation(
        request.cookies.get(security.cookie_name), csrf_token
    ).operator_id
    return _service(request).create(
        actor_id=actor, idempotency_key=idempotency_key, scope=payload.scope
    )


@router.get(
    "/{csv_snapshot_id}",
    operation_id="getCsvSnapshot",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: _UNAVAILABLE_RESPONSE},
    openapi_extra={"x-error-codes": ["CSV_SNAPSHOT_NOT_FOUND", "DATABASE_UNAVAILABLE"]},
)
def get_csv_snapshot(request: Request, csv_snapshot_id: UUID) -> SnapshotStatus:
    return _service(request).get(authenticated_workspace(request), csv_snapshot_id)


@router.get(
    "/{csv_snapshot_id}/download",
    operation_id="downloadCsvSnapshot",
    response_class=Response,
    responses={
        200: {
            "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                name: {"schema": {"type": "string"}}
                for name in ("Cache-Control", "Content-Disposition", "Digest")
            },
        },
        **{status: {"model": ErrorResponse} for status in (401, 404, 409, 410)},
        503: _UNAVAILABLE_RESPONSE,
    },
    openapi_extra={
        "x-error-codes": [
            "CSV_SNAPSHOT_NOT_FOUND",
            "CSV_NOT_READY",
            "EXPORT_FAILED",
            "ARTIFACT_EXPIRED",
            "DATABASE_UNAVAILABLE",
            "STORAGE_UNAVAILABLE",
        ]
    },
)
def download_csv_snapshot(request: Request, csv_snapshot_id: UUID) -> StreamingResponse:
    service = _service(request)
    return CsvDownloadResponse(
        service,
        service.open_download(authenticated_workspace(request), csv_snapshot_id),
    )
