from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, timedelta
from hashlib import sha256
import json
from queue import Queue
from threading import Barrier
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.domain.effects import (
    SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES,
    SheetsEffectBinding, sheets_payload_hash,
)
from app.domain.identities import SheetsDestinationIdentity
from app.integrations.sheets.base import SheetsReadResult, SheetsRow
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.effects import (
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
    sheets_destination,
    sheets_verification,
)
from app.persistence.models.review import duplicate_disposition, review_decision, validation_finding
from app.persistence.repositories import effects as effects_repo
from app.persistence.repositories.effect_reconciliation import (
    begin_reconciliation_read,
    claim_reconciliation,
    finish_reconciliation,
    schedule_ambiguous,
)
from app.persistence.repositories.effects import (
    EffectWriteResult,
    cancel_superseded_effects,
    claim_effect,
    create_effect_intent,
    due_effect_ids,
    expire_effect_claim,
    expired_effect_ids,
    finalize_effect,
    retry_block_reason,
    schedule_effect_retry,
)
from app.persistence.repositories.invoice_authority import approved_context
from app.persistence.repositories.invoices import lock_invoice


MAPPING = {
    name: name
    for name in (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )
}


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def subject(engine):
    actor_id, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    config_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(
            id=config_id, workspace_id=workspace_id, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=config_id, version=1, workspace_id=workspace_id,
            mode="mock", enabled=True, spreadsheet_id="sheet", worksheet_id="tab",
            mapping_version=1, column_mapping=MAPPING, created_by=actor_id,
        ))
        _approve(connection, invoice_id, revision_id, actor_id, version=1)
    return actor_id, invoice_id, revision_id, workspace_id, config_id


def _approve(connection, invoice_id, revision_id, actor_id, *, version):
    connection.execute(sa.insert(review_decision).values(
        id=uuid4(), invoice_id=invoice_id, revision_id=revision_id,
        decision="approved_manual", accepted=True, actor_origin="operator", actor_id=actor_id,
        approval_context_version=version,
    ))
    connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
        approved_revision_id=revision_id, review_state="approved_manual", state_version=version + 1,
    ))


def _intent(connection, subject, *, revision_id=None):
    actor_id, invoice_id, current_revision, workspace_id, _ = subject
    row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    assert row is not None
    return create_effect_intent(
        connection, row, revision_id=revision_id or current_revision, actor_id=actor_id,
    )


def _new_effect(engine, subject):
    with engine.begin() as connection:
        value = _intent(connection, subject)
        assert value.created and value.reason is None
        return value.effect["effect_id"]


def _claim(engine, effect_id):
    with engine.begin() as connection:
        return claim_effect(connection, effect_id=effect_id)


def _effect(connection, effect_id):
    return connection.execute(sa.select(external_effect).where(
        external_effect.c.effect_id == effect_id,
    )).mappings().one()


def _revise(connection, subject, *, approve, sequence=2):
    actor_id, invoice_id, revision_id, workspace_id, _ = subject
    row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    original = connection.scalar(sa.select(extraction_revision.c.fields).where(
        extraction_revision.c.id == revision_id,
    ))
    second_id = uuid4()
    connection.execute(sa.insert(extraction_revision).values(
        id=second_id, invoice_id=invoice_id, revision_sequence=sequence, origin="human",
        fields={**original, "invoice_number": f"A-{sequence}"},
    ))
    connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
        current_revision_id=second_id, review_state="review_required",
        state_version=row["state_version"] + 1,
    ))
    if approve:
        _approve(connection, invoice_id, second_id, actor_id, version=row["state_version"] + 1)
    return second_id


def _change_config(connection, subject, *, mode="disabled", mapping=MAPPING, mapping_version=1, worksheet="tab"):
    actor_id, _, _, workspace_id, config_id = subject
    version = connection.execute(sa.select(integration_configuration.c.current_version).where(
        integration_configuration.c.id == config_id,
    ).with_for_update()).scalar_one() + 1
    enabled = mode != "disabled"
    connection.execute(sa.insert(integration_configuration_version).values(
        configuration_id=config_id, version=version, workspace_id=workspace_id,
        mode=mode, enabled=enabled, spreadsheet_id="sheet" if enabled else None,
        worksheet_id=worksheet if enabled else None, mapping_version=mapping_version if enabled else None,
        column_mapping=mapping if enabled else sa.null(), created_by=actor_id,
    ))
    connection.execute(sa.update(integration_configuration).where(
        integration_configuration.c.id == config_id,
    ).values(current_version=version))
    return cancel_superseded_effects(connection, configuration_id=config_id, current_version=version)


