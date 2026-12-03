"""Unified EdgeMcpRuntime facade implementing EdgeMcpRuntimePort for API & Worker composition."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from loguru import logger

from food_agent.contracts.edge_mcp import (
    ClientToolAckRequest,
    ClientToolAdjudicationResult,
    ClientToolResultRequest,
    ClientToolStateRequest,
    DeploymentMode,
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    EphemeralLocationInput,
    EphemeralOriginMeta,
    PendingClientToolCall,
    RecoverChallengeRequest,
    RecoverChallengeResponse,
    RecoverTokenRequest,
    RecoverTokenResponse,
    SessionAccessContext,
)
from food_agent.contracts import EventEnvelope
from food_agent.events.types import SearchEvent, SearchEventType
from food_agent.services.edge_mcp.client_tool_store import ClientToolStore, PlannedStepSpec
from food_agent.services.edge_mcp.device_auth import DeviceAuthService
from food_agent.services.edge_mcp.ephemeral_origin import EphemeralOriginStore
from food_agent.services.edge_mcp.gate_b_policy import SharedCacheGateBPolicy
from food_agent.services.edge_mcp.round_recovery import RoundRecoveryCoordinator
from food_agent.services.edge_mcp.waiter_and_fallback import (
    ClientToolFallbackWorker,
    ClientToolWaiter,
    CloudFallbackExecutorFn,
)


class EdgeMcpRuntime:
    """Composes M1/M2 device auth, state machine, waiter, outbox relay, fallback worker, GPS handoff, and Gate B."""

    def __init__(
        self,
        pool: Any,
        *,
        event_bus_getter: Any | None = None,
        reliable_event_bus: Any | None = None,
        redis_url: str | None = None,
        cloud_fallback_executor: CloudFallbackExecutorFn | None = None,
        hmac_secret: str | None = None,
        internal_handoff_secret: str | None = None,
        gate_b_policy: SharedCacheGateBPolicy | None = None,
        allow_dev_secret_fallback: bool | None = None,
        expired_shared_cleanup_fn: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.gate_b_policy = gate_b_policy or SharedCacheGateBPolicy()
        allow_dev_secrets = (
            allow_dev_secret_fallback
            if allow_dev_secret_fallback is not None
            else self.gate_b_policy.deployment_mode == DeploymentMode.SINGLE_USER_DEBUG
        )
        self.device_auth = DeviceAuthService(
            pool,
            hmac_secret=hmac_secret,
            allow_dev_secret_fallback=allow_dev_secrets,
        )
        self.tool_store = ClientToolStore(pool)
        self.waiter = ClientToolWaiter(self.tool_store, redis_url=redis_url)
        self.tool_store.set_on_call_terminal(self.waiter.notify_terminal)
        self.fallback_worker = ClientToolFallbackWorker(
            self.tool_store,
            cloud_executor=cloud_fallback_executor,
        )
        self.ephemeral_origin = EphemeralOriginStore(
            internal_secret=internal_handoff_secret,
            allow_dev_secret_fallback=allow_dev_secrets,
        )
        self.round_recovery = RoundRecoveryCoordinator(self.tool_store)
        self._event_bus_getter = event_bus_getter
        self._reliable_event_bus = reliable_event_bus
        self._expired_shared_cleanup_fn = expired_shared_cleanup_fn
        self._relay_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def set_cloud_fallback_executor(self, executor: CloudFallbackExecutorFn | None) -> None:
        self.fallback_worker.set_cloud_executor(executor)

    def set_reliable_event_bus(self, reliable_event_bus: Any | None) -> None:
        self._reliable_event_bus = reliable_event_bus

    # ------------------------------------------------------------------
    # EdgeMcpRuntimePort methods — Device Auth & Session Access
    # ------------------------------------------------------------------

    async def register_device(self, req: DeviceRegisterRequest) -> DeviceRegisterResponse:
        return await self.device_auth.register_device(req)

    async def create_recovery_challenge(
        self, req: RecoverChallengeRequest
    ) -> RecoverChallengeResponse:
        return await self.device_auth.create_recovery_challenge(req)

    async def recover_device_token(self, req: RecoverTokenRequest) -> RecoverTokenResponse:
        return await self.device_auth.recover_device_token(req)

    async def verify_device_token(self, raw_token: str) -> dict[str, Any] | None:
        return await self.device_auth.verify_device_token(raw_token)

    async def bind_session_access(
        self,
        session_id: str,
        *,
        existing_observer_cookie: str | None,
        executor_device_id: str | None,
        subject_ref: str,
    ) -> tuple[str | None, str]:
        return await self.device_auth.bind_session_access(
            session_id,
            existing_observer_cookie=existing_observer_cookie,
            executor_device_id=executor_device_id,
            subject_ref=subject_ref,
        )

    async def authorize_session_access(
        self,
        session_id: str,
        *,
        observer_cookie: str | None,
        bearer_token: str | None,
        stream_token_query: str | None,
    ) -> SessionAccessContext | None:
        return await self.device_auth.authorize_session_access(
            session_id,
            observer_cookie=observer_cookie,
            bearer_token=bearer_token,
            stream_token_query=stream_token_query,
        )

    async def has_session_binding(self, session_id: str) -> bool:
        return await self.device_auth.has_session_binding(session_id)

    async def is_multi_user_mode(self) -> bool:
        return self.gate_b_policy.deployment_mode == DeploymentMode.MULTI_USER

    # ------------------------------------------------------------------
    # EdgeMcpRuntimePort methods — Client Tool Callbacks & Execution
    # ------------------------------------------------------------------

    async def list_pending_calls(
        self,
        session_id: str,
        verified_device_id: str,
    ) -> list[PendingClientToolCall]:
        return await self.tool_store.list_pending_calls(session_id, verified_device_id)

    async def ack_call(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolAckRequest,
    ) -> ClientToolAdjudicationResult:
        return await self.tool_store.ack_call(call_id, verified_device_id, req)

    async def update_call_state(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolStateRequest,
    ) -> ClientToolAdjudicationResult:
        return await self.tool_store.update_call_state(call_id, verified_device_id, req)

    async def submit_client_result(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolResultRequest,
    ) -> ClientToolAdjudicationResult:
        return await self.tool_store.submit_client_result(call_id, verified_device_id, req)

    async def get_round_checkpoint(
        self,
        task_id: str,
        turn_id: str,
        round_index: int,
    ) -> dict[str, Any] | None:
        return await self.tool_store.get_round_checkpoint(task_id, turn_id, round_index)

    async def list_step_observations(
        self,
        task_id: str,
        turn_id: str,
        round_index: int,
    ) -> dict[str, dict[str, Any]]:
        return await self.tool_store.list_step_observations(task_id, turn_id, round_index)

    async def record_step_observation(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        step_id: str,
        execution_target: str,
        call_id: str | None,
        result_status: str,
        observation: Mapping[str, Any],
    ) -> None:
        await self.tool_store.record_step_observation(
            task_id=task_id,
            turn_id=turn_id,
            round_index=round_index,
            step_id=step_id,
            execution_target=execution_target,
            call_id=call_id,
            result_status=result_status,
            observation=observation,
        )

    async def mark_round_completed(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        critique: Mapping[str, Any],
    ) -> None:
        await self.tool_store.mark_round_completed(
            task_id=task_id,
            turn_id=turn_id,
            round_index=round_index,
            critique=critique,
        )

    async def freeze_round_and_enqueue_calls(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        session_id: str,
        target_device_id: str | None,
        plan_metadata: Mapping[str, Any],
        steps: Sequence[Mapping[str, Any]],
        search_deadline_at: datetime | None = None,
    ) -> dict[str, Any]:
        specs = [
            step
            if isinstance(step, PlannedStepSpec)
            else PlannedStepSpec(
                step_id=str(step["step_id"]),
                action_id=str(step["action_id"]),
                capability_id=str(step["capability_id"]),
                execution_target=str(step["execution_target"]),
                schema_version=str(step.get("schema_version") or "1.0"),
                canonical_args=dict(step.get("canonical_args") or {}),
                call_id=step.get("call_id"),
                fallback_allowed=bool(step.get("fallback_allowed", False)),
                exec_window_seconds=int(step.get("exec_window_seconds") or 20),
            )
            for step in steps
        ]
        return await self.tool_store.freeze_round_and_enqueue_calls(
            task_id=task_id,
            turn_id=turn_id,
            round_index=round_index,
            session_id=session_id,
            target_device_id=target_device_id,
            plan_metadata=plan_metadata,
            steps=specs,
            search_deadline_at=search_deadline_at,
        )

    async def create_single_call_with_outbox(
        self,
        *,
        call_id: str | None = None,
        task_id: str,
        turn_id: str,
        round_index: int,
        step_id: str,
        session_id: str,
        target_device_id: str,
        capability_id: str,
        schema_version: str = "1.0",
        args: Mapping[str, Any] | None = None,
        fallback_allowed: bool = False,
        exec_window_seconds: int = 20,
        search_deadline_at: datetime | None = None,
        dispatch_deadline_at: datetime | None = None,
    ) -> str:
        return await self.tool_store.create_single_call_with_outbox(
            call_id=call_id,
            task_id=task_id,
            turn_id=turn_id,
            round_index=round_index,
            step_id=step_id,
            session_id=session_id,
            target_device_id=target_device_id,
            capability_id=capability_id,
            schema_version=schema_version,
            args=args,
            fallback_allowed=fallback_allowed,
            exec_window_seconds=exec_window_seconds,
            search_deadline_at=search_deadline_at,
            dispatch_deadline_at=dispatch_deadline_at,
        )

    async def wait_for_call_terminal(
        self,
        call_id: str,
        *,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        return await self.waiter.wait_for_terminal(
            call_id,
            poll_interval_seconds=poll_interval_seconds,
            timeout_seconds=timeout_seconds,
        )

    async def get_call(self, call_id: str) -> dict[str, Any] | None:
        return await self.tool_store.get_call(call_id)

    async def process_pending_fallbacks_once(self) -> int:
        return await self.fallback_worker.process_pending_once()

    # ------------------------------------------------------------------
    # EdgeMcpRuntimePort methods — RAM-Only Ephemeral GPS Handoff
    # ------------------------------------------------------------------

    def stash_ephemeral_origin(
        self,
        task_id: str,
        turn_id: str,
        location: EphemeralLocationInput,
        *,
        holder_url: str,
        ttl_seconds: float = 180.0,
    ) -> EphemeralOriginMeta:
        return self.ephemeral_origin.stash(
            task_id,
            turn_id,
            location,
            holder_url=holder_url,
            ttl_seconds=ttl_seconds,
        )

    def get_ephemeral_origin_internal(
        self,
        task_id: str,
        turn_id: str,
        internal_signature: str,
    ) -> dict[str, Any] | None:
        return self.ephemeral_origin.get_internal(task_id, turn_id, internal_signature)

    def delete_ephemeral_origin_internal(
        self,
        task_id: str,
        turn_id: str,
        internal_signature: str,
    ) -> bool:
        return self.ephemeral_origin.delete_internal(task_id, turn_id, internal_signature)

    def sign_internal_origin_token(self, task_id: str, turn_id: str) -> str:
        return self.ephemeral_origin.sign_handoff_token(task_id, turn_id)

    async def fetch_ephemeral_origin(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
    ) -> dict[str, Any] | None:
        return await self.ephemeral_origin.fetch_for_worker(
            task_id=task_id,
            turn_id=turn_id,
            holder_url=holder_url,
        )

    async def release_ephemeral_origin(
        self,
        *,
        task_id: str,
        turn_id: str,
        holder_url: str,
    ) -> None:
        await self.ephemeral_origin.release_for_worker(
            task_id=task_id,
            turn_id=turn_id,
            holder_url=holder_url,
        )

    # ------------------------------------------------------------------
    # Background Outbox Relay + Fallback Worker + Sweeper + Cleanup
    # ------------------------------------------------------------------

    async def flush_outbox_once(self) -> int:
        if self._event_bus_getter is None and self._reliable_event_bus is None:
            return 0
        legacy_bus = await self._event_bus_getter() if self._event_bus_getter is not None else None
        reliable_bus = self._reliable_event_bus

        async def _publish(session_id: str, payload: dict[str, Any]) -> None:
            published_any = False
            last_err: Exception | None = None
            if legacy_bus is not None:
                try:
                    await legacy_bus.publish(
                        session_id,
                        SearchEvent(type=SearchEventType.CLIENT_TOOL_CALL, data=payload),
                    )
                    published_any = True
                except Exception as exc:
                    last_err = exc
            if reliable_bus is not None and callable(getattr(reliable_bus, "publish", None)):
                try:
                    call_id = str(payload.get("callId") or uuid4().hex[:12])
                    envelope = EventEnvelope(
                        event_id=f"ctc:{call_id}:{uuid4().hex[:8]}",
                        topic=session_id,
                        payload={"clientToolCall": dict(payload)},
                        published_at=datetime.now(UTC),
                    )
                    await reliable_bus.publish(envelope)
                    published_any = True
                except Exception as exc:
                    logger.warning(f"[EdgeMcpRuntime] reliable_bus publish failed for {session_id}: {exc}")
                    last_err = exc
            if not published_any and last_err is not None:
                raise last_err

        return await self.tool_store.relay_pending_outbox(_publish)

    def start_background_loops(self, *, interval_seconds: float = 1.0) -> None:
        if self._relay_task is not None and not self._relay_task.done():
            return
        self._stop_event.clear()

        async def _runner() -> None:
            tick = 0
            while not self._stop_event.is_set():
                try:
                    await self.flush_outbox_once()
                    await self.process_pending_fallbacks_once()
                    tick += 1
                    if tick % 2 == 0:
                        await self.tool_store.sweep_expired_calls()
                    if tick % 60 == 0:
                        with suppress(Exception):
                            await self.device_auth.cleanup_expired_challenges()
                        if self._expired_shared_cleanup_fn is not None:
                            with suppress(Exception):
                                await self._expired_shared_cleanup_fn()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug(f"[EdgeMcpRuntime] background tick warning: {exc}")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval_seconds)

        self._relay_task = asyncio.create_task(_runner(), name="edge-mcp-outbox-sweeper")

    async def stop_background_loops(self) -> None:
        self._stop_event.set()
        if self._relay_task is not None:
            self._relay_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._relay_task
            self._relay_task = None
        await self.waiter.close()
