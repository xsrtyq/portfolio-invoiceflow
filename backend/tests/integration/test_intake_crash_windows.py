from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
import io
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.application.intake import IntakeError, InvoiceIntakeService
from app.core.config import Settings
from app.documents.limits import UploadAdmission
from app.documents.local_volume import LocalVolume
from app.persistence.uow import UnitOfWork
from app.security.sessions import SessionProjection
from app.workers import artifact_cleanup
from app.workers.dispatcher import ProcessingDelivery, PublicationReservation
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()
SQLALCHEMY_URL = sqlalchemy_url(DATABASE_URL)


def _pdf() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000061 00000 n \n0000000118 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n187\n%%EOF\n"
    )


def _run_alembic(*arguments: str) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), *arguments], cwd=BACKEND_ROOT, env=environment, check=True, timeout=60)


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    _run_alembic("upgrade", "head")


@pytest.fixture
def engine(migrated_database: None) -> Engine:
    database_engine = sa.create_engine(SQLALCHEMY_URL, pool_pre_ping=True)
    try:
        yield database_engine
    finally:
        database_engine.dispose()


@pytest.fixture(autouse=True)
def clean_authority(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE command_receipt, audit_event, queue_publication, processing_attempt, processing_run, processing_intent, document_asset, extraction_revision, session, invoice, operator_account, workspace CASCADE")


def _session(engine: Engine) -> SessionProjection:
    workspace_id = uuid4()
    operator_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": workspace_id, "slug": str(workspace_id)})
        connection.execute(sa.text("INSERT INTO operator_account (id, workspace_id, login_name, password_hash) VALUES (:id, :workspace_id, :login_name, 'test')"), {"id": operator_id, "workspace_id": workspace_id, "login_name": str(operator_id)})
    return SessionProjection(operator_id=operator_id, display_name="operator", csrf_token="", idle_expires_at=None, absolute_expires_at=None)  # type: ignore[arg-type]


def _service(engine: Engine, root: Path, **kwargs: object) -> InvoiceIntakeService:
    kwargs.setdefault("unclaimed_republish_seconds", Settings().unclaimed_republish_seconds)
    return InvoiceIntakeService(engine, LocalVolume(root, directory_sync=lambda _: None), UploadAdmission(10), **kwargs)


class _FailBeforeCommit(UnitOfWork):
    def commit(self) -> None:
        raise RuntimeError("injected before commit")


class _CommitAckLost(UnitOfWork):
    def commit(self) -> None:
        super().commit()
        raise RuntimeError("injected after commit")


class _FailingDelivery(ProcessingDelivery):
    def publish(self, _reservation: PublicationReservation) -> None:
        raise RuntimeError("queue unavailable")


def test_database_failure_after_finalize_leaves_only_reference_checked_orphan(engine: Engine, tmp_path: Path) -> None:
    session = _session(engine)
    service = _service(engine, tmp_path, unit_of_work_factory=_FailBeforeCommit)

    with pytest.raises(IntakeError, match="DATABASE_UNAVAILABLE"):
        service.accept(session=session, idempotency_key=str(uuid4()), source=io.BytesIO(_pdf()), declared_media_type="application/pdf")

    asset_files = tuple((tmp_path / "assets").iterdir())
    assert len(asset_files) == 1
    with engine.connect() as connection:
        for table in ("invoice", "document_asset", "processing_intent", "processing_run", "command_receipt"):
            assert connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    assert artifact_cleanup.cleanup_upload_orphans(engine, store) == 0
    _age_file(asset_files[0])
    assert artifact_cleanup.cleanup_upload_orphans(engine, store) == 1
    assert not asset_files[0].exists()
    assert artifact_cleanup.cleanup_upload_orphans(engine, store) == 0


def _age_file(path: Path) -> None:
    timestamp = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(path, (timestamp, timestamp))


@pytest.mark.parametrize("stage", ["streaming", "finalized"])
def test_orphan_scan_preserves_old_bytes_of_a_live_upload(engine, tmp_path, stage):
    reached_window = Event()
    resume = Event()

    def pause():
        reached_window.set()
        assert resume.wait(15)

    class PausedSource(io.BytesIO):
        def read(self, size=-1):
            if stage == "streaming" and not reached_window.is_set():
                pause()
            return super().read(size)

    class PausedCommit(UnitOfWork):
        def commit(self):
            if stage == "finalized":
                pause()
            super().commit()

    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    session = _session(engine)
    service = _service(engine, tmp_path, unit_of_work_factory=PausedCommit)
    with ThreadPoolExecutor(max_workers=1) as executor:
        upload = executor.submit(
            service.accept, session=session, idempotency_key=str(uuid4()),
            source=PausedSource(_pdf()), declared_media_type="application/pdf",
        )
        try:
            assert reached_window.wait(15)
            (path,) = (tmp_path / ("temporary" if stage == "streaming" else "assets")).iterdir()
            _age_file(path)
            assert artifact_cleanup.cleanup_upload_orphans(engine, store) == 0
            assert path.exists()
        finally:
            resume.set()
        accepted = upload.result(timeout=15)

    (retained,) = (tmp_path / "assets").iterdir()
    _age_file(retained)
    assert artifact_cleanup.cleanup_upload_orphans(engine, store) == 0
    assert retained.read_bytes() == _pdf()
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT invoice_id FROM document_asset")) == accepted.invoice_id


@pytest.mark.parametrize("disposition", ["commit", "rollback"])
def test_orphan_scan_fences_acceptance_after_upload_lock_is_released(engine, tmp_path, disposition):
    session = _session(engine)
    scan_store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    unrelated = scan_store.temporary_path(UUID(int=1))
    unrelated.write_bytes(b"unrelated orphan")
    _age_file(unrelated)
    scans = []

    # A blocking lock regression fails promptly while the writer is paused.
    scan_engine = sa.create_engine(SQLALCHEMY_URL, connect_args={"options": "-c lock_timeout=2s"})
    try:
        with ExitStack() as volume_lock:
            class InterruptedVolume(LocalVolume):
                @contextmanager
                def protect_upload(self, asset_id):
                    volume_lock.enter_context(super().protect_upload(asset_id))
                    yield

            class CommitWindow(UnitOfWork):
                def commit(self):
                    (source,) = (tmp_path / "assets").iterdir()
                    _age_file(source)
                    # Model process exit releasing the file lock while PostgreSQL
                    # still owns the real, uncommitted acceptance transaction.
                    volume_lock.close()
                    removed = artifact_cleanup.cleanup_upload_orphans(scan_engine, scan_store)
                    scans.append((removed, source.exists(), unrelated.exists()))
                    if disposition == "rollback":
                        raise RuntimeError("injected acceptance rollback")

                    def commit_after_snapshot(_conn, _cursor, statement, *_args):
                        if "UNION ALL" in statement:
                            super(CommitWindow, self).commit()

                    # Start the next scan before commit. Its bulk registry snapshot
                    # misses the source, so only the per-file check can retain it.
                    sa.event.listen(scan_engine, "after_cursor_execute", commit_after_snapshot)
                    try:
                        removed = artifact_cleanup.cleanup_upload_orphans(scan_engine, scan_store)
                        scans.append((removed, source.exists(), unrelated.exists()))
                    finally:
                        sa.event.remove(scan_engine, "after_cursor_execute", commit_after_snapshot)

            service = InvoiceIntakeService(
                engine, InterruptedVolume(tmp_path, directory_sync=lambda _: None),
                UploadAdmission(10),
                unclaimed_republish_seconds=Settings().unclaimed_republish_seconds,
                unit_of_work_factory=CommitWindow,
            )

            def upload():
                return service.accept(
                    session=session, idempotency_key=str(uuid4()),
                    source=io.BytesIO(_pdf()), declared_media_type="application/pdf",
                )

            if disposition == "commit":
                accepted = upload()
            else:
                with pytest.raises(IntakeError, match="DATABASE_UNAVAILABLE"):
                    upload()

        assert scans[0] == (1, True, False)
        if disposition == "commit":
            assert scans[1] == (0, True, False)
            (source,) = (tmp_path / "assets").iterdir()
            assert source.read_bytes() == _pdf()
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT invoice_id FROM document_asset")) == accepted.invoice_id
        else:
            assert artifact_cleanup.cleanup_upload_orphans(scan_engine, scan_store) == 1
            assert not tuple((tmp_path / "assets").iterdir())
    finally:
        scan_engine.dispose()


@pytest.mark.parametrize("phase", ["snapshot", "transaction_fence", "locked_reference"])
def test_orphan_scan_preserves_bytes_when_registry_cannot_be_read(engine, tmp_path, phase):
    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    staging = store.temporary_path(uuid4())
    staging.write_bytes(b"interrupted upload")
    _age_file(staging)
    final = tmp_path / "assets" / str(uuid4())
    final.write_bytes(b"uncommitted asset")
    _age_file(final)

    def fail_registry_lookup(_conn, _cursor, statement, *_args):
        if "pg_try_advisory_xact_lock" in statement:
            observed_phase = "transaction_fence"
        elif "csv_protected_artifact" in statement:
            observed_phase = "snapshot" if "UNION ALL" in statement else "locked_reference"
        else:
            return
        if observed_phase == phase:
            raise sa.exc.OperationalError(statement, None, RuntimeError("injected read failure"))

    sa.event.listen(engine, "before_cursor_execute", fail_registry_lookup)
    try:
        with pytest.raises(sa.exc.OperationalError):
            artifact_cleanup.cleanup_upload_orphans(engine, store)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_registry_lookup)
    assert final.exists() and staging.exists()