def _verified_live_config(connection, subject, **config):
    _, _, _, workspace_id, config_id = subject
    _change_config(connection, subject, mode="live", **config)
    version = connection.scalar(sa.select(integration_configuration.c.current_version).where(
        integration_configuration.c.id == config_id,
    ))
    connection.execute(sa.insert(sheets_verification).values(
        id=uuid4(), workspace_id=workspace_id, configuration_id=config_id,
        configuration_version=version, state="verified", verified_at=sa.func.clock_timestamp(),
        evidence_scopes_completed=sorted(SHEETS_VERIFICATION_SCOPES),
        credentialed_checks=sorted(SHEETS_CREDENTIAL_CHECKS),
        deterministic_fault_checks=sorted(SHEETS_FAULT_CHECKS),
    ))


def _acknowledge(engine, grant):
    assert grant is not None
    assert _finalize(engine, grant, EffectWriteResult(
        remote_invoice_id=grant.invoice_id, remote_revision_id=grant.revision_id,
        remote_effect_id=grant.effect_id, remote_payload_hash=grant.payload_hash,
    ))


def _results(connection, effect_id):
    return connection.execute(sa.select(
        external_effect_attempt.c.attempt_no, external_effect_attempt.c.state,
        external_effect_result.c.outcome, external_effect_result.c.failure_category,
        external_effect_result.c.retry_disposition,
    ).join(
        external_effect_result, external_effect_result.c.attempt_id == external_effect_attempt.c.id,
    ).where(external_effect_attempt.c.effect_id == effect_id).order_by(
        external_effect_attempt.c.attempt_no,
    )).all()


def _finalize(engine, grant, result):
    with engine.begin() as connection:
        return finalize_effect(connection, grant=grant, result=result)


def _assert_database_waiter(connection, waiter_pid):
    winner_pid = connection.scalar(sa.func.pg_backend_pid().select())
    deadline = monotonic() + 5
    while monotonic() < deadline:
        blockers = connection.scalar(sa.func.pg_blocking_pids(waiter_pid).select())
        if winner_pid in blockers:
            return
        connection.exec_driver_sql("SELECT pg_sleep(0.01)")
    pytest.fail(f"backend {waiter_pid} did not wait on backend {winner_pid}")


def test_full_identity_payload_and_same_binding_replay(engine, subject):
    _, invoice_id, revision_id, _, config_id = subject
    first = _new_effect(engine, subject)
    identity = {
        "domain": "invoiceflow.sheets-effect.v1",
        "version": 1,
        "value": {
            "destination": {
                "integration_configuration_id": str(config_id),
                "spreadsheet_id": "sheet",
                "worksheet_id": "tab",
                "invoice_id": str(invoice_id),
            },
            "approved_revision_id": str(revision_id),
            "mapping_version": 1,
        },
    }
    assert first == sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with engine.begin() as connection:
        duplicate = _intent(connection, subject)
        assert not duplicate.created and duplicate.reason is None
        assert duplicate.effect["effect_id"] == first
        assert duplicate.effect["configuration_version"] == 1
        payload = {
            "domain": "invoiceflow.sheets-effect-payload.v1",
            "version": 1,
            "value": {
                "invoice_id": str(invoice_id), "revision_id": str(revision_id),
                "mapping_version": 1, "column_mapping": MAPPING,
                "fields": {
                    "vendor_name": "Acme", "invoice_number": "A-1",
                    "invoice_date": "2026-08-30", "currency": "USD", "total": "12.00",
                },
            },
        }
        assert duplicate.effect["payload_hash"] == sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
        ).hexdigest()
        assert connection.scalar(sa.select(sa.func.count()).select_from(external_effect).where(
            external_effect.c.invoice_id == invoice_id,
        )) == 1



