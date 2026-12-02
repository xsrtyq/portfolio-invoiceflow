"""Accept a manual wake-up without creating or changing processing authority."""

from dataclasses import dataclass
import json
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.application.review_commands import ReviewCommandError, _validate_headers
from app.domain.identities import canonical_request_hash
from app.persistence.models.core import document_asset, invoice, operator_account
from app.persistence.models.processing import processing_run
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity, CommandReceipt, CommandReceiptRepository, CommandReceiptState,
    ReceiptHashMismatch, ReceiptReservationOutcome, read_after_reconnect,
)
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import lock_invoice, read_invoice
from app.persistence.repositories.processing_retry import processing_retry_block_reason, retained_retry_due_at
from app.persistence.uow import UnitOfWork
from app.workers.dispatcher import (
    ProcessingDelivery, PublicationReservation, publish_reservations, reserve_due_publications,
)


@dataclass(frozen=True)
class RetryAccepted:
    workspace_id: UUID
    run_id: UUID
    etag: str


class ProcessingRetryService:
    def __init__(
        self, engine: Engine, *, unclaimed_republish_seconds: int, delivery: ProcessingDelivery | None = None,
    ) -> None:
        self._engine = engine
        self._unclaimed_republish_seconds = unclaimed_republish_seconds
        self._delivery = delivery

    def retry(
        self, *, actor_id: UUID, invoice_id: UUID, run_id: UUID, idempotency_key: str, if_match: str, reason: str,
    ) -> RetryAccepted:
        key = _validate_headers(idempotency_key, if_match)
        request_hash = canonical_request_hash({"invoice_id": str(invoice_id), "run_id": str(run_id), "reason": reason})
        identity = publication = None
        committing = False
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = connection.scalar(sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == actor_id, operator_account.c.active.is_(True),
                ))
                if workspace_id is None:
                    raise ReviewCommandError("SESSION_REQUIRED", 401)
                identity = CommandIdentity(workspace_id, actor_id, "retryProcessing", key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise _conflict(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None
                if reservation.outcome in (
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                ):
                    return _replay(connection, workspace_id, invoice_id, run_id, reservation.receipt)
                if reservation.outcome is not ReceiptReservationOutcome.RESERVED:
                    raise _conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)

                failure = None
                try:
                    with connection.begin_nested():
                        accepted, publication = self._accept(
                            connection, workspace_id, actor_id, invoice_id, run_id, if_match, operator_reason=reason,
                        )
                except ReviewCommandError as error:
                    failure = error
                    receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                else:
                    receipts.complete(identity, response_identity=str(run_id), response_status=202)
                committing = True
                uow.commit()
                committing = False
                if failure is not None:
                    raise failure
        except Exception:
            if not committing or identity is None:
                raise
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503) from None
            with self._engine.connect() as connection:
                # A confirmed reservation remains recoverable by the dispatcher.
                return _replay(connection, identity.workspace_id, invoice_id, run_id, receipt)
        if self._delivery is not None and publication is not None:
            try:
                publish_reservations(self._engine, self._delivery, [publication])
            except Exception:
                # The committed reservation and run remain discoverable by the dispatcher.
                pass
        return accepted

    def _accept(
        self, connection: Connection, workspace_id: UUID, actor_id: UUID, invoice_id: UUID, run_id: UUID, if_match: str,
        *, operator_reason: str,
    ) -> tuple[RetryAccepted, PublicationReservation]:
        # Follow the worker and reprocess lock order: run, invoice, retained source.
        run = connection.execute(sa.select(processing_run).join(invoice, invoice.c.id == processing_run.c.invoice_id)
            .where(processing_run.c.id == run_id, processing_run.c.invoice_id == invoice_id,
                   invoice.c.workspace_id == workspace_id)
            .with_for_update(of=processing_run)).mappings().one_or_none()
        if run is None:
            raise ReviewCommandError("RUN_NOT_FOUND", 404)
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        if row is None or row["lifecycle"] == "deleted":
            raise ReviewCommandError("RUN_NOT_FOUND", 404)
        connection.scalar(sa.select(document_asset.c.id).where(document_asset.c.invoice_id == invoice_id).with_for_update())
        etag = invoice_authority_etag(connection, row)
        if etag != if_match:
            raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
        due_at = retained_retry_due_at(connection, run)
        reason = processing_retry_block_reason(connection, run, due_at=due_at)
        if reason is not None:
            raise ReviewCommandError(reason, 409, current_etag=etag)

        publications = reserve_due_publications(
            connection, run_id=run_id, batch_size=1,
            unclaimed_republish_seconds=self._unclaimed_republish_seconds,
        )
        if not publications:
            reason = processing_retry_block_reason(connection, run, due_at=due_at)
            raise ReviewCommandError(reason or "STATE_CONFLICT", 409, current_etag=etag)
        publication, = publications
        detail = {
            "attempt_no": run["current_attempt_no"], "reason_present": True, "operator_reason": operator_reason,
        }
        if "\0" in operator_reason:
            # JSONB cannot store U+0000, which the request schema permits.
            detail["operator_reason"] = json.dumps(operator_reason, ensure_ascii=False)
            detail["operator_reason_encoding"] = "json"
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, run_id=run_id,
            actor_id=actor_id, actor_origin="operator", action="processing.retry_requested", result="accepted",
            safe_detail=detail,
        )
        return RetryAccepted(workspace_id, run_id, etag), publication


def _replay(
    connection: Connection, workspace_id: UUID, invoice_id: UUID, run_id: UUID, receipt: CommandReceipt,
) -> RetryAccepted:
    if receipt.state is CommandReceiptState.FAILED and receipt.response_identity and receipt.response_status:
        raise _conflict(connection, workspace_id, invoice_id, receipt.response_identity, receipt.response_status)
    if receipt.state is not CommandReceiptState.COMPLETED or receipt.response_status != 202 or receipt.response_identity != str(run_id):
        raise _conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("RUN_NOT_FOUND", 404)
    return RetryAccepted(workspace_id, run_id, invoice_authority_etag(connection, row))


def _conflict(connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int) -> ReviewCommandError:
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
    etag = invoice_authority_etag(connection, row) if row is not None and row["lifecycle"] != "deleted" else None
    return ReviewCommandError(code, status, current_etag=etag)
