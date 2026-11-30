"""Search endpoints (unified search + SSE stream).

Endpoints:
- ``POST /v1/search/`` — new search / refine / recover (auto-dispatched by params)
- ``GET  /v1/search/stream/{sessionId}`` — SSE event stream backed by the
  configured EventBus. ``Last-Event-ID`` is best-effort for legacy streams;
  reliable v1 emits ``replay_expired`` when the retained cursor is gone.
- ``GET  /v1/search/status/{sessionId}``
- ``GET  /v1/search/results/{sessionId}``
"""
from __future__ import annotations

import inspect
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import suppress
from typing import Annotated, Any, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from loguru import logger
from sse_starlette.sse import EventSourceResponse

from api.schemas import (
    SearchResultsResponse,
    SearchStatusResponse,
    UnifiedSearchRequest,
)
from food_agent.contracts import (
    AgentToolExecutionContext,
    ContractError,
    ErrorCategory,
    EventBusPort,
    PlatformChannel,
    ReliableResearchTaskPort,
    RequestIdentity,
    RequestPolicy,
    ResearchOperation,
    ResearchRequest,
    ResearchTaskNotFoundError,
    ResearchTaskPort,
    TaskEvent,
    TaskProgressProjection,
    TaskProgressProjectionSessionLookupPort,
    bind_requested_llm_model,
    extract_structured_evidence_and_controversies,
    get_search_session_runtime,
    get_session_corpus_runtime,
    record_sse_connection_delta,
)
from food_agent.events.bus import STREAM_START, get_event_bus
from food_agent.experience import EventMappingError, ReliableEventMapper

from .dependencies import get_research_task

router = APIRouter()
# Preserve direct unit calls while FastAPI injects the real request object.
_OPTIONAL_REQUEST = cast(Request, None)

_SEARCH_COMMAND_RESPONSES: dict[int, dict[str, Any]] = {
    200: {
        "description": "Search admission, refinement admission, or session recovery envelope.",
        "content": {
            "application/json": {
                "examples": {
                    "newSearch": {
                        "summary": "Start a new research session",
                        "value": {
                            "success": True,
                            "data": {
                                "sessionId": "session-example",
                                "streamUrl": "/v1/search/stream/session-example",
                                "action": "new_search",
                            },
                        },
                    },
                    "refine": {
                        "summary": "Continue an existing session",
                        "value": {
                            "success": True,
                            "data": {
                                "sessionId": "session-example",
                                "streamUrl": "/v1/search/stream/session-example",
                                "turnId": 2,
                                "action": "refine",
                            },
                        },
                    },
                    "recoverNotFound": {
                        "summary": "Business-level recovery miss",
                        "value": {
                            "success": False,
                            "data": {
                                "sessionId": "missing-session",
                                "status": "not_found",
                                "message": "会话不存在或已过期",
                            },
                        },
                    },
                }
            }
        },
    },
    400: {"description": "A new search omitted query."},
    404: {"description": "The session for a refinement does not exist."},
    503: {"description": "A required reliable-task dependency is unavailable."},
}

_SEARCH_STREAM_RESPONSES: dict[int, dict[str, Any]] = {
    200: {
        "description": (
            "Server-sent event stream. Omit sseVersion or use legacy for the default "
            "compatibility stream; use v1 only with the reliable task runtime."
        ),
        "content": {
            "text/event-stream": {
                "schema": {"type": "string"},
                "examples": {
                    "legacy": {
                        "summary": "Default legacy progress and terminal events",
                        "value": (
                            "id: mem-1\n"
                            "event: step_start\n"
                            'data: {"step":"step1","message":"解析用户意图","progress":0}\n\n'
                            "id: mem-2\n"
                            "event: done\n"
                            'data: {"message":"搜索完成"}\n\n'
                        ),
                    },
                    "reliableV1": {
                        "summary": "Opt-in reliable terminal event",
                        "value": (
                            "id: 1734567890000-2\n"
                            "event: done\n"
                            'data: {"schemaVersion":"v1","sessionId":"session-example",'
                            '"taskId":"task-example","turnId":1,"message":"搜索完成"}\n\n'
                        ),
                    },
                },
            }
        },
    },
    404: {"description": "The reliable v1 session projection does not exist."},
    406: {"description": "sseVersion is not legacy or v1."},
    503: {"description": "The selected event bus or reliable projection store is unavailable."},
}


