package com.foodagent.app.feature.spatial

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Navigation
import androidx.compose.material3.Icon
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.foodagent.app.R
import com.foodagent.app.core.external.ExternalAppLauncher
import com.foodagent.app.core.model.CommuteCell
import com.foodagent.app.core.model.HotelCandidate
import com.foodagent.app.core.model.SpatialPlan
import com.foodagent.app.core.model.SpatialRouteLeg
import com.foodagent.app.core.model.SpatialTimelineItem
import com.foodagent.app.ui.theme.AccentAmber
import com.foodagent.app.ui.theme.AccentAmberSoft
import com.foodagent.app.ui.theme.AccentBlue
import com.foodagent.app.ui.theme.AccentBlueSoft
import com.foodagent.app.ui.theme.AccentGreen
import com.foodagent.app.ui.theme.AccentGreenSoft
import com.foodagent.app.ui.theme.AccentOrange
import com.foodagent.app.ui.theme.AccentOrangeSoft
import com.foodagent.app.ui.theme.AccentRed
import com.foodagent.app.ui.theme.AccentRedSoft
import com.foodagent.app.ui.theme.AccentViolet
import com.foodagent.app.ui.theme.AccentVioletBorder
import com.foodagent.app.ui.theme.AccentVioletSoft
import com.foodagent.app.ui.theme.BorderGray
import com.foodagent.app.ui.theme.BorderSubtle
import com.foodagent.app.ui.theme.BrandCharcoal
import com.foodagent.app.ui.theme.CanvasGray
import com.foodagent.app.ui.theme.InkMuted
import com.foodagent.app.ui.theme.InkPrimary
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite
import java.util.Locale

/**
 * Figma Screen 04: Multi-source reasoning chain pill + Horizontal swipeable Ctrip hotel carousel
 * + Dynamic closing-time itinerary timeline + AMap route legs + Pluggable Map Slot footer.
 */
