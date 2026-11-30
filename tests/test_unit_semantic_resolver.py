"""Comprehensive unit & workflow tests for intelligent comment shop extraction and Dianping geo-entity resolution."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from food_agent.contracts import (
    AgentToolExecutionContext,
    PlatformChannel,
    SourceCall,
)
from food_agent.domain_packs.food.adaptive_pack import (
    FoodAdaptationResult,
    FoodAdaptivePack,
)
from food_agent.domain_packs.food.semantic_resolver import (
    SemanticShopCandidate,
    brand_similarity,
    build_dianping_search_queries,
    evaluate_cross_district,
    extract_brand_kernel,
    extract_candidates_batch_llm,
    homophone_skeleton,
    infer_suzhou_or_city_district,
    is_cuisine_compatible,
    merge_semantic_candidates,
    parse_user_intent_constraints,
    resolve_dianping_matches_batch,
    score_dianping_hit,
)
from food_agent.research.adaptive.food_workflow import (
    AdaptiveFoodResearchWorkflow,
    _apply_semantic_candidates_to_adaptation,
    _recommendations,
)
from food_agent.research.mcp import ManagedMcpToolSession
from food_agent.schemas import ConversationContext


def test_quote_noise_and_modifier_contamination_eliminated() -> None:
    """Bad Cases #1 & #3: quoted conversational snippets and modifier prefixes must never become shop names."""
    pack = FoodAdaptivePack()
    noisy_comment = (
        '“有点儿太远了”我感觉“不会”踩雷，看“图一”去“验券”就行。'
        "刷到几次双虹烧烤吃了一次真的太一般了，苏州哪家烧烤好吃？别去天价烧烤！"
        "我现在宁可骑电动车去三村的小腰大串。"
    )
    extracted = pack._extract_shops_from_text(noisy_comment)
    for bad in ("有点儿太远了", "不会", "图一", "验券", "刷到几次双虹烧烤", "天价烧烤", "苏州哪家烧烤"):
        assert bad not in extracted
    assert "小腰大串" in extracted


def test_homophone_and_regional_prefix_convergence() -> None:
    """Bad Case #4: '东北阿建烧烤' and '月泊湾阿健烧烤' converge into one canonical candidate."""
    assert homophone_skeleton(extract_brand_kernel("东北阿建烧烤")) == homophone_skeleton(
        extract_brand_kernel("阿健烧烤")
    )
    assert brand_similarity("东北阿建烧烤", "阿健烧烤(月泊湾中逸广场店)") >= 0.88

    intent = parse_user_intent_constraints("苏州虎丘本地人吃的烧烤", fallback_city="苏州")
    c1 = SemanticShopCandidate(
        core_brand="东北阿建烧烤",
        aliases=["东北阿建烧烤"],
        polarity="recommend",
        inferred_category="烧烤",
        landmark_hints=["枫桥"],
        evidence_quotes=["东北阿建烧烤不错"],
        evidence_comment_refs=["xhs:note:n1:comment:c1"],
    )
    c2 = SemanticShopCandidate(
        core_brand="阿健烧烤",
        aliases=["月泊湾阿健烧烤"],
        polarity="recommend",
        inferred_category="东北烧烤",
        district_hints=["虎丘区"],
        landmark_hints=["月泊湾"],
        recommended_dishes=["烤油边", "实蛋"],
        evidence_quotes=["月泊湾阿健烧烤老去吃"],
        evidence_comment_refs=["xhs:note:n2:comment:c9"],
    )
    merged = merge_semantic_candidates([c1, c2], intent=intent)
    assert len(merged) == 1
    only = merged[0]
    assert "枫桥" in only.landmark_hints and "月泊湾" in only.landmark_hints
    assert len(only.evidence_comment_refs) == 2


