"""XHS Food Agent — FastAPI application entry point."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import time
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from loguru import logger
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

if "pytest" not in sys.modules and "PYTEST_CURRENT_TEST" not in os.environ:
    load_dotenv()

from food_agent.config import settings  # noqa: E402 — must come after load_dotenv

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).parent.parent.parent
_LOGS_DIR = _PROJECT_ROOT / "logs"
_LOGS_DIR.mkdir(exist_ok=True)


def _configure_logging() -> None:
    from food_agent.services.edge_mcp.ephemeral_origin import redact_loguru_record

    logger.remove()
    logger.configure(patcher=redact_loguru_record)
    logger.add(
        sys.stderr,
        level=settings.log_level,
        format=(
            "<green>{time:HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
            "<level>{message}</level>"
        ),
        colorize=True,
        diagnose=False,
    )
    logger.add(
        str(_LOGS_DIR / "xhs_food_{time:YYYY-MM-DD}.log"),
        level="DEBUG",
        format=(
            "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}"
        ),
        rotation="00:00",
        retention="7 days",
        encoding="utf-8",
        diagnose=False,
    )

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

    logging.basicConfig(handlers=[_InterceptHandler()], level=logging.DEBUG, force=True)
    for name in ("food_agent", "api", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.DEBUG)


_configure_logging()


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)


# ---------------------------------------------------------------------------
# Routers (post-logging so module-level loguru calls are formatted)
# ---------------------------------------------------------------------------

from api.devices import internal_router as internal_edge_router  # noqa: E402
from api.devices import router as devices_router  # noqa: E402
from api.favorites import router as favorites_router  # noqa: E402
from api.help import router as help_router  # noqa: E402
from api.history import router as history_router  # noqa: E402
from api.platform import chat_router, router as platform_router  # noqa: E402
from api.search import router as search_router  # noqa: E402
from api.user import router as user_router  # noqa: E402
from food_agent.observability import (  # noqa: E402
    http_request_duration_seconds,
    http_requests_total,
    metrics_router,
)

# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(application: FastAPI):
    logger.info("XHS Food Agent API starting…")

    if not settings.openai_api_key:
        logger.warning("OPENAI_API_KEY not set — LLM calls will fail")
    from food_agent.composition import (
        build_composition_root,
        build_reliable_runtime_bindings,
    )
    from food_agent.events.bus import get_event_bus, shutdown_event_bus
    from food_agent.foundation import TargetSettings
    from food_agent.services import get_session_manager
    from food_agent.services.user_storage import get_user_storage_service

    if "PYTEST_CURRENT_TEST" in os.environ and isinstance(TargetSettings, type):
        target_settings = TargetSettings(_env_file=None)  # type: ignore[call-arg]
    else:
        target_settings = TargetSettings()
    reliable_runtime = None
    if target_settings.reliable_task_lifecycle:
        reliable_runtime = await build_reliable_runtime_bindings(
            target_settings=target_settings,
        )
        try:
            composition_root = build_composition_root(
                reliable_policy=reliable_runtime.policy,
                reliable_task_store=reliable_runtime.task_store,
                reliable_projection_store=reliable_runtime.projection_store,
                reliable_event_bus=reliable_runtime.event_bus,
                reliable_task_lifecycle=True,
                target_settings=target_settings,
            )
        except BaseException:
            await reliable_runtime.aclose()
            raise
    else:
        composition_root = build_composition_root(target_settings=target_settings)
    application.state.composition_root = composition_root

    # Observability is a replaceable, non-authoritative dependency.  Resolve
    # it through the Composition Root so the API never constructs an OTel or
    # Phoenix client directly.  A configured exporter may start a background
    # drain task, but its health must not gate business startup.
    application.state.observation_port = None
    application.state.evaluation_port = None
    if "observability.observation_port" in composition_root.logical_bindings:
        try:
            observation_port = await composition_root.resolve_logical(
                "observability.observation_port"
            )
            application.state.observation_port = observation_port
            start = getattr(observation_port, "start", None)
            if callable(start):
                result = start()
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:
            logger.warning("Observation exporter startup degraded: {}", type(exc).__name__)
    if "observability.evaluation_port" in composition_root.logical_bindings:
        try:
            application.state.evaluation_port = await composition_root.resolve_logical(
                "observability.evaluation_port"
            )
        except Exception as exc:
            logger.warning("Evaluation gateway startup degraded: {}", type(exc).__name__)
    from food_agent.composition.account_services import (
        AccountServiceRegistry,
        RemoteAccountServiceFacade,
    )

    application.state.account_service_registry = None
    application.state.agent_tool_catalog = None
    if "account_services" in composition_root.logical_bindings:
        resolved_registry = await composition_root.resolve_logical("account_services")
        if not isinstance(resolved_registry, AccountServiceRegistry):
            raise RuntimeError("account_services binding must resolve to AccountServiceRegistry")
        application.state.account_service_registry = resolved_registry
        try:
            await resolved_registry.refresh()
        except Exception:
            logger.warning("Remote account-service capability refresh failed")

    # Initialize persistent storage for dynamic MCP services
    from food_agent.services.mcp_service_storage import MCPServiceStorage

    if "PYTEST_CURRENT_TEST" in os.environ and getattr(application.state, "mcp_storage", None) is None:
        mcp_storage = None
        application.state.mcp_storage = None
        stored_services = []
    else:
        try:
            mcp_storage = getattr(application.state, "mcp_storage", None) or MCPServiceStorage()
            await mcp_storage.initialize()
            application.state.mcp_storage = mcp_storage
            stored_services = await mcp_storage.list_services(enabled_only=True)
        except Exception as exc:
            logger.warning("Dynamic MCP storage initialization degraded: {}", exc)
            mcp_storage = None
            application.state.mcp_storage = None
            stored_services = []

    if mcp_storage is not None:
        if application.state.account_service_registry is None and stored_services:
            configs = tuple(mcp_storage.to_account_service_config(s) for s in stored_services)
            application.state.account_service_registry = AccountServiceRegistry(configs)
            if application.state.account_service_registry.enabled:
                try:
                    await application.state.account_service_registry.refresh()
                except Exception:
                    logger.warning("Dynamic account service refresh failed on startup")
        elif application.state.account_service_registry is not None:
            for s in stored_services:
                try:
                    cfg = mcp_storage.to_account_service_config(s)
                    await application.state.account_service_registry.register_service(cfg, probe=True)
                except Exception as exc:
                    logger.warning("Failed to register stored service {}: {}", s.get("service_id"), exc)

    from food_agent.composition.agent_tools import AccountServiceAgentToolCatalog
    from food_agent.contracts import AgentToolPolicy, RemoteSideEffect
    from food_agent.research.mcp import ManagedMcpToolSession, UnavailableMcpToolSession

    def _create_dynamic_agent_tool_catalog(reg: AccountServiceRegistry) -> AccountServiceAgentToolCatalog | None:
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
            "notes.search", "notes.detail", "comments.search",
            "places.search", "places.detail", "reviews.search",
            "dianping.search", "dianping.detail", "dianping.reviews",
            "ctrip_hotel_search", "ctrip_hotel_detail", "ctrip_hotel_reviews",
            "ctrip_flight_search", "ctrip_train_search", "ctrip_bus_search",
            "ctrip_ground_transport_options", "ctrip_location_search",
            "geo.resolve_location", "geo.search_around", "geo.route_plan", "geo.distance_matrix", "geo.weather", "geo.time_check",
        }
        policy = AgentToolPolicy(
            enabled=True,
            allowed_platforms=tuple(all_channels),
            allowed_capabilities=tuple(all_caps | default_caps),
        )
        return AccountServiceAgentToolCatalog(reg, policy)

    if "agent_tool_catalog" in composition_root.logical_bindings:
        application.state.agent_tool_catalog = await composition_root.resolve_logical(
            "agent_tool_catalog"
        )
    if application.state.account_service_registry is not None:
        dynamic_catalog = _create_dynamic_agent_tool_catalog(application.state.account_service_registry)
        if dynamic_catalog is not None:
            application.state.agent_tool_catalog = dynamic_catalog

    def dynamic_research_session() -> ManagedMcpToolSession:
        catalog = getattr(application.state, "agent_tool_catalog", None)
        if catalog is None:
            reg = getattr(application.state, "account_service_registry", None)
            if reg is not None and getattr(reg, "enabled", False):
                catalog = _create_dynamic_agent_tool_catalog(reg)
                application.state.agent_tool_catalog = catalog
        if catalog is None:
            return UnavailableMcpToolSession()
        return ManagedMcpToolSession(catalog, catalog)
    from api.search.state import configure_orchestrator_factory
    from food_agent.orchestrator import XHSFoodOrchestrator
    from food_agent.services.llm_service import LLMService

    research_workflow = await composition_root.resolve_logical("research_agent")
    set_session_factory = getattr(research_workflow, "set_session_factory", None)
    if callable(set_session_factory):
        set_session_factory(dynamic_research_session)
    application.state.research_agent = research_workflow
    configure_orchestrator_factory(
        lambda: XHSFoodOrchestrator(workflow=research_workflow, llm_service=LLMService())
    )
    application.state.account_service_control_plane = None
    if isinstance(application.state.account_service_registry, AccountServiceRegistry):
        application.state.account_service_control_plane = RemoteAccountServiceFacade(
            application.state.account_service_registry
        )
    application.state.reliable_runtime = reliable_runtime
    application.state.reliable_task_lifecycle = (
        "reliable_task_lifecycle" in composition_root.logical_bindings
    )
    application.state.research_task = await composition_root.resolve_logical("research_task")
    if application.state.reliable_task_lifecycle:
        application.state.reliable_projection_store = await composition_root.resolve_logical(
            "reliable_projection_store"
        )
        if "reliable_event_bus" in composition_root.logical_bindings:
            application.state.reliable_event_bus = await composition_root.resolve_logical(
                "reliable_event_bus"
            )

    storage = await get_user_storage_service()
    if storage._initialized:
        logger.info("UserStorageService ready (multi-user)")
    else:
        logger.warning("UserStorageService unavailable — anonymous mode")

    session_manager = await get_session_manager()
    if session_manager._initialized:
        logger.info("SessionManager ready (Redis + PostgreSQL)")
    else:
        logger.warning("SessionManager degraded")

    if reliable_runtime is None:
        bus = await get_event_bus()
        logger.info(f"EventBus backend: {type(bus).__name__}")
    else:
        await reliable_runtime.event_bus.ensure_available()
        logger.info("EventBus backend: RedisEventBusAdapter (reliable runtime)")

    from food_agent.contracts import (
        AgentToolExecutionContext,
        PlatformChannel,
        resolve_edge_capability_spec,
        set_edge_mcp_runtime,
    )
    from food_agent.services.edge_mcp import EdgeMcpRuntime
    from food_agent.services.shared_knowledge_store import get_shared_knowledge_store

    async def _api_cloud_fallback_executor(
        capability_id: str,
        schema_version: str,
        args: dict[str, object],
        meta: dict[str, object],
    ) -> dict[str, object]:
        del schema_version, meta
        spec = resolve_edge_capability_spec(edge_capability_id=capability_id)
        if spec is None:
            return {"_result_status": "error", "error_code": "UNKNOWN_FALLBACK_CAPABILITY"}
        plat = PlatformChannel(spec.platform)
        mcp_sess = dynamic_research_session()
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

    edge_runtime: EdgeMcpRuntime | None = None
    pg_pool = await storage.ensure_active_pool()
    if pg_pool is not None:
        edge_runtime = EdgeMcpRuntime(
            pg_pool,
            event_bus_getter=get_event_bus,
            reliable_event_bus=getattr(application.state, "reliable_event_bus", None),
            redis_url=settings.resolved_redis_url(),
            cloud_fallback_executor=_api_cloud_fallback_executor,
            expired_shared_cleanup_fn=get_shared_knowledge_store().purge_expired_shared_records,
        )
        application.state.edge_mcp_runtime = edge_runtime
        set_edge_mcp_runtime(edge_runtime)
        if "PYTEST_CURRENT_TEST" not in os.environ:
            edge_runtime.start_background_loops(interval_seconds=1.0)
        logger.info(
            "EdgeMcpRuntime ready (dual-credential + state machine + dual-bus relay + waiter + fallback worker)"
        )
    else:
        application.state.edge_mcp_runtime = None
        set_edge_mcp_runtime(None)

    # Periodic background refresh for account service registry descriptors
    async def _periodic_registry_refresh() -> None:
        while True:
            try:
                await asyncio.sleep(60)
                registry = application.state.account_service_registry
                if registry and getattr(registry, "enabled", False):
                    await registry.refresh()
                    dynamic_catalog = _create_dynamic_agent_tool_catalog(registry)
                    if dynamic_catalog is not None:
                        application.state.agent_tool_catalog = dynamic_catalog
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Background account service registry refresh error: {}", exc)

    registry_refresh_task = asyncio.create_task(_periodic_registry_refresh())

    try:
        yield
    finally:
        logger.info("XHS Food Agent API shutting down…")
        registry_refresh_task.cancel()
        try:
            await registry_refresh_task
        except asyncio.CancelledError:
            pass
        # Flush exactly once within the configured deadline.  Failures are
        # logged and isolated; CompositionRoot.close remains responsible for
        # final resource disposal and the business shutdown path continues.
        observation_port = getattr(application.state, "observation_port", None)
        if observation_port is not None:
            flush = getattr(observation_port, "flush", None)
            if callable(flush):
                timeout_seconds = max(
                    0.0, target_settings.otel_shutdown_flush_timeout_ms / 1000.0
                )
                try:
                    flush_result = flush(timeout_seconds)
                    if inspect.isawaitable(flush_result):
                        await asyncio.wait_for(
                            cast(Awaitable[object], flush_result),
                            timeout=timeout_seconds or 0.001,
                        )
                except Exception as exc:
                    logger.warning("Observation exporter flush degraded: {}", type(exc).__name__)
        evaluation_port = getattr(application.state, "evaluation_port", None)
        if evaluation_port is not None:
            close_evaluation = getattr(evaluation_port, "close", None)
            if callable(close_evaluation):
                try:
                    result = close_evaluation()
                    if inspect.isawaitable(result):
                        timeout_seconds = max(
                            0.0, target_settings.otel_shutdown_flush_timeout_ms / 1000.0
                        )
                        await asyncio.wait_for(result, timeout=timeout_seconds or 0.001)
                except Exception as exc:
                    logger.warning("Evaluation gateway shutdown degraded: {}", type(exc).__name__)
        if edge_runtime is not None:
            await edge_runtime.stop_background_loops()
            set_edge_mcp_runtime(None)
        if storage._initialized:
            await storage.close()
        await session_manager.close()
        await shutdown_event_bus()
        await composition_root.close()
        if reliable_runtime is not None:
            await reliable_runtime.aclose()


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


app = FastAPI(
    title="XHS Food Agent API",
    description="小红书美食智能推荐 Agent — Production API",
    version="1.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


@app.exception_handler(RateLimitExceeded)
async def _rate_limit_handler(_: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"success": False, "error": "rate_limited", "detail": str(exc)},
    )


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(search_router)
app.include_router(devices_router)
app.include_router(internal_edge_router)
app.include_router(chat_router)
app.include_router(favorites_router)
app.include_router(user_router)
app.include_router(help_router)
app.include_router(history_router)
app.include_router(platform_router)
app.include_router(metrics_router)


# ---------------------------------------------------------------------------
# Prometheus HTTP metrics middleware
# ---------------------------------------------------------------------------


def _route_template(request: Request) -> str | None:
    """Return the matched route template (low cardinality) if available."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str):
        return path
    return None


