"""LLM-backed semantic candidate extraction and geo-aware Dianping entity resolution.

This module upgrades Food research from brittle suffix-regex slicing and naive
substring matching to:
1. Batched ``deepseek-v4.1-flash`` (via ``LLMService``) comment candidate extraction
   with strict prompt-cuisine alignment, positive/avoid polarity separation, and
   brand vs. location-modifier decoupling.
2. Homophone/alias-tolerant cross-comment entity canonicalization (e.g. ``阿建烧烤``
   + ``月泊湾阿健烧烤`` -> ``阿健烧烤``).
3. Multi-feature (brand kernel + district/sub-area gazetteer + category guard) scoring
   combined with a single batched LLM entity-linking pass so mentions like
   ``虎丘区老王饭店`` reliably match Dianping ``老王饭店家常菜`` (address ``虎丘区xx``)
   while demoting and explicitly labeling cross-district shops such as
   ``位于相城区（非虎丘）``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

AsyncJsonLLMCaller = Callable[[str, str], Awaitable[str]]

# ---------------------------------------------------------------------------
# Administrative & business-area gazetteer (Suzhou focus + major cities)
# ---------------------------------------------------------------------------

SUZHOU_DISTRICT_ALIASES: dict[str, tuple[str, ...]] = {
    "虎丘区": (
        "虎丘区",
        "虎丘",
        "高新区",
        "苏州新区",
        "新区",
        "狮山",
        "枫桥",
        "浒关",
        "浒墅关",
        "科技城",
        "通安",
        "横塘",
        "马涧",
        "白马涧",
        "塔园路",
        "邓尉路",
        "滨河路",
        "淮海街",
        "狮山路",
        "竹园路",
        "月泊湾",
        "枫津大街",
        "金亿城",
        "绿宝广场",
        "泉屋",
        "美罗新区",
        "龙湖狮山天街",
        "狮山天街",
    ),
    "姑苏区": (
        "姑苏区",
        "姑苏",
        "平江区",
        "沧浪区",
        "金阊区",
        "观前街",
        "观前",
        "平江路",
        "十全街",
        "山塘街",
        "七里山塘",
        "石路",
        "阊门",
        "西中市",
        "景德路",
        "学士街",
        "学士路",
        "南新路",
        "白塔西路",
        "西北街",
        "嘉余坊",
        "凤凰街",
        "干将路",
        "人民路",
        "三元三村",
        "三元新村",
        "双塔",
        "盘门",
        "南门",
        "西园",
        "留园",
    ),
    "工业园区": (
        "工业园区",
        "苏州工业园区",
        "苏州园区",
        "园区",
        "湖西",
        "湖东",
        "金鸡湖",
        "独墅湖",
        "双湖",
        "双湖广场",
        "斜塘",
        "胜浦",
        "唯亭",
        "娄葑",
        "苏州中心",
        "东方之门",
        "李公堤",
        "圆融",
        "时代广场",
        "诚品",
        "久光",
        "新光天地",
        "星海",
        "邻里中心",
    ),
    "吴中区": (
        "吴中区",
        "吴中",
        "木渎",
        "越溪",
        "郭巷",
        "甪直",
        "长桥",
        "胥口",
        "光福",
        "金庭",
        "东山",
        "太湖新城",
        "世贸运河城",
        "宝带路",
        "尹山湖",
        "独墅湖高教区",
    ),
    "相城区": (
        "相城区",
        "相城",
        "元和",
        "活力岛",
        "高铁新城",
        "黄桥",
        "太平",
        "渭塘",
        "阳澄湖",
        "望亭",
        "黄埭",
        "春申湖",
        "大悦春风里",
        "天虹相城",
    ),
    "吴江区": (
        "吴江区",
        "吴江",
        "松陵",
        "同里",
        "黎里",
        "盛泽",
        "震泽",
        "平望",
        "汾湖",
        "东太湖",
        "油车路",
        "吴江万象汇",
    ),
    "昆山市": ("昆山市", "昆山", "玉山镇", "花桥", "周庄", "千灯", "锦溪", "巴城"),
    "常熟市": ("常熟市", "常熟", "虞山", "沙家浜"),
    "太仓市": ("太仓市", "太仓", "浏河", "沙溪"),
    "张家港市": ("张家港市", "张家港", "杨舍"),
}

GENERIC_DISTRICT_PATTERNS = re.compile(
    r"([\u4e00-\u9fa5]{2,5}(?:区|县|县级市|新区|园区))"
)

_NON_ADMIN_ZONE_KEYWORDS = (
    "社区", "小区", "景区", "街区", "片区", "评论区", "盲区", "误区", "校区", "院区", "厂区", "服务区",
    "花园", "新村", "公寓", "广场", "大厦", "商场", "中心",
)
_NON_ADMIN_ZONE_SUFFIXES = (
    "南区", "北区", "东区", "西区", "中区", "一区", "二区", "三区", "四区", "五区", "六区",
)


def _is_valid_admin_district(cand: str) -> bool:
    if not cand or len(cand) < 2:
        return False
    if any(kw in cand for kw in _NON_ADMIN_ZONE_KEYWORDS):
        return False
    if cand.endswith(_NON_ADMIN_ZONE_SUFFIXES):
        return False
    return True

CUISINE_SYNONYM_GROUPS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "烧烤",
        ("烧烤", "烤串", "撸串", "大串", "肉串", "羊肉串", "牛肉串", "徐州烧烤", "东北烧烤", "新疆烧烤", "夜宵烧烤", "炸串", "炭烤", "小烧烤", "烤肉", "炭火烤肉"),
        ("鲁菜", "苏帮菜", "本帮菜", "江浙菜", "淮扬菜", "粤菜", "早茶", "茶馆", "咖啡", "甜品", "面包烘焙", "水果生鲜", "馄饨", "汤包", "生煎", "面馆", "拉面", "饸饹面", "砂锅", "汤饭", "素食", "快餐简餐"),
    ),
    (
        "烤肉",
        ("烤肉", "烧肉", "韩式烤肉", "日式烧肉", "齐齐哈尔烤肉", "泥炉烤肉", "火盆烤肉", "美式烤肉", "炭火烤肉", "自助烤肉", "牛排", "烧烤"),
        ("面馆", "馄饨", "汤包", "生煎", "包子", "茶馆", "咖啡", "甜品", "素食", "沙县", "麻辣烫", "轻食"),
    ),
    (
        "火锅",
        ("火锅", "老火锅", "社区火锅", "市井火锅", "地摊火锅", "牛油火锅", "串串", "串串香", "冷锅串串", "铜锅涮肉", "牛肉火锅", "鱼火锅", "美蛙鱼头"),
        ("面馆", "馄饨", "包子", "烧饼", "茶饮", "咖啡", "烘焙", "日料刺身", "西餐牛排"),
    ),
    (
        "面馆",
        ("面", "面馆", "苏式面", "奥灶面", "大肉面", "三虾面", "蟹黄面", "拌面", "拉面"),
        ("火锅", "烤肉", "自助餐", "酒吧", "咖啡", "甜品"),
    ),
)

# Common Chinese homophone character groups encountered in colloquial diner comments
_HOMOPHONE_EQUIV_MAP: dict[str, str] = {
    "建": "健",
    "剑": "健",
    "鉴": "健",
    "久": "玖",
    "九": "玖",
    "圆": "园",
    "源": "园",
    "缘": "园",
    "纪": "记",
    "季": "记",
    "帐": "樟",
    "峰": "丰",
    "锋": "丰",
    "羊": "杨",
    "洋": "杨",
    "宏": "虹",
    "鸿": "虹",
    "红": "虹",
    "胡": "湖",
    "壶": "湖",
    "城": "成",
    "诚": "成",
    "盛": "胜",
    "圣": "胜",
    "林": "琳",
    "霖": "琳",
    "味": "味",
    "斋": "斋",
    "庄": "庄",
    "粧": "庄",
    "新": "鑫",
    "欣": "鑫",
    "州": "洲",
    "舟": "洲",
    "麦": "卖",
}

_BUSINESS_SUFFIX_STRIP_RE = re.compile(
    r"(?:黑牛烤肉料理店|烤肉料理店|牧场烤肉|齐齐哈尔烤肉|炭火烤肉|泥炉烤肉|火盆烤肉|自助烤肉|"
    r"海鲜大排档|大排档|家常菜馆|家常菜|私房菜馆|私房菜|苏帮菜馆|本帮菜馆|川菜馆|湘菜馆|粤菜馆|土菜馆|融合菜|"
    r"烧烤酒馆|烧烤店|烧烤摊|烧烤|烤肉店|烤肉|烧肉店|烧肉|火锅店|老火锅|火锅|串串香|串串|"
    r"汤包馆|小笼包店|小笼包|小笼馆|生煎馆|生煎铺|锅贴店|烧麦店|烧卖店|烧麦|烧卖|面馆|面庄|馄饨店|饺子馆|包子店|包子铺|小吃店|小吃部|快餐店|"
    r"大饭店|老饭店|饭店|大酒店|酒楼|酒家|菜馆|菜庄|餐馆|餐厅|食堂|食府|家宴|老店|总店|分店|店|馆)$"
)

_PURE_NOISE_COMMENT_RE = re.compile(
    r"^(?:@[^\s]+\s*)+$|^(?:蹲|蹲蹲|求|同求|求店名|求地址|求告知|求私|求推荐|插眼|马住|码住|mark|dd|滴滴|哈哈+|不错|好吃|真香|流口水|多少钱|人均多少)[！!？?～~。，,\s]*$",
    re.IGNORECASE,
)


@dataclass
class UserIntentConstraint:
    raw_query: str
    target_city: str = ""
    target_district: str = ""          # Canonical e.g. "虎丘区"
    target_district_short: str = ""    # Short display e.g. "虎丘"
    target_landmark: str = ""          # Specific street/spot e.g. "山塘街", "观前街", "静安寺"
    target_cuisine: str = ""           # e.g. "烧烤", "烤肉", "火锅", or "" if general美食


@dataclass
class SemanticShopCandidate:
    core_brand: str
    aliases: list[str] = field(default_factory=list)
    district_hints: list[str] = field(default_factory=list)
    landmark_hints: list[str] = field(default_factory=list)
    inferred_category: str = ""
    polarity: str = "recommend"        # "recommend" | "mixed" | "avoid"
    matches_user_cuisine: bool = True
    recommended_dishes: list[str] = field(default_factory=list)
    evidence_comment_refs: list[str] = field(default_factory=list)
    evidence_quotes: list[str] = field(default_factory=list)
    negative_quotes: list[str] = field(default_factory=list)
    source_note_titles: list[str] = field(default_factory=list)
    resolved_district: str = ""
    is_cross_district: bool = False
    cross_district_label: str = ""

    @property
    def mention_count(self) -> int:
        return max(len(self.evidence_comment_refs), len(self.evidence_quotes), 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "core_brand": self.core_brand,
            "aliases": list(self.aliases),
            "district_hints": list(self.district_hints),
            "landmark_hints": list(self.landmark_hints),
            "inferred_category": self.inferred_category,
            "polarity": self.polarity,
            "matches_user_cuisine": self.matches_user_cuisine,
            "recommended_dishes": list(self.recommended_dishes),
            "evidence_comment_refs": list(self.evidence_comment_refs),
            "evidence_quotes": list(self.evidence_quotes),
            "negative_quotes": list(self.negative_quotes),
            "source_note_titles": list(self.source_note_titles),
            "resolved_district": self.resolved_district,
            "is_cross_district": self.is_cross_district,
            "cross_district_label": self.cross_district_label,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SemanticShopCandidate:
        return cls(
            core_brand=str(data.get("core_brand") or ""),
            aliases=[str(x) for x in (data.get("aliases") or ()) if str(x)],
            district_hints=[str(x) for x in (data.get("district_hints") or ()) if str(x)],
            landmark_hints=[str(x) for x in (data.get("landmark_hints") or ()) if str(x)],
            inferred_category=str(data.get("inferred_category") or ""),
            polarity=str(data.get("polarity") or "recommend"),
            matches_user_cuisine=data.get("matches_user_cuisine", True) is not False,
            recommended_dishes=[str(x) for x in (data.get("recommended_dishes") or ()) if str(x)],
            evidence_comment_refs=[str(x) for x in (data.get("evidence_comment_refs") or ()) if str(x)],
            evidence_quotes=[str(x) for x in (data.get("evidence_quotes") or ()) if str(x)],
            negative_quotes=[str(x) for x in (data.get("negative_quotes") or ()) if str(x)],
            source_note_titles=[str(x) for x in (data.get("source_note_titles") or ()) if str(x)],
            resolved_district=str(data.get("resolved_district") or ""),
            is_cross_district=bool(data.get("is_cross_district")),
            cross_district_label=str(data.get("cross_district_label") or ""),
        )


@dataclass
class DianpingMatchDecision:
    candidate_brand: str
    matched_shop_id: str | None
    matched_shop_name: str = ""
    matched_item: Mapping[str, Any] | None = None
    confidence: float = 0.0
    resolved_district: str = ""
    is_cross_district: bool = False
    cross_district_label: str = ""
    reason: str = ""


# ---------------------------------------------------------------------------
# Intent & Geo Parsing Helpers
# ---------------------------------------------------------------------------


_NON_GEO_WORDS = frozenset(
    {
        "附近", "周边", "这边", "那边", "这里", "那里", "全城", "全市", "市区",
        "今天", "今晚", "明天", "晚上", "中午", "早上", "夜宵", "周末", "最近", "平时", "日常",
        "上面", "刚才", "之前", "上次", "上回", "以前", "历史", "大家", "朋友", "本地", "当地",
        "正宗", "地道", "好吃", "便宜", "平价", "实惠", "性价比", "环境", "排队", "服务",
        "推荐", "求推荐", "请问", "想要", "想吃", "喜欢", "看看", "查查", "找找", "搜搜",
        "有没有", "有什么", "有哪些", "还有", "除了", "其中", "里面", "稍微", "比较", "偏辣", "清淡",
        "神州", "九州",
    }
)

_CUISINE_STYLE_ONLY_PREFIXES = (
    "重庆火锅", "重庆老火锅", "成都火锅", "东北烧烤", "徐州烧烤", "新疆烧烤",
    "齐齐哈尔烤肉", "潮汕牛肉", "兰州拉面", "沙县小吃", "柳州螺蛳粉", "顺德鱼生",
)

_FRAMED_GEO_RE = re.compile(
    r"(?:^|[，,。！？!?\s]|帮我|请|麻烦)(?:找一下|找几家|推荐一下|推荐几家|推荐点|搜一下|查一下|看看|想去|准备去|打算去|去|来|在|到)\s*"
    r"([\u4e00-\u9fa5]{2,6}?)\s*"
    r"(?:本地人|当地人|本地|当地|好吃的|必吃|地道|老字号|苍蝇馆子|美食|特色|小吃|烧烤|烤肉|火锅|面馆|面条|早茶|夜宵|私房菜|家常菜|本帮菜|苏帮菜|江浙菜|川菜|湘菜|粤菜|海鲜|餐厅|饭店|有啥|有什么|有哪些|哪家|哪里)"
)
_EXPLICIT_CITY_SUFFIX_RE = re.compile(r"(?:^|[，,。！？!?\s去来在到])([\u4e00-\u9fa5]{2,4}?)(?:市|自治州)")
_LEADING_GEO_RE = re.compile(
    r"(?:^|[，,。！？!?\s])([\u4e00-\u9fa5]{2,4}?)"
    r"(?:本地人|当地人|本地|当地|必吃|老字号|苍蝇馆子|美食|有什么好吃|有哪些好吃|哪里有好吃|哪家好吃|烧烤|烤肉|火锅|面馆|早茶|苏帮菜|本帮菜)"
)


def _split_city_and_subarea(raw_place: str) -> str:
    loc = re.sub(r"^[\u4e00-\u9fa5]{2,4}(?:省|自治区)", "", (raw_place or "").strip()).strip()
    if not loc:
        return ""
    if loc.startswith("苏州") and len(loc) > 2:
        return "苏州"
    for canonical_dist, aliases in SUZHOU_DISTRICT_ALIASES.items():
        if loc == canonical_dist or loc in aliases:
            return "苏州"
    m_sub = re.match(
        r"^([\u4e00-\u9fa5]{2,3}?)(?:市)?(?:工业园区|高新区|经开区|新区|园区|[\u4e00-\u9fa5]{1,3}(?:区|县))$",
        loc,
    )
    if m_sub:
        return m_sub.group(1)
    return loc.removesuffix("市")


def _extract_open_geo_city(query: str) -> str:
    """Open-ended, whitelist-free Chinese place extraction from natural query syntax."""
    q = (query or "").strip()
    if not q:
        return ""
    scrubbed = q
    for phrase in _CUISINE_STYLE_ONLY_PREFIXES:
        if phrase in scrubbed and not scrubbed.startswith(phrase[:2] + "本地") and f"在{phrase[:2]}" not in scrubbed and f"去{phrase[:2]}" not in scrubbed:
            if any(v in scrubbed for v in ("想吃", "爱吃", "喜欢吃", "吃点", "来顿", "正宗")):
                scrubbed = scrubbed.replace(phrase, phrase[-2:])

    bad_substrings = (
        "推荐", "一下", "什么", "哪些", "好吃", "附近", "周边", "这边", "那边",
        "上面", "刚才", "之前", "上次", "换几", "换一", "适合", "挑", "店里",
        "搜到", "提到", "看到", "找到", "的", "里", "有", "想", "吃", "喝", "不要", "不吃",
    )
    for pattern in (_FRAMED_GEO_RE, _EXPLICIT_CITY_SUFFIX_RE, _LEADING_GEO_RE):
        for m in pattern.finditer(scrubbed):
            cand = _split_city_and_subarea(m.group(1).strip())
            if not cand or len(cand) < 2 or len(cand) > 4:
                continue
            if cand in _NON_GEO_WORDS or any(bad in cand for bad in bad_substrings):
                continue
            if cand.endswith(("区", "县", "街", "路", "店", "馆")) and cand not in {"景德镇"}:
                continue
            return cand
    return ""


_MEMORY_INTENT_SYSTEM_PROMPT = """你是餐饮智能体的地理与意图记忆解析器。
结合【用户当前输入】、【短期会话记忆（当前活跃城市/区县与历史轮次）】与【长期用户记忆（常驻城市）】，输出本轮餐饮检索的目标地理范围与品类约束。

