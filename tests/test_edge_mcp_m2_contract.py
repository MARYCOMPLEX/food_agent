"""M2 Interactive WebView Challenge, Cancel-No-Fallback, Zero-Cookie & Static Bridge Audit Tests."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from dotenv import load_dotenv

from food_agent.contracts import (
    ClientToolAckRequest,
    ClientToolResultRequest,
    ClientToolResultStatus,
    ClientToolState,
    ClientToolStateRequest,
    DeviceRegisterRequest,
    WinnerSource,
)
from food_agent.services.edge_mcp import (
    ClientToolAuthError,
    ClientToolStore,
    DeviceAuthService,
)

from tests.edge_pg_isolation import isolated_edge_pg_pool


@pytest_asyncio.fixture
async def pg_pool(monkeypatch):
    monkeypatch.setenv("FOOD_AGENT_SESSION_HMAC_SECRET", "test-m2-session-hmac-secret")
    monkeypatch.setenv("FOOD_AGENT_INTERNAL_HANDOFF_SECRET", "test-m2-internal-handoff-secret")
    async with isolated_edge_pg_pool(min_size=1, max_size=5) as pool:
        yield pool


async def _register_dev(auth: DeviceAuthService) -> str:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    dev_id = f"m2dev_{uuid4().hex[:10]}"
    nonce = uuid4().hex
    sig = base64.b64encode(
        priv.sign(f"register:{dev_id}:{nonce}".encode(), ec.ECDSA(hashes.SHA256()))
    ).decode()
    await auth.register_device(
        DeviceRegisterRequest(deviceId=dev_id, publicKeyPem=pub_pem, nonce=nonce, signature=sig)
    )
    return dev_id


@pytest.mark.unit
def test_android_main_sources_have_zero_javascript_interface_annotations():
    """Frozen v2.3 §2.5 static audit: ZERO @JavascriptInterface or addJavascriptInterface in Android code."""
    import re

    android_src = Path(__file__).parents[1] / "android-app" / "app" / "src" / "main"
    assert android_src.exists()
    block_comment_re = re.compile(r"/\*.*?\*/", re.DOTALL)
    line_comment_re = re.compile(r"//.*$", re.MULTILINE)
    offenders: list[str] = []
    for kt_file in android_src.rglob("*.kt"):
        raw = kt_file.read_text(encoding="utf-8")
        code_only = line_comment_re.sub("", block_comment_re.sub("", raw))
        if "@JavascriptInterface" in code_only or "addJavascriptInterface(" in code_only:
            offenders.append(str(kt_file))
    assert offenders == [], f"Forbidden @JavascriptInterface found in: {offenders}"

    # Also verify WebViewCompat.addWebMessageListener + isMainFrame guard + permanent mount + clean security manifest!
    engine_file = android_src / "java" / "com" / "foodagent" / "app" / "core" / "edge" / "IsolatedWebViewEngine.kt"
    guard_file = android_src / "java" / "com" / "foodagent" / "app" / "core" / "edge" / "WebMessageOriginGuard.kt"
    manifest_file = android_src / "AndroidManifest.xml"
    engine_text = engine_file.read_text(encoding="utf-8")
    assert "WebViewCompat.addWebMessageListener" in engine_text
    assert "WebViewCompat.removeWebMessageListener" in engine_text
    # P1 #7: removeWebMessageListener must ONLY happen during destroyAll(), NEVER mid-navigation!
    assert engine_text.count("WebViewCompat.removeWebMessageListener") == 1
    assert "fun destroyAll()" in engine_text
    assert "detachBridgeOnMain" not in engine_text
    # P2 #18: No hardcoded Pixel 6 UA spoofing in executable code
    engine_code_only = line_comment_re.sub("", block_comment_re.sub("", engine_text))
    assert "Pixel 6" not in engine_code_only
    assert "if (!isMainFrame)" in guard_file.read_text(encoding="utf-8")
    # P2 #13: Cleartext restricted to network_security_config and allowBackup=false
    manifest_text = manifest_file.read_text(encoding="utf-8")
    assert 'android:allowBackup="false"' in manifest_text
    assert 'android:usesCleartextTraffic="true"' not in manifest_text
    assert 'android:networkSecurityConfig="@xml/network_security_config"' in manifest_text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_m2_challenge_resume_user_cancel_no_fallback_and_cookie_rejection(pg_pool):
    auth = DeviceAuthService(pg_pool)
    store = ClientToolStore(pg_pool)
    dev_id = await _register_dev(auth)
    sid = f"sess_m2_{uuid4().hex[:8]}"
    try:
        # 1. Dianping slider challenge -> AWAITING_USER(3) -> user solves -> RUNNING(4) -> COMPLETED!
        cid_ok = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:dp_ok",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="dianping.shop.detail",
            fallback_allowed=False,
        )
        await store.ack_call(cid_ok, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.update_call_state(
            cid_ok, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.RUNNING, clientStateSeq=2)
        )
        aw = await store.update_call_state(
            cid_ok, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.AWAITING_USER, clientStateSeq=3)
        )
        assert aw.authoritativeState == ClientToolState.AWAITING_USER

        # Server defense-in-depth rejects any leaked dper/web_session cookie with 400!
        with pytest.raises(ClientToolAuthError) as exc_cookie:
            await store.submit_client_result(
                cid_ok,
                dev_id,
                ClientToolResultRequest(
                    sessionId=sid,
                    resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                    payload={"name": "古月楼", "dper": "stolen_cookie"},
                ),
            )
        assert exc_cookie.value.status_code == 400
        assert exc_cookie.value.code == "FORBIDDEN_CREDENTIAL_IN_PAYLOAD"

        resumed = await store.update_call_state(
            cid_ok, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.RUNNING, clientStateSeq=4)
        )
        assert resumed.authoritativeState == ClientToolState.RUNNING
        done = await store.submit_client_result(
            cid_ok,
            dev_id,
            ClientToolResultRequest(
                sessionId=sid,
                resultStatus=ClientToolResultStatus.OK_WITH_DATA,
                payload={"name": "古月楼早茶", "public_rating": 4.7},
            ),
        )
        assert done.accepted is True
        assert done.authoritativeState == ClientToolState.COMPLETED
        assert done.winner == WinnerSource.CLIENT_EDGE

        # 2. XHS user explicit Cancel -> CANCELLED, cloud fallback strictly blocked!
        cid_cancel = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:xhs_cancel",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="xhs.notes.search",
            fallback_allowed=True,  # even if true, USER_CANCELLED MUST NEVER fall back!
        )
        await store.ack_call(cid_cancel, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.update_call_state(
            cid_cancel, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.AWAITING_USER, clientStateSeq=2)
        )
        cancel_res = await store.submit_client_result(
            cid_cancel,
            dev_id,
            ClientToolResultRequest(
                sessionId=sid,
                resultStatus=ClientToolResultStatus.CANCELLED,
                errorCode="USER_CANCELLED",
            ),
        )
        assert cancel_res.accepted is True
        assert cancel_res.authoritativeState == ClientToolState.CANCELLED
        fb = await store.start_fallback(cid_cancel, "MUST_BE_BLOCKED")
        assert fb.started is False
        assert fb.authoritative_state == ClientToolState.CANCELLED

        # 3. AWAITING_USER 75s timeout -> sweeper settles USER_CHALLENGE_TIMEOUT with zero cloud fallback!
        cid_to = await store.create_single_call_with_outbox(
            task_id=f"t_{sid}",
            turn_id="1",
            round_index=0,
            step_id=f"t_{sid}:1:r0:xhs_to",
            session_id=sid,
            target_device_id=dev_id,
            capability_id="xhs.notes.search",
            fallback_allowed=False,
        )
        await store.ack_call(cid_to, dev_id, ClientToolAckRequest(sessionId=sid, clientStateSeq=1))
        await store.update_call_state(
            cid_to, dev_id, ClientToolStateRequest(sessionId=sid, state=ClientToolState.AWAITING_USER, clientStateSeq=2)
        )
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "UPDATE client_tool_calls SET user_challenge_deadline_at = clock_timestamp() - INTERVAL '1 second' WHERE call_id = $1",
                cid_to,
            )
        swept = await store.sweep_expired_calls()
        assert cid_to in swept["settled_failed"]
        assert cid_to not in swept["started_fallbacks"]
        row_to = await store.get_call(cid_to)
        assert row_to["state"] == ClientToolState.FAILED.value
        assert row_to["error_code"] == "USER_CHALLENGE_TIMEOUT"
    finally:
        async with pg_pool.acquire() as conn:
            await conn.execute("DELETE FROM client_tool_outbox WHERE session_id = $1", sid)
            await conn.execute("DELETE FROM client_tool_calls WHERE session_id = $1", sid)
            await conn.execute("DELETE FROM device_sessions WHERE device_id = $1", dev_id)