def test_approved_pointer_survives_new_candidate_and_exact_duplicate_disposition(engine, subject):
    actor_id, invoice_id, revision_id, workspace_id, _ = subject
    with engine.begin() as connection:
        candidate = _revise(connection, subject, approve=False)
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        context = approved_context(connection, row)
        assert context.revision_id == revision_id and context.eligible
        assert approved_context(connection, row, revision_id=candidate).reason == "REVISION_NOT_APPROVED"
        connection.execute(sa.insert(validation_finding).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=revision_id,
            finding_type="possible_duplicate", severity="error", blocking=True,
            evidence_hash="a" * 64, message="possible duplicate",
        ))
        disposition = dict(
            invoice_id=invoice_id, revision_id=revision_id, actor_id=actor_id,
            resolution="mark_distinct", reason="Independent purchase",
        )
        connection.execute(sa.insert(duplicate_disposition).values(
            id=uuid4(), duplicate_evidence_hash="b" * 64, **disposition,
        ))
        assert _intent(connection, subject).reason == "DUPLICATE_UNRESOLVED"
        connection.execute(sa.insert(duplicate_disposition).values(
            id=uuid4(), duplicate_evidence_hash="a" * 64, **disposition,
        ))
        effect_id = _intent(connection, subject).effect["effect_id"]
    grant = _claim(engine, effect_id)
    assert grant.revision_id == revision_id
    assert grant.revision_sequence == 1


def test_mismatched_payload_does_not_replace_cancelled_same_identity(engine, subject):
    first = _new_effect(engine, subject)
    with engine.begin() as connection:
        assert _change_config(connection, subject, mode="mock") == (first,)
        stale = _intent(connection, subject)
        assert stale.reason == "STATE_CONFLICT" and stale.effect is None
        assert _effect(connection, first)["state"] == "cancelled"
        assert _effect(connection, first)["configuration_version"] == 1
        assert _change_config(connection, subject, mode="mock", mapping={
            **MAPPING, "total": "different-header",
        }) == ()
        assert _intent(connection, subject).reason == "STATE_CONFLICT"
        assert _effect(connection, first)["state"] == "cancelled"
        assert _change_config(connection, subject, mode="mock", worksheet="other") == ()
        replacement = _intent(connection, subject)
        assert replacement.created and replacement.effect["effect_id"] != first
    assert _claim(engine, first) is None


def test_cross_revision_approval_and_intent_commit_during_claim(engine, subject):
    _, invoice_id, _, _, _ = subject
    first = _new_effect(engine, subject)
    grant = _claim(engine, first)
    assert grant.lease_expires_at - grant.started_at == timedelta(seconds=60)
    with engine.begin() as connection:
        second_revision = _revise(connection, subject, approve=True)
        result = _intent(connection, subject, revision_id=second_revision)
        assert result.created
        second = result.effect["effect_id"]
        assert grant.destination_id == result.effect["destination_id"]
    with engine.begin() as connection:
        assert connection.scalar(sa.select(invoice.c.approved_revision_id).where(
            invoice.c.id == invoice_id,
        )) == second_revision
        assert _effect(connection, first)["state"] == "claimed"
        assert _effect(connection, second)["state"] == "intended"
        assert second not in due_effect_ids(connection, limit=100)
        assert claim_effect(connection, effect_id=second) is None
        assert connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == second,
        )) == 0
    assert _finalize(engine, grant, EffectWriteResult(
        remote_invoice_id=grant.invoice_id, remote_revision_id=grant.revision_id,
        remote_effect_id=grant.effect_id, remote_payload_hash=grant.payload_hash,
    ))
    barrier = Barrier(2, timeout=8)

    def contender():
        with engine.begin() as connection:
            backend_pid = connection.scalar(sa.func.pg_backend_pid().select())
            barrier.wait()
            return backend_pid, claim_effect(connection, effect_id=second)

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(contender) for _ in range(2)]
        results = [item.result(timeout=10) for item in contenders]
    assert len({pid for pid, _ in results}) == 2
    winner, = [candidate for _, candidate in results if candidate is not None]
    assert winner.attempt_no == 1
    assert winner.effect_id == second
    assert winner.revision_id == second_revision
    assert winner.revision_sequence == 2
    with engine.connect() as connection:
        roundtrip = connection.execute(sa.select(
            external_effect_result.c.remote_invoice_id,
            external_effect_result.c.remote_revision_id,
            external_effect_result.c.remote_effect_id,
            external_effect_result.c.remote_payload_hash,
        ).where(external_effect_result.c.effect_id == first)).one()
        assert roundtrip == (grant.invoice_id, grant.revision_id, first, grant.payload_hash)
        assert connection.execute(sa.select(
            external_effect.c.effect_id, external_effect.c.state,
        ).where(external_effect.c.destination_id == grant.destination_id).order_by(
            external_effect.c.state,
        )).all() == [(second, "claimed"), (first, "succeeded")]


