"""Unit tests for cross-user XHS raw corpus reuse and direct-serve Geo knowledge store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from food_agent.contracts import PlatformChannel, SourceCall
from food_agent.research.adaptive.food_workflow import ManagedMcpToolPort
from food_agent.services.shared_knowledge_store import (
    SharedKnowledgeStore,
    build_geo_place_key,
    compute_xhs_public_pool_key,
)


class _CountingFakeMcpSession:
    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.snapshot_ref = "snap-test"
        self.snapshot = None

    async def call(
        self,
        platform: PlatformChannel,
        capability: str,
        arguments: Mapping[str, Any],
    ) -> SourceCall:
        self.calls.append((platform.value, capability, dict(arguments)))
        payload = self.responses.get(capability, {"status": "ok"})
        return SourceCall(
            source=platform.value,
            operation=capability,
            success=True,
            data=payload,
        )


@pytest.mark.unit
def test_xhs_public_pool_key_strips_personal_preferences_and_isolates_niche_topics() -> None:
    k1, c1, _, s1 = compute_xhs_public_pool_key("找一下湖州本地人吃的美食店铺", target_city="湖州市")
    k2, c2, _, s2 = compute_xhs_public_pool_key("湖州适合情侣不吃辣的地道餐厅推荐", target_city="湖州")
    k3, c3, _, s3 = compute_xhs_public_pool_key("湖州重口味苍蝇馆子 人均60以内 不用排队", target_city="湖州")

    assert c1 == c2 == c3 == "湖州"
    assert s1 == s2 == s3 == "general_food"
    assert k1 == k2 == k3 == "xhs_pool:湖州||general_food"

    k_niche, _, _, s_niche = compute_xhs_public_pool_key("湖州潮汕牛肉火锅推荐", target_city="湖州")
    assert s_niche == "topic:潮汕牛肉火锅"
    assert k_niche != k1


@pytest.mark.unit
def test_geo_place_key_normalization() -> None:
    assert build_geo_place_key("湖州站", "湖州市") == build_geo_place_key("湖州市 湖州站", "湖州")
    assert build_geo_place_key("120.095123, 30.868345", "湖州") == "coord|120.0951,30.8683"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cross_user_xhs_pool_reuse_and_second_round_escape_hatch() -> None:
    store = SharedKnowledgeStore(allow_memory_only=True)
    store.clear_memory_cache()

    fake_notes = [
        {
            "note_id": f"n_{i}",
            "title": f"湖州老底子探店合集 #{i}",
            "desc": "本地人常去的小馆子记录",
            "comments": [
                {"comment_id": f"c_{i}_{j}", "content": f"推荐周生记和丁莲芳，鲜肉大馄饨皮薄馅足 #{j}"}
                for j in range(6)
            ],
        }
        for i in range(5)
    ]

    # User 1 triggers live XHS crawl and populates the shared Huzhou pool
    session_u1 = _CountingFakeMcpSession(
        {"notes.search": {"status": "success", "items": fake_notes}}
    )
    port_u1 = ManagedMcpToolPort(
        session_u1,  # type: ignore[arg-type]
        target_city="湖州",
        user_query="找一下湖州本地人吃的美食",
        shared_store=store,
    )
    res_u1 = await port_u1.call("notes.search", {"query": "湖州 本地美食"})
    assert res_u1.success is True
    assert len(session_u1.calls) == 1
    assert port_u1.external_xhs_invoked is True
    assert port_u1.shared_xhs_pool_reused is False

    # User 2 (different session, different personal preference) hits shared pool with ZERO crawler calls!
    session_u2 = _CountingFakeMcpSession(
        {"notes.search": {"status": "success", "items": [{"note_id": "new_live", "comments": []}]}}
    )
    port_u2 = ManagedMcpToolPort(
        session_u2,  # type: ignore[arg-type]
        target_city="湖州",
        user_query="湖州重口味不排队苍蝇馆子推荐",
        shared_store=store,
    )
    res_u2 = await port_u2.call("notes.search", {"query": "湖州 重口味 苍蝇馆子"})
    assert res_u2.success is True
    assert len(session_u2.calls) == 0  # Zero external XHS crawl!
    assert port_u2.shared_xhs_pool_reused is True
    assert port_u2.external_xhs_invoked is False
    assert isinstance(res_u2.data, Mapping)
    assert len(res_u2.data["items"]) == 5

    # Escape-hatch: if Planner/Critic calls the same pool_key a SECOND time in the same run, penetrate to live XHS!
    res_u2_round2 = await port_u2.call("notes.search", {"query": "湖州 本地美食"})
    assert res_u2_round2.success is True
    assert len(session_u2.calls) == 1
    assert port_u2.external_xhs_invoked is True

    store.clear_memory_cache()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_geo_direct_serve_alias_and_grid_route_reuse() -> None:
    store = SharedKnowledgeStore(allow_memory_only=True)
    store.clear_memory_cache()

    fake_geo_responses = {
        "geo.resolve_location": {
            "status": "ok",
            "provider": "amap",
            "coordinate_system": "GCJ-02",
            "count": 1,
            "items": [
                {
                    "poi_id": "B0FFG12345",
                    "name": "湖州太湖喜来登温泉度假酒店",
                    "address": "太湖路5858号",
                    "city": "湖州市",
                    "longitude": 120.11652,
                    "latitude": 30.94621,
                    "coordinate_system": "GCJ-02",
                }
            ],
        },
        "geo.route_plan": {
            "status": "ok",
            "provider": "amap",
            "mode": "taxi",
            "label": "第一段：湖州站→月亮酒店",
            "distance_m": 17270,
            "distance_km": 17.27,
            "duration_s": 1680,
            "duration_min": 28,
            "taxi_cost_yuan": 67.0,
            "summary": "湖州站 -> 湖州太湖喜来登温泉度假酒店 (17.3 km, ~28 min)",
            "origin": {"name": "湖州站", "longitude": 120.0251, "latitude": 30.8582, "city": "湖州市"},
            "destination": {
                "name": "湖州太湖喜来登温泉度假酒店",
                "longitude": 120.11652,
                "latitude": 30.94621,
                "city": "湖州市",
            },
            "polyline": [[120.0251, 30.8582], [120.11652, 30.94621]],
            "steps": [],
        },
    }

    session_1 = _CountingFakeMcpSession(fake_geo_responses)
    port_1 = ManagedMcpToolPort(
        session_1,  # type: ignore[arg-type]
        target_city="湖州",
        user_query="去月亮酒店",
        shared_store=store,
    )
    r_loc1 = await port_1.call("geo.resolve_location", {"keyword": "月亮酒店", "city": "湖州"})
    assert r_loc1.success is True
    assert len(session_1.calls) == 1

    r_rt1 = await port_1.call(
        "geo.route_plan",
        {"origin": "湖州站", "destination": "月亮酒店", "mode": "taxi", "label": "第一段"},
    )
    assert r_rt1.success is True
    assert len(session_1.calls) == 2

    # User 2 queries canonical hotel name AND queries route via raw coordinates + canonical name:
    # BOTH hit direct-serve locally with ZERO gd-mcp HTTP calls!
    session_2 = _CountingFakeMcpSession({})
    port_2 = ManagedMcpToolPort(
        session_2,  # type: ignore[arg-type]
        target_city="湖州",
        user_query="朋友去喜来登汇合",
        shared_store=store,
    )
    r_loc2 = await port_2.call(
        "geo.resolve_location",
        {"keyword": "湖州太湖喜来登温泉度假酒店", "city": "湖州"},
    )
    assert r_loc2.success is True
    assert isinstance(r_loc2.data, Mapping)
    assert r_loc2.data.get("cache_hit") is True

    r_rt2 = await port_2.call(
        "geo.route_plan",
        {
            "origin": "120.02505,30.85818",
            "destination": "湖州太湖喜来登温泉度假酒店",
            "mode": "taxi",
            "label": "朋友路线：高铁站→喜来登",
        },
    )
    assert r_rt2.success is True
    assert len(session_2.calls) == 0  # ZERO gd-mcp calls!
    assert port_2.geo_direct_hits == 2
    assert isinstance(r_rt2.data, Mapping)
    assert r_rt2.data["label"] == "朋友路线：高铁站→喜来登"

    store.clear_memory_cache()
