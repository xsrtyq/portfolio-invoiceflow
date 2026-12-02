"""Fenced persistence for processing-result publication.

The worker owns conversion and extraction outside this module's transactions.
Every mutating operation here runs in the caller's short transaction and
revalidates the durable claim plus the invoice context captured at claim time.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import time
from random import SystemRandom
from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine, RowMapping

from app.domain.processing_budget import ProcessingBudget
from app.domain.identities import canonical_hash
from app.domain.duplicates import DuplicateCandidate, DuplicateFinding, find_duplicate, normalize_duplicate_component
from app.domain.routing import ReviewRoute, RoutingDecision
from app.domain.validation import FindingSeverity, ValidationFinding, ValidationResult
from app.persistence.clock import database_now
from app.persistence.models.core import extraction_revision
from app.persistence.models.review import audit_event, field_evidence, validation_finding
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.effects import create_effect_intent
from app.workers.claims import (
    AttemptClaim,
    claim_processing_run,
)


PublishDisposition = Literal["published", "stale", "missing"]
FailureDisposition = Literal["retry_wait", "failed_permanent", "stale", "missing"]


@dataclass(frozen=True)
class ProcessingContext:
    claim: AttemptClaim
    workspace_id: UUID
    lifecycle: str
    state_version: int
    current_revision_id: UUID | None


@dataclass(frozen=True)
class PublishResult:
    disposition: PublishDisposition
    revision_id: UUID | None = None
    route: str | None = None


def claim_processing_context(
    connection: Connection,
    run_id: UUID,
    *,
    now: datetime | None = None,
) -> ProcessingContext | None:
    """Claim one due run and snapshot its publish context under row locks."""
    claim = claim_processing_run(connection, run_id, now=now)
    if claim is None:
        return None
    invoice = _lock_claim_invoice(connection, claim.invoice_id)
    if invoice is None:
        raise RuntimeError("processing run references a missing invoice")
    return _processing_context(claim, invoice)


def _lock_claim_invoice(connection: Connection, invoice_id: UUID) -> RowMapping | None:
    return connection.execute(
        sa.text(
            "SELECT workspace_id, lifecycle, state_version, current_revision_id "
            "FROM invoice WHERE id = :invoice_id FOR UPDATE"
        ),
        {"invoice_id": invoice_id},
    ).mappings().one_or_none()


def _processing_context(
    claim: AttemptClaim,
    invoice: RowMapping,
) -> ProcessingContext:
    return ProcessingContext(
        claim=claim,
        workspace_id=invoice["workspace_id"],
        lifecycle=invoice["lifecycle"],
        state_version=int(invoice["state_version"]),
        current_revision_id=invoice["current_revision_id"],
    )



def sample_claim_budget(engine: Engine, claim: AttemptClaim, prior_budget: ProcessingBudget | None = None) -> tuple[str, ProcessingBudget | None]:
    """Anchor before the query, so connection and query latency consume budget."""
    anchor = time.monotonic()
    try:
        connection = engine.connect()
    except sa.exc.TimeoutError:
        if prior_budget is not None and prior_budget.remaining() <= 0:
            return "local", None
        raise
    with connection:
        if prior_budget is not None and prior_budget.remaining() <= 0:
            return "local", None
        row = connection.execute(sa.text("""
            SELECT EXTRACT(EPOCH FROM (r.attempt_deadline_at - clock_timestamp())) AS remaining
            FROM processing_run r JOIN processing_attempt a ON a.id = :attempt_id
            WHERE r.id = :run_id AND r.state = 'claimed'
              AND r.current_attempt_token = :token AND a.processing_run_id = r.id
              AND a.attempt_token = :token AND a.state = 'claimed'
        """), {"attempt_id": claim.attempt_id, "run_id": claim.run_id,
                "token": claim.attempt_token}).mappings().one_or_none()
    if row is None:
        return "stale", None
    remaining = float(row["remaining"])
    if remaining <= 0:
        return "expired", None
    return "current", ProcessingBudget(anchor + remaining)

def publish_candidate(
    connection: Connection,
    *,
    context: ProcessingContext,
    fields: dict[str, Any],
    evidence: dict[str, Any],
    validation: ValidationResult,
    routing: RoutingDecision,
    provider_signals: tuple[dict[str, Any], ...] = (),
    parser_warnings: tuple[dict[str, Any], ...] = (),
    now: datetime | None = None,
) -> PublishResult:
    """Append a machine candidate only when token and invoice context still match."""
    run, attempt, invoice = _lock_current_context(connection, context)
    if run is None or attempt is None:
        return PublishResult("missing")
    finished_at = database_now(connection, now)
    if not _context_matches(run, attempt, invoice, context, finished_at):
        _record_stale(connection, run=run, attempt=attempt, finished_at=finished_at)
        return PublishResult("stale")

    # Keep the context locks when rolling back tentative publication writes.
    with connection.begin_nested() as publication:
        result = _write_candidate(
            connection, context=context, attempt_id=attempt["id"], invoice=invoice,
            fields=fields, evidence=evidence, validation=validation, routing=routing,
            provider_signals=provider_signals, parser_warnings=parser_warnings,
            finished_at=finished_at,
        )
        checked_at = database_now(connection, now)
        if checked_at <= run["attempt_deadline_at"]:
            return result
        publication.rollback()
    _record_stale(connection, run=run, attempt=attempt, finished_at=checked_at)
    return PublishResult("stale")


def _write_candidate(
    connection: Connection,
    *,
    context: ProcessingContext,
    attempt_id: UUID,
    invoice: Any,
    fields: dict[str, Any],
    evidence: dict[str, Any],
    validation: ValidationResult,
    routing: RoutingDecision,
    provider_signals: tuple[dict[str, Any], ...],
    parser_warnings: tuple[dict[str, Any], ...],
    finished_at: datetime,
) -> PublishResult:
    revision_id = uuid4()
    duplicate = _duplicate_finding(
        connection,
        invoice_id=context.claim.invoice_id,
        workspace_id=context.workspace_id,
        revision_id=revision_id,
        fields=fields,
    )
    if duplicate is not None and routing.route is ReviewRoute.APPROVED_AUTO:
        routing = replace(
            routing,
            route=ReviewRoute.REVIEW_REQUIRED,
            reason_codes=tuple((*routing.reason_codes, "possible_duplicate")),
            policy_version=None,
        )
    next_sequence = connection.execute(
        sa.text(
            "SELECT COALESCE(MAX(revision_sequence), 0) + 1 "
            "FROM extraction_revision WHERE invoice_id = :invoice_id"
        ),
        {"invoice_id": context.claim.invoice_id},
    ).scalar_one()
    connection.execute(
        sa.insert(extraction_revision).values(
            id=revision_id,
            invoice_id=context.claim.invoice_id,
            revision_sequence=next_sequence,
            origin="machine",
            run_id=context.claim.run_id,
            fields=fields,
            normalized_vendor_name=_normalized_duplicate_value(fields.get("vendor_name")),
            normalized_invoice_number=_normalized_duplicate_value(fields.get("invoice_number")),
        )
    )
    _append_evidence(
        connection,
        context,
        revision_id,
        evidence,
        provider_signals=provider_signals,
        parser_warnings=parser_warnings,
    )
    _append_findings(connection, context, revision_id, validation, duplicate)

    review_state = routing.route.value
    approved_revision_id = invoice["approved_revision_id"]
    if routing.route is ReviewRoute.APPROVED_AUTO:
        approved_revision_id = revision_id
        connection.execute(
            sa.text(
                """
                INSERT INTO review_decision
                    (id, invoice_id, revision_id, decision, accepted, actor_origin,
                     actor_id, policy_reference)
                VALUES
                    (:id, :invoice_id, :revision_id, 'approved_auto', true,
                     'system', NULL, :policy_reference)
                """
            ),
            {
                "id": uuid4(),
                "invoice_id": context.claim.invoice_id,
                "revision_id": revision_id,
                "policy_reference": routing.policy_version,
            },
        )
        _append_audit(
            connection,
            context,
            action="invoice.auto_approved",
            result="accepted",
            detail={
                "policy_version": routing.policy_version,
                "policy_summary": "complete deterministic fake evidence with no blocking finding",
            },
        )
    else:
        _append_audit(
            connection,
            context,
            action="invoice.review_required",
            result="accepted",
            detail={"reason_codes": list(routing.reason_codes)},
        )

    changed_invoice = connection.execute(
        sa.text(
            """
            UPDATE invoice
            SET current_revision_id = :revision_id,
                approved_revision_id = :approved_revision_id,
                review_state = :review_state,
                state_version = state_version + 1,
                updated_at = :finished_at
            WHERE id = :invoice_id
              AND lifecycle = :lifecycle
              AND state_version = :state_version
              AND current_revision_id IS NOT DISTINCT FROM :current_revision_id
            RETURNING *
            """
        ),
        {
            "revision_id": revision_id,
            "approved_revision_id": approved_revision_id,
            "review_state": review_state,
            "finished_at": finished_at,
            "invoice_id": context.claim.invoice_id,
            "lifecycle": context.lifecycle,
            "state_version": context.state_version,
            "current_revision_id": context.current_revision_id,
        },
    ).mappings().one_or_none()
    if changed_invoice is None:
        # The invoice row remains locked in this transaction, so this is only
        # defensive against an unexpected persistence invariant violation.
        raise RuntimeError("fenced invoice publication lost its locked context")
    if routing.route is ReviewRoute.APPROVED_AUTO:
        create_effect_intent(connection, changed_invoice, revision_id=revision_id)
    _complete_success(connection, context, attempt_id, finished_at)
    return PublishResult("published", revision_id, review_state)


def publish_failure(
    connection: Connection,
    *,
    context: ProcessingContext,
    retryable: bool,
    failure_category: str,
    now: datetime | None = None,
    retry_jitter: Callable[[int], float] | None = None,
) -> FailureDisposition:
    """Persist a classified, bounded processing failure behind the same fence."""
    run, attempt, invoice = _lock_current_context(connection, context)
    if run is None or attempt is None:
        return "missing"
    finished_at = database_now(connection, now)
    if not _context_matches(run, attempt, invoice, context, finished_at):
        _record_stale(connection, run=run, attempt=attempt, finished_at=finished_at)
        return "stale"
    can_retry = retryable and context.claim.attempt_no < 3 and finished_at < run["attempt_deadline_at"]
    outcome = "retry_wait" if can_retry else "failed_permanent"
    retry_at = (
        finished_at + timedelta(
            seconds=(2 if context.claim.attempt_no == 1 else 10)
            + _retry_jitter(retry_jitter, context.claim.attempt_no)
        )
        if can_retry
        else None
    )
    detail = {"attempt_id": str(attempt["id"]), "failure_category": failure_category, "retryable": can_retry}
    if retryable and not can_retry:
        detail["reason"] = "RETRY_BUDGET_EXHAUSTED"
    with connection.begin_nested() as publication:
        connection.execute(
            sa.text(
                "UPDATE processing_attempt SET state = :state, finished_at = :finished_at "
                "WHERE id = :attempt_id AND state = 'claimed'"
            ),
            {"state": outcome, "finished_at": finished_at, "attempt_id": attempt["id"]},
        )
        connection.execute(
            sa.text(
                """
                UPDATE processing_run
                SET state = :state, current_attempt_token = NULL,
                    lease_expires_at = NULL, attempt_deadline_at = NULL,
                    next_attempt_at = :retry_at,
                    finished_at = CASE WHEN :terminal THEN :finished_at ELSE NULL END,
                    updated_at = :finished_at
                WHERE id = :run_id AND current_attempt_token = :attempt_token
                """
            ),
            {
                "state": outcome,
                "retry_at": retry_at,
                "terminal": not can_retry,
                "finished_at": finished_at,
                "run_id": context.claim.run_id,
                "attempt_token": context.claim.attempt_token,
            },
        )
        append_audit_event(
            connection, event_id=uuid4(), workspace_id=context.workspace_id,
            invoice_id=context.claim.invoice_id, run_id=context.claim.run_id, actor_origin="system",
            action="processing.failure",
            result=outcome,
            safe_detail=detail,
        )
        checked_at = database_now(connection, now)
        if checked_at <= run["attempt_deadline_at"]:
            return outcome
        publication.rollback()
    _record_stale(connection, run=run, attempt=attempt, finished_at=checked_at)
    return "stale"


def _lock_current_context(connection: Connection, context: ProcessingContext):
    run = connection.execute(
        sa.text("SELECT * FROM processing_run WHERE id = :run_id FOR UPDATE"),
        {"run_id": context.claim.run_id},
    ).mappings().one_or_none()
    if run is None:
        return None, None, None
    attempt = connection.execute(
        sa.text(
            "SELECT * FROM processing_attempt WHERE processing_run_id = :run_id "
            "AND attempt_token = :attempt_token FOR UPDATE"
        ),
        {"run_id": context.claim.run_id, "attempt_token": context.claim.attempt_token},
    ).mappings().one_or_none()
    invoice = connection.execute(
        sa.text("SELECT * FROM invoice WHERE id = :invoice_id FOR UPDATE"),
        {"invoice_id": context.claim.invoice_id},
    ).mappings().one_or_none()
    return run, attempt, invoice


def _context_matches(run: Any, attempt: Any, invoice: Any, context: ProcessingContext, now: datetime) -> bool:
    return bool(
        invoice is not None
        and run["state"] == "claimed"
        and run["current_attempt_token"] == context.claim.attempt_token
        and attempt["state"] == "claimed"
        and now <= run["attempt_deadline_at"]
        and invoice["lifecycle"] == context.lifecycle == "active"
        and invoice["state_version"] == context.state_version
        and invoice["current_revision_id"] == context.current_revision_id
    )


def _record_stale(connection: Connection, *, run: Any, attempt: Any, finished_at: datetime) -> None:
    connection.execute(
        sa.text(
            "UPDATE processing_attempt SET state = 'stale', finished_at = :finished_at "
            "WHERE id = :attempt_id AND state = 'claimed'"
        ),
        {"attempt_id": attempt["id"], "finished_at": finished_at},
    )
    if run["current_attempt_token"] == attempt["attempt_token"]:
        connection.execute(
            sa.text(
                """
                UPDATE processing_run SET state = 'stale', current_attempt_token = NULL,
                    lease_expires_at = NULL, attempt_deadline_at = NULL,
                    next_attempt_at = NULL, finished_at = :finished_at, updated_at = :finished_at
                WHERE id = :run_id AND current_attempt_token = :attempt_token
                """
            ),
            {"run_id": run["id"], "attempt_token": attempt["attempt_token"], "finished_at": finished_at},
        )


def _complete_success(connection: Connection, context: ProcessingContext, attempt_id: UUID, finished_at: datetime) -> None:
    connection.execute(
        sa.text("UPDATE processing_attempt SET state = 'succeeded', finished_at = :finished_at WHERE id = :id"),
        {"id": attempt_id, "finished_at": finished_at},
    )
    connection.execute(
        sa.text(
            """
            UPDATE processing_run SET state = 'succeeded', current_attempt_token = NULL,
                lease_expires_at = NULL, attempt_deadline_at = NULL, next_attempt_at = NULL,
                finished_at = :finished_at, updated_at = :finished_at
            WHERE id = :run_id AND current_attempt_token = :attempt_token
            """
        ),
        {"run_id": context.claim.run_id, "attempt_token": context.claim.attempt_token, "finished_at": finished_at},
    )


def _append_evidence(
    connection: Connection,
    context: ProcessingContext,
    revision_id: UUID,
    evidence: dict[str, Any],
    *,
    provider_signals: tuple[dict[str, Any], ...],
    parser_warnings: tuple[dict[str, Any], ...],
) -> None:
    for field_name, item in evidence.items():
        connection.execute(
            sa.insert(field_evidence).values(
                id=uuid4(), invoice_id=context.claim.invoice_id,
                revision_id=revision_id, field_name=field_name, evidence=item,
                provider_signal=list(provider_signals) if provider_signals else None,
                parser_warnings=list(parser_warnings),
            )
        )


def _append_findings(connection: Connection, context: ProcessingContext, revision_id: UUID, validation: ValidationResult, duplicate: DuplicateFinding | None) -> None:
    findings = list(validation.findings)
    if duplicate is not None:
        findings.append(
            ValidationFinding(
                finding_type="possible_duplicate",
                severity=FindingSeverity.ERROR,
                blocking=True,
                message="possible duplicate requires review",
            )
        )
    for finding in findings:
        connection.execute(
            sa.insert(validation_finding).values(
                id=uuid4(), invoice_id=context.claim.invoice_id, revision_id=revision_id,
                finding_type=finding.finding_type, severity=str(finding.severity), blocking=finding.blocking,
                evidence_hash=canonical_hash("invoiceflow.validation-finding.v1", {"finding_type": finding.finding_type, "message": finding.message}),
                message=finding.message,
            )
        )


def _duplicate_finding(
    connection: Connection,
    *,
    invoice_id: UUID,
    workspace_id: UUID,
    revision_id: UUID,
    fields: dict[str, Any],
) -> DuplicateFinding | None:
    vendor_name = _normalized_duplicate_value(fields.get("vendor_name"))
    invoice_number = _normalized_duplicate_value(fields.get("invoice_number"))
    if vendor_name is None or invoice_number is None:
        return None
    rows = connection.execute(
        sa.text(
            """
            SELECT DISTINCT revision.invoice_id, revision.normalized_vendor_name, revision.normalized_invoice_number,
                   invoice.lifecycle = 'deleted' AS is_deleted
            FROM extraction_revision AS revision JOIN invoice ON invoice.id = revision.invoice_id
            WHERE invoice.workspace_id = :workspace_id
              AND revision.normalized_vendor_name = :vendor_name
              AND revision.normalized_invoice_number = :invoice_number
            """
        ),
        {"workspace_id": workspace_id, "vendor_name": vendor_name, "invoice_number": invoice_number},
    ).mappings()
    return find_duplicate(
        revision_id=str(revision_id), invoice_id=str(invoice_id), vendor_name=vendor_name, invoice_number=invoice_number,
        candidates=tuple(DuplicateCandidate(str(row["invoice_id"]), row["normalized_vendor_name"], row["normalized_invoice_number"], bool(row["is_deleted"])) for row in rows),
    )


def _append_audit(connection: Connection, context: ProcessingContext, *, action: str, result: str, detail: dict[str, Any]) -> None:
    connection.execute(
        sa.insert(audit_event).values(
            id=uuid4(), workspace_id=context.workspace_id, invoice_id=context.claim.invoice_id,
            actor_id=None, actor_origin="system", action=action, result=result, safe_detail=detail,
        )
    )


def _normalized_duplicate_value(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return normalize_duplicate_component(value)


def _retry_jitter(source: Callable[[int], float] | None, attempt_no: int) -> float:
    jitter = SystemRandom().uniform(0.0, 1.0) if source is None else float(source(attempt_no))
    if not 0.0 <= jitter <= 1.0:
        raise ValueError("retry jitter must be between zero and one second")
    return jitter