核心规则：
1. 【支持全国任意城市与县域归属】：不依赖任何固定城市白名单！
   - 若用户明确提到地级市/直辖市/自治州（如“湖州”、“景德镇”、“延吉/延边”、“潮州”、“淄博”），`target_city` 填不带“市”字的标准城市名（如 `"湖州"`、`"景德镇"`）。
   - 若用户提到县/县级市/区（如“长兴面馆”、“安吉土菜”、“昆山奥灶面”、“顺德早茶”、“义乌美食”），自动归属到所属地级市作为 `target_city`（如 `"湖州"`、`"苏州"`、`"佛山"`、`"金华"`），同时将该县/区/县级市填入 `target_district`（如 `"长兴县"`、`"安吉县"`、`"昆山市"`、`"顺德区"`、`"义乌市"`）！
   - 注意区分【就餐地点】与【菜系风味词】：如“在湖州想吃东北烧烤”，`target_city` 是 `"湖州"`，`target_cuisine` 是 `"烧烤"`，绝不可把风味词“东北”当成城市！
2. 【短期会话记忆自动继承与跨城切换】：
   - 若本轮是追问/筛选/对比（如“有没有辣一点的”、“换几家便宜的”、“小乔面馆怎么样”），未提新城市，直接继承 `session_memory.active_city`（若未放宽区域则同时继承 `active_district`），且 `"is_city_switch": false`。
   - 若 `session_memory.active_city` 非空，且本轮明确换到了另一个不同城市，设 `"is_city_switch": true`。
