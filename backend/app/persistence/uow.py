"""Explicit ownership of one SQLAlchemy connection and transaction."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.engine import Connection, Engine, Transaction


T = TypeVar("T")


class UnitOfWorkStateError(RuntimeError):
    """Raised when a unit of work is used outside its valid lifecycle."""


class UnitOfWork:
    """Own one PostgreSQL connection and one root transaction.

    Repositories only receive :attr:`connection`; they never open, commit, or
    roll back their own transactions.  A commit exception deliberately remains
    visible to the caller: it may represent an unknown commit outcome and must
    be resolved from durable state after reconnecting.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._connection: Connection | None = None
        self._transaction: Transaction | None = None
        self._commit_attempted = False

    @property
    def connection(self) -> Connection:
        """The transaction-bound connection owned by this unit of work."""
        if (
            self._connection is None
            or self._transaction is None
            or not self._transaction.is_active
            or self._commit_attempted
        ):
            raise UnitOfWorkStateError("unit of work has no usable active transaction")
        return self._connection

    def __enter__(self) -> "UnitOfWork":
        if self._connection is not None:
            raise UnitOfWorkStateError("unit of work is already active")

        connection = self._engine.connect()
        try:
            transaction = connection.begin()
        except BaseException:
            connection.close()
            raise

        self._connection = connection
        self._transaction = transaction
        self._commit_attempted = False
        return self

    def commit(self) -> None:
        """Commit the owned transaction exactly once.

        No exception is caught here.  In particular, a connection failure while
        acknowledging a commit is not treated as a rollback; callers must use
        :meth:`read_after_reconnect` to recover the durable command identity.
        """
        transaction = self._require_active_transaction()
        if self._commit_attempted:
            raise UnitOfWorkStateError("commit was already attempted")

        self._commit_attempted = True
        transaction.commit()

    def rollback(self) -> None:
        """Roll back an uncommitted transaction explicitly."""
        transaction = self._require_active_transaction()
        if self._commit_attempted:
            raise UnitOfWorkStateError(
                "cannot infer rollback after a commit attempt; reconnect and read durable state"
            )
        transaction.rollback()

    def read_after_reconnect(self, reader: Callable[[Connection], T]) -> T:
        """Run a recovery read on a fresh autocommit PostgreSQL connection.

        This is intentionally read-only recovery plumbing, not a replacement
        transaction or an in-memory fallback.  The supplied reader should read
        a receipt or durable business identity and return that persisted result.
        """
        if not self._commit_attempted:
            raise UnitOfWorkStateError(
                "reconnect recovery is only valid after a commit attempt"
            )
        with self._engine.connect() as connection:
            read_connection = connection.execution_options(isolation_level="AUTOCOMMIT")
            return reader(read_connection)

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        transaction = self._transaction
        connection = self._connection
        try:
            # A failed commit acknowledgement is intentionally left unresolved:
            # issuing a rollback would not prove that the database did not
            # commit.  All other uncommitted exits are rolled back.
            if (
                transaction is not None
                and transaction.is_active
                and not self._commit_attempted
            ):
                transaction.rollback()
        finally:
            self._transaction = None
            self._connection = None
            if connection is not None:
                connection.close()

    def _require_active_transaction(self) -> Transaction:
        transaction = self._transaction
        if transaction is None or not transaction.is_active:
            raise UnitOfWorkStateError("unit of work has no active transaction")
        return transaction
