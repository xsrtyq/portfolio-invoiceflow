"""Exercise the real lifespan and upload route before any database acceptance."""

import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pypdfium2
from fastapi.testclient import TestClient
from PIL import Image
import starlette.formparsers

from app.application.intake import AcceptedInvoice
from app.main import app


def _multipart(payload: bytes, media_type: str = "image/png") -> bytes:
    return (b'--bounds\r\nContent-Disposition: form-data; name="document"; filename="invoice"\r\n'
            + f"Content-Type: {media_type}\r\n\r\n".encode() + payload + b"\r\n--bounds--\r\n")


def _png(width: int = 2, height: int = 2) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, height)).save(output, format="PNG")
    return output.getvalue()


def _pdf() -> bytes:
    output = BytesIO()
    with pypdfium2.PdfDocument.new() as document:
        for _ in range(2):
            document.new_page(10, 10).close()
        document.save(output)
    return output.getvalue()


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", "postgresql+psycopg://unused:unused@127.0.0.1:1/unused?connect_timeout=1")
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", "http://localhost:5173")
    files = []
    original = starlette.formparsers.SpooledTemporaryFile

    def tracked_file(*args, **kwargs):
        handle = original(*args, **kwargs)
        files.append(handle)
        return handle

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", tracked_file)
    return tmp_path, files


def _authenticate_and_observe(monkeypatch):
    app.state.session_security = SimpleNamespace(
        cookie_name="test-session", authenticate_mutation=lambda *_: object(),
    )
    reached = []

    def accepted(**kwargs):
        reached.append(kwargs["preflight"])
        return AcceptedInvoice(uuid4(), uuid4(), uuid4(), '"test-etag"')

    monkeypatch.setattr(app.state.invoice_intake_service, "_precheck_before_finalize", accepted)
    return reached


async def _send_chunks(body, *, content_length=None, interrupt=False):
    """ASGI receive exposes whether the route consumed the complete body."""
    offset = 0
    messages = []
    headers = [
        (b"content-type", b"multipart/form-data; boundary=bounds"),
        (b"origin", b"http://localhost:5173"),
        (b"x-csrf-token", b"x" * 32),
        (b"x-idempotency-key", str(uuid4()).encode()),
    ]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))

    async def receive():
        nonlocal offset
        if interrupt and offset:
            return {"type": "http.disconnect"}
        chunk = body[offset:offset + 8192]
        offset += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": offset < len(body)}

    async def send(message):
        messages.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/api/v1/invoices",
             "raw_path": b"/api/v1/invoices", "query_string": b"", "root_path": "",
             "headers": headers, "server": ("testserver", 80), "client": ("127.0.0.1", 1)}
    await app(scope, receive, send)
    return offset, messages


@pytest.mark.parametrize("content_length", [None, 1])
def test_limit_applies_before_entire_multipart_is_spooled(runtime, monkeypatch, content_length):
    tmp_path, files = runtime
    monkeypatch.setenv("INVOICEFLOW_UPLOAD_MAX_BYTES", "16384")
    body = _multipart(b"x" * 128_000)
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        received, messages = asyncio.run(_send_chunks(body, content_length=content_length))
    assert messages[0]["status"] == 413
    assert b'"code":"FILE_LIMIT"' in messages[1]["body"]
    assert received < len(body)
    assert not reached
    assert files and all(handle.closed for handle in files)
    assert not list((tmp_path / "documents").rglob("*.part"))


@pytest.mark.parametrize(("env_name", "value", "payload", "media_type", "code"), [
    ("UPLOAD_MAX_BYTES", "16", _png(), "image/png", "FILE_LIMIT"),
    ("PDF_PAGE_LIMIT", "1", _pdf(), "application/pdf", "PAGE_LIMIT"),
    ("RASTER_PIXEL_LIMIT", "3", _png(), "image/png", "PIXEL_LIMIT"),
    ("RASTER_MAX_SIDE", "1", _png(), "image/png", "PIXEL_LIMIT"),
])
def test_runtime_limits_reach_real_intake(runtime, monkeypatch, env_name, value, payload, media_type, code):
    tmp_path, files = runtime
    monkeypatch.setenv(f"INVOICEFLOW_{env_name}", value)
    with TestClient(app) as client:
        reached = _authenticate_and_observe(monkeypatch)
        response = client.post("/api/v1/invoices", headers={"Origin": "http://localhost:5173",
            "X-CSRF-Token": "x" * 32, "X-Idempotency-Key": str(uuid4())},
            files={"document": ("invoice", payload, media_type)})
    assert response.status_code == 413
    assert response.json()["code"] == code
    assert not reached
    assert all(handle.closed for handle in files)
    assert not list((tmp_path / "documents").rglob("*.part"))


def test_full_upload_is_accepted_once_without_double_acquiring_capacity(runtime, monkeypatch):
    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        received, messages = asyncio.run(_send_chunks(_multipart(_png())))
    assert messages[0]["status"] == 202
    assert len(reached) == 1
    assert received == len(_multipart(_png()))
    assert all(handle.closed for handle in runtime[1])


