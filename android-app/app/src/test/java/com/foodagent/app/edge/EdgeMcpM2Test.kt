package com.foodagent.app.edge

import com.foodagent.app.core.edge.CallLedgerStore
import com.foodagent.app.core.edge.EdgeToolTransport
import com.foodagent.app.core.edge.IncomingClientToolCall
import com.foodagent.app.core.edge.LocalCallLedgerState
import com.foodagent.app.core.edge.OnDeviceDianpingRunner
import com.foodagent.app.core.edge.OnDeviceToolRouter
import com.foodagent.app.core.edge.OnDeviceXhsRunner
import com.foodagent.app.core.edge.PlatformGentleRateLimiter
import com.foodagent.app.core.edge.ServerAdjudicationResponse
import com.foodagent.app.core.edge.WebMessageGuardDecision
import com.foodagent.app.core.edge.WebMessageOriginGuard
import com.foodagent.app.core.edge.WebViewExtractionDriver
import com.foodagent.app.core.edge.WebViewExtractionResult
import kotlinx.coroutines.delay
import kotlinx.coroutines.test.runTest
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class EdgeMcpM2Test {

    @Test
    fun sameOriginSubframeBusinessMessage_isStrictlyRejected_whileMainFrameAccepted() {
        val xhsGuard = WebMessageOriginGuard.forPlatform("xhs")
        val validMsg = JSONObject().put("type", "extraction_result").put("notes", JSONArray()).toString()

        // 1. Exact v2.3 §2.5 acceptance criterion B: same-origin child <iframe> MUST be rejected!
        val subframeDecision = xhsGuard.evaluateMessage(
            sourceOrigin = "https://www.xiaohongshu.com",
            isMainFrame = false,
            rawMessage = validMsg
        )
        assertTrue(subframeDecision is WebMessageGuardDecision.Rejected)
        assertEquals("SUBFRAME_MESSAGE_REJECTED", (subframeDecision as WebMessageGuardDecision.Rejected).reason)
        assertEquals(1, xhsGuard.rejectedSubframeCount)
        assertEquals(0, xhsGuard.acceptedMainFrameCount)

        // 2. Cross-origin verification/login domain on main frame MUST be rejected!
        val crossOriginDecision = xhsGuard.evaluateMessage(
            sourceOrigin = "https://verify.meituan.com",
            isMainFrame = true,
            rawMessage = validMsg
        )
        assertTrue(crossOriginDecision is WebMessageGuardDecision.Rejected)
        assertEquals(1, xhsGuard.rejectedOriginCount)

        // 3. Exact allowlisted business origin on top-level main frame is ACCEPTED!
        val mainFrameDecision = xhsGuard.evaluateMessage(
            sourceOrigin = "https://www.xiaohongshu.com",
            isMainFrame = true,
            rawMessage = validMsg
        )
        assertTrue(mainFrameDecision is WebMessageGuardDecision.Accepted)
        assertEquals(1, xhsGuard.acceptedMainFrameCount)

        // 4. Even on allowlisted main frame, payload containing `web_session` / `dper` / `cookie` is REJECTED!
        val leakyMsg = JSONObject().put("type", "extraction_result").put("web_session", "secret_xhs_cookie").toString()
        val leakDecision = xhsGuard.evaluateMessage(
            sourceOrigin = "https://www.xiaohongshu.com",
            isMainFrame = true,
            rawMessage = leakyMsg
        )
        assertTrue(leakDecision is WebMessageGuardDecision.Rejected)
        assertEquals(1, xhsGuard.rejectedCredentialLeakCount)
    }

    @Test
    fun bridgeDomainIsolation_suspendsOnChallengeDomainAndReattachesOnBusinessReturn() {
        val dpGuard = WebMessageOriginGuard.forPlatform("dianping")
        assertTrue(dpGuard.shouldSuspendBridgeForUrl("https://verify.meituan.com/v2/web/general_page"))
        assertTrue(dpGuard.shouldSuspendBridgeForUrl("https://passport.meituan.com/account/unitivelogin"))
        assertTrue(WebMessageOriginGuard.isChallengeUrl("dianping", "https://verify.meituan.com/v2/web/general_page"))

        // Returning to allowlisted business domain re-enables main-frame bridge
        assertFalse(dpGuard.shouldSuspendBridgeForUrl("https://m.dianping.com/shop/123456"))
        assertFalse(dpGuard.shouldSuspendBridgeForUrl("https://www.dianping.com/shop/123456"))
        assertFalse(WebMessageOriginGuard.isChallengeUrl("dianping", "https://m.dianping.com/shop/123456"))
    }

    @Test
    fun interactiveChallengeResume_advancesMonotonicSeqAndWhitelistsDianpingProfile() = runTest {
        val ledgerFile = File.createTempFile("edge_m2_dp_", ".json").apply { delete() }
        try {
            val stateTimeline = mutableListOf<Triple<String, Long, Boolean>>()
            var submittedStatus: String? = null
            var submittedPayload: JSONObject? = null
            var driverExecCount = 0

            val fakeDriver = object : WebViewExtractionDriver {
                override suspend fun extract(
                    callId: String,
                    platform: String,
                    targetUrl: String,
                    extractScriptJs: String,
                    onAwaitingUser: suspend (String) -> Unit,
                    onResumedRunning: suspend () -> Unit
                ): WebViewExtractionResult {
                    driverExecCount += 1
                    assertTrue(extractScriptJs.contains(callId))
                    // Simulate Meituan slider challenge -> user solves -> resumes in-place!
                    onAwaitingUser("大众点评滑块验证")
                    onResumedRunning()
                    return WebViewExtractionResult.Success(
                        JSONObject().apply {
                            put("shop_id", "dp_9981")
                            put("name", "古月楼早茶")
                            put("address", "泰州市海陵区老街 18 号")
                            put("opening_hours", "06:30-13:30")
                            put("public_rating", 4.7)
                            put("avg_price", "¥52")
                            // Private/non-whitelisted fields MUST be stripped by runner!
                            put("personal_coupon", "满100减30会员券")
                            put("member_discount", "VIP88折")
                        }
                    )
                }
            }

            val transport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean): ServerAdjudicationResponse {
                    stateTimeline.add(Triple("ACCEPTED", clientStateSeq, false))
                    return ServerAdjudicationResponse(true, true, "ACCEPTED", authoritativeSeq = clientStateSeq)
                }

                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean): ServerAdjudicationResponse {
                    stateTimeline.add(Triple(state, clientStateSeq, heartbeat))
                    return ServerAdjudicationResponse(true, true, state, authoritativeSeq = clientStateSeq)
                }

                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse {
                    submittedStatus = resultStatus
                    submittedPayload = payload
                    return ServerAdjudicationResponse(true, true, "COMPLETED", winner = "client_edge")
                }

                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }

            val ledger = CallLedgerStore(ledgerFile)
            val dpRunner = OnDeviceDianpingRunner(
                driver = fakeDriver,
                rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
            )
            val router = OnDeviceToolRouter(ledger, listOf(dpRunner), transport, heartbeatIntervalMs = 0L)

            router.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_dp_01",
                    stepId = "t1:1:r0:dp0",
                    sessionId = "sess_m2",
                    capabilityId = "dianping.shop.detail",
                    schemaVersion = "1.0",
                    args = JSONObject().put("shop_id", "dp_9981").put("city", "泰州")
                )
            )

            // Exact monotonic state sequence: ACCEPTED(1) -> RUNNING(2) -> AWAITING_USER(3) -> RUNNING(4)
            assertEquals(
                listOf(
                    Triple("ACCEPTED", 1L, false),
                    Triple("RUNNING", 2L, false),
                    Triple("AWAITING_USER", 3L, false),
                    Triple("RUNNING", 4L, false)
                ),
                stateTimeline
            )
            assertEquals(1, driverExecCount)
            assertEquals("ok_with_data", submittedStatus)
            assertEquals("古月楼早茶", submittedPayload?.optString("name"))
            assertFalse(submittedPayload?.has("personal_coupon") ?: true)
            assertFalse(submittedPayload?.has("member_discount") ?: true)
            assertEquals(LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL, ledger.get("ctc_dp_01")?.localState)
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun p1_8_blankDomReturnsUnavailableParserEmptyWithoutCaching_whileExplicitEmptyReturnsOkEmpty() = runTest {
        var calls = 0
        val blankDomDriver = object : WebViewExtractionDriver {
            override suspend fun extract(
                callId: String,
                platform: String,
                targetUrl: String,
                extractScriptJs: String,
                onAwaitingUser: suspend (String) -> Unit,
                onResumedRunning: suspend () -> Unit
            ): WebViewExtractionResult {
                calls += 1
                // Selector drift / blank SPA DOM: notes=[] and explicit_empty=false
                return WebViewExtractionResult.Success(
                    JSONObject().put("notes", JSONArray()).put("explicit_empty", false)
                )
            }
        }
        val xhsRunner = OnDeviceXhsRunner(
            driver = blankDomDriver,
            rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
        )
        val args = JSONObject().put("keyword", "泰州早茶").put("city", "泰州")
        val out1 = xhsRunner.execute("xhs.notes.search", "1.0", args)
        assertEquals("unavailable", out1.resultStatus)
        assertEquals("PARSER_EMPTY", out1.errorCode)

        // MUST NOT cache PARSER_EMPTY -> second call re-executes driver!
        val out2 = xhsRunner.execute("xhs.notes.search", "1.0", args)
        assertEquals("unavailable", out2.resultStatus)
        assertEquals(2, calls)

        // Explicit platform empty marker -> honest ok_empty AND cached in L0!
        var emptyCalls = 0
        val explicitEmptyDriver = object : WebViewExtractionDriver {
            override suspend fun extract(
                callId: String,
                platform: String,
                targetUrl: String,
                extractScriptJs: String,
                onAwaitingUser: suspend (String) -> Unit,
                onResumedRunning: suspend () -> Unit
            ): WebViewExtractionResult {
                emptyCalls += 1
                return WebViewExtractionResult.Success(
                    JSONObject().put("shops", JSONArray()).put("explicit_empty", true)
                )
            }
        }
        val dpRunner = OnDeviceDianpingRunner(
            driver = explicitEmptyDriver,
            rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
        )
        val dpArgs = JSONObject().put("keyword", "不存在的店铺xyz").put("city", "泰州")
        val dpOut1 = dpRunner.execute("dianping.shop.search", "1.0", dpArgs)
        assertEquals("ok_empty", dpOut1.resultStatus)
        val dpOut2 = dpRunner.execute("dianping.shop.search", "1.0", dpArgs)
        assertEquals("ok_empty", dpOut2.resultStatus)
        assertTrue(dpOut2.payload.optBoolean("edge_l0_cache_hit", false))
        assertEquals(1, emptyCalls)
    }

    @Test
    fun p0_6_webViewRunningSendsPeriodicHeartbeatWithSameSeq() = runTest {
        val ledgerFile = File.createTempFile("edge_m2_hb_", ".json").apply { delete() }
        try {
            val heartbeats = mutableListOf<Long>()
            val slowDriver = object : WebViewExtractionDriver {
                override suspend fun extract(
                    callId: String,
                    platform: String,
                    targetUrl: String,
                    extractScriptJs: String,
                    onAwaitingUser: suspend (String) -> Unit,
                    onResumedRunning: suspend () -> Unit
                ): WebViewExtractionResult {
                    delay(120L)
                    return WebViewExtractionResult.Success(
                        JSONObject().put(
                            "notes",
                            JSONArray().put(JSONObject().put("note_id", "n1").put("title", "泰州早茶实测"))
                        )
                    )
                }
            }
            val transport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(true, true, "ACCEPTED", authoritativeSeq = clientStateSeq)
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean): ServerAdjudicationResponse {
                    if (heartbeat) heartbeats.add(clientStateSeq)
                    return ServerAdjudicationResponse(true, true, state, authoritativeSeq = clientStateSeq)
                }
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject) =
                    ServerAdjudicationResponse(true, true, "COMPLETED", winner = "client_edge")
                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }
            val ledger = CallLedgerStore(ledgerFile)
            val xhsRunner = OnDeviceXhsRunner(
                driver = slowDriver,
                rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
            )
            val router = OnDeviceToolRouter(ledger, listOf(xhsRunner), transport, heartbeatIntervalMs = 40L)
            router.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_hb_1",
                    stepId = "s0",
                    sessionId = "sid_hb",
                    capabilityId = "xhs.notes.search",
                    schemaVersion = "1.0",
                    args = JSONObject().put("keyword", "泰州早茶")
                )
            )
            assertTrue("Expected at least one RUNNING heartbeat", heartbeats.isNotEmpty())
            assertTrue("Heartbeats must reuse current RUNNING seq=2", heartbeats.all { it == 2L })
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun userCancelsChallenge_uploadsUserCancelledAndZeroCookieLeakBlocked() = runTest {
        val ledgerFile = File.createTempFile("edge_m2_xhs_", ".json").apply { delete() }
        try {
            val uploaded = mutableListOf<Triple<String, String?, JSONObject>>()
            val cancelDriver = object : WebViewExtractionDriver {
                override suspend fun extract(
                    callId: String,
                    platform: String,
                    targetUrl: String,
                    extractScriptJs: String,
                    onAwaitingUser: suspend (String) -> Unit,
                    onResumedRunning: suspend () -> Unit
                ): WebViewExtractionResult {
                    onAwaitingUser("小红书登录验证")
                    return WebViewExtractionResult.CancelledByUser("USER_CANCELLED")
                }
            }

            val transport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(true, true, "ACCEPTED")
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    ServerAdjudicationResponse(true, true, state)
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse {
                    uploaded.add(Triple(resultStatus, errorCode, payload))
                    val authState = if (resultStatus == "cancelled") "CANCELLED" else "FAILED"
                    return ServerAdjudicationResponse(true, true, authState, winner = "client_edge")
                }
                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }

            val ledger = CallLedgerStore(ledgerFile)
            val xhsRunner = OnDeviceXhsRunner(
                driver = cancelDriver,
                rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
            )
            val router = OnDeviceToolRouter(ledger, listOf(xhsRunner), transport, heartbeatIntervalMs = 0L)
            router.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_xhs_cancel",
                    stepId = "t1:1:r0:xhs0",
                    sessionId = "sess_m2",
                    capabilityId = "xhs.notes.search",
                    schemaVersion = "1.0",
                    args = JSONObject().put("keyword", "泰州早茶")
                )
            )

            assertEquals(1, uploaded.size)
            assertEquals("cancelled", uploaded[0].first)
            assertEquals("USER_CANCELLED", uploaded[0].second)
            assertEquals("CANCELLED", ledger.get("ctc_xhs_cancel")?.authoritativeState)

            // Verify leaky payload containing `dper` is tripped locally and NEVER transmitted!
            val leakyDriver = object : WebViewExtractionDriver {
                override suspend fun extract(
                    callId: String,
                    platform: String,
                    targetUrl: String,
                    extractScriptJs: String,
                    onAwaitingUser: suspend (String) -> Unit,
                    onResumedRunning: suspend () -> Unit
                ) = WebViewExtractionResult.Success(
                    JSONObject().put("notes", JSONArray()).put("dper", "secret_dianping_token")
                )
            }
            val leakyRunner = OnDeviceXhsRunner(
                driver = leakyDriver,
                rateLimiter = PlatformGentleRateLimiter(minCooldownMs = 0L, maxCooldownMs = 0L)
            )
            val router2 = OnDeviceToolRouter(ledger, listOf(leakyRunner), transport, heartbeatIntervalMs = 0L)
            router2.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_xhs_leak",
                    stepId = "t1:1:r0:xhs1",
                    sessionId = "sess_m2",
                    capabilityId = "xhs.notes.search",
                    schemaVersion = "1.0",
                    args = JSONObject().put("keyword", "泰州鱼汤面")
                )
            )
            assertEquals(2, uploaded.size)
            assertEquals("error", uploaded[1].first)
            assertEquals("BLOCKED_FORBIDDEN_CREDENTIAL_dper", uploaded[1].second)
            assertFalse(uploaded[1].third.toString().contains("secret_dianping_token"))
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }
}
