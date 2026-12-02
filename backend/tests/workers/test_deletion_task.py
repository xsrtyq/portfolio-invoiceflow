"""Deletion worker regression tests with disposable PostgreSQL and Linux files."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine
from app.documents.local_volume import LocalVolume
from app.persistence.clock import database_now
from app.persistence.models.core import document_asset, extraction_revision, invoice, operator_account, workspace
from app.persistence.models.deletion import csv_snapshot_membership, deletion_intent, deletion_tombstone
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.repositories import csv_snapshots, deletion
from app.workers.claims import claim_processing_run
from app.workers.deletion_task import process_deletion
from app.workers.processing_task import _authorized_source

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires protected Linux storage")


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def files(tmp_path):
    return LocalVolume(tmp_path / "retained")


def _request(engine: sa.Engine, tmp_path: Path, store: LocalVolume, *, csv=False, admit=True):
    workspace_id, actor_id, invoice_id, asset_id, key, request = (uuid4() for _ in range(6))
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(sa.insert(operator_account).values(
            id=actor_id, workspace_id=workspace_id, login_name="operator", password_hash="fixture",
        ))
        connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id))
        connection.execute(sa.insert(document_asset).values(
            id=asset_id, invoice_id=invoice_id, storage_key=key, sha256="a" * 64,
            media_type="application/pdf", byte_size=7, retention_state="retained",
            validation_metadata={},
        ))
        snapshot_id = csv_key = None
        if csv:
            snapshot_id, csv_key, revision_id = uuid4(), uuid4(), uuid4()
            connection.execute(sa.insert(extraction_revision).values(
                id=revision_id, invoice_id=invoice_id, revision_sequence=1,
                origin="human", fields={},
            ))
            now = database_now(connection)
            token = csv_snapshots.freeze_snapshot(
                connection, snapshot_id=snapshot_id, workspace_id=workspace_id, actor_id=actor_id,
                selection_at=now, expires_at=now + timedelta(minutes=5),
                selected=[{"invoice_id": invoice_id, "revision_id": revision_id}],
            )
            csv_snapshots.register_artifact(connection, snapshot_id, csv_key, "b" * 64, 7, now)
            csv_snapshots.set_snapshot_state(connection, snapshot_id, "ready", now)
            csv_snapshots.release_lease(connection, token, now)
        if admit:
            lock = deletion.lock_invoice_for_deletion(
                connection, workspace_id=workspace_id, invoice_id=invoice_id,
            )
            deletion.admit_deletion(
                connection, locked_invoice=lock, actor_id=actor_id, deletion_request_id=request,
                accept_local_only_if_remote_unknown=False,
            )
    (tmp_path / "retained" / "assets" / str(key)).write_bytes(b"fixture")
    if csv_key is not None:
        (tmp_path / "retained" / "assets" / str(csv_key)).write_bytes(b"fixture")
        store.temporary_path(csv_key).write_bytes(b"fixture")
    return request, asset_id, key, snapshot_id, csv_key


def _process(engine, store, request):
    return process_deletion(engine, store, request, retry_delay=timedelta())


def _tombstone(engine, request):
    with engine.connect() as connection:
        return connection.execute(sa.select(deletion_tombstone).where(
            deletion_tombstone.c.deletion_request_id == request,
        )).one_or_none()


def test_partial_removal_retries_only_registered_targets(engine, tmp_path, files, monkeypatch):
    store = files
    request, asset_id, key, snapshot_id, csv_key = _request(engine, tmp_path, store, csv=True)
    other_request, _, other_key, _, _ = _request(engine, tmp_path, store)
    orphan = store.temporary_path(key)
    orphan.write_bytes(b"unrelated request staging")
    alias = tmp_path / "retained" / "assets" / str(asset_id)
    alias.write_bytes(b"unrelated storage")
    csv_final = tmp_path / "retained" / "assets" / str(csv_key)
    real_delete = store.delete

    def fail_csv(storage_key):
        if storage_key == csv_key:
            raise PermissionError("fixture failure after temporary unlink")
        return real_delete(storage_key)

    with monkeypatch.context() as patch:
        patch.setattr(store, "delete", fail_csv)
        assert _process(engine, store, request) == "retry_wait"
    assert _tombstone(engine, request) is None
    assert not store.temporary_path(csv_key).exists()
    assert csv_final.is_file()
    with engine.connect() as connection:
        assert connection.scalar(sa.select(csv_snapshot_membership.c.csv_snapshot_id).where(
            csv_snapshot_membership.c.csv_snapshot_id == snapshot_id,
        )) == snapshot_id
    assert _process(engine, store, other_request) == "completed"
    assert not (tmp_path / "retained" / "assets" / str(other_key)).exists()
    engine.dispose()
    assert _process(engine, store, request) == "completed"
    assert _process(engine, store, request) == "not_due"
    assert _tombstone(engine, request) is not None
    assert not csv_final.exists()
    assert not (tmp_path / "retained" / "assets" / str(key)).exists()
    assert orphan.is_file() and alias.is_file()


def test_stale_claim_after_storage_removal_cannot_write_tombstone(engine, tmp_path, files, monkeypatch):
    store = files
    request, _, key, _, _ = _request(engine, tmp_path, store)
    real_delete = store.delete
    replacement = None

    def replace_claim(storage_key):
        nonlocal replacement
        assert storage_key == key
        removed = real_delete(storage_key)
        with engine.begin() as connection:
            connection.execute(sa.update(deletion_intent).where(deletion_intent.c.id == request).values(
                lease_expires_at=database_now(connection) - timedelta(microseconds=1),
            ))
            replacement = deletion.claim_deletion(
                connection, deletion_request_id=request, lease_duration=timedelta(minutes=1),
            )
            assert replacement is not None
        return removed

    with monkeypatch.context() as patch:
        patch.setattr(store, "delete", replace_claim)
        assert _process(engine, store, request) == "stale"
    assert _tombstone(engine, request) is None
    with engine.begin() as connection:
        assert deletion.retry_deletion(connection, replacement, delay=timedelta())
    assert _process(engine, store, request) == "completed"


def test_missing_protected_root_does_not_create_an_empty_replacement(engine, tmp_path, files):
    store = files
    request, _, key, _, _ = _request(engine, tmp_path, store)
    workspace = tmp_path / "retained"
    workspace.rename(tmp_path / "unmounted")
    assert _process(engine, store, request) == "retry_wait"
    assert _tombstone(engine, request) is None
    assert not workspace.exists()
    assert (tmp_path / "unmounted" / "assets" / str(key)).is_file()


def test_only_current_processing_claim_resolves_canonical_source(engine, tmp_path, files):
    store = files
    _, asset_id, key, _, _ = _request(engine, tmp_path, store, admit=False)
    intent_id, run_id = uuid4(), uuid4()
    with engine.begin() as connection:
        invoice_id = connection.scalar(sa.select(document_asset.c.invoice_id).where(
            document_asset.c.id == asset_id,
        ))
        now = database_now(connection)
        connection.execute(sa.insert(processing_intent).values(
            id=intent_id, invoice_id=invoice_id, intent_kind="initial", created_at=now,
        ))
        connection.execute(sa.insert(processing_run).values(
            id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
            state="pending", created_at=now, updated_at=now,
        ))
        claim = claim_processing_run(connection, run_id)
        assert claim is not None

    assert _authorized_source(engine, claim, asset_id) == key
    assert _authorized_source(engine, claim, key) is None
    assert _authorized_source(engine, replace(claim, attempt_token=uuid4()), asset_id) is None
    with engine.begin() as connection:
        connection.execute(sa.update(invoice).where(invoice.c.id == invoice_id).values(
            lifecycle="deletion_pending",
        ))
    assert _authorized_source(engine, claim, asset_id) is None
