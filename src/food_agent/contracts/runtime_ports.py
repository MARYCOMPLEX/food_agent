"""Runtime bridge protocols and registries for cross-layer inversion of control.

Keeps ``experience``, ``orchestrator``, ``research``, and ``personalization``
decoupled from concrete ``composition`` and ``services`` implementations while
allowing Composition Root startup to bind live adapters.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Protocol, runtime_checkable

from .adaptive_investigation import ToolCapabilityMetadata
from .memory import FeedbackAction
from .research import SourceCall

USER_MEMORY_CAPABILITIES: frozenset[str] = frozenset({"user.memory_search"})
_STICKY_CHALLENGE_UNTIL: dict[str, float] = {}
_STICKY_CHALLENGE_URLS: dict[str, str] = {}


def _challenge_state_file() -> Path | None:
    override = os.getenv("FOOD_AGENT_CHALLENGE_STATE_FILE")
    if override:
        return Path(override)
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    raw_path = os.path.normpath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "data",
            ".platform_challenge_state.json",
        )
    )
    return Path(raw_path)


def _read_shared_challenges(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if isinstance(v, (int, float)) and float(v) > now:
                out[key] = {"until": float(v), "challenge_url": None}
            elif isinstance(v, dict):
                until = v.get("until")
                if isinstance(until, (int, float)) and float(until) > now:
                    c_url = v.get("challenge_url")
                    out[key] = {
                        "until": float(until),
                        "challenge_url": str(c_url).strip() if isinstance(c_url, str) and c_url.strip() else None,
                    }
        return out
    except Exception:
        return {}


def _write_shared_challenges(path: Path, data: dict[str, dict[str, Any]]) -> None:
    with suppress(Exception):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def note_platform_challenge(
    platform: str,
    ttl_seconds: float = 900.0,
    challenge_url: str | None = None,
) -> None:
    """Record a recent provider risk/challenge state (and optional URL) across Worker and API processes."""
    key = str(platform or "").strip().lower()
    if not key:
        return
    exp = time.time() + float(ttl_seconds)
    cleaned_url = str(challenge_url).strip() if isinstance(challenge_url, str) and challenge_url.strip() else None
    _STICKY_CHALLENGE_UNTIL[key] = exp
    if cleaned_url:
        _STICKY_CHALLENGE_URLS[key] = cleaned_url
    state_file = _challenge_state_file()
    if state_file is not None:
        merged = _read_shared_challenges(state_file)
        prev_url = (merged.get(key) or {}).get("challenge_url")
        merged[key] = {
            "until": exp,
            "challenge_url": cleaned_url or prev_url,
        }
        _write_shared_challenges(state_file, merged)


def clear_platform_challenge(platform: str) -> None:
    key = str(platform or "").strip().lower()
    if not key:
        return
    _STICKY_CHALLENGE_UNTIL.pop(key, None)
    _STICKY_CHALLENGE_URLS.pop(key, None)
    state_file = _challenge_state_file()
    if state_file is not None and state_file.exists():
        merged = _read_shared_challenges(state_file)
        if key in merged:
            merged.pop(key, None)
            _write_shared_challenges(state_file, merged)


def is_platform_challenge_active(platform: str) -> bool:
    key = str(platform or "").strip().lower()
    if not key:
        return False
    now = time.time()
    until = _STICKY_CHALLENGE_UNTIL.get(key)
    if until is not None:
        if until > now:
            return True
        _STICKY_CHALLENGE_UNTIL.pop(key, None)
        _STICKY_CHALLENGE_URLS.pop(key, None)
    state_file = _challenge_state_file()
    if state_file is not None:
        shared = _read_shared_challenges(state_file)
        entry = shared.get(key)
        if entry is not None and float(entry.get("until") or 0) > now:
            _STICKY_CHALLENGE_UNTIL[key] = float(entry["until"])
            if entry.get("challenge_url"):
                _STICKY_CHALLENGE_URLS[key] = str(entry["challenge_url"])
            return True
    return False


def get_platform_challenge_url(platform: str) -> str | None:
    key = str(platform or "").strip().lower()
    if not key or not is_platform_challenge_active(key):
        return None
    if key in _STICKY_CHALLENGE_URLS:
        return _STICKY_CHALLENGE_URLS[key]
    state_file = _challenge_state_file()
    if state_file is not None:
        shared = _read_shared_challenges(state_file)
        entry = shared.get(key)
        if entry and entry.get("challenge_url"):
            url = str(entry["challenge_url"])
            _STICKY_CHALLENGE_URLS[key] = url
            return url
    return None


_NEG_STANCE_KEYWORDS = (
    "避雷",
    "踩雷",
    "排队久",
    "等位久",
    "偏咸",
    "太咸",
    "偏油",
    "服务差",
    "态度差",
    "涨价",
    "缺斤少两",
    "不新鲜",
    "预制",
    "难吃",
    "不推荐",
    "吵闹",
    "油腻",
)


def extract_structured_evidence_and_controversies(
    restaurants: Sequence[Mapping[str, Any]],
    *,
    notes: Sequence[Mapping[str, Any]] = (),
    gaps: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build structured evidence and controversy lists from candidate restaurants and corpus notes."""
    evidence: list[dict[str, Any]] = []
    seen_ev: set[str] = set()

    def _infer_stance(explicit: Any, text: str, rating: Any = None) -> str:
        if explicit in {"positive", "negative", "neutral", "mixed"}:
            return str(explicit)
        try:
            if rating is not None and 0 < float(rating) <= 3.2:
                return "negative"
        except (TypeError, ValueError):
            pass
        if any(k in text for k in _NEG_STANCE_KEYWORDS):
            if any(p in text for p in ("好吃", "推荐", "不错", "香", "入味")):
                return "mixed"
            return "negative"
        return "positive"

    def _push_ev(
        *,
        ev_id: str,
        source: str,
        excerpt: str,
        title: str | None = None,
        stance: str | None = None,
        note_ref: str | None = None,
        comment_ref: str | None = None,
        captured_at: str | None = None,
        confidence: float = 0.85,
        rating: Any = None,
    ) -> str | None:
        clean_ex = str(excerpt or "").strip()
        if len(clean_ex) < 3:
            return None
        clean_title = str(title or "").strip() or None
        dedup = f"{clean_title or ''}::{clean_ex[:80]}"
        if dedup in seen_ev:
            return None
        seen_ev.add(dedup)
        evidence.append(
            {
                "evidenceId": ev_id,
                "source": source or "xhs_pc",
                "excerpt": clean_ex[:600],
                "title": clean_title,
                "stance": _infer_stance(stance, clean_ex, rating),
                "noteRef": note_ref,
                "commentRef": comment_ref,
                "capturedAt": captured_at,
                "confidence": round(max(0.0, min(1.0, float(confidence))), 2),
            }
        )
        return ev_id

    controversies: list[dict[str, Any]] = []
    unverified_shops: list[str] = []

    for r_idx, raw_r in enumerate(restaurants or ()):
        if not isinstance(raw_r, Mapping):
            continue
        sp = raw_r.get("shopProfile") or raw_r.get("shop_profile") or {}
        if not isinstance(sp, Mapping):
            sp = {}
        shop_name = str(
            raw_r.get("title")
            or raw_r.get("name")
            or sp.get("name")
            or sp.get("shop_name")
            or ""
        ).strip()
        if not shop_name:
            continue

        raw_conf = raw_r.get("confidence")
        conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and 0 < float(raw_conf) <= 1 else 0.84
        source_notes = raw_r.get("source_notes") if isinstance(raw_r.get("source_notes"), list) else []
        first_note_ref = str(source_notes[0]) if source_notes else None
        raw_rating = raw_r.get("rating") or sp.get("rating") or raw_r.get("score")
        has_valid_dp = False
        try:
            if raw_rating is not None and 1.0 < float(raw_rating) <= 5.0:
                has_valid_dp = True
        except (TypeError, ValueError):
            pass
        if raw_r.get("verifiedAddress") or raw_r.get("address") or sp.get("address") or sp.get("provider_id"):
            has_valid_dp = True
        default_src = "dianping" if (has_valid_dp and not source_notes) else "xhs_pc"

        pos_ev_ids: list[str] = []
        neg_ev_ids: list[str] = []

        # 1. Reviews / quotes / comments on the card
        reviews = []
        for field_val in (
            raw_r.get("matchedReviews"),
            sp.get("matched_reviews"),
            raw_r.get("comments"),
            raw_r.get("quotes"),
        ):
            if isinstance(field_val, Sequence) and not isinstance(field_val, (str, bytes)):
                reviews.extend(field_val)
        for rev_idx, rev in enumerate(reviews[:6]):
            if isinstance(rev, str):
                eid = _push_ev(
                    ev_id=f"ev_rev_{r_idx + 1}_{rev_idx + 1}",
                    source=default_src,
                    excerpt=rev,
                    title=f"{shop_name} · 食客原声",
                    note_ref=first_note_ref,
                    confidence=conf,
                )
                if eid:
                    pos_ev_ids.append(eid)
            elif isinstance(rev, Mapping):
                txt = str(rev.get("snippet") or rev.get("content") or rev.get("text") or rev.get("excerpt") or "")
                eid = _push_ev(
                    ev_id=str(rev.get("reviewId") or rev.get("id") or f"ev_rev_{r_idx + 1}_{rev_idx + 1}"),
                    source=str(rev.get("source") or rev.get("platform") or default_src),
                    excerpt=txt,
                    title=f"{shop_name} · 食客评价",
                    stance=str(rev.get("stance")) if rev.get("stance") else None,
                    note_ref=str(rev.get("noteId") or rev.get("note_ref") or first_note_ref or "") or None,
                    comment_ref=str(rev.get("reviewId") or rev.get("comment_id") or "") or None,
                    captured_at=str(rev.get("createdAt") or rev.get("created_at") or "") or None,
                    confidence=conf,
                    rating=rev.get("rating"),
                )
                if eid:
                    if _infer_stance(rev.get("stance"), txt, rev.get("rating")) == "negative":
                        neg_ev_ids.append(eid)
                    else:
                        pos_ev_ids.append(eid)

        # 2. Pros / highlights / recommendReason
        pros_list: list[str] = []
        for pf in (raw_r.get("pros"), raw_r.get("highlights")):
            if isinstance(pf, Sequence) and not isinstance(pf, (str, bytes)):
                pros_list.extend(str(x).strip() for x in pf if str(x or "").strip())
        for rf in (raw_r.get("recommendReason"), raw_r.get("recommend_reason"), raw_r.get("one_liner")):
            if isinstance(rf, str) and len(rf.strip()) >= 6:
                pros_list.append(rf.strip())
        for p_idx, p_txt in enumerate(pros_list[:3]):
            if p_txt in {"基于多源食客评价交叉核验", "基于真实食客笔记与评论交叉核验"}:
                continue
            eid = _push_ev(
                ev_id=f"ev_pro_{r_idx + 1}_{p_idx + 1}",
                source=default_src,
                excerpt=p_txt,
                title=f"{shop_name} · 推荐依据",
                stance="positive",
                note_ref=first_note_ref,
                confidence=conf,
            )
            if eid:
                pos_ev_ids.append(eid)

        # 3. Cons / warnings / crossDistrictLabel / locationNote
        cons_list: list[str] = []
        for cf in (raw_r.get("cons"), raw_r.get("warnings")):
            if isinstance(cf, Sequence) and not isinstance(cf, (str, bytes)):
                cons_list.extend(str(x).strip() for x in cf if str(x or "").strip())
        bl = raw_r.get("blackList") or raw_r.get("black_list")
        if isinstance(bl, Sequence) and not isinstance(bl, (str, bytes)):
            for b_item in bl:
                if isinstance(b_item, str) and b_item.strip():
                    cons_list.append(b_item.strip())
                elif isinstance(b_item, Mapping):
                    b_txt = f"{b_item.get('name', '')} {b_item.get('reason', '')}".strip()
                    if b_txt:
                        cons_list.append(b_txt)
        for c_idx, c_txt in enumerate(cons_list[:3]):
            eid = _push_ev(
                ev_id=f"ev_con_{r_idx + 1}_{c_idx + 1}",
                source=default_src,
                excerpt=c_txt,
                title=f"{shop_name} · 审慎提示",
                stance="negative",
                note_ref=first_note_ref,
                confidence=conf,
            )
            if eid:
                neg_ev_ids.append(eid)

        if pros_list and cons_list:
            controversies.append(
                {
                    "controversyId": f"ctr_split_{r_idx + 1}",
                    "topic": f"{shop_name} · 食客口碑分歧",
                    "summary": f"好评聚焦「{pros_list[0][:36]}」，同时有食客提醒「{cons_list[0][:36]}」",
                    "status": "partially_resolved",
                    "sides": [
                        {
                            "sideId": f"side_pro_{r_idx + 1}",
                            "label": "推荐理由",
                            "summary": "；".join(pros_list[:2])[:140],
                            "evidenceRefs": pos_ev_ids[:2],
                        },
                        {
                            "sideId": f"side_con_{r_idx + 1}",
                            "label": "避坑提醒",
                            "summary": "；".join(cons_list[:2])[:140],
                            "evidenceRefs": neg_ev_ids[:2],
                        },
                    ],
                }
            )

        cross_lbl = str(raw_r.get("crossDistrictLabel") or raw_r.get("locationNote") or "").strip()
        if cross_lbl:
            controversies.append(
                {
                    "controversyId": f"ctr_loc_{r_idx + 1}",
                    "topic": f"{shop_name} · 区位与核验提示",
                    "summary": cross_lbl,
                    "status": "unresolved",
                    "sides": [
                        {
                            "sideId": f"side_loc_1_{r_idx + 1}",
                            "label": "线上食客线索",
                            "summary": f"{shop_name} 在食客讨论中被高频提及",
                            "evidenceRefs": pos_ev_ids[:1],
                        },
                        {
                            "sideId": f"side_loc_2_{r_idx + 1}",
                            "label": "地理/档案校验",
                            "summary": cross_lbl,
                            "evidenceRefs": neg_ev_ids[:1],
                        },
                    ],
                }
            )
        elif raw_r.get("verificationStatus") in {"unverified", "challenge_blocked"}:
            unverified_shops.append(shop_name)

    # 4. Supplement from corpus notes/comments when available
    for n_idx, note in enumerate((notes or ())[:8]):
        if not isinstance(note, Mapping):
            continue
        nid = str(note.get("id") or note.get("note_id") or f"note_{n_idx + 1}")
        ntitle = str(note.get("title") or "").strip()
        ncomms = note.get("comments") if isinstance(note.get("comments"), list) else []
        for c_idx, comm in enumerate(ncomms[:2]):
            if isinstance(comm, Mapping):
                ctxt = str(comm.get("content") or comm.get("text") or "").strip()
                if len(ctxt) >= 6:
                    _push_ev(
                        ev_id=f"ev_note_{n_idx + 1}_{c_idx + 1}",
                        source="xhs_pc",
                        excerpt=ctxt,
                        title=ntitle or "小红书真实食客评论",
                        note_ref=nid,
                        comment_ref=str(comm.get("id") or "") or None,
                        confidence=0.8,
                    )

    if unverified_shops:
        names_preview = "、".join(unverified_shops[:3])
        controversies.append(
            {
                "controversyId": "ctr_profile_unverified",
                "topic": f"{names_preview}等门店官方档案待二次核验",
                "summary": "部分候选店铺来源于社区笔记提及，受点评实时核验覆盖或风控限制，地址与营业时间建议出行前确认。",
                "status": "unresolved",
                "sides": [
                    {
                        "sideId": "side_xhs_mention",
                        "label": "社区热度",
                        "summary": f"{names_preview} 具备多条食客讨论支撑",
                        "evidenceRefs": [],
                    },
                    {
                        "sideId": "side_dp_gap",
                        "label": "待核验项",
                        "summary": "暂缺完整官方商户档案，请以实地或地图导航为准",
                        "evidenceRefs": [],
                    },
                ],
            }
        )

    for g_idx, gap in enumerate((gaps or ())[:3]):
        if not isinstance(gap, Mapping):
            continue
        desc = str(gap.get("description") or gap.get("summary") or "").strip()
        if desc:
            controversies.append(
                {
                    "controversyId": str(gap.get("gap_id") or f"ctr_gap_{g_idx + 1}"),
                    "topic": str(gap.get("topic") or "核验缺口提示"),
                    "summary": desc,
                    "status": "unresolved",
                    "sides": [],
                }
            )

    return evidence[:30], controversies[:12]

