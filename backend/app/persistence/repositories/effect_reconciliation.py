"""Durable scheduling and fenced publication of read-only Sheets recovery."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, RowMapping

from app.domain.effects import RecoveryIntent
from app.domain.identities import SheetsDestinationIdentity
from app.integrations.sheets.base import SheetsReadResult
from app.integrations.sheets.reconcile import (
    ExpectedSheetsRow,
    ReadObservation,
    ReadOutcome,
    classify_read,
    expected_sheets_row,
)
from app.persistence.clock import database_now
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.effects import (
    effect_reconciliation as reconciliation,
    external_effect as effect,
    external_effect_attempt as attempt,
    external_effect_result as result,
    integration_configuration_version as version,
)
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.effects import _frozen_approved_at, _lock_effect

if TYPE_CHECKING:
    from app.persistence.repositories.effects import EffectAdapterMode


_ACTIVE = ("pending", "claimed")
_DELETION_STATES = ("deletion_pending", "deleted")
# +230s is the last due time from the persisted ambiguous write result.
# Start admission and result publication have separate exclusive deadlines.
_READ_OFFSETS = (0, 5, 20, 50, 110, 230)
_READ_TIMEOUT = timedelta(seconds=15)
_START_GRACE = timedelta(seconds=5)
_AUTOMATIC_START_WINDOW = timedelta(seconds=_READ_OFFSETS[-1]) + _START_GRACE
_STATE_FOR_INTENT = {
    RecoveryIntent.AMBIGUOUS_RECONCILE: "ambiguous",
    RecoveryIntent.CONFLICT_RECHECK: "conflict",
}


@dataclass(frozen=True)
class ReconciliationGrant:
    reconciliation_id: UUID
    effect_id: str
    intent: RecoveryIntent
    request_id: UUID
    claim_token: UUID
    lease_expires_at: datetime
    read_count: int
    attempt_no: int
    workspace_id: UUID
    configuration_version: int
    mode: str
    destination: SheetsDestinationIdentity
    expected_row: ExpectedSheetsRow | None = field(repr=False)


def schedule_ambiguous(connection: Connection, *, effect_id: str) -> UUID | None:
    """Persist one automatic window for the current ambiguous write result.

    May run inside the write-result transaction, after its authority locks and
    updates, or from the worker to discover unscheduled legacy results.
    """
    locked = _lock_effect(connection, effect_id)
    if (
        locked is None
        or not _recovery_allowed(locked.invoice)
        or locked.effect["state"] != "ambiguous"
    ):
        return None
    target = locked.effect
    write_result = _current_ambiguous_write(connection, effect_id)
    if write_result is None:
        return None
    active = _active_intent(connection, effect_id)
    if active is not None:
        return active["id"] if active["intent"] == RecoveryIntent.AMBIGUOUS_RECONCILE else None
    return _insert_intent(
        connection, target, RecoveryIntent.AMBIGUOUS_RECONCILE, write_result["id"],
        actor_id=None, window_anchor=write_result["recorded_at"],
    )


def schedule_manual(
    connection: Connection,
    target: RowMapping,
    *,
    invoice_row: RowMapping,
    intent: RecoveryIntent,
    request_id: UUID,
    actor_id: UUID,
    operator_reason: str,
) -> UUID | None:
    """Accept or share a typed intent with the target effect already locked."""
    if not _recovery_allowed(invoice_row) or target["state"] != _STATE_FOR_INTENT[intent]:
        return None
    active = _active_intent(connection, target["effect_id"])
    if active is not None:
        if active["intent"] != intent:
            return None
        _audit(
            connection, target, active["id"], intent, "shared", database_now(connection),
            actor_id=actor_id, operator_reason=operator_reason,
        )
        return active["id"]
    if intent is RecoveryIntent.AMBIGUOUS_RECONCILE:
        write_result = _current_ambiguous_write(connection, target["effect_id"])
        if write_result is not None and not connection.scalar(sa.select(sa.exists().where(
            reconciliation.c.effect_id == target["effect_id"],
            reconciliation.c.intent == intent,
            reconciliation.c.request_id == write_result["id"],
        ))):
            automatic_id = _insert_intent(
                connection, target, intent, write_result["id"], actor_id=actor_id,
                window_anchor=write_result["recorded_at"], operator_reason=operator_reason,
            )
            if automatic_id is not None:
                return automatic_id
    return _insert_intent(
        connection, target, intent, request_id, actor_id=actor_id, operator_reason=operator_reason,
    )


def unscheduled_ambiguous_effect_ids(
    connection: Connection, *, limit: int, mode: EffectAdapterMode | None = None,
) -> list[str]:
    """Find durable ambiguous writes without an automatic window or an active intent."""
    write_result = _ambiguous_write_result()
    has_schedule = sa.exists(sa.select(1).where(
        reconciliation.c.effect_id == effect.c.effect_id,
        sa.or_(
            reconciliation.c.state.in_(_ACTIVE),
            sa.and_(
                reconciliation.c.intent == RecoveryIntent.AMBIGUOUS_RECONCILE,
                reconciliation.c.request_id == write_result,
            ),
        ),
    ))
    return list(connection.scalars(sa.select(effect.c.effect_id).join(
        invoice, invoice.c.id == effect.c.invoice_id,
    ).where(
        effect.c.state == "ambiguous", write_result.is_not(None), ~has_schedule,
        invoice.c.lifecycle.not_in(_DELETION_STATES), _mode_matches(mode),
    ).order_by(effect.c.updated_at, effect.c.effect_id).limit(limit)))


def due_reconciliation_ids(
    connection: Connection, *, limit: int, mode: EffectAdapterMode | None = None,
) -> list[UUID]:
    due = sa.case(
        (reconciliation.c.state == "claimed", reconciliation.c.lease_expires_at),
        else_=reconciliation.c.next_read_at,
    )
    return list(connection.scalars(sa.select(reconciliation.c.id).join(
        effect, effect.c.effect_id == reconciliation.c.effect_id,
    ).join(invoice, invoice.c.id == effect.c.invoice_id).where(
        reconciliation.c.state.in_(_ACTIVE), due <= database_now(connection), _mode_matches(mode),
        sa.or_(reconciliation.c.state == "claimed", invoice.c.lifecycle.not_in(_DELETION_STATES)),
    ).order_by(due, reconciliation.c.id).limit(limit)))


def _mode_matches(mode: EffectAdapterMode | None):
    if mode is None:
        return sa.true()
    return sa.exists().where(
        version.c.configuration_id == effect.c.configuration_id,
        version.c.version == effect.c.configuration_version,
        version.c.mode == mode,
    )


def claim_reconciliation(connection: Connection, reconciliation_id: UUID) -> ReconciliationGrant | None:
    effect_id = connection.scalar(sa.select(reconciliation.c.effect_id).where(
        reconciliation.c.id == reconciliation_id,
    ))
    if effect_id is None:
        return None
    locked = _lock_effect(connection, effect_id)
    if locked is None:
        return None
    target = locked.effect
    read = _read_intent(connection, reconciliation_id)
    if read is None or read["effect_id"] != effect_id or read["state"] not in _ACTIVE:
        return None
    intent = RecoveryIntent(read["intent"])
    now = database_now(connection)
    if not _can_recover(target, intent):
        _update_intent(connection, read["id"], now, state="failed", next_read_at=None, completed_at=now)
        return None
    recovery_allowed = _recovery_allowed(locked.invoice)
    if read["state"] == "claimed":
        if read["lease_expires_at"] <= now:
            _record_read(
                connection, target, read, ReadObservation(ReadOutcome.UNKNOWN, "AMBIGUOUS"),
                now, resume=recovery_allowed,
            )
        return None
    if not recovery_allowed or read["next_read_at"] is None or read["next_read_at"] > now:
        return None

    config = connection.execute(sa.select(version).where(
        version.c.configuration_id == target["configuration_id"],
        version.c.version == target["configuration_version"],
    )).mappings().one()
    fields = connection.scalar(sa.select(extraction_revision.c.fields).where(
        extraction_revision.c.invoice_id == target["invoice_id"],
        extraction_revision.c.id == target["revision_id"],
    ))
    approved_at = _frozen_approved_at(connection, target) if fields is not None else None
    expected = None if approved_at is None else expected_sheets_row(
        invoice_id=target["invoice_id"],
        revision_id=target["revision_id"],
        effect_id=effect_id,
        payload_hash=target["payload_hash"],
        mapping=config["column_mapping"],
        fields=fields,
        approved_at=approved_at,
    )

    token = uuid4()
    read_count = read["read_count"] + 1
    now = database_now(connection)
    start_deadline = now + _START_GRACE
    if intent is RecoveryIntent.AMBIGUOUS_RECONCILE:
        start_deadline = min(start_deadline, _window_start_deadline(read))
        if now >= start_deadline:
            _expire_window(connection, target, read, now)
            return None
    lease_expires_at = start_deadline + _READ_TIMEOUT
    _update_intent(
        connection, read["id"], now, state="claimed", read_count=read_count,
        claim_token=token, lease_expires_at=lease_expires_at,
    )
    if target["state"] == "ambiguous":
        _update_effect(connection, target, "reconciling", now)
    return ReconciliationGrant(
        reconciliation_id, effect_id, intent, read["request_id"], token, lease_expires_at,
        read_count, target["current_attempt_no"], target["workspace_id"], target["configuration_version"],
        config["mode"], SheetsDestinationIdentity(
            str(target["configuration_id"]), target["spreadsheet_id"], target["worksheet_id"],
            str(target["invoice_id"]),
        ),
        expected,
    )


def begin_reconciliation_read(connection: Connection, grant: ReconciliationGrant) -> bool:
    """Consume the one start permission and persist a 15-second result deadline."""
    locked = _lock_effect(connection, grant.effect_id)
    if locked is None or not _recovery_allowed(locked.invoice):
        return False
    read = _read_intent(connection, grant.reconciliation_id)
    if (
        read is None
        or read["state"] != "claimed"
        or read["claim_token"] != grant.claim_token
        or read["lease_expires_at"] != grant.lease_expires_at
    ):
        return False
    now = database_now(connection)
    deadline = now + _READ_TIMEOUT
    if deadline >= grant.lease_expires_at:
        return False
    connection.execute(sa.update(reconciliation).where(
        reconciliation.c.id == grant.reconciliation_id,
    ).values(lease_expires_at=deadline, updated_at=now))
    return True


def finish_reconciliation(
    connection: Connection, grant: ReconciliationGrant, observation: SheetsReadResult,
) -> bool:
    """Publish only against the same typed intent, write attempt and live read token."""
    locked = _lock_effect(connection, grant.effect_id)
    if locked is None:
        return False
    target = locked.effect
    read = _read_intent(connection, grant.reconciliation_id)
    if (
        read is None
        or read["state"] != "claimed"
        or read["effect_id"] != grant.effect_id
        or read["intent"] != grant.intent
        or read["request_id"] != grant.request_id
        or read["read_count"] != grant.read_count
        or read["claim_token"] != grant.claim_token
        or target["current_attempt_no"] != grant.attempt_no
        or not _can_recover(target, grant.intent)
    ):
        return False
    now = database_now(connection)
    resume = _recovery_allowed(locked.invoice)
    if read["lease_expires_at"] <= now:
        _record_read(
            connection, target, read, ReadObservation(ReadOutcome.UNKNOWN, "AMBIGUOUS"), now, resume=resume,
        )
        return False
    if observation.rows and read["lease_expires_at"] == grant.lease_expires_at:
        return False
    expected = grant.expected_row
    if expected is not None and (
        expected.invoice_id != target["invoice_id"]
        or expected.revision_id != target["revision_id"]
        or expected.effect_id != target["effect_id"]
        or expected.payload_hash != target["payload_hash"]
    ):
        return False
    _record_read(connection, target, read, classify_read(expected, observation), now, resume=resume)
    return True


def _current_ambiguous_write(connection: Connection, effect_id: str) -> RowMapping | None:
    return connection.execute(_select_ambiguous_write(result.c.id, result.c.recorded_at).where(
        effect.c.effect_id == effect_id,
    )).mappings().one_or_none()


def _ambiguous_write_result():
    return _select_ambiguous_write(result.c.id).correlate(effect).scalar_subquery()


def _select_ambiguous_write(*columns):
    return sa.select(*columns).select_from(result.join(attempt, attempt.c.id == result.c.attempt_id)).where(
        result.c.effect_id == effect.c.effect_id,
        attempt.c.attempt_no == effect.c.current_attempt_no,
        result.c.outcome == "ambiguous",
        result.c.failure_category == "AMBIGUOUS",
    )


def _active_intent(connection: Connection, effect_id: str) -> RowMapping | None:
    return connection.execute(sa.select(reconciliation).where(
        reconciliation.c.effect_id == effect_id,
        reconciliation.c.state.in_(_ACTIVE),
    )).mappings().one_or_none()


def _read_intent(connection: Connection, reconciliation_id: UUID) -> RowMapping | None:
    return connection.execute(sa.select(reconciliation).where(
        reconciliation.c.id == reconciliation_id,
    ).with_for_update()).mappings().one_or_none()


def _insert_intent(
    connection: Connection,
    target: RowMapping,
    intent: RecoveryIntent,
    request_id: UUID,
    *,
    actor_id: UUID | None,
    window_anchor: datetime | None = None,
    operator_reason: str | None = None,
) -> UUID | None:
    now = database_now(connection)
    anchor = now if window_anchor is None else window_anchor
    reconciliation_id = connection.scalar(insert(reconciliation).values(
        id=uuid4(), effect_id=target["effect_id"], intent=intent, request_id=request_id,
        next_read_at=anchor, created_at=anchor, updated_at=now,
    ).on_conflict_do_nothing().returning(reconciliation.c.id))
    if reconciliation_id is not None:
        if window_anchor is not None and now >= anchor + _AUTOMATIC_START_WINDOW:
            _expire_window(connection, target, {"id": reconciliation_id, "read_count": 0}, now)
            return None
        _audit(
            connection, target, reconciliation_id, intent, "scheduled", now,
            actor_id=actor_id, operator_reason=operator_reason,
        )
    return reconciliation_id


def _recovery_allowed(invoice_row: RowMapping) -> bool:
    return invoice_row["lifecycle"] not in _DELETION_STATES


def _can_recover(target: RowMapping, intent: RecoveryIntent) -> bool:
    if intent is RecoveryIntent.CONFLICT_RECHECK:
        return target["state"] == "conflict"
    return target["state"] in ("ambiguous", "reconciling")


def _window_start_deadline(read: RowMapping) -> datetime:
    return read["created_at"] + _AUTOMATIC_START_WINDOW


def _expire_window(connection: Connection, target: RowMapping, read: Mapping, now: datetime) -> None:
    _update_intent(connection, read["id"], now, state="unknown", next_read_at=None, completed_at=now)
    _update_effect(connection, target, "ambiguous", now)
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=target["workspace_id"], invoice_id=target["invoice_id"],
        effect_id=target["effect_id"], actor_origin="system", action="effect.reconciliation_window_elapsed",
        result="unknown", safe_detail={"reconciliation_id": str(read["id"]), "read_count": read["read_count"]},
        occurred_at=now,
    )


def _record_read(
    connection: Connection, target: RowMapping, read: RowMapping, observed: ReadObservation,
    now: datetime,
    *,
    resume: bool,
) -> None:
    intent = RecoveryIntent(read["intent"])
    read_count = read["read_count"]
    next_read_at = completed_at = None
    if observed.outcome is ReadOutcome.MATCHED:
        state, effect_state = "matched", "succeeded"
    elif observed.outcome is ReadOutcome.CONFLICT:
        state, effect_state = "conflict", "conflict"
    elif (
        resume
        and intent is RecoveryIntent.AMBIGUOUS_RECONCILE
        and read_count < len(_READ_OFFSETS)
        and now < _window_start_deadline(read)
    ):
        state, effect_state = "pending", "reconciling"
        next_read_at = read["created_at"] + timedelta(seconds=_READ_OFFSETS[read_count])
    else:
        state, effect_state = "unknown", _STATE_FOR_INTENT[intent]
    if state != "pending":
        completed_at = now
    _update_intent(
        connection, read["id"], now, state=state, next_read_at=next_read_at,
        completed_at=completed_at, remote_invoice_id=observed.remote_invoice_id,
        remote_revision_id=observed.remote_revision_id, remote_effect_id=observed.remote_effect_id,
        remote_payload_hash=observed.remote_payload_hash,
    )
    _update_effect(connection, target, effect_state, now)
    _audit(
        connection, target, read["id"], intent, observed.outcome, now,
        read_count=read_count, failure_category=observed.failure_category,
    )


def _update_intent(connection: Connection, reconciliation_id: UUID, now: datetime, **values) -> None:
    connection.execute(sa.update(reconciliation).where(
        reconciliation.c.id == reconciliation_id,
    ).values({"claim_token": None, "lease_expires_at": None, "updated_at": now, **values}))


def _update_effect(connection: Connection, target: RowMapping, state: str, now: datetime) -> None:
    if state != target["state"]:
        connection.execute(sa.update(effect).where(
            effect.c.effect_id == target["effect_id"],
        ).values(state=state, updated_at=now))


def _audit(
    connection: Connection,
    target: RowMapping,
    reconciliation_id: UUID,
    intent: RecoveryIntent,
    outcome: str,
    now: datetime,
    *,
    actor_id: UUID | None = None,
    read_count: int | None = None,
    failure_category: str | None = None,
    operator_reason: str | None = None,
) -> None:
    detail = {"reconciliation_id": str(reconciliation_id), "intent": intent}
    if read_count is not None:
        detail["read_count"] = read_count
    if failure_category is not None:
        detail["failure_category"] = failure_category
    if operator_reason is not None:
        detail["operator_reason"] = operator_reason
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=target["workspace_id"],
        invoice_id=target["invoice_id"], effect_id=target["effect_id"],
        actor_origin="system" if actor_id is None else "operator", actor_id=actor_id,
        action="effect.reconciliation_read" if read_count is not None else "effect.reconciliation_scheduled",
        result=outcome, safe_detail=detail, occurred_at=now,
    )
