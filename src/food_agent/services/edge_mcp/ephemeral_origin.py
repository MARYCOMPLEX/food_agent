"""RAM-only ephemeral GPS origin handoff, single cloud WGS84->GCJ02 converter, and privacy sanitizers.

Frozen v2.3 invariants:
- Raw user GPS `(lat, lng)` NEVER enters PostgreSQL, Temporal history, Redis shared caches, or logs.
- Checkpoints / outbox / tool args only carry `$ephemeral:request_gps_origin` + `coordType`.
- Cloud Geo Adapter is the SINGLE authoritative `WGS84 -> GCJ02` converter.
- Lifecycle is bound to the ENTIRE single search request (supports multiple consecutive planning rounds),
  deleted upon request completion (or 180s hard TTL fallback).
- Multi-process FastAPI deployments pass only non-sensitive `holderUrl` so Worker fetches from the exact
  receiving process over an HMAC-authenticated internal endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from food_agent.contracts.edge_mcp import (
    CoordType,
    EPHEMERAL_GPS_ORIGIN_REF,
    EphemeralLocationInput,
    EphemeralOriginMeta,
)

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323

_GPS_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "lat",
        "lng",
        "lon",
        "latitude",
        "longitude",
        "gcj_lat",
        "gcj_lng",
        "wgs_lat",
        "wgs_lng",
        "origin_lat",
        "origin_lng",
        "origin_coord",
        "origin_location",
        "user_location",
        "gps_origin",
    }
)

_GPS_SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "_lat",
    "_lng",
    "_lon",
    "_latitude",
    "_longitude",
    "_coord",
    "_coords",
    "_gps",
)


def _is_gps_sensitive_key(key: Any) -> bool:
    norm = str(key or "").strip().lower()
    return norm in _GPS_SENSITIVE_KEYS or norm.endswith(_GPS_SENSITIVE_KEY_SUFFIXES)

_COORD_KV_LOG_RE = re.compile(
    r"""(?i)(?:origin_coord|origin_location|user_location|gps_origin|["']?(?:lat|lng|lon|latitude|longitude)["']?\s*[:=]\s*)-?\d{1,3}\.\d{2,}"""
)
_COORD_ARRAY_OR_PAIR_RE = re.compile(
    r"""(?<![\w.-])(\[?\s*-?(?:1[0-7]\d|[1-9]?\d)\.\d{2,}\s*,\s*-?(?:1[0-7]\d|[1-9]?\d)\.\d{2,}\s*\]?)(?![\w.-])"""
)


def _out_of_china(lat: float, lng: float) -> bool:
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    """Convert WGS-84 coordinates to GCJ-02 (AMap standard)."""
    if _out_of_china(lat, lng):
        return (lat, lng)
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return (round(lat + dlat, 6), round(lng + dlng, 6))


@dataclass(frozen=True)
class ConvertedOrigin:
    lat: float
    lng: float
    coord_type: CoordType
    converted_once: bool


def convert_origin_for_amap(
    lat: float,
    lng: float,
    coord_type: CoordType,
) -> ConvertedOrigin:
    """Single authoritative Cloud Geo Adapter conversion point (never double-converts)."""
    if coord_type == CoordType.WGS84:
        gcj_lat, gcj_lng = wgs84_to_gcj02(lat, lng)
        return ConvertedOrigin(
            lat=gcj_lat,
            lng=gcj_lng,
            coord_type=CoordType.GCJ02,
            converted_once=True,
        )
    return ConvertedOrigin(
        lat=lat,
        lng=lng,
        coord_type=CoordType.GCJ02,
        converted_once=False,
    )


def strip_raw_gps_from_payload(
    obj: Any,
    *,
    replace_with_ref: bool = False,
) -> Any:
    """Recursively strip raw origin coordinates before writing to PG, Temporal, or outbox."""
    if isinstance(obj, Mapping):
        if {"lat", "lng"}.issubset({str(k).lower() for k in obj.keys()}) and (
            obj.get("consentScope") == "request_only" or replace_with_ref
        ):
            return {
                "originRef": EPHEMERAL_GPS_ORIGIN_REF,
                "coordType": str(obj.get("coordType") or CoordType.WGS84.value),
            }
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            low = str(k).strip().lower()
            if low in _GPS_SENSITIVE_KEYS:
                if replace_with_ref and low in {"origin_coord", "origin_location", "user_location", "gps_origin"}:
                    cleaned[str(k)] = EPHEMERAL_GPS_ORIGIN_REF
                continue
            cleaned[str(k)] = strip_raw_gps_from_payload(v, replace_with_ref=replace_with_ref)
        return cleaned
    if isinstance(obj, list):
        return [strip_raw_gps_from_payload(item, replace_with_ref=replace_with_ref) for item in obj]
    if isinstance(obj, tuple):
        return [strip_raw_gps_from_payload(item, replace_with_ref=replace_with_ref) for item in obj]
    return obj


def mask_gps_text(text: str) -> str:
    """Mask raw GPS coordinate key/value pairs, bare `lat,lng` pairs, and JSON arrays (P2 #16)."""
    if not text:
        return text
    redacted = _COORD_KV_LOG_RE.sub("[REDACTED_GPS]", text)

    def _replace_pair(match: re.Match[str]) -> str:
        raw = match.group(1)
        cleaned = raw.strip("[] ")
        parts = [p.strip() for p in cleaned.split(",")]
        if len(parts) != 2:
            return raw
        try:
            a, b = float(parts[0]), float(parts[1])
        except ValueError:
            return raw
        # Only redact plausible geographic coordinate pairs (one in [-90,90], other in [-180,180], non-trivial precision)
        is_lat_lng = (-90.0 <= a <= 90.0 and -180.0 <= b <= 180.0) or (
            -180.0 <= a <= 180.0 and -90.0 <= b <= 90.0
        )
        if is_lat_lng and (abs(a) >= 1.0 or abs(b) >= 1.0):
            return "[REDACTED_GPS]"
        return raw

    return _COORD_ARRAY_OR_PAIR_RE.sub(_replace_pair, redacted)


def sanitize_log_value(value: Any) -> Any:
    """Recursively redact GPS strings/dicts inside Loguru `extra` or structured log fields."""
    if isinstance(value, str):
        return mask_gps_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if _is_gps_sensitive_key(k):
                out[str(k)] = "[REDACTED_GPS]"
            else:
                out[str(k)] = sanitize_log_value(v)
        return out
    if isinstance(value, list):
        return [sanitize_log_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_log_value(item) for item in value)
    return value


def redact_loguru_record(record: dict[str, Any]) -> None:
    """Loguru patcher redacting message, extra dict, and exception string arguments (P2 #16)."""
    msg = record.get("message")
    if isinstance(msg, str) and msg:
        record["message"] = mask_gps_text(msg)
    extra = record.get("extra")
    if isinstance(extra, dict) and extra:
        for k in list(extra.keys()):
            if _is_gps_sensitive_key(k):
                extra[k] = "[REDACTED_GPS]"
            else:
                extra[k] = sanitize_log_value(extra[k])
    exc = record.get("exception")
    if exc is not None and getattr(exc, "value", None) is not None:
        exc_val = exc.value
        if hasattr(exc_val, "args") and isinstance(exc_val.args, tuple) and exc_val.args:
            redacted_args = tuple(
                mask_gps_text(a) if isinstance(a, str) else a for a in exc_val.args
            )
            if redacted_args != exc_val.args:
                try:
                    exc_val.args = redacted_args
                except Exception:
                    pass


@dataclass
class _OriginEntry:
    lat: float
    lng: float
    coord_type: CoordType
    expires_at: float


class EphemeralOriginStore:
    """Pure RAM-only TTL store for per-request GPS origins with multi-process HMAC handoff."""

    def __init__(
        self,
        *,
        internal_secret: str | None = None,
        allow_dev_secret_fallback: bool | None = None,
    ) -> None:
        raw = (
            internal_secret
            or os.getenv("FOOD_AGENT_INTERNAL_HANDOFF_SECRET")
            or os.getenv("FOOD_AGENT_SECRET_KEY")
            or ""
        ).strip()
        if not raw:
            mode = os.getenv("DEPLOYMENT_MODE", "multi_user").strip().lower()
            allow_fallback = (
                allow_dev_secret_fallback
                if allow_dev_secret_fallback is not None
                else (mode == "single_user_debug")
            )
            if not allow_fallback:
                raise RuntimeError(
                    "FOOD_AGENT_INTERNAL_HANDOFF_SECRET (or FOOD_AGENT_SECRET_KEY) is required "
                    "in multi_user deployment mode"
                )
            raw = "food-agent-single-user-debug-internal-handoff-secret"
        self._secret = raw.encode("utf-8")
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], _OriginEntry] = {}

    def sign_handoff_token(self, task_id: str, turn_id: str) -> str:
        msg = f"ephemeral_origin:{task_id}:{turn_id}".encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def verify_handoff_token(self, task_id: str, turn_id: str, token: str) -> bool:
        expected = self.sign_handoff_token(task_id, turn_id)
        return bool(token) and hmac.compare_digest(expected, token)

    def _evict_expired_locked(self, now_mono: float) -> None:
        expired = [k for k, v in self._entries.items() if v.expires_at <= now_mono]
        for k in expired:
            self._entries.pop(k, None)

    def stash(
        self,
        task_id: str,
        turn_id: str,
        location: EphemeralLocationInput,
        *,
        holder_url: str,
        ttl_seconds: float = 180.0,
    ) -> EphemeralOriginMeta:
        """Store raw GPS strictly in process RAM and return non-sensitive metadata."""
        coord_type = location.coordType or CoordType.GCJ02
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)
            self._entries[(task_id, turn_id)] = _OriginEntry(
                lat=float(location.lat),
                lng=float(location.lng),
                coord_type=coord_type,
                expires_at=now_mono + float(ttl_seconds),
            )
        return EphemeralOriginMeta(
            hasEphemeralOrigin=True,
            originRef=EPHEMERAL_GPS_ORIGIN_REF,
            coordType=coord_type,
            consentScope=location.consentScope,
            holderUrl=holder_url,
        )

    def get_local(self, task_id: str, turn_id: str) -> dict[str, Any] | None:
        """Read without deleting — keeps origin alive across multiple rounds of ONE search request."""
        now_mono = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now_mono)
            entry = self._entries.get((task_id, turn_id))
            if entry is None:
                return None
            return {
                "lat": entry.lat,
                "lng": entry.lng,
                "coordType": entry.coord_type.value,
            }

    def get_internal(self, task_id: str, turn_id: str, signature: str) -> dict[str, Any] | None:
        if not self.verify_handoff_token(task_id, turn_id, signature):
            return None
        return self.get_local(task_id, turn_id)

    def delete_local(self, task_id: str, turn_id: str) -> bool:
        """Explicitly wipe origin from RAM once the entire search request completes."""
        with self._lock:
            return self._entries.pop((task_id, turn_id), None) is not None

    def delete_internal(self, task_id: str, turn_id: str, signature: str) -> bool:
        if not self.verify_handoff_token(task_id, turn_id, signature):
            return False
        return self.delete_local(task_id, turn_id)

    async def fetch_for_worker(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any] | None:
        """Resolve ephemeral GPS from local RAM first, or from receiving FastAPI process via holderUrl."""
        local = self.get_local(task_id, turn_id)
        if local is not None:
            return local
        if not holder_url:
            return None

        token = self.sign_handoff_token(task_id, turn_id)
        url = f"{holder_url.rstrip('/')}/v1/internal/ephemeral-origin/{task_id}/{turn_id}"
        headers = {"X-Internal-Handoff-Token": token}
        try:
            if http_client is not None:
                resp = await http_client.get(url, headers=headers, timeout=3.0)
            else:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    resp = await client.get(url, headers=headers)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, dict) or "lat" not in data or "lng" not in data:
            return None
        return data

    async def release_for_worker(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Wipe RAM origin from both Worker local cache and receiving FastAPI holder upon turn end."""
        self.delete_local(task_id, turn_id)
        if not holder_url:
            return
        token = self.sign_handoff_token(task_id, turn_id)
        url = f"{holder_url.rstrip('/')}/v1/internal/ephemeral-origin/{task_id}/{turn_id}"
        headers = {"X-Internal-Handoff-Token": token}
        try:
            if http_client is not None:
                await http_client.delete(url, headers=headers, timeout=2.0)
            else:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    await client.delete(url, headers=headers)
        except Exception:
            pass
