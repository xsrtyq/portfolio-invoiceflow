import asyncio
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.providers.extraction.fake import (
    DeterministicExtractionFake,
    FakeFixture,
    duplicate_fixture,
    failure_fixture,
    safe_fixture,
    uncertain_fixture,
)
from app.providers.extraction.schema import (
    EXTRACTION_SCHEMA_VERSION,
    DocumentContent,
    ExtractionFailureCategory,
    ExtractionInput,
    ExtractionMode,
    ExtractionSuccess,
    InvoiceExtractionSchema,
    InvoiceField,
    InvoiceFields,
    ParserWarning,
    ProviderSignal,
    RetryDisposition,
    SourceRegion,
    parse_extraction_response,
)


def request() -> ExtractionInput:
    return ExtractionInput(
        schema_version=EXTRACTION_SCHEMA_VERSION,
        document=DocumentContent(text="Contoso Stationery | INV-3003", media_type="text/plain", page_count=1),
        invoice_schema=InvoiceExtractionSchema(schema_version=EXTRACTION_SCHEMA_VERSION),
    )


def test_input_is_bounded_and_versions_match() -> None:
    with pytest.raises(ValidationError):
        DocumentContent(text="x", media_type="text/plain", page_count=6)
    with pytest.raises(ValidationError):
        ExtractionInput(
            schema_version=EXTRACTION_SCHEMA_VERSION,
            document=DocumentContent(text="x", media_type="text/plain", page_count=1),
            invoice_schema=InvoiceExtractionSchema(schema_version="9.9.9"),
        )


def test_success_keeps_absence_and_rejects_empty_or_extra_data() -> None:
    result = uncertain_fixture(request())
    assert result.fields.due_date is None
    assert result.fields.subtotal is None
    assert result.fields.tax is None
    with pytest.raises(ValidationError):
        ExtractionSuccess(
            schema_version=EXTRACTION_SCHEMA_VERSION,
            fields=InvoiceFields(),
            provider_id="fake",
            model_id="fixture",
            mode=ExtractionMode.MOCK,
        )
    with pytest.raises(ValidationError):
        parse_extraction_response({**safe_fixture(request()).model_dump(mode="json"), "provider_payload": {"secret": "x"}})


def test_evidence_and_signals_are_strict_and_no_universal_confidence() -> None:
    result = safe_fixture(request())
    assert result.fields.total == Decimal("120.00")
    assert result.evidence[InvoiceField.TOTAL].source_text == "120.00"
    with pytest.raises(ValidationError):
        parse_extraction_response({**result.model_dump(mode="json"), "evidence": {"total": {}}})


def test_provider_native_field_signal_is_preserved_without_becoming_app_confidence() -> None:
    result = ExtractionSuccess(
        schema_version=EXTRACTION_SCHEMA_VERSION,
        fields=InvoiceFields(vendor_name="Signal Co.", total=Decimal("1.00")),
        provider_signals=(ProviderSignal(name="field_confidence", value=0.91),),
        provider_id="provider-under-test",
        model_id="model-under-test",
        mode=ExtractionMode.LIVE,
    )
    assert result.provider_signals[0].name == "field_confidence"
    assert result.provider_signals[0].value == 0.91
    assert result.fields.vendor_name == "Signal Co."


def test_boundary_scalars_do_not_coerce_strings() -> None:
    with pytest.raises(ValidationError):
        SourceRegion(page="1", x=0.1, y=0.1, width=0.2, height=0.2)
    with pytest.raises(ValidationError):
        SourceRegion(page=1, x="0.1", y=0.1, width=0.2, height=0.2)
    with pytest.raises(ValidationError):
        ParserWarning(code="WARN", message="review", blocking="false")


def test_fake_safe_uncertain_duplicate_are_deterministic_and_fake_labeled() -> None:
    for fixture in FakeFixture:
        fake = DeterministicExtractionFake(fixture=fixture)
        first = asyncio.run(fake.extract(request()))
        second = asyncio.run(fake.extract(request()))
        assert first.model_dump(mode="json") == second.model_dump(mode="json")
        assert first.mode is ExtractionMode.MOCK
        assert first.mode not in {ExtractionMode.LIVE, ExtractionMode.REAL}
        assert first.provider_id == "deterministic-fake"
    assert duplicate_fixture(request()).fields.invoice_number == "INV-1001"
    assert uncertain_fixture(request()).warnings[0].blocking is True


def test_every_classified_failure_is_deterministic_and_has_correct_retry_policy() -> None:
    retryable = {
        ExtractionFailureCategory.RATE_LIMIT,
        ExtractionFailureCategory.TIMEOUT,
        ExtractionFailureCategory.PROVIDER_UNAVAILABLE,
    }
    for category in ExtractionFailureCategory:
        result = failure_fixture(category)
        assert result.model_dump(mode="json") == failure_fixture(category).model_dump(mode="json")
        assert result.mode is ExtractionMode.MOCK
        assert result.provider_id == "deterministic-fake"
        expected = RetryDisposition.BOUNDED_RETRY if category in retryable else RetryDisposition.OPERATOR_ACTION
        if category is ExtractionFailureCategory.UNKNOWN_PROVIDER_OUTCOME:
            expected = RetryDisposition.DO_NOT_RETRY
        assert result.retry is expected
