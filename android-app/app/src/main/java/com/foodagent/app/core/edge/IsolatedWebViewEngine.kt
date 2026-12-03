package com.foodagent.app.core.edge

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.TimeoutCancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap

data class ActiveWebViewChallenge(
    val callId: String,
    val platform: String,
    val platformLabel: String,
    val reason: String,
    val currentUrl: String,
    val bridgeIsolated: Boolean,
    val webView: WebView,
    val isPreviewDemo: Boolean = false
)

sealed interface WebViewExtractionResult {
    data class Success(val payload: JSONObject) : WebViewExtractionResult
    data class CancelledByUser(val reason: String = "USER_CANCELLED") : WebViewExtractionResult
    data class ChallengeTimeout(val reason: String = "USER_CHALLENGE_TIMEOUT") : WebViewExtractionResult
    data class Failed(val errorCode: String) : WebViewExtractionResult
}

/**
 * Dual-state isolated WebView engine for M2 (frozen v2.3 §2.5).
 *
 * Security & concurrency invariants:
 * - ZERO `@JavascriptInterface` registrations anywhere.
 * - Uses ONLY `WebViewCompat.addWebMessageListener` mounted ONCE at WebView creation with exact
 *   `allowedOriginRules`, plus double verification of `sourceOrigin` + `isMainFrame == true` in
 *   `WebMessageOriginGuard`. Chromium guarantees the JS bridge object is NEVER injected into
 *   non-allowlisted verification/login origins (`verify.meituan.com`, etc.), while returning to
 *   the business origin keeps the bridge immediately available without reload race conditions.
 * - Per-platform `Mutex` serializes calls within each platform WebView while allowing XHS and
 *   Dianping to execute concurrently with per-`callId` message routing and a challenge UI queue.
 * - Offscreen WebViews receive a real mobile viewport layout so SPA content hydrates properly.
 * - Uses the device's authentic WebView User-Agent (no hardcoded device spoof).
 * - Promotes the EXACT SAME live `WebView` instance into `PlatformChallengeSheet` so cookies,
 *   TLS/browser fingerprint, and DOM session remain intact across human slider takeover.
 */
