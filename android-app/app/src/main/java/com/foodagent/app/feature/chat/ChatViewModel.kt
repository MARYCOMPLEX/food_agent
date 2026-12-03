package com.foodagent.app.feature.chat

import android.Manifest
import android.annotation.SuppressLint
import android.app.Application
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.CancellationSignal
import android.os.Looper
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.foodagent.app.BuildConfig
import com.foodagent.app.core.edge.ActiveWebViewChallenge
import com.foodagent.app.core.edge.CallLedgerStore
import com.foodagent.app.core.edge.DeviceAuthStore
import com.foodagent.app.core.edge.DeviceCredentials
import com.foodagent.app.core.edge.EdgeToolTransport
import com.foodagent.app.core.edge.IncomingClientToolCall
import com.foodagent.app.core.edge.IsolatedWebViewEngine
import com.foodagent.app.core.edge.LiveWebViewExtractionDriver
import com.foodagent.app.core.edge.OnDeviceCtripRunner
import com.foodagent.app.core.edge.OnDeviceDianpingRunner
import com.foodagent.app.core.edge.OnDeviceToolRouter
import com.foodagent.app.core.edge.OnDeviceXhsRunner
import com.foodagent.app.core.edge.ServerAdjudicationResponse
import com.foodagent.app.core.model.AppConfig
import com.foodagent.app.core.model.ChatMessage
import com.foodagent.app.core.model.ConnectorBadge
import com.foodagent.app.core.model.MessageRole
import com.foodagent.app.core.model.PinnedShop
import com.foodagent.app.core.model.RestaurantCard
import com.foodagent.app.core.model.SessionThread
import com.foodagent.app.core.model.ShopHashUtils
import com.foodagent.app.core.model.SubTaskItem
import com.foodagent.app.core.model.ToolStep
import com.foodagent.app.core.model.ToolStepStatus
import com.foodagent.app.core.network.FoodAgentApiClient
import com.foodagent.app.core.network.JsonMappers
import com.foodagent.app.core.network.JsonMappers.optCleanString
import com.foodagent.app.core.network.SseFrame
import com.foodagent.app.core.storage.LocalRepository
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID
import kotlin.coroutines.resume

data class ChatUiState(
    val isInitialized: Boolean = false,
    val config: AppConfig = AppConfig(deviceId = ""),
    val backendReachable: Boolean? = null,
    val backendStatusText: String = "正在检测后端连接…",
    val connectors: List<ConnectorBadge> = emptyList(),
    val isCheckingHealth: Boolean = false,
    val sessions: List<SessionThread> = emptyList(),
    val activeSessionId: String = newDraftId(),
    val messages: List<ChatMessage> = emptyList(),
    val isStreaming: Boolean = false,
    val pinnedShops: List<PinnedShop> = emptyList(),
    val attachPinboardOnSend: Boolean = true,
    val inspectingShop: RestaurantCard? = null,
    val edgeDeviceId: String = "",
    val edgeRegistered: Boolean = false,
    val edgeStatusMessage: String = "端侧 P-256 凭证初始化中…",
    val pendingEdgeCalls: List<IncomingClientToolCall> = emptyList(),
    val gpsNotice: String? = null
) {
    companion object {
        fun newDraftId(): String = "draft_${UUID.randomUUID().toString().take(8)}"
    }
}

class ChatViewModel(application: Application) : AndroidViewModel(application) {

    private val appContext = application.applicationContext
    private val repo = LocalRepository(appContext)
    private val apiClient = FoodAgentApiClient()
    private val deviceAuthStore = DeviceAuthStore(appContext)
    private val callLedger = CallLedgerStore(File(appContext.filesDir, "food_agent_store/edge_call_ledger.json"))
    private val webViewEngine = IsolatedWebViewEngine(appContext)
    private val webViewDriver = LiveWebViewExtractionDriver(webViewEngine)
    private val ctripRunner = OnDeviceCtripRunner()
    private val xhsRunner = OnDeviceXhsRunner(webViewDriver)
    private val dianpingRunner = OnDeviceDianpingRunner(webViewDriver)
    private var cachedEdgeCredentials: DeviceCredentials? = null

    val activeChallenge: StateFlow<ActiveWebViewChallenge?> = webViewEngine.activeChallenge

