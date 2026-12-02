from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID

import pytest

from app.domain.effects import sheets_payload_hash
from app.domain.identities import SheetsDestinationIdentity, SheetsEffectIdentity
from app.integrations.sheets.mock import MockSheetsAdapter, MockSheetsWriteFault
from app.persistence.repositories.effects import EffectGrant, EffectWriteResult


_APPROVED_AT = datetime(2026, 1, 2, 13, 4, 5, tzinfo=timezone(timedelta(hours=8)))
_INVOICE = UUID(int=1)
_CONFIG = UUID(int=2)
_OLDER = UUID(int=11)
_NEWER = UUID(int=10)
_FIELDS = {
    "vendor_name": "Mosaic 工房",
    "invoice_number": "SYN-0001",
    "invoice_date": "2026-01-02",
    "due_date": None,
    "currency": "USD",
    "subtotal": "9.50",
    "tax": "0.50",
    "total": "10.00",
}
_COLUMNS = {
    "invoice_id": "Local invoice",
    "vendor_name": "Maker",
    "invoice_number": "Invoice no.",
    "invoice_date": "Invoice date",
    "due_date": "Due date",
    "currency": "Currency",
    "subtotal": "Subtotal",
    "tax": "Tax",
    "total": "Total",
    "approved_at": "Approved",
}


def _grant(
    sequence=1,
    *,
    revision_id=_OLDER,
    configuration_id=_CONFIG,
    spreadsheet_id="mock-book",
    worksheet_id="mock-tab",
    invoice_id=_INVOICE,
    mapping_version=1,
    fields=_FIELDS,
    columns=_COLUMNS,
    approved_at=_APPROVED_AT,
):
    destination = SheetsDestinationIdentity(
        str(configuration_id), spreadsheet_id, worksheet_id, str(invoice_id)
    )
    effect_id = SheetsEffectIdentity(destination, str(revision_id), mapping_version).digest()
    payload_hash = sheets_payload_hash({
        "invoice_id": str(invoice_id),
        "revision_id": str(revision_id),
        "mapping_version": mapping_version,
        "column_mapping": columns,
        "fields": fields,
    })
    return destination, EffectGrant(
        effect_id=effect_id,
        workspace_id=UUID(int=4),
        invoice_id=invoice_id,
        revision_id=revision_id,
        revision_sequence=sequence,
        configuration_id=configuration_id,
        configuration_version=1,
        destination_id=UUID(int=5),
        mapping_version=mapping_version,
        spreadsheet_id=spreadsheet_id,
        worksheet_id=worksheet_id,
        payload_hash=payload_hash,
        mode="mock",
        column_mapping=columns,
        fields=fields,
        approved_at=approved_at,
        attempt_id=UUID(int=6),
        attempt_no=1,
        attempt_token=UUID(int=7),
        started_at=_APPROVED_AT,
        lease_expires_at=_APPROVED_AT + timedelta(seconds=60),
    )


def _success(grant):
    return EffectWriteResult(
        remote_invoice_id=grant.invoice_id,
        remote_revision_id=grant.revision_id,
        remote_effect_id=grant.effect_id,
        remote_payload_hash=grant.payload_hash,
    )


def _unexpected_write():
    pytest.fail("write grant used for a read-only result")


def test_create_once_then_update_same_row_using_revision_sequence():
    adapter = MockSheetsAdapter()
    destination, older = _grant()
    # A later revision can have a lower UUID and approval timestamp.
    _, newer = _grant(
        2, revision_id=_NEWER, approved_at=_APPROVED_AT - timedelta(seconds=1),
        fields={**_FIELDS, "total": "12.00"},
    )
    observed = []

    def begin_write():
        observed.append("grant used")
        return 15.0

    assert adapter.read(destination).rows == ()
    assert adapter.write(older, begin_write=begin_write) == _success(older)
    assert adapter.write(older, begin_write=_unexpected_write) == _success(older)
    (row,) = adapter.read(destination).rows
    assert row.cells == {
        "_invoiceflow_invoice_id": str(_INVOICE),
        "_invoiceflow_revision_id": str(_OLDER),
        "_invoiceflow_effect_id": older.effect_id,
        "Local invoice": str(_INVOICE),
        "Maker": "Mosaic 工房",
        "Invoice no.": "SYN-0001",
        "Invoice date": "2026-01-02",
        "Due date": None,
        "Currency": "USD",
        "Subtotal": "9.50",
        "Tax": "0.50",
        "Total": "10.00",
        "Approved": "2026-01-02T05:04:05Z",
    }

    assert adapter.write(newer, begin_write=begin_write) == _success(newer)
    assert adapter.write(newer, begin_write=_unexpected_write) == _success(newer)
    (updated,) = adapter.read(destination).rows
    assert (updated.effect_id, updated.revision_id, updated.payload_hash, updated.cells["Total"]) == (
        newer.effect_id, _NEWER, newer.payload_hash, "12.00",
    )
    assert observed == ["grant used", "grant used"]


