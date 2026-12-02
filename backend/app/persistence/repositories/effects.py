"""PostgreSQL authority for Sheets intent, one-call grant, and classified result."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from random import uniform
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH, insert
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import MultipleResultsFound

from app.domain.effects import (
    SHEETS_CREDENTIAL_CHECKS, SHEETS_FAULT_CHECKS, SHEETS_VERIFICATION_SCOPES,
    SheetsEffectBinding, sheets_payload_hash,
)
from app.domain.identities import SheetsDestinationIdentity
from app.integrations.sheets.reconcile import ExpectedSheetsRow, expected_sheets_row
from app.persistence.models.core import extraction_revision, invoice
from app.persistence.models.effects import (
    effect_reconciliation,
    external_effect,
    external_effect_attempt,
    external_effect_result,
    integration_configuration,
    integration_configuration_version,
    sheets_destination,
    sheets_verification,
    sheets_verification_production_binding,
)
from app.persistence.models.review import audit_event, review_decision
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.invoice_authority import accepted_approval_decision, approved_context
from app.persistence.repositories.invoices import lock_invoice


REMOTE_RISK_STATES = ("claimed", "ambiguous", "reconciling", "conflict")
UNCLAIMED_STATES = ("intended", "retry_wait")
SHEETS_PRODUCTION_BINDING_OPTION = "invoiceflow_sheets_production_binding"
EffectAdapterMode = Literal["mock", "live"]
_LEASE = timedelta(seconds=60)
_BACKOFF_SECONDS = (5, 30)
_MAX_ATTEMPTS = 1 + len(_BACKOFF_SECONDS)
_PERMANENT_CATEGORIES = {"AUTHENTICATION", "PERMISSION", "MAPPING"}
_FROZEN_COLUMNS = (
    "configuration_id", "configuration_version", "destination_id", "mapping_version",
    "spreadsheet_id", "worksheet_id", "payload_hash",
)


@dataclass(frozen=True)
class EffectIntentResult:
    effect: RowMapping | None = None
    created: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class EffectGrant:
    effect_id: str
    workspace_id: UUID
    invoice_id: UUID
    revision_id: UUID
    revision_sequence: int
    configuration_id: UUID
    configuration_version: int
    destination_id: UUID
    mapping_version: int
    spreadsheet_id: str
    worksheet_id: str
    payload_hash: str
    mode: str
    column_mapping: Mapping[str, str]
    fields: Mapping[str, Any]
    approved_at: datetime
    attempt_id: UUID
    attempt_no: int
    attempt_token: UUID
    started_at: datetime
    lease_expires_at: datetime
    known_predecessor: ExpectedSheetsRow | None = field(default=None, repr=False)


@dataclass(frozen=True)
class EffectWriteResult:
    """Classified data only. TRANSIENT requires adapter proof of definite noncommit."""

    failure_category: str | None = None
    remote_invoice_id: UUID | None = None
    remote_revision_id: UUID | None = None
    remote_effect_id: str | None = None
    remote_payload_hash: str | None = None

    def __post_init__(self) -> None:
        if self.failure_category is not None and self.failure_category not in (
            _PERMANENT_CATEGORIES | {"TRANSIENT", "REMOTE_CONFLICT", "AMBIGUOUS"}
        ):
            raise ValueError("unsupported Sheets result category")


@dataclass(frozen=True)
class _LockedEffect:
    invoice: RowMapping
    configuration: RowMapping | None
    effect: RowMapping


def create_effect_intent(
    connection: Connection,
    invoice_row: Mapping[str, Any],
    *,
    revision_id: UUID,
    actor_id: UUID | None = None,
) -> EffectIntentResult:
    """Create or replay an intent after the caller locks the current invoice row."""
    context = approved_context(connection, invoice_row, revision_id=revision_id)
    if not context.eligible:
        return EffectIntentResult(reason=context.reason)
    config = _current_configuration(connection, invoice_row["workspace_id"], lock=True)
    if config is None or not config["enabled"]:
        return EffectIntentResult(reason="CONFIGURATION_NOT_READY")

    assert context.fields is not None and context.decision_id is not None
    binding = _binding(invoice_row["id"], revision_id, config)
    payload_hash = _payload_hash(binding, config["column_mapping"], context.fields)
    destination_id = _ensure_destination(connection, invoice_row, config)
    existing = _read_effect(connection, binding.effect_id, lock=True)
    if existing is not None:
        if (
            existing["payload_hash"] != payload_hash
            or existing["workspace_id"] != invoice_row["workspace_id"]
            or existing["invoice_id"] != invoice_row["id"]
            or existing["destination_id"] != destination_id
            or existing["revision_id"] != revision_id
            or existing["configuration_version"] != config["version"]
        ):
            return EffectIntentResult(reason="STATE_CONFLICT")
        return EffectIntentResult(effect=existing)

    created = connection.execute(sa.insert(external_effect).values(
        effect_id=binding.effect_id,
        workspace_id=invoice_row["workspace_id"],
        invoice_id=invoice_row["id"],
        revision_id=revision_id,
        configuration_id=config["configuration_id"],
        configuration_version=config["version"],
        destination_id=destination_id,
        mapping_version=config["mapping_version"],
        spreadsheet_id=config["spreadsheet_id"],
        worksheet_id=config["worksheet_id"],
        payload_hash=payload_hash,
    ).returning(external_effect)).mappings().one()
    _audit(connection, created, "effect.intent_created", "intended", actor_id=actor_id,
           safe_detail={"approval_decision_id": str(context.decision_id)})
    return EffectIntentResult(effect=created, created=True)


def claim_effect(
    connection: Connection, *, effect_id: str, mode: EffectAdapterMode | None = None,
) -> EffectGrant | None:
    """Issue a durable grant. Only the caller that confirms commit may use it."""
    locked = _lock_effect(connection, effect_id)
    if locked is None:
        return None
    effect, config = locked.effect, locked.configuration
    if effect["state"] not in UNCLAIMED_STATES or not _configuration_matches(effect, config):
        return None
    assert config is not None
    if mode is not None and config["mode"] != mode:
        return None
    if not configuration_execution_ready(connection, config) or _same_row_fenced(connection, effect):
        return None
    if effect["current_attempt_no"] >= _MAX_ATTEMPTS:
        return None
    if effect["state"] == "retry_wait" and not _definite_retryable_result(connection, effect):
        return None

    context = approved_context(connection, locked.invoice, revision_id=effect["revision_id"])
    if not context.eligible:
        return None
    assert context.fields is not None and context.revision_sequence is not None
    binding = _binding(effect["invoice_id"], effect["revision_id"], config)
    if effect_id != binding.effect_id or effect["payload_hash"] != _payload_hash(
        binding, config["column_mapping"], context.fields,
    ):
        return None
    approved_at = _frozen_approved_at(connection, effect)
    if approved_at is None:
        return None

    known_predecessor = None
    if config["mode"] == "live":
        previous = _latest_live_success(connection, effect)
        if previous is not None:
            if previous["revision_sequence"] >= context.revision_sequence or not previous["success_confirmed"]:
                return None
            known_predecessor = _historical_sheets_row(connection, previous)
            if known_predecessor is None:
                return None

    now = _database_now(connection)
    if effect["state"] == "retry_wait" and effect["next_attempt_at"] > now:
        return None
    attempt_id, token = uuid4(), uuid4()
    attempt_no = effect["current_attempt_no"] + 1
    expires_at = now + _LEASE
    connection.execute(sa.insert(external_effect_attempt).values(
        id=attempt_id,
        effect_id=effect_id,
        attempt_no=attempt_no,
        attempt_token=token,
        started_at=now,
        lease_expires_at=expires_at,
        **{column: effect[column] for column in _FROZEN_COLUMNS},
    ))
    connection.execute(sa.update(external_effect).where(
        external_effect.c.effect_id == effect_id,
    ).values(
        state="claimed",
        current_attempt_no=attempt_no,
        current_attempt_token=token,
        lease_expires_at=expires_at,
        next_attempt_at=None,
        updated_at=now,
    ))
    _audit(connection, effect, "effect.claimed", "claimed", safe_detail={"attempt_no": attempt_no})
    return EffectGrant(
        effect_id=effect_id,
        workspace_id=effect["workspace_id"],
        invoice_id=effect["invoice_id"],
        revision_id=effect["revision_id"],
        revision_sequence=context.revision_sequence,
        mode=config["mode"],
        column_mapping=MappingProxyType(config["column_mapping"]),
        fields=MappingProxyType(context.fields),
        approved_at=approved_at,
        attempt_id=attempt_id,
        attempt_no=attempt_no,
        attempt_token=token,
        started_at=now,
        lease_expires_at=expires_at,
        known_predecessor=known_predecessor,
        **{column: effect[column] for column in _FROZEN_COLUMNS},
    )


def finalize_effect(connection: Connection, *, grant: EffectGrant, result: EffectWriteResult) -> bool:
    """Persist an ordinary result only for the current, still-live grant."""
    locked = _lock_effect(connection, grant.effect_id)
    if locked is None:
        return False
    effect = locked.effect
    if (
        effect["state"] != "claimed"
        or effect["current_attempt_token"] != grant.attempt_token
        or effect["current_attempt_no"] != grant.attempt_no
    ):
        return False
    attempt = _lock_current_attempt(connection, effect)
    if attempt["id"] != grant.attempt_id or attempt["state"] != "claimed":
        return False
    can_retry = result.failure_category == "TRANSIENT" and (
        effect["current_attempt_no"] < _MAX_ATTEMPTS and _can_write_again(connection, locked)
    )
    now = _database_now(connection)
    if now >= effect["lease_expires_at"]:
        _expire(connection, effect, attempt, now)
        return False
    category = result.failure_category
    next_at = None
    if category is None:
        state, outcome, disposition = "succeeded", "succeeded", "none"
    elif category == "AMBIGUOUS":
        state, outcome, disposition = "ambiguous", "ambiguous", "reconcile"
    elif category == "REMOTE_CONFLICT":
        state, outcome, disposition = "conflict", "failed_permanent", "operator_action"
    elif can_retry:
        state, outcome, disposition = "retry_wait", "failed_retryable", "retry"
        delay = _BACKOFF_SECONDS[effect["current_attempt_no"] - 1]
        next_at = now + timedelta(seconds=delay + uniform(0, 1))
    else:
        state, outcome, disposition = "failed_permanent", "failed_permanent", "operator_action"
    _complete(connection, effect, attempt, result, now, state=state, outcome=outcome,
              disposition=disposition, next_at=next_at)
    return True


def expire_effect_claim(connection: Connection, *, effect_id: str) -> bool:
    """Persist ambiguity for an expired grant without scheduling another write."""
    locked = _lock_effect(connection, effect_id)
    if locked is None or locked.effect["state"] != "claimed":
        return False
    effect = locked.effect
    attempt = _lock_current_attempt(connection, effect)
    now = _database_now(connection)
    if now < effect["lease_expires_at"]:
        return False
    _expire(connection, effect, attempt, now)
    return True


def retry_block_reason(
    connection: Connection,
    invoice_row: Mapping[str, Any],
    effect_row: RowMapping,
) -> str | None:
    """Project write retry eligibility. The command repeats it under the lock order."""
    config = _current_configuration(connection, invoice_row["workspace_id"], lock=False)
    return _retry_block_reason(connection, invoice_row, config, effect_row)


def schedule_effect_retry(
    connection: Connection,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
    effect_id: str,
    actor_id: UUID,
    operator_reason: str,
) -> str | None:
    """Accept an explicit retry against the same bounded schedule and attempt budget."""
    locked = _lock_effect(connection, effect_id, workspace_id=workspace_id, invoice_id=invoice_id)
    if locked is None:
        return "EFFECT_NOT_FOUND"
    effect = locked.effect
    reason = _retry_block_reason(connection, locked.invoice, locked.configuration, effect)
    if reason is not None:
        return reason
    now = _database_now(connection)
    connection.execute(sa.update(external_effect).where(
        external_effect.c.effect_id == effect_id,
    ).values(next_attempt_at=max(now, effect["next_attempt_at"]), updated_at=now))
    _audit(
        connection, effect, "effect.retry_scheduled", "retry_wait", actor_id=actor_id,
        safe_detail={"operator_reason": operator_reason},
    )
    return None


def due_effect_ids(
    connection: Connection, *, limit: int, mode: EffectAdapterMode | None = None,
) -> list[str]:
    """Return unlocked scan hints. Every delivery must obtain its own grant."""
    effect = external_effect
    config = integration_configuration
    version = integration_configuration_version
    competing = external_effect.alias("competing_effect")
    return list(connection.scalars(sa.select(effect.c.effect_id).join(
        invoice, sa.and_(invoice.c.id == effect.c.invoice_id, invoice.c.workspace_id == effect.c.workspace_id),
    ).join(config, sa.and_(
        config.c.id == effect.c.configuration_id,
        config.c.workspace_id == effect.c.workspace_id,
    )).join(version, sa.and_(
        version.c.configuration_id == config.c.id,
        version.c.version == config.c.current_version,
    )).where(
        invoice.c.lifecycle == "active",
        invoice.c.approved_revision_id == effect.c.revision_id,
        config.c.current_version == effect.c.configuration_version,
        version.c.enabled.is_(True),
        version.c.mode == mode if mode is not None else sa.true(),
        _execution_allowed_predicate(
            connection, version.c.workspace_id, version.c.configuration_id, version.c.version, version.c.mode,
            version.c.spreadsheet_id, version.c.worksheet_id,
        ),
        effect.c.current_attempt_no < _MAX_ATTEMPTS,
        sa.or_(
            effect.c.state == "intended",
            sa.and_(effect.c.state == "retry_wait", effect.c.next_attempt_at <= sa.func.clock_timestamp()),
        ),
        ~sa.exists().where(
            competing.c.destination_id == effect.c.destination_id,
            competing.c.effect_id != effect.c.effect_id,
            competing.c.state.in_(REMOTE_RISK_STATES),
        ),
    ).order_by(
        sa.func.coalesce(effect.c.next_attempt_at, effect.c.created_at), effect.c.effect_id,
    ).limit(limit)))


def expired_effect_ids(connection: Connection, *, limit: int) -> list[str]:
    return list(connection.scalars(sa.select(external_effect.c.effect_id).where(
        external_effect.c.state == "claimed",
        external_effect.c.lease_expires_at <= sa.func.clock_timestamp(),
    ).order_by(external_effect.c.lease_expires_at, external_effect.c.effect_id).limit(limit)))


def cancel_unclaimed_invoice_effects(connection: Connection, workspace_id: UUID, invoice_id: UUID) -> None:
    """Cancel under the invoice lock, following configuration cancellation's row order."""
    eligible = sa.and_(
        external_effect.c.workspace_id == workspace_id,
        external_effect.c.invoice_id == invoice_id,
        external_effect.c.state.in_(UNCLAIMED_STATES),
    )
    effect_ids = tuple(connection.scalars(
        sa.select(external_effect.c.effect_id).where(eligible)
        .order_by(external_effect.c.effect_id).with_for_update()
    ))
    if effect_ids:
        connection.execute(sa.update(external_effect).where(
            eligible, external_effect.c.effect_id.in_(effect_ids),
        ).values(state="cancelled", next_attempt_at=None, updated_at=sa.func.now()))


