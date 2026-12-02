"""Mounted reprocessInvoice against the disposable PostgreSQL authority."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.application import reprocess_commands
from app.domain.routing import ReviewRoute, RoutingDecision
from app.domain.validation import ValidationResult
from app.main import app
from app.persistence.models.core import command_receipt, document_asset, extraction_revision, invoice, operator_account
from app.persistence.models.processing import processing_attempt, processing_intent, processing_run
from app.persistence.models.review import review_decision
from app.persistence.repositories.processing import claim_processing_context, publish_candidate, publish_failure
from app.security.passwords import hash_password
from app.workers.claims import claim_processing_run, complete_processing_attempt
from app.workers.huey_app import CallableDeliveryAdapter
from isolated_postgres import require_test_database_url


ORIGIN = "https://reprocess.test"
REASON = "Run the configured extraction again"
SOURCE = b"isolated synthetic source bytes"


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as database:
        yield database


@dataclass(frozen=True)
class InvoiceCase:
    client: TestClient
    actor_id: UUID
    invoice_id: UUID
    revision_id: UUID
    old_run_id: UUID
    workspace_id: UUID
    csrf: str
    source: Path

    @property
    def path(self):
        return f"/api/v1/invoices/{self.invoice_id}"

    def headers(self, *, etag=None, key=None):
        if etag is None:
            etag = self.client.get(self.path).headers["etag"]
        return {"Origin": ORIGIN, "X-CSRF-Token": self.csrf,
                "X-Idempotency-Key": str(key or uuid4()), "If-Match": etag}

    def reprocess(self, *, headers=None, payload=None):
        return self.client.post(
            f"{self.path}/reprocess", headers=self.headers() if headers is None else headers,
            json={"reason": REASON} if payload is None else payload,
        )


@pytest.fixture
def case(engine, monkeypatch, tmp_path: Path):
    actor, invoice_id, revision, workspace, _ = seed_review_invoice(engine)
    asset, intent, run = (uuid4() for _ in range(3))
    password = "synthetic-reprocess-test-password"
    with engine.begin() as connection:
        connection.execute(sa.update(operator_account).where(
            operator_account.c.id == actor,
        ).values(password_hash=hash_password(password)))
        connection.execute(sa.insert(review_decision).values(
            id=uuid4(), invoice_id=invoice_id, revision_id=revision, decision="approved_manual",
            accepted=True, actor_origin="operator", actor_id=actor,
        ))
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            review_state="approved_manual", approved_revision_id=revision,
        ))
        connection.execute(sa.insert(document_asset).values(
            id=asset, invoice_id=invoice_id, storage_key=asset, byte_size=len(SOURCE),
            media_type="application/pdf", sha256=sha256(SOURCE).hexdigest(),
            validation_metadata={}, retention_state="retained",
        ))
        connection.execute(sa.insert(processing_intent).values(id=intent, invoice_id=invoice_id, intent_kind="initial"))
        connection.execute(sa.insert(processing_run).values(id=run, invoice_id=invoice_id, processing_intent_id=intent))
        attempt = claim_processing_run(connection, run)
        assert attempt is not None
        assert complete_processing_attempt(connection, run, attempt.attempt_token).accepted
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", require_test_database_url())
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    with TestClient(app, base_url=ORIGIN) as client:
        source = tmp_path / "documents" / "assets" / str(asset)
        source.write_bytes(SOURCE)
        login = client.post("/api/v1/session/login", headers={"Origin": ORIGIN}, json={
            "operator_identifier": "operator", "password": password,
        })
        assert login.status_code == 200, login.text
        yield InvoiceCase(client, actor, invoice_id, revision, run, workspace, login.json()["csrf_token"], source)


def _runs(connection, case):
    return connection.execute(sa.select(processing_run).where(
        processing_run.c.invoice_id == case.invoice_id,
    ).order_by(processing_run.c.created_at)).all()


def _receipt(connection, case):
    return connection.execute(sa.select(command_receipt).where(
        command_receipt.c.workspace_id == case.workspace_id,
        command_receipt.c.operation == "reprocessInvoice",
    )).one()


def test_reprocess_openapi_lists_frozen_responses_and_automation_run():
    operation = app.openapi()["paths"]["/api/v1/invoices/{invoice_id}/reprocess"]["post"]
    assert operation["operationId"] == "reprocessInvoice"
    assert set(operation["responses"]) == {"202", "400", "401", "403", "404", "409", "412", "500", "503"}
    assert {"INVALID_FIELD", "DATABASE_UNAVAILABLE"} <= set(operation["x-error-codes"])
    receipt = operation["responses"]["202"]
    assert "ETag" in receipt["headers"]
    assert receipt["content"]["application/json"]["schema"]["$ref"].endswith("/AutomationRun")
    unavailable = operation["responses"]["503"]
    assert "Retry-After" not in unavailable.get("headers", {})
    assert unavailable["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorResponse")


def test_real_202_preserves_active_approval_candidate_and_history(engine, case):
    before = case.client.get(case.path)
    response = case.reprocess()
    assert response.status_code == 202, response.text
    data = response.json()
    assert set(data) == {
        "run_id", "invoice_id", "processing_intent_id", "state", "attempts", "created_at", "ended_at", "retry_eligible",
    }
    assert data["invoice_id"] == str(case.invoice_id) and data["run_id"] != str(case.old_run_id)
    assert data["state"] == "pending" and data["attempts"] == [] and data["ended_at"] is None
    assert data["retry_eligible"] == {"allowed": False, "reason_code": "RETRY_NOT_ALLOWED"}
    assert case.client.get(f"/api/v1/automation-runs/{data['run_id']}").json() == data
    current = case.client.get(case.path)
    assert current.headers["etag"] == response.headers["etag"] != before.headers["etag"]
    assert current.json()["current_revision_id"] == current.json()["approved_revision_id"] == str(case.revision_id)
    assert current.json()["state_axes"]["review_state"] == "approved_manual"
    assert case.source.read_bytes() == SOURCE
    with engine.connect() as connection:
        old, new = _runs(connection, case)
        assert old.id == case.old_run_id and old.state == "succeeded"
        assert new.id == UUID(data["run_id"]) and new.processing_intent_id == UUID(data["processing_intent_id"])
        assert connection.scalar(sa.select(processing_intent.c.intent_kind).where(
            processing_intent.c.id == new.processing_intent_id,
        )) == "reprocess"
        attempt = connection.execute(sa.select(processing_attempt).where(
            processing_attempt.c.processing_run_id == case.old_run_id,
        )).one()
        assert attempt.state == "succeeded"
        assert connection.scalar(sa.select(review_decision.c.accepted).where(
            review_decision.c.invoice_id == case.invoice_id,
        )) is True
        receipt = _receipt(connection, case)
        assert (receipt.response_status, receipt.response_identity) == (202, str(new.id))
        audit = connection.execute(sa.text("""
            SELECT run_id, actor_id, actor_origin, safe_detail FROM audit_event
            WHERE invoice_id=:invoice AND action='invoice.reprocessed'
        """), {"invoice": case.invoice_id}).one()
        assert (audit.run_id, audit.actor_id, audit.actor_origin) == (new.id, case.actor_id, "operator")
        assert REASON not in str(audit.safe_detail)


def test_rejected_reprocess_reopens_and_preserves_revision_history(engine, case):
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == case.invoice_id).values(
            lifecycle="rejected", review_state="rejected", approved_revision_id=None,
            state_version=invoice.c.state_version + 1,
        ))
    response = case.reprocess()
    assert response.status_code == 202, response.text
    detail = case.client.get(case.path).json()
    assert detail["state_axes"]["lifecycle"] == "active"
    assert detail["state_axes"]["review_state"] == "not_ready"
    assert detail["approved_revision_id"] is None
    assert detail["current_revision_id"] == str(case.revision_id)
    with engine.connect() as connection:
        assert connection.scalar(sa.select(extraction_revision.c.id).where(
            extraction_revision.c.invoice_id == case.invoice_id,
        )) == case.revision_id
        assert len(_runs(connection, case)) == 2


def test_same_key_replays_original_run_after_new_etag_and_changed_hash_is_rejected(engine, case):
    original = case.headers()
    first = case.reprocess(headers=original)
    assert first.status_code == 202, first.text
    replay = case.reprocess(headers=original, payload={"reason": REASON, "mode": "configured"})
    assert replay.status_code == 202 and replay.json() == first.json()
    assert replay.headers["etag"] == first.headers["etag"]
    mismatch = case.reprocess(headers=original, payload={"reason": "different synthetic reason"})
    assert (mismatch.status_code, mismatch.json()["code"]) == (409, "IDEMPOTENCY_CONFLICT")
    stale = case.reprocess(headers=case.headers(etag=original["If-Match"]))
    assert (stale.status_code, stale.json()["code"]) == (412, "REVISION_CONFLICT")
    assert stale.headers["etag"] == stale.json()["current_etag"] == first.headers["etag"]
    with engine.connect() as connection:
        assert len(_runs(connection, case)) == 2


@pytest.mark.parametrize("guard,status,code", [
    ("missing-source", 409, "SOURCE_NOT_RETAINED"),
    ("deletion-pending", 409, "REPROCESS_NOT_ALLOWED"),
    ("no-session", 401, "SESSION_REQUIRED"),
    ("wrong-origin", 403, "CSRF_INVALID"),
    ("wrong-csrf", 403, "CSRF_INVALID"),
    ("bad-key", 400, "INVALID_FIELD"),
    ("wildcard-etag", 400, "INVALID_FIELD"),
    ("bad-body", 400, "INVALID_FIELD"),
])
def test_reprocess_guard_failures_do_not_create_work(engine, case, guard, status, code):
    if guard in {"missing-source", "deletion-pending"}:
        with engine.begin() as connection:
            if guard == "missing-source":
                connection.execute(sa.update(document_asset).where(document_asset.c.invoice_id == case.invoice_id).values(
                    retention_state="deleted",
                ))
            else:
                connection.execute(sa.update(invoice).where(invoice.c.id == case.invoice_id).values(
                    lifecycle="deletion_pending", state_version=invoice.c.state_version + 1,
                ))
    headers = case.headers()
    if guard == "no-session":
        case.client.cookies.clear()
    elif guard == "wrong-origin":
        headers["Origin"] = "https://other.test"
    elif guard == "wrong-csrf":
        headers["X-CSRF-Token"] = "x" * 45
    elif guard == "bad-key":
        headers["X-Idempotency-Key"] = "invalid"
    elif guard == "wildcard-etag":
        headers["If-Match"] = "*"
    payload = {"reason": "", "mode": "other"} if guard == "bad-body" else None
    rejected = case.reprocess(headers=headers, payload=payload)
    assert (rejected.status_code, rejected.json()["code"]) == (status, code), rejected.text
    with engine.connect() as connection:
        assert len(_runs(connection, case)) == 1


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_requests_serialize_without_duplication(engine, case, same_key):
    etag = case.headers()["If-Match"]
    key = uuid4() if same_key else None
    start = Barrier(2, timeout=5)

    def issue():
        start.wait()
        return case.reprocess(headers=case.headers(etag=etag, key=key))

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = (executor.submit(issue) for _ in range(2))
        responses = [first.result(timeout=15), second.result(timeout=15)]
    assert sorted(response.status_code for response in responses) == ([202, 202] if same_key else [202, 412])
    if same_key:
        assert responses[0].json()["run_id"] == responses[1].json()["run_id"]
    with engine.connect() as connection:
        assert len(_runs(connection, case)) == 2


@pytest.mark.parametrize("old_state", ["pending", "claimed", "retry_wait"])
def test_new_reprocess_supersedes_old_live_run_without_erasing_history(engine, case, old_state):
    first_headers = case.headers()
    first = case.reprocess(headers=first_headers)
    assert first.status_code == 202, first.text
    old_run_id = UUID(first.json()["run_id"])
    context = None
    if old_state != "pending":
        with engine.begin() as connection:
            context = claim_processing_context(connection, old_run_id)
            assert context is not None
            if old_state == "retry_wait":
                assert complete_processing_attempt(
                    connection, old_run_id, context.claim.attempt_token, outcome="retry_wait",
                ).accepted

    replacement = case.reprocess()
    assert replacement.status_code == 202, replacement.text
    assert replacement.json()["run_id"] != str(old_run_id)
    with engine.begin() as connection:
        prior_terminal, superseded, current = _runs(connection, case)
        assert (prior_terminal.id, prior_terminal.state) == (case.old_run_id, "succeeded")
        assert superseded.id == old_run_id and superseded.state == "stale" and superseded.finished_at is not None
        assert superseded.current_attempt_token is None and superseded.lease_expires_at is None
        assert superseded.attempt_deadline_at is None and superseded.next_attempt_at is None
        assert str(current.id) == replacement.json()["run_id"] and current.state == "pending"
        assert claim_processing_run(connection, old_run_id) is None
        if context is not None:
            result = publish_failure(connection, context=context, retryable=True, failure_category="RATE_LIMIT")
            assert result == "stale"
            previous_attempt = connection.execute(sa.select(processing_attempt).where(
                processing_attempt.c.id == context.claim.attempt_id,
            )).one()
            assert previous_attempt.state == ("stale" if old_state == "claimed" else "retry_wait")
            late_candidate = publish_candidate(
                connection, context=context, fields={}, evidence={}, validation=ValidationResult((), True),
                routing=RoutingDecision(ReviewRoute.REVIEW_REQUIRED, ()),
            )
            assert late_candidate.disposition == "stale"
        assert connection.scalar(sa.select(invoice.c.current_revision_id).where(
            invoice.c.id == case.invoice_id,
        )) == case.revision_id
        audit = connection.execute(sa.text("""
            SELECT safe_detail FROM audit_event WHERE run_id=:run AND action='processing.superseded'
        """), {"run": old_run_id}).scalar_one()
        assert audit == {"replacement_run_id": replacement.json()["run_id"]}
    replay = case.reprocess(headers=first_headers)
    assert replay.status_code == 202 and replay.json()["run_id"] == str(old_run_id)
    assert replay.json()["state"] == "stale"


def test_new_live_run_after_snapshot_returns_state_conflict_without_superseding_it(engine, case):
    headers = case.headers()
    started_invoice_lock = Event()
    app_engine = app.state.database_engine
    inserted_run, inserted_intent = uuid4(), uuid4()

    def watch(_connection, _cursor, statement, _params, _context, _many):
        if "FROM invoice" in statement and "FOR UPDATE" in statement and "processing_run" not in statement:
            started_invoice_lock.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with engine.begin() as concurrent:
            concurrent.execute(sa.select(invoice.c.id).where(invoice.c.id == case.invoice_id).with_for_update())
            concurrent.execute(sa.insert(processing_intent).values(
                id=inserted_intent, invoice_id=case.invoice_id, intent_kind="reprocess",
            ))
            concurrent.execute(sa.insert(processing_run).values(
                id=inserted_run, invoice_id=case.invoice_id, processing_intent_id=inserted_intent,
            ))
            sa.event.listen(app_engine, "before_cursor_execute", watch)
            response = executor.submit(case.reprocess, headers=headers)
            assert started_invoice_lock.wait(8)
        try:
            rejected = response.result(timeout=10)
        finally:
            sa.event.remove(app_engine, "before_cursor_execute", watch)
    assert (rejected.status_code, rejected.json()["code"]) == (409, "STATE_CONFLICT")
    assert rejected.headers["etag"] == headers["If-Match"]
    with engine.connect() as connection:
        original, inserted = _runs(connection, case)
        assert original.state == "succeeded"
        assert inserted.id == inserted_run and inserted.state == "pending"
        assert connection.execute(sa.text("""
            SELECT id FROM audit_event WHERE invoice_id=:invoice AND action IN ('invoice.reprocessed','processing.superseded')
        """), {"invoice": case.invoice_id}).first() is None


def test_lost_commit_ack_recovers_original_run_without_reexecuting(engine, case, monkeypatch):
    class LostAck(reprocess_commands.UnitOfWork):
        def commit(self):
            super().commit()
            raise RuntimeError("synthetic committed response loss")

    monkeypatch.setattr(reprocess_commands, "UnitOfWork", LostAck)
    headers = case.headers()
    accepted = case.reprocess(headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert case.reprocess(headers=headers).json() == accepted.json()
    with engine.connect() as connection:
        assert len(_runs(connection, case)) == 2
        assert _receipt(connection, case).response_identity == accepted.json()["run_id"]


def test_database_confirmation_unavailable_returns_safe_infrastructure_error(engine, case, monkeypatch):
    class NoCommit(reprocess_commands.UnitOfWork):
        def commit(self):
            raise RuntimeError("synthetic database acceptance failure")

    monkeypatch.setattr(reprocess_commands, "UnitOfWork", NoCommit)
    response = case.reprocess()
    assert (response.status_code, response.json()["code"]) == (503, "DATABASE_UNAVAILABLE")
    assert "Retry-After" not in response.headers
    with engine.connect() as connection:
        assert len(_runs(connection, case)) == 1
        assert connection.execute(sa.select(command_receipt.c.id).where(
            command_receipt.c.workspace_id == case.workspace_id,
            command_receipt.c.operation == "reprocessInvoice",
        )).first() is None


def test_reprocess_refuses_invoice_in_other_workspace(engine, case):
    _, other_invoice, _, _, _ = seed_review_invoice(engine)
    response = case.client.post(
        f"/api/v1/invoices/{other_invoice}/reprocess", headers=case.headers(), json={"reason": REASON},
    )
    assert (response.status_code, response.json()["code"]) == (404, "INVOICE_NOT_FOUND")
    assert "etag" not in response.headers
    with engine.connect() as connection:
        assert connection.execute(sa.select(processing_run.c.id).where(
            processing_run.c.invoice_id == other_invoice,
        )).first() is None


def test_dispatch_port_observes_committed_receipt_and_run_and_replay_does_not_publish(engine, case, monkeypatch):
    observed = []

    def publish(reservation):
        if reservation.invoice_id != case.invoice_id:
            return
        with engine.connect() as connection:
            receipt = _receipt(connection, case)
            old, new = _runs(connection, case)
            observed.append((receipt.response_identity, receipt.state, new.id, reservation.processing_intent_id))
        raise RuntimeError("synthetic dispatch loss")

    monkeypatch.setattr(app.state, "processing_delivery", CallableDeliveryAdapter(publish), raising=False)
    headers = case.headers()
    response = case.reprocess(headers=headers)
    assert response.status_code == 202, response.text
    data = response.json()
    assert observed == [(data["run_id"], "completed", UUID(data["run_id"]), UUID(data["processing_intent_id"]))]
    replay = case.reprocess(headers=headers)
    assert replay.status_code == 202 and replay.json() == data and len(observed) == 1


@pytest.mark.parametrize("failure_point", ["audit", "receipt"])
def test_reprocess_supersession_rolls_back_if_acceptance_fails(engine, case, monkeypatch, failure_point):
    first = case.reprocess()
    assert first.status_code == 202, first.text
    old_run = UUID(first.json()["run_id"])
    with engine.begin() as connection:
        context = claim_processing_context(connection, old_run)
        assert context is not None
    headers = case.headers()
    if failure_point == "audit":
        original = reprocess_commands.append_audit_event

        def fail_audit(*args, **kwargs):
            if kwargs.get("action") == "invoice.reprocessed":
                raise RuntimeError("synthetic audit failure")
            return original(*args, **kwargs)

        monkeypatch.setattr(reprocess_commands, "append_audit_event", fail_audit)
    else:
        def fail_receipt(*args, **kwargs):
            raise RuntimeError("synthetic receipt failure")

        monkeypatch.setattr(reprocess_commands.CommandReceiptRepository, "complete", fail_receipt)
    with pytest.raises(RuntimeError, match="synthetic (audit|receipt) failure"):
        case.reprocess(headers=headers)
    with engine.connect() as connection:
        _, prior = _runs(connection, case)
        assert (prior.id, prior.state, prior.current_attempt_token) == (old_run, "claimed", context.claim.attempt_token)
        assert connection.scalar(sa.text(
            "SELECT count(*) FROM audit_event WHERE run_id=:run AND action='processing.superseded'"
        ), {"run": old_run}) == 0
        assert connection.scalar(sa.select(sa.func.count()).select_from(command_receipt).where(
            command_receipt.c.workspace_id == case.workspace_id,
            command_receipt.c.idempotency_key == headers["X-Idempotency-Key"],
        )) == 0
    assert case.source.read_bytes() == SOURCE


def test_reprocess_works_with_pre_lifecycle_schema(engine, monkeypatch, tmp_path):
    import os
    import subprocess
    import sys
    from isolated_postgres import sqlalchemy_url
    schema = 'reprocess_legacy_' + uuid4().hex
    assert schema.startswith('reprocess_legacy_') and schema.isidentifier()
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    monkeypatch.setenv('PGOPTIONS', f'-csearch_path={schema}')
    database_url = require_test_database_url()
    subprocess.run([sys.executable, '-m', 'alembic', '-c', str(Path(__file__).resolve().parents[2] / 'alembic.ini'), 'upgrade', '0003_dispatch_generation'],
        cwd=Path(__file__).resolve().parents[2], env=os.environ | {'DATABASE_URL':database_url}, check=True, timeout=60)
    legacy = sa.create_engine(sqlalchemy_url(database_url), connect_args={'options':f'-csearch_path={schema}'})
    try:
        actor, invoice_id, _, workspace_id, _ = seed_review_invoice(legacy)
        asset, intent, run = (uuid4() for _ in range(3))
        password='synthetic-reprocess-test-password'
        with legacy.begin() as connection:
            connection.execute(sa.update(operator_account).where(operator_account.c.id==actor).values(password_hash=hash_password(password)))
            connection.execute(sa.insert(document_asset).values(id=asset, invoice_id=invoice_id, storage_key=asset, byte_size=len(SOURCE), media_type='application/pdf', sha256=sha256(SOURCE).hexdigest(), validation_metadata={}, retention_state='retained'))
            connection.execute(sa.insert(processing_intent).values(id=intent,invoice_id=invoice_id,intent_kind='initial'))
            connection.execute(sa.insert(processing_run).values(id=run,invoice_id=invoice_id,processing_intent_id=intent))
            assert not sa.inspect(connection).has_table('invoice_lifecycle_decision')
        monkeypatch.setenv('INVOICEFLOW_DATABASE_URL',database_url)
        monkeypatch.setenv('INVOICEFLOW_AUTH_WORKSPACE_SLUG',str(workspace_id))
        monkeypatch.setenv('INVOICEFLOW_AUTH_ALLOWED_ORIGINS',ORIGIN)
        monkeypatch.setenv('INVOICEFLOW_DOCUMENT_STORE_ROOT',str(tmp_path/'legacy-documents'))
        with TestClient(app,base_url=ORIGIN) as client:
            login=client.post('/api/v1/session/login',headers={'Origin':ORIGIN},json={'operator_identifier':'operator','password':password})
            assert login.status_code==200
            path=f'/api/v1/invoices/{invoice_id}'
            etag=client.get(path).headers['etag']
            response=client.post(path+'/reprocess',headers={'Origin':ORIGIN,'X-CSRF-Token':login.json()['csrf_token'],'X-Idempotency-Key':str(uuid4()),'If-Match':etag},json={'reason':REASON})
            assert response.status_code==202, response.text
        with legacy.connect() as connection:
            assert connection.scalar(sa.select(processing_run.c.state).where(processing_run.c.id==run))=='stale'
    finally:
        legacy.dispose()
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
