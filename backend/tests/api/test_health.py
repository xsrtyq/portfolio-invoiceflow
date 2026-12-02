"""Health checks exercise the real app lifespan, not injected readiness flags."""

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import socket
import subprocess
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx import Response
import psycopg
import pytest
import sqlalchemy as sa

from app.api.schemas.invoices import ErrorResponse
from app.application.intake import InvoiceIntakeService
from app.core.config import Settings
from app.documents.local_volume import LocalVolume, StorageUnavailable
from app.health.runtime import RuntimeHealthProbe, _verification_state
from app.health.service import HealthService, RuntimeEvidence
from app.main import app
from app.security.passwords import hash_password
from app.security.sessions import SessionSecurityService
from app.workers.claims import claim_processing_run, complete_processing_attempt
from app.workers.dispatcher import dispatch_due
from app.workers.huey_app import CallableDeliveryAdapter
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
LOGIN_PATH = "/api/v1/session/login"
ALLOWED_ORIGIN = "http://127.0.0.1:5173"


def _assert_login_database_unavailable(response: Response) -> None:
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert "set-cookie" not in response.headers
    assert "retry-after" not in response.headers
    body = response.json()
    error = ErrorResponse.model_validate(body)
    assert body["request_id"] == str(error.request_id)
    assert error.code == "DATABASE_UNAVAILABLE"
    assert error.message == "database is unavailable"
    assert error.field_errors == []
    assert error.retry.disposition == "operator_action"
    assert error.retry.retry_after_seconds is None
    assert error.current_etag is None


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Reserve an unused local port without listening: no existing service is used.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        configured = Settings(
            database_url=f"postgresql+psycopg://health:health@127.0.0.1:{port}/health",
            document_store_root=tmp_path / "documents",
        )
        monkeypatch.setattr("app.main.load_settings", lambda: configured)
        yield configured


def test_real_lifespan_reports_unavailable_database_without_static_ready_evidence(settings: Settings) -> None:
    # Even an old caller's optimistic state cannot override actual probes.
    app.state.runtime_evidence = RuntimeEvidence(
        database="ready", schema="ready", document_store="ready", worker="ready", dispatcher="ready",
    )
    with TestClient(app) as client:
        assert isinstance(app.state.health_probe, RuntimeHealthProbe)
        response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["database"] == "unavailable"
    assert body["schema"] == "not_ready"
    assert body["status"] == "not_ready"
    assert body["extraction_evidence_state"] == "credentialed_pending"
    assert set(body) == {
        "status", "checked_at", "database", "schema", "document_store", "worker", "dispatcher",
        "extraction_evidence_state", "sheets_evidence_state",
    }


def test_real_login_without_database_returns_a_safe_error(settings: Settings) -> None:
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            LOGIN_PATH,
            headers={"Origin": ALLOWED_ORIGIN},
            json={"operator_identifier": "operator", "password": "unused"},
        )

    _assert_login_database_unavailable(response)


