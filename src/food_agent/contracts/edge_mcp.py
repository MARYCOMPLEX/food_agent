"""Frozen v2.3 M1 Edge-Cloud MCP contracts, capability negotiation, and runtime port."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from enum import StrEnum
import hashlib
import json
from typing import Any, Iterator, Mapping, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .tasks import ResearchRequest

EPHEMERAL_GPS_ORIGIN_REF = "$ephemeral:request_gps_origin"
OBSERVER_COOKIE_NAME = "fa_obs_sid"

# Keys that must never leave an edge client or enter shared stores.
FORBIDDEN_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "web_session",
        "dper",
        "token",
        "device_token",
        "authorization",
        "set-cookie",
        "x-s",
        "x-t",
        "a1",
    }
)


class ExecutionTarget(StrEnum):
    CLIENT_EDGE = "client_edge"
    CLOUD_MCP = "cloud_mcp"
    CLOUD_CACHE = "cloud_cache"


class ClientToolState(StrEnum):
    PENDING_DISPATCH = "PENDING_DISPATCH"
    DISPATCHED = "DISPATCHED"
    ACCEPTED = "ACCEPTED"
    RUNNING = "RUNNING"
    AWAITING_USER = "AWAITING_USER"
    COMPLETED = "COMPLETED"
    FALLBACK_COMPLETED = "FALLBACK_COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_CLIENT_TOOL_STATES: frozenset[ClientToolState] = frozenset(
    {
        ClientToolState.COMPLETED,
        ClientToolState.FALLBACK_COMPLETED,
        ClientToolState.FAILED,
        ClientToolState.CANCELLED,
    }
)

ACTIVE_CLIENT_TOOL_STATES: frozenset[ClientToolState] = frozenset(
    {
        ClientToolState.PENDING_DISPATCH,
        ClientToolState.DISPATCHED,
        ClientToolState.ACCEPTED,
        ClientToolState.RUNNING,
        ClientToolState.AWAITING_USER,
    }
)

FALLBACK_ELIGIBLE_STATES: frozenset[ClientToolState] = frozenset(
    {
        ClientToolState.PENDING_DISPATCH,
        ClientToolState.DISPATCHED,
        ClientToolState.ACCEPTED,
        ClientToolState.RUNNING,
    }
)


class ClientToolResultStatus(StrEnum):
    OK_WITH_DATA = "ok_with_data"
    OK_EMPTY = "ok_empty"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    ERROR = "error"


class WinnerSource(StrEnum):
    CLIENT_EDGE = "client_edge"
    CLOUD_FALLBACK = "cloud_fallback"
    DEADLINE_ENFORCER = "deadline_enforcer"
    USER_CANCEL = "user_cancel"


class FallbackStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class CoordType(StrEnum):
    WGS84 = "WGS84"
    GCJ02 = "GCJ02"


class DeploymentMode(StrEnum):
    MULTI_USER = "multi_user"
    SINGLE_USER_DEBUG = "single_user_debug"


class LicenseBasis(StrEnum):
    CONFIRMED_POLICY = "confirmed_policy"
    SELF_USE_ONLY_UNVERIFIED = "self_use_only_unverified"
    PROHIBITED = "prohibited"


class CacheScope(StrEnum):
    SESSION_ONLY = "session_only"
    SHARED_ALL_LAYERS = "shared_all_layers"


class ClientCapabilityDescriptor(BaseModel):
    """Capability advertised by an edge device during POST /v1/search/ handshake."""

    model_config = ConfigDict(extra="ignore")

    capabilityId: str = Field(..., min_length=3, max_length=128)
    schemaVersions: list[str] = Field(default_factory=lambda: ["1.0"], min_length=1)
    maxConcurrency: int = Field(default=1, ge=1, le=8)
    interactiveAuth: bool = False


class NegotiatedCapability(BaseModel):
    """Result of orthogonal (capabilityId, executionTarget, schemaVersion) negotiation."""

    model_config = ConfigDict(frozen=True)

    capability_id: str
    execution_target: ExecutionTarget | None
    schema_version: str | None
    fallback_allowed: bool
    unavailable_reason: str | None = None


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(version).strip().split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def negotiate_capability(
    capability_id: str,
    *,
    server_supported_versions: Sequence[str],
    client_capabilities: Sequence[ClientCapabilityDescriptor],
    cloud_available: bool,
    fallback_allowed: bool,
    prefer_cloud: bool = False,
) -> NegotiatedCapability:
    """Negotiate execution target & highest intersecting schemaVersion.

    Guarantees backward compatibility when backend upgrades before older Android apps.
    """
    server_set = {v.strip() for v in server_supported_versions if str(v).strip()}
    if prefer_cloud and cloud_available:
        highest = max(server_set, key=_parse_version_tuple) if server_set else "1.0"
        return NegotiatedCapability(
            capability_id=capability_id,
            execution_target=ExecutionTarget.CLOUD_MCP,
            schema_version=highest,
            fallback_allowed=fallback_allowed,
        )

    matched_client = next(
        (cap for cap in client_capabilities if cap.capabilityId == capability_id),
        None,
    )
    if matched_client is not None:
        client_set = {v.strip() for v in matched_client.schemaVersions if str(v).strip()}
        common = server_set & client_set
        if common:
            chosen = max(common, key=_parse_version_tuple)
            return NegotiatedCapability(
                capability_id=capability_id,
                execution_target=ExecutionTarget.CLIENT_EDGE,
                schema_version=chosen,
                fallback_allowed=fallback_allowed,
            )
        if cloud_available:
            highest = max(server_set, key=_parse_version_tuple) if server_set else "1.0"
            return NegotiatedCapability(
                capability_id=capability_id,
                execution_target=ExecutionTarget.CLOUD_MCP,
                schema_version=highest,
                fallback_allowed=fallback_allowed,
            )
        return NegotiatedCapability(
            capability_id=capability_id,
            execution_target=None,
            schema_version=None,
            fallback_allowed=False,
            unavailable_reason="VERSION_INCOMPATIBLE",
        )

    if cloud_available:
        highest = max(server_set, key=_parse_version_tuple) if server_set else "1.0"
        return NegotiatedCapability(
            capability_id=capability_id,
            execution_target=ExecutionTarget.CLOUD_MCP,
            schema_version=highest,
            fallback_allowed=fallback_allowed,
        )
    return NegotiatedCapability(
        capability_id=capability_id,
        execution_target=None,
        schema_version=None,
        fallback_allowed=False,
        unavailable_reason="EXECUTOR_UNAVAILABLE",
    )


class EdgeCapabilitySpec(BaseModel):
    """Canonical mapping between Planner capability names and frozen v2.3 edge capability IDs."""

    model_config = ConfigDict(frozen=True)

    edge_capability_id: str
    platform: str
    planner_capability: str
    supported_versions: tuple[str, ...] = ("1.0",)
    fallback_allowed: bool = False
    exec_window_seconds: int = Field(default=20, ge=5, le=120)
    prefer_cloud: bool = False


EDGE_CAPABILITY_SPECS: tuple[EdgeCapabilitySpec, ...] = (
    EdgeCapabilitySpec(
        edge_capability_id="xhs.notes.search",
        platform="xhs_pc",
        planner_capability="notes.search",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="xhs.notes.detail",
        platform="xhs_pc",
        planner_capability="notes.detail",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="xhs.comments.search",
        platform="xhs_pc",
        planner_capability="comments.search",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="dianping.shop.search",
        platform="dianping",
        planner_capability="places.search",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="dianping.shop.detail",
        platform="dianping",
        planner_capability="places.detail",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="dianping.shop.reviews",
        platform="dianping",
        planner_capability="reviews.search",
        supported_versions=("1.0",),
        fallback_allowed=False,
        exec_window_seconds=35,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="ctrip.hotel.suggest",
        platform="ctrip",
        planner_capability="ctrip_hotel_suggest",
        supported_versions=("1.0",),
        fallback_allowed=True,
        exec_window_seconds=20,
    ),
    EdgeCapabilitySpec(
        edge_capability_id="ctrip.hotel.search",
        platform="ctrip",
        planner_capability="ctrip_hotel_search",
        supported_versions=("1.0",),
        fallback_allowed=True,
        exec_window_seconds=20,
    ),
)

_EDGE_SPEC_BY_ID: dict[str, EdgeCapabilitySpec] = {
    spec.edge_capability_id: spec for spec in EDGE_CAPABILITY_SPECS
}
_EDGE_SPEC_BY_PLATFORM_CAP: dict[tuple[str, str], EdgeCapabilitySpec] = {
    (spec.platform, spec.planner_capability): spec for spec in EDGE_CAPABILITY_SPECS
}


def resolve_edge_capability_spec(
    *,
    platform: str | None = None,
    planner_capability: str | None = None,
    edge_capability_id: str | None = None,
) -> EdgeCapabilitySpec | None:
    """Resolve canonical EdgeCapabilitySpec by edge ID or (platform, planner_capability)."""
    if edge_capability_id:
        found = _EDGE_SPEC_BY_ID.get(edge_capability_id.strip())
        if found is not None:
            return found
    if platform and planner_capability:
        p = platform.strip().lower()
        c = planner_capability.strip()
        if p in {"xhs", "xiaohongshu"}:
            p = "xhs_pc"
        elif p == "dp":
            p = "dianping"
        direct = _EDGE_SPEC_BY_PLATFORM_CAP.get((p, c))
        if direct is not None:
            return direct
        if c in _EDGE_SPEC_BY_ID:
            return _EDGE_SPEC_BY_ID[c]
    return None


def compute_stable_research_task_id(request: ResearchRequest) -> str:
    """Pure deterministic task_id identical to orchestrator.reliable_task.stable_research_task_id.

    Defined in contracts so API admission can stash RAM ephemeral GPS under the exact
    `(task_id, turn_id)` key BEFORE submitting to Temporal.
    """
    explicit = request.public_inputs.get("idempotency_key")
    if isinstance(explicit, str) and explicit:
        source: dict[str, Any] = {"explicit": explicit}
    else:
        session = request.identity.session_ref
        source = {
            "operation": request.operation.value,
            "domain": request.domain,
            "query": request.query,
            "target_task_id": request.target_task_id,
            "query_family_id": request.query_family_id,
            "session_ref": session,
            "tenant_ref": request.identity.tenant_ref,
            "compatibility_version": request.policy.compatibility_version,
            "request_id": request.request_id if not session else None,
        }
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"task-{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:32]}"


class EdgeTurnContext(BaseModel):
    """Per-turn edge execution & ephemeral origin context propagated into the research pipeline."""

    model_config = ConfigDict(frozen=True)

    task_id: str = Field(..., min_length=1)
    turn_id: str = Field(default="1", min_length=1)
    session_id: str = Field(..., min_length=1)
    executor_device_id: str | None = None
    client_capabilities: tuple[ClientCapabilityDescriptor, ...] = ()
    ephemeral_origin_meta: EphemeralOriginMeta | None = None
    ephemeral_origin_unavailable_reason: str | None = None
    frozen_step_call_ids: dict[str, str] = Field(default_factory=dict)


_EDGE_TURN_CONTEXT_VAR: ContextVar[EdgeTurnContext | None] = ContextVar(
    "food_agent_edge_turn_context",
    default=None,
)


def get_edge_turn_context() -> EdgeTurnContext | None:
    """Return the active per-turn EdgeTurnContext, if any."""
    return _EDGE_TURN_CONTEXT_VAR.get()


@contextmanager
def bind_edge_turn_context(ctx: EdgeTurnContext | None) -> Iterator[None]:
    """Bind a per-turn EdgeTurnContext across async research & tool calls."""
    token = _EDGE_TURN_CONTEXT_VAR.set(ctx)
    try:
        yield
    finally:
        _EDGE_TURN_CONTEXT_VAR.reset(token)


class EphemeralLocationInput(BaseModel):
    """Per-request user GPS location (never persisted to PG/Temporal/logs)."""

    model_config = ConfigDict(extra="ignore")

    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    coordType: CoordType | None = None
    consentScope: str = Field(default="request_only")


class EphemeralOriginMeta(BaseModel):
    """Non-sensitive metadata safe to record in task/checkpoint payloads."""

    model_config = ConfigDict(frozen=True)

    hasEphemeralOrigin: bool = True
    originRef: str = EPHEMERAL_GPS_ORIGIN_REF
    coordType: CoordType = CoordType.WGS84
    consentScope: str = "request_only"
    holderUrl: str = ""


class DeviceRegisterRequest(BaseModel):
    deviceId: str = Field(..., min_length=8, max_length=128)
    publicKeyPem: str = Field(..., min_length=64, max_length=4096)
    nonce: str = Field(..., min_length=8, max_length=128)
    signature: str = Field(..., min_length=16, max_length=1024)
    clientPlatform: str = Field(default="android", max_length=32)
    appVersion: str = Field(default="1.0.0", max_length=64)


class DeviceRegisterResponse(BaseModel):
    deviceId: str
    userId: str
    deviceToken: str


class RecoverChallengeRequest(BaseModel):
    deviceId: str = Field(..., min_length=8, max_length=128)


class RecoverChallengeResponse(BaseModel):
    deviceId: str
    challenge: str
    expiresAt: datetime


class RecoverTokenRequest(BaseModel):
    deviceId: str = Field(..., min_length=8, max_length=128)
    challenge: str = Field(..., min_length=8, max_length=256)
    signature: str = Field(..., min_length=16, max_length=1024)


class RecoverTokenResponse(BaseModel):
    deviceId: str
    deviceToken: str


class ClientToolAckRequest(BaseModel):
    sessionId: str = Field(..., min_length=1, max_length=128)
    clientStateSeq: int = Field(..., ge=1)
    queued: bool = False


class ClientToolStateRequest(BaseModel):
    sessionId: str = Field(..., min_length=1, max_length=128)
    state: ClientToolState
    clientStateSeq: int = Field(..., ge=1)
    heartbeat: bool = False
    message: str | None = None

    @field_validator("state")
    @classmethod
    def _validate_client_state(cls, value: ClientToolState) -> ClientToolState:
        if value not in {ClientToolState.RUNNING, ClientToolState.AWAITING_USER}:
            raise ValueError("client /state only accepts RUNNING or AWAITING_USER")
        return value


class ClientToolResultRequest(BaseModel):
    sessionId: str = Field(..., min_length=1, max_length=128)
    resultStatus: ClientToolResultStatus
    errorCode: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ClientToolAdjudicationResult(BaseModel):
    """Uniform response returned by /ack, /state, /result, and internal transitions."""

    model_config = ConfigDict(extra="ignore")

    callId: str
    accepted: bool
    transitioned: bool
    authoritativeState: ClientToolState
    authoritativeSeq: int = 0
    winner: WinnerSource | None = None
    resultStatus: ClientToolResultStatus | None = None
    errorCode: str | None = None
    fallbackStarted: bool = False
    reason: str | None = None


class PendingClientToolCall(BaseModel):
    callId: str
    stepId: str
    sessionId: str
    capabilityId: str
    schemaVersion: str
    args: dict[str, Any] = Field(default_factory=dict)
    state: ClientToolState
    clientStateSeq: int
    searchDeadlineAt: datetime
    acceptDeadlineAt: datetime | None = None
    queueDeadlineAt: datetime | None = None
    execDeadlineAt: datetime | None = None
    userChallengeDeadlineAt: datetime | None = None


class SessionAccessContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    role: str  # "executor" | "observer"
    verified_device_id: str | None = None
    subject_ref: str = ""


class SharedCacheAdmissionRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_domain: str
    license_basis: LicenseBasis
    allowed_fields: tuple[str, ...]
    retention_ttl_seconds: int = Field(ge=0)
    default_scope: CacheScope = CacheScope.SESSION_ONLY


class SharedCacheDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    allow_shared_all_layers: bool
    scope: CacheScope
    reason: str
    filtered_payload: dict[str, Any]
    retention_ttl_seconds: int = 0


def contains_forbidden_credential_key(obj: Any) -> str | None:
    """Recursively scan outgoing/incoming edge payload for leaked credential keys."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            lowered = str(key).strip().lower()
            if lowered in FORBIDDEN_CREDENTIAL_KEYS:
                return lowered
            nested = contains_forbidden_credential_key(value)
            if nested:
                return nested
    elif isinstance(obj, list | tuple):
        for item in obj:
            nested = contains_forbidden_credential_key(item)
            if nested:
                return nested
    return None


