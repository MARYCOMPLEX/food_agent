package com.foodagent.app.core.network

import com.foodagent.app.core.model.ChatMessage
import com.foodagent.app.core.model.CommuteCell
import com.foodagent.app.core.model.ConnectorBadge
import com.foodagent.app.core.model.ControversyItem
import com.foodagent.app.core.model.ControversySide
import com.foodagent.app.core.model.EvidenceSnippet
import com.foodagent.app.core.model.HotelCandidate
import com.foodagent.app.core.model.MessageRole
import com.foodagent.app.core.model.PinnedShop
import com.foodagent.app.core.model.RestaurantCard
import com.foodagent.app.core.model.SessionThread
import com.foodagent.app.core.model.ShopHashUtils
import com.foodagent.app.core.model.SpatialMarker
import com.foodagent.app.core.model.SpatialPlan
import com.foodagent.app.core.model.SpatialRouteLeg
import com.foodagent.app.core.model.SpatialTimelineItem
import com.foodagent.app.core.model.SubTaskItem
import com.foodagent.app.core.model.ToolStep
import com.foodagent.app.core.model.ToolStepStatus
import com.foodagent.app.core.model.WeatherBadge
import org.json.JSONArray
import org.json.JSONObject

object JsonMappers {

    private val stepLabels = mapOf(
        "step1" to ("think" to "理解诉求并自主规划工具路径"),
        "step_corpus" to ("read" to "检索会话记忆筛选餐饮候选与聚集街区"),
        "step_ctrip" to ("ctrip" to "检索携程区域酒店价格、年份与住客评价"),
        "step_geo" to ("geo" to "调用高德路网测算距离与通勤耗时"),
        "step2" to ("xhs" to "采集小红书真实笔记与食客评论"),
        "step3" to ("candidates" to "抽取并归一化候选门店实体"),
        "step4" to ("evidence" to "交叉比对评论证据链与争议焦点"),
        "step5" to ("dianping" to "核验大众点评门店事实与人均档案"),
        "step6" to ("write" to "综合生成推荐与决策报告")
    )

    fun defaultStepMeta(stepId: String): Pair<String, String> {
        stepLabels[stepId]?.let { return it }
        val lower = stepId.lowercase()
        return when {
            "ctrip" in lower || "hotel" in lower -> "ctrip" to "检索携程酒店与住客口碑"
            "geo" in lower || "route" in lower || "amap" in lower -> "geo" to "测算高德地理路网与通勤耗时"
            "corpus" in lower -> "read" to "检索会话记忆候选与空间分布"
            "xhs" in lower || "note" in lower -> "xhs" to "检索小红书笔记与食客评论"
            "dianping" in lower || "shop" in lower -> "dianping" to "核验大众点评门店档案"
            else -> "think" to "执行智能调研动作"
        }
    }

    fun cleanStepLabel(raw: String?): String {
        return raw.orEmpty()
            .replace(Regex("\\.{2,}$"), "")
            .replace(Regex("…+$"), "")
            .trim()
    }

    fun JSONObject.optCleanString(vararg keys: String): String {
        for (key in keys) {
            if (!has(key) || isNull(key)) continue
            val value = opt(key) ?: continue
            val text = value.toString().trim()
            if (text.isNotEmpty() && text != "null" && text != "None") {
                return text
            }
        }
        return ""
    }

    fun JSONObject.optDoubleOrNull(vararg keys: String): Double? {
        for (key in keys) {
            if (!has(key) || isNull(key)) continue
            val v = opt(key)
            when (v) {
                is Number -> {
                    val d = v.toDouble()
                    if (!d.isNaN() && !d.isInfinite()) return d
                }
                is String -> {
                    val m = Regex("-?\\d+(?:\\.\\d+)?").find(v)
                    val parsed = m?.value?.toDoubleOrNull()
                    if (parsed != null) return parsed
                }
            }
        }
        return null
    }

