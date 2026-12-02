from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime
from uuid import UUID

import pytest

from app.application.read_contracts import (
    CursorCodec,
    QueryError,
    automation_item_id,
    candidate_fields,
    etag_from_snapshot,
    run_order_key,
)
from app.domain.etag import InvoiceEtagContext, invoice_etag
from app.domain.states import InvoiceLifecycle, ReviewState


KEY = b"k" * 32
UUID_ID = "11111111-1111-4111-8111-111111111111"
EFFECT_ID = "a" * 64
FILTERS = {"workspace_id": "workspace-1", "kind": None}
POSITION = {"updated_at": "2026-10-15T10:20:30.123456+02:00", "id": UUID_ID, "item_kind": "processing"}


def _signed_token(payload: bytes, key: bytes = KEY) -> str:
    raw = payload + hmac.new(key, payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decoded_payload(codec: CursorCodec, *, kind: str = "runs", filters: dict[str, object] = FILTERS) -> dict[str, object]:
    token = codec.encode(kind=kind, filters=filters, position=POSITION)
    raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    return json.loads(raw[:-32])


def test_automation_identity_preserves_full_effect_hash_and_normalizes_processing_uuid() -> None:
    assert automation_item_id("external_effect", EFFECT_ID) == EFFECT_ID
    assert automation_item_id("processing", UUID(UUID_ID)) == UUID_ID
    assert automation_item_id("processing", UUID_ID.upper()) == UUID_ID
    with pytest.raises(ValueError):
        automation_item_id("external_effect", UUID_ID)
    with pytest.raises(ValueError):
        automation_item_id("external_effect", EFFECT_ID.upper())
    with pytest.raises(ValueError):
        automation_item_id("processing", EFFECT_ID)


def test_candidate_fields_fills_only_missing_core_with_null_and_preserves_optional_decimal_strings() -> None:
    source = {"vendor_name": "Acme", "total": "0012.3400", "tax": "0.00", "extra": "ignored"}
    before = source.copy()

    assert candidate_fields(source) == {
        "vendor_name": "Acme",
        "invoice_number": None,
        "invoice_date": None,
        "currency": None,
        "total": "0012.3400",
        "tax": "0.00",
    }
    assert source == before
    assert "due_date" not in candidate_fields(source)


def _snapshot() -> dict[str, object]:
    return {
        "id": "invoice-1",
        "state_version": 7,
        "current_revision_id": "revision-current",
        "approved_revision_id": "revision-approved",
        "review_state": ReviewState.APPROVED_MANUAL.value,
        "lifecycle": InvoiceLifecycle.ACTIVE.value,
    }


def _expected_etag(invoice: dict[str, object], duplicate_hash: str | None, deletion: str) -> str:
    return invoice_etag(InvoiceEtagContext(
        invoice_id=str(invoice["id"]),
        state_version=invoice["state_version"],
        current_revision_id=str(invoice["current_revision_id"]),
        duplicate_evidence_hash=duplicate_hash,
        review_state=ReviewState(invoice["review_state"]),
        lifecycle=InvoiceLifecycle(invoice["lifecycle"]),
        deletion_state=deletion,
    ))


def test_etag_adapter_matches_existing_seven_field_serializer_and_ignores_approved_pointer() -> None:
    snapshot = _snapshot()
    actual = etag_from_snapshot(snapshot, duplicate_evidence_hash="b" * 64, deletion_state="not_requested")
    assert actual == _expected_etag(snapshot, "b" * 64, "not_requested")

    changed_approved_pointer = {**snapshot, "approved_revision_id": "another-approved-revision"}
    assert etag_from_snapshot(changed_approved_pointer, duplicate_evidence_hash="b" * 64, deletion_state="not_requested") == actual


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "invoice-2"),
        ("state_version", 8),
        ("current_revision_id", "revision-next"),
        ("review_state", ReviewState.REVIEW_REQUIRED.value),
        ("lifecycle", InvoiceLifecycle.REJECTED.value),
    ],
)
def test_etag_adapter_hashes_each_invoice_snapshot_context_field(field: str, value: object) -> None:
    snapshot = _snapshot()
    baseline = etag_from_snapshot(snapshot, duplicate_evidence_hash="b" * 64, deletion_state="not_requested")
    changed = {**snapshot, field: value}
    assert etag_from_snapshot(changed, duplicate_evidence_hash="b" * 64, deletion_state="not_requested") != baseline