@pytest.mark.asyncio
async def test_ten_shop_mixed_cuisine_comment_extracts_only_target_cuisine_and_splits_polarity() -> None:
    """User Case #1 + Bad Cases #2 & #3: 10-shop mixed list keeps ONLY BBQ shops and separates negative reviews."""
    intent = parse_user_intent_constraints("苏州本地人经常吃的烧烤", fallback_city="苏州")
    assert intent.target_cuisine == "烧烤"

    async def fake_llm(system_prompt: str, user_prompt: str) -> Any:
        assert "烧烤" in user_prompt
        return {
            "candidates": [
                {
                    "core_brand": "邢占队东北烧烤",
                    "raw_mention": "庄先湾邢占队东北烧烤",
                    "polarity": "recommend",
                    "inferred_category": "东北烧烤",
                    "matches_user_cuisine": True,
                    "district_hint": "姑苏区",
                    "landmark_hint": "庄先湾",
                    "recommended_dishes": ["烤羊肉串"],
                    "comment_ids": ["C1"],
                    "reason_quote": "庄先湾邢占队东北烧烤本地人夜宵常去",
                },
                {
                    "core_brand": "老兵炸串",
                    "raw_mention": "老兵炸串",
                    "polarity": "recommend",
                    "inferred_category": "炸串烧烤",
                    "matches_user_cuisine": True,
                    "district_hint": "姑苏区",
                    "landmark_hint": "莫邪路",
                    "recommended_dishes": ["炸鸡架"],
                    "comment_ids": ["C1"],
                    "reason_quote": "莫邪路老兵炸串从小吃到大",
                },
                # Even if LLM forgets matches_user_cuisine=False on a 鲁菜 shop, post-filter rejects it!
                {
                    "core_brand": "季军饭店",
                    "raw_mention": "季军饭店",
                    "polarity": "recommend",
                    "inferred_category": "鲁菜本帮菜",
                    "matches_user_cuisine": True,
                    "district_hint": "姑苏区",
                    "landmark_hint": "",
                    "recommended_dishes": ["红烧肉"],
                    "comment_ids": ["C1"],
                    "reason_quote": "季军饭店聚餐",
                },
                {
                    "core_brand": "双虹烧烤",
                    "raw_mention": "双虹烧烤",
                    "polarity": "avoid",
                    "inferred_category": "烧烤",
                    "matches_user_cuisine": True,
                    "district_hint": "",
                    "landmark_hint": "",
                    "recommended_dishes": [],
                    "comment_ids": ["C2"],
                    "reason_quote": "吃了一次双虹烧烤真的太一般了",
                },
                {
                    "core_brand": "小腰大串",
                    "raw_mention": "三村的小腰大串",
                    "polarity": "recommend",
                    "inferred_category": "烧烤烤串",
                    "matches_user_cuisine": True,
                    "district_hint": "姑苏区",
                    "landmark_hint": "三元三村",
                    "recommended_dishes": ["烤小腰", "大串"],
                    "comment_ids": ["C2"],
                    "reason_quote": "现在宁可骑电动车去三村的小腰大串",
                },
            ]
        }

    comments = [
        {
            "note_id": "n1",
            "comment_id": "c1",
            "text": (
                "苏州夜宵十家店私藏：1.庄先湾邢占队东北烧烤 2.季军饭店(鲁菜) 3.盘溪砂锅馄饨 "
                "4.莫邪路老兵炸串 5.苏杭时代面馆 6.哑巴生煎 7.笃笃笃糖粥 8.同得兴奥灶面 9.松鹤楼 10.鑫震源生煎"
            ),
            "evidence_ref": "xhs:note:n1:comment:c1",
        },
        {
            "note_id": "n1",
            "comment_id": "c2",
            "text": "刷到几次双虹烧烤吃了一次真的太一般了，现在宁可骑电动车去三村的小腰大串",
            "evidence_ref": "xhs:note:n1:comment:c2",
        },
    ]

    extracted = await extract_candidates_batch_llm(comments, intent=intent, llm_caller=fake_llm)
    by_name = {c.core_brand: c for c in extracted}

    assert "季军饭店" not in by_name
    assert not is_cuisine_compatible(intent, "鲁菜")
    assert not is_cuisine_compatible(intent, "苏式面馆")
    assert is_cuisine_compatible(intent, "烧烤烤串")

    assert "邢占队东北烧烤" in by_name
    assert "庄先湾" in by_name["邢占队东北烧烤"].landmark_hints
    assert "老兵炸串" in by_name
    assert "小腰大串" in by_name
    assert by_name["小腰大串"].polarity == "recommend"
    assert "三元三村" in by_name["小腰大串"].landmark_hints

    assert "双虹烧烤" in by_name
    assert by_name["双虹烧烤"].polarity == "avoid"


