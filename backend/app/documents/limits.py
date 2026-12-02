"""Frozen P0 intake limits and a small in-process upload admission guard."""

from __future__ import annotations

from dataclasses import dataclass
from threading import BoundedSemaphore


@dataclass(frozen=True, slots=True)
class IntakeLimits:
    """Limits that may be narrowed by startup configuration, never widened."""

    max_bytes: int = 5 * 1024 * 1024
    max_pdf_pages: int = 5
    max_raster_pixels: int = 12_000_000
    max_raster_side: int = 6_000
    max_concurrent_streams: int = 10

    def __post_init__(self) -> None:
        if (
            self.max_bytes < 1
            or self.max_pdf_pages < 1
            or self.max_raster_pixels < 1
            or self.max_raster_side < 1
            or self.max_concurrent_streams < 1
        ):
            raise ValueError("intake limits must be positive")


DEFAULT_INTAKE_LIMITS = IntakeLimits()


class UploadAdmission:
    """Reject excess in-process streams without becoming durable work authority."""

    def __init__(self, maximum: int = DEFAULT_INTAKE_LIMITS.max_concurrent_streams) -> None:
        if maximum < 1:
            raise ValueError("maximum must be positive")
        self._semaphore = BoundedSemaphore(maximum)

    def acquire(self) -> None:
        if not self._semaphore.acquire(blocking=False):
            raise UploadCapacityError()

    def release(self) -> None:
        self._semaphore.release()


class UploadCapacityError(RuntimeError):
    """Raised when the P0 concurrent streaming cap is exhausted."""

    code = "UPLOAD_CAPACITY"

    def __init__(self) -> None:
        super().__init__(self.code)
