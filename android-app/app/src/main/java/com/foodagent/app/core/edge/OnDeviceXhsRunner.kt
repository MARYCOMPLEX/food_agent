package com.foodagent.app.core.edge

import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap

/**
 * Abstraction over `IsolatedWebViewEngine` enabling deterministic JVM unit testing
 * of XHS & Dianping runners without Robolectric or headless Chromium.
 */
interface WebViewExtractionDriver {
    suspend fun extract(
        callId: String,
        platform: String,
        targetUrl: String,
        extractScriptJs: String,
        onAwaitingUser: suspend (reason: String) -> Unit,
        onResumedRunning: suspend () -> Unit
    ): WebViewExtractionResult
}

class LiveWebViewExtractionDriver(
    private val engine: IsolatedWebViewEngine
) : WebViewExtractionDriver {
    override suspend fun extract(
        callId: String,
        platform: String,
        targetUrl: String,
        extractScriptJs: String,
        onAwaitingUser: suspend (reason: String) -> Unit,
        onResumedRunning: suspend () -> Unit
    ): WebViewExtractionResult {
        return engine.runIsolatedExtraction(
            callId = callId,
            platform = platform,
            targetUrl = targetUrl,
            extractScriptJs = extractScriptJs,
            onAwaitingUser = onAwaitingUser,
            onResumedRunning = onResumedRunning
        )
    }
}

/**
 * On-device Xiaohongshu adapter (M2) running inside `IsolatedWebViewEngine` under
 * gentle serial rate-limiting (`maxConcurrency = 1`), strict public-field whitelist,
 * local L0 TTL cache, honest `ok_empty` vs `unavailable(PARSER_EMPTY)` separation,
 * and interactive login/slider challenge promotion.
 */