@pytest.mark.parametrize(
    "field,value",
    [("configuration_id", UUID(int=3)), ("spreadsheet_id", "other-book"),
     ("worksheet_id", "other-tab"), ("invoice_id", UUID(int=8))],
)
def test_lookup_isolated_by_complete_destination_identity(field, value):
    adapter = MockSheetsAdapter()
    original, grant = _grant()
    assert adapter.write(grant, begin_write=lambda: 15.0) == _success(grant)
    original_row = adapter.read(original).rows

    other, alternate = _grant(**{field: value})
    assert adapter.read(other).rows == ()
    assert adapter.write(alternate, begin_write=lambda: 15.0) == _success(alternate)
    (alternate_row,) = adapter.read(other).rows
    assert alternate_row.effect_id == alternate.effect_id
    assert adapter.read(original).rows == original_row


@pytest.mark.parametrize("case", ["unknown_older", "newer", "same_sequence", "foreign", "changed", "duplicate"])
def test_only_an_exact_known_strictly_older_row_can_be_updated(case):
    adapter = MockSheetsAdapter()
    destination, older = _grant()
    _, newer = _grant(2, revision_id=_NEWER)
    original = older
    requested = newer
    if case == "newer":
        original, requested = newer, older
    if case == "same_sequence":
        requested = replace(newer, revision_sequence=older.revision_sequence)
    source = MockSheetsAdapter() if case == "unknown_older" else adapter
    assert source.write(original, begin_write=lambda: 15.0) == _success(original)
    (row,) = source.read(destination).rows
    rows = (row,)
    if case == "foreign":
        wrong = UUID(int=19)
        rows = (replace(row, invoice_id=wrong, cells={**row.cells, "_invoiceflow_invoice_id": str(wrong)}),)
    if case == "changed":
        rows = (replace(row, cells={**row.cells, "Total": "55.00"}),)
    if case == "duplicate":
        rows = (row, row)
    adapter.set_remote_rows(destination, rows)

    result = adapter.write(requested, begin_write=_unexpected_write)

    assert result.failure_category == "REMOTE_CONFLICT"
    observed = adapter.read(destination).rows
    if case in {"foreign", "changed"}:
        assert observed == (replace(rows[0], payload_hash=None),)
    else:
        assert observed == rows


@pytest.mark.parametrize("tampered", ["hash", "cell", "technical_cell", "same_revision_remap"])
def test_same_effect_with_mismatch_never_overwrites(tampered):
    adapter = MockSheetsAdapter()
    destination, grant = _grant()
    assert adapter.write(grant, begin_write=lambda: 15.0) == _success(grant)
    (row,) = adapter.read(destination).rows
    if tampered == "hash":
        row = replace(row, payload_hash="0" * 64)
    if tampered == "cell":
        row = replace(row, cells={**row.cells, "Total": "999.00"})
    if tampered == "technical_cell":
        row = replace(row, cells={**row.cells, "_invoiceflow_effect_id": "0" * 64})
    if tampered == "same_revision_remap":
        _, grant = _grant(mapping_version=2, columns={**_COLUMNS, "total": "Amount"})
    adapter.set_remote_rows(destination, (row,))

    assert adapter.write(grant, begin_write=_unexpected_write).failure_category == "REMOTE_CONFLICT"
    (observed,) = adapter.read(destination).rows
    assert observed.cells == row.cells
    if tampered in {"cell", "technical_cell"}:
        assert observed.payload_hash is None
    else:
        assert observed.payload_hash == row.payload_hash


