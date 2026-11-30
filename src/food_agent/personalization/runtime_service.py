"""Pure personalization extraction rules and contract-delegating runtime facade.

Infrastructure wiring (PostgreSQL, hot-state session windows, legacy user storage)
is owned by ``food_agent.composition.memory_runtime`` and bound via
``food_agent.contracts``. This module imports only ``contracts`` and
``personalization`` to strictly honor architectural layer boundaries.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from food_agent.contracts import (
    FeedbackAction,
    SourceCall,
    USER_MEMORY_CAPABILITIES,
    UserMemoryRuntimePort,
    build_user_memory_tool_descriptors,
    canonical_subject_id,
    get_user_memory_runtime,
)

POLICY_VERSION = "memory-policy/v1"


def _extract_city_stem_from_place(raw_loc: str) -> str:
    """Derive clean city/region name directly from user's home location phrase without a city whitelist."""
    loc = re.sub(r"^[\u4e00-\u9fa5]{2,4}(?:省|自治区)", "", (raw_loc or "").strip()).strip()
    if not loc:
        return ""
    m_pref = re.match(r"^([\u4e00-\u9fa5]{2,5}?)(?:市|州|盟)", loc)
    if m_pref:
        return m_pref.group(1)
    # Strip trailing district/park/county/town suffix when prefixed by a >=2-char city name (e.g. '苏州工业园区' -> '苏州', '嘉兴南湖区' -> '嘉兴')
    m_sub = re.match(
        r"^([\u4e00-\u9fa5]{2,4}?)(?:工业园区|高新区|经开区|新区|园区|[\u4e00-\u9fa5]{1,3}(?:区|县|镇|街道|湾|湖|路))$",
        loc,
    )
    if m_sub:
        return m_sub.group(1)
    return loc.removesuffix("市")

_HARD_DIETARY_RULES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("no_cilantro", ("不吃香菜", "不要香菜", "忌香菜", "香菜过敏"), ("香菜",)),
    ("no_spicy", ("不能吃辣", "完全不吃辣", "一点辣都不能", "忌辛辣", "忌辣"), ("麻辣", "爆辣", "重辣", "湘菜", "川菜", "牛油火锅")),
    ("no_offal", ("不吃内脏", "不吃肥肠", "忌内脏", "不吃动物内脏"), ("肥肠", "脑花", "毛肚", "黄喉", "腰花", "内脏", "卤煮")),
    ("no_seafood", ("海鲜过敏", "不吃海鲜", "忌海鲜"), ("海鲜", "刺身", "生腌", "小龙虾", "螃蟹")),
    ("no_sweet_dish", ("不吃甜口", "吃不惯甜", "忌甜口", "讨厌偏甜"), ("甜品", "糖水", "糕团")),
    ("halal_only", ("清真", "不吃猪肉", "忌猪肉"), ("猪肉", "大肉面", "红烧肉", "猪蹄", "肥肠")),
)

_HABITUAL_CUE_WORDS = (
    "我平时", "平时喜欢", "我一直", "一直喜欢", "我偏爱", "偏爱", "无辣不欢", "嗜辣",
    "我爱吃", "最爱吃", "我喜欢吃", "口味偏", "习惯吃", "我是", "记住我",
)

_FLAVOR_PREF_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("flavor_heavy_spicy", "偏爱重口味/香辣下饭", ("无辣不欢", "嗜辣", "平时喜欢重口", "口味偏重", "偏爱重口", "偏爱辣", "爱吃辣", "喜欢吃辣", "喜欢重口味")),
    ("flavor_light_fresh", "偏爱清淡本味/鲜美不油腻", ("平时喜欢清淡", "口味偏清淡", "偏爱清淡", "喜欢清淡", "平时吃得清淡")),
    ("cuisine_bbq", "偏爱烧烤/烤肉夜宵", ("爱吃烧烤", "喜欢吃烧烤", "最爱烧烤", "偏爱烧烤", "爱吃烤肉")),
    ("cuisine_hunan_sichuan", "偏爱川湘菜", ("爱吃湘菜", "爱吃川菜", "偏爱川湘菜", "喜欢川湘菜", "最爱湘菜", "最爱川菜")),
    ("cuisine_hotpot", "偏爱火锅", ("爱吃火锅", "喜欢吃火锅", "最爱火锅", "火锅控")),
)

_HOME_LOCATION_RE = re.compile(
    r"(?:我现在在|我在|我住|住在|常驻|常在|工作在|家在|搬到|定居在|定居|落户)([\u4e00-\u9fa5]{2,10}?)(?:工作了|上班了|生活了|工作|上班|生活|附近|这边|那边|了|[，,。！!？?\s]|$)"
)
_HABITUAL_BUDGET_RE = re.compile(
    r"(?:平时|一般|日常|通常|习惯)?(?:人均|预算)\s*(?:控制在|不超过|大概)?\s*(\d{2,4})\s*(?:元|块)?(?:以内|左右|以下)?"
)


