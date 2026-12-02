"""PostgreSQL authority for invoice deletion, artifact targets and tombstones."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.clock import database_now
from app.persistence.models.core import document_asset, extraction_revision, invoice
from app.persistence.models.deletion import (
    csv_protected_artifact,
    deletion_artifact_target,
    deletion_intent,
    deletion_tombstone,
)
from app.persistence.models.effects import (
    effect_reconciliation,
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    sheets_destination,
)
from app.persistence.models.processing import (
    processing_attempt,
    processing_intent,
    processing_run,
    queue_publication,
)
from app.persistence.models.review import (
    audit_event,
    duplicate_disposition,
    field_evidence,
    invoice_lifecycle_decision,
    review_decision,
    validation_finding,
)
from app.persistence.repositories import csv_snapshots
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.invoices import cas_update_invoice, lock_invoice

_ACTIVE_PROCESSING = ("pending", "claimed", "retry_wait")
_CANCELLABLE_EFFECT = ("intended", "retry_wait")
_REASON = "operator_requested"


class DeletionBlocked(RuntimeError):
    """The current authorities prevent deletion admission."""

    def __init__(self, code: str, reason: str):
        super().__init__(code)
        self.code = code
        self.reason = reason


class DeletionInvariantError(RuntimeError):
    """The durable artifact targets disagree with their authority rows."""


@dataclass(frozen=True)
class DeletionClaim:
    id: UUID
    invoice_id: UUID
    workspace_id: UUID
    deletion_token: UUID
    lease_token: UUID
    lease_expires_at: datetime


@dataclass(frozen=True)
class DeletionTarget:
    id: UUID
    storage_key: UUID
    kind: Literal["document", "csv"]
    document_asset_id: UUID | None
    csv_snapshot_id: UUID | None
    csv_artifact_id: UUID | None


def lock_invoice_for_deletion(
    connection: Connection, *, workspace_id: UUID, invoice_id: UUID,
) -> RowMapping | None:
    """Lock runs, their attempts, then the invoice in a READ COMMITTED transaction."""
    run_owner = sa.and_(
        processing_run.c.invoice_id == invoice_id,
        sa.exists().where(invoice.c.id == invoice_id, invoice.c.workspace_id == workspace_id),
    )
    runs = list(connection.scalars(
        sa.select(processing_run.c.id)
        .where(run_owner)
        .order_by(processing_run.c.id)
        .with_for_update()
    ))
    if runs:
        connection.execute(
            sa.select(processing_attempt.c.id)
            .where(processing_attempt.c.processing_run_id.in_(runs))
            .order_by(processing_attempt.c.processing_run_id, processing_attempt.c.attempt_no)
            .with_for_update()
        ).all()
    row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None:
        return None

    current_runs = list(connection.scalars(
        sa.select(processing_run.c.id)
        .where(processing_run.c.invoice_id == invoice_id)
        .order_by(processing_run.c.id)
    ))
    if runs != current_runs:
        # A reprocess may have won the invoice lock after our first discovery.
        # The caller must end this transaction before another lock attempt.
        raise DeletionBlocked("ACTIVE_WORK", "processing_set_changed")
    return row


def admit_deletion(
    connection: Connection,
    *,
    locked_invoice: RowMapping,
    actor_id: UUID,
    deletion_request_id: UUID,
    accept_local_only_if_remote_unknown: bool = False,
) -> RowMapping:
    """Accept once after the caller locks the invoice and checks its current ETag.

    Command receipt reservation/completion belongs to the caller's transaction.
    """
    invoice_id = locked_invoice["id"]
    workspace_id = locked_invoice["workspace_id"]
    if locked_invoice["lifecycle"] not in ("active", "rejected"):
        raise DeletionBlocked("STATE_CONFLICT", "invoice_lifecycle")
    if _has_active_processing(connection, invoice_id):
        raise DeletionBlocked("ACTIVE_WORK", "processing")

    asset = _lock_document(connection, invoice_id)
    effects, reconciliations = _lock_effect_history(connection, workspace_id, invoice_id)
    remote_unknown = _remote_unknown(
        connection, effects, reconciliations, accept_local_only_if_remote_unknown,
    )
    snapshots = csv_snapshots.lock_containing_snapshots(
        connection, workspace_id=workspace_id, invoice_id=invoice_id,
    )
    now = database_now(connection)
    if any(csv_snapshots.lease_is_active(connection, row["id"], now) for row in snapshots):
        raise DeletionBlocked("ACTIVE_WORK", "csv_lease")

    changed = cas_update_invoice(
        connection, workspace_id=workspace_id, invoice_id=invoice_id,
        expected_state_version=locked_invoice["state_version"],
        changes={"lifecycle": "deletion_pending"},
    )
    if not changed.applied:
        raise DeletionBlocked("STATE_CONFLICT", "invoice_version")
    if asset is not None:
        connection.execute(
            sa.update(document_asset).where(document_asset.c.id == asset["id"])
            .values(retention_state="deletion_pending")
        )
    intent = connection.execute(
        sa.insert(deletion_intent).values(
            id=deletion_request_id, invoice_id=invoice_id, workspace_id=workspace_id,
            actor_id=actor_id, reason_code=_REASON, deletion_token=uuid4(),
            remote_state_unknown_accepted=remote_unknown, due_at=now,
            created_at=now, updated_at=now,
        ).returning(deletion_intent)
    ).mappings().one()
    target_owner = dict(
        deletion_intent_id=deletion_request_id, invoice_id=invoice_id,
        workspace_id=workspace_id, created_at=now,
    )
    if asset is not None:
        connection.execute(
            sa.insert(deletion_artifact_target).values(
                **target_owner, id=uuid4(), document_asset_id=asset["id"],
            )
        )
    for row in snapshots:
        csv_snapshots.invalidate_for_deletion(connection, row, now)
        if row["artifact_id"] is not None and row["artifact_state"] != "absent":
            connection.execute(
                sa.insert(deletion_artifact_target).values(
                    **target_owner, id=uuid4(), csv_snapshot_id=row["id"],
                    csv_artifact_id=row["artifact_id"],
                )
            )
    cancellable = [row["effect_id"] for row in effects if row["state"] in _CANCELLABLE_EFFECT]
    if cancellable:
        connection.execute(
            sa.update(external_effect).where(external_effect.c.effect_id.in_(cancellable))
            .values(state="cancelled", next_attempt_at=None, updated_at=now)
        )
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
        actor_id=actor_id, actor_origin="operator", action="invoice.deletion_requested",
        result="accepted", occurred_at=now,
    )
    return intent


def read_deletion(
    connection: Connection, *, workspace_id: UUID, invoice_id: UUID, deletion_request_id: UUID,
) -> RowMapping | None:
    """Project the same workspace-owned request before and after replacement."""
    intent = connection.execute(
        sa.select(deletion_intent).where(
            deletion_intent.c.id == deletion_request_id,
            deletion_intent.c.invoice_id == invoice_id,
            deletion_intent.c.workspace_id == workspace_id,
        )
    ).mappings().one_or_none()
    if intent is not None:
        return intent
    return connection.execute(
        sa.select(deletion_tombstone).where(
            deletion_tombstone.c.deletion_request_id == deletion_request_id,
            deletion_tombstone.c.invoice_id == invoice_id,
            deletion_tombstone.c.workspace_id == workspace_id,
        )
    ).mappings().one_or_none()


def due_deletions(connection: Connection, *, limit: int = 100) -> list[UUID]:
    due_at = sa.case(
        (deletion_intent.c.state == "claimed", deletion_intent.c.lease_expires_at),
        else_=deletion_intent.c.due_at,
    )
    return list(connection.scalars(
        sa.select(deletion_intent.c.id)
        .where(
            deletion_intent.c.state.in_(("pending", "retry_wait", "claimed")),
            due_at <= database_now(connection),
        )
        .order_by(due_at, deletion_intent.c.id)
        .limit(limit)
    ))


def claim_deletion(
    connection: Connection, *, deletion_request_id: UUID, lease_duration: timedelta,
) -> DeletionClaim | None:
    if lease_duration <= timedelta():
        raise ValueError("deletion lease duration must be positive")
    row = connection.execute(
        sa.select(deletion_intent).where(deletion_intent.c.id == deletion_request_id)
        .with_for_update(skip_locked=True)
    ).mappings().one_or_none()
    if row is None:
        return None
    now = database_now(connection)
    if row["state"] in ("pending", "retry_wait"):
        due = row["due_at"] <= now
    elif row["state"] == "claimed":
        due = row["lease_expires_at"] <= now
    else:
        due = False
    if not due:
        return None

    token = uuid4()
    expires_at = now + lease_duration
    connection.execute(
        sa.update(deletion_intent).where(deletion_intent.c.id == deletion_request_id)
        .values(
            state="claimed", lease_token=token, lease_expires_at=expires_at, updated_at=now,
        )
    )
    return DeletionClaim(
        deletion_request_id, row["invoice_id"], row["workspace_id"],
        row["deletion_token"], token, expires_at,
    )


def deletion_targets(
    connection: Connection, claim: DeletionClaim,
) -> tuple[DeletionTarget, ...] | None:
    """Resolve only immutable UUID addresses owned by the current worker claim."""
    if _read_claim(connection, claim) is None:
        return None
    targets = deletion_artifact_target
    source = targets.outerjoin(
        document_asset,
        sa.and_(
            targets.c.document_asset_id == document_asset.c.id,
            targets.c.invoice_id == document_asset.c.invoice_id,
        ),
    ).outerjoin(
        csv_protected_artifact,
        sa.and_(
            targets.c.csv_artifact_id == csv_protected_artifact.c.id,
            targets.c.csv_snapshot_id == csv_protected_artifact.c.csv_snapshot_id,
        ),
    )
    rows = connection.execute(
        sa.select(
            *targets.c,
            sa.func.coalesce(document_asset.c.storage_key, csv_protected_artifact.c.storage_key)
            .label("storage_key"),
        ).select_from(source)
        .where(_target_owner(claim))
        .order_by(targets.c.id)
    ).mappings()
    result = []
    for row in rows:
        if row["storage_key"] is None:
            raise DeletionInvariantError("deletion target has no owned storage address")
        result.append(DeletionTarget(
            row["id"], row["storage_key"],
            "document" if row["document_asset_id"] is not None else "csv",
            row["document_asset_id"], row["csv_snapshot_id"], row["csv_artifact_id"],
        ))
    return tuple(result)


def retry_deletion(connection: Connection, claim: DeletionClaim, *, delay: timedelta) -> bool:
    if delay < timedelta():
        raise ValueError("deletion retry delay must be nonnegative")
    if _read_claim(connection, claim, lock=True) is None:
        return False
    now = database_now(connection)
    if claim.lease_expires_at <= now:
        return False
    connection.execute(
        sa.update(deletion_intent).where(deletion_intent.c.id == claim.id)
        .values(
            state="retry_wait", lease_token=None, lease_expires_at=None,
            due_at=now + delay, updated_at=now,
        )
    )
    return True


def finish_deletion(
    connection: Connection, claim: DeletionClaim, *, absent_target_ids: Collection[UUID],
) -> bool:
    """Commit all local absence proofs, content erasure and the minimal tombstone."""
    row = lock_invoice_for_deletion(
        connection, workspace_id=claim.workspace_id, invoice_id=claim.invoice_id,
    )
    if row is None or row["lifecycle"] != "deletion_pending":
        return False
    asset = _lock_document(connection, claim.invoice_id)
    intent = _read_claim(connection, claim, lock=True)
    if intent is None or _has_active_processing(connection, claim.invoice_id):
        return False
    effects, reconciliations = _lock_effect_history(
        connection, claim.workspace_id, claim.invoice_id,
    )
    try:
        _remote_unknown(
            connection, effects, reconciliations, intent["remote_state_unknown_accepted"],
        )
    except DeletionBlocked:
        return False

    snapshots = csv_snapshots.lock_containing_snapshots(
        connection, workspace_id=claim.workspace_id, invoice_id=claim.invoice_id,
    )
    targets = list(connection.execute(
        sa.select(deletion_artifact_target).where(_target_owner(claim))
    ).mappings())
    now = database_now(connection)
    if (
        claim.lease_expires_at <= now
        or any(csv_snapshots.lease_is_active(connection, row["id"], now) for row in snapshots)
        or not _has_complete_absence_proof(asset, snapshots, targets, absent_target_ids)
    ):
        return False

    for snapshot in snapshots:
        csv_snapshots.confirm_artifact_absence(
            connection, snapshot, now, consume_deletion_targets=True,
        )
    connection.execute(
        sa.update(deletion_artifact_target).where(_target_owner(claim))
        .values(absence_confirmed_at=now)
    )
    connection.execute(sa.delete(deletion_artifact_target).where(_target_owner(claim)))
    _scrub_content(connection, claim, [effect["effect_id"] for effect in effects])
    connection.execute(sa.delete(deletion_intent).where(deletion_intent.c.id == claim.id))
    connection.execute(sa.delete(invoice).where(
        invoice.c.id == claim.invoice_id, invoice.c.workspace_id == claim.workspace_id,
    ))
    connection.execute(
        sa.insert(deletion_tombstone).values(
            invoice_id=claim.invoice_id, workspace_id=claim.workspace_id,
            deleted_at=now, actor_id=intent["actor_id"], reason_code=_REASON,
            deletion_request_id=claim.id,
            remote_state_unknown=intent["remote_state_unknown_accepted"],
        )
    )
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=claim.workspace_id,
        actor_origin="system", action="invoice.deletion_completed", result="succeeded",
        safe_detail={"invoice_id": str(claim.invoice_id), "deletion_request_id": str(claim.id)},
        occurred_at=now,
    )
    return True


def _has_active_processing(connection: Connection, invoice_id: UUID) -> bool:
    return bool(connection.scalar(sa.select(sa.exists().where(
        processing_run.c.invoice_id == invoice_id,
        processing_run.c.state.in_(_ACTIVE_PROCESSING),
    ))))


def has_active_deletion_work(connection: Connection, workspace_id: UUID, invoice_id: UUID) -> bool:
    """Read-only eligibility hint. Admission acquires and checks every authority again."""
    if _has_active_processing(connection, invoice_id):
        return True
    effect = external_effect.c
    recovery = effect_reconciliation.c
    external = sa.exists().where(
        effect.workspace_id == workspace_id,
        effect.invoice_id == invoice_id,
        sa.or_(
            effect.state == "claimed",
            sa.exists().where(recovery.effect_id == effect.effect_id, recovery.state == "claimed"),
        ),
    )
    return bool(connection.scalar(sa.select(external))) or csv_snapshots.member_lease_is_active(
        connection, workspace_id=workspace_id, invoice_id=invoice_id, now=database_now(connection),
    )


def _lock_document(connection: Connection, invoice_id: UUID) -> RowMapping | None:
    return connection.execute(
        sa.select(document_asset).where(document_asset.c.invoice_id == invoice_id)
        .with_for_update()
    ).mappings().one_or_none()


def _lock_effect_history(
    connection: Connection, workspace_id: UUID, invoice_id: UUID,
) -> tuple[list[RowMapping], list[RowMapping]]:
    connection.execute(
        sa.select(integration_configuration.c.id)
        .where(integration_configuration.c.workspace_id == workspace_id)
        .with_for_update()
    ).all()
    connection.execute(
        sa.select(sheets_destination.c.id)
        .where(
            sheets_destination.c.invoice_id == invoice_id,
            sheets_destination.c.workspace_id == workspace_id,
        )
        .order_by(sheets_destination.c.id)
        .with_for_update()
    ).all()
    effects = list(connection.execute(
        sa.select(external_effect)
        .where(external_effect.c.invoice_id == invoice_id, external_effect.c.workspace_id == workspace_id)
        .order_by(external_effect.c.effect_id)
        .with_for_update()
    ).mappings())
    if not effects:
        return effects, []
    effect_ids = [row["effect_id"] for row in effects]
    connection.execute(
        sa.select(external_effect_attempt.c.id)
        .where(external_effect_attempt.c.effect_id.in_(effect_ids))
        .order_by(external_effect_attempt.c.effect_id, external_effect_attempt.c.attempt_no)
        .with_for_update()
    ).all()
    reads = list(connection.execute(
        sa.select(effect_reconciliation)
        .where(effect_reconciliation.c.effect_id.in_(effect_ids))
        .order_by(effect_reconciliation.c.effect_id, effect_reconciliation.c.id)
        .with_for_update()
    ).mappings())
    return effects, reads


def _remote_unknown(
    connection: Connection, effects: list[RowMapping], reads: list[RowMapping],
    accept_local_only: bool,
) -> bool:
    if any(row["state"] == "claimed" for row in effects):
        raise DeletionBlocked("ACTIVE_WORK", "external_write")
    if any(row["state"] == "claimed" for row in reads):
        raise DeletionBlocked("ACTIVE_WORK", "external_read")
    if any(row["state"] == "conflict" for row in effects):
        raise DeletionBlocked("AMBIGUOUS_EXTERNAL_EFFECT", "external_conflict")
    if (
        any(row["state"] == "reconciling" for row in effects)
        or any(row["state"] == "pending" for row in reads)
    ):
        raise DeletionBlocked("AMBIGUOUS_EXTERNAL_EFFECT", "reconciliation_pending")

    ambiguous = [row for row in effects if row["state"] == "ambiguous"]
    if ambiguous and not all(_reconciliation_exhausted(connection, row, reads) for row in ambiguous):
        raise DeletionBlocked("AMBIGUOUS_EXTERNAL_EFFECT", "reconciliation_required")
    if ambiguous and not accept_local_only:
        raise DeletionBlocked("AMBIGUOUS_EXTERNAL_EFFECT", "local_only_acknowledgement")
    return bool(ambiguous)


def _reconciliation_exhausted(
    connection: Connection, effect: RowMapping, reads: list[RowMapping],
) -> bool:
    # T22 anchors its automatic read window to the current ambiguous write
    # result. A terminal unknown also covers a recorded elapsed window.
    result = connection.execute(
        sa.select(external_effect_result.c.id, external_effect_result.c.recorded_at)
        .join(external_effect_attempt, sa.and_(
            external_effect_result.c.effect_id == external_effect_attempt.c.effect_id,
            external_effect_result.c.attempt_id == external_effect_attempt.c.id,
            external_effect_result.c.attempt_token == external_effect_attempt.c.attempt_token,
        ))
        .where(
            external_effect_result.c.effect_id == effect["effect_id"],
            external_effect_attempt.c.attempt_no == effect["current_attempt_no"],
            external_effect_result.c.outcome == "ambiguous",
            external_effect_result.c.failure_category == "AMBIGUOUS",
        )
    ).one_or_none()
    return result is not None and any(
        row["effect_id"] == effect["effect_id"]
        and row["intent"] == "ambiguous_reconcile"
        and row["request_id"] == result.id
        and row["created_at"] == result.recorded_at
        and row["state"] == "unknown"
        and row["claim_token"] is None
        and row["next_read_at"] is None
        for row in reads
    )


def _read_claim(
    connection: Connection, claim: DeletionClaim, *, lock: bool = False,
) -> RowMapping | None:
    statement = sa.select(deletion_intent).where(
        deletion_intent.c.id == claim.id,
        deletion_intent.c.invoice_id == claim.invoice_id,
        deletion_intent.c.workspace_id == claim.workspace_id,
        deletion_intent.c.deletion_token == claim.deletion_token,
        deletion_intent.c.state == "claimed",
        deletion_intent.c.lease_token == claim.lease_token,
        deletion_intent.c.lease_expires_at == claim.lease_expires_at,
    )
    if lock:
        statement = statement.with_for_update()
    row = connection.execute(statement).mappings().one_or_none()
    if row is not None and row["lease_expires_at"] > database_now(connection):
        return row
    return None


def _target_owner(claim: DeletionClaim):
    return sa.and_(
        deletion_artifact_target.c.deletion_intent_id == claim.id,
        deletion_artifact_target.c.invoice_id == claim.invoice_id,
        deletion_artifact_target.c.workspace_id == claim.workspace_id,
    )


def _has_complete_absence_proof(
    asset: RowMapping | None,
    snapshots: list[RowMapping],
    targets: list[RowMapping],
    absent_target_ids: Collection[UUID],
) -> bool:
    if any(row["id"] not in absent_target_ids for row in targets):
        return False
    expected_document = {asset["id"]} if asset is not None else set()
    expected_csv = {
        (row["id"], row["artifact_id"]) for row in snapshots
        if row["artifact_id"] is not None and row["artifact_state"] != "absent"
    }
    documents = {row["document_asset_id"] for row in targets if row["document_asset_id"] is not None}
    csv = {
        (row["csv_snapshot_id"], row["csv_artifact_id"]) for row in targets
        if row["csv_snapshot_id"] is not None
    }
    return (
        documents == expected_document
        and csv == expected_csv
        and all(row["state"] in ("expired", "failed", "invalidated") for row in snapshots)
    )


def _scrub_content(connection: Connection, claim: DeletionClaim, effect_ids: list[str]) -> None:
    invoice_id = claim.invoice_id
    run_ids = sa.select(processing_run.c.id).where(processing_run.c.invoice_id == invoice_id)
    connection.execute(
        sa.update(audit_event).where(
            audit_event.c.workspace_id == claim.workspace_id,
            sa.or_(
                audit_event.c.invoice_id == invoice_id,
                sa.literal_column("audit_event.run_id", processing_run.c.id.type).in_(run_ids),
                sa.literal_column("audit_event.effect_id", external_effect.c.effect_id.type).in_(effect_ids),
            ),
        ).values(invoice_id=None, safe_detail={})
    )
    for table in (effect_reconciliation, external_effect_result, external_effect_attempt, external_effect):
        if effect_ids:
            connection.execute(sa.delete(table).where(table.c.effect_id.in_(effect_ids)))
    connection.execute(sa.delete(sheets_destination).where(
        sheets_destination.c.invoice_id == invoice_id,
        sheets_destination.c.workspace_id == claim.workspace_id,
    ))
    connection.execute(
        sa.update(invoice).where(invoice.c.id == invoice_id)
        .values(current_revision_id=None, approved_revision_id=None)
    )
    for table in (
        invoice_lifecycle_decision, review_decision, duplicate_disposition, validation_finding,
        field_evidence, extraction_revision, queue_publication,
    ):
        connection.execute(sa.delete(table).where(table.c.invoice_id == invoice_id))

    # The terminal run still references its last attempt number. PostgreSQL
    # runs the RESTRICT actions after both deletes in this single statement.
    deleted_attempts = (
        sa.delete(processing_attempt).where(processing_attempt.c.invoice_id == invoice_id)
        .returning(processing_attempt.c.id).cte("deleted_attempts")
    )
    connection.execute(
        sa.delete(processing_run).where(processing_run.c.invoice_id == invoice_id)
        .add_cte(deleted_attempts)
    )
    connection.execute(sa.delete(processing_intent).where(processing_intent.c.invoice_id == invoice_id))
    connection.execute(sa.delete(document_asset).where(document_asset.c.invoice_id == invoice_id))
