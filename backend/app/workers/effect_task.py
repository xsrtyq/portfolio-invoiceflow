"""Consume a committed Sheets write grant and record its classified outcome."""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Callable
import re
from threading import Lock
from time import monotonic
from typing import Any, Protocol

from sqlalchemy.engine import Engine

from app.persistence.clock import database_now
from app.persistence.repositories.effect_reconciliation import schedule_ambiguous
from app.persistence.repositories.effects import (
    EffectAdapterMode, EffectGrant, EffectWriteResult, claim_effect, finalize_effect,
)


_EFFECT_ID = re.compile(r"[0-9a-f]{64}")
_TASK_NAME = "invoiceflow_write_sheets_effect"
_REQUEST_TIMEOUT_SECONDS = 15.0


class EffectWriteUnavailable(RuntimeError):
    """This grant cannot start another transport mutation."""


class EffectWriter(Protocol):
    """Synchronous adapter; call `begin_write` immediately before the mutation.

    Use its returned request timeout and disable transport replay. Return
    TRANSIENT only with proof of definite noncommit. Any unclassified failure
    has unknown remote outcome. Success without a mutation requires exact
    remote identity and payload evidence.
    """

    def write(self, grant: EffectGrant, *, begin_write: Callable[[], float]) -> EffectWriteResult: ...


class _SingleWrite:
    def __init__(self, deadline: float) -> None:
        self._deadline = deadline
        self._lock = Lock()
        self._started = False
        self._closed = False

    def can_start(self) -> bool:
        return monotonic() + _REQUEST_TIMEOUT_SECONDS < self._deadline

    def begin(self) -> float:
        with self._lock:
            if self._closed or self._started or not self.can_start():
                raise EffectWriteUnavailable("Sheets write grant unavailable")
            self._started = True
            return _REQUEST_TIMEOUT_SECONDS

    def close(self) -> bool:
        with self._lock:
            self._closed = True
            return self._started


def _write_once(engine: Engine, adapter: EffectWriter, grant: EffectGrant) -> EffectWriteResult:
    # Anchor the DB sample at the beginning of the round trip. Time spent
    # acquiring the connection or reading the clock cannot extend the grant.
    sampled_at = monotonic()
    with engine.connect() as connection:
        remaining = (grant.lease_expires_at - database_now(connection)).total_seconds()
    admission = _SingleWrite(sampled_at + remaining)
    if not admission.can_start():
        return EffectWriteResult(failure_category="AMBIGUOUS")

    try:
        result = adapter.write(grant, begin_write=admission.begin)
    except (Exception, CancelledError):
        # The exception text may carry payloads or transport details.
        return EffectWriteResult(failure_category="AMBIGUOUS")
    finally:
        started = admission.close()
    if not isinstance(result, EffectWriteResult):
        return EffectWriteResult(failure_category="AMBIGUOUS")
    if result.failure_category is None and not started and not _matches_grant(result, grant):
        return EffectWriteResult(failure_category="AMBIGUOUS")
    return result


def _matches_grant(result: EffectWriteResult, grant: EffectGrant) -> bool:
    return (
        result.remote_invoice_id == grant.invoice_id
        and result.remote_revision_id == grant.revision_id
        and result.remote_effect_id == grant.effect_id
        and result.remote_payload_hash == grant.payload_hash
    )


def _register_effect_task(huey: Any, consume: Callable[[str], None]) -> Any:
    @huey.task(name=_TASK_NAME, retries=0)
    def wake(effect_id: str) -> None:
        if isinstance(effect_id, str) and _EFFECT_ID.fullmatch(effect_id):
            consume(effect_id)

    return wake


def register_effect_consumer(
    huey: Any, engine: Engine, adapter: EffectWriter, *, mode: EffectAdapterMode = "mock",
) -> Any:
    """Register a wake-up containing only the effect identity."""
    def consume(effect_id: str) -> None:
        with engine.begin() as connection:
            grant = claim_effect(connection, effect_id=effect_id, mode=mode)
        if grant is None:
            return
        result = _write_once(engine, adapter, grant)
        with engine.begin() as connection:
            published = finalize_effect(connection, grant=grant, result=result)
            if published and result.failure_category == "AMBIGUOUS":
                schedule_ambiguous(connection, effect_id=grant.effect_id)

    return _register_effect_task(huey, consume)


def register_effect_producer(huey: Any) -> Any:
    """Bind the same task identity in a producer process without an adapter."""
    def consume(_effect_id: str) -> None:
        raise RuntimeError("Sheets effect task requires a worker adapter")

    return _register_effect_task(huey, consume)
