from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from isolated_postgres import require_test_database_url, sqlalchemy_url
from app.application.effect_reconciliation import EffectReconciliationService
from app.application.review_commands import ReviewCommandError
from app.domain.effects import (
    SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES, RecoveryIntent,
)
from app.integrations.sheets.base import SheetsReadResult, SheetsRow
from app.integrations.sheets.mock import MockSheetsAdapter, MockSheetsWriteFault
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.effects import (
    effect_reconciliation,
    external_effect,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
    sheets_verification,
)
from app.persistence.models.review import review_decision
from app.persistence.repositories.effect_reconciliation import (
    begin_reconciliation_read,
    claim_reconciliation,
    finish_reconciliation,
    schedule_ambiguous,
)
from app.persistence.repositories import effect_reconciliation as read_repository
from app.persistence.repositories import effects as write_repository
from app.persistence.repositories.effects import EffectWriteResult, claim_effect, create_effect_intent, finalize_effect
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import lock_invoice
from app.workers.effect_reconciliation_task import run_due_reconciliations


MAPPING = {
    name: name
    for name in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )
}


@pytest.fixture(scope="module")
def engine():
    # The worker scans a whole database. Give this matrix distinct tables so
    # preserved remote-risk rows in another test or run cannot enter the scan.
    database_url = require_test_database_url()
    admin = sa.create_engine(sqlalchemy_url(database_url))
    schema = f"t22_recovery_{uuid4().hex}"
    try:
        with admin.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
        try:
            with pytest.MonkeyPatch.context() as patch:
                # Alembic interpolates percent escapes in its URL value.
                # Pass the schema through libpq instead of a URL query value.
                scope = sa.make_url(database_url).difference_update_query(("options",))
                patch.setenv("INVOICEFLOW_TEST_DATABASE_URL", scope.render_as_string(hide_password=False))
                patch.setenv("PGOPTIONS", f"-csearch_path={schema}")
                with migrated_engine() as isolated:
                    yield isolated
        finally:
            with admin.begin() as connection:
                connection.execute(sa.schema.DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


@pytest.fixture
def subject(engine):
    actor, invoice_id, revision, workspace, _ = seed_review_invoice(engine)
    config = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(
            id=config, workspace_id=workspace, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=config, workspace_id=workspace, version=1, mode="mock",
            enabled=True, spreadsheet_id="sheet-v1", worksheet_id="tab",
            mapping_version=1, column_mapping=MAPPING, created_by=actor,
        ))
        _approve(connection, invoice_id, revision, actor, 1)
    return actor, invoice_id, revision, workspace, config


def _approve(connection, invoice_id, revision_id, actor, version):
    connection.execute(sa.insert(review_decision).values(
        id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, decision="approved_manual",
        accepted=True, actor_origin="operator", actor_id=actor, approval_context_version=version,
    ))
    connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
        current_revision_id=revision_id, approved_revision_id=revision_id,
        review_state="approved_manual", state_version=version + 1,
    ))


def _new_effect(engine, subject, *, newer_revision=False):
    actor, invoice_id, revision, workspace, _ = subject
    with engine.begin() as connection:
        invoice_row = lock_invoice(connection, invoice_id=invoice_id, workspace_id=workspace)
        if newer_revision:
            original_fields = connection.scalar(sa.select(extraction_revision.c.fields).where(
                extraction_revision.c.id == revision,
            ))
            revision = uuid4()
            connection.execute(sa.insert(extraction_revision).values(
                id=revision, invoice_id=invoice_id, revision_sequence=2, origin="human",
                fields={**original_fields, "invoice_number": "A-2"},
            ))
            _approve(connection, invoice_id, revision, actor, invoice_row["state_version"])
            invoice_row = lock_invoice(connection, invoice_id=invoice_id, workspace_id=workspace)
        effect = create_effect_intent(connection, invoice_row, revision_id=revision, actor_id=actor)
        assert effect.created, effect.reason
        return effect.effect["effect_id"]


def _claim(engine, effect_id):
    with engine.begin() as connection:
        return claim_effect(connection, effect_id=effect_id)


