"""Lease reaping and startup recovery for PostgreSQL-authoritative work."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.persistence.clock import database_now
from app.persistence.repositories.audit import append_audit_event
from app.workers.dispatcher import ProcessingDelivery, PublicationReservation, dispatch_due
from app.workers.heartbeat import record_worker_heartbeat


@dataclass(frozen=True)
class RecoveryResult:
    reaped_attempts: int
    publications: tuple[PublicationReservation, ...]


def reap_expired_processing_attempts(
    connection: Connection,
    *,
    now: datetime | None = None,
    grace_seconds: int = 30,
    batch_size: int = 100,
) -> int:
    """Fence an expired current attempt and close its exhausted run.

    The run lock and token comparison prevent a delayed reaper from reclaiming
    a later claim.  Both the lease and the immutable total deadline must have
    elapsed before the reclaim can occur.
    """
    if grace_seconds < 0 or not 1 <= batch_size <= 100:
        raise ValueError("invalid recovery bounds")
    with connection.begin_nested():
        grace = timedelta(seconds=grace_seconds)
        scan_at = database_now(connection, now)
        candidates = connection.execute(
            sa.text(
                """
                SELECT id, invoice_id, current_attempt_token, lease_expires_at, attempt_deadline_at
                FROM processing_run
                WHERE state = 'claimed'
                  AND lease_expires_at <= :expired_before
                  AND attempt_deadline_at <= :now
                ORDER BY lease_expires_at, id
                LIMIT :batch_size
                FOR UPDATE SKIP LOCKED
                """
            ),
            {"expired_before": scan_at - grace, "now": scan_at, "batch_size": batch_size},
        ).mappings().all()
        reaped = 0
        for run in candidates:
            reaped_at = database_now(connection, now)
            if run["lease_expires_at"] > reaped_at - grace or run["attempt_deadline_at"] > reaped_at:
                continue
            changed_attempt = connection.execute(
                sa.text(
                    """
                    UPDATE processing_attempt
                    SET state = 'stale', finished_at = :finished_at
                    WHERE processing_run_id = :run_id AND attempt_token = :token
                      AND state = 'claimed'
                      AND lease_expires_at <= :expired_before
                      AND attempt_deadline_at <= :finished_at
                    RETURNING id
                    """
                ),
                {"run_id": run["id"], "token": run["current_attempt_token"], "finished_at": reaped_at, "expired_before": reaped_at - grace},
            ).scalar_one_or_none()
            if changed_attempt is None:
                continue
            changed_run = connection.execute(
                sa.text(
                    """
                    UPDATE processing_run
                    SET state = 'failed_permanent', current_attempt_token = NULL,
                        lease_expires_at = NULL, attempt_deadline_at = NULL,
                        next_attempt_at = NULL, finished_at = :now, updated_at = :now
                    WHERE id = :run_id AND state = 'claimed'
                      AND current_attempt_token = :token
                    """
                ),
                {"run_id": run["id"], "token": run["current_attempt_token"], "now": reaped_at},
            ).rowcount
            if changed_run != 1:
                raise RuntimeError("recovery run changed after locking")
            workspace_id = connection.execute(
                sa.text("SELECT workspace_id FROM invoice WHERE id = :invoice_id"),
                {"invoice_id": run["invoice_id"]},
            ).scalar_one()
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=workspace_id,
                invoice_id=run["invoice_id"], run_id=run["id"],
                actor_origin="system", action="processing.recovered", result="failed_permanent",
                safe_detail={"attempt_id": str(changed_attempt), "failure_category": "WORKER_INTERRUPTED",
                             "reason": "RETRY_BUDGET_EXHAUSTED", "stage": "reaper"},
                occurred_at=reaped_at,
            )
            reaped += 1
        return reaped


def recover_startup(
    engine: Engine,
    delivery: ProcessingDelivery,
    *,
    worker_id: UUID,
    unclaimed_republish_seconds: int,
    now: datetime | None = None,
    batch_size: int = 100,
) -> RecoveryResult:
    """Recover durable work before recording this worker's liveness."""
    with engine.begin() as connection:
        reaped = reap_expired_processing_attempts(connection, now=now, batch_size=batch_size)
    publications = dispatch_due(
        engine,
        delivery,
        unclaimed_republish_seconds=unclaimed_republish_seconds,
        now=now,
        batch_size=batch_size,
    )
    with engine.begin() as connection:
        record_worker_heartbeat(
            connection, worker_id, worker_role="processing", now=now
        )
    return RecoveryResult(reaped, tuple(publications))
