"""One duplicate-tolerant deletion delivery against durable PostgreSQL claims."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Engine

from app.documents.local_volume import StorageUnavailable
from app.documents.store import DocumentStore
from app.persistence.repositories import deletion
from app.workers.artifact_cleanup import remove_csv_artifact

DeletionOutcome = Literal["not_due", "completed", "retry_wait", "stale"]


def process_deletion(
    engine: Engine,
    store: DocumentStore,
    deletion_request_id: UUID,
    *,
    lease_duration: timedelta = timedelta(minutes=2),
    retry_delay: timedelta = timedelta(seconds=30),
) -> DeletionOutcome:
    """Claim first, verify physical absence outside SQL, then scrub under CAS."""
    if retry_delay < timedelta():
        raise ValueError("deletion retry delay must be nonnegative")
    with engine.begin() as connection:
        claim = deletion.claim_deletion(
            connection, deletion_request_id=deletion_request_id, lease_duration=lease_duration,
        )
    if claim is None:
        return "not_due"
    with engine.connect() as connection:
        targets = deletion.deletion_targets(connection, claim)
    if targets is None:
        return "stale"

    absent = set()
    try:
        for target in targets:
            if target.kind == "csv":
                remove_csv_artifact(store, target.storage_key)
            else:
                # Intake's temporary request UUID is independent of this key.
                # A committed document's staging file was already renamed.
                store.delete_managed_artifact(target.storage_key, include_staging=False)
            absent.add(target.id)
    except (OSError, StorageUnavailable):
        return _retry(engine, claim, retry_delay)

    with engine.begin() as connection:
        completed = deletion.finish_deletion(connection, claim, absent_target_ids=absent)
    return "completed" if completed else _retry(engine, claim, retry_delay)


def process_due_deletions(
    engine: Engine,
    store: DocumentStore,
    *,
    batch_size: int,
) -> None:
    with engine.connect() as connection:
        due = deletion.due_deletions(connection, limit=batch_size)
    for request_id in due:
        process_deletion(engine, store, request_id)


def _retry(engine: Engine, claim: deletion.DeletionClaim, delay: timedelta) -> DeletionOutcome:
    with engine.begin() as connection:
        retrying = deletion.retry_deletion(connection, claim, delay=delay)
    return "retry_wait" if retrying else "stale"
