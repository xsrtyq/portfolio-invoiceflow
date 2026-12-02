"""Durable claims and evidence for asynchronous Sheets configuration verification."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.core.config import SheetsProductionBinding
from app.domain.effects import SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS
from app.persistence.clock import database_now
from app.persistence.models.effects import (
    integration_configuration,
    integration_configuration_version,
    sheets_verification,
    sheets_verification_production_binding,
)
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.effects import _current_configuration

_PENDING = "live_verification_pending"
_FAILURE_CATEGORIES = frozenset({
    "AUTHENTICATION", "PERMISSION", "MAPPING", "TRANSIENT", "REMOTE_CONFLICT", "AMBIGUOUS",
})
VerificationOutcome = Literal["not_due", "verified", "failed", "stale"]


@dataclass(frozen=True)
class VerificationGrant:
    verification_id: UUID
    workspace_id: UUID
    configuration_id: UUID
    configuration_version: int
    spreadsheet_id: str
    worksheet_id: str
    column_mapping: Mapping[str, str]
    claim_token: UUID
    lease_expires_at: datetime
    deadline_monotonic: float | None = None


@dataclass(frozen=True)
class CredentialedVerificationResult:
    """Observed passed checks and an optional classified worker failure."""

    checks: Collection[str] = ()
    failure_category: str | None = None
    binding_digest: str | None = None


def due_verification_ids(connection: Connection, *, limit: int) -> list[UUID]:
    """Select a bounded, ordered set. The scan grants no authority to call Sheets."""
    if limit < 1:
        raise ValueError("Sheets verification batch size must be positive")
    verification = sheets_verification.c
    authority = integration_configuration.c
    version = integration_configuration_version.c
    current_live = sa.exists().where(
        authority.id == verification.configuration_id,
        authority.workspace_id == verification.workspace_id,
        authority.current_version == verification.configuration_version,
        version.configuration_id == authority.id,
        version.workspace_id == authority.workspace_id,
        version.version == authority.current_version,
        version.mode == "live",
        version.enabled.is_(True),
    )
    return list(connection.scalars(sa.select(verification.id).where(sa.or_(
        sa.and_(verification.state == _PENDING, current_live),
        sa.and_(verification.state == "claimed", sa.or_(
            verification.lease_expires_at.is_(None),
            verification.lease_expires_at <= database_now(connection),
        )),
    )).order_by(verification.created_at, verification.id).limit(limit)))


def claim_verification(
    connection: Connection, verification_id: UUID, *, lease_duration: timedelta,
) -> VerificationGrant | Literal["not_due", "failed"]:
    """Claim one pending intent, or retire a lost claim without another call."""
    if lease_duration <= timedelta():
        raise ValueError("Sheets verification lease duration must be positive")
    locked = _lock_verification(connection, verification_id)
    if locked is None:
        return "not_due"
    row, config = locked
    now = database_now(connection)
    if row["state"] == "claimed" and _expired(row, now):
        _expire(connection, row, now)
        return "failed"
    if row["state"] != _PENDING or config is None or not _current_live(row, config):
        return "not_due"

    token, expires_at = uuid4(), now + lease_duration
    connection.execute(sa.update(sheets_verification).where(
        sheets_verification.c.id == verification_id,
    ).values(state="claimed", claim_token=token, lease_expires_at=expires_at, updated_at=now))
    _audit(connection, row, action="verification_claimed", result="claimed", now=now)
    return VerificationGrant(
        verification_id=verification_id, workspace_id=row["workspace_id"],
        configuration_id=row["configuration_id"], configuration_version=row["configuration_version"],
        spreadsheet_id=config["spreadsheet_id"], worksheet_id=config["worksheet_id"],
        column_mapping=MappingProxyType(dict(config["column_mapping"])),
        claim_token=token, lease_expires_at=expires_at,
    )


def finalize_verification(
    connection: Connection,
    grant: VerificationGrant,
    observed: CredentialedVerificationResult,
    deterministic_fault_checks: Collection[str] | None,
    *,
    expected_binding: SheetsProductionBinding | None = None,
) -> Literal["verified", "failed", "stale"]:
    locked = _lock_verification(connection, grant.verification_id)
    if locked is None:
        return "stale"
    row, config = locked
    if (
        row["state"] != "claimed"
        or row["claim_token"] != grant.claim_token
        or row["workspace_id"] != grant.workspace_id
        or row["configuration_id"] != grant.configuration_id
        or row["configuration_version"] != grant.configuration_version
    ):
        return "stale"

    now = database_now(connection)
    if _expired(row, now):
        _expire(connection, row, now)
        return "failed"
    if config is None or not _current_live(row, config):
        return "stale"

    credentialed, fault, scopes, category = _classify_evidence(observed, deterministic_fault_checks)
    binding_digest = None
    if "credentialed_sandbox" in scopes:
        binding_digest, binding_failure = _production_proof(grant, config, observed.binding_digest, expected_binding)
        if binding_failure is not None:
            scopes.remove("credentialed_sandbox")
            category = binding_failure
    state = "verified" if category is None else "failed"
    production_success = state == "verified" and binding_digest is not None
    verification = sheets_verification.c
    with connection.begin_nested() as settlement:
        updated = connection.scalar(sa.update(sheets_verification).where(
            verification.id == grant.verification_id,
            verification.state == "claimed",
            verification.claim_token == grant.claim_token,
            verification.lease_expires_at > sa.func.clock_timestamp(),
        ).values(
            state=state, claim_token=None, lease_expires_at=None, updated_at=now,
            evidence_scopes_completed=scopes, credentialed_checks=credentialed, deterministic_fault_checks=fault,
            failure_category=category, verified_at=now if state == "verified" else None,
        ).returning(verification.id))
        if updated is not None:
            if production_success:
                connection.execute(sa.insert(sheets_verification_production_binding).values(
                    verification_id=updated, binding_digest=binding_digest,
                ))
            _audit(connection, row, action="verification_result", result=state, now=now, category=category)
            if not production_success or not _expired(row, database_now(connection)):
                return state
        # A proof or its audit write may wait after the first deadline check.
        # Roll back provisional writes while retaining the original row locks.
        settlement.rollback()
    _expire(connection, row, database_now(connection))
    return "failed"


def _production_proof(
    grant: VerificationGrant,
    config: RowMapping,
    observed_digest: str | None,
    expected_binding: SheetsProductionBinding | None,
) -> tuple[str | None, str | None]:
    if expected_binding is None:
        return None, None if observed_digest is None else "AMBIGUOUS"
    if (
        not expected_binding.matches_production_target(config["spreadsheet_id"], config["worksheet_id"])
        or not expected_binding.matches_production_target(grant.spreadsheet_id, grant.worksheet_id)
        or grant.column_mapping != config["column_mapping"]
    ):
        return None, "MAPPING"
    expected_digest = expected_binding.digest
    if type(observed_digest) is not str or observed_digest != expected_digest:
        return None, "AMBIGUOUS"
    return expected_digest, None


def _lock_verification(connection: Connection, verification_id: UUID) -> tuple[RowMapping, RowMapping | None] | None:
    verification = sheets_verification
    workspace_id = connection.scalar(sa.select(verification.c.workspace_id).where(verification.c.id == verification_id))
    if workspace_id is None:
        return None
    # The hint only locates the authority. Keep the same lock order as configuration save and verify acceptance.
    config = _current_configuration(connection, workspace_id, lock=True)
    row = connection.execute(sa.select(verification).where(
        verification.c.id == verification_id, verification.c.workspace_id == workspace_id,
    ).with_for_update()).mappings().one_or_none()
    return None if row is None else (row, config)


def _current_live(row: RowMapping, config: RowMapping) -> bool:
    return (
        config["mode"] == "live" and config["enabled"]
        and config["configuration_id"] == row["configuration_id"]
        and config["version"] == row["configuration_version"]
    )


def _expired(row: RowMapping, now: datetime) -> bool:
    return row["lease_expires_at"] is None or row["lease_expires_at"] <= now


def _expire(connection: Connection, row: RowMapping, now: datetime) -> None:
    connection.execute(sa.update(sheets_verification).where(
        sheets_verification.c.id == row["id"],
    ).values(
        state="failed", failure_category="AMBIGUOUS", claim_token=None, lease_expires_at=None,
        verified_at=None, evidence_scopes_completed=[], credentialed_checks=[], deterministic_fault_checks=[],
        updated_at=now,
    ))
    _audit(connection, row, action="verification_grant_expired", result="failed", now=now, category="AMBIGUOUS")


def _classify_evidence(
    observed: CredentialedVerificationResult, deterministic_fault_checks: Collection[str] | None,
) -> tuple[list[str], list[str], list[str], str | None]:
    if type(observed) is not CredentialedVerificationResult:
        observed = CredentialedVerificationResult(failure_category="AMBIGUOUS")
    credentialed, credentialed_complete = _allowed_checks(observed.checks, SHEETS_CREDENTIAL_CHECKS)
    fault, fault_complete = _allowed_checks(deterministic_fault_checks, SHEETS_FAULT_CHECKS)
    scopes = []
    if credentialed_complete and observed.failure_category is None:
        scopes.append("credentialed_sandbox")
    if fault_complete:
        scopes.append("deterministic_fault_evidence")
    category = observed.failure_category
    if type(category) is str and category in _FAILURE_CATEGORIES:
        return credentialed, fault, scopes, category
    return credentialed, fault, scopes, None if len(scopes) == 2 else "AMBIGUOUS"


def _allowed_checks(observed: object, expected: frozenset[str]) -> tuple[list[str], bool]:
    if type(observed) not in (list, tuple, set, frozenset):
        return [], False
    safe = {label for label in observed if type(label) is str and label in expected}
    return sorted(safe), safe == expected and len(observed) == len(expected)


def _audit(
    connection: Connection, row: RowMapping, *, action: str, result: str, now: datetime, category: str | None = None,
) -> None:
    detail = {
        "verification_id": str(row["id"]),
        "configuration_id": str(row["configuration_id"]),
        "configuration_version": row["configuration_version"],
    }
    if category is not None:
        detail["failure_category"] = category
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=row["workspace_id"], actor_origin="system",
        action=f"integration.sheets.{action}", result=result, safe_detail=detail, occurred_at=now,
    )
