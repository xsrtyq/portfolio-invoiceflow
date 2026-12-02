"""Strict, provider-neutral schemas for the extraction boundary.

The extraction adapter is deliberately narrower than a provider SDK response.  It
accepts bounded converted document content and returns only invoice-level values,
evidence and provider-native signals that are actually present.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, field_validator, model_validator


EXTRACTION_SCHEMA_VERSION = "1.0.0"
MAX_DOCUMENT_TEXT = 200_000
MAX_EVIDENCE_ITEMS = 32
MAX_PROVIDER_SIGNALS = 32
MAX_WARNINGS = 32


class StrictModel(BaseModel):
    """Base model for boundary data: unknown fields are never silently ignored."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, validate_assignment=True)


InvoiceText = Annotated[str, Field(min_length=1, max_length=500)]
InvoiceNumber = Annotated[str, Field(min_length=1, max_length=200)]
ScalarSignal = StrictBool | StrictInt | StrictFloat | StrictStr
RegionNumber = StrictInt | StrictFloat


class InvoiceField(StrEnum):
    VENDOR_NAME = "vendor_name"
    INVOICE_NUMBER = "invoice_number"
    INVOICE_DATE = "invoice_date"
    DUE_DATE = "due_date"
    CURRENCY = "currency"
    SUBTOTAL = "subtotal"
    TAX = "tax"
    TOTAL = "total"


class ExtractionFailureCategory(StrEnum):
    RATE_LIMIT = "RATE_LIMIT"
    TIMEOUT = "TIMEOUT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    AUTHENTICATION = "AUTHENTICATION"
    INVALID_SCHEMA = "INVALID_SCHEMA"
    CONTENT_REJECTED = "CONTENT_REJECTED"
    UNKNOWN_PROVIDER_OUTCOME = "UNKNOWN_PROVIDER_OUTCOME"


class ExtractionMode(StrEnum):
    LIVE = 'live'
    REAL = 'real'
    MOCK = "mock"
    DEMO = "demo"


class RetryDisposition(StrEnum):
    BOUNDED_RETRY = "bounded_retry"
    OPERATOR_ACTION = "operator_action"
    DO_NOT_RETRY = "do_not_retry"


class DocumentContent(StrictModel):
    """Bounded, converted content; no path, credential, or provider payload."""

    text: Annotated[str, Field(min_length=1, max_length=MAX_DOCUMENT_TEXT)]
    media_type: Literal["text/plain", "text/html", "application/pdf", "image/jpeg", "image/png"]
    page_count: Annotated[StrictInt, Field(ge=1, le=5)]

    @field_validator("text")
    @classmethod
    def reject_nul_bytes(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("document text contains NUL")
        return value


class InvoiceExtractionSchema(StrictModel):
    """Versioned field vocabulary requested from an extraction provider."""

    schema_version: Literal[EXTRACTION_SCHEMA_VERSION]
    fields: tuple[InvoiceField, ...] = (
        InvoiceField.VENDOR_NAME,
        InvoiceField.INVOICE_NUMBER,
        InvoiceField.INVOICE_DATE,
        InvoiceField.DUE_DATE,
        InvoiceField.CURRENCY,
        InvoiceField.SUBTOTAL,
        InvoiceField.TAX,
        InvoiceField.TOTAL,
    )

    @field_validator("fields")
    @classmethod
    def fields_are_unique(cls, value: tuple[InvoiceField, ...]) -> tuple[InvoiceField, ...]:
        if len(value) != len(set(value)):
            raise ValueError("invoice fields must be unique")
        if not value:
            raise ValueError("invoice schema must request at least one field")
        return value


class ExtractionInput(StrictModel):
    """The complete bounded request crossing into an extraction provider."""

    schema_version: Literal[EXTRACTION_SCHEMA_VERSION]
    document: DocumentContent
    invoice_schema: InvoiceExtractionSchema

    @model_validator(mode="after")
    def matching_schema_versions(self) -> ExtractionInput:
        if self.invoice_schema.schema_version != self.schema_version:
            raise ValueError("input and invoice schema versions must match")
        return self


class SourceRegion(StrictModel):
    page: Annotated[StrictInt, Field(ge=1, le=5)]
    x: Annotated[RegionNumber, Field(ge=0)]
    y: Annotated[RegionNumber, Field(ge=0)]
    width: Annotated[RegionNumber, Field(gt=0)]
    height: Annotated[RegionNumber, Field(gt=0)]


class FieldEvidence(StrictModel):
    """Evidence for one field, with at least one concrete source locator."""

    source_region: SourceRegion | None = None
    source_text: Annotated[str, Field(min_length=1, max_length=2_000)] | None = None

    @model_validator(mode="after")
    def has_source(self) -> FieldEvidence:
        if self.source_region is None and self.source_text is None:
            raise ValueError("evidence must contain a source region or source text")
        return self


class ProviderSignal(StrictModel):
    """A bounded provider-native signal; universal confidence is intentionally absent."""

    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,63}$")]
    value: ScalarSignal

