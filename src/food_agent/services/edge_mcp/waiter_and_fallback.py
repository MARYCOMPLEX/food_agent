"""Redis Pub/Sub + 2s PG-poll ClientToolWaiter & durable ClientToolFallbackWorker (P0 #1, #2)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Any
from uuid import uuid4

from loguru import logger

from food_agent.contracts.edge_mcp import (
    ClientToolResultStatus,
    ClientToolState,
    TERMINAL_CLIENT_TOOL_STATES,
)
from food_agent.services.edge_mcp.client_tool_store import ClientToolStore

CloudFallbackExecutorFn = Callable[
    [str, str, dict[str, Any], dict[str, Any]],
    Awaitable[dict[str, Any]],
]


class ClientToolWaiter:
    """Wakeup-accelerated (Redis Pub/Sub + in-process Event) + 2s PG-poll terminal waiter.

    Guarantees:
    - Sub-10ms latency when Redis Pub/Sub or local wakeup fires after terminal DB commit.
    - Zero hang risk even when Redis Pub/Sub drops packets or disconnects (2s PG poll fallback).
    - Respects `search_deadline_at` via lazy sweep/check on every poll cycle.
    """

    CHANNEL_PREFIX = "edge:call_wakeup:"

    def __init__(
        self,
        store: ClientToolStore,
        *,
        redis_url: str | None = None,
    ) -> None:
        self._store = store
        self._redis_url = (redis_url or "").strip() or None
        self._local_events: dict[str, list[asyncio.Event]] = {}
        self._pub_redis: Any = None
        self._pub_lock = asyncio.Lock()

    async def _get_pub_redis(self) -> Any:
        if not self._redis_url:
            return None
        if self._pub_redis is not None:
            return self._pub_redis
        async with self._pub_lock:
            if self._pub_redis is not None:
                return self._pub_redis
            try:
                from redis import asyncio as aioredis

                client = aioredis.from_url(self._redis_url, decode_responses=True)
                await client.ping()
                self._pub_redis = client
            except Exception as exc:
                logger.debug(f"[ClientToolWaiter] Redis pub client unavailable (falling back to PG poll): {exc}")
                return None
        return self._pub_redis

    async def notify_terminal(self, call_id: str, state: str = "TERMINAL") -> None:
        """Fire best-effort local + Redis Pub/Sub wakeup AFTER the PG terminal transaction commits."""
        for ev in list(self._local_events.get(call_id, ())):
            ev.set()
        client = await self._get_pub_redis()
        if client is not None:
            try:
                await client.publish(f"{self.CHANNEL_PREFIX}{call_id}", state)
            except Exception as exc:
                logger.debug(f"[ClientToolWaiter] Redis PUBLISH warning for {call_id}: {exc}")

    async def wait_for_terminal(
        self,
        call_id: str,
        *,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Wait until `call_id` reaches a terminal state in PostgreSQL, returning the authoritative row."""
        poll_sec = max(0.05, float(poll_interval_seconds))
        deadline_mono = (
            asyncio.get_running_loop().time() + float(timeout_seconds)
            if timeout_seconds is not None and timeout_seconds > 0
            else None
        )

        # Immediate fast-path check before allocating subscriptions
        row = await self._store.get_call(call_id)
        if row is None or ClientToolState(row["state"]) in TERMINAL_CLIENT_TOOL_STATES:
            return row

        local_ev = asyncio.Event()
        self._local_events.setdefault(call_id, []).append(local_ev)

        sub_client = None
        pubsub = None
        pubsub_task: asyncio.Task[None] | None = None

        if self._redis_url:
            try:
                from redis import asyncio as aioredis

                sub_client = aioredis.from_url(self._redis_url, decode_responses=True)
                pubsub = sub_client.pubsub()
                await pubsub.subscribe(f"{self.CHANNEL_PREFIX}{call_id}")

                async def _listen_pubsub() -> None:
                    assert pubsub is not None
                    try:
                        async for message in pubsub.listen():
                            if message and message.get("type") == "message":
                                local_ev.set()
                                return
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        return

                pubsub_task = asyncio.create_task(
                    _listen_pubsub(),
                    name=f"edge-call-wakeup:{call_id}",
                )
            except Exception as exc:
                logger.debug(f"[ClientToolWaiter] Redis SUBSCRIBE unavailable for {call_id}: {exc}")

        try:
            while True:
                row = await self._store.get_call(call_id)
                if row is None or ClientToolState(row["state"]) in TERMINAL_CLIENT_TOOL_STATES:
                    return row

                wait_slice = poll_sec
                if deadline_mono is not None:
                    remaining = deadline_mono - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        await self._store.sweep_expired_calls(limit=50)
                        return await self._store.get_call(call_id)
                    wait_slice = min(wait_slice, remaining)

                local_ev.clear()
                # Re-check right after clearing to close the wakeup race window
                row = await self._store.get_call(call_id)
                if row is None or ClientToolState(row["state"]) in TERMINAL_CLIENT_TOOL_STATES:
                    return row

                try:
                    await asyncio.wait_for(local_ev.wait(), timeout=wait_slice)
                except TimeoutError:
                    # 2s PG poll fallback tick: proactively run deterministic sweeper for expired calls
                    with suppress(Exception):
                        await self._store.sweep_expired_calls(limit=50)
        finally:
            listeners = self._local_events.get(call_id)
            if listeners and local_ev in listeners:
                listeners.remove(local_ev)
                if not listeners:
                    self._local_events.pop(call_id, None)
            if pubsub_task is not None:
                pubsub_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pubsub_task
            if pubsub is not None:
                with suppress(Exception):
                    await pubsub.unsubscribe(f"{self.CHANNEL_PREFIX}{call_id}")
                with suppress(Exception):
                    await pubsub.aclose()
            if sub_client is not None:
                with suppress(Exception):
                    await sub_client.aclose()

    async def close(self) -> None:
        if self._pub_redis is not None:
            with suppress(Exception):
                await self._pub_redis.aclose()
            self._pub_redis = None


