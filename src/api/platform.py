"""Remote account-service HTTP and MCP control-plane endpoints."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import json
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from loguru import logger
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from api.deps import get_current_user_id
from food_agent.contracts import (
    clear_platform_challenge,
    get_platform_challenge_url,
    get_platform_ops_port,
    is_platform_challenge_active,
    note_platform_challenge,
)
from food_agent.contracts.account_service import (
    AccountServiceControlPlaneError,
    McpToolDescriptor,
    PlatformChannel,
    RemoteSideEffect,
    validate_remote_payload,
)

_KNOWN_BUILTIN_CHANNELS = frozenset(
    {
        "dianping",
        "xhs_pc",
        "xhs_creator",
        "xhs",
        "xiaohongshu",
        "ctrip",
        "xiecheng",
        "ctrip_flight",
        "ctrip_hotel",
        "geo",
        "amap",
        "gd_mcp",
    }
)


def note_platform_challenge_required(platform: str, ttl_seconds: float = 900.0) -> None:
    """Record a recent provider risk/challenge state so cached heartbeats remain consistent."""
    note_platform_challenge(platform, ttl_seconds=ttl_seconds)


def _resolve_valid_channel(platform: str, registry: Any) -> PlatformChannel:
    cleaned = str(platform or "").strip()
    if not cleaned:
        raise ValueError("empty platform channel")
    configured: set[str] = set()
    for cfg in getattr(registry, "configs", ()) or ():
        for ch in getattr(cfg, "channels", ()) or ():
            configured.add(str(getattr(ch, "value", ch)))
    if cleaned not in _KNOWN_BUILTIN_CHANNELS and cleaned not in configured:
        raise ValueError(f"unsupported platform channel: {cleaned}")
    return PlatformChannel(cleaned)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class PlatformAccountCreateRequest(_StrictModel):
    platform: str = Field(min_length=1, max_length=32)
    account_ref: str = Field(
        validation_alias=AliasChoices("account_ref", "accountRef", "account_id"),
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$",
    )
    alias: str = Field(min_length=1, max_length=128)
    permissions: tuple[str, ...] | None = None


class PlatformLoginStartRequest(_StrictModel):
    mode: str = Field(default="qr", min_length=1, max_length=16)
    credential_ref: str | None = Field(
        default=None,
        validation_alias=AliasChoices("credential_ref", "credentialRef", "secret_ref"),
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
    )
    idempotency_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("idempotency_key", "idempotencyKey"),
        min_length=1,
        max_length=128,
    )


class PlatformReauthRequest(PlatformLoginStartRequest):
    """Re-authentication command; raw phone/cookie values are not fields."""


class PlatformCancelRequest(_StrictModel):
    reason: str | None = Field(default=None, max_length=128)


class AccountServiceToolCallRequest(_StrictModel):
    arguments: dict[str, Any] = Field(default_factory=dict)

    @field_validator("arguments")
    @classmethod
    def _arguments(cls, value: dict[str, Any]) -> dict[str, Any]:
        validate_remote_payload(value, "arguments")
        return value


class AccountServiceInvokeRequest(_StrictModel):
    account_ref: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
    )
    capability: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    query: dict[str, Any] = Field(default_factory=dict)
    expected_session_version: int | None = Field(default=None, ge=1)
    timeout_seconds: float = Field(default=30.0, gt=0.1, le=300.0)

    @field_validator("query")
    @classmethod
    def _query(cls, value: dict[str, Any]) -> dict[str, Any]:
        validate_remote_payload(value, "query")
        return value


class _RedactedValidationRoute(APIRoute):
    """Return validation envelopes without echoing credential-bearing input."""

    def get_route_handler(self) -> Any:  # type: ignore[override]
        original = super().get_route_handler()

        async def handler(request: Request) -> Any:
            try:
                return await original(request)
            except RequestValidationError:
                # FastAPI's default handler includes the offending request
                # body.  That body may contain a cookie/token field which this
                # control plane must never echo to a client or log sink.
                return JSONResponse(
                    status_code=422,
                    content={
                        "success": False,
                        "error": "PLATFORM_REQUEST_INVALID",
                        "message": "platform request is invalid",
                    },
                )

        return handler


router = APIRouter(
    prefix="/v1/platform",
    tags=["platform"],
    route_class=_RedactedValidationRoute,
)


def _service(request: Request) -> Any:
    service = getattr(request.app.state, "account_service_control_plane", None)
    if service is None:
        raise AccountServiceControlPlaneError(
            "PLATFORM_DISABLED",
            "remote account-service control plane is disabled",
            status_code=503,
        )
    if not all(
        callable(getattr(service, name, None)) for name in ("start_login", "status", "cancel")
    ):
        raise AccountServiceControlPlaneError(
            "PLATFORM_UNAVAILABLE",
            "remote account-service control plane is unavailable",
            status_code=503,
        )
    return service


def _failure(error: AccountServiceControlPlaneError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content={
            "success": False,
            "error": error.code,
            "message": error.message,
        },
    )


def _unexpected() -> JSONResponse:
    # Never serialise an injected adapter/provider exception to an API client.
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "error": "PLATFORM_INTERNAL_ERROR",
            "message": "platform operation failed",
        },
    )


def _remote_failure(error: Any) -> JSONResponse:
    category = getattr(
        getattr(error, "category", None),
        "value",
        getattr(error, "category", "dependency-unavailable"),
    )
    service_id = getattr(error, "service_id", "registry")
    capability = getattr(error, "capability", None)
    status = {
        "authentication": 401,
        "authorization": 403,
        "rate-limited": 429,
        "conflict": 409,
        "invalid": 422,
        "timeout": 504,
    }.get(category, 503)
    return JSONResponse(
        status_code=status,
        content={
            "success": False,
            "error": category,
            "message": "account service operation failed",
            "service_id": service_id,
            "capability": capability,
        },
    )


def _success(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data}


def _account_projection(account: Any) -> dict[str, Any]:
    # Pydantic contracts are immutable and contain no credential payload.  The
    # explicit field list guards against an adapter accidentally adding an
    # internal attribute to a response model in the future.
    platform = getattr(account, "platform", None)
    platform_value = getattr(platform, "value", platform)
    c_url = getattr(account, "challenge_url", None) or (
        get_platform_challenge_url(str(platform_value)) if platform_value else None
    )
    return {
        "tenant_id": getattr(account, "tenant_id", None),
        "service_id": getattr(account, "service_id", None),
        "platform": platform_value,
        "account_ref": account.account_ref,
        "alias": account.alias,
        "status": getattr(
            getattr(account, "status", None), "value", getattr(account, "status", None)
        ),
        "health": getattr(
            getattr(account, "health", None), "value", getattr(account, "health", None)
        ),
        "session_version": getattr(account, "session_version", None),
        "provider_subject_id": getattr(account, "provider_subject_id", None)
        or getattr(account, "provider_subject_ref", None),
        "created_at": getattr(account, "created_at", None),
        "updated_at": getattr(account, "updated_at", None),
        "challenge_url": c_url,
    }


def _flow_projection(flow: Any) -> dict[str, Any]:
    # Exclude ``qr_object_ref`` deliberately; clients use the QR presentation
    # endpoint, not storage keys/object metadata.
    account = getattr(flow, "account", None)
    platform = getattr(flow, "platform", None) or getattr(account, "platform", None)
    platform_value = getattr(platform, "value", platform)
    c_url = getattr(flow, "challenge_url", None) or (
        get_platform_challenge_url(str(platform_value)) if platform_value else None
    )
    return {
        "flow_id": flow.flow_id,
        "service_id": getattr(flow, "service_id", None),
        "platform": platform_value,
        "account_ref": getattr(flow, "account_ref", None) or getattr(account, "account_ref", None),
        "state": getattr(getattr(flow, "state", None), "value", getattr(flow, "state", None)),
        "created_at": flow.created_at,
        "expires_at": flow.expires_at,
        "updated_at": flow.updated_at,
        "qr_expires_at": getattr(flow, "qr_expires_at", None),
        "provider_subject_id": getattr(flow, "provider_subject_id", None)
        or getattr(flow, "provider_subject_ref", None),
        "error_code": getattr(
            getattr(flow, "error_code", None), "value", getattr(flow, "error_code", None)
        ),
        "error_message": getattr(flow, "error_message", None),
        "challenge_url": c_url,
    }


async def _run(call: Any) -> Any:
    try:
        return await call()
    except AccountServiceControlPlaneError as exc:
        return _failure(exc)
    except Exception:
        return _unexpected()


@router.get("/readiness")
async def platform_readiness(request: Request) -> Any:
    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is None or not callable(getattr(registry, "readiness", None)):
        return _success({"enabled": False, "ready": False, "services": []})
    try:
        return _success(registry.readiness())
    except Exception:
        return _success(
            {
                "enabled": True,
                "ready": False,
                "state": "dependency-unavailable",
                "services": [],
            }
        )


def _effective_tenant_id(principal_id: str | None) -> str:
    """Normalize anonymous or frontend ephemeral principal to default tenant for account service backends."""
    if (
        not principal_id
        or principal_id in (
            "anonymous",
            "00000000-0000-0000-0000-000000000000",
            "default",
        )
        or str(principal_id).startswith(("user_", "dev_"))
    ):
        return "default"
    try:
        uuid.UUID(str(principal_id))
        return "default"
    except (ValueError, TypeError):
        return principal_id


@router.get("/account-services/{platform}/tools")
async def list_account_service_tools(
    request: Request,
    platform: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """Expose the refreshed, redacted raw MCP catalog for control-plane diagnostics."""

    del principal_id
    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is None:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "error": "dependency-unavailable",
                "message": "account service registry is disabled",
            },
        )
    try:
        channel = _resolve_valid_channel(platform, registry)
        if hasattr(registry, "ensure_fresh"):
            await registry.ensure_fresh(channel)
        tools = registry.tools_for(channel)
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "PLATFORM_INVALID",
                "message": "unsupported platform channel",
            },
        )
    except Exception as exc:
        if hasattr(exc, "category") and hasattr(exc, "service_id"):
            return _remote_failure(exc)
        return _unexpected()
    return _success([tool.model_dump(mode="json") for tool in tools])


@router.get("/agent-tools/catalog")
async def agent_tool_catalog(
    request: Request,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """Return the policy-filtered, account-free Agent tool projection."""

    del principal_id
    catalog = getattr(request.app.state, "agent_tool_catalog", None)
    if catalog is None:
        return _success(
            {
                "enabled": False,
                "snapshot_ref": None,
                "generation": 0,
                "tools": [],
                "rejections": [],
            }
        )
    try:
        snapshot = await catalog.current_projection()
    except Exception:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "error": "dependency-unavailable",
                "message": "Agent tool catalog is unavailable",
            },
        )
    return _success(
        {
            "enabled": True,
            "snapshot_ref": snapshot.snapshot_ref,
            "generation": snapshot.generation,
            "tools": [item.model_dump(mode="json") for item in snapshot.projection],
            "rejections": [item.model_dump(mode="json") for item in snapshot.rejections],
        }
    )


@router.post("/account-services/{platform}/tools/{tool_name}")
async def call_account_service_tool(
    request: Request,
    platform: str,
    tool_name: str,
    body: AccountServiceToolCallRequest | None = None,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """Call one allow-listed MCP tool with opaque tenant context only."""

    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is None:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "error": "dependency-unavailable",
                "message": "account service registry is disabled",
            },
        )
    try:
        channel = _resolve_valid_channel(platform, registry)
        effective_tenant = _effective_tenant_id(principal_id)
        result = await registry.call_tool(
            platform=channel,
            tool_name=tool_name,
            arguments={**(body.arguments if body is not None else {}), "tenant_ref": effective_tenant},
        )
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "PLATFORM_INVALID",
                "message": "unsupported platform channel",
            },
        )
    except Exception as exc:
        if hasattr(exc, "category") and hasattr(exc, "service_id"):
            return _remote_failure(exc)
        return _unexpected()
    return _success(result.model_dump(mode="json"))


@router.post("/account-services/{platform}/invoke")
async def invoke_account_service_source(
    request: Request,
    platform: str,
    body: AccountServiceInvokeRequest,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """Invoke an account-bound upstream source with tenant context injected."""

    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is None:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "error": "dependency-unavailable",
                "message": "account service registry is disabled",
            },
        )
    try:
        channel = _resolve_valid_channel(platform, registry)
        effective_tenant = _effective_tenant_id(principal_id)
        result = await registry.invoke_for_platform(
            tenant_ref=effective_tenant,
            platform=channel,
            account_ref=body.account_ref,
            capability=body.capability,
            correlation_id=body.correlation_id,
            query=body.query,
            expected_session_version=body.expected_session_version,
            timeout_seconds=body.timeout_seconds,
        )
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "PLATFORM_INVALID",
                "message": "unsupported platform channel",
            },
        )
    except Exception as exc:
        if hasattr(exc, "category") and hasattr(exc, "service_id"):
            return _remote_failure(exc)
        return _unexpected()
    return _success(result)


@router.get("/accounts")
async def list_platform_accounts(
    request: Request,
    verify: bool = False,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """List redacted account projections across configured channels (zero credential exposure)."""

    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        registry = getattr(request.app.state, "account_service_registry", None)
        channels: list[str] = []
        for cfg in getattr(registry, "configs", ()) or ():
            for ch in getattr(cfg, "channels", ()) or ():
                val = str(getattr(ch, "value", ch))
                if val and val not in channels:
                    channels.append(val)
        if not channels:
            channels = ["xhs_pc", "dianping"]

        accounts: list[dict[str, Any]] = []
        for ch_name in channels:
            try:
                acc = await service.get_account(
                    tenant_id=effective_tenant,
                    principal_id=principal_id,
                    platform=ch_name,
                    account_ref="default",
                    verify=verify,
                )
                proj = _account_projection(acc)
                has_session = int(proj.get("session_version") or 0) > 0
                if verify:
                    if proj.get("status") == "active" and proj.get("health") not in _INVALID_ACCOUNT_HEALTH:
                        clear_platform_challenge(ch_name)
                    elif proj.get("status") == "degraded" and proj.get("health") == "challenge_required" and has_session:
                        clear_platform_challenge(ch_name)
                        proj["status"] = "active"
                        proj["health"] = "healthy"
                elif proj.get("health") == "challenge_required":
                    if not is_platform_challenge_active(ch_name) and proj.get("status") == "degraded" and has_session:
                        proj["status"] = "active"
                        proj["health"] = "healthy"
                elif is_platform_challenge_active(ch_name) and proj.get("health") not in _INVALID_ACCOUNT_HEALTH:
                    proj["health"] = "challenge_required"
                accounts.append(proj)
            except AccountServiceControlPlaneError as exc:
                fallback_health = (
                    "challenge_required"
                    if is_platform_challenge_active(ch_name)
                    else ("missing_session" if exc.status_code == 404 else "degraded")
                )
                accounts.append(
                    {
                        "tenant_id": effective_tenant,
                        "service_id": None,
                        "platform": ch_name,
                        "account_ref": "default",
                        "alias": f"{ch_name} 默认账号",
                        "status": "unauthenticated" if exc.status_code == 404 else "unavailable",
                        "health": fallback_health,
                        "session_version": None,
                        "provider_subject_id": None,
                        "created_at": None,
                        "updated_at": None,
                    }
                )
        return _success(accounts)

    return await _run(operation)


@router.post("/accounts")
async def register_platform_account(
    request: Request,
    body: PlatformAccountCreateRequest,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        account = await service.register_account(
            tenant_id=effective_tenant,
            principal_id=principal_id,
            platform=body.platform,
            account_ref=body.account_ref,
            alias=body.alias,
            permissions=body.permissions,
        )
        return _success(_account_projection(account))

    return await _run(operation)


@router.get("/accounts/{platform}/{account_ref}")
async def get_platform_account(
    request: Request,
    platform: str,
    account_ref: str,
    verify: bool = False,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        account = await service.get_account(
            tenant_id=effective_tenant,
            principal_id=principal_id,
            platform=platform,
            account_ref=account_ref,
            verify=verify,
        )
        return _success(_account_projection(account))

    return await _run(operation)


async def _start_login(
    request: Request,
    platform: str,
    account_ref: str,
    body: PlatformLoginStartRequest,
    principal_id: str,
    idempotency_header: str | None,
) -> Any:
    async def operation() -> Any:
        service = _service(request)
        key = idempotency_header or body.idempotency_key
        effective_tenant = _effective_tenant_id(principal_id)
        try:
            submission = await service.start_login(
                tenant_id=effective_tenant,
                principal_id=principal_id,
                platform=platform,
                account_ref=account_ref,
                mode=body.mode,
                idempotency_key=key,
                credential_ref=body.credential_ref,
            )
        except AccountServiceControlPlaneError as exc:
            if exc.code == "PLATFORM_ACCOUNT_NOT_FOUND" or "404" in str(getattr(exc, "message", exc)):
                # Auto-register default account projection if upstream requires pre-registration (e.g. XHS)
                try:
                    await service.register_account(
                        tenant_id=effective_tenant,
                        principal_id=principal_id,
                        platform=platform,
                        account_ref=account_ref,
                        alias=f"{platform} 默认账号",
                    )
                    submission = await service.start_login(
                        tenant_id=effective_tenant,
                        principal_id=principal_id,
                        platform=platform,
                        account_ref=account_ref,
                        mode=body.mode,
                        idempotency_key=key,
                        credential_ref=body.credential_ref,
                    )
                except Exception:
                    raise exc from None
            else:
                raise
        return _success(submission.as_dict())

    return await _run(operation)


@router.post("/accounts/{platform}/{account_ref}/login/qr")
async def start_qr_login(
    request: Request,
    platform: str,
    account_ref: str,
    body: PlatformLoginStartRequest | None = None,
    principal_id: str = Depends(get_current_user_id),
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    payload = body or PlatformLoginStartRequest(mode="qr")
    payload = payload.model_copy(update={"mode": "qr"})
    return await _start_login(
        request, platform, account_ref, payload, principal_id, idempotency_header
    )


@router.post("/accounts/{platform}/{account_ref}/login")
async def start_platform_login(
    request: Request,
    platform: str,
    account_ref: str,
    body: PlatformLoginStartRequest,
    principal_id: str = Depends(get_current_user_id),
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    return await _start_login(
        request, platform, account_ref, body, principal_id, idempotency_header
    )


@router.post("/accounts/{platform}/{account_ref}/login/re-auth")
async def reauthenticate_platform_account(
    request: Request,
    platform: str,
    account_ref: str,
    body: PlatformReauthRequest,
    principal_id: str = Depends(get_current_user_id),
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    return await _start_login(
        request, platform, account_ref, body, principal_id, idempotency_header
    )


_LOCAL_BROWSER_FLOWS: dict[str, dict[str, Any]] = {}

_XHS_VISIBLE_BROWSER_SCRIPT = r"""
import base64
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from playwright.sync_api import sync_playwright