@Composable
fun SpatialItinerarySection(
    plan: SpatialPlan,
    mapRenderer: SpatialMapRenderer = PlaceholderMapSlotRenderer,
    onAskFollowUp: (String) -> Unit,
    modifier: Modifier = Modifier
) {
    if (!plan.hasContent) return

    Column(
        modifier = modifier.fillMaxWidth(),
        verticalArrangement = Arrangement.spacedBy(11.dp)
    ) {
        // 1. Multi-Source Autonomous Chain Strip (Figma Screen 04 top pill)
        val hasHotels = plan.hotelCandidates.isNotEmpty()
        val commuteCount = (plan.matrixCells.size + plan.routes.size)
        if (hasHotels || commuteCount > 0 || plan.weather != null) {
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(12.dp),
                color = PureWhite,
                shadowElevation = 1.dp,
                tonalElevation = 0.dp,
                border = BorderStroke(1.dp, BorderGray)
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState())
                        .padding(horizontal = 10.dp, vertical = 8.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    val zoneLabel = plan.hotelCandidates.firstOrNull()?.zone?.takeIf { it.isNotBlank() }
                        ?: plan.weather?.city?.takeIf { it.isNotBlank() }
                        ?: "餐饮聚簇区"
                    MicroPill(zoneLabel.take(8), AccentOrangeSoft, AccentOrange)
                    if (hasHotels) {
                        Text("→", fontSize = 11.sp, fontWeight = FontWeight.Bold, color = InkMuted)
                        MicroPill("携程房评 ${plan.hotelCandidates.size} 家", AccentVioletSoft, AccentViolet)
                    }
                    if (commuteCount > 0) {
                        Text("→", fontSize = 11.sp, fontWeight = FontWeight.Bold, color = InkMuted)
                        MicroPill("高德算路 $commuteCount 组", AccentBlueSoft, AccentBlue)
                    }
                    plan.weather?.let { w ->
                        val temp = w.temperatureC?.let { "${it}°C" }.orEmpty()
                        val wStr = listOf(w.weather, temp).filter { it.isNotBlank() }.joinToString(" ")
                        if (wStr.isNotBlank()) {
                            MicroPill(wStr, CanvasGray, InkSecondary)
                        }
                    }
                }
            }
        }

        // 2. Horizontal Swipeable Ctrip Hotel Carousel (Hero #1 + Peeking #2)
        if (plan.hotelCandidates.isNotEmpty()) {
            LazyRow(
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                contentPadding = PaddingValues(end = 12.dp),
                modifier = Modifier.fillMaxWidth()
            ) {
                itemsIndexed(
                    items = plan.hotelCandidates,
                    key = { idx, h -> h.hotelId.ifEmpty { "${h.name}_$idx" } }
                ) { index, hotel ->
                    val matchedCells = plan.matrixCells.filter { cell ->
                        cell.originName.contains(hotel.name.take(4)) ||
                            hotel.name.contains(cell.originName.take(4))
                    }.ifEmpty { plan.matrixCells }.take(2)

                    HotelCarouselCard(
                        hotel = hotel,
                        isPrimaryHero = index == 0,
                        commuteCells = matchedCells,
                        onSelectForPlan = {
                            onAskFollowUp("我准备订「${hotel.name}」，请以这家酒店为起点帮我把早茶、小吃和正餐的出发时间、路程与闭店风险排一下。")
                        }
                    )
                }
            }
        }

        // 3. Dynamic Itinerary Timeline Card (with 营业时间 & 防打烊预警)
        if (plan.timeline.isNotEmpty()) {
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(16.dp),
                color = PureWhite,
                shadowElevation = 2.dp,
                tonalElevation = 0.dp,
                border = BorderStroke(1.dp, BorderGray)
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(13.dp),
                    verticalArrangement = Arrangement.spacedBy(9.dp)
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            text = plan.clockDisplay?.let { "动态行程时间轴 · $it" } ?: "动态行程时间轴",
                            fontSize = 13.5.sp,
                            fontWeight = FontWeight.Bold,
                            color = InkPrimary
                        )
                        MicroPill("含营业时间校验", AccentGreenSoft, AccentGreen)
                    }

                    plan.timeline.forEach { item ->
                        TimelineNodeCard(item)
                    }
                }
            }
        }

        // 4. Measured AMap Route Legs Card
        if (plan.routes.isNotEmpty()) {
            val context = LocalContext.current
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(16.dp),
                color = PureWhite,
                shadowElevation = 1.5.dp,
                tonalElevation = 0.dp,
                border = BorderStroke(1.dp, BorderGray)
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(13.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    Text(
                        text = "高德实测通行路段 (${plan.routes.size})",
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkPrimary
                    )
                    plan.routes.take(6).forEach { leg ->
                        RouteLegRow(
                            leg = leg,
                            onNavigate = {
                                val destMarker = plan.markers.firstOrNull {
                                    it.name == leg.destinationName || leg.destinationName.contains(it.name)
                                }
                                ExternalAppLauncher.openAmapRoute(
                                    context = context,
                                    originName = leg.originName,
                                    destinationName = leg.destinationName.ifEmpty { leg.label },
                                    destLat = destMarker?.lat,
                                    destLng = destMarker?.lng,
                                    mode = leg.mode
                                )
                            }
                        )
                    }
                }
            }
        }

        // 5. Compact Commute Matrix fallback when routes are sparse & hotels empty
        if (plan.matrixCells.isNotEmpty() && plan.routes.isEmpty() && plan.hotelCandidates.isEmpty()) {
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(16.dp),
                color = PureWhite,
                shadowElevation = 1.5.dp,
                tonalElevation = 0.dp,
                border = BorderStroke(1.dp, BorderGray)
            ) {
                Column(
                    modifier = Modifier.padding(13.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    Text("多点通勤实测矩阵", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = InkPrimary)
                    plan.matrixCells.take(6).forEach { cell ->
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(9.dp))
                                .background(CanvasGray)
                                .padding(horizontal = 10.dp, vertical = 7.dp),
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = "${cell.originName} ↔ ${cell.destinationName}",
                                fontSize = 11.5.sp,
                                color = InkSecondary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f)
                            )
                            Spacer(Modifier.width(8.dp))
                            Text(
                                text = "${String.format(Locale.US, "%.1f", cell.distanceKm)}km · ${cell.durationMin}分",
                                fontSize = 11.5.sp,
                                fontWeight = FontWeight.SemiBold,
                                color = InkPrimary
                            )
                        }
                    }
                }
            }
        }

        // 6. Pluggable Map Slot Footer Bar
        mapRenderer.Render(
            plan = plan,
            selectedMarkerId = null,
            modifier = Modifier.fillMaxWidth()
        )
    }
}

