"""Compare mounted read response declarations with the frozen OpenAPI source."""

import re
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.api.schemas.invoices import ErrorResponse
from app.main import app


@pytest.fixture(scope="module")
def frozen_contract() -> str:
    return (Path(__file__).resolve().parents[2] / "project" / "contracts.md").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def mounted_openapi() -> dict:
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    return response.json()


def _frozen_get(contract: str, path: str) -> str:
    path_definition = re.search(rf"(?ms)^  {re.escape(path)}:\n(.*?)(?=^  \S|\Z)", contract)
    assert path_definition is not None
    operation = re.search(r"(?ms)^    get:\n(.*?)(?=^    \S|\Z)", path_definition[1])
    assert operation is not None
    return operation[1]


def _json_response_schema(openapi: dict, response: dict) -> dict:
    schema = response["content"]["application/json"]["schema"]
    return openapi["components"]["schemas"][schema["$ref"].removeprefix("#/components/schemas/")]


@pytest.mark.parametrize(
    "path",
    (
        "/dashboard/summary",
        "/invoices",
        "/invoices/{invoice_id}",
        "/invoices/{invoice_id}/history",
        "/invoices/{invoice_id}/document",
        "/review-queue",
        "/automation-runs",
        "/automation-runs/{run_id}",
        "/invoices/{invoice_id}/effects/{effect_id}",
        "/health",
    ),
)
def test_read_openapi_statuses_security_and_error_metadata(
    frozen_contract: str, mounted_openapi: dict, path: str,
) -> None:
    frozen = _frozen_get(frozen_contract, path)
    expected_id = re.search(r"(?m)^      operationId: (\w+)$", frozen)
    assert expected_id is not None
    error_codes = re.search(r"(?m)^      x-error-codes: \[(.+)\]$", frozen)
    assert error_codes is not None
    expected_statuses = set(re.findall(r"(?m)^        '(\d{3})':", frozen))
    assert "200" in expected_statuses

    root_path = "\n      servers:\n        - url: /\n" in frozen
    mounted_path = path if root_path else f"/api/v1{path}"
    mounted = mounted_openapi["paths"][mounted_path]["get"]

    assert mounted["operationId"] == expected_id[1]
    assert set(mounted["responses"]) == expected_statuses
    assert mounted["x-error-codes"] == error_codes[1].split(", ")

    public = "\n      security: []\n" in frozen
    security = mounted.get("security", mounted_openapi.get("security", []))
    assert security == ([] if public else [{"cookieAuth": []}])

    if public:
        component_name = "Health"
        schema_statuses = expected_statuses - {"500"}
        assert _json_response_schema(mounted_openapi, mounted["responses"]["200"]) == (
            _json_response_schema(mounted_openapi, mounted["responses"]["503"])
        )
    else:
        component_name = "Error"
        schema_statuses = expected_statuses - {"200"}

    required = re.search(rf"(?m)^    {component_name}:\n(?:^      .+\n)*?^      required: \[(.+)\]$", frozen_contract)
    assert required is not None
    expected_fields = set(required[1].split(", "))
    for status in schema_statuses:
        response_schema = _json_response_schema(mounted_openapi, mounted["responses"][status])
        assert set(response_schema["required"]) == expected_fields
        assert set(response_schema["properties"]) == expected_fields
        assert response_schema["additionalProperties"] is False

    outage = re.search(r"(?m)^        '503': \{\$ref: '#/components/responses/(\w+ReadUnavailable)'\}$", frozen)
    if outage:
        description = re.search(rf"(?m)^    {outage[1]}:\n      description: (.+)$", frozen_contract)
        assert description is not None
        assert mounted["responses"]["503"]["description"] == description[1]
        assert "Retry-After" not in mounted["responses"]["503"].get("headers", {})


