"""Atomic human review commands; all persistence is local and transaction-bound."""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Any, Callable, Mapping
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from app.application.queries import QueryError, ReadProjectionService
from app.domain.duplicates import DuplicateCandidate, find_duplicate, normalize_duplicate_component
from app.domain.identities import canonical_hash, canonical_request_hash
from app.domain.validation import (
    REQUIRED_FIELDS, FindingSeverity, InvoiceFields, ValidationFinding, ValidationInput, ValidationResult,
    validate_invoice,
)
from app.persistence.models.core import extraction_revision, invoice, operator_account
from app.persistence.models.review import duplicate_disposition, review_decision, validation_finding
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
from app.persistence.repositories.effects import cancel_unclaimed_invoice_effects, create_effect_intent
from app.persistence.repositories.invoice_authority import approval_block_reason, current_duplicate, invoice_authority_etag
from app.persistence.repositories.invoices import cas_update_invoice, lock_invoice, read_invoice
from app.persistence.repositories.revisions import append_human_revision
from app.persistence.uow import UnitOfWork


_STRONG_ETAG = re.compile(r'"[!#-~]{1,254}"')


class ReviewCommandError(RuntimeError):
    def __init__(self, code: str, status_code: int, *, current_etag: str | None = None) -> None:
        super().__init__(code)
        self.code, self.status_code, self.current_etag = code, status_code, current_etag


@dataclass(frozen=True)
class ReviewCommandResult:
    invoice_id: UUID
    revision_id: UUID
    review_state: str
    approved_revision_id: UUID | None
    etag: str
    replayed: bool = False
    status_code: int = 200
    detail: dict[str, Any] | None = None
    outcome_reference: str | None = None

    @property
    def response_identity(self) -> str:
        identity = f"invoice:{self.invoice_id}:revision:{self.revision_id}"
        return identity if self.outcome_reference is None else f"{identity}:{self.outcome_reference}"


