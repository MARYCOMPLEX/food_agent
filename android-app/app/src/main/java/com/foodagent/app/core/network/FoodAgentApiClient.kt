package com.foodagent.app.core.network

import com.foodagent.app.core.edge.IncomingClientToolCall
import com.foodagent.app.core.edge.RegisterApiOutcome
import com.foodagent.app.core.edge.ServerAdjudicationResponse
import com.foodagent.app.core.model.ChatMessage
import com.foodagent.app.core.model.ConnectorBadge
import com.foodagent.app.core.model.MessageRole
import com.foodagent.app.core.model.PinnedShop
import com.foodagent.app.core.network.JsonMappers.optCleanString
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.Proxy
import java.net.ProxySelector
import java.net.SocketAddress
import java.net.URI
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

data class SearchAdmission(
    val sessionId: String,
    val streamUrl: String
)

data class SseFrame(
    val id: String?,
    val event: String,
    val json: JSONObject?,
    val rawData: String
)

data class HealthCheckResult(
    val reachable: Boolean,
    val message: String,
    val connectors: List<ConnectorBadge> = emptyList()
)

class FoodAgentApiClient {

    private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

    /**
     * Bypass Android system HTTP proxy (e.g. Clash/V2Ray inside MuMu or Wi-Fi proxy)
     * for local/LAN gateway addresses (`10.0.2.2`, `127.0.0.1`, `192.168.*`, `172.16-31.*`)
     * to prevent `502 Bad Gateway` on local/intranet connections while preserving normal routing for public domains.
     */
    private val smartProxySelector = object : ProxySelector() {
        private val rfc1918ClassB = Regex("^172\\.(1[6-9]|2\\d|3[0-1])\\..*")

        override fun select(uri: URI?): List<Proxy> {
            val host = uri?.host?.lowercase().orEmpty()
            val isLocalOrLan = host == "localhost" ||
                host.startsWith("127.") ||
                host.startsWith("10.") ||
                host.startsWith("192.168.") ||
                rfc1918ClassB.matches(host)
            if (isLocalOrLan) {
                return listOf(Proxy.NO_PROXY)
            }
            return getDefault()?.select(uri) ?: listOf(Proxy.NO_PROXY)
        }

        override fun connectFailed(uri: URI?, sa: SocketAddress?, ioe: IOException?) = Unit
    }

    private val restClient: OkHttpClient = OkHttpClient.Builder()
        .proxySelector(smartProxySelector)
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(45, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private val sseClient: OkHttpClient = OkHttpClient.Builder()
        .proxySelector(smartProxySelector)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS) // Infinite read timeout for long-running Agent turns
        .writeTimeout(20, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private fun normalizeBaseUrl(raw: String): String {
        val trimmed = raw.trim().removeSuffix("/")
        if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
            return trimmed
        }
        return "http://$trimmed"
    }

    private fun Request.Builder.applyIdentity(
        deviceId: String,
        bearerToken: String? = null
    ): Request.Builder {
        header("X-Device-Id", deviceId)
        header("X-User-Id", deviceId)
        if (!bearerToken.isNullOrBlank()) {
            header("Authorization", "Bearer $bearerToken")
        }
        return this
    }

