"""
API Dependencies - FastAPI 依赖注入.

提供统一的用户身份 UUID 解析和存储服务的依赖注入。
"""

from typing import Optional
import uuid

from fastapi import Depends, Header

from food_agent.services.user_storage import (
    User,
    UserStorageService,
    get_user_storage_service,
)

# =============================================================================
# Storage Service Dependency
# =============================================================================

_storage_service: Optional[UserStorageService] = None


async def get_storage() -> UserStorageService:
    """Get UserStorageService instance."""
    global _storage_service
    if _storage_service is None:
        _storage_service = await get_user_storage_service()
    return _storage_service


def _is_valid_uuid(value: Optional[str]) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        uuid.UUID(text)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


# =============================================================================
# User Authentication / Identity Dependencies
# =============================================================================


async def get_current_user_id(
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_device_id: Optional[str] = Header(None, alias="X-Device-Id"),
    storage: UserStorageService = Depends(get_storage),
) -> str:
    """Resolve current user ID into an authoritative ``users.id`` UUID.

    Resolution priority:
    1. Valid existing UUID in ``X-User-Id`` (used directly without device lookup)
    2. ``X-Device-Id`` -> ``get_or_create_user(x_device_id)``
    3. Non-UUID or new ``X-User-Id`` -> ``get_or_create_user(x_user_id)``
    4. Shared legacy anonymous UUID when both headers are omitted
    """
    uid_hdr = x_user_id.strip() if isinstance(x_user_id, str) and x_user_id.strip() else None
    dev_hdr = x_device_id.strip() if isinstance(x_device_id, str) and x_device_id.strip() else None

    if uid_hdr and _is_valid_uuid(uid_hdr):
        existing = await storage.get_user(uid_hdr)
        if existing is not None:
            return existing.id
        if dev_hdr:
            user = await storage.get_or_create_user(dev_hdr)
            return user.id if user else UserStorageService.ANONYMOUS_USER_ID
        user = await storage.get_or_create_user(uid_hdr)
        return user.id if user else uid_hdr

    if dev_hdr:
        user = await storage.get_or_create_user(dev_hdr)
        return user.id if user else UserStorageService.ANONYMOUS_USER_ID

    if uid_hdr:
        user = await storage.get_or_create_user(uid_hdr)
        return user.id if user else UserStorageService.ANONYMOUS_USER_ID

    return UserStorageService.ANONYMOUS_USER_ID


async def get_current_user(
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_device_id: Optional[str] = Header(None, alias="X-Device-Id"),
    storage: UserStorageService = Depends(get_storage),
) -> User:
    """Resolve current User object aligned with ``get_current_user_id``."""
    uid_hdr = x_user_id.strip() if isinstance(x_user_id, str) and x_user_id.strip() else None
    dev_hdr = x_device_id.strip() if isinstance(x_device_id, str) and x_device_id.strip() else None

    if uid_hdr and _is_valid_uuid(uid_hdr):
        user = await storage.get_user(uid_hdr)
        if user is not None:
            return user
        if dev_hdr:
            created = await storage.get_or_create_user(dev_hdr)
            if created is not None:
                return created
        created = await storage.get_or_create_user(uid_hdr)
        if created is not None:
            return created

    if dev_hdr:
        created = await storage.get_or_create_user(dev_hdr)
        if created is not None:
            return created

    if uid_hdr:
        created = await storage.get_or_create_user(uid_hdr)
        if created is not None:
            return created

    anon = await storage.get_anonymous_user()
    if anon is not None:
        return anon
    return User(
        id=UserStorageService.ANONYMOUS_USER_ID,
        device_id="anonymous",
        name="Anonymous",
    )
