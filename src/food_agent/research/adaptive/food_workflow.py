"""Production adapter for the adaptive Food investigation loop.

The adaptive engine deliberately knows nothing about MCP or Food.  This
module is the composition boundary for the Food use case:

* :class:`ManagedMcpToolPort` turns a semantic action into one call on the
  already policy-pinned MCP session;
* :class:`AdaptiveFoodResearchWorkflow` owns one session per turn, feeds the
  resulting observations through the Food Domain Pack, and projects the
  lossless run into the existing transport DTOs.

The adapter never interprets a provider payload by replacing it with a
summary.  The normalized Food projection is used for planning and rendering;
the original ``SourceCall`` values remain in ``AdaptiveWorkflowExecution.run``
and in the adaptive state audit payload.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from pydantic import TypeAdapter

from food_agent.contracts import (
    EPHEMERAL_GPS_ORIGIN_REF,
    USER_MEMORY_CAPABILITIES,
    AgentToolExecutionContext,
    ClientToolResultStatus,
    CommentEvidence,
    ContractPayload,
    CoordType,
    ExecutionTarget,
    InsightClaim,
    JsonValue,
    PlatformChannel,
    ResearchGap,
    ResearchOutcome,
    ResearchRunResult,
    ShopProfile,
    SourceCall,
    SourceEnvelope,
    ToolCapabilityMetadata,
    XhsNoteLead,
    build_user_memory_tool_descriptors,
    get_edge_mcp_runtime,
    get_edge_turn_context,
    get_user_memory_runtime,
    negotiate_capability,
    note_platform_challenge,
    resolve_edge_capability_spec,
)
from food_agent.contracts import (
    ObservationKind as TelemetryObservationKind,
)
from food_agent.contracts import (
    ObservationOutcome as TelemetryObservationOutcome,
)
from food_agent.research.spatial_projection import (
    current_shanghai_clock,
    extract_spatial_plan,
    has_spatial_or_itinerary_cues,
    has_travel_synergy_cues,
    normalize_pinboard_candidates,
)
from food_agent.contracts.adaptive_investigation import (
    ObservationEnvelope as CanonicalObservationEnvelope,
    ObservationOutcome,
)
from food_agent.domain_packs.food.adaptive_pack import (
    FoodAdaptationResult,
    FoodAdaptivePack,
    FoodEntityType,
    ObservationEnvelope,
)
from food_agent.domain_packs.food.adaptive_pack import (
    provider_comment_items as food_provider_comment_items,
)
from food_agent.domain_packs.food.adaptive_pack import (
    provider_items as food_provider_items,
)
from food_agent.domain_packs.food.adaptive_pack import (
    provider_metadata as food_provider_metadata,
)
from food_agent.domain_packs.food.intent import FoodSearchIntent
from food_agent.domain_packs.food.semantic_resolver import (
    AsyncJsonLLMCaller,
    SemanticShopCandidate,
    UserIntentConstraint,
    brand_similarity,
    build_dianping_search_queries,
    build_xhs_colloquial_queries,
    evaluate_cross_district,
    extract_brand_kernel,
    extract_candidates_batch_llm,
    homophone_skeleton,
    infer_suzhou_or_city_district,
    is_cuisine_compatible,
    is_substantive_diner_comment,
    merge_semantic_candidates,
    parse_user_intent_constraints,
    resolve_dianping_matches_batch,
    resolve_turn_intent_with_memory,
    score_dianping_hit,
)
from food_agent.schemas import (
    ConversationContext,
    RestaurantRecommendation,
    XHSFoodResponse,
)
from food_agent.schemas.restaurant import MustTryItem
from food_agent.services.edge_mcp.ephemeral_origin import (
    convert_origin_for_amap,
    strip_raw_gps_from_payload,
)
from food_agent.services.llm_service import make_fast_json_llm_caller
from food_agent.services.session_corpus_store import (
    SessionCorpusRecord,
    get_session_corpus_store,
)
from food_agent.services.shared_knowledge_store import (
    SharedKnowledgeStore,
    compute_xhs_public_pool_key,
    count_nested_comments,
    get_shared_knowledge_store,
)
from food_agent.services.user_storage import get_user_storage_service

from ..evidence import EvidenceLedger
from ..mcp import ManagedMcpToolSession, unwrap_single_request_input_schema
from ..session_corpus import (
    SESSION_CORPUS_CAPABILITIES,
    append_execution_to_session_corpus,
    build_session_corpus_tool_descriptors,
    build_session_memory_digest,
    execute_session_corpus_tool,
)
from .critic import AdaptiveCritic
from .engine import InvestigationLoop, InvestigationState
from .planner import AdaptivePlanner
from .scheduler import ActionScheduler
from .telemetry import recorder_for

SessionFactory = Callable[[], ManagedMcpToolSession | Awaitable[ManagedMcpToolSession]]
ProgressSink = Callable[[Mapping[str, Any]], Any]
_JSON_VALUE = TypeAdapter(JsonValue)


class FoodToolSource(StrEnum):
    """Provider selection used by the MCP adapter, never exposed to the model."""

    XHS = "xhs"
    DIANPING = "dianping"


@dataclass(frozen=True, slots=True)
class AdaptiveWorkflowExecution:
    """Result returned by the adaptive workflow transport boundary."""

    response: XHSFoodResponse
    run: ResearchRunResult
    intent: FoodSearchIntent | None = None
    state: InvestigationState | None = None
    adaptation: FoodAdaptationResult | None = None
    semantic_candidates: tuple[SemanticShopCandidate, ...] = ()


# The transport facade only relies on these three attributes.  Keeping the
# name discoverable makes migration from the old workflow explicit without
# importing the old implementation back into the new route.
WorkflowExecution = AdaptiveWorkflowExecution


class ManagedMcpToolPort:
    """Route semantic actions through one managed, pinned MCP session.

    A Planner only emits a capability such as ``comments.search``.  It never
    receives a provider tool name, account token, or hidden execution
    context.  The session resolves the approved public tool and performs the
    schema translation at the boundary.
    """

    _XHS_CAPABILITIES = frozenset({
        "notes.search",
        "notes.detail",
        "comments.search",
        "comments.analyze",
    })
    _DIANPING_CAPABILITIES = frozenset({
        "places.search",
        "places.detail",
        "reviews.search",
        "dianping.search",
        "dianping.detail",
        "dianping.reviews",
    })
    _GEO_CAPABILITIES = frozenset({
        "geo.resolve_location",
        "geo.search_around",
        "geo.route_plan",
        "geo.distance_matrix",
        "geo.weather",
        "geo.time_check",
    })

    def __init__(
        self,
        session: ManagedMcpToolSession,
        *,
        capabilities: Iterable[str] | None = None,
        observation_recorder: Any | None = None,
        target_city: str | None = None,
        user_query: str = "",
        llm_caller: AsyncJsonLLMCaller | None = None,
        progress_sink: ProgressSink | None = None,
        session_corpus: SessionCorpusRecord | None = None,
        conversation_context: ConversationContext | None = None,
        resolved_intent: UserIntentConstraint | None = None,
        shared_store: SharedKnowledgeStore | None = None,
    ) -> None:
        self.session = session
        self._observation_recorder = observation_recorder
        self._progress_sink = progress_sink
        self._session_corpus = session_corpus
        self._conversation_context = conversation_context
        self._shared_store = shared_store or get_shared_knowledge_store()
        self._capabilities = (
            frozenset(str(item) for item in capabilities)
            if capabilities is not None
            else None
        )
        self.user_query = user_query
        self._llm_caller = llm_caller
        self.intent: UserIntentConstraint = resolved_intent or parse_user_intent_constraints(
            user_query, fallback_city=target_city
        )
        self.target_city = self.intent.target_city or target_city
        self._streamed_note_ids: set[str] = set()
        self._streamed_candidate_keys: set[str] = set()
        self._streamed_dp_keys: set[str] = set()
        self._total_notes_done: int = 0
        self._total_comments_collected: int = 0
        self._pending_comment_batch: list[dict[str, Any]] = []
        self._processed_comment_refs: set[str] = set()
        self._expanded_colloquial_districts: set[str] = set()
        self._semantic_batch_tasks: list[asyncio.Task[None]] = []
        self._semantic_lock = asyncio.Lock()
        self._semantic_sem = asyncio.Semaphore(2)
        self.semantic_candidates: list[SemanticShopCandidate] = []
        self.semantic_batches_ran: bool = False
        self.corpus_tool_invoked: bool = False
        self.external_xhs_invoked: bool = False
        self.shared_xhs_pool_reused: bool = False
        self.shared_xhs_note_hits: int = 0
        self.geo_direct_hits: int = 0
        self._reused_shared_pool_keys: set[str] = set()
        self.reused_corpus_profiles: list[dict[str, Any]] = []

    @property
    def progress_sink(self) -> ProgressSink | None:
        return self._progress_sink

    @property
    def llm_caller(self) -> AsyncJsonLLMCaller | None:
        return self._llm_caller

    @property
    def streamed_dp_keys(self) -> set[str]:
        return self._streamed_dp_keys

    @property
    def processed_comment_refs(self) -> set[str]:
        return self._processed_comment_refs

    async def flush_semantic_comment_batch(self, batch: list[dict[str, Any]]) -> None:
        await self._flush_semantic_comment_batch(batch)

    @property
    def capabilities(self) -> frozenset[str] | None:
        """The capability snapshot visible to the scheduler's policy guard."""

        return self._capabilities

    @property
    def snapshot_ref(self) -> str | None:
        return self.session.snapshot_ref

    def supports_cloud_capability(self, platform: PlatformChannel | str, cap: str) -> bool:
        """Public check whether the pinned cloud MCP session supports `(platform, cap)`."""
        plat = platform if isinstance(platform, PlatformChannel) else PlatformChannel(str(platform))
        return self._session_supports(plat, cap)

    def _session_supports(self, platform: PlatformChannel, cap: str) -> bool:
        if self._capabilities is not None and cap not in self._capabilities:
            found_prefixed = any(
                c == cap or c.endswith(f".{cap}") for c in self._capabilities
            )
            if not found_prefixed:
                return False
        snapshot = getattr(self.session, "snapshot", None)
        projection = getattr(snapshot, "projection", None)
        if not projection:
            return False
        for item in projection:
            if getattr(item, "platform", None) != platform:
                continue
            for raw_attr in (getattr(item, "capability", ""), getattr(item, "public_name", "")):
                val = str(raw_attr or "")
                for prefix in (platform.value, "xhs_pc", "xhs", "dianping", "dp", "ctrip", "geo"):
                    if val.startswith(prefix + "."):
                        val = val[len(prefix) + 1 :]
                        break
                if val == cap or str(raw_attr or "") == cap:
                    return True
        return False

    async def _flush_semantic_comment_batch(self, batch: list[dict[str, Any]]) -> None:
        if not batch:
            return
        async with self._semantic_sem:
            extracted = await extract_candidates_batch_llm(
                batch,
                intent=self.intent,
                llm_caller=self._llm_caller,
            )
        async with self._semantic_lock:
            self.semantic_batches_ran = True
            if not extracted:
                return
            self.semantic_candidates = merge_semantic_candidates(
                [*self.semantic_candidates, *extracted],
                intent=self.intent,
            )
            if self._progress_sink is None:
                return
            pos_list = [
                c
                for c in self.semantic_candidates
                if c.polarity in {"recommend", "mixed"} and c.evidence_quotes
            ]
            for cand in pos_list:
                ckey = homophone_skeleton(
                    extract_brand_kernel(cand.core_brand) or _clean_shop_name_for_match(cand.core_brand)
                )
                if not ckey:
                    continue
                is_new = ckey not in self._streamed_candidate_keys
                self._streamed_candidate_keys.add(ckey)
                total_cands = len(self._streamed_candidate_keys)
                if cand.is_cross_district and cand.cross_district_label:
                    loc_part = f" · {cand.cross_district_label}"
                elif cand.landmark_hints:
                    loc_part = f" · {cand.landmark_hints[0][:10]}"
                elif cand.district_hints:
                    loc_part = f" · {cand.district_hints[0][:8]}"
                else:
                    loc_part = ""
                note_src = cand.source_note_titles[0][:12] if cand.source_note_titles else ""
                suffix = f"（来自《{note_src}》评论）" if note_src else ""
                if is_new or cand.is_cross_district:
                    await _notify(
                        self._progress_sink,
                        "tool_item",
                        step="step3",
                        item_type="candidate_found",
                        item_id=f"cand:{ckey}",
                        shop_name=cand.core_brand,
                        title=f"{cand.core_brand}{loc_part}{suffix}",
                        done=True,
                        active=False,
                        total_candidates=total_cands,
                        message=f"智能筛出 {total_cands} 家契合意图的候选门店",
                    )

    async def flush_all_semantic_batches(self) -> None:
        if self._pending_comment_batch:
            rem = self._pending_comment_batch[:]
            self._pending_comment_batch.clear()
            self._semantic_batch_tasks.append(
                asyncio.create_task(self._flush_semantic_comment_batch(rem))
            )
        if self._semantic_batch_tasks:
            pending = list(self._semantic_batch_tasks)
            self._semantic_batch_tasks.clear()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _ingest_comments_into_semantic_queue(
        self,
        *,
        note_id: str,
        note_title_short: str,
        raw_comm_rows: Any,
    ) -> None:
        if not isinstance(raw_comm_rows, (list, tuple)):
            return
        stack_c: list[Mapping[str, Any]] = [c for c in raw_comm_rows if isinstance(c, Mapping)]
        seen_cids: set[str] = set()
        while stack_c:
            c_obj = stack_c.pop(0)
            cid = str(c_obj.get("comment_id") or c_obj.get("id") or "")
            if cid:
                if cid in seen_cids:
                    continue
                seen_cids.add(cid)
            ct = str(c_obj.get("content") or c_obj.get("text") or c_obj.get("comment") or "").strip()
            tags_raw = c_obj.get("tags") or c_obj.get("show_tags") or ()
            is_author = isinstance(tags_raw, (list, tuple)) and "is_author" in tags_raw
            if not is_author and is_substantive_diner_comment(ct):
                ev_ref = f"xhs:note:{note_id}:comment:{cid}" if cid else f"xhs:note:{note_id}:{hash(ct)}"
                if ev_ref not in self._processed_comment_refs:
                    self._processed_comment_refs.add(ev_ref)
                    self._pending_comment_batch.append(
                        {
                            "note_id": note_id,
                            "comment_id": cid,
                            "note_title": note_title_short,
                            "text": ct,
                            "evidence_ref": f"xhs:note:{note_id}:comment:{cid}" if cid else f"xhs:note:{note_id}",
                        }
                    )
            for rk in ("replies_detail", "sub_comments", "subComments", "reply_list"):
                r_sub = c_obj.get(rk)
                if isinstance(r_sub, (list, tuple)):
                    for sr in r_sub:
                        if isinstance(sr, Mapping):
                            stack_c.append(sr)
        while len(self._pending_comment_batch) >= 28:
            batch_slice = self._pending_comment_batch[:36]
            self._pending_comment_batch = self._pending_comment_batch[36:]
            self._semantic_batch_tasks.append(
                asyncio.create_task(self._flush_semantic_comment_batch(batch_slice))
            )

    async def _try_shared_xhs_pool_hit(
        self,
        platform: PlatformChannel,
        effective_args: Mapping[str, Any],
    ) -> SourceCall | None:
        raw_query_str = str(effective_args.get("query") or effective_args.get("keyword") or "").strip()
        if not raw_query_str or bool(effective_args.get("force_refresh")):
            return None
        # On the first lookup of a turn, prefer the user's original query intent so Planner
        # keyword expansions (e.g. adding "家常菜/聚餐") still hit the city's public pool;
        # on subsequent rounds (if Critic asks for targeted follow-up), use `raw_query_str`.
        basis_query = (
            self.user_query
            if (self.user_query and not self._reused_shared_pool_keys)
            else raw_query_str
        )
        pool_key, norm_city, _, _ = compute_xhs_public_pool_key(
            basis_query,
            target_city=self.target_city,
            target_district=self.intent.target_district,
        )
        # Escape-hatch: if this investigation run already consumed this public pool once
        # and the Planner/Critic issued a second search, bypass cache to perform live incremental recall!
        if pool_key in self._reused_shared_pool_keys:
            return None

        cached_notes = await self._shared_store.get_cached_xhs_search_pool(pool_key)
        if not cached_notes:
            return None

        self._reused_shared_pool_keys.add(pool_key)
        self.shared_xhs_pool_reused = True
        total_notes = len(cached_notes)
        total_comms = sum(
            int(n.get("comment_collected_count") or count_nested_comments(n.get("comments")))
            for n in cached_notes
        )
        self._total_notes_done += total_notes
        self._total_comments_collected += total_comms

        await _notify(
            self._progress_sink,
            "tool_item",
            step="step2",
            item_type="corpus_lookup",
            item_id=f"shared_pool:{pool_key}",
            title=f"复用 {norm_city or '同城'} 公共原始语料池（{total_notes} 篇笔记 · {total_comms} 条食客评论）",
            done=False,
            active=True,
            message="已命中跨用户共享原始证据池，正在按您的个人偏好独立筛选候选门店…",
        )

        for idx, row in enumerate(cached_notes, start=1):
            nid = str(row.get("note_id") or row.get("id") or f"note_{idx}")
            card_map = row.get("note_card") if isinstance(row.get("note_card"), Mapping) else {}
            ntitle = str(
                row.get("title")
                or row.get("display_title")
                or card_map.get("display_title")
                or row.get("desc")
                or f"小红书探店笔记 #{idx}"
            ).strip()
            ntitle_short = ntitle[:34] + ("…" if len(ntitle) > 34 else "")
            await self._ingest_comments_into_semantic_queue(
                note_id=nid,
                note_title_short=ntitle_short,
                raw_comm_rows=row.get("comments"),
            )
        await self.flush_all_semantic_batches()

        await _notify(
            self._progress_sink,
            "tool_item",
            step="step2",
            item_type="corpus_lookup",
            item_id=f"shared_pool:{pool_key}",
            title=f"同城公共语料池直出完成（{total_notes} 篇笔记 · {total_comms} 条评论，零重复爬取）",
            done=True,
            active=False,
            message=f"已从共享原始评论池按当前偏好筛出 {len(self._streamed_candidate_keys)} 家候选店",
        )

        merged_payload = {
            "status": "success",
            "query": raw_query_str,
            "items": cached_notes,
            "count": total_notes,
            "total_count": total_notes,
            "evidence_mode": "detail_and_comments",
            "shared_pool_hit": True,
            "pool_key": pool_key,
            "provenance": {"source": "xhs_shared_pool", "operation": "notes.search"},
        }
        return SourceCall(
            source=platform.value,
            operation="notes.search",
            success=True,
            data=cast(JsonValue, _json_safe(merged_payload)),
            metadata={"shared_pool_hit": True, "pool_key": pool_key},
        )

    async def _stream_xhs_notes_search(
        self,
        platform: PlatformChannel,
        effective_args: dict[str, Any],
    ) -> SourceCall:
        shared_hit = await self._try_shared_xhs_pool_hit(platform, effective_args)
        if shared_hit is not None:
            return shared_hit

        self.external_xhs_invoked = True
        want_details = bool(effective_args.get("include_details", True))
        want_comments = bool(effective_args.get("include_comments", True)) and int(
            effective_args.get("max_comments", 20) or 0
        ) > 0
        can_detail = self._session_supports(platform, "notes.detail")
        can_comments = self._session_supports(platform, "comments.search")

        if not ((want_details or want_comments) and (can_detail or can_comments)):
            return await self.session.call(platform, "notes.search", effective_args)

        raw_query_str = str(effective_args.get("query") or effective_args.get("keyword") or "").strip()
        colloquial_queries = build_xhs_colloquial_queries(raw_query_str, self.intent)
        primary_query = colloquial_queries[0] if colloquial_queries else raw_query_str

        fast_args = {
            **effective_args,
            "include_details": False,
            "include_comments": False,
        }
        if primary_query:
            if "query" in fast_args:
                fast_args["query"] = primary_query
            elif "keyword" in fast_args:
                fast_args["keyword"] = primary_query

        search_call = await self.session.call(platform, "notes.search", fast_args)
        if not search_call.success:
            return search_call

        base_items = [
            dict(row)
            for row in food_provider_items(search_call.data, operation="notes.search")
            if isinstance(row, Mapping)
        ]

        # Dual colloquial district recall (e.g. '虎丘' -> '苏州狮山' / '苏州新区') when primary recall is narrow
        extra_colloquial = colloquial_queries[1:3]
        if (
            extra_colloquial
            and self.intent.target_district
            and self.intent.target_district not in self._expanded_colloquial_districts
            and (len(base_items) < 16 or "虎丘" in raw_query_str or "工业园区" in raw_query_str)
        ):
            self._expanded_colloquial_districts.add(self.intent.target_district)
            seen_nids = {
                str(r.get("note_id") or r.get("id") or "")
                for r in base_items
                if r.get("note_id") or r.get("id")
            }

            async def _fetch_colloquial(extra_q: str) -> list[dict[str, Any]]:
                sub_args = dict(fast_args)
                if "query" in sub_args or "keyword" not in sub_args:
                    sub_args["query"] = extra_q
                else:
                    sub_args["keyword"] = extra_q
                with suppress(Exception):
                    sub_call = await self.session.call(platform, "notes.search", sub_args)
                    if sub_call.success:
                        return [
                            {**dict(row), "search_query": extra_q}
                            for row in food_provider_items(sub_call.data, operation="notes.search")
                            if isinstance(row, Mapping)
                        ]
                return []

            extra_lists = await asyncio.gather(*(_fetch_colloquial(eq) for eq in extra_colloquial))
            for extra_rows in extra_lists:
                for erow in extra_rows:
                    enid = str(erow.get("note_id") or erow.get("id") or "")
                    if not enid or enid in seen_nids:
                        continue
                    seen_nids.add(enid)
                    base_items.append(erow)
                    if len(base_items) >= 22:
                        break
                if len(base_items) >= 22:
                    break

        if not base_items:
            return search_call

        total_notes = len(base_items)
        for idx, row in enumerate(base_items, start=1):
            nid = str(row.get("note_id") or row.get("id") or f"note_{idx}")
            card_map = row.get("note_card") if isinstance(row.get("note_card"), Mapping) else {}
            ntitle = str(
                row.get("title")
                or row.get("display_title")
                or card_map.get("display_title")
                or row.get("summary")
                or row.get("desc")
                or f"小红书探店笔记 #{idx}"
            ).strip()
            ntitle_short = ntitle[:36] + ("…" if len(ntitle) > 36 else "")
            if nid not in self._streamed_note_ids:
                self._streamed_note_ids.add(nid)
                await _notify(
                    self._progress_sink,
                    "tool_item",
                    step="step2",
                    item_type="note_found",
                    item_id=f"note:{nid}",
                    note_id=nid,
                    index=idx,
                    total=total_notes,
                    title=f"《{ntitle_short}》· 正在深挖评论…",
                    done=False,
                    active=True,
                    message=f"检索到 {total_notes} 篇笔记，正在逐篇采集评论 (0/{total_notes})",
                )

        sem = asyncio.Semaphore(2)
        max_comments = min(int(effective_args.get("max_comments", 20) or 20), 20)
        # Top-level comment pages already embed inline sub_comments; disabling extra
        # inner-reply pagination avoids triggering XHS 300013 burst rate-limits.
        include_replies = False

        def _count_and_extract_comment_texts(raw_comms: Any) -> tuple[int, list[str]]:
            if not isinstance(raw_comms, (list, tuple)):
                return 0, []
            total = 0
            diner_texts: list[str] = []
            stack: list[Mapping[str, Any]] = [c for c in raw_comms if isinstance(c, Mapping)]
            visited_ids: set[str] = set()
            while stack:
                c_item = stack.pop(0)
                cid = str(c_item.get("comment_id") or c_item.get("id") or "")
                if cid:
                    if cid in visited_ids:
                        continue
                    visited_ids.add(cid)
                ct = c_item.get("content") or c_item.get("text") or c_item.get("comment")
                if ct:
                    total += 1
                    tags_raw = c_item.get("tags") or c_item.get("show_tags") or ()
                    is_author = isinstance(tags_raw, (list, tuple)) and "is_author" in tags_raw
                    if not is_author:
                        diner_texts.append(str(ct))
                for r_key in ("replies_detail", "sub_comments", "subComments", "reply_list"):
                    r_list = c_item.get(r_key)
                    if isinstance(r_list, (list, tuple)):
                        for r_item in r_list:
                            if isinstance(r_item, Mapping):
                                stack.append(r_item)
            return total, diner_texts

        async def _enrich_one(rank: int, base_row: dict[str, Any]) -> tuple[int, dict[str, Any], int]:
            nid = str(base_row.get("note_id") or base_row.get("id") or "")
            if not nid:
                return rank, base_row, 0

            # L1 atomic note/comment reuse: if any earlier user already crawled this note_id, serve locally!
            if not bool(effective_args.get("force_refresh")):
                cached_note = await self._shared_store.get_cached_xhs_note(
                    nid,
                    require_details=bool(want_details and can_detail),
                    require_comments=bool(want_comments and (can_detail or can_comments)),
                )
                if cached_note is not None:
                    self.shared_xhs_note_hits += 1
                    merged_cached = dict(base_row)
                    merged_cached.update(cached_note)
                    merged_cached["search_rank"] = base_row.get("search_rank", rank + 1)
                    if base_row.get("search_query"):
                        merged_cached["search_query"] = base_row["search_query"]
                    c_len_cached, _ = _count_and_extract_comment_texts(merged_cached.get("comments"))
                    merged_cached["comment_collected_count"] = c_len_cached
                    return rank, merged_cached, c_len_cached

            async with sem:
                if rank > 0:
                    await asyncio.sleep(0.15)
                merged = dict(base_row)
                if want_details and can_detail:
                    detail_call = await self.session.call(
                        platform,
                        "notes.detail",
                        {
                            "note_id": nid,
                            "include_comments": want_comments,
                            "max_comments": max_comments,
                            "include_replies": include_replies,
                        },
                    )
                    if detail_call.success:
                        detail_items = food_provider_items(detail_call.data, operation="notes.detail")
                        if detail_items and isinstance(detail_items[0], Mapping):
                            for k, v in detail_items[0].items():
                                if v not in (None, "", [], {}) or k not in merged:
                                    merged[k] = v
                            merged["search_rank"] = base_row.get("search_rank", rank + 1)
                            if base_row.get("search_query"):
                                merged["search_query"] = base_row["search_query"]
                            c_len, _ = _count_and_extract_comment_texts(merged.get("comments"))
                            merged["comment_collected_count"] = c_len
                            merged["comment_count"] = max(
                                int(merged.get("comment_count") or base_row.get("comment_count") or 0),
                                c_len,
                            )
                            return rank, merged, c_len
                if want_comments and can_comments:
                    comm_call = await self.session.call(
                        platform,
                        "comments.search",
                        {
                            "note_id": nid,
                            "max_comments": max_comments,
                            "include_replies": include_replies,
                        },
                    )
                    if comm_call.success:
                        c_rows = [
                            dict(c)
                            for c in food_provider_items(comm_call.data, operation="comments.search")
                            if isinstance(c, Mapping)
                        ]
                        merged["comments"] = c_rows
                        c_len, _ = _count_and_extract_comment_texts(c_rows)
                        merged["comment_collected_count"] = c_len
                        merged["comment_count"] = max(
                            int(merged.get("comment_count") or base_row.get("comment_count") or 0),
                            c_len,
                        )
                        return rank, merged, c_len
                c_len, _ = _count_and_extract_comment_texts(merged.get("comments"))
                return rank, merged, c_len

        enriched_by_rank: dict[int, dict[str, Any]] = {}
        wave_done = 0
        tasks = [asyncio.create_task(_enrich_one(i, r)) for i, r in enumerate(base_items)]
        try:
            for fut in asyncio.as_completed(tasks):
                rank, enriched_row, c_count = await fut
                enriched_by_rank[rank] = enriched_row
                wave_done += 1
                self._total_notes_done += 1
                self._total_comments_collected += c_count

                nid = str(enriched_row.get("note_id") or enriched_row.get("id") or f"note_{rank + 1}")
                card_map = (
                    enriched_row.get("note_card")
                    if isinstance(enriched_row.get("note_card"), Mapping)
                    else {}
                )
                ntitle = str(
                    enriched_row.get("title")
                    or enriched_row.get("display_title")
                    or card_map.get("display_title")
                    or enriched_row.get("summary")
                    or enriched_row.get("desc")
                    or f"小红书探店笔记 #{rank + 1}"
                ).strip()
                ntitle_short = ntitle[:34] + ("…" if len(ntitle) > 34 else "")
                await _notify(
                    self._progress_sink,
                    "tool_item",
                    step="step2",
                    item_type="note_comments",
                    item_id=f"note:{nid}",
                    note_id=nid,
                    title=f"《{ntitle_short}》· {c_count} 条评论",
                    comment_count=c_count,
                    done_count=wave_done,
                    total_count=total_notes,
                    total_comments=self._total_comments_collected,
                    done=True,
                    active=False,
                    message=f"已采集 {self._total_notes_done} 篇笔记、{self._total_comments_collected} 条评论 ({wave_done}/{total_notes})",
                )
                raw_comm_rows = enriched_row.get("comments")
                if isinstance(raw_comm_rows, (list, tuple)):
                    stack_c: list[Mapping[str, Any]] = [c for c in raw_comm_rows if isinstance(c, Mapping)]
                    seen_cids: set[str] = set()
                    while stack_c:
                        c_obj = stack_c.pop(0)
                        cid = str(c_obj.get("comment_id") or c_obj.get("id") or "")
                        if cid:
                            if cid in seen_cids:
                                continue
                            seen_cids.add(cid)
                        ct = str(c_obj.get("content") or c_obj.get("text") or c_obj.get("comment") or "").strip()
                        tags_raw = c_obj.get("tags") or c_obj.get("show_tags") or ()
                        is_author = isinstance(tags_raw, (list, tuple)) and "is_author" in tags_raw
                        if not is_author and is_substantive_diner_comment(ct):
                            ev_ref = f"xhs:note:{nid}:comment:{cid}" if cid else f"xhs:note:{nid}:{hash(ct)}"
                            if ev_ref not in self._processed_comment_refs:
                                self._processed_comment_refs.add(ev_ref)
                                self._pending_comment_batch.append(
                                    {
                                        "note_id": nid,
                                        "comment_id": cid,
                                        "note_title": ntitle_short,
                                        "text": ct,
                                        "evidence_ref": f"xhs:note:{nid}:comment:{cid}" if cid else f"xhs:note:{nid}",
                                    }
                                )
                        for rk in ("replies_detail", "sub_comments", "subComments", "reply_list"):
                            r_sub = c_obj.get(rk)
                            if isinstance(r_sub, (list, tuple)):
                                for sr in r_sub:
                                    if isinstance(sr, Mapping):
                                        stack_c.append(sr)
                    if len(self._pending_comment_batch) >= 28:
                        batch_slice = self._pending_comment_batch[:36]
                        self._pending_comment_batch = self._pending_comment_batch[36:]
                        self._semantic_batch_tasks.append(
                            asyncio.create_task(self._flush_semantic_comment_batch(batch_slice))
                        )
            await self.flush_all_semantic_batches()
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            for bt in self._semantic_batch_tasks:
                if not bt.done():
                    bt.cancel()
            raise

        ordered_items = [enriched_by_rank.get(i, base_items[i]) for i in range(total_notes)]
        pool_key_save, norm_city_save, norm_dist_save, topic_scope_save = compute_xhs_public_pool_key(
            raw_query_str,
            target_city=self.target_city,
            target_district=self.intent.target_district,
        )
        with suppress(Exception):
            await self._shared_store.save_xhs_search_pool(
                pool_key=pool_key_save,
                city=norm_city_save,
                district=norm_dist_save,
                topic_scope=topic_scope_save,
                raw_query=raw_query_str,
                notes=ordered_items,
            )
            self._reused_shared_pool_keys.add(pool_key_save)
        base_data = search_call.data
        if isinstance(base_data, Mapping):
            merged_payload: dict[str, Any] = dict(base_data)
            if "structuredContent" in merged_payload and isinstance(merged_payload["structuredContent"], Mapping):
                sc = dict(merged_payload["structuredContent"])
                sc["items"] = ordered_items
                sc["count"] = len(ordered_items)
                sc["evidence_mode"] = "detail_and_comments"
                merged_payload["structuredContent"] = sc
                if isinstance(merged_payload.get("content"), list):
                    merged_payload["content"] = [{"type": "json", "json": sc}]
            else:
                merged_payload["items"] = ordered_items
                merged_payload["count"] = len(ordered_items)
                merged_payload["evidence_mode"] = "detail_and_comments"
        else:
            merged_payload = {
                "status": "success",
                "query": str(effective_args.get("query") or ""),
                "items": ordered_items,
                "count": len(ordered_items),
                "total_count": len(ordered_items),
                "evidence_mode": "detail_and_comments",
                "provenance": {"source": "xhs", "operation": "notes.search"},
            }
        return search_call.model_copy(
            update={"data": cast(JsonValue, _json_safe(merged_payload))}
        )

    async def call(
        self,
        capability: str,
        arguments: Mapping[str, Any],
        action: Any | None = None,
    ) -> SourceCall:
        stripped_cap = capability.removeprefix("session_memory.").removeprefix("user_memory.")
        if stripped_cap in USER_MEMORY_CAPABILITIES:
            subj = getattr(self._conversation_context, "subject_key", "") or ""
            sid_now = getattr(self._conversation_context, "session_id", "") or ""
            await _notify(
                self._progress_sink,
                "tool_item",
                step="step_corpus",
                item_type="corpus_lookup",
                item_id="user_memory:search",
                title="检索用户跨会话长期记忆与历史探店档案 (pgvector + MemoryRecords)...",
                done=False,
                active=True,
            )
            um_call, um_profs = await get_user_memory_runtime().execute_user_memory_search_tool(
                arguments,
                subject_ref=subj,
                current_session_id=sid_now,
            )
            if um_profs:
                self.reused_corpus_profiles.extend(um_profs)
            await _notify(
                self._progress_sink,
                "tool_item",
                step="step_corpus",
                item_type="corpus_lookup",
                item_id="user_memory:search",
                title=f"已调取跨会话长期记忆（命中 {len((um_call.data or {}).get('comments') or ())} 条历史线索）",
                done=True,
                active=False,
            )
            return um_call

        if stripped_cap in SESSION_CORPUS_CAPABILITIES and self._session_corpus is not None:
            self.corpus_tool_invoked = True
            await _notify(
                self._progress_sink,
                "workflow_stage",
                stage="corpus_searching",
                capability=stripped_cap,
            )
            await _notify(
                self._progress_sink,
                "tool_item",
                step="step_corpus",
                item_type="corpus_lookup",
                item_id=f"corpus:{stripped_cap}",
                title=(
                    f"复用会话记忆语料（{len(self._session_corpus.notes)} 篇笔记 · "
                    f"{len(self._session_corpus.comments)} 条评论 · "
                    f"{len(self._session_corpus.candidates)} 家门店）"
                ),
                done=False,
                active=True,
                message="正在从会话记忆筛选候选门店与空间分布...",
            )
            c_call, c_cands, c_profs = await execute_session_corpus_tool(
                stripped_cap,
                arguments,
                corpus=self._session_corpus,
                context=self._conversation_context or ConversationContext(),
                user_input=self.user_query,
                llm_caller=self._llm_caller,
            )
            if c_profs:
                self.reused_corpus_profiles.extend(c_profs)
            async with self._semantic_lock:
                self.semantic_batches_ran = True
                if c_cands:
                    self.semantic_candidates = merge_semantic_candidates(
                        [*self.semantic_candidates, *c_cands],
                        intent=self.intent,
                    )
                    if self._progress_sink is not None:
                        for cand in c_cands:
                            ckey = homophone_skeleton(
                                extract_brand_kernel(cand.core_brand) or _clean_shop_name_for_match(cand.core_brand)
                            )
                            if not ckey or ckey in self._streamed_candidate_keys:
                                continue
                            self._streamed_candidate_keys.add(ckey)
                            why_s = cand.evidence_quotes[0][:24] if cand.evidence_quotes else "契合本轮条件"
                            await _notify(
                                self._progress_sink,
                                "tool_item",
                                step="step3",
                                item_type="candidate_found",
                                item_id=f"cand:{ckey}",
                                shop_name=cand.core_brand,
                                title=f"{cand.core_brand} · {why_s}（会话记忆复用）",
                                done=True,
                                active=False,
                                total_candidates=len(self._streamed_candidate_keys),
                                message=f"已从会话记忆库筛出 {len(self._streamed_candidate_keys)} 家契合候选门店",
                            )
            spatial_hint_txt = ""
            if isinstance(c_call.data, Mapping):
                sp_sum = c_call.data.get("spatial_summary")
                if isinstance(sp_sum, Mapping):
                    cluster_bits = list(sp_sum.get("top_districts") or ())[:2] + list(sp_sum.get("top_areas") or ())[:2]
                    if cluster_bits:
                        spatial_hint_txt = f" · 集中于 {'/'.join(cluster_bits)}"
            await _notify(
                self._progress_sink,
                "tool_item",
                step="step_corpus",
                item_type="corpus_lookup",
                item_id=f"corpus:{stripped_cap}",
                title=f"已筛出 {len(c_cands)} 家目标餐饮门店{spatial_hint_txt}",
                done=True,
                active=False,
                message=f"已从历史语料筛出 {len(c_cands)} 家匹配门店{spatial_hint_txt}",
            )
            return c_call

        platform = self._platform_for(capability, action, arguments)
        normalized_cap = capability
        if platform == PlatformChannel("geo"):
            if not normalized_cap.startswith("geo.") and normalized_cap in {
                "resolve_location",
                "search_around",
                "route_plan",
                "distance_matrix",
                "weather",
                "time_check",
            }:
                normalized_cap = f"geo.{normalized_cap}"
        else:
            for p in (platform.value, "xhs_pc", "xhs", "dianping", "dp", "ctrip"):
                if normalized_cap.startswith(p + "."):
                    normalized_cap = normalized_cap[len(p) + 1:]
                    break
        effective_args = dict(arguments)
        if self.target_city:
            if normalized_cap in {"notes.search", "notes"}:
                query = str(effective_args.get("query") or effective_args.get("keyword") or "").strip()
                if query and self.target_city not in query:
                    if "query" in effective_args:
                        effective_args["query"] = f"{self.target_city} {query}"
                    if "keyword" in effective_args:
                        effective_args["keyword"] = f"{self.target_city} {query}"
            elif normalized_cap in {"places.search", "places", "shops.search"}:
                if not effective_args.get("city") and not effective_args.get("city_name"):
                    effective_args["city"] = self.target_city
                query = str(effective_args.get("keyword") or effective_args.get("query") or "").strip()
                active_city = str(effective_args.get("city") or effective_args.get("city_name") or self.target_city or "").strip()
                if active_city and query.startswith(active_city):
                    stripped_q = query[len(active_city) :].strip()
                    if len(stripped_q) >= 2:
                        query = stripped_q
                if query:
                    effective_args["keyword"] = query
            elif normalized_cap in {
                "geo.resolve_location",
                "geo.search_around",
                "geo.route_plan",
                "geo.distance_matrix",
                "geo.weather",
                "ctrip_hotel_search",
                "ctrip_hotel_detail",
                "ctrip_hotel_reviews",
            }:
                if not effective_args.get("city"):
                    effective_args["city"] = self.target_city
        dp_target = ""
        silent_dp_progress = bool(effective_args.pop("_silent_progress", False))
        if platform == PlatformChannel.DIANPING:
            await _notify(
                self._progress_sink,
                "workflow_stage",
                stage="dianping_enriching",
                capability=normalized_cap,
            )
            dp_target = str(
                effective_args.get("_shop_name")
                or effective_args.get("keyword")
                or effective_args.get("query")
                or effective_args.get("shop_id")
                or ""
            ).strip()
            effective_args.pop("_shop_name", None)
            if self._progress_sink is not None and dp_target and not silent_dp_progress:
                op_verb = (
                    "拉取食客评价与菜品实拍"
                    if normalized_cap.startswith("reviews.")
                    else "拉取门店详情与实拍图"
                    if normalized_cap.startswith("places.detail")
                    else "核验商户"
                )
                await _notify(
                    self._progress_sink,
                    "tool_item",
                    step="step5",
                    item_type="shop_verifying",
                    item_id=f"dp:{normalized_cap}:{dp_target}",
                    title=f"{op_verb}：{dp_target}",
                    done=False,
                    active=True,
                    message=f"正在{op_verb}：{dp_target}",
                )
        elif platform == PlatformChannel("ctrip"):
            await _notify(
                self._progress_sink,
                "workflow_stage",
                stage="ctrip_searching",
                capability=normalized_cap,
            )
            if self._progress_sink is not None:
                ctrip_active_lbl = (
                    f"检索携程酒店候选：{effective_args.get('city') or self.target_city or ''} {effective_args.get('area') or effective_args.get('keyword') or ''}".strip()
                    if normalized_cap == "ctrip_hotel_search"
                    else f"拉取酒店真实住客评价：ID {effective_args.get('hotel_id', '')}"
                    if normalized_cap == "ctrip_hotel_reviews"
                    else f"拉取酒店房型与设施详情：ID {effective_args.get('hotel_id', '')}"
                    if normalized_cap == "ctrip_hotel_detail"
                    else f"查询携程出行班次：{normalized_cap}"
                )
                await _notify(
                    self._progress_sink,
                    "tool_item",
                    step="step_ctrip",
                    item_type="ctrip_lookup",
                    item_id=f"ctrip:{normalized_cap}:{hash(str(effective_args)) % 100000}",
                    title=ctrip_active_lbl,
                    done=False,
                    active=True,
                    message=ctrip_active_lbl,
                )
        elif platform == PlatformChannel("geo"):
            await _notify(
                self._progress_sink,
                "workflow_stage",
                stage="geo_routing",
                capability=normalized_cap,
            )
        else:
            await _notify(
                self._progress_sink,
                "workflow_stage",
                stage="xhs_collecting",
                capability=normalized_cap,
            )
        started = monotonic()
        try:
            edge_result = await self._try_dispatch_via_edge(
                platform, normalized_cap, effective_args, action
            )
            if edge_result is not None:
                result = edge_result
            elif (
                self._progress_sink is not None
                and platform == PlatformChannel.XHS_PC
                and normalized_cap == "notes.search"
            ):
                result = await self._stream_xhs_notes_search(platform, effective_args)
            else:
                geo_cache_hit = False
                xhs_cache_hit = False
                if platform == PlatformChannel("geo") and normalized_cap != "geo.time_check":
                    geo_outbound_args, gps_err_call, used_ephemeral_gps = (
                        await self._resolve_ephemeral_gps_for_geo(normalized_cap, effective_args)
                    )
                    if gps_err_call is not None:
                        result = gps_err_call
                    elif used_ephemeral_gps:
                        raw_geo_res = await self.session.call(
                            platform, normalized_cap, geo_outbound_args
                        )
                        # Strip raw user origin coordinates from route/around observation before returning!
                        clean_data = (
                            strip_raw_gps_from_payload(raw_geo_res.data, replace_with_ref=False)
                            if raw_geo_res.data is not None
                            else None
                        )
                        if isinstance(clean_data, dict) and "origin" in clean_data and isinstance(clean_data["origin"], dict):
                            clean_data["origin"] = {
                                "name": str(clean_data["origin"].get("name") or "当前位置"),
                                "originRef": EPHEMERAL_GPS_ORIGIN_REF,
                            }
                        clean_raw = (
                            strip_raw_gps_from_payload(raw_geo_res.raw_payload, replace_with_ref=False)
                            if raw_geo_res.raw_payload is not None
                            else None
                        )
                        result = raw_geo_res.model_copy(
                            update={
                                "data": cast(JsonValue, _json_safe(clean_data)),
                                "raw_payload": cast(JsonValue, _json_safe(clean_raw)),
                                "metadata": {
                                    **dict(raw_geo_res.metadata),
                                    "ephemeral_origin_used": True,
                                    "shared_cache_bypassed": True,
                                },
                            }
                        )
                    else:
                        cached_geo = await self._shared_store.get_cached_geo_operation(
                            normalized_cap,
                            effective_args,
                            city=self.target_city or "",
                        )
                        if cached_geo is not None:
                            geo_cache_hit = True
                            self.geo_direct_hits += 1
                            result = SourceCall(
                                source=platform.value,
                                operation=normalized_cap,
                                success=True,
                                data=cast(JsonValue, _json_safe(cached_geo)),
                                metadata={"cache_hit": True},
                            )
                        else:
                            result = await self.session.call(platform, normalized_cap, effective_args)
                            if (
                                result.success
                                and isinstance(result.data, Mapping)
                                and result.data.get("status") == "ok"
                            ):
                                with suppress(Exception):
                                    await self._shared_store.save_geo_operation(
                                        normalized_cap,
                                        effective_args,
                                        result.data,
                                        city=self.target_city or "",
                                    )
                elif platform == PlatformChannel.XHS_PC and normalized_cap == "notes.search":
                    shared_hit = await self._try_shared_xhs_pool_hit(platform, effective_args)
                    if shared_hit is not None:
                        xhs_cache_hit = True
                        result = shared_hit
                    else:
                        self.external_xhs_invoked = True
                        result = await self.session.call(platform, normalized_cap, effective_args)
                        if result.success:
                            raw_q = str(effective_args.get("query") or effective_args.get("keyword") or "").strip()
                            s_items = [
                                dict(r)
                                for r in food_provider_items(result.data, operation="notes.search")
                                if isinstance(r, Mapping)
                            ]
                            if raw_q and s_items:
                                pk_s, nc_s, nd_s, ts_s = compute_xhs_public_pool_key(
                                    raw_q,
                                    target_city=self.target_city,
                                    target_district=self.intent.target_district,
                                )
                                with suppress(Exception):
                                    await self._shared_store.save_xhs_search_pool(
                                        pool_key=pk_s,
                                        city=nc_s,
                                        district=nd_s,
                                        topic_scope=ts_s,
                                        raw_query=raw_q,
                                        notes=s_items,
                                    )
                                    self._reused_shared_pool_keys.add(pk_s)
                elif platform == PlatformChannel.XHS_PC and normalized_cap in {"notes.detail", "comments.search"}:
                    nid_arg = str(effective_args.get("note_id") or effective_args.get("id") or "").strip()
                    cached_n = (
                        await self._shared_store.get_cached_xhs_note(
                            nid_arg,
                            require_details=(normalized_cap == "notes.detail"),
                            require_comments=(
                                normalized_cap == "comments.search"
                                or bool(effective_args.get("include_comments"))
                            ),
                        )
                        if nid_arg and not bool(effective_args.get("force_refresh"))
                        else None
                    )
                    if cached_n is not None:
                        xhs_cache_hit = True
                        self.shared_xhs_note_hits += 1
                        items_out = (
                            cached_n.get("comments", [])
                            if normalized_cap == "comments.search"
                            else [cached_n]
                        )
                        result = SourceCall(
                            source=platform.value,
                            operation=normalized_cap,
                            success=True,
                            data=cast(
                                JsonValue,
                                _json_safe({"status": "success", "items": items_out, "shared_cache_hit": True}),
                            ),
                            metadata={"shared_cache_hit": True},
                        )
                    else:
                        self.external_xhs_invoked = True
                        result = await self.session.call(platform, normalized_cap, effective_args)
                        if result.success and nid_arg:
                            with suppress(Exception):
                                if normalized_cap == "notes.detail":
                                    d_items = [
                                        dict(r)
                                        for r in food_provider_items(result.data, operation="notes.detail")
                                        if isinstance(r, Mapping)
                                    ]
                                    if d_items:
                                        await self._shared_store.save_xhs_notes_batch(
                                            d_items,
                                            city=self.target_city or "",
                                        )
                                else:
                                    c_items = [
                                        dict(c)
                                        for c in food_provider_items(result.data, operation="comments.search")
                                        if isinstance(c, Mapping)
                                    ]
                                    if c_items:
                                        await self._shared_store.save_xhs_notes_batch(
                                            [{"note_id": nid_arg, "comments": c_items}],
                                            city=self.target_city or "",
                                        )
                else:
                    if platform == PlatformChannel.XHS_PC and not xhs_cache_hit:
                        self.external_xhs_invoked = True
                    result = await self.session.call(platform, normalized_cap, effective_args)
                if (
                    self._progress_sink is not None
                    and platform in (PlatformChannel("geo"), PlatformChannel("ctrip"))
                    and result.success
                ):
                    r_data = result.data if isinstance(result.data, Mapping) else {}
                    hit_suffix = "（本地库直出）" if geo_cache_hit else ""
                    target_step = "step_ctrip" if platform == PlatformChannel("ctrip") else "step_geo"
                    if normalized_cap == "geo.route_plan":
                        geo_title = f"路网规划：{r_data.get('summary') or effective_args.get('destination', '')}{hit_suffix}"
                    elif normalized_cap == "geo.distance_matrix":
                        geo_title = f"多点通勤测算：已完成 {r_data.get('count', 0)} 组酒店↔餐饮路网距离耗时比选{hit_suffix}"
                    elif normalized_cap == "geo.time_check":
                        geo_title = f"时间窗推演：预计节点 {r_data.get('final_clock_hm') or ''}"
                    elif normalized_cap == "geo.resolve_location":
                        geo_title = f"空间定位：{effective_args.get('keyword', '')}{hit_suffix}"
                    elif normalized_cap == "geo.search_around":
                        geo_title = f"周边检索：{effective_args.get('location', '')} 附近 ({r_data.get('count', 0)} 处){hit_suffix}"
                    elif normalized_cap == "geo.weather":
                        live_w = r_data.get("live") if isinstance(r_data.get("live"), Mapping) else {}
                        geo_title = f"天气感知：{r_data.get('city', '')} {live_w.get('weather', '')} {live_w.get('temperature_c', '')}°C{hit_suffix}"
                    elif normalized_cap == "ctrip_hotel_search":
                        h_items = r_data.get("items") if isinstance(r_data.get("items"), list) else []
                        top_names = "、".join(str(h.get("name") or "")[:14] for h in h_items[:2] if isinstance(h, Mapping))
                        geo_title = f"已召回 {len(h_items)} 家携程候选酒店" + (f"（含 {top_names} 等）" if top_names else "")
                    elif normalized_cap == "ctrip_hotel_reviews":
                        geo_title = (
                            f"已核验住客评价：{r_data.get('hotel_name') or effective_args.get('hotel_id', '')} "
                            f"({r_data.get('count', 0)} 条真实点评)"
                        )
                    elif normalized_cap == "ctrip_hotel_detail":
                        d_item = r_data.get("item") if isinstance(r_data.get("item"), Mapping) else {}
                        geo_title = f"已获取酒店详情：{d_item.get('name') or effective_args.get('hotel_id', '')}"
                    else:
                        geo_title = f"携程出行服务：{normalized_cap}（{r_data.get('count', 0)} 条）"
                    await _notify(
                        self._progress_sink,
                        "tool_item",
                        step=target_step,
                        item_type="ctrip_lookup" if platform == PlatformChannel("ctrip") else "spatial_lookup",
                        item_id=(
                            f"ctrip:{normalized_cap}:{hash(str(effective_args)) % 100000}"
                            if platform == PlatformChannel("ctrip")
                            else f"spatial:{normalized_cap}:{hash(str(effective_args)) % 100000}"
                        ),
                        title=geo_title,
                        done=True,
                        active=False,
                        message=geo_title,
                    )
                if platform == PlatformChannel.DIANPING and result.success:
                    with suppress(Exception):
                        dp_harvest_rows = food_provider_items(result.data, operation=normalized_cap)
                        for dp_row in dp_harvest_rows[:3]:
                            if isinstance(dp_row, Mapping) and dp_row.get("longitude") and dp_row.get("latitude"):
                                await self._shared_store.harvest_place_object(
                                    {
                                        "poi_id": dp_row.get("shop_id") or dp_row.get("id"),
                                        "name": dp_row.get("name") or dp_row.get("shop_name") or dp_target,
                                        "address": dp_row.get("address") or dp_row.get("region") or "",
                                        "city": dp_row.get("city") or self.target_city or "",
                                        "district": dp_row.get("district") or dp_row.get("region") or "",
                                        "business_area": dp_row.get("business_area") or "",
                                        "category": dp_row.get("category") or "餐饮服务",
                                        "longitude": dp_row.get("longitude"),
                                        "latitude": dp_row.get("latitude"),
                                        "location": f"{dp_row.get('longitude')},{dp_row.get('latitude')}",
                                        "coordinate_system": dp_row.get("coordinate_system") or "GCJ-02",
                                        "business_hours": dp_row.get("opening_hours") or dp_row.get("business_hours"),
                                        "rating": dp_row.get("rating") or dp_row.get("score"),
                                        "source": "dianping_verified",
                                    },
                                    fallback_query=dp_target,
                                    city=self.target_city or "",
                                )
                if (
                    self._progress_sink is not None
                    and platform == PlatformChannel.DIANPING
                    and dp_target
                    and not silent_dp_progress
                ):
                    dp_err_text = " ".join(
                        str(part)
                        for part in (
                            result.error_code,
                            result.error_message,
                            result.data.get("error") if isinstance(result.data, Mapping) else "",
                        )
                        if part
                    ).casefold()
                    is_dp_error = (not result.success) or bool(
                        isinstance(result.data, Mapping) and result.data.get("is_error")
                    )
                    dp_items = (
                        food_provider_items(result.data, operation=normalized_cap)
                        if not is_dp_error
                        else ()
                    )
                    first_dp = dp_items[0] if dp_items and isinstance(dp_items[0], Mapping) else None
                    if is_dp_error and any(
                        kw in dp_err_text
                        for kw in ("interactive verification", "challenge", "authentication", "not authenticated", "cookie")
                    ):
                        await _notify(
                            self._progress_sink,
                            "tool_item",
                            step="step5",
                            item_type="shop_verify_warning",
                            item_id=f"dp:{normalized_cap}:{dp_target}",
                            title=f"{dp_target} · 大众点评需完成验证/登录，暂无法拉取价格与实拍",
                            done=True,
                            active=False,
                            message="大众点评账号需完成扫码或安全验证后方可拉取权威门店详情",
                        )
                    elif normalized_cap.startswith("reviews."):
                        img_cnt = sum(
                            len(FoodAdaptivePack.clean_media_urls(row.get("images")))
                            for row in dp_items
                            if isinstance(row, Mapping)
                        )
                        self._streamed_dp_keys.add(dp_target)
                        rev_summary = (
                            f"{dp_target} · 关联 {len(dp_items)} 条点评、{img_cnt} 张菜品实拍"
                            if dp_items
                            else f"{dp_target} · 已核对门店评价页"
                        )
                        await _notify(
                            self._progress_sink,
                            "tool_item",
                            step="step5",
                            item_type="shop_verified",
                            item_id=f"dp:{normalized_cap}:{dp_target}",
                            title=rev_summary,
                            done=True,
                            active=False,
                            message=f"已关联 {dp_target} 菜品实拍与食客评价",
                        )
                    elif first_dp:
                        sname = str(first_dp.get("name") or first_dp.get("shop_name") or dp_target)
                        rating = first_dp.get("rating") or first_dp.get("score")
                        price = first_dp.get("average_price") or first_dp.get("avg_price") or first_dp.get("price")
                        addr_preview = str(
                            first_dp.get("region")
                            or first_dp.get("business_area")
                            or first_dp.get("address")
                            or ""
                        ).strip()
                        photo_cnt = len(
                            FoodAdaptivePack.clean_media_urls(
                                first_dp.get("image_url"),
                                first_dp.get("images"),
                                first_dp.get("photos"),
                            )
                        )
                        dishes_preview = list(FoodAdaptivePack.string_values(first_dp.get("recommended_dishes")))[:2]
                        meta_bits = [sname]
                        if rating:
                            meta_bits.append(f"★{rating}")
                        if price:
                            meta_bits.append(f"¥{price}/人")
                        if addr_preview:
                            meta_bits.append(_truncate(addr_preview, 14))
                        if photo_cnt > 0:
                            meta_bits.append(f"{photo_cnt}张实拍")
                        elif dishes_preview:
                            meta_bits.append(f"招牌 {'/'.join(dishes_preview)}")
                        self._streamed_dp_keys.add(dp_target)
                        await _notify(
                            self._progress_sink,
                            "tool_item",
                            step="step5",
                            item_type="shop_verified",
                            item_id=f"dp:{normalized_cap}:{dp_target}",
                            title=" · ".join(meta_bits),
                            done=True,
                            active=False,
                            message=f"已补全 {len(self._streamed_dp_keys)} 家大众点评权威资料（图片/价格/评分/地址）",
                        )
                    else:
                        await _notify(
                            self._progress_sink,
                            "tool_item",
                            step="step5",
                            item_type="shop_verified",
                            item_id=f"dp:{normalized_cap}:{dp_target}",
                            title=f"{dp_target} · 大众点评未命中同名门店",
                            done=True,
                            active=False,
                        )
        except asyncio.CancelledError:
            self._record_tool_call(
                capability,
                platform,
                started,
                TelemetryObservationOutcome.TIMEOUT,
            )
            raise
        except Exception as exc:
            self._record_tool_call(
                capability,
                platform,
                started,
                TelemetryObservationOutcome.ERROR,
                error_class=type(exc).__name__,
            )
            raise
        self._record_tool_call(
            capability,
            platform,
            started,
            (
                TelemetryObservationOutcome.OK
                if result.success
                else TelemetryObservationOutcome.PARTIAL
            ),
            status="success" if result.success else "failure",
        )
        return result

    @staticmethod
    def _contains_ephemeral_ref_or_user_pos(args: Mapping[str, Any]) -> bool:
        def _scan(val: Any) -> bool:
            if isinstance(val, str):
                cleaned = val.strip()
                return cleaned == EPHEMERAL_GPS_ORIGIN_REF or cleaned in {
                    "我的位置",
                    "当前位置",
                    "用户当前位置",
                    "my_location",
                    "current_location",
                }
            if isinstance(val, Mapping):
                return any(_scan(v) for v in val.values())
            if isinstance(val, (list, tuple)):
                return any(_scan(v) for v in val)
            return False

        return _scan(args)

    @staticmethod
    def _replace_ephemeral_origin_in_args(args: Mapping[str, Any], gcj_coord_str: str) -> dict[str, Any]:
        def _sub(val: Any) -> Any:
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned == EPHEMERAL_GPS_ORIGIN_REF or cleaned in {
                    "我的位置",
                    "当前位置",
                    "用户当前位置",
                    "my_location",
                    "current_location",
                }:
                    return gcj_coord_str
                return val
            if isinstance(val, Mapping):
                return {str(k): _sub(v) for k, v in val.items()}
            if isinstance(val, list):
                return [_sub(v) for v in val]
            if isinstance(val, tuple):
                return [_sub(v) for v in val]
            return val

        return {str(k): _sub(v) for k, v in args.items()}

    async def _resolve_ephemeral_gps_for_geo(
        self,
        normalized_cap: str,
        effective_args: Mapping[str, Any],
    ) -> tuple[dict[str, Any], SourceCall | None, bool]:
        """Resolve `$ephemeral:request_gps_origin` via RAM handoff + single WGS84->GCJ02 conversion (P0 #3)."""
        if not self._contains_ephemeral_ref_or_user_pos(effective_args):
            return dict(effective_args), None, False

        edge_ctx = get_edge_turn_context()
        edge_runtime = get_edge_mcp_runtime()
        if edge_ctx is not None and edge_ctx.ephemeral_origin_unavailable_reason:
            return (
                dict(effective_args),
                SourceCall(
                    source="geo",
                    operation=normalized_cap,
                    success=False,
                    error_code=edge_ctx.ephemeral_origin_unavailable_reason,
                    error_message="当前无法获取用户临时定位授权，请重新开启定位或手动输入出发地地标",
                    metadata={"result_status": "unavailable"},
                ),
                True,
            )

        if edge_ctx is None or edge_ctx.ephemeral_origin_meta is None or edge_runtime is None:
            return (
                dict(effective_args),
                SourceCall(
                    source="geo",
                    operation=normalized_cap,
                    success=False,
                    error_code="EPHEMERAL_ORIGIN_UNAVAILABLE",
                    error_message="本次请求未提供有效临时定位，请开启定位权限或输入明确地标",
                    metadata={"result_status": "unavailable"},
                ),
                True,
            )

        origin = await edge_runtime.fetch_ephemeral_origin(
            task_id=edge_ctx.task_id,
            turn_id=edge_ctx.turn_id,
            holder_url=edge_ctx.ephemeral_origin_meta.holderUrl,
        )
        if origin is None:
            return (
                dict(effective_args),
                SourceCall(
                    source="geo",
                    operation=normalized_cap,
                    success=False,
                    error_code="EPHEMERAL_ORIGIN_EXPIRED",
                    error_message="临时定位缓存已过期或服务重启后释放，请重新授权定位或提供出发地名称",
                    metadata={"result_status": "unavailable"},
                ),
                True,
            )

        coord_type_raw = str(origin.get("coordType") or edge_ctx.ephemeral_origin_meta.coordType.value)
        converted = convert_origin_for_amap(
            float(origin["lat"]),
            float(origin["lng"]),
            CoordType(coord_type_raw),
        )
        gcj_str = f"{converted.lng},{converted.lat}"
        outbound_args = self._replace_ephemeral_origin_in_args(effective_args, gcj_str)
        return outbound_args, None, True

    async def _try_dispatch_via_edge(
        self,
        platform: PlatformChannel,
        normalized_cap: str,
        effective_args: Mapping[str, Any],
        action: Any | None,
    ) -> SourceCall | None:
        """Negotiate edge vs cloud execution and, when client_edge wins, dispatch & await terminal result."""
        edge_ctx = get_edge_turn_context()
        edge_runtime = get_edge_mcp_runtime()
        if edge_ctx is None or edge_runtime is None:
            return None

        spec = resolve_edge_capability_spec(
            platform=platform.value,
            planner_capability=normalized_cap,
        )
        if spec is None:
            return None

        cloud_available = self._session_supports(platform, normalized_cap)
        negotiated = negotiate_capability(
            spec.edge_capability_id,
            server_supported_versions=spec.supported_versions,
            client_capabilities=edge_ctx.client_capabilities,
            cloud_available=cloud_available,
            fallback_allowed=spec.fallback_allowed,
            prefer_cloud=spec.prefer_cloud,
        )
        if negotiated.execution_target is None:
            return SourceCall(
                source=platform.value,
                operation=normalized_cap,
                success=False,
                error_code=negotiated.unavailable_reason or "EXECUTOR_UNAVAILABLE",
                error_message=f"端侧与云端均无兼容执行器处理 {spec.edge_capability_id}",
                metadata={
                    "result_status": ClientToolResultStatus.UNAVAILABLE.value,
                    "negotiation_reason": negotiated.unavailable_reason,
                },
            )
        if negotiated.execution_target != ExecutionTarget.CLIENT_EDGE:
            return None
        if not edge_ctx.executor_device_id:
            return SourceCall(
                source=platform.value,
                operation=normalized_cap,
                success=False,
                error_code="EXECUTOR_DEVICE_UNBOUND",
                error_message="会话未绑定已鉴权的端侧执行设备",
                metadata={"result_status": ClientToolResultStatus.UNAVAILABLE.value},
            )

        action_id = str(getattr(action, "action_id", "") or "")
        call_id = edge_ctx.frozen_step_call_ids.get(action_id) if action_id else None
        if not call_id:
            step_id = f"{edge_ctx.task_id}:{edge_ctx.turn_id}:direct:{normalized_cap}:{uuid4().hex[:10]}"
            call_id = await edge_runtime.create_single_call_with_outbox(
                task_id=edge_ctx.task_id,
                turn_id=edge_ctx.turn_id,
                round_index=0,
                step_id=step_id,
                session_id=edge_ctx.session_id,
                target_device_id=edge_ctx.executor_device_id,
                capability_id=spec.edge_capability_id,
                schema_version=negotiated.schema_version or "1.0",
                args=dict(effective_args),
                fallback_allowed=spec.fallback_allowed,
                exec_window_seconds=spec.exec_window_seconds,
            )

        terminal = await edge_runtime.wait_for_call_terminal(call_id)
        if terminal is None:
            return SourceCall(
                source=platform.value,
                operation=normalized_cap,
                success=False,
                error_code="CLIENT_CALL_MISSING",
                error_message="端侧调用记录不存在",
                metadata={"call_id": call_id, "result_status": ClientToolResultStatus.ERROR.value},
            )

        res_status = str(terminal.get("result_status") or ClientToolResultStatus.ERROR.value)
        winner = str(terminal.get("winner_source") or "client_edge")
        err_code = str(terminal.get("error_code") or "") or None
        raw_result = terminal.get("result_json") if isinstance(terminal.get("result_json"), Mapping) else {}
        base_meta = {
            "call_id": call_id,
            "execution_target": winner,
            "result_status": res_status,
            "authoritative_state": str(terminal.get("state") or ""),
        }
        if res_status == ClientToolResultStatus.OK_WITH_DATA.value:
            return SourceCall(
                source=platform.value,
                operation=normalized_cap,
                success=True,
                data=cast(JsonValue, _json_safe(dict(raw_result))),
                metadata=base_meta,
                raw_payload=cast(JsonValue, _json_safe({"terminal": terminal})),
            )
        if res_status == ClientToolResultStatus.OK_EMPTY.value:
            return SourceCall(
                source=platform.value,
                operation=normalized_cap,
                success=True,
                data=cast(JsonValue, _json_safe({"items": [], "explicit_empty": True, **dict(raw_result)})),
                metadata=base_meta,
                raw_payload=cast(JsonValue, _json_safe({"terminal": terminal})),
            )
        return SourceCall(
            source=platform.value,
            operation=normalized_cap,
            success=False,
            error_code=err_code or res_status.upper(),
            error_message=str(raw_result.get("message") or err_code or f"端侧执行未返回数据 ({res_status})"),
            metadata=base_meta,
            raw_payload=cast(JsonValue, _json_safe({"terminal": terminal})),
        )

    def _record_tool_call(
        self,
        capability: str,
        platform: PlatformChannel,
        started: float,
        outcome: TelemetryObservationOutcome,
        **attributes: Any,
    ) -> None:
        recorder = self._observation_recorder
        emit = getattr(recorder, "emit", None)
        if not callable(emit):
            return
        emit(
            TelemetryObservationKind.MCP_TOOL_CALL,
            "adaptive.mcp.tool_call",
            outcome=outcome,
            duration_ms=(monotonic() - started) * 1000,
            correlation={"provider": platform.value},
            attributes={
                "operation": capability,
                "source": platform.value,
                **attributes,
            },
        )

    @classmethod
    def _platform_for(
        cls,
        capability: str,
        action: Any | None,
        arguments: Mapping[str, Any],
    ) -> PlatformChannel:
        explicit = _first_string(
            getattr(action, "source", None),
            arguments.get("source"),
            arguments.get("platform"),
        )
        if explicit:
            normalized = explicit.casefold().replace("-", "_")
            if normalized in {"xhs", "xiaohongshu", "xhs_pc"}:
                return PlatformChannel.XHS_PC
            if normalized in {"dianping", "dp"}:
                return PlatformChannel.DIANPING
            if normalized in {"ctrip", "xiecheng"}:
                return PlatformChannel("ctrip")
            if normalized in {"geo", "amap", "gaode", "gd_mcp"}:
                return PlatformChannel("geo")
            raise ValueError(f"unsupported Food tool source: {explicit}")
        if (
            capability in cls._XHS_CAPABILITIES
            or capability.startswith("comments.")
            or capability.startswith("notes.")
            or capability.startswith("xhs.")
            or capability.startswith("xhs_pc.")
        ):
            return PlatformChannel.XHS_PC
        if (
            capability in cls._DIANPING_CAPABILITIES
            or capability.startswith("places.")
            or capability.startswith("dianping.")
            or capability.startswith("reviews.")
        ):
            return PlatformChannel.DIANPING
        if (
            capability.startswith("ctrip")
            or capability.startswith("hotel.")
            or capability.startswith("train.")
            or capability.startswith("bus.")
            or capability.startswith("flight.")
        ):
            return PlatformChannel("ctrip")
        if (
            capability in cls._GEO_CAPABILITIES
            or capability.startswith("geo.")
            or capability in {
                "resolve_location",
                "search_around",
                "route_plan",
                "distance_matrix",
                "weather",
                "time_check",
            }
        ):
            return PlatformChannel("geo")
        raise ValueError(f"cannot infer platform for capability: {capability}")