    suspend fun checkHealthAndConnectors(
        baseUrl: String,
        deviceId: String
    ): HealthCheckResult = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        try {
            val healthReq = Request.Builder()
                .url("$root/health")
                .applyIdentity(deviceId)
                .get()
                .build()

            restClient.newCall(healthReq).execute().use { resp ->
                if (!resp.isSuccessful) {
                    return@withContext HealthCheckResult(
                        reachable = false,
                        message = "HTTP ${resp.code}"
                    )
                }
            }

            val hbReq = Request.Builder()
                .url("$root/v1/platform/connectors/heartbeat")
                .applyIdentity(deviceId)
                .get()
                .build()

            val connectors = runCatching {
                restClient.newCall(hbReq).execute().use { hbResp ->
                    if (!hbResp.isSuccessful) emptyList()
                    else {
                        val body = hbResp.body?.string().orEmpty()
                        JsonMappers.parseConnectors(JSONObject(body))
                    }
                }
            }.getOrDefault(emptyList())

            val onlineCount = connectors.count { it.online }
            val summary = if (connectors.isNotEmpty()) {
                "网关已连通 · $onlineCount/${connectors.size} 数据源就绪"
            } else {
                "网关已连通"
            }
            HealthCheckResult(
                reachable = true,
                message = summary,
                connectors = connectors
            )
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            HealthCheckResult(
                reachable = false,
                message = "未连通 (${e.javaClass.simpleName}: ${e.message?.take(48) ?: "连接失败"})"
            )
        }
    }

    suspend fun startSearch(
        baseUrl: String,
        deviceId: String,
        query: String,
        sessionId: String?,
        history: List<ChatMessage>,
        pinnedShops: List<PinnedShop>,
        selectedModel: String = "",
        deviceToken: String? = null,
        clientCapabilities: JSONArray? = null,
        ephemeralGpsWgs84: Pair<Double, Double>? = null
    ): SearchAdmission = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val payload = JSONObject().apply {
            put("query", query)
            if (!sessionId.isNullOrBlank() && !sessionId.startsWith("draft_")) {
                put("sessionId", sessionId)
            }
            if (selectedModel.isNotBlank()) {
                put("model", selectedModel)
            }
            if (ephemeralGpsWgs84 != null) {
                put(
                    "location",
                    JSONObject().apply {
                        put("lat", ephemeralGpsWgs84.first)
                        put("lng", ephemeralGpsWgs84.second)
                        put("coordType", "WGS84")
                        put("consentScope", "request_only")
                    }
                )
            }
            if (clientCapabilities != null && clientCapabilities.length() > 0 && !deviceToken.isNullOrBlank()) {
                put("clientCapabilities", clientCapabilities)
            }
            val histArr = JSONArray()
            history.takeLast(12).forEach { msg ->
                if (msg.content.isNotBlank()) {
                    histArr.put(
                        JSONObject().apply {
                            put("role", if (msg.role == MessageRole.USER) "user" else "assistant")
                            put("content", msg.content.take(1500))
                        }
                    )
                }
            }
            put("history", histArr)

            if (pinnedShops.isNotEmpty()) {
                val pinArr = JSONArray()
                pinnedShops.forEach { pin ->
                    pinArr.put(
                        JSONObject().apply {
                            put("id", pin.id)
                            put("name", pin.name)
                            if (pin.category.isNotBlank()) put("category", pin.category)
                            pin.rating?.let { put("rating", it) }
                            pin.averagePrice?.let { put("average_price", it) }
                            if (pin.district.isNotBlank()) put("district", pin.district)
                            if (pin.address.isNotBlank()) put("address", pin.address)
                            if (pin.openingHours.isNotBlank()) put("opening_hours", pin.openingHours)
                            pin.lat?.let { put("lat", it) }
                            pin.lng?.let { put("lng", it) }
                        }
                    )
                }
                put("pinnedShops", pinArr)
            }
            put("platforms", JSONArray(listOf("xhs_pc", "dianping")))
        }

        val req = Request.Builder()
            .url("$root/v1/search/")
            .applyIdentity(deviceId, bearerToken = deviceToken)
            .post(payload.toString().toRequestBody(jsonMediaType))
            .build()

        restClient.newCall(req).execute().use { resp ->
            val bodyText = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw IOException("发起调研失败 (HTTP ${resp.code}): ${bodyText.take(160)}")
            }
            val json = JSONObject(bodyText)
            val dataObj = json.optJSONObject("data")
            val resolvedSessionId = dataObj?.optCleanString("sessionId")
                ?.ifEmpty { json.optCleanString("sessionId") }
                .orEmpty()
            if (resolvedSessionId.isEmpty()) {
                throw IOException("服务端未返回有效 sessionId")
            }
            // Always use the rich compatibility stream (matching web frontend useChat.ts)
            // rather than `?sseVersion=v1` bare lifecycle stream, so step/chunk/restaurant/spatialPlan arrive in real time.
            val streamPath = "/v1/search/stream/${URLEncoder.encode(resolvedSessionId, "UTF-8")}"

            SearchAdmission(
                sessionId = resolvedSessionId,
                streamUrl = streamPath
            )
        }
    }

    /**
     * Streams SSE frames with `Last-Event-ID` resume and exponential backoff reconnect.
     */
    suspend fun streamSearchEvents(
        baseUrl: String,
        deviceId: String,
        sessionId: String,
        streamPath: String,
        deviceToken: String? = null,
        onFrame: (SseFrame) -> Unit
    ) = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val fullUrl = if (streamPath.startsWith("http://") || streamPath.startsWith("https://")) {
            streamPath
        } else {
            val normalizedPath = if (streamPath.startsWith("/")) streamPath else "/$streamPath"
            "$root$normalizedPath"
        }

        val terminalEvents = setOf("done", "error")
        var attempt = 0
        val maxRetries = 6
        var lastEventId: String? = null

        while (attempt <= maxRetries) {
            currentCoroutineContext().ensureActive()
            var gotFirstFrame = false

            val reqBuilder = Request.Builder()
                .url(fullUrl)
                .applyIdentity(deviceId, bearerToken = deviceToken)
                .header("Accept", "text/event-stream")
                .header("Cache-Control", "no-cache")
                .get()

            if (!lastEventId.isNullOrBlank()) {
                reqBuilder.header("Last-Event-ID", lastEventId!!)
            }

            val call = sseClient.newCall(reqBuilder.build())
            try {
                call.execute().use { resp ->
                    if (resp.code == 404) {
                        throw IOException("会话不存在或已过期 (404)")
                    }
                    if (!resp.isSuccessful) {
                        throw IOException("SSE 连接失败 (HTTP ${resp.code})")
                    }
                    val source = resp.body?.source() ?: throw IOException("SSE 响应体为空")

                    var eventName = "message"
                    var frameId: String? = null
                    val dataLines = mutableListOf<String>()

                    fun dispatchBufferedFrame(): Boolean {
                        if (dataLines.isEmpty()) {
                            eventName = "message"
                            frameId = null
                            return false
                        }
                        val rawPayload = dataLines.joinToString("\n")
                        val curEvent = eventName
                        val curId = frameId
                        eventName = "message"
                        frameId = null
                        dataLines.clear()

                        if (!curId.isNullOrBlank()) {
                            lastEventId = curId
                        }
                        if (rawPayload == "[DONE]") {
                            return true
                        }
                        if (!gotFirstFrame) {
                            gotFirstFrame = true
                            attempt = 0
                        }
                        val parsedJson = if (rawPayload.trimStart().startsWith("{")) {
                            runCatching { JSONObject(rawPayload) }.getOrNull()
                        } else null

                        val resolvedEvent = if (curEvent == "message" && parsedJson != null) {
                            parsedJson.optCleanString("type").ifEmpty { curEvent }
                        } else {
                            curEvent
                        }

                        onFrame(
                            SseFrame(
                                id = curId,
                                event = resolvedEvent,
                                json = parsedJson,
                                rawData = rawPayload
                            )
                        )
                        return resolvedEvent in terminalEvents
                    }

                    while (!source.exhausted()) {
                        currentCoroutineContext().ensureActive()
                        val line = source.readUtf8Line() ?: break
                        if (line.isEmpty()) {
                            val reachedTerminal = dispatchBufferedFrame()
                            if (reachedTerminal) return@withContext
                            continue
                        }
                        if (line.startsWith(":")) {
                            continue // SSE heartbeat comment
                        }
                        when {
                            line.startsWith("id:") -> {
                                frameId = line.substring(3).trim()
                            }
                            line.startsWith("event:") -> {
                                eventName = line.substring(6).trim()
                            }
                            line.startsWith("data:") -> {
                                val after = line.substring(5)
                                dataLines.add(if (after.startsWith(" ")) after.substring(1) else after)
                            }
                        }
                    }
                    if (dispatchBufferedFrame()) {
                        return@withContext
                    }
                    // Stream ended cleanly
                    return@withContext
                }
            } catch (e: CancellationException) {
                call.cancel()
                throw e
            } catch (e: Exception) {
                if (attempt >= maxRetries || e.message?.contains("404") == true) {
                    // Best-effort recovery from /v1/search/results/{sessionId} before surfacing error
                    val recovered = fetchSessionResultsFallback(root, deviceId, sessionId, deviceToken)
                    if (recovered != null) {
                        onFrame(
                            SseFrame(
                                id = lastEventId,
                                event = "result",
                                json = recovered,
                                rawData = recovered.toString()
                            )
                        )
                        onFrame(
                            SseFrame(
                                id = lastEventId,
                                event = "done",
                                json = JSONObject().put("message", "已从结果快照恢复"),
                                rawData = "{}"
                            )
                        )
                        return@withContext
                    }
                    throw e
                }
                val delayMs = (1000L * (1 shl attempt.coerceAtMost(3))).coerceAtMost(8000L)
                attempt += 1
                delay(delayMs)
            }
        }
    }

    private fun fetchSessionResultsFallback(
        rootUrl: String,
        deviceId: String,
        sessionId: String,
        deviceToken: String? = null
    ): JSONObject? {
        return runCatching {
            val reqBuilder = Request.Builder()
                .url("$rootUrl/v1/search/results/${URLEncoder.encode(sessionId, "UTF-8")}")
                .applyIdentity(deviceId)
                .get()
            if (!deviceToken.isNullOrBlank()) {
                reqBuilder.header("Authorization", "Bearer $deviceToken")
            }
            val req = reqBuilder.build()
            restClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                val body = JSONObject(resp.body?.string().orEmpty())
                body.optJSONObject("data") ?: body
            }
        }.getOrNull()
    }

    suspend fun syncFavoriteToBackend(
        baseUrl: String,
        deviceId: String,
        shop: PinnedShop,
        add: Boolean
    ) = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        runCatching {
            if (add) {
                val payload = JSONObject().apply {
                    put("restaurantId", shop.id)
                    put("name", shop.name)
                    if (shop.category.isNotBlank()) put("category", shop.category)
                    shop.rating?.let { put("rating", it) }
                    shop.averagePrice?.let { put("priceRange", it) }
                    if (shop.district.isNotBlank() || shop.address.isNotBlank()) {
                        put("location", shop.district.ifBlank { shop.address })
                    }
                }
                val req = Request.Builder()
                    .url("$root/v1/favorites")
                    .applyIdentity(deviceId)
                    .post(payload.toString().toRequestBody(jsonMediaType))
                    .build()
                restClient.newCall(req).execute().close()
            } else {
                val req = Request.Builder()
                    .url("$root/v1/favorites/${URLEncoder.encode(shop.id, "UTF-8")}")
                    .applyIdentity(deviceId)
                    .delete()
                    .build()
                restClient.newCall(req).execute().close()
            }
        }
    }

    // ------------------------------------------------------------------
    // M1 Device Registration, Atomic EC P-256 Recovery & Client Tool Callbacks
    // ------------------------------------------------------------------

    suspend fun registerDevice(
        baseUrl: String,
        deviceId: String,
        publicKeyPem: String,
        nonce: String,
        signature: String,
        appVersion: String
    ): RegisterApiOutcome = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply {
            put("deviceId", deviceId)
            put("publicKeyPem", publicKeyPem)
            put("nonce", nonce)
            put("signature", signature)
            put("clientPlatform", "android")
            put("appVersion", appVersion)
        }
        val req = Request.Builder()
            .url("$root/v1/devices/register")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (resp.code == 409) {
                return@withContext RegisterApiOutcome.AlreadyRegistered409
            }
            if (!resp.isSuccessful) {
                throw IOException("设备注册失败 (HTTP ${resp.code}): ${raw.take(120)}")
            }
            val data = JSONObject(raw).optJSONObject("data") ?: throw IOException("缺少注册 data")
            val token = data.optCleanString("deviceToken")
            if (token.isBlank()) throw IOException("服务端未返回 deviceToken")
            RegisterApiOutcome.Success(token)
        }
    }

    suspend fun createRecoveryChallenge(baseUrl: String, deviceId: String): String = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply { put("deviceId", deviceId) }
        val req = Request.Builder()
            .url("$root/v1/devices/recover-challenge")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("获取恢复挑战失败 (HTTP ${resp.code}): ${raw.take(120)}")
            val data = JSONObject(raw).optJSONObject("data") ?: throw IOException("缺少 challenge data")
            data.optCleanString("challenge").ifBlank { throw IOException("空 challenge") }
        }
    }

    suspend fun recoverDeviceToken(
        baseUrl: String,
        deviceId: String,
        challenge: String,
        signature: String
    ): String = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply {
            put("deviceId", deviceId)
            put("challenge", challenge)
            put("signature", signature)
        }
        val req = Request.Builder()
            .url("$root/v1/devices/recover-token")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("恢复设备凭证失败 (HTTP ${resp.code}): ${raw.take(120)}")
            val data = JSONObject(raw).optJSONObject("data") ?: throw IOException("缺少恢复 data")
            data.optCleanString("deviceToken").ifBlank { throw IOException("空 deviceToken") }
        }
    }

    suspend fun fetchPendingClientTools(
        baseUrl: String,
        deviceToken: String,
        sessionId: String
    ): List<IncomingClientToolCall> = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val req = Request.Builder()
            .url("$root/v1/search/client-tools/pending?sessionId=${URLEncoder.encode(sessionId, "UTF-8")}")
            .header("Authorization", "Bearer $deviceToken")
            .get()
            .build()
        restClient.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) return@withContext emptyList()
            val raw = resp.body?.string().orEmpty()
            val calls = JSONObject(raw).optJSONObject("data")?.optJSONArray("calls") ?: return@withContext emptyList()
            buildList {
                for (i in 0 until calls.length()) {
                    val obj = calls.optJSONObject(i) ?: continue
                    val cid = obj.optCleanString("callId")
                    if (cid.isBlank()) continue
                    add(
                        IncomingClientToolCall(
                            callId = cid,
                            stepId = obj.optCleanString("stepId"),
                            sessionId = obj.optCleanString("sessionId").ifBlank { sessionId },
                            capabilityId = obj.optCleanString("capabilityId"),
                            schemaVersion = obj.optCleanString("schemaVersion").ifBlank { "1.0" },
                            args = obj.optJSONObject("args") ?: JSONObject(),
                            state = obj.optCleanString("state").ifBlank { "DISPATCHED" },
                            clientStateSeq = obj.optLong("clientStateSeq", 0L)
                        )
                    )
                }
            }
        }
    }

    private fun parseAdjudicationResponse(raw: String): ServerAdjudicationResponse {
        val data = JSONObject(raw).optJSONObject("data") ?: JSONObject(raw)
        return ServerAdjudicationResponse(
            accepted = data.optBoolean("accepted", false),
            transitioned = data.optBoolean("transitioned", false),
            authoritativeState = data.optCleanString("authoritativeState").ifBlank { "FAILED" },
            authoritativeSeq = data.optLong("authoritativeSeq", 0L),
            winner = data.optCleanString("winner").takeIf { it.isNotBlank() },
            reason = data.optCleanString("reason").takeIf { it.isNotBlank() }
        )
    }

    suspend fun ackClientTool(
        baseUrl: String,
        deviceToken: String,
        callId: String,
        sessionId: String,
        clientStateSeq: Long,
        queued: Boolean
    ): ServerAdjudicationResponse = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply {
            put("sessionId", sessionId)
            put("clientStateSeq", clientStateSeq)
            put("queued", queued)
        }
        val req = Request.Builder()
            .url("$root/v1/search/client-tools/${URLEncoder.encode(callId, "UTF-8")}/ack")
            .header("Authorization", "Bearer $deviceToken")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("ACK 失败 (HTTP ${resp.code}): ${raw.take(120)}")
            parseAdjudicationResponse(raw)
        }
    }

    suspend fun updateClientToolState(
        baseUrl: String,
        deviceToken: String,
        callId: String,
        sessionId: String,
        state: String,
        clientStateSeq: Long,
        heartbeat: Boolean = false
    ): ServerAdjudicationResponse = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply {
            put("sessionId", sessionId)
            put("state", state)
            put("clientStateSeq", clientStateSeq)
            put("heartbeat", heartbeat)
        }
        val req = Request.Builder()
            .url("$root/v1/search/client-tools/${URLEncoder.encode(callId, "UTF-8")}/state")
            .header("Authorization", "Bearer $deviceToken")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("STATE 上报失败 (HTTP ${resp.code}): ${raw.take(120)}")
            parseAdjudicationResponse(raw)
        }
    }

    suspend fun submitClientToolResult(
        baseUrl: String,
        deviceToken: String,
        callId: String,
        sessionId: String,
        resultStatus: String,
        errorCode: String?,
        payload: JSONObject
    ): ServerAdjudicationResponse = withContext(Dispatchers.IO) {
        val root = normalizeBaseUrl(baseUrl)
        val body = JSONObject().apply {
            put("sessionId", sessionId)
            put("resultStatus", resultStatus)
            if (!errorCode.isNullOrBlank()) put("errorCode", errorCode)
            put("payload", payload)
        }
        val req = Request.Builder()
            .url("$root/v1/search/client-tools/${URLEncoder.encode(callId, "UTF-8")}/result")
            .header("Authorization", "Bearer $deviceToken")
            .post(body.toString().toRequestBody(jsonMediaType))
            .build()
        restClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (resp.code == 404 || resp.code == 410) {
                return@withContext ServerAdjudicationResponse(
                    accepted = false,
                    transitioned = false,
                    authoritativeState = "FAILED",
                    winner = "deadline_enforcer"
                )
            }
            if (!resp.isSuccessful) throw IOException("RESULT 回传失败 (HTTP ${resp.code}): ${raw.take(120)}")
            parseAdjudicationResponse(raw)
        }
    }
}
