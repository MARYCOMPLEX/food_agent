"""Composition-layer session, corpus, and conversational model wiring."""

from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime
import inspect
import json
from typing import Any
import uuid

from loguru import logger

from api.search import state as search_state
from food_agent.composition.adapters import ReliableTaskEventBusPublisher
from food_agent.contracts import (
    TaskEvent,
    TaskProgressProjection,
    TaskStatus,
    register_conversational_llm_factory,
    register_search_session_runtime,
    register_session_corpus_runtime,
)
from food_agent.services import get_session_manager, get_user_storage_service
from food_agent.services.llm_service import LLMService
from food_agent.services.session_corpus_store import get_session_corpus_store


def is_valid_uuid(value: str | None) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        uuid.UUID(text)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


async def resolve_authoritative_user_uuid(
    storage: Any,
    x_user_id: str | None,
    x_device_id: str | None,
) -> str:
    """Resolve (X-User-Id, X-Device-Id) into one canonical users.id UUID."""
    anon_id = getattr(storage, "ANONYMOUS_USER_ID", "00000000-0000-0000-0000-000000000000")
    uid_hdr = str(x_user_id or "").strip() or None
    dev_hdr = str(x_device_id or "").strip() or None

    if uid_hdr and is_valid_uuid(uid_hdr):
        existing = await storage.get_user(uid_hdr)
        if existing is not None:
            return str(existing.id)
        if dev_hdr:
            created = await storage.get_or_create_user(dev_hdr)
            return str(created.id) if created else anon_id
        created = await storage.get_or_create_user(uid_hdr)
        return str(created.id) if created else uid_hdr

    if dev_hdr:
        created = await storage.get_or_create_user(dev_hdr)
        return str(created.id) if created else anon_id

    if uid_hdr:
        created = await storage.get_or_create_user(uid_hdr)
        return str(created.id) if created else anon_id

    return str(anon_id)


class _SessionCorpusRuntimeAdapter:
    async def load(self, session_id: str) -> Any:
        return await get_session_corpus_store().load(session_id)


# Active per-session reliable v1 projection/bus hooks for multi-turn refine mirroring
_REFINE_V1_HOOKS: dict[str, tuple[Any, Any]] = {}


def get_refine_v1_hooks(session_id: str) -> tuple[Any, Any] | None:
    return _REFINE_V1_HOOKS.get(session_id)


async def _find_authoritative_projection(
    projection_store: Any,
    session_id: str,
) -> TaskProgressProjection | None:
    """Resolve the authoritative `task-...` projection for `session_id` and purge any bare-sessionId orphan."""
    proj = await projection_store.get_by_session_id(session_id)
    if proj is not None and str(proj.task_id).startswith("task-"):
        return proj

    storage = await get_user_storage_service()
    if getattr(storage, "is_initialized", False) and storage.pool is not None:
        async with storage.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT payload
                FROM task_progress_projection
                WHERE (payload::jsonb)->>'session_id' = $1
                  AND task_id LIKE 'task-%'
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                session_id,
            )
            if row is not None:
                # Purge any stale bare-sessionId orphan row for this session
                with suppress(Exception):
                    await conn.execute(
                        "DELETE FROM task_progress_projection WHERE task_id = $1 AND task_id NOT LIKE 'task-%'",
                        session_id,
                    )
                raw_p = row["payload"]
                parsed = json.loads(raw_p) if isinstance(raw_p, str) else raw_p
                if isinstance(parsed, dict):
                    return TaskProgressProjection.model_validate(parsed)
    return proj


async def emit_v1_step_progress(
    *,
    session_id: str,
    projection_store: Any,
    event_bus: Any,
    step_id: str,
    progress_ratio: float,
    message: str = "",
) -> None:
    """Mirror intermediate step progress into task_progress_projection and v1 stream."""
    if projection_store is None:
        return
    with suppress(Exception):
        projection = await _find_authoritative_projection(projection_store, session_id)
        if projection is None or not projection.task_id:
            return
        now = datetime.now(UTC)
        bounded = max(0.05, min(0.98, float(progress_ratio)))
        ev_id = f"{projection.task_id}:turn:{projection.turn_id}:{step_id}:{int(now.timestamp() * 1000)}"
        published_id = projection.last_event_id
        if event_bus is not None and callable(getattr(event_bus, "publish", None)):
            pub = ReliableTaskEventBusPublisher(event_bus, topic_resolver=lambda _: session_id)
            task_ev = TaskEvent(
                event_id=ev_id,
                task_id=projection.task_id,
                event_type="task.accepted",
                occurred_at=now,
                turn_id=str(projection.turn_id or "1"),
                status=TaskStatus.RUNNING,
                progress=bounded,
                payload={"sessionId": session_id, "step": step_id, "message": message},
            )
            published_id = await pub.publish_task_event(task_ev, idempotency_key=ev_id)
        updated_proj = projection.model_copy(
            update={
                "status": TaskStatus.RUNNING,
                "progress": bounded,
                "current_step_id": step_id,
                "last_event_id": published_id or projection.last_event_id,
                "updated_at": now,
            }
        )
        put_fn = getattr(projection_store, "put", None) or getattr(projection_store, "save", None)
        if callable(put_fn):
            await put_fn(updated_proj)


