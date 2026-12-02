from datetime import date

from app.domain.duplicates import DuplicateCandidate, DuplicateResolution, bind_disposition, find_duplicate
from app.domain.routing import ProcessingMode, ProviderPolicy, ReviewRoute, RoutingInput, route_invoice
from app.domain.validation import InvoiceFields, ValidationInput, validate_invoice


def safe_validation():
    return validate_invoice(
        ValidationInput(
            InvoiceFields("Acme", "INV-1", date(2026, 8, 1), "USD", "12.00", subtotal="10.00", tax="2.00"),
            frozenset({"vendor_name", "invoice_number", "invoice_date", "currency", "total"}),
        )
    )


def test_safe_auto_requires_all_deterministic_evidence_and_enabled_versioned_policy():
    result = safe_validation()
    decision = route_invoice(RoutingInput(ProcessingMode.SAFE_AUTO, result, ProviderPolicy("policy-1", True)))
    assert decision.route is ReviewRoute.APPROVED_AUTO
    assert decision.policy_version == "policy-1"
    disabled = route_invoice(RoutingInput(ProcessingMode.SAFE_AUTO, result, ProviderPolicy("policy-1", False)))
    assert disabled.route is ReviewRoute.REVIEW_REQUIRED
    assert "provider_policy_not_enabled" in disabled.reason_codes


def test_manual_invalid_and_uncertain_cases_always_route_to_review():
    safe = safe_validation()
    assert route_invoice(RoutingInput(ProcessingMode.MANUAL, safe)).route is ReviewRoute.REVIEW_REQUIRED
    invalid = validate_invoice(ValidationInput(InvoiceFields("Acme", "1", "bad", "USD", "12")))
    assert route_invoice(RoutingInput(ProcessingMode.SAFE_AUTO, invalid, ProviderPolicy("policy-1", True))).route is ReviewRoute.REVIEW_REQUIRED
    no_evidence = validate_invoice(ValidationInput(InvoiceFields("Acme", "1", date.today(), "USD", "12")))
    assert route_invoice(RoutingInput(ProcessingMode.SAFE_AUTO, no_evidence, ProviderPolicy("policy-1", True))).route is ReviewRoute.REVIEW_REQUIRED


def test_duplicate_blocks_until_current_reasoned_mark_distinct_and_confirm_still_blocks():
    finding = find_duplicate(
        revision_id="revision-1", invoice_id="new", vendor_name="Acme", invoice_number="INV-1", candidates=(DuplicateCandidate("old", "ACME", "INV-1"),)
    )
    assert finding is not None
    base = dict(mode=ProcessingMode.SAFE_AUTO, validation=safe_validation(), provider_policy=ProviderPolicy("policy-1", True), duplicate_finding=finding)
    assert "possible_duplicate" in route_invoice(RoutingInput(**base)).reason_codes
    confirmed = bind_disposition(
        finding=finding, revision_id="revision-1", duplicate_evidence_hash=finding.evidence_hash, resolution=DuplicateResolution.CONFIRM_DUPLICATE
    )
    assert route_invoice(RoutingInput(**base, duplicate_disposition=confirmed)).route is ReviewRoute.REVIEW_REQUIRED
    distinct = bind_disposition(
        finding=finding, revision_id="revision-1", duplicate_evidence_hash=finding.evidence_hash, resolution=DuplicateResolution.MARK_DISTINCT, reason="Separate order"
    )
    assert route_invoice(RoutingInput(**base, duplicate_disposition=distinct)).route is ReviewRoute.APPROVED_AUTO
