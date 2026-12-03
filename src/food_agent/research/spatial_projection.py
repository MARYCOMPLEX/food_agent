"""Open-ended spatial, temporal, and multi-party itinerary projection helpers.

Extracts grounded GCJ-02 map markers, multi-modal polylines, time-window checks,
and Ctrip travel options from Agent MCP observations without imposing rigid
scenario templates on the Planner or Critic.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

SPATIAL_ITINERARY_CUES_RE = re.compile(
    r"(?:路线|路径|行程|规划|安排|怎么走|怎么去|过去|赶过去|多久|多远|距离|几公里|通勤|"
    r"打车|滴滴|出租|公交|地铁|骑行|步行|走路|自驾|开车|"
    r"几点|时间|半小时|半个小时|一小时|分钟|来得及|赶得上|赶不上|耽搁|晚了|延误|推迟|"
    r"营业|打烊|关门|闭店|截单|排号|取号|排队|等位|"
    r"备选|购物车|预选|清单|"
    r"朋友|同伴|闺蜜|同事|汇合|碰头|碰面|集合|折中|中间点|分别出发|什么时候出发|"
    r"酒店|宾馆|民宿|入住|休整|落脚|放行李|连锁|华住|如家|汉庭|全季|亚朵|大床|双床|装修|开业|"
    r"高铁|动车|火车|车次|车站|东站|南站|西站|北站|机场|航班|机票|汽车票|天气|下雨)"
)

TRAVEL_SYNERGY_CUES_RE = re.compile(
    r"(?:高铁|动车|火车|车次|机票|航班|酒店|住宿|宾馆|民宿|入住|休整|连锁|华住|如家|汉庭|全季|亚朵|大床|双床|客车|汽车票)"
)

_ROUTE_PALETTE = (
    "#2563EB",  # Primary leg / User route (Cobalt Blue)
    "#0D9488",  # Leg 2 / Secondary leg (Teal)
    "#EA580C",  # Friend / Counterparty route (Warm Orange)
    "#7C3AED",  # Leg 3 / Alternative leg (Violet)
    "#DB2777",  # Leg 4 (Rose)
)


def current_shanghai_clock(now_override: datetime | None = None) -> dict[str, str]:
    try:
        tz: timezone | ZoneInfo = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=8))
    now = now_override.astimezone(tz) if now_override is not None else datetime.now(tz)
    return {
        "timezone": "Asia/Shanghai",
        "iso": now.isoformat(timespec="minutes"),
        "date": now.strftime("%Y-%m-%d"),
        "clock_hm": now.strftime("%H:%M"),
        "weekday_zh": _WEEKDAY_ZH[now.weekday()],
        "display": f"{now.strftime('%Y-%m-%d %H:%M')} ({_WEEKDAY_ZH[now.weekday()]})",
    }


def has_spatial_or_itinerary_cues(
    user_input: str,
    pinned_shops: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    if pinned_shops:
        return True
    return bool(SPATIAL_ITINERARY_CUES_RE.search(str(user_input or "")))


def has_travel_synergy_cues(user_input: str) -> bool:
    return bool(TRAVEL_SYNERGY_CUES_RE.search(str(user_input or "")))


def _as_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return round(num, 6)
    except (TypeError, ValueError):
        return None


def _extract_lng_lat(record: Mapping[str, Any]) -> tuple[float | None, float | None]:
    lng = _as_float(record.get("longitude") or record.get("lng") or record.get("lon"))
    lat = _as_float(record.get("latitude") or record.get("lat"))
    if lng is not None and lat is not None and (-180 <= lng <= 180) and (-90 <= lat <= 90) and (abs(lng) > 0.01 or abs(lat) > 0.01):
        return lng, lat
    for sub_key in ("geo", "shop_profile", "shopProfile", "coordinates"):
        sub = record.get(sub_key)
        if isinstance(sub, Mapping):
            s_lng, s_lat = _extract_lng_lat(sub)
            if s_lng is not None and s_lat is not None:
                return s_lng, s_lat
    return None, None


def normalize_pinboard_candidates(
    raw_pins: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Normalize user-pinned shops into clean world-state context for the Agent."""

    if not raw_pins:
        return []
    normalized: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw in raw_pins[:12]:
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("name") or raw.get("chnName") or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        sp = raw.get("shop_profile") if isinstance(raw.get("shop_profile"), Mapping) else (
            raw.get("shopProfile") if isinstance(raw.get("shopProfile"), Mapping) else {}
        )
        attrs = sp.get("attributes") if isinstance(sp.get("attributes"), Mapping) else {}
        lng, lat = _extract_lng_lat(raw)
        hours = str(
            raw.get("openingHours")
            or raw.get("opening_hours")
            or raw.get("business_hours")
            or sp.get("opening_hours")
            or sp.get("business_hours")
            or attrs.get("business_hours")
            or ""
        ).strip() or None
        facilities = attrs.get("facilities") if isinstance(attrs.get("facilities"), Sequence) and not isinstance(attrs.get("facilities"), str) else ()
        online_queue = bool(
            raw.get("onlineQueueSupported")
            or raw.get("online_queue_supported")
            or attrs.get("online_queue_supported")
            or any(any(kw in str(f) for kw in ("排号", "取号", "排队")) for f in facilities)
        )
        queue_status = str(
            raw.get("queueStatus")
            or raw.get("queue_status")
            or attrs.get("queue_status")
            or ""
        ).strip() or None
        address = str(
            raw.get("address")
            or sp.get("address")
            or raw.get("location")
            or sp.get("region")
            or ""
        ).strip() or None
        rating = _as_float(raw.get("rating") or sp.get("rating") or raw.get("trustScore"))
        price = raw.get("average_price") or raw.get("price") or sp.get("average_price")
        must_try_raw = raw.get("mustTry") or raw.get("must_try") or sp.get("recommended_dishes") or ()
        dishes: list[str] = []
        if isinstance(must_try_raw, Sequence) and not isinstance(must_try_raw, str):
            for d in must_try_raw[:4]:
                d_name = str(d.get("name") if isinstance(d, Mapping) else d).strip()
                if d_name:
                    dishes.append(d_name)
        pros_raw = raw.get("pros") or ()
        pros = [str(p).strip() for p in pros_raw[:2] if str(p).strip()] if isinstance(pros_raw, Sequence) and not isinstance(pros_raw, str) else []
        cons_raw = raw.get("cons") or ()
        cons = [str(c).strip() for c in cons_raw[:2] if str(c).strip()] if isinstance(cons_raw, Sequence) and not isinstance(cons_raw, str) else []

        item: dict[str, Any] = {
            "id": str(raw.get("id") or name),
            "name": name,
            "address": address,
            "city": str(raw.get("city") or sp.get("city") or "").strip() or None,
            "longitude": lng,
            "latitude": lat,
            "location_coord": f"{lng:.6f},{lat:.6f}" if (lng is not None and lat is not None) else None,
            "opening_hours": hours,
            "online_queue_supported": online_queue,
            "queue_status": queue_status,
            "rating": round(rating, 1) if rating and 0 < rating <= 5.0 else None,
            "price": str(price) if price not in (None, "", 0, "0") else None,
            "recommended_dishes": dishes,
            "pros": pros,
            "cons": cons,
        }
        normalized.append(item)
    return normalized