def cancel_superseded_effects(
    connection: Connection, *, configuration_id: UUID, current_version: int,
) -> tuple[str, ...]:
    """Cancel obsolete, unclaimed effects while the caller holds configuration authority."""
    effect_ids = tuple(connection.scalars(sa.select(external_effect.c.effect_id).where(
        external_effect.c.configuration_id == configuration_id,
        external_effect.c.configuration_version != current_version,
        external_effect.c.state.in_(UNCLAIMED_STATES),
    ).order_by(external_effect.c.effect_id).with_for_update()))
    if effect_ids:
        connection.execute(sa.update(external_effect).where(
            external_effect.c.effect_id.in_(effect_ids),
        ).values(state="cancelled", next_attempt_at=None, updated_at=sa.func.clock_timestamp()))
    return effect_ids



def _current_configuration(
    connection: Connection, workspace_id: UUID, *, lock: bool,
) -> RowMapping | None:
    config = integration_configuration
    authority_query = sa.select(config.c.id, config.c.current_version).where(
        config.c.workspace_id == workspace_id,
    )
    if lock:
        authority_query = authority_query.with_for_update()
    authority = connection.execute(authority_query).mappings().one_or_none()
    if authority is None:
        return None
    return connection.execute(sa.select(integration_configuration_version).where(
        integration_configuration_version.c.configuration_id == authority["id"],
        integration_configuration_version.c.version == authority["current_version"],
        integration_configuration_version.c.workspace_id == workspace_id,
    )).mappings().one()


