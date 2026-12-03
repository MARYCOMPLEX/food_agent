# -*- coding: utf-8 -*-
"""Unified L0 Memory + L1 Redis + L2 PostgreSQL store for cross-user raw XHS corpus and direct-serve Geo knowledge.

Architectural invariant:
- Upstream MCP services (`xhs-mcp-service`, `dazhongdianping`, `ctrip-protocol-mcp`, `gd-mcp`) remain
  stateless protocol/account connectors that own zero business content.
- `food-agent` owns all durable raw evidence and spatial knowledge in PostgreSQL + Redis:
  1. Raw XHS notes & diner comments (`shared_xhs_notes` + `shared_xhs_search_pools`), shared across
     different users/sessions visiting the same city/topic while each user's Agent/LLM extracts
     personalized recommendations dynamically.
  2. Direct-serve geospatial anchors & road-network routes (`shared_geo_places` + `shared_geo_routes`),
     bridged with `restaurants` so resolved POIs and routes are served locally in milliseconds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import json
import os
import re
import time
from typing import Any

from cachetools import TTLCache
from loguru import logger

from food_agent.contracts.edge_mcp import EPHEMERAL_GPS_ORIGIN_REF
from food_agent.services.edge_mcp.gate_b_policy import SharedCacheGateBPolicy

from .user_storage import get_user_storage_service

_SHANGHAI_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

_L0_XHS_NOTES: TTLCache[str, dict[str, Any]] = TTLCache(maxsize=1024, ttl=3600)
_L0_XHS_POOLS: TTLCache[str, dict[str, Any]] = TTLCache(maxsize=256, ttl=1800)
_L0_GEO_PLACES: TTLCache[str, dict[str, Any]] = TTLCache(maxsize=2048, ttl=7200)
_L0_GEO_ROUTES: TTLCache[str, dict[str, Any]] = TTLCache(maxsize=1024, ttl=3600)

# Subjective / personal preference modifiers stripped when computing the PUBLIC XHS search pool key.
# Specific dishes/cuisines (e.g., "潮汕牛肉火锅", "双交面", "日料") are preserved so niche queries get
# their own dedicated shared pool rather than colliding with general city food pools.
_PERSONAL_AND_GENERIC_FOOD_MODIFIERS: tuple[str, ...] = (
    "找一下",
    "帮我找",
    "求推荐",
    "推荐一下",
    "推荐",
    "搜一下",
    "查一下",
    "看看",
    "有什么",
    "有哪些",
    "哪家好",
    "哪家",
    "去哪吃",
    "吃什么",
    "本地人常去",
    "本地人爱吃",
    "本地人吃的",
    "本地人吃",
    "本地人",
    "当地人",
    "外地人",
    "本地",
    "当地",
    "特色",
    "传统",
    "本帮",
    "口碑",
    "人气",
    "逛吃",
    "旅游",
    "地道",
    "正宗",
    "必吃榜",
    "必吃",
    "宝藏",
    "苍蝇馆子",
    "老字号",
    "烟火气",
    "锅气",
    "不踩雷",
    "避雷",
    "红黑榜",
    "攻略",
    "探店",
    "打卡",
    "合集",
    "排行榜",
    "天花板",
    "好吃的",
    "好吃",
    "美味",
    "美食店铺",
    "美食店",
    "美食",
    "餐饮店",
    "餐厅",
    "饭店",
    "馆子",
    "小店",
    "店铺",
    "门店",
    "适合情侣",
    "适合约会",
    "适合聚餐",
    "适合朋友",
    "适合带娃",
    "适合老人",
    "适合小孩",
    "适合",
    "情侣",
    "约会",
    "聚餐",
    "团建",
    "朋友",
    "带娃",
    "亲子",
    "老人",
    "小孩",
    "一人食",
    "重口味",
    "重口",
    "清淡口",
    "清淡",
    "微辣",
    "中辣",
    "特辣",
    "爆辣",
    "不吃辣",
    "不要辣",
    "免辣",
    "不辣",
    "麻辣",
    "香辣",
    "酸辣",
    "少甜",
    "不甜",
    "偏甜",
    "甜口",
    "咸口",
    "浓油赤酱",
    "下饭",
    "够味",
    "性价比高",
    "高性价比",
    "性价比",
    "便宜实惠",
    "便宜",
    "平价",
    "实惠",
    "不贵",
    "不用排队",
    "不排队",
    "排队少",
    "少排队",
    "好停车",
    "环境好",
    "服务好",
    "包厢",
    "周末",
    "附近",
    "周边",
)

_BUDGET_EXPR_RE = re.compile(r"(?:人均|预算)?\s*\d+\s*(?:元|块|rmb|以内|左右|以下|以上)?", re.IGNORECASE)
_PUNCT_WS_RE = re.compile(r"[\s,，。！？!?:：;；、/\\|()（）\[\]【】\"'“”‘’·~—\-]+")
_COORD_PAIR_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        return default


def normalize_geo_city(city: Any) -> str:
    txt = str(city or "").strip()
    if not txt:
        return ""
    for suffix in ("特别行政区", "自治州", "地区", "市", "盟"):
        if txt.endswith(suffix) and len(txt) > len(suffix) + 1:
            txt = txt[: -len(suffix)]
            break
    return txt.strip()


def normalize_geo_place_query(query: Any, city: Any = "") -> str:
    raw = str(query or "").strip()
    if not raw:
        return ""
    m_coord = _COORD_PAIR_RE.match(raw)
    if m_coord:
        lng = round(float(m_coord.group(1)), 4)
        lat = round(float(m_coord.group(2)), 4)
        return f"{lng:.4f},{lat:.4f}"
    norm_city = normalize_geo_city(city)
    cleaned = _PUNCT_WS_RE.sub("", raw.casefold())
    if norm_city:
        city_cf = norm_city.casefold()
        for prefix in (f"{city_cf}市", city_cf):
            if cleaned.startswith(prefix) and len(cleaned) > len(prefix) + 1:
                cleaned = cleaned[len(prefix) :]
                break
    return cleaned


def build_geo_place_key(query: Any, city: Any = "") -> str:
    norm_city = normalize_geo_city(city)
    norm_q = normalize_geo_place_query(query, norm_city)
    if not norm_q:
        return ""
    if _COORD_PAIR_RE.match(norm_q):
        return f"coord|{norm_q}"
    return f"{norm_city}|{norm_q}"


def current_traffic_time_band(now: datetime | None = None) -> str:
    dt = (now or datetime.now(_SHANGHAI_TZ)).astimezone(_SHANGHAI_TZ)
    hm = dt.hour * 60 + dt.minute
    if 7 * 60 <= hm < 9 * 60 + 30:
        return "morning_peak"
    if 9 * 60 + 30 <= hm < 16 * 60 + 30:
        return "daytime"
    if 16 * 60 + 30 <= hm < 19 * 60 + 30:
        return "evening_peak"
    return "night"


_VERTICAL_FOOD_TOPICS: tuple[str, ...] = (
    "潮汕牛肉火锅",
    "潮汕火锅",
    "牛肉火锅",
    "铜锅涮肉",
    "市井火锅",
    "老火锅",
    "鱼火锅",
    "火锅",
    "串串香",
    "串串",
    "齐齐哈尔烤肉",
    "韩式烤肉",
    "日式烧肉",
    "炭火烤肉",
    "烤肉",
    "烧烤",
    "小龙虾",
    "烤鱼",
    "酸菜鱼",
    "水煮鱼",
    "臭鳜鱼",
    "毛血旺",
    "辣子鸡",
    "白斩鸡",
    "新疆手抓饭",
    "手抓饭",
    "大盘鸡",
    "新疆菜",
    "川湘菜",
    "川菜",
    "湘菜",
    "粤菜",
    "东北菜",
    "西北菜",
    "云南菜",
    "贵州菜",
    "东南亚菜",
    "泰国菜",
    "居酒屋",
    "日料",
    "寿司",
    "刺身",
    "韩料",
    "西餐",
    "牛排",
    "披萨",
    "意面",
    "汉堡",
    "bistro",
    "brunch",
    "早茶",
    "茶餐厅",
    "海鲜",
    "自助餐",
    "素食",
    "轻食",
    "咖啡",
    "奶茶",
    "甜品",
    "糖水",
    "蛋糕",
    "烘焙",
    "面包",
    "小酒馆",
    "酒吧",
    "双交面",
    "奥灶面",
    "三虾面",
    "蟹黄面",
    "干挑面",
    "大肉面",
    "牛肉面",
    "拉面",
    "螺蛳粉",
    "米粉",
    "米线",
    "面馆",
    "馄饨",
    "小笼包",
    "汤包",
    "生煎",
    "锅贴",
    "烧麦",
    "早点",
    "早餐",
    "夜宵",
    "宵夜",
)

_SPECIFIC_DISH_HEAD_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,4}(?:鱼|鸡|鸭|鹅|牛蛙|肥肠|排骨|猪脚|蹄髈|暖锅|砂锅|煲|粉|面|饺|粥|饼))"
)
_GENERIC_CUISINE_WORDS = frozenset({
    "本地菜",
    "当地菜",
    "家常菜",
    "本帮菜",
    "苏帮菜",
    "江浙菜",
    "私房菜",
    "特色菜",
    "招牌菜",
    "下饭菜",
    "江湖菜",
    "融合菜",
    "中国菜",
    "好吃面",
    "什么面",
})


def compute_xhs_public_pool_key(
    raw_query: str,
    *,
    target_city: str | None = None,
    target_district: str | None = None,
) -> tuple[str, str, str, str]:
    """Derive `(pool_key, norm_city, norm_district, topic_scope)` for cross-user raw XHS note reuse.

    Maps arbitrary conversational personal preferences ("适合朋友聚餐、味道鲜香不甜腻", "不吃辣",
    "重口味苍蝇馆子 人均60以内") deterministically to `general_food`, while isolating explicit
    vertical cuisines or specific dishes ("潮汕牛肉火锅", "烧烤", "双交面", "新疆手抓饭") under
    `topic:<canonical_topic>`.
    """

    city = normalize_geo_city(target_city)
    district = str(target_district or "").strip()
    q_norm = str(raw_query or "").strip().casefold()

    matched_topic = ""
    for topic in _VERTICAL_FOOD_TOPICS:
        if topic in q_norm:
            matched_topic = "夜宵" if topic == "宵夜" else topic
            break

    if not matched_topic:
        for m in _SPECIFIC_DISH_HEAD_RE.finditer(q_norm):
            cand = m.group(1)
            if cand not in _GENERIC_CUISINE_WORDS and not any(
                bad in cand for bad in ("推荐", "什么", "哪家", "本地", "当地", "适合", "不吃", "不要")
            ):
                matched_topic = cand
                break

    topic_scope = f"topic:{matched_topic}" if matched_topic else "general_food"
    dist_norm = district.casefold()
    pool_key = f"xhs_pool:{city}|{dist_norm}|{topic_scope}"
    return pool_key, city, district, topic_scope


def count_nested_comments(raw_comments: Any) -> int:
    if not isinstance(raw_comments, (list, tuple)):
        return 0
    total = 0
    stack: list[Mapping[str, Any]] = [c for c in raw_comments if isinstance(c, Mapping)]
    seen: set[str] = set()
    while stack:
        item = stack.pop(0)
        cid = str(item.get("comment_id") or item.get("id") or "")
        if cid:
            if cid in seen:
                continue
            seen.add(cid)
        if item.get("content") or item.get("text") or item.get("comment"):
            total += 1
        for rk in ("replies_detail", "sub_comments", "subComments", "reply_list"):
            sub = item.get(rk)
            if isinstance(sub, (list, tuple)):
                for s in sub:
                    if isinstance(s, Mapping):
                        stack.append(s)
    return total


def _ensure_json_obj(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return val


def _as_float(val: Any) -> float | None:
    if val in (None, "") or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


class SharedKnowledgeStore:
    """High-concurrency PostgreSQL + Redis + L0 store for public XHS evidence and Geo direct-serve."""

    def __init__(self, *, allow_memory_only: bool = False) -> None:
        self._allow_memory_only = allow_memory_only
        self._redis_client: Any = None
        self._redis_loop: Any = None
        self._redis_checked = False

    def clear_memory_cache(self) -> None:
        _L0_XHS_NOTES.clear()
        _L0_XHS_POOLS.clear()
        _L0_GEO_PLACES.clear()
        _L0_GEO_ROUTES.clear()

    @property
    def xhs_enabled(self) -> bool:
        return _env_bool("SHARED_XHS_CACHE_ENABLED", True)

    @property
    def geo_enabled(self) -> bool:
        return _env_bool("SHARED_GEO_CACHE_ENABLED", True)

    @property
    def xhs_note_ttl_seconds(self) -> int:
        return _env_int("SHARED_XHS_NOTE_TTL_HOURS", 336) * 3600

    @property
    def xhs_pool_ttl_seconds(self) -> int:
        return _env_int("SHARED_XHS_POOL_TTL_HOURS", 72) * 3600

    @property
    def xhs_pool_min_comments(self) -> int:
        return _env_int("SHARED_XHS_POOL_MIN_COMMENTS", 25)

    @property
    def geo_place_ttl_seconds(self) -> int:
        return _env_int("SHARED_GEO_PLACE_TTL_DAYS", 180) * 86400

    @property
    def geo_route_ttl_seconds(self) -> int:
        return _env_int("SHARED_GEO_ROUTE_TTL_DAYS", 14) * 86400

    async def _get_redis(self) -> Any:
        current_loop = asyncio.get_running_loop()
        if self._redis_checked and self._redis_loop is current_loop:
            return self._redis_client
        self._redis_checked = True
        self._redis_loop = current_loop
        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            r_host = os.getenv("REDIS_HOST")
            if r_host:
                r_port = os.getenv("REDIS_PORT", "6379")
                r_db = os.getenv("REDIS_DB", "0")
                redis_url = f"redis://{r_host}:{r_port}/{r_db}"
        if not redis_url:
            return None
        try:
            from redis import asyncio as aioredis

            client = aioredis.from_url(redis_url, decode_responses=True)
            await client.ping()
            self._redis_client = client
        except Exception as exc:
            logger.debug(f"SharedKnowledgeStore Redis unavailable, using PG/L0: {exc}")
            self._redis_client = None
        return self._redis_client

    async def _get_pg_pool_and_storage(self) -> tuple[Any, Any]:
        try:
            storage = await get_user_storage_service()
        except Exception:
            return None, None
        pool = storage.pool
        if not storage.is_initialized or pool is None:
            ensure_fn = getattr(storage, "ensure_active_pool", None)
            if callable(ensure_fn):
                try:
                    pool = await ensure_fn()
                except Exception:
                    pool = None
        if not storage.is_initialized or pool is None:
            return None, storage
        return pool, storage

    async def _is_active_runtime(self) -> bool:
        if self._allow_memory_only:
            return True
        redis_client = await self._get_redis()
        if redis_client is not None:
            return True
        pool, _ = await self._get_pg_pool_and_storage()
        return pool is not None

    # =========================================================================
    # Part 1: Cross-User Raw XHS Notes & Public Search Pools
    # =========================================================================

    @staticmethod
    def _redis_xhs_note_key(note_id: str) -> str:
        return f"shared:xhs:note:{note_id}"

    @staticmethod
    def _redis_xhs_pool_key(pool_key: str) -> str:
        digest = hashlib.sha1(pool_key.encode("utf-8")).hexdigest()[:20]
        return f"shared:xhs:pool:{digest}"

    async def get_cached_xhs_note(
        self,
        note_id: str,
        *,
        require_details: bool = False,
        require_comments: bool = True,
    ) -> dict[str, Any] | None:
        if not self.xhs_enabled or not await self._is_active_runtime():
            return None
        nid = str(note_id or "").strip()
        if not nid:
            return None

        ttl_sec = self.xhs_note_ttl_seconds
        now_ts = time.time()

        def _satisfies(entry: Mapping[str, Any]) -> dict[str, Any] | None:
            fetched_ts = _as_float(entry.get("fetched_ts")) or 0.0
            if fetched_ts > 0 and (now_ts - fetched_ts) > ttl_sec:
                return None
            if require_details and not bool(entry.get("has_details")):
                return None
            if require_comments and not bool(entry.get("has_comments")):
                return None
            note_obj = entry.get("note_payload")
            if not isinstance(note_obj, Mapping):
                return None
            merged = deepcopy(dict(note_obj))
            comms = entry.get("comments_payload")
            if isinstance(comms, list) and comms:
                merged["comments"] = deepcopy(comms)
            c_cnt = int(entry.get("comment_count") or count_nested_comments(merged.get("comments")))
            merged["comment_collected_count"] = c_cnt
            merged["comment_count"] = max(int(merged.get("comment_count") or 0), c_cnt)
            merged["shared_cache_hit"] = True
            return merged

        l0 = _L0_XHS_NOTES.get(nid)
        if l0 is not None:
            hit = _satisfies(l0)
            if hit is not None:
                return hit

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(self._redis_xhs_note_key(nid))
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, Mapping):
                        _L0_XHS_NOTES[nid] = dict(parsed)
                        hit = _satisfies(parsed)
                        if hit is not None:
                            return hit
            except Exception as exc:
                logger.debug(f"Redis get_cached_xhs_note failed for {nid}: {exc}")

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None:
            try:
                cutoff = datetime.now(UTC) - timedelta(seconds=ttl_sec)
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        UPDATE shared_xhs_notes
                        SET hit_count = hit_count + 1
                        WHERE note_id = $1 AND updated_at >= $2
                        RETURNING note_id, city, title, note_payload, comments_payload,
                                  comment_count, has_details, has_comments,
                                  EXTRACT(EPOCH FROM updated_at) AS fetched_ts
                        """,
                        nid,
                        cutoff,
                    )
                if row is not None:
                    entry = {
                        "note_id": str(row["note_id"]),
                        "city": str(row["city"] or ""),
                        "title": str(row["title"] or ""),
                        "note_payload": _ensure_json_obj(row["note_payload"], {}),
                        "comments_payload": _ensure_json_obj(row["comments_payload"], []),
                        "comment_count": int(row["comment_count"] or 0),
                        "has_details": bool(row["has_details"]),
                        "has_comments": bool(row["has_comments"]),
                        "fetched_ts": float(row["fetched_ts"] or now_ts),
                    }
                    _L0_XHS_NOTES[nid] = entry
                    if redis_client is not None:
                        try:
                            await redis_client.set(
                                self._redis_xhs_note_key(nid),
                                json.dumps(entry, ensure_ascii=False, default=str),
                                ex=min(ttl_sec, 86400),
                            )
                        except Exception:
                            pass
                    return _satisfies(entry)
            except Exception as exc:
                logger.debug(f"PG get_cached_xhs_note failed for {nid}: {exc}")

        return None

    async def save_xhs_notes_batch(
        self,
        notes: Sequence[Mapping[str, Any]],
        *,
        city: str = "",
        gate_b_policy: SharedCacheGateBPolicy | None = None,
    ) -> list[str]:
        if not self.xhs_enabled or not notes or not await self._is_active_runtime():
            return []

        policy = gate_b_policy or SharedCacheGateBPolicy()
        norm_city = normalize_geo_city(city)
        now_ts = time.time()
        collected_iso = datetime.now(UTC).isoformat()
        saved_ids: list[str] = []
        prepared_rows: list[tuple[Any, ...]] = []
        redis_entries: list[tuple[str, dict[str, Any], int]] = []

        for raw_note in notes:
            if not isinstance(raw_note, Mapping):
                continue
            nid = str(raw_note.get("note_id") or raw_note.get("id") or "").strip()
            if not nid:
                continue
            note_copy = deepcopy(dict(raw_note))
            note_copy.pop("shared_cache_hit", None)
            comments_raw = note_copy.pop("comments", None)
            raw_comments = (
                [dict(c) for c in comments_raw if isinstance(c, Mapping)]
                if isinstance(comments_raw, (list, tuple))
                else []
            )
            card_map = note_copy.get("note_card") if isinstance(note_copy.get("note_card"), Mapping) else {}
            title = str(
                note_copy.get("title")
                or note_copy.get("display_title")
                or card_map.get("display_title")
                or note_copy.get("desc")
                or ""
            ).strip()
            sanitized_text = str(
                note_copy.get("sanitized_text")
                or note_copy.get("desc")
                or note_copy.get("content")
                or title
            ).strip()[:2000]
            public_comments = [
                {
                    "comment_id": str(c.get("comment_id") or c.get("id") or ""),
                    "content": str(c.get("content") or c.get("text") or "").strip()[:500],
                }
                for c in raw_comments
                if str(c.get("content") or c.get("text") or "").strip()
            ]
            # Per-item Gate B check including raw_note keys (catches credentials/private scopes) + strict whitelist projection!
            candidate_payload = {
                **note_copy,
                "note_id": nid,
                "city": norm_city,
                "title": title,
                "sanitized_text": sanitized_text,
                "public_comments": public_comments,
                "collected_at": str(note_copy.get("collected_at") or collected_iso),
                "source_channel": str(note_copy.get("source_channel") or "xhs"),
            }
            decision = policy.evaluate("xhs", candidate_payload)
            if not decision.allow_shared_all_layers:
                logger.debug(
                    f"[SharedKnowledgeStore] Gate B blocked XHS note {nid}: {decision.reason}"
                )
                continue

            # Persist strictly the Gate B whitelisted fields (`filtered_payload`) across all 3 layers!
            filtered_note = dict(decision.filtered_payload)
            filtered_comments = list(filtered_note.pop("public_comments", []) or [])
            c_count = count_nested_comments(filtered_comments)
            has_details = bool(filtered_note.get("sanitized_text"))
            has_comments = len(filtered_comments) > 0
            effective_ttl = min(self.xhs_note_ttl_seconds, max(1, decision.retention_ttl_seconds))

            entry = {
                "note_id": nid,
                "city": str(filtered_note.get("city") or norm_city),
                "title": str(filtered_note.get("title") or title),
                "note_payload": filtered_note,
                "comments_payload": filtered_comments,
                "comment_count": c_count,
                "has_details": has_details,
                "has_comments": has_comments,
                "fetched_ts": now_ts,
            }
            _L0_XHS_NOTES[nid] = entry
            redis_entries.append((nid, entry, effective_ttl))
            saved_ids.append(nid)
            prepared_rows.append(
                (
                    nid,
                    entry["city"],
                    entry["title"],
                    json.dumps(filtered_note, ensure_ascii=False, default=str),
                    json.dumps(filtered_comments, ensure_ascii=False, default=str),
                    c_count,
                    has_details,
                    has_comments,
                )
            )

        if not saved_ids:
            return []

        redis_client = await self._get_redis()
        if redis_client is not None:
            for nid, entry, eff_ttl in redis_entries:
                try:
                    await redis_client.set(
                        self._redis_xhs_note_key(nid),
                        json.dumps(entry, ensure_ascii=False, default=str),
                        ex=min(eff_ttl, 86400),
                    )
                except Exception:
                    pass

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None and prepared_rows:
            try:
                async with pool.acquire() as conn:
                    await conn.executemany(
                        """
                        INSERT INTO shared_xhs_notes (
                            note_id, city, title, note_payload, comments_payload,
                            comment_count, has_details, has_comments, fetched_at, updated_at
                        ) VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7, $8, NOW(), NOW())
                        ON CONFLICT (note_id) DO UPDATE SET
                            city = CASE WHEN EXCLUDED.city <> '' THEN EXCLUDED.city ELSE shared_xhs_notes.city END,
                            title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE shared_xhs_notes.title END,
                            note_payload = CASE
                                WHEN EXCLUDED.has_details OR NOT shared_xhs_notes.has_details
                                THEN EXCLUDED.note_payload
                                ELSE shared_xhs_notes.note_payload
                            END,
                            comments_payload = CASE
                                WHEN EXCLUDED.comment_count >= shared_xhs_notes.comment_count
                                THEN EXCLUDED.comments_payload
                                ELSE shared_xhs_notes.comments_payload
                            END,
                            comment_count = GREATEST(shared_xhs_notes.comment_count, EXCLUDED.comment_count),
                            has_details = shared_xhs_notes.has_details OR EXCLUDED.has_details,
                            has_comments = shared_xhs_notes.has_comments OR EXCLUDED.has_comments,
                            updated_at = NOW()
                        """,
                        prepared_rows,
                    )
            except Exception as exc:
                logger.warning(f"PG save_xhs_notes_batch failed: {exc}")

        return saved_ids

    async def get_cached_xhs_search_pool(
        self,
        pool_key: str,
        *,
        min_notes: int = 4,
        min_comments: int | None = None,
    ) -> list[dict[str, Any]] | None:
        if not self.xhs_enabled or not pool_key or not await self._is_active_runtime():
            return None

        req_comments = self.xhs_pool_min_comments if min_comments is None else min_comments
        ttl_sec = self.xhs_pool_ttl_seconds
        now_ts = time.time()
        note_ids: list[str] = []

        l0_pool = _L0_XHS_POOLS.get(pool_key)
        if l0_pool is not None and (now_ts - float(l0_pool.get("fetched_ts") or 0.0)) <= ttl_sec:
            note_ids = [str(x) for x in (l0_pool.get("note_ids") or ()) if str(x)]

        redis_client = await self._get_redis()
        if not note_ids and redis_client is not None:
            try:
                raw = await redis_client.get(self._redis_xhs_pool_key(pool_key))
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, Mapping) and (now_ts - float(parsed.get("fetched_ts") or 0.0)) <= ttl_sec:
                        _L0_XHS_POOLS[pool_key] = dict(parsed)
                        note_ids = [str(x) for x in (parsed.get("note_ids") or ()) if str(x)]
            except Exception as exc:
                logger.debug(f"Redis get_cached_xhs_search_pool failed for {pool_key}: {exc}")

        pool, _ = await self._get_pg_pool_and_storage()
        if not note_ids and pool is not None:
            try:
                cutoff = datetime.now(UTC) - timedelta(seconds=ttl_sec)
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        UPDATE shared_xhs_search_pools
                        SET hit_count = hit_count + 1
                        WHERE pool_key = $1 AND updated_at >= $2
                        RETURNING note_ids, EXTRACT(EPOCH FROM updated_at) AS fetched_ts
                        """,
                        pool_key,
                        cutoff,
                    )
                if row is not None:
                    raw_ids = _ensure_json_obj(row["note_ids"], [])
                    if isinstance(raw_ids, list):
                        note_ids = [str(x) for x in raw_ids if str(x)]
                        pool_entry = {"note_ids": note_ids, "fetched_ts": float(row["fetched_ts"] or now_ts)}
                        _L0_XHS_POOLS[pool_key] = pool_entry
                        if redis_client is not None:
                            try:
                                await redis_client.set(
                                    self._redis_xhs_pool_key(pool_key),
                                    json.dumps(pool_entry, ensure_ascii=False),
                                    ex=min(ttl_sec, 86400),
                                )
                            except Exception:
                                pass
            except Exception as exc:
                logger.debug(f"PG get_cached_xhs_search_pool failed for {pool_key}: {exc}")

        if len(note_ids) < min_notes:
            return None

        assembled: list[dict[str, Any]] = []
        total_comms = 0

        # Batch fetch from PG when available for single-roundtrip efficiency, else L0/Redis
        notes_by_id: dict[str, dict[str, Any]] = {}
        missing_for_pg: list[str] = []
        for nid in note_ids:
            l0_n = _L0_XHS_NOTES.get(nid)
            if l0_n is not None and isinstance(l0_n.get("note_payload"), Mapping):
                note_obj = deepcopy(dict(l0_n["note_payload"]))
                comms = l0_n.get("comments_payload")
                if isinstance(comms, list):
                    note_obj["comments"] = deepcopy(comms)
                c_cnt = int(l0_n.get("comment_count") or count_nested_comments(note_obj.get("comments")))
                note_obj["comment_collected_count"] = c_cnt
                note_obj["comment_count"] = max(int(note_obj.get("comment_count") or 0), c_cnt)
                note_obj["shared_cache_hit"] = True
                notes_by_id[nid] = note_obj
            else:
                missing_for_pg.append(nid)

        if missing_for_pg and pool is not None:
            try:
                note_cutoff = datetime.now(UTC) - timedelta(seconds=self.xhs_note_ttl_seconds)
                async with pool.acquire() as conn:
                    rows = await conn.fetch(
                        """
                        SELECT note_id, city, title, note_payload, comments_payload,
                               comment_count, has_details, has_comments,
                               EXTRACT(EPOCH FROM updated_at) AS fetched_ts
                        FROM shared_xhs_notes
                        WHERE note_id = ANY($1::text[]) AND updated_at >= $2
                        """,
                        missing_for_pg,
                        note_cutoff,
                    )
                for r in rows:
                    rnid = str(r["note_id"])
                    np = _ensure_json_obj(r["note_payload"], {})
                    cp = _ensure_json_obj(r["comments_payload"], [])
                    c_cnt = int(r["comment_count"] or count_nested_comments(cp))
                    entry = {
                        "note_id": rnid,
                        "city": str(r["city"] or ""),
                        "title": str(r["title"] or ""),
                        "note_payload": np,
                        "comments_payload": cp,
                        "comment_count": c_cnt,
                        "has_details": bool(r["has_details"]),
                        "has_comments": bool(r["has_comments"]),
                        "fetched_ts": float(r["fetched_ts"] or now_ts),
                    }
                    _L0_XHS_NOTES[rnid] = entry
                    merged = deepcopy(dict(np)) if isinstance(np, Mapping) else {"note_id": rnid}
                    if isinstance(cp, list):
                        merged["comments"] = deepcopy(cp)
                    merged["comment_collected_count"] = c_cnt
                    merged["comment_count"] = max(int(merged.get("comment_count") or 0), c_cnt)
                    merged["shared_cache_hit"] = True
                    notes_by_id[rnid] = merged
            except Exception as exc:
                logger.debug(f"PG batch note fetch for pool {pool_key} failed: {exc}")

        for idx, nid in enumerate(note_ids, start=1):
            item = notes_by_id.get(nid)
            if item is None:
                continue
            item["search_rank"] = idx
            assembled.append(item)
            total_comms += int(item.get("comment_collected_count") or 0)

        if len(assembled) < min_notes or total_comms < req_comments:
            return None
        return assembled

    async def save_xhs_search_pool(
        self,
        *,
        pool_key: str,
        city: str,
        district: str,
        topic_scope: str,
        raw_query: str,
        notes: Sequence[Mapping[str, Any]],
    ) -> None:
        if not self.xhs_enabled or not pool_key or not notes:
            return

        saved_ids = await self.save_xhs_notes_batch(notes, city=city)
        if not saved_ids:
            return

        total_comms = sum(
            int(n.get("comment_collected_count") or count_nested_comments(n.get("comments")))
            for n in notes
            if isinstance(n, Mapping)
        )
        if total_comms < max(8, self.xhs_pool_min_comments // 2):
            # Avoid registering an empty/rate-limited scrape as a shared pool
            return

        now_ts = time.time()
        ttl_sec = self.xhs_pool_ttl_seconds
        existing_ids: list[str] = []
        existing_queries: list[str] = []

        l0_prev = _L0_XHS_POOLS.get(pool_key)
        if l0_prev is not None:
            existing_ids = [str(x) for x in (l0_prev.get("note_ids") or ()) if str(x)]
            existing_queries = [str(q) for q in (l0_prev.get("raw_queries") or ()) if str(q)]

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None and not existing_ids:
            try:
                async with pool.acquire() as conn:
                    prev_row = await conn.fetchrow(
                        "SELECT note_ids, raw_queries, total_comments FROM shared_xhs_search_pools WHERE pool_key = $1",
                        pool_key,
                    )
                if prev_row is not None:
                    r_ids = _ensure_json_obj(prev_row["note_ids"], [])
                    r_qs = _ensure_json_obj(prev_row["raw_queries"], [])
                    if isinstance(r_ids, list):
                        existing_ids = [str(x) for x in r_ids if str(x)]
                    if isinstance(r_qs, list):
                        existing_queries = [str(q) for q in r_qs if str(q)]
                    total_comms = max(total_comms, int(prev_row["total_comments"] or 0))
            except Exception:
                pass

        merged_ids: list[str] = []
        seen_id_set: set[str] = set()
        for nid in [*saved_ids, *existing_ids]:
            if nid and nid not in seen_id_set:
                seen_id_set.add(nid)
                merged_ids.append(nid)
            if len(merged_ids) >= 28:
                break

        merged_queries = list(existing_queries)
        if raw_query and raw_query not in merged_queries:
            merged_queries.append(raw_query)
            merged_queries = merged_queries[-12:]

        pool_entry = {
            "note_ids": merged_ids,
            "raw_queries": merged_queries,
            "total_comments": total_comms,
            "fetched_ts": now_ts,
        }
        _L0_XHS_POOLS[pool_key] = pool_entry

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.set(
                    self._redis_xhs_pool_key(pool_key),
                    json.dumps(pool_entry, ensure_ascii=False),
                    ex=min(ttl_sec, 86400),
                )
            except Exception:
                pass

        if pool is not None:
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        INSERT INTO shared_xhs_search_pools (
                            pool_key, city, district, topic_scope, raw_queries,
                            note_ids, note_count, total_comments, fetched_at, updated_at
                        ) VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8, NOW(), NOW())
                        ON CONFLICT (pool_key) DO UPDATE SET
                            raw_queries = EXCLUDED.raw_queries,
                            note_ids = EXCLUDED.note_ids,
                            note_count = EXCLUDED.note_count,
                            total_comments = GREATEST(shared_xhs_search_pools.total_comments, EXCLUDED.total_comments),
                            updated_at = NOW()
                        """,
                        pool_key,
                        normalize_geo_city(city),
                        district,
                        topic_scope,
                        json.dumps(merged_queries, ensure_ascii=False),
                        json.dumps(merged_ids, ensure_ascii=False),
                        len(merged_ids),
                        total_comms,
                    )
            except Exception as exc:
                logger.warning(f"PG save_xhs_search_pool failed for {pool_key}: {exc}")

    # =========================================================================
    # Part 2: Persistent Geospatial Direct-Serve Store & Restaurants Bridge
    # =========================================================================

    @staticmethod
    def _redis_geo_place_key(place_key: str) -> str:
        digest = hashlib.sha1(place_key.encode("utf-8")).hexdigest()[:20]
        return f"shared:geo:place:{digest}"

    @staticmethod
    def _redis_geo_route_key(cache_key: str) -> str:
        digest = hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:24]
        return f"shared:geo:route:{digest}"

    async def get_cached_geo_place(
        self,
        keyword: str,
        *,
        city: str = "",
    ) -> dict[str, Any] | None:
        """Direct-serve `geo.resolve_location` from `shared_geo_places` or Dianping `restaurants`."""

        if not self.geo_enabled or not await self._is_active_runtime():
            return None
        pkey = build_geo_place_key(keyword, city)
        if not pkey:
            return None

        ttl_sec = self.geo_place_ttl_seconds
        now_ts = time.time()

        l0 = _L0_GEO_PLACES.get(pkey)
        if l0 is not None and (now_ts - float(l0.get("fetched_ts") or 0.0)) <= ttl_sec:
            resp = deepcopy(dict(l0["response_payload"]))
            resp["cache_hit"] = True
            return resp

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(self._redis_geo_place_key(pkey))
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, Mapping) and isinstance(parsed.get("response_payload"), Mapping):
                        _L0_GEO_PLACES[pkey] = dict(parsed)
                        resp = deepcopy(dict(parsed["response_payload"]))
                        resp["cache_hit"] = True
                        return resp
            except Exception as exc:
                logger.debug(f"Redis get_cached_geo_place failed for {pkey}: {exc}")

        pool, storage = await self._get_pg_pool_and_storage()
        if pool is not None:
            try:
                cutoff = datetime.now(UTC) - timedelta(seconds=ttl_sec)
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        UPDATE shared_geo_places
                        SET hit_count = hit_count + 1
                        WHERE place_key = $1 AND updated_at >= $2
                        RETURNING response_payload, longitude, latitude, canonical_name,
                                  EXTRACT(EPOCH FROM updated_at) AS fetched_ts
                        """,
                        pkey,
                        cutoff,
                    )
                if row is not None:
                    payload = _ensure_json_obj(row["response_payload"], {})
                    if isinstance(payload, Mapping) and payload.get("status") == "ok":
                        entry = {
                            "response_payload": dict(payload),
                            "longitude": float(row["longitude"]),
                            "latitude": float(row["latitude"]),
                            "canonical_name": str(row["canonical_name"] or ""),
                            "fetched_ts": float(row["fetched_ts"] or now_ts),
                        }
                        _L0_GEO_PLACES[pkey] = entry
                        if redis_client is not None:
                            try:
                                await redis_client.set(
                                    self._redis_geo_place_key(pkey),
                                    json.dumps(entry, ensure_ascii=False, default=str),
                                    ex=min(ttl_sec, 604800),
                                )
                            except Exception:
                                pass
                        resp = deepcopy(dict(payload))
                        resp["cache_hit"] = True
                        return resp
            except Exception as exc:
                logger.debug(f"PG get_cached_geo_place failed for {pkey}: {exc}")

        # Bridge with existing Dianping `restaurants` table when coordinates are already known!
        if storage is not None and not pkey.startswith("coord|"):
            lookup_fn = getattr(storage, "get_cached_restaurant_by_name", None)
            if callable(lookup_fn):
                try:
                    rest_row = await lookup_fn(str(keyword).strip())
                except Exception:
                    rest_row = None
                if isinstance(rest_row, Mapping):
                    lng = _as_float(rest_row.get("longitude"))
                    lat = _as_float(rest_row.get("latitude"))
                    r_city = normalize_geo_city(rest_row.get("city") or rest_row.get("region") or "")
                    norm_city = normalize_geo_city(city)
                    city_ok = (not norm_city) or (not r_city) or (norm_city == r_city) or (norm_city in str(rest_row.get("address") or ""))
                    if lng is not None and lat is not None and city_ok:
                        meta = _ensure_json_obj(rest_row.get("profile_metadata"), {})
                        if not isinstance(meta, Mapping):
                            meta = {}
                        r_name = str(rest_row.get("name") or keyword).strip()
                        r_addr = str(meta.get("address") or rest_row.get("region") or "").strip()
                        r_hours = str(meta.get("opening_hours") or "").strip() or None
                        r_rating = _as_float(meta.get("rating") or rest_row.get("rating"))
                        synthesized = {
                            "status": "ok",
                            "provider": "restaurants_db",
                            "coordinate_system": str(rest_row.get("coordinate_system") or "GCJ-02"),
                            "query": str(keyword).strip(),
                            "count": 1,
                            "items": [
                                {
                                    "poi_id": None,
                                    "name": r_name,
                                    "address": r_addr,
                                    "city": r_city or norm_city,
                                    "district": str(meta.get("district") or rest_row.get("region") or ""),
                                    "business_area": str(meta.get("business_area") or ""),
                                    "category": str(rest_row.get("category") or "餐饮服务"),
                                    "longitude": round(lng, 6),
                                    "latitude": round(lat, 6),
                                    "location": f"{lng:.6f},{lat:.6f}",
                                    "coordinate_system": "GCJ-02",
                                    "tel": str(meta.get("phone") or "") or None,
                                    "business_hours": r_hours,
                                    "rating": r_rating,
                                    "cost_yuan": _as_float(rest_row.get("average_price")),
                                    "distance_m": None,
                                    "source": "restaurants_db",
                                }
                            ],
                        }
                        await self.save_geo_place_result(
                            str(keyword).strip(),
                            city=norm_city or r_city,
                            response_data=synthesized,
                            source_provider="restaurants_db",
                        )
                        synthesized_out = deepcopy(synthesized)
                        synthesized_out["cache_hit"] = True
                        return synthesized_out

        return None

    async def save_geo_place_result(
        self,
        keyword: str,
        *,
        city: str = "",
        response_data: Mapping[str, Any],
        source_provider: str = "gd_mcp",
        gate_b_policy: SharedCacheGateBPolicy | None = None,
    ) -> None:
        if not self.geo_enabled or response_data.get("status") != "ok" or not await self._is_active_runtime():
            return
        items = response_data.get("items")
        if not isinstance(items, list) or not items or not isinstance(items[0], Mapping):
            return

        top = items[0]
        lng = _as_float(top.get("longitude"))
        lat = _as_float(top.get("latitude"))
        if lng is None or lat is None:
            return

        effective_city = normalize_geo_city(city or top.get("city") or "")
        canonical_name = str(top.get("name") or keyword).strip()
        primary_key = build_geo_place_key(keyword, effective_city)
        canonical_key = build_geo_place_key(canonical_name, effective_city) if canonical_name else ""

        # Per-record Gate B check + strict whitelist projection (P1 #12)!
        policy = gate_b_policy or SharedCacheGateBPolicy()
        candidate_place = {
            **dict(top),
            "place_key": primary_key or keyword,
            "city": effective_city,
            "canonical_name": canonical_name,
            "longitude": lng,
            "latitude": lat,
            "coordinate_system": str(top.get("coordinate_system") or response_data.get("coordinate_system") or "GCJ-02"),
            "opening_hours": str(top.get("business_hours") or top.get("opening_hours") or "").strip() or None,
            "collected_at": datetime.now(UTC).isoformat(),
        }
        geo_decision = policy.evaluate("geo", candidate_place)
        if not geo_decision.allow_shared_all_layers:
            logger.debug(f"[SharedKnowledgeStore] Gate B blocked Geo place 3-layer write: {geo_decision.reason}")
            return

        filtered_top = dict(geo_decision.filtered_payload)
        clean_payload = {
            "status": "ok",
            "provider": source_provider,
            "coordinate_system": str(filtered_top.get("coordinate_system") or "GCJ-02"),
            "query": str(keyword).strip(),
            "count": 1,
            "items": [
                {
                    **filtered_top,
                    "name": str(filtered_top.get("canonical_name") or canonical_name),
                    "business_hours": filtered_top.get("opening_hours"),
                }
            ],
        }

        now_ts = time.time()
        ttl_sec = min(self.geo_place_ttl_seconds, max(1, geo_decision.retention_ttl_seconds))
        entry = {
            "response_payload": clean_payload,
            "longitude": lng,
            "latitude": lat,
            "canonical_name": canonical_name,
            "fetched_ts": now_ts,
        }

        keys_to_index = [k for k in dict.fromkeys([primary_key, canonical_key]) if k]
        for k in keys_to_index:
            _L0_GEO_PLACES[k] = entry

        redis_client = await self._get_redis()
        if redis_client is not None:
            for k in keys_to_index:
                try:
                    await redis_client.set(
                        self._redis_geo_place_key(k),
                        json.dumps(entry, ensure_ascii=False, default=str),
                        ex=min(ttl_sec, 604800),
                    )
                except Exception:
                    pass

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None and keys_to_index:
            poi_id = str(top.get("poi_id") or "").strip() or None
            address = str(top.get("address") or "").strip()
            district = str(top.get("district") or "").strip()
            business_area = str(top.get("business_area") or "").strip()
            category = str(top.get("category") or "").strip()
            opening_hours = str(top.get("business_hours") or "").strip() or None
            rating = _as_float(top.get("rating"))
            coord_sys = str(top.get("coordinate_system") or clean_payload.get("coordinate_system") or "GCJ-02")
            payload_json = json.dumps(clean_payload, ensure_ascii=False, default=str)

            rows = [
                (
                    k,
                    effective_city,
                    str(keyword).strip() if k == primary_key else canonical_name,
                    canonical_name,
                    poi_id,
                    lng,
                    lat,
                    coord_sys,
                    address,
                    district,
                    business_area,
                    category,
                    opening_hours,
                    rating,
                    payload_json,
                    source_provider,
                )
                for k in keys_to_index
            ]
            try:
                async with pool.acquire() as conn:
                    await conn.executemany(
                        """
                        INSERT INTO shared_geo_places (
                            place_key, city, query_text, canonical_name, poi_id,
                            longitude, latitude, coordinate_system, address, district,
                            business_area, category, opening_hours, rating,
                            response_payload, source_provider, fetched_at, updated_at
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                            $11, $12, $13, $14, $15::jsonb, $16, NOW(), NOW()
                        )
                        ON CONFLICT (place_key) DO UPDATE SET
                            canonical_name = EXCLUDED.canonical_name,
                            poi_id = COALESCE(EXCLUDED.poi_id, shared_geo_places.poi_id),
                            longitude = EXCLUDED.longitude,
                            latitude = EXCLUDED.latitude,
                            address = CASE WHEN EXCLUDED.address <> '' THEN EXCLUDED.address ELSE shared_geo_places.address END,
                            opening_hours = COALESCE(EXCLUDED.opening_hours, shared_geo_places.opening_hours),
                            rating = COALESCE(EXCLUDED.rating, shared_geo_places.rating),
                            response_payload = EXCLUDED.response_payload,
                            source_provider = EXCLUDED.source_provider,
                            updated_at = NOW()
                        """,
                        rows,
                    )
            except Exception as exc:
                logger.warning(f"PG save_geo_place_result failed: {exc}")

    async def harvest_place_object(
        self,
        place_obj: Any,
        *,
        fallback_query: str = "",
        city: str = "",
        gate_b_policy: SharedCacheGateBPolicy | None = None,
    ) -> None:
        """Harvest place object into shared geo cache strictly behind Gate B (closes P1 #12 bypass)."""
        if not isinstance(place_obj, Mapping):
            return
        lng = _as_float(place_obj.get("longitude"))
        lat = _as_float(place_obj.get("latitude"))
        name = str(place_obj.get("name") or fallback_query).strip()
        if lng is None or lat is None or not name:
            return
        eff_city = normalize_geo_city(city or place_obj.get("city") or "")
        raw_source = str(place_obj.get("source") or "gd_mcp").strip().lower()
        policy = gate_b_policy or SharedCacheGateBPolicy()
        # Enforce source-domain Gate B check BEFORE touching shared_geo_places!
        if "dianping" in raw_source:
            dp_check = policy.evaluate(
                "dianping",
                {
                    **dict(place_obj),
                    "shop_id": str(place_obj.get("poi_id") or place_obj.get("shop_id") or name),
                    "name": name,
                    "city": eff_city,
                    "collected_at": datetime.now(UTC).isoformat(),
                    "source_channel": raw_source,
                },
            )
            if not dp_check.allow_shared_all_layers:
                logger.debug(
                    f"[SharedKnowledgeStore] Gate B blocked Dianping harvest_place_object: {dp_check.reason}"
                )
                return
        synth = {
            "status": "ok",
            "provider": str(place_obj.get("source") or "gd_mcp"),
            "coordinate_system": str(place_obj.get("coordinate_system") or "GCJ-02"),
            "query": fallback_query or name,
            "count": 1,
            "items": [dict(place_obj)],
        }
        await self.save_geo_place_result(
            fallback_query or name,
            city=eff_city,
            response_data=synth,
            source_provider=str(place_obj.get("source") or "gd_mcp"),
            gate_b_policy=policy,
        )

    async def resolve_endpoint_signature(self, endpoint: Any, *, city: str = "") -> str:
        """Normalize an origin/destination into a ~100m coordinate grid (`grid:120.095,30.868`) when known."""

        raw = str(endpoint or "").strip()
        if not raw:
            return ""
        m_coord = _COORD_PAIR_RE.match(raw)
        if m_coord:
            return f"grid:{float(m_coord.group(1)):.3f},{float(m_coord.group(2)):.3f}"

        cached = await self.get_cached_geo_place(raw, city=city)
        if isinstance(cached, Mapping):
            items = cached.get("items")
            if isinstance(items, list) and items and isinstance(items[0], Mapping):
                lng = _as_float(items[0].get("longitude"))
                lat = _as_float(items[0].get("latitude"))
                if lng is not None and lat is not None:
                    return f"grid:{lng:.3f},{lat:.3f}"

        norm_city = normalize_geo_city(city)
        norm_text = normalize_geo_place_query(raw, norm_city)
        return f"text:{norm_city}:{norm_text}"

    async def _build_geo_operation_keys(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        city: str = "",
    ) -> tuple[str, str, str, str, str, int]:
        """Return `(cache_key, norm_city, mode, origin_sig, dest_sig, ttl_seconds)`."""

        norm_city = normalize_geo_city(arguments.get("city") or city)
        if operation == "geo.route_plan":
            mode = str(arguments.get("mode") or "driving").strip().lower()
            orig_sig = await self.resolve_endpoint_signature(arguments.get("origin"), city=norm_city)
            dest_sig = await self.resolve_endpoint_signature(arguments.get("destination"), city=norm_city)
            strategy = int(arguments.get("strategy", 0) or 0)
            if mode in {"walking", "bicycling", "transit"}:
                t_band = "all"
                ttl = 30 * 86400
            else:
                t_band = current_traffic_time_band()
                ttl = self.geo_route_ttl_seconds
            ckey = f"route|{mode}|{orig_sig}->{dest_sig}|s{strategy}|{t_band}"
            return ckey, norm_city, mode, orig_sig, dest_sig, ttl

        if operation == "geo.distance_matrix":
            mode = str(arguments.get("mode") or "driving").strip().lower()
            origins_raw = arguments.get("origins") or ()
            dests_raw = arguments.get("destinations") or ()
            if isinstance(origins_raw, str):
                origins_raw = [origins_raw]
            if isinstance(dests_raw, str):
                dests_raw = [dests_raw]
            o_sigs = [await self.resolve_endpoint_signature(o, city=norm_city) for o in origins_raw]
            d_sigs = [await self.resolve_endpoint_signature(d, city=norm_city) for d in dests_raw]
            t_band = "all" if mode == "walking" else current_traffic_time_band()
            ttl = 30 * 86400 if mode == "walking" else self.geo_route_ttl_seconds
            ckey = f"matrix|{mode}|{'&'.join(o_sigs)}=>{'&'.join(d_sigs)}|{t_band}"
            return ckey, norm_city, mode, "&".join(o_sigs)[:240], "&".join(d_sigs)[:240], ttl

        if operation == "geo.search_around":
            loc_sig = await self.resolve_endpoint_signature(arguments.get("location"), city=norm_city)
            radius = int(round(int(arguments.get("radius_m", 1500) or 1500) / 100.0) * 100)
            kw = normalize_geo_place_query(arguments.get("keywords") or "", "")
            cat = str(arguments.get("category") or "").strip().casefold()
            ttl = 30 * 86400
            ckey = f"around|{norm_city}|{loc_sig}|r{radius}|{kw}|{cat}"
            return ckey, norm_city, "around", loc_sig, kw, ttl

        if operation == "geo.weather":
            ext = str(arguments.get("extensions") or "base").strip().lower()
            ttl = 1800
            ckey = f"weather|{norm_city}|{ext}"
            return ckey, norm_city, ext, norm_city, "", ttl

        return "", norm_city, "", "", "", 0

    async def get_cached_geo_operation(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        city: str = "",
    ) -> dict[str, Any] | None:
        if not self.geo_enabled or bool(arguments.get("force_refresh")) or not await self._is_active_runtime():
            return None
        if operation == "geo.resolve_location":
            kw = str(arguments.get("keyword") or arguments.get("query") or arguments.get("location") or "").strip()
            return await self.get_cached_geo_place(kw, city=str(arguments.get("city") or city))

        ckey, _, _, _, _, _ = await self._build_geo_operation_keys(operation, arguments, city=city)
        if not ckey:
            return None

        now_ts = time.time()

        def _decorate(payload: Mapping[str, Any]) -> dict[str, Any]:
            out = deepcopy(dict(payload))
            out["cache_hit"] = True
            if operation == "geo.route_plan" and arguments.get("label"):
                out["label"] = str(arguments["label"]).strip()
            return out

        l0 = _L0_GEO_ROUTES.get(ckey)
        if l0 is not None and float(l0.get("expires_ts") or 0.0) >= now_ts:
            return _decorate(l0["response_payload"])

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(self._redis_geo_route_key(ckey))
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, Mapping) and float(parsed.get("expires_ts") or 0.0) >= now_ts:
                        _L0_GEO_ROUTES[ckey] = dict(parsed)
                        return _decorate(parsed["response_payload"])
            except Exception as exc:
                logger.debug(f"Redis get_cached_geo_operation failed for {ckey}: {exc}")

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None:
            try:
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        UPDATE shared_geo_routes
                        SET hit_count = hit_count + 1
                        WHERE cache_key = $1 AND expires_at >= NOW()
                        RETURNING response_payload, EXTRACT(EPOCH FROM expires_at) AS expires_ts
                        """,
                        ckey,
                    )
                if row is not None:
                    payload = _ensure_json_obj(row["response_payload"], {})
                    if isinstance(payload, Mapping) and payload.get("status") == "ok":
                        exp_ts = float(row["expires_ts"] or (now_ts + 3600))
                        entry = {"response_payload": dict(payload), "expires_ts": exp_ts}
                        _L0_GEO_ROUTES[ckey] = entry
                        if redis_client is not None:
                            rem = max(60, int(exp_ts - now_ts))
                            try:
                                await redis_client.set(
                                    self._redis_geo_route_key(ckey),
                                    json.dumps(entry, ensure_ascii=False, default=str),
                                    ex=min(rem, 604800),
                                )
                            except Exception:
                                pass
                        return _decorate(payload)
            except Exception as exc:
                logger.debug(f"PG get_cached_geo_operation failed for {ckey}: {exc}")

        return None

    async def save_geo_operation(
        self,
        operation: str,
        arguments: Mapping[str, Any],
        response_data: Mapping[str, Any],
        *,
        city: str = "",
        gate_b_policy: SharedCacheGateBPolicy | None = None,
    ) -> None:
        if not self.geo_enabled or response_data.get("status") != "ok" or not await self._is_active_runtime():
            return
        # Never persist user's per-request ephemeral GPS routes/origins to ANY shared layer!
        arg_text = json.dumps(dict(arguments), ensure_ascii=False)
        if EPHEMERAL_GPS_ORIGIN_REF in arg_text or arguments.get("consentScope") == "request_only":
            logger.debug("[SharedKnowledgeStore] Gate B blocked ephemeral GPS geo operation across all 3 layers")
            return
        policy = gate_b_policy or SharedCacheGateBPolicy()
        geo_decision = policy.evaluate(
            "geo",
            {
                **dict(arguments),
                "place_key": operation,
                "city": city,
                "canonical_name": operation,
                "collected_at": datetime.now(UTC).isoformat(),
            },
        )
        if not geo_decision.allow_shared_all_layers:
            logger.debug(f"[SharedKnowledgeStore] Gate B blocked Geo op 3-layer write: {geo_decision.reason}")
            return

        eff_city = normalize_geo_city(arguments.get("city") or city)
        if operation == "geo.resolve_location":
            kw = str(arguments.get("keyword") or arguments.get("query") or arguments.get("location") or "").strip()
            if kw:
                await self.save_geo_place_result(kw, city=eff_city, response_data=response_data)
            return

        # Harvest endpoint coordinates into `shared_geo_places` FIRST so `_build_geo_operation_keys`
        # immediately indexes the route under its canonical ~100m physical coordinate grid!
        if operation == "geo.route_plan":
            await self.harvest_place_object(
                response_data.get("origin"),
                fallback_query=str(arguments.get("origin") or ""),
                city=eff_city,
            )
            await self.harvest_place_object(
                response_data.get("destination"),
                fallback_query=str(arguments.get("destination") or ""),
                city=eff_city,
            )
        elif operation == "geo.distance_matrix":
            origins_arg = arguments.get("origins") or ()
            dests_arg = arguments.get("destinations") or ()
            for idx, orig_obj in enumerate(response_data.get("origins") or ()):
                fb = str(origins_arg[idx]) if isinstance(origins_arg, Sequence) and not isinstance(origins_arg, str) and idx < len(origins_arg) else ""
                await self.harvest_place_object(orig_obj, fallback_query=fb, city=eff_city)
            for idx, dest_obj in enumerate(response_data.get("destinations") or ()):
                fb = str(dests_arg[idx]) if isinstance(dests_arg, Sequence) and not isinstance(dests_arg, str) and idx < len(dests_arg) else ""
                await self.harvest_place_object(dest_obj, fallback_query=fb, city=eff_city)
        elif operation == "geo.search_around":
            await self.harvest_place_object(
                response_data.get("center"),
                fallback_query=str(arguments.get("location") or ""),
                city=eff_city,
            )

        ckey, norm_city, mode, orig_sig, dest_sig, ttl_sec = await self._build_geo_operation_keys(
            operation,
            arguments,
            city=eff_city,
        )
        ttl_sec = min(ttl_sec, max(0, geo_decision.retention_ttl_seconds))
        if not ckey or ttl_sec <= 0:
            return

        clean_payload = deepcopy(dict(response_data))
        clean_payload.pop("cache_hit", None)

        now_ts = time.time()
        exp_ts = now_ts + ttl_sec
        entry = {"response_payload": clean_payload, "expires_ts": exp_ts}
        _L0_GEO_ROUTES[ckey] = entry

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.set(
                    self._redis_geo_route_key(ckey),
                    json.dumps(entry, ensure_ascii=False, default=str),
                    ex=min(ttl_sec, 604800),
                )
            except Exception:
                pass

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is not None:
            t_band = ckey.rsplit("|", 1)[-1] if "|" in ckey else "all"
            expires_dt = datetime.now(UTC) + timedelta(seconds=ttl_sec)
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        INSERT INTO shared_geo_routes (
                            cache_key, operation, city, mode, origin_sig, dest_sig,
                            time_band, response_payload, ttl_seconds, fetched_at, expires_at
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8::jsonb, $9, NOW(), $10
                        )
                        ON CONFLICT (cache_key) DO UPDATE SET
                            response_payload = EXCLUDED.response_payload,
                            ttl_seconds = EXCLUDED.ttl_seconds,
                            fetched_at = NOW(),
                            expires_at = EXCLUDED.expires_at
                        """,
                        ckey,
                        operation,
                        norm_city,
                        mode,
                        orig_sig[:250],
                        dest_sig[:250],
                        t_band[:32],
                        json.dumps(clean_payload, ensure_ascii=False, default=str),
                        ttl_sec,
                        expires_dt,
                    )
            except Exception as exc:
                logger.warning(f"PG save_geo_operation failed for {ckey}: {exc}")

    async def backfill_from_existing_tables(self) -> dict[str, int]:
        """Idempotently seed `shared_xhs_*` and `shared_geo_places` from historical `session_evidence_corpus` and `restaurants`."""

        pool, _ = await self._get_pg_pool_and_storage()
        if pool is None:
            return {"seeded_pools": 0, "seeded_notes": 0, "seeded_places": 0}

        seeded_pools = 0
        seeded_notes = 0
        seeded_places = 0

        try:
            async with pool.acquire() as conn:
                corpus_rows = await conn.fetch(
                    """
                    SELECT target_city, target_district, turn_queries, notes, comments
                    FROM session_evidence_corpus
                    WHERE jsonb_array_length(notes) >= 4 AND jsonb_array_length(comments) >= 15
                    ORDER BY updated_at ASC
                    """
                )
            for crow in corpus_rows:
                city = normalize_geo_city(crow["target_city"] or "")
                district = str(crow["target_district"] or "").strip()
                if not city:
                    continue
                t_queries = _ensure_json_obj(crow["turn_queries"], [])
                first_q = str(t_queries[0]).strip() if isinstance(t_queries, list) and t_queries else f"{city} 本地美食"
                raw_notes = _ensure_json_obj(crow["notes"], [])
                raw_comms = _ensure_json_obj(crow["comments"], [])
                if not isinstance(raw_notes, list) or not isinstance(raw_comms, list):
                    continue
                comms_by_nid: dict[str, list[dict[str, Any]]] = {}
                for c in raw_comms:
                    if not isinstance(c, Mapping):
                        continue
                    cnid = str(c.get("note_id") or "").strip()
                    ctext = str(c.get("text") or c.get("content") or "").strip()
                    if not cnid or not ctext or cnid.startswith("corpus_"):
                        continue
                    comms_by_nid.setdefault(cnid, []).append(
                        {
                            "comment_id": str(c.get("comment_id") or c.get("id") or f"seed_{len(comms_by_nid.get(cnid, ()))}"),
                            "content": ctext,
                        }
                    )
                reconstructed: list[dict[str, Any]] = []
                for n in raw_notes:
                    if not isinstance(n, Mapping):
                        continue
                    nid = str(n.get("note_id") or n.get("id") or "").strip()
                    if not nid or nid.startswith("corpus_"):
                        continue
                    n_comms = comms_by_nid.get(nid, [])
                    reconstructed.append(
                        {
                            "note_id": nid,
                            "title": str(n.get("title") or ""),
                            "url": str(n.get("url") or ""),
                            "desc": str(n.get("title") or ""),
                            "comments": n_comms,
                            "comment_collected_count": len(n_comms),
                            "comment_count": max(int(n.get("comment_count") or 0), len(n_comms)),
                        }
                    )
                if len(reconstructed) >= 4:
                    pk, nc, nd, ts = compute_xhs_public_pool_key(first_q, target_city=city, target_district=district)
                    await self.save_xhs_search_pool(
                        pool_key=pk,
                        city=nc,
                        district=nd,
                        topic_scope=ts,
                        raw_query=first_q,
                        notes=reconstructed,
                    )
                    seeded_pools += 1
                    seeded_notes += len(reconstructed)
        except Exception as exc:
            logger.warning(f"Backfill XHS from session_evidence_corpus warning: {exc}")

        try:
            async with pool.acquire() as conn:
                rest_rows = await conn.fetch(
                    """
                    SELECT name, region, category, average_price, longitude, latitude,
                           coordinate_system, profile_metadata
                    FROM restaurants
                    WHERE longitude IS NOT NULL AND latitude IS NOT NULL
                    """
                )
            for rrow in rest_rows:
                lng = _as_float(rrow["longitude"])
                lat = _as_float(rrow["latitude"])
                rname = str(rrow["name"] or "").strip()
                if lng is None or lat is None or not rname:
                    continue
                meta = _ensure_json_obj(rrow["profile_metadata"], {})
                if not isinstance(meta, Mapping):
                    meta = {}
                rcity = normalize_geo_city(meta.get("city") or rrow["region"] or "")
                await self.harvest_place_object(
                    {
                        "name": rname,
                        "address": str(meta.get("address") or rrow["region"] or ""),
                        "city": rcity,
                        "district": str(meta.get("district") or rrow["region"] or ""),
                        "business_area": str(meta.get("business_area") or ""),
                        "category": str(rrow["category"] or "餐饮服务"),
                        "longitude": round(lng, 6),
                        "latitude": round(lat, 6),
                        "location": f"{lng:.6f},{lat:.6f}",
                        "coordinate_system": str(rrow["coordinate_system"] or "GCJ-02"),
                        "business_hours": str(meta.get("opening_hours") or "") or None,
                        "rating": _as_float(meta.get("rating")),
                        "cost_yuan": _as_float(rrow["average_price"]),
                        "source": "restaurants_db",
                    },
                    fallback_query=rname,
                    city=rcity,
                )
                seeded_places += 1
        except Exception as exc:
            logger.warning(f"Backfill Geo from restaurants warning: {exc}")

        return {
            "seeded_pools": seeded_pools,
            "seeded_notes": seeded_notes,
            "seeded_places": seeded_places,
        }

    async def purge_expired_shared_records(self) -> dict[str, int]:
        """Delete expired rows across shared XHS & Geo PostgreSQL tables per retention TTL (P1 #12)."""
        pool, _ = await self._get_pg_pool_and_storage()
        if pool is None:
            return {"xhs_notes": 0, "xhs_pools": 0, "geo_places": 0, "geo_routes": 0}
        now_utc = datetime.now(UTC)
        xhs_note_cutoff = now_utc - timedelta(seconds=self.xhs_note_ttl_seconds)
        xhs_pool_cutoff = now_utc - timedelta(seconds=self.xhs_pool_ttl_seconds)
        geo_place_cutoff = now_utc - timedelta(seconds=self.geo_place_ttl_seconds)
        counts = {"xhs_notes": 0, "xhs_pools": 0, "geo_places": 0, "geo_routes": 0}
        try:
            async with pool.acquire() as conn:
                r1 = await conn.fetch(
                    "DELETE FROM shared_xhs_notes WHERE updated_at < $1 RETURNING note_id",
                    xhs_note_cutoff,
                )
                r2 = await conn.fetch(
                    "DELETE FROM shared_xhs_search_pools WHERE updated_at < $1 RETURNING pool_key",
                    xhs_pool_cutoff,
                )
                r3 = await conn.fetch(
                    "DELETE FROM shared_geo_places WHERE updated_at < $1 RETURNING place_key",
                    geo_place_cutoff,
                )
                r4 = await conn.fetch(
                    "DELETE FROM shared_geo_routes WHERE expires_at < NOW() RETURNING cache_key",
                )
                counts = {
                    "xhs_notes": len(r1),
                    "xhs_pools": len(r2),
                    "geo_places": len(r3),
                    "geo_routes": len(r4),
                }
        except Exception as exc:
            logger.debug(f"[SharedKnowledgeStore] purge_expired_shared_records warning: {exc}")
        return counts


_SHARED_KNOWLEDGE_STORE: SharedKnowledgeStore | None = None


def get_shared_knowledge_store() -> SharedKnowledgeStore:
    global _SHARED_KNOWLEDGE_STORE
    if _SHARED_KNOWLEDGE_STORE is None:
        _SHARED_KNOWLEDGE_STORE = SharedKnowledgeStore()
    return _SHARED_KNOWLEDGE_STORE


__all__ = [
    "SharedKnowledgeStore",
    "build_geo_place_key",
    "compute_xhs_public_pool_key",
    "count_nested_comments",
    "current_traffic_time_band",
    "get_shared_knowledge_store",
    "normalize_geo_city",
    "normalize_geo_place_query",
]
