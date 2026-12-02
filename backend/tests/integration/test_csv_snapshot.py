"""Mounted CSV contract and PostgreSQL/storage recovery against isolated synthetic data."""

from __future__ import annotations

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from api.review_fixtures import migrated_engine
from app.application.csv_snapshots import CsvSnapshotError, CsvSnapshotService
from app.application.lifecycle_commands import LifecycleCommandService
from app.application.queries import ReadProjectionService
from app.application.review_commands import ReviewCommandService
from app.documents.local_volume import AssetNotFound, LocalVolume, StorageUnavailable
from app.main import app
from app.persistence.models.core import (
    command_receipt,
    extraction_revision,
    invoice,
    operator_account,
    workspace,
)
from app.persistence.models.deletion import (
    csv_protected_artifact,
    csv_snapshot,
    csv_snapshot_lease,
    csv_snapshot_membership,
)
from app.persistence.models.effects import external_effect
from app.persistence.models.review import (
    duplicate_disposition,
    review_decision,
    validation_finding,
)
from app.security.passwords import hash_password
from app.workers.artifact_cleanup import cleanup_csv_artifacts
from isolated_postgres import (
    CLOSED_DATABASE_URL,
    require_test_database_url,
    sqlalchemy_url,
)


HEADER = (
    b"\xef\xbb\xbfinvoice_id,vendor_name,invoice_number,invoice_date,due_date,"
    b"currency,subtotal,tax,total,approved_at\r\n"
)
PATH = "/api/v1/csv-snapshots"
ORIGIN = "http://localhost:5173"
PASSWORD = "synthetic-csv-login-password"
STAMP = datetime(2026, 8, 30, 12, tzinfo=UTC)
FIELDS = {
    "vendor_name": "Synthetic Co",
    "invoice_number": "A-1",
    "invoice_date": "2026-08-30",
    "currency": "USD",
    "total": "12.00",
}


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture(scope="module")
def volume_root(tmp_path_factory):
    return tmp_path_factory.mktemp("csv-artifacts")


@pytest.fixture(scope="module")
def volume(volume_root):
    return LocalVolume(volume_root)


@pytest.fixture
def actor(engine):
    workspace_id, actor_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id))
        )
        connection.execute(
            sa.insert(operator_account).values(
                id=actor_id,
                workspace_id=workspace_id,
                login_name="operator",
                password_hash=hash_password(PASSWORD),
            )
        )
    return workspace_id, actor_id


def _revision(connection, invoice_id, sequence, fields):
    revision_id = uuid4()
    connection.execute(
        sa.insert(extraction_revision).values(
            id=revision_id,
            invoice_id=invoice_id,
            revision_sequence=sequence,
            origin="human",
            fields=fields,
        )
    )
    return revision_id


def _decision(
    connection,
    actor_id,
    invoice_id,
    revision_id,
    *,
    context=0,
    kind="approved_manual",
    stamp=STAMP,
):
    connection.execute(
        sa.insert(review_decision).values(
            id=uuid4(),
            invoice_id=invoice_id,
            revision_id=revision_id,
            decision=kind,
            accepted=True,
            approval_context_version=context,
            actor_origin="operator",
            actor_id=actor_id,
            created_at=stamp,
        )
    )


def _invoice(
    connection,
    actor,
    *,
    fields=None,
    eligible=True,
    lifecycle="active",
    invoice_id=None,
):
    workspace_id, actor_id = actor
    invoice_id = invoice_id or uuid4()
    connection.execute(
        sa.insert(invoice).values(
            id=invoice_id,
            workspace_id=workspace_id,
            lifecycle=lifecycle,
            review_state="review_required",
            state_version=5,
        )
    )
    revision_id = _revision(connection, invoice_id, 1, FIELDS | (fields or {}))
    connection.execute(
        sa.update(invoice)
        .where(invoice.c.id == invoice_id)
        .values(
            current_revision_id=revision_id,
            approved_revision_id=revision_id if eligible else None,
            review_state="approved_manual" if eligible else "review_required",
        )
    )
    if eligible:
        _decision(connection, actor_id, invoice_id, revision_id)
    return invoice_id, revision_id


