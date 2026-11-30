# -*- coding: utf-8 -*-
"""Main UserStorageService class and singleton."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
import uuid
from typing import Any, Dict, List, Optional

from loguru import logger

try:
    import asyncpg
    ASYNCPG_AVAILABLE = True
except ImportError:
    ASYNCPG_AVAILABLE = False
    logger.warning("asyncpg not installed, UserStorageService will be disabled")

from food_agent.foundation.schema_authority import assert_postgres_schema_ready

from .converters import ConverterMixin
from .models import User
from .repository import RepositoryMixin, parse_strict_user_uuid
from .schema import REQUIRED_COLUMNS
from .search_results import SearchResultsMixin


class UserStorageService(ConverterMixin, RepositoryMixin, SearchResultsMixin):
    """
    PostgreSQL-based storage for user data.

    Features:
    - User profile management
    - Favorites CRUD
    - Search history CRUD
    - Multi-user isolation via user_id

    Environment Variables:
        DATABASE_URL: Full PostgreSQL URL (takes precedence)
        OR individual settings:
        POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD
    """

    # Anonymous user for backward compatibility
    ANONYMOUS_USER_ID = "00000000-0000-0000-0000-000000000000"
    ANONYMOUS_DEVICE_ID = "anonymous"

    def __init__(self, database_url: Optional[str] = None):
        self._database_url = database_url or self._build_database_url()
        if self._database_url:
            # The release manifest uses SQLAlchemy's async driver scheme;
            # asyncpg itself accepts the plain PostgreSQL URI scheme only.
            self._database_url = self._database_url.replace(
                "postgresql+asyncpg://", "postgresql://", 1
            )
        self._pool: Optional[asyncpg.Pool] = None
        self._pool_loop: Optional[asyncio.AbstractEventLoop] = None
        self._initialized = False
        self._was_initialized_once = False

    def _build_database_url(self) -> Optional[str]:
        """Build database URL from environment variables."""
        url = os.getenv("DATABASE_URL")
        if url:
            return url

        host = os.getenv("POSTGRES_HOST")
        if not host:
            return None

        port = os.getenv("POSTGRES_PORT", "5432")
        db = os.getenv("POSTGRES_DB", "postgres")
        user = os.getenv("POSTGRES_USER", "postgres")
        password = os.getenv("POSTGRES_PASSWORD", "")

        if password:
            return f"postgresql://{user}:{password}@{host}:{port}/{db}"
        return f"postgresql://{user}@{host}:{port}/{db}"

    def _detach_stale_pool(self) -> None:
        """Detach a pool bound to a closed or foreign event loop without awaiting on the dead loop."""
        old_pool = self._pool
        bound_loop = self._pool_loop
        self._pool = None
        self._pool_loop = None
        self._initialized = False
        if old_pool is not None and bound_loop is not None and not bound_loop.is_closed():
            with suppress(Exception):
                old_pool.terminate()

    def _is_pool_stale_for_current_loop(self) -> bool:
        if self._pool is None:
            return True
        is_closing_fn = getattr(self._pool, "is_closing", None)
        if callable(is_closing_fn) and bool(is_closing_fn()):
            return True
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        bound_loop = self._pool_loop
        if bound_loop is not None and (bound_loop is not current_loop or bound_loop.is_closed()):
            return True
        return False

    async def ensure_active_pool(self, *, auto_init: bool = False) -> Any:
        """Return an active pool for the current running event loop, rebuilding if loop changed."""
        if self._pool is not None:
            if not self._is_pool_stale_for_current_loop():
                return self._pool
            self._detach_stale_pool()
            if self._database_url and ASYNCPG_AVAILABLE:
                await self.initialize()
                return self._pool
            return None

        if (auto_init or self._was_initialized_once) and self._database_url and ASYNCPG_AVAILABLE:
            await self.initialize()
            return self._pool
        return None

    async def initialize(self) -> bool:
        """Initialize against the schema provisioned by Alembic."""
        if not ASYNCPG_AVAILABLE:
            logger.warning("asyncpg not available, UserStorageService disabled")
            return False

        if not self._database_url:
            logger.warning("Database URL not configured, UserStorageService disabled")
            return False

        if self._pool is not None and not self._is_pool_stale_for_current_loop() and self._initialized:
            return True

        if self._pool is not None:
            self._detach_stale_pool()

        try:
            current_loop = asyncio.get_running_loop()
            self._pool = await asyncpg.create_pool(
                self._database_url,
                min_size=1,
                max_size=10,
            )
            self._pool_loop = current_loop

            async with self._pool.acquire() as conn:
                await assert_postgres_schema_ready(
                    conn,
                    REQUIRED_COLUMNS,
                    extensions=("pgcrypto", "uuid-ossp"),
                )

                # Ensure anonymous user exists
                await self._ensure_anonymous_user(conn)

            self._initialized = True
            self._was_initialized_once = True
            logger.info("UserStorageService initialized successfully")
            return True

        except Exception as e:
            self._detach_stale_pool()
            logger.error(f"UserStorageService initialization failed: {e}")
            return False

    async def _ensure_anonymous_user(self, conn) -> None:
        """Ensure anonymous user exists for backward compatibility."""
        await conn.execute(
            """
            INSERT INTO users (id, device_id, name)
            VALUES ($1, $2, 'Anonymous')
            ON CONFLICT (id) DO NOTHING
            """,
            uuid.UUID(self.ANONYMOUS_USER_ID),
            self.ANONYMOUS_DEVICE_ID,
        )

    async def close(self) -> None:
        """Close database connection pool safely across event loops."""
        if self._pool:
            old_pool = self._pool
            bound_loop = self._pool_loop
            self._pool = None
            self._pool_loop = None
            self._initialized = False
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if bound_loop is not None and (
                bound_loop.is_closed()
                or (current_loop is not None and bound_loop is not current_loop)
            ):
                if not bound_loop.is_closed():
                    with suppress(Exception):
                        old_pool.terminate()
            else:
                with suppress(Exception):
                    await old_pool.close()

    @property
    def is_initialized(self) -> bool:
        return bool(self._initialized)

    @property
    def pool(self) -> Any:
        return self._pool

    # =========================================================================
    # User Management
    # =========================================================================

    async def get_user_by_device_id(self, device_id: str) -> Optional[User]:
        """Resolve an existing user by device_id (or paired frontend user_/dev_ alias) without creating."""
        pool = await self.ensure_active_pool()
        if not self._initialized or not pool:
            return None
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT * FROM users WHERE device_id = $1",
                    clean_id,
                )
                if row:
                    return self._row_to_user(row)
                if clean_id.startswith("user_") and len(clean_id) > 5:
                    paired_dev = "dev_" + clean_id[5:]
                    row = await conn.fetchrow(
                        "SELECT * FROM users WHERE device_id = $1",
                        paired_dev,
                    )
                    if row:
                        return self._row_to_user(row)
                elif clean_id.startswith("dev_") and len(clean_id) > 4:
                    paired_usr = "user_" + clean_id[4:]
                    row = await conn.fetchrow(
                        "SELECT * FROM users WHERE device_id = $1",
                        paired_usr,
                    )
                    if row:
                        return self._row_to_user(row)
                return None
        except Exception as e:
            logger.error(f"get_user_by_device_id failed: {e}")
            return None

    async def get_or_create_user(self, device_id: str) -> User:
        """Get existing user by device_id or create new one."""
        pool = await self.ensure_active_pool()
        if not self._initialized or not pool:
            return self._anonymous_user()

        clean_id = str(device_id or "").strip()
        if not clean_id:
            return self._anonymous_user()

        direct_uuid = parse_strict_user_uuid(clean_id)
        if direct_uuid is not None:
            existing_by_uuid = await self.get_user(clean_id)
            if existing_by_uuid is not None:
                return existing_by_uuid

        existing = await self.get_user_by_device_id(clean_id)
        if existing is not None:
            return existing

        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO users (device_id) VALUES ($1)
                    ON CONFLICT (device_id) DO UPDATE SET updated_at = users.updated_at
                    RETURNING *
                    """,
                    clean_id,
                )
                return self._row_to_user(row) if row else self._anonymous_user()

        except Exception as e:
            logger.error(f"get_or_create_user failed: {e}")
            return self._anonymous_user()

    async def get_user(self, user_id: str) -> Optional[User]:
        """Get user by UUID or fallback silently to device_id lookup."""
        pool = await self.ensure_active_pool()
        if not self._initialized or not pool:
            return None

        parsed_uuid = parse_strict_user_uuid(user_id)
        if parsed_uuid is None:
            return await self.get_user_by_device_id(user_id)

        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT * FROM users WHERE id = $1",
                    parsed_uuid,
                )
                return self._row_to_user(row) if row else None

        except Exception as e:
            logger.error(f"get_user failed: {e}")
            return None

    async def update_user(
        self,
        user_id: str,
        name: Optional[str] = None,
        username: Optional[str] = None,
        email: Optional[str] = None,
        location: Optional[str] = None,
        settings: Optional[Dict[str, Any]] = None,
    ) -> Optional[User]:
        """Update user profile (auto-resolving non-UUID user_id via get_or_create_user)."""
        pool = await self.ensure_active_pool()
        if not self._initialized or not pool:
            return None

        resolved_uuid = await self._resolve_user_uuid_for_write(user_id)
        if resolved_uuid is None:
            return None

        try:
            async with pool.acquire() as conn:
                updates = []
                params: List[Any] = []
                param_idx = 1

                if name is not None:
                    updates.append(f"name = ${param_idx}")
                    params.append(name)
                    param_idx += 1
                if username is not None:
                    updates.append(f"username = ${param_idx}")
                    params.append(username)
                    param_idx += 1
                if email is not None:
                    updates.append(f"email = ${param_idx}")
                    params.append(email)
                    param_idx += 1
                if location is not None:
                    updates.append(f"location = ${param_idx}")
                    params.append(location)
                    param_idx += 1
                if settings is not None:
                    updates.append(f"settings = ${param_idx}")
                    params.append(json.dumps(settings))
                    param_idx += 1

                if not updates:
                    return await self.get_user(str(resolved_uuid))

                updates.append("updated_at = NOW()")
                params.append(resolved_uuid)

                query = f"""
                    UPDATE users SET {', '.join(updates)}
                    WHERE id = ${param_idx}
                    RETURNING *
                """

                row = await conn.fetchrow(query, *params)
                return self._row_to_user(row) if row else None

        except Exception as e:
            logger.error(f"update_user failed: {e}")
            return None

    async def get_user_stats(self, user_id: str) -> Dict[str, int]:
        """Get user statistics (excluding soft-deleted favorites)."""
        pool = await self.ensure_active_pool()
        if not self._initialized or not pool:
            return {"saved": 0, "reviews": 0, "visited": 0}

        resolved_uuid = await self._resolve_user_uuid_for_read(user_id)
        if resolved_uuid is None:
            return {"saved": 0, "reviews": 0, "visited": 0}

        try:
            async with pool.acquire() as conn:
                saved = await conn.fetchval(
                    "SELECT COUNT(*) FROM favorites WHERE user_id = $1 AND deleted_at IS NULL",
                    resolved_uuid,
                )
                history = await conn.fetchval(
                    "SELECT COUNT(*) FROM search_history WHERE user_id = $1",
                    resolved_uuid,
                )
                return {
                    "saved": saved or 0,
                    "reviews": 0,
                    "visited": history or 0,
                }
        except Exception as e:
            logger.error(f"get_user_stats failed: {e}")
            return {"saved": 0, "reviews": 0, "visited": 0}


# =============================================================================
# Singleton Instance
# =============================================================================

_user_storage_service: Optional[UserStorageService] = None


async def get_user_storage_service() -> UserStorageService:
    """Get or create singleton UserStorageService, refreshing pool if event loop changed."""
    global _user_storage_service
    if _user_storage_service is None:
        _user_storage_service = UserStorageService()
        await _user_storage_service.initialize()
    else:
        await _user_storage_service.ensure_active_pool(auto_init=True)
    return _user_storage_service
