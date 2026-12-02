import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="module")
def frozen_projection() -> dict:
    path = Path(__file__).resolve().parents[1] / "app" / "api" / "schemas" / "openapi_success.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def mounted_openapi() -> dict:
    response = TestClient(app).get("/openapi.json")
    response.raise_for_status()
    return response.json()


@pytest.fixture(scope="module")
def mounted_operations(mounted_openapi: dict) -> dict:
    return {
        operation["operationId"]: operation
        for path, path_item in mounted_openapi["paths"].items()
        if path == "/health" or path.startswith("/api/v1/")
        for operation in path_item.values()
        if isinstance(operation, dict) and "operationId" in operation
    }


def test_mounted_effective_parameter_schemas_match_frozen_projection(
    frozen_projection: dict, mounted_operations: dict,
) -> None:
    def parameter_schemas(parameters: list[dict]) -> dict:
        return {
            (item["in"], item["name"].casefold() if item["in"] == "header" else item["name"]): item["schema"]
            for item in parameters
        }

    assert mounted_operations.keys() == frozen_projection["parameters"].keys()
    for operation_id, expected in frozen_projection["parameters"].items():
        mounted = mounted_operations[operation_id].get("parameters", [])
        assert parameter_schemas(mounted) == parameter_schemas(expected), operation_id


def test_mounted_json_errors_match_frozen_projection(
    frozen_projection: dict, mounted_operations: dict,
) -> None:
    assert mounted_operations.keys() == frozen_projection["error_responses"].keys()
    for operation_id, expected in frozen_projection["error_responses"].items():
        mounted = {
            status: response["content"]["application/json"]["schema"]
            for status, response in mounted_operations[operation_id]["responses"].items()
            if status[0] in "45" and "application/json" in response.get("content", {})
        }
        assert mounted == expected, operation_id


def test_mounted_projected_components_match_frozen_projection(
    frozen_projection: dict, mounted_openapi: dict,
) -> None:
    components = mounted_openapi["components"]["schemas"]
    for name, expected in frozen_projection["schemas"].items():
        if name != "HealthResponse":
            assert components.get(name) == expected, name


def test_native_health_response_matches_frozen_200_and_503(
    frozen_projection: dict, mounted_openapi: dict, mounted_operations: dict,
) -> None:
    responses = mounted_operations["getHealth"]["responses"]
    reference = {"$ref": "#/components/schemas/HealthResponse"}
    for status in ("200", "503"):
        assert responses[status]["content"]["application/json"]["schema"] == reference

    native = mounted_openapi["components"]["schemas"]["HealthResponse"]
    frozen_components = frozen_projection["schemas"]
    frozen = frozen_components["HealthResponse"]
    assert {key: value for key, value in native.items() if key not in {"title", "properties"}} == {
        key: value for key, value in frozen.items() if key != "properties"
    }
    assert native["properties"].keys() == frozen["properties"].keys()
    for name, expected in frozen["properties"].items():
        if "$ref" in expected:
            expected = frozen_components[expected["$ref"].removeprefix("#/components/schemas/")]
        assert {
            key: value for key, value in native["properties"][name].items() if key != "title"
        } == {key: value for key, value in expected.items() if key != "description"}, name