3. 【长期记忆常驻地自然兜底】：
   - 若本轮既未提任何地名，`session_memory.active_city` 也为空，则继承 `long_term_memory.home_city`（若非空），`"is_city_switch": false`。

严格仅输出如下 JSON：
{
  "target_city": "标准地级市/直辖市名（未知填空字符串）",
  "target_district": "区/县/县级市（未限定填空字符串）",
  "target_landmark": "具体商圈/街道/景点（未限定填空字符串）",
  "target_cuisine": "目标美食品类（综合美食不限品类则填空字符串）",
  "is_city_switch": false
}"""


def parse_user_intent_constraints(query: str, fallback_city: str | None = None) -> UserIntentConstraint:
    q = (query or "").strip()
    explicit_city = _extract_open_geo_city(q)
    city = explicit_city or (fallback_city or "")

    district = ""
    district_short = ""
    landmark = ""
    if city == "苏州" or (not explicit_city and any(k[:2] in q for k in SUZHOU_DISTRICT_ALIASES)):
        for canonical_dist, aliases in SUZHOU_DISTRICT_ALIASES.items():
            # Check explicit district name first, then prominent landmarks
            for alias in aliases:
                if len(alias) >= 2 and alias in q:
                    district = canonical_dist
                    if not city:
                        city = "苏州"
                    district_short = canonical_dist.removesuffix("区").removesuffix("市")
                    if alias not in {canonical_dist, district_short, "高新区", "苏州园区", "工业园区"}:
                        landmark = alias
                    break
            if district:
                break
    if not district:
        m_dist = GENERIC_DISTRICT_PATTERNS.search(q)
        if m_dist:
            cand = m_dist.group(1)
            if _is_valid_admin_district(cand):
                district = cand
                district_short = cand.removesuffix("区").removesuffix("县").removesuffix("市")

    matched_cuisines: list[str] = []
    for canonical_c, pos_terms, _ in CUISINE_SYNONYM_GROUPS:
        if any(term in q for term in pos_terms):
            matched_cuisines.append(canonical_c)
    for kw in ("本帮菜", "苏帮菜", "江浙菜", "川菜", "湘菜", "粤菜", "早茶", "海鲜", "日料", "韩料", "小龙虾", "私房菜", "家常菜"):
        if kw in q and kw not in matched_cuisines:
            matched_cuisines.append(kw)
    if not matched_cuisines:
        for fallback_kw in ("小吃", "夜宵"):
            if fallback_kw in q:
                matched_cuisines.append(fallback_kw)
                break
    # Lock strict single-cuisine filtering only when a single cuisine family is requested
    # (note: '烧烤' and '烤肉' overlap on '烤肉'/'烧烤', so collapse that pair if only one term appeared)
    if set(matched_cuisines) == {"烧烤", "烤肉"}:
        cuisine = "烤肉" if ("烤肉" in q and "烧烤" not in q) else "烧烤"
    elif len(matched_cuisines) == 1:
        cuisine = matched_cuisines[0]
    else:
        cuisine = ""

    return UserIntentConstraint(
        raw_query=q,
        target_city=city,
        target_district=district,
        target_district_short=district_short,
        target_landmark=landmark,
        target_cuisine=cuisine,
    )


async def resolve_turn_intent_with_memory(
    query: str,
    *,
    session_city: str = "",
    session_district: str = "",
    home_city: str = "",
    prior_queries: Sequence[str] = (),
    llm_caller: AsyncJsonLLMCaller | None = None,
) -> tuple[UserIntentConstraint, bool]:
    """Resolve turn geo & cuisine constraints natively from query + short/long-term memory."""
    q = (query or "").strip()
    s_city = str(session_city or "").strip().removesuffix("市")
    h_city = str(home_city or "").strip().removesuffix("市")
    s_dist = str(session_district or "").strip()
    det = parse_user_intent_constraints(q, fallback_city=None)

    if llm_caller is not None and q:
        prompt_payload = {
            "current_user_query": q,
            "session_memory": {
                "active_city": s_city,
                "active_district": s_dist,
                "prior_queries": list(prior_queries[-3:]),
            },
            "long_term_memory": {
                "home_city": h_city,
            },
        }
        try:
            raw = await llm_caller(
                _MEMORY_INTENT_SYSTEM_PROMPT,
                json.dumps(prompt_payload, ensure_ascii=False),
            )
            parsed = _parse_json_lenient(raw)
            if isinstance(parsed, Mapping) and "target_city" in parsed:
                llm_city = str(parsed.get("target_city") or "").strip().removesuffix("市")
                llm_dist = str(parsed.get("target_district") or "").strip()
                llm_lm = str(parsed.get("target_landmark") or "").strip()
                llm_cuisine = str(parsed.get("target_cuisine") or "").strip()
                final_city = llm_city or det.target_city or s_city or h_city
                is_switch = bool(
                    parsed.get("is_city_switch")
                    or (s_city and final_city and final_city != s_city)
                )
                final_dist = llm_dist or (det.target_district if not is_switch or llm_city == det.target_city else "")
                if not final_dist and not is_switch and s_dist and not any(
                    w in q for w in ("全城", "全市", "不限区", "其他区", "别的区")
                ):
                    final_dist = s_dist
                dist_short = final_dist.removesuffix("区").removesuffix("县").removesuffix("市") if final_dist else ""
                return (
                    UserIntentConstraint(
                        raw_query=q,
                        target_city=final_city,
                        target_district=final_dist,
                        target_district_short=dist_short,
                        target_landmark=llm_lm or det.target_landmark,
                        target_cuisine=det.target_cuisine or llm_cuisine,
                    ),
                    is_switch,
                )
        except Exception as exc:
            logger.debug("resolve_turn_intent_with_memory fallback to deterministic: %s", exc)

    final_city = det.target_city or s_city or h_city
    is_switch = bool(s_city and det.target_city and det.target_city != s_city)
    final_dist = det.target_district
    if not final_dist and not is_switch and s_dist and not any(
        w in q for w in ("全城", "全市", "不限区", "其他区", "别的区")
    ):
        final_dist = s_dist
    dist_short = final_dist.removesuffix("区").removesuffix("县").removesuffix("市") if final_dist else ""
    return (
        UserIntentConstraint(
            raw_query=q,
            target_city=final_city,
            target_district=final_dist,
            target_district_short=dist_short,
            target_landmark=det.target_landmark,
            target_cuisine=det.target_cuisine,
        ),
        is_switch,
    )


def infer_suzhou_or_city_district(*texts: str | None) -> str:
    """Resolve an administrative district from shop address, business area, branch name, or comment hint."""
    blob = " ".join(str(t) for t in texts if t).strip()
    if not blob:
        return ""
    # Priority 1: Explicit administrative name in address (e.g. '虎丘区', '相城区', '吴江区', '昆山市')
    for canonical_dist in SUZHOU_DISTRICT_ALIASES:
        if canonical_dist in blob:
            return canonical_dist
    # Priority 2: Known sub-districts, business areas, and roads
    for canonical_dist, aliases in SUZHOU_DISTRICT_ALIASES.items():
        for alias in aliases:
            if len(alias) >= 2 and alias in blob:
                return canonical_dist
    for m in GENERIC_DISTRICT_PATTERNS.finditer(blob):
        cand = m.group(1)
        if _is_valid_admin_district(cand):
            return cand
    return ""


def evaluate_cross_district(
    intent: UserIntentConstraint,
    *location_texts: str | None,
) -> tuple[str, bool, str]:
    """Return ``(resolved_district, is_cross_district, cross_district_label)``."""
    resolved = infer_suzhou_or_city_district(*location_texts)
    if not intent.target_district or not resolved:
        return resolved, False, ""
    if resolved == intent.target_district:
        return resolved, False, ""
    short_target = intent.target_district_short or intent.target_district.removesuffix("区")
    return resolved, True, f"位于{resolved}（非{short_target}）"


# ---------------------------------------------------------------------------
# Brand Kernel & Phonetic/Homophone Canonicalization
# ---------------------------------------------------------------------------


def clean_brand_surface(name: str) -> str:
    s = re.sub(r"[\(（][^\)）]*[\)）]", "", str(name or "")).strip()
    s = re.sub(r"[\s·\-_/、，。！!？?\"'“”‘’「」【】《》]+", "", s)
    return s.lower()


def extract_brand_kernel(name: str) -> str:
    """Extract the distinctive core brand stem (e.g. '老王饭店家常菜' -> '老王', '月泊湾阿健烧烤' -> '阿健')."""
    base = clean_brand_surface(name)
    if not base:
        return ""
    # Strip leading city/district/landmark tokens if still attached
    for aliases in SUZHOU_DISTRICT_ALIASES.values():
        for alias in sorted(aliases, key=len, reverse=True):
            if len(alias) >= 2 and base.startswith(alias) and len(base) - len(alias) >= 2:
                base = base[len(alias) :]
                break
    # Iteratively strip up to 2 trailing generic catering suffixes (e.g. '老王' + '饭店' + '家常菜')
    for _ in range(2):
        stripped = _BUSINESS_SUFFIX_STRIP_RE.sub("", base).strip()
        if len(stripped) >= 2:
            base = stripped
        else:
            break
    # Strip regional style prefixes when a distinctive brand follows (e.g. '东北阿建' -> '阿建')
    for style_prefix in ("正宗东北", "东北", "徐州", "延边", "齐齐哈尔", "新疆", "潮汕", "重庆", "成都"):
        if base.startswith(style_prefix) and len(base) - len(style_prefix) >= 2:
            base = base[len(style_prefix) :]
            break
    return base


def homophone_skeleton(text: str) -> str:
    """Map common homophone characters to a shared canonical skeleton (e.g. '阿建' -> '阿健')."""
    s = clean_brand_surface(text)
    return "".join(_HOMOPHONE_EQUIV_MAP.get(ch, ch) for ch in s)


def _char_bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def brand_similarity(cand_brand: str, dp_name: str, cand_aliases: Sequence[str] = ()) -> float:
    """Compute [0.0, 1.0] brand similarity tolerant to category suffix expansion & 1-char homophones."""
    dp_clean = clean_brand_surface(dp_name)
    dp_kernel = extract_brand_kernel(dp_name)
    if not dp_clean or not dp_kernel:
        return 0.0

    best = 0.0
    for variant in dict.fromkeys([cand_brand, *cand_aliases]):
        c_clean = clean_brand_surface(variant)
        c_kernel = extract_brand_kernel(variant)
        if not c_clean or not c_kernel:
            continue
        if c_clean == dp_clean:
            return 1.0
        if c_kernel == dp_kernel and len(c_kernel) >= 2:
            best = max(best, 0.95)
            continue
        # Homophone kernel match (e.g. '阿建' == '阿健', '久泉里' == '玖泉里')
        if len(c_kernel) >= 2 and homophone_skeleton(c_kernel) == homophone_skeleton(dp_kernel):
            best = max(best, 0.91)
            continue
        # Prefix / substring containment on >=2-char kernel (e.g. '老王饭店' vs '老王饭店家常菜')
        if len(c_kernel) >= 2 and (c_kernel in dp_clean or dp_kernel in c_clean):
            ratio = min(len(c_kernel), len(dp_kernel)) / max(len(c_kernel), len(dp_kernel))
            best = max(best, 0.82 + 0.12 * ratio)
            continue
        # 1-char typo tolerance for >=3-char kernels
        if len(c_kernel) == len(dp_kernel) and len(c_kernel) >= 3:
            diffs = sum(1 for a, b in zip(c_kernel, dp_kernel) if a != b)
            if diffs == 1:
                best = max(best, 0.80)
                continue
        # Bigram Dice similarity
        bg_c = _char_bigrams(c_kernel)
        bg_d = _char_bigrams(dp_kernel)
        if bg_c and bg_d:
            dice = 2.0 * len(bg_c & bg_d) / (len(bg_c) + len(bg_d))
            best = max(best, dice * 0.85)
    return min(1.0, best)


def is_cuisine_compatible(intent: UserIntentConstraint, category_text: str | None) -> bool:
    """Check whether a restaurant's category conflicts with an explicit user cuisine intent."""
    if not intent.target_cuisine or not category_text:
        return True
    cat = str(category_text).strip()
    if not cat:
        return True
    for canonical_c, pos_terms, incompatible_terms in CUISINE_SYNONYM_GROUPS:
        if intent.target_cuisine == canonical_c:
            if any(p in cat for p in pos_terms):
                return True
            if any(bad in cat for bad in incompatible_terms):
                return False
    return True


