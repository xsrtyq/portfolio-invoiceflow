"""Real PostgreSQL queue delivery into the fenced processing pipeline."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa
from huey import PostgresHuey

from app.application.process_invoice import ProcessingPipeline
from app.documents.conversion import ConvertedDocument
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture
from app.workers.dispatcher import dispatch_due
from app.workers.huey_app import PostgresHueyDeliveryAdapter, register_processing_consumer
from isolated_postgres import require_test_database_url, sqlalchemy_url

DATABASE_URL = require_test_database_url()
ENGINE = sa.create_engine(sqlalchemy_url(DATABASE_URL))
BACKEND_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope='module', autouse=True)
def migrated_database() -> None:
    environment = os.environ.copy()
    environment['DATABASE_URL'] = DATABASE_URL
    subprocess.run([sys.executable, '-m', 'alembic', '-c', str(BACKEND_ROOT / 'alembic.ini'), 'upgrade', 'head'], cwd=BACKEND_ROOT, env=environment, check=True, timeout=60)


@pytest.fixture(autouse=True)
def clean_authority(migrated_database: None) -> None:
    with ENGINE.begin() as connection:
        connection.exec_driver_sql('TRUNCATE workspace CASCADE')


def seed() -> dict[str, object]:
    ids = {name: uuid4() for name in ('workspace','invoice','asset','intent','run')}
    with ENGINE.begin() as connection:
        connection.execute(sa.text('INSERT INTO workspace (id,slug) VALUES (:id,:slug)'), {'id':ids['workspace'],'slug':f"consumer-{ids['workspace']}"})
        connection.execute(sa.text('INSERT INTO invoice (id,workspace_id) VALUES (:invoice,:workspace)'), ids)
        connection.execute(sa.text("INSERT INTO document_asset (id,invoice_id,media_type,byte_size,sha256,storage_key,retention_state,validation_metadata) VALUES (:asset,:invoice,'application/pdf',10,:hash,:key,'retained','{}'::jsonb)"), ids | {'hash':'a'*64,'key':uuid4()})
        connection.execute(sa.text("INSERT INTO processing_intent (id,invoice_id,intent_kind) VALUES (:intent,:invoice,'initial')"), ids)
        connection.execute(sa.text('INSERT INTO processing_run (id,invoice_id,processing_intent_id) VALUES (:run,:invoice,:intent)'), ids)
    return ids


def test_real_postgres_huey_dispatch_executes_fenced_pipeline_once() -> None:
    ids = seed()
    calls = []
    pipeline = ProcessingPipeline(ENGINE, convert=lambda asset, media: (calls.append((asset, media)), ConvertedDocument('# fixture'))[1], extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    huey = PostgresHuey(f'consumer-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        task = register_processing_consumer(huey, ENGINE, pipeline)
        delivery = PostgresHueyDeliveryAdapter(huey, task)
        reservations = dispatch_due(ENGINE, delivery, unclaimed_republish_seconds=30)
        assert len(reservations) == 1
        delivery.publish(reservations[0])
        first, duplicate = huey.dequeue(), huey.dequeue()
        assert first is not None and duplicate is not None and huey.dequeue() is None
        huey.execute(first)
        huey.execute(duplicate)
        with ENGINE.connect() as connection:
            state = connection.execute(sa.text('SELECT state,current_attempt_no FROM processing_run WHERE id=:id'), {'id':ids['run']}).one()
            attempt_count = connection.scalar(sa.text('SELECT count(*) FROM processing_attempt WHERE processing_run_id=:id'), {'id':ids['run']})
            revision_count = connection.scalar(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id':ids['invoice']})
        assert state == ('succeeded', 1)
        assert attempt_count == revision_count == len(calls) == 1
        assert calls[0] == (ids['asset'], 'application/pdf')
    finally:
        huey.storage.close()


def test_invalid_or_mismatched_wakeups_never_reach_pipeline() -> None:
    first, second = seed(), seed()
    calls = []
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *args: (calls.append(args), ConvertedDocument('fixture'))[1], extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    huey = PostgresHuey(f'consumer-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        task = register_processing_consumer(huey, ENGINE, pipeline)
        reservations = dispatch_due(ENGINE, PostgresHueyDeliveryAdapter(huey, task), unclaimed_republish_seconds=30)
        for _ in reservations:
            assert huey.dequeue() is not None
        tokens = {r.processing_intent_id: r.publication_token for r in reservations}
        messages = [
            ('bad-uuid', str(first['intent']), str(tokens[first['intent']])),
            (None, str(first['intent']), str(tokens[first['intent']])),
            (str(first['invoice']), str(first['intent']), str(uuid4())),
            (str(first['invoice']), str(second['intent']), str(tokens[second['intent']])),
            (str(first['invoice']), str(first['intent']), str(tokens[second['intent']])),
            (str(uuid4()), str(uuid4()), str(uuid4())),
        ]
        for args in messages:
            huey.enqueue(task.s(*args))
        for _ in messages:
            queued = huey.dequeue()
            assert queued is not None
            huey.execute(queued)
        with ENGINE.connect() as connection:
            attempts = connection.scalar(sa.text('SELECT count(*) FROM processing_attempt'))
            runs = connection.execute(sa.text('SELECT state FROM processing_run')).scalars().all()
        assert attempts == 0 and calls == [] and runs == ['pending', 'pending']
    finally:
        huey.storage.close()


def test_old_known_wakeup_can_wake_a_new_due_retry_without_bypassing_claim() -> None:
    from app.providers.extraction.schema import ExtractionFailureCategory
    ids = seed()
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(fixture=None, failure=ExtractionFailureCategory.TIMEOUT))
    huey = PostgresHuey(f'consumer-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        task = register_processing_consumer(huey, ENGINE, pipeline)
        delivery = PostgresHueyDeliveryAdapter(huey, task)
        reservation = dispatch_due(ENGINE, delivery, unclaimed_republish_seconds=30)[0]
        first = huey.dequeue()
        assert first is not None
        huey.execute(first)
        with ENGINE.connect() as connection:
            state, due = connection.execute(sa.text('SELECT state,next_attempt_at FROM processing_run WHERE id=:id'), {'id':ids['run']}).one()
        assert state == 'retry_wait'
        delivery.publish(reservation)
        premature = huey.dequeue()
        assert premature is not None
        huey.execute(premature)
        with ENGINE.connect() as connection:
            assert connection.scalar(sa.text('SELECT count(*) FROM processing_attempt WHERE processing_run_id=:id'), {'id':ids['run']}) == 1
            connection.execute(sa.text('SELECT pg_sleep_until(:at)'), {'at':due})
        pipeline._extractor = DeterministicExtractionFake(FakeFixture.SAFE)
        delivery.publish(reservation)
        late = huey.dequeue()
        assert late is not None
        huey.execute(late)
        with ENGINE.connect() as connection:
            row = connection.execute(sa.text('SELECT state,current_attempt_no FROM processing_run WHERE id=:id'), {'id':ids['run']}).one()
            count = connection.scalar(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id':ids['invoice']})
        assert row == ('succeeded', 2) and count == 1
    finally:
        huey.storage.close()


def test_two_consumers_cannot_convert_the_same_claim_concurrently() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    ids = seed()
    started, release = Event(), Event()
    calls = []
    def convert(asset, media):
        calls.append((asset, media))
        started.set()
        assert release.wait(5)
        return ConvertedDocument('# fixture')
    pipeline = ProcessingPipeline(ENGINE, convert=convert, extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    huey = PostgresHuey(f'consumer-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        task = register_processing_consumer(huey, ENGINE, pipeline)
        delivery = PostgresHueyDeliveryAdapter(huey, task)
        reservation = dispatch_due(ENGINE, delivery, unclaimed_republish_seconds=30)[0]
        delivery.publish(reservation)
        first, second = huey.dequeue(), huey.dequeue()
        assert first is not None and second is not None
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(huey.execute, first)
            assert started.wait(5)
            two = pool.submit(huey.execute, second)
            try:
                two.result(timeout=5)
            finally:
                release.set()
            one.result(timeout=5)
        with ENGINE.connect() as connection:
            attempts = connection.scalar(sa.text('SELECT count(*) FROM processing_attempt WHERE processing_run_id=:id'), {'id':ids['run']})
            revisions = connection.scalar(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id':ids['invoice']})
        assert attempts == revisions == len(calls) == 1
    finally:
        release.set()
        huey.storage.close()


def test_database_errors_are_not_misclassified_as_invalid_wakeup() -> None:
    class BrokenEngine:
        def connect(self):
            raise RuntimeError('database unavailable')
    class Pipeline:
        def process(self, run_id):
            pytest.fail('must not process after database failure')
    huey = PostgresHuey(f'consumer-{uuid4().hex}', dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    try:
        task = register_processing_consumer(huey, BrokenEngine(), Pipeline())
        with pytest.raises(RuntimeError, match='database unavailable'):
            task.call_local(str(uuid4()), str(uuid4()), str(uuid4()))
    finally:
        huey.storage.close()


def test_separately_registered_producer_and_consumer_share_task_identity() -> None:
    ids = seed()
    queue_name = f'consumer-{uuid4().hex}'
    producer = PostgresHuey(queue_name, dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    worker = PostgresHuey(queue_name, dsn=DATABASE_URL, blocking=False, results=False, immediate=False)
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: ConvertedDocument('# fixture'), extractor=DeterministicExtractionFake(FakeFixture.SAFE))
    try:
        producer_task = register_processing_consumer(producer, ENGINE, pipeline)
        register_processing_consumer(worker, ENGINE, pipeline)
        assert len(dispatch_due(ENGINE, PostgresHueyDeliveryAdapter(producer, producer_task), unclaimed_republish_seconds=30)) == 1
        message = worker.dequeue()
        assert message is not None
        worker.execute(message)
        with ENGINE.connect() as connection:
            assert connection.scalar(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':ids['run']}) == 'succeeded'
    finally:
        producer.storage.close()
        worker.storage.close()