class ClientToolFallbackWorker:
    """Claims and executes durable `client_tool_fallback_outbox` jobs (P0 #2).

    Ensures API-triggered or Sweeper-triggered fallbacks (e.g. accept/queue/exec timeout)
    actually execute against cloud MCP and converge via `commit_fallback` or `fail_fallback`
    instead of hanging until the 180s hard deadline.
    """

    def __init__(
        self,
        store: ClientToolStore,
        *,
        cloud_executor: CloudFallbackExecutorFn | None = None,
        worker_id: str | None = None,
        lease_seconds: int = 45,
    ) -> None:
        self._store = store
        self._cloud_executor = cloud_executor
        self._worker_id = worker_id or f"fbw_{uuid4().hex[:10]}"
        self._lease_seconds = max(10, int(lease_seconds))

    def set_cloud_executor(self, cloud_executor: CloudFallbackExecutorFn | None) -> None:
        self._cloud_executor = cloud_executor

    async def process_pending_once(self, *, limit: int = 10) -> int:
        """Claim up to `limit` pending/expired-lease fallback jobs and execute them outside DB locks."""
        if self._cloud_executor is None:
            return 0
        claimed = await self._store.claim_pending_fallbacks(
            worker_id=self._worker_id,
            limit=limit,
            lease_seconds=self._lease_seconds,
        )
        if not claimed:
            return 0

        async def _run_one(job: dict[str, Any]) -> int:
            fb_id = str(job["fallback_outbox_id"])
            call_id = str(job["call_id"])
            cap_id = str(job["capability_id"])
            schema_ver = str(job.get("schema_version") or "1.0")
            args = dict(job.get("args_json") or {})
            meta = {
                "task_id": job.get("task_id"),
                "turn_id": job.get("turn_id"),
                "session_id": job.get("session_id"),
                "call_id": call_id,
                "trigger_reason": job.get("trigger_reason"),
            }
            try:
                assert self._cloud_executor is not None
                raw_out = await self._cloud_executor(cap_id, schema_ver, args, meta)
                payload = dict(raw_out) if isinstance(raw_out, Mapping) else {"result": raw_out}
                explicit_status = str(payload.pop("_result_status", "") or "").strip().lower()
                if explicit_status == ClientToolResultStatus.OK_EMPTY.value:
                    res_status = ClientToolResultStatus.OK_EMPTY
                elif explicit_status == ClientToolResultStatus.UNAVAILABLE.value:
                    err_code = str(payload.get("error_code") or "CLOUD_FALLBACK_UNAVAILABLE")
                    await self._store.fail_fallback(call_id, error_code=err_code)
                    await self._store.complete_fallback_outbox(fb_id, status="FAILED", last_error=err_code)
                    return 1
                elif explicit_status in {ClientToolResultStatus.ERROR.value, ClientToolResultStatus.TIMEOUT.value}:
                    err_code = str(payload.get("error_code") or "CLOUD_FALLBACK_ERROR")
                    await self._store.fail_fallback(call_id, error_code=err_code)
                    await self._store.complete_fallback_outbox(fb_id, status="FAILED", last_error=err_code)
                    return 1
                else:
                    items = payload.get("items")
                    has_data = bool(items) if isinstance(items, list) else bool(payload)
                    res_status = (
                        ClientToolResultStatus.OK_WITH_DATA
                        if has_data
                        else ClientToolResultStatus.OK_EMPTY
                    )
                outcome = await self._store.commit_fallback(
                    call_id,
                    result_status=res_status,
                    payload=payload,
                )
                out_status = "COMPLETED" if outcome.accepted else "SKIPPED"
                await self._store.complete_fallback_outbox(
                    fb_id,
                    status=out_status,
                    last_error=None if outcome.accepted else (outcome.reason or "CALL_ALREADY_TERMINAL"),
                )
                return 1
            except Exception as exc:
                err_code = f"CLOUD_FALLBACK_{type(exc).__name__}"
                logger.warning(f"[ClientToolFallbackWorker] fallback failed for call {call_id}: {exc}")
                with suppress(Exception):
                    await self._store.fail_fallback(call_id, error_code=err_code[:64])
                with suppress(Exception):
                    await self._store.complete_fallback_outbox(
                        fb_id,
                        status="FAILED",
                        last_error=str(exc)[:500],
                    )
                return 1

        counts = await asyncio.gather(*(_run_one(j) for j in claimed))
        return sum(counts)
