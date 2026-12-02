"""Durable processing publication with PostgreSQL as the sole work authority.

The queue is deliberately only a wake-up/delivery mechanism.  A publication is
reserved in the same transaction that observes a due run; the actual Huey call
happens only after that transaction has committed.

Which runs the dispatcher still owes a publication, and in which order, is
defined once in ``_owed_publication_runs``.  The scan and the health
observation both read it, so "dispatcher backlog" cannot drift away from what
the dispatcher selects.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.persistence.clock import database_now

logger = logging.getLogger("invoiceflow.workers.dispatcher")


# A generation is defined only for the two valid due-state shapes.
_GENERATION = "CASE WHEN run.state = 'pending' AND run.current_attempt_no IS NULL THEN 0 WHEN run.state = 'retry_wait' AND run.current_attempt_no > 0 THEN run.current_attempt_no END"
_DUE_AT = "CASE WHEN run.state = 'retry_wait' THEN run.next_attempt_at ELSE run.created_at END"

def _owed_publication_runs(*, match_run: bool = False) -> str:
    target = "AND run.id = :run_id" if match_run else ""
    return f"""
            FROM processing_run AS run
            LEFT JOIN LATERAL (
                SELECT id, publication_sequence, publication_token, state, published_at, reserved_attempt_no
                FROM queue_publication
                WHERE processing_intent_id = run.processing_intent_id
                ORDER BY publication_sequence DESC LIMIT 1
            ) AS latest ON TRUE
            WHERE ((run.state = 'pending' AND run.current_attempt_no IS NULL)
                OR (
                    run.state = 'retry_wait' AND run.current_attempt_no > 0 AND run.next_attempt_at <= :now
                ))
              AND NOT COALESCE(latest.state = 'published'
                AND latest.reserved_attempt_no = ({_GENERATION})
                AND :now < latest.published_at + CAST(:republish_interval AS interval), FALSE)
              {target}
            ORDER BY {_DUE_AT}, run.created_at, run.id
    """


@dataclass(frozen=True)
class PublicationReservation:
    """A durable queue-delivery reservation, safe to publish more than once."""

    publication_id: UUID
    invoice_id: UUID
    processing_intent_id: UUID
    publication_token: UUID


class ProcessingDelivery:
    """Minimal post-commit delivery boundary implemented by the Huey adapter."""

    def publish(self, reservation: PublicationReservation) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class OwedPublications:
    """Due runs the dispatcher has not published, as one observation.

    ``count`` is capped at the requested limit.  ``oldest_owed_since`` is the
    earliest instant from which an observed run has been owed a publication.
    """

    count: int
    oldest_owed_since: datetime | None


def observe_owed_publications(
    connection: Connection,
    *,
    now: datetime,
    unclaimed_republish_seconds: int,
    limit: int,
) -> OwedPublications:
    """Report, without locking or reserving, what a scan at ``now`` would select.

    A run has been owed a publication since it became due or, if later, since
    its last covering publication aged out.  A reservation that is still being
    delivered, or whose delivery failed, does not move that instant.
    At most ``limit`` runs are read, in the dispatcher's own order.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    observed = connection.execute(
        sa.text(f"""
            SELECT count(*) AS owed_count,
                   min(GREATEST(owed.due_at, COALESCE((
                       SELECT max(earlier.published_at + CAST(:republish_interval AS interval))
                       FROM queue_publication AS earlier
                       WHERE earlier.processing_intent_id = owed.processing_intent_id
                         AND earlier.state = 'published'
                         AND earlier.reserved_attempt_no = owed.generation
                         AND earlier.published_at + CAST(:republish_interval AS interval) <= :now
                   ), owed.due_at))) AS oldest_owed_since
            FROM (
                SELECT run.processing_intent_id, {_DUE_AT} AS due_at, ({_GENERATION}) AS generation
                {_owed_publication_runs()}
                LIMIT :limit
            ) AS owed
        """), {"now": now, "republish_interval": _republish_interval(unclaimed_republish_seconds), "limit": limit},
    ).mappings().one()
    return OwedPublications(observed["owed_count"], observed["oldest_owed_since"])