def _state(engine, effect_id):
    with engine.connect() as connection:
        return connection.scalar(sa.select(external_effect.c.state).where(
            external_effect.c.effect_id == effect_id,
        ))


def _ambiguity(engine, subject, adapter, fault, *, schedule=True):
    effect_id = _new_effect(engine, subject)
    grant = _claim(engine, effect_id)
    assert grant is not None
    adapter.queue_write_fault(fault)
    outcome = adapter.write(grant, begin_write=lambda: 15.0)
    assert outcome.failure_category == "AMBIGUOUS"
    with engine.begin() as connection:
        assert finalize_effect(connection, grant=grant, result=outcome)
        if schedule:
            assert schedule_ambiguous(connection, effect_id=effect_id) is not None
    return effect_id


def _recovery(engine, effect_id):
    with engine.connect() as connection:
        return connection.execute(sa.select(effect_reconciliation).where(
            effect_reconciliation.c.effect_id == effect_id,
        ).order_by(effect_reconciliation.c.created_at, effect_reconciliation.c.id)).mappings().all()


def _ambiguity_anchor(engine, effect_id):
    with engine.connect() as connection:
        return connection.scalar(sa.select(external_effect_result.c.recorded_at).where(
            external_effect_result.c.effect_id == effect_id,
            external_effect_result.c.outcome == "ambiguous",
        ))


def _expire(engine, reconciliation_id):
    with engine.begin() as connection:
        connection.execute(sa.update(effect_reconciliation).where(
            effect_reconciliation.c.id == reconciliation_id,
        ).values(lease_expires_at=sa.func.clock_timestamp()))


def _command(engine, subject, effect_id, intent=RecoveryIntent.CONFLICT_RECHECK, **replacements):
    actor, invoice_id, _, _, _ = subject
    with engine.connect() as connection:
        row = connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).mappings().one()
        etag = invoice_authority_etag(connection, row)
    arguments = {
        "actor_id": actor, "invoice_id": invoice_id, "effect_id": effect_id, "intent": intent,
        "if_match": etag, "idempotency_key": str(uuid4()), "reason": "Recheck synthetic remote row",
    }
    return EffectReconciliationService(engine).reconcile(**(arguments | replacements))


class ObservingSheets(MockSheetsAdapter):
    def __init__(self):
        super().__init__()
        self.writes = 0
        self.read_destinations = []

    def write(self, grant, *, begin_write):
        self.writes += 1
        return super().write(grant, begin_write=begin_write)

    def read(self, destination):
        self.read_destinations.append(destination)
        return super().read(destination)


def test_committed_timeout_keeps_new_revision_fenced_until_one_exact_read(engine, subject):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    later = _new_effect(engine, subject, newer_revision=True)
    assert _state(engine, effect) == "ambiguous"
    assert _claim(engine, later) is None and _state(engine, later) == "intended"

    with ThreadPoolExecutor(1) as pool:
        read_entered, finish_read = Event(), Event()

        class ControlledReader:
            def read(self, destination):
                read_entered.set()
                assert finish_read.wait(10)
                return adapter.read(destination)

        running = pool.submit(run_due_reconciliations, engine, lambda grant: ControlledReader())
        try:
            assert read_entered.wait(10)
            assert _state(engine, effect) == "reconciling"
            assert _claim(engine, later) is None and _state(engine, later) == "intended"
            assert run_due_reconciliations(engine, lambda grant: pytest.fail("duplicate read")) == 0
        finally:
            finish_read.set()
        assert running.result(timeout=10) == 1

    assert _state(engine, effect) == "succeeded"
    observation, = _recovery(engine, effect)
    assert observation["read_count"] == 1 and observation["state"] == "matched"
    assert observation["remote_effect_id"] == effect
    assert adapter.writes == 1 and len(adapter.read_destinations) == 1
    later_grant = _claim(engine, later)
    assert later_grant is not None
    assert adapter.write(later_grant, begin_write=lambda: 15.0).failure_category is None
    rows = adapter.read(adapter.read_destinations[0]).rows
    assert len(rows) == 1 and rows[0].effect_id == later