def _normalize_emitted_capability(raw_cap: str, known_caps: set[str]) -> str:
    cap = str(raw_cap or "").strip()
    if not cap or cap in known_caps:
        return cap
    if "__" in cap:
        suffix = cap.split("__", 1)[1]
        if suffix in known_caps:
            return suffix
        dotted = suffix.replace("_", ".", 1)
        if dotted in known_caps:
            return dotted
    return cap


def _sanitize_emitted_actions(
    actions: Sequence[Any],
    *,
    known_caps: set[str],
    zero_mcp_token_estimates: bool = True,
) -> tuple[Any, ...]:
    if not actions:
        return ()
    cleaned: list[Any] = []
    for act in actions:
        if not hasattr(act, "model_copy"):
            cleaned.append(act)
            continue
        updates: dict[str, Any] = {}
        raw_cap = str(getattr(act, "capability", "") or "")
        norm_cap = _normalize_emitted_capability(raw_cap, known_caps)
        if norm_cap != raw_cap:
            updates["capability"] = norm_cap
        if zero_mcp_token_estimates:
            act_budget = getattr(act, "budget", None)
            est_tok = int(getattr(act_budget, "estimated_tokens", 0) or 0) if act_budget is not None else 0
            if est_tok > 200 and hasattr(act_budget, "model_copy"):
                updates["budget"] = act_budget.model_copy(update={"estimated_tokens": 0})
            if getattr(act, "token_estimate", 0):
                updates["token_estimate"] = 0
        cleaned.append(act.model_copy(update=updates) if updates else act)
    return tuple(cleaned)