def _stream_url(session_id: str) -> str:
    return f"/v1/search/stream/{session_id}"


def _subject_ref(http_request: Request) -> str:
    headers = getattr(http_request, "headers", {})
    return headers.get("X-User-Id") or headers.get("X-Device-Id") or "anonymous"


def _effective_tenant_ref(http_request: Request) -> str:
    headers = getattr(http_request, "headers", {})
    tenant = headers.get("X-Tenant-Id") or headers.get("X-Tenant-Ref")
    if not tenant or tenant in ("anonymous", "default", "00000000-0000-0000-0000-000000000000") or str(tenant).startswith("user_"):
        return "default"
    return tenant


def _tool_context(
    request: UnifiedSearchRequest,
    http_request: Request,
) -> AgentToolExecutionContext:
    account_refs = dict(request.accountRefs)
    for p in request.platforms:
        account_refs.setdefault(p, "default")
    return AgentToolExecutionContext(
        tenant_ref=_effective_tenant_ref(http_request),
        platforms=tuple(PlatformChannel(item) for item in request.platforms),
        account_refs=account_refs,
        expected_session_versions=request.expectedSessionVersions,
    )


# ---------------------------------------------------------------------------
# POST /v1/search (unified)
# ---------------------------------------------------------------------------


@router.post("/", responses=_SEARCH_COMMAND_RESPONSES)
async def unified_search(
    request: UnifiedSearchRequest,
    tasks: Annotated[ResearchTaskPort, Depends(get_research_task)],
    http_request: Request = _OPTIONAL_REQUEST,
    x_user_id: Annotated[
        str | None,
        Header(
            alias="X-User-Id",
            description="Unverified subject selector; preferred for cross-route tenant consistency.",
        ),
    ] = None,
    x_device_id: Annotated[
        str | None,
        Header(
            alias="X-Device-Id",
            description="Unverified device selector; search uses the raw value without UUID resolution.",
        ),
    ] = None,
):
    """Single entry point — branches on ``(sessionId, query)`` presence."""
    del x_user_id, x_device_id  # Values are consumed from Request by the shared context mapper.
    app_state = getattr(getattr(http_request, "app", None), "state", None)
    reliable_enabled = bool(getattr(app_state, "reliable_task_lifecycle", False))
    headers = getattr(http_request, "headers", {}) if http_request is not None else {}
    raw_uid = headers.get("X-User-Id")
    raw_did = headers.get("X-Device-Id")
    session_runtime = get_search_session_runtime()

    # Case 1: new search
    if not request.sessionId:
        if not request.query or not request.query.strip():
            raise HTTPException(400, "新查询必须提供 query 参数")
        if reliable_enabled:
            reliable_port = cast(ReliableResearchTaskPort, tasks)
            if not callable(getattr(reliable_port, "submit", None)):
                raise HTTPException(status_code=503, detail=_reliable_dependency_detail())
            session_id = str(uuid4())
            resolved_uid = await session_runtime.resolve_user_uuid(
                x_user_id=raw_uid,
                x_device_id=raw_did,
            )
            subject_ref = resolved_uid or _subject_ref(http_request)
            public_inputs: dict[str, Any] = {}
            if request.location is not None:
                public_inputs["location"] = dict(request.location)
            if request.model:
                public_inputs["model"] = request.model
            if request.platforms:
                public_inputs["platforms"] = list(request.platforms)
            if request.expectedSessionVersions:
                public_inputs["expected_session_versions"] = dict(request.expectedSessionVersions)
            reliable_request = ResearchRequest(
                request_id=f"http:{session_id}",
                operation=ResearchOperation.QUERY,
                domain="food",
                query=request.query.strip(),
                public_inputs=public_inputs,
                identity=RequestIdentity(
                    subject_ref=subject_ref,
                    tenant_ref=_effective_tenant_ref(http_request),
                    session_ref=session_id,
                    authorization_refs=tuple(
                        f"{platform}:{account_ref}"
                        for platform, account_ref in sorted(request.accountRefs.items())
                    ),
                ),
                policy=RequestPolicy(
                    policy_version="research/v1",
                    compatibility_version="http/v1",
                ),
            )
            try:
                task = await reliable_port.submit(reliable_request)
            except Exception as exc:
                error = getattr(exc, "error", None)
                if isinstance(error, ContractError):
                    status_code = (
                        503
                        if error.category is ErrorCategory.DEPENDENCY_UNAVAILABLE
                        else 409
                    )
                    raise HTTPException(
                        status_code=status_code,
                        detail=error.model_dump(mode="json"),
                    ) from exc
                raise
            await session_runtime.init_reliable_search_session(
                session_id=session_id,
                query=request.query.strip(),
                subject_ref=subject_ref,
                x_user_id=raw_uid,
                x_device_id=raw_did,
            )
            projection = task.progress_projection
            if projection is None or projection.session_id != session_id:
                raise HTTPException(status_code=500, detail="reliable task session projection missing")
            return {
                "success": True,
                "data": {
                    "sessionId": session_id,
                    "taskId": task.task_id,
                    "turnId": int(projection.turn_id or "1"),
                    "streamUrl": f"/v1/search/stream/{session_id}?sseVersion=v1",
                    "action": "new_search",
                },
            }

        with bind_requested_llm_model(request.model):
            admission = await tasks.start_new(
                request.query,
                tool_context=_tool_context(request, http_request),
            )
        if raw_uid or raw_did:
            with suppress(Exception):
                resolved_uid = await session_runtime.resolve_user_uuid(
                    x_user_id=raw_uid,
                    x_device_id=raw_did,
                )
                await session_runtime.prepare_refine_session(
                    session_id=admission.session_id,
                    subject_ref=resolved_uid or _subject_ref(http_request),
                    requested_model=request.model,
                    x_user_id=raw_uid,
                    x_device_id=raw_did,
                    app_state=None,
                )
        return {
            "success": True,
            "data": {
                "sessionId": admission.session_id,
                "streamUrl": admission.stream_ref,
                "action": "new_search",
            },
        }

    session_id = request.sessionId
    if request.query is not None and request.query != "" and not request.query.strip():
        raise HTTPException(400, "查询内容不能为空")

    # Case 2: refine (sessionId + query)
    if request.query:
        resolved_uid = await session_runtime.resolve_user_uuid(
            x_user_id=raw_uid,
            x_device_id=raw_did,
        )
        subj_refine = resolved_uid or _subject_ref(http_request)
        await session_runtime.prepare_refine_session(
            session_id=session_id,
            subject_ref=subj_refine,
            requested_model=request.model,
            x_user_id=raw_uid,
            x_device_id=raw_did,
            app_state=app_state,
        )
        refine_kwargs: dict[str, Any] = {"tool_context": _tool_context(request, http_request)}
        if request.history is not None and "history" in inspect.signature(tasks.refine).parameters:
            refine_kwargs["history"] = request.history
        try:
            with bind_requested_llm_model(request.model):
                admission = await tasks.refine(
                    session_id,
                    request.query,
                    **refine_kwargs,
                )
        except ResearchTaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        return {
            "success": True,
            "data": {
                "sessionId": session_id,
                "streamUrl": admission.stream_ref,
                "turnId": admission.turn_id,
                "action": "refine",
            },
        }

    # Case 3: recover (sessionId only)
    return await tasks.recover(session_id)


