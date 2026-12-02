from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from app.api.routes.invoices import router
from app.application.intake import InvoiceIntakeService
from app.core.config import Settings
from app.documents.limits import UploadAdmission
from app.documents.local_volume import LocalVolume
from app.main import FREEZE_IDENTITY, app as invoiceflow_app
from app.security.sessions import CsrfInvalidError, SessionProjection, SessionRequiredError
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()
SQLALCHEMY_URL = sqlalchemy_url(DATABASE_URL)


def _pdf() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000061 00000 n \n0000000118 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n187\n%%EOF\n"
    )


def _headers(*, origin: str = "http://localhost:5173") -> dict[str, str]:
    return {
        "Origin": origin,
        "X-Idempotency-Key": str(uuid4()),
        "X-CSRF-Token": "x" * 32,
    }


def _assert_error(response, status_code: int, code: str) -> None:
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {
        "code",
        "message",
        "request_id",
        "field_errors",
        "retry",
        "current_etag",
    }
    assert body["code"] == code
    UUID(body["request_id"])
    assert body["field_errors"] == []
    assert body["retry"] == {
        "disposition": "none",
        "retry_after_seconds": None,
    }
    assert body["current_etag"] is None
    assert "detail" not in body


def _run_alembic(*arguments: str) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_ROOT / "alembic.ini"), *arguments],
        cwd=BACKEND_ROOT,
        env=environment,
        check=True,
        timeout=60,
    )


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    _run_alembic("upgrade", "head")


@pytest.fixture
def engine(migrated_database: None) -> Engine:
    database_engine = sa.create_engine(SQLALCHEMY_URL, pool_pre_ping=True)
    try:
        yield database_engine
    finally:
        database_engine.dispose()


@pytest.fixture(autouse=True)
def clean_authority(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "TRUNCATE command_receipt, audit_event, queue_publication, processing_attempt, "
            "processing_run, processing_intent, document_asset, extraction_revision, session, "
            "invoice, operator_account, workspace CASCADE"
        )


def _seed_operator(engine: Engine) -> SessionProjection:
    workspace_id = uuid4()
    operator_id = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": workspace_id, "slug": str(workspace_id)})
        connection.execute(
            sa.text("INSERT INTO operator_account (id, workspace_id, login_name, password_hash) VALUES (:id, :workspace_id, :login_name, 'test')"),
            {"id": operator_id, "workspace_id": workspace_id, "login_name": str(operator_id)},
        )
    return SessionProjection(operator_id=operator_id, display_name="operator", csrf_token="", idle_expires_at=None, absolute_expires_at=None)  # type: ignore[arg-type]


class _SessionService:
    cookie_name = "test-session"

    def __init__(self, projection: SessionProjection, outcome: Exception | None = None) -> None:
        self._projection = projection
        self._outcome = outcome

    def authenticate_mutation(self, _cookie: str | None, _csrf: str | None) -> SessionProjection:
        if self._outcome is not None:
            raise self._outcome
        return self._projection


def _client(
    engine: Engine,
    root: Path,
    session: SessionProjection,
    *,
    outcome: Exception | None = None,
    pending_intent_limit: int = 1_000,
) -> TestClient:
    application = FastAPI()
    application.state.settings = SimpleNamespace(
        auth_allowed_origins=("http://localhost:5173",)
    )
    application.state.session_security = _SessionService(session, outcome)
    application.state.invoice_intake_service = InvoiceIntakeService(
        engine,
        LocalVolume(root, directory_sync=lambda _: None),
        UploadAdmission(10),
        unclaimed_republish_seconds=Settings().unclaimed_republish_seconds,
        pending_intent_limit=pending_intent_limit,
    )
    application.include_router(router)
    return TestClient(application)


def test_upload_auth_and_csrf_fail_before_any_durable_mutation(engine: Engine, tmp_path: Path) -> None:
    session = _seed_operator(engine)
    headers = _headers()
    headers["X-Idempotency-Key"] = "not-a-uuid"

    required = _client(engine, tmp_path / "required", session, outcome=SessionRequiredError()).post(
        "/api/v1/invoices", headers=headers, files={"document": ("invoice.pdf", _pdf(), "application/pdf")}
    )
    forbidden = _client(engine, tmp_path / "forbidden", session, outcome=CsrfInvalidError()).post(
        "/api/v1/invoices", headers=headers, files={"document": ("invoice.pdf", _pdf(), "application/pdf")}
    )

    assert required.status_code == 401
    assert required.json()["code"] == "SESSION_REQUIRED"
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "CSRF_INVALID"
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 0


