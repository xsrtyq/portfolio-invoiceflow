"""PostgreSQL transaction fencing shared by upload acceptance and orphan cleanup."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Connection


def lock_upload_acceptance(connection: Connection, storage_key: UUID) -> None:
    """Fence the acceptance writes until PostgreSQL resolves their transaction."""
    connection.execute(
        sa.text("SELECT pg_advisory_xact_lock(CAST(:high AS integer), CAST(:low AS integer))"),
        _lock_parameters(storage_key),
    )


def try_lock_upload_acceptance(connection: Connection, storage_key: UUID) -> bool:
    """Check the same fence without waiting while cleanup holds the volume lock."""
    return connection.execute(
        sa.text("SELECT pg_try_advisory_xact_lock(CAST(:high AS integer), CAST(:low AS integer))"),
        _lock_parameters(storage_key),
    ).scalar_one() is True


def _lock_parameters(storage_key: UUID) -> dict[str, int]:
    # The two-int namespace is separate from the bigint conversion lock.
    # A UUID prefix collision only adds contention between different uploads.
    return {
        "high": int.from_bytes(storage_key.bytes[:4], "big", signed=True),
        "low": int.from_bytes(storage_key.bytes[4:8], "big", signed=True),
    }