# ---------------------------------------------------------------------------
# GET /v1/search/stream/{sessionId} (SSE)
# ---------------------------------------------------------------------------


@router.get(
    "/stream/{sessionId}",
    response_class=EventSourceResponse,
    responses=_SEARCH_STREAM_RESPONSES,
)
async def search_stream(
    request: Request,
    sessionId: str = Path(..., description="会话ID"),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    sse_version: str | None = Query(None, alias="sseVersion"),
):
    """Server-sent events with backend-dependent replay.

    The browser's ``EventSource`` records ``id:`` on every event and sends
    it back as ``Last-Event-ID`` on reconnect. Legacy replay is bounded by
    the configured in-memory/Redis retention; reliable v1 explicitly signals
    an expired cursor and requires snapshot resynchronization.
    """
    if sse_version not in {None, "legacy", "v1"}:
        raise HTTPException(
            status_code=406,
            detail={
                "code": "unsupported_sse_version",
                "supported": ["legacy", "v1"],
            },
        )
    if sse_version == "v1":
        store = getattr(request.app.state, "reliable_projection_store", None)
        bus = getattr(request.app.state, "reliable_event_bus", None)
        if callable(getattr(store, "get_by_session_id", None)) and callable(getattr(bus, "subscribe", None)):
            return await _reliable_sse_response(request, sessionId, last_event_id)
        logger.info(
            "reliable task bindings are not configured; falling back to compatibility stream for session: {}",
            sessionId,
        )

    reliable_enabled = bool(getattr(request.app.state, "reliable_task_lifecycle", False))
    try:
        bus = await (
            get_event_bus(require_redis=True)
            if reliable_enabled
            else get_event_bus()
        )
    except RuntimeError as exc:
        error = getattr(exc, "error", None)
        if not isinstance(error, ContractError):
            raise
        raise HTTPException(status_code=503, detail=error.model_dump(mode="json")) from exc
    start_from = last_event_id or STREAM_START

    async def generate() -> AsyncGenerator[dict, None]:
        async for entry_id, event in bus.subscribe(sessionId, start_from):
            sse = event.to_sse()
            sse["id"] = entry_id
            yield sse

    return EventSourceResponse(
        generate(),
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
        },
    )


