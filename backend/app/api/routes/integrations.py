"""Authenticated Product API for non-secret Sheets configuration."""

from datetime import datetime
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.api.routes.invoices_read import authenticated_workspace
from app.api.routes.review_commands import _error
from app.api.schemas.invoices import ErrorResponse
from app.application.integration_config import SheetsConfigurationChange, SheetsConfigurationProjection, SheetsConfigurationService
from app.application.queries import QueryError
from app.application.review_commands import ReviewCommandError
from app.domain.states import IntegrationEvidenceState
from app.security.sessions import CsrfInvalidError, SessionExpiredError, SessionRequiredError


router = APIRouter(prefix="/api/v1/integrations/sheets", tags=["Integrations"])

_RISK_HEADER = "X-Sheets-Superseded-Remote-Risk"
_SECRET_FIELDS = {
    "accesstoken", "apikey", "authorization", "clientemail", "clientsecret", "credential", "credentials",
    "credentialsfile", "credentialsjson", "googleapplicationcredentials", "oauthclientsecret", "oauthtoken",
    "password", "privatekey", "privatekeyid", "refreshtoken", "secret", "serviceaccount",
    "serviceaccountcredentials", "serviceaccountjson", "token",
}
_TargetIdentifier = Annotated[str, Field(min_length=1, max_length=512)]
_Column = Annotated[str, Field(min_length=1, max_length=200)]
_Mode = Literal["disabled", "mock", "live"]


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SheetsTarget(_ClosedModel):
    spreadsheet_id: _TargetIdentifier
    worksheet_id: _TargetIdentifier


class SheetsColumnMapping(_ClosedModel):
    invoice_id: _Column
    vendor_name: _Column
    invoice_number: _Column
    invoice_date: _Column
    due_date: _Column
    currency: _Column
    subtotal: _Column
    tax: _Column
    total: _Column
    approved_at: _Column


class UpdateSheetsConfigurationRequest(_ClosedModel):
    model_config = ConfigDict(strict=True)
    base_version: Annotated[int, Field(ge=0)]
    mode: _Mode
    enabled: bool
    target: SheetsTarget | None
    column_mapping: SheetsColumnMapping | None


class VerifySheetsRequest(_ClosedModel):
    model_config = ConfigDict(strict=True)
    configuration_version: Annotated[int, Field(ge=1)]


class SheetsVerification(_ClosedModel):
    verification_id: UUID | None
    state: IntegrationEvidenceState
    evidence_scopes_completed: list[Literal["mock_contract", "credentialed_sandbox", "deterministic_fault_evidence"]]
    credentialed_checks: list[Literal[
        "authentication", "permissions", "mapping", "create", "update", "read", "write", "reconciliation_read",
    ]]
    deterministic_fault_checks: list[Literal[
        "quota_or_rate_limit", "timeout", "transient_failure", "ambiguous_response", "remote_conflict", "safe_reconciliation",
    ]]
    verified_at: datetime | None = None
    failure_category: Literal["AUTHENTICATION", "PERMISSION", "MAPPING", "TRANSIENT", "REMOTE_CONFLICT", "AMBIGUOUS"] | None = None
    request_id: UUID | None = None


class SheetsConfiguration(_ClosedModel):
    configuration_id: UUID | None
    version: Annotated[int, Field(ge=0)]
    mode: Literal["not_configured", "disabled", "mock", "live"]
    enabled: bool
    target: SheetsTarget | None
    column_mapping: SheetsColumnMapping | None
    verification: SheetsVerification


def _responses(*codes: int, risk_description: str | None = None) -> dict:
    responses = {code: {"model": ErrorResponse} for code in codes}
    if risk_description is not None:
        responses[200] = {"headers": {_RISK_HEADER: {
            "description": risk_description, "schema": {"type": "string", "enum": ["true", "false"]},
        }}}
    return responses


def _metadata(model: type[_ClosedModel], errors: list[str], *, creates_receipt: bool = True) -> dict:
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)  # Nested request models are also emitted by the configuration response.
    return {
        "parameters": [
            {"name": "X-CSRF-Token", "in": "header", "required": True, "schema": {"type": "string"}},
            {"name": "X-Idempotency-Key", "in": "header", "required": True, "schema": {"type": "string", "format": "uuid"}},
        ],
        "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
        "x-error-codes": ["CSRF_INVALID", *(["IDEMPOTENCY_CONFLICT"] if creates_receipt else []), *errors],
    }


@router.get(
    "", operation_id="getSheetsConfiguration", response_model=SheetsConfiguration,
    responses=_responses(401, 503, risk_description="Older configuration versions still have unresolved remote-write risk."),
    openapi_extra={"x-error-codes": ["DATABASE_UNAVAILABLE"]},
)
def get_sheets_configuration(request: Request, response: Response) -> dict | JSONResponse:
    try:
        workspace_id = authenticated_workspace(request)
        projection = _service(request).get(workspace_id)
    except QueryError as error:
        return _error(error.code, error.status_code)
    except (DBAPIError, DatabaseTimeout):
        return _error("DATABASE_UNAVAILABLE", 503)
    return _configuration_body(projection, response)