@pytest.mark.parametrize("manual_first", [False, True])
def test_six_unknown_reads_exhaust_one_automatic_window_and_never_allow_a_write(
    engine, subject, manual_first, monkeypatch,
):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.AMBIGUOUS, schedule=False)
    later = _new_effect(engine, subject, newer_revision=True)
    anchor = _ambiguity_anchor(engine, effect)
    now = anchor
    monkeypatch.setattr(read_repository, "database_now", lambda connection: now)
    if manual_first:
        first = _command(engine, subject, effect, RecoveryIntent.AMBIGUOUS_RECONCILE)
        initial, = _recovery(engine, effect)
        assert initial["id"] == first.reconciliation_id
    else:
        with engine.begin() as connection:
            assert schedule_ambiguous(connection, effect_id=effect) is not None

    adapter.queue_read_failure("TRANSIENT")
    tick = timedelta(microseconds=1)
    for index, offset in enumerate((0, 5, 20, 50, 110, 230)):
        pending, = _recovery(engine, effect)
        assert pending["intent"] == RecoveryIntent.AMBIGUOUS_RECONCILE
        assert pending["read_count"] == index
        assert pending["created_at"] == anchor
        assert pending["next_read_at"] == anchor + timedelta(seconds=offset)
        now = pending["next_read_at"] - tick
        assert run_due_reconciliations(engine, lambda grant: pytest.fail("read started early")) == 0
        assert _claim(engine, later) is None
        now = pending["next_read_at"]
        assert run_due_reconciliations(engine, lambda grant: adapter) == 1

    final, = _recovery(engine, effect)
    assert final["read_count"] == 6 and final["state"] == "unknown"
    assert final["completed_at"] == anchor + timedelta(seconds=230)
    assert final["next_read_at"] is None and final["claim_token"] is None
    assert _state(engine, effect) == "ambiguous" and _claim(engine, later) is None
    now += timedelta(minutes=1)
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("seventh automatic read")) == 0
    assert adapter.writes == 1 and len(adapter.read_destinations) == 6
    with engine.connect() as connection:
        assert connection.scalar(sa.select(external_effect_result.c.outcome).where(
            external_effect_result.c.effect_id == effect,
        )) == "ambiguous"


def test_conflict_requires_one_explicit_read_and_replay_shares_the_same_intent(engine, subject):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    later = _new_effect(engine, subject, newer_revision=True)
    later_grant = _claim(engine, later)
    assert later_grant is None

    class EditedRowReader:
        def read(self, destination):
            row, = adapter.read(destination).rows
            # Even an unchanged, copied digest must not validate different cells.
            return SheetsReadResult(rows=(replace(row, cells={**row.cells, "total": "777.00"}),))

    assert run_due_reconciliations(engine, lambda grant: EditedRowReader()) == 1
    assert _state(engine, effect) == "conflict" and _claim(engine, later) is None
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("automatic conflict read")) == 0
    with pytest.raises(ReviewCommandError, match="RECONCILIATION_NOT_ALLOWED"):
        _command(engine, subject, effect, RecoveryIntent.AMBIGUOUS_RECONCILE)

    key = str(uuid4())
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_command, engine, subject, effect, idempotency_key=key)
        second = pool.submit(_command, engine, subject, effect)
        missing, shared = first.result(timeout=10), second.result(timeout=10)
    assert missing.reconciliation_id == shared.reconciliation_id
    with pytest.raises(ReviewCommandError, match="IDEMPOTENCY_CONFLICT"):
        _command(engine, subject, effect, idempotency_key=key, reason="Different command")

    class MissingReader:
        def read(self, destination):
            adapter.read(destination)
            return SheetsReadResult()

    assert run_due_reconciliations(engine, lambda grant: MissingReader()) == 1
    assert _state(engine, effect) == "conflict" and _claim(engine, later) is None
    replay = _command(engine, subject, effect, idempotency_key=key)
    assert replay.replayed and replay.reconciliation_id == missing.reconciliation_id
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("replay repeated read")) == 0

    other_actor, other_invoice, _, _, _ = seed_review_invoice(engine)
    with pytest.raises(ReviewCommandError, match="EFFECT_NOT_FOUND"):
        _command(engine, subject, effect, actor_id=other_actor, invoice_id=other_invoice)
    original_etag = missing.etag
    actor, invoice_id, _, workspace, _ = subject
    with engine.begin() as connection:
        row = lock_invoice(connection, invoice_id=invoice_id, workspace_id=workspace)
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            state_version=row["state_version"] + 1,
        ))
    with pytest.raises(ReviewCommandError, match="REVISION_CONFLICT") as error:
        _command(engine, subject, effect, if_match=original_etag)
    assert error.value.status_code == 412 and error.value.current_etag != original_etag
    replay = _command(engine, subject, effect, idempotency_key=key, if_match=original_etag)
    assert replay.reconciliation_id == missing.reconciliation_id
    assert replay.etag == error.value.current_etag
    assert len(_recovery(engine, effect)) == 2

    corrected = _command(engine, subject, effect)
    assert corrected.reconciliation_id != missing.reconciliation_id
    assert run_due_reconciliations(engine, lambda grant: adapter) == 1
    assert _state(engine, effect) == "succeeded" and _claim(engine, later) is not None
    assert [(row["state"], row["read_count"]) for row in _recovery(engine, effect)] == [
        ("conflict", 1), ("unknown", 1), ("matched", 1),
    ]
    assert len(adapter.read_destinations) == 3 and adapter.writes == 1


