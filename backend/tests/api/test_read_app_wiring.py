from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
import socket
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine
from app.api.schemas.invoices import ErrorResponse
from app.core.config import ConfigurationError
from app.documents.local_volume import LocalVolume
from app.main import app
from app.persistence.models.core import invoice, operator_account, session, workspace
from app.security.passwords import hash_password


@pytest.fixture(scope="module")
def engine():
    with migrated_engine() as value:
        yield value


@pytest.fixture
def app_client(engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    workspace_id, operator_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(workspace).values(id=workspace_id, slug=str(workspace_id)))
        connection.execute(sa.insert(operator_account).values(
            id=operator_id,
            workspace_id=workspace_id,
            login_name="test-operator",
            password_hash=hash_password("synthetic-test-password"),
        ))
    monkeypatch.setenv("INVOICEFLOW_AUTH_WORKSPACE_SLUG", str(workspace_id))
    monkeypatch.setenv("INVOICEFLOW_AUTH_ALLOWED_ORIGINS", "https://testserver")
    monkeypatch.setenv("INVOICEFLOW_AUTH_COOKIE_MODE", "https")
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
    # The test exercises actual upload logic and PostgreSQL, with only the
    # directory fsync substituted because Windows cannot fsync the directory.
    monkeypatch.setattr("app.main.LocalVolume", lambda root: LocalVolume(root, directory_sync=lambda _: None))
    with TestClient(app, base_url="https://testserver") as client:
        yield client, workspace_id, operator_id


def _login(client: TestClient) -> str:
    response = client.post(
        "/api/v1/session/login",
        headers={"Origin": "https://testserver"},
        json={"operator_identifier": "test-operator", "password": "synthetic-test-password"},
    )
    assert response.status_code == 200
    return response.json()["csrf_token"]


def _upload(client: TestClient, csrf: str):
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format="PNG")
    return client.post(
        "/api/v1/invoices",
        headers={"Origin": "https://testserver", "X-CSRF-Token": csrf, "X-Idempotency-Key": str(uuid4())},
        files={"document": ("test.png", image.getvalue(), "image/png")},
    )


def _session_state(engine, operator_id: UUID):
    with engine.connect() as connection:
        return connection.execute(
            sa.select(session.c.csrf_digest, session.c.idle_expires_at, session.c.absolute_expires_at)
            .where(session.c.operator_id == operator_id, session.c.revoked_at.is_(None))
        ).one()


@pytest.mark.parametrize("value", [None, "", "too-short", " " * 32])
def test_real_startup_rejects_missing_or_invalid_signing_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("INVOICEFLOW_READ_CURSOR_SIGNING_KEY", raising=False)
    else:
        monkeypatch.setenv("INVOICEFLOW_READ_CURSOR_SIGNING_KEY", value)
    storage = tmp_path / "documents"
    monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(storage))
    with pytest.raises(ConfigurationError, match="^invalid runtime configuration$"):
        with TestClient(app):
            pass
    assert not storage.exists()