@app.middleware("http")
async def _prometheus_http_metrics(request: Request, call_next) -> Response:
    """Time every request, record counters/histograms keyed by route template.

    We deliberately skip /metrics itself to avoid self-monitoring noise, and
    use the matched route template (not request.url.path) so dynamic ids
    (e.g. /users/{user_id}) collapse into a single label.
    """
    start = time.perf_counter()
    try:
        response = await call_next(request)
        status_code = response.status_code
    except Exception:
        # Record as 500 then re-raise so FastAPI's exception handlers run.
        elapsed = time.perf_counter() - start
        template = _route_template(request) or "__unmatched__"
        if template != "/metrics":
            http_requests_total.labels(method=request.method, path=template, status="500").inc()
            http_request_duration_seconds.labels(method=request.method, path=template).observe(
                elapsed
            )
        raise

    elapsed = time.perf_counter() - start
    template = _route_template(request) or "__unmatched__"
    if template != "/metrics":
        http_requests_total.labels(
            method=request.method, path=template, status=str(status_code)
        ).inc()
        http_request_duration_seconds.labels(method=request.method, path=template).observe(elapsed)
    return response


@app.get("/health")
async def health_check():
    return {"status": "ok", "service": "xhs-food-agent", "version": "1.0.0"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "api.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=True,
    )
