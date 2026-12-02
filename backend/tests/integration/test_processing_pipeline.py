"""PostgreSQL acceptance tests for T17 fenced processing and routing."""

from __future__ import annotations

from datetime import timedelta
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from app.application.approval import SafeAutoPolicy, route_extraction, validate_extraction
from app.application.process_invoice import ProcessingPipeline
from app.documents.conversion import ConvertedDocument
from app.persistence.models.effects import (
    external_effect,
    integration_configuration,
    integration_configuration_version,
)
from app.persistence.repositories.invoices import cas_update_invoice
from app.persistence.repositories.processing import claim_processing_context, publish_candidate, publish_failure
from app.persistence.repositories.revisions import append_human_revision
from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture, safe_fixture
from app.providers.extraction.schema import (
    DocumentContent,
    ExtractionFailureCategory,
    ExtractionInput,
    InvoiceExtractionSchema,
)
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()
ENGINE = sa.create_engine(sqlalchemy_url(DATABASE_URL))


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND_ROOT, env=environment, check=True, timeout=60,
    )


def _seed_run(*, workspace_id: UUID | None = None) -> dict[str, UUID]:
    values = {name: uuid4() for name in ("workspace", "operator", "invoice", "asset", "intent", "run")}
    if workspace_id is not None:
        values["workspace"] = workspace_id
    with ENGINE.begin() as connection:
        if workspace_id is None:
            connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": values["workspace"], "slug": f"t17-{values['workspace']}"})
            connection.execute(sa.text("INSERT INTO operator_account (id, workspace_id, login_name, password_hash) VALUES (:id, :workspace_id, :login_name, 'test-hash')"), {"id": values["operator"], "workspace_id": values["workspace"], "login_name": f"{values['operator']}@example.invalid"})
        connection.execute(sa.text("INSERT INTO invoice (id, workspace_id) VALUES (:id, :workspace_id)"), {"id": values["invoice"], "workspace_id": values["workspace"]})
        connection.execute(sa.text("INSERT INTO document_asset (id, invoice_id, media_type, byte_size, sha256, storage_key, retention_state, validation_metadata) VALUES (:id, :invoice_id, 'application/pdf', 10, :sha256, :storage_key, 'retained', '{}'::jsonb)"), {"id": values["asset"], "invoice_id": values["invoice"], "sha256": "a" * 64, "storage_key": uuid4()})
        connection.execute(sa.text("INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (:id, :invoice_id, 'initial')"), {"id": values["intent"], "invoice_id": values["invoice"]})
        connection.execute(sa.text("INSERT INTO processing_run (id, invoice_id, processing_intent_id) VALUES (:id, :invoice_id, :intent_id)"), {"id": values["run"], "invoice_id": values["invoice"], "intent_id": values["intent"]})
    return values


def _pipeline(provider: object) -> ProcessingPipeline:
    return ProcessingPipeline(
        ENGINE,
        convert=lambda _asset_id, _media_type: ConvertedDocument("# deterministic fixture"),
        extractor=provider,  # type: ignore[arg-type]
        safe_auto_policy=SafeAutoPolicy(),
    )


class _StaticProvider:
    def __init__(self, response: object) -> None:
        self._response = response

    async def extract(self, _request: ExtractionInput) -> object:
        return self._response


def _enable_sheets(run: dict[str, UUID]) -> None:
    configuration_id = uuid4()
    columns = (
        "invoice_id", "vendor_name", "invoice_number", "invoice_date", "due_date",
        "currency", "subtotal", "tax", "total", "approved_at",
    )
    with ENGINE.begin() as connection:
        connection.execute(sa.insert(integration_configuration).values(
            id=configuration_id, workspace_id=run["workspace"], current_version=1,
        ))
        connection.execute(sa.insert(integration_configuration_version).values(
            configuration_id=configuration_id, workspace_id=run["workspace"],
            version=1, mode="mock", enabled=True, spreadsheet_id="synthetic-sheet",
            worksheet_id="synthetic-tab", mapping_version=1,
            column_mapping={column: column for column in columns},
            created_by=run["operator"],
        ))


