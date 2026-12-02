"""Pure read-boundary conversions; no database reads or inferred business state."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.domain.etag import InvoiceEtagContext, invoice_etag
from app.domain.states import InvoiceLifecycle, ReviewState

_CORE_FIELDS = ("vendor_name", "invoice_number", "invoice_date", "currency", "total")
_OPTIONAL_FIELDS = ("due_date", "subtotal", "tax")
_HASH_ID = re.compile(r"[0-9a-f]{64}\Z")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})\Z")
_KINDS = frozenset({"invoices", "review", "history", "runs"})


class QueryError(Exception):
    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code, self.status_code, self.message = code, status_code, message


def candidate_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Missing core keys become null, never fabricated values or stored mutations."""
    result = {name: fields.get(name) for name in _CORE_FIELDS}
    result.update({name: fields[name] for name in _OPTIONAL_FIELDS if name in fields})
    return result


def etag_from_snapshot(
    invoice: Mapping[str, Any], *, duplicate_evidence_hash: str | None, deletion_state: str,
) -> str:
    """Adapt a supplied authority snapshot to the existing seven-field serializer.

    Callers must supply their actual deletion context. This helper deliberately
    cannot choose between retention/deletion-intent states or perform DB reads.
    """
    if not isinstance(deletion_state, str) or not deletion_state:
        raise ValueError("an explicit deletion context is required")
    return invoice_etag(InvoiceEtagContext(
        invoice_id=str(invoice["id"]),
        state_version=invoice["state_version"],
        current_revision_id=None if invoice["current_revision_id"] is None else str(invoice["current_revision_id"]),
        duplicate_evidence_hash=duplicate_evidence_hash,
        review_state=ReviewState(invoice["review_state"]),
        lifecycle=InvoiceLifecycle(invoice["lifecycle"]),
        deletion_state=deletion_state,
    ))


def automation_item_id(kind: str, value: str | UUID) -> str:
    """Preserve the complete identity and reject mismatched kind/identity pairs."""
    if kind == "processing":
        if not isinstance(value, (str, UUID)):
            raise ValueError("invalid processing identity")
        return str(UUID(str(value)))
    if kind == "external_effect" and isinstance(value, str) and _HASH_ID.fullmatch(value):
        return value
    raise ValueError("invalid automation identity")


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError("invalid cursor timestamp")
    return datetime.fromisoformat(value).astimezone(UTC)


def run_order_key(timestamp: str, item_id: str, kind: str) -> tuple[datetime, str, str]:
    """Use the same total order for sort and seek, including fractional seconds."""
    return (_timestamp(timestamp), automation_item_id(kind, item_id), kind)


class CursorCodec:
    """Signed v2 cursors, bound to query kind, filter context and order version.

    Callers include workspace identity in the filter context. Old UUID-only v1
    tokens are rejected, not guessed back into complete effect identities.
    """

    _ORDER = "timestamp-desc/full-id-desc/kind-desc/v2"
    _MAX_LENGTH = 1024  # frozen wire Cursor bound

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("cursor signing key must contain at least 32 bytes")
        self._key = key

    @staticmethod
    def _filter_hash(filters: dict[str, Any]) -> str:
        # A fixed-size digest also keeps maximum-length Unicode queries inside
        # the wire cursor limit, without putting search text in the token.
        material = json.dumps(filters, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _position(kind: str, filters: dict[str, Any], position: object) -> dict[str, str]:
        if kind not in _KINDS or not isinstance(position, dict):
            raise ValueError("invalid cursor shape")
        expected = {"updated_at", "id", "item_kind"} if kind == "runs" else {"updated_at", "id"}
        if set(position) != expected or not all(isinstance(value, str) for value in position.values()):
            raise ValueError("invalid cursor shape")
        _timestamp(position["updated_at"])
        if kind == "runs":
            item_kind = position["item_kind"]
            identity = automation_item_id(item_kind, position["id"])
            if filters.get("kind") not in {None, item_kind}:
                raise ValueError("cursor kind differs from filter")
        else:
            identity = automation_item_id("processing", position["id"])
        if identity != position["id"]:
            raise ValueError("cursor identity is not canonical")
        return dict(position)

    def encode(self, *, kind: str, filters: dict[str, Any], position: dict[str, str]) -> str:
        checked = self._position(kind, filters, position)
        payload = json.dumps(
            {"v": 2, "order": self._ORDER, "kind": kind, "filters_hash": self._filter_hash(filters), "position": checked},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        token = base64.urlsafe_b64encode(payload + hmac.new(self._key, payload, hashlib.sha256).digest()).decode("ascii").rstrip("=")
        if len(token) > self._MAX_LENGTH:
            raise ValueError("cursor exceeds wire length bound")
        return token

    def decode(self, value: str | None, *, kind: str, filters: dict[str, Any]) -> dict[str, str] | None:
        if value is None:
            return None
        try:
            if not isinstance(value, str) or not 1 <= len(value) <= self._MAX_LENGTH or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
                raise ValueError("invalid cursor encoding")
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            if len(raw) <= 32:
                raise ValueError("invalid cursor length")
            payload, signature = raw[:-32], raw[-32:]
            if not hmac.compare_digest(signature, hmac.new(self._key, payload, hashlib.sha256).digest()):
                raise ValueError("invalid signature")
            decoded = json.loads(payload)
            if not isinstance(decoded, dict) or set(decoded) != {"v", "order", "kind", "filters_hash", "position"}:
                raise ValueError("invalid cursor shape")
            if decoded["v"] != 2 or decoded["order"] != self._ORDER or decoded["kind"] != kind or decoded["filters_hash"] != self._filter_hash(filters):
                raise ValueError("cursor differs from query context")
            return self._position(kind, filters, decoded["position"])
        except (ValueError, TypeError, KeyError, UnicodeDecodeError):
            raise QueryError("INVALID_CURSOR", 400, "cursor is invalid") from None