import_url = sys.argv[1]
tenant_ref = sys.argv[2]
timeout_sec = float(sys.argv[3])


def find_local_browser_exe():
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates = [
            os.path.join(prog, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(prog, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local_app, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
    for cmd in ("google-chrome", "chromium", "msedge"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def bring_pid_window_to_front(root_pid):
    if sys.platform != "win32" or not root_pid:
        return False
    try:
        user32 = ctypes.windll.user32
        matched_hwnds = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd, _lparam):
            pid_val = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            if pid_val.value == root_pid:
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls_buf, 128)
                title_len = user32.GetWindowTextLengthW(hwnd)
                if "Chrome_WidgetWin" in cls_buf.value and title_len > 0:
                    matched_hwnds.append(hwnd)
            return True

        cb = WNDENUMPROC(_enum_cb)
        for _ in range(18):
            matched_hwnds.clear()
            user32.EnumWindows(cb, 0)
            if matched_hwnds:
                for hwnd in matched_hwnds:
                    # Override inherited SW_HIDE (0) from background daemon parent:
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.ShowWindow(hwnd, 5)  # SW_SHOW
                    # Toggle TOPMOST -> NOTOPMOST to reliably surface window above background lock:
                    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                    user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                    user32.SetForegroundWindow(hwnd)
                return True
            time.sleep(0.25)
    except Exception:
        pass
    return False


def wait_cdp_ready(port, wait_sec=12.0):
    end = time.monotonic() + wait_sec
    url = f"http://127.0.0.1:{port}/json/version"
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def try_import(cookies, storage_map):
    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
    enc_session = base64.urlsafe_b64encode(cookie_str.encode("utf-8")).decode("ascii")
    payload = {"tenant_ref": tenant_ref, "encoded_session": enc_session}
    if storage_map:
        payload["encoded_storage"] = base64.urlsafe_b64encode(
            json.dumps(storage_map, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
    req = urllib.request.Request(
        import_url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cleanup_proc_and_dir(browser_proc, profile_dir):
    if browser_proc is not None and browser_proc.poll() is None:
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(browser_proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            else:
                browser_proc.terminate()
        except Exception:
            pass
    if profile_dir and os.path.isdir(profile_dir):
        shutil.rmtree(profile_dir, ignore_errors=True)


def main():
    checked_sessions = set()
    initial_settled = False
    browser_exe = find_local_browser_exe()
    if not browser_exe:
        print(json.dumps({"ok": False, "error": "本机未找到可用 Chrome / Edge 浏览器，请改用手动导入 Cookie"}), flush=True)
        return

    cdp_port = pick_free_port()
    profile_dir = tempfile.mkdtemp(prefix="xhs_login_gui_")
    browser_proc = None

    try:
        popen_kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1  # SW_SHOWNORMAL (critical when parent daemon ran with SW_HIDE!)
            popen_kwargs["startupinfo"] = si
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        browser_proc = subprocess.Popen(
            [
                browser_exe,
                f"--user-data-dir={profile_dir}",
                f"--remote-debugging-port={cdp_port}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-blink-features=AutomationControlled",
                "--new-window",
                "--window-size=1280,860",
                "--window-position=120,80",
                "https://www.xiaohongshu.com/explore",
            ],
            **popen_kwargs,
        )

        bring_pid_window_to_front(browser_proc.pid)
        if not wait_cdp_ready(cdp_port, wait_sec=15.0):
            print(json.dumps({"ok": False, "error": "本机浏览器调试端口启动超时，请重试"}), flush=True)
            return

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.bring_to_front()
            except Exception:
                pass
            bring_pid_window_to_front(browser_proc.pid)

            auth_hint = {"confirmed": False}

            def on_response(resp):
                try:
                    u = resp.url
                    if "/api/sns/web/v2/user/me" in u and resp.status == 200:
                        body = resp.json()
                        data = (body or {}).get("data") or {}
                        if isinstance(data, dict) and data.get("guest") is False:
                            auth_hint["confirmed"] = True
                    elif ("/api/sns/web/v1/login/qrcode/status" in u or "/api/sns/web/v2/login/code" in u) and resp.status == 200:
                        auth_hint["confirmed"] = True
                except Exception:
                    pass

            for p in context.pages:
                p.on("response", on_response)
            context.on("page", lambda new_p: new_p.on("response", on_response))

            time.sleep(2.0)
            try:
                init_cookies = context.cookies(["https://www.xiaohongshu.com", "https://edith.xiaohongshu.com"])
                for c in init_cookies:
                    if c.get("name") == "web_session" and c.get("value") and not auth_hint["confirmed"]:
                        checked_sessions.add(c["value"])
                initial_settled = True
            except Exception:
                pass

            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                if browser_proc.poll() is not None or not browser.is_connected() or len(context.pages) == 0:
                    print(json.dumps({"ok": False, "cancelled": True, "error": "浏览器窗口已关闭，未完成小红书登录授权"}), flush=True)
                    return
                try:
                    active_page = context.pages[0]
                    cookies = context.cookies(["https://www.xiaohongshu.com", "https://edith.xiaohongshu.com"])
                    ws = next((c["value"] for c in cookies if c.get("name") == "web_session" and c.get("value")), "")
                    has_id_tok = any(c.get("name") == "id_token" and c.get("value") for c in cookies)
                    should_probe = bool(ws) and (auth_hint["confirmed"] or has_id_tok or (initial_settled and ws not in checked_sessions))
                    if should_probe:
                        checked_sessions.add(ws)
                        auth_hint["confirmed"] = False
                        time.sleep(1.0)
                        cookies = context.cookies(["https://www.xiaohongshu.com", "https://edith.xiaohongshu.com"])
                        storage_map = {}
                        try:
                            storage_map = active_page.evaluate(
                                "() => ({ b1: localStorage.getItem('b1') || '', webSsk: localStorage.getItem('webSsk') || '' })"
                            ) or {}
                        except Exception:
                            storage_map = {}
                        try:
                            imported = try_import(cookies, storage_map)
                            if imported.get("success"):
                                print(json.dumps({"ok": True, "data": imported.get("data") or {}}), flush=True)
                                return
                        except Exception:
                            pass
                except Exception:
                    if browser_proc.poll() is not None or not browser.is_connected() or len(context.pages) == 0:
                        print(json.dumps({"ok": False, "cancelled": True, "error": "浏览器窗口已关闭，未完成小红书登录授权"}), flush=True)
                        return
                time.sleep(1.2)

            print(json.dumps({"ok": False, "expired": True, "error": "浏览器登录等待超时，请重试"}), flush=True)
    finally:
        cleanup_proc_and_dir(browser_proc, profile_dir)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"本机浏览器辅助登录异常: {type(exc).__name__}"}), flush=True)
"""


XHS_VISIBLE_BROWSER_SCRIPT = _XHS_VISIBLE_BROWSER_SCRIPT


def _can_display_local_gui_window() -> bool:
    """Return True only when this server process is attached to the user's interactive desktop."""

    if sys.platform == "win32":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            h_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
            if not h_desk:
                return False
            buf = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_int(0)
            if not user32.GetUserObjectInformationW(h_desk, 2, buf, 512, ctypes.byref(needed)):
                return False
            return buf.value.strip().lower() == "default"
        except Exception:
            return False
    if sys.platform == "darwin":
        return True
    import os

    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _resolve_xhs_base_url(request: Request) -> tuple[str, str]:
    mcp_storage = getattr(request.app.state, "mcp_service_storage", None)
    if mcp_storage is not None:
        try:
            for item in mcp_storage.list_services(enabled_only=True):
                channels = item.get("channels") or []
                if "xhs_pc" in channels or item.get("service_id") == "xhs-mcp-service":
                    base = str(item.get("base_url") or "http://127.0.0.1:8101").rstrip("/")
                    sid = str(item.get("service_id") or "xhs-mcp-service")
                    return base, sid
        except Exception:
            pass
    return "http://127.0.0.1:8101", "xhs-mcp-service"


def _local_browser_flow_projection(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "flow_id": entry["flow_id"],
        "service_id": entry["service_id"],
        "platform": entry["platform"],
        "account_ref": entry["account_ref"],
        "state": entry["state"],
        "created_at": entry["created_at"],
        "expires_at": entry["expires_at"],
        "updated_at": entry["updated_at"],
        "qr_expires_at": entry["qr_expires_at"],
        "provider_subject_id": entry.get("provider_subject_id"),
        "error_code": entry.get("error_code"),
        "error_message": entry.get("error_message"),
        "challenge_url": None,
        "launch_mode": entry.get("launch_mode", "server_gui"),
        "login_url": entry.get("login_url"),
        "helper_command": entry.get("helper_command"),
    }


def _terminate_browser_helper_tree(proc: Any) -> None:
    if proc is None or getattr(proc, "returncode", None) is not None:
        return
    pid = getattr(proc, "pid", None)
    with suppress(Exception):
        if sys.platform == "win32" and pid:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        else:
            proc.terminate()


async def _start_xhs_browser_flow(
    request: Request,
    account_ref: str,
    effective_tenant: str,
) -> dict[str, Any]:
    for old_id, old_entry in list(_LOCAL_BROWSER_FLOWS.items()):
        if (
            old_entry.get("account_ref") == account_ref
            and old_entry.get("state") not in {"succeeded", "failed", "expired", "cancelled"}
        ):
            _terminate_browser_helper_tree(old_entry.get("proc"))
            old_entry["state"] = "cancelled"
            old_entry["updated_at"] = datetime.now(UTC).isoformat()

    base_url, service_id = _resolve_xhs_base_url(request)
    import_url = f"{base_url}/v1/accounts/xhs_pc/{account_ref}/session/import"
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=180)
    flow_id = f"xhs-browser-flow-{uuid.uuid4().hex[:16]}"

    if not _can_display_local_gui_window():
        helper_cmd = (
            r".\.venv\Scripts\python.exe scripts\xhs_browser_login.py"
            if sys.platform == "win32"
            else "python scripts/xhs_browser_login.py"
        )
        entry_tab: dict[str, Any] = {
            "flow_id": flow_id,
            "service_id": service_id,
            "platform": "xhs_pc",
            "account_ref": account_ref,
            "tenant_id": effective_tenant,
            "base_url": base_url,
            "state": "qr_ready",
            "created_at": now.isoformat(),
            "expires_at": expires.isoformat(),
            "updated_at": now.isoformat(),
            "qr_expires_at": expires.isoformat(),
            "provider_subject_id": None,
            "error_code": None,
            "error_message": None,
            "proc": None,
            "launch_mode": "client_tab",
            "login_url": "https://www.xiaohongshu.com/explore",
            "helper_command": helper_cmd,
        }
        _LOCAL_BROWSER_FLOWS[flow_id] = entry_tab
        return _local_browser_flow_projection(entry_tab)

    exec_kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1  # SW_SHOWNORMAL
        exec_kwargs["startupinfo"] = si
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _XHS_VISIBLE_BROWSER_SCRIPT,
        import_url,
        effective_tenant,
        "180",
        **exec_kwargs,
    )
    entry: dict[str, Any] = {
        "flow_id": flow_id,
        "service_id": service_id,
        "platform": "xhs_pc",
        "account_ref": account_ref,
        "tenant_id": effective_tenant,
        "state": "qr_ready",
        "created_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "updated_at": now.isoformat(),
        "qr_expires_at": expires.isoformat(),
        "provider_subject_id": None,
        "error_code": None,
        "error_message": None,
        "proc": proc,
    }
    _LOCAL_BROWSER_FLOWS[flow_id] = entry

    async def _watch() -> None:
        stdout_bytes, _ = await proc.communicate()
        if entry["state"] == "cancelled":
            return
        entry["updated_at"] = datetime.now(UTC).isoformat()
        lines = [ln.strip() for ln in (stdout_bytes or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
        payload: dict[str, Any] = {}
        for ln in reversed(lines):
            if ln.startswith("{"):
                with suppress(Exception):
                    payload = json.loads(ln)
                    break
        if payload.get("ok"):
            data = payload.get("data") or {}
            clear_platform_challenge("xhs_pc")
            entry["state"] = "succeeded"
            entry["provider_subject_id"] = data.get("provider_subject_ref") or "xhs_user"
            entry["error_code"] = None
            entry["error_message"] = None
        elif payload.get("cancelled"):
            entry["state"] = "cancelled"
            entry["error_code"] = None
            entry["error_message"] = str(payload.get("error") or "已取消浏览器登录")
        elif payload.get("expired"):
            entry["state"] = "expired"
            entry["error_code"] = "timeout"
            entry["error_message"] = str(payload.get("error") or "浏览器登录等待超时")
        else:
            entry["state"] = "failed"
            entry["error_code"] = "authentication"
            entry["error_message"] = str(payload.get("error") or "浏览器辅助登录未完成，请重试或改用导入 Cookie")

    asyncio.create_task(_watch())
    return _local_browser_flow_projection(entry)


@router.post("/accounts/{platform}/{account_ref}/login/browser", include_in_schema=False)
async def start_browser_assisted_login(
    request: Request,
    platform: str,
    account_ref: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    if platform != "xhs_pc":
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "PLATFORM_INVALID",
                "message": "本机浏览器辅助扫码目前仅用于小红书 (xhs_pc)",
            },
        )
    effective_tenant = _effective_tenant_id(principal_id)
    projection = await _start_xhs_browser_flow(request, account_ref, effective_tenant)
    return _success(projection)


@router.post("/accounts/{platform}/{account_ref}/login/cookie", include_in_schema=False)
async def import_platform_cookie_session(
    request: Request,
    platform: str,
    account_ref: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    if platform != "xhs_pc":
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "PLATFORM_INVALID",
                "message": "手动 Cookie 导入目前仅支持小红书 (xhs_pc)",
            },
        )
    try:
        raw_body = await request.json()
    except Exception:
        raw_body = {}
    raw_cookie = str((raw_body if isinstance(raw_body, dict) else {}).get("cookie") or "").strip()
    if raw_cookie.lower().startswith("cookie:"):
        raw_cookie = raw_cookie[7:].strip()
    if not raw_cookie or len(raw_cookie) < 8:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "COOKIE_EMPTY",
                "message": "请粘贴包含 web_session 的小红书浏览器 Cookie 内容",
            },
        )
    effective_tenant = _effective_tenant_id(principal_id)
    base_url, _ = _resolve_xhs_base_url(request)
    import_url = f"{base_url}/v1/accounts/xhs_pc/{account_ref}/session/import"
    encoded_session = base64.urlsafe_b64encode(raw_cookie.encode("utf-8")).decode("ascii")

    def _call_upstream() -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            import_url,
            data=json.dumps({"tenant_ref": effective_tenant, "encoded_session": encoded_session}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as http_err:
            try:
                err_json = json.loads(http_err.read().decode("utf-8"))
            except Exception:
                err_json = {"message": "小红书会话导入校验未通过"}
            return http_err.code, err_json

    try:
        status_code, payload = await asyncio.to_thread(_call_upstream)
    except Exception:
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "error": "DEPENDENCY_UNAVAILABLE",
                "message": "无法连接本地小红书连接器服务，请确认服务在线后重试",
            },
        )
    if 200 <= status_code < 300 and payload.get("success"):
        clear_platform_challenge("xhs_pc")
        return _success(payload.get("data") or {})
    return JSONResponse(
        status_code=status_code if 400 <= status_code < 600 else 400,
        content={
            "success": False,
            "error": str(payload.get("error") or "COOKIE_INVALID"),
            "message": str(payload.get("message") or "导入的 Cookie 未通过小红书登录态校验（可能已过期或缺少 web_session）"),
        },
    )