def test_safe_fake_auto_approves_and_uncertain_fixture_requires_review() -> None:
    safe = _seed_run()
    _enable_sheets(safe)
    safe_result = _pipeline(DeterministicExtractionFake(FakeFixture.SAFE)).process(safe["run"])
    assert safe_result.disposition == "published"
    with ENGINE.connect() as connection:
        row = connection.execute(sa.text("SELECT review_state, current_revision_id, approved_revision_id FROM invoice WHERE id = :id"), {"id": safe["invoice"]}).mappings().one()
        assert row["review_state"] == "approved_auto"
        assert row["current_revision_id"] == row["approved_revision_id"] == safe_result.revision_id
        decision = connection.execute(sa.text("SELECT actor_origin, policy_reference FROM review_decision WHERE invoice_id = :id"), {"id": safe["invoice"]}).mappings().one()
        assert decision == {"actor_origin": "system", "policy_reference": "safe-fake-v1"}
        effect = connection.execute(
            sa.select(external_effect).where(external_effect.c.invoice_id == safe["invoice"])
        ).mappings().one()
        assert effect["state"] == "intended"
        assert effect["revision_id"] == safe_result.revision_id
        assert effect["configuration_version"] == 1
        assert len(effect["effect_id"]) == 64
        signal, warnings = connection.execute(sa.text("SELECT provider_signal, parser_warnings FROM field_evidence WHERE invoice_id = :id ORDER BY field_name LIMIT 1"), {"id": safe["invoice"]}).one()
        assert signal == [{"name": "ocr_used", "value": False}]
        assert warnings == []

    uncertain = _seed_run()
    _enable_sheets(uncertain)
    uncertain_result = _pipeline(DeterministicExtractionFake(FakeFixture.UNCERTAIN)).process(uncertain["run"])
    assert uncertain_result.disposition == "published"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT review_state, approved_revision_id FROM invoice WHERE id = :id"), {"id": uncertain["invoice"]}).one() == ("review_required", None)
        assert connection.execute(
            sa.select(external_effect.c.effect_id)
            .where(external_effect.c.invoice_id == uncertain["invoice"])
        ).first() is None
        signal, warnings = connection.execute(sa.text("SELECT provider_signal, parser_warnings FROM field_evidence WHERE invoice_id = :id ORDER BY field_name LIMIT 1"), {"id": uncertain["invoice"]}).one()
        assert signal == [{"name": "ocr_used", "value": False}]
        assert warnings == [{"code": "LOW_TEXT_COVERAGE", "message": "fixture requires operator review", "blocking": True}]

    request = ExtractionInput(schema_version="1.0.0", document=DocumentContent(text="fixture", media_type="text/plain", page_count=1), invoice_schema=InvoiceExtractionSchema(schema_version="1.0.0"))
    absent = safe_fixture(request).model_copy(update={"provider_signals": (), "warnings": ()})
    missing = _seed_run()
    assert _pipeline(_StaticProvider(absent)).process(missing["run"]).disposition == "published"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT provider_signal, parser_warnings FROM field_evidence WHERE invoice_id = :id ORDER BY field_name LIMIT 1"), {"id": missing["invoice"]}).one() == (None, [])


