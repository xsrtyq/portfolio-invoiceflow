"""Durable operator commands for Google Sheets effects."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine, RowMapping

from app.application.review_commands import ReviewCommandError, _validate_headers, workspace_for_actor
from app.domain.identities import canonical_request_hash
from app.persistence.models.effects import external_effect
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceipt,
    CommandReceiptRepository,
    CommandReceiptState,
    ReceiptHashMismatch,
    ReceiptReservationOutcome,
    read_after_reconnect,
)
from app.persistence.repositories.effects import create_effect_intent, schedule_effect_retry
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.invoices import lock_invoice, read_invoice
from app.persistence.uow import UnitOfWork


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class EffectAccepted:
    workspace_id: UUID
    effect_id: str
    etag: str


class EffectCommandService:
    def __init__(self, engine: Engine, *, effect_delivery: Callable[[str], None] | None = None) -> None:
        self._engine = engine
        self._effect_delivery = effect_delivery

    def synchronize(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str, approved_revision_id: UUID,
    ) -> EffectAccepted:
        return self._execute(
            "synchronizeInvoice", actor_id, invoice_id, idempotency_key, if_match,
            {"approved_revision_id": str(approved_revision_id)},
            lambda connection, row, etag: _synchronize(connection, row, actor_id, etag, approved_revision_id),
        )

    def retry(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str, effect_id: str, reason: str,
    ) -> EffectAccepted:
        if not reason.strip() or len(reason) > 1000 or "\x00" in reason:
            raise ReviewCommandError("INVALID_FIELD", 400)
        try:
            reason.encode("utf-8")
        except UnicodeEncodeError:
            raise ReviewCommandError("INVALID_FIELD", 400) from None
        return self._execute(
            "retryExternalEffect", actor_id, invoice_id, idempotency_key, if_match,
            {"effect_id": effect_id, "reason": reason},
            lambda connection, row, etag: _retry(connection, row, actor_id, etag, effect_id, reason),
        )

    def _execute(
        self, operation: str, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str,
        payload: Mapping[str, str], mutate: Callable[[Connection, RowMapping, str], str],
    ) -> EffectAccepted:
        key = _validate_headers(idempotency_key, if_match)
        identity = None
        committing = False
        failure = None
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = workspace_for_actor(connection, actor_id)
                identity = CommandIdentity(
                    workspace_id, actor_id, operation, key,
                    canonical_request_hash({"invoice_id": str(invoice_id), **payload}),
                )
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise _conflict(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None
                if reservation.outcome in {ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED}:
                    return _replay(connection, workspace_id, invoice_id, reservation.receipt)
                if not reservation.permits_business_mutation:
                    raise _conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
                try:
                    with connection.begin_nested():
                        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
                        if row is None or row["lifecycle"] == "deleted":
                            raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
                        etag = invoice_authority_etag(connection, row)
                        if if_match != etag:
                            raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
                        effect_id = mutate(connection, row, etag)
                except ReviewCommandError as error:
                    failure = error
                    receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                else:
                    receipts.complete(identity, response_identity=effect_id, response_status=202)
                committing = True
                uow.commit()
        except Exception:
            if not committing or identity is None:
                raise
            # Resolve a lost commit acknowledgement without resubmitting the mutation.
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise
            with self._engine.connect() as connection:
                return _replay(connection, identity.workspace_id, invoice_id, receipt)
        if failure is not None:
            raise failure
        if self._effect_delivery is not None:
            try:
                self._effect_delivery(effect_id)
            except Exception:
                _LOGGER.warning("Sheets effect wakeup failed; the durable intent remains discoverable")
        return EffectAccepted(workspace_id, effect_id, etag)


def _synchronize(connection: Connection, row: RowMapping, actor_id: UUID, etag: str, revision_id: UUID) -> str:
    intent = create_effect_intent(connection, row, revision_id=revision_id, actor_id=actor_id)
    if intent.effect is None:
        code = intent.reason
        if code in {"APPROVAL_BLOCKED", "DUPLICATE_UNRESOLVED"}:
            code = "REVISION_NOT_APPROVED"
        raise ReviewCommandError(code or "STATE_CONFLICT", 409, current_etag=etag)
    effect_id = intent.effect["effect_id"]
    if not intent.created:
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=row["workspace_id"], invoice_id=row["id"],
            effect_id=effect_id, actor_id=actor_id, actor_origin="operator",
            action="effect.synchronized", result="existing",
        )
    return effect_id


def _retry(connection: Connection, row: RowMapping, actor_id: UUID, etag: str, effect_id: str, reason: str) -> str:
    blocked = schedule_effect_retry(
        connection, workspace_id=row["workspace_id"], invoice_id=row["id"], effect_id=effect_id, actor_id=actor_id,
        operator_reason=reason,
    )
    if blocked == "EFFECT_NOT_FOUND":
        raise ReviewCommandError(blocked, 404)
    if blocked is not None:
        raise ReviewCommandError(blocked, 409, current_etag=etag)
    return effect_id


def _replay(connection: Connection, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt) -> EffectAccepted:
    if receipt.state is CommandReceiptState.FAILED and receipt.response_identity and receipt.response_status:
        raise _conflict(connection, workspace_id, invoice_id, receipt.response_identity, receipt.response_status)
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
    if row is None or row["lifecycle"] == "deleted":
        raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
    etag = invoice_authority_etag(connection, row)
    effect_id = connection.scalar(sa.select(external_effect.c.effect_id).where(
        external_effect.c.effect_id == receipt.response_identity, external_effect.c.workspace_id == workspace_id,
        external_effect.c.invoice_id == invoice_id,
    ))
    if receipt.state is not CommandReceiptState.COMPLETED or receipt.response_status != 202 or effect_id is None:
        raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
    return EffectAccepted(workspace_id, effect_id, etag)


def _conflict(connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int) -> ReviewCommandError:
    row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
    etag = invoice_authority_etag(connection, row) if row is not None and row["lifecycle"] != "deleted" else None
    return ReviewCommandError(code, status, current_etag=etag)