# ---------------------------------------------------------------------------
# Colloquial XHS Query Expansion & JSON Helper
# ---------------------------------------------------------------------------

COLLOQUIAL_XHS_DISTRICT_ALIASES: dict[str, tuple[str, ...]] = {
    "虎丘区": ("苏州狮山", "苏州新区"),
    "工业园区": ("苏州园区", "金鸡湖"),
    "姑苏区": ("苏州姑苏", "观前街"),
    "吴中区": ("苏州吴中",),
    "相城区": ("苏州相城",),
    "吴江区": ("苏州吴江",),
}

_XHS_OVERSTUFFED_FILLER_TOKENS = frozenset(
    {
        "老店",
        "地道",
        "正宗",
        "必吃",
        "推荐",
        "排行榜",
        "攻略",
        "店铺",
        "餐厅",
        "美食店铺",
        "美食店",
        "经常吃的",
        "常吃的",
        "常去的",
        "有哪些",
        "好吃的",
        "求推荐",
    }
)


def build_xhs_colloquial_queries(
    raw_query: str,
    intent: UserIntentConstraint,
) -> list[str]:
    """Condense over-stuffed XHS queries and append colloquial local district aliases.

    Example:
    - Input ``"苏州 虎丘 烧烤 老店 夜宵 本地人"`` (``target_district="虎丘区"``)
      -> ``["苏州 虎丘 烧烤", "苏州狮山 烧烤", "苏州新区 烧烤"]``
    """
    q = re.sub(r"\s+", " ", (raw_query or "").strip())
    if not q:
        return []

    tokens = [t.strip() for t in q.split(" ") if t.strip()]
    if len(tokens) >= 4:
        kept: list[str] = []
        for tok in tokens:
            if tok in _XHS_OVERSTUFFED_FILLER_TOKENS:
                continue
            kept.append(tok)
        # Keep at most 3 core tokens (e.g. city + district/landmark + cuisine/qualifier)
        if len(kept) > 3:
            prioritized: list[str] = []
            for tok in kept:
                if (
                    (intent.target_city and intent.target_city in tok)
                    or (intent.target_district_short and intent.target_district_short in tok)
                    or (intent.target_landmark and intent.target_landmark in tok)
                    or (intent.target_cuisine and intent.target_cuisine in tok)
                ):
                    if tok not in prioritized:
                        prioritized.append(tok)
            for tok in kept:
                if len(prioritized) >= 3:
                    break
                if tok not in prioritized:
                    prioritized.append(tok)
            kept = prioritized[:3]
        primary = " ".join(kept) if kept else q
    else:
        primary = q

    results: list[str] = [primary]
    colloquial_terms = COLLOQUIAL_XHS_DISTRICT_ALIASES.get(intent.target_district, ())
    if colloquial_terms:
        topic = intent.target_cuisine or "本地美食"
        for alias_term in colloquial_terms:
            short_stem = alias_term.removeprefix(intent.target_city or "苏州")
            if short_stem and short_stem in primary:
                continue
            cand_q = f"{alias_term} {topic}".strip()
            if cand_q not in results:
                results.append(cand_q)
            if len(results) >= 3:
                break
    return results