def test_duplicate_is_forced_to_review_even_when_safe_fake_policy_is_enabled() -> None:
    previous = _seed_run()
    with ENGINE.begin() as connection:
        connection.execute(sa.text("INSERT INTO extraction_revision (id, invoice_id, revision_sequence, origin, fields, normalized_vendor_name, normalized_invoice_number) VALUES (:id, :invoice_id, 1, 'human', '{}'::jsonb, 'acme office supplies', 'inv-1001')"), {"id": uuid4(), "invoice_id": previous["invoice"]})
    candidate = _seed_run(workspace_id=previous["workspace"])
    result = _pipeline(DeterministicExtractionFake(FakeFixture.DUPLICATE)).process(candidate["run"])
    assert result.disposition == "published"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT review_state, approved_revision_id FROM invoice WHERE id = :id"), {"id": candidate["invoice"]}).one() == ("review_required", None)
        assert connection.execute(sa.text("SELECT count(*) FROM validation_finding WHERE invoice_id = :id AND finding_type = 'possible_duplicate' AND blocking"), {"id": candidate["invoice"]}).scalar_one() == 1


def test_cross_workspace_matching_key_does_not_block_safe_auto_approval() -> None:
    other_workspace = _seed_run()
    with ENGINE.begin() as connection:
        connection.execute(sa.text("INSERT INTO extraction_revision (id, invoice_id, revision_sequence, origin, fields, normalized_vendor_name, normalized_invoice_number) VALUES (:id, :invoice_id, 1, 'human', '{}'::jsonb, 'acme office supplies', 'inv-1001')"), {"id": uuid4(), "invoice_id": other_workspace["invoice"]})
    candidate = _seed_run()
    result = _pipeline(DeterministicExtractionFake(FakeFixture.SAFE)).process(candidate["run"])
    assert result.disposition == "published"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT review_state, approved_revision_id IS NOT NULL FROM invoice WHERE id = :id"), {"id": candidate["invoice"]}).one() == ("approved_auto", True)
        assert connection.execute(sa.text("SELECT count(*) FROM validation_finding WHERE invoice_id = :id AND finding_type = 'possible_duplicate'"), {"id": candidate["invoice"]}).scalar_one() == 0


def test_human_revision_racing_publish_keeps_current_authority() -> None:
    values = _seed_run()
    request = ExtractionInput(schema_version="1.0.0", document=DocumentContent(text="fixture", media_type="text/plain", page_count=1), invoice_schema=InvoiceExtractionSchema(schema_version="1.0.0"))
    extraction = safe_fixture(request)
    validation = validate_extraction(extraction)
    routing = route_extraction(extraction, validation, policy=SafeAutoPolicy())
    with ENGINE.begin() as connection:
        context = claim_processing_context(connection, values["run"])
        assert context is not None
    human_revision = uuid4()
    with ENGINE.begin() as connection:
        assert append_human_revision(connection, workspace_id=values["workspace"], invoice_id=values["invoice"], revision_id=human_revision, fields={"vendor_name": "Human authority"}) is not None
        assert cas_update_invoice(connection, workspace_id=values["workspace"], invoice_id=values["invoice"], expected_state_version=0, changes={"current_revision_id": human_revision, "review_state": "review_required"}).applied
    with ENGINE.begin() as connection:
        result = publish_candidate(connection, context=context, fields=extraction.fields.model_dump(mode="json"), evidence={field.value: item.model_dump(mode="json") for field, item in extraction.evidence.items()}, validation=validation, routing=routing)
    assert result.disposition == "stale"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT current_revision_id, review_state FROM invoice WHERE id = :id"), {"id": values["invoice"]}).one() == (human_revision, "review_required")
        assert connection.execute(sa.text("SELECT state FROM processing_attempt WHERE processing_run_id = :id"), {"id": values["run"]}).scalar_one() == "stale"


