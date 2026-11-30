"""Food semantics for the shared, observation-driven research loop.

This module is deliberately an adapter, rather than another workflow.  It
describes the Food ontology and turns provider-neutral observations into the
standard claim/entity/gap projection consumed by a shared investigation
runtime.  Follow-up work is emitted from the current projection; there is no
fixed phase graph here.

The current runtime calls its provider envelope ``SourceEnvelope``.  The
adapter owns the small ``ObservationEnvelope`` compatibility model so it can
also be used by a newer generic loop without making that loop import Food or
provider classes.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, cast, runtime_checkable

from food_agent.contracts import (
    ContractPayload,
    InsightClaim,
    ResearchGap,
    SourceEnvelope,
)
from food_agent.contracts.adaptive_investigation import (
    AliasChoices,
    ConfigDict,
    Field,
    ObservationCompleteness,
    ObservationOutcome,
    PlanAction,
    PlanActionKind,
    model_validator,
)
from food_agent.contracts.adaptive_investigation import (
    ObservationEnvelope as AdaptiveObservationEnvelope,
)
from food_agent.contracts.base import JsonValue

OBSERVATION_ENVELOPE_SCHEMA_VERSION = "adaptive-observation/v1"
FOOD_ADAPTATION_SCHEMA_VERSION = "food-adaptation/v1"
CAPABILITY_ACTION_SCHEMA_VERSION = "capability-action/v1"

# These are the public fields exposed by the current account-service MCP
# descriptors.  Domain context belongs on ``CapabilityAction.metadata``;
# putting it in ``arguments`` makes a valid semantic action fail strict MCP
# input validation before it reaches the provider.
_XHS_SEARCH_ARGUMENTS = frozenset(
    {"query", "count", "sort_type", "include_details", "include_comments", "max_comments"}
)
_XHS_COMMENTS_ARGUMENTS = frozenset(
    {"note_id", "max_comments", "include_replies"}
)
_DIANPING_SEARCH_ARGUMENTS = frozenset(
    {
        "keyword",
        "keywords",
        "query",
        "city",
        "city_id",
        "channel_id",
        "category_id",
        "category_ids",
        "region_id",
        "region_ids",
        "sort",
        "min_price",
        "max_price",
        "extra_filters",
        "url_suffix",
        "page",
    }
)
_DIANPING_DETAIL_ARGUMENTS = frozenset({"shop_id", "detail_url", "timeout_seconds"})
_DIANPING_REVIEWS_ARGUMENTS = frozenset(
    {
        "shop_id",
        "offset",
        "page",
        "sort",
        "review_filter",
        "filter_type",
        "tag_name",
        "max_pages",
        "limit",
        "hydrate_details",
        "timeout_seconds",
    }
)


_MCP_WRAPPER_KEYS = ("structuredContent", "structured_content", "content")
_PROVIDER_CONTAINER_KEYS = (
    "data",
    "detail",
    "comments",
    "reviews",
    "notes",
    "search_items",
    "items",
    "records",
    "results",
    "shop",
    "pagination",
    "page_info",
    "pageInfo",
    "paging",
    "completeness",
    "continuation",
    "protocol",
    "meta",
    "response",
    "result",
    "payload",
    "body",
)


def _unwrap_mcp_payload(value: Any, *, _depth: int = 0) -> Any:
    """Return the provider JSON from common MCP result wrappers.

    Account services expose ``content`` as a list of typed MCP blocks.  Some
    callers hand this adapter the JSON-RPC ``result``/``structuredContent``
    wrapper instead, so the unwrap is intentionally recursive and bounded.
    The caller retains the original value as ``raw_payload``.
    """

    if _depth > 8:
        return value
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.startswith(("{", "[")):
            try:
                return _unwrap_mcp_payload(json.loads(candidate), _depth=_depth + 1)
            except json.JSONDecodeError:
                return value
        return value
    if isinstance(value, Mapping):
        # A raw MCP content block may be passed without its surrounding list.
        if value.get("type") == "json" and "json" in value:
            return _unwrap_mcp_payload(value["json"], _depth=_depth + 1)
        if value.get("type") == "text" and "text" in value:
            return _unwrap_mcp_payload(value["text"], _depth=_depth + 1)

        for key in ("structuredContent", "structured_content"):
            if key in value and value[key] is not None:
                return _unwrap_mcp_payload(value[key], _depth=_depth + 1)

        result = value.get("result")
        if isinstance(result, Mapping) and any(
            key in result for key in _MCP_WRAPPER_KEYS
        ):
            return _unwrap_mcp_payload(result, _depth=_depth + 1)

        content = value.get("content")
        if isinstance(content, (list, tuple)):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "json" and "json" in block:
                    return _unwrap_mcp_payload(block["json"], _depth=_depth + 1)
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "text" and "text" in block:
                    parsed = _unwrap_mcp_payload(block["text"], _depth=_depth + 1)
                    if parsed is not block["text"]:
                        return parsed
            if len(content) == 1 and isinstance(content[0], Mapping):
                return _unwrap_mcp_payload(content[0], _depth=_depth + 1)
    if isinstance(value, (list, tuple)) and len(value) == 1 and isinstance(value[0], Mapping):
        block = value[0]
        if block.get("type") in {"json", "text"}:
            return _unwrap_mcp_payload(block, _depth=_depth + 1)
    return value


def _values_at_path(value: Any, path: Sequence[str]) -> tuple[Any, ...]:
    """Read a path through mappings while treating lists as implicit wildcards."""

    if not path:
        return (value,)
    if isinstance(value, (list, tuple)):
        values: list[Any] = []
        for item in value:
            values.extend(_values_at_path(item, path))
        return tuple(values)
    if not isinstance(value, Mapping) or path[0] not in value:
        return ()
    return _values_at_path(value[path[0]], path[1:])


def _rows_at_paths(
    value: Any,
    paths: Sequence[Sequence[str]],
    *,
    allow_mapping: bool = False,
) -> tuple[bool, tuple[Any, ...]]:
    """Return the first explicitly present provider collection.

    The boolean distinguishes an explicit empty page from an unknown shape;
    this matters for completeness and prevents a failed empty comments page
    from falling through to an unrelated detail item.
    """

    for path in paths:
        empty_collection = False
        rows: list[Any] = []
        for candidate in _values_at_path(value, tuple(path)):
            if isinstance(candidate, (list, tuple)):
                if candidate:
                    rows.extend(candidate)
                else:
                    empty_collection = True
            elif allow_mapping and isinstance(candidate, Mapping):
                rows.append(candidate)
        if rows:
            return True, tuple(rows)
        if empty_collection:
            return True, ()
    return False, ()


def _comment_row_shape(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    has_text = any(key in value for key in ("content", "text", "comment", "body"))
    has_identity = any(
        value.get(key) not in (None, "")
        for key in ("id", "comment_id", "commentId", "review_id", "reviewId")
    )
    return has_text and has_identity


def _looks_like_provider_payload(value: Any, *, operation: str | None = None) -> bool:
    if not isinstance(value, Mapping):
        return False
    # Keep this iterative so a partially imported/reloaded module cannot hit a
    # recursive global lookup while an MCP payload is being normalized.
    pending: list[Mapping[str, Any]] = [value]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        if any(key in current for key in ("content", "structuredContent", "structured_content")):
            return True
        if any(
            key in current
            for key in (
                "search_items",
                "detail",
                "comments",
                "reviews",
                "shop",
                "pagination",
                "completeness",
                "raw_response",
                "raw_responses",
            )
        ):
            return True
        if "items" in current and str(operation or "").casefold() in {
            "notes.search",
            "notes.detail",
            "comments.search",
            "places.search",
            "places.detail",
            "reviews.search",
        }:
            return True
        for key in ("data", "detail", "result", "payload", "body", "response"):
            nested = current.get(key)
            if isinstance(nested, Mapping):
                pending.append(nested)
    return False


def _json_compatible(value: Any) -> Any:
    """Convert tuple/set containers and datetimes to standard JSON types."""

    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_compatible(item) for item in value]
    return value


def _provider_item_paths(operation: str | None) -> tuple[tuple[str, ...], ...]:
    op = str(operation or "").casefold()
    if op.startswith("comments."):
        return (
            ("comments", "items"),
            ("comments", "comments"),
            ("comments",),
            ("detail", "comments", "items"),
            ("detail", "data", "comments", "items"),
            ("notes", "comments", "items"),
            ("notes", "comments"),
            ("items",),
            ("data", "items"),
        )
    if op == "notes.detail":
        return (
            ("detail", "data", "items"),
            ("detail", "items"),
            ("items",),
            ("notes",),
            ("search_items",),
            ("data", "items"),
        )
    if op == "notes.search":
        return (
            ("search_items",),
            ("notes",),
            ("items",),
            ("data", "items"),
            ("detail", "data", "items"),
        )
    if op == "places.detail":
        return (
            ("shop",),
            ("data", "shop"),
            ("detail", "shop"),
            ("items",),
            ("data", "items"),
        )
    if op == "places.search":
        return (
            ("items",),
            ("results",),
            ("shops",),
            ("pois",),
            ("data", "items"),
        )
    if op == "reviews.search":
        return (
            ("reviews", "items"),
            ("reviews",),
            ("items",),
            ("data", "reviews", "items"),
            ("data", "items"),
        )
    return (
        ("items",),
        ("search_items",),
        ("comments", "items"),
        ("reviews", "items"),
        ("comments",),
        ("reviews",),
        ("shop",),
        ("notes",),
        ("records",),
        ("results",),
        ("data", "items"),
        ("data",),
    )


def provider_items(value: Any, *, operation: str | None = None) -> tuple[Any, ...]:
    """Project provider rows from MCP/XHS/Dianping response shapes.

    This is deliberately a small shape adapter.  It does not mutate rows or
    strip provider fields; ``raw_payload`` remains the complete response.
    """

    payload = _unwrap_mcp_payload(value)
    if isinstance(payload, (list, tuple)):
        return tuple(payload)
    if not isinstance(payload, Mapping):
        return ()

    op = str(operation or "").casefold()
    paths = _provider_item_paths(op)
    allow_mapping = op in {"places.detail", ""}

    found, rows = _rows_at_paths(payload, paths, allow_mapping=allow_mapping)
    if found:
        return rows
    if _comment_row_shape(payload):
        return (payload,)
    return ()


def provider_comment_items(value: Any, *, operation: str | None = None) -> tuple[Mapping[str, Any], ...]:
    """Collect comments nested inside XHS note search/detail responses."""

    if not str(operation or "").casefold().startswith("notes."):
        return ()
    payload = _unwrap_mcp_payload(value)
    paths = (
        ("comments", "items"),
        ("comments", "comments"),
        ("comments",),
        ("items", "comments", "items"),
        ("items", "comments", "comments"),
        ("items", "comments"),
        ("data", "items", "comments", "items"),
        ("data", "items", "comments"),
        ("notes", "comments", "items"),
        ("notes", "comments", "comments"),
        ("notes", "comments"),
        ("notes", "detail", "comments", "items"),
        ("notes", "detail", "comments"),
        ("notes", "detail", "data", "comments", "items"),
        ("search_items", "comments", "items"),
        ("search_items", "comments", "comments"),
        ("search_items", "comments"),
        ("search_items", "detail", "comments", "items"),
        ("search_items", "detail", "comments"),
        ("detail", "comments", "items"),
        ("detail", "comments", "comments"),
        ("detail", "comments"),
        ("detail", "data", "items", "comments", "items"),
        ("detail", "data", "items", "comments"),
    )
    rows: list[Mapping[str, Any]] = []
    for path in paths:
        found, candidates = _rows_at_paths(payload, (path,))
        if found:
            for candidate in candidates:
                if isinstance(candidate, Mapping):
                    rows.append(candidate)
                    for reply_key in ("replies_detail", "sub_comments", "subComments", "reply_list"):
                        nested_replies = candidate.get(reply_key)
                        if isinstance(nested_replies, (list, tuple)):
                            for reply_row in nested_replies:
                                if isinstance(reply_row, Mapping) and _comment_row_shape(reply_row):
                                    rows.append(reply_row)

    unique: list[Mapping[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        comment_id = next(
            (
                _scalar_text(row.get(key))
                for key in ("comment_id", "commentId", "id", "external_id")
                if _scalar_text(row.get(key)) is not None
            ),
            None,
        )
        note_id = next(
            (
                _scalar_text(row.get(key))
                for key in ("note_id", "noteId", "document_id", "documentId")
                if _scalar_text(row.get(key)) is not None
            ),
            None,
        )
        if comment_id is not None:
            identity = ("id", note_id or "", comment_id)
        else:
            identity = (
                "payload",
                json.dumps(_json_compatible(row), ensure_ascii=True, sort_keys=True, default=str),
            )
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(row)
    return tuple(unique)


def _provider_shop_items(value: Any) -> tuple[Mapping[str, Any], ...]:
    """Read a Dianping shop object without confusing review rows for a shop."""

    payload = _unwrap_mcp_payload(value)
    found, rows = _rows_at_paths(
        payload,
        (("shop",), ("data", "shop"), ("detail", "shop")),
        allow_mapping=True,
    )
    if not found:
        return ()
    return tuple(row for row in rows if isinstance(row, Mapping))


def _provider_mapping_nodes(value: Any, *, _depth: int = 0) -> tuple[Mapping[str, Any], ...]:
    """Walk only known response containers for pagination metadata."""

    if _depth > 8:
        return ()
    payload = _unwrap_mcp_payload(value)
    if not isinstance(payload, Mapping):
        return ()
    nodes: list[Mapping[str, Any]] = []
    pending: list[tuple[Mapping[str, Any], int]] = [(payload, _depth)]
    seen: set[int] = set()
    while pending:
        node, depth = pending.pop(0)
        marker = id(node)
        if marker in seen or depth > 8:
            continue
        seen.add(marker)
        nodes.append(node)
        for key in _PROVIDER_CONTAINER_KEYS:
            child = node.get(key)
            if isinstance(child, Mapping):
                pending.append((child, depth + 1))
            elif isinstance(child, (list, tuple)):
                pending.extend(
                    (item, depth + 1)
                    for item in child
                    if isinstance(item, Mapping)
                )
    return tuple(nodes)


def _scalar_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (str, int, float)):
        text = str(value).strip()
        return text or None
    return None


def _first_scalar(nodes: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> str | None:
    for node in nodes:
        for key in keys:
            value = _scalar_text(node.get(key))
            if value is not None:
                return value
    return None


def _first_bool(nodes: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> bool | None:
    for node in nodes:
        for key in keys:
            value = node.get(key)
            if isinstance(value, bool):
                return value
    return None


def _first_mapping(nodes: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> Mapping[str, Any] | None:
    for node in nodes:
        for key in keys:
            value = node.get(key)
            if isinstance(value, Mapping):
                return value
    return None


def provider_metadata(value: Any, *, operation: str | None = None) -> dict[str, Any]:
    """Derive cursor/continuation/completeness without dropping provider maps."""

    del operation  # reserved for future provider-specific metadata precedence
    nodes = _provider_mapping_nodes(value)
    if not nodes:
        return {}

    pagination = _first_mapping(nodes, ("pagination", "page_info", "pageInfo", "paging"))
    continuation = _first_mapping(nodes, ("continuation",))
    completeness_raw: Any = next(
        (
            node.get("completeness")
            for node in nodes
            if node.get("completeness") not in (None, "")
        ),
        None,
    )
    completeness_map = completeness_raw if isinstance(completeness_raw, Mapping) else None
    nested_continuation = (
        completeness_map.get("continuation")
        if completeness_map is not None and isinstance(completeness_map.get("continuation"), Mapping)
        else None
    )
    if continuation is None:
        continuation = nested_continuation

    next_cursor = _first_scalar(
        nodes,
        ("next_cursor", "nextCursor", "next_offset", "nextOffset", "next_start_index", "nextStartIndex", "next_page", "nextPage"),
    )
    if next_cursor is None and continuation is not None:
        next_cursor = _first_scalar(
            (continuation,),
            ("next_cursor", "nextCursor", "next_offset", "nextOffset", "next_start_index", "nextStartIndex", "next_page", "nextPage"),
        )
    if next_cursor is None and pagination is not None:
        next_cursor = _first_scalar(
            (pagination,),
            ("next_cursor", "nextCursor", "next_offset", "nextOffset", "next_start_index", "nextStartIndex", "next_page", "nextPage"),
        )

    has_more = _first_bool(nodes, ("has_more", "hasMore", "has_next", "hasNext"))
    if has_more is None and pagination is not None:
        has_more = _first_bool((pagination,), ("has_more", "hasMore", "has_next", "hasNext"))
    if has_more is None:
        ended = _first_bool(nodes, ("is_end", "isEnd"))
        if ended is not None:
            has_more = not ended
    complete_flag = _first_bool(nodes, ("complete", "is_complete", "isComplete"))
    if complete_flag is None and completeness_map is not None:
        complete_flag = _first_bool((completeness_map,), ("complete", "is_complete", "isComplete"))
    if has_more is None and complete_flag is not None:
        has_more = not complete_flag
    has_more = bool(has_more)

    cursor = _first_scalar(nodes, ("cursor", "current_cursor", "currentCursor", "start_index", "startIndex", "offset"))
    if cursor is None and pagination is not None:
        cursor = _first_scalar((pagination,), ("cursor", "current_cursor", "currentCursor", "start_index", "startIndex", "offset"))

    # Offset/page providers often expose only ``has_next``.  Derive a stable
    # continuation token from their explicit page state so the strict contract
    # can retain the fact that more evidence exists.
    if has_more and next_cursor is None and pagination is not None:
        current_page = _first_scalar((pagination,), ("current_page", "currentPage", "page"))
        if current_page is not None:
            with suppress(ValueError):
                next_cursor = str(int(current_page) + 1)
        if next_cursor is None:
            start = _first_scalar((pagination,), ("start_index", "startIndex", "offset"))
            size = _first_scalar((pagination,), ("page_size", "pageSize", "limit"))
            try:
                if start is not None and size is not None:
                    next_cursor = str(int(start) + int(size))
            except ValueError:
                pass
    expected_count = _first_scalar(
        nodes,
        ("expected_count", "expectedCount", "total", "record_count", "recordCount", "comment_count", "commentCount", "result_count", "resultCount", "count"),
    )
    metadata: dict[str, Any] = {}
    if pagination is not None:
        metadata["pagination"] = dict(pagination)
    if completeness_raw is not None:
        metadata["completeness_manifest"] = completeness_raw
    if continuation is not None:
        metadata["continuation"] = dict(continuation)
    if cursor is not None:
        metadata["cursor"] = cursor
    if next_cursor is not None:
        metadata["next_cursor"] = next_cursor
    if has_more:
        metadata["has_more"] = True
    if expected_count is not None:
        metadata["expected_count"] = expected_count

    if isinstance(completeness_raw, str):
        normalized = completeness_raw.casefold()
        completeness = normalized if normalized in {"complete", "partial", "unknown"} else None
    elif completeness_map is not None:
        status = _scalar_text(completeness_map.get("status"))
        normalized = status.casefold() if status else ""
        completeness = (
            "complete" if complete_flag is True or normalized in {"complete", "completed", "done", "end", "ended"}
            else "partial" if complete_flag is False or normalized in {"partial", "incomplete", "pending", "more"}
            else None
        )
    else:
        completeness = None
    if completeness is None:
        completeness = "partial" if has_more else "complete"
    metadata["derived_completeness"] = completeness
    return {
        "cursor": cursor,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "completeness": completeness,
        "expected_count": int(expected_count) if expected_count and expected_count.isdigit() else None,
        **metadata,
    }


class FoodEntityType(StrEnum):
    """Entity kinds that the Food pack can identify from public evidence."""

    SHOP = "shop"
    DISH = "dish"
    CUISINE = "cuisine"
    LOCATION = "location"


class FoodEvidenceType(StrEnum):
    """Food evidence types, ordered from direct observation to enrichment."""

    XHS_COMMENT = "xhs_comment"
    RESTAURANT_IDENTITY = "restaurant_identity"
    MENU = "menu"
    PRICE = "price"
    LOCALITY = "locality"
    REVIEW_TRUST = "review_trust"
    ADVERTISING_RISK = "advertising_risk"
    DIANPING_PROFILE = "dianping_profile"


class FoodClaimType(StrEnum):
    """Claim families emitted by the deterministic Food adapter."""

    EXPERIENCE = "experience"
    RECOMMENDATION = "recommendation"
    COMPLAINT = "complaint"
    LOCALITY = "locality"
    PRICE = "price"
    MENU = "menu"
    IDENTITY = "identity"
    ADVERTISING_RISK = "advertising_risk"


class FoodControversyKind(StrEnum):
    """Known disagreement shapes used to request more evidence."""

    MIXED_SENTIMENT = "mixed_sentiment"
    CORRECTION = "correction"
    EXPLICIT = "explicit"


@dataclass(frozen=True, slots=True)
class FoodInvestigationGoal:
    """The public objective and success criteria for a Food investigation."""

    goal_id: str = "food.restaurant-recommendation"
    objective: str = (
        "Stage 1 (Xiaohongshu comments): analyze authentic diner comments to discover "
        "candidate shop names, local consensus, and pitfall signals. Stage 2 (Dianping): "
        "hydrate authoritative store details including photos, average price, ratings, "
        "address/geolocation, opening hours, recommended dishes, and structured reviews."
    )
    primary_evidence: tuple[str, ...] = (FoodEvidenceType.XHS_COMMENT.value,)
    secondary_evidence: tuple[str, ...] = (FoodEvidenceType.DIANPING_PROFILE.value,)
    success_criteria: tuple[str, ...] = (
        "candidate shop names are mined from authentic XHS diner comments rather than marketing titles",
        "unresolved high-signal controversies in comments are surfaced",
        "authoritative store photos, prices, ratings, addresses, and dishes are hydrated from Dianping",
    )

    @property
    def id(self) -> str:
        """Short alias used by generic goal registries."""

        return self.goal_id


@dataclass(frozen=True, slots=True)
class FoodSourcePriority:
    """Priority and role for one provider-neutral source capability."""

    source: str
    capability: str
    priority: int
    role: str
    evidence_types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommentDeepFetchStrategy:
    """Bounded, cursor-friendly comment collection policy."""

    capability: str = "comments.search"
    page_size: int = 50
    max_pages: int = 8
    max_comments_per_note: int = 400
    include_replies: bool = True
    preserve_raw_comments: bool = True
    stop_on_repeated_cursor: bool = True
    completeness_field: str = "comment_completeness"

    def __post_init__(self) -> None:
        if self.page_size <= 0 or self.max_pages <= 0 or self.max_comments_per_note <= 0:
            raise ValueError("comment deep-fetch bounds must be positive")


@dataclass(frozen=True, slots=True)
class ShopStructuredFields:
    """Fields the secondary shop profile source may contribute."""

    fields: tuple[str, ...] = (
        "provider_refs",
        "name",
        "alias",
        "url",
        "image_url",
        "images",
        "photos",
        "address",
        "city",
        "district",
        "region",
        "business_area",
        "location",
        "latitude",
        "longitude",
        "coordinate_system",
        "geo",
        "phone",
        "rating",
        "review_count",
        "average_price",
        "category",
        "opening_hours",
        "business_hours",
        "source_url",
        "recommended_dishes",
        "promotions",
        "tags",
        "attributes",
        "score_breakdown",
        "review_items",
        "review_completeness",
        "source_payload",
        "source_updated_at",
        "fetched_at",
    )


@dataclass(frozen=True, slots=True)
class FoodCoverageRules:
    """Dimension thresholds used by the stopping decision."""

    minimum_comment_coverage: float = 0.80
    minimum_entity_coverage: float = 0.80
    minimum_claim_coverage: float = 0.60
    minimum_profile_coverage: float = 0.50
    maximum_unresolved_controversies: int = 0
    minimum_candidate_entities: int = 1

    def __post_init__(self) -> None:
        numeric = (
            self.minimum_comment_coverage,
            self.minimum_entity_coverage,
            self.minimum_claim_coverage,
            self.minimum_profile_coverage,
        )
        if any(not 0.0 <= value <= 1.0 for value in numeric):
            raise ValueError("coverage thresholds must be between 0 and 1")
        if self.maximum_unresolved_controversies < 0 or self.minimum_candidate_entities < 0:
            raise ValueError("coverage counts cannot be negative")


@dataclass(frozen=True, slots=True)
class FoodStoppingRules:
    """Stopping behavior independent of how the shared runtime schedules work."""

    coverage: FoodCoverageRules = field(default_factory=FoodCoverageRules)
    stop_when_no_actionable_gap: bool = True
    stop_when_no_candidate: bool = False
    allow_partial_profile: bool = True


@dataclass(frozen=True, slots=True)
class FoodPackDeclaration:
    """Complete semantic declaration exposed to a generic investigation loop."""

    domain_id: str = "food"
    version: str = "food-adaptive/v1"
    investigation_goal: FoodInvestigationGoal = field(default_factory=FoodInvestigationGoal)
    entity_types: tuple[str, ...] = tuple(item.value for item in FoodEntityType)
    evidence_types: tuple[str, ...] = tuple(item.value for item in FoodEvidenceType)
    claim_types: tuple[str, ...] = tuple(item.value for item in FoodClaimType)
    controversy_kinds: tuple[str, ...] = tuple(item.value for item in FoodControversyKind)
    source_priority: tuple[FoodSourcePriority, ...] = (
        FoodSourcePriority(
            source="xhs",
            capability="comments.search",
            priority=100,
            role="primary",
            evidence_types=(FoodEvidenceType.XHS_COMMENT.value,),
        ),
        FoodSourcePriority(
            source="dianping",
            capability="places.detail",
            priority=50,
            role="secondary",
            evidence_types=(FoodEvidenceType.DIANPING_PROFILE.value,),
        ),
    )
    comment_deep_fetch: CommentDeepFetchStrategy = field(default_factory=CommentDeepFetchStrategy)
    shop_fields: ShopStructuredFields = field(default_factory=ShopStructuredFields)
    stopping: FoodStoppingRules = field(default_factory=FoodStoppingRules)

    @property
    def source_priorities(self) -> Mapping[str, int]:
        return {item.capability: item.priority for item in self.source_priority}

    @property
    def structured_shop_fields(self) -> tuple[str, ...]:
        return self.shop_fields.fields

    def to_dict(self) -> dict[str, JsonValue]:
        """Return a JSON-friendly declaration for registry/introspection APIs."""

        return cast(
            dict[str, JsonValue],
            {
                "domain_id": self.domain_id,
                "version": self.version,
                "investigation_goal": {
                    "goal_id": self.investigation_goal.goal_id,
                    "objective": self.investigation_goal.objective,
                    "primary_evidence": list(self.investigation_goal.primary_evidence),
                    "secondary_evidence": list(self.investigation_goal.secondary_evidence),
                    "success_criteria": list(self.investigation_goal.success_criteria),
                },
                "entity_types": list(self.entity_types),
                "evidence_types": list(self.evidence_types),
                "claim_types": list(self.claim_types),
                "controversy_kinds": list(self.controversy_kinds),
                "source_priority": [
                    {
                        "source": item.source,
                        "capability": item.capability,
                        "priority": item.priority,
                        "role": item.role,
                        "evidence_types": list(item.evidence_types),
                    }
                    for item in self.source_priority
                ],
                "comment_deep_fetch": {
                    "capability": self.comment_deep_fetch.capability,
                    "page_size": self.comment_deep_fetch.page_size,
                    "max_pages": self.comment_deep_fetch.max_pages,
                    "max_comments_per_note": self.comment_deep_fetch.max_comments_per_note,
                    "include_replies": self.comment_deep_fetch.include_replies,
                },
                "shop_fields": list(self.shop_fields.fields),
                "stopping": {
                    "minimum_comment_coverage": self.stopping.coverage.minimum_comment_coverage,
                    "minimum_entity_coverage": self.stopping.coverage.minimum_entity_coverage,
                    "minimum_claim_coverage": self.stopping.coverage.minimum_claim_coverage,
                    "minimum_profile_coverage": self.stopping.coverage.minimum_profile_coverage,
                    "maximum_unresolved_controversies": self.stopping.coverage.maximum_unresolved_controversies,
                    "minimum_candidate_entities": self.stopping.coverage.minimum_candidate_entities,
                },
            },
        )


class ObservationEnvelope(AdaptiveObservationEnvelope):
    """Food-friendly view over the generic adaptive observation contract.

    The generic contract uses ``data`` and ``capability``.  Existing Food
    source adapters use ``items`` and ``operation``.  This additive subclass
    accepts both spellings and converts legacy values into the generic shape,
    while retaining the generic observation identity and raw payload.
    """

    model_config = ConfigDict(
        extra="allow",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
        use_enum_values=False,
    )

    observation_id: str = Field(
        default="food-observation",
        validation_alias=AliasChoices("observation_id", "id"),
    )
    investigation_id: str = Field(
        default="food-investigation",
        validation_alias=AliasChoices("investigation_id", "run_id"),
    )
    source: str | None = Field(
        default=None,
        validation_alias=AliasChoices("source", "source_id", "provider"),
    )
    provider: str | None = None
    items: tuple[JsonValue, ...] = Field(
        default=(),
        validation_alias=AliasChoices(
            "items", "normalized_items", "records", "comments", "profiles"
        ),
    )
    provider_response: JsonValue = None
    provider_payload_ref: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "provider_payload_ref",
            "provider_payload_id",
            "payload_ref",
            "provider_response_ref",
        ),
    )
    provider_payload_refs: tuple[str, ...] = ()
    expected_count: int | None = Field(default=None, ge=0)
    warnings: tuple[str, ...] = ()
    error_code: str | None = None
    error_message: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_shape(cls, value: Any) -> Any:
        if isinstance(value, AdaptiveObservationEnvelope):
            value = value.model_dump(mode="python", by_alias=False)
        if not isinstance(value, Mapping):
            return value
        original = dict(value)
        payload = dict(value)
        operation = payload.get("operation", payload.get("op"))
        capability = payload.get("capability")
        if operation is not None and capability is None:
            payload["capability"] = operation
        # ``operation`` and ``success`` are compatibility spellings for the
        # generic contract's ``capability`` and ``outcome`` fields.  The
        # generic model exposes the former two as read-only projections, so
        # remove the aliases before validation instead of shadowing them.
        payload.pop("operation", None)
        payload.pop("op", None)
        effective_operation = str(payload.get("operation") or payload.get("capability") or "observation")
        if payload.get("source") is None and payload.get("source_id") is None:
            provider = payload.get("provider")
            if isinstance(provider, str) and provider:
                payload["source"] = provider
        if payload.get("source") is None and payload.get("source_id") is None:
            lowered_operation = effective_operation.casefold()
            if lowered_operation.startswith(("notes.", "comments.")):
                payload["source"] = "xhs"
            elif lowered_operation.startswith(("places.", "reviews.")):
                payload["source"] = "dianping"
        if payload.get("observation_id") is None and payload.get("id") is None:
            payload["observation_id"] = "food-observation"
        if payload.get("investigation_id") is None and payload.get("run_id") is None:
            payload["investigation_id"] = "food-investigation"

        # ``data`` may itself be an MCP JSON-RPC result.  Keep the original
        # envelope as the audit payload, while exposing the provider JSON to
        # reducers and planners through the normalized data field.
        data_was_present = "data" in payload and payload.get("data") is not None
        provider_data = _unwrap_mcp_payload(payload.get("data") if data_was_present else original)
        external_provider_shape = data_was_present or _looks_like_provider_payload(
            original, operation=effective_operation
        )
        if data_was_present or external_provider_shape and not any(
            key in original for key in ("items", "normalized_items", "records", "comments", "profiles")
        ):
            payload["data"] = _json_compatible(provider_data)
        explicit_raw = any(
            key in original for key in ("raw_payload", "raw", "provider_payload")
        )
        if not explicit_raw and external_provider_shape:
            raw_source = original.get("data") if data_was_present else original
            payload["raw_payload"] = _json_compatible(raw_source)
        if payload.get("provider_response") is None and external_provider_shape:
            payload["provider_response"] = _json_compatible(provider_data)
        elif payload.get("provider_response") is not None:
            payload["provider_response"] = _json_compatible(payload["provider_response"])
        if payload.get("raw_payload") is not None:
            payload["raw_payload"] = _json_compatible(payload["raw_payload"])

        item_value = next(
            (
                payload[key]
                for key in ("items", "normalized_items", "records", "comments", "profiles")
                if key in payload
                and isinstance(payload[key], (list, tuple))
            ),
            None,
        )
        data = payload.get("data")
        if item_value is None:
            item_found, provider_rows = _rows_at_paths(
                data,
                _provider_item_paths(effective_operation),
                allow_mapping=effective_operation.casefold() in {"places.detail", ""},
            )
            if item_found:
                item_value = provider_rows
            else:
                provider_rows = provider_items(data, operation=effective_operation)
                if provider_rows:
                    item_value = provider_rows
        if item_value is not None:
            payload["items"] = item_value
            if payload.get("data") is None:
                payload["data"] = {
                    "items": list(item_value)
                    if isinstance(item_value, (tuple, set, frozenset))
                    else item_value
                }
        elif payload.get("data") is not None and isinstance(payload["data"], (list, tuple)):
            payload["items"] = payload["data"]
        outcome = payload.get("outcome")
        success = payload.pop("success", None)
        if success is False and outcome is None:
            payload["outcome"] = ObservationOutcome.FAILURE
        elif success is True and outcome is None:
            payload["outcome"] = ObservationOutcome.SUCCESS
        completeness = payload.get("completeness")
        if isinstance(completeness, ObservationCompleteness):
            payload["completeness"] = completeness.value

        derived = provider_metadata(payload.get("data", provider_data), operation=effective_operation)
        for field_name in ("cursor", "next_cursor", "has_more", "expected_count"):
            if payload.get(field_name) is None and derived.get(field_name) is not None:
                payload[field_name] = derived[field_name]
        if "has_more" not in payload and derived.get("has_more") is not None:
            payload["has_more"] = derived["has_more"]
        # The strict generic envelope cannot represent ``has_more`` without
        # a real continuation token. Preserve the provider signal in a typed
        # continuation marker instead of inventing a cursor that would cause
        # a page-one retry.
        if bool(payload.get("has_more")) and not payload.get("next_cursor"):
            continuation = payload.get("continuation")
            continuation = dict(continuation) if isinstance(continuation, Mapping) else {}
            continuation["has_more_without_cursor"] = True
            payload["continuation"] = continuation
            payload["has_more"] = False
        explicit_completeness = payload.get("completeness")
        current_outcome = payload.get("outcome")
        is_failed = (
            success is False
            or current_outcome in {
                ObservationOutcome.FAILURE,
                ObservationOutcome.REJECTED,
                ObservationOutcome.SKIPPED,
                "failure",
                "rejected",
                "skipped",
                "failed",
            }
        )
        if is_failed:
            payload["completeness"] = "unknown"
            explicit_completeness = "unknown"
        elif explicit_completeness is None or isinstance(explicit_completeness, Mapping):
            payload["completeness"] = derived.get("completeness", "unknown")
        elif isinstance(explicit_completeness, str):
            normalized = explicit_completeness.casefold()
            if normalized not in {"complete", "partial", "unknown"}:
                payload["completeness"] = derived.get("completeness", "unknown")
        if is_failed and payload.get("completeness") == "complete":
            payload["completeness"] = "unknown"
        derived_metadata = {
            key: value
            for key, value in derived.items()
            if key not in {"cursor", "next_cursor", "has_more", "completeness", "expected_count"}
            and value is not None
        }
        continuation = payload.get("continuation")
        if isinstance(continuation, Mapping) and continuation.get("has_more_without_cursor"):
            derived_metadata["has_more_without_cursor"] = True
        existing_metadata = payload.get("metadata")
        if isinstance(existing_metadata, Mapping):
            merged_metadata = dict(derived_metadata)
            merged_metadata.update(existing_metadata)
            payload["metadata"] = merged_metadata
        elif derived_metadata:
            payload["metadata"] = derived_metadata
        return payload

    @property
    def normalized_items(self) -> tuple[JsonValue, ...]:
        return self.items

    @property
    def payload_refs(self) -> tuple[str, ...]:
        refs = list(self.provider_payload_refs)
        if self.provider_payload_ref:
            refs.append(self.provider_payload_ref)
        for key in ("provider_payload_ref", "payload_ref", "provider_response_ref", "raw_payload_ref"):
            for container in (self.provenance, self.metadata):
                value = container.get(key)
                if isinstance(value, str) and value:
                    refs.append(value)
        return tuple(dict.fromkeys(refs))

    @classmethod
    def from_source_envelope(cls, envelope: SourceEnvelope) -> ObservationEnvelope:
        """Adapt the existing runtime envelope without losing any fields."""

        payload = envelope.model_dump(mode="python", by_alias=False)
        payload["schema_version"] = OBSERVATION_ENVELOPE_SCHEMA_VERSION
        payload["items"] = payload.pop("normalized_items", ())
        payload["operation"] = envelope.operation
        payload["capability"] = envelope.operation
        payload["provider_payload_refs"] = tuple(
            value
            for value in (
                envelope.provenance.get("provider_payload_ref"),
                envelope.provenance.get("payload_ref"),
            )
            if isinstance(value, str) and value
        )
        payload = _json_compatible(payload)
        return cls.model_validate(payload)

    @classmethod
    def coerce(
        cls,
        value: ObservationEnvelope | AdaptiveObservationEnvelope | SourceEnvelope | Mapping[str, Any],
    ) -> ObservationEnvelope:
        if isinstance(value, cls):
            return value
        if isinstance(value, SourceEnvelope):
            return cls.from_source_envelope(value)
        return cls.model_validate(value)


@dataclass(frozen=True, slots=True)
class CoverageReport:
    """Measured dimensions and missing work for one adapter projection."""

    dimensions: Mapping[str, float]
    unresolved_controversies: int = 0
    candidate_entity_count: int = 0
    missing: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing and self.unresolved_controversies == 0

    def meets(self, rules: FoodCoverageRules) -> bool:
        return (
            all(
                self.dimensions.get(name, 0.0) >= minimum
                for name, minimum in (
                    ("comments", rules.minimum_comment_coverage),
                    ("entities", rules.minimum_entity_coverage),
                    ("claims", rules.minimum_claim_coverage),
                    ("profiles", rules.minimum_profile_coverage),
                )
            )
            and self.unresolved_controversies <= rules.maximum_unresolved_controversies
            and self.candidate_entity_count >= rules.minimum_candidate_entities
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "dimensions": dict(self.dimensions),
            "unresolved_controversies": self.unresolved_controversies,
            "candidate_entity_count": self.candidate_entity_count,
            "missing": list(self.missing),
            "complete": self.complete,
        }


@dataclass(frozen=True, slots=True)
class FoodAdaptationResult:
    """Standard claims/entities/gaps plus lossless source material."""

    claims: tuple[InsightClaim, ...] = ()
    entities: tuple[dict[str, JsonValue], ...] = ()
    controversies: tuple[dict[str, JsonValue], ...] = ()
    gaps: tuple[ResearchGap, ...] = ()
    comments: tuple[JsonValue, ...] = ()
    profiles: tuple[dict[str, JsonValue], ...] = ()
    raw_comments: tuple[Any, ...] = ()
    provider_payload_refs: tuple[str, ...] = ()
    raw_provider_payloads: tuple[Any, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    coverage: CoverageReport = field(
        default_factory=lambda: CoverageReport(dimensions={})
    )
    observations: tuple[ObservationEnvelope, ...] = ()

    @property
    def standard_claims(self) -> tuple[InsightClaim, ...]:
        return self.claims

    @property
    def standard_entities(self) -> tuple[dict[str, JsonValue], ...]:
        return self.entities

    @property
    def standard_gaps(self) -> tuple[ResearchGap, ...]:
        return self.gaps

    @property
    def unresolved_controversies(self) -> tuple[dict[str, JsonValue], ...]:
        return tuple(
            controversy
            for controversy in self.controversies
            if controversy.get("status", "unresolved") == "unresolved"
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "schema_version": FOOD_ADAPTATION_SCHEMA_VERSION,
            "claims": [claim.model_dump(mode="json") for claim in self.claims],
            "entities": list(self.entities),
            "controversies": list(self.controversies),
            "gaps": [gap.model_dump(mode="json") for gap in self.gaps],
            "comments": list(self.comments),
            "profiles": list(self.profiles),
            "raw_comments": cast(list[JsonValue], list(self.raw_comments)),
            "provider_payload_refs": list(self.provider_payload_refs),
            "raw_provider_payloads": cast(list[JsonValue], list(self.raw_provider_payloads)),
            "evidence_refs": list(self.evidence_refs),
            "coverage": self.coverage.to_dict(),
            # Observations are the audit boundary consumed by the adaptive
            # planner.  Keep the complete envelope here, including cursors,
            # provenance, metadata, and the untouched provider payload.
            "observations": [
                observation.model_dump(mode="json")
                for observation in self.observations
            ],
        }

    def to_model_context(self, *, include_comments: bool = True) -> dict[str, JsonValue]:
        """Return the normalized Food view used by model roles.

        The immutable run audit remains lossless in :meth:`to_dict`.  Model
        context is a separate read projection: raw provider envelopes and the
        complete observation list are already available on the canonical
        state, so copying them into ``food_projection`` needlessly doubles
        prompt size.  Comment rows are retained by default because they are
        the primary Food evidence; callers may omit them when the same rows
        are already present in the current state observation view.
        """

        payload = self.to_dict()
        payload.pop("raw_comments", None)
        payload.pop("raw_provider_payloads", None)
        payload.pop("observations", None)
        if not include_comments:
            payload.pop("comments", None)
        # Unknown provider profile fields remain authoritative in the run
        # audit.  Known structured fields are retained here for planning,
        # while the opaque source payload is not serialized a second time.
        profiles = payload.get("profiles")
        if isinstance(profiles, list):
            for profile in profiles:
                if isinstance(profile, dict):
                    profile.pop("source_payload", None)
        return payload


class CapabilityAction(PlanAction):
    """Food follow-up action extending the shared typed PlanAction contract."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
        use_enum_values=False,
    )

    reason: str = Field(default="", validation_alias=AliasChoices("reason", "rationale"))
    entity_id: str | None = None
    source: str | None = None
    metadata: ContractPayload = Field(default_factory=dict)

    @property
    def rationale_text(self) -> str:
        return self.reason or self.rationale

    def to_dict(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], self.model_dump(mode="json"))