@pytest.mark.asyncio
async def test_dianping_geo_semantic_matching_huqiu_laowang_and_suzhou_gazetteer() -> None:
    """User Case #2: '虎丘区老王饭店' must match Dianping '老王饭店家常菜' at '虎丘区xx', NOT out-of-district '老王饭店'."""
    assert infer_suzhou_or_city_district("苏州市高新区狮山路88号") == "虎丘区"
    assert infer_suzhou_or_city_district("枫桥街道月泊湾商业广场") == "虎丘区"
    assert extract_brand_kernel("老王饭店家常菜") == extract_brand_kernel("老王饭店") == "老王"

    intent = parse_user_intent_constraints("苏州虎丘区本地家常菜馆", fallback_city="苏州")
    assert intent.target_district == "虎丘区"

    cand = SemanticShopCandidate(
        core_brand="老王饭店",
        aliases=["虎丘区老王饭店"],
        polarity="recommend",
        inferred_category="家常菜",
        district_hints=["虎丘区"],
        landmark_hints=["邓尉路"],
        evidence_quotes=["虎丘区老王饭店干锅肥肠一绝"],
        evidence_comment_refs=["xhs:note:n9:comment:c3"],
    )

    queries = build_dianping_search_queries(cand, intent)
    assert queries[0] in {"老王饭店 邓尉路", "老王饭店 虎丘"}
    assert "老王饭店" in queries

    dp_hits = [
        {
            "provider_id": "dp_kunshan_wrong",
            "shop_id": "dp_kunshan_wrong",
            "name": "老王饭店",
            "address": "昆山市花桥镇光明路55号",
            "region": "花桥",
            "category": "江浙菜",
            "rating": 4.7,
        },
        {
            "provider_id": "dp_huqiu_right",
            "shop_id": "dp_huqiu_right",
            "name": "老王饭店家常菜",
            "address": "虎丘区邓尉路108号",
            "region": "狮山/高新区",
            "category": "家常菜",
            "rating": 4.4,
        },
    ]

    s_wrong, *_ = score_dianping_hit(cand, dp_hits[0], intent)
    s_right, *_ = score_dianping_hit(cand, dp_hits[1], intent)
    assert s_right > s_wrong
    assert s_right >= 0.72

    decisions = await resolve_dianping_matches_batch(
        [cand],
        {"老王饭店": dp_hits},
        intent=intent,
        llm_caller=None,
    )
    dec = decisions["老王饭店"]
    assert dec.matched_shop_id == "dp_huqiu_right"
    assert dec.matched_shop_name == "老王饭店家常菜"
    assert dec.resolved_district == "虎丘区"
    assert dec.is_cross_district is False


