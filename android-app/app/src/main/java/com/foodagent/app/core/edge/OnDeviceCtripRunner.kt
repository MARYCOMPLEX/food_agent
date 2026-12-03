package com.foodagent.app.core.edge

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

data class EdgeToolExecutionOutput(
    val resultStatus: String, // "ok_with_data" | "ok_empty" | "unavailable" | "error" | "cancelled" | "timeout"
    val errorCode: String? = null,
    val payload: JSONObject = JSONObject()
)

data class EdgeExecutionCallbacks(
    val callId: String = "",
    val onAwaitingUser: suspend (reason: String) -> Unit = {},
    val onResumedRunning: suspend () -> Unit = {}
)

interface EdgeCapabilityRunner {
    val supportedCapabilities: Set<String>
    suspend fun execute(
        capabilityId: String,
        schemaVersion: String,
        args: JSONObject,
        callbacks: EdgeExecutionCallbacks = EdgeExecutionCallbacks()
    ): EdgeToolExecutionOutput
}

/**
 * Outbound credential leak circuit-breaker (v2.3 §2.5).
 * Rejects any edge payload containing cookie/session/token keys before it leaves the phone.
 */
object EdgePayloadSanitizer {
    private val forbiddenKeys = setOf(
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
        "a1"
    )

    fun findForbiddenKey(obj: Any?): String? {
        when (obj) {
            is JSONObject -> {
                val keys = obj.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    if (key.trim().lowercase() in forbiddenKeys) return key.trim().lowercase()
                    val nested = findForbiddenKey(obj.opt(key))
                    if (nested != null) return nested
                }
            }
            is JSONArray -> {
                for (i in 0 until obj.length()) {
                    val nested = findForbiddenKey(obj.opt(i))
                    if (nested != null) return nested
                }
            }
        }
        return null
    }
}

/**
 * Pure-Kotlin OkHttp runner for honest Ctrip hotel name/ID autocomplete (`ctrip.hotel.suggest`).
 *
 * P1 #8 & #9 honesty invariants:
 * - Advertises ONLY `ctrip.hotel.suggest` (autocomplete names/IDs; NO room prices or live availability).
 * - Full room-rate search (`ctrip.hotel.search`) stays on the 21-tool cloud Ctrip MCP until implemented.
 * - Unimplemented capabilities (`ctrip.hotel.reviews`, `ctrip.hotel.search`) return
 *   `unavailable(NOT_IMPLEMENTED)` — NEVER fake `ok_empty`!
 */
class OnDeviceCtripRunner(
    private val httpClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()
) : EdgeCapabilityRunner {

    override val supportedCapabilities: Set<String> = setOf(
        "ctrip.hotel.suggest"
    )

    private data class CacheEntry(val payload: JSONObject, val expiresAtMs: Long)
    private val l0Cache = ConcurrentHashMap<String, CacheEntry>()

    override suspend fun execute(
        capabilityId: String,
        schemaVersion: String,
        args: JSONObject,
        callbacks: EdgeExecutionCallbacks
    ): EdgeToolExecutionOutput = withContext(Dispatchers.IO) {
        if (capabilityId != "ctrip.hotel.suggest") {
            return@withContext EdgeToolExecutionOutput(
                resultStatus = "unavailable",
                errorCode = "NOT_IMPLEMENTED"
            )
        }

        val cacheKey = "$capabilityId:$schemaVersion:${args.toString()}"
        val now = System.currentTimeMillis()
        l0Cache[cacheKey]?.let { cached ->
            if (cached.expiresAtMs > now) {
                val cloned = JSONObject(cached.payload.toString()).put("edge_l0_cache_hit", true)
                return@withContext EdgeToolExecutionOutput(
                    resultStatus = if (cloned.optJSONArray("items")?.length() ?: 0 > 0) "ok_with_data" else "ok_empty",
                    payload = cloned
                )
            }
        }

        val result = suggestCtripHotelsAnonymous(args)
        if (result.resultStatus == "ok_with_data" || result.resultStatus == "ok_empty") {
            l0Cache[cacheKey] = CacheEntry(
                payload = JSONObject(result.payload.toString()),
                expiresAtMs = now + 5 * 60 * 1000L
            )
        }
        result
    }

    private fun suggestCtripHotelsAnonymous(args: JSONObject): EdgeToolExecutionOutput {
        val city = args.optString("city").ifBlank { args.optString("keyword") }.trim()
        val keyword = args.optString("keyword").trim()

        if (city.isBlank() && keyword.isBlank()) {
            return EdgeToolExecutionOutput(resultStatus = "error", errorCode = "MISSING_CITY_OR_KEYWORD")
        }

        val queryText = URLEncoder.encode(if (keyword.isNotBlank()) "$city $keyword" else city, "UTF-8")
        val url = "https://m.ctrip.com/restapi/h5api/globalsearch/search?action=autocomplete&source=globalonline&keyword=$queryText&t=${System.currentTimeMillis()}"
        return runCatching {
            val req = Request.Builder()
                .url(url)
                .header("Accept", "application/json")
                .get()
                .build()

            httpClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) {
                    return EdgeToolExecutionOutput(
                        resultStatus = "error",
                        errorCode = "CTRIP_HTTP_${resp.code}"
                    )
                }
                val raw = resp.body?.string().orEmpty()
                val json = JSONObject(raw)
                val rawData = json.optJSONArray("data")
                    ?: return EdgeToolExecutionOutput(
                        resultStatus = "unavailable",
                        errorCode = "PARSER_EMPTY"
                    )
                val hotels = JSONArray()
                for (i in 0 until rawData.length()) {
                    val item = rawData.optJSONObject(i) ?: continue
                    val type = item.optString("type").lowercase()
                    if (type.contains("hotel") || type.isBlank()) {
                        hotels.put(
                            JSONObject().apply {
                                put("hotel_id", item.optString("id").ifBlank { item.optString("url") })
                                put("hotel_name", item.optString("word").ifBlank { item.optString("name") })
                                put("district", item.optString("districtName"))
                                put("city", city)
                                put("price_scope", "public_anonymous")
                                put("collected_at", Instant.now().toString())
                            }
                        )
                    }
                    if (hotels.length() >= 8) break
                }
                val outPayload = JSONObject().apply {
                    put("items", hotels)
                    put("price_scope", "public_anonymous")
                    put("source_channel", "android_edge_ctrip_suggest_okhttp")
                    put("collected_at", Instant.now().toString())
                }
                EdgeToolExecutionOutput(
                    resultStatus = if (hotels.length() > 0) "ok_with_data" else "ok_empty",
                    payload = outPayload
                )
            }
        }.getOrElse { exc ->
            EdgeToolExecutionOutput(
                resultStatus = "error",
                errorCode = "CTRIP_NETWORK_${exc.javaClass.simpleName}"
            )
        }
    }
}
