"""Accept deletion and recover current status from the durable command identity."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.engine import Connection, Engine

from app.application.review_commands import ReviewCommandError, _validate_headers, workspace_for_actor
from app.domain.identities import canonical_hash, canonical_request_hash
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceipt,
    CommandReceiptRepository,
    CommandReceiptState,
    ReceiptHashMismatch,
    ReceiptReservationOutcome,
    read_after_reconnect,
)
from app.persistence.repositories.deletion import (
    DeletionBlocked,
    admit_deletion,
    lock_invoice_for_deletion,
    read_deletion,
)
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import read_invoice
from app.persistence.uow import UnitOfWork


@dataclass(frozen=True)
class DeletionResult:
    deletion_request_id: UUID
    invoice_id: UUID
    state: Literal["deletion_pending", "deletion_failed", "deleted"]
    remote_state_unknown: bool
    failure_code: Literal["DELETION_FAILED"] | None
    etag: str


class DeletionCommandService:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def delete(
        self,
        *,
        actor_id: UUID,
        invoice_id: UUID,
        idempotency_key: str,
        if_match: str,
        confirmation: str,
        reason_code: str,
        accept_local_only_if_remote_unknown: bool,
    ) -> DeletionResult:
        key = _validate_headers(idempotency_key, if_match)
        # Only the digest reaches receipt persistence. Admission owns the fixed safe reason.
        request_hash = canonical_request_hash({
            "invoice_id": str(invoice_id),
            "confirmation": confirmation,
            "reason_code": reason_code,
            "accept_local_only_if_remote_unknown": accept_local_only_if_remote_unknown,
        })
        committing = False
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = workspace_for_actor(connection, actor_id)
                identity = CommandIdentity(workspace_id, actor_id, "deleteInvoice", key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise _command_error(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None

                if reservation.permits_business_mutation:
                    try:
                        with connection.begin_nested():
                            request_id = _accept(
                                connection, workspace_id, actor_id, invoice_id, if_match,
                                accept_local_only_if_remote_unknown=accept_local_only_if_remote_unknown,
                            )
                    except ReviewCommandError as error:
                        receipt = receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                    else:
                        receipt = receipts.complete(identity, response_identity=str(request_id), response_status=202)
                    committing = True
                    uow.commit()
                    committing = False
                elif reservation.outcome in (
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                ):
                    receipt = reservation.receipt
                else:
                    raise _command_error(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
        except Exception:
            if not committing:
                raise
            receipt = self._recover_receipt(identity, invoice_id)
        return self._project(workspace_id, invoice_id, receipt)

    def _recover_receipt(self, identity: CommandIdentity, invoice_id: UUID) -> CommandReceipt:
        # An uncertain commit gets a fresh read. Never rerun admission here.
        try:
            receipt = read_after_reconnect(self._engine, identity)
        except ReceiptHashMismatch:
            with self._engine.connect() as connection:
                raise _command_error(
                    connection, identity.workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409,
                ) from None
        if receipt is None or receipt.state is CommandReceiptState.RESERVED:
            raise ReviewCommandError("DATABASE_UNAVAILABLE", 503) from None
        return receipt

    def _project(self, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt) -> DeletionResult:
        # The intent, invoice validator and replacement tombstone must come from
        # one view, including when the worker finishes during this response.
        with self._engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            if receipt.state is CommandReceiptState.FAILED and receipt.response_identity and receipt.response_status:
                raise _command_error(
                    connection, workspace_id, invoice_id, receipt.response_identity, receipt.response_status,
                )
            if receipt.state is not CommandReceiptState.COMPLETED or receipt.response_status != 202:
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503)
            try:
                request_id = UUID(str(receipt.response_identity))
            except ValueError:
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503) from None
            status = read_deletion(
                connection, workspace_id=workspace_id, invoice_id=invoice_id, deletion_request_id=request_id,
            )
            if status is None:
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503)
            if "deleted_at" in status:
                digest = canonical_hash("invoiceflow.deleted-invoice-etag.v1", {
                    "invoice_id": invoice_id,
                    "deletion_request_id": request_id,
                    "deleted_at": status["deleted_at"].astimezone(UTC).isoformat(),
                    "remote_state_unknown": status["remote_state_unknown"],
                })
                return DeletionResult(request_id, invoice_id, "deleted", status["remote_state_unknown"], None, f'"ifv1-{digest}"')
            row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
            if row is None or row["lifecycle"] != "deletion_pending":
                raise ReviewCommandError("DATABASE_UNAVAILABLE", 503)
            failed = status["state"] in {"retry_wait", "failed"}
            return DeletionResult(
                request_id, invoice_id, "deletion_failed" if failed else "deletion_pending",
                status["remote_state_unknown_accepted"], "DELETION_FAILED" if failed else None,
                invoice_authority_etag(connection, row),
            )


def _accept(
    connection: Connection,
    workspace_id: UUID,
    actor_id: UUID,
    invoice_id: UUID,
    if_match: str,
    *,
    accept_local_only_if_remote_unknown: bool,
) -> UUID:
    try:
        row = lock_invoice_for_deletion(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    except DeletionBlocked as error:
        raise _command_error(connection, workspace_id, invoice_id, error.code, 409) from None
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
    etag = invoice_authority_etag(connection, row)
    if if_match != etag:
        raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
    request_id = uuid4()
    try:
        admit_deletion(
            connection, locked_invoice=row, actor_id=actor_id, deletion_request_id=request_id,
            accept_local_only_if_remote_unknown=accept_local_only_if_remote_unknown,
        )
    except DeletionBlocked as error:
        raise ReviewCommandError(error.code, 409, current_etag=etag) from None
    return request_id


def _command_error(
    connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int,
) -> ReviewCommandError:
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
    etag = invoice_authority_etag(connection, row) if row is not None and row["lifecycle"] != "deleted" else None
    return ReviewCommandError(code, status, current_etag=etag)
