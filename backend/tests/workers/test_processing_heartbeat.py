"""Owned attempt heartbeat from the assembled processing pipeline."""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture
from app.workers.processing_task import open_processing_pipeline
from isolated_postgres import require_test_database_url, sqlalchemy_url

DATABASE_URL = require_test_database_url()
ENGINE = sa.create_engine(sqlalchemy_url(DATABASE_URL))
BACKEND_ROOT = Path(__file__).resolve().parents[2]
SAFE_PDF = (BACKEND_ROOT / "tests" / "fixtures" / "invoices" / "safe.pdf").read_bytes()


@pytest.fixture(scope='module', autouse=True)
def migrated_database():
    env = os.environ.copy()
    env['DATABASE_URL'] = DATABASE_URL
    subprocess.run([sys.executable, '-m', 'alembic', '-c', str(BACKEND_ROOT / 'alembic.ini'), 'upgrade', 'head'], cwd=BACKEND_ROOT, env=env, check=True, timeout=60)


@pytest.fixture(autouse=True)
def isolate_runs(migrated_database):
    with ENGINE.begin() as connection:
        connection.exec_driver_sql('TRUNCATE workspace CASCADE')


class Store:
    def __init__(self, storage_key: UUID) -> None:
        self.storage_key = storage_key

    def open_read(self, storage_key: UUID) -> io.BytesIO:
        assert storage_key == self.storage_key
        return io.BytesIO(SAFE_PDF)


class HeldStore(Store):
    """Hold the real fixture conversion open until the heartbeat is observed."""

    def __init__(self, storage_key: UUID) -> None:
        super().__init__(storage_key)
        self.entered = Event()
        self.resume = Event()

    def open_read(self, storage_key: UUID) -> io.BytesIO:
        self.entered.set()
        assert self.resume.wait(8), "test did not release the fixture read"
        return super().open_read(storage_key)


class Provider:
    async def extract(self, request):
        return await DeterministicExtractionFake(FakeFixture.SAFE).extract(request)


def seed():
    ids = {name: uuid4() for name in ('workspace','invoice','asset','intent','run','storage_key')}
    with ENGINE.begin() as c:
        c.execute(sa.text('INSERT INTO workspace (id,slug) VALUES (:id,:slug)'), {'id':ids['workspace'], 'slug':f"heartbeat-{ids['workspace']}"})
        c.execute(sa.text('INSERT INTO invoice (id,workspace_id) VALUES (:invoice,:workspace)'), ids)
        c.execute(sa.text("""
            INSERT INTO document_asset
                (id, invoice_id, media_type, byte_size, sha256, storage_key, retention_state, validation_metadata)
            VALUES (:asset, :invoice, 'application/pdf', :size, :hash, :storage_key, 'retained', '{}'::jsonb)
        """), ids | {'hash': sha256(SAFE_PDF).hexdigest(), 'size': len(SAFE_PDF)})
        c.execute(sa.text("INSERT INTO processing_intent (id,invoice_id,intent_kind) VALUES (:intent,:invoice,'initial')"), ids)
        c.execute(sa.text('INSERT INTO processing_run (id,invoice_id,processing_intent_id) VALUES (:run,:invoice,:intent)'), ids)
    return ids


def wait_row(run):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        with ENGINE.connect() as c:
            row = c.execute(sa.text('SELECT state,current_attempt_token,lease_expires_at,attempt_deadline_at,updated_at FROM processing_run WHERE id=:id'), {'id':run}).mappings().one()
        if row['state'] == 'claimed':
            return row
        sleep(0.01)
    pytest.fail('claim was not committed')


def test_owned_claim_is_heartbeated_during_fixture_conversion_and_stops(monkeypatch: pytest.MonkeyPatch):
    import app.workers.heartbeat as heartbeat_module

    ids = seed()
    store = HeldStore(ids['storage_key'])
    allow_heartbeat = Event()
    real_beat = heartbeat_module.heartbeat_attempt

    def gated_heartbeat(connection, run_id, token):
        assert allow_heartbeat.wait(8), "test did not release the heartbeat"
        return real_beat(connection, run_id, token)

    monkeypatch.setattr(heartbeat_module, 'heartbeat_attempt', gated_heartbeat)
    with open_processing_pipeline(
        sqlalchemy_url(DATABASE_URL), store, Provider(), _heartbeat_interval_seconds=0.2,
    ) as pipeline:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(pipeline.process, ids['run'])
            try:
                assert store.entered.wait(5)
                initial = wait_row(ids['run'])
                assert initial['lease_expires_at'] > initial['attempt_deadline_at']
                allow_heartbeat.set()
                limit = monotonic() + 5
                current = initial
                while monotonic() < limit:
                    current = wait_row(ids['run'])
                    if current['lease_expires_at'] == current['attempt_deadline_at']:
                        break
                    sleep(0.02)
                assert current['current_attempt_token'] == initial['current_attempt_token']
                assert current['lease_expires_at'] == current['attempt_deadline_at']
                assert current['updated_at'] > initial['updated_at']
                assert not future.done()
                assert pipeline.process(ids['run']).disposition == 'not_due'
            finally:
                allow_heartbeat.set()
                store.resume.set()
            assert future.result(timeout=8).disposition == 'published'
    with ENGINE.connect() as c:
        assert c.scalar(sa.text('SELECT count(*) FROM processing_attempt WHERE processing_run_id=:id'), {'id': ids['run']}) == 1