class ReviewCommandService:
    """Own the one short PostgreSQL transaction for each human review mutation."""

    def __init__(self, engine: Engine, *, projector: ReadProjectionService | None = None) -> None:
        self._engine = engine
        self._projector = projector

    def edit(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str,
        base_revision_id: UUID, fields: Mapping[str, Any], edit_reason: str | None,
    ) -> ReviewCommandResult:
        validation = _validate_fields(fields)
        payload = {"base_revision_id": str(base_revision_id), "fields": dict(fields), "edit_reason": edit_reason}
        return self._execute("editInvoiceRevision", actor_id, invoice_id, idempotency_key, if_match, payload, lambda c, w, a: self._edit(c, w, a, invoice_id, if_match, base_revision_id, fields, edit_reason, validation))

    def resolve_duplicate(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str,
        revision_id: UUID, finding_id: UUID, duplicate_evidence_hash: str, resolution: str, reason: str | None,
    ) -> ReviewCommandResult:
        payload = {"revision_id": str(revision_id), "finding_id": str(finding_id), "duplicate_evidence_hash": duplicate_evidence_hash, "resolution": resolution, "reason": reason}
        return self._execute("resolveDuplicate", actor_id, invoice_id, idempotency_key, if_match, payload, lambda c, w, a: self._resolve_duplicate(c, w, a, invoice_id, if_match, revision_id, finding_id, duplicate_evidence_hash, resolution, reason))

    def approve(
        self, *, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str,
        revision_id: UUID, decision_note: str | None,
    ) -> ReviewCommandResult:
        payload = {"revision_id": str(revision_id), "decision_note": decision_note}
        return self._execute("approveInvoice", actor_id, invoice_id, idempotency_key, if_match, payload, lambda c, w, a: self._approve(c, w, a, invoice_id, if_match, revision_id, decision_note))

    def _execute(
        self, operation: str, actor_id: UUID, invoice_id: UUID, idempotency_key: str, if_match: str,
        payload: Mapping[str, Any], mutate: Callable[[Connection, UUID, UUID], ReviewCommandResult],
    ) -> ReviewCommandResult:
        key = _validate_headers(idempotency_key, if_match)
        commit_attempted = False
        identity: CommandIdentity | None = None
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = workspace_for_actor(connection, actor_id)
                request_hash = canonical_request_hash({"invoice_id": str(invoice_id), **payload})
                identity = CommandIdentity(workspace_id, actor_id, operation, key, request_hash)
                receipts = CommandReceiptRepository(connection)
                try:
                    reservation = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise self._conflict(connection, workspace_id, invoice_id, "IDEMPOTENCY_CONFLICT", 409) from None
                if reservation.outcome is ReceiptReservationOutcome.REPLAY_FAILED:
                    raise self._replayed_error(connection, workspace_id, invoice_id, reservation.receipt)
                if reservation.outcome is ReceiptReservationOutcome.REPLAY_COMPLETED:
                    result = self._replay(connection, workspace_id, invoice_id, reservation.receipt)
                elif reservation.outcome is ReceiptReservationOutcome.RESERVED:
                    failure: ReviewCommandError | None = None
                    # Roll back any earlier writes of a rejected command before
                    # recording the durable failure in the owning transaction.
                    try:
                        with connection.begin_nested():
                            result = mutate(connection, workspace_id, actor_id)
                    except ReviewCommandError as error:
                        failure = error
                        receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                    else:
                        receipts.complete(identity, response_identity=result.response_identity, response_status=result.status_code)
                    try:
                        uow.commit()
                    except Exception:
                        commit_attempted = True
                        raise
                    if failure is not None:
                        raise failure
                else:
                    raise self._conflict(connection, workspace_id, invoice_id, "STATE_CONFLICT", 409)
        except Exception:
            if not commit_attempted or identity is None:
                raise
            # The database may have committed. Read the receipt without ever
            # reapplying the mutation after an unknown acknowledgement.
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise
            workspace_id = identity.workspace_id
            with self._engine.connect() as connection:
                if receipt.state is CommandReceiptState.FAILED:
                    raise self._replayed_error(connection, workspace_id, invoice_id, receipt) from None
                result = self._replay(connection, workspace_id, invoice_id, receipt)
        return self._project_current(workspace_id, result)

    def _edit(
        self, connection: Connection, workspace_id: UUID, actor_id: UUID, invoice_id: UUID, if_match: str,
        base_revision_id: UUID, fields: Mapping[str, Any], edit_reason: str | None, validation: ValidationResult,
    ) -> ReviewCommandResult:
        row, etag = self._lock_current(connection, workspace_id, invoice_id, if_match)
        if row["lifecycle"] != "active":
            raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
        if row["current_revision_id"] != base_revision_id:
            raise ReviewCommandError("REVISION_CONFLICT", 409, current_etag=etag)
        revision_id = uuid4()
        duplicate = _duplicate_for_fields(connection, workspace_id, invoice_id, revision_id, fields)
        appended = append_human_revision(connection, workspace_id=workspace_id, invoice_id=invoice_id, revision_id=revision_id, fields=dict(fields), normalized_vendor_name=_normalized(fields.get("vendor_name")), normalized_invoice_number=_normalized(fields.get("invoice_number")))
        if appended is None:
            raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
        _append_findings(connection, invoice_id, revision_id, validation, duplicate)
        updated = cas_update_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id, expected_state_version=int(row["state_version"]), changes={"current_revision_id": revision_id, "review_state": "review_required"})
        if not updated.applied or updated.invoice is None:
            raise ReviewCommandError("REVISION_CONFLICT", 409, current_etag=etag)
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, actor_id=actor_id, actor_origin="operator", action="invoice.revision_edited", result="accepted", safe_detail={"base_revision_id": str(base_revision_id), "revision_id": str(revision_id), "reason_present": bool(edit_reason and edit_reason.strip())})
        return self._result(connection, updated.invoice, revision_id)

    def _resolve_duplicate(self, connection: Connection, workspace_id: UUID, actor_id: UUID, invoice_id: UUID, if_match: str, revision_id: UUID, finding_id: UUID, evidence_hash: str, resolution: str, reason: str | None) -> ReviewCommandResult:
        row, etag = self._lock_current(connection, workspace_id, invoice_id, if_match)
        finding = current_duplicate(connection, row)
        if (
            row["lifecycle"] != "active" or row["current_revision_id"] != revision_id
            or finding is None or finding["id"] != finding_id
            or finding["evidence_hash"] != evidence_hash or finding["disposition"] != "unresolved"
        ):
            raise ReviewCommandError("DUPLICATE_FINDING_NOT_CURRENT", 409, current_etag=etag)
        if resolution not in {"confirm_duplicate", "mark_distinct"}:
            raise ReviewCommandError("INVALID_FIELD", 422)
        if resolution == "mark_distinct" and not (reason and reason.strip()):
            raise ReviewCommandError("REASON_REQUIRED", 422)
        disposition_id = connection.execute(
            insert(duplicate_disposition).values(
                id=uuid4(), invoice_id=invoice_id, revision_id=revision_id,
                duplicate_evidence_hash=evidence_hash, resolution=resolution,
                reason=reason.strip() if reason else None, actor_id=actor_id,
            ).on_conflict_do_nothing(
                index_elements=(duplicate_disposition.c.revision_id, duplicate_disposition.c.duplicate_evidence_hash),
            ).returning(duplicate_disposition.c.id)
        ).scalar_one_or_none()
        if disposition_id is None:
            raise ReviewCommandError("DUPLICATE_FINDING_NOT_CURRENT", 409, current_etag=etag)
        changes: dict[str, Any] = {"review_state": "duplicate_confirmed" if resolution == "confirm_duplicate" else "review_required"}
        if resolution == "confirm_duplicate":
            changes["approved_revision_id"] = None
            cancel_unclaimed_invoice_effects(connection, workspace_id, invoice_id)
        updated = cas_update_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id, expected_state_version=int(row["state_version"]), changes=changes)
        if not updated.applied or updated.invoice is None:
            raise ReviewCommandError("REVISION_CONFLICT", 409, current_etag=etag)
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, actor_id=actor_id, actor_origin="operator", action="invoice.duplicate_resolved", result=resolution, safe_detail={"revision_id": str(revision_id), "finding_id": str(finding_id)})
        return replace(self._result(connection, updated.invoice, revision_id), outcome_reference=f"disposition:{disposition_id}")

    def _approve(self, connection: Connection, workspace_id: UUID, actor_id: UUID, invoice_id: UUID, if_match: str, revision_id: UUID, decision_note: str | None) -> ReviewCommandResult:
        row, etag = self._lock_current(connection, workspace_id, invoice_id, if_match)
        if row["lifecycle"] != "active" or row["current_revision_id"] != revision_id:
            raise ReviewCommandError("REVISION_CONFLICT", 409, current_etag=etag)
        reason = approval_block_reason(connection, row)
        if reason is not None:
            raise ReviewCommandError(reason, 409, current_etag=etag)
        if row["approved_revision_id"] == revision_id and row["review_state"] == "approved_manual":
            raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
        context_version = int(row["state_version"])
        decision_id = connection.execute(
            insert(review_decision).values(
                id=uuid4(), invoice_id=invoice_id, revision_id=revision_id,
                approval_context_version=context_version,
                decision="approved_manual", accepted=True, actor_origin="operator", actor_id=actor_id,
                reason=decision_note.strip() if decision_note else None, policy_reference=None,
            ).on_conflict_do_nothing(
                constraint="uq_review_decision_approval_context",
            ).returning(review_decision.c.id)
        ).scalar_one_or_none()
        if decision_id is None:
            raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
        updated = cas_update_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id, expected_state_version=context_version, changes={"approved_revision_id": revision_id, "review_state": "approved_manual"})
        if not updated.applied or updated.invoice is None:
            raise ReviewCommandError("REVISION_CONFLICT", 409, current_etag=etag)
        intent = create_effect_intent(connection, updated.invoice, revision_id=revision_id, actor_id=actor_id)
        if intent.reason == "STATE_CONFLICT":
            append_audit_event(
                connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, actor_id=actor_id,
                actor_origin="operator", action="effect.intent_not_created", result="conflict",
                safe_detail={"revision_id": str(revision_id), "reason": intent.reason},
            )
        elif intent.reason is not None and intent.reason != "CONFIGURATION_NOT_READY":
            raise ReviewCommandError("STATE_CONFLICT", 409, current_etag=etag)
        append_audit_event(connection, event_id=uuid4(), workspace_id=workspace_id, invoice_id=invoice_id, actor_id=actor_id, actor_origin="operator", action="invoice.approved", result="accepted", safe_detail={"revision_id": str(revision_id)})
        return replace(self._result(connection, updated.invoice, revision_id), outcome_reference=f"decision:{decision_id}")

    def _lock_current(self, connection: Connection, workspace_id: UUID, invoice_id: UUID, if_match: str) -> tuple[sa.RowMapping, str]:
        row = lock_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        if row is None:
            raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
        etag = self._etag(connection, row)
        if if_match != etag:
            raise ReviewCommandError("REVISION_CONFLICT", 412, current_etag=etag)
        return row, etag

    def _etag(self, connection: Connection, row: sa.RowMapping) -> str:
        return invoice_authority_etag(connection, row)

    @staticmethod
    def _current_duplicate(connection: Connection, invoice_id: UUID, revision_id: UUID | None):
        return current_duplicate(connection, {"id": invoice_id, "current_revision_id": revision_id})

    def _result(self, connection: Connection, row: sa.RowMapping, revision_id: UUID) -> ReviewCommandResult:
        return ReviewCommandResult(row["id"], revision_id, row["review_state"], row["approved_revision_id"], self._etag(connection, row))

    def _replay(self, connection: Connection, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt) -> ReviewCommandResult:
        prefix = f"invoice:{invoice_id}:revision:"
        if receipt.response_identity is None or not receipt.response_identity.startswith(prefix) or receipt.response_status is None:
            raise ReviewCommandError("STATE_CONFLICT", 409)
        revision, _, outcome_reference = receipt.response_identity.removeprefix(prefix).partition(":")
        revision_id = UUID(revision)
        row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id)
        if row is None:
            raise ReviewCommandError("INVOICE_NOT_FOUND", 404)
        return replace(
            self._result(connection, row, revision_id), replayed=True, status_code=receipt.response_status,
            outcome_reference=outcome_reference or None,
        )

    def _replayed_error(self, connection: Connection, workspace_id: UUID, invoice_id: UUID, receipt: CommandReceipt) -> ReviewCommandError:
        assert receipt.response_identity is not None and receipt.response_status is not None
        return self._conflict(connection, workspace_id, invoice_id, receipt.response_identity, receipt.response_status)

    def _conflict(self, connection: Connection, workspace_id: UUID, invoice_id: UUID, code: str, status: int) -> ReviewCommandError:
        row = read_invoice(connection, workspace_id=workspace_id, invoice_id=invoice_id) if status in {409, 412} else None
        return ReviewCommandError(code, status, current_etag=None if row is None else self._etag(connection, row))

    def _project_current(self, workspace_id: UUID, result: ReviewCommandResult) -> ReviewCommandResult:
        if self._projector is None:
            return result
        try:
            detail, etag = self._projector.get_invoice(workspace_id, result.invoice_id)
        except QueryError as error:
            raise ReviewCommandError(error.code, error.status_code) from None
        approved = detail["approved_revision_id"]
        return replace(
            result, detail=detail, etag=etag, review_state=detail["state_axes"]["review_state"],
            approved_revision_id=UUID(approved) if approved is not None else None,
        )


