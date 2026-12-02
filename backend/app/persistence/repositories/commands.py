"""Command-receipt persistence for authenticated business mutations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
import re
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from app.persistence.models.core import command_receipt


_REPLAY_RETENTION = timedelta(days=30)
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")


class CommandReceiptState(str, Enum):
    RESERVED = "reserved"
    COMPLETED = "completed"
    FAILED = "failed"


class ReceiptReservationOutcome(str, Enum):
    RESERVED = "reserved"
    REPLAY_RESERVED = "replay_reserved"
    REPLAY_COMPLETED = "replay_completed"
    REPLAY_FAILED = "replay_failed"
    EXPIRED = "expired"


class CommandReceiptError(RuntimeError):
    """Base error for stable command-receipt failures."""


class InvalidCommandReceipt(ValueError):
    """The caller supplied a value that cannot be a receipt identity."""


class ReceiptOperationRejected(InvalidCommandReceipt):
    """A session lifecycle operation was passed to the business receipt path."""


class ReceiptHashMismatch(CommandReceiptError):
    """An existing replay identity is bound to a different request hash."""

    def __init__(self, receipt: "CommandReceipt") -> None:
        super().__init__("idempotency key is already bound to a different request hash")
        self.receipt = receipt


class ReceiptNotFound(CommandReceiptError):
    """A requested receipt is absent from the authoritative database."""


class ReceiptStateTransitionError(CommandReceiptError):
    """A receipt was not in the state required for the requested transition."""


@dataclass(frozen=True)
class CommandIdentity:
    """Exact business-command replay identity and canonical request hash."""

    workspace_id: UUID
    actor_id: UUID
    operation: str
    idempotency_key: str
    request_hash: str


@dataclass(frozen=True)
class CommandReceipt:
    id: UUID
    workspace_id: UUID
    actor_id: UUID
    operation: str
    idempotency_key: str
    request_hash: str
    state: CommandReceiptState
    response_identity: str | None
    response_status: int | None
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ReceiptReservation:
    outcome: ReceiptReservationOutcome
    receipt: CommandReceipt

    @property
    def permits_business_mutation(self) -> bool:
        """Only a newly reserved receipt may proceed with a business mutation."""
        return self.outcome is ReceiptReservationOutcome.RESERVED


class CommandReceiptRepository:
    """Use one caller-owned SQLAlchemy connection; never commit or roll back."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def reserve(self, identity: CommandIdentity) -> ReceiptReservation:
        """Reserve an exact replay identity or return its persisted replay state.

        PostgreSQL `ON CONFLICT DO NOTHING` serializes concurrent reservation
        races.  The winner is the only caller permitted to run a business
        mutation; same-hash losers receive a typed replay outcome and a
        different hash raises before any mutation can run.
        """
        self._validate_identity(identity)
        now = datetime.now(UTC)
        inserted = self._connection.execute(
            insert(command_receipt)
            .values(
                id=uuid4(),
                workspace_id=identity.workspace_id,
                actor_id=identity.actor_id,
                operation=identity.operation,
                idempotency_key=identity.idempotency_key,
                request_hash=identity.request_hash,
                state=CommandReceiptState.RESERVED.value,
                expires_at=now + _REPLAY_RETENTION,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    command_receipt.c.workspace_id,
                    command_receipt.c.actor_id,
                    command_receipt.c.operation,
                    command_receipt.c.idempotency_key,
                )
            )
            .returning(*command_receipt.c)
        ).mappings().one_or_none()
        if inserted is not None:
            return ReceiptReservation(
                outcome=ReceiptReservationOutcome.RESERVED,
                receipt=self._to_receipt(inserted),
            )

        receipt = self._read_by_replay_identity(identity, lock=True)
        if receipt is None:
            raise ReceiptNotFound("conflicting command receipt disappeared before it could be read")
        self._raise_if_hash_mismatch(identity, receipt)
        if receipt.expires_at <= now:
            return ReceiptReservation(ReceiptReservationOutcome.EXPIRED, receipt)
        return ReceiptReservation(self._replay_outcome(receipt), receipt)

    def complete(
        self,
        identity: CommandIdentity,
        *,
        response_identity: str,
        response_status: int,
    ) -> CommandReceipt:
        """Persist the safe completed response without committing the UoW."""
        return self._finish(
            identity,
            state=CommandReceiptState.COMPLETED,
            response_identity=response_identity,
            response_status=response_status,
        )

    def fail(
        self,
        identity: CommandIdentity,
        *,
        response_identity: str,
        response_status: int,
    ) -> CommandReceipt:
        """Persist a safe terminal failure response without committing the UoW."""
        return self._finish(
            identity,
            state=CommandReceiptState.FAILED,
            response_identity=response_identity,
            response_status=response_status,
        )

    def read(self, identity: CommandIdentity) -> CommandReceipt | None:
        """Read a receipt by its replay identity, including terminal outcomes."""
        self._validate_identity(identity)
        receipt = self._read_by_replay_identity(identity, lock=False)
        if receipt is not None:
            self._raise_if_hash_mismatch(identity, receipt)
        return receipt

    def _finish(
        self,
        identity: CommandIdentity,
        *,
        state: CommandReceiptState,
        response_identity: str,
        response_status: int,
    ) -> CommandReceipt:
        self._validate_identity(identity)
        self._validate_response(response_identity, response_status)
        row = self._connection.execute(
            sa.update(command_receipt)
            .where(
                self._identity_predicate(identity),
                command_receipt.c.request_hash == identity.request_hash,
                command_receipt.c.state == CommandReceiptState.RESERVED.value,
            )
            .values(
                state=state.value,
                response_identity=response_identity,
                response_status=response_status,
            )
            .returning(*command_receipt.c)
        ).mappings().one_or_none()
        if row is not None:
            return self._to_receipt(row)

        receipt = self._read_by_replay_identity(identity, lock=True)
        if receipt is None:
            raise ReceiptNotFound("command receipt was not reserved")
        self._raise_if_hash_mismatch(identity, receipt)
        if (
            receipt.state is state
            and receipt.response_identity == response_identity
            and receipt.response_status == response_status
        ):
            return receipt
        raise ReceiptStateTransitionError(
            f"cannot transition receipt from {receipt.state.value!r} to {state.value!r}"
        )

    def _read_by_replay_identity(
        self, identity: CommandIdentity, *, lock: bool
    ) -> CommandReceipt | None:
        statement = sa.select(*command_receipt.c).where(self._identity_predicate(identity))
        if lock:
            statement = statement.with_for_update()
        row = self._connection.execute(statement).mappings().one_or_none()
        return None if row is None else self._to_receipt(row)

    @staticmethod
    def _identity_predicate(identity: CommandIdentity) -> sa.ColumnElement[bool]:
        return sa.and_(
            command_receipt.c.workspace_id == identity.workspace_id,
            command_receipt.c.actor_id == identity.actor_id,
            command_receipt.c.operation == identity.operation,
            command_receipt.c.idempotency_key == identity.idempotency_key,
        )

    @staticmethod
    def _raise_if_hash_mismatch(identity: CommandIdentity, receipt: CommandReceipt) -> None:
        if receipt.request_hash != identity.request_hash:
            raise ReceiptHashMismatch(receipt)

    @staticmethod
    def _replay_outcome(receipt: CommandReceipt) -> ReceiptReservationOutcome:
        match receipt.state:
            case CommandReceiptState.RESERVED:
                return ReceiptReservationOutcome.REPLAY_RESERVED
            case CommandReceiptState.COMPLETED:
                return ReceiptReservationOutcome.REPLAY_COMPLETED
            case CommandReceiptState.FAILED:
                return ReceiptReservationOutcome.REPLAY_FAILED
        raise ReceiptStateTransitionError(f"unknown command receipt state: {receipt.state!r}")

    @staticmethod
    def _to_receipt(row: sa.RowMapping) -> CommandReceipt:
        return CommandReceipt(
            id=row["id"],
            workspace_id=row["workspace_id"],
            actor_id=row["actor_id"],
            operation=row["operation"],
            idempotency_key=row["idempotency_key"],
            request_hash=row["request_hash"],
            state=CommandReceiptState(row["state"]),
            response_identity=row["response_identity"],
            response_status=row["response_status"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _validate_identity(identity: CommandIdentity) -> None:
        if not isinstance(identity.workspace_id, UUID):
            raise InvalidCommandReceipt("workspace_id must be a UUID")
        if not isinstance(identity.actor_id, UUID):
            raise InvalidCommandReceipt("actor_id must be a UUID")
        if not isinstance(identity.operation, str) or not identity.operation.strip():
            raise InvalidCommandReceipt("operation must be a non-empty string")
        if identity.operation != identity.operation.strip():
            raise InvalidCommandReceipt("operation must not contain surrounding whitespace")
        if len(identity.operation) > 100:
            raise InvalidCommandReceipt("operation exceeds 100 characters")
        if identity.operation.casefold() in {"login", "logout"}:
            raise ReceiptOperationRejected("login and logout do not use command receipts")
        if not isinstance(identity.idempotency_key, str) or not identity.idempotency_key:
            raise InvalidCommandReceipt("idempotency key must be a non-empty string")
        if len(identity.idempotency_key) > 200:
            raise InvalidCommandReceipt("idempotency key exceeds 200 characters")
        if not isinstance(identity.request_hash, str) or _SHA256.fullmatch(identity.request_hash) is None:
            raise InvalidCommandReceipt("request hash must be 64 lowercase hexadecimal characters")

    @staticmethod
    def _validate_response(response_identity: str, response_status: int) -> None:
        if not isinstance(response_identity, str) or not response_identity:
            raise InvalidCommandReceipt("response identity must be a non-empty string")
        if len(response_identity) > 200:
            raise InvalidCommandReceipt("response identity exceeds 200 characters")
        if not isinstance(response_status, int) or isinstance(response_status, bool):
            raise InvalidCommandReceipt("response status must be an integer")
        if not 100 <= response_status <= 599:
            raise InvalidCommandReceipt("response status must be an HTTP status code")


def read_after_reconnect(engine: Engine, identity: CommandIdentity) -> CommandReceipt | None:
    """Recover an unknown commit outcome from a fresh, read-only connection."""
    with engine.connect() as connection:
        read_connection = connection.execution_options(isolation_level="AUTOCOMMIT")
        return CommandReceiptRepository(read_connection).read(identity)