def _reliable_dependency_detail() -> dict[str, str]:
    return {
        "code": "RELIABLE_TASK_DEPENDENCY_UNAVAILABLE",
        "message": "reliable task bindings are not configured",
    }


def _reliable_projection_store(request: Request) -> TaskProgressProjectionSessionLookupPort:
    store = getattr(request.app.state, "reliable_projection_store", None)
    if not callable(getattr(store, "get_by_session_id", None)):
        raise HTTPException(status_code=503, detail=_reliable_dependency_detail())
    return cast(TaskProgressProjectionSessionLookupPort, store)


def _reliable_event_bus(request: Request) -> EventBusPort:
    bus = getattr(request.app.state, "reliable_event_bus", None)
    if not callable(getattr(bus, "subscribe", None)):
        raise HTTPException(status_code=503, detail=_reliable_dependency_detail())
    return cast(EventBusPort, bus)


def _projection_snapshot(projection: TaskProgressProjection) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "snapshotVersion": int(projection.updated_at.timestamp() * 1000),
        "status": projection.status.value,
    }
    if projection.status.value == "completed":
        snapshot["terminal"] = {"event": "done", "message": "搜索完成"}
    elif projection.status.is_terminal:
        snapshot["terminal"] = {
            "event": "error",
            "error": {
                "code": "TASK_CANCELLED"
                if projection.status.value == "cancelled"
                else "TASK_FAILED",
                "message": "任务已取消"
                if projection.status.value == "cancelled"
                else "研究任务失败",
                "retryable": False,
            },
        }
    else:
        snapshot["resumeFromEventId"] = projection.last_event_id or "0-0"
    return snapshot


