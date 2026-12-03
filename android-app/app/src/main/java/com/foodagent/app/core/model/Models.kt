package com.foodagent.app.core.model

import java.security.MessageDigest

enum class MessageRole {
    USER,
    ASSISTANT
}

enum class ToolStepStatus {
    SPAWNING,
    RUNNING,
    COMPLETED,
    FAILED
}

data class AppConfig(
    val baseUrl: String = "http://10.0.2.2:8000",
    val deviceId: String,
    val selectedModel: String = "",
    val enableEdgeCtrip: Boolean = true,
    val enableEdgeXhs: Boolean = true,
    val enableEdgeDianping: Boolean = true,
    val enableEdgeGeoDebug: Boolean = false,
    val attachRequestGpsOnce: Boolean = false
)

data class ConnectorBadge(
    val serviceId: String,
    val name: String,
    val platform: String,
    val online: Boolean,
    val authenticated: Boolean,
    val toolsCount: Int,
    val statusText: String
)

data class SubTaskItem(
    val id: String,
    val title: String,
    val done: Boolean = false,
    val active: Boolean = false
)

data class ToolStep(
    val id: String,
    val name: String,
    val kind: String,
    val label: String,
    val target: String = "",
    val status: ToolStepStatus = ToolStepStatus.RUNNING,
    val result: String = "",
    val error: String? = null,
    val tasks: List<SubTaskItem> = emptyList(),
    val startedAt: Long = System.currentTimeMillis(),
    val completedAt: Long? = null
)

data class ControversySide(
    val label: String,
    val summary: String
)

data class ControversyItem(
    val id: String,
    val topic: String,
    val summary: String,
    val status: String = "unresolved",
    val sides: List<ControversySide> = emptyList()
)

data class EvidenceSnippet(
    val id: String,
    val source: String,
    val title: String,
    val excerpt: String,
    val stance: String = "positive"
)

data class RestaurantCard(
    val id: String,
    val rank: Int,
    val name: String,
    val category: String = "",
    val rating: Double? = null,
    val averagePrice: String? = null,
    val district: String = "",
    val address: String = "",
    val openingHours: String = "",
    val tel: String = "",
    val coverUrl: String? = null,
    val oneLiner: String = "",
    val dishes: List<String> = emptyList(),
    val pros: List<String> = emptyList(),
    val cons: List<String> = emptyList(),
    val locationNote: String = "",
    val lat: Double? = null,
    val lng: Double? = null
) {
    fun toPinnedShop(): PinnedShop = PinnedShop(
        id = id,
        name = name,
        category = category,
        rating = rating,
        averagePrice = averagePrice,
        district = district,
        address = address,
        openingHours = openingHours,
        lat = lat,
        lng = lng
    )
}

data class PinnedShop(
    val id: String,
    val name: String,
    val category: String = "",
    val rating: Double? = null,
    val averagePrice: String? = null,
    val district: String = "",
    val address: String = "",
    val openingHours: String = "",
    val lat: Double? = null,
    val lng: Double? = null,
    val pinnedAt: Long = System.currentTimeMillis()
)

data class SpatialMarker(
    val id: String,
    val order: Int? = null,
    val name: String,
    val kind: String,
    val lng: Double,
    val lat: Double,
    val address: String = "",
    val openingHours: String = "",
    val rating: Double? = null,
    val price: String = "",
    val queueStatus: String = "",
    val badge: String = ""
)

data class SpatialRouteLeg(
    val id: String,
    val label: String,
    val mode: String,
    val distanceKm: Double,
    val durationMin: Int,
    val taxiCostYuan: Double? = null,
    val walkingDistanceM: Int? = null,
    val summary: String = "",
    val originName: String = "",
    val destinationName: String = "",
    val steps: List<String> = emptyList()
)

data class CommuteCell(
    val originName: String,
    val destinationName: String,
    val distanceKm: Double,
    val durationMin: Int
)

data class SpatialTimelineItem(
    val time: String,
    val title: String,
    val detail: String,
    val riskLevel: String = "info"
)

data class HotelCandidate(
    val hotelId: String,
    val name: String,
    val brand: String = "",
    val rating: Double? = null,
    val reviewCount: Int? = null,
    val price: Int? = null,
    val withinBudget: Boolean? = null,
    val yearLabel: String = "",
    val zone: String = "",
    val address: String = "",
    val lng: Double? = null,
    val lat: Double? = null,
    val hasKingBed: Boolean = false,
    val hasTwinBed: Boolean = false,
    val reviewPros: List<String> = emptyList(),
    val reviewCaveats: List<String> = emptyList()
)

data class WeatherBadge(
    val city: String = "",
    val weather: String = "",
    val temperatureC: Int? = null,
    val wind: String = ""
)

data class SpatialPlan(
    val clockDisplay: String? = null,
    val weather: WeatherBadge? = null,
    val timeline: List<SpatialTimelineItem> = emptyList(),
    val routes: List<SpatialRouteLeg> = emptyList(),
    val matrixCells: List<CommuteCell> = emptyList(),
    val hotelCandidates: List<HotelCandidate> = emptyList(),
    val markers: List<SpatialMarker> = emptyList()
) {
    val hasContent: Boolean
        get() = timeline.isNotEmpty() ||
            routes.isNotEmpty() ||
            matrixCells.isNotEmpty() ||
            hotelCandidates.isNotEmpty() ||
            markers.isNotEmpty()
}

data class ChatMessage(
    val id: String,
    val role: MessageRole,
    val content: String,
    val tools: List<ToolStep> = emptyList(),
    val restaurants: List<RestaurantCard> = emptyList(),
    val controversies: List<ControversyItem> = emptyList(),
    val evidence: List<EvidenceSnippet> = emptyList(),
    val spatialPlan: SpatialPlan? = null,
    val isStreaming: Boolean = false,
    val error: String? = null,
    val createdAt: Long = System.currentTimeMillis()
)

data class SessionThread(
    val sessionId: String,
    val title: String,
    val updatedAt: Long = System.currentTimeMillis(),
    val restaurantCount: Int = 0,
    val messages: List<ChatMessage> = emptyList()
)

object ShopHashUtils {
    private val recPattern = Regex("^rec_\\d+$", RegexOption.IGNORE_CASE)

    fun normalizeDedupKey(raw: String): String {
        return raw
            .replace("（", "(")
            .replace("）", ")")
            .replace(Regex("\\(\\s*\\)"), "")
            .replace(Regex("[\\s·\\-_/、，。！!？?]+"), "")
            .lowercase()
            .trim()
    }

    /**
     * Strict parity with backend `models.generate_restaurant_hash(name, tel)` (UTF-8 SHA-256[:32]).
     */
    fun computeRestaurantHash32(name: String, tel: String? = null): String {
        val cleanName = name.trim()
        if (cleanName.isEmpty()) return ""
        val cleanTel = tel?.trim().orEmpty()
        val raw = if (cleanTel.isNotEmpty()) "$cleanName:$cleanTel" else cleanName
        val digest = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(Charsets.UTF_8))
        return buildString(32) {
            for (i in 0 until 16) {
                append(String.format("%02x", digest[i]))
            }
        }
    }

    fun isRealMerchantId(value: String?): Boolean {
        val trimmed = value?.trim().orEmpty()
        return trimmed.isNotEmpty() && !recPattern.matches(trimmed)
    }
}
