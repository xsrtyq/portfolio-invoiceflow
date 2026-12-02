"""Versioned Sheets configuration and durable verification acceptance."""

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any, TypeVar
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine, RowMapping

from app.application.review_commands import ReviewCommandError, workspace_for_actor
from app.domain.identities import canonical_request_hash
from app.health.runtime import _CREDENTIAL_CHECKS, _FAULT_CHECKS, _verification_state
from app.integrations.sheets.base import TECHNICAL_COLUMNS
from app.persistence.models.effects import (
    external_effect,
    integration_configuration,
    integration_configuration_version,
    sheets_verification,
)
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
from app.persistence.repositories.effects import (
    REMOTE_RISK_STATES,
    _current_configuration,
    cancel_superseded_effects,
    latest_sheets_verification,
)
from app.persistence.uow import UnitOfWork


_LOGGER = logging.getLogger(__name__)
_ACTIVE_VERIFICATION_PREDICATE = sa.text("state IN ('live_verification_pending', 'claimed')")
_EVIDENCE_SCOPES = {"mock_contract", "credentialed_sandbox", "deterministic_fault_evidence"}
_Result = TypeVar("_Result")


@dataclass(frozen=True)
class SheetsConfigurationProjection:
    body: dict[str, Any]
    superseded_remote_risk: bool


@dataclass(frozen=True)
class SheetsConfigurationChange:
    base_version: int
    mode: str
    enabled: bool
    target: dict[str, str] | None
    column_mapping: dict[str, str] | None

    def validate(self) -> None:
        columns = set((self.column_mapping or {}).values())
        if (
            (self.mode != "disabled") != self.enabled
            or (self.enabled and (self.target is None or self.column_mapping is None))
            or (self.target is not None and any(not _usable_identifier(value) for value in self.target.values()))
            or (self.column_mapping is not None and (
                len(columns) != len(self.column_mapping)
                or columns & TECHNICAL_COLUMNS
                or any(not _usable_identifier(column) for column in columns)
            ))
        ):
            raise ReviewCommandError("INVALID_MAPPING", 422)


def _usable_identifier(value: str) -> bool:
    return bool(value.strip()) and "\x00" not in value and not any("\ud800" <= char <= "\udfff" for char in value)


class SheetsConfigurationService:
    def __init__(self, engine: Engine, *, verification_delivery: Callable[[UUID], None] | None = None) -> None:
        self._engine = engine
        self._verification_delivery = verification_delivery

    def get(self, workspace_id: UUID) -> SheetsConfigurationProjection:
        authority = integration_configuration
        version = integration_configuration_version
        with self._engine.connect() as connection:
            latest = latest_sheets_verification(
                connection, version.c.workspace_id, version.c.configuration_id, version.c.version,
                version.c.spreadsheet_id, version.c.worksheet_id,
            ).where(version.c.mode == "live").correlate(version).lateral()
            risk = _superseded_risk(workspace_id, version.c.configuration_id, version.c.version).correlate(version)
            statement = sa.select(
                *version.c, *latest.c, risk.label("superseded_remote_risk"),
            ).select_from(
                authority.join(version, sa.and_(
                    version.c.configuration_id == authority.c.id,
                    version.c.workspace_id == authority.c.workspace_id,
                    version.c.version == authority.c.current_version,
                )).outerjoin(latest, sa.true())
            ).where(authority.c.workspace_id == workspace_id)
            row = connection.execute(statement).mappings().one_or_none()
        if row is None:
            return _configuration_projection(None, False)
        return _configuration_projection(row, row["superseded_remote_risk"], verification=row)

    def save(
        self, *, actor_id: UUID, idempotency_key: str, change: SheetsConfigurationChange,
    ) -> SheetsConfigurationProjection:
        change.validate()
        result, _ = self._execute(
            actor_id, idempotency_key, "updateSheetsConfiguration", 200,
            {
                "base_version": change.base_version, "mode": change.mode, "enabled": change.enabled,
                "target": change.target, "column_mapping": change.column_mapping,
            },
            lambda connection, workspace_id: _save(connection, workspace_id, actor_id, change),
            _replay_save,
        )
        return result

    def request_verification(
        self, *, actor_id: UUID, idempotency_key: str, configuration_version: int,
    ) -> dict[str, Any]:
        result, created = self._execute(
            actor_id, idempotency_key, "verifySheetsConfiguration", 202,
            {"configuration_version": configuration_version},
            lambda connection, workspace_id: _request_verification(
                connection, workspace_id, actor_id, configuration_version,
            ),
            _replay_verification,
        )
        if created and self._verification_delivery is not None:
            try:
                self._verification_delivery(result["verification_id"])
            except Exception:
                _LOGGER.warning("Sheets verification wakeup failed; the durable intent remains pending")
        return result

    def _execute(
        self, actor_id: UUID, key: str, operation: str, status: int, payload: dict[str, Any],
        mutate: Callable[[Connection, UUID], tuple[str, _Result]],
        load_result: Callable[[Connection, UUID, str], _Result],
    ) -> tuple[_Result, bool]:
        identity = None
        committing = False
        failure = None
        try:
            with UnitOfWork(self._engine) as uow:
                connection = uow.connection
                workspace_id = workspace_for_actor(connection, actor_id)
                identity = CommandIdentity(workspace_id, actor_id, operation, key, canonical_request_hash(payload))
                receipts = CommandReceiptRepository(connection)
                try:
                    reserved = receipts.reserve(identity)
                except ReceiptHashMismatch:
                    raise ReviewCommandError("IDEMPOTENCY_CONFLICT", 409) from None
                if reserved.outcome in {
                    ReceiptReservationOutcome.REPLAY_COMPLETED, ReceiptReservationOutcome.REPLAY_FAILED,
                }:
                    return _replay(connection, reserved.receipt, status, load_result), False
                if not reserved.permits_business_mutation:
                    raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)
                try:
                    with connection.begin_nested():
                        response_identity, result = mutate(connection, workspace_id)
                except ReviewCommandError as error:
                    failure = error
                    receipts.fail(identity, response_identity=error.code, response_status=error.status_code)
                else:
                    receipts.complete(identity, response_identity=response_identity, response_status=status)
                committing = True
                uow.commit()
        except Exception:
            if not committing or identity is None:
                raise
            receipt = read_after_reconnect(self._engine, identity)
            if receipt is None or receipt.state is CommandReceiptState.RESERVED:
                raise
            with self._engine.connect() as connection:
                return _replay(connection, receipt, status, load_result), False
        if failure is not None:
            raise failure
        return result, True


