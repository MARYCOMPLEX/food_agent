"""Focused production-boundary tests for the adaptive Food workflow."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from food_agent.contracts import (
    AgentToolExecutionContext,
    ObservationKind,
    PlatformChannel,
    SourceCall,
)
from food_agent.domain_packs.food.adaptive_pack import ObservationEnvelope
from food_agent.research.adaptive.food_workflow import (
    AdaptiveFoodResearchWorkflow,
    ManagedMcpToolPort,
    _items_from_data,
)
from food_agent.research.mcp import ManagedMcpToolSession
from food_agent.schemas import ConversationContext


class _FakeSession(ManagedMcpToolSession):
    def __init__(self, *, include_shop: bool = True) -> None:
        super().__init__(None, None)
        self.calls: list[tuple[PlatformChannel, str, dict[str, Any]]] = []
        self.closed = False
        self.include_shop = include_shop

    async def open(self, context: AgentToolExecutionContext) -> None:
        self._context = context
        self._closed = False

    async def call(
        self,
        platform: PlatformChannel,
        capability: str,
        arguments: dict[str, Any],
    ) -> SourceCall:
        self.calls.append((platform, capability, dict(arguments)))
        comment = {
            "id": "comment-1",
            "note_id": "note-1",
            "content": "老店毛肚很香",
            "mentioned_dishes": ["毛肚"],
            "sentiment": "positive",
        }
        if self.include_shop:
            comment["mentioned_shops"] = ["老店"]
        return SourceCall(
            source="xhs",
            operation=capability,
            success=True,
            data={
                "comments": [comment]
            },
            raw_payload={"provider": "untouched", "nested": {"value": 1}},
            metadata={"payload_ref": "payload://comment-1", "completeness": "complete"},
        )

    async def close(self) -> None:
        self.closed = True
        await super().close()


class _Planner:
    async def plan(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
        if state is not None and getattr(state, "observations", ()):
            return {"stop": True, "reason": "evidence collected"}
        return {
            "actions": [
                {
                    "id": "search-comments",
                    "kind": "search",
                    "capability": "comments.search",
                    "inputs": {"query": "成都 毛肚", "limit": 20},
                }
            ]
        }


class _Critic:
    async def critique(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
        return {"stop": True, "reason": "test critic stop"}


class _EvidenceCritic:
    async def critique(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
        return {
            "stop": True,
            "reason": "评论证据支持老店，但结构化资料仍需补充",
            "findings": [
                {
                    "statement": "评论中反复出现毛肚正向反馈",
                    "evidence_refs": ["xhs:note:note-1:comment:comment-1"],
                }
            ],
            "evidence_refs": ["xhs:note:note-1:comment:comment-1"],
        }


class _BareStopCritic:
    async def critique(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
        return {"stop": True}


class _ShopFindingCritic:
    async def critique(self, goal: Any, *, state: Any = None, **_: Any) -> dict[str, Any]:
        return {
            "stop": True,
            "reason": "结构化评论证据支持探针老店",
            "findings": [
                {
                    "shop": "探针老店",
                    "claim": "评论证据支持毛肚",
                    "evidence_refs": ["xhs:note:note-1:comment:comment-1"],
                }
            ],
            "evidence_refs": ["xhs:note:note-1:comment:comment-1"],
        }


class _CaptureObservationPort:
    def __init__(self, *, fail: bool = False) -> None:
        self.records = []
        self.fail = fail

    def observe(self, record: Any) -> bool:
        if self.fail:
            raise RuntimeError("exporter unavailable")
        self.records.append(record)
        return True

    async def flush(self, deadline_seconds: float | None = None) -> str:
        del deadline_seconds
        return "ok"

    def health(self) -> dict[str, str]:
        return {"status": "ready"}


@pytest.mark.asyncio
async def test_managed_mcp_tool_port_routes_semantic_action_to_platform() -> None:
    session = _FakeSession()
    await session.open(
        AgentToolExecutionContext(
            tenant_ref="test",
            platforms=(PlatformChannel.XHS_PC, PlatformChannel.DIANPING),
        )
    )
    port = ManagedMcpToolPort(session)

    result = await port.call("comments.search", {"query": "成都 毛肚"})

    assert result.success is True
    assert session.calls == [(PlatformChannel.XHS_PC, "comments.search", {"query": "成都 毛肚"})]
    assert result.raw_payload == {"provider": "untouched", "nested": {"value": 1}}


@pytest.mark.asyncio
async def test_adaptive_food_workflow_keeps_raw_source_call_and_food_projection() -> None:
    session = _FakeSession()
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: session,
        planner=_Planner(),
        critic=_Critic(),
        capabilities={"comments.search"},
        max_rounds=2,
    )
    context = ConversationContext()

    execution = await workflow.execute("成都毛肚", context)

    assert session.closed is True
    # A comment-only run is intentionally partial: the Food pack reports the
    # missing secondary shop profile instead of pretending structured data was
    # collected.  Comment evidence and the candidate still remain usable.
    assert execution.run.outcome.value == "partial"
    assert execution.adaptation is not None
    assert execution.adaptation.comments[0]["content"] == "老店毛肚很香"
    raw_call = execution.run.raw_payload["raw_observations"][0]
    assert raw_call.raw_payload["provider"] == "untouched"
    assert execution.response.recommendations[0].name == "老店"
    assert execution.response.research_metadata["strategy"] == "adaptive_investigation/v1"


@pytest.mark.asyncio
async def test_final_summary_is_evidence_aware_and_keeps_audit_refs() -> None:
    session = _FakeSession()
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: session,
        planner=_Planner(),
        critic=_EvidenceCritic(),
        capabilities={"comments.search"},
        max_rounds=2,
    )

    execution = await workflow.execute("成都毛肚", ConversationContext())

    assert "终局结论：评论证据支持老店，但结构化资料仍需补充" in execution.response.summary
    assert "关键发现：评论中反复出现毛肚正向反馈" in execution.response.summary
    assert "依据证据：2 条" in execution.response.summary
    synthesis = execution.response.research_metadata["evidenceSynthesis"]
    assert synthesis["schemaVersion"] == "evidence-synthesis/v1"
    assert synthesis["terminationReason"] == "evidence_sufficient"
    assert synthesis["critiqueDecision"] == "terminate"
    assert synthesis["critiqueConclusion"] == "评论证据支持老店，但结构化资料仍需补充"
    assert synthesis["evidenceRefs"] == [
        "payload://comment-1",
        "xhs:note:note-1:comment:comment-1",
    ]
    assert synthesis["findingRecords"][0]["evidenceRefs"] == [
        "xhs:note:note-1:comment:comment-1"
    ]
    assert synthesis["findings"][0]["statement"] == "评论中反复出现毛肚正向反馈"
    raw_call = execution.run.raw_payload["raw_observations"][0]
    assert raw_call.raw_payload["provider"] == "untouched"


@pytest.mark.asyncio
async def test_final_summary_falls_back_to_deterministic_counts_when_critic_is_generic() -> None:
    session = _FakeSession()
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: session,
        planner=_Planner(),
        critic=_BareStopCritic(),
        capabilities={"comments.search"},
        max_rounds=2,
    )

    execution = await workflow.execute("成都毛肚", ConversationContext())

    assert execution.response.summary.startswith(
        "已从评论证据识别 1 家候选店铺，补充 0 份结构化店铺资料（partial）"
    )
    assert "终局结论：" not in execution.response.summary
    # A bare stop has no evidence-sufficiency semantics; the runtime keeps it
    # distinguishable from an explicit "enough evidence" conclusion.
    assert execution.response.research_metadata["evidenceSynthesis"]["terminationReason"] == (
        "no_progress"
    )


@pytest.mark.asyncio
async def test_structured_critic_finding_restores_candidate_without_shop_mentions() -> None:
    session = _FakeSession(include_shop=False)
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: session,
        planner=_Planner(),
        critic=_ShopFindingCritic(),
        capabilities={"comments.search"},
        max_rounds=2,
    )

    execution = await workflow.execute("成都毛肚", ConversationContext())

    assert [item.name for item in execution.response.recommendations] == ["探针老店"]
    assert execution.adaptation is not None
    entity = next(item for item in execution.adaptation.entities if item["name"] == "探针老店")
    assert entity["source"] == "model_critic"
    assert entity["evidence_refs"] == ["xhs:note:note-1:comment:comment-1"]
    assert execution.adaptation.comments[0]["content"] == "老店毛肚很香"
    raw_call = execution.run.raw_payload["raw_observations"][0]
    assert raw_call.raw_payload["provider"] == "untouched"
    assert execution.response.research_metadata["evidenceSynthesis"]["findings"][0]["shop"] == (
        "探针老店"
    )


@pytest.mark.asyncio
async def test_adaptive_lifecycle_observations_are_bounded_and_redacted() -> None:
    port = _CaptureObservationPort()
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: _FakeSession(),
        planner=_Planner(),
        critic=_Critic(),
        capabilities={"comments.search"},
        observation_port=port,
    )

    execution = await workflow.execute("成都毛肚", ConversationContext())

    assert execution.run.outcome.value == "partial"
    kinds = {record.kind for record in port.records}
    assert ObservationKind.AGENT_RUN in kinds
    assert ObservationKind.MODEL_CALL in kinds
    assert ObservationKind.MCP_TOOL_CALL in kinds
    assert ObservationKind.EVIDENCE_TRANSFORM in kinds
    serialized = [record.model_dump(mode="json") for record in port.records]
    assert all("raw" not in str(item).casefold() for item in serialized)
    assert all("老店毛肚很香" not in str(item) for item in serialized)
    assert all("content" not in record.attributes for record in port.records)
    assert all("query" not in record.attributes for record in port.records)


@pytest.mark.asyncio
async def test_observation_export_failure_does_not_change_food_result() -> None:
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: _FakeSession(),
        planner=_Planner(),
        critic=_Critic(),
        capabilities={"comments.search"},
        observation_port=_CaptureObservationPort(fail=True),
    )

    execution = await workflow.execute("成都毛肚", ConversationContext())

    assert execution.run.outcome.value == "partial"
    assert execution.adaptation is not None
    assert execution.adaptation.comments[0]["content"] == "老店毛肚很香"


def test_mcp_snapshot_projection_preserves_capability_metadata() -> None:
    session = _FakeSession()
    definition = SimpleNamespace(
        name="xhs_pc__comments_search",
        description="Search public comments",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        output_schema={
            "type": "object",
            "properties": {"comments": {"type": "array"}},
        },
        side_effect="read_only",
        timeout_ms=1_250,
        cost_units=2.5,
        produces_evidence=True,
        supports_pagination=True,
        metadata={"provider_schema": "comments/v2"},
        model_dump=lambda **_: {"opaque": "definition"},
    )
    projection = SimpleNamespace(
        public_name="xhs_pc__comments_search",
        capability="comments.search",
        capability_version="2.1.0",
        platform=PlatformChannel.XHS_PC,
        side_effect="read_only",
    )
    session._snapshot = SimpleNamespace(tools=(definition,), projection=(projection,))
    workflow = AdaptiveFoodResearchWorkflow(
        session_factory=lambda: session,
        planner=_Planner(),
        critic=_Critic(),
    )

    capabilities = workflow._effective_tool_capabilities(
        session,
        frozenset({"comments.search"}),
    )

    assert len(capabilities) == 1
    capability = capabilities[0]
    assert capability.side_effect.value == "read_only"
    assert capability.cost_units == 2.5
    assert capability.produces_evidence is True
    assert capability.supports_pagination is True
    assert capability.timeout_ms == 1_250
    assert capability.version == "2.1.0"
    assert capability.input_schema["required"] == ["query"]
    assert capability.output_schema["properties"]["comments"]["type"] == "array"
    assert capability.metadata["provider_schema"] == "comments/v2"
    assert capability.raw_payload == {"opaque": "definition"}


def test_food_observation_contract_accepts_source_call_projection_shape() -> None:
    envelope = ObservationEnvelope(
        source="xhs",
        operation="comments.search",
        items=({"id": "comment-1", "content": "保留"},),
        raw_payload={"raw": True},
        completeness="complete",
    )

    assert envelope.items[0]["content"] == "保留"
    assert envelope.raw_payload == {"raw": True}


@pytest.mark.parametrize(
    ("operation", "payload", "expected_id"),
    (
        (
            "notes.search",
            {"search_items": [{"id": "note-1", "model_type": "note"}]},
            "note-1",
        ),
        (
            "notes.detail",
            {"detail": {"data": {"items": [{"id": "note-2", "model_type": "note"}]}}},
            "note-2",
        ),
        (
            "comments.search",
            {"comments": {"items": [{"id": "comment-1", "content": "好吃"}]}},
            "comment-1",
        ),
        (
            "places.search",
            {"items": [{"shop_id": "shop-1", "name": "老店"}]},
            "shop-1",
        ),
        (
            "places.detail",
            {"shop": {"shop_id": "shop-2", "name": "另一家"}},
            "shop-2",
        ),
        (
            "reviews.search",
            {"reviews": {"items": [{"review_id": "review-1", "content": "值得"}]}},
            "review-1",
        ),
    ),
)
def test_items_from_data_unwraps_probe_provider_collections(
    operation: str,
    payload: dict[str, Any],
    expected_id: str,
) -> None:
    wrapped = {"content": [{"type": "json", "json": payload}], "isError": False}

    items = _items_from_data(wrapped, operation=operation)

    assert len(items) == 1
    item = items[0]
    assert isinstance(item, dict)
    assert expected_id in {item.get("id"), item.get("shop_id"), item.get("review_id")}


def test_observation_envelope_preserves_mcp_payload_and_nested_dianping_pagination() -> None:
    provider = {
        "shop": {"shop_id": "shop-1", "name": "老店"},
        "items": [{"review_id": "review-1", "content": "值得"}],
        "pagination": {
            "start_index": 0,
            "next_start_index": 5,
            "has_next": True,
            "page_size": 5,
        },
        "completeness": {
            "status": "partial",
            "complete": False,
            "continuation": {"next_offset": 5},
        },
        "unknown_provider_field": {"kept": True},
    }
    raw_mcp = {"content": [{"type": "json", "json": provider}], "isError": False}

    envelope = ObservationEnvelope(
        source="dianping",
        operation="reviews.search",
        data=raw_mcp,
    )

    assert envelope.items[0]["review_id"] == "review-1"
    assert envelope.cursor == "0"
    assert envelope.next_cursor == "5"
    assert envelope.has_more is True
    assert envelope.completeness == "partial"
    assert envelope.raw_payload == raw_mcp
    assert envelope.metadata["pagination"]["next_start_index"] == 5
    assert envelope.metadata["completeness_manifest"]["status"] == "partial"
    assert envelope.data["unknown_provider_field"] == {"kept": True}


def test_recommendations_hydrate_candidate_from_dianping_search_entity() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack, FoodEntityType, FoodAdaptationResult
    from food_agent.research.adaptive.food_workflow import _recommendations

    adaptation = FoodAdaptationResult(
        entities=(
            {
                "entity_id": "shop:双合园",
                "entity_type": FoodEntityType.SHOP.value,
                "name": "双合园",
                "candidate": True,
                "dishes": ["水饺"],
                "evidence_refs": ["ref-1"],
            },
            {
                "entity_id": "shop:双合园·海鲜水饺·青岛菜(栈桥店)",
                "entity_type": FoodEntityType.SHOP.value,
                "name": "双合园·海鲜水饺·青岛菜(栈桥店)",
                "candidate": False,
                "structured_fields": {
                    "rating": 4.5,
                    "average_price": 85,
                    "address": "市南区太平路33号",
                    "category": "海鲜水饺",
                    "recommended_dishes": ["大虾烧白菜", "海胆水饺"],
                    "shop_id": "dp-shuangheyuan",
                },
                "evidence_refs": ["dp-ref-1"],
            },
        ),
    )

    recs = _recommendations(adaptation)
    assert len(recs) >= 1
    target = next(r for r in recs if "双合园" in r.name)
    assert target.location == "市南区太平路33号"
    assert target.score == 4.5
    assert target.rating == 4.5
    assert target.average_price == 85
    assert target.shop_profile is not None
    assert target.shop_profile["rating"] == 4.5
    assert target.shop_profile["average_price"] == 85
    assert target.shop_profile["address"] == "市南区太平路33号"
    assert "大虾烧白菜" in target.features
    assert any("大众点评评分 4.5 分" in p for p in target.pros)
    assert any("人均约 ￥85" in p for p in target.pros)
    target_dict = target.to_dict()
    assert target_dict["rating"] == 4.5
    assert target_dict["price"] == 85
    assert target_dict["averagePrice"] == 85


def test_noise_entities_are_filtered() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack

    assert FoodAdaptivePack._is_invalid_shop_name("世博园附近能有鲁菜老店") is True
    assert FoodAdaptivePack._is_invalid_shop_name("从不会去网红餐厅") is True
    assert FoodAdaptivePack._is_invalid_shop_name("圣弥厄尔教堂") is True
    assert FoodAdaptivePack._is_invalid_shop_name("啤酒屋") is True
    assert FoodAdaptivePack._is_invalid_shop_name("双合园") is False
    assert FoodAdaptivePack._is_invalid_shop_name("老东镇啤酒屋") is False

    extracted = FoodAdaptivePack._extract_shops_from_text("我推荐什么双合园，还有老东镇啤酒屋，千万别去圣弥厄尔教堂附近的大排档")
    assert "双合园" in extracted
    assert "老东镇啤酒屋" in extracted
    assert not any("教堂" in s for s in extracted)
    assert not any("大排档" == s for s in extracted)


def test_suzhou_comment_clause_splitting_and_generic_shop_filtering() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack

    assert FoodAdaptivePack._extract_shops_from_text(
        "虎丘附近没有 坐船山塘街 南端出来后过吊桥到阊门口 去南新路上的稻山村小欢喜或西中市的王记 景德桥边上的小圆楼 自己搜"
    ) == ("稻山村小欢喜", "王记", "小圆楼")
    assert FoodAdaptivePack._extract_shops_from_text("楠香雅苑 这边的路边摊 东北亮哥烧烤！[黄金薯R]") == (
        "东北亮哥烧烤",
    )
    assert FoodAdaptivePack._extract_shops_from_text("云磊烧烤，老猪饭店和七里山湘菜馆是朋友装修，味道都还行") == (
        "云磊烧烤",
        "老猪饭店",
        "七里山湘菜馆",
    )
    assert FoodAdaptivePack._extract_shops_from_text("牛new、农乐园、龙哥，你就吃去吧[doge]") == ("农乐园",)
    assert (
        FoodAdaptivePack._extract_shops_from_text(
            "惠丰花园北门红绿灯口的一家徐州烧烤还有一家手工馄饨饺子，他们两开在相互的对面"
        )
        == ()
    )
    assert FoodAdaptivePack._extract_shops_from_text("十年老店，道道有锅气，姑苏白什盘、松鼠桂鱼看着就诱人") == ()
    assert FoodAdaptivePack._extract_shops_from_text("从来不在虎丘附近吃饭。只有小饭馆") == ()
    assert FoodAdaptivePack._extract_shops_from_text("这家其实不能算苍蝇馆子") == ()
    assert (
        FoodAdaptivePack._extract_shops_from_text(
            "求本地人推荐苏州虎丘夜市 和苏州美食 来旅游没来得及做美食攻略 #本地人推荐[话题]# #苏州[话题]#"
        )
        == ()
    )
    assert FoodAdaptivePack._extract_shops_from_text("难找！！但苏州真苍蝇馆子。。。") == ()


def test_recommendations_deduplicates_variants_resolving_to_same_dianping_shop() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptationResult, FoodEntityType
    from food_agent.research.adaptive.food_workflow import _recommendations

    adaptation = FoodAdaptationResult(
        entities=(
            {
                "entity_id": "shop:东北亮哥烧烤",
                "entity_type": FoodEntityType.SHOP.value,
                "name": "东北亮哥烧烤",
                "candidate": True,
                "evidence_refs": ["ref-1"],
            },
            {
                "entity_id": "shop:东北亮哥烧烤(虎丘店)",
                "entity_type": FoodEntityType.SHOP.value,
                "name": "东北亮哥烧烤(虎丘店)",
                "candidate": True,
                "structured_fields": {
                    "rating": 4.6,
                    "average_price": 68,
                    "address": "虎丘区楠香雅苑旁",
                    "shop_id": "dp-liangge",
                },
                "evidence_refs": ["ref-2"],
            },
        ),
    )

    recs = _recommendations(adaptation)
    assert len(recs) == 1
    assert "东北亮哥烧烤" in recs[0].name


@pytest.mark.asyncio
async def test_managed_mcp_tool_port_streams_per_note_progress_items() -> None:
    class _StreamingFakeSession(ManagedMcpToolSession):
        def __init__(self) -> None:
            super().__init__(None, None)
            self.calls: list[tuple[PlatformChannel, str, dict[str, Any]]] = []
            self._snapshot = SimpleNamespace(
                projection=(
                    SimpleNamespace(
                        platform=PlatformChannel.XHS_PC,
                        capability="xhs_pc.notes.search",
                        public_name="xhs_notes_search",
                    ),
                    SimpleNamespace(
                        platform=PlatformChannel.XHS_PC,
                        capability="xhs_pc.notes.detail",
                        public_name="xhs_notes_detail",
                    ),
                )
            )

        @property
        def snapshot(self) -> Any:
            return self._snapshot

        async def call(
            self,
            platform: PlatformChannel,
            capability: str,
            arguments: dict[str, Any],
        ) -> SourceCall:
            self.calls.append((platform, capability, dict(arguments)))
            if capability == "notes.search":
                assert arguments.get("include_details") is False
                assert arguments.get("include_comments") is False
                data: dict[str, Any] = {
                    "structuredContent": {
                        "status": "success",
                        "items": [
                            {"note_id": "n1", "title": "虎丘宝藏探店合集", "summary": "本地人常去"},
                            {"note_id": "n2", "title": "苏州本地人夜宵清单", "summary": "虎丘周边"},
                        ],
                        "count": 2,
                    },
                    "isError": False,
                }
                return SourceCall(
                    source="xhs",
                    operation=capability,
                    success=True,
                    data=data,
                    raw_payload=data,
                )
            note_id = str(arguments.get("note_id") or "")
            comments = (
                [{"id": "c1", "note_id": note_id, "content": "推荐东北亮哥烧烤，味道很正！"}]
                if note_id == "n1"
                else [{"id": "c2", "note_id": note_id, "content": "云磊烧烤和农乐园都不错"}]
            )
            detail_data: dict[str, Any] = {
                "structuredContent": {
                    "status": "success",
                    "note_id": note_id,
                    "items": [
                        {
                            "note_id": note_id,
                            "title": f"笔记-{note_id}",
                            "comments": comments,
                            "comment_collected_count": len(comments),
                        }
                    ],
                },
                "isError": False,
            }
            return SourceCall(
                source="xhs",
                operation=capability,
                success=True,
                data=detail_data,
                raw_payload=detail_data,
            )

    events: list[dict[str, object]] = []

    async def _sink(frame: dict[str, object]) -> None:
        events.append(dict(frame))

    session = _StreamingFakeSession()
    port = ManagedMcpToolPort(
        session,
        capabilities={"notes.search", "notes.detail"},
        progress_sink=_sink,
    )
    call = await port.call(
        "notes.search",
        {"query": "苏州虎丘美食", "count": 2, "include_details": True, "include_comments": True},
    )

    item_types = [str(ev.get("item_type") or "") for ev in events if ev.get("kind") == "tool_item"]
    assert item_types.count("note_found") == 2
    assert item_types.count("note_comments") == 2
    assert "candidate_found" in item_types
    structured = call.data.get("structuredContent") if isinstance(call.data, dict) else None
    assert isinstance(structured, dict)
    assert len(structured["items"]) == 2


def test_recommendations_cross_link_dianping_photos_dishes_and_reviews() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack
    from food_agent.research.adaptive.food_workflow import _recommendations

    pack = FoodAdaptivePack()
    xhs_env = ObservationEnvelope(
        source="xhs",
        operation="comments.search",
        items=(
            {
                "comment_id": "xhs-c1",
                "content": "苏州吃烤肉必冲农乐园！他家南瓜粥真的绝，牛排卷也超嫩[黄金薯R]",
                "author": {"nickname": "苏城吃货"},
                "likes": 26,
            },
        ),
        completeness="complete",
    )
    dp_search_env = ObservationEnvelope(
        source="dianping",
        operation="places.search",
        items=(
            {
                "shop_id": "larvHAwBlLRsiwGY",
                "name": "农乐园牧场烤肉(苏州中心店)",
                "url": "https://www.dianping.com/shop/larvHAwBlLRsiwGY",
                "image_url": "https://img.meituan.net/content/cover_shop.jpg",
                "rating": 4.5,
                "review_count": 12207,
                "average_price": 89,
                "category": "韩式烤肉",
                "region": "苏州中心商场",
                "recommended_dishes": ["南瓜粥", "农乐园秘制牛排卷"],
            },
        ),
        completeness="complete",
    )
    dp_detail_env = ObservationEnvelope(
        source="dianping",
        operation="places.detail",
        items=(
            {
                "shop_id": "larvHAwBlLRsiwGY",
                "name": None,
                "address": "苏州中心商场北区四楼（溜冰场旁）",
                "business_hours": "11:00-21:30",
                "phone": "0512-66668888",
                "photos": [
                    "https://p1.meituan.net/travelcube/ui_icon.png",
                    "https://img.meituan.net/content/env_photo_1.jpg",
                    "data:image/png;base64,iVBORw0KGgo=",
                ],
            },
        ),
        completeness="complete",
    )
    dp_reviews_payload = {
        "shop": {"shop_id": "larvHAwBlLRsiwGY", "name": "农乐园牧场烤肉(苏州中心店)"},
        "items": [
            {
                "review_id": "rev-101",
                "user": {"name": "爱跳迪斯科"},
                "rating": 4.5,
                "score_breakdown": {"口味": 5.0, "环境": 4.5, "服务": 4.5},
                "consumption": "¥85/人",
                "recommended_dishes": ["每日现熬南瓜粥", "农乐园秘制牛排卷"],
                "content": "按惯例先喝南瓜粥，细腻香甜！秘制牛排卷经过腌制，入味又有嚼劲，一口沦陷。\n浇汁横膈膜\n端上来肉汁饱满，完全没有油脂腥味，非常推荐。",
                "images": [
                    {"large_url": "https://qcloud.dpfile.com/pc/dish_pumpkin_1.jpg"},
                    {"large_url": "https://qcloud.dpfile.com/pc/dish_beef_2.jpg"},
                ],
            }
        ],
    }
    dp_reviews_env = ObservationEnvelope(
        source="dianping",
        operation="reviews.search",
        data={"content": [{"type": "json", "json": dp_reviews_payload}], "isError": False},
    )

    adaptation = pack.adapt_observation((xhs_env, dp_search_env, dp_detail_env, dp_reviews_env))
    recs = _recommendations(adaptation)
    assert len(recs) >= 1
    rec = recs[0]
    dto = rec.to_dict()

    assert dto["name"] == "农乐园牧场烤肉(苏州中心店)"
    assert dto["rating"] == 4.5
    assert dto["averagePrice"] == 89
    assert dto["reviewCount"] == 12207
    assert dto["openingHours"] == "11:00-21:30"
    assert dto["phone"] == "0512-66668888"
    # UI icon and data URI must be filtered out while real shop/diner photos remain
    assert "https://img.meituan.net/content/cover_shop.jpg" in dto["images"]
    assert "https://img.meituan.net/content/env_photo_1.jpg" in dto["images"]
    assert "https://qcloud.dpfile.com/pc/dish_pumpkin_1.jpg" in dto["images"]
    assert not any("travelcube" in u or u.startswith("data:") for u in dto["images"])

    dish_by_name = {d["name"]: d for d in dto["dishDetails"]}
    assert "南瓜粥" in dish_by_name
    assert "农乐园秘制牛排卷" in dish_by_name
    assert "浇汁横膈膜" in dish_by_name
    # 南瓜粥 must match BOTH the Dianping review AND the XHS comment!
    pumpkin = dish_by_name["南瓜粥"]
    assert pumpkin["mentionCount"] == 2
    assert set(pumpkin["sources"]) == {"dianping", "xhs"}
    assert pumpkin["imageUrl"] in {
        "https://qcloud.dpfile.com/pc/dish_pumpkin_1.jpg",
        "https://qcloud.dpfile.com/pc/dish_beef_2.jpg",
    }
    # 农乐园秘制牛排卷 must match stripped alias "牛排卷" / "秘制牛排卷" across both platforms
    beef = dish_by_name["农乐园秘制牛排卷"]
    assert beef["mentionCount"] == 2
    assert dto["scoreBreakdown"]["口味"] == 5.0


@pytest.mark.asyncio
async def test_dianping_places_search_strips_redundant_target_city_prefix() -> None:
    captured_calls: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession:
        snapshot = None

        async def open(self, context: Any) -> None:
            return None

        async def close(self) -> None:
            return None

        async def call(
            self,
            platform: PlatformChannel,
            capability: str,
            arguments: dict[str, Any],
        ) -> SourceCall:
            captured_calls.append((capability, dict(arguments)))
            return SourceCall(source="dianping", operation=capability, success=True, data={"items": []})

    port = ManagedMcpToolPort(
        _RecordingSession(),
        capabilities={"places.search"},
        target_city="苏州",
    )
    await port.call("places.search", {"keyword": "苏州 农乐园"})
    assert len(captured_calls) == 1
    cap, args = captured_calls[0]
    assert cap == "places.search"
    assert args["city"] == "苏州"
    assert args["keyword"] == "农乐园"


def test_xhs_headline_noise_rejection_city_prefix_dedup_and_single_note_dish_linking() -> None:
    from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack
    from food_agent.research.adaptive.food_workflow import _recommendations

    assert FoodAdaptivePack.extract_shops_from_text("苏州吃到了人生美式烟熏烤肉！！") == ()
    assert FoodAdaptivePack.extract_shops_from_text("苏州园区！top级的日式烧肉...") == ()
    assert FoodAdaptivePack.extract_shops_from_text("苏州极品烤肉！！四刷！（好便宜好好吃") == ()
    assert FoodAdaptivePack.extract_shops_from_text("感谢陈赫🙏苏州极品穷鬼烤肉。。。。") == ()

    assert FoodAdaptivePack.extract_shops_from_text("苏州学士路玖泉里烤肉") == ("玖泉里烤肉",)
    assert FoodAdaptivePack.extract_shops_from_text("苏州玖泉里烤肉测评") == ("玖泉里烤肉",)
    assert FoodAdaptivePack.extract_shops_from_text("常熟柳真真烤肉") == ("柳真真烤肉",)
    assert FoodAdaptivePack.extract_shops_from_text("避雷流浪泡泡自助烤肉") == ("流浪泡泡自助烤肉",)

    pack = FoodAdaptivePack()
    # Stage 1: XHS comments mine candidate shop names & diner consensus without blogger marketing image pollution
    adaptation = pack.adapt_observation(
        [
            ObservationEnvelope(
                source="xhs",
                operation="notes.search",
                items=(
                    {
                        "note_id": "n-jql-1",
                        "title": "苏州学士路玖泉里烤肉",
                        "desc": "本地人常去！必点厚切五花肉、秘制牛排卷，现熬南瓜粥无限续！ #苏州美食",
                        "images": [
                            "https://sns-webpic-qc.xhscdn.com/2026/jql_pork_1.jpg",
                            "https://sns-webpic-qc.xhscdn.com/2026/jql_beef_2.jpg",
                        ],
                        "comments": [
                            {
                                "id": "c-jql-1",
                                "note_id": "n-jql-1",
                                "content": "他家厚切五花肉烤得焦香，冷面也很清爽！",
                            },
                            {
                                "id": "c-jql-2",
                                "note_id": "n-jql-1",
                                "content": "秘制牛排卷每次去必点，周末晚上稍微要排队",
                            },
                        ],
                    },
                    {
                        "note_id": "n-marketing-zero-comments",
                        "title": "苏州常熟柳真真烤肉绝绝子",
                        "desc": "纯博主软文无任何食客评论",
                        "images": ["https://sns-webpic-qc.xhscdn.com/2026/marketing.jpg"],
                        "comments": [],
                    },
                ),
                completeness="complete",
                expected_count=2,
            ),
            # Stage 2: Dianping provides authoritative store photos, price, rating, address, hours, and dish photos
            ObservationEnvelope(
                source="dianping",
                operation="places.detail",
                items=(
                    {
                        "shop_id": "dp-jql-001",
                        "name": "玖泉里烤肉(学士街店)",
                        "rating": 4.8,
                        "average_price": 98,
                        "review_count": 1260,
                        "region": "沧浪亭/学士街",
                        "address": "苏州市姑苏区学士街288号",
                        "opening_hours": "11:00-23:30",
                        "category": "韩式烤肉",
                        "image_url": "https://p0.meituan.net/biztone/dp_jql_cover.jpg",
                        "images": [
                            "https://p0.meituan.net/biztone/dp_jql_cover.jpg",
                            "https://p0.meituan.net/biztone/dp_jql_env.jpg",
                        ],
                        "recommended_dishes": ["厚切五花肉", "秘制牛排卷", "冷面"],
                        "score_breakdown": {"口味": 4.8, "环境": 4.7, "服务": 4.8},
                    },
                ),
                completeness="complete",
                expected_count=1,
            ),
            ObservationEnvelope(
                source="dianping",
                operation="reviews.search",
                metadata={"shop_id": "dp-jql-001"},
                items=(
                    {
                        "review_id": "dp-rev-1",
                        "rating": 5.0,
                        "content": "厚切五花肉油脂香气十足，店员帮忙烤得火候刚好！",
                        "recommended_dishes": ["厚切五花肉"],
                        "images": ["https://qcloud.dpfile.com/pc/dp_jql_pork_real.jpg"],
                    },
                ),
                completeness="complete",
                expected_count=1,
            ),
        ]
    )

    recs = _recommendations(adaptation)
    # 0-comment marketing note ("柳真真烤肉") must NOT become a candidate; only comment-verified shop survives
    assert [r.name for r in recs] == ["玖泉里烤肉(学士街店)"]
    dto = recs[0].to_dict()
    # Authoritative photos come strictly from Dianping (no xhscdn blogger cover pollution)
    assert len(dto["images"]) == 3
    assert all("xhscdn.com" not in url for url in dto["images"])
    assert dto["rating"] == 4.8
    assert dto["averagePrice"] == 98
    assert dto["openingHours"] == "11:00-23:30"
    assert dto["location"] == "苏州市姑苏区学士街288号"
    dish_map = {d["name"]: d for d in dto["dishDetails"]}
    assert "厚切五花肉" in dish_map
    assert "秘制牛排卷" in dish_map
    assert "冷面" in dish_map
    assert dish_map["厚切五花肉"]["imageUrl"] == "https://qcloud.dpfile.com/pc/dp_jql_pork_real.jpg"
    assert set(dish_map["厚切五花肉"]["sources"]) == {"dianping", "xhs"}


def test_provider_comment_items_extracts_items_comments_and_replies() -> None:
    from food_agent.domain_packs.food.adaptive_pack import provider_comment_items

    mcp_search_payload = {
        "structuredContent": {
            "status": "success",
            "items": [
                {
                    "note_id": "n-suzhou-1",
                    "title": "求推荐虎丘本地人吃的馆子",
                    "comments": [
                        {
                            "id": "c-1",
                            "comment_id": "c-1",
                            "note_id": "n-suzhou-1",
                            "text": "蹲一个本地人推荐！",
                            "content": "蹲一个本地人推荐！",
                            "replies_detail": [
                                {
                                    "id": "c-1-r1",
                                    "comment_id": "c-1-r1",
                                    "note_id": "n-suzhou-1",
                                    "text": "楠香雅苑这边的东北亮哥烧烤不错！",
                                    "content": "楠香雅苑这边的东北亮哥烧烤不错！",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    }
    extracted = provider_comment_items(mcp_search_payload, operation="notes.search")
    ids = [c.get("comment_id") for c in extracted]
    assert ids == ["c-1", "c-1-r1"]





