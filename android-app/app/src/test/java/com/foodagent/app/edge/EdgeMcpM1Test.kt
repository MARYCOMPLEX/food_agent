package com.foodagent.app.edge

import com.foodagent.app.core.edge.CallLedgerStore
import com.foodagent.app.core.edge.EdgeCapabilityRunner
import com.foodagent.app.core.edge.EdgeExecutionCallbacks
import com.foodagent.app.core.edge.EdgePayloadSanitizer
import com.foodagent.app.core.edge.EdgeToolExecutionOutput
import com.foodagent.app.core.edge.EdgeToolTransport
import com.foodagent.app.core.edge.IncomingClientToolCall
import com.foodagent.app.core.edge.LocalCallLedgerState
import com.foodagent.app.core.edge.OnDeviceCtripRunner
import com.foodagent.app.core.edge.OnDeviceToolRouter
import com.foodagent.app.core.edge.ServerAdjudicationResponse
import com.foodagent.app.core.edge.SoftwareEcP256KeyProvider
import kotlinx.coroutines.test.runTest
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.io.IOException
import java.security.KeyFactory
import java.security.Signature
import java.security.spec.X509EncodedKeySpec
import java.util.Base64

class EdgeMcpM1Test {

    @Test
    fun windowB_persistsResultBeforeUpload_andReuploadsAfterProcessKillWithoutRefetchingUpstream() = runTest {
        val ledgerFile = File.createTempFile("edge_ledger_wb_", ".json").apply { delete() }
        try {
            var upstreamExecCount = 0
            val runner = object : EdgeCapabilityRunner {
                override val supportedCapabilities = setOf("ctrip.hotel.suggest")
                override suspend fun execute(
                    capabilityId: String,
                    schemaVersion: String,
                    args: JSONObject,
                    callbacks: EdgeExecutionCallbacks
                ): EdgeToolExecutionOutput {
                    upstreamExecCount += 1
                    return EdgeToolExecutionOutput(
                        resultStatus = "ok_with_data",
                        payload = JSONObject().put("hotel", "泰州如家").put("price_scope", "public_anonymous")
                    )
                }
            }

            // Phase 1: Upload drops on network BEFORE HTTP 200 arrives!
            val flakyTransport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(true, true, "ACCEPTED")

                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    ServerAdjudicationResponse(true, true, state)

                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse {
                    throw IOException("Simulated network drop before HTTP 200!")
                }

                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }

            val ledger1 = CallLedgerStore(ledgerFile)
            val router1 = OnDeviceToolRouter(ledger1, listOf(runner), flakyTransport)
            val call = IncomingClientToolCall(
                callId = "ctc_wb_01",
                stepId = "t1:1:r0:s0",
                sessionId = "sess_wb_1",
                capabilityId = "ctrip.hotel.suggest",
                schemaVersion = "1.0",
                args = JSONObject().put("city", "泰州")
            )
            router1.handleIncomingCall(call)
            assertEquals(1, upstreamExecCount)
            assertEquals(
                LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD,
                ledger1.get("ctc_wb_01")?.localState
            )

            // Phase 2: Simulate process kill & cold restart -> brand new CallLedgerStore & Router from disk!
            val uploadedCallIds = mutableListOf<String>()
            val uploadedPayloads = mutableListOf<String>()
            val healthyTransport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(false, false, "COMPLETED", winner = "client_edge")

                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    ServerAdjudicationResponse(false, false, "COMPLETED", winner = "client_edge")

                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse {
                    uploadedCallIds.add(callId)
                    uploadedPayloads.add(payload.toString())
                    return ServerAdjudicationResponse(false, false, "COMPLETED", winner = "client_edge")
                }

                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }

            val ledger2 = CallLedgerStore(ledgerFile)
            val router2 = OnDeviceToolRouter(ledger2, listOf(runner), healthyTransport)
            val flushed = router2.flushPendingUploads(respectBackoff = false)