def _binding(invoice_id: UUID, revision_id: UUID, config: RowMapping) -> SheetsEffectBinding:
    return SheetsEffectBinding(
        destination=SheetsDestinationIdentity(
            str(config["configuration_id"]), config["spreadsheet_id"], config["worksheet_id"],
            str(invoice_id),
        ),
        approved_revision_id=str(revision_id),
        configuration_version=config["version"],
        mapping_version=config["mapping_version"],
    )


def _payload_hash(
    binding: SheetsEffectBinding, column_mapping: Mapping[str, str], fields: Mapping[str, Any],
) -> str:
    # Retain the original v1 representation for already-persisted effects.
    return sheets_payload_hash({
        "invoice_id": binding.destination.invoice_id,
        "revision_id": binding.approved_revision_id,
        "mapping_version": binding.mapping_version,
        "column_mapping": column_mapping,
        "fields": fields,
    })


def _ensure_destination(
    connection: Connection, invoice_row: Mapping[str, Any], config: RowMapping,
) -> UUID:
    destination = sheets_destination
    values = {
        "configuration_id": config["configuration_id"],
        "spreadsheet_id": config["spreadsheet_id"],
        "worksheet_id": config["worksheet_id"],
        "invoice_id": invoice_row["id"],
    }
    connection.execute(insert(destination).values(
        id=uuid4(), workspace_id=invoice_row["workspace_id"], **values,
    ).on_conflict_do_nothing(constraint="uq_sheets_destination_logical_row"))
    return connection.execute(sa.select(destination.c.id).filter_by(
        workspace_id=invoice_row["workspace_id"], **values,
    ).with_for_update()).scalar_one()


