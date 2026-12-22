"""
Regression tests verifying all 5 critical production blockers are closed:
1. RabbitMQ consumer loop (`start_consumers` / `stop_consumers`) & extensible order queue handler.
2. Redis Pub/Sub cache invalidation subscriber (`apply_pubsub_invalidation`, ignores self-origin, evicts L1).
3. PostgreSQL Alembic sync driver dependency (`psycopg2-binary`) & URL conversion helper.
4. Fail-fast production auth secret validation (`validate_production_secrets`).
5. Kafka compacted embeddings hydration + continuous consumer wiring in `main.py` / `service.py` + `RUN_EMBEDDED_WORKER`.
6. Patched versions of Python packages flagged by the container vulnerability scan.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agentecom.config import settings
from agentecom.core.auth import validate_production_secrets
from agentecom.core.cache import AgentCache, RedisAgentCache
from agentecom.core.rabbitmq import (
    QUEUE_ORDERS_NOTIFY,
    QUEUE_TO_DLQ,
    set_rabbitmq_broker_override,
    start_consumers,
    stop_consumers,
)
from agentecom.search.worker import index_worker, register_order_handler


def test_container_scan_dependencies_are_patched():
    reqs = Path("requirements.txt").read_text(encoding="utf-8")
    assert "jaraco.context>=6.1.0" in reqs
    assert "wheel>=0.46.2" in reqs


@pytest.mark.asyncio
async def test_blocker1_rabbitmq_consumers_start_stop_and_order_handler():
    started_queues = []

    class _FakeConsumerBroker:
        async def start_consumers(self, handler, queues):
            started_queues.extend(queues)
            return len(queues)

    broker = _FakeConsumerBroker()
    set_rabbitmq_broker_override(broker)
    try:
        count = await start_consumers(index_worker.process_rabbitmq_message)
        assert count == len(QUEUE_TO_DLQ)
        assert set(started_queues) == set(QUEUE_TO_DLQ.keys())

        # Verify extensible order handler adapter runs on orders.notify.q
        received = []

        async def _notify_adapter(event_type, body, hdrs):
            received.append((event_type, body.get("aggregate_id")))

        register_order_handler(QUEUE_ORDERS_NOTIFY, _notify_adapter)
        await index_worker.process_rabbitmq_message(
            QUEUE_ORDERS_NOTIFY,
            {"event_type": "order.confirmed", "aggregate_id": "ORD-77", "payload": {}},
        )
        assert received == [("order.confirmed", "ORD-77")]

        await stop_consumers()
    finally:
        set_rabbitmq_broker_override(None)


@pytest.mark.asyncio
async def test_blocker2_redis_pubsub_invalidation_evicts_l1_and_ignores_self():
    c = RedisAgentCache()
    # Populate local L1 entry directly
    await AgentCache.set(c, "k1", {"price": 10}, ttl_seconds=60, tags=["sku:SKU-PUB-1"])
    assert await AgentCache.get(c, "k1") == {"price": 10}

    # Self-origin message MUST be ignored
    self_msg = json.dumps({"tag": "sku:SKU-PUB-1", "origin": c._instance_id})
    assert await c.apply_pubsub_invalidation(self_msg) == 0
    assert await AgentCache.get(c, "k1") == {"price": 10}

    # Peer-origin message MUST evict matching L1 entry
    peer_msg = json.dumps({"tag": "sku:SKU-PUB-1", "origin": "other-pod-99"})
    assert await c.apply_pubsub_invalidation(peer_msg) == 1
    assert await AgentCache.get(c, "k1") is None

    # __ALL__ clears local L1
    await AgentCache.set(c, "k2", {"price": 20}, ttl_seconds=60, tags=["sku:SKU-PUB-2"])
    assert await c.apply_pubsub_invalidation(json.dumps({"tag": "__ALL__", "origin": "other-pod"})) >= 1
    assert await AgentCache.get(c, "k2") is None


def test_blocker3_postgres_alembic_sync_driver_present():
    reqs = Path("requirements.txt").read_text(encoding="utf-8")
    assert "psycopg2-binary" in reqs
    assert "asyncpg" in reqs
    assert "alembic" in reqs

    env_py = Path("migrations/env.py").read_text(encoding="utf-8")
    assert "_to_sync_sqlalchemy_url" in env_py
    assert "+psycopg2" in env_py


def test_blocker4_fail_fast_production_auth_secrets():
    # Development mode allows missing secrets
    with patch.object(settings, "ENVIRONMENT", "development"), \
         patch.object(settings, "REQUIRE_AUTH_SECRETS", False), \
         patch.object(settings, "AUTH_SECRET_KEY", None):
        validate_production_secrets()

    # Production mode fails fast listing missing keys
    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "REQUIRE_AUTH_SECRETS", True), \
         patch.object(settings, "AUTH_SECRET_KEY", None), \
         patch.object(settings, "MERCHANT_API_KEY", "m"), \
         patch.object(settings, "WEBHOOK_SECRET", None), \
         patch.object(settings, "MCP_API_KEY", "mcp"):
        with pytest.raises(RuntimeError, match="AUTH_SECRET_KEY") as exc_info:
            validate_production_secrets()
        assert "WEBHOOK_SECRET" in str(exc_info.value)

    # Production mode succeeds when all 4 required secrets are set
    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "REQUIRE_AUTH_SECRETS", True), \
         patch.object(settings, "AUTH_SECRET_KEY", "a"), \
         patch.object(settings, "MERCHANT_API_KEY", "b"), \
         patch.object(settings, "WEBHOOK_SECRET", "c"), \
         patch.object(settings, "MCP_API_KEY", "d"):
        validate_production_secrets()


def test_blocker5_lifespan_wires_pubsub_kafka_and_embedded_worker_flag():
    main_src = Path("agentecom/api/main.py").read_text(encoding="utf-8")
    mcp_src = Path("agentecom/mcp/service.py").read_text(encoding="utf-8")
    worker_src = Path("agentecom/search/run_worker.py").read_text(encoding="utf-8")

    for src in (main_src, mcp_src):
        assert "validate_production_secrets" in src
        assert "start_invalidation_listener" in src
        assert "stop_invalidation_listener" in src
        assert "hydrate_embeddings_from_kafka" in src
        assert "start_embeddings_consumer" in src

    assert "RUN_EMBEDDED_WORKER" in main_src
    assert "start_consumers" in worker_src
    assert "start_invalidation_listener" in worker_src
