# -*- coding: utf-8 -*-
"""Multi-layer (L0 Memory + L1 Redis + L2 PostgreSQL) store for session evidence corpus.

Persists all raw notes, diner comments, extracted candidate shops (including
non-Top-10 backups), and Dianping shop profiles across turns and across
API / Temporal Worker processes so Turn 2+ follow-ups can perform instant
secondary retrieval over the session's collected evidence.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from cachetools import TTLCache
from loguru import logger

from .user_storage import get_user_storage_service

_CORPUS_TTL_SECONDS = 86400  # 24h in Redis
_L0_CACHE: TTLCache[str, dict[str, Any]] = TTLCache(maxsize=256, ttl=3600)


@dataclass
class SessionCorpusRecord:
    """Complete accumulated research evidence for a single conversation session."""

    session_id: str
    target_city: str = ""
    target_district: str = ""
    turn_queries: list[str] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    comments: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    recommendations: dict[str, dict[str, Any]] = field(default_factory=dict)
    controversies: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    @property
    def has_evidence(self) -> bool:
        return bool(self.comments or self.candidates or self.recommendations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "target_city": self.target_city,
            "target_district": self.target_district,
            "turn_queries": list(self.turn_queries),
            "notes": list(self.notes),
            "comments": list(self.comments),
            "candidates": list(self.candidates),
            "profiles": dict(self.profiles),
            "recommendations": dict(self.recommendations),
            "controversies": list(self.controversies),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionCorpusRecord:
        def _ensure_obj(val: Any, default: Any) -> Any:
            if val is None:
                return default
            if isinstance(val, str):
                try:
                    return json.loads(val)
                except Exception:
                    return default
            return val

        turn_queries = _ensure_obj(data.get("turn_queries"), [])
        notes = _ensure_obj(data.get("notes"), [])
        comments = _ensure_obj(data.get("comments"), [])
        candidates = _ensure_obj(data.get("candidates"), [])
        profiles = _ensure_obj(data.get("profiles"), {})
        recommendations = _ensure_obj(data.get("recommendations"), {})
        controversies = _ensure_obj(data.get("controversies"), [])
        return cls(
            session_id=str(data.get("session_id") or ""),
            target_city=str(data.get("target_city") or ""),
            target_district=str(data.get("target_district") or ""),
            turn_queries=[str(q) for q in turn_queries if str(q)] if isinstance(turn_queries, list) else [],
            notes=[dict(n) for n in notes if isinstance(n, Mapping)] if isinstance(notes, list) else [],
            comments=[dict(c) for c in comments if isinstance(c, Mapping)] if isinstance(comments, list) else [],
            candidates=[dict(c) for c in candidates if isinstance(c, Mapping)] if isinstance(candidates, list) else [],
            profiles={str(k): dict(v) for k, v in profiles.items() if isinstance(v, Mapping)} if isinstance(profiles, Mapping) else {},
            recommendations={str(k): dict(v) for k, v in recommendations.items() if isinstance(v, Mapping)} if isinstance(recommendations, Mapping) else {},
            controversies=[dict(c) for c in controversies if isinstance(c, Mapping)] if isinstance(controversies, list) else [],
            updated_at=float(data.get("updated_at") or time.time()) if isinstance(data.get("updated_at"), (int, float)) else time.time(),
        )


class SessionCorpusStore:
    """Cross-process (FastAPI + Temporal Worker) session corpus persistence."""

    def __init__(self) -> None:
        self._pg_table_ready = False
        self._redis_client: Any = None
        self._redis_loop: Any = None
        self._redis_checked = False

    def clear_memory_cache(self) -> None:
        _L0_CACHE.clear()

    async def _get_redis(self) -> Any:
        import asyncio

        current_loop = asyncio.get_running_loop()
        if self._redis_checked and self._redis_loop is current_loop:
            return self._redis_client
        self._redis_checked = True
        self._redis_loop = current_loop
        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            r_host = os.getenv("REDIS_HOST")
            if r_host:
                r_port = os.getenv("REDIS_PORT", "6379")
                r_db = os.getenv("REDIS_DB", "0")
                redis_url = f"redis://{r_host}:{r_port}/{r_db}"
        if not redis_url:
            return None
        try:
            from redis import asyncio as aioredis

            client = aioredis.from_url(redis_url, decode_responses=True)
            await client.ping()
            self._redis_client = client
        except Exception as exc:
            logger.debug(f"SessionCorpusStore Redis unavailable, using PG/L0: {exc}")
            self._redis_client = None
        return self._redis_client

    async def _ensure_pg_pool(self) -> Any:
        try:
            storage = await get_user_storage_service()
        except Exception:
            return None
        pool = storage.pool
        initialized = storage.is_initialized
        if not initialized or pool is None:
            return None
        self._pg_table_ready = True
        return pool

    @staticmethod
    def _redis_key(session_id: str) -> str:
        return f"session:corpus:{session_id}"

    async def load(self, session_id: str) -> SessionCorpusRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None

        # 1. Check Redis first (shared across API & Temporal Worker processes!)
        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(self._redis_key(sid))
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, Mapping):
                        _L0_CACHE[sid] = dict(parsed)
                        return SessionCorpusRecord.from_dict(parsed)
            except Exception as exc:
                logger.debug(f"SessionCorpusStore Redis load failed for {sid}: {exc}")

        # 2. Check PostgreSQL durable table
        pool = await self._ensure_pg_pool()
        if pool is not None:
            try:
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT * FROM session_evidence_corpus WHERE session_id = $1",
                        sid,
                    )
                if row is not None:
                    rec = SessionCorpusRecord.from_dict(dict(row))
                    payload = rec.to_dict()
                    _L0_CACHE[sid] = payload
                    if redis_client is not None:
                        try:
                            await redis_client.set(
                                self._redis_key(sid),
                                json.dumps(payload, ensure_ascii=False, default=str),
                                ex=_CORPUS_TTL_SECONDS,
                            )
                        except Exception:
                            pass
                    return rec
            except Exception as exc:
                logger.debug(f"SessionCorpusStore PG load failed for {sid}: {exc}")

        # 3. Fallback to L0 in-process cache (unit tests & offline runs)
        cached = _L0_CACHE.get(sid)
        if cached is not None:
            return SessionCorpusRecord.from_dict(cached)
        return None

    async def save(self, record: SessionCorpusRecord) -> None:
        sid = str(record.session_id or "").strip()
        if not sid:
            return
        record.updated_at = time.time()
        payload = record.to_dict()
        _L0_CACHE[sid] = payload

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.set(
                    self._redis_key(sid),
                    json.dumps(payload, ensure_ascii=False, default=str),
                    ex=_CORPUS_TTL_SECONDS,
                )
            except Exception as exc:
                logger.debug(f"SessionCorpusStore Redis save failed for {sid}: {exc}")

        pool = await self._ensure_pg_pool()
        if pool is not None:
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        INSERT INTO session_evidence_corpus (
                            session_id, target_city, target_district, turn_queries,
                            notes, comments, candidates, profiles, recommendations,
                            controversies, updated_at
                        ) VALUES (
                            $1, $2, $3, $4::jsonb, $5::jsonb, $6::jsonb,
                            $7::jsonb, $8::jsonb, $9::jsonb, $10::jsonb, NOW()
                        )
                        ON CONFLICT (session_id) DO UPDATE SET
                            target_city = CASE WHEN EXCLUDED.target_city <> '' THEN EXCLUDED.target_city ELSE session_evidence_corpus.target_city END,
                            target_district = CASE WHEN EXCLUDED.target_district <> '' THEN EXCLUDED.target_district ELSE session_evidence_corpus.target_district END,
                            turn_queries = EXCLUDED.turn_queries,
                            notes = EXCLUDED.notes,
                            comments = EXCLUDED.comments,
                            candidates = EXCLUDED.candidates,
                            profiles = EXCLUDED.profiles,
                            recommendations = EXCLUDED.recommendations,
                            controversies = EXCLUDED.controversies,
                            updated_at = NOW()
                        """,
                        sid,
                        record.target_city,
                        record.target_district,
                        json.dumps(record.turn_queries, ensure_ascii=False, default=str),
                        json.dumps(record.notes, ensure_ascii=False, default=str),
                        json.dumps(record.comments, ensure_ascii=False, default=str),
                        json.dumps(record.candidates, ensure_ascii=False, default=str),
                        json.dumps(record.profiles, ensure_ascii=False, default=str),
                        json.dumps(record.recommendations, ensure_ascii=False, default=str),
                        json.dumps(record.controversies, ensure_ascii=False, default=str),
                    )
            except Exception as exc:
                logger.warning(f"SessionCorpusStore PG save failed for {sid}: {exc}")


_GLOBAL_CORPUS_STORE: SessionCorpusStore | None = None


def get_session_corpus_store() -> SessionCorpusStore:
    global _GLOBAL_CORPUS_STORE
    if _GLOBAL_CORPUS_STORE is None:
        _GLOBAL_CORPUS_STORE = SessionCorpusStore()
    return _GLOBAL_CORPUS_STORE