def _infer_marker_kind(name: str, category: str = "", role: str = "") -> str:
    combined = f"{name} {category} {role}"
    if "朋友" in combined or "同伴" in combined:
        return "friend"
    if any(k in combined for k in ("酒店", "宾馆", "民宿", "喜来登", "万豪", "希尔顿", "亚朵", "全季", "度假")):
        return "hotel"
    if any(k in combined for k in ("站", "高铁", "火车", "机场", "航站楼", "客运")):
        return "station"
    is_food_name = any(
        k in combined
        for k in ("餐饮", "美食", "火锅", "面", "馄饨", "饭店", "餐厅", "酒楼", "烧烤", "小馆", "菜馆", "茶餐厅", "咖啡")
    )
    if not is_food_name and any(
        k in combined for k in ("古镇", "景区", "景点", "公园", "检票", "博物馆", "广场", "大厦", "园区")
    ):
        return "origin"
    if role == "origin":
        return "origin"
    return "restaurant"


def _pick_route_color(idx: int, label: str, mode: str) -> str:
    if any(k in label for k in ("朋友", "同伴", "B", "乙方", "另一路")):
        return "#EA580C"
    if mode == "walking":
        return "#059669"
    return _ROUTE_PALETTE[idx % len(_ROUTE_PALETTE)]


def _observation_iter(state: Any) -> list[tuple[str, str, Mapping[str, Any]]]:
    """Yield (source, capability, payload_dict) from InvestigationState observations."""

    if state is None:
        return []
    raw_obs = getattr(state, "observations", None) or ()
    extracted: list[tuple[str, str, Mapping[str, Any]]] = []
    for obs in raw_obs:
        source = str(getattr(obs, "source", "") or (obs.get("source") if isinstance(obs, Mapping) else "") or "")
        cap = str(
            getattr(obs, "capability", "")
            or getattr(obs, "operation", "")
            or (obs.get("capability") if isinstance(obs, Mapping) else "")
            or ""
        )
        action = getattr(obs, "action", None)
        if not cap and action is not None:
            cap = str(getattr(action, "capability", "") or getattr(action, "tool_name", "") or "")
        if not source and action is not None:
            source = str(getattr(action, "source", "") or "")

        data = getattr(obs, "data", None) if not isinstance(obs, Mapping) else obs.get("data")
        raw_ret = getattr(obs, "raw_return", None)
        if not isinstance(data, Mapping) and raw_ret is not None:
            ret_data = getattr(raw_ret, "data", None)
            if isinstance(ret_data, Mapping):
                data = ret_data
                source = source or str(getattr(raw_ret, "source", "") or "")
                cap = cap or str(getattr(raw_ret, "operation", "") or "")
        if isinstance(data, Mapping):
            extracted.append((source, cap, data))
    return extracted