@pytest.mark.parametrize("state", ["ambiguous", "reconciling", "conflict"])
def test_remote_risk_fences_same_row_and_leaves_different_target_available(engine, subject, state):
    first = _new_effect(engine, subject)
    grant = _claim(engine, first)
    category = "REMOTE_CONFLICT" if state == "conflict" else "AMBIGUOUS"
    assert _finalize(engine, grant, EffectWriteResult(category))
    with engine.begin() as connection:
        if state == "reconciling":
            # T22 owns the separate read-only recovery transition.
            connection.execute(sa.update(external_effect).where(
                external_effect.c.effect_id == first,
            ).values(state=state))
        second_revision = _revise(connection, subject, approve=True)
        second = _intent(connection, subject, revision_id=second_revision).effect["effect_id"]
        assert claim_effect(connection, effect_id=second) is None
        assert _effect(connection, second)["state"] == "intended"
    with engine.begin() as connection:
        assert _change_config(connection, subject, mode="mock", worksheet="other") == (second,)
        different_target = _intent(connection, subject, revision_id=second_revision).effect["effect_id"]
        assert _effect(connection, first)["state"] == state
    assert _claim(engine, different_target) is not None


@pytest.mark.parametrize("mode", ["disabled", "mock"])
@pytest.mark.parametrize("claim_wins", [False, True])
def test_configuration_change_serializes_with_claim(engine, subject, mode, claim_wins):
    effect_id = _new_effect(engine, subject)
    contender_pid = Queue()

    def contend():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '8s'")
            contender_pid.put(connection.scalar(sa.func.pg_backend_pid().select()))
            if claim_wins:
                return _change_config(connection, subject, mode=mode)
            return claim_effect(connection, effect_id=effect_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as connection:
            if claim_wins:
                grant = claim_effect(connection, effect_id=effect_id)
                assert grant is not None
            else:
                assert _change_config(connection, subject, mode=mode) == (effect_id,)
            competing = pool.submit(contend)
            _assert_database_waiter(connection, contender_pid.get(timeout=8))
        assert competing.result(timeout=10) == (() if claim_wins else None)
    with engine.connect() as connection:
        persisted = _effect(connection, effect_id)
        assert persisted["state"] == ("claimed" if claim_wins else "cancelled")
        attempts = connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == effect_id,
        ))
        assert attempts == int(claim_wins)
    if claim_wins:
        assert grant.configuration_version == 1
        assert _finalize(engine, grant, EffectWriteResult())
    else:
        assert _claim(engine, effect_id) is None


def test_retry_wait_preserves_backoff_and_attempt_budget(engine, subject):
    actor_id, invoice_id, _, workspace_id, _ = subject
    effect_id = _new_effect(engine, subject)
    for attempt_no, delay in enumerate((5, 30, None), start=1):
        grant = _claim(engine, effect_id)
        assert grant.attempt_no == attempt_no
        assert _finalize(engine, grant, EffectWriteResult("TRANSIENT"))
        with engine.begin() as connection:
            persisted = _effect(connection, effect_id)
            row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
            if delay is None:
                assert persisted["state"] == "failed_permanent"
                assert retry_block_reason(connection, row, persisted) == "RETRY_BUDGET_EXHAUSTED"
                break
            scheduled_at = persisted["next_attempt_at"]
            assert delay <= (scheduled_at - persisted["updated_at"]).total_seconds() <= delay + 1
            assert retry_block_reason(connection, row, persisted) is None
            assert schedule_effect_retry(
                connection, workspace_id=workspace_id, invoice_id=invoice_id,
                effect_id=effect_id, actor_id=actor_id,
                operator_reason="Confirmed that the synthetic destination did not change",
            ) is None
            assert _effect(connection, effect_id)["next_attempt_at"] == scheduled_at
            assert claim_effect(connection, effect_id=effect_id) is None
            connection.execute(sa.update(external_effect).where(
                external_effect.c.effect_id == effect_id,
            ).values(next_attempt_at=sa.func.clock_timestamp()))
    assert _claim(engine, effect_id) is None
    with engine.connect() as connection:
        assert _results(connection, effect_id) == [
            (1, "failed_retryable", "failed_retryable", "TRANSIENT", "retry"),
            (2, "failed_retryable", "failed_retryable", "TRANSIENT", "retry"),
            (3, "failed_permanent", "failed_permanent", "TRANSIENT", "operator_action"),
        ]