def _replay(
    connection: Connection, receipt: CommandReceipt, status: int,
    load_result: Callable[[Connection, UUID, str], _Result],
) -> _Result:
    if receipt.state is CommandReceiptState.FAILED and receipt.response_identity and receipt.response_status:
        raise ReviewCommandError(receipt.response_identity, receipt.response_status)
    if receipt.state is CommandReceiptState.COMPLETED and receipt.response_identity and receipt.response_status == status:
        return load_result(connection, receipt.workspace_id, receipt.response_identity)
    raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)


def _save(
    connection: Connection, workspace_id: UUID, actor_id: UUID, change: SheetsConfigurationChange,
) -> tuple[str, SheetsConfigurationProjection]:
    authority = integration_configuration
    version = integration_configuration_version
    current = _current_configuration(connection, workspace_id, lock=True)
    if change.base_version != (current["version"] if current is not None else 0):
        raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)

    new_version = change.base_version + 1
    if current is None:
        # No authority row exists to lock on first save. The workspace uniqueness
        # constraint serializes contenders without taking an invoice/workspace lock.
        configuration_id = connection.scalar(insert(authority).values(
            id=uuid4(), workspace_id=workspace_id, current_version=new_version,
        ).on_conflict_do_nothing(index_elements=[authority.c.workspace_id]).returning(authority.c.id))
        if configuration_id is None:
            raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)
    else:
        configuration_id = current["configuration_id"]

    target = change.target or {}
    saved = connection.execute(sa.insert(version).values(
        configuration_id=configuration_id, workspace_id=workspace_id, version=new_version,
        mode=change.mode, enabled=change.enabled, created_by=actor_id,
        spreadsheet_id=target.get("spreadsheet_id"), worksheet_id=target.get("worksheet_id"),
        # A new configuration may require a new effect for the same revision/destination.
        mapping_version=new_version if change.column_mapping is not None else None,
        column_mapping=change.column_mapping if change.column_mapping is not None else sa.null(),
    ).returning(*version.c)).mappings().one()

    if current is not None:
        advanced = connection.scalar(sa.update(authority).where(
            authority.c.id == configuration_id,
            authority.c.workspace_id == workspace_id,
            authority.c.current_version == change.base_version,
        ).values(current_version=new_version, updated_at=sa.func.clock_timestamp()).returning(authority.c.id))
        if advanced is None:
            raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)
    cancelled = cancel_superseded_effects(connection, configuration_id=configuration_id, current_version=new_version)
    risk = bool(connection.scalar(sa.select(_superseded_risk(workspace_id, configuration_id, new_version))))
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=workspace_id, actor_id=actor_id, actor_origin="operator",
        action="integration.sheets.configuration_saved", result="saved",
        safe_detail={
            "configuration_id": str(configuration_id), "configuration_version": new_version,
            "cancelled_unclaimed_count": len(cancelled), "superseded_remote_risk": risk,
        },
    )
    # Only the transition's immutable version identity and its safe risk flag are retained.
    return f"{configuration_id}:{new_version}:{int(risk)}", _configuration_projection(saved, risk)


def _superseded_risk(workspace_id: UUID, configuration_id: Any, version: Any) -> Any:
    return sa.exists().where(
        external_effect.c.workspace_id == workspace_id,
        external_effect.c.configuration_id == configuration_id,
        external_effect.c.configuration_version < version,
        external_effect.c.state.in_(REMOTE_RISK_STATES),
    )


