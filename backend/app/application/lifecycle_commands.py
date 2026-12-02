"""Apply invoice rejection and reopening with a durable lifecycle decision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.application.queries import QueryError, ReadProjectionService
from app.application.review_commands import ReviewCommandError as LifecycleCommandError, _validate_headers
from app.domain.identities import canonical_request_hash
from app.domain.states import InvoiceLifecycle, ReviewState
from app.persistence.models.core import operator_account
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
from app.persistence.repositories.invoice_authority import invoice_authority_etag
from app.persistence.repositories.effects import cancel_unclaimed_invoice_effects
from app.persistence.repositories.invoices import cas_update_invoice, lock_invoice, read_invoice
from app.persistence.repositories.lifecycle_decisions import append_lifecycle_decision
from app.persistence.uow import UnitOfWork


LifecycleDecision = Literal["reject", "reopen"]

_OPERATION_IDS = {"reject": "rejectInvoice", "reopen": "reopenInvoice"}
_AUDIT_ACTIONS = {"reject": "invoice.rejected", "reopen": "invoice.reopened"}


@dataclass(frozen=True)
class LifecycleCommandResult:
    invoice_id: UUID
    decision_id: UUID
    status_code: int
    replayed: bool
    detail: dict[str, Any]
    etag: str

    @property
    def response_identity(self) -> str:
        return _decision_reference(self.invoice_id) + str(self.decision_id)


def _decision_reference(invoice_id: UUID) -> str:
    return f"invoice:{invoice_id}:lifecycle_decision:"


class LifecycleCommandService:
    def __init__(self, engine: Engine, *, projector: ReadProjectionService) -> None:
        self._engine = engine
        self._projector = projector

    def reject(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str, reason: str,
    ) -> LifecycleCommandResult:
        return self._execute("reject", actor_id, invoice_id, idempotency_key, if_match, reason)

    def reopen(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str, reason: str,
    ) -> LifecycleCommandResult:
        return self._execute("reopen", actor_id, invoice_id, idempotency_key, if_match, reason)

    def _execute(
        self, decision: LifecycleDecision, actor_id: UUID, invoice_id: UUID,
        idempotency_key: str, if_match: str, reason: str,
    ) -> LifecycleCommandResult:
        key = _validate_headers(idempotency_key, if_match)
        if not isinstance(reason, str) or not reason.strip():
            raise LifecycleCommandError("REASON_REQUIRED" if decision == "reject" else "INVALID_FIELD", 422)
        if len(reason) > 1000 or "\x00" in reason:
            raise LifecycleCommandError("INVALID_FIELD", 422)
        try:
            reason.encode("utf-8")
        except UnicodeEncodeError:
            raise LifecycleCommandError("INVALID_FIELD", 422) from None

        identity: CommandIdentity | None = None
        commit_attempted = False
        replayed = False
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = connection.execute(sa.select(operator_account.c.workspace_id).where(
                    operator_account.c.id == actor_id,
                    operator_account.c.active.is_(True),
                )).scalar_one_or_none()
                if workspace_id is None:
                    raise LifecycleCommandError("SESSION_REQUIRED", 401)
                request_hash = canonical_request_hash({"invoice_id": str(invoice_id), "reason": reason})
                identity = CommandIdentity(workspace_id, actor_id, _OPERATION_IDS[decision], key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise self._conflict(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None

                if reservation.permits_business_mutation:
                    try:
                        with connection.begin_nested():
                            decision_id = self._apply(connection, identity, invoice_id, if_match, decision, reason)
                    except LifecycleCommandError as error:
                        receipt = receipts.fail(
                            identity, response_identity=error.code, response_status=error.status_code,
                        )
                    else:
                        receipt = receipts.complete(
                            identity, response_identity=_decision_reference(invoice_id) + str(decision_id),
                            response_status=200,
                        )
                    commit_attempted = True
                    uow.commit()
                elif reservation.outcome in {
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                }:
                    receipt = reservation.receipt
                    replayed = True
                else:
                    raise self._conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
        except Exception:
            if not commit_attempted or identity is None:
                raise
            # The commit may have succeeded. Resolve only by reading its receipt.
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise
            replayed = True
        return self._render_receipt(workspace_id, invoice_id, receipt, replayed=replayed)

    def _apply(
        self, connection: Connection, identity: CommandIdentity, invoice_id: UUID,
        if_match: str, decision: LifecycleDecision, reason: str,
    ) -> UUID:
        workspace_id = identity.workspace_id
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        if row is None or row["lifecycle"] == InvoiceLifecycle.DELETED:
            raise LifecycleCommandError("INVOICE_NOT_FOUND", 404)
        etag = invoice_authority_etag(connection, row)
        if if_match != etag:
            raise LifecycleCommandError("REVISION_CONFLICT", 412, current_etag=etag)

        if decision == "reject":
            if row["lifecycle"] != InvoiceLifecycle.ACTIVE:
                raise LifecycleCommandError("STATE_CONFLICT", 409, current_etag=etag)
            lifecycle, review = InvoiceLifecycle.REJECTED, ReviewState.REJECTED
        else:
            if row["lifecycle"] != InvoiceLifecycle.REJECTED:
                raise LifecycleCommandError("REOPEN_NOT_ALLOWED", 409, current_etag=etag)
            lifecycle, review = InvoiceLifecycle.ACTIVE, ReviewState.REVIEW_REQUIRED

        decision_id = append_lifecycle_decision(
            connection, decision_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
            actor_id=identity.actor_id, decision=decision, reason=reason,
            resulting_state_version=row["state_version"] + 1, revision_id=row["current_revision_id"],
        )
        if decision == "reject":
            cancel_unclaimed_invoice_effects(connection, workspace_id, invoice_id)
        outcome = cas_update_invoice(
            connection, workspace_id=workspace_id, invoice_id=invoice_id, expected_state_version=row["state_version"],
            changes={"lifecycle": lifecycle, "review_state": review, "approved_revision_id": None},
        )
        if not outcome.applied:
            raise LifecycleCommandError("REVISION_CONFLICT", 412)
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id,
            actor_id=identity.actor_id, actor_origin="operator", action=_AUDIT_ACTIONS[decision],
            result="accepted", safe_detail={"decision_id": str(decision_id)},
        )
        return decision_id

    def _render_receipt(
        self, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt, *, replayed: bool,
    ) -> LifecycleCommandResult:
        reference, status = receipt.response_identity, receipt.response_status
        if reference is None or status is None:
            raise LifecycleCommandError("STATE_CONFLICT", 409)
        if receipt.state is CommandReceiptState.FAILED:
            with self._engine.connect() as connection:
                raise self._conflict(connection, workspace_id, invoice_id, reference, status)

        prefix = _decision_reference(invoice_id)
        if not reference.startswith(prefix):
            raise LifecycleCommandError("STATE_CONFLICT", 409)
        try:
            decision_id = UUID(reference.removeprefix(prefix))
        except ValueError:
            raise LifecycleCommandError("STATE_CONFLICT", 409) from None
        try:
            detail, etag = self._projector.get_invoice(workspace_id, invoice_id)
        except QueryError as error:
            code = "INVOICE_NOT_FOUND" if error.code == "INVOICE_DELETED" else error.code
            raise LifecycleCommandError(code, error.status_code) from None
        return LifecycleCommandResult(invoice_id, decision_id, status, replayed, detail, etag)

    @staticmethod
    def _conflict(
        connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int,
    ) -> LifecycleCommandError:
        row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
        etag = None if row is None or row["lifecycle"] == InvoiceLifecycle.DELETED else invoice_authority_etag(connection, row)
        return LifecycleCommandError(code, status, current_etag=etag)