def test_retryable_permanent_and_late_outcomes_remain_bounded_and_classified() -> None:
    retryable = _seed_run()
    assert _pipeline(DeterministicExtractionFake(fixture=None, failure=ExtractionFailureCategory.TIMEOUT)).process(retryable["run"]).disposition == "retry_wait"
    with ENGINE.connect() as connection:
        state, claimed_at, retry_at = connection.execute(sa.text("SELECT run.state, attempt.claimed_at, run.next_attempt_at FROM processing_run AS run JOIN processing_attempt AS attempt ON attempt.processing_run_id = run.id WHERE run.id = :id"), {"id": retryable["run"]}).one()
        assert state == "retry_wait"
        assert 2 <= (retry_at - claimed_at).total_seconds() <= 3.1
        assert connection.execute(sa.text("SELECT safe_detail ->> 'failure_category' FROM audit_event WHERE invoice_id = :id AND action = 'processing.failure'"), {"id": retryable["invoice"]}).scalar_one() == "TIMEOUT"

    permanent = _seed_run()
    assert _pipeline(DeterministicExtractionFake(fixture=None, failure=ExtractionFailureCategory.AUTHENTICATION)).process(permanent["run"]).disposition == "failed_permanent"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT state FROM processing_run WHERE id = :id"), {"id": permanent["run"]}).scalar_one() == "failed_permanent"

    late = _seed_run()
    with ENGINE.begin() as connection:
        context = claim_processing_context(connection, late["run"])
        assert context is not None
    with ENGINE.begin() as connection:
        assert publish_failure(connection, context=context, retryable=True, failure_category="TIMEOUT", now=context.claim.attempt_deadline_at + timedelta(seconds=1)) == "stale"
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text("SELECT state FROM processing_run WHERE id = :id"), {"id": late["run"]}).scalar_one() == "stale"


def test_synthetic_runner_and_provider_receive_budget_through_pipeline() -> None:
    from app.providers.extraction.fake import DeterministicExtractionFake, FakeFixture

    calls = []

    class BudgetedFixtureProvider:
        async def extract(self, request, *, budget=None):
            assert budget is not None and budget.remaining() > 0
            calls.append(request)
            return await DeterministicExtractionFake(FakeFixture.SAFE).extract(request)

    def convert(_asset, _media, budget):
        assert budget.remaining() > 0
        return ConvertedDocument("fixture")

    provider = BudgetedFixtureProvider()
    pipeline = ProcessingPipeline(ENGINE, extractor=provider, convert_with_budget=convert,
        extract_with_budget=lambda request, budget: provider.extract(request, budget=budget))
    values = _seed_run()
    assert pipeline.process(values['run']).disposition == 'published'
    assert len(calls) == 1


def test_local_exhaustion_preserves_current_claim_and_skips_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from app.domain.processing_budget import ProcessingBudget
    import app.application.process_invoice as module
    values = _seed_run()
    calls = []
    monkeypatch.setattr(module, 'sample_claim_budget', lambda *_: ('current', ProcessingBudget(time.monotonic() - 1)))
    pipeline = ProcessingPipeline(ENGINE, convert=lambda *_: calls.append('convert'), extractor=_StaticProvider(None))
    assert pipeline.process(values['run']).disposition == 'budget_exhausted'
    assert calls == []
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text('SELECT state FROM processing_run WHERE id = :id'), {'id': values['run']}).scalar_one() == 'claimed'


def test_budget_sample_uses_current_attempt_and_prequery_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace
    from types import SimpleNamespace
    import app.persistence.repositories.processing as repository
    values = _seed_run()
    with ENGINE.begin() as connection:
        context = claim_processing_context(connection, values['run'])
        assert context is not None
    monkeypatch.setattr(repository, 'time', SimpleNamespace(monotonic=lambda: 100.0))
    status, budget = repository.sample_claim_budget(ENGINE, context.claim)
    assert status == 'current'
    assert budget is not None and 510 < budget.deadline <= 520
    status, budget = repository.sample_claim_budget(ENGINE, replace(context.claim, attempt_token=uuid4()))
    assert status == 'stale' and budget is None


