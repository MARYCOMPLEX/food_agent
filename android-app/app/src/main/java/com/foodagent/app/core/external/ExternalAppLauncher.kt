package com.foodagent.app.core.external

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.widget.Toast

object ExternalAppLauncher {

    fun openAmapMarker(
        context: Context,
        name: String,
        lat: Double?,
        lng: Double?,
        address: String = ""
    ) {
        val encodedName = Uri.encode(name.ifBlank { address })
        val primaryUri = if (lat != null && lng != null && lat != 0.0 && lng != 0.0) {
            Uri.parse(
                "androidamap://viewMap?sourceApplication=FoodAgent&poiname=$encodedName&lat=$lat&lon=$lng&dev=0"
            )
        } else {
            Uri.parse("androidamap://poi?sourceApplication=FoodAgent&keywords=$encodedName&dev=0")
        }
        val fallbackUri = if (lat != null && lng != null && lat != 0.0 && lng != 0.0) {
            Uri.parse("https://uri.amap.com/marker?position=$lng,$lat&name=$encodedName&coordinate=gaode&callnative=1")
        } else {
            Uri.parse("https://uri.amap.com/search?keyword=$encodedName")
        }
        launchWithFallback(context, primaryUri, fallbackUri, "高德地图")
    }

    fun openAmapRoute(
        context: Context,
        originName: String,
        destinationName: String,
        destLat: Double? = null,
        destLng: Double? = null,
        mode: String = "car"
    ) {
        val tCode = when (mode.lowercase()) {
            "walk", "walking", "foot" -> 2
            "transit", "bus", "subway" -> 1
            "bike", "bicycling", "ride" -> 3
            else -> 0
        }
        val dName = Uri.encode(destinationName)
        val sName = Uri.encode(originName)
        val primaryUri = if (destLat != null && destLng != null && destLat != 0.0 && destLng != 0.0) {
            Uri.parse(
                "androidamap://route/plan/?sourceApplication=FoodAgent&sname=$sName&dlat=$destLat&dlon=$destLng&dname=$dName&dev=0&t=$tCode"
            )
        } else {
            Uri.parse("androidamap://poi?sourceApplication=FoodAgent&keywords=$dName&dev=0")
        }
        val navMode = when (tCode) {
            2 -> "walk"
            1 -> "bus"
            3 -> "ride"
            else -> "car"
        }
        val fallbackUri = if (destLat != null && destLng != null && destLat != 0.0 && destLng != 0.0) {
            Uri.parse("https://uri.amap.com/navigation?to=$destLng,$destLat,$dName&mode=$navMode&callnative=1")
        } else {
            Uri.parse("https://uri.amap.com/search?keyword=$dName")
        }
        launchWithFallback(context, primaryUri, fallbackUri, "高德路线导航")
    }

    fun openDianpingShop(context: Context, shopName: String, district: String = "") {
        val keyword = Uri.encode(listOf(shopName, district).filter { it.isNotBlank() }.joinToString(" "))
        val primaryUri = Uri.parse("dianping://searchshoplist?keyword=$keyword")
        val fallbackUri = Uri.parse("https://m.dianping.com/shoplist/1/search?keyword=$keyword")
        launchWithFallback(context, primaryUri, fallbackUri, "大众点评")
    }

    fun openXiaohongshuSearch(context: Context, shopName: String) {
        val keyword = Uri.encode(shopName)
        val primaryUri = Uri.parse("xhsdiscover://search/result?keyword=$keyword")
        val fallbackUri = Uri.parse("https://www.xiaohongshu.com/search_result?keyword=$keyword")
        launchWithFallback(context, primaryUri, fallbackUri, "小红书")
    }

    fun openCtripHotel(context: Context, hotelId: String, hotelName: String) {
        val cleanId = hotelId.trim()
        val encodedName = Uri.encode(hotelName)
        val webUrl = if (cleanId.isNotEmpty() && cleanId.all { it.isDigit() }) {
            "https://m.ctrip.com/webapp/hotel/hoteldetail/$cleanId.html"
        } else {
            "https://m.ctrip.com/webapp/hotels/list?keyword=$encodedName"
        }
        val primaryUri = Uri.parse("ctrip://wireless/h5?url=${Uri.encode(webUrl)}&type=2")
        val fallbackUri = Uri.parse(webUrl)
        launchWithFallback(context, primaryUri, fallbackUri, "携程酒店")
    }

    private fun launchWithFallback(
        context: Context,
        primaryUri: Uri,
        fallbackUri: Uri,
        targetLabel: String
    ) {
        try {
            val primaryIntent = Intent(Intent.ACTION_VIEW, primaryUri).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            if (primaryIntent.resolveActivity(context.packageManager) != null) {
                context.startActivity(primaryIntent)
                return
            }
        } catch (_: Exception) {
            // Fall through to mobile web fallback
        }

        try {
            val webIntent = Intent(Intent.ACTION_VIEW, fallbackUri).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            context.startActivity(webIntent)
        } catch (_: Exception) {
            Toast.makeText(context, "无法打开 $targetLabel", Toast.LENGTH_SHORT).show()
        }
    }
}
