"""Streaming, fail-closed validation for retained invoice source documents."""

from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import pypdfium2
from PIL import Image

from app.documents.limits import DEFAULT_INTAKE_LIMITS, IntakeLimits, UploadAdmission

_PDF_MAGIC = b"%PDF-"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_CONTENT_TYPES = {
    "pdf": "application/pdf",
    "jpeg": "image/jpeg",
    "png": "image/png",
}
_JPEG_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}


class PreflightError(RuntimeError):
    """A stable rejection category that never exposes document content or paths."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """Validated temporary asset metadata; only this result may be finalized."""

    temporary_path: Path
    media_type: str
    byte_size: int
    sha256: str
    page_count: int | None = None
    width: int | None = None
    height: int | None = None


def stream_to_temporary(
    source: BinaryIO,
    temporary_path: Path,
    *,
    declared_media_type: str | None = None,
    limits: IntakeLimits = DEFAULT_INTAKE_LIMITS,
    admission: UploadAdmission | None = None,
    chunk_size: int = 64 * 1024,
) -> PreflightResult:
    """Stream one request to disk, validate it, and remove invalid temporary data."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")

    if admission is not None:
        admission.acquire()
    try:
        return _stream_to_temporary(
            source,
            temporary_path,
            declared_media_type=declared_media_type,
            limits=limits,
            chunk_size=chunk_size,
        )
    finally:
        if admission is not None:
            admission.release()


def _stream_to_temporary(
    source: BinaryIO,
    temporary_path: Path,
    *,
    declared_media_type: str | None,
    limits: IntakeLimits,
    chunk_size: int,
) -> PreflightResult:
    temporary_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    byte_size = 0
    header = bytearray()
    try:
        with temporary_path.open("xb") as destination:
            while chunk := source.read(chunk_size):
                if not isinstance(chunk, bytes):
                    raise TypeError("source must return bytes")
                byte_size += len(chunk)
                if byte_size > limits.max_bytes:
                    raise PreflightError("FILE_LIMIT")
                digest.update(chunk)
                if len(header) < 32:
                    header.extend(chunk[: 32 - len(header)])
                destination.write(chunk)
            destination.flush()
            os.fsync(destination.fileno())

        media_kind = _media_kind(bytes(header))
        media_type = _CONTENT_TYPES[media_kind]
        if declared_media_type is not None and declared_media_type.lower().split(";", 1)[0].strip() != media_type:
            raise PreflightError("CONTENT_TYPE_MISMATCH")
        if media_kind == "pdf":
            page_count = _validate_pdf(temporary_path, limits)
            return PreflightResult(temporary_path, media_type, byte_size, digest.hexdigest(), page_count=page_count)
        width, height = _raster_dimensions(temporary_path, media_kind)
        _validate_raster_limits(width, height, limits)
        return PreflightResult(temporary_path, media_type, byte_size, digest.hexdigest(), width=width, height=height)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def _media_kind(header: bytes) -> str:
    if header.startswith(_PDF_MAGIC):
        return "pdf"
    if header.startswith(_PNG_MAGIC):
        return "png"
    if header.startswith(_JPEG_MAGIC):
        return "jpeg"
    raise PreflightError("UNSUPPORTED_MEDIA")


def _validate_pdf(path: Path, limits: IntakeLimits) -> int:
    if _contains_pdf_encryption_marker(path):
        raise PreflightError("ENCRYPTED_PDF")
    try:
        document = pypdfium2.PdfDocument(str(path))
        try:
            page_count = len(document)
        finally:
            document.close()
    except PreflightError:
        raise
    except Exception as error:
        if _contains_pdf_encryption_marker(path):
            raise PreflightError("ENCRYPTED_PDF") from error
        raise PreflightError("MALFORMED_DOCUMENT") from error
    if page_count > limits.max_pdf_pages:
        raise PreflightError("PAGE_LIMIT")
    return page_count


def _contains_pdf_encryption_marker(path: Path) -> bool:
    previous = b""
    with path.open("rb") as source:
        while chunk := source.read(64 * 1024):
            if b"/Encrypt" in previous + chunk:
                return True
            previous = chunk[-7:]
    return False


def _raster_dimensions(path: Path, media_kind: str) -> tuple[int, int]:
    try:
        with path.open("rb") as source:
            if media_kind == "png":
                header = source.read(24)
                if len(header) != 24 or header[12:16] != b"IHDR":
                    raise ValueError("invalid PNG header")
                dimensions = struct.unpack(">II", header[16:24])
            else:
                dimensions = _jpeg_dimensions(source)
        with Image.open(path) as image:
            image.verify()
        return dimensions
    except OSError as error:
        # Pillow reports malformed content using OSError without an OS errno.
        # Real filesystem failures must retain their storage classification.
        if error.errno is not None or isinstance(error, (PermissionError, FileNotFoundError)):
            raise
        raise PreflightError("MALFORMED_DOCUMENT") from error
    except (ValueError, struct.error, Image.DecompressionBombError) as error:
        raise PreflightError("MALFORMED_DOCUMENT") from error


def _jpeg_dimensions(source: BinaryIO) -> tuple[int, int]:
    if source.read(2) != b"\xff\xd8":
        raise ValueError("invalid JPEG header")
    while True:
        marker_prefix = source.read(1)
        while marker_prefix == b"\xff":
            marker_prefix = source.read(1)
        if not marker_prefix:
            raise ValueError("missing JPEG frame")
        marker = marker_prefix[0]
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        segment_size_bytes = source.read(2)
        if len(segment_size_bytes) != 2:
            raise ValueError("truncated JPEG segment")
        segment_size = struct.unpack(">H", segment_size_bytes)[0]
        if segment_size < 2:
            raise ValueError("invalid JPEG segment")
        if marker in _JPEG_SOF_MARKERS:
            frame = source.read(5)
            if len(frame) != 5:
                raise ValueError("truncated JPEG frame")
            height, width = struct.unpack(">HH", frame[1:5])
            if width < 1 or height < 1:
                raise ValueError("invalid JPEG dimensions")
            return width, height
        source.seek(segment_size - 2, os.SEEK_CUR)


def _validate_raster_limits(width: int, height: int, limits: IntakeLimits) -> None:
    if width > limits.max_raster_side or height > limits.max_raster_side or width * height > limits.max_raster_pixels:
        raise PreflightError("PIXEL_LIMIT")
