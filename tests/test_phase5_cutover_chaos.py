"""
Phase 5 — Cutover, Hardening, Housekeeping, Observability & Chaos Drill Verification Tests.

Covers:
1. Kill worker mid-batch → zero lost INDEX_PRODUCT jobs & idempotent reprocessing.
2. Restart/drop Redis → graceful L1 fallback + /readyz 503 when hard dep (200 degraded when soft).
3. Drop RabbitMQ during checkout → outbox_events buffers order.confirmed and drains on recovery.
4. Simulate duplicate event replay → processed_events prevents double emails/refunds/stock deductions.
5. Outbox housekeeping purges only aged PUBLISHED outbox rows & aged processed_events rows.
6. Prometheus /metrics exports all Phase 5 gauges.
7. Legacy polling table retirement migration (0003) chains cleanly from 0002 and drops/restores all 3 tables.
"""

import datetime
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from agentecom.api.main import app
from agentecom.config import settings
from agentecom.core.cache import RedisAgentCache
from agentecom.core.kafka_producer import set_kafka_consumer_lag
from agentecom.core.observability import check_readiness, metrics_registry
from agentecom.core.outbox import (
    OutboxRelay,
    enqueue_outbox_event,
    execute_idempotent,
    reclaim_stale_processing_events,
    run_outbox_housekeeping,
)
from agentecom.core.rabbitmq import set_rabbitmq_broker_override
from agentecom.core.redis_client import (
    record_redis_cache_outcome,
    record_redis_latency,
    set_redis_client_override,
)
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import OutboxEvent, OutboxStatus, ProcessedEvent, utcnow_naive


class _BrokenRedis:
    """Simulates a Redis outage/restart raising ConnectionError on all operations."""

    async def ping(self):
        raise ConnectionError("Redis connection refused")

    async def get(self, key: str):
        raise ConnectionError("Redis connection refused")

    async def smembers(self, key: str):
        raise ConnectionError("Redis connection refused")


@pytest.mark.asyncio
async def test_kill_worker_mid_batch_recovers_zero_lost_jobs_and_idempotent():
    """Chaos Drill 1: worker crashes mid-batch leaving PROCESSING row → reclaimed & processed once."""
    async with AsyncSessionLocal() as db:
        await db.execute(delete(OutboxEvent))
        await db.execute(delete(ProcessedEvent))
        await db.commit()

        evt = enqueue_outbox_event(
            db, "product", "SKU-CRASH-1", "product.created", {"product_id": 77, "sku": "SKU-CRASH-1"}
        )
        await db.commit()
        await db.refresh(evt)
        event_id = evt.id

        # Simulate worker claiming row and dying mid-batch 10 minutes ago
        evt.status = OutboxStatus.PROCESSING
        evt.attempts = 1
        evt.available_at = utcnow_naive() - datetime.timedelta(seconds=600)
        await db.commit()

    # Reclaim stale PROCESSING rows back to PENDING
    reclaimed = await reclaim_stale_processing_events(stale_after_seconds=300)
    assert reclaimed == 1

    # Reprocess via relay + idempotent consumer twice to simulate duplicate replay after restart
    indexed_skus = []

    async def _local_index_sink(event: dict) -> None:
        async def _handler():
            indexed_skus.append(event["payload"]["sku"])

        await execute_idempotent("chaos_index_worker", event["id"], _handler)

    relay = OutboxRelay(batch_size=10)
    relay.register_sink("chaos_idx", _local_index_sink)
    with patch.object(settings, "OUTBOX_RELAY_SINKS", "chaos_idx"):
        assert await relay.process_batch() == 1

    # Replay same event directly to verify idempotency ledger blocks double execution
    await _local_index_sink({"id": event_id, "payload": {"sku": "SKU-CRASH-1"}})
    assert indexed_skus == ["SKU-CRASH-1"]

    async with AsyncSessionLocal() as db:
        row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == event_id))).scalar_one()
        assert row.status == OutboxStatus.PUBLISHED