def test_cross_district_shops_retained_demoted_and_explicitly_labeled() -> None:
    """User Confirmed Policy #1: cross-district shops are retained, ranked behind in-district shops, and labeled '位于相城区（非虎丘）'."""
    intent = parse_user_intent_constraints("苏州虎丘本地人吃的烧烤", fallback_city="苏州")
    assert intent.target_district == "虎丘区"

    dist, is_cross, label = evaluate_cross_district(intent, "苏州市相城区阳澄湖中路88号", "陆慕")
    assert dist == "相城区"
    assert is_cross is True
    assert label == "位于相城区（非虎丘）"

    base_adaptation = FoodAdaptivePack().adapt(())
    sem_candidates = merge_semantic_candidates(
        [
            SemanticShopCandidate(
                core_brand="水浒烤肉",
                aliases=["相城水浒烤肉"],
                polarity="recommend",
                inferred_category="烤肉烧烤",
                district_hints=["相城区"],
                evidence_quotes=["水浒烤肉五花肉很绝", "相城水浒烤肉吃了好多年", "肉质扎实"],
                evidence_comment_refs=[
                    "xhs:note:n1:comment:c1",
                    "xhs:note:n1:comment:c2",
                    "xhs:note:n1:comment:c3",
                ],
            ),
            SemanticShopCandidate(
                core_brand="阿健烧烤",
                aliases=["月泊湾阿健烧烤"],
                polarity="recommend",
                inferred_category="东北烧烤",
                district_hints=["虎丘区"],
                landmark_hints=["月泊湾"],
                evidence_quotes=["月泊湾阿健烧烤就在家楼下经常吃"],
                evidence_comment_refs=["xhs:note:n2:comment:c1"],
            ),
            SemanticShopCandidate(
                core_brand="双虹烧烤",
                aliases=["双虹烧烤"],
                polarity="avoid",
                inferred_category="烧烤",
                negative_quotes=["双虹烧烤真的太一般了"],
                evidence_comment_refs=["xhs:note:n3:comment:c1"],
            ),
        ],
        intent=intent,
    )

    adapted = _apply_semantic_candidates_to_adaptation(base_adaptation, sem_candidates, intent=intent)
    adapted = replace(
        adapted,
        profiles=(
            {
                "provider_id": "dp_shuihu",
                "entity_id": "shop:水浒烤肉",
                "name": "水浒烤肉(阳澄湖中路店)",
                "rating": 4.9,
                "average_price": 95,
                "address": "苏州市相城区阳澄湖中路88号",
                "region": "陆慕",
                "category": "烧烤",
                "recommended_dishes": ["秘制五花肉"],
                "images": ["https://qcloud.dpfile.com/pc/shuihu.jpg"],
                "status": "complete",
            },
            {
                "provider_id": "dp_ajian",
                "entity_id": "shop:阿健烧烤",
                "name": "阿健烧烤(月泊湾中逸广场店)",
                "rating": 4.4,
                "average_price": 76,
                "address": "苏州市高新区枫桥街道月泊湾广场1幢",
                "region": "枫桥",
                "category": "烧烤",
                "recommended_dishes": ["烤油边"],
                "images": ["https://qcloud.dpfile.com/pc/ajian.jpg"],
                "status": "complete",
            },
        ),
    )

    recs = _recommendations(adapted, intent=intent)
    rec_names = [r.name for r in recs]

    # 1. Negative shop excluded from recommendations and recorded in controversies
    assert all("双虹" not in n for n in rec_names)
    assert any("双虹" in str(c.get("entity_id")) for c in adapted.controversies)

    # 2. In-district Huqiu shop ranks FIRST despite lower rating & fewer comments; Xiangcheng shop demoted behind it
    assert len(recs) == 2
    assert "阿健烧烤" in recs[0].name
    assert "水浒烤肉" in recs[1].name

    # 3. Cross-district shop carries explicit '位于相城区（非虎丘）' label across location, cons, tags, and evidence_summary
    cross_rec = recs[1]
    assert "位于相城区（非虎丘）" in (cross_rec.location or "")
    assert "位于相城区（非虎丘）" in cross_rec.cons
    assert "位于相城区（非虎丘）" in (cross_rec.shop_profile or {}).get("tags", [])
    assert cross_rec.evidence_summary.get("crossDistrictLabel") == "位于相城区（非虎丘）"


