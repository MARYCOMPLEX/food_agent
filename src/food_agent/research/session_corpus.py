"""Session-scoped full evidence corpus accumulation and LLM secondary retrieval.

Enables multi-turn conversational refinement (e.g. Turn 1: "推荐苏州本地美食" ->
Turn 2: "推荐味道重口一点的" / "人均50以内不用排队的" / "对比前两家的招牌菜") to
first query and re-rank all collected XHS comments, candidate shops, and Dianping
store profiles from earlier turns in ~3-5s before deciding via a Sufficiency Gate
whether incremental live collection is needed.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from food_agent.contracts import SourceCall, ToolCapabilityMetadata
from food_agent.domain_packs.food.adaptive_pack import FoodAdaptivePack
from food_agent.domain_packs.food.semantic_resolver import (
    AsyncJsonLLMCaller,
    SemanticShopCandidate,
    UserIntentConstraint,
    brand_similarity,
    clean_brand_surface,
    evaluate_cross_district,
    extract_brand_kernel,
    homophone_skeleton,
    is_substantive_diner_comment,
    merge_semantic_candidates,
    parse_user_intent_constraints,
    score_dianping_hit,
)
from food_agent.schemas import ConversationContext, MustTryItem, RestaurantRecommendation
from food_agent.services.llm_service import make_fast_json_llm_caller
from food_agent.services.session_corpus_store import (
    SessionCorpusRecord,
    get_session_corpus_store,
)
from food_agent.services.user_storage import get_user_storage_service

logger = logging.getLogger(__name__)

_REFINEMENT_FAST_CUES = (
    "重口",
    "重口味",
    "清淡",
    "偏甜",
    "不甜",
    "少甜",
    "辣",
    "香辣",
    "麻辣",
    "微辣",
    "不辣",
    "酸辣",
    "咸鲜",
    "浓油赤酱",
    "下饭",
    "够味",
    "锅气",
    "烟火气",
    "苍蝇馆子",
    "老字号",
    "人均",
    "便宜",
    "实惠",
    "平价",
    "性价比",
    "预算",
    "百元",
    "以内",
    "排队",
    "等位",
    "不用排",
    "夜宵",
    "宵夜",
    "营业",
    "包厢",
    "聚餐",
    "约会",
    "一人食",
    "环境",
    "服务",
    "步行",
    "刚才",
    "前面",
    "上面",
    "里面",
    "这几家",
    "前两家",
    "第一家",
    "第二家",
    "第三家",
    "对比",
    "比较",
    "哪家",
    "哪个更",
    "换几家",
    "换一批",
    "还有其他",
    "还有别的",
    "除了",
)

_SEMANTIC_EXPANSION_LEXICON: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("重口", "重口味", "辣", "香辣", "麻辣", "过瘾", "下饭", "够味"),
        (
            "重口",
            "辣",
            "香辣",
            "麻辣",
            "酸辣",
            "红油",
            "干锅",
            "水煮",
            "毛血旺",
            "辣子鸡",
            "肥肠",
            "牛蛙",
            "烤鱼",
            "川菜",
            "湘菜",
            "江湖菜",
            "烧烤",
            "烤串",
            "火锅",
            "串串",
            "小龙虾",
            "浓油赤酱",
            "酱爆",
            "下饭",
            "够味",
            "过瘾",
        ),
    ),
    (
        ("清淡", "不辣", "老人", "小孩", "养胃", "鲜"),
        ("清淡", "不辣", "白汤", "清汤", "苏帮", "苏式", "清蒸", "白斩", "河鲜", "馄饨", "粥", "鲜甜", "本味"),
    ),
    (
        ("便宜", "实惠", "性价比", "平价", "苍蝇馆子", "50", "人均"),
        ("便宜", "实惠", "性价比", "平价", "人均", "几十", "苍蝇馆子", "小店", "社区", "居民楼", "量大", "不贵"),
    ),
    (
        ("排队", "等位", "不用排", "快"),
        ("排队", "等位", "取号", "不用排", "人少", "工作日晚", "提前", "翻台"),
    ),
    (
        ("夜宵", "宵夜", "喝酒", "深夜"),
        ("夜宵", "宵夜", "凌晨", "烧烤", "烤串", "大排档", "小酒馆", "啤酒", "小龙虾", "砂锅"),
    ),
)

_MULTI_TURN_ROUTER_PROMPT = """你是一个多轮美食探店会话的二级检索路由决策器。
当前会话已经采集并缓存了一批真实小红书笔记、数百条食客评论与候选门店档案。
请结合会话历史、已缓存语料摘要与用户最新输入，判断应该走哪个分支：

1. "chat": 纯寒暄、感谢、闲聊，无需任何门店检索或对比。
2. "session_requery":
   - 用户在之前检索的基础上提出**口味/风味细分**（如“推荐味道重口一点的”、“来点辣的”、“不想吃甜的”）、**预算/性价比筛选**、**场景/排队/营业时间追问**、**菜品追问**、**前序推荐门店对比**，或**要求从已有候选中换几家**；
   - 且用户没有切换到另一个完全不同的城市。
3. "research":
   - 用户切换到了全新的城市（例如从苏州切到上海/成都）；
   - 或者上一轮语料仅采集了极窄的单一品类（例如只搜了“奶茶咖啡”），而用户本轮明确要求一个完全不相交的全新大类（例如“去哪吃正宗潮汕牛肉火锅”），已有评论不可能包含该品类。

仅输出合法 JSON：
{"intent": "chat" | "session_requery" | "research", "reason": "简短理由"}"""

_CORPUS_REQUERY_SYSTEM_PROMPT = """你是资深本地美食口碑二次检索与精排专家。
用户在上一轮探店对话的基础上提出了新的筛选/追问需求。你手头拥有本会话已采集的：
1. 【候选门店档案池 [S*]】：包含上一轮提取的全部候选餐厅（含未展示在首轮前几名的备选宝藏店）、品类、位置、大众点评评分/人均、招牌菜与食客原话；
2. 【原始食客评论全文池 [C*]】：包含多条真实食客长评论（其中可能藏有契合本轮新需求、但首轮未重点突出的店铺或菜品细节）。

请严格执行以下二次检索准则：
1. 【精准语义筛选】：深刻理解用户本轮的新约束（例如用户说“推荐味道重口一点的”，则重点筛选川湘菜、江湖菜、重口烧烤、火锅、干锅肥肠/牛蛙/浓油赤酱重口小炒，以及评论中明确提到“够辣、重口、下饭、味道浓郁”的本地馆子；**严格剔除**清汤寡水、纯甜口糕团糖水或与新需求相悖的店！）。
2. 【双池联合挖掘】：不仅要从 `[S*]` 候选门店池中挑出符合新条件的店，还要仔细扫描 `[C*]` 原始评论池——如果某条评论推荐了符合本轮新条件的具体字号店铺（哪怕不在 `[S*]` 中），也必须提取出来！
3. 【换一批/排除感知】：若用户明确要求“换几家”、“除了上面几家还有别的吗”，必须排除“上一轮已展示店铺”，优先从备选池和评论深处挖掘新店。
4. 【对比/特定追问模式】：若用户在对比特定门店（如“对比前两家人均与必点菜”）或询问某家店排队/细节，将 `query_mode` 设为 `"compare_or_qa"`，把涉及的门店放入 `matched_shops`，并在 `direct_answer_notes` 中用真实证据正面回答。
5. 【禁止编造】：所有 `core_brand` 必须是档案池或评论池中真实存在的店名，绝不凭空编造池外虚构餐厅！若池中确实找不到足够匹配的店，有多少输出多少（哪怕 0 或 1 家），并在 `incremental_search_keyword` 给出精准的补充搜索词（2～3个核心词，如 `"苏州 重口味 川湘菜"`）。

