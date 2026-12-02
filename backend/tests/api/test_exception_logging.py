"""The real Uvicorn error outlet receives only safe HTTP failure diagnostics."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, sleep
from uuid import UUID

import httpx
import pytest

from isolated_postgres import require_test_database_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
SERVER = """
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import DataError, OperationalError
import uvicorn

from app.main import app
from app.security.sessions import SessionSecurityService


def database_failure(self, *, operator_identifier, **_kwargs):
    if operator_identifier == "synthetic-unavailable-test":
        raise OperationalError(None, None, OSError("synthetic-connection-marker"))
    if operator_identifier == "synthetic-driver-test":
        with app.state.database_engine.connect() as connection:
            connection.execute(text("SELECT CAST(:value AS INTEGER)"), {"value": "synthetic-driver-value"})
    try:
        raise ValueError("synthetic-cause-marker")
    except ValueError as cause:
        raise DataError(
            "synthetic-statement-marker", {"value": "synthetic-param-marker"},
            RuntimeError("synthetic-driver-marker"),
        ) from cause


SessionSecurityService.login = database_failure


def health_failure(_evidence):
    raise RuntimeError("synthetic-health-marker")


app.state.health_service.project = health_failure


@app.get("/api/v10/test-failure")
def non_product_failure():
    raise RuntimeError("synthetic-non-product-marker")


@app.get("/test/interrupted-stream")
def interrupted_stream():
    async def chunks():
        yield b"first chunk"
        raise RuntimeError("synthetic-stream-marker")

    return StreamingResponse(chunks(), media_type="text/plain")


uvicorn.run("app.main:app", host="127.0.0.1", port=0)
"""


def _server_origin(log: Path, process: subprocess.Popen) -> str:
    deadline = monotonic() + 20
    while process.poll() is None and monotonic() < deadline:
        if match := re.search(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", log.read_text(encoding="utf-8")):
            return match[1]
        sleep(0.05)
    pytest.fail(f"Uvicorn did not start: {log.read_text(encoding='utf-8')}")


def _assert_safe_envelope(failure: httpx.Response, supplied_request_id: str) -> str:
    assert failure.status_code == 500
    assert failure.headers["Content-Type"] == "application/json"
    request_id = failure.headers["X-Request-ID"]
    assert str(UUID(request_id)) == request_id
    assert request_id != supplied_request_id
    assert failure.json() == {
        "code": "INTERNAL_ERROR",
        "message": "An unexpected error occurred.",
        "request_id": request_id,
        "field_errors": [],
        "retry": {"disposition": "none", "retry_after_seconds": None},
        "current_etag": None,
    }
    assert "retry-after" not in failure.headers
    assert "set-cookie" not in failure.headers
    return request_id


@pytest.mark.parametrize("database_kind", ["chained-error", "postgres-driver"])
def test_uvicorn_logs_correlated_safe_failures_and_aborts_an_interrupted_stream(
    tmp_path: Path, database_kind: str,
) -> None:
    stdout = tmp_path / "stdout.log"
    stderr = tmp_path / "stderr.log"
    env = {
        **os.environ,
        "INVOICEFLOW_DOCUMENT_STORE_ROOT": str(tmp_path / "documents"),
        "PYTHONIOENCODING": "utf-8",
    }
    if database_kind == "postgres-driver":
        env["DATABASE_URL"] = require_test_database_url()
    operator_identifier = "synthetic-driver-test" if database_kind == "postgres-driver" else "synthetic-chain-test"
    supplied_request_id = "123e4567-e89b-12d3-a456-426614174000"
    with stdout.open("w", encoding="utf-8") as output, stderr.open("w", encoding="utf-8") as errors:
        with subprocess.Popen(
            [sys.executable, "-B", "-c", SERVER], cwd=BACKEND_ROOT, env=env, stdout=output, stderr=errors,
        ) as process:
            try:
                with httpx.Client(base_url=_server_origin(stderr, process), trust_env=False) as client:
                    failure = client.post(
                        "/api/v1/session/login",
                        json={"operator_identifier": operator_identifier, "password": "synthetic-password"},
                        headers={"X-Request-ID": supplied_request_id},
                    )
                    login_request_id = _assert_safe_envelope(failure, supplied_request_id)
                    health = client.get("/health", headers={"X-Request-ID": supplied_request_id})
                    health_request_id = _assert_safe_envelope(health, supplied_request_id)
                    other = client.get("/api/v10/test-failure")
                    assert other.status_code == 500
                    assert other.text == "Internal Server Error"
                    invalid = client.post("/api/v1/session/login", json={})
                    assert invalid.status_code == 400
                    assert invalid.json()["code"] == "INVALID_FIELD"
                    unavailable = client.post("/api/v1/session/login", json={
                        "operator_identifier": "synthetic-unavailable-test", "password": "synthetic-password",
                    })
                    assert unavailable.status_code == 503
                    assert unavailable.json()["code"] == "DATABASE_UNAVAILABLE"
                    assert "retry-after" not in unavailable.headers
                    with client.stream("GET", "/test/interrupted-stream") as stream:
                        assert stream.status_code == 200
                        assert "x-request-id" not in stream.headers
                        chunks = stream.iter_raw()
                        assert next(chunks) == b"first chunk"
                        with pytest.raises(httpx.RemoteProtocolError):
                            next(chunks)
                    assert client.get("/").status_code == 200
            finally:
                process.terminate()
                process.wait(timeout=10)

    server_errors = stderr.read_text(encoding="utf-8")
    assert "synthetic-" not in server_errors
    assert "synthetic-" not in stdout.read_text(encoding="utf-8")
    assert "Traceback" not in server_errors
    assert "Exception in ASGI application" not in server_errors
    assert supplied_request_id not in server_errors
    events = [json.loads(line) for line in server_errors.splitlines() if line.startswith("{")]
    assert len(events) == 4
    database, health, non_product, stream = events
    for event in events:
        assert set(event) == {"timestamp", "level", "service", "event_name", "request_id", "error_category", "result"}
        assert event["level"] == "ERROR"
        assert event["event_name"] == "http_request_failed"
        assert event["result"] == "failure"
        assert str(UUID(event["request_id"])) == event["request_id"]
    assert database["error_category"] == "DATABASE_ERROR"
    assert database["request_id"] == login_request_id
    assert health["request_id"] == health_request_id
    assert non_product["request_id"] == other.headers["X-Request-ID"]
    assert all(event["error_category"] == "UNEXPECTED_ERROR" for event in (health, non_product, stream))
    assert len({event["request_id"] for event in events}) == len(events)