def extract_explicit_facts(text: str) -> list[tuple[str, dict[str, Any]]]:
    """Extract high-precision explicit long-term user preferences & hard constraints."""
    q = (text or "").strip()
    if not q:
        return []
    extracted: list[tuple[str, dict[str, Any]]] = []

    if "今天暂时" not in q and "这顿先" not in q:
        for key, triggers, blocked_terms in _HARD_DIETARY_RULES:
            if any(t in q for t in triggers):
                matched_trigger = next(t for t in triggers if t in q)
                extracted.append(
                    (
                        f"dietary:{key}",
                        {
                            "kind": "hard_constraint",
                            "operator": "exclude",
                            "value": matched_trigger,
                            "blockedTerms": list(blocked_terms),
                        },
                    )
                )

    has_habit_cue = any(cue in q for cue in _HABITUAL_CUE_WORDS)
    for key, label, triggers in _FLAVOR_PREF_RULES:
        if any(t in q for t in triggers) or (
            has_habit_cue and any(w in q for w in label.replace("偏爱", "").split("/"))
        ):
            if any(t in q for t in triggers):
                extracted.append(
                    (
                        f"taste:{key}",
                        {
                            "kind": "preference",
                            "operator": "prefer",
                            "value": label,
                        },
                    )
                )

    m_home = _HOME_LOCATION_RE.search(q)
    if m_home:
        raw_loc = m_home.group(1).strip()
        detected_city = _extract_city_stem_from_place(raw_loc)
        if detected_city or len(raw_loc) >= 2:
            extracted.append(
                (
                    "profile:home_location",
                    {
                        "kind": "preference",
                        "operator": "eq",
                        "value": raw_loc,
                        "city": detected_city or raw_loc,
                    },
                )
            )

    if any(w in q for w in ("平时", "一般", "日常", "通常", "习惯", "每次")):
        m_bud = _HABITUAL_BUDGET_RE.search(q)
        if m_bud:
            extracted.append(
                (
                    "budget:per_capita_max",
                    {
                        "kind": "budget",
                        "operator": "lte",
                        "value": int(m_bud.group(1)),
                    },
                )
            )

    return extracted


class UserMemoryRuntimeService:
    """Thin contract-delegating wrapper preserving direct instantiation compatibility."""

    def __init__(self, delegate: UserMemoryRuntimePort | None = None) -> None:
        self._delegate = delegate or get_user_memory_runtime()

    async def ensure_ready(self) -> bool:
        return await self._delegate.ensure_ready()

    async def _ensure_ready(self) -> bool:
        return await self._delegate.ensure_ready()

    async def record_turn_and_extract_memories(
        self,
        *,
        subject_ref: str | None,
        session_id: str,
        role: str,
        content: str,
        target_city: str = "",
        turn_index: int = 1,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        return await self._delegate.record_turn_and_extract_memories(
            subject_ref=subject_ref,
            session_id=session_id,
            role=role,
            content=content,
            target_city=target_city,
            turn_index=turn_index,
            legacy_subject_refs=legacy_subject_refs,
        )

    async def ingest_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant: Mapping[str, Any],
        action: FeedbackAction = FeedbackAction.FAVORITE,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        return await self._delegate.ingest_favorite_feedback(
            subject_ref=subject_ref,
            restaurant=restaurant,
            action=action,
            legacy_subject_refs=legacy_subject_refs,
        )

    async def revoke_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant_id: str,
        restaurant: Mapping[str, Any] | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        return await self._delegate.revoke_favorite_feedback(
            subject_ref=subject_ref,
            restaurant_id=restaurant_id,
            restaurant=restaurant,
            legacy_subject_refs=legacy_subject_refs,
        )

    async def load_user_memory_context(
        self,
        subject_ref: str | None,
        *,
        session_id: str | None = None,
        raw_user_id_for_favorites: str | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        return await self._delegate.load_user_memory_context(
            subject_ref,
            session_id=session_id,
            raw_user_id_for_favorites=raw_user_id_for_favorites,
            legacy_subject_refs=legacy_subject_refs,
        )

    async def execute_user_memory_search_tool(
        self,
        arguments: Mapping[str, Any],
        *,
        subject_ref: str | None,
        current_session_id: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> tuple[SourceCall, list[dict[str, Any]]]:
        return await self._delegate.execute_user_memory_search_tool(
            arguments,
            subject_ref=subject_ref,
            current_session_id=current_session_id,
            legacy_subject_refs=legacy_subject_refs,
        )

    async def rerank_recommendations_for_user(
        self,
        recommendations: Sequence[Any],
        *,
        subject_ref: str | None,
        current_user_input: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> list[Any]:
        return await self._delegate.rerank_recommendations_for_user(
            recommendations,
            subject_ref=subject_ref,
            current_user_input=current_user_input,
            legacy_subject_refs=legacy_subject_refs,
        )


__all__ = [
    "POLICY_VERSION",
    "USER_MEMORY_CAPABILITIES",
    "UserMemoryRuntimeService",
    "build_user_memory_tool_descriptors",
    "canonical_subject_id",
    "extract_explicit_facts",
    "get_user_memory_runtime",
]
