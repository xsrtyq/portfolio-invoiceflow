"""Application orchestration for one fenced processing delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.engine import Engine, RowMapping

from app.application.approval import SafeAutoPolicy, route_extraction, validate_extraction
from app.domain.processing_budget import ProcessingBudget
from app.documents.conversion import (
    ConversionFailure,
    ConversionFailureCode,
    ConversionOutcome,
    ConvertedDocument,
)
from app.persistence.repositories.processing import (
    ProcessingContext,
    claim_processing_context,
    publish_candidate,
    publish_failure,
    sample_claim_budget,
)
from app.workers.claims import AttemptClaim
from app.providers.extraction.schema import (
    DocumentContent,
    ExtractionFailure,
    ExtractionInput,
    ExtractionSuccess,
    InvoiceExtractionSchema,
)


class ExtractionProvider(Protocol):
    async def extract(self, request: ExtractionInput) -> ExtractionSuccess | ExtractionFailure: ...


ConversionRunner = Callable[[UUID, str], ConversionOutcome]


@dataclass(frozen=True)
class ProcessingResult:
    disposition: str
    revision_id: UUID | None = None


class ProcessingPipeline:
    """Claim and publish in short transactions; call converters/providers between them."""

    def __init__(
        self,
        engine: Engine,
        *,
        convert: ConversionRunner | None = None,
        extractor: ExtractionProvider,
        convert_with_budget: Callable[[UUID, str, ProcessingBudget], ConversionOutcome] | None = None,
        extract_with_budget: Callable | None = None,
        safe_auto_policy: SafeAutoPolicy = SafeAutoPolicy(),
        claim_heartbeat: Callable[[AttemptClaim], AbstractContextManager[None]] | None = None,
    ) -> None:
        self._engine = engine
        if (convert is None) == (convert_with_budget is None):
            raise ValueError("provide exactly one conversion entry")
        self._convert = convert
        self._convert_with_budget = convert_with_budget
        self._extract_with_budget = extract_with_budget
        self._extractor = extractor
        self._safe_auto_policy = safe_auto_policy
        self._claim_heartbeat = claim_heartbeat or (lambda _claim: nullcontext())

    def process(self, run_id: UUID) -> ProcessingResult:
        with self._engine.begin() as connection:
            context = claim_processing_context(connection, run_id)
            if context is None:
                return ProcessingResult("not_due")
            asset = connection.execute(
                sa.text(
                    "SELECT id, media_type FROM document_asset "
                    "WHERE invoice_id = :invoice_id AND retention_state = 'retained'"
                ),
                {"invoice_id": context.claim.invoice_id},
            ).mappings().one_or_none()
        # Start only after the claim transaction has committed.
        with self._claim_heartbeat(context.claim):
            return self._process_claimed(context, asset)

    def _process_claimed(self, context: ProcessingContext, asset: RowMapping | None) -> ProcessingResult:
        # No database transaction is open while conversion/provider code runs.
        status, budget = sample_claim_budget(self._engine, context.claim)
        if status != "current":
            return self._budget_stop(context, status)
        assert budget is not None
        if budget.remaining() <= 0:
            return ProcessingResult("budget_exhausted")
        if asset is None:
            return self._publish_failure(context, retryable=False, category="SOURCE_NOT_RETAINED", budget=budget)
        if self._convert_with_budget is not None:
            conversion = self._convert_with_budget(asset["id"], asset["media_type"], budget)
        else:
            assert self._convert is not None
            conversion = self._convert(asset["id"], asset["media_type"])
        if budget.remaining() <= 0:
            return self._budget_stop(context, "local")
        if isinstance(conversion, ConversionFailure):
            return self._publish_failure(
                context,
                retryable=conversion.retryable,
                category=conversion.code.value,
                budget=budget,
            )
        if not isinstance(conversion, ConvertedDocument) or not isinstance(conversion.markdown, str):
            return self._publish_failure(
                context, retryable=False, category=ConversionFailureCode.FAILED.value, budget=budget
            )
        try:
            document = DocumentContent(text=conversion.markdown, media_type="text/plain", page_count=1)
        except ValidationError as error:
            category = (
                ConversionFailureCode.RESOURCE_LIMIT
                if any(item["type"] == "string_too_long" for item in error.errors(include_input=False))
                else ConversionFailureCode.FAILED
            )
            return self._publish_failure(context, retryable=False, category=category.value, budget=budget)
        status, sampled = sample_claim_budget(self._engine, context.claim, budget)
        if status != "current":
            return self._budget_stop(context, status)
        assert sampled is not None
        budget = ProcessingBudget(min(budget.deadline, sampled.deadline))
        if budget.remaining() <= 0:
            return ProcessingResult("budget_exhausted")
        request = ExtractionInput(
            schema_version="1.0.0",
            document=document,
            invoice_schema=InvoiceExtractionSchema(schema_version="1.0.0"),
        )
        response = asyncio.run(
            self._extract_with_budget(request, budget) if self._extract_with_budget is not None
            else self._extractor.extract(request)
        )
        if budget.remaining() <= 0:
            return self._budget_stop(context, "local")
        if isinstance(response, ExtractionFailure):
            return self._publish_failure(
                context,
                retryable=response.retry.value == "bounded_retry",
                category=response.failure_category.value,
                budget=budget,
            )
        validation = validate_extraction(response)
        routing = route_extraction(response, validation, policy=self._safe_auto_policy)
        fields = response.fields.model_dump(mode="json")
        evidence = {field.value: item.model_dump(mode="json") for field, item in response.evidence.items()}
        signals = tuple(signal.model_dump(mode="json") for signal in response.provider_signals)
        warnings = tuple(warning.model_dump(mode="json") for warning in response.warnings)
        try:
            connection = self._engine.connect()
        except sa.exc.TimeoutError:
            if budget.remaining() <= 0:
                return ProcessingResult("budget_exhausted")
            raise
        with connection, connection.begin():
            if budget.remaining() <= 0:
                return ProcessingResult("budget_exhausted")
            published = publish_candidate(
                connection, context=context, fields=fields, evidence=evidence,
                validation=validation, routing=routing,
                provider_signals=signals, parser_warnings=warnings,
            )
        return ProcessingResult(published.disposition, published.revision_id)

    def _budget_stop(self, context: ProcessingContext, status: str) -> ProcessingResult:
        # Leave the claim untouched; the existing DB-fenced recovery owns expiry.
        return ProcessingResult("stale" if status == "stale" else "budget_exhausted")

    def _publish_failure(self, context: ProcessingContext, *, retryable: bool, category: str, budget: ProcessingBudget | None = None) -> ProcessingResult:
        try:
            connection = self._engine.connect()
        except sa.exc.TimeoutError:
            if budget is not None and budget.remaining() <= 0:
                return ProcessingResult("budget_exhausted")
            raise
        with connection, connection.begin():
            if budget is not None and budget.remaining() <= 0:
                return ProcessingResult("budget_exhausted")
            disposition = publish_failure(
                connection, context=context, retryable=retryable, failure_category=category,
            )
        return ProcessingResult(disposition)
