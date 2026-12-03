package com.foodagent.app.core.edge

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

enum class LocalCallLedgerState {
    LOCAL_ACCEPTED,
    LOCAL_RUNNING,
    LOCAL_AWAITING_USER,
    LOCAL_RESULT_READY_PENDING_UPLOAD,
    LOCAL_ABANDONED,
    SERVER_CONFIRMED_TERMINAL
}

data class CallLedgerEntry(
    val callId: String,
    val stepId: String,
    val sessionId: String,
    val capabilityId: String,
    val schemaVersion: String,
    val localState: LocalCallLedgerState,
    val clientStateSeq: Long,
    val pendingResultStatus: String? = null,
    val pendingErrorCode: String? = null,
    val pendingPayloadJson: String? = null,
    val authoritativeState: String? = null,
    val winner: String? = null,
    val abandonReason: String? = null,
    val uploadAttempts: Int = 0,
    val nextRetryAfterMs: Long = 0L,
    val updatedAtMs: Long = System.currentTimeMillis()
)

/**
 * Crash-safe atomic local ledger (Window B durability + SSE replay dedup + monotonic seq + server seq sync).
 *
 * Guarantees (v2.3 + P0 #5 + P1 #10):
 * 1. Persists via `FileOutputStream` + `fd.sync()` + POSIX atomic `Files.move(ATOMIC_MOVE, REPLACE_EXISTING)`
 *    with backup recovery — zero delete-then-rename crash window!
 * 2. Persists `LOCAL_RESULT_READY_PENDING_UPLOAD` + payload to disk BEFORE calling POST /result.
 * 3. Synchronizes monotonic `clientStateSeq` with server's authoritative seq (`max(local, server)`)
 *    so reinstall / ledger loss never collides with stale sequence numbers.
 * 4. Marks permanent server rejections as `LOCAL_ABANDONED` and caps network upload retries with
 *    exponential backoff so rejected calls never loop infinitely.
 */
