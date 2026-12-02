"""Mounted reconciliation with a disposable database and synthetic remote state."""

from uuid import uuid4

import sqlalchemy as sa

from api.test_effect_commands import _configure, case, engine, mounted_app
from app.integrations.sheets.mock import MockSheetsAdapter, MockSheetsWriteFault
from app.persistence.models.core import invoice
from app.persistence.models.effects import effect_reconciliation
from app.persistence.models.review import audit_event
from app.persistence.repositories.effect_reconciliation import schedule_ambiguous
from app.persistence.repositories.effects import claim_effect, finalize_effect
from app.workers.effect_reconciliation_task import run_due_reconciliations


def test_explicit_ambiguous_command_shares_automatic_attempt_and_replays_current_effect(engine, case):
    assert case.approve().status_code == 200
    with engine.begin() as connection:
        _configure(connection, case)
    accepted = case.sync()
    assert accepted.status_code == 202
    effect_id = accepted.json()["effect_id"]
    effect_path = f"{case.path}/effects/{effect_id}"
    path = f"{effect_path}/reconcile"
    adapter = MockSheetsAdapter()
    adapter.queue_write_fault(MockSheetsWriteFault.COMMITTED_TIMEOUT)
    with engine.begin() as connection:
        grant = claim_effect(connection, effect_id=effect_id, mode="mock")
        assert grant is not None

    writes = []

    def begin_write():
        writes.append(effect_id)
        return 15

    result = adapter.write(grant, begin_write=begin_write)
    assert result.failure_category == "AMBIGUOUS"
    with engine.begin() as connection:
        assert finalize_effect(connection, grant=grant, result=result)
        automatic = schedule_ambiguous(connection, effect_id=effect_id)
        assert automatic is not None

    rejected = case.client.post(
        path, headers=case.headers(),
        json={"intent": "conflict_recheck", "reason": "The wrong type for current state"},
    )
    assert (rejected.status_code, rejected.json()["code"]) == (409, "RECONCILIATION_NOT_ALLOWED")

    headers = case.headers()
    payload = {"intent": "ambiguous_reconcile", "reason": "Inspect the existing synthetic row"}
    response = case.client.post(path, headers=headers, json=payload)
    assert response.status_code == 202
    assert response.json()["active_reconciliation_intent"] == "ambiguous_reconcile"
    assert response.headers["ETag"] == headers["If-Match"]
    with engine.connect() as connection:
        ids = connection.scalars(sa.select(effect_reconciliation.c.id).where(
            effect_reconciliation.c.effect_id == effect_id,
        )).all()
        assert ids == [automatic]

    assert run_due_reconciliations(engine, lambda _: adapter, mode="mock") >= 1
    assert writes == [effect_id]
    assert case.client.get(effect_path).json()["state"] == "succeeded"
    runs = case.client.get("/api/v1/automation-runs", params={
        "kind": "external_effect", "invoice_id": str(case.invoice),
    }).json()["items"]
    assert [(run["state"], run["failure_category"], run["retry_disposition"]) for run in runs] == [
        ("succeeded", None, "none"),
    ]
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == case.invoice).values(
            state_version=invoice.c.state_version + 1,
        ))
    replay = case.client.post(path, headers=headers, json=payload)
    assert replay.status_code == 202
    assert replay.json()["state"] == "succeeded"
    assert replay.headers["ETag"] == case.client.get(case.path).headers["ETag"]
    assert replay.headers["ETag"] != headers["If-Match"]
    assert payload["reason"] not in replay.text
    assert payload["reason"] not in case.client.get(f"{case.path}/history").text
    with engine.connect() as connection:
        reasons = connection.scalars(sa.select(audit_event.c.safe_detail["operator_reason"].astext).where(
            audit_event.c.invoice_id == case.invoice, audit_event.c.actor_id == case.actor,
            audit_event.c.action == "effect.reconciliation_scheduled",
        )).all()
    assert reasons == [payload["reason"]]

    stale = case.client.post(
        path, headers=headers | {"X-Idempotency-Key": str(uuid4())}, json=payload,
    )
    assert (stale.status_code, stale.json()["code"]) == (412, "REVISION_CONFLICT")