def _read_effect(
    connection: Connection, effect_id: str, *, lock: bool,
) -> RowMapping | None:
    query = sa.select(external_effect).where(external_effect.c.effect_id == effect_id)
    if lock:
        query = query.with_for_update()
    return connection.execute(query).mappings().one_or_none()


def _lock_effect(
    connection: Connection,
    effect_id: str,
    *,
    workspace_id: UUID | None = None,
    invoice_id: UUID | None = None,
) -> _LockedEffect | None:
    effect = external_effect
    hint = connection.execute(sa.select(
        effect.c.invoice_id, effect.c.workspace_id, effect.c.destination_id,
    ).where(
        effect.c.effect_id == effect_id,
        *(() if workspace_id is None else (effect.c.workspace_id == workspace_id,)),
        *(() if invoice_id is None else (effect.c.invoice_id == invoice_id,)),
    )).mappings().one_or_none()
    if hint is None:
        return None

    # The hint establishes ownership only. Every decision below uses locked authority.
    locked_invoice = lock_invoice(
        connection, workspace_id=hint["workspace_id"], invoice_id=hint["invoice_id"],
    )
    if locked_invoice is None:
        return None
    config = _current_configuration(connection, hint["workspace_id"], lock=True)
    destination_id = connection.execute(sa.select(sheets_destination.c.id).where(
        sheets_destination.c.id == hint["destination_id"],
    ).with_for_update()).scalar_one_or_none()
    if destination_id is None:
        return None
    locked_effect = _read_effect(connection, effect_id, lock=True)
    if locked_effect is None or locked_effect["destination_id"] != destination_id:
        return None
    return _LockedEffect(locked_invoice, config, locked_effect)