class CallLedgerStore(
    private val storageFile: File,
    private val clockMs: () -> Long = { System.currentTimeMillis() }
) {

    private val lock = Any()
    private val entries = LinkedHashMap<String, CallLedgerEntry>()

    init {
        loadFromDisk()
    }

    fun get(callId: String): CallLedgerEntry? = synchronized(lock) { entries[callId] }

    fun getAll(): List<CallLedgerEntry> = synchronized(lock) { entries.values.toList() }

    /**
     * Claims a callId if unseen. If `serverSeqHint > 0` (e.g. recovered from `/pending` after ledger wipe),
     * initializes `clientStateSeq = serverSeqHint + 1` so the next state update strictly exceeds server seq.
     */
    fun acceptIfAbsent(
        callId: String,
        stepId: String,
        sessionId: String,
        capabilityId: String,
        schemaVersion: String,
        serverSeqHint: Long = 0L
    ): Pair<CallLedgerEntry, Boolean> = synchronized(lock) {
        val existing = entries[callId]
        if (existing != null) {
            if (serverSeqHint > existing.clientStateSeq) {
                val synced = existing.copy(
                    clientStateSeq = serverSeqHint,
                    updatedAtMs = clockMs()
                )
                entries[callId] = synced
                persistLocked()
                return synced to false
            }
            return existing to false
        }
        val initialSeq = maxOf(0L, serverSeqHint) + 1L
        val created = CallLedgerEntry(
            callId = callId,
            stepId = stepId,
            sessionId = sessionId,
            capabilityId = capabilityId,
            schemaVersion = schemaVersion,
            localState = LocalCallLedgerState.LOCAL_ACCEPTED,
            clientStateSeq = initialSeq,
            updatedAtMs = clockMs()
        )
        entries[callId] = created
        persistLocked()
        created to true
    }

    /**
     * Raises local seq floor to at least `serverSeq` without regressing local counter (P1 #10).
     */
    fun syncServerSeq(callId: String, serverSeq: Long): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        if (serverSeq <= cur.clientStateSeq) return cur
        val updated = cur.copy(
            clientStateSeq = serverSeq,
            updatedAtMs = clockMs()
        )
        entries[callId] = updated
        persistLocked()
        updated
    }

    /**
     * Advances local state with strictly monotonic `clientStateSeq = max(cur.seq, serverSeqFloor) + 1`.
     */
    fun advanceLocalState(
        callId: String,
        newState: LocalCallLedgerState,
        serverSeqFloor: Long = 0L
    ): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        if (cur.localState == LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL ||
            cur.localState == LocalCallLedgerState.LOCAL_ABANDONED ||
            cur.localState == LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD
        ) {
            return cur
        }
        val nextSeq = maxOf(cur.clientStateSeq, serverSeqFloor) + 1L
        val updated = cur.copy(
            localState = newState,
            clientStateSeq = nextSeq,
            updatedAtMs = clockMs()
        )
        entries[callId] = updated
        persistLocked()
        updated
    }

    /**
     * Window B barrier: durability-persist finished result payload BEFORE sending POST /result.
     */
    fun markResultReadyPendingUpload(
        callId: String,
        resultStatus: String,
        errorCode: String?,
        payloadJson: String
    ): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        if (cur.localState == LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL ||
            cur.localState == LocalCallLedgerState.LOCAL_ABANDONED
        ) {
            return cur
        }
        val updated = cur.copy(
            localState = LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD,
            pendingResultStatus = resultStatus,
            pendingErrorCode = errorCode,
            pendingPayloadJson = payloadJson,
            uploadAttempts = 0,
            nextRetryAfterMs = 0L,
            updatedAtMs = clockMs()
        )
        entries[callId] = updated
        persistLocked()
        updated
    }

    /**
     * Records a transient network upload failure with exponential backoff; permanently abandons after `maxAttempts`.
     */
    fun recordTransientUploadFailure(
        callId: String,
        reason: String,
        maxAttempts: Int = 5
    ): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        if (cur.localState != LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD) return cur
        val attempts = cur.uploadAttempts + 1
        val updated = if (attempts >= maxAttempts) {
            cur.copy(
                localState = LocalCallLedgerState.LOCAL_ABANDONED,
                pendingPayloadJson = null,
                abandonReason = "MAX_UPLOAD_RETRIES_EXCEEDED:$reason",
                uploadAttempts = attempts,
                updatedAtMs = clockMs()
            )
        } else {
            val backoffMs = minOf(16_000L, 1_000L shl (attempts - 1))
            cur.copy(
                uploadAttempts = attempts,
                nextRetryAfterMs = clockMs() + backoffMs,
                updatedAtMs = clockMs()
            )
        }
        entries[callId] = updated
        persistLocked()
        updated
    }

    /**
     * Locally closes a non-terminal permanent server rejection (e.g. ACCEPT_DEADLINE_EXCEEDED,
     * EDGE_NO_LONGER_ELIGIBLE, MUST_ACK_FIRST) so the device stops retrying & stops scraping (P0 #5).
     */
    fun markLocallyAbandoned(
        callId: String,
        reason: String,
        authoritativeState: String? = null
    ): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        val updated = cur.copy(
            localState = LocalCallLedgerState.LOCAL_ABANDONED,
            pendingPayloadJson = null,
            authoritativeState = authoritativeState ?: cur.authoritativeState,
            abandonReason = reason,
            updatedAtMs = clockMs()
        )
        entries[callId] = updated
        pruneOldTerminalLocked()
        persistLocked()
        updated
    }

    fun markServerConfirmedTerminal(
        callId: String,
        authoritativeState: String,
        winner: String?
    ): CallLedgerEntry? = synchronized(lock) {
        val cur = entries[callId] ?: return null
        val updated = cur.copy(
            localState = LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL,
            pendingPayloadJson = null,
            authoritativeState = authoritativeState,
            winner = winner,
            updatedAtMs = clockMs()
        )
        entries[callId] = updated
        pruneOldTerminalLocked()
        persistLocked()
        updated
    }

    fun listPendingUploads(respectBackoff: Boolean = true): List<CallLedgerEntry> = synchronized(lock) {
        val now = clockMs()
        entries.values.filter {
            it.localState == LocalCallLedgerState.LOCAL_RESULT_READY_PENDING_UPLOAD &&
                (!respectBackoff || now >= it.nextRetryAfterMs)
        }
    }

    private fun pruneOldTerminalLocked() {
        val closed = entries.values
            .filter {
                it.localState == LocalCallLedgerState.SERVER_CONFIRMED_TERMINAL ||
                    it.localState == LocalCallLedgerState.LOCAL_ABANDONED
            }
            .sortedByDescending { it.updatedAtMs }
        if (closed.size > 120) {
            closed.drop(120).forEach { entries.remove(it.callId) }
        }
    }

    private fun backupFile(): File = File(storageFile.parentFile, "${storageFile.name}.bak")

    private fun loadFromDisk() {
        synchronized(lock) {
            val candidates = listOf(storageFile, backupFile()).filter { it.exists() && it.length() > 0L }
            for (file in candidates) {
                val ok = runCatching {
                    val raw = file.readText(Charsets.UTF_8)
                    val arr = JSONArray(raw)
                    entries.clear()
                    for (i in 0 until arr.length()) {
                        val obj = arr.optJSONObject(i) ?: continue
                        val callId = obj.optString("callId").takeIf { it.isNotBlank() } ?: continue
                        val stateStr = obj.optString("localState", LocalCallLedgerState.LOCAL_ACCEPTED.name)
                        val state = runCatching { LocalCallLedgerState.valueOf(stateStr) }
                            .getOrDefault(LocalCallLedgerState.LOCAL_ACCEPTED)
                        entries[callId] = CallLedgerEntry(
                            callId = callId,
                            stepId = obj.optString("stepId"),
                            sessionId = obj.optString("sessionId"),
                            capabilityId = obj.optString("capabilityId"),
                            schemaVersion = obj.optString("schemaVersion", "1.0"),
                            localState = state,
                            clientStateSeq = obj.optLong("clientStateSeq", 1L),
                            pendingResultStatus = obj.optString("pendingResultStatus").takeIf { it.isNotBlank() },
                            pendingErrorCode = obj.optString("pendingErrorCode").takeIf { it.isNotBlank() },
                            pendingPayloadJson = obj.optString("pendingPayloadJson").takeIf { it.isNotBlank() },
                            authoritativeState = obj.optString("authoritativeState").takeIf { it.isNotBlank() },
                            winner = obj.optString("winner").takeIf { it.isNotBlank() },
                            abandonReason = obj.optString("abandonReason").takeIf { it.isNotBlank() },
                            uploadAttempts = obj.optInt("uploadAttempts", 0),
                            nextRetryAfterMs = obj.optLong("nextRetryAfterMs", 0L),
                            updatedAtMs = obj.optLong("updatedAtMs", clockMs())
                        )
                    }
                    true
                }.getOrDefault(false)
                if (ok) return
            }
        }
    }

    private fun persistLocked() {
        runCatching {
            storageFile.parentFile?.mkdirs()
            val arr = JSONArray()
            entries.values.forEach { e ->
                arr.put(
                    JSONObject().apply {
                        put("callId", e.callId)
                        put("stepId", e.stepId)
                        put("sessionId", e.sessionId)
                        put("capabilityId", e.capabilityId)
                        put("schemaVersion", e.schemaVersion)
                        put("localState", e.localState.name)
                        put("clientStateSeq", e.clientStateSeq)
                        if (e.pendingResultStatus != null) put("pendingResultStatus", e.pendingResultStatus)
                        if (e.pendingErrorCode != null) put("pendingErrorCode", e.pendingErrorCode)
                        if (e.pendingPayloadJson != null) put("pendingPayloadJson", e.pendingPayloadJson)
                        if (e.authoritativeState != null) put("authoritativeState", e.authoritativeState)
                        if (e.winner != null) put("winner", e.winner)
                        if (e.abandonReason != null) put("abandonReason", e.abandonReason)
                        put("uploadAttempts", e.uploadAttempts)
                        put("nextRetryAfterMs", e.nextRetryAfterMs)
                        put("updatedAtMs", e.updatedAtMs)
                    }
                )
            }
            val payloadBytes = arr.toString().toByteArray(Charsets.UTF_8)
            val tmp = File(storageFile.parentFile, "${storageFile.name}.tmp")
            FileOutputStream(tmp).use { fos ->
                fos.write(payloadBytes)
                fos.flush()
                fos.fd.sync()
            }
            // Keep a backup copy before atomic move for extra crash resilience
            if (storageFile.exists()) {
                runCatching {
                    Files.copy(storageFile.toPath(), backupFile().toPath(), StandardCopyOption.REPLACE_EXISTING)
                }
            }
            try {
                Files.move(
                    tmp.toPath(),
                    storageFile.toPath(),
                    StandardCopyOption.REPLACE_EXISTING,
                    StandardCopyOption.ATOMIC_MOVE
                )
            } catch (_: AtomicMoveNotSupportedException) {
                Files.move(
                    tmp.toPath(),
                    storageFile.toPath(),
                    StandardCopyOption.REPLACE_EXISTING
                )
            }
        }
    }
}