def _parse_json_lenient(raw_text: Any) -> Any:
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
    m_arr = re.search(r"\[.*\]", txt, re.DOTALL)
    if m_arr:
        try:
            return json.loads(m_arr.group(0))
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Stage 1: Batched LLM Comment Candidate Extractor + Canonical Merger
# ---------------------------------------------------------------------------

_EXTRACTION_SYSTEM_PROMPT = """你是一位精通中国本地餐饮与方言口碑的实体抽取与语义过滤专家。
你的任务是从小红书真实食客评论列表中，精准提取**符合用户当前就餐需求的具体餐饮门店实体**，并严格剔除一切口语残片、非目标品类店、纯避雷差评店与泛指词。

必须严格遵守以下 5 条铁律：
1. 【具体字号铁律】：`core_brand` 必须是具体、独立的餐厅字号/店名（如 "小腰大串"、"阿健烧烤"、"老王饭店"、"农乐园"、"稻山村小欢喜"）。
   - 严禁输出口语短句、感叹或疑问句（如 "有点儿太远了"、"不会"、"图一"、"天价烧烤"、"哪家烧烤"、"刷到几次双虹烧烤"、"忘记"、"验券"）。
   - 严禁输出 Citywalk 指路/动宾路线短语（如 "一半拐到五卅路"、"导航到葑门横街"、"还经过南园宾馆"、"左转/右转/直行/往前走/路过xx"）、纯道路街巷名（如 "五卅路"、"葑门横街"、"平江路"）或住宿宾馆名（如 "南园宾馆"）。
   - 严禁输出无字号的泛指词（如 "一家新疆烧烤"、"十年老店"、"路边摊"、"社区老火锅"、"街边小店"）或商场/小区/地标名（如 "万象天地"、"惠丰花园"、"山塘街"）或单纯菜名（如 "黄油烤肉"、"砂锅馄饨"）。
2. 【主干与位置解耦铁律】：必须把评论中粘连在店名前后的行政区、街道、小区、商场或动词剥离到独立字段，绝不能留在 `core_brand` 里！
   - 例1："虎丘区老王饭店" -> `core_brand`: "老王饭店", `district_hint`: "虎丘区", `landmark_hint`: ""
   - 例2："之前住三元附近，一般都去三村的小腰大串" -> `core_brand`: "小腰大串", `district_hint`: "", `landmark_hint`: "三元三村"
   - 例3："永旺过去五分钟，金亿城那边的大彬烧烤" -> `core_brand`: "大彬烧烤", `district_hint`: "", `landmark_hint`: "金亿城/永旺附近"
3. 【用户 Prompt 品类强对齐铁律】：
   - 若用户明确指定了美食品类（例如“烧烤”），当一条评论同时罗列了十多家不同品类的店（如烤鱼、汤饭、砂锅馄饨、饸饹面、鲁菜饭店、烧烤/炸串）时，**必须只保留属于目标品类（烧烤/烤串）的店铺**，将鲁菜饭店、馄饨、面馆等无关品类的 `matches_user_cuisine` 设为 `false`（或直接不输出）！
   - 若用户未限定具体品类（例如“苏州虎丘本地人吃的美食店铺”），则所有正餐/特色小吃餐厅均算 `matches_user_cuisine: true`。
4. 【正负向口碑极性铁律】：
   - `polarity: "recommend"`：评论者明确推荐、夸赞好吃、常去复购（如“宁可骑电动车去小腰大串”、“吃了十几次”）。
   - `polarity: "avoid"`：评论者明确避雷、吐槽难吃、太油、太一般、服务差或宰客（如“吃了一次双虹烧烤结果真的太一般了”、“避雷xx”）。
   - 纯询问（如“这家好吃吗？”、“王记是哪家店哇？”）且无正面评价支撑的，不要输出！
5. 【区域保留与标注原则】：即使评论推荐的店铺位于同城其他区（如用户找虎丘，评论推荐了相城的“水浒烤肉”或吴江的“曾酉炭局”），只要品类相符且正面推荐，**依然保留输出**，如实填写 `district_hint`（如 "相城区"、"吴江区"），后续系统会自动降权并标注跨区。

仅输出合法 JSON 对象，格式严格如下（不要任何额外解释）：
{
  "candidates": [
    {
      "core_brand": "干净核心店名",
      "raw_mention": "评论原词",
      "district_hint": "行政区（如虎丘区/相城区，未知填空字符串）",
      "landmark_hint": "商圈/道路/小区（如三元三村/月泊湾，未知填空字符串）",
      "inferred_category": "推断品类（如烧烤/烤肉/苏帮菜/家常菜）",
      "matches_user_cuisine": true,
      "polarity": "recommend" | "avoid" | "mixed",
      "recommended_dishes": ["招牌菜1"],
      "comment_ids": ["C1"],
      "reason_quote": "25字以内的食客原意提炼"
    }
  ]
}"""


def is_substantive_diner_comment(text: str) -> bool:
    if not text:
        return False
    cleaned = re.sub(r"\[[A-Za-z0-9\u4e00-\u9fa5]{1,10}\]", "", text)
    cleaned = re.sub(r"@[^\s@]+", "", cleaned).strip()
    if len(cleaned) < 2 or _PURE_NOISE_COMMENT_RE.match(cleaned):
        return False
    return bool(re.search(r"[\u4e00-\u9fa5]{2,}", cleaned))


