from datetime import date
from decimal import Decimal

from app.domain.validation import InvoiceFields, ParserWarning, ValidationInput, validate_invoice


def valid_input(**changes: object) -> ValidationInput:
    fields = InvoiceFields(
        vendor_name="Acme Supplies",
        invoice_number="INV-100",
        invoice_date=date(2026, 8, 1),
        due_date=date(2026, 8, 31),
        currency="USD",
        subtotal=Decimal("10.00"),
        tax=Decimal("2.00"),
        total=Decimal("12.00"),
    )
    values = {"fields": fields, "evidence_fields": frozenset({"vendor_name", "invoice_number", "invoice_date", "currency", "total"})}
    values.update(changes)
    return ValidationInput(**values)


def finding_types(result):
    return {finding.finding_type for finding in result.findings}


def test_required_optional_and_evidence_rules_do_not_invent_zeroes():
    for fields in (
        InvoiceFields("Acme", "INV-1", date(2026, 8, 1), "USD", "12.00"),
        InvoiceFields("Acme", "INV-2", date(2026, 8, 1), "USD", "12.00", subtotal="10.00"),
        InvoiceFields("Acme", "INV-3", date(2026, 8, 1), "USD", "12.00", tax="2.00"),
    ):
        result = validate_invoice(ValidationInput(fields, frozenset({"vendor_name", "invoice_number", "invoice_date", "currency", "total"})))
        assert result.deterministic_rules_passed
        assert result.required_evidence_complete
        assert "arithmetic_mismatch" not in finding_types(result)


def test_required_date_currency_decimal_arithmetic_and_suspicious_conditions_are_direct():
    fields = InvoiceFields(" ", "", "not-a-date", "ZZZ", "0", due_date="not-a-date", subtotal="1.00", tax="2.00")
    result = validate_invoice(ValidationInput(fields))
    assert {
        "required_vendor_name", "required_invoice_number", "invalid_invoice_date", "invalid_due_date", "invalid_currency", "suspicious_total"
    }.issubset(finding_types(result))


def test_currency_minor_units_and_arithmetic_are_currency_aware():
    jpy = valid_input(fields=InvoiceFields("Acme", "1", date.today(), "JPY", "10", subtotal="9", tax="1"))
    assert validate_invoice(jpy).deterministic_rules_passed
    too_precise = valid_input(fields=InvoiceFields("Acme", "1", date.today(), "JPY", "10.1", subtotal="9", tax="1"))
    assert "invalid_total_scale" in finding_types(validate_invoice(too_precise))
    mismatch = valid_input(fields=InvoiceFields("Acme", "1", date.today(), "USD", "12.01", subtotal="10.00", tax="2.00"))
    assert "arithmetic_mismatch" in finding_types(validate_invoice(mismatch))
    lowercase = valid_input(fields=InvoiceFields("Acme", "1", date.today(), "usd", "12.00"))
    assert "invalid_currency" in finding_types(validate_invoice(lowercase))


def test_trusted_vendor_and_uncertainty_findings_do_not_use_provider_confidence():
    no_list = validate_invoice(valid_input())
    assert "unknown_vendor" not in finding_types(no_list)
    uncertain = validate_invoice(
        valid_input(
            trusted_vendors=frozenset({"Other"}),
            evidence_fields=frozenset(),
            parser_warnings=(ParserWarning("ocr_ambiguous", blocking=False),),
            contradictory_provider_fields=frozenset({"total"}),
        )
    )
    assert "unknown_vendor" in finding_types(uncertain)
    assert "contradictory_provider_signal:total" in finding_types(uncertain)
    assert not uncertain.required_evidence_complete