严格输出如下 JSON 对象（不要任何额外文字）：
{
  "query_mode": "filter" | "compare_or_qa" | "alternatives",
  "inferred_constraint_summary": "一句话概括本轮筛选约束",
  "incremental_search_keyword": "若需增量补采时的精炼小红书搜索词（2~3词）",
  "direct_answer_notes": "针对对比或具体问题提炼的核心事实结论（无则填空字符串）",
  "matched_shops": [
    {
      "core_brand": "干净核心店名",
      "match_score": 0.95,
      "inferred_category": "品类（如川菜/湘菜/烧烤/苏帮重口小炒）",
      "district_hint": "行政区（未知填空）",
      "landmark_hint": "商圈/道路（未知填空）",
      "recommended_dishes": ["契合新需求的招牌菜1", "招牌菜2"],
      "comment_ids": ["C1", "C5"],
      "why_matches_requery": "35字内说明为何契合本轮新条件（优先引用食客原话或招牌风味）"
    }
  ]
}"""


@dataclass
class CorpusRequeryResult:
    query_mode: str = "filter"
    constraint_summary: str = ""
    direct_answer_notes: str = ""
    recommendations: list[RestaurantRecommendation] = field(default_factory=list)
    matched_profiles_count: int = 0
    corpus_note_count: int = 0
    corpus_comment_count: int = 0
    corpus_candidate_count: int = 0
    is_sufficient: bool = False
    incremental_search_query: str = ""


def _brand_key(name: str) -> str:
    kernel = extract_brand_kernel(name)
    if len(kernel) >= 2:
        return homophone_skeleton(kernel)
    return homophone_skeleton(clean_brand_surface(name))


def _parse_json_obj(raw_text: Any) -> Any:
    if raw_text is None or raw_text == "":
        return None
    if isinstance(raw_text, (Mapping, list)):
        return raw_text
    txt = str(raw_text).strip()
    if txt.startswith("```"):
        txt = txt.split("\n", 1)[1] if "\n" in txt else txt
        txt = txt.rsplit("```", 1)[0].strip()
        if txt.lower().startswith("json"):
            txt = txt[4:].lstrip()
    try:
        return json.loads(txt)
    except Exception:
        pass
    m_obj = re.search(r"\{.*\}", txt, re.DOTALL)
    if m_obj:
        try:
            return json.loads(m_obj.group(0))
        except Exception:
            pass
    return None


async def append_execution_to_session_corpus(
    session_id: str,
    user_input: str,
    context: ConversationContext,
    execution: Any,
    *,
    semantic_candidates: Sequence[SemanticShopCandidate] = (),
) -> SessionCorpusRecord | None:
    """Losslessly merge one completed workflow execution into the session's evidence corpus."""
    sid = str(session_id or getattr(context, "session_id", "") or "").strip()
    if not sid:
        return None

    store = get_session_corpus_store()
    record = await store.load(sid) or SessionCorpusRecord(session_id=sid)

    q_clean = str(user_input or "").strip()
    if q_clean and q_clean not in record.turn_queries:
        record.turn_queries.append(q_clean)

    parsed_intent = parse_user_intent_constraints(
        q_clean,
        fallback_city=context.target_city or record.target_city or None,
    )
    if parsed_intent.target_city:
        record.target_city = parsed_intent.target_city
    elif context.target_city and not record.target_city:
        record.target_city = context.target_city
    if parsed_intent.target_district:
        record.target_district = parsed_intent.target_district

    run = getattr(execution, "run", None)
    adaptation = getattr(execution, "adaptation", None)
    response = getattr(execution, "response", None)

    # 1. Merge XHS notes
    seen_note_ids = {str(n.get("note_id") or "") for n in record.notes if n.get("note_id")}
    if run is not None:
        for note in getattr(run, "notes", ()) or ():
            nid = str(getattr(note, "note_id", "") or "").strip()
            if not nid or nid in seen_note_ids:
                continue
            seen_note_ids.add(nid)
            record.notes.append(
                {
                    "note_id": nid,
                    "title": str(getattr(note, "title", "") or ""),
                    "url": str(getattr(note, "url", "") or ""),
                    "comment_count": len(getattr(note, "comments", ()) or ()),
                }
            )
    if adaptation is not None:
        for env in getattr(adaptation, "observations", ()) or ():
            if str(getattr(env, "source", "")).casefold() not in {"xhs", "xiaohongshu", "xhs_pc"}:
                continue
            if not str(getattr(env, "operation", "")).casefold().startswith("notes."):
                continue
            for item in getattr(env, "items", ()) or ():
                if not isinstance(item, Mapping):
                    continue
                nid = str(item.get("note_id") or item.get("id") or "").strip()
                if not nid or nid in seen_note_ids:
                    continue
                seen_note_ids.add(nid)
                record.notes.append(
                    {
                        "note_id": nid,
                        "title": str(item.get("title") or item.get("display_title") or ""),
                        "url": str(item.get("url") or ""),
                        "comment_count": int(item.get("comment_collected_count") or item.get("comment_count") or 0),
                        "search_query": str(item.get("search_query") or ""),
                    }
                )

    note_title_by_id = {
        str(n.get("note_id")): str(n.get("title") or "")
        for n in record.notes
        if n.get("note_id")
    }

    # 2. Merge ALL substantive diner comments (cap at 600 per session)
    seen_comm_keys = {
        str(c.get("evidence_ref") or "") or f"{c.get('note_id')}:{c.get('text', '')[:60]}"
        for c in record.comments
    }

    def _add_comment_row(
        *,
        nid: str,
        cid: str,
        text: str,
        note_title: str = "",
        author: str = "",
        likes: int = 0,
        mentioned_shops: Sequence[str] = (),
        mentioned_dishes: Sequence[str] = (),
    ) -> None:
        if len(record.comments) >= 600:
            return
        clean_t = re.sub(r"\s+", " ", str(text or "")).strip()
        if not is_substantive_diner_comment(clean_t):
            return
        ev_ref = f"xhs:note:{nid}:comment:{cid}" if (nid and cid) else ""
        dedup_k = ev_ref or f"{nid}:{clean_t[:60]}"
        if dedup_k in seen_comm_keys:
            return
        seen_comm_keys.add(dedup_k)
        record.comments.append(
            {
                "note_id": nid,
                "comment_id": cid,
                "note_title": note_title or note_title_by_id.get(nid, ""),
                "author": author,
                "likes": int(likes or 0),
                "text": clean_t,
                "evidence_ref": ev_ref,
                "mentioned_shops": list(mentioned_shops),
                "mentioned_dishes": list(mentioned_dishes),
            }
        )

    if adaptation is not None:
        for comm in getattr(adaptation, "comments", ()) or ():
            if not isinstance(comm, Mapping):
                continue
            nid = str(comm.get("note_id") or comm.get("noteId") or "").strip()
            cid = str(comm.get("comment_id") or comm.get("id") or "").strip()
            author_raw = comm.get("author") or {}
            author_str = (
                str(author_raw.get("nickname") or author_raw.get("name") or "")
                if isinstance(author_raw, Mapping)
                else str(author_raw or "")
            )
            _add_comment_row(
                nid=nid,
                cid=cid,
                text=str(comm.get("text") or comm.get("content") or comm.get("comment") or ""),
                note_title=str(comm.get("note_title") or ""),
                author=author_str,
                likes=int(comm.get("likes") or comm.get("like_count") or 0) if str(comm.get("likes") or comm.get("like_count") or "0").isdigit() else 0,
                mentioned_shops=FoodAdaptivePack.string_values(comm.get("mentioned_shops")),
                mentioned_dishes=FoodAdaptivePack.string_values(comm.get("mentioned_dishes")),
            )

        for env in getattr(adaptation, "observations", ()) or ():
            if str(getattr(env, "source", "")).casefold() not in {"xhs", "xiaohongshu", "xhs_pc"}:
                continue
            for n_item in getattr(env, "items", ()) or ():
                if not isinstance(n_item, Mapping):
                    continue
                nid = str(n_item.get("note_id") or n_item.get("id") or "").strip()
                ntitle = str(n_item.get("title") or n_item.get("display_title") or "").strip()
                raw_comms = n_item.get("comments")
                if not isinstance(raw_comms, (list, tuple)):
                    continue
                stack = [c for c in raw_comms if isinstance(c, Mapping)]
                while stack:
                    c_obj = stack.pop(0)
                    tags_raw = c_obj.get("tags") or c_obj.get("show_tags") or ()
                    is_author = isinstance(tags_raw, (list, tuple)) and "is_author" in tags_raw
                    if not is_author:
                        cid = str(c_obj.get("comment_id") or c_obj.get("id") or "").strip()
                        u_info = c_obj.get("user_info") or c_obj.get("author") or {}
                        u_name = (
                            str(u_info.get("nickname") or u_info.get("name") or "")
                            if isinstance(u_info, Mapping)
                            else ""
                        )
                        raw_likes = c_obj.get("like_count") or c_obj.get("likes") or 0
                        try:
                            likes_int = int(raw_likes)
                        except Exception:
                            likes_int = 0
                        _add_comment_row(
                            nid=nid,
                            cid=cid,
                            text=str(c_obj.get("content") or c_obj.get("text") or ""),
                            note_title=ntitle,
                            author=u_name,
                            likes=likes_int,
                        )
                    for rk in ("replies_detail", "sub_comments", "subComments", "reply_list"):
                        sub = c_obj.get(rk)
                        if isinstance(sub, (list, tuple)):
                            stack.extend(s for s in sub if isinstance(s, Mapping))

    if run is not None:
        for note in getattr(run, "notes", ()) or ():
            nid = str(getattr(note, "note_id", "") or "")
            ntitle = str(getattr(note, "title", "") or "")
            for comm in getattr(note, "comments", ()) or ():
                _add_comment_row(
                    nid=nid,
                    cid=str(getattr(comm, "comment_id", "") or ""),
                    text=str(getattr(comm, "text", "") or ""),
                    note_title=ntitle,
                    likes=int(getattr(comm, "likes", 0) or 0),
                )

    # 3. Merge ALL SemanticShopCandidates + adaptation shop entities (preserving non-Top-10 backups!)
    existing_cands = [SemanticShopCandidate.from_dict(c) for c in record.candidates]
    new_cands: list[SemanticShopCandidate] = list(semantic_candidates)
    if adaptation is not None:
        claims_by_eid: dict[str, list[str]] = {}
        for claim in getattr(adaptation, "claims", ()) or ():
            attrs = getattr(claim, "attributes", {}) or {}
            for sname in FoodAdaptivePack.string_values(attrs.get("mentioned_shops")):
                eid = f"shop:{''.join(sname.casefold().split())}"
                claims_by_eid.setdefault(eid, []).append(str(getattr(claim, "text", "") or ""))

        for ent in getattr(adaptation, "entities", ()) or ():
            if not isinstance(ent, Mapping) or ent.get("entity_type") != "shop":
                continue
            if ent.get("rejected") or ent.get("status") == "rejected":
                continue
            ename = FoodAdaptivePack.normalize_extracted_shop_name(str(ent.get("name") or "").strip())
            if not ename or FoodAdaptivePack.is_invalid_shop_name(ename):
                continue
            eid = str(ent.get("entity_id") or "")
            quotes = claims_by_eid.get(eid, [])
            sf = ent.get("structured_fields") if isinstance(ent.get("structured_fields"), Mapping) else {}
            cat = str(ent.get("inferred_category") or sf.get("category") or "").strip()
            new_cands.append(
                SemanticShopCandidate(
                    core_brand=ename,
                    aliases=list(FoodAdaptivePack.string_values(ent.get("aliases"))) or [ename],
                    district_hints=list(FoodAdaptivePack.string_values(ent.get("district_hints"))),
                    landmark_hints=list(FoodAdaptivePack.string_values(ent.get("landmark_hints"))),
                    inferred_category=cat,
                    polarity="recommend",
                    recommended_dishes=list(FoodAdaptivePack.string_values(ent.get("dishes"))),
                    evidence_comment_refs=list(FoodAdaptivePack.string_values(ent.get("raw_comment_refs") or ent.get("evidence_refs"))),
                    evidence_quotes=quotes[:6],
                    resolved_district=str(ent.get("resolved_district") or ""),
                    is_cross_district=bool(ent.get("is_cross_district")),
                    cross_district_label=str(ent.get("cross_district_label") or ""),
                )
            )

    merged_cands = merge_semantic_candidates(
        [*existing_cands, *new_cands],
        intent=parsed_intent if (parsed_intent.target_city or parsed_intent.target_district) else None,
    )
    record.candidates = [c.to_dict() for c in merged_cands[:80]]

    # 4. Merge Dianping profiles & full recommendation snapshots
    if adaptation is not None:
        for prof in getattr(adaptation, "profiles", ()) or ():
            if not isinstance(prof, Mapping):
                continue
            pname = str(prof.get("name") or "").strip()
            bkey = _brand_key(pname)
            if bkey:
                cur = dict(record.profiles.get(bkey) or {})
                cur.update({k: v for k, v in prof.items() if v not in (None, "", [], {})})
                record.profiles[bkey] = cur

    if response is not None:
        for rec in getattr(response, "recommendations", ()) or ():
            rdict = rec.to_dict() if hasattr(rec, "to_dict") else (dict(rec) if isinstance(rec, Mapping) else None)
            if not isinstance(rdict, dict):
                continue
            rname = str(rdict.get("name") or "").strip()
            bkey = _brand_key(rname)
            if not bkey:
                continue
            record.recommendations[bkey] = rdict
            sp = rdict.get("shopProfile") or rdict.get("shop_profile")
            if isinstance(sp, Mapping) and sp.get("source") == "dianping":
                cur_p = dict(record.profiles.get(bkey) or {})
                cur_p.update({k: v for k, v in sp.items() if v not in (None, "", [], {})})
                record.profiles[bkey] = cur_p

    if adaptation is not None:
        seen_cont = {json.dumps(c, sort_keys=True, ensure_ascii=False, default=str) for c in record.controversies}
        for cont in getattr(adaptation, "controversies", ()) or ():
            if isinstance(cont, Mapping):
                ck = json.dumps(dict(cont), sort_keys=True, ensure_ascii=False, default=str)
                if ck not in seen_cont:
                    seen_cont.add(ck)
                    record.controversies.append(dict(cont))

    await store.save(record)
    return record