def test_authenticated_malformed_idempotency_key_returns_exact_error_without_mutation(
    engine: Engine,
    tmp_path: Path,
) -> None:
    session = _seed_operator(engine)
    response = _client(engine, tmp_path, session).post(
        "/api/v1/invoices",
        headers={**_headers(), "X-Idempotency-Key": "not-a-uuid"},
        files={"document": ("invoice.pdf", _pdf(), "application/pdf")},
    )

    _assert_error(response, 400, "INVALID_FIELD")
    assert not any((tmp_path / "temporary").iterdir())
    assert not any((tmp_path / "assets").iterdir())
    with engine.connect() as connection:
        for table in ("invoice", "document_asset", "processing_intent", "processing_run", "command_receipt"):
            assert connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


def test_missing_inputs_cannot_bypass_session_authentication(
    engine: Engine,
    tmp_path: Path,
) -> None:
    session = _seed_operator(engine)
    response = _client(
        engine,
        tmp_path,
        session,
        outcome=SessionRequiredError(),
    ).post(
        "/api/v1/invoices",
        headers={"Origin": "http://localhost:5173"},
    )

    _assert_error(response, 401, "SESSION_REQUIRED")


@pytest.mark.parametrize("csrf_token", [None, "too-short"])
def test_missing_or_short_csrf_precedes_idempotency_and_body_validation(
    engine: Engine,
    tmp_path: Path,
    csrf_token: str | None,
) -> None:
    session = _seed_operator(engine)
    headers = {"Origin": "http://localhost:5173"}
    if csrf_token is not None:
        headers["X-CSRF-Token"] = csrf_token
    response = _client(
        engine,
        tmp_path,
        session,
        outcome=CsrfInvalidError(),
    ).post(
        "/api/v1/invoices",
        headers=headers,
    )

    _assert_error(response, 403, "CSRF_INVALID")


def test_missing_idempotency_key_precedes_multipart_parsing(
    engine: Engine,
    tmp_path: Path,
) -> None:
    session = _seed_operator(engine)
    response = _client(engine, tmp_path, session).post(
        "/api/v1/invoices",
        headers={
            "Origin": "http://localhost:5173",
            "X-CSRF-Token": "x" * 32,
            "Content-Type": "multipart/form-data; boundary=broken",
        },
        content=b"--broken\r\nnot-valid",
    )

    _assert_error(response, 400, "INVALID_FIELD")


@pytest.mark.parametrize("malformed_multipart", [False, True])
def test_missing_or_malformed_document_uses_stable_error_envelope(
    engine: Engine,
    tmp_path: Path,
    malformed_multipart: bool,
) -> None:
    session = _seed_operator(engine)
    headers = _headers()
    request_arguments: dict[str, object] = {}
    if malformed_multipart:
        headers["Content-Type"] = "multipart/form-data; boundary=broken"
        request_arguments["content"] = b"--broken\r\nnot-valid"

    response = _client(engine, tmp_path, session).post(
        "/api/v1/invoices",
        headers=headers,
        **request_arguments,
    )

    _assert_error(response, 400, "INVALID_FIELD")
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 0


def test_upload_returns_durable_identity_and_replays_same_document_once(engine: Engine, tmp_path: Path) -> None:
    session = _seed_operator(engine)
    client = _client(engine, tmp_path, session)
    headers = _headers()
    canonical_key = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    headers["X-Idempotency-Key"] = canonical_key.upper()
    files = {"document": ("invoice.pdf", _pdf(), "application/pdf")}

    first = client.post("/api/v1/invoices", headers=headers, files=files)
    headers["X-Idempotency-Key"] = canonical_key
    replay = client.post("/api/v1/invoices", headers=headers, files=files)

    assert first.status_code == 202
    assert replay.status_code == 202
    assert first.json() == replay.json()
    assert first.headers["etag"] == replay.headers["etag"]
    assert first.json()["processing_state"] == "pending"
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM document_asset")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM processing_intent WHERE intent_kind = 'initial'")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM processing_run")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM command_receipt WHERE state = 'completed'")).scalar_one() == 1
        receipt_identity = connection.execute(
            sa.text("SELECT operation, idempotency_key FROM command_receipt")
        ).mappings().one()
        assert receipt_identity == {
            "operation": "uploadInvoice",
            "idempotency_key": canonical_key,
        }
    assert len(tuple((tmp_path / "assets").iterdir())) == 1


