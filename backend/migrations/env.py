"""Alembic environment for InvoiceFlow's PostgreSQL authority schema."""

from __future__ import annotations

from logging.config import fileConfig
import os

from alembic import context
from alembic.util import CommandError
from sqlalchemy import engine_from_config, pool

from app.persistence.models.core import metadata
from app.persistence.models import review as _review  # noqa: F401


config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

database_url = os.environ.get("DATABASE_URL")
if database_url:
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
    # Alembic's INI interpolation turns each %% back into one literal %.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

target_metadata = metadata
_OFFLINE_REVISIONS = {None, "0001_core_authority", "0002_async_effects_deletion"}
_ONLINE_REQUIRED = "0003_dispatch_generation requires an online database connection; remove --sql"


def run_migrations_offline() -> None:
    # Check before begin_transaction or earlier revisions can emit partial SQL.
    try:
        start = context.get_starting_revision_argument()
        destination = context.get_revision_argument()
    except CommandError as error:
        raise CommandError(_ONLINE_REQUIRED) from error
    if start not in _OFFLINE_REVISIONS or destination not in _OFFLINE_REVISIONS:
        raise CommandError(_ONLINE_REQUIRED)
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