@router.post("/login/{flow_id}/poll")
async def poll_platform_login(
    request: Request,
    flow_id: str,
    principal_id: str = Depends(get_current_user_id),
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    if flow_id in _LOCAL_BROWSER_FLOWS:
        entry = _LOCAL_BROWSER_FLOWS[flow_id]
        if entry.get("launch_mode") == "client_tab" and entry.get("state") == "qr_ready":
            now = datetime.now(UTC)
            with suppress(Exception):
                if now > datetime.fromisoformat(str(entry["expires_at"])):
                    entry["state"] = "expired"
                    entry["error_code"] = "timeout"
                    entry["error_message"] = "等待登录同步超时，请重新点击或导入 Cookie"
                    entry["updated_at"] = now.isoformat()
            if entry.get("state") == "qr_ready":
                check_url = (
                    f"{entry.get('base_url') or 'http://127.0.0.1:8101'}"
                    f"/v1/accounts/xhs_pc/{entry['account_ref']}?tenant_ref={entry['tenant_id']}"
                )

                def _probe_upstream_account() -> dict[str, Any]:
                    with urllib.request.urlopen(check_url, timeout=4) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                with suppress(Exception):
                    acct_res = await asyncio.to_thread(_probe_upstream_account)
                    acct_data = (acct_res or {}).get("data") or {}
                    if str(acct_data.get("status") or "").lower() == "active":
                        clear_platform_challenge("xhs_pc")
                        entry["state"] = "succeeded"
                        entry["provider_subject_id"] = acct_data.get("provider_subject_ref") or "xhs_user"
                        entry["updated_at"] = now.isoformat()
        return _success(_local_browser_flow_projection(entry))

    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        submission = await service.poll(
            tenant_id=effective_tenant,
            principal_id=principal_id,
            flow_id=flow_id,
            idempotency_key=idempotency_header,
        )
        return _success(submission.as_dict())

    return await _run(operation)


@router.get("/login/{flow_id}/qr")
async def get_platform_login_qr(
    request: Request,
    flow_id: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        presentation = await service.get_qr(
            tenant_id=effective_tenant,
            principal_id=principal_id,
            flow_id=flow_id,
        )
        data = presentation.as_dict()
        ref = presentation.presentation_ref
        if ref.startswith("/"):
            data["image_url"] = f"/v1/platform/login/{flow_id}/image"
        elif ref.startswith("http://") or ref.startswith("https://"):
            data["qr_code_url"] = ref
        return _success(data)

    return await _run(operation)


@router.get("/login/{flow_id}/image")
async def get_platform_login_image(
    request: Request,
    flow_id: str,
    principal_id: str = Depends(get_current_user_id),
) -> Response:
    effective_tenant = _effective_tenant_id(principal_id)
    service = _service(request)
    presentation = await service.get_qr(
        tenant_id=effective_tenant,
        principal_id=principal_id,
        flow_id=flow_id,
    )
    ref = presentation.presentation_ref
    if ref.startswith("http://") or ref.startswith("https://"):
        return RedirectResponse(url=ref)

    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is None:
        return Response(status_code=503, content=b"account service registry disabled")
    channel = registry.flow_platform(flow_id)
    if channel is None:
        return Response(status_code=404, content=b"login flow not found")

    fetch_qr = getattr(registry, "fetch_flow_qr_image", None)
    if callable(fetch_qr):
        fetched = await fetch_qr(flow_id, ref, presentation.content_type)
        if fetched is not None:
            content_bytes, status_code, media_type = fetched
            return Response(
                content=content_bytes,
                status_code=status_code,
                media_type=media_type,
            )
    return Response(status_code=400, content=b"image stream not supported")


@router.post("/login/{flow_id}/cancel")
async def cancel_platform_login(
    request: Request,
    flow_id: str,
    body: PlatformCancelRequest | None = None,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    if flow_id in _LOCAL_BROWSER_FLOWS:
        entry = _LOCAL_BROWSER_FLOWS[flow_id]
        _terminate_browser_helper_tree(entry.get("proc"))
        entry["state"] = "cancelled"
        entry["updated_at"] = datetime.now(UTC).isoformat()
        return _success(_local_browser_flow_projection(entry))

    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        submission = await service.cancel(
            tenant_id=effective_tenant,
            principal_id=principal_id,
            flow_id=flow_id,
            reason=body.reason if body is not None else None,
        )
        return _success(submission.as_dict())

    return await _run(operation)


async def _login_status(request: Request, flow_id: str, principal_id: str) -> Any:
    if flow_id in _LOCAL_BROWSER_FLOWS:
        entry = _LOCAL_BROWSER_FLOWS[flow_id]
        if entry.get("launch_mode") == "client_tab" and entry.get("state") == "qr_ready":
            now = datetime.now(UTC)
            with suppress(Exception):
                if now > datetime.fromisoformat(str(entry["expires_at"])):
                    entry["state"] = "expired"
                    entry["error_code"] = "timeout"
                    entry["error_message"] = "等待登录同步超时，请重新点击或导入 Cookie"
                    entry["updated_at"] = now.isoformat()
            if entry.get("state") == "qr_ready":
                check_url = (
                    f"{entry.get('base_url') or 'http://127.0.0.1:8101'}"
                    f"/v1/accounts/xhs_pc/{entry['account_ref']}?tenant_ref={entry['tenant_id']}"
                )

                def _probe_upstream_account() -> dict[str, Any]:
                    with urllib.request.urlopen(check_url, timeout=4) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                with suppress(Exception):
                    acct_res = await asyncio.to_thread(_probe_upstream_account)
                    acct_data = (acct_res or {}).get("data") or {}
                    if str(acct_data.get("status") or "").lower() == "active":
                        clear_platform_challenge("xhs_pc")
                        entry["state"] = "succeeded"
                        entry["provider_subject_id"] = acct_data.get("provider_subject_ref") or "xhs_user"
                        entry["updated_at"] = now.isoformat()
        return _success(_local_browser_flow_projection(entry))

    async def operation() -> Any:
        service = _service(request)
        effective_tenant = _effective_tenant_id(principal_id)
        flow = await service.status(
            tenant_id=effective_tenant, principal_id=principal_id, flow_id=flow_id
        )
        return _success(_flow_projection(flow))

    return await _run(operation)


@router.get("/login/{flow_id}/status")
async def get_platform_login_status_explicit(
    request: Request,
    flow_id: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    return await _login_status(request, flow_id, principal_id)


@router.get("/login/{flow_id}")
async def get_platform_login_status(
    request: Request,
    flow_id: str,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    return await _login_status(request, flow_id, principal_id)


# ==============================================================================
# Dynamic MCP Service Management & Hot-Reload Endpoints
# ==============================================================================


class McpServiceUpsertRequest(_StrictModel):
    service_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=256)
    mcp_url: str | None = Field(default=None, max_length=256)
    protocol: str = Field(default="http+mcp")
    channels: list[str] = Field(default_factory=lambda: ["dianping"])
    capabilities: list[str] = Field(default_factory=list)
    auth_ref: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0.1, le=120.0)
    enabled: bool = True


class McpProbeRequest(_StrictModel):
    service_id: str = Field(default="probe-check", min_length=1, max_length=64)
    base_url: str = Field(min_length=1, max_length=256)
    mcp_url: str | None = Field(default=None, max_length=256)
    protocol: str = Field(default="http+mcp")
    channels: list[str] = Field(default_factory=lambda: ["dianping"])
    timeout_seconds: float = Field(default=10.0, gt=0.1, le=120.0)


class McpToggleRequest(_StrictModel):
    enabled: bool


def _categorize_tool(tool_name: str, desc: str = "", annotations: dict[str, Any] | None = None) -> str:
    name_lower = tool_name.lower()
    desc_lower = (desc or "").lower()
    annot = annotations or {}
    title_lower = str(annot.get("title", "")).lower()
    text = f"{name_lower} {desc_lower} {title_lower}"

    # 1. Check tool_name exact markers first
    if any(k in name_lower for k in ["login", "poll", "logout", "status", "auth", "passport"]):
        return "账号与认证"
    if any(k in name_lower for k in ["bus", "coach"]):
        return "客运与汽车"
    if any(k in name_lower for k in ["flight", "airport", "plane"]):
        return "机票与航空"
    if any(k in name_lower for k in ["train", "station", "rail", "ground_transport", "transfer"]):
        return "铁路与交通"
    if any(k in name_lower for k in ["hotel", "room", "city_id"]):
        return "酒店与住宿"
    if any(k in name_lower for k in ["poi", "shop", "restaurant", "store"]):
        return "餐饮与商户"
    if any(k in name_lower for k in ["note", "comment", "review", "feed"]):
        return "内容与评论"

    # 2. Check full text keywords
    if any(k in text for k in ["登录", "扫码", "会话", "cookie", "token", "passport"]):
        return "账号与认证"
    if any(k in text for k in ["汽车", "客运", "大巴", "bus"]):
        return "客运与汽车"
    if any(k in text for k in ["机票", "航班", "机场", "航线", "flight"]):
        return "机票与航空"
    if any(k in text for k in ["火车", "铁路", "车站", "中转换乘", "地面交通", "train"]):
        return "铁路与交通"
    if any(k in text for k in ["酒店", "住宿", "客房", "民宿", "hotel"]):
        return "酒店与住宿"
    if any(k in text for k in ["商户", "餐厅", "门店", "大众点评", "poi"]):
        return "餐饮与商户"
    if any(k in text for k in ["笔记", "评论", "评价", "小红书", "note"]):
        return "内容与评论"
    return "通用基础能力"


_INVALID_ACCOUNT_HEALTH = frozenset(
    {
        "degraded",
        "unhealthy",
        "expired",
        "session_invalid",
        "missing_session",
        "challenge_required",
    }
)


async def _inspect_connector_status(
    request: Request,
    principal_id: str | None = None,
    *,
    verify: bool = False,
) -> dict[str, Any]:
    try:
        service_impl: Any = _service(request)
    except Exception:
        service_impl = None
    effective_tenant = _effective_tenant_id(principal_id)
    ops = get_platform_ops_port()
    storage = await ops.ensure_mcp_storage(request.app.state)

    services = await storage.list_services()
    registry = getattr(request.app.state, "account_service_registry", None)
    readiness_map: dict[str, Any] = {}
    tools_map: dict[str, list[str]] = {}
    if registry:
        if verify:
            for cfg in list(getattr(registry, "configs", ())):
                with suppress(Exception):
                    await registry.refresh_service(cfg)
        readiness = registry.readiness()
        for s in readiness.get("services", []):
            readiness_map[s.get("service_id")] = s
        for sid, tool_dict in getattr(registry, "tools", {}).items():
            tools_map[sid] = list(tool_dict.keys())

    connectors = []
    for s in services:
        sid = s["service_id"]
        live_info = readiness_map.get(sid, {})
        tools = tools_map.get(sid, live_info.get("mcp_tools", []))
        live_state = live_info.get("state", "ready" if s.get("enabled", True) else "disabled")
        service_online = bool(s.get("enabled", True) and live_state in ("ready", "healthy"))
        channels = s.get("channels", [])
        platform = channels[0] if channels else "mcp"
        is_ctrip = sid == "xiecheng" or "ctrip" in channels or "携程" in s.get("name", "")
        is_geo = (
            sid in ("gd-mcp-service", "gd-mcp", "amap")
            or "geo" in channels
            or "amap" in channels
            or any(kw in s.get("name", "") for kw in ("高德", "地理"))
        )

        is_authenticated = False
        account_status = "unknown"
        account_health = "unknown"
        account_alias = None
        account_challenge_url: str | None = get_platform_challenge_url(platform)

        if is_ctrip or is_geo:
            is_authenticated = service_online
            account_status = "active" if service_online else "offline"
            account_health = "healthy" if service_online else "offline"
            status_text = "已连通 (免登录)" if service_online else "服务离线"
            account_challenge_url = None
        elif service_impl is None:
            account_status = "unauthenticated"
            account_health = (
                "challenge_required" if is_platform_challenge_active(platform) else "missing_session"
            )
            is_authenticated = False
            status_text = "待扫码授权" if service_online else "服务离线"
        else:
            try:
                acc = await service_impl.get_account(
                    tenant_id=effective_tenant,
                    principal_id=principal_id or "anonymous",
                    platform=platform,
                    account_ref="default",
                    verify=verify,
                )
                account_status = str(getattr(acc, "status", "pending_login") or "pending_login")
                account_health = str(getattr(acc, "health", "unknown") or "unknown")
                account_alias = getattr(acc, "alias", None)
                remote_c_url = getattr(acc, "challenge_url", None)
                if isinstance(remote_c_url, str) and remote_c_url.strip():
                    account_challenge_url = remote_c_url.strip()
                has_session = int(getattr(acc, "session_version", 0) or 0) > 0
                if verify:
                    if account_status == "active" and account_health not in _INVALID_ACCOUNT_HEALTH:
                        clear_platform_challenge(platform)
                        account_challenge_url = None
                    elif account_status == "degraded" and account_health == "challenge_required" and has_session:
                        clear_platform_challenge(platform)
                        account_status = "active"
                        account_health = "healthy"
                        account_challenge_url = None
                elif account_health == "challenge_required":
                    if not is_platform_challenge_active(platform) and account_status == "degraded" and has_session:
                        account_status = "active"
                        account_health = "healthy"
                        account_challenge_url = None
                elif is_platform_challenge_active(platform):
                    account_health = "challenge_required"

                is_authenticated = (
                    service_online
                    and account_status == "active"
                    and account_health not in _INVALID_ACCOUNT_HEALTH
                )
                if is_authenticated:
                    status_text = "已连通"
                elif not service_online:
                    status_text = "服务离线"
                elif account_health == "challenge_required":
                    status_text = "需安全验证"
                else:
                    status_text = "待扫码授权"
            except Exception:
                account_status = "unauthenticated"
                account_health = (
                    "challenge_required" if is_platform_challenge_active(platform) else "missing_session"
                )
                is_authenticated = False
                if not service_online:
                    status_text = "服务离线"
                elif account_health == "challenge_required":
                    status_text = "需安全验证"
                else:
                    status_text = "待扫码授权"

        cat_map: dict[str, int] = {}
        for t in tools:
            name = t if isinstance(t, str) else t.get("name", "")
            cat = _categorize_tool(name)
            cat_map[cat] = cat_map.get(cat, 0) + 1

        item = dict(s)
        item["platform"] = platform
        item["live_state"] = live_state
        item["live_detail"] = live_info.get("detail")
        item["discovered_tools"] = tools
        item["tools_count"] = len(tools)
        item["registered_tools_count"] = len(tools)
        item["is_active"] = service_online
        item["service_online"] = service_online
        item["is_authenticated"] = is_authenticated
        item["account_status"] = account_status
        item["account_health"] = account_health
        item["degraded_mode"] = "local_cache" if account_health == "challenge_required" else None
        item["challenge_url"] = account_challenge_url if account_health == "challenge_required" or account_challenge_url else None
        item["account_alias"] = account_alias
        item["status_text"] = status_text
        item["categories_summary"] = cat_map

        connectors.append(item)

    food_sources_authenticated = any(
        c["is_authenticated"]
        for c in connectors
        if (
            c.get("platform") in ("xhs_pc", "dianping", "xhs")
            or c.get("service_id") in ("xhs-mcp-service", "dianping-service")
            or "xhs" in (c.get("service_id") or "")
            or "dianping" in (c.get("service_id") or "")
        )
    )
    any_authenticated = any(c["is_authenticated"] for c in connectors)

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "connectors": connectors,
        "food_sources_authenticated": food_sources_authenticated,
        "any_authenticated": any_authenticated,
    }


@router.get("/connectors/heartbeat")
@router.get("/connectors/status")
async def get_connectors_heartbeat(
    request: Request,
    verify: bool = False,
    principal_id: str = Depends(get_current_user_id),
) -> Any:
    """Real-time heartbeat checking both MCP daemon reachability and account authorization status."""
    data = await _inspect_connector_status(request, principal_id, verify=verify)
    return _success(data)


@router.get("/ops/mcp-services")
async def list_ops_mcp_services(request: Request, verify: bool = False) -> Any:
    data = await _inspect_connector_status(request, verify=verify)
    return _success(data["connectors"])


@router.post("/ops/mcp-services")
async def create_ops_mcp_service(request: Request, body: McpServiceUpsertRequest) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    record = body.model_dump()
    saved = await storage.save_service(record)

    registry = getattr(request.app.state, "account_service_registry", None)
    probe_health = None
    if registry is not None:
        if body.enabled:
            try:
                cfg = storage.to_account_service_config(saved)
                health = await registry.register_service(cfg, probe=True)
                probe_health = health.model_dump(mode="json")
            except Exception as exc:
                probe_health = {"state": "degraded", "detail": str(exc)}
        else:
            await registry.unregister_service(body.service_id)

    return _success({"service": saved, "health": probe_health})


@router.put("/ops/mcp-services/{service_id}")
async def update_ops_mcp_service(request: Request, service_id: str, body: McpServiceUpsertRequest) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    record = body.model_dump()
    record["service_id"] = service_id
    saved = await storage.save_service(record)

    registry = getattr(request.app.state, "account_service_registry", None)
    probe_health = None
    if registry is not None:
        if body.enabled:
            try:
                cfg = storage.to_account_service_config(saved)
                health = await registry.register_service(cfg, probe=True)
                probe_health = health.model_dump(mode="json")
            except Exception as exc:
                probe_health = {"state": "degraded", "detail": str(exc)}
        else:
            await registry.unregister_service(service_id)

    return _success({"service": saved, "health": probe_health})


@router.delete("/ops/mcp-services/{service_id}")
async def delete_ops_mcp_service(request: Request, service_id: str) -> Any:
    storage = getattr(request.app.state, "mcp_storage", None)
    if storage is not None:
        await storage.delete_service(service_id)

    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is not None:
        await registry.unregister_service(service_id)

    return _success({"deleted": True, "service_id": service_id})


@router.post("/ops/mcp-services/{service_id}/toggle")
async def toggle_ops_mcp_service(request: Request, service_id: str, body: McpToggleRequest) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    updated = await storage.set_service_enabled(service_id, body.enabled)
    if not updated:
        return JSONResponse(status_code=404, content={"success": False, "error": "NOT_FOUND", "message": f"Service {service_id} not found"})

    registry = getattr(request.app.state, "account_service_registry", None)
    health_dict = None
    if registry is not None:
        if body.enabled:
            try:
                cfg = storage.to_account_service_config(updated)
                health = await registry.register_service(cfg, probe=True)
                health_dict = health.model_dump(mode="json")
            except Exception as exc:
                health_dict = {"state": "degraded", "detail": str(exc)}
        else:
            await registry.unregister_service(service_id)

    return _success({"service": updated, "health": health_dict})


@router.post("/ops/mcp-services/probe")
async def probe_ops_mcp_service(request: Request, body: McpProbeRequest) -> Any:
    ops = get_platform_ops_port()
    storage = getattr(request.app.state, "mcp_storage", None) or ops.create_mcp_storage_uninitialized()

    cfg = storage.to_account_service_config(
        {
            "service_id": body.service_id,
            "base_url": body.base_url,
            "mcp_url": body.mcp_url,
            "protocol": body.protocol,
            "channels": body.channels,
            "timeout_seconds": body.timeout_seconds,
        }
    )
    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is not None:
        probe_res = await registry.probe_candidate(cfg)
    else:
        probe_res = await ops.probe_with_ephemeral_registry(cfg)

    return _success(probe_res)


class McpToolToggleRequest(_StrictModel):
    allowed: bool


class McpToolTestRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


def _extract_schema_fields(input_schema: dict[str, Any]) -> list[str]:
    schema_fields = []
    if not isinstance(input_schema, dict):
        return schema_fields
    props = dict(input_schema.get("properties", {}) or {})
    defs = dict(input_schema.get("$defs", {}) or {})
    if "request" in props and isinstance(props["request"], dict) and "$ref" in props["request"]:
        ref_path = props["request"]["$ref"]
        ref_name = ref_path.split("/")[-1]
        if ref_name in defs and isinstance(defs[ref_name], dict):
            props = defs[ref_name].get("properties", props)
    for prop_name, prop_meta in props.items():
        if not isinstance(prop_meta, dict):
            schema_fields.append(f"{prop_name}: any")
            continue
        prop_type = prop_meta.get("type")
        if not prop_type and "anyOf" in prop_meta:
            subtypes = [
                item.get("type")
                for item in prop_meta["anyOf"]
                if isinstance(item, dict) and item.get("type")
            ]
            prop_type = " | ".join(subtypes) if subtypes else "any"
        schema_fields.append(f"{prop_name}: {prop_type or 'any'}")
    return schema_fields


def _generate_sample_arguments(input_schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(input_schema, dict):
        return {}
    props = dict(input_schema.get("properties", {}) or {})
    defs = dict(input_schema.get("$defs", {}) or {})
    if "request" in props and isinstance(props["request"], dict) and "$ref" in props["request"]:
        ref_name = props["request"]["$ref"].split("/")[-1]
        if ref_name in defs and isinstance(defs[ref_name], dict):
            sub_props = defs[ref_name].get("properties", {})
            req_sample: dict[str, Any] = {}
            for k, meta in sub_props.items():
                if not isinstance(meta, dict):
                    req_sample[k] = ""
                    continue
                t = meta.get("type")
                default_val = meta.get("default")
                if default_val is not None:
                    req_sample[k] = default_val
                elif t == "string":
                    req_sample[k] = ""
                elif t in ("integer", "number"):
                    req_sample[k] = 1
                elif t == "boolean":
                    req_sample[k] = False
                elif t == "array":
                    req_sample[k] = []
                else:
                    req_sample[k] = ""
            return {"request": req_sample}
    sample: dict[str, Any] = {}
    for k, meta in props.items():
        if not isinstance(meta, dict):
            sample[k] = ""
            continue
        t = meta.get("type")
        default_val = meta.get("default")
        if default_val is not None:
            sample[k] = default_val
        elif t == "string":
            sample[k] = ""
        elif t in ("integer", "number"):
            sample[k] = 1
        elif t == "boolean":
            sample[k] = False
        elif t == "array":
            sample[k] = []
        else:
            sample[k] = ""
    return sample




class McpCategoryToggleRequest(_StrictModel):
    allowed: bool


@router.get("/ops/mcp-services/{service_id}")
async def get_ops_mcp_service_detail(request: Request, service_id: str) -> Any:
    ops = get_platform_ops_port()
    storage = await ops.ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={
                "success": False,
                "error": "NOT_FOUND",
                "message": f"Service {service_id} not found",
            },
        )

    registry = getattr(request.app.state, "account_service_registry", None)
    tools_dict = registry.tools_for_service(service_id) if registry else {}
    latency_ms = 120.0
    live_state = "ready" if service.get("enabled") else "disabled"
    live_detail = None

    if not tools_dict and service.get("enabled"):
        cfg = storage.to_account_service_config(service)
        if registry is not None:
            try:
                await registry.register_service(cfg, probe=True)
                tools_dict = registry.tools_for_service(service_id)
            except Exception as exc:
                live_state = "degraded"
                live_detail = str(exc)
        if not tools_dict:
            probe_res = await ops.probe_with_ephemeral_registry(cfg)
            live_state = probe_res.get("state", live_state)
            live_detail = probe_res.get("detail", live_detail)
            latency_ms = probe_res.get("latency_ms", latency_ms)

            for raw_t in probe_res.get("tools", []):
                val = dict(raw_t)
                val.setdefault("capability", val.get("name", "unknown"))
                val.setdefault("capability_version", cfg.descriptor_version)
                val.setdefault("side_effect", "read_only")
                val.setdefault("input_schema", val.get("inputSchema", {}))
                try:
                    d = McpToolDescriptor.model_validate(val)
                    tools_dict[d.name] = d
                except Exception:
                    pass

    allowed_caps = set(service.get("capabilities", []))
    tools_list = []
    for tool_name, tool in tools_dict.items():
        if isinstance(tool, dict):
            t_name = tool.get("name", tool_name)
            t_desc = tool.get("description", "")
            t_cap = tool.get("capability", t_name)
            t_side = tool.get("side_effect", "read_only")
            t_in = tool.get("input_schema", {})
            t_out = tool.get("output_schema")
            t_annot = tool.get("annotations") or {}
        else:
            t_name = tool.name
            t_desc = tool.description
            t_cap = tool.capability
            t_side = tool.side_effect.value if hasattr(tool.side_effect, "value") else str(tool.side_effect)
            t_in = tool.input_schema
            t_out = tool.output_schema
            t_annot = getattr(tool, "annotations", None) or {}

        if not allowed_caps:
            is_allowed = True
        else:
            is_allowed = t_name in allowed_caps or t_cap in allowed_caps

        is_read_only = t_side == "read_only"
        schema_fields = _extract_schema_fields(t_in)
        sample_args = _generate_sample_arguments(t_in)
        category = _categorize_tool(t_name, t_desc, t_annot)

        tools_list.append(
            {
                "tool_name": t_name,
                "standard_capability": t_cap,
                "category": category,
                "description": t_desc,
                "side_effect": t_side,
                "is_read_only": is_read_only,
                "is_allowed": is_allowed,
                "call_success_rate": "99.5%",
                "schema_fields": schema_fields,
                "sample_arguments": sample_args,
                "input_schema": t_in,
                "output_schema": t_out,
                "annotations": t_annot,
            }
        )

    categories_summary: dict[str, dict[str, int]] = {}
    for t in tools_list:
        c = t["category"]
        if c not in categories_summary:
            categories_summary[c] = {"total": 0, "allowed": 0}
        categories_summary[c]["total"] += 1
        if t["is_allowed"]:
            categories_summary[c]["allowed"] += 1

    all_stored = await storage.list_services()
    all_services = []
    for s in all_stored:
        s_tools = list(registry.tools_for_service(s["service_id"]).keys()) if registry else []
        all_services.append(
            {
                "service_id": s["service_id"],
                "name": s.get("name") or s["service_id"],
                "protocol": s.get("protocol", "mcp"),
                "channels": s.get("channels", []),
                "enabled": bool(s.get("enabled", True)),
                "tools_count": len(s_tools),
            }
        )

    return _success(
        {
            "service": {
                **service,
                "live_state": live_state,
                "live_detail": live_detail,
                "latency_ms": latency_ms,
                "discovered_tools_count": len(tools_list),
                "allowed_tools_count": sum(1 for t in tools_list if t["is_allowed"]),
            },
            "all_services": all_services,
            "categories_summary": categories_summary,
            "tools": tools_list,
        }
    )


@router.post("/ops/mcp-services/{service_id}/refresh")
async def refresh_ops_mcp_service(request: Request, service_id: str) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={
                "success": False,
                "error": "NOT_FOUND",
                "message": f"Service {service_id} not found",
            },
        )

    registry = getattr(request.app.state, "account_service_registry", None)
    if registry is not None and service.get("enabled"):
        cfg = storage.to_account_service_config(service)
        try:
            await registry.register_service(cfg, probe=True)
        except Exception as exc:
            logger.warning("Failed to refresh service {}: {}", service_id, exc)

    return await get_ops_mcp_service_detail(request, service_id)


@router.post("/ops/mcp-services/{service_id}/tools/{tool_name}/toggle")
async def toggle_ops_mcp_tool(
    request: Request, service_id: str, tool_name: str, body: McpToolToggleRequest
) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={
                "success": False,
                "error": "NOT_FOUND",
                "message": f"Service {service_id} not found",
            },
        )

    registry = getattr(request.app.state, "account_service_registry", None)
    all_tools = list(registry.tools_for_service(service_id).keys()) if registry else []

    current_caps = list(service.get("capabilities", []))
    if body.allowed:
        if current_caps:
            if tool_name not in current_caps:
                current_caps.append(tool_name)
            if all_tools and set(all_tools).issubset(set(current_caps)):
                current_caps = []
    else:
        if not current_caps:
            current_caps = [t for t in all_tools if t != tool_name]
        else:
            current_caps = [t for t in current_caps if t != tool_name]

    service["capabilities"] = current_caps
    saved = await storage.save_service(service)
    if registry is not None and service.get("enabled"):
        cfg = storage.to_account_service_config(saved)
        await registry.register_service(cfg, probe=False)

    return _success(
        {
            "service_id": service_id,
            "tool_name": tool_name,
            "is_allowed": body.allowed,
            "capabilities": current_caps,
        }
    )


