from pathlib import Path
import re

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import CONTRACT_VERSION, DECIMAL_MONEY_PATTERN, FREEZE_IDENTITY, DecimalMoney, app


def test_every_frozen_operation_is_mounted_at_its_contract_path() -> None:
    source = (Path(__file__).resolve().parents[2] / "project" / "contracts.md").read_text(encoding="utf-8")
    paths = source.split("\npaths:\n", 1)[1].split("\ncomponents:\n", 1)[0]
    expected = {}
    for path, path_definition in re.findall(r"(?ms)^  (/[^:\n]+):\n(.*?)(?=^  /|\Z)", paths):
        for method, definition in re.findall(r"(?ms)^    (get|post|put|patch|delete):\n(.*?)(?=^    (?:get|post|put|patch|delete):|\Z)", path_definition):
            operation = re.search(r"(?m)^      operationId: (\w+)$", definition)
            assert operation is not None
            root_override = "\n      servers:\n        - url: /\n" in definition
            mounted_path = path if root_override else "/api/v1" + path
            public = "\n      security: []\n" in definition
            expected[(mounted_path, method)] = (operation.group(1), [] if public else [{"cookieAuth": []}])

    schema = app.openapi()
    mounted = {
        (path, method): (operation["operationId"], operation.get("security", schema.get("security")))
        for path, operations in schema["paths"].items()
        if path == "/health" or path.startswith("/api/v1/")
        for method, operation in operations.items()
    }
    assert len(expected) == 31
    assert mounted == expected


def test_mounted_response_headers_match_the_frozen_contract() -> None:
    source = (Path(__file__).resolve().parents[2] / "project" / "contracts.md").read_text(encoding="utf-8")
    frozen = yaml.safe_load(source.split("```yaml\n", 1)[1].split("\n```", 1)[0])
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    mounted = response.json()

    def resolve(document: dict, value: dict) -> dict:
        if "$ref" in value:
            _, category, name = value["$ref"].removeprefix("#/").split("/")
            return document["components"][category][name]
        return value

    def response_headers(document: dict) -> dict:
        declarations = {}
        for path, methods in document["paths"].items():
            if path == "/":
                continue
            for operation in methods.values():
                if not isinstance(operation, dict) or "operationId" not in operation:
                    continue
                for status, value in operation["responses"].items():
                    headers = {}
                    for name, declaration in resolve(document, value).get("headers", {}).items():
                        header = resolve(document, declaration)
                        key = name.casefold()
                        assert key not in headers, (operation["operationId"], status, name)
                        headers[key] = (header.get("required", False), header["schema"])
                    declarations[operation["operationId"], status] = headers
        return declarations

    assert response_headers(mounted) == response_headers(frozen)


def test_generated_openapi_embeds_the_frozen_contract_metadata() -> None:
    schema = app.openapi()

    assert schema["info"]["version"] == CONTRACT_VERSION == "1.0.0"
    assert schema["info"]["x-invoiceflow-contract-version"] == CONTRACT_VERSION
    assert schema["info"]["x-invoiceflow-freeze-identity"] == FREEZE_IDENTITY
    assert schema["components"]["schemas"]["DecimalMoney"]["pattern"] == DECIMAL_MONEY_PATTERN


def test_product_operations_inherit_the_safe_500_response() -> None:
    schema = app.openapi()
    rule = schema["x-inherited-error-codes"]["unexpected_before_response"]
    assert rule["codes"] == ["INTERNAL_ERROR"]
    assert "INTERNAL_ERROR" in schema["components"]["schemas"]["FrozenErrorCode"]["enum"]
    operations = [
        operation
        for path, methods in schema["paths"].items()
        if path == "/health" or path.startswith("/api/v1/")
        for operation in methods.values()
    ]
    assert len(operations) == 31
    for operation in operations:
        assert "INTERNAL_ERROR" not in operation.get("x-error-codes", [])
        response = operation["responses"]["500"]
        assert response["content"] == {
            "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}},
        }
        assert set(response["headers"]) == {"X-Request-ID"}
        assert response["headers"]["X-Request-ID"]["required"] is True
        assert response["headers"]["X-Request-ID"]["schema"] == {"type": "string", "format": "uuid"}
    assert "500" not in schema["paths"]["/"]["get"]["responses"]


