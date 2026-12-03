"""Background search task + recovery payload builder."""
from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping
from contextlib import suppress
from copy import deepcopy
import inspect
from typing import Any

from loguru import logger

from food_agent.contracts import (
    AgentToolExecutionContext,
    ClientCapabilityDescriptor,
    ContextMessage,
    EdgeTurnContext,
    EphemeralOriginMeta,
    RecommendationSnapshot,
    ResearchContextSnapshot,
    StableResultMapperPort,
    bind_edge_turn_context,
    bind_requested_llm_model,
    extract_structured_evidence_and_controversies,
    get_edge_mcp_runtime,
    get_edge_turn_context,
    get_search_session_runtime,
    get_session_corpus_runtime,
)
from food_agent.events import get_emitter
from food_agent.experience.results import StableResultMapper
from food_agent.services import get_session_manager, get_user_storage_service
from food_agent.services.user_storage import generate_restaurant_hash

from .state import get_orchestrator, load_state, update_state

_STEP_PROGRESS_RATIOS: dict[str, tuple[float, float]] = {
    "step1": (0.08, 0.16),
    "step2": (0.20, 0.38),
    "step3": (0.42, 0.56),
    "step4": (0.60, 0.74),
    "step5": (0.78, 0.90),
    "step6": (0.92, 0.98),
}