def _finding(connection, invoice_id, revision_id, *, kind="missing", resolved=False):
    connection.execute(
        sa.insert(validation_finding).values(
            id=uuid4(),
            invoice_id=invoice_id,
            revision_id=revision_id,
            finding_type=kind,
            severity="error",
            blocking=True,
            message="Synthetic blocking finding",
            evidence_hash="a" * 64,
        )
    )
    if resolved:
        actor_id = connection.scalar(
            sa.select(operator_account.c.id)
            .join(
                invoice,
                invoice.c.workspace_id == operator_account.c.workspace_id,
            )
            .where(invoice.c.id == invoice_id)
        )
        connection.execute(
            sa.insert(duplicate_disposition).values(
                id=uuid4(),
                invoice_id=invoice_id,
                revision_id=revision_id,
                duplicate_evidence_hash="a" * 64,
                resolution="mark_distinct",
                reason="Different synthetic invoices",
                actor_id=actor_id,
            )
        )


def _rows(engine, table, predicate):
    with engine.connect() as connection:
        return connection.execute(sa.select(table).where(predicate)).mappings().all()


def _client(monkeypatch, workspace_id, tmp_path):
    monkeypatch.setenv(
        "INVOICEFLOW_DATABASE_URL", sqlalchemy_url(require_test_database_url())
    )
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path))
    monkeypatch.setenv(
        "INVOICEFLOW_READ_CURSOR_SIGNING_KEY", "synthetic-csv-cursor-signing-key"
    )
    return TestClient(app, base_url="https://localhost")