async def finalize_refine_v1_projection(
    *,
    session_id: str,
    turn_id: int,
    succeeded: bool,
    summary: str = "",
    error_message: str = "",
) -> None:
    """Update existing task_progress_projection (by real task_id) and publish v1 terminal on refine."""
    hooks = _REFINE_V1_HOOKS.get(session_id)
    if hooks is None:
        return
    projection_store, event_bus = hooks
    with suppress(Exception):
        projection = await _find_authoritative_projection(projection_store, session_id)
        if projection is None or not projection.task_id:
            return
        now = datetime.now(UTC)
        term_status = TaskStatus.COMPLETED if succeeded else TaskStatus.FAILED
        ev_type = "task.completed" if succeeded else "task.failed"
        ev_id = f"{projection.task_id}:turn:{turn_id}:{term_status.value}:{int(now.timestamp() * 1000)}"
        payload: dict[str, Any] = {"sessionId": session_id}
        if succeeded:
            payload["message"] = "搜索完成"
            if summary:
                payload["summary"] = summary[:300]
        else:
            payload["error"] = {
                "code": "TASK_FAILED",
                "message": error_message or "研究任务失败",
                "retryable": False,
            }
        published_id = projection.last_event_id
        if event_bus is not None and callable(getattr(event_bus, "publish", None)):
            pub = ReliableTaskEventBusPublisher(event_bus, topic_resolver=lambda _: session_id)
            task_ev = TaskEvent(
                event_id=ev_id,
                task_id=projection.task_id,
                event_type=ev_type,
                occurred_at=now,
                turn_id=str(turn_id),
                status=term_status,
                progress=1.0,
                payload=payload,
            )
            published_id = await pub.publish_task_event(task_ev, idempotency_key=ev_id)
        updated_proj = projection.model_copy(
            update={
                "turn_id": str(turn_id),
                "status": term_status,
                "progress": 1.0,
                "current_step_id": "done" if succeeded else "error",
                "last_event_id": published_id or projection.last_event_id,
                "updated_at": now,
            }
        )
        put_fn = getattr(projection_store, "put", None) or getattr(projection_store, "save", None)
        if callable(put_fn):
            await put_fn(updated_proj)

        # Sync turn_id onto reliable_tasks row and purge any bare-sessionId orphan row
        storage = await get_user_storage_service()
        if getattr(storage, "is_initialized", False) and storage.pool is not None:
            async with storage.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE reliable_tasks SET turn_id = $2, status = $3, updated_at = NOW() WHERE task_id = $1",
                    projection.task_id,
                    str(turn_id),
                    term_status.value,
                )
                if projection.task_id != session_id:
                    await conn.execute(
                        "DELETE FROM task_progress_projection WHERE task_id = $1 AND task_id NOT LIKE 'task-%'",
                        session_id,
                    )


