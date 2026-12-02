"""Idempotent, ETag-guarded admission of explicit read-only Sheets recovery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.application.review_commands import ReviewCommandError, _validate_headers
from app.domain.effects import RecoveryIntent
from app.domain.identities import canonical_request_hash
from app.persistence.models.core import operator_account
from app.persistence.repositories import effect_reconciliation as repository
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceipt,
    CommandReceiptRepository,
    CommandReceiptState,
    ReceiptHashMismatch,
    ReceiptReservationOutcome,
    read_after_reconnect,
)
from app.persistence.repositories.effects import _lock_effect
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import read_invoice
from app.persistence.uow import UnitOfWork


_SHA256 = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class ReconciliationCommandResult:
    reconciliation_id: UUID
    workspace_id: UUID
    invoice_id: UUID
    effect_id: str
    intent: RecoveryIntent
    status_code: int
    replayed: bool
    etag: str


class EffectReconciliationService:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def reconcile(
        self,
        *,
        actor_id: UUID,
        invoice_id: UUID,
        effect_id: str,
        idempotency_key: str,
        if_match: str,
        intent: RecoveryIntent,
        reason: str,
    ) -> ReconciliationCommandResult:
        key = _validate_headers(idempotency_key, if_match)
        if not _SHA256.fullmatch(effect_id):
            raise ReviewCommandError("INVALID_FIELD", 400)
        try:
            intent = RecoveryIntent(intent)
        except ValueError:
            raise ReviewCommandError("INVALID_FIELD", 400) from None
        if not reason.strip() or len(reason) > 1000 or "\x00" in reason:
            raise ReviewCommandError("INVALID_FIELD", 400)
        try:
            request_hash = canonical_request_hash({
                "invoice_id": str(invoice_id), "effect_id": effect_id, "intent": intent, "reason": reason,
            })
        except UnicodeEncodeError:
            raise ReviewCommandError("INVALID_FIELD", 400) from None

        identity: CommandIdentity | None = None
        commit_attempted = False
        replayed = False
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = connection.scalar(sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == actor_id, operator_account.c.active.is_(True),
                ))
                if workspace_id is None:
                    raise ReviewCommandError("SESSION_REQUIRED", 401)
                identity = CommandIdentity(workspace_id, actor_id, "reconcileExternalEffect", key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise _command_error(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None

                if reservation.permits_business_mutation:
                    try:
                        with connection.begin_nested():
                            reconciliation_id = _admit(
                                connection, identity, invoice_id, effect_id, if_match, intent, reservation.receipt,
                                operator_reason=reason,
                            )
                    except ReviewCommandError as error:
                        receipt = receipts.fail(
                            identity, response_identity=error.code, response_status=error.status_code,
                        )
                    else:
                        receipt = receipts.complete(
                            identity, response_identity=str(reconciliation_id), response_status=202,
                        )
                    commit_attempted = True
                    uow.commit()
                elif reservation.outcome in {
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                }:
                    receipt = reservation.receipt
                    replayed = True
                else:
                    raise _command_error(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
        except Exception:
            if not commit_attempted or identity is None:
                raise
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise
            replayed = True

        with self._engine.connect() as connection:
            return _render_receipt(connection, workspace_id, invoice_id, effect_id, intent, receipt, replayed)


def _admit(
    connection: Connection,
    identity: CommandIdentity,
    invoice_id: UUID,
    effect_id: str,
    if_match: str,
    intent: RecoveryIntent,
    receipt: CommandReceipt,
    *,
    operator_reason: str,
) -> UUID:
    locked = _lock_effect(
        connection, effect_id, workspace_id=identity.workspace_id, invoice_id=invoice_id,
    )
    if locked is None or locked.invoice["lifecycle"] == "deleted":
        raise ReviewCommandError("EFFECT_NOT_FOUND", 404)
    etag = invoice_authority_etag(connection, locked.invoice)
    if if_match != etag:
        raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
    reconciliation_id = repository.schedule_manual(
        connection, locked.effect, invoice_row=locked.invoice, intent=intent,
        request_id=receipt.id, actor_id=identity.actor_id, operator_reason=operator_reason,
    )
    if reconciliation_id is None:
        raise ReviewCommandError("RECONCILIATION_NOT_ALLOWED", 409, current_etag=etag)
    return reconciliation_id


def _render_receipt(
    connection: Connection,
    workspace_id: UUID,
    invoice_id: UUID,
    effect_id: str,
    intent: RecoveryIntent,
    receipt: CommandReceipt,
    replayed: bool,
) -> ReconciliationCommandResult:
    reference, status = receipt.response_identity, receipt.response_status
    if reference is None or status is None:
        raise _command_error(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
    if receipt.state is CommandReceiptState.FAILED:
        raise _command_error(connection, workspace_id, invoice_id, reference, status)
    try:
        reconciliation_id = UUID(reference)
    except ValueError:
        raise _command_error(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409) from None
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("EFFECT_NOT_FOUND", 404)
    return ReconciliationCommandResult(
        reconciliation_id, workspace_id, invoice_id, effect_id, intent, status, replayed,
        invoice_authority_etag(connection, row),
    )


def _command_error(
    connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int,
) -> ReviewCommandError:
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
    etag = None if row is None or row["lifecycle"] == "deleted" else invoice_authority_etag(connection, row)
    return ReviewCommandError(code, status, current_etag=etag)