def test_login_is_the_only_session_operation_with_a_database_unavailable_response() -> None:
    paths = app.openapi()["paths"]
    login = paths["/api/v1/session/login"]["post"]
    assert login["operationId"] == "login"
    assert set(login["x-error-codes"]) == {
        "INVALID_FIELD", "INVALID_CREDENTIALS", "ORIGIN_NOT_ALLOWED", "LOGIN_RATE_LIMITED", "DATABASE_UNAVAILABLE",
    }
    unavailable = login["responses"]["503"]
    assert unavailable["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
    assert "Retry-After" not in unavailable.get("headers", {})
    assert "Set-Cookie" not in unavailable.get("headers", {})
    for operation in paths["/api/v1/session"].values():
        assert "503" not in operation["responses"]
        assert "DATABASE_UNAVAILABLE" not in operation.get("x-error-codes", [])


def test_login_openapi_declares_body_validation_and_origin() -> None:
    login = app.openapi()["paths"]["/api/v1/session/login"]["post"]
    assert login["requestBody"]["required"] is True
    assert login["security"] == []
    origin = next(parameter for parameter in login["parameters"] if parameter["name"] == "Origin")
    assert origin["in"] == "header"
    assert origin["required"] is True
    assert origin["schema"] == {"type": "string", "format": "uri"}

    responses = login["responses"]
    assert set(responses) == {"200", "400", "401", "429", "500", "503"}
    for status in ("400", "401", "429"):
        assert responses[status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse",
        }
    assert responses["429"]["headers"]["Retry-After"]["schema"] == {"type": "integer", "minimum": 1}


def test_logout_openapi_declares_conditional_csrf_and_no_content() -> None:
    logout = app.openapi()["paths"]["/api/v1/session"]["delete"]
    assert logout["security"] == []
    csrf = next(parameter for parameter in logout["parameters"] if parameter["name"] == "X-CSRF-Token")
    assert csrf["in"] == "header"
    assert csrf["required"] is False
    assert csrf["schema"] == {"type": "string", "minLength": 32, "maxLength": 256}

    assert logout["x-error-codes"] == ["CSRF_INVALID"]
    responses = logout["responses"]
    assert set(responses) == {"204", "403", "500"}
    assert "content" not in responses["204"]
    assert responses["403"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorResponse",
    }


def test_get_session_openapi_inherits_errors_from_cookie_auth() -> None:
    get_session = app.openapi()["paths"]["/api/v1/session"]["get"]
    assert get_session["security"] == [{"cookieAuth": []}]
    assert get_session["x-error-codes"] == []
    assert get_session["responses"]["401"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorResponse",
    }


@pytest.mark.parametrize(
    ("path", "operation_id", "success_status"),
    [
        ("/api/v1/invoices/{invoice_id}/reject", "rejectInvoice", "200"),
        ("/api/v1/invoices/{invoice_id}/reopen", "reopenInvoice", "200"),
        ("/api/v1/invoices/{invoice_id}/reprocess", "reprocessInvoice", "202"),
        ("/api/v1/invoices/{invoice_id}/runs/{run_id}/retry", "retryProcessing", "202"),
    ],
)
def test_app_mounts_the_t20_command_with_mutation_headers(
    path: str, operation_id: str, success_status: str,
) -> None:
    operation = app.openapi()["paths"][path]["post"]

    assert operation["operationId"] == operation_id
    assert operation["requestBody"]["required"] is True
    headers = {item["name"] for item in operation["parameters"] if item["in"] == "header" and item["required"]}
    assert {"If-Match", "X-CSRF-Token", "X-Idempotency-Key"} <= headers
    assert "ETag" in operation["responses"][success_status]["headers"]
    assert {"INVALID_FIELD", "DATABASE_UNAVAILABLE"} <= set(operation["x-error-codes"])
    unavailable = operation["responses"]["503"]
    assert "application/json" in unavailable["content"]
    assert "Retry-After" not in unavailable.get("headers", {})


@pytest.mark.parametrize("value", ["0", "12", "-12", "12.34", "-0.01"])
def test_decimal_money_accepts_normal_dot_decimals(value: str) -> None:
    assert DecimalMoney.model_validate(value).root == value


@pytest.mark.parametrize("value", [r"\12.34", "01", "1.", "1,25"])
def test_decimal_money_rejects_non_contract_values(value: str) -> None:
    with pytest.raises(ValidationError):
        DecimalMoney.model_validate(value)
