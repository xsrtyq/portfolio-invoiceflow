"""Result types for synthetic document conversion."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ConversionFailureCode(StrEnum):
    """Stable, content-free conversion failure categories."""

    TIMEOUT = "CONVERSION_TIMEOUT"
    RESOURCE_LIMIT = "CONVERSION_RESOURCE_LIMIT"
    MALFORMED = "MALFORMED_DOCUMENT"
    DEMO_SAMPLE_REQUIRED = "DEMO_SAMPLE_REQUIRED"
    SOURCE_NOT_RETAINED = "SOURCE_NOT_RETAINED"
    INTERRUPTED = "WORKER_INTERRUPTED"
    FAILED = "CONVERSION_FAILED"

    @property
    def retryable(self) -> bool:
        return self is ConversionFailureCode.INTERRUPTED


@dataclass(frozen=True, slots=True)
class ConvertedDocument:
    """Synthetic fixture marker; publication/fencing remains the caller's job."""

    markdown: str


@dataclass(frozen=True, slots=True)
class ConversionFailure:
    code: ConversionFailureCode

    @property
    def retryable(self) -> bool:
        return self.code.retryable


ConversionOutcome = ConvertedDocument | ConversionFailure