@Composable
private fun HotelCarouselCard(
    hotel: HotelCandidate,
    isPrimaryHero: Boolean,
    commuteCells: List<CommuteCell>,
    onSelectForPlan: () -> Unit
) {
    val context = LocalContext.current
    val borderStroke = if (isPrimaryHero) {
        BorderStroke(1.5.dp, AccentVioletBorder)
    } else {
        BorderStroke(1.dp, BorderGray)
    }

    Surface(
        modifier = Modifier.width(304.dp),
        shape = RoundedCornerShape(16.dp),
        color = PureWhite,
        shadowElevation = 2.dp,
        tonalElevation = 0.dp,
        border = borderStroke
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            // Top Row: Hotel Room Photo + Title + Price/Budget/Year Badges
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                verticalAlignment = Alignment.Top
            ) {
                Image(
                    painter = painterResource(R.drawable.img_hotel_modern),
                    contentDescription = hotel.name,
                    contentScale = ContentScale.Crop,
                    modifier = Modifier
                        .width(84.dp)
                        .height(68.dp)
                        .clip(RoundedCornerShape(10.dp))
                )

                Column(
                    modifier = Modifier.weight(1f),
                    verticalArrangement = Arrangement.spacedBy(4.dp)
                ) {
                    Text(
                        text = hotel.name,
                        fontSize = 13.5.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkPrimary,
                        maxLines = 2,
                        overflow = TextOverflow.Ellipsis,
                        lineHeight = 18.sp
                    )

                    Row(
                        horizontalArrangement = Arrangement.spacedBy(5.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        if (hotel.price != null && hotel.price > 0) {
                            Text(
                                text = "¥${hotel.price}/晚",
                                fontSize = 15.5.sp,
                                fontWeight = FontWeight.Bold,
                                color = if (hotel.withinBudget == true) AccentGreen else InkPrimary
                            )
                        }
                        if (hotel.withinBudget == true) {
                            MicroPill("预算内", AccentGreenSoft, AccentGreen)
                        }
                        if (hotel.yearLabel.isNotBlank()) {
                            MicroPill(hotel.yearLabel.replace("年", ""), AccentVioletSoft, AccentViolet)
                        }
                    }

                    val bedLabel = when {
                        hotel.hasKingBed && hotel.hasTwinBed -> "大床/双床"
                        hotel.hasKingBed -> "大床"
                        hotel.hasTwinBed -> "双床"
                        else -> ""
                    }
                    val meta = listOfNotNull(
                        hotel.rating?.takeIf { it > 0 }?.let { "★ ${String.format(Locale.US, "%.1f", it)}" },
                        hotel.brand.takeIf { it.isNotBlank() },
                        bedLabel.takeIf { it.isNotBlank() }
                    ).joinToString(" · ")
                    if (meta.isNotEmpty()) {
                        Text(
                            text = meta,
                            fontSize = 10.5.sp,
                            fontWeight = FontWeight.Medium,
                            color = InkMuted,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
            }

            // Unified Recessed Review Box (Pros + Caveats)
            if (hotel.reviewPros.isNotEmpty() || hotel.reviewCaveats.isNotEmpty()) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(10.dp))
                        .background(CanvasGray)
                        .padding(horizontal = 10.dp, vertical = 8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp)
                ) {
                    if (hotel.reviewPros.isNotEmpty()) {
                        Text(
                            text = "✓ 住客好评：${hotel.reviewPros.take(2).joinToString("，")}",
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Medium,
                            color = AccentGreen,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                            lineHeight = 16.sp
                        )
                    }
                    if (hotel.reviewCaveats.isNotEmpty()) {
                        Text(
                            text = "! 留意提醒：${hotel.reviewCaveats.take(2).joinToString("，")}",
                            fontSize = 11.sp,
                            color = AccentAmber,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                            lineHeight = 16.sp
                        )
                    }
                }
            }

            // AMap Measured Commute Pills
            if (commuteCells.isNotEmpty()) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    commuteCells.forEach { cell ->
                        val shortDest = cell.destinationName.take(6)
                        MicroPill(
                            text = "→ $shortDest ${String.format(Locale.US, "%.1f", cell.distanceKm)}km·${cell.durationMin}分",
                            bg = AccentBlueSoft,
                            fg = AccentBlue
                        )
                    }
                }
            }

            // Dual Action Buttons
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .clip(RoundedCornerShape(10.dp))
                        .background(CanvasGray)
                        .border(1.dp, BorderSubtle, RoundedCornerShape(10.dp))
                        .clickable {
                            ExternalAppLauncher.openCtripHotel(context, hotel.hotelId, hotel.name)
                        }
                        .padding(vertical = 8.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text("携程看房", fontSize = 12.sp, fontWeight = FontWeight.Medium, color = InkPrimary)
                }

                Box(
                    modifier = Modifier
                        .weight(1f)
                        .clip(RoundedCornerShape(10.dp))
                        .background(BrandCharcoal)
                        .clickable(onClick = onSelectForPlan)
                        .padding(vertical = 8.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text("选定排行程", fontSize = 12.sp, fontWeight = FontWeight.Bold, color = PureWhite)
                }
            }
        }
    }
}

