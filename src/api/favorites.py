"""
Favorites Routes - 收藏 API 路由.

Endpoints:
- GET /v1/favorites
- POST /v1/favorites
- DELETE /v1/favorites/{restaurantId}
- GET /v1/favorites/{restaurantId}/check
"""

from collections.abc import Mapping
import re
from typing import Any

from fastapi import APIRouter, Depends, Path, Request
from loguru import logger

from api.deps import get_current_user_id, get_storage
from api.schemas import FavoriteAddRequest, FavoriteResponse
from food_agent.contracts import FeedbackAction, get_user_memory_runtime
from food_agent.services.user_storage import UserStorageService

router = APIRouter(prefix="/v1/favorites", tags=["favorites"])


def _legacy_subject_refs(request: Request | None) -> tuple[str | None, ...]:
    if request is None:
        return ()
    hdrs = getattr(request, "headers", {})
    return (hdrs.get("X-User-Id"), hdrs.get("X-Device-Id"))


def _restaurant_to_dict(restaurant: Any) -> dict[str, Any]:
    if hasattr(restaurant, "to_dict") and callable(restaurant.to_dict):
        return dict(restaurant.to_dict())
    if isinstance(restaurant, Mapping):
        return dict(restaurant)
    return {}


def _parse_optional_price(raw_price: str | float | int | None) -> float | None:
    if raw_price is None:
        return None
    if isinstance(raw_price, (int, float)):
        return float(raw_price) if float(raw_price) > 1.0 else None
    m = re.search(r"(\d+(?:\.\d+)?)", str(raw_price))
    if not m:
        return None
    val = float(m.group(1))
    return val if val > 1.0 else None


@router.get("")
async def get_favorites(
    user_id: str = Depends(get_current_user_id),
    storage: UserStorageService = Depends(get_storage),
):
    """Get all user's favorites with full restaurant details."""
    favorites = await storage.get_favorites(user_id)
    return {
        "success": True,
        "data": {
            "items": [f.to_dict() for f in favorites],
            "total": len(favorites),
        },
    }


@router.post("", response_model=FavoriteResponse)
async def add_favorite(
    request: FavoriteAddRequest,
    http_request: Request,
    user_id: str = Depends(get_current_user_id),
    storage: UserStorageService = Depends(get_storage),
):
    """Add a restaurant to favorites and ingest INFERRED personalization affinity."""
    if await storage.check_favorite(user_id, request.restaurantId):
        return FavoriteResponse(
            success=True,
            message="已在收藏中",
            isFavorite=True,
        )

    restaurant = await storage.get_restaurant(request.restaurantId)
    if not restaurant and request.name and callable(getattr(storage, "upsert_restaurant", None)):
        valid_rating = (
            float(request.rating)
            if request.rating is not None and float(request.rating) > 1.0
            else None
        )
        candidate_payload: dict[str, Any] = {
            "id": request.restaurantId,
            "name": request.name.strip(),
            "category": request.cuisine or request.category,
            "rating": valid_rating,
            "averagePrice": _parse_optional_price(request.priceRange),
            "location": request.location or "",
            "tags": list(request.tags or ()),
        }
        try:
            restaurant = await storage.upsert_restaurant(candidate_payload)
        except Exception as exc:
            logger.debug(f"upsert_restaurant on add_favorite skipped: {exc}")

    if not restaurant:
        return FavoriteResponse(
            success=False,
            message="餐厅不存在",
            isFavorite=False,
        )

    saved = await storage.add_favorite(user_id, request.restaurantId)
    persisted = bool(saved) or await storage.check_favorite(user_id, request.restaurantId)
    if not persisted:
        return FavoriteResponse(
            success=False,
            message="收藏失败，请稍后重试",
            isFavorite=False,
        )

    rest_dict = _restaurant_to_dict(restaurant)
    if request.cuisine and not rest_dict.get("category"):
        rest_dict["category"] = request.cuisine
    if request.location and not rest_dict.get("location"):
        rest_dict["location"] = request.location
    try:
        await get_user_memory_runtime().ingest_favorite_feedback(
            subject_ref=user_id,
            restaurant=rest_dict,
            action=FeedbackAction.FAVORITE,
            legacy_subject_refs=_legacy_subject_refs(http_request),
        )
    except Exception as exc:
        logger.debug(f"ingest_favorite_feedback degraded: {exc}")

    return FavoriteResponse(
        success=True,
        message="已添加到收藏",
        isFavorite=True,
    )


@router.delete("/{restaurantId}", response_model=FavoriteResponse)
async def remove_favorite(
    http_request: Request,
    restaurantId: str = Path(..., description="餐厅Hash ID (32字符)"),
    user_id: str = Depends(get_current_user_id),
    storage: UserStorageService = Depends(get_storage),
):
    """Remove a restaurant from favorites and revoke its INFERRED personalization affinity."""
    restaurant = await storage.get_restaurant(restaurantId)
    rest_dict = _restaurant_to_dict(restaurant) if restaurant is not None else None
    await storage.remove_favorite(user_id, restaurantId)
    try:
        await get_user_memory_runtime().revoke_favorite_feedback(
            subject_ref=user_id,
            restaurant_id=restaurantId,
            restaurant=rest_dict,
            legacy_subject_refs=_legacy_subject_refs(http_request),
        )
    except Exception as exc:
        logger.debug(f"revoke_favorite_feedback degraded: {exc}")

    return FavoriteResponse(
        success=True,
        message="已从收藏中移除",
        isFavorite=False,
    )


@router.get("/{restaurantId}/check")
async def check_favorite(
    restaurantId: str = Path(..., description="餐厅Hash ID (32字符)"),
    user_id: str = Depends(get_current_user_id),
    storage: UserStorageService = Depends(get_storage),
):
    """Check if a restaurant is in favorites."""
    is_favorite = await storage.check_favorite(user_id, restaurantId)

    return {
        "success": True,
        "data": {
            "isFavorite": is_favorite,
        },
    }