def _login(client):
    response = client.post(
        "/api/v1/session/login",
        json={"operator_identifier": "operator", "password": PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    return {
        "Origin": ORIGIN,
        "X-CSRF-Token": response.json()["csrf_token"],
        "X-Idempotency-Key": str(uuid4()),
    }


def test_mounted_csv_errors_and_openapi_match(actor, monkeypatch, volume_root):
    snapshot_path = f"{PATH}/{uuid4()}"
    payload = {"scope": "all_current_approved"}
    with _client(monkeypatch, actor[0], volume_root) as client:
        headers = _login(client)
        invalid = client.post(
            PATH, headers=headers | {"X-Idempotency-Key": "invalid"}, json=payload
        )
        assert (invalid.status_code, invalid.json()["code"]) == (400, "INVALID_FIELD")

        unavailable = sa.create_engine(sqlalchemy_url(CLOSED_DATABASE_URL))
        try:
            with monkeypatch.context() as patch:
                patch.setattr(app.state, "database_engine", unavailable)
                errors = (
                    client.post(PATH, headers=headers, json=payload),
                    client.get(snapshot_path),
                    client.get(f"{snapshot_path}/download"),
                )
            for response in errors:
                assert (response.status_code, response.json()["code"]) == (
                    503, "DATABASE_UNAVAILABLE"
                )
                assert int(response.headers["Retry-After"]) >= 1
                assert response.json()["retry"] == {
                    "disposition": "retry_after",
                    "retry_after_seconds": int(response.headers["Retry-After"]),
                }
        finally:
            unavailable.dispose()

        schema = client.get("/openapi.json").json()
        operations = (
            schema["paths"][PATH]["post"],
            schema["paths"][f"{PATH}/{{csv_snapshot_id}}"]["get"],
            schema["paths"][f"{PATH}/{{csv_snapshot_id}}/download"]["get"],
        )
        assert "INVALID_FIELD" in operations[0]["x-error-codes"]
        for operation in operations:
            assert "DATABASE_UNAVAILABLE" in operation["x-error-codes"]
            assert "422" not in operation["responses"]
            assert operation["responses"]["503"]["headers"]["Retry-After"]["schema"] == {
                "type": "integer",
                "minimum": 1,
            }


def test_mounted_snapshot_is_byte_exact_scoped_and_replayable(
    engine, actor, monkeypatch, volume_root
):
    workspace_id, actor_id = actor
    first_id, second_id, legacy_id = sorted((uuid4(), uuid4(), uuid4()))
    with engine.begin() as connection:
        _, first_rev = _invoice(
            connection,
            actor,
            invoice_id=first_id,
            fields={
                "vendor_name": '＝SUM(1,2)\r\n"全角"',
                "invoice_number": "\tcmd",
                "total": "12.5",
            },
        )
        candidate = _revision(connection, first_id, 2, FIELDS | {"total": "999.99"})
        connection.execute(
            sa.update(invoice)
            .where(invoice.c.id == first_id)
            .values(
                current_revision_id=candidate,
                review_state="review_required",
            )
        )
        _finding(connection, first_id, candidate)
        _finding(
            connection, first_id, first_rev, kind="possible_duplicate", resolved=True
        )
        _, second_rev = _invoice(
            connection,
            actor,
            invoice_id=second_id,
            fields={
                "vendor_name": "@Safe",
                "invoice_number": "-123",
                "currency": "JPY",
                "due_date": "2026-09-30",
                "subtotal": "99",
                "tax": "1",
                "total": "100",
            },
        )
        # A positive context wins even when the stored creation ordering disagrees.
        _decision(
            connection,
            actor_id,
            second_id,
            second_rev,
            context=2,
            stamp=STAMP + timedelta(days=1),
        )
        _decision(connection, actor_id, second_id, second_rev, context=3)
        _, legacy_rev = _invoice(
            connection,
            actor,
            invoice_id=legacy_id,
            fields={
                "vendor_name": "+Legacy",
                "invoice_number": "\rcmd",
                "currency": "KWD",
                "total": "1.2",
            },
        )
        _decision(
            connection,
            actor_id,
            legacy_id,
            legacy_rev,
            kind="approved_auto",
            stamp=STAMP - timedelta(days=1),
        )
        _invoice(connection, actor, eligible=False)
        blocked, blocked_revision = _invoice(connection, actor)
        _finding(connection, blocked, blocked_revision)
        for lifecycle in ("rejected", "deletion_pending", "deleted"):
            _invoice(connection, actor, lifecycle=lifecycle)
        foreign_workspace = uuid4()
        connection.execute(
            sa.insert(workspace).values(
                id=foreign_workspace, slug=str(foreign_workspace)
            )
        )
        foreign_actor = uuid4()
        connection.execute(
            sa.insert(operator_account).values(
                id=foreign_actor,
                workspace_id=foreign_workspace,
                login_name="operator",
                password_hash=hash_password(PASSWORD),
            )
        )
        _invoice(connection, (foreign_workspace, foreign_actor))

    workspace_invoices = invoice.c.workspace_id == workspace_id
    before_invoices = {
        row["id"]: row for row in _rows(engine, invoice, workspace_invoices)
    }
    invoice_decisions = review_decision.c.invoice_id.in_(list(before_invoices))
    before_decisions = {
        row["id"]: row for row in _rows(engine, review_decision, invoice_decisions)
    }
    with _client(monkeypatch, workspace_id, volume_root) as client:
        assert client.get(f"{PATH}/{uuid4()}").status_code == 401
        headers = _login(client)
        assert (
            client.post(
                PATH,
                json={"scope": "all_current_approved"},
                headers=headers
                | {
                    "X-CSRF-Token": "bad",
                },
            ).status_code
            == 403
        )
        bad_scope = client.post(PATH, json={"scope": "all"}, headers=headers)
        assert (bad_scope.status_code, bad_scope.json()["code"]) == (
            400,
            "INVALID_FILTER",
        )
        created = client.post(
            PATH, json={"scope": "all_current_approved"}, headers=headers
        )
        assert created.status_code == 202, created.text
        snapshot = created.json()
        assert snapshot["state"] == "ready" and snapshot["row_count"] == 3
        assert datetime.fromisoformat(snapshot["expires_at"]) - datetime.fromisoformat(
            snapshot["selection_at"],
        ) == timedelta(minutes=15)
        snapshot_id = UUID(snapshot["csv_snapshot_id"])
        status = client.get(f"{PATH}/{snapshot_id}")
        assert (status.status_code, status.json()) == (200, snapshot)
        download = client.get(f"{PATH}/{snapshot_id}/download")
        assert download.status_code == 200, download.text
        assert download.headers["cache-control"] == "private, no-store"
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-disposition"].startswith("attachment;")
        digest = sha256(download.content).hexdigest()
        assert snapshot["artifact_sha256"] == digest
        assert download.headers["digest"] == "SHA-256=" + b64encode(
            bytes.fromhex(digest)
        ).decode("ascii")
        replay = client.post(
            PATH, json={"scope": "all_current_approved"}, headers=headers
        )
        assert (replay.status_code, replay.json()) == (202, snapshot)
    with _client(monkeypatch, foreign_workspace, volume_root) as foreign_client:
        _login(foreign_client)
        for path in (f"{PATH}/{snapshot_id}", f"{PATH}/{snapshot_id}/download"):
            response = foreign_client.get(path)
            assert (response.status_code, response.json()["code"]) == (
                404,
                "CSV_SNAPSHOT_NOT_FOUND",
            )

    expected = (
        HEADER
        + (
            f'{first_id},"\'=SUM(1,2)\r\n""全角""",\'\tcmd,2026-08-30,,USD,,,12.50,2026-08-30T12:00:00Z\r\n'
            f"""{second_id},'@Safe,'-123,2026-08-30,2026-09-30,JPY,99,1,100,2026-08-30T12:00:00Z\r\n"""
            f"""{legacy_id},'+Legacy,"'\rcmd",2026-08-30,,KWD,,,1.200,2026-08-30T12:00:00Z\r\n"""
        ).encode()
    )
    by_id = {first_id: first_rev, second_id: second_rev, legacy_id: legacy_rev}
    assert download.content == expected
    members = _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == snapshot_id,
    )
    assert [
        (row["invoice_id"], row["revision_id"])
        for row in sorted(members, key=lambda row: row["row_ordinal"])
    ] == list(by_id.items())
    assert (
        len(_rows(engine, csv_snapshot, csv_snapshot.c.workspace_id == workspace_id))
        == 1
    )
    assert (
        len(
            _rows(
                engine, command_receipt, command_receipt.c.workspace_id == workspace_id
            )
        )
        == 1
    )
    assert (
        _rows(engine, external_effect, external_effect.c.workspace_id == workspace_id)
        == []
    )
    assert {
        row["id"]: row for row in _rows(engine, invoice, workspace_invoices)
    } == before_invoices
    assert {
        row["id"]: row for row in _rows(engine, review_decision, invoice_decisions)
    } == before_decisions


def _create(service, actor_id, *, key=None):
    return service.create(
        actor_id=actor_id, idempotency_key=key or uuid4(), scope="all_current_approved"
    )


def _read_csv(service, workspace_id, snapshot_id):
    download = service.open_download(workspace_id, snapshot_id)
    try:
        return download.stream.read()
    finally:
        service.close_download(download)


def _invoice_etag(engine, invoice_id):
    with engine.connect() as connection:
        row = (
            connection.execute(sa.select(invoice).where(invoice.c.id == invoice_id))
            .mappings()
            .one()
        )
        return ReviewCommandService(engine)._etag(connection, row)


def test_approval_committed_during_repeatable_read_does_not_enter_the_frozen_snapshot(
    engine, actor, volume
):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        existing_id, existing_rev = _invoice(connection, actor)
        waiting_id, waiting_rev = _invoice(
            connection, actor, eligible=False, fields={"invoice_number": "WAIT"}
        )
    waiting_etag = _invoice_etag(engine, waiting_id)
    before_select, allow_select = Event(), Event()
    isolation = []
    pids = {}

    def synchronize(connection, _cursor, statement, _parameters, _context, _many):
        if (
            "JOIN LATERAL" in statement
            and "FOR SHARE OF invoice" in statement
            and not before_select.is_set()
        ):
            isolation.append(connection.get_isolation_level())
            pids["selection"] = connection.connection.driver_connection.info.backend_pid
            before_select.set()
            assert allow_select.wait(10)
        elif statement.startswith("INSERT INTO review_decision"):
            pids["approval"] = connection.connection.driver_connection.info.backend_pid

    service = CsvSnapshotService(engine, volume)
    sa.event.listen(engine, "before_cursor_execute", synchronize)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(_create, service, actor_id)
            try:
                assert before_select.wait(10)
                ReviewCommandService(engine).approve(
                    actor_id=actor_id,
                    invoice_id=waiting_id,
                    revision_id=waiting_rev,
                    idempotency_key=str(uuid4()),
                    if_match=waiting_etag,
                    decision_note=None,
                )
            finally:
                allow_select.set()
            frozen = pending.result(timeout=10)
    finally:
        sa.event.remove(engine, "before_cursor_execute", synchronize)
    assert isolation == ["REPEATABLE READ"]
    assert pids["selection"] != pids["approval"]
    membership = _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == frozen.csv_snapshot_id,
    )
    assert [(row["invoice_id"], row["revision_id"]) for row in membership] == [
        (existing_id, existing_rev)
    ]
    content = _read_csv(service, workspace_id, frozen.csv_snapshot_id)
    assert (
        str(existing_id).encode() in content and str(waiting_id).encode() not in content
    )
    assert _create(service, actor_id).row_count == 2