    private val edgeToolRouter: OnDeviceToolRouter by lazy {
        OnDeviceToolRouter(
            ledger = callLedger,
            runners = listOf(ctripRunner, xhsRunner, dianpingRunner),
            transport = object : EdgeToolTransport {
                private fun requireCreds(): Pair<String, String> {
                    val baseUrl = _uiState.value.config.baseUrl
                    val token = cachedEdgeCredentials?.deviceToken
                        ?: deviceAuthStore.getCachedCredentials(baseUrl)?.deviceToken
                        ?: throw IllegalStateException("Edge device_token not ready")
                    return baseUrl to token
                }

                override suspend fun sendAck(
                    callId: String,
                    sessionId: String,
                    clientStateSeq: Long,
                    queued: Boolean
                ): ServerAdjudicationResponse {
                    val (baseUrl, token) = requireCreds()
                    return apiClient.ackClientTool(baseUrl, token, callId, sessionId, clientStateSeq, queued)
                }

                override suspend fun sendState(
                    callId: String,
                    sessionId: String,
                    state: String,
                    clientStateSeq: Long,
                    heartbeat: Boolean
                ): ServerAdjudicationResponse {
                    val (baseUrl, token) = requireCreds()
                    return apiClient.updateClientToolState(baseUrl, token, callId, sessionId, state, clientStateSeq, heartbeat)
                }

                override suspend fun sendResult(
                    callId: String,
                    sessionId: String,
                    resultStatus: String,
                    errorCode: String?,
                    payload: JSONObject
                ): ServerAdjudicationResponse {
                    val (baseUrl, token) = requireCreds()
                    return apiClient.submitClientToolResult(baseUrl, token, callId, sessionId, resultStatus, errorCode, payload)
                }

                override suspend fun fetchPendingCalls(sessionId: String): List<IncomingClientToolCall> {
                    val (baseUrl, token) = requireCreds()
                    return apiClient.fetchPendingClientTools(baseUrl, token, sessionId)
                }
            },
            onStatusUpdate = { hint ->
                _uiState.update { it.copy(edgeStatusMessage = hint) }
            }
        )
    }

    private val _uiState = MutableStateFlow(ChatUiState())
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    private var activeStreamJob: Job? = null

    init {
        viewModelScope.launch {
            val loadedConfig = repo.loadConfig()
            val loadedPins = repo.loadPinnedShops()
            val loadedSessions = repo.loadAllSessions()
            val localEdgeDevId = deviceAuthStore.getOrCreateDeviceId()

            _uiState.update {
                it.copy(
                    isInitialized = true,
                    config = loadedConfig,
                    pinnedShops = loadedPins,
                    sessions = loadedSessions,
                    edgeDeviceId = localEdgeDevId
                )
            }
            refreshHealth()
            ensureEdgeDeviceRegisteredAndFlush()
        }
    }

    fun ensureEdgeDeviceRegisteredAndFlush() {
        val cfg = _uiState.value.config
        viewModelScope.launch {
            val res = runCatching {
                deviceAuthStore.ensureRegistered(
                    baseUrl = cfg.baseUrl,
                    appVersion = BuildConfig.VERSION_NAME,
                    registerCall = { devId, pubPem, nonce, sig, ver ->
                        apiClient.registerDevice(cfg.baseUrl, devId, pubPem, nonce, sig, ver)
                    },
                    challengeCall = { devId ->
                        apiClient.createRecoveryChallenge(cfg.baseUrl, devId)
                    },
                    recoverCall = { devId, ch, sig ->
                        apiClient.recoverDeviceToken(cfg.baseUrl, devId, ch, sig)
                    }
                )
            }
            res.onSuccess { creds ->
                cachedEdgeCredentials = creds
                val flushed = runCatching { edgeToolRouter.flushPendingUploads() }.getOrDefault(0)
                val suffix = if (flushed > 0) " · 已补传 $flushed 项待传结果" else ""
                _uiState.update {
                    it.copy(
                        edgeDeviceId = creds.deviceId,
                        edgeRegistered = true,
                        edgeStatusMessage = "EC P-256 凭证已激活$suffix"
                    )
                }
                val activeSid = _uiState.value.activeSessionId
                if (!activeSid.startsWith("draft_")) {
                    syncPendingEdgeCalls(activeSid)
                }
            }.onFailure { err ->
                _uiState.update {
                    it.copy(
                        edgeRegistered = false,
                        edgeStatusMessage = "端侧注册待重连 (${err.message?.take(36) ?: "离线"})"
                    )
                }
            }
        }
    }

    fun syncPendingEdgeCalls(sessionId: String = _uiState.value.activeSessionId) {
        if (sessionId.startsWith("draft_") || cachedEdgeCredentials == null) return
        viewModelScope.launch {
            val pending = edgeToolRouter.syncPendingCallsFromServer(sessionId)
            _uiState.update { it.copy(pendingEdgeCalls = pending) }
        }
    }

    fun resumePendingEdgeCall(call: IncomingClientToolCall) {
        viewModelScope.launch {
            edgeToolRouter.handleIncomingCall(call)
            syncPendingEdgeCalls(call.sessionId)
        }
    }

    fun cancelPendingEdgeCall(call: IncomingClientToolCall) {
        viewModelScope.launch {
            edgeToolRouter.cancelCallByUser(call.callId, call.sessionId)
            syncPendingEdgeCalls(call.sessionId)
        }
    }

