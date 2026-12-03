"""Unit tests for open-ended spatial & itinerary projection helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from food_agent.contracts import PlatformChannel
from food_agent.research.adaptive.food_workflow import ManagedMcpToolPort
from food_agent.research.spatial_projection import (
    current_shanghai_clock,
    enrich_spatial_plan_timeline_from_summary,
    extract_spatial_plan,
    format_spatial_facts_for_synthesis,
    has_spatial_or_itinerary_cues,
    normalize_pinboard_candidates,
)


@dataclass
class _DummyObs:
    source: str
    capability: str
    data: dict[str, Any]


@dataclass
class _DummyState:
    observations: tuple[_DummyObs, ...]


@pytest.mark.unit
def test_geo_platform_routing() -> None:
    assert ManagedMcpToolPort._platform_for("geo.route_plan", None, {}) == PlatformChannel("geo")
    assert ManagedMcpToolPort._platform_for("geo.distance_matrix", None, {}) == PlatformChannel("geo")
    assert ManagedMcpToolPort._platform_for("geo.time_check", None, {}) == PlatformChannel("geo")
    assert ManagedMcpToolPort._platform_for("route_plan", None, {"source": "geo"}) == PlatformChannel("geo")


@pytest.mark.unit
def test_pinboard_normalization_and_cues() -> None:
    pins = [
        {
            "id": "shop-1",
            "name": "周生记总店",
            "location": "衣裳街",
            "shop_profile": {
                "address": "红旗路99号",
                "longitude": 120.0951,
                "latitude": 30.8683,
                "opening_hours": "07:00-20:30",
                "rating": 4.5,
                "attributes": {"online_queue_supported": True, "queue_status": "小桌前方2桌"},
            },
            "mustTry": [{"name": "传统鲜肉馄饨"}],
            "pros": ["皮薄馅大本地老字号"],
        }
    ]
    norm = normalize_pinboard_candidates(pins)
    assert len(norm) == 1
    assert norm[0]["location_coord"] == "120.095100,30.868300"
    assert norm[0]["online_queue_supported"] is True
    assert norm[0]["opening_hours"] == "07:00-20:30"
    assert has_spatial_or_itinerary_cues("随便聊聊", pins) is True
    assert has_spatial_or_itinerary_cues("朋友半小时后在南浔，我们约哪家吃饭出发方便", None) is True
    assert has_spatial_or_itinerary_cues("找一下湖州本地人吃的面馆", None) is False


@pytest.mark.unit
def test_extract_spatial_plan_returns_none_for_pure_food_search() -> None:
    state = _DummyState(
        observations=(
            _DummyObs(source="xhs_pc", capability="notes.search", data={"items": []}),
        )
    )
    assert extract_spatial_plan(state) is None


@pytest.mark.unit
def test_extract_spatial_plan_multi_route_and_cutoff_alert() -> None:
    clock = current_shanghai_clock()
    assert clock["timezone"] == "Asia/Shanghai"

    state = _DummyState(
        observations=(
            _DummyObs(
                source="geo",
                capability="geo.route_plan",
                data={
                    "status": "ok",
                    "label": "我的路线：湖州站 → 周生记",
                    "mode": "taxi",
                    "distance_m": 8300,
                    "distance_km": 8.3,
                    "duration_s": 1020,
                    "duration_min": 17,
                    "taxi_cost_yuan": 27.0,
                    "summary": "湖州站 -> 周生记 (8.3 km, ~17 min)",
                    "origin": {"name": "湖州站", "longitude": 120.025, "latitude": 30.858, "category": "交通设施;火车站"},
                    "destination": {"name": "周生记总店", "longitude": 120.0951, "latitude": 30.8683, "business_hours": "07:00-20:30"},
                    "polyline": [[120.025, 30.858], [120.06, 30.862], [120.0951, 30.8683]],
                    "steps": [{"instruction": "沿西塞山路向东行驶"}],
                },
            ),
            _DummyObs(
                source="geo",
                capability="geo.route_plan",
                data={
                    "status": "ok",
                    "label": "朋友出发路线：喜来登 → 周生记",
                    "mode": "driving",
                    "distance_m": 9850,
                    "distance_km": 9.85,
                    "duration_s": 1140,
                    "duration_min": 19,
                    "taxi_cost_yuan": 29.0,
                    "summary": "喜来登 -> 周生记 (9.85 km, ~19 min)",
                    "origin": {"name": "湖州喜来登酒店", "longitude": 120.1165, "latitude": 30.9462, "category": "住宿服务;酒店"},
                    "destination": {"name": "周生记总店", "longitude": 120.0951, "latitude": 30.8683},
                    "polyline": [[120.1165, 30.9462], [120.0951, 30.8683]],
                    "steps": [],
                },
            ),
            _DummyObs(
                source="geo",
                capability="geo.time_check",
                data={
                    "status": "ok",
                    "anchor_clock_hm": "19:50",
                    "final_clock_hm": "20:42",
                    "current_weekday_zh": "周二",
                    "milestones": [
                        {"label": "酒店休整", "add_minutes": 35, "cumulative_minutes": 35, "clock_hm": "20:25"},
                        {"label": "打车前往门店", "add_minutes": 17, "cumulative_minutes": 52, "clock_hm": "20:42"},
                    ],
                    "business_window_evaluation": {
                        "parsed": True,
                        "business_hours_raw": "07:00-20:30",
                        "window_status": "closed_on_arrival",
                        "minutes_since_last_close": 12,
                    },
                },
            ),
        )
    )
    plan = extract_spatial_plan(state)
    assert plan is not None
    assert len(plan["routes"]) == 2
    assert plan["routes"][1]["color"] == "#EA580C"  # Friend route distinct orange
    assert len(plan["markers"]) == 3
    assert any(item["riskLevel"] == "danger" for item in plan["timeline"])
    facts = format_spatial_facts_for_synthesis(plan)
    assert "closed_on_arrival" in facts


@pytest.mark.unit
def test_enrich_spatial_plan_timeline_from_summary_markdown() -> None:
    plan: dict[str, Any] = {
        "timeChecks": [],
        "timeline": [
            {"time": "路段 1", "title": "湖州站 → 喜来登", "detail": "约 28 分钟", "riskLevel": "ok"},
        ],
    }
    summary = (
        "**结论：选叶记潮汕鲜牛肉火锅。**\n\n"
        "- **19:35 · 湖州站打车**：至喜来登约28分钟，预计20:03到。\n"
        "- **20:03–20:33 · 酒店放行李休整**：控制在30分钟。\n"
        "- **19:55 · 朋友从南浔出发**：约43分钟，20:38到店先取号排队。\n\n"
        "> **行程弹性提醒**：周生记总店营业至20:30，20:33后出发会直接错过打烊。"
    )
    enrich_spatial_plan_timeline_from_summary(plan, summary)
    assert len(plan["timeline"]) == 4
    assert plan["timeline"][0]["time"] == "19:35"
    assert plan["timeline"][0]["title"] == "湖州站打车"
    assert plan["timeline"][2]["riskLevel"] == "warn"
    assert plan["timeline"][3]["riskLevel"] == "danger"
