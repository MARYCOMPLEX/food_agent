package com.foodagent.app.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import com.foodagent.app.R
import com.foodagent.app.core.model.ShopHashUtils

// Exact Figma "FoodAgent Tokens" palette: Pure White elevated cards on Cool Slate Canvas
val PureWhite = Color(0xFFFFFFFF)
val CanvasGray = Color(0xFFF5F6F8)
val SurfaceGray50 = Color(0xFFF5F6F8)
val SurfaceGray100 = Color(0xFFECEEF2)
val SurfaceGray200 = Color(0xFFE5E7EB)
val BorderGray = Color(0xFFE5E7EB)
val BorderSubtle = Color(0xFFD8DDE6)

val InkPrimary = Color(0xFF0F172A)
val InkSecondary = Color(0xFF475569)
val InkMuted = Color(0xFF94A3B8)
val BrandCharcoal = Color(0xFF111827)

val AccentOrange = Color(0xFFEA580C)
val AccentOrangeBright = Color(0xFFFB923C)
val AccentOrangeSoft = Color(0xFFFFF7ED)

val AccentGreen = Color(0xFF047857)
val AccentGreenSoft = Color(0xFFECFDF5)

val AccentAmber = Color(0xFFB45309)
val AccentAmberBar = Color(0xFFD97706)
val AccentAmberSoft = Color(0xFFFFFBEB)

val AccentRed = Color(0xFFDC2626)
val AccentRedSoft = Color(0xFFFEF2F2)

val AccentViolet = Color(0xFF6D28D9)
val AccentVioletSoft = Color(0xFFF5F3FF)
val AccentVioletBorder = Color(0xFFDDD6FE)

val AccentBlue = Color(0xFF2563EB)
val AccentBlueSoft = Color(0xFFEFF6FF)

private val FoodAgentLightColors = lightColorScheme(
    primary = BrandCharcoal,
    onPrimary = PureWhite,
    primaryContainer = SurfaceGray100,
    onPrimaryContainer = InkPrimary,
    secondary = AccentOrange,
    onSecondary = PureWhite,
    background = CanvasGray,
    onBackground = InkPrimary,
    surface = PureWhite,
    onSurface = InkPrimary,
    surfaceVariant = CanvasGray,
    onSurfaceVariant = InkSecondary,
    outline = BorderGray,
    error = AccentRed,
    onError = PureWhite
)

@Composable
fun FoodAgentTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = FoodAgentLightColors,
        content = content
    )
}

/**
 * Deterministic appetizing fallback photo when an upstream Dianping/XHS shop record
 * lacks a public cover image URL.
 */
fun fallbackShopDrawableRes(shopName: String, rank: Int = 0): Int {
    val key = ShopHashUtils.normalizeDedupKey(shopName)
    return when {
        "荣华" in key || "包" in key || "饺" in key || "烧麦" in key -> R.drawable.img_food_buns
        rank % 2 == 0 && rank > 0 -> R.drawable.img_food_buns
        else -> R.drawable.img_food_morning_tea
    }
}