async def run_stream_search(
    session_id: str,
    query: str,
    *,
    result_mapper: StableResultMapperPort | None = None,
    tool_context: AgentToolExecutionContext | None = None,
    model: str | None = None,
    subject_ref: str | None = None,
    raise_on_error: bool = False,
    v1_progress_callback: Callable[[str, float, str], Coroutine[Any, Any, None]] | None = None,
) -> None:
    """Background task driving the orchestrator + persisting results."""
    orchestrator = get_orchestrator(session_id)
    orch_ctx = getattr(orchestrator, "context", None)
    if orch_ctx is not None:
        orch_ctx.session_id = session_id
    emitter = await get_emitter(session_id)
    session_rt = get_search_session_runtime()

    orig_step_start = getattr(emitter, "step_start", None)
    orig_step_done = getattr(emitter, "step_done", None)

    if callable(orig_step_start) and callable(orig_step_done):
        async def _hooked_step_start(step_id: str, message: str = "") -> None:
            await orig_step_start(step_id, message)
            ratio = _STEP_PROGRESS_RATIOS.get(step_id, (0.25, 0.5))[0]
            if v1_progress_callback is not None:
                with suppress(Exception):
                    await v1_progress_callback(step_id, ratio, message)
            with suppress(Exception):
                await session_rt.mirror_refine_v1_progress(
                    session_id=session_id,
                    step_id=step_id,
                    progress_ratio=ratio,
                    message=message,
                )

        async def _hooked_step_done(
            step_id: str,
            message: str = "",
            extra: dict[str, Any] | None = None,
        ) -> None:
            await orig_step_done(step_id, message, extra=extra)
            ratio = _STEP_PROGRESS_RATIOS.get(step_id, (0.25, 0.5))[1]
            if v1_progress_callback is not None:
                with suppress(Exception):
                    await v1_progress_callback(step_id, ratio, message)
            with suppress(Exception):
                await session_rt.mirror_refine_v1_progress(
                    session_id=session_id,
                    step_id=step_id,
                    progress_ratio=ratio,
                    message=message,
                )

        emitter.step_start = _hooked_step_start  # type: ignore[method-assign]
        emitter.step_done = _hooked_step_done  # type: ignore[method-assign]

    existing_state: dict[str, Any] = {}
    try:
        existing_state = await load_state(session_id) or {}
        effective_model = model or existing_state.get("requested_model") or None
        effective_subject = subject_ref or existing_state.get("subject_ref") or None
        if orch_ctx is not None and effective_subject:
            orch_ctx.subject_key = str(effective_subject)
        if orch_ctx is not None and isinstance(existing_state.get("pinned_shops"), list):
            orch_ctx.pinned_shops = deepcopy(existing_state["pinned_shops"])

        manager = await get_session_manager()
        history = await manager.get_context(session_id)
        restored_city = getattr(orch_ctx, "target_city", "") if orch_ctx is not None else ""
        restored_recs: dict[str, dict[str, Any]] = (
            dict(orch_ctx.last_recommendations) if orch_ctx is not None else {}
        )
        restored_turn_count = getattr(orch_ctx, "turn_count", 0) if orch_ctx is not None else 0

        # Cross-process warm-up: Turn 1 runs in Temporal Worker while Turn 2 refine runs in API process.
        # Restore target_city and last_recommendations from SessionCorpusStore / PostgreSQL search_results.
        if orch_ctx is not None:
            try:
                corpus = await get_session_corpus_runtime().load(session_id)
                if corpus is not None:
                    if corpus.target_city and not restored_city:
                        restored_city = corpus.target_city
                    if corpus.recommendations and not restored_recs:
                        for _, rdict in corpus.recommendations.items():
                            rname = str(rdict.get("name") or "").strip()
                            if rname:
                                restored_recs[rname] = deepcopy(rdict)
                    restored_turn_count = max(restored_turn_count, len(corpus.turn_queries))
            except Exception as exc:
                logger.debug(f"corpus context warm-up skipped: {exc}")

            if not restored_recs:
                try:
                    storage = await get_user_storage_service()
                    get_all_fn = getattr(storage, "get_all_search_results", None)
                    if callable(get_all_fn):
                        prev_results = await get_all_fn(session_id)
                        if prev_results:
                            latest_turn = prev_results[-1]
                            for rdict in latest_turn.get("restaurants") or ():
                                if isinstance(rdict, dict) and rdict.get("name"):
                                    restored_recs[str(rdict["name"])] = deepcopy(rdict)
                            restored_turn_count = max(restored_turn_count, len(prev_results))
                except Exception as exc:
                    logger.debug(f"search_results context warm-up skipped: {exc}")

        prev_messages = (
            tuple(
                ContextMessage(role=msg["role"], content=msg["content"])
                for msg in history[:-1]
                if msg["role"] in {"user", "assistant"}
            )
            if (history and len(history) > 1)
            else ()
        )
        restore_fn = getattr(orchestrator, "restore_context", None)
        if callable(restore_fn) and (prev_messages or restored_recs or restored_city):
            restore_fn(
                ResearchContextSnapshot(
                    messages=prev_messages,
                    recommendations=tuple(
                        RecommendationSnapshot(key=k, payload=v)
                        for k, v in restored_recs.items()
                    ),
                    turn_count=restored_turn_count,
                    target_city=restored_city,
                ),
                merge=True,
            )

        # Build local EdgeTurnContext if not already bound by Temporal Worker (covers refine & non-reliable turns)
        local_edge_ctx: EdgeTurnContext | None = None
        if get_edge_turn_context() is None and isinstance(existing_state, Mapping):
            raw_edge_meta = existing_state.get("edge_turn_context")
            if isinstance(raw_edge_meta, Mapping):
                with suppress(Exception):
                    raw_caps = raw_edge_meta.get("client_capabilities") or []
                    parsed_caps = tuple(
                        ClientCapabilityDescriptor.model_validate(c)
                        for c in raw_caps
                        if isinstance(c, Mapping)
                    )
                    raw_om = raw_edge_meta.get("ephemeral_origin")
                    origin_meta = (
                        EphemeralOriginMeta.model_validate(raw_om)
                        if isinstance(raw_om, Mapping)
                        else None
                    )
                    local_edge_ctx = EdgeTurnContext(
                        task_id=str(raw_edge_meta.get("task_id") or session_id),
                        turn_id=str(raw_edge_meta.get("turn_id") or existing_state.get("turn_id") or "1"),
                        session_id=session_id,
                        executor_device_id=str(raw_edge_meta.get("executor_device_id") or "").strip() or None,
                        client_capabilities=parsed_caps,
                        ephemeral_origin_meta=origin_meta,
                        ephemeral_origin_unavailable_reason=(
                            str(raw_edge_meta.get("ephemeral_origin_unavailable") or "").strip() or None
                        ),
                    )

        stream = orchestrator.search_stream

        async def _invoke_stream() -> None:
            if effective_model:
                with bind_requested_llm_model(effective_model):
                    if "tool_context" in inspect.signature(stream).parameters:
                        await stream(query, emitter, tool_context=tool_context)
                    else:  # narrow adapter for injected test/worker facades
                        await stream(query, emitter)
            else:
                if "tool_context" in inspect.signature(stream).parameters:
                    await stream(query, emitter, tool_context=tool_context)
                else:  # narrow adapter for injected test/worker facades
                    await stream(query, emitter)

        if local_edge_ctx is not None:
            try:
                with bind_edge_turn_context(local_edge_ctx):
                    await _invoke_stream()
            finally:
                if local_edge_ctx.ephemeral_origin_meta is not None:
                    edge_rt = get_edge_mcp_runtime()
                    if edge_rt is not None:
                        with suppress(Exception):
                            await edge_rt.release_ephemeral_origin(
                                task_id=local_edge_ctx.task_id,
                                turn_id=local_edge_ctx.turn_id,
                                holder_url=local_edge_ctx.ephemeral_origin_meta.holderUrl,
                            )
        else:
            await _invoke_stream()

        state_updates: dict[str, Any] = {"status": "completed"}
        if orch_ctx is not None and getattr(orch_ctx, "last_spatial_plan", None) is not None:
            state_updates["spatial_plan"] = deepcopy(orch_ctx.last_spatial_plan)
        await update_state(session_id, **state_updates)
        if result_mapper is None:
            await _persist_results(session_id, query, orchestrator, manager)
        else:
            await _persist_results(
                session_id,
                query,
                orchestrator,
                manager,
                result_mapper=result_mapper,
            )

        with suppress(Exception):
            turn_num = int(existing_state.get("turn_id") or 1)
            ctx_snap = (
                orchestrator.snapshot_context()
                if callable(getattr(orchestrator, "snapshot_context", None))
                else None
            )
            fin_summary = getattr(ctx_snap, "last_summary", "") or ""
            await session_rt.finalize_refine_v1(
                session_id=session_id,
                turn_id=turn_num,
                succeeded=True,
                summary=str(fin_summary),
            )

    except Exception as exc:
        logger.exception(f"stream search failed: {session_id}")
        await update_state(session_id, status="error", error=str(exc))
        await emitter.emit_error(str(exc))
        try:
            storage = await get_user_storage_service()
            await storage.update_history_status(session_id, "error")
        except Exception:
            pass
        with suppress(Exception):
            turn_num = int(existing_state.get("turn_id") or 1)
            await session_rt.finalize_refine_v1(
                session_id=session_id,
                turn_id=turn_num,
                succeeded=False,
                error_message=str(exc),
            )
        if raise_on_error:
            raise
    finally:
        if callable(orig_step_start) and callable(orig_step_done):
            emitter.step_start = orig_step_start  # type: ignore[method-assign]
            emitter.step_done = orig_step_done  # type: ignore[method-assign]