@dataclass(frozen=True, slots=True)
class FoodStopDecision:
    """Explainable stopping result suitable for an investigation reducer."""

    stop: bool
    reason: str
    coverage: CoverageReport
    actions: tuple[CapabilityAction, ...] = ()

    @property
    def should_stop(self) -> bool:
        return self.stop


@runtime_checkable
class DomainPack(Protocol):
    """Minimal injectable protocol implemented by adaptive domain packs."""

    declaration: FoodPackDeclaration

    def adapt_observation(
        self,
        observation: ObservationEnvelope | SourceEnvelope | Mapping[str, Any],
    ) -> FoodAdaptationResult: ...

    def next_actions(
        self,
        observation: FoodAdaptationResult | ObservationEnvelope | SourceEnvelope | Mapping[str, Any],
        *,
        run_id: str = "run",
    ) -> tuple[CapabilityAction, ...]: ...


# Alias names make the protocol discoverable for callers that use the explicit
# adaptive terminology while retaining the generic DomainPack name.
AdaptiveDomainPack = DomainPack
FoodDomainPackProtocol = DomainPack


class FoodAdaptivePack:
    """Food implementation of the observation-to-action adapter protocol."""

    def __init__(
        self,
        *,
        declaration: FoodPackDeclaration | None = None,
        coverage_rules: FoodCoverageRules | None = None,
    ) -> None:
        base = declaration or FoodPackDeclaration()
        if coverage_rules is not None:
            base = FoodPackDeclaration(
                domain_id=base.domain_id,
                version=base.version,
                investigation_goal=base.investigation_goal,
                entity_types=base.entity_types,
                evidence_types=base.evidence_types,
                claim_types=base.claim_types,
                controversy_kinds=base.controversy_kinds,
                source_priority=base.source_priority,
                comment_deep_fetch=base.comment_deep_fetch,
                shop_fields=base.shop_fields,
                stopping=FoodStoppingRules(
                    coverage=coverage_rules,
                    stop_when_no_actionable_gap=base.stopping.stop_when_no_actionable_gap,
                    stop_when_no_candidate=base.stopping.stop_when_no_candidate,
                    allow_partial_profile=base.stopping.allow_partial_profile,
                ),
            )
        self.declaration = base

    @property
    def goal(self) -> FoodInvestigationGoal:
        return self.declaration.investigation_goal

    @property
    def entity_types(self) -> tuple[str, ...]:
        return self.declaration.entity_types

    @property
    def evidence_types(self) -> tuple[str, ...]:
        return self.declaration.evidence_types

    @property
    def claim_types(self) -> tuple[str, ...]:
        return self.declaration.claim_types

    @property
    def source_priority(self) -> tuple[FoodSourcePriority, ...]:
        return self.declaration.source_priority

    @property
    def source_priorities(self) -> Mapping[str, int]:
        return self.declaration.source_priorities

    @property
    def comment_deep_fetch(self) -> CommentDeepFetchStrategy:
        return self.declaration.comment_deep_fetch

    @property
    def shop_fields(self) -> tuple[str, ...]:
        return self.declaration.structured_shop_fields

    @property
    def stopping_rules(self) -> FoodStoppingRules:
        return self.declaration.stopping

    def describe(self) -> FoodPackDeclaration:
        return self.declaration

    def adapt_observation(
        self,
        observation: ObservationEnvelope | SourceEnvelope | Mapping[str, Any],
    ) -> FoodAdaptationResult:
        """Convert one or many observations into standard Food projections."""

        envelopes = self._coerce_observations(observation)
        claims: dict[str, InsightClaim] = {}
        entities: dict[str, dict[str, Any]] = {}
        controversies: dict[str, dict[str, Any]] = {}
        profiles: dict[str, dict[str, JsonValue]] = {}
        comments: list[JsonValue] = []
        raw_comments: list[Any] = []
        provider_payload_refs: list[str] = []
        raw_provider_payloads: list[Any] = []
        gaps: dict[tuple[str, str, str], ResearchGap] = {}
        sentiment_by_entity: dict[str, dict[str, set[str]]] = defaultdict(
            lambda: {"positive": set(), "negative": set(), "correction": set()}
        )
        expected_comments = 0
        observed_comments = 0
        comment_envelopes = 0

        for envelope in envelopes:
            provider_payload_refs.extend(envelope.payload_refs)
            if envelope.raw_payload is not None:
                raw_provider_payloads.append(envelope.raw_payload)
            self._append_envelope_gaps(envelope, gaps)
            direct_comment_observation = self._is_comment_observation(envelope)
            nested_comment_items = self._nested_comment_items(envelope)
            is_note_observation = (envelope.source or "").casefold() in {"xhs", "xiaohongshu", "xhs_pc"} and envelope.operation.casefold().startswith("notes.")
            if direct_comment_observation or nested_comment_items or (is_note_observation and envelope.items):
                comment_envelopes += 1
                comment_items = envelope.items if direct_comment_observation else (nested_comment_items if nested_comment_items else envelope.items)
                expected_comments += (
                    self._expected_count(envelope)
                    if direct_comment_observation
                    else len(comment_items)
                )
                single_note_shop_by_id: dict[str, str] = {}
                if is_note_observation and nested_comment_items and envelope.items:
                    for note_item in envelope.items:
                        if not isinstance(note_item, Mapping):
                            continue
                        nid = self._first_string(note_item, "note_id", "noteId", "id")
                        note_comms = note_item.get("comments")
                        has_real_comms = (
                            (isinstance(note_comms, (list, tuple)) and len(note_comms) > 0)
                            or (isinstance(note_comms, Mapping) and bool(note_comms.get("items")))
                        )
                        if not nid or not has_real_comms:
                            continue
                        note_blob = " ".join(
                            part
                            for part in (
                                self._first_string(note_item, "title", "display_title") or "",
                                self._first_string(note_item, "desc", "summary") or "",
                            )
                            if part
                        )
                        note_shops = self._extract_shops_from_text(note_blob)
                        if len(note_shops) == 1:
                            single_note_shop_by_id[nid] = note_shops[0]
                for item in comment_items:
                    if not isinstance(item, Mapping):
                        self._add_gap(
                            gaps,
                            ResearchGap(
                                source=envelope.source,
                                operation=envelope.operation,
                                code="invalid_comment_item",
                                message="comment item is not an object",
                                details={"provider_payload_refs": list(envelope.payload_refs)},
                            ),
                        )
                        continue
                    observed_comments += 1
                    effective_item: Mapping[str, Any] = item
                    if single_note_shop_by_id:
                        c_nid = self._first_string(item, "note_id", "noteId", "document_id")
                        c_txt = self._first_string(item, "text", "content", "comment", "body") or ""
                        has_explicit_shop = bool(
                            self.string_values(
                                item.get("mentioned_shops", item.get("shop_mentions", item.get("shops")))
                            )
                            or self._first_string(item, "shop_name", "restaurant", "entity_name")
                            or self._extract_shops_from_text(c_txt)
                        )
                        if c_nid and c_nid in single_note_shop_by_id and not has_explicit_shop and len(c_txt.strip()) >= 6:
                            effective_item = {
                                **dict(item),
                                "mentioned_shops": [single_note_shop_by_id[c_nid]],
                            }
                    comments.append(cast(JsonValue, dict(effective_item)))
                    raw_item = item.get("raw_payload", item.get("raw", item))
                    if self.declaration.comment_deep_fetch.preserve_raw_comments:
                        raw_comments.append(raw_item)
                    comment_claims, comment_entities = self._extract_comment(
                        envelope, effective_item, claims, entities, sentiment_by_entity
                    )
                    for claim in comment_claims:
                        claims[claim.claim_id] = claim
                    for entity in comment_entities:
                        self._merge_entity(entities, entity)
                    self._extract_explicit_controversies(
                        envelope, effective_item, controversies, provider_payload_refs
                    )
            elif self._is_place_search_observation(envelope):
                for item in envelope.items:
                    if not isinstance(item, Mapping):
                        self._add_gap(
                            gaps,
                            ResearchGap(
                                source=envelope.source,
                                operation=envelope.operation,
                                code="invalid_place_search_item",
                                message="place search item is not an object",
                                details={"provider_payload_refs": list(envelope.payload_refs)},
                            ),
                        )
                        continue
                    self._merge_entity(
                        entities,
                        self._extract_place_search_entity(envelope, item),
                    )
            elif self._is_profile_observation(envelope):
                for item in self._profile_items(envelope):
                    if not isinstance(item, Mapping):
                        self._add_gap(
                            gaps,
                            ResearchGap(
                                source=envelope.source,
                                operation=envelope.operation,
                                code="invalid_profile_item",
                                message="shop profile item is not an object",
                            ),
                        )
                        continue
                    profile = self._extract_profile(envelope, item, entities)
                    profile_id = str(profile["entity_id"])
                    profiles[profile_id] = self.merge_mapping(profiles.get(profile_id, {}), profile)
                    self._merge_entity(
                        entities,
                        {
                            "entity_id": profile_id,
                            "entity_type": FoodEntityType.SHOP.value,
                            "name": str(profile.get("name") or profile_id),
                            "status": "enriched",
                            "candidate": False,
                            "evidence_refs": list(profile.get("evidence_refs", [])),
                            "provider_payload_refs": list(envelope.payload_refs),
                            "structured_fields": profile,
                        },
                    )

        self._derive_controversies(sentiment_by_entity, entities, controversies)
        self._add_profile_gaps(profiles, entities, gaps, envelopes)
        all_refs = set(provider_payload_refs)
        all_evidence_refs = {
            ref for claim in claims.values() for ref in claim.evidence_refs
        }
        all_evidence_refs.update(
            str(ref)
            for entity in entities.values()
            for ref in entity.get("evidence_refs", ())
            if isinstance(ref, str)
        )
        all_refs.update(all_evidence_refs)
        coverage = self._coverage(
            expected_comments=expected_comments,
            observed_comments=observed_comments,
            comment_envelopes=comment_envelopes,
            claims=claims,
            entities=entities,
            profiles=profiles,
            controversies=controversies,
            gaps=gaps,
        )
        return FoodAdaptationResult(
            claims=tuple(claims[key] for key in sorted(claims)),
            entities=tuple(
                cast(dict[str, JsonValue], entities[key]) for key in sorted(entities)
            ),
            controversies=tuple(
                cast(dict[str, JsonValue], controversies[key]) for key in sorted(controversies)
            ),
            gaps=tuple(gaps[key] for key in sorted(gaps)),
            comments=tuple(comments),
            profiles=tuple(profiles[key] for key in sorted(profiles)),
            raw_comments=tuple(raw_comments),
            provider_payload_refs=tuple(dict.fromkeys(provider_payload_refs)),
            raw_provider_payloads=tuple(raw_provider_payloads),
            evidence_refs=tuple(sorted(all_refs)),
            coverage=coverage,
            observations=envelopes,
        )

    def merge_model_findings(
        self,
        adaptation: FoodAdaptationResult,
        findings: Iterable[Any] = (),
        controversies: Iterable[Any] = (),
    ) -> FoodAdaptationResult:
        """Reduce critic discoveries into the Food projection.

        Provider comments deliberately remain untouched.  The critic may
        identify a shop, dish, claim, or disagreement from those comments;
        this method turns only *cited* discoveries into candidates and keeps
        uncited output as an explicit gap.  That gives the model a useful
        semantic extraction boundary without making regexes or provider
        fields the source of truth.
        """

        finding_rows = tuple(self._iter_model_rows(findings))
        controversy_rows = tuple(self._iter_model_rows(controversies))
        if not finding_rows and not controversy_rows:
            return adaptation

        claims: dict[str, InsightClaim] = {item.claim_id: item for item in adaptation.claims}
        entities: dict[str, dict[str, Any]] = {
            str(item.get("entity_id")): dict(item)
            for item in adaptation.entities
            if isinstance(item, Mapping) and item.get("entity_id")
        }
        merged_controversies: dict[str, dict[str, Any]] = {
            str(item.get("controversy_id")): dict(item)
            for item in adaptation.controversies
            if isinstance(item, Mapping) and item.get("controversy_id")
        }
        gaps: dict[tuple[str, str, str], ResearchGap] = {
            (gap.source, gap.operation, gap.code): gap for gap in adaptation.gaps
        }
        evidence_refs = set(adaptation.evidence_refs)

        for index, row in enumerate(finding_rows):
            self._merge_model_finding(
                row,
                index=index,
                claims=claims,
                entities=entities,
                evidence_refs=evidence_refs,
                gaps=gaps,
            )

        for index, row in enumerate(controversy_rows):
            self._merge_model_controversy(
                row,
                index=index,
                controversies=merged_controversies,
                evidence_refs=evidence_refs,
                gaps=gaps,
            )

        # Keep the original measured comment coverage while refreshing the
        # dimensions affected by model discoveries.
        candidate_count = sum(
            1
            for entity in entities.values()
            if entity.get("entity_type") == FoodEntityType.SHOP.value
            and entity.get("candidate")
            and entity.get("status") != "rejected"
            and not entity.get("rejected")
        )
        if candidate_count == 0:
            candidate_count = sum(
                1
                for entity in entities.values()
                if entity.get("entity_type") == FoodEntityType.SHOP.value
                and entity.get("status") != "rejected"
                and not entity.get("rejected")
            )
        dimensions = dict(adaptation.coverage.dimensions)
        dimensions["entities"] = 1.0 if candidate_count else 0.0
        dimensions["claims"] = min(
            len(claims) / max(len(adaptation.comments), 1), 1.0
        )
        dimensions["profiles"] = min(
            len(adaptation.profiles) / max(candidate_count, 1), 1.0
        )
        coverage = CoverageReport(
            dimensions=dimensions,
            unresolved_controversies=sum(
                1
                for item in merged_controversies.values()
                if item.get("status", "unresolved") == "unresolved"
            ),
            candidate_entity_count=candidate_count,
            missing=tuple(sorted({*adaptation.coverage.missing, *(gap.code for gap in gaps.values() if gap.retryable)})),
        )
        return FoodAdaptationResult(
            claims=tuple(claims[key] for key in sorted(claims)),
            entities=tuple(
                cast(dict[str, JsonValue], entities[key]) for key in sorted(entities)
            ),
            controversies=tuple(
                cast(dict[str, JsonValue], merged_controversies[key])
                for key in sorted(merged_controversies)
            ),
            gaps=tuple(gaps[key] for key in sorted(gaps)),
            comments=adaptation.comments,
            profiles=adaptation.profiles,
            raw_comments=adaptation.raw_comments,
            provider_payload_refs=adaptation.provider_payload_refs,
            raw_provider_payloads=adaptation.raw_provider_payloads,
            evidence_refs=tuple(sorted(evidence_refs)),
            coverage=coverage,
            observations=adaptation.observations,
        )

    # ``reduce_findings`` is the domain-pack protocol spelling used by the
    # workflow composition boundary.  Keep the implementation in one method
    # so callers cannot accidentally diverge in evidence handling.
    reduce_findings = merge_model_findings

    @classmethod
    def _iter_model_rows(cls, values: Iterable[Any]) -> Iterable[Mapping[str, Any]]:
        """Flatten common model wrappers while retaining only object rows."""

        for value in values or ():
            if isinstance(value, Mapping):
                nested = next(
                    (
                        value[key]
                        for key in ("findings", "entities", "candidates", "items")
                        if isinstance(value.get(key), (list, tuple))
                    ),
                    None,
                )
                if nested is not None:
                    yield from cls._iter_model_rows(nested)
                else:
                    yield value

    def _merge_model_finding(
        self,
        row: Mapping[str, Any],
        *,
        index: int,
        claims: dict[str, InsightClaim],
        entities: dict[str, dict[str, Any]],
        evidence_refs: set[str],
        gaps: dict[tuple[str, str, str], ResearchGap],
    ) -> None:
        nested_entity = row.get("entity") if isinstance(row.get("entity"), Mapping) else {}
        nested_shop = row.get("shop") if isinstance(row.get("shop"), Mapping) else {}
        name = self._first_string(
            row,
            "entity_name",
            "shop_name",
            "shop",
            "restaurant",
            "restaurant_name",
            "entity",
            "name",
        ) or self._first_string(
            nested_entity,
            "name",
            "shop_name",
            "entity_name",
        ) or self._first_string(nested_shop, "name", "shop_name", "entity_name")
        raw_entity_id = self._first_string(row, "entity_id")
        if not name and raw_entity_id:
            name = raw_entity_id.split(":", 1)[1] if ":" in raw_entity_id else raw_entity_id
        provider_id = self._provider_id(row)
        if not provider_id:
            provider_id = self._provider_id(nested_entity) or self._provider_id(nested_shop)
        refs = self.string_values(
            row.get("evidence_refs", row.get("evidence_ref", row.get("refs")))
        )
        claim_text = self._first_string(
            row,
            "claim",
            "claim_text",
            "text",
            "finding",
            "summary",
            "description",
        )
        if not name and claim_text:
            extracted_shops = self._extract_shops_from_text(claim_text)
            if extracted_shops:
                name = extracted_shops[0]
        if not refs:
            self._add_model_gap(gaps, index, "finding")
            return
        evidence_refs.update(refs)
        dishes = self.string_values(
            row.get("dish_names", row.get("dishes", row.get("mentioned_dishes")))
        )
        entity_id = (
            raw_entity_id
            if raw_entity_id and raw_entity_id.startswith(f"{FoodEntityType.SHOP.value}:")
            else self._entity_id(FoodEntityType.SHOP.value, name)
            if name
            else None
        )
        rejection_markers = (
            "不能作为候选",
            "不作为候选",
            "非店铺",
            "不是店铺",
            "不是可核验的店铺名",
            "不是有效店铺",
            "实为小红书笔记",
            "笔记标题",
            "不能纳入推荐池",
            "不纳入推荐池",
            "非实体",
            "非餐厅",
            "建议剔除",
            "排除候选",
            "无法作为候选",
            "排除",
        )
        is_rejection = bool(claim_text and any(marker in claim_text for marker in rejection_markers))
        if is_rejection:
            demoted_names = set()
            if name:
                demoted_names.add(name)
            if claim_text:
                for q in re.findall(r'[“"「【《]([^“”"」】》]{2,20})[”"」】》]', claim_text):
                    demoted_names.add(q)
                for eid, ent in list(entities.items()):
                    ent_name = str(ent.get("name") or "")
                    if ent_name and ent_name in claim_text:
                        demoted_names.add(ent_name)
            for d_name in demoted_names:
                eid = self._entity_id(FoodEntityType.SHOP.value, d_name)
                if eid in entities:
                    entities[eid]["candidate"] = False
                    entities[eid]["status"] = "rejected"
                    entities[eid]["rejected"] = True
                    entities[eid]["rejection_reason"] = claim_text
        elif entity_id is not None:
            if not self._is_invalid_shop_name(name):
                self._merge_entity(
                    entities,
                    {
                        "entity_id": entity_id,
                        "entity_type": FoodEntityType.SHOP.value,
                        "name": name,
                        "normalized_name": self._normalize_name(name),
                        "status": "candidate",
                        "candidate": True,
                        "evidence_refs": list(refs),
                        "raw_comment_refs": list(refs),
                        "dishes": list(dishes),
                        "source": "model_critic",
                        **({"provider_id": provider_id} if provider_id else {}),
                    },
                )
        if not claim_text:
            return
        sentiment = self._normalize_sentiment(row)
        claim_type = self._model_claim_type(row, sentiment)
        claim_id = self._stable_id("claim", "model", *refs, claim_type, claim_text)
        attributes = {
            "claim_type": claim_type,
            "source": "model_critic",
            "operation": "adaptive.critic",
            "mentioned_shops": [name] if name else [],
            "mentioned_dishes": list(dishes),
            "sentiment": sentiment,
            "confidence": row.get("confidence"),
            "model_finding": True,
        }
        claims[claim_id] = InsightClaim(
            claim_id=claim_id,
            text=claim_text,
            evidence_refs=refs,
            attributes=cast(ContractPayload, attributes),
        )

    def _merge_model_controversy(
        self,
        row: Mapping[str, Any],
        *,
        index: int,
        controversies: dict[str, dict[str, Any]],
        evidence_refs: set[str],
        gaps: dict[tuple[str, str, str], ResearchGap],
    ) -> None:
        refs = self.string_values(
            row.get("evidence_refs", row.get("evidence_ref", row.get("refs")))
        )
        if not refs:
            self._add_model_gap(gaps, index, "controversy")
            return
        name = self._first_string(
            row,
            "entity_name",
            "shop_name",
            "entity",
            "name",
        ) or "unknown"
        kind = self._first_string(row, "kind", "controversy_kind", "type") or FoodControversyKind.EXPLICIT.value
        description = self._first_string(row, "description", "claim", "text", "summary") or "model identified an unresolved disagreement"
        entity_id = self._entity_id(FoodEntityType.SHOP.value, name) if name != "unknown" else ""
        controversy_id = self._stable_id("controversy", "model", entity_id, kind, description, *refs)
        controversies[controversy_id] = {
            "controversy_id": controversy_id,
            "entity_id": entity_id,
            "entity": name,
            "kind": kind,
            "status": self._first_string(row, "status") or "unresolved",
            "description": description,
            "evidence_refs": list(refs),
            "source": "model_critic",
        }
        evidence_refs.update(refs)

    @staticmethod
    def _add_model_gap(
        gaps: dict[tuple[str, str, str], ResearchGap], index: int, kind: str
    ) -> None:
        gap = ResearchGap(
            source="adaptive",
            operation="critic",
            code="uncited_model_finding",
            message=f"critic {kind} did not cite an evidence reference",
            retryable=False,
            details={"finding_index": index, "finding_kind": kind},
        )
        gaps.setdefault((gap.source, gap.operation, gap.code), gap)

    @staticmethod
    def _model_claim_type(row: Mapping[str, Any], sentiment: str) -> str:
        explicit = row.get("claim_type", row.get("kind", row.get("type")))
        if isinstance(explicit, str) and explicit in {item.value for item in FoodClaimType}:
            return explicit
        if sentiment == "negative":
            return FoodClaimType.COMPLAINT.value
        if sentiment == "positive":
            return FoodClaimType.RECOMMENDATION.value
        return FoodClaimType.EXPERIENCE.value

    # Descriptive aliases make the adapter easy to inject into differing
    # shared-loop naming conventions without duplicating semantics.
    adapt = adapt_observation
    to_standard = adapt_observation
    normalize_observation = adapt_observation

    def next_actions(
        self,
        observation: FoodAdaptationResult
        | ObservationEnvelope
        | SourceEnvelope
        | Mapping[str, Any],
        *,
        run_id: str = "run",
        existing_action_ids: Sequence[str] = (),
        max_actions: int | None = None,
    ) -> tuple[CapabilityAction, ...]:
        """Emit only work justified by current gaps, controversies, or candidates."""

        result = (
            observation
            if isinstance(observation, FoodAdaptationResult)
            else self.adapt_observation(observation)
        )
        existing = set(existing_action_ids)
        actions: list[CapabilityAction] = []
        unresolved = sorted(
            result.unresolved_controversies,
            key=lambda item: (
                str(item.get("entity_id") or item.get("entity") or ""),
                str(item.get("controversy_id") or ""),
            ),
        )
        for controversy in unresolved:
            entity_id = str(controversy.get("entity_id") or "")
            entity_name = str(controversy.get("entity") or controversy.get("name") or entity_id)
            refs = self._string_tuple(controversy.get("evidence_refs"))
            query = f"{entity_name} 真实评价 争议 避雷".strip()
            note_ids = self._note_ids_from_refs(refs)
            direct_note_id = self._first_string(controversy, "note_id", "noteId")
            if direct_note_id and direct_note_id not in note_ids:
                note_ids = (*note_ids, direct_note_id)
            contexts = {
                "controversy_id": str(controversy.get("controversy_id") or ""),
                "entity_id": entity_id,
                "entity": entity_name,
                "query": query,
                "evidence_refs": list(refs),
                "depth": "targeted",
            }
            if note_ids:
                action_specs = tuple(
                    (
                        "comments.search",
                        self._schema_arguments(
                            "comments.search",
                            {
                                "note_id": note_id,
                                "max_comments": min(
                                    100,
                                    max(1, self.comment_deep_fetch.max_comments_per_note),
                                ),
                                "include_replies": self.comment_deep_fetch.include_replies,
                            },
                        ),
                        {**contexts, "note_id": note_id},
                        "resolve an unresolved Food controversy with primary XHS comments",
                    )
                    for note_id in note_ids
                )
            else:
                action_specs = (
                    (
                        "notes.search",
                        self._schema_arguments(
                            "notes.search",
                            {
                                "query": query,
                                "count": 3,
                                "sort_type": "most_comments",
                                "include_details": True,
                                "include_comments": True,
                                "max_comments": min(
                                    60,
                                    max(0, self.comment_deep_fetch.max_comments_per_note),
                                ),
                            },
                        ),
                        contexts,
                        "find XHS notes that can resolve an unresolved Food controversy",
                    ),
                )
            for capability, arguments, metadata_context, reason in action_specs:
                action = self._action(
                    run_id=run_id,
                    capability=capability,
                    kind=PlanActionKind.SEARCH,
                    arguments=arguments,
                    reason=reason,
                    priority=100,
                    evidence_refs=refs,
                    entity_id=entity_id or None,
                    source="xhs",
                    metadata={
                        "trigger": "unresolved_controversy",
                        "context": metadata_context,
                    },
                )
                if action.action_id not in existing:
                    actions.append(action)

        profiles_by_entity = {
            str(entity.get("entity_id")): entity
            for entity in result.entities
            if entity.get("entity_type") == FoodEntityType.SHOP.value
        }
        has_comment_candidates = any(
            bool(e.get("candidate", False)) for e in profiles_by_entity.values()
        )
        ranked_entity_ids = sorted(
            profiles_by_entity,
            key=lambda eid: (
                -(1 if profiles_by_entity[eid].get("source") == "model_critic" else 0),
                -len(profiles_by_entity[eid].get("raw_comment_refs") or ()),
                -len(profiles_by_entity[eid].get("evidence_refs") or ()),
                eid,
            ),
        )
        detail_candidate_count = 0
        for entity_id in ranked_entity_ids:
            entity = profiles_by_entity[entity_id]
            if entity.get("rejected") or entity.get("status") == "rejected":
                continue
            is_cand = bool(entity.get("candidate", False))
            if not is_cand:
                if has_comment_candidates or detail_candidate_count >= 5:
                    continue
            if entity.get("status") == "enriched" or entity_id in {
                str(profile.get("entity_id")) for profile in result.profiles
            }:
                continue
            detail_candidate_count += 1
            if detail_candidate_count > 8:
                break
            name = str(entity.get("name") or entity_id)
            refs = self._string_tuple(entity.get("evidence_refs"))
            provider_id = self._provider_id(entity)
            if provider_id:
                capability = "places.detail"
                kind = PlanActionKind.VERIFY
                arguments: dict[str, JsonValue] = self._schema_arguments(
                    capability,
                    {"shop_id": provider_id},
                )
                reason = (
                    "hydrate authoritative store photos, price, rating, address, "
                    "hours, and signature dishes from Dianping"
                )
                trigger = "candidate_entity"
            else:
                # A comment name is not a Dianping identity.  Resolve it with
                # search first; detail requires a provider id in most MCP
                # schemas and must never receive a guessed id.
                capability = "places.search"
                kind = PlanActionKind.SEARCH
                search_params: dict[str, Any] = {"keyword": name}
                city_val = entity.get("city") or (entity.get("structured_fields") or {}).get("city")
                if city_val:
                    search_params["city"] = city_val
                arguments = self._schema_arguments(capability, search_params)
                reason = "resolve XHS-comment-discovered shop on Dianping to fetch authoritative store details"
                trigger = "candidate_entity_lookup"
            action = self._action(
                run_id=run_id,
                capability=capability,
                kind=kind,
                arguments=arguments,
                reason=reason,
                priority=80,
                evidence_refs=refs,
                entity_id=entity_id,
                source="dianping",
                metadata={
                    "trigger": trigger,
                    "context": {
                        "entity_id": entity_id,
                        "entity": name,
                        "provider_id": provider_id,
                        "stage": "detail" if provider_id else "search",
                        "source_priority": "secondary",
                    },
                },
            )
            if action.action_id not in existing:
                actions.append(action)

        if any(gap.retryable for gap in result.gaps):
            # A missing profile is already represented by the targeted
            # ``places.detail`` action above.  It must not also fan out an
            # unrelated generic comment retry.
            retryable_gaps = tuple(
                gap for gap in result.gaps if gap.code != "candidate_profile_missing"
            )
            for gap in retryable_gaps:
                details = gap.details
                capability, source = self._retry_target(gap)
                entity_id = self._first_string(details, "entity_id")
                retry_spec = self._retry_arguments(capability, details)
                if retry_spec is None:
                    # A required provider identity is absent.  Keep the gap
                    # actionable for a later reducer turn, but never create
                    # an action that the MCP schema cannot accept.
                    continue
                capability, arguments = retry_spec
                if capability.startswith("places.") or capability == "reviews.search":
                    source = "dianping"
                else:
                    source = "xhs"
                refs = tuple(
                    ref
                    for ref in self._string_tuple(details.get("evidence_refs"))
                )
                action = self._action(
                    run_id=run_id,
                    capability=capability,
                    kind=PlanActionKind.SEARCH,
                    arguments=arguments,
                    reason="recover retryable Food observation coverage gap",
                    priority=90,
                    evidence_refs=refs,
                    entity_id=entity_id,
                    source=source,
                    metadata={
                        "trigger": "retryable_gap",
                        "gap_code": gap.code,
                        "continuation": True,
                        "context": dict(details),
                    },
                )
                if action.action_id not in existing:
                    actions.append(action)

        actions.sort(key=lambda item: (-item.priority, item.action_id))
        if max_actions is not None:
            return tuple(actions[: max(0, max_actions)])
        return tuple(actions)

    plan_follow_up = next_actions
    follow_up_actions = next_actions
    actions_for = next_actions

    def evaluate_stop(
        self,
        observation: FoodAdaptationResult | ObservationEnvelope | SourceEnvelope | Mapping[str, Any],
        *,
        run_id: str = "run",
        existing_action_ids: Sequence[str] = (),
    ) -> FoodStopDecision:
        result = (
            observation
            if isinstance(observation, FoodAdaptationResult)
            else self.adapt_observation(observation)
        )
        actions = self.next_actions(
            result,
            run_id=run_id,
            existing_action_ids=existing_action_ids,
        )
        rules = self.stopping_rules
        if rules.stop_when_no_candidate and result.coverage.candidate_entity_count == 0:
            return FoodStopDecision(True, "no candidate entity was observed", result.coverage, actions)
        if result.coverage.meets(rules.coverage) and not actions:
            return FoodStopDecision(True, "Food coverage thresholds met", result.coverage, actions)
        if rules.stop_when_no_actionable_gap and not actions and not result.gaps:
            return FoodStopDecision(
                True,
                "no unresolved controversy, candidate, or coverage gap remains",
                result.coverage,
                actions,
            )
        return FoodStopDecision(False, "additional evidence is actionable", result.coverage, actions)

    should_stop = evaluate_stop
    stopping_decision = evaluate_stop

    def _coerce_observations(
        self,
        value: ObservationEnvelope | SourceEnvelope | Mapping[str, Any] | Iterable[Any],
    ) -> tuple[ObservationEnvelope, ...]:
        if isinstance(value, (ObservationEnvelope, AdaptiveObservationEnvelope, SourceEnvelope, Mapping)):
            return (ObservationEnvelope.coerce(value),)
        return tuple(ObservationEnvelope.coerce(item) for item in value)

    @staticmethod
    def _is_comment_observation(envelope: ObservationEnvelope) -> bool:
        operation = envelope.operation.casefold()
        return (envelope.source or "").casefold() in {"xhs", "xiaohongshu", "xhs_pc"} and (
            "comment" in operation or "review" in operation
        )

    @staticmethod
    def _is_profile_observation(envelope: ObservationEnvelope) -> bool:
        operation = envelope.operation.casefold()
        source = (envelope.source or "").casefold()
        if source not in {"dianping", "dp"}:
            return False
        # A place search is an identity-discovery phase.  Treating its rows as
        # complete profiles suppresses the required detail fetch and loses the
        # distinction between a search hit and a hydrated shop record.
        return operation in {
            "places.detail",
            "reviews.search",
            "place.detail",
            "shop.profile",
            "places.profile",
        }

    @staticmethod
    def _is_place_search_observation(envelope: ObservationEnvelope) -> bool:
        return (
            (envelope.source or "").casefold() in {"dianping", "dp"}
            and envelope.operation.casefold() == "places.search"
        )

    @staticmethod
    def _nested_comment_items(envelope: ObservationEnvelope) -> tuple[Mapping[str, Any], ...]:
        """Expose comments embedded in XHS note search/detail result rows."""

        operation = envelope.operation.casefold()
        if (envelope.source or "").casefold() not in {"xhs", "xiaohongshu", "xhs_pc"}:
            return ()
        if not operation.startswith("notes."):
            return ()
        # Read each compatibility view independently.  Passing a list of
        # views to the provider shape adapter treats it as an opaque payload
        # and loses comments when raw_payload is absent.
        values: list[Any] = [envelope.data, envelope.items]
        if envelope.raw_payload is not None:
            values.append(envelope.raw_payload)
        rows: list[Mapping[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for value in values:
            for row in provider_comment_items(value, operation=operation):
                comment_id = next(
                    (
                        _scalar_text(row.get(key))
                        for key in ("comment_id", "commentId", "id", "external_id")
                        if _scalar_text(row.get(key)) is not None
                    ),
                    None,
                )
                note_id = next(
                    (
                        _scalar_text(row.get(key))
                        for key in ("note_id", "noteId", "document_id", "documentId")
                        if _scalar_text(row.get(key)) is not None
                    ),
                    "",
                )
                identity = (note_id, comment_id or json.dumps(_json_compatible(row), sort_keys=True, default=str))
                if identity in seen:
                    continue
                seen.add(identity)
                rows.append(row)
        return tuple(rows)

    @staticmethod
    def _profile_items(envelope: ObservationEnvelope) -> tuple[Mapping[str, Any], ...] | tuple[JsonValue, ...]:
        """Use ``shop`` for Dianping review profiles and retain review rows."""

        if envelope.operation.casefold() != "reviews.search":
            return envelope.items
        payload = _unwrap_mcp_payload(envelope.data)
        if not isinstance(payload, Mapping):
            payload = _unwrap_mcp_payload(envelope.raw_payload)
        shops = _provider_shop_items(payload)
        if not shops:
            # A review response may carry only review rows; the requested shop
            # identity is then available on the action metadata rather than in
            # the provider body.  Keep that identity so review-stage evidence
            # can still be attached to the correct profile.
            shop_id = next(
                (
                    _scalar_text(envelope.metadata.get(key))
                    for key in ("provider_id", "shop_id", "place_id")
                    if _scalar_text(envelope.metadata.get(key)) is not None
                ),
                None,
            )
            if shop_id:
                shops = ({
                    "shop_id": shop_id,
                    "name": next(
                        (
                            _scalar_text(envelope.metadata.get(key))
                            for key in ("entity_name", "shop_name", "name")
                            if _scalar_text(envelope.metadata.get(key)) is not None
                        ),
                        shop_id,
                    ),
                },)
        if not shops:
            return ()
        review_items = provider_items(payload, operation="reviews.search")
        profiles: list[Mapping[str, Any]] = []
        for shop in shops:
            profile = dict(shop)
            if review_items:
                profile["review_items"] = list(review_items)
            if isinstance(payload, Mapping):
                if payload.get("completeness") is not None:
                    profile["review_completeness"] = payload["completeness"]
                for key in (
                    "pagination",
                    "available_filters",
                    "record_count",
                    "result_count",
                    "split_tips",
                    "protocol",
                ):
                    if payload.get(key) is not None:
                        profile[f"review_{key}"] = payload[key]
            profiles.append(profile)
        return tuple(profiles)

    @staticmethod
    def _expected_count(envelope: ObservationEnvelope) -> int:
        if envelope.expected_count is not None:
            return envelope.expected_count
        for container in (envelope.metadata, envelope.provenance):
            for key in ("expected_count", "comment_expected_count", "total", "count"):
                value = container.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    return value
        return len(envelope.items) if envelope.completeness == "complete" else max(len(envelope.items), 1)

    @staticmethod
    def _comment_ref(source: str, note_id: str, comment_id: str) -> str:
        if source.casefold() in {"xhs", "xiaohongshu", "xhs_pc"}:
            return f"xhs:note:{note_id}:comment:{comment_id}"
        return f"{source}:comment:{comment_id}"

    def _extract_comment(
        self,
        envelope: ObservationEnvelope,
        item: Mapping[str, Any],
        claims: Mapping[str, InsightClaim],
        entities: Mapping[str, dict[str, Any]],
        sentiment_by_entity: dict[str, dict[str, set[str]]],
    ) -> tuple[tuple[InsightClaim, ...], tuple[dict[str, JsonValue], ...]]:
        del claims, entities
        comment_id = self._first_string(item, "comment_id", "commentId", "id", "external_id")
        note_id = self._first_string(
            item,
            "note_id",
            "noteId",
            "document_id",
            "documentId",
        ) or self._first_string(envelope.metadata, "note_id", "noteId")
        if not comment_id:
            comment_id = self._digest_id(item)
        if not note_id:
            note_id = "unknown"
        explicit_ref = self._first_string(item, "evidence_ref", "comment_ref", "ref")
        evidence_ref = explicit_ref or self._comment_ref(envelope.source, note_id, comment_id)
        text = self._first_string(item, "text", "content", "comment", "body", "title", "summary", "desc") or ""
        desc_extra = self._first_string(item, "desc", "summary") or ""
        full_text_for_dishes = (
            f"{text}\n{desc_extra}".strip()
            if desc_extra and desc_extra not in text
            else text
        )
        sentiment = self._normalize_sentiment(item)
        correction = bool(item.get("is_correction", item.get("correction", False)))
        shops = self.string_values(
            item.get("mentioned_shops", item.get("shop_mentions", item.get("shops")))
        )
        direct_shop = self._first_string(item, "shop_name", "restaurant", "entity_name")
        if direct_shop:
            shops = tuple(dict.fromkeys((*shops, direct_shop)))
        if not shops and full_text_for_dishes:
            discovered_shops = self._extract_shops_from_text(full_text_for_dishes)
            if discovered_shops:
                shops = discovered_shops
        dishes = self.string_values(
            item.get("mentioned_dishes", item.get("dish_mentions", item.get("dishes")))
        )
        if not dishes and full_text_for_dishes:
            dishes = self.extract_dishes_from_text(full_text_for_dishes)
        payload_ref = self._item_payload_ref(item, envelope)
        claim_rows = item.get("claims")
        claim_inputs = claim_rows if isinstance(claim_rows, (list, tuple)) else ()
        extracted_claims: list[InsightClaim] = []
        for raw_claim in claim_inputs:
            if isinstance(raw_claim, Mapping):
                claim_text = self._first_string(raw_claim, "text", "claim", "content") or text
                claim_type = self._first_string(raw_claim, "claim_type", "type") or self._claim_type(
                    item, sentiment
                )
                claim_id = self._first_string(raw_claim, "claim_id", "id")
                attributes = dict(raw_claim.get("attributes")) if isinstance(raw_claim.get("attributes"), Mapping) else {}
            else:
                claim_text = str(raw_claim).strip()
                claim_type = self._claim_type(item, sentiment)
                claim_id = None
                attributes = {}
            if not claim_text:
                continue
            stable_id = claim_id or self._stable_id("claim", evidence_ref, claim_type, claim_text)
            attributes.update(
                {
                    "claim_type": claim_type,
                    "source": envelope.source,
                    "operation": envelope.operation,
                    "note_id": note_id,
                    "comment_id": comment_id,
                    "raw_comment_ref": evidence_ref,
                    "provider_payload_ref": payload_ref,
                    "mentioned_shops": list(shops),
                    "mentioned_dishes": list(dishes),
                    "sentiment": sentiment,
                }
            )
            extracted_claims.append(
                InsightClaim(
                    claim_id=stable_id,
                    text=claim_text,
                    evidence_refs=(evidence_ref,),
                    attributes=cast(ContractPayload, attributes),
                )
            )
        if text and not extracted_claims:
            claim_type = self._claim_type(item, sentiment)
            extracted_claims.append(
                InsightClaim(
                    claim_id=self._stable_id("claim", evidence_ref, claim_type, text),
                    text=text,
                    evidence_refs=(evidence_ref,),
                    attributes=cast(
                        ContractPayload,
                        {
                            "claim_type": claim_type,
                            "source": envelope.source,
                            "operation": envelope.operation,
                            "note_id": note_id,
                            "comment_id": comment_id,
                            "raw_comment_ref": evidence_ref,
                            "provider_payload_ref": payload_ref,
                            "mentioned_shops": list(shops),
                            "mentioned_dishes": list(dishes),
                            "sentiment": sentiment,
                        },
                    ),
                )
            )
        for shop in shops:
            entity_id = self._entity_id(FoodEntityType.SHOP.value, shop)
            bucket = sentiment_by_entity[entity_id]
            if sentiment in {"positive", "negative"}:
                bucket[sentiment].add(evidence_ref)
            if correction:
                bucket["correction"].add(evidence_ref)
        output_entities: list[dict[str, JsonValue]] = []
        for shop in shops:
            output_entities.append(
                {
                    "entity_id": self._entity_id(FoodEntityType.SHOP.value, shop),
                    "entity_type": FoodEntityType.SHOP.value,
                    "name": shop,
                    "normalized_name": self._normalize_name(shop),
                    "status": "candidate",
                    "candidate": True,
                    "evidence_refs": [evidence_ref],
                    "raw_comment_refs": [evidence_ref],
                    "provider_payload_refs": [payload_ref] if payload_ref else [],
                    "dishes": list(dishes),
                }
            )
        for dish in dishes:
            output_entities.append(
                {
                    "entity_id": self._entity_id(FoodEntityType.DISH.value, dish),
                    "entity_type": FoodEntityType.DISH.value,
                    "name": dish,
                    "normalized_name": self._normalize_name(dish),
                    "status": "candidate",
                    "candidate": True,
                    "evidence_refs": [evidence_ref],
                    "raw_comment_refs": [evidence_ref],
                    "provider_payload_refs": [payload_ref] if payload_ref else [],
                }
            )
        return tuple(extracted_claims), tuple(output_entities)

    def _extract_explicit_controversies(
        self,
        envelope: ObservationEnvelope,
        item: Mapping[str, Any],
        controversies: dict[str, dict[str, Any]],
        provider_payload_refs: Sequence[str],
    ) -> None:
        raw = item.get(
            "unresolved_controversies",
            item.get("controversies", item.get("controversy")),
        )
        values = raw if isinstance(raw, (list, tuple)) else (raw,) if raw is not None else ()
        comment_id = self._first_string(item, "comment_id", "commentId", "id") or self._digest_id(item)
        note_id = self._first_string(item, "note_id", "noteId") or "unknown"
        evidence_ref = self._first_string(item, "evidence_ref", "comment_ref", "ref") or self._comment_ref(
            envelope.source, note_id, comment_id
        )
        for value in values:
            if isinstance(value, Mapping):
                entity = self._first_string(value, "entity", "entity_name", "shop_name", "name") or "unknown"
                kind = self._first_string(value, "kind", "type") or FoodControversyKind.EXPLICIT.value
                status = self._first_string(value, "status") or "unresolved"
                refs = self.string_values(value.get("evidence_refs", value.get("refs")))
                description = self._first_string(value, "description", "text", "claim") or ""
            else:
                entity = "unknown"
                kind = FoodControversyKind.EXPLICIT.value
                status = "unresolved"
                refs = ()
                description = str(value).strip()
            refs = tuple(dict.fromkeys((*refs, evidence_ref)))
            entity_id = self._entity_id(FoodEntityType.SHOP.value, entity) if entity != "unknown" else ""
            controversy_id = self._stable_id("controversy", entity_id, kind, description, *refs)
            controversies[controversy_id] = {
                "controversy_id": controversy_id,
                "entity_id": entity_id,
                "entity": entity,
                "kind": kind,
                "status": status,
                "description": description,
                "evidence_refs": list(refs),
                "raw_comment_refs": [evidence_ref],
                "provider_payload_refs": list(provider_payload_refs),
            }

    def _derive_controversies(
        self,
        sentiment_by_entity: Mapping[str, Mapping[str, set[str]]],
        entities: Mapping[str, dict[str, Any]],
        controversies: dict[str, dict[str, Any]],
    ) -> None:
        for entity_id, signals in sentiment_by_entity.items():
            if not (
                (signals.get("positive") and signals.get("negative"))
                or signals.get("correction")
            ):
                continue
            entity = entities.get(entity_id, {})
            kind = (
                FoodControversyKind.CORRECTION.value
                if signals.get("correction")
                else FoodControversyKind.MIXED_SENTIMENT.value
            )
            refs = tuple(
                sorted(
                    set(signals.get("positive", set()))
                    | set(signals.get("negative", set()))
                    | set(signals.get("correction", set()))
                )
            )
            controversy_id = self._stable_id("controversy", entity_id, kind, *refs)
            controversies.setdefault(
                controversy_id,
                {
                    "controversy_id": controversy_id,
                    "entity_id": entity_id,
                    "entity": str(entity.get("name") or entity_id),
                    "kind": kind,
                    "status": "unresolved",
                    "evidence_refs": list(refs),
                    "positive_evidence_refs": sorted(signals.get("positive", set())),
                    "negative_evidence_refs": sorted(signals.get("negative", set())),
                    "correction_evidence_refs": sorted(signals.get("correction", set())),
                },
            )

    def _extract_place_search_entity(
        self,
        envelope: ObservationEnvelope,
        item: Mapping[str, Any],
    ) -> dict[str, JsonValue]:
        """Project one Dianping search hit as identity evidence only.

        Search cards may contain useful provider fields, but they are not a
        substitute for a detail page.  Keep the hit attached to the
        name-based Food entity and expose its provider identity so the next
        planning turn can issue ``places.detail`` with a real ``shop_id``.
        """

        provider_id = self._provider_id(item)
        name = self._first_string(
            item,
            "name",
            "shop_name",
            "restaurant_name",
            "title",
        )
        if not name:
            name = self._first_string(envelope.metadata, "entity_name", "shop_name", "name")
        if not name:
            name = provider_id or "unknown"
        entity_id = self._entity_id(FoodEntityType.SHOP.value, name)
        search_ref = f"{envelope.source}:search:{provider_id or self._normalize_name(name)}"
        result: dict[str, JsonValue] = {
            "entity_id": entity_id,
            "entity_type": FoodEntityType.SHOP.value,
            "name": name,
            "normalized_name": self._normalize_name(name),
            "status": "identified" if provider_id else "discovered",
            "candidate": False,
            "evidence_refs": [search_ref],
            "provider_payload_refs": list(envelope.payload_refs),
            "source": envelope.source,
            "operation": envelope.operation,
            "stage": "search",
            "structured_fields": cast(JsonValue, dict(item)),
        }
        if provider_id:
            result["provider_id"] = provider_id
            result["provider_refs"] = {"dianping": provider_id}
        return result

    @staticmethod
    def is_valid_shop_media_url(url: str) -> bool:
        """Filter out UI icons, avatars, badges, QR codes, and data URIs from scraped shop media."""
        if not isinstance(url, str):
            return False
        trimmed = url.strip()
        if not trimmed.startswith(("http://", "https://")):
            return False
        lowered = trimmed.casefold()
        blocked_tokens = (
            ".svg",
            "travelcube/",
            "codeman/",
            "cippiccenter/",
            "/gpa/",
            "userheadpic",
            "avatar",
            "favicon",
            "logo",
            "badge",
            "emoji",
            "blank.gif",
            "1x1",
        )
        return not any(tok in lowered for tok in blocked_tokens)

    @staticmethod
    def media_url_dedup_key(url: str) -> str:
        """Canonicalize CDN photo URLs across http/https, query strings, and WebP resize suffixes."""
        raw = url.strip()
        raw = re.sub(r'^https?://', '', raw, flags=re.IGNORECASE)
        raw = raw.split('?', 1)[0].split('#', 1)[0]
        raw = raw.split('!', 1)[0].split('@', 1)[0]
        return raw.casefold()

    @classmethod
    def clean_media_urls(cls, *sources: Any) -> list[str]:
        """Extract deduplicated valid HTTP(S) food/shop photo URLs from strings, lists, or image dicts."""
        collected: list[str] = []
        seen: set[str] = set()

        def _push(candidate: Any) -> None:
            if isinstance(candidate, str):
                if cls.is_valid_shop_media_url(candidate):
                    u = candidate.strip()
                    key = cls.media_url_dedup_key(u)
                    if key not in seen:
                        seen.add(key)
                        collected.append(u)
            elif isinstance(candidate, Mapping):
                for k in ("large_url", "url", "url_default", "thumbnail_url", "image_url", "src"):
                    val = candidate.get(k)
                    if isinstance(val, str) and cls.is_valid_shop_media_url(val):
                        u = val.strip()
                        key = cls.media_url_dedup_key(u)
                        if key not in seen:
                            seen.add(key)
                            collected.append(u)
                        break
            elif isinstance(candidate, (list, tuple)):
                for sub in candidate:
                    _push(sub)

        for src in sources:
            _push(src)
        return collected

    def _extract_profile(
        self,
        envelope: ObservationEnvelope,
        item: Mapping[str, Any],
        entities: Mapping[str, dict[str, Any]],
    ) -> dict[str, JsonValue]:
        provider_id = self._first_string(
            item,
            "provider_id",
            "shop_id",
            "place_id",
            "id",
            "external_id",
        ) or self._first_string(envelope.metadata, "provider_id", "shop_id", "place_id")
        name = self._first_string(item, "name", "shop_name", "restaurant_name")
        if not name:
            name = self._first_string(envelope.metadata, "entity_name", "shop_name", "name")
        matched_search_fields: Mapping[str, Any] = {}
        if provider_id:
            # Detail/review payloads often omit the shop name or rating/price
            # already present on the preceding search card. Match by retained
            # provider identity so the hydrated profile enriches the original
            # name-based Food entity without losing search-card facts.
            for entity in entities.values():
                ent_pid = str(entity.get("provider_id") or "")
                provider_refs = entity.get("provider_refs")
                ref_pid = (
                    str(provider_refs.get("dianping") or provider_refs.get("dp") or "")
                    if isinstance(provider_refs, Mapping)
                    else ""
                )
                if provider_id in {ent_pid, ref_pid}:
                    if not name:
                        name = self._first_string(entity, "name")
                    sf = entity.get("structured_fields")
                    if isinstance(sf, Mapping) and sf:
                        matched_search_fields = sf
                    if name:
                        break
        name = name or "unknown"
        # Entity identity is canonicalized by the public shop name so a
        # profile returned later with a provider-specific id enriches the same
        # candidate entity.  Keep that provider id as provenance instead of
        # allowing connector identity to replace domain identity.
        entity_id = self._entity_id(FoodEntityType.SHOP.value, name)
        if not matched_search_fields and entity_id in entities:
            sf = entities[entity_id].get("structured_fields")
            if isinstance(sf, Mapping):
                matched_search_fields = sf

        fields: dict[str, JsonValue] = {}
        for key in self.shop_fields:
            if key in matched_search_fields and not _is_empty_value(matched_search_fields[key]):
                fields[key] = cast(JsonValue, matched_search_fields[key])
        for key in self.shop_fields:
            if key in item and not _is_empty_value(item[key]):
                fields[key] = cast(JsonValue, item[key])

        if not fields.get("opening_hours") and fields.get("business_hours"):
            fields["opening_hours"] = fields["business_hours"]

        review_rows = fields.get("review_items")
        review_image_sources: list[Any] = []
        review_dishes: list[str] = list(self.string_values(fields.get("recommended_dishes")))
        score_sums: dict[str, float] = {}
        score_counts: dict[str, int] = {}
        if isinstance(review_rows, list):
            for rev in review_rows:
                if not isinstance(rev, Mapping):
                    continue
                if rev.get("images"):
                    review_image_sources.append(rev.get("images"))
                for d in self.string_values(rev.get("recommended_dishes")):
                    if d not in review_dishes:
                        review_dishes.append(d)
                sb = rev.get("score_breakdown")
                if isinstance(sb, Mapping):
                    for sk, sv in sb.items():
                        if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                            score_sums[str(sk)] = score_sums.get(str(sk), 0.0) + float(sv)
                            score_counts[str(sk)] = score_counts.get(str(sk), 0) + 1

        cleaned_images = self.clean_media_urls(
            fields.get("image_url"),
            fields.get("images"),
            fields.get("photos"),
            *review_image_sources,
        )
        if cleaned_images:
            fields["images"] = cast(JsonValue, cleaned_images)
            if not fields.get("image_url") or not self.is_valid_shop_media_url(str(fields.get("image_url") or "")):
                fields["image_url"] = cleaned_images[0]
        if review_dishes:
            fields["recommended_dishes"] = cast(JsonValue, review_dishes)
        if not fields.get("score_breakdown") and score_sums:
            fields["score_breakdown"] = cast(
                JsonValue,
                {
                    k: round(score_sums[k] / score_counts[k], 1)
                    for k in score_sums
                    if score_counts.get(k)
                },
            )

        fields["name"] = name
        fields["entity_id"] = entity_id
        if provider_id:
            fields["provider_id"] = provider_id
            fields["provider_refs"] = {"dianping": provider_id}
        fields["source"] = envelope.source
        fields["operation"] = envelope.operation
        profile_stage = {
            "places.detail": "detail",
            "place.detail": "detail",
            "reviews.search": "reviews",
        }.get(envelope.operation.casefold(), "profile")
        fields["stage"] = profile_stage
        fields["profile_stage"] = profile_stage
        fields["stages"] = [profile_stage]
        fields["evidence_refs"] = [
            f"{envelope.source}:profile:{provider_id or self._normalize_name(name)}"
        ]
        fields["provider_payload_refs"] = list(envelope.payload_refs)
        fields["source_payload"] = cast(JsonValue, item.get("source_payload", item.get("raw_payload", item)))
        return cast(dict[str, JsonValue], fields)

    def _add_profile_gaps(
        self,
        profiles: Mapping[str, dict[str, JsonValue]],
        entities: Mapping[str, dict[str, Any]],
        gaps: dict[tuple[str, str, str], ResearchGap],
        envelopes: Sequence[ObservationEnvelope],
    ) -> None:
        profile_ids = set(profiles)
        for entity in entities.values():
            if entity.get("entity_type") != FoodEntityType.SHOP.value or not entity.get("candidate"):
                continue
            if str(entity.get("entity_id")) in profile_ids:
                continue
            envelope = next(
                (item for item in envelopes if self._is_comment_observation(item)),
                None,
            )
            if envelope is None:
                continue
            self._add_gap(
                gaps,
                ResearchGap(
                    source="dianping",
                    operation="places.detail",
                    code="candidate_profile_missing",
                    message="candidate shop has no secondary structured profile yet",
                    retryable=True,
                    details={
                        "entity_id": str(entity.get("entity_id")),
                        "shop_name": str(entity.get("name") or ""),
                        "evidence_refs": list(self._string_tuple(entity.get("evidence_refs"))),
                    },
                ),
            )

    def _append_envelope_gaps(
        self,
        envelope: ObservationEnvelope,
        gaps: dict[tuple[str, str, str], ResearchGap],
    ) -> None:
        if not envelope.success:
            self._add_gap(
                gaps,
                ResearchGap(
                    source=envelope.source,
                    operation=envelope.operation,
                    code=envelope.error_code or "provider_failure",
                    message=envelope.error_message or "provider observation failed",
                    retryable=True,
                    details={"provider_payload_refs": list(envelope.payload_refs)},
                ),
            )
        missing_cursor = bool(
            envelope.continuation.get("has_more_without_cursor")
            or envelope.metadata.get("has_more_without_cursor")
        )
        if envelope.completeness != "complete" or envelope.has_more or missing_cursor:
            self._add_gap(
                gaps,
                ResearchGap(
                    source=envelope.source,
                    operation=envelope.operation,
                    code=(
                        "continuation_missing_cursor"
                        if missing_cursor
                        else "partial_observation"
                        if envelope.completeness != "complete"
                        else "pagination_incomplete"
                    ),
                    message=(
                        "provider indicated more results but did not return a continuation cursor"
                        if missing_cursor
                        else "observation does not yet cover the source boundary"
                    ),
                    retryable=not missing_cursor,
                    details=self._continuation_details(envelope),
                ),
            )
        for warning in envelope.warnings:
            self._add_gap(
                gaps,
                ResearchGap(
                    source=envelope.source,
                    operation=envelope.operation,
                    code="provider_warning",
                    message=warning,
                    details={"provider_payload_refs": list(envelope.payload_refs)},
                ),
            )

    @staticmethod
    def _continuation_details(envelope: ObservationEnvelope) -> ContractPayload:
        """Copy provider continuation identity into a retryable gap.

        The next action must be able to continue the exact source stream.  A
        gap that only says ``partial`` is insufficient because it causes a
        cursor-capable connector to repeat page one and makes the resulting
        evidence look newer than it is.
        """

        details: dict[str, JsonValue] = {
            "source": envelope.source,
            "operation": envelope.operation,
            "cursor": envelope.cursor,
            "next_cursor": envelope.next_cursor,
            "has_more": envelope.has_more,
            "provider_payload_refs": list(envelope.payload_refs),
        }
        if envelope.continuation.get("has_more_without_cursor") or envelope.metadata.get(
            "has_more_without_cursor"
        ):
            details["has_more_without_cursor"] = True
        for container in (envelope.metadata, envelope.provenance):
            for key in (
                "entity_id",
                "entity",
                "note_id",
                "shop_id",
                "place_id",
                "provider_id",
                "keyword",
                "query",
                "page",
                "offset",
                "page_size",
                "expected_count",
            ):
                if key not in details:
                    value = _continuation_value(container.get(key))
                    if value is not None:
                        details[key] = value
        # The provider may not echo the original query/identity on a partial
        # page.  The scheduler keeps the semantic action in metadata; copy
        # only the public continuation fields needed to issue the next call.
        action = envelope.metadata.get("action")
        action_arguments = (
            action.get("arguments")
            if isinstance(action, Mapping)
            else None
        )
        if isinstance(action_arguments, Mapping):
            for key in (
                "entity_id",
                "entity",
                "note_id",
                "noteId",
                "shop_id",
                "shopId",
                "place_id",
                "placeId",
                "provider_id",
                "keyword",
                "query",
                "page",
                "offset",
                "sort",
                "review_filter",
                "tag_name",
                "max_comments",
            ):
                value = _continuation_value(action_arguments.get(key))
                if value is not None:
                    normalized_key = {
                        "noteId": "note_id",
                        "shopId": "shop_id",
                        "placeId": "place_id",
                        "provider_id": "shop_id",
                    }.get(key, key)
                    details.setdefault(normalized_key, value)
        for item in envelope.items:
            if not isinstance(item, Mapping):
                continue
            for key in (
                "entity_id",
                "entity",
                "note_id",
                "noteId",
                "shop_id",
                "shopId",
                "place_id",
                "placeId",
            ):
                value = _continuation_value(item.get(key))
                if value is not None:
                    normalized_key = {
                        "noteId": "note_id",
                        "shopId": "shop_id",
                        "placeId": "place_id",
                    }.get(key, key)
                    details.setdefault(normalized_key, value)
            if any(key in details for key in ("entity_id", "note_id", "shop_id", "place_id")):
                break
        # Dianping review pages carry the shop identity in a sibling ``shop``
        # object rather than on each review row.  Preserve it in continuation
        # metadata so the next page can use the provider's required key.
        for shop in _provider_shop_items(envelope.data or envelope.raw_payload):
            for key in ("shop_id", "shopId", "place_id", "placeId", "provider_id"):
                value = _continuation_value(shop.get(key))
                if value is not None:
                    details.setdefault(
                        {"shopId": "shop_id", "placeId": "place_id", "provider_id": "shop_id"}.get(
                            key, key
                        ),
                        value,
                    )
            if "shop_id" in details or "place_id" in details:
                break
        return cast(ContractPayload, details)

    @staticmethod
    def _note_ids_from_refs(refs: Sequence[str]) -> tuple[str, ...]:
        """Extract XHS note identities without treating arbitrary refs as ids."""

        pattern = re.compile(
            r"(?:^|[:/?&#])(?:note|note_id|noteid|document|document_id)"
            r"(?:[:=/?]|%3a)([^:/?&#]+)",
            re.IGNORECASE,
        )
        note_ids: list[str] = []
        for ref in refs:
            if not isinstance(ref, str):
                continue
            for match in pattern.finditer(ref.strip()):
                note_id = match.group(1).strip()
                if note_id.casefold() in {"unknown", "none", "null", "nil"}:
                    continue
                if note_id and note_id not in note_ids:
                    note_ids.append(note_id)
        return tuple(note_ids)

    _GENERIC_SHOP_NAMES = frozenset(
        {
            "海鲜大排档", "特色小吃", "火锅店", "烧烤店", "融合菜餐厅", "家常菜馆", "本地老店",
            "连岛的饭店", "景区的饭店", "附近的饭店", "周边的饭店", "路边的饭店", "门口的饭店",
            "市区的饭店", "海边的饭店", "当地的饭店", "连岛海鲜", "景区海鲜", "大众点评", "小红书",
            "家常菜", "特色菜", "招牌菜", "地方菜", "东北菜", "鲁菜", "川菜", "淮扬菜", "苏帮菜", "本帮菜", "湘菜",
            "青岛", "青岛美食", "青岛本地美食", "苏州", "苏州美食", "美食", "美食合集", "美食推荐",
            "啤酒屋", "网红餐厅", "网红店", "大排档", "老味道", "小吃部", "私房菜", "饭店", "餐厅", "酒家",
            "大院", "排档", "小院", "海鲜馆", "菜馆", "烧烤", "火锅", "烤肉", "水饺", "馄饨", "包子", "汤包",
            "小店", "破店", "好店", "名店", "宝藏店", "宝藏小店", "夫妻店", "路边摊", "苍蝇馆", "苍蝇馆子",
            "小饭馆", "小餐馆", "小面馆", "小菜馆", "老饭馆", "老面馆", "老菜馆", "快餐店", "面馆", "面庄", "老字号",
            "十年老店", "二十年老店", "三十年老店", "百年老店", "几十年老店", "多年老店", "手工馄饨", "手工水饺", "手工馄饨饺子",
            "砂锅馄饨", "皮蛋馄饨", "泡泡馄饨", "黄油烤肉", "天价烧烤", "韩国烤肉", "日式烧肉", "齐齐哈尔烤肉", "地摊火锅",
            "笔记", "日记", "周记", "游记", "印记", "标记", "忘记", "忘了记", "手工记", "要到居", "验券", "图一", "图二", "不会", "商业街", "步行街",
        }
    )
    _INVALID_TITLE_PATTERNS = re.compile(
        r'(?:不吃|必吃|后悔|攻略|合集|测评|指南|盘点|清单|排行|第[一二三四五六七八九十0-9]+名|'
        r'打卡地|推荐榜|必打卡|美食街|夜市|一条街|小吃街|探店记|美食荒漠|必点|避坑|到底是谁在|千万别去|别去|吃完会用一生怀念|'
        r'吃到了|吃到过|终于吃到|第一次吃|人生美式|人生烤肉|人生火锅|人生小店|极品穷鬼|穷鬼烤肉|穷鬼火锅|穷鬼套餐|'
        r'[一二三四五六七八九十0-9]+刷|好便宜|好好吃|巨好吃|超好吃|太好吃|香迷糊|馋哭|天花板|绝绝子|感谢|按头安利|谁懂|救命|'
        r'今天吃|吃了什么|吃什么|去哪吃|去哪儿|打工人|停车费|抹零|宝藏餐厅|日常分享)'
    )
    _AGE_OR_SIZE_GENERIC_SHOP_RE = re.compile(
        r'^(?:[一二三四五六七八九十百千万两几多0-9]+(?:个?月|年|十年|百年)|'
        r'本地|当地|社区|街边|路边|巷子|无名|正宗|地道|老式|传统|普通|一般|网红|宝藏)老店$|'
        r'^(?:[一二三四五六七八九十百千万两几多0-9]+(?:个?月|年|十年|百年))?'
        r'(?:本地|当地|社区|街边|路边|巷子|无名|正宗|地道|老式|传统|普通|一般|网红|宝藏)?'
        r'(?:小店|破店|好店|名店|网红店|宝藏店|夫妻店|路边摊|大排档|小饭馆|小餐馆|小面馆|小菜馆|'
        r'苍蝇馆|苍蝇馆子|老字号|私房菜馆?|家常菜馆?|快餐店|小吃店|早餐店|夜宵店|烧烤摊|烧烤店|火锅店)$'
    )
    _GENERIC_REGION_CATEGORY_RE = re.compile(
        r'^(?:苏州|虎丘|姑苏|吴中|相城|园区|苏州园区|工业园区|昆山|常熟|太仓|张家港|无锡|常州|南京|上海|杭州|宁波|温州|'
        r'徐州|东北|重庆|成都|四川|湖南|江西|安徽|河南|山东|新疆|潮汕|广东|台湾|兰州|沙县|淮南|云南|贵州|陕西|西北|'
        r'日式|韩式|美式|泰式|俄式|齐齐哈尔|延边|炭火|果木|烟熏|泥炉|街坊|'
        r'极品|穷鬼|宝藏|神仙|平价|便宜|自助|顶流|网红|超火|热门|好吃|超绝|绝美|人生|性价比|高性价比|top级?|TOP级?|'
        r'正宗|地道|手工|现包|现炒|特色|传统|本地|社区|街边|路边|老式|无名|一家|那家|这家|两家)+'
        r'(?:烧烤|烧肉|火锅|烤肉|面馆|面庄|拉面|菜馆|饭店|餐厅|小吃|小吃部|馄饨|水饺|饺子|馄饨饺子|汤包|包子|'
        r'麻辣烫|大排档|排档|私房菜|家常菜|湘菜馆?|川菜馆?|本帮菜|苏帮菜|鲁菜馆?|东北菜)$'
    )
    _CONVERSATIONAL_CLAUSE_NOISE_RE = re.compile(
        r'(?:上的|里的|边的|口的|旁的|对面的|附近的|周边的|这边的|那边的|一家的|那家的|这家的|'
        r'或者|还是|只有|没有|全是|都是|不算|不能算|算不上|其实|从来不|自己搜|看着就|道道有|每次|相互|就在|开在|'
        r'附近能有|周边能有|附近有|怎么会有|为什么|到底有没有|有没有|能有|是朋友|味道都|吃去吧|'
        r'想吃|爱吃|哪有|哪里有|哪家|天价|刷到几次|刷到过|之前看见|看见一家|新开了个|里面停了|停了一辆|大大小小|'
        r'是我比较喜欢|是我吃|看了好多|破坏了|外卖点过|多收钱|喝到半夜|只能到店|太远了|'
        r'搜了一下|搜苏州|请问|宝宝是|只推荐|这一家|也不是|很么|一直会|会记|之前是|之前这家|以前是|啥这|怎么这)'
    )
    _NON_SHOP_LANDMARK_RE = re.compile(
        r'(?:教堂|博物馆|广场|公园|海水浴场|世博园|景区|景点|火车站|机场|学校|大学|医院|地铁站|公交站|'
        r'天主教堂|基督教堂|栈桥|八大关|奥帆中心|五四广场|红绿灯|十字路口|停车场|售票处|游客中心)$|'
        r'(?:花园|雅苑|新村|小区|公寓|大厦|写字楼|锦苑|佳苑|名苑|华庭|景苑|公馆|'
        r'万象天地|万象城|苏州中心|大悦城|龙湖天街|天街|吾悦广场|印象城|久光百货|美罗百货|新光天地|诚品生活|比斯特|'
        r'园区|工业园|科技园|产业园|创业园|软件园|创意园|植物园|动物园|游乐园|生态园|文化园|博览园|校园|家园|庄园|果园|茶园)$|'
        r'^(?:苏州|虎丘|姑苏|吴中|相城|昆山|常熟|无锡|常州|南京|上海|杭州|北京|青岛|连云港)园$'
    )
    _LEADING_CITY_PREFIX_RE = re.compile(
        r'^(?:苏州市?|常熟市?|昆山市?|太仓市?|张家港市?|无锡市?|姑苏区?|虎丘区?|吴中区?|相城区?|苏州工业园区|工业园区|苏州园区|园区)'
    )
    _LEADING_ROAD_PREFIX_RE = re.compile(
        r'^(?:观前街|平江路|山塘街|十全街|学士街|学士路|景德路|南新路|干将路|人民路|狮山路|淮海街|[\u4e00-\u9fa5]{2,4}(?:路|街|巷|大道))'
    )
    _CLAUSE_SPLIT_RE = re.compile(
        r'[，。！？；、,\.!?;:\n\r\t/｜|～~]+'
        r'|(?<=[\u4e00-\u9fa5A-Za-z0-9])(?:或者|还是|以及|还有|再去|然后再去|必冲|必打卡|闭眼冲|强烈推荐|强推|推荐去|或|和|跟|与)(?=[\u4e00-\u9fa5A-Za-z0-9])'
    )
    _SPATIAL_PREFIX_STRIP_RE = re.compile(
        r'^.*?(?:路|街|巷|弄|市|桥|门|口|园|苑|村|区|站|场|楼|灯|角|头|底|南|北|东|西|中)'
        r'(?:口|上|里|边|旁|内|外|南|北|东|西|端|头|底|边上|口上|对面|附近|周边|这边|那边)*'
        r'(?:的(?:一家|那家|这家|两家|个|家)?|(?<=这边)|(?<=那边)|(?<=对面)|(?<=附近)|(?<=门口))'
    )
    _SPATIAL_ANCHOR_BRAND_RE = re.compile(
        r'(?:路|街|巷|弄|市|桥|门)(?:上|里|边|口|旁|边上|口上|对面)?的([A-Za-z0-9\u4e00-\u9fa5·]{2,10})'
    )
    _COPULA_ATTRIB_PREFIX_RE = re.compile(
        r'^.*?(?:知道是|肯定是|绝对是|好像是|应该是|大概是|八成是|就是|像是|名叫|叫作|叫做|名字叫|'
        r'评论区(?:也有网友)?说|网友说|有人说|朋友说|博主说|好像|感觉是|觉得是)'
    )
    _COPULA_BRAND_RE = re.compile(
        r'(?:知道是|肯定是|绝对是|好像是|应该是|就是|名叫|叫作|叫做|名字叫|网友说)([A-Za-z0-9\u4e00-\u9fa5·]{2,10})'
    )
    _KNOWN_DISH_NOUN_RE = re.compile(
        r'(?:厚切猪五花|黑猪五花肉|精品五花肉|厚切五花肉|猪五花|五花肉|秘制牛排卷|菠萝牛排|果味牛排|牛排卷|雪花牛肉|安格斯牛肉|'
        r'牛肋条|牛上脑|厚切牛舌|薄切牛舌|牛舌|护心肉|牛横膈膜|横膈膜|秘制肥牛|口蘑虾滑|虾滑|猪颈肉|松板肉|无骨鸡爪|鸡腿肉|'
        r'炭烤活鳗|烤活鳗|活鳗鱼|烤鳗鱼|蒲烧鳗鱼|芝士玉米|芝士红薯|芝士年糕|现熬南瓜粥|南瓜粥|海鲜葱饼|泡菜饼|土豆饼|'
        r'传统冷面|延边冷面|韩式冷面|水冷面|荞麦冷面|冷面|石锅拌饭|拌饭|大酱汤|海带汤|嫩豆腐汤|部队锅|辣炒年糕|'
        r'松鼠桂鱼|松鼠鳜鱼|响油鳝糊|清炒虾仁|手剥虾仁|蟹粉豆腐|蟹粉小笼|蟹黄面|秃黄油面|枫镇大肉面|焖肉面|爆鱼面|三虾面|'
        r'哑巴生煎|生煎包|泡泡馄饨|糖醋排骨|红烧肉|东坡肉|白什盘|姑苏白什盘|酱方|母油船鸭|樱桃肉|桂花糖芋艿|桂花糖藕|赤豆糊糖粥|糖粥)'
    )
    _DISH_CUE_SPLIT_RE = re.compile(r'[、，,/\s和与及＋+]+')
    _DISH_CUE_PHRASE_RE = re.compile(
        r'(?:必点|强推|首推|主推|招牌(?:是|菜)?|最好吃的是|惊艳的是|最爱(?:他家的?)?)[:：]?\s*([A-Za-z0-9\u4e00-\u9fa5、，,+＋/]{2,24})'
    )
    _NON_DISH_STOPWORDS = frozenset(
        {
            "烤肉", "烧烤", "火锅", "苏帮菜", "本帮菜", "日料", "韩料", "自助", "套餐", "性价比",
            "服务", "环境", "味道", "口味", "小菜", "蘸料", "生菜", "团购", "代金券", "这家", "他家",
        }
    )

    @classmethod
    def extract_dishes_from_text(cls, text: str) -> tuple[str, ...]:
        """Extract concrete signature dish names mentioned in Chinese probe notes or diner comments."""
        if not text:
            return ()
        sanitized = re.sub(r'\[[A-Za-z0-9\u4e00-\u9fa5]{1,10}\]', ' ', text)
        sanitized = re.sub(r'#[^\s#]+', ' ', sanitized)
        found: list[str] = []

        for m in cls._KNOWN_DISH_NOUN_RE.finditer(sanitized):
            dish = m.group(0).strip()
            if dish and dish not in cls._NON_DISH_STOPWORDS and dish not in found:
                found.append(dish)

        for cue_match in cls._DISH_CUE_PHRASE_RE.finditer(sanitized):
            chunk = cue_match.group(1).strip()
            for token in cls._DISH_CUE_SPLIT_RE.split(chunk):
                tok = re.sub(r'^(?:他家|这家|一份|一个|一盘|店里|的)+', '', token.strip())
                tok = re.sub(r'(?:真的.*|超.*|巨.*|太.*|很.*|必点.*|绝了.*|好吃.*|不踩雷.*)$', '', tok).strip()
                if (
                    2 <= len(tok) <= 9
                    and tok not in cls._NON_DISH_STOPWORDS
                    and not cls._is_invalid_shop_name(tok)
                    and re.search(
                        r'(?:肉|牛|猪|羊|鸡|鸭|鱼|虾|蟹|蛙|鳗|肠|肚|舌|排|翅|爪|面|饭|粥|汤|饼|糕|腐|菜|卷|锅|包|饺|馄饨|生煎|虾滑|丸|脑|筋)$',
                        tok,
                    )
                ):
                    if tok not in found:
                        found.append(tok)

        # Deduplicate substring overlaps (prefer more specific e.g. '厚切五花肉' over '五花肉')
        pruned: list[str] = []
        for d in sorted(found, key=len, reverse=True):
            if not any(d != existing and d in existing for existing in pruned):
                pruned.append(d)
        # Preserve original appearance order among surviving specific dishes
        ordered = [d for d in found if d in pruned]
        return tuple(ordered[:8])

    @classmethod
    def is_invalid_shop_name(cls, name: str) -> bool:
        return cls._is_invalid_shop_name(name)

    @classmethod
    def extract_shops_from_text(cls, text: str) -> tuple[str, ...]:
        return cls._extract_shops_from_text(text)

    @classmethod
    def normalize_extracted_shop_name(cls, name: str) -> str:
        """Strip leading city/district/road prefixes glued onto brand names in XHS headlines."""
        cur = name.strip().strip("·-—_ ")
        for _ in range(2):
            m_city = cls._LEADING_CITY_PREFIX_RE.match(cur)
            if m_city:
                rem = cur[m_city.end() :].strip().strip("·-—_ ")
                if len(rem) >= 4 and not cls._is_invalid_shop_name(rem):
                    cur = rem
            m_road = cls._LEADING_ROAD_PREFIX_RE.match(cur)
            if m_road:
                rem = cur[m_road.end() :].strip().strip("·-—_ ")
                if len(rem) >= 4 and not cls._is_invalid_shop_name(rem):
                    cur = rem
        return cur.strip("·-—_ ")

    _ROUTE_OR_DIRECTION_NOISE_RE = re.compile(
        r'(?:拐到|拐进|拐去|拐弯|导航到|导航去|定位到|经过|路过|穿过|绕到|走到|走过|'
        r'往前走|往前|往左|往右|往东|往西|往南|往北|左转|右转|直行|直走|过马路|顺着|沿着|'
        r'哪家|哪儿|哪里|求推荐|同求|求私|求店名|请问|好多人说|没搜到|搜不到|顺带|旅居|^一半)'
    )
    _NON_CATERING_VENUE_SUFFIX_RE = re.compile(
        r'(?:宾馆|旅馆|客栈|民宿|招待所|美术馆|图书馆|展览馆|展馆|纪念馆|体育馆|游泳馆|'
        r'科技馆|文化馆|档案馆|海洋馆|水族馆|天文馆|规划馆)$'
    )
    _PURE_ROAD_OR_STREET_SUFFIX_RE = re.compile(
        r'(?:横街|直街|老街|古街|大街|大道|高架|胡同|大桥|路|街|巷|弄)$'
    )

    @classmethod
    def _is_invalid_shop_name(cls, name: str) -> bool:
        if not name:
            return True
        # Strip standard trailing branch qualifier e.g. '阿健烧烤(月泊湾中逸广场店)' -> '阿健烧烤'
        # so legitimate merchant branch names containing '广场'/'公园'/'大学'/'地铁站' or >15 chars are not falsely rejected,
        # while standalone landmarks like '绿宝广场' or '苏州大学' remain unchanged and rejected below.
        stripped_branch = re.sub(r"[\(（][^\)）]{1,24}[\)）]$", "", name.strip()).strip()
        if len(stripped_branch) >= 2:
            name = stripped_branch
        max_len = 28 if "·" in name else 16
        if len(name) < 2 or len(name) > max_len:
            return True
        if name in cls._GENERIC_SHOP_NAMES:
            return True
        if cls._ROUTE_OR_DIRECTION_NOISE_RE.search(name):
            return True
        if cls._NON_CATERING_VENUE_SUFFIX_RE.search(name):
            return True
        if cls._PURE_ROAD_OR_STREET_SUFFIX_RE.search(name):
            return True
        if cls._INVALID_TITLE_PATTERNS.search(name):
            return True
        if cls._AGE_OR_SIZE_GENERIC_SHOP_RE.match(name):
            return True
        if cls._GENERIC_REGION_CATEGORY_RE.match(name):
            return True
        if cls._CONVERSATIONAL_CLAUSE_NOISE_RE.search(name):
            return True
        if re.search(r'[\u4e00-\u9fa5]或[\u4e00-\u9fa5]', name):
            return True
        # Exclude non-restaurant landmarks, scenic spots, residential compounds, intersections, etc.
        if re.search(
            r'(?:教堂|博物馆|广场|公园|海水浴场|世博园|景区|景点|火车站|机场|学校|大学|医院|地铁站|'
            r'天主教堂|基督教堂|栈桥|八大关|奥帆中心|五四广场|红绿灯)',
            name,
        ) or cls._NON_SHOP_LANDMARK_RE.search(name):
            return True
        if re.search(r'[吗呢吧啊呀啦哦哈？?！!]$', name):
            return True
        if any(kw in name for kw in ("苍蝇馆", "路边摊", "小饭馆", "小饭店", "夫妻店", "大排档")) and not name.endswith(("海鲜大排档",)):
            if any(kw in name for kw in ("苍蝇馆", "路边摊", "小饭馆", "小饭店", "夫妻店")):
                return True
        if name.endswith(("推荐", "攻略", "合集", "夜市", "美食", "探店", "打卡", "避雷", "排雷", "求助")) or name in {
            "人推荐",
            "本地人推荐",
            "大家推荐",
            "网友推荐",
        }:
            return True
        # Exclude negative opinion, existential, quantifier, or provenance prefixes
        if re.match(r'^(?:一[口碗份盘个杯串斤两家]|两[碗份盘个杯串斤家]|半[份碗斤])', name):
            return True
        if re.match(
            r'^(?:这个|那个|这家|那家|哪家|是|不是|家|一家|这一家|之前|以前|正经|宝藏|网红|路边|门口|街边|附近|周边|普通|一般|神秘|神仙|某家)+'
            r'(?:面馆|饭店|餐厅|餐馆|小馆|馆子|老店|烧烤|火锅|烤肉|烧肉|菜馆|生煎|馄饨|汤包|小吃)$',
            name,
        ):
            return True
        if any(
            kw in name
            for kw in (
                "估计", "都得", "终于", "到了", "歇脚", "不比", "不如", "比不上",
                "环境", "服务", "性价比", "排队", "放过", "救命", "求求", "有没有",
            )
        ):
            return True
        if name.startswith((
            "从不会去", "从不去", "不会去", "千万别去", "别去", "他去过的", "别人去过的", "去过的", "吃过的", "打卡过的",
            "只有", "没有", "全是", "都是", "其实", "不能算", "不算", "算不上", "上的", "里的", "边的", "口的",
            "一家", "那家", "这家", "两家", "这个", "那个", "附近", "周边", "路边", "门口", "北门", "南门", "东门", "西门", "但", "求", "难找",
        )):
            return True
        # Exclude descriptive phrases containing possessive '的' + category or quantifier
        if re.search(r'的(?:一家|那家|这家|饭店|餐厅|店|馆|大排档|小吃|菜馆|酒家|排档|家常菜|美食|私房菜|烧烤|火锅|面馆|老店|王记)', name):
            return True
        if "的" in name and not name.endswith(("的店",)):
            return True
        if name.startswith(("连岛的", "景区的", "附近的", "周边的", "路边的", "门口的", "街边的", "市区的", "海边的", "青岛的", "连云港的", "苏州的", "虎丘的")):
            return True
        # Pure dish category words like 'xxx家常菜' without brand/shop markers
        if name.endswith(("家常菜", "地方菜", "特色菜")) and len(name) > 6 and not any(kw in name for kw in ("馆", "店", "居", "楼", "庄", "轩", "坊", "记", "屋", "门")):
            return True
        return False

    @classmethod
    def _extract_shops_from_text(cls, text: str) -> tuple[str, ...]:
        if not text:
            return ()
        # Strip platform reaction tags such as [黄金薯R], [doge], [赞R] and split on emoji/symbol boundaries
        sanitized = re.sub(r'\[[A-Za-z0-9\u4e00-\u9fa5]{1,10}\]', ' ', text)
        sanitized = re.sub(r'[^\u4e00-\u9fa5A-Za-z0-9·\(\)“”"「」【】《》#，。！？；、,\.!?;:\s/｜|～~-]', ' ', sanitized)
        quoted = re.findall(r'[“"「【《]([^“”"」】》]{2,16})[”"」】》]', sanitized)
        tags = re.findall(r'#([A-Za-z0-9\u4e00-\u9fa5·]{2,14})(?:\[话题\])?', sanitized)

        suffixes = (
            r"海鲜大排档|大排档|融合菜|海鲜城|海鲜馆|湘菜馆|川菜馆|粤菜馆|本帮菜馆|苏帮菜馆|家常菜馆|家常菜|"
            r"烧烤酒馆|酒家|酒楼|饭店|面馆|面庄|汤包馆|汤包|生煎|烧烤|大串|烤串|炸串|肉串|麻辣烫|卷饼|豆腐卷|烤肉|火锅|老店|菜馆|私房菜|"
            r"餐厅|餐馆|小吃部|菜庄|水饺|馄饨|包子铺|啤酒屋|大院|小院|家宴|排档|居|楼|阁|园|庄|轩|坊|堂|屋|记|馆"
        )
        suffix_pattern = re.compile(
            rf'([A-Za-z0-9\u4e00-\u9fa5·]{{1,12}}(?:{suffixes})(?:\([A-Za-z0-9\u4e00-\u9fa5]+\))?)'
            r'(?![区路街巷道市县省镇村站桥门场院里上下内外边旁口端录民])'
        )
        lead_noise = re.compile(
            r'^(?:(?:来|去|在|到|坐船|过桥|出来后|过吊桥到)(?:连云港|青岛|北京|上海|广州|深圳|杭州|南京|成都|武汉|长沙|西安|重庆|大连|厦门|三亚|昆明|苏州|虎丘|山塘街|阊门口|天津|郑州)?|'
            r'到底是谁在(?:吹捧|推荐|说)|是谁在(?:吹捧|推荐|说)|谁在(?:吹捧|推荐)|'
            r'我(?:们)?(?:都)?(?:在)?|大家(?:都)?(?:在)?|很多(?:人)?(?:在)?|网友(?:都)?(?:在)?|博主(?:都)?(?:在)?|有人|他们|他|她|别人|'
            r'千万(?:别去|不要去|不要|别)|吹捧|避雷|吐槽|踩雷|拔草|种草|听说|到底|'
            r'从不会去|从不去|不会去|别去|千万别去|他去过的|别人去过的|去过的|吃过的|打卡过的|刷到几次|刷到过|之前看见一家|看见一家|'
            r'从来不在|不在|只有|没有|全是|都是|其实不能算|不能算|不算|算不上|'
            r'什么|怎么|哪家|哪个|附近能有|附近有|周边有|周围有|'
            r'求本地人推荐|本地人(?:吃的|推荐的|私藏的|常去的|推荐)|网友推荐|大家推荐|'
            r'难找|但|真|假|超好吃的?|最好吃的?|一定要去吃|'
            r'然后外卖点过一个|外卖点过一个|外卖可以吃|'
            r'求|去|在|吃|到|推荐|力荐|安利|首推|主推|打卡|必冲|闭眼冲|强推|冲|这家|那家|两家|一家|这个|那个|去吃|尝尝|本地|寻找|发现|探店|'
            r'经常去|常去|老去|爱去|吃饭到|干饭到|跑到|走到|来到|去到|饭到|'
            r'私藏|土著|超全|必吃|不吃|必后悔|吃了必后悔|'
            r'这边的|那边的|这边|那边|门口|路边摊|还有|以及|包括|比如|或者|还是|或|和|跟|与)+'
        )
        trail_noise = re.compile(
            r'(?:是朋友.*|味道.*|看着.*|道道.*|自己搜.*|你就吃.*|就在.*|开在.*|测评.*|合集.*|探店.*|很?不错.*|真不错.*|挺?好吃.*|超好吃.*|还可以.*|还行.*)$'
        )

        explicit_quoted_shop_re = re.compile(
            r'(?:店名(?:叫|是)?|名叫|叫做|叫作|推荐|强推|安利|去吃|常去|爱吃|打卡)\s*[“"「【《]([^“”"」】》]{2,10})[”"」】》]'
        )
        valid_quoted = [
            q.strip()
            for q in quoted
            if len(q.strip()) <= 10 and suffix_pattern.search(q.strip())
        ]
        for eq in explicit_quoted_shop_re.findall(sanitized):
            eq_s = eq.strip()
            if 2 <= len(eq_s) <= 10 and eq_s not in valid_quoted:
                valid_quoted.append(eq_s)
        valid_tags = [t for t in tags if suffix_pattern.search(t)]
        raw_candidates: list[str] = valid_quoted + valid_tags
        # Split into atomic clauses before matching suffixes so conjunctions/locations never glue two clauses together
        for clause in cls._CLAUSE_SPLIT_RE.split(sanitized):
            for sub in re.split(r'\s+', clause.strip()):
                sub = sub.strip()
                if len(sub) < 2:
                    continue
                # Extract explicit road/bridge/street anchored brand names (e.g. "南新路上的稻山村小欢喜" -> "稻山村小欢喜")
                for anchored in cls._SPATIAL_ANCHOR_BRAND_RE.findall(sub):
                    anchored_clean = trail_noise.sub('', anchored).strip()
                    if anchored_clean:
                        raw_candidates.append(anchored_clean)
                for cop_brand in cls._COPULA_BRAND_RE.findall(sub):
                    cop_clean = trail_noise.sub('', cop_brand).strip()
                    if cop_clean:
                        raw_candidates.append(cop_clean)
                stripped_sub = cls._SPATIAL_PREFIX_STRIP_RE.sub('', sub).strip()
                stripped_sub = cls._COPULA_ATTRIB_PREFIX_RE.sub('', stripped_sub).strip()
                target_sub = stripped_sub if len(stripped_sub) >= 2 else sub
                raw_candidates.extend(suffix_pattern.findall(target_sub))

        results: list[str] = []
        for cand in raw_candidates:
            cleaned = cand.strip()
            cleaned = cls._SPATIAL_PREFIX_STRIP_RE.sub('', cleaned).strip()
            cleaned = cls._COPULA_ATTRIB_PREFIX_RE.sub('', cleaned).strip()
            cleaned = re.sub(r'^[哈嘿呵哇噢啊呀啦嗯唔哦诶哟]+', '', cleaned).strip()
            cleaned = lead_noise.sub('', cleaned).strip()
            cleaned = re.sub(r'^[哈嘿呵哇噢啊呀啦嗯唔哦诶哟]+', '', cleaned).strip()
            cleaned = trail_noise.sub('', cleaned).strip()
            cleaned = cls.normalize_extracted_shop_name(cleaned)
            if cleaned == "老店" or cls._is_invalid_shop_name(cleaned):
                continue
            if cleaned not in results:
                results.append(cleaned)
        # Prune 2-char fragment stubs when a longer shop name from the same text starts with it (e.g. '小圆' vs '小圆楼')
        deduped = [
            r for r in results
            if not (len(r) <= 2 and any(other != r and other.startswith(r) for other in results))
        ]
        return tuple(deduped[:10])

    @staticmethod
    def _schema_arguments(
        capability: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, JsonValue]:
        allowed_by_capability = {
            "notes.search": _XHS_SEARCH_ARGUMENTS,
            "comments.search": _XHS_COMMENTS_ARGUMENTS,
            "places.search": _DIANPING_SEARCH_ARGUMENTS,
            "places.detail": _DIANPING_DETAIL_ARGUMENTS,
            "reviews.search": _DIANPING_REVIEWS_ARGUMENTS,
            "notes.detail": frozenset({"note_id", "max_comments", "include_comments", "include_replies"}),
        }
        allowed = allowed_by_capability.get(capability, frozenset())
        return {
            str(key): cast(JsonValue, value)
            for key, value in arguments.items()
            if str(key) in allowed and value is not None
        }

    @classmethod
    def _retry_arguments(
        cls,
        capability: str,
        details: Mapping[str, Any],
    ) -> tuple[str, dict[str, JsonValue]] | None:
        """Build a retry payload from the actual public MCP fields only."""

        def text(*keys: str) -> str | None:
            return cls._first_string(details, *keys)

        def keyword(*keys: str) -> str | None:
            value = text(*keys)
            if value and value.startswith("shop:"):
                return value[5:] or None
            return value

        def bounded(
            value: Any,
            *,
            default: int,
            minimum: int,
            maximum: int,
        ) -> int:
            if isinstance(value, bool):
                return default
            try:
                return min(maximum, max(minimum, int(value)))
            except (TypeError, ValueError):
                return default

        if capability == "comments.search":
            note_id = text("note_id", "noteId")
            if note_id:
                return capability, cls._schema_arguments(
                    capability,
                    {
                        "note_id": note_id,
                        "max_comments": bounded(
                            details.get("max_comments"),
                            default=30,
                            minimum=1,
                            maximum=100,
                        ),
                        "include_replies": True,
                    },
                )
            # A comment retry without a note identity cannot satisfy the
            # comments.search required field.  Re-discover notes by query.
            capability = "notes.search"

        if capability == "notes.search":
            query = keyword("query", "keyword", "shop_name", "name", "entity")
            if not query:
                return None
            return capability, cls._schema_arguments(
                capability,
                {
                    "query": query,
                    "count": 3,
                    "sort_type": "most_comments",
                    "include_details": True,
                    "include_comments": True,
                    "max_comments": bounded(
                        details.get("max_comments"),
                        default=30,
                        minimum=0,
                        maximum=60,
                    ),
                },
            )

        if capability == "notes.detail":
            note_id = text("note_id", "noteId")
            if not note_id:
                return None
            return capability, cls._schema_arguments(
                capability,
                {
                    "note_id": note_id,
                    "max_comments": bounded(
                        details.get("max_comments"),
                        default=30,
                        minimum=0,
                        maximum=100,
                    ),
                    "include_comments": True,
                },
            )

        if capability == "places.search":
            query = keyword("keyword", "query", "shop_name", "name", "entity")
            if not query:
                return None
            page = cls._bounded_integer(
                details.get("page", details.get("next_page", details.get("next_cursor"))),
                default=1,
                minimum=1,
                maximum=10,
            )
            dp_args: dict[str, Any] = {"keyword": query, "page": page}
            city_val = text("city", "city_name", "target_city")
            if city_val:
                dp_args["city"] = city_val
            city_id_val = details.get("city_id")
            if city_id_val:
                dp_args["city_id"] = city_id_val
            return capability, cls._schema_arguments(
                capability,
                dp_args,
            )

        if capability in {"places.detail", "reviews.search"}:
            shop_id = text("shop_id", "place_id", "provider_id")
            if not shop_id:
                return None
            if capability == "places.detail":
                return capability, cls._schema_arguments(capability, {"shop_id": shop_id})
            offset = cls._bounded_integer(
                details.get(
                    "offset",
                    details.get(
                        "next_offset",
                        details.get("next_cursor", details.get("cursor")),
                    ),
                ),
                default=0,
                minimum=0,
                maximum=1_000_000,
            )
            tag_name = text("tag_name", "tag")
            review_arguments: dict[str, Any] = {
                "shop_id": shop_id,
                "offset": offset,
                "timeout_seconds": 30,
            }
            # The provider contract forbids combining a semantic tag with
            # sort/filter, so choose one valid branch when continuing a page.
            if tag_name:
                review_arguments["tag_name"] = tag_name
            else:
                review_arguments["sort"] = text("sort") or "default"
                review_arguments["review_filter"] = text("review_filter") or "all"
            return capability, cls._schema_arguments(capability, review_arguments)

        return None

    @staticmethod
    def _bounded_integer(
        value: Any,
        *,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        if isinstance(value, bool):
            return default
        try:
            return min(maximum, max(minimum, int(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _retry_target(gap: ResearchGap) -> tuple[str, str]:
        """Resolve a retry capability without changing the source boundary."""

        source = gap.source.casefold()
        operation = gap.operation
        if source in {"dianping", "dp"}:
            allowed = {"places.search", "places.detail", "reviews.search"}
            return (operation if operation in allowed else "places.detail", "dianping")
        allowed = {"notes.search", "notes.detail", "comments.search"}
        return (operation if operation in allowed else "comments.search", "xhs")

    @staticmethod
    def _add_gap(gaps: dict[tuple[str, str, str], ResearchGap], gap: ResearchGap) -> None:
        gaps.setdefault((gap.source, gap.operation, gap.code), gap)

    def _coverage(
        self,
        *,
        expected_comments: int,
        observed_comments: int,
        comment_envelopes: int,
        claims: Mapping[str, InsightClaim],
        entities: Mapping[str, dict[str, Any]],
        profiles: Mapping[str, dict[str, JsonValue]],
        controversies: Mapping[str, dict[str, Any]],
        gaps: Mapping[tuple[str, str, str], ResearchGap],
    ) -> CoverageReport:
        candidate_count = sum(
            1
            for entity in entities.values()
            if entity.get("entity_type") == FoodEntityType.SHOP.value and entity.get("candidate")
        )
        unresolved = sum(
            1 for controversy in controversies.values() if controversy.get("status", "unresolved") == "unresolved"
        )
        comment_coverage = (
            1.0 if comment_envelopes and expected_comments == 0 else min(observed_comments / expected_comments, 1.0)
            if expected_comments
            else 0.0
        )
        entity_coverage = 1.0 if candidate_count else 0.0
        claim_coverage = min(len(claims) / max(observed_comments, 1), 1.0)
        profile_coverage = min(len(profiles) / max(candidate_count, 1), 1.0)
        missing = tuple(
            sorted(
                {
                    gap.code
                    for gap in gaps.values()
                    if gap.retryable
                }
            )
        )
        return CoverageReport(
            dimensions={
                "comments": round(comment_coverage, 6),
                "entities": round(entity_coverage, 6),
                "claims": round(claim_coverage, 6),
                "profiles": round(profile_coverage, 6),
            },
            unresolved_controversies=unresolved,
            candidate_entity_count=candidate_count,
            missing=missing,
        )

    @staticmethod
    def _merge_entity(entities: dict[str, dict[str, Any]], entity: Mapping[str, Any]) -> None:
        entity_id = str(entity.get("entity_id") or "")
        if not entity_id:
            return
        previous = entities.get(entity_id)
        if previous is None:
            entities[entity_id] = dict(entity)
            return
        if entity.get("rejected") or entity.get("status") == "rejected":
            previous["candidate"] = False
            previous["status"] = "rejected"
            previous["rejected"] = True
            if entity.get("rejection_reason"):
                previous["rejection_reason"] = entity["rejection_reason"]
            return
        if previous.get("rejected") or previous.get("status") == "rejected":
            previous["candidate"] = False
            previous["status"] = "rejected"
            return
        for key, value in entity.items():
            if isinstance(value, (list, tuple)):
                existing = previous.get(key)
                values = list(existing) if isinstance(existing, (list, tuple)) else []
                values.extend(item for item in value if item not in values)
                previous[key] = values
            elif key == "status":
                # Search results identify a candidate, while detail/review
                # observations hydrate it.  A lower-fidelity observation must
                # never demote an already enriched entity.
                ranks = {
                    "discovered": 0,
                    "identified": 1,
                    "candidate": 2,
                    "enriched": 3,
                }
                current = str(previous.get(key) or "")
                incoming = str(value or "")
                if ranks.get(incoming, -1) >= ranks.get(current, -1):
                    previous[key] = value
            elif key == "candidate":
                # A secondary profile enriches a comment-backed candidate; it
                # must never demote that primary-evidence candidate to a
                # non-candidate merely because the profile projection carries
                # ``candidate=False``.
                previous[key] = bool(previous.get(key)) or bool(value)
            elif (
                key in {"structured_fields", "provider_refs"}
                and isinstance(previous.get(key), Mapping)
                and isinstance(value, Mapping)
            ):
                previous[key] = FoodAdaptivePack.merge_mapping(previous[key], value)
            elif value not in (None, "", {}, []):
                previous[key] = value

    @classmethod
    def merge_mapping(
        cls,
        left: Mapping[str, JsonValue],
        right: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        merged = dict(left)
        for key, value in right.items():
            if _is_empty_value(value):
                continue
            previous = merged.get(key)
            if isinstance(previous, Mapping) and isinstance(value, Mapping):
                merged[key] = cls.merge_mapping(previous, value)
            elif isinstance(previous, (list, tuple)) and isinstance(value, (list, tuple)):
                merged[key] = _merge_sequence(previous, value)
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _first_string(value: Mapping[str, Any], *keys: str) -> str | None:
        for key in keys:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None

    @classmethod
    def _provider_id(cls, entity: Mapping[str, Any]) -> str | None:
        """Return an explicit Dianping identity, never a display name."""

        direct = cls._first_string(
            entity,
            "provider_id",
            "shop_id",
            "place_id",
            "dianping_id",
            "id",
            "external_id",
        )
        if direct:
            return direct
        refs = entity.get("provider_refs")
        if isinstance(refs, Mapping):
            return cls._first_string(refs, "dianping", "dp")
        return None

    @staticmethod
    def string_values(value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            return (value.strip(),) if value.strip() else ()
        if isinstance(value, (list, tuple, set, frozenset)):
            return tuple(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
        return ()

    @classmethod
    def _string_tuple(cls, value: Any) -> tuple[str, ...]:
        return cls.string_values(value)

    @staticmethod
    def _normalize_name(value: str) -> str:
        return "".join(value.casefold().split())

    @classmethod
    def _entity_id(cls, entity_type: str, name: str) -> str:
        return f"{entity_type}:{cls._normalize_name(name)}"

    @staticmethod
    def _normalize_sentiment(item: Mapping[str, Any]) -> str:
        value = item.get("sentiment", item.get("polarity", "neutral"))
        normalized = str(getattr(value, "value", value)).casefold()
        if normalized in {"positive", "pos", "好评", "推荐", "正面"}:
            return "positive"
        if normalized in {"negative", "neg", "差评", "避雷", "负面"}:
            return "negative"
        return "neutral"

    @staticmethod
    def _claim_type(item: Mapping[str, Any], sentiment: str) -> str:
        explicit = item.get("claim_type", item.get("type"))
        if isinstance(explicit, str) and explicit:
            return explicit
        if bool(item.get("is_correction", item.get("correction", False))):
            return FoodClaimType.COMPLAINT.value
        if sentiment == "negative":
            return FoodClaimType.COMPLAINT.value
        if item.get("price") is not None or item.get("cost") is not None:
            return FoodClaimType.PRICE.value
        return FoodClaimType.EXPERIENCE.value

    @staticmethod
    def _item_payload_ref(item: Mapping[str, Any], envelope: ObservationEnvelope) -> str | None:
        for key in ("provider_payload_ref", "payload_ref", "provider_response_ref", "raw_payload_ref"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
        return envelope.payload_refs[0] if envelope.payload_refs else None

    @staticmethod
    def _digest_id(value: Any) -> str:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def _stable_id(cls, prefix: str, *parts: str) -> str:
        joined = "\x1f".join(str(part) for part in parts)
        return f"{prefix}:{hashlib.sha256(joined.encode('utf-8')).hexdigest()[:20]}"

    @classmethod
    def _action(
        cls,
        *,
        run_id: str,
        capability: str,
        kind: PlanActionKind,
        arguments: Mapping[str, JsonValue],
        reason: str,
        priority: int,
        evidence_refs: tuple[str, ...],
        entity_id: str | None = None,
        source: str | None = None,
        depends_on: tuple[str, ...] = (),
        metadata: Mapping[str, JsonValue] | None = None,
    ) -> CapabilityAction:
        payload = json.dumps(
            {"capability": capability, "arguments": arguments, "entity_id": entity_id},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
        suffix = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return CapabilityAction(
            action_id=f"{run_id}:food:{capability}:{suffix}",
            kind=kind,
            capability=capability,
            arguments=dict(arguments),
            reason=reason,
            priority=priority,
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            entity_id=entity_id,
            source=source,
            depends_on=depends_on,
            metadata=dict(metadata or {}),
        )


# Friendly aliases used by integrations that name the concrete pack first.
AdaptiveFoodPack = FoodAdaptivePack
FoodDomainPack = FoodAdaptivePack
FoodAdaptiveDomainPack = FoodAdaptivePack


def create_food_adaptive_pack(
    *,
    declaration: FoodPackDeclaration | None = None,
    coverage_rules: FoodCoverageRules | None = None,
) -> FoodAdaptivePack:
    """Factory for composition-root dependency injection."""

    return FoodAdaptivePack(declaration=declaration, coverage_rules=coverage_rules)


def _is_empty_value(value: Any) -> bool:
    """Return whether a provider value carries no profile information."""

    return value is None or value == "" or value == [] or value == {} or value == ()


def _merge_sequence(left: Sequence[JsonValue], right: Sequence[JsonValue]) -> list[JsonValue]:
    """Union JSON sequences without requiring nested objects to be hashable."""

    merged: list[JsonValue] = []
    for value in (*left, *right):
        if not any(value == existing for existing in merged):
            merged.append(value)
    return merged


def _continuation_value(value: Any) -> JsonValue | None:
    """Keep only JSON-safe scalar/list values in a retry contract."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)) and all(
        isinstance(item, (str, int, float, bool)) or item is None for item in value
    ):
        return list(value)
    return None


__all__ = [
    "AdaptiveDomainPack",
    "AdaptiveFoodPack",
    "CapabilityAction",
    "CommentDeepFetchStrategy",
    "CoverageReport",
    "DomainPack",
    "FOOD_ADAPTATION_SCHEMA_VERSION",
    "FoodAdaptiveDomainPack",
    "FoodAdaptivePack",
    "FoodClaimType",
    "FoodControversyKind",
    "FoodCoverageRules",
    "FoodDomainPack",
    "FoodDomainPackProtocol",
    "FoodEntityType",
    "FoodEvidenceType",
    "FoodInvestigationGoal",
    "FoodPackDeclaration",
    "FoodSourcePriority",
    "FoodStopDecision",
    "FoodStoppingRules",
    "FoodAdaptationResult",
    "ObservationEnvelope",
    "OBSERVATION_ENVELOPE_SCHEMA_VERSION",
    "ShopStructuredFields",
    "create_food_adaptive_pack",
    "provider_comment_items",
    "provider_items",
    "provider_metadata",
]
