import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Annotated, AsyncIterator

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from huey import PostgresHuey
from pydantic import Field, RootModel
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.api.exception_boundary import unexpected_http_error
from app.api.routes.csv import router as csv_router
from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.effects import router as effects_router
from app.api.routes.deletion import router as deletion_router
from app.api.routes.health import router as health_router
from app.api.routes.invoices import router as invoices_router
from app.api.routes.invoices_read import router as invoices_read_router
from app.api.routes.integrations import router as integrations_router
from app.api.routes.lifecycle import router as lifecycle_router
from app.api.routes.processing_retry import router as processing_retry_router
from app.api.routes.reprocess import router as reprocess_router
from app.api.routes.review_commands import router as review_commands_router
from app.api.routes.review_queue import router as review_queue_router
from app.api.routes.runs_read import router as runs_read_router
from app.api.routes.session import router as session_router
from app.application.intake import InvoiceIntakeService
from app.application.queries import ReadProjectionService
from app.core.config import load_api_settings as load_settings
from app.core.config import load_sheets_production_settings
from app.core.logging import configure_api_exception_logging, configure_logging
from app.documents.limits import IntakeLimits, UploadAdmission
from app.documents.local_volume import LocalVolume, StorageUnavailable
from app.health.runtime import RuntimeHealthProbe
from app.health.service import HealthService
from app.persistence.repositories.effects import SHEETS_PRODUCTION_BINDING_OPTION
from app.security.sessions import SessionSecurityService
from app.workers.effect_dispatcher import EFFECT_QUEUE_NAME, make_effect_delivery

CONTRACT_VERSION = "1.0.0"
FREEZE_IDENTITY = "sha256:d8490a9a433da1a6ad795ef3d637412fc5e63378a020e4c90ae727255d119d61"
DECIMAL_MONEY_PATTERN = r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$"
_OPENAPI_SCHEMA_PROJECTION = Path(__file__).parent / "api" / "schemas" / "openapi_success.json"


class DecimalMoney(RootModel[Annotated[str, Field(pattern=DECIMAL_MONEY_PATTERN)]]):
    """The frozen wire representation for monetary values."""


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = load_settings()
    sheets_production = load_sheets_production_settings()
    application.state.settings = settings
    database_url = make_url(settings.database_url)
    connect_args = {} if "connect_timeout" in database_url.query else {"connect_timeout": 5}
    application.state.database_engine = create_engine(
        database_url, pool_pre_ping=True, connect_args=connect_args, hide_parameters=True,
        execution_options={
            SHEETS_PRODUCTION_BINDING_OPTION: sheets_production.binding if sheets_production is not None else None,
        },
    )
    application.state.session_security = SessionSecurityService(application.state.database_engine, settings)
    signing_key = settings.read_cursor_signing_key
    application.state.read_projection_service = (
        None if signing_key is None else ReadProjectionService(
            application.state.database_engine, cursor_key=signing_key.get_secret_value(),
        )
    )
    try:
        document_store = LocalVolume(settings.document_store_root)
    except StorageUnavailable:
        # Keep health observable; no fallback store or intake acceptance.
        document_store = None
    application.state.document_store = document_store
    application.state.invoice_intake_service = None if document_store is None else InvoiceIntakeService(
        application.state.database_engine,
        document_store,
        UploadAdmission(settings.concurrent_upload_limit),
        unclaimed_republish_seconds=settings.unclaimed_republish_seconds,
        limits=IntakeLimits(
            max_bytes=settings.upload_max_bytes,
            max_pdf_pages=settings.pdf_page_limit,
            max_raster_pixels=settings.raster_pixel_limit,
            max_raster_side=settings.raster_max_side,
            max_concurrent_streams=settings.concurrent_upload_limit,
        ),
        pending_intent_limit=settings.pending_intent_limit,
    )
    application.state.health_probe = RuntimeHealthProbe(
        application.state.database_engine, settings, document_store,
    )
    effect_queue: PostgresHuey | None = None
    effect_publisher: Callable[[str], None] | None = None
    effect_queue_lock = Lock()

    def publish_effect(effect_id: str) -> None:
        nonlocal effect_queue, effect_publisher
        with effect_queue_lock:
            if effect_publisher is None:
                dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
                effect_queue = PostgresHuey(
                    EFFECT_QUEUE_NAME, dsn=dsn, blocking=False, results=False, immediate=False,
                )
                effect_publisher = make_effect_delivery(
                    effect_queue, batch_size=settings.dispatcher_batch_size,
                )
            publish = effect_publisher
        publish(effect_id)

    application.state.effect_delivery = publish_effect
    configure_logging()
    configure_api_exception_logging()
    try:
        yield
    finally:
        try:
            if effect_queue is not None:
                effect_queue.storage.close()
        finally:
            application.state.health_probe.dispose()
            application.state.database_engine.dispose()


app = FastAPI(
    title="InvoiceFlow API",
    version=CONTRACT_VERSION,
    description="InvoiceFlow API scaffold; product routes are added by their assigned tasks.",
    lifespan=lifespan,
    exception_handlers={500: unexpected_http_error},
)
app.state.health_service = HealthService()
app.include_router(health_router)
app.include_router(session_router)
app.include_router(invoices_router)
app.include_router(dashboard_router)
app.include_router(effects_router)
app.include_router(integrations_router)
app.include_router(deletion_router)
app.include_router(csv_router)
app.include_router(invoices_read_router)
app.include_router(review_queue_router)
app.include_router(review_commands_router)
app.include_router(lifecycle_router)
app.include_router(reprocess_router)
app.include_router(runs_read_router)
app.include_router(processing_retry_router)


