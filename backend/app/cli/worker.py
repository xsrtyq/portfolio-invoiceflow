"""Entry point for the PostgreSQL processing worker."""
from __future__ import annotations

import argparse
import signal
from contextlib import ExitStack
from pathlib import Path
from threading import Event

import sqlalchemy as sa
from huey import PostgresHuey

from app.core.config import ConfigurationError, load_settings
from app.documents.local_volume import LocalVolume
from app.integrations.sheets.base import SheetsReader
from app.integrations.sheets.mock import MockSheetsAdapter, MockSheetsWriteFault
from app.persistence.repositories.effect_reconciliation import ReconciliationGrant
from app.persistence.repositories.sheets_verification import CredentialedVerificationResult, VerificationGrant
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture, failure_fixture
from app.providers.extraction.schema import ExtractionFailure, ExtractionFailureCategory, ExtractionInput, ExtractionSuccess
from app.workers.artifact_cleanup import ArtifactMaintenance
from app.workers.deletion_task import process_due_deletions
from app.workers.effect_dispatcher import EFFECT_QUEUE_NAME
from app.workers.effect_reconciliation_task import run_due_reconciliations
from app.workers.processing_task import open_processing_pipeline
from app.workers.runtime import WorkerRuntime
from app.workers.sheets_verification_task import process_due_sheets_verifications

_CONTAINER_READY_FILE = Path("/run/invoiceflow/ready")


class DemoExtractor:
    """Use fixture identities emitted by the synthetic converter."""

    async def extract(self, request: ExtractionInput) -> ExtractionSuccess | ExtractionFailure:
        kind = request.document.text
        if kind not in {"safe", "uncertain", "duplicate"}:
            return failure_fixture(ExtractionFailureCategory.CONTENT_REJECTED)
        # The duplicate deliberately repeats the safe invoice's business key.
        fixture = FakeFixture.UNCERTAIN if kind == "uncertain" else FakeFixture.SAFE
        return await DeterministicExtractionFake(fixture).extract(request)


class _ReadinessFile(Event):
    """Publish the runtime readiness signal on the container's private tmpfs."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path

    def set(self) -> None:
        self._path.touch(mode=0o600, exist_ok=True)
        super().set()

    def clear(self) -> None:
        super().clear()
        self._path.unlink(missing_ok=True)


def _unavailable_sheets_verifier(_grant: VerificationGrant) -> CredentialedVerificationResult:
    return CredentialedVerificationResult(failure_category="AUTHENTICATION")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the InvoiceFlow processing worker.")
    parser.add_argument("--mode", required=True, choices=("demo",))
    parser.add_argument("--publish-readiness", action="store_true", help="publish readiness to the private runtime directory")
    arguments = parser.parse_args()
    try:
        settings = load_settings()
    except ConfigurationError as error:
        parser.error(str(error))

    extractor = DemoExtractor()
    sheets = MockSheetsAdapter()
    sheets.queue_write_fault(MockSheetsWriteFault.COMMITTED_TIMEOUT)

    def reader_for(grant: ReconciliationGrant) -> SheetsReader | None:
        return sheets if grant.mode == "mock" else None

    stop = Event()
    ready = _ReadinessFile(_CONTAINER_READY_FILE) if arguments.publish_readiness else Event()
    previous = {}

    def request_stop(_signum, _frame) -> None:
        stop.set()

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, request_stop)
        with ExitStack() as resources:
            store = LocalVolume(settings.document_store_root)
            engine = sa.create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
            resources.callback(engine.dispose)
            dsn = settings.database_url.replace('postgresql+psycopg://', 'postgresql://', 1)
            huey = PostgresHuey('invoiceflow-processing', dsn=dsn, blocking=False, results=False, immediate=False)
            effect_huey = PostgresHuey(EFFECT_QUEUE_NAME, dsn=dsn, blocking=False, results=False, immediate=False)
            pipeline = resources.enter_context(open_processing_pipeline(settings.database_url, store, extractor))

            def cleanup_deletions():
                process_due_deletions(engine, store, batch_size=settings.dispatcher_batch_size)

            def recover_effects():
                return run_due_reconciliations(
                    engine, reader_for, batch_size=settings.dispatcher_batch_size, mode="mock",
                )

            def verify_sheets():
                process_due_sheets_verifications(
                    engine, verifier=_unavailable_sheets_verifier, deterministic_fault_checks=None, batch_size=1,
                )

            worker = WorkerRuntime(engine, huey, pipeline,
                scan_seconds=settings.dispatcher_scan_seconds,
                heartbeat_seconds=settings.processing_heartbeat_seconds,
                batch_size=settings.dispatcher_batch_size,
                unclaimed_republish_seconds=settings.unclaimed_republish_seconds,
                artifact_cleanup=ArtifactMaintenance(
                    engine, store, batch_size=settings.dispatcher_batch_size,
                ),
                deletion_cleanup=cleanup_deletions,
                effect_huey=effect_huey,
                effect_writer=sheets,
                effect_mode="mock",
                effect_recovery=recover_effects,
                sheets_verification=verify_sheets,
            )
            worker.run(stop, ready=ready)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == '__main__':
    main()