def _replay_save(connection: Connection, workspace_id: UUID, receipt_identity: str) -> SheetsConfigurationProjection:
    configuration_id, saved_version, risk = receipt_identity.split(":")
    version = integration_configuration_version
    saved = connection.execute(sa.select(version).where(
        version.c.configuration_id == UUID(configuration_id),
        version.c.workspace_id == workspace_id,
        version.c.version == int(saved_version),
    )).mappings().one()
    return _configuration_projection(saved, risk == "1")


def _request_verification(
    connection: Connection, workspace_id: UUID, actor_id: UUID, configuration_version: int,
) -> tuple[str, dict[str, Any]]:
    current = _current_configuration(connection, workspace_id, lock=True)
    if current is None:
        raise ReviewCommandError("CONFIGURATION_NOT_READY", 409)
    if current["version"] != configuration_version:
        raise ReviewCommandError("CONFIGURATION_CONFLICT", 409)
    if current["mode"] != "live" or not current["enabled"]:
        raise ReviewCommandError("CONFIGURATION_NOT_READY", 409)
    verification = sheets_verification
    verification_id, request_id = uuid4(), uuid4()
    # The matching partial unique index also protects against concurrent worker state changes.
    accepted_at = sa.func.statement_timestamp()
    inserted = connection.scalar(insert(verification).values(
        id=verification_id, workspace_id=workspace_id, configuration_id=current["configuration_id"],
        configuration_version=configuration_version, request_id=request_id, state="live_verification_pending",
        created_at=accepted_at, updated_at=accepted_at,
    ).on_conflict_do_nothing(
        index_elements=[verification.c.configuration_id, verification.c.configuration_version],
        index_where=_ACTIVE_VERIFICATION_PREDICATE,
    ).returning(verification.c.id))
    if inserted is None:
        raise ReviewCommandError("VERIFICATION_IN_PROGRESS", 409)
    append_audit_event(
        connection, event_id=uuid4(), workspace_id=workspace_id, actor_id=actor_id, actor_origin="operator",
        action="integration.sheets.verification_requested", result="pending",
        safe_detail={
            "configuration_id": str(current["configuration_id"]), "configuration_version": configuration_version,
            "verification_id": str(verification_id), "request_id": str(request_id),
        },
    )
    return str(verification_id), _pending_verification(verification_id, request_id)


def _replay_verification(connection: Connection, workspace_id: UUID, receipt_identity: str) -> dict[str, Any]:
    verification = sheets_verification
    row = connection.execute(sa.select(verification.c.id, verification.c.request_id).where(
        verification.c.id == UUID(receipt_identity), verification.c.workspace_id == workspace_id,
    )).mappings().one()
    return _pending_verification(row["id"], row["request_id"])


def _pending_verification(verification_id: UUID, request_id: UUID) -> dict[str, Any]:
    return _verification_projection("live_verification_pending", verification_id=verification_id, request_id=request_id)


def _verification_projection(
    state: str, *, verification_id: UUID | None = None, request_id: UUID | None = None,
) -> dict[str, Any]:
    return {
        "verification_id": verification_id, "state": state, "request_id": request_id,
        "evidence_scopes_completed": [], "credentialed_checks": [], "deterministic_fault_checks": [],
        "verified_at": None, "failure_category": None,
    }


def _configuration_projection(
    config: RowMapping | None, risk: bool, *, verification: RowMapping | None = None,
) -> SheetsConfigurationProjection:
    if config is None:
        return SheetsConfigurationProjection({
            "configuration_id": None, "version": 0, "mode": "not_configured", "enabled": False,
            "target": None, "column_mapping": None, "verification": _verification_projection("not_configured"),
        }, risk)

    mode = config["mode"]
    if mode == "live":
        evidence = _live_verification(verification)
    else:
        evidence = _verification_projection("mock_demo" if mode == "mock" else "not_applicable")
    target = None
    if config["spreadsheet_id"] is not None:
        target = {"spreadsheet_id": config["spreadsheet_id"], "worksheet_id": config["worksheet_id"]}
    return SheetsConfigurationProjection({
        "configuration_id": config["configuration_id"], "version": config["version"], "mode": mode,
        "enabled": config["enabled"], "target": target, "column_mapping": config["column_mapping"],
        "verification": evidence,
    }, risk)


def _live_verification(verification: RowMapping | None) -> dict[str, Any]:
    if verification is None or verification["verification_id"] is None:
        return _verification_projection("live_verification_pending")
    if verification["state"] == "verified" and verification["binding_matches"] is not True:
        return _verification_projection("live_verification_pending")
    state = _verification_state(verification)
    body = _verification_projection(
        state, verification_id=verification["verification_id"], request_id=verification["request_id"],
    )
    for key, allowed in (
        ("evidence_scopes_completed", _EVIDENCE_SCOPES),
        ("credentialed_checks", _CREDENTIAL_CHECKS),
        ("deterministic_fault_checks", _FAULT_CHECKS),
    ):
        body[key] = _allowed_evidence(verification[key], allowed)
    if state == "verified":
        body["verified_at"] = verification["verified_at"]
    if state == "failed":
        body["failure_category"] = verification["failure_category"]
    return body


def _allowed_evidence(values: object, allowed: set[str] | frozenset[str]) -> list[str]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value in allowed))