def _lock_current_attempt(connection: Connection, effect: RowMapping) -> RowMapping:
    return connection.execute(sa.select(external_effect_attempt).where(
        external_effect_attempt.c.effect_id == effect["effect_id"],
        external_effect_attempt.c.attempt_no == effect["current_attempt_no"],
        external_effect_attempt.c.attempt_token == effect["current_attempt_token"],
    ).with_for_update()).mappings().one()


def _configuration_matches(effect: RowMapping, config: RowMapping | None) -> bool:
    return (
        config is not None
        and config["enabled"]
        and config["configuration_id"] == effect["configuration_id"]
        and config["version"] == effect["configuration_version"]
    )


def configuration_execution_ready(connection: Connection, config: RowMapping) -> bool:
    return config["enabled"] and bool(connection.scalar(sa.select(_execution_allowed_predicate(
        connection,
        config["workspace_id"], config["configuration_id"], config["version"], config["mode"],
        config["spreadsheet_id"], config["worksheet_id"],
    ))))


def latest_sheets_verification(
    connection: Connection, workspace_id, configuration_id, version, spreadsheet_id, worksheet_id,
) -> sa.Select:
    """Select the latest verification with the proof for its exact result ID."""
    verification = sheets_verification.c
    proof = sheets_verification_production_binding.c
    binding = connection.get_execution_options().get(SHEETS_PRODUCTION_BINDING_OPTION)
    if binding is None:
        binding_matches = proof.binding_digest.is_(None)
    else:
        binding_matches = sa.and_(
            proof.binding_digest == binding.digest,
            spreadsheet_id == binding.production.spreadsheet_id,
            worksheet_id == binding.production.sheet_id,
        ).is_(True)
    # Inspect the newest result for the bound version. An older success cannot
    # authorize a call after a later pending, failed or malformed verification.
    return sa.select(
        verification.id.label("verification_id"), verification.state, verification.request_id,
        verification.verified_at, verification.failure_category, verification.evidence_scopes_completed,
        verification.credentialed_checks, verification.deterministic_fault_checks,
        binding_matches.label("binding_matches"),
    ).select_from(sheets_verification.outerjoin(
        sheets_verification_production_binding, verification.id == proof.verification_id,
    )).where(
        verification.workspace_id == workspace_id,
        verification.configuration_id == configuration_id,
        verification.configuration_version == version,
    ).order_by(verification.created_at.desc(), verification.id.desc()).limit(1)


