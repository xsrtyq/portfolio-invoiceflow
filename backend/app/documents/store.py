"""The storage port for immutable, UUID-addressed retained documents."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import UUID

from app.documents.preflight import PreflightResult


class DocumentStore(Protocol):
    """A protected store; callers never provide filenames or raw storage paths."""

    def finalize(self, preflight: PreflightResult, asset_id: UUID) -> None: ...

    def open_read(self, asset_id: UUID) -> BinaryIO: ...

    def delete(self, asset_id: UUID) -> bool: ...

    def delete_managed_artifact(self, asset_id: UUID, *, include_staging: bool = True) -> None: ...

    def cleanup_orphans(
        self, referenced_asset_ids: Iterable[UUID], *, now: datetime | None = None,
        include_staging: bool = False, is_registered: Callable[[UUID], bool] | None = None,
    ) -> tuple[UUID, ...]: ...

    def protect_upload(self, asset_id: UUID) -> AbstractContextManager[None]: ...

    def temporary_path(self, request_id: UUID) -> Path: ...
