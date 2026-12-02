"""Deterministic, framework-free invoice validation findings."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
import unicodedata

from app.domain.currency import CurrencyValueError, currency_metadata, is_valid_scale, parse_decimal, reconcile_amounts


REQUIRED_FIELDS = frozenset({"vendor_name", "invoice_number", "invoice_date", "currency", "total"})


class FindingSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class InvoiceFields:
    vendor_name: str | None
    invoice_number: str | None
    invoice_date: date | str | None
    currency: str | None
    total: Decimal | str | int | None
    due_date: date | str | None = None
    subtotal: Decimal | str | int | None = None
    tax: Decimal | str | int | None = None


@dataclass(frozen=True)
class ParserWarning:
    code: str
    blocking: bool = True


@dataclass(frozen=True)
class ValidationFinding:
    finding_type: str
    severity: FindingSeverity
    blocking: bool
    message: str


@dataclass(frozen=True)
class ValidationInput:
    fields: InvoiceFields
    evidence_fields: frozenset[str] = field(default_factory=frozenset)
    parser_warnings: tuple[ParserWarning, ...] = ()
    contradictory_provider_fields: frozenset[str] = field(default_factory=frozenset)
    trusted_vendors: frozenset[str] | None = None


@dataclass(frozen=True)
class ValidationResult:
    findings: tuple[ValidationFinding, ...]
    required_evidence_complete: bool

    @property
    def has_blocking_finding(self) -> bool:
        return any(finding.blocking for finding in self.findings)

    @property
    def deterministic_rules_passed(self) -> bool:
        return not self.has_blocking_finding


def _finding(finding_type: str, severity: FindingSeverity, blocking: bool, message: str) -> ValidationFinding:
    return ValidationFinding(finding_type, severity, blocking, message)


def _normalized_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _is_present_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_date(value: date | str | None) -> date | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def validate_invoice(validation: ValidationInput) -> ValidationResult:
    """Evaluate all deterministic field, arithmetic, evidence, and warning rules."""
    fields = validation.fields
    findings: list[ValidationFinding] = []

    text_fields = {"vendor_name": fields.vendor_name, "invoice_number": fields.invoice_number}
    for field_name, value in text_fields.items():
        if not _is_present_text(value):
            findings.append(_finding(f"required_{field_name}", FindingSeverity.ERROR, True, f"{field_name} is required"))

    invoice_date = _parse_date(fields.invoice_date)
    if invoice_date is None:
        findings.append(_finding("invalid_invoice_date", FindingSeverity.ERROR, True, "invoice_date must be an ISO date"))
    due_date = _parse_date(fields.due_date) if fields.due_date is not None else None
    if fields.due_date is not None and due_date is None:
        findings.append(_finding("invalid_due_date", FindingSeverity.ERROR, True, "due_date must be an ISO date"))
    if invoice_date is not None and due_date is not None and due_date < invoice_date:
        findings.append(_finding("due_date_before_invoice_date", FindingSeverity.ERROR, True, "due_date precedes invoice_date"))

    metadata = None
    if not _is_present_text(fields.currency):
        findings.append(_finding("required_currency", FindingSeverity.ERROR, True, "currency is required"))
    else:
        try:
            metadata = currency_metadata(fields.currency)
        except CurrencyValueError:
            findings.append(_finding("invalid_currency", FindingSeverity.ERROR, True, "currency is not accepted"))

    amounts: dict[str, Decimal] = {}
    for field_name, value, required in (
        ("total", fields.total, True),
        ("subtotal", fields.subtotal, False),
        ("tax", fields.tax, False),
    ):
        if value is None:
            if required:
                findings.append(_finding("required_total", FindingSeverity.ERROR, True, "total is required"))
            continue
        try:
            amount = parse_decimal(value)
        except CurrencyValueError:
            findings.append(_finding(f"invalid_{field_name}", FindingSeverity.ERROR, True, f"{field_name} must be a decimal"))
            continue
        amounts[field_name] = amount
        if metadata is not None and not is_valid_scale(amount, metadata):
            findings.append(_finding(f"invalid_{field_name}_scale", FindingSeverity.ERROR, True, f"{field_name} exceeds currency scale"))

    total = amounts.get("total")
    if total is not None and total <= 0:
        findings.append(_finding("suspicious_total", FindingSeverity.ERROR, True, "total must be positive"))
    for field_name in ("subtotal", "tax"):
        if field_name in amounts and amounts[field_name] < 0:
            findings.append(_finding(f"suspicious_{field_name}", FindingSeverity.ERROR, True, f"{field_name} cannot be negative"))
    if metadata is not None and {"subtotal", "tax", "total"}.issubset(amounts) and not reconcile_amounts(
        amounts["subtotal"], amounts["tax"], amounts["total"], metadata.code
    ):
        findings.append(_finding("arithmetic_mismatch", FindingSeverity.ERROR, True, "subtotal plus tax does not equal total"))

    if validation.trusted_vendors is not None and _is_present_text(fields.vendor_name):
        trusted = {_normalized_text(vendor) for vendor in validation.trusted_vendors}
        if _normalized_text(fields.vendor_name) not in trusted:
            findings.append(_finding("unknown_vendor", FindingSeverity.ERROR, True, "vendor is not trusted"))

    for field_name in sorted(validation.contradictory_provider_fields):
        findings.append(_finding(f"contradictory_provider_signal:{field_name}", FindingSeverity.ERROR, True, "provider signals conflict"))
    for warning in validation.parser_warnings:
        findings.append(
            _finding(
                f"parser_warning:{warning.code}",
                FindingSeverity.ERROR if warning.blocking else FindingSeverity.WARNING,
                warning.blocking,
                "parser warning requires review" if warning.blocking else "parser warning recorded",
            )
        )

    missing_evidence = REQUIRED_FIELDS.difference(validation.evidence_fields)
    for field_name in sorted(missing_evidence):
        findings.append(
            _finding(
                f"missing_required_evidence:{field_name}",
                FindingSeverity.WARNING,
                False,
                f"{field_name} has no source evidence",
            )
        )
    return ValidationResult(tuple(findings), required_evidence_complete=not missing_evidence)
