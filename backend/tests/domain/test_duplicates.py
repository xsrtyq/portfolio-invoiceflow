import pytest

from app.domain.duplicates import (
    DuplicateCandidate,
    DuplicateResolution,
    bind_disposition,
    disposition_is_current,
    find_duplicate,
    normalize_duplicate_component,
)


def test_normalization_is_nfkc_trimmed_collapsed_casefolded_and_keeps_punctuation():
    assert normalize_duplicate_component("  ACME　Ｓｕｐｐｌｉｅｓ  ") == "acme supplies"
    assert normalize_duplicate_component("INV-1") != normalize_duplicate_component("INV 1")


def test_exact_non_deleted_duplicate_creates_evidence_bound_finding():
    finding = find_duplicate(
        revision_id="revision-1",
        invoice_id="new",
        vendor_name="  ACME　SUPPLIES ",
        invoice_number="INV-1",
        candidates=(
            DuplicateCandidate("existing", "acme supplies", "inv-1"),
            DuplicateCandidate("deleted", "acme supplies", "inv-1", is_deleted=True),
            DuplicateCandidate("punctuation", "acme supplies", "inv 1"),
        ),
    )
    assert finding is not None
    assert finding.matching_invoice_ids == ("existing",)


def test_dispositions_require_current_evidence_and_reasoned_mark_distinct():
    finding = find_duplicate(
        revision_id="revision-1", invoice_id="new", vendor_name="Acme", invoice_number="1", candidates=(DuplicateCandidate("old", "ACME", "1"),)
    )
    assert finding is not None
    with pytest.raises(ValueError, match="current finding"):
        bind_disposition(finding=finding, revision_id="revision-2", duplicate_evidence_hash=finding.evidence_hash, resolution=DuplicateResolution.CONFIRM_DUPLICATE)
    with pytest.raises(ValueError, match="requires a reason"):
        bind_disposition(finding=finding, revision_id=finding.revision_id, duplicate_evidence_hash=finding.evidence_hash, resolution=DuplicateResolution.MARK_DISTINCT)
    disposition = bind_disposition(
        finding=finding, revision_id=finding.revision_id, duplicate_evidence_hash=finding.evidence_hash, resolution=DuplicateResolution.MARK_DISTINCT, reason="Different purchase orders"
    )
    assert disposition_is_current(disposition, finding)
    changed = find_duplicate(
        revision_id="revision-2", invoice_id="new", vendor_name="Acme", invoice_number="1", candidates=(DuplicateCandidate("old", "ACME", "1"),)
    )
    assert not disposition_is_current(disposition, changed)