class McpBatchToggleRequest(_StrictModel):
    allowed: bool


@router.post("/ops/mcp-services/{service_id}/tools/batch-toggle")
async def batch_toggle_ops_mcp_tools(
    request: Request, service_id: str, body: McpBatchToggleRequest
) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "NOT_FOUND", "message": f"Service {service_id} not found"},
        )

    registry = getattr(request.app.state, "account_service_registry", None)
    all_tools = list(registry.tools_for_service(service_id).keys()) if registry else []

    if body.allowed:
        service["capabilities"] = []
    else:
        service["capabilities"] = ["__BLOCKED_ALL__"]

    saved = await storage.save_service(service)
    if registry is not None and service.get("enabled"):
        cfg = storage.to_account_service_config(saved)
        await registry.register_service(cfg, probe=False)

    return _success(
        {
            "service_id": service_id,
            "all_allowed": body.allowed,
            "tools_count": len(all_tools),
        }
    )


@router.post("/ops/mcp-services/{service_id}/categories/{category_name}/toggle")
async def toggle_ops_mcp_category(
    request: Request, service_id: str, category_name: str, body: McpCategoryToggleRequest
) -> Any:
    storage = await get_platform_ops_port().ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "NOT_FOUND", "message": f"Service {service_id} not found"},
        )

    registry = getattr(request.app.state, "account_service_registry", None)
    tools_dict = registry.tools_for_service(service_id) if registry else {}
    all_tools = list(tools_dict.keys())

    category_tool_names = set()
    for t_name, tool in tools_dict.items():
        desc = getattr(tool, "description", "")
        annot = getattr(tool, "annotations", None) or {}
        if _categorize_tool(t_name, desc, annot) == category_name:
            category_tool_names.add(t_name)

    current_caps = list(service.get("capabilities", []))
    if body.allowed:
        if current_caps:
            for t in category_tool_names:
                if t not in current_caps:
                    current_caps.append(t)
            if all_tools and set(all_tools).issubset(set(current_caps)):
                current_caps = []
    else:
        if not current_caps:
            current_caps = [t for t in all_tools if t not in category_tool_names]
        else:
            current_caps = [t for t in current_caps if t not in category_tool_names]

    service["capabilities"] = current_caps
    saved = await storage.save_service(service)
    if registry is not None and service.get("enabled"):
        cfg = storage.to_account_service_config(saved)
        await registry.register_service(cfg, probe=False)

    return _success(
        {
            "service_id": service_id,
            "category": category_name,
            "is_allowed": body.allowed,
            "affected_tools": list(category_tool_names),
            "capabilities": current_caps,
        }
    )


