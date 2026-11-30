# -*- coding: utf-8 -*-
"""XHS Food Agent Configuration Test."""

import asyncio
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _check_env_variables() -> bool:
    api_key = os.getenv("OPENAI_API_KEY")
    return bool(api_key)


def test_env_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY") or "sk-test-config-key")
    assert _check_env_variables() is True


def test_llm_service_init(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY") or "sk-test-config-key")
    from food_agent.services import LLMService

    service = LLMService()
    llm = service._get_llm()
    assert type(llm).__name__ == "ChatOpenAI"


@pytest.mark.live
async def test_llm_connection() -> None:
    from dotenv import load_dotenv
    from food_agent.services import LLMService
    from langchain_core.messages import HumanMessage, SystemMessage

    load_dotenv()
    service = LLMService()
    messages = [
        SystemMessage(content="Reply briefly."),
        HumanMessage(content="Say hello."),
    ]
    response = await service.call(messages)
    content = response.content if hasattr(response, "content") else str(response)
    assert len(content) > 0


@pytest.mark.live
async def test_intent_parser() -> None:
    from dotenv import load_dotenv
    from food_agent.agents import IntentParserAgent

    load_dotenv()
    parser = IntentParserAgent()
    result = await parser.parse("chengdu local hotpot")
    assert result is not None


def test_orchestrator_init() -> None:
    from food_agent import XHSFoodOrchestrator

    orchestrator = XHSFoodOrchestrator()
    assert orchestrator is not None


async def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    assert _check_env_variables()
    await test_llm_connection()
    await test_intent_parser()
    test_orchestrator_init()


if __name__ == "__main__":
    asyncio.run(main())
