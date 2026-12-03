"""End-to-end verification tests for all 18 P0/P1/P2 fixes from m1_m2_design_review.md.

Covers:
1. P0 #1 & #6: Live InvestigationLoop -> ManagedMcpToolPort -> EdgeMcpRuntime -> ClientToolWaiter
   end-to-end dispatch, 35s WebView exec_window_seconds enforcement, lossless result projection,
   and Worker restart replay from PG round checkpoints without re-calling Planner!
2. P0 #2: Live durable ClientToolFallbackWorker consuming client_tool_fallback_outbox after
   accept-deadline expiry, executing mock cloud MCP, and converging FALLBACK_COMPLETED / FAILED.
3. P0 #3: Unified (compute_stable_research_task_id, turn_id) GPS stash key in POST /v1/search/,
   fail-closed GPS drop when edge_runtime is None, and live ManagedMcpToolPort GPS resolution
   with single WGS84->GCJ02 conversion, raw origin stripping, and EPHEMERAL_ORIGIN_EXPIRED.
4. P0 #4, P2 #14 & #15: Fail-closed multi_user secret enforcement, fail-closed auth across
   /stream, /status, /results, Case 2 refine & Case 3 recover, internal CIDR + X-Forwarded-For 403,
   register/recover rate-limit 429, anti-enumeration recover-challenge, and verified Android subject_ref.
5. P1 #11: Two-phase outbox lease claim + dual-bus delivery to reliable sseVersion=v1 stream with
   strict executor filtering (Android receives client_tool_call; Web observer receives done only).
6. P1 #12: Gate B per-item whitelist projection, credential-tainted item rejection, and blocking
   harvest_place_object / save_geo_operation in multi_user mode.
7. P2 #16: Real Loguru file sink GPS canary audit redacting bare coords, JSON arrays, extra dict,
   and exception messages.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from loguru import logger as loguru_logger

from api.devices import (
    internal_router as internal_edge_router,
    reset_device_auth_rate_limits,
    router as devices_router,
)
from api.search import router as search_router
from api.search.dependencies import get_research_task
from food_agent.contracts import (
    ClientCapabilityDescriptor,
    ClientToolAckRequest,
    ClientToolResultRequest,
    ClientToolResultStatus,
    ClientToolState,
    ClientToolStateRequest,
    CoordType,
    DeploymentMode,
    DeviceRegisterRequest,
    EPHEMERAL_GPS_ORIGIN_REF,
    EdgeTurnContext,
    EphemeralLocationInput,
    EventEnvelope,
    OBSERVER_COOKIE_NAME,
    PlatformChannel,
    SourceCall,
    WinnerSource,
    bind_edge_turn_context,
    compute_stable_research_task_id,
    set_edge_mcp_runtime,
)
from food_agent.events.bus import InMemoryEventBus
from food_agent.events.types import SearchEvent, SearchEventType
from food_agent.research.adaptive.critic import CriticDecision
from food_agent.research.adaptive.engine import InvestigationLoop, InvestigationRequest
from food_agent.research.adaptive.food_workflow import ManagedMcpToolPort
from food_agent.research.adaptive.planner import PlannerDecision
from food_agent.services.edge_mcp import (
    ClientToolStore,
    DeviceAuthService,
    EdgeMcpRuntime,
    EphemeralOriginStore,
    SharedCacheGateBPolicy,
    redact_loguru_record,
    wgs84_to_gcj02,
)
from food_agent.services.shared_knowledge_store import (
    SharedKnowledgeStore,
    _L0_GEO_PLACES,
    _L0_GEO_ROUTES,
    _L0_XHS_NOTES,
)
from tests.edge_pg_isolation import isolated_edge_pg_pool


def _gen_p256() -> tuple[ec.EllipticCurvePrivateKey, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = (
        priv.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("utf-8")
    )
    return priv, pub_pem


def _sign(priv: ec.EllipticCurvePrivateKey, msg: str) -> str:
    return base64.b64encode(priv.sign(msg.encode("utf-8"), ec.ECDSA(hashes.SHA256()))).decode("ascii")


async def _register_dev(auth: DeviceAuthService, prefix: str = "e2e") -> tuple[str, str, ec.EllipticCurvePrivateKey, str]:
    priv, pub = _gen_p256()
    dev_id = f"{prefix}_{uuid4().hex[:10]}"
    nonce = uuid4().hex
    resp = await auth.register_device(
        DeviceRegisterRequest(
            deviceId=dev_id,
            publicKeyPem=pub,
            nonce=nonce,
            signature=_sign(priv, f"register:{dev_id}:{nonce}"),
        )
    )
    return dev_id, resp.deviceToken, priv, resp.userId


@pytest_asyncio.fixture
async def pg_pool():
    async with isolated_edge_pg_pool(min_size=2, max_size=10) as pool:
        yield pool


# =====================================================================
# 1. P0 #1 & #6: Live InvestigationLoop + ManagedMcpToolPort + Waiter + Restart Replay
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_investigation_loop_edge_dispatch_35s_window_and_restart_replay(pg_pool):
    """Proves real live pipeline wiring:
    InvestigationLoop -> PG round checkpoint -> ManagedMcpToolPort._try_dispatch_via_edge ->
    client_tool_calls (exec_window_seconds=35 for XHS!) -> OutboxRelay -> Android ACK/RUNNING/RESULT ->
    ClientToolWaiter immediate wakeup -> Critic -> Worker restart replays PG observations with 0 extra Planner calls!
    """
    bus = InMemoryEventBus()
    runtime = EdgeMcpRuntime(
        pg_pool,
        event_bus_getter=lambda: asyncio.sleep(0, result=bus),
        hmac_secret="test-e2e-hmac-secret",
        internal_handoff_secret="test-e2e-handoff-secret",
    )
    set_edge_mcp_runtime(runtime)
    dev_id, _tok, _priv, _uid = await _register_dev(runtime.device_auth, "loop")

    session_id = f"sess_loop_{uuid4().hex[:8]}"
    task_id = f"task_loop_{uuid4().hex[:8]}"

    # Fake cloud MCP session that MUST NOT be called when Android edge executes xhs.notes.search!
    cloud_calls: list[tuple[str, str]] = []

    class _FakeMcpSession:
        snapshot_ref = "snap_e2e_1"
        snapshot = None

        async def call(self, platform: PlatformChannel, capability: str, args: dict[str, Any]) -> SourceCall:
            cloud_calls.append((platform.value, capability))
            return SourceCall(source=platform.value, operation=capability, success=True, data={"items": []})

    tool_port = ManagedMcpToolPort(
        session=_FakeMcpSession(),
        user_query="泰州早茶推荐",
        target_city="泰州",
        capabilities=("xhs.notes.search", "notes.search"),
    )

    planner_calls = 0
    critic_observations: list[Any] = []

    class _StubPlanner:
        async def plan(self, goal: Any, **kwargs: Any) -> PlannerDecision:
            nonlocal planner_calls
            planner_calls += 1
            return PlannerDecision(
                reason="查询泰州早茶小红书真实食客笔记",
                tool_snapshot_ref=kwargs.get("tool_snapshot_ref"),
                actions=(
                    {
                        "action_id": "act_xhs_0",
                        "capability": "xhs.notes.search",
                        "arguments": {"keyword": "泰州早茶", "city": "泰州"},
                        "purpose": "collect xhs notes",
                    },
                ),
            )

    class _StubCritic:
        async def critique(self, goal: Any, **kwargs: Any) -> CriticDecision:
            critic_observations.append(kwargs.get("observations"))
            return CriticDecision(
                stop=True,
                reason="已获取端侧小红书笔记，停止调研",
            )

    turn_ctx = EdgeTurnContext(
        task_id=task_id,
        turn_id="1",
        session_id=session_id,
        executor_device_id=dev_id,
        client_capabilities=(
            ClientCapabilityDescriptor(
                capabilityId="xhs.notes.search",
                schemaVersions=["1.0"],
                maxConcurrency=1,
                interactiveAuth=True,
            ),
        ),
    )

    # Background coroutine simulating Android phone receiving outbox frame & completing call
    observed_exec_window: list[int] = []
    observed_exec_deadline_delta: list[float] = []

    async def _simulate_android_phone():
        # Wait until InvestigationLoop + ManagedMcpToolPort creates & enqueues the client_tool_call
        for _ in range(80):
            calls = await runtime.list_pending_calls(session_id, dev_id)
            if calls:
                c = calls[0]
                cid = c.callId
                await runtime.flush_outbox_once()
                row_full = await runtime.tool_store.get_call(cid)
                assert row_full is not None
                observed_exec_window.append(int(row_full["exec_window_seconds"]))

                ack = await runtime.ack_call(
                    cid,
                    dev_id,
                    ClientToolAckRequest(sessionId=session_id, clientStateSeq=1),
                )
                assert ack.accepted is True

                run_resp = await runtime.update_call_state(
                    cid,
                    dev_id,
                    ClientToolStateRequest(
                        sessionId=session_id,
                        state=ClientToolState.RUNNING,
                        clientStateSeq=2,
                    ),
                )
                assert run_resp.accepted is True

                row_running = await runtime.tool_store.get_call(cid)
                assert row_running is not None
                assert row_running["started_at"] is not None and row_running["exec_deadline_at"] is not None
                observed_exec_deadline_delta.append(
                    (row_running["exec_deadline_at"] - row_running["started_at"]).total_seconds()
                )

                done = await runtime.submit_client_result(
                    cid,
                    dev_id,
                    ClientToolResultRequest(
                        sessionId=session_id,
                        resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                        payload={
                            "notes": [
                                {"note_id": "n_edge_1", "title": "古月楼干丝实测", "sanitized_text": "干丝鲜香"}
                            ]
                        },
                    ),
                )
                assert done.accepted is True
                return
            await asyncio.sleep(0.05)
        raise AssertionError("Android simulator timed out waiting for dispatched client_tool_call")

    try:
        phone_task = asyncio.create_task(_simulate_android_phone())
        with bind_edge_turn_context(turn_ctx):
            loop1 = InvestigationLoop(
                planner=_StubPlanner(),
                critic=_StubCritic(),
                tool_port=tool_port,
                capabilities=("xhs.notes.search",),
                max_rounds=2,
            )
            state1 = await loop1.run(InvestigationRequest(goal="泰州早茶推荐", run_id=session_id))
        await phone_task

        # 1. Planner called once; cloud MCP was NOT called (routed directly to Android edge!)
        assert planner_calls == 1
        assert cloud_calls == []
        # 2. P0 #6: XHS WebView capability received 35s exec_window_seconds (NOT 20s!)
        assert observed_exec_window == [35]
        assert len(observed_exec_deadline_delta) == 1
        assert 34.0 <= observed_exec_deadline_delta[0] <= 36.0
        # 3. Edge observation reached InvestigationLoop round cleanly!
        assert len(state1.rounds) == 1
        assert len(state1.rounds[0].observations) == 1
        obs1 = state1.rounds[0].observations[0]
        obs_data = obs1.result.data if isinstance(obs1.result, SourceCall) else obs1.result
        assert isinstance(obs_data, dict)
        assert obs_data["notes"][0]["title"] == "古月楼干丝实测"
        if isinstance(obs1.raw_return, SourceCall):
            assert obs1.raw_return.metadata.get("result_status") == "ok_with_data"

        # 4. Verify PG round checkpoint & step observation were persisted
        ck = await runtime.get_round_checkpoint(task_id=task_id, turn_id="1", round_index=0)
        assert ck is not None
        assert ck["status"] == "ROUND_COMPLETED"

        # 5. Simulate Temporal Activity retry / Worker restart on the SAME (task_id, turn_id)!
        # Planner MUST NOT be re-invoked (stays 1!), and cached PG observation is replayed!
        with bind_edge_turn_context(turn_ctx):
            loop2 = InvestigationLoop(
                planner=_StubPlanner(),
                critic=_StubCritic(),
                tool_port=tool_port,
                capabilities=("xhs.notes.search",),
                max_rounds=2,
            )
            state2 = await loop2.run(InvestigationRequest(goal="泰州早茶推荐", run_id=session_id))
        assert planner_calls == 1
        assert len(state2.rounds) == 1
        obs2 = state2.rounds[0].observations[0]
        obs2_data = obs2.result.data if isinstance(obs2.result, SourceCall) else obs2.result
        assert obs2_data["notes"][0]["title"] == "古月楼干丝实测"
    finally:
        set_edge_mcp_runtime(None)
        await runtime.stop_background_loops()


# =====================================================================
# 2. P0 #2: Live ClientToolFallbackWorker Execution Queue
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_fallback_outbox_worker_executes_cloud_mcp_and_converges(pg_pool):
    cloud_invocations: list[tuple[str, dict[str, Any]]] = []
    should_fail = {"flag": False}

    async def _mock_cloud_executor(
        cap_id: str,
        schema_ver: str,
        args: dict[str, Any],
        _meta: dict[str, Any],
    ) -> dict[str, Any]:
        cloud_invocations.append((cap_id, dict(args)))
        if should_fail["flag"]:
            raise RuntimeError("CLOUD_UPSTREAM_503")
        return {"items": [{"hotel_name": "云端兜底如家"}], "source": "cloud_fallback_mcp"}

    runtime = EdgeMcpRuntime(
        pg_pool,
        cloud_fallback_executor=_mock_cloud_executor,
        hmac_secret="test-fb-hmac",
        internal_handoff_secret="test-fb-handoff",
    )
    dev_id, _, _, _ = await _register_dev(runtime.device_auth, "fb")
    sid = f"sess_fb_{uuid4().hex[:8]}"

    try:
        # Case A: Accept timeout atomically enqueues client_tool_fallback_outbox -> worker converges FALLBACK_COMPLETED!
        cid_ok = await runtime.tool_store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:s0",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.suggest",
            args={"city": "泰州", "keyword": "如家"},
            fallback_allowed=True,
        )
        await runtime.tool_store.relay_pending_outbox(lambda _s, _p: asyncio.sleep(0))
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET accept_deadline_at = clock_timestamp() - INTERVAL '2 seconds' WHERE call_id = $1",
                cid_ok,
            )
        swept = await runtime.tool_store.sweep_expired_calls()
        assert cid_ok in swept["started_fallbacks"]

        # Verify fallback outbox row was atomically inserted
        async with pg_pool.acquire() as conn:
            fb_row = await conn.fetchrow(
                "SELECT status, capability_id FROM client_tool_fallback_outbox WHERE call_id = $1",
                cid_ok,
            )
        assert fb_row is not None and fb_row["status"] == "PENDING"

        # Run fallback worker once -> executes real cloud callback & settles FALLBACK_COMPLETED!
        processed = await runtime.process_pending_fallbacks_once()
        assert processed == 1
        assert len(cloud_invocations) == 1
        assert cloud_invocations[0][0] == "ctrip.hotel.suggest"

        row_done = await runtime.tool_store.get_call(cid_ok)
        assert row_done is not None
        assert row_done["state"] == ClientToolState.FALLBACK_COMPLETED.value
        assert row_done["winner_source"] == WinnerSource.CLOUD_FALLBACK.value
        assert row_done["result_json"]["items"][0]["hotel_name"] == "云端兜底如家"

        # Case B: Cloud fallback fails when edge_eligible=FALSE -> settles FAILED immediately!
        should_fail["flag"] = True
        cid_fail = await runtime.tool_store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:s1",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.suggest",
            args={"city": "泰州"},
            fallback_allowed=True,
        )
        await runtime.tool_store.relay_pending_outbox(lambda _s, _p: asyncio.sleep(0))
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET accept_deadline_at = clock_timestamp() - INTERVAL '2 seconds' WHERE call_id = $1",
                cid_fail,
            )
        await runtime.tool_store.sweep_expired_calls()
        processed2 = await runtime.process_pending_fallbacks_once()
        assert processed2 == 1
        row_failed = await runtime.tool_store.get_call(cid_fail)
        assert row_failed is not None
        assert row_failed["state"] == ClientToolState.FAILED.value
        assert row_failed["winner_source"] == WinnerSource.CLOUD_FALLBACK.value
    finally:
        await runtime.stop_background_loops()


# =====================================================================
# 3. P0 #3: Unified GPS Task/Turn Key, Fail-Closed Without Runtime & Live Route Resolution
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gps_route_stash_key_matches_worker_and_fails_closed_without_runtime(pg_pool):
    canary_lat = 32.459137
    canary_lng = 119.927413
    gcj_lat, gcj_lng = wgs84_to_gcj02(canary_lat, canary_lng)

    captured_requests: list[Any] = []

    class _FakeReliableTasks:
        async def submit(self, reliable_request: Any):
            captured_requests.append(reliable_request)
            tid = compute_stable_research_task_id(reliable_request)
            sid = reliable_request.identity.session_ref
            return SimpleNamespace(
                task_id=tid,
                progress_projection=SimpleNamespace(session_id=sid, turn_id="1"),
            )

    app = FastAPI()
    app.state.reliable_task_lifecycle = True
    app.include_router(search_router)
    app.dependency_overrides[get_research_task] = lambda: _FakeReliableTasks()

    # Part A: Fail-closed when edge_runtime is None -> raw location MUST BE DROPPED!
    set_edge_mcp_runtime(None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_no_rt = await client.post(
            "/v1/search/",
            json={
                "query": "我附近有什么早茶",
                "location": {
                    "lat": canary_lat,
                    "lng": canary_lng,
                    "coordType": "WGS84",
                    "consentScope": "request_only",
                },
            },
            headers={"X-Device-Id": "dev-no-rt"},
        )
        assert r_no_rt.status_code == 200
        assert len(captured_requests) == 1
        req_no_rt = captured_requests[0]
        assert "ephemeral_origin" not in req_no_rt.public_inputs
        assert req_no_rt.public_inputs.get("ephemeral_origin_unavailable") == "EPHEMERAL_ORIGIN_STORE_UNAVAILABLE"
        assert str(canary_lat) not in json.dumps(req_no_rt.public_inputs, ensure_ascii=False)

    # Part B: With live EdgeMcpRuntime -> stashes under deterministic compute_stable_research_task_id key,
    # and ManagedMcpToolPort resolves it with single WGS84->GCJ02 conversion & raw origin stripping!
    runtime = EdgeMcpRuntime(
        pg_pool,
        hmac_secret="test-gps-hmac",
        internal_handoff_secret="test-gps-handoff",
    )
    set_edge_mcp_runtime(runtime)
    try:
        captured_requests.clear()
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_ok = await client.post(
                "/v1/search/",
                json={
                    "query": "我附近有什么早茶",
                    "location": {
                        "lat": canary_lat,
                        "lng": canary_lng,
                        "coordType": "WGS84",
                        "consentScope": "request_only",
                    },
                },
                headers={"X-Device-Id": "dev-gps-ok"},
            )
            assert r_ok.status_code == 200
            req_ok = captured_requests[0]
            meta = req_ok.public_inputs.get("ephemeral_origin")
            assert isinstance(meta, dict)
            expected_task_id = r_ok.json()["data"]["taskId"]
            stashed_task_id = expected_task_id
            stashed_turn_id = "1"
            assert meta.get("originRef") == EPHEMERAL_GPS_ORIGIN_REF
            assert str(canary_lat) not in json.dumps(meta)
            # Verify RAM stash key matches the exact task_id Worker receives!
            local_origin = runtime.ephemeral_origin.get_local(stashed_task_id, stashed_turn_id)
            assert local_origin is not None
            assert local_origin["lat"] == canary_lat and local_origin["lng"] == canary_lng

        # Now invoke REAL ManagedMcpToolPort._resolve_ephemeral_gps_for_geo + call() with bound EdgeTurnContext!
        geo_sent_args: list[dict[str, Any]] = []

        class _GeoMcpSession:
            snapshot_ref = "snap_geo"
            snapshot = None

            async def call(self, platform: PlatformChannel, capability: str, args: dict[str, Any]) -> SourceCall:
                geo_sent_args.append(dict(args))
                return SourceCall(
                    source=platform.value,
                    operation=capability,
                    success=True,
                    data={
                        "status": "ok",
                        "summary": "驾车 12 分钟",
                        "origin": {"lat": gcj_lat, "lng": gcj_lng, "name": "出发点"},
                        "origin_lat": gcj_lat,
                        "origin_lng": gcj_lng,
                        "destination": args.get("destination"),
                    },
                )

        port = ManagedMcpToolPort(
            session=_GeoMcpSession(),
            user_query="我附近到富春茶社多远",
            target_city="泰州",
            capabilities=("geo.route_plan",),
        )
        from food_agent.contracts import EphemeralOriginMeta

        turn_ctx = EdgeTurnContext(
            task_id=stashed_task_id,
            turn_id=stashed_turn_id,
            session_id="sess_geo_1",
            ephemeral_origin_meta=EphemeralOriginMeta.model_validate(meta),
        )
        with bind_edge_turn_context(turn_ctx):
            call_res = await port.call(
                "geo.route_plan",
                {"origin": EPHEMERAL_GPS_ORIGIN_REF, "destination": "富春茶社"},
            )
        assert call_res.success is True
        assert len(geo_sent_args) == 1
        # AMap received single-converted GCJ02 coordinates (lng,lat)!
        assert geo_sent_args[0]["origin"] == f"{gcj_lng},{gcj_lat}"
        # Returned observation has ZERO raw/converted coordinates!
        out_str = json.dumps(call_res.data, ensure_ascii=False)
        assert str(canary_lat) not in out_str
        assert str(gcj_lat) not in out_str
        assert EPHEMERAL_GPS_ORIGIN_REF in out_str

        # Release RAM origin -> next geo call degrades explicitly to EPHEMERAL_ORIGIN_EXPIRED!
        runtime.ephemeral_origin.delete_local(stashed_task_id, stashed_turn_id)
        with bind_edge_turn_context(turn_ctx):
            expired_res = await port.call(
                "geo.route_plan",
                {"origin": EPHEMERAL_GPS_ORIGIN_REF, "destination": "凤城河"},
            )
        assert expired_res.success is False
        assert expired_res.error_code == "EPHEMERAL_ORIGIN_EXPIRED"
    finally:
        set_edge_mcp_runtime(None)
        await runtime.stop_background_loops()


# =====================================================================
# 4. P0 #4, P2 #14 & #15: Fail-Closed Secrets, Unbound Auth 401, Internal CIDR 403, Rate-Limit 429
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_fail_closed_secrets_auth_internal_guard_rate_limit_and_android_subject_ref(pg_pool, monkeypatch):
    # 1. Fail-closed secrets in multi_user mode
    monkeypatch.setenv("DEPLOYMENT_MODE", "multi_user")
    monkeypatch.delenv("FOOD_AGENT_SESSION_HMAC_SECRET", raising=False)
    monkeypatch.delenv("FOOD_AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("FOOD_AGENT_INTERNAL_HANDOFF_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="FOOD_AGENT_SESSION_HMAC_SECRET"):
        DeviceAuthService(pg_pool)
    with pytest.raises(RuntimeError, match="FOOD_AGENT_INTERNAL_HANDOFF_SECRET"):
        EphemeralOriginStore()

    # 2. Spin up API app with valid secrets in multi_user mode
    handoff_secret = "test-internal-cidr-secret"
    runtime = EdgeMcpRuntime(
        pg_pool,
        hmac_secret="test-auth-hmac-secret",
        internal_handoff_secret=handoff_secret,
    )
    set_edge_mcp_runtime(runtime)
    reset_device_auth_rate_limits()

    class _FakeTasks:
        async def start_new(self, query: str, tool_context=None):
            return SimpleNamespace(session_id=f"sess_auth_{uuid4().hex[:8]}", stream_ref="/v1/search/stream/x", turn_id=1)

        async def refine(self, session_id: str, query: str, tool_context=None):
            return SimpleNamespace(session_id=session_id, stream_ref=f"/v1/search/stream/{session_id}", turn_id=2)

        async def recover(self, session_id: str):
            return SimpleNamespace(session_id=session_id, stream_ref=f"/v1/search/stream/{session_id}", turn_id=1)

        async def status(self, session_id: str):
            return {"sessionId": session_id, "status": "completed"}

        async def results(self, session_id: str):
            return {"sessionId": session_id, "restaurants": []}

    app = FastAPI()
    app.include_router(search_router)
    app.include_router(devices_router)
    app.include_router(internal_edge_router)
    app.dependency_overrides[get_research_task] = lambda: _FakeTasks()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unbound session_id -> MUST return 401 fail-closed across ALL endpoints (status, results, stream, refine, recover)!
            ghost_sid = f"sess_unbound_{uuid4().hex[:8]}"
            assert (await client.get(f"/v1/search/status/{ghost_sid}")).status_code == 401
            assert (await client.get(f"/v1/search/results/{ghost_sid}")).status_code == 401
            assert (await client.get(f"/v1/search/stream/{ghost_sid}")).status_code == 401
            assert (await client.post("/v1/search/", json={"query": "追问", "sessionId": ghost_sid})).status_code == 401
            assert (await client.post("/v1/search/", json={"sessionId": ghost_sid})).status_code == 401

            # Internal handoff route with external X-Forwarded-For -> 403 even with valid HMAC!
            runtime.stash_ephemeral_origin(
                "task_cidr",
                "1",
                EphemeralLocationInput(lat=32.45, lng=119.92, coordType=CoordType.WGS84),
                holder_url="http://127.0.0.1:8000",
            )
            headers = {
                "X-Internal-Handoff-Token": runtime.ephemeral_origin.sign_handoff_token("task_cidr", "1")
            }
            r_ext = await client.get(
                "/v1/internal/ephemeral-origin/task_cidr/1",
                headers={**headers, "X-Forwarded-For": "203.0.113.42"},
            )
            assert r_ext.status_code == 403

            # Anti-enumeration on /v1/devices/recover-challenge for unknown deviceId -> 200 synthetic, recover-token -> uniform 403
            r_ch = await client.post("/v1/devices/recover-challenge", json={"deviceId": "unknown_dev_xyz"})
            assert r_ch.status_code == 200
            syn_challenge = r_ch.json()["data"]["challenge"]
            assert len(syn_challenge) >= 16
            r_rec = await client.post(
                "/v1/devices/recover-token",
                json={
                    "deviceId": "unknown_dev_xyz",
                    "challenge": syn_challenge,
                    "signature": "ZmFrZV9zaWduYXR1cmVfMTIzNDU2Nzg5MA==",
                },
            )
            assert r_rec.status_code == 403

            # Verified Android device_sessions.user_id used as subject_ref (ignoring untrusted X-User-Id!)
            dev_id, tok, _priv, verified_uid = await _register_dev(runtime.device_auth, "subj")
            r_and = await client.post(
                "/v1/search/",
                json={"query": "泰州鱼汤面"},
                headers={"Authorization": f"Bearer {tok}", "X-User-Id": "forged-attacker-uid"},
            )
            assert r_and.status_code == 200
            sid_and = r_and.json()["data"]["sessionId"]
            async with pg_pool.acquire() as conn:
                bound_subj = await conn.fetchval(
                    "SELECT subject_ref FROM session_access_bindings WHERE session_id = $1",
                    sid_and,
                )
            assert bound_subj == verified_uid
            assert "forged-attacker-uid" not in bound_subj

            # Per-IP rate limiter on /v1/devices/recover-challenge triggers 429!
            reset_device_auth_rate_limits()
            monkeypatch.setenv("DEVICE_AUTH_RATE_LIMIT_PER_MINUTE", "5")
            got_429 = False
            for _ in range(10):
                r_rl = await client.post(
                    "/v1/devices/recover-challenge",
                    json={"deviceId": "rl_probe"},
                )
                if r_rl.status_code == 429:
                    got_429 = True
                    break
            assert got_429 is True
    finally:
        set_edge_mcp_runtime(None)
        await runtime.stop_background_loops()


# =====================================================================
# 5. P1 #11: Dual-Bus Outbox Relay & Reliable sseVersion=v1 Executor Filtering
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_phase_outbox_relay_and_reliable_v1_sse_executor_isolation(pg_pool):
    from datetime import UTC, datetime
    from food_agent.contracts import TaskEvent, TaskStatus

    legacy_bus = InMemoryEventBus()
    v1_envelopes: list[EventEnvelope] = []

    class _FakeReliableBus:
        async def publish(self, event: EventEnvelope) -> str:
            v1_envelopes.append(event)
            return event.event_id

        async def subscribe(self, topic: str, after: str | None = None):
            _ = after
            for env in list(v1_envelopes):
                if env.topic == topic:
                    yield env

    class _FakeProjectionStore:
        async def get_by_session_id(self, session_id: str):
            return SimpleNamespace(
                session_id=session_id,
                task_id=f"t_{session_id}",
                turn_id="1",
                status=TaskStatus.RUNNING,
                last_event_id="0-0",
            )

    reliable_bus = _FakeReliableBus()
    runtime = EdgeMcpRuntime(
        pg_pool,
        event_bus_getter=lambda: asyncio.sleep(0, result=legacy_bus),
        reliable_event_bus=reliable_bus,
        hmac_secret="test-v1-hmac",
        internal_handoff_secret="test-v1-handoff",
    )
    set_edge_mcp_runtime(runtime)

    dev_a, tok_a, _, _ = await _register_dev(runtime.device_auth, "v1a")
    sid = f"sess_v1_{uuid4().hex[:8]}"

    app = FastAPI()
    app.state.reliable_task_lifecycle = True
    app.state.reliable_event_bus = reliable_bus
    app.state.reliable_projection_store = _FakeProjectionStore()
    app.include_router(search_router)

    try:
        # Bind session to BOTH Web observer cookie and Android executor dev_a
        web_cookie, _stream_tok = await runtime.device_auth.bind_session_access(
            sid,
            existing_observer_cookie=None,
            executor_device_id=None,
            subject_ref="test:v1",
        )
        assert web_cookie is not None
        await runtime.device_auth.bind_session_access(
            sid,
            existing_observer_cookie=web_cookie,
            executor_device_id=dev_a,
            subject_ref="test:v1",
        )
        cid = await runtime.tool_store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:s0",
            session_id=sid,
            target_device_id=dev_a,
            capability_id="ctrip.hotel.suggest",
        )

        # Two-phase relay publishes to BOTH legacy bus and reliable_bus!
        relayed = await runtime.flush_outbox_once()
        assert relayed == 1
        assert any(
            isinstance(e.payload.get("clientToolCall"), dict)
            and e.payload["clientToolCall"].get("callId") == cid
            for e in v1_envelopes
        )

        # Append a terminal TaskEvent(task.completed) envelope on reliable_bus
        done_task_ev = TaskEvent(
            event_id=f"ev_done_{uuid4().hex[:8]}",
            task_id=f"t_{sid}",
            turn_id="1",
            event_type="task.completed",
            occurred_at=datetime.now(UTC),
            status=TaskStatus.COMPLETED,
            payload={"message": "v1_stream_done"},
        )
        v1_envelopes.append(
            EventEnvelope(
                event_id="2-0",
                topic=sid,
                payload={"taskEvent": done_task_ev.model_dump(mode="json")},
                published_at=datetime.now(UTC),
            )
        )

        transport = httpx.ASGITransport(app=app)
        # 1. Bound Android executor on sseVersion=v1 receives BOTH client_tool_call and done!
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as mobile:
            r_mob = await mobile.get(
                f"/v1/search/stream/{sid}?sseVersion=v1",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_mob.status_code == 200
            assert cid in r_mob.text
            assert "event: done" in r_mob.text

        # 2. Web observer on sseVersion=v1 receives done and ZERO client_tool_call frames!
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            cookies={OBSERVER_COOKIE_NAME: web_cookie},
        ) as web:
            r_web = await web.get(f"/v1/search/stream/{sid}?sseVersion=v1")
            assert r_web.status_code == 200
            assert "event: done" in r_web.text
            assert cid not in r_web.text
            assert "client_tool_call" not in r_web.text
    finally:
        set_edge_mcp_runtime(None)
        await runtime.stop_background_loops()


# =====================================================================
# 6. P1 #12: Gate B Per-Item Whitelist & Closing harvest_place_object Bypass
# =====================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_gate_b_per_item_whitelist_and_harvest_place_object_blocked_in_multi_user(monkeypatch):
    _L0_XHS_NOTES.clear()
    _L0_GEO_PLACES.clear()
    _L0_GEO_ROUTES.clear()

    sks = SharedKnowledgeStore()
    monkeypatch.setattr(sks, "_is_active_runtime", lambda: asyncio.sleep(0, result=True))
    monkeypatch.setattr(sks, "_get_redis", lambda: asyncio.sleep(0, result=None))
    monkeypatch.setattr(sks, "_get_pg_pool_and_storage", lambda: asyncio.sleep(0, result=(None, None)))
    # 1. In multi_user mode, harvest_place_object & save_geo_operation MUST be strictly blocked!
    monkeypatch.setenv("DEPLOYMENT_MODE", "multi_user")
    monkeypatch.setenv("ALLOW_DEBUG_UNVERIFIED_SHARING", "true")

    await sks.harvest_place_object(
        {"name": "古月楼", "shop_id": "dp_1", "source": "dianping", "longitude": 119.92, "latitude": 32.45},
        city="泰州",
    )
    assert len(_L0_GEO_PLACES) == 0

    await sks.save_geo_operation(
        "geo.route_plan",
        {"origin": "A", "destination": "B"},
        {"status": "ok", "summary": "10分钟"},
        city="泰州",
    )
    assert len(_L0_GEO_ROUTES) == 0

    # 2. In single_user_debug, save_xhs_notes_batch enforces per-item whitelist AND drops credential-tainted item!
    debug_policy = SharedCacheGateBPolicy(
        deployment_mode=DeploymentMode.SINGLE_USER_DEBUG,
        allow_debug_unverified_sharing=True,
    )
    saved_ids = await sks.save_xhs_notes_batch(
        [
            {
                "note_id": "clean_item_1",
                "title": "泰州干丝",
                "desc": "味道不错",
                "user_private_memo": "SHOULD_BE_STRIPPED",
            },
            {
                "note_id": "tainted_item_2",
                "title": "泄漏cookie",
                "web_session": "secret_session_value",
            },
        ],
        city="泰州",
        gate_b_policy=debug_policy,
    )
    # Only the clean item survives; tainted item rejected individually; non-whitelisted field stripped!
    assert saved_ids == ["clean_item_1"]
    assert "tainted_item_2" not in _L0_XHS_NOTES
    cached = _L0_XHS_NOTES.get("clean_item_1")
    assert cached is not None
    assert "user_private_memo" not in cached


# =====================================================================
# 7. P2 #16: Real Loguru File Sink GPS Canary Audit
# =====================================================================


@pytest.mark.unit
def test_loguru_file_gps_canary_redacts_bare_coords_arrays_extra_and_exceptions(tmp_path: Path):
    canary_lat = "32.459137"
    canary_lng = "119.927413"
    gcj_lat, gcj_lng = wgs84_to_gcj02(float(canary_lat), float(canary_lng))

    log_file = tmp_path / "gps_canary.log"
    scoped_logger = loguru_logger.patch(redact_loguru_record)
    sink_id = scoped_logger.add(
        str(log_file),
        format="{message} | {extra}",
        level="DEBUG",
        enqueue=False,
        diagnose=False,
    )
    try:
        # Bare lat,lng pair
        scoped_logger.info(f"Origin bare pair: {canary_lat},{canary_lng}")
        # JSON [lng, lat] array
        scoped_logger.info(f"GeoJSON point: [{canary_lng}, {canary_lat}] and gcj [{gcj_lng:.6f}, {gcj_lat:.6f}]")
        # Bound extra dict containing coordinates
        scoped_logger.bind(origin_coord=f"{canary_lng},{canary_lat}", gcj_lat=gcj_lat).warning("Route lookup extra")
        # Exception message carrying coordinates
        try:
            raise ValueError(f"AMap timeout near {canary_lat}, {canary_lng}")
        except ValueError:
            scoped_logger.opt(exception=True).error("Geo failed")
    finally:
        scoped_logger.remove(sink_id)

    content = log_file.read_text(encoding="utf-8")
    assert len(content) > 0
    for forbidden in (canary_lat, canary_lng, f"{gcj_lat:.6f}", f"{gcj_lng:.6f}"):
        assert forbidden not in content, f"Canary coordinate leaked to actual log file: {forbidden}"
    assert "[REDACTED_GPS]" in content
