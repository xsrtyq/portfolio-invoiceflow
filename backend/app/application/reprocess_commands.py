"""Transactional acceptance of an explicit invoice reprocess command."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine, RowMapping

from app.application.review_commands import ReviewCommandError, _validate_headers
from app.domain.identities import canonical_request_hash
from app.persistence.clock import database_now
from app.persistence.models.core import document_asset, invoice, operator_account
from app.persistence.models.processing import processing_attempt, processing_intent, processing_run
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity, CommandReceipt, CommandReceiptRepository, CommandReceiptState,
    ReceiptHashMismatch, ReceiptReservationOutcome, read_after_reconnect,
)
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import cas_update_invoice, lock_invoice, read_invoice
from app.persistence.uow import UnitOfWork
from app.workers.dispatcher import ProcessingDelivery, dispatch_due


_LIVE_RUN_STATES = ("pending", "claimed", "retry_wait")


@dataclass(frozen=True)
class ReprocessAccepted:
    workspace_id: UUID
    run_id: UUID
    etag: str


class ReprocessCommandService:
    def __init__(
        self, engine: Engine, *, unclaimed_republish_seconds: int, delivery: ProcessingDelivery | None = None,
    ) -> None:
        self._engine = engine
        self._unclaimed_republish_seconds = unclaimed_republish_seconds
        self._delivery = delivery

    def reprocess(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str, reason: str, mode: str,
    ) -> ReprocessAccepted:
        key = _validate_headers(idempotency_key, if_match)
        request_hash = canonical_request_hash({"invoice_id": str(invoice_id), "reason": reason, "mode": mode})
        identity = None
        committing = False
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = connection.scalar(sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == actor_id, operator_account.c.active.is_(True),
                ))
                if workspace_id is None:
                    raise ReviewCommandError("SESSION_REQUIRED", 401)
                identity = CommandIdentity(workspace_id, actor_id, "reprocessInvoice", key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise _conflict(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None
                if reservation.outcome in (
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                ):
                    return _replay(connection, workspace_id, invoice_id, reservation.receipt)
                if reservation.outcome is not ReceiptReservationOutcome.RESERVED:
                    raise _conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)

                failure = None
                try:
                    with connection.begin_nested():
                        accepted = _accept(connection, workspace_id, actor_id, invoice_id, if_match, mode)
                except ReviewCommandError as error:
                    failure = error
                    receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                else:
                    receipts.complete(identity, response_identity=str(accepted.run_id), response_status=202)
                committing = True
                uow.commit()
                committing = False
                if failure is not None:
                    raise failure
        except Exception:
            if not committing or identity is None:
                raise
            # A lost acknowledgement must never repeat the lifecycle mutation.
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503) from None
            with self._engine.connect() as connection:
                accepted = _replay(connection, identity.workspace_id, invoice_id, receipt)
        if self._delivery is not None:
            try:
                dispatch_due(self._engine, self._delivery, unclaimed_republish_seconds=self._unclaimed_republish_seconds)
            except Exception:
                # Receipt and run are durable. A dispatcher scan can recover delivery.
                pass
        return accepted


def _accept(
    connection: Connection, workspace_id: UUID, actor_id: UUID, invoice_id: UUID, if_match: str, mode: str,
) -> ReprocessAccepted:
    # Worker claim/publication lock a run before its invoice. Take existing
    # run locks in stable order, then recheck for insertions after the invoice lock.
    live_runs = (
        sa.select(processing_run)
        .join(invoice, invoice.c.id == processing_run.c.invoice_id)
        .where(
            processing_run.c.invoice_id == invoice_id, invoice.c.workspace_id == workspace_id,
            processing_run.c.state.in_(_LIVE_RUN_STATES),
        )
        .order_by(processing_run.c.id)
    )
    locked_runs = connection.execute(live_runs.with_for_update(of=processing_run)).mappings().all()
    row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
    retention = connection.scalar(sa.select(document_asset.c.retention_state).where(
        document_asset.c.invoice_id == invoice_id,
    ).with_for_update())
    etag = invoice_authority_etag(connection, row)
    if if_match != etag:
        raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
    if row["lifecycle"] not in {"active", "rejected"}:
        raise ReviewCommandError("REPROCESS_NOT_ALLOWED", 409, current_etag=etag)
    if retention != "retained":
        raise ReviewCommandError("SOURCE_NOT_RETAINED", 409, current_etag=etag)
    if connection.scalars(live_runs.with_only_columns(processing_run.c.id)).all() != [run["id"] for run in locked_runs]:
        raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)

    intent_id, run_id = uuid4(), uuid4()
    accepted_at = database_now(connection)
    for run in locked_runs:
        _supersede(connection, run, accepted_at, etag)
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
            actor_id=actor_id, actor_origin="operator", run_id=run["id"],
            action="processing.superseded", result="stale", safe_detail={"replacement_run_id": str(run_id)},
        )
    changes = {"lifecycle": "active"}
    if row["lifecycle"] == "rejected":
        changes.update(review_state="not_ready", approved_revision_id=None)
    updated = cas_update_invoice(
        connection, workspace_id=workspace_id, invoice_id=invoice_id,
        expected_state_version=row["state_version"], changes=changes,
    )
    if updated.invoice is None or not updated.applied:
        raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
    connection.execute(sa.insert(processing_intent).values(
        id=intent_id, invoice_id=invoice_id, intent_kind="reprocess", created_at=accepted_at,
    ))
    connection.execute(sa.insert(processing_run).values(
        id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
        state="pending", created_at=accepted_at, updated_at=accepted_at,
    ))
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
        actor_id=actor_id, actor_origin="operator", run_id=run_id,
        action="invoice.reprocessed", result="accepted",
        safe_detail={"mode": mode, "reason_present": True, "processing_intent_id": str(intent_id)},
    )
    return ReprocessAccepted(workspace_id, run_id, invoice_authority_etag(connection, updated.invoice))


def _supersede(connection: Connection, run: RowMapping, at: datetime, etag: str) -> None:
    if run["state"] == "claimed":
        stale_attempt = connection.scalar(sa.update(processing_attempt).where(
            processing_attempt.c.processing_run_id == run["id"],
            processing_attempt.c.attempt_no == run["current_attempt_no"],
            processing_attempt.c.attempt_token == run["current_attempt_token"],
            processing_attempt.c.state == "claimed",
        ).values(state="stale", finished_at=at).returning(processing_attempt.c.id))
        if stale_attempt is None:
            raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
    connection.execute(sa.update(processing_run).where(processing_run.c.id == run["id"]).values(
        state="stale", finished_at=at, updated_at=at, current_attempt_token=None,
        lease_expires_at=None, attempt_deadline_at=None, next_attempt_at=None,
    ))


def _replay(
    connection: Connection, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt,
) -> ReprocessAccepted:
    if receipt.state is CommandReceiptState.FAILED and receipt.response_identity and receipt.response_status:
        raise _conflict(connection, workspace_id, invoice_id, receipt.response_identity, receipt.response_status)
    if receipt.state is not CommandReceiptState.COMPLETED:
        raise _conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
    etag = invoice_authority_etag(connection, row)
    try:
        run_id = UUID(str(receipt.response_identity))
    except ValueError:
        raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag) from None
    if receipt.response_status != 202 or connection.scalar(sa.select(processing_run.c.id).where(
        processing_run.c.id == run_id, processing_run.c.invoice_id == invoice_id,
    )) is None:
        raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
    return ReprocessAccepted(workspace_id, run_id, etag)


def _conflict(connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int) -> ReviewCommandError:
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
    etag = invoice_authority_etag(connection, row) if row is not None and row["lifecycle"] != "deleted" else None
    return ReviewCommandError(code, status, current_etag=etag)
