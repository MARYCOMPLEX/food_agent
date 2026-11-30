"""Unit & integration tests for Upgrade 1 (colloquial recall, honest DP status, DB cache fallback)
and Upgrade 2 (Unified Agentic Context Memory + First-Class `session.corpus_search` / `session.shop_dossier` Tools).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from food_agent.contracts import (
    AgentToolExecutionContext,
    PlatformChannel,
    SourceCall,
)
from food_agent.domain_packs.food.semantic_resolver import (
    SemanticShopCandidate,
    build_xhs_colloquial_queries,
    parse_user_intent_constraints,
)
from food_agent.events.bus import InMemoryEventBus
from food_agent.events.emitter import SearchEventEmitter
from food_agent.orchestrator import XHSFoodOrchestrator
from food_agent.research.adaptive import AdaptiveCritic, AdaptivePlanner, ScriptedModelPort
from food_agent.research.adaptive.food_workflow import AdaptiveFoodResearchWorkflow
from food_agent.research.mcp import ManagedMcpToolSession
from food_agent.research.session_corpus import (
    SESSION_CORPUS_CAPABILITIES,
    build_session_memory_digest,
)
from food_agent.schemas import ConversationContext
from food_agent.services.session_corpus_store import (
    SessionCorpusRecord,
    get_session_corpus_store,
)


@pytest.fixture(autouse=True)
def _clean_corpus_l0_cache():
    store = get_session_corpus_store()
    store.clear_memory_cache()
    yield
    store.clear_memory_cache()


# ---------------------------------------------------------------------------
# Upgrade 1A: Colloquial XHS Query Simplification & Dual-Recall
# ---------------------------------------------------------------------------


def test_build_xhs_colloquial_queries_condenses_and_expands_huqiu() -> None:
    intent = parse_user_intent_constraints("苏州虎丘本地人经常吃的烧烤")
    assert intent.target_city == "苏州"
    assert intent.target_district == "虎丘区"
    assert intent.target_cuisine == "烧烤"

    queries = build_xhs_colloquial_queries("苏州 虎丘 烧烤 老店 夜宵 本地人", intent)
    assert len(queries[0].split()) <= 3
    assert "烧烤" in queries[0]
    assert "苏州狮山 烧烤" in queries
    assert "苏州新区 烧烤" in queries


# ---------------------------------------------------------------------------
# Upgrade 1B & 1C: Honest Profile Status + Local DB Cache Fallback on Challenge
# ---------------------------------------------------------------------------


class _FakeHuqiuSession(ManagedMcpToolSession):
    def __init__(self) -> None:
        super().__init__(None, None)
        self.xhs_search_queries: list[str] = []

    async def open(self, context: AgentToolExecutionContext) -> None:
        from types import SimpleNamespace

        self._context = context
        self._closed = False
        proj = [
            SimpleNamespace(platform=PlatformChannel.XHS_PC, capability="notes.search", public_name="notes.search", capability_version="1.0"),
            SimpleNamespace(platform=PlatformChannel.XHS_PC, capability="notes.detail", public_name="notes.detail", capability_version="1.0"),
            SimpleNamespace(platform=PlatformChannel.XHS_PC, capability="comments.search", public_name="comments.search", capability_version="1.0"),
            SimpleNamespace(platform=PlatformChannel.DIANPING, capability="places.search", public_name="places.search", capability_version="1.0"),
            SimpleNamespace(platform=PlatformChannel.DIANPING, capability="places.detail", public_name="places.detail", capability_version="1.0"),
        ]
        self._snapshot = SimpleNamespace(snapshot_ref="snap-huqiu-test", projection=tuple(proj), tools=())  # type: ignore[assignment]

    async def call(
        self,
        platform: PlatformChannel,
        capability: str,
        arguments: dict[str, Any],
    ) -> SourceCall:
        if platform == PlatformChannel.XHS_PC and capability == "notes.search":
            q = str(arguments.get("query") or "")
            self.xhs_search_queries.append(q)
            if "狮山" in q:
                items = [{"note_id": "n_shishan_1", "title": "狮山夜宵烧烤求推荐"}]
            elif "新区" in q:
                items = [{"note_id": "n_xinqu_1", "title": "苏州新区宝藏烤串"}]
            else:
                items = [{"note_id": "n_huqiu_1", "title": "虎丘烧烤合集"}]
            return SourceCall(source="xhs_pc", operation="notes.search", success=True, data={"items": items})

        if platform == PlatformChannel.XHS_PC and capability == "notes.detail":
            nid = str(arguments.get("note_id") or "")
            comms_by_nid = {
                "n_huqiu_1": [
                    {"comment_id": "c1", "content": "枫桥月泊湾那边的阿建烧烤，羊肉串和烤鸡翅绝了，下午4点点单晚上才吃上"},
                ],
                "n_shishan_1": [
                    {"comment_id": "c2", "content": "狮山的小东北烧烤，砖头瓦块很地道，本地人常去"},
                ],
                "n_xinqu_1": [
                    {"comment_id": "c3", "content": "绿宝广场旁边的露家烧烤，胸口油一绝，就是大众搜不到"},
                ],
                "n_xiangcai_1": [
                    {"comment_id": "c4", "content": "凤凰街的老湘情土菜馆猛火现炒超辣，还有观前街蜀大侠老火锅重油麻辣"},
                ],
            }
            return SourceCall(
                source="xhs_pc",
                operation="notes.detail",
                success=True,
                data={"items": [{"note_id": nid, "title": f"笔记_{nid}", "comments": comms_by_nid.get(nid, [])}]},
            )

        if platform == PlatformChannel.DIANPING:
            return SourceCall(
                source="dianping",
                operation=capability,
                success=False,
                error_code="challenge_required",
                error_message="Dianping interactive verification slider required",
                data={"is_error": True, "error": "challenge_required"},
            )

        return SourceCall(source=platform.value, operation=capability, success=True, data={"items": []})


@pytest.mark.asyncio
async def test_colloquial_dual_recall_and_db_cache_fallback_when_dianping_challenged() -> None:
    fake_session = _FakeHuqiuSession()

    def session_factory() -> ManagedMcpToolSession:
        return fake_session

    scripted_model = ScriptedModelPort(
        [
            {
                "actions": [
                    {
                        "action_id": "act-xhs-1",
                        "kind": "tool",
                        "capability": "notes.search",
                        "arguments": {"query": "虎丘 烧烤 老店 夜宵 本地人", "include_comments": True, "max_comments": 20},
                    }
                ],
                "stop": False,
                "reason": "collect xhs comments",
            },
            {
                "stop": True,
                "reason": "已获取多篇食客评论",
                "findings": [],
            },
        ]
    )

    async def mock_semantic_llm(sys_p: str, usr_p: str) -> str:
        cands = []
        if "阿建烧烤" in usr_p:
            cands.append(
                {
                    "core_brand": "阿建烧烤",
                    "raw_mention": "阿建烧烤",
                    "district_hint": "虎丘区",
                    "landmark_hint": "月泊湾",
                    "inferred_category": "烧烤",
                    "matches_user_cuisine": True,
                    "polarity": "recommend",
                    "recommended_dishes": ["羊肉串", "烤鸡翅"],
                    "comment_ids": ["C1"],
                    "reason_quote": "羊肉串和烤鸡翅绝了",
                }
            )
        if "小东北烧烤" in usr_p:
            cands.append(
                {
                    "core_brand": "小东北烧烤",
                    "raw_mention": "小东北烧烤",
                    "district_hint": "虎丘区",
                    "landmark_hint": "狮山",
                    "inferred_category": "烧烤",
                    "matches_user_cuisine": True,
                    "polarity": "recommend",
                    "recommended_dishes": ["烤鸡架"],
                    "comment_ids": ["C1"],
                    "reason_quote": "狮山本地人常去",
                }
            )
        if "露家烧烤" in usr_p:
            cands.append(
                {
                    "core_brand": "露家烧烤",
                    "raw_mention": "露家烧烤",
                    "district_hint": "虎丘区",
                    "landmark_hint": "绿宝广场",
                    "inferred_category": "烧烤",
                    "matches_user_cuisine": True,
                    "polarity": "recommend",
                    "recommended_dishes": ["胸口油"],
                    "comment_ids": ["C1"],
                    "reason_quote": "胸口油一绝",
                }
            )
        return json.dumps({"candidates": cands}, ensure_ascii=False)

    fake_storage = MagicMock()
    fake_storage.is_initialized = False
    fake_storage.pool = None
    fake_storage.search_cached_dianping_restaurants = AsyncMock(
        return_value=[
            {
                "shop_id": "dp_ajian_001",
                "provider_id": "dp_ajian_001",
                "name": "阿健烧烤(月泊湾中逸广场店)",
                "rating": 4.1,
                "score": 4.1,
                "average_price": 58.0,
                "review_count": 312,
                "address": "滨河路与枫津大街交汇处月泊湾中逸广场F1",
                "region": "枫桥地区",
                "city": "苏州",
                "category": "烧烤",
                "images": ["https://p0.meituan.net/dp_ajian_cover.jpg"],
                "photos": ["https://p0.meituan.net/dp_ajian_cover.jpg"],
                "image_url": "https://p0.meituan.net/dp_ajian_cover.jpg",
                "recommended_dishes": ["招牌羊肉串", "蜜汁鸡翅"],
                "cached_from_db": True,
            }
        ]
    )

    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=session_factory,
        planner=AdaptivePlanner(scripted_model),
        critic=AdaptiveCritic(scripted_model),
        semantic_llm_caller=mock_semantic_llm,
    )

    ctx = ConversationContext(session_id="sess-huqiu-fallback-1")
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        events.append(dict(ev))

    with patch(
        "food_agent.research.adaptive.food_workflow.get_user_storage_service",
        AsyncMock(return_value=fake_storage),
    ), patch.object(
        get_session_corpus_store(), "_get_redis", AsyncMock(return_value=None)
    ), patch.object(
        get_session_corpus_store(), "_ensure_pg_pool", AsyncMock(return_value=None)
    ):
        execution = await workflow.execute(
            "苏州虎丘本地人经常吃的烧烤",
            ctx,
            progress_sink=sink,
        )

    assert any("狮山" in q for q in fake_session.xhs_search_queries)
    assert any("新区" in q for q in fake_session.xhs_search_queries)

    recs = execution.response.recommendations
    assert len(recs) == 3

    ajian = next(r for r in recs if "阿健烧烤" in r.name)
    assert ajian.rating == 4.1
    assert ajian.average_price == 58.0
    assert ajian.shop_profile["source"] == "dianping"
    assert ajian.shop_profile["status"] == "complete"

    xiaodongbei = next(r for r in recs if "小东北" in r.name)
    assert xiaodongbei.rating is None
    assert xiaodongbei.to_dict()["rating"] is None
    assert xiaodongbei.shop_profile["source"] == "note_evidence"
    assert xiaodongbei.shop_profile["status"] == "partial"

    assert len(execution.run.profiles) == 1


# ---------------------------------------------------------------------------
# Upgrade 2: Unified Agentic Context Memory + First-Class `session.corpus_search` Tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_autonomously_invokes_corpus_search_tool_from_session_memory() -> None:
    """Turn 2: Agent sees `goal.session_memory`, calls `session.corpus_search` tool, Critic stops with 0 XHS crawls."""
    session_id = "sess-agentic-reuse-001"
    store = get_session_corpus_store()

    turn1_corpus = SessionCorpusRecord(
        session_id=session_id,
        target_city="苏州",
        turn_queries=["推荐苏州本地美食"],
        notes=[{"note_id": f"n{i}", "title": f"苏州美食帖 #{i}", "comment_count": 20} for i in range(1, 5)],
        comments=[
            {"note_id": "n1", "comment_id": "c1", "likes": 45, "text": "苏式汤面去同得兴，枫镇大肉面偏清甜鲜美", "evidence_ref": "xhs:note:n1:comment:c1"},
            {"note_id": "n2", "comment_id": "c2", "likes": 62, "text": "重口味必冲狮山路的稻山村小欢喜！干锅肥肠和水煮肉片香辣过瘾巨下饭", "evidence_ref": "xhs:note:n2:comment:c2"},
            {"note_id": "n3", "comment_id": "c3", "likes": 51, "text": "想吃辣的去十全街湘膳老长沙湘菜馆，小炒黄牛肉和剁椒鱼头够辣够重口；观前街的老渝记社区牛油火锅重油重麻很过瘾", "evidence_ref": "xhs:note:n3:comment:c3"},
            {"note_id": "n4", "comment_id": "c4", "likes": 33, "text": "夜宵重口撸串去枫桥阿健烧烤，孜然辣子羊肉串味道超足", "evidence_ref": "xhs:note:n4:comment:c4"},
        ],
        candidates=[
            SemanticShopCandidate(core_brand="同得兴", inferred_category="苏式面馆", recommended_dishes=["枫镇大肉面"], evidence_quotes=["枫镇大肉面偏清甜鲜美"]).to_dict(),
            SemanticShopCandidate(core_brand="稻山村小欢喜", inferred_category="川菜", landmark_hints=["狮山路"], recommended_dishes=["干锅肥肠", "水煮肉片"], evidence_quotes=["重口味必冲狮山路的稻山村小欢喜"], evidence_comment_refs=["xhs:note:n2:comment:c2"]).to_dict(),
            SemanticShopCandidate(core_brand="湘膳老长沙湘菜馆", inferred_category="湘菜", landmark_hints=["十全街"], recommended_dishes=["小炒黄牛肉"], evidence_quotes=["够辣够重口"], evidence_comment_refs=["xhs:note:n3:comment:c3"]).to_dict(),
            SemanticShopCandidate(core_brand="阿健烧烤", inferred_category="烧烤", landmark_hints=["枫桥"], recommended_dishes=["羊肉串"], evidence_quotes=["重口撸串孜然辣子味足"], evidence_comment_refs=["xhs:note:n4:comment:c4"]).to_dict(),
        ],
        profiles={
            "稻山村小欢喜": {"provider_id": "dp_xhx", "name": "稻山村小欢喜(狮山店)", "rating": 4.6, "average_price": 68.0, "address": "狮山路88号", "category": "川菜", "recommended_dishes": ["干锅肥肠", "水煮肉片"], "source": "dianping"},
            "阿健": {"provider_id": "dp_aj", "name": "阿健烧烤(月泊湾店)", "rating": 4.1, "average_price": 58.0, "address": "枫津大街6号", "category": "烧烤", "recommended_dishes": ["羊肉串"], "source": "dianping"},
        },
    )

    fake_session = _FakeHuqiuSession()
    observed_planner_contexts: list[dict[str, Any]] = []

    class _InspectingModel:
        async def generate(self, request: Any) -> dict[str, Any]:
            user_txt = request.messages[-1].content
            ctx_json = json.loads(user_txt.split("CONTEXT=", 1)[1])
            if request.model_role == "research_planner":
                observed_planner_contexts.append(ctx_json)
                return {
                    "actions": [
                        {
                            "action_id": "reuse-corpus-1",
                            "kind": "search",
                            "capability": "session.corpus_search",
                            "arguments": {"query": "味道重口 香辣 下饭 川湘菜 烧烤 火锅"},
                        }
                    ],
                    "stop": False,
                    "reason": "复用本会话已采集的苏州美食评论筛选重口味门店",
                }
            proj = ctx_json["goal"].get("food_projection", {})
            cands = [e for e in proj.get("entities", []) if e.get("candidate")]
            assert len(cands) >= 3
            return {"stop": True, "reason": "已从会话记忆库筛出充足重口味好店"}

    async def mock_corpus_llm(sys_p: str, usr_p: str) -> str:
        return json.dumps(
            {
                "query_mode": "filter",
                "inferred_constraint_summary": "重口味香辣下饭馆子",
                "incremental_search_keyword": "苏州 重口味 川湘菜",
                "matched_shops": [
                    {"core_brand": "稻山村小欢喜", "match_score": 0.96, "inferred_category": "川菜", "recommended_dishes": ["干锅肥肠"], "comment_ids": ["C1"], "why_matches_requery": "干锅肥肠香辣下饭"},
                    {"core_brand": "湘膳老长沙湘菜馆", "match_score": 0.94, "inferred_category": "湘菜", "recommended_dishes": ["小炒黄牛肉"], "comment_ids": ["C2"], "why_matches_requery": "猛火现炒够辣够重口"},
                    {"core_brand": "老渝记社区牛油火锅", "match_score": 0.91, "inferred_category": "火锅", "recommended_dishes": ["牛油锅底"], "comment_ids": ["C2"], "why_matches_requery": "评论深处挖掘：重油重麻牛油火锅"},
                    {"core_brand": "阿健烧烤", "match_score": 0.89, "inferred_category": "烧烤", "recommended_dishes": ["羊肉串"], "comment_ids": ["C3"], "why_matches_requery": "重孜然辣子炭烤羊肉串"},
                ],
            },
            ensure_ascii=False,
        )

    with patch.object(store, "_get_redis", AsyncMock(return_value=None)), patch.object(
        store, "_ensure_pg_pool", AsyncMock(return_value=None)
    ), patch(
        "food_agent.research.adaptive.food_workflow.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ), patch(
        "food_agent.research.session_corpus.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ):
        await store.save(turn1_corpus)

        model_port = _InspectingModel()
        workflow = AdaptiveFoodResearchWorkflow(
            session_factory=lambda: fake_session,
            planner=AdaptivePlanner(model_port),
            critic=AdaptiveCritic(model_port),
            semantic_llm_caller=mock_corpus_llm,
        )
        orchestrator = XHSFoodOrchestrator(workflow=workflow)
        orchestrator.context.session_id = session_id
        orchestrator.context.target_city = "苏州"

        bus = InMemoryEventBus()
        emitter = SearchEventEmitter(session_id, bus)
        await orchestrator.search_stream("推荐味道重口一点的", emitter)

    # 1. Planner received `session_memory` digest & `session.corpus_search` + `session.shop_dossier` tools!
    p_ctx = observed_planner_contexts[0]
    assert p_ctx["goal"]["session_memory"]["available"] is True
    cap_names = {c["capability"] for c in p_ctx["state"]["tool_capabilities"]}
    assert SESSION_CORPUS_CAPABILITIES.issubset(cap_names)

    # 2. Zero external XHS `notes.search` crawls were executed!
    assert fake_session.xhs_search_queries == []

    # 3. Matched heavy-flavor shops (including `老渝记社区牛油火锅` mined from raw comment!) + cached DP ratings preserved!
    rec_names = list(orchestrator.context.last_recommendations.keys())
    assert len(rec_names) == 4
    assert any("稻山村小欢喜" in n for n in rec_names)
    assert any("老渝记社区牛油火锅" in n for n in rec_names)
    assert not any("同得兴" in n for n in rec_names)
    xhx = next(v for k, v in orchestrator.context.last_recommendations.items() if "稻山村小欢喜" in k)
    assert xhx["rating"] == 4.6
    assert xhx["averagePrice"] == 68.0


@pytest.mark.asyncio
async def test_agent_autonomously_supplements_via_round2_when_corpus_insufficient() -> None:
    """Hybrid Agentic Loop: Round 1 `session.corpus_search` yields only 1 shop -> Critic replans -> Round 2 `notes.search` supplements new shops & merges!"""
    session_id = "sess-agentic-hybrid-002"
    store = get_session_corpus_store()

    sparse_corpus = SessionCorpusRecord(
        session_id=session_id,
        target_city="苏州",
        turn_queries=["推荐苏州姑苏甜品糕团"],
        notes=[{"note_id": "n1", "title": "姑苏糕团合集", "comment_count": 10}],
        comments=[
            {"note_id": "n1", "comment_id": "c1", "text": "全是桂花糕，旁边巷子有一家川魂冒菜稍微带点辣味", "evidence_ref": "xhs:note:n1:comment:c1"},
        ],
        candidates=[
            SemanticShopCandidate(core_brand="川魂冒菜", inferred_category="冒菜", evidence_quotes=["稍微带点辣味"]).to_dict(),
        ],
    )

    fake_session = _FakeHuqiuSession()

    class _HybridSession(_FakeHuqiuSession):
        async def call(self, platform: PlatformChannel, capability: str, arguments: dict[str, Any]) -> SourceCall:
            if platform == PlatformChannel.XHS_PC and capability == "notes.search":
                self.xhs_search_queries.append(str(arguments.get("query") or ""))
                return SourceCall(
                    source="xhs_pc",
                    operation="notes.search",
                    success=True,
                    data={"items": [{"note_id": "n_xiangcai_1", "title": "苏州重口味湘菜合集"}]},
                )
            return await super().call(platform, capability, arguments)

    hybrid_session = _HybridSession()

    hybrid_model = ScriptedModelPort(
        [
            # Round 0 Planner: tries `session.corpus_search` first
            {
                "actions": [
                    {
                        "action_id": "r0-corpus",
                        "kind": "search",
                        "capability": "session.corpus_search",
                        "arguments": {"query": "重口味 湘菜 川菜"},
                    }
                ],
                "stop": False,
                "reason": "先尝试复用会话已有语料",
            },
            # Round 0 Critic: sees only 1 shop ('川魂冒菜'), requests replan!
            {
                "stop": False,
                "replan_required": True,
                "reason": "会话记忆仅找到1家川魂冒菜，数量不足，需调用 notes.search 补充检索重口馆子",
            },
            # Round 1 Planner: calls external `notes.search` to supplement fresh shops!
            {
                "actions": [
                    {
                        "action_id": "r1-live-xhs",
                        "kind": "search",
                        "capability": "notes.search",
                        "arguments": {"query": "苏州 重口味 湘菜", "include_comments": True, "max_comments": 20},
                    }
                ],
                "stop": False,
                "reason": "会话语料仅命中1家，增量补采苏州重口味湘菜笔记",
            },
            # Round 1 Critic: stops after fusing reused + newly crawled shops!
            {
                "stop": True,
                "reason": "已融合会话记忆复用门店与实时补采的重口味门店",
            },
        ]
    )

    async def mock_llm(sys_p: str, usr_p: str) -> str:
        if "候选门店档案池" in usr_p:
            return json.dumps(
                {
                    "query_mode": "filter",
                    "inferred_constraint_summary": "重口味馆子",
                    "incremental_search_keyword": "苏州 重口味 湘菜",
                    "matched_shops": [
                        {"core_brand": "川魂冒菜", "match_score": 0.78, "inferred_category": "冒菜", "recommended_dishes": ["冒菜"], "comment_ids": ["C1"], "why_matches_requery": "前序评论唯一带辣味小店"}
                    ],
                },
                ensure_ascii=False,
            )
        # Extraction on Round 2 live XHS comments
        return json.dumps(
            {
                "candidates": [
                    {"core_brand": "老湘情土菜馆", "raw_mention": "老湘情土菜馆", "district_hint": "姑苏区", "landmark_hint": "凤凰街", "inferred_category": "湘菜", "matches_user_cuisine": True, "polarity": "recommend", "recommended_dishes": ["小炒肉"], "comment_ids": ["C1"], "reason_quote": "猛火现炒超辣"},
                    {"core_brand": "蜀大侠老火锅", "raw_mention": "蜀大侠老火锅", "district_hint": "姑苏区", "landmark_hint": "观前街", "inferred_category": "火锅", "matches_user_cuisine": True, "polarity": "recommend", "recommended_dishes": ["牛油锅"], "comment_ids": ["C1"], "reason_quote": "重油麻辣"},
                ]
            },
            ensure_ascii=False,
        )

    with patch.object(store, "_get_redis", AsyncMock(return_value=None)), patch.object(
        store, "_ensure_pg_pool", AsyncMock(return_value=None)
    ), patch(
        "food_agent.research.adaptive.food_workflow.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ), patch(
        "food_agent.research.session_corpus.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ):
        await store.save(sparse_corpus)

        workflow = AdaptiveFoodResearchWorkflow(
            session_factory=lambda: hybrid_session,
            planner=AdaptivePlanner(hybrid_model),
            critic=AdaptiveCritic(hybrid_model),
            semantic_llm_caller=mock_llm,
        )
        ctx = ConversationContext(session_id=session_id, target_city="苏州")
        events: list[dict[str, Any]] = []
        execution = await workflow.execute(
            "推荐味道重口一点的",
            ctx,
            progress_sink=lambda ev: events.append(dict(ev)),
        )

    # Verify BOTH tools ran in the same unified Agent loop!
    assert execution.response.research_metadata["corpusReused"] is True
    assert execution.response.research_metadata["externalXhsCrawled"] is True
    assert len(hybrid_session.xhs_search_queries) == 1

    # Final recommendations fuse Round 1's reused shop ('川魂冒菜') + Round 2's fresh shops ('老湘情土菜馆', '蜀大侠老火锅')!
    final_names = [r.name for r in execution.response.recommendations]
    assert "川魂冒菜" in final_names
    assert "老湘情土菜馆" in final_names
    assert "蜀大侠老火锅" in final_names


def test_city_switch_marks_session_memory_unavailable_for_new_city() -> None:
    """When user switches from 苏州 to 成都, session_memory.available becomes False and city_switched=True."""
    corpus = SessionCorpusRecord(
        session_id="sess-city-switch",
        target_city="苏州",
        turn_queries=["推荐苏州本地美食"],
        candidates=[SemanticShopCandidate(core_brand="同得兴", inferred_category="面馆", evidence_quotes=["鲜甜"]).to_dict()],
    )
    ctx_same = ConversationContext(session_id="sess-city-switch", target_city="苏州")
    digest_same = build_session_memory_digest(corpus, ctx_same)
    assert digest_same["available"] is True
    assert digest_same["city_switched"] is False

    ctx_switched = ConversationContext(session_id="sess-city-switch", target_city="成都")
    digest_switched = build_session_memory_digest(corpus, ctx_switched)
    assert digest_switched["available"] is False
    assert digest_switched["city_switched"] is True
    assert digest_switched["corpus_city"] == "苏州"
    assert digest_switched["active_target_city"] == "成都"


@pytest.mark.asyncio
async def test_auto_corpus_fallback_when_planner_skips_corpus_and_live_xhs_is_empty() -> None:
    """Regression for #40/#41: When Turn 1 has session_evidence_corpus and Turn 2 Planner
    calls notes.search (returning 0 notes) without calling session.corpus_search,
    FoodAdaptationResult auto-fallback executes session.corpus_search cleanly without
    AttributeError and returns coherent recommendations + non-empty summary.
    """
    store = get_session_corpus_store()
    session_id = "sess-auto-fallback-r3"

    class _EmptyLiveXhsSession(_FakeHuqiuSession):
        async def call(
            self,
            platform: PlatformChannel,
            capability: str,
            arguments: dict[str, Any],
        ) -> SourceCall:
            if platform == PlatformChannel.XHS_PC:
                return SourceCall(source="xhs_pc", operation=capability, success=True, data={"items": []})
            return await super().call(platform, capability, arguments)

    empty_live_session = _EmptyLiveXhsSession()
    scripted_model = ScriptedModelPort(
        [
            {
                "actions": [
                    {
                        "action_id": "act-live-empty",
                        "kind": "tool",
                        "capability": "notes.search",
                        "arguments": {"query": "苏州 夜宵 重口 烧烤"},
                    }
                ],
                "stop": False,
                "reason": "Planner tried live search only",
            },
            {
                "stop": True,
                "sufficient": False,
                "replan_required": False,
                "findings": [],
                "reason": "live search returned empty",
            },
        ]
    )

    seeded_corpus = SessionCorpusRecord(
        session_id=session_id,
        target_city="苏州",
        turn_queries=["推荐苏州狮山烧烤"],
        notes=[{"id": "n_bbq_1", "title": "苏州狮山夜宵烧烤真实测评"}],
        comments=[
            {
                "note_id": "n_bbq_1",
                "comment_id": "c_bbq_1",
                "text": "姜门烧烤(何山店)烤羊肉串和烤猪蹄重口焦香，木屋烧烤(龙湖狮山天街店)烤生蚝和羊肉串夜宵绝配",
            }
        ],
        candidates=[
            SemanticShopCandidate(
                core_brand="姜门烧烤(何山店)",
                inferred_category="烧烤",
                recommended_dishes=["烤羊肉串", "烤猪蹄"],
                evidence_quotes=["烤羊肉串和烤猪蹄重口焦香"],
            ).to_dict(),
            SemanticShopCandidate(
                core_brand="木屋烧烤(龙湖狮山天街店)",
                inferred_category="烧烤",
                recommended_dishes=["烤生蚝", "羊肉串"],
                evidence_quotes=["烤生蚝和羊肉串夜宵绝配"],
            ).to_dict(),
        ],
        profiles={
            "姜门烧烤(何山店)": {
                "provider_id": "dp_jm_01",
                "name": "姜门烧烤(何山店)",
                "rating": 4.4,
                "average_price": 85,
                "address": "何山路128号",
                "category": "烧烤",
                "source": "dianping",
                "status": "complete",
            }
        },
        recommendations={
            "姜门烧烤(何山店)": {
                "name": "姜门烧烤(何山店)",
                "rating": 4.4,
                "averagePrice": 85,
                "location": "何山路128号",
                "pros": ["烤羊肉串和烤猪蹄重口焦香"],
            }
        },
    )

    with patch.object(store, "_get_redis", AsyncMock(return_value=None)), patch.object(
        store, "_ensure_pg_pool", AsyncMock(return_value=None)
    ), patch(
        "food_agent.research.adaptive.food_workflow.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ), patch(
        "food_agent.research.session_corpus.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ):
        await store.save(seeded_corpus)
        workflow = AdaptiveFoodResearchWorkflow(
            session_factory=lambda: empty_live_session,
            planner=AdaptivePlanner(scripted_model),
            critic=AdaptiveCritic(scripted_model),
        )
        ctx = ConversationContext(session_id=session_id, target_city="苏州")
        execution = await workflow.execute(
            "从上面搜到的烧烤店里挑适合夜宵重口的店对比招牌菜，注意我不吃香菜",
            ctx,
        )

    assert execution.response.status == "ok"
    assert execution.response.research_metadata["corpusReused"] is True
    rec_names = [r.name for r in execution.response.recommendations]
    assert "姜门烧烤(何山店)" in rec_names
    assert "未识别到" not in execution.response.summary


@pytest.mark.asyncio
async def test_recommendation_dict_salvage_from_session_corpus_when_candidates_empty() -> None:
    """Verify secondary salvage branch reconstructs RestaurantRecommendation from corpus dicts cleanly."""
    store = get_session_corpus_store()
    session_id = "sess-rec-salvage-r3"

    class _EmptySession(_FakeHuqiuSession):
        async def call(
            self,
            platform: PlatformChannel,
            capability: str,
            arguments: dict[str, Any],
        ) -> SourceCall:
            return SourceCall(source=platform.value, operation=capability, success=True, data={"items": []})

    scripted_model = ScriptedModelPort(
        [
            {
                "actions": [
                    {
                        "action_id": "act-live-0",
                        "kind": "tool",
                        "capability": "notes.search",
                        "arguments": {"query": "苏州 烧烤"},
                    }
                ],
                "stop": False,
                "reason": "live search",
            },
            {
                "stop": True,
                "sufficient": False,
                "replan_required": False,
                "findings": [],
                "reason": "empty",
            },
        ]
    )

    rec_only_corpus = SessionCorpusRecord(
        session_id=session_id,
        target_city="苏州",
        turn_queries=["推荐苏州烧烤"],
        notes=[{"id": "n_1", "title": "苏州烧烤"}],
        comments=[],
        candidates=[],
        recommendations={
            "阿健烧烤(月泊湾中逸广场店)": {
                "name": "阿健烧烤(月泊湾中逸广场店)",
                "rating": 4.2,
                "averagePrice": 62,
                "location": "枫津大街6号",
                "city": "苏州市",
                "pros": ["羊肉串现穿现烤"],
                "mustTry": [{"name": "招牌羊肉串", "reason": "焦香多汁"}],
                "shopProfile": {"source": "dianping", "status": "complete"},
            }
        },
    )

    with patch.object(store, "_get_redis", AsyncMock(return_value=None)), patch.object(
        store, "_ensure_pg_pool", AsyncMock(return_value=None)
    ), patch(
        "food_agent.research.adaptive.food_workflow.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ), patch(
        "food_agent.research.session_corpus.get_user_storage_service",
        AsyncMock(side_effect=RuntimeError("offline")),
    ):
        await store.save(rec_only_corpus)
        workflow = AdaptiveFoodResearchWorkflow(
            session_factory=lambda: _EmptySession(),
            planner=AdaptivePlanner(scripted_model),
            critic=AdaptiveCritic(scripted_model),
        )
        ctx = ConversationContext(session_id=session_id, target_city="苏州")
        execution = await workflow.execute("还有哪些夜宵推荐", ctx)

    assert execution.response.status == "ok"
    assert execution.response.research_metadata["corpusReused"] is True
    assert len(execution.response.recommendations) == 1
    rec = execution.response.recommendations[0]
    assert rec.name == "阿健烧烤(月泊湾中逸广场店)"
    assert rec.rating == 4.2
    assert rec.average_price == 62
    assert rec.city == "苏州"
    assert rec.must_try[0].name == "招牌羊肉串"

