"""Deployment-only command for provisioning the single local operator."""

from __future__ import annotations

import argparse
import os
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import create_engine

from app.core.config import load_settings
from app.persistence.models.core import operator_account, workspace
from app.security.passwords import hash_password
from app.security.sessions import normalize_operator_identifier


def provision_operator(*, database_url: str, workspace_slug: str, login_name: str, password: str) -> None:
    """Create or rotate the one active local operator without printing secrets."""
    normalized_login = normalize_operator_identifier(login_name)
    if not normalized_login:
        raise ValueError("operator identifier must not be blank")
    password_hash = hash_password(password)
    engine = create_engine(database_url, pool_pre_ping=True, hide_parameters=True)
    try:
        with engine.begin() as connection:
            # A row lock alone cannot serialize two first writers in an empty table.
            connection.exec_driver_sql("LOCK TABLE workspace IN SHARE ROW EXCLUSIVE MODE")
            workspaces = connection.execute(
                sa.select(workspace.c.id, workspace.c.slug).limit(2).with_for_update()
            ).mappings().all()
            if len(workspaces) > 1:
                raise RuntimeError("database contains multiple workspaces")
            if workspaces:
                workspace_row = workspaces[0]
                if workspace_row["slug"] != workspace_slug:
                    raise RuntimeError("configured workspace is not available")
                workspace_id = workspace_row["id"]
            else:
                workspace_id = uuid4()
                connection.execute(
                    sa.insert(workspace).values(id=workspace_id, slug=workspace_slug)
                )
            existing = connection.execute(
                sa.select(operator_account.c.id)
                .where(operator_account.c.workspace_id == workspace_id)
                .with_for_update()
            ).mappings().one_or_none()
            if existing is None:
                connection.execute(
                    sa.insert(operator_account).values(
                        id=uuid4(),
                        workspace_id=workspace_id,
                        login_name=normalized_login,
                        password_hash=password_hash,
                        active=True,
                    )
                )
            else:
                connection.execute(
                    sa.update(operator_account)
                    .where(operator_account.c.id == existing["id"])
                    .values(login_name=normalized_login, password_hash=password_hash, active=True)
                )
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision InvoiceFlow's local operator from an external secret.")
    parser.add_argument("--login-name", required=True)
    parser.add_argument("--password-env", default="INVOICEFLOW_OPERATOR_PASSWORD")
    arguments = parser.parse_args()
    password = os.environ.get(arguments.password_env)
    if not password:
        raise SystemExit("operator password environment variable is required")
    settings = load_settings()
    try:
        provision_operator(
            database_url=settings.database_url,
            workspace_slug=settings.auth_workspace_slug,
            login_name=arguments.login_name,
            password=password,
        )
    except sa.exc.SQLAlchemyError:
        # PostgreSQL diagnostics can include the rejected row, even with bind parameters hidden.
        raise SystemExit("operator provisioning failed in the database") from None


if __name__ == "__main__":
    main()
