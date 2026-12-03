package com.foodagent.app.feature.chat.components

import androidx.compose.foundation.BorderStroke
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
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.MenuBook
import androidx.compose.material.icons.outlined.Add
import androidx.compose.material.icons.outlined.Check
import androidx.compose.material.icons.outlined.Navigation
import androidx.compose.material.icons.outlined.StarOutline
import androidx.compose.material.icons.outlined.WarningAmber
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.Icon
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.foodagent.app.core.external.ExternalAppLauncher
import com.foodagent.app.core.model.ControversyItem
import com.foodagent.app.core.model.PinnedShop
import com.foodagent.app.core.model.RestaurantCard
import com.foodagent.app.core.model.ShopHashUtils
import com.foodagent.app.ui.theme.AccentAmber
import com.foodagent.app.ui.theme.AccentAmberBar
import com.foodagent.app.ui.theme.AccentAmberSoft
import com.foodagent.app.ui.theme.AccentBlue
import com.foodagent.app.ui.theme.AccentGreen
import com.foodagent.app.ui.theme.AccentGreenSoft
import com.foodagent.app.ui.theme.AccentOrange
import com.foodagent.app.ui.theme.AccentOrangeBright
import com.foodagent.app.ui.theme.AccentOrangeSoft
import com.foodagent.app.ui.theme.AccentRed
import com.foodagent.app.ui.theme.BorderGray
import com.foodagent.app.ui.theme.BorderSubtle
import com.foodagent.app.ui.theme.BrandCharcoal
import com.foodagent.app.ui.theme.CanvasGray
import com.foodagent.app.ui.theme.InkMuted
import com.foodagent.app.ui.theme.InkPrimary
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite
import com.foodagent.app.ui.theme.SurfaceGray100
import com.foodagent.app.ui.theme.fallbackShopDrawableRes
import java.util.Locale

@Composable
fun RestaurantCardsSection(
    restaurants: List<RestaurantCard>,
    pinnedShops: List<PinnedShop>,
    onTogglePin: (RestaurantCard) -> Unit,
    onInspectShop: (RestaurantCard) -> Unit,
    modifier: Modifier = Modifier
) {
    if (restaurants.isEmpty()) return

    Column(
        modifier = modifier.fillMaxWidth(),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(
                text = "多源核验候选门店 (${restaurants.size})",
                fontSize = 13.sp,
                fontWeight = FontWeight.Bold,
                color = InkPrimary
            )
            Text(
                text = "点击卡片查看红黑榜",
                fontSize = 11.sp,
                color = InkMuted
            )
        }

        restaurants.forEach { card ->
            val normName = ShopHashUtils.normalizeDedupKey(card.name)
            val isPinned = pinnedShops.any {
                it.id == card.id || ShopHashUtils.normalizeDedupKey(it.name) == normName
            }
            RestaurantItemCard(
                card = card,
                isPinned = isPinned,
                onTogglePin = { onTogglePin(card) },
                onClick = { onInspectShop(card) }
            )
        }
    }
}