async def classify_multi_turn_intent_with_corpus(
    user_input: str,
    *,
    history_text: str,
    corpus: SessionCorpusRecord | None,
    llm_caller: AsyncJsonLLMCaller | None = None,
) -> str:
    """Return ``'chat' | 'session_requery' | 'research'`` when a session corpus exists, or ``''`` if no corpus."""
    if corpus is None or not corpus.has_evidence:
        return ""

    clean_q = str(user_input or "").strip()
    if not clean_q:
        return "chat"

    # Guard 1: If user explicitly names a different city, run fresh live research
    if corpus.target_city:
        probe_intent = parse_user_intent_constraints(clean_q, fallback_city=None)
        if probe_intent.target_city and probe_intent.target_city != corpus.target_city:
            return "research"

    # Guard 2: Fast-path follow-up refinement / comparison / exclusion cues
    if any(cue in clean_q for cue in _REFINEMENT_FAST_CUES):
        return "session_requery"

    # Guard 3: Model-assisted 3-way routing with corpus summary
    caller = llm_caller or make_fast_json_llm_caller()
    if caller is not None:
        categories = sorted(
            {
                str(c.get("inferred_category") or "")
                for c in corpus.candidates
                if c.get("inferred_category")
            }
        )
        user_prompt = (
            f"已缓存会话城市：{corpus.target_city or '未知'}\n"
            f"历史查询轮次：{corpus.turn_queries}\n"
            f"已缓存证据规模：{len(corpus.notes)} 篇笔记、{len(corpus.comments)} 条评论、{len(corpus.candidates)} 家候选店\n"
            f"已覆盖美食品类：{categories[:12] or ['综合美食']}\n"
            f"近期对话：\n{history_text}\n\n"
            f"用户最新输入：{clean_q}"
        )
        try:
            raw = await caller(_MULTI_TURN_ROUTER_PROMPT, user_prompt)
            parsed = _parse_json_obj(raw)
            if isinstance(parsed, Mapping):
                picked = str(parsed.get("intent") or "").strip().lower()
                if picked in {"chat", "session_requery", "research"}:
                    return picked
        except Exception as exc:
            logger.debug("3-way corpus intent router fallback: %s", exc)

    # Default to trying corpus secondary retrieval first; Sufficiency Gate will auto-supplement if <3 matches!
    return "session_requery"


