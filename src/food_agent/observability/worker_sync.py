"""Cross-process Prometheus metric relay from background Worker to HTTP /metrics."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from typing import Any

from .metrics import (
    llm_calls_total,
    llm_duration_seconds,
    llm_tokens_total,
    search_duration_seconds,
    search_finished_total,
    search_started_total,
    xhs_notes_fetched_total,
)

_METRICS_QUEUE_KEY = "metrics:worker_events"
_MAX_QUEUE_LEN = 4000
_QUEUE_TTL_SECONDS = 86_400


def _resolved_redis_url_from_env() -> str | None:
    direct = os.getenv("REDIS_URL") or os.getenv("MODULAR_REDIS_URL")
    if direct:
        return direct
    host = os.getenv("REDIS_HOST")
    if not host:
        return None
    port = os.getenv("REDIS_PORT", "6379")
    db = os.getenv("REDIS_DATABASE", "0")
    user = os.getenv("REDIS_USERNAME") or ""
    pw = os.getenv("REDIS_PASSWORD") or ""
    auth = f"{user}:{pw}@" if (user and pw) else (f":{pw}@" if pw else "")
    return f"redis://{auth}{host}:{port}/{db}"


def is_worker_metrics_sync_enabled() -> bool:
    return os.getenv("FOOD_AGENT_WORKER_METRICS_SYNC") == "1"


def push_worker_metric_event_sync(event: dict[str, Any]) -> None:
    """Best-effort fire-and-forget enqueue of a Worker metric delta into Redis."""
    if not is_worker_metrics_sync_enabled():
        return
    url = _resolved_redis_url_from_env()
    if not url:
        return
    with suppress(Exception):
        import redis

        client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=0.5)
        try:
            pipe = client.pipeline(transaction=False)
            pipe.rpush(_METRICS_QUEUE_KEY, json.dumps(event, separators=(",", ":")))
            pipe.ltrim(_METRICS_QUEUE_KEY, -_MAX_QUEUE_LEN, -1)
            pipe.expire(_METRICS_QUEUE_KEY, _QUEUE_TTL_SECONDS)
            pipe.execute()
        finally:
            client.close()


def drain_worker_metrics_sync() -> int:
    """Atomically pop queued Worker metric events and apply them to in-process REGISTRY."""
    if "PYTEST_CURRENT_TEST" in os.environ and os.getenv("FOOD_AGENT_ENABLE_TEST_METRIC_DRAIN") != "1":
        return 0
    url = _resolved_redis_url_from_env()
    if not url:
        return 0
    drained = 0
    with suppress(Exception):
        import redis

        client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=0.5)
        try:
            for _ in range(500):
                raw = client.lpop(_METRICS_QUEUE_KEY)
                if not raw:
                    break
                item = json.loads(raw)
                kind = item.get("kind")
                if kind == "search_started":
                    search_started_total.inc(int(item.get("count", 1)))
                elif kind == "search_finished":
                    status = str(item.get("status") or "ok")
                    dur = float(item.get("duration", 0.0))
                    search_finished_total.labels(status=status).inc()
                    if dur >= 0.0:
                        search_duration_seconds.observe(dur)
                elif kind == "llm_call":
                    model = str(item.get("model") or "unknown")
                    outcome = str(item.get("outcome") or "ok")
                    dur = float(item.get("duration", 0.0))
                    ptok = int(item.get("prompt_tokens", 0) or 0)
                    ctok = int(item.get("completion_tokens", 0) or 0)
                    llm_calls_total.labels(model=model, outcome=outcome).inc()
                    if dur >= 0.0:
                        llm_duration_seconds.labels(model=model).observe(dur)
                    if ptok > 0:
                        llm_tokens_total.labels(model=model, kind="prompt").inc(ptok)
                    if ctok > 0:
                        llm_tokens_total.labels(model=model, kind="completion").inc(ctok)
                elif kind == "xhs_notes":
                    phase = str(item.get("phase") or "search")
                    cnt = int(item.get("count", 0) or 0)
                    if cnt > 0:
                        xhs_notes_fetched_total.labels(keyword_phase=phase).inc(cnt)
                drained += 1
        finally:
            client.close()
    return drained


__all__ = [
    "drain_worker_metrics_sync",
    "is_worker_metrics_sync_enabled",
    "push_worker_metric_event_sync",
]