    fun updateEdgeToggles(
        enableEdgeCtrip: Boolean? = null,
        enableEdgeXhs: Boolean? = null,
        enableEdgeDianping: Boolean? = null,
        enableEdgeGeoDebug: Boolean? = null,
        attachRequestGpsOnce: Boolean? = null
    ) {
        viewModelScope.launch {
            val cur = _uiState.value.config
            val next = cur.copy(
                enableEdgeCtrip = enableEdgeCtrip ?: cur.enableEdgeCtrip,
                enableEdgeXhs = enableEdgeXhs ?: cur.enableEdgeXhs,
                enableEdgeDianping = enableEdgeDianping ?: cur.enableEdgeDianping,
                enableEdgeGeoDebug = enableEdgeGeoDebug ?: cur.enableEdgeGeoDebug,
                attachRequestGpsOnce = attachRequestGpsOnce ?: cur.attachRequestGpsOnce
            )
            repo.saveConfig(next)
            _uiState.update { it.copy(config = next, gpsNotice = null) }
        }
    }

    fun openPlatformChallengePreview(platform: String) {
        viewModelScope.launch {
            val targetUrl = if (platform.lowercase().startsWith("xhs")) {
                "https://www.xiaohongshu.com/explore"
            } else {
                "https://m.dianping.com"
            }
            val opened = webViewEngine.openInteractiveSessionSheet(platform, targetUrl)
            if (!opened) {
                _uiState.update {
                    it.copy(edgeStatusMessage = "该平台正在执行端侧采集，请等待当前任务完成后再打开预登录")
                }
            }
        }
    }

    fun onChallengeContinue() = webViewEngine.notifyUserContinue()
    fun onChallengeRetry() = webViewEngine.notifyUserRetry()
    fun onChallengeCancel() = webViewEngine.notifyUserCancelled()

    fun hasLocationPermission(): Boolean {
        val fineGranted = ContextCompat.checkSelfPermission(
            appContext,
            Manifest.permission.ACCESS_FINE_LOCATION
        ) == PackageManager.PERMISSION_GRANTED
        val coarseGranted = ContextCompat.checkSelfPermission(
            appContext,
            Manifest.permission.ACCESS_COARSE_LOCATION
        ) == PackageManager.PERMISSION_GRANTED
        return fineGranted || coarseGranted
    }

    fun onLocationPermissionResult(granted: Boolean) {
        viewModelScope.launch {
            val cur = _uiState.value.config
            val next = cur.copy(attachRequestGpsOnce = granted)
            repo.saveConfig(next)
            _uiState.update {
                it.copy(
                    config = next,
                    gpsNotice = if (granted) {
                        "已授予手机定位权限：仅在发送提问时按需读取新鲜 WGS84 坐标，绝不落盘。"
                    } else {
                        "未授予手机定位权限，请在输入框直接说明你的出发地或酒店名（绝不使用服务器IP猜测）。"
                    }
                )
            }
        }
    }

    override fun onCleared() {
        webViewEngine.destroyAll()
        super.onCleared()
    }

