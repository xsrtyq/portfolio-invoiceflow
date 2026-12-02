"""Shared deterministic approval policy for processing and manual review."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.routing import ProcessingMode, ProviderPolicy, RoutingDecision, RoutingInput, route_invoice
from app.domain.validation import InvoiceFields, ParserWarning, ValidationInput, ValidationResult, validate_invoice
from app.providers.extraction.fake import FAKE_PROVIDER_ID
from app.providers.extraction.schema import ExtractionMode, ExtractionSuccess


@dataclass(frozen=True)
class SafeAutoPolicy:
    """The explicit policy gate for deterministic fake fixtures only."""

    version: str = "safe-fake-v1"
    enabled: bool = True


def validate_extraction(extraction: ExtractionSuccess) -> ValidationResult:
    """Convert the strict provider boundary into deterministic domain findings."""
    fields = extraction.fields
    return validate_invoice(
        ValidationInput(
            fields=InvoiceFields(
                vendor_name=fields.vendor_name,
                invoice_number=fields.invoice_number,
                invoice_date=fields.invoice_date,
                due_date=fields.due_date,
                currency=fields.currency,
                subtotal=fields.subtotal,
                tax=fields.tax,
                total=fields.total,
            ),
            evidence_fields=frozenset(field.value for field in extraction.evidence),
            parser_warnings=tuple(
                ParserWarning(code=warning.code, blocking=warning.blocking)
                for warning in extraction.warnings
            ),
        )
    )


def route_extraction(
    extraction: ExtractionSuccess,
    validation: ValidationResult,
    *,
    policy: SafeAutoPolicy,
) -> RoutingDecision:
    """Use the same routing predicates as approval, never provider confidence."""
    is_safe_fake = (
        extraction.mode is ExtractionMode.MOCK
        and extraction.provider_id == FAKE_PROVIDER_ID
    )
    return route_invoice(
        RoutingInput(
            mode=ProcessingMode.SAFE_AUTO if is_safe_fake else ProcessingMode.MANUAL,
            validation=validation,
            provider_policy=ProviderPolicy(policy.version, policy.enabled) if is_safe_fake else None,
        )
    )
