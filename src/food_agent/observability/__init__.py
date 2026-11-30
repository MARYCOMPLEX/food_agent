"""Observability package: Prometheus metrics + /metrics route."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from food_agent.contracts import register_telemetry_hooks

from .metrics import (
    http_request_duration_seconds,
    http_requests_total,
    llm_calls_total,
    llm_duration_seconds,
    llm_tokens_total,
    otel_events_total,
    otel_exporter_health,
    otel_queue_size,
    record_otel_event,
    search_duration_seconds,
    search_finished_total,
    search_started_total,
    set_otel_health,
    sse_active_connections,
    xhs_notes_fetched_total,
)

from .worker_sync import drain_worker_metrics_sync, push_worker_metric_event_sync


def _record_sse_delta(delta: int) -> None:
    if delta > 0:
        sse_active_connections.inc(delta)
    elif delta < 0:
        sse_active_connections.dec(-delta)


def _record_metric_event(event: Mapping[str, Any]) -> None:
    payload = dict(event)
    if payload.get("kind") == "xhs_notes_local":
        cnt = int(payload.get("count", 0) or 0)
        phase = str(payload.get("phase") or "search")
        if cnt > 0:
            xhs_notes_fetched_total.labels(keyword_phase=phase).inc(cnt)
        payload["kind"] = "xhs_notes"
    push_worker_metric_event_sync(payload)


register_telemetry_hooks(sse_delta=_record_sse_delta, metric_event=_record_metric_event)

metrics_router = APIRouter()


@metrics_router.get(
    "/metrics",
    response_class=Response,
    responses={
        200: {
            "description": "Prometheus text exposition format.",
            "content": {
                CONTENT_TYPE_LATEST: {
                    "schema": {"type": "string"},
                }
            },
        }
    },
)
def metrics_endpoint() -> Response:
    """Expose Prometheus metrics in the text exposition format."""
    drain_worker_metrics_sync()
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


__all__ = [
    "metrics_router",
    "http_request_duration_seconds",
    "http_requests_total",
    "llm_calls_total",
    "llm_duration_seconds",
    "llm_tokens_total",
    "otel_events_total",
    "otel_exporter_health",
    "otel_queue_size",
    "record_otel_event",
    "search_duration_seconds",
    "search_finished_total",
    "search_started_total",
    "sse_active_connections",
    "xhs_notes_fetched_total",
    "set_otel_health",
    "drain_worker_metrics_sync",
    "push_worker_metric_event_sync",
]
