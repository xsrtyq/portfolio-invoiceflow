"""Freeze a current-approved export and manage its protected artifact lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import logging
from time import monotonic
from typing import BinaryIO
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine, RowMapping
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.core.config import Settings
from app.documents.local_volume import AssetNotFound, StorageUnavailable
from app.documents.preflight import PreflightResult
from app.documents.store import DocumentStore
from app.domain.identities import canonical_request_hash
from app.domain.states import CsvSnapshotState
from app.integrations.csv.renderer import render_exact_contract
from app.persistence.clock import database_now
from app.persistence.models.core import operator_account
from app.persistence.repositories import csv_snapshots as repo
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceiptRepository,
    ReceiptHashMismatch,
    ReceiptReservationOutcome,
)


logger = logging.getLogger(__name__)
SCOPE = "all_current_approved"
_MAX_FREEZE_ATTEMPTS = 4


class CsvSnapshotError(RuntimeError):
    def __init__(self, code: str, status_code: int) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


@dataclass(frozen=True)
class SnapshotStatus:
    csv_snapshot_id: UUID
    state: CsvSnapshotState
    selection_at: datetime
    row_count: int
    expires_at: datetime
    artifact_sha256: str | None
    failure_code: str | None


@dataclass(frozen=True)
class CsvDownload:
    stream: BinaryIO
    lease_token: UUID
    deadline: float
    sha256: str
    byte_size: int


class CsvSnapshotService:
    def __init__(
        self,
        engine: Engine,
        store: DocumentStore | None,
        *,
        lifetime_seconds: int = Settings.CSV_ARTIFACT_LIFETIME_SECONDS,
    ) -> None:
        self._engine = engine
        self._store = store
        self._lifetime = timedelta(seconds=lifetime_seconds)

    def create(
        self, *, actor_id: UUID, idempotency_key: UUID, scope: str
    ) -> SnapshotStatus:
        if scope != SCOPE:
            raise CsvSnapshotError("INVALID_FILTER", 400)
        for attempt in range(_MAX_FREEZE_ATTEMPTS):
            try:
                workspace_id, snapshot_id, generation = self._freeze(
                    actor_id, idempotency_key, scope
                )
                break
            except ReceiptHashMismatch as error:
                raise CsvSnapshotError("IDEMPOTENCY_CONFLICT", 409) from error
            except DBAPIError as error:
                # A PostgreSQL serialization failure is a definite rollback. A
                # connection loss can have committed, so it permits no replay here.
                if (
                    getattr(error.orig, "sqlstate", None) != "40001"
                    or attempt == _MAX_FREEZE_ATTEMPTS - 1
                ):
                    raise

        if generation is not None:
            token, selected = generation
            self._generate(snapshot_id, token, selected)
        return self.get(workspace_id, snapshot_id)

    def _freeze(
        self,
        actor_id: UUID,
        idempotency_key: UUID,
        scope: str,
    ) -> tuple[UUID, UUID, tuple[UUID, list[RowMapping]] | None]:
        with self._engine.execution_options(
            isolation_level="REPEATABLE READ"
        ).begin() as connection:
            workspace_id = connection.scalar(
                sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == actor_id,
                )
            )
            if workspace_id is None:
                raise CsvSnapshotError("SESSION_REQUIRED", 401)
            identity = CommandIdentity(
                workspace_id,
                actor_id,
                "create_csv_snapshot",
                str(idempotency_key),
                canonical_request_hash({"scope": scope}),
            )
            receipts = CommandReceiptRepository(connection)
            reservation = receipts.reserve(identity)
            if not reservation.permits_business_mutation:
                if reservation.outcome == ReceiptReservationOutcome.REPLAY_COMPLETED:
                    return (
                        workspace_id,
                        UUID(reservation.receipt.response_identity),
                        None,
                    )
                raise CsvSnapshotError("IDEMPOTENCY_CONFLICT", 409)
            if self._store is None:
                raise CsvSnapshotError("STORAGE_UNAVAILABLE", 503)
            selection_at = database_now(connection)
            selected = repo.approved_rows(connection, workspace_id)
            snapshot_id = uuid4()
            token = repo.freeze_snapshot(
                connection,
                snapshot_id=snapshot_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                selection_at=selection_at,
                expires_at=selection_at + self._lifetime,
                selected=selected,
            )
            append_audit_event(
                connection,
                event_id=uuid4(),
                workspace_id=workspace_id,
                actor_id=actor_id,
                actor_origin="operator",
                action="csv.snapshot_created",
                result="accepted",
                safe_detail={
                    "csv_snapshot_id": str(snapshot_id),
                    "row_count": len(selected),
                },
                occurred_at=selection_at,
            )
            receipts.complete(
                identity, response_identity=str(snapshot_id), response_status=202
            )
        return workspace_id, snapshot_id, (token, selected)

    def _generate(
        self, snapshot_id: UUID, token: UUID, selected: list[RowMapping]
    ) -> None:
        try:
            content = render_exact_contract(selected)
        except (ValueError, KeyError, TypeError):
            self._finish_failed_generation(snapshot_id, token)
            return

        storage_key = uuid4()
        checksum = sha256(content).hexdigest()
        with self._engine.begin() as connection:
            row = repo.get_snapshot(connection, snapshot_id, lock=True)
            now = database_now(connection)
            if not self._can_generate(connection, row, token, now):
                return
            # Persist the address of both the .part and finalized bytes before
            # any filesystem write. An interrupted attempt remains discoverable.
            repo.register_artifact(
                connection, snapshot_id, storage_key, checksum, len(content), now
            )

        try:
            with self._engine.begin() as connection:
                row = repo.get_snapshot(connection, snapshot_id, lock=True)
                now = database_now(connection)
                if not self._can_generate(connection, row, token, now):
                    return
                assert self._store is not None
                path = self._store.temporary_path(storage_key)
                with path.open("xb") as staged:
                    staged.write(content)
                self._store.finalize(
                    PreflightResult(path, "text/csv", len(content), checksum),
                    storage_key,
                )
                finished_at = database_now(connection)
                state = "ready" if finished_at < row["expires_at"] else "expired"
                repo.set_snapshot_state(connection, snapshot_id, state, finished_at)
                repo.release_lease(connection, token, finished_at)
        except (OSError, StorageUnavailable) as error:
            self._finish_failed_generation(snapshot_id, token)
            raise CsvSnapshotError("STORAGE_UNAVAILABLE", 503) from error

    @staticmethod
    def _can_generate(
        connection: sa.Connection, row: RowMapping | None, token: UUID, now: datetime
    ) -> bool:
        return (
            row is not None
            and repo.snapshot_state(row, now) == "generating"
            and repo.lease_is_active(connection, row["id"], now, token=token)
        )

    def _finish_failed_generation(self, snapshot_id: UUID, token: UUID) -> None:
        with self._engine.begin() as connection:
            row = repo.get_snapshot(connection, snapshot_id, lock=True)
            now = database_now(connection)
            if self._can_generate(connection, row, token, now):
                repo.set_snapshot_state(connection, snapshot_id, "failed", now)
                repo.release_lease(connection, token, now)

    def get(self, workspace_id: UUID, snapshot_id: UUID) -> SnapshotStatus:
        with self._engine.connect() as connection:
            row = repo.get_snapshot(connection, snapshot_id, workspace_id=workspace_id)
            if row is None:
                raise CsvSnapshotError("CSV_SNAPSHOT_NOT_FOUND", 404)
            state = repo.snapshot_state(row, database_now(connection))
        return SnapshotStatus(
            csv_snapshot_id=row["id"],
            state=state,
            selection_at=row["selection_at"],
            row_count=row["row_count"],
            expires_at=row["expires_at"],
            artifact_sha256=row["sha256"] if state != "generating" else None,
            failure_code="EXPORT_FAILED" if state == "failed" else None,
        )

    def open_download(self, workspace_id: UUID, snapshot_id: UUID) -> CsvDownload:
        stream = None
        try:
            with self._engine.begin() as connection:
                row = repo.get_snapshot(
                    connection, snapshot_id, workspace_id=workspace_id, lock=True
                )
                if row is None:
                    raise CsvSnapshotError("CSV_SNAPSHOT_NOT_FOUND", 404)
                started = monotonic()
                now = database_now(connection)
                state = repo.snapshot_state(row, now)
                if state in ("expired", "invalidated"):
                    raise CsvSnapshotError("ARTIFACT_EXPIRED", 410)
                if state == "failed":
                    raise CsvSnapshotError("EXPORT_FAILED", 409)
                if state == "generating":
                    raise CsvSnapshotError("CSV_NOT_READY", 409)
                if self._store is None or row["artifact_state"] != "present":
                    raise CsvSnapshotError("STORAGE_UNAVAILABLE", 503)

                stream = self._store.open_read(row["storage_key"])
                token = repo.add_lease(
                    connection,
                    snapshot_id,
                    "download",
                    str(snapshot_id),
                    now,
                    now + self._lifetime,
                )
            return CsvDownload(
                stream,
                token,
                started + self._lifetime.total_seconds(),
                row["sha256"],
                row["byte_size"],
            )
        except (AssetNotFound, StorageUnavailable) as error:
            raise CsvSnapshotError("STORAGE_UNAVAILABLE", 503) from error
        except BaseException:
            if stream is not None:
                stream.close()
            raise

    def close_download(self, download: CsvDownload) -> None:
        try:
            download.stream.close()
        finally:
            try:
                with self._engine.begin() as connection:
                    repo.release_lease(
                        connection, download.lease_token, database_now(connection)
                    )
            except (DBAPIError, DatabaseTimeout):
                logger.warning("CSV download lease release deferred to expiry")
