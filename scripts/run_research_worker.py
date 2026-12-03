"""Dedicated background worker for Temporal Research Task Queue."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
from copy import deepcopy
from typing import Any
from uuid import uuid4

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from dotenv import load_dotenv
from loguru import logger
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter

from api.search import state as search_state
from api.search import tasks as search_tasks
from food_agent.composition import (
    AccountServiceAgentToolCatalog,
    AccountServiceRegistry,
    build_composition_root,
    build_reliable_research_worker,
)
from food_agent.composition.adapters import (
    PostgresReliableTaskAuthority,
    PostgresReliableTaskStore,
    PostgresTaskProgressProjectionStore,
    ReliableTaskEventBusPublisher,
)
from food_agent.composition.research_task import ResearchTaskFacade
from food_agent.composition.session_runtime import emit_v1_step_progress
from food_agent.config import get_settings
from food_agent.contracts import (
    AgentToolExecutionContext,
    AgentToolPolicy,
    ClientCapabilityDescriptor,
    ContractPayload,
    EdgeTurnContext,
    EphemeralOriginMeta,
    PlatformChannel,
    RemoteSideEffect,
    ResearchRequest,
    TaskEvent,
    bind_edge_turn_context,
    resolve_edge_capability_spec,
    set_edge_mcp_runtime,
)
from food_agent.events.bus import get_event_bus, shutdown_event_bus
from food_agent.foundation import (
    RedisEventBusAdapter,
    RedisHotStateContract,
    SQLAlchemyDatabase,
    TargetSettings,
    TemporalTaskQueues,
    TemporalWorkflowAdapter,
    create_redis_client,
)
from food_agent.orchestrator import (
    ReliableResearchActivities,
    ReliableTaskConfig,
    ResearchWorkflowInput,
    TemporalReliableResearchPolicy,
    XHSFoodOrchestrator,
)
from food_agent.orchestrator.coordinator import ResearchCoordinator
from food_agent.research.mcp import ManagedMcpToolSession, UnavailableMcpToolSession
from food_agent.services import get_session_manager
from food_agent.services.mcp_service_storage import MCPServiceStorage
from food_agent.services.user_storage import get_user_storage_service


def _configure_worker_logging(log_level: str) -> None:
    from food_agent.services.edge_mcp.ephemeral_origin import redact_loguru_record

    logger.remove()
    logger.configure(patcher=redact_loguru_record)
    logger.add(sys.stderr, level=log_level.upper(), diagnose=False)

    class _InterceptHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                level = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno
            frame, depth = logging.currentframe(), 2
            while frame and frame.f_code.co_filename == logging.__file__:
                frame = frame.f_back
                depth += 1
            logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())

    logging.basicConfig(handlers=[_InterceptHandler()], level=logging.INFO, force=True)
    for name in ("food_agent", "api"):
        logging.getLogger(name).setLevel(getattr(logging, log_level.upper(), logging.INFO))


def _create_dynamic_agent_tool_catalog(
    reg: AccountServiceRegistry | None,
) -> AccountServiceAgentToolCatalog | None:
    if not reg or not getattr(reg, "enabled", False):
        return None
    all_channels = set()
    all_caps = set()
    excluded_prefixes = ("ctrip_login_", "ctrip_list_", "ctrip_resolve_", "account.")
    for cfg in reg.configs:
        for ch in cfg.channels:
            all_channels.add(ch)
            try:
                for tool in reg.tools_for(ch):
                    cap = tool.capability or ""
                    if (
                        cap
                        and tool.side_effect == RemoteSideEffect.READ_ONLY
                        and not cap.startswith(excluded_prefixes)
                        and not cap.endswith(".filters")
                    ):
                        all_caps.add(cap)
            except Exception:
                pass
    if not all_channels:
        return None
    default_caps = {
        "notes.search",
        "notes.detail",
        "comments.search",
        "places.search",
        "places.detail",
        "reviews.search",
        "dianping.search",
        "dianping.detail",
        "dianping.reviews",
        "ctrip_hotel_search",
        "ctrip_hotel_detail",
        "ctrip_hotel_reviews",
        "ctrip_flight_search",
        "ctrip_train_search",
        "ctrip_bus_search",
        "ctrip_ground_transport_options",
        "ctrip_location_search",
        "geo.resolve_location",
        "geo.search_around",
        "geo.route_plan",
        "geo.distance_matrix",
        "geo.weather",
        "geo.time_check",
    }
    policy = AgentToolPolicy(
        enabled=True,
        allowed_platforms=tuple(all_channels),
        allowed_capabilities=tuple(all_caps | default_caps),
    )
    return AccountServiceAgentToolCatalog(reg, policy)


def _extract_tool_context(req: ResearchRequest) -> AgentToolExecutionContext:
    public_inputs = req.public_inputs or {}
    platforms_raw = public_inputs.get("platforms")
    if platforms_raw:
        platforms = tuple(PlatformChannel(p) for p in platforms_raw)
    else:
        platforms = (PlatformChannel.XHS_PC, PlatformChannel.DIANPING)

    account_refs: dict[str, str] = {}
    if req.identity and req.identity.authorization_refs:
        for ref in req.identity.authorization_refs:
            if ":" in ref:
                platform, account = ref.split(":", 1)
                account_refs[platform] = account

    for p in platforms:
        account_refs.setdefault(p.value, "default")

    expected_versions = public_inputs.get("expected_session_versions") or {}

    return AgentToolExecutionContext(
        tenant_ref=req.identity.tenant_ref if (req.identity and req.identity.tenant_ref) else "default",
        platforms=platforms,
        account_refs=account_refs,
        expected_session_versions=expected_versions,
    )


async def main() -> None:
    load_dotenv()
    os.environ.setdefault("FOOD_AGENT_WORKER_METRICS_SYNC", "1")
    settings = get_settings()
    _configure_worker_logging(settings.log_level)
    target = TargetSettings()

    temporal_address = target.temporal_address or os.getenv("MODULAR_TEMPORAL_ADDRESS", "127.0.0.1:7233")
    database_url = target.database_url or os.getenv("MODULAR_DATABASE_URL")
    if not database_url:
        raise RuntimeError("MODULAR_DATABASE_URL or DATABASE_URL is required")

    redis_url = settings.resolved_redis_url()
    if not redis_url:
        raise RuntimeError("REDIS_URL or REDIS_HOST is required")

    logger.info(f"Connecting to Temporal Server: {temporal_address}")
    client = await Client.connect(
        temporal_address,
        namespace=target.temporal_namespace or "default",
        data_converter=pydantic_data_converter,
    )

    logger.info("Initializing PostgreSQL database and stores...")
    database = SQLAlchemyDatabase(database_url, enabled=True)
    database.start()

    task_store = PostgresReliableTaskStore(database.unit_of_work)
    projection_store = PostgresTaskProgressProjectionStore(database.unit_of_work)
    authority = PostgresReliableTaskAuthority(database.unit_of_work)

    logger.info(f"Connecting to Redis at {redis_url}...")
    redis_client = create_redis_client(redis_url, decode_responses=True)
    await redis_client.ping()

    contract = RedisHotStateContract(
        event_stream_ttl_seconds=settings.event_stream_ttl_seconds,
        event_stream_maxlen=settings.event_stream_maxlen,
    )
    event_bus = RedisEventBusAdapter(redis_client, contract)

    workflow_port = TemporalWorkflowAdapter(
        client,
        task_queues=TemporalTaskQueues(
            research=target.temporal_research_queue,
            refresh=target.temporal_refresh_queue,
            media=target.temporal_media_queue,
        ),
        enabled=True,
    )
    queue_name = target.temporal_research_queue or "research"
    worker_task_config = ReliableTaskConfig(
        task_queue=queue_name,
        activity_timeout_seconds=480,
        retry_maximum_attempts=2,
    )
    policy = TemporalReliableResearchPolicy(workflow_port, config=worker_task_config)

    composition_root = build_composition_root(
        reliable_policy=policy,
        reliable_task_store=task_store,
        reliable_projection_store=projection_store,
        reliable_event_bus=event_bus,
        reliable_task_lifecycle=True,
        target_settings=target,
    )

    observation_port = None
    if "observability.observation_port" in composition_root.logical_bindings:
        try:
            observation_port = await composition_root.resolve_logical(
                "observability.observation_port"
            )
            start = getattr(observation_port, "start", None)
            if callable(start):
                res = start()
                if inspect.isawaitable(res):
                    await res
        except Exception as exc:
            logger.warning("Worker observation exporter startup degraded: {}", type(exc).__name__)

    mcp_storage = MCPServiceStorage()
    await mcp_storage.initialize()

    worker_mcp_state: dict[str, Any] = {
        "registry": None,
        "catalog": None,
    }
    catalog_lock = asyncio.Lock()

    if "account_services" in composition_root.logical_bindings:
        resolved_registry = await composition_root.resolve_logical("account_services")
        if isinstance(resolved_registry, AccountServiceRegistry):
            worker_mcp_state["registry"] = resolved_registry

    if "agent_tool_catalog" in composition_root.logical_bindings:
        worker_mcp_state["catalog"] = await composition_root.resolve_logical("agent_tool_catalog")

    async def _reload_mcp_catalog() -> AccountServiceAgentToolCatalog | None:
        async with catalog_lock:
            stored_services = await mcp_storage.list_services(enabled_only=True)
            reg: AccountServiceRegistry | None = worker_mcp_state["registry"]
            if reg is None:
                configs = tuple(mcp_storage.to_account_service_config(s) for s in stored_services)
                reg = AccountServiceRegistry(configs)
                worker_mcp_state["registry"] = reg
                if reg.enabled:
                    try:
                        await reg.refresh()
                    except Exception as exc:
                        logger.warning("Worker account-service refresh degraded: {}", exc)
            else:
                for s in stored_services:
                    try:
                        cfg = mcp_storage.to_account_service_config(s)
                        await reg.register_service(cfg, probe=False)
                    except Exception as exc:
                        logger.warning(
                            "Failed to register stored MCP service {} in worker: {}",
                            s.get("service_id"),
                            exc,
                        )
                if reg.enabled:
                    try:
                        await reg.refresh()
                    except Exception as exc:
                        logger.warning("Worker account-service refresh degraded: {}", exc)

            dynamic_catalog = _create_dynamic_agent_tool_catalog(reg)
            if dynamic_catalog is not None:
                worker_mcp_state["catalog"] = dynamic_catalog
            return worker_mcp_state["catalog"]

    await _reload_mcp_catalog()
    if worker_mcp_state["catalog"] is not None:
        logger.info("Managed MCP tool catalog initialized for Temporal Research Worker")
    else:
        logger.warning("Managed MCP tool catalog empty on startup; will retry dynamically per run")

    async def dynamic_research_session() -> ManagedMcpToolSession:
        catalog = worker_mcp_state.get("catalog")
        if catalog is None:
            catalog = await _reload_mcp_catalog()
        if catalog is None:
            return UnavailableMcpToolSession()
        return ManagedMcpToolSession(catalog, catalog)

    from food_agent.services.llm_service import LLMService

    research_workflow = await composition_root.resolve_logical("research_agent")
    set_session_factory = getattr(research_workflow, "set_session_factory", None)
    if callable(set_session_factory):
        set_session_factory(dynamic_research_session)
    search_state.configure_orchestrator_factory(
        lambda: XHSFoodOrchestrator(workflow=research_workflow, llm_service=LLMService())
    )

    storage = await get_user_storage_service()
    session_manager = await get_session_manager()
    await get_event_bus(require_redis=True)

    from food_agent.services.edge_mcp import EdgeMcpRuntime
    from food_agent.services.shared_knowledge_store import get_shared_knowledge_store

    async def _worker_cloud_fallback_executor(
        capability_id: str,
        schema_version: str,
        args: dict[str, Any],
        meta: dict[str, Any],
    ) -> dict[str, Any]:
        del schema_version, meta
        spec = resolve_edge_capability_spec(edge_capability_id=capability_id)
        if spec is None:
            return {"_result_status": "error", "error_code": "UNKNOWN_FALLBACK_CAPABILITY"}
        plat = PlatformChannel(spec.platform)
        mcp_sess = await dynamic_research_session()
        try:
            await mcp_sess.open(
                AgentToolExecutionContext(
                    tenant_ref="default",
                    platforms=(plat,),
                    account_refs={plat.value: "default"},
                )
            )
            call_res = await mcp_sess.call(plat, spec.planner_capability, args)
            if not call_res.success:
                return {
                    "_result_status": "error",
                    "error_code": call_res.error_code or "CLOUD_MCP_FAILED",
                    "message": call_res.error_message,
                }
            if isinstance(call_res.data, dict):
                return dict(call_res.data)
            return {"items": call_res.data if isinstance(call_res.data, list) else []}
        finally:
            await mcp_sess.close()

    worker_edge_runtime: EdgeMcpRuntime | None = None
    pg_pool = await storage.ensure_active_pool()
    if pg_pool is not None:
        worker_edge_runtime = EdgeMcpRuntime(
            pg_pool,
            event_bus_getter=lambda: get_event_bus(require_redis=True),
            reliable_event_bus=event_bus,
            redis_url=redis_url,
            cloud_fallback_executor=_worker_cloud_fallback_executor,
            expired_shared_cleanup_fn=get_shared_knowledge_store().purge_expired_shared_records,
        )
        set_edge_mcp_runtime(worker_edge_runtime)
        worker_edge_runtime.start_background_loops(interval_seconds=1.0)
        logger.info("Worker EdgeMcpRuntime ready (Waiter + OutboxRelay + FallbackWorker + Sweeper)")

    async def _periodic_registry_refresh() -> None:
        while True:
            try:
                await asyncio.sleep(60)
                await _reload_mcp_catalog()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Worker periodic MCP registry refresh error: {}", exc)

    registry_refresh_task = asyncio.create_task(_periodic_registry_refresh())

    coordinator = ResearchCoordinator(
        ResearchTaskFacade(),
        projection_store=projection_store,
        reliable_task_store=task_store,
        reliable_policy=policy,
        agent_runtime_enabled=False,
        scheduler_enabled=False,
        reliable_policy_enabled=True,
    )
    policy.bind_owner(coordinator)

    task_session_map: dict[str, str] = {}

    def topic_resolver(event: TaskEvent) -> str:
        session_id = None
        if isinstance(event.payload, dict):
            session_id = event.payload.get("sessionId")
            if not session_id and isinstance(event.payload.get("result"), dict):
                session_id = event.payload["result"].get("sessionId")
        return str(session_id or task_session_map.get(event.task_id) or event.task_id)

    base_publisher = ReliableTaskEventBusPublisher(
        event_bus,
        topic_resolver=topic_resolver,
    )

    class _DualStreamPublisher:
        async def publish_task_event(self, event: TaskEvent, *, idempotency_key: str) -> None:
            await base_publisher.publish_task_event(event, idempotency_key=idempotency_key)
            status_val = getattr(event.status, "value", str(event.status))
            if status_val in {"failed", "cancelled"}:
                sid = task_session_map.get(event.task_id)
                if sid:
                    from food_agent.events import get_emitter

                    err_msg = "任务已取消" if status_val == "cancelled" else "探店调研执行超时或异常中断，请重试"
                    if isinstance(event.payload, dict) and isinstance(event.payload.get("result"), dict):
                        err_obj = event.payload["result"].get("error")
                        if isinstance(err_obj, dict) and err_obj.get("message"):
                            err_msg = f"探店调研异常中断: {err_obj['message']}"
                    try:
                        await search_state.update_state(sid, status="error", error=err_msg)
                        emitter = await get_emitter(sid)
                        await emitter.emit_error(err_msg)
                    except Exception as pub_exc:
                        logger.warning("Failed to mirror terminal error to legacy SSE stream: {}", pub_exc)

    publisher = _DualStreamPublisher()

    async def execute_research(value: ResearchWorkflowInput, idempotency_key: str) -> ContractPayload:
        del idempotency_key
        req = value.request
        session_id = req.identity.session_ref or str(uuid4())
        task_session_map[value.task_id] = session_id
        query = req.query
        tool_context = _extract_tool_context(req)
        requested_model = (
            str(req.public_inputs.get("model") or "").strip() or None
            if isinstance(req.public_inputs, dict)
            else None
        )
        if isinstance(req.public_inputs, dict) and "pinned_shops" in req.public_inputs:
            await search_state.update_state(
                session_id,
                pinned_shops=deepcopy(req.public_inputs["pinned_shops"]),
            )

        logger.info(
            f"Executing research task: task_id={value.task_id} session_id={session_id} "
            f"model={requested_model or 'default'} query='{query}'"
        )

        async def _on_step_progress(step_id: str, ratio: float, message: str) -> None:
            await emit_v1_step_progress(
                session_id=session_id,
                projection_store=projection_store,
                event_bus=event_bus,
                step_id=step_id,
                progress_ratio=ratio,
                message=message,
            )

        # Build EdgeTurnContext from public_inputs (never carries raw GPS coordinates!)
        pub = req.public_inputs if isinstance(req.public_inputs, dict) else {}
        raw_caps = pub.get("client_capabilities") or []
        parsed_caps = tuple(
            ClientCapabilityDescriptor.model_validate(c)
            for c in raw_caps
            if isinstance(c, dict)
        )
        executor_dev_id = (
            str(pub.get("executor_device_id") or "").strip() or None
        )
        raw_origin_meta = pub.get("ephemeral_origin")
        origin_meta = (
            EphemeralOriginMeta.model_validate(raw_origin_meta)
            if isinstance(raw_origin_meta, dict)
            else None
        )
        origin_unavail = (
            str(pub.get("ephemeral_origin_unavailable") or "").strip() or None
        )
        edge_turn_ctx = EdgeTurnContext(
            task_id=value.task_id,
            turn_id=str(value.turn_id or "1"),
            session_id=session_id,
            executor_device_id=executor_dev_id,
            client_capabilities=parsed_caps,
            ephemeral_origin_meta=origin_meta,
            ephemeral_origin_unavailable_reason=origin_unavail,
        )

        # Execute investigation workflow using standard streaming runner
        try:
            with bind_edge_turn_context(edge_turn_ctx):
                await search_tasks.run_stream_search(
                    session_id=session_id,
                    query=query,
                    tool_context=tool_context,
                    model=requested_model,
                    subject_ref=req.identity.subject_ref if req.identity else None,
                    raise_on_error=True,
                    v1_progress_callback=_on_step_progress,
                )
        finally:
            if origin_meta is not None and worker_edge_runtime is not None:
                await worker_edge_runtime.release_ephemeral_origin(
                    task_id=value.task_id,
                    turn_id=str(value.turn_id or "1"),
                    holder_url=origin_meta.holderUrl,
                )

        state = await search_state.load_state(session_id) or {}
        if state.get("status") == "error":
            raise RuntimeError(str(state.get("error") or "research stream failed"))
        recommendations = deepcopy(
            state.get("recommendations") or state.get("restaurants") or []
        )
        summary = state.get("summary") or ""

        return {
            "status": "completed",
            "query": query,
            "recommendations": recommendations,
            "summary": summary,
            "sessionId": session_id,
            "taskId": value.task_id,
        }

    activities = ReliableResearchActivities(
        owner=coordinator,
        authority=authority,
        executor=execute_research,
        publisher=publisher,
        config=worker_task_config,
    )

    worker = build_reliable_research_worker(
        client,
        activities,
        config=worker_task_config,
    )

    logger.info(f"Temporal Research Worker started successfully! Listening on queue: '{queue_name}'")
    logger.info("Press Ctrl+C to terminate worker.")

    try:
        await worker.run()
    finally:
        registry_refresh_task.cancel()
        try:
            await registry_refresh_task
        except asyncio.CancelledError:
            pass
        if worker_edge_runtime is not None:
            await worker_edge_runtime.stop_background_loops()
            set_edge_mcp_runtime(None)
        if storage.is_initialized:
            await storage.close()
        await session_manager.close()
        await shutdown_event_bus()
        await composition_root.close()
        await database.aclose()
        await redis_client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
