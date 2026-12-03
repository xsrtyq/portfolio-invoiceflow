"""Recognize the three checked-in synthetic invoices by exact byte identity."""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID

from app.documents.conversion import ConversionFailure, ConversionFailureCode, ConversionOutcome, ConvertedDocument
from app.documents.local_volume import AssetNotFound, StorageUnavailable
from app.documents.store import DocumentStore


FIXTURE_DIGESTS = {
    "safe": "c74f9ad2a43c9ca499f7b2691a8835271c934756a15d08880b61641762b4f57c",
    "uncertain": "5283b28bc257a2ee0eb9ba08f5a4f41fbc53d410e8e5fe4e4a7b0b44452f354b",
    "duplicate": "8f9804ec757e47ba3c3b8c46c19be210467d2e2809c35f1de20b508dbfd3b61e",
}
_FIXTURE_BYTE_LIMIT = 4096


def convert_demo_fixture(store: DocumentStore, storage_key: UUID, media_type: str) -> ConversionOutcome:
    if media_type != "application/pdf":
        return ConversionFailure(ConversionFailureCode.DEMO_SAMPLE_REQUIRED)
    try:
        with store.open_read(storage_key) as source:
            data = source.read(_FIXTURE_BYTE_LIMIT + 1)
    except AssetNotFound:
        return ConversionFailure(ConversionFailureCode.SOURCE_NOT_RETAINED)
    except (OSError, StorageUnavailable):
        return ConversionFailure(ConversionFailureCode.INTERRUPTED)
    if len(data) <= _FIXTURE_BYTE_LIMIT:
        digest = sha256(data).hexdigest()
        for name, expected in FIXTURE_DIGESTS.items():
            if digest == expected:
                return ConvertedDocument(name)
    return ConversionFailure(ConversionFailureCode.DEMO_SAMPLE_REQUIRED)
