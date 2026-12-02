from __future__ import annotations

import io
from pathlib import Path

import pytest

from app.documents.limits import IntakeLimits, UploadAdmission, UploadCapacityError
from app.documents.preflight import PreflightError, stream_to_temporary


def _pdf(page_count: int = 1, *, encrypted: bool = False) -> bytes:
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count " + str(page_count).encode() + b" >>"]
    objects.extend(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] >>" for _ in range(page_count))
    body = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, object_body in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(f"{index} 0 obj\n".encode() + object_body + b"\nendobj\n")
    trailer = b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R" + (b" /Encrypt 99 0 R" if encrypted else b"") + b" >>\n"
    xref = len(body)
    body.extend(b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n")
    body.extend(b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:]))
    body.extend(trailer + b"startxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return bytes(body)


def _png(width: int, height: int) -> bytes:
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")

    row = b"\x00" + b"\x00\x00\x00" * width
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00") + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b"")


def test_pdf_is_streamed_hashed_and_kept_as_validated_temporary_file(tmp_path: Path) -> None:
    result = stream_to_temporary(io.BytesIO(_pdf()), tmp_path / "request.part")

    assert result.media_type == "application/pdf"
    assert result.page_count == 1
    assert result.temporary_path.read_bytes() == _pdf()
    assert len(result.sha256) == 64


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        (b"<svg></svg>", "UNSUPPORTED_MEDIA"),
        (b"II*\x00", "UNSUPPORTED_MEDIA"),
        (_pdf(encrypted=True), "ENCRYPTED_PDF"),
        (b"%PDF-not-valid", "MALFORMED_DOCUMENT"),
    ],
)
def test_rejected_content_is_removed(tmp_path: Path, payload: bytes, expected_code: str) -> None:
    temporary_path = tmp_path / "request.part"

    with pytest.raises(PreflightError, match=expected_code):
        stream_to_temporary(io.BytesIO(payload), temporary_path)

    assert not temporary_path.exists()


def test_file_page_and_pixel_limits_are_exact(tmp_path: Path) -> None:
    with pytest.raises(PreflightError, match="FILE_LIMIT"):
        stream_to_temporary(io.BytesIO(b"x" * 6), tmp_path / "file.part", limits=IntakeLimits(max_bytes=5))
    payload = _pdf()
    assert stream_to_temporary(io.BytesIO(payload), tmp_path / "file-ok.part", limits=IntakeLimits(max_bytes=len(payload))).byte_size == len(payload)

    with pytest.raises(PreflightError, match="PAGE_LIMIT"):
        stream_to_temporary(io.BytesIO(_pdf(2)), tmp_path / "pages.part", limits=IntakeLimits(max_pdf_pages=1))
    with pytest.raises(PreflightError, match="PIXEL_LIMIT"):
        stream_to_temporary(io.BytesIO(_png(4, 3)), tmp_path / "pixels.part", limits=IntakeLimits(max_raster_pixels=11))
    result = stream_to_temporary(io.BytesIO(_png(3, 3)), tmp_path / "pixels-ok.part", limits=IntakeLimits(max_raster_pixels=9))
    assert (result.width, result.height) == (3, 3)


def test_media_type_mismatch_and_upload_capacity_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(PreflightError, match="CONTENT_TYPE_MISMATCH"):
        stream_to_temporary(io.BytesIO(_pdf()), tmp_path / "mismatch.part", declared_media_type="image/png")

    admission = UploadAdmission(1)
    admission.acquire()
    with pytest.raises(UploadCapacityError, match="UPLOAD_CAPACITY"):
        stream_to_temporary(io.BytesIO(_pdf()), tmp_path / "capacity.part", admission=admission)
    admission.release()