@Composable
private fun TimelineNodeCard(item: SpatialTimelineItem) {
    val (dotColor, bgTint, badgeLabel) = when (item.riskLevel.lowercase()) {
        "danger", "high", "error" -> Triple(AccentRed, AccentRedSoft, "防打烊预警")
        "warn", "warning" -> Triple(AccentAmber, AccentAmberSoft, "排队提醒")
        "ok", "safe" -> Triple(AccentGreen, AccentGreenSoft, "顺畅")
        else -> Triple(AccentBlue, CanvasGray, "节点")
    }

    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(bgTint)
            .padding(horizontal = 11.dp, vertical = 9.dp),
        verticalAlignment = Alignment.Top,
        horizontalArrangement = Arrangement.spacedBy(9.dp)
    ) {
        Box(
            modifier = Modifier
                .padding(top = 5.dp)
                .size(8.dp)
                .clip(CircleShape)
                .background(dotColor)
        )
        Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(3.dp)) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                Text(
                    text = item.time,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Bold,
                    color = dotColor
                )
                Text(
                    text = item.title,
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.Bold,
                    color = InkPrimary,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f, fill = false)
                )
                MicroPill(badgeLabel, PureWhite, dotColor)
            }
            if (item.detail.isNotBlank()) {
                Text(
                    text = item.detail,
                    fontSize = 11.5.sp,
                    color = InkSecondary,
                    lineHeight = 16.5.sp
                )
            }
        }
    }
}

@Composable
private fun RouteLegRow(
    leg: SpatialRouteLeg,
    onNavigate: () -> Unit
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(11.dp))
            .background(CanvasGray)
            .padding(horizontal = 11.dp, vertical = 9.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            val title = if (leg.originName.isNotBlank() && leg.destinationName.isNotBlank()) {
                "${leg.originName} → ${leg.destinationName}"
            } else {
                leg.label
            }
            Text(
                text = title,
                fontSize = 12.sp,
                fontWeight = FontWeight.SemiBold,
                color = InkPrimary,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
            val metaParts = buildList {
                if (leg.distanceKm > 0) add(String.format(Locale.US, "%.1f km", leg.distanceKm))
                if (leg.durationMin > 0) add("约 ${leg.durationMin} 分钟")
                leg.taxiCostYuan?.takeIf { it > 0 }?.let { add("打车约 ¥${it.toInt()}") }
                leg.walkingDistanceM?.takeIf { it > 0 }?.let { add("步行 ${it}m") }
            }
            if (metaParts.isNotEmpty()) {
                Text(
                    text = metaParts.joinToString(" · "),
                    fontSize = 11.sp,
                    color = InkMuted
                )
            }
        }
        Spacer(Modifier.width(8.dp))
        Row(
            modifier = Modifier
                .clip(RoundedCornerShape(999.dp))
                .background(AccentBlueSoft)
                .clickable(onClick = onNavigate)
                .padding(horizontal = 10.dp, vertical = 5.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(3.dp)
        ) {
            Icon(
                imageVector = Icons.Outlined.Navigation,
                contentDescription = null,
                tint = AccentBlue,
                modifier = Modifier.size(12.dp)
            )
            Text("导航", fontSize = 11.sp, fontWeight = FontWeight.SemiBold, color = AccentBlue)
        }
    }
}

@Composable
private fun MicroPill(text: String, bg: Color, fg: Color) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(999.dp))
            .background(bg)
            .padding(horizontal = 7.dp, vertical = 3.dp)
    ) {
        Text(
            text = text,
            fontSize = 10.sp,
            fontWeight = FontWeight.SemiBold,
            color = fg,
            maxLines = 1
        )
    }
}