def test_capacity_is_reserved_before_any_body_consumption(runtime, monkeypatch):
    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        with app.state.invoice_intake_service.admit_upload():
            received, messages = asyncio.run(_send_chunks(_multipart(_png())))
        assert messages[0]["status"] == 429
        assert received == 0
        assert not reached
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202


def test_disconnect_and_truncated_multipart_close_spools_and_release_slot(runtime, monkeypatch):
    from starlette.requests import ClientDisconnect

    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        with pytest.raises(ClientDisconnect):
            asyncio.run(_send_chunks(_multipart(b"x" * 20_000), interrupt=True))
        _, messages = asyncio.run(_send_chunks(_multipart(_png())[:-16]))
        assert messages[0]["status"] == 400
        assert not reached
        assert all(handle.closed for handle in runtime[1])
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202


@pytest.mark.parametrize("operation", ["create", "write", "seek", "close"])
def test_spool_io_errors_use_safe_storage_envelope_and_release_capacity(runtime, monkeypatch, operation):
    import json

    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        tracked_factory = starlette.formparsers.SpooledTemporaryFile

        def failing_factory(*args, **kwargs):
            if operation == "create":
                raise OSError("sensitive local path must never be returned")
            handle = tracked_factory(*args, **kwargs)
            original_method = getattr(handle, operation)

            def fail(*args, **kwargs):
                if operation == "close":
                    original_method(*args, **kwargs)
                raise OSError("sensitive local path must never be returned")

            monkeypatch.setattr(handle, operation, fail)
            return handle

        with monkeypatch.context() as fault:
            fault.setattr(starlette.formparsers, "SpooledTemporaryFile", failing_factory)
            _, messages = asyncio.run(_send_chunks(_multipart(_png())))
        assert messages[0]["status"] == 503
        body = json.loads(messages[1]["body"])
        assert body["code"] == "STORAGE_UNAVAILABLE"
        assert body["retry"] == {"disposition": "retry_after", "retry_after_seconds": 1}
        assert "sensitive" not in messages[1]["body"].decode()
        assert len(reached) == (1 if operation == "close" else 0)
        assert all(handle.closed for handle in runtime[1])
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202


def test_preflight_io_error_uses_storage_envelope_and_releases_capacity(runtime, monkeypatch):
    import json

    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        original_open = Path.open

        def fail_part_open(path, *args, **kwargs):
            if path.suffix == ".part":
                raise OSError("sensitive local path must never be returned")
            return original_open(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "open", fail_part_open)
            _, messages = asyncio.run(_send_chunks(_multipart(_png())))
        assert messages[0]["status"] == 503
        assert json.loads(messages[1]["body"])["code"] == "STORAGE_UNAVAILABLE"
        assert "sensitive" not in messages[1]["body"].decode()
        assert not reached
        assert all(handle.closed for handle in runtime[1])
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202


def test_oversized_multipart_boundary_is_invalid_field_not_internal_error(runtime, monkeypatch):
    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app) as client:
        reached = _authenticate_and_observe(monkeypatch)
        response = client.post("/api/v1/invoices", headers={
            "Origin": "http://localhost:5173", "X-CSRF-Token": "x" * 32,
            "X-Idempotency-Key": str(uuid4()),
            "Content-Type": "multipart/form-data; boundary=" + "a" * 257,
        }, content=b"")
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_FIELD"
        assert not reached
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202


def test_raster_filesystem_read_failure_is_storage_unavailable(runtime, monkeypatch):
    import errno
    import json

    with TestClient(app):
        reached = _authenticate_and_observe(monkeypatch)
        original_open = Path.open

        def unreadable_part(path, mode="r", *args, **kwargs):
            if path.suffix == ".part" and mode == "rb":
                raise PermissionError(errno.EACCES, "sensitive storage path")
            return original_open(path, mode, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "open", unreadable_part)
            _, messages = asyncio.run(_send_chunks(_multipart(_png())))
        assert messages[0]["status"] == 503
        assert json.loads(messages[1]["body"])["code"] == "STORAGE_UNAVAILABLE"
        assert not reached
        assert not list((runtime[0] / "documents").rglob("*.part"))


def test_disconnect_with_close_failure_preserves_disconnect(runtime, monkeypatch):
    from starlette.requests import ClientDisconnect

    monkeypatch.setenv("INVOICEFLOW_CONCURRENT_UPLOAD_LIMIT", "1")
    with TestClient(app):
        _authenticate_and_observe(monkeypatch)
        factory = starlette.formparsers.SpooledTemporaryFile

        def close_fails(*args, **kwargs):
            handle = factory(*args, **kwargs)
            original_close = handle.close

            def fail():
                original_close()
                raise OSError("close failure")

            monkeypatch.setattr(handle, "close", fail)
            return handle

        with monkeypatch.context() as fault:
            fault.setattr(starlette.formparsers, "SpooledTemporaryFile", close_fails)
            with pytest.raises(ClientDisconnect):
                asyncio.run(_send_chunks(_multipart(b"x" * 20_000), interrupt=True))
        assert all(handle.closed for handle in runtime[1])
        _, following = asyncio.run(_send_chunks(_multipart(_png())))
        assert following[0]["status"] == 202
