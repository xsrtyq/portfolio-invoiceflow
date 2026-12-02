"""Canonical, non-secret domain identities for InvoiceFlow.

These values describe durable business boundaries.  They deliberately do not
accept credentials, sessions, document contents, or provider payloads.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from hashlib import sha256
import json
from typing import Any, Mapping, Sequence
from uuid import UUID


_CANONICAL_VERSION = 1
_FORBIDDEN_REQUEST_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "csrf",
        "csrf_token",
        "document_content",
        "document_text",
        "password",
        "provider_payload",
        "provider_request",
        "provider_response",
        "raw_payload",
        "raw_provider_payload",
        "refresh_token",
        "secret",
        "session",
        "session_token",
        "source_document",
    }
)


def _canonical_value(value: Any) -> Any:
    """Return a JSON-safe canonical value, rejecting ambiguous input types."""
    if is_dataclass(value) and not isinstance(value, type):
        return _canonical_value(asdict(value))
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("canonical mappings require string keys")
        return {key: _canonical_value(value[key]) for key in sorted(value)}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_canonical_value(item) for item in value]
    raise TypeError(f"unsupported canonical value type: {type(value).__name__}")


def canonical_json_bytes(value: Any) -> bytes:
    """Encode a value deterministically, independent of mapping insertion order."""
    return json.dumps(
        _canonical_value(value),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("ascii")


def canonical_hash(domain: str, value: Any) -> str:
    """Return a domain-separated SHA-256 hash of canonical non-secret data."""
    if not domain:
        raise ValueError("hash domain must be non-empty")
    envelope = {"domain": domain, "version": _CANONICAL_VERSION, "value": value}
    return sha256(canonical_json_bytes(envelope)).hexdigest()


def canonical_request_hash(payload: Mapping[str, Any]) -> str:
    """Hash a command payload without using it as an identity boundary itself."""
    _reject_forbidden_request_fields(payload)
    return canonical_hash("invoiceflow.command-request.v1", payload)


def _normalized_field_name(value: str) -> str:
    return "_".join(value.casefold().replace("-", " ").split())


def _reject_forbidden_request_fields(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("canonical mappings require string keys")
            if _normalized_field_name(key) in _FORBIDDEN_REQUEST_KEYS:
                raise ValueError("request hash payload contains a forbidden field")
            _reject_forbidden_request_fields(item)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            _reject_forbidden_request_fields(item)


@dataclass(frozen=True)
class BusinessCommandReplayIdentity:
    workspace_id: str
    actor_id: str
    operation: str
    idempotency_key: str

    def digest(self) -> str:
        return canonical_hash("invoiceflow.business-command-replay.v1", self)


@dataclass(frozen=True)
class IntakeIdentity:
    invoice_id: str
    document_asset_id: str
    processing_intent_id: str


@dataclass(frozen=True)
class ProcessingIntentIdentity:
    processing_intent_id: str


@dataclass(frozen=True)
class ProcessingAttemptIdentity:
    processing_intent_id: str
    attempt_no: int
    attempt_token: str


@dataclass(frozen=True)
class RevisionIdentity:
    revision_id: str


@dataclass(frozen=True)
class DuplicateDispositionIdentity:
    revision_id: str
    duplicate_evidence_hash: str

    def digest(self) -> str:
        return canonical_hash("invoiceflow.duplicate-disposition.v1", self)


@dataclass(frozen=True)
class SheetsDestinationIdentity:
    integration_configuration_id: str
    spreadsheet_id: str
    worksheet_id: str
    invoice_id: str

    def digest(self) -> str:
        return canonical_hash("invoiceflow.sheets-destination.v1", self)


@dataclass(frozen=True)
class SheetsEffectIdentity:
    destination: SheetsDestinationIdentity
    approved_revision_id: str
    mapping_version: int

    def digest(self) -> str:
        return canonical_hash("invoiceflow.sheets-effect.v1", self)


@dataclass(frozen=True)
class CsvSnapshotIdentity:
    csv_snapshot_id: str


@dataclass(frozen=True)
class DeletionIdentity:
    deletion_request_id: str
    deletion_token: str
