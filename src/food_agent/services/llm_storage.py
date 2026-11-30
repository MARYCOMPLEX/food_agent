# -*- coding: utf-8 -*-
"""Persistent storage for dynamic LLM model and provider configurations.

PostgreSQL schema (`llm_configs`) is provisioned exclusively by Alembic.
Local file persistence supports existing SQLite databases (`llm_models`) without
runtime DDL and JSON file stores for isolated unit tests.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, List, Optional

from loguru import logger

from .user_storage import get_user_storage_service

_FILE_LOCK = threading.RLock()


def mask_api_key(key: str | None) -> str:
    """Mask an API key for safe display in UI/logs, showing only first 7 and last 4 chars."""
    if not key:
        return "未设置"
    if len(key) <= 12:
        return "********"
    return f"{key[:7]}********{key[-4:]}"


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


class LLMConfigStorage:
    """Persistent store for LLM provider and model configurations.

    Allows dynamic addition, deletion, tuning, and default switching of models
    without editing environment variables or restarting the backend server.
    """

    _instance: Optional[LLMConfigStorage] = None

    @classmethod
    def get_instance(cls, db_path: Optional[str] = None) -> LLMConfigStorage:
        if cls._instance is None:
            cls._instance = cls(db_path)
        return cls._instance

    @classmethod
    def has_custom_instance(cls) -> bool:
        inst = cls._instance
        return inst is not None and not inst.is_default_store

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.is_default_store = db_path is None
        self._is_default_store = self.is_default_store
        if db_path is None:
            default_dir = Path("data")
            default_dir.mkdir(parents=True, exist_ok=True)
            self._db_path = str(default_dir / "mcp_services.db")
        else:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            self._db_path = db_path
        self._initialized = False

    def _use_sqlite(self) -> bool:
        return _has_existing_sqlite_table(self._db_path, "llm_models")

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
            if isinstance(raw, dict) and isinstance(raw.get("llm_models"), list):
                return [dict(item) for item in raw["llm_models"] if isinstance(item, dict)]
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
        existing_root["llm_models"] = records
        tmp_p = p.with_suffix(p.suffix + ".tmp")
        tmp_p.write_text(json.dumps(existing_root, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_p.replace(p)

    def _init_sync(self) -> None:
        with _FILE_LOCK:
            if not self._use_sqlite():
                p = Path(self._db_path)
                if not p.exists():
                    self._write_json_records([])

    def initialize_sync(self) -> None:
        """Initialize storage state synchronously without runtime DDL."""
        self._init_sync()
        self._initialized = True

    async def initialize(self) -> None:
        """Initialize storage state."""
        await asyncio.to_thread(self.initialize_sync)

    def _format_record(self, raw: dict[str, Any], mask_key: bool = True) -> dict[str, Any]:
        data = dict(raw)
        data["is_default"] = bool(data.get("is_default"))
        data["is_user_selectable"] = bool(data.get("is_user_selectable", True))
        data["masked_api_key"] = mask_api_key(data.get("api_key"))
        if mask_key:
            data.pop("api_key", None)
        return data

    def _list_sync(self, user_selectable_only: bool, mask_key: bool) -> List[dict[str, Any]]:
        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    count_check = conn.execute("SELECT COUNT(*) FROM llm_models").fetchone()
                    if count_check and count_check[0] > 0:
                        def_check = conn.execute("SELECT COUNT(*) FROM llm_models WHERE is_default = 1").fetchone()
                        if def_check and def_check[0] == 0:
                            conn.execute(
                                "UPDATE llm_models SET is_default = 1 "
                                "WHERE model_id = (SELECT model_id FROM llm_models ORDER BY created_at ASC LIMIT 1)"
                            )
                            conn.commit()

                    query = "SELECT * FROM llm_models"
                    if user_selectable_only:
                        query += " WHERE is_user_selectable = 1"
                    query += " ORDER BY is_default DESC, created_at ASC"
                    cursor = conn.execute(query)
                    return [self._format_record(dict(row), mask_key=mask_key) for row in cursor.fetchall()]

            records = self._read_json_records()
            if records and not any(bool(r.get("is_default")) for r in records):
                records.sort(key=lambda x: str(x.get("created_at") or ""))
                records[0]["is_default"] = 1
                self._write_json_records(records)
            filtered = [
                r for r in records if (not user_selectable_only or bool(r.get("is_user_selectable", True)))
            ]
            filtered.sort(key=lambda x: (0 if bool(x.get("is_default")) else 1, str(x.get("created_at") or "")))
            return [self._format_record(r, mask_key=mask_key) for r in filtered]

    def list_models_sync(
        self, user_selectable_only: bool = False, mask_key: bool = True
    ) -> List[dict[str, Any]]:
        """List all configured LLM models synchronously."""
        if not self._initialized:
            self.initialize_sync()
        return self._list_sync(user_selectable_only, mask_key)

    async def list_models(
        self, user_selectable_only: bool = False, mask_key: bool = True
    ) -> List[dict[str, Any]]:
        """List all configured LLM models."""
        return await asyncio.to_thread(self._list_sync, user_selectable_only, mask_key)

    def _get_sync(self, identifier: str, mask_key: bool) -> Optional[dict[str, Any]]:
        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "SELECT * FROM llm_models WHERE model_id = ? OR model_name = ?",
                        (identifier, identifier),
                    )
                    row = cursor.fetchone()
                    return self._format_record(dict(row), mask_key=mask_key) if row else None

            for r in self._read_json_records():
                if r.get("model_id") == identifier or r.get("model_name") == identifier:
                    return self._format_record(r, mask_key=mask_key)
            return None

    def get_model_sync(self, identifier: str, mask_key: bool = False) -> Optional[dict[str, Any]]:
        """Get a single model synchronously by model_id or model_name."""
        if not self._initialized:
            self.initialize_sync()
        return self._get_sync(identifier, mask_key)

    async def get_model(self, identifier: str, mask_key: bool = False) -> Optional[dict[str, Any]]:
        """Get a single model by model_id or model_name."""
        return await asyncio.to_thread(self._get_sync, identifier, mask_key)

    def _get_default_sync(self, mask_key: bool) -> Optional[dict[str, Any]]:
        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute(
                        "SELECT * FROM llm_models WHERE is_default = 1 ORDER BY updated_at DESC LIMIT 1"
                    )
                    row = cursor.fetchone()
                    if not row:
                        cursor = conn.execute("SELECT * FROM llm_models ORDER BY created_at ASC LIMIT 1")
                        row = cursor.fetchone()
                    return self._format_record(dict(row), mask_key=mask_key) if row else None

            records = self._read_json_records()
            if not records:
                return None
            defaults = [r for r in records if bool(r.get("is_default"))]
            if defaults:
                defaults.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
                return self._format_record(defaults[0], mask_key=mask_key)
            records.sort(key=lambda x: str(x.get("created_at") or ""))
            return self._format_record(records[0], mask_key=mask_key)

    def get_default_model_sync(self, mask_key: bool = False) -> Optional[dict[str, Any]]:
        """Get the currently active default model configuration synchronously."""
        if not self._initialized:
            self.initialize_sync()
        return self._get_default_sync(mask_key)

    async def get_default_model(self, mask_key: bool = False) -> Optional[dict[str, Any]]:
        """Get the currently active default model configuration."""
        return await asyncio.to_thread(self._get_default_sync, mask_key)

    async def _sync_pg_upsert(self, raw_record: dict[str, Any]) -> None:
        if not self._is_default_store:
            return
        with suppress(Exception):
            storage = await get_user_storage_service()
            if not storage.is_initialized or storage.pool is None:
                return
            async with storage.pool.acquire() as conn:
                if raw_record.get("is_default"):
                    await conn.execute("UPDATE llm_configs SET is_default = FALSE")
                await conn.execute(
                    """
                    INSERT INTO llm_configs (
                        model_id, model_name, display_name, provider, base_url, api_key,
                        temperature, max_tokens, reasoning_effort, is_default, is_user_selectable,
                        created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, NOW(), NOW())
                    ON CONFLICT (model_id) DO UPDATE SET
                        model_name = EXCLUDED.model_name,
                        display_name = EXCLUDED.display_name,
                        provider = EXCLUDED.provider,
                        base_url = EXCLUDED.base_url,
                        api_key = EXCLUDED.api_key,
                        temperature = EXCLUDED.temperature,
                        max_tokens = EXCLUDED.max_tokens,
                        reasoning_effort = EXCLUDED.reasoning_effort,
                        is_default = EXCLUDED.is_default,
                        is_user_selectable = EXCLUDED.is_user_selectable,
                        updated_at = NOW()
                    """,
                    raw_record["model_id"],
                    raw_record["model_name"],
                    raw_record["display_name"],
                    raw_record["provider"],
                    raw_record["base_url"],
                    raw_record["api_key"],
                    float(raw_record["temperature"]),
                    int(raw_record["max_tokens"]),
                    raw_record.get("reasoning_effort"),
                    bool(raw_record["is_default"]),
                    bool(raw_record["is_user_selectable"]),
                )

    def _save_sync(self, record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        model_name = str(record["model_name"]).strip()
        model_id = str(record.get("model_id") or f"model_{model_name.replace('.', '_').replace('-', '_')}").strip()
        display_name = str(record.get("display_name") or model_name).strip()
        provider = str(record.get("provider") or "OpenAI").strip()
        base_url = str(record["base_url"]).strip()
        base_url = re.sub(r"/chat/completions/?$", "", base_url, flags=re.IGNORECASE).rstrip("/")
        if base_url:
            base_url = base_url + "/"
        api_key = str(record.get("api_key") or "").strip()
        temperature = float(record.get("temperature", 0.2))
        max_tokens = int(record.get("max_tokens", 1024))
        reasoning_effort = str(record["reasoning_effort"]).strip() if record.get("reasoning_effort") else None
        is_default = 1 if record.get("is_default", False) else 0
        is_user_selectable = 1 if record.get("is_user_selectable", True) else 0

        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    if is_default:
                        conn.execute("UPDATE llm_models SET is_default = 0")
                    cursor = conn.execute(
                        "SELECT created_at, api_key FROM llm_models WHERE model_id = ?", (model_id,)
                    )
                    existing = cursor.fetchone()
                    if existing:
                        created_at = existing["created_at"]
                        if not api_key or "••••" in api_key or "****" in api_key:
                            api_key = existing["api_key"]
                        conn.execute(
                            """
                            UPDATE llm_models
                            SET model_name = ?, display_name = ?, provider = ?,
                                base_url = ?, api_key = ?, temperature = ?,
                                max_tokens = ?, reasoning_effort = ?, is_default = ?,
                                is_user_selectable = ?, updated_at = ?
                            WHERE model_id = ?
                            """,
                            (
                                model_name, display_name, provider, base_url, api_key,
                                temperature, max_tokens, reasoning_effort, is_default,
                                is_user_selectable, now, model_id,
                            ),
                        )
                    else:
                        created_at = now
                        conn.execute(
                            """
                            INSERT INTO llm_models (
                                model_id, model_name, display_name, provider,
                                base_url, api_key, temperature, max_tokens,
                                reasoning_effort, is_default, is_user_selectable,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                model_id, model_name, display_name, provider, base_url, api_key,
                                temperature, max_tokens, reasoning_effort, is_default,
                                is_user_selectable, created_at, now,
                            ),
                        )
                    conn.commit()
            else:
                records = self._read_json_records()
                if is_default:
                    for r in records:
                        r["is_default"] = 0
                existing_rec = next((r for r in records if r.get("model_id") == model_id), None)
                if existing_rec is not None:
                    created_at = str(existing_rec.get("created_at") or now)
                    if not api_key or "••••" in api_key or "****" in api_key:
                        api_key = str(existing_rec.get("api_key") or "")
                    existing_rec.update(
                        {
                            "model_name": model_name,
                            "display_name": display_name,
                            "provider": provider,
                            "base_url": base_url,
                            "api_key": api_key,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "reasoning_effort": reasoning_effort,
                            "is_default": is_default,
                            "is_user_selectable": is_user_selectable,
                            "updated_at": now,
                        }
                    )
                else:
                    created_at = now
                    records.append(
                        {
                            "model_id": model_id,
                            "model_name": model_name,
                            "display_name": display_name,
                            "provider": provider,
                            "base_url": base_url,
                            "api_key": api_key,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "reasoning_effort": reasoning_effort,
                            "is_default": is_default,
                            "is_user_selectable": is_user_selectable,
                            "created_at": created_at,
                            "updated_at": now,
                        }
                    )
                self._write_json_records(records)

        with suppress(Exception):
            from food_agent.services.llm_service import LLMService

            LLMService.clear_cache()

        raw_saved = {
            "model_id": model_id,
            "model_name": model_name,
            "display_name": display_name,
            "provider": provider,
            "base_url": base_url,
            "api_key": api_key,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
            "is_default": bool(is_default),
            "is_user_selectable": bool(is_user_selectable),
            "created_at": created_at,
            "updated_at": now,
        }
        masked_saved = self._format_record(raw_saved, mask_key=True)
        return masked_saved, raw_saved

    async def save_model(self, record: dict[str, Any]) -> dict[str, Any]:
        """Save (create or update) an LLM model configuration."""
        masked, raw = await asyncio.to_thread(self._save_sync, record)
        await self._sync_pg_upsert(raw)
        return masked

    def _set_default_sync(self, model_id: str) -> Optional[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    conn.execute("UPDATE llm_models SET is_default = 0")
                    cursor = conn.execute(
                        "UPDATE llm_models SET is_default = 1, updated_at = ? WHERE model_id = ?",
                        (now, model_id),
                    )
                    conn.commit()
                    if cursor.rowcount == 0:
                        return None
                    result = self._get_sync(model_id, mask_key=True)
            else:
                records = self._read_json_records()
                found = False
                for r in records:
                    if r.get("model_id") == model_id:
                        r["is_default"] = 1
                        r["updated_at"] = now
                        found = True
                    else:
                        r["is_default"] = 0
                if not found:
                    return None
                self._write_json_records(records)
                result = self._get_sync(model_id, mask_key=True)

        with suppress(Exception):
            from food_agent.services.llm_service import LLMService

            LLMService.clear_cache()

        return result

    async def set_default_model(self, model_id: str) -> Optional[dict[str, Any]]:
        """Set a specified model as the system default."""
        res = await asyncio.to_thread(self._set_default_sync, model_id)
        if res is not None and self._is_default_store:
            with suppress(Exception):
                storage = await get_user_storage_service()
                if storage.is_initialized and storage.pool is not None:
                    async with storage.pool.acquire() as conn:
                        await conn.execute("UPDATE llm_configs SET is_default = FALSE")
                        await conn.execute(
                            "UPDATE llm_configs SET is_default = TRUE, updated_at = NOW() WHERE model_id = $1",
                            model_id,
                        )
        return res

    def _delete_sync(self, model_id: str) -> bool:
        with _FILE_LOCK:
            if self._use_sqlite():
                with self._get_connection() as conn:
                    cursor = conn.execute("DELETE FROM llm_models WHERE model_id = ?", (model_id,))
                    conn.commit()
                    success = cursor.rowcount > 0
            else:
                records = self._read_json_records()
                next_records = [r for r in records if r.get("model_id") != model_id]
                success = len(next_records) < len(records)
                if success:
                    self._write_json_records(next_records)

        if success:
            with suppress(Exception):
                from food_agent.services.llm_service import LLMService

                LLMService.clear_cache()

        return success

    async def delete_model(self, model_id: str) -> bool:
        """Delete an LLM model configuration."""
        deleted = await asyncio.to_thread(self._delete_sync, model_id)
        if deleted and self._is_default_store:
            with suppress(Exception):
                storage = await get_user_storage_service()
                if storage.is_initialized and storage.pool is not None:
                    async with storage.pool.acquire() as conn:
                        await conn.execute("DELETE FROM llm_configs WHERE model_id = $1", model_id)
        return deleted