def reserve_due_publications(
    connection: Connection,
    *,
    unclaimed_republish_seconds: int,
    now: datetime | None = None,
    batch_size: int = 100,
    run_id: UUID | None = None,
) -> list[PublicationReservation]:
    """Reserve at most ``batch_size`` publications under row locks.

    A still-reserved row is reused after a process crash before queue publish.
    Published wake-ups suppress another publication only for the configured
    ``unclaimed_republish_seconds``; due runs therefore remain discoverable
    until claimed, even after publish.
    A targeted reservation uses the same rules and locks only its run.
    No delivery is made while this transaction is active.
    """
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")
    republish_interval = _republish_interval(unclaimed_republish_seconds)
    observed_at = database_now(connection, now)
    invalid_run_ids = connection.execute(sa.text("""
        SELECT id FROM processing_run
        WHERE ((state = 'pending' AND current_attempt_no IS NOT NULL)
           OR (state = 'retry_wait' AND (current_attempt_no IS NULL OR current_attempt_no <= 0 OR next_attempt_at IS NULL)))
          AND (CAST(:run_id AS uuid) IS NULL OR id = :run_id)
        ORDER BY id LIMIT 100
    """), {"run_id": run_id}).scalars().all()
    for invalid_run_id in invalid_run_ids:
        logger.warning("invalid processing generation", extra={"event_fields": {
            "level": "WARNING",
            "service": "invoiceflow",
            "event_name": "invalid_processing_generation",
            "run_id": str(invalid_run_id),
        }})
    owed_runs = _owed_publication_runs(match_run=run_id is not None)
    due_runs = connection.execute(sa.text(f"""
        SELECT run.id {owed_runs}
        LIMIT :batch_size FOR UPDATE OF run SKIP LOCKED
    """), {"now": observed_at, "republish_interval": republish_interval, "batch_size": batch_size,
           "run_id": run_id}).mappings().all()

    reservations: list[PublicationReservation] = []
    for candidate in due_runs:
        run = connection.execute(sa.text("""
            SELECT id, invoice_id, processing_intent_id, state, current_attempt_no, next_attempt_at
            FROM processing_run WHERE id = :id
        """), {"id": candidate["id"]}).mappings().one()
        latest = connection.execute(sa.text("""
            SELECT id, publication_sequence FROM queue_publication
            WHERE processing_intent_id = :intent_id
            ORDER BY publication_sequence DESC LIMIT 1 FOR UPDATE
        """), {"intent_id": run["processing_intent_id"]}).mappings().one_or_none()
        if latest is not None:
            latest = connection.execute(sa.text("""
                SELECT id, publication_sequence, publication_token, state, published_at, reserved_attempt_no
                FROM queue_publication WHERE id = :id
            """), {"id": latest["id"]}).mappings().one()
        locked_at = database_now(connection, now)
        locked_owed = connection.execute(sa.text(
            "SELECT run.id " + _owed_publication_runs(match_run=True)
        ), {"now": locked_at, "republish_interval": republish_interval, "run_id": run["id"]}).scalar_one_or_none()
        if locked_owed is None:
            continue
        generation = 0 if run["state"] == "pending" else run["current_attempt_no"]
        if latest is not None and latest["reserved_attempt_no"] == generation and latest["state"] == "reserved":
            reservations.append(PublicationReservation(latest["id"], run["invoice_id"], run["processing_intent_id"], latest["publication_token"]))
            continue
        sequence = 1 if latest is None else latest["publication_sequence"] + 1
        reservation = PublicationReservation(uuid4(), run["invoice_id"], run["processing_intent_id"], uuid4())
        connection.execute(sa.text("""
            INSERT INTO queue_publication
                (id, invoice_id, processing_intent_id, publication_sequence,
                 publication_token, state, created_at, reserved_attempt_no)
            VALUES (:id, :invoice_id, :intent_id, :sequence, :token, 'reserved', :created_at, :generation)
        """), {"id": reservation.publication_id, "invoice_id": reservation.invoice_id,
                "intent_id": reservation.processing_intent_id, "sequence": sequence,
                "token": reservation.publication_token, "created_at": locked_at, "generation": generation})
        reservations.append(reservation)
    return reservations


def publish_reservations(
    engine: Engine,
    delivery: ProcessingDelivery,
    reservations: Iterable[PublicationReservation],
    *,
    now: datetime | None = None,
) -> None:
    """Deliver reservations after commit and durably record each outcome."""
    for reservation in reservations:
        try:
            delivery.publish(reservation)
        except BaseException:
            _record_result(engine, reservation, "failed", now)
            raise
        else:
            _record_result(engine, reservation, "published", now)


def _record_result(engine: Engine, reservation: PublicationReservation, state: str, now: datetime | None) -> None:
    for retry in range(3):
        try:
            with engine.begin() as connection:
                row = connection.execute(sa.text("SELECT id FROM queue_publication WHERE id = :id FOR UPDATE"), {"id": reservation.publication_id}).scalar_one_or_none()
                if row is None:
                    return
                current = connection.execute(sa.text("SELECT state, publication_token FROM queue_publication WHERE id = :id"), {"id": row}).mappings().one()
                if current["state"] != "reserved" or current["publication_token"] != reservation.publication_token:
                    return
                finished = database_now(connection, now)
                connection.execute(sa.text("""
                    UPDATE queue_publication SET state=:state, completed_at=:finished,
                        published_at=:published_at
                    WHERE id=:id AND publication_token=:token AND state='reserved'
                """), {"state": state, "finished": finished, "published_at": finished if state == "published" else None, "id": row, "token": reservation.publication_token})
            return
        except sa.exc.DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != "40001" or retry == 2:
                raise


def dispatch_due(
    engine: Engine,
    delivery: ProcessingDelivery,
    *,
    unclaimed_republish_seconds: int,
    now: datetime | None = None,
    batch_size: int = 100,
) -> list[PublicationReservation]:
    """Perform one PostgreSQL scan and the corresponding post-commit delivery."""
    for retry in range(3):
        try:
            with engine.begin() as connection:
                reservations = reserve_due_publications(
                    connection, unclaimed_republish_seconds=unclaimed_republish_seconds,
                    now=now, batch_size=batch_size,
                )
            break
        except sa.exc.DBAPIError as error:
            state = getattr(error.orig, "sqlstate", None)
            conflict = False
            if state == "23505" and getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "uq_queue_publication_intent_sequence" and isinstance(error.params, dict):
                with engine.connect() as connection:
                    latest = connection.execute(sa.text("SELECT max(publication_sequence) FROM queue_publication WHERE processing_intent_id=:id"), {"id": error.params.get("intent_id")}).scalar_one()
                conflict = latest is not None and latest >= error.params.get("sequence", 0)
            if retry == 2 or (state != "40001" and not conflict):
                raise
    publish_reservations(engine, delivery, reservations, now=now)
    return reservations


def _republish_interval(unclaimed_republish_seconds: int) -> timedelta:
    if unclaimed_republish_seconds < 1:
        # Zero or less would republish every unclaimed run on every scan.
        raise ValueError("unclaimed_republish_seconds must be positive")
    return timedelta(seconds=unclaimed_republish_seconds)
