"""PostgreSQL-backed opaque session, login limiting, and rotation behavior."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import secrets
import unicodedata
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.core.config import Settings
from app.persistence.models.core import login_attempt, operator_account, session, workspace
from app.persistence.repositories.audit import append_audit_event
from app.persistence.uow import UnitOfWork
from app.security.csrf import new_csrf_token, token_digest, valid_csrf_token
from app.security.passwords import verify_password


IDLE_LIFETIME = timedelta(hours=8)
ABSOLUTE_LIFETIME = timedelta(hours=24)
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_FAILURE_LIMIT = 5


class InvalidCredentialsError(Exception):
    pass


class OriginNotAllowedError(Exception):
    pass


class LoginRateLimitedError(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("login rate limited")
        self.retry_after_seconds = retry_after_seconds


class SessionRequiredError(Exception):
    pass


class SessionExpiredError(Exception):
    pass


class CsrfInvalidError(Exception):
    pass


@dataclass(frozen=True)
class SessionProjection:
    operator_id: UUID
    display_name: str
    csrf_token: str
    idle_expires_at: datetime
    absolute_expires_at: datetime


@dataclass(frozen=True)
class LoginResult:
    cookie_value: str
    session: SessionProjection


def normalize_operator_identifier(identifier: str) -> str:
    return unicodedata.normalize("NFKC", identifier).strip().casefold()


def source_fingerprint(operator_identifier: str, source_ip: str) -> str:
    """Bind limits to normalized operator and IP without retaining either."""
    material = f"{normalize_operator_identifier(operator_identifier)}\x00{source_ip}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def session_token_from_cookie(cookie_value: str | None) -> str | None:
    if not cookie_value or "." in cookie_value:
        return None
    return cookie_value


class SessionSecurityService:
    """The sole persistence authority for login, session reads, and logout."""

    def __init__(self, engine: Engine, settings: Settings) -> None:
        self._engine = engine
        self._settings = settings

    @property
    def cookie_name(self) -> str:
        if self._settings.auth_cookie_mode == "insecure_loopback":
            return "invoiceflow_dev_session"
        return "__Host-invoiceflow_session"

    @property
    def cookie_secure(self) -> bool:
        return self._settings.auth_cookie_mode == "https"

    def login(self, *, origin: str | None, operator_identifier: str, password: str, source_ip: str) -> LoginResult:
        if origin not in self._settings.auth_allowed_origins:
            raise OriginNotAllowedError()

        now = datetime.now(UTC)
        normalized_login = normalize_operator_identifier(operator_identifier)
        fingerprint = source_fingerprint(normalized_login, source_ip)
        with UnitOfWork(self._engine) as unit_of_work:
            connection = unit_of_work.connection
            workspace_row = connection.execute(
                sa.select(workspace.c.id).where(workspace.c.slug == self._settings.auth_workspace_slug).with_for_update()
            ).mappings().one_or_none()
            if workspace_row is None:
                raise InvalidCredentialsError()

            workspace_id = workspace_row["id"]
            failure_rows = connection.execute(
                sa.select(login_attempt.c.attempted_at)
                .where(
                    login_attempt.c.workspace_id == workspace_id,
                    login_attempt.c.login_fingerprint == fingerprint,
                    login_attempt.c.outcome == "invalid",
                    login_attempt.c.attempted_at >= now - LOGIN_WINDOW,
                )
                .order_by(login_attempt.c.attempted_at.asc())
            ).scalars().all()
            if len(failure_rows) >= LOGIN_FAILURE_LIMIT:
                retry_after = max(1, int((failure_rows[0] + LOGIN_WINDOW - now).total_seconds()))
                self._record_login_attempt(connection, workspace_id, fingerprint, "rate_limited", now)
                self._audit(connection, workspace_id, "system", None, "login", "rate_limited")
                unit_of_work.commit()
                raise LoginRateLimitedError(retry_after)

            operator_row = connection.execute(
                sa.select(operator_account)
                .where(
                    operator_account.c.workspace_id == workspace_id,
                    operator_account.c.login_name == normalized_login,
                    operator_account.c.active.is_(True),
                )
                .with_for_update()
            ).mappings().one_or_none()
            if operator_row is None or not verify_password(operator_row["password_hash"], password):
                self._record_login_attempt(connection, workspace_id, fingerprint, "invalid", now)
                self._audit(connection, workspace_id, "system", None, "login", "invalid")
                unit_of_work.commit()
                raise InvalidCredentialsError()

            session_token = new_session_token()
            csrf_token = new_csrf_token()
            absolute_expires_at = now + ABSOLUTE_LIFETIME
            idle_expires_at = now + IDLE_LIFETIME
            connection.execute(
                sa.update(session)
                .where(
                    session.c.workspace_id == workspace_id,
                    session.c.operator_id == operator_row["id"],
                    session.c.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            connection.execute(
                sa.insert(session).values(
                    id=uuid4(),
                    workspace_id=workspace_id,
                    operator_id=operator_row["id"],
                    token_digest=token_digest(session_token),
                    csrf_digest=token_digest(csrf_token),
                    idle_expires_at=idle_expires_at,
                    absolute_expires_at=absolute_expires_at,
                )
            )
            self._record_login_attempt(connection, workspace_id, fingerprint, "success", now)
            self._audit(connection, workspace_id, "operator", operator_row["id"], "login", "success")
            unit_of_work.commit()
        return LoginResult(
            cookie_value=session_token,
            session=SessionProjection(
                operator_id=operator_row["id"],
                display_name=operator_row["login_name"],
                csrf_token=csrf_token,
                idle_expires_at=idle_expires_at,
                absolute_expires_at=absolute_expires_at,
            ),
        )

    def get_session(self, cookie_value: str | None) -> SessionProjection:
        _, projection = self._resolve_active_session(cookie_value, rotate_csrf=True)
        return projection

    def authenticate_read(self, cookie_value: str | None) -> UUID:
        """Record session activity and return its workspace without rotating CSRF."""
        workspace_id, _ = self._resolve_active_session(cookie_value)
        return workspace_id

    def authenticate_mutation(
        self,
        cookie_value: str | None,
        submitted_csrf: str | None,
    ) -> SessionProjection:
        """Require the reusable session-and-CSRF boundary for future mutations."""
        _, projection = self._resolve_active_session(
            cookie_value,
            require_csrf=True,
            submitted_csrf=submitted_csrf,
        )
        return projection

    def logout(self, cookie_value: str | None, submitted_csrf: str | None) -> None:
        session_token = session_token_from_cookie(cookie_value)
        if session_token is None:
            return
        now = datetime.now(UTC)
        with UnitOfWork(self._engine) as unit_of_work:
            connection = unit_of_work.connection
            row = self._active_row(connection, session_token, now, lock=True)
            if row is None:
                unit_of_work.commit()
                return
            if not valid_csrf_token(submitted_csrf, row["csrf_digest"]):
                raise CsrfInvalidError()
            connection.execute(sa.update(session).where(session.c.id == row["id"]).values(revoked_at=now))
            self._audit(connection, row["workspace_id"], "operator", row["operator_id"], "logout", "success")
            unit_of_work.commit()

    def _resolve_active_session(
        self,
        cookie_value: str | None,
        *,
        rotate_csrf: bool = False,
        require_csrf: bool = False,
        submitted_csrf: str | None = None,
    ) -> tuple[UUID, SessionProjection]:
        session_token = session_token_from_cookie(cookie_value)
        if session_token is None:
            raise SessionRequiredError()
        now = datetime.now(UTC)
        with UnitOfWork(self._engine) as unit_of_work:
            connection = unit_of_work.connection
            row = self._active_row(connection, session_token, now, lock=True)
            if row is None:
                unit_of_work.commit()
                raise SessionExpiredError()
            if require_csrf and not valid_csrf_token(submitted_csrf, row["csrf_digest"]):
                unit_of_work.commit()
                raise CsrfInvalidError()
            idle_expires_at = min(now + IDLE_LIFETIME, row["absolute_expires_at"])
            values: dict[str, object] = {"idle_expires_at": idle_expires_at}
            csrf_token = ""
            if rotate_csrf:
                csrf_token = new_csrf_token()
                values["csrf_digest"] = token_digest(csrf_token)
            connection.execute(
                sa.update(session).where(session.c.id == row["id"]).values(**values)
            )
            unit_of_work.commit()
        return row["workspace_id"], SessionProjection(
            operator_id=row["operator_id"],
            display_name=row["login_name"],
            csrf_token=csrf_token,
            idle_expires_at=idle_expires_at,
            absolute_expires_at=row["absolute_expires_at"],
        )

    @staticmethod
    def _record_login_attempt(connection: sa.Connection, workspace_id: UUID, fingerprint: str, outcome: str, attempted_at: datetime) -> None:
        connection.execute(
            sa.insert(login_attempt).values(
                id=uuid4(),
                workspace_id=workspace_id,
                login_fingerprint=fingerprint,
                request_id=uuid4(),
                outcome=outcome,
                attempted_at=attempted_at,
            )
        )

    @staticmethod
    def _audit(connection: sa.Connection, workspace_id: UUID, actor_origin: str, actor_id: UUID | None, action: str, result: str) -> None:
        append_audit_event(
            connection,
            event_id=uuid4(),
            workspace_id=workspace_id,
            actor_origin=actor_origin,
            actor_id=actor_id,
            action=action,
            result=result,
        )

    @staticmethod
    def _active_row(connection: sa.Connection, session_token: str, now: datetime, *, lock: bool) -> sa.RowMapping | None:
        statement = (
            sa.select(
                session.c.id,
                session.c.workspace_id,
                session.c.operator_id,
                session.c.csrf_digest,
                session.c.idle_expires_at,
                session.c.absolute_expires_at,
                operator_account.c.login_name,
            )
            .join(
                operator_account,
                sa.and_(
                    operator_account.c.id == session.c.operator_id,
                    operator_account.c.workspace_id == session.c.workspace_id,
                ),
            )
            .where(
                session.c.token_digest == token_digest(session_token),
                session.c.revoked_at.is_(None),
                session.c.idle_expires_at > now,
                session.c.absolute_expires_at > now,
                operator_account.c.active.is_(True),
            )
        )
        if lock:
            statement = statement.with_for_update()
        return connection.execute(statement).mappings().one_or_none()