async def extract_candidates_batch_llm(
    comments: Sequence[Mapping[str, Any]],
    *,
    intent: UserIntentConstraint,
    llm_caller: AsyncJsonLLMCaller | None,
) -> list[SemanticShopCandidate]:
    """Extract clean, intent-aligned shop candidates from one batch of diner comments."""
    if not comments:
        return []
    if llm_caller is None:
        return _deterministic_fallback_extract(comments, intent=intent)

    id_to_comment: dict[str, Mapping[str, Any]] = {}
    lines: list[str] = []
    for idx, comm in enumerate(comments, start=1):
        cid = f"C{idx}"
        id_to_comment[cid] = comm
        note_title = str(comm.get("note_title") or "")[:24]
        txt = re.sub(r"\s+", " ", str(comm.get("text") or comm.get("content") or "")).strip()[:220]
        prefix = f"[{cid}]" + (f"(笔记:《{note_title}》)" if note_title else "")
        lines.append(f"{prefix} {txt}")

    user_prompt = (
        f"用户查询：{intent.raw_query}\n"
        f"目标城市：{intent.target_city or '未限定'}\n"
        f"目标区域/商圈：{intent.target_district or intent.target_landmark or '全城均可'}\n"
        f"目标美食品类：{intent.target_cuisine or '不限餐饮品类（综合美食）'}\n\n"
        f"待分析食客评论列表（共 {len(lines)} 条）：\n"
        + "\n".join(lines)
    )

    try:
        raw_resp = await llm_caller(_EXTRACTION_SYSTEM_PROMPT, user_prompt)
        parsed = _parse_json_lenient(raw_resp)
    except Exception as exc:
        logger.warning("LLM batch candidate extraction failed, falling back to deterministic: %s", exc)
        return _deterministic_fallback_extract(comments, intent=intent)

    raw_list = (
        parsed.get("candidates")
        if isinstance(parsed, Mapping)
        else parsed
        if isinstance(parsed, list)
        else None
    )
    if not isinstance(raw_list, list):
        return _deterministic_fallback_extract(comments, intent=intent)

    from .adaptive_pack import FoodAdaptivePack

    extracted: list[SemanticShopCandidate] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        core_brand = str(item.get("core_brand") or "").strip().strip("“”\"'「」【】《》· ")
        if FoodAdaptivePack.is_invalid_shop_name(core_brand):
            core_brand = FoodAdaptivePack.normalize_extracted_shop_name(core_brand)
        if len(core_brand) < 2 or len(core_brand) > 16 or FoodAdaptivePack.is_invalid_shop_name(core_brand):
            continue
        matches_cuisine = item.get("matches_user_cuisine", True) is not False
        inferred_cat = str(item.get("inferred_category") or "").strip()
        if not matches_cuisine or not is_cuisine_compatible(intent, inferred_cat):
            continue

        polarity = str(item.get("polarity") or "recommend").strip().lower()
        if polarity not in {"recommend", "avoid", "mixed"}:
            continue

        dist_hint = str(item.get("district_hint") or "").strip()
        land_hint = str(item.get("landmark_hint") or "").strip()
        raw_mention = str(item.get("raw_mention") or core_brand).strip()
        reason_quote = str(item.get("reason_quote") or "").strip()

        cids = [str(c).strip() for c in (item.get("comment_ids") or []) if str(c).strip() in id_to_comment]
        refs: list[str] = []
        quotes: list[str] = []
        neg_quotes: list[str] = []
        note_titles: list[str] = []
        for cid in cids:
            src_c = id_to_comment[cid]
            ref = str(src_c.get("evidence_ref") or "").strip()
            if ref and ref not in refs:
                refs.append(ref)
            full_txt = str(src_c.get("text") or src_c.get("content") or "").strip()
            if full_txt:
                if polarity == "avoid":
                    if full_txt not in neg_quotes:
                        neg_quotes.append(full_txt)
                else:
                    if full_txt not in quotes:
                        quotes.append(full_txt)
            nt = str(src_c.get("note_title") or "").strip()
            if nt and nt not in note_titles:
                note_titles.append(nt)

        if reason_quote and polarity != "avoid" and not quotes:
            quotes.append(reason_quote)
        elif reason_quote and polarity == "avoid" and not neg_quotes:
            neg_quotes.append(reason_quote)

        resolved_dist, is_cross, cross_lbl = evaluate_cross_district(intent, dist_hint, land_hint)
        dishes = [str(d).strip() for d in (item.get("recommended_dishes") or []) if str(d).strip()]

        extracted.append(
            SemanticShopCandidate(
                core_brand=core_brand,
                aliases=list(dict.fromkeys([a for a in (core_brand, raw_mention) if a])),
                district_hints=[dist_hint] if dist_hint else [],
                landmark_hints=[land_hint] if land_hint else [],
                inferred_category=inferred_cat,
                polarity=polarity,
                matches_user_cuisine=True,
                recommended_dishes=dishes,
                evidence_comment_refs=refs,
                evidence_quotes=quotes,
                negative_quotes=neg_quotes,
                source_note_titles=note_titles,
                resolved_district=resolved_dist,
                is_cross_district=is_cross,
                cross_district_label=cross_lbl,
            )
        )
    return merge_semantic_candidates(extracted, intent=intent)


def _deterministic_fallback_extract(
    comments: Sequence[Mapping[str, Any]],
    *,
    intent: UserIntentConstraint,
) -> list[SemanticShopCandidate]:
    """Conservative offline fallback used when no live LLM is configured (e.g. unit tests)."""
    from .adaptive_pack import FoodAdaptivePack

    neg_markers = ("避雷", "难吃", "太一般", "真的一般", "踩雷", "千万别去", "别去", "死贵", "宰客", "拉黑")
    inquiry_markers = ("哪家", "请问", "多少钱", "好吃吗", "是哪家", "求推荐")
    candidates: list[SemanticShopCandidate] = []
    for comm in comments:
        txt = str(comm.get("text") or comm.get("content") or "").strip()
        if not txt:
            continue
        ref = str(comm.get("evidence_ref") or "").strip()
        nt = str(comm.get("note_title") or "").strip()
        # Split on sentence boundaries so mixed contrast comments ("A太一般，宁可去B") are evaluated per clause
        clauses = [c.strip() for c in re.split(r"[。！？!?；;\n]+", txt) if c.strip()]
        for clause in clauses:
            shops = FoodAdaptivePack.extract_shops_from_text(clause)
            for s in shops:
                if any(q in clause and q in s for q in inquiry_markers):
                    continue
                is_neg = any(m in clause for m in neg_markers)
                dist = infer_suzhou_or_city_district(clause)
                resolved_dist, is_cross, cross_lbl = evaluate_cross_district(intent, dist, clause)
                candidates.append(
                    SemanticShopCandidate(
                        core_brand=s,
                        aliases=[s],
                        district_hints=[dist] if dist else [],
                        inferred_category="",
                        polarity="avoid" if is_neg else "recommend",
                        matches_user_cuisine=True,
                        evidence_comment_refs=[ref] if ref else [],
                        evidence_quotes=[] if is_neg else [txt],
                        negative_quotes=[txt] if is_neg else [],
                        source_note_titles=[nt] if nt else [],
                        resolved_district=resolved_dist,
                        is_cross_district=is_cross,
                        cross_district_label=cross_lbl,
                    )
                )
    return merge_semantic_candidates(candidates, intent=intent)


def merge_semantic_candidates(
    items: Iterable[SemanticShopCandidate],
    *,
    intent: UserIntentConstraint | None = None,
) -> list[SemanticShopCandidate]:
    """Deduplicate & canonicalize candidates across batches (merging homophone typos & branch mentions)."""
    from .adaptive_pack import FoodAdaptivePack

    merged: list[SemanticShopCandidate] = []

    for incoming in items:
        if FoodAdaptivePack.is_invalid_shop_name(incoming.core_brand):
            continue
        inc_kernel = extract_brand_kernel(incoming.core_brand)
        if not inc_kernel or len(inc_kernel) < 2:
            continue
        inc_skel = homophone_skeleton(inc_kernel)

        target: SemanticShopCandidate | None = None
        for existing in merged:
            ex_kernel = extract_brand_kernel(existing.core_brand)
            ex_skel = homophone_skeleton(ex_kernel)
            if (
                inc_kernel == ex_kernel
                or (len(inc_skel) >= 2 and inc_skel == ex_skel)
                or brand_similarity(incoming.core_brand, existing.core_brand, incoming.aliases) >= 0.90
            ):
                target = existing
                break

        if target is None:
            cloned = SemanticShopCandidate(
                core_brand=incoming.core_brand,
                aliases=list(incoming.aliases),
                district_hints=list(incoming.district_hints),
                landmark_hints=list(incoming.landmark_hints),
                inferred_category=incoming.inferred_category,
                polarity=incoming.polarity,
                matches_user_cuisine=incoming.matches_user_cuisine,
                recommended_dishes=list(incoming.recommended_dishes),
                evidence_comment_refs=list(incoming.evidence_comment_refs),
                evidence_quotes=list(incoming.evidence_quotes),
                negative_quotes=list(incoming.negative_quotes),
                source_note_titles=list(incoming.source_note_titles),
                resolved_district=incoming.resolved_district,
                is_cross_district=incoming.is_cross_district,
                cross_district_label=incoming.cross_district_label,
            )
            merged.append(cloned)
            continue

        # Prefer cleaner/more standard brand surface (e.g. when incoming has more positive refs or standard suffix)
        for a in (incoming.core_brand, *incoming.aliases):
            if a and a not in target.aliases:
                target.aliases.append(a)
        for d in incoming.district_hints:
            if d and d not in target.district_hints:
                target.district_hints.append(d)
        for lm in incoming.landmark_hints:
            if lm and lm not in target.landmark_hints:
                target.landmark_hints.append(lm)
        if not target.inferred_category and incoming.inferred_category:
            target.inferred_category = incoming.inferred_category
        for dish in incoming.recommended_dishes:
            if dish and dish not in target.recommended_dishes:
                target.recommended_dishes.append(dish)
        for ref in incoming.evidence_comment_refs:
            if ref and ref not in target.evidence_comment_refs:
                target.evidence_comment_refs.append(ref)
        for q in incoming.evidence_quotes:
            if q and q not in target.evidence_quotes:
                target.evidence_quotes.append(q)
        for nq in incoming.negative_quotes:
            if nq and nq not in target.negative_quotes:
                target.negative_quotes.append(nq)
        for nt in incoming.source_note_titles:
            if nt and nt not in target.source_note_titles:
                target.source_note_titles.append(nt)

        if target.evidence_quotes and target.negative_quotes:
            target.polarity = "mixed"
        elif target.evidence_quotes:
            target.polarity = "recommend"
        else:
            target.polarity = "avoid"

        if not target.resolved_district and incoming.resolved_district:
            target.resolved_district = incoming.resolved_district
            target.is_cross_district = incoming.is_cross_district
            target.cross_district_label = incoming.cross_district_label

    if intent is not None:
        for m in merged:
            dist, is_cross, lbl = evaluate_cross_district(
                intent,
                m.resolved_district,
                *m.district_hints,
                *m.landmark_hints,
            )
            m.resolved_district = dist
            m.is_cross_district = is_cross
            m.cross_district_label = lbl

    # Sort: positive/mixed before avoid; in-district before unknown before cross-district; higher mention count first
    def _rank_key(c: SemanticShopCandidate) -> tuple[int, int, int]:
        is_pos = 1 if c.polarity in {"recommend", "mixed"} and len(c.evidence_quotes) > 0 else 0
        geo_tier = (
            2
            if (intent and intent.target_district and c.resolved_district == intent.target_district)
            else 0
            if c.is_cross_district
            else 1
        )
        return (is_pos, geo_tier, len(c.evidence_quotes))

    merged.sort(key=_rank_key, reverse=True)
    return merged


