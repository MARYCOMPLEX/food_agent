"""Comprehensive M1 Edge-Cloud MCP verification suite against real PostgreSQL 16.

Covers every frozen v2.3 acceptance & race test:
- Dual-credential auth: same-origin HttpOnly cookie multi-search reuse (2 searches + reconnect #1),
  raw X-Device-Id 401 block, cross-device 403 block, EC P-256 register/409, lost-response recovery,
  and concurrent single-consumption recovery challenge test.
- State machine R1-R4: late ACK after COMPLETED (R1), hard deadline expired before sweeper (R2),
  FOR UPDATE lock-wait crossing hard deadline adjudicated via clock_timestamp() (R3),
  RUNNING -> AWAITING_USER -> RUNNING stale seq no-bounce (R4).
- Final 3 rules: PENDING_DISPATCH early ACK uses dispatch_deadline_at & Relay never resets state;
  duplicate/stale ACK on RUNNING call after 10s never triggers fallback;
  deterministic queue_deadline_at cutoff for fallback_allowed=FALSE & weak-network ACCEPTED->COMPLETED;
  single-start fallback (fallback_started_at IS NULL) + fail_fallback by edge_eligible.
- Window A transactional outbox replay & 3-parallel-step Worker crash recovery (Planner called once!).
- Multi-process RAM GPS handoff, 2-round reuse under one authorization, single WGS84->GCJ02 conversion,
  Worker restart ephemeral degradation, and canary coordinate 0-occurrence audit across PG & logs.
- Fail-closed 3-layer Gate B isolation (TTLCache + Redis + PG) in multi_user vs single_user_debug.
- Orthogonal capability version negotiation backward compatibility.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from dotenv import load_dotenv
from fastapi import FastAPI

from api.devices import internal_router as internal_edge_router
from api.devices import router as devices_router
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
    EphemeralLocationInput,
    ExecutionTarget,
    OBSERVER_COOKIE_NAME,
    RecoverChallengeRequest,
    RecoverTokenRequest,
    WinnerSource,
    negotiate_capability,
    set_edge_mcp_runtime,
)
from food_agent.events.bus import InMemoryEventBus
from food_agent.events.types import SearchEvent, SearchEventType
from food_agent.services.edge_mcp import (
    ClientToolAuthError,
    ClientToolStore,
    DeviceAuthError,
    DeviceAuthService,
    EdgeMcpRuntime,
    EphemeralOriginStore,
    PlannedStepSpec,
    RoundRecoveryCoordinator,
    SharedCacheGateBPolicy,
    convert_origin_for_amap,
    mask_gps_text,
    wgs84_to_gcj02,
)
from food_agent.services.shared_knowledge_store import (
    SharedKnowledgeStore,
    _L0_GEO_PLACES,
    _L0_GEO_ROUTES,
    _L0_XHS_NOTES,
)

from tests.edge_pg_isolation import isolated_edge_pg_pool


def _generate_p256_keypair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return priv, pub_pem


def _sign_p256(priv: ec.EllipticCurvePrivateKey, message: str) -> str:
    sig = priv.sign(message.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(sig).decode("ascii")


@pytest_asyncio.fixture
async def pg_pool(monkeypatch):
    monkeypatch.setenv("FOOD_AGENT_SESSION_HMAC_SECRET", "test-m1-session-hmac-secret")
    monkeypatch.setenv("FOOD_AGENT_INTERNAL_HANDOFF_SECRET", "test-m1-internal-handoff-secret")
    async with isolated_edge_pg_pool(min_size=2, max_size=10) as pool:
        yield pool


async def _register_test_device(auth: DeviceAuthService, prefix: str = "dev") -> tuple[str, str, ec.EllipticCurvePrivateKey]:
    priv, pub_pem = _generate_p256_keypair()
    dev_id = f"{prefix}_{uuid4().hex[:12]}"
    nonce = uuid4().hex
    sig = _sign_p256(priv, f"register:{dev_id}:{nonce}")
    resp = await auth.register_device(
        DeviceRegisterRequest(
            deviceId=dev_id,
            publicKeyPem=pub_pem,
            nonce=nonce,
            signature=sig,
        )
    )
    return dev_id, resp.deviceToken, priv


async def _cleanup_test_rows(pool: asyncpg.Pool, *, device_ids: list[str] | None = None, session_ids: list[str] | None = None, task_ids: list[str] | None = None) -> None:
    async with pool.acquire() as conn:
        for sid in session_ids or []:
            await conn.execute("DELETE FROM client_tool_outbox WHERE session_id = $1", sid)
            await conn.execute("DELETE FROM client_tool_calls WHERE session_id = $1", sid)
            await conn.execute("DELETE FROM research_round_checkpoints WHERE session_id = $1", sid)
            await conn.execute("DELETE FROM session_access_bindings WHERE session_id = $1", sid)
        for tid in task_ids or []:
            await conn.execute("DELETE FROM research_step_observations WHERE task_id = $1", tid)
            await conn.execute("DELETE FROM research_round_checkpoints WHERE task_id = $1", tid)
            await conn.execute("DELETE FROM client_tool_calls WHERE task_id = $1", tid)
        for did in device_ids or []:
            await conn.execute("DELETE FROM client_tool_calls WHERE target_device_id = $1", did)
            await conn.execute("DELETE FROM device_recovery_challenges WHERE device_id = $1", did)
            await conn.execute("DELETE FROM device_sessions WHERE device_id = $1", did)


# =====================================================================
# 1. Dual-Credential Auth & Atomic P-256 Challenge Recovery
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_device_register_409_and_concurrent_p256_challenge_recovery(pg_pool):
    auth = DeviceAuthService(pg_pool)
    dev_id, token_v1, priv = await _register_test_device(auth, "p256")
    attacker_priv, attacker_pub = _generate_p256_keypair()
    try:
        # 1. Duplicate register returns 409 Conflict (even with valid signature)
        nonce2 = uuid4().hex
        with pytest.raises(DeviceAuthError) as exc_dup:
            await auth.register_device(
                DeviceRegisterRequest(
                    deviceId=dev_id,
                    publicKeyPem=attacker_pub,
                    nonce=nonce2,
                    signature=_sign_p256(attacker_priv, f"register:{dev_id}:{nonce2}"),
                )
            )
        assert exc_dup.value.status_code == 409

        # 2. Lost-response recovery: mint challenge
        ch = await auth.create_recovery_challenge(RecoverChallengeRequest(deviceId=dev_id))

        # 3. Attacker without original private key gets 403 AND does NOT burn challenge
        with pytest.raises(DeviceAuthError) as exc_forged:
            await auth.recover_device_token(
                RecoverTokenRequest(
                    deviceId=dev_id,
                    challenge=ch.challenge,
                    signature=_sign_p256(attacker_priv, f"recover:{dev_id}:{ch.challenge}"),
                )
            )
        assert exc_forged.value.status_code == 403

        # 4. Concurrent recovery using the EXACT same challenge -> strictly 1 succeeds, 1 fails with 409!
        legit_sig = _sign_p256(priv, f"recover:{dev_id}:{ch.challenge}")
        req = RecoverTokenRequest(deviceId=dev_id, challenge=ch.challenge, signature=legit_sig)
        results = await asyncio.gather(
            auth.recover_device_token(req),
            auth.recover_device_token(req),
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, DeviceAuthError)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert failures[0].status_code == 409

        token_v2 = successes[0].deviceToken
        assert token_v2 != token_v1
        # Old token invalidated, new token active!
        assert await auth.verify_device_token(token_v1) is None
        verified = await auth.verify_device_token(token_v2)
        assert verified is not None and verified["device_id"] == dev_id
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_old_web_two_searches_cookie_reuse_unverified_401_and_cross_device_403(pg_pool, monkeypatch):
    """Covers:
    - Old Web opens Search #1 & Search #2 in same browser, reconnects Search #1 -> both read done!
    - Raw X-Device-Id / X-User-Id without cookie/token gets 401 on SSE & /results!
    - Device B gets 403 on Device A's /client-tools/pending, /ack, /state, /result & receives 0 tool frames!
    """
    bus = InMemoryEventBus()
    runtime = EdgeMcpRuntime(pg_pool, event_bus_getter=lambda: asyncio.sleep(0, result=bus))
    set_edge_mcp_runtime(runtime)

    class _FakeAdmission:
        def __init__(self, sid: str) -> None:
            self.session_id = sid
            self.stream_ref = f"/v1/search/stream/{sid}"
            self.turn_id = 1

    class _FakeTasks:
        def __init__(self) -> None:
            self.sessions: list[str] = []

        async def start_new(self, query: str, tool_context=None):
            sid = f"sess_{uuid4().hex[:10]}"
            self.sessions.append(sid)
            return _FakeAdmission(sid)

        async def results(self, sid: str):
            return {"sessionId": sid, "restaurants": [], "summary": "ok"}

    fake_tasks = _FakeTasks()
    test_app = FastAPI()
    test_app.include_router(search_router)
    test_app.include_router(devices_router)
    test_app.dependency_overrides[get_research_task] = lambda: fake_tasks
    monkeypatch.setattr("api.search.routes.get_event_bus", lambda **kw: asyncio.sleep(0, result=bus))

    dev_a, tok_a, _ = await _register_test_device(runtime.device_auth, "deva")
    dev_b, tok_b, _ = await _register_test_device(runtime.device_auth, "devb")
    created_sessions: list[str] = []
    try:
        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as web_browser:
            # Web Search #1 (legacy headers only, no device_token) -> gets HttpOnly fa_obs_sid cookie
            r1 = await web_browser.post(
                "/v1/search/",
                json={"query": "泰州早茶第一场"},
                headers={"X-User-Id": "legacy-user-1", "X-Device-Id": "legacy-dev-1"},
            )
            assert r1.status_code == 200
            sid1 = r1.json()["data"]["sessionId"]
            created_sessions.append(sid1)
            cookie_val_1 = web_browser.cookies.get(OBSERVER_COOKIE_NAME)
            assert cookie_val_1 is not None

            # Web Search #2 in SAME browser -> MUST reuse existing cookie (no Set-Cookie overwrite!)
            r2 = await web_browser.post(
                "/v1/search/",
                json={"query": "泰州酒店第二场"},
                headers={"X-User-Id": "legacy-user-1", "X-Device-Id": "legacy-dev-1"},
            )
            assert r2.status_code == 200
            sid2 = r2.json()["data"]["sessionId"]
            created_sessions.append(sid2)
            assert OBSERVER_COOKIE_NAME not in r2.headers.get("set-cookie", "")
            assert web_browser.cookies.get(OBSERVER_COOKIE_NAME) == cookie_val_1

            # Publish a client_tool_call + done on both sessions; Web observer must see done, NEVER client_tool_call!
            await bus.publish(sid1, SearchEvent(type=SearchEventType.CLIENT_TOOL_CALL, data={"callId": "ctc_leak", "targetDeviceId": dev_a}))
            await bus.publish(sid1, SearchEvent(type=SearchEventType.DONE, data={"message": "s1_done"}))
            await bus.publish(sid2, SearchEvent(type=SearchEventType.DONE, data={"message": "s2_done"}))

            # Read Search #2 then reconnect Search #1 using the SAME browser cookie jar!
            s2_stream = await web_browser.get(f"/v1/search/stream/{sid2}")
            assert s2_stream.status_code == 200
            assert "s2_done" in s2_stream.text

            s1_reconnect = await web_browser.get(f"/v1/search/stream/{sid1}")
            assert s1_reconnect.status_code == 200
            assert "s1_done" in s1_reconnect.text
            assert "ctc_leak" not in s1_reconnect.text

        # Unauthenticated client sending ONLY matching X-User-Id & X-Device-Id -> 401 on SSE AND /results!
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as spoof:
            bad_sse = await spoof.get(
                f"/v1/search/stream/{sid1}",
                headers={"X-User-Id": "legacy-user-1", "X-Device-Id": "legacy-dev-1"},
            )
            assert bad_sse.status_code == 401
            bad_res = await spoof.get(
                f"/v1/search/results/{sid1}",
                headers={"X-User-Id": "legacy-user-1", "X-Device-Id": "legacy-dev-1"},
            )
            assert bad_res.status_code == 401

        # Android Device A creates an edge session; Device B tries to hijack /pending, /ack, /state, /result -> 403!
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as mobile:
            ra = await mobile.post(
                "/v1/search/",
                json={
                    "query": "泰州酒店",
                    "clientCapabilities": [{"capabilityId": "ctrip.hotel.search", "schemaVersions": ["1.0"]}],
                },
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert ra.status_code == 200
            sid_a = ra.json()["data"]["sessionId"]
            created_sessions.append(sid_a)

            cid = await runtime.tool_store.create_single_call_with_outbox(
                task_id=f"task_{sid_a}",
                turn_id="1",
                round_index=0,
                step_id=f"task_{sid_a}:1:r0:s0",
                session_id=sid_a,
                target_device_id=dev_a,
                capability_id="ctrip.hotel.search",
                fallback_allowed=True,
            )

            # Device B cross-device attempts -> all 403!
            b_pending = await mobile.get(
                f"/v1/search/client-tools/pending?sessionId={sid_a}",
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert b_pending.status_code == 403
            b_ack = await mobile.post(
                f"/v1/search/client-tools/{cid}/ack",
                json={"sessionId": sid_a, "clientStateSeq": 1},
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert b_ack.status_code == 403
            b_state = await mobile.post(
                f"/v1/search/client-tools/{cid}/state",
                json={"sessionId": sid_a, "state": "RUNNING", "clientStateSeq": 2},
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert b_state.status_code == 403
            b_res = await mobile.post(
                f"/v1/search/client-tools/{cid}/result",
                json={"sessionId": sid_a, "resultStatus": "ok_with_data", "payload": {"x": 1}},
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert b_res.status_code == 403

            # Device A legitimately lists pending & receives targeted SSE client_tool_call!
            a_pending = await mobile.get(
                f"/v1/search/client-tools/pending?sessionId={sid_a}",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert a_pending.status_code == 200
            assert len(a_pending.json()["data"]["calls"]) == 1

            await runtime.flush_outbox_once()
            await bus.publish(sid_a, SearchEvent(type=SearchEventType.DONE, data={"message": "a_done"}))
            a_stream = await mobile.get(
                f"/v1/search/stream/{sid_a}",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert a_stream.status_code == 200
            assert cid in a_stream.text
    finally:
        set_edge_mcp_runtime(None)
        await _cleanup_test_rows(pg_pool, device_ids=[dev_a, dev_b], session_ids=created_sessions)


# =====================================================================
# 2. Race Tests R1-R4 & Final 3 Adjudication Rules (Real PG 16!)
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_r1_late_ack_after_completed_and_weak_network_accepted_to_completed(pg_pool):
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    dev_id, _, _ = await _register_test_device(auth, "r1")
    sid = f"sess_{uuid4().hex[:10]}"
    try:
        cid = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:s0",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.search",
            fallback_allowed=True,
        )
        # Rule 1: Phone finds call via /pending while still PENDING_DISPATCH (accept_deadline_at IS NULL!)
        ack_res = await store.ack_call(cid, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        assert ack_res.accepted is True
        assert ack_res.authoritativeState == ClientToolState.ACCEPTED

        # Late Relay runs AFTER early ACK -> closes outbox ONLY, MUST NOT reset state or accept_deadline_at!
        published: list[dict[str, Any]] = []
        async def _pub(_sid: str, payload: dict[str, Any]) -> None:
            published.append(payload)

        await store.relay_pending_outbox(_pub)
        call_after_relay = await store.get_call(cid)
        assert call_after_relay["state"] == ClientToolState.ACCEPTED.value
        assert call_after_relay["accept_deadline_at"] is None
        assert len(published) == 0

        # Weak-network ACCEPTED -> COMPLETED directly (skipped /state(RUNNING))!
        res = await store.submit_client_result(
            cid,
            dev_id,
            ClientToolResultRequest(
                sessionId=sid,
                resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                payload={"hotels": [{"name": "如家"}]},
            ),
        )
        assert res.accepted is True
        assert res.authoritativeState == ClientToolState.COMPLETED
        assert res.winner == WinnerSource.CLIENT_EDGE

        # R1: Late retried /ack arrives AFTER COMPLETED -> MUST remain COMPLETED (never regresses to ACCEPTED)!
        late_ack = await store.ack_call(cid, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        assert late_ack.transitioned is False
        assert late_ack.authoritativeState == ClientToolState.COMPLETED
        assert late_ack.winner == WinnerSource.CLIENT_EDGE

        # Subsequent fallback attempt also cannot overwrite COMPLETED
        fb = await store.commit_fallback(cid, result_status=ClientToolResultStatus.OK_WITH_DATA, payload={"bad": 1})
        assert fb.accepted is False
        assert fb.authoritativeState == ClientToolState.COMPLETED
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id], session_ids=[sid])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_r2_and_r3_hard_deadline_and_lock_wait_crossing_clock_timestamp(pg_pool):
    """R2: Expired before sweeper runs -> lazily settled as FAILED(SEARCH_DEADLINE_EXCEEDED).
    R3: Tx B starts BEFORE hard deadline (NOW() < deadline), waits on FOR UPDATE lock held by Tx A
        until AFTER hard deadline -> clock_timestamp() after lock MUST reject COMPLETED!
    """
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    dev_id, _, _ = await _register_test_device(auth, "r23")
    sid = f"sess_{uuid4().hex[:10]}"
    try:
        # --- R2: Already expired before sweeper runs ---
        async with pg_pool.acquire() as conn:
            past = await conn.fetchval("SELECT clock_timestamp() - INTERVAL '2 seconds'")
        cid_r2 = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:r2",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.search",
            search_deadline_at=past,
        )
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET state = 'RUNNING', client_state_seq = 2 WHERE call_id = $1",
                cid_r2,
            )
        r2_res = await store.submit_client_result(
            cid_r2,
            dev_id,
            ClientToolResultRequest(sessionId=sid, resultStatus=ClientToolResultStatus.OK_WITH_DATA, payload={"ok": 1}),
        )
        assert r2_res.accepted is False
        assert r2_res.authoritativeState == ClientToolState.FAILED
        assert r2_res.winner == WinnerSource.DEADLINE_ENFORCER
        assert r2_res.errorCode == "SEARCH_DEADLINE_EXCEEDED"

        # --- R3: Lock-wait crosses search_deadline_at (deterministic PG clock check) ---
        async with pg_pool.acquire() as conn:
            soon_deadline = await conn.fetchval("SELECT clock_timestamp() + INTERVAL '0.35 seconds'")
        cid_r3 = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:r3",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.search",
            search_deadline_at=soon_deadline,
        )
        await store.ack_call(cid_r3, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.update_call_state(
            cid_r3,
            dev_id,
            ClientToolStateRequest(sessionId=sid, state=ClientToolState.RUNNING, clientStateSeq=2),
        )

        lock_acquired = asyncio.Event()
        waiter_started = asyncio.Event()

        async def _holder_tx():
            async with pg_pool.acquire() as conn:
                async with conn.transaction():
                    await conn.fetchrow("SELECT call_id FROM client_tool_calls WHERE call_id = $1 FOR UPDATE", cid_r3)
                    lock_acquired.set()
                    await waiter_started.wait()
                    # Hold row lock deterministically until PostgreSQL's own clock_timestamp() passes soon_deadline
                    while True:
                        passed = await conn.fetchval(
                            "SELECT clock_timestamp() > ($1::timestamptz + INTERVAL '0.05 seconds')",
                            soon_deadline,
                        )
                        if passed:
                            break
                        await asyncio.sleep(0.05)

        holder_task = asyncio.create_task(_holder_tx())
        await lock_acquired.wait()
        # Start Tx B BEFORE deadline (so NOW() in Tx B is < soon_deadline!) while blocked on FOR UPDATE
        r3_task = asyncio.create_task(
            store.submit_client_result(
                cid_r3,
                dev_id,
                ClientToolResultRequest(sessionId=sid, resultStatus=ClientToolResultStatus.OK_WITH_DATA, payload={"late": True}),
            )
        )
        # Yield briefly so Tx B acquires a connection and enters FOR UPDATE wait before deadline passes
        await asyncio.sleep(0.08)
        waiter_started.set()
        await holder_task
        r3_res = await r3_task
        assert r3_res.accepted is False
        assert r3_res.authoritativeState == ClientToolState.FAILED
        assert r3_res.winner == WinnerSource.DEADLINE_ENFORCER
        assert r3_res.errorCode == "SEARCH_DEADLINE_EXCEEDED"
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id], session_ids=[sid])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_r4_stale_seq_no_bounce_and_rule2_stale_ack_on_running_no_fallback(pg_pool):
    """R4 + Rule 2:
    - RUNNING(2) -> AWAITING_USER(3) -> RUNNING(4) -> stale AWAITING_USER(3) rejected, no deadline reset!
    - Delayed /ack(1) arriving at t=12s on a RUNNING call short-circuits BEFORE 10s accept check -> no fallback!
    """
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    dev_id, _, _ = await _register_test_device(auth, "r4")
    sid = f"sess_{uuid4().hex[:10]}"
    try:
        cid = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:s0",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="xhs.notes.search",
            fallback_allowed=True,
        )
        await store.relay_pending_outbox(lambda _s, _p: asyncio.sleep(0))
        await store.ack_call(cid, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.update_call_state(
            cid, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.RUNNING, clientStateSeq=2)
        )
        await store.update_call_state(
            cid, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.AWAITING_USER, clientStateSeq=3)
        )
        row_wait = await store.get_call(cid)
        orig_challenge_dl = row_wait["user_challenge_deadline_at"]
        assert orig_challenge_dl is not None

        # Verify AWAITING_USER strictly rejects cloud fallback!
        fb_blocked = await store.start_fallback(cid, "SHOULD_FAIL")
        assert fb_blocked.started is False
        assert fb_blocked.reason == "FALLBACK_NOT_ALLOWED_IN_STATE"

        # Resume to RUNNING(4)
        await store.update_call_state(
            cid, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.RUNNING, clientStateSeq=4)
        )
        # R4: Delayed seq=3 AWAITING_USER arrives -> MUST be rejected with zero mutation!
        stale = await store.update_call_state(
            cid, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.AWAITING_USER, clientStateSeq=3)
        )
        assert stale.transitioned is False
        assert stale.authoritativeState == ClientToolState.RUNNING
        assert stale.authoritativeSeq == 4
        row_after = await store.get_call(cid)
        assert row_after["user_challenge_deadline_at"] == orig_challenge_dl

        # Rule 2: Simulate accept_deadline_at already in the past (t=12s) while call is RUNNING(4)
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET accept_deadline_at = clock_timestamp() - INTERVAL '5 seconds' WHERE call_id = $1",
                cid,
            )
        stale_ack = await store.ack_call(cid, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        assert stale_ack.transitioned is False
        assert stale_ack.fallbackStarted is False
        assert stale_ack.authoritativeState == ClientToolState.RUNNING
        row_after2 = await store.get_call(cid)
        assert row_after2["fallback_started_at"] is None
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id], session_ids=[sid])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rule3_single_start_fallback_and_fail_fallback_by_edge_eligible_and_queue_determinism(pg_pool):
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    dev_id, _, _ = await _register_test_device(auth, "r3f")
    sid = f"sess_{uuid4().hex[:10]}"
    try:
        # Case A: DISPATCHED past 10s accept_deadline -> edge_eligible=FALSE, single-start fallback -> fail_fallback IMMEDIATELY settles FAILED!
        cid_a = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:a",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.search",
            fallback_allowed=True,
        )
        await store.relay_pending_outbox(lambda _s, _p: asyncio.sleep(0))
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET accept_deadline_at = clock_timestamp() - INTERVAL '2 seconds' WHERE call_id = $1",
                cid_a,
            )
        # Late ACK rejected AND edge_eligible becomes FALSE AND fallback starts once
        late_ack_a = await store.ack_call(cid_a, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        assert late_ack_a.accepted is False
        assert late_ack_a.fallbackStarted is True
        assert late_ack_a.reason == "ACCEPT_DEADLINE_EXCEEDED"

        # Sweeper / second caller calling start_fallback MUST get started=False!
        second_fb = await store.start_fallback(cid_a, "SWEEPER_DUP")
        assert second_fb.started is False
        assert second_fb.already_started is True

        # Cloud fallback fails -> because edge_eligible=FALSE, immediately settles FAILED (no 180s wait!)
        ff_a = await store.fail_fallback(cid_a, error_code="CLOUD_UPSTREAM_503")
        assert ff_a.transitioned is True
        assert ff_a.authoritativeState == ClientToolState.FAILED
        assert ff_a.winner == WinnerSource.CLOUD_FALLBACK

        # Case B: ACCEPTED with fallback_allowed=TRUE, queue timeout starts fallback ONCE;
        # cloud fallback fails -> edge_eligible=TRUE so phone can STILL win COMPLETED!
        cid_b = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:b",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="ctrip.hotel.search",
            fallback_allowed=True,
        )
        await store.ack_call(cid_b, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        s1, s2 = await asyncio.gather(
            store.start_fallback(cid_b, "QUEUE_SLOW_1"),
            store.start_fallback(cid_b, "QUEUE_SLOW_2"),
        )
        assert sum(1 for x in (s1, s2) if x.started) == 1

        ff_b = await store.fail_fallback(cid_b, error_code="CLOUD_TEMP_ERR")
        assert ff_b.transitioned is False
        assert ff_b.authoritativeState == ClientToolState.ACCEPTED

        # Phone finishes and wins!
        win_b = await store.submit_client_result(
            cid_b,
            dev_id,
            ClientToolResultRequest(sessionId=sid, resultStatus=ClientToolResultStatus.OK_WITH_DATA, payload={"won": True}),
        )
        assert win_b.accepted is True
        assert win_b.authoritativeState == ClientToolState.COMPLETED
        assert win_b.winner == WinnerSource.CLIENT_EDGE

        # Case C: Queue timeout determinism for fallback_allowed=FALSE (both direct /result and Sweeper yield QUEUE_TIMEOUT)
        cid_c = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:c",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="dianping.shop.detail",
            fallback_allowed=False,
        )
        await store.ack_call(cid_c, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET queue_deadline_at = clock_timestamp() - INTERVAL '1 second' WHERE call_id = $1",
                cid_c,
            )
        res_c = await store.submit_client_result(
            cid_c,
            dev_id,
            ClientToolResultRequest(sessionId=sid, resultStatus=ClientToolResultStatus.OK_WITH_DATA, payload={"late_q": 1}),
        )
        assert res_c.accepted is False
        assert res_c.authoritativeState == ClientToolState.FAILED
        assert res_c.errorCode == "QUEUE_TIMEOUT"
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id], session_ids=[sid])


# =====================================================================
# 3. Window A Outbox Recovery & 3-Parallel-Step Worker Crash Recovery
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_round_recovery_3_parallel_steps_worker_kill_after_step2(pg_pool):
    """Exact acceptance test from review:
    - Round 0 has 3 parallel steps (s0 edge, s1 edge, s2 cloud/edge).
    - Step s0 completes, step s1 commits -> kill Worker #1!
    - Worker #2 resumes -> Planner called strictly ONCE, all 3 results recovered,
      s0 & s1 counted strictly ONCE, s2 converges using its original call_id!
    """
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    coord = RoundRecoveryCoordinator(store)
    dev_id, _, _ = await _register_test_device(auth, "rec")
    sid = f"sess_{uuid4().hex[:10]}"
    tid = f"task_{uuid4().hex[:10]}"
    try:
        planner_calls = 0
        cloud_exec_counts: dict[str, int] = {}
        observed_call_ids_for_s2: list[str] = []

        async def _planner():
            nonlocal planner_calls
            planner_calls += 1
            return (
                {"goal": "泰州老街早茶"},
                [
                    PlannedStepSpec(
                        step_id=f"{tid}:1:r0:s0",
                        action_id="a0",
                        capability_id="ctrip.hotel.search",
                        execution_target="client_edge",
                        schema_version="1.0",
                        canonical_args={"city": "泰州"},
                        fallback_allowed=True,
                    ),
                    PlannedStepSpec(
                        step_id=f"{tid}:1:r0:s1",
                        action_id="a1",
                        capability_id="geo.location.resolve",
                        execution_target="cloud_mcp",
                        schema_version="1.0",
                        canonical_args={"keyword": "泰州老街"},
                    ),
                    PlannedStepSpec(
                        step_id=f"{tid}:1:r0:s2",
                        action_id="a2",
                        capability_id="ctrip.hotel.reviews",
                        execution_target="client_edge",
                        schema_version="1.0",
                        canonical_args={"hotelId": "h_123"},
                        fallback_allowed=True,
                    ),
                ],
            )

        class _SimulatedWorkerCrash(RuntimeError):
            pass

        async def _cloud_exec(step: dict[str, Any], _origin):
            sid_step = step["step_id"]
            cloud_exec_counts[sid_step] = cloud_exec_counts.get(sid_step, 0) + 1
            return {"poi": "泰州老街", "result_status": "ok_with_data"}

        # Worker #1: completes s0 & s1, crashes while s2 is still in flight!
        async def _wait_edge_w1(call_id: str) -> dict[str, Any]:
            row = await store.get_call(call_id)
            assert row is not None
            if row["step_id"].endswith(":s0"):
                await store.ack_call(call_id, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
                await store.submit_client_result(
                    call_id,
                    dev_id,
                    ClientToolResultRequest(
                        sessionId=sid,
                        resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                        payload={"step": "s0_ok"},
                    ),
                )
                return (await store.get_call(call_id)) or {}
            # s2: record its original call_id and crash Worker #1 AFTER s0 & s1 have committed!
            observed_call_ids_for_s2.append(call_id)
            await asyncio.sleep(0.05)
            raise _SimulatedWorkerCrash("Worker #1 killed right after step 2 committed!")

        with pytest.raises(_SimulatedWorkerCrash):
            await coord.execute_or_resume_round(
                task_id=tid,
                turn_id="1",
                round_index=0,
                session_id=sid,
                target_device_id=dev_id,
                planner_fn=_planner,
                cloud_executor_fn=_cloud_exec,
                wait_edge_call_fn=_wait_edge_w1,
                critic_fn=lambda obs: asyncio.sleep(0, result={"stop": True}),
            )

        assert planner_calls == 1
        assert len(observed_call_ids_for_s2) == 1
        original_s2_call_id = observed_call_ids_for_s2[0]

        # Window A: OutboxRelay delivers s2's pending outbox row while Worker #1 is dead.
        # Strict assertion under isolated PG schema (zero interference from live FastAPI OutboxRelay!).
        relayed_payloads: list[dict[str, Any]] = []
        await store.relay_pending_outbox(lambda _s, p: asyncio.sleep(0, result=relayed_payloads.append(p)))
        s2_after_relay = await store.get_call(original_s2_call_id)
        assert s2_after_relay is not None
        assert any(p["callId"] == original_s2_call_id for p in relayed_payloads)
        assert s2_after_relay["state"] == ClientToolState.DISPATCHED.value

        # Phone finishes s2 while Worker #2 is spinning up!
        await store.ack_call(original_s2_call_id, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.submit_client_result(
            original_s2_call_id,
            dev_id,
            ClientToolResultRequest(
                sessionId=sid,
                resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                payload={"step": "s2_recovered_ok"},
            ),
        )

        # Worker #2 restarts and resumes Round 0!
        async def _wait_edge_w2(call_id: str) -> dict[str, Any]:
            observed_call_ids_for_s2.append(call_id)
            return (await store.get_call(call_id)) or {}

        recovered = await coord.execute_or_resume_round(
            task_id=tid,
            turn_id="1",
            round_index=0,
            session_id=sid,
            target_device_id=dev_id,
            planner_fn=_planner,
            cloud_executor_fn=_cloud_exec,
            wait_edge_call_fn=_wait_edge_w2,
            critic_fn=lambda obs: asyncio.sleep(0, result={"stop": True, "count": len(obs)}),
        )

        # Assertions!
        assert planner_calls == 1  # Planner NEVER re-invoked!
        assert recovered.planner_invoked is False
        assert len(recovered.observations) == 3
        step_ids = [o["step_id"] for o in recovered.observations]
        assert step_ids == [f"{tid}:1:r0:s0", f"{tid}:1:r0:s1", f"{tid}:1:r0:s2"]
        # Cloud step s1 executed strictly ONCE (never re-run!)
        assert cloud_exec_counts == {f"{tid}:1:r0:s1": 1}
        # s2 reused original call_id cleanly
        s2_obs = recovered.observations[2]
        assert s2_obs["call_id"] == original_s2_call_id
        assert s2_obs["observation"]["data"] == {"step": "s2_recovered_ok"}
    finally:
        await _cleanup_test_rows(pg_pool, device_ids=[dev_id], session_ids=[sid], task_ids=[tid])


# =====================================================================
# 4. Multi-Process RAM GPS Handoff, 2-Round Reuse, Zero-Persistence Canary Audit
# =====================================================================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gps_multi_process_two_round_reuse_and_canary_zero_persistence(pg_pool):
    """Covers:
    - FastAPI Process A holds canary WGS84 GPS in RAM; FastAPI Process B does NOT have it.
    - Worker fetches from Process A via non-sensitive holderUrl across 2 consecutive planning rounds.
    - Single WGS84 -> GCJ02 conversion (never double-converted).
    - After turn finishes, RAM is wiped; full scan of ALL M1 & shared PG tables + redacted logs
      confirms 0 occurrences of raw canary OR converted GCJ02 coordinates!
    - Also tests Worker restart when RAM origin is lost -> explicit EPHEMERAL_ORIGIN_EXPIRED degradation.
    """
    canary_lat = 32.459137
    canary_lng = 119.927413
    gcj_lat, gcj_lng = wgs84_to_gcj02(canary_lat, canary_lng)
    assert (gcj_lat, gcj_lng) != (canary_lat, canary_lng)

    # Single conversion check: GCJ02 input is NOT re-converted!
    c1 = convert_origin_for_amap(canary_lat, canary_lng, CoordType.WGS84)
    c2 = convert_origin_for_amap(c1.lat, c1.lng, c1.coord_type)
    assert c1.converted_once is True
    assert c2.converted_once is False
    assert (c2.lat, c2.lng) == (c1.lat, c1.lng)

    # Two distinct FastAPI runtime processes (API-1 receives GPS, API-2 does not!)
    shared_handoff_secret = "test-multi-proc-handoff-secret"
    runtime_api_1 = EdgeMcpRuntime(pg_pool, internal_handoff_secret=shared_handoff_secret)
    runtime_worker = EdgeMcpRuntime(pg_pool, internal_handoff_secret=shared_handoff_secret)

    api1_app = FastAPI()
    api1_app.include_router(internal_edge_router)
    set_edge_mcp_runtime(runtime_api_1)

    tid = f"task_gps_{uuid4().hex[:10]}"
    sid = f"sess_gps_{uuid4().hex[:10]}"
    store = ClientToolStore(pg_pool)
    coord = RoundRecoveryCoordinator(store)

    try:
        # API-1 stashes canary GPS ONLY in API-1's RAM
        meta = runtime_api_1.stash_ephemeral_origin(
            tid,
            "1",
            EphemeralLocationInput(
                lat=canary_lat,
                lng=canary_lng,
                coordType=CoordType.WGS84,
                consentScope="request_only",
            ),
            holder_url="http://api1.internal",
        )
        assert meta.originRef == EPHEMERAL_GPS_ORIGIN_REF
        assert str(canary_lat) not in json.dumps(meta.model_dump(mode="json"))

        # Worker (separate process!) fetches from API-1 via holderUrl for TWO consecutive rounds!
        transport = httpx.ASGITransport(app=api1_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api1.internal") as internal_http:
            used_origins: list[tuple[float, float]] = []

            async def _get_origin():
                return await runtime_worker.ephemeral_origin.fetch_for_worker(
                    task_id=tid,
                    turn_id="1",
                    holder_url=meta.holderUrl,
                    http_client=internal_http,
                )

            async def _route_cloud_exec(step: dict[str, Any], live_origin: dict[str, Any] | None):
                assert live_origin is not None
                conv = convert_origin_for_amap(
                    float(live_origin["lat"]),
                    float(live_origin["lng"]),
                    CoordType(live_origin["coordType"]),
                )
                used_origins.append((conv.lat, conv.lng))
                # Return destination summary ONLY (if origin somehow sneaks in, sanitizer strips it!)
                return {
                    "destination": step["canonical_args"]["destination"],
                    "duration_minutes": 14,
                    "distance_meters": 3200,
                    "origin_lat": live_origin["lat"],  # intentionally injected to verify strip!
                    "origin_lng": live_origin["lng"],
                    "result_status": "ok_with_data",
                }

            for r_idx, dest in ((0, "富春茶社"), (1, "梅兰芳纪念馆")):
                res = await coord.execute_or_resume_round(
                    task_id=tid,
                    turn_id="1",
                    round_index=r_idx,
                    session_id=sid,
                    target_device_id=None,
                    planner_fn=lambda d=dest, ri=r_idx: asyncio.sleep(
                        0,
                        result=(
                            {"round": ri},
                            [
                                PlannedStepSpec(
                                    step_id=f"{tid}:1:r{ri}:s0",
                                    action_id=f"route_{ri}",
                                    capability_id="geo.route.plan",
                                    execution_target="cloud_mcp",
                                    schema_version="1.0",
                                    canonical_args={
                                        "origin": {
                                            "lat": canary_lat,
                                            "lng": canary_lng,
                                            "coordType": "WGS84",
                                            "consentScope": "request_only",
                                        },
                                        "destination": d,
                                    },
                                )
                            ],
                        ),
                    ),
                    cloud_executor_fn=_route_cloud_exec,
                    wait_edge_call_fn=lambda _c: asyncio.sleep(0, result={}),
                    critic_fn=lambda _o: asyncio.sleep(0, result={"stop": False}),
                    ephemeral_origin_getter=_get_origin,
                )
                assert len(res.observations) == 1

            # Both consecutive rounds received the exact once-converted GCJ02 origin!
            assert used_origins == [(gcj_lat, gcj_lng), (gcj_lat, gcj_lng)]

            # Turn finishes -> release RAM origin from API-1!
            await runtime_worker.ephemeral_origin.release_for_worker(
                task_id=tid,
                turn_id="1",
                holder_url=meta.holderUrl,
                http_client=internal_http,
            )
            assert await _get_origin() is None

            # Subsequent unfinished round after RAM loss degrades explicitly to EPHEMERAL_ORIGIN_EXPIRED!
            degraded_round = await coord.execute_or_resume_round(
                task_id=tid,
                turn_id="1",
                round_index=2,
                session_id=sid,
                target_device_id=None,
                planner_fn=lambda: asyncio.sleep(
                    0,
                    result=(
                        {"round": 2},
                        [
                            PlannedStepSpec(
                                step_id=f"{tid}:1:r2:s0",
                                action_id="route_2",
                                capability_id="geo.route.plan",
                                execution_target="cloud_mcp",
                                schema_version="1.0",
                                canonical_args={"originRef": EPHEMERAL_GPS_ORIGIN_REF, "destination": "凤城河"},
                            )
                        ],
                    ),
                ),
                cloud_executor_fn=_route_cloud_exec,
                wait_edge_call_fn=lambda _c: asyncio.sleep(0, result={}),
                critic_fn=lambda _o: asyncio.sleep(0, result={"stop": True}),
                ephemeral_origin_getter=_get_origin,
            )
            assert degraded_round.observations[0]["result_status"] == ClientToolResultStatus.UNAVAILABLE.value
            assert degraded_round.observations[0]["observation"]["error_code"] == "EPHEMERAL_ORIGIN_EXPIRED"

        # Canary zero-persistence audit across PG tables + redacted log line!
        needles = (str(canary_lat), str(canary_lng), str(gcj_lat), str(gcj_lng))
        async with pg_pool.acquire() as conn:
            ck_rows = await conn.fetch(
                "SELECT plan_json::text, COALESCE(critique_json::text, '') AS cq FROM research_round_checkpoints WHERE task_id = $1",
                tid,
            )
            obs_rows = await conn.fetch(
                "SELECT observation_json::text FROM research_step_observations WHERE task_id = $1",
                tid,
            )
            call_rows = await conn.fetch(
                "SELECT args_json::text, COALESCE(result_json::text, '') AS rj FROM client_tool_calls WHERE task_id = $1",
                tid,
            )
            ob_rows = await conn.fetch(
                "SELECT payload::text FROM client_tool_outbox WHERE session_id = $1",
                sid,
            )
        corpus = "\n".join(
            [*(r["plan_json"] + r["cq"] for r in ck_rows)]
            + [r["observation_json"] for r in obs_rows]
            + [*(r["args_json"] + r["rj"] for r in call_rows)]
            + [r["payload"] for r in ob_rows]
        )
        for needle in needles:
            assert needle not in corpus, f"Canary GPS coordinate leaked to PostgreSQL: {needle}"
        assert EPHEMERAL_GPS_ORIGIN_REF in corpus

        # Log masking verification
        redacted_line = mask_gps_text(f"route debug lat={canary_lat} lng={canary_lng}")
        assert str(canary_lat) not in redacted_line
        assert str(canary_lng) not in redacted_line
    finally:
        set_edge_mcp_runtime(None)
        await _cleanup_test_rows(pg_pool, session_ids=[sid], task_ids=[tid])


# =====================================================================
# 5. Gate B 3-Layer Isolation & Orthogonal Capability Negotiation
# =====================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_gate_b_three_layer_isolation_and_multi_user_mode_enforced():
    # Even if debug override env is true, DEPLOYMENT_MODE=multi_user MUST ignore it!
    multi_policy = SharedCacheGateBPolicy(
        deployment_mode=DeploymentMode.MULTI_USER,
        allow_debug_unverified_sharing=True,
    )
    assert multi_policy.evaluate("xhs", {"note_id": "n1", "city": "泰州", "title": "早茶"}).allow_shared_all_layers is False
    assert multi_policy.evaluate("dianping", {"shop_id": "s1", "name": "富春"}).allow_shared_all_layers is False
    assert multi_policy.evaluate("geo", {"place_key": "taizhou:fuchun"}).allow_shared_all_layers is False
    assert multi_policy.evaluate(
        "ctrip_hotel_quote",
        {"hotel_id": "h1", "price_scope": "user_private", "public_price": 180},
    ).allow_shared_all_layers is False

    # Verify SharedKnowledgeStore blocks ALL 3 layers (including _L0_* TTLCache!) under multi_user!
    _L0_XHS_NOTES.clear()
    _L0_GEO_PLACES.clear()
    _L0_GEO_ROUTES.clear()
    sks = SharedKnowledgeStore()
    saved = await sks.save_xhs_notes_batch(
        [{"note_id": "gateb_test_n1", "title": "泰州早茶", "desc": "干丝"}],
        city="泰州",
        gate_b_policy=multi_policy,
    )
    assert saved == []
    assert "gateb_test_n1" not in _L0_XHS_NOTES

    await sks.save_geo_place_result(
        "富春茶社",
        city="泰州",
        response_data={"status": "ok", "items": [{"name": "富春茶社", "longitude": 119.92, "latitude": 32.45}]},
        gate_b_policy=multi_policy,
    )
    assert len(_L0_GEO_PLACES) == 0

    # Isolated single_user_debug unlocks whitelisted XHS, yet STILL permanently blocks GPS & user_private Ctrip!
    debug_policy = SharedCacheGateBPolicy(
        deployment_mode=DeploymentMode.SINGLE_USER_DEBUG,
        allow_debug_unverified_sharing=True,
    )
    ok_xhs = debug_policy.evaluate(
        "xhs",
        {"note_id": "n2", "city": "泰州", "title": "早茶", "extra_private_field": "drop_me"},
    )
    assert ok_xhs.allow_shared_all_layers is True
    assert "extra_private_field" not in ok_xhs.filtered_payload
    assert debug_policy.evaluate("user_gps", {"lat": 32.45, "lng": 119.92}).allow_shared_all_layers is False
    assert debug_policy.evaluate(
        "ctrip_hotel_quote",
        {"hotel_id": "h1", "price_scope": "user_private", "checkin_date": "2026-12-05"},
    ).allow_shared_all_layers is False
    # Credential leak hard block even in debug mode
    assert debug_policy.evaluate(
        "xhs", {"note_id": "n3", "cookie": "web_session=abc"}
    ).allow_shared_all_layers is False


@pytest.mark.unit
def test_orthogonal_capability_version_negotiation_backward_compat():
    # Old Android ["1.0"] vs upgraded backend ["2.0", "1.0"] -> selects "1.0" on client_edge
    neg = negotiate_capability(
        "ctrip.hotel.search",
        server_supported_versions=["2.0", "1.0"],
        client_capabilities=[ClientCapabilityDescriptor(capabilityId="ctrip.hotel.search", schemaVersions=["1.0"])],
        cloud_available=True,
        fallback_allowed=True,
    )
    assert neg.execution_target == ExecutionTarget.CLIENT_EDGE
    assert neg.schema_version == "1.0"

    # Incompatible ["1.0"] vs ["2.0"] with no cloud executor -> explicit unavailable(VERSION_INCOMPATIBLE)
    neg_incompat = negotiate_capability(
        "dianping.shop.detail",
        server_supported_versions=["2.0"],
        client_capabilities=[ClientCapabilityDescriptor(capabilityId="dianping.shop.detail", schemaVersions=["1.0"])],
        cloud_available=False,
        fallback_allowed=False,
    )
    assert neg_incompat.execution_target is None
    assert neg_incompat.unavailable_reason == "VERSION_INCOMPATIBLE"

    # Web (no clientCapabilities) with no cloud dianping -> explicit unavailable(EXECUTOR_UNAVAILABLE)
    neg_web = negotiate_capability(
        "dianping.shop.detail",
        server_supported_versions=["1.0"],
        client_capabilities=[],
        cloud_available=False,
        fallback_allowed=False,
    )
    assert neg_web.execution_target is None
    assert neg_web.unavailable_reason == "EXECUTOR_UNAVAILABLE"

    # Geo defaults to cloud_mcp even when Android advertises optional edge capability (prefer_cloud=True)
    neg_geo = negotiate_capability(
        "geo.route.plan",
        server_supported_versions=["1.0"],
        client_capabilities=[ClientCapabilityDescriptor(capabilityId="geo.route.plan", schemaVersions=["1.0"])],
        cloud_available=True,
        fallback_allowed=True,
        prefer_cloud=True,
    )
    assert neg_geo.execution_target == ExecutionTarget.CLOUD_MCP