def test_commit_ack_loss_recovers_the_committed_identity(engine: Engine, tmp_path: Path) -> None:
    session = _session(engine)
    key = str(uuid4())
    accepted = _service(engine, tmp_path, unit_of_work_factory=_CommitAckLost).accept(
        session=session, idempotency_key=key, source=io.BytesIO(_pdf()), declared_media_type="application/pdf"
    )
    replay = _service(engine, tmp_path).accept(
        session=session, idempotency_key=key, source=io.BytesIO(_pdf()), declared_media_type="application/pdf"
    )

    assert replay == accepted
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM processing_run")).scalar_one() == 1


def test_concurrent_same_key_creates_one_invoice_and_leaves_loser_orphan(engine: Engine, tmp_path: Path) -> None:
    session = _session(engine)
    service = _service(engine, tmp_path)
    key = str(uuid4())

    def upload() -> object:
        return service.accept(session=session, idempotency_key=key, source=io.BytesIO(_pdf()), declared_media_type="application/pdf")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = (future.result(timeout=15) for future in (executor.submit(upload), executor.submit(upload)))

    assert first == second
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM document_asset")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM processing_intent WHERE intent_kind = 'initial'")).scalar_one() == 1
    assert len(tuple((tmp_path / "assets").iterdir())) == 2