async def _reliable_sse_response(
    request: Request,
    session_id: str,
    last_event_id: str | None,
) -> EventSourceResponse:
    bus = _reliable_event_bus(request)
    ensure_available = getattr(bus, "ensure_available", None)
    if callable(ensure_available):
        try:
            await ensure_available()
        except Exception as exc:
            error = getattr(exc, "error", None)
            detail = (
                error.model_dump(mode="json")
                if isinstance(error, ContractError)
                else _reliable_dependency_detail()
            )
            raise HTTPException(status_code=503, detail=detail) from exc
    projection_store = _reliable_projection_store(request)
    projection = await projection_store.get_by_session_id(session_id)
    if projection is None:
        raise HTTPException(status_code=404, detail="Session not found")
    start_from = last_event_id or STREAM_START
    mapper = ReliableEventMapper()
    min_turn_num = (
        int(projection.turn_id)
        if (last_event_id is None and str(projection.turn_id or "").isdigit())
        else 1
    )

    async def generate() -> AsyncGenerator[dict[str, str], None]:
        record_sse_connection_delta(1)
        try:
            async for envelope in bus.subscribe(session_id, start_from):
                raw_event = envelope.payload.get("taskEvent")
                if not isinstance(raw_event, Mapping):
                    raise EventMappingError("reliable stream event is missing taskEvent")
                task_ev = TaskEvent.model_validate(raw_event)
                if (
                    min_turn_num > 1
                    and str(task_ev.turn_id or "").isdigit()
                    and int(task_ev.turn_id) < min_turn_num
                ):
                    continue
                stable = mapper.map(
                    task_ev,
                    session_id=session_id,
                )
                yield {
                    "id": envelope.event_id,
                    "event": stable.event,
                    "data": json.dumps(
                        stable.data,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                }
                if stable.event in {"done", "error"}:
                    return
        except Exception as exc:
            error = getattr(exc, "error", None)
            if not (
                isinstance(error, ContractError)
                and error.category is ErrorCategory.REPLAY_EXPIRED
            ):
                raise
            current = await projection_store.get_by_session_id(session_id)
            if current is None:
                return
            expired = mapper.replay_expired(
                current,
                session_id=session_id,
                snapshot=_projection_snapshot(current),
            )
            yield {
                "event": expired.event,
                "data": json.dumps(
                    expired.data,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            }
        finally:
            record_sse_connection_delta(-1)

    return EventSourceResponse(
        generate(),
        headers={
            "X-SSE-Version": "v1",
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
        },
    )


# ---------------------------------------------------------------------------
# GET /v1/search/status/{sessionId}
# ---------------------------------------------------------------------------


def _map_build_run_status(raw_status: str) -> str:
    lowered = str(raw_status or "").lower()
    if lowered in {"completed", "done", "succeeded", "success"}:
        return "succeeded"
    if lowered in {"failed", "error"}:
        return "failed"
    if lowered in {"cancelled", "canceled"}:
        return "cancelled"
    if lowered in {"timed_out", "timeout"}:
        return "timed_out"
    if lowered in {"running", "in_progress", "executing"}:
        return "running"
    return "pending"


@router.get("/status/{sessionId}", response_model=SearchStatusResponse)
async def search_status(
    tasks: Annotated[ResearchTaskPort, Depends(get_research_task)],
    sessionId: str = Path(..., description="会话ID"),
    http_request: Request = _OPTIONAL_REQUEST,
    runId: str | None = Query(None, description="可选构建/任务运行ID"),
):
    run_id_str = runId if isinstance(runId, str) and runId else None
    projection: TaskProgressProjection | None = None
    if http_request is not None:
        app_state = getattr(getattr(http_request, "app", None), "state", None)
        store = getattr(app_state, "reliable_projection_store", None)
        if callable(getattr(store, "get_by_session_id", None)):
            projection = await store.get_by_session_id(sessionId)

    snapshot = await tasks.status(sessionId)
    if projection is not None:
        snap_status = (
            str(snapshot.get("status") or "").lower()
            if isinstance(snapshot, Mapping)
            else ""
        )
        if (
            snapshot is None
            or snap_status in {"", "idle"}
            or (projection.status.is_terminal and snap_status != "loading")
            or run_id_str is not None
        ):
            raw_status = projection.status.value
            merged: dict[str, Any] = {
                "sessionId": projection.session_id,
                "taskId": projection.task_id,
                "run_id": run_id_str or projection.task_id or projection.session_id,
                "status": _map_build_run_status(raw_status),
                "rawStatus": raw_status,
                "turnId": projection.turn_id,
                "currentStepId": projection.current_step_id,
                "progress": projection.progress,
                "lastEventId": projection.last_event_id,
                "updatedAt": projection.updated_at.isoformat(),
            }
            if isinstance(snapshot, Mapping) and "loadingSteps" in snapshot:
                merged["loadingSteps"] = snapshot["loadingSteps"]
            return SearchStatusResponse(success=True, data=merged)

    if snapshot is None:
        raise HTTPException(404, "Session not found")
    if run_id_str is not None and isinstance(snapshot, Mapping) and "run_id" not in snapshot:
        enriched = dict(snapshot)
        enriched["run_id"] = run_id_str
        if "status" in enriched:
            enriched["rawStatus"] = enriched["status"]
        snapshot = enriched
    return SearchStatusResponse(success=True, data=dict(snapshot))


@router.post("/build-runs/{sessionId}/actions")
async def search_build_run_actions(
    payload: dict[str, Any],
    sessionId: str = Path(..., description="会话ID"),
    http_request: Request = _OPTIONAL_REQUEST,
):
    """Single-target retry action for background / build runs (decoupled from SSE)."""
    action = str(payload.get("action") or "retry_target")
    target = str(payload.get("target") or "")
    if action != "retry_target":
        raise HTTPException(400, f"Unsupported action: {action}")
    new_run_id = f"run_{uuid4().hex[:12]}"
    app_state = getattr(getattr(http_request, "app", None), "state", None)
    reliable_port = getattr(app_state, "research_coordinator", None)
    store = getattr(app_state, "reliable_projection_store", None)
    if callable(getattr(store, "get_by_session_id", None)) and callable(getattr(reliable_port, "retry", None)):
        try:
            projection = await store.get_by_session_id(sessionId)
            if projection is not None and projection.task_id:
                retried = await reliable_port.retry(projection.task_id)
                new_run_id = retried.task_id
        except Exception as exc:
            logger.warning("retry_target fallback to logical run_id for session {}: {}", sessionId, exc)
    return {
        "success": True,
        "data": {
            "run_id": new_run_id,
            "session_id": sessionId,
            "status": "running",
            "target": target or None,
        },
    }


# ---------------------------------------------------------------------------
# GET /v1/search/results/{sessionId}
# ---------------------------------------------------------------------------


@router.get("/results/{sessionId}", response_model=SearchResultsResponse)
async def search_results(
    tasks: Annotated[ResearchTaskPort, Depends(get_research_task)],
    sessionId: str = Path(..., description="会话ID"),
):
    snapshot = await tasks.results(sessionId)
    if snapshot is None:
        snapshot = await get_search_session_runtime().load_persisted_results_fallback(sessionId)
    if snapshot is None:
        raise HTTPException(404, "Session not found")

    if isinstance(snapshot, Mapping):
        enriched = dict(snapshot)
        rests = enriched.get("restaurants")
        corpus_notes: list[dict[str, Any]] = []
        corpus_found = False
        with suppress(Exception):
            corpus = await get_session_corpus_runtime().load(sessionId)
            if corpus is not None:
                corpus_found = True
                if getattr(corpus, "notes", None):
                    corpus_notes = [n for n in corpus.notes if isinstance(n, dict)]
        if isinstance(rests, list) and (rests or corpus_notes):
            ev_items, ctr_items = extract_structured_evidence_and_controversies(
                rests,
                notes=corpus_notes,
            )
            if ev_items or corpus_found:
                enriched.setdefault("evidence", ev_items)
            if ctr_items or corpus_found:
                enriched.setdefault("controversies", ctr_items)
        snapshot = enriched
    return SearchResultsResponse(success=True, data=snapshot)