def extract_spatial_plan(
    state: Any,
    *,
    recommendations: Sequence[Any] = (),
    pinned_shops: Sequence[Mapping[str, Any]] | None = None,
    user_input: str = "",
) -> dict[str, Any] | None:
    """Build grounded SpatialPlan DTO when geo.* or ctrip_* tools participated."""

    obs_rows = _observation_iter(state)
    geo_or_ctrip = [
        (src, cap, data)
        for src, cap, data in obs_rows
        if src in {"geo", "ctrip"}
        or cap.startswith("geo.")
        or cap.startswith("ctrip")
        or cap in {"resolve_location", "search_around", "route_plan", "distance_matrix", "weather", "time_check"}
    ]
    if not geo_or_ctrip:
        return None

    pin_lookup: dict[str, dict[str, Any]] = {}
    for p in normalize_pinboard_candidates(pinned_shops):
        pin_lookup[p["name"]] = p

    rec_lookup: dict[str, dict[str, Any]] = {}
    for r in recommendations:
        r_dict = r.to_dict() if hasattr(r, "to_dict") else (dict(r) if isinstance(r, Mapping) else {})
        r_name = str(r_dict.get("name") or "").strip()
        if r_name:
            rec_lookup[r_name] = r_dict

    markers_by_key: dict[str, dict[str, Any]] = {}

    def _upsert_marker(
        *,
        name: str,
        lng: float | None,
        lat: float | None,
        kind: str = "restaurant",
        address: str = "",
        opening_hours: str | None = None,
        rating: float | None = None,
        price: str | None = None,
        online_queue: bool = False,
        queue_status: str | None = None,
        badge: str | None = None,
    ) -> str | None:
        if lng is None or lat is None or not (-180 <= lng <= 180 and -90 <= lat <= 90):
            return None
        clean_name = str(name or "").strip() or f"{lng:.4f},{lat:.4f}"
        # Enrich from pinned_shops or recommendations if matching
        for known_name, p_info in pin_lookup.items():
            if known_name in clean_name or clean_name in known_name:
                opening_hours = opening_hours or p_info.get("opening_hours")
                rating = rating or p_info.get("rating")
                price = price or p_info.get("price")
                online_queue = online_queue or bool(p_info.get("online_queue_supported"))
                queue_status = queue_status or p_info.get("queue_status")
                address = address or str(p_info.get("address") or "")
                kind = "restaurant"
                break
        for known_name, r_info in rec_lookup.items():
            if known_name in clean_name or clean_name in known_name:
                sp = r_info.get("shop_profile") if isinstance(r_info.get("shop_profile"), Mapping) else {}
                opening_hours = opening_hours or str(sp.get("opening_hours") or "") or None
                rating = rating or _as_float(r_info.get("rating") or sp.get("rating"))
                address = address or str(sp.get("address") or r_info.get("location") or "")
                kind = "restaurant"
                break

        coord_key = f"{round(lng, 4)}:{round(lat, 4)}"
        existing = markers_by_key.get(coord_key)
        if existing is not None:
            if len(clean_name) > len(existing["name"]) and "," not in clean_name:
                existing["name"] = clean_name
            if kind == "friend":
                existing["kind"] = "friend"
            elif existing["kind"] == "origin" and kind != "origin":
                existing["kind"] = kind
            if opening_hours and not existing.get("openingHours"):
                existing["openingHours"] = opening_hours
            if online_queue:
                existing["onlineQueue"] = True
            if queue_status and not existing.get("queueStatus"):
                existing["queueStatus"] = queue_status
            if rating and not existing.get("rating"):
                existing["rating"] = rating
            if badge and not existing.get("badge"):
                existing["badge"] = badge
            return existing["id"]

        marker_id = f"m_{len(markers_by_key) + 1}"
        markers_by_key[coord_key] = {
            "id": marker_id,
            "order": len(markers_by_key) + 1,
            "name": clean_name,
            "kind": kind,
            "lng": round(lng, 6),
            "lat": round(lat, 6),
            "address": address or None,
            "openingHours": opening_hours,
            "rating": rating,
            "price": price,
            "onlineQueue": online_queue,
            "queueStatus": queue_status,
            "badge": badge,
        }
        return marker_id

    routes: list[dict[str, Any]] = []
    matrix_cells: list[dict[str, Any]] = []
    time_checks: list[dict[str, Any]] = []
    weather_info: dict[str, Any] | None = None
    travel_cards: list[dict[str, Any]] = []
    hotel_candidates_by_id: dict[str, dict[str, Any]] = {}

    def _ingest_hotel_row(row: Mapping[str, Any]) -> None:
        hid = str(row.get("hotel_id") or row.get("id") or "").strip()
        hname = str(row.get("name") or row.get("hotel_name") or "").strip()
        if not hname and not hid:
            return
        key = hid or hname
        existing = hotel_candidates_by_id.get(key, {})
        merged = dict(existing)
        for k in (
            "hotel_id",
            "name",
            "brand",
            "star",
            "rating",
            "review_count",
            "price",
            "currency",
            "within_budget",
            "budget_delta_cny",
            "open_year",
            "renovation_year",
            "latest_upgrade_year",
            "year_label",
            "meets_year_requirement",
            "zone",
            "address",
            "longitude",
            "latitude",
            "location",
            "has_king_bed",
            "has_twin_bed",
            "room_types",
            "highlights",
            "review_pros",
            "review_caveats",
            "sample_reviews",
        ):
            val = row.get(k)
            if val not in (None, "", [], {}):
                merged[k] = val
        hotel_candidates_by_id[key] = merged
        h_lng = _as_float(merged.get("longitude"))
        h_lat = _as_float(merged.get("latitude"))
        if h_lng is not None and h_lat is not None and len(hotel_candidates_by_id) <= 6:
            p_num = merged.get("price")
            p_str = f"¥{p_num}/晚" if p_num not in (None, "") else None
            badge_str = str(merged.get("year_label") or merged.get("brand") or "候选酒店")[:14]
            _upsert_marker(
                name=hname or f"酒店 {hid}",
                lng=h_lng,
                lat=h_lat,
                kind="hotel",
                address=str(merged.get("address") or merged.get("zone") or ""),
                rating=_as_float(merged.get("rating")),
                price=p_str,
                badge=badge_str,
            )

    for _, cap, data in geo_or_ctrip:
        norm_cap = cap[4:] if cap.startswith("geo.") else cap

        if norm_cap == "route_plan" and data.get("status") == "ok":
            orig = data.get("origin") if isinstance(data.get("origin"), Mapping) else {}
            dest = data.get("destination") if isinstance(data.get("destination"), Mapping) else {}
            o_lng, o_lat = _as_float(orig.get("longitude")), _as_float(orig.get("latitude"))
            d_lng, d_lat = _as_float(dest.get("longitude")), _as_float(dest.get("latitude"))
            label = str(data.get("label") or f"{orig.get('name', '起点')} → {dest.get('name', '终点')}").strip()
            mode = str(data.get("mode") or "driving")
            o_kind = _infer_marker_kind(str(orig.get("name") or ""), str(orig.get("category") or ""), role="friend" if "朋友" in label else "origin")
            d_kind = _infer_marker_kind(str(dest.get("name") or ""), str(dest.get("category") or ""), role="destination")
            _upsert_marker(
                name=str(orig.get("name") or "起点"),
                lng=o_lng,
                lat=o_lat,
                kind=o_kind,
                address=str(orig.get("address") or ""),
                opening_hours=str(orig.get("business_hours") or "") or None,
                rating=_as_float(orig.get("rating")),
            )
            _upsert_marker(
                name=str(dest.get("name") or "终点"),
                lng=d_lng,
                lat=d_lat,
                kind=d_kind,
                address=str(dest.get("address") or ""),
                opening_hours=str(dest.get("business_hours") or "") or None,
                rating=_as_float(dest.get("rating")),
            )
            poly_raw = data.get("polyline") if isinstance(data.get("polyline"), list) else []
            poly: list[list[float]] = []
            for pt in poly_raw:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    px, py = _as_float(pt[0]), _as_float(pt[1])
                    if px is not None and py is not None:
                        poly.append([px, py])
            if not poly and o_lng is not None and o_lat is not None and d_lng is not None and d_lat is not None:
                poly = [[o_lng, o_lat], [d_lng, d_lat]]
            if len(poly) >= 2:
                routes.append(
                    {
                        "id": f"route_{len(routes) + 1}",
                        "label": label,
                        "mode": mode,
                        "color": _pick_route_color(len(routes), label, mode),
                        "distanceKm": _as_float(data.get("distance_km")) or round(int(data.get("distance_m") or 0) / 1000.0, 2),
                        "durationMin": int(data.get("duration_min") or 0),
                        "taxiCostYuan": _as_float(data.get("taxi_cost_yuan")),
                        "walkingDistanceM": data.get("walking_distance_m"),
                        "summary": str(data.get("summary") or label),
                        "originName": str(orig.get("name") or "起点"),
                        "destinationName": str(dest.get("name") or "终点"),
                        "polyline": poly,
                        "steps": [
                            str(st.get("instruction") or "")
                            for st in (data.get("steps") or ())[:6]
                            if isinstance(st, Mapping) and st.get("instruction")
                        ],
                    }
                )

        elif norm_cap == "distance_matrix" and data.get("status") == "ok":
            for orig in data.get("origins") or ():
                if isinstance(orig, Mapping):
                    _upsert_marker(
                        name=str(orig.get("name") or "出发地"),
                        lng=_as_float(orig.get("longitude")),
                        lat=_as_float(orig.get("latitude")),
                        kind=_infer_marker_kind(str(orig.get("name") or ""), str(orig.get("category") or ""), role="origin"),
                        address=str(orig.get("address") or ""),
                    )
            for dest in data.get("destinations") or ():
                if isinstance(dest, Mapping):
                    _upsert_marker(
                        name=str(dest.get("name") or "候选店"),
                        lng=_as_float(dest.get("longitude")),
                        lat=_as_float(dest.get("latitude")),
                        kind=_infer_marker_kind(str(dest.get("name") or ""), str(dest.get("category") or ""), role="destination"),
                        address=str(dest.get("address") or ""),
                        opening_hours=str(dest.get("business_hours") or "") or None,
                        rating=_as_float(dest.get("rating")),
                    )
            for cell in data.get("cells") or ():
                if isinstance(cell, Mapping):
                    matrix_cells.append(dict(cell))

        elif norm_cap in ("resolve_location", "search_around") and data.get("status") == "ok":
            center = data.get("center")
            if isinstance(center, Mapping):
                _upsert_marker(
                    name=str(center.get("name") or "中心点"),
                    lng=_as_float(center.get("longitude")),
                    lat=_as_float(center.get("latitude")),
                    kind=_infer_marker_kind(str(center.get("name") or ""), str(center.get("category") or ""), role="origin"),
                    address=str(center.get("address") or ""),
                )
            items = data.get("items") if isinstance(data.get("items"), list) else []
            cap_limit = 2 if norm_cap == "resolve_location" else 5
            for item in items[:cap_limit]:
                if isinstance(item, Mapping):
                    _upsert_marker(
                        name=str(item.get("name") or ""),
                        lng=_as_float(item.get("longitude")),
                        lat=_as_float(item.get("latitude")),
                        kind=_infer_marker_kind(str(item.get("name") or ""), str(item.get("category") or "")),
                        address=str(item.get("address") or ""),
                        opening_hours=str(item.get("business_hours") or "") or None,
                        rating=_as_float(item.get("rating")),
                    )

        elif norm_cap == "time_check" and data.get("status") == "ok":
            time_checks.append(dict(data))

        elif norm_cap == "weather" and data.get("status") == "ok":
            live = data.get("live") if isinstance(data.get("live"), Mapping) else {}
            weather_info = {
                "city": data.get("city"),
                "weather": live.get("weather"),
                "temperatureC": live.get("temperature_c"),
                "wind": f"{live.get('wind_direction') or ''}风 {live.get('wind_power') or ''}".strip(),
                "humidityPct": live.get("humidity_pct"),
            }

        elif cap.startswith("ctrip"):
            if cap == "ctrip_hotel_reviews":
                hid_rev = str(data.get("hotel_id") or "").strip()
                hname_rev = str(data.get("hotel_name") or "").strip()
                target_entry = hotel_candidates_by_id.get(hid_rev)
                if target_entry is None and hname_rev:
                    target_entry = next(
                        (v for v in hotel_candidates_by_id.values() if v.get("name") == hname_rev),
                        None,
                    )
                if target_entry is None and (hid_rev or hname_rev):
                    target_entry = {"hotel_id": hid_rev, "name": hname_rev}
                    hotel_candidates_by_id[hid_rev or hname_rev] = target_entry
                if target_entry is not None:
                    if data.get("review_pros"):
                        target_entry["review_pros"] = list(data["review_pros"])
                    if data.get("review_caveats"):
                        target_entry["review_caveats"] = list(data["review_caveats"])
                    if data.get("rating_breakdown"):
                        target_entry["rating_breakdown"] = dict(data["rating_breakdown"])
                    rev_items = data.get("items") if isinstance(data.get("items"), list) else []
                    if rev_items:
                        target_entry["verified_reviews"] = [
                            {
                                "stay_date": rv.get("stay_date"),
                                "room_name": rv.get("room_name"),
                                "rating": rv.get("rating"),
                                "excerpt": str(rv.get("content") or "")[:120],
                            }
                            for rv in rev_items[:4]
                            if isinstance(rv, Mapping) and rv.get("content")
                        ]
            elif cap == "ctrip_hotel_detail" and isinstance(data.get("item"), Mapping):
                _ingest_hotel_row(data["item"])
            else:
                items = data.get("hotels") or data.get("trains") or data.get("flights") or data.get("items") or ()
                if isinstance(items, list):
                    if "hotel" in cap:
                        for row in items[:6]:
                            if isinstance(row, Mapping):
                                _ingest_hotel_row(row)
                    for row in items[:4]:
                        if isinstance(row, Mapping):
                            title = str(row.get("name") or row.get("train_number") or row.get("flight_no") or "").strip()
                            if title:
                                p_val = row.get("price")
                                yr_lbl = row.get("year_label")
                                detail_parts = [
                                    f"¥{p_val}/晚" if ("hotel" in cap and p_val) else (f"¥{p_val}" if p_val else ""),
                                    str(yr_lbl or ""),
                                    str(row.get("zone") or row.get("address") or row.get("depart_time") or ""),
                                ]
                                travel_cards.append(
                                    {
                                        "kind": "hotel" if "hotel" in cap else ("train" if "train" in cap else "travel"),
                                        "title": title,
                                        "detail": " · ".join(x for x in detail_parts if x)[:60],
                                    }
                                )

    # Also include pinned shops that already have valid coordinates so the user sees all candidates in context
    for p in pin_lookup.values():
        if p.get("longitude") is not None and p.get("latitude") is not None:
            _upsert_marker(
                name=p["name"],
                lng=p["longitude"],
                lat=p["latitude"],
                kind="restaurant",
                address=str(p.get("address") or ""),
                opening_hours=p.get("opening_hours"),
                rating=p.get("rating"),
                price=p.get("price"),
                online_queue=bool(p.get("online_queue_supported")),
                queue_status=p.get("queue_status"),
                badge="备选",
            )

    # Include dining recommendations that carry coordinates so hotel↔restaurant spatial distribution is visible
    for r_name, r_dict in list(rec_lookup.items())[:6]:
        r_lng, r_lat = _extract_lng_lat(r_dict)
        if r_lng is not None and r_lat is not None:
            sp_sub = r_dict.get("shop_profile") if isinstance(r_dict.get("shop_profile"), Mapping) else {}
            avg_p = r_dict.get("average_price") or r_dict.get("price") or sp_sub.get("average_price")
            _upsert_marker(
                name=r_name,
                lng=r_lng,
                lat=r_lat,
                kind="restaurant",
                address=str(sp_sub.get("address") or r_dict.get("location") or ""),
                opening_hours=str(sp_sub.get("opening_hours") or "") or None,
                rating=_as_float(r_dict.get("rating") or sp_sub.get("rating")),
                price=f"人均¥{avg_p}" if avg_p not in (None, "", 0, "0") else None,
            )

    # Fallback connector lines when only distance_matrix was invoked without route_plan
    if not routes and matrix_cells:
        for idx, cell in enumerate(matrix_cells[:4]):
            o_parts = str(cell.get("origin_location") or "").split(",")
            d_parts = str(cell.get("destination_location") or "").split(",")
            if len(o_parts) == 2 and len(d_parts) == 2:
                ox, oy = _as_float(o_parts[0]), _as_float(o_parts[1])
                dx, dy = _as_float(d_parts[0]), _as_float(d_parts[1])
                if ox is not None and oy is not None and dx is not None and dy is not None:
                    lbl = f"{cell.get('origin_name', '起点')} → {cell.get('destination_name', '候选店')}"
                    routes.append(
                        {
                            "id": f"matrix_leg_{idx + 1}",
                            "label": lbl,
                            "mode": "driving",
                            "color": _pick_route_color(idx, lbl, "driving"),
                            "distanceKm": _as_float(cell.get("distance_km")) or 0.0,
                            "durationMin": int(cell.get("duration_min") or 0),
                            "taxiCostYuan": None,
                            "walkingDistanceM": None,
                            "summary": f"{lbl} (~{cell.get('duration_min', '?')} min, {cell.get('distance_km', '?')} km)",
                            "originName": str(cell.get("origin_name") or "起点"),
                            "destinationName": str(cell.get("destination_name") or "终点"),
                            "polyline": [[ox, oy], [dx, dy]],
                            "approximateGeometry": True,
                            "steps": [],
                        }
                    )

    def _hotel_rank_key(hc: Mapping[str, Any]) -> tuple[int, int, int, float, float]:
        has_ver = 1 if hc.get("verified_reviews") else 0
        has_price = 1 if hc.get("price") not in (None, "") else 0
        in_bgt = 1 if hc.get("within_budget") is True else (0 if hc.get("meets_year_requirement") is True else -1)
        p_val = float(hc["price"]) if isinstance(hc.get("price"), (int, float)) else 9999.0
        sc_val = float(hc.get("rating") or 0.0)
        return (has_ver, has_price, in_bgt, -p_val, sc_val)

    sorted_hotels = sorted(hotel_candidates_by_id.values(), key=_hotel_rank_key, reverse=True)
    for hc_top in sorted_hotels[:6]:
        th_lng = _as_float(hc_top.get("longitude"))
        th_lat = _as_float(hc_top.get("latitude"))
        if th_lng is not None and th_lat is not None:
            p_num = hc_top.get("price")
            _upsert_marker(
                name=str(hc_top.get("name") or f"酒店 {hc_top.get('hotel_id')}"),
                lng=th_lng,
                lat=th_lat,
                kind="hotel",
                address=str(hc_top.get("address") or hc_top.get("zone") or ""),
                rating=_as_float(hc_top.get("rating")),
                price=f"¥{p_num}/晚" if p_num not in (None, "") else None,
                badge=str(hc_top.get("year_label") or hc_top.get("brand") or "候选酒店")[:14],
            )

    markers = list(markers_by_key.values())
    hotel_candidates = sorted_hotels[:6]
    timeline = build_fallback_timeline(routes=routes, time_checks=time_checks, matrix_cells=matrix_cells)

    if not markers and not routes and not timeline and not travel_cards and not hotel_candidates:
        return None

    return {
        "coordinateSystem": "GCJ-02",
        "clock": current_shanghai_clock(),
        "markers": markers,
        "routes": routes,
        "matrixCells": matrix_cells[:18],
        "timeline": timeline,
        "timeChecks": time_checks[:6],
        "weather": weather_info,
        "travelCards": travel_cards[:6],
        "hotelCandidates": hotel_candidates,
    }


