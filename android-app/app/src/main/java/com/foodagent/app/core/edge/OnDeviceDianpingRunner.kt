package com.foodagent.app.core.edge

import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap

/**
 * On-device Dianping adapter (M2) running inside `IsolatedWebViewEngine` under
 * gentle serial rate-limiting (`maxConcurrency = 1`), strict public shop-profile whitelist
 * (stripping personal coupons / group-buy member discounts), local L0 TTL cache,
 * honest `ok_empty` vs `unavailable(PARSER_EMPTY)` separation, and Meituan/Dianping
 * slider verification promotion (`verify.meituan.com` origin-isolated from bridge).
 */
class OnDeviceDianpingRunner(
    private val driver: WebViewExtractionDriver,
    private val rateLimiter: PlatformGentleRateLimiter = PlatformGentleRateLimiter()
) : EdgeCapabilityRunner {

    override val supportedCapabilities: Set<String> = setOf(
        "dianping.shop.search",
        "dianping.shop.detail"
    )

    private data class CacheEntry(
        val resultStatus: String,
        val payload: JSONObject,
        val expiresAtMs: Long
    )

    private val l0Cache = ConcurrentHashMap<String, CacheEntry>()

    override suspend fun execute(
        capabilityId: String,
        schemaVersion: String,
        args: JSONObject,
        callbacks: EdgeExecutionCallbacks
    ): EdgeToolExecutionOutput {
        if (capabilityId !in supportedCapabilities) {
            return EdgeToolExecutionOutput("unavailable", "EXECUTOR_UNAVAILABLE")
        }

        val cacheKey = "$capabilityId:$schemaVersion:${args.toString()}"
        val now = System.currentTimeMillis()
        l0Cache[cacheKey]?.let { cached ->
            if (cached.expiresAtMs > now) {
                val cloned = JSONObject(cached.payload.toString()).put("edge_l0_cache_hit", true)
                return EdgeToolExecutionOutput(
                    resultStatus = cached.resultStatus,
                    payload = cloned
                )
            }
        }

        val targetUrl = buildTargetUrl(capabilityId, args)
            ?: return EdgeToolExecutionOutput("error", "DIANPING_MISSING_QUERY_OR_SHOP_ID")
        val resolvedCallId = callbacks.callId.ifBlank { "dp_${System.currentTimeMillis()}" }
        val script = buildExtractScript(capabilityId, resolvedCallId)

        val extracted = rateLimiter.withSerialGentlePermit("dianping") {
            driver.extract(
                callId = resolvedCallId,
                platform = "dianping",
                targetUrl = targetUrl,
                extractScriptJs = script,
                onAwaitingUser = callbacks.onAwaitingUser,
                onResumedRunning = callbacks.onResumedRunning
            )
        }

        return when (extracted) {
            is WebViewExtractionResult.CancelledByUser -> EdgeToolExecutionOutput(
                resultStatus = "cancelled",
                errorCode = "USER_CANCELLED"
            )
            is WebViewExtractionResult.ChallengeTimeout -> EdgeToolExecutionOutput(
                resultStatus = "timeout",
                errorCode = "USER_CHALLENGE_TIMEOUT"
            )
            is WebViewExtractionResult.Failed -> EdgeToolExecutionOutput(
                resultStatus = "error",
                errorCode = extracted.errorCode
            )
            is WebViewExtractionResult.Success -> {
                val leaked = EdgePayloadSanitizer.findForbiddenKey(extracted.payload)
                if (leaked != null) {
                    return EdgeToolExecutionOutput(
                        resultStatus = "error",
                        errorCode = "BLOCKED_FORBIDDEN_CREDENTIAL_$leaked"
                    )
                }
                val explicitEmpty = extracted.payload.optBoolean("explicit_empty", false)
                val sanitized = sanitizePublicShopPayload(capabilityId, args, extracted.payload)
                val hasData = (sanitized.optJSONArray("shops")?.length() ?: 0) > 0 ||
                    sanitized.optString("name").isNotBlank()

                if (hasData) {
                    l0Cache[cacheKey] = CacheEntry(
                        resultStatus = "ok_with_data",
                        payload = JSONObject(sanitized.toString()),
                        expiresAtMs = System.currentTimeMillis() + 5 * 60 * 1000L
                    )
                    EdgeToolExecutionOutput(
                        resultStatus = "ok_with_data",
                        payload = sanitized
                    )
                } else if (explicitEmpty) {
                    sanitized.put("explicit_empty", true)
                    l0Cache[cacheKey] = CacheEntry(
                        resultStatus = "ok_empty",
                        payload = JSONObject(sanitized.toString()),
                        expiresAtMs = System.currentTimeMillis() + 2 * 60 * 1000L
                    )
                    EdgeToolExecutionOutput(
                        resultStatus = "ok_empty",
                        payload = sanitized
                    )
                } else {
                    // Honest parser failure: never mask selector drift / blank DOM as ok_empty!
                    sanitized.put("parser_empty", true)
                    EdgeToolExecutionOutput(
                        resultStatus = "unavailable",
                        errorCode = "PARSER_EMPTY",
                        payload = sanitized
                    )
                }
            }
        }
    }

    private fun buildTargetUrl(capabilityId: String, args: JSONObject): String? {
        return when (capabilityId) {
            "dianping.shop.search" -> {
                val kw = args.optString("keyword").ifBlank { args.optString("shop_name") }.trim()
                if (kw.isEmpty()) return null
                "https://m.dianping.com/shoplist/search?keyword=${URLEncoder.encode(kw, "UTF-8")}"
            }
            "dianping.shop.detail" -> {
                val shopId = args.optString("shop_id").ifBlank { args.optString("shopId") }.trim()
                if (shopId.isEmpty()) return null
                "https://m.dianping.com/shop/${URLEncoder.encode(shopId, "UTF-8")}"
            }
            else -> null
        }
    }

    /**
     * Strict public shop-profile field whitelist (v2.3 §2.4):
     * keeps ONLY shop_id, name, city, address, opening_hours, public_rating, avg_price, collected_at;
     * drops personal coupons, group-buy member deals, and any account metadata.
     */
    private fun sanitizePublicShopPayload(
        capabilityId: String,
        args: JSONObject,
        raw: JSONObject
    ): JSONObject {
        val collectedAt = Instant.now().toString()
        val city = args.optString("city").trim()
        val out = JSONObject().apply {
            put("source_channel", "android_edge_dianping_webview")
            put("collected_at", collectedAt)
            if (city.isNotEmpty()) put("city", city)
        }
        if (capabilityId == "dianping.shop.search") {
            val rawShops = raw.optJSONArray("shops") ?: JSONArray()
            val cleanShops = JSONArray()
            for (i in 0 until rawShops.length()) {
                val s = rawShops.optJSONObject(i) ?: continue
                val name = s.optString("name").trim()
                if (name.isEmpty()) continue
                cleanShops.put(
                    JSONObject().apply {
                        put("shop_id", s.optString("shop_id"))
                        put("name", name.take(120))
                        put("city", city)
                        put("address", s.optString("address").trim().take(200))
                        put("opening_hours", s.optString("opening_hours").trim().take(120))
                        if (s.has("public_rating")) put("public_rating", s.optDouble("public_rating"))
                        put("avg_price", s.optString("avg_price").trim().take(40))
                        put("collected_at", collectedAt)
                    }
                )
                if (cleanShops.length() >= 10) break
            }
            out.put("shops", cleanShops)
        } else {
            out.put("shop_id", args.optString("shop_id").ifBlank { raw.optString("shop_id") })
            out.put("name", raw.optString("name").trim().take(120))
            out.put("address", raw.optString("address").trim().take(200))
            out.put("opening_hours", raw.optString("opening_hours").trim().take(120))
            if (raw.has("public_rating")) out.put("public_rating", raw.optDouble("public_rating"))
            out.put("avg_price", raw.optString("avg_price").trim().take(40))
        }
        return out
    }

    companion object {
        fun buildExtractScript(capabilityId: String, callId: String): String {
            val quotedCallId = JSONObject.quote(callId)
            return if (capabilityId == "dianping.shop.search") {
                """
                (function() {
                  var CALL_ID = $quotedCallId;
                  var bridge = window.${IsolatedWebViewEngine.BRIDGE_NAME};
                  if (!bridge || typeof bridge.postMessage !== 'function') return;
                  var attempts = 0;
                  var MAX_ATTEMPTS = 10;
                  function poll() {
                    try {
                      attempts += 1;
                      var text = (document.body && document.body.innerText) ? document.body.innerText : '';
                      if (text.indexOf('拖动滑块') !== -1 || text.indexOf('安全验证') !== -1 || text.indexOf('请完成验证') !== -1 || location.hostname.indexOf('verify') !== -1) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'challenge_required', reason: '大众点评触发滑块安全验证' }));
                        return;
                      }
                      var rows = Array.from(document.querySelectorAll('a[href*="/shop/"], .shop-item')).slice(0, 10);
                      var shops = rows.map(function(el, idx) {
                        var href = el.getAttribute('href') || '';
                        var m = href.match(/shop\/([a-zA-Z0-9]+)/);
                        var title = (el.querySelector('.shop-name, h3, .title') || el).innerText || '';
                        return {
                          shop_id: m ? m[1] : ('dp_dom_' + idx),
                          name: title.trim().slice(0, 100),
                          address: '',
                          opening_hours: '',
                          avg_price: ''
                        };
                      }).filter(function(s) { return s.name.length > 0; });
                      if (shops.length > 0) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', shops: shops, explicit_empty: false }));
                        return;
                      }
                      var hasEmptyMarker = !!document.querySelector('.empty-list, .no-result, [class*="empty-state"]') ||
                        text.indexOf('没有找到相关商户') !== -1 || text.indexOf('暂无相关商户') !== -1 || text.indexOf('暂未找到') !== -1;
                      if (hasEmptyMarker) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', shops: [], explicit_empty: true }));
                        return;
                      }
                      if (attempts < MAX_ATTEMPTS) {
                        setTimeout(poll, 400);
                      } else {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', shops: [], explicit_empty: false, parser_empty: true }));
                      }
                    } catch (e) {}
                  }
                  poll();
                })();
                """.trimIndent()
            } else {
                """
                (function() {
                  var CALL_ID = $quotedCallId;
                  var bridge = window.${IsolatedWebViewEngine.BRIDGE_NAME};
                  if (!bridge || typeof bridge.postMessage !== 'function') return;
                  var attempts = 0;
                  var MAX_ATTEMPTS = 10;
                  function poll() {
                    try {
                      attempts += 1;
                      var text = (document.body && document.body.innerText) ? document.body.innerText : '';
                      if (text.indexOf('拖动滑块') !== -1 || text.indexOf('安全验证') !== -1 || text.indexOf('请完成验证') !== -1 || location.hostname.indexOf('verify') !== -1) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'challenge_required', reason: '大众点评详情页触发滑块验证' }));
                        return;
                      }
                      var nameEl = document.querySelector('h1, .shop-name, .shopName');
                      var addrEl = document.querySelector('.address, .shop-address, [class*="address"]');
                      var hoursEl = document.querySelector('.business-hours, [class*="hours"], [class*="openTime"]');
                      var name = nameEl ? nameEl.innerText.trim().slice(0, 120) : '';
                      if (name.length > 0) {
                        bridge.postMessage(JSON.stringify({
                          callId: CALL_ID,
                          type: 'extraction_result',
                          name: name,
                          address: addrEl ? addrEl.innerText.trim().slice(0, 200) : '',
                          opening_hours: hoursEl ? hoursEl.innerText.trim().slice(0, 120) : '',
                          explicit_empty: false
                        }));
                        return;
                      }
                      var hasEmptyMarker = text.indexOf('该商户不存在') !== -1 || text.indexOf('商户已关闭') !== -1 || text.indexOf('已歇业') !== -1;
                      if (hasEmptyMarker) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', name: '', explicit_empty: true }));
                        return;
                      }
                      if (attempts < MAX_ATTEMPTS) {
                        setTimeout(poll, 400);
                      } else {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', name: '', explicit_empty: false, parser_empty: true }));
                      }
                    } catch (e) {}
                  }
                  poll();
                })();
                """.trimIndent()
            }
        }
    }
}