def _score_comment_for_requery(text: str, user_input: str) -> int:
    score = 0
    q = user_input.strip()
    # Direct character bigram overlap with query
    clean_q = re.sub(r"[推荐一下一点的有什么哪些好吃店馆子在吗呀啊吧呢，。！？\s]+", "", q)
    for i in range(max(0, len(clean_q) - 1)):
        bg = clean_q[i : i + 2]
        if len(bg) == 2 and bg in text:
            score += 4
    # Semantic expansion lexicon boost
    for triggers, expansions in _SEMANTIC_EXPANSION_LEXICON:
        if any(t in q for t in triggers):
            for exp in expansions:
                if exp in text:
                    score += 5
    # Multi-shop informative comment bonus
    if len(text) >= 35:
        score += 2
    if any(sep in text for sep in ("、", "1.", "2.", "还有", "推荐")):
        score += 2
    return score


async def requery_session_corpus(
    user_input: str,
    *,
    corpus: SessionCorpusRecord,
    context: ConversationContext,
    llm_caller: AsyncJsonLLMCaller | None = None,
) -> CorpusRequeryResult:
    """Execute secondary semantic retrieval & re-ranking over the session's accumulated evidence."""
    active_city = corpus.target_city or context.target_city or ""
    intent = parse_user_intent_constraints(user_input, fallback_city=active_city or None)
    if not intent.target_district and corpus.target_district:
        # Preserve session's district scope unless user explicitly broadened to whole city ("全苏州"/"不限区域")
        if not any(w in user_input for w in ("全城", "全苏州", "不限区", "其他区", "别的区")):
            intent.target_district = corpus.target_district
            intent.target_district_short = corpus.target_district.removesuffix("区").removesuffix("市")

    prev_shown_names = list(context.last_recommendations.keys())
    excluded_keys = {_brand_key(s) for s in context.excluded_shops if s}
    wants_alternatives = any(
        w in user_input for w in ("换几家", "换一批", "还有其他", "还有别的", "除了这", "别的店")
    )
    if wants_alternatives:
        excluded_keys.update(_brand_key(n) for n in prev_shown_names if n)

    # 1. Build Candidate Dossiers [S1..S45]
    dossier_lines: list[str] = []
    cand_by_bkey: dict[str, dict[str, Any]] = {}
    for idx, cdict in enumerate(corpus.candidates[:45], start=1):
        c_brand = str(cdict.get("core_brand") or "").strip()
        bkey = _brand_key(c_brand)
        if not bkey or bkey in excluded_keys:
            continue
        if cdict.get("polarity") == "avoid":
            continue
        cand_by_bkey[bkey] = cdict
        prof = corpus.profiles.get(bkey) or {}
        rec_snap = corpus.recommendations.get(bkey) or {}
        cat = str(cdict.get("inferred_category") or prof.get("category") or rec_snap.get("category") or "")
        loc = str(
            prof.get("address")
            or prof.get("region")
            or rec_snap.get("location")
            or " / ".join([*(cdict.get("district_hints") or ()), *(cdict.get("landmark_hints") or ())])
            or ""
        )
        rating = prof.get("rating") or rec_snap.get("rating")
        price = prof.get("average_price") or rec_snap.get("averagePrice") or rec_snap.get("price")
        dishes = list(
            dict.fromkeys(
                [
                    *(prof.get("recommended_dishes") or ()),
                    *(cdict.get("recommended_dishes") or ()),
                    *(rec_snap.get("recommendedDishes") or ()),
                ]
            )
        )[:6]
        quotes = [str(q)[:70] for q in (cdict.get("evidence_quotes") or ())[:3] if q]
        dp_str = (
            f"★{rating}" + (f" ¥{price}/人" if price else "")
            if rating
            else (f"¥{price}/人" if price else "暂无点评评分")
        )
        dossier_lines.append(
            f"[S{idx}] 店名:{c_brand} | 品类:{cat or '待定'} | 位置:{loc[:28] or '未知'} | "
            f"点评:{dp_str} | 招牌菜:{'、'.join(dishes) or '未知'} | "
            f"食客原话:{'；'.join(quotes) or '见评论池'}"
        )

    # 2. Rank & select top 130 raw diner comments [C1..C130]
    scored_comments = sorted(
        corpus.comments,
        key=lambda c: (
            _score_comment_for_requery(str(c.get("text") or ""), user_input),
            int(c.get("likes") or 0),
            len(str(c.get("text") or "")),
        ),
        reverse=True,
    )
    selected_comments = scored_comments[:130]
    cid_to_comm: dict[str, Mapping[str, Any]] = {}
    comm_lines: list[str] = []
    for idx, comm in enumerate(selected_comments, start=1):
        cid = f"C{idx}"
        cid_to_comm[cid] = comm
        nt = str(comm.get("note_title") or "")[:18]
        txt = str(comm.get("text") or "")[:200]
        comm_lines.append(f"[{cid}]" + (f"(《{nt}》)" if nt else "") + f" {txt}")

    caller = llm_caller if llm_caller is not None else make_fast_json_llm_caller()
    parsed_llm: Mapping[str, Any] | None = None
    if caller is not None:
        user_prompt = (
            f"会话城市：{active_city or '苏州'}｜目标区域：{intent.target_district or '全城'}\n"
            f"历史查询轮次：{corpus.turn_queries}\n"
            f"上一轮已展示给用户的店铺：{prev_shown_names[:8]}\n"
            f"已排除店铺：{list(context.excluded_shops)}\n"
            f"用户本轮最新追问/筛选要求：{user_input}\n\n"
            f"=== 候选门店档案池（共 {len(dossier_lines)} 家） ===\n"
            + ("\n".join(dossier_lines) if dossier_lines else "（空）")
            + f"\n\n=== 原始食客评论全文池（精选 {len(comm_lines)} 条，总库 {len(corpus.comments)} 条） ===\n"
            + ("\n".join(comm_lines) if comm_lines else "（空）")
        )
        try:
            raw_resp = await caller(_CORPUS_REQUERY_SYSTEM_PROMPT, user_prompt)
            cand_obj = _parse_json_obj(raw_resp)
            if isinstance(cand_obj, Mapping):
                parsed_llm = cand_obj
        except Exception as exc:
            logger.warning("LLM session corpus requery failed, using deterministic fallback: %s", exc)

    if parsed_llm is None:
        parsed_llm = _deterministic_requery_fallback(
            user_input=user_input,
            corpus=corpus,
            cand_by_bkey=cand_by_bkey,
            cid_to_comm=cid_to_comm,
            active_city=active_city,
            intent=intent,
        )

    query_mode = str(parsed_llm.get("query_mode") or "filter").strip().lower()
    constraint_summary = str(parsed_llm.get("inferred_constraint_summary") or user_input).strip()
    direct_answer_notes = str(parsed_llm.get("direct_answer_notes") or "").strip()
    inc_kw = str(parsed_llm.get("incremental_search_keyword") or "").strip()
    if not inc_kw:
        base_area = f"{active_city}{intent.target_district_short}" if intent.target_district_short else active_city
        inc_kw = f"{base_area} {user_input}".strip()

    raw_matched = parsed_llm.get("matched_shops")
    if not isinstance(raw_matched, list):
        raw_matched = []

    # 3. Check local PostgreSQL `restaurants` cache for any matched shop lacking a Dianping profile
    missing_brand_terms: list[str] = []
    for m_item in raw_matched:
        if not isinstance(m_item, Mapping):
            continue
        cb = str(m_item.get("core_brand") or "").strip()
        bk = _brand_key(cb)
        if cb and bk and bk not in corpus.profiles:
            missing_brand_terms.append(cb)
            kern = extract_brand_kernel(cb)
            if len(kern) >= 2 and kern not in missing_brand_terms:
                missing_brand_terms.append(kern)

    cached_db_rows: list[dict[str, Any]] = []
    if missing_brand_terms:
        try:
            storage = await get_user_storage_service()
            cached_db_rows = await storage.search_cached_dianping_restaurants(
                missing_brand_terms,
                city=active_city,
            )
        except Exception as exc:
            logger.debug("Corpus requery DB cache lookup skipped: %s", exc)

    # 4. Build deduplicated RestaurantRecommendation list
    recommendations: list[RestaurantRecommendation] = []
    seen_out_bkeys: set[str] = set()
    matched_dp_count = 0

    for m_item in raw_matched:
        if not isinstance(m_item, Mapping):
            continue
        core_brand = str(m_item.get("core_brand") or "").strip().strip("“”\"'「」【】《》 ")
        if len(core_brand) < 2:
            continue
        bkey = _brand_key(core_brand)
        if not bkey or bkey in seen_out_bkeys or bkey in excluded_keys:
            continue

        # Verify shop actually exists in corpus candidates, profiles, or comments (anti-hallucination guard!)
        known_cand = cand_by_bkey.get(bkey)
        known_prof = corpus.profiles.get(bkey)
        known_rec = corpus.recommendations.get(bkey)
        cids = [str(c).strip() for c in (m_item.get("comment_ids") or ()) if str(c).strip() in cid_to_comm]
        if known_cand is None and known_prof is None and known_rec is None and not cids:
            # Check if brand kernel appears anywhere in corpus comments
            kern = extract_brand_kernel(core_brand) or core_brand
            if not any(kern in str(cm.get("text") or "") for cm in corpus.comments):
                continue

        seen_out_bkeys.add(bkey)
        why_reason = str(m_item.get("why_matches_requery") or "").strip()
        m_dishes = [str(d).strip() for d in (m_item.get("recommended_dishes") or ()) if str(d).strip()]
        m_cat = str(m_item.get("inferred_category") or (known_cand or {}).get("inferred_category") or "").strip()
        m_dist_hint = str(m_item.get("district_hint") or "").strip()
        m_land_hint = str(m_item.get("landmark_hint") or "").strip()

        # Try matching against cached_db_rows if known_prof is absent
        if known_prof is None and cached_db_rows:
            temp_cand = SemanticShopCandidate(
                core_brand=core_brand,
                aliases=list((known_cand or {}).get("aliases") or [core_brand]),
                district_hints=[m_dist_hint] if m_dist_hint else list((known_cand or {}).get("district_hints") or ()),
                landmark_hints=[m_land_hint] if m_land_hint else list((known_cand or {}).get("landmark_hints") or ()),
                inferred_category=m_cat,
            )
            best_db_sc = 0.0
            best_db_row: dict[str, Any] | None = None
            for db_row in cached_db_rows:
                sc, _, _, _ = score_dianping_hit(temp_cand, db_row, intent)
                if sc > best_db_sc:
                    best_db_sc = sc
                    best_db_row = db_row
            if best_db_row is not None and best_db_sc >= 0.72:
                known_prof = dict(best_db_row)
                corpus.profiles[bkey] = known_prof

        has_dp = bool(
            known_prof
            and (
                known_prof.get("rating")
                or known_prof.get("average_price")
                or known_prof.get("images")
                or known_prof.get("source") == "dianping"
                or known_prof.get("cached_from_db")
            )
        )
        if has_dp:
            matched_dp_count += 1

        display_name = str(
            (known_prof or {}).get("name")
            or (known_rec or {}).get("name")
            or core_brand
        )
        raw_loc = str(
            (known_prof or {}).get("address")
            or (known_prof or {}).get("region")
            or (known_rec or {}).get("location")
            or m_land_hint
            or ((known_cand or {}).get("landmark_hints") or [""])[0]
            or m_dist_hint
            or ((known_cand or {}).get("district_hints") or [""])[0]
            or ""
        ).strip()

        resolved_dist, is_cross, cross_lbl = evaluate_cross_district(
            intent,
            raw_loc,
            str((known_prof or {}).get("region") or ""),
            m_dist_hint,
            m_land_hint,
            *((known_cand or {}).get("district_hints") or ()),
            *((known_cand or {}).get("landmark_hints") or ()),
        )
        final_loc = (
            f"{cross_lbl}｜{raw_loc}"
            if (is_cross and cross_lbl and raw_loc and cross_lbl not in raw_loc)
            else (cross_lbl or raw_loc)
        )

        rating_val = (known_prof or {}).get("rating") or (known_rec or {}).get("rating")
        if isinstance(rating_val, (int, float)) and float(rating_val) <= 1.0:
            rating_val = None
        price_val = (
            (known_prof or {}).get("average_price")
            or (known_rec or {}).get("averagePrice")
            or (known_rec or {}).get("price")
        )
        all_dishes = list(
            dict.fromkeys(
                [
                    *m_dishes,
                    *((known_prof or {}).get("recommended_dishes") or ()),
                    *((known_cand or {}).get("recommended_dishes") or ()),
                    *((known_rec or {}).get("recommendedDishes") or ()),
                ]
            )
        )[:8]

        # Collect matched comment quotes & refs
        comm_quotes: list[str] = []
        ev_refs: list[str] = list((known_cand or {}).get("evidence_comment_refs") or (known_rec or {}).get("evidenceRefs") or ())
        matched_reviews_list: list[dict[str, Any]] = list(
            (known_prof or {}).get("matched_reviews")
            or (known_rec or {}).get("matchedReviews")
            or ()
        )
        seen_rev_texts = {str(r.get("content") or "") for r in matched_reviews_list if isinstance(r, Mapping)}
        for cid in cids:
            c_row = cid_to_comm[cid]
            ctxt = str(c_row.get("text") or "").strip()
            cref = str(c_row.get("evidence_ref") or "").strip()
            if cref and cref not in ev_refs:
                ev_refs.append(cref)
            if ctxt and ctxt not in comm_quotes:
                comm_quotes.append(ctxt)
            if ctxt and ctxt not in seen_rev_texts:
                seen_rev_texts.add(ctxt)
                matched_reviews_list.insert(
                    0,
                    {
                        "reviewId": str(c_row.get("comment_id") or cid),
                        "source": "xhs",
                        "sourceLabel": "小红书评论",
                        "author": str(c_row.get("author") or "小红书食客"),
                        "likes": int(c_row.get("likes") or 0),
                        "content": ctxt,
                        "noteTitle": str(c_row.get("note_title") or ""),
                        "dishes": m_dishes,
                        "images": [],
                    },
                )

        pros_list: list[str] = []
        if why_reason:
            pros_list.append(why_reason)
        for q_txt in (*comm_quotes[:1], *((known_cand or {}).get("evidence_quotes") or ())[:1]):
            if q_txt and q_txt not in pros_list:
                pros_list.append(str(q_txt)[:90])
        if rating_val:
            pros_list.append(f"大众点评评分 {rating_val} 分")
        if price_val:
            pros_list.append(f"人均约 ￥{price_val}")
        if all_dishes:
            pros_list.append(f"招牌推荐：{'、'.join(all_dishes[:3])}")

        cons_list = [cross_lbl] if (is_cross and cross_lbl) else []
        images = list((known_prof or {}).get("images") or (known_rec or {}).get("images") or ())
        cover_img = (known_prof or {}).get("image_url") or (known_rec or {}).get("imageUrl") or (images[0] if images else None)
        dish_details = list((known_prof or {}).get("dish_details") or (known_rec or {}).get("dishDetails") or ())
        photo_gallery = list((known_prof or {}).get("photo_gallery") or (known_rec or {}).get("photoGallery") or ())

        shop_profile_dict: dict[str, Any] = {
            **dict(known_prof or {}),
            "name": display_name,
            "address": final_loc,
            "location": final_loc,
            "region": cross_lbl if is_cross else (known_prof or {}).get("region"),
            "category": m_cat or (known_prof or {}).get("category"),
            "rating": rating_val,
            "score": rating_val,
            "average_price": price_val,
            "cost_per_person": price_val,
            "recommended_dishes": all_dishes,
            "dishRecommendations": all_dishes,
            "dish_details": dish_details,
            "matched_reviews": matched_reviews_list[:20],
            "photo_gallery": photo_gallery,
            "image_url": cover_img,
            "images": images,
            "source": "dianping" if has_dp else "note_evidence",
            "status": "complete" if (has_dp and (rating_val or price_val or images)) else "partial",
        }

        must_try_objs = [
            MustTryItem(name=d, reason=why_reason or "本轮筛选匹配招牌菜")
            for d in all_dishes[:4]
        ]

        recommendations.append(
            RestaurantRecommendation(
                name=display_name,
                location=final_loc,
                features=all_dishes,
                source_notes=ev_refs,
                confidence=float(m_item.get("match_score") or (0.90 if has_dp else 0.78)),
                score=float(rating_val) if rating_val is not None else (0.85 if has_dp else 0.72),
                rating=float(rating_val) if rating_val is not None else None,
                average_price=price_val,
                is_recommended=True,
                shop_profile=shop_profile_dict,
                pros=pros_list,
                cons=cons_list,
                must_try=must_try_objs,
                evidence_refs=ev_refs,
                evidence_summary={
                    "claimCount": max(len(comm_quotes), 1),
                    "controversyCount": 0,
                    "primarySource": "session_corpus_requery",
                    "secondarySource": "dianping" if has_dp else None,
                    "resolvedDistrict": resolved_dist or None,
                    "crossDistrictLabel": cross_lbl or None,
                    "requeryReason": why_reason,
                },
            )
        )

    # Sort: in-district before cross-district, DP-verified before unverified, higher confidence
    recommendations.sort(
        key=lambda r: (
            0 if (r.evidence_summary or {}).get("crossDistrictLabel") else 1,
            1 if r.rating is not None or r.average_price is not None else 0,
            r.confidence,
        ),
        reverse=True,
    )

    is_sufficient = (
        (query_mode == "compare_or_qa" and len(recommendations) >= 1)
        or len(recommendations) >= 3
    )

    return CorpusRequeryResult(
        query_mode=query_mode,
        constraint_summary=constraint_summary,
        direct_answer_notes=direct_answer_notes,
        recommendations=recommendations[:10],
        matched_profiles_count=matched_dp_count,
        corpus_note_count=len(corpus.notes),
        corpus_comment_count=len(corpus.comments),
        corpus_candidate_count=len(corpus.candidates),
        is_sufficient=is_sufficient,
        incremental_search_query=inc_kw,
    )