def test_etag_adapter_hashes_duplicate_evidence_and_requires_explicit_deletion_context() -> None:
    snapshot = _snapshot()
    baseline = etag_from_snapshot(snapshot, duplicate_evidence_hash="b" * 64, deletion_state="not_requested")
    assert etag_from_snapshot(snapshot, duplicate_evidence_hash="c" * 64, deletion_state="not_requested") != baseline
    assert etag_from_snapshot(snapshot, duplicate_evidence_hash="b" * 64, deletion_state="retained") != baseline
    with pytest.raises(ValueError):
        etag_from_snapshot(snapshot, duplicate_evidence_hash=None, deletion_state="")
    with pytest.raises(ValueError):
        etag_from_snapshot(snapshot, duplicate_evidence_hash=None, deletion_state=None)  # type: ignore[arg-type]


def test_cursor_round_trip_binds_workspace_filter_kind_order_and_complete_position() -> None:
    codec = CursorCodec(KEY)
    token = codec.encode(kind="runs", filters=FILTERS, position=POSITION)
    assert codec.decode(token, kind="runs", filters=FILTERS) == POSITION
    assert codec.decode(None, kind="runs", filters=FILTERS) is None

    wrong_workspace = {**FILTERS, "workspace_id": "workspace-2"}
    for kwargs in (
        {"kind": "history", "filters": FILTERS},
        {"kind": "runs", "filters": wrong_workspace},
        {"kind": "runs", "filters": {**FILTERS, "kind": "external_effect"}},
    ):
        with pytest.raises(QueryError) as caught:
            codec.decode(token, **kwargs)  # type: ignore[arg-type]
        assert caught.value.code == "INVALID_CURSOR"
        assert caught.value.status_code == 400


def test_cursor_binds_long_unicode_filters_without_exceeding_wire_limit() -> None:
    codec = CursorCodec(KEY)
    filters = {"workspace_id": "workspace-1", "q": "发票🙂" * 200}
    token = codec.encode(kind="runs", filters=filters, position=POSITION)
    assert len(token) <= 1024
    assert codec.decode(token, kind="runs", filters=filters) == POSITION


def test_cursor_rejects_tampering_wrong_key_oversize_and_v1_tokens() -> None:
    codec = CursorCodec(KEY)
    token = codec.encode(kind="runs", filters=FILTERS, position=POSITION)
    changed = ("A" if token[0] != "A" else "B") + token[1:]
    wrong_key = CursorCodec(b"z" * 32)
    old_payload = _decoded_payload(codec)
    old_payload["v"] = 1
    legacy = _signed_token(json.dumps(old_payload, separators=(",", ":"), sort_keys=True).encode())
    for candidate, reader in (
        (changed, codec),
        (token, wrong_key),
        ("a" * 1025, codec),
        (legacy, codec),
    ):
        with pytest.raises(QueryError) as caught:
            reader.decode(candidate, kind="runs", filters=FILTERS)
        assert caught.value.code == "INVALID_CURSOR"


@pytest.mark.parametrize(
    "position",
    [
        {"updated_at": "2026-10-15T10:20:30", "id": UUID_ID, "item_kind": "processing"},
        {"updated_at": "2026-10-15T10:20:30Z", "id": EFFECT_ID, "item_kind": "processing"},
        {"updated_at": "2026-10-15T10:20:30Z", "id": UUID_ID, "item_kind": "external_effect"},
        {"updated_at": "2026-10-15T10:20:30Z", "id": EFFECT_ID, "item_kind": "unknown"},
        {"updated_at": "2026-10-15T10:20:30Z", "id": UUID_ID, "item_kind": "processing", "extra": "x"},
    ],
)
def test_signed_cursor_rejects_malformed_position_shapes_and_identity_pairs(position: dict[str, str]) -> None:
    codec = CursorCodec(KEY)
    payload = _decoded_payload(codec)
    payload["position"] = position
    with pytest.raises(QueryError) as caught:
        codec.decode(_signed_token(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()), kind="runs", filters=FILTERS)
    assert caught.value.code == "INVALID_CURSOR"