def _execution_allowed_predicate(
    connection: Connection, workspace_id, configuration_id, version, mode, spreadsheet_id, worksheet_id,
):
    latest = latest_sheets_verification(
        connection, workspace_id, configuration_id, version, spreadsheet_id, worksheet_id,
    )
    verification = latest.selected_columns
    verified = latest.with_only_columns(sa.and_(
        verification.state == "verified",
        verification.verified_at.is_not(None),
        verification.binding_matches,
        _has_required_checks(verification.evidence_scopes_completed, SHEETS_VERIFICATION_SCOPES),
        _has_required_checks(verification.credentialed_checks, SHEETS_CREDENTIAL_CHECKS),
        _has_required_checks(verification.deterministic_fault_checks, SHEETS_FAULT_CHECKS),
    )).scalar_subquery()
    return sa.or_(
        mode == "mock",
        sa.and_(mode == "live", verified.is_(True)),
    )


def _has_required_checks(column, checks: frozenset[str]):
    non_string_item = sa.cast('$[*] ? (@.type() != "string")', JSONPATH)
    return sa.and_(column.contains(sorted(checks)), ~sa.func.jsonb_path_exists(column, non_string_item))


def _same_row_fenced(connection: Connection, effect: RowMapping) -> bool:
    return bool(connection.scalar(sa.select(sa.exists().where(
        external_effect.c.destination_id == effect["destination_id"],
        external_effect.c.effect_id != effect["effect_id"],
        external_effect.c.state.in_(REMOTE_RISK_STATES),
    ))))


def _latest_live_success(connection: Connection, effect: RowMapping) -> RowMapping | None:
    previous = external_effect.c
    revision = extraction_revision.c
    version = integration_configuration_version.c
    attempt = external_effect_attempt.c
    result = external_effect_result.c
    reconciliation = effect_reconciliation.c
    acknowledged = sa.exists(sa.select(1).select_from(external_effect_attempt.join(
        external_effect_result, result.attempt_id == attempt.id,
    )).where(
        attempt.effect_id == previous.effect_id,
        attempt.attempt_no == previous.current_attempt_no,
        attempt.state == "succeeded",
        result.outcome == "succeeded",
    ))
    matched = sa.exists().where(
        reconciliation.effect_id == previous.effect_id,
        reconciliation.state == "matched",
        reconciliation.remote_invoice_id == previous.invoice_id,
        reconciliation.remote_revision_id == previous.revision_id,
        reconciliation.remote_effect_id == previous.effect_id,
        reconciliation.remote_payload_hash == previous.payload_hash,
    )
    # Rank before testing the proof. An unusable latest success must prevent a write
    # grant, since absence of a predecessor lets the live adapter consider an append.
    return connection.execute(sa.select(
        external_effect, revision.revision_sequence, revision.fields, version.version, version.column_mapping,
        sa.or_(acknowledged, matched).label("success_confirmed"),
    ).select_from(external_effect).join(extraction_revision, sa.and_(
        revision.invoice_id == previous.invoice_id,
        revision.id == previous.revision_id,
    )).join(integration_configuration_version, sa.and_(
        version.workspace_id == previous.workspace_id,
        version.configuration_id == previous.configuration_id,
        version.version == previous.configuration_version,
    )).where(
        previous.workspace_id == effect["workspace_id"],
        previous.invoice_id == effect["invoice_id"],
        previous.configuration_id == effect["configuration_id"],
        previous.destination_id == effect["destination_id"],
        previous.spreadsheet_id == effect["spreadsheet_id"],
        previous.worksheet_id == effect["worksheet_id"],
        previous.state == "succeeded",
        version.mode == "live",
    ).order_by(
        revision.revision_sequence.desc(), previous.configuration_version.desc(), previous.effect_id,
    ).limit(1)).mappings().one_or_none()