def _deterministic_requery_fallback(
    *,
    user_input: str,
    corpus: SessionCorpusRecord,
    cand_by_bkey: Mapping[str, Mapping[str, Any]],
    cid_to_comm: Mapping[str, Mapping[str, Any]],
    active_city: str,
    intent: UserIntentConstraint,
) -> dict[str, Any]:
    """Deterministic keyword + expansion matcher used when no live LLM is configured."""
    q = user_input.strip()
    active_terms: list[str] = []
    for triggers, expansions in _SEMANTIC_EXPANSION_LEXICON:
        if any(t in q for t in triggers):
            active_terms.extend(expansions)
    if intent.target_cuisine and intent.target_cuisine not in active_terms:
        active_terms.append(intent.target_cuisine)

    is_compare = any(w in q for w in ("对比", "比较", "前两家", "第一家", "第二家", "哪家"))
    matched_rows: list[dict[str, Any]] = []

    for bkey, cdict in cand_by_bkey.items():
        c_brand = str(cdict.get("core_brand") or "")
        prof = corpus.profiles.get(bkey) or {}
        blob_parts = [
            c_brand,
            str(cdict.get("inferred_category") or ""),
            str(prof.get("category") or ""),
            " ".join(str(d) for d in (cdict.get("recommended_dishes") or ())),
            " ".join(str(d) for d in (prof.get("recommended_dishes") or ())),
            " ".join(str(qt) for qt in (cdict.get("evidence_quotes") or ())),
        ]
        matching_cids: list[str] = []
        for cid, comm in cid_to_comm.items():
            ctxt = str(comm.get("text") or "")
            if c_brand in ctxt or (extract_brand_kernel(c_brand) and extract_brand_kernel(c_brand) in ctxt):
                blob_parts.append(ctxt)
                matching_cids.append(cid)

        full_blob = " ".join(blob_parts)
        if is_compare and c_brand in q:
            hits = [c_brand]
        elif active_terms:
            hits = [t for t in dict.fromkeys(active_terms) if t in full_blob]
        else:
            clean_toks = [t for t in re.split(r"[\s，,。！？!?]+", q) if len(t) >= 2]
            hits = [t for t in clean_toks if t in full_blob]

        if hits or (is_compare and len(matched_rows) < 2 and not any(cdict.get("core_brand") in q for cdict in cand_by_bkey.values())):
            matched_rows.append(
                {
                    "core_brand": c_brand,
                    "match_score": min(0.96, 0.70 + 0.06 * len(hits)),
                    "inferred_category": str(cdict.get("inferred_category") or prof.get("category") or ""),
                    "recommended_dishes": list(cdict.get("recommended_dishes") or ())[:4],
                    "comment_ids": matching_cids[:3],
                    "why_matches_requery": (
                        f"评论与菜品契合「{'/'.join(hits[:3])}」"
                        if hits
                        else "会话前序高口碑候选门店"
                    ),
                }
            )

    matched_rows.sort(key=lambda r: float(r.get("match_score") or 0.0), reverse=True)
    return {
        "query_mode": "compare_or_qa" if is_compare else "filter",
        "inferred_constraint_summary": q,
        "incremental_search_keyword": f"{active_city} {q}".strip(),
        "direct_answer_notes": "",
        "matched_shops": matched_rows[:8],
    }