def _known_capability_set(tool_caps: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(tool_caps, Iterable) and not isinstance(tool_caps, (str, bytes, Mapping)):
        for item in tool_caps:
            c_val = getattr(item, "capability", None) or (item.get("capability") if isinstance(item, Mapping) else item)
            if c_val:
                out.add(str(c_val))
    return out


def _should_zero_mcp_token_estimates(state: Any) -> bool:
    budget_obj = getattr(state, "budget", None)
    max_tok = getattr(budget_obj, "max_tokens", None) if budget_obj is not None else None
    if isinstance(max_tok, int) and max_tok < 50_000:
        return False
    return True


class _FoodAwarePlanner:
    """Add the current Food projection to each model planning turn."""

    def __init__(
        self,
        planner: Any,
        pack: FoodAdaptivePack,
        progress_sink: ProgressSink | None = None,
    ) -> None:
        self._planner = planner
        self._pack = pack
        self._progress_sink = progress_sink

    async def plan(self, goal: Any, **kwargs: Any) -> Any:
        return await self._invoke("plan", goal, kwargs)

    async def initial_plan(self, goal: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("mode", "initial")
        result = await self._invoke("initial_plan", goal, kwargs)
        await _notify(self._progress_sink, "workflow_stage", stage="intent_planned")
        return result

    async def replan(self, goal: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("mode", "replan")
        return await self._invoke("replan", goal, kwargs)

    async def _invoke(self, method_name: str, goal: Any, kwargs: Mapping[str, Any]) -> Any:
        method = getattr(self._planner, method_name, None) or getattr(self._planner, "plan", None)
        if method is None:
            raise TypeError("Food planner must provide plan/initial_plan/replan")
        state = kwargs.get("state")
        projection = _adapt_observations(self._pack, _state_observations(state))
        has_claims = bool(projection and projection.claims)
        enriched_goal = _enrich_goal(
            goal,
            projection,
            pack=self._pack,
            run_id=_investigation_id(state, goal),
            existing_action_ids=_state_action_ids(state),
            include_comments=not has_claims and not bool(_state_observations(state)),
        )
        call_kwargs = dict(kwargs)
        if state is not None:
            call_kwargs["state"] = _compact_state_for_food_model(state)
        if call_kwargs.get("observations"):
            call_kwargs["observations"] = _compact_observations_for_food_model(
                call_kwargs["observations"]
            )
        value = _invoke_named(method, enriched_goal, call_kwargs)
        decision = await value if inspect.isawaitable(value) else value
        if hasattr(decision, "model_copy"):
            known_caps = _known_capability_set(kwargs.get("tool_capabilities"))
            zero_est = _should_zero_mcp_token_estimates(state)
            upd_plan: dict[str, Any] = {}
            if getattr(decision, "actions", ()):
                upd_plan["actions"] = _sanitize_emitted_actions(
                    decision.actions, known_caps=known_caps, zero_mcp_token_estimates=zero_est
                )
            if getattr(decision, "append_actions", ()):
                upd_plan["append_actions"] = _sanitize_emitted_actions(
                    decision.append_actions, known_caps=known_caps, zero_mcp_token_estimates=zero_est
                )
            if upd_plan:
                decision = decision.model_copy(update=upd_plan)
        return decision


class _FoodAwareCritic:
    """Give the Critic normalized Food claims without hiding raw evidence."""

    def __init__(
        self,
        critic: Any,
        pack: FoodAdaptivePack,
        progress_sink: ProgressSink | None = None,
    ) -> None:
        self._critic = critic
        self._pack = pack
        self._progress_sink = progress_sink

    async def critique(self, goal: Any, **kwargs: Any) -> Any:
        await _notify(self._progress_sink, "workflow_stage", stage="evidence_analyzing")
        method = getattr(self._critic, "critique", None) or getattr(self._critic, "review", None)
        if method is None:
            raise TypeError("Food critic must provide critique/review")
        state = kwargs.get("state")
        projection = self._projection(state, kwargs.get("observations") or ())
        has_claims = bool(projection and projection.claims)
        enriched_goal = _enrich_goal(
            goal,
            projection,
            pack=self._pack,
            run_id=_investigation_id(state, goal),
            existing_action_ids=_state_action_ids(state),
            include_comments=not has_claims,
        )
        call_kwargs = dict(kwargs)
        if state is not None:
            call_kwargs["state"] = _compact_state_for_food_model(state)
        if call_kwargs.get("observations"):
            call_kwargs["observations"] = _compact_observations_for_food_model(
                call_kwargs["observations"]
            )
        value = _invoke_named(method, enriched_goal, call_kwargs)
        decision = await value if inspect.isawaitable(value) else value

        known_caps = _known_capability_set(kwargs.get("tool_capabilities"))
        zero_est = _should_zero_mcp_token_estimates(state)
        if hasattr(decision, "model_copy"):
            upd_crit: dict[str, Any] = {}
            if getattr(decision, "actions", ()):
                upd_crit["actions"] = _sanitize_emitted_actions(
                    decision.actions, known_caps=known_caps, zero_mcp_token_estimates=zero_est
                )
            if getattr(decision, "additional_actions", ()):
                upd_crit["additional_actions"] = _sanitize_emitted_actions(
                    decision.additional_actions, known_caps=known_caps, zero_mcp_token_estimates=zero_est
                )
            if upd_crit:
                decision = decision.model_copy(update=upd_crit)

        # Capability-Goal Coverage Guard: prevent premature stop=True on Round 0/1 when user explicitly
        # requested cross-domain hotel/reviews/commute capabilities that have not yet been observed.
        round_idx = int(kwargs.get("round_index", len(getattr(state, "rounds", ()) or ())) or 0)
        if hasattr(decision, "stop") and decision.stop and hasattr(decision, "model_copy") and round_idx < 3:
            user_req_txt = str(
                (goal.get("user_request") or goal.get("objective") or "")
                if isinstance(goal, Mapping)
                else goal or ""
            )
            all_obs = (*_state_observations(state), *(kwargs.get("observations") or ()))
            observed_caps = {
                str(getattr(o, "capability", "") or getattr(o, "operation", "") or "")
                for o in all_obs
                if getattr(o, "success", True)
                and str(getattr(o, "outcome", "success")).casefold() not in {"rejected", "failed"}
            }
            asks_hotel = bool(re.search(r"(?:酒店|住宿|宾馆|民宿|入住|大床|双床|华住|如家|汉庭|全季|亚朵)", user_req_txt))
            asks_commute = bool(re.search(r"(?:通勤|路线|路径|多远|多久|距离|方便|怎么走|怎么去|汇合)", user_req_txt))
            has_hotel_obs = any(c.startswith("ctrip_hotel_") for c in observed_caps)
            has_geo_commute_obs = any(
                c in {"geo.distance_matrix", "geo.route_plan", "distance_matrix", "route_plan"}
                for c in observed_caps
            )
            if asks_hotel and "ctrip_hotel_search" in known_caps and not has_hotel_obs:
                decision = decision.model_copy(
                    update={
                        "stop": False,
                        "replan_required": True,
                        "reason": (
                            "已获取目标餐饮门店及街区分布，但尚未调用 ctrip_hotel_search / ctrip_hotel_reviews "
                            "获取符合预算、年份与品牌的候选酒店及真实住客评价，需推进下一轮调用携程与高德工具。"
                        ),
                    }
                )
            elif (
                asks_hotel
                and asks_commute
                and has_hotel_obs
                and ("geo.distance_matrix" in known_caps or "geo.route_plan" in known_caps)
                and not has_geo_commute_obs
            ):
                decision = decision.model_copy(
                    update={
                        "stop": False,
                        "replan_required": True,
                        "reason": (
                            "已获取候选酒店与目标餐厅位置，尚未调用 geo.distance_matrix / geo.route_plan "
                            "实测候选酒店到各美食点的真实通勤距离与耗时（以及核验重点酒店真实住客评价），需推进下一轮完成测算。"
                        ),
                    }
                )

        if hasattr(decision, "stop") and not decision.stop and not getattr(decision, "replan_required", False) and not getattr(decision, "appended_actions", ()):
            if hasattr(decision, "model_copy"):
                decision = decision.model_copy(update={"replan_required": True})
        return decision

    review = critique

    def _projection(
        self,
        state: Any,
        observations: Sequence[Any] = (),
    ) -> FoodAdaptationResult | None:
        values = list(_state_observations(state))
        known = {_observation_identity(value) for value in values}
        for observation in observations:
            identity = _observation_identity(observation)
            if identity in known:
                continue
            known.add(identity)
            values.append(observation)
        return _adapt_observations(self._pack, values)


class AdaptiveFoodResearchWorkflow:
    """Single-agent Food workflow backed by the rolling investigation loop."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        planner: AdaptivePlanner | Any,
        critic: AdaptiveCritic | Any,
        scheduler: ActionScheduler | None = None,
        domain_pack: FoodAdaptivePack | None = None,
        max_rounds: int = 5,
        budget: Mapping[str, Any] | Any | None = None,
        max_concurrency: int = 4,
        resource_limits: Mapping[str, int] | None = None,
        capabilities: Iterable[str] | None = None,
        tool_capabilities: Iterable[ToolCapabilityMetadata | Mapping[str, Any]] | None = None,
        evidence: EvidenceLedger | None = None,
        profiles: Any | None = None,
        observation_port: Any | None = None,
        semantic_llm_caller: AsyncJsonLLMCaller | None = None,
    ) -> None:
        if not callable(session_factory):
            raise TypeError("session_factory must be callable")
        if planner is None or critic is None:
            raise ValueError("Adaptive Food workflow requires planner and critic")
        self._session_factory = session_factory
        self._planner = planner
        self._critic = critic
        self._scheduler = scheduler
        self._domain_pack = domain_pack or FoodAdaptivePack()
        self._max_rounds = max_rounds
        self._budget = budget
        self._max_concurrency = max_concurrency
        self._resource_limits = resource_limits
        self._evidence = evidence or EvidenceLedger()
        self._profiles = profiles
        self._observation_port = observation_port
        self._semantic_llm_caller = semantic_llm_caller
        self._tool_capabilities = tuple(
            item if isinstance(item, ToolCapabilityMetadata)
            else ToolCapabilityMetadata.model_validate(item)
            for item in (tool_capabilities or ())
        )
        self._capabilities = (
            frozenset(str(value) for value in capabilities)
            if capabilities is not None
            else None
        )

    @property
    def domain_pack(self) -> FoodAdaptivePack:
        return self._domain_pack

    def set_session_factory(self, session_factory: SessionFactory) -> None:
        """Update the MCP session factory without touching private state externally."""
        if not callable(session_factory):
            raise TypeError("session_factory must be callable")
        self._session_factory = session_factory

    async def execute(
        self,
        user_input: str,
        context: ConversationContext,
        *,
        tool_context: AgentToolExecutionContext | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> AdaptiveWorkflowExecution:
        """Execute one turn and preserve the complete adaptive audit result."""

        context.add_user_message(user_input)
        context.turn_count += 1
        base_platforms: list[PlatformChannel] = [PlatformChannel.XHS_PC, PlatformChannel.DIANPING]
        base_accounts: dict[str, str] = {"xhs_pc": "default", "dianping": "default"}
        # Expose all cross-domain MCP tool families (`geo`, `ctrip`) whenever registered in the catalog
        # so the Agent can reason out arbitrary multi-domain paths without rigid regex gates.
        extra_platforms: list[PlatformChannel] = [PlatformChannel("geo"), PlatformChannel("ctrip")]
        for ep in extra_platforms:
            if ep not in base_platforms:
                base_platforms.append(ep)
                base_accounts[ep.value] = "default"
        fallback_authority = tool_context
        if tool_context is not None:
            missing_extra = [ep for ep in extra_platforms if ep not in tool_context.platforms]
            if missing_extra:
                merged_acc = dict(tool_context.account_refs)
                for ep in missing_extra:
                    merged_acc.setdefault(ep.value, "default")
                authority = AgentToolExecutionContext(
                    tenant_ref=tool_context.tenant_ref,
                    platforms=(*tool_context.platforms, *missing_extra),
                    account_refs=merged_acc,
                    expected_session_versions=tool_context.expected_session_versions,
                )
            else:
                authority = tool_context
        else:
            authority = AgentToolExecutionContext(
                tenant_ref="default",
                platforms=tuple(base_platforms),
                account_refs=base_accounts,
            )
            fallback_authority = AgentToolExecutionContext(
                tenant_ref="default",
                platforms=(PlatformChannel.XHS_PC, PlatformChannel.DIANPING),
                account_refs={"xhs_pc": "default", "dianping": "default"},
            )
        run_id = f"food-adaptive:{uuid4().hex}"
        recorder = recorder_for(self._observation_port, run_id)
        scheduler: ActionScheduler | None = None
        session: ManagedMcpToolSession | None = None
        started = monotonic()
        recorder.emit(
            TelemetryObservationKind.AGENT_RUN,
            "adaptive.agent.run",
            outcome=TelemetryObservationOutcome.STARTED,
            attributes={"operation": "investigation", "status": "started"},
        )
        try:
            session = await _resolve_session(self._session_factory)
            try:
                await session.open(authority)
            except Exception:
                # Fallback if dynamic geo/ctrip platforms were not registered in an offline test catalog
                if extra_platforms and fallback_authority is not None and fallback_authority != authority:
                    authority = fallback_authority
                    await session.open(authority)
                else:
                    raise
            active_corpus: SessionCorpusRecord | None = None
            if getattr(context, "session_id", ""):
                with suppress(Exception):
                    loaded_c = await get_session_corpus_store().load(context.session_id)
                    if loaded_c is not None and loaded_c.has_evidence:
                        active_corpus = loaded_c

            user_memory_digest: dict[str, Any] = {"available": False}
            subj_key = str(getattr(context, "subject_key", "") or "").strip()
            sid_key = str(getattr(context, "session_id", "") or "").strip()
            mem_rt = None
            if subj_key or sid_key:
                with suppress(Exception):
                    mem_rt = get_user_memory_runtime()
                    user_memory_digest = await mem_rt.load_user_memory_context(
                        subj_key or None,
                        session_id=sid_key or None,
                        raw_user_id_for_favorites=subj_key or None,
                    )

            active_llm_caller = self._semantic_llm_caller or (
                make_fast_json_llm_caller() if progress_sink is not None else None
            )
            session_mem_city = (
                (active_corpus.target_city if active_corpus is not None and active_corpus.target_city else "")
                or str(user_memory_digest.get("session_city") or "")
                or str(getattr(context, "target_city", "") or "")
            )
            session_mem_district = (
                active_corpus.target_district if active_corpus is not None and active_corpus.target_district else ""
            )
            lt_home_city = (
                str(user_memory_digest.get("home_city") or "")
                if user_memory_digest.get("available")
                else ""
            )
            resolved_intent, llm_city_switched = await resolve_turn_intent_with_memory(
                user_input,
                session_city=session_mem_city,
                session_district=session_mem_district,
                home_city=lt_home_city,
                prior_queries=(active_corpus.turn_queries if active_corpus is not None else ()),
                llm_caller=active_llm_caller,
            )
            if resolved_intent.target_city:
                context.target_city = resolved_intent.target_city

            if mem_rt is not None and sid_key:
                with suppress(Exception):
                    await mem_rt.record_turn_and_extract_memories(
                        subject_ref=subj_key or None,
                        session_id=sid_key,
                        role="user",
                        content=user_input,
                        target_city=context.target_city,
                        turn_index=max(1, context.turn_count),
                    )
                    if not user_memory_digest.get("available"):
                        user_memory_digest = await mem_rt.load_user_memory_context(
                            subj_key or None,
                            session_id=sid_key or None,
                            raw_user_id_for_favorites=subj_key or None,
                        )
                        if not context.target_city and user_memory_digest.get("home_city"):
                            context.target_city = str(user_memory_digest["home_city"])

            capability_names = self._effective_capabilities(session)
            capability_descriptors = self._effective_tool_capabilities(
                session, capability_names
            )
            if active_corpus is not None:
                capability_names = frozenset((*capability_names, *SESSION_CORPUS_CAPABILITIES))
                capability_descriptors = (*build_session_corpus_tool_descriptors(), *capability_descriptors)
            wants_cross_session_recall = any(
                w in user_input
                for w in (
                    "之前",
                    "上次",
                    "上回",
                    "以前",
                    "搜过",
                    "查过",
                    "收藏",
                    "存过",
                    "吃过",
                    "去过",
                    "历史",
                    "上礼拜",
                    "上周",
                    "我平时",
                    "按我口味",
                    "按我的口味",
                    "根据我的偏好",
                )
            )
            if (subj_key or sid_key) and (user_memory_digest.get("available") or wants_cross_session_recall):
                capability_names = frozenset((*capability_names, *USER_MEMORY_CAPABILITIES))
                capability_descriptors = (*build_user_memory_tool_descriptors(), *capability_descriptors)

            port = ManagedMcpToolPort(
                session,
                capabilities=capability_names,
                observation_recorder=recorder,
                target_city=getattr(context, "target_city", None),
                user_query=user_input,
                llm_caller=active_llm_caller,
                progress_sink=progress_sink,
                session_corpus=active_corpus,
                conversation_context=context,
                resolved_intent=resolved_intent,
            )
            scheduler = self._scheduler or ActionScheduler(
                tool_port=port,
                capabilities=capability_names,
                max_concurrency=self._max_concurrency,
                resource_limits=self._resource_limits,
                budget=self._budget,
                run_id=run_id,
            )
            _bind_scheduler_port(scheduler, port, capability_names)
            loop = InvestigationLoop(
                _FoodAwarePlanner(self._planner, self._domain_pack, progress_sink),
                _FoodAwareCritic(self._critic, self._domain_pack, progress_sink),
                scheduler,
                max_rounds=self._max_rounds,
                budget=self._budget,
                max_concurrency=self._max_concurrency,
                resource_limits=self._resource_limits,
                tool_snapshot_ref=port.snapshot_ref,
                tool_capabilities=capability_descriptors,
                observation_recorder=recorder,
            )
            await _notify(
                progress_sink,
                "investigation_started",
                run_id=run_id,
                tool_snapshot_ref=port.snapshot_ref,
                capabilities=sorted(capability_names) if capability_names is not None else None,
            )
            goal = self._goal(
                user_input,
                context,
                run_id,
                session_memory=build_session_memory_digest(active_corpus, context),
                user_long_term_memory=user_memory_digest,
            )
            state = await loop.run(goal, run_id=run_id)
            await port.flush_all_semantic_batches()
            transform_started = monotonic()
            is_city_switched = bool(
                llm_city_switched
                or (
                    active_corpus is not None
                    and active_corpus.target_city
                    and context.target_city
                    and active_corpus.target_city != context.target_city
                )
            )
            adaptation = _adapt_observations(self._domain_pack, state.observations)
            adaptation = adaptation or FoodAdaptationResult()
            # Auto-fallback for multi-turn same-city refine: when session_corpus has rich evidence
            # from Turn 1, and Planner either skipped `session.corpus_search` or live XHS returned 0 notes,
            # automatically execute `session.corpus_search` so Turn 2 filters & synthesizes coherently!
            wants_corpus_reference = any(
                cue in str(user_input or "")
                for cue in (
                    "从上面",
                    "上面搜到",
                    "上面推荐",
                    "刚才",
                    "上一轮",
                    "这几家",
                    "这里面",
                    "从中",
                    "从里面",
                )
            )
            if (
                active_corpus is not None
                and active_corpus.has_evidence
                and not is_city_switched
                and not port.corpus_tool_invoked
                and (
                    wants_corpus_reference
                    or (
                        not _notes_from_adaptation(adaptation)
                        and not adaptation.comments
                        and not port.semantic_candidates
                    )
                )
            ):
                with suppress(Exception):
                    auto_call, auto_cands, auto_profs = await execute_session_corpus_tool(
                        "session.corpus_search",
                        {"query": user_input},
                        corpus=active_corpus,
                        context=context,
                        user_input=user_input,
                        llm_caller=active_llm_caller,
                    )
                    port.corpus_tool_invoked = True
                    if auto_profs:
                        port.reused_corpus_profiles.extend(auto_profs)
                    if auto_cands:
                        port.semantic_batches_ran = True
                        port.semantic_candidates = merge_semantic_candidates(
                            [*port.semantic_candidates, *auto_cands],
                            intent=port.intent,
                        )
                    auto_items = food_provider_items(auto_call.data, operation="notes.search")
                    if auto_items:
                        auto_env = ObservationEnvelope(
                            observation_id=f"{run_id}:auto_corpus:0",
                            source="xhs",
                            operation="notes.search",
                            items=auto_items,
                            data=auto_call.data if isinstance(auto_call.data, Mapping) else {"items": list(auto_items)},
                            metadata={"corpus_reused": True, "auto_fallback": True},
                            raw_payload=auto_call.data,
                            completeness="complete",
                        )
                        re_auto = _adapt_observations(
                            self._domain_pack,
                            (*adaptation.observations, auto_env),
                        )
                        if re_auto is not None:
                            adaptation = re_auto

            if port.reused_corpus_profiles:
                reused_dp_envs = tuple(
                    ObservationEnvelope(
                        observation_id=f"{run_id}:corpus_dp:{idx}",
                        source="dianping",
                        operation="places.detail",
                        items=(dict(rp),),
                        data={"items": [dict(rp)]},
                        metadata={
                            "shop_id": str(rp.get("provider_id") or rp.get("shop_id") or ""),
                            "provider_id": str(rp.get("provider_id") or rp.get("shop_id") or ""),
                            "shop_name": str(rp.get("name") or ""),
                            "corpus_reused": True,
                        },
                        raw_payload={"items": [dict(rp)]},
                        completeness="complete",
                    )
                    for idx, rp in enumerate(port.reused_corpus_profiles)
                )
                re_with_dp = _adapt_observations(
                    self._domain_pack, (*adaptation.observations, *reused_dp_envs)
                )
                if re_with_dp is not None:
                    adaptation = re_with_dp
            adaptation = _merge_model_findings(
                self._domain_pack,
                adaptation,
                findings=state.findings,
                controversies=state.controversies,
            )
            await port.flush_all_semantic_batches()
            if active_llm_caller is not None and adaptation.comments and (
                not port.corpus_tool_invoked or port.external_xhs_invoked or port.shared_xhs_pool_reused
            ):
                fallback_comm_rows: list[dict[str, Any]] = []
                for c in adaptation.comments:
                    if not isinstance(c, Mapping):
                        continue
                    nid_val = str(c.get("note_id") or "")
                    if nid_val.startswith("corpus_"):
                        continue
                    ct_val = str(c.get("text") or c.get("content") or "").strip()
                    if not is_substantive_diner_comment(ct_val):
                        continue
                    cid_val = str(c.get("comment_id") or c.get("id") or "")
                    dedup_ref = (
                        f"xhs:note:{nid_val}:comment:{cid_val}"
                        if nid_val and cid_val
                        else f"xhs:note:{nid_val}:{hash(ct_val)}"
                    )
                    if dedup_ref in port.processed_comment_refs:
                        continue
                    port.processed_comment_refs.add(dedup_ref)
                    fallback_comm_rows.append(
                        {
                            "note_id": nid_val,
                            "comment_id": cid_val,
                            "text": ct_val,
                            "evidence_ref": (
                                f"xhs:note:{nid_val}:comment:{cid_val}"
                                if nid_val and cid_val
                                else ""
                            ),
                        }
                    )
                for b_start in range(0, len(fallback_comm_rows), 36):
                    await port.flush_semantic_comment_batch(fallback_comm_rows[b_start : b_start + 36])

            is_city_switched = bool(
                llm_city_switched
                or (
                    active_corpus is not None
                    and active_corpus.target_city
                    and context.target_city
                    and active_corpus.target_city != context.target_city
                )
            )
            if active_corpus is not None and not is_city_switched:
                # Safety net when Critic positively recommended a shop from session_memory in state.findings
                # that was not yet materialized in port.semantic_candidates (while strictly ignoring negated/excluded mentions).
                existing_skels = {
                    homophone_skeleton(extract_brand_kernel(c.core_brand) or _clean_shop_name_for_match(c.core_brand))
                    for c in port.semantic_candidates
                }
                endorsed_corpus_cands: list[SemanticShopCandidate] = []
                positive_finding_stmts = [
                    stmt
                    for f in (state.findings or ())
                    for stmt in (
                        str(getattr(f, "statement", "") or (f.get("statement") if isinstance(f, Mapping) else f) or ""),
                    )
                    if stmt
                    and not any(
                        neg in stmt
                        for neg in ("排除", "剔除", "不符", "不推荐", "避雷", "不宜", "偏甜", "清淡", "未选")
                    )
                ]
                findings_blob = " ".join(positive_finding_stmts)
                if findings_blob:
                    for cdict in active_corpus.candidates:
                        if cdict.get("polarity") == "avoid":
                            continue
                        cb = str(cdict.get("core_brand") or "").strip()
                        kern = extract_brand_kernel(cb) or cb
                        cskel = homophone_skeleton(kern or _clean_shop_name_for_match(cb))
                        if cskel in existing_skels:
                            continue
                        if cb and (cb in findings_blob or (len(kern) >= 2 and kern in findings_blob)):
                            endorsed_corpus_cands.append(SemanticShopCandidate.from_dict(cdict))
                            port.corpus_tool_invoked = True
                if endorsed_corpus_cands:
                    port.semantic_candidates = merge_semantic_candidates(
                        [*port.semantic_candidates, *endorsed_corpus_cands],
                        intent=port.intent,
                    )

            if port.semantic_batches_ran:
                adaptation = _apply_semantic_candidates_to_adaptation(
                    adaptation,
                    port.semantic_candidates,
                    intent=port.intent,
                )

            has_cross_domain_obs = any(
                str(getattr(obs, "source", "") or "").casefold() in {"ctrip", "geo"}
                or str(getattr(obs, "capability", "") or getattr(obs, "operation", "") or "").startswith(("ctrip", "geo."))
                for obs in state.observations
            )
            if port.corpus_tool_invoked and has_cross_domain_obs and not port.external_xhs_invoked:
                # Multi-turn hotel/commute/itinerary turn reusing Turn-1 dining candidates:
                # hydrate quietly from local verified DB cache without triggering slow live Dianping browser challenges.
                adaptation = await self._fallback_hydrate_from_db_cache(
                    adaptation,
                    port=port,
                    findings=state.findings,
                    controversies=state.controversies,
                    run_id=run_id,
                )
            elif progress_sink is not None or self._semantic_llm_caller is not None:
                adaptation = await self._hydrate_top_dianping_candidates(
                    adaptation,
                    port=port,
                    capability_names=capability_names,
                    authority_platforms=authority.platforms,
                    findings=state.findings,
                    controversies=state.controversies,
                    run_id=run_id,
                )
            adaptation = await self._persist_projection(adaptation)
            recorder.emit(
                TelemetryObservationKind.EVIDENCE_TRANSFORM,
                "adaptive.evidence.transform",
                outcome=TelemetryObservationOutcome.OK,
                duration_ms=(monotonic() - transform_started) * 1000,
                attributes={
                    "operation": "food_projection",
                    "item_count": len(state.observations),
                    "source_count": len(adaptation.entities),
                    "classification": "food_projection",
                },
            )
            execution = self._project(
                state,
                adaptation,
                context,
                run_id,
                intent=port.intent,
                semantic_candidates=tuple(port.semantic_candidates),
                corpus_reused=port.corpus_tool_invoked,
                external_xhs_crawled=port.external_xhs_invoked,
                shared_xhs_pool_reused=port.shared_xhs_pool_reused,
                geo_direct_hits=port.geo_direct_hits,
            )
            if (
                not execution.response.recommendations
                and active_corpus is not None
                and active_corpus.recommendations
                and not is_city_switched
            ):
                with suppress(Exception):
                    salvaged_recs = [
                        _recommendation_from_corpus_dict(rdict)
                        for rdict in active_corpus.recommendations.values()
                        if isinstance(rdict, Mapping)
                        and rdict.get("name")
                        and not FoodAdaptivePack.is_invalid_shop_name(str(rdict["name"]))
                    ]
                    if salvaged_recs:
                        execution.response.recommendations = salvaged_recs
                        execution.response.status = "ok"
                        execution.response.error_message = None
                        names_prev = "、".join(r.name for r in salvaged_recs[:4])
                        execution.response.summary = (
                            f"结合本会话已采集的 {len(active_corpus.notes)} 篇笔记与 "
                            f"{len(active_corpus.comments)} 条食客评论，为您筛选并保留 "
                            f"{len(salvaged_recs)} 家契合候选门店（含 {names_prev} 等）。"
                        )
                        if isinstance(execution.response.research_metadata, dict):
                            execution.response.research_metadata["corpusReused"] = True
                        context.last_recommendations = {
                            r.name: r.to_dict() for r in salvaged_recs
                        }
                        context.last_summary = execution.response.summary
            if (subj_key or sid_key) and execution.response.recommendations:
                with suppress(Exception):
                    reranked = await get_user_memory_runtime().rerank_recommendations_for_user(
                        execution.response.recommendations,
                        subject_ref=subj_key or None,
                        current_user_input=user_input,
                    )
                    execution.response.recommendations = reranked
                    context.last_recommendations = {r.name: r.to_dict() for r in reranked}
            if (
                not execution.response.recommendations
                and getattr(context, "pinned_shops", None)
                and not is_city_switched
            ):
                with suppress(Exception):
                    pinned_recs = [
                        _recommendation_from_corpus_dict(rdict)
                        for rdict in context.pinned_shops
                        if isinstance(rdict, Mapping) and rdict.get("name")
                    ]
                    if pinned_recs:
                        execution.response.recommendations = pinned_recs
                        execution.response.status = "ok"
                        execution.response.error_message = None
            spatial_plan = extract_spatial_plan(
                state,
                recommendations=execution.response.recommendations,
                pinned_shops=getattr(context, "pinned_shops", None),
                user_input=user_input,
            )
            if spatial_plan is not None:
                execution.response.spatial_plan = spatial_plan
                execution.response.status = "ok"
                execution.response.error_message = None
                context.last_spatial_plan = spatial_plan
                if isinstance(execution.response.research_metadata, dict):
                    execution.response.research_metadata["spatialPlanGenerated"] = True
            if getattr(context, "session_id", ""):
                with suppress(Exception):
                    await append_execution_to_session_corpus(
                        context.session_id,
                        user_input,
                        context,
                        execution,
                        semantic_candidates=port.semantic_candidates,
                    )
                with suppress(Exception):
                    if execution.response.summary:
                        await get_user_memory_runtime().record_turn_and_extract_memories(
                            subject_ref=subj_key or None,
                            session_id=context.session_id,
                            role="assistant",
                            content=execution.response.summary,
                            target_city=context.target_city,
                            turn_index=max(1, context.turn_count),
                        )
            terminal_outcome = _telemetry_outcome(execution.run.outcome)
            recorder.terminal(
                outcome=terminal_outcome,
                status=state.status.value
                if hasattr(state.status, "value")
                else str(state.status),
                duration_ms=(monotonic() - started) * 1000,
                attributes={
                    "operation": "investigation",
                    "item_count": len(state.observations),
                    "source_count": len(execution.run.evidence_refs),
                },
            )
            await _notify(
                progress_sink,
                "investigation_completed",
                run_id=run_id,
                outcome=execution.run.outcome.value,
                observation_count=len(state.observations),
                evidence_count=len(execution.run.evidence_refs),
                gap_count=len(execution.run.gaps),
            )
            return execution
        except asyncio.CancelledError:
            recorder.terminal(
                outcome=TelemetryObservationOutcome.TIMEOUT,
                status="cancelled",
                duration_ms=(monotonic() - started) * 1000,
                attributes={"operation": "investigation"},
            )
            raise
        except Exception as exc:
            recorder.terminal(
                outcome=TelemetryObservationOutcome.ERROR,
                status="failed",
                duration_ms=(monotonic() - started) * 1000,
                attributes={
                    "operation": "investigation",
                    "error_class": type(exc).__name__,
                },
            )
            raise
        finally:
            # Closing an injected scheduler must not close a caller-owned
            # scheduler; it is a queue object, not the MCP session owner.
            if self._scheduler is None and scheduler is not None:
                with suppress(Exception):
                    await scheduler.aclose()
            if session is not None:
                with suppress(Exception):
                    await session.close()

    async def run(self, *args: Any, **kwargs: Any) -> AdaptiveWorkflowExecution:
        """Explicit adapter alias matching the existing workflow boundary."""

        return await self.execute(*args, **kwargs)

    def _effective_capabilities(self, session: ManagedMcpToolSession) -> frozenset[str]:
        snapshot = session.snapshot
        projection = getattr(snapshot, "projection", ())
        redundant_aliases = {
            "dianping.search",
            "dianping.detail",
            "dianping.reviews",
            "dianping.filters",
            "places.filters",
        }
        snapshot_values = {
            str(item.capability)
            for item in projection
            if getattr(item, "capability", None)
            and str(item.capability) not in redundant_aliases
            and not str(item.capability).startswith(("ctrip_login_", "ctrip_list_", "ctrip_resolve_", "account."))
        }
        edge_ctx = get_edge_turn_context()
        edge_planner_caps: set[str] = set()
        if edge_ctx is not None and edge_ctx.executor_device_id and edge_ctx.client_capabilities:
            for c_desc in edge_ctx.client_capabilities:
                spec = resolve_edge_capability_spec(edge_capability_id=c_desc.capabilityId)
                if spec is not None and (set(spec.supported_versions) & set(c_desc.schemaVersions)):
                    edge_planner_caps.add(spec.planner_capability)

        if self._capabilities is None:
            return frozenset(snapshot_values | edge_planner_caps)
        # An explicit allow-list can narrow a pinned snapshot, but never
        # expand it.  Test/fail-closed sessions without a catalog have no
        # projection, so their injected allow-list remains usable.
        combined = snapshot_values | edge_planner_caps
        if combined:
            return frozenset(self._capabilities & combined)
        return self._capabilities

    def _effective_tool_capabilities(
        self,
        session: ManagedMcpToolSession,
        names: frozenset[str],
    ) -> tuple[ToolCapabilityMetadata, ...]:
        """Project one immutable MCP snapshot into the planner contract."""

        if self._tool_capabilities:
            return tuple(
                descriptor
                for descriptor in self._tool_capabilities
                if descriptor.capability is None or str(descriptor.capability) in names
            )
        snapshot = session.snapshot
        tools_by_name = {
            str(item.name): item
            for item in getattr(snapshot, "tools", ())
            if getattr(item, "name", None)
        }
        values: list[ToolCapabilityMetadata] = []
        for projection in getattr(snapshot, "projection", ()):
            capability = str(getattr(projection, "capability", "") or "")
            public_name = str(getattr(projection, "public_name", "") or capability)
            if not capability or capability not in names:
                continue
            definition = tools_by_name.get(public_name)
            raw_input_schema = _capability_schema(
                definition,
                projection,
                field_name="input_schema",
            )
            input_schema = unwrap_single_request_input_schema(raw_input_schema)
            output_schema = _capability_schema(
                definition,
                projection,
                field_name="output_schema",
            )
            capability_metadata = _capability_metadata(projection, definition)
            capability_metadata.update(
                {
                    "platform": str(
                        getattr(
                            getattr(projection, "platform", None),
                            "value",
                            getattr(projection, "platform", ""),
                        )
                    ),
                    "public_name": public_name,
                }
            )
            values.append(
                ToolCapabilityMetadata(
                    name=capability,
                    capability=capability,
                    version=str(getattr(projection, "capability_version", "1.0")),
                    description=str(getattr(definition, "description", "") or ""),
                    input_schema=input_schema,
                    output_schema=output_schema,
                    side_effect=_capability_side_effect(projection, definition),
                    timeout_ms=_capability_int(
                        definition,
                        projection,
                        field_name="timeout_ms",
                        default=30_000,
                    ),
                    cost_units=_capability_float(
                        definition,
                        projection,
                        field_name="cost_units",
                        default=1.0,
                    ),
                    produces_evidence=_capability_bool(
                        definition,
                        projection,
                        capability_metadata,
                        field_name="produces_evidence",
                    ),
                    supports_pagination=_capability_bool(
                        definition,
                        projection,
                        capability_metadata,
                        field_name="supports_pagination",
                    ),
                    metadata=capability_metadata,
                    raw_payload=_capability_raw_payload(definition, projection),
                )
            )
        if values:
            covered = {str(v.capability or v.name) for v in values}
            for missing_cap in sorted(names - covered):
                values.append(
                    ToolCapabilityMetadata(
                        name=missing_cap,
                        capability=missing_cap,
                        description=f"Edge-negotiated capability: {missing_cap}",
                    )
                )
            return tuple(values)
        # A test/fail-closed session may advertise an explicit logical
        # allow-list without exposing a catalog object.  Still give Planner
        # and Critic a typed, provider-neutral capability description.
        return tuple(
            ToolCapabilityMetadata(name=name, capability=name)
            for name in sorted(names)
        )

    async def _hydrate_top_dianping_candidates(
        self,
        adaptation: FoodAdaptationResult,
        *,
        port: ManagedMcpToolPort,
        capability_names: frozenset[str] | None,
        authority_platforms: Sequence[PlatformChannel] = (),
        findings: Iterable[Any] = (),
        controversies: Iterable[Any] = (),
        run_id: str = "run",
    ) -> FoodAdaptationResult:
        """Bounded live hydration of Dianping authoritative store details for top XHS-comment candidates."""
        caps = capability_names or frozenset()
        has_search = any(c in caps for c in ("places.search", "dianping.places.search"))
        has_reviews = any(c in caps for c in ("reviews.search", "dianping.reviews.search"))
        has_detail = any(c in caps for c in ("places.detail", "dianping.places.detail"))
        has_candidates = any(
            ent.get("entity_type") == FoodEntityType.SHOP.value
            and ent.get("candidate")
            and not ent.get("rejected")
            for ent in adaptation.entities
        )
        if not (has_search or has_reviews or has_detail):
            adaptation = await self._fallback_hydrate_from_db_cache(
                adaptation,
                port=port,
                findings=findings,
                controversies=controversies,
                run_id=run_id,
            )
            if (
                has_candidates
                and not adaptation.profiles
                and PlatformChannel.DIANPING in authority_platforms
                and port.snapshot_ref is not None
            ):
                missing_dp_gap = ResearchGap(
                    source="dianping",
                    operation="places.detail",
                    code="dianping_auth_or_challenge_required",
                    message="大众点评账号待扫码或完成安全验证，暂无法补全门店实拍、价格、评分与地理位置",
                    retryable=True,
                )
                return replace(adaptation, gaps=(*adaptation.gaps, missing_dp_gap))
            return adaptation

        extra_envelopes: list[ObservationEnvelope] = []
        hydration_gaps: list[ResearchGap] = []
        sem = asyncio.Semaphore(1)
        dianping_challenged = False
        challenge_reason_msg = ""
        challenge_url_found: str | None = None
        _challenge_url_re = re.compile(
            r"https?://(?:verify\.meituan\.com|(?:www\.|m\.)?dianping\.com)[^\s\"'<>]+",
            re.IGNORECASE,
        )

        def _is_challenge_blocked(call_obj: SourceCall) -> tuple[bool, str, str | None]:
            parts: list[str] = []
            extracted_url: str | None = None
            for raw_attr in (
                getattr(call_obj, "error_code", None),
                getattr(call_obj, "error_message", None),
                getattr(call_obj, "error", None),
            ):
                if raw_attr:
                    parts.append(str(raw_attr))
            if isinstance(call_obj.data, Mapping):
                c_url = call_obj.data.get("challenge_url")
                if isinstance(c_url, str) and c_url.strip():
                    extracted_url = c_url.strip()
                for dk in ("error", "message", "detail"):
                    if call_obj.data.get(dk):
                        parts.append(str(call_obj.data[dk]))
                sc = call_obj.data.get("structuredContent")
                if isinstance(sc, Mapping):
                    if not extracted_url and isinstance(sc.get("challenge_url"), str) and sc["challenge_url"].strip():
                        extracted_url = sc["challenge_url"].strip()
                    if sc.get("error"):
                        parts.append(str(sc["error"]))
            raw_joined = " ".join(parts).strip()
            if not extracted_url and raw_joined:
                m_url = _challenge_url_re.search(raw_joined)
                if m_url:
                    extracted_url = m_url.group(0).rstrip(").,;]")
            joined = raw_joined.casefold()
            if any(
                kw in joined
                for kw in (
                    "interactive verification",
                    "challenge",
                    "not authenticated",
                    "authentication",
                    "cookie expired",
                    "reauth",
                )
            ):
                return True, (raw_joined or "大众点评需完成安全验证或重新扫码登录"), extracted_url
            return False, "", None

        def _candidate_rank_key(ent: Mapping[str, Any]) -> tuple[int, int, int, int]:
            is_cross = 1 if ent.get("is_cross_district") else 0
            geo_tier = 0 if is_cross else (2 if ent.get("resolved_district") == port.intent.target_district and port.intent.target_district else 1)
            is_critic = 1 if ent.get("source") in {"model_critic", "llm_semantic"} else 0
            comm_refs = len(ent.get("raw_comment_refs") or ())
            ev_refs = len(ent.get("evidence_refs") or ())
            return (geo_tier, is_critic, comm_refs, ev_refs)

        ranked_shop_entities = sorted(
            (
                ent
                for ent in adaptation.entities
                if ent.get("entity_type") == FoodEntityType.SHOP.value
                and not ent.get("rejected")
                and ent.get("status") != "rejected"
            ),
            key=_candidate_rank_key,
            reverse=True,
        )

        pinned_dp_decisions: dict[str, dict[str, Any]] = {}

        # Phase 1: Dual-query location-aware Dianping recall + hybrid/LLM batch entity linking (up to 8 candidates)
        if has_search:
            profiles_map = {
                str(item.get("entity_id")): item
                for item in adaptation.profiles
                if isinstance(item, Mapping)
            }
            cands_for_dp: list[SemanticShopCandidate] = []
            ent_id_by_brand: dict[str, str] = {}
            seen_cand_kernels: set[str] = set()
            sem_by_kernel = {
                homophone_skeleton(extract_brand_kernel(sc.core_brand)): sc
                for sc in port.semantic_candidates
                if sc.polarity in {"recommend", "mixed"}
            }

            for ent in ranked_shop_entities:
                if not ent.get("candidate"):
                    continue
                sname = FoodAdaptivePack.normalize_extracted_shop_name(str(ent.get("name") or "").strip())
                if not sname or FoodAdaptivePack.is_invalid_shop_name(sname):
                    continue
                k_skel = homophone_skeleton(extract_brand_kernel(sname) or _clean_shop_name_for_match(sname))
                if not k_skel or k_skel in seen_cand_kernels:
                    continue
                seen_cand_kernels.add(k_skel)
                eid = str(ent.get("entity_id") or "")
                existing_pid = str(ent.get("provider_id") or "").strip()
                mp, me = _match_dianping_profile_or_entity(
                    sname,
                    eid,
                    profiles_map,
                    adaptation.entities,
                    provider_id=existing_pid or None,
                    aliases=tuple(_string_values(ent.get("aliases"))),
                )
                if mp is not None or (me is not None and existing_pid):
                    continue
                sem_obj = sem_by_kernel.get(k_skel) or SemanticShopCandidate(
                    core_brand=sname,
                    aliases=list(_string_values(ent.get("aliases"))) or [sname],
                    district_hints=list(_string_values(ent.get("district_hints"))),
                    landmark_hints=list(_string_values(ent.get("landmark_hints"))),
                    inferred_category=str(ent.get("inferred_category") or ""),
                    resolved_district=str(ent.get("resolved_district") or ""),
                    is_cross_district=bool(ent.get("is_cross_district")),
                    cross_district_label=str(ent.get("cross_district_label") or ""),
                )
                cands_for_dp.append(sem_obj)
                ent_id_by_brand[sem_obj.core_brand] = eid
                if len(cands_for_dp) >= 8:
                    break

            dp_hits_by_brand: dict[str, list[Mapping[str, Any]]] = {}

            async def _search_shop_smart(cand_obj: SemanticShopCandidate) -> list[ObservationEnvelope]:
                nonlocal dianping_challenged, challenge_reason_msg, challenge_url_found
                envs: list[ObservationEnvelope] = []
                if dianping_challenged:
                    return envs
                queries = build_dianping_search_queries(cand_obj, port.intent)
                collected_rows: list[Mapping[str, Any]] = []
                if port.progress_sink is not None:
                    loc_hint = (
                        cand_obj.landmark_hints[0]
                        if cand_obj.landmark_hints
                        else cand_obj.district_hints[0]
                        if cand_obj.district_hints
                        else ""
                    )
                    verify_lbl = f"{cand_obj.core_brand}" + (f"（{loc_hint}）" if loc_hint else "")
                    await _notify(
                        port.progress_sink,
                        "tool_item",
                        step="step5",
                        item_type="shop_verifying",
                        item_id=f"dp:places.search:{cand_obj.core_brand}",
                        title=f"核验商户：{verify_lbl}",
                        done=False,
                        active=True,
                        message=f"正在大众点评检索并核对位置：{verify_lbl}",
                    )
                async with sem:
                    for q_idx, kw in enumerate(queries):
                        if dianping_challenged:
                            break
                        with suppress(Exception):
                            dp_search_args: dict[str, Any] = {
                                "keyword": kw,
                                "_silent_progress": True,
                            }
                            if port.intent.target_city:
                                dp_search_args["city"] = port.intent.target_city
                            elif cand_obj.district_hints:
                                dp_search_args["city"] = cand_obj.district_hints[0]
                            call = await asyncio.wait_for(
                                port.call(
                                    "places.search",
                                    dp_search_args,
                                ),
                                timeout=14.0,
                            )
                            blocked, reason_txt, c_url = _is_challenge_blocked(call)
                            if blocked:
                                dianping_challenged = True
                                challenge_reason_msg = reason_txt
                                if c_url and not challenge_url_found:
                                    challenge_url_found = c_url
                                break
                            if call.success and not (
                                isinstance(call.data, Mapping) and call.data.get("is_error")
                            ):
                                rows = [
                                    r
                                    for r in food_provider_items(call.data, operation="places.search")
                                    if isinstance(r, Mapping)
                                ]
                                collected_rows.extend(rows)
                                aid = f"{run_id}:hydrate:search:{_clean_shop_name_for_match(cand_obj.core_brand)}:{q_idx}"
                                envs.append(_source_call_envelope(call, None, aid))
                                plausible_cnt = sum(
                                    1
                                    for r in collected_rows
                                    if brand_similarity(
                                        cand_obj.core_brand,
                                        str(r.get("name") or r.get("shop_name") or ""),
                                        cand_obj.aliases,
                                    )
                                    >= 0.55
                                )
                                if plausible_cnt >= 2:
                                    break
                dp_hits_by_brand[cand_obj.core_brand] = collected_rows
                return envs

            if cands_for_dp:
                search_env_lists = await asyncio.gather(*(_search_shop_smart(c) for c in cands_for_dp))
                for env_list in search_env_lists:
                    extra_envelopes.extend(env_list)

                if not dianping_challenged:
                    decisions = await resolve_dianping_matches_batch(
                        cands_for_dp,
                        dp_hits_by_brand,
                        intent=port.intent,
                        llm_caller=port.llm_caller,
                    )
                    for cand_obj in cands_for_dp:
                        dec = decisions.get(cand_obj.core_brand)
                        target_eid = ent_id_by_brand.get(cand_obj.core_brand, "")
                        if dec and dec.matched_shop_id and dec.matched_item is not None:
                            pinned_dp_decisions[target_eid] = {
                                "provider_id": dec.matched_shop_id,
                                "dianping_matched_name": dec.matched_shop_name,
                                "structured_fields": dict(dec.matched_item),
                                "resolved_district": dec.resolved_district,
                                "is_cross_district": dec.is_cross_district,
                                "cross_district_label": dec.cross_district_label,
                            }
                            if port.progress_sink is not None:
                                hit = dec.matched_item
                                rating = hit.get("rating") or hit.get("score")
                                price = hit.get("average_price") or hit.get("avg_price") or hit.get("price")
                                addr_p = str(
                                    dec.cross_district_label
                                    or hit.get("region")
                                    or hit.get("business_area")
                                    or hit.get("address")
                                    or ""
                                ).strip()
                                disp_name = (
                                    f"{cand_obj.core_brand} → {dec.matched_shop_name}"
                                    if _clean_shop_name_for_match(cand_obj.core_brand) != _clean_shop_name_for_match(dec.matched_shop_name)
                                    else dec.matched_shop_name
                                )
                                bits = [disp_name]
                                if rating:
                                    bits.append(f"★{rating}")
                                if price:
                                    bits.append(f"¥{price}/人")
                                if addr_p:
                                    bits.append(_truncate(addr_p, 16))
                                port.streamed_dp_keys.add(cand_obj.core_brand)
                                await _notify(
                                    port.progress_sink,
                                    "tool_item",
                                    step="step5",
                                    item_type="shop_verified",
                                    item_id=f"dp:places.search:{cand_obj.core_brand}",
                                    title=" · ".join(bits),
                                    done=True,
                                    active=False,
                                    message=f"已对齐 {len(port.streamed_dp_keys)} 家大众点评真实门店与位置",
                                )
                        else:
                            pinned_dp_decisions[target_eid] = {
                                "dp_unmatched": True,
                                "resolved_district": cand_obj.resolved_district,
                                "is_cross_district": cand_obj.is_cross_district,
                                "cross_district_label": cand_obj.cross_district_label,
                            }
                            if port.progress_sink is not None:
                                await _notify(
                                    port.progress_sink,
                                    "tool_item",
                                    step="step5",
                                    item_type="shop_verified",
                                    item_id=f"dp:places.search:{cand_obj.core_brand}",
                                    title=f"{cand_obj.core_brand} · 大众点评未收录同名同址店（保留食客评论证据）",
                                    done=True,
                                    active=False,
                                )

                if extra_envelopes:
                    merged_obs = (*adaptation.observations, *extra_envelopes)
                    re_adapted = _adapt_observations(self._domain_pack, merged_obs)
                    if re_adapted is not None:
                        adaptation = _merge_model_findings(
                            self._domain_pack,
                            re_adapted,
                            findings=findings,
                            controversies=controversies,
                        )
                        if port.semantic_batches_ran:
                            adaptation = _apply_semantic_candidates_to_adaptation(
                                adaptation,
                                port.semantic_candidates,
                                intent=port.intent,
                            )
                        adaptation = _apply_pinned_dianping_decisions(adaptation, pinned_dp_decisions)

        adaptation = await self._fallback_hydrate_from_db_cache(
            adaptation,
            port=port,
            findings=findings,
            controversies=controversies,
            run_id=run_id,
        )
        if dianping_challenged:
            note_platform_challenge("dianping", challenge_url=challenge_url_found)
            hydration_gaps.append(
                ResearchGap(
                    source="dianping",
                    operation="places.search",
                    code="dianping_challenge_required",
                    message=(
                        "大众点评触发安全验证或登录过期，暂无法拉取权威图片、价格、评分与地址；"
                        "请在左下角点击「点评」完成扫码验证后重试"
                        + (f"（{challenge_reason_msg}）" if challenge_reason_msg else "")
                    ),
                    retryable=True,
                )
            )

        # Phase 2: Hydrate authoritative detail (photos, address, hours, phone, price, dishes) & reviews for top 6 candidates
        if (has_reviews or has_detail) and not dianping_challenged:
            profiles_map = {
                str(item.get("entity_id")): item
                for item in adaptation.profiles
                if isinstance(item, Mapping)
            }
            ranked_after_search = sorted(
                (
                    ent
                    for ent in adaptation.entities
                    if ent.get("entity_type") == FoodEntityType.SHOP.value
                    and not ent.get("rejected")
                    and ent.get("status") != "rejected"
                ),
                key=_candidate_rank_key,
                reverse=True,
            )
            targets_to_enrich: list[tuple[str, str, bool, bool]] = []
            seen_shop_ids: set[str] = set()

            def _collect_targets(only_candidates: bool) -> None:
                for ent in ranked_after_search:
                    if len(targets_to_enrich) >= 6:
                        return
                    if only_candidates and not ent.get("candidate"):
                        continue
                    if ent.get("dp_unmatched"):
                        continue
                    sname = str(ent.get("name") or "").strip()
                    if not sname or FoodAdaptivePack.is_invalid_shop_name(sname):
                        continue
                    eid = str(ent.get("entity_id") or "")
                    pinned_pid = str(ent.get("provider_id") or "").strip()
                    mp, me = _match_dianping_profile_or_entity(
                        sname,
                        eid,
                        profiles_map,
                        adaptation.entities,
                        provider_id=pinned_pid or None,
                        aliases=tuple(_string_values(ent.get("aliases"))),
                    )
                    sf = (
                        (me.get("structured_fields") if me else None)
                        or (ent.get("structured_fields") if isinstance(ent.get("structured_fields"), Mapping) else None)
                        or {}
                    )
                    if not isinstance(sf, Mapping):
                        sf = {}
                    shop_id = str(
                        pinned_pid
                        or (mp or {}).get("provider_id")
                        or sf.get("shop_id")
                        or (me or {}).get("provider_id")
                        or ""
                    ).strip()
                    if not shop_id or shop_id in seen_shop_ids:
                        continue
                    resolved_name = str(
                        ent.get("dianping_matched_name")
                        or (me.get("name") if me else None)
                        or (mp or {}).get("name")
                        or sf.get("name")
                        or sname
                    )
                    mp_stage = str((mp or {}).get("profile_stage") or (mp or {}).get("stage") or "")
                    has_full_detail = mp_stage == "detail" or bool(
                        (mp or {}).get("opening_hours")
                        or (mp or {}).get("business_hours")
                        or (mp or {}).get("photos")
                    )
                    need_detail = has_detail and not has_full_detail
                    need_reviews = has_reviews and not bool((mp or {}).get("review_items"))
                    if need_reviews or need_detail:
                        seen_shop_ids.add(shop_id)
                        targets_to_enrich.append((shop_id, resolved_name, need_reviews, need_detail))

            _collect_targets(only_candidates=True)
            if not targets_to_enrich:
                _collect_targets(only_candidates=False)

            phase2_envelopes: list[ObservationEnvelope] = []

            async def _enrich_shop(
                shop_id: str,
                shop_name: str,
                need_rev: bool,
                need_det: bool,
            ) -> list[ObservationEnvelope]:
                nonlocal dianping_challenged, challenge_reason_msg, challenge_url_found
                out_envs: list[ObservationEnvelope] = []
                if dianping_challenged:
                    return out_envs
                async with sem:
                    if dianping_challenged:
                        return out_envs
                    if need_det:
                        with suppress(Exception):
                            dcall = await asyncio.wait_for(
                                port.call(
                                    "places.detail",
                                    {"shop_id": shop_id, "_shop_name": shop_name},
                                ),
                                timeout=14.0,
                            )
                            blocked, reason_txt, c_url = _is_challenge_blocked(dcall)
                            if blocked:
                                dianping_challenged = True
                                challenge_reason_msg = reason_txt
                                if c_url and not challenge_url_found:
                                    challenge_url_found = c_url
                                return out_envs
                            if dcall.success and not (
                                isinstance(dcall.data, Mapping) and dcall.data.get("is_error")
                            ):
                                enriched_meta = {
                                    **dict(dcall.metadata),
                                    "shop_id": shop_id,
                                    "provider_id": shop_id,
                                    "shop_name": shop_name,
                                    "entity_name": shop_name,
                                }
                                dcall = dcall.model_copy(update={"metadata": enriched_meta})
                                out_envs.append(
                                    _source_call_envelope(
                                        dcall,
                                        None,
                                        f"{run_id}:hydrate:detail:{shop_id}",
                                    )
                                )
                    if need_rev and not dianping_challenged:
                        with suppress(Exception):
                            rcall = await asyncio.wait_for(
                                port.call(
                                    "reviews.search",
                                    {
                                        "shop_id": shop_id,
                                        "max_pages": 1,
                                        "limit": 8,
                                        "hydrate_details": False,
                                        "_shop_name": shop_name,
                                    },
                                ),
                                timeout=16.0,
                            )
                            blocked, reason_txt, c_url = _is_challenge_blocked(rcall)
                            if blocked:
                                dianping_challenged = True
                                challenge_reason_msg = reason_txt
                                if c_url and not challenge_url_found:
                                    challenge_url_found = c_url
                                return out_envs
                            if rcall.success and not (
                                isinstance(rcall.data, Mapping) and rcall.data.get("is_error")
                            ):
                                enriched_meta = {
                                    **dict(rcall.metadata),
                                    "shop_id": shop_id,
                                    "provider_id": shop_id,
                                    "shop_name": shop_name,
                                    "entity_name": shop_name,
                                }
                                rcall = rcall.model_copy(update={"metadata": enriched_meta})
                                out_envs.append(
                                    _source_call_envelope(
                                        rcall,
                                        None,
                                        f"{run_id}:hydrate:reviews:{shop_id}",
                                    )
                                )
                return out_envs

            if targets_to_enrich:
                batches = await asyncio.gather(
                    *(_enrich_shop(sid, sname, nr, nd) for sid, sname, nr, nd in targets_to_enrich)
                )
                for batch in batches:
                    phase2_envelopes.extend(batch)
                if phase2_envelopes:
                    merged_obs = (*adaptation.observations, *phase2_envelopes)
                    re_adapted = _adapt_observations(self._domain_pack, merged_obs)
                    if re_adapted is not None:
                        adaptation = _merge_model_findings(
                            self._domain_pack,
                            re_adapted,
                            findings=findings,
                            controversies=controversies,
                        )
                        if port.semantic_batches_ran:
                            adaptation = _apply_semantic_candidates_to_adaptation(
                                adaptation,
                                port.semantic_candidates,
                                intent=port.intent,
                            )
                        adaptation = _apply_pinned_dianping_decisions(adaptation, pinned_dp_decisions)
                if dianping_challenged and not hydration_gaps:
                    note_platform_challenge("dianping", challenge_url=challenge_url_found)
                    hydration_gaps.append(
                        ResearchGap(
                            source="dianping",
                            operation="places.detail",
                            code="dianping_challenge_required",
                            message="大众点评触发安全验证，部分门店权威详情未能补全",
                            retryable=True,
                        )
                    )

        if hydration_gaps:
            adaptation = replace(adaptation, gaps=(*adaptation.gaps, *hydration_gaps))
        return adaptation

    async def _fallback_hydrate_from_db_cache(
        self,
        adaptation: FoodAdaptationResult,
        *,
        port: ManagedMcpToolPort,
        findings: Iterable[Any] = (),
        controversies: Iterable[Any] = (),
        run_id: str = "run",
    ) -> FoodAdaptationResult:
        """Reuse verified Dianping store records from local ``restaurants`` table when live MCP hits verification."""
        unhydrated_entities = [
            ent
            for ent in adaptation.entities
            if isinstance(ent, Mapping)
            and ent.get("entity_type") == FoodEntityType.SHOP.value
            and ent.get("candidate")
            and not ent.get("rejected")
            and ent.get("status") != "rejected"
            and not ent.get("provider_id")
        ]
        if not unhydrated_entities:
            return adaptation

        brand_terms: list[str] = []
        for ent in unhydrated_entities:
            nm = FoodAdaptivePack.normalize_extracted_shop_name(str(ent.get("name") or "").strip())
            if nm and nm not in brand_terms:
                brand_terms.append(nm)
            kern = extract_brand_kernel(nm)
            if len(kern) >= 2 and kern not in brand_terms:
                brand_terms.append(kern)
            skel = homophone_skeleton(kern) if len(kern) >= 2 else ""
            if len(skel) >= 2 and skel not in brand_terms:
                brand_terms.append(skel)
            for al in _string_values(ent.get("aliases")):
                al_clean = str(al).strip()
                if len(al_clean) >= 2 and al_clean not in brand_terms:
                    brand_terms.append(al_clean)

        if not brand_terms:
            return adaptation

        cached_rows: list[dict[str, Any]] = []
        with suppress(Exception):
            storage = await get_user_storage_service()
            cached_rows = await storage.search_cached_dianping_restaurants(
                brand_terms,
                city=port.intent.target_city or port.target_city or "",
            )
        if not cached_rows:
            return adaptation

        sem_by_kernel = {
            homophone_skeleton(extract_brand_kernel(sc.core_brand)): sc
            for sc in port.semantic_candidates
            if sc.polarity in {"recommend", "mixed"}
        }
        cache_envelopes: list[ObservationEnvelope] = []
        cache_decisions: dict[str, dict[str, Any]] = {}

        for ent in unhydrated_entities:
            eid = str(ent.get("entity_id") or "")
            sname = FoodAdaptivePack.normalize_extracted_shop_name(str(ent.get("name") or "").strip())
            if not sname:
                continue
            k_skel = homophone_skeleton(extract_brand_kernel(sname) or _clean_shop_name_for_match(sname))
            cand_obj = sem_by_kernel.get(k_skel) or SemanticShopCandidate(
                core_brand=sname,
                aliases=list(_string_values(ent.get("aliases"))) or [sname],
                district_hints=list(_string_values(ent.get("district_hints"))),
                landmark_hints=list(_string_values(ent.get("landmark_hints"))),
                inferred_category=str(ent.get("inferred_category") or ""),
            )
            best_sc = 0.0
            best_row: dict[str, Any] | None = None
            best_dist = ""
            best_cross = False
            best_lbl = ""
            for row in cached_rows:
                sc, r_dist, is_cross, cross_lbl = score_dianping_hit(cand_obj, row, port.intent)
                if sc > best_sc:
                    best_sc = sc
                    best_row = row
                    best_dist = r_dist
                    best_cross = is_cross
                    best_lbl = cross_lbl
            if best_row is None or best_sc < 0.72:
                continue

            pid = str(best_row.get("provider_id") or best_row.get("shop_id") or "")
            m_name = str(best_row.get("name") or sname)
            cache_decisions[eid] = {
                "provider_id": pid,
                "dianping_matched_name": m_name,
                "structured_fields": dict(best_row),
                "resolved_district": best_dist or cand_obj.resolved_district,
                "is_cross_district": best_cross,
                "cross_district_label": best_lbl,
                "dp_unmatched": False,
            }
            cache_envelopes.append(
                ObservationEnvelope(
                    observation_id=f"{run_id}:db_cache:{_clean_shop_name_for_match(sname)}",
                    source="dianping",
                    operation="places.detail",
                    items=(dict(best_row),),
                    data={"items": [dict(best_row)]},
                    metadata={"shop_id": pid, "provider_id": pid, "shop_name": m_name, "cached_from_db": True},
                    raw_payload={"items": [dict(best_row)]},
                    completeness="complete",
                )
            )
            if port.progress_sink is not None:
                rating = best_row.get("rating")
                price = best_row.get("average_price")
                addr_p = str(best_lbl or best_row.get("region") or best_row.get("address") or "").strip()
                bits = [m_name]
                if rating:
                    bits.append(f"★{rating}")
                if price:
                    bits.append(f"¥{price}/人")
                if addr_p:
                    bits.append(_truncate(addr_p, 14))
                bits.append("本地核验库")
                port.streamed_dp_keys.add(sname)
                await _notify(
                    port.progress_sink,
                    "tool_item",
                    step="step5",
                    item_type="shop_verified",
                    item_id=f"dp:db_cache:{sname}",
                    title=" · ".join(bits),
                    done=True,
                    active=False,
                    message=f"已从本地核验库复用 {len(cache_decisions)} 家大众点评档案",
                )

        if not cache_envelopes:
            return adaptation

        merged_obs = (*adaptation.observations, *cache_envelopes)
        re_adapted = _adapt_observations(self._domain_pack, merged_obs)
        if re_adapted is not None:
            adaptation = _merge_model_findings(
                self._domain_pack,
                re_adapted,
                findings=findings,
                controversies=controversies,
            )
            if port.semantic_batches_ran:
                adaptation = _apply_semantic_candidates_to_adaptation(
                    adaptation,
                    port.semantic_candidates,
                    intent=port.intent,
                )
            adaptation = _apply_pinned_dianping_decisions(adaptation, cache_decisions)
        return adaptation

    async def _persist_projection(self, adaptation: FoodAdaptationResult) -> FoodAdaptationResult:
        """Commit each evidence/profile projection through its owning boundary."""

        notes = _notes_from_adaptation(adaptation)
        persistence_gaps: list[ResearchGap] = []
        if notes:
            lifecycle_error_start = len(self._evidence.lifecycle_errors)
            try:
                await self._evidence.record_many(notes)
            except Exception as exc:  # preserve projection; expose the gap
                persistence_gaps.append(
                    ResearchGap(
                        source="evidence",
                        operation="evidence.record",
                        code="evidence_persistence_failed",
                        message=type(exc).__name__,
                        retryable=True,
                    )
                )
            # The ledger lives across turns.  Only lifecycle failures created
            # by this write belong to the current investigation result.
            for error in self._evidence.lifecycle_errors[lifecycle_error_start:]:
                if error.get("code") == "evidence_lifecycle_write_failed":
                    persistence_gaps.append(
                        ResearchGap(
                            source="evidence",
                            operation="evidence.lifecycle",
                            code=str(error.get("code")),
                            message=str(error.get("message") or "evidence lifecycle write failed"),
                            retryable=True,
                            details={"note_id": str(error.get("note_id") or "")},
                        )
                    )
        if self._profiles is not None:
            for raw in adaptation.profiles:
                try:
                    profile = ShopProfile.model_validate(_profile_contract(raw))
                    await self._profiles.upsert(profile)
                except Exception as exc:  # preserve usable response; expose the gap
                    # The raw profile stays in the adaptation and response audit.
                    # A persistence failure must not silently turn into a success.
                    persistence_gaps.append(
                        ResearchGap(
                            source="shop_profile",
                            operation="profile.upsert",
                            code="profile_persistence_failed",
                            message=type(exc).__name__,
                            retryable=True,
                            details={"name": str(raw.get("name") or raw.get("entity_id") or "unknown")},
                        )
                    )
        if not persistence_gaps:
            return adaptation
        return FoodAdaptationResult(
            claims=adaptation.claims,
            entities=adaptation.entities,
            controversies=adaptation.controversies,
            gaps=(*adaptation.gaps, *persistence_gaps),
            comments=adaptation.comments,
            profiles=adaptation.profiles,
            raw_comments=adaptation.raw_comments,
            provider_payload_refs=adaptation.provider_payload_refs,
            raw_provider_payloads=adaptation.raw_provider_payloads,
            evidence_refs=adaptation.evidence_refs,
            coverage=adaptation.coverage,
            observations=adaptation.observations,
        )

    @staticmethod
    def _goal(
        user_input: str,
        context: ConversationContext,
        run_id: str,
        *,
        session_memory: Mapping[str, Any] | None = None,
        user_long_term_memory: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        target_city = context.target_city
        augmented_objective = user_input.strip()
        if target_city and target_city not in augmented_objective:
            augmented_objective = f"{target_city} {augmented_objective}"

        compact_last_recs: dict[str, Any] = {}
        for k, v in list((context.last_recommendations or {}).items())[:12]:
            if isinstance(v, Mapping):
                sp_v = v.get("shop_profile") if isinstance(v.get("shop_profile"), Mapping) else (
                    v.get("shopProfile") if isinstance(v.get("shopProfile"), Mapping) else {}
                )
                compact_last_recs[str(k)] = {
                    "name": str(v.get("name") or k),
                    "location": str(v.get("location") or sp_v.get("address") or sp_v.get("region") or "")[:40] or None,
                    "rating": v.get("rating") or sp_v.get("rating"),
                    "average_price": v.get("average_price") or v.get("averagePrice") or sp_v.get("average_price"),
                }
            else:
                compact_last_recs[str(k)] = v

        goal_payload: dict[str, Any] = {
            "run_id": run_id,
            "objective": augmented_objective,
            "user_request": user_input,
            "current_clock": current_shanghai_clock(),
            "conversation_history": context.get_history_for_llm(),
            "context": {
                "last_intent": context.last_intent,
                "last_recommendations": compact_last_recs,
                "excluded_shops": tuple(context.excluded_shops),
                "accumulated_preferences": tuple(context.accumulated_preferences),
                "target_city": context.target_city,
                "turn_count": context.turn_count,
            },
        }
        pinned_norm = normalize_pinboard_candidates(getattr(context, "pinned_shops", None))
        if pinned_norm:
            goal_payload["pinboard_candidates"] = pinned_norm
        if session_memory is not None:
            goal_payload["session_memory"] = dict(session_memory)
        if user_long_term_memory is not None and user_long_term_memory.get("available"):
            goal_payload["user_long_term_memory"] = dict(user_long_term_memory)
        return goal_payload

    def _project(
        self,
        state: InvestigationState,
        adaptation: FoodAdaptationResult | None,
        context: ConversationContext,
        run_id: str,
        *,
        intent: UserIntentConstraint | None = None,
        semantic_candidates: tuple[SemanticShopCandidate, ...] = (),
        corpus_reused: bool = False,
        external_xhs_crawled: bool = False,
        shared_xhs_pool_reused: bool = False,
        geo_direct_hits: int = 0,
    ) -> AdaptiveWorkflowExecution:
        adaptation = adaptation or FoodAdaptationResult()
        rejected_by_critic = _critic_rejected_shop_names(state)
        recommendations = _recommendations(
            adaptation,
            intent=intent,
            rejected_names=rejected_by_critic,
        )
        raw_profiles = list(adaptation.profiles)
        if not raw_profiles and recommendations:
            for r in recommendations:
                if (
                    r.shop_profile
                    and r.shop_profile.get("source") == "dianping"
                    and r.shop_profile.get("status") == "complete"
                ):
                    raw_profiles.append(r.shop_profile)
        profiles = tuple(_profile_contract(item) for item in raw_profiles)
        typed_profiles = tuple(_validate_profile(item) for item in profiles)
        outcome = _outcome(state, adaptation)
        gaps = _merge_gaps((*state.gaps, *adaptation.gaps))
        notes = _notes_from_adaptation(adaptation)
        evidence_refs = tuple(
            sorted({*state.evidence_refs, *adaptation.evidence_refs})
        )
        raw_payload = {
            "adaptive_state": state.model_dump(mode="python"),
            "raw_observations": _raw_observations(state),
            "food_adaptation": adaptation.to_dict(),
        }
        run = ResearchRunResult(
            notes=notes,
            profiles=typed_profiles,
            claims=tuple(cast(JsonValue, item.model_dump(mode="json")) for item in adaptation.claims),
            entities=tuple(cast(JsonValue, item) for item in adaptation.entities),
            controversies=tuple(cast(JsonValue, item) for item in adaptation.controversies),
            evidence_refs=evidence_refs,
            gaps=gaps,
            outcome=outcome,
            raw_payload=raw_payload,
        )
        status = "ok"
        if outcome is ResearchOutcome.FAILED and not state.observations:
            status = "error"
        summary, synthesis = _final_synthesis(
            state,
            adaptation,
            outcome,
            recommendations,
        )
        response = XHSFoodResponse(
            status=status,
            recommendations=recommendations,
            summary=summary,
            error_message=("调查未能获得可用证据" if status == "error" else None),
            research_metadata={
                "strategy": "adaptive_investigation/v1",
                "runId": run_id,
                "outcome": outcome.value,
                "roundCount": len(state.rounds),
                "observationCount": len(state.observations),
                "evidenceCount": len(evidence_refs),
                "coverage": adaptation.coverage.to_dict(),
                "controversyCount": len(adaptation.controversies),
                "shopProfileCount": len(typed_profiles),
                "corpusReused": corpus_reused,
                "externalXhsCrawled": external_xhs_crawled,
                "sharedXhsPoolReused": shared_xhs_pool_reused,
                "geoDirectHits": geo_direct_hits,
                "evidenceSynthesis": synthesis,
            },
            gaps=[gap.model_dump(mode="json") for gap in gaps],
        )
        context.last_intent = context.last_intent or {"query": context.conversation_history[-1]["content"]}
        context.last_notes = [note.model_dump(mode="json") for note in notes]
        context.last_recommendations = {
            item.name: item.to_dict() for item in recommendations
        }
        context.last_summary = summary

        # Persist target_city into context for multi-turn awareness without letting
        # default/fallback provider cities overwrite an already-resolved session city.
        if not context.target_city:
            city = None
            if hasattr(state, "intent") and getattr(state.intent, "location", None):
                city = _clean_target_city_value(state.intent.location)
            if not city:
                for rec in recommendations:
                    cand_c = _clean_target_city_value(getattr(rec, "city", None))
                    if cand_c:
                        city = cand_c
                        break
            if not city:
                for prof in typed_profiles:
                    cand_c = _clean_target_city_value(getattr(prof, "city", None))
                    if cand_c:
                        city = cand_c
                        break
            if not city and context.conversation_history:
                for msg_item in (context.conversation_history[-1], context.conversation_history[0]):
                    parsed_c = parse_user_intent_constraints(str(msg_item.get("content", ""))).target_city
                    if parsed_c:
                        city = parsed_c
                        break
            if city:
                context.target_city = city

        return AdaptiveWorkflowExecution(
            response=response,
            run=run,
            intent=_intent_from_context(context),
            state=state,
            adaptation=adaptation,
            semantic_candidates=semantic_candidates,
        )


def _bind_scheduler_port(
    scheduler: ActionScheduler,
    port: ManagedMcpToolPort,
    capabilities: frozenset[str] | None,
) -> None:
    """Ensure an injected scheduler still uses this run's pinned session."""

    lease = getattr(scheduler, "run_lease", None)
    if lease is not None:
        raise RuntimeError(
            f"injected scheduler is already running investigation {lease}"
        )
    if getattr(scheduler, "executor", None) is None:
        scheduler.bind_tool_port(port, capabilities)


async def _resolve_session(factory: SessionFactory) -> ManagedMcpToolSession:
    value = factory()
    if inspect.isawaitable(value):
        value = await value
    if not isinstance(value, ManagedMcpToolSession):
        raise TypeError("session_factory must return ManagedMcpToolSession")
    return value


def _adapt_observations(
    pack: FoodAdaptivePack,
    observations: Iterable[Any],
) -> FoodAdaptationResult | None:
    envelopes: list[ObservationEnvelope] = []
    for observation in observations:
        if isinstance(observation, CanonicalObservationEnvelope):
            envelopes.append(_canonical_observation_envelope(observation))
            continue
        raw = getattr(observation, "raw_return", observation)
        action = getattr(observation, "action", None)
        envelopes.extend(_observation_envelopes(raw, action, getattr(observation, "action_id", None)))
    if not envelopes:
        return None
    return _demote_unresumable_continuation_gaps(pack.adapt_observation(tuple(envelopes)))


def _demote_unresumable_continuation_gaps(
    adaptation: FoodAdaptationResult,
) -> FoodAdaptationResult:
    """Prevent a missing provider cursor from turning into a page-one retry."""

    if not any(
        bool(envelope.continuation.get("has_more_without_cursor"))
        for envelope in adaptation.observations
    ):
        return adaptation
    gaps: list[ResearchGap] = []
    for gap in adaptation.gaps:
        if gap.code in {"partial_observation", "pagination_incomplete"} and gap.retryable:
            gap = ResearchGap(
                source=gap.source,
                operation=gap.operation,
                code="continuation_missing_cursor",
                message="provider indicated more results but did not return a continuation cursor",
                retryable=False,
                details={
                    **gap.details,
                    "has_more_without_cursor": True,
                    "original_gap_code": gap.code,
                },
            )
        gaps.append(gap)
    deduped = _merge_gaps(gaps)
    missing = tuple(
        sorted(
            {
                item
                for item in adaptation.coverage.missing
                if item not in {"partial_observation", "pagination_incomplete"}
            }
            | {gap.code for gap in deduped if gap.retryable}
        )
    )
    return replace(
        adaptation,
        gaps=deduped,
        coverage=replace(adaptation.coverage, missing=missing),
    )


def _merge_model_findings(
    pack: FoodAdaptivePack,
    adaptation: FoodAdaptationResult,
    *,
    findings: Iterable[Any] = (),
    controversies: Iterable[Any] = (),
) -> FoodAdaptationResult:
    """Project terminal model findings through the Food pack when supported.

    The reducer is deliberately optional so injected legacy packs remain
    usable.  A supported reducer receives the immutable observation
    projection and returns a new projection with auditable candidate entities
    and claims; raw comments and provider payloads remain owned by that
    projection.
    """

    reducer = getattr(pack, "merge_model_findings", None)
    if not callable(reducer):
        reducer = getattr(pack, "reduce_findings", None)
    finding_values = tuple(findings)
    controversy_values = tuple(controversies)
    if not callable(reducer) or not finding_values and not controversy_values:
        return adaptation
    reduced = reducer(
        adaptation,
        findings=finding_values,
        controversies=controversy_values,
    )
    if reduced is None:
        return adaptation
    if not isinstance(reduced, FoodAdaptationResult):
        raise TypeError("Food finding reducer must return FoodAdaptationResult")
    return reduced


def _capability_schema(*sources: Any, field_name: str) -> ContractPayload:
    for source in sources:
        value = _capability_field(source, field_name)
        if isinstance(value, Mapping):
            return cast(ContractPayload, _json_safe(value))
    return {"type": "object"}


def _capability_metadata(*sources: Any) -> dict[str, JsonValue]:
    metadata: dict[str, JsonValue] = {}
    for source in sources:
        value = getattr(source, "metadata", None)
        if isinstance(value, Mapping):
            safe = _json_safe(value)
            if isinstance(safe, Mapping):
                metadata.update(cast(dict[str, JsonValue], safe))
    return metadata


def _capability_side_effect(*sources: Any) -> str:
    for source in sources:
        value = _capability_field(source, "side_effect")
        if value is None:
            continue
        normalized = str(getattr(value, "value", value))
        if normalized in {
            "read_only",
            "account_login",
            "account_mutation",
            "publish",
            "upload",
            "shell",
            "credential_export",
        }:
            return normalized
    return "read_only"


def _capability_int(
    *sources: Any,
    field_name: str,
    default: int,
) -> int:
    for source in sources:
        value = _capability_field(source, field_name)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    return default


def _capability_float(
    *sources: Any,
    field_name: str,
    default: float,
) -> float:
    for source in sources:
        value = _capability_field(source, field_name)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value >= 0:
            return float(value)
    return default


def _capability_bool(*sources: Any, field_name: str) -> bool:
    for source in sources:
        value = _capability_field(source, field_name)
        if isinstance(value, bool):
            return value
    return False


def _capability_field(source: Any, field_name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(field_name)
    return getattr(source, field_name, None)


def _capability_raw_payload(*sources: Any) -> JsonValue | None:
    for source in sources:
        if source is None:
            continue
        model_dump = getattr(source, "model_dump", None)
        if callable(model_dump):
            try:
                return cast(JsonValue, _json_safe(model_dump(mode="python")))
            except Exception:
                pass
        if isinstance(source, Mapping):
            return cast(JsonValue, _json_safe(source))
    return None


def _canonical_observation_envelope(
    observation: CanonicalObservationEnvelope,
) -> ObservationEnvelope:
    """Project the generic envelope into the Food contract without re-parsing raw data.

    The adaptive state deliberately stores JSON-safe canonical values.  This
    explicit projection keeps source/capability identity, cursors, outcome,
    evidence references, and the provider payload available to the Food pack;
    treating ``raw_payload`` as the whole result would lose normalized fields.
    """

    data = observation.data
    operation = observation.capability or "tool.call"
    provider_metadata = food_provider_metadata(data, operation=operation)
    items = _items_from_data(data, operation=operation)
    gap = observation.gap
    metadata = dict(observation.metadata)
    source_call = metadata.get("source_call")
    source_call_metadata = (
        source_call.get("metadata")
        if isinstance(source_call, Mapping)
        and isinstance(source_call.get("metadata"), Mapping)
        else {}
    )
    for key, value in source_call_metadata.items():
        metadata.setdefault(str(key), _json_safe(value))
    source_call_refs = _string_values(
        source_call_metadata.get("provider_payload_refs")
        or source_call_metadata.get("provider_payload_ref")
        or source_call_metadata.get("payload_ref")
    )
    if source_call_refs:
        metadata.setdefault("provider_payload_refs", source_call_refs)
    source_call_ref = _first_string(
        source_call_metadata.get("provider_payload_ref"),
        source_call_metadata.get("payload_ref"),
    )
    if source_call_ref:
        metadata.setdefault("provider_payload_ref", source_call_ref)
    continuation = dict(observation.continuation)
    missing_cursor = bool(continuation.get("has_more_without_cursor"))
    for key, value in provider_metadata.items():
        if value is not None and not (
            missing_cursor and key in {"cursor", "next_cursor", "has_more", "completeness"}
        ):
            metadata.setdefault(key, _json_safe(value))
    if gap is not None:
        metadata.setdefault("gap", gap.model_dump(mode="json"))
    next_cursor = (
        None
        if missing_cursor
        else observation.next_cursor or provider_metadata.get("next_cursor")
    )
    has_more = (
        False
        if missing_cursor
        else observation.has_more or bool(provider_metadata.get("has_more", False))
    )
    completeness = observation.completeness.value
    derived_completeness = provider_metadata.get("completeness")
    if missing_cursor:
        completeness = "partial"
    elif derived_completeness == "partial" or completeness == "unknown":
        completeness = str(derived_completeness or completeness)
    if not observation.success or observation.outcome != ObservationOutcome.SUCCESS:
        if completeness == "complete":
            completeness = "partial"
    food_data = (
        _strip_pagination_more_signals(data) if missing_cursor else _json_safe(data)
    )
    if missing_cursor:
        metadata["has_more_without_cursor"] = True
    payload: dict[str, Any] = {
        "observation_id": observation.observation_id,
        "investigation_id": observation.investigation_id,
        "action_id": observation.action_id,
        "source": observation.source or "adaptive",
        "operation": operation,
        "capability": operation,
        "items": items,
        "data": food_data,
        "raw_payload": (
            _json_safe(observation.raw_payload)
            if observation.raw_payload is not None
            else (_json_safe(food_data) if food_data is not None else None)
        ),
        "evidence_refs": tuple(observation.evidence_refs),
        "cursor": observation.cursor,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "completeness": completeness,
        "continuation": _json_safe(continuation),
        "outcome": observation.outcome.value,
        "success": observation.success,
        "metadata": _json_safe(metadata),
        "provenance": _json_safe(observation.provenance),
        "observed_at": observation.observed_at,
    }
    if gap is not None:
        payload.update(
            {
                "error_code": gap.code,
                "error_message": gap.message,
            }
        )
    try:
        return ObservationEnvelope.coerce(payload)
    except Exception:
        return _fallback_envelope(payload, action=None, action_id=observation.action_id)


def _raw_return_projection(observation: CanonicalObservationEnvelope) -> Any:
    """Expose a typed source call when the canonical state has enough fields.

    ``InvestigationState`` is JSON-safe by design, so an SDK object cannot be
    retained inside it.  Reconstructing the existing ``SourceCall`` contract
    at the compatibility boundary preserves the public shape and, crucially,
    the untouched provider payload instead of returning an opaque summary.
    """

    source = observation.source
    operation = observation.capability
    if not source or not operation:
        return observation.raw_return
    gap = observation.gap
    metadata = dict(observation.metadata)
    metadata.setdefault("observation_id", observation.observation_id)
    metadata.setdefault("investigation_id", observation.investigation_id)
    return SourceCall(
        source=source,
        operation=operation,
        success=observation.success,
        data=cast(JsonValue, _json_safe(observation.data)),
        error_code=gap.code if gap is not None else None,
        error_message=gap.message if gap is not None else None,
        retryable=gap.retryable if gap is not None else False,
        metadata=cast(ContractPayload, _json_safe(metadata)),
        raw_payload=_json_safe(observation.raw_payload),
    )


def _raw_observations(state: InvestigationState) -> tuple[Any, ...]:
    """Return provider returns from the scheduler audit before compatibility projection.

    ``InvestigationState`` stores JSON-safe canonical observations for model
    context.  Its round audit still owns the original scheduler return values,
    so use those values for ``ResearchRunResult.raw_payload`` whenever they
    are available.  This keeps an injected ``SourceCall`` object, including
    metadata and its untouched provider payload, lossless for existing
    consumers.
    """

    raw: list[Any] = []
    for round_record in state.rounds:
        values = getattr(round_record, "native_raw_tool_returns", ())
        if not values:
            values = getattr(round_record, "raw_tool_returns", ())
        if values:
            raw.extend(_restore_raw_return(value) for value in values)
    if raw:
        return tuple(raw)
    return tuple(_raw_return_projection(item) for item in state.observations)


def _restore_raw_return(value: Any) -> Any:
    """Rehydrate a serialized ``SourceCall`` without touching opaque payloads."""

    if isinstance(value, SourceCall):
        return value
    if isinstance(value, Mapping) and {
        "source",
        "operation",
        "success",
    }.issubset(value):
        try:
            return SourceCall.model_validate(value)
        except Exception:
            return value
    return value


def _observation_envelopes(raw: Any, action: Any, action_id: str | None) -> tuple[ObservationEnvelope, ...]:
    if isinstance(raw, SourceEnvelope):
        return (ObservationEnvelope.from_source_envelope(raw),)
    if isinstance(raw, SourceCall):
        return (_source_call_envelope(raw, action, action_id),)
    if hasattr(raw, "source_envelopes"):
        values = raw.source_envelopes or ()
        envelopes = tuple(
            ObservationEnvelope.from_source_envelope(value)
            for value in values
            if isinstance(value, SourceEnvelope)
        )
        if envelopes:
            return envelopes
    if isinstance(raw, Mapping):
        payload = dict(raw)
        if "source" not in payload and "source_id" not in payload:
            payload["source"] = _source_name(action)
        if "operation" not in payload and "op" not in payload and "capability" not in payload:
            payload["operation"] = _action_capability(action)
        if action_id and "action_id" not in payload:
            payload["action_id"] = action_id
        try:
            return (ObservationEnvelope.coerce(payload),)
        except Exception:  # noqa: BLE001 - malformed provider data becomes a raw gap
            return (_fallback_envelope(payload, action, action_id),)
    return (_fallback_envelope({"value": _json_safe(raw)}, action, action_id),)


def _source_call_envelope(call: SourceCall, action: Any, action_id: str | None) -> ObservationEnvelope:
    metadata = dict(call.metadata)
    data = call.data
    provider_metadata = food_provider_metadata(data, operation=call.operation)
    source = _source_name(action)
    if source == "unknown":
        source = _source_name(call)
    raw_payload = call.raw_payload if call.raw_payload is not None else data
    for key, value in provider_metadata.items():
        if value is not None:
            metadata.setdefault(key, _json_safe(value))
    payload: dict[str, Any] = {
        "observation_id": f"{action_id or uuid4().hex}:observation",
        "investigation_id": "adaptive-investigation",
        "action_id": action_id,
        "source": source,
        "operation": call.operation,
        "capability": call.operation,
        "items": _items_from_data(data, operation=call.operation),
        "data": _json_safe(data),
        "raw_payload": _json_safe(raw_payload),
        "provider": call.source,
        "provider_response": _json_safe(raw_payload),
        "provider_payload_refs": _string_values(metadata.get("provider_payload_refs")),
        "provider_payload_ref": _first_string(
            metadata.get("provider_payload_ref"), metadata.get("payload_ref")
        ),
        "success": call.success,
        "error_code": call.error_code,
        "error_message": call.error_message,
        "metadata": metadata,
        "provenance": {"platform": call.source},
        "completeness": metadata.get(
            "completeness",
            provider_metadata.get("completeness", "complete" if call.success else "unknown"),
        ),
        "cursor": metadata.get("cursor", provider_metadata.get("cursor")),
        "next_cursor": metadata.get("next_cursor", provider_metadata.get("next_cursor")),
        "has_more": bool(metadata.get("has_more", provider_metadata.get("has_more", False))),
        "expected_count": metadata.get("expected_count", provider_metadata.get("expected_count")),
    }
    try:
        return ObservationEnvelope.coerce(payload)
    except Exception:  # noqa: BLE001 - preserve call and expose a valid fallback envelope
        return _fallback_envelope(payload, action, action_id)


def _fallback_envelope(payload: Mapping[str, Any], action: Any, action_id: str | None) -> ObservationEnvelope:
    source = _source_name(action)
    if source == "unknown":
        source = str(payload.get("source") or "unknown")
    operation = str(payload.get("operation") or payload.get("capability") or _action_capability(action) or "tool.call")
    safe_data = _json_safe(payload.get("data", payload.get("value")))
    safe_raw = _json_safe(payload.get("raw_payload", payload))
    return ObservationEnvelope(
        observation_id=f"{action_id or uuid4().hex}:observation",
        investigation_id="adaptive-investigation",
        action_id=action_id,
        source=source,
        operation=operation,
        capability=operation,
        items=tuple(_items_from_data(safe_data)),
        data=safe_data,
        raw_payload=safe_raw,
        success=bool(payload.get("success", True)),
        error_code=cast(str | None, payload.get("error_code")),
        error_message=cast(str | None, payload.get("error_message")),
        metadata=cast(ContractPayload, _json_safe(payload.get("metadata", {}))),
        provenance=cast(ContractPayload, {"fallback": True}),
        completeness="unknown",
    )


def _state_observations(state: Any) -> tuple[Any, ...]:
    if state is None:
        return ()
    values = getattr(state, "observations", ())
    return tuple(values) if isinstance(values, Iterable) and not isinstance(values, (str, bytes)) else ()


def _observation_identity(value: Any) -> str | None:
    """Return the stable action identity shared by wave and canonical views."""

    for name in ("action_id", "observation_id", "id"):
        candidate = getattr(value, name, None)
        if candidate:
            return str(candidate).split(":observation:", 1)[-1]
        if isinstance(value, Mapping) and value.get(name):
            return str(value[name]).split(":observation:", 1)[-1]
    return None


def _replace_obs_data(obs: Any, new_data: Any) -> Any:
    if hasattr(obs, "model_copy"):
        return obs.model_copy(update={"data": new_data})
    if hasattr(obs, "__dataclass_fields__"):
        return replace(obs, data=new_data)
    if isinstance(obs, Mapping):
        copied = dict(obs)
        copied["data"] = new_data
        return copied
    return obs


def _compact_observations_for_food_model(obs_seq: Iterable[Any]) -> tuple[Any, ...]:
    trimmed_obs: list[Any] = []
    for obs in obs_seq:
        data = getattr(obs, "data", None) if not isinstance(obs, Mapping) else obs.get("data")
        cap_name = str(
            (getattr(obs, "capability", None) or getattr(obs, "operation", None))
            if not isinstance(obs, Mapping)
            else (obs.get("capability") or obs.get("operation") or "")
        )
        src_name = str(
            getattr(obs, "source", None)
            if not isinstance(obs, Mapping)
            else (obs.get("source") or "")
        ).casefold()
        if isinstance(data, Mapping) and "polyline" in data and data.get("status") == "ok":
            light_geo = {k: v for k, v in data.items() if k != "polyline"}
            trimmed_obs.append(_replace_obs_data(obs, light_geo))
            continue
        # Never erase ctrip / geo observations into food_projection summary_note!
        if src_name in {"ctrip", "geo"} or cap_name.startswith(("ctrip", "geo.")):
            if isinstance(data, Mapping) and len(str(data)) > 14_000:
                compact_cross = dict(data)
                if isinstance(compact_cross.get("items"), list) and len(compact_cross["items"]) > 8:
                    compact_cross["items"] = compact_cross["items"][:8]
                trimmed_obs.append(_replace_obs_data(obs, compact_cross))
            else:
                trimmed_obs.append(obs)
            continue
        if isinstance(data, Mapping) and data.get("corpus_reused") and len(str(data)) > 10_000:
            compact_corpus = {
                k: v for k, v in data.items() if k != "comments"
            }
            compact_corpus["comment_count_trimmed"] = len(data.get("comments") or ())
            trimmed_obs.append(_replace_obs_data(obs, compact_corpus))
            continue
        serialized_len = len(str(data)) if data is not None else 0
        if serialized_len <= 10_000:
            trimmed_obs.append(obs)
            continue
        compact_summary = {
            "summary_note": "normalized in goal.food_projection",
            "item_count": len(
                food_provider_items(
                    data,
                    operation=cap_name,
                )
            ),
        }
        trimmed_obs.append(_replace_obs_data(obs, compact_summary))
    return tuple(trimmed_obs)


def _compact_state_for_food_model(state: Any) -> Any:
    """Trim multi-hundred-KB raw MCP item arrays in state observations when Food claims are already projected.

    Small test observations (< 10 KB) pass through untouched so contract tests
    continue to inspect ``state.observations`` verbatim.
    """

    obs_seq = _state_observations(state)
    if not obs_seq:
        return state
    trimmed_obs = _compact_observations_for_food_model(obs_seq)
    if all(a is b for a, b in zip(obs_seq, trimmed_obs)):
        return state
    if hasattr(state, "model_copy"):
        return state.model_copy(update={"observations": trimmed_obs})
    if hasattr(state, "__dataclass_fields__"):
        return replace(state, observations=trimmed_obs)
    if isinstance(state, Mapping):
        copied_state = dict(state)
        copied_state["observations"] = list(trimmed_obs)
        return copied_state
    return state


def _enrich_goal(
    goal: Any,
    adaptation: FoodAdaptationResult | None,
    *,
    pack: FoodAdaptivePack | None = None,
    run_id: str = "run",
    existing_action_ids: Sequence[str] = (),
    include_comments: bool = True,
) -> Any:
    if adaptation is None and pack is None:
        return goal
    projection = adaptation.to_model_context(include_comments=include_comments) if adaptation is not None else {
        "schema_version": "food-adaptive/v1",
        "claims": [],
        "entities": [],
        "controversies": [],
        "gaps": [],
        "comments": [],
        "profiles": [],
        "provider_payload_refs": [],
        "evidence_refs": [],
        "coverage": {},
    }
    claims_list = projection.get("claims")
    if isinstance(claims_list, list) and len(claims_list) > 45:
        with_shops = [
            c
            for c in claims_list
            if isinstance(c, Mapping)
            and isinstance(c.get("attributes"), Mapping)
            and c["attributes"].get("mentioned_shops")
        ]
        without_shops = [c for c in claims_list if c not in with_shops]
        projection["claims"] = (with_shops + without_shops)[:45]
    comments_list = projection.get("comments")
    if isinstance(comments_list, list) and len(comments_list) > 25:
        projection["comments"] = comments_list[:25]
    refs_list = projection.get("evidence_refs")
    if isinstance(refs_list, list) and len(refs_list) > 60:
        projection["evidence_refs"] = refs_list[:60]
    if pack is not None:
        # The declaration is the Food Pack's policy surface.  It is included
        # on the first turn as well as later turns so the model can choose a
        # sensible source order without a fixed search workflow in the engine.
        domain_policy = dict(pack.describe().to_dict())
        domain_policy["source_division_of_labor"] = {
            "xhs": (
                "小红书仅用于从真实食客评论区（comments.search / notes.search 的评论列表）"
                "挖掘高口碑候选店名、真实食客优缺点反馈与避雷争议；严禁将博主营销标题或正文软文当作店铺详情，"
                "且【绝对严禁】把评论区或会话记忆里已提取出的具体店名拼进 notes.search 去逐店搜索核验！"
                "门店基础信息与真实性核验由循环结束后的大众点评自动补全阶段统一完成。"
            ),
            "dianping": (
                "系统在 InvestigationLoop 结束（Critic 设 stop=true）后，会自动对排名前列的候选店批量执行"
                "大众点评权威补全（places.search -> places.detail + 本地权威库兜底）。"
                "因此，在循环内部无需因为 food_projection.profiles 为空或 follow_up_candidates 存在 places.search 而继续循环！"
            ),
            "session_memory_and_autonomous_tool_strategy": (
                "【多轮意图理解、上下文空间记忆与跨域工具自主编排准则】：\n"
                "1. Planner 工具编排准则——根据用户真实目标与信息依赖关系自主组合原子工具，严禁套用死板单一模板：\n"
                "   - 当 `goal.session_memory.available=false` 且需发掘本地美食：调用精炼的 `notes.search`（2～3个核心词）。\n"
                "   - 当 `goal.session_memory.available=true`（同城多轮会话！注意：`session_memory` 仅为索引摘要，凡需复用历史餐饮候选或提取其所在商圈/街区位置，必须调用 `session.corpus_search` 或 `session.shop_dossier` 载入证据流）：\n"
                "     (a) 【门店对比/单店细节追问】：调用 `session.shop_dossier`。\n"
                "     (b) 【纯美食细分筛选】：若 `candidate_index` 中已有 >=3 家可能契合的门店且未要求拓新，调用 `session.corpus_search`（无需重复调 `notes.search`）；若 <3 家或要求拓新，并行输出 `session.corpus_search` + `notes.search`。\n"
                "     (c) 【跨领域协同推理（如『结合前面美食位置找通勤方便的酒店 + 看酒店评价 + 规划路线/车次』）】：\n"
                "         * 先提取/筛选符合条件的餐饮候选集合及其聚集区域（调用 `session.corpus_search`，并结合 `session_memory.spatial_clusters` 识别核心区县/老街/景区，例如『海陵区 泰州老街 凤城河』）；\n"
                "         * 调用携程酒店工具 `ctrip_hotel_search`（准确传入 `city`、`check_in` 如『本周五』、`area` 核心餐饮聚集商圈、`brands` 品牌偏好如 `['华住会', '如家']`、`max_price` 预算上限、`min_open_or_renovation_year` 如 `2024`、`bed_preference` 床型偏好），获取真实房价、开业/装修年份与 `GCJ-02` 坐标（可在第 0 轮与 `session.corpus_search` 并行调用，或在第 0 轮拿到精确门店商圈后于第 1 轮调用）；\n"
                "         * 对排名前 2～3 家的重点候选酒店，调用 `ctrip_hotel_reviews`（传入数字 `hotel_id`）深挖真实住客评价（核验隔音、新装修气味、卫生与出行便利度）；\n"
                "         * 紧接着调用高德路网工具 `geo.distance_matrix`（将候选酒店坐标/名称作为 `origins`，将筛出的代表性早茶/小吃/中餐门店作为 `destinations`）及 `geo.route_plan`（为首选酒店到核心美食点生成带清晰 `label` 的真实轨迹），用实测公里数与通行分钟数验证通勤便利性！\n"
                "2. Critic 轮末完备性评估与停止准则（严禁在跨域目标未完成时提前早停！）：\n"
                "   - Critic 必须对照 `goal.user_request` 逐项核查所有子目标是否均已获得真实工具观测（`state.observations`）：\n"
                "     * 若本轮仅为【纯餐饮推荐/筛选】：当 `food_projection.entities` 中契合候选门店 >=3 家（或对比追问已获证据）时，立即设 `stop=true`（大众点评补全在 `stop=true` 后自动运行）。\n"
                "     * 若本轮包含【酒店筛选 / 车次航班 / 通勤路程测算 / 行程时间窗】：**绝对严禁仅因餐饮候选已满 3 家就设 `stop=true`！** 必须保持 `stop=false, replan_required=true` 推进下一轮，直至：(i) `ctrip_hotel_search` 已返回真实酒店价格/年份/坐标且重点候选已完成 `ctrip_hotel_reviews` 口碑核验，且 (ii) 若涉及通勤方便、距离远近或路线衔接，`geo.distance_matrix` / `geo.route_plan` 已完成酒店与目标餐饮店之间的实测路网计算后，方可设 `stop=true`！"
            ),
            "long_term_user_memory_and_travel_synergy": (
                "【跨会话长期记忆与出行协同准则】：\n"
                "1. 查看 goal.user_long_term_memory：若存在 hard_constraints（如不吃香菜/海鲜过敏/忌辛辣），必须在搜索词与 Critic 筛选中严格排除违禁品类；"
                "若用户本轮未限定具体风味，优先结合其 taste_preferences 与 inferred_affinities 构造精炼搜索词。\n"
                "2. 若用户明确追忆过往会话或收藏（如『我之前搜过/收藏过的那家烧烤叫啥』），调用 user.memory_search 跨会话召回。\n"
                "3. 若当前工具池包含 ctrip_* 工具且用户同时询问高铁/航班/酒店住宿，可在检索美食的同时协同调用携程工具补全车次或酒店信息。"
            ),
            "spatial_temporal_and_itinerary_reasoning": (
                "【开放式空间路网、时间窗与多方行程协同推理准则（拒绝心算瞎猜，自由组合原子工具实测）】：\n"
                "当工具池包含 `geo.*`（`geo.resolve_location`, `geo.search_around`, `geo.route_plan`, `geo.distance_matrix`, `geo.weather`, `geo.time_check`）或 `ctrip_*` 时：\n"
                "0. **Planner 第 0 轮铁律（严禁零工具心算路程与时间）**：只要用户诉求涉及路线、路程耗时、几点出发、酒店休整衔接、营业打烊/截单判定或多人异地汇合，即便 `goal.pinboard_candidates` 已给出餐厅坐标与营业时间，Planner 在第 0 轮**绝对严禁设 `stop=true` 或返回空 `actions`**！必须调用真实的 `geo.*` 工具（如 `geo.route_plan`、`geo.distance_matrix`、`geo.time_check`）获取真实路网耗时、折线轨迹与时间窗校验结果！\n"
                "1. **利用备选篮与基准时钟**：查看 `goal.current_clock` 获取真实当前时刻，查看 `goal.pinboard_candidates` 获取用户备选店铺（若其已带 `location_coord` / `opening_hours`，可直接传入 `geo.route_plan` / `geo.distance_matrix` / `geo.time_check`，无需重复爬取小红书；仅当备选店全部打烊不合时宜或需在新折中区域补找新店时，才组合调用 `geo.search_around` / `notes.search`）。\n"
                "2. **锚点落盘与多点比选**：用户口述的车站/酒店/地标（如『湖州站』『喜来登酒店』『南浔古镇』）可直接作为地名传给 `geo.route_plan` 或 `geo.distance_matrix`（服务端自动解析坐标），也可调用 `geo.resolve_location` / `ctrip_hotel_search`；多候选店或双人异地汇合优先调用 `geo.distance_matrix` 比选耗时。\n"
                "3. **真实轨迹与多角色路线**：对拟推荐或对比的关键出行路段（如『第一段：湖州站→喜来登』『第二段：喜来登→叶记牛肉火锅』『朋友出发：南浔古镇→叶记牛肉火锅』），必须调用 `geo.route_plan` 并传入清晰的 `label` 参数，前端地图沙盘将据此绘制真实 `GCJ-02` 多色轨迹折线。\n"
                "4. **营业截单、排队并发与 Critic 收敛**：调用 `geo.time_check` 校验顺延到店时刻是否遭遇打烊或截单风险；当 `state.observations` 中已有成功的 `geo.route_plan` / `geo.time_check` 实测结果足以支撑行程与汇合方案时，Critic 立即设 `stop=true`（纯行程/汇合轮次无需强求新抓 >=3 家小红书门店）。"
            ),
        }
        projection["domain_policy"] = domain_policy
        # The pack supplies bounded, domain-aware candidates as context.  The
        # model still owns the decision to emit them; this is not an implicit
        # second planner or an automatic provider call.
        try:
            projection["follow_up_candidates"] = [
                action.model_dump(mode="json")
                for action in pack.next_actions(
                    adaptation,
                    run_id=run_id,
                    existing_action_ids=existing_action_ids,
                )
            ]
        except Exception:
            # A malformed provider projection must not prevent the generic
            # planner/critic from seeing the valid claims and coverage.
            projection["follow_up_candidates"] = []
    if isinstance(goal, Mapping):
        enriched = dict(goal)
        enriched["food_projection"] = projection
        return enriched
    return {"objective": goal, "food_projection": projection}


def _investigation_id(state: Any, goal: Any) -> str:
    value = getattr(state, "investigation_id", None)
    if value:
        return str(value)
    if isinstance(goal, Mapping) and goal.get("run_id"):
        return str(goal["run_id"])
    return "run"


def _state_action_ids(state: Any) -> tuple[str, ...]:
    if state is None:
        return ()
    values: list[str] = []
    for observation in _state_observations(state):
        action_id = getattr(observation, "action_id", None)
        if action_id:
            values.append(str(action_id))
    plan = getattr(state, "plan", None)
    for action in getattr(plan, "actions", ()):
        action_id = getattr(action, "action_id", None)
        if action_id:
            values.append(str(action_id))
    return tuple(dict.fromkeys(values))


def _invoke_named(method: Callable[..., Any], first: Any, values: Mapping[str, Any]) -> Any:
    try:
        params = list(inspect.signature(method).parameters.values())
    except (TypeError, ValueError):
        return method(first)
    names = {item.name for item in params}
    kwargs = {name: value for name, value in values.items() if name in names}
    if "goal" in names:
        kwargs["goal"] = first
        return method(**kwargs)
    if params and params[0].name in {"request", "input", "prompt", "query"}:
        kwargs[params[0].name] = first
        return method(**kwargs)
    return method(first, **kwargs)


def _source_name(value: Any) -> str:
    explicit = _first_string(getattr(value, "source", None), getattr(value, "provider", None))
    if explicit:
        normalized = explicit.casefold()
        return "xhs" if normalized in {"xhs_pc", "xhs", "xiaohongshu"} else "dianping" if normalized in {"dp", "dianping"} else explicit
    capability = _action_capability(value)
    return "xhs" if capability.startswith(("notes.", "comments.")) else "dianping" if capability.startswith(("places.", "reviews.")) else "unknown"


def _action_capability(action: Any) -> str:
    value = getattr(action, "capability", None) or getattr(action, "tool", None) or getattr(action, "kind", None)
    return str(getattr(value, "value", value) or "tool.call")


def _items_from_data(data: Any, *, operation: str | None = None) -> tuple[Any, ...]:
    return food_provider_items(data, operation=operation)


def _profile_contract(value: Mapping[str, Any]) -> dict[str, Any]:
    profile = dict(value)
    provider_id = profile.get("provider_id")
    source = str(profile.get("source") or "dianping")
    refs = dict(profile.get("provider_refs") or {})
    if provider_id:
        refs.setdefault(source, str(provider_id))
    profile["provider_refs"] = refs
    profile.setdefault("source_payload", value.get("source_payload", value))
    return profile


def _validate_profile(value: Mapping[str, Any]) -> Any:
    from food_agent.contracts import ShopProfile

    try:
        return ShopProfile.model_validate(value)
    except Exception:
        # A malformed profile must remain visible as a typed gap, but cannot
        # prevent comment evidence and other valid profiles from being returned.
        return ShopProfile(name=str(value.get("name") or value.get("entity_id") or "unknown"), source_payload=value)


def _apply_semantic_candidates_to_adaptation(
    adaptation: FoodAdaptationResult,
    semantic_candidates: Sequence[SemanticShopCandidate],
    *,
    intent: UserIntentConstraint,
) -> FoodAdaptationResult:
    """Replace noisy regex candidate flags with LLM-verified, intent-aligned shop candidates."""
    pos_cands = [
        c
        for c in semantic_candidates
        if c.polarity in {"recommend", "mixed"} and c.evidence_quotes
    ]
    avoid_cands = [
        c
        for c in semantic_candidates
        if c.polarity == "avoid" or (c.negative_quotes and not c.evidence_quotes)
    ]

    pos_by_skel = {
        homophone_skeleton(extract_brand_kernel(c.core_brand) or _clean_shop_name_for_match(c.core_brand)): c
        for c in pos_cands
    }
    avoid_skels = {
        homophone_skeleton(extract_brand_kernel(c.core_brand) or _clean_shop_name_for_match(c.core_brand))
        for c in avoid_cands
    }

    updated_entities: list[dict[str, Any]] = []
    matched_pos_skels: set[str] = set()

    for raw_ent in adaptation.entities:
        if not isinstance(raw_ent, Mapping):
            continue
        ent = dict(raw_ent)
        if ent.get("entity_type") != FoodEntityType.SHOP.value:
            updated_entities.append(ent)
            continue
        ename = str(ent.get("name") or "").strip()
        eskel = homophone_skeleton(extract_brand_kernel(ename) or _clean_shop_name_for_match(ename))
        if eskel in avoid_skels:
            ent["candidate"] = False
            ent["rejected"] = True
            ent["status"] = "rejected"
            updated_entities.append(ent)
            continue
        if eskel in pos_by_skel:
            sc = pos_by_skel[eskel]
            matched_pos_skels.add(eskel)
            ent["name"] = sc.core_brand
            ent["candidate"] = True
            ent["rejected"] = False
            ent["status"] = "enriched" if ent.get("status") == "enriched" else "candidate"
            ent["source"] = "model_critic"
            ent["aliases"] = list(sc.aliases)
            ent["district_hints"] = list(sc.district_hints)
            ent["landmark_hints"] = list(sc.landmark_hints)
            ent["inferred_category"] = sc.inferred_category
            ent["resolved_district"] = sc.resolved_district
            ent["is_cross_district"] = sc.is_cross_district
            ent["cross_district_label"] = sc.cross_district_label
            ent["dishes"] = list(dict.fromkeys([*_string_values(ent.get("dishes")), *sc.recommended_dishes]))
            ent["raw_comment_refs"] = list(
                dict.fromkeys([*_string_values(ent.get("raw_comment_refs")), *sc.evidence_comment_refs])
            )
            ent["evidence_refs"] = list(
                dict.fromkeys([*_string_values(ent.get("evidence_refs")), *sc.evidence_comment_refs])
            )
            updated_entities.append(ent)
            continue
        # Demote regex-only candidates that were NOT endorsed by the semantic LLM extractor
        if ent.get("candidate") and pos_cands:
            ent["candidate"] = False
            ent["rejected"] = True
            ent["status"] = "rejected"
        updated_entities.append(ent)

    for skel, sc in pos_by_skel.items():
        if skel in matched_pos_skels:
            continue
        eid = f"{FoodEntityType.SHOP.value}:{''.join(sc.core_brand.casefold().split())}"
        updated_entities.append(
            {
                "entity_id": eid,
                "entity_type": FoodEntityType.SHOP.value,
                "name": sc.core_brand,
                "normalized_name": _clean_shop_name_for_match(sc.core_brand),
                "status": "candidate",
                "candidate": True,
                "rejected": False,
                "source": "model_critic",
                "aliases": list(sc.aliases),
                "district_hints": list(sc.district_hints),
                "landmark_hints": list(sc.landmark_hints),
                "inferred_category": sc.inferred_category,
                "resolved_district": sc.resolved_district,
                "is_cross_district": sc.is_cross_district,
                "cross_district_label": sc.cross_district_label,
                "dishes": list(sc.recommended_dishes),
                "raw_comment_refs": list(sc.evidence_comment_refs),
                "evidence_refs": list(sc.evidence_comment_refs),
            }
        )

    existing_claim_ids = {c.claim_id for c in adaptation.claims}
    extra_claims: list[InsightClaim] = []
    for sc in pos_cands:
        refs = tuple(sc.evidence_comment_refs) or ("xhs:semantic",)
        for idx_q, q_txt in enumerate(sc.evidence_quotes[:3]):
            cid = f"semantic:{_clean_shop_name_for_match(sc.core_brand)}:{idx_q}"
            if cid in existing_claim_ids:
                continue
            existing_claim_ids.add(cid)
            extra_claims.append(
                InsightClaim(
                    claim_id=cid,
                    text=q_txt,
                    evidence_refs=refs,
                    attributes={
                        "claim_type": "recommendation",
                        "source": "llm_semantic",
                        "mentioned_shops": [sc.core_brand, *sc.aliases],
                        "mentioned_dishes": list(sc.recommended_dishes),
                        "sentiment": "positive",
                    },
                )
            )

    extra_controversies: list[dict[str, Any]] = list(adaptation.controversies)
    seen_cont_entities = {str(c.get("entity") or "") for c in extra_controversies if isinstance(c, Mapping)}
    for ac in [*avoid_cands, *(c for c in pos_cands if c.negative_quotes)]:
        if ac.core_brand in seen_cont_entities or not ac.negative_quotes:
            continue
        seen_cont_entities.add(ac.core_brand)
        eid = f"{FoodEntityType.SHOP.value}:{''.join(ac.core_brand.casefold().split())}"
        extra_controversies.append(
            {
                "controversy_id": f"avoid:{_clean_shop_name_for_match(ac.core_brand)}",
                "entity_id": eid,
                "entity": ac.core_brand,
                "topic": f"{ac.core_brand} 口碑避雷反馈",
                "kind": "negative_feedback",
                "status": "unresolved",
                "description": ac.negative_quotes[0][:140],
                "evidence_refs": list(ac.evidence_comment_refs),
            }
        )

    del intent
    return replace(
        adaptation,
        entities=tuple(updated_entities),
        claims=(*adaptation.claims, *extra_claims),
        controversies=tuple(extra_controversies),
    )


def _apply_pinned_dianping_decisions(
    adaptation: FoodAdaptationResult,
    pinned_decisions: Mapping[str, Mapping[str, Any]],
) -> FoodAdaptationResult:
    if not pinned_decisions:
        return adaptation
    updated: list[dict[str, Any]] = []
    for raw_ent in adaptation.entities:
        if not isinstance(raw_ent, Mapping):
            continue
        ent = dict(raw_ent)
        eid = str(ent.get("entity_id") or "")
        dec = pinned_decisions.get(eid)
        if dec is not None:
            for k, v in dec.items():
                if v is not None:
                    ent[k] = v
        updated.append(ent)
    return replace(adaptation, entities=tuple(updated))


def _clean_shop_name_for_match(name: str) -> str:
    name = re.sub(r'[\(（][^\)）]+[\)）]', '', name)
    return re.sub(r'[\s·\-_/、]+', '', name).lower()


def _match_dianping_profile_or_entity(
    name: str,
    entity_id: str,
    profiles: Mapping[str, Mapping[str, Any]],
    entities: Sequence[Mapping[str, Any]],
    *,
    provider_id: str | None = None,
    aliases: Sequence[str] = (),
    dp_unmatched: bool = False,
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """Find matching Dianping profile or search entity by pinned provider_id, brand kernel, or homophone match."""
    if dp_unmatched:
        return None, None

    pid_str = str(provider_id or "").strip()
    if pid_str:
        for p in profiles.values():
            p_pid = str(p.get("provider_id") or p.get("shop_id") or "").strip()
            if p_pid == pid_str:
                return p, None
        for e in entities:
            if e.get("entity_type") != FoodEntityType.SHOP.value:
                continue
            fields = e.get("structured_fields")
            if not isinstance(fields, Mapping) or not fields:
                continue
            e_pid = str(e.get("provider_id") or fields.get("shop_id") or fields.get("provider_id") or "").strip()
            if e_pid == pid_str:
                return None, e

    if entity_id in profiles:
        return profiles[entity_id], None
    for p in profiles.values():
        if p.get("name") == name or p.get("entity_id") == entity_id:
            return p, None

    for e in entities:
        if e.get("entity_id") == entity_id and e.get("structured_fields"):
            return None, e

    clean_target = _clean_shop_name_for_match(name)
    if not clean_target or len(clean_target) < 2:
        return None, None

    best_profile = None
    best_p_score = 0.0
    for p in profiles.values():
        p_name = str(p.get("name") or "")
        sim = brand_similarity(name, p_name, aliases)
        if sim >= 0.84 and sim > best_p_score:
            best_p_score = sim
            best_profile = p
    if best_profile is not None:
        return best_profile, None

    best_entity = None
    best_e_score = 0.0
    for e in entities:
        if e.get("entity_type") != FoodEntityType.SHOP.value:
            continue
        fields = e.get("structured_fields")
        if not isinstance(fields, Mapping) or not fields:
            continue
        e_name = str(e.get("name") or fields.get("name") or "")
        sim = brand_similarity(name, e_name, aliases)
        if sim >= 0.84 and sim > best_e_score:
            best_e_score = sim
            best_entity = e

    return None, best_entity


_BRACKET_EMOJI_RE = re.compile(r"\[[A-Za-z0-9\u4e00-\u9fff]{1,8}\]")
_DISH_HEADER_LINE_RE = re.compile(
    r"^[\u4e00-\u9fff]{2,11}(?:肉|牛|猪|羊|鸡|鸭|鱼|虾|蟹|排|膜|面|粉|饭|粥|汤|饼|饺|包|锅|豆腐|蛋|菜|串|翅|爪|肚|肠|蛙|鹅|煲|糕|卷|桑格|大酱|肥牛|刺身|寿司|生煎|小笼|馄饨)$"
)


def _clean_diner_review_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _BRACKET_EMOJI_RE.sub("", raw)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    return "\n".join(lines).strip()


def _extract_dish_snippet(content: str, aliases: Sequence[str]) -> str:
    """Extract the most relevant sentence or paragraph mentioning a dish from a diner review."""
    if not content:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n+", content) if p.strip()]
    for idx, para in enumerate(paragraphs):
        for alias in aliases:
            if alias and alias in para:
                if para in aliases and idx + 1 < len(paragraphs):
                    combined = f"{para}：{paragraphs[idx + 1]}"
                    return combined[:130] + ("…" if len(combined) > 130 else "")
                sentences = [s.strip() for s in re.split(r"[。！？!?；;]", para) if s.strip()]
                for s_idx, sent in enumerate(sentences):
                    if alias in sent:
                        chunk = sent
                        if len(chunk) < 28 and s_idx + 1 < len(sentences):
                            chunk = f"{chunk}，{sentences[s_idx + 1]}"
                        return chunk[:130] + ("…" if len(chunk) > 130 else "")
                return para[:130] + ("…" if len(para) > 130 else "")
    return content[:110] + ("…" if len(content) > 110 else "")


def _build_shop_media_and_dish_evidence(
    *,
    raw_shop_name: str,
    resolved_name: str,
    entity_id: str,
    provider_id: Any,
    base_dishes: Sequence[str],
    matched_profile: Mapping[str, Any] | None,
    fields: Mapping[str, Any],
    claims_texts: Sequence[str],
    adaptation: FoodAdaptationResult,
) -> dict[str, Any]:
    """Cross-link Dianping & XHS photos, signature dishes, and matching diner reviews."""
    mp = matched_profile or {}
    shop_id_str = str(provider_id or "").strip()
    core_brand = re.sub(r"[\(（][^\)）]*[\)）]", "", str(resolved_name or raw_shop_name)).strip()
    shop_match_tokens = [
        tok
        for tok in dict.fromkeys([str(raw_shop_name).strip(), str(resolved_name).strip(), core_brand])
        if len(tok) >= 2
    ]

    # 1. Gather Dianping review items from profile and any raw reviews.search envelope for this shop
    dp_review_rows: list[Mapping[str, Any]] = []
    seen_dp_rev_ids: set[str] = set()

    def _add_dp_review_rows(rows: Any) -> None:
        if not isinstance(rows, (list, tuple)):
            return
        for r in rows:
            if not isinstance(r, Mapping):
                continue
            rid = str(r.get("review_id") or r.get("id") or "")
            sig = rid or str(r.get("content") or "")[:60]
            if not sig or sig in seen_dp_rev_ids:
                continue
            seen_dp_rev_ids.add(sig)
            dp_review_rows.append(r)

    _add_dp_review_rows(mp.get("review_items"))
    sp_raw = mp.get("source_payload")
    if isinstance(sp_raw, Mapping):
        _add_dp_review_rows(sp_raw.get("review_items"))
        _add_dp_review_rows(sp_raw.get("items"))

    if shop_id_str:
        for env in adaptation.observations:
            if env.operation.casefold() != "reviews.search":
                continue
            env_sid = str(
                env.metadata.get("shop_id")
                or env.metadata.get("provider_id")
                or (env.data.get("shop", {}).get("shop_id") if isinstance(env.data, Mapping) and isinstance(env.data.get("shop"), Mapping) else "")
                or ""
            ).strip()
            if env_sid == shop_id_str:
                _add_dp_review_rows(env.items)

    # 2. Build unified matched_reviews across Dianping + Xiaohongshu
    matched_reviews: list[dict[str, Any]] = []
    score_sums: dict[str, float] = {}
    score_counts: dict[str, int] = {}
    inferred_header_dishes: list[str] = []

    for idx, rev in enumerate(dp_review_rows):
        content = _clean_diner_review_text(rev.get("content") or rev.get("text") or "")
        rev_imgs = FoodAdaptivePack.clean_media_urls(rev.get("images"))
        if not content and not rev_imgs:
            continue
        user_obj = rev.get("user") if isinstance(rev.get("user"), Mapping) else {}
        author = str(user_obj.get("name") or user_obj.get("nickName") or rev.get("author") or "点评食客")
        rev_dishes = [
            d.strip()
            for d in FoodAdaptivePack.string_values(rev.get("recommended_dishes"))
            if 1 < len(d.strip()) <= 18
        ]
        # Detect standalone dish header lines inside multi-paragraph Dianping reviews
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        for l_idx, ln in enumerate(lines[:-1]):
            if _DISH_HEADER_LINE_RE.match(ln) and len(lines[l_idx + 1]) >= 12:
                if ln not in inferred_header_dishes:
                    inferred_header_dishes.append(ln)
                if ln not in rev_dishes:
                    rev_dishes.append(ln)
        if not rev_dishes and content:
            for td in FoodAdaptivePack.extract_dishes_from_text(content):
                if td not in rev_dishes:
                    rev_dishes.append(td)

        sb = rev.get("score_breakdown") if isinstance(rev.get("score_breakdown"), Mapping) else {}
        clean_sb: dict[str, float] = {}
        for sk, sv in sb.items():
            if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                clean_sb[str(sk)] = float(sv)
                score_sums[str(sk)] = score_sums.get(str(sk), 0.0) + float(sv)
                score_counts[str(sk)] = score_counts.get(str(sk), 0) + 1

        matched_reviews.append(
            {
                "reviewId": str(rev.get("review_id") or f"dp_{idx + 1}"),
                "source": "dianping",
                "sourceLabel": "大众点评",
                "author": author,
                "rating": float(rev["rating"]) if isinstance(rev.get("rating"), (int, float)) else None,
                "scoreBreakdown": clean_sb,
                "consumption": str(rev.get("consumption") or ""),
                "content": content,
                "createdAt": str(rev.get("created_at") or ""),
                "url": str(rev.get("review_url") or ""),
                "dishes": rev_dishes,
                "images": rev_imgs[:6],
            }
        )

    # Gather XHS diner comments mentioning this shop (including comments under dedicated single-shop notes).
    # Per source division of labor: XHS only contributes authentic diner comment word-of-mouth;
    # blogger note marketing copy (desc) and blogger cover images are NEVER used as store facts or gallery media.
    seen_xhs_texts: set[str] = set()
    single_shop_note_ids: set[str] = set()
    nested_note_comments: list[tuple[Mapping[str, Any], str]] = []

    for env in adaptation.observations:
        if env.source.casefold() in {"xhs", "xiaohongshu", "xhs_pc"} and env.operation.casefold().startswith("notes."):
            for n_item in env.items:
                if not isinstance(n_item, Mapping):
                    continue
                n_title = str(n_item.get("title") or n_item.get("display_title") or "").strip()
                n_desc_raw = str(n_item.get("desc") or n_item.get("summary") or "").strip()
                blob = f"{n_title} {n_desc_raw}".strip()
                raw_nested_comms = n_item.get("comments")
                has_nested_comms = isinstance(raw_nested_comms, (list, tuple)) and len(raw_nested_comms) > 0
                if has_nested_comms:
                    for nc in raw_nested_comms:
                        if isinstance(nc, Mapping):
                            nested_note_comments.append((nc, n_title))
                if not any(tok in blob for tok in shop_match_tokens):
                    continue
                nid = str(n_item.get("note_id") or n_item.get("id") or "").strip()
                note_shops = FoodAdaptivePack.extract_shops_from_text(n_title) or FoodAdaptivePack.extract_shops_from_text(blob)
                if len(note_shops) == 1 and nid and has_nested_comms:
                    single_shop_note_ids.add(nid)

    combined_xhs_comments: list[tuple[Mapping[str, Any], str]] = [
        *((c, str(c.get("note_title") or "")) for c in adaptation.comments if isinstance(c, Mapping)),
        *nested_note_comments,
    ]

    for idx, (comm, fallback_note_title) in enumerate(combined_xhs_comments):
        raw_txt = str(comm.get("content") or comm.get("text") or comm.get("comment") or "")
        clean_txt = _clean_diner_review_text(raw_txt)
        if not clean_txt or clean_txt in seen_xhs_texts:
            continue
        comm_nid = str(comm.get("note_id") or comm.get("noteId") or "").strip()
        explicit_shops = FoodAdaptivePack.string_values(comm.get("mentioned_shops"))
        matches_shop = (
            any(tok in explicit_shops or tok in clean_txt for tok in shop_match_tokens)
            or (bool(comm_nid) and comm_nid in single_shop_note_ids and len(clean_txt) >= 6)
        )
        if not matches_shop:
            continue
        seen_xhs_texts.add(clean_txt)
        author_raw = comm.get("author") or comm.get("user_info") or comm.get("user") or {}
        if isinstance(author_raw, Mapping):
            author_name = str(
                author_raw.get("nickname")
                or author_raw.get("name")
                or author_raw.get("user_name")
                or "小红书食客"
            )
        else:
            author_name = str(author_raw or "小红书食客")
        c_dishes = list(FoodAdaptivePack.string_values(comm.get("mentioned_dishes")))
        if not c_dishes:
            c_dishes = list(FoodAdaptivePack.extract_dishes_from_text(clean_txt))
        matched_reviews.append(
            {
                "reviewId": str(comm.get("comment_id") or comm.get("id") or f"xhs_{idx + 1}"),
                "source": "xhs",
                "sourceLabel": "小红书评论",
                "author": author_name,
                "likes": _int_value(comm.get("likes"), comm.get("like_count")) or 0,
                "content": clean_txt,
                "createdAt": str(comm.get("create_time") or comm.get("created_at") or ""),
                "noteTitle": str(comm.get("note_title") or fallback_note_title or ""),
                "dishes": c_dishes,
                "images": [],
            }
        )

    # Fallback to claims_texts if XHS comments were pre-projected into claims only
    for idx, c_txt in enumerate(claims_texts):
        clean_txt = _clean_diner_review_text(c_txt)
        if clean_txt and clean_txt not in seen_xhs_texts:
            seen_xhs_texts.add(clean_txt)
            matched_reviews.append(
                {
                    "reviewId": f"claim_{idx + 1}",
                    "source": "xhs",
                    "sourceLabel": "小红书",
                    "author": "探店食客",
                    "likes": 0,
                    "content": clean_txt,
                    "createdAt": "",
                    "dishes": list(FoodAdaptivePack.extract_dishes_from_text(clean_txt)),
                    "images": [],
                }
            )

    # 3. Canonicalize candidate dishes and cross-link every dish with matching reviews + real food photos
    raw_dish_pool: list[str] = []
    for d in (*base_dishes, *(d for r in matched_reviews for d in r.get("dishes", [])), *inferred_header_dishes):
        ds = str(d or "").strip()
        if 1 < len(ds) <= 18 and ds not in raw_dish_pool:
            raw_dish_pool.append(ds)

    canonical_dishes: list[str] = []
    dish_aliases: dict[str, list[str]] = {}
    brand_prefix = core_brand[:4] if len(core_brand) >= 2 else ""

    for d in raw_dish_pool:
        merged_into: str | None = None
        for existing in canonical_dishes:
            if d == existing:
                merged_into = existing
                break
            if len(d) >= 2 and len(existing) >= 2 and (d in existing or existing in d):
                # Keep the concise canonical name unless existing is overly generic (<=2 chars)
                merged_into = existing
                break
        if merged_into:
            if d not in dish_aliases[merged_into]:
                dish_aliases[merged_into].append(d)
        else:
            canonical_dishes.append(d)
            aliases = [d]
            brand_candidates = [
                b
                for b in dict.fromkeys(
                    [
                        str(raw_shop_name).strip(),
                        core_brand,
                        core_brand[:4] if len(core_brand) >= 4 else "",
                        core_brand[:3] if len(core_brand) >= 3 else "",
                        core_brand[:2] if len(core_brand) >= 2 else "",
                    ]
                )
                if len(b) >= 2
            ]
            for bp in brand_candidates:
                if d.startswith(bp) and len(d) - len(bp) >= 2:
                    stripped = d[len(bp) :].strip()
                    if stripped not in aliases:
                        aliases.append(stripped)
            for cur_alias in list(aliases):
                for prefix in ("每日现熬", "招牌", "秘制", "特色", "现拌", "农家", "手工", "传统"):
                    if cur_alias.startswith(prefix) and len(cur_alias) - len(prefix) >= 2:
                        sub = cur_alias[len(prefix) :].strip()
                        if sub not in aliases:
                            aliases.append(sub)
            dish_aliases[d] = aliases

    used_dish_photos: set[str] = set()
    dish_details: list[dict[str, Any]] = []
    must_try_items: list[MustTryItem] = []

    for dish_name in canonical_dishes[:8]:
        aliases = dish_aliases.get(dish_name, [dish_name])
        linked_for_dish: list[dict[str, Any]] = []
        candidate_photos: list[str] = []

        for rev in matched_reviews:
            rev_d_list: list[str] = list(rev.get("dishes") or [])
            rev_content = str(rev.get("content") or "")
            explicit_hit = any(a in rev_d_list or any(a in rd for rd in rev_d_list) for a in aliases)
            text_hit = any(len(a) >= 2 and a in rev_content for a in aliases)
            if not (explicit_hit or text_hit):
                continue
            if dish_name not in rev_d_list:
                rev_d_list.append(dish_name)
                rev["dishes"] = rev_d_list
            snippet = _extract_dish_snippet(rev_content, aliases)
            rev_imgs = list(rev.get("images") or [])
            if rev_imgs:
                if explicit_hit and len(rev_d_list) == 1:
                    candidate_photos = [*rev_imgs, *candidate_photos]
                else:
                    candidate_photos.extend(rev_imgs)
            linked_for_dish.append(
                {
                    "reviewId": rev["reviewId"],
                    "source": rev["source"],
                    "sourceLabel": rev["sourceLabel"],
                    "author": rev["author"],
                    "rating": rev.get("rating"),
                    "likes": rev.get("likes"),
                    "snippet": snippet,
                    "content": rev_content,
                    "images": rev_imgs[:3],
                    "createdAt": rev.get("createdAt") or "",
                }
            )

        chosen_photo = ""
        for p_url in candidate_photos:
            p_key = FoodAdaptivePack.media_url_dedup_key(p_url)
            if p_key not in used_dish_photos:
                chosen_photo = p_url
                used_dish_photos.add(p_key)
                break
        if not chosen_photo and candidate_photos:
            chosen_photo = candidate_photos[0]

        has_dp_source = bool(provider_id or dp_review_rows)
        summary_quote = (
            linked_for_dish[0]["snippet"]
            if linked_for_dish and linked_for_dish[0].get("snippet")
            else (
                "大众点评食客高频推荐招牌菜"
                if (dish_name in base_dishes and has_dp_source)
                else "小红书食客评论提及菜品"
            )
        )
        dish_details.append(
            {
                "name": dish_name,
                "imageUrl": chosen_photo or None,
                "mentionCount": len(linked_for_dish),
                "summaryQuote": summary_quote,
                "sources": sorted({item["source"] for item in linked_for_dish}),
                "matchedReviews": linked_for_dish[:5],
            }
        )
        must_try_items.append(
            MustTryItem(
                name=dish_name,
                reason=summary_quote,
                img=chosen_photo,
            )
        )

    # Sort dish_details so dishes with real photos & matched reviews appear first while keeping signature dishes prominent
    dish_details.sort(
        key=lambda item: (
            1 if item.get("matchedReviews") else 0,
            1 if item.get("imageUrl") else 0,
            int(item.get("mentionCount") or 0),
        ),
        reverse=True,
    )

    # 4. Build deduplicated photo_gallery + flat images list
    photo_gallery: list[dict[str, Any]] = []
    seen_gallery_urls: set[str] = set()

    def _push_gallery(url: str, *, source: str, label: str, author: str = "", dish_name: str = "") -> None:
        dedup_k = FoodAdaptivePack.media_url_dedup_key(url) if isinstance(url, str) else ""
        if not FoodAdaptivePack.is_valid_shop_media_url(url) or dedup_k in seen_gallery_urls:
            return
        seen_gallery_urls.add(dedup_k)
        photo_gallery.append(
            {
                "url": url,
                "source": source,
                "sourceLabel": "大众点评" if source == "dianping" else "小红书",
                "caption": label,
                "author": author,
                "dishName": dish_name or None,
            }
        )

    cover_candidates = FoodAdaptivePack.clean_media_urls(
        mp.get("image_url"),
        fields.get("image_url"),
        mp.get("images"),
        mp.get("photos"),
        fields.get("images"),
        fields.get("photos"),
    )
    for idx, c_url in enumerate(cover_candidates[:8]):
        _push_gallery(
            c_url,
            source="dianping",
            label="门店封面实拍" if idx == 0 else "门店环境与菜品实拍",
        )

    for rev in matched_reviews:
        if rev.get("source") != "dianping":
            continue
        r_dishes = rev.get("dishes") or []
        first_dish = str(r_dishes[0]) if r_dishes else ""
        for r_img in rev.get("images") or []:
            _push_gallery(
                r_img,
                source="dianping",
                label=first_dish or _truncate(str(rev.get("content") or "大众点评食客实拍"), 28),
                author=str(rev.get("author") or ""),
                dish_name=first_dish,
            )
            if len(photo_gallery) >= 24:
                break

    all_images = [g["url"] for g in photo_gallery]
    existing_sb = mp.get("score_breakdown") if isinstance(mp.get("score_breakdown"), Mapping) else {}
    computed_sb = (
        dict(existing_sb)
        if existing_sb
        else {
            k: round(score_sums[k] / score_counts[k], 1)
            for k in score_sums
            if score_counts.get(k)
        }
    )

    return {
        "cover_image": all_images[0] if all_images else None,
        "images": all_images,
        "photo_gallery": photo_gallery,
        "canonical_dishes": [d["name"] for d in dish_details] or list(canonical_dishes),
        "dish_details": dish_details,
        "must_try": must_try_items,
        "matched_reviews": matched_reviews[:20],
        "score_breakdown": computed_sb,
    }


def _merge_non_empty_profile(base: dict[str, Any], incoming: Mapping[str, Any] | None) -> dict[str, Any]:
    if not incoming:
        return base
    merged = dict(base)
    for k, v in incoming.items():
        if v in (None, "", [], {}, ()):
            continue
        if k in {"images", "recommended_dishes", "dishRecommendations", "tags"} and isinstance(merged.get(k), list) and isinstance(v, (list, tuple)):
            combined = list(merged[k])
            for item in v:
                if item not in combined:
                    combined.append(item)
            merged[k] = combined
        else:
            merged[k] = v
    return merged


_DIANPING_NUMERIC_CITY_MAP: dict[str, str] = {
    "1": "上海",
    "2": "北京",
    "3": "杭州",
    "4": "广州",
    "5": "南京",
    "6": "苏州",
    "7": "深圳",
    "8": "成都",
    "9": "重庆",
    "10": "天津",
    "11": "宁波",
    "12": "扬州",
    "13": "无锡",
    "14": "福州",
    "15": "厦门",
    "16": "武汉",
    "17": "西安",
    "18": "长沙",
    "21": "青岛",
    "101": "温州",
    "102": "嘉兴",
    "103": "湖州",
    "104": "绍兴",
    "105": "金华",
    "108": "台州",
    "344": "长沙",
    "345": "三亚",
    "419": "连云港",
    "873": "湖州",
}

_CRITIC_NON_SHOP_SENTENCE_RE = re.compile(
    r"(?:误抽|不是面馆|不是门店|不是餐厅|不是店铺|非门店|非餐厅|并非门店|并非店铺|指路|路名|道路名|宾馆|酒店)"
)
_QUOTED_PHRASE_RE = re.compile(r"[“\"「『‘']([^”\"」』’'\n]{2,24})[”\"」』’']")


def _clean_target_city_value(raw_city: Any) -> str | None:
    text = str(raw_city or "").strip()
    if not text:
        return None
    if text in _DIANPING_NUMERIC_CITY_MAP:
        return _DIANPING_NUMERIC_CITY_MAP[text]
    if text.isdigit():
        return None
    if text.endswith("市") and len(text) > 2:
        text = text[:-1]
    return text or None


def _recommendation_from_corpus_dict(rdict: Mapping[str, Any]) -> RestaurantRecommendation:
    raw_must = rdict.get("mustTry") or rdict.get("must_try") or ()
    must_items: list[MustTryItem] = []
    if isinstance(raw_must, Sequence) and not isinstance(raw_must, (str, bytes)):
        for m in raw_must:
            if isinstance(m, Mapping) and m.get("name"):
                must_items.append(
                    MustTryItem(
                        name=str(m["name"]),
                        reason=str(m.get("reason") or ""),
                        img=str(m.get("img") or ""),
                    )
                )
            elif isinstance(m, str) and m.strip():
                must_items.append(MustTryItem(name=m.strip()))
    sp = rdict.get("shopProfile") or rdict.get("shop_profile")
    raw_rating = rdict.get("rating")
    valid_rating: float | None = None
    try:
        if raw_rating is not None and float(raw_rating) > 1.0:
            valid_rating = float(raw_rating)
    except (TypeError, ValueError):
        valid_rating = None
    return RestaurantRecommendation(
        name=str(rdict.get("name") or rdict.get("title") or ""),
        location=str(rdict.get("location") or rdict.get("address") or "") or None,
        features=[str(x) for x in (rdict.get("features") or ()) if str(x or "").strip()],
        source_notes=[str(x) for x in (rdict.get("source_notes") or ()) if str(x or "").strip()],
        confidence=float(rdict.get("confidence") or 0.8),
        rating=valid_rating,
        average_price=rdict.get("averagePrice") or rdict.get("cost_per_person") or rdict.get("price"),
        shop_profile=dict(sp) if isinstance(sp, Mapping) else None,
        pros=[str(x) for x in (rdict.get("pros") or ()) if str(x or "").strip()],
        cons=[str(x) for x in (rdict.get("cons") or rdict.get("warnings") or ()) if str(x or "").strip()],
        must_try=must_items,
        tags=[str(x) for x in (rdict.get("tags") or ()) if str(x or "").strip()],
        evidence_refs=[str(x) for x in (rdict.get("evidenceRefs") or rdict.get("evidence_refs") or ()) if str(x or "").strip()],
        evidence_summary=dict(rdict["evidenceSummary"]) if isinstance(rdict.get("evidenceSummary"), Mapping) else {},
        city=_clean_target_city_value(rdict.get("city")),
    )


def _critic_rejected_shop_names(state: InvestigationState) -> frozenset[str]:
    rejected: set[str] = set()
    latest = _latest_critique(state)
    texts: list[str] = []
    for f in getattr(state, "findings", ()) or ():
        texts.append(_finding_text(f))
    if latest is not None:
        texts.append(str(getattr(latest, "reason", "") or ""))
        for f in getattr(latest, "findings", ()) or ():
            texts.append(_finding_text(f))
    if state.termination is not None:
        texts.append(str(getattr(state.termination, "summary", "") or ""))
    if state.stop_reason:
        texts.append(str(state.stop_reason))

    for blob in texts:
        if not blob:
            continue
        for clause in re.split(r"[。；;\n]", blob):
            if not _CRITIC_NON_SHOP_SENTENCE_RE.search(clause):
                continue
            for m in _QUOTED_PHRASE_RE.finditer(clause):
                cand = m.group(1).strip()
                if len(cand) >= 2:
                    rejected.add(cand)
                    rejected.add(_clean_shop_name_for_match(cand))
    return frozenset(x for x in rejected if x)


def _recommendations(
    adaptation: FoodAdaptationResult,
    *,
    intent: UserIntentConstraint | None = None,
    rejected_names: frozenset[str] = frozenset(),
) -> list[RestaurantRecommendation]:
    profiles = {
        str(item.get("entity_id")): item
        for item in adaptation.profiles
        if isinstance(item, Mapping)
    }
    claims_by_entity: dict[str, list[str]] = {}
    for claim in adaptation.claims:
        attributes = claim.attributes
        for name in _string_values(attributes.get("mentioned_shops")):
            entity_id = f"{FoodEntityType.SHOP.value}:{''.join(name.casefold().split())}"
            claims_by_entity.setdefault(entity_id, []).append(claim.text)

    output: list[RestaurantRecommendation] = []
    seen_clean_names: set[str] = set()
    seen_brand_stems: set[str] = set()
    brand_suffix_re = re.compile(
        r'(?:黑牛烤肉料理店|烤肉料理店|牧场烤肉|炭火烤肉|自助烤肉|泥炉烤肉|烤肉店|烤肉|烧肉|烧烤店|烧烤|火锅店|火锅|料理店|家常菜馆|家常菜|菜馆|私房菜|餐厅|饭店)$'
    )

    def _brand_stem(clean_s: str) -> str:
        kernel = extract_brand_kernel(clean_s)
        if len(kernel) >= 2:
            return homophone_skeleton(kernel)
        stem = brand_suffix_re.sub('', clean_s).strip()
        return stem if len(stem) >= 3 else clean_s

    def _entity_pre_sort_key(ent: Mapping[str, Any]) -> tuple[int, int, int, int, int, int]:
        eid = str(ent.get("entity_id") or "")
        nm = FoodAdaptivePack.normalize_extracted_shop_name(str(ent.get("name") or eid))
        mp_pre, me_pre = _match_dianping_profile_or_entity(
            nm,
            eid,
            profiles,
            adaptation.entities,
            provider_id=str(ent.get("provider_id") or "").strip() or None,
            aliases=tuple(_string_values(ent.get("aliases"))),
            dp_unmatched=bool(ent.get("dp_unmatched")),
        )
        geo_tier_pre = 0 if ent.get("is_cross_district") else (
            2 if (intent and intent.target_district and ent.get("resolved_district") == intent.target_district) else 1
        )
        has_dp_pre = 1 if (mp_pre or me_pre) else 0
        is_critic_pre = 1 if str(ent.get("source") or "") in {"model_critic", "llm_semantic"} else 0
        comm_cnt_pre = max(
            len(_string_values(ent.get("raw_comment_refs"))),
            len(claims_by_entity.get(eid, ())),
        )
        ev_cnt_pre = len(_string_values(ent.get("evidence_refs")))
        return (geo_tier_pre, has_dp_pre, is_critic_pre, comm_cnt_pre, ev_cnt_pre, len(nm))

    sorted_candidates = sorted(
        (
            e
            for e in adaptation.entities
            if isinstance(e, Mapping)
            and e.get("entity_type") == FoodEntityType.SHOP.value
            and e.get("candidate")
            and not e.get("rejected")
            and e.get("status") != "rejected"
        ),
        key=_entity_pre_sort_key,
        reverse=True,
    )

    scored_candidates: list[tuple[tuple[int, int, int, int, int, float], bool, RestaurantRecommendation]] = []

    for entity in sorted_candidates:
        entity_id = str(entity.get("entity_id") or "")
        raw_name = str(entity.get("name") or entity_id)
        name = FoodAdaptivePack.normalize_extracted_shop_name(raw_name)
        if not name or name == "unknown" or FoodAdaptivePack.is_invalid_shop_name(name):
            continue

        clean_name = _clean_shop_name_for_match(name)
        if rejected_names and (name in rejected_names or clean_name in rejected_names):
            continue
        stem_key = _brand_stem(clean_name)
        if clean_name in seen_clean_names or stem_key in seen_brand_stems:
            continue

        pinned_pid = str(entity.get("provider_id") or "").strip()
        ent_aliases = tuple(_string_values(entity.get("aliases")))
        matched_profile, matched_entity = _match_dianping_profile_or_entity(
            name,
            entity_id,
            profiles,
            adaptation.entities,
            provider_id=pinned_pid or None,
            aliases=ent_aliases,
            dp_unmatched=bool(entity.get("dp_unmatched")),
        )
        fields = (
            (matched_entity.get("structured_fields") if matched_entity else None)
            or (
                entity.get("structured_fields")
                if not entity.get("dp_unmatched") and isinstance(entity.get("structured_fields"), Mapping)
                else None
            )
            or {}
        )
        if not isinstance(fields, Mapping):
            fields = {}

        category = (matched_profile or {}).get("category") or fields.get("category") or entity.get("inferred_category")
        if intent is not None and not is_cuisine_compatible(intent, str(category or "")):
            continue

        seen_clean_names.add(clean_name)
        seen_brand_stems.add(stem_key)

        rating = (matched_profile or {}).get("rating") or fields.get("rating")
        price = (
            (matched_profile or {}).get("average_price")
            or (matched_profile or {}).get("cost_per_person")
            or fields.get("average_price")
            or fields.get("cost_per_person")
        )
        review_count = (matched_profile or {}).get("review_count") or fields.get("review_count")
        region = (
            (matched_profile or {}).get("region")
            or (matched_profile or {}).get("business_area")
            or fields.get("region")
            or fields.get("business_area")
        )
        opening_hours = (
            (matched_profile or {}).get("opening_hours")
            or (matched_profile or {}).get("business_hours")
            or fields.get("opening_hours")
            or fields.get("business_hours")
        )
        phone = (matched_profile or {}).get("phone") or fields.get("phone")
        shop_url = (matched_profile or {}).get("url") or fields.get("url")
        promotions = (matched_profile or {}).get("promotions") or fields.get("promotions") or []
        raw_location = _first_string(
            (matched_profile or {}).get("address") if matched_profile else None,
            fields.get("address"),
            region,
            (matched_profile or {}).get("location") if matched_profile else None,
            entity.get("address"),
            entity.get("location"),
            *(entity.get("landmark_hints") or ()),
            *(entity.get("district_hints") or ()),
            entity.get("district"),
            entity.get("city"),
        )
        resolved_dist, is_cross_district, cross_district_label = (
            evaluate_cross_district(
                intent,
                raw_location,
                region,
                str(entity.get("resolved_district") or ""),
                *_string_values(entity.get("district_hints")),
                *_string_values(entity.get("landmark_hints")),
            )
            if intent is not None
            else (
                str(entity.get("resolved_district") or ""),
                bool(entity.get("is_cross_district")),
                str(entity.get("cross_district_label") or ""),
            )
        )
        location = (
            f"{cross_district_label}｜{raw_location}"
            if (is_cross_district and cross_district_label and raw_location and cross_district_label not in raw_location)
            else (cross_district_label or raw_location)
        )

        dp_dishes = (
            _string_values((matched_profile or {}).get("recommended_dishes"))
            or _string_values(fields.get("recommended_dishes"))
        )
        dishes = list(dict.fromkeys((*dp_dishes, *_string_values(entity.get("dishes")))))
        provider_id = (
            pinned_pid
            or (matched_profile or {}).get("provider_id")
            or fields.get("shop_id")
        )

        has_dp = bool(matched_profile or fields)
        resolved_name = (
            entity.get("dianping_matched_name")
            or (matched_entity.get("name") if matched_entity else None)
            or ((matched_profile or {}).get("name"))
            or name
        )
        clean_resolved = _clean_shop_name_for_match(str(resolved_name))
        if clean_resolved != clean_name and clean_resolved in seen_clean_names:
            continue
        seen_clean_names.add(clean_resolved)

        alias_clean_set = {clean_name, clean_resolved, *(_clean_shop_name_for_match(a) for a in ent_aliases if a)}
        merged_claim_list: list[str] = list(claims_by_entity.get(entity_id, ()))
        for cand_eid, cand_claims in claims_by_entity.items():
            if cand_eid == entity_id:
                continue
            cand_raw = cand_eid.split(":", 1)[1] if ":" in cand_eid else cand_eid
            cand_norm = FoodAdaptivePack.normalize_extracted_shop_name(cand_raw)
            if _clean_shop_name_for_match(cand_norm) in alias_clean_set:
                merged_claim_list.extend(cand_claims)
        claims = list(dict.fromkeys(merged_claim_list))
        rich_bundle = _build_shop_media_and_dish_evidence(
            raw_shop_name=name,
            resolved_name=str(resolved_name),
            entity_id=entity_id,
            provider_id=provider_id,
            base_dishes=dishes,
            matched_profile=matched_profile,
            fields=fields,
            claims_texts=claims,
            adaptation=adaptation,
        )
        final_dishes = rich_bundle["canonical_dishes"] or list(dishes)
        cover_image = rich_bundle["cover_image"]

        profile_tags = [
            t
            for t in [
                cross_district_label if is_cross_district else None,
                category,
                region,
                f"评分 {rating}分" if rating else None,
                f"人均 ￥{price}" if price else None,
            ]
            if t
        ] or list(final_dishes[:3])

        base_profile: dict[str, Any] = {
            "name": str(resolved_name),
            "entity_id": entity_id,
            "provider_id": provider_id,
            "url": shop_url,
            "address": location,
            "location": location,
            "region": cross_district_label if is_cross_district else region,
            "phone": phone,
            "opening_hours": opening_hours,
            "rating": rating,
            "score": rating,
            "review_count": review_count,
            "average_price": price,
            "cost_per_person": price,
            "category": category,
            "promotions": list(promotions) if isinstance(promotions, (list, tuple)) else [],
            "recommended_dishes": final_dishes,
            "dishRecommendations": final_dishes,
            "dish_details": rich_bundle["dish_details"],
            "matched_reviews": rich_bundle["matched_reviews"],
            "photo_gallery": rich_bundle["photo_gallery"],
            "score_breakdown": rich_bundle["score_breakdown"],
            "tags": profile_tags,
            "image_url": cover_image,
            "images": rich_bundle["images"],
            "source": "dianping" if has_dp else "note_evidence",
            "status": "complete" if (has_dp and (rating or price or rich_bundle["images"])) else "partial",
        }
        hydrated_profile = _merge_non_empty_profile(base_profile, matched_profile)
        hydrated_profile["name"] = str(resolved_name)
        if location:
            hydrated_profile["address"] = location
            hydrated_profile["location"] = location
        if is_cross_district and cross_district_label:
            hydrated_profile["region"] = cross_district_label
            cur_tags = list(hydrated_profile.get("tags") or [])
            if cross_district_label not in cur_tags:
                hydrated_profile["tags"] = [cross_district_label, *cur_tags]
        hydrated_profile["images"] = rich_bundle["images"] or hydrated_profile.get("images") or []
        hydrated_profile["image_url"] = cover_image or hydrated_profile.get("image_url")
        hydrated_profile["dish_details"] = rich_bundle["dish_details"]
        hydrated_profile["matched_reviews"] = rich_bundle["matched_reviews"]
        hydrated_profile["photo_gallery"] = rich_bundle["photo_gallery"]
        hydrated_profile["score_breakdown"] = rich_bundle["score_breakdown"]

        refs = tuple(dict.fromkeys((*_string_values(entity.get("evidence_refs")), *claims_by_entity_refs(adaptation, entity_id))))

        pros: list[str] = []
        for c in claims[:2]:
            clean_c = _clean_diner_review_text(c)
            if clean_c and clean_c not in pros:
                pros.append(clean_c)
        if rating:
            pros.append(f"大众点评评分 {rating} 分" + (f"（{review_count}条评价）" if review_count else ""))
        if price:
            pros.append(f"人均约 ￥{price}")
        if final_dishes:
            pros.append(f"招牌推荐：{'、'.join(list(final_dishes)[:3])}")

        cons_list: list[str] = []
        if is_cross_district and cross_district_label:
            cons_list.append(cross_district_label)

        confidence = 0.88 if has_dp else 0.65
        score_val = float(rating) if rating is not None else (0.8 if has_dp else 0.6)
        is_critic = str(entity.get("source") or "") in {"model_critic", "llm_semantic"}
        comment_count = max(len(claims), len(_string_values(entity.get("raw_comment_refs"))))
        dp_completeness = sum(
            1
            for dim in (rating, price, raw_location, cover_image, opening_hours, dp_dishes)
            if dim
        )
        rating_num = float(rating) if isinstance(rating, (int, float)) else 0.0
        geo_tier = (
            0
            if is_cross_district
            else (
                2
                if (intent and intent.target_district and resolved_dist == intent.target_district)
                else 1
            )
        )
        rec_sort_key = (
            geo_tier,
            1 if has_dp else 0,
            dp_completeness,
            1 if is_critic else 0,
            comment_count,
            rating_num,
        )
        is_strong = bool(has_dp or is_critic or comment_count >= 2)

        scored_candidates.append(
            (
                rec_sort_key,
                is_strong,
                RestaurantRecommendation(
                    name=str(resolved_name),
                    location=location,
                    features=list(final_dishes),
                    source_notes=list(refs),
                    confidence=confidence,
                    score=score_val,
                    rating=float(rating) if rating is not None else None,
                    average_price=price,
                    is_recommended=True,
                    shop_profile=hydrated_profile,
                    pros=pros,
                    cons=cons_list,
                    must_try=rich_bundle["must_try"],
                    evidence_refs=list(refs),
                    evidence_summary={
                        "claimCount": len(claims),
                        "controversyCount": sum(
                            1 for item in adaptation.controversies if str(item.get("entity_id")) == entity_id
                        ),
                        "primarySource": "xhs_comments",
                        "secondarySource": "dianping" if has_dp else None,
                        "resolvedDistrict": resolved_dist or None,
                        "crossDistrictLabel": cross_district_label or None,
                    },
                    source_gaps=[gap.model_dump(mode="json") for gap in adaptation.gaps],
                ),
            )
        )

    scored_candidates.sort(key=lambda item: item[0], reverse=True)
    strong_recs = [item[2] for item in scored_candidates if item[1]]
    if len(strong_recs) >= 4:
        output.extend(strong_recs[:10])
    else:
        output.extend(item[2] for item in scored_candidates[:8])

    # Fallback to Dianping secondary search entities ONLY when XHS comments yielded zero candidate shops
    if not output:
        for entity in adaptation.entities:
            if len(output) >= 8:
                break
            if entity.get("entity_type") != FoodEntityType.SHOP.value:
                continue
            if entity.get("rejected") or entity.get("status") == "rejected":
                continue
            entity_id = str(entity.get("entity_id") or "")
            name = str(entity.get("name") or entity_id)
            if not name or name == "unknown" or FoodAdaptivePack.is_invalid_shop_name(name):
                continue
            clean_name = _clean_shop_name_for_match(name)
            if clean_name in seen_clean_names:
                continue
            seen_clean_names.add(clean_name)

            profile = profiles.get(entity_id)
            fields = entity.get("structured_fields") or {}
            if not isinstance(fields, Mapping):
                fields = {}

            rating = (profile or {}).get("rating") or fields.get("rating")
            price = (
                (profile or {}).get("average_price")
                or (profile or {}).get("cost_per_person")
                or fields.get("average_price")
                or fields.get("cost_per_person")
            )
            review_count = (profile or {}).get("review_count") or fields.get("review_count")
            region = (profile or {}).get("region") or fields.get("region")
            opening_hours = (
                (profile or {}).get("opening_hours")
                or (profile or {}).get("business_hours")
                or fields.get("opening_hours")
                or fields.get("business_hours")
            )
            phone = (profile or {}).get("phone") or fields.get("phone")
            shop_url = (profile or {}).get("url") or fields.get("url")
            promotions = (profile or {}).get("promotions") or fields.get("promotions") or []
            location = _first_string(
                (profile or {}).get("address") if profile else None,
                fields.get("address"),
                region,
                (profile or {}).get("location") if profile else None,
            )
            dishes = _string_values(entity.get("dishes")) or _string_values(fields.get("recommended_dishes"))
            category = fields.get("category") or (profile or {}).get("category")
            provider_id = fields.get("shop_id") or entity.get("provider_id") or (profile or {}).get("provider_id")

            rich_bundle = _build_shop_media_and_dish_evidence(
                raw_shop_name=name,
                resolved_name=name,
                entity_id=entity_id,
                provider_id=provider_id,
                base_dishes=dishes,
                matched_profile=profile,
                fields=fields,
                claims_texts=(),
                adaptation=adaptation,
            )
            final_dishes = rich_bundle["canonical_dishes"] or list(dishes)
            cover_image = rich_bundle["cover_image"]

            pros = []
            if rating:
                pros.append(f"大众点评评分 {rating} 分" + (f"（{review_count}条评价）" if review_count else ""))
            if price:
                pros.append(f"人均约 ￥{price}")
            if final_dishes:
                pros.append(f"招牌推荐：{'、'.join(list(final_dishes)[:3])}")
            if category:
                pros.append(f"类型：{category}")

            base_shop_dict: dict[str, Any] = {
                "name": name,
                "entity_id": entity_id,
                "provider_id": provider_id,
                "url": shop_url,
                "address": location,
                "location": location,
                "region": region,
                "phone": phone,
                "opening_hours": opening_hours,
                "rating": rating,
                "score": rating,
                "review_count": review_count,
                "average_price": price,
                "cost_per_person": price,
                "category": category,
                "promotions": list(promotions) if isinstance(promotions, (list, tuple)) else [],
                "recommended_dishes": final_dishes,
                "dishRecommendations": final_dishes,
                "dish_details": rich_bundle["dish_details"],
                "matched_reviews": rich_bundle["matched_reviews"],
                "photo_gallery": rich_bundle["photo_gallery"],
                "score_breakdown": rich_bundle["score_breakdown"],
                "tags": [t for t in [category, region, f"评分 {rating}分" if rating else None, f"人均 ￥{price}" if price else None] if t] or list(final_dishes[:3]),
                "image_url": cover_image,
                "images": rich_bundle["images"],
                "source": "dianping",
                "status": "complete" if (rating or price or location or rich_bundle["images"]) else "partial",
            }
            shop_profile_dict = _merge_non_empty_profile(base_shop_dict, profile)
            shop_profile_dict["images"] = rich_bundle["images"] or shop_profile_dict.get("images") or []
            shop_profile_dict["image_url"] = cover_image or shop_profile_dict.get("image_url")
            shop_profile_dict["dish_details"] = rich_bundle["dish_details"]
            shop_profile_dict["matched_reviews"] = rich_bundle["matched_reviews"]
            shop_profile_dict["photo_gallery"] = rich_bundle["photo_gallery"]
            shop_profile_dict["score_breakdown"] = rich_bundle["score_breakdown"]

            refs = tuple(dict.fromkeys((*_string_values(entity.get("evidence_refs")), *claims_by_entity_refs(adaptation, entity_id))))
            score_val = float(rating) if rating is not None else 0.75

            output.append(
                RestaurantRecommendation(
                    name=name,
                    location=location,
                    features=list(final_dishes),
                    source_notes=list(refs),
                    confidence=0.75,
                    score=score_val,
                    rating=float(rating) if rating is not None else None,
                    average_price=price,
                    is_recommended=True,
                    shop_profile=shop_profile_dict,
                    pros=pros,
                    must_try=rich_bundle["must_try"],
                    evidence_refs=list(refs),
                    evidence_summary={
                        "claimCount": 0,
                        "controversyCount": 0,
                        "primarySource": "dianping_search",
                        "secondarySource": None,
                    },
                    source_gaps=[gap.model_dump(mode="json") for gap in adaptation.gaps],
                )
            )

    return output


def claims_by_entity_refs(adaptation: FoodAdaptationResult, entity_id: str) -> tuple[str, ...]:
    refs: list[str] = []
    for claim in adaptation.claims:
        if entity_id.split(":", 1)[-1] in _string_values(claim.attributes.get("mentioned_shops")):
            refs.extend(claim.evidence_refs)
    return tuple(dict.fromkeys(refs))


def _notes_from_adaptation(adaptation: FoodAdaptationResult) -> tuple[Any, ...]:
    """Project comment observations into the existing note/evidence contract.

    This is a projection only.  It groups normalized comment rows for the
    transport layer while retaining each row and its provider envelope in the
    adaptive audit payload.  A malformed row is skipped here because the Food
    adapter has already recorded it as a gap; no source payload is discarded.
    """

    grouped: dict[str, dict[str, Any]] = {}
    for envelope in adaptation.observations:
        operation = envelope.operation.casefold()
        if envelope.source.casefold() not in {"xhs", "xiaohongshu", "xhs_pc"}:
            continue
        is_nested_note_observation = operation.startswith("notes.")
        if "comment" not in operation and "review" not in operation and not is_nested_note_observation:
            continue
        items: Iterable[Any] = envelope.items
        if is_nested_note_observation:
            collected_comment_items: list[Mapping[str, Any]] = []
            for view in (envelope.data, envelope.items, envelope.raw_payload):
                if view is not None:
                    collected_comment_items.extend(
                        food_provider_comment_items(view, operation=operation)
                    )
            items = tuple(collected_comment_items) if collected_comment_items else envelope.items
        for item in items:
            if not isinstance(item, Mapping):
                continue
            note_id = _first_string(
                item.get("note_id"),
                item.get("noteId"),
                item.get("document_id"),
                item.get("documentId"),
            ) or f"observation:{envelope.observation_id}"
            comment_id = _first_string(
                item.get("comment_id"),
                item.get("commentId"),
                item.get("id"),
                item.get("external_id"),
            ) or f"comment:{note_id}:{len(grouped.get(note_id, {}).get('comments', {}))}"
            text = _first_string(item.get("text"), item.get("content"), item.get("comment"), item.get("body"), item.get("desc"), item.get("summary"), item.get("title")) or ""
            if not text:
                continue
            bucket = grouped.setdefault(
                note_id,
                {
                    "title": _first_string(item.get("note_title"), item.get("title")) or "",
                    "summary": _first_string(item.get("note_summary"), item.get("summary")) or "",
                    "url": _first_string(item.get("note_url"), item.get("url"), item.get("link")),
                    "expected": _int_value(item.get("comment_count"), item.get("total")),
                    "has_more": envelope.has_more,
                    "cursor": envelope.next_cursor,
                    "comments": {},
                    "raw_payload": envelope.raw_payload,
                    "queries": _string_values(envelope.metadata.get("query")),
                },
            )
            bucket["comments"].setdefault(
                comment_id,
                CommentEvidence(
                    source="xhs",
                    note_id=note_id,
                    comment_id=comment_id,
                    text=text,
                    author=cast(ContractPayload, _json_safe(item.get("author", {}))),
                    likes=max(0, _int_value(item.get("likes"), item.get("like_count")) or 0),
                    replies=max(0, _int_value(item.get("replies"), item.get("reply_count")) or 0),
                    raw_payload=_json_safe(item),
                    provenance={
                        "observation_id": envelope.observation_id,
                        "provider_payload_refs": list(envelope.payload_refs),
                    },
                ),
            )
    notes: list[XhsNoteLead] = []
    for note_id in sorted(grouped):
        bucket = grouped[note_id]
        comments = tuple(bucket["comments"].values())
        expected = bucket["expected"]
        collected = len(comments)
        notes.append(
            XhsNoteLead(
                note_id=note_id,
                title=bucket["title"],
                summary=bucket["summary"],
                url=bucket["url"],
                comment_count=max(expected or 0, collected),
                comment_expected_count=expected,
                comment_collected_count=collected,
                comment_has_more=bool(bucket["has_more"]),
                comment_cursor=bucket["cursor"],
                comment_pages=1,
                comment_completeness="partial" if bucket["has_more"] else "complete",
                comments=comments,
                queries=tuple(bucket["queries"]),
                outcome=ResearchOutcome.PARTIAL if bucket["has_more"] else ResearchOutcome.COMPLETE,
                raw_payload=bucket["raw_payload"],
            )
        )
    return tuple(notes)


def _int_value(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    return None


def _outcome(state: InvestigationState, adaptation: FoodAdaptationResult) -> ResearchOutcome:
    if state.outcome is ResearchOutcome.FAILED and not adaptation.entities:
        return ResearchOutcome.FAILED
    if state.outcome is ResearchOutcome.EMPTY and not adaptation.entities:
        return ResearchOutcome.EMPTY
    if state.gaps or adaptation.gaps:
        return ResearchOutcome.PARTIAL
    return ResearchOutcome.COMPLETE


_INTERNAL_STOP_KEYWORDS = {
    "investigation terminated",
    "critic model failed",
    "planner model failed",
    "critic requested stop",
    "planner requested stop",
    "tokens budget exhausted",
    "rounds budget exhausted",
    "budget exhausted",
    "budget_exhausted",
    "deadline exceeded",
    "deadline_exceeded",
    "round limit reached",
    "max rounds reached",
    "no progress",
    "no_progress",
    "evidence sufficient",
    "evidence_sufficient",
    "cancelled",
    "failed",
}


def _is_internal_diagnostic(text: str) -> bool:
    if not text:
        return True
    trimmed = text.strip()
    if trimmed.startswith(("{", "[", "<", "```")):
        return True
    lowered = trimmed.casefold()
    if lowered in _INTERNAL_STOP_KEYWORDS:
        return True
    indicators = (
        "tokens budget",
        "budget exhausted",
        "rounds budget",
        "mcp_tool_error",
        "mcp_",
        "traceback",
        "connectionerror",
        "timeouterror",
        "query.city_id",
        "city_id=",
        "http://",
        "https://",
        "mentioned_shops",
        "mentioned_dishes",
        "candidate_entity",
        "candidate_profile_missing",
        "food_projection",
        "comment_collected",
        "evidence_ref",
        "secondary-source",
        "verification failed",
        "risk patterns",
        "schemaversion",
        "notes.search",
        "places.search",
        "comments.search",
        "reviews.search",
        "sentiment 均",
        "entity_id",
        '"claims"',
        '"source"',
        '"evidence_refs"',
        '"raw_payload"',
        "dianpingchallengerequired",
        "spiderindefence",
        "spider in defence",
        "places.detail",
        "canonical",
        "controvers",
        "shop_id",
        "消解流程",
        "跨源去重",
        "依赖失败",
        "候选扩展",
        "争议计数",
        "合并分析",
        "observation:",
        "food-adaptive:",
        "失败根因",
        "授权拦截",
        "账号级",
        "账号授权",
        "探针验证",
        "探针",
        "消耗预算",
        "预算",
        "不追加验证",
        "同能力调用",
        "同类账号",
        "人工交互验证",
        "人工验证",
        "小红书侧",
        "大众点评侧",
        "风险被拒",
        "更换关键词",
        "无需追加",
        "本轮不",
        "本轮不能",
        "调用中",
        "错误信息",
        "只做到",
        "不能直接说给用户",
        "还不能直接",
        "候选店铺清单",
        "存在明显误抽",
        "明显误抽",
        "误抽",
        "不是面馆",
        "不是门店",
        "非门店实体",
        "核验缺口",
        "证据尚未闭合",
        "仍处于候选",
        "仅完成初筛",
        "实体抽取存在明显噪声",
        "存在明显噪声",
        "抽取噪声",
    )
    return any(ind in lowered for ind in indicators)


def _final_synthesis(
    state: InvestigationState,
    adaptation: FoodAdaptationResult,
    outcome: ResearchOutcome,
    recommendations: Sequence[RestaurantRecommendation],
) -> tuple[str, dict[str, Any]]:
    """Build a user-safe conclusion from the immutable adaptive audit.

    The Food DTO keeps its existing shape, so the detailed audit is exposed in
    ``research_metadata`` and the human summary remains concise.  Terminal
    critic/termination text is preferred over counts; counts are the
    deterministic fallback when a model omits a usable conclusion.
    """

    final_critique = _latest_critique(state)
    termination = state.termination
    finding_values = _synthesis_findings(state, final_critique)
    finding_records = tuple(
        _finding_record(index, value) for index, value in enumerate(finding_values)
    )
    evidence_refs = _synthesis_evidence_refs(
        state,
        adaptation,
        termination=termination,
        critique=final_critique,
        findings=finding_values,
    )
    conclusion = _synthesis_conclusion(state, termination, final_critique)

    if not recommendations:
        if conclusion and not _is_internal_diagnostic(conclusion):
            parts = [f"未识别到符合条件的候选店铺。{conclusion}"]
        else:
            parts = ["未识别到有充分评论证据支持的候选店铺，建议尝试更换具体商圈或放宽美食类型关键词重试。"]
        user_findings = [
            _truncate(str(record["text"]), 140)
            for record in finding_records
            if record["text"] and not _is_internal_diagnostic(str(record["text"]))
        ]
        if user_findings:
            parts.append(f"关键线索：{'；'.join(user_findings[:3])}")
    else:
        base = _recommendation_summary(adaptation, outcome, recommendations)
        parts = [base]
        contradicting = ("不能给出", "无法给出", "未能识别", "不建议推荐", "0 家", "完全缺失", "无店铺", "0家")
        if (
            conclusion
            and not _is_internal_diagnostic(conclusion)
            and not any(neg in conclusion for neg in contradicting)
        ):
            parts.append(f"终局结论：{_truncate(conclusion, 180)}")
        finding_texts = tuple(
            _truncate(str(record["text"]), 140)
            for record in finding_records
            if record["text"]
            and not _is_internal_diagnostic(str(record["text"]))
            and not any(neg in str(record["text"]) for neg in contradicting)
        )
        if finding_texts:
            parts.append(f"关键发现：{'；'.join(finding_texts[:3])}")
        if evidence_refs:
            parts.append(f"依据证据：{len(evidence_refs)} 条")

    synthesis = {
        "schemaVersion": "evidence-synthesis/v1",
        "conclusion": conclusion,
        "terminationReason": (
            termination.reason.value if termination is not None else None
        ),
        "terminationSummary": termination.summary if termination is not None else None,
        "critiqueDecision": _enum_value(
            getattr(state.critique, "decision", None)
        ),
        "critiqueConclusion": (
            getattr(final_critique, "reason", None)
            if final_critique is not None
            else None
        ),
        "findings": [_json_safe(value) for value in finding_values],
        "findingRecords": list(finding_records),
        "evidenceRefs": list(evidence_refs),
        "stateRevision": state.revision,
        "roundCount": len(state.rounds),
    }
    return "；".join(parts), synthesis


def _recommendation_summary(
    adaptation: FoodAdaptationResult,
    outcome: ResearchOutcome,
    recommendations: Sequence[RestaurantRecommendation],
) -> str:
    if not recommendations:
        return "未识别到有评论证据支持的候选店铺"
    controversy_count = len(adaptation.unresolved_controversies)
    profile_count = len(adaptation.profiles)
    suffix = f"，保留 {controversy_count} 个待核实争议" if controversy_count else ""
    return (
        f"已从评论证据识别 {len(recommendations)} 家候选店铺，"
        f"补充 {profile_count} 份结构化店铺资料{suffix}（{outcome.value}）"
    )


def _latest_critique(state: InvestigationState) -> Any | None:
    for round_record in reversed(state.rounds):
        critique = getattr(round_record, "critique", None)
        if critique is not None:
            return critique
    return None


def _synthesis_findings(state: InvestigationState, critique: Any | None) -> tuple[Any, ...]:
    values = tuple(state.findings)
    if not values and critique is not None:
        values = tuple(getattr(critique, "findings", ()) or ())
    # State already contains the terminal critic's findings.  The fallback
    # keeps direct/legacy callers useful when a round audit is unavailable.
    unique: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = _stable_synthesis_json(value)
        if key in seen:
            continue
        seen.add(key)
        unique.append(value)
    return tuple(unique)


def _synthesis_conclusion(
    state: InvestigationState,
    termination: Any | None,
    critique: Any | None,
) -> str:
    candidates = (
        getattr(termination, "summary", None),
        getattr(critique, "reason", None),
        state.stop_reason,
    )
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text and not _is_internal_diagnostic(text):
            return text
    return ""


def _synthesis_evidence_refs(
    state: InvestigationState,
    adaptation: FoodAdaptationResult,
    *,
    termination: Any | None,
    critique: Any | None,
    findings: Sequence[Any],
) -> tuple[str, ...]:
    refs: set[str] = {
        str(ref)
        for ref in (
            *state.evidence_refs,
            *adaptation.evidence_refs,
            *(getattr(termination, "evidence_refs", ()) or ()),
            *(getattr(critique, "evidence_refs", ()) or ()),
        )
        if str(ref)
    }
    for finding in findings:
        refs.update(_finding_refs(finding))
    return tuple(sorted(refs))


def _finding_record(index: int, finding: Any) -> dict[str, Any]:
    return {
        "index": index,
        "text": _finding_text(finding),
        "evidenceRefs": list(_finding_refs(finding)),
        "raw": _json_safe(finding),
    }


def _finding_text(finding: Any) -> str:
    if isinstance(finding, str):
        return finding.strip()
    if isinstance(finding, Mapping):
        for key in ("statement", "finding", "claim", "text", "summary", "message"):
            value = finding.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        values = [
            f"{key}={value}"
            for key, value in finding.items()
            if str(key) not in {"evidence_refs", "evidence_ref", "refs", "raw_payload"}
            and value not in (None, "", (), [], {})
        ]
        if values:
            return ", ".join(values)
    if finding is None:
        return ""
    return _stable_synthesis_json(finding)


def _finding_refs(finding: Any) -> tuple[str, ...]:
    if not isinstance(finding, Mapping):
        return ()
    values: list[str] = []
    for key in ("evidence_refs", "evidence_ref", "refs", "references"):
        candidate = finding.get(key)
        if isinstance(candidate, str):
            values.append(candidate)
        elif isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes, bytearray)):
            values.extend(str(item) for item in candidate if str(item))
    return tuple(sorted({value for value in values if value}))


def _stable_synthesis_json(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False, sort_keys=True, default=str)


def _truncate(value: str, limit: int) -> str:
    text = str(value).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value) if value is not None else None


def _telemetry_outcome(outcome: ResearchOutcome) -> TelemetryObservationOutcome:
    """Map the research result vocabulary to the bounded telemetry vocabulary."""

    if outcome is ResearchOutcome.COMPLETE:
        return TelemetryObservationOutcome.OK
    if outcome is ResearchOutcome.PARTIAL:
        return TelemetryObservationOutcome.PARTIAL
    if outcome is ResearchOutcome.FAILED:
        return TelemetryObservationOutcome.ERROR
    return TelemetryObservationOutcome.PARTIAL


def _summary(
    adaptation: FoodAdaptationResult,
    outcome: ResearchOutcome,
    recommendations: Sequence[RestaurantRecommendation],
) -> str:
    """Compatibility spelling for the pre-synthesis count summary."""

    return _recommendation_summary(adaptation, outcome, recommendations)


def _intent_from_context(context: ConversationContext) -> FoodSearchIntent | None:
    if isinstance(context.last_intent, Mapping):
        return FoodSearchIntent.from_dict(dict(context.last_intent))
    return None


def _json_safe(value: Any) -> Any:
    try:
        return _JSON_VALUE.validate_python(value)
    except Exception:
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_json_safe(item) for item in value]
        if isinstance(value, (datetime,)):
            return value.astimezone(UTC).isoformat()
        if hasattr(value, "model_dump"):
            return _json_safe(value.model_dump(mode="python"))
        return repr(value)


def _strip_pagination_more_signals(value: Any) -> Any:
    """Keep normalized rows while moving an unresumable page signal to metadata."""

    if isinstance(value, Mapping):
        return {
            str(key): _strip_pagination_more_signals(item)
            for key, item in value.items()
            if str(key)
            not in {
                "has_more",
                "hasMore",
                "has_next",
                "hasNext",
                "more",
                "is_end",
                "isEnd",
                "complete",
                "is_complete",
                "isComplete",
                "completeness",
                "continuation",
                "pagination",
                "page_info",
                "pageInfo",
            }
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_strip_pagination_more_signals(item) for item in value]
    return _json_safe(value)


def _string_values(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(dict.fromkeys(str(item) for item in value if str(item)))
    return ()


def _first_string(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


async def _notify(sink: ProgressSink | None, kind: str, **payload: Any) -> None:
    if sink is None:
        return
    value = sink({"kind": kind, **payload})
    if inspect.isawaitable(value):
        await value


def _merge_gaps(gaps: Sequence[ResearchGap]) -> tuple[ResearchGap, ...]:
    output: dict[tuple[str, str, str], ResearchGap] = {}
    for gap in gaps:
        output.setdefault((gap.source, gap.operation, gap.code), gap)
    return tuple(output[key] for key in sorted(output))


__all__ = [
    "AdaptiveFoodResearchWorkflow",
    "AdaptiveWorkflowExecution",
    "FoodToolSource",
    "ManagedMcpToolPort",
    "WorkflowExecution",
]
