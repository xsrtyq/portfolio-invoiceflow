"""Provider port for bounded invoice extraction."""

from __future__ import annotations

from typing import Protocol

from app.providers.extraction.schema import ExtractionFailure, ExtractionInput, ExtractionSuccess


class ExtractionProvider(Protocol):
    """Async provider boundary; implementations must return the strict envelope."""

    async def extract(self, request: ExtractionInput) -> ExtractionSuccess | ExtractionFailure:
        """Extract invoice-level values from already converted bounded content."""


ExtractionProviderPort = ExtractionProvider
ExtractionProviderProtocol = ExtractionProvider
