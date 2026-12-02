"""Frozen HTTP boundary for local opaque sessions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException

from app.api.schemas.invoices import ErrorResponse

from app.security.sessions import (
    CsrfInvalidError,
    InvalidCredentialsError,
    LoginRateLimitedError,
    OriginNotAllowedError,
    SessionExpiredError,
    SessionRequiredError,
    SessionSecurityService,
)


router = APIRouter(prefix="/api/v1/session", tags=["Session"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_identifier: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1024)


def _error(code: str, message: str, status_code: int, *, retry_after: int | None = None) -> JSONResponse:
    response = JSONResponse(
        status_code=status_code,
        content={
            "code": code,
            "message": message,
            "request_id": str(uuid4()),
            "field_errors": [],
            "retry": {
                "disposition": "retry_after" if retry_after is not None else "reauthenticate" if code.startswith("SESSION_") else "operator_action",
                "retry_after_seconds": retry_after,
            },
            "current_etag": None,
        },
    )
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return response


class _LoginRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                pass
            except HTTPException as error:
                # FastAPI wraps JSON decoder failures such as invalid Unicode in an HTTP 400.
                if error.status_code != 400 or not isinstance(error.__cause__, (ValueError, RecursionError)):
                    raise
            # Validation diagnostics can contain credentials and names supplied by the caller.
            return _error("INVALID_FIELD", "invalid login request", 400)

        return handle


_login_router = APIRouter(route_class=_LoginRoute)


def _service(request: Request) -> SessionSecurityService:
    return SessionSecurityService(request.app.state.database_engine, request.app.state.settings)


def _cookie_value(request: Request, service: SessionSecurityService) -> str | None:
    return request.cookies.get(service.cookie_name)


def _set_session_cookie(response: Response, service: SessionSecurityService, value: str) -> None:
    response.set_cookie(
        key=service.cookie_name,
        value=value,
        httponly=True,
        secure=service.cookie_secure,
        samesite="lax",
        path="/",
    )


def _clear_session_cookies(response: Response) -> None:
    for cookie_name in ("__Host-invoiceflow_session", "invoiceflow_dev_session"):
        response.delete_cookie(key=cookie_name, path="/")


@_login_router.post(
    "/login",
    operation_id="login",
    responses={
        200: {
            "description": "Session established; the cookie is set and the CSRF token is returned only in the body.",
            "headers": {
                "Set-Cookie": {
                    "schema": {"type": "string"},
                    "description": "HTTPS uses __Host-invoiceflow_session; explicit insecure loopback development "
                    "uses invoiceflow_dev_session.",
                },
            },
        },
        400: {"model": ErrorResponse, "description": "Invalid request body or disallowed origin."},
        401: {"model": ErrorResponse, "description": "Invalid operator identifier or password."},
        429: {
            "model": ErrorResponse,
            "description": "Login limit reached.",
            "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}},
        },
        503: {"model": ErrorResponse, "description": "The login database connection is unavailable."},
    },
    openapi_extra={
        "security": [],
        "parameters": [
            {
                "name": "Origin",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "format": "uri"},
                "description": "Must exactly match the configured same-origin allowlist.",
            },
        ],
        "x-error-codes": [
            "INVALID_FIELD", "INVALID_CREDENTIALS", "ORIGIN_NOT_ALLOWED",
            "LOGIN_RATE_LIMITED", "DATABASE_UNAVAILABLE",
        ],
    },
)
def login(payload: LoginRequest, request: Request) -> Response:
    service = _service(request)
    try:
        result = service.login(
            origin=request.headers.get("Origin"),
            operator_identifier=payload.operator_identifier,
            password=payload.password,
            source_ip=request.client.host if request.client is not None else "unknown",
        )
    except OriginNotAllowedError:
        return _error("ORIGIN_NOT_ALLOWED", "origin is not allowed", 400)
    except LoginRateLimitedError as error:
        return _error("LOGIN_RATE_LIMITED", "too many login attempts", 429, retry_after=error.retry_after_seconds)
    except InvalidCredentialsError:
        return _error("INVALID_CREDENTIALS", "invalid operator identifier or password", 401)
    except OperationalError as error:
        sqlstate = getattr(error.orig, "sqlstate", None)
        # Connection errors can occur before PostgreSQL sends a SQLSTATE.
        if error.connection_invalidated or sqlstate is None or sqlstate.startswith("08"):
            return _error("DATABASE_UNAVAILABLE", "database is unavailable", 503)
        raise

    response = JSONResponse(
        status_code=200,
        content={
            "operator": {"operator_id": str(result.session.operator_id), "display_name": result.session.display_name},
            "csrf_token": result.session.csrf_token,
            "idle_expires_at": result.session.idle_expires_at.isoformat(),
            "absolute_expires_at": result.session.absolute_expires_at.isoformat(),
        },
    )
    _set_session_cookie(response, service, result.cookie_value)
    return response


router.include_router(_login_router)


@router.get(
    "",
    operation_id="getSession",
    responses={401: {"model": ErrorResponse, "description": "Authentication is missing, invalid, or expired."}},
    openapi_extra={"security": [{"cookieAuth": []}], "x-error-codes": []},
)
def get_session(request: Request) -> Response:
    service = _service(request)
    try:
        result = service.get_session(_cookie_value(request, service))
    except SessionRequiredError:
        return _error("SESSION_REQUIRED", "session is required", 401)
    except SessionExpiredError:
        return _error("SESSION_EXPIRED", "session has expired", 401)
    return JSONResponse(
        status_code=200,
        content={
            "operator": {"operator_id": str(result.operator_id), "display_name": result.display_name},
            "csrf_token": result.csrf_token,
            "idle_expires_at": result.idle_expires_at.isoformat(),
            "absolute_expires_at": result.absolute_expires_at.isoformat(),
        },
    )


@router.delete(
    "",
    operation_id="logout",
    status_code=204,
    responses={403: {"model": ErrorResponse, "description": "CSRF validation failed."}},
    openapi_extra={
        "security": [],
        "parameters": [
            {
                "name": "X-CSRF-Token",
                "in": "header",
                "required": False,
                "schema": {"type": "string", "minLength": 32, "maxLength": 256},
                "description": "Required only when the presented cookie resolves to an active session.",
            },
        ],
        "x-error-codes": ["CSRF_INVALID"],
    },
)
def logout(request: Request) -> Response:
    service = _service(request)
    response = Response(status_code=204)
    try:
        service.logout(_cookie_value(request, service), request.headers.get("X-CSRF-Token"))
    except CsrfInvalidError:
        return _error("CSRF_INVALID", "CSRF validation failed", 403)
    _clear_session_cookies(response)
    return response
