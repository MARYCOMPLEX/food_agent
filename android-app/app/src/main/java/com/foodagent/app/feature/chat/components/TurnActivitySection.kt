package com.foodagent.app.feature.chat.components

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.CheckCircle
import androidx.compose.material.icons.outlined.ErrorOutline
import androidx.compose.material.icons.outlined.ExpandLess
import androidx.compose.material.icons.outlined.ExpandMore
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.foodagent.app.core.model.ToolStep
import com.foodagent.app.core.model.ToolStepStatus
import com.foodagent.app.ui.theme.AccentBlue
import com.foodagent.app.ui.theme.AccentGreen
import com.foodagent.app.ui.theme.AccentOrange
import com.foodagent.app.ui.theme.AccentRed
import com.foodagent.app.ui.theme.AccentViolet
import com.foodagent.app.ui.theme.BorderGray
import com.foodagent.app.ui.theme.CanvasGray
import com.foodagent.app.ui.theme.InkMuted
import com.foodagent.app.ui.theme.InkPrimary
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite
import java.util.Locale

@Composable
fun TurnActivitySection(
    tools: List<ToolStep>,
    isStreaming: Boolean,
    modifier: Modifier = Modifier
) {
    if (tools.isEmpty() && !isStreaming) return

    var expanded by remember(isStreaming) { mutableStateOf(isStreaming) }
    val activeStep = tools.lastOrNull {
        it.status == ToolStepStatus.RUNNING || it.status == ToolStepStatus.SPAWNING
    }
    val completedCount = tools.count { it.status == ToolStepStatus.COMPLETED }

    val elapsedText = remember(tools, isStreaming) {
        val start = tools.minOfOrNull { it.startedAt } ?: return@remember ""
        val end = tools.mapNotNull { it.completedAt }.maxOrNull() ?: return@remember ""
        val sec = ((end - start).coerceAtLeast(100L)) / 1000.0
        if (!isStreaming && sec >= 0.2) String.format(Locale.US, " · 耗时 %.1fs", sec) else ""
    }

    val summaryTitle = when {
        activeStep != null -> activeStep.label
        isStreaming && tools.isEmpty() -> "正在连接 Agent 规划工具路径…"
        isStreaming -> "正在综合核验推理结果…"
        else -> "已完成 ${tools.size} 步跨源口碑核验$elapsedText"
    }

    val summarySub = remember(tools, isStreaming) {
        if (tools.isEmpty()) {
            "自主调度小红书 · 大众点评 · 携程 · 高德"
        } else {
            val trail = tools.map { step ->
                when (step.kind.lowercase()) {
                    "xhs" -> "小红书真评"
                    "dianping" -> "大众点评档案"
                    "ctrip" -> "携程房评"
                    "geo", "web" -> "高德实测路网"
                    "read" -> "会话语料聚簇"
                    "candidates", "evidence" -> "交叉去重核验"
                    "write" -> "决策报告合成"
                    else -> step.label.take(8)
                }
            }.distinct().take(4).joinToString(" → ")
            if (isStreaming) "$trail · $completedCount/${tools.size}" else trail
        }
    }

    Surface(
        modifier = modifier.fillMaxWidth(),
        shape = RoundedCornerShape(14.dp),
        color = PureWhite,
        shadowElevation = 1.5.dp,
        tonalElevation = 0.dp,
        border = BorderStroke(1.dp, BorderGray)
    ) {
        Column(modifier = Modifier.fillMaxWidth()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable(enabled = tools.isNotEmpty()) { expanded = !expanded }
                    .padding(horizontal = 13.dp, vertical = 10.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.weight(1f)
                ) {
                    if (isStreaming) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(16.dp),
                            strokeWidth = 2.dp,
                            color = AccentBlue
                        )
                    } else {
                        Icon(
                            imageVector = Icons.Outlined.CheckCircle,
                            contentDescription = null,
                            tint = AccentGreen,
                            modifier = Modifier.size(17.dp)
                        )
                    }
                    Spacer(Modifier.width(9.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = summaryTitle,
                            fontSize = 12.5.sp,
                            fontWeight = FontWeight.Bold,
                            color = InkPrimary,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                        Spacer(Modifier.height(1.dp))
                        Text(
                            text = summarySub,
                            fontSize = 11.sp,
                            color = InkMuted,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
                if (tools.isNotEmpty()) {
                    Spacer(Modifier.width(6.dp))
                    Icon(
                        imageVector = if (expanded) Icons.Outlined.ExpandLess else Icons.Outlined.ExpandMore,
                        contentDescription = null,
                        tint = InkMuted,
                        modifier = Modifier.size(18.dp)
                    )
                }
            }

            AnimatedVisibility(visible = expanded && tools.isNotEmpty()) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(CanvasGray.copy(alpha = 0.55f))
                ) {
                    HorizontalDivider(color = BorderGray)
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 13.dp, vertical = 10.dp),
                        verticalArrangement = Arrangement.spacedBy(9.dp)
                    ) {
                        tools.forEach { step ->
                            ToolStepRow(step)
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun ToolStepRow(step: ToolStep) {
    val kindColor = when (step.kind.lowercase()) {
        "ctrip" -> AccentViolet
        "geo", "web" -> AccentBlue
        "xhs", "dianping" -> AccentOrange
        "evidence", "candidates" -> AccentGreen
        else -> InkSecondary
    }

    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth()
        ) {
            when (step.status) {
                ToolStepStatus.RUNNING, ToolStepStatus.SPAWNING -> {
                    CircularProgressIndicator(
                        modifier = Modifier.size(12.dp),
                        strokeWidth = 1.8.dp,
                        color = kindColor
                    )
                }

                ToolStepStatus.COMPLETED -> {
                    Icon(
                        imageVector = Icons.Outlined.CheckCircle,
                        contentDescription = null,
                        tint = kindColor,
                        modifier = Modifier.size(14.dp)
                    )
                }

                ToolStepStatus.FAILED -> {
                    Icon(
                        imageVector = Icons.Outlined.ErrorOutline,
                        contentDescription = null,
                        tint = AccentRed,
                        modifier = Modifier.size(14.dp)
                    )
                }
            }
            Spacer(Modifier.width(8.dp))
            Text(
                text = step.label,
                fontSize = 12.sp,
                fontWeight = FontWeight.Medium,
                color = InkPrimary,
                modifier = Modifier.weight(1f),
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
            if (step.result.isNotBlank() && step.error == null) {
                Spacer(Modifier.width(6.dp))
                Text(
                    text = step.result,
                    fontSize = 11.sp,
                    color = InkMuted,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
        }

        if (step.error != null) {
            Text(
                text = step.error,
                fontSize = 11.sp,
                color = AccentRed,
                modifier = Modifier.padding(start = 22.dp)
            )
        }

        if (step.tasks.isNotEmpty()) {
            Column(
                modifier = Modifier.padding(start = 22.dp),
                verticalArrangement = Arrangement.spacedBy(3.dp)
            ) {
                step.tasks.take(5).forEach { sub ->
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(
                            modifier = Modifier
                                .size(5.dp)
                                .clip(CircleShape)
                                .background(if (sub.done) AccentGreen else kindColor)
                        )
                        Spacer(Modifier.width(6.dp))
                        Text(
                            text = sub.title,
                            fontSize = 11.sp,
                            color = InkSecondary,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }
            }
        }
    }
}