def test_same_revision_reapproval_changes_new_approved_at_only(engine, actor, volume):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        invoice_id, revision_id = _invoice(connection, actor)
    service = CsvSnapshotService(engine, volume)
    first = _create(service, actor_id)
    first_bytes = _read_csv(service, workspace_id, first.csv_snapshot_id)
    assert first_bytes.endswith(b",2026-08-30T12:00:00Z\r\n")

    lifecycle = LifecycleCommandService(
        engine,
        projector=ReadProjectionService(
            engine, cursor_key=b"synthetic-t24-cursor-key-32-bytes"
        ),
    )
    reject = lifecycle.reject(
        actor_id=actor_id,
        invoice_id=invoice_id,
        if_match=_invoice_etag(engine, invoice_id),
        idempotency_key=str(uuid4()),
        reason="Synthetic reject",
    )
    rejected = _create(service, actor_id)
    assert _read_csv(service, workspace_id, rejected.csv_snapshot_id) == HEADER
    reopen = lifecycle.reopen(
        actor_id=actor_id,
        invoice_id=invoice_id,
        if_match=reject.etag,
        idempotency_key=str(uuid4()),
        reason="Synthetic reopen",
    )
    reopened = _create(service, actor_id)
    assert _read_csv(service, workspace_id, reopened.csv_snapshot_id) == HEADER
    ReviewCommandService(engine).approve(
        actor_id=actor_id,
        invoice_id=invoice_id,
        revision_id=revision_id,
        idempotency_key=str(uuid4()),
        if_match=reopen.etag,
        decision_note=None,
    )

    latest = _create(service, actor_id)
    assert latest.row_count == first.row_count == 1
    decisions = _rows(
        engine, review_decision, review_decision.c.invoice_id == invoice_id
    )
    current = max(decisions, key=lambda row: row["approval_context_version"])
    assert (
        current["revision_id"] == revision_id
        and current["approval_context_version"] > 0
    )
    timestamp = current["created_at"].astimezone(UTC).isoformat().replace("+00:00", "Z")
    assert _read_csv(service, workspace_id, latest.csv_snapshot_id) == (
        HEADER
        + f"{invoice_id},Synthetic Co,A-1,2026-08-30,,USD,,,12.00,{timestamp}\r\n".encode()
    )
    assert _read_csv(service, workspace_id, first.csv_snapshot_id) == first_bytes
    assert (
        _rows(engine, external_effect, external_effect.c.workspace_id == workspace_id)
        == []
    )


