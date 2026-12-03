"""Device credential registration, atomic EC P-256 recovery, and internal RAM GPS handoff routes.

Strictly obeys architecture boundaries (`api.*` -> `experience` layer):
imports ONLY FastAPI, stdlib, and `food_agent.contracts` (zero direct imports from `food_agent.services`).
"""

from __future__ import annotations

from collections import deque
import os
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request

from food_agent.contracts import (
    DeviceRegisterRequest,
    RecoverChallengeRequest,
    RecoverTokenRequest,
    get_edge_mcp_runtime,
)

router = APIRouter(prefix="/v1/devices", tags=["devices"])
internal_router = APIRouter(prefix="/v1/internal", tags=["internal"])

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[tuple[str, str], deque[float]] = {}


def _enforce_device_auth_rate_limit(request: Request, bucket_name: str) -> None:
    """Per-IP sliding-window rate limiter on register/recover endpoints (P2 #14)."""
    raw_limit = os.getenv("DEVICE_AUTH_RATE_LIMIT_PER_MINUTE", "30").strip()
    try:
        limit = int(raw_limit)
    except ValueError:
        limit = 30
    if limit <= 0:
        return

    client_ip = (
        (request.client.host if request.client is not None else "") or "unknown"
    ).strip()
    key = (bucket_name, client_ip)
    now = time.monotonic()
    cutoff = now - 60.0
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.setdefault(key, deque())
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "DEVICE_AUTH_RATE_LIMITED",
                    "message": "Too many device authentication requests; please retry shortly",
                },
            )
        dq.append(now)


def reset_device_auth_rate_limits() -> None:
    """Clear in-memory rate-limit counters (for deterministic tests)."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def _require_internal_caller(request: Request) -> None:
    """Restrict `/v1/internal/*` strictly to loopback or explicitly allowlisted internal peers (P0 #4)."""
    # Reject requests forwarded from external internet proxies unless explicitly configured
    xff = request.headers.get("X-Forwarded-For") or request.headers.get("x-forwarded-for")
    allowed_raw = os.getenv("FOOD_AGENT_INTERNAL_ALLOWED_IPS", "")
    allowed_ips = {
        "127.0.0.1",
        "::1",
        "localhost",
        "testclient",
        *(ip.strip() for ip in allowed_raw.split(",") if ip.strip()),
    }
    client_host = (
        (request.client.host if request.client is not None else "") or ""
    ).strip()
    if xff:
        first_hop = xff.split(",")[0].strip()
        if first_hop not in allowed_ips:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "INTERNAL_ENDPOINT_FORBIDDEN",
                    "message": "Internal handoff endpoint is not reachable via external proxy",
                },
            )
    if client_host not in allowed_ips:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "INTERNAL_ENDPOINT_FORBIDDEN",
                "message": "Internal handoff endpoint restricted to loopback/internal hosts",
            },
        )


def _require_edge_runtime():
    runtime = get_edge_mcp_runtime()
    if runtime is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "EDGE_MCP_RUNTIME_UNAVAILABLE", "message": "Edge MCP runtime not initialized"},
        )
    return runtime


def _raise_structured_error(exc: Exception) -> None:
    status_code = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    if isinstance(status_code, int) and code:
        raise HTTPException(
            status_code=status_code,
            detail={"code": str(code), "message": str(message or code)},
        ) from exc
    raise exc


@router.post("/register")
async def register_device(request: DeviceRegisterRequest, http_request: Request):
    _enforce_device_auth_rate_limit(http_request, "register")
    runtime = _require_edge_runtime()
    try:
        resp = await runtime.register_device(request)
    except Exception as exc:
        _raise_structured_error(exc)
    return {"success": True, "data": resp.model_dump(mode="json")}


@router.post("/recover-challenge")
async def create_recovery_challenge(request: RecoverChallengeRequest, http_request: Request):
    _enforce_device_auth_rate_limit(http_request, "recover_challenge")
    runtime = _require_edge_runtime()
    try:
        resp = await runtime.create_recovery_challenge(request)
    except Exception as exc:
        _raise_structured_error(exc)
    return {"success": True, "data": resp.model_dump(mode="json")}


@router.post("/recover-token")
async def recover_device_token(request: RecoverTokenRequest, http_request: Request):
    _enforce_device_auth_rate_limit(http_request, "recover_token")
    runtime = _require_edge_runtime()
    try:
        resp = await runtime.recover_device_token(request)
    except Exception as exc:
        _raise_structured_error(exc)
    return {"success": True, "data": resp.model_dump(mode="json")}


@internal_router.get("/ephemeral-origin/{taskId}/{turnId}")
async def fetch_ephemeral_origin_internal(
    taskId: str,
    turnId: str,
    http_request: Request,
    x_internal_handoff_token: Annotated[str | None, Header(alias="X-Internal-Handoff-Token")] = None,
):
    """RAM-only multi-process GPS handoff fetch (internal-only + HMAC-authenticated, never touches PG/logs)."""
    _require_internal_caller(http_request)
    runtime = _require_edge_runtime()
    if not x_internal_handoff_token:
        raise HTTPException(status_code=401, detail={"code": "INTERNAL_HANDOFF_UNAUTHORIZED"})
    origin = runtime.get_ephemeral_origin_internal(taskId, turnId, x_internal_handoff_token)
    if origin is None:
        raise HTTPException(status_code=404, detail={"code": "EPHEMERAL_ORIGIN_NOT_FOUND"})
    return origin


@internal_router.delete("/ephemeral-origin/{taskId}/{turnId}")
async def delete_ephemeral_origin_internal(
    taskId: str,
    turnId: str,
    http_request: Request,
    x_internal_handoff_token: Annotated[str | None, Header(alias="X-Internal-Handoff-Token")] = None,
):
    """Explicitly wipe RAM-only GPS origin once the search turn reaches terminal state."""
    _require_internal_caller(http_request)
    runtime = _require_edge_runtime()
    if not x_internal_handoff_token:
        raise HTTPException(status_code=401, detail={"code": "INTERNAL_HANDOFF_UNAUTHORIZED"})
    deleted = runtime.delete_ephemeral_origin_internal(taskId, turnId, x_internal_handoff_token)
    return {"success": True, "deleted": deleted}
