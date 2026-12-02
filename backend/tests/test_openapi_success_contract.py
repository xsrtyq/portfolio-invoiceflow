import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_openapi_schema_projection_has_current_frozen_source() -> None:
    backend = Path(__file__).resolve().parents[1]
    projection = json.loads(
        (backend / "app" / "api" / "schemas" / "openapi_success.json").read_text(encoding="utf-8")
    )
    contract = (backend.parent / "project" / "contracts.md").read_text(encoding="utf-8")
    yaml = contract.split("```yaml\n", 1)[1].split("\n```", 1)[0] + "\n"
    assert projection["source_sha256"] == hashlib.sha256(yaml.encode("utf-8")).hexdigest(), (
        "Run python scripts/sync_openapi_success_schemas.py to refresh the runtime OpenAPI schemas"
    )


@pytest.fixture(scope="module")
def mounted_openapi():
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(
    "operation_id, required_fields, header",
    [
        ("login", {"operator", "csrf_token"}, "Set-Cookie"),
        ("getSession", {"operator", "csrf_token"}, None),
        ("getDashboardSummary", {"counts", "recent_activity"}, None),
        ("listInvoices", {"items", "page"}, None),
        ("getInvoice", {"current_revision", "action_eligibility"}, "ETag"),
        ("listInvoiceHistory", {"items", "page"}, None),
        ("listReviewQueue", {"items", "page"}, None),
        ("editInvoiceRevision", {"current_revision", "action_eligibility"}, "ETag"),
        ("approveInvoice", {"current_revision", "action_eligibility"}, "ETag"),
        ("rejectInvoice", {"current_revision", "action_eligibility"}, "ETag"),
        ("resolveDuplicate", {"current_revision", "action_eligibility"}, "ETag"),
        ("reopenInvoice", {"current_revision", "action_eligibility"}, "ETag"),
        ("listAutomationRuns", {"items", "page"}, None),
        ("getAutomationRun", {"run_id", "processing_intent_id"}, None),
        ("getExternalEffect", {"effect_id", "configuration_version"}, None),
    ],
)
def test_mounted_operations_declare_typed_success_bodies(
    mounted_openapi, operation_id, required_fields, header,
):
    operation = next(
        operation
        for operations in mounted_openapi["paths"].values()
        for operation in operations.values()
        if operation["operationId"] == operation_id
    )
    response = operation["responses"]["200"]
    reference = response["content"]["application/json"]["schema"]["$ref"]
    component = mounted_openapi["components"]["schemas"][reference.removeprefix("#/components/schemas/")]
    # InvoiceDetail adds its fields to InvoiceSummary via composition.
    fields = set(component.get("required", ()))
    for part in component.get("allOf", ()):
        fields.update(part.get("required", ()))
    assert required_fields <= fields
    if header is not None:
        assert header in response["headers"]
