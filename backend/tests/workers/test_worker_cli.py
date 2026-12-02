"""CLI subprocess smoke on isolated PostgreSQL; no real providers or jobs."""
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from isolated_postgres import require_test_database_url, sqlalchemy_url

URL = require_test_database_url()
BACKEND = Path(__file__).resolve().parents[2]


def test_explicit_mode_required():
    result = subprocess.run([sys.executable,'-m','app.cli.worker'],cwd=BACKEND,env=os.environ.copy(),capture_output=True,text=True,timeout=15)
    assert result.returncode != 0
    assert '--mode' in result.stderr


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGINT])
def test_linux_process_records_and_retires_own_heartbeat(tmp_path, sig):
    if sys.platform!='linux':
        pytest.skip('requires Linux process signals')
    env=os.environ|{'DATABASE_URL':URL,'INVOICEFLOW_DATABASE_URL':URL,'INVOICEFLOW_DOCUMENT_STORE_ROOT':str(tmp_path/'store')}
    subprocess.run([sys.executable,'-m','alembic','-c',str(BACKEND/'alembic.ini'),'upgrade','head'],cwd=BACKEND,env=env,check=True,timeout=60)
    engine=sa.create_engine(sqlalchemy_url(URL))
    with engine.begin() as c: c.execute(sa.text('DELETE FROM worker_heartbeat'))
    process=subprocess.Popen([sys.executable,'-m','app.cli.worker','--mode','demo'],cwd=BACKEND,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=monotonic()+12
        ids=[]
        while monotonic()<deadline:
            if process.poll() is not None:
                pytest.fail(f'worker exited early: {process.stderr.read()}')
            with engine.connect() as c:
                ids=c.execute(sa.text("SELECT worker_id FROM worker_heartbeat WHERE worker_role='processing'")).scalars().all()
            if ids: break
            sleep(.05)
        assert len(ids)==1
        process.send_signal(sig)
        assert process.wait(timeout=12)==0
        with engine.connect() as c:
            assert c.scalar(sa.text('SELECT count(*) FROM worker_heartbeat WHERE worker_id=:id'),{'id':ids[0]})==0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        process.communicate(timeout=5)
        engine.dispose()

def test_two_processes_retire_only_own_worker(tmp_path):
    if sys.platform!='linux':
        pytest.skip('requires Linux process signals')
    env=os.environ|{'DATABASE_URL':URL,'INVOICEFLOW_DATABASE_URL':URL,'INVOICEFLOW_DOCUMENT_STORE_ROOT':str(tmp_path/'store')}
    subprocess.run([sys.executable,'-m','alembic','-c',str(BACKEND/'alembic.ini'),'upgrade','head'],cwd=BACKEND,env=env,check=True,timeout=60)
    engine=sa.create_engine(sqlalchemy_url(URL))
    with engine.begin() as c: c.execute(sa.text('DELETE FROM worker_heartbeat'))
    processes=[]
    def start():
        process=subprocess.Popen([sys.executable,'-m','app.cli.worker','--mode','demo'],cwd=BACKEND,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        processes.append(process)
        return process
    def identities(expected):
        deadline=monotonic()+12
        while monotonic()<deadline:
            with engine.connect() as c:
                ids=set(c.execute(sa.text("SELECT worker_id FROM worker_heartbeat WHERE worker_role='processing'")).scalars())
            if len(ids)==expected: return ids
            if any(process.poll() is not None for process in processes): break
            sleep(.05)
        pytest.fail(f'expected {expected} worker heartbeats')
    try:
        first=start()
        first_ids=identities(1)
        second=start()
        both=identities(2)
        first.send_signal(signal.SIGTERM)
        assert first.wait(timeout=12)==0
        assert identities(1)==both-first_ids
        assert second.poll() is None
        second.send_signal(signal.SIGTERM)
        assert second.wait(timeout=12)==0
        assert identities(0)==set()
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            process.communicate(timeout=5)
        engine.dispose()

def test_real_cli_dispatches_and_consumes_synthetic_missing_asset(tmp_path):
    if sys.platform!='linux':
        pytest.skip('requires Linux process signals')
    from app.persistence.models.core import workspace, invoice
    from app.persistence.models.processing import processing_intent, processing_run
    env=os.environ|{'DATABASE_URL':URL,'INVOICEFLOW_DATABASE_URL':URL,'INVOICEFLOW_DOCUMENT_STORE_ROOT':str(tmp_path/'store')}
    subprocess.run([sys.executable,'-m','alembic','-c',str(BACKEND/'alembic.ini'),'upgrade','head'],cwd=BACKEND,env=env,check=True,timeout=60)
    engine=sa.create_engine(sqlalchemy_url(URL))
    w,i,intent,run=(uuid4() for _ in range(4))
    with engine.begin() as c:
        c.execute(sa.insert(workspace).values(id=w,slug=str(w)))
        c.execute(sa.insert(invoice).values(id=i,workspace_id=w))
        c.execute(sa.insert(processing_intent).values(id=intent,invoice_id=i,intent_kind='initial'))
        c.execute(sa.insert(processing_run).values(id=run,invoice_id=i,processing_intent_id=intent))
    process=subprocess.Popen([sys.executable,'-m','app.cli.worker','--mode','demo'],cwd=BACKEND,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=monotonic()+15
        state=None
        while monotonic()<deadline:
            if process.poll() is not None:
                pytest.fail(f'worker exited early: {process.stderr.read()}')
            with engine.connect() as c:
                state=c.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'),{'id':run})
            if state=='failed_permanent': break
            sleep(.05)
        assert state=='failed_permanent'
        with engine.connect() as c:
            assert c.scalar(sa.text("SELECT count(*) FROM queue_publication WHERE processing_intent_id=:id AND state='published'"),{'id':intent})==1
            assert c.scalar(sa.text("SELECT safe_detail->>'failure_category' FROM audit_event WHERE invoice_id=:id AND action='processing.failure'"),{'id':i})=='SOURCE_NOT_RETAINED'
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=12)==0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        process.communicate(timeout=5)
        engine.dispose()

@pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux shared volume and process signals")
def test_real_cli_recovers_abandoned_uploads_and_preserves_registered_bytes(tmp_path):
    from app.documents.local_volume import LocalVolume
    from app.persistence.models.core import document_asset, invoice, operator_account, workspace
    from app.persistence.repositories import csv_snapshots

    root = tmp_path / "store"
    env = os.environ | {
        "DATABASE_URL": URL, "INVOICEFLOW_DATABASE_URL": URL,
        "INVOICEFLOW_DOCUMENT_STORE_ROOT": str(root),
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND, env=env, check=True, timeout=60,
    )
    ts = datetime.now(UTC)
    workspace_id, actor_id, invoice_id, source_key, csv_key = (uuid4() for _ in range(5))
    engine = sa.create_engine(sqlalchemy_url(URL))
    try:
        with engine.begin() as connection:
            connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
            connection.execute(sa.insert(operator_account).values(
                id=actor_id, workspace_id=workspace_id, login_name=str(actor_id), password_hash="test",
            ))
            connection.execute(sa.insert(invoice).values(id=invoice_id, workspace_id=workspace_id))
            connection.execute(sa.insert(document_asset).values(
                id=uuid4(), invoice_id=invoice_id, storage_key=source_key,
                media_type="application/pdf", byte_size=9, sha256="a" * 64,
                retention_state="retained", validation_metadata={},
            ))
            snapshot_id = uuid4()
            csv_snapshots.freeze_snapshot(
                connection, snapshot_id=snapshot_id, workspace_id=workspace_id, actor_id=actor_id,
                selection_at=ts, expires_at=ts + timedelta(minutes=15), selected=[],
            )
            csv_snapshots.register_artifact(connection, snapshot_id, csv_key, "a" * 64, 9, ts)
    finally:
        engine.dispose()

    store = LocalVolume(root)
    assets = root / "assets"
    old = (ts - timedelta(hours=25)).timestamp()
    retained = (assets / str(source_key), assets / str(csv_key), store.temporary_path(csv_key))
    old_final = assets / str(UUID(int=1))
    fresh_final = assets / str(uuid4())
    for path in (*retained, old_final, fresh_final):
        path.write_bytes(b"synthetic")
        if path != fresh_final:
            os.utime(path, (old, old))

    staged_id = UUID("ff000000-0000-4000-8000-000000000001")
    staged = store.temporary_path(staged_id)
    stage_writer = subprocess.Popen(
        [sys.executable, "-c", """
import sys
from pathlib import Path
from time import sleep
from uuid import UUID
from app.documents.local_volume import LocalVolume
volume = LocalVolume(Path(sys.argv[1]))
asset_id = UUID(sys.argv[2])
with volume.protect_upload(asset_id):
    volume.temporary_path(asset_id).write_bytes(b"interrupted upload")
    sleep(120)
""", str(root), str(staged_id)],
        cwd=BACKEND, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )

    def wait_for(predicate, process):
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail(f"process exited early: {process.stderr.read()}")
            if predicate():
                return
            sleep(0.05)
        pytest.fail("timed out waiting for expected filesystem state")

    def run_worker_until_removed(path):
        with subprocess.Popen(
            [sys.executable, "-m", "app.cli.worker", "--mode", "demo"],
            cwd=BACKEND, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                wait_for(lambda: not path.exists(), worker)
            finally:
                if worker.poll() is None:
                    worker.terminate()
                try:
                    _, stderr = worker.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.communicate()
                    raise
            assert worker.returncode == 0, stderr

    try:
        wait_for(staged.exists, stage_writer)
        os.utime(staged, (old, old))
        run_worker_until_removed(old_final)
        assert staged.read_bytes() == b"interrupted upload"
    finally:
        if stage_writer.poll() is None:
            stage_writer.kill()
        stage_writer.communicate(timeout=15)

    run_worker_until_removed(staged)
    assert not old_final.exists()
    assert all(path.read_bytes() == b"synthetic" for path in (*retained, fresh_final))
