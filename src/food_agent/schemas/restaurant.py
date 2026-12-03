"""
XHS Food Agent Schemas - 餐厅相关数据模型.

包含:
- XHSNote: 小红书笔记
- RestaurantInfo: 餐厅基础信息
- WanghongAnalysis: 网红分析
- MustTryItem/BlackListItem/ShopStats: 评价细节
- RestaurantRecommendation: 最终推荐
- XHSFoodResponse: API 响应
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .enums_and_models import WanghongScore


_DIANPING_CITY_ID_MAP: Dict[str, str] = {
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
    "19": "大连",
    "21": "青岛",
    "22": "济南",
    "23": "海口",
    "30": "常州",
    "70": "长春",
    "79": "哈尔滨",
    "93": "常熟",
    "94": "昆山",
    "101": "太仓",
    "104": "张家港",
    "110": "合肥",
    "160": "郑州",
    "267": "昆明",
    "344": "长沙",
    "345": "三亚",
    "419": "连云港",
    "102": "嘉兴",
    "103": "湖州",
    "105": "金华",
    "108": "台州",
    "873": "湖州",
}


def _normalize_city_field(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw in _DIANPING_CITY_ID_MAP:
        return _DIANPING_CITY_ID_MAP[raw]
    if raw.isdigit():
        return None
    if len(raw) > 2 and raw.endswith("市"):
        return raw[:-1]
    return raw


@dataclass
class XHSNote:
    """小红书笔记信息."""
    id: str
    title: str
    desc: str = ""
    full_desc: str = ""
    link: str = ""
    likes: int = 0
    comments_count: int = 0
    tags: List[str] = field(default_factory=list)
    top_comments: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "desc": self.desc,
            "full_desc": self.full_desc,
            "link": self.link,
            "likes": self.likes,
            "comments_count": self.comments_count,
            "tags": self.tags,
            "top_comments": self.top_comments,
        }


@dataclass
class RestaurantInfo:
    """从笔记中提取的餐厅信息."""
    name: str
    location: Optional[str] = None
    features: List[str] = field(default_factory=list)
    recommended_dishes: List[str] = field(default_factory=list)
    price_info: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "location": self.location,
            "features": self.features,
            "recommended_dishes": self.recommended_dishes,
            "price_info": self.price_info,
        }


@dataclass
class WanghongAnalysis:
    """网红店分析结果."""
    score: WanghongScore
    confidence: float  # 0.0 - 1.0
    reasons: List[str] = field(default_factory=list)
    has_queue_mentions: bool = False
    has_photo_focus: bool = False
    has_negative_service: bool = False
    has_local_mentions: bool = False
    has_years_mentioned: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "score": self.score.value,
            "confidence": self.confidence,
            "reasons": self.reasons,
            "indicators": {
                "has_queue_mentions": self.has_queue_mentions,
                "has_photo_focus": self.has_photo_focus,
                "has_negative_service": self.has_negative_service,
                "has_local_mentions": self.has_local_mentions,
                "has_years_mentioned": self.has_years_mentioned,
            }
        }


@dataclass
class MustTryItem:
    """必点推荐项."""
    name: str
    reason: str = ""
    img: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {"name": self.name, "reason": self.reason, "img": self.img}


@dataclass
class BlackListItem:
    """避雷菜品项."""
    name: str
    reason: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {"name": self.name, "reason": self.reason}


@dataclass
class ShopStats:
    """店铺综合评级."""
    flavor: str = ""
    cost: str = ""
    wait: str = ""
    env: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {
            "flavor": self.flavor,
            "cost": self.cost,
            "wait": self.wait,
            "env": self.env,
        }


@dataclass
class RestaurantRecommendation:
    """最终餐厅推荐."""
    name: str
    location: Optional[str] = None
    features: List[str] = field(default_factory=list)
    source_notes: List[str] = field(default_factory=list)
    confidence: float = 0.5
    score: Optional[float] = None
    rating: Optional[float] = None
    average_price: Optional[float | int | str] = None
    wanghong_analysis: Optional[WanghongAnalysis] = None
    is_recommended: bool = True
    filter_reason: Optional[str] = None
    # Canonical structured profile projection produced by the Dianping
    # enrichment boundary. Store/profile data has one explicit wire shape.
    shop_profile: Optional[Dict[str, Any]] = None
    pros: List[str] = field(default_factory=list)
    cons: List[str] = field(default_factory=list)
    must_try: List[MustTryItem] = field(default_factory=list)
    black_list: List[BlackListItem] = field(default_factory=list)
    stats: Optional[ShopStats] = None
    tags: List[str] = field(default_factory=list)
    evidence_refs: List[str] = field(default_factory=list)
    evidence_summary: Dict[str, Any] = field(default_factory=dict)
    source_gaps: List[Dict[str, Any]] = field(default_factory=list)
    city: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        summary_text = (
            self.pros[0]
            if self.pros
            else (f"位于{self.location}" if self.location else (self.features[0] if self.features else ""))
        )
        highlights_list = list(self.features) if self.features else (self.pros[1:4] if len(self.pros) > 1 else [])
        warnings_list = list(self.cons) if self.cons else []
        sp = self.shop_profile or {}
        raw_sp_rating = sp.get("rating") or sp.get("score")
        valid_sp_rating = (
            float(raw_sp_rating)
            if isinstance(raw_sp_rating, (int, float)) and float(raw_sp_rating) > 1.0
            else None
        )
        valid_self_rating = (
            float(self.rating)
            if isinstance(self.rating, (int, float)) and float(self.rating) > 1.0
            else None
        )
        valid_score_rating = (
            float(self.score)
            if isinstance(self.score, (int, float)) and float(self.score) > 1.0
            else None
        )
        rating_val = valid_self_rating or valid_sp_rating or valid_score_rating
        price_val = self.average_price or sp.get("average_price") or sp.get("cost_per_person") or sp.get("price")
        images_val = sp.get("images") if isinstance(sp.get("images"), list) else []
        image_url_val = sp.get("image_url") or (images_val[0] if images_val else None)
        city_val = _normalize_city_field(self.city) or _normalize_city_field(sp.get("city"))
        return {
            "name": self.name,
            "title": self.name,
            "city": city_val,
            "location": self.location or sp.get("address") or sp.get("region"),
            "address": self.location or sp.get("address"),
            "region": sp.get("region") or sp.get("business_area"),
            "category": sp.get("category"),
            "phone": sp.get("phone"),
            "openingHours": sp.get("opening_hours") or sp.get("business_hours"),
            "reviewCount": sp.get("review_count"),
            "url": sp.get("url") or sp.get("source_url"),
            "imageUrl": image_url_val,
            "images": images_val,
            "recommendedDishes": sp.get("recommended_dishes") or [item.name for item in self.must_try],
            "dishDetails": sp.get("dish_details") or [],
            "matchedReviews": sp.get("matched_reviews") or [],
            "photoGallery": sp.get("photo_gallery") or [],
            "scoreBreakdown": sp.get("score_breakdown") or {},
            "promotions": sp.get("promotions") or [],
            "summary": summary_text,
            "one_liner": summary_text,
            "features": self.features,
            "highlights": highlights_list,
            "warnings": warnings_list,
            "source_notes": self.source_notes,
            "confidence": self.confidence,
            "is_recommended": self.is_recommended,
            "filter_reason": self.filter_reason,
            "score": self.score or rating_val,
            "rating": rating_val,
            "price": price_val,
            "cost_per_person": price_val,
            "averagePrice": price_val,
            "wanghong_analysis": self.wanghong_analysis.to_dict() if self.wanghong_analysis else None,
            "shopProfile": self.shop_profile,
            "shop_profile": self.shop_profile,
            "pros": self.pros,
            "cons": self.cons,
            "mustTry": [item.to_dict() for item in self.must_try] if self.must_try else [],
            "blackList": [item.to_dict() for item in self.black_list] if self.black_list else [],
            "stats": self.stats.to_dict() if self.stats else {"flavor": "", "cost": "", "wait": "", "env": ""},
            "tags": self.tags or sp.get("tags", []),
            "evidenceRefs": self.evidence_refs,
            "evidenceSummary": self.evidence_summary,
            "sourceGaps": self.source_gaps,
        }


@dataclass
class XHSFoodResponse:
    """XHS Food Agent 最终响应."""
    status: str = "ok"
    recommendations: List[RestaurantRecommendation] = field(default_factory=list)
    filtered_count: int = 0
    clarify_questions: List[str] = field(default_factory=list)
    error_message: Optional[str] = None
    summary: str = ""
    research_metadata: Dict[str, Any] = field(default_factory=dict)
    gaps: List[Dict[str, Any]] = field(default_factory=list)
    spatial_plan: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "status": self.status,
            "recommendations": [r.to_dict() for r in self.recommendations],
            "filtered_count": self.filtered_count,
            "clarify_questions": self.clarify_questions,
            "error_message": self.error_message,
            "summary": self.summary,
            "researchMetadata": self.research_metadata,
            "gaps": self.gaps,
        }
        if self.spatial_plan is not None:
            payload["spatialPlan"] = self.spatial_plan
        return payload