def build_fallback_timeline(
    *,
    routes: Sequence[Mapping[str, Any]],
    time_checks: Sequence[Mapping[str, Any]],
    matrix_cells: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if time_checks:
        primary = time_checks[-1]
        anchor_hm = str(primary.get("anchor_clock_hm") or primary.get("current_clock_hm") or "")
        if anchor_hm:
            items.append(
                {
                    "time": anchor_hm,
                    "title": "行程基准起点",
                    "detail": f"基准时间 {anchor_hm} ({primary.get('current_weekday_zh') or ''})".strip(),
                    "riskLevel": "info",
                }
            )
        for ms in primary.get("milestones") or ():
            if isinstance(ms, Mapping):
                items.append(
                    {
                        "time": str(ms.get("clock_hm") or ""),
                        "title": str(ms.get("label") or "行程节点"),
                        "detail": f"耗时 {ms.get('add_minutes', 0)} 分钟（累计 +{ms.get('cumulative_minutes', 0)} 分钟）",
                        "riskLevel": "ok",
                    }
                )
        win = primary.get("business_window_evaluation")
        if isinstance(win, Mapping) and win.get("parsed"):
            w_status = str(win.get("window_status") or "")
            arr_hm = str(primary.get("final_clock_hm") or "")
            if w_status == "closed_on_arrival":
                items.append(
                    {
                        "time": arr_hm,
                        "title": "打烊预警：预计到店已停止营业",
                        "detail": f"门店营业时段 {win.get('business_hours_raw')}，预计晚于打烊 {win.get('minutes_since_last_close') or 0} 分钟，建议启用备选或提前取号/改序",
                        "riskLevel": "danger",
                    }
                )
            elif w_status == "tight_cutoff_risk":
                items.append(
                    {
                        "time": arr_hm,
                        "title": "截单风险提醒：临近收厨时段",
                        "detail": f"距打烊仅剩 {win.get('minutes_until_close')} 分钟（营业时段 {win.get('active_window')}），建议途中线上排号或电话确认厨房截单时间",
                        "riskLevel": "warn",
                    }
                )
            elif w_status == "open_comfortable":
                items.append(
                    {
                        "time": arr_hm,
                        "title": "顺利到店用餐窗口",
                        "detail": f"门店正常营业中（距打烊余量 {win.get('minutes_until_close')} 分钟）",
                        "riskLevel": "ok",
                    }
                )

    if not items and routes:
        for idx, rt in enumerate(routes[:4]):
            mode_zh = {
                "driving": "驾车",
                "taxi": "打车",
                "transit": "公交/地铁",
                "walking": "步行",
                "bicycling": "骑行",
            }.get(str(rt.get("mode") or ""), "出行")
            cost_str = f" · 预估 ¥{rt['taxiCostYuan']}" if rt.get("taxiCostYuan") else ""
            items.append(
                {
                    "time": f"路段 {idx + 1}",
                    "title": str(rt.get("label") or f"{rt.get('originName')} → {rt.get('destinationName')}"),
                    "detail": f"{mode_zh}约 {rt.get('durationMin')} 分钟（{rt.get('distanceKm')} km{cost_str}）",
                    "riskLevel": "ok",
                }
            )
    elif not items and matrix_cells:
        for cell in matrix_cells[:4]:
            items.append(
                {
                    "time": f"~{cell.get('duration_min')}m",
                    "title": f"{cell.get('origin_name')} → {cell.get('destination_name')}",
                    "detail": f"路网距离 {cell.get('distance_km')} km，预计通行 {cell.get('duration_min')} 分钟",
                    "riskLevel": "info",
                }
            )
    return items


def format_spatial_facts_for_synthesis(spatial_plan: Mapping[str, Any]) -> str:
    """Format grounded spatial/time observations into concise bullet text for LLM synthesis."""

    lines: list[str] = []
    clock = spatial_plan.get("clock")
    if isinstance(clock, Mapping) and clock.get("display"):
        lines.append(f"- 当前基准时钟：{clock['display']}")
    weather = spatial_plan.get("weather")
    if isinstance(weather, Mapping) and weather.get("weather"):
        lines.append(
            f"- 实时天气：{weather.get('city') or ''} {weather.get('weather')} {weather.get('temperatureC') or ''}°C ({weather.get('wind') or ''})"
        )
    for hc in (spatial_plan.get("hotelCandidates") or ())[:6]:
        if isinstance(hc, Mapping):
            bed_bits: list[str] = []
            if hc.get("has_king_bed"):
                bed_bits.append("含大床房")
            if hc.get("has_twin_bed"):
                bed_bits.append("含双床房")
            rm_preview = " / ".join(str(x) for x in (hc.get("room_types") or ())[:4])
            pros_txt = "、".join(str(x) for x in (hc.get("review_pros") or ())[:4]) or "暂无标签"
            cons_txt = "、".join(str(x) for x in (hc.get("review_caveats") or ())[:3]) or "暂无明显槽点"
            ver_revs = hc.get("verified_reviews") or hc.get("sample_reviews") or ()
            rev_quotes = "；".join(
                f"[{rv.get('stay_date') or '近期'}·{rv.get('room_name') or '住客'}] {rv.get('excerpt')}"
                for rv in ver_revs[:3]
                if isinstance(rv, Mapping) and rv.get("excerpt")
            )
            budget_note = (
                "预算内"
                if hc.get("within_budget") is True
                else (
                    f"超预算 ¥{hc.get('budget_delta_cny')}"
                    if isinstance(hc.get("budget_delta_cny"), (int, float)) and hc["budget_delta_cny"] > 0
                    else ""
                )
            )
            lines.append(
                f"- 携程候选酒店 [{hc.get('name')}]（ID:{hc.get('hotel_id')}｜品牌：{hc.get('brand') or '独立/其他'}｜"
                f"实时房价：¥{hc.get('price')}/晚 {budget_note}｜年份：{hc.get('year_label') or '未标注'}｜"
                f"评分：{hc.get('rating') or '暂无'}分/{hc.get('review_count') or 0}条点评｜"
                f"床型与房型：{'/'.join(bed_bits)} ({rm_preview})｜地址：{hc.get('address') or hc.get('zone') or '已定位'}｜"
                f"住客好评：{pros_txt}｜避坑提醒：{cons_txt}"
                + (f"｜住客原话：{rev_quotes}" if rev_quotes else "")
                + "）"
            )
    for rt in spatial_plan.get("routes") or ():
        if isinstance(rt, Mapping):
            cost_txt = f"，打车约 ¥{rt['taxiCostYuan']}" if rt.get("taxiCostYuan") else ""
            lines.append(
                f"- 实测路线 [{rt.get('label')}]：{rt.get('mode')} 距离 {rt.get('distanceKm')} km，耗时约 {rt.get('durationMin')} 分钟{cost_txt}（{rt.get('summary')}）"
            )
    for cell in (spatial_plan.get("matrixCells") or ())[:16]:
        if isinstance(cell, Mapping):
            lines.append(
                f"- 距离矩阵：{cell.get('origin_name')} → {cell.get('destination_name')}：{cell.get('distance_km')} km / 约 {cell.get('duration_min')} 分钟"
            )
    for tc in spatial_plan.get("timeChecks") or ():
        if isinstance(tc, Mapping):
            ms_txt = " -> ".join(
                f"{m.get('label')}({m.get('clock_hm')})"
                for m in (tc.get("milestones") or ())
                if isinstance(m, Mapping)
            )
            win = tc.get("business_window_evaluation")
            win_txt = ""
            if isinstance(win, Mapping) and win.get("parsed"):
                win_txt = f"｜营业核验：{win.get('window_status')}（营业时间 {win.get('business_hours_raw')}，预计到店 {tc.get('final_clock_hm')}）"
            lines.append(f"- 时间推演：起点 {tc.get('anchor_clock_hm')} -> {ms_txt or tc.get('final_clock_hm')}{win_txt}")
    for mk in spatial_plan.get("markers") or ():
        if isinstance(mk, Mapping) and mk.get("kind") == "restaurant":
            q_txt = "支持线上排号" if mk.get("onlineQueue") else "现场取号/未知"
            if mk.get("queueStatus"):
                q_txt += f"({mk['queueStatus']})"
            lines.append(
                f"- 候选餐厅锚点：{mk.get('name')}｜地址：{mk.get('address') or '已定位'}｜营业：{mk.get('openingHours') or '待核对'}｜排队：{q_txt}"
            )
    for tr in spatial_plan.get("travelCards") or ():
        if isinstance(tr, Mapping):
            lines.append(f"- 携程出行信息：{tr.get('title')}（{tr.get('detail')}）")
    return "\n".join(lines)


_SUMMARY_TIMELINE_BULLET_RE = re.compile(
    r"^\s*[-*]\s+\*\*(?P<time>\d{1,2}:\d{2}(?:\s*[–~—-]\s*\d{1,2}:\d{2})?)\s*[·•｜|\s-]+\s*(?P<title>[^*]+?)\*\*\s*[：:]\s*(?P<detail>.+?)\s*$"
)
_SUMMARY_ALERT_QUOTE_RE = re.compile(
    r"^\s*>\s*(?:\*\*(?P<title>[^*：:]+)[：:]?\*\*|\*\*[^*]+\*\*)?\s*[：:]?\s*(?P<detail>.+?)\s*$"
)


def _infer_text_risk_level(text: str) -> str:
    if any(k in text for k in ("打烊", "停止营业", "已关门", "错过", "赶不上", "来不及")):
        return "danger"
    if any(k in text for k in ("截单", "收厨", "排队", "取号", "等位", "紧张", "风险")):
        return "warn"
    return "ok"


def enrich_spatial_plan_timeline_from_summary(
    spatial_plan: dict[str, Any] | None,
    summary_markdown: str,
) -> None:
    """Promote Agent-reasoned HH:MM Markdown milestones into `spatial_plan['timeline']` when no explicit `time_check` ran."""

    if not isinstance(spatial_plan, dict) or not summary_markdown:
        return
    if spatial_plan.get("timeChecks"):
        return

    parsed_items: list[dict[str, Any]] = []
    for raw_line in summary_markdown.splitlines():
        m = _SUMMARY_TIMELINE_BULLET_RE.match(raw_line)
        if m:
            t_str = m.group("time").strip()
            title_str = m.group("title").strip()
            detail_str = m.group("detail").strip()
            parsed_items.append(
                {
                    "time": t_str,
                    "title": title_str,
                    "detail": detail_str,
                    "riskLevel": _infer_text_risk_level(f"{title_str} {detail_str}"),
                }
            )
            continue

        qm = _SUMMARY_ALERT_QUOTE_RE.match(raw_line)
        if qm:
            q_title = (qm.group("title") or "行程弹性提醒").strip()
            q_detail = qm.group("detail").strip()
            if q_detail:
                parsed_items.append(
                    {
                        "time": "预警",
                        "title": q_title,
                        "detail": q_detail,
                        "riskLevel": _infer_text_risk_level(f"{q_title} {q_detail}"),
                    }
                )

    if parsed_items:
        spatial_plan["timeline"] = parsed_items[:8]
