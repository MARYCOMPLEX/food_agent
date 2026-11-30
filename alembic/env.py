"""Alembic environment; schema ownership stays in the checked-in revision."""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from food_agent.foundation.evidence_schema import SHADOW_METADATA
from food_agent.foundation.legacy_schema import LEGACY_METADATA
from food_agent.foundation.memory_schema import MEMORY_METADATA

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Keep every checked-in SQLAlchemy schema metadata visible to Alembic's
# autogenerate and schema-authority checks. Revisions remain the only writer.
target_metadata = (
    SHADOW_METADATA,
    MEMORY_METADATA,
    LEGACY_METADATA,
)


def _resolve_sqlalchemy_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url and not os.getenv("POSTGRES_HOST"):
        try:
            from dotenv import load_dotenv

            load_dotenv(override=False)
            url = os.getenv("DATABASE_URL")
        except Exception:
            pass
    if not url:
        host = os.getenv("POSTGRES_HOST")
        if host:
            port = os.getenv("POSTGRES_PORT", "5432")
            db = os.getenv("POSTGRES_DB", "postgres")
            user = os.getenv("POSTGRES_USER", "postgres")
            pw = os.getenv("POSTGRES_PASSWORD", "")
            url = (
                f"postgresql+asyncpg://{user}:{pw}@{host}:{port}/{db}"
                if pw
                else f"postgresql+asyncpg://{user}@{host}:{port}/{db}"
            )
    if not url:
        url = config.get_main_option("sqlalchemy.url") or ""
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


def run_migrations_offline() -> None:
    url = _resolve_sqlalchemy_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _resolve_sqlalchemy_url()
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