            // Verified: re-uploaded original callId & payload, ZERO second upstream fetch, local payload cleaned!
            assertEquals(1, flushed)
            assertEquals(1, upstreamExecCount)
            assertEquals(listOf("ctc_wb_01"), uploadedCallIds)
            assertTrue(uploadedPayloads.first().contains("泰州如家"))
            assertEquals(LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL, ledger2.get("ctc_wb_01")?.localState)
            assertNull(ledger2.get("ctc_wb_01")?.pendingPayloadJson)

            // Duplicate SSE replay after restart -> still ZERO re-fetch!
            router2.handleIncomingCall(call)
            assertEquals(1, upstreamExecCount)
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun p0_5_rejectedOrNetworkFailedAck_neverScrapesUpstream_andPermanentResultRejectionAbandons() = runTest {
        val ledgerFile = File.createTempFile("edge_ledger_ack_", ".json").apply { delete() }
        try {
            var upstreamExecCount = 0
            val runner = object : EdgeCapabilityRunner {
                override val supportedCapabilities = setOf("ctrip.hotel.suggest")
                override suspend fun execute(
                    capabilityId: String,
                    schemaVersion: String,
                    args: JSONObject,
                    callbacks: EdgeExecutionCallbacks
                ): EdgeToolExecutionOutput {
                    upstreamExecCount += 1
                    return EdgeToolExecutionOutput("ok_with_data", payload = JSONObject().put("hotel", "如家"))
                }
            }

            // Case A: /ack rejected with ACCEPT_DEADLINE_EXCEEDED (non-terminal DISPATCHED + edge_eligible=FALSE)
            val rejectAckTransport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(
                        accepted = false,
                        transitioned = false,
                        authoritativeState = "DISPATCHED",
                        reason = "ACCEPT_DEADLINE_EXCEEDED"
                    )
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    throw AssertionError("sendState must not be called after rejected /ack")
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject) =
                    throw AssertionError("sendResult must not be called after rejected /ack")
                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }
            val ledger = CallLedgerStore(ledgerFile)
            val routerA = OnDeviceToolRouter(ledger, listOf(runner), rejectAckTransport)
            routerA.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_ack_rej",
                    stepId = "s0",
                    sessionId = "sid_1",
                    capabilityId = "ctrip.hotel.suggest",
                    schemaVersion = "1.0",
                    args = JSONObject().put("city", "泰州")
                )
            )
            assertEquals(0, upstreamExecCount)
            assertEquals(LocalCallLedgerState.LOCAL_ABANDONED, ledger.get("ctc_ack_rej")?.localState)

            // Case B: /ack network failure -> must STOP and NOT scrape unacked!
            val netFailAckTransport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean): ServerAdjudicationResponse {
                    throw IOException("offline during /ack")
                }
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    throw AssertionError("sendState must not run on network-failed /ack")
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject) =
                    throw AssertionError("sendResult must not run on network-failed /ack")
                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }
            val routerB = OnDeviceToolRouter(ledger, listOf(runner), netFailAckTransport)
            routerB.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_ack_net",
                    stepId = "s1",
                    sessionId = "sid_1",
                    capabilityId = "ctrip.hotel.suggest",
                    schemaVersion = "1.0",
                    args = JSONObject().put("city", "泰州")
                )
            )
            assertEquals(0, upstreamExecCount)

            // Case C: Permanent non-terminal /result rejection (MUST_ACK_FIRST / EDGE_NO_LONGER_ELIGIBLE) -> closes LOCAL_ABANDONED (no infinite loop!)
            var resultPostCount = 0
            val rejectResultTransport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    ServerAdjudicationResponse(true, true, "ACCEPTED", authoritativeSeq = 1L)
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean) =
                    ServerAdjudicationResponse(true, true, state, authoritativeSeq = clientStateSeq)
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse {
                    resultPostCount += 1
                    return ServerAdjudicationResponse(
                        accepted = false,
                        transitioned = false,
                        authoritativeState = "RUNNING",
                        reason = "EDGE_NO_LONGER_ELIGIBLE"
                    )
                }
                override suspend fun fetchPendingCalls(sessionId: String) = emptyList<IncomingClientToolCall>()
            }
            val routerC = OnDeviceToolRouter(ledger, listOf(runner), rejectResultTransport)
            routerC.handleIncomingCall(
                IncomingClientToolCall(
                    callId = "ctc_res_rej",
                    stepId = "s2",
                    sessionId = "sid_1",
                    capabilityId = "ctrip.hotel.suggest",
                    schemaVersion = "1.0",
                    args = JSONObject().put("city", "泰州")
                )
            )
            assertEquals(1, resultPostCount)
            assertEquals(LocalCallLedgerState.LOCAL_ABANDONED, ledger.get("ctc_res_rej")?.localState)
            // Subsequent flushPendingUploads must NOT re-post abandoned entry!
            assertEquals(0, routerC.flushPendingUploads(respectBackoff = false))
            assertEquals(1, resultPostCount)
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun p1_10_interruptedInFlightCallResumesAfterProcessRestartWithSyncedServerSeq() = runTest {
        val ledgerFile = File.createTempFile("edge_ledger_resume_", ".json").apply { delete() }
        try {
            // Simulate prior process crashed while call was LOCAL_RUNNING at seq=2
            val ledger1 = CallLedgerStore(ledgerFile)
            ledger1.acceptIfAbsent("ctc_crash", "s0", "sid_r", "ctrip.hotel.suggest", "1.0")
            ledger1.advanceLocalState("ctc_crash", LocalCallLedgerState.LOCAL_RUNNING)
            assertEquals(LocalCallLedgerState.LOCAL_RUNNING, ledger1.get("ctc_crash")?.localState)

            // Cold restart: fresh CallLedgerStore & OnDeviceToolRouter; server /pending reports state=RUNNING, clientStateSeq=5
            val observedStateSeqs = mutableListOf<Long>()
            var runnerCalls = 0
            val runner = object : EdgeCapabilityRunner {
                override val supportedCapabilities = setOf("ctrip.hotel.suggest")
                override suspend fun execute(
                    capabilityId: String,
                    schemaVersion: String,
                    args: JSONObject,
                    callbacks: EdgeExecutionCallbacks
                ): EdgeToolExecutionOutput {
                    runnerCalls += 1
                    return EdgeToolExecutionOutput("ok_with_data", payload = JSONObject().put("hotel", "汉庭"))
                }
            }
            val transport = object : EdgeToolTransport {
                override suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean) =
                    throw AssertionError("serverAlreadyAccepted call should not re-ACK on resume")
                override suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean): ServerAdjudicationResponse {
                    observedStateSeqs.add(clientStateSeq)
                    return ServerAdjudicationResponse(true, true, state, authoritativeSeq = clientStateSeq)
                }
                override suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject) =
                    ServerAdjudicationResponse(true, true, "COMPLETED", winner = "client_edge")
                override suspend fun fetchPendingCalls(sessionId: String) = listOf(
                    IncomingClientToolCall(
                        callId = "ctc_crash",
                        stepId = "s0",
                        sessionId = "sid_r",
                        capabilityId = "ctrip.hotel.suggest",
                        schemaVersion = "1.0",
                        args = JSONObject().put("city", "泰州"),
                        state = "RUNNING",
                        clientStateSeq = 5L
                    )
                )
            }

            val ledger2 = CallLedgerStore(ledgerFile)
            val router2 = OnDeviceToolRouter(ledger2, listOf(runner), transport)
            val pending = router2.syncPendingCallsFromServer("sid_r")
            assertEquals(1, pending.size)

            // User taps "继续" -> must resume interrupted entry with seq > server floor (6L)!
            router2.handleIncomingCall(pending.first())
            assertEquals(1, runnerCalls)
            assertEquals(listOf(6L), observedStateSeqs)
            assertEquals(LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL, ledger2.get("ctc_crash")?.localState)
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun p1_8_9_ctripRunner_onlySupportsSuggest_andReturnsUnavailableNotImplementedForSearchOrReviews() = runTest {
        val ctrip = OnDeviceCtripRunner()
        assertEquals(setOf("ctrip.hotel.suggest"), ctrip.supportedCapabilities)
        assertFalse("ctrip.hotel.search" in ctrip.supportedCapabilities)
        assertFalse("ctrip.hotel.reviews" in ctrip.supportedCapabilities)

        val searchOut = ctrip.execute("ctrip.hotel.search", "1.0", JSONObject().put("city", "泰州"))
        assertEquals("unavailable", searchOut.resultStatus)
        assertEquals("NOT_IMPLEMENTED", searchOut.errorCode)

        val reviewsOut = ctrip.execute("ctrip.hotel.reviews", "1.0", JSONObject().put("hotel_id", "123"))
        assertEquals("unavailable", reviewsOut.resultStatus)
        assertEquals("NOT_IMPLEMENTED", reviewsOut.errorCode)
    }

    @Test
    fun monotonicClientStateSeq_and_credentialLeakCircuitBreaker() = runTest {
        val ledgerFile = File.createTempFile("edge_ledger_seq_", ".json").apply { delete() }
        try {
            val ledger = CallLedgerStore(ledgerFile)
            val (e1, isNew) = ledger.acceptIfAbsent("ctc_seq", "s0", "sid", "xhs.notes.search", "1.0")
            assertTrue(isNew)
            assertEquals(1L, e1.clientStateSeq)
            assertEquals(2L, ledger.advanceLocalState("ctc_seq", LocalCallLedgerState.LOCAL_RUNNING)?.clientStateSeq)
            assertEquals(3L, ledger.advanceLocalState("ctc_seq", LocalCallLedgerState.LOCAL_AWAITING_USER)?.clientStateSeq)
            assertEquals(4L, ledger.advanceLocalState("ctc_seq", LocalCallLedgerState.LOCAL_RUNNING)?.clientStateSeq)

            // Outbound credential leak detector catches nested cookie/dper/token keys
            val leaky = JSONObject().put("nested", JSONObject().put("web_session", "secret_val"))
            assertEquals("web_session", EdgePayloadSanitizer.findForbiddenKey(leaky))
            val clean = JSONObject().put("hotel_name", "如家").put("price_scope", "public_anonymous")
            assertNull(EdgePayloadSanitizer.findForbiddenKey(clean))
        } finally {
            ledgerFile.delete()
            File(ledgerFile.parentFile, "${ledgerFile.name}.bak").delete()
        }
    }

    @Test
    fun softwareEcP256KeyProvider_generatesVerifiableSpkiPemAndDerSignature() {
        var stored: Pair<String, String>? = null
        val provider = SoftwareEcP256KeyProvider(
            loadStored = { stored },
            saveStored = { priv, pub -> stored = priv to pub }
        )
        val pem = provider.getOrCreatePublicKeyPem()
        assertTrue(pem.startsWith("-----BEGIN PUBLIC KEY-----"))
        assertTrue(pem.endsWith("-----END PUBLIC KEY-----"))
        assertNotNull(stored)

        val message = "recover:and_test123:nonce_xyz"
        val sigB64 = provider.sign(message)

        // Verify independently using standard X.509 SPKI parsing & SHA256withECDSA
        val b64Body = pem
            .replace("-----BEGIN PUBLIC KEY-----", "")
            .replace("-----END PUBLIC KEY-----", "")
            .replace("\\s".toRegex(), "")
        val pubKey = KeyFactory.getInstance("EC")
            .generatePublic(X509EncodedKeySpec(Base64.getDecoder().decode(b64Body)))
        val verifier = Signature.getInstance("SHA256withECDSA")
        verifier.initVerify(pubKey)
        verifier.update(message.toByteArray(Charsets.UTF_8))
        assertTrue(verifier.verify(Base64.getDecoder().decode(sigB64)))
    }
}