@pytest.mark.parametrize("category", ["AUTHENTICATION", "PERMISSION", "MAPPING", "TRANSIENT"])
def test_classified_failure_preserves_approval_and_rejects_wrong_or_replayed_token(engine, subject, category):
    _, invoice_id, revision_id, _, _ = subject
    effect_id = _new_effect(engine, subject)
    grant = _claim(engine, effect_id)
    assert not _finalize(engine, replace(grant, attempt_token=uuid4()), EffectWriteResult())
    with engine.begin() as connection:
        assert _results(connection, effect_id) == []
        if category == "TRANSIENT":
            assert _change_config(connection, subject) == ()
    assert _finalize(engine, grant, EffectWriteResult(category))
    assert not _finalize(engine, grant, EffectWriteResult())
    with engine.connect() as connection:
        assert _results(connection, effect_id) == [
            (1, "failed_permanent", "failed_permanent", category, "operator_action"),
        ]
        assert connection.scalar(sa.select(invoice.c.approved_revision_id).where(
            invoice.c.id == invoice_id,
        )) == revision_id


def test_old_transient_finalizes_after_newer_approval_without_rescheduling(engine, subject):
    first = _new_effect(engine, subject)
    grant = _claim(engine, first)
    with engine.begin() as connection:
        second_revision = _revise(connection, subject, approve=True)
        second = _intent(connection, subject, revision_id=second_revision).effect["effect_id"]
    assert _finalize(engine, grant, EffectWriteResult("TRANSIENT"))
    with engine.connect() as connection:
        assert _effect(connection, first)["state"] == "failed_permanent"
        assert _effect(connection, first)["next_attempt_at"] is None
    assert _claim(engine, first) is None
    assert _claim(engine, second) is not None


def test_unverified_live_intents_are_durable_but_cannot_be_claimed(engine, subject):
    _, _, _, workspace_id, config_id = subject
    with engine.begin() as connection:
        _change_config(connection, subject, mode="live")
        effect_id = _intent(connection, subject).effect["effect_id"]
        assert _effect(connection, effect_id)["state"] == "intended"
        assert effect_id not in due_effect_ids(connection, limit=100)
        assert claim_effect(connection, effect_id=effect_id) is None
        now = connection.scalar(sa.select(sa.func.clock_timestamp()))
        scope = {"workspace_id": workspace_id, "configuration_id": config_id, "configuration_version": 2}
        verified = {"state": "verified", "verified_at": now}
        all_checks = {
            "evidence_scopes_completed": sorted(SHEETS_VERIFICATION_SCOPES),
            "credentialed_checks": sorted(SHEETS_CREDENTIAL_CHECKS),
            "deterministic_fault_checks": sorted(SHEETS_FAULT_CHECKS),
        }

        def add_verification(offset, values):
            connection.execute(sa.insert(sheets_verification).values(
                id=uuid4(), created_at=now + timedelta(seconds=offset), **scope, **values,
            ))

        add_verification(0, verified)
        assert effect_id not in due_effect_ids(connection, limit=100, mode="live")
        assert claim_effect(connection, effect_id=effect_id, mode="live") is None
        malformed = all_checks | {"credentialed_checks": [*all_checks["credentialed_checks"], False]}
        add_verification(1, verified | malformed)
        assert effect_id not in due_effect_ids(connection, limit=100, mode="live")
        assert claim_effect(connection, effect_id=effect_id, mode="live") is None

        add_verification(2, verified | all_checks)
        assert effect_id in due_effect_ids(connection, limit=100)
        assert effect_id not in due_effect_ids(connection, limit=100, mode="mock")
        assert effect_id in due_effect_ids(connection, limit=100, mode="live")
        assert claim_effect(connection, effect_id=effect_id, mode="mock") is None
        add_verification(3, {"state": "live_verification_pending"})
        assert effect_id not in due_effect_ids(connection, limit=100, mode="live")
        assert claim_effect(connection, effect_id=effect_id, mode="live") is None
        assert _effect(connection, effect_id)["state"] == "intended"
        connection.execute(sa.update(sheets_verification).where(
            sheets_verification.c.configuration_id == config_id,
            sheets_verification.c.state == "live_verification_pending",
        ).values(**verified, **all_checks))
    grant = _claim(engine, effect_id)
    assert grant.mode == "live"
    assert grant.configuration_version == 2