class SimulatedCrash(Exception):
    pass


def _assert_non_downloadable(service, workspace_id, snapshot_id, code):
    with pytest.raises(CsvSnapshotError) as error:
        service.open_download(workspace_id, snapshot_id)
    assert error.value.code == code


def test_cleanup_commits_nondownloadable_state_before_io_and_retries_missing_asset(
    engine, actor, volume, monkeypatch
):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        _invoice(connection, actor)
    service = CsvSnapshotService(engine, volume)
    snapshot = _create(service, actor_id)
    sid = snapshot.csv_snapshot_id
    (artifact,) = _rows(
        engine, csv_protected_artifact, csv_protected_artifact.c.csv_snapshot_id == sid
    )
    held_download = service.open_download(workspace_id, sid)
    # Move eligibility past expiration while the real download lease is still active.
    with engine.begin() as connection:
        connection.execute(
            sa.update(csv_snapshot)
            .where(csv_snapshot.c.id == sid)
            .values(
                selection_at=sa.func.clock_timestamp()
                - sa.text("interval '16 minutes'"),
                expires_at=sa.func.clock_timestamp() - sa.text("interval '1 minute'"),
            )
        )
    _assert_non_downloadable(service, workspace_id, sid, "ARTIFACT_EXPIRED")
    cleanup_csv_artifacts(engine, volume)
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )
    assert held_download.stream.read().startswith(HEADER)
    service.close_download(held_download)
    (download_lease,) = _rows(
        engine,
        csv_snapshot_lease,
        sa.and_(
            csv_snapshot_lease.c.csv_snapshot_id == sid,
            csv_snapshot_lease.c.lease_kind == "download",
        ),
    )
    assert download_lease["released_at"] is not None

    delete = volume.delete

    def crash_before_delete(storage_key):
        if storage_key == artifact["storage_key"]:
            (row,) = _rows(engine, csv_snapshot, csv_snapshot.c.id == sid)
            assert (row["state"], row["artifact_absence_confirmed_at"]) == (
                "expired",
                None,
            )
            (still_registered,) = _rows(
                engine,
                csv_protected_artifact,
                csv_protected_artifact.c.csv_snapshot_id == sid,
            )
            assert still_registered["state"] == "deleting"
            with volume.open_read(storage_key) as physical:
                assert physical.read().startswith(HEADER)
            raise SimulatedCrash()
        return delete(storage_key)

    with monkeypatch.context() as patch:
        patch.setattr(volume, "delete", crash_before_delete)
        with pytest.raises(SimulatedCrash):
            cleanup_csv_artifacts(engine, volume)
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )

    def crash_after_delete(storage_key):
        removed = delete(storage_key)
        if storage_key == artifact["storage_key"]:
            assert removed
            raise SimulatedCrash()
        return removed

    with monkeypatch.context() as patch:
        patch.setattr(volume, "delete", crash_after_delete)
        with pytest.raises(SimulatedCrash):
            cleanup_csv_artifacts(engine, volume)
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )
    with pytest.raises(AssetNotFound):
        volume.open_read(artifact["storage_key"])
    assert cleanup_csv_artifacts(engine, volume) >= 1
    (clean,) = _rows(engine, csv_snapshot, csv_snapshot.c.id == sid)
    (artifact_row,) = _rows(
        engine, csv_protected_artifact, csv_protected_artifact.c.csv_snapshot_id == sid
    )
    assert (
        clean["artifact_absence_confirmed_at"] == artifact_row["absence_confirmed_at"]
    )
    assert clean["artifact_absence_confirmed_at"] is not None
    assert artifact_row["state"] == "absent"
    assert (
        _rows(
            engine,
            csv_snapshot_membership,
            csv_snapshot_membership.c.csv_snapshot_id == sid,
        )
        == []
    )
    assert cleanup_csv_artifacts(engine, volume) == 0