def _historical_sheets_row(connection: Connection, previous: RowMapping) -> ExpectedSheetsRow | None:
    fields = previous["fields"]
    mapping = previous["column_mapping"]
    binding = _binding(previous["invoice_id"], previous["revision_id"], previous)
    if (
        not isinstance(fields, Mapping)
        or binding.effect_id != previous["effect_id"]
        or _payload_hash(binding, mapping, fields) != previous["payload_hash"]
    ):
        return None
    try:
        approved_at = _frozen_approved_at(connection, previous)
    except (ValueError, MultipleResultsFound):
        return None
    if approved_at is None:
        return None
    return expected_sheets_row(
        invoice_id=previous["invoice_id"], revision_id=previous["revision_id"],
        effect_id=previous["effect_id"], payload_hash=previous["payload_hash"],
        mapping=mapping, fields=fields, approved_at=approved_at,
    )


def _can_write_again(connection: Connection, locked: _LockedEffect) -> bool:
    config, effect = locked.configuration, locked.effect
    return (
        config is not None
        and _configuration_matches(effect, config)
        and configuration_execution_ready(connection, config)
        and approved_context(connection, locked.invoice, revision_id=effect["revision_id"]).eligible
    )


def _definite_retryable_result(connection: Connection, effect: RowMapping) -> bool:
    attempt, result = external_effect_attempt, external_effect_result
    return bool(connection.scalar(sa.select(sa.exists(
        sa.select(result.c.id).join(attempt, sa.and_(
            attempt.c.effect_id == result.c.effect_id,
            attempt.c.id == result.c.attempt_id,
            attempt.c.attempt_token == result.c.attempt_token,
        )).where(
            attempt.c.effect_id == effect["effect_id"],
            attempt.c.attempt_no == effect["current_attempt_no"],
            attempt.c.state == "failed_retryable",
            result.c.outcome == "failed_retryable",
            result.c.failure_category == "TRANSIENT",
            result.c.retry_disposition == "retry",
        ),
    ))))


def _retry_block_reason(
    connection: Connection,
    invoice_row: Mapping[str, Any],
    config: RowMapping | None,
    effect: RowMapping,
) -> str | None:
    if effect["invoice_id"] != invoice_row["id"] or effect["workspace_id"] != invoice_row["workspace_id"]:
        return "EFFECT_NOT_FOUND"
    state = effect["state"]
    if state in {"ambiguous", "reconciling"}:
        return "AMBIGUOUS_EXTERNAL_EFFECT"
    exhausted = effect["current_attempt_no"] >= _MAX_ATTEMPTS
    if state == "failed_permanent" and exhausted:
        category = connection.execute(sa.select(external_effect_result.c.failure_category).join(
            external_effect_attempt, external_effect_attempt.c.id == external_effect_result.c.attempt_id,
        ).where(
            external_effect_attempt.c.effect_id == effect["effect_id"],
            external_effect_attempt.c.attempt_no == effect["current_attempt_no"],
        )).scalar_one_or_none()
        if category == "TRANSIENT":
            return "RETRY_BUDGET_EXHAUSTED"
    if state != "retry_wait" or config is None or not _configuration_matches(effect, config):
        return "RETRY_NOT_ALLOWED"
    if exhausted:
        return "RETRY_BUDGET_EXHAUSTED"
    if (
        not configuration_execution_ready(connection, config)
        or not approved_context(connection, invoice_row, revision_id=effect["revision_id"]).eligible
        or not _definite_retryable_result(connection, effect)
        or _same_row_fenced(connection, effect)
    ):
        return "RETRY_NOT_ALLOWED"
    return None


