from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.routes import session as session_routes
from app.core.config import ConfigurationError, Settings, load_settings
from app.main import app
from app.persistence.models.core import login_attempt, operator_account, session, workspace
from app.security.passwords import hash_password
from app.security.sessions import (
    CsrfInvalidError,
    InvalidCredentialsError,
    LoginRateLimitedError,
    LoginResult,
    OriginNotAllowedError,
    SessionExpiredError,
    SessionProjection,
    SessionSecurityService,
)
from app.security.csrf import token_digest
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
# Configuration-only cases never connect; this address refuses if one ever does.
_UNUSED_DATABASE_URL = "postgresql+psycopg://unused:unused@127.0.0.1:1/unused?connect_timeout=1"


@pytest.fixture(scope="session")
def migrated_database_url() -> str:
    database_url = require_test_database_url()
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=BACKEND_ROOT, env=os.environ | {"DATABASE_URL": database_url},
        check=True, timeout=60,
    )
    return sqlalchemy_url(database_url)


def _own(table: sa.Table, service: SessionSecurityService) -> sa.ColumnElement[bool]:
    """Limit a read to this fixture's workspace: the test database is shared."""
    return table.c.workspace_id == (
        sa.select(workspace.c.id)
        .where(workspace.c.slug == service._settings.auth_workspace_slug)
        .scalar_subquery()
    )


@pytest.fixture
def security_service(
    monkeypatch: pytest.MonkeyPatch, migrated_database_url: str,
) -> SessionSecurityService:
    base_settings = load_settings({"INVOICEFLOW_DATABASE_URL": migrated_database_url})
    settings = base_settings.model_copy(
        update={"auth_workspace_slug": f"session-security-{uuid4().hex}"}
    )
    engine = sa.create_engine(settings.database_url, pool_pre_ping=True)
    workspace_id = uuid4()
    operator_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.insert(workspace).values(id=workspace_id, slug=settings.auth_workspace_slug)
        )
        connection.execute(
            sa.insert(operator_account).values(
                id=operator_id,
                workspace_id=workspace_id,
                login_name="operator",
                password_hash=hash_password("correct-password"),
                active=True,
            )
        )
    monkeypatch.setattr("app.security.sessions.append_audit_event", lambda *args, **kwargs: None)
    service = SessionSecurityService(engine, settings)
    try:
        yield service
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text("DELETE FROM login_attempt WHERE workspace_id = :workspace_id"), {"workspace_id": workspace_id})
            connection.execute(sa.text("DELETE FROM session WHERE workspace_id = :workspace_id"), {"workspace_id": workspace_id})
            connection.execute(sa.text("DELETE FROM audit_event WHERE workspace_id = :workspace_id"), {"workspace_id": workspace_id})
            connection.execute(sa.delete(operator_account).where(operator_account.c.workspace_id == workspace_id))
            connection.execute(sa.delete(workspace).where(workspace.c.id == workspace_id))
        engine.dispose()


def test_login_rotation_and_csrf_reload_persist_only_digests(security_service: SessionSecurityService) -> None:
    first = security_service.login(
        origin="http://localhost:5173",
        operator_identifier="Operator",
        password="correct-password",
        source_ip="127.0.0.1",
    )
    second = security_service.login(
        origin="http://localhost:5173",
        operator_identifier="operator",
        password="correct-password",
        source_ip="127.0.0.1",
    )

    with pytest.raises(SessionExpiredError):
        security_service.get_session(first.cookie_value)
    assert "." not in second.cookie_value
    assert second.cookie_value != second.session.csrf_token
    assert security_service.authenticate_mutation(
        second.cookie_value,
        second.session.csrf_token,
    ).operator_id == second.session.operator_id
    with pytest.raises(CsrfInvalidError):
        security_service.authenticate_mutation(second.cookie_value, None)
    with pytest.raises(CsrfInvalidError):
        security_service.authenticate_mutation(second.cookie_value, "incorrect")

    reloaded = security_service.get_session(second.cookie_value)
    assert reloaded.operator_id == second.session.operator_id
    assert reloaded.csrf_token != second.session.csrf_token
    with pytest.raises(CsrfInvalidError):
        security_service.authenticate_mutation(
            second.cookie_value,
            second.session.csrf_token,
        )
    assert security_service.authenticate_mutation(
        second.cookie_value,
        reloaded.csrf_token,
    ).operator_id == second.session.operator_id

    with security_service._engine.connect() as connection:
        rows = connection.execute(
            sa.select(session.c.token_digest, session.c.csrf_digest, session.c.revoked_at)
            .where(_own(session, security_service))
        ).mappings().all()
    assert len(rows) == 2
    assert sum(row["revoked_at"] is None for row in rows) == 1
    assert all(len(row["token_digest"]) == len(row["csrf_digest"]) == 64 for row in rows)
    active = next(row for row in rows if row["revoked_at"] is None)
    assert active["token_digest"] == token_digest(second.cookie_value)
    assert active["csrf_digest"] == token_digest(reloaded.csrf_token)


