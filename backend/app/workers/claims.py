"""Token-fenced processing attempt claims and completions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.clock import database_now


AttemptOutcome = Literal["succeeded", "retry_wait", "failed_permanent"]
PROCESSING_LEASE_SECONDS = 480
PROCESSING_DEADLINE_SECONDS = 420


@dataclass(frozen=True)
class AttemptClaim:
    run_id: UUID
    invoice_id: UUID
    processing_intent_id: UUID
    attempt_id: UUID
    attempt_no: int
    attempt_token: UUID
    lease_expires_at: datetime
    attempt_deadline_at: datetime


@dataclass(frozen=True)
class CompletionResult:
    accepted: bool
    disposition: Literal["completed", "stale", "missing"]


def claim_processing_run(
    connection: Connection,
    run_id: UUID,
    *,
    now: datetime | None = None,
    lease_seconds: int = PROCESSING_LEASE_SECONDS,
    deadline_seconds: int = PROCESSING_DEADLINE_SECONDS,
) -> AttemptClaim | None:
    """Create the next attempt only if the durable run is currently due.

    The run row is the serialization point.  Duplicate Huey deliveries lock
    the same row, so only one creates the next monotonically numbered attempt.
    """
    if lease_seconds <= 0 or deadline_seconds <= 0:
        raise ValueError("lease_seconds and deadline_seconds must be positive")
    run = lock_claimable_processing_run(connection, run_id)
    if run is None:
        return None
    claimed_at = database_now(connection, now)
    if run["state"] == "retry_wait" and run["next_attempt_at"] > claimed_at:
        return None

    attempt_no = connection.execute(
        sa.text(
            """
            SELECT COALESCE(MAX(attempt_no), 0) + 1
            FROM processing_attempt
            WHERE processing_intent_id = :intent_id
            """
        ),
        {"intent_id": run["processing_intent_id"]},
    ).scalar_one()
    return persist_processing_claim(
        connection, run, attempt_no=attempt_no, attempt_token=uuid4(), claimed_at=claimed_at,
        deadline_at=claimed_at + timedelta(seconds=deadline_seconds), lease_seconds=lease_seconds,
    )


def lock_claimable_processing_run(connection: Connection, run_id: UUID) -> RowMapping | None:
    run = connection.execute(
        sa.text(
            """
            SELECT id, invoice_id, processing_intent_id, state, next_attempt_at, current_attempt_no
            FROM processing_run WHERE id = :run_id FOR UPDATE
            """
        ),
        {"run_id": run_id},
    ).mappings().one_or_none()
    if run is None or run["state"] not in {"pending", "retry_wait"}:
        return None
    return run


def persist_processing_claim(
    connection: Connection,
    run: RowMapping,
    *,
    attempt_no: int,
    attempt_token: UUID,
    claimed_at: datetime,
    deadline_at: datetime,
    lease_seconds: int = PROCESSING_LEASE_SECONDS,
) -> AttemptClaim:
    """Write a checked attempt and its current-owner fence while holding the run lock."""
    run_id = run["id"]
    attempt_id = uuid4()
    lease_expires_at = claimed_at + timedelta(seconds=lease_seconds)
    connection.execute(
        sa.text(
            """
            INSERT INTO processing_attempt
                (id, invoice_id, processing_intent_id, processing_run_id,
                 attempt_no, attempt_token, state, claimed_at,
                 lease_expires_at, attempt_deadline_at)
            VALUES
                (:attempt_id, :invoice_id, :intent_id, :run_id,
                 :attempt_no, :attempt_token, 'claimed', :claimed_at,
                 :lease_expires_at, :deadline_at)
            """
        ),
        {
            "attempt_id": attempt_id,
            "invoice_id": run["invoice_id"],
            "intent_id": run["processing_intent_id"],
            "run_id": run_id,
            "attempt_no": attempt_no,
            "attempt_token": attempt_token,
            "claimed_at": claimed_at,
            "lease_expires_at": lease_expires_at,
            "deadline_at": deadline_at,
        },
    )
    connection.execute(
        sa.text(
            """
            UPDATE processing_run
            SET state = 'claimed', current_attempt_no = :attempt_no,
                current_attempt_token = :attempt_token,
                lease_expires_at = :lease_expires_at,
                attempt_deadline_at = :deadline_at, next_attempt_at = NULL,
                updated_at = :claimed_at
            WHERE id = :run_id
            """
        ),
        {
            "run_id": run_id,
            "attempt_no": attempt_no,
            "attempt_token": attempt_token,
            "lease_expires_at": lease_expires_at,
            "deadline_at": deadline_at,
            "claimed_at": claimed_at,
        },
    )
    return AttemptClaim(
        run_id=run_id,
        invoice_id=run["invoice_id"],
        processing_intent_id=run["processing_intent_id"],
        attempt_id=attempt_id,
        attempt_no=attempt_no,
        attempt_token=attempt_token,
        lease_expires_at=lease_expires_at,
        attempt_deadline_at=deadline_at,
    )


def complete_processing_attempt(
    connection: Connection,
    run_id: UUID,
    attempt_token: UUID,
    *,
    outcome: AttemptOutcome = "succeeded",
    now: datetime | None = None,
    retry_at: datetime | None = None,
) -> CompletionResult:
    """Accept a completion only from the current, non-expired token.

    An old delivery never overwrites a newer result.  It remains represented by
    its attempt history (normally already marked ``stale`` by the reaper).
    """
    if outcome not in {"succeeded", "retry_wait", "failed_permanent"}:
        raise ValueError("unsupported processing outcome")
    run = connection.execute(
        sa.text(
            "SELECT * FROM processing_run WHERE id = :run_id FOR UPDATE"
        ),
        {"run_id": run_id},
    ).mappings().one_or_none()
    if run is None:
        return CompletionResult(False, "missing")
    attempt = connection.execute(
        sa.text(
            """
            SELECT id, state FROM processing_attempt
            WHERE processing_run_id = :run_id AND attempt_token = :attempt_token
            FOR UPDATE
            """
        ),
        {"run_id": run_id, "attempt_token": attempt_token},
    ).mappings().one_or_none()
    if attempt is None:
        return CompletionResult(False, "missing")
    finished_at = database_now(connection, now)
    if (
        run["state"] != "claimed"
        or run["current_attempt_token"] != attempt_token
        or attempt["state"] != "claimed"
        or finished_at > run["attempt_deadline_at"]
    ):
        return CompletionResult(False, "stale")

    next_attempt_at = retry_at if outcome == "retry_wait" else None
    if outcome == "retry_wait" and next_attempt_at is None:
        next_attempt_at = finished_at
    # Keep the original row locks if either update waits past the deadline.
    with connection.begin_nested() as completion:
        connection.execute(
            sa.text(
                """
                UPDATE processing_attempt
                SET state = :outcome, finished_at = :finished_at
                WHERE id = :attempt_id AND state = 'claimed'
                """
            ),
            {"outcome": outcome, "finished_at": finished_at, "attempt_id": attempt["id"]},
        )
        connection.execute(
            sa.text(
                """
                UPDATE processing_run
                SET state = :outcome, current_attempt_token = NULL,
                    lease_expires_at = NULL, attempt_deadline_at = NULL,
                    next_attempt_at = :next_attempt_at,
                    finished_at = CASE WHEN :terminal THEN :finished_at ELSE NULL END,
                    updated_at = :finished_at
                WHERE id = :run_id AND current_attempt_token = :attempt_token
                """
            ),
            {
                "outcome": outcome,
                "next_attempt_at": next_attempt_at,
                "terminal": outcome != "retry_wait",
                "finished_at": finished_at,
                "run_id": run_id,
                "attempt_token": attempt_token,
            },
        )
        if database_now(connection, now) <= run["attempt_deadline_at"]:
            return CompletionResult(True, "completed")
        completion.rollback()
    return CompletionResult(False, "stale")