@pytest.mark.parametrize("success", ["acknowledged", "reconciled"])
def test_live_grant_freezes_latest_success_with_historical_mapping_and_approval(engine, subject, success):
    actor_id, invoice_id, _, workspace_id, _ = subject
    with engine.begin() as connection:
        _verified_live_config(connection, subject)
    _acknowledge(engine, _claim(engine, _new_effect(engine, subject)))

    with engine.begin() as connection:
        previous_revision_id = _revise(connection, subject, approve=True)
        _verified_live_config(connection, subject, mapping=MAPPING | {"vendor_name": "Old vendor"}, mapping_version=2)
        previous_effect_id = _intent(connection, subject, revision_id=previous_revision_id).effect["effect_id"]
    previous = _claim(engine, previous_effect_id)
    assert previous is not None
    expected_cells = {
        "invoice_id": str(invoice_id), "Old vendor": "Acme", "invoice_number": "A-2",
        "invoice_date": "2026-08-30", "due_date": None, "currency": "USD",
        "subtotal": None, "tax": None, "total": "12.00",
        "approved_at": previous.approved_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "_invoiceflow_invoice_id": str(invoice_id),
        "_invoiceflow_revision_id": str(previous_revision_id),
        "_invoiceflow_effect_id": previous_effect_id,
    }
    if success == "acknowledged":
        _acknowledge(engine, previous)
    else:
        assert _finalize(engine, previous, EffectWriteResult("AMBIGUOUS"))
        with engine.begin() as connection:
            read_id = schedule_ambiguous(connection, effect_id=previous_effect_id)
            assert read_id is not None
        with engine.begin() as connection:
            read = claim_reconciliation(connection, read_id)
            assert read is not None
        with engine.begin() as connection:
            assert begin_reconciliation_read(connection, read)
        with engine.begin() as connection:
            assert finish_reconciliation(connection, read, SheetsReadResult(rows=(SheetsRow(
                invoice_id, previous_revision_id, previous_effect_id, previous.payload_hash, expected_cells,
            ),)))

    with engine.begin() as connection:
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        _approve(connection, invoice_id, previous_revision_id, actor_id, version=row["state_version"])
        assert approved_context(connection, row).approved_at > previous.approved_at
        current_revision_id = _revise(connection, subject, approve=True, sequence=3)
        _verified_live_config(connection, subject, mapping_version=3)
        effect_id = _intent(connection, subject, revision_id=current_revision_id).effect["effect_id"]

    current = _claim(engine, effect_id)
    assert current is not None and current.revision_sequence == 3
    assert current.column_mapping["vendor_name"] == "vendor_name"
    known = current.known_predecessor
    assert known is not None
    assert (known.invoice_id, known.revision_id, known.effect_id, known.payload_hash) == (
        invoice_id, previous_revision_id, previous_effect_id, previous.payload_hash,
    )
    assert known.cells == expected_cells