@pytest.mark.parametrize("after_rename", [False, True])
def test_crashed_generation_recovers_registered_staging_and_final_bytes(
    engine,
    actor,
    volume,
    monkeypatch,
    after_rename,
):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        _invoice(connection, actor)
    service = CsvSnapshotService(engine, volume)
    key = uuid4()
    finalize = volume.finalize

    def crash(asset, storage_key):
        assert asset.temporary_path.is_file()
        if after_rename:
            finalize(asset, storage_key)
        raise SimulatedCrash()

    with monkeypatch.context() as patch:
        patch.setattr(volume, "finalize", crash)
        with pytest.raises(SimulatedCrash):
            _create(service, actor_id, key=key)
    replay = _create(service, actor_id, key=key)
    sid = replay.csv_snapshot_id
    assert replay.state == "generating"
    _assert_non_downloadable(service, workspace_id, sid, "CSV_NOT_READY")
    (artifact,) = _rows(
        engine, csv_protected_artifact, csv_protected_artifact.c.csv_snapshot_id == sid
    )
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )
    storage_key = artifact["storage_key"]
    assert volume.temporary_path(storage_key).exists() is (not after_rename)
    if after_rename:
        with volume.open_read(storage_key) as physical:
            assert sha256(physical.read()).hexdigest() == artifact["sha256"]
    cleanup_csv_artifacts(engine, volume, now=replay.expires_at)
    assert not volume.temporary_path(storage_key).exists()
    with pytest.raises(AssetNotFound):
        volume.open_read(storage_key)
    assert (
        _rows(
            engine,
            csv_snapshot_membership,
            csv_snapshot_membership.c.csv_snapshot_id == sid,
        )
        == []
    )
    assert _create(service, actor_id, key=key).state == "expired"


