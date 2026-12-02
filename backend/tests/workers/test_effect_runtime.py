"""PostgreSQL authority and real Huey delivery with a controlled Sheets adapter."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from huey import PostgresHuey

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.effects import (
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
)
from app.persistence.models.review import review_decision
from app.persistence.repositories import effects
from app.persistence.repositories.effects import EffectGrant, EffectWriteResult, claim_effect, create_effect_intent
from app.persistence.repositories.invoices import lock_invoice
from app.workers import effect_task
from app.workers.effect_dispatcher import dispatch_due_effects, make_effect_delivery, reap_expired_effect_claims
from app.workers.effect_task import EffectWriteUnavailable, register_effect_consumer
from isolated_postgres import require_test_database_url


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def subject(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE workspace CASCADE")
    actor_id, invoice_id, revision_id, workspace_id, _ = seed_review_invoice(engine)
    config_id = uuid4()
    mapping = {
        name: name
        for name in (
            "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
            "currency", "subtotal", "tax", "total", "approved_at",
        )
    }
    with engine.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(
            id=config_id, workspace_id=workspace_id, current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=config_id, version=1, workspace_id=workspace_id,
            mode="mock", enabled=True, spreadsheet_id="sheet", worksheet_id="tab",
            mapping_version=1, column_mapping=mapping, created_by=actor_id,
        ))
        connection.execute(sa.insert(review_decision).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=revision_id,
            decision="approved_manual", accepted=True, actor_origin="operator",
            actor_id=actor_id, approval_context_version=1,
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            approved_revision_id=revision_id, review_state="approved_manual", state_version=2,
        ))
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        assert row is not None
        intent = create_effect_intent(connection, row, revision_id=revision_id)
        assert intent.created and intent.effect is not None
    return intent.effect["effect_id"], invoice_id, revision_id


@pytest.fixture
def queue_pair():
    queue_name = f"effect-{uuid4().hex}"
    options = dict(dsn=require_test_database_url(), blocking=False, results=False, immediate=False)
    producer, consumer = (PostgresHuey(queue_name, **options) for _ in range(2))
    try:
        yield producer, consumer
    finally:
        producer.storage.close()
        consumer.storage.close()


class Adapter:
    def __init__(self, write: Callable[[EffectGrant, Callable[[], float]], EffectWriteResult]):
        self._write = write

    def write(self, grant: EffectGrant, *, begin_write: Callable[[], float]) -> EffectWriteResult:
        return self._write(grant, begin_write)


def deliver(queue):
    message = queue.dequeue()
    assert message is not None
    queue.execute(message)


def durable_state(engine, effect_id):
    with engine.connect() as connection:
        row = connection.execute(sa.select(external_effect).where(
            external_effect.c.effect_id == effect_id,
        )).mappings().one()
        results = connection.execute(sa.select(external_effect_result).where(
            external_effect_result.c.effect_id == effect_id,
        ).order_by(external_effect_result.c.recorded_at)).mappings().all()
    return row, results


def successful_result(grant):
    return EffectWriteResult(
        remote_invoice_id=grant.invoice_id,
        remote_revision_id=grant.revision_id,
        remote_effect_id=grant.effect_id,
        remote_payload_hash=grant.payload_hash,
    )


def approve_next_revision(engine, subject):
    _, invoice_id, current_revision = subject
    next_revision = uuid4()
    with engine.begin() as connection:
        previous = connection.execute(sa.select(review_decision).where(
            review_decision.c.revision_id == current_revision,
        )).mappings().one()
        workspace_id = connection.scalar(sa.select(invoice.c.workspace_id).where(invoice.c.id == invoice_id))
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        assert row is not None
        fields = connection.scalar(sa.select(extraction_revision.c.fields).where(
            extraction_revision.c.id == current_revision,
        ))
        connection.execute(sa.insert(extraction_revision).values(
            id=next_revision, invoice_id=invoice_id, revision_sequence=2, origin="human",
            fields={**fields, "invoice_number": "A-2"},
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            current_revision_id=next_revision, review_state="review_required", state_version=3,
        ))
        connection.execute(sa.insert(review_decision).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=next_revision,
            decision="approved_manual", accepted=True, actor_origin="operator", actor_id=previous["actor_id"],
            approval_context_version=3,
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            approved_revision_id=next_revision, review_state="approved_manual", state_version=4,
        ))
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        assert row is not None
        intent = create_effect_intent(connection, row, revision_id=next_revision)
        assert intent.created and intent.effect is not None
        return intent.effect["effect_id"], next_revision


def test_duplicate_huey_delivery_and_transport_admission_are_single_use(engine, subject, queue_pair):
    effect_id, invoice_id, revision_id = subject
    producer, consumer = queue_pair
    started, release = Event(), Event()
    calls = []

    def write(grant, begin_write):
        row, results = durable_state(engine, effect_id)
        assert row["state"] == "claimed"
        assert row["current_attempt_token"] == grant.attempt_token
        assert not results
        assert (grant.effect_id, grant.invoice_id, grant.revision_id) == subject
        assert (grant.spreadsheet_id, grant.worksheet_id, grant.configuration_version) == ("sheet", "tab", 1)
        assert grant.fields["invoice_number"] == "A-1"
        assert begin_write() == 15
        calls.append(grant.attempt_token)
        with pytest.raises(EffectWriteUnavailable):
            begin_write()
        started.set()
        assert release.wait(5)
        return successful_result(grant)

    adapter = Adapter(write)
    publish = make_effect_delivery(producer, batch_size=2)
    task = register_effect_consumer(consumer, engine, adapter)
    publish(effect_id)
    assert dispatch_due_effects(engine, consumer, task, batch_size=2) == [effect_id]
    assert dispatch_due_effects(engine, consumer, task, batch_size=2) == []
    first, second = consumer.dequeue(), consumer.dequeue()
    assert first is not None and second is not None
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(consumer.execute, first)
        try:
            assert started.wait(5)
            pool.submit(consumer.execute, second).result(timeout=5)
        finally:
            release.set()
        active.result(timeout=5)
    row, results = durable_state(engine, effect_id)
    assert row["state"] == "succeeded"
    assert row["current_attempt_no"] == len(results) == len(calls) == 1
    assert (results[0]["remote_invoice_id"], results[0]["remote_revision_id"]) == (invoice_id, revision_id)
    assert results[0]["remote_effect_id"] == effect_id


def test_new_revision_can_be_approved_while_older_write_fences_the_same_row(engine, subject, queue_pair):
    first_id, invoice_id, _ = subject
    producer, consumer = queue_pair
    started, release = Event(), Event()
    calls = []

    def write(grant, begin_write):
        begin_write()
        calls.append(grant.effect_id)
        if grant.effect_id == first_id:
            started.set()
            assert release.wait(5)
        return successful_result(grant)

    task = register_effect_consumer(consumer, engine, Adapter(write))
    publish = make_effect_delivery(producer)
    publish(first_id)
    first = consumer.dequeue()
    assert first is not None
    with ThreadPoolExecutor(max_workers=2) as pool:
        active = pool.submit(consumer.execute, first)
        try:
            assert started.wait(5)
            second_id, next_revision = approve_next_revision(engine, subject)
            blocked, results = durable_state(engine, second_id)
            assert blocked["state"] == "intended" and blocked["current_attempt_no"] == 0 and not results
            assert blocked["destination_id"] == durable_state(engine, first_id)[0]["destination_id"]
            with engine.connect() as connection:
                assert connection.scalar(sa.select(invoice.c.approved_revision_id).where(
                    invoice.c.id == invoice_id,
                )) == next_revision
            assert dispatch_due_effects(engine, consumer, task) == []
            publish(second_id)  # Force arrival even though the scan excluded the fenced intent.
            pool.submit(deliver, consumer).result(timeout=5)
            assert calls == [first_id]
            assert durable_state(engine, second_id)[0]["current_attempt_no"] == 0
        finally:
            release.set()
        active.result(timeout=5)
    assert durable_state(engine, first_id)[0]["state"] == "succeeded"
    assert dispatch_due_effects(engine, consumer, task) == [second_id]
    deliver(consumer)
    assert durable_state(engine, second_id)[0]["state"] == "succeeded"
    assert calls == [first_id, second_id]


def test_classified_precommit_failure_is_retried_only_after_due(engine, subject, queue_pair):
    effect_id, _, _ = subject
    producer, consumer = queue_pair
    calls = []

    def write(grant, begin_write):
        calls.append(grant.attempt_no)
        if grant.attempt_no == 1:
            return EffectWriteResult(failure_category="TRANSIENT")
        assert begin_write() == 15
        return successful_result(grant)

    adapter = Adapter(write)
    task = register_effect_consumer(producer, engine, adapter)
    register_effect_consumer(consumer, engine, adapter)
    assert dispatch_due_effects(engine, producer, task) == [effect_id]
    deliver(consumer)
    row, results = durable_state(engine, effect_id)
    assert row["state"] == "retry_wait"
    assert results[0]["failure_category"] == "TRANSIENT"
    assert timedelta(seconds=5) <= row["next_attempt_at"] - results[0]["recorded_at"] <= timedelta(seconds=6)
    producer.enqueue(task.s(effect_id))
    deliver(consumer)
    assert calls == [1]
    with engine.connect() as connection:
        connection.execute(sa.text("SELECT pg_sleep_until(:due)"), {"due": row["next_attempt_at"]})
    assert dispatch_due_effects(engine, producer, task) == [effect_id]
    deliver(consumer)
    row, results = durable_state(engine, effect_id)
    assert row["state"] == "succeeded"
    assert [result["failure_category"] for result in results] == ["TRANSIENT", None]
    assert calls == [1, 2]


@pytest.mark.parametrize("proof", ["exact", "incomplete", "mismatched"])
def test_callback_free_success_requires_exact_read_back(engine, subject, queue_pair, proof):
    effect_id, _, revision_id = subject
    producer, consumer = queue_pair
    lookups = []

    def read_back(grant, _begin_write):
        lookups.append(grant.effect_id)
        observed = successful_result(grant)
        if proof == "incomplete":
            return replace(observed, remote_payload_hash=None)
        if proof == "mismatched":
            return replace(observed, remote_payload_hash="0" * 64)
        return observed

    task = register_effect_consumer(consumer, engine, Adapter(read_back))
    publish = make_effect_delivery(producer)
    publish(effect_id)
    deliver(consumer)
    assert dispatch_due_effects(engine, consumer, task) == []
    row, results = durable_state(engine, effect_id)
    assert lookups == [effect_id]
    assert row["current_attempt_no"] == len(results) == 1
    if proof == "exact":
        assert row["state"] == "succeeded"
        assert results[0]["remote_effect_id"] == effect_id
        assert results[0]["remote_revision_id"] == revision_id
        assert results[0]["remote_payload_hash"] == row["payload_hash"]
    else:
        assert row["state"] == "ambiguous"
        assert results[0]["failure_category"] == "AMBIGUOUS"


def test_unclassified_transport_timeout_is_ambiguous_and_never_republished(engine, subject, queue_pair):
    effect_id, _, revision_id = subject
    producer, consumer = queue_pair
    calls = []

    def write(grant, begin_write):
        begin_write()
        calls.append(grant.effect_id)
        raise TimeoutError("simulated loss of the write response")

    adapter = Adapter(write)
    task = register_effect_consumer(producer, engine, adapter)
    register_effect_consumer(consumer, engine, adapter)
    assert dispatch_due_effects(engine, producer, task) == [effect_id]
    deliver(consumer)
    producer.enqueue(task.s(effect_id))
    deliver(consumer)
    assert dispatch_due_effects(engine, producer, task) == []
    row, results = durable_state(engine, effect_id)
    with engine.connect() as connection:
        approved = connection.scalar(sa.select(invoice.c.approved_revision_id).where(invoice.c.id == row["invoice_id"]))
    assert approved == revision_id
    assert row["state"] == "ambiguous" and row["next_attempt_at"] is None
    assert [result["failure_category"] for result in results] == ["AMBIGUOUS"]
    assert calls == [effect_id]


def test_commit_error_skips_adapter_and_expired_grant_is_recovered(engine, subject, queue_pair, monkeypatch):
    effect_id, _, _ = subject
    producer, consumer = queue_pair
    monkeypatch.setattr(effects, "_LEASE", timedelta(seconds=0.5))

    class LostCommitAcknowledgement:
        @contextmanager
        def begin(self):
            with engine.begin() as connection:
                yield connection
            raise ConnectionError("simulated lost acknowledgement of claim commit")

    adapter = Adapter(lambda *_: pytest.fail("an unconfirmed grant cannot call the adapter"))
    task = register_effect_consumer(producer, engine, adapter)
    worker_task = register_effect_consumer(consumer, LostCommitAcknowledgement(), adapter)
    assert dispatch_due_effects(engine, producer, task) == [effect_id]
    message = consumer.dequeue()
    assert message is not None
    with pytest.raises(ConnectionError, match="lost acknowledgement"):
        worker_task.call_local(*message.args)
    row, results = durable_state(engine, effect_id)
    assert row["state"] == "claimed" and not results
    with engine.connect() as connection:
        connection.execute(sa.text("SELECT pg_sleep_until(:deadline)"), {"deadline": row["lease_expires_at"]})
    assert reap_expired_effect_claims(engine) == [effect_id]
    assert reap_expired_effect_claims(engine) == []
    assert dispatch_due_effects(engine, producer, task) == []
    row, results = durable_state(engine, effect_id)
    with engine.connect() as connection:
        attempt = connection.scalar(sa.select(external_effect_attempt.c.state).where(
            external_effect_attempt.c.effect_id == effect_id,
        ))
    assert row["state"] == attempt == "ambiguous"
    assert [result["failure_category"] for result in results] == ["AMBIGUOUS"]


def test_adapter_preflight_cannot_admit_write_after_lease_deadline(engine, subject, queue_pair, monkeypatch):
    effect_id, _, _ = subject
    producer, consumer = queue_pair
    now = [100.0]
    monkeypatch.setattr(effect_task, "monotonic", lambda: now[0])
    sent = []

    def write(grant, begin_write):
        now[0] += 61
        begin_write()
        sent.append(grant.effect_id)
        return successful_result(grant)

    adapter = Adapter(write)
    task = register_effect_consumer(producer, engine, adapter)
    register_effect_consumer(consumer, engine, adapter)
    assert dispatch_due_effects(engine, producer, task) == [effect_id]
    deliver(consumer)
    row, results = durable_state(engine, effect_id)
    assert not sent
    assert row["state"] == "ambiguous"
    assert [result["failure_category"] for result in results] == ["AMBIGUOUS"]


def test_old_claim_wake_up_cannot_recover_an_already_consumed_token(engine, subject, queue_pair):
    effect_id, _, _ = subject
    producer, consumer = queue_pair
    with engine.begin() as connection:
        grant = claim_effect(connection, effect_id=effect_id)
        assert grant is not None
    adapter = Adapter(lambda *_: pytest.fail("an existing claim cannot be consumed by a queued hint"))
    task = register_effect_consumer(producer, engine, adapter)
    register_effect_consumer(consumer, engine, adapter)
    producer.enqueue(task.s(effect_id))
    deliver(consumer)
    row, results = durable_state(engine, effect_id)
    assert row["state"] == "claimed" and row["current_attempt_token"] == grant.attempt_token
    assert not results
