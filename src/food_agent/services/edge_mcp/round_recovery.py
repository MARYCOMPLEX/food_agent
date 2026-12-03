"""Deterministic round checkpointing & Worker-restart recovery coordinator (v2.3 §2.3.3).

Guarantees:
- Before dispatching any round, freezes Planner output + stable `step_id`s + `call_id`s in PG.
- On Worker restart, replays completed rounds from checkpoints and resumes the incomplete round
  WITHOUT calling Planner again.
- Merges parallel step observations strictly deduplicated by `step_id` (counting each step ONCE).
- Resumes in-progress edge calls or in-progress cloud fallbacks by original `call_id`.
- Explicitly degrades unfinished `$ephemeral:request_gps_origin` steps if RAM origin was lost on crash.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from food_agent.contracts.edge_mcp import (
    ClientToolResultStatus,
    ClientToolState,
    EPHEMERAL_GPS_ORIGIN_REF,
    FallbackStatus,
    TERMINAL_CLIENT_TOOL_STATES,
)
from food_agent.services.edge_mcp.client_tool_store import ClientToolStore, PlannedStepSpec


def _contains_ephemeral_origin_ref(obj: Any) -> bool:
    if isinstance(obj, str):
        return obj == EPHEMERAL_GPS_ORIGIN_REF
    if isinstance(obj, Mapping):
        return any(_contains_ephemeral_origin_ref(v) for v in obj.values())
    if isinstance(obj, list | tuple):
        return any(_contains_ephemeral_origin_ref(v) for v in obj)
    return False


@dataclass(frozen=True)
class RecoveredRoundResult:
    round_index: int
    planner_invoked: bool
    observations: tuple[dict[str, Any], ...]
    critique: dict[str, Any]


class RoundRecoveryCoordinator:
    """Executes or resumes one planning round with zero duplicate Planner or step re-execution."""

    def __init__(self, store: ClientToolStore) -> None:
        self._store = store

    async def execute_or_resume_round(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        session_id: str,
        target_device_id: str | None,
        planner_fn: Callable[[], Awaitable[tuple[Mapping[str, Any], Sequence[PlannedStepSpec]]]],
        cloud_executor_fn: Callable[[dict[str, Any], dict[str, Any] | None], Awaitable[dict[str, Any]]],
        wait_edge_call_fn: Callable[[str], Awaitable[dict[str, Any]]],
        critic_fn: Callable[[list[dict[str, Any]]], Awaitable[Mapping[str, Any]]],
        ephemeral_origin_getter: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        fallback_executor_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        on_after_step_recorded: Callable[[str], Awaitable[None]] | None = None,
    ) -> RecoveredRoundResult:
        existing_rounds = await self._store.list_round_checkpoints(task_id, turn_id)
        existing = next((r for r in existing_rounds if r["round_index"] == round_index), None)

        planner_invoked = False
        if existing is not None:
            if existing["status"] == "ROUND_COMPLETED":
                obs_map = await self._store.list_step_observations(task_id, turn_id, round_index)
                ordered_obs = tuple(obs_map[k] for k in sorted(obs_map.keys()))
                return RecoveredRoundResult(
                    round_index=round_index,
                    planner_invoked=False,
                    observations=ordered_obs,
                    critique=existing["critique_json"] or {},
                )
            frozen_plan = existing["plan_json"]
        else:
            # First execution of this round: call Planner ONCE and freeze immediately!
            planner_invoked = True
            plan_meta, planned_steps = await planner_fn()
            frozen = await self._store.freeze_round_and_enqueue_calls(
                task_id=task_id,
                turn_id=turn_id,
                round_index=round_index,
                session_id=session_id,
                target_device_id=target_device_id,
                plan_metadata=plan_meta,
                steps=planned_steps,
            )
            frozen_plan = frozen["plan_json"]

        frozen_steps: list[dict[str, Any]] = list(frozen_plan.get("steps") or [])
        existing_obs = await self._store.list_step_observations(task_id, turn_id, round_index)

        async def _resolve_one_step(step: dict[str, Any]) -> dict[str, Any]:
            step_id = str(step["step_id"])
            if step_id in existing_obs:
                return existing_obs[step_id]

            exec_target = str(step["execution_target"])
            call_id = step.get("call_id")

            # Check ephemeral GPS requirement before running an incomplete cloud/edge step
            needs_gps = _contains_ephemeral_origin_ref(step.get("canonical_args") or {})
            live_origin: dict[str, Any] | None = None
            if needs_gps:
                if ephemeral_origin_getter is not None:
                    live_origin = await ephemeral_origin_getter()
                if live_origin is None and exec_target != "client_edge":
                    degraded = {
                        "status": ClientToolResultStatus.UNAVAILABLE.value,
                        "error_code": "EPHEMERAL_ORIGIN_EXPIRED",
                        "message": "RAM GPS origin lost after restart; re-authorize GPS or enter landmark manually",
                    }
                    await self._store.record_step_observation(
                        task_id=task_id,
                        turn_id=turn_id,
                        round_index=round_index,
                        step_id=step_id,
                        execution_target=exec_target,
                        call_id=call_id,
                        result_status=ClientToolResultStatus.UNAVAILABLE.value,
                        observation=degraded,
                    )
                    if on_after_step_recorded is not None:
                        await on_after_step_recorded(step_id)
                    return {
                        "step_id": step_id,
                        "execution_target": exec_target,
                        "call_id": call_id,
                        "result_status": ClientToolResultStatus.UNAVAILABLE.value,
                        "observation": degraded,
                    }

            if exec_target == "client_edge" and call_id:
                call_row = await self._store.get_call(call_id)
                if call_row is not None:
                    cur_state = ClientToolState(call_row["state"])
                    # If Worker crashed while cloud fallback was IN_PROGRESS, resume it by original call_id!
                    if (
                        cur_state not in TERMINAL_CLIENT_TOOL_STATES
                        and call_row.get("fallback_status") == FallbackStatus.IN_PROGRESS.value
                        and fallback_executor_fn is not None
                    ):
                        try:
                            fb_payload = await fallback_executor_fn(step)
                            await self._store.commit_fallback(
                                call_id,
                                result_status=ClientToolResultStatus.OK_WITH_DATA
                                if fb_payload
                                else ClientToolResultStatus.OK_EMPTY,
                                payload=fb_payload,
                            )
                        except Exception as exc:
                            await self._store.fail_fallback(call_id, error_code=type(exc).__name__)
                        call_row = await self._store.get_call(call_id)

                    if call_row is not None and ClientToolState(call_row["state"]) not in TERMINAL_CLIENT_TOOL_STATES:
                        call_row = await wait_edge_call_fn(call_id)

                result_status = str(
                    (call_row or {}).get("result_status") or ClientToolResultStatus.ERROR.value
                )
                obs_payload = {
                    "state": (call_row or {}).get("state"),
                    "winner_source": (call_row or {}).get("winner_source"),
                    "result_status": result_status,
                    "error_code": (call_row or {}).get("error_code"),
                    "data": (call_row or {}).get("result_json") or {},
                }
                await self._store.record_step_observation(
                    task_id=task_id,
                    turn_id=turn_id,
                    round_index=round_index,
                    step_id=step_id,
                    execution_target=exec_target,
                    call_id=call_id,
                    result_status=result_status,
                    observation=obs_payload,
                )
                if on_after_step_recorded is not None:
                    await on_after_step_recorded(step_id)
                return {
                    "step_id": step_id,
                    "execution_target": exec_target,
                    "call_id": call_id,
                    "result_status": result_status,
                    "observation": obs_payload,
                }

            # Cloud MCP step
            cloud_out = await cloud_executor_fn(step, live_origin)
            status_val = str(
                cloud_out.get("result_status")
                or (
                    ClientToolResultStatus.OK_WITH_DATA.value
                    if cloud_out
                    else ClientToolResultStatus.OK_EMPTY.value
                )
            )
            await self._store.record_step_observation(
                task_id=task_id,
                turn_id=turn_id,
                round_index=round_index,
                step_id=step_id,
                execution_target=exec_target,
                call_id=call_id,
                result_status=status_val,
                observation=cloud_out,
            )
            if on_after_step_recorded is not None:
                await on_after_step_recorded(step_id)
            return {
                "step_id": step_id,
                "execution_target": exec_target,
                "call_id": call_id,
                "result_status": status_val,
                "observation": cloud_out,
            }

        # Run all unfinished steps in parallel; if one raises (e.g. simulated Worker crash),
        # already-completed steps remain durably committed in research_step_observations!
        await asyncio.gather(*(_resolve_one_step(step) for step in frozen_steps))

        final_obs_map = await self._store.list_step_observations(task_id, turn_id, round_index)
        ordered_obs = [final_obs_map[k] for k in sorted(final_obs_map.keys())]
        critique = dict(await critic_fn(ordered_obs))
        await self._store.mark_round_completed(
            task_id=task_id,
            turn_id=turn_id,
            round_index=round_index,
            critique=critique,
        )
        return RecoveredRoundResult(
            round_index=round_index,
            planner_invoked=planner_invoked,
            observations=tuple(ordered_obs),
            critique=critique,
        )