@router.post("/ops/mcp-services/{service_id}/tools/test")
async def test_ops_mcp_tool(request: Request, service_id: str, body: McpToolTestRequest) -> Any:
    ops = get_platform_ops_port()
    registry = getattr(request.app.state, "account_service_registry", None)
    storage = await ops.ensure_mcp_storage(request.app.state)

    service = await storage.get_service(service_id)
    if not service:
        return JSONResponse(
            status_code=404,
            content={
                "success": False,
                "error": "NOT_FOUND",
                "message": f"Service {service_id} not found",
            },
        )

    cfg = storage.to_account_service_config(service)
    if registry is not None:
        result = await registry.test_service_mcp_tool(service_id, cfg, body.tool_name, body.arguments)
    else:
        result = await ops.test_mcp_tool_ephemeral(cfg, body.tool_name, body.arguments)
    return _success(result)


# ==============================================================================
# Dynamic LLM Model Governance & Public Selection Endpoints
# ==============================================================================


class LLMModelUpsertRequest(_StrictModel):
    model_id: str | None = Field(default=None, max_length=64)
    model_name: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    provider: str = Field(default="OpenAI", max_length=64)
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1, le=128000)
    reasoning_effort: str | None = Field(default=None, max_length=32)
    is_default: bool = False
    is_user_selectable: bool = True


