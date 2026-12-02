"""Bounded local readiness probes; external providers are never contacted."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.core.config import Settings
from app.documents.local_volume import AssetNotFound, LocalVolume, StorageUnavailable
from app.documents.preflight import PreflightResult
from app.domain.effects import (
    SHEETS_CREDENTIAL_CHECKS as _CREDENTIAL_CHECKS,
    SHEETS_FAULT_CHECKS as _FAULT_CHECKS,
    SHEETS_VERIFICATION_SCOPES,
)
from app.health.service import RuntimeEvidence
from app.persistence.clock import database_now
from app.persistence.models.core import workspace
from app.persistence.models.effects import integration_configuration, integration_configuration_version
from app.persistence.repositories.effects import SHEETS_PRODUCTION_BINDING_OPTION, latest_sheets_verification
from app.workers.dispatcher import observe_owed_publications


class RuntimeHealthProbe:
    """Observe current local dependencies without borrowing the business pool.

    A single connection and short PostgreSQL connection/statement timeouts keep
    readiness useful when the main pool is exhausted or a relation is locked.
    This pool is disposed with the application's lifespan.
    """

    def __init__(
        self, engine: Engine, settings: Settings, document_store: LocalVolume | None,
    ) -> None:
        self._settings = settings
        self._document_store = document_store
        connection_options = engine.url.query.get("options", "")
        self._engine = sa.create_engine(
            engine.url,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1,
            execution_options={
                SHEETS_PRODUCTION_BINDING_OPTION: engine.get_execution_options().get(SHEETS_PRODUCTION_BINDING_OPTION),
            },
            connect_args={
                "connect_timeout": 2,
                "options": f"{connection_options} -c statement_timeout=1000".strip(),
            },
        )
        backend_root = Path(__file__).resolve().parents[2]
        configuration = Config(str(backend_root / "alembic.ini"))
        self._expected_heads = set(ScriptDirectory.from_config(configuration).get_heads())
        self._required_columns = _required_columns()

    def dispose(self) -> None:
        self._engine.dispose()

    def collect(self) -> RuntimeEvidence:
        values: dict[str, object] = {"document_store": self._probe_document_store()}
        try:
            with self._engine.connect() as connection:
                connection.execute(sa.text("SELECT 1"))
                values["database"] = "ready"
                if not self._schema_ready(connection):
                    return RuntimeEvidence.model_validate(values)
                values["schema"] = "ready"
                # Use the database clock for the database's durable leases.
                values["worker"] = self._worker_state(connection)
                values["dispatcher"] = self._dispatcher_state(connection, database_now(connection))
                values["sheets_evidence_state"] = self._sheets_state(connection)
                # No installed durable extraction verification record exists yet.
                # Provider availability, credentials, or one successful run cannot
                # substitute for that evidence.
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in {"42P01", "42703", "42501"}:
                values["schema"] = "not_ready"
            else:
                values["database"] = "unavailable"
                values["schema"] = "not_ready"
        except SQLAlchemyError:
            values["database"] = "unavailable"
            values["schema"] = "not_ready"
        return RuntimeEvidence.model_validate(values)

    def _schema_ready(self, connection: Connection) -> bool:
        actual_heads = set(connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars())
        if actual_heads != self._expected_heads:
            return False
        actual_columns = set(connection.execute(sa.text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema()"
        )))
        return self._required_columns <= actual_columns

    @staticmethod
    def _worker_state(connection: Connection) -> str:
        heartbeat = connection.execute(sa.text(
            "SELECT last_seen_at, lease_expires_at FROM worker_heartbeat "
            "WHERE worker_role = 'processing' ORDER BY lease_expires_at DESC LIMIT 1"
        )).mappings().one_or_none()
        if heartbeat is None:
            return "unavailable"
        observed_at = database_now(connection)
        return "ready" if heartbeat["last_seen_at"] <= observed_at < heartbeat["lease_expires_at"] else "stale"

    def _dispatcher_state(self, connection: Connection, observed_at: datetime) -> str:
        # Backlog is due work the dispatcher itself has not published, selected
        # by the dispatcher's own predicate: a published run waiting for a
        # worker is not counted.  Owed work should be published within one
        # configured scan.  Cap the count at one batch plus one; never count
        # the complete backlog.
        batch_size = self._settings.dispatcher_batch_size
        owed = observe_owed_publications(
            connection,
            now=observed_at,
            unclaimed_republish_seconds=self._settings.unclaimed_republish_seconds,
            limit=batch_size + 1,
        )
        if owed.count > batch_size or (
            owed.oldest_owed_since is not None
            and owed.oldest_owed_since < observed_at - timedelta(seconds=self._settings.dispatcher_scan_seconds)
        ):
            return "backlog_degraded"
        return "ready"

    def _sheets_state(self, connection: Connection) -> str:
        return current_sheets_evidence_state(connection, workspace.c.slug == self._settings.auth_workspace_slug)

    def _probe_document_store(self) -> str:
        store = self._document_store
        if store is None:
            return "unavailable"
        asset_id = uuid4()
        temporary_path = store.temporary_path(asset_id)
        payload = b"invoiceflow-local-storage-probe\n"
        available = False
        owns_temporary = False
        owns_final = False
        try:
            with temporary_path.open("xb") as temporary:
                owns_temporary = True
                temporary.write(payload)
            try:
                store.finalize(PreflightResult(
                    temporary_path=temporary_path,
                    media_type="application/octet-stream",
                    byte_size=len(payload),
                    sha256=sha256(payload).hexdigest(),
                ), asset_id)
            finally:
                # finalize may have renamed before a directory-sync failure.
                # A pre-existing destination is rejected before that rename.
                owns_final = not temporary_path.exists()
            with store.open_read(asset_id) as retained:
                available = retained.read(len(payload) + 1) == payload
        except (OSError, StorageUnavailable, AssetNotFound):
            available = False
        finally:
            try:
                if owns_temporary:
                    temporary_path.unlink(missing_ok=True)
                if owns_final:
                    store.delete(asset_id)
            except (OSError, StorageUnavailable):
                available = False
        return "ready" if available else "unavailable"


def current_sheets_evidence_state(connection: Connection, workspace_filter: sa.ColumnElement[bool]) -> str:
    """Read the current version and its newest proof in one SQL snapshot."""
    authority = integration_configuration.c
    version = integration_configuration_version
    latest = latest_sheets_verification(
        connection, version.c.workspace_id, version.c.configuration_id, version.c.version,
        version.c.spreadsheet_id, version.c.worksheet_id,
    ).where(version.c.mode == "live").correlate(version).lateral()
    row = connection.execute(sa.select(version.c.mode, *latest.c).select_from(
        workspace.join(integration_configuration, authority.workspace_id == workspace.c.id).join(
            version, sa.and_(
                version.c.workspace_id == authority.workspace_id,
                version.c.configuration_id == authority.id,
                version.c.version == authority.current_version,
            ),
        ).outerjoin(latest, sa.true()),
    ).where(workspace_filter)).mappings().one_or_none()
    if row is None:
        return "not_configured"
    if row["mode"] == "disabled":
        return "not_applicable"
    if row["mode"] == "mock":
        return "mock_demo"
    return _verification_state(row)


def _verification_state(verification: Mapping[str, object] | None) -> str:
    if verification is None:
        return "live_verification_pending"
    if verification["state"] == "failed":
        return "failed"
    if (
        verification["state"] == "verified"
        and verification.get("binding_matches", True) is True
        and verification["verified_at"] is not None
        and SHEETS_VERIFICATION_SCOPES <= _check_names(verification["evidence_scopes_completed"])
        and _CREDENTIAL_CHECKS <= _check_names(verification["credentialed_checks"])
        and _FAULT_CHECKS <= _check_names(verification["deterministic_fault_checks"])
    ):
        return "verified"
    return "live_verification_pending"


def _check_names(value: object) -> set[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return set()
    return set(value)


def _required_columns() -> set[tuple[str, str]]:
    # Include all installed authority tables, not just those read by /health.
    from app.persistence.models.core import metadata
    from app.persistence.models import deletion, effects, processing, review  # noqa: F401

    return {(table.name, column.name) for table in metadata.tables.values() for column in table.columns}