@pytest.mark.asyncio
async def test_redis_restart_graceful_degradation_and_readyz_503():
    """Chaos Drill 2: Redis failure degrades cache to L1 and triggers /readyz 503 if hard dependency."""
    broken = _BrokenRedis()
    set_redis_client_override(broken)
    try:
        cache_inst = RedisAgentCache()
        with patch.object(settings, "CACHE_BACKEND", "redis"):
            # Must not crash — falls back cleanly to L1 memory
            await cache_inst.set("chaos:key", {"ok": True}, ttl_seconds=60)
            val = await cache_inst.get("chaos:key")
            assert val == {"ok": True}

        # Hard dependency: /readyz returns 503
        with patch.object(settings, "REDIS_REQUIRED_FOR_READY", True):
            ready, checks = await check_readiness()
            assert ready is False
            assert checks["redis"]["ok"] is False

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/readyz")
                assert resp.status_code == 503

        # Soft dependency: remains ready while reporting redis.ok = False
        with patch.object(settings, "REDIS_REQUIRED_FOR_READY", False):
            ready_soft, checks_soft = await check_readiness()
            assert ready_soft is True
            assert checks_soft["redis"]["ok"] is False
    finally:
        set_redis_client_override(None)


@pytest.mark.asyncio
async def test_rabbitmq_outage_buffers_order_confirmed_and_drains_on_recovery():
    """Chaos Drill 3: RabbitMQ outage leaves order.confirmed buffered in outbox_events, then drains."""
    async with AsyncSessionLocal() as db:
        await db.execute(delete(OutboxEvent))
        await db.execute(delete(ProcessedEvent))
        await db.commit()

        evt = enqueue_outbox_event(
            db, "order", "ORD-CHAOS-1", "order.confirmed", {"order_number": "ORD-CHAOS-1", "total": 149.5}
        )
        await db.commit()
        await db.refresh(evt)
        event_id = evt.id

    delivered = []

    class _DownBroker:
        async def publish(self, exchange: str, routing_key: str, payload: dict, **kwargs) -> bool:
            raise ConnectionError("RabbitMQ broker unreachable")

    class _RecoveredBroker:
        async def publish(self, exchange: str, routing_key: str, payload: dict, **kwargs) -> bool:
            delivered.append((exchange, routing_key, payload["event_type"]))
            return True

    relay = OutboxRelay(batch_size=10, base_backoff_seconds=0.0, max_attempts=5)
    try:
        # Broker DOWN: event remains buffered as PENDING with error recorded
        set_rabbitmq_broker_override(_DownBroker())
        with patch.object(settings, "OUTBOX_RELAY_SINKS", "rabbitmq"), \
             patch.object(settings, "JOB_QUEUE_BACKEND", "rabbitmq"):
            assert await relay.process_batch() == 1

        async with AsyncSessionLocal() as db:
            row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == event_id))).scalar_one()
            assert row.status == OutboxStatus.PENDING
            assert row.attempts == 1
            assert "ConnectionError" in (row.last_error or "")
            # Make immediately due for recovery drill
            row.available_at = utcnow_naive() - datetime.timedelta(seconds=1)
            await db.commit()

        # Broker RECOVERED: drains automatically and marks PUBLISHED
        set_rabbitmq_broker_override(_RecoveredBroker())
        with patch.object(settings, "OUTBOX_RELAY_SINKS", "rabbitmq"), \
             patch.object(settings, "JOB_QUEUE_BACKEND", "rabbitmq"):
            assert await relay.process_batch() == 1

        assert len(delivered) == 1
        assert delivered[0][2] == "order.confirmed"
        async with AsyncSessionLocal() as db:
            row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == event_id))).scalar_one()
            assert row.status == OutboxStatus.PUBLISHED
    finally:
        set_rabbitmq_broker_override(None)


@pytest.mark.asyncio
async def test_duplicate_event_replay_prevented_by_processed_events():
    """Chaos Drill 4: replaying duplicate events never double-sends emails, refunds, or stock deductions."""
    async with AsyncSessionLocal() as db:
        await db.execute(delete(ProcessedEvent))
        await db.commit()

    side_effects = {"emails": 0, "refunds": 0, "stock_deductions": 0}

    async def _send_receipt():
        side_effects["emails"] += 1

    async def _issue_refund():
        side_effects["refunds"] += 1

    async def _deduct_stock():
        side_effects["stock_deductions"] += 1

    for _ in range(3):
        await execute_idempotent("notify_consumer", 5001, _send_receipt)
        await execute_idempotent("refund_consumer", 5002, _issue_refund)
        await execute_idempotent("inventory_consumer", 5003, _deduct_stock)

    assert side_effects == {"emails": 1, "refunds": 1, "stock_deductions": 1}