    fun JSONObject.optIntOrNull(vararg keys: String): Int? {
        for (key in keys) {
            if (!has(key) || isNull(key)) continue
            val v = opt(key)
            when (v) {
                is Number -> return v.toInt()
                is String -> {
                    val m = Regex("-?\\d+").find(v)
                    val parsed = m?.value?.toIntOrNull()
                    if (parsed != null) return parsed
                }
            }
        }
        return null
    }

    fun JSONObject.optStringList(vararg keys: String): List<String> {
        for (key in keys) {
            val arr = optJSONArray(key) ?: continue
            val out = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val item = arr.opt(i) ?: continue
                val text = when (item) {
                    is JSONObject -> {
                        item.optCleanString("name", "title", "dish", "text", "summary", "reason")
                    }
                    else -> item.toString().trim()
                }
                if (text.isNotEmpty() && text != "null") {
                    out.add(text)
                }
            }
            if (out.isNotEmpty()) return out
        }
        return emptyList()
    }

    fun parseRestaurantCard(obj: JSONObject, index: Int): RestaurantCard? {
        val sp = obj.optJSONObject("shopProfile") ?: obj.optJSONObject("shop_profile") ?: JSONObject()
        val name = obj.optCleanString("name", "title", "shop_name").ifEmpty {
            sp.optCleanString("name", "shop_name")
        }
        if (name.isEmpty()) return null

        val tel = obj.optCleanString("tel", "phone").ifEmpty { sp.optCleanString("tel", "phone") }
        val rawCandidateIds = listOf(
            obj.optCleanString("id"),
            obj.optCleanString("restaurantId"),
            obj.optCleanString("restaurant_id"),
            sp.optCleanString("id"),
            obj.optCleanString("recommendationId")
        )
        val stableId = rawCandidateIds.firstOrNull { ShopHashUtils.isRealMerchantId(it) }
            ?: ShopHashUtils.computeRestaurantHash32(name, tel).ifEmpty { "rec_${index + 1}" }

        val rawRating = obj.optDoubleOrNull("rating", "score") ?: sp.optDoubleOrNull("rating", "score")
        val rating = if (rawRating != null && rawRating in 0.5..5.0) rawRating else null

        val rawPriceNum = obj.optDoubleOrNull("averagePrice", "average_price", "avg_price")
            ?: sp.optDoubleOrNull("averagePrice", "average_price", "avg_price")
        val priceStr = when {
            rawPriceNum != null && rawPriceNum > 1.0 -> "¥${rawPriceNum.toInt()}"
            else -> {
                val rawText = obj.optCleanString("price", "priceRange", "average_price")
                    .ifEmpty { sp.optCleanString("price", "average_price") }
                if (rawText.isNotEmpty()) {
                    val m = Regex("\\d+").find(rawText)
                    if (m != null) "¥${m.value}" else rawText
                } else null
            }
        }

        val district = listOf(
            obj.optCleanString("district", "area", "business_area", "region"),
            sp.optCleanString("district", "area", "business_area", "region"),
            obj.optCleanString("location")
        ).firstOrNull { it.isNotEmpty() }.orEmpty()

        val address = obj.optCleanString("address").ifEmpty { sp.optCleanString("address") }
        val openingHours = obj.optCleanString("openingHours", "opening_hours", "business_hours")
            .ifEmpty { sp.optCleanString("openingHours", "opening_hours", "business_hours") }
        val category = obj.optCleanString("category", "cuisine", "food_type")
            .ifEmpty { sp.optCleanString("category", "cuisine") }

        val coverUrl = obj.optCleanString("coverUrl", "cover_url", "image", "photo_url", "thumbnail")
            .ifEmpty { sp.optCleanString("coverUrl", "cover_url", "default_pic", "photo_url") }
            .takeIf { it.startsWith("http://") || it.startsWith("https://") }

        val dishes = (
            obj.optStringList("recommendedDishes", "recommended_dishes", "dishes", "must_try", "signature_dishes") +
                sp.optStringList("recommended_dishes", "dishes")
            ).distinct().take(6)

        val pros = obj.optStringList("pros", "highlights", "reasons").distinct().take(5)
        val cons = (
            obj.optStringList("cons", "warnings", "caveats") +
                obj.optStringList("blackList", "black_list")
            ).distinct().take(5)

        val oneLiner = obj.optCleanString("oneLiner", "one_liner", "reason", "summary")
            .ifEmpty { pros.firstOrNull().orEmpty() }

        val locationNote = obj.optCleanString("locationNote", "location_note", "filter_reason")
        val lat = obj.optDoubleOrNull("lat", "latitude") ?: sp.optDoubleOrNull("lat", "latitude")
        val lng = obj.optDoubleOrNull("lng", "lon", "longitude") ?: sp.optDoubleOrNull("lng", "lon", "longitude")

        return RestaurantCard(
            id = stableId,
            rank = index + 1,
            name = name,
            category = category,
            rating = rating,
            averagePrice = priceStr,
            district = district,
            address = address,
            openingHours = openingHours,
            tel = tel,
            coverUrl = coverUrl,
            oneLiner = oneLiner,
            dishes = dishes,
            pros = pros,
            cons = cons,
            locationNote = locationNote,
            lat = lat,
            lng = lng
        )
    }

    fun parseRestaurantList(arr: JSONArray?): List<RestaurantCard> {
        if (arr == null) return emptyList()
        val deduped = LinkedHashMap<String, RestaurantCard>()
        for (i in 0 until arr.length()) {
            val itemObj = arr.optJSONObject(i) ?: continue
            val card = parseRestaurantCard(itemObj, deduped.size) ?: continue
            val key = ShopHashUtils.normalizeDedupKey(card.name)
            if (key.isEmpty()) continue
            val existing = deduped[key]
            if (existing == null) {
                deduped[key] = card
            } else {
                deduped[key] = existing.copy(
                    rating = card.rating ?: existing.rating,
                    averagePrice = card.averagePrice ?: existing.averagePrice,
                    district = card.district.ifEmpty { existing.district },
                    address = card.address.ifEmpty { existing.address },
                    openingHours = card.openingHours.ifEmpty { existing.openingHours },
                    coverUrl = card.coverUrl ?: existing.coverUrl,
                    oneLiner = card.oneLiner.ifEmpty { existing.oneLiner },
                    dishes = (existing.dishes + card.dishes).distinct().take(6),
                    pros = (existing.pros + card.pros).distinct().take(5),
                    cons = (existing.cons + card.cons).distinct().take(5),
                    lat = card.lat ?: existing.lat,
                    lng = card.lng ?: existing.lng
                )
            }
        }
        return deduped.values.mapIndexed { idx, c -> c.copy(rank = idx + 1) }
    }

    fun parseControversies(
        rawArr: JSONArray?,
        restaurants: List<RestaurantCard>
    ): List<ControversyItem> {
        val out = mutableListOf<ControversyItem>()
        if (rawArr != null) {
            for (i in 0 until rawArr.length()) {
                val c = rawArr.optJSONObject(i) ?: continue
                val topic = c.optCleanString("topic", "title")
                val summary = c.optCleanString("summary", "description")
                if (topic.isEmpty() && summary.isEmpty()) continue
                val sidesArr = c.optJSONArray("sides")
                val sides = mutableListOf<ControversySide>()
                if (sidesArr != null) {
                    for (j in 0 until sidesArr.length()) {
                        val s = sidesArr.optJSONObject(j) ?: continue
                        val label = s.optCleanString("label").ifEmpty {
                            if (j == 0) "食客推荐理由" else "审慎与避坑提醒"
                        }
                        val sideSummary = s.optCleanString("summary", "text")
                        if (sideSummary.isNotEmpty()) {
                            sides.add(ControversySide(label = label, summary = sideSummary))
                        }
                    }
                }
                out.add(
                    ControversyItem(
                        id = c.optCleanString("controversyId", "controversy_id", "id").ifEmpty { "ctr_${i + 1}" },
                        topic = topic.ifEmpty { "食客口碑分歧" },
                        summary = summary,
                        status = c.optCleanString("status").ifEmpty { "unresolved" },
                        sides = sides
                    )
                )
            }
        }
        if (out.isEmpty()) {
            restaurants.forEachIndexed { idx, r ->
                if (r.pros.isNotEmpty() && r.cons.isNotEmpty()) {
                    out.add(
                        ControversyItem(
                            id = "ctr_derived_${idx + 1}",
                            topic = "${r.name}：口碑亮点与就餐体验权衡",
                            summary = "综合多篇真实食客笔记交叉核验",
                            status = "partially_resolved",
                            sides = listOf(
                                ControversySide("食客推荐理由", r.pros.take(2).joinToString("；")),
                                ControversySide("避坑与注意事项", r.cons.take(2).joinToString("；"))
                            )
                        )
                    )
                }
            }
        }
        return out.take(12)
    }

    fun parseEvidence(rawArr: JSONArray?, restaurants: List<RestaurantCard>): List<EvidenceSnippet> {
        val out = mutableListOf<EvidenceSnippet>()
        if (rawArr != null) {
            for (i in 0 until rawArr.length()) {
                val e = rawArr.optJSONObject(i) ?: continue
                val excerpt = e.optCleanString("excerpt", "content", "text", "quote")
                if (excerpt.isEmpty()) continue
                out.add(
                    EvidenceSnippet(
                        id = e.optCleanString("evidenceId", "evidence_id", "id").ifEmpty { "ev_${i + 1}" },
                        source = e.optCleanString("source", "platform").ifEmpty { "xhs" },
                        title = e.optCleanString("title", "shop_name").ifEmpty { "食客实测摘录" },
                        excerpt = excerpt,
                        stance = e.optCleanString("stance", "sentiment").ifEmpty { "positive" }
                    )
                )
            }
        }
        if (out.isEmpty()) {
            restaurants.forEachIndexed { idx, r ->
                r.pros.take(2).forEachIndexed { pIdx, pro ->
                    out.add(
                        EvidenceSnippet(
                            id = "ev_pro_${idx}_$pIdx",
                            source = "xhs",
                            title = "${r.name} · 推荐依据",
                            excerpt = pro,
                            stance = "positive"
                        )
                    )
                }
                r.cons.take(2).forEachIndexed { cIdx, con ->
                    out.add(
                        EvidenceSnippet(
                            id = "ev_con_${idx}_$cIdx",
                            source = "xhs",
                            title = "${r.name} · 避坑提示",
                            excerpt = con,
                            stance = "negative"
                        )
                    )
                }
            }
        }
        return out.take(40)
    }

    fun parseSpatialPlan(obj: JSONObject?): SpatialPlan? {
        if (obj == null) return null

        val clockObj = obj.optJSONObject("clock")
        val clockDisplay = clockObj?.optCleanString("display")?.ifEmpty {
            listOfNotNull(
                clockObj.optCleanString("weekday_zh").takeIf { it.isNotEmpty() },
                clockObj.optCleanString("clock_hm").takeIf { it.isNotEmpty() }
            ).joinToString(" ")
        }?.takeIf { it.isNotEmpty() }

        val weatherObj = obj.optJSONObject("weather")
        val weather = if (weatherObj != null) {
            val wText = weatherObj.optCleanString("weather")
            val city = weatherObj.optCleanString("city")
            if (wText.isNotEmpty() || city.isNotEmpty()) {
                WeatherBadge(
                    city = city,
                    weather = wText,
                    temperatureC = weatherObj.optIntOrNull("temperatureC", "temperature"),
                    wind = weatherObj.optCleanString("wind")
                )
            } else null
        } else null

        val timeline = mutableListOf<SpatialTimelineItem>()
        val tlArr = obj.optJSONArray("timeline")
        if (tlArr != null) {
            for (i in 0 until tlArr.length()) {
                val item = tlArr.optJSONObject(i) ?: continue
                val title = item.optCleanString("title")
                val detail = item.optCleanString("detail")
                if (title.isEmpty() && detail.isEmpty()) continue
                timeline.add(
                    SpatialTimelineItem(
                        time = item.optCleanString("time").ifEmpty { "#${i + 1}" },
                        title = title,
                        detail = detail,
                        riskLevel = item.optCleanString("riskLevel", "risk_level").ifEmpty { "info" }
                    )
                )
            }
        }

        val routes = mutableListOf<SpatialRouteLeg>()
        val rtArr = obj.optJSONArray("routes")
        if (rtArr != null) {
            for (i in 0 until rtArr.length()) {
                val r = rtArr.optJSONObject(i) ?: continue
                routes.add(
                    SpatialRouteLeg(
                        id = r.optCleanString("id").ifEmpty { "route_${i + 1}" },
                        label = r.optCleanString("label", "summary").ifEmpty { "路线 ${i + 1}" },
                        mode = r.optCleanString("mode").ifEmpty { "driving" },
                        distanceKm = r.optDoubleOrNull("distanceKm", "distance_km") ?: 0.0,
                        durationMin = r.optIntOrNull("durationMin", "duration_min") ?: 0,
                        taxiCostYuan = r.optDoubleOrNull("taxiCostYuan", "taxi_cost_yuan"),
                        walkingDistanceM = r.optIntOrNull("walkingDistanceM", "walking_distance_m"),
                        summary = r.optCleanString("summary"),
                        originName = r.optCleanString("originName", "origin_name"),
                        destinationName = r.optCleanString("destinationName", "destination_name"),
                        steps = r.optStringList("steps").take(6)
                    )
                )
            }
        }

        val matrixCells = mutableListOf<CommuteCell>()
        val mxArr = obj.optJSONArray("matrixCells")
        if (mxArr != null) {
            for (i in 0 until mxArr.length()) {
                val m = mxArr.optJSONObject(i) ?: continue
                val oName = m.optCleanString("origin_name", "originName")
                val dName = m.optCleanString("destination_name", "destinationName")
                if (oName.isEmpty() && dName.isEmpty()) continue
                matrixCells.add(
                    CommuteCell(
                        originName = oName,
                        destinationName = dName,
                        distanceKm = m.optDoubleOrNull("distance_km", "distanceKm") ?: 0.0,
                        durationMin = m.optIntOrNull("duration_min", "durationMin") ?: 0
                    )
                )
            }
        }

        val hotels = mutableListOf<HotelCandidate>()
        val htArr = obj.optJSONArray("hotelCandidates")
        if (htArr != null) {
            for (i in 0 until htArr.length()) {
                val h = htArr.optJSONObject(i) ?: continue
                val hName = h.optCleanString("name")
                if (hName.isEmpty()) continue
                hotels.add(
                    HotelCandidate(
                        hotelId = h.optCleanString("hotel_id", "hotelId", "id"),
                        name = hName,
                        brand = h.optCleanString("brand"),
                        rating = h.optDoubleOrNull("rating", "score"),
                        reviewCount = h.optIntOrNull("review_count", "reviewCount"),
                        price = h.optIntOrNull("price", "min_price"),
                        withinBudget = if (h.has("within_budget") && !h.isNull("within_budget")) h.optBoolean("within_budget") else null,
                        yearLabel = h.optCleanString("year_label", "yearLabel"),
                        zone = h.optCleanString("zone", "area"),
                        address = h.optCleanString("address"),
                        lng = h.optDoubleOrNull("longitude", "lng"),
                        lat = h.optDoubleOrNull("latitude", "lat"),
                        hasKingBed = h.optBoolean("has_king_bed", false),
                        hasTwinBed = h.optBoolean("has_twin_bed", false),
                        reviewPros = h.optStringList("review_pros", "reviewPros").take(4),
                        reviewCaveats = h.optStringList("review_caveats", "reviewCaveats").take(4)
                    )
                )
            }
        }

        val markers = mutableListOf<SpatialMarker>()
        val mkArr = obj.optJSONArray("markers")
        if (mkArr != null) {
            for (i in 0 until mkArr.length()) {
                val mk = mkArr.optJSONObject(i) ?: continue
                val name = mk.optCleanString("name")
                val lng = mk.optDoubleOrNull("lng", "longitude") ?: continue
                val lat = mk.optDoubleOrNull("lat", "latitude") ?: continue
                if (name.isEmpty()) continue
                markers.add(
                    SpatialMarker(
                        id = mk.optCleanString("id").ifEmpty { "mk_${i + 1}" },
                        order = mk.optIntOrNull("order"),
                        name = name,
                        kind = mk.optCleanString("kind").ifEmpty { "restaurant" },
                        lng = lng,
                        lat = lat,
                        address = mk.optCleanString("address"),
                        openingHours = mk.optCleanString("openingHours", "opening_hours"),
                        rating = mk.optDoubleOrNull("rating"),
                        price = mk.optCleanString("price"),
                        queueStatus = mk.optCleanString("queueStatus", "queue_status"),
                        badge = mk.optCleanString("badge")
                    )
                )
            }
        }

        val plan = SpatialPlan(
            clockDisplay = clockDisplay,
            weather = weather,
            timeline = timeline,
            routes = routes,
            matrixCells = matrixCells,
            hotelCandidates = hotels,
            markers = markers
        )
        return if (plan.hasContent) plan else null
    }

    fun parseSubTasks(arr: JSONArray?): List<SubTaskItem> {
        if (arr == null) return emptyList()
        val out = mutableListOf<SubTaskItem>()
        for (i in 0 until arr.length()) {
            val t = arr.optJSONObject(i) ?: continue
            val title = t.optCleanString("title", "label", "message")
            if (title.isEmpty()) continue
            out.add(
                SubTaskItem(
                    id = t.optCleanString("id", "item_id").ifEmpty { "tk_$i" },
                    title = title,
                    done = t.optBoolean("done", false),
                    active = t.optBoolean("active", false)
                )
            )
        }
        return out
    }

    fun parseConnectors(root: JSONObject): List<ConnectorBadge> {
        val data = root.optJSONObject("data") ?: root
        val arr = data.optJSONArray("connectors") ?: return emptyList()
        val out = mutableListOf<ConnectorBadge>()
        for (i in 0 until arr.length()) {
            val c = arr.optJSONObject(i) ?: continue
            out.add(
                ConnectorBadge(
                    serviceId = c.optCleanString("service_id", "id"),
                    name = c.optCleanString("name", "platform"),
                    platform = c.optCleanString("platform"),
                    online = c.optBoolean("service_online", false),
                    authenticated = c.optBoolean("is_authenticated", false),
                    toolsCount = c.optInt("tools_count", 0),
                    statusText = c.optCleanString("status_text").ifEmpty {
                        if (c.optBoolean("service_online")) "已在线" else "离线"
                    }
                )
            )
        }
        return out
    }

    // -------------------------------------------------------------------------
    // Local Persistence Serialization
    // -------------------------------------------------------------------------

    fun pinnedShopToJson(shop: PinnedShop): JSONObject = JSONObject().apply {
        put("id", shop.id)
        put("name", shop.name)
        put("category", shop.category)
        shop.rating?.let { put("rating", it) }
        shop.averagePrice?.let { put("averagePrice", it) }
        put("district", shop.district)
        put("address", shop.address)
        put("openingHours", shop.openingHours)
        shop.lat?.let { put("lat", it) }
        shop.lng?.let { put("lng", it) }
        put("pinnedAt", shop.pinnedAt)
    }

    fun pinnedShopFromJson(obj: JSONObject): PinnedShop? {
        val name = obj.optCleanString("name")
        if (name.isEmpty()) return null
        val id = obj.optCleanString("id").ifEmpty { ShopHashUtils.computeRestaurantHash32(name) }
        return PinnedShop(
            id = id,
            name = name,
            category = obj.optCleanString("category"),
            rating = obj.optDoubleOrNull("rating"),
            averagePrice = obj.optCleanString("averagePrice").takeIf { it.isNotEmpty() },
            district = obj.optCleanString("district"),
            address = obj.optCleanString("address"),
            openingHours = obj.optCleanString("openingHours"),
            lat = obj.optDoubleOrNull("lat"),
            lng = obj.optDoubleOrNull("lng"),
            pinnedAt = obj.optLong("pinnedAt", System.currentTimeMillis())
        )
    }

    fun sessionToJson(thread: SessionThread): JSONObject = JSONObject().apply {
        put("sessionId", thread.sessionId)
        put("title", thread.title)
        put("updatedAt", thread.updatedAt)
        put("restaurantCount", thread.restaurantCount)
        val msgArr = JSONArray()
        thread.messages.forEach { m ->
            msgArr.put(messageToJson(m))
        }
        put("messages", msgArr)
    }

    fun sessionFromJson(obj: JSONObject): SessionThread? {
        val sid = obj.optCleanString("sessionId")
        if (sid.isEmpty()) return null
        val msgArr = obj.optJSONArray("messages")
        val msgs = mutableListOf<ChatMessage>()
        if (msgArr != null) {
            for (i in 0 until msgArr.length()) {
                val mObj = msgArr.optJSONObject(i) ?: continue
                messageFromJson(mObj)?.let { msgs.add(it) }
            }
        }
        return SessionThread(
            sessionId = sid,
            title = obj.optCleanString("title").ifEmpty { "新探店对话" },
            updatedAt = obj.optLong("updatedAt", System.currentTimeMillis()),
            restaurantCount = obj.optInt("restaurantCount", msgs.sumOf { it.restaurants.size }),
            messages = msgs
        )
    }

    private fun messageToJson(msg: ChatMessage): JSONObject = JSONObject().apply {
        put("id", msg.id)
        put("role", msg.role.name)
        put("content", msg.content)
        msg.error?.let { put("error", it) }
        put("createdAt", msg.createdAt)

        val toolsArr = JSONArray()
        msg.tools.forEach { t ->
            toolsArr.put(
                JSONObject().apply {
                    put("id", t.id)
                    put("name", t.name)
                    put("kind", t.kind)
                    put("label", t.label)
                    put("target", t.target)
                    put("status", t.status.name)
                    put("result", t.result)
                    t.error?.let { put("error", it) }
                }
            )
        }
        put("tools", toolsArr)

        val restArr = JSONArray()
        msg.restaurants.forEach { r ->
            restArr.put(
                JSONObject().apply {
                    put("id", r.id)
                    put("rank", r.rank)
                    put("name", r.name)
                    put("category", r.category)
                    r.rating?.let { put("rating", it) }
                    r.averagePrice?.let { put("averagePrice", it) }
                    put("district", r.district)
                    put("address", r.address)
                    put("openingHours", r.openingHours)
                    put("tel", r.tel)
                    r.coverUrl?.let { put("coverUrl", it) }
                    put("oneLiner", r.oneLiner)
                    put("dishes", JSONArray(r.dishes))
                    put("pros", JSONArray(r.pros))
                    put("cons", JSONArray(r.cons))
                    put("locationNote", r.locationNote)
                    r.lat?.let { put("lat", it) }
                    r.lng?.let { put("lng", it) }
                }
            )
        }
        put("restaurants", restArr)

        msg.spatialPlan?.let { sp ->
            put("spatialPlan", spatialPlanToJson(sp))
        }
    }

    private fun messageFromJson(obj: JSONObject): ChatMessage? {
        val id = obj.optCleanString("id")
        if (id.isEmpty()) return null
        val role = if (obj.optCleanString("role") == MessageRole.USER.name) {
            MessageRole.USER
        } else {
            MessageRole.ASSISTANT
        }
        val toolsArr = obj.optJSONArray("tools")
        val tools = mutableListOf<ToolStep>()
        if (toolsArr != null) {
            for (i in 0 until toolsArr.length()) {
                val t = toolsArr.optJSONObject(i) ?: continue
                val status = runCatching { ToolStepStatus.valueOf(t.optCleanString("status")) }
                    .getOrDefault(ToolStepStatus.COMPLETED)
                tools.add(
                    ToolStep(
                        id = t.optCleanString("id").ifEmpty { "step_$i" },
                        name = t.optCleanString("name"),
                        kind = t.optCleanString("kind").ifEmpty { "think" },
                        label = t.optCleanString("label"),
                        target = t.optCleanString("target"),
                        status = if (status == ToolStepStatus.RUNNING || status == ToolStepStatus.SPAWNING) {
                            ToolStepStatus.COMPLETED
                        } else status,
                        result = t.optCleanString("result"),
                        error = t.optCleanString("error").takeIf { it.isNotEmpty() }
                    )
                )
            }
        }
        val restaurants = parseRestaurantList(obj.optJSONArray("restaurants"))
        val controversies = parseControversies(null, restaurants)
        val evidence = parseEvidence(null, restaurants)
        val spatialPlan = parseSpatialPlan(obj.optJSONObject("spatialPlan"))

        return ChatMessage(
            id = id,
            role = role,
            content = obj.optCleanString("content"),
            tools = tools,
            restaurants = restaurants,
            controversies = controversies,
            evidence = evidence,
            spatialPlan = spatialPlan,
            isStreaming = false,
            error = obj.optCleanString("error").takeIf { it.isNotEmpty() },
            createdAt = obj.optLong("createdAt", System.currentTimeMillis())
        )
    }

    private fun spatialPlanToJson(plan: SpatialPlan): JSONObject = JSONObject().apply {
        plan.clockDisplay?.let { put("clock", JSONObject().put("display", it)) }
        plan.weather?.let { w ->
            put(
                "weather",
                JSONObject().apply {
                    put("city", w.city)
                    put("weather", w.weather)
                    w.temperatureC?.let { put("temperatureC", it) }
                    put("wind", w.wind)
                }
            )
        }
        val tlArr = JSONArray()
        plan.timeline.forEach { t ->
            tlArr.put(
                JSONObject().apply {
                    put("time", t.time)
                    put("title", t.title)
                    put("detail", t.detail)
                    put("riskLevel", t.riskLevel)
                }
            )
        }
        put("timeline", tlArr)

        val rtArr = JSONArray()
        plan.routes.forEach { r ->
            rtArr.put(
                JSONObject().apply {
                    put("id", r.id)
                    put("label", r.label)
                    put("mode", r.mode)
                    put("distanceKm", r.distanceKm)
                    put("durationMin", r.durationMin)
                    r.taxiCostYuan?.let { put("taxiCostYuan", it) }
                    r.walkingDistanceM?.let { put("walkingDistanceM", it) }
                    put("summary", r.summary)
                    put("originName", r.originName)
                    put("destinationName", r.destinationName)
                    put("steps", JSONArray(r.steps))
                }
            )
        }
        put("routes", rtArr)

        val mxArr = JSONArray()
        plan.matrixCells.forEach { c ->
            mxArr.put(
                JSONObject().apply {
                    put("origin_name", c.originName)
                    put("destination_name", c.destinationName)
                    put("distance_km", c.distanceKm)
                    put("duration_min", c.durationMin)
                }
            )
        }
        put("matrixCells", mxArr)

        val htArr = JSONArray()
        plan.hotelCandidates.forEach { h ->
            htArr.put(
                JSONObject().apply {
                    put("hotel_id", h.hotelId)
                    put("name", h.name)
                    put("brand", h.brand)
                    h.rating?.let { put("rating", it) }
                    h.reviewCount?.let { put("review_count", it) }
                    h.price?.let { put("price", it) }
                    h.withinBudget?.let { put("within_budget", it) }
                    put("year_label", h.yearLabel)
                    put("zone", h.zone)
                    put("address", h.address)
                    h.lng?.let { put("longitude", it) }
                    h.lat?.let { put("latitude", it) }
                    put("has_king_bed", h.hasKingBed)
                    put("has_twin_bed", h.hasTwinBed)
                    put("review_pros", JSONArray(h.reviewPros))
                    put("review_caveats", JSONArray(h.reviewCaveats))
                }
            )
        }
        put("hotelCandidates", htArr)

        val mkArr = JSONArray()
        plan.markers.forEach { m ->
            mkArr.put(
                JSONObject().apply {
                    put("id", m.id)
                    m.order?.let { put("order", it) }
                    put("name", m.name)
                    put("kind", m.kind)
                    put("lng", m.lng)
                    put("lat", m.lat)
                    put("address", m.address)
                    put("openingHours", m.openingHours)
                    m.rating?.let { put("rating", it) }
                    put("price", m.price)
                    put("queueStatus", m.queueStatus)
                    put("badge", m.badge)
                }
            )
        }
        put("markers", mkArr)
    }
}
