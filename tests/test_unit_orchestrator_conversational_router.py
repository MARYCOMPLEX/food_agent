"""Unit tests for XHSFoodOrchestrator conversational routing and intent classification.

Ensures that casual greetings and ambiguous chats trigger Conversational Mode
(empty pipeline steps, natural LLM dialogue, no crawler execution) while
explicit dining requests trigger Deep Research Mode (6-step research workflow).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
import pytest
from langchain_core.messages import AIMessage

from food_agent.events.bus import InMemoryEventBus
from food_agent.events.emitter import SearchEventEmitter
from food_agent.orchestrator import XHSFoodOrchestrator
from food_agent.schemas import ConversationContext, RestaurantRecommendation, XHSFoodResponse


@pytest.fixture
def mock_llm_service() -> MagicMock:
    llm = MagicMock()
    llm.call = AsyncMock(
        return_value=AIMessage(
            content="您好！我是您的小红书美食向导 🍜，请问您在哪个城市，想吃什么类型的风味？"
        )
    )
    return llm


@pytest.fixture
def mock_workflow() -> MagicMock:
    workflow = MagicMock()
    mock_run = MagicMock()
    mock_run.notes = []
    mock_run.restaurants = [
        RestaurantRecommendation(
            name="老牌蹄花店",
            location="成都市青羊区",
            features=["老字号", "软烂入味"],
            confidence=0.92,
        )
    ]
    mock_run.evidence_map = {}
    mock_run.evidence_vault = []
    mock_run.final_summary = "为您精选成都地道老牌蹄花店"

    mock_execution = MagicMock()
    mock_execution.intent = MagicMock()
    mock_execution.intent.to_dict.return_value = {"location": "成都", "food_category": "蹄花"}
    mock_execution.run = mock_run
    mock_execution.to_food_response.return_value = XHSFoodResponse(
        status="ok",
        summary="为您精选成都地道老牌蹄花店",
        recommendations=mock_run.restaurants,
        filtered_count=0,
    )

    workflow.execute = AsyncMock(return_value=mock_execution)
    return workflow


@pytest.fixture
def test_emitter() -> SearchEventEmitter:
    bus = InMemoryEventBus()
    return SearchEventEmitter("test-session-conv", bus)


@pytest.mark.asyncio
async def test_fast_path_greetings_classified_as_chat(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
) -> None:
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)

    greetings = ["hi", "Hi", "hello", "你好", "哈喽", "在吗", "早上好", "晚上好", "谢谢", "你是谁", "嗨"]
    for query in greetings:
        intent = await orchestrator._classify_intent(query)
        assert intent == "chat", f"Expected '{query}' to be classified as 'chat'"

    # LLM should not even be called for fast-path greetings
    mock_llm_service.call.assert_not_called()


@pytest.mark.asyncio
async def test_llm_fallback_intent_classification(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
) -> None:
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)

    # 1. Ambiguous query classified as chat by LLM
    mock_llm_service.call.return_value = AIMessage(
        content='{"intent": "chat", "reason": "极度模糊，未指定城市和菜系"}'
    )
    intent1 = await orchestrator._classify_intent("今天晚上好饿啊，到底吃什么好呢")
    assert intent1 == "chat"

    # 2. Specific dining query classified as research by LLM
    mock_llm_service.call.return_value = AIMessage(
        content='{"intent": "research", "reason": "包含明确城市与商圈"}'
    )
    intent2 = await orchestrator._classify_intent("成华区建设路小吃街推荐")
    assert intent2 == "research"


@pytest.mark.asyncio
async def test_handle_conversational_updates_history(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
) -> None:
    mock_llm_service.call.return_value = AIMessage(
        content="你好！想吃点什么呢？"
    )
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)

    response = await orchestrator._handle_conversational("hi")

    assert response.status == "ok"
    assert "你好" in response.summary
    assert response.recommendations == []
    assert orchestrator.context.turn_count == 1
    assert len(orchestrator.context.conversation_history) == 2
    assert orchestrator.context.conversation_history[0] == {"role": "user", "content": "hi"}
    assert orchestrator.context.conversation_history[1] == {"role": "assistant", "content": response.summary}


@pytest.mark.asyncio
async def test_search_stream_greeting_keeps_steps_empty_and_does_not_call_workflow(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
    test_emitter: SearchEventEmitter,
) -> None:
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)

    await orchestrator.search_stream("hi", test_emitter)

    # Key assertion: steps list must be EMPTY for chat greetings (no 6-step crawler timeline)
    assert test_emitter.steps == []
    # Workflow should not be executed for greetings
    mock_workflow.execute.assert_not_called()
    # Context should record the conversation turn
    assert orchestrator.context.turn_count == 1
    assert len(orchestrator.context.conversation_history) == 2


@pytest.mark.asyncio
async def test_search_stream_research_initializes_steps_and_calls_workflow(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
    test_emitter: SearchEventEmitter,
) -> None:
    mock_llm_service.call.return_value = AIMessage(
        content='{"intent": "research", "reason": "明确的美食探店需求"}'
    )
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)

    await orchestrator.search_stream("成都玉林老火锅推荐", test_emitter)

    # In research mode, 6 steps must be initialized
    assert len(test_emitter.steps) == 6
    # Workflow must be executed
    mock_workflow.execute.assert_called_once()


@pytest.mark.asyncio
async def test_short_city_query_evaluated_by_llm_as_research(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
) -> None:
    mock_llm_service.call.return_value = AIMessage(
        content='{"intent": "research", "reason": "回答了城市"}'
    )
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)
    intent = await orchestrator._classify_intent("成都")
    assert intent == "research"
    mock_llm_service.call.assert_called_once()


@pytest.mark.asyncio
async def test_search_stream_attributes_planner_failure_to_step1(
    mock_llm_service: MagicMock,
    mock_workflow: MagicMock,
    test_emitter: SearchEventEmitter,
) -> None:
    from types import SimpleNamespace
    from food_agent.contracts import ResearchGap
    from food_agent.schemas import XHSFoodResponse

    mock_llm_service.call.return_value = AIMessage(
        content='{"intent": "research", "reason": "明确的美食探店需求"}'
    )
    mock_workflow.execute.return_value = SimpleNamespace(
        intent=None,
        response=XHSFoodResponse(
            status="error",
            summary="未识别到有充分评论证据支持的候选店铺。",
            error_message="调查未能获得可用证据",
            recommendations=[],
        ),
        run=SimpleNamespace(
            notes=(),
            profiles=(),
            evidence_refs=(),
            gaps=(
                ResearchGap(
                    source="adaptive",
                    operation="planner",
                    code="model_error",
                    message="model response is not valid structured JSON",
                ),
            ),
        ),
    )

    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=mock_llm_service)
    await orchestrator.search_stream("苏州虎丘本地人吃的美食店铺", test_emitter)

    steps_by_id = {step["id"]: step for step in test_emitter.steps}
    assert steps_by_id["step1"]["status"] == "error"
    assert steps_by_id["step2"]["status"] == "pending"


@pytest.mark.asyncio
async def test_search_stream_midstream_timeout_never_splices_diagnostic_fallback(
    mock_workflow: MagicMock,
) -> None:
    """When streaming synthesis times out mid-bullet, orchestrator must NOT splice raw workflow summary onto partial chunks."""
    import asyncio
    from types import SimpleNamespace
    from food_agent.events.bus import InMemoryEventBus
    from food_agent.events.emitter import SearchEventEmitter
    from food_agent.schemas import RestaurantRecommendation, XHSFoodResponse

    class _TruncatingStreamLLM:
        async def call(self, _messages, **_kwargs):
            return AIMessage(content='{"intent": "research", "reason": "探店需求"}')

        async def astream(self, _messages):
            yield "从小红书实时采集的9篇笔记中核验。\n\n- **叶记潮汕鲜牛肉火锅**（"
            raise asyncio.TimeoutError("stream timed out")

    rec = RestaurantRecommendation(
        name="叶记潮汕鲜牛肉火锅",
        location="吴兴区",
        rating=4.6,
        average_price=85,
        pros=["鲜切吊龙品质稳[赞R]"],
        shop_profile={
            "region": "吴兴区",
            "rating": 4.6,
            "average_price": 85,
            "recommended_dishes": ["吊龙", "胸口朥"],
        },
    )
    mock_workflow.execute.return_value = SimpleNamespace(
        intent=None,
        response=XHSFoodResponse(
            status="ok",
            summary="已从评论证据识别 6 家候选店铺，补充 6 份结构化店铺资料（partial）；依据证据：368 条",
            recommendations=[rec],
        ),
        run=SimpleNamespace(
            notes=(SimpleNamespace(id="n1", title="湖州美食", comments=(SimpleNamespace(id="c1", content="叶记好吃"),)),),
            profiles=(SimpleNamespace(name="叶记潮汕鲜牛肉火锅"),),
            evidence_refs=("ev1",),
            gaps=(),
        ),
    )

    bus = InMemoryEventBus()
    emitter = SearchEventEmitter("sess-md-summary-test", bus)
    orchestrator = XHSFoodOrchestrator(workflow=mock_workflow, llm_service=_TruncatingStreamLLM())
    await orchestrator.search_stream("找一下湖州本地人吃的美食店铺", emitter)

    # Verify chunks did NOT splice `已从评论证据识别...` after the partial chunk
    import json

    emitted_sse: list[tuple[str, dict]] = []
    async for _, ev in bus.subscribe("sess-md-summary-test", "0-0"):
        sse = ev.to_sse()
        ev_name = str(sse.get("event") or "")
        ev_data = json.loads(sse["data"]) if isinstance(sse.get("data"), str) else (sse.get("data") or {})
        emitted_sse.append((ev_name, ev_data))
        if ev_name in {"done", "error"}:
            break
    chunk_texts = "".join(str(d.get("text") or d.get("chunk") or "") for name, d in emitted_sse if name == "chunk")
    assert "已从评论证据识别" not in chunk_texts

    # Verify final result event & persisted context carry complete, balanced Markdown with bullet list
    result_events = [d for name, d in emitted_sse if name == "result"]
    assert len(result_events) == 1
    final_md = str(result_events[0].get("summary") or "")
    assert "\n\n- **叶记潮汕鲜牛肉火锅**" in final_md
    assert "★ 4.6" in final_md
    assert "人均 ¥85" in final_md
    assert "[赞R]" not in final_md
    assert "已从评论证据识别" not in final_md
    assert final_md.count("（") == final_md.count("）")
    assert orchestrator.context.last_summary == final_md