@runtime_checkable
class EdgeMcpRuntimePort(Protocol):
    """Cross-layer runtime port allowing API experience layer to invoke M1 services cleanly."""

    async def register_device(self, req: DeviceRegisterRequest) -> DeviceRegisterResponse: ...

    async def create_recovery_challenge(
        self, req: RecoverChallengeRequest
    ) -> RecoverChallengeResponse: ...

    async def recover_device_token(self, req: RecoverTokenRequest) -> RecoverTokenResponse: ...

    async def verify_device_token(self, raw_token: str) -> dict[str, Any] | None: ...

    async def bind_session_access(
        self,
        session_id: str,
        *,
        existing_observer_cookie: str | None,
        executor_device_id: str | None,
        subject_ref: str,
    ) -> tuple[str | None, str]:
        """Return (cookie_to_set_or_None_if_reused, signed_stream_token)."""
        ...

    async def authorize_session_access(
        self,
        session_id: str,
        *,
        observer_cookie: str | None,
        bearer_token: str | None,
        stream_token_query: str | None,
    ) -> SessionAccessContext | None: ...

    async def has_session_binding(self, session_id: str) -> bool: ...

    async def list_pending_calls(
        self,
        session_id: str,
        verified_device_id: str,
    ) -> list[PendingClientToolCall]: ...

    async def ack_call(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolAckRequest,
    ) -> ClientToolAdjudicationResult: ...

    async def update_call_state(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolStateRequest,
    ) -> ClientToolAdjudicationResult: ...

    async def submit_client_result(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolResultRequest,
    ) -> ClientToolAdjudicationResult: ...

    def stash_ephemeral_origin(
        self,
        task_id: str,
        turn_id: str,
        location: EphemeralLocationInput,
        *,
        holder_url: str,
        ttl_seconds: float = 180.0,
    ) -> EphemeralOriginMeta: ...

    def get_ephemeral_origin_internal(
        self,
        task_id: str,
        turn_id: str,
        internal_signature: str,
    ) -> dict[str, Any] | None: ...

    def delete_ephemeral_origin_internal(
        self,
        task_id: str,
        turn_id: str,
        internal_signature: str,
    ) -> bool: ...

    def sign_internal_origin_token(self, task_id: str, turn_id: str) -> str: ...

    async def fetch_ephemeral_origin(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
    ) -> dict[str, Any] | None: ...

    async def release_ephemeral_origin(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
    ) -> None: ...

    async def get_round_checkpoint(
        self,
        task_id: str,
        turn_id: str,
        round_index: int,
    ) -> dict[str, Any] | None: ...

    async def list_step_observations(
        self,
        task_id: str,
        turn_id: str,
        round_index: int,
    ) -> dict[str, dict[str, Any]]: ...

    async def record_step_observation(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        step_id: str,
        execution_target: str,
        call_id: str | None,
        result_status: str,
        observation: Mapping[str, Any],
    ) -> None: ...

    async def mark_round_completed(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        critique: Mapping[str, Any],
    ) -> None: ...

    async def freeze_round_and_enqueue_calls(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        session_id: str,
        target_device_id: str | None,
        plan_metadata: Mapping[str, Any],
        steps: Sequence[Mapping[str, Any]],
        search_deadline_at: datetime | None = None,
    ) -> dict[str, Any]: ...

    async def create_single_call_with_outbox(
        self,
        *,
        call_id: str | None = None,
        task_id: str,
        turn_id: str,
        round_index: int,
        step_id: str,
        session_id: str,
        target_device_id: str,
        capability_id: str,
        schema_version: str = "1.0",
        args: Mapping[str, Any] | None = None,
        fallback_allowed: bool = False,
        exec_window_seconds: int = 20,
        search_deadline_at: datetime | None = None,
        dispatch_deadline_at: datetime | None = None,
    ) -> str: ...

    async def wait_for_call_terminal(
        self,
        call_id: str,
        *,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any] | None: ...

    async def get_call(self, call_id: str) -> dict[str, Any] | None: ...

    async def process_pending_fallbacks_once(self) -> int: ...

    async def is_multi_user_mode(self) -> bool: ...


_EDGE_MCP_RUNTIME: EdgeMcpRuntimePort | None = None


def set_edge_mcp_runtime(runtime: EdgeMcpRuntimePort | None) -> None:
    global _EDGE_MCP_RUNTIME
    _EDGE_MCP_RUNTIME = runtime


def get_edge_mcp_runtime() -> EdgeMcpRuntimePort | None:
    return _EDGE_MCP_RUNTIME