def test_login_limiter_uses_persisted_fingerprint_without_raw_ip(security_service: SessionSecurityService) -> None:
    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            security_service.login(
                origin="http://localhost:5173",
                operator_identifier="operator",
                password="wrong-password",
                source_ip="127.0.0.1",
            )
    with pytest.raises(LoginRateLimitedError):
        security_service.login(
            origin="http://localhost:5173",
            operator_identifier="operator",
            password="wrong-password",
            source_ip="127.0.0.1",
        )

    with security_service._engine.connect() as connection:
        rows = connection.execute(
            sa.select(login_attempt.c.login_fingerprint, login_attempt.c.outcome)
            .where(_own(login_attempt, security_service))
        ).mappings().all()
    assert [row["outcome"] for row in rows].count("invalid") == 5
    assert [row["outcome"] for row in rows].count("rate_limited") == 1
    assert all(row["login_fingerprint"] != "127.0.0.1" and len(row["login_fingerprint"]) == 64 for row in rows)


@pytest.mark.parametrize("origin", [None, "https://untrusted.example"])
def test_login_rejects_missing_or_disallowed_origin_before_persistence(
    security_service: SessionSecurityService,
    origin: str | None,
) -> None:
    with pytest.raises(OriginNotAllowedError):
        security_service.login(
            origin=origin,
            operator_identifier="operator",
            password="correct-password",
            source_ip="127.0.0.1",
        )
    with security_service._engine.connect() as connection:
        for table in (session, login_attempt):
            assert connection.execute(
                sa.select(sa.func.count()).select_from(table).where(_own(table, security_service))
            ).scalar_one() == 0


def test_idle_and_absolute_expiry_reject_valid_session(
    security_service: SessionSecurityService,
) -> None:
    idle_expired = security_service.login(
        origin="http://localhost:5173",
        operator_identifier="operator",
        password="correct-password",
        source_ip="127.0.0.1",
    )
    now = datetime.now(UTC)
    with security_service._engine.begin() as connection:
        connection.execute(
            sa.update(session)
            .where(session.c.token_digest == token_digest(idle_expired.cookie_value))
            .values(
                idle_expires_at=now - timedelta(seconds=1),
                absolute_expires_at=now + timedelta(hours=1),
            )
        )
    with pytest.raises(SessionExpiredError):
        security_service.get_session(idle_expired.cookie_value)

    absolute_expired = security_service.login(
        origin="http://localhost:5173",
        operator_identifier="operator",
        password="correct-password",
        source_ip="127.0.0.1",
    )
    with security_service._engine.begin() as connection:
        connection.execute(
            sa.update(session)
            .where(session.c.token_digest == token_digest(absolute_expired.cookie_value))
            .values(
                idle_expires_at=now - timedelta(seconds=2),
                absolute_expires_at=now - timedelta(seconds=1),
            )
        )
    with pytest.raises(SessionExpiredError):
        security_service.get_session(absolute_expired.cookie_value)


def test_logout_requires_csrf_only_for_active_session_and_is_replay_safe(security_service: SessionSecurityService) -> None:
    security_service.logout(None, None)
    result = security_service.login(
        origin="http://localhost:5173",
        operator_identifier="operator",
        password="correct-password",
        source_ip="127.0.0.1",
    )
    with pytest.raises(CsrfInvalidError):
        security_service.logout(result.cookie_value, "incorrect")
    reloaded = security_service.get_session(result.cookie_value)
    assert reloaded.operator_id == result.session.operator_id

    security_service.logout(result.cookie_value, reloaded.csrf_token)
    security_service.logout(result.cookie_value, None)
    with pytest.raises(SessionExpiredError):
        security_service.get_session(result.cookie_value)


class _RouteService:
    cookie_name = "__Host-invoiceflow_session"
    cookie_secure = True

    def __init__(self) -> None:
        self.projection = SessionProjection(
            operator_id=uuid4(),
            display_name="operator",
            csrf_token="csrf-token-with-sufficient-length-0123456789",
            idle_expires_at=datetime.now(UTC) + timedelta(hours=8),
            absolute_expires_at=datetime.now(UTC) + timedelta(hours=24),
        )
        self.logout_csrf: str | None = None

    def login(self, **_: object) -> LoginResult:
        return LoginResult(cookie_value="opaque-session-token", session=self.projection)

    def get_session(self, _: str | None) -> SessionProjection:
        return self.projection

    def logout(self, _: str | None, submitted_csrf: str | None) -> None:
        self.logout_csrf = submitted_csrf
        if submitted_csrf != self.projection.csrf_token:
            raise CsrfInvalidError()