@pytest.mark.parametrize("state", ["failed", "invalidated"])
def test_cleanup_recovers_nonready_artifacts_before_nominal_expiry(
    engine, actor, volume, monkeypatch, state
):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        _invoice(connection, actor)
    service = CsvSnapshotService(engine, volume)
    key = uuid4()
    if state == "failed":

        def fail(*args):
            raise StorageUnavailable()

        with monkeypatch.context() as patch:
            patch.setattr(volume, "finalize", fail)
            with pytest.raises(CsvSnapshotError) as error:
                _create(service, actor_id, key=key)
        assert (error.value.code, error.value.status_code) == (
            "STORAGE_UNAVAILABLE",
            503,
        )
        snapshot = _create(service, actor_id, key=key)
        download_code = "EXPORT_FAILED"
    else:
        snapshot = _create(service, actor_id, key=key)
        with engine.begin() as connection:
            connection.execute(
                sa.update(csv_snapshot)
                .where(csv_snapshot.c.id == snapshot.csv_snapshot_id)
                .values(
                    state="invalidated",
                )
            )
        download_code = "ARTIFACT_EXPIRED"
    sid = snapshot.csv_snapshot_id
    (artifact,) = _rows(
        engine, csv_protected_artifact, csv_protected_artifact.c.csv_snapshot_id == sid
    )
    assert service.get(workspace_id, sid).state == state
    _assert_non_downloadable(service, workspace_id, sid, download_code)
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )
    cleanup_csv_artifacts(engine, volume)
    assert service.get(workspace_id, sid).state == state
    assert (
        _rows(
            engine,
            csv_snapshot_membership,
            csv_snapshot_membership.c.csv_snapshot_id == sid,
        )
        == []
    )
    assert not volume.temporary_path(artifact["storage_key"]).exists()
    with pytest.raises(AssetNotFound):
        volume.open_read(artifact["storage_key"])


def test_parallel_same_key_replays_one_snapshot_and_artifact(engine, actor, volume):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        _invoice(connection, actor)
    service = CsvSnapshotService(engine, volume)
    key = uuid4()
    reservation = Barrier(2, timeout=10)
    attempts = []

    def synchronize(connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT INTO command_receipt"):
            attempts.append(connection.connection.driver_connection.info.backend_pid)
            if len(attempts) <= 2:
                reservation.wait()

    sa.event.listen(engine, "before_cursor_execute", synchronize)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [
                pool.submit(_create, service, actor_id, key=key) for _ in range(2)
            ]
            responses = [future.result(timeout=15) for future in requests]
    finally:
        sa.event.remove(engine, "before_cursor_execute", synchronize)
    assert len(set(attempts[:2])) == 2
    sid = responses[0].csv_snapshot_id
    assert responses[1].csv_snapshot_id == sid
    assert service.get(workspace_id, sid).state == "ready"
    assert (
        len(_rows(engine, csv_snapshot, csv_snapshot.c.workspace_id == workspace_id))
        == 1
    )
    assert (
        len(
            _rows(
                engine,
                csv_protected_artifact,
                csv_protected_artifact.c.csv_snapshot_id == sid,
            )
        )
        == 1
    )


def test_failed_render_with_no_registered_artifact_confirms_absence(
    engine, actor, volume, monkeypatch
):
    workspace_id, actor_id = actor
    with engine.begin() as connection:
        _invoice(connection, actor)

    def invalid_fields(_selected):
        raise ValueError("synthetic bad persisted fields")

    monkeypatch.setattr(
        "app.application.csv_snapshots.render_exact_contract", invalid_fields
    )
    service = CsvSnapshotService(engine, volume)
    snapshot = _create(service, actor_id)
    sid = snapshot.csv_snapshot_id
    assert (snapshot.state, snapshot.failure_code) == ("failed", "EXPORT_FAILED")
    assert (
        _rows(
            engine,
            csv_protected_artifact,
            csv_protected_artifact.c.csv_snapshot_id == sid,
        )
        == []
    )
    assert _rows(
        engine,
        csv_snapshot_membership,
        csv_snapshot_membership.c.csv_snapshot_id == sid,
    )
    cleanup_csv_artifacts(engine, volume)
    assert (
        _rows(
            engine,
            csv_snapshot_membership,
            csv_snapshot_membership.c.csv_snapshot_id == sid,
        )
        == []
    )
    (status,) = _rows(engine, csv_snapshot, csv_snapshot.c.id == sid)
    assert status["artifact_absence_confirmed_at"] is not None
    _assert_non_downloadable(service, workspace_id, sid, "EXPORT_FAILED")