class OnDeviceXhsRunner(
    private val driver: WebViewExtractionDriver,
    private val rateLimiter: PlatformGentleRateLimiter = PlatformGentleRateLimiter()
) : EdgeCapabilityRunner {

    override val supportedCapabilities: Set<String> = setOf(
        "xhs.notes.search",
        "xhs.comments.search"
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
            ?: return EdgeToolExecutionOutput("error", "XHS_MISSING_QUERY_OR_NOTE_ID")
        val resolvedCallId = callbacks.callId.ifBlank { "xhs_${System.currentTimeMillis()}" }
        val script = buildExtractScript(capabilityId, resolvedCallId)

        val extracted = rateLimiter.withSerialGentlePermit("xhs") {
            driver.extract(
                callId = resolvedCallId,
                platform = "xhs",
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
                val sanitized = sanitizePublicXhsPayload(capabilityId, args, extracted.payload)
                val hasData = (sanitized.optJSONArray("notes")?.length() ?: 0) > 0 ||
                    (sanitized.optJSONArray("comments")?.length() ?: 0) > 0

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
                    // Honest parser failure: zero extracted items without explicit platform empty marker.
                    // Never fake ok_empty or poison L0 cache!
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
            "xhs.notes.search" -> {
                val kw = args.optString("keyword").ifBlank { args.optString("query") }.trim()
                if (kw.isEmpty()) return null
                "https://www.xiaohongshu.com/search_result?keyword=${URLEncoder.encode(kw, "UTF-8")}&source=web_search_result_notes"
            }
            "xhs.comments.search" -> {
                val noteId = args.optString("note_id").ifBlank { args.optString("noteId") }.trim()
                if (noteId.isEmpty()) return null
                "https://www.xiaohongshu.com/explore/${URLEncoder.encode(noteId, "UTF-8")}"
            }
            else -> null
        }
    }

    private fun sanitizePublicXhsPayload(
        capabilityId: String,
        args: JSONObject,
        raw: JSONObject
    ): JSONObject {
        val collectedAt = Instant.now().toString()
        val city = args.optString("city").trim()
        val out = JSONObject().apply {
            put("source_channel", "android_edge_xhs_webview")
            put("collected_at", collectedAt)
            if (city.isNotEmpty()) put("city", city)
        }
        if (capabilityId == "xhs.notes.search") {
            val rawNotes = raw.optJSONArray("notes") ?: JSONArray()
            val cleanNotes = JSONArray()
            for (i in 0 until rawNotes.length()) {
                val n = rawNotes.optJSONObject(i) ?: continue
                val title = n.optString("title").trim()
                val text = n.optString("sanitized_text").ifBlank { n.optString("desc") }.trim()
                if (title.isEmpty() && text.isEmpty()) continue
                cleanNotes.put(
                    JSONObject().apply {
                        put("note_id", n.optString("note_id").ifBlank { "xhs_$i" })
                        put("city", city)
                        put("title", title.take(180))
                        put("sanitized_text", text.take(1200))
                        put("collected_at", collectedAt)
                    }
                )
                if (cleanNotes.length() >= 12) break
            }
            out.put("notes", cleanNotes)
        } else {
            val rawComments = raw.optJSONArray("comments") ?: JSONArray()
            val cleanComments = JSONArray()
            for (i in 0 until rawComments.length()) {
                val c = rawComments.optJSONObject(i) ?: continue
                val content = c.optString("content").trim()
                if (content.isEmpty()) continue
                cleanComments.put(
                    JSONObject().apply {
                        put("content", content.take(400))
                        put("like_count", c.optInt("like_count", 0))
                        put("collected_at", collectedAt)
                    }
                )
                if (cleanComments.length() >= 30) break
            }
            out.put("note_id", args.optString("note_id").ifBlank { args.optString("noteId") })
            out.put("comments", cleanComments)
        }
        return out
    }

    companion object {
        // Read-only DOM extraction with bounded SPA hydration polling (up to 4s), explicit empty
        // marker detection, and callId echoing over WebViewCompat WebMessageListener bridge.
        // Never reads document.cookie or localStorage tokens!
        fun buildExtractScript(capabilityId: String, callId: String): String {
            val quotedCallId = JSONObject.quote(callId)
            return if (capabilityId == "xhs.notes.search") {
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
                      var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
                      var needAuth = !!document.querySelector('.login-container, .captcha-container, [class*="captcha"]') ||
                        bodyText.indexOf('登录后查看') !== -1 || bodyText.indexOf('安全验证') !== -1 || bodyText.indexOf('请完成验证') !== -1;
                      if (needAuth) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'challenge_required', reason: '小红书需要登录或完成滑块验证' }));
                        return;
                      }
                      var cards = Array.from(document.querySelectorAll('section.note-item, a[href*="/explore/"]')).slice(0, 12);
                      var notes = cards.map(function(el, idx) {
                        var link = el.tagName === 'A' ? el : el.querySelector('a[href*="/explore/"]');
                        var href = link ? (link.getAttribute('href') || '') : '';
                        var m = href.match(/explore\/([a-zA-Z0-9]+)/);
                        var titleEl = el.querySelector('.title, span');
                        return {
                          note_id: m ? m[1] : ('xhs_dom_' + idx),
                          title: (titleEl ? titleEl.innerText : el.innerText || '').trim().slice(0, 160),
                          sanitized_text: (el.innerText || '').trim().slice(0, 400)
                        };
                      }).filter(function(n) { return n.title.length > 0; });
                      if (notes.length > 0) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', notes: notes, explicit_empty: false }));
                        return;
                      }
                      var hasEmptyMarker = !!document.querySelector('.empty-container, .no-result, [class*="empty-state"]') ||
                        bodyText.indexOf('没有找到相关笔记') !== -1 || bodyText.indexOf('暂无相关内容') !== -1 || bodyText.indexOf('换个关键词试试') !== -1;
                      if (hasEmptyMarker) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', notes: [], explicit_empty: true }));
                        return;
                      }
                      if (attempts < MAX_ATTEMPTS) {
                        setTimeout(poll, 400);
                      } else {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', notes: [], explicit_empty: false, parser_empty: true }));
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
                      var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
                      var needAuth = !!document.querySelector('.login-container, .captcha-container, [class*="captcha"]') ||
                        bodyText.indexOf('登录后查看') !== -1 || bodyText.indexOf('安全验证') !== -1;
                      if (needAuth) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'challenge_required', reason: '小红书评论区需要登录或安全验证' }));
                        return;
                      }
                      var items = Array.from(document.querySelectorAll('.comment-item, [class*="comment"] .content')).slice(0, 25);
                      var comments = items.map(function(el) {
                        return { content: (el.innerText || '').trim().slice(0, 360), like_count: 0 };
                      }).filter(function(c) { return c.content.length > 0; });
                      if (comments.length > 0) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', comments: comments, explicit_empty: false }));
                        return;
                      }
                      var hasEmptyMarker = !!document.querySelector('.no-comments, .empty-container, [class*="no-comment"]') ||
                        bodyText.indexOf('还没有评论') !== -1 || bodyText.indexOf('暂无评论') !== -1 || bodyText.indexOf('抢沙发') !== -1;
                      if (hasEmptyMarker) {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', comments: [], explicit_empty: true }));
                        return;
                      }
                      if (attempts < MAX_ATTEMPTS) {
                        setTimeout(poll, 400);
                      } else {
                        bridge.postMessage(JSON.stringify({ callId: CALL_ID, type: 'extraction_result', comments: [], explicit_empty: false, parser_empty: true }));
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
