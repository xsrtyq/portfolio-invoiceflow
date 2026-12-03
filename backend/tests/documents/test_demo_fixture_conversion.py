from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest

from app.cli.demo_fixture_conversion import FIXTURE_DIGESTS, convert_demo_fixture
from app.documents.conversion import ConversionFailure, ConversionFailureCode, ConvertedDocument


class SampleStore:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def open_read(self, _key):
        return BytesIO(self.data)


@pytest.mark.parametrize("name", FIXTURE_DIGESTS)
def test_only_exact_synthetic_pdf_bytes_are_converted(name):
    sample = (Path(__file__).resolve().parents[1] / "fixtures/invoices" / f"{name}.pdf").read_bytes()
    key = uuid4()
    assert convert_demo_fixture(SampleStore(sample), key, "application/pdf") == ConvertedDocument(name)
    for modified in (sample + b" ", sample + b"x" * 4096, sample[1:]):
        assert convert_demo_fixture(SampleStore(modified), key, "application/pdf") == ConversionFailure(
            ConversionFailureCode.DEMO_SAMPLE_REQUIRED,
        )
    assert convert_demo_fixture(SampleStore(sample), key, "image/png") == ConversionFailure(
        ConversionFailureCode.DEMO_SAMPLE_REQUIRED,
    )