def test_read_openapi_describes_the_frozen_cookie(mounted_openapi: dict, frozen_contract: str) -> None:
    cookie = re.search(r"(?m)^    cookieAuth:\n      type: (\w+)\n      in: (\w+)\n      name: ([\w-]+)$", frozen_contract)
    assert cookie is not None
    scheme = mounted_openapi["components"]["securitySchemes"]["cookieAuth"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == cookie.groups()
    assert "invoiceflow_dev_session" in scheme["description"]


def test_read_openapi_describes_the_invoice_validator_and_document_stream(mounted_openapi: dict) -> None:
    paths = mounted_openapi["paths"]
    invoice = paths["/api/v1/invoices/{invoice_id}"]["get"]["responses"]["200"]
    assert invoice["headers"]["ETag"]["schema"] == {"type": "string"}

    document = paths["/api/v1/invoices/{invoice_id}/document"]["get"]["responses"]["200"]
    assert document["content"] == {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in ("application/pdf", "image/jpeg", "image/png")
    }
    assert set(document["headers"]) == {"Cache-Control", "X-Content-Type-Options", "Content-Disposition"}
    assert document["headers"]["X-Content-Type-Options"]["schema"]["enum"] == ["nosniff"]


@pytest.mark.parametrize("media_type", ("application/pdf", "image/jpeg", "image/png"))
def test_document_stream_preserves_the_selected_media_type_and_security_headers(
    monkeypatch: pytest.MonkeyPatch, media_type: str,
) -> None:
    invoice_id = UUID("eefc8a52-cf9a-49ba-b8c6-edf8444cd7dd")
    workspace_id = UUID("1159114a-e951-4d3e-b1d1-1c99283f62af")
    body = b"synthetic retained source bytes"
    monkeypatch.setattr(app.state, "session_security", SimpleNamespace(
        cookie_name="__Host-invoiceflow_session", authenticate_read=lambda _: workspace_id,
    ), raising=False)
    monkeypatch.setattr(app.state, "read_projection_service", SimpleNamespace(
        document_asset=lambda *_: {"id": "synthetic-asset", "media_type": media_type},
    ), raising=False)
    monkeypatch.setattr(app.state, "document_store", SimpleNamespace(
        open_read=lambda _: iter([body]),
    ), raising=False)

    response = TestClient(app).get(f"/api/v1/invoices/{invoice_id}/document")

    assert response.status_code == 200
    assert response.content == body
    assert response.headers["content-type"] == media_type
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == "inline"


@pytest.mark.parametrize(
    ("path", "status", "code"),
    (
        ("/invoices?page_size=synthetic-invalid", 400, "INVALID_FILTER"),
        ("/invoices/synthetic-invalid", 404, "INVOICE_NOT_FOUND"),
        ("/invoices/00000000-0000-0000-0000-000000000000/history?page_size=synthetic-invalid", 400, "INVALID_FILTER"),
        ("/invoices/synthetic-invalid/history?page_size=synthetic-invalid", 404, "INVOICE_NOT_FOUND"),
        ("/invoices/synthetic-invalid/document", 404, "INVOICE_NOT_FOUND"),
        ("/review-queue?page_size=synthetic-invalid", 400, "INVALID_FILTER"),
        ("/automation-runs?page_size=synthetic-invalid", 400, "INVALID_FILTER"),
        ("/automation-runs?invoice_id=synthetic-invalid", 400, "INVALID_FILTER"),
        ("/automation-runs/synthetic-invalid", 404, "RUN_NOT_FOUND"),
        ("/invoices/synthetic-invalid/effects/synthetic-effect", 404, "INVOICE_NOT_FOUND"),
    ),
)
def test_read_parameter_rejections_use_the_safe_wire_envelope(path: str, status: int, code: str) -> None:
    # Route parsing and the error mapping run before application services are needed.
    response = TestClient(app).get(f"/api/v1{path}")
    assert response.status_code == status
    assert ErrorResponse.model_validate(response.json()).code == code
    assert "synthetic-invalid" not in response.text
