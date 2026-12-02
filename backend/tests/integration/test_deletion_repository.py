"""Deletion authority tests against the configured disposable PostgreSQL."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from time import monotonic, sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine
from app.documents.local_volume import LocalVolume
from app.persistence.clock import database_now
from app.persistence.models.core import (
    document_asset,
    extraction_revision,
    invoice,
    operator_account,
    workspace,
)
from app.persistence.models.deletion import (
    csv_snapshot,
    csv_snapshot_membership,
    deletion_artifact_target,
    deletion_intent,
    deletion_tombstone,
)
from app.persistence.models.effects import (
    effect_reconciliation,
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
    sheets_destination,
)
from app.persistence.models.processing import processing_attempt, processing_intent, processing_run
from app.persistence.models.review import audit_event, field_evidence
from app.persistence.repositories import csv_snapshots, deletion
from app.persistence.repositories.audit import append_audit_event
from app.workers.artifact_cleanup import remove_csv_artifact


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def actor(engine):
    workspace_id, actor_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(
            sa.insert(operator_account).values(
                id=actor_id, workspace_id=workspace_id, login_name="operator",
                password_hash="synthetic",
            )
        )
    return workspace_id, actor_id


def _invoice(connection, actor, *, document=False):
    workspace_id, _ = actor
    invoice_id, revision_id = uuid4(), uuid4()
    connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id))
    connection.execute(
        sa.insert(extraction_revision).values(
            id=revision_id, invoice_id=invoice_id, revision_sequence=1,
            origin="human", fields={"vendor_name": "Synthetic business content"},
        )
    )
    connection.execute(
        sa.update(invoice).where(invoice.c.id == invoice_id)
        .values(current_revision_id=revision_id)
    )
    if document:
        connection.execute(
            sa.insert(document_asset).values(
                id=uuid4(), invoice_id=invoice_id, storage_key=uuid4(), sha256="a" * 64,
                media_type="application/pdf", byte_size=123, retention_state="retained",
                validation_metadata={"filename": "synthetic.pdf"},
            )
        )
    return invoice_id, revision_id


def _snapshot(connection, actor, members, state, *, registered=True, live=False):
    snapshot_id, storage_key = uuid4(), uuid4() if registered else None
    workspace_id, actor_id = actor
    now = database_now(connection)
    selected_at = now - timedelta(minutes=5)
    expires_at = (
        now + timedelta(minutes=1) if live or state == "ready"
        else now - timedelta(minutes=1)
    )
    token = csv_snapshots.freeze_snapshot(
        connection, snapshot_id=snapshot_id, workspace_id=workspace_id, actor_id=actor_id,
        selection_at=selected_at, expires_at=expires_at,
        selected=[{"invoice_id": key, "revision_id": revision} for key, revision in members],
    )
    if registered:
        csv_snapshots.register_artifact(connection, snapshot_id, storage_key, "b" * 64, 321, now)
    csv_snapshots.set_snapshot_state(connection, snapshot_id, state, now)
    if not live and state != "generating":
        csv_snapshots.release_lease(connection, token, now)
    return snapshot_id, storage_key


def _admit(engine, actor, invoice_id, *, accept_unknown=False):
    workspace_id, actor_id = actor
    request_id = uuid4()
    with engine.begin() as connection:
        row = deletion.lock_invoice_for_deletion(
            connection, workspace_id=workspace_id, invoice_id=invoice_id,
        )
        result = deletion.admit_deletion(
            connection, locked_invoice=row, actor_id=actor_id, deletion_request_id=request_id,
            accept_local_only_if_remote_unknown=accept_unknown,
        )
        assert result["id"] == request_id
    return request_id


def _claim(engine, request_id):
    with engine.begin() as connection:
        return deletion.claim_deletion(
            connection, deletion_request_id=request_id, lease_duration=timedelta(minutes=2),
        )


def _targets(engine, claim):
    with engine.connect() as connection:
        return deletion.deletion_targets(connection, claim)


def _finish(engine, claim, absent_target_ids):
    with engine.begin() as connection:
        return deletion.finish_deletion(
            connection, claim, absent_target_ids=absent_target_ids,
        )


def _finished_run(connection, invoice_id):
    intent_id, run_id, attempt_id = uuid4(), uuid4(), uuid4()
    now = database_now(connection)
    connection.execute(
        sa.insert(processing_intent).values(
            id=intent_id, invoice_id=invoice_id, intent_kind="initial", created_at=now,
        )
    )
    connection.execute(
        sa.insert(processing_run).values(
            id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
            state="succeeded", current_attempt_no=1, finished_at=now,
            created_at=now, updated_at=now,
        )
    )
    connection.execute(
        sa.insert(processing_attempt).values(
            id=attempt_id, invoice_id=invoice_id, processing_intent_id=intent_id,
            processing_run_id=run_id, attempt_no=1, attempt_token=uuid4(),
            state="succeeded", claimed_at=now, finished_at=now,
            lease_expires_at=now + timedelta(seconds=1),
            attempt_deadline_at=now + timedelta(seconds=2),
        )
    )
    return run_id


def _ambiguous_effect(connection, actor, member, *, state="ambiguous"):
    workspace_id, actor_id = actor
    invoice_id, revision_id = member
    configuration_id, destination_id, attempt_id, token, result_id = (uuid4() for _ in range(5))
    effect_id = uuid4().hex + uuid4().hex
    now = database_now(connection) - timedelta(minutes=10)
    binding = dict(
        configuration_id=configuration_id, configuration_version=1,
        destination_id=destination_id, mapping_version=1, spreadsheet_id="synthetic-sheet",
        worksheet_id="synthetic-tab", payload_hash="c" * 64,
    )
    connection.execute(sa.insert(integration_configuration).values(
        id=configuration_id, workspace_id=workspace_id, current_version=1,
    ))
    connection.execute(sa.insert(integration_configuration_version).values(
        configuration_id=configuration_id, workspace_id=workspace_id, version=1,
        mode="mock", enabled=True, spreadsheet_id=binding["spreadsheet_id"],
        worksheet_id=binding["worksheet_id"], mapping_version=1, created_by=actor_id,
        column_mapping={name: name for name in (
            "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
            "currency", "subtotal", "tax", "total", "approved_at",
        )},
    ))
    connection.execute(sa.insert(sheets_destination).values(
        id=destination_id, workspace_id=workspace_id, configuration_id=configuration_id,
        invoice_id=invoice_id, spreadsheet_id=binding["spreadsheet_id"],
        worksheet_id=binding["worksheet_id"],
    ))
    connection.execute(sa.insert(external_effect).values(
        **binding, effect_id=effect_id, workspace_id=workspace_id, invoice_id=invoice_id,
        revision_id=revision_id, created_at=now, updated_at=now,
    ))
    expires_at = now + timedelta(seconds=1)
    connection.execute(sa.insert(external_effect_attempt).values(
        **binding, id=attempt_id, effect_id=effect_id, attempt_no=1, attempt_token=token,
        started_at=now, lease_expires_at=expires_at,
    ))
    connection.execute(sa.update(external_effect).where(external_effect.c.effect_id == effect_id)
        .values(state="claimed", current_attempt_no=1, current_attempt_token=token,
                lease_expires_at=expires_at))
    connection.execute(sa.insert(external_effect_result).values(
        id=result_id, effect_id=effect_id, attempt_id=attempt_id, attempt_token=token,
        outcome="ambiguous", failure_category="AMBIGUOUS", retry_disposition="reconcile",
        recorded_at=now,
    ))
    connection.execute(sa.update(external_effect_attempt).where(external_effect_attempt.c.id == attempt_id)
        .values(state="ambiguous", ended_at=now))
    connection.execute(sa.update(external_effect).where(external_effect.c.effect_id == effect_id)
        .values(state=state, current_attempt_token=None, lease_expires_at=None))
    return effect_id, result_id, now


def _wait_for_lock(engine, waiting_pid, holder_pid):
    with engine.connect() as observer:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            blockers = observer.scalar(sa.text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid})
            if holder_pid in blockers:
                return
            sleep(0.01)
    pytest.fail("expected PostgreSQL backend did not wait for the holder")


def test_all_snapshot_states_keep_targets_until_complete_absence(engine, actor):
    with engine.begin() as connection:
        member = _invoice(connection, actor, document=True)
        other = _invoice(connection, actor)
        asset_key = connection.scalar(
            sa.select(document_asset.c.storage_key).where(document_asset.c.invoice_id == member[0])
        )
        snapshots = {
            state: _snapshot(connection, actor, (member,), state)
            for state in ("ready", "expired", "failed", "invalidated", "generating")
        }
        never_written, _ = _snapshot(connection, actor, (member,), "failed", registered=False)
        unrelated, _ = _snapshot(connection, actor, (other,), "ready")
    request_id = _admit(engine, actor, member[0])
    claim = _claim(engine, request_id)
    targets = _targets(engine, claim)
    assert {target.storage_key for target in targets} == {
        asset_key, *(storage_key for _, storage_key in snapshots.values()),
    }
    snapshot_ids = {snapshot_id for snapshot_id, _ in snapshots.values()} | {never_written}
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(csv_snapshot.c.id, csv_snapshot.c.state)
            .where(csv_snapshot.c.id.in_(snapshot_ids | {unrelated}))
        ).all()
        assert dict(rows) == {
            unrelated: "ready",
            never_written: "failed",
            **{
                key: {"ready": "invalidated", "generating": "expired"}.get(state, state)
                for state, (key, _) in snapshots.items()
            },
        }
        assert (snapshot_ids - {never_written}).isdisjoint(
            csv_snapshots.cleanup_candidates(connection, database_now(connection), batch_size=100)
        )
    assert not _finish(engine, claim, {targets[0].id})
    with engine.connect() as connection:
        assert connection.scalar(
            sa.select(invoice.c.lifecycle).where(invoice.c.id == member[0])
        ) == "deletion_pending"
        assert set(connection.execute(
            sa.select(csv_snapshot_membership.c.csv_snapshot_id)
            .where(csv_snapshot_membership.c.invoice_id == member[0])
        ).scalars()) == snapshot_ids
    assert _finish(engine, claim, {target.id for target in targets})
    with engine.connect() as connection:
        assert not connection.execute(
            sa.select(csv_snapshot_membership).where(
                csv_snapshot_membership.c.csv_snapshot_id.in_(snapshot_ids)
            )
        ).first()
        assert connection.scalar(
            sa.select(csv_snapshot_membership.c.invoice_id)
            .where(csv_snapshot_membership.c.csv_snapshot_id == unrelated)
        ) == other[0]
        tombstone = deletion.read_deletion(
            connection, workspace_id=actor[0], invoice_id=member[0],
            deletion_request_id=request_id,
        )
        assert set(tombstone) == set(deletion_tombstone.c.keys())
        assert tombstone["reason_code"] == "operator_requested"
        assert tombstone["remote_state_unknown"] is False


@pytest.mark.parametrize("kind", ["generation", "download"])
def test_live_snapshot_lease_blocks_admission_without_partial_writes(engine, actor, kind):
    with engine.begin() as connection:
        member = _invoice(connection, actor)
        generation = kind == "generation"
        snapshot_id, _ = _snapshot(
            connection, actor, (member,), "generating" if generation else "ready",
            live=generation,
        )
        if not generation:
            now = database_now(connection)
            csv_snapshots.add_lease(
                connection, snapshot_id, "download", "synthetic", now, now + timedelta(minutes=1),
            )
    with pytest.raises(deletion.DeletionBlocked, match="ACTIVE_WORK"):
        _admit(engine, actor, member[0])
    with engine.connect() as connection:
        assert connection.scalar(sa.select(invoice.c.lifecycle).where(invoice.c.id == member[0])) == "active"
        assert not connection.execute(
            sa.select(deletion_intent).where(deletion_intent.c.invoice_id == member[0])
        ).first()
        assert connection.scalar(
            sa.select(csv_snapshot.c.state).where(csv_snapshot.c.id == snapshot_id)
        ) == ("generating" if generation else "ready")


@pytest.mark.parametrize("first", [0, 1])
def test_shared_snapshot_proof_consumes_both_targets_only_for_that_snapshot(engine, actor, first):
    with engine.begin() as connection:
        members = [_invoice(connection, actor, document=True) for _ in range(2)]
        shared, _ = _snapshot(connection, actor, members, "ready")
        exclusive, _ = _snapshot(connection, actor, (members[1 - first],), "failed")
    claims = [_claim(engine, _admit(engine, actor, member[0])) for member in members]
    before = [_targets(engine, claim) for claim in claims]
    shared_target = next(target for target in before[1 - first] if target.csv_snapshot_id == shared)

    assert _finish(engine, claims[first], {target.id for target in before[first]})
    with engine.connect() as connection:
        assert connection.scalar(sa.select(deletion_artifact_target.c.id).where(
            deletion_artifact_target.c.id == shared_target.id
        )) is None
        assert not connection.execute(sa.select(csv_snapshot_membership).where(
            csv_snapshot_membership.c.csv_snapshot_id == shared
        )).first()
        assert connection.scalar(sa.select(csv_snapshot_membership.c.invoice_id).where(
            csv_snapshot_membership.c.csv_snapshot_id == exclusive
        )) == members[1 - first][0]
    assert _finish(engine, claims[1 - first], {target.id for target in before[1 - first]})


def test_shared_cleanup_waiter_reloads_membership_after_snapshot_lock(engine, actor):
    with engine.begin() as connection:
        members = [_invoice(connection, actor, document=True) for _ in range(2)]
        _snapshot(connection, actor, members, "ready")
    first, second = [_claim(engine, _admit(engine, actor, member[0])) for member in members]
    first_proofs = {target.id for target in _targets(engine, first)}
    second_proofs = {target.id for target in _targets(engine, second)}
    waiter_pid: Queue[int] = Queue()

    def wait_for_shared_snapshot():
        with engine.begin() as connection:
            waiter_pid.put(connection.scalar(sa.text("SELECT pg_backend_pid()")))
            return deletion.finish_deletion(connection, second, absent_target_ids=second_proofs)

    with ThreadPoolExecutor(max_workers=1) as executor, engine.begin() as holder:
        holder_pid = holder.scalar(sa.text("SELECT pg_backend_pid()"))
        assert deletion.finish_deletion(holder, first, absent_target_ids=first_proofs)
        waiting = executor.submit(wait_for_shared_snapshot)
        _wait_for_lock(engine, waiter_pid.get(timeout=5), holder_pid)
        holder.commit()
        assert waiting.result(timeout=5)


def test_new_processing_run_forces_rediscovery_without_locking_under_invoice(engine, actor):
    with engine.begin() as connection:
        invoice_id, _ = _invoice(connection, actor)
    waiter_pid: Queue[int] = Queue()

    def wait_for_invoice():
        with engine.begin() as connection:
            waiter_pid.put(connection.scalar(sa.text("SELECT pg_backend_pid()")))
            return deletion.lock_invoice_for_deletion(
                connection, workspace_id=actor[0], invoice_id=invoice_id,
            )

    with ThreadPoolExecutor(max_workers=1) as executor, engine.begin() as holder:
        holder_pid = holder.scalar(sa.text("SELECT pg_backend_pid()"))
        holder.execute(sa.select(invoice.c.id).where(invoice.c.id == invoice_id).with_for_update())
        waiting = executor.submit(wait_for_invoice)
        _wait_for_lock(engine, waiter_pid.get(timeout=5), holder_pid)
        _finished_run(holder, invoice_id)
        holder.commit()
        with pytest.raises(deletion.DeletionBlocked) as error:
            waiting.result(timeout=5)
        assert error.value.reason == "processing_set_changed"
    claim = _claim(engine, _admit(engine, actor, invoice_id))
    assert _finish(engine, claim, set())


def test_missing_storage_and_database_rollback_replay(engine, actor, tmp_path):
    with engine.begin() as connection:
        member = _invoice(connection, actor, document=True)
        snapshot_id, _ = _snapshot(connection, actor, (member,), "invalidated")
    request_id = _admit(engine, actor, member[0])
    claim = _claim(engine, request_id)
    targets = _targets(engine, claim)
    store = LocalVolume(tmp_path)
    for target in targets:
        assert not store.temporary_path(target.storage_key).exists()
        if target.kind == "csv":
            remove_csv_artifact(store, target.storage_key)
        else:
            assert store.delete(target.storage_key) is False
    proofs = {target.id for target in targets}
    with pytest.raises(RuntimeError, match="simulate interrupted transaction"):
        with engine.begin() as connection:
            assert deletion.finish_deletion(connection, claim, absent_target_ids=proofs)
            raise RuntimeError("simulate interrupted transaction")
    with engine.connect() as connection:
        assert connection.scalar(
            sa.select(csv_snapshot_membership.c.invoice_id)
            .where(csv_snapshot_membership.c.csv_snapshot_id == snapshot_id)
        ) == member[0]
        assert connection.scalar(
            sa.select(invoice.c.lifecycle).where(invoice.c.id == member[0])
        ) == "deletion_pending"
        assert deletion.read_deletion(
            connection, workspace_id=actor[0], invoice_id=member[0], deletion_request_id=request_id,
        )["state"] == "claimed"
    assert _targets(engine, claim) == targets
    with engine.begin() as connection:
        assert deletion.retry_deletion(connection, claim, delay=timedelta())
    replay = _claim(engine, request_id)
    assert replay.lease_token != claim.lease_token
    assert _finish(engine, replay, proofs)


def test_late_token_cannot_clear_targets_after_reclaim(engine, actor):
    with engine.begin() as connection:
        member = _invoice(connection, actor, document=True)
    request_id = _admit(engine, actor, member[0])
    prior = _claim(engine, request_id)
    targets = _targets(engine, prior)
    with engine.begin() as connection:
        connection.execute(sa.update(deletion_intent).where(deletion_intent.c.id == request_id).values(
            created_at=sa.func.clock_timestamp() - sa.text("interval '2 minutes'"),
            lease_expires_at=sa.func.clock_timestamp() - sa.text("interval '1 minute'"),
        ))
    assert request_id in _due(engine)
    current = _claim(engine, request_id)
    assert current.lease_token != prior.lease_token
    assert _targets(engine, prior) is None
    assert not _finish(engine, prior, {target.id for target in targets})
    with engine.begin() as connection:
        assert not deletion.retry_deletion(connection, prior, delay=timedelta())
    assert _targets(engine, current) == targets
    assert _finish(engine, current, {target.id for target in targets})


@pytest.mark.parametrize(
    ("history", "blocked"),
    [
        ("six_reads", None),
        ("window_elapsed", None),
        ("audited_effect", None),
        ("different_result", "reconciliation_required"),
        ("new_read_pending", "reconciliation_pending"),
        ("conflict", "external_conflict"),
    ],
)
def test_local_only_requires_exact_terminal_window_and_ack(engine, actor, history, blocked):
    with engine.begin() as connection:
        member = _invoice(connection, actor)
        state = "conflict" if history == "conflict" else "ambiguous"
        effect_id, result_id, anchor = _ambiguous_effect(connection, actor, member, state=state)
        connection.execute(sa.insert(effect_reconciliation).values(
            id=uuid4(), effect_id=effect_id, intent="ambiguous_reconcile", state="unknown",
            request_id=uuid4() if history == "different_result" else result_id,
            read_count=0 if history == "window_elapsed" else 6,
            created_at=anchor, completed_at=anchor + timedelta(minutes=4),
        ))
        if history == "new_read_pending":
            connection.execute(sa.insert(effect_reconciliation).values(
                id=uuid4(), effect_id=effect_id, intent="ambiguous_reconcile", request_id=uuid4(),
                next_read_at=database_now(connection),
            ))
        if history == "audited_effect":
            audit_id = uuid4()
            append_audit_event(
                connection, event_id=audit_id, workspace_id=actor[0], invoice_id=member[0],
                effect_id=effect_id, actor_origin="system", action="synthetic.effect",
                result="ambiguous", safe_detail={"retained_detail": "must be cleared"},
            )

    if blocked is not None:
        with pytest.raises(deletion.DeletionBlocked) as caught:
            _admit(engine, actor, member[0], accept_unknown=True)
        assert caught.value.reason == blocked
        with engine.connect() as connection:
            assert connection.scalar(
                sa.select(invoice.c.lifecycle).where(invoice.c.id == member[0])
            ) == "active"
        return
    with pytest.raises(deletion.DeletionBlocked) as caught:
        _admit(engine, actor, member[0])
    assert caught.value.reason == "local_only_acknowledgement"
    request_id = _admit(engine, actor, member[0], accept_unknown=True)
    claim = _claim(engine, request_id)
    assert _finish(engine, claim, set())
    with engine.connect() as connection:
        tombstone = deletion.read_deletion(
            connection, workspace_id=actor[0], invoice_id=member[0], deletion_request_id=request_id,
        )
        assert tombstone["remote_state_unknown"] is True
        for table in (
            external_effect_attempt, external_effect_result, effect_reconciliation, external_effect,
        ):
            assert not connection.execute(sa.select(table).where(table.c.effect_id == effect_id)).first()
        if history == "audited_effect":
            row = connection.execute(sa.text(
                "SELECT invoice_id, effect_id, safe_detail FROM audit_event WHERE id = :id"
            ), {"id": audit_id}).one()
            assert row == (None, effect_id, {})


def _due(engine):
    with engine.connect() as connection:
        return deletion.due_deletions(connection)


@pytest.mark.parametrize("attach_run_audit", [False, True], ids=["run_fk_cycle", "audited_run"])
def test_atomic_scrub_removes_mutually_referencing_run_and_attempt(engine, actor, attach_run_audit):
    with engine.begin() as connection:
        invoice_id, revision_id = _invoice(connection, actor, document=True)
        run_id = _finished_run(connection, invoice_id)
        connection.execute(sa.insert(field_evidence).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, field_name="vendor_name",
            evidence={"snippet": "synthetic evidence"},
        ))
        history_id = uuid4()
        append_audit_event(
            connection, event_id=history_id, workspace_id=actor[0], invoice_id=invoice_id,
            actor_id=actor[1], actor_origin="operator", action="synthetic.before_deletion",
            result="accepted", safe_detail={"retained_detail": "must be cleared"},
            run_id=run_id if attach_run_audit else None,
        )
    claim = _claim(engine, _admit(engine, actor, invoice_id))
    assert _finish(engine, claim, {target.id for target in _targets(engine, claim)})
    with engine.connect() as connection:
        assert connection.scalar(sa.select(processing_run.c.id).where(processing_run.c.id == run_id)) is None
        for table in (processing_attempt, processing_intent, field_evidence, extraction_revision, document_asset):
            assert not connection.execute(sa.select(table).where(table.c.invoice_id == invoice_id)).first()
        assert not connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id)).first()
        history = connection.execute(sa.select(audit_event).where(
            audit_event.c.workspace_id == actor[0], audit_event.c.action == "synthetic.before_deletion",
        )).mappings().one()
        assert history["safe_detail"] == {}
        assert history["invoice_id"] is None
        assert connection.scalar(sa.text("SELECT run_id FROM audit_event WHERE id = :id"), {
            "id": history_id,
        }) == (run_id if attach_run_audit else None)