def workspace_for_actor(connection: Connection, actor_id: UUID) -> UUID:
    workspace_id = connection.execute(sa.select(operator_account.c.workspace_id).where(
        operator_account.c.id == actor_id, operator_account.c.active.is_(True),
    )).scalar_one_or_none()
    if workspace_id is None:
        raise ReviewCommandError("SESSION_REQUIRED", 401)
    return workspace_id


def _validate_headers(idempotency_key: str, if_match: str) -> str:
    try:
        key = str(UUID(idempotency_key))
    except ValueError:
        raise ReviewCommandError("INVALID_FIELD", 400) from None
    if key != idempotency_key.lower() or _STRONG_ETAG.fullmatch(if_match) is None:
        raise ReviewCommandError("INVALID_FIELD", 400)
    return key


def _validate_fields(fields: Mapping[str, Any]) -> ValidationResult:
    try:
        invoice_fields = InvoiceFields(**dict(fields))
    except TypeError as error:
        raise ReviewCommandError("INVALID_FIELD", 422) from error
    if any(getattr(invoice_fields, field) is None for field in REQUIRED_FIELDS):
        raise ReviewCommandError("INVALID_FIELD", 422)
    return validate_invoice(ValidationInput(fields=invoice_fields, evidence_fields=frozenset()))