def test_invalidated_token_after_conversion_stops_before_provider() -> None:
    values = _seed_run()
    calls = []
    def convert(_asset: UUID, _media: str) -> ConvertedDocument:
        with ENGINE.begin() as connection:
            connection.execute(sa.text("UPDATE processing_attempt SET state='stale', finished_at=clock_timestamp() WHERE processing_run_id=:id"), {'id': values['run']})
        return ConvertedDocument('fixture')
    class Provider:
        async def extract(self, request: ExtractionInput) -> object:
            calls.append(request)
            return None
    assert ProcessingPipeline(ENGINE, convert=convert, extractor=Provider()).process(values['run']).disposition == 'stale'
    assert calls == []


def test_validation_crossing_local_budget_does_not_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import app.application.process_invoice as module
    import app.domain.processing_budget as budget_module
    from app.domain.processing_budget import ProcessingBudget
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(budget_module, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    monkeypatch.setattr(module, 'sample_claim_budget', lambda *_: ('current', ProcessingBudget(100.0)))
    validate = module.validate_extraction
    def late_validate(response: object):
        result = validate(response)
        clock.value = 101.0
        return result
    monkeypatch.setattr(module, 'validate_extraction', late_validate)
    values = _seed_run()
    assert _pipeline(DeterministicExtractionFake(FakeFixture.SAFE)).process(values['run']).disposition == 'budget_exhausted'
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':values['run']}).scalar_one() == 'claimed'
        assert connection.execute(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id':values['invoice']}).scalar_one() == 0


def test_failure_checkout_timeout_is_local_stop_only_if_budget_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import app.domain.processing_budget as budget_module
    from app.domain.processing_budget import ProcessingBudget
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(budget_module, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    class Engine:
        def connect(self):
            raise sa.exc.TimeoutError('pool exhausted')
    pipeline = ProcessingPipeline(Engine(), convert=lambda *_: ConvertedDocument('fixture'), extractor=_StaticProvider(None))
    with pytest.raises(sa.exc.TimeoutError):
        pipeline._publish_failure(None, retryable=False, category='TIMEOUT', budget=ProcessingBudget(10))
    clock.value = 11
    assert pipeline._publish_failure(None, retryable=False, category='TIMEOUT', budget=ProcessingBudget(10)).disposition == 'budget_exhausted'


def test_budget_resample_checkout_timeout_preserves_infrastructure_distinction(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import app.domain.processing_budget as budget_module
    from app.domain.processing_budget import ProcessingBudget
    from app.persistence.repositories.processing import sample_claim_budget
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(budget_module, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    class Engine:
        def connect(self):
            raise sa.exc.TimeoutError('pool exhausted')
    with pytest.raises(sa.exc.TimeoutError):
        sample_claim_budget(Engine(), None, ProcessingBudget(10))
    clock.value = 11
    assert sample_claim_budget(Engine(), None, ProcessingBudget(10)) == ('local', None)


def test_persistence_checkout_crossing_local_deadline_does_not_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import app.application.process_invoice as module
    import app.domain.processing_budget as budget_module
    from app.domain.processing_budget import ProcessingBudget
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(budget_module, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    monkeypatch.setattr(module, 'sample_claim_budget', lambda *_: ('current', ProcessingBudget(100)))
    validate = module.validate_extraction
    original_connect = ENGINE.connect
    def late_connect():
        connection = original_connect()
        clock.value = 101.0
        return connection
    def before_checkout(response: object):
        result = validate(response)
        monkeypatch.setattr(ENGINE, 'connect', late_connect)
        return result
    values = _seed_run()
    monkeypatch.setattr(module, 'validate_extraction', before_checkout)
    assert _pipeline(DeterministicExtractionFake(FakeFixture.SAFE)).process(values['run']).disposition == 'budget_exhausted'
    monkeypatch.setattr(ENGINE, 'connect', original_connect)
    with ENGINE.connect() as connection:
        assert connection.execute(sa.text('SELECT state FROM processing_run WHERE id=:id'), {'id':values['run']}).scalar_one() == 'claimed'
        assert connection.execute(sa.text('SELECT count(*) FROM extraction_revision WHERE invoice_id=:id'), {'id':values['invoice']}).scalar_one() == 0