@pytest.mark.parametrize(
    "timeout_query, business_timeout",
    [("", 5), ("&connect_timeout=11", "11"), ("&connect_timeout=0", "0")],
    ids=["default", "explicit", "explicit-zero"],
)
def test_real_lifespan_bounds_business_connects_and_keeps_health_budget(
    timeout_query: str, business_timeout: int | str, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = settings.database_url.replace("health:health@", "health:opaque%40%3A%26value@")
    configured = Settings(
        database_url=f"{database_url}?options=-c+search_path%3Dhealth_schema{timeout_query}",
        document_store_root=settings.document_store_root,
    )
    monkeypatch.setattr("app.main.load_settings", lambda: configured)
    connects: list[dict[str, object]] = []

    def unavailable_connect(*_args: object, **kwargs: object) -> None:
        connects.append(kwargs)
        raise psycopg.OperationalError("synthetic unavailable database")

    monkeypatch.setattr(psycopg, "connect", unavailable_connect)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert app.state.database_engine.hide_parameters is True
        login = client.post(
            LOGIN_PATH,
            headers={"Origin": ALLOWED_ORIGIN},
            json={"operator_identifier": "operator", "password": "unused"},
        )
        health = client.get("/health")

    _assert_login_database_unavailable(login)
    assert health.status_code == 503
    assert health.json()["database"] == "unavailable"

    business, probe = connects
    assert (business.get("connect_timeout"), probe.get("connect_timeout")) == (business_timeout, 2)
    assert business["password"] == probe["password"] == "opaque@:&value"
    assert business["options"] == "-c search_path=health_schema"
    assert probe["options"] == "-c search_path=health_schema -c statement_timeout=1000"


@pytest.mark.parametrize(
    "sqlstate, invalidated, unavailable",
    [("08006", False, True), ("40001", True, True), ("40001", False, False)],
    ids=["connection-sqlstate", "invalidated-connection", "non-connection-sqlstate"],
)
def test_login_classifies_operational_errors(
    sqlstate: str, invalidated: bool, unavailable: bool,
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = sa.exc.OperationalError(
        "synthetic query", {"value": "synthetic secret"},
        psycopg.errors.lookup(sqlstate)("synthetic driver detail"),
        connection_invalidated=invalidated,
    )

    def fail_login(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(SessionSecurityService, "login", fail_login)
    with TestClient(app, raise_server_exceptions=not unavailable) as client:
        if not unavailable:
            with pytest.raises(sa.exc.OperationalError) as raised:
                client.post(
                    LOGIN_PATH, headers={"Origin": ALLOWED_ORIGIN},
                    json={"operator_identifier": "operator", "password": "unused"},
                )
            assert raised.value is error
        else:
            response = client.post(
                LOGIN_PATH, headers={"Origin": ALLOWED_ORIGIN},
                json={"operator_identifier": "operator", "password": "unused"},
            )
            _assert_login_database_unavailable(response)


def test_login_preserves_generic_internal_errors(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_login(*_args, **_kwargs):
        raise RuntimeError("synthetic internal error detail")

    monkeypatch.setattr(SessionSecurityService, "login", fail_login)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            LOGIN_PATH, headers={"Origin": ALLOWED_ORIGIN},
            json={"operator_identifier": "operator", "password": "unused"},
        )

    assert response.status_code == 500
    assert response.json() == {
        "code": "INTERNAL_ERROR",
        "message": "An unexpected error occurred.",
        "request_id": response.headers["X-Request-ID"],
        "field_errors": [],
        "retry": {"disposition": "none", "retry_after_seconds": None},
        "current_etag": None,
    }
    assert "retry-after" not in response.headers
    assert "set-cookie" not in response.headers


def test_real_lifespan_builds_invoice_intake_with_the_validated_republish_interval(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    narrowed = Settings(
        database_url=settings.database_url,
        document_store_root=settings.document_store_root,
        unclaimed_republish_seconds=10,
    )
    assert narrowed.unclaimed_republish_seconds < Settings.UNCLAIMED_REPUBLISH_SECONDS
    monkeypatch.setattr("app.main.load_settings", lambda: narrowed)
    built_with: list[dict[str, object]] = []

    class _RecordedIntake(InvoiceIntakeService):
        def __init__(self, *args: object, **kwargs: object) -> None:
            built_with.append(kwargs)
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("app.main.InvoiceIntakeService", _RecordedIntake)
    with TestClient(app):
        assert isinstance(app.state.invoice_intake_service, _RecordedIntake)
    assert [kwargs["unclaimed_republish_seconds"] for kwargs in built_with] == [10]


def test_health_openapi_preserves_the_frozen_schema_wire_key() -> None:
    properties = app.openapi()["components"]["schemas"]["HealthResponse"]["properties"]
    assert "schema" in properties
    assert "schema_state" not in properties


def test_empty_runtime_evidence_fails_closed() -> None:
    assert HealthService().project(RuntimeEvidence()).status == "not_ready"


@pytest.mark.parametrize("worker, dispatcher", [("stale", "ready"), ("unavailable", "ready"), ("ready", "backlog_degraded")])
def test_projection_degrades_only_observed_available_boundaries(worker: str, dispatcher: str) -> None:
    health = HealthService().project(RuntimeEvidence(
        database="ready", schema="ready", document_store="ready", worker=worker, dispatcher=dispatcher,
    ))
    assert health.status == "degraded"


def test_real_lifespan_survives_unavailable_document_root(settings: Settings) -> None:
    settings.document_store_root.write_text("not a directory", encoding="utf-8")
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["document_store"] == "unavailable"


def test_storage_probe_exercises_the_actual_adapter_and_cleans_its_files(settings: Settings) -> None:
    # Directory fsync is unsupported on Windows. This explicit adapter substitute
    # isolates read/write/rename/cleanup; it is not Linux durability evidence.
    engine = sa.create_engine(settings.database_url)
    store = LocalVolume(settings.document_store_root, directory_sync=lambda _: None)
    probe = RuntimeHealthProbe(engine, settings, store)
    try:
        assert probe._probe_document_store() == "ready"
        assert not list(settings.document_store_root.rglob("*.part"))
        assert not list((settings.document_store_root / "assets").iterdir())
    finally:
        probe.dispose()
        engine.dispose()


def test_storage_probe_reports_durability_failure_and_cleans_moved_file(settings: Settings) -> None:
    def failed_sync(_: Path) -> None:
        raise StorageUnavailable()

    engine = sa.create_engine(settings.database_url)
    store = LocalVolume(settings.document_store_root, directory_sync=failed_sync)
    probe = RuntimeHealthProbe(engine, settings, store)
    try:
        assert probe._probe_document_store() == "unavailable"
        assert not list((settings.document_store_root / "assets").iterdir())
        assert not list((settings.document_store_root / "temporary").iterdir())
    finally:
        probe.dispose()
        engine.dispose()


@pytest.mark.parametrize("collision", ["temporary", "asset"])
def test_storage_probe_preserves_preexisting_colliding_files(settings: Settings, monkeypatch: pytest.MonkeyPatch, collision: str) -> None:
    engine = sa.create_engine(settings.database_url)
    store = LocalVolume(settings.document_store_root, directory_sync=lambda _: None)
    identity = uuid4()
    monkeypatch.setattr("app.health.runtime.uuid4", lambda: identity)
    existing = store.temporary_path(identity) if collision == "temporary" else settings.document_store_root / "assets" / str(identity)
    existing.write_bytes(b"pre-existing data")
    probe = RuntimeHealthProbe(engine, settings, store)
    try:
        assert probe._probe_document_store() == "unavailable"
        assert existing.read_bytes() == b"pre-existing data"
    finally:
        probe.dispose()
        engine.dispose()


def test_verified_label_requires_every_frozen_evidence_group() -> None:
    complete = {
        "state": "verified", "verified_at": datetime.now(UTC),
        "evidence_scopes_completed": ["credentialed_sandbox", "deterministic_fault_evidence"],
        "credentialed_checks": ["authentication", "permissions", "mapping", "create", "update", "read", "write", "reconciliation_read"],
        "deterministic_fault_checks": ["quota_or_rate_limit", "timeout", "transient_failure", "ambiguous_response", "remote_conflict", "safe_reconciliation"],
    }
    assert _verification_state(complete) == "verified"
    for field in ("evidence_scopes_completed", "credentialed_checks", "deterministic_fault_checks"):
        assert _verification_state({**complete, field: complete[field][:-1]}) == "live_verification_pending"
        assert _verification_state({**complete, field: [{"unexpected": "value"}]}) == "live_verification_pending"
    assert _verification_state({**complete, "verified_at": None}) == "live_verification_pending"
    assert _verification_state(None) == "live_verification_pending"
    assert _verification_state({**complete, "state": "failed"}) == "failed"


@pytest.fixture
def isolated_database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # These cases rename tables and rewrite the migration marker, so they work
    # in a private schema of the explicit test database and drop only that.
    libpq_url = require_test_database_url()
    database_url = sqlalchemy_url(libpq_url)
    engine = sa.create_engine(database_url)
    schema = "health_" + uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped_url = sa.make_url(database_url).update_query_dict({"options": f"-csearch_path={schema}"})
    # The scoped URL percent-encodes "=", which Alembic's ini interpolation
    # rejects; libpq reads the same session option from PGOPTIONS.
    environment = {**os.environ, "DATABASE_URL": libpq_url, "PGOPTIONS": f"-csearch_path={schema}"}
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_ROOT, env=environment, check=True, timeout=60,
        )
        configured = Settings(
            database_url=scoped_url.render_as_string(hide_password=False),
            document_store_root=tmp_path / "documents", auth_workspace_slug="health-fixture",
        )
        monkeypatch.setattr("app.main.load_settings", lambda: configured)
        if os.name == "nt":
            monkeypatch.setattr("app.documents.local_volume._real_directory_sync", lambda _: None)
        scoped_engine = sa.create_engine(scoped_url)
        try:
            yield configured, scoped_engine
        finally:
            scoped_engine.dispose()
    finally:
        # Only this fixture's unique, validated schema is removed.
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        engine.dispose()


def test_real_login_preserves_origin_credentials_rate_limit_and_cookie(isolated_database) -> None:
    configured, engine = isolated_database
    workspace_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"),
            {"id": workspace_id, "slug": configured.auth_workspace_slug},
        )
        connection.execute(
            sa.text(
                "INSERT INTO operator_account (id, workspace_id, login_name, password_hash, active) "
                "VALUES (:id, :workspace, 'operator', :password_hash, true)"
            ),
            {"id": uuid4(), "workspace": workspace_id, "password_hash": hash_password("correct-password")},
        )

    credentials = {"operator_identifier": "operator", "password": "correct-password"}
    with TestClient(app, base_url="https://testserver") as client:
        rejected = client.post(LOGIN_PATH, headers={"Origin": "https://disallowed.example"}, json=credentials)
        assert (rejected.status_code, rejected.json()["code"]) == (400, "ORIGIN_NOT_ALLOWED")
        assert "set-cookie" not in rejected.headers

        headers = {"Origin": ALLOWED_ORIGIN}
        success = client.post(LOGIN_PATH, headers=headers, json=credentials)
        assert success.status_code == 200
        assert "__Host-invoiceflow_session=" in success.headers["set-cookie"]
        assert success.json()["csrf_token"]

        bad_credentials = {**credentials, "password": "wrong-password"}
        for _ in range(5):
            invalid = client.post(LOGIN_PATH, headers=headers, json=bad_credentials)
            assert (invalid.status_code, invalid.json()["code"]) == (401, "INVALID_CREDENTIALS")
            assert "set-cookie" not in invalid.headers

        limited = client.post(LOGIN_PATH, headers=headers, json=credentials)
        assert (limited.status_code, limited.json()["code"]) == (429, "LOGIN_RATE_LIMITED")
        assert int(limited.headers["retry-after"]) == limited.json()["retry"]["retry_after_seconds"] > 0
        assert "set-cookie" not in limited.headers


def _record_heartbeat(engine: sa.Engine, *, stale: bool = False) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text(
            "INSERT INTO worker_heartbeat (worker_id, worker_role, started_at, last_seen_at, lease_expires_at) "
            "VALUES (:id, 'processing', CURRENT_TIMESTAMP - INTERVAL '2 minutes', "
            "CURRENT_TIMESTAMP - INTERVAL '1 minute', "
            "CURRENT_TIMESTAMP + CAST(:lease AS INTERVAL))"
        ), {"id": uuid4(), "lease": "-1 second" if stale else "7 minutes"})


def test_real_lifespan_health_reads_persisted_heartbeat_and_current_schema(isolated_database) -> None:
    _, engine = isolated_database
    with TestClient(app) as client:
        initial = client.get("/health")
        assert initial.status_code == 200
        assert initial.json()["database"] == "ready"
        assert initial.json()["schema"] == "ready"
        assert initial.json()["status"] == "degraded"
        assert initial.json()["worker"] == "unavailable"
        assert initial.json()["sheets_evidence_state"] == "not_configured"
        _record_heartbeat(engine, stale=True)
        assert client.get("/health").json()["worker"] == "stale"
        _record_heartbeat(engine)
        assert client.get("/health").json()["status"] == "ready"
        # A migration marker alone cannot mask a missing authority table.
        with engine.begin() as connection:
            connection.execute(sa.text("ALTER TABLE session RENAME TO missing_session"))
        missing = client.get("/health")
        assert missing.status_code == 503
        assert missing.json()["schema"] == "not_ready"


def test_real_lifespan_health_rejects_old_migration_and_missing_storage(isolated_database) -> None:
    configured, engine = isolated_database
    _record_heartbeat(engine)
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "ready"
        with engine.begin() as connection:
            current_head = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            connection.execute(sa.text("UPDATE alembic_version SET version_num = '0002_async_effects_deletion'"))
        outdated = client.get("/health")
        assert outdated.status_code == 503
        assert outdated.json()["schema"] == "not_ready"
        with engine.begin() as connection:
            connection.execute(sa.text("UPDATE alembic_version SET version_num = :head"), {"head": current_head})
        assert client.get("/health").json()["schema"] == "ready"
        (configured.document_store_root / "temporary").rmdir()
        missing = client.get("/health")
        assert missing.status_code == 503
        assert missing.json()["document_store"] == "unavailable"


def _database_now(engine: sa.Engine) -> datetime:
    with engine.connect() as connection:
        return connection.execute(sa.text("SELECT CURRENT_TIMESTAMP")).scalar_one()


def _seed_run(
    engine: sa.Engine, *, created_at: datetime, published_at: datetime | None = None,
    retry: tuple[datetime, datetime] | None = None, reserved_at: datetime | None = None,
    published_generation: int | None = 0,
) -> None:
    """Insert one processing run; ``retry`` is (entered retry_wait at, due at).

    ``reserved_at`` adds a later reservation the dispatcher has not delivered.
    """
    workspace_id, invoice_id, intent_id, run_id = uuid4(), uuid4(), uuid4(), uuid4()
    current_generation = 0
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"), {"id": workspace_id, "slug": f"backlog-{workspace_id}"})
        connection.execute(sa.text("INSERT INTO invoice (id, workspace_id) VALUES (:id, :workspace_id)"), {"id": invoice_id, "workspace_id": workspace_id})
        connection.execute(sa.text("INSERT INTO processing_intent (id, invoice_id, intent_kind) VALUES (:id, :invoice_id, 'initial')"), {"id": intent_id, "invoice_id": invoice_id})
        connection.execute(sa.text(
            "INSERT INTO processing_run (id, invoice_id, processing_intent_id, created_at, updated_at) "
            "VALUES (:id, :invoice_id, :intent_id, :created_at, :created_at)"
        ), {
            "id": run_id, "invoice_id": invoice_id, "intent_id": intent_id, "created_at": created_at,
        })
        if retry is not None:
            entered_at, due_at = retry
            claim = claim_processing_run(connection, run_id, now=entered_at)
            assert claim is not None
            assert complete_processing_attempt(
                connection, run_id, claim.attempt_token, now=entered_at, outcome="retry_wait", retry_at=due_at,
            ).accepted
            current_generation = claim.attempt_no
        if published_at is not None:
            connection.execute(sa.text(
                "INSERT INTO queue_publication (id, invoice_id, processing_intent_id, publication_sequence, "
                "publication_token, reserved_attempt_no, state, created_at, published_at, completed_at) "
                "VALUES (:id, :invoice_id, :intent_id, 1, :token, :generation, 'published', :at, :at, :at)"
            ), {
                "id": uuid4(), "invoice_id": invoice_id, "intent_id": intent_id, "token": uuid4(),
                "generation": published_generation, "at": published_at,
            })
        if reserved_at is not None:
            connection.execute(sa.text(
                "INSERT INTO queue_publication (id, invoice_id, processing_intent_id, publication_sequence, "
                "publication_token, reserved_attempt_no, state, created_at) "
                "VALUES (:id, :invoice_id, :intent_id, 2, :token, :generation, 'reserved', :at)"
            ), {
                "id": uuid4(), "invoice_id": invoice_id, "intent_id": intent_id, "token": uuid4(),
                "generation": current_generation, "at": reserved_at,
            })


def _forget_runs(engine: sa.Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE workspace CASCADE")


def test_published_run_waiting_for_a_worker_is_not_dispatcher_backlog(isolated_database) -> None:
    configured, engine = isolated_database
    _record_heartbeat(engine)
    now = _database_now(engine)
    waited = timedelta(seconds=10)
    assert timedelta(seconds=configured.dispatcher_scan_seconds) < waited
    assert waited < timedelta(seconds=configured.unclaimed_republish_seconds)
    _seed_run(engine, created_at=now - 2 * waited, published_at=now - waited)
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["dispatcher"] == "ready"
    assert response.json()["worker"] == "ready"
    assert response.json()["status"] == "ready"


def test_never_published_due_run_is_dispatcher_backlog_after_one_scan_interval(isolated_database) -> None:
    configured, engine = isolated_database
    _record_heartbeat(engine)
    waited = timedelta(seconds=10)
    assert timedelta(seconds=configured.dispatcher_scan_seconds) < waited
    _seed_run(engine, created_at=_database_now(engine) - waited)
    with TestClient(app) as client:
        response = client.get("/health")
    # Backlog is degraded detail; the API can still accept work durably.
    assert response.status_code == 200
    assert response.json()["dispatcher"] == "backlog_degraded"
    assert response.json()["worker"] == "ready"
    assert response.json()["status"] == "degraded"


def test_unclaimed_publication_past_the_republish_interval_is_backlog_until_republished(isolated_database) -> None:
    configured, engine = isolated_database
    _record_heartbeat(engine)
    now = _database_now(engine)
    unclaimed_for = timedelta(seconds=2 * configured.unclaimed_republish_seconds)
    _seed_run(engine, created_at=now - 2 * unclaimed_for, published_at=now - unclaimed_for)
    delivered: list[object] = []
    with TestClient(app) as client:
        abandoned = client.get("/health")
        assert abandoned.status_code == 200
        assert abandoned.json()["dispatcher"] == "backlog_degraded"
        assert abandoned.json()["status"] == "degraded"
        # The real dispatcher scan republishes exactly the run health counted.
        republished = dispatch_due(
            engine, CallableDeliveryAdapter(delivered.append), now=_database_now(engine),
            unclaimed_republish_seconds=configured.unclaimed_republish_seconds,
        )
        assert len(republished) == len(delivered) == 1
        recovered = client.get("/health")
    assert recovered.json()["dispatcher"] == "ready"
    assert recovered.json()["status"] == "ready"


def test_dispatcher_backlog_starts_strictly_after_one_scan_interval_of_owed_work(isolated_database) -> None:
    configured, engine = isolated_database
    scan = timedelta(seconds=configured.dispatcher_scan_seconds)
    republish = timedelta(seconds=configured.unclaimed_republish_seconds)
    instant = timedelta(milliseconds=1)
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    probe = RuntimeHealthProbe(engine, configured, None)

    def state_at(observed_at: datetime) -> str:
        with engine.connect() as connection:
            return probe._dispatcher_state(connection, observed_at)

    try:
        assert state_at(start) == "ready"

        _seed_run(engine, created_at=start)
        assert state_at(start + scan) == "ready"
        assert state_at(start + scan + instant) == "backlog_degraded"

        _forget_runs(engine)
        _seed_run(engine, created_at=start - scan - instant, published_at=start)
        # Published and waiting: not backlog however long the run has existed.
        assert state_at(start + republish - instant) == "ready"
        # Owed again from the republish interval; backlog one scan after that.
        assert state_at(start + republish + scan) == "ready"
        assert state_at(start + republish + scan + instant) == "backlog_degraded"

        _forget_runs(engine)
        # A republication in flight: the old run was covered until one scan ago,
        # so its age since creation must not count.
        _seed_run(
            engine, created_at=start - 10 * republish, published_at=start,
            reserved_at=start + republish + scan,
        )
        assert state_at(start + republish + scan) == "ready"
        assert state_at(start + republish + scan + instant) == "backlog_degraded"

        _forget_runs(engine)
        # A retry whose publication predates its current due state.
        due_at = start + timedelta(seconds=50)
        _seed_run(engine, created_at=start - republish, published_at=start - scan, retry=(start, due_at))
        assert state_at(due_at - instant) == "ready"
        assert state_at(due_at + scan) == "ready"
        assert state_at(due_at + scan + instant) == "backlog_degraded"

        _forget_runs(engine)
        _seed_run(
            engine, created_at=start - republish, retry=(start, due_at),
            published_at=due_at, published_generation=1,
        )
        assert state_at(due_at + scan + instant) == "ready"
    finally:
        probe.dispose()


def test_more_than_one_scan_batch_of_unpublished_runs_is_dispatcher_backlog(isolated_database) -> None:
    configured, engine = isolated_database
    narrowed = configured.model_copy(update={"dispatcher_batch_size": 2})
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    probe = RuntimeHealthProbe(engine, narrowed, None)

    def state_at(observed_at: datetime) -> str:
        with engine.connect() as connection:
            return probe._dispatcher_state(connection, observed_at)

    try:
        # Published runs waiting for a worker never fill the dispatcher's batch.
        for _ in range(narrowed.dispatcher_batch_size + 1):
            _seed_run(engine, created_at=start, published_at=start)
        for _ in range(narrowed.dispatcher_batch_size):
            _seed_run(engine, created_at=start)
        assert state_at(start) == "ready"
        _seed_run(engine, created_at=start)
        # No run is older than a scan interval; the count alone is the backlog.
        assert state_at(start) == "backlog_degraded"
    finally:
        probe.dispose()
