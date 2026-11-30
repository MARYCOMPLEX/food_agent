# -*- coding: utf-8 -*-
"""
VectorSearchMixin - pgvector-based vector similarity search with strict tenant isolation
and deterministic keyword fallback when embeddings are unavailable.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Any, Dict, List, Optional

from loguru import logger

_STOPWORDS = (
    "我之前",
    "之前",
    "上次",
    "上次搜",
    "搜过",
    "收藏过",
    "收藏",
    "吃过",
    "去过",
    "推荐几家",
    "求推荐",
    "推荐",
    "哪些",
    "哪家",
    "什么",
    "叫啥",
    "来着",
    "名字",
    "顺便",
    "按我",
    "平时",
    "口味",
    "查一下",
    "帮我查",
    "帮我",
    "请问",
    "怎么",
    "好店",
    "美食推荐",
)

_PARTICLE_SPLIT_RE = re.compile(r"[，。！？!?、\s/｜|,.;:：；的或和与及去在吃找看有里上]+")


def _parse_uuid_silent(raw: Any) -> Optional[uuid.UUID]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, uuid.UUID):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, AttributeError, TypeError):
        if text.startswith("session-"):
            try:
                return uuid.UUID(text[8:].strip())
            except (ValueError, AttributeError, TypeError):
                return None
        return None


def _parse_strict_uuid(raw: Any) -> Optional[uuid.UUID]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, uuid.UUID):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, AttributeError, TypeError):
        return None


def _extract_search_keywords(query: str) -> List[str]:
    text = str(query or "").strip()
    if not text:
        return []
    cleaned = text
    for sw in _STOPWORDS:
        cleaned = cleaned.replace(sw, " ")
    tokens: List[str] = []
    for part in _PARTICLE_SPLIT_RE.split(cleaned):
        tok = part.strip()
        if len(tok) >= 2 and tok not in tokens:
            tokens.append(tok)
            if len(tok) >= 3 and tok.endswith(("店", "馆")) and len(tok[:-1]) >= 2:
                stem = tok[:-1]
                if stem not in tokens:
                    tokens.append(stem)
    if not tokens and len(text) >= 2:
        for fallback_tok in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,6}", text):
            if fallback_tok not in _STOPWORDS and fallback_tok not in tokens:
                tokens.append(fallback_tok)
    return tokens[:8]


def _parse_metadata_col(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


class VectorSearchMixin:
    """
    Mixin providing vector similarity search (with tenant-isolated keyword fallback)
    and user-bound message persistence for PostgresStorage.

    Expects the host class to provide:
        self._pool: asyncpg connection pool
        self._initialized: bool
        self._pgvector_available: bool
        self._embedding_service: optional embedding service
    """

    async def _resolve_chat_user_uuid(
        self,
        conn: Any,
        user_id: Optional[str],
        *,
        create_if_missing: bool = False,
    ) -> Optional[uuid.UUID]:
        if not user_id:
            return None
        direct = _parse_strict_uuid(user_id)
        if direct is not None:
            return direct
        clean_id = str(user_id).strip()
        if not clean_id:
            return None
        try:
            candidates = [clean_id]
            if clean_id.startswith("user_") and len(clean_id) > 5:
                candidates.append("dev_" + clean_id[5:])
            elif clean_id.startswith("dev_") and len(clean_id) > 4:
                candidates.append("user_" + clean_id[4:])
            for cand in candidates:
                row = await conn.fetchrow("SELECT id FROM users WHERE device_id = $1", cand)
                if row and row["id"]:
                    return _parse_strict_uuid(row["id"])
            if create_if_missing:
                row = await conn.fetchrow(
                    """
                    INSERT INTO users (device_id) VALUES ($1)
                    ON CONFLICT (device_id) DO UPDATE SET updated_at = users.updated_at
                    RETURNING id
                    """,
                    clean_id,
                )
                if row and row["id"]:
                    return _parse_strict_uuid(row["id"])
        except Exception:
            if create_if_missing:
                return uuid.uuid5(uuid.NAMESPACE_URL, f"food-agent-subject:{clean_id}")
        return None

    async def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        user_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        generate_embedding: bool = True,
    ) -> Optional[int]:
        """Persist a chat message with guaranteed user_id resolution into chat_history."""
        if not self._initialized or not self._pool:
            return None
        parsed_sid = _parse_uuid_silent(session_id)
        if parsed_sid is None:
            return None

        try:
            embedding = None
            min_len = int(getattr(self, "MIN_EMBEDDING_LENGTH", 10))
            if (
                generate_embedding
                and getattr(self, "_pgvector_available", False)
                and len(content or "") >= min_len
            ):
                embedding = await self._generate_embedding(content)

            async with self._pool.acquire() as conn:
                resolved_uid = await self._resolve_chat_user_uuid(
                    conn, user_id, create_if_missing=bool(user_id)
                )
                if embedding:
                    return await conn.fetchval(
                        """
                        INSERT INTO chat_history (session_id, user_id, role, content, embedding, metadata)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        RETURNING id
                        """,
                        parsed_sid,
                        resolved_uid,
                        role,
                        content,
                        str(embedding),
                        json.dumps(metadata or {}, ensure_ascii=False),
                    )
                return await conn.fetchval(
                    """
                    INSERT INTO chat_history (session_id, user_id, role, content, metadata)
                    VALUES ($1, $2, $3, $4, $5)
                    RETURNING id
                    """,
                    parsed_sid,
                    resolved_uid,
                    role,
                    content,
                    json.dumps(metadata or {}, ensure_ascii=False),
                )
        except Exception as e:
            logger.error(f"add_message failed: {e}")
            return None

    async def search_similar(
        self,
        query: str,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 5,
        min_similarity: float = 0.7,
    ) -> List[Any]:
        """
        Search for similar messages using pgvector similarity, falling back to
        strictly tenant-isolated text keyword matching when embeddings are NULL.

        Never returns cross-tenant/cross-user records: requires at least one of
        ``user_id`` or ``session_id``.
        """
        if not self._initialized or not self._pool:
            return []

        if not user_id and not session_id:
            return []

        parsed_sid = _parse_uuid_silent(session_id) if session_id else None
        if session_id and parsed_sid is None and not user_id:
            return []

        try:
            from food_agent.services.postgres_storage import ChatHistoryRecord

            async with self._pool.acquire() as conn:
                resolved_uid: Optional[uuid.UUID] = None
                if user_id:
                    resolved_uid = await self._resolve_chat_user_uuid(
                        conn, user_id, create_if_missing=False
                    )
                    if resolved_uid is None:
                        return []

                # 1. Try pgvector similarity search when embedding is available
                query_embedding = (
                    await self._generate_embedding(query)
                    if getattr(self, "_pgvector_available", False)
                    else None
                )
                if query_embedding:
                    if parsed_sid is not None and resolved_uid is not None:
                        vec_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at,
                                   1 - (embedding <=> $1) as similarity
                            FROM chat_history
                            WHERE session_id = $2
                              AND user_id = $3
                              AND embedding IS NOT NULL
                              AND 1 - (embedding <=> $1) >= $4
                            ORDER BY embedding <=> $1
                            LIMIT $5
                            """,
                            str(query_embedding),
                            parsed_sid,
                            resolved_uid,
                            min_similarity,
                            limit,
                        )
                    elif resolved_uid is not None:
                        vec_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at,
                                   1 - (embedding <=> $1) as similarity
                            FROM chat_history
                            WHERE user_id = $2
                              AND embedding IS NOT NULL
                              AND 1 - (embedding <=> $1) >= $3
                            ORDER BY embedding <=> $1
                            LIMIT $4
                            """,
                            str(query_embedding),
                            resolved_uid,
                            min_similarity,
                            limit,
                        )
                    else:
                        vec_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at,
                                   1 - (embedding <=> $1) as similarity
                            FROM chat_history
                            WHERE session_id = $2
                              AND embedding IS NOT NULL
                              AND 1 - (embedding <=> $1) >= $3
                            ORDER BY embedding <=> $1
                            LIMIT $4
                            """,
                            str(query_embedding),
                            parsed_sid,
                            min_similarity,
                            limit,
                        )
                    if vec_rows:
                        return [
                            ChatHistoryRecord(
                                id=row["id"],
                                session_id=str(row["session_id"]),
                                user_id=str(row["user_id"]) if row["user_id"] else None,
                                role=row["role"],
                                content=row["content"],
                                metadata={**_parse_metadata_col(row["metadata"]), "similarity": row["similarity"]},
                                created_at=row["created_at"],
                            )
                            for row in vec_rows
                        ]

                # 2. Keyword text fallback strictly isolated by user_id / session_id
                keywords = _extract_search_keywords(query)
                patterns = [f"%{kw}%" for kw in keywords]

                if parsed_sid is not None and resolved_uid is not None:
                    if patterns:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE session_id = $1 AND user_id = $2 AND content ILIKE ANY($3::text[])
                            ORDER BY created_at DESC
                            LIMIT $4
                            """,
                            parsed_sid,
                            resolved_uid,
                            patterns,
                            limit,
                        )
                    else:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE session_id = $1 AND user_id = $2
                            ORDER BY created_at DESC
                            LIMIT $3
                            """,
                            parsed_sid,
                            resolved_uid,
                            limit,
                        )
                elif resolved_uid is not None:
                    if patterns:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE user_id = $1 AND content ILIKE ANY($2::text[])
                            ORDER BY created_at DESC
                            LIMIT $3
                            """,
                            resolved_uid,
                            patterns,
                            limit,
                        )
                    else:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE user_id = $1
                            ORDER BY created_at DESC
                            LIMIT $2
                            """,
                            resolved_uid,
                            limit,
                        )
                else:
                    if patterns:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE session_id = $1 AND content ILIKE ANY($2::text[])
                            ORDER BY created_at DESC
                            LIMIT $3
                            """,
                            parsed_sid,
                            patterns,
                            limit,
                        )
                    else:
                        kw_rows = await conn.fetch(
                            """
                            SELECT id, session_id, user_id, role, content, metadata, created_at
                            FROM chat_history
                            WHERE session_id = $1
                            ORDER BY created_at DESC
                            LIMIT $2
                            """,
                            parsed_sid,
                            limit,
                        )

                results: List[Any] = []
                for row in kw_rows:
                    content_str = str(row["content"] or "")
                    if keywords:
                        hits = sum(1 for kw in keywords if kw.lower() in content_str.lower())
                        sim = round(min(0.95, 0.65 + 0.30 * (hits / max(len(keywords), 1))), 2)
                    else:
                        sim = 0.65
                    results.append(
                        ChatHistoryRecord(
                            id=row["id"],
                            session_id=str(row["session_id"]),
                            user_id=str(row["user_id"]) if row["user_id"] else None,
                            role=row["role"],
                            content=content_str,
                            metadata={**_parse_metadata_col(row["metadata"]), "similarity": sim, "match_mode": "keyword_fallback"},
                            created_at=row["created_at"],
                        )
                    )
                return results

        except Exception as e:
            logger.error(f"search_similar failed: {e}")
            return []

    async def search_similar_context(
        self,
        query: str,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """Search similar or keyword-matched chat history strictly isolated by user_id/session_id."""
        records = await self.search_similar(
            query=query,
            session_id=session_id,
            user_id=user_id,
            limit=limit,
        )
        return [r.to_dict() for r in records]

    async def _generate_embedding(self, text: str) -> Optional[List[float]]:
        """
        Generate embedding for text.

        Uses environment variables:
            EMBEDDING_API_KEY: API key for embedding service
            EMBEDDING_API_BASE: Base URL for embedding API
            EMBEDDING_MODEL: Model name for embeddings
        """
        if self._embedding_service:
            return await self._embedding_service.embed(text)

        api_key = os.getenv("EMBEDDING_API_KEY")
        api_base = os.getenv("EMBEDDING_API_BASE")
        model = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")

        if not api_key:
            logger.debug("EMBEDDING_API_KEY not set, skipping embedding")
            return None

        try:
            from langchain_openai import OpenAIEmbeddings

            embeddings = OpenAIEmbeddings(
                model=model,
                openai_api_key=api_key,
                openai_api_base=api_base,
            )
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                lambda: embeddings.embed_query(text),
            )
            return result
        except Exception as e:
            logger.warning(f"Embedding generation failed: {e}")
            return None