def test_configuration_disable_does_not_retarget_frozen_read(engine, subject):
    actor, _, _, workspace, configuration = subject
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=configuration, workspace_id=workspace, version=2, mode="disabled",
            enabled=False, created_by=actor,
        ))
        connection.execute(sa.update(integration_configuration).where(
            integration_configuration.c.id == configuration,
        ).values(current_version=2))

    def frozen_reader(grant):
        assert grant.configuration_version == 1 and grant.mode == "mock"
        assert grant.destination.spreadsheet_id == "sheet-v1"
        return adapter

    assert run_due_reconciliations(engine, frozen_reader) == 1
    assert _state(engine, effect) == "succeeded" and adapter.writes == 1


def test_expired_explicit_read_cannot_be_repeated_or_persist_late_success(engine, subject):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)

    class DuplicateReader:
        def read(self, destination):
            row, = adapter.read(destination).rows
            return SheetsReadResult(rows=(row, row))

    assert run_due_reconciliations(engine, lambda grant: DuplicateReader()) == 1
    command = _command(engine, subject, effect)
    with engine.begin() as connection:
        grant = claim_reconciliation(connection, command.reconciliation_id)
        assert grant is not None
    with engine.begin() as connection:
        assert begin_reconciliation_read(connection, grant)
        assert not begin_reconciliation_read(connection, grant)
    exact = adapter.read(grant.destination)
    _expire(engine, command.reconciliation_id)
    with engine.begin() as connection:
        assert not finish_reconciliation(connection, grant, exact)
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("expired one-read intent repeated")) == 0
    _, expired = _recovery(engine, effect)
    assert expired["state"] == "unknown" and expired["read_count"] == 1
    assert _state(engine, effect) == "conflict" and adapter.writes == 1



