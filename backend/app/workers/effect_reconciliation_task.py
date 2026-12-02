"""Poll the durable reconciliation schedule using an injected read-only adapter."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from sqlalchemy.engine import Engine

from app.integrations.sheets.base import SheetsReader, SheetsReadResult
from app.persistence.repositories import effect_reconciliation as repository
from app.persistence.repositories.effect_reconciliation import ReconciliationGrant

if TYPE_CHECKING:
    from app.persistence.repositories.effects import EffectAdapterMode


def run_due_reconciliations(
    engine: Engine,
    reader_for: Callable[[ReconciliationGrant], SheetsReader | None],
    *,
    batch_size: int = 100,
    mode: EffectAdapterMode | None = None,
) -> int:
    with engine.connect() as connection:
        unseeded = repository.unscheduled_ambiguous_effect_ids(connection, limit=batch_size, mode=mode)
    for effect_id in unseeded:
        with engine.begin() as connection:
            repository.schedule_ambiguous(connection, effect_id=effect_id)

    with engine.connect() as connection:
        due = repository.due_reconciliation_ids(connection, limit=batch_size, mode=mode)
    processed = 0
    for reconciliation_id in due:
        with engine.begin() as connection:
            grant = repository.claim_reconciliation(connection, reconciliation_id)
        if grant is None:
            continue
        observation = _read(engine, reader_for, grant)
        with engine.begin() as connection:
            repository.finish_reconciliation(connection, grant, observation)
        processed += 1
    return processed


def _read(
    engine: Engine,
    reader_for: Callable[[ReconciliationGrant], SheetsReader | None],
    grant: ReconciliationGrant,
) -> SheetsReadResult:
    if grant.expected_row is None:
        return SheetsReadResult(failure_category="MAPPING")
    reader = reader_for(grant)
    if reader is None:
        return SheetsReadResult(failure_category="AMBIGUOUS")
    with engine.begin() as connection:
        admitted = repository.begin_reconciliation_read(connection, grant)
    if not admitted:
        return SheetsReadResult(failure_category="AMBIGUOUS")
    try:
        # The injected reader is responsible for the contracted transport
        # timeout. There is no database transaction across the lookup.
        return reader.read(grant.destination)
    except (ConnectionError, TimeoutError):
        return SheetsReadResult(failure_category="AMBIGUOUS")
