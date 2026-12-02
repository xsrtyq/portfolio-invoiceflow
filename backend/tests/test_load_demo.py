from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pypdfium2

from app.documents.limits import DEFAULT_INTAKE_LIMITS
from app.documents.preflight import stream_to_temporary
from app.cli.load_demo import EVIDENCE_MODES, FIXTURES, load_demo_fixtures


FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "invoices"


def test_named_demo_pdfs_are_valid_single_page_synthetic_documents(tmp_path: Path) -> None:
    assert {name for _, name in FIXTURES} == {"safe.pdf", "uncertain.pdf", "duplicate.pdf"}
    for identity, filename in FIXTURES:
        path = FIXTURE_ROOT / filename
        with pypdfium2.PdfDocument(str(path)) as document:
            assert len(document) == 1
            text_page = document[0].get_textpage()
            try:
                text = text_page.get_text_range()
            finally:
                text_page.close()
        assert "SYNTHETIC DEMO INVOICE" in text
        assert f"DEMO-{ {'safe': 'SAFE-001', 'uncertain': 'REVIEW-002', 'duplicate': 'DUP-003'}[identity] }" in text

        with path.open("rb") as source:
            result = stream_to_temporary(
                source,
                tmp_path / identity / "fixture.part",
                declared_media_type="application/pdf",
                limits=DEFAULT_INTAKE_LIMITS,
            )
        assert result.media_type == "application/pdf"
        assert result.page_count == 1
        assert result.sha256


def test_loader_passes_only_named_synthetic_fixtures_through_intake() -> None:
    session = type("DemoSession", (), {"display_name": "demo", "operator_id": uuid4()})()

    class RecordingIntake:
        calls: list[tuple[str, str, bytes, str | None]]

        def __init__(self) -> None:
            self.calls = []

        def accept(self, *, session, idempotency_key, source, declared_media_type):
            self.calls.append((session.display_name, idempotency_key, source.read(), declared_media_type))
            invoice_id = uuid4()
            return type("Accepted", (), {"invoice_id": invoice_id})()

    intake = RecordingIntake()
    loaded = load_demo_fixtures(intake, session)  # type: ignore[arg-type]

    assert [identity for identity, _ in loaded] == ["safe", "uncertain", "duplicate"]
    assert [call[0] for call in intake.calls] == ["demo"] * 3
    assert len({call[1] for call in intake.calls}) == 3
    assert all(call[2].startswith(b"%PDF-") for call in intake.calls)
    assert all(call[3] == "application/pdf" for call in intake.calls)
    assert EVIDENCE_MODES == {"conversion": "fixture_pdf_identity", "extraction": "deterministic_fake", "sheets": "mock"}