@pytest.mark.parametrize("boundary", [
    "start_window_closed_before_claim",
    "start_window_closed_after_claim",
    "before_result_deadline",
    "at_result_deadline",
    "no_result_at_deadline",
])
def test_sixth_slot_deadlines_from_persisted_due_time(engine, subject, monkeypatch, boundary):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    later = _new_effect(engine, subject, newer_revision=True)
    anchor = _ambiguity_anchor(engine, effect)
    now = anchor
    monkeypatch.setattr(read_repository, "database_now", lambda connection: now)

    class MissingReader:
        def read(self, destination):
            return SheetsReadResult()

    for _ in range(5):
        pending, = _recovery(engine, effect)
        now = pending["next_read_at"]
        assert run_due_reconciliations(engine, lambda grant: MissingReader()) == 1
    pending, = _recovery(engine, effect)
    assert pending["read_count"] == 5
    due = pending["next_read_at"]
    assert due == anchor + timedelta(seconds=230)
    start_deadline = due + timedelta(seconds=5)

    # Reaching the due time does not make a new operator reconciliation eligible.
    now = due
    with pytest.raises(ReviewCommandError, match="RECONCILIATION_NOT_ALLOWED"):
        _command(engine, subject, effect, RecoveryIntent.AMBIGUOUS_RECONCILE)
    assert _claim(engine, later) is None

    if boundary == "start_window_closed_before_claim":
        now = start_deadline
        assert run_due_reconciliations(engine, lambda grant: pytest.fail("started at grace expiry")) == 0
    else:
        with engine.begin() as connection:
            grant = claim_reconciliation(connection, pending["id"])
            assert grant is not None and grant.read_count == 6
            assert grant.lease_expires_at == start_deadline + timedelta(seconds=15)
        if boundary == "start_window_closed_after_claim":
            now = start_deadline
            with engine.begin() as connection:
                assert not begin_reconciliation_read(connection, grant)
                assert finish_reconciliation(connection, grant, SheetsReadResult(failure_category="AMBIGUOUS"))
        else:
            # The last microsecond of the start window may be used exactly once.
            tick = timedelta(microseconds=1)
            now = start_deadline - tick
            with engine.begin() as connection:
                assert begin_reconciliation_read(connection, grant)
                assert not begin_reconciliation_read(connection, grant)
            claimed, = _recovery(engine, effect)
            result_deadline = now + timedelta(seconds=15)
            assert claimed["lease_expires_at"] == result_deadline
            matched = boundary == "before_result_deadline"
            now = result_deadline - tick if matched else result_deadline
            if boundary == "no_result_at_deadline":
                assert run_due_reconciliations(engine, lambda grant: pytest.fail("expired read restarted")) == 0
            else:
                exact = adapter.read(grant.destination)
                with engine.begin() as connection:
                    assert finish_reconciliation(connection, grant, exact) is matched
                    assert not finish_reconciliation(connection, grant, exact)

    terminal, = _recovery(engine, effect)
    assert terminal["completed_at"] == now
    assert terminal["next_read_at"] is None and terminal["claim_token"] is None
    assert terminal["read_count"] == (5 if boundary == "start_window_closed_before_claim" else 6)
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("seventh automatic read")) == 0
    assert adapter.writes == 1

    if boundary == "before_result_deadline":
        assert terminal["state"] == "matched"
        assert _state(engine, effect) == "succeeded" and _claim(engine, later) is not None
    else:
        assert terminal["state"] == "unknown"
        assert _state(engine, effect) == "ambiguous" and _claim(engine, later) is None
        manual = _command(engine, subject, effect, RecoveryIntent.AMBIGUOUS_RECONCILE)
        assert manual.status_code == 202 and manual.reconciliation_id != terminal["id"]
        assert run_due_reconciliations(engine, lambda grant: adapter) == 1
        _, completed_manual = _recovery(engine, effect)
        assert completed_manual["state"] == "matched" and completed_manual["read_count"] == 1
        assert _state(engine, effect) == "succeeded" and adapter.writes == 1


def test_downtime_past_automatic_window_does_not_start_a_fresh_remote_read(engine, subject, monkeypatch):
    adapter = ObservingSheets()
    real_db_now = write_repository._database_now
    with monkeypatch.context() as patch:
        patch.setattr(write_repository, "_database_now", lambda conn: real_db_now(conn) - timedelta(minutes=4))
        effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT, schedule=False)
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("stale window started a read")) == 0
    terminal, = _recovery(engine, effect)
    assert terminal["state"] == "unknown" and terminal["read_count"] == 0
    assert _state(engine, effect) == "ambiguous" and adapter.writes == 1
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("stale window reopened")) == 0