def test_publish_failure_follows_commit_and_never_hides_pending_work(engine: Engine, tmp_path: Path) -> None:
    session = _session(engine)
    accepted = _service(engine, tmp_path, delivery=_FailingDelivery()).accept(
        session=session, idempotency_key=str(uuid4()), source=io.BytesIO(_pdf()), declared_media_type="application/pdf"
    )

    assert accepted.invoice_id
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT state FROM processing_run")).scalar_one() == "pending"
        assert connection.execute(sa.text("SELECT state FROM queue_publication")).scalar_one() == "failed"


class _RecordingDelivery(ProcessingDelivery):
    def __init__(self) -> None:
        self.published: list[PublicationReservation] = []

    def publish(self, reservation: PublicationReservation) -> None:
        self.published.append(reservation)


@pytest.mark.parametrize(
    ("configured_seconds", "wake_ups"),
    [(10, 2), (Settings.UNCLAIMED_REPUBLISH_SECONDS, 1)],
)
def test_post_commit_publish_republishes_unclaimed_work_after_the_configured_interval(
    engine: Engine, tmp_path: Path, configured_seconds: int, wake_ups: int,
) -> None:
    interval = Settings(unclaimed_republish_seconds=configured_seconds).unclaimed_republish_seconds
    unclaimed_for = timedelta(seconds=20)
    assert timedelta(seconds=10) < unclaimed_for < timedelta(seconds=Settings.UNCLAIMED_REPUBLISH_SECONDS)
    session = _session(engine)
    key = str(uuid4())
    delivery = _RecordingDelivery()
    service = _service(engine, tmp_path, delivery=delivery, unclaimed_republish_seconds=interval)
    accepted = service.accept(
        session=session, idempotency_key=key, source=io.BytesIO(_pdf()), declared_media_type="application/pdf"
    )
    assert [item.processing_intent_id for item in delivery.published] == [accepted.processing_intent_id]
    # The wake-up was lost before any claim: the run has been unclaimed since.
    published_at = datetime.now(UTC) - unclaimed_for
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE processing_run SET created_at = :at, updated_at = :at"), {"at": published_at})
        connection.execute(
            sa.text("UPDATE queue_publication SET created_at = :at, published_at = :at, completed_at = :at"),
            {"at": published_at},
        )

    # A replay of the accepted command runs the same post-commit scan.
    replay = service.accept(
        session=session, idempotency_key=key, source=io.BytesIO(_pdf()), declared_media_type="application/pdf"
    )

    assert replay == accepted
    assert [item.processing_intent_id for item in delivery.published] == [accepted.processing_intent_id] * wake_ups
    assert len({item.publication_token for item in delivery.published}) == wake_ups
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT state FROM processing_run")).scalar_one() == "pending"
        assert connection.execute(sa.text("SELECT count(*) FROM queue_publication")).scalar_one() == wake_ups


def test_intake_cannot_be_built_without_a_positive_republish_interval(engine: Engine, tmp_path: Path) -> None:
    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    with pytest.raises(TypeError, match="unclaimed_republish_seconds"):
        InvoiceIntakeService(engine, store, UploadAdmission(10))
    # The post-commit publish is best effort and would swallow a scan that rejects its interval.
    with pytest.raises(ValueError, match="unclaimed_republish_seconds"):
        InvoiceIntakeService(engine, store, UploadAdmission(10), unclaimed_republish_seconds=0)
