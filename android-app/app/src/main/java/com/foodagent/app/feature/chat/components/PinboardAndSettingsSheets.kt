package com.foodagent.app.feature.chat.components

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
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Close
import androidx.compose.material.icons.outlined.Refresh
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.foodagent.app.core.model.AppConfig
import com.foodagent.app.core.model.ConnectorBadge
import com.foodagent.app.core.model.PinnedShop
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
import com.foodagent.app.ui.theme.AccentVioletSoft
import com.foodagent.app.ui.theme.BorderGray
import com.foodagent.app.ui.theme.BrandCharcoal
import com.foodagent.app.ui.theme.CanvasGray
import com.foodagent.app.ui.theme.InkMuted
import com.foodagent.app.ui.theme.InkPrimary
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite
import com.foodagent.app.ui.theme.fallbackShopDrawableRes
import java.util.Locale

private data class FuzzyChipSpec(
    val id: String,
    val label: String,
    val fragment: String,
    val activeBg: Color,
    val activeFg: Color,
    val idleBg: Color,
    val idleFg: Color
)

/**
 * Figma Screen 05: Pinboard Shopping Cart & Composable Fuzzy Itinerary Sheet.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PinboardBottomSheet(
    pinnedShops: List<PinnedShop>,
    attachPinboardOnSend: Boolean,
    onToggleAttach: (Boolean) -> Unit,
    onRemoveShop: (String) -> Unit,
    onClearAll: () -> Unit,
    onDispatchScenario: (String, List<PinnedShop>) -> Unit,
    onDismiss: () -> Unit
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    val chips = remember {
        listOf(
            FuzzyChipSpec(
                id = "rest",
                label = "半小时后到酒店休整40分",
                fragment = "我半小时后到酒店休整 40 分钟再出门",
                activeBg = BrandCharcoal,
                activeFg = PureWhite,
                idleBg = CanvasGray,
                idleFg = InkPrimary
            ),
            FuzzyChipSpec(
                id = "closing",
                label = "防跑空打烊",
                fragment = "严格核对各店营业时间与排队时长避免吃闭门羹",
                activeBg = AccentRed,
                activeFg = PureWhite,
                idleBg = AccentRedSoft,
                idleFg = AccentRed
            ),
            FuzzyChipSpec(
                id = "friend",
                label = "朋友11:30从高铁站汇合",
                fragment = "朋友 11:30 从高铁站过来汇合，算一下各自几点出发最合适",
                activeBg = AccentBlue,
                activeFg = PureWhite,
                idleBg = AccentBlueSoft,
                idleFg = AccentBlue
            ),
            FuzzyChipSpec(
                id = "hotel",
                label = "找周边200内酒店",
                fragment = "顺便在携程找一家 200 元以内、2024 年后开业/装修的华住或如家酒店",
                activeBg = AccentViolet,
                activeFg = PureWhite,
                idleBg = AccentVioletSoft,
                idleFg = AccentViolet
            )
        )
    }

    var selectedIds by remember { mutableStateOf(setOf("rest", "closing")) }
    var customScenario by remember(pinnedShops.size, selectedIds) {
        val parts = chips.filter { it.id in selectedIds }.map { it.fragment }
        val base = if (parts.isEmpty()) {
            "请结合预选 ${pinnedShops.size} 家店的营业时间、排队与路程，帮我安排最顺路的打卡顺序与出发时间。"
        } else {
            "${parts.joinToString("，")}。请结合预选 ${pinnedShops.size} 家店的位置与营业时间统筹排程。"
        }
        mutableStateOf(base)
    }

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
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            // Header
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "店铺预选车 · 已选 ${pinnedShops.size} 家",
                        fontSize = 19.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkPrimary
                    )
                    Text(
                        text = "跨轮次收藏心仪餐厅，结合时间/地点让 Agent 统筹安排",
                        fontSize = 11.5.sp,
                        color = InkMuted
                    )
                }
                if (pinnedShops.isNotEmpty()) {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(999.dp))
                            .background(CanvasGray)
                            .clickable(onClick = onClearAll)
                            .padding(horizontal = 11.dp, vertical = 5.dp)
                    ) {
                        Text("清空", fontSize = 11.5.sp, fontWeight = FontWeight.Medium, color = InkSecondary)
                    }
                }
            }

            // Emerald Auto-Attach Toggle Strip
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(12.dp))
                    .background(AccentGreenSoft)
                    .padding(horizontal = 12.dp, vertical = 6.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = "提问时自动携带预选店坐标与营业时间",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Medium,
                    color = AccentGreen,
                    modifier = Modifier.weight(1f)
                )
                Switch(
                    checked = attachPinboardOnSend,
                    onCheckedChange = onToggleAttach,
                    colors = SwitchDefaults.colors(
                        checkedThumbColor = PureWhite,
                        checkedTrackColor = AccentGreen
                    )
                )
            }

            if (pinnedShops.isEmpty()) {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .background(CanvasGray)
                        .padding(24.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        text = "暂无预选店铺。在推荐卡片上点「+ 预选」即可攒入此处。",
                        fontSize = 12.5.sp,
                        color = InkMuted
                    )
                }
            } else {
                // Pinned Shop Rows with Thumbnails & Closing-Time Pills
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    pinnedShops.forEachIndexed { idx, shop ->
                        val fallbackRes = fallbackShopDrawableRes(shop.name, idx + 1)
                        val hoursBadge = shop.openingHours.takeIf { it.isNotBlank() } ?: "核对营业时间"
                        val (hBg, hFg) = when {
                            idx % 3 == 0 -> AccentAmberSoft to AccentAmber
                            idx % 3 == 1 -> AccentOrangeSoft to AccentOrange
                            else -> AccentGreenSoft to AccentGreen
                        }

                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(14.dp))
                                .background(CanvasGray)
                                .border(1.dp, BorderGray, RoundedCornerShape(14.dp))
                                .padding(horizontal = 10.dp, vertical = 9.dp),
                            horizontalArrangement = Arrangement.spacedBy(10.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Image(
                                painter = painterResource(fallbackRes),
                                contentDescription = shop.name,
                                contentScale = ContentScale.Crop,
                                modifier = Modifier
                                    .size(44.dp)
                                    .clip(RoundedCornerShape(10.dp))
                            )

                            Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                                Row(
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                                ) {
                                    Text(
                                        text = shop.name,
                                        fontSize = 13.5.sp,
                                        fontWeight = FontWeight.Bold,
                                        color = InkPrimary,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis,
                                        modifier = Modifier.weight(1f, fill = false)
                                    )
                                    Box(
                                        modifier = Modifier
                                            .clip(RoundedCornerShape(999.dp))
                                            .background(hBg)
                                            .padding(horizontal = 7.dp, vertical = 2.dp)
                                    ) {
                                        Text(
                                            text = hoursBadge.take(12),
                                            fontSize = 9.5.sp,
                                            fontWeight = FontWeight.SemiBold,
                                            color = hFg
                                        )
                                    }
                                }
                                val sub = listOfNotNull(
                                    shop.rating?.let { "★ ${String.format(Locale.US, "%.1f", it)}" },
                                    shop.averagePrice?.let { "人均 $it" },
                                    shop.district.takeIf { it.isNotBlank() }
                                ).joinToString(" · ")
                                if (sub.isNotEmpty()) {
                                    Text(
                                        text = sub,
                                        fontSize = 11.sp,
                                        color = InkMuted,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis
                                    )
                                }
                            }

                            IconButton(
                                onClick = { onRemoveShop(shop.id) },
                                modifier = Modifier.size(26.dp)
                            ) {
                                Icon(
                                    imageVector = Icons.Outlined.Close,
                                    contentDescription = "移除",
                                    tint = InkMuted,
                                    modifier = Modifier.size(15.dp)
                                )
                            }
                        }
                    }
                }

                // Fuzzy Constraints Toggleable Chips
                Text(
                    text = "一键叠加模糊时间 / 起点 / 朋友汇合约束",
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.Bold,
                    color = InkPrimary
                )

                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(7.dp)
                ) {
                    chips.take(2).forEach { chip ->
                        val active = chip.id in selectedIds
                        FuzzyTogglePill(
                            label = if (active) "✓ ${chip.label}" else chip.label,
                            bg = if (active) chip.activeBg else chip.idleBg,
                            fg = if (active) chip.activeFg else chip.idleFg,
                            onClick = {
                                selectedIds = if (active) selectedIds - chip.id else selectedIds + chip.id
                            }
                        )
                    }
                }
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(7.dp)
                ) {
                    chips.drop(2).forEach { chip ->
                        val active = chip.id in selectedIds
                        FuzzyTogglePill(
                            label = if (active) "✓ ${chip.label}" else chip.label,
                            bg = if (active) chip.activeBg else chip.idleBg,
                            fg = if (active) chip.activeFg else chip.idleFg,
                            onClick = {
                                selectedIds = if (active) selectedIds - chip.id else selectedIds + chip.id
                            }
                        )
                    }
                }

                // Charcoal-Bordered Composed Intent Preview / Editor Box
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .background(CanvasGray)
                        .border(1.2.dp, BrandCharcoal, RoundedCornerShape(14.dp))
                        .padding(12.dp),
                    verticalArrangement = Arrangement.spacedBy(5.dp)
                ) {
                    Text(
                        text = "已组合给 Agent 的真实意图（可直接编辑）",
                        fontSize = 10.5.sp,
                        fontWeight = FontWeight.Bold,
                        color = InkMuted
                    )
                    BasicTextField(
                        value = customScenario,
                        onValueChange = { customScenario = it },
                        textStyle = TextStyle(
                            fontSize = 12.5.sp,
                            color = InkPrimary,
                            lineHeight = 18.sp
                        ),
                        cursorBrush = SolidColor(BrandCharcoal),
                        minLines = 3,
                        maxLines = 5,
                        modifier = Modifier.fillMaxWidth()
                    )
                }

                // Primary Action CTA
                FilledTonalButton(
                    onClick = {
                        val q = customScenario.trim().ifEmpty {
                            "请根据预选车里的 ${pinnedShops.size} 家店，按营业时间与路程帮我安排顺路方案。"
                        }
                        onDismiss()
                        onDispatchScenario(q, pinnedShops)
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
                        text = "交给 Agent 自主计算出发时间与顺路方案 →",
                        fontSize = 13.5.sp,
                        fontWeight = FontWeight.Bold
                    )
                }
            }

            Spacer(Modifier.height(10.dp))
        }
    }
}

@Composable
private fun FuzzyTogglePill(
    label: String,
    bg: Color,
    fg: Color,
    onClick: () -> Unit
) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(999.dp))
            .background(bg)
            .clickable(onClick = onClick)
            .padding(horizontal = 11.dp, vertical = 7.dp)
    ) {
        Text(
            text = label,
            fontSize = 11.sp,
            fontWeight = FontWeight.Medium,
            color = fg
        )
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsBottomSheet(
    config: AppConfig,
    reachable: Boolean?,
    statusText: String,
    connectors: List<ConnectorBadge>,
    isChecking: Boolean,
    edgeDeviceId: String = "",
    edgeRegistered: Boolean = false,
    edgeStatusMessage: String = "",
    onToggleEdgeCtrip: (Boolean) -> Unit = {},
    onToggleEdgeXhs: (Boolean) -> Unit = {},
    onToggleEdgeDianping: (Boolean) -> Unit = {},
    onToggleEdgeGeoDebug: (Boolean) -> Unit = {},
    onToggleAttachGps: (Boolean) -> Unit = {},
    onOpenPlatformAuthSheet: (String) -> Unit = {},
    onRetryEdgeAuth: () -> Unit = {},
    onSaveBaseUrl: (String) -> Unit,
    onRefreshHealth: () -> Unit,
    onDismiss: () -> Unit
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var urlInput by remember(config.baseUrl) { mutableStateOf(config.baseUrl) }

    val presets = listOf(
        "MuMu/AVD 免配桥接" to "http://10.0.2.2:8000",
        "ADB 端口转发" to "http://127.0.0.1:8000"
    )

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
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            Text(
                text = "服务网关与数据源状态",
                fontSize = 18.sp,
                fontWeight = FontWeight.Bold,
                color = InkPrimary
            )

            val (bgTint, dotColor) = when (reachable) {
                true -> AccentGreenSoft to AccentGreen
                false -> AccentRedSoft to AccentRed
                null -> CanvasGray to InkMuted
            }
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(12.dp))
                    .background(bgTint)
                    .padding(12.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.weight(1f)
                ) {
                    Box(
                        modifier = Modifier
                            .size(9.dp)
                            .clip(CircleShape)
                            .background(dotColor)
                    )
                    Spacer(Modifier.width(8.dp))
                    Text(
                        text = if (isChecking) "正在检测网关与 MCP 连接器…" else statusText,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Medium,
                        color = InkPrimary
                    )
                }
                IconButton(onClick = onRefreshHealth, modifier = Modifier.size(28.dp)) {
                    Icon(
                        imageVector = Icons.Outlined.Refresh,
                        contentDescription = "刷新",
                        tint = InkPrimary,
                        modifier = Modifier.size(18.dp)
                    )
                }
            }

            if (connectors.isNotEmpty()) {
                Text("云端 MCP 微服务集群状态", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = InkPrimary)
                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    connectors.forEach { c ->
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(11.dp))
                                .background(CanvasGray)
                                .border(1.dp, BorderGray, RoundedCornerShape(11.dp))
                                .padding(horizontal = 12.dp, vertical = 9.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column {
                                Text(c.name, fontSize = 13.sp, fontWeight = FontWeight.Medium, color = InkPrimary)
                                Text("${c.platform} · ${c.toolsCount} 个工具", fontSize = 11.sp, color = InkMuted)
                            }
                            Text(
                                text = c.statusText,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.SemiBold,
                                color = if (c.online) AccentGreen else AccentRed
                            )
                        }
                    }
                }
            }

            HorizontalDivider(color = BorderGray)

            // M1 Edge-Cloud MCP Engine & EC P-256 Credentials Section
            Text("M1 端侧 MCP 引擎与 P-256 设备凭证", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = InkPrimary)

            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(12.dp))
                    .background(if (edgeRegistered) AccentGreenSoft else CanvasGray)
                    .border(1.dp, BorderGray, RoundedCornerShape(12.dp))
                    .padding(horizontal = 12.dp, vertical = 10.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                    Text(
                        text = if (edgeStatusMessage.isNotBlank()) edgeStatusMessage else "等待注册 EC P-256 凭证",
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.SemiBold,
                        color = if (edgeRegistered) AccentGreen else InkPrimary
                    )
                    if (edgeDeviceId.isNotBlank()) {
                        Text(
                            text = "Edge Device ID: $edgeDeviceId",
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                            color = InkMuted
                        )
                    }
                }
                IconButton(onClick = onRetryEdgeAuth, modifier = Modifier.size(28.dp)) {
                    Icon(
                        imageVector = Icons.Outlined.Refresh,
                        contentDescription = "重新校验端侧凭证",
                        tint = InkPrimary,
                        modifier = Modifier.size(18.dp)
                    )
                }
            }

            EdgeToggleRow(
                title = "携程酒店名称联想 (M1 纯 OkHttp)",
                subtitle = "仅端侧匿名联想酒店名与ID；完整房价/房态查询继续走云端携程 MCP",
                checked = config.enableEdgeCtrip,
                onCheckedChange = onToggleEdgeCtrip
            )
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(12.dp))
                    .background(AccentAmberSoft)
                    .border(1.dp, AccentAmber.copy(alpha = 0.35f), RoundedCornerShape(12.dp))
                    .padding(horizontal = 12.dp, vertical = 9.dp),
                verticalArrangement = Arrangement.spacedBy(3.dp)
            ) {
                Text(
                    text = "端侧 WebView 采集风险与隐私告知",
                    fontSize = 11.5.sp,
                    fontWeight = FontWeight.Bold,
                    color = AccentAmber
                )
                Text(
                    text = "小红书与大众点评端侧开关默认关闭。开启后将复用本机 WebView 沙箱以低频串行方式读取公开摘要，账号凭证仅留存本机绝不上传云端；但高频请求仍可能触发平台风控或临时登录校验，请按需开启。",
                    fontSize = 11.sp,
                    color = InkSecondary,
                    lineHeight = 16.sp
                )
            }
            EdgeToggleRow(
                title = "小红书端侧采集 (M2 隔离 WebView)",
                subtitle = "主域 MainFrame 通道 · 遇登录/滑块自动弹验证抽屉",
                checked = config.enableEdgeXhs,
                onCheckedChange = onToggleEdgeXhs
            )
            EdgeToggleRow(
                title = "大众点评端侧采集 (M2 隔离 WebView)",
                subtitle = "验证域自动隔离桥接 · 划完原地续跑，零 Cookie 上传",
                checked = config.enableEdgeDianping,
                onCheckedChange = onToggleEdgeDianping
            )
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                OutlinedButton(
                    onClick = { onOpenPlatformAuthSheet("xhs") },
                    modifier = Modifier.weight(1f),
                    shape = RoundedCornerShape(10.dp),
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 6.dp)
                ) {
                    Text("小红书验证/预登录抽屉", fontSize = 11.5.sp, color = InkPrimary)
                }
                OutlinedButton(
                    onClick = { onOpenPlatformAuthSheet("dianping") },
                    modifier = Modifier.weight(1f),
                    shape = RoundedCornerShape(10.dp),
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 6.dp)
                ) {
                    Text("点评验证/预登录抽屉", fontSize = 11.5.sp, color = InkPrimary)
                }
            }
            EdgeToggleRow(
                title = "高德端侧直连 (自用实验 · 默认云端)",
                subtitle = "M1 默认走云端高德保护 Key，仅自用调试时开启",
                checked = config.enableEdgeGeoDebug,
                onCheckedChange = onToggleEdgeGeoDebug
            )
            EdgeToggleRow(
                title = "本次请求授权手机 GPS (WGS84)",
                subtitle = "仅存当次请求内存并由云端单点转 GCJ02，绝不落盘",
                checked = config.attachRequestGpsOnce,
                onCheckedChange = onToggleAttachGps
            )

            HorizontalDivider(color = BorderGray)

            Text("API 网关地址 (本地联调 / 未来线上域名)", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = InkPrimary)

            Row(
                modifier = Modifier.horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                presets.forEach { (label, presetUrl) ->
                    OutlinedButton(
                        onClick = {
                            urlInput = presetUrl
                            onSaveBaseUrl(presetUrl)
                        },
                        shape = RoundedCornerShape(999.dp),
                        contentPadding = PaddingValues(horizontal = 11.dp, vertical = 5.dp)
                    ) {
                        Text("$label ($presetUrl)", fontSize = 11.sp, color = InkPrimary)
                    }
                }
            }

            OutlinedTextField(
                value = urlInput,
                onValueChange = { urlInput = it },
                singleLine = true,
                label = { Text("FastAPI 网关 Base URL") },
                placeholder = { Text("例如 https://api.yourdomain.com 或 http://192.168.1.x:8000") },
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(12.dp)
            )

            FilledTonalButton(
                onClick = { onSaveBaseUrl(urlInput) },
                modifier = Modifier.fillMaxWidth().height(46.dp),
                shape = RoundedCornerShape(12.dp),
                colors = ButtonDefaults.filledTonalButtonColors(
                    containerColor = BrandCharcoal,
                    contentColor = PureWhite
                )
            ) {
                Text("保存并测试连通性", fontSize = 13.5.sp, fontWeight = FontWeight.Bold)
            }

            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(11.dp))
                    .background(CanvasGray)
                    .padding(11.dp),
                verticalArrangement = Arrangement.spacedBy(2.dp)
            ) {
                Text("免登录设备持久标识 (X-Device-Id)", fontSize = 11.sp, color = InkMuted)
                Text(
                    text = config.deviceId,
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                    color = InkSecondary
                )
            }

            Spacer(Modifier.height(10.dp))
        }
    }
}

@Composable
private fun EdgeToggleRow(
    title: String,
    subtitle: String,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(CanvasGray)
            .border(1.dp, BorderGray, RoundedCornerShape(12.dp))
            .padding(horizontal = 12.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(modifier = Modifier.weight(1f).padding(end = 8.dp)) {
            Text(title, fontSize = 12.5.sp, fontWeight = FontWeight.SemiBold, color = InkPrimary)
            Text(subtitle, fontSize = 11.sp, color = InkMuted)
        }
        Switch(
            checked = checked,
            onCheckedChange = onCheckedChange,
            colors = SwitchDefaults.colors(
                checkedThumbColor = PureWhite,
                checkedTrackColor = BrandCharcoal
            )
        )
    }
}