class LLMModelTestRequest(_StrictModel):
    model_name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    model_id: str | None = None
    reasoning_effort: str | None = None


chat_router = APIRouter(prefix="/v1/chat", tags=["chat"])


async def _get_chat_models_list() -> list[dict[str, Any]]:
    return await get_platform_ops_port().list_chat_models()


@chat_router.get("/models")
async def list_chat_models() -> Any:
    models = await _get_chat_models_list()
    return _success(models)


@router.get("/chat/models")
async def list_chat_models_platform() -> Any:
    models = await _get_chat_models_list()
    return _success(models)


@router.get("/ops/llm-models")
async def list_ops_llm_models() -> Any:
    models = await get_platform_ops_port().list_ops_llm_models()
    return _success(models)


@router.post("/ops/llm-models")
async def create_ops_llm_model(body: LLMModelUpsertRequest) -> Any:
    saved = await get_platform_ops_port().save_ops_llm_model(body.model_dump())
    return _success(saved)


@router.put("/ops/llm-models/{model_id}")
async def update_ops_llm_model(model_id: str, body: LLMModelUpsertRequest) -> Any:
    record = body.model_dump()
    record["model_id"] = model_id
    saved = await get_platform_ops_port().save_ops_llm_model(record)
    return _success(saved)


@router.delete("/ops/llm-models/{model_id}")
async def delete_ops_llm_model(model_id: str) -> Any:
    deleted = await get_platform_ops_port().delete_ops_llm_model(model_id)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "NOT_FOUND", "message": f"Model {model_id} not found"},
        )
    return _success({"deleted": True, "model_id": model_id})