@pytest.mark.asyncio
async def test_outbox_housekeeping_purges_only_old_published_and_processed():
    now = utcnow_naive()
    old = now - datetime.timedelta(days=10)
    very_old = now - datetime.timedelta(days=40)
    recent = now - datetime.timedelta(days=1)

    async with AsyncSessionLocal() as db:
        await db.execute(delete(OutboxEvent))
        await db.execute(delete(ProcessedEvent))
        await db.commit()

        db.add_all([
            OutboxEvent(aggregate_type="o", aggregate_id="old_pub", event_type="e", payload_json="{}", status=OutboxStatus.PUBLISHED, created_at=old, published_at=old, available_at=old),
            OutboxEvent(aggregate_type="o", aggregate_id="rec_pub", event_type="e", payload_json="{}", status=OutboxStatus.PUBLISHED, created_at=recent, published_at=recent, available_at=recent),
            OutboxEvent(aggregate_type="o", aggregate_id="old_pen", event_type="e", payload_json="{}", status=OutboxStatus.PENDING, created_at=old, available_at=old),
            OutboxEvent(aggregate_type="o", aggregate_id="old_dead", event_type="e", payload_json="{}", status=OutboxStatus.DEAD, created_at=old, available_at=old),
        ])
        db.add_all([
            ProcessedEvent(consumer_name="c", event_id=1, processed_at=very_old),
            ProcessedEvent(consumer_name="c", event_id=2, processed_at=recent),
        ])
        await db.commit()

    dry = await run_outbox_housekeeping(outbox_retention_days=7, processed_retention_days=30, dry_run=True)
    assert dry == {"outbox_deleted": 1, "processed_deleted": 1, "dry_run": 1}

    real = await run_outbox_housekeeping(outbox_retention_days=7, processed_retention_days=30, dry_run=False)
    assert real == {"outbox_deleted": 1, "processed_deleted": 1, "dry_run": 0}

    async with AsyncSessionLocal() as db:
        remaining_ob = {r.aggregate_id for r in (await db.execute(select(OutboxEvent))).scalars().all()}
        remaining_pe = {r.event_id for r in (await db.execute(select(ProcessedEvent))).scalars().all()}
    assert remaining_ob == {"rec_pub", "old_pen", "old_dead"}
    assert remaining_pe == {2}


@pytest.mark.asyncio
async def test_phase5_prometheus_metrics_exposed():
    async with AsyncSessionLocal() as db:
        await db.execute(delete(OutboxEvent))
        await db.commit()
        old = utcnow_naive() - datetime.timedelta(seconds=120)
        db.add(
            OutboxEvent(
                aggregate_type="product",
                aggregate_id="SKU-M1",
                event_type="product.created",
                payload_json="{}",
                status=OutboxStatus.PENDING,
                created_at=old,
                available_at=old,
            )
        )
        await db.commit()

    await OutboxRelay().get_metrics()
    set_kafka_consumer_lag("orders.events", "erp_sync", 42)
    record_redis_latency(3.75)
    record_redis_cache_outcome(True)
    record_redis_cache_outcome(True)
    record_redis_cache_outcome(False)

    rendered = metrics_registry.render_prometheus("agentecom-test")
    assert "agentecom_outbox_pending_count" in rendered
    assert "agentecom_outbox_oldest_pending_age_seconds" in rendered
    assert "agentecom_rabbitmq_dlq_messages" in rendered
    assert 'agentecom_kafka_consumer_lag{service="agentecom-test",topic="orders.events",group="erp_sync"} 42' in rendered
    assert "agentecom_redis_latency_ms" in rendered
    assert "agentecom_redis_hit_ratio" in rendered


def test_legacy_polling_tables_retirement_migration_valid():
    mig_path = Path("migrations/versions/0003_retire_legacy_polling_tables.py")
    assert mig_path.exists()
    content = mig_path.read_text(encoding="utf-8")
    assert 'revision = "0003_retire_legacy_polling_tables"' in content
    assert 'down_revision = "0002_outbox_events"' in content
    assert "def upgrade()" in content
    assert "def downgrade()" in content
    assert "CacheInvalidationEvent" in content
    assert "MCPSSEMessage" in content
    assert "IndexingJob" in content
    assert Path("ops/prometheus_alerts.yml").exists()
    assert Path("ops/grafana_dashboard.json").exists()
    json.loads(Path("ops/grafana_dashboard.json").read_text(encoding="utf-8"))