_FORBIDDEN_SUBJECTS = {
    "anonymous",
    "shared",
    "ip_address",
    "user_agent",
    "device_only",
    "",
}


def canonical_subject_id(raw_subject: str | None) -> str:
    """Normalize any user/device header into a >=20-char contract-compliant subject ID."""
    cleaned = str(raw_subject or "").strip()
    if cleaned.startswith("user:"):
        cleaned = cleaned[5:].strip()
    if not cleaned or cleaned.casefold() in _FORBIDDEN_SUBJECTS:
        cleaned = "default_local_browser_subject"
    if len(cleaned) >= 16 and cleaned.casefold() not in _FORBIDDEN_SUBJECTS:
        return cleaned[:128]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]
    prefix = re.sub(r"[^a-zA-Z0-9_]", "", cleaned)[:8] or "subj"
    return f"usr_{prefix}_{digest}"


def build_user_memory_tool_descriptors() -> tuple[ToolCapabilityMetadata, ...]:
    """Expose cross-session long-term user memory & history search as a first-class Agent tool."""
    return (
        ToolCapabilityMetadata(
            name="user.memory_search",
            capability="user.memory_search",
            version="1.0",
            description=(
                "检索当前用户的【跨会话长期记忆与历史探店档案】（含长期口味偏好、忌口硬约束、历史收藏餐厅、"
                "过往会话推荐过的店铺与历史对话语义检索）。"
                "当用户询问『我之前/上次搜过或收藏过的某家店』、『按我平时的口味推荐』或跨会话追忆历史记录时调用。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "跨会话记忆检索词，如 '月泊湾 烧烤'、'之前收藏的店'、'平时口味偏好'",
                    }
                },
                "required": ["query"],
            },
            output_schema={"type": "object"},
            side_effect="read_only",
            timeout_ms=10_000,
            cost_units=0.05,
            produces_evidence=True,
            supports_pagination=False,
            metadata={"platform": "user_memory", "public_name": "user.memory_search"},
        ),
    )