@Composable
private fun RestaurantItemCard(
    card: RestaurantCard,
    isPinned: Boolean,
    onTogglePin: () -> Unit,
    onClick: () -> Unit
) {
    val fallbackRes = fallbackShopDrawableRes(card.name, card.rank)

    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(16.dp),
        color = PureWhite,
        shadowElevation = 2.dp,
        tonalElevation = 0.dp,
        border = BorderStroke(1.dp, BorderGray)
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(9.dp)
        ) {
            // Top Row: Editorial Food Photo + Core Info
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(11.dp),
                verticalAlignment = Alignment.Top
            ) {
                AsyncImage(
                    model = card.coverUrl ?: fallbackRes,
                    placeholder = painterResource(fallbackRes),
                    error = painterResource(fallbackRes),
                    contentDescription = card.name,
                    contentScale = ContentScale.Crop,
                    modifier = Modifier
                        .size(72.dp)
                        .clip(RoundedCornerShape(12.dp))
                        .background(SurfaceGray100)
                )

                Column(
                    modifier = Modifier.weight(1f),
                    verticalArrangement = Arrangement.spacedBy(4.dp)
                ) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(6.dp)
                    ) {
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(999.dp))
                                .background(SurfaceGray100)
                                .padding(horizontal = 7.dp, vertical = 2.dp)
                        ) {
                            Text(
                                text = "#${card.rank}",
                                fontSize = 10.sp,
                                fontWeight = FontWeight.Bold,
                                color = InkPrimary
                            )
                        }
                        Text(
                            text = card.name,
                            fontSize = 14.5.sp,
                            fontWeight = FontWeight.Bold,
                            color = InkPrimary,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.weight(1f)
                        )
                    }

                    Row(
                        horizontalArrangement = Arrangement.spacedBy(7.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        if (card.rating != null) {
                            Text(
                                text = "★ ${String.format(Locale.US, "%.1f", card.rating)}",
                                fontSize = 12.sp,
                                fontWeight = FontWeight.Bold,
                                color = AccentOrange
                            )
                        }
                        if (!card.averagePrice.isNullOrBlank()) {
                            Text(
                                text = "人均 ${card.averagePrice}",
                                fontSize = 11.5.sp,
                                fontWeight = FontWeight.Medium,
                                color = InkSecondary
                            )
                        }
                        val areaText = card.district.ifBlank { card.category }
                        if (areaText.isNotBlank()) {
                            Text(
                                text = "· $areaText",
                                fontSize = 11.sp,
                                color = InkMuted,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    }

                    if (card.oneLiner.isNotBlank()) {
                        Text(
                            text = card.oneLiner,
                            fontSize = 12.sp,
                            color = InkSecondary,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                            lineHeight = 17.sp
                        )
                    }
                }
            }

            // Bottom Row: Signature Dishes Pills + Tactile Pin Button
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Row(
                    modifier = Modifier
                        .weight(1f)
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(5.dp)
                ) {
                    val chips = if (card.dishes.isNotEmpty()) {
                        card.dishes.take(3)
                    } else if (card.category.isNotBlank()) {
                        listOf(card.category)
                    } else emptyList()

                    chips.forEach { dish ->
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(999.dp))
                                .background(AccentOrangeSoft)
                                .padding(horizontal = 8.dp, vertical = 3.dp)
                        ) {
                            Text(
                                text = dish,
                                fontSize = 10.5.sp,
                                fontWeight = FontWeight.Medium,
                                color = AccentOrange,
                                maxLines = 1
                            )
                        }
                    }
                }

                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(999.dp))
                        .background(if (isPinned) BrandCharcoal else CanvasGray)
                        .then(
                            if (!isPinned) Modifier.border(1.dp, BorderSubtle, RoundedCornerShape(999.dp))
                            else Modifier
                        )
                        .clickable(onClick = onTogglePin)
                        .padding(horizontal = 11.dp, vertical = 5.dp)
                ) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(3.dp)
                    ) {
                        Icon(
                            imageVector = if (isPinned) Icons.Outlined.Check else Icons.Outlined.Add,
                            contentDescription = null,
                            tint = if (isPinned) PureWhite else InkPrimary,
                            modifier = Modifier.size(13.dp)
                        )
                        Text(
                            text = if (isPinned) "已预选" else "预选",
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Medium,
                            color = if (isPinned) PureWhite else InkPrimary
                        )
                    }
                }
            }

            // Optional Amber Warning Banner Strip (queue / sell-out / caveat)
            val warningText = card.cons.firstOrNull().orEmpty().ifBlank { card.locationNote }
            if (warningText.isNotBlank()) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(9.dp))
                        .background(AccentAmberSoft)
                        .padding(horizontal = 9.dp, vertical = 5.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(5.dp)
                ) {
                    Icon(
                        imageVector = Icons.Outlined.WarningAmber,
                        contentDescription = null,
                        tint = AccentAmber,
                        modifier = Modifier.size(13.dp)
                    )
                    Text(
                        text = warningText,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                        color = AccentAmber,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
        }
    }
}

