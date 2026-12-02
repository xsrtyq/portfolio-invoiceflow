"""Huey-facing adapter for the fenced processing application service."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from sqlalchemy import URL, create_engine, text
from sqlalchemy.engine import Engine

from app.application.process_invoice import ExtractionProvider, ProcessingPipeline, ProcessingResult
from app.cli.demo_fixture_conversion import convert_demo_fixture
from app.documents.conversion import ConversionFailure, ConversionFailureCode, ConversionOutcome
from app.documents.store import DocumentStore
from app.workers.claims import AttemptClaim
from app.workers.heartbeat import owned_attempt_heartbeat


@contextmanager
def open_processing_pipeline(
    database_url: str | URL,
    store: DocumentStore,
    extractor: ExtractionProvider,
    *,
    connect_args: Mapping[str, Any] | None = None,
    _heartbeat_interval_seconds: float = 15,
) -> Iterator[ProcessingPipeline]:
    """Bind the processing queue to the in-memory synthetic fixture conversion."""
    if not 0 < _heartbeat_interval_seconds <= 15:
        raise ValueError("heartbeat interval must be positive and at most 15 seconds")
    engine = create_engine(database_url, connect_args=dict(connect_args or {}), pool_pre_ping=True)
    try:
        current_claim = ContextVar[AttemptClaim | None]("conversion_claim", default=None)

        @contextmanager
        def heartbeat(claim: AttemptClaim) -> Iterator[None]:
            context_token = current_claim.set(claim)
            try:
                with owned_attempt_heartbeat(engine, claim, interval_seconds=_heartbeat_interval_seconds):
                    yield
            finally:
                current_claim.reset(context_token)

        def convert(asset_id: UUID, media_type: str) -> ConversionOutcome:
            claim = current_claim.get()
            storage_key = _authorized_source(engine, claim, asset_id) if claim is not None else None
            if storage_key is None:
                return ConversionFailure(ConversionFailureCode.SOURCE_NOT_RETAINED)
            return convert_demo_fixture(store, storage_key, media_type)

        yield ProcessingPipeline(
            engine,
            convert=convert,
            extractor=extractor,
            claim_heartbeat=heartbeat,
        )
    finally:
        engine.dispose()


def _authorized_source(engine: Engine, claim: AttemptClaim, asset_id: UUID) -> UUID | None:
    """Resolve source bytes only for the current, still-live conversion grant."""
    with engine.connect() as connection:
        return connection.scalar(text("""
            SELECT d.storage_key
            FROM processing_run r
            JOIN processing_attempt a ON a.processing_run_id = r.id
            JOIN invoice i ON i.id = r.invoice_id
            JOIN document_asset d ON d.invoice_id = i.id
            WHERE r.id = :run_id AND r.invoice_id = :invoice_id
              AND r.state = 'claimed' AND r.current_attempt_token = :token
              AND a.id = :attempt_id AND a.state = 'claimed' AND a.attempt_token = :token
              AND r.attempt_deadline_at > clock_timestamp()
              AND r.lease_expires_at > clock_timestamp()
              AND a.lease_expires_at > clock_timestamp()
              AND i.lifecycle IN ('active', 'rejected')
              AND d.id = :asset_id AND d.retention_state = 'retained'
        """), {
            "run_id": claim.run_id, "invoice_id": claim.invoice_id,
            "attempt_id": claim.attempt_id, "token": claim.attempt_token, "asset_id": asset_id,
        })


def process_processing_run(pipeline: ProcessingPipeline, run_id: UUID) -> ProcessingResult:
    """Run one duplicate-tolerant delivery; the pipeline owns all fencing."""
    return pipeline.process(run_id)