@runtime_checkable
class UserMemoryRuntimePort(Protocol):
    """Port for 4-layer B3 memory persistence, recall, feedback, and personalized reranking."""

    async def ensure_ready(self) -> bool: ...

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
    ) -> dict[str, Any]: ...

    async def ingest_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant: Mapping[str, Any],
        action: FeedbackAction = FeedbackAction.FAVORITE,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]: ...

    async def revoke_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant_id: str,
        restaurant: Mapping[str, Any] | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]: ...

    async def load_user_memory_context(
        self,
        subject_ref: str | None,
        *,
        session_id: str | None = None,
        raw_user_id_for_favorites: str | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]: ...

    async def execute_user_memory_search_tool(
        self,
        arguments: Mapping[str, Any],
        *,
        subject_ref: str | None,
        current_session_id: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> tuple[SourceCall, list[dict[str, Any]]]: ...

    async def rerank_recommendations_for_user(
        self,
        recommendations: Sequence[Any],
        *,
        subject_ref: str | None,
        current_user_input: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> list[Any]: ...


@runtime_checkable
class SessionCorpusRuntimePort(Protocol):
    """Read-only/load port over the active session evidence corpus."""

    async def load(self, session_id: str) -> Any: ...


@runtime_checkable
class SearchSessionRuntimePort(Protocol):
    """Port for HTTP search route side-effects without direct state/storage imports."""

    async def init_reliable_search_session(
        self,
        *,
        session_id: str,
        query: str,
        subject_ref: str,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
    ) -> str | None: ...

    async def prepare_refine_session(
        self,
        *,
        session_id: str,
        subject_ref: str,
        requested_model: str | None = None,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
        app_state: Any = None,
    ) -> None: ...

    async def mirror_refine_v1_progress(
        self,
        *,
        session_id: str,
        step_id: str,
        progress_ratio: float,
        message: str = "",
    ) -> None: ...

    async def start_refine_v1_turn(
        self,
        *,
        session_id: str,
        turn_id: int,
        query: str,
    ) -> None: ...

    async def finalize_refine_v1(
        self,
        *,
        session_id: str,
        turn_id: int,
        succeeded: bool,
        summary: str = "",
        error_message: str = "",
    ) -> None: ...

    async def resolve_user_uuid(
        self,
        *,
        x_user_id: str | None = None,
        x_device_id: str | None = None,
    ) -> str | None: ...

    async def resolve_session_task_id(self, session_id: str) -> str | None: ...

    async def load_persisted_results_fallback(
        self,
        session_id: str,
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class PlatformOpsPort(Protocol):
    """Control-plane operations port shielding ``api.platform`` from concrete storage/services."""

    async def ensure_mcp_storage(self, app_state: Any) -> Any: ...

    def create_mcp_storage_uninitialized(self) -> Any: ...

    async def probe_with_ephemeral_registry(self, config: Any) -> dict[str, Any]: ...

    async def test_mcp_tool_ephemeral(
        self,
        config: Any,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    async def list_chat_models(self) -> list[dict[str, Any]]: ...

    async def list_ops_llm_models(self) -> list[dict[str, Any]]: ...

    async def save_ops_llm_model(self, record: dict[str, Any]) -> dict[str, Any]: ...

    async def delete_ops_llm_model(self, model_id: str) -> bool: ...

    async def set_default_ops_llm_model(self, model_id: str) -> dict[str, Any] | None: ...

    async def test_ops_llm_model(self, payload: Mapping[str, Any]) -> dict[str, Any]: ...

    async def list_observability_tasks(
        self,
        *,
        task_type: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...

    async def list_observability_query_families(
        self,
        *,
        limit: int = 30,
    ) -> list[dict[str, Any]]: ...

    async def refresh_observability_query_family(
        self,
        family_id: str,
    ) -> dict[str, Any]: ...


_user_memory_runtime: UserMemoryRuntimePort | None = None
_session_corpus_runtime: SessionCorpusRuntimePort | None = None
_conversational_llm_factory: Callable[..., Any] | None = None
_search_session_runtime: SearchSessionRuntimePort | None = None
_platform_ops_port: PlatformOpsPort | None = None
_sse_delta_recorder: Callable[[int], None] | None = None
_metric_event_recorder: Callable[[Mapping[str, Any]], None] | None = None


def register_telemetry_hooks(
    *,
    sse_delta: Callable[[int], None],
    metric_event: Callable[[Mapping[str, Any]], None],
) -> None:
    global _sse_delta_recorder, _metric_event_recorder
    _sse_delta_recorder = sse_delta
    _metric_event_recorder = metric_event


def record_sse_connection_delta(delta: int) -> None:
    global _sse_delta_recorder
    if _sse_delta_recorder is None:
        import_module("food_agent.observability")
    if _sse_delta_recorder is not None:
        _sse_delta_recorder(delta)


def record_runtime_metric_event(event: Mapping[str, Any]) -> None:
    global _metric_event_recorder
    if _metric_event_recorder is None:
        import_module("food_agent.observability")
    if _metric_event_recorder is not None:
        _metric_event_recorder(event)


def register_user_memory_runtime(runtime: UserMemoryRuntimePort) -> None:
    global _user_memory_runtime
    _user_memory_runtime = runtime


def get_user_memory_runtime() -> UserMemoryRuntimePort:
    global _user_memory_runtime
    if _user_memory_runtime is None:
        import_module("food_agent.composition.memory_runtime")
    assert _user_memory_runtime is not None
    return _user_memory_runtime


def register_session_corpus_runtime(runtime: SessionCorpusRuntimePort) -> None:
    global _session_corpus_runtime
    _session_corpus_runtime = runtime


def get_session_corpus_runtime() -> SessionCorpusRuntimePort:
    global _session_corpus_runtime
    if _session_corpus_runtime is None:
        import_module("food_agent.composition.session_runtime")
    assert _session_corpus_runtime is not None
    return _session_corpus_runtime


def register_conversational_llm_factory(factory: Callable[..., Any]) -> None:
    global _conversational_llm_factory
    _conversational_llm_factory = factory


def create_conversational_llm(*, prefer_dynamic_config: bool = False) -> Any:
    global _conversational_llm_factory
    if _conversational_llm_factory is None:
        import_module("food_agent.composition.session_runtime")
    assert _conversational_llm_factory is not None
    return _conversational_llm_factory(prefer_dynamic_config=prefer_dynamic_config)


def register_search_session_runtime(runtime: SearchSessionRuntimePort) -> None:
    global _search_session_runtime
    _search_session_runtime = runtime


def get_search_session_runtime() -> SearchSessionRuntimePort:
    global _search_session_runtime
    if _search_session_runtime is None:
        import_module("food_agent.composition.session_runtime")
    assert _search_session_runtime is not None
    return _search_session_runtime


def register_platform_ops_port(port: PlatformOpsPort) -> None:
    global _platform_ops_port
    _platform_ops_port = port


def get_platform_ops_port() -> PlatformOpsPort:
    global _platform_ops_port
    if _platform_ops_port is None:
        import_module("food_agent.composition.platform_ops")
    assert _platform_ops_port is not None
    return _platform_ops_port


__all__ = [
    "PlatformOpsPort",
    "SearchSessionRuntimePort",
    "SessionCorpusRuntimePort",
    "USER_MEMORY_CAPABILITIES",
    "UserMemoryRuntimePort",
    "build_user_memory_tool_descriptors",
    "canonical_subject_id",
    "clear_platform_challenge",
    "create_conversational_llm",
    "extract_structured_evidence_and_controversies",
    "get_platform_ops_port",
    "get_search_session_runtime",
    "get_session_corpus_runtime",
    "get_user_memory_runtime",
    "is_platform_challenge_active",
    "note_platform_challenge",
    "record_runtime_metric_event",
    "record_sse_connection_delta",
    "register_conversational_llm_factory",
    "register_platform_ops_port",
    "register_search_session_runtime",
    "register_session_corpus_runtime",
    "register_telemetry_hooks",
    "register_user_memory_runtime",
]
