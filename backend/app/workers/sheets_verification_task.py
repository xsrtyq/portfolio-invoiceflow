"""Run a committed Sheets verification grant using a deployment-owned verifier."""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import timedelta
from time import monotonic
from uuid import UUID

from sqlalchemy.engine import Engine

from app.core.config import SheetsProductionBinding
from app.persistence.clock import database_now
from app.persistence.repositories import sheets_verification
from app.persistence.repositories.sheets_verification import (
    CredentialedVerificationResult,
    VerificationGrant,
    VerificationOutcome,
)

SheetsVerifier = Callable[[VerificationGrant], CredentialedVerificationResult]
_DEFAULT_LEASE = timedelta(minutes=3)


def process_sheets_verification(
    engine: Engine,
    verification_id: UUID,
    *,
    verifier: SheetsVerifier,
    deterministic_fault_checks: Collection[str] | None,
    expected_binding: SheetsProductionBinding | None = None,
    lease_duration: timedelta = _DEFAULT_LEASE,
) -> VerificationOutcome:
    """Call the verifier once outside SQL and publish only through the current grant.

    The deployment verifier owns request timeouts within the grant deadline and
    uses a credentialed sandbox. Deterministic fault labels come from existing
    read-only release evidence and never execute fault tests here.
    """
    claim_started = monotonic()
    with engine.begin() as connection:
        claim = sheets_verification.claim_verification(connection, verification_id, lease_duration=lease_duration)
    if not isinstance(claim, VerificationGrant):
        return claim

    with engine.connect() as connection:
        # Sampling monotonic time before the database call charges its latency
        # against the local budget. The claim start also caps clock adjustments.
        anchor = monotonic()
        remaining = (claim.lease_expires_at - database_now(connection)).total_seconds()
    deadline = min(anchor + remaining, claim_started + lease_duration.total_seconds())
    claim = replace(claim, deadline_monotonic=deadline)
    observed = CredentialedVerificationResult(failure_category="AMBIGUOUS")
    if monotonic() < deadline:
        try:
            observed = verifier(claim)
        except (Exception, CancelledError):
            # A mutation may already have reached Sheets. Never replay, log, or persist the exception.
            pass
    if expected_binding is not None and monotonic() >= deadline:
        observed = CredentialedVerificationResult(failure_category="AMBIGUOUS")
    with engine.begin() as connection:
        return sheets_verification.finalize_verification(
            connection, claim, observed, deterministic_fault_checks, expected_binding=expected_binding,
        )


def process_due_sheets_verifications(
    engine: Engine,
    *,
    verifier: SheetsVerifier,
    deterministic_fault_checks: Collection[str] | None,
    batch_size: int,
    expected_binding: SheetsProductionBinding | None = None,
    lease_duration: timedelta = _DEFAULT_LEASE,
) -> None:
    """Visit durable intents without creating work for configuration alone."""
    with engine.connect() as connection:
        due_ids = sheets_verification.due_verification_ids(connection, limit=batch_size)
    for verification_id in due_ids:
        process_sheets_verification(
            engine, verification_id, verifier=verifier, deterministic_fault_checks=deterministic_fault_checks,
            expected_binding=expected_binding, lease_duration=lease_duration,
        )
