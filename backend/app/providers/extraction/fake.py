"""Deterministic fake extraction fixtures for workflow tests and demos.

This module never calls a provider.  Its outputs are explicitly mock/demo evidence
and must not be used to claim credentialed provider verification or extraction quality.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum

from app.providers.extraction.schema import (
    EXTRACTION_SCHEMA_VERSION,
    ExtractionFailure,
    ExtractionFailureCategory,
    ExtractionInput,
    ExtractionMode,
    ExtractionSuccess,
    FieldEvidence,
    InvoiceField,
    InvoiceFields,
    ParserWarning,
    ProviderSignal,
    RetryDisposition,
    SourceRegion,
)


FAKE_PROVIDER_ID = "deterministic-fake"
FAKE_MODEL_ID = "fixture-v1"


class FakeFixture(StrEnum):
    SAFE = "safe"
    UNCERTAIN = "uncertain"
    DUPLICATE = "duplicate"


class FakeFailure(StrEnum):
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    AUTHENTICATION = "authentication"
    INVALID_SCHEMA = "invalid_schema"
    CONTENT_REJECTED = "content_rejected"
    UNKNOWN_PROVIDER_OUTCOME = "unknown_provider_outcome"


def _evidence(text: str) -> dict[InvoiceField, FieldEvidence]:
    return {
        InvoiceField.VENDOR_NAME: FieldEvidence(source_text=text.split("|")[0]),
        InvoiceField.INVOICE_NUMBER: FieldEvidence(source_text=text.split("|")[1]),
        InvoiceField.INVOICE_DATE: FieldEvidence(
            source_region=SourceRegion(page=1, x=0.10, y=0.20, width=0.20, height=0.03)
        ),
        InvoiceField.CURRENCY: FieldEvidence(source_text="USD"),
        InvoiceField.TOTAL: FieldEvidence(source_text="120.00"),
        InvoiceField.DUE_DATE: FieldEvidence(source_text="2026-09-15"),
        InvoiceField.SUBTOTAL: FieldEvidence(source_text="100.00"),
        InvoiceField.TAX: FieldEvidence(source_text="20.00"),
    }


def _fields(fixture: FakeFixture) -> InvoiceFields:
    if fixture is FakeFixture.DUPLICATE:
        return InvoiceFields(
            vendor_name="Acme Office Supplies",
            invoice_number="INV-1001",
            invoice_date=date(2026, 8, 15),
            due_date=date(2026, 9, 15),
            currency="USD",
            subtotal=Decimal("100.00"),
            tax=Decimal("20.00"),
            total=Decimal("120.00"),
        )
    if fixture is FakeFixture.UNCERTAIN:
        return InvoiceFields(
            vendor_name="Northwind Paper Co.",
            invoice_number="INV-2002",
            invoice_date=date(2026, 8, 20),
            currency="USD",
            total=Decimal("85.00"),
        )
    return InvoiceFields(
        vendor_name="Contoso Stationery",
        invoice_number="INV-3003",
        invoice_date=date(2026, 8, 25),
        due_date=date(2026, 9, 25),
        currency="USD",
        subtotal=Decimal("100.00"),
        tax=Decimal("20.00"),
        total=Decimal("120.00"),
    )


def _success(fixture: FakeFixture, request: ExtractionInput) -> ExtractionSuccess:
    fields = _fields(fixture)
    requested = set(request.invoice_schema.fields)
    selected = InvoiceFields(
        **{field.value: getattr(fields, field.value) for field in InvoiceField if field in requested}
    )
    evidence = {field: item for field, item in _evidence("Contoso Stationery|INV-3003").items() if field in requested and getattr(selected, field.value) is not None}
    evidence = {
        field: FieldEvidence(source_text=str(getattr(selected, field.value)))
        if item.source_text is not None
        else item
        for field, item in evidence.items()
    }
    warnings: tuple[ParserWarning, ...] = ()
    if fixture is FakeFixture.UNCERTAIN:
        warnings = (
            ParserWarning(code="LOW_TEXT_COVERAGE", message="fixture requires operator review", blocking=True),
        )
    if fixture is FakeFixture.DUPLICATE:
        evidence = {field: item for field, item in evidence.items() if field in requested}
    return ExtractionSuccess(
        schema_version=EXTRACTION_SCHEMA_VERSION,
        fields=selected,
        evidence=evidence,
        provider_signals=(ProviderSignal(name="ocr_used", value=False),),
        warnings=warnings,
        provider_id=FAKE_PROVIDER_ID,
        model_id=FAKE_MODEL_ID,
        mode=ExtractionMode.MOCK,
    )


_FAILURE_MESSAGES = {
    ExtractionFailureCategory.RATE_LIMIT: "Extraction provider rate limit; retry may be attempted within the bounded budget.",
    ExtractionFailureCategory.TIMEOUT: "Extraction provider timed out; retry may be attempted within the bounded budget.",
    ExtractionFailureCategory.PROVIDER_UNAVAILABLE: "Extraction provider is unavailable; retry may be attempted within the bounded budget.",
    ExtractionFailureCategory.AUTHENTICATION: "Extraction provider authentication requires operator action.",
    ExtractionFailureCategory.INVALID_SCHEMA: "Extraction provider returned an invalid schema.",
    ExtractionFailureCategory.CONTENT_REJECTED: "Extraction provider rejected the document content.",
    ExtractionFailureCategory.UNKNOWN_PROVIDER_OUTCOME: "Extraction provider outcome is unknown; reconciliation or operator action is required.",
}


def failure_fixture(category: ExtractionFailureCategory) -> ExtractionFailure:
    """Return a deterministic, explicitly fake classified failure."""

    retry = (
        RetryDisposition.BOUNDED_RETRY
        if category
        in {
            ExtractionFailureCategory.RATE_LIMIT,
            ExtractionFailureCategory.TIMEOUT,
            ExtractionFailureCategory.PROVIDER_UNAVAILABLE,
        }
        else RetryDisposition.DO_NOT_RETRY
        if category is ExtractionFailureCategory.UNKNOWN_PROVIDER_OUTCOME
        else RetryDisposition.OPERATOR_ACTION
    )
    return ExtractionFailure(
        schema_version=EXTRACTION_SCHEMA_VERSION,
        failure_category=category,
        safe_message=_FAILURE_MESSAGES[category],
        retry=retry,
        provider_id=FAKE_PROVIDER_ID,
        model_id=FAKE_MODEL_ID,
        mode=ExtractionMode.MOCK,
    )


class DeterministicExtractionFake:
    """An async fake provider with repeatable safe, uncertain, duplicate and failures."""

    def __init__(self, fixture: FakeFixture | None = FakeFixture.SAFE, failure: ExtractionFailureCategory | None = None) -> None:
        if (fixture is None) == (failure is None):
            raise ValueError("choose exactly one success fixture or failure category")
        self.fixture = fixture
        self.failure = failure

    async def extract(self, request: ExtractionInput) -> ExtractionSuccess | ExtractionFailure:
        if self.failure is not None:
            return failure_fixture(self.failure)
        assert self.fixture is not None
        return _success(self.fixture, request)


def safe_fixture(request: ExtractionInput) -> ExtractionSuccess:
    return _success(FakeFixture.SAFE, request)


def uncertain_fixture(request: ExtractionInput) -> ExtractionSuccess:
    return _success(FakeFixture.UNCERTAIN, request)


def duplicate_fixture(request: ExtractionInput) -> ExtractionSuccess:
    return _success(FakeFixture.DUPLICATE, request)


__all__ = [
    "DeterministicExtractionFake",
    "FakeFailure",
    "FakeFixture",
    "duplicate_fixture",
    "failure_fixture",
    "safe_fixture",
    "uncertain_fixture",
]