@pytest.mark.asyncio
async def test_realtime_batch_streaming_emits_purified_candidates_per_comment_batch() -> None:
    """User Confirmed Policy #2: Step 3 streams purified candidates per comment batch in real time."""
    events: list[dict[str, Any]] = []

    class _BatchSession(ManagedMcpToolSession):
        def __init__(self) -> None:
            super().__init__(None, None)

        async def open(self, context: AgentToolExecutionContext) -> None:
            self._context = context
            self._closed = False

        async def call(
            self,
            platform: PlatformChannel,
            capability: str,
            arguments: dict[str, Any],
        ) -> SourceCall:
            if capability == "comments.search":
                nid = str(arguments.get("note_id") or "n1")
                return SourceCall(
                    source="xhs",
                    operation=capability,
                    success=True,
                    data={
                        "comments": [
                            {
                                "id": f"{nid}_c1",
                                "note_id": nid,
                                "content": "“有点儿太远了”，虎丘区阿健烧烤的烤油边绝了！"
                                if nid == "n1"
                                else "相城的水浒烤肉串很香",
                            }
                        ]
                    },
                    raw_payload={},
                    metadata={"completeness": "complete"},
                )
            return SourceCall(
                source="dianping",
                operation=capability,
                success=True,
                data={
                    "items": [
                        {
                            "provider_id": "dp_ajian",
                            "shop_id": "dp_ajian",
                            "name": "阿健烧烤(月泊湾店)",
                            "address": "高新区枫桥街道月泊湾广场",
                            "region": "枫桥",
                            "category": "烧烤",
                            "rating": 4.5,
                            "average_price": 78,
                        }
                    ]
                },
                raw_payload={},
                metadata={"completeness": "complete"},
            )

    class _TwoNotePlanner:
        def __init__(self) -> None:
            self.step = 0

        async def plan(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
            self.step += 1
            if self.step == 1:
                return {
                    "actions": [
                        {"id": "c1", "kind": "search", "capability": "comments.search", "inputs": {"note_id": "n1"}},
                        {"id": "c2", "kind": "search", "capability": "comments.search", "inputs": {"note_id": "n2"}},
                    ]
                }
            return {"stop": True, "reason": "done"}

    class _StopCritic:
        async def critique(self, goal: Any, **_: Any) -> dict[str, Any]:
            return {"stop": True, "reason": "sufficient evidence"}

    async def fake_batch_llm(system_prompt: str, user_prompt: str) -> Any:
        if "阿健烧烤" in user_prompt:
            return {
                "candidates": [
                    {
                        "core_brand": "阿健烧烤",
                        "raw_mention": "虎丘区阿健烧烤",
                        "polarity": "recommend",
                        "inferred_category": "烧烤",
                        "matches_user_cuisine": True,
                        "district_hint": "虎丘区",
                        "landmark_hint": "月泊湾",
                        "recommended_dishes": ["烤油边"],
                        "comment_ids": ["C1"],
                        "reason_quote": "虎丘区阿健烧烤的烤油边绝了",
                    },
                    {
                        "core_brand": "水浒烤肉",
                        "raw_mention": "相城的水浒烤肉",
                        "polarity": "recommend",
                        "inferred_category": "烧烤烤串",
                        "matches_user_cuisine": True,
                        "district_hint": "相城区",
                        "landmark_hint": "",
                        "recommended_dishes": ["五花肉串"],
                        "comment_ids": ["C2"],
                        "reason_quote": "相城的水浒烤肉串很香",
                    },
                ]
            }
        return {"candidates": []}

    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=_BatchSession,
        planner=_TwoNotePlanner(),
        critic=_StopCritic(),
        capabilities=frozenset({"comments.search", "places.search"}),
        semantic_llm_caller=fake_batch_llm,
    )
    execution = await workflow.execute(
        "苏州虎丘本地人吃的烧烤",
        ConversationContext(last_intent={"city": "苏州", "district": "虎丘区", "food_type": "烧烤"}),
        tool_context=AgentToolExecutionContext(
            tenant_ref="tenant-1",
            platforms=(PlatformChannel.XHS_PC, PlatformChannel.DIANPING),
            session_id="sess-stream-1",
            turn_id="turn-1",
        ),
        progress_sink=lambda ev: events.append(dict(ev)),
    )

    step3_events = [
        e for e in events if e.get("kind") == "tool_item" and e.get("step") == "step3" and e.get("item_type") == "candidate_found"
    ]
    assert len(step3_events) >= 2
    streamed_titles = [str(e.get("title") or "") for e in step3_events]
    assert any("阿健烧烤" in t for t in streamed_titles)
    assert any("水浒烤肉" in t and "位于相城区（非虎丘）" in t for t in streamed_titles)
    assert all("有点儿太远了" not in t for t in streamed_titles)

    recs = execution.response.recommendations
    assert len(recs) >= 2
    assert "阿健烧烤" in recs[0].name
    assert "水浒烤肉" in recs[1].name
    assert "位于相城区（非虎丘）" in (recs[1].location or "")