@app.get("/", tags=["Scaffold"])
def scaffold_metadata() -> dict[str, str]:
    """Expose only non-sensitive scaffold metadata before product routes exist."""
    return {"contract_version": CONTRACT_VERSION, "freeze_identity": FREEZE_IDENTITY}


def _apply_frozen_openapi_schemas(schema: dict) -> None:
    def parameter_key(parameter: dict) -> tuple[str, str]:
        location, name = parameter["in"], parameter["name"]
        return location, name.casefold() if location == "header" else name

    projection = json.loads(_OPENAPI_SCHEMA_PROJECTION.read_text(encoding="utf-8"))
    components = schema["components"]["schemas"]
    projected_components = projection["schemas"]
    # The native HealthResponse already matches the frozen body for both 200 and 503.
    del projected_components["HealthResponse"]
    if conflicts := (components.keys() & projected_components.keys()) - {"ErrorResponse", "RetryInfo"}:
        raise ValueError(f"Frozen OpenAPI schema names already in use: {sorted(conflicts)}")
    components.update(projected_components)

    operations = {
        operation["operationId"]: operation
        for path in schema["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    for operation_id, frozen_parameters in projection["parameters"].items():
        parameters = {
            parameter_key(parameter): parameter
            for parameter in operations[operation_id].get("parameters", [])
        }
        for frozen in frozen_parameters:
            parameters[parameter_key(frozen)]["schema"] = frozen["schema"]

    for operation_id, errors in projection["error_responses"].items():
        responses = operations[operation_id]["responses"]
        if "500" in errors:
            if "500" in responses:
                raise ValueError(f"OpenAPI 500 response already defined for {operation_id}")
            responses["500"] = projection["unexpected_error"]["response"]
        for status, response_schema in errors.items():
            media = responses[status]["content"]["application/json"]
            if media.get("schema") != response_schema:
                raise ValueError(f"Unexpected OpenAPI {status} JSON schema for {operation_id}")

    for operation_id, projected_responses in projection["response_headers"].items():
        responses = operations[operation_id]["responses"]
        for status, projected_headers in projected_responses.items():
            headers = responses[status].setdefault("headers", {})
            declared_names = {name.casefold() for name in headers}
            for name, header in projected_headers.items():
                if name.casefold() not in declared_names:
                    headers[name] = header

    schema["x-inherited-error-codes"]["unexpected_before_response"] = projection["unexpected_error"]["rule"]

    for operation_id, response_schema in projection["responses"].items():
        media = operations[operation_id]["responses"]["200"]["content"]["application/json"]
        if media.get("schema"):
            raise ValueError(f"OpenAPI 200 JSON schema already defined for {operation_id}")
        media["schema"] = response_schema


def _openapi_with_freeze_metadata() -> dict:
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    components = schema.setdefault("components", {})
    components.setdefault("securitySchemes", {})["cookieAuth"] = {
        "type": "apiKey",
        "in": "cookie",
        "name": "__Host-invoiceflow_session",
        "description": "Explicit insecure loopback development uses invoiceflow_dev_session instead.",
    }
    schema["security"] = [{"cookieAuth": []}]
    schema["paths"]["/"]["get"]["security"] = []
    schema["x-inherited-error-codes"] = {
        "cookie_authenticated": {
            "applies_when": "The operation's effective security includes cookieAuth.",
            "codes": ["SESSION_REQUIRED", "SESSION_EXPIRED"],
            "rule": "Declare operation-specific errors without duplicating inherited authentication failures.",
        },
    }
    schema["info"]["x-invoiceflow-contract-version"] = CONTRACT_VERSION
    schema["info"]["x-invoiceflow-freeze-identity"] = FREEZE_IDENTITY
    for path, method in (
        ("/api/v1/session/login", "post"),
        ("/api/v1/csv-snapshots", "post"),
        ("/api/v1/csv-snapshots/{csv_snapshot_id}", "get"),
        ("/api/v1/csv-snapshots/{csv_snapshot_id}/download", "get"),
    ):
        schema["paths"][path][method]["responses"].pop("422", None)
    # ReadRoute maps framework path and query validation errors to contract 404 or 400 responses.
    for path in (
        "/api/v1/invoices",
        "/api/v1/invoices/{invoice_id}",
        "/api/v1/invoices/{invoice_id}/history",
        "/api/v1/invoices/{invoice_id}/document",
        "/api/v1/review-queue",
        "/api/v1/automation-runs",
        "/api/v1/automation-runs/{run_id}",
        "/api/v1/invoices/{invoice_id}/effects/{effect_id}",
    ):
        responses = schema["paths"][path]["get"]["responses"]
        validation_schema = responses.get("422", {}).get("content", {}).get("application/json", {}).get("schema")
        if validation_schema == {"$ref": "#/components/schemas/HTTPValidationError"}:
            del responses["422"]
    components.setdefault("schemas", {})["DecimalMoney"] = DecimalMoney.model_json_schema()
    _apply_frozen_openapi_schemas(schema)
    app.openapi_schema = schema
    return schema


app.openapi = _openapi_with_freeze_metadata
