"""Exercise database outage classification at the mounted read boundary."""

from types import SimpleNamespace
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.documents.local_volume import StorageUnavailable
from app.main import app


IDENTITY = UUID("1159114a-e951-4d3e-b1d1-1c99283f62af")
INVOICE = f"/invoices/{IDENTITY}"
READS = (
    ("/invoices", "list_invoices"),
    (INVOICE, "get_invoice"),
    (f"{INVOICE}/history", "list_history"),
    (f"{INVOICE}/document", "document_asset"),
    ("/review-queue", "list_review_queue"),
    ("/automation-runs", "list_runs"),
    (f"/automation-runs/{IDENTITY}", "get_run"),
    (f"{INVOICE}/effects/fixture", "get_effect"),
    ("/dashboard/summary", "dashboard"),
)


def fail_with(error):
    def fail(*args, **kwargs):
        raise error

    return fail


def setup_read(monkeypatch, projection, authenticate=lambda _: IDENTITY):
    monkeypatch.setattr(app.state, "read_projection_service", SimpleNamespace(**projection), raising=False)
    monkeypatch.setattr(app.state, "session_security", SimpleNamespace(
        cookie_name="__Host-invoiceflow_session", authenticate_read=authenticate,
    ), raising=False)


def assert_database_unavailable(response):
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert UUID(body.pop("request_id")).version == 4
    assert body == {
        "code": "DATABASE_UNAVAILABLE",
        "message": "database is unavailable",
        "field_errors": [],
        "retry": {"disposition": "none", "retry_after_seconds": None},
        "current_etag": None,
    }
    assert "Retry-After" not in response.headers
    assert "Set-Cookie" not in response.headers


@pytest.mark.parametrize(("path", "query"), READS)
@pytest.mark.parametrize("stage", ("authenticate", "projection"))
def test_read_connection_failure_is_structured(monkeypatch, path, query, stage):
    fault = fail_with(OperationalError("synthetic private statement", {"secret": "synthetic parameter"},
                                      psycopg.OperationalError("synthetic private diagnostics")))
    if stage == "authenticate":
        setup_read(monkeypatch, {}, authenticate=fault)
    else:
        setup_read(monkeypatch, {query: fault})

    response = TestClient(app, raise_server_exceptions=False).get(f"/api/v1{path}")

    assert_database_unavailable(response)


@pytest.mark.parametrize(("driver_error", "invalidated", "unavailable"), (
    (psycopg.errors.ConnectionFailure, False, True),
    (psycopg.errors.AdminShutdown, False, True),
    (psycopg.errors.CrashShutdown, False, True),
    (psycopg.errors.CannotConnectNow, False, True),
    (psycopg.OperationalError, True, True),
    (psycopg.errors.LockNotAvailable, False, False),
    (psycopg.errors.QueryCanceled, False, False),
))
def test_read_classifies_only_database_availability(monkeypatch, driver_error, invalidated, unavailable):
    fault = OperationalError(None, None, driver_error("synthetic driver diagnostic"), connection_invalidated=invalidated)
    setup_read(monkeypatch, {"list_invoices": fail_with(fault)})
    client = TestClient(app)

    if unavailable:
        assert_database_unavailable(client.get("/api/v1/invoices"))
    else:
        with pytest.raises(OperationalError) as raised:
            client.get("/api/v1/invoices")
        assert raised.value is fault


def test_document_storage_failure_keeps_its_error_code(monkeypatch):
    setup_read(monkeypatch, {"document_asset": lambda *_: {"id": "fixture", "media_type": "application/pdf"}})
    monkeypatch.setattr(app.state, "document_store", SimpleNamespace(
        open_read=fail_with(StorageUnavailable("synthetic private storage locator")),
    ), raising=False)

    response = TestClient(app).get(f"/api/v1{INVOICE}/document")

    assert response.status_code == 503
    assert response.json()["code"] == "STORAGE_UNAVAILABLE"
    assert "synthetic private storage locator" not in response.text