def test_mock_worker_never_consumes_a_frozen_live_read_slot(engine, subject):
    actor, _, _, workspace, configuration = subject
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=configuration, workspace_id=workspace, version=2, mode="live",
            enabled=True, spreadsheet_id="synthetic-live", worksheet_id="tab",
            mapping_version=1, column_mapping=MAPPING, created_by=actor,
        ))
        connection.execute(sa.update(integration_configuration).where(
            integration_configuration.c.id == configuration,
        ).values(current_version=2))
        connection.execute(sa.insert(sheets_verification).values(
            id=uuid4(), configuration_id=configuration, configuration_version=2,
            workspace_id=workspace, state="verified", verified_at=sa.func.clock_timestamp(),
            evidence_scopes_completed=sorted(SHEETS_VERIFICATION_SCOPES),
            credentialed_checks=sorted(SHEETS_CREDENTIAL_CHECKS),
            deterministic_fault_checks=sorted(SHEETS_FAULT_CHECKS),
        ))
    effect = _new_effect(engine, subject)
    grant = _claim(engine, effect)
    assert grant is not None and grant.mode == "live"
    with engine.begin() as connection:
        assert finalize_effect(connection, grant=grant, result=EffectWriteResult("AMBIGUOUS"))
        connection.execute(sa.update(integration_configuration).where(
            integration_configuration.c.id == configuration,
        ).values(current_version=1))

    unexpected_read = lambda grant: pytest.fail("mock worker obtained a frozen live read slot")
    assert run_due_reconciliations(engine, unexpected_read, mode="mock") == 0
    assert not _recovery(engine, effect)
    with engine.begin() as connection:
        assert schedule_ambiguous(connection, effect_id=effect) is not None
    assert run_due_reconciliations(engine, unexpected_read, mode="mock") == 0
    pending, = _recovery(engine, effect)
    assert pending["read_count"] == 0 and pending["state"] == "pending"

    def select_reader(grant):
        assert grant.configuration_version == 2 and grant.mode == "live"
        expected = grant.expected_row
        assert expected is not None
        row = SheetsRow(expected.invoice_id, expected.revision_id, expected.effect_id, expected.payload_hash,
                        expected.cells)

        class SyntheticLiveReader:
            def read(self, destination):
                assert destination.spreadsheet_id == "synthetic-live"
                return SheetsReadResult(rows=(row, row))

        return SyntheticLiveReader()

    assert run_due_reconciliations(engine, select_reader, mode="live") == 1
    handled, = _recovery(engine, effect)
    assert handled["read_count"] == 1 and handled["state"] == "conflict"



@pytest.mark.parametrize("already_claimed", [False, True])
def test_deletion_pending_prevents_new_remote_read(engine, subject, already_claimed):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    scheduled, = _recovery(engine, effect)
    _, invoice_id, _, workspace, _ = subject
    grant = None
    if already_claimed:
        with engine.begin() as connection:
            grant = claim_reconciliation(connection, scheduled["id"])
            assert grant is not None
    with engine.begin() as connection:
        lock_invoice(connection, invoice_id=invoice_id, workspace_id=workspace)
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            lifecycle="deletion_pending",
        ))
        assert schedule_ambiguous(connection, effect_id=effect) is None
        if grant is None:
            assert claim_reconciliation(connection, scheduled["id"]) is None
        else:
            assert not begin_reconciliation_read(connection, grant)
    if grant is not None:
        _expire(engine, scheduled["id"])
    with pytest.raises(ReviewCommandError, match="RECONCILIATION_NOT_ALLOWED"):
        _command(engine, subject, effect, RecoveryIntent.AMBIGUOUS_RECONCILE)
    assert run_due_reconciliations(engine, lambda grant: pytest.fail("deletion started a read")) == 0
    retained, = _recovery(engine, effect)
    assert retained["state"] == ("unknown" if already_claimed else "pending")
    assert _state(engine, effect) == "ambiguous" and adapter.writes == 1
    assert adapter.read_destinations == []


def test_rejected_invoice_can_recover_its_earlier_remote_risk(engine, subject):
    adapter = ObservingSheets()
    effect = _ambiguity(engine, subject, adapter, MockSheetsWriteFault.COMMITTED_TIMEOUT)
    _, invoice_id, _, workspace, _ = subject
    with engine.begin() as connection:
        lock_invoice(connection, invoice_id=invoice_id, workspace_id=workspace)
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            lifecycle="rejected", review_state="rejected", approved_revision_id=None,
        ))
    assert run_due_reconciliations(engine, lambda grant: adapter) == 1
    assert _state(engine, effect) == "succeeded" and adapter.writes == 1
