"""Regenerate the frozen schema projection for runtime OpenAPI. Requires the locked PyYAML."""

import argparse
import hashlib
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "project" / "contracts.md"
OUTPUT = ROOT / "backend" / "app" / "api" / "schemas" / "openapi_success.json"
SCHEMA_REF = "#/components/schemas/"
NATIVE_COMPONENT_NAMES = {
    "Error": "ErrorResponse",
    "Health": "HealthResponse",
    "RetryInfo": "RetryInfo",
}
SUCCESS_OPERATION_IDS = (
    "login",
    "getSession",
    "getDashboardSummary",
    "listInvoices",
    "getInvoice",
    "listInvoiceHistory",
    "listReviewQueue",
    "editInvoiceRevision",
    "approveInvoice",
    "rejectInvoice",
    "resolveDuplicate",
    "reopenInvoice",
    "listAutomationRuns",
    "getAutomationRun",
    "getExternalEffect",
)
# Response headers that the mounted route declarations leave to the frozen projection.
RESPONSE_HEADER_STATUSES = {
    "createCsvSnapshot": ("409",),
    "downloadCsvSnapshot": ("409",),
    "getDashboardSummary": ("503",),
    "getSheetsConfiguration": ("503",),
    "updateSheetsConfiguration": ("409", "503"),
    "verifySheetsConfiguration": ("409", "503"),
    "uploadInvoice": ("202", "409"),
    "deleteInvoice": ("503",),
}


def render_projection() -> str:
    markdown = CONTRACT.read_text(encoding="utf-8")
    block = re.search(r"^## 1\. OpenAPI 3\.0\.3\s+```yaml\n(.*?)^```$", markdown, re.M | re.S)
    if block is None:
        raise ValueError("Frozen OpenAPI YAML block was not found in project/contracts.md")
    source = block[1]
    contract = yaml.safe_load(source)
    frozen_schemas = contract["components"]["schemas"]
    schemas = {}

    def resolve_component(value: dict, category: str) -> dict:
        if "$ref" not in value:
            return value
        reference = value["$ref"]
        prefix = f"#/components/{category}/"
        if not reference.startswith(prefix):
            raise ValueError(f"Expected a local {category} reference, got {reference!r}")
        return contract["components"][category][reference.removeprefix(prefix)]

    def project(value: dict) -> dict:
        schema = dict(value)
        nullable = schema.pop("nullable", False)
        # Only schema positions contain keywords. Property names and example data are literal.
        if "properties" in schema:
            schema["properties"] = {name: project(child) for name, child in schema["properties"].items()}
        for key in ("allOf", "anyOf", "oneOf"):
            if key in schema:
                schema[key] = [project(child) for child in schema[key]]
        for key in ("items", "additionalProperties", "not"):
            if isinstance(schema.get(key), dict):
                schema[key] = project(schema[key])

        if "$ref" in schema:
            reference = schema["$ref"]
            if not reference.startswith(SCHEMA_REF):
                raise ValueError(f"Expected a local schema reference, got {reference!r}")
            source_name = reference.removeprefix(SCHEMA_REF)
            name = NATIVE_COMPONENT_NAMES.get(source_name, f"Frozen{source_name}")
            schema["$ref"] = SCHEMA_REF + name
            if name not in schemas:
                schemas[name] = {}  # Reserve the name before following dependent references.
                schemas[name] = project(frozen_schemas[source_name])

        if nullable:
            # Include null alongside the complete non-null branch, including enums and references.
            description = schema.pop("description", None)
            schema = {"anyOf": [schema, {"type": "null"}]}
            if description is not None:
                schema["description"] = description
        return schema

    operations = {}
    parameters = {}
    error_responses = {}
    for path in contract["paths"].values():
        inherited_parameters = path.get("parameters", [])
        for operation in path.values():
            if not isinstance(operation, dict) or "operationId" not in operation:
                continue
            name = operation["operationId"]
            operations[name] = operation
            effective_parameters = {}
            for value in [*inherited_parameters, *operation.get("parameters", [])]:
                parameter = resolve_component(value, "parameters")
                location, parameter_name = parameter["in"], parameter["name"]
                key = (location, parameter_name.casefold() if location == "header" else parameter_name)
                effective_parameters[key] = parameter
            parameters[name] = [
                {"in": parameter["in"], "name": parameter["name"], "schema": project(parameter["schema"])}
                for parameter in effective_parameters.values()
            ]
            error_responses[name] = {}
            for status, value in operation["responses"].items():
                if status[0] not in "45":
                    continue
                response = resolve_component(value, "responses")
                media = response.get("content", {}).get("application/json")
                if media is not None:
                    error_responses[name][status] = project(media["schema"])

    responses = {}
    for name in SUCCESS_OPERATION_IDS:
        response = resolve_component(operations[name]["responses"]["200"], "responses")
        responses[name] = project(response["content"]["application/json"]["schema"])

    response_headers = {}
    for name, statuses in RESPONSE_HEADER_STATUSES.items():
        response_headers[name] = {}
        for status in statuses:
            response = resolve_component(operations[name]["responses"][status], "responses")
            headers = {}
            for header_name, value in response["headers"].items():
                header = resolve_component(value, "headers")
                headers[header_name] = {**header, "schema": project(header["schema"])}
            response_headers[name][status] = headers

    unexpected_error_response = contract["components"]["responses"]["InternalServerError"]
    unexpected_error_response["content"]["application/json"]["schema"] = project(
        unexpected_error_response["content"]["application/json"]["schema"],
    )
    projection = {
        "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "responses": responses,
        "response_headers": response_headers,
        "parameters": parameters,
        "error_responses": error_responses,
        "unexpected_error": {
            "rule": contract["x-inherited-error-codes"]["unexpected_before_response"],
            "response": unexpected_error_response,
        },
        "schemas": schemas,
    }
    return json.dumps(projection, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the committed projection")
    args = parser.parse_args()
    rendered = render_projection()
    if args.check:
        if not OUTPUT.is_file() or OUTPUT.read_text(encoding="utf-8") != rendered:
            parser.exit(1, "OpenAPI schema projection differs. Run scripts/sync_openapi_success_schemas.py.\n")
        print("Verified the frozen OpenAPI schema projection.")
    else:
        OUTPUT.write_text(rendered, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
