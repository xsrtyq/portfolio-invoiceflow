import json
import logging
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

import pytest
from pydantic import SecretBytes, ValidationError

from app.core.config import (
    ConfigurationError,
    Settings,
    load_api_settings,
    load_settings,
    load_sheets_production_settings,
    load_sheets_sandbox_settings,
)
from app.core.logging import ALLOWED_LOG_KEYS, AllowlistedJsonFormatter, SafeLoggingError, serialize_event


def test_frozen_runtime_defaults_are_exact() -> None:
    settings = Settings()
    assert settings.upload_max_bytes == 5 * 1024 * 1024
    assert settings.pdf_page_limit == 5
    assert settings.raster_pixel_limit == 12_000_000
    assert settings.raster_max_side == 6_000
    assert settings.concurrent_upload_limit == 10
    assert settings.pending_intent_limit == 1_000
    assert settings.processing_deadline_seconds == 420
    assert settings.processing_lease_seconds == 480
    assert settings.processing_heartbeat_seconds == 15
    assert settings.processing_reclaim_grace_seconds == 30
    assert settings.dispatcher_scan_seconds == 2
    assert settings.dispatcher_batch_size == 100
    assert settings.unclaimed_republish_seconds == 30
    assert settings.effect_lease_seconds == 60
    assert settings.sheets_timeout_seconds == 15
    assert settings.sheets_attempts == 3
    assert settings.sheets_retry_delays_seconds == (5, 30)
    assert settings.reconciliation_delays_seconds == (0, 5, 15, 30, 60, 120)
    assert settings.command_receipt_retention_days == 30
    assert settings.csv_artifact_lifetime_seconds == 15 * 60


@pytest.mark.parametrize("changes", [{"upload_max_bytes": Settings.UPLOAD_MAX_BYTES + 1}, {"processing_lease_seconds": 419}, {"processing_heartbeat_seconds": 480}, {"effect_lease_seconds": 14}, {"reconciliation_delays_seconds": (0, 15)}])
def test_unsafe_limits_and_cross_field_relations_are_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**changes)


@pytest.mark.parametrize("changes", [
    # Above the frozen 30-second default, which is also the maximum.
    {"unclaimed_republish_seconds": 31},
    # Shorter than the scan interval: every scan would republish all unclaimed work.
    {"unclaimed_republish_seconds": 1},
    {"unclaimed_republish_seconds": 0},
])
def test_unclaimed_republish_interval_outside_its_bounds_is_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**changes)


@pytest.mark.parametrize("changes, expected", [
    ({"unclaimed_republish_seconds": 30}, 30),
    # Equal to the default 2-second scan interval is the lowest permitted value.
    ({"unclaimed_republish_seconds": 2}, 2),
    ({"dispatcher_scan_seconds": 1, "unclaimed_republish_seconds": 1}, 1),
])
def test_unclaimed_republish_interval_may_narrow_down_to_the_scan_interval(
    changes: dict[str, object], expected: int,
) -> None:
    assert Settings(**changes).unclaimed_republish_seconds == expected


def test_unclaimed_republish_interval_is_read_and_validated_from_the_environment() -> None:
    database = {"INVOICEFLOW_DATABASE_URL": "postgresql://configured:configured@localhost:5432/configured"}
    assert load_settings(database).unclaimed_republish_seconds == 30
    narrowed = load_settings({**database, "INVOICEFLOW_UNCLAIMED_REPUBLISH_SECONDS": "10"})
    assert narrowed.unclaimed_republish_seconds == 10
    for rejected in ("31", "1"):
        with pytest.raises(ConfigurationError):
            load_settings({**database, "INVOICEFLOW_UNCLAIMED_REPUBLISH_SECONDS": rejected})


def test_read_key_is_explicit_typed_and_redacted() -> None:
    database = {"INVOICEFLOW_DATABASE_URL": "postgresql://localhost/configured"}
    assert load_settings(database).read_cursor_signing_key is None
    with pytest.raises(ConfigurationError):
        load_api_settings(database)

    key = token_urlsafe(32)
    settings = load_api_settings({**database, "INVOICEFLOW_READ_CURSOR_SIGNING_KEY": key})
    secret = settings.read_cursor_signing_key
    assert isinstance(secret, SecretBytes)
    assert secret.get_secret_value() == key.encode()
    assert key not in repr(settings)
    assert key not in settings.model_dump_json()