class ParserWarning(StrictModel):
    code: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_.:-]{0,63}$")]
    message: Annotated[str, Field(min_length=1, max_length=500)]
    blocking: StrictBool = True


class InvoiceFields(StrictModel):
    """Actual optional invoice-level values; absent values stay ``None``."""

    vendor_name: InvoiceText | None = None
    invoice_number: InvoiceNumber | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: Annotated[str, Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")] | None = None
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None

    @field_validator("subtotal", "tax", "total")
    @classmethod
    def reject_non_finite_amounts(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not value.is_finite():
            raise ValueError("amount must be finite")
        return value


class ExtractionSuccess(StrictModel):
    status: Literal["success"] = "success"
    schema_version: Literal[EXTRACTION_SCHEMA_VERSION]
    fields: InvoiceFields
    evidence: dict[InvoiceField, FieldEvidence] = Field(default_factory=dict)
    provider_signals: tuple[ProviderSignal, ...] = ()
    warnings: tuple[ParserWarning, ...] = ()
    provider_id: Annotated[str, Field(min_length=1, max_length=100)]
    model_id: Annotated[str, Field(min_length=1, max_length=100)]
    mode: ExtractionMode

    @field_validator("evidence")
    @classmethod
    def bound_evidence(cls, value: dict[InvoiceField, FieldEvidence]) -> dict[InvoiceField, FieldEvidence]:
        if len(value) > MAX_EVIDENCE_ITEMS:
            raise ValueError("too many evidence items")
        return value

    @field_validator("provider_signals")
    @classmethod
    def bound_signals(cls, value: tuple[ProviderSignal, ...]) -> tuple[ProviderSignal, ...]:
        if len(value) > MAX_PROVIDER_SIGNALS:
            raise ValueError("too many provider signals")
        if len({signal.name for signal in value}) != len(value):
            raise ValueError("provider signal names must be unique")
        return value

    @field_validator("warnings")
    @classmethod
    def bound_warnings(cls, value: tuple[ParserWarning, ...]) -> tuple[ParserWarning, ...]:
        if len(value) > MAX_WARNINGS:
            raise ValueError("too many parser warnings")
        return value

    @model_validator(mode="after")
    def reject_empty_success(self) -> ExtractionSuccess:
        if not any(value is not None for value in self.fields.model_dump().values()):
            raise ValueError("successful extraction must contain at least one actual field")
        for field_name in self.evidence:
            if getattr(self.fields, field_name.value) is None:
                raise ValueError("evidence cannot be present for an absent field")
        return self

    @property
    def signals(self) -> tuple[ProviderSignal, ...]:
        """Compatibility accessor using the contract's shorter terminology."""

        return self.provider_signals


class ExtractionFailure(StrictModel):
    status: Literal["failure"] = "failure"
    schema_version: Literal[EXTRACTION_SCHEMA_VERSION]
    failure_category: ExtractionFailureCategory
    safe_message: Annotated[str, Field(min_length=1, max_length=500)]
    retry: RetryDisposition
    provider_id: Annotated[str, Field(min_length=1, max_length=100)]
    model_id: Annotated[str, Field(min_length=1, max_length=100)]
    mode: ExtractionMode

    @model_validator(mode="after")
    def validate_retry_policy(self) -> ExtractionFailure:
        retryable = {
            ExtractionFailureCategory.RATE_LIMIT,
            ExtractionFailureCategory.TIMEOUT,
            ExtractionFailureCategory.PROVIDER_UNAVAILABLE,
        }
        expected = RetryDisposition.BOUNDED_RETRY if self.failure_category in retryable else RetryDisposition.OPERATOR_ACTION
        if self.retry != expected and self.failure_category != ExtractionFailureCategory.UNKNOWN_PROVIDER_OUTCOME:
            raise ValueError("failure category has an invalid retry disposition")
        if self.failure_category == ExtractionFailureCategory.UNKNOWN_PROVIDER_OUTCOME and self.retry != RetryDisposition.DO_NOT_RETRY:
            raise ValueError("unknown provider outcome must not be retried")
        return self

    @property
    def message(self) -> str:
        return self.safe_message


ExtractionResponse = Annotated[ExtractionSuccess | ExtractionFailure, Field(discriminator="status")]


def parse_extraction_response(value: object) -> ExtractionSuccess | ExtractionFailure:
    """Strictly parse an adapter response without allowing provider payload leakage."""

    if not isinstance(value, dict):
        raise TypeError("extraction response must be an object")
    status = value.get("status")
    if status == "success":
        return ExtractionSuccess.model_validate(value)
    if status == "failure":
        return ExtractionFailure.model_validate(value)
    raise ValueError("extraction response status must be success or failure")


# Names used by downstream adapter implementations.
ExtractionRequest = ExtractionInput
CandidateFields = InvoiceFields
CandidateEvidence = FieldEvidence
ProviderFailure = ExtractionFailure