def _normalized(value: Any) -> str | None:
    return normalize_duplicate_component(value) if isinstance(value, str) and value.strip() else None


def _duplicate_for_fields(connection: Connection, workspace_id: UUID, invoice_id: UUID, revision_id: UUID, fields: Mapping[str, Any]):
    vendor, number = _normalized(fields.get("vendor_name")), _normalized(fields.get("invoice_number"))
    if vendor is None or number is None:
        return None
    rows = connection.execute(sa.select(extraction_revision.c.invoice_id, extraction_revision.c.normalized_vendor_name, extraction_revision.c.normalized_invoice_number, invoice.c.lifecycle).join(invoice, invoice.c.id == extraction_revision.c.invoice_id).where(invoice.c.workspace_id == workspace_id, extraction_revision.c.normalized_vendor_name == vendor, extraction_revision.c.normalized_invoice_number == number)).mappings().all()
    return find_duplicate(revision_id=str(revision_id), invoice_id=str(invoice_id), vendor_name=vendor, invoice_number=number, candidates=tuple(DuplicateCandidate(str(r["invoice_id"]), r["normalized_vendor_name"], r["normalized_invoice_number"], r["lifecycle"] == "deleted") for r in rows))


def _append_findings(connection: Connection, invoice_id: UUID, revision_id: UUID, validation: Any, duplicate: Any) -> None:
    findings = list(validation.findings)
    if duplicate is not None:
        findings.append(ValidationFinding("possible_duplicate", FindingSeverity.ERROR, True, "possible duplicate requires review"))
    for finding in findings:
        evidence_hash = duplicate.evidence_hash if finding.finding_type == "possible_duplicate" and duplicate is not None else canonical_hash("invoiceflow.validation-finding.v1", {"finding_type": finding.finding_type, "message": finding.message})
        connection.execute(sa.insert(validation_finding).values(id=uuid4(), invoice_id=invoice_id, revision_id=revision_id, finding_type=finding.finding_type, severity=str(finding.severity), blocking=finding.blocking, evidence_hash=evidence_hash, message=finding.message))
