"""Bound file bytes while multipart data arrives, before spooling a whole upload."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import sys

from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request
from python_multipart.exceptions import FormParserError

from app.documents.local_volume import StorageUnavailable
from app.documents.preflight import PreflightError


class InvalidUploadForm(ValueError):
    """Malformed multipart request; never return parser diagnostics to clients."""


class _BoundedParser(MultiPartParser):
    def __init__(self, request: Request, max_bytes: int) -> None:
        super().__init__(request.headers, self._bounded_stream(request, max_bytes), max_files=1, max_fields=0)
        self._max_bytes = max_bytes
        self._file_bytes = 0
        self._complete = False

    @staticmethod
    async def _bounded_stream(request: Request, max_bytes: int) -> AsyncIterator[bytes]:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            # Bound multipart headers/preamble as well as the file. Content-Length
            # is not trusted: chunked requests and false lengths take this path.
            if received > max_bytes + 64 * 1024:
                raise PreflightError("FILE_LIMIT")
            yield chunk

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self._file_bytes += end - start
            if self._file_bytes > self._max_bytes:
                raise PreflightError("FILE_LIMIT")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self._complete = True


@asynccontextmanager
async def bounded_upload_form(request: Request, max_bytes: int) -> AsyncIterator[FormData]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise InvalidUploadForm()
    parser = _BoundedParser(request, max_bytes)
    try:
        try:
            form = await parser.parse()
        except OSError as error:
            raise StorageUnavailable() from error
        except (MultiPartException, FormParserError) as error:
            raise InvalidUploadForm() from error
        if not parser._complete:
            raise InvalidUploadForm()
        yield form
    finally:
        # Starlette closes on MultiPartException only. Close on byte-limit,
        # malformed data, disconnect, cancellation and downstream failure too.
        original_error = sys.exc_info()[1]
        close_error = None
        for temporary_file in parser._files_to_close_on_error:
            try:
                temporary_file.close()
            except OSError as error:
                close_error = error
        # Preserve cancellation/disconnection rather than convert an abandoned
        # request into a new response. Other cleanup failures remain observable.
        from asyncio import CancelledError
        from starlette.requests import ClientDisconnect

        if close_error is not None and not isinstance(original_error, (CancelledError, ClientDisconnect)):
            raise StorageUnavailable() from close_error