@pytest.mark.parametrize("key", ["", "short-test-secret", " " * 32])
def test_invalid_supplied_read_key_is_rejected_without_echo(key: str) -> None:
    with pytest.raises(ConfigurationError) as error:
        load_api_settings({
            "INVOICEFLOW_DATABASE_URL": "postgresql://localhost/configured",
            "INVOICEFLOW_READ_CURSOR_SIGNING_KEY": key,
        })
    assert str(error.value) == "invalid runtime configuration"


def test_invalid_environment_value_fails_closed_without_echoing_input() -> None:
    forbidden = "Authorization: Bearer secret-token invoice-923.pdf"
    with pytest.raises(ConfigurationError) as error:
        load_settings({"INVOICEFLOW_UPLOAD_MAX_BYTES": forbidden})
    assert forbidden not in str(error.value)


_SHEETS_PREFIX = "INVOICEFLOW_SHEETS_"


@pytest.fixture
def sheets_environment(tmp_path: Path) -> dict[str, str]:
    values = {
        "PRODUCTION_ENABLED": "1",
        "PRODUCTION_PRINCIPAL": "writer@fixture.iam.gserviceaccount.com",
        "PRODUCTION_SPREADSHEET_ID": "Production-Book",
        "PRODUCTION_SHEET_ID": "0",
        "SANDBOX_PRINCIPAL": "sandbox@fixture.iam.gserviceaccount.com",
        "SANDBOX_SPREADSHEET_ID": "Sandbox_Book",
        "SANDBOX_SHEET_ID": "2147483647",
        "DEPLOYMENT_EPOCH": "release.1",
        "FAULT_EVIDENCE_PATH": str(tmp_path / "t22.json"),
        "FAULT_EVIDENCE_SHA256": "a" * 64,
        "FAULT_SOURCE_SHA256": "b" * 64,
    }
    return {_SHEETS_PREFIX + name: value for name, value in values.items()}


def test_production_sheets_binding_is_canonical_and_exact(sheets_environment: dict[str, str]) -> None:
    settings = load_sheets_production_settings(sheets_environment)
    assert settings is not None
    binding = settings.binding
    canonical = (
        '{"domain":"invoiceflow.sheets-production-binding.v1","value":{"deployment_epoch":"release.1",'
        f'"fault_evidence_sha256":"{"a" * 64}","fault_source_sha256":"{"b" * 64}",'
        '"production":{"principal":"writer@fixture.iam.gserviceaccount.com","sheet_id":"0",'
        '"spreadsheet_id":"Production-Book"},'
        '"sandbox":{"principal":"sandbox@fixture.iam.gserviceaccount.com","sheet_id":"2147483647",'
        '"spreadsheet_id":"Sandbox_Book"}},"version":1}'
    )
    assert binding.digest == sha256(canonical.encode("ascii")).hexdigest()
    assert binding.matches_production_target("Production-Book", "0")
    assert not binding.matches_production_target("production-book", "0")
    assert not binding.matches_production_target("Production-Book", "00")
    assert not binding.matches_production_target("Sandbox_Book", "2147483647")
    with pytest.raises(ValidationError):
        binding.production.sheet_id = "1"


@pytest.mark.parametrize(("field", "value"), [
    ("PRODUCTION_PRINCIPAL", "other@fixture.iam.gserviceaccount.com"),
    ("PRODUCTION_SPREADSHEET_ID", "production-Book"),
    ("PRODUCTION_SHEET_ID", "1"),
    ("SANDBOX_PRINCIPAL", "other@fixture.iam.gserviceaccount.com"),
    ("SANDBOX_SPREADSHEET_ID", "Other-Book"),
    ("SANDBOX_SHEET_ID", "2"),
    ("DEPLOYMENT_EPOCH", "release.2"),
    ("FAULT_EVIDENCE_SHA256", "c" * 64),
    ("FAULT_SOURCE_SHA256", "d" * 64),
    ("FAULT_EVIDENCE_PATH", None),
])
def test_only_binding_inputs_change_production_sheets_digest(
    sheets_environment: dict[str, str], tmp_path: Path, field: str, value: str | None,
) -> None:
    initial = load_sheets_production_settings(sheets_environment)
    assert initial is not None
    revised = load_sheets_production_settings({
        **sheets_environment, _SHEETS_PREFIX + field: value or str(tmp_path / "moved.json"),
    })
    assert revised is not None
    assert (revised.binding.digest == initial.binding.digest) == (field == "FAULT_EVIDENCE_PATH")