async def _add_assistant_msg(manager: Any, session_id: str, text: str, user_id: str | None) -> None:
    fn = getattr(manager, "add_assistant_message", None)
    if not callable(fn):
        return
    params = inspect.signature(fn).parameters
    if user_id and "user_id" in params:
        await fn(session_id, text, user_id=user_id)
    else:
        await fn(session_id, text)


async def _persist_results(
    session_id: str,
    query: str,
    orchestrator,
    manager,
    *,
    result_mapper: StableResultMapperPort | None = None,
) -> None:
    state = await load_state(session_id) or {}
    summary = state.get("summary", "")
    resolved_uid = state.get("resolved_user_id") if isinstance(state, Mapping) else None
    if summary:
        try:
            await _add_assistant_msg(manager, session_id, summary, resolved_uid)
        except Exception as exc:
            logger.warning(f"add_assistant_message failed: {exc}")

    storage = await get_user_storage_service()

    mapper = result_mapper or StableResultMapper()
    restaurants: list[dict[str, Any]] = []
    result_summary = ""
    context_snapshot = orchestrator.snapshot_context()
    for recommendation in context_snapshot.recommendations:
        rec_name = recommendation.key
        rec_dict = deepcopy(recommendation.payload)
        if not rec_dict:
            continue
        if "id" not in rec_dict:
            rec_dict = mapper.to_persisted_restaurant(
                rec_dict,
                generate_restaurant_hash(rec_name, rec_dict.get("tel")),
            )
        # The legacy writer mutates context before the restaurant upsert await.
        orchestrator.update_context_recommendation(rec_name, rec_dict)
        try:
            saved = await storage.upsert_restaurant(rec_dict)
            if saved:
                rec_dict = mapper.to_persisted_restaurant(rec_dict, saved.id)
                orchestrator.update_context_recommendation(rec_name, rec_dict)
        except Exception as exc:
            logger.warning(f"upsert_restaurant failed: {exc}")
        restaurants.append(rec_dict)

    # P0-4 Guard: If a retry/rate-limited run yielded 0 cards, salvage any already-verified
    # recommendations for this session from session_evidence_corpus or existing current-turn row
    # so we NEVER overwrite non-empty rendered cards with 0!
    if not restaurants:
        with suppress(Exception):
            corpus = await get_session_corpus_runtime().load(session_id)
            if corpus is not None and getattr(corpus, "recommendations", None):
                for rec_name, raw_rec in corpus.recommendations.items():
                    if not isinstance(raw_rec, dict) or not raw_rec:
                        continue
                    salvaged = deepcopy(raw_rec)
                    if "id" not in salvaged:
                        salvaged = mapper.to_persisted_restaurant(
                            salvaged,
                            generate_restaurant_hash(
                                str(salvaged.get("name") or rec_name),
                                salvaged.get("tel"),
                            ),
                        )
                    restaurants.append(salvaged)
        if not restaurants and callable(getattr(storage, "get_all_search_results", None)):
            with suppress(Exception):
                prev_all = await storage.get_all_search_results(session_id)
                if prev_all:
                    curr_turn = int(state.get("turn_id") or 0) if isinstance(state, Mapping) else 0
                    last_row = prev_all[-1]
                    last_turn = int(last_row.get("turn_id") or 0)
                    if last_row.get("restaurants") and (curr_turn <= 1 or last_turn == curr_turn):
                        restaurants = deepcopy(list(last_row["restaurants"]))
                        if not context_snapshot.last_summary and not summary and last_row.get("summary"):
                            summary = str(last_row["summary"])

    result_summary = context_snapshot.last_summary or summary
    if not summary and result_summary:
        try:
            await _add_assistant_msg(manager, session_id, result_summary, resolved_uid)
        except Exception as exc:
            logger.warning(f"add_assistant_message failed: {exc}")

    try:
        await storage.save_search_result(
            session_id=session_id,
            restaurants=restaurants,
            summary=result_summary or summary,
            filtered_count=state.get("filtered_count", 0),
            query=query,
        )
        await storage.update_history_status(
            session_id=session_id,
            status="completed",
            results_count=len(restaurants),
        )
    except Exception as exc:
        logger.warning(f"save_search_result failed: {exc}")

    await update_state(
        session_id,
        restaurants=restaurants,
        summary=result_summary or summary,
    )


