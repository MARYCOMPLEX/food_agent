"""Unit & integration tests for activated B3 4-layer Long/Short-Term Memory,
ContextAssembler, PersonalizedReranker, FeedbackIngestor, and Ctrip Travel Synergy.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from dotenv import dotenv_values

from food_agent.contracts import AgentToolExecutionContext, FeedbackAction, PlatformChannel, SourceCall
from food_agent.personalization.runtime_service import (
    USER_MEMORY_CAPABILITIES,
    UserMemoryRuntimeService,
    canonical_subject_id,
)
from food_agent.research.adaptive import AdaptiveCritic, AdaptivePlanner
from food_agent.research.adaptive.food_workflow import AdaptiveFoodResearchWorkflow
from food_agent.research.mcp import ManagedMcpToolSession
from food_agent.schemas import ConversationContext, RestaurantRecommendation


@pytest.fixture(autouse=True)
def _scoped_dotenv_for_memory_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        for k, v in dotenv_values(env_file).items():
            if v is not None:
                monkeypatch.setenv(k, v)


def test_canonical_subject_id_enforces_contract_bounds() -> None:
    s1 = canonical_subject_id("anonymous")
    s2 = canonical_subject_id("user_short")
    s3 = canonical_subject_id("user_long_identifier_123456")
    assert len(s1) >= 20 and s1 != "anonymous"
    assert len(s2) >= 20
    assert s3 == "user_long_identifier_123456"


@pytest.mark.asyncio
async def test_b3_memory_write_snapshot_context_assembly_and_reranker_e2e() -> None:
    """Verify real PG + Redis authority write, EXPLICIT/INFERRED records, ContextAssembler, and PersonalizedReranker."""
    svc = UserMemoryRuntimeService()
    ready = await svc._ensure_ready()
    if not ready:
        pytest.skip("PostgreSQL / Redis not running in current test environment")

    subj = f"test_mem_user_{uuid4().hex[:14]}"
    sid_1 = f"sess-ltm-1-{uuid4().hex[:8]}"

    # 1. Session 1: User states home base, habitual spicy preference, budget, and hard cilantro exclusion
    write_res = await svc.record_turn_and_extract_memories(
        subject_ref=subj,
        session_id=sid_1,
        role="user",
        content="我在苏州工作，平时喜欢重口味爱吃辣，千万不吃香菜，平时人均80以内",
        target_city="苏州",
        turn_index=1,
    )
    assert write_res["committed"] is True
    assert "dietary:no_cilantro" in write_res["explicit_keys"]
    assert "taste:flavor_heavy_spicy" in write_res["explicit_keys"]
    assert "profile:home_location" in write_res["explicit_keys"]
    assert "budget:per_capita_max" in write_res["explicit_keys"]

    # 2. User favorites a BBQ shop -> ingests FeedbackEvent + 180-day INFERRED affinity
    fb_res = await svc.ingest_favorite_feedback(
        subject_ref=subj,
        restaurant={
            "id": "rest_ajian_001",
            "name": "阿健烧烤(月泊湾中逸广场店)",
            "category": "烧烤",
            "city": "苏州",
        },
        action=FeedbackAction.FAVORITE,
    )
    assert fb_res["committed"] is True

    # 3. Brand-new Session 2: load_user_memory_context recalls everything across sessions!
    sid_2 = f"sess-ltm-2-{uuid4().hex[:8]}"
    ctx_digest = await svc.load_user_memory_context(subj, session_id=sid_2)
    assert ctx_digest["available"] is True
    assert ctx_digest["home_city"] == "苏州"
    assert "不吃香菜" in ctx_digest["hard_constraints"]
    assert any("重口味" in p for p in ctx_digest["taste_preferences"])
    assert ctx_digest["habitual_budget_max"] == 80
    assert any("烧烤" in inf for inf in ctx_digest["inferred_affinities"])
    assert ctx_digest["assembled_memory_tokens"] > 0

    # 4. PersonalizedReranker filters out cilantro-violating shop and boosts spicy/BBQ shops over bland soup!
    raw_recs = [
        RestaurantRecommendation(
            name="清汤白水阳春面",
            location="姑苏区",
            features=["清汤面"],
            pros=["清淡鲜甜本味"],
            average_price=25.0,
            shop_profile={"category": "苏式面馆"},
            evidence_refs=["ev:1"],
        ),
        RestaurantRecommendation(
            name="云南香菜拌牛肉馆",
            location="姑苏区",
            features=["满盆香菜拌牛肉"],
            pros=["香菜控必冲"],
            average_price=65.0,
            shop_profile={"category": "云南菜"},
            evidence_refs=["ev:2"],
        ),
        RestaurantRecommendation(
            name="湘膳老长沙土菜馆",
            location="十全街",
            features=["小炒黄牛肉", "剁椒鱼头"],
            pros=["重口味香辣下饭"],
            average_price=72.0,
            shop_profile={"category": "湘菜"},
            evidence_refs=["ev:3"],
        ),
    ]
    reranked = await svc.rerank_recommendations_for_user(
        raw_recs,
        subject_ref=subj,
        current_user_input="周末聚餐推荐几家店",
    )
    reranked_names = [r.name for r in reranked]
    assert "云南香菜拌牛肉馆" not in reranked_names, "Hard dietary constraint ('不吃香菜') must filter out cilantro shop!"
    assert reranked_names[0] == "湘膳老长沙土菜馆", f"Expected spicy shop boosted to #1, got {reranked_names}"


class _TravelInspectSession(ManagedMcpToolSession):
    def __init__(self) -> None:
        self.opened_platforms: tuple[PlatformChannel, ...] = ()
        self._snapshot: Any = None

    async def open(self, context: AgentToolExecutionContext) -> None:
        from types import SimpleNamespace

        self.opened_platforms = context.platforms
        proj = [
            SimpleNamespace(platform=PlatformChannel.XHS_PC, capability="notes.search", public_name="notes.search", capability_version="1.0"),
            SimpleNamespace(platform=PlatformChannel("ctrip"), capability="ctrip_train_search", public_name="ctrip_train_search", capability_version="1.0"),
        ]
        self._snapshot = SimpleNamespace(snapshot_ref="snap-travel-syn", projection=tuple(proj), tools=())

    async def call(self, platform: PlatformChannel, capability: str, arguments: dict[str, Any]) -> SourceCall:
        return SourceCall(source=platform.value, operation=capability, success=True, data={"items": []})


@pytest.mark.asyncio
async def test_ctrip_travel_synergy_and_home_city_inheritance_in_workflow() -> None:
    """Verify workflow auto-mounts Ctrip platform on travel queries and inherits home_city on new sessions."""
    svc = UserMemoryRuntimeService()
    ready = await svc._ensure_ready()
    if not ready:
        pytest.skip("PostgreSQL / Redis not running")

    subj = f"test_travel_user_{uuid4().hex[:14]}"
    await svc.record_turn_and_extract_memories(
        subject_ref=subj,
        session_id=f"seed-{uuid4().hex[:8]}",
        role="user",
        content="我在苏州工作，平时无辣不欢",
        target_city="苏州",
    )

    sess = _TravelInspectSession()
    observed_goals: list[dict[str, Any]] = []

    class _InspectModel:
        async def generate(self, request: Any) -> dict[str, Any]:
            import json

            ctx_json = json.loads(request.messages[-1].content.split("CONTEXT=", 1)[1])
            if request.model_role == "research_planner":
                observed_goals.append(ctx_json)
            return {"actions": [], "stop": True, "reason": "verified"}

    wf = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: sess,
        planner=AdaptivePlanner(_InspectModel()),
        critic=AdaptiveCritic(_InspectModel()),
    )
    # Brand-new session WITHOUT specifying city, asking about food + hotel!
    ctx = ConversationContext(session_id=f"new-sess-{uuid4().hex[:8]}", subject_key=subj)
    await wf.execute("周末聚餐推荐几家好店，顺便看看附近酒店住宿", ctx)

    # 1. Ctrip platform was dynamically mounted!
    assert PlatformChannel("ctrip") in sess.opened_platforms
    # 2. Home city ('苏州') was automatically inherited from long-term memory!
    assert ctx.target_city == "苏州"
    # 3. Both `user_long_term_memory` and `user.memory_search` tool were exposed to Planner!
    assert observed_goals[0]["goal"]["user_long_term_memory"]["available"] is True
    cap_names = {c["capability"] for c in observed_goals[0]["state"]["tool_capabilities"]}
    assert USER_MEMORY_CAPABILITIES.issubset(cap_names)
    assert "ctrip_train_search" in cap_names


@pytest.mark.asyncio
async def test_duplicate_explicit_statement_stays_active_and_unfavorite_revokes_inferred_memory() -> None:
    """Regression for P0-2 & P1-3: repeating explicit facts never self-destructs to superseded;
    changing value supersedes cleanly; unfavoriting revokes inferred affinity and drains outbox.
    """
    svc = UserMemoryRuntimeService()
    ready = await svc.ensure_ready()
    if not ready:
        pytest.skip("PostgreSQL / Redis not running")

    subj = f"test_idem_user_{uuid4().hex[:14]}"
    sid = f"sess-idem-{uuid4().hex[:8]}"

    # 1st explicit statement
    await svc.record_turn_and_extract_memories(
        subject_ref=subj,
        session_id=sid,
        role="user",
        content="我在苏州工作，千万不吃香菜",
        target_city="苏州",
        turn_index=1,
    )
    # 2nd identical explicit statement -> MUST remain active!
    await svc.record_turn_and_extract_memories(
        subject_ref=subj,
        session_id=sid,
        role="user",
        content="提醒一下我还是在苏州工作，真的不吃香菜",
        target_city="苏州",
        turn_index=2,
    )
    ctx_after_repeat = await svc.load_user_memory_context(subj, session_id=sid)
    assert ctx_after_repeat["available"] is True
    assert ctx_after_repeat["home_city"] == "苏州"
    assert "不吃香菜" in ctx_after_repeat["hard_constraints"]

    # 3rd statement updates home_location to 成都 -> supersedes old record with new salted ID!
    await svc.record_turn_and_extract_memories(
        subject_ref=subj,
        session_id=sid,
        role="user",
        content="我现在搬到成都工作了",
        target_city="成都",
        turn_index=3,
    )
    ctx_after_change = await svc.load_user_memory_context(subj, session_id=sid)
    assert ctx_after_change["home_city"] == "成都"
    assert "不吃香菜" in ctx_after_change["hard_constraints"]

    # Favorite + Unfavorite revocation
    await svc.ingest_favorite_feedback(
        subject_ref=subj,
        restaurant={
            "id": "rest_revoke_bbq_99",
            "name": "测试碳烤羊腿店",
            "category": "烧烤",
            "city": "成都",
        },
        action=FeedbackAction.FAVORITE,
    )
    ctx_fav = await svc.load_user_memory_context(subj, session_id=sid)
    assert any("烧烤" in item or "测试碳烤羊腿店" in item for item in ctx_fav["inferred_affinities"])

    rev_res = await svc.revoke_favorite_feedback(
        subject_ref=subj,
        restaurant_id="rest_revoke_bbq_99",
        restaurant={"id": "rest_revoke_bbq_99", "name": "测试碳烤羊腿店", "category": "烧烤"},
    )
    assert rev_res["revoked"] >= 1
    ctx_unfav = await svc.load_user_memory_context(subj, session_id=sid)
    assert not any("测试碳烤羊腿店" in item for item in ctx_unfav["inferred_affinities"])
