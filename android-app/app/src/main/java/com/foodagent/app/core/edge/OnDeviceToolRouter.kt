package com.foodagent.app.core.edge

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

data class IncomingClientToolCall(
    val callId: String,
    val stepId: String,
    val sessionId: String,
    val capabilityId: String,
    val schemaVersion: String,
    val args: JSONObject,
    val state: String = "DISPATCHED",
    val clientStateSeq: Long = 0L
)

data class ServerAdjudicationResponse(
    val accepted: Boolean,
    val transitioned: Boolean,
    val authoritativeState: String,
    val winner: String? = null,
    val authoritativeSeq: Long = 0L,
    val reason: String? = null
) {
    val isTerminal: Boolean
        get() = authoritativeState in setOf("COMPLETED", "FALLBACK_COMPLETED", "FAILED", "CANCELLED")
}

interface EdgeToolTransport {
    suspend fun sendAck(callId: String, sessionId: String, clientStateSeq: Long, queued: Boolean): ServerAdjudicationResponse
    suspend fun sendState(callId: String, sessionId: String, state: String, clientStateSeq: Long, heartbeat: Boolean = false): ServerAdjudicationResponse
    suspend fun sendResult(callId: String, sessionId: String, resultStatus: String, errorCode: String?, payload: JSONObject): ServerAdjudicationResponse
    suspend fun fetchPendingCalls(sessionId: String): List<IncomingClientToolCall>
}

/**
 * M1/M2 On-Device Tool Router enforcing frozen v2.3 protocol guarantees + P0 #5, #6 & P1 #10 fixes:
 * - Strictly stops execution if `/ack` is rejected (`!accepted`) or fails on network (never scrapes unacked!).
 * - Marks non-terminal permanent server rejections as `LOCAL_ABANDONED` (zero infinite retry loops!).
 * - Syncs `clientStateSeq` with server floor (`max(local, server)`) on `/pending` foreground recovery.
 * - Allows resuming interrupted in-flight (`LOCAL_ACCEPTED` / `LOCAL_RUNNING` / `LOCAL_AWAITING_USER`)
 *   entries from a killed prior process when user clicks "继续", while deduplicating live concurrent SSE frames.
 * - Sends periodic 10s heartbeats (`heartbeat = true`, same `clientStateSeq`) during RUNNING WebView calls.
 */