@router.put(
    "", operation_id="updateSheetsConfiguration", response_model=SheetsConfiguration,
    responses=_responses(400, 401, 403, 409, 422, 503, risk_description=(
        "Older configuration versions had unresolved remote-write risk at save time. Replay retains that observation."
    )),
    openapi_extra=_metadata(UpdateSheetsConfigurationRequest, [
        "INVALID_FIELD", "INVALID_MAPPING", "SECRET_FIELD_FORBIDDEN", "CONFIGURATION_CONFLICT", "LIVE_SHEETS_UNAVAILABLE",
        "DATABASE_UNAVAILABLE",
    ]),
)
async def update_sheets_configuration(request: Request, response: Response) -> dict | JSONResponse:
    try:
        actor_id, key = await run_in_threadpool(_authenticate_mutation, request)
        payload = await _json(request)
        if _contains_secret_field(payload):
            raise ReviewCommandError("SECRET_FIELD_FORBIDDEN", 400)
        try:
            change = SheetsConfigurationChange(**UpdateSheetsConfigurationRequest.model_validate(payload).model_dump())
        except ValidationError as error:
            fields = {item["loc"][0] for item in error.errors(include_input=False) if item["loc"]}
            mapping_fields = {"target", "column_mapping", "enabled", "mode"}
            if fields and fields <= mapping_fields:
                raise ReviewCommandError("INVALID_MAPPING", 422) from None
            raise ReviewCommandError("INVALID_FIELD", 400) from None
        if change.mode == "live":
            return _live_unavailable()
        projection = await run_in_threadpool(_service(request).save, actor_id=actor_id, idempotency_key=key, change=change)
    except (SessionRequiredError, SessionExpiredError, CsrfInvalidError, ReviewCommandError, DBAPIError, DatabaseTimeout) as error:
        return _mutation_error(error)
    return _configuration_body(projection, response)


@router.post(
    "/verify", operation_id="verifySheetsConfiguration", status_code=409, response_model=ErrorResponse,
    summary="Reject live Sheets verification in the Portfolio Edition",
    responses=_responses(400, 401, 403, 503),
    openapi_extra=_metadata(VerifySheetsRequest, [
        "INVALID_FIELD", "LIVE_SHEETS_UNAVAILABLE", "DATABASE_UNAVAILABLE",
    ], creates_receipt=False),
)
async def verify_sheets_configuration(request: Request) -> JSONResponse:
    try:
        await run_in_threadpool(_authenticate_mutation, request)
        try:
            VerifySheetsRequest.model_validate(await _json(request))
        except ValidationError:
            raise ReviewCommandError("INVALID_FIELD", 400) from None
    except (SessionRequiredError, SessionExpiredError, CsrfInvalidError, ReviewCommandError, DBAPIError, DatabaseTimeout) as error:
        return _mutation_error(error)
    return _live_unavailable()


def _live_unavailable() -> JSONResponse:
    return _error("LIVE_SHEETS_UNAVAILABLE", 409, message="This Portfolio Edition supports mock Google Sheets only.")


def _service(request: Request) -> SheetsConfigurationService:
    state = request.app.state
    return SheetsConfigurationService(
        state.database_engine, verification_delivery=getattr(state, "sheets_verification_delivery", None),
    )


def _configuration_body(projection: SheetsConfigurationProjection, response: Response) -> dict:
    response.headers[_RISK_HEADER] = "true" if projection.superseded_remote_risk else "false"
    return projection.body


def _authenticate_mutation(request: Request) -> tuple[UUID, str]:
    state = request.app.state
    if request.headers.get("Origin") not in state.settings.auth_allowed_origins:
        raise CsrfInvalidError()
    security = state.session_security
    actor = security.authenticate_mutation(request.cookies.get(security.cookie_name), request.headers.get("X-CSRF-Token"))
    submitted_key = request.headers.get("X-Idempotency-Key", "")
    try:
        key = str(UUID(submitted_key))
    except ValueError:
        raise ReviewCommandError("INVALID_FIELD", 400) from None
    if key != submitted_key.lower():
        raise ReviewCommandError("INVALID_FIELD", 400)
    return actor.operator_id, key


async def _json(request: Request) -> object:
    try:
        return await request.json()
    except (ValueError, RecursionError):
        raise ReviewCommandError("INVALID_FIELD", 400) from None


def _contains_secret_field(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    fields = ("target", "column_mapping")
    for position in (payload, *(payload.get(field) for field in fields)):
        if isinstance(position, dict) and any(re.sub(r"[^a-z0-9]", "", key.lower()) in _SECRET_FIELDS for key in position):
            return True
    return False


def _mutation_error(error: Exception) -> JSONResponse:
    if isinstance(error, ReviewCommandError):
        return _error(error.code, error.status_code)
    if isinstance(error, SessionRequiredError):
        return _error("SESSION_REQUIRED", 401)
    if isinstance(error, SessionExpiredError):
        return _error("SESSION_EXPIRED", 401)
    if isinstance(error, CsrfInvalidError):
        return _error("CSRF_INVALID", 403)
    return _error("DATABASE_UNAVAILABLE", 503)