# ---------------------------------------------------------------------------
# Stage 2 & 3: Geo-Semantic Dianping Search Query Builder & Entity Linker
# ---------------------------------------------------------------------------


def build_dianping_search_queries(
    candidate: SemanticShopCandidate,
    intent: UserIntentConstraint,
) -> list[str]:
    """Generate 1-2 ordered Dianping search keywords: specific location-anchored first, core brand fallback second."""
    queries: list[str] = []
    brand = candidate.core_brand.strip()
    if not brand:
        return queries

    loc_token = ""
    if candidate.landmark_hints:
        # Take concise first landmark token (e.g. '月泊湾', '三元三村', '油车路')
        raw_lm = re.split(r"[/、，,\s]+", candidate.landmark_hints[0].strip())[0]
        raw_lm = re.sub(r"(?:附近|周边|那边|这边|对面|门口)$", "", raw_lm).strip()
        if 2 <= len(raw_lm) <= 6 and raw_lm not in brand:
            loc_token = raw_lm
    if not loc_token and candidate.district_hints:
        raw_d = candidate.district_hints[0].strip().removesuffix("区").removesuffix("县").removesuffix("市")
        if 2 <= len(raw_d) <= 4 and raw_d not in brand:
            loc_token = raw_d
    if not loc_token and intent.target_district_short and not candidate.is_cross_district:
        if intent.target_district_short not in brand:
            loc_token = intent.target_district_short

    if loc_token:
        queries.append(f"{brand} {loc_token}")
    if brand not in queries:
        queries.append(brand)
    return queries[:2]


def score_dianping_hit(
    candidate: SemanticShopCandidate,
    dp_item: Mapping[str, Any],
    intent: UserIntentConstraint,
) -> tuple[float, str, bool, str]:
    """Deterministic multi-feature score in [0.0, 1.3] + resolved district info.

    Combines:
    - Brand kernel & homophone similarity (0.0 .. 1.0)
    - Geo alignment bonus/penalty against comment hints & user target district (-0.45 .. +0.35)
    - Category compatibility guard (-0.50 if incompatible)
    """
    dp_name = str(dp_item.get("name") or dp_item.get("shop_name") or "").strip()
    if not dp_name:
        return 0.0, "", False, ""

    b_sim = brand_similarity(candidate.core_brand, dp_name, candidate.aliases)
    if b_sim < 0.52:
        return 0.0, "", False, ""

    dp_region = str(dp_item.get("region") or dp_item.get("business_area") or "").strip()
    dp_addr = str(dp_item.get("address") or dp_item.get("location") or "").strip()
    dp_cat = str(dp_item.get("category") or "").strip()
    dp_geo_blob = f"{dp_name} {dp_region} {dp_addr}"

    if not is_cuisine_compatible(intent, dp_cat):
        return 0.0, "", False, ""
    if candidate.inferred_category and dp_cat:
        cand_intent = UserIntentConstraint(raw_query=candidate.inferred_category, target_cuisine=candidate.inferred_category)
        if not is_cuisine_compatible(cand_intent, dp_cat):
            b_sim -= 0.30

    geo_bonus = 0.0
    # 1. Check specific road/landmark hints from the comment (strongest signal!)
    for lm in candidate.landmark_hints:
        clean_lm = re.sub(r"(?:附近|周边|那边|这边|对面|门口)$", "", lm.strip())
        for tok in re.split(r"[/、，,\s]+", clean_lm):
            if len(tok) >= 2 and tok in dp_geo_blob:
                geo_bonus += 0.30
                break

    dp_district = infer_suzhou_or_city_district(dp_addr, dp_region, dp_name)
    expected_district = (
        infer_suzhou_or_city_district(*candidate.district_hints, *candidate.landmark_hints)
        or intent.target_district
    )
    if expected_district and dp_district:
        if dp_district == expected_district:
            geo_bonus += 0.22
        else:
            # Explicit district conflict (e.g. comment says '虎丘区老王饭店', DP hit is in '昆山市')
            if candidate.district_hints or candidate.landmark_hints:
                geo_bonus -= 0.42
            else:
                geo_bonus -= 0.15

    resolved_dist, is_cross, cross_lbl = evaluate_cross_district(
        intent, dp_district or candidate.resolved_district, dp_addr, dp_region
    )
    total_score = b_sim + geo_bonus
    return total_score, resolved_dist, is_cross, cross_lbl


_ENTITY_LINK_SYSTEM_PROMPT = """你是大众点评门店实体对齐裁决专家。
给定从小红书评论中提取的候选店铺（含核心店名、别称、评论中提到的区域/路名线索、品类与原话语境），以及大众点评搜索返回的候选门店列表（含 shop_id、名称、商圈、详细地址、品类），请为每个小红书候选店选出**唯一最匹配的大众点评真实门店 `shop_id`**。

匹配准则：
1. 【跨后缀智能兼容】：评论常说简称或口语后缀，例如评论说 "虎丘区老王饭店"，大众点评叫 "老王饭店家常菜" 且地址在 "虎丘区xx路"（或高新区/狮山/枫桥等虎丘辖区商圈），核心字号同为 "老王" 且位置吻合，必须判定为**成功匹配**！
2. 【同音字容错】：评论常有同音别字（如 "东北阿建烧烤" / "月泊湾阿健烧烤" 对应大众点评 "阿健烧烤(月泊湾中逸广场店)"），只要字号读音一致且位置/品类吻合，判定为**成功匹配**！
3. 【位置强约束与同城街道商圈兼容】：注意所有待选门店均已在目标城市站内检索返回，而大众点评搜索列表页的 `region` 字段通常仅显示具体道路/商圈名（如“明珠路”、“双林镇”、“观前街”），不一定带县/区前缀（如“长兴县”）。只要在目标城市内字号高度吻合且不存在明确跨县区冲突，应判定为**成功匹配**；仅当地址/商圈明确指向另一个冲突县区时才拒绝绑定。
4. 【宁缺毋滥】：若大众点评候选列表里全是字号完全不同的无关店铺（例如搜“小腰大串”结果只出来“天天烧烤”），必须返回 `"matched_shop_id": null`，绝不强行绑定！

严格输出如下 JSON 格式：
{
  "matches": [
    {
      "candidate_brand": "输入的小红书候选 core_brand",
      "matched_shop_id": "命中的大众点评 shop_id 或 null",
      "confidence": 0.95,
      "reason": "简短对齐理由"
    }
  ]
}"""