# ---------------------------------------------------------------------------
# Native Agentic Context Digest & First-Class Session Memory Tools
# ---------------------------------------------------------------------------

SESSION_CORPUS_CAPABILITIES: frozenset[str] = frozenset(
    {
        "session.corpus_search",
        "session.shop_dossier",
    }
)


def build_session_corpus_tool_descriptors() -> tuple[ToolCapabilityMetadata, ...]:
    """Expose session evidence retrieval as first-class Agent tools inside InvestigationLoop."""
    return (
        ToolCapabilityMetadata(
            name="session.corpus_search",
            capability="session.corpus_search",
            version="1.0",
            description=(
                "在本会话已采集的历史小红书真实食客评论池与候选门店库中进行深度语义筛选与挖掘（零外部爬虫开销，极速返回）。"
                "支持按口味风味（如重口/香辣/清淡/不甜）、菜品、人均预算、排队等位、聚餐夜宵场景、商圈位置或排除已展示店（exclude_shown=true）检索，"
                "并自动挖掘长评论深处前序未重点展示的宝藏门店。"
                "当 goal.session_memory.available=true 且未切换城市时，应优先调用此工具复用上下文；"
                "若预判已有语料品类覆盖不足，可与 notes.search 并行调用，或在观察此工具命中不足（<3家）后于下一轮追加 notes.search。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "本轮语义筛选条件与目标风味/菜系/菜品/场景描述，如 '味道重口 香辣 下饭 川湘菜 烧烤 火锅'",
                    },
                    "exclude_shown": {
                        "type": "boolean",
                        "description": "是否排除上一轮已展示给用户的店铺（用户要求换几家/看其他店时设为 true）",
                    },
                },
                "required": ["query"],
            },
            output_schema={"type": "object"},
            side_effect="read_only",
            timeout_ms=20_000,
            cost_units=0.1,
            produces_evidence=True,
            supports_pagination=False,
            metadata={"platform": "session_memory", "public_name": "session.corpus_search"},
        ),
        ToolCapabilityMetadata(
            name="session.shop_dossier",
            capability="session.shop_dossier",
            version="1.0",
            description=(
                "精准调取本会话记忆中指定 1～5 家门店的全部原始食客评论（含排队时长、服务评价、优缺点争议）、"
                "招牌菜提及与已缓存的大众点评评分/人均/地址档案。适用于对比前序推荐门店或核实某家店的具体细节。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "shop_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "需要调取详情或对比的店名列表",
                    },
                    "aspect": {
                        "type": "string",
                        "description": "重点核实的维度，如 '排队时长'、'人均与招牌菜对比'",
                    },
                },
                "required": ["shop_names"],
            },
            output_schema={"type": "object"},
            side_effect="read_only",
            timeout_ms=10_000,
            cost_units=0.05,
            produces_evidence=True,
            supports_pagination=False,
            metadata={"platform": "session_memory", "public_name": "session.shop_dossier"},
        ),
    )


