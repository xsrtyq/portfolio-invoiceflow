"""PostgreSQL authority for CSV membership, artifact provenance and leases."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.domain.states import CsvSnapshotState
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.deletion import (
    csv_protected_artifact,
    csv_snapshot,
    csv_snapshot_lease,
    csv_snapshot_membership,
    deletion_artifact_target,
)
from app.persistence.models.review import (
    duplicate_disposition,
    review_decision,
    validation_finding,
)


def approved_rows(connection: Connection, workspace_id: UUID) -> list[RowMapping]:
    """Select frozen pointer facts and fence invoice deletion until membership commits."""
    decision = (
        sa.select(review_decision.c.created_at.label("approved_at"))
        .where(
            review_decision.c.invoice_id == invoice.c.id,
            review_decision.c.revision_id == invoice.c.approved_revision_id,
            review_decision.c.decision.in_(("approved_auto", "approved_manual")),
            review_decision.c.accepted.is_(True),
        )
        .order_by(
            review_decision.c.approval_context_version.desc(),
            review_decision.c.created_at.desc(),
            review_decision.c.id.desc(),
        )
        .limit(1)
        .correlate(invoice)
        .lateral()
    )
    marked_distinct = sa.exists().where(
        duplicate_disposition.c.invoice_id == validation_finding.c.invoice_id,
        duplicate_disposition.c.revision_id == validation_finding.c.revision_id,
        duplicate_disposition.c.duplicate_evidence_hash
        == validation_finding.c.evidence_hash,
        duplicate_disposition.c.resolution == "mark_distinct",
    )
    blocker = sa.exists().where(
        validation_finding.c.invoice_id == invoice.c.id,
        validation_finding.c.revision_id == invoice.c.approved_revision_id,
        validation_finding.c.blocking.is_(True),
        validation_finding.c.disposition == "unresolved",
        ~sa.and_(
            validation_finding.c.finding_type == "possible_duplicate", marked_distinct
        ),
    )
    source = invoice.join(
        extraction_revision,
        sa.and_(
            extraction_revision.c.invoice_id == invoice.c.id,
            extraction_revision.c.id == invoice.c.approved_revision_id,
        ),
    ).join(decision, sa.true())
    statement = (
        sa.select(
            invoice.c.id.label("invoice_id"),
            extraction_revision.c.id.label("revision_id"),
            extraction_revision.c.fields,
            decision.c.approved_at,
        )
        .select_from(source)
        .where(
            invoice.c.workspace_id == workspace_id,
            invoice.c.lifecycle == "active",
            ~blocker,
        )
        .order_by(decision.c.approved_at, invoice.c.id)
        .with_for_update(of=invoice, read=True)
    )
    return list(connection.execute(statement).mappings())


def freeze_snapshot(
    connection: Connection,
    *,
    snapshot_id: UUID,
    workspace_id: UUID,
    actor_id: UUID,
    selection_at: datetime,
    expires_at: datetime,
    selected: list[RowMapping],
) -> UUID:
    connection.execute(
        sa.insert(csv_snapshot).values(
            id=snapshot_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            selection_at=selection_at,
            expires_at=expires_at,
            row_count=len(selected),
            created_at=selection_at,
            updated_at=selection_at,
        )
    )
    if selected:
        connection.execute(
            sa.insert(csv_snapshot_membership),
            [
                {
                    "csv_snapshot_id": snapshot_id,
                    "workspace_id": workspace_id,
                    "invoice_id": row["invoice_id"],
                    "revision_id": row["revision_id"],
                    "row_ordinal": ordinal,
                }
                for ordinal, row in enumerate(selected, start=1)
            ],
        )
    return add_lease(
        connection, snapshot_id, "generation", str(actor_id), selection_at, expires_at
    )


def snapshot_state(row: RowMapping, now: datetime) -> CsvSnapshotState:
    if row["state"] in ("ready", "generating") and row["expires_at"] <= now:
        return CsvSnapshotState.EXPIRED
    return CsvSnapshotState(row["state"])


def get_snapshot(
    connection: Connection,
    snapshot_id: UUID,
    *,
    workspace_id: UUID | None = None,
    lock: bool = False,
    skip_locked: bool = False,
) -> RowMapping | None:
    predicate = csv_snapshot.c.id == snapshot_id
    if workspace_id is not None:
        predicate = sa.and_(predicate, csv_snapshot.c.workspace_id == workspace_id)
    if lock:
        locked = connection.scalar(
            sa.select(csv_snapshot.c.id)
            .where(predicate)
            .with_for_update(skip_locked=skip_locked)
        )
        if locked is None:
            return None
    # Fetch artifact state after the lock, with a fresh READ COMMITTED view
    # if another transaction changed its registration while we waited.
    statement = (
        sa.select(
            *csv_snapshot.c,
            csv_protected_artifact.c.id.label("artifact_id"),
            csv_protected_artifact.c.storage_key,
            csv_protected_artifact.c.sha256,
            csv_protected_artifact.c.byte_size,
            csv_protected_artifact.c.state.label("artifact_state"),
        )
        .select_from(csv_snapshot.outerjoin(csv_protected_artifact))
        .where(predicate)
    )
    return connection.execute(statement).mappings().one_or_none()


def lock_containing_snapshots(
    connection: Connection, *, workspace_id: UUID, invoice_id: UUID,
) -> list[RowMapping]:
    """Acquire snapshot locks in UUID order after locking the owning invoice."""
    member = csv_snapshot_membership.c
    owner = sa.and_(member.workspace_id == workspace_id, member.invoice_id == invoice_id)
    snapshot_ids = list(connection.scalars(
        sa.select(member.csv_snapshot_id).where(owner).order_by(member.csv_snapshot_id)
    ))
    rows = []
    for snapshot_id in snapshot_ids:
        row = get_snapshot(connection, snapshot_id, workspace_id=workspace_id, lock=True)
        # Cleanup may have consumed this membership while the lock was blocked.
        if row is not None and connection.scalar(sa.select(sa.exists().where(
            owner, member.csv_snapshot_id == snapshot_id,
        ))):
            rows.append(row)
    return rows


def invalidate_for_deletion(connection: Connection, row: RowMapping, now: datetime) -> None:
    """Stop generation or download under the shared snapshot lock."""
    if row["state"] == "ready":
        set_snapshot_state(connection, row["id"], "invalidated", now)
    elif row["state"] == "generating":
        state = "expired" if row["expires_at"] <= now else "failed"
        set_snapshot_state(connection, row["id"], state, now)


def add_lease(
    connection: Connection,
    snapshot_id: UUID,
    kind: str,
    holder: str,
    now: datetime,
    expires_at: datetime,
) -> UUID:
    token = uuid4()
    connection.execute(
        sa.insert(csv_snapshot_lease).values(
            id=uuid4(),
            csv_snapshot_id=snapshot_id,
            lease_kind=kind,
            lease_token=token,
            holder_id=holder,
            expires_at=expires_at,
            created_at=now,
        )
    )
    return token


def lease_is_active(
    connection: Connection,
    snapshot_id: UUID,
    now: datetime,
    *,
    token: UUID | None = None,
) -> bool:
    statement = _active_lease(snapshot_id, now)
    if token is not None:
        statement = statement.where(csv_snapshot_lease.c.lease_token == token)
    return bool(connection.scalar(sa.select(statement)))


def member_lease_is_active(
    connection: Connection, *, workspace_id: UUID, invoice_id: UUID, now: datetime,
) -> bool:
    member = csv_snapshot_membership.c
    return bool(connection.scalar(sa.select(sa.exists().where(
        member.workspace_id == workspace_id,
        member.invoice_id == invoice_id,
        _active_lease(member.csv_snapshot_id, now),
    ))))


def _active_lease(snapshot_id, now: datetime):
    return sa.exists().where(
        csv_snapshot_lease.c.csv_snapshot_id == snapshot_id,
        csv_snapshot_lease.c.released_at.is_(None),
        csv_snapshot_lease.c.expires_at > now,
    )


def release_lease(connection: Connection, token: UUID, now: datetime) -> None:
    connection.execute(
        sa.update(csv_snapshot_lease)
        .where(
            csv_snapshot_lease.c.lease_token == token,
            csv_snapshot_lease.c.released_at.is_(None),
        )
        .values(released_at=sa.func.greatest(csv_snapshot_lease.c.created_at, now))
    )


def register_artifact(
    connection: Connection,
    snapshot_id: UUID,
    storage_key: UUID,
    sha256: str,
    byte_size: int,
    now: datetime,
) -> None:
    connection.execute(
        sa.insert(csv_protected_artifact).values(
            id=storage_key,
            csv_snapshot_id=snapshot_id,
            storage_key=storage_key,
            sha256=sha256,
            byte_size=byte_size,
            created_at=now,
            updated_at=now,
        )
    )


def set_snapshot_state(
    connection: Connection, snapshot_id: UUID, state: str, now: datetime
) -> None:
    connection.execute(
        sa.update(csv_snapshot)
        .where(
            csv_snapshot.c.id == snapshot_id,
        )
        .values(state=state, updated_at=now)
    )


def cleanup_candidates(
    connection: Connection, now: datetime, batch_size: int
) -> list[UUID]:
    deletion_owned = sa.exists().where(
        deletion_artifact_target.c.csv_snapshot_id == csv_snapshot.c.id
    )
    active_lease = sa.exists().where(
        csv_snapshot_lease.c.csv_snapshot_id == csv_snapshot.c.id,
        csv_snapshot_lease.c.released_at.is_(None),
        csv_snapshot_lease.c.expires_at > now,
    )
    statement = (
        sa.select(csv_snapshot.c.id)
        .where(
            csv_snapshot.c.artifact_absence_confirmed_at.is_(None),
            ~deletion_owned,
            ~active_lease,
            sa.or_(
                csv_snapshot.c.state.in_(("expired", "failed", "invalidated")),
                csv_snapshot.c.expires_at <= now,
            ),
        )
        .order_by(csv_snapshot.c.expires_at, csv_snapshot.c.id)
        .limit(batch_size)
    )
    return list(connection.execute(statement).scalars())


def owned_by_deletion(connection: Connection, snapshot_id: UUID) -> bool:
    return bool(
        connection.scalar(
            sa.select(
                sa.exists().where(
                    deletion_artifact_target.c.csv_snapshot_id == snapshot_id,
                )
            )
        )
    )


def mark_artifact_deleting(
    connection: Connection, artifact_id: UUID, now: datetime
) -> None:
    connection.execute(
        sa.update(csv_protected_artifact)
        .where(
            csv_protected_artifact.c.id == artifact_id,
            csv_protected_artifact.c.state == "present",
        )
        .values(state="deleting", updated_at=now)
    )


def confirm_artifact_absence(
    connection: Connection, row: RowMapping, now: datetime, *,
    consume_deletion_targets: bool = False,
) -> None:
    """Record proof and clear all members under their common snapshot row lock."""
    targets = deletion_artifact_target.c
    if not consume_deletion_targets and owned_by_deletion(connection, row["id"]):
        raise RuntimeError("snapshot absence confirmation belongs to invoice deletion")
    if row["artifact_id"] is not None and row["artifact_state"] != "absent":
        connection.execute(
            sa.update(csv_protected_artifact)
            .where(
                csv_protected_artifact.c.id == row["artifact_id"],
            )
            .values(state="absent", absence_confirmed_at=now, updated_at=now)
        )
    connection.execute(
        sa.update(csv_snapshot)
        .where(
            csv_snapshot.c.id == row["id"],
        )
        .values(artifact_absence_confirmed_at=now, updated_at=now)
    )
    if consume_deletion_targets and row["artifact_id"] is not None:
        # A confirmed immutable artifact belongs to every affected member.
        # Target rows are written only with this snapshot held, so no other
        # invoice or deletion intent lock is needed to consume their targets.
        target = sa.and_(
            targets.csv_snapshot_id == row["id"], targets.csv_artifact_id == row["artifact_id"],
        )
        connection.execute(
            sa.update(deletion_artifact_target).where(target).values(absence_confirmed_at=now)
        )
        connection.execute(sa.delete(deletion_artifact_target).where(target))
    connection.execute(
        sa.delete(csv_snapshot_membership).where(
            csv_snapshot_membership.c.csv_snapshot_id == row["id"],
        )
    )