@pytest.mark.parametrize(
    "fault,category,committed",
    [
        (MockSheetsWriteFault.PRE_COMMIT_TRANSIENT, "TRANSIENT", False),
        (MockSheetsWriteFault.RATE_LIMIT, "TRANSIENT", False),
        (MockSheetsWriteFault.COMMITTED_TIMEOUT, "AMBIGUOUS", True),
        (MockSheetsWriteFault.AMBIGUOUS, "AMBIGUOUS", False),
        (MockSheetsWriteFault.CONFLICT, "REMOTE_CONFLICT", False),
        (MockSheetsWriteFault.AUTHENTICATION, "AUTHENTICATION", False),
        (MockSheetsWriteFault.PERMISSION, "PERMISSION", False),
        (MockSheetsWriteFault.MAPPING, "MAPPING", False),
    ],
)
def test_injected_write_outcome_distinguishes_classification_from_commit(fault, category, committed):
    adapter = MockSheetsAdapter()
    destination, grant = _grant()
    adapter.queue_write_fault(fault)
    admissions = []

    def begin_write():
        admissions.append(grant.attempt_token)
        return 15.0

    result = adapter.write(grant, begin_write=begin_write)

    assert result == EffectWriteResult(failure_category=category)
    assert admissions == [grant.attempt_token]
    rows = adapter.read(destination).rows
    assert len(rows) == int(committed)
    if committed:
        assert (rows[0].effect_id, rows[0].payload_hash) == (grant.effect_id, grant.payload_hash)
        assert adapter.write(grant, begin_write=_unexpected_write) == _success(grant)


@pytest.mark.parametrize("category", ["TRANSIENT", "AMBIGUOUS", "AUTHENTICATION", "PERMISSION", "MAPPING"])
def test_read_failure_is_safe_and_does_not_change_remote_rows(category):
    adapter = MockSheetsAdapter()
    destination, older = _grant()
    _, newer = _grant(2, revision_id=_NEWER)
    assert adapter.write(older, begin_write=lambda: 15.0) == _success(older)
    known = adapter.read(destination).rows

    adapter.queue_read_failure(category)
    observation = adapter.read(destination)
    assert observation.failure_category == category
    assert observation.rows == ()

    adapter.queue_read_failure(category)
    result = adapter.write(newer, begin_write=_unexpected_write)
    assert result == EffectWriteResult(failure_category=category)
    assert adapter.read(destination).rows == known
    assert adapter.read(destination).rows == known


@pytest.mark.parametrize(
    "columns",
    [
        {**_COLUMNS, "total": "_invoiceflow_effect_id"},
        {**_COLUMNS, "total": "Tax"},
        {**_COLUMNS, "total": "  "},
        {key: value for key, value in _COLUMNS.items() if key != "due_date"},
    ],
)
def test_column_mapping_cannot_shadow_technical_columns_or_merge_business_fields(columns):
    adapter = MockSheetsAdapter()
    destination, grant = _grant(columns=columns)

    assert adapter.write(grant, begin_write=_unexpected_write) == EffectWriteResult(failure_category="MAPPING")
    assert adapter.read(destination).rows == ()


def test_refused_grant_preserves_remote_and_pending_fault():
    adapter = MockSheetsAdapter()
    destination, grant = _grant()
    adapter.queue_write_fault(MockSheetsWriteFault.COMMITTED_TIMEOUT)

    def refused():
        raise RuntimeError("grant unavailable")

    with pytest.raises(RuntimeError, match="grant unavailable"):
        adapter.write(grant, begin_write=refused)
    assert adapter.read(destination).rows == ()
    assert adapter.write(grant, begin_write=lambda: 15.0).failure_category == "AMBIGUOUS"
    assert len(adapter.read(destination).rows) == 1


def test_concurrent_identical_requests_have_one_admission_and_one_row():
    adapter = MockSheetsAdapter()
    destination, grant = _grant()
    ready = Barrier(2)
    admissions = []

    def begin_write():
        admissions.append(grant.effect_id)
        return 15.0

    def write():
        ready.wait(timeout=5)
        return adapter.write(grant, begin_write=begin_write)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write)
        second = pool.submit(write)
        assert first.result(timeout=5) == second.result(timeout=5) == _success(grant)

    assert admissions == [grant.effect_id]
    assert len(adapter.read(destination).rows) == 1
