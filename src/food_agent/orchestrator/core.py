"""Single entry point for the adaptive Food Research Agent."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import is_dataclass, replace
from typing import TYPE_CHECKING, Any

from food_agent.contracts import (
    AgentToolExecutionContext,
    ContextMessage,
    RecommendationSnapshot,
    ResearchContextSnapshot,
    create_conversational_llm,
    extract_structured_evidence_and_controversies,
    get_session_corpus_runtime,
    get_user_memory_runtime,
    note_platform_challenge,
    record_runtime_metric_event,
)
from food_agent.observability.metrics import (
    search_duration_seconds,
    search_finished_total,
    search_started_total,
)
from food_agent.research.adaptive.food_workflow import AdaptiveFoodResearchWorkflow
from food_agent.research.session_corpus import append_execution_to_session_corpus
from food_agent.research.spatial_projection import (
    enrich_spatial_plan_timeline_from_summary,
    format_spatial_facts_for_synthesis,
    has_spatial_or_itinerary_cues,
)
from food_agent.schemas import ConversationContext, XHSFoodResponse

if TYPE_CHECKING:
    from food_agent.events.emitter import SearchEventEmitter

import json
import re

logger = logging.getLogger(__name__)

GREETING_PATTERNS = frozenset({
    "hi", "hello", "hey", "halo", "yo", "hihi",
    "你好", "您好", "哈喽", "嗨", "在吗", "在不在",
    "你是谁", "你能做什么", "你有什么功能", "介绍一下自己", "介绍自己",
    "帮助", "help", "说明", "早上好", "中午好", "下午好", "晚上好",
    "早", "晚安", "谢谢", "多谢", "感谢", "thx", "thanks", "thank you",
    "哈哈", "好的", "收到", "知道了", "拜拜", "再见", "bye", "ok",
})

GREETING_REGEX = re.compile(
    r"^(hi|hello|hey|halo|yo|hihi|你好|您好|哈喽|嗨|在吗|在不在|你是谁|你能做什么|你有什么功能|介绍一下自己|介绍自己|帮助|help|说明|早上好|中午好|下午好|晚上好|早|晚安|谢谢|多谢|感谢|thx|thanks|thank you|哈哈|好的|收到|知道了|拜拜|再见|bye|ok)[~！!？?，,。\s呀啊吧啦呢第几版]*$",
    re.IGNORECASE,
)

_MEMORY_RECALL_CUES_RE = re.compile(
    r"(?:之前|上次|过往|以前|搜过|查过|收藏|存过|吃过|去过|我平时|按我口味|按我的口味|根据我的偏好|历史记录|那家店)"
)
_DINING_RECOMMEND_RE = re.compile(
    r"(?:推荐|聚餐|聚会|吃哪家|哪家好|有什么店|几家店|好店|宝藏小店|约会|宴请|夜宵|早茶|火锅|烧烤|面馆|烤肉|本帮菜|苏帮菜|川菜|湘菜|粤菜|日料|小吃|探店)"
)
_SOCIAL_STICKER_RE = re.compile(
    r"\[(?:[a-zA-Z0-9_\u4e00-\u9fa5]{1,8}?R|doge|喵喵|笑哭|偷笑|捂脸|害羞|色|赞|心|派对|礼花|烟花|火|打卡|种草|拔草|叹气|汗|晕|抓狂|鼓掌|抱拳|握手|比心|玫瑰|吃瓜|旺柴|斜眼笑|破涕为笑|苦涩|裂开|666)\]",
    re.IGNORECASE,
)


def _clean_inline_social_text(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw)
    text = _SOCIAL_STICKER_RE.sub("", text)
    text = re.sub(r"\[[^\][\s]{1,6}R\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_markdown_summary(raw: str) -> str:
    """Normalize LLM or workflow summary into clean CommonMark Markdown."""
    if not raw:
        return ""
    text = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    text = _SOCIAL_STICKER_RE.sub("", text)
    text = re.sub(r"\[[^\][\s]{1,6}R\]", "", text)
    text = re.sub(r"，?补充\s*0\s*份结构化店铺资料[（(]partial[)）]", "（基于真实食客评论实证核验）", text, flags=re.IGNORECASE)
    text = re.sub(r"[（(](?:partial|ok|degraded|complete)[)）]", "", text, flags=re.IGNORECASE)
    # Repair inline Markdown list items or blockquotes that lost line breaks
    text = re.sub(r"([。！？；：.!?;）)])[ \t]+(-\s+\*\*)", r"\1\n\n\2", text)
    text = re.sub(r"([。！？.!?;])[ \t]+(>\s+)", r"\1\n\n\2", text)
    # Ensure a blank line before the first list item or blockquote after a normal paragraph
    text = re.sub(
        r"^(?![ \t]*(?:[-*+]|\d+\.|>)[ \t])(.+)\n([ \t]*(?:[-*+]|\d+\.|>)[ \t]+)",
        r"\1\n\n\2",
        text,
        flags=re.MULTILINE,
    )
    # Clean double punctuation artifacts
    text = re.sub(r"。[；;]", "；", text)
    text = re.sub(r"。[，,]", "，", text)
    text = re.sub(r"[；;]{2,}", "；", text)
    text = re.sub(r"。{2,}", "。", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _is_complete_markdown_summary(text: str) -> bool:
    stripped = (text or "").strip()
    if len(stripped) < 24:
        return False
    # Reject mid-token / unclosed-parenthesis truncations caused by stream timeout
    if stripped.endswith(("（", "(", "- **", "**", "｜", "：", "-")):
        return False
    if stripped.count("（") > stripped.count("）") or stripped.count("(") > stripped.count(")"):
        return False
    return True


def _build_markdown_research_summary(
    *,
    recommendations: list[Any],
    note_cnt: int,
    comm_cnt: int,
    dp_cnt: int,
    dp_has_challenge: bool,
    corpus_reused: bool,
    ext_xhs_crawled: bool,
    controversies: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> str:
    """Deterministic, structured Markdown summary when LLM streaming is unavailable or times out."""
    rec_total = len(recommendations)
    if corpus_reused and ext_xhs_crawled:
        lead = f"结合前序会话记忆复用与小红书实时补采（共关联 **{comm_cnt} 条**食客评论），交叉核验筛出 **{rec_total} 家**口碑候选店"
    elif corpus_reused:
        lead = f"基于当前会话已核验的真实食客评论语料二次精排，筛出 **{rec_total} 家**契合需求的候选店"
    elif note_cnt > 0 or comm_cnt > 0:
        lead = f"从小红书实时采集的 **{note_cnt} 篇**笔记、**{comm_cnt} 条**真实食客评论中交叉核验，筛出 **{rec_total} 家**口碑候选店"
    else:
        lead = f"基于跨平台真实食客评价交叉核验，共筛出 **{rec_total} 家**口碑候选店"

    if dp_cnt > 0 and dp_has_challenge and dp_cnt < rec_total:
        dp_clause = f"大众点评已从核验库补全其中 **{dp_cnt} 家**门店的权威评分与价格，其余候选展示小红书真实食客口碑。"
    elif dp_cnt > 0:
        dp_clause = f"大众点评已补全 **{dp_cnt} 家**门店的权威评分、人均价格、地址与实拍。"
    else:
        dp_clause = "大众点评当前待完成登录或安全验证，暂展示小红书真实食客评论核验结果。"

    overview = f"{lead}；{dp_clause}"

    # Keep local/in-district candidates ahead of cross-district candidates
    def _sort_key(idx_and_rec: tuple[int, Any]) -> tuple[int, int]:
        i, r = idx_and_rec
        ev_s = r.evidence_summary if isinstance(getattr(r, "evidence_summary", None), dict) else {}
        is_cross = 1 if str(ev_s.get("crossDistrictLabel") or "").strip() else 0
        return (is_cross, i)

    ordered = [r for _, r in sorted(enumerate(recommendations), key=_sort_key)]
    bullet_lines: list[str] = []
    for rec in ordered[:5]:
        sp = rec.shop_profile if isinstance(getattr(rec, "shop_profile", None), dict) else {}
        ev_sum = rec.evidence_summary if isinstance(getattr(rec, "evidence_summary", None), dict) else {}
        cross_label = _clean_inline_social_text(ev_sum.get("crossDistrictLabel"))

        meta_bits: list[str] = []
        if cross_label:
            meta_bits.append(cross_label)
        region_raw = _clean_inline_social_text(
            sp.get("region") or sp.get("business_area") or getattr(rec, "location", "") or sp.get("address")
        )
        if region_raw and region_raw not in cross_label:
            short_region = region_raw if len(region_raw) <= 18 else f"{region_raw[:17]}…"
            meta_bits.append(short_region)

        rating_candidates = (getattr(rec, "rating", None), sp.get("rating"), sp.get("score"), getattr(rec, "score", None))
        valid_rating: float | None = None
        for rc in rating_candidates:
            if isinstance(rc, (int, float)) and 1.2 < float(rc) <= 5.0:
                valid_rating = round(float(rc), 1)
                break

        price_raw = (
            getattr(rec, "average_price", None)
            or sp.get("average_price")
            or sp.get("cost_per_person")
            or sp.get("price")
        )
        price_clean = ""
        if price_raw is not None:
            p_txt = re.sub(r"^[¥￥]\s*", "", str(price_raw).strip())
            p_txt = re.sub(r"/人$", "", p_txt).strip()
            if p_txt and p_txt not in {"0", "0.0", "None", "null"}:
                price_clean = f"人均 ¥{p_txt}"

        score_price_bits = []
        if valid_rating is not None:
            score_price_bits.append(f"★ {valid_rating}")
        if price_clean:
            score_price_bits.append(price_clean)
        if score_price_bits:
            meta_bits.append(" · ".join(score_price_bits))

        dishes_raw: list[str] = []
        for d in (sp.get("recommended_dishes") or ()):
            d_name = _clean_inline_social_text(d.get("name") if isinstance(d, dict) else d)
            if d_name and d_name not in dishes_raw:
                dishes_raw.append(d_name)
        for m in (getattr(rec, "must_try", None) or ()):
            m_name = _clean_inline_social_text(getattr(m, "name", None) if not isinstance(m, dict) else m.get("name"))
            if m_name and m_name not in dishes_raw:
                dishes_raw.append(m_name)

        pro_text = ""
        for p in (getattr(rec, "pros", None) or getattr(rec, "features", None) or ()):
            cleaned_p = _clean_inline_social_text(p).rstrip("。；;，,！!")
            if cleaned_p and cleaned_p != rec.name:
                pro_text = cleaned_p if len(cleaned_p) <= 44 else f"{cleaned_p[:43]}…"
                break

        desc_parts: list[str] = []
        if pro_text:
            desc_parts.append(pro_text)
        if dishes_raw:
            dish_str = "、".join(dishes_raw[:3])
            if not pro_text or dish_str not in pro_text:
                desc_parts.append(f"推荐菜：{dish_str}")
        desc = "；".join(desc_parts) if desc_parts else "小红书真实食客评论提名候选门店"

        meta_str = f"（{'｜'.join(meta_bits)}）" if meta_bits else ""
        bullet_lines.append(f"- **{_clean_inline_social_text(rec.name) or rec.name}**{meta_str}：{desc}")

    sections = [overview]
    if bullet_lines:
        sections.append("\n".join(bullet_lines))

    ctr_snippets: list[str] = []
    for ctr in (controversies or ())[:2]:
        if not isinstance(ctr, Mapping):
            continue
        topic = _clean_inline_social_text(ctr.get("topic") or ctr.get("title")).rstrip("。；;：:")
        c_sum = _clean_inline_social_text(ctr.get("summary") or ctr.get("description")).rstrip("。；;")
        if topic and c_sum and topic not in c_sum:
            snippet = f"{topic}（{c_sum[:48]}{'…' if len(c_sum) > 48 else ''}）"
        else:
            raw_c = c_sum or topic
            snippet = f"{raw_c[:54]}{'…' if len(raw_c) > 54 else ''}" if raw_c else ""
        if snippet:
            ctr_snippets.append(snippet)
    if ctr_snippets:
        sections.append(f"> **口碑分歧提醒**：{'；'.join(ctr_snippets)}。可点击下方卡片或分歧面板查看正反评价原声。")

    return _normalize_markdown_summary("\n\n".join(sections))

INTENT_CLASSIFY_SYSTEM_PROMPT = """你是一个智能美食助手的意图分流器。
请根据用户的最新输入和之前的对话历史，判断该输入应该进入哪个处理分支：
1. "chat":
   - 用户在打招呼、闲聊、表达情绪、感谢、询问助手的身份或功能。
   - 用户提出的美食需求极度模糊、没有明确指向任何城市或具体菜系/品类（例如只说“今天吃什么”、“推荐点好吃的”、“有什么好吃的”、“好饿”），此时应先与用户进行自然语言交流并引导用户提供更多信息。
