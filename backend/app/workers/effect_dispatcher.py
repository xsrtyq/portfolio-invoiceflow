"""Wake due Sheets work and recover expired grants from PostgreSQL."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy.engine import Engine

from app.persistence.repositories.effect_reconciliation import schedule_ambiguous
from app.persistence.repositories.effects import (
    EffectAdapterMode, due_effect_ids, expire_effect_claim, expired_effect_ids,
)
from app.workers.effect_task import register_effect_producer


EFFECT_QUEUE_NAME = "invoiceflow-effects"


def _check_batch_size(batch_size: int) -> None:
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")


def make_effect_delivery(huey: Any, *, batch_size: int = 100) -> Callable[[str], None]:
    """Build an API post-commit wake-up publisher without a writer adapter."""
    _check_batch_size(batch_size)
    task = register_effect_producer(huey)

    def publish(effect_id: str) -> None:
        if huey.pending_count() < batch_size:
            huey.enqueue(task.s(effect_id))

    return publish


def dispatch_due_effects(
    engine: Engine, huey: Any, task: Any, *, batch_size: int = 100, mode: EffectAdapterMode = "mock",
) -> list[str]:
    """Publish due hints after closing the candidate-read transaction."""
    _check_batch_size(batch_size)
    slots = batch_size - huey.pending_count()
    if slots <= 0:
        return []
    with engine.connect() as connection:
        candidates = due_effect_ids(connection, limit=slots, mode=mode)
    for effect_id in candidates:
        huey.enqueue(task.s(effect_id))
    return candidates


def reap_expired_effect_claims(engine: Engine, *, batch_size: int = 100) -> list[str]:
    """Recheck and persist each expiry independently under repository locks."""
    _check_batch_size(batch_size)
    with engine.connect() as connection:
        candidates = expired_effect_ids(connection, limit=batch_size)
    expired = []
    for effect_id in candidates:
        with engine.begin() as connection:
            if expire_effect_claim(connection, effect_id=effect_id):
                schedule_ambiguous(connection, effect_id=effect_id)
                expired.append(effect_id)
    return expired
