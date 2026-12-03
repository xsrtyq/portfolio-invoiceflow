"""Classified conversion failures through the PostgreSQL processing boundary."""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from app.application.process_invoice import ProcessingPipeline
from app.cli.worker import DemoExtractor
from app.documents.conversion import ConvertedDocument
from app.providers.extraction.schema import MAX_DOCUMENT_TEXT
from app.workers.processing_task import open_processing_pipeline
from isolated_postgres import require_test_database_url, sqlalchemy_url


@pytest.fixture(scope="module")
def engine():
    database_url = require_test_database_url()
    backend_root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(backend_root / "alembic.ini"), "upgrade", "head"],
        cwd=backend_root, env=os.environ | {"DATABASE_URL": database_url},
        check=True, timeout=60,
    )
    value = sa.create_engine(sqlalchemy_url(database_url))
    yield value
    value.dispose()


def _seed_run(engine: sa.Engine) -> tuple[UUID, UUID]:
    workspace_id, invoice_id, asset_id, intent_id, run_id = (uuid4() for _ in range(5))
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": workspace_id, "slug": f"output-{workspace_id}"})
        connection.execute(sa.text("INSERT INTO invoice (id, workspace_id) VALUES (:id, :workspace_id)"), {"id": invoice_id, "workspace_id": workspace_id})
        connection.execute(sa.text("INSERT INTO document_asset (id, invoice_id, media_type, byte_size, sha256, storage_key, retention_state, validation_metadata) VALUES (:id, :invoice_id, 'application/pdf', 10, :hash, :key, 'retained', '{}'::jsonb)"), {"id": asset_id, "invoice_id": invoice_id, "hash": "a" * 64, "key": uuid4()})
        connection.execute(sa.text("INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (:id, :invoice_id, 'initial')"), {"id": intent_id, "invoice_id": invoice_id})
        connection.execute(sa.text("INSERT INTO processing_run (id, invoice_id, processing_intent_id) VALUES (:id, :invoice_id, :intent_id)"), {"id": run_id, "invoice_id": invoice_id, "intent_id": intent_id})
    return run_id, invoice_id


class _NeverExtract:
    calls = 0

    async def extract(self, _request):
        self.calls += 1
        raise AssertionError("invalid converted content reached the provider")


def _assert_durable_failure(engine: sa.Engine, run_id: UUID, invoice_id: UUID, category: str) -> None:
    with engine.connect() as connection:
        run = connection.execute(sa.text("SELECT state, current_attempt_token, lease_expires_at, next_attempt_at, finished_at FROM processing_run WHERE id = :id"), {"id": run_id}).one()
        assert run[:4] == ("failed_permanent", None, None, None)
        assert run.finished_at is not None
        attempt = connection.execute(sa.text("SELECT id, state FROM processing_attempt WHERE processing_run_id = :id"), {"id": run_id}).one()
        assert attempt.state == "failed_permanent"
        audit = connection.execute(sa.text(
            "SELECT run_id, safe_detail FROM audit_event WHERE invoice_id = :id AND action = 'processing.failure'"
        ), {"id": invoice_id}).one()
        assert audit.run_id == run_id
        assert audit.safe_detail == {"attempt_id": str(attempt.id), "failure_category": category, "retryable": False}
        assert connection.execute(sa.text("SELECT count(*) FROM extraction_revision WHERE invoice_id = :id"), {"id": invoice_id}).scalar_one() == 0


@pytest.mark.parametrize(
    ("conversion", "category"),
    [
        pytest.param(ConvertedDocument(""), "CONVERSION_FAILED", id="empty"),
        pytest.param(ConvertedDocument("x" * (MAX_DOCUMENT_TEXT + 1)), "CONVERSION_RESOURCE_LIMIT", id="oversize"),
        pytest.param(ConvertedDocument("a\x00b"), "CONVERSION_FAILED", id="nul"),
        pytest.param(ConvertedDocument([]), "CONVERSION_FAILED", id="wrong-markdown-type"),
        pytest.param([], "CONVERSION_FAILED", id="wrong-outcome-type"),
    ],
)
def test_invalid_converter_outputs_persist_failure_without_provider(engine, conversion, category) -> None:
    run_id, invoice_id = _seed_run(engine)
    provider = _NeverExtract()
    pipeline = ProcessingPipeline(engine, convert=lambda *_: conversion, extractor=provider)
    assert pipeline.process(run_id).disposition == "failed_permanent"
    assert pipeline.process(run_id).disposition == "not_due"
    assert provider.calls == 0
    _assert_durable_failure(engine, run_id, invoice_id, category)


def test_missing_retained_source_persists_failure_without_conversion_or_provider(engine) -> None:
    run_id, invoice_id = _seed_run(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE document_asset SET retention_state = 'deleted' WHERE invoice_id = :invoice_id"),
            {"invoice_id": invoice_id},
        )

    conversion_calls = 0

    def convert(*_args):
        nonlocal conversion_calls
        conversion_calls += 1
        raise AssertionError("missing retained source reached the converter")

    provider = _NeverExtract()
    pipeline = ProcessingPipeline(engine, convert=convert, extractor=provider)

    assert pipeline.process(run_id).disposition == "failed_permanent"
    assert provider.calls == 0
    assert conversion_calls == 0
    _assert_durable_failure(engine, run_id, invoice_id, "SOURCE_NOT_RETAINED")


def test_assembled_worker_rejects_unlisted_bytes_and_processes_the_next_fixture(engine) -> None:
    invalid_run, invalid_invoice = _seed_run(engine)
    valid_run, valid_invoice = _seed_run(engine)
    sample = (Path(__file__).resolve().parents[1] / "fixtures/invoices/safe.pdf").read_bytes()
    with engine.connect() as connection:
        storage_keys = dict(connection.execute(sa.text(
            "SELECT invoice_id, storage_key FROM document_asset WHERE invoice_id IN (:invalid, :valid)"
        ), {"invalid": invalid_invoice, "valid": valid_invoice}).all())

    class Samples:
        def open_read(self, key):
            if key == storage_keys[invalid_invoice]:
                return BytesIO(sample + b" ")
            assert key == storage_keys[valid_invoice]
            return BytesIO(sample)

    class RecordingExtractor(DemoExtractor):
        def __init__(self):
            self.converted = []

        async def extract(self, request):
            self.converted.append(request.document.text)
            return await super().extract(request)

    extractor = RecordingExtractor()
    with open_processing_pipeline(engine.url, Samples(), extractor) as pipeline:
        assert pipeline.process(invalid_run).disposition == "failed_permanent"
        assert extractor.converted == []
        assert pipeline.process(valid_run).disposition == "published"
        assert extractor.converted == ["safe"]
    _assert_durable_failure(engine, invalid_run, invalid_invoice, "DEMO_SAMPLE_REQUIRED")