class OnDeviceToolRouter(
    private val ledger: CallLedgerStore,
    private val runners: List<EdgeCapabilityRunner>,
    private val transport: EdgeToolTransport,
    private val onStatusUpdate: ((String) -> Unit)? = null,
    private val heartbeatIntervalMs: Long = 10_000L
) {
    private val platformSemaphores = ConcurrentHashMap<String, Semaphore>()
    private val activeInFlightCallIds = ConcurrentHashMap.newKeySet<String>()

    private fun semaphoreFor(capabilityId: String): Semaphore {
        val domain = capabilityId.substringBefore(".")
        val permits = if (domain == "ctrip" || domain == "geo") 2 else 1
        return platformSemaphores.computeIfAbsent(domain) { Semaphore(permits) }
    }

    private fun isWebViewCapability(capabilityId: String): Boolean {
        return capabilityId.startsWith("xhs.") || capabilityId.startsWith("dianping.")
    }

    suspend fun handleIncomingCall(call: IncomingClientToolCall) {
        val (entry, isNew) = ledger.acceptIfAbsent(
            callId = call.callId,
            stepId = call.stepId,
            sessionId = call.sessionId,
            capabilityId = call.capabilityId,
            schemaVersion = call.schemaVersion,
            serverSeqHint = call.clientStateSeq
        )

        when (entry.localState) {
            LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL,
            LocalCallLedgerState.LOCAL_ABANDONED -> return
            LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD -> {
                uploadPersistedResult(entry)
                return
            }
            LocalCallLedgerState.LOCAL_ACCEPTED,
            LocalCallLedgerState.LOCAL_RUNNING,
            LocalCallLedgerState.LOCAL_AWAITING_USER -> {
                // Allow resuming an interrupted entry from a killed prior process; deduplicate live concurrent calls!
                if (!activeInFlightCallIds.add(call.callId)) {
                    return
                }
            }
        }

        try {
            // Sync local seq with server's authoritative seq before any transition
            val syncedEntry = ledger.syncServerSeq(call.callId, call.clientStateSeq) ?: entry

            // Step 1: Must hold a server-confirmed ACCEPTED (or later active) state BEFORE executing upstream!
            val serverAlreadyAccepted = call.state in setOf("ACCEPTED", "RUNNING", "AWAITING_USER")
            if (!serverAlreadyAccepted || isNew) {
                onStatusUpdate?.invoke("端侧接单: ${call.capabilityId}")
                val ackSeq = if (call.clientStateSeq >= syncedEntry.clientStateSeq) {
                    call.clientStateSeq + 1L
                } else {
                    syncedEntry.clientStateSeq
                }
                val ackResp = runCatching {
                    transport.sendAck(call.callId, call.sessionId, ackSeq, queued = false)
                }.getOrNull()

                // P0 #5: On network failure, STOP immediately — NEVER scrape upstream unacked!
                if (ackResp == null) {
                    onStatusUpdate?.invoke("接单网络异常，暂缓执行等待恢复: ${call.capabilityId}")
                    return
                }
                if (ackResp.isTerminal) {
                    ledger.markServerConfirmedTerminal(call.callId, ackResp.authoritativeState, ackResp.winner)
                    return
                }
                if (ackResp.authoritativeSeq > 0L) {
                    ledger.syncServerSeq(call.callId, ackResp.authoritativeSeq)
                }
                // P0 #5: If server rejected /ack and call is NOT already in an active accepted state
                // (e.g., ACCEPT_DEADLINE_EXCEEDED where edge_eligible=FALSE), ABANDON locally & never scrape!
                val activeAfterAck = ackResp.authoritativeState in setOf("ACCEPTED", "RUNNING", "AWAITING_USER")
                if (!ackResp.accepted && !activeAfterAck) {
                    ledger.markLocallyAbandoned(
                        callId = call.callId,
                        reason = ackResp.reason ?: "ACK_REJECTED",
                        authoritativeState = ackResp.authoritativeState
                    )
                    onStatusUpdate?.invoke("接单已被云端拒收 (${ackResp.reason ?: ackResp.authoritativeState})，已停止本机抓取")
                    return
                }
            }

            val runner = runners.firstOrNull { call.capabilityId in it.supportedCapabilities }
            if (runner == null) {
                persistAndUploadResult(
                    callId = call.callId,
                    sessionId = call.sessionId,
                    output = EdgeToolExecutionOutput(
                        resultStatus = "unavailable",
                        errorCode = "EXECUTOR_UNAVAILABLE"
                    )
                )
                return
            }

            semaphoreFor(call.capabilityId).withPermit {
                val runningEntry = ledger.advanceLocalState(
                    callId = call.callId,
                    newState = LocalCallLedgerState.LOCAL_RUNNING,
                    serverSeqFloor = call.clientStateSeq
                ) ?: return@withPermit

                val stateResp = runCatching {
                    transport.sendState(call.callId, call.sessionId, "RUNNING", runningEntry.clientStateSeq)
                }.getOrNull()
                if (stateResp != null) {
                    if (stateResp.isTerminal) {
                        ledger.markServerConfirmedTerminal(call.callId, stateResp.authoritativeState, stateResp.winner)
                        return@withPermit
                    }
                    if (stateResp.authoritativeSeq > 0L) {
                        ledger.syncServerSeq(call.callId, stateResp.authoritativeSeq)
                    }
                    if (!stateResp.accepted && stateResp.reason in PERMANENT_REJECTION_REASONS) {
                        ledger.markLocallyAbandoned(
                            callId = call.callId,
                            reason = stateResp.reason ?: "STATE_REJECTED",
                            authoritativeState = stateResp.authoritativeState
                        )
                        return@withPermit
                    }
                }

                onStatusUpdate?.invoke("手机端执行中: ${call.capabilityId}")
                val isAwaitingUser = AtomicBoolean(false)
                val currentRunningSeq = AtomicLong(runningEntry.clientStateSeq)

                val callbacks = EdgeExecutionCallbacks(
                    callId = call.callId,
                    onAwaitingUser = { reason ->
                        isAwaitingUser.set(true)
                        val awaitingEntry = ledger.advanceLocalState(
                            call.callId,
                            LocalCallLedgerState.LOCAL_AWAITING_USER
                        )
                        if (awaitingEntry != null) {
                            onStatusUpdate?.invoke("等待人工验证: $reason")
                            runCatching {
                                transport.sendState(
                                    callId = call.callId,
                                    sessionId = call.sessionId,
                                    state = "AWAITING_USER",
                                    clientStateSeq = awaitingEntry.clientStateSeq
                                )
                            }
                        }
                    },
                    onResumedRunning = {
                        val resumedEntry = ledger.advanceLocalState(
                            call.callId,
                            LocalCallLedgerState.LOCAL_RUNNING
                        )
                        if (resumedEntry != null) {
                            currentRunningSeq.set(resumedEntry.clientStateSeq)
                            isAwaitingUser.set(false)
                            onStatusUpdate?.invoke("验证通过，原地续跑: ${call.capabilityId}")
                            runCatching {
                                transport.sendState(
                                    callId = call.callId,
                                    sessionId = call.sessionId,
                                    state = "RUNNING",
                                    clientStateSeq = resumedEntry.clientStateSeq
                                )
                            }
                        }
                    }
                )

                // P0 #6: Periodic 10s heartbeat while WebView capability is actively RUNNING
                val output = coroutineScope {
                    val heartbeatJob = if (isWebViewCapability(call.capabilityId) && heartbeatIntervalMs > 0L) {
                        launch {
                            while (isActive) {
                                delay(heartbeatIntervalMs)
                                if (!isAwaitingUser.get()) {
                                    runCatching {
                                        transport.sendState(
                                            callId = call.callId,
                                            sessionId = call.sessionId,
                                            state = "RUNNING",
                                            clientStateSeq = currentRunningSeq.get(),
                                            heartbeat = true
                                        )
                                    }
                                }
                            }
                        }
                    } else null

                    try {
                        runCatching {
                            runner.execute(call.capabilityId, call.schemaVersion, call.args, callbacks)
                        }.getOrElse { exc ->
                            if (exc is CancellationException) throw exc
                            EdgeToolExecutionOutput(
                                resultStatus = "error",
                                errorCode = "EDGE_RUNNER_${exc.javaClass.simpleName}"
                            )
                        }
                    } finally {
                        heartbeatJob?.cancel()
                    }
                }

                // Outbound credential leak local circuit-breaker
                val leaked = EdgePayloadSanitizer.findForbiddenKey(output.payload)
                val safeOutput = if (leaked != null) {
                    EdgeToolExecutionOutput(
                        resultStatus = "error",
                        errorCode = "BLOCKED_FORBIDDEN_CREDENTIAL_$leaked"
                    )
                } else {
                    output
                }

                persistAndUploadResult(call.callId, call.sessionId, safeOutput)
            }
        } finally {
            activeInFlightCallIds.remove(call.callId)
        }
    }

    private suspend fun persistAndUploadResult(
        callId: String,
        sessionId: String,
        output: EdgeToolExecutionOutput
    ) {
        val ready = ledger.markResultReadyPendingUpload(
            callId = callId,
            resultStatus = output.resultStatus,
            errorCode = output.errorCode,
            payloadJson = output.payload.toString()
        ) ?: return
        uploadPersistedResult(ready)
    }

    private suspend fun uploadPersistedResult(entry: CallLedgerEntry): Boolean {
        val status = entry.pendingResultStatus ?: return false
        val payloadObj = runCatching {
            JSONObject(entry.pendingPayloadJson ?: "{}")
        }.getOrDefault(JSONObject())

        return try {
            val resp = transport.sendResult(
                callId = entry.callId,
                sessionId = entry.sessionId,
                resultStatus = status,
                errorCode = entry.pendingErrorCode,
                payload = payloadObj
            )
            when {
                resp.isTerminal || resp.accepted -> {
                    ledger.markServerConfirmedTerminal(
                        callId = entry.callId,
                        authoritativeState = resp.authoritativeState,
                        winner = resp.winner
                    )
                    onStatusUpdate?.invoke("端侧已回传: ${entry.capabilityId} (${resp.authoritativeState})")
                    true
                }
                else -> {
                    // P0 #5: Permanent non-terminal rejection (e.g. MUST_ACK_FIRST / EDGE_NO_LONGER_ELIGIBLE)
                    // Close locally as LOCAL_ABANDONED instead of infinite retry!
                    ledger.markLocallyAbandoned(
                        callId = entry.callId,
                        reason = resp.reason ?: "RESULT_REJECTED_NON_TERMINAL",
                        authoritativeState = resp.authoritativeState
                    )
                    false
                }
            }
        } catch (exc: Exception) {
            if (exc is CancellationException) throw exc
            // Transient network failure -> bounded exponential backoff retry!
            ledger.recordTransientUploadFailure(entry.callId, exc.javaClass.simpleName)
            false
        }
    }

    suspend fun flushPendingUploads(respectBackoff: Boolean = true): Int {
        var flushed = 0
        for (entry in ledger.listPendingUploads(respectBackoff = respectBackoff)) {
            if (uploadPersistedResult(entry)) {
                flushed += 1
            }
        }
        return flushed
    }

    suspend fun syncPendingCallsFromServer(sessionId: String): List<IncomingClientToolCall> {
        flushPendingUploads()
        val pending = runCatching { transport.fetchPendingCalls(sessionId) }.getOrDefault(emptyList())
        pending.forEach { call ->
            if (call.clientStateSeq > 0L) {
                ledger.syncServerSeq(call.callId, call.clientStateSeq)
            }
        }
        return pending
    }

    suspend fun cancelCallByUser(callId: String, sessionId: String) {
        val existing = ledger.get(callId)
        if (existing == null) {
            ledger.acceptIfAbsent(
                callId = callId,
                stepId = callId,
                sessionId = sessionId,
                capabilityId = "unknown",
                schemaVersion = "1.0"
            )
        }
        persistAndUploadResult(
            callId = callId,
            sessionId = sessionId,
            output = EdgeToolExecutionOutput(
                resultStatus = "cancelled",
                errorCode = "USER_CANCELLED"
            )
        )
    }

    companion object {
        private val PERMANENT_REJECTION_REASONS = setOf(
            "EDGE_NO_LONGER_ELIGIBLE",
            "ACCEPT_DEADLINE_EXCEEDED",
            "DISALLOWED_PREDECESSOR",
            "DISALLOWED_PREDECESSOR_MUST_ACK_FIRST"
        )
    }
}
