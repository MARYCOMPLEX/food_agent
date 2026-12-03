package com.foodagent.app.core.storage

import android.content.Context
import com.foodagent.app.core.model.AppConfig
import com.foodagent.app.core.model.PinnedShop
import com.foodagent.app.core.model.SessionThread
import com.foodagent.app.core.network.JsonMappers
import com.foodagent.app.core.network.JsonMappers.optCleanString
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

class LocalRepository(context: Context) {

    private val rootDir = File(context.filesDir, "food_agent_store").apply { mkdirs() }
    private val sessionsDir = File(rootDir, "sessions").apply { mkdirs() }
    private val configFile = File(rootDir, "config.json")
    private val pinboardFile = File(rootDir, "pinboard.json")

    private val ioMutex = Mutex()

    suspend fun loadConfig(): AppConfig = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            if (configFile.exists()) {
                val parsed = runCatching {
                    val obj = JSONObject(configFile.readText(Charsets.UTF_8))
                    val devId = obj.optCleanString("deviceId").ifEmpty { UUID.randomUUID().toString() }
                    val baseUrl = obj.optCleanString("baseUrl").ifEmpty { DEFAULT_BASE_URL }
                    AppConfig(
                        baseUrl = baseUrl,
                        deviceId = devId,
                        selectedModel = obj.optCleanString("selectedModel"),
                        enableEdgeCtrip = obj.optBoolean("enableEdgeCtrip", true),
                        enableEdgeXhs = obj.optBoolean("enableEdgeXhs", true),
                        enableEdgeDianping = obj.optBoolean("enableEdgeDianping", true),
                        enableEdgeGeoDebug = obj.optBoolean("enableEdgeGeoDebug", false),
                        attachRequestGpsOnce = obj.optBoolean("attachRequestGpsOnce", false)
                    )
                }.getOrNull()
                if (parsed != null) return@withLock parsed
            }
            val initial = AppConfig(
                baseUrl = DEFAULT_BASE_URL,
                deviceId = UUID.randomUUID().toString()
            )
            writeConfigInternal(initial)
            initial
        }
    }

    suspend fun saveConfig(config: AppConfig) = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            writeConfigInternal(config)
        }
    }

    private fun writeConfigInternal(config: AppConfig) {
        val obj = JSONObject().apply {
            put("baseUrl", config.baseUrl)
            put("deviceId", config.deviceId)
            put("selectedModel", config.selectedModel)
            put("enableEdgeCtrip", config.enableEdgeCtrip)
            put("enableEdgeXhs", config.enableEdgeXhs)
            put("enableEdgeDianping", config.enableEdgeDianping)
            put("enableEdgeGeoDebug", config.enableEdgeGeoDebug)
            put("attachRequestGpsOnce", config.attachRequestGpsOnce)
        }
        configFile.writeText(obj.toString(), Charsets.UTF_8)
    }

    suspend fun loadPinnedShops(): List<PinnedShop> = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            if (!pinboardFile.exists()) return@withLock emptyList()
            runCatching {
                val arr = JSONArray(pinboardFile.readText(Charsets.UTF_8))
                buildList {
                    for (i in 0 until arr.length()) {
                        val obj = arr.optJSONObject(i) ?: continue
                        JsonMappers.pinnedShopFromJson(obj)?.let { add(it) }
                    }
                }
            }.getOrDefault(emptyList())
        }
    }

    suspend fun savePinnedShops(shops: List<PinnedShop>) = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            val arr = JSONArray()
            shops.forEach { arr.put(JsonMappers.pinnedShopToJson(it)) }
            pinboardFile.writeText(arr.toString(), Charsets.UTF_8)
        }
    }

    suspend fun loadAllSessions(): List<SessionThread> = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            val files = sessionsDir.listFiles { f -> f.extension == "json" } ?: return@withLock emptyList()
            files.mapNotNull { file ->
                runCatching {
                    val obj = JSONObject(file.readText(Charsets.UTF_8))
                    JsonMappers.sessionFromJson(obj)
                }.getOrNull()
            }.sortedByDescending { it.updatedAt }
        }
    }

    suspend fun saveSession(thread: SessionThread) = withContext(Dispatchers.IO) {
        if (thread.sessionId.isBlank() || thread.sessionId.startsWith("draft_")) return@withContext
        ioMutex.withLock {
            val safeName = thread.sessionId.replace(Regex("[^A-Za-z0-9_.-]"), "_")
            val target = File(sessionsDir, "$safeName.json")
            target.writeText(JsonMappers.sessionToJson(thread).toString(), Charsets.UTF_8)
        }
    }

    suspend fun deleteSession(sessionId: String) = withContext(Dispatchers.IO) {
        ioMutex.withLock {
            val safeName = sessionId.replace(Regex("[^A-Za-z0-9_.-]"), "_")
            File(sessionsDir, "$safeName.json").delete()
        }
    }

    companion object {
        const val DEFAULT_BASE_URL = "http://10.0.2.2:8000"
    }
}