def build_session_memory_digest(
    corpus: SessionCorpusRecord | None,
    context: ConversationContext,
) -> dict[str, Any]:
    """Build a compact, credential-free working-memory digest injected into Planner & Critic goal context."""
    if corpus is None or not corpus.has_evidence:
        return {"available": False}

    category_counts: dict[str, int] = {}
    district_counts: dict[str, int] = {}
    area_counts: dict[str, int] = {}
    candidate_preview: list[dict[str, Any]] = []
    for cdict in corpus.candidates[:35]:
        if cdict.get("polarity") == "avoid":
            continue
        c_brand = str(cdict.get("core_brand") or "").strip()
        if not c_brand:
            continue
        bkey = _brand_key(c_brand)
        prof = corpus.profiles.get(bkey) or {}
        cat = str(cdict.get("inferred_category") or prof.get("category") or "综合餐饮").strip()
        category_counts[cat] = category_counts.get(cat, 0) + 1
        d_hints = [str(d).strip() for d in (cdict.get("district_hints") or ()) if str(d).strip()]
        res_dist = str(cdict.get("resolved_district") or prof.get("district") or (d_hints[0] if d_hints else "")).strip()
        if res_dist:
            district_counts[res_dist] = district_counts.get(res_dist, 0) + 1
        area = str(
            (cdict.get("landmark_hints") or [prof.get("business_area") or prof.get("region") or ""] or d_hints)[0]
            or ""
        ).strip()
        if area and area != res_dist:
            area_counts[area[:20]] = area_counts.get(area[:20], 0) + 1
        addr = str(prof.get("address") or "").strip()
        lng = prof.get("longitude")
        lat = prof.get("latitude")
        entry_preview: dict[str, Any] = {
            "shop": c_brand,
            "category": cat,
            "district": res_dist or None,
            "area": area[:20] or None,
            "address": addr[:36] or None,
            "dishes": list(cdict.get("recommended_dishes") or prof.get("recommended_dishes") or ())[:3],
            "mentions": max(len(cdict.get("evidence_quotes") or ()), 1),
            "has_dianping": bool(prof.get("rating") or prof.get("average_price")),
        }
        if lng and lat:
            entry_preview["location_coord"] = f"{lng},{lat}"
        candidate_preview.append(entry_preview)

    top_districts = [k for k, _ in sorted(district_counts.items(), key=lambda kv: kv[1], reverse=True)[:4]]
    top_areas = [k for k, _ in sorted(area_counts.items(), key=lambda kv: kv[1], reverse=True)[:6]]

    city_switched = bool(
        corpus.target_city
        and context.target_city
        and corpus.target_city != context.target_city
    )
    return {
        "available": not city_switched,
        "usage_rule": (
            "重要：session_memory 仅为工作记忆摘要索引，其中的门店不会自动进入本轮推荐流！"
            "凡需在本轮结果中筛选、复用、对比历史会话门店，或基于历史门店位置去找周边酒店/规划通勤路线，"
            "Planner 必须调用 session.corpus_search 或 session.shop_dossier 提取目标门店及其空间位置分布，"
            "并结合本轮诉求自由串联 ctrip_hotel_search / ctrip_hotel_reviews / geo.distance_matrix / geo.route_plan 等工具！"
        ),
        "corpus_city": corpus.target_city,
        "active_target_city": context.target_city or corpus.target_city,
        "city_switched": city_switched,
        "target_city": corpus.target_city or context.target_city,
        "target_district": corpus.target_district or (top_districts[0] if top_districts else ""),
        "spatial_clusters": {
            "top_districts": top_districts,
            "top_areas": top_areas,
        },
        "prior_queries": list(corpus.turn_queries),
        "previously_shown_shops": list(context.last_recommendations.keys())[:10],
        "excluded_shops": list(context.excluded_shops),
        "inventory": {
            "note_count": len(corpus.notes),
            "comment_count": len(corpus.comments),
            "candidate_shop_count": len(corpus.candidates),
            "verified_dianping_count": len(corpus.profiles),
        },
        "covered_categories": category_counts,
        "candidate_index": candidate_preview,
    }