def test_lost_claim_stops_heartbeats_and_cannot_publish(monkeypatch: pytest.MonkeyPatch):
    import app.workers.heartbeat as heartbeat_module
    from app.workers.claims import complete_processing_attempt

    ids = seed()
    store = HeldStore(ids['storage_key'])
    calls = []
    lost = Event()
    real_beat = heartbeat_module.heartbeat_attempt

    def counted(connection, run_id, token, **kwargs):
        result = real_beat(connection, run_id, token, **kwargs)
        calls.append(result)
        if not result:
            lost.set()
        return result

    monkeypatch.setattr(heartbeat_module, 'heartbeat_attempt', counted)
    with open_processing_pipeline(
        sqlalchemy_url(DATABASE_URL), store, Provider(), _heartbeat_interval_seconds=0.1,
    ) as pipeline:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(pipeline.process, ids['run'])
            try:
                assert store.entered.wait(5)
                initial = wait_row(ids['run'])
                with ENGINE.begin() as c:
                    result = complete_processing_attempt(
                        c, ids['run'], initial['current_attempt_token'], outcome='failed_permanent',
                    )
                    assert result.accepted
                assert lost.wait(5)
                assert False in calls
                number = len(calls)
                sleep(0.25)
                assert len(calls) == number
                assert not future.done()
            finally:
                store.resume.set()
            assert future.result(timeout=8).disposition == 'stale'
    with ENGINE.connect() as c:
        assert c.scalar(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id': ids['invoice']}) == 0

def test_attempt_heartbeat_continues_during_provider_wait():
    ids = seed()
    entered = Event()
    resume = Event()

    class SlowProvider(Provider):
        async def extract(self, request):
            entered.set()
            assert await asyncio.to_thread(resume.wait, 8), "test did not release the provider"
            return await super().extract(request)

    with open_processing_pipeline(
        sqlalchemy_url(DATABASE_URL), Store(ids['storage_key']), SlowProvider(), _heartbeat_interval_seconds=0.1,
    ) as pipeline:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(pipeline.process, ids['run'])
            try:
                assert entered.wait(5)
                seen = wait_row(ids['run'])['updated_at']
                deadline = monotonic() + 5
                after = seen
                while monotonic() < deadline:
                    after = wait_row(ids['run'])['updated_at']
                    if after > seen:
                        break
                    sleep(0.02)
                assert after > seen
                assert not future.done()
            finally:
                resume.set()
            assert future.result(timeout=8).disposition == 'published'

def test_original_crash_reaper_boundaries_preserved():
    from datetime import timedelta
    from app.workers.claims import claim_processing_run
    from app.workers.heartbeat import heartbeat_attempt
    from app.workers.recovery import reap_expired_processing_attempts
    first, second = seed(), seed()
    with ENGINE.begin() as c:
        base = c.scalar(sa.text('SELECT clock_timestamp()'))
        first_claim = claim_processing_run(c, first['run'], now=base)
        second_claim = claim_processing_run(c, second['run'], now=base)
        assert first_claim is not None and second_claim is not None
        assert first_claim.lease_expires_at == base + timedelta(seconds=480)
        assert second_claim.lease_expires_at == base + timedelta(seconds=480)
        assert heartbeat_attempt(c, second['run'], second_claim.attempt_token, now=base + timedelta(seconds=15))
        assert c.scalar(sa.text('SELECT lease_expires_at FROM processing_run WHERE id=:id'), {'id':second['run']}) == base + timedelta(seconds=420)
    with ENGINE.begin() as c:
        assert reap_expired_processing_attempts(c, now=base + timedelta(seconds=450)) == 1
        assert c.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':second['run']}) == 'failed_permanent'
        assert c.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':first['run']}) == 'claimed'
    with ENGINE.begin() as c:
        assert reap_expired_processing_attempts(c, now=base + timedelta(seconds=510)) == 1
        assert c.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':first['run']}) == 'failed_permanent'


def test_heartbeat_database_error_stops_loop_without_leaking_detail(monkeypatch: pytest.MonkeyPatch):
    import json
    import logging
    import app.workers.heartbeat as heartbeat_module
    from app.core.logging import configure_logging

    ids = seed()
    store = HeldStore(ids['storage_key'])
    calls, tokens = [], []
    heartbeat_failed = Event()
    marker = 'credential-marker-a74c'

    def failing_heartbeat(connection, run_id, token):
        calls.append(1)
        tokens.append(str(token))
        heartbeat_failed.set()
        raise RuntimeError(marker)

    monkeypatch.setattr(heartbeat_module, 'heartbeat_attempt', failing_heartbeat)
    stream = io.StringIO()
    root = logging.getLogger('invoiceflow')
    old_handlers, old_level, old_propagate = root.handlers[:], root.level, root.propagate
    monkeypatch.setattr(sys, 'stderr', stream)
    configure_logging()
    try:
        with open_processing_pipeline(
            sqlalchemy_url(DATABASE_URL), store, Provider(), _heartbeat_interval_seconds=0.1,
        ) as pipeline:
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(pipeline.process, ids['run'])
                try:
                    assert store.entered.wait(5)
                    assert heartbeat_failed.wait(5)
                    sleep(0.25)
                    assert calls == [1]
                    assert not future.done()
                finally:
                    store.resume.set()
                assert future.result(timeout=8).disposition == 'published'
    finally:
        root.handlers, root.level, root.propagate = old_handlers, old_level, old_propagate
    assert calls == [1]
    output = stream.getvalue()
    assert marker not in output and tokens[0] not in output
    event = json.loads(output)
    assert event['event_name'] == 'attempt_heartbeat_failed'
    assert event['run_id'] == str(ids['run']) and event['attempt_number'] == 1
    assert event['result'] == 'failure' and event['level'] == 'WARNING'

def test_exception_in_provider_joins_heartbeat_and_preserves_failure(monkeypatch: pytest.MonkeyPatch):
    import app.workers.heartbeat as heartbeat_module

    ids = seed()
    calls = []
    provider_entered = Event()
    heartbeat_seen = Event()
    real_beat = heartbeat_module.heartbeat_attempt

    def counted(*args, **kwargs):
        calls.append(1)
        current = real_beat(*args, **kwargs)
        if current and provider_entered.is_set():
            heartbeat_seen.set()
        return current

    monkeypatch.setattr(heartbeat_module, 'heartbeat_attempt', counted)

    class BrokenProvider:
        async def extract(self, request):
            provider_entered.set()
            assert await asyncio.to_thread(heartbeat_seen.wait, 8), "heartbeat did not run during the provider call"
            raise ValueError('controlled provider failure')

    with open_processing_pipeline(
        sqlalchemy_url(DATABASE_URL), Store(ids['storage_key']), BrokenProvider(), _heartbeat_interval_seconds=0.1,
    ) as pipeline:
        with pytest.raises(ValueError, match='controlled provider failure'):
            pipeline.process(ids['run'])
        assert calls
        total = len(calls)
        sleep(0.25)
        assert len(calls) == total

def test_no_heartbeat_started_if_claim_transaction_rolls_back(monkeypatch: pytest.MonkeyPatch):
    import app.workers.processing_task as worker
    ids = seed()
    calls = []
    actual_context = worker.owned_attempt_heartbeat
    def counted(*args, **kwargs):
        calls.append(1)
        return actual_context(*args, **kwargs)
    monkeypatch.setattr(worker, 'owned_attempt_heartbeat', counted)
    real_create_engine = worker.create_engine
    def setup_engine(*args, **kwargs):
        engine = real_create_engine(*args, **kwargs)
        def fail(connection, cursor, statement, parameters, context, executemany):
            if 'SELECT id, media_type FROM document_asset' in statement:
                raise RuntimeError('rollback before claim commit')
        sa.event.listen(engine, 'before_cursor_execute', fail)
        return engine
    monkeypatch.setattr(worker, 'create_engine', setup_engine)
    with open_processing_pipeline(
        sqlalchemy_url(DATABASE_URL), Store(ids['storage_key']), Provider(), _heartbeat_interval_seconds=0.1,
    ) as pipeline:
        with pytest.raises(RuntimeError, match='rollback before claim commit'):
            pipeline.process(ids['run'])
    assert calls == []
    with ENGINE.connect() as c:
        assert c.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':ids['run']}) == 'pending'
        assert c.scalar(sa.text('SELECT count(*) FROM processing_attempt WHERE processing_run_id=:id'), {'id':ids['run']}) == 0
