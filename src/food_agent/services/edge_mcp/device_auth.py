"""Dual-credential auth service (v2.3 frozen contract §2.3.2).

1. Same-origin Web observer credential: server-minted HttpOnly cookie `fa_obs_sid`
   (reused across multiple searches in the same browser; never overwritten when valid)
   + optional signed HMAC `streamToken` for cross-origin/CLI clients.
   Unverified X-Device-Id / X-User-Id headers NEVER authorize reading SSE or claiming history.
2. Android execution device credential: client-generated EC P-256 keypair (Android Keystore)
   with proof-of-possession registration creating a fresh principal (409 on duplicate deviceId)
   and atomic same-transaction challenge consumption + token_hash rotation on lost-response recovery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import timedelta
from typing import Any
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from food_agent.contracts.edge_mcp import (
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    RecoverChallengeRequest,
    RecoverChallengeResponse,
    RecoverTokenRequest,
    RecoverTokenResponse,
    SessionAccessContext,
)


class DeviceAuthError(Exception):
    """Structured auth exception carrying HTTP status code and error code."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_ec_p256_signature(
    public_key_pem: str,
    message: bytes,
    signature_b64: str,
) -> bool:
    """Verify a DER-encoded SHA256withECDSA signature against a NIST P-256 SPKI PEM key."""
    try:
        pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
        if not isinstance(pub, ec.EllipticCurvePublicKey):
            return False
        if not isinstance(pub.curve, ec.SECP256R1):
            return False
        sig_bytes = base64.b64decode(signature_b64, validate=True)
        pub.verify(sig_bytes, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


class DeviceAuthService:
    """PostgreSQL-backed credential issuer and verifier for M1."""

    def __init__(
        self,
        pool: Any,
        *,
        hmac_secret: str | None = None,
        challenge_ttl_seconds: int = 60,
        stream_token_ttl_seconds: int = 86_400,
        allow_dev_secret_fallback: bool | None = None,
    ) -> None:
        self._pool = pool
        raw_secret = (
            hmac_secret
            or os.getenv("FOOD_AGENT_SESSION_HMAC_SECRET")
            or os.getenv("FOOD_AGENT_SECRET_KEY")
            or ""
        ).strip()
        if not raw_secret:
            mode = os.getenv("DEPLOYMENT_MODE", "multi_user").strip().lower()
            allow_fallback = (
                allow_dev_secret_fallback
                if allow_dev_secret_fallback is not None
                else (mode == "single_user_debug")
            )
            if not allow_fallback:
                raise RuntimeError(
                    "FOOD_AGENT_SESSION_HMAC_SECRET (or FOOD_AGENT_SECRET_KEY) is required "
                    "in multi_user deployment mode"
                )
            raw_secret = "food-agent-single-user-debug-hmac-secret"
        self._hmac_key = raw_secret.encode("utf-8")
        self._challenge_ttl_seconds = int(challenge_ttl_seconds)
        self._stream_token_ttl_seconds = int(stream_token_ttl_seconds)

    # ------------------------------------------------------------------
    # Signed streamToken (optional non-cookie observer credential)
    # ------------------------------------------------------------------

    def sign_stream_token(self, session_id: str, *, ttl_seconds: int | None = None) -> str:
        exp = int(time.time()) + int(ttl_seconds or self._stream_token_ttl_seconds)
        payload = json.dumps(
            {"sid": session_id, "exp": exp, "v": 1},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        p_b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        sig = hmac.new(self._hmac_key, p_b64.encode("ascii"), hashlib.sha256).digest()
        s_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{p_b64}.{s_b64}"

    def verify_stream_token(self, token: str, expected_session_id: str) -> bool:
        if not token or "." not in token:
            return False
        p_b64, s_b64 = token.split(".", 1)
        expected_sig = hmac.new(self._hmac_key, p_b64.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(s_b64, expected_b64):
            return False
        try:
            padded = p_b64 + "=" * (-len(p_b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except Exception:
            return False
        if data.get("sid") != expected_session_id:
            return False
        exp = int(data.get("exp") or 0)
        return exp >= int(time.time())

    # ------------------------------------------------------------------
    # Android EC P-256 device registration & atomic challenge recovery
    # ------------------------------------------------------------------

    async def register_device(self, req: DeviceRegisterRequest) -> DeviceRegisterResponse:
        """Register a new Android device with EC P-256 PoP; never auto-claims legacy UUIDs."""
        message = f"register:{req.deviceId}:{req.nonce}".encode("utf-8")
        if not verify_ec_p256_signature(req.publicKeyPem, message, req.signature):
            raise DeviceAuthError(403, "INVALID_SIGNATURE", "EC P-256 registration signature invalid")

        new_user_id = str(uuid4())
        raw_token = secrets.token_urlsafe(32)
        token_hash = sha256_hex(raw_token)

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    INSERT INTO device_sessions (
                        device_id, user_id, client_platform, app_version,
                        public_key_pem, token_hash, status,
                        created_at, updated_at, last_seen_at
                    )
                    VALUES ($1, $2::uuid, $3, $4, $5, $6, 'active', clock_timestamp(), clock_timestamp(), clock_timestamp())
                    ON CONFLICT (device_id) DO NOTHING
                    RETURNING device_id, user_id::text AS user_id
                    """,
                    req.deviceId,
                    new_user_id,
                    req.clientPlatform,
                    req.appVersion,
                    req.publicKeyPem.strip(),
                    token_hash,
                )
                if row is None:
                    raise DeviceAuthError(
                        409,
                        "DEVICE_ALREADY_REGISTERED",
                        "deviceId is already registered; use /v1/devices/recover-challenge with original private key",
                    )

        return DeviceRegisterResponse(
            deviceId=row["device_id"],
            userId=row["user_id"],
            deviceToken=raw_token,
        )

    async def create_recovery_challenge(
        self, req: RecoverChallengeRequest
    ) -> RecoverChallengeResponse:
        """Mint a 60s one-time recovery challenge for an existing active device.

        Anti-enumeration (P2 #14): if deviceId does not exist or is inactive, returns an
        indistinguishable synthetic challenge response without writing to PostgreSQL.
        """
        challenge_id = f"ch_{uuid4().hex}"
        nonce = secrets.token_urlsafe(32)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                now_ts = await conn.fetchval("SELECT clock_timestamp()")
                expires_at = now_ts + timedelta(seconds=self._challenge_ttl_seconds)
                dev = await conn.fetchrow(
                    "SELECT device_id, status FROM device_sessions WHERE device_id = $1",
                    req.deviceId,
                )
                if dev is None or dev["status"] != "active":
                    return RecoverChallengeResponse(
                        deviceId=req.deviceId,
                        challenge=nonce,
                        expiresAt=expires_at,
                    )

                await conn.execute(
                    """
                    INSERT INTO device_recovery_challenges (
                        challenge_id, device_id, challenge_nonce, expires_at, consumed_at, created_at
                    )
                    VALUES ($1, $2, $3, $4, NULL, $5)
                    """,
                    challenge_id,
                    req.deviceId,
                    nonce,
                    expires_at,
                    now_ts,
                )

        return RecoverChallengeResponse(
            deviceId=req.deviceId,
            challenge=nonce,
            expiresAt=expires_at,
        )

    async def cleanup_expired_challenges(self) -> int:
        """Delete expired or long-consumed recovery challenges to bound table growth (P2 #14)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM device_recovery_challenges
                WHERE expires_at < clock_timestamp() - INTERVAL '1 hour'
                   OR (consumed_at IS NOT NULL AND consumed_at < clock_timestamp() - INTERVAL '1 hour')
                RETURNING challenge_id
                """
            )
            return len(rows)

    async def recover_device_token(self, req: RecoverTokenRequest) -> RecoverTokenResponse:
        """Atomically consume one-time challenge AND rotate token_hash inside ONE transaction.

        Guarantees strictly ONE success under concurrent recovery attempts for the same challenge.
        """
        message = f"recover:{req.deviceId}:{req.challenge}".encode("utf-8")
        new_raw_token = secrets.token_urlsafe(32)
        new_token_hash = sha256_hex(new_raw_token)

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # 1. Lock device row first for deterministic lock ordering
                dev = await conn.fetchrow(
                    """
                    SELECT device_id, public_key_pem, status
                    FROM device_sessions
                    WHERE device_id = $1
                    FOR UPDATE
                    """,
                    req.deviceId,
                )
                if dev is None or dev["status"] != "active":
                    raise DeviceAuthError(
                        403,
                        "INVALID_SIGNATURE",
                        "Challenge signature verification failed",
                    )

                # 2. Verify EC P-256 signature BEFORE consuming challenge? Wait: check signature first
                #    so an attacker cannot burn a legitimate device's challenge without the private key!
                if not verify_ec_p256_signature(dev["public_key_pem"], message, req.signature):
                    raise DeviceAuthError(403, "INVALID_SIGNATURE", "Challenge signature verification failed")

                # 3. Read wall-clock time AFTER lock and atomically consume the challenge
                adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")
                consumed = await conn.fetchrow(
                    """
                    UPDATE device_recovery_challenges
                    SET consumed_at = $1
                    WHERE device_id = $2
                      AND challenge_nonce = $3
                      AND consumed_at IS NULL
                      AND expires_at >= $1
                    RETURNING challenge_id
                    """,
                    adjudicated_at,
                    req.deviceId,
                    req.challenge,
                )
                if consumed is None:
                    raise DeviceAuthError(
                        409,
                        "CHALLENGE_ALREADY_USED_OR_EXPIRED",
                        "Recovery challenge is invalid, expired, or already consumed",
                    )

                # 4. Rotate token_hash in the exact same transaction
                await conn.execute(
                    """
                    UPDATE device_sessions
                    SET token_hash = $1,
                        updated_at = $2,
                        last_seen_at = $2
                    WHERE device_id = $3
                    """,
                    new_token_hash,
                    adjudicated_at,
                    req.deviceId,
                )

        return RecoverTokenResponse(
            deviceId=req.deviceId,
            deviceToken=new_raw_token,
        )

    async def verify_device_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token or len(raw_token.strip()) < 16:
            return None
        token_hash = sha256_hex(raw_token.strip())
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT device_id, user_id::text AS user_id, client_platform, app_version, status
                FROM device_sessions
                WHERE token_hash = $1 AND status = 'active'
                """,
                token_hash,
            )
            if row is None:
                return None
            # Throttle last_seen_at writes (at most once per 60s) to avoid write amplification (P2 #14)
            await conn.execute(
                """
                UPDATE device_sessions
                SET last_seen_at = clock_timestamp()
                WHERE device_id = $1
                  AND (last_seen_at IS NULL OR last_seen_at < clock_timestamp() - INTERVAL '60 seconds')
                """,
                row["device_id"],
            )
            return dict(row)

    # ------------------------------------------------------------------
    # Session observation & executor binding (multi-search cookie safe)
    # ------------------------------------------------------------------

    async def bind_session_access(
        self,
        session_id: str,
        *,
        existing_observer_cookie: str | None,
        executor_device_id: str | None,
        subject_ref: str,
    ) -> tuple[str | None, str]:
        """Bind a newly created session to its observer credential and optional executor device.

        If the browser already holds a valid `fa_obs_sid` cookie, REUSE its hash and return
        `cookie_to_set = None` so concurrent searches in the same browser never overwrite each other!
        """
        cleaned_cookie = (
            existing_observer_cookie.strip()
            if isinstance(existing_observer_cookie, str) and len(existing_observer_cookie.strip()) >= 24
            else None
        )
        if cleaned_cookie is not None:
            cookie_to_set: str | None = None
            observer_hash = sha256_hex(cleaned_cookie)
        elif executor_device_id is None:
            cookie_to_set = secrets.token_urlsafe(32)
            observer_hash = sha256_hex(cookie_to_set)
        else:
            cookie_to_set = None
            observer_hash = None

        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO session_access_bindings (
                    session_id, observer_token_hash, executor_device_id, subject_ref,
                    created_at, updated_at
                )
                VALUES ($1, $2, $3, $4, clock_timestamp(), clock_timestamp())
                ON CONFLICT (session_id) DO UPDATE
                SET observer_token_hash = COALESCE(session_access_bindings.observer_token_hash, EXCLUDED.observer_token_hash),
                    executor_device_id = COALESCE(session_access_bindings.executor_device_id, EXCLUDED.executor_device_id),
                    updated_at = clock_timestamp()
                """,
                session_id,
                observer_hash,
                executor_device_id,
                subject_ref,
            )

        stream_token = self.sign_stream_token(session_id)
        return cookie_to_set, stream_token

    async def has_session_binding(self, session_id: str) -> bool:
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT 1 FROM session_access_bindings WHERE session_id = $1",
                session_id,
            )
            return val is not None

    async def authorize_session_access(
        self,
        session_id: str,
        *,
        observer_cookie: str | None,
        bearer_token: str | None,
        stream_token_query: str | None,
    ) -> SessionAccessContext | None:
        """Verify observer/executor access strictly via server-verified credentials.

        NEVER accepts raw unverified X-Device-Id or X-User-Id headers.
        """
        async with self._pool.acquire() as conn:
            binding = await conn.fetchrow(
                """
                SELECT session_id, observer_token_hash, executor_device_id, subject_ref
                FROM session_access_bindings
                WHERE session_id = $1
                """,
                session_id,
            )
        if binding is None:
            return None

        # 1. Check verified Android device_token first (grants executor role ONLY if bound device matches!)
        if bearer_token:
            dev = await self.verify_device_token(bearer_token)
            if dev is not None:
                if binding["executor_device_id"] and dev["device_id"] == binding["executor_device_id"]:
                    return SessionAccessContext(
                        session_id=session_id,
                        role="executor",
                        verified_device_id=dev["device_id"],
                        subject_ref=binding["subject_ref"],
                    )
                # Another device cannot observe or execute another device's bound session!
                return None

            # Also allow bearer_token to be a signed streamToken (observer-only)
            if self.verify_stream_token(bearer_token, session_id):
                return SessionAccessContext(
                    session_id=session_id,
                    role="observer",
                    verified_device_id=None,
                    subject_ref=binding["subject_ref"],
                )

        # 2. Check signed ?st=streamToken (observer-only)
        if stream_token_query and self.verify_stream_token(stream_token_query, session_id):
            return SessionAccessContext(
                session_id=session_id,
                role="observer",
                verified_device_id=None,
                subject_ref=binding["subject_ref"],
            )

        # 3. Check same-origin HttpOnly Cookie `fa_obs_sid` (observer-only)
        expected_hash = binding["observer_token_hash"]
        if observer_cookie and expected_hash:
            actual_hash = sha256_hex(observer_cookie.strip())
            if hmac.compare_digest(actual_hash, expected_hash):
                return SessionAccessContext(
                    session_id=session_id,
                    role="observer",
                    verified_device_id=None,
                    subject_ref=binding["subject_ref"],
                )

        return None
