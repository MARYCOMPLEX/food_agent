"""Unit tests for multi-domain Ctrip hotel + session spatial memory + AMap commute projection."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from food_agent.events.step_projection import LegacySixStepProjection
from food_agent.research.mcp import translate_mcp_arguments, unwrap_single_request_input_schema
from food_agent.research.session_corpus import build_session_memory_digest
from food_agent.research.spatial_projection import (
    extract_spatial_plan,
    format_spatial_facts_for_synthesis,
)
from food_agent.schemas import ConversationContext, RestaurantRecommendation
from food_agent.services.session_corpus_store import SessionCorpusRecord

pytestmark = pytest.mark.unit


def test_mcp_argument_translation_supports_flat_and_wrapped_ctrip_schemas() -> None:
    # 1. Flat Ctrip hotel schema with Pydantic anyOf optional fields
    flat_hotel_schema = {
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "check_in": {"type": "string", "default": "明天"},
            "area": {"type": "string", "default": ""},
            "brands": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}, {"type": "null"}]},
            "max_price": {"anyOf": [{"type": "number", "minimum": 30}, {"type": "null"}]},
            "min_open_or_renovation_year": {"anyOf": [{"type": "integer", "minimum": 1990}, {"type": "null"}]},
            "bed_preference": {"type": "string", "default": ""},
        },
        "required": ["city"],
    }
    translated, meta = translate_mcp_arguments(
        flat_hotel_schema,
        {
            "city_name": "泰州",
            "date": "本周五",
            "district": "海陵区 老街",
            "brand": ["华住会", "如家"],
            "budget": "200",
            "after_year": "2024",
            "bed_type": "大床",
        },
    )
    assert translated["city"] == "泰州"
    assert translated["check_in"] == "本周五"
    assert translated["area"] == "海陵区 老街"
    assert translated["brands"] == ["华住会", "如家"]
    assert translated["max_price"] == 200.0
    assert translated["min_open_or_renovation_year"] == 2024
    assert translated["bed_preference"] == "大床"
    assert "dropped_arguments" not in meta

    # 2. Wrapped FastMCP `request: TrainSearchInput` schema
    wrapped_train_schema = {
        "$defs": {
            "TrainSearchInput": {
                "type": "object",
                "properties": {
                    "origin": {"type": "string"},
                    "destination": {"type": "string"},
                    "depart_date": {"type": "string"},
                },
                "required": ["origin", "destination", "depart_date"],
            }
        },
        "type": "object",
        "properties": {"request": {"$ref": "#/$defs/TrainSearchInput"}},
        "required": ["request"],
    }
    unwrapped = unwrap_single_request_input_schema(wrapped_train_schema)
    assert set(unwrapped["properties"].keys()) == {"origin", "destination", "depart_date"}

    wrapped_args, _ = translate_mcp_arguments(
        wrapped_train_schema,
        {"from": "上海", "to": "泰州", "date": "本周五"},
    )
    assert wrapped_args == {
        "request": {"origin": "上海", "destination": "泰州", "depart_date": "本周五"}
    }


def test_session_memory_digest_surfaces_spatial_clusters() -> None:
    corpus = SessionCorpusRecord(
        session_id="sess_tz_1",
        target_city="泰州",
        notes=[{"note_id": "n1", "title": "泰州早茶"}],
        comments=[{"comment_id": "c1", "text": "郭二早茶和丰德园都在海陵区"}],
        candidates=[
            {
                "core_brand": "郭二早茶",
                "inferred_category": "早茶",
                "district_hints": ["海陵区"],
                "landmark_hints": ["城中街道蒲田路"],
                "recommended_dishes": ["蟹黄包"],
                "evidence_quotes": ["本地人爱去"],
            },
            {
                "core_brand": "丰德园·泰州早茶",
                "inferred_category": "早茶",
                "district_hints": ["海陵区"],
                "landmark_hints": ["老街景区"],
                "recommended_dishes": ["秧草包"],
                "evidence_quotes": ["早茶地道"],
            },
        ],
    )
    ctx = ConversationContext(session_id="sess_tz_1", target_city="泰州")
    digest = build_session_memory_digest(corpus, ctx)
    assert digest["available"] is True
    assert "海陵区" in digest["spatial_clusters"]["top_districts"]
    assert len(digest["spatial_clusters"]["top_areas"]) >= 1


def test_spatial_projection_merges_ctrip_hotels_reviews_and_geo_matrix() -> None:
    @dataclass
    class _FakeObs:
        source: str
        capability: str
        data: dict

    @dataclass
    class _FakeState:
        observations: tuple

    state = _FakeState(
        observations=(
            _FakeObs(
                source="ctrip",
                capability="ctrip_hotel_search",
                data={
                    "ok": True,
                    "items": [
                        {
                            "hotel_id": 133627517,
                            "name": "如家·neo酒店(泰州老街育才路店)",
                            "brand": "首旅如家·如家neo",
                            "price": 184,
                            "within_budget": True,
                            "year_label": "2026年开业",
                            "rating": 4.7,
                            "review_count": 118,
                            "longitude": 119.9412,
                            "latitude": 32.4785,
                            "address": "海陵区育才路88号",
                            "has_king_bed": True,
                            "has_twin_bed": True,
                            "room_types": ["商务大床房", "标准双床房"],
                            "review_pros": ["位置优越出行方便"],
                            "review_caveats": ["隔音欠佳"],
                        }
                    ],
                },
            ),
            _FakeObs(
                source="ctrip",
                capability="ctrip_hotel_reviews",
                data={
                    "ok": True,
                    "hotel_id": 133627517,
                    "hotel_name": "如家·neo酒店(泰州老街育才路店)",
                    "review_pros": ["全新/新装修设施新", "干净卫生整洁"],
                    "review_caveats": ["隔音欠佳"],
                    "items": [
                        {
                            "stay_date": "2026-10-12",
                            "room_name": "商务大床房",
                            "rating": 4.8,
                            "content": "2026新开的店，离泰州老街和早茶店很近，干净整洁，就是走廊稍微有点声音。",
                        }
                    ],
                },
            ),
            _FakeObs(
                source="geo",
                capability="geo.distance_matrix",
                data={
                    "status": "ok",
                    "origins": [{"name": "如家·neo酒店(泰州老街育才路店)", "longitude": 119.9412, "latitude": 32.4785}],
                    "destinations": [{"name": "郭二早茶", "longitude": 119.9215, "latitude": 32.4901}],
                    "cells": [
                        {
                            "origin_name": "如家·neo酒店(泰州老街育才路店)",
                            "destination_name": "郭二早茶",
                            "origin_location": "119.9412,32.4785",
                            "destination_location": "119.9215,32.4901",
                            "distance_km": 2.4,
                            "duration_min": 8,
                        }
                    ],
                },
            ),
        )
    )
    recs = [
        RestaurantRecommendation(
            name="郭二早茶",
            location="海陵区蒲田路",
            rating=4.4,
            average_price="35",
            shop_profile={"longitude": 119.9215, "latitude": 32.4901, "address": "海陵区蒲田路"},
        )
    ]
    plan = extract_spatial_plan(state, recommendations=recs, user_input="找一家200以内酒店")
    assert plan is not None
    assert len(plan["hotelCandidates"]) == 1
    hc = plan["hotelCandidates"][0]
    assert hc["price"] == 184
    assert "verified_reviews" in hc
    kinds = {m["kind"] for m in plan["markers"]}
    assert "hotel" in kinds
    assert "restaurant" in kinds
    facts_txt = format_spatial_facts_for_synthesis(plan)
    assert "¥184/晚" in facts_txt
    assert "2026年开业" in facts_txt
    assert "2.4 km / 约 8 分钟" in facts_txt


def test_dynamic_step_projection_appends_custom_steps_without_breaking_legacy() -> None:
    proj = LegacySixStepProjection()
    proj.initialize()
    assert len(proj.steps) == 6
    proj.update("step_ctrip", "loading", "检索携程区域酒店...")
    assert any(s["id"] == "step_ctrip" and s["status"] == "loading" for s in proj.steps)