async def resolve_dianping_matches_batch(
    candidates: Sequence[SemanticShopCandidate],
    dp_hits_by_brand: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    intent: UserIntentConstraint,
    llm_caller: AsyncJsonLLMCaller | None,
) -> dict[str, DianpingMatchDecision]:
    """Match each XHS candidate against its Dianping search hits using hybrid scoring + batched LLM disambiguation."""
    decisions: dict[str, DianpingMatchDecision] = {}
    ambiguous_batch_payload: list[dict[str, Any]] = []
    shortlist_by_brand: dict[str, list[tuple[float, Mapping[str, Any], str, bool, str]]] = {}

    for cand in candidates:
        raw_hits = dp_hits_by_brand.get(cand.core_brand) or ()
        scored_hits: list[tuple[float, Mapping[str, Any], str, bool, str]] = []
        seen_sids: set[str] = set()
        for hit in raw_hits:
            if not isinstance(hit, Mapping):
                continue
            sid = str(hit.get("shop_id") or hit.get("provider_id") or hit.get("id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            seen_sids.add(sid)
            sc, r_dist, is_cross, cross_lbl = score_dianping_hit(cand, hit, intent)
            if sc >= 0.50:
                scored_hits.append((sc, hit, r_dist, is_cross, cross_lbl))

        scored_hits.sort(key=lambda x: x[0], reverse=True)
        top_hits = scored_hits[:5]
        shortlist_by_brand[cand.core_brand] = top_hits

        if not top_hits:
            decisions[cand.core_brand] = DianpingMatchDecision(
                candidate_brand=cand.core_brand,
                matched_shop_id=None,
                resolved_district=cand.resolved_district,
                is_cross_district=cand.is_cross_district,
                cross_district_label=cand.cross_district_label,
                reason="no plausible Dianping search hit",
            )
            continue

        best_sc, best_hit, best_dist, best_cross, best_lbl = top_hits[0]
        second_sc = top_hits[1][0] if len(top_hits) > 1 else 0.0

        # If offline/unit-test (no LLM) OR unambiguous high-confidence winner with clear margin
        if llm_caller is None or (best_sc >= 0.95 and (best_sc - second_sc) >= 0.18):
            sid = str(best_hit.get("shop_id") or best_hit.get("provider_id") or best_hit.get("id") or "")
            sname = str(best_hit.get("name") or best_hit.get("shop_name") or cand.core_brand)
            if best_sc >= 0.68:
                decisions[cand.core_brand] = DianpingMatchDecision(
                    candidate_brand=cand.core_brand,
                    matched_shop_id=sid,
                    matched_shop_name=sname,
                    matched_item=best_hit,
                    confidence=min(0.99, round(best_sc, 2)),
                    resolved_district=best_dist or cand.resolved_district,
                    is_cross_district=best_cross,
                    cross_district_label=best_lbl,
                    reason="deterministic high-confidence brand+geo match",
                )
            else:
                decisions[cand.core_brand] = DianpingMatchDecision(
                    candidate_brand=cand.core_brand,
                    matched_shop_id=None,
                    resolved_district=cand.resolved_district,
                    is_cross_district=cand.is_cross_district,
                    cross_district_label=cand.cross_district_label,
                    reason="below deterministic threshold",
                )
            continue

        ambiguous_batch_payload.append(
            {
                "core_brand": cand.core_brand,
                "aliases": cand.aliases[:4],
                "comment_location_hints": [*cand.district_hints, *cand.landmark_hints],
                "inferred_category": cand.inferred_category,
                "comment_snippet": (cand.evidence_quotes[0][:90] if cand.evidence_quotes else ""),
                "dianping_candidates": [
                    {
                        "shop_id": str(h.get("shop_id") or h.get("provider_id") or h.get("id") or ""),
                        "name": str(h.get("name") or h.get("shop_name") or ""),
                        "category": str(h.get("category") or ""),
                        "region": str(h.get("region") or h.get("business_area") or ""),
                        "address": str(h.get("address") or h.get("location") or ""),
                        "review_count": h.get("review_count"),
                    }
                    for _, h, _, _, _ in top_hits
                ],
            }
        )

    if ambiguous_batch_payload and llm_caller is not None:
        user_prompt = (
            f"用户查询：{intent.raw_query}\n"
            f"目标城市：{intent.target_city or '苏州'}｜目标区域：{intent.target_district or '不限'}｜目标品类：{intent.target_cuisine or '不限'}\n"
            f"注意：苏州『虎丘区』与『高新区/狮山/枫桥/浒关/科技城』属于同一行政辖区！\n\n"
            f"待对齐门店批次 JSON：\n{json.dumps(ambiguous_batch_payload, ensure_ascii=False)}"
        )
        try:
            raw_resp = await llm_caller(_ENTITY_LINK_SYSTEM_PROMPT, user_prompt)
            parsed = _parse_json_lenient(raw_resp)
            llm_rows = parsed.get("matches") if isinstance(parsed, Mapping) else parsed if isinstance(parsed, list) else []
        except Exception as exc:
            logger.warning("LLM batch Dianping entity linking degraded to top feature score: %s", exc)
            llm_rows = []

        by_brand_llm = {
            str(r.get("candidate_brand") or "").strip(): r
            for r in (llm_rows or [])
            if isinstance(r, Mapping)
        }
        for item_spec in ambiguous_batch_payload:
            bname = item_spec["core_brand"]
            cand_obj = next(c for c in candidates if c.core_brand == bname)
            top_hits = shortlist_by_brand.get(bname, [])
            llm_pick = by_brand_llm.get(bname)
            picked_sid = (
                str(llm_pick.get("matched_shop_id") or "").strip()
                if isinstance(llm_pick, Mapping) and llm_pick.get("matched_shop_id")
                else None
            )
            if picked_sid and picked_sid.lower() != "null":
                matched_tuple = next(
                    (
                        t
                        for t in top_hits
                        if str(t[1].get("shop_id") or t[1].get("provider_id") or t[1].get("id") or "") == picked_sid
                    ),
                    None,
                )
                if matched_tuple is not None:
                    sc, hit, r_dist, is_cross, cross_lbl = matched_tuple
                    decisions[bname] = DianpingMatchDecision(
                        candidate_brand=bname,
                        matched_shop_id=picked_sid,
                        matched_shop_name=str(hit.get("name") or hit.get("shop_name") or bname),
                        matched_item=hit,
                        confidence=float(llm_pick.get("confidence") or min(0.95, sc)),
                        resolved_district=r_dist or cand_obj.resolved_district,
                        is_cross_district=is_cross,
                        cross_district_label=cross_lbl,
                        reason=str(llm_pick.get("reason") or "llm_entity_linked"),
                    )
                    continue
            elif isinstance(llm_pick, Mapping) and "matched_shop_id" in llm_pick and llm_pick.get("matched_shop_id") is None:
                decisions[bname] = DianpingMatchDecision(
                    candidate_brand=bname,
                    matched_shop_id=None,
                    resolved_district=cand_obj.resolved_district,
                    is_cross_district=cand_obj.is_cross_district,
                    cross_district_label=cand_obj.cross_district_label,
                    reason=str(llm_pick.get("reason") or "llm_rejected_all_hits"),
                )
                continue

            # Fallback if LLM omitted this candidate
            best_sc, best_hit, best_dist, best_cross, best_lbl = top_hits[0]
            if best_sc >= 0.72:
                sid = str(best_hit.get("shop_id") or best_hit.get("provider_id") or best_hit.get("id") or "")
                decisions[bname] = DianpingMatchDecision(
                    candidate_brand=bname,
                    matched_shop_id=sid,
                    matched_shop_name=str(best_hit.get("name") or best_hit.get("shop_name") or bname),
                    matched_item=best_hit,
                    confidence=min(0.92, round(best_sc, 2)),
                    resolved_district=best_dist or cand_obj.resolved_district,
                    is_cross_district=best_cross,
                    cross_district_label=best_lbl,
                    reason="fallback_feature_match",
                )
            else:
                decisions[bname] = DianpingMatchDecision(
                    candidate_brand=bname,
                    matched_shop_id=None,
                    resolved_district=cand_obj.resolved_district,
                    is_cross_district=cand_obj.is_cross_district,
                    cross_district_label=cand_obj.cross_district_label,
                    reason="below_fallback_threshold",
                )

    return decisions
