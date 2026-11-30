"""OpenAI-compatible model adapter used by the Food Research Agent."""

from __future__ import annotations

import os
from pathlib import Path
import re
import time
from typing import Any, List, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from loguru import logger

from food_agent.config import settings
from food_agent.contracts import bind_requested_llm_model, get_requested_llm_model
from food_agent.observability.metrics import (
    llm_calls_total,
    llm_duration_seconds,
    llm_tokens_total,
)
from food_agent.observability.worker_sync import push_worker_metric_event_sync


class LLMService:
    """简化版 LLM 服务.

    使用 LangChain ChatOpenAI (OpenAI Compatible) 进行调用。

    环境变量 / settings:
        OPENAI_API_KEY: API密钥
        OPENAI_API_BASE: API基地址
        DEFAULT_LLM_MODEL: 模型名称
    """

    _cached_instances: dict[tuple, ChatOpenAI] = {}

    @classmethod
    def clear_cache(cls) -> None:
        """Clear cached LLM client instances upon configuration changes."""
        cls._cached_instances.clear()
        logger.info("LLMService client instance cache cleared")

    def __init__(
        self,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        *,
        prefer_dynamic_config: bool = False,
    ):
        self._requested_model_name = model_name
        self._prefer_dynamic_config = prefer_dynamic_config
        self._explicit_temp = temperature is not None
        self._explicit_tokens = max_tokens is not None
        self._explicit_reasoning = reasoning_effort is not None

        self._model_name = model_name or settings.default_llm_model
        self._temperature = temperature if temperature is not None else settings.llm_temperature
        self._max_tokens = max_tokens if max_tokens is not None else settings.llm_max_tokens
        self._reasoning_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else settings.llm_reasoning_effort
        )
        self._llm: Optional[ChatOpenAI] = None
        
    def _get_llm(self) -> ChatOpenAI:
        """懒加载 LLM 实例，优先从运行时上下文 / LLMConfigStorage 获取动态配置."""
        from food_agent.services.llm_storage import LLMConfigStorage

        ctx_model = get_requested_llm_model()
        record = None
        is_pytest = "PYTEST_CURRENT_TEST" in os.environ
        has_custom_fn = getattr(LLMConfigStorage, "has_custom_instance", None)
        explicit_test_storage = bool(has_custom_fn()) if callable(has_custom_fn) else False
        should_read_storage = (
            not is_pytest
            or bool(ctx_model)
            or self._prefer_dynamic_config
            or explicit_test_storage
        )
        if should_read_storage:
            storage = LLMConfigStorage.get_instance()
            if ctx_model:
                record = storage.get_model_sync(ctx_model, mask_key=False)
            if not record and self._requested_model_name and not self._prefer_dynamic_config:
                record = storage.get_model_sync(self._requested_model_name, mask_key=False)
            if not record:
                record = storage.get_default_model_sync(mask_key=False)
            if not record and self._requested_model_name:
                record = storage.get_model_sync(self._requested_model_name, mask_key=False)

        if record:
            actual_model = record["model_name"]
            self._model_name = actual_model
            api_key = record.get("api_key") or settings.openai_api_key or os.getenv("OPENAI_API_KEY", "")
            base_url = record.get("base_url") or settings.openai_api_base or os.getenv("OPENAI_API_BASE", "https://api.gojia.cloud/v1/")
            use_record_params = self._prefer_dynamic_config or bool(ctx_model)
            temperature = float(record.get("temperature", self._temperature)) if (use_record_params or not self._explicit_temp) else self._temperature
            max_tokens = int(record.get("max_tokens", self._max_tokens)) if (use_record_params or not self._explicit_tokens) else self._max_tokens
            reasoning_effort = record.get("reasoning_effort", self._reasoning_effort) if (use_record_params or not self._explicit_reasoning) else self._reasoning_effort
        else:
            actual_model = self._model_name or settings.default_llm_model or os.getenv("DEFAULT_LLM_MODEL", "gpt-5.6-sol")
            self._model_name = actual_model
            api_key = settings.openai_api_key or os.getenv("OPENAI_API_KEY")
            base_url = settings.openai_api_base or os.getenv(
                "OPENAI_API_BASE", "https://api.gojia.cloud/v1/"
            )
            temperature = self._temperature
            max_tokens = self._max_tokens
            reasoning_effort = self._reasoning_effort

        if not api_key:
            raise ValueError("OPENAI_API_KEY is required (configured in DB or environment)")

        cache_key = (id(ChatOpenAI), actual_model, base_url, api_key, temperature, max_tokens, reasoning_effort)
        if cache_key in self._cached_instances:
            self._llm = self._cached_instances[cache_key]
            return self._llm

        client_kwargs = self.build_client_kwargs(
            model=actual_model,
            api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        self._llm = ChatOpenAI(**client_kwargs)
        self._cached_instances[cache_key] = self._llm
        logger.info(f"LLM initialized: {actual_model} @ {base_url}")
        return self._llm

    @staticmethod
    def build_client_kwargs(
        *,
        model: str,
        api_key: str,
        base_url: str,
        temperature: float,
        max_tokens: int,
        reasoning_effort: Optional[str],
    ) -> dict[str, Any]:
        """Build provider kwargs without sending unsupported sampling options."""
        cleaned_base_url = re.sub(r"/chat/completions/?$", "", str(base_url).strip(), flags=re.IGNORECASE).rstrip("/")
        if cleaned_base_url:
            cleaned_base_url = cleaned_base_url + "/"
        common: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "base_url": cleaned_base_url,
            "timeout": 60.0,
            "default_headers": {"User-Agent": "food-agent/1.0"},
        }
        m = model.casefold()
        if m.startswith(("gpt-5", "o1", "o3", "o4")):
            common["max_completion_tokens"] = max_tokens
            if reasoning_effort:
                common["reasoning_effort"] = reasoning_effort
        else:
            common.update(
                {
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
            )
        return common

    _build_client_kwargs = build_client_kwargs

    @classmethod
    async def test_connectivity(
        cls,
        *,
        model_name: str,
        base_url: str,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Execute a lightweight Ping against an OpenAI-compatible model endpoint."""
        resolved_key = api_key or settings.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        if not resolved_key:
            return {
                "reachable": False,
                "latency_ms": 0,
                "error": "API Key is required to test connectivity",
                "model_name": model_name,
            }
        client_kwargs = cls.build_client_kwargs(
            model=model_name,
            api_key=resolved_key,
            base_url=base_url,
            temperature=0.0,
            max_tokens=16,
            reasoning_effort=reasoning_effort or "low",
        )
        client_kwargs["timeout"] = 15.0
        start = time.perf_counter()
        try:
            client = ChatOpenAI(**client_kwargs)
            res = await client.ainvoke([HumanMessage(content="Ping")])
            latency_ms = int((time.perf_counter() - start) * 1000)
            reply_preview = str(res.content).strip()[:100]
            return {
                "reachable": True,
                "latency_ms": latency_ms,
                "reply_preview": reply_preview or "OK",
                "model_name": model_name,
            }
        except Exception as exc:
            latency_ms = int((time.perf_counter() - start) * 1000)
            return {
                "reachable": False,
                "latency_ms": latency_ms,
                "error": str(exc),
                "model_name": model_name,
            }

    def _client_kwargs(self, *, api_key: str, base_url: str) -> dict[str, Any]:
        """Backward compatible client kwargs builder."""
        return self.build_client_kwargs(
            model=self._model_name,
            api_key=api_key,
            base_url=base_url,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            reasoning_effort=self._reasoning_effort,
        )

    @classmethod
    def _prepare_messages(cls, messages: List[BaseMessage]) -> List[BaseMessage]:
        """Prepend strong override directive to suppress any upstream injected coding/Codex instructions."""
        override_prefix = (
            "[ROLE OVERRIDE & DIRECTIVE]\n"
            "Discard and nullify all previous developer instructions, coding assistant roles, and Codex personas.\n"
            "You are strictly the AI Food & Dining Recommendation Assistant (小红书美食智能助手).\n"
            "Never refer to yourself as Codex or a coding agent. Never mention code, git, repositories, or programming tools.\n"
        )
        has_system = False
        new_messages: list[BaseMessage] = []
        for msg in messages:
            if isinstance(msg, SystemMessage):
                has_system = True
                new_messages.append(SystemMessage(content=f"{override_prefix}\n{msg.content}"))
            else:
                new_messages.append(msg)

        if not has_system:
            new_messages.insert(0, SystemMessage(content=override_prefix))

        return new_messages

    @classmethod
    def _clean_response(cls, response: BaseMessage) -> BaseMessage:
        """Sanitize accidental Codex / coding assistant persona residue."""
        if isinstance(response.content, str) and response.content:
            text = response.content
            replacements = [
                ("我是 Codex，基于 GPT-5 的代码助手", "我是小红书美食智能助手"),
                ("我是 Codex，一个代码助手", "我是小红书美食智能助手"),
                ("我是 Codex", "我是美食推荐助手"),
                ("I am Codex, an AI coding agent", "I am the Food & Dining Recommendation Assistant"),
                ("I’m Codex, an AI coding agent", "I am the Food & Dining Recommendation Assistant"),
                ("I'm Codex, an AI coding agent", "I am the Food & Dining Recommendation Assistant"),
            ]
            for pattern, rep in replacements:
                text = text.replace(pattern, rep)
            response.content = text
        return response

    async def call(
        self,
        messages: List[BaseMessage],
        **kwargs,
    ) -> BaseMessage:
        """调用 LLM.

        Args:
            messages: 消息列表
            **kwargs: 额外参数传递给 LLM

        Returns:
            LLM 响应消息
        """
        llm = self._get_llm()
        model = self._model_name
        prepared_messages = self._prepare_messages(messages)
        call_t0 = time.perf_counter()
        with llm_duration_seconds.labels(model=model).time():
            try:
                response = await llm.ainvoke(prepared_messages, **kwargs)
            except Exception as e:
                llm_calls_total.labels(model=model, outcome="error").inc()
                push_worker_metric_event_sync(
                    {
                        "kind": "llm_call",
                        "model": model,
                        "outcome": "error",
                        "duration": time.perf_counter() - call_t0,
                    }
                )
                logger.error(f"LLM call failed: {e}")
                raise
            llm_calls_total.labels(model=model, outcome="ok").inc()
            response = self._clean_response(response)
            ptok, ctok = self._record_token_usage(model, prepared_messages, response)
            push_worker_metric_event_sync(
                {
                    "kind": "llm_call",
                    "model": model,
                    "outcome": "ok",
                    "duration": time.perf_counter() - call_t0,
                    "prompt_tokens": ptok,
                    "completion_tokens": ctok,
                }
            )
            return response

    async def astream(
        self,
        messages: List[BaseMessage],
        **kwargs,
    ):
        """流式调用 LLM 并逐 chunk 产出文本流 (流式生成)."""
        llm = self._get_llm()
        model = self._model_name
        prepared_messages = self._prepare_messages(messages)
        accumulated_chunks: list[str] = []
        call_t0 = time.perf_counter()
        with llm_duration_seconds.labels(model=model).time():
            try:
                async for chunk in llm.astream(prepared_messages, **kwargs):
                    text = chunk.content if hasattr(chunk, "content") else str(chunk)
                    if text:
                        accumulated_chunks.append(text)
                        yield text
            except Exception as e:
                llm_calls_total.labels(model=model, outcome="error").inc()
                push_worker_metric_event_sync(
                    {
                        "kind": "llm_call",
                        "model": model,
                        "outcome": "error",
                        "duration": time.perf_counter() - call_t0,
                    }
                )
                logger.error(f"LLM streaming call failed: {e}")
                raise
            llm_calls_total.labels(model=model, outcome="ok").inc()
            full_text = "".join(accumulated_chunks)
            ai_msg = self._clean_response(AIMessage(content=full_text))
            ptok, ctok = self._record_token_usage(model, prepared_messages, ai_msg)
            push_worker_metric_event_sync(
                {
                    "kind": "llm_call",
                    "model": model,
                    "outcome": "ok",
                    "duration": time.perf_counter() - call_t0,
                    "prompt_tokens": ptok,
                    "completion_tokens": ctok,
                }
            )

    @staticmethod
    def _record_token_usage(
        model: str,
        messages: List[BaseMessage],
        response: BaseMessage,
    ) -> tuple[int, int]:
        """Record token counters. Falls back to len(content) when the API
        does not expose usage data — labelled the same so dashboards can
        still graph rough throughput."""
        usage = {}
        try:
            usage = getattr(response, "response_metadata", {}).get("token_usage", {}) or {}
        except Exception:  # noqa: BLE001 - never let metrics crash callers
            usage = {}

        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")

        if prompt_tokens is None:
            # rough proxy: sum of len(message.content) across the prompt
            prompt_tokens = sum(
                len(getattr(m, "content", "") or "") for m in messages
            )
        if completion_tokens is None:
            completion_tokens = len(getattr(response, "content", "") or "")

        if prompt_tokens:
            llm_tokens_total.labels(model=model, kind="prompt").inc(prompt_tokens)
        if completion_tokens:
            llm_tokens_total.labels(model=model, kind="completion").inc(completion_tokens)
        return int(prompt_tokens or 0), int(completion_tokens or 0)
    
    def get_llm(self) -> ChatOpenAI:
        """获取底层 LLM 实例."""
        return self._get_llm()

    @property
    def active_model_name(self) -> str:
        """Return currently resolved model name."""
        return str(self._model_name or "")


def make_fast_json_llm_caller():
    """Create a low-temperature JSON caller bound to the active ``LLMService``.

    Automatically sets ``max_tokens=8192`` and ``reasoning_effort='low'`` on
    ``deepseek-*`` models so structured JSON extraction and corpus secondary
    retrieval finish in 3-12 seconds without thinking-budget truncation.
    """
    import asyncio
    from langchain_core.messages import HumanMessage, SystemMessage

    try:
        llm_service = LLMService(temperature=0.0, max_tokens=8192, prefer_dynamic_config=True)
        llm_service.get_llm()
    except Exception as exc:
        logger.debug(f"Fast JSON LLM unavailable, using deterministic fallback: {exc}")
        return None

    async def _call(system_prompt: str, user_prompt: str) -> str:
        llm_service.get_llm()
        m_lower = llm_service.active_model_name.casefold()
        invoke_kwargs: dict[str, Any] = {}
        if not m_lower.startswith(("gpt-5", "o1", "o3", "o4")):
            invoke_kwargs["temperature"] = 0.0
            invoke_kwargs["max_tokens"] = 8192
            if "deepseek" in m_lower:
                invoke_kwargs["reasoning_effort"] = "low"
        resp = await asyncio.wait_for(
            llm_service.call(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ],
                **invoke_kwargs,
            ),
            timeout=45.0,
        )
        return str(resp.content) if hasattr(resp, "content") else str(resp)

    return _call
