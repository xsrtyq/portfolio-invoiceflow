"""Current-token attempt and durable worker liveness heartbeats."""

from __future__ import annotations

from datetime import datetime, timedelta
from contextlib import contextmanager
from collections.abc import Iterator
import logging
from threading import Event, Thread
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.persistence.clock import database_now
from app.workers.claims import AttemptClaim

logger = logging.getLogger("invoiceflow.workers.heartbeat")


def heartbeat_attempt(
    connection: Connection,
    run_id: UUID,
    attempt_token: UUID,
    *,
    now: datetime | None = None,
    lease_seconds: int = 480,
) -> bool:
    """Extend only the matching current claim, never beyond its deadline."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    run = connection.execute(
        sa.text("SELECT * FROM processing_run WHERE id = :run_id FOR UPDATE"),
        {"run_id": run_id},
    ).mappings().one_or_none()
    if (
        run is None
        or run["state"] != "claimed"
        or run["current_attempt_token"] != attempt_token
    ):
        return False
    seen_at = database_now(connection, now)
    if seen_at >= run["attempt_deadline_at"]:
        return False
    lease_expires_at = min(
        seen_at + timedelta(seconds=lease_seconds), run["attempt_deadline_at"]
    )
    attempt_updated = connection.execute(
        sa.text(
            """
            UPDATE processing_attempt
            SET lease_expires_at = :lease_expires_at
            WHERE processing_run_id = :run_id AND attempt_token = :attempt_token
              AND state = 'claimed'
            """
        ),
        {
            "lease_expires_at": lease_expires_at,
            "run_id": run_id,
            "attempt_token": attempt_token,
        },
    ).rowcount
    if attempt_updated != 1:
        return False
    connection.execute(
        sa.text(
            """
            UPDATE processing_run
            SET lease_expires_at = :lease_expires_at, updated_at = :seen_at
            WHERE id = :run_id AND current_attempt_token = :attempt_token
              AND state = 'claimed'
            """
        ),
        {
            "lease_expires_at": lease_expires_at,
            "seen_at": seen_at,
            "run_id": run_id,
            "attempt_token": attempt_token,
        },
    )
    return True


def record_worker_heartbeat(
    connection: Connection,
    worker_id: UUID,
    *,
    worker_role: str,
    now: datetime | None = None,
    lease_seconds: int = 480,
) -> None:
    """Persist idempotent worker liveness; process memory is not authoritative."""
    if not worker_role or lease_seconds <= 0:
        raise ValueError("worker_role and lease_seconds are required")
    seen_at = database_now(connection, now)
    connection.execute(
        sa.text(
            """
            INSERT INTO worker_heartbeat
                (worker_id, worker_role, started_at, last_seen_at, lease_expires_at)
            VALUES (:worker_id, :worker_role, :seen_at, :seen_at, :lease_expires_at)
            ON CONFLICT (worker_id) DO UPDATE
            SET worker_role = EXCLUDED.worker_role,
                last_seen_at = GREATEST(worker_heartbeat.last_seen_at, EXCLUDED.last_seen_at),
                lease_expires_at = GREATEST(worker_heartbeat.last_seen_at, EXCLUDED.last_seen_at) + CAST(:lease AS interval)
            """
        ),
        {
            "worker_id": worker_id,
            "worker_role": worker_role,
            "seen_at": seen_at,
            "lease_expires_at": seen_at + timedelta(seconds=lease_seconds),
            "lease": timedelta(seconds=lease_seconds),
        },
    )


@contextmanager
def owned_attempt_heartbeat(engine: Engine, claim: AttemptClaim, *, interval_seconds: float = 15) -> Iterator[None]:
    """Keep only this committed claim alive until processing leaves its scope."""
    if not 0 < interval_seconds <= 15:
        raise ValueError("heartbeat interval must be positive and at most 15 seconds")
    stop = Event()

    def beat() -> None:
        while not stop.wait(interval_seconds):
            try:
                with engine.begin() as connection:
                    current = heartbeat_attempt(connection, claim.run_id, claim.attempt_token)
            except Exception:
                # Never expose the token, SQL parameters, or provider data.
                logger.warning("attempt heartbeat failed", extra={"event_fields": {
                    "level": "WARNING",
                    "service": "invoiceflow",
                    "event_name": "attempt_heartbeat_failed",
                    "run_id": str(claim.run_id),
                    "attempt_number": claim.attempt_no,
                    "result": "failure",
                }})
                return
            if not current:
                return

    thread = Thread(target=beat, name="invoiceflow-attempt-heartbeat")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