@pytest.mark.parametrize("history", ["mock", "other_worksheet", "failed", "cancelled"])
def test_live_grant_ignores_irrelevant_history(engine, subject, history):
    if history != "mock":
        with engine.begin() as connection:
            _verified_live_config(connection, subject, worksheet="other" if history == "other_worksheet" else "tab")
    previous = _new_effect(engine, subject)
    if history in ("mock", "other_worksheet"):
        _acknowledge(engine, _claim(engine, previous))
    elif history == "failed":
        assert _finalize(engine, _claim(engine, previous), EffectWriteResult("PERMISSION"))

    with engine.begin() as connection:
        current_revision = _revise(connection, subject, approve=True)
        _verified_live_config(connection, subject)
        effect_id = _intent(connection, subject, revision_id=current_revision).effect["effect_id"]
        if history == "cancelled":
            assert _effect(connection, previous)["state"] == "cancelled"

    current = _claim(engine, effect_id)
    assert current is not None
    assert current.known_predecessor is None


@pytest.mark.parametrize("history", ["equal_revision", "newer_revision", "invalid_hash", "missing_approval", "unproven_success"])
def test_live_grant_blocks_unusable_latest_success_before_creating_attempt(engine, subject, monkeypatch, history):
    actor_id, invoice_id, first_revision_id, _, _ = subject
    invalid_history = history in ("invalid_hash", "missing_approval", "unproven_success")
    with engine.begin() as connection:
        _verified_live_config(connection, subject)
    if invalid_history:
        _acknowledge(engine, _claim(engine, _new_effect(engine, subject)))
    with engine.begin() as connection:
        previous_revision = first_revision_id
        if history != "equal_revision":
            previous_revision = _revise(connection, subject, approve=True)
        with monkeypatch.context() as old_writer:
            if history == "invalid_hash":
                payload_hash = effects_repo._payload_hash

                def obsolete_payload_hash(binding, mapping, fields):
                    if binding.approved_revision_id == str(previous_revision):
                        return "0" * 64
                    return payload_hash(binding, mapping, fields)

                old_writer.setattr(effects_repo, "_payload_hash", obsolete_payload_hash)
            previous_effect_id = _intent(connection, subject, revision_id=previous_revision).effect["effect_id"]
            if history == "unproven_success":
                connection.execute(sa.update(external_effect).where(
                    external_effect.c.effect_id == previous_effect_id,
                ).values(state="succeeded"))
            else:
                previous = claim_effect(connection, effect_id=previous_effect_id)
    if history != "unproven_success":
        _acknowledge(engine, previous)

    with engine.begin() as connection:
        if invalid_history:
            current_revision = _revise(connection, subject, approve=True, sequence=3)
        else:
            current_revision = first_revision_id
            if history == "newer_revision":
                version = connection.scalar(sa.select(invoice.c.state_version).where(invoice.c.id == invoice_id))
                _approve(connection, invoice_id, current_revision, actor_id, version=version)
        _verified_live_config(connection, subject, mapping_version=2)
        effect_id = _intent(connection, subject, revision_id=current_revision).effect["effect_id"]

    if history == "missing_approval":
        frozen_approved_at = effects_repo._frozen_approved_at

        def missing_previous_approval(connection, effect):
            if effect["effect_id"] == previous_effect_id:
                return None
            return frozen_approved_at(connection, effect)

        monkeypatch.setattr(effects_repo, "_frozen_approved_at", missing_previous_approval)
    assert _claim(engine, effect_id) is None
    with engine.begin() as connection:
        effect = _effect(connection, effect_id)
        assert (effect["state"], effect["current_attempt_no"]) == ("intended", 0)
        assert connection.scalar(sa.select(sa.func.count()).select_from(external_effect_attempt).where(
            external_effect_attempt.c.effect_id == effect_id,
        )) == 0


def test_intent_freezes_its_approval_timestamp_across_a_later_decision(engine, subject):
    actor_id, invoice_id, revision_id, workspace_id, _ = subject
    first = _new_effect(engine, subject)
    with engine.begin() as connection:
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        original = approved_context(connection, row)
        _approve(connection, invoice_id, revision_id, actor_id, version=2)
        assert approved_context(connection, row).decision_id != original.decision_id
        assert _intent(connection, subject).effect["effect_id"] == first
    grant = _claim(engine, first)
    assert grant.approved_at == original.approved_at