def _frozen_approved_at(connection: Connection, effect: RowMapping) -> datetime | None:
    decision_id = audit_event.c.safe_detail["approval_decision_id"].astext
    recorded_id = connection.execute(sa.select(decision_id).where(
        audit_event.c.invoice_id == effect["invoice_id"],
        audit_event.c.workspace_id == effect["workspace_id"],
        audit_event.c.action == "effect.intent_created",
        audit_event.c.safe_detail["effect_id"].astext == effect["effect_id"],
    )).scalar_one_or_none()
    if recorded_id is not None:
        return connection.execute(sa.select(review_decision.c.created_at).where(
            review_decision.c.id == UUID(recorded_id),
            review_decision.c.invoice_id == effect["invoice_id"],
            review_decision.c.revision_id == effect["revision_id"],
            review_decision.c.accepted.is_(True),
            review_decision.c.decision.in_(("approved_auto", "approved_manual")),
        )).scalar_one_or_none()
    # Historical approval-created intents did not record a decision reference.
    decision = accepted_approval_decision(
        connection, effect["invoice_id"], effect["revision_id"], not_after=effect["created_at"],
    )
    return None if decision is None else decision["created_at"]


def _database_now(connection: Connection) -> datetime:
    return connection.execute(sa.select(sa.func.clock_timestamp())).scalar_one()


def _audit(
    connection: Connection,
    effect: RowMapping,
    action: str,
    result: str,
    *,
    actor_id: UUID | None = None,
    safe_detail: Mapping[str, Any] | None = None,
) -> None:
    append_audit_event(
        connection,
        event_id=uuid4(),
        workspace_id=effect["workspace_id"],
        invoice_id=effect["invoice_id"],
        effect_id=effect["effect_id"],
        actor_origin="system" if actor_id is None else "operator",
        actor_id=actor_id,
        action=action,
        result=result,
        safe_detail={"effect_id": effect["effect_id"], **(safe_detail or {})},
    )


def _expire(connection: Connection, effect: RowMapping, attempt: RowMapping, now: datetime) -> None:
    _complete(
        connection, effect, attempt, EffectWriteResult("AMBIGUOUS"), now,
        state="ambiguous", outcome="ambiguous", disposition="reconcile", next_at=None,
        expired=True,
    )


def _complete(
    connection: Connection,
    effect: RowMapping,
    attempt: RowMapping,
    result: EffectWriteResult,
    now: datetime,
    *,
    state: str,
    outcome: str,
    disposition: str,
    next_at: datetime | None,
    expired: bool = False,
) -> None:
    # The result trigger requires the matching grant while the immutable row is inserted.
    connection.execute(sa.insert(external_effect_result).values(
        id=uuid4(),
        effect_id=effect["effect_id"],
        attempt_id=attempt["id"],
        attempt_token=attempt["attempt_token"],
        outcome=outcome,
        failure_category=result.failure_category,
        retry_disposition=disposition,
        remote_invoice_id=result.remote_invoice_id,
        remote_revision_id=result.remote_revision_id,
        remote_effect_id=result.remote_effect_id,
        remote_payload_hash=result.remote_payload_hash,
        safe_detail={"reason": "grant_expired"} if expired else {},
        recorded_at=now,
    ))
    connection.execute(sa.update(external_effect_attempt).where(
        external_effect_attempt.c.id == attempt["id"],
    ).values(state=outcome, ended_at=now))
    connection.execute(sa.update(external_effect).where(
        external_effect.c.effect_id == effect["effect_id"],
    ).values(
        state=state, current_attempt_token=None, lease_expires_at=None,
        next_attempt_at=next_at, updated_at=now,
    ))
    details = {"attempt_no": attempt["attempt_no"]}
    if result.failure_category is not None:
        details["failure_category"] = result.failure_category
    _audit(connection, effect, "effect.grant_expired" if expired else "effect.result", state,
           safe_detail=details)