# ---------------------------------------------------------------------------
# Recovery payload (used by POST /v1/search when only sessionId provided)
# ---------------------------------------------------------------------------


async def build_recovery_payload(
    session_id: str,
    result_mapper: StableResultMapperPort | None = None,
) -> dict[str, Any]:
    """Return the unified-search response for the recover branch.

    Source-of-truth order: PostgreSQL (search_results) → search_history →
    in-memory state. The bus replay handles in-flight reconnects; this
    endpoint reports the higher-level session state.
    """
    try:
        storage = await get_user_storage_service()
        all_results = await storage.get_all_search_results(session_id)
        if all_results:
            mapper = result_mapper or StableResultMapper()
            payload = dict(mapper.to_completed_recovery(session_id, tuple(all_results)))
            data_obj = payload.get("data")
            if isinstance(data_obj, dict):
                corpus_notes: list[dict[str, Any]] = []
                with suppress(Exception):
                    corpus = await get_session_corpus_runtime().load(session_id)
                    if corpus is not None and getattr(corpus, "notes", None):
                        corpus_notes = [n for n in corpus.notes if isinstance(n, dict)]
                turns_list = data_obj.get("turns")
                if isinstance(turns_list, list):
                    for idx, turn_item in enumerate(turns_list):
                        if not isinstance(turn_item, dict):
                            continue
                        t_rests = turn_item.get("restaurants")
                        if isinstance(t_rests, list) and t_rests:
                            use_notes = corpus_notes if idx == len(turns_list) - 1 else ()
                            t_ev, t_ctr = extract_structured_evidence_and_controversies(
                                t_rests,
                                notes=use_notes,
                            )
                            if t_ev:
                                turn_item["evidence"] = t_ev
                            if t_ctr:
                                turn_item["controversies"] = t_ctr
                latest_rests = data_obj.get("restaurants")
                if isinstance(latest_rests, list) and latest_rests:
                    ev_top, ctr_top = extract_structured_evidence_and_controversies(
                        latest_rests,
                        notes=corpus_notes,
                    )
                    if ev_top:
                        data_obj["evidence"] = ev_top
                    if ctr_top:
                        data_obj["controversies"] = ctr_top
            return payload

        history = await storage.get_history_by_session(session_id)
        if history:
            if history.status == "loading":
                state = await load_state(session_id)
                if state and state.get("status") == "loading":
                    return {
                        "success": True,
                        "data": {
                            "sessionId": session_id,
                            "status": "loading",
                            "streamUrl": f"/v1/search/stream/{session_id}",
                            "message": "搜索进行中，请连接 SSE 流继续接收",
                        },
                    }
                return {
                    "success": False,
                    "data": {
                        "sessionId": session_id,
                        "status": "interrupted",
                        "query": history.query,
                        "message": "搜索已中断，请重新搜索",
                    },
                }
            if history.status == "error":
                return {
                    "success": False,
                    "data": {
                        "sessionId": session_id,
                        "status": "error",
                        "query": history.query,
                        "message": "搜索失败，请重试",
                    },
                }
    except Exception as exc:
        logger.warning(f"recover from storage failed: {exc}")

    return {
        "success": False,
        "data": {
            "sessionId": session_id,
            "status": "not_found",
            "message": "会话不存在或已过期",
        },
    }


# Re-export for symmetry — old code expected a router on this module.
# The router is now empty; routes live in ``routes.py``. Importers that
# referenced this module's router will receive an empty include.
from fastapi import APIRouter  # noqa: E402

router = APIRouter()