@pytest.mark.asyncio
async def test_whitelist_free_huzhou_memory_intent_and_xiaoqiao_matching() -> None:
    """Verify whitelist-free city resolution (e.g. 湖州/嘉兴/景德镇), memory inheritance, and 小乔面馆 / 小张烧麦 matching."""
    from food_agent.domain_packs.food.semantic_resolver import resolve_turn_intent_with_memory
    from food_agent.personalization.runtime_service import extract_explicit_facts

    # 1. Whitelist-free explicit query extraction
    assert parse_user_intent_constraints("找一下湖州本地人吃的美食店铺").target_city == "湖州"
    assert parse_user_intent_constraints("嘉兴有什么好吃的烧卖").target_city == "嘉兴"
    assert parse_user_intent_constraints("去景德镇必吃的美食").target_city == "景德镇"

    # 2. Long-term memory home_location works for any non-tier-1 city without whitelist
    facts = dict(extract_explicit_facts("我现在在湖州长兴县工作"))
    assert facts["profile:home_location"]["city"] == "湖州"

    # 3. Session memory & long-term memory inheritance + city-switch detection
    t2_intent, switched = await resolve_turn_intent_with_memory(
        "那有没有偏辣一点的面馆？",
        session_city="湖州",
        session_district="长兴县",
        home_city="上海",
    )
    assert t2_intent.target_city == "湖州"
    assert t2_intent.target_district == "长兴县"
    assert switched is False

    t3_intent, switched_3 = await resolve_turn_intent_with_memory(
        "帮我找一下嘉兴本地人吃的美食",
        session_city="湖州",
    )
    assert t3_intent.target_city == "嘉兴"
    assert switched_3 is True

    # 4. Huzhou 小乔面馆 (single exact hit with street region '明珠路') & 小张烧麦 <-> 小张烧卖 homophone match
    intent_hz = parse_user_intent_constraints("找一下湖州本地人吃的美食店铺")
    c_xiaoqiao = SemanticShopCandidate(core_brand="小乔面馆", district_hints=["长兴县"], inferred_category="面馆")
    c_xiaozhang = SemanticShopCandidate(core_brand="小张烧麦", district_hints=["长兴县"], inferred_category="烧麦/小吃")

    async def strict_never_reject_llm(_sys: str, _usr: str) -> str:
        # Even with an LLM caller present, unambiguous single exact hit ('小乔面馆' -> 1.0) links directly!
        return '{"matches": [{"candidate_brand": "小张烧麦", "matched_shop_id": "dp_xz_1", "confidence": 0.95, "reason": "同城同音字号吻合"}]}'

    decisions = await resolve_dianping_matches_batch(
        [c_xiaoqiao, c_xiaozhang],
        {
            "小乔面馆": [
                {
                    "shop_id": "H8FifzeTlpe2MU3c",
                    "name": "小乔面馆(金宇花园南区店)",
                    "region": "明珠路",
                    "category": "快餐简餐",
                    "rating": 3.5,
                    "average_price": 15,
                }
            ],
            "小张烧麦": [
                {
                    "shop_id": "dp_xz_1",
                    "name": "小张烧卖(金莲桥店)",
                    "region": "明珠路",
                    "category": "快餐简餐",
                    "rating": 4.0,
                }
            ],
        },
        intent=intent_hz,
        llm_caller=strict_never_reject_llm,
    )
    assert decisions["小乔面馆"].matched_shop_id == "H8FifzeTlpe2MU3c"
    assert decisions["小张烧麦"].matched_shop_id == "dp_xz_1"