def test_session_http_cookie_and_logout_csrf_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _RouteService()
    monkeypatch.setattr(session_routes, "_service", lambda _: service)
    monkeypatch.setenv("INVOICEFLOW_DATABASE_URL", _UNUSED_DATABASE_URL)
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/session/login",
            headers={"Origin": "http://localhost:5173"},
            json={"operator_identifier": "operator", "password": "correct-password"},
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "__Host-invoiceflow_session=" in cookie
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
        assert "Domain=" not in cookie
        assert client.cookies.get("__Host-invoiceflow_session") == "opaque-session-token"
        assert response.json()["csrf_token"] != client.cookies.get("__Host-invoiceflow_session")

        rejected = client.delete("/api/v1/session", headers={"X-CSRF-Token": "bad"})
        assert rejected.status_code == 403
        assert rejected.json()["code"] == "CSRF_INVALID"

        response = client.delete("/api/v1/session", headers={"X-CSRF-Token": service.projection.csrf_token})
        assert response.status_code == 204
        assert response.content == b""
        cleared = response.headers.get_list("set-cookie")
        assert any("__Host-invoiceflow_session=" in header for header in cleared)
        assert any("invoiceflow_dev_session=" in header for header in cleared)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b'{"operator_identifier":"synthetic-login-input"}',
        b'{"operator_identifier":"synthetic-login-input","password":["synthetic-login-input"]}',
        b'{"operator_identifier":"synthetic-login-input","password":"synthetic-login-input","synthetic-login-input":true}',
        b'{"operator_identifier":"synthetic-login-input","password":""}',
        b'["synthetic-login-input"]',
        b'{"password":"synthetic-login-input"',
        b'{"password":"synthetic-login-input\xff"}',
    ],
    ids=[
        "missing-body", "missing-field", "wrong-field-type", "extra-field",
        "invalid-length", "non-object", "invalid-json", "invalid-json-encoding",
    ],
)
def test_invalid_login_body_returns_safe_frozen_error(body: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_service(_: object) -> None:
        pytest.fail("Invalid login body reached the session service")

    monkeypatch.setattr(session_routes, "_service", unexpected_service)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/session/login",
            headers={"Origin": "http://localhost:5173", "Content-Type": "application/json"},
            content=body,
        )

    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    assert "set-cookie" not in response.headers
    assert "retry-after" not in response.headers
    assert "synthetic-login-input" not in response.text
    error = response.json()
    request_id = error["request_id"]
    assert str(UUID(request_id)) == request_id
    assert error == {
        "code": "INVALID_FIELD",
        "message": "invalid login request",
        "request_id": request_id,
        "field_errors": [],
        "retry": {"disposition": "operator_action", "retry_after_seconds": None},
        "current_etag": None,
    }


def test_insecure_cookie_mode_is_rejected_for_non_loopback_hosts() -> None:
    with pytest.raises(ValidationError):
        Settings(
            database_url=_UNUSED_DATABASE_URL,
            auth_cookie_mode="insecure_loopback",
            auth_cookie_host="example.com",
        )


def test_insecure_loopback_service_uses_its_distinct_non_secure_cookie(
    security_service: SessionSecurityService,
) -> None:
    settings = Settings(
        database_url=_UNUSED_DATABASE_URL,
        auth_cookie_mode="insecure_loopback",
        auth_cookie_host="127.0.0.1",
    )
    service = SessionSecurityService(security_service._engine, settings)
    assert service.cookie_name == "invoiceflow_dev_session"
    assert service.cookie_secure is False


def test_legacy_database_url_is_accepted_when_namespaced_value_is_absent() -> None:
    settings = load_settings({"DATABASE_URL": "postgresql://user:password@db.invalid/invoiceflow"})
    assert settings.database_url.startswith("postgresql+psycopg://")
    namespaced = "postgresql+psycopg://namespaced:password@db.invalid/invoiceflow"
    assert load_settings(
        {
            "DATABASE_URL": "postgresql://legacy:password@db.invalid/invoiceflow",
            "INVOICEFLOW_DATABASE_URL": namespaced,
        }
    ).database_url == namespaced


def test_runtime_database_configuration_fails_closed_when_absent() -> None:
    with pytest.raises(ConfigurationError):
        load_settings({})
