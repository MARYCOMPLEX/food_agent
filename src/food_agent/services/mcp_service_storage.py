# -*- coding: utf-8 -*-
"""Persistent storage for modular MCP and account service configurations.

PostgreSQL schema (`mcp_services`) is provisioned exclusively by Alembic.
Local file persistence supports existing SQLite databases (`mcp_services`) without
runtime DDL and JSON file stores for isolated unit tests.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, List, Optional

from loguru import logger

from food_agent.contracts.account_service import (
    AccountServiceConfig,
    AccountServiceProtocol,
    PlatformChannel,
)

from .user_storage import get_user_storage_service

_MCP_FILE_LOCK = threading.RLock()


def _has_existing_sqlite_table(path_str: str, table_name: str) -> bool:
    p = Path(path_str)
    if not p.exists() or not p.is_file() or p.stat().st_size < 100:
        return False
    try:
        with p.open("rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False
        with sqlite3.connect(path_str) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            return row is not None
    except Exception:
        return False


class MCPServiceStorage:
    """Persistent store for MCP data source services.

    Provides asynchronous CRUD operations, safe transactional writes,
    and automatic seeding from ambient configuration (.env) on initial startup.
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        self._is_default_store = db_path is None
        if db_path is None:
            default_dir = Path("data")
            default_dir.mkdir(parents=True, exist_ok=True)
            self._db_path = str(default_dir / "mcp_services.db")
        else:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            self._db_path = db_path
        self._initialized = False

    def _use_sqlite(self) -> bool:
        return _has_existing_sqlite_table(self._db_path, "mcp_services")

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _read_json_records(self) -> list[dict[str, Any]]:
        p = Path(self._db_path)
        if not p.exists() or p.stat().st_size == 0:
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("mcp_services"), list):
                return [dict(item) for item in raw["mcp_services"] if isinstance(item, dict)]
            if isinstance(raw, list):
                return [dict(item) for item in raw if isinstance(item, dict)]
        except Exception:
            pass
        return []

    def _write_json_records(self, records: list[dict[str, Any]]) -> None:
        p = Path(self._db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        existing_root: dict[str, Any] = {}
        if p.exists() and p.stat().st_size > 0:
            with suppress(Exception):
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing_root = parsed
        existing_root["mcp_services"] = records
        tmp_p = p.with_suffix(p.suffix + ".tmp")
        tmp_p.write_text(json.dumps(existing_root, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_p.replace(p)

    def _init_sync(self) -> None:
        with _MCP_FILE_LOCK:
            if not self._use_sqlite():
                p = Path(self._db_path)
                if not p.exists():
                    self._write_json_records([])

    async def initialize(self, seed_json: Optional[str] = None) -> None:
        """Initialize the storage state without runtime DDL."""
        await asyncio.to_thread(self._init_sync)
        self._initialized = True
        if seed_json:
            await self._seed_from_json(seed_json)

    async def _seed_from_json(self, raw_json: str) -> None:
        try:
            items = json.loads(raw_json)
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict) or "service_id" not in item:
                    continue
                channels = item.get("channels", [])
                if isinstance(channels, (list, tuple)):
                    channel_list = [c if isinstance(c, str) else c.value for c in channels]
                else:
                    channel_list = [str(channels)]

                display_name = item.get("name") or item.get("service_id")
                await self.save_service(
                    {
                        "service_id": item["service_id"],
                        "name": display_name,
                        "base_url": str(item["base_url"]),
                        "mcp_url": str(item["mcp_url"]) if item.get("mcp_url") else None,
                        "protocol": item.get("protocol", "http+mcp"),
                        "channels": channel_list,
                        "capabilities": list(item.get("capabilities", [])),
                        "auth_ref": item.get("auth_ref"),
                        "timeout_seconds": float(item.get("timeout_seconds", 30.0)),
                        "enabled": bool(item.get("enabled", True)),
                    }
                )
            logger.info("Successfully seeded MCP services from ambient configuration")
        except Exception as exc:
            logger.warning(f"Failed to seed MCP services from ambient JSON: {exc}")

    def _format_record(self, raw: dict[str, Any]) -> dict[str, Any]:
        data = dict(raw)
        ch = data.get("channels", [])
        if isinstance(ch, str):
            ch = json.loads(ch)
        cap = data.get("capabilities", [])
        if isinstance(cap, str):
            cap = json.loads(cap)
        data["channels"] = list(ch)
        data["capabilities"] = list(cap)
        data["enabled"] = bool(data.get("enabled", True))
        return data

    def _list_sync(self, enabled_only: bool) -> List[dict[str, Any]]:
        with _MCP_FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    query = "SELECT * FROM mcp_services"
                    if enabled_only:
                        query += " WHERE enabled = 1"
                    query += " ORDER BY created_at ASC"
                    cursor = conn.execute(query)
                    return [self._format_record(dict(row)) for row in cursor.fetchall()]

            records = self._read_json_records()
            filtered = [r for r in records if (not enabled_only or bool(r.get("enabled", True)))]
            filtered.sort(key=lambda x: str(x.get("created_at") or ""))
            return [self._format_record(r) for r in filtered]

    async def list_services(self, enabled_only: bool = False) -> List[dict[str, Any]]:
        """List all MCP services, optionally filtering for only enabled services."""
        return await asyncio.to_thread(self._list_sync, enabled_only)

    def _get_sync(self, service_id: str) -> Optional[dict[str, Any]]:
        with _MCP_FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "SELECT * FROM mcp_services WHERE service_id = ?", (service_id,)
                    )
                    row = cursor.fetchone()
                    return self._format_record(dict(row)) if row else None

            for r in self._read_json_records():
                if r.get("service_id") == service_id:
                    return self._format_record(r)
            return None

    async def get_service(self, service_id: str) -> Optional[dict[str, Any]]:
        """Retrieve one MCP service configuration by service_id."""
        return await asyncio.to_thread(self._get_sync, service_id)

    async def _sync_pg_upsert(self, saved: dict[str, Any]) -> None:
        if not self._is_default_store:
            return
        with suppress(Exception):
            storage = await get_user_storage_service()
            if not storage.is_initialized or storage.pool is None:
                return
            async with storage.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO mcp_services (
                        service_id, name, base_url, mcp_url, protocol,
                        channels, capabilities, auth_ref, timeout_seconds,
                        enabled, created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9, $10, NOW(), NOW())
                    ON CONFLICT (service_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        base_url = EXCLUDED.base_url,
                        mcp_url = EXCLUDED.mcp_url,
                        protocol = EXCLUDED.protocol,
                        channels = EXCLUDED.channels,
                        capabilities = EXCLUDED.capabilities,
                        auth_ref = EXCLUDED.auth_ref,
                        timeout_seconds = EXCLUDED.timeout_seconds,
                        enabled = EXCLUDED.enabled,
                        updated_at = NOW()
                    """,
                    saved["service_id"],
                    saved["name"],
                    saved["base_url"],
                    saved["mcp_url"],
                    saved["protocol"],
                    json.dumps(saved["channels"], ensure_ascii=False),
                    json.dumps(saved["capabilities"], ensure_ascii=False),
                    saved["auth_ref"],
                    float(saved["timeout_seconds"]),
                    bool(saved["enabled"]),
                )

    def _save_sync(self, record: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        service_id = str(record["service_id"]).strip()
        name = str(record.get("name") or service_id).strip()
        base_url = str(record["base_url"]).strip()
        mcp_url = str(record["mcp_url"]).strip() if record.get("mcp_url") else None
        protocol = str(record.get("protocol") or "http+mcp").strip()
        channels_list = list(record.get("channels", []))
        capabilities_list = list(record.get("capabilities", []))
        channels = json.dumps(channels_list)
        capabilities = json.dumps(capabilities_list)
        auth_ref = str(record["auth_ref"]).strip() if record.get("auth_ref") else None
        timeout_seconds = float(record.get("timeout_seconds", 30.0))
        enabled = 1 if record.get("enabled", True) else 0

        with _MCP_FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "SELECT created_at FROM mcp_services WHERE service_id = ?", (service_id,)
                    )
                    existing = cursor.fetchone()
                    if existing:
                        created_at = existing["created_at"]
                        conn.execute(
                            """
                            UPDATE mcp_services
                            SET name = ?, base_url = ?, mcp_url = ?, protocol = ?,
                                channels = ?, capabilities = ?, auth_ref = ?,
                                timeout_seconds = ?, enabled = ?, updated_at = ?
                            WHERE service_id = ?
                            """,
                            (
                                name, base_url, mcp_url, protocol, channels, capabilities,
                                auth_ref, timeout_seconds, enabled, now, service_id,
                            ),
                        )
                    else:
                        created_at = now
                        conn.execute(
                            """
                            INSERT INTO mcp_services (
                                service_id, name, base_url, mcp_url, protocol,
                                channels, capabilities, auth_ref, timeout_seconds,
                                enabled, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                service_id, name, base_url, mcp_url, protocol, channels,
                                capabilities, auth_ref, timeout_seconds, enabled, created_at, now,
                            ),
                        )
                    conn.commit()
            else:
                records = self._read_json_records()
                existing_rec = next((r for r in records if r.get("service_id") == service_id), None)
                if existing_rec is not None:
                    created_at = str(existing_rec.get("created_at") or now)
                    existing_rec.update(
                        {
                            "name": name,
                            "base_url": base_url,
                            "mcp_url": mcp_url,
                            "protocol": protocol,
                            "channels": channels_list,
                            "capabilities": capabilities_list,
                            "auth_ref": auth_ref,
                            "timeout_seconds": timeout_seconds,
                            "enabled": enabled,
                            "updated_at": now,
                        }
                    )
                else:
                    created_at = now
                    records.append(
                        {
                            "service_id": service_id,
                            "name": name,
                            "base_url": base_url,
                            "mcp_url": mcp_url,
                            "protocol": protocol,
                            "channels": channels_list,
                            "capabilities": capabilities_list,
                            "auth_ref": auth_ref,
                            "timeout_seconds": timeout_seconds,
                            "enabled": enabled,
                            "created_at": created_at,
                            "updated_at": now,
                        }
                    )
                self._write_json_records(records)

        return {
            "service_id": service_id,
            "name": name,
            "base_url": base_url,
            "mcp_url": mcp_url,
            "protocol": protocol,
            "channels": channels_list,
            "capabilities": capabilities_list,
            "auth_ref": auth_ref,
            "timeout_seconds": timeout_seconds,
            "enabled": bool(enabled),
            "created_at": created_at,
            "updated_at": now,
        }

    async def save_service(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert or update an MCP service in persistent storage."""
        saved = await asyncio.to_thread(self._save_sync, record)
        await self._sync_pg_upsert(saved)
        return saved

    def _delete_sync(self, service_id: str) -> bool:
        with _MCP_FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "DELETE FROM mcp_services WHERE service_id = ?", (service_id,)
                    )
                    conn.commit()
                    return cursor.rowcount > 0
            records = self._read_json_records()
            next_records = [r for r in records if r.get("service_id") != service_id]
            if len(next_records) < len(records):
                self._write_json_records(next_records)
                return True
            return False

    async def delete_service(self, service_id: str) -> bool:
        """Delete an MCP service from persistent storage."""
        deleted = await asyncio.to_thread(self._delete_sync, service_id)
        if deleted and self._is_default_store:
            with suppress(Exception):
                storage = await get_user_storage_service()
                if storage.is_initialized and storage.pool is not None:
                    async with storage.pool.acquire() as conn:
                        await conn.execute("DELETE FROM mcp_services WHERE service_id = $1", service_id)
        return deleted

    def _set_enabled_sync(self, service_id: str, enabled: bool) -> Optional[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        with _MCP_FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "UPDATE mcp_services SET enabled = ?, updated_at = ? WHERE service_id = ?",
                        (1 if enabled else 0, now, service_id),
                    )
                    conn.commit()
                    if cursor.rowcount == 0:
                        return None
                    return self._get_sync(service_id)
            records = self._read_json_records()
            for r in records:
                if r.get("service_id") == service_id:
                    r["enabled"] = 1 if enabled else 0
                    r["updated_at"] = now
                    self._write_json_records(records)
                    return self._format_record(r)
            return None

    async def set_service_enabled(
        self, service_id: str, enabled: bool
    ) -> Optional[dict[str, Any]]:
        """Toggle the enabled status of an MCP service."""
        res = await asyncio.to_thread(self._set_enabled_sync, service_id, enabled)
        if res is not None:
            await self._sync_pg_upsert(res)
        return res

    @staticmethod
    def to_account_service_config(record: dict[str, Any]) -> AccountServiceConfig:
        """Convert a stored service dictionary to an immutable AccountServiceConfig model."""
        channels = tuple(PlatformChannel(c) for c in record.get("channels", []))
        protocol = AccountServiceProtocol(record.get("protocol", "http+mcp"))
        return AccountServiceConfig(
            service_id=record["service_id"],
            base_url=record["base_url"],
            mcp_url=record.get("mcp_url") or None,
            protocol=protocol,
            channels=channels,
            capabilities=tuple(record.get("capabilities", ())),
            timeout_seconds=float(record.get("timeout_seconds", 30.0)),
            auth_ref=record.get("auth_ref") or None,
        )
