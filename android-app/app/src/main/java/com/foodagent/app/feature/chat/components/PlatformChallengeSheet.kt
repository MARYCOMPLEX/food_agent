package com.foodagent.app.feature.chat.components

import android.view.ViewGroup
import android.widget.FrameLayout
import androidx.compose.foundation.background
import androidx.compose.foundation.border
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
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.foodagent.app.core.edge.ActiveWebViewChallenge
import com.foodagent.app.core.edge.IsolatedWebViewEngine
import com.foodagent.app.ui.theme.AccentAmber
import com.foodagent.app.ui.theme.AccentAmberSoft
import com.foodagent.app.ui.theme.AccentBlue
import com.foodagent.app.ui.theme.AccentBlueSoft
import com.foodagent.app.ui.theme.AccentGreen
import com.foodagent.app.ui.theme.AccentGreenSoft
import com.foodagent.app.ui.theme.AccentRed
import com.foodagent.app.ui.theme.BorderGray
import com.foodagent.app.ui.theme.BrandCharcoal
import com.foodagent.app.ui.theme.CanvasGray
import com.foodagent.app.ui.theme.InkMuted
import com.foodagent.app.ui.theme.InkPrimary
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite

/**
 * Foreground promotion drawer for M2 interactive platform verification (frozen v2.3 §2.5).
 *
 * Hosts the EXACT SAME live `WebView` instance from `IsolatedWebViewEngine` without reloading or
 * losing session cookies. Displays live bridge-isolation state (`验证域隔离中` vs `主域白名单 MainFrame`)
 * and lets the user continue in-place, retry, or explicitly cancel (`USER_CANCELLED`, never falling back to cloud).
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PlatformChallengeSheet(
    challenge: ActiveWebViewChallenge,
    onContinue: () -> Unit,
    onRetry: () -> Unit,
    onCancel: () -> Unit
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    DisposableEffect(challenge.webView) {
        onDispose {
            IsolatedWebViewEngine.detachFromParent(challenge.webView)
        }
    }

    ModalBottomSheet(
        onDismissRequest = onCancel,
        sheetState = sheetState,
        containerColor = PureWhite,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp)
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .navigationBarsPadding()
                .padding(horizontal = 16.dp, vertical = 4.dp),
            verticalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            // Header + Platform & Security Isolation Badges
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Row(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(999.dp))
                            .background(BrandCharcoal)
                            .padding(horizontal = 10.dp, vertical = 4.dp)
                    ) {
                        Text(
                            text = "${challenge.platformLabel} · 安全验证",
                            fontSize = 11.5.sp,
                            fontWeight = FontWeight.Bold,
                            color = PureWhite
                        )
                    }

                    val (badgeBg, badgeFg, badgeLabel) = if (challenge.bridgeIsolated) {
                        Triple(AccentAmberSoft, AccentAmber, "验证域隔离 · 桥接已隔离")
                    } else {
                        Triple(AccentGreenSoft, AccentGreen, "主域白名单 · 仅 MainFrame")
                    }
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(999.dp))
                            .background(badgeBg)
                            .padding(horizontal = 9.dp, vertical = 4.dp)
                    ) {
                        Text(
                            text = badgeLabel,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.SemiBold,
                            color = badgeFg
                        )
                    }
                }
            }

            Text(
                text = challenge.reason,
                fontSize = 12.5.sp,
                color = InkPrimary,
                fontWeight = FontWeight.Medium
            )

            // Current URL Strip + Local Cookie Privacy Guarantee
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(10.dp))
                    .background(CanvasGray)
                    .border(1.dp, BorderGray, RoundedCornerShape(10.dp))
                    .padding(horizontal = 10.dp, vertical = 6.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = challenge.currentUrl.ifBlank { "正在加载验证页面…" },
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                    color = InkSecondary,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f)
                )
                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(6.dp))
                        .background(AccentBlueSoft)
                        .padding(horizontal = 6.dp, vertical = 2.dp)
                ) {
                    Text("零 Cookie 上传", fontSize = 10.sp, fontWeight = FontWeight.SemiBold, color = AccentBlue)
                }
            }

            // Live Re-parented Same-Instance WebView
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(410.dp)
                    .clip(RoundedCornerShape(16.dp))
                    .border(1.dp, BorderGray, RoundedCornerShape(16.dp))
                    .background(PureWhite)
            ) {
                AndroidView(
                    modifier = Modifier.fillMaxSize(),
                    factory = { ctx ->
                        FrameLayout(ctx).apply {
                            IsolatedWebViewEngine.detachFromParent(challenge.webView)
                            addView(
                                challenge.webView,
                                FrameLayout.LayoutParams(
                                    ViewGroup.LayoutParams.MATCH_PARENT,
                                    ViewGroup.LayoutParams.MATCH_PARENT
                                )
                            )
                        }
                    },
                    update = { container ->
                        if (challenge.webView.parent !== container) {
                            IsolatedWebViewEngine.detachFromParent(challenge.webView)
                            container.removeAllViews()
                            container.addView(
                                challenge.webView,
                                FrameLayout.LayoutParams(
                                    ViewGroup.LayoutParams.MATCH_PARENT,
                                    ViewGroup.LayoutParams.MATCH_PARENT
                                )
                            )
                        }
                    }
                )
            }

            // Action Strip: Continue in-place / Retry / Cancel (never silently falls back!)
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                OutlinedButton(
                    onClick = onCancel,
                    shape = RoundedCornerShape(12.dp),
                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 10.dp)
                ) {
                    Text(
                        text = if (challenge.isPreviewDemo) "关闭" else "取消采集",
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.SemiBold,
                        color = AccentRed
                    )
                }
                OutlinedButton(
                    onClick = onRetry,
                    shape = RoundedCornerShape(12.dp),
                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 10.dp)
                ) {
                    Text("刷新重试", fontSize = 12.5.sp, color = InkPrimary)
                }
                FilledTonalButton(
                    onClick = onContinue,
                    modifier = Modifier.weight(1f),
                    shape = RoundedCornerShape(12.dp),
                    colors = ButtonDefaults.filledTonalButtonColors(
                        containerColor = BrandCharcoal,
                        contentColor = PureWhite
                    ),
                    contentPadding = PaddingValues(horizontal = 12.dp, vertical = 10.dp)
                ) {
                    Text(
                        text = if (challenge.isPreviewDemo) "完成并收起" else "已完成验证，原地续跑",
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.Bold
                    )
                }
            }

            Text(
                text = if (challenge.isPreviewDemo) {
                    "提示：业务桥接仅在主域顶层 MainFrame 生效，同源子 iframe 与跨域验证页消息均被强制拒绝。"
                } else {
                    "提示：点击「取消采集」将立即上报 USER_CANCELLED 并收口，云端绝不绕过此操作切云端兜底。"
                },
                fontSize = 11.sp,
                color = InkMuted
            )

            Spacer(Modifier.height(6.dp))
        }
    }
}
