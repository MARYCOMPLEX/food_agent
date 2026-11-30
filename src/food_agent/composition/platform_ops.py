"""Composition-layer operations adapter for the platform & observability control plane."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
import json
import re
import time
from typing import Any

from food_agent.composition.account_services import AccountServiceRegistry
from food_agent.contracts import register_platform_ops_port
from food_agent.services.llm_service import LLMService
from food_agent.services.llm_storage import LLMConfigStorage
from food_agent.services.mcp_service_storage import MCPServiceStorage
from food_agent.services.user_storage import get_user_storage_service

_FAMILY_REFRESH_BUMPS: dict[str, int] = {}


def _parse_json_obj(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            res = json.loads(val)
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}
    return {}


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            res = json.loads(val)
            return res if isinstance(res, list) else []
        except Exception:
            return []
    return []


def _format_bundle_version(major: int, minor: int) -> str:
    return f"bundle_v{max(1, major)}.{max(0, minor)}"


class ComposedPlatformOpsAdapter:
    """Implements PlatformOpsPort in the composition layer."""

    async def ensure_mcp_storage(self, app_state: Any) -> Any:
        storage = getattr(app_state, "mcp_storage", None)
        if storage is None:
            storage = MCPServiceStorage()
            await storage.initialize()
            if app_state is not None:
                app_state.mcp_storage = storage
        return storage

    def create_mcp_storage_uninitialized(self) -> Any:
        return MCPServiceStorage()

    async def probe_with_ephemeral_registry(self, config: Any) -> dict[str, Any]:
        temp_registry = AccountServiceRegistry(())
        return await temp_registry.probe_candidate(config)

    async def test_mcp_tool_ephemeral(
        self,
        config: Any,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        temp_registry = AccountServiceRegistry(())
        return await temp_registry.test_service_mcp_tool(
            config.service_id,
            config,
            tool_name,
            arguments,
        )

    async def list_chat_models(self) -> list[dict[str, Any]]:
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        models = await storage.list_models(user_selectable_only=True, mask_key=True)
        if not models:
            models = await storage.list_models(user_selectable_only=False, mask_key=True)
        return [
            {
                "value": m["model_name"],
                "label": m["display_name"],
                "is_default": bool(m["is_default"]),
                "provider": m.get("provider", "OpenAI"),
                "model_id": m["model_id"],
            }
            for m in models
        ]

    async def list_ops_llm_models(self) -> list[dict[str, Any]]:
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        return await storage.list_models(user_selectable_only=False, mask_key=True)

    async def save_ops_llm_model(self, record: dict[str, Any]) -> dict[str, Any]:
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        return await storage.save_model(record)

    async def delete_ops_llm_model(self, model_id: str) -> bool:
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        return await storage.delete_model(model_id)

    async def set_default_ops_llm_model(self, model_id: str) -> dict[str, Any] | None:
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        return await storage.set_default_model(model_id)

    async def test_ops_llm_model(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        api_key = str(payload.get("api_key") or "").strip() or None
        model_id = str(payload.get("model_id") or "").strip() or None
        storage = LLMConfigStorage.get_instance()
        await storage.initialize()
        if (not api_key or "••••" in api_key or "****" in api_key) and model_id:
            existing = await storage.get_model(model_id, mask_key=False)
            if existing:
                api_key = existing.get("api_key")
        elif api_key and ("••••" in api_key or "****" in api_key):
            api_key = None
        return await LLMService.test_connectivity(
            model_name=str(payload["model_name"]),
            base_url=str(payload["base_url"]),
            api_key=api_key,
            reasoning_effort=str(payload["reasoning_effort"]) if payload.get("reasoning_effort") else None,
        )

    async def list_observability_tasks(
        self,
        *,
        task_type: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        storage = await get_user_storage_service()
        if not storage.is_initialized or storage.pool is None:
            return []

        norm_filter = status.strip().lower() if isinstance(status, str) and status.strip() else None
        if norm_filter == "succeeded":
            norm_filter = "completed"

        async with storage.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    rt.task_id,
                    rt.status AS task_status,
                    rt.turn_id AS task_turn_id,
                    rt.task_payload,
                    rt.request_payload,
                    rt.created_at,
                    rt.updated_at,
                    rtr.payload AS result_payload,
                    rtr.committed_at AS result_committed_at,
                    tpp.payload AS proj_payload,
                    tpp.updated_at AS proj_updated_at
                FROM reliable_tasks rt
                LEFT JOIN reliable_task_results rtr ON rtr.task_id = rt.task_id
                LEFT JOIN task_progress_projection tpp ON tpp.task_id = rt.task_id
                ORDER BY rt.created_at DESC
                LIMIT $1
                """,
                max(1, min(limit, 100)),
            )
            sr_turns: dict[str, int] = {}
            with suppress(Exception):
                turn_rows = await conn.fetch(
                    "SELECT session_id::text AS sid, MAX(turn_id) AS max_turn FROM search_results GROUP BY session_id"
                )
                for tr in turn_rows:
                    sr_turns[str(tr["sid"])] = int(tr["max_turn"] or 1)

        out: list[dict[str, Any]] = []
        for r in rows:
            req_obj = _parse_json_obj(r["request_payload"])
            task_obj = _parse_json_obj(r["task_payload"])
            res_obj = _parse_json_obj(r["result_payload"])
            proj_obj = _parse_json_obj(r["proj_payload"])
            proj_session_id = proj_obj.get("session_id") or proj_obj.get("sessionId")
            proj_turn_id = proj_obj.get("turn_id") or proj_obj.get("turnId")
            ident = req_obj.get("identity") if isinstance(req_obj.get("identity"), dict) else {}
            sid = str(
                proj_session_id
                or ident.get("sessionRef")
                or ident.get("session_ref")
                or task_obj.get("sessionId")
                or ""
            )
            q_str = str(req_obj.get("query") or task_obj.get("query") or "探店调研任务")

            raw_status = str(r["task_status"] or "completed").lower()
            proj_st = str(proj_obj.get("status") or "").lower()
            res_st = str(res_obj.get("status") or "").lower()
            has_res_error = bool(res_obj.get("error")) or res_st in {"failed", "cancelled", "timed_out"}

            if has_res_error or proj_st in {"failed", "cancelled", "timed_out"} or raw_status in {"failed", "cancelled", "timed_out"}:
                mapped_status = "failed"
            elif res_st == "completed" or proj_st == "completed" or raw_status == "completed":
                mapped_status = "completed"
            elif raw_status in {"running", "queued", "admitted", "pending"} or proj_st == "running":
                mapped_status = "running"
            else:
                mapped_status = "completed"

            t_type = str(req_obj.get("operation") or "research").lower()
            if t_type not in {"research", "refresh", "media"}:
                t_type = "research"

            if task_type and task_type != "all" and t_type != task_type:
                continue
            if norm_filter and norm_filter != "all" and mapped_status != norm_filter:
                continue

            c_at = r["created_at"]
            u_at = r["proj_updated_at"] or r["result_committed_at"] or r["updated_at"] or c_at
            dur_ms = max(0, int((u_at - c_at).total_seconds() * 1000)) if (c_at and u_at) else 0

            t_candidates = [1]
            for raw_t in (r["task_turn_id"], proj_turn_id, sr_turns.get(sid)):
                if raw_t is not None and str(raw_t).isdigit():
                    t_candidates.append(int(raw_t))
            turn_count = max(t_candidates)

            raw_attempt = (
                task_obj.get("attemptCount")
                or task_obj.get("attempt_count")
                or res_obj.get("attempt")
                or 1
            )
            retry_count = max(
                int(task_obj.get("retryCount") or task_obj.get("retry_count") or 0),
                max(0, int(raw_attempt) - 1) if str(raw_attempt).isdigit() else 0,
            )
            recovery_state = (
                "recovered"
                if retry_count > 0 and mapped_status == "completed"
                else ("degraded" if mapped_status == "failed" else "healthy")
            )
            out.append(
                {
                    "task_id": str(r["task_id"]),
                    "taskId": str(r["task_id"]),
                    "session_id": sid,
                    "sessionId": sid,
                    "type": t_type,
                    "status": mapped_status,
                    "uiStatus": "succeeded" if mapped_status == "completed" else mapped_status,
                    "query": q_str,
                    "turn_count": turn_count,
                    "turnCount": turn_count,
                    "duration_ms": dur_ms,
                    "durationMs": dur_ms,
                    "retry_count": retry_count,
                    "retryCount": retry_count,
                    "recovery_state": recovery_state,
                    "recoveryState": recovery_state,
                    "created_at": c_at.isoformat() if c_at else "",
                    "createdAt": c_at.isoformat() if c_at else "",
                    "updated_at": u_at.isoformat() if u_at else "",
                    "updatedAt": u_at.isoformat() if u_at else "",
                }
            )
        return out

    async def list_observability_query_families(
        self,
        *,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        storage = await get_user_storage_service()
        if not storage.is_initialized or storage.pool is None:
            return []

        out: list[dict[str, Any]] = []
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        async with storage.pool.acquire() as conn:
            with suppress(Exception):
                mem_cnt = await conn.fetchval("SELECT COUNT(*) FROM memory_records WHERE status = 'active'")
                turn_cnt = await conn.fetchval("SELECT COUNT(*) FROM conversation_turns")
                snap_row = await conn.fetchrow(
                    "SELECT snapshot_version, generated_at FROM preference_snapshots ORDER BY generated_at DESC LIMIT 1"
                )
                if mem_cnt or turn_cnt:
                    fid = "b3_long_term_user_memory"
                    bump = _FAMILY_REFRESH_BUMPS.get(fid, 0)
                    maj = int(snap_row["snapshot_version"]) if snap_row and snap_row["snapshot_version"] else 1
                    out.append(
                        {
                            "family_id": fid,
                            "pattern": f"跨会话长期记忆池（偏好 {mem_cnt or 0} 条 · 对话轮次 {turn_cnt or 0} 条）",
                            "freshness_window_hours": 4320,
                            "coverage_rate": 1.0,
                            "bundle_version": _format_bundle_version(maj, bump),
                            "watermark_updated_at": snap_row["generated_at"].isoformat()
                            if (snap_row and snap_row["generated_at"])
                            else now_iso,
                            "stale_objects_count": 0,
                            "active_objects_count": int((mem_cnt or 0) + (turn_cnt or 0)),
                        }
                    )

            with suppress(Exception):
                dp_cnt = await conn.fetchval(
                    "SELECT COUNT(*) FROM restaurants WHERE rating IS NOT NULL AND rating > 1.0"
                )
                total_rest = await conn.fetchval("SELECT COUNT(*) FROM restaurants")
                if total_rest:
                    fid = "dianping_authoritative_store_cache"
                    bump = _FAMILY_REFRESH_BUMPS.get(fid, 0)
                    out.append(
                        {
                            "family_id": fid,
                            "pattern": f"大众点评本地权威门店库（已核验 {dp_cnt or 0}/{total_rest} 家）",
                            "freshness_window_hours": 168,
                            "coverage_rate": round(float(dp_cnt or 0) / max(int(total_rest), 1), 2),
                            "bundle_version": _format_bundle_version(1, bump),
                            "watermark_updated_at": now_iso,
                            "stale_objects_count": int(total_rest) - int(dp_cnt or 0),
                            "active_objects_count": int(dp_cnt or 0),
                        }
                    )

            with suppress(Exception):
                c_rows = await conn.fetch(
                    """
                    SELECT session_id, target_city, turn_queries, notes, comments, candidates, profiles, updated_at
                    FROM session_evidence_corpus
                    ORDER BY updated_at DESC
                    LIMIT $1
                    """,
                    max(1, min(limit, 30)),
                )
                for cr in c_rows:
                    qs = _parse_json_list(cr["turn_queries"])
                    notes = _parse_json_list(cr["notes"])
                    comms = _parse_json_list(cr["comments"])
                    cands = _parse_json_list(cr["candidates"])
                    profs = _parse_json_obj(cr["profiles"])
                    city = str(cr["target_city"] or "本地")
                    first_q = str(qs[0]) if qs else f"{city}探店会话"
                    cov = round(min(1.0, len(profs) / max(len(cands), 1)), 2) if cands else 0.85
                    full_sid = str(cr["session_id"]).strip()
                    fid = f"corpus_{full_sid}"
                    bump = _FAMILY_REFRESH_BUMPS.get(fid, 0)
                    out.append(
                        {
                            "family_id": fid,
                            "pattern": f"{city} · {first_q[:24]}（{len(notes)}笔记/{len(comms)}评论）",
                            "freshness_window_hours": 24,
                            "coverage_rate": cov,
                            "bundle_version": _format_bundle_version(max(1, len(qs)), bump),
                            "watermark_updated_at": cr["updated_at"].isoformat() if cr["updated_at"] else now_iso,
                            "stale_objects_count": max(0, len(cands) - len(profs)),
                            "active_objects_count": len(comms) + len(cands),
                        }
                    )
        return out

    async def refresh_observability_query_family(
        self,
        family_id: str,
    ) -> dict[str, Any]:
        fid = str(family_id or "default").strip()
        _FAMILY_REFRESH_BUMPS[fid] = _FAMILY_REFRESH_BUMPS.get(fid, 0) + 1
        families = await self.list_observability_query_families(limit=50)
        matched = next((item for item in families if item.get("family_id") == fid), None)
        if matched and isinstance(matched.get("bundle_version"), str) and re.match(
            r"^bundle_v\d+\.\d+$", matched["bundle_version"]
        ):
            new_ver = matched["bundle_version"]
        else:
            new_ver = _format_bundle_version(1, _FAMILY_REFRESH_BUMPS[fid])
        return {
            "family_id": fid,
            "refreshed": True,
            "bundle_version": new_ver,
            "newVersion": new_ver,
            "watermark_updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }


register_platform_ops_port(ComposedPlatformOpsAdapter())

__all__ = ["ComposedPlatformOpsAdapter"]