def test_signed_cursor_rejects_malformed_json_and_malformed_top_level_shape() -> None:
    codec = CursorCodec(KEY)
    malformed_shape = _decoded_payload(codec)
    malformed_shape["extra"] = "unexpected"
    for payload in (b"{broken", b"null", b"[]", b"42", json.dumps(malformed_shape, separators=(",", ":"), sort_keys=True).encode()):
        with pytest.raises(QueryError) as caught:
            codec.decode(_signed_token(payload), kind="runs", filters=FILTERS)
        assert caught.value.code == "INVALID_CURSOR"


def test_cursor_rejects_changed_order_and_accepts_non_run_uuid_positions() -> None:
    codec = CursorCodec(KEY)
    payload = _decoded_payload(codec)
    payload["order"] = "a-different-order"
    with pytest.raises(QueryError):
        codec.decode(_signed_token(json.dumps(payload).encode()), kind="runs", filters=FILTERS)
    position = {"id": UUID_ID, "updated_at": POSITION["updated_at"]}
    for kind in ("invoices", "review", "history"):
        token = codec.encode(kind=kind, filters=FILTERS, position=position)
        assert codec.decode(token, kind=kind, filters=FILTERS) == position


def test_full_identity_ties_and_fractional_seconds_survive_mixed_pagination() -> None:
    codec = CursorCodec(KEY)
    records = [
        {"id": UUID_ID, "item_kind": "processing", "updated_at": "2026-10-15T10:20:30Z"},
        {"id": "a" * 63 + "1", "item_kind": "external_effect", "updated_at": "2026-10-15T10:20:30Z"},
        {"id": "a" * 63 + "2", "item_kind": "external_effect", "updated_at": "2026-10-15T10:20:30Z"},
        {"id": str(UUID(int=2)), "item_kind": "processing", "updated_at": "2026-10-15T10:20:30.1Z"},
    ]
    def key(position: dict[str, str]):
        return run_order_key(position["updated_at"], position["id"], position["item_kind"])

    ordered = sorted(records, key=key, reverse=True)
    observed = []
    boundary = None
    for _ in records:
        remaining = [record for record in ordered if boundary is None or key(record) < key(boundary)]
        selected = remaining[0]
        observed.append(selected["id"])
        token = codec.encode(kind="runs", filters=FILTERS, position=selected)
        boundary = codec.decode(token, kind="runs", filters=FILTERS)
    assert observed == [str(UUID(int=2)), "a" * 63 + "2", "a" * 63 + "1", UUID_ID]
    assert len(set(observed)) == 4


def test_etag_allows_absent_revision_and_duplicate_without_inventing_values() -> None:
    snapshot = {**_snapshot(), "current_revision_id": None}
    context = InvoiceEtagContext("invoice-1", 7, None, None, ReviewState.APPROVED_MANUAL, InvoiceLifecycle.ACTIVE, "explicit-context")
    assert etag_from_snapshot(snapshot, duplicate_evidence_hash=None, deletion_state="explicit-context") == invoice_etag(context)


def test_cursor_encoder_rejects_noncanonical_identity() -> None:
    codec = CursorCodec(KEY)
    with pytest.raises(ValueError):
        codec.encode(kind="runs", filters=FILTERS, position={**POSITION, "id": EFFECT_ID, "item_kind": "processing"})


def test_run_order_key_uses_utc_timestamp_with_fractional_seconds_and_offsets_for_sort_and_seek() -> None:
    at_early = run_order_key("2026-10-15T10:20:30.100000Z", UUID_ID, "processing")
    at_late = run_order_key("2026-10-15T12:20:30.200000+02:00", UUID_ID, "processing")
    same_instant = run_order_key("2026-10-15T12:20:30.100000+02:00", UUID_ID, "processing")
    assert at_early[0] == datetime.fromisoformat("2026-10-15T10:20:30.100000+00:00")
    assert at_early == same_instant
    assert at_early < at_late
    assert run_order_key("2026-10-15T10:20:30Z", EFFECT_ID, "external_effect")[1] == EFFECT_ID


def test_run_order_key_rejects_naive_and_malformed_timestamps() -> None:
    for timestamp in ("2026-10-15T10:20:30", "2026-02-30T10:20:30Z", "not-a-time"):
        with pytest.raises(ValueError):
            run_order_key(timestamp, UUID_ID, "processing")
