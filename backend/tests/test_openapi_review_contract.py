import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize(
    ("method", "path", "operation_id", "specific_codes"),
    [
        ("patch", "revision", "editInvoiceRevision", set()),
        ("post", "approve", "approveInvoice", {"APPROVAL_BLOCKED", "DUPLICATE_UNRESOLVED"}),
        ("post", "duplicate-resolution", "resolveDuplicate", {"DUPLICATE_FINDING_NOT_CURRENT", "REASON_REQUIRED"}),
    ],
)
def test_review_command_openapi_matches_frozen_response_metadata(
    method: str, path: str, operation_id: str, specific_codes: set[str],
) -> None:
    schema = TestClient(app).get("/openapi.json").json()
    operation = schema["paths"][f"/api/v1/invoices/{{invoice_id}}/{path}"][method]

    assert operation["operationId"] == operation_id
    responses = operation["responses"]
    assert set(responses) == {"200", "400", "401", "403", "404", "409", "412", "422", "500"}
    for status in ("200", "409", "412"):
        assert responses[status]["headers"]["ETag"]["schema"] == {"type": "string"}
    for status in ("400", "401", "403", "404", "409", "412", "422", "500"):
        assert responses[status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse",
        }

    assert operation.get("security", schema.get("security")) == [{"cookieAuth": []}]
    assert set(operation["x-error-codes"]) == specific_codes | {
        "CSRF_INVALID", "IDEMPOTENCY_CONFLICT", "REVISION_CONFLICT", "STATE_CONFLICT",
        "INVALID_FIELD", "INVOICE_NOT_FOUND",
    }