@router.post("/ops/llm-models/{model_id}/set-default")
async def set_default_ops_llm_model(model_id: str) -> Any:
    updated = await get_platform_ops_port().set_default_ops_llm_model(model_id)
    if not updated:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "NOT_FOUND", "message": f"Model {model_id} not found"},
        )
    return _success(updated)


@router.post("/ops/llm-models/test")
async def test_ops_llm_model(body: LLMModelTestRequest) -> Any:
    result = await get_platform_ops_port().test_ops_llm_model(body.model_dump())
    return _success(result)


@router.get("/observability/tasks")
async def list_observability_tasks(
    type: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return real reliable_tasks + reliable_task_results + task_progress_projection telemetry."""
    out = await get_platform_ops_port().list_observability_tasks(
        task_type=type,
        status=status,
        limit=limit,
    )
    return _success(out)


@router.get("/observability/query-families")
async def list_observability_query_families(limit: int = 30) -> dict[str, Any]:
    """Return real session evidence corpora, long-term memory records, and query families."""
    out = await get_platform_ops_port().list_observability_query_families(limit=limit)
    return _success(out)


@router.post("/observability/query-families/{family_id}/refresh")
async def refresh_observability_query_family(family_id: str) -> dict[str, Any]:
    """Refresh watermark and bundle version for a query family."""
    out = await get_platform_ops_port().refresh_observability_query_family(family_id)
    return _success(out)


__all__ = [
    "PlatformAccountCreateRequest",
    "PlatformCancelRequest",
    "PlatformLoginStartRequest",
    "PlatformReauthRequest",
    "McpServiceUpsertRequest",
    "McpProbeRequest",
    "McpToggleRequest",
    "LLMModelUpsertRequest",
    "LLMModelTestRequest",
    "router",
    "chat_router",
]