def test_reads_preserve_csrf_and_real_upload_accepts_refreshed_token(app_client, engine) -> None:
    client, workspace_id, operator_id = app_client
    login_csrf = _login(client)
    refreshed = client.get("/api/v1/session")
    assert refreshed.status_code == 200
    refreshed_csrf = refreshed.json()["csrf_token"]
    assert refreshed_csrf != login_csrf
    session_before = _session_state(engine, operator_id)

    for path in (
        "/api/v1/invoices", "/api/v1/dashboard/summary", "/api/v1/review-queue", "/api/v1/automation-runs",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "csrf_token" not in response.json()
        if path == "/api/v1/dashboard/summary":
            assert response.json()["extraction_evidence_state"] != "credentialed_verified"
            assert response.json()["sheets_evidence_state"] != "verified"
    session_after = _session_state(engine, operator_id)
    assert session_after.csrf_digest == session_before.csrf_digest
    assert session_after.idle_expires_at > session_before.idle_expires_at
    assert session_after.absolute_expires_at == session_before.absolute_expires_at
    rejected = _upload(client, login_csrf)
    assert rejected.status_code == 403
    assert ErrorResponse.model_validate(rejected.json()).code == "CSRF_INVALID"
    uploaded = _upload(client, refreshed_csrf)
    assert uploaded.status_code == 202
    assert uploaded.headers["etag"]
    invoice_id = UUID(uploaded.json()["invoice_id"])
    with engine.connect() as connection:
        actual_workspace = connection.execute(
            sa.select(invoice.c.workspace_id).where(invoice.c.id == invoice_id)
        ).scalar_one()
    assert actual_workspace == workspace_id
    document = client.get(f"/api/v1/invoices/{invoice_id}/document")
    assert document.status_code == 200
    assert document.headers["content-type"] == "image/png"
    assert document.headers["cache-control"] == "private, no-store"
    assert document.headers["x-content-type-options"] == "nosniff"
    assert document.headers["content-disposition"] == "inline"
    assert document.content.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("inactive_reason", ["idle", "absolute", "revoked", "disabled_operator"])
def test_real_reads_apply_existing_session_revocation_and_expiry(app_client, engine, inactive_reason: str) -> None:
    client, _, operator_id = app_client
    missing = client.get("/api/v1/review-queue")
    assert missing.status_code == 401
    assert ErrorResponse.model_validate(missing.json()).code == "SESSION_REQUIRED"
    _login(client)
    now = datetime.now(UTC)
    with engine.begin() as connection:
        if inactive_reason == "disabled_operator":
            connection.execute(sa.update(operator_account).where(operator_account.c.id == operator_id).values(active=False))
        else:
            values = {
                "idle": {"created_at": now - timedelta(hours=9), "idle_expires_at": now - timedelta(seconds=1)},
                "absolute": {"created_at": now - timedelta(hours=25), "absolute_expires_at": now - timedelta(seconds=1), "idle_expires_at": now - timedelta(minutes=1)},
                "revoked": {"revoked_at": now},
            }[inactive_reason]
            connection.execute(sa.update(session).where(session.c.operator_id == operator_id).values(**values))
    expired = client.get("/api/v1/review-queue")
    assert expired.status_code == 401
    error = ErrorResponse.model_validate(expired.json())
    assert error.code == "SESSION_EXPIRED"
    assert error.retry.disposition == "reauthenticate"


def test_read_parameters_use_frozen_error_envelopes(app_client) -> None:
    client, _, _ = app_client
    _login(client)
    for path in ("/api/v1/invoices", "/api/v1/review-queue", "/api/v1/automation-runs"):
        invalid = client.get(path, params={"page_size": "synthetic-invalid-input"})
        assert invalid.status_code == 400
        assert ErrorResponse.model_validate(invalid.json()).code == "INVALID_FILTER"
        assert "synthetic-invalid-input" not in invalid.text
    for path, code in (
        ("/api/v1/invoices/not-an-id", "INVOICE_NOT_FOUND"),
        ("/api/v1/automation-runs/not-an-id", "RUN_NOT_FOUND"),
    ):
        invalid = client.get(path)
        assert invalid.status_code == 404
        assert ErrorResponse.model_validate(invalid.json()).code == code
        assert "not-an-id" not in invalid.text


def test_dashboard_maps_unreachable_database_to_safe_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        monkeypatch.setenv(
            "INVOICEFLOW_DATABASE_URL",
            f"postgresql://synthetic_user@127.0.0.1:{port}/unreachable_test?connect_timeout=1",
        )
        monkeypatch.setenv("INVOICEFLOW_DOCUMENT_STORE_ROOT", str(tmp_path / "documents"))
        monkeypatch.setenv("INVOICEFLOW_AUTH_COOKIE_MODE", "https")
        with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as client:
            client.cookies.set("__Host-invoiceflow_session", "synthetic-opaque-cookie")
            response = client.get("/api/v1/dashboard/summary")
    assert response.status_code == 503
    assert ErrorResponse.model_validate(response.json()).code == "DATABASE_UNAVAILABLE"
    assert "synthetic_user" not in response.text
    assert "unreachable_test" not in response.text