async def execute_session_corpus_tool(
    capability: str,
    arguments: Mapping[str, Any],
    *,
    corpus: SessionCorpusRecord,
    context: ConversationContext,
    user_input: str,
    llm_caller: AsyncJsonLLMCaller | None = None,
) -> tuple[SourceCall, list[SemanticShopCandidate], list[dict[str, Any]]]:
    """Execute ``session.corpus_search`` or ``session.shop_dossier`` and return canonical observations."""
    cap = capability.strip().lower()

    if cap == "session.shop_dossier":
        raw_names = arguments.get("shop_names")
        shop_names = (
            [str(x).strip() for x in raw_names if str(x).strip()]
            if isinstance(raw_names, (list, tuple))
            else []
        )
        if not shop_names:
            shop_names = list(context.last_recommendations.keys())[:3]
        aspect = str(arguments.get("aspect") or user_input).strip()

        matched_cands: list[SemanticShopCandidate] = []
        reused_profiles: list[dict[str, Any]] = []
        comm_rows: list[dict[str, Any]] = []
        seen_comm: set[str] = set()

        for target_name in shop_names[:6]:
            t_key = _brand_key(target_name)
            t_kern = extract_brand_kernel(target_name) or target_name
            cand_match = next(
                (
                    c
                    for c in corpus.candidates
                    if _brand_key(str(c.get("core_brand") or "")) == t_key
                    or brand_similarity(target_name, str(c.get("core_brand") or "")) >= 0.80
                ),
                None,
            )
            prof_match = corpus.profiles.get(t_key)
            if prof_match:
                reused_profiles.append(dict(prof_match))

            shop_quotes: list[str] = list((cand_match or {}).get("evidence_quotes") or ())
            shop_refs: list[str] = list((cand_match or {}).get("evidence_comment_refs") or ())

            for idx_c, cm in enumerate(corpus.comments):
                ctxt = str(cm.get("text") or "").strip()
                if not ctxt:
                    continue
                if target_name in ctxt or (len(t_kern) >= 2 and t_kern in ctxt):
                    nid = str(cm.get("note_id") or "corpus")
                    cid = str(cm.get("comment_id") or f"dos_{idx_c}")
                    ref = str(cm.get("evidence_ref") or f"xhs:note:{nid}:comment:{cid}")
                    if ref not in shop_refs:
                        shop_refs.append(ref)
                    if ctxt not in shop_quotes:
                        shop_quotes.append(ctxt)
                    if ref not in seen_comm:
                        seen_comm.add(ref)
                        comm_rows.append(
                            {
                                "id": cid,
                                "comment_id": cid,
                                "note_id": nid if nid.startswith("corpus_") else f"corpus_{nid}",
                                "note_title": str(cm.get("note_title") or ""),
                                "content": ctxt,
                                "likes": int(cm.get("likes") or 0),
                                "mentioned_shops": [str((cand_match or {}).get("core_brand") or target_name)],
                            }
                        )

            canonical_brand = str((cand_match or {}).get("core_brand") or (prof_match or {}).get("name") or target_name)
            if not shop_quotes and prof_match:
                shop_quotes.append(f"{canonical_brand} 已缓存门店档案")
                comm_rows.append(
                    {
                        "id": f"prof_{t_key}",
                        "comment_id": f"prof_{t_key}",
                        "note_id": "corpus_profile",
                        "content": f"{canonical_brand}：招牌菜 {'、'.join((prof_match.get('recommended_dishes') or ())[:4])}",
                        "mentioned_shops": [canonical_brand],
                    }
                )
            matched_cands.append(
                SemanticShopCandidate(
                    core_brand=canonical_brand,
                    aliases=list((cand_match or {}).get("aliases") or [canonical_brand]),
                    district_hints=list((cand_match or {}).get("district_hints") or ()),
                    landmark_hints=list((cand_match or {}).get("landmark_hints") or ()),
                    inferred_category=str((cand_match or {}).get("inferred_category") or (prof_match or {}).get("category") or ""),
                    polarity="recommend",
                    recommended_dishes=list((cand_match or {}).get("recommended_dishes") or (prof_match or {}).get("recommended_dishes") or ()),
                    evidence_comment_refs=shop_refs,
                    evidence_quotes=shop_quotes[:6],
                )
            )

        call = SourceCall(
            source="xhs",
            operation="comments.search",
            success=True,
            data={
                "query": aspect,
                "comments": comm_rows,
                "count": len(comm_rows),
                "corpus_reused": True,
                "tool": "session.shop_dossier",
                "matched_shop_names": [c.core_brand for c in matched_cands],
            },
            raw_payload={"corpus_reused": True, "count": len(comm_rows)},
            metadata={"completeness": "complete", "corpus_reused": True},
        )
        return call, matched_cands, reused_profiles

    # Default: session.corpus_search
    arg_query = str(arguments.get("query") or "").strip()
    exclude_shown = bool(arguments.get("exclude_shown", False))
    effective_query = (
        f"{user_input}（补充检索线索：{arg_query}；注意：若用户原话同时包含『保留/筛选刚才的某类旧店』与『再搜某类新店』，必须将本会话记忆库中符合保留条件的旧店一并筛出！）"
        if (arg_query and arg_query not in user_input and user_input not in arg_query)
        else (user_input or arg_query)
    )

    temp_ctx = ConversationContext(
        conversation_history=list(context.conversation_history),
        last_intent=context.last_intent,
        last_recommendations=dict(context.last_recommendations),
        excluded_shops=(
            list(dict.fromkeys([*context.excluded_shops, *context.last_recommendations.keys()]))
            if exclude_shown
            else list(context.excluded_shops)
        ),
        accumulated_preferences=list(context.accumulated_preferences),
        turn_count=context.turn_count,
        target_city=context.target_city or corpus.target_city,
        session_id=context.session_id,
    )

    req_res = await requery_session_corpus(
        effective_query,
        corpus=corpus,
        context=temp_ctx,
        llm_caller=llm_caller,
    )

    matched_cands = []
    reused_profiles = []
    comm_rows = []
    seen_comm_ids: set[str] = set()

    for idx_r, rec in enumerate(req_res.recommendations, start=1):
        sp = rec.shop_profile or {}
        ev_sum = rec.evidence_summary or {}
        why_reason = str(ev_sum.get("requeryReason") or (rec.pros[0] if rec.pros else "")).strip()
        if sp.get("source") == "dianping" and (sp.get("rating") or sp.get("average_price") or sp.get("images")):
            reused_profiles.append(dict(sp))

        m_revs = sp.get("matched_reviews") if isinstance(sp.get("matched_reviews"), list) else []
        quotes: list[str] = []
        if why_reason:
            quotes.append(why_reason)
        for mr in m_revs:
            if not isinstance(mr, Mapping):
                continue
            mc = str(mr.get("content") or "").strip()
            if mc and mc not in quotes:
                quotes.append(mc)
            rid = str(mr.get("reviewId") or f"corpus_rev_{idx_r}_{len(comm_rows)}")
            if rid not in seen_comm_ids:
                seen_comm_ids.add(rid)
                comm_rows.append(
                    {
                        "id": rid,
                        "comment_id": rid,
                        "note_id": f"corpus_note_{idx_r}",
                        "note_title": str(mr.get("noteTitle") or "会话历史采集笔记"),
                        "content": mc,
                        "likes": int(mr.get("likes") or 0),
                        "mentioned_shops": [rec.name],
                        "mentioned_dishes": list(rec.features[:4]),
                    }
                )
        if not m_revs and quotes:
            syn_id = f"corpus_syn_{idx_r}"
            seen_comm_ids.add(syn_id)
            comm_rows.append(
                {
                    "id": syn_id,
                    "comment_id": syn_id,
                    "note_id": f"corpus_note_{idx_r}",
                    "note_title": "会话历史采集笔记",
                    "content": f"{rec.name}：{quotes[0]}",
                    "likes": 1,
                    "mentioned_shops": [rec.name],
                    "mentioned_dishes": list(rec.features[:4]),
                }
            )

        matched_cands.append(
            SemanticShopCandidate(
                core_brand=rec.name,
                aliases=[rec.name],
                district_hints=[str(ev_sum.get("resolvedDistrict") or "")] if ev_sum.get("resolvedDistrict") else [],
                landmark_hints=[rec.location] if rec.location else [],
                inferred_category=str(sp.get("category") or ""),
                polarity="recommend",
                recommended_dishes=list(rec.features[:6]),
                evidence_comment_refs=list(rec.evidence_refs) or [f"xhs:note:corpus_note_{idx_r}:comment:{syn_id}" if not m_revs else f"xhs:note:corpus_note_{idx_r}:comment:{m_revs[0].get('reviewId', 'c1')}"],
                evidence_quotes=quotes[:5] or [f"{rec.name} 契合本轮筛选"],
                resolved_district=str(ev_sum.get("resolvedDistrict") or ""),
                is_cross_district=bool(ev_sum.get("crossDistrictLabel")),
                cross_district_label=str(ev_sum.get("crossDistrictLabel") or ""),
            )
        )

    matched_shops_detail: list[dict[str, Any]] = []
    dist_counter: dict[str, int] = {}
    area_counter: dict[str, int] = {}
    for rec in req_res.recommendations:
        sp = rec.shop_profile or {}
        ev_sum = rec.evidence_summary or {}
        d_val = str(ev_sum.get("resolvedDistrict") or sp.get("district") or "").strip()
        a_val = str(rec.location or sp.get("business_area") or sp.get("region") or "").strip()
        addr_val = str(sp.get("address") or rec.location or "").strip()
        if d_val:
            dist_counter[d_val] = dist_counter.get(d_val, 0) + 1
        if a_val and a_val != d_val:
            area_counter[a_val] = area_counter.get(a_val, 0) + 1
        lng_v = sp.get("longitude")
        lat_v = sp.get("latitude")
        matched_shops_detail.append(
            {
                "name": rec.name,
                "category": str(sp.get("category") or ""),
                "district": d_val or None,
                "area": a_val or None,
                "address": addr_val or None,
                "longitude": lng_v,
                "latitude": lat_v,
                "location_coord": f"{lng_v},{lat_v}" if (lng_v and lat_v) else None,
                "opening_hours": sp.get("opening_hours") or sp.get("business_hours"),
                "rating": rec.rating or sp.get("rating"),
                "average_price": getattr(rec, "average_price", None) or sp.get("average_price"),
                "dishes": list(rec.features[:4]),
            }
        )

    call = SourceCall(
        source="xhs",
        operation="comments.search",
        success=True,
        data={
            "query": effective_query,
            "comments": comm_rows,
            "count": len(comm_rows),
            "corpus_reused": True,
            "tool": "session.corpus_search",
            "matched_shop_count": len(matched_cands),
            "matched_shop_names": [c.core_brand for c in matched_cands],
            "matched_shops_detail": matched_shops_detail,
            "spatial_summary": {
                "city": temp_ctx.target_city or corpus.target_city,
                "top_districts": [k for k, _ in sorted(dist_counter.items(), key=lambda kv: kv[1], reverse=True)[:3]],
                "top_areas": [k for k, _ in sorted(area_counter.items(), key=lambda kv: kv[1], reverse=True)[:5]],
            },
            "is_sufficient_alone": req_res.is_sufficient,
            "suggested_supplement_query": req_res.incremental_search_query,
            "direct_answer_notes": req_res.direct_answer_notes,
        },
        raw_payload={"corpus_reused": True, "matched_shop_count": len(matched_cands)},
        metadata={
            "completeness": "complete" if req_res.is_sufficient else "partial",
            "corpus_reused": True,
            "matched_shop_count": len(matched_cands),
        },
    )
    return call, matched_cands, reused_profiles
