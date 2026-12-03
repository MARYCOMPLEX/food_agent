"""Fail-closed Gate B shared-cache admission policy across ALL 3 cloud layers (TTLCache + Redis + PG).

Frozen v2.3 invariants:
- Gate A (current session use) and Gate B (cross-user shared cache admission) are strictly separate.
- In `DEPLOYMENT_MODE=multi_user` (default): ALL three checks (confirmed license_basis, allowed_fields
  whitelist, retention_ttl > 0) are unconditionally enforced; any single-user debug env override is IGNORED.
- In `DEPLOYMENT_MODE=single_user_debug` (strictly isolated local single-user debug only): an explicit
  debug override may allow whitelisted sharing for unverified third-party sources, emitting a loud warning.
- User GPS origin & private member pricing (`price_scope="user_private"`) are ALWAYS prohibited from
  all 3 shared layers in EVERY deployment mode.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from loguru import logger

from food_agent.contracts.edge_mcp import (
    CacheScope,
    DeploymentMode,
    LicenseBasis,
    SharedCacheAdmissionRule,
    SharedCacheDecision,
    contains_forbidden_credential_key,
)

_DEFAULT_RULES: dict[str, SharedCacheAdmissionRule] = {
    "xhs": SharedCacheAdmissionRule(
        source_domain="xhs",
        license_basis=LicenseBasis.SELF_USE_ONLY_UNVERIFIED,
        allowed_fields=(
            "note_id",
            "city",
            "title",
            "sanitized_text",
            "public_comments",
            "collected_at",
            "source_channel",
        ),
        retention_ttl_seconds=7 * 86_400,
        default_scope=CacheScope.SESSION_ONLY,
    ),
    "dianping": SharedCacheAdmissionRule(
        source_domain="dianping",
        license_basis=LicenseBasis.SELF_USE_ONLY_UNVERIFIED,
        allowed_fields=(
            "shop_id",
            "name",
            "city",
            "address",
            "opening_hours",
            "public_rating",
            "avg_price",
            "collected_at",
            "source_channel",
        ),
        retention_ttl_seconds=3 * 86_400,
        default_scope=CacheScope.SESSION_ONLY,
    ),
    "ctrip_hotel_quote": SharedCacheAdmissionRule(
        source_domain="ctrip_hotel_quote",
        license_basis=LicenseBasis.SELF_USE_ONLY_UNVERIFIED,
        allowed_fields=(
            "hotel_id",
            "hotel_name",
            "checkin_date",
            "checkout_date",
            "guests",
            "room_type",
            "public_price",
            "price_scope",
            "collected_at",
        ),
        retention_ttl_seconds=900,
        default_scope=CacheScope.SESSION_ONLY,
    ),
    "ctrip_hotel_reviews": SharedCacheAdmissionRule(
        source_domain="ctrip_hotel_reviews",
        license_basis=LicenseBasis.SELF_USE_ONLY_UNVERIFIED,
        allowed_fields=(
            "hotel_id",
            "public_reviews",
            "rating",
            "collected_at",
        ),
        retention_ttl_seconds=7 * 86_400,
        default_scope=CacheScope.SESSION_ONLY,
    ),
    "geo": SharedCacheAdmissionRule(
        source_domain="geo",
        license_basis=LicenseBasis.SELF_USE_ONLY_UNVERIFIED,
        allowed_fields=(
            "place_key",
            "city",
            "canonical_name",
            "poi_id",
            "longitude",
            "latitude",
            "coordinate_system",
            "address",
            "district",
            "business_area",
            "category",
            "opening_hours",
            "rating",
            "collected_at",
        ),
        retention_ttl_seconds=0,
        default_scope=CacheScope.SESSION_ONLY,
    ),
    "user_gps": SharedCacheAdmissionRule(
        source_domain="user_gps",
        license_basis=LicenseBasis.PROHIBITED,
        allowed_fields=(),
        retention_ttl_seconds=0,
        default_scope=CacheScope.SESSION_ONLY,
    ),
}


class SharedCacheGateBPolicy:
    """Evaluates whether an observation may enter ANY cloud shared layer (TTLCache + Redis + PG)."""

    def __init__(
        self,
        *,
        deployment_mode: DeploymentMode | None = None,
        allow_debug_unverified_sharing: bool | None = None,
        confirmed_sources: frozenset[str] | None = None,
        geo_retention_ttl_seconds: int | None = None,
    ) -> None:
        raw_mode = (
            deployment_mode.value
            if deployment_mode is not None
            else os.getenv("DEPLOYMENT_MODE", DeploymentMode.MULTI_USER.value)
        ).strip().lower()
        self._deployment_mode = (
            DeploymentMode.SINGLE_USER_DEBUG
            if raw_mode == DeploymentMode.SINGLE_USER_DEBUG.value
            else DeploymentMode.MULTI_USER
        )
        raw_debug_override = (
            allow_debug_unverified_sharing
            if allow_debug_unverified_sharing is not None
            else os.getenv("SINGLE_USER_DEBUG_ALLOW_SHARED_CACHE", "false").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        # In multi_user mode, debug override is UNCONDITIONALLY IGNORED.
        self._debug_override_active = (
            self._deployment_mode == DeploymentMode.SINGLE_USER_DEBUG and bool(raw_debug_override)
        )
        if self._debug_override_active:
            logger.warning(
                "[Gate B] DEPLOYMENT_MODE=single_user_debug with SINGLE_USER_DEBUG_ALLOW_SHARED_CACHE=true; "
                "NEVER use this flag in multi-user or public deployments!"
            )

        if confirmed_sources is not None:
            self._confirmed_sources = frozenset(s.strip().lower() for s in confirmed_sources)
        else:
            env_confirmed = os.getenv("GATE_B_CONFIRMED_SOURCES", "")
            self._confirmed_sources = frozenset(
                item.strip().lower() for item in env_confirmed.split(",") if item.strip()
            )

        if geo_retention_ttl_seconds is not None:
            self._geo_ttl = max(0, int(geo_retention_ttl_seconds))
        else:
            self._geo_ttl = max(0, int(os.getenv("GEO_CACHE_PERSISTENCE_TTL_SECONDS", "0") or "0"))

    @property
    def deployment_mode(self) -> DeploymentMode:
        return self._deployment_mode

    def evaluate(
        self,
        source_domain: str,
        payload: Mapping[str, Any],
    ) -> SharedCacheDecision:
        """Return fail-closed Gate B decision covering TTLCache, Redis, and PG simultaneously."""
        domain = str(source_domain or "").strip().lower()

        # 1. Credential leak hard block
        leaked = contains_forbidden_credential_key(payload)
        if leaked is not None:
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason=f"FORBIDDEN_CREDENTIAL_KEY:{leaked}",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        # 2. User private pricing / personal GPS origin ALWAYS prohibited in every mode
        if domain == "user_gps" or payload.get("consentScope") == "request_only":
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="PROHIBITED_USER_PRIVATE_GPS",
                filtered_payload={},
                retention_ttl_seconds=0,
            )
        if str(payload.get("price_scope") or "").strip().lower() == "user_private":
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="PROHIBITED_USER_PRIVATE_PRICE",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        rule = _DEFAULT_RULES.get(domain)
        if rule is None:
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="UNKNOWN_SOURCE_FAIL_CLOSED",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        if rule.license_basis == LicenseBasis.PROHIBITED:
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="SOURCE_PROHIBITED",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        # Determine effective license basis & retention TTL
        is_confirmed = domain in self._confirmed_sources or rule.license_basis == LicenseBasis.CONFIRMED_POLICY
        effective_ttl = self._geo_ttl if domain == "geo" else rule.retention_ttl_seconds

        if not is_confirmed:
            if not self._debug_override_active:
                return SharedCacheDecision(
                    allow_shared_all_layers=False,
                    scope=CacheScope.SESSION_ONLY,
                    reason="UNVERIFIED_SOURCE_LICENSE_SESSION_ONLY",
                    filtered_payload={},
                    retention_ttl_seconds=0,
                )
            # In isolated single_user_debug with explicit override, assign bounded debug TTL for geo if 0
            if domain == "geo" and effective_ttl <= 0:
                effective_ttl = 86_400

        if effective_ttl <= 0:
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="MISSING_RETENTION_TTL_POLICY",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        # 3. For Ctrip public quotes, require full applicability tuple
        if domain == "ctrip_hotel_quote":
            required_quote_keys = ("hotel_id", "checkin_date", "checkout_date", "guests", "room_type")
            if str(payload.get("price_scope") or "").strip().lower() != "public_anonymous" or any(
                not payload.get(k) for k in required_quote_keys
            ):
                return SharedCacheDecision(
                    allow_shared_all_layers=False,
                    scope=CacheScope.SESSION_ONLY,
                    reason="CTRIP_QUOTE_MISSING_PUBLIC_SCOPE_OR_CONDITIONS",
                    filtered_payload={},
                    retention_ttl_seconds=0,
                )

        # 4. Strict field whitelist projection
        allowed_set = set(rule.allowed_fields)
        filtered = {k: v for k, v in payload.items() if k in allowed_set}
        if not filtered:
            return SharedCacheDecision(
                allow_shared_all_layers=False,
                scope=CacheScope.SESSION_ONLY,
                reason="NO_WHITELISTED_FIELDS",
                filtered_payload={},
                retention_ttl_seconds=0,
            )

        return SharedCacheDecision(
            allow_shared_all_layers=True,
            scope=CacheScope.SHARED_ALL_LAYERS,
            reason="ALLOWED_WHITELISTED_SHARED",
            filtered_payload=filtered,
            retention_ttl_seconds=effective_ttl,
        )
