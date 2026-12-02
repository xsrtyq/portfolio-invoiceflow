"""Authenticated durable upload route."""

from __future__ import annotations

from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.api.schemas.invoices import ErrorResponse, RetryInfo, UploadAcceptedResponse
from app.application.intake import IntakeError, InvoiceIntakeService
from app.documents.limits import UploadCapacityError
from app.documents.local_volume import StorageUnavailable
from app.documents.multipart import InvalidUploadForm, bounded_upload_form
from app.documents.preflight import PreflightError
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


router = APIRouter(prefix="/api/v1/invoices", tags=["Invoices"])


UPLOAD_OPENAPI_EXTRA = {
    "parameters": [
        {
            "name": "X-CSRF-Token",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "minLength": 32, "maxLength": 256},
        },
        {
            "name": "X-Idempotency-Key",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "format": "uuid"},
        },
    ],
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["document"],
                    "properties": {
                        "document": {"type": "string", "format": "binary"}
                    },
                }
            }
        },
    },
}


RETRY_AFTER_HEADER = {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}}

ERROR_RESPONSES = {
    400: {"model": ErrorResponse, "description": "Invalid request"},
    401: {"model": ErrorResponse, "description": "Authentication required"},
    403: {"model": ErrorResponse, "description": "CSRF validation failed"},
    409: {"model": ErrorResponse, "description": "Idempotency conflict"},
    413: {"model": ErrorResponse, "description": "Document limit exceeded"},
    415: {"model": ErrorResponse, "description": "Document is not supported"},
    429: {
        "model": ErrorResponse,
        "description": "Upload capacity exhausted",
        "headers": RETRY_AFTER_HEADER,
    },
    503: {
        "model": ErrorResponse,
        "description": "A required dependency is unavailable",
        "headers": RETRY_AFTER_HEADER,
    },
}


@router.post(
    "",
    response_model=UploadAcceptedResponse,
    status_code=202,
    operation_id="uploadInvoice",
    responses=ERROR_RESPONSES,
    openapi_extra=UPLOAD_OPENAPI_EXTRA,
)
async def upload_invoice(request: Request) -> JSONResponse:
    request_id = uuid4()
    if request.headers.get("Origin") not in request.app.state.settings.auth_allowed_origins:
        return _error(request_id, "CSRF_INVALID", 403)
    try:
        session_service = request.app.state.session_security
        session = await run_in_threadpool(
            session_service.authenticate_mutation,
            request.cookies.get(session_service.cookie_name),
            request.headers.get("X-CSRF-Token"),
        )
        canonical_idempotency_key = _canonical_idempotency_key(
            request.headers.get("X-Idempotency-Key")
        )
        if canonical_idempotency_key is None:
            return _error(request_id, "INVALID_FIELD", 400)
        service: InvoiceIntakeService = request.app.state.invoice_intake_service
        if service is None:
            raise StorageUnavailable()
        with service.admit_upload() as accept:
            async with bounded_upload_form(request, service.limits.max_bytes) as form:
                documents = form.getlist("document")
                if len(documents) != 1 or not isinstance(documents[0], UploadFile):
                    return _error(request_id, "INVALID_FIELD", 400)
                document = documents[0]
                accepted = await run_in_threadpool(
                    accept,
                    session=session,
                    idempotency_key=canonical_idempotency_key,
                    source=document.file,
                    declared_media_type=document.content_type,
                )
    except InvalidUploadForm:
        return _error(request_id, "INVALID_FIELD", 400)
    except SessionRequiredError:
        return _error(request_id, "SESSION_REQUIRED", 401)
    except SessionExpiredError:
        return _error(request_id, "SESSION_EXPIRED", 401)
    except CsrfInvalidError:
        return _error(request_id, "CSRF_INVALID", 403)
    except UploadCapacityError:
        return _error(request_id, "UPLOAD_CAPACITY", 429, retry_after=1)
    except PreflightError as error:
        status_code = 413 if error.code in {"FILE_LIMIT", "PAGE_LIMIT", "PIXEL_LIMIT"} else 415
        return _error(request_id, error.code, status_code)
    except StorageUnavailable:
        return _error(request_id, "STORAGE_UNAVAILABLE", 503, retry_after=1)
    except IntakeError as error:
        status_code = (
            409
            if error.code == "IDEMPOTENCY_CONFLICT"
            else 429
            if error.code == "UPLOAD_CAPACITY"
            else 503
            if error.code in {"DATABASE_UNAVAILABLE", "STORAGE_UNAVAILABLE"}
            else 401
        )
        return _error(
            request_id,
            error.code,
            status_code,
            retry_after=1 if status_code in {429, 503} else None,
        )

    body = UploadAcceptedResponse(
        invoice_id=accepted.invoice_id,
        processing_intent_id=accepted.processing_intent_id,
        run_id=accepted.run_id,
    )
    return JSONResponse(status_code=202, content=body.model_dump(mode="json"), headers={"ETag": accepted.etag})


def _canonical_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _error(request_id: UUID, code: str, status_code: int, *, retry_after: int | None = None) -> JSONResponse:
    disposition = "retry_after" if retry_after is not None else "none"
    body = ErrorResponse(
        code=code,
        message="The request could not be accepted.",
        request_id=request_id,
        field_errors=[],
        retry=RetryInfo(disposition=disposition, retry_after_seconds=retry_after),
        current_etag=None,
    )
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"), headers=headers)
