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
import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import suppress
from typing import Annotated, Any, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sse_starlette.sse import EventSourceResponse

from api.schemas import (
    SearchResultsResponse,
    SearchStatusResponse,
    UnifiedSearchRequest,
)
from food_agent.contracts import (
    AgentToolExecutionContext,
    ClientToolAckRequest,
    ClientToolResultRequest,
    ClientToolStateRequest,
    ContractError,
    CoordType,
    EphemeralLocationInput,
    ErrorCategory,
    EventBusPort,
    OBSERVER_COOKIE_NAME,
    PlatformChannel,
    ReliableResearchTaskPort,
    RequestIdentity,
    RequestPolicy,
    ResearchOperation,
    ResearchRequest,
    ResearchTaskNotFoundError,
    ResearchTaskPort,
    SessionAccessContext,
    TaskEvent,
    TaskProgressProjection,
    TaskProgressProjectionSessionLookupPort,
    bind_requested_llm_model,
    compute_stable_research_task_id,
    extract_structured_evidence_and_controversies,
    get_edge_mcp_runtime,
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


def _extract_bearer_token(http_request: Request | None) -> str | None:
    if http_request is None:
        return None
    headers = getattr(http_request, "headers", None)
    if not headers:
        return None
    auth = headers.get("Authorization") or headers.get("authorization")
    if not auth or not isinstance(auth, str):
        return None
    parts = auth.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def _extract_observer_cookie(http_request: Request | None) -> str | None:
    if http_request is None:
        return None
    cookies = getattr(http_request, "cookies", None)
    if not cookies:
        return None
    val = cookies.get(OBSERVER_COOKIE_NAME)
    return val.strip() if isinstance(val, str) and val.strip() else None


def _internal_holder_url(http_request: Request | None) -> str:
    if http_request is not None:
        app_state = getattr(getattr(http_request, "app", None), "state", None)
        configured = getattr(app_state, "internal_holder_url", None)
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
        url = getattr(http_request, "base_url", None)
        if url is not None:
            return str(url).rstrip("/")
    return "http://127.0.0.1:8000"


def _attach_observer_cookie_if_needed(
    payload: dict[str, Any],
    *,
    cookie_to_set: str | None,
    http_request: Request | None,
):
    if cookie_to_set is None:
        return payload
    is_https = bool(
        http_request is not None
        and getattr(getattr(http_request, "url", None), "scheme", "") == "https"
    )
    resp = JSONResponse(content=payload)
    resp.set_cookie(
        key=OBSERVER_COOKIE_NAME,
        value=cookie_to_set,
        httponly=True,
        samesite="lax",
        path="/v1/search",
        secure=is_https,
        max_age=2_592_000,
    )
    return resp


def _subject_ref(http_request: Request) -> str:
    headers = getattr(http_request, "headers", {})
    return headers.get("X-User-Id") or headers.get("X-Device-Id") or "anonymous"


async def _authorize_existing_session(
    http_request: Request | None,
    session_id: str,
    *,
    stream_token: str | None = None,
) -> SessionAccessContext | None:
    """Fail-closed session authorization across SSE, refine, recover, status, and results (P0 #4).

    When `edge_runtime` is active:
    - Bound sessions REQUIRE a valid observer cookie, signed streamToken, or bound executor device_token.
    - Unbound sessions (historical/orphan sessions) are REJECTED by default (401) unless
      `ALLOW_UNBOUND_LEGACY_SESSIONS=true` is explicitly enabled in a non-multi-user dev migration.
    """
    edge_runtime = get_edge_mcp_runtime()
    if edge_runtime is None:
        return None
    if http_request is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_UNAUTHORIZED",
                "message": "Request credentials required to access session",
            },
        )
    has_binding = await edge_runtime.has_session_binding(session_id)
    if not has_binding:
        allow_legacy = (
            os.getenv("ALLOW_UNBOUND_LEGACY_SESSIONS", "false").strip().lower()
            in {"1", "true", "yes"}
        )
        is_multi_user = await edge_runtime.is_multi_user_mode()
        if allow_legacy and not is_multi_user:
            return None
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_UNBOUND_OR_UNAUTHORIZED",
                "message": "Session has no trusted access binding; explicit migration or login required",
            },
        )
    access_ctx = await edge_runtime.authorize_session_access(
        session_id,
        observer_cookie=_extract_observer_cookie(http_request),
        bearer_token=_extract_bearer_token(http_request),
        stream_token_query=stream_token,
    )
    if access_ctx is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_UNAUTHORIZED",
                "message": "Valid session cookie, streamToken, or device_token is required",
            },
        )
    return access_ctx


