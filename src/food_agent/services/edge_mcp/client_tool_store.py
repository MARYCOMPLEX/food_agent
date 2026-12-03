"""Authoritative PostgreSQL state machine for client_tool_calls, outbox, and round checkpoints.

Implements the frozen v2.3 contract verbatim:
- Every write path locks the row via `SELECT ... FOR UPDATE` FIRST, then reads PostgreSQL
  `clock_timestamp()` ONCE (`adjudicated_at`) to evaluate deadlines after lock acquisition.
- Fixed 5-step adjudication order:
    1. Auth & ownership (`target_device_id`, `session_id`) -> 403
    2. Already terminal -> zero mutation, return authoritative terminal state
    3. Global hard deadline (`adjudicated_at > search_deadline_at`) -> settle FAILED(SEARCH_DEADLINE_EXCEEDED)
    4. Duplicate / stale `client_state_seq` short-circuit BEFORE stage deadline checks
    5. Valid Table A transition & Table B stage deadline check
- Distinct ACK deadline by state: `PENDING_DISPATCH` -> `dispatch_deadline_at`; `DISPATCHED` -> `accept_deadline_at`.
- OutboxRelay never regresses or resets `accept_deadline_at` if early ACK already moved state to `ACCEPTED`.
- Single-start fallback (`fallback_started_at IS NULL`) and deterministic `fail_fallback` by `edge_eligible`.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from food_agent.contracts.edge_mcp import (
    ClientToolAckRequest,
    ClientToolAdjudicationResult,
    ClientToolResultRequest,
    ClientToolResultStatus,
    ClientToolState,
    ClientToolStateRequest,
    FALLBACK_ELIGIBLE_STATES,
    FallbackStatus,
    PendingClientToolCall,
    TERMINAL_CLIENT_TOOL_STATES,
    WinnerSource,
    contains_forbidden_credential_key,
)
from food_agent.services.edge_mcp.ephemeral_origin import strip_raw_gps_from_payload


class ClientToolAuthError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PlannedStepSpec:
    step_id: str
    action_id: str
    capability_id: str
    execution_target: str
    schema_version: str
    canonical_args: dict[str, Any]
    call_id: str | None = None
    fallback_allowed: bool = False
    exec_window_seconds: int = 20


@dataclass(frozen=True)
class FallbackStartOutcome:
    call_id: str
    started: bool
    already_started: bool
    authoritative_state: ClientToolState
    reason: str | None = None


def _to_state(value: str) -> ClientToolState:
    return ClientToolState(value)


def _to_winner(value: str | None) -> WinnerSource | None:
    return WinnerSource(value) if value else None


def _to_result_status(value: str | None) -> ClientToolResultStatus | None:
    return ClientToolResultStatus(value) if value else None


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _cap_deadline(candidate: datetime, hard: datetime) -> datetime:
    return candidate if candidate <= hard else hard


class ClientToolStore:
    """PostgreSQL authority store for M1 client tool calls, transactional outbox, and checkpoints."""

    def __init__(
        self,
        pool: Any,
        *,
        search_deadline_seconds: int = 180,
        dispatch_deadline_seconds: int = 15,
        accept_deadline_seconds: int = 10,
        queue_deadline_seconds: int = 35,
        default_exec_deadline_seconds: int = 20,
        user_challenge_deadline_seconds: int = 75,
        on_call_terminal: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._pool = pool
        self._search_deadline_seconds = int(search_deadline_seconds)
        self._dispatch_deadline_seconds = int(dispatch_deadline_seconds)
        self._accept_deadline_seconds = int(accept_deadline_seconds)
        self._queue_deadline_seconds = int(queue_deadline_seconds)
        self._default_exec_deadline_seconds = int(default_exec_deadline_seconds)
        self._user_challenge_deadline_seconds = int(user_challenge_deadline_seconds)
        self._on_call_terminal = on_call_terminal

    def set_on_call_terminal(
        self, callback: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        self._on_call_terminal = callback

    async def _fire_terminal_wakeup(self, call_id: str, state: ClientToolState) -> None:
        if state not in TERMINAL_CLIENT_TOOL_STATES or self._on_call_terminal is None:
            return
        try:
            await self._on_call_terminal(call_id, state.value)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Atomic Round Freeze + Call + Outbox Creation (Window A Safe)
    # ------------------------------------------------------------------

    async def freeze_round_and_enqueue_calls(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        session_id: str,
        target_device_id: str | None,
        plan_metadata: Mapping[str, Any],
        steps: Sequence[PlannedStepSpec],
        search_deadline_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically persist round checkpoint + edge calls (PENDING_DISPATCH) + client_tool_outbox.

        Idempotent on `(task_id, turn_id, round_index)`: if the round was already frozen before a
        Worker crash, returns the existing frozen checkpoint without creating duplicate calls.
        """
        sanitized_steps: list[dict[str, Any]] = []
        edge_specs: list[tuple[PlannedStepSpec, str, dict[str, Any]]] = []

        for step in steps:
            safe_args = strip_raw_gps_from_payload(step.canonical_args, replace_with_ref=True)
            call_id = step.call_id or (f"ctc_{uuid4().hex[:16]}" if step.execution_target == "client_edge" else None)
            sanitized_steps.append(
                {
                    "step_id": step.step_id,
                    "action_id": step.action_id,
                    "capability_id": step.capability_id,
                    "execution_target": step.execution_target,
                    "schema_version": step.schema_version,
                    "canonical_args": safe_args,
                    "call_id": call_id,
                    "fallback_allowed": bool(step.fallback_allowed),
                    "exec_window_seconds": int(step.exec_window_seconds),
                }
            )
            if step.execution_target == "client_edge":
                if not target_device_id:
                    raise ValueError("target_device_id is required for client_edge steps")
                assert call_id is not None
                edge_specs.append((step, call_id, safe_args))

        plan_payload = {
            "metadata": strip_raw_gps_from_payload(dict(plan_metadata), replace_with_ref=True),
            "steps": sanitized_steps,
        }

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchrow(
                    """
                    SELECT task_id, turn_id, round_index, session_id, status, plan_json, critique_json
                    FROM research_round_checkpoints
                    WHERE task_id = $1 AND turn_id = $2 AND round_index = $3
                    FOR UPDATE
                    """,
                    task_id,
                    turn_id,
                    round_index,
                )
                if existing is not None:
                    return {
                        "created": False,
                        "status": existing["status"],
                        "plan_json": _as_dict(existing["plan_json"]),
                        "critique_json": _as_dict(existing["critique_json"]) if existing["critique_json"] else None,
                    }

                now_ts = await conn.fetchval("SELECT clock_timestamp()")
                hard_deadline = search_deadline_at or (now_ts + timedelta(seconds=self._search_deadline_seconds))
                dispatch_deadline = _cap_deadline(
                    now_ts + timedelta(seconds=self._dispatch_deadline_seconds),
                    hard_deadline,
                )

                await conn.execute(
                    """
                    INSERT INTO research_round_checkpoints (
                        task_id, turn_id, round_index, session_id, status, plan_json,
                        created_at, updated_at
                    )
                    VALUES ($1, $2, $3, $4, 'DISPATCHED', $5::jsonb, $6, $6)
                    """,
                    task_id,
                    turn_id,
                    round_index,
                    session_id,
                    json.dumps(plan_payload, ensure_ascii=False),
                    now_ts,
                )

                for step, call_id, safe_args in edge_specs:
                    exec_win = max(5, int(step.exec_window_seconds or self._default_exec_deadline_seconds))
                    await conn.execute(
                        """
                        INSERT INTO client_tool_calls (
                            call_id, idempotency_key, task_id, turn_id, round_index, step_id,
                            session_id, target_device_id, capability_id, schema_version, args_json,
                            state, client_state_seq, fallback_allowed, edge_eligible,
                            exec_window_seconds,
                            search_deadline_at, dispatch_deadline_at, created_at, updated_at
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8, $9, $10, $11::jsonb,
                            'PENDING_DISPATCH', 0, $12, TRUE,
                            $13,
                            $14, $15, $16, $16
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        call_id,
                        step.step_id,
                        task_id,
                        turn_id,
                        round_index,
                        step.step_id,
                        session_id,
                        target_device_id,
                        step.capability_id,
                        step.schema_version,
                        json.dumps(safe_args, ensure_ascii=False),
                        bool(step.fallback_allowed),
                        exec_win,
                        hard_deadline,
                        dispatch_deadline,
                        now_ts,
                    )

                    outbox_payload = {
                        "callId": call_id,
                        "stepId": step.step_id,
                        "sessionId": session_id,
                        "targetDeviceId": target_device_id,
                        "capabilityId": step.capability_id,
                        "schemaVersion": step.schema_version,
                        "args": safe_args,
                        "searchDeadlineAt": hard_deadline.isoformat(),
                    }
                    await conn.execute(
                        """
                        INSERT INTO client_tool_outbox (
                            outbox_id, call_id, session_id, target_device_id,
                            event_type, payload, idempotency_key, available_at, created_at
                        )
                        VALUES ($1, $2, $3, $4, 'client_tool_call', $5::jsonb, $6, $7, $7)
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        f"cto_{uuid4().hex[:16]}",
                        call_id,
                        session_id,
                        target_device_id,
                        json.dumps(outbox_payload, ensure_ascii=False),
                        f"dispatch:{step.step_id}",
                        now_ts,
                    )

        return {
            "created": True,
            "status": "DISPATCHED",
            "plan_json": plan_payload,
            "critique_json": None,
        }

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
        exec_window_seconds: int | None = None,
        search_deadline_at: datetime | None = None,
        dispatch_deadline_at: datetime | None = None,
    ) -> str:
        """Convenience transactional insert for tests and direct single-call dispatch."""
        cid = call_id or f"ctc_{uuid4().hex[:16]}"
        safe_args = strip_raw_gps_from_payload(dict(args or {}), replace_with_ref=True)
        exec_win = max(5, int(exec_window_seconds or self._default_exec_deadline_seconds))
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                now_ts = await conn.fetchval("SELECT clock_timestamp()")
                hard = search_deadline_at or (now_ts + timedelta(seconds=self._search_deadline_seconds))
                disp = dispatch_deadline_at or _cap_deadline(
                    now_ts + timedelta(seconds=self._dispatch_deadline_seconds), hard
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO client_tool_calls (
                        call_id, idempotency_key, task_id, turn_id, round_index, step_id,
                        session_id, target_device_id, capability_id, schema_version, args_json,
                        state, client_state_seq, fallback_allowed, edge_eligible,
                        exec_window_seconds,
                        search_deadline_at, dispatch_deadline_at, created_at, updated_at
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6,
                        $7, $8, $9, $10, $11::jsonb,
                        'PENDING_DISPATCH', 0, $12, TRUE,
                        $13,
                        $14, $15, $16, $16
                    )
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING call_id
                    """,
                    cid,
                    step_id,
                    task_id,
                    turn_id,
                    round_index,
                    step_id,
                    session_id,
                    target_device_id,
                    capability_id,
                    schema_version,
                    json.dumps(safe_args, ensure_ascii=False),
                    bool(fallback_allowed),
                    exec_win,
                    hard,
                    disp,
                    now_ts,
                )
                if row is None:
                    existing_cid = await conn.fetchval(
                        "SELECT call_id FROM client_tool_calls WHERE idempotency_key = $1",
                        step_id,
                    )
                    return str(existing_cid)
                outbox_payload = {
                    "callId": cid,
                    "stepId": step_id,
                    "sessionId": session_id,
                    "targetDeviceId": target_device_id,
                    "capabilityId": capability_id,
                    "schemaVersion": schema_version,
                    "args": safe_args,
                    "searchDeadlineAt": hard.isoformat(),
                }
                await conn.execute(
                    """
                    INSERT INTO client_tool_outbox (
                        outbox_id, call_id, session_id, target_device_id,
                        event_type, payload, idempotency_key, available_at, created_at
                    )
                    VALUES ($1, $2, $3, $4, 'client_tool_call', $5::jsonb, $6, $7, $7)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """,
                    f"cto_{uuid4().hex[:16]}",
                    cid,
                    session_id,
                    target_device_id,
                    json.dumps(outbox_payload, ensure_ascii=False),
                    f"dispatch:{step_id}",
                    now_ts,
                )
        return cid

    # ------------------------------------------------------------------
    # ClientToolOutboxRelay (Two-Phase Lease Claim -> Publish Outside Lock -> Finalize TX)
    # ------------------------------------------------------------------

    async def relay_pending_outbox(
        self,
        publish_fn: Callable[[str, dict[str, Any]], Awaitable[Any]],
        *,
        limit: int = 50,
        relay_id: str | None = None,
        lease_seconds: int = 15,
    ) -> int:
        """Deliver unpublished client_tool_outbox rows to SSE without holding DB locks across I/O.

        Two-phase protocol (P1 #11 + v2.3 Rule 1):
        - Phase 1 (short TX): claim claimable outbox rows via `FOR UPDATE SKIP LOCKED` and write
          `(claimed_by, lease_until)` so concurrent relays never duplicate work, then COMMIT.
        - Phase 2 (no DB lock): check call eligibility and publish to SSE bus(es) outside any TX.
        - Phase 3 (short TX per row): transition `PENDING_DISPATCH -> DISPATCHED` and start the 10s
          `accept_deadline_at`; if phone already ACKed via `/pending`, close outbox row ONLY and
          NEVER reset call state or `accept_deadline_at`.
        """
        owner_id = relay_id or f"relay_{uuid4().hex[:8]}"
        lease_sec = max(5, int(lease_seconds))

        # Phase 1: short lease-claim transaction
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                claimed_rows = await conn.fetch(
                    """
                    WITH candidates AS (
                        SELECT outbox_id
                        FROM client_tool_outbox
                        WHERE dispatched_at IS NULL
                          AND available_at <= clock_timestamp()
                          AND (lease_until IS NULL OR lease_until <= clock_timestamp())
                        ORDER BY available_at ASC, outbox_id ASC
                        LIMIT $1
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE client_tool_outbox AS o
                    SET claimed_by = $2,
                        lease_until = clock_timestamp() + ($3 * INTERVAL '1 second')
                    FROM candidates
                    WHERE o.outbox_id = candidates.outbox_id
                    RETURNING o.outbox_id, o.call_id, o.session_id, o.target_device_id, o.payload, o.attempts
                    """,
                    int(limit),
                    owner_id,
                    lease_sec,
                )

        if not claimed_rows:
            return 0

        delivered = 0
        terminal_wakeups: list[tuple[str, ClientToolState]] = []

        for ob in claimed_rows:
            outbox_id = ob["outbox_id"]
            call_id = ob["call_id"]
            session_id = ob["session_id"]
            payload = _as_dict(ob["payload"])

            # Quick lock-free pre-check so already-ACKed or expired calls skip unnecessary publishes
            async with self._pool.acquire() as conn:
                snap = await conn.fetchrow(
                    """
                    SELECT state, search_deadline_at, clock_timestamp() AS now_ts
                    FROM client_tool_calls
                    WHERE call_id = $1
                    """,
                    call_id,
                )

            should_publish = (
                snap is not None
                and _to_state(snap["state"]) == ClientToolState.PENDING_DISPATCH
                and snap["now_ts"] <= snap["search_deadline_at"]
            )
            publish_error: str | None = None
            published_ok = False
            if should_publish:
                try:
                    await publish_fn(session_id, payload)
                    published_ok = True
                except Exception as exc:
                    publish_error = str(exc)[:500]

            # Phase 3: short finalize transaction per row
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    call_row = await conn.fetchrow(
                        """
                        SELECT call_id, state, search_deadline_at
                        FROM client_tool_calls
                        WHERE call_id = $1
                        FOR UPDATE
                        """,
                        call_id,
                    )
                    adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")

                    if call_row is None:
                        await conn.execute(
                            """
                            UPDATE client_tool_outbox
                            SET dispatched_at = $1, claimed_by = NULL, lease_until = NULL
                            WHERE outbox_id = $2
                            """,
                            adjudicated_at,
                            outbox_id,
                        )
                        continue

                    cur_state = _to_state(call_row["state"])
                    # Already moved past PENDING_DISPATCH (e.g., early /pending ACK or terminal):
                    # close outbox row ONLY, NEVER reset state or accept_deadline_at!
                    if cur_state != ClientToolState.PENDING_DISPATCH:
                        await conn.execute(
                            """
                            UPDATE client_tool_outbox
                            SET dispatched_at = $1, claimed_by = NULL, lease_until = NULL
                            WHERE outbox_id = $2
                            """,
                            adjudicated_at,
                            outbox_id,
                        )
                        continue

                    if adjudicated_at > call_row["search_deadline_at"]:
                        settled = await self._settle_hard_deadline_locked(conn, call_id, adjudicated_at)
                        terminal_wakeups.append((call_id, settled.authoritativeState))
                        await conn.execute(
                            """
                            UPDATE client_tool_outbox
                            SET dispatched_at = $1, claimed_by = NULL, lease_until = NULL
                            WHERE outbox_id = $2
                            """,
                            adjudicated_at,
                            outbox_id,
                        )
                        continue

                    if publish_error is not None:
                        await conn.execute(
                            """
                            UPDATE client_tool_outbox
                            SET attempts = attempts + 1,
                                last_error = $1,
                                available_at = $2 + INTERVAL '1 second',
                                claimed_by = NULL,
                                lease_until = NULL
                            WHERE outbox_id = $3
                            """,
                            publish_error,
                            adjudicated_at,
                            outbox_id,
                        )
                        continue

                    if not published_ok:
                        # Rare race: pre-check saw non-PENDING_DISPATCH? Release lease to retry immediately.
                        await conn.execute(
                            """
                            UPDATE client_tool_outbox
                            SET claimed_by = NULL, lease_until = NULL
                            WHERE outbox_id = $1
                            """,
                            outbox_id,
                        )
                        continue

                    accept_dl = _cap_deadline(
                        adjudicated_at + timedelta(seconds=self._accept_deadline_seconds),
                        call_row["search_deadline_at"],
                    )
                    await conn.execute(
                        """
                        UPDATE client_tool_calls
                        SET state = 'DISPATCHED',
                            dispatched_at = COALESCE(dispatched_at, $1),
                            accept_deadline_at = COALESCE(accept_deadline_at, $2),
                            updated_at = $1
                        WHERE call_id = $3
                          AND state = 'PENDING_DISPATCH'
                        """,
                        adjudicated_at,
                        accept_dl,
                        call_id,
                    )
                    await conn.execute(
                        """
                        UPDATE client_tool_outbox
                        SET dispatched_at = $1,
                            attempts = attempts + 1,
                            claimed_by = NULL,
                            lease_until = NULL
                        WHERE outbox_id = $2
                        """,
                        adjudicated_at,
                        outbox_id,
                    )
                    delivered += 1

        for cid, st in terminal_wakeups:
            await self._fire_terminal_wakeup(cid, st)
        return delivered

    # ------------------------------------------------------------------
    # Internal locked helpers (called strictly while holding FOR UPDATE)
    # ------------------------------------------------------------------

    async def _settle_hard_deadline_locked(
        self, conn: Any, call_id: str, adjudicated_at: datetime
    ) -> ClientToolAdjudicationResult:
        row = await conn.fetchrow(
            """
            UPDATE client_tool_calls
            SET state = 'FAILED',
                winner_source = 'deadline_enforcer',
                result_status = 'timeout',
                error_code = 'SEARCH_DEADLINE_EXCEEDED',
                edge_eligible = FALSE,
                completed_at = $1,
                updated_at = $1
            WHERE call_id = $2
              AND state NOT IN ('COMPLETED', 'FALLBACK_COMPLETED', 'FAILED', 'CANCELLED')
            RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
            """,
            adjudicated_at,
            call_id,
        )
        if row is None:
            cur = await conn.fetchrow("SELECT * FROM client_tool_calls WHERE call_id = $1", call_id)
            return self._adjudication_from_row(cur, accepted=False, transitioned=False)
        return self._adjudication_from_row(
            row, accepted=False, transitioned=True, reason="SEARCH_DEADLINE_EXCEEDED"
        )

    async def _settle_failed_locked(
        self,
        conn: Any,
        call_id: str,
        adjudicated_at: datetime,
        *,
        winner: WinnerSource,
        result_status: ClientToolResultStatus,
        error_code: str,
    ) -> ClientToolAdjudicationResult:
        row = await conn.fetchrow(
            """
            UPDATE client_tool_calls
            SET state = 'FAILED',
                winner_source = $1,
                result_status = $2,
                error_code = $3,
                edge_eligible = FALSE,
                completed_at = $4,
                updated_at = $4
            WHERE call_id = $5
              AND state NOT IN ('COMPLETED', 'FALLBACK_COMPLETED', 'FAILED', 'CANCELLED')
            RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
            """,
            winner.value,
            result_status.value,
            error_code,
            adjudicated_at,
            call_id,
        )
        return self._adjudication_from_row(
            row, accepted=False, transitioned=True, reason=error_code
        )

    async def _try_start_fallback_locked(
        self,
        conn: Any,
        row: Mapping[str, Any],
        adjudicated_at: datetime,
        reason: str,
    ) -> bool:
        """Single-start fallback guard: transitions fallback_started_at NULL -> adjudicated_at ONCE."""
        cur_state = _to_state(row["state"])
        if not row["fallback_allowed"]:
            return False
        if cur_state not in FALLBACK_ELIGIBLE_STATES:
            return False
        if row["fallback_started_at"] is not None:
            return False
        if adjudicated_at > row["search_deadline_at"]:
            return False

        updated = await conn.fetchrow(
            """
            UPDATE client_tool_calls
            SET fallback_started_at = $1,
                fallback_status = 'IN_PROGRESS',
                fallback_trigger_reason = $2,
                updated_at = $1
            WHERE call_id = $3
              AND fallback_allowed = TRUE
              AND fallback_started_at IS NULL
              AND state IN ('PENDING_DISPATCH', 'DISPATCHED', 'ACCEPTED', 'RUNNING')
            RETURNING call_id
            """,
            adjudicated_at,
            reason,
            row["call_id"],
        )
        if updated is None:
            return False

        # Atomically enqueue durable fallback execution job in the SAME transaction (P0 #2)!
        raw_args = row.get("args_json")
        args_json_str = (
            raw_args
            if isinstance(raw_args, str)
            else json.dumps(_as_dict(raw_args), ensure_ascii=False)
        )
        await conn.execute(
            """
            INSERT INTO client_tool_fallback_outbox (
                fallback_outbox_id, call_id, task_id, turn_id, session_id,
                capability_id, schema_version, args_json, trigger_reason,
                status, available_at, created_at, updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8::jsonb, $9,
                'PENDING', $10, $10, $10
            )
            ON CONFLICT (call_id) DO NOTHING
            """,
            f"ctfb_{uuid4().hex[:16]}",
            row["call_id"],
            row["task_id"],
            row["turn_id"],
            row["session_id"],
            row["capability_id"],
            row["schema_version"],
            args_json_str,
            reason,
            adjudicated_at,
        )
        return True

    def _adjudication_from_row(
        self,
        row: Mapping[str, Any],
        *,
        accepted: bool,
        transitioned: bool,
        fallback_started: bool = False,
        reason: str | None = None,
    ) -> ClientToolAdjudicationResult:
        return ClientToolAdjudicationResult(
            callId=row["call_id"],
            accepted=accepted,
            transitioned=transitioned,
            authoritativeState=_to_state(row["state"]),
            authoritativeSeq=int(row["client_state_seq"]),
            winner=_to_winner(row.get("winner_source")),
            resultStatus=_to_result_status(row.get("result_status")),
            errorCode=row.get("error_code"),
            fallbackStarted=fallback_started,
            reason=reason,
        )

    async def _lock_and_check_common(
        self,
        conn: Any,
        *,
        call_id: str,
        session_id: str,
        verified_device_id: str,
    ) -> tuple[Mapping[str, Any], datetime, ClientToolAdjudicationResult | None]:
        """Execute steps 1, 2, 3 of the fixed 5-step adjudication order."""
        row = await conn.fetchrow(
            "SELECT * FROM client_tool_calls WHERE call_id = $1 FOR UPDATE",
            call_id,
        )
        if row is None:
            raise ClientToolAuthError(404, "CALL_NOT_FOUND", "Client tool call not found")

        # Step 1: Auth & ownership
        if row["target_device_id"] != verified_device_id or row["session_id"] != session_id:
            raise ClientToolAuthError(
                403,
                "DEVICE_CALL_FORBIDDEN",
                "Authenticated device does not own this client tool call or session",
            )

        # Read wall-clock time strictly AFTER acquiring the FOR UPDATE row lock
        adjudicated_at: datetime = await conn.fetchval("SELECT clock_timestamp()")

        # Step 2: Already terminal -> zero mutation
        cur_state = _to_state(row["state"])
        if cur_state in TERMINAL_CLIENT_TOOL_STATES:
            return (
                row,
                adjudicated_at,
                self._adjudication_from_row(
                    row, accepted=False, transitioned=False, reason="ALREADY_TERMINAL"
                ),
            )

        # Step 3: Global hard deadline
        if adjudicated_at > row["search_deadline_at"]:
            settled = await self._settle_hard_deadline_locked(conn, call_id, adjudicated_at)
            return row, adjudicated_at, settled

        return row, adjudicated_at, None

    # ------------------------------------------------------------------
    # Write Path 1: POST /client-tools/{callId}/ack
    # ------------------------------------------------------------------

    async def ack_call(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolAckRequest,
    ) -> ClientToolAdjudicationResult:
        res = await self._ack_call_tx(call_id, verified_device_id, req)
        if res.transitioned and res.authoritativeState in TERMINAL_CLIENT_TOOL_STATES:
            await self._fire_terminal_wakeup(call_id, res.authoritativeState)
        return res

    async def _ack_call_tx(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolAckRequest,
    ) -> ClientToolAdjudicationResult:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row, adjudicated_at, early = await self._lock_and_check_common(
                    conn,
                    call_id=call_id,
                    session_id=req.sessionId,
                    verified_device_id=verified_device_id,
                )
                if early is not None:
                    return early

                cur_state = _to_state(row["state"])
                cur_seq = int(row["client_state_seq"])

                # Step 4: Duplicate / stale sequence short-circuit BEFORE stage deadline checks!
                # If already ACCEPTED/RUNNING/AWAITING_USER or stale seq -> return authoritative state,
                # NEVER re-evaluating the 10s accept window on a running call!
                if (
                    cur_state
                    in {
                        ClientToolState.ACCEPTED,
                        ClientToolState.RUNNING,
                        ClientToolState.AWAITING_USER,
                    }
                    or req.clientStateSeq <= cur_seq
                ):
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="DUPLICATE_OR_STALE_ACK",
                    )

                # Step 5: Valid predecessor + distinct deadline field per v2.3 Rule 1!
                if cur_state == ClientToolState.PENDING_DISPATCH:
                    if adjudicated_at > row["dispatch_deadline_at"]:
                        if row["fallback_allowed"]:
                            fb_started = await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "DISPATCH_DEADLINE_EXCEEDED"
                            )
                            # Per Table B: when fallback_allowed=TRUE on PENDING_DISPATCH, phone may still compete!
                            # Proceed to accept while fallback is running.
                            queue_dl = _cap_deadline(
                                adjudicated_at + timedelta(seconds=self._queue_deadline_seconds),
                                row["search_deadline_at"],
                            )
                            updated = await conn.fetchrow(
                                """
                                UPDATE client_tool_calls
                                SET state = 'ACCEPTED',
                                    client_state_seq = $1,
                                    accepted_at = $2,
                                    queue_deadline_at = $3,
                                    updated_at = $2
                                WHERE call_id = $4
                                RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                                """,
                                req.clientStateSeq,
                                adjudicated_at,
                                queue_dl,
                                call_id,
                            )
                            return self._adjudication_from_row(
                                updated,
                                accepted=True,
                                transitioned=True,
                                fallback_started=fb_started,
                            )
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.ERROR,
                            error_code="DISPATCH_DELIVERY_FAILED",
                        )

                elif cur_state == ClientToolState.DISPATCHED:
                    accept_dl = row["accept_deadline_at"]
                    if accept_dl is not None and adjudicated_at > accept_dl:
                        # Table B: DISPATCHED accept window is STRICT HARD REJECT -> edge_eligible = FALSE!
                        await conn.execute(
                            "UPDATE client_tool_calls SET edge_eligible = FALSE, updated_at = $1 WHERE call_id = $2",
                            adjudicated_at,
                            call_id,
                        )
                        if row["fallback_allowed"]:
                            if row["fallback_status"] == FallbackStatus.FAILED.value:
                                return await self._settle_failed_locked(
                                    conn,
                                    call_id,
                                    adjudicated_at,
                                    winner=WinnerSource.CLOUD_FALLBACK,
                                    result_status=ClientToolResultStatus.ERROR,
                                    error_code=row["fallback_error_code"] or "CLOUD_FALLBACK_FAILED",
                                )
                            fb_started = await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "ACCEPT_DEADLINE_EXCEEDED"
                            )
                            refreshed = await conn.fetchrow(
                                "SELECT * FROM client_tool_calls WHERE call_id = $1",
                                call_id,
                            )
                            return self._adjudication_from_row(
                                refreshed,
                                accepted=False,
                                transitioned=False,
                                fallback_started=fb_started,
                                reason="ACCEPT_DEADLINE_EXCEEDED",
                            )
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="CLIENT_UNREACHABLE",
                        )

                # Normal acceptance transition: PENDING_DISPATCH / DISPATCHED -> ACCEPTED
                queue_dl = _cap_deadline(
                    adjudicated_at + timedelta(seconds=self._queue_deadline_seconds),
                    row["search_deadline_at"],
                )
                updated = await conn.fetchrow(
                    """
                    UPDATE client_tool_calls
                    SET state = 'ACCEPTED',
                        client_state_seq = $1,
                        accepted_at = $2,
                        queue_deadline_at = $3,
                        updated_at = $2
                    WHERE call_id = $4
                    RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                    """,
                    req.clientStateSeq,
                    adjudicated_at,
                    queue_dl,
                    call_id,
                )
                # Close any pending outbox row so relay won't pointlessly re-publish
                await conn.execute(
                    """
                    UPDATE client_tool_outbox
                    SET dispatched_at = COALESCE(dispatched_at, $1)
                    WHERE call_id = $2
                    """,
                    adjudicated_at,
                    call_id,
                )
                return self._adjudication_from_row(updated, accepted=True, transitioned=True)

    # ------------------------------------------------------------------
    # Write Path 2: POST /client-tools/{callId}/state
    # ------------------------------------------------------------------

    async def update_call_state(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolStateRequest,
        *,
        exec_window_seconds: int | None = None,
    ) -> ClientToolAdjudicationResult:
        res = await self._update_call_state_tx(
            call_id,
            verified_device_id,
            req,
            exec_window_seconds=exec_window_seconds,
        )
        if res.transitioned and res.authoritativeState in TERMINAL_CLIENT_TOOL_STATES:
            await self._fire_terminal_wakeup(call_id, res.authoritativeState)
        return res

    async def _update_call_state_tx(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolStateRequest,
        *,
        exec_window_seconds: int | None = None,
    ) -> ClientToolAdjudicationResult:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row, adjudicated_at, early = await self._lock_and_check_common(
                    conn,
                    call_id=call_id,
                    session_id=req.sessionId,
                    verified_device_id=verified_device_id,
                )
                if early is not None:
                    return early

                cur_state = _to_state(row["state"])
                cur_seq = int(row["client_state_seq"])
                target = req.state

                # Step 4: Stale sequence / duplicate short-circuit BEFORE stage-deadline checks!
                is_same_state_heartbeat = (
                    target == ClientToolState.RUNNING
                    and cur_state == ClientToolState.RUNNING
                    and req.heartbeat
                    and req.clientStateSeq == cur_seq
                )
                if not is_same_state_heartbeat and req.clientStateSeq <= cur_seq:
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="STALE_STATE_SEQ",
                    )

                if not row["edge_eligible"]:
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="EDGE_NO_LONGER_ELIGIBLE",
                    )

                # Step 5: Stage deadline & allowed predecessor checks
                if is_same_state_heartbeat:
                    exec_dl = row["exec_deadline_at"]
                    if exec_dl is not None and adjudicated_at > exec_dl:
                        if row["fallback_allowed"]:
                            fb_started = await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "EXEC_DEADLINE_EXCEEDED"
                            )
                            return self._adjudication_from_row(
                                row,
                                accepted=True,
                                transitioned=False,
                                fallback_started=fb_started,
                            )
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="EXECUTION_TIMEOUT",
                        )
                    await conn.execute(
                        "UPDATE client_tool_calls SET last_heartbeat_at = $1, updated_at = $1 WHERE call_id = $2",
                        adjudicated_at,
                        call_id,
                    )
                    return self._adjudication_from_row(row, accepted=True, transitioned=False)

                if target == ClientToolState.RUNNING:
                    if cur_state not in {ClientToolState.ACCEPTED, ClientToolState.AWAITING_USER}:
                        return self._adjudication_from_row(
                            row, accepted=False, transitioned=False, reason="DISALLOWED_PREDECESSOR"
                        )
                    fb_started = False
                    if cur_state == ClientToolState.ACCEPTED:
                        q_dl = row["queue_deadline_at"]
                        if q_dl is not None and adjudicated_at > q_dl:
                            if row["fallback_allowed"]:
                                fb_started = await self._try_start_fallback_locked(
                                    conn, row, adjudicated_at, "QUEUE_DEADLINE_EXCEEDED"
                                )
                            else:
                                return await self._settle_failed_locked(
                                    conn,
                                    call_id,
                                    adjudicated_at,
                                    winner=WinnerSource.DEADLINE_ENFORCER,
                                    result_status=ClientToolResultStatus.TIMEOUT,
                                    error_code="QUEUE_TIMEOUT",
                                )
                    elif cur_state == ClientToolState.AWAITING_USER:
                        uc_dl = row["user_challenge_deadline_at"]
                        if uc_dl is not None and adjudicated_at > uc_dl:
                            return await self._settle_failed_locked(
                                conn,
                                call_id,
                                adjudicated_at,
                                winner=WinnerSource.DEADLINE_ENFORCER,
                                result_status=ClientToolResultStatus.TIMEOUT,
                                error_code="USER_CHALLENGE_TIMEOUT",
                            )

                    row_exec_win = row.get("exec_window_seconds") if hasattr(row, "get") else None
                    exec_sec = int(
                        exec_window_seconds
                        or row_exec_win
                        or self._default_exec_deadline_seconds
                    )
                    exec_dl = _cap_deadline(
                        adjudicated_at + timedelta(seconds=exec_sec),
                        row["search_deadline_at"],
                    )
                    updated = await conn.fetchrow(
                        """
                        UPDATE client_tool_calls
                        SET state = 'RUNNING',
                            client_state_seq = $1,
                            started_at = COALESCE(started_at, $2),
                            exec_deadline_at = $3,
                            last_heartbeat_at = $2,
                            updated_at = $2
                        WHERE call_id = $4
                        RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                        """,
                        req.clientStateSeq,
                        adjudicated_at,
                        exec_dl,
                        call_id,
                    )
                    return self._adjudication_from_row(
                        updated, accepted=True, transitioned=True, fallback_started=fb_started
                    )

                # target == ClientToolState.AWAITING_USER
                if cur_state not in {ClientToolState.ACCEPTED, ClientToolState.RUNNING}:
                    return self._adjudication_from_row(
                        row, accepted=False, transitioned=False, reason="DISALLOWED_PREDECESSOR"
                    )
                if cur_state == ClientToolState.ACCEPTED:
                    q_dl = row["queue_deadline_at"]
                    if q_dl is not None and adjudicated_at > q_dl and not row["fallback_allowed"]:
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="QUEUE_TIMEOUT",
                        )
                elif cur_state == ClientToolState.RUNNING:
                    exec_dl = row["exec_deadline_at"]
                    if exec_dl is not None and adjudicated_at > exec_dl and not row["fallback_allowed"]:
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="EXECUTION_TIMEOUT",
                        )

                uc_dl = _cap_deadline(
                    adjudicated_at + timedelta(seconds=self._user_challenge_deadline_seconds),
                    row["search_deadline_at"],
                )
                updated = await conn.fetchrow(
                    """
                    UPDATE client_tool_calls
                    SET state = 'AWAITING_USER',
                        client_state_seq = $1,
                        user_challenge_deadline_at = $2,
                        updated_at = $3
                    WHERE call_id = $4
                    RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                    """,
                    req.clientStateSeq,
                    uc_dl,
                    adjudicated_at,
                    call_id,
                )
                return self._adjudication_from_row(updated, accepted=True, transitioned=True)

    # ------------------------------------------------------------------
    # Write Path 3: POST /client-tools/{callId}/result (winner hardcoded 'client_edge')
    # ------------------------------------------------------------------

    async def submit_client_result(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolResultRequest,
    ) -> ClientToolAdjudicationResult:
        res = await self._submit_client_result_tx(call_id, verified_device_id, req)
        if res.transitioned and res.authoritativeState in TERMINAL_CLIENT_TOOL_STATES:
            await self._fire_terminal_wakeup(call_id, res.authoritativeState)
        return res

    async def _submit_client_result_tx(
        self,
        call_id: str,
        verified_device_id: str,
        req: ClientToolResultRequest,
    ) -> ClientToolAdjudicationResult:
        leaked = contains_forbidden_credential_key(req.payload)
        if leaked is not None:
            raise ClientToolAuthError(
                400,
                "FORBIDDEN_CREDENTIAL_IN_PAYLOAD",
                f"Edge payload rejected: forbidden credential key '{leaked}' detected",
            )
        safe_payload = strip_raw_gps_from_payload(req.payload, replace_with_ref=False)

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row, adjudicated_at, early = await self._lock_and_check_common(
                    conn,
                    call_id=call_id,
                    session_id=req.sessionId,
                    verified_device_id=verified_device_id,
                )
                if early is not None:
                    return early

                cur_state = _to_state(row["state"])
                # Table A: Client /result allowed strictly from ACCEPTED, RUNNING, AWAITING_USER
                if cur_state not in {
                    ClientToolState.ACCEPTED,
                    ClientToolState.RUNNING,
                    ClientToolState.AWAITING_USER,
                }:
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="DISALLOWED_PREDECESSOR_MUST_ACK_FIRST",
                    )

                if not row["edge_eligible"]:
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="EDGE_NO_LONGER_ELIGIBLE",
                    )

                # Explicit User Cancel -> CANCELLED (NEVER falls back to cloud!)
                if req.resultStatus == ClientToolResultStatus.CANCELLED:
                    updated = await conn.fetchrow(
                        """
                        UPDATE client_tool_calls
                        SET state = 'CANCELLED',
                            winner_source = 'client_edge',
                            result_status = 'cancelled',
                            error_code = $1,
                            edge_eligible = FALSE,
                            completed_at = $2,
                            updated_at = $2
                        WHERE call_id = $3
                        RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                        """,
                        req.errorCode or "USER_CANCELLED",
                        adjudicated_at,
                        call_id,
                    )
                    return self._adjudication_from_row(updated, accepted=True, transitioned=True)

                # Permission denied / unavailable -> FAILED (NEVER falls back to cloud!)
                if req.resultStatus == ClientToolResultStatus.UNAVAILABLE:
                    updated = await conn.fetchrow(
                        """
                        UPDATE client_tool_calls
                        SET state = 'FAILED',
                            winner_source = 'client_edge',
                            result_status = 'unavailable',
                            error_code = $1,
                            result_json = $2::jsonb,
                            edge_eligible = FALSE,
                            completed_at = $3,
                            updated_at = $3
                        WHERE call_id = $4
                        RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                        """,
                        req.errorCode or "PERMISSION_DENIED",
                        json.dumps(safe_payload, ensure_ascii=False),
                        adjudicated_at,
                        call_id,
                    )
                    return self._adjudication_from_row(updated, accepted=True, transitioned=True)

                # Client-reported execution error -> if fallback_allowed=TRUE, disable edge & trigger single-start fallback!
                if req.resultStatus in {ClientToolResultStatus.ERROR, ClientToolResultStatus.TIMEOUT}:
                    if row["fallback_allowed"] and cur_state != ClientToolState.AWAITING_USER:
                        await conn.execute(
                            "UPDATE client_tool_calls SET edge_eligible = FALSE, updated_at = $1 WHERE call_id = $2",
                            adjudicated_at,
                            call_id,
                        )
                        if row["fallback_status"] == FallbackStatus.FAILED.value:
                            return await self._settle_failed_locked(
                                conn,
                                call_id,
                                adjudicated_at,
                                winner=WinnerSource.CLOUD_FALLBACK,
                                result_status=ClientToolResultStatus.ERROR,
                                error_code=row["fallback_error_code"] or (req.errorCode or "BOTH_EDGE_AND_FALLBACK_FAILED"),
                            )
                        fb_started = await self._try_start_fallback_locked(
                            conn,
                            row,
                            adjudicated_at,
                            req.errorCode or "CLIENT_EDGE_ERROR",
                        )
                        refreshed = await conn.fetchrow(
                            "SELECT * FROM client_tool_calls WHERE call_id = $1",
                            call_id,
                        )
                        return self._adjudication_from_row(
                            refreshed,
                            accepted=True,
                            transitioned=False,
                            fallback_started=fb_started,
                            reason="DELEGATED_TO_CLOUD_FALLBACK",
                        )

                    updated = await conn.fetchrow(
                        """
                        UPDATE client_tool_calls
                        SET state = 'FAILED',
                            winner_source = 'client_edge',
                            result_status = $1,
                            error_code = $2,
                            result_json = $3::jsonb,
                            edge_eligible = FALSE,
                            completed_at = $4,
                            updated_at = $4
                        WHERE call_id = $5
                        RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                        """,
                        req.resultStatus.value,
                        req.errorCode or "CLIENT_EDGE_ERROR",
                        json.dumps(safe_payload, ensure_ascii=False),
                        adjudicated_at,
                        call_id,
                    )
                    return self._adjudication_from_row(updated, accepted=True, transitioned=True)

                # Success submission (`ok_with_data` | `ok_empty`): check Table B stage deadlines!
                if cur_state == ClientToolState.ACCEPTED:
                    q_dl = row["queue_deadline_at"]
                    if q_dl is not None and adjudicated_at > q_dl and not row["fallback_allowed"]:
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="QUEUE_TIMEOUT",
                        )
                elif cur_state == ClientToolState.RUNNING:
                    exec_dl = row["exec_deadline_at"]
                    if exec_dl is not None and adjudicated_at > exec_dl and not row["fallback_allowed"]:
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="EXECUTION_TIMEOUT",
                        )
                elif cur_state == ClientToolState.AWAITING_USER:
                    uc_dl = row["user_challenge_deadline_at"]
                    if uc_dl is not None and adjudicated_at > uc_dl:
                        return await self._settle_failed_locked(
                            conn,
                            call_id,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="USER_CHALLENGE_TIMEOUT",
                        )

                updated = await conn.fetchrow(
                    """
                    UPDATE client_tool_calls
                    SET state = 'COMPLETED',
                        winner_source = 'client_edge',
                        result_status = $1,
                        error_code = NULL,
                        result_json = $2::jsonb,
                        completed_at = $3,
                        updated_at = $3
                    WHERE call_id = $4
                    RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                    """,
                    req.resultStatus.value,
                    json.dumps(safe_payload, ensure_ascii=False),
                    adjudicated_at,
                    call_id,
                )
                return self._adjudication_from_row(updated, accepted=True, transitioned=True)

    # ------------------------------------------------------------------
    # Cloud Fallback Lifecycle (Single-Start + Strict Exclude AWAITING_USER + Fail Rule)
    # ------------------------------------------------------------------

    async def start_fallback(self, call_id: str, reason: str) -> FallbackStartOutcome:
        """Atomically register cloud fallback ONCE (`fallback_started_at IS NULL`)."""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM client_tool_calls WHERE call_id = $1 FOR UPDATE",
                    call_id,
                )
                if row is None:
                    raise ClientToolAuthError(404, "CALL_NOT_FOUND", "Client tool call not found")
                adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")
                cur_state = _to_state(row["state"])
                if cur_state in TERMINAL_CLIENT_TOOL_STATES:
                    return FallbackStartOutcome(
                        call_id=call_id,
                        started=False,
                        already_started=row["fallback_started_at"] is not None,
                        authoritative_state=cur_state,
                        reason="ALREADY_TERMINAL",
                    )
                if adjudicated_at > row["search_deadline_at"]:
                    await self._settle_hard_deadline_locked(conn, call_id, adjudicated_at)
                    return FallbackStartOutcome(
                        call_id=call_id,
                        started=False,
                        already_started=False,
                        authoritative_state=ClientToolState.FAILED,
                        reason="SEARCH_DEADLINE_EXCEEDED",
                    )
                if not row["fallback_allowed"] or cur_state not in FALLBACK_ELIGIBLE_STATES:
                    return FallbackStartOutcome(
                        call_id=call_id,
                        started=False,
                        already_started=row["fallback_started_at"] is not None,
                        authoritative_state=cur_state,
                        reason="FALLBACK_NOT_ALLOWED_IN_STATE",
                    )
                if row["fallback_started_at"] is not None:
                    return FallbackStartOutcome(
                        call_id=call_id,
                        started=False,
                        already_started=True,
                        authoritative_state=cur_state,
                        reason="FALLBACK_ALREADY_STARTED",
                    )
                started = await self._try_start_fallback_locked(conn, row, adjudicated_at, reason)
                return FallbackStartOutcome(
                    call_id=call_id,
                    started=started,
                    already_started=not started,
                    authoritative_state=cur_state,
                    reason=reason if started else "FALLBACK_NOT_STARTED",
                )

    async def commit_fallback(
        self,
        call_id: str,
        *,
        result_status: ClientToolResultStatus,
        payload: Mapping[str, Any],
    ) -> ClientToolAdjudicationResult:
        res = await self._commit_fallback_tx(
            call_id, result_status=result_status, payload=payload
        )
        if res.transitioned and res.authoritativeState in TERMINAL_CLIENT_TOOL_STATES:
            await self._fire_terminal_wakeup(call_id, res.authoritativeState)
        return res

    async def _commit_fallback_tx(
        self,
        call_id: str,
        *,
        result_status: ClientToolResultStatus,
        payload: Mapping[str, Any],
    ) -> ClientToolAdjudicationResult:
        """Commit cloud fallback winner (`FALLBACK_COMPLETED`), requiring fallback_started_at IS NOT NULL."""
        safe_payload = strip_raw_gps_from_payload(dict(payload), replace_with_ref=False)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM client_tool_calls WHERE call_id = $1 FOR UPDATE",
                    call_id,
                )
                if row is None:
                    raise ClientToolAuthError(404, "CALL_NOT_FOUND", "Client tool call not found")
                adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")
                cur_state = _to_state(row["state"])
                if cur_state in TERMINAL_CLIENT_TOOL_STATES:
                    return self._adjudication_from_row(
                        row, accepted=False, transitioned=False, reason="ALREADY_TERMINAL"
                    )
                if adjudicated_at > row["search_deadline_at"]:
                    return await self._settle_hard_deadline_locked(conn, call_id, adjudicated_at)
                if (
                    not row["fallback_allowed"]
                    or row["fallback_started_at"] is None
                    or row["fallback_status"] != FallbackStatus.IN_PROGRESS.value
                    or cur_state not in FALLBACK_ELIGIBLE_STATES
                ):
                    return self._adjudication_from_row(
                        row,
                        accepted=False,
                        transitioned=False,
                        reason="FALLBACK_PRECONDITION_UNMET",
                    )
                updated = await conn.fetchrow(
                    """
                    UPDATE client_tool_calls
                    SET state = 'FALLBACK_COMPLETED',
                        winner_source = 'cloud_fallback',
                        fallback_status = 'COMPLETED',
                        result_status = $1,
                        result_json = $2::jsonb,
                        completed_at = $3,
                        updated_at = $3
                    WHERE call_id = $4
                    RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                    """,
                    result_status.value,
                    json.dumps(safe_payload, ensure_ascii=False),
                    adjudicated_at,
                    call_id,
                )
                return self._adjudication_from_row(updated, accepted=True, transitioned=True)

    async def fail_fallback(self, call_id: str, *, error_code: str) -> ClientToolAdjudicationResult:
        res = await self._fail_fallback_tx(call_id, error_code=error_code)
        if res.transitioned and res.authoritativeState in TERMINAL_CLIENT_TOOL_STATES:
            await self._fire_terminal_wakeup(call_id, res.authoritativeState)
        return res

    async def _fail_fallback_tx(self, call_id: str, *, error_code: str) -> ClientToolAdjudicationResult:
        """Record cloud fallback failure per v2.3 Rule 3:

        - If `edge_eligible == FALSE`: immediately settle `FAILED` (don't wait 180s!).
        - If `edge_eligible == TRUE`: mark `fallback_status = 'FAILED'` and keep edge competition window open!
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM client_tool_calls WHERE call_id = $1 FOR UPDATE",
                    call_id,
                )
                if row is None:
                    raise ClientToolAuthError(404, "CALL_NOT_FOUND", "Client tool call not found")
                adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")
                cur_state = _to_state(row["state"])
                if cur_state in TERMINAL_CLIENT_TOOL_STATES:
                    return self._adjudication_from_row(
                        row, accepted=False, transitioned=False, reason="ALREADY_TERMINAL"
                    )
                if adjudicated_at > row["search_deadline_at"]:
                    return await self._settle_hard_deadline_locked(conn, call_id, adjudicated_at)
                if row["fallback_started_at"] is None or row["fallback_status"] != FallbackStatus.IN_PROGRESS.value:
                    return self._adjudication_from_row(
                        row, accepted=False, transitioned=False, reason="FALLBACK_NOT_IN_PROGRESS"
                    )

                if not row["edge_eligible"]:
                    updated = await conn.fetchrow(
                        """
                        UPDATE client_tool_calls
                        SET state = 'FAILED',
                            winner_source = 'cloud_fallback',
                            fallback_status = 'FAILED',
                            fallback_error_code = $1,
                            result_status = 'error',
                            error_code = $1,
                            completed_at = $2,
                            updated_at = $2
                        WHERE call_id = $3
                        RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                        """,
                        error_code,
                        adjudicated_at,
                        call_id,
                    )
                    return self._adjudication_from_row(
                        updated, accepted=True, transitioned=True, reason="FALLBACK_FAILED_NO_EDGE_PATH"
                    )

                # Edge is still competing -> record fallback failure without closing edge's window!
                updated = await conn.fetchrow(
                    """
                    UPDATE client_tool_calls
                    SET fallback_status = 'FAILED',
                        fallback_error_code = $1,
                        updated_at = $2
                    WHERE call_id = $3
                    RETURNING call_id, state, client_state_seq, winner_source, result_status, error_code
                    """,
                    error_code,
                    adjudicated_at,
                    call_id,
                )
                return self._adjudication_from_row(
                    updated,
                    accepted=True,
                    transitioned=False,
                    reason="FALLBACK_FAILED_EDGE_WINDOW_PRESERVED",
                )

    # ------------------------------------------------------------------
    # Deterministic Sweeper (Aligned 100% with Table B)
    # ------------------------------------------------------------------

    async def sweep_expired_calls(self, *, limit: int = 100) -> dict[str, list[str]]:
        """Sweep expired active calls deterministically; returns call_ids settled or newly flagged for fallback."""
        settled_failed: list[str] = []
        started_fallbacks: list[str] = []

        async with self._pool.acquire() as conn:
            candidate_ids = await conn.fetch(
                """
                SELECT call_id
                FROM client_tool_calls
                WHERE state NOT IN ('COMPLETED', 'FALLBACK_COMPLETED', 'FAILED', 'CANCELLED')
                ORDER BY search_deadline_at ASC
                LIMIT $1
                """,
                int(limit),
            )
            for item in candidate_ids:
                cid = item["call_id"]
                async with conn.transaction():
                    row = await conn.fetchrow(
                        "SELECT * FROM client_tool_calls WHERE call_id = $1 FOR UPDATE SKIP LOCKED",
                        cid,
                    )
                    if row is None:
                        continue
                    cur_state = _to_state(row["state"])
                    if cur_state in TERMINAL_CLIENT_TOOL_STATES:
                        continue
                    adjudicated_at = await conn.fetchval("SELECT clock_timestamp()")

                    # Hard deadline first
                    if adjudicated_at > row["search_deadline_at"]:
                        await self._settle_hard_deadline_locked(conn, cid, adjudicated_at)
                        settled_failed.append(cid)
                        continue

                    # Stage deadlines per Table B
                    if cur_state == ClientToolState.PENDING_DISPATCH and adjudicated_at > row["dispatch_deadline_at"]:
                        if row["fallback_allowed"]:
                            if await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "DISPATCH_DEADLINE_EXCEEDED"
                            ):
                                started_fallbacks.append(cid)
                        else:
                            await self._settle_failed_locked(
                                conn,
                                cid,
                                adjudicated_at,
                                winner=WinnerSource.DEADLINE_ENFORCER,
                                result_status=ClientToolResultStatus.ERROR,
                                error_code="DISPATCH_DELIVERY_FAILED",
                            )
                            settled_failed.append(cid)

                    elif (
                        cur_state == ClientToolState.DISPATCHED
                        and row["accept_deadline_at"] is not None
                        and adjudicated_at > row["accept_deadline_at"]
                    ):
                        await conn.execute(
                            "UPDATE client_tool_calls SET edge_eligible = FALSE, updated_at = $1 WHERE call_id = $2",
                            adjudicated_at,
                            cid,
                        )
                        if row["fallback_allowed"]:
                            if row["fallback_status"] == FallbackStatus.FAILED.value:
                                await self._settle_failed_locked(
                                    conn,
                                    cid,
                                    adjudicated_at,
                                    winner=WinnerSource.CLOUD_FALLBACK,
                                    result_status=ClientToolResultStatus.ERROR,
                                    error_code=row["fallback_error_code"] or "CLOUD_FALLBACK_FAILED",
                                )
                                settled_failed.append(cid)
                            elif await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "ACCEPT_DEADLINE_EXCEEDED"
                            ):
                                started_fallbacks.append(cid)
                        else:
                            await self._settle_failed_locked(
                                conn,
                                cid,
                                adjudicated_at,
                                winner=WinnerSource.DEADLINE_ENFORCER,
                                result_status=ClientToolResultStatus.TIMEOUT,
                                error_code="CLIENT_UNREACHABLE",
                            )
                            settled_failed.append(cid)

                    elif (
                        cur_state == ClientToolState.ACCEPTED
                        and row["queue_deadline_at"] is not None
                        and adjudicated_at > row["queue_deadline_at"]
                    ):
                        if row["fallback_allowed"]:
                            if await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "QUEUE_DEADLINE_EXCEEDED"
                            ):
                                started_fallbacks.append(cid)
                        else:
                            await self._settle_failed_locked(
                                conn,
                                cid,
                                adjudicated_at,
                                winner=WinnerSource.DEADLINE_ENFORCER,
                                result_status=ClientToolResultStatus.TIMEOUT,
                                error_code="QUEUE_TIMEOUT",
                            )
                            settled_failed.append(cid)

                    elif (
                        cur_state == ClientToolState.RUNNING
                        and row["exec_deadline_at"] is not None
                        and adjudicated_at > row["exec_deadline_at"]
                    ):
                        if row["fallback_allowed"]:
                            if await self._try_start_fallback_locked(
                                conn, row, adjudicated_at, "EXEC_DEADLINE_EXCEEDED"
                            ):
                                started_fallbacks.append(cid)
                        else:
                            await self._settle_failed_locked(
                                conn,
                                cid,
                                adjudicated_at,
                                winner=WinnerSource.DEADLINE_ENFORCER,
                                result_status=ClientToolResultStatus.TIMEOUT,
                                error_code="EXECUTION_TIMEOUT",
                            )
                            settled_failed.append(cid)

                    elif (
                        cur_state == ClientToolState.AWAITING_USER
                        and row["user_challenge_deadline_at"] is not None
                        and adjudicated_at > row["user_challenge_deadline_at"]
                    ):
                        await self._settle_failed_locked(
                            conn,
                            cid,
                            adjudicated_at,
                            winner=WinnerSource.DEADLINE_ENFORCER,
                            result_status=ClientToolResultStatus.TIMEOUT,
                            error_code="USER_CHALLENGE_TIMEOUT",
                        )
                        settled_failed.append(cid)

        for cid in settled_failed:
            await self._fire_terminal_wakeup(cid, ClientToolState.FAILED)
        return {"settled_failed": settled_failed, "started_fallbacks": started_fallbacks}

    # ------------------------------------------------------------------
    # Durable Fallback Outbox Claim / Complete (P0 #2)
    # ------------------------------------------------------------------

    async def claim_pending_fallbacks(
        self,
        *,
        worker_id: str,
        limit: int = 10,
        lease_seconds: int = 45,
    ) -> list[dict[str, Any]]:
        """Claim pending or expired-lease fallback jobs without holding DB locks across cloud MCP I/O."""
        lease_sec = max(10, int(lease_seconds))
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # First retire any outbox rows whose underlying call is already terminal or not IN_PROGRESS
                await conn.execute(
                    """
                    UPDATE client_tool_fallback_outbox AS f
                    SET status = 'SKIPPED',
                        claimed_by = NULL,
                        lease_until = NULL,
                        completed_at = clock_timestamp(),
                        updated_at = clock_timestamp()
                    FROM client_tool_calls AS c
                    WHERE f.call_id = c.call_id
                      AND f.status IN ('PENDING', 'CLAIMED')
                      AND (
                          c.state IN ('COMPLETED', 'FALLBACK_COMPLETED', 'FAILED', 'CANCELLED')
                          OR c.fallback_status IS DISTINCT FROM 'IN_PROGRESS'
                      )
                    """
                )
                rows = await conn.fetch(
                    """
                    WITH candidates AS (
                        SELECT f.fallback_outbox_id
                        FROM client_tool_fallback_outbox AS f
                        JOIN client_tool_calls AS c ON c.call_id = f.call_id
                        WHERE f.status IN ('PENDING', 'CLAIMED')
                          AND f.available_at <= clock_timestamp()
                          AND (f.lease_until IS NULL OR f.lease_until <= clock_timestamp())
                          AND c.state IN ('PENDING_DISPATCH', 'DISPATCHED', 'ACCEPTED', 'RUNNING')
                          AND c.fallback_status = 'IN_PROGRESS'
                        ORDER BY f.available_at ASC, f.fallback_outbox_id ASC
                        LIMIT $1
                        FOR UPDATE OF f SKIP LOCKED
                    )
                    UPDATE client_tool_fallback_outbox AS f
                    SET status = 'CLAIMED',
                        claimed_by = $2,
                        lease_until = clock_timestamp() + ($3 * INTERVAL '1 second'),
                        attempts = f.attempts + 1,
                        updated_at = clock_timestamp()
                    FROM candidates
                    WHERE f.fallback_outbox_id = candidates.fallback_outbox_id
                    RETURNING f.fallback_outbox_id, f.call_id, f.task_id, f.turn_id, f.session_id,
                              f.capability_id, f.schema_version, f.args_json, f.trigger_reason, f.attempts
                    """,
                    int(limit),
                    worker_id,
                    lease_sec,
                )
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["args_json"] = _as_dict(item.get("args_json"))
            results.append(item)
        return results

    async def complete_fallback_outbox(
        self,
        fallback_outbox_id: str,
        *,
        status: str,
        last_error: str | None = None,
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE client_tool_fallback_outbox
                SET status = $1,
                    claimed_by = NULL,
                    lease_until = NULL,
                    last_error = $2,
                    completed_at = clock_timestamp(),
                    updated_at = clock_timestamp()
                WHERE fallback_outbox_id = $3
                """,
                status,
                last_error,
                fallback_outbox_id,
            )

    # ------------------------------------------------------------------
    # Queries & Round Checkpoint Helpers
    # ------------------------------------------------------------------

    async def list_pending_calls(
        self,
        session_id: str,
        verified_device_id: str,
    ) -> list[PendingClientToolCall]:
        """Return active edge-eligible calls strictly owned by `(session_id, verified_device_id)`."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT call_id, step_id, session_id, capability_id, schema_version, args_json,
                       state, client_state_seq, search_deadline_at, accept_deadline_at,
                       queue_deadline_at, exec_deadline_at, user_challenge_deadline_at
                FROM client_tool_calls
                WHERE session_id = $1
                  AND target_device_id = $2
                  AND edge_eligible = TRUE
                  AND state IN ('PENDING_DISPATCH', 'DISPATCHED', 'ACCEPTED', 'RUNNING', 'AWAITING_USER')
                  AND clock_timestamp() <= search_deadline_at
                ORDER BY created_at ASC
                """,
                session_id,
                verified_device_id,
            )
        return [
            PendingClientToolCall(
                callId=r["call_id"],
                stepId=r["step_id"],
                sessionId=r["session_id"],
                capabilityId=r["capability_id"],
                schemaVersion=r["schema_version"],
                args=_as_dict(r["args_json"]),
                state=_to_state(r["state"]),
                clientStateSeq=int(r["client_state_seq"]),
                searchDeadlineAt=r["search_deadline_at"],
                acceptDeadlineAt=r["accept_deadline_at"],
                queueDeadlineAt=r["queue_deadline_at"],
                execDeadlineAt=r["exec_deadline_at"],
                userChallengeDeadlineAt=r["user_challenge_deadline_at"],
            )
            for r in rows
        ]

    async def get_call(self, call_id: str) -> dict[str, Any] | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM client_tool_calls WHERE call_id = $1", call_id)
            if row is None:
                return None
            out = dict(row)
            out["args_json"] = _as_dict(out.get("args_json"))
            out["result_json"] = _as_dict(out.get("result_json")) if out.get("result_json") else None
            return out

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
    ) -> bool:
        """Atomically persist one step's sanitized observation (`ON CONFLICT DO NOTHING`)."""
        safe_obs = strip_raw_gps_from_payload(dict(observation), replace_with_ref=False)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO research_step_observations (
                    task_id, turn_id, round_index, step_id,
                    execution_target, call_id, result_status, observation_json, completed_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, clock_timestamp())
                ON CONFLICT (task_id, turn_id, round_index, step_id) DO NOTHING
                RETURNING step_id
                """,
                task_id,
                turn_id,
                round_index,
                step_id,
                execution_target,
                call_id,
                result_status,
                json.dumps(safe_obs, ensure_ascii=False),
            )
            return row is not None

    async def get_round_checkpoint(
        self, task_id: str, turn_id: str, round_index: int
    ) -> dict[str, Any] | None:
        async with self._pool.acquire() as conn:
            r = await conn.fetchrow(
                """
                SELECT task_id, turn_id, round_index, session_id, status, plan_json, critique_json
                FROM research_round_checkpoints
                WHERE task_id = $1 AND turn_id = $2 AND round_index = $3
                """,
                task_id,
                turn_id,
                int(round_index),
            )
        if r is None:
            return None
        return {
            "task_id": r["task_id"],
            "turn_id": r["turn_id"],
            "round_index": int(r["round_index"]),
            "session_id": r["session_id"],
            "status": r["status"],
            "plan_json": _as_dict(r["plan_json"]),
            "critique_json": _as_dict(r["critique_json"]) if r["critique_json"] else None,
        }

    async def list_round_checkpoints(self, task_id: str, turn_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT task_id, turn_id, round_index, session_id, status, plan_json, critique_json
                FROM research_round_checkpoints
                WHERE task_id = $1 AND turn_id = $2
                ORDER BY round_index ASC
                """,
                task_id,
                turn_id,
            )
        return [
            {
                "task_id": r["task_id"],
                "turn_id": r["turn_id"],
                "round_index": int(r["round_index"]),
                "session_id": r["session_id"],
                "status": r["status"],
                "plan_json": _as_dict(r["plan_json"]),
                "critique_json": _as_dict(r["critique_json"]) if r["critique_json"] else None,
            }
            for r in rows
        ]

    async def list_step_observations(
        self, task_id: str, turn_id: str, round_index: int
    ) -> dict[str, dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT step_id, execution_target, call_id, result_status, observation_json, completed_at
                FROM research_step_observations
                WHERE task_id = $1 AND turn_id = $2 AND round_index = $3
                ORDER BY step_id ASC
                """,
                task_id,
                turn_id,
                round_index,
            )
        return {
            r["step_id"]: {
                "step_id": r["step_id"],
                "execution_target": r["execution_target"],
                "call_id": r["call_id"],
                "result_status": r["result_status"],
                "observation": _as_dict(r["observation_json"]),
                "completed_at": r["completed_at"],
            }
            for r in rows
        }

    async def mark_round_completed(
        self,
        *,
        task_id: str,
        turn_id: str,
        round_index: int,
        critique: Mapping[str, Any],
    ) -> None:
        safe_critique = strip_raw_gps_from_payload(dict(critique), replace_with_ref=False)
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE research_round_checkpoints
                SET status = 'ROUND_COMPLETED',
                    critique_json = $1::jsonb,
                    updated_at = clock_timestamp()
                WHERE task_id = $2 AND turn_id = $3 AND round_index = $4
                """,
                json.dumps(safe_critique, ensure_ascii=False),
                task_id,
                turn_id,
                round_index,
            )
