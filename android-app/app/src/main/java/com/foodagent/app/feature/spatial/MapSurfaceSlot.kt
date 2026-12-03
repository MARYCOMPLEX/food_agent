package com.foodagent.app.feature.spatial

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Map
import androidx.compose.material3.Icon
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.foodagent.app.core.external.ExternalAppLauncher
import com.foodagent.app.core.model.SpatialPlan
import com.foodagent.app.ui.theme.AccentBlue
import com.foodagent.app.ui.theme.AccentBlueSoft
import com.foodagent.app.ui.theme.BorderSubtle
import com.foodagent.app.ui.theme.InkSecondary
import com.foodagent.app.ui.theme.PureWhite

/**
 * Pluggable Map Renderer contract.
 * When the map SDK (AMap 3D SDK / Mapbox / WebGL) is finalized later,
 * inject an implementation here without modifying ChatScreen or SpatialItinerarySection.
 */
interface SpatialMapRenderer {
    @Composable
    fun Render(
        plan: SpatialPlan,
        selectedMarkerId: String?,
        modifier: Modifier
    )
}

object PlaceholderMapSlotRenderer : SpatialMapRenderer {
    @Composable
    override fun Render(
        plan: SpatialPlan,
        selectedMarkerId: String?,
        modifier: Modifier
    ) {
        val context = LocalContext.current
        val anchorCount = plan.markers.size
        val routeCount = plan.routes.size
        if (anchorCount == 0 && routeCount == 0) return

        val firstAnchor = plan.markers.firstOrNull()
        Surface(
            modifier = modifier
                .fillMaxWidth()
                .clickable(enabled = firstAnchor != null) {
                    if (firstAnchor != null) {
                        ExternalAppLauncher.openAmapMarker(
                            context = context,
                            name = firstAnchor.name,
                            lat = firstAnchor.lat,
                            lng = firstAnchor.lng,
                            address = firstAnchor.address
                        )
                    }
                },
            shape = RoundedCornerShape(14.dp),
            color = PureWhite,
            shadowElevation = 1.5.dp,
            tonalElevation = 0.dp,
            border = BorderStroke(1.dp, BorderSubtle)
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp, vertical = 10.dp)
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.weight(1f)
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Map,
                        contentDescription = null,
                        tint = AccentBlue,
                        modifier = Modifier.size(17.dp)
                    )
                    Spacer(Modifier.width(8.dp))
                    Text(
                        text = "$anchorCount 个实测坐标已就绪 · 预留地图插槽",
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Medium,
                        color = InkSecondary,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
                if (firstAnchor != null) {
                    Spacer(Modifier.width(8.dp))
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(999.dp))
                            .background(AccentBlueSoft)
                            .padding(horizontal = 10.dp, vertical = 5.dp)
                    ) {
                        Text(
                            text = "高德导航 →",
                            fontSize = 11.sp,
                            fontWeight = FontWeight.SemiBold,
                            color = AccentBlue
                        )
                    }
                }
            }
        }
    }
}
