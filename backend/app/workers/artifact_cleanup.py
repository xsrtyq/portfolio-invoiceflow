"""Expiry and crash recovery for protected CSV artifacts and uploads."""

from __future__ import annotations

from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.documents.local_volume import StorageUnavailable
from app.documents.store import DocumentStore
from app.persistence.clock import database_now
from app.persistence.models.core import document_asset
from app.persistence.models.deletion import csv_protected_artifact
from app.persistence.repositories import csv_snapshots as repo
from app.persistence.repositories.upload_acceptance import try_lock_upload_acceptance


class ArtifactMaintenance:
    """Run upload recovery at startup and daily, alongside regular CSV expiry."""

    def __init__(self, engine: Engine, store: DocumentStore, *, batch_size: int) -> None:
        self._engine = engine
        self._store = store
        self._batch_size = batch_size
        self._next_upload_scan = float("-inf")

    def __call__(self) -> int:
        completed = cleanup_csv_artifacts(
            self._engine, self._store, batch_size=self._batch_size,
        )
        if monotonic() >= self._next_upload_scan:
            completed += cleanup_upload_orphans(self._engine, self._store)
            self._next_upload_scan = monotonic() + timedelta(days=1).total_seconds()
        return completed


def cleanup_upload_orphans(
    engine: Engine, store: DocumentStore, *, now: datetime | None = None,
) -> int:
    """Protect every registered storage key before touching either managed directory."""
    asset_key = document_asset.c.storage_key
    csv_key = csv_protected_artifact.c.storage_key
    with engine.connect() as connection:
        observed_at = database_now(connection, now)
        registered = connection.scalars(
            sa.union_all(sa.select(asset_key), sa.select(csv_key)),
        ).all()

    def is_protected(key: UUID) -> bool:
        # The storage adapter calls this with the upload lock already held.
        with engine.connect() as connection:
            connection.execution_options(isolation_level="READ COMMITTED")
            if not try_lock_upload_acceptance(connection, key):
                return True
            # A commit may have finished just before we acquired the fence.
            # A separate statement reads a fresh snapshot after that acquisition.
            return bool(connection.scalar(sa.select(sa.or_(
                sa.exists(sa.select(asset_key).where(asset_key == key)),
                sa.exists(sa.select(csv_key).where(csv_key == key)),
            ))))

    return len(store.cleanup_orphans(
        registered, now=observed_at, include_staging=True, is_registered=is_protected,
    ))


def remove_csv_artifact(store: DocumentStore, storage_key: UUID) -> None:
    """Confirm absence of both the registered temporary bytes and final object."""
    store.delete_managed_artifact(storage_key)


def cleanup_csv_artifacts(
    engine: Engine,
    store: DocumentStore,
    *,
    batch_size: int = 100,
    now: datetime | None = None,
) -> int:
    """Recover one bounded scan's expired, failed or invalidated snapshots."""
    with engine.connect() as connection:
        candidates = repo.cleanup_candidates(
            connection, database_now(connection, now), batch_size
        )
    completed = 0
    storage_failure = None
    for snapshot_id in candidates:
        try:
            if _cleanup_snapshot(engine, store, snapshot_id, now):
                completed += 1
        except StorageUnavailable as error:
            storage_failure = error
    if storage_failure is not None:
        raise storage_failure
    return completed


def _cleanup_snapshot(
    engine: Engine, store: DocumentStore, snapshot_id: UUID, now: datetime | None
) -> bool:
    with engine.begin() as connection:
        row = repo.get_snapshot(connection, snapshot_id, lock=True, skip_locked=True)
        current_time = database_now(connection, now)
        if (
            row is None
            or row["artifact_absence_confirmed_at"] is not None
            or repo.owned_by_deletion(connection, snapshot_id)
            or repo.lease_is_active(connection, snapshot_id, current_time)
        ):
            return False
        state = repo.snapshot_state(row, current_time)
        if state not in ("expired", "failed", "invalidated"):
            return False
        repo.set_snapshot_state(connection, snapshot_id, state, current_time)
        if row["artifact_id"] is not None:
            repo.mark_artifact_deleting(connection, row["artifact_id"], current_time)

    # Commit ineligibility before touching bytes. Retry after a crash can
    # recover both addresses and the entire membership from these same rows.
    with engine.begin() as connection:
        row = repo.get_snapshot(connection, snapshot_id, lock=True, skip_locked=True)
        if (
            row is None
            or row["artifact_absence_confirmed_at"] is not None
            or repo.owned_by_deletion(connection, snapshot_id)
        ):
            return False
        if row["storage_key"] is not None and row["artifact_state"] != "absent":
            remove_csv_artifact(store, row["storage_key"])
        repo.confirm_artifact_absence(connection, row, database_now(connection, now))
    return True