def test_runtime_openapi_exposes_the_portfolio_upload_contract() -> None:
    schema = invoiceflow_app.openapi()
    operation = schema["paths"]["/api/v1/invoices"]["post"]

    assert operation["operationId"] == "uploadInvoice"
    assert schema["info"]["x-invoiceflow-freeze-identity"] == FREEZE_IDENTITY

    parameters = {
        (parameter["in"], parameter["name"]): parameter
        for parameter in operation["parameters"]
    }
    csrf = parameters[("header", "X-CSRF-Token")]
    assert csrf["required"] is True
    assert csrf["schema"]["minLength"] == 32
    assert csrf["schema"]["maxLength"] == 256
    idempotency = parameters[("header", "X-Idempotency-Key")]
    assert idempotency["required"] is True
    assert idempotency["schema"]["format"] == "uuid"

    request_body = operation["requestBody"]
    assert request_body["required"] is True
    multipart = request_body["content"]["multipart/form-data"]["schema"]
    assert multipart["required"] == ["document"]
    assert multipart["properties"]["document"] == {
        "type": "string",
        "format": "binary",
    }
    assert "422" not in operation["responses"]
    for status_code in ("400", "401", "403", "409", "413", "415", "429", "503"):
        error_schema = operation["responses"][status_code]["content"]["application/json"][
            "schema"
        ]
        assert error_schema["$ref"].endswith("/ErrorResponse")
    for status_code in ("429", "503"):
        retry_after = operation["responses"][status_code]["headers"]["Retry-After"]
        assert retry_after["schema"] == {"type": "integer", "minimum": 1}
    assert set(schema["components"]["schemas"]["ErrorResponse"]["required"]) == {
        "code",
        "message",
        "request_id",
        "field_errors",
        "retry",
        "current_etag",
    }
    assert set(schema["components"]["schemas"]["RetryInfo"]["required"]) == {
        "disposition",
        "retry_after_seconds",
    }


def test_same_key_with_different_finalized_document_is_conflict_without_second_invoice(engine: Engine, tmp_path: Path) -> None:
    session = _seed_operator(engine)
    client = _client(engine, tmp_path, session)
    headers = _headers()

    assert client.post("/api/v1/invoices", headers=headers, files={"document": ("a.pdf", _pdf(), "application/pdf")}).status_code == 202
    changed = _pdf().replace(b"/Count 1", b"/Count 1 ")
    response = client.post("/api/v1/invoices", headers=headers, files={"document": ("b.pdf", changed, "application/pdf")})

    assert response.status_code == 409
    assert response.json()["code"] == "IDEMPOTENCY_CONFLICT"
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 1
        assert connection.execute(sa.text("SELECT count(*) FROM document_asset")).scalar_one() == 1
    assert len(tuple((tmp_path / "assets").iterdir())) == 1


def test_rejected_preflight_creates_no_durable_acceptance_rows(engine: Engine, tmp_path: Path) -> None:
    session = _seed_operator(engine)
    response = _client(engine, tmp_path, session).post(
        "/api/v1/invoices",
        headers=_headers(),
        files={"document": ("invoice.txt", b"not a document", "text/plain")},
    )

    assert response.status_code == 415
    assert response.json()["code"] == "UNSUPPORTED_MEDIA"
    with engine.connect() as connection:
        for table in ("invoice", "document_asset", "processing_intent", "processing_run", "command_receipt"):
            assert connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


def test_pending_intent_capacity_rejects_before_second_acceptance(engine: Engine, tmp_path: Path) -> None:
    session = _seed_operator(engine)
    client = _client(engine, tmp_path, session, pending_intent_limit=1)
    headers = _headers()
    first = client.post(
        "/api/v1/invoices",
        headers=headers,
        files={"document": ("first.pdf", _pdf(), "application/pdf")},
    )
    assert first.status_code == 202
    replay = client.post(
        "/api/v1/invoices",
        headers=headers,
        files={"document": ("first-replay.pdf", _pdf(), "application/pdf")},
    )
    assert replay.status_code == 202
    assert replay.json() == first.json()

    headers["X-Idempotency-Key"] = str(uuid4())
    refused = client.post(
        "/api/v1/invoices",
        headers=headers,
        files={"document": ("second.pdf", _pdf(), "application/pdf")},
    )
    assert refused.status_code == 429
    assert refused.json()["code"] == "UPLOAD_CAPACITY"
    assert refused.headers["retry-after"] == "1"
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 1
    assert len(tuple((tmp_path / "assets").iterdir())) == 1


def test_cross_origin_upload_is_rejected_before_file_or_database_mutation(
    engine: Engine,
    tmp_path: Path,
) -> None:
    session = _seed_operator(engine)
    response = _client(engine, tmp_path, session).post(
        "/api/v1/invoices",
        headers=_headers(origin="https://cross-origin.example"),
        files={"document": ("invoice.pdf", _pdf(), "application/pdf")},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "CSRF_INVALID"
    assert not any((tmp_path / "temporary").iterdir())
    assert not any((tmp_path / "assets").iterdir())
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT count(*) FROM invoice")).scalar_one() == 0