class _SearchSessionRuntimeAdapter:
    async def init_reliable_search_session(
        self,
        *,
        session_id: str,
        query: str,
        subject_ref: str,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
    ) -> str | None:
        uid_uuid: str | None = None
        try:
            storage = await get_user_storage_service()
            if getattr(storage, "is_initialized", False):
                uid_uuid = await resolve_authoritative_user_uuid(storage, x_user_id, x_device_id)
            await search_state.update_state(
                session_id,
                status="loading",
                query=query,
                turn_id=1,
                subject_ref=subject_ref,
                resolved_user_id=uid_uuid,
                raw_user_id=x_user_id,
                raw_device_id=x_device_id,
            )
            if uid_uuid and getattr(storage, "is_initialized", False):
                await storage.add_history(
                    user_id=uid_uuid,
                    query=query,
                    session_id=session_id,
                    status="loading",
                )
            sm = await get_session_manager()
            with suppress(Exception):
                sig = inspect.signature(sm.add_user_message)
                if "user_id" in sig.parameters and uid_uuid:
                    await sm.add_user_message(session_id, query, user_id=uid_uuid)
                else:
                    await sm.add_user_message(session_id, query)
        except Exception as exc:
            logger.debug(f"init_reliable_search_session best-effort skipped: {exc}")
        return uid_uuid

    async def prepare_refine_session(
        self,
        *,
        session_id: str,
        subject_ref: str,
        requested_model: str | None = None,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
        app_state: Any = None,
    ) -> None:
        uid_uuid: str | None = None
        with suppress(Exception):
            storage = await get_user_storage_service()
            if getattr(storage, "is_initialized", False):
                uid_uuid = await resolve_authoritative_user_uuid(storage, x_user_id, x_device_id)

        patch: dict[str, Any] = {"subject_ref": subject_ref}
        if uid_uuid:
            patch["resolved_user_id"] = uid_uuid
        if x_user_id:
            patch["raw_user_id"] = x_user_id
        if x_device_id:
            patch["raw_device_id"] = x_device_id
        if requested_model:
            patch["requested_model"] = requested_model

        with suppress(Exception):
            existing = await search_state.load_state(session_id)
            if existing is not None:
                await search_state.update_state(session_id, **patch)

        if app_state is not None:
            proj_store = getattr(app_state, "reliable_projection_store", None)
            ev_bus = getattr(app_state, "reliable_event_bus", None)
            if callable(getattr(proj_store, "get_by_session_id", None)):
                _REFINE_V1_HOOKS[session_id] = (proj_store, ev_bus)

    async def start_refine_v1_turn(
        self,
        *,
        session_id: str,
        turn_id: int,
        query: str,
    ) -> None:
        hooks = _REFINE_V1_HOOKS.get(session_id)
        if hooks is None:
            return
        proj_store, ev_bus = hooks
        with suppress(Exception):
            projection = await _find_authoritative_projection(proj_store, session_id)
            if projection is None or not projection.task_id:
                return
            now = datetime.now(UTC)
            ev_id = f"{projection.task_id}:turn:{turn_id}:start:{int(now.timestamp() * 1000)}"
            published_id = projection.last_event_id
            if ev_bus is not None and callable(getattr(ev_bus, "publish", None)):
                pub = ReliableTaskEventBusPublisher(ev_bus, topic_resolver=lambda _: session_id)
                task_ev = TaskEvent(
                    event_id=ev_id,
                    task_id=projection.task_id,
                    event_type="task.accepted",
                    occurred_at=now,
                    turn_id=str(turn_id),
                    status=TaskStatus.RUNNING,
                    progress=0.05,
                    payload={"sessionId": session_id, "step": "step1", "message": f"正在解析追问：{query[:40]}"},
                )
                published_id = await pub.publish_task_event(task_ev, idempotency_key=ev_id)
            updated_proj = projection.model_copy(
                update={
                    "turn_id": str(turn_id),
                    "status": TaskStatus.RUNNING,
                    "progress": 0.05,
                    "current_step_id": "step1",
                    "last_event_id": published_id or projection.last_event_id,
                    "updated_at": now,
                }
            )
            put_fn = getattr(proj_store, "put", None) or getattr(proj_store, "save", None)
            if callable(put_fn):
                await put_fn(updated_proj)

    async def mirror_refine_v1_progress(
        self,
        *,
        session_id: str,
        step_id: str,
        progress_ratio: float,
        message: str = "",
    ) -> None:
        hooks = _REFINE_V1_HOOKS.get(session_id)
        if hooks is None:
            return
        proj_store, ev_bus = hooks
        await emit_v1_step_progress(
            session_id=session_id,
            projection_store=proj_store,
            event_bus=ev_bus,
            step_id=step_id,
            progress_ratio=progress_ratio,
            message=message,
        )

    async def finalize_refine_v1(
        self,
        *,
        session_id: str,
        turn_id: int,
        succeeded: bool,
        summary: str = "",
        error_message: str = "",
    ) -> None:
        await finalize_refine_v1_projection(
            session_id=session_id,
            turn_id=turn_id,
            succeeded=succeeded,
            summary=summary,
            error_message=error_message,
        )

    async def resolve_user_uuid(
        self,
        *,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
    ) -> str | None:
        with suppress(Exception):
            storage = await get_user_storage_service()
            if getattr(storage, "is_initialized", False):
                return await resolve_authoritative_user_uuid(storage, x_user_id, x_device_id)
        return None

    async def resolve_session_task_id(self, session_id: str) -> str | None:
        hooks = _REFINE_V1_HOOKS.get(session_id)
        if hooks is not None:
            with suppress(Exception):
                proj = await _find_authoritative_projection(hooks[0], session_id)
                if proj is not None and proj.task_id:
                    return str(proj.task_id)
        with suppress(Exception):
            storage = await get_user_storage_service()
            if getattr(storage, "is_initialized", False) and storage.pool is not None:
                async with storage.pool.acquire() as conn:
                    tid = await conn.fetchval(
                        """
                        SELECT task_id
                        FROM task_progress_projection
                        WHERE (payload::jsonb)->>'session_id' = $1
                          AND task_id LIKE 'task-%'
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        session_id,
                    )
                    if tid:
                        return str(tid)
        return None

    async def load_persisted_results_fallback(
        self,
        session_id: str,
    ) -> dict[str, Any] | None:
        with suppress(Exception):
            storage = await get_user_storage_service()
            if not getattr(storage, "is_initialized", False):
                return None
            all_rows = await storage.get_all_search_results(session_id)
            if not all_rows:
                return None
            latest = all_rows[-1]
            return {
                "sessionId": session_id,
                "restaurants": deepcopy(list(latest.get("restaurants") or ())),
                "summary": str(latest.get("summary") or ""),
            }
        return None


def _create_llm(*, prefer_dynamic_config: bool = False) -> LLMService:
    return LLMService(prefer_dynamic_config=prefer_dynamic_config)


register_session_corpus_runtime(_SessionCorpusRuntimeAdapter())
register_conversational_llm_factory(_create_llm)
register_search_session_runtime(_SearchSessionRuntimeAdapter())

__all__ = [
    "emit_v1_step_progress",
    "finalize_refine_v1_projection",
    "get_refine_v1_hooks",
    "is_valid_uuid",
    "resolve_authoritative_user_uuid",
]