def _parse_and_stash_ephemeral_origin(
    *,
    edge_runtime: Any,
    task_id: str,
    turn_id: str,
    raw_location: Mapping[str, Any],
    verified_device_id: str | None,
    http_request: Request | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fail-closed RAM-only GPS stash (P0 #3).

    NEVER returns raw coordinates for DB/Temporal persistence.
    When `edge_runtime` is unavailable, drops coordinates and returns an explicit unavailable code.
    """
    if edge_runtime is None:
        return None, "EPHEMERAL_ORIGIN_STORE_UNAVAILABLE"
    raw_loc = dict(raw_location)
    if verified_device_id is not None and not raw_loc.get("coordType"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "COORD_TYPE_REQUIRED",
                "message": "Android location input must specify coordType ('WGS84' or 'GCJ02')",
            },
        )
    if "lat" not in raw_loc or "lng" not in raw_loc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_LOCATION_INPUT",
                "message": "location must contain numeric lat and lng",
            },
        )
    loc_input = EphemeralLocationInput(
        lat=float(raw_loc["lat"]),
        lng=float(raw_loc["lng"]),
        coordType=CoordType(raw_loc["coordType"]) if raw_loc.get("coordType") else CoordType.GCJ02,
        consentScope=str(raw_loc.get("consentScope") or "request_only"),
    )
    origin_meta = edge_runtime.stash_ephemeral_origin(
        task_id,
        turn_id,
        loc_input,
        holder_url=_internal_holder_url(http_request),
    )
    return origin_meta.model_dump(mode="json"), None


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
        edge_runtime = get_edge_mcp_runtime()
        bearer_token = _extract_bearer_token(http_request)
        existing_obs_cookie = _extract_observer_cookie(http_request)
        verified_device_id: str | None = None
        verified_user_id: str | None = None
        if edge_runtime is not None:
            if bearer_token:
                dev_info = await edge_runtime.verify_device_token(bearer_token)
                if dev_info is not None:
                    verified_device_id = str(dev_info["device_id"])
                    verified_user_id = str(dev_info["user_id"])
            if request.clientCapabilities and verified_device_id is None:
                raise HTTPException(
                    status_code=401,
                    detail={
                        "code": "DEVICE_TOKEN_REQUIRED",
                        "message": "Advertising clientCapabilities requires a valid Bearer device_token",
                    },
                )
        elif request.clientCapabilities:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "EDGE_MCP_RUNTIME_UNAVAILABLE",
                    "message": "Edge MCP runtime is unavailable for clientCapabilities handshake",
                },
            )
        if reliable_enabled:
            reliable_port = cast(ReliableResearchTaskPort, tasks)
            if not callable(getattr(reliable_port, "submit", None)):
                raise HTTPException(status_code=503, detail=_reliable_dependency_detail())
            session_id = str(uuid4())
            # P2 #15: verified Android device uses authoritative device_sessions.user_id instead of unverified headers
            if verified_user_id:
                subject_ref = verified_user_id
            else:
                resolved_uid = await session_runtime.resolve_user_uuid(
                    x_user_id=raw_uid,
                    x_device_id=raw_did,
                )
                subject_ref = resolved_uid or _subject_ref(http_request)
            public_inputs: dict[str, Any] = {}
            if request.clientCapabilities:
                public_inputs["client_capabilities"] = [
                    cap.model_dump(mode="json") for cap in request.clientCapabilities
                ]
                if verified_device_id:
                    public_inputs["executor_device_id"] = verified_device_id
            if request.model:
                public_inputs["model"] = request.model
            if request.platforms:
                public_inputs["platforms"] = list(request.platforms)
            if request.expectedSessionVersions:
                public_inputs["expected_session_versions"] = dict(request.expectedSessionVersions)
            if request.pinnedShops:
                public_inputs["pinned_shops"] = list(request.pinnedShops)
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
            # P0 #3: Compute exact deterministic task_id BEFORE stashing RAM GPS, and FAIL CLOSED when edge_runtime is None!
            if request.location is not None:
                deterministic_task_id = compute_stable_research_task_id(reliable_request)
                origin_meta_dict, unavail_code = _parse_and_stash_ephemeral_origin(
                    edge_runtime=edge_runtime,
                    task_id=deterministic_task_id,
                    turn_id="1",
                    raw_location=request.location,
                    verified_device_id=verified_device_id,
                    http_request=http_request,
                )
                if origin_meta_dict is not None:
                    reliable_request.public_inputs["ephemeral_origin"] = origin_meta_dict
                elif unavail_code is not None:
                    reliable_request.public_inputs["ephemeral_origin_unavailable"] = unavail_code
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
                x_user_id=verified_user_id or raw_uid,
                x_device_id=verified_device_id or raw_did,
            )
            projection = task.progress_projection
            if projection is None or projection.session_id != session_id:
                raise HTTPException(status_code=500, detail="reliable task session projection missing")
            cookie_to_set: str | None = None
            stream_token: str | None = None
            if edge_runtime is not None:
                cookie_to_set, stream_token = await edge_runtime.bind_session_access(
                    session_id,
                    existing_observer_cookie=existing_obs_cookie,
                    executor_device_id=verified_device_id,
                    subject_ref=subject_ref,
                )
            resp_data: dict[str, Any] = {
                "sessionId": session_id,
                "taskId": task.task_id,
                "turnId": int(projection.turn_id or "1"),
                "streamUrl": f"/v1/search/stream/{session_id}?sseVersion=v1",
                "action": "new_search",
            }
            if stream_token is not None:
                resp_data["streamToken"] = stream_token
            return _attach_observer_cookie_if_needed(
                {"success": True, "data": resp_data},
                cookie_to_set=cookie_to_set,
                http_request=http_request,
            )

        with bind_requested_llm_model(request.model):
            admission = await tasks.start_new(
                request.query,
                tool_context=_tool_context(request, http_request),
            )
        origin_meta_local: dict[str, Any] | None = None
        unavail_local: str | None = None
        if request.location is not None:
            origin_meta_local, unavail_local = _parse_and_stash_ephemeral_origin(
                edge_runtime=edge_runtime,
                task_id=admission.session_id,
                turn_id="1",
                raw_location=request.location,
                verified_device_id=verified_device_id,
                http_request=http_request,
            )
        state_patch_local: dict[str, Any] = {}
        if request.pinnedShops is not None:
            state_patch_local["pinned_shops"] = list(request.pinnedShops)
        if request.clientCapabilities or origin_meta_local or unavail_local:
            state_patch_local["edge_turn_context"] = {
                "task_id": admission.session_id,
                "turn_id": "1",
                "executor_device_id": verified_device_id,
                "client_capabilities": [
                    cap.model_dump(mode="json") for cap in (request.clientCapabilities or ())
                ],
                "ephemeral_origin": origin_meta_local,
                "ephemeral_origin_unavailable": unavail_local,
            }
        if state_patch_local:
            from . import state as search_state_mod

            await search_state_mod.update_state(admission.session_id, **state_patch_local)
        subj_new = verified_user_id or _subject_ref(http_request)
        if verified_user_id or raw_uid or raw_did:
            with suppress(Exception):
                if not verified_user_id:
                    resolved_uid = await session_runtime.resolve_user_uuid(
                        x_user_id=raw_uid,
                        x_device_id=raw_did,
                    )
                    subj_new = resolved_uid or subj_new
                await session_runtime.prepare_refine_session(
                    session_id=admission.session_id,
                    subject_ref=subj_new,
                    requested_model=request.model,
                    x_user_id=verified_user_id or raw_uid,
                    x_device_id=verified_device_id or raw_did,
                    app_state=None,
                )
        cookie_to_set = None
        stream_token = None
        if edge_runtime is not None:
            cookie_to_set, stream_token = await edge_runtime.bind_session_access(
                admission.session_id,
                existing_observer_cookie=existing_obs_cookie,
                executor_device_id=verified_device_id,
                subject_ref=subj_new,
            )
        resp_data = {
            "sessionId": admission.session_id,
            "streamUrl": admission.stream_ref,
            "action": "new_search",
        }
        if stream_token is not None:
            resp_data["streamToken"] = stream_token
        return _attach_observer_cookie_if_needed(
            {"success": True, "data": resp_data},
            cookie_to_set=cookie_to_set,
            http_request=http_request,
        )

    session_id = request.sessionId
    if request.query is not None and request.query != "" and not request.query.strip():
        raise HTTPException(400, "查询内容不能为空")

    # P0 #4: Fail-closed session authorization BEFORE Case 2 (refine) and Case 3 (recover)!
    access_ctx = await _authorize_existing_session(http_request, session_id)

    # Case 2: refine (sessionId + query)
    if request.query:
        edge_runtime = get_edge_mcp_runtime()
        verified_dev_refine: str | None = (
            access_ctx.verified_device_id if access_ctx is not None and access_ctx.role == "executor" else None
        )
        verified_uid_refine: str | None = None
        if edge_runtime is not None:
            bearer_ref = _extract_bearer_token(http_request)
            if bearer_ref:
                dev_info = await edge_runtime.verify_device_token(bearer_ref)
                if dev_info is not None:
                    verified_dev_refine = str(dev_info["device_id"])
                    verified_uid_refine = str(dev_info["user_id"])
            if request.clientCapabilities and verified_dev_refine is None:
                raise HTTPException(
                    status_code=401,
                    detail={
                        "code": "DEVICE_TOKEN_REQUIRED",
                        "message": "Advertising clientCapabilities requires a valid Bearer device_token",
                    },
                )
        if verified_uid_refine:
            subj_refine = verified_uid_refine
        else:
            resolved_uid = await session_runtime.resolve_user_uuid(
                x_user_id=raw_uid,
                x_device_id=raw_did,
            )
            subj_refine = resolved_uid or _subject_ref(http_request)
        await session_runtime.prepare_refine_session(
            session_id=session_id,
            subject_ref=subj_refine,
            requested_model=request.model,
            x_user_id=verified_uid_refine or raw_uid,
            x_device_id=verified_dev_refine or raw_did,
            app_state=app_state,
        )
        from . import state as search_state_mod

        cur_state_snap = await search_state_mod.load_state(session_id) or {}
        next_turn_str = str(int(cur_state_snap.get("turn_id") or 1) + 1)
        refine_task_id = await session_runtime.resolve_session_task_id(session_id) or session_id
        origin_meta_refine: dict[str, Any] | None = None
        unavail_refine: str | None = None
        if request.location is not None:
            origin_meta_refine, unavail_refine = _parse_and_stash_ephemeral_origin(
                edge_runtime=edge_runtime,
                task_id=refine_task_id,
                turn_id=next_turn_str,
                raw_location=request.location,
                verified_device_id=verified_dev_refine,
                http_request=http_request,
            )
        refine_state_patch: dict[str, Any] = {}
        if request.pinnedShops is not None:
            refine_state_patch["pinned_shops"] = list(request.pinnedShops)
        if request.clientCapabilities or origin_meta_refine or unavail_refine or verified_dev_refine:
            refine_state_patch["edge_turn_context"] = {
                "task_id": refine_task_id,
                "turn_id": next_turn_str,
                "executor_device_id": verified_dev_refine,
                "client_capabilities": [
                    cap.model_dump(mode="json") for cap in (request.clientCapabilities or ())
                ],
                "ephemeral_origin": origin_meta_refine,
                "ephemeral_origin_unavailable": unavail_refine,
            }
        if refine_state_patch:
            await search_state_mod.update_state(session_id, **refine_state_patch)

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
    stream_token: str | None = Query(None, alias="st"),
):
    """Server-sent events with backend-dependent replay and targeted client_tool_call filtering."""
    if sse_version not in {None, "legacy", "v1"}:
        raise HTTPException(
            status_code=406,
            detail={
                "code": "unsupported_sse_version",
                "supported": ["legacy", "v1"],
            },
        )

    access_ctx = await _authorize_existing_session(
        request,
        sessionId,
        stream_token=stream_token,
    )

    if sse_version == "v1":
        store = getattr(request.app.state, "reliable_projection_store", None)
        bus = getattr(request.app.state, "reliable_event_bus", None)
        if callable(getattr(store, "get_by_session_id", None)) and callable(getattr(bus, "subscribe", None)):
            return await _reliable_sse_response(
                request,
                sessionId,
                last_event_id,
                access_ctx=access_ctx,
            )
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
            if event.type.value == "client_tool_call":
                target_dev = event.data.get("targetDeviceId") if isinstance(event.data, Mapping) else None
                if (
                    access_ctx is None
                    or access_ctx.role != "executor"
                    or not access_ctx.verified_device_id
                    or not target_dev
                    or access_ctx.verified_device_id != target_dev
                ):
                    continue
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
    *,
    access_ctx: SessionAccessContext | None = None,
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
                # P1 #11: Deliver targeted `client_tool_call` on reliable v1 streams ONLY to bound executor!
                if isinstance(envelope.payload, Mapping) and "clientToolCall" in envelope.payload:
                    call_payload = envelope.payload.get("clientToolCall")
                    if not isinstance(call_payload, Mapping):
                        continue
                    target_dev = call_payload.get("targetDeviceId")
                    if (
                        access_ctx is None
                        or access_ctx.role != "executor"
                        or not access_ctx.verified_device_id
                        or not target_dev
                        or access_ctx.verified_device_id != target_dev
                    ):
                        continue
                    yield {
                        "id": envelope.event_id,
                        "event": "client_tool_call",
                        "data": json.dumps(
                            dict(call_payload),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    }
                    continue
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
    stream_token: str | None = Query(None, alias="st"),
):
    await _authorize_existing_session(http_request, sessionId, stream_token=stream_token)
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
    http_request: Request = _OPTIONAL_REQUEST,
    stream_token: str | None = Query(None, alias="st"),
):
    await _authorize_existing_session(http_request, sessionId, stream_token=stream_token)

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
        with suppress(Exception):
            from . import state as search_state_mod

            st_snap = await search_state_mod.load_state(sessionId)
            if isinstance(st_snap, Mapping) and isinstance(st_snap.get("spatial_plan"), Mapping):
                enriched.setdefault("spatialPlan", dict(st_snap["spatial_plan"]))
        snapshot = enriched
    return SearchResultsResponse(success=True, data=snapshot)


# ---------------------------------------------------------------------------
# M1 Edge-Cloud Reverse Tool Callbacks (strict Bearer device_token required)
# ---------------------------------------------------------------------------


async def _require_verified_executor_device(http_request: Request) -> tuple[Any, str]:
    runtime = get_edge_mcp_runtime()
    if runtime is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "EDGE_MCP_RUNTIME_UNAVAILABLE", "message": "Edge MCP runtime unavailable"},
        )
    token = _extract_bearer_token(http_request)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={"code": "DEVICE_TOKEN_REQUIRED", "message": "Bearer device_token required"},
        )
    dev = await runtime.verify_device_token(token)
    if dev is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_DEVICE_TOKEN", "message": "Device token invalid or revoked"},
        )
    return runtime, str(dev["device_id"])


def _rethrow_client_tool_error(exc: Exception) -> None:
    status_code = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    if isinstance(status_code, int) and code:
        raise HTTPException(
            status_code=status_code,
            detail={"code": str(code), "message": str(message or code)},
        ) from exc
    raise exc


@router.get("/client-tools/pending")
async def list_pending_client_tools(
    request: Request,
    sessionId: str = Query(..., min_length=1, description="会话ID"),
):
    runtime, verified_device_id = await _require_verified_executor_device(request)
    # Fail-closed executor ownership check on sessionId (unbound OR wrong device -> 403!)
    if not await runtime.has_session_binding(sessionId):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "DEVICE_SESSION_FORBIDDEN",
                "message": "Session is not bound to this authenticated device",
            },
        )
    access = await runtime.authorize_session_access(
        sessionId,
        observer_cookie=None,
        bearer_token=_extract_bearer_token(request),
        stream_token_query=None,
    )
    if access is None or access.role != "executor" or access.verified_device_id != verified_device_id:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "DEVICE_SESSION_FORBIDDEN",
                "message": "Authenticated device is not the bound executor for this session",
            },
        )
    items = await runtime.list_pending_calls(sessionId, verified_device_id)
    return {
        "success": True,
        "data": {"calls": [item.model_dump(mode="json") for item in items]},
    }


@router.post("/client-tools/{callId}/ack")
async def ack_client_tool_call(
    request: Request,
    body: ClientToolAckRequest,
    callId: str = Path(..., min_length=1),
):
    runtime, verified_device_id = await _require_verified_executor_device(request)
    try:
        res = await runtime.ack_call(callId, verified_device_id, body)
    except Exception as exc:
        _rethrow_client_tool_error(exc)
    return {"success": True, "data": res.model_dump(mode="json")}


@router.post("/client-tools/{callId}/state")
async def update_client_tool_call_state(
    request: Request,
    body: ClientToolStateRequest,
    callId: str = Path(..., min_length=1),
):
    runtime, verified_device_id = await _require_verified_executor_device(request)
    try:
        res = await runtime.update_call_state(callId, verified_device_id, body)
    except Exception as exc:
        _rethrow_client_tool_error(exc)
    return {"success": True, "data": res.model_dump(mode="json")}


@router.post("/client-tools/{callId}/result")
async def submit_client_tool_call_result(
    request: Request,
    body: ClientToolResultRequest,
    callId: str = Path(..., min_length=1),
):
    runtime, verified_device_id = await _require_verified_executor_device(request)
    try:
        res = await runtime.submit_client_result(callId, verified_device_id, body)
    except Exception as exc:
        _rethrow_client_tool_error(exc)
    return {"success": True, "data": res.model_dump(mode="json")}