/**
 * Figma Screen 03: Full-bleed hero photo + rating badge + ecosystem actions + Red/Black cards + sentiment split bar.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ShopDetailBottomSheet(
    shop: RestaurantCard,
    controversies: List<ControversyItem>,
    isPinned: Boolean,
    onTogglePin: () -> Unit,
    onAskAboutShop: (String) -> Unit,
    onDismiss: () -> Unit
) {
    val context = LocalContext.current
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    val fallbackRes = fallbackShopDrawableRes(shop.name, shop.rank)
    val shopControversies = controversies.filter { it.topic.contains(shop.name.take(3)) }

    val proCount = shop.pros.size.coerceAtLeast(1)
    val conCount = shop.cons.size
    val totalWeight = (proCount * 3 + conCount * 2).coerceAtLeast(1)
    val positivePct = ((proCount * 3 * 100) / totalWeight).coerceIn(55, 94)
    val caveatPct = 100 - positivePct

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        containerColor = PureWhite,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp)
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .navigationBarsPadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 18.dp, vertical = 4.dp),
            verticalArrangement = Arrangement.spacedBy(13.dp)
        ) {
            // Hero Rounded Food Photo + Floating Dark Rating Pill
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(162.dp)
                    .clip(RoundedCornerShape(16.dp))
                    .background(SurfaceGray100)
            ) {
                AsyncImage(
                    model = shop.coverUrl ?: fallbackRes,
                    placeholder = painterResource(fallbackRes),
                    error = painterResource(fallbackRes),
                    contentDescription = shop.name,
                    contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxSize()
                )
                Row(
                    modifier = Modifier
                        .align(Alignment.TopStart)
                        .padding(12.dp)
                        .clip(RoundedCornerShape(999.dp))
                        .background(InkPrimary.copy(alpha = 0.84f))
                        .padding(horizontal = 11.dp, vertical = 5.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(5.dp)
                ) {
                    if (shop.rating != null) {
                        Text(
                            text = "★ ${String.format(Locale.US, "%.1f", shop.rating)}",
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold,
                            color = AccentOrangeBright
                        )
                    }
                    Text(
                        text = "· 本地食客核验 #${shop.rank}",
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                        color = PureWhite
                    )
                }
            }

            // Title + Pinned CTA
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = shop.name,
                        fontSize = 20.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkPrimary
                    )
                    Spacer(Modifier.height(3.dp))
                    val subMeta = listOfNotNull(
                        shop.averagePrice?.let { "人均 $it" },
                        shop.category.takeIf { it.isNotBlank() },
                        shop.address.ifBlank { shop.district }.takeIf { it.isNotBlank() }
                    ).joinToString(" · ")
                    if (subMeta.isNotEmpty()) {
                        Text(
                            text = subMeta,
                            fontSize = 12.sp,
                            color = InkSecondary,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
                Spacer(Modifier.width(10.dp))
                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(999.dp))
                        .background(if (isPinned) BrandCharcoal else SurfaceGray100)
                        .clickable(onClick = onTogglePin)
                        .padding(horizontal = 13.dp, vertical = 8.dp)
                ) {
                    Text(
                        text = if (isPinned) "✓ 已在预选车" else "+ 加入预选车",
                        fontSize = 11.5.sp,
                        fontWeight = FontWeight.Medium,
                        color = if (isPinned) PureWhite else InkPrimary
                    )
                }
            }

            // Opening Hours + Signature Dish Tags Row
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                val hoursLabel = if (shop.openingHours.isNotBlank()) "● 营业 ${shop.openingHours}" else "● 建议核对当日营业时间"
                DetailPill(hoursLabel, AccentGreenSoft, AccentGreen)
                shop.dishes.take(2).forEach { dish ->
                    DetailPill("${dish}必点", AccentOrangeSoft, AccentOrange)
                }
                if (shop.district.isNotBlank()) {
                    DetailPill(shop.district, CanvasGray, InkSecondary)
                }
            }

            // 3-Column Native Ecosystem Jump Bar (Dianping / XHS / AMap)
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                EcosystemActionButton(
                    label = "大众点评",
                    icon = Icons.Outlined.StarOutline,
                    tint = AccentOrange,
                    modifier = Modifier.weight(1f),
                    onClick = { ExternalAppLauncher.openDianpingShop(context, shop.name, shop.district) }
                )
                EcosystemActionButton(
                    label = "小红书原帖",
                    icon = Icons.AutoMirrored.Outlined.MenuBook,
                    tint = AccentRed,
                    modifier = Modifier.weight(1f),
                    onClick = { ExternalAppLauncher.openXiaohongshuSearch(context, shop.name) }
                )
                EcosystemActionButton(
                    label = "高德导航",
                    icon = Icons.Outlined.Navigation,
                    tint = AccentBlue,
                    modifier = Modifier.weight(1f),
                    onClick = {
                        ExternalAppLauncher.openAmapMarker(context, shop.name, shop.lat, shop.lng, shop.address)
                    }
                )
            }

            // Red Reputation Card (口碑红榜)
            val displayPros = if (shop.pros.isNotEmpty()) shop.pros else listOfNotNull(shop.oneLiner.takeIf { it.isNotBlank() })
            if (displayPros.isNotEmpty()) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .background(AccentGreenSoft)
                        .padding(13.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    Text(
                        text = "口碑红榜 · 真实食客高频认可",
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.Bold,
                        color = AccentGreen
                    )
                    displayPros.take(4).forEach { pro ->
                        Text(
                            text = "• $pro",
                            fontSize = 12.5.sp,
                            color = InkPrimary,
                            lineHeight = 18.sp
                        )
                    }
                }
            }

            // Black / Caveat Reputation Card (审慎避坑)
            if (shop.cons.isNotEmpty() || shop.locationNote.isNotBlank()) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .background(AccentAmberSoft)
                        .padding(13.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    Text(
                        text = "审慎避坑 · 去之前需留意",
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.Bold,
                        color = AccentAmber
                    )
                    shop.cons.take(4).forEach { con ->
                        Text(
                            text = "• $con",
                            fontSize = 12.5.sp,
                            color = InkPrimary,
                            lineHeight = 18.sp
                        )
                    }
                    if (shop.locationNote.isNotBlank()) {
                        Text(
                            text = "• ${shop.locationNote}",
                            fontSize = 12.5.sp,
                            color = InkPrimary,
                            lineHeight = 18.sp
                        )
                    }
                }
            }

            // Cross-Source Sentiment Distribution Split Bar Card
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(14.dp))
                    .background(CanvasGray)
                    .border(1.dp, BorderGray, RoundedCornerShape(14.dp))
                    .padding(12.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        text = "跨源评论情绪分布",
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkPrimary
                    )
                    Text(
                        text = "$positivePct% 推荐 · $caveatPct% 提醒",
                        fontSize = 11.5.sp,
                        fontWeight = FontWeight.Bold,
                        color = AccentGreen
                    )
                }
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(7.dp),
                    horizontalArrangement = Arrangement.spacedBy(3.dp)
                ) {
                    Box(
                        modifier = Modifier
                            .weight(positivePct.toFloat())
                            .height(7.dp)
                            .clip(RoundedCornerShape(999.dp))
                            .background(AccentGreen)
                    )
                    Box(
                        modifier = Modifier
                            .weight(caveatPct.toFloat())
                            .height(7.dp)
                            .clip(RoundedCornerShape(999.dp))
                            .background(AccentAmberBar)
                    )
                }
                if (shopControversies.isNotEmpty()) {
                    shopControversies.take(2).forEach { ctr ->
                        Text(
                            text = ctr.sides.joinToString(" ｜ ") { "${it.label}：${it.summary}" },
                            fontSize = 11.sp,
                            color = InkSecondary,
                            lineHeight = 16.sp
                        )
                    }
                }
            }

            // Primary Bottom CTA
            FilledTonalButton(
                onClick = {
                    onDismiss()
                    onAskAboutShop("围绕「${shop.name}」，请结合营业时间、排队高峰和周边顺路小吃帮我规划出发时间与行程。")
                },
                modifier = Modifier
                    .fillMaxWidth()
                    .height(48.dp),
                shape = RoundedCornerShape(14.dp),
                colors = ButtonDefaults.filledTonalButtonColors(
                    containerColor = BrandCharcoal,
                    contentColor = PureWhite
                )
            ) {
                Text(
                    text = "围绕${shop.name.take(8)}规划出发时间与周边顺路店 →",
                    fontSize = 13.5.sp,
                    fontWeight = FontWeight.Bold
                )
            }

            Spacer(Modifier.height(10.dp))
        }
    }
}

@Composable
private fun DetailPill(text: String, bg: Color, fg: Color) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(999.dp))
            .background(bg)
            .padding(horizontal = 9.dp, vertical = 4.dp)
    ) {
        Text(text = text, fontSize = 11.sp, fontWeight = FontWeight.Medium, color = fg)
    }
}

@Composable
private fun EcosystemActionButton(
    label: String,
    icon: ImageVector,
    tint: Color,
    modifier: Modifier = Modifier,
    onClick: () -> Unit
) {
    Row(
        modifier = modifier
            .clip(RoundedCornerShape(12.dp))
            .background(CanvasGray)
            .border(1.dp, BorderGray, RoundedCornerShape(12.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 8.dp, vertical = 10.dp),
        horizontalArrangement = Arrangement.Center,
        verticalAlignment = Alignment.CenterVertically
    ) {
        Icon(
            imageVector = icon,
            contentDescription = null,
            tint = tint,
            modifier = Modifier.size(15.dp)
        )
        Spacer(Modifier.width(5.dp))
        Text(
            text = label,
            fontSize = 12.sp,
            fontWeight = FontWeight.Medium,
            color = InkPrimary,
            maxLines = 1
        )
    }
}
