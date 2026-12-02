"""Startup-owned runtime settings for InvoiceFlow's frozen P0 limits."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from ipaddress import ip_address
from pathlib import Path
from typing import ClassVar, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretBytes, ValidationError, field_validator, model_validator

from app.domain.identities import canonical_hash


class ConfigurationError(RuntimeError):
    """A safe startup error that never returns an invalid configuration value."""

    def __init__(self) -> None:
        super().__init__("invalid runtime configuration")


class Settings(BaseModel):
    """Validated limits; supplied values may only narrow the frozen P0 bounds."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    UPLOAD_MAX_BYTES: ClassVar[int] = 5 * 1024 * 1024
    PDF_PAGE_LIMIT: ClassVar[int] = 5
    RASTER_PIXEL_LIMIT: ClassVar[int] = 12_000_000
    RASTER_MAX_SIDE: ClassVar[int] = 6_000
    CONCURRENT_UPLOAD_LIMIT: ClassVar[int] = 10
    PENDING_INTENT_LIMIT: ClassVar[int] = 1_000
    PROCESSING_DEADLINE_SECONDS: ClassVar[int] = 420
    PROCESSING_LEASE_SECONDS: ClassVar[int] = 480
    PROCESSING_HEARTBEAT_SECONDS: ClassVar[int] = 15
    PROCESSING_RECLAIM_GRACE_SECONDS: ClassVar[int] = 30
    DISPATCHER_SCAN_SECONDS: ClassVar[int] = 2
    DISPATCHER_BATCH_SIZE: ClassVar[int] = 100
    UNCLAIMED_REPUBLISH_SECONDS: ClassVar[int] = 30
    EFFECT_LEASE_SECONDS: ClassVar[int] = 60
    SHEETS_TIMEOUT_SECONDS: ClassVar[int] = 15
    SHEETS_ATTEMPTS: ClassVar[int] = 3
    SHEETS_RETRY_DELAYS: ClassVar[tuple[int, ...]] = (5, 30)
    RECONCILIATION_DELAYS: ClassVar[tuple[int, ...]] = (0, 5, 15, 30, 60, 120)
    COMMAND_RECEIPT_RETENTION_DAYS: ClassVar[int] = 30
    CSV_ARTIFACT_LIFETIME_SECONDS: ClassVar[int] = 15 * 60
    DEFAULT_DATABASE_URL: ClassVar[str] = "postgresql+psycopg://configured:configured@localhost:5432/configured"
    DEFAULT_AUTH_ALLOWED_ORIGINS: ClassVar[tuple[str, ...]] = ("http://127.0.0.1:5173", "http://localhost:5173")

    upload_max_bytes: int = Field(default=UPLOAD_MAX_BYTES, ge=1, le=UPLOAD_MAX_BYTES)
    pdf_page_limit: int = Field(default=PDF_PAGE_LIMIT, ge=1, le=PDF_PAGE_LIMIT)
    raster_pixel_limit: int = Field(default=RASTER_PIXEL_LIMIT, ge=1, le=RASTER_PIXEL_LIMIT)
    raster_max_side: int = Field(default=RASTER_MAX_SIDE, ge=1, le=RASTER_MAX_SIDE)
    concurrent_upload_limit: int = Field(default=CONCURRENT_UPLOAD_LIMIT, ge=1, le=CONCURRENT_UPLOAD_LIMIT)
    pending_intent_limit: int = Field(default=PENDING_INTENT_LIMIT, ge=1, le=PENDING_INTENT_LIMIT)
    processing_deadline_seconds: int = Field(default=PROCESSING_DEADLINE_SECONDS, ge=1, le=PROCESSING_DEADLINE_SECONDS)
    processing_lease_seconds: int = Field(default=PROCESSING_LEASE_SECONDS, ge=1, le=PROCESSING_LEASE_SECONDS)
    processing_heartbeat_seconds: int = Field(default=PROCESSING_HEARTBEAT_SECONDS, ge=1, le=PROCESSING_HEARTBEAT_SECONDS)
    processing_reclaim_grace_seconds: int = Field(default=PROCESSING_RECLAIM_GRACE_SECONDS, ge=1, le=PROCESSING_RECLAIM_GRACE_SECONDS)
    dispatcher_scan_seconds: int = Field(default=DISPATCHER_SCAN_SECONDS, ge=1, le=DISPATCHER_SCAN_SECONDS)
    dispatcher_batch_size: int = Field(default=DISPATCHER_BATCH_SIZE, ge=1, le=DISPATCHER_BATCH_SIZE)
    unclaimed_republish_seconds: int = Field(default=UNCLAIMED_REPUBLISH_SECONDS, ge=1, le=UNCLAIMED_REPUBLISH_SECONDS)
    effect_lease_seconds: int = Field(default=EFFECT_LEASE_SECONDS, ge=1, le=EFFECT_LEASE_SECONDS)
    sheets_timeout_seconds: int = Field(default=SHEETS_TIMEOUT_SECONDS, ge=1, le=SHEETS_TIMEOUT_SECONDS)
    sheets_attempts: int = Field(default=SHEETS_ATTEMPTS, ge=1, le=SHEETS_ATTEMPTS)
    sheets_retry_delays_seconds: tuple[int, ...] = SHEETS_RETRY_DELAYS
    reconciliation_delays_seconds: tuple[int, ...] = RECONCILIATION_DELAYS
    command_receipt_retention_days: int = Field(default=COMMAND_RECEIPT_RETENTION_DAYS, ge=1, le=COMMAND_RECEIPT_RETENTION_DAYS)
    csv_artifact_lifetime_seconds: int = Field(default=CSV_ARTIFACT_LIFETIME_SECONDS, ge=1, le=CSV_ARTIFACT_LIFETIME_SECONDS)
    database_url: str = Field(default=DEFAULT_DATABASE_URL, min_length=1)
    auth_workspace_slug: str = Field(default="default", min_length=1, max_length=100)
    auth_allowed_origins: tuple[str, ...] = Field(default=DEFAULT_AUTH_ALLOWED_ORIGINS, min_length=1)
    auth_cookie_mode: Literal["https", "insecure_loopback"] = "https"
    auth_cookie_host: str = Field(default="localhost", min_length=1, max_length=253)
    document_store_root: Path = Field(default=Path("var/invoiceflow-documents"))
    read_cursor_signing_key: SecretBytes | None = Field(default=None, min_length=32, repr=False)

    @field_validator("read_cursor_signing_key")
    @classmethod
    def validate_read_cursor_signing_key(cls, value: SecretBytes | None) -> SecretBytes | None:
        if value is not None and not value.get_secret_value().strip():
            raise ValueError("cursor signing key must not be blank")
        return value

    @model_validator(mode="after")
    def validate_relations(self) -> "Settings":
        if self.processing_lease_seconds < self.processing_deadline_seconds:
            raise ValueError("processing lease is shorter than processing deadline")
        if self.processing_heartbeat_seconds >= self.processing_lease_seconds:
            raise ValueError("processing heartbeat must precede lease expiry")
        if self.processing_reclaim_grace_seconds >= self.processing_lease_seconds:
            raise ValueError("reclaim grace must be shorter than lease")
        if self.unclaimed_republish_seconds < self.dispatcher_scan_seconds:
            # A shorter interval would republish every unclaimed run on every scan.
            raise ValueError("unclaimed republish interval is shorter than the dispatcher scan interval")
        if self.effect_lease_seconds < self.sheets_timeout_seconds:
            raise ValueError("effect lease is shorter than Sheets timeout")
        self._validate_retry_schedule(self.sheets_attempts, self.sheets_retry_delays_seconds, self.SHEETS_RETRY_DELAYS)
        if not self._is_prefix(self.reconciliation_delays_seconds, self.RECONCILIATION_DELAYS):
            raise ValueError("reconciliation schedule is not a frozen schedule prefix")
        if not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("database URL must use the PostgreSQL psycopg driver")
        for origin in self.auth_allowed_origins:
            parsed = urlparse(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path not in {"", "/"}
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("auth origins must be exact HTTP origins")
        if self.auth_cookie_mode == "insecure_loopback" and not self._is_loopback_host(self.auth_cookie_host):
            raise ValueError("insecure loopback cookies require a loopback host")
        return self

    @staticmethod
    def _is_prefix(candidate: tuple[int, ...], frozen: tuple[int, ...]) -> bool:
        return bool(candidate) and candidate == frozen[: len(candidate)]

    @classmethod
    def _validate_retry_schedule(cls, attempts: int, delays: tuple[int, ...], frozen: tuple[int, ...]) -> None:
        if len(delays) != attempts - 1 or not cls._is_prefix(delays, frozen):
            raise ValueError("retry schedule does not match permitted attempts")

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        normalized = host.strip().rstrip(".").lower()
        if normalized == "localhost" or normalized.endswith(".localhost"):
            return True
        try:
            return ip_address(normalized).is_loopback
        except ValueError:
            return False


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Parse recognized environment values; malformed supplied input never falls back."""
    source = os.environ if environ is None else environ
    database_url = source.get("INVOICEFLOW_DATABASE_URL", source.get("DATABASE_URL"))
    if database_url is None:
        raise ConfigurationError()
    values: dict[str, object] = {}
    for field_name in Settings.model_fields:
        env_name = f"INVOICEFLOW_{field_name.upper()}"
        if env_name not in source:
            continue
        raw_value = source[env_name]
        if field_name.endswith("_delays_seconds"):
            try:
                values[field_name] = tuple(int(value) for value in raw_value.split(","))
            except ValueError:
                raise ConfigurationError() from None
        elif field_name == "auth_allowed_origins":
            values[field_name] = tuple(value.strip() for value in raw_value.split(",") if value.strip())
        else:
            values[field_name] = raw_value
    if "database_url" not in values and database_url is not None:
        values["database_url"] = database_url
    if isinstance(values.get("database_url"), str) and values["database_url"].startswith("postgresql://"):
        values["database_url"] = "postgresql+psycopg://" + values["database_url"][len("postgresql://"):]
    try:
        return Settings.model_validate(values)
    except ValidationError:
        raise ConfigurationError() from None


def load_api_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Require an explicit cursor signing key for the HTTP application."""
    settings = load_settings(environ)
    if settings.read_cursor_signing_key is None:
        raise ConfigurationError()
    return settings


class SheetsFaultEvidenceSettings(BaseModel):
    """Operator-pinned identity of a read-only deterministic suite result."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    path: Path
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def require_absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("fault evidence path must be absolute")
        return value


class SheetsTargetSettings(BaseModel):
    """Deployment-owned identity of one managed Sheets tab."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    principal: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    spreadsheet_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    sheet_id: str = Field(pattern=r"^(0|[1-9][0-9]{0,9})$")

    @field_validator("sheet_id")
    @classmethod
    def validate_sheet_id_range(cls, value: str) -> str:
        if int(value) >= 2**31:
            raise ValueError("Sheets tab ID is out of range")
        return value


class SheetsSandboxSettings(SheetsTargetSettings):
    """Trusted worker settings for the independent sandbox opt-in."""

    fault_evidence: SheetsFaultEvidenceSettings | None = None


_ACCOUNT_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SERVICE_ACCOUNT_EMAIL = re.compile(
    rf"(?:{_ACCOUNT_LABEL}@(?:{_ACCOUNT_LABEL}\.iam|appspot)|[0-9]+-compute@developer)"
    r"\.gserviceaccount\.com"
)


class _SheetsProductionTarget(SheetsTargetSettings):
    model_config = ConfigDict(extra="forbid")

    spreadsheet_id: str = Field(max_length=512, pattern=r"^[A-Za-z0-9_-]+$")

    @field_validator("principal")
    @classmethod
    def require_service_account_email(cls, value: str) -> str:
        if _SERVICE_ACCOUNT_EMAIL.fullmatch(value) is None:
            raise ValueError("Sheets target must be a canonical Google service account email")
        return value


class SheetsProductionBinding(BaseModel):
    """Non-secret, versioned identity agreed by the production Sheets consumers."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    production: _SheetsProductionTarget
    sandbox: _SheetsProductionTarget
    deployment_epoch: str = Field(max_length=128, pattern=r"^[!-~]+$")
    fault_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fault_source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_distinct_targets(self) -> "SheetsProductionBinding":
        if self.production.spreadsheet_id == self.sandbox.spreadsheet_id:
            raise ValueError("production and sandbox require different workbooks")
        if self.production.principal == self.sandbox.principal:
            raise ValueError("production and sandbox require different service accounts")
        return self

    @property
    def digest(self) -> str:
        return canonical_hash("invoiceflow.sheets-production-binding.v1", self.model_dump(mode="json"))

    def matches_production_target(self, spreadsheet_id: str | None, sheet_id: str | None) -> bool:
        return (spreadsheet_id, sheet_id) == (self.production.spreadsheet_id, self.production.sheet_id)


class SheetsProductionSettings(BaseModel):
    """Explicit production opt-in and local path to the pinned fault evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    binding: SheetsProductionBinding
    fault_evidence: SheetsFaultEvidenceSettings

    @model_validator(mode="after")
    def require_consistent_evidence_identity(self) -> "SheetsProductionSettings":
        if (
            self.binding.fault_evidence_sha256 != self.fault_evidence.sha256
            or self.binding.fault_source_sha256 != self.fault_evidence.source_sha256
        ):
            raise ValueError("fault evidence must match the deployment binding")
        return self


def _sheets_setting(source: Mapping[str, str], name: str) -> str | None:
    return source.get(f"INVOICEFLOW_SHEETS_{name}") or None


def _sheets_target_values(source: Mapping[str, str], target: str) -> dict[str, str | None]:
    return {
        "principal": _sheets_setting(source, f"{target}_PRINCIPAL"),
        "spreadsheet_id": _sheets_setting(source, f"{target}_SPREADSHEET_ID"),
        "sheet_id": _sheets_setting(source, f"{target}_SHEET_ID"),
    }


def _sheets_fault_evidence_values(source: Mapping[str, str]) -> dict[str, str | None]:
    return {
        "path": _sheets_setting(source, "FAULT_EVIDENCE_PATH"),
        "sha256": _sheets_setting(source, "FAULT_EVIDENCE_SHA256"),
        "source_sha256": _sheets_setting(source, "FAULT_SOURCE_SHA256"),
    }


def load_sheets_sandbox_settings(environ: Mapping[str, str] | None = None) -> SheetsSandboxSettings | None:
    """Load the independent opt-in and reject partially supplied trusted settings."""
    source = os.environ if environ is None else environ
    enabled = _sheets_setting(source, "SANDBOX_ENABLED")
    sandbox = _sheets_target_values(source, "SANDBOX")
    fault_evidence = _sheets_fault_evidence_values(source)
    if enabled in (None, "0") and not any((*sandbox.values(), *fault_evidence.values())):
        return None
    if enabled != "1":
        raise ConfigurationError()
    try:
        return SheetsSandboxSettings.model_validate({
            **sandbox, "fault_evidence": fault_evidence if any(fault_evidence.values()) else None,
        })
    except ValidationError:
        raise ConfigurationError() from None


def load_sheets_production_settings(environ: Mapping[str, str] | None = None) -> SheetsProductionSettings | None:
    """Load production settings without opening the operator-pinned artifact."""
    source = os.environ if environ is None else environ
    enabled = _sheets_setting(source, "PRODUCTION_ENABLED")
    production = _sheets_target_values(source, "PRODUCTION")
    epoch = _sheets_setting(source, "DEPLOYMENT_EPOCH")
    if enabled in (None, "0") and not any((*production.values(), epoch)):
        return None
    if enabled != "1":
        raise ConfigurationError()

    fault_evidence = _sheets_fault_evidence_values(source)
    try:
        return SheetsProductionSettings.model_validate({
            "binding": {
                "production": production,
                "sandbox": _sheets_target_values(source, "SANDBOX"),
                "deployment_epoch": epoch,
                "fault_evidence_sha256": fault_evidence["sha256"],
                "fault_source_sha256": fault_evidence["source_sha256"],
            },
            "fault_evidence": fault_evidence,
        })
    except ValidationError:
        raise ConfigurationError() from None
