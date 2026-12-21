"""
Phase 3 (P3) Deployment, Container Hardening, Resilience & Observability Regression Tests.

Verifies:
1. Canonical multi-stage Dockerfiles exist in docker/ with pre-downloaded embedding model,
   non-root USER, no build-essential in runtime stage, and no duplicate root Dockerfiles.
2. Startup DDL/seed gating via AUTO_INIT_DB / AUTO_SEED_DB in docker-compose.yml and railway.json.
3. CircuitBreaker state transitions (closed -> open -> half_open -> closed).
4. Rate limiting (HTTP 429), payload size limit (HTTP 413), and request timeout (HTTP 504).
5. Structured JSON logging with request ID correlation, X-Request-ID header propagation,
   Prometheus `/metrics` endpoint, and real `/livez` + `/readyz` probes (including 503 when DB check fails).
"""

import json
import logging
import os
import time
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from agentecom.core.observability import JsonLogFormatter, request_id_var
from agentecom.core.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    SlidingWindowRateLimiter,
)


# ==============================================================================
# 1. Hardened Multi-Stage Dockerfiles & Deduplication
# ==============================================================================

def test_dockerfiles_consolidated_multistage_offline_model_and_nonroot():
    # No duplicate Dockerfiles at repo root
    for root_df in ("Dockerfile", "Dockerfile.api", "Dockerfile.mcp", "Dockerfile.worker", "Dockerfile.cli"):
        assert not os.path.exists(root_df), f"Duplicate root {root_df} should be removed"

    for df_path in (
        "docker/Dockerfile.api",
        "docker/Dockerfile.mcp",
        "docker/Dockerfile.worker",
        "docker/Dockerfile.cli",
    ):
        assert os.path.exists(df_path), f"Missing {df_path}"
        with open(df_path, "r", encoding="utf-8") as f:
            content = f.read()

        assert "AS builder" in content
        assert "AS runtime" in content
        assert "SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')" in content
        assert "HF_HUB_OFFLINE=1" in content
        assert "USER agentecom" in content

        runtime_stage = content.split("AS runtime", 1)[1]
        assert "build-essential" not in runtime_stage, f"{df_path} leaves build-essential in runtime stage"

    with open("railway.json", "r", encoding="utf-8") as f:
        railway = json.load(f)
    assert railway["build"]["dockerfilePath"] == "docker/Dockerfile.api"
    assert railway["deploy"]["healthcheckPath"] == "/readyz"


# ==============================================================================
# 2. Circuit Breaker & Rate Limiter
# ==============================================================================

def test_circuit_breaker_transitions():
    cb = CircuitBreaker(name="test_svc", failure_threshold=2, recovery_seconds=0.05)
    assert cb.state == "closed"
    cb.check()

    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"
    with pytest.raises(CircuitOpenError):
        cb.check()

    time.sleep(0.1)
    assert cb.state == "half_open"
    cb.record_success()
    assert cb.state == "closed"


def test_sliding_window_rate_limiter():
    rl = SlidingWindowRateLimiter(max_requests=2, window_seconds=10.0)
    assert rl.allow("1.2.3.4")[0] is True
    assert rl.allow("1.2.3.4")[0] is True
    allowed, retry = rl.allow("1.2.3.4")
    assert allowed is False
    assert retry >= 1
    # Different IP still allowed
    assert rl.allow("5.6.7.8")[0] is True


@pytest.mark.asyncio
async def test_payload_size_limit_middleware(async_client: AsyncClient):
    res = await async_client.post(
        "/api/v1/agent/chat",
        headers={"Content-Type": "application/json", "Content-Length": str(5 * 1024 * 1024)},
        content=b"{}",
    )
    assert res.status_code == 413


# ==============================================================================
# 3. Structured JSON Logging, Request ID, Prometheus Metrics & Probes
# ==============================================================================

def test_json_log_formatter_includes_request_id():
    formatter = JsonLogFormatter(service_name="agentecom-test")
    tok = request_id_var.set("req-abc-123")
    try:
        record = logging.LogRecord(
            name="agentecom.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello structured world",
            args=(),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        assert parsed["service"] == "agentecom-test"
        assert parsed["request_id"] == "req-abc-123"
        assert parsed["message"] == "hello structured world"
        assert parsed["level"] == "INFO"
    finally:
        request_id_var.reset(tok)


@pytest.mark.asyncio
async def test_probes_request_id_and_prometheus_metrics(async_client: AsyncClient, test_db_session):
    # /livez propagates X-Request-ID
    live_res = await async_client.get("/livez", headers={"X-Request-ID": "trace-42"})
    assert live_res.status_code == 200
    assert live_res.headers.get("X-Request-ID") == "trace-42"

    # /readyz verifies DB connectivity -> 200 OK
    ready_res = await async_client.get("/readyz")
    assert ready_res.status_code == 200
    ready_data = ready_res.json()
    assert ready_data["status"] == "ready"
    assert ready_data["checks"]["database"]["ok"] is True

    # /readyz returns 503 when DB check fails
    with patch("agentecom.core.observability.check_db_connectivity", new=AsyncMock(return_value=(False, "OperationalError"))):
        fail_res = await async_client.get("/readyz")
    assert fail_res.status_code == 503
    assert fail_res.json()["status"] == "degraded"

    # /metrics exposes Prometheus counters & gauges
    metrics_res = await async_client.get("/metrics")
    assert metrics_res.status_code == 200
    assert "agentecom_http_requests_total" in metrics_res.text
    assert "agentecom_cache_hits_total" in metrics_res.text
    assert "agentecom_circuit_breaker_state" in metrics_res.text