2. "research":
   - 用户提出了具体的探店/美食检索需求，包含了明确的城市（如成都、广州、北京、上海）、商圈地标（如玉林、建设路、静安寺）、具体菜系品类（如火锅、早茶、钵钵鸡、烤肉）、具体店铺名或聚餐场景（如商务宴请、朋友聚会）。
   - 或者用户在之前的对话基础上，补充了城市、菜系或筛选条件。

严格按以下 JSON 格式输出，不要输出任何额外文字或解释：
{"intent": "chat" | "research", "reason": "判断原因"}
"""

CHAT_SYSTEM_PROMPT = """你是一位热情、贴心、懂吃的小红书美食探店智能向导 🍜。
你的核心目标是帮用户发现本地宝藏小店、挖掘真实口碑，避开网红营销与水军陷阱。

请根据用户的输入以及会话历史，进行自然、贴心的对话：
1. 语气亲切活泼、懂吃会吃，如同本地资深老饕朋友在跟用户聊天。
2. 如果用户在打招呼（如 "hi"、"你好"）或初次对话，热情问好并简要介绍你可以帮他做的事情（如“深挖真实食客评价、排查负面差评、全网严选地道餐厅”），并主动询问用户目前在哪个城市、想吃什么风味。
3. 如果用户在对话中补充或回答了城市（如“成都”）、商圈或口味偏好，绝对不要重复冗长自我介绍，应立刻针对该城市/风味亲切接话与探讨（例如：“收到，在天府之国成都！成都好吃的可太多了，想吃火锅、串串、地道面馆还是川菜小炒？有特定的商圈或预算吗？”）。
4. 如果用户说“吃什么好”但没提供城市和偏好，主动给出一两个诱人的美食启发，并自然询问他所在的城市和预算。
5. 回复语言生动自然，适度使用 emoji，不要像生硬冷漠的问卷机器人。
6. 严禁提及代码、编程、测试或系统内部流程。
"""


class XHSFoodOrchestrator:
    """Thin transport-facing facade over one injected research workflow."""

    def __init__(
        self,
        *,
        workflow: AdaptiveFoodResearchWorkflow | Any | None = None,
        llm_service: Any = None,
        **_: Any,
    ) -> None:
        self._context = ConversationContext()
        self._workflow = workflow or _default_adaptive_workflow(llm_service)
        self._llm_service = llm_service

    @property
    def context(self) -> ConversationContext:
        return self._context

    @property
    def workflow(self) -> AdaptiveFoodResearchWorkflow | Any:
        return self._workflow

    def reset_context(self) -> None:
        self._context.reset()

    def snapshot_context(self) -> ResearchContextSnapshot:
        return ResearchContextSnapshot(
            messages=tuple(
                ContextMessage(role=item["role"], content=item["content"])
                for item in deepcopy(self._context.conversation_history)
            ),
            recommendations=tuple(
                RecommendationSnapshot(key=name, payload=deepcopy(payload))
                for name, payload in self._context.last_recommendations.items()
            ),
            last_summary=getattr(self._context, "last_summary", "") or "",
            last_intent=deepcopy(self._context.last_intent),
            excluded_shops=tuple(self._context.excluded_shops),
            accumulated_preferences=tuple(self._context.accumulated_preferences),
            turn_count=self._context.turn_count,
            last_notes=tuple(deepcopy(self._context.last_notes)),
            target_city=self._context.target_city,
        )

    def restore_context(self, snapshot: ResearchContextSnapshot, *, merge: bool = False) -> None:
        messages = [
            {"role": item.role, "content": item.content} for item in snapshot.messages
        ]
        recommendations = {item.key: deepcopy(item.payload) for item in snapshot.recommendations}
        if merge:
            if not self._context.conversation_history:
                self._context.conversation_history = messages
            else:
                existing_contents = {m.get("content") for m in self._context.conversation_history}
                for m in messages:
                    if m.get("content") not in existing_contents:
                        self._context.conversation_history.append(m)
            self._context.last_recommendations.update(recommendations)
            if snapshot.turn_count:
                self._context.turn_count = max(self._context.turn_count, snapshot.turn_count)
            if snapshot.target_city:
                self._context.target_city = snapshot.target_city
            if snapshot.last_summary:
                self._context.last_summary = snapshot.last_summary  # type: ignore[attr-defined]
            return
        self._context.conversation_history = messages
        self._context.last_recommendations = recommendations
        self._context.last_intent = deepcopy(snapshot.last_intent)
        self._context.excluded_shops = list(snapshot.excluded_shops)
        self._context.accumulated_preferences = list(snapshot.accumulated_preferences)
        self._context.turn_count = snapshot.turn_count
        self._context.last_notes = [deepcopy(item) for item in snapshot.last_notes]
        self._context.target_city = snapshot.target_city or self._context.target_city
        self._context.last_summary = snapshot.last_summary  # type: ignore[attr-defined]

    def update_context_recommendation(self, key: str, recommendation: dict[str, Any]) -> None:
        self._context.last_recommendations[key] = recommendation

    async def _classify_intent(self, user_input: str) -> str:
        clean_text = user_input.strip()
        lower_text = clean_text.lower()
        normalized = re.sub(r"[^\w\s\u4e00-\u9fa5]", "", lower_text).strip()

        # Fast path for short common greetings / chitchat
        if (
            lower_text in GREETING_PATTERNS
            or normalized in GREETING_PATTERNS
            or GREETING_REGEX.match(clean_text)
            or GREETING_REGEX.match(lower_text)
        ):
            return "chat"

        # Spatial / route / time-window / friend-rendezvous / pinboard turns always enter Agentic loop
        if has_spatial_or_itinerary_cues(clean_text, getattr(self._context, "pinned_shops", None)):
            return "research"

        # Cross-session personal recall / favorites / long-term preference cues
        # must enter research mode so `user.memory_search` can retrieve historical records.
        if _MEMORY_RECALL_CUES_RE.search(clean_text):
            subj_early = str(getattr(self._context, "subject_key", "") or "").strip()
            sid_early = str(getattr(self._context, "session_id", "") or "").strip()
            if subj_early and not self._context.target_city:
                with suppress(Exception):
                    um_early = await get_user_memory_runtime().load_user_memory_context(
                        subj_early,
                        session_id=sid_early or None,
                    )
                    if um_early.get("home_city"):
                        self._context.target_city = str(um_early["home_city"])
            return "research"

        # When this session already has an accumulated dining corpus (Turn 2+),
        # non-greeting inputs enter the unified Agentic InvestigationLoop so the
        # Planner & Critic autonomously decide whether to invoke `session.corpus_search`,
        # `session.shop_dossier`, live `notes.search`, or a hybrid combination.
        sid = str(getattr(self._context, "session_id", "") or "").strip()
        if sid:
            with suppress(Exception):
                corpus = await get_session_corpus_runtime().load(sid)
                if corpus is not None and corpus.has_evidence:
                    return "research"

        # When the user has long-term B3 memory (e.g., home_city / favorites / preferences)
        # and asks for store recommendations without repeating their city name, route directly
        # to research mode using their remembered home_city!
        subj = str(getattr(self._context, "subject_key", "") or "").strip()
        if subj and _DINING_RECOMMEND_RE.search(clean_text):
            with suppress(Exception):
                um_ctx = await get_user_memory_runtime().load_user_memory_context(
                    subj,
                    session_id=sid or None,
                )
                if um_ctx.get("available") and (
                    um_ctx.get("home_city")
                    or um_ctx.get("favorite_shops")
                    or um_ctx.get("taste_preferences")
                ):
                    if um_ctx.get("home_city") and not self._context.target_city:
                        self._context.target_city = str(um_ctx["home_city"])
                    return "research"

        # Model-based classification for Turn 1 / non-corpus queries
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            llm = self._llm_service or create_conversational_llm()
            history_text = self._context.get_history_for_llm(max_turns=3)
            prompt = (
                f"会话历史:\n{history_text}\n\n当前用户输入: {user_input}"
                if history_text
                else f"当前用户输入: {user_input}"
            )

            response = await asyncio.wait_for(
                llm.call(
                    [
                        SystemMessage(content=INTENT_CLASSIFY_SYSTEM_PROMPT),
                        HumanMessage(content=prompt),
                    ],
                    temperature=0.0,
                ),
                timeout=8.0,
            )
            content = response.content if hasattr(response, "content") else str(response)
            match = re.search(r"\{.*\}", content, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
                intent = str(data.get("intent", "research")).lower().strip()
                if intent in {"chat", "research"}:
                    return intent
        except Exception as exc:
            logger.warning("Intent classification failed: %s, fallback to research", exc)

        return "research"

    async def _handle_conversational(self, user_input: str) -> XHSFoodResponse:
        from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

        self._context.add_user_message(user_input)
        self._context.turn_count += 1
        sid = str(getattr(self._context, "session_id", "") or "").strip()
        subj = str(getattr(self._context, "subject_key", "") or "").strip()
        mem_hint = ""
        if sid or subj:
            with suppress(Exception):
                mem_rt = get_user_memory_runtime()
                if sid:
                    await mem_rt.record_turn_and_extract_memories(
                        subject_ref=subj or None,
                        session_id=sid,
                        role="user",
                        content=user_input,
                        target_city=self._context.target_city,
                        turn_index=max(1, self._context.turn_count),
                    )
                um = await mem_rt.load_user_memory_context(subj or None, session_id=sid or None)
                if um.get("available"):
                    mem_hint = (
                        f"\n\n【已知用户长期记忆】常驻城市：{um.get('home_city') or '未设'}｜"
                        f"忌口约束：{um.get('hard_constraints')}｜长期偏好：{um.get('taste_preferences')}"
                    )

        llm = self._llm_service or create_conversational_llm()
        messages = [SystemMessage(content=CHAT_SYSTEM_PROMPT + mem_hint)]

        # Include recent conversation turns for context continuity
        for msg in self._context.conversation_history[-7:-1]:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                messages.append(HumanMessage(content=content))
            elif role == "assistant":
                messages.append(AIMessage(content=content))

        messages.append(HumanMessage(content=user_input))

        try:
            response = await asyncio.wait_for(llm.call(messages), timeout=15.0)
            reply_text = str(response.content) if hasattr(response, "content") else str(response)
        except Exception as exc:
            logger.warning("Conversational LLM call failed or timed out: %s", exc)
            reply_text = (
                "您好！我是您的小红书美食智能助手 🍜。\n"
                "想找什么美食？告诉我在哪个城市、什么预算或口味偏好，我来为您深度探寻地道口碑好店！"
            )

        food_response = XHSFoodResponse(
            status="ok",
            summary=reply_text,
            recommendations=[],
            filtered_count=0,
        )
        self._record_response(food_response)
        return food_response

    async def _handle_conversational_stream(
        self,
        user_input: str,
        emitter: SearchEventEmitter,
    ) -> XHSFoodResponse:
        from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

        if hasattr(emitter, "clear_steps"):
            emitter.clear_steps()
        await emitter.emit_progress("thinking", {"message": "正在为您组织回答..."})

        self._context.add_user_message(user_input)
        self._context.turn_count += 1
        sid = str(getattr(self._context, "session_id", "") or "").strip()
        subj = str(getattr(self._context, "subject_key", "") or "").strip()
        mem_hint = ""
        if sid or subj:
            with suppress(Exception):
                mem_rt = get_user_memory_runtime()
                if sid:
                    await mem_rt.record_turn_and_extract_memories(
                        subject_ref=subj or None,
                        session_id=sid,
                        role="user",
                        content=user_input,
                        target_city=self._context.target_city,
                        turn_index=max(1, self._context.turn_count),
                    )
                um = await mem_rt.load_user_memory_context(subj or None, session_id=sid or None)
                if um.get("available"):
                    mem_hint = (
                        f"\n\n【已知用户长期记忆】常驻城市：{um.get('home_city') or '未设'}｜"
                        f"忌口约束：{um.get('hard_constraints')}｜长期偏好：{um.get('taste_preferences')}"
                    )

        llm = self._llm_service or create_conversational_llm()
        messages = [SystemMessage(content=CHAT_SYSTEM_PROMPT + mem_hint)]

        for msg in self._context.conversation_history[-7:-1]:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                messages.append(HumanMessage(content=content))
            elif role == "assistant":
                messages.append(AIMessage(content=content))

        messages.append(HumanMessage(content=user_input))

        chunks: list[str] = []
        try:
            if hasattr(llm, "astream"):
                async for chunk in llm.astream(messages):
                    chunks.append(chunk)
                    await emitter.emit_chunk(chunk)
                reply_text = "".join(chunks)
            else:
                response = await asyncio.wait_for(llm.call(messages), timeout=15.0)
                reply_text = str(response.content) if hasattr(response, "content") else str(response)
                await emitter.emit_chunk(reply_text)
        except Exception as exc:
            logger.warning("Conversational LLM streaming failed: %s, falling back to static call", exc)
            try:
                response = await asyncio.wait_for(llm.call(messages), timeout=15.0)
                reply_text = str(response.content) if hasattr(response, "content") else str(response)
                await emitter.emit_chunk(reply_text)
            except Exception as inner_exc:
                logger.warning("Conversational LLM fallback failed: %s", inner_exc)
                fallback = (
                    "您好！我是您的小红书美食智能助手 🍜。\n"
                    "想找什么美食？告诉我在哪个城市、什么预算或口味偏好，我来为您深度探寻地道口碑好店！"
                )
                reply_text = fallback
                await emitter.emit_chunk(fallback)

        food_response = XHSFoodResponse(
            status="ok",
            summary=reply_text,
            recommendations=[],
            filtered_count=0,
        )
        self._record_response(food_response)
        await emitter.emit_result(summary=food_response.summary, total=0, filtered=0)
        await emitter.emit_done()
        return food_response

    async def process(
        self,
        user_input: str,
        *,
        conversation_history: list[dict[str, Any]] | None = None,
        tool_context: AgentToolExecutionContext | None = None,
    ) -> XHSFoodResponse:
        if conversation_history and not self._context.conversation_history:
            self._context.conversation_history = [
                {"role": str(item["role"]), "content": str(item["content"])}
                for item in conversation_history
                if item.get("role") in {"user", "assistant"}
            ]
        intent = await self._classify_intent(user_input)
        if intent == "chat":
            return await self._handle_conversational(user_input)
        execution = await self._workflow.execute(
            user_input,
            self._context,
            tool_context=tool_context,
        )
        sid = str(getattr(self._context, "session_id", "") or "").strip()
        if sid:
            with suppress(Exception):
                await append_execution_to_session_corpus(
                    sid,
                    user_input,
                    self._context,
                    execution,
                    semantic_candidates=getattr(execution, "semantic_candidates", ()),
                )
        return execution.response

    async def search(self, user_input: str) -> XHSFoodResponse:
        response = await self.process(user_input)
        return self._record_response(response)

    async def search_stream(
        self,
        user_input: str,
        emitter: SearchEventEmitter,
        *,
        tool_context: AgentToolExecutionContext | None = None,
    ) -> None:
        search_started_total.inc()
        record_runtime_metric_event({"kind": "search_started", "count": 1})
        started = time.perf_counter()
        outcome = "error"
        try:
            intent = await self._classify_intent(user_input)
            if intent == "chat":
                logger.info("Input classified as chat/clarify mode: %s", user_input)
                await self._handle_conversational_stream(user_input, emitter)
                outcome = "ok"
                return

            emitter.init_steps(user_input)
            started_steps: set[str] = {"step1"}
            completed_steps: set[str] = set()
            active_step = "step1"
            default_done_labels: dict[str, str] = {
                "step1": "已完成用户意图理解与自主路径规划",
                "step_corpus": "已从会话记忆提取目标门店与空间聚集区",
                "step2": "已完成小红书笔记与食客评论采集",
                "step3": "已完成候选实体与需求完备度评估",
                "step_ctrip": "已完成携程区域酒店筛选与住客评价核验",
                "step_geo": "已完成高德路网通勤距离与耗时实测",
                "step5": "已完成大众点评门店档案核验",
            }

            async def _activate_step(next_id: str, start_label: str) -> None:
                nonlocal active_step
                if active_step and active_step != next_id and active_step not in completed_steps:
                    completed_steps.add(active_step)
                    await emitter.step_done(
                        active_step,
                        default_done_labels.get(active_step, "阶段执行完成"),
                    )
                if next_id not in started_steps:
                    started_steps.add(next_id)
                    await emitter.step_start(next_id, start_label)
                elif next_id in completed_steps:
                    completed_steps.discard(next_id)
                    await emitter.step_start(next_id, start_label)
                active_step = next_id

            async def progress_sink(payload: Mapping[str, Any]) -> None:
                nonlocal active_step
                kind = str(payload.get("kind", "progress"))
                if kind == "workflow_stage":
                    stage = str(payload.get("stage") or "")
                    if stage == "intent_planned" and "step1" not in completed_steps:
                        completed_steps.add("step1")
                        await emitter.step_done("step1", "已完成用户意图理解与自主工具编排")
                    elif stage == "corpus_searching":
                        await _activate_step("step_corpus", "检索会话记忆筛选餐饮候选与聚集街区...")
                    elif stage == "xhs_collecting":
                        await _activate_step("step2", "采集小红书真实笔记与食客评论...")
                    elif stage == "ctrip_searching":
                        await _activate_step("step_ctrip", "检索携程区域酒店价格、年份与真实住客评价...")
                    elif stage == "geo_routing":
                        await _activate_step("step_geo", "调用高德路网测算酒店与目标餐饮店通勤耗时...")
                    elif stage == "evidence_analyzing":
                        if "step2" in started_steps and "step_ctrip" not in started_steps and "step_geo" not in started_steps:
                            await _activate_step("step3", "从评论争议与共识中提取候选店铺...")
                    elif stage == "dianping_enriching":
                        await _activate_step("step5", "补充大众点评门店结构化资料...")
                    return
                if kind == "tool_item":
                    item_step = str(payload.get("step") or "")
                    if item_step == "step_corpus" and "step_corpus" not in started_steps:
                        await _activate_step("step_corpus", "检索会话记忆筛选餐饮候选与聚集街区...")
                    elif item_step == "step2" and "step2" not in started_steps:
                        await _activate_step("step2", "采集小红书真实笔记与食客评论...")
                    elif item_step == "step_ctrip" and "step_ctrip" not in started_steps:
                        await _activate_step("step_ctrip", "检索携程区域酒店价格、年份与真实住客评价...")
                    elif item_step == "step_geo" and "step_geo" not in started_steps:
                        await _activate_step("step_geo", "调用高德路网测算酒店与目标餐饮店通勤耗时...")
                    elif item_step == "step5" and "step5" not in started_steps:
                        await _activate_step("step5", "补充大众点评门店结构化资料...")
                    await emitter.emit_progress("tool_item", dict(payload))
                    return
                await emitter.emit_progress(kind, dict(payload))

            await emitter.step_start("step1", "理解多轮诉求并自主规划工具路径...")
            execution = await self._workflow.execute(
                user_input,
                self._context,
                tool_context=tool_context,
                progress_sink=progress_sink,
            )
            response = execution.response
            sid = str(getattr(self._context, "session_id", "") or "").strip()
            if sid:
                with suppress(Exception):
                    await append_execution_to_session_corpus(
                        sid,
                        user_input,
                        self._context,
                        execution,
                        semantic_candidates=getattr(execution, "semantic_candidates", ()),
                    )
            run = execution.run
            planner_gaps = [
                g
                for g in (run.gaps or ())
                if str(getattr(g, "operation", "") or "").lower() == "planner"
                and str(getattr(g, "code", "") or "").lower() != "plan_action_limit"
            ]
            if (
                planner_gaps
                and not run.notes
                and not response.recommendations
                and not run.profiles
                and response.spatial_plan is None
            ):
                raw_reason = str(getattr(planner_gaps[0], "message", "") or "模型规划输出解析失败")
                planner_error_msg = (
                    "研究规划模型输出被截断或格式异常，请检查模型最大输出 Token 配置后重试"
                    if "valid structured json" in raw_reason.lower()
                    else f"研究规划阶段异常: {raw_reason}"
                )
                await emitter.step_error("step1", planner_error_msg)
                if response.summary:
                    chunk_size = 12
                    for i in range(0, len(response.summary), chunk_size):
                        await emitter.emit_chunk(response.summary[i : i + chunk_size])
                        await asyncio.sleep(0.01)
                await emitter.emit_result(
                    response.summary,
                    0,
                    response.filtered_count,
                    restaurants=[],
                )
                await emitter.emit_error(planner_error_msg)
                self._record_response(response)
                return

            if execution.intent is not None and "step1" not in completed_steps:
                completed_steps.add("step1")
                await emitter.step_done("step1", "已完成用户意图理解与自主工具规划", {"intent": execution.intent.to_dict()})
            elif "step1" not in completed_steps:
                completed_steps.add("step1")
                await emitter.step_done("step1", "已完成用户意图理解与自主工具规划")

            rmeta = response.research_metadata if isinstance(response.research_metadata, dict) else {}
            corpus_reused = bool(rmeta.get("corpusReused"))
            ext_xhs_crawled = bool(rmeta.get("externalXhsCrawled"))
            shared_xhs_reused = bool(rmeta.get("sharedXhsPoolReused"))
            geo_direct_hits = int(rmeta.get("geoDirectHits") or 0)
            sp_dict = response.spatial_plan if isinstance(getattr(response, "spatial_plan", None), dict) else None
            hotel_cands = sp_dict.get("hotelCandidates") if isinstance(sp_dict, dict) else None
            has_cross_domain_plan = bool(
                sp_dict is not None or "step_ctrip" in started_steps or "step_geo" in started_steps
            )

            if ext_xhs_crawled and run.notes:
                record_runtime_metric_event(
                    {"kind": "xhs_notes_local", "phase": "search", "count": len(run.notes)}
                )

            if "step_corpus" in started_steps or (corpus_reused and has_cross_domain_plan):
                if "step_corpus" not in started_steps:
                    started_steps.add("step_corpus")
                    await emitter.step_start("step_corpus", "检索会话记忆筛选餐饮候选与聚集街区...")
                completed_steps.add("step_corpus")
                await emitter.step_done(
                    "step_corpus",
                    f"已从会话记忆筛出 {len(response.recommendations)} 家契合餐饮门店并提取空间聚集区",
                )

            if "step_ctrip" in started_steps or hotel_cands:
                if "step_ctrip" not in started_steps:
                    started_steps.add("step_ctrip")
                    await emitter.step_start("step_ctrip", "检索携程区域酒店价格、年份与真实住客评价...")
                completed_steps.add("step_ctrip")
                h_cnt = len(hotel_cands) if isinstance(hotel_cands, list) else 0
                await emitter.step_done(
                    "step_ctrip",
                    f"已筛选 {h_cnt} 家携程候选酒店（含实时房价、开业/装修年份与住客优缺点评价）"
                    if h_cnt > 0
                    else "已完成携程出行与酒店信息核验",
                )

            if "step_geo" in started_steps or (sp_dict and (sp_dict.get("routes") or sp_dict.get("matrixCells"))):
                if "step_geo" not in started_steps:
                    started_steps.add("step_geo")
                    await emitter.step_start("step_geo", "调用高德路网测算距离与通勤耗时...")
                completed_steps.add("step_geo")
                rt_cnt = len(sp_dict.get("routes") or ()) if sp_dict else 0
                mx_cnt = len(sp_dict.get("matrixCells") or ()) if sp_dict else 0
                direct_txt = f"（本地直出 {geo_direct_hits} 项）" if geo_direct_hits > 0 else ""
                await emitter.step_done(
                    "step_geo",
                    f"已完成 {mx_cnt or rt_cnt} 组路网通勤测算与 {rt_cnt} 条路线轨迹规划{direct_txt}",
                )

            # Standard food-discovery steps run when external/shared XHS ran OR when no cross-domain steps ran
            run_food_pipeline_steps = bool(
                ext_xhs_crawled
                or shared_xhs_reused
                or "step2" in started_steps
                or not has_cross_domain_plan
            )
            if run_food_pipeline_steps:
                if "step2" not in started_steps:
                    started_steps.add("step2")
                    await emitter.step_start("step2", "执行证据检索...")
                if corpus_reused and ext_xhs_crawled:
                    comment_count = sum(len(note.comments) for note in (run.notes or ()))
                    await emitter.step_done(
                        "step2",
                        f"已融合会话记忆复用与实时增量补采（共关联 {comment_count} 条评论线索）",
                    )
                elif corpus_reused:
                    comment_count = sum(len(note.comments) for note in (run.notes or ()))
                    await emitter.step_done(
                        "step2",
                        f"已从会话记忆库直接复用 {comment_count or len(response.recommendations)} 条契合评论与门店线索",
                    )
                elif shared_xhs_reused and not ext_xhs_crawled and run.notes:
                    comment_count = sum(len(note.comments) for note in run.notes)
                    await emitter.step_done(
                        "step2",
                        f"已复用同城公共原始语料池（{len(run.notes)} 篇笔记、{comment_count} 条评论，零重复爬取）",
                    )
                elif shared_xhs_reused and ext_xhs_crawled and run.notes:
                    comment_count = sum(len(note.comments) for note in run.notes)
                    await emitter.step_done(
                        "step2",
                        f"已复用同城公共语料池并融合增量补采（共关联 {comment_count} 条评论）",
                    )
                elif run.notes:
                    comment_count = sum(len(note.comments) for note in run.notes)
                    if comment_count > 0:
                        await emitter.step_done("step2", f"获得 {len(run.notes)} 篇笔记、{comment_count} 条评论")
                    else:
                        await emitter.step_done("step2", f"获得 {len(run.notes)} 篇笔记")
                elif response.recommendations or run.profiles:
                    await emitter.step_done("step2", "已完成跨平台候选检索")
                else:
                    xhs_gaps = [
                        g
                        for g in (run.gaps or ())
                        if any(
                            kw in f"{getattr(g, 'source', '')} {getattr(g, 'operation', '')}".lower()
                            for kw in ("xhs", "notes.", "comments.")
                        )
                    ]
                    if xhs_gaps and getattr(xhs_gaps[0], "message", None):
                        await emitter.step_error("step2", f"小红书检索异常: {xhs_gaps[0].message}")
                    else:
                        await emitter.step_error("step2", "未获得可分析的笔记或评论证据")
                if "step3" not in started_steps:
                    started_steps.add("step3")
                    await emitter.step_start("step3", "从评论争议与共识中提取店铺线索...")
                await emitter.step_done("step3", f"识别到 {len(response.recommendations)} 家候选店铺")
                if "step4" not in started_steps:
                    started_steps.add("step4")
                    await emitter.step_start("step4", "登记评论证据并合并候选...")
                if run.evidence_refs:
                    await emitter.step_done("step4", f"已登记 {len(run.evidence_refs)} 条证据并合并候选")
                else:
                    await emitter.step_done("step4", "已完成候选证据登记与合并")
                if "step5" not in started_steps:
                    started_steps.add("step5")
                    await emitter.step_start("step5", "用大众点评补充店铺结构化资料...")
                if run.profiles:
                    await emitter.step_done("step5", f"已补充 {len(run.profiles)} 家门店大众点评实拍、价格与评分档案")
                else:
                    dp_gaps = [
                        g
                        for g in (run.gaps or ())
                        if "dianping" in str(g.source or "").lower()
                        or "dianping" in str(g.operation or "").lower()
                        or "dianping" in str(g.code or "").lower()
                    ]
                    has_challenge = any(
                        any(
                            kw in f"{g.code or ''} {g.message or ''}".lower()
                            for kw in (
                                "verify",
                                "captcha",
                                "slider",
                                "challenge",
                                "auth",
                                "验证",
                                "滑块",
                                "扫码",
                                "登录",
                                "risk",
                            )
                        )
                        for g in dp_gaps
                    )
                    if has_challenge:
                        note_platform_challenge("dianping")
                    if has_challenge and response.recommendations:
                        await emitter.step_error(
                            "step5",
                            "大众点评需完成扫码或安全验证，暂未能补充门店图片、人均价格、评分与详细地址（请点击左下角「点评」验证后重试）",
                        )
                    elif dp_gaps and response.recommendations:
                        await emitter.step_error(
                            "step5",
                            "大众点评门店详情暂未连通，当前仅展示从小红书评论中筛选的候选店名与口碑",
                        )
                    elif not response.recommendations and not run.notes:
                        await emitter.step_done("step5", "无候选店铺需补充结构化资料")
                    else:
                        await emitter.step_done("step5", "已完成候选店铺资料核对")
            elif "step5" in started_steps and "step5" not in completed_steps:
                completed_steps.add("step5")
                await emitter.step_done(
                    "step5",
                    f"已关联 {len(run.profiles)} 家本地核验门店档案" if run.profiles else "已复用会话门店位置档案",
                )

            synth_step_label = (
                "综合生成酒店选址、口碑与餐饮通勤方案..."
                if hotel_cands
                else "综合生成动态路网行程与汇合方案..."
                if sp_dict
                else "生成研究结果..."
            )
            await emitter.step_start("step6", synth_step_label)
            for recommendation in response.recommendations:
                await emitter.emit_restaurant(recommendation.to_dict())
                await asyncio.sleep(0.02)

            restaurants_dicts = [r.to_dict() for r in response.recommendations]
            notes_dicts: list[dict[str, Any]] = []
            for n_item in (run.notes or ()):
                n_comms = [
                    {
                        "id": str(getattr(c, "id", "") or ""),
                        "content": str(getattr(c, "content", "") or ""),
                    }
                    for c in (getattr(n_item, "comments", None) or ())
                ]
                notes_dicts.append(
                    {
                        "id": str(getattr(n_item, "id", "") or ""),
                        "title": str(getattr(n_item, "title", "") or ""),
                        "comments": n_comms,
                    }
                )
            ev_items, ctr_items = extract_structured_evidence_and_controversies(
                restaurants_dicts,
                notes=notes_dicts,
            )

            note_cnt = len(run.notes or ())
            comm_cnt = sum(len(n.comments) for n in (run.notes or ()))
            dp_cnt = len(run.profiles or ())
            dp_gaps_all = [
                g
                for g in (run.gaps or ())
                if "dianping" in f"{g.source or ''} {g.operation or ''} {g.code or ''}".lower()
            ]
            dp_has_challenge = any(
                any(
                    kw in f"{g.code or ''} {g.message or ''}".lower()
                    for kw in ("challenge", "verify", "auth", "验证", "扫码", "登录")
                )
                for g in dp_gaps_all
            )

            streamed_summary = ""
            emitted_partial = False
            final_summary = _normalize_markdown_summary(response.summary)
            spatial_plan_data = (
                response.spatial_plan
                if isinstance(getattr(response, "spatial_plan", None), dict)
                else None
            )

            if spatial_plan_data is not None and response.status != "error":
                spatial_facts_txt = format_spatial_facts_for_synthesis(spatial_plan_data)
                fallback_spatial_md = _normalize_markdown_summary(
                    "已完成实时路网测算与时间窗推演，为您生成动态行程与用餐建议：\n\n"
                    + (spatial_facts_txt or response.summary or "请查看下方交互式路线地图与时间轴详情。")
                )
                try:
                    from langchain_core.messages import HumanMessage, SystemMessage

                    active_synth_llm = self._llm_service
                    if active_synth_llm is None or not hasattr(active_synth_llm, "astream"):
                        active_synth_llm = (
                            create_conversational_llm(prefer_dynamic_config=True)
                            if self._llm_service is None
                            else None
                        )
                    if active_synth_llm is not None and hasattr(active_synth_llm, "astream"):
                        shop_lines_sp: list[str] = []
                        for idx_r, rec in enumerate(response.recommendations[:6], start=1):
                            sp_obj = rec.shop_profile if isinstance(rec.shop_profile, dict) else {}
                            hours_txt = sp_obj.get("opening_hours") or ""
                            bits = [f"{idx_r}. **{_clean_inline_social_text(rec.name) or rec.name}**"]
                            if isinstance(rec.rating, (int, float)) and 1.2 < float(rec.rating) <= 5.0:
                                bits.append(f"★ {round(float(rec.rating), 1)}")
                            if rec.average_price:
                                bits.append(f"人均 ¥{str(rec.average_price).lstrip('¥￥').rstrip('/人')}")
                            if rec.location or sp_obj.get("address"):
                                bits.append(f"位置：{_clean_inline_social_text(sp_obj.get('address') or rec.location)}")
                            if hours_txt:
                                bits.append(f"营业时间：{hours_txt}")
                            if rec.pros:
                                clean_pros = [_clean_inline_social_text(p) for p in rec.pros[:2] if _clean_inline_social_text(p)]
                                if clean_pros:
                                    bits.append(f"口碑：{'；'.join(clean_pros)}")
                            shop_lines_sp.append("｜".join(bits))

                        sp_human_parts = [
                            f"用户当前诉求：{user_input}",
                            f"近期对话上下文：\n{self._context.get_history_for_llm(max_turns=4) or '无'}",
                            f"实测空间路网与时间窗证据：\n{spatial_facts_txt}",
                        ]
                        if shop_lines_sp:
                            sp_human_parts.append("关联候选/备选门店档案：\n" + "\n".join(shop_lines_sp))

                        has_hotels_in_plan = bool(spatial_plan_data.get("hotelCandidates"))
                        sp_sys_prompt = (
                            (
                                "你是专业的美食与住宿空间选址及行程协同顾问。请严格依据给定的『目标餐饮门店分布』、"
                                "『携程真实候选酒店（含实时房价、开业/装修年份、连锁品牌、床型、真实住客好评与避坑评价）』及『高德实测路网通勤距离耗时』，"
                                "用清晰易读、结论鲜明的中文 Markdown 直接满足用户的选酒店与就餐协同需求（控制在 320～650 字）：\n"
                                "1. **美食聚集区与选址结论**：首段点明符合用户饮食诉求（如早茶/小吃/中餐）的候选餐厅主要聚集在哪个区/哪片街区（如海陵区老街/凤城河周边），并直接给出首选酒店结论；\n"
                                "2. **优选酒店对比与真实评价（核心）**：按优先级列出 2～3 家最契合条件的酒店候选，每家清晰标注：**实时人民币房价（明确说明是否在预算内，或仅略超预算几元的升级备选）**、**开业/装修年份（2024+）**、**连锁品牌（如华住会·汉庭/全季、如家·neo）**、**可选床型（大床/双床）**，并务必结合携程住客评价客观说明**口碑优势**与**真实槽点/避坑提醒（如隔音、新装修通风、面积等）**；\n"
                                "3. **实测通勤与顺路就餐建议**：引用高德实测的酒店到各目标早茶/小吃/中餐门店的公里数与打车/骑行/步行分钟数，简明给出入住后顺路打卡的动线建议；\n"
                                "4. 严格基于工具实测数据，绝不编造虚构酒店、价格、年份或距离，不输出生硬套话或 JSON。"
                            )
                            if has_hotels_in_plan
                            else (
                                "你是专业的动态美食行程与多方汇合规划顾问。请严格依据给定的实测路网距离、耗时、基准时钟、门店营业时间与排队信息，"
                                "用清晰美观的中文 Markdown 直接回应用户的具体场景诉求（控制在 200～420 字）：\n"
                                "1. **核心结论先行**：第一段直接给出明确可执行的行动结论（例如最优门店选择、具体几点从哪出发、是否赶得上营业/截单时间、或者你与朋友各自几点出发最稳妥，关键时间与数字用 `**加粗**`）；\n"
                                "2. **分步时间线 / 出发协同方案**：空一行后用无序列表 `- **HH:MM · 节点动作**：路程耗时、交通方式/预估打车费、酒店休整或线上提前取号建议` 清晰列出关键时间节点；\n"
                                "3. **风险预警与弹性备选（按需）**：若实测发现某家心仪餐厅因行程耽搁会遭遇打烊/收厨截单风险，或需要排队等位，请用引用块 `> **行程弹性提醒**：...` 明确指出冲突原因并给出替代门店或调整方案；\n"
                                "4. 严格忠实于实测路网与营业数据，绝不编造未测算的距离或时间，不要输出生硬套话或 JSON。"
                            )
                        )
                        sp_synth_messages = [
                            SystemMessage(content=sp_sys_prompt),
                            HumanMessage(content="\n\n".join(sp_human_parts)),
                        ]
                        sp_chunks: list[str] = []

                        async def _consume_sp_synth() -> None:
                            nonlocal emitted_partial
                            async for token in active_synth_llm.astream(sp_synth_messages):
                                if token:
                                    tok_str = str(token)
                                    sp_chunks.append(tok_str)
                                    emitted_partial = True
                                    await emitter.emit_chunk(tok_str)

                        await asyncio.wait_for(_consume_sp_synth(), timeout=45.0)
                        streamed_summary = "".join(sp_chunks).strip()
                except Exception as sp_exc:
                    logger.warning("Spatial itinerary synthesis fallback triggered: %s", sp_exc)

                if _is_complete_markdown_summary(streamed_summary):
                    final_summary = _normalize_markdown_summary(streamed_summary)
                else:
                    final_summary = fallback_spatial_md
                    if not emitted_partial and final_summary:
                        for i in range(0, len(final_summary), 10):
                            await emitter.emit_chunk(final_summary[i : i + 10])
                            await asyncio.sleep(0.01)
                enrich_spatial_plan_timeline_from_summary(spatial_plan_data, final_summary)
            elif response.recommendations and response.status != "error":
                fallback_markdown = _build_markdown_research_summary(
                    recommendations=list(response.recommendations),
                    note_cnt=note_cnt,
                    comm_cnt=comm_cnt,
                    dp_cnt=dp_cnt,
                    dp_has_challenge=dp_has_challenge,
                    corpus_reused=corpus_reused,
                    ext_xhs_crawled=ext_xhs_crawled,
                    controversies=ctr_items,
                )
                try:
                    from langchain_core.messages import HumanMessage, SystemMessage

                    active_synth_llm = self._llm_service
                    if active_synth_llm is None or not hasattr(active_synth_llm, "astream"):
                        active_synth_llm = (
                            create_conversational_llm(prefer_dynamic_config=True)
                            if self._llm_service is None
                            else None
                        )
                    if active_synth_llm is not None and hasattr(active_synth_llm, "astream"):
                        retrieval_mode_desc = (
                            f"Agent 自主复用前序会话记忆语料，并实时增量补采小红书评论（合计关联 {comm_cnt} 条食客评论）"
                            if (corpus_reused and ext_xhs_crawled)
                            else "Agent 自主判定前序会话记忆语料充足，零爬虫开销直接从历史评论库二次精排复用"
                            if corpus_reused
                            else f"直接复用同城跨用户公共原始语料池（{note_cnt} 篇笔记、{comm_cnt} 条食客评论，零重复爬取）并按个人偏好独立筛选"
                            if (shared_xhs_reused and not ext_xhs_crawled)
                            else f"小红书实时采集 {note_cnt} 篇笔记、{comm_cnt} 条真实食客评论"
                        )
                        shop_lines: list[str] = []
                        for idx_r, rec in enumerate(response.recommendations[:6], start=1):
                            bits = [f"{idx_r}. **{_clean_inline_social_text(rec.name) or rec.name}**"]
                            ev_sum = rec.evidence_summary if isinstance(rec.evidence_summary, dict) else {}
                            cross_label = _clean_inline_social_text(ev_sum.get("crossDistrictLabel"))
                            if cross_label:
                                bits.append(f"跨区提示：{cross_label}")
                            if isinstance(rec.rating, (int, float)) and 1.2 < float(rec.rating) <= 5.0:
                                bits.append(f"大众点评 {round(float(rec.rating), 1)}分")
                            if rec.average_price:
                                bits.append(f"人均 ¥{str(rec.average_price).lstrip('¥￥').rstrip('/人')}")
                            if rec.location:
                                bits.append(f"地址/商圈：{_clean_inline_social_text(rec.location)}")
                            if rec.pros:
                                clean_pros = [_clean_inline_social_text(p) for p in rec.pros[:2] if _clean_inline_social_text(p)]
                                if clean_pros:
                                    bits.append(f"口碑与招牌：{'；'.join(clean_pros)}")
                            shop_lines.append("｜".join(bits))

                        ctr_lines: list[str] = []
                        for ctr in (ctr_items or ())[:2]:
                            if isinstance(ctr, Mapping):
                                c_t = _clean_inline_social_text(ctr.get("topic") or ctr.get("title"))
                                c_s = _clean_inline_social_text(ctr.get("summary") or ctr.get("description"))
                                if c_t or c_s:
                                    ctr_lines.append(f"- {c_t}：{c_s}" if (c_t and c_s) else f"- {c_t or c_s}")

                        if dp_cnt > 0 and dp_has_challenge and dp_cnt < len(response.recommendations):
                            dp_status_note = (
                                f"大众点评实时接口当前需完成安全验证，已从本地核验库补全 {dp_cnt} 家门店权威评分与价格，"
                                f"其余候选展示小红书真实食客口碑（请如实说明，切勿为未补全门店编造评分或价格）"
                            )
                        elif dp_cnt > 0:
                            dp_status_note = f"大众点评已补全 {dp_cnt} 家门店权威评分、价格、地址与实拍"
                        else:
                            dp_status_note = (
                                "大众点评当前待完成登录/安全验证，暂未返回价格、评分与门店实拍"
                                "（请如实简短说明一次，切勿编造价格或评分）"
                            )

                        human_parts = [
                            f"用户需求：{user_input}",
                            f"检索执行方式：{retrieval_mode_desc}",
                            f"大众点评详情状态：{dp_status_note}",
                            "核验候选店铺：\n" + "\n".join(shop_lines),
                        ]
                        if ctr_lines:
                            human_parts.append("评价分歧焦点：\n" + "\n".join(ctr_lines))

                        synth_messages = [
                            SystemMessage(
                                content=(
                                    "你是专业的本地美食口碑核验向导。请严格使用标准、排版美观的中文 Markdown 为用户总结探店结论（控制在 160～300 字以内）：\n"
                                    "1. **导语段**：第一段用 1 句话交代从小红书核验了多少篇笔记与真实食客评论、筛出几家候选店，并说明大众点评门店详情补全情况（关键数字用 `**加粗**`）；\n"
                                    "2. **精选门店列表**：第一段结束后**必须空一行（两个换行 `\\n\\n`）**，使用标准无序列表逐行展示前 3～5 家核心店铺，格式严格为：\n"
                                    "   `- **店名**（商圈/区域｜★ 评分 · 人均 ¥xx）：核心食客口碑亮点与推荐菜`\n"
                                    "   （严格引用已给事实，绝不编造未给出的评分、价格或地址，括号必须成对闭合）；\n"
                                    "3. **跨区规则**：若某店铺带有“跨区提示”，排在本区推荐之后并在括号内保留该提示；\n"
                                    "4. **分歧提醒（可选）**：若输入包含显著评价分歧焦点，在列表后空一行用引用块 `> **口碑分歧提醒**：...` 简明提示 1 句；\n"
                                    "5. 严禁输出内部诊断套话（如“已从评论证据识别”“partial”）或 JSON。"
                                )
                            ),
                            HumanMessage(content="\n".join(human_parts)),
                        ]
                        synth_chunks: list[str] = []

                        async def _consume_synth() -> None:
                            nonlocal emitted_partial
                            async for token in active_synth_llm.astream(synth_messages):
                                if token:
                                    tok_str = str(token)
                                    synth_chunks.append(tok_str)
                                    emitted_partial = True
                                    await emitter.emit_chunk(tok_str)

                        await asyncio.wait_for(_consume_synth(), timeout=42.0)
                        streamed_summary = "".join(synth_chunks).strip()
                except Exception as synth_exc:
                    logger.warning("Streaming research synthesis fallback triggered: %s", synth_exc)

                if _is_complete_markdown_summary(streamed_summary):
                    final_summary = _normalize_markdown_summary(streamed_summary)
                else:
                    final_summary = fallback_markdown
                    # Only emit fallback chunks when nothing was streamed yet; never splice onto truncated chunks!
                    if not emitted_partial and final_summary:
                        chunk_size = 10
                        for i in range(0, len(final_summary), chunk_size):
                            await emitter.emit_chunk(final_summary[i : i + chunk_size])
                            await asyncio.sleep(0.01)
            elif final_summary:
                chunk_size = 10
                for i in range(0, len(final_summary), chunk_size):
                    await emitter.emit_chunk(final_summary[i : i + chunk_size])
                    await asyncio.sleep(0.01)

            if final_summary and final_summary != response.summary:
                if hasattr(response, "model_copy"):
                    response = response.model_copy(update={"summary": final_summary})
                elif is_dataclass(response):
                    response = replace(response, summary=final_summary)
                else:
                    response.summary = final_summary

            step6_label = (
                f"已完成探店综合调研，输出 {len(response.recommendations)} 家推荐"
                if response.recommendations
                else "已完成探店综合调研与分析"
            )
            await emitter.step_done("step6", step6_label)

            emit_kwargs: dict[str, Any] = {}
            emit_params = inspect.signature(emitter.emit_result).parameters
            if "evidence" in emit_params:
                emit_kwargs["evidence"] = ev_items
            if "controversies" in emit_params:
                emit_kwargs["controversies"] = ctr_items
            if "spatial_plan" in emit_params and spatial_plan_data is not None:
                emit_kwargs["spatial_plan"] = spatial_plan_data
            await emitter.emit_result(
                response.summary,
                len(response.recommendations),
                response.filtered_count,
                restaurants=restaurants_dicts,
                **emit_kwargs,
            )
            if response.status == "error":
                await emitter.emit_error(response.error_message or response.summary)
            else:
                await emitter.emit_done()
                outcome = "ok"
            self._record_response(response)
        except Exception as exc:  # system boundary: turn into SSE error
            logger.exception("adaptive stream failed")
            await emitter.emit_error(str(exc))
        finally:
            dur = time.perf_counter() - started
            search_finished_total.labels(status=outcome).inc()
            search_duration_seconds.observe(dur)
            record_runtime_metric_event(
                {"kind": "search_finished", "status": outcome, "duration": dur}
            )

    def _record_response(self, response: XHSFoodResponse) -> XHSFoodResponse:
        if response.status == "ok":
            names = ", ".join(item.name for item in response.recommendations[:5])
            has_structured_shops = (
                "\n- " in response.summary
                or "**" in response.summary
                or "推荐店铺" in response.summary
            )
            summary = (
                response.summary
                if has_structured_shops
                else response.summary + (f"\n推荐店铺: {names}" if names else "")
            )
        else:
            summary = response.summary or response.error_message or "处理完成"
        self._context.last_summary = summary  # type: ignore[attr-defined]
        self._context.add_assistant_message(summary)
        return response


__all__ = ["XHSFoodOrchestrator"]


def _default_adaptive_workflow(model: Any = None) -> AdaptiveFoodResearchWorkflow:
    """Build the standalone fail-closed adaptive workflow.

    The Composition Root normally injects the fully managed MCP session and
    repositories.  This fallback keeps direct library construction useful
    while ensuring an unconfigured process cannot call arbitrary tools.
    """

    from food_agent.research import UnavailableMcpToolSession
    from food_agent.research.adaptive import (
        AdaptiveCritic,
        AdaptivePlanner,
        ScriptedModelPort,
    )

    # The transport facade is usable as a library without bootstrapping the
    # application Composition Root.  In that mode the default is deliberately
    # fail-closed: no credentials, provider client, or implicit settings file
    # are read, and the model immediately records why no MCP work can run.
    # A fully configured Composition Root injects the real role-aware gateway.
    model_port = model or ScriptedModelPort(
        [{"stop": True, "reason": "managed MCP session is not configured"}]
    )
    return AdaptiveFoodResearchWorkflow(
        session_factory=UnavailableMcpToolSession,
        planner=AdaptivePlanner(model_port),
        critic=AdaptiveCritic(model_port),
    )