    private fun buildAdvertisedCapabilities(cfg: AppConfig): JSONArray {
        val arr = JSONArray()
        if (cfg.enableEdgeCtrip) {
            // Honest M1 scope: anonymous hotel name/ID suggestion only.
            // Full price/room-availability search stays on cloud Ctrip MCP.
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "ctrip.hotel.suggest")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 2)
                    put("interactiveAuth", false)
                }
            )
        }
        if (cfg.enableEdgeXhs) {
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "xhs.notes.search")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 1)
                    put("interactiveAuth", true)
                }
            )
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "xhs.comments.search")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 1)
                    put("interactiveAuth", true)
                }
            )
        }
        if (cfg.enableEdgeDianping) {
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "dianping.shop.search")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 1)
                    put("interactiveAuth", true)
                }
            )
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "dianping.shop.detail")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 1)
                    put("interactiveAuth", true)
                }
            )
        }
        if (cfg.enableEdgeGeoDebug) {
            arr.put(
                JSONObject().apply {
                    put("capabilityId", "geo.distance.matrix")
                    put("schemaVersions", JSONArray(listOf("1.0")))
                    put("maxConcurrency", 2)
                    put("interactiveAuth", false)
                }
            )
        }
        return arr
    }

    @SuppressLint("MissingPermission")
    private suspend fun tryReadOneShotWgs84Gps(): Pair<Double, Double>? {
        if (!hasLocationPermission()) {
            _uiState.update {
                it.copy(gpsNotice = "未开启手机定位权限，请在输入框直接输入你的出发地或酒店名（绝不使用服务器IP猜测）。")
            }
            return null
        }
        val lm = appContext.getSystemService(Context.LOCATION_SERVICE) as? LocationManager ?: return null
        val nowMs = System.currentTimeMillis()
        // Reject stale cached fixes older than 2 minutes
        val freshCached = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)
            .mapNotNull { provider -> runCatching { lm.getLastKnownLocation(provider) }.getOrNull() }
            .filter { loc -> loc.time > 0L && (nowMs - loc.time) <= MAX_GPS_FIX_AGE_MS }
            .maxByOrNull { it.time }
        if (freshCached != null) {
            return freshCached.latitude to freshCached.longitude
        }

        // Request an active one-shot fix with a strict 4s upper bound
        val provider = when {
            runCatching { lm.isProviderEnabled(LocationManager.GPS_PROVIDER) }.getOrDefault(false) ->
                LocationManager.GPS_PROVIDER
            runCatching { lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER) }.getOrDefault(false) ->
                LocationManager.NETWORK_PROVIDER
            else -> null
        } ?: run {
            _uiState.update {
                it.copy(gpsNotice = "手机定位服务未开启或暂无可用卫星/网络定位，请直接在输入框说明出发地。")
            }
            return null
        }

        val liveLoc = requestFreshOneShotLocation(lm, provider)
        if (liveLoc != null) {
            return liveLoc.latitude to liveLoc.longitude
        }

        _uiState.update {
            it.copy(gpsNotice = "暂未获取到 2 分钟内的新鲜 GPS 定位，本次已按无起点模式继续（你也可以直接输入出发地）。")
        }
        return null
    }

    @SuppressLint("MissingPermission")
    @Suppress("DEPRECATION")
    private suspend fun requestFreshOneShotLocation(
        lm: LocationManager,
        provider: String
    ): Location? {
        return withTimeoutOrNull(ONE_SHOT_GPS_TIMEOUT_MS) {
            suspendCancellableCoroutine { cont ->
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    val signal = CancellationSignal()
                    cont.invokeOnCancellation { runCatching { signal.cancel() } }
                    runCatching {
                        lm.getCurrentLocation(provider, signal, appContext.mainExecutor) { loc ->
                            if (cont.isActive) cont.resume(loc)
                        }
                    }.onFailure {
                        if (cont.isActive) cont.resume(null)
                    }
                } else {
                    val listener = object : LocationListener {
                        override fun onLocationChanged(location: Location) {
                            runCatching { lm.removeUpdates(this) }
                            if (cont.isActive) cont.resume(location)
                        }

                        override fun onProviderDisabled(provider: String) {
                            runCatching { lm.removeUpdates(this) }
                            if (cont.isActive) cont.resume(null)
                        }
                    }
                    cont.invokeOnCancellation { runCatching { lm.removeUpdates(listener) } }
                    runCatching {
                        lm.requestSingleUpdate(provider, listener, Looper.getMainLooper())
                    }.onFailure {
                        if (cont.isActive) cont.resume(null)
                    }
                }
            }
        }
    }

    companion object {
        private const val MAX_GPS_FIX_AGE_MS = 120_000L
        private const val ONE_SHOT_GPS_TIMEOUT_MS = 4_000L
    }

    fun refreshHealth() {
        val cfg = _uiState.value.config
        if (cfg.deviceId.isBlank()) return
        viewModelScope.launch {
            _uiState.update { it.copy(isCheckingHealth = true) }
            val res = apiClient.checkHealthAndConnectors(cfg.baseUrl, cfg.deviceId)
            _uiState.update {
                it.copy(
                    isCheckingHealth = false,
                    backendReachable = res.reachable,
                    backendStatusText = res.message,
                    connectors = res.connectors
                )
            }
        }
    }

    fun updateBaseUrl(newBaseUrl: String) {
        val cleaned = newBaseUrl.trim().removeSuffix("/")
        if (cleaned.isEmpty()) return
        val normalized = if (cleaned.startsWith("http://") || cleaned.startsWith("https://")) {
            cleaned
        } else {
            "http://$cleaned"
        }
        viewModelScope.launch {
            val nextCfg = _uiState.value.config.copy(baseUrl = normalized)
            repo.saveConfig(nextCfg)
            _uiState.update { it.copy(config = nextCfg) }
            refreshHealth()
            ensureEdgeDeviceRegisteredAndFlush()
        }
    }

    fun toggleAttachPinboard(enabled: Boolean) {
        _uiState.update { it.copy(attachPinboardOnSend = enabled) }
    }

    fun openShopDetail(shop: RestaurantCard?) {
        _uiState.update { it.copy(inspectingShop = shop) }
    }

    fun isShopPinned(shopId: String, shopName: String): Boolean {
        val normName = ShopHashUtils.normalizeDedupKey(shopName)
        return _uiState.value.pinnedShops.any {
            it.id == shopId || ShopHashUtils.normalizeDedupKey(it.name) == normName
        }
    }

    fun togglePinShop(card: RestaurantCard) {
        val current = _uiState.value.pinnedShops.toMutableList()
        val normName = ShopHashUtils.normalizeDedupKey(card.name)
        val existingIdx = current.indexOfFirst {
            it.id == card.id || ShopHashUtils.normalizeDedupKey(it.name) == normName
        }
        val added: Boolean
        val targetPin: PinnedShop
        if (existingIdx >= 0) {
            targetPin = current.removeAt(existingIdx)
            added = false
        } else {
            targetPin = card.toPinnedShop()
            current.add(0, targetPin)
            added = true
        }
        _uiState.update { it.copy(pinnedShops = current) }
        val cfg = _uiState.value.config
        viewModelScope.launch {
            repo.savePinnedShops(current)
            apiClient.syncFavoriteToBackend(cfg.baseUrl, cfg.deviceId, targetPin, added)
        }
    }

    fun removePinnedShop(shopId: String) {
        val current = _uiState.value.pinnedShops.toMutableList()
        val removed = current.firstOrNull { it.id == shopId } ?: return
        current.removeAll { it.id == shopId }
        _uiState.update { it.copy(pinnedShops = current) }
        val cfg = _uiState.value.config
        viewModelScope.launch {
            repo.savePinnedShops(current)
            apiClient.syncFavoriteToBackend(cfg.baseUrl, cfg.deviceId, removed, false)
        }
    }

    fun clearPinboard() {
        _uiState.update { it.copy(pinnedShops = emptyList()) }
        viewModelScope.launch {
            repo.savePinnedShops(emptyList())
        }
    }

    fun startNewSession() {
        stopStreaming()
        _uiState.update {
            it.copy(
                activeSessionId = ChatUiState.newDraftId(),
                messages = emptyList(),
                isStreaming = false
            )
        }
    }

    fun selectSession(sessionId: String) {
        val target = _uiState.value.sessions.firstOrNull { it.sessionId == sessionId } ?: return
        stopStreaming()
        _uiState.update {
            it.copy(
                activeSessionId = target.sessionId,
                messages = target.messages,
                isStreaming = false
            )
        }
        syncPendingEdgeCalls(target.sessionId)
    }

    fun deleteSession(sessionId: String) {
        viewModelScope.launch {
            repo.deleteSession(sessionId)
            val remaining = _uiState.value.sessions.filterNot { it.sessionId == sessionId }
            val wasActive = _uiState.value.activeSessionId == sessionId
            _uiState.update {
                it.copy(
                    sessions = remaining,
                    activeSessionId = if (wasActive) ChatUiState.newDraftId() else it.activeSessionId,
                    messages = if (wasActive) emptyList() else it.messages
                )
            }
        }
    }

    fun stopStreaming() {
        activeStreamJob?.cancel()
        activeStreamJob = null
        finalizeAssistantStreamingState(persist = true)
    }

    fun sendMessage(rawQuery: String, forcePins: List<PinnedShop>? = null) {
        val query = rawQuery.trim()
        if (query.isEmpty() || _uiState.value.isStreaming) return

        val snapshot = _uiState.value
        val cfg = snapshot.config
        val priorHistory = snapshot.messages
        val pinsToSend = forcePins ?: if (snapshot.attachPinboardOnSend) snapshot.pinnedShops else emptyList()

        val userMsg = ChatMessage(
            id = "usr_${UUID.randomUUID()}",
            role = MessageRole.USER,
            content = query
        )
        val assistantId = "ast_${UUID.randomUUID()}"
        val assistantPlaceholder = ChatMessage(
            id = assistantId,
            role = MessageRole.ASSISTANT,
            content = "",
            isStreaming = true
        )

        _uiState.update {
            it.copy(
                messages = it.messages + userMsg + assistantPlaceholder,
                isStreaming = true
            )
        }

        activeStreamJob = viewModelScope.launch {
            var resolvedSessionId = snapshot.activeSessionId
            try {
                // Ensure EC P-256 device_token is ready before handshake so edge capabilities can bind!
                val creds = cachedEdgeCredentials ?: runCatching {
                    deviceAuthStore.ensureRegistered(
                        baseUrl = cfg.baseUrl,
                        appVersion = BuildConfig.VERSION_NAME,
                        registerCall = { devId, pubPem, nonce, sig, ver ->
                            apiClient.registerDevice(cfg.baseUrl, devId, pubPem, nonce, sig, ver)
                        },
                        challengeCall = { devId -> apiClient.createRecoveryChallenge(cfg.baseUrl, devId) },
                        recoverCall = { devId, ch, sig -> apiClient.recoverDeviceToken(cfg.baseUrl, devId, ch, sig) }
                    )
                }.onSuccess { c ->
                    cachedEdgeCredentials = c
                    _uiState.update { it.copy(edgeDeviceId = c.deviceId, edgeRegistered = true, edgeStatusMessage = "EC P-256 凭证已激活") }
                }.getOrNull()

                val oneShotGps = if (cfg.attachRequestGpsOnce) tryReadOneShotWgs84Gps() else null
                val caps = if (creds != null) buildAdvertisedCapabilities(cfg) else null

                val admission = apiClient.startSearch(
                    baseUrl = cfg.baseUrl,
                    deviceId = cfg.deviceId,
                    query = query,
                    sessionId = snapshot.activeSessionId.takeUnless { it.startsWith("draft_") },
                    history = priorHistory,
                    pinnedShops = pinsToSend,
                    selectedModel = cfg.selectedModel,
                    deviceToken = creds?.deviceToken,
                    clientCapabilities = caps,
                    ephemeralGpsWgs84 = oneShotGps
                )
                resolvedSessionId = admission.sessionId
                _uiState.update { state ->
                    state.copy(
                        activeSessionId = resolvedSessionId,
                        backendReachable = true
                    )
                }
                persistCurrentThread(resolvedSessionId, firstQueryFallback = query)

                apiClient.streamSearchEvents(
                    baseUrl = cfg.baseUrl,
                    deviceId = cfg.deviceId,
                    sessionId = resolvedSessionId,
                    streamPath = admission.streamUrl,
                    deviceToken = creds?.deviceToken,
                    onFrame = { frame ->
                        handleSseFrame(assistantId, query, frame)
                    }
                )

                finalizeAssistantStreamingState(persist = true)
            } catch (ce: CancellationException) {
                throw ce
            } catch (e: Exception) {
                mutateAssistant(assistantId) { msg ->
                    msg.copy(
                        isStreaming = false,
                        error = e.message ?: "网络连接或服务调用异常",
                        tools = msg.tools.map { t ->
                            if (t.status == ToolStepStatus.RUNNING || t.status == ToolStepStatus.SPAWNING) {
                                t.copy(
                                    status = ToolStepStatus.FAILED,
                                    error = e.message ?: "连接中断",
                                    completedAt = System.currentTimeMillis()
                                )
                            } else t
                        }
                    )
                }
                _uiState.update { it.copy(isStreaming = false) }
                if (!resolvedSessionId.startsWith("draft_")) {
                    persistCurrentThread(resolvedSessionId, firstQueryFallback = query)
                }
            }
        }
    }

    private fun handleSseFrame(assistantId: String, userQuery: String, frame: SseFrame) {
        val data = frame.json
        when (frame.event) {
            "chunk", "text_chunk", "text_delta" -> {
                val delta = if (data != null) {
                    data.optCleanString("delta", "text", "chunk", "content")
                } else {
                    frame.rawData
                }
                if (delta.isNotEmpty()) {
                    mutateAssistant(assistantId) { msg ->
                        msg.copy(content = msg.content + delta)
                    }
                }
            }

            "step_start", "tool_start", "tool_call_start" -> {
                if (data == null) return
                val stepId = data.optCleanString("step", "id").ifEmpty { "step_${System.currentTimeMillis()}" }
                val (defaultKind, defaultLabel) = JsonMappers.defaultStepMeta(stepId)
                val dynLabel = JsonMappers.cleanStepLabel(data.optCleanString("label", "message"))
                val label = dynLabel.ifEmpty { defaultLabel }
                val kind = data.optCleanString("kind").ifEmpty { defaultKind }
                val status = when (data.optCleanString("status").lowercase()) {
                    "spawning" -> ToolStepStatus.SPAWNING
                    "completed" -> ToolStepStatus.COMPLETED
                    "failed" -> ToolStepStatus.FAILED
                    else -> ToolStepStatus.RUNNING
                }
                val parsedTasks = JsonMappers.parseSubTasks(data.optJSONArray("tasks"))

                mutateAssistant(assistantId) { msg ->
                    val list = msg.tools.toMutableList()
                    val idx = list.indexOfFirst { it.id == stepId }
                    if (idx >= 0) {
                        val prev = list[idx]
                        list[idx] = prev.copy(
                            label = dynLabel.ifEmpty { prev.label },
                            status = status,
                            tasks = if (parsedTasks.isNotEmpty()) parsedTasks else prev.tasks
                        )
                    } else {
                        list.add(
                            ToolStep(
                                id = stepId,
                                name = data.optCleanString("name").ifEmpty { stepId },
                                kind = kind,
                                label = label,
                                target = data.optCleanString("target").ifEmpty { userQuery.take(24) },
                                status = status,
                                tasks = parsedTasks
                            )
                        )
                    }
                    msg.copy(tools = list)
                }
            }

            "progress", "tool_update", "tool_call_update" -> {
                if (data == null) return
                val targetStep = data.optCleanString("step", "stepId", "id")
                val detailMsg = data.optCleanString("message", "detail", "output")
                val isToolItem = data.optCleanString("kind") == "tool_item" || data.has("item_id")
                val itemTitle = data.optCleanString("title")

                mutateAssistant(assistantId) { msg ->
                    val list = msg.tools.toMutableList()
                    if (targetStep.isNotEmpty() && isToolItem && list.none { it.id == targetStep }) {
                        val (k, lbl) = JsonMappers.defaultStepMeta(targetStep)
                        list.add(
                            ToolStep(
                                id = targetStep,
                                name = targetStep,
                                kind = k,
                                label = lbl,
                                target = userQuery.take(24),
                                status = ToolStepStatus.RUNNING
                            )
                        )
                    }
                    val updated = list.map { t ->
                        val match = if (targetStep.isNotEmpty()) t.id == targetStep else t.status == ToolStepStatus.RUNNING
                        if (!match) return@map t

                        var nextTasks = JsonMappers.parseSubTasks(data.optJSONArray("tasks")).ifEmpty { t.tasks }
                        if (isToolItem && itemTitle.isNotEmpty()) {
                            val itemId = data.optCleanString("item_id", "note_id", "shop_name")
                                .ifEmpty { "item_${nextTasks.size}" }
                            val mutableTasks = nextTasks.toMutableList()
                            val existingIdx = mutableTasks.indexOfFirst { it.id == itemId }
                            val sub = SubTaskItem(
                                id = itemId,
                                title = itemTitle,
                                done = data.optBoolean("done", false),
                                active = data.optBoolean("active", false)
                            )
                            if (existingIdx >= 0) mutableTasks[existingIdx] = sub else mutableTasks.add(sub)
                            nextTasks = mutableTasks.takeLast(12)
                        }
                        t.copy(
                            result = detailMsg.ifEmpty { t.result },
                            tasks = nextTasks
                        )
                    }
                    msg.copy(tools = updated)
                }
            }

            "step_done", "tool_result" -> {
                if (data == null) return
                val stepId = data.optCleanString("step", "id")
                val ok = !data.has("ok") || data.optBoolean("ok", true)
                mutateAssistant(assistantId) { msg ->
                    msg.copy(
                        tools = msg.tools.map { t ->
                            if (t.id != stepId) t
                            else t.copy(
                                status = if (ok) ToolStepStatus.COMPLETED else ToolStepStatus.FAILED,
                                result = data.optCleanString("result", "message").ifEmpty { t.result.ifEmpty { "已完成" } },
                                error = if (!ok) data.optCleanString("error", "message").ifEmpty { "步骤执行失败" } else null,
                                tasks = t.tasks.map { sub -> sub.copy(done = true, active = false) },
                                completedAt = System.currentTimeMillis()
                            )
                        }
                    )
                }
            }

            "step_error" -> {
                if (data == null) return
                val stepId = data.optCleanString("step", "id")
                val errMsg = data.optCleanString("error", "message").ifEmpty { "步骤执行异常" }
                mutateAssistant(assistantId) { msg ->
                    val exists = msg.tools.any { it.id == stepId }
                    val nextTools = if (exists) {
                        msg.tools.map { t ->
                            if (t.id == stepId) {
                                t.copy(
                                    status = ToolStepStatus.FAILED,
                                    error = errMsg,
                                    completedAt = System.currentTimeMillis()
                                )
                            } else t
                        }
                    } else {
                        val (k, lbl) = JsonMappers.defaultStepMeta(stepId)
                        msg.tools + ToolStep(
                            id = stepId.ifEmpty { "err_${System.currentTimeMillis()}" },
                            name = stepId,
                            kind = k,
                            label = lbl,
                            status = ToolStepStatus.FAILED,
                            error = errMsg,
                            completedAt = System.currentTimeMillis()
                        )
                    }
                    msg.copy(tools = nextTools)
                }
            }

            "restaurant" -> {
                if (data == null) return
                val itemObj = data.optJSONObject("restaurant") ?: data
                mutateAssistant(assistantId) { msg ->
                    val parsed = JsonMappers.parseRestaurantCard(itemObj, msg.restaurants.size) ?: return@mutateAssistant msg
                    val key = ShopHashUtils.normalizeDedupKey(parsed.name)
                    val list = msg.restaurants.toMutableList()
                    val existingIdx = list.indexOfFirst { ShopHashUtils.normalizeDedupKey(it.name) == key }
                    if (existingIdx >= 0) {
                        val prev = list[existingIdx]
                        list[existingIdx] = parsed.copy(rank = prev.rank)
                    } else {
                        list.add(parsed.copy(rank = list.size + 1))
                    }
                    msg.copy(
                        restaurants = list,
                        controversies = JsonMappers.parseControversies(null, list),
                        evidence = JsonMappers.parseEvidence(null, list)
                    )
                }
            }

            "result" -> {
                if (data == null) return
                mutateAssistant(assistantId) { msg ->
                    val nextSummary = data.optCleanString("summary")
                    val finalContent = if (
                        nextSummary.isNotEmpty() &&
                        (msg.content.isBlank() || nextSummary.length >= msg.content.trim().length)
                    ) {
                        nextSummary
                    } else {
                        msg.content
                    }

                    val recArr = data.optJSONArray("restaurants")
                        ?.takeIf { it.length() > 0 }
                        ?: data.optJSONArray("recommendations")
                    val restaurants = if (recArr != null && recArr.length() > 0) {
                        JsonMappers.parseRestaurantList(recArr)
                    } else {
                        msg.restaurants
                    }

                    val spatialPlan = JsonMappers.parseSpatialPlan(data.optJSONObject("spatialPlan"))
                        ?: msg.spatialPlan
                    val controversies = JsonMappers.parseControversies(
                        data.optJSONArray("controversies"),
                        restaurants
                    )
                    val evidence = JsonMappers.parseEvidence(
                        data.optJSONArray("evidence"),
                        restaurants
                    )

                    msg.copy(
                        content = finalContent,
                        restaurants = restaurants,
                        spatialPlan = spatialPlan,
                        controversies = controversies,
                        evidence = evidence
                    )
                }
            }

            "client_tool_call" -> {
                if (data == null) return
                val callId = data.optCleanString("callId")
                val capId = data.optCleanString("capabilityId")
                if (callId.isNotBlank() && capId.isNotBlank()) {
                    val incoming = IncomingClientToolCall(
                        callId = callId,
                        stepId = data.optCleanString("stepId"),
                        sessionId = data.optCleanString("sessionId").ifBlank { _uiState.value.activeSessionId },
                        capabilityId = capId,
                        schemaVersion = data.optCleanString("schemaVersion").ifBlank { "1.0" },
                        args = data.optJSONObject("args") ?: JSONObject()
                    )
                    viewModelScope.launch {
                        edgeToolRouter.handleIncomingCall(incoming)
                    }
                }
            }

            "done" -> {
                finalizeAssistantStreamingState(persist = true)
            }

            "error" -> {
                val errText = data?.optJSONObject("error")?.optCleanString("message")
                    ?.ifEmpty { data.optCleanString("error", "message") }
                    ?: "任务执行中断"
                mutateAssistant(assistantId) { msg ->
                    msg.copy(
                        isStreaming = false,
                        error = errText,
                        tools = msg.tools.map { t ->
                            if (t.status == ToolStepStatus.RUNNING || t.status == ToolStepStatus.SPAWNING) {
                                t.copy(
                                    status = ToolStepStatus.FAILED,
                                    error = errText,
                                    completedAt = System.currentTimeMillis()
                                )
                            } else t
                        }
                    )
                }
                _uiState.update { it.copy(isStreaming = false) }
            }
        }
    }

    private fun mutateAssistant(assistantId: String, transform: (ChatMessage) -> ChatMessage) {
        _uiState.update { state ->
            val idx = state.messages.indexOfLast { it.id == assistantId }
            if (idx < 0) return@update state
            val updatedList = state.messages.toMutableList()
            updatedList[idx] = transform(updatedList[idx])
            state.copy(messages = updatedList)
        }
    }

    private fun finalizeAssistantStreamingState(persist: Boolean) {
        _uiState.update { state ->
            val nextMsgs = state.messages.map { m ->
                if (m.role == MessageRole.ASSISTANT && m.isStreaming) {
                    m.copy(
                        isStreaming = false,
                        tools = m.tools.map { t ->
                            if (t.status == ToolStepStatus.RUNNING || t.status == ToolStepStatus.SPAWNING) {
                                t.copy(
                                    status = ToolStepStatus.COMPLETED,
                                    completedAt = System.currentTimeMillis()
                                )
                            } else t
                        }
                    )
                } else m
            }
            state.copy(messages = nextMsgs, isStreaming = false)
        }
        if (persist) {
            val snapshot = _uiState.value
            if (!snapshot.activeSessionId.startsWith("draft_")) {
                viewModelScope.launch {
                    persistCurrentThread(snapshot.activeSessionId, firstQueryFallback = null)
                }
            }
        }
    }

    private suspend fun persistCurrentThread(sessionId: String, firstQueryFallback: String?) {
        if (sessionId.isBlank() || sessionId.startsWith("draft_")) return
        val snapshot = _uiState.value
        val existing = snapshot.sessions.firstOrNull { it.sessionId == sessionId }
        val firstUserText = snapshot.messages.firstOrNull { it.role == MessageRole.USER }?.content
            ?: firstQueryFallback
            ?: "探店调研对话"
        val title = existing?.title?.takeIf { it.isNotBlank() && it != "新探店对话" }
            ?: firstUserText.take(26)

        val thread = SessionThread(
            sessionId = sessionId,
            title = title,
            updatedAt = System.currentTimeMillis(),
            restaurantCount = snapshot.messages.sumOf { it.restaurants.size },
            messages = snapshot.messages
        )
        repo.saveSession(thread)
        val updatedSessions = (listOf(thread) + snapshot.sessions.filterNot { it.sessionId == sessionId })
            .sortedByDescending { it.updatedAt }
        _uiState.update { it.copy(sessions = updatedSessions) }
    }
}
