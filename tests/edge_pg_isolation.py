"""Isolated PostgreSQL schema helper for Edge-Cloud MCP integration tests.

Creates a dedicated per-test schema (`test_edge_<hex>`) mirroring the exact
Alembic-migrated M1/M2 tables from `public` with schema-local foreign keys and
sets `search_path = "<schema>,public"` on the test connection pool. This
eliminates background OutboxRelay/Sweeper interference from live FastAPI/Worker
processes and guarantees deterministic test assertions.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from uuid import uuid4

import asyncpg
from dotenv import dotenv_values

_EDGE_TABLES = (
    "device_sessions",
    "device_recovery_challenges",
    "session_access_bindings",
    "research_round_checkpoints",
    "research_step_observations",
    "client_tool_calls",
    "client_tool_outbox",
    "client_tool_fallback_outbox",
)


def edge_test_db_dsn() -> str:
    env_file = dotenv_values(Path(__file__).parents[1] / ".env")
    url = os.getenv("DATABASE_URL") or env_file.get("DATABASE_URL")
    if url:
        return url.replace("postgresql+asyncpg://", "postgresql://", 1)
    host = os.getenv("POSTGRES_HOST") or env_file.get("POSTGRES_HOST") or "127.0.0.1"
    port = os.getenv("POSTGRES_PORT") or env_file.get("POSTGRES_PORT") or "5432"
    db = os.getenv("POSTGRES_DB") or env_file.get("POSTGRES_DB") or "postgres"
    user = os.getenv("POSTGRES_USER") or env_file.get("POSTGRES_USER") or "postgres"
    pw = os.getenv("POSTGRES_PASSWORD") or env_file.get("POSTGRES_PASSWORD") or ""
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


@asynccontextmanager
async def isolated_edge_pg_pool(
    *,
    min_size: int = 2,
    max_size: int = 10,
) -> AsyncIterator[asyncpg.Pool]:
    """Yield an asyncpg pool pinned to a fresh isolated schema and drop it on exit."""
    dsn = edge_test_db_dsn()
    schema = f"test_edge_{uuid4().hex[:12]}"
    admin_conn = await asyncpg.connect(dsn)
    try:
        await admin_conn.execute(f'CREATE SCHEMA "{schema}"')
        for table in _EDGE_TABLES:
            await admin_conn.execute(
                f'CREATE TABLE "{schema}"."{table}" (LIKE public."{table}" INCLUDING ALL)'
            )
        # Re-attach schema-local foreign keys so CASCADE/FK checks stay inside the isolated schema
        await admin_conn.execute(
            f'ALTER TABLE "{schema}".device_recovery_challenges '
            f'ADD CONSTRAINT fk_drc_dev FOREIGN KEY (device_id) '
            f'REFERENCES "{schema}".device_sessions(device_id) ON DELETE CASCADE'
        )
        await admin_conn.execute(
            f'ALTER TABLE "{schema}".session_access_bindings '
            f'ADD CONSTRAINT fk_sab_dev FOREIGN KEY (executor_device_id) '
            f'REFERENCES "{schema}".device_sessions(device_id) ON DELETE SET NULL'
        )
        await admin_conn.execute(
            f'ALTER TABLE "{schema}".client_tool_calls '
            f'ADD CONSTRAINT fk_ctc_dev FOREIGN KEY (target_device_id) '
            f'REFERENCES "{schema}".device_sessions(device_id)'
        )
        await admin_conn.execute(
            f'ALTER TABLE "{schema}".client_tool_outbox '
            f'ADD CONSTRAINT fk_cto_call FOREIGN KEY (call_id) '
            f'REFERENCES "{schema}".client_tool_calls(call_id) ON DELETE CASCADE'
        )
        await admin_conn.execute(
            f'ALTER TABLE "{schema}".client_tool_fallback_outbox '
            f'ADD CONSTRAINT fk_ctfo_call FOREIGN KEY (call_id) '
            f'REFERENCES "{schema}".client_tool_calls(call_id) ON DELETE CASCADE'
        )
    finally:
        await admin_conn.close()

    pool = await asyncpg.create_pool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        server_settings={"search_path": f'"{schema}", public'},
    )
    try:
        yield pool
    finally:
        await pool.close()
        cleanup_conn = await asyncpg.connect(dsn)
        try:
            await cleanup_conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup_conn.close()