def test_claim_reads_legacy_approval_created_intent(engine, subject):
    _, invoice_id, revision_id, workspace_id, config_id = subject
    with engine.begin() as connection:
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        context = approved_context(connection, row)
        binding = SheetsEffectBinding(
            SheetsDestinationIdentity(str(config_id), "sheet", "tab", str(invoice_id)),
            str(revision_id), 1, 1,
        )
        destination_id = uuid4()
        destination_values = dict(
            workspace_id=workspace_id, invoice_id=invoice_id, configuration_id=config_id,
            spreadsheet_id="sheet", worksheet_id="tab",
        )
        connection.execute(sa.insert(sheets_destination).values(id=destination_id, **destination_values))
        connection.execute(sa.insert(external_effect).values(
            effect_id=binding.effect_id, revision_id=revision_id, configuration_version=1,
            destination_id=destination_id, mapping_version=1,
            payload_hash=sheets_payload_hash({
                "invoice_id": str(invoice_id), "revision_id": str(revision_id), "mapping_version": 1,
                "column_mapping": MAPPING, "fields": context.fields,
            }),
            **destination_values,
        ))
    grant = _claim(engine, binding.effect_id)
    assert grant.approved_at == context.approved_at


def test_claim_rollback_and_expiry_after_lock_wait(engine, subject, monkeypatch):
    _, invoice_id, revision_id, workspace_id, _ = subject
    effect_id = _new_effect(engine, subject)
    with engine.connect() as connection:
        with connection.begin() as tx:
            assert claim_effect(connection, effect_id=effect_id) is not None
            tx.rollback()
    with engine.connect() as connection:
        assert effect_id in due_effect_ids(connection, limit=100)
        assert _effect(connection, effect_id)["current_attempt_no"] == 0

    monkeypatch.setattr("app.persistence.repositories.effects._LEASE", timedelta(seconds=2))
    grant = _claim(engine, effect_id)
    contender_pid = Queue()

    def finalize_before_deadline():
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '8s'")
            now = connection.scalar(sa.func.transaction_timestamp().select())
            assert now < grant.lease_expires_at
            contender_pid.put(connection.scalar(sa.func.pg_backend_pid().select()))
            return finalize_effect(connection, grant=grant, result=EffectWriteResult())

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as connection:
            lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
            competing = pool.submit(finalize_before_deadline)
            _assert_database_waiter(connection, contender_pid.get(timeout=8))
            connection.execute(sa.text("SELECT pg_sleep_until(:deadline)"),
                               {"deadline": grant.lease_expires_at})
        assert not competing.result(timeout=10)
    with engine.begin() as connection:
        assert not expire_effect_claim(connection, effect_id=effect_id)
        assert _results(connection, effect_id) == [
            (1, "ambiguous", "ambiguous", "AMBIGUOUS", "reconcile"),
        ]
        assert connection.scalar(sa.select(invoice.c.approved_revision_id).where(
            invoice.c.id == invoice_id,
        )) == revision_id
        assert connection.execute(sa.text(
            "SELECT action, result, effect_id FROM audit_event "
            "WHERE effect_id = :id AND action = 'effect.grant_expired'",
        ), {"id": effect_id}).one() == ("effect.grant_expired", "ambiguous", effect_id)
    assert not _finalize(engine, grant, EffectWriteResult())


def test_expired_grant_remains_owned_by_read_only_recovery(engine, subject, monkeypatch):
    effect_id = _new_effect(engine, subject)
    monkeypatch.setattr("app.persistence.repositories.effects._LEASE", timedelta(milliseconds=50))
    grant = _claim(engine, effect_id)
    with engine.begin() as connection:
        connection.execute(sa.text("SELECT pg_sleep_until(:deadline)"),
                           {"deadline": grant.lease_expires_at})
        assert effect_id in expired_effect_ids(connection, limit=100)
        assert expire_effect_claim(connection, effect_id=effect_id)
        assert effect_id not in due_effect_ids(connection, limit=100)
        assert effect_id not in expired_effect_ids(connection, limit=100)
        assert _effect(connection, effect_id)["state"] == "ambiguous"
        assert _results(connection, effect_id)[0][3:] == ("AMBIGUOUS", "reconcile")
    assert _claim(engine, effect_id) is None