@pytest.mark.parametrize(("field", "value"), [
    ("PRODUCTION_ENABLED", ""),
    ("PRODUCTION_ENABLED", "0"),
    ("PRODUCTION_ENABLED", "true"),
    ("PRODUCTION_SPREADSHEET_ID", ""),
    ("PRODUCTION_SPREADSHEET_ID", "*"),
    ("PRODUCTION_SPREADSHEET_ID", "Sandbox_Book"),
    ("PRODUCTION_SHEET_ID", "00"),
    ("PRODUCTION_SHEET_ID", "2147483648"),
    ("PRODUCTION_SHEET_ID", "*"),
    ("PRODUCTION_PRINCIPAL", "sandbox@fixture.iam.gserviceaccount.com"),
    ("PRODUCTION_PRINCIPAL", "personal@fixture.example"),
    ("SANDBOX_PRINCIPAL", "writer@FIXTURE.iam.gserviceaccount.com"),
    ("SANDBOX_SPREADSHEET_ID", ""),
    ("SANDBOX_SHEET_ID", ""),
    ("DEPLOYMENT_EPOCH", ""),
    ("DEPLOYMENT_EPOCH", " release-2"),
    ("FAULT_EVIDENCE_PATH", "relative-t22.json"),
    ("FAULT_EVIDENCE_SHA256", "A" * 64),
    ("FAULT_SOURCE_SHA256", ""),
])
def test_invalid_production_sheets_config_fails_closed(
    sheets_environment: dict[str, str], field: str, value: str,
) -> None:
    with pytest.raises(ConfigurationError, match="^invalid runtime configuration$"):
        load_sheets_production_settings({**sheets_environment, _SHEETS_PREFIX + field: value})


def test_production_sheets_opt_in_preserves_default_and_legacy_sandbox() -> None:
    extraction_only = {"INVOICEFLOW_PRODUCTION_EXTRACTION_ENABLED": "1"}
    assert load_sheets_production_settings({}) is None
    assert load_sheets_production_settings(extraction_only) is None
    assert load_sheets_production_settings({_SHEETS_PREFIX + "PRODUCTION_ENABLED": "0"}) is None
    legacy = {
        _SHEETS_PREFIX + "SANDBOX_ENABLED": "1",
        _SHEETS_PREFIX + "SANDBOX_PRINCIPAL": "legacy@fixture.example",
        _SHEETS_PREFIX + "SANDBOX_SPREADSHEET_ID": "legacy-book",
        _SHEETS_PREFIX + "SANDBOX_SHEET_ID": "0",
    }
    assert load_sheets_production_settings(legacy) is None
    sandbox = load_sheets_sandbox_settings(legacy)
    assert sandbox is not None
    assert (sandbox.principal, sandbox.spreadsheet_id, sandbox.sheet_id) == (
        "legacy@fixture.example", "legacy-book", "0",
    )
    assert sandbox.fault_evidence is None


def test_log_allowlist_and_safe_errors_exclude_high_risk_corpus() -> None:
    forbidden = {"filename": "vendor-invoice-923.pdf", "document_text": "Confidential invoice total 812.22", "payload": {"invoice_number": "INV-923"}, "cookie": "session=very-secret", "authorization": "Bearer private-token", "csrf": "csrf-value", "credential": "database-password", "private_url": "https://private.example/doc/923", "path": r"C:\\private\\invoice.pdf", "sql": "SELECT * FROM invoices", "stack_trace": "Traceback private details"}
    serialized = serialize_event({"level": "INFO", "service": "invoiceflow", "event_name": "health_checked", "request_id": "123e4567-e89b-12d3-a456-426614174000", "result": "success", **forbidden})
    decoded = json.loads(serialized)
    assert set(decoded).issubset(ALLOWED_LOG_KEYS)
    for value in forbidden.values():
        assert str(value) not in serialized
    with pytest.raises(SafeLoggingError) as error:
        serialize_event({"level": "INFO", "service": "invoiceflow", "event_name": "health_checked", "request_id": forbidden["authorization"]})
    assert forbidden["authorization"] not in str(error.value)

    record = logging.LogRecord("invoiceflow", logging.INFO, __file__, 1, "ignored", (), None)
    record.event_fields = {"level": "INFO", "service": "invoiceflow", "event_name": "health_checked", **forbidden}
    formatted = AllowlistedJsonFormatter().format(record)
    for value in forbidden.values():
        assert str(value) not in formatted
