"""PostgreSQL wall time for durable timestamps and comparisons."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.engine import Connection


def database_now(connection: Connection, now: datetime | None = None) -> datetime:
    """Read the database wall clock, with an explicit override for deterministic callers.

    State transitions call this in a separate statement after acquiring their row locks.
    """
    if now is not None:
        return now
    return connection.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