class IsolatedWebViewEngine(
    private val appContext: Context
) {
    private val webViewsByPlatform = ConcurrentHashMap<String, WebView>()
    private val guardsByPlatform = ConcurrentHashMap<String, WebMessageOriginGuard>()
    private val bridgeAttachedByPlatform = ConcurrentHashMap<String, Boolean>()
    private val platformMutexes = ConcurrentHashMap<String, Mutex>()

    // Per-call message routing so concurrent XHS & Dianping calls never clobber each other
    private val receiversByCallId = ConcurrentHashMap<String, (JSONObject) -> Unit>()
    private val activeCallIdByPlatform = ConcurrentHashMap<String, String>()
    private val pageEventHandlersByPlatform = ConcurrentHashMap<String, (url: String, isChallengeRedirect: Boolean) -> Unit>()

    private val challengeLock = Any()
    private val challengeQueue = ArrayDeque<QueuedChallenge>()
    private var currentQueuedChallenge: QueuedChallenge? = null

    private val _activeChallenge = MutableStateFlow<ActiveWebViewChallenge?>(null)
    val activeChallenge: StateFlow<ActiveWebViewChallenge?> = _activeChallenge.asStateFlow()

    private data class QueuedChallenge(
        val uiModel: ActiveWebViewChallenge,
        val resumeSignal: CompletableDeferred<ChallengeUserAction>?
    )

    private enum class ExtractionPhase {
        LOADING_INITIAL,
        AWAITING_CHALLENGE,
        RESUMING_EXTRACTION,
        FINISHED
    }

    private enum class ChallengeUserAction {
        RESOLVED_RETURNED_TO_ORIGIN,
        USER_CLICKED_CONTINUE,
        USER_CLICKED_RETRY,
        USER_CANCELLED
    }

    fun guardFor(platform: String): WebMessageOriginGuard {
        return guardsByPlatform.computeIfAbsent(platform.lowercase()) {
            WebMessageOriginGuard.forPlatform(it)
        }
    }

    private fun mutexFor(platform: String): Mutex {
        return platformMutexes.computeIfAbsent(platform.lowercase()) { Mutex() }
    }

    /**
     * Loads `targetUrl` in the persistent isolated WebView for `platform`, runs `extractScriptJs`
     * ONLY on an allowlisted main frame, and seamlessly promotes the same WebView to the foreground
     * `PlatformChallengeSheet` if a slider/login challenge is encountered.
     */
    suspend fun runIsolatedExtraction(
        callId: String,
        platform: String,
        targetUrl: String,
        extractScriptJs: String,
        execTimeoutMs: Long = 30_000L,
        challengeTimeoutMs: Long = 75_000L,
        onAwaitingUser: suspend (reason: String) -> Unit,
        onResumedRunning: suspend () -> Unit
    ): WebViewExtractionResult {
        val normPlatform = platform.lowercase()
        val guard = guardFor(normPlatform)

        return mutexFor(normPlatform).withLock {
            activeCallIdByPlatform[normPlatform] = callId
            var phase = ExtractionPhase.LOADING_INITIAL
            val resultDeferred = CompletableDeferred<JSONObject>()
            val challengeDetected = CompletableDeferred<String>()
            val resumedDeferred = CompletableDeferred<JSONObject>()
            val resumeSignal = CompletableDeferred<ChallengeUserAction>()

            receiversByCallId[callId] = { json ->
                val msgType = json.optString("type")
                when (msgType) {
                    "challenge_required" -> {
                        if (phase == ExtractionPhase.LOADING_INITIAL && !challengeDetected.isCompleted) {
                            val reason = json.optString("reason").ifBlank { "检测到平台登录或安全验证" }
                            challengeDetected.complete(reason)
                        }
                    }
                    "extraction_result" -> {
                        if (phase == ExtractionPhase.LOADING_INITIAL && !resultDeferred.isCompleted) {
                            resultDeferred.complete(json)
                        } else if (phase == ExtractionPhase.RESUMING_EXTRACTION && !resumedDeferred.isCompleted) {
                            resumedDeferred.complete(json)
                        }
                    }
                }
            }

            try {
                val webView = withContext(Dispatchers.Main) {
                    pageEventHandlersByPlatform[normPlatform] = { url, isRedirectChallenge ->
                        val isolated = guard.shouldSuspendBridgeForUrl(url)
                        updateChallengeUrlIfMatching(callId, url, isolated)

                        when (phase) {
                            ExtractionPhase.LOADING_INITIAL -> {
                                if (isRedirectChallenge && !challengeDetected.isCompleted) {
                                    challengeDetected.complete(
                                        "平台触发安全验证 (${WebMessageOriginGuard.extractOriginFromUrl(url)})"
                                    )
                                } else if (!isolated && !resultDeferred.isCompleted) {
                                    webViewsByPlatform[normPlatform]?.evaluateJavascript(extractScriptJs, null)
                                }
                            }
                            ExtractionPhase.AWAITING_CHALLENGE -> {
                                // Detected clean return to allowlisted business origin after challenge!
                                if (!isolated && !WebMessageOriginGuard.isChallengeUrl(normPlatform, url)) {
                                    resumeSignal.complete(ChallengeUserAction.RESOLVED_RETURNED_TO_ORIGIN)
                                }
                            }
                            ExtractionPhase.RESUMING_EXTRACTION -> {
                                if (!isolated && !resumedDeferred.isCompleted) {
                                    webViewsByPlatform[normPlatform]?.evaluateJavascript(extractScriptJs, null)
                                }
                            }
                            ExtractionPhase.FINISHED -> Unit
                        }
                    }

                    getOrCreateWebViewOnMain(normPlatform, guard).also { wv ->
                        wv.loadUrl(targetUrl)
                    }
                }

                // Phase 1: Wait for either extraction result OR challenge detection
                val phase1 = runCatching {
                    withTimeout(execTimeoutMs) {
                        select<String> {
                            resultDeferred.onAwait { "result" }
                            challengeDetected.onAwait { "challenge" }
                        }
                    }
                }.getOrElse { exc ->
                    phase = ExtractionPhase.FINISHED
                    return@withLock if (exc is TimeoutCancellationException) {
                        WebViewExtractionResult.Failed("WEBVIEW_EXEC_TIMEOUT")
                    } else {
                        WebViewExtractionResult.Failed("WEBVIEW_${exc.javaClass.simpleName}")
                    }
                }

                if (phase1 == "result") {
                    phase = ExtractionPhase.FINISHED
                    return@withLock WebViewExtractionResult.Success(resultDeferred.await())
                }

                // Phase 2: Challenge detected -> Promote EXACT SAME live WebView to foreground PlatformChallengeSheet!
                val challengeReason = challengeDetected.await()
                phase = ExtractionPhase.AWAITING_CHALLENGE
                onAwaitingUser(challengeReason)

                withContext(Dispatchers.Main) {
                    val curUrl = webView.url ?: targetUrl
                    val isolated = guard.shouldSuspendBridgeForUrl(curUrl)
                    enqueueChallengeOnMain(
                        QueuedChallenge(
                            uiModel = ActiveWebViewChallenge(
                                callId = callId,
                                platform = normPlatform,
                                platformLabel = if (normPlatform.startsWith("xhs")) "小红书" else "大众点评",
                                reason = challengeReason,
                                currentUrl = curUrl,
                                bridgeIsolated = isolated,
                                webView = webView,
                                isPreviewDemo = false
                            ),
                            resumeSignal = resumeSignal
                        )
                    )
                }

                val userAction = try {
                    withTimeout(challengeTimeoutMs) { resumeSignal.await() }
                } catch (_: TimeoutCancellationException) {
                    dismissChallengeForCallOnMain(callId)
                    phase = ExtractionPhase.FINISHED
                    return@withLock WebViewExtractionResult.ChallengeTimeout("USER_CHALLENGE_TIMEOUT")
                }

                dismissChallengeForCallOnMain(callId)
                if (userAction == ChallengeUserAction.USER_CANCELLED) {
                    phase = ExtractionPhase.FINISHED
                    return@withLock WebViewExtractionResult.CancelledByUser("USER_CANCELLED")
                }

                // Phase 3: User completed verification -> transition back to RUNNING & resume extraction in place!
                phase = ExtractionPhase.RESUMING_EXTRACTION
                onResumedRunning()

                withContext(Dispatchers.Main) {
                    val currentUrl = webView.url.orEmpty()
                    if (userAction == ChallengeUserAction.USER_CLICKED_RETRY || guard.shouldSuspendBridgeForUrl(currentUrl)) {
                        webView.loadUrl(targetUrl)
                    } else {
                        webView.evaluateJavascript(extractScriptJs, null)
                    }
                }

                return@withLock try {
                    val resumedPayload = withTimeout(execTimeoutMs) { resumedDeferred.await() }
                    phase = ExtractionPhase.FINISHED
                    WebViewExtractionResult.Success(resumedPayload)
                } catch (_: TimeoutCancellationException) {
                    phase = ExtractionPhase.FINISHED
                    WebViewExtractionResult.Failed("WEBVIEW_POST_CHALLENGE_TIMEOUT")
                }
            } finally {
                phase = ExtractionPhase.FINISHED
                receiversByCallId.remove(callId)
                activeCallIdByPlatform.remove(normPlatform, callId)
                pageEventHandlersByPlatform.remove(normPlatform)
                dismissChallengeForCallOnMain(callId)
            }
        }
    }

    /**
     * Opens a real live WebView inside `PlatformChallengeSheet` for self-test / pre-login warm-up
     * so the user can pre-authenticate Xiaohongshu or Dianping or visually verify origin isolation.
     *
     * Safely refuses to clobber an active in-flight extraction on the same platform.
     */
    suspend fun openInteractiveSessionSheet(platform: String, initialUrl: String): Boolean {
        val normPlatform = platform.lowercase()
        if (activeCallIdByPlatform.containsKey(normPlatform)) {
            return false
        }
        val guard = guardFor(normPlatform)
        val demoCallId = "preview_${normPlatform}_${System.currentTimeMillis()}"
        withContext(Dispatchers.Main) {
            if (activeCallIdByPlatform.containsKey(normPlatform)) return@withContext
            pageEventHandlersByPlatform[normPlatform] = { url, _ ->
                val isolated = guard.shouldSuspendBridgeForUrl(url)
                updateChallengeUrlIfMatching(demoCallId, url, isolated)
            }
            val wv = getOrCreateWebViewOnMain(normPlatform, guard)
            val isolated = guard.shouldSuspendBridgeForUrl(initialUrl)
            wv.loadUrl(initialUrl)
            enqueueChallengeOnMain(
                QueuedChallenge(
                    uiModel = ActiveWebViewChallenge(
                        callId = demoCallId,
                        platform = normPlatform,
                        platformLabel = if (normPlatform.startsWith("xhs")) "小红书" else "大众点评",
                        reason = "可在此登录账号或完成滑块验证，凭证仅保存在本机 WebView 沙箱，绝不上传云端",
                        currentUrl = initialUrl,
                        bridgeIsolated = isolated,
                        webView = wv,
                        isPreviewDemo = true
                    ),
                    resumeSignal = null
                )
            )
        }
        return true
    }

    fun notifyUserContinue() {
        val active = synchronized(challengeLock) { currentQueuedChallenge } ?: return
        if (active.uiModel.isPreviewDemo) {
            dismissChallengeImmediate(active.uiModel.callId)
            return
        }
        active.resumeSignal?.complete(ChallengeUserAction.USER_CLICKED_CONTINUE)
    }

    fun notifyUserRetry() {
        val active = synchronized(challengeLock) { currentQueuedChallenge } ?: return
        if (active.uiModel.isPreviewDemo) {
            active.uiModel.webView.reload()
            return
        }
        active.resumeSignal?.complete(ChallengeUserAction.USER_CLICKED_RETRY)
    }

    fun notifyUserCancelled() {
        val active = synchronized(challengeLock) { currentQueuedChallenge } ?: return
        if (active.uiModel.isPreviewDemo) {
            dismissChallengeImmediate(active.uiModel.callId)
            return
        }
        active.resumeSignal?.complete(ChallengeUserAction.USER_CANCELLED)
    }

    /**
     * Releases all pooled WebViews and detaches `WebMessageListener` cleanly when ViewModel clears.
     */
    fun destroyAll() {
        synchronized(challengeLock) {
            currentQueuedChallenge?.resumeSignal?.complete(ChallengeUserAction.USER_CANCELLED)
            currentQueuedChallenge = null
            while (challengeQueue.isNotEmpty()) {
                challengeQueue.removeFirst().resumeSignal?.complete(ChallengeUserAction.USER_CANCELLED)
            }
            _activeChallenge.value = null
        }
        receiversByCallId.clear()
        activeCallIdByPlatform.clear()
        pageEventHandlersByPlatform.clear()

        val snapshot = webViewsByPlatform.entries.toList()
        webViewsByPlatform.clear()
        bridgeAttachedByPlatform.clear()

        val teardown = {
            snapshot.forEach { (_, wv) ->
                runCatching {
                    wv.stopLoading()
                    if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
                        WebViewCompat.removeWebMessageListener(wv, BRIDGE_NAME)
                    }
                    detachFromParent(wv)
                    wv.destroy()
                }
            }
        }
        if (android.os.Looper.myLooper() == android.os.Looper.getMainLooper()) {
            teardown()
        } else {
            android.os.Handler(android.os.Looper.getMainLooper()).post(teardown)
        }
    }

    private fun enqueueChallengeOnMain(entry: QueuedChallenge) {
        synchronized(challengeLock) {
            if (currentQueuedChallenge == null) {
                currentQueuedChallenge = entry
                _activeChallenge.value = entry.uiModel
            } else {
                // If current is only a preview demo and a real extraction needs user takeover, preempt demo
                val cur = currentQueuedChallenge
                if (cur != null && cur.uiModel.isPreviewDemo && !entry.uiModel.isPreviewDemo) {
                    detachFromParent(cur.uiModel.webView)
                    currentQueuedChallenge = entry
                    _activeChallenge.value = entry.uiModel
                } else {
                    challengeQueue.addLast(entry)
                }
            }
        }
    }

    private fun updateChallengeUrlIfMatching(callId: String, url: String, isolated: Boolean) {
        synchronized(challengeLock) {
            val cur = currentQueuedChallenge
            if (cur != null && cur.uiModel.callId == callId) {
                val updated = cur.uiModel.copy(currentUrl = url, bridgeIsolated = isolated)
                currentQueuedChallenge = cur.copy(uiModel = updated)
                _activeChallenge.value = updated
            }
        }
    }

    private suspend fun dismissChallengeForCallOnMain(callId: String) {
        withContext(Dispatchers.Main) {
            dismissChallengeImmediate(callId)
        }
    }

    private fun dismissChallengeImmediate(callId: String) {
        synchronized(challengeLock) {
            val cur = currentQueuedChallenge
            if (cur != null && cur.uiModel.callId == callId) {
                detachFromParent(cur.uiModel.webView)
                ensureOffscreenViewport(cur.uiModel.webView)
                if (cur.uiModel.isPreviewDemo && !activeCallIdByPlatform.containsKey(cur.uiModel.platform)) {
                    pageEventHandlersByPlatform.remove(cur.uiModel.platform)
                }
                val next = if (challengeQueue.isNotEmpty()) challengeQueue.removeFirst() else null
                currentQueuedChallenge = next
                _activeChallenge.value = next?.uiModel
            } else {
                challengeQueue.removeAll { it.uiModel.callId == callId }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun getOrCreateWebViewOnMain(
        platform: String,
        guard: WebMessageOriginGuard
    ): WebView {
        val existing = webViewsByPlatform[platform]
        if (existing != null) {
            attachBridgeOnceOnMain(platform, existing, guard)
            if (existing.parent == null && (existing.width == 0 || existing.height == 0)) {
                ensureOffscreenViewport(existing)
            }
            return existing
        }

        val wv = WebView(appContext).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            // Keep authentic device WebView User-Agent (no hardcoded Pixel 6 spoofing)
            CookieManager.getInstance().setAcceptCookie(true)
            CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
            webChromeClient = WebChromeClient()
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                    val url = request?.url?.toString().orEmpty()
                    // Block custom app scheme hijacks (xhsdiscover://, dianping://) inside sandboxed WebView
                    if (url.isNotEmpty() && !url.startsWith("https://") && !url.startsWith("http://")) {
                        return true
                    }
                    return false
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    val u = url.orEmpty()
                    val isChallenge = WebMessageOriginGuard.isChallengeUrl(platform, u)
                    pageEventHandlersByPlatform[platform]?.invoke(u, isChallenge)
                }
            }
        }

        // Give offscreen WebView a real mobile viewport so SPA virtual lists / IntersectionObservers hydrate!
        ensureOffscreenViewport(wv)
        webViewsByPlatform[platform] = wv
        // Permanent origin-allowlisted WebMessageListener mounted ONCE before first loadUrl!
        attachBridgeOnceOnMain(platform, wv, guard)
        return wv
    }

    private fun ensureOffscreenViewport(webView: WebView) {
        runCatching {
            val widthSpec = View.MeasureSpec.makeMeasureSpec(OFFSCREEN_VIEWPORT_WIDTH, View.MeasureSpec.EXACTLY)
            val heightSpec = View.MeasureSpec.makeMeasureSpec(OFFSCREEN_VIEWPORT_HEIGHT, View.MeasureSpec.EXACTLY)
            webView.measure(widthSpec, heightSpec)
            webView.layout(0, 0, OFFSCREEN_VIEWPORT_WIDTH, OFFSCREEN_VIEWPORT_HEIGHT)
        }
    }

    private fun attachBridgeOnceOnMain(platform: String, wv: WebView, guard: WebMessageOriginGuard) {
        if (bridgeAttachedByPlatform[platform] == true) return
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return

        runCatching {
            WebViewCompat.addWebMessageListener(
                wv,
                BRIDGE_NAME,
                guard.allowedMainOrigins
            ) { _: WebView, message: WebMessageCompat, sourceOrigin: Uri, isMainFrame: Boolean, _: JavaScriptReplyProxy ->
                val raw = message.data ?: return@addWebMessageListener
                when (val decision = guard.evaluateMessage(sourceOrigin.toString(), isMainFrame, raw)) {
                    is WebMessageGuardDecision.Accepted -> {
                        val payloadCallId = decision.payload.optString("callId").trim()
                        val targetCallId = payloadCallId.ifBlank { activeCallIdByPlatform[platform].orEmpty() }
                        if (targetCallId.isNotBlank()) {
                            receiversByCallId[targetCallId]?.invoke(decision.payload)
                        }
                    }
                    is WebMessageGuardDecision.Rejected -> {
                        // Silently dropped & counted by WebMessageOriginGuard (subframe / disallowed origin / credential leak)
                    }
                }
            }
            bridgeAttachedByPlatform[platform] = true
        }
    }

    companion object {
        const val BRIDGE_NAME = "FoodAgentEdgeBridge"
        private const val OFFSCREEN_VIEWPORT_WIDTH = 1080
        private const val OFFSCREEN_VIEWPORT_HEIGHT = 1920

        fun detachFromParent(webView: WebView) {
            (webView.parent as? ViewGroup)?.removeView(webView)
        }
    }
}
