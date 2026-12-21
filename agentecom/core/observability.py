"""
Observability Primitives for AgentEcom (P3):
- Structured JSON log formatter with correlation/request ID injection.
- ContextVar-based request ID tracking across async calls.
- Lightweight zero-dependency Prometheus metrics registry (`GET /metrics`).
- Real database connectivity and search index readiness checks (`/readyz` vs `/livez`).
"""

import contextvars
import datetime
import json
import logging
import sys
import threading
from typing import Dict, Tuple, Any

from sqlalchemy import text

from agentecom.config import settings

# Per-request correlation ID shared across async call frames and JSON logs
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


def get_request_id() -> str:
    return request_id_var.get()


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON with correlation ID."""

    def __init__(self, service_name: str = "agentecom"):
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "request_id": get_request_id(),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(service_name: str | None = None) -> None:
    """Configure root logging as structured JSON (default) or plain text."""
    svc = service_name or getattr(settings, "SERVICE_NAME", "agentecom")
    level_name = getattr(settings, "LOG_LEVEL", "INFO").upper()
    log_format = getattr(settings, "LOG_FORMAT", "json").lower()

    root = logging.getLogger()
    root.setLevel(getattr(logging, level_name, logging.INFO))

    if log_format == "json":
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLogFormatter(service_name=svc))
        root.handlers = [handler]


class MetricsRegistry:
    """Thread-safe zero-dependency Prometheus text exposition metrics registry."""

    def __init__(self):
        self._lock = threading.Lock()
        self._http_requests: Dict[Tuple[str, str, int], int] = {}
        self._http_duration_sum: Dict[Tuple[str, str], float] = {}
        self._http_duration_count: Dict[Tuple[str, str], int] = {}

    def record_http_request(self, method: str, path: str, status_code: int, duration_seconds: float) -> None:
        # Normalize high-cardinality path segments conservatively
        norm_path = path.split("?", 1)[0]
        with self._lock:
            k = (method, norm_path, status_code)
            self._http_requests[k] = self._http_requests.get(k, 0) + 1
            dk = (method, norm_path)
            self._http_duration_sum[dk] = self._http_duration_sum.get(dk, 0.0) + max(0.0, duration_seconds)
            self._http_duration_count[dk] = self._http_duration_count.get(dk, 0) + 1

    def render_prometheus(self, service_name: str = "agentecom") -> str:
        from agentecom.core.cache import cache
        from agentecom.search.hybrid import hybrid_engine
        from agentecom.core.resilience import get_all_circuit_breaker_states
        from agentecom.core.rabbitmq import get_dlq_metrics

        lines = [
            "# HELP agentecom_http_requests_total Total HTTP requests handled.",
            "# TYPE agentecom_http_requests_total counter",
        ]
        with self._lock:
            for (method, path, status), count in sorted(self._http_requests.items()):
                lines.append(
                    f'agentecom_http_requests_total{{service="{service_name}",method="{method}",path="{path}",status="{status}"}} {count}'
                )

            lines.append("# HELP agentecom_http_request_duration_seconds Total HTTP request latency.")
            lines.append("# TYPE agentecom_http_request_duration_seconds summary")
            for (method, path), total_dur in sorted(self._http_duration_sum.items()):
                cnt = self._http_duration_count[(method, path)]
                lines.append(
                    f'agentecom_http_request_duration_seconds_sum{{service="{service_name}",method="{method}",path="{path}"}} {total_dur:.6f}'
                )
                lines.append(
                    f'agentecom_http_request_duration_seconds_count{{service="{service_name}",method="{method}",path="{path}"}} {cnt}'
                )

        cm = cache.metrics
        lines.extend([
            "# HELP agentecom_cache_hits_total Total cache hits.",
            "# TYPE agentecom_cache_hits_total counter",
            f'agentecom_cache_hits_total{{service="{service_name}"}} {cm.hits}',
            "# HELP agentecom_cache_misses_total Total cache misses.",
            "# TYPE agentecom_cache_misses_total counter",
            f'agentecom_cache_misses_total{{service="{service_name}"}} {cm.misses}',
            "# HELP agentecom_cache_evictions_total Total LRU cache evictions.",
            "# TYPE agentecom_cache_evictions_total counter",
            f'agentecom_cache_evictions_total{{service="{service_name}"}} {cm.evictions}',
            "# HELP agentecom_search_index_docs_total Documents currently loaded in the hybrid search index.",
            "# TYPE agentecom_search_index_docs_total gauge",
            f'agentecom_search_index_docs_total{{service="{service_name}"}} {len(hybrid_engine.corpus_docs)}',
            "# HELP agentecom_circuit_breaker_state Circuit breaker state (0=closed, 1=open, 2=half_open).",
            "# TYPE agentecom_circuit_breaker_state gauge",
        ])
        state_map = {"closed": 0, "open": 1, "half_open": 2}
        for target, state_name in sorted(get_all_circuit_breaker_states().items()):
            lines.append(
                f'agentecom_circuit_breaker_state{{service="{service_name}",target="{target}"}} {state_map.get(state_name, 0)}'
            )

        lines.extend([
            "# HELP agentecom_rabbitmq_dlq_messages Current message count in each RabbitMQ dead-letter queue.",
            "# TYPE agentecom_rabbitmq_dlq_messages gauge",
        ])
        for q_name, q_count in sorted(get_dlq_metrics().items()):
            lines.append(
                f'agentecom_rabbitmq_dlq_messages{{service="{service_name}",queue="{q_name}"}} {q_count}'
            )

        # Phase 5: Outbox backlog & oldest pending event age
        from agentecom.core.outbox import get_outbox_metrics_snapshot
        ob = get_outbox_metrics_snapshot()
        lines.extend([
            "# HELP agentecom_outbox_pending_count Pending transactional outbox events awaiting relay.",
            "# TYPE agentecom_outbox_pending_count gauge",
            f'agentecom_outbox_pending_count{{service="{service_name}"}} {int(ob.get("PENDING", 0))}',
            "# HELP agentecom_outbox_oldest_pending_age_seconds Age in seconds of the oldest pending outbox event.",
            "# TYPE agentecom_outbox_oldest_pending_age_seconds gauge",
            f'agentecom_outbox_oldest_pending_age_seconds{{service="{service_name}"}} {ob.get("oldest_pending_age_seconds", 0.0):.3f}',
        ])

        # Phase 5: Kafka consumer lag
        from agentecom.core.kafka_producer import get_kafka_consumer_lag_metrics
        lines.extend([
            "# HELP agentecom_kafka_consumer_lag Current consumer lag per topic and consumer group.",
            "# TYPE agentecom_kafka_consumer_lag gauge",
        ])
        for (topic, group), lag_val in sorted(get_kafka_consumer_lag_metrics().items()):
            lines.append(
                f'agentecom_kafka_consumer_lag{{service="{service_name}",topic="{topic}",group="{group}"}} {lag_val}'
            )

        # Phase 5: Redis latency & hit ratio
        from agentecom.core.redis_client import get_redis_metrics
        rm = get_redis_metrics()
        cache_total = cm.hits + cm.misses
        hit_ratio = rm["hit_ratio"] if (rm["hits"] + rm["misses"]) > 0 else (
            (cm.hits / cache_total) if cache_total > 0 else 0.0
        )
        lines.extend([
            "# HELP agentecom_redis_latency_ms Last observed Redis command/PING latency in milliseconds.",
            "# TYPE agentecom_redis_latency_ms gauge",
            f'agentecom_redis_latency_ms{{service="{service_name}"}} {rm["latency_ms"]:.3f}',
            "# HELP agentecom_redis_hit_ratio Redis / cache hit ratio (0.0 to 1.0).",
            "# TYPE agentecom_redis_hit_ratio gauge",
            f'agentecom_redis_hit_ratio{{service="{service_name}"}} {hit_ratio:.4f}',
        ])

        return "\n".join(lines) + "\n"


metrics_registry = MetricsRegistry()


async def check_db_connectivity() -> Tuple[bool, str]:
    """Verify live database connectivity using SELECT 1."""
    try:
        from agentecom.db.database import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as e:
        return False, type(e).__name__


async def check_readiness(require_search_index: bool = False) -> Tuple[bool, Dict[str, Any]]:
    """Evaluate real service readiness (DB connectivity + optional Redis PING + search index)."""
    from agentecom.search.hybrid import hybrid_engine
    from agentecom.core.redis_client import is_redis_configured, ping_redis

    db_ok, db_detail = await check_db_connectivity()
    index_ok = bool(hybrid_engine.is_indexed)
    checks: Dict[str, Any] = {
        "database": {"ok": db_ok, "detail": db_detail},
        "search_index": {"ok": index_ok, "documents": len(hybrid_engine.corpus_docs)},
    }
    redis_ok = True
    if is_redis_configured():
        redis_ok, redis_detail = await ping_redis()
        checks["redis"] = {"ok": redis_ok, "detail": redis_detail}
    redis_hard = bool(getattr(settings, "REDIS_REQUIRED_FOR_READY", True))
    ready = db_ok and (redis_ok if redis_hard else True) and (index_ok if require_search_index else True)
    return ready, checks
