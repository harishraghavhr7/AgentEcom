"""
Event-Driven Phase 3 — RabbitMQ Reliable Work Queues, Retries, DLQ & Delayed Expiry Tests.

Uses an in-memory async broker override verifying:
1. OutboxRelay publishes persistent confirmed messages (`delivery_mode=2`) to the right exchanges/routing keys/TTLs.
2. Fast Shopify webhook ingestion verifies HMAC and returns `200 {"status": "queued"}` immediately without DB sync.
3. Consumer retry/backoff (`x-retry-count`) routes poison jobs cleanly to DLQ after `max_retries`.
4. Delayed `checkout.expire_due` routed to `checkout.expire.wait.q` -> `checkout.expire.q` releases `reserved_count`.
5. Duplicate RabbitMQ messages are deduplicated via `processed_events`.
6. DLQ replay CLI helper republishes messages back to the primary exchange and decrements DLQ metric.
7. Prometheus `/metrics` exposes `agentecom_rabbitmq_dlq_messages{queue=...}`.
"""

import base64
import datetime
import hashlib
import hmac
import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from agentecom.config import settings
from agentecom.core.checkout import checkout_manager
from agentecom.core.outbox import OutboxRelay, enqueue_outbox_event
from agentecom.core import rabbitmq as rmq
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import CheckoutSession, Inventory, Product, SessionStatus, utcnow_naive
from agentecom.search.worker import AsyncIndexWorker


class _FakeRabbitBroker:
    def __init__(self):
        self.published = []
        self.dlqs = {q: [] for q in rmq.ALL_DLQS}

    async def publish(self, exchange, routing_key, payload, headers, ttl_ms=None, delivery_mode=2):
        rec = {
            "exchange": exchange,
            "routing_key": routing_key,
            "payload": payload,
            "headers": dict(headers),
            "ttl_ms": ttl_ms,
            "delivery_mode": delivery_mode,
        }
        self.published.append(rec)
        if exchange == rmq.EXCHANGE_DLX and routing_key in self.dlqs:
            self.dlqs[routing_key].append(rec)
        return True

    async def replay_dlq(self, dlq_name, target_exchange, target_routing_key, max_messages):
        items = self.dlqs[dlq_name][:max_messages]
        self.dlqs[dlq_name] = self.dlqs[dlq_name][max_messages:]
        for it in items:
            hdrs = dict(it["headers"])
            hdrs["x-retry-count"] = 0
            hdrs["x-replayed-from-dlq"] = dlq_name
            await self.publish(target_exchange, target_routing_key, it["payload"], hdrs)
        return len(items)

    async def get_dlq_counts(self):
        return {k: len(v) for k, v in self.dlqs.items()}


@pytest.fixture
def fake_rabbit(monkeypatch):
    broker = _FakeRabbitBroker()
    rmq.set_rabbitmq_broker_override(broker)
    monkeypatch.setattr(settings, "JOB_QUEUE_BACKEND", "rabbitmq")
    monkeypatch.setattr(settings, "RABBITMQ_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "RABBITMQ_RETRY_BASE_SECONDS", 0.001)
    for q in rmq.ALL_DLQS:
        rmq.set_dlq_metric(q, 0)
    try:
        yield broker
    finally:
        rmq.set_rabbitmq_broker_override(None)


def _shopify_hmac(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")


@pytest.mark.asyncio
async def test_outbox_relay_publishes_persistent_messages_to_rabbitmq(fake_rabbit, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "OUTBOX_RELAY_SINKS", "rabbitmq")
    from sqlalchemy import text
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM outbox_events"))
        enqueue_outbox_event(db, "product", "SKU-R1", "product.created", {"product_id": 1, "sku": "SKU-R1"})
        enqueue_outbox_event(db, "checkout_session", "cs_r1", "checkout.expire_due", {"session_id": "cs_r1", "ttl_seconds": 900})
        enqueue_outbox_event(db, "order", "ORD-R1", "order.confirmed", {"order_number": "ORD-R1"})
        await db.commit()

    relay = OutboxRelay()
    await relay.process_batch()

    assert len(fake_rabbit.published) == 3
    by_rk = {m["routing_key"]: m for m in fake_rabbit.published}

    assert by_rk["product.created"]["exchange"] == rmq.EXCHANGE_JOBS
    assert by_rk["product.created"]["delivery_mode"] == 2
    assert by_rk["checkout.expire_due"]["exchange"] == rmq.EXCHANGE_DELAYS
    assert by_rk["checkout.expire_due"]["ttl_ms"] == 900_000
    assert by_rk["order.confirmed"]["exchange"] == rmq.EXCHANGE_ORDERS


@pytest.mark.asyncio
async def test_shopify_webhook_fast_accept_queues_to_rabbitmq(fake_rabbit, async_client: AsyncClient):
    raw = json.dumps({"id": 42, "title": "Queued Product"}).encode("utf-8")
    sig = _shopify_hmac(raw, settings.SHOPIFY_API_SECRET)
    res = await async_client.post(
        "/webhooks/shopify/products",
        content=raw,
        headers={"Content-Type": "application/json", "X-Shopify-Topic": "products/update", "X-Shopify-Hmac-Sha256": sig},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "queued"
    assert fake_rabbit.published[0]["exchange"] == rmq.EXCHANGE_WEBHOOKS
    assert fake_rabbit.published[0]["routing_key"] == "shopify.products"

    inv_raw = json.dumps({"inventory_item_id": 77, "available": 9}).encode("utf-8")
    inv_sig = _shopify_hmac(inv_raw, settings.SHOPIFY_API_SECRET)
    inv_res = await async_client.post(
        "/webhooks/shopify/inventory",
        content=inv_raw,
        headers={"Content-Type": "application/json", "X-Shopify-Hmac-Sha256": inv_sig},
    )
    assert inv_res.status_code == 200
    assert inv_res.json()["status"] == "queued"
    assert fake_rabbit.published[1]["routing_key"] == "shopify.inventory"


@pytest.mark.asyncio
async def test_consumer_retry_then_dlq_and_replay_cli(fake_rabbit, async_client: AsyncClient):
    async def poison_handler(queue_name, payload, headers):
        raise ValueError("poison payload")

    # retry 0 -> retried (1), retry 1 -> retried (2), retry 2 -> DLQ
    out1 = await rmq.handle_with_retry_and_dlq(rmq.QUEUE_CATALOG_INDEX, {"sku": "BAD"}, {"x-retry-count": 0}, poison_handler, max_retries=2)
    out2 = await rmq.handle_with_retry_and_dlq(rmq.QUEUE_CATALOG_INDEX, {"sku": "BAD"}, {"x-retry-count": 1}, poison_handler, max_retries=2)
    out3 = await rmq.handle_with_retry_and_dlq(rmq.QUEUE_CATALOG_INDEX, {"sku": "BAD"}, {"x-retry-count": 2}, poison_handler, max_retries=2)

    assert out1 == "retried"
    assert out2 == "retried"
    assert out3 == "dlq"
    assert len(fake_rabbit.dlqs[rmq.QUEUE_CATALOG_INDEX_DLQ]) == 1

    # Prometheus /metrics exposes DLQ gauge
    m_res = await async_client.get("/metrics")
    assert f'agentecom_rabbitmq_dlq_messages{{service="agentecom-api",queue="{rmq.QUEUE_CATALOG_INDEX_DLQ}"}} 1' in m_res.text

    # Replay DLQ republishes message back to primary exchange and resets counter
    replayed = await rmq.replay_dlq(rmq.QUEUE_CATALOG_INDEX_DLQ, max_messages=10)
    assert replayed == 1
    assert len(fake_rabbit.dlqs[rmq.QUEUE_CATALOG_INDEX_DLQ]) == 0
    assert rmq.get_dlq_metrics()[rmq.QUEUE_CATALOG_INDEX_DLQ] == 0


@pytest.mark.asyncio
async def test_worker_checkout_expire_queue_and_idempotency(fake_rabbit, test_db_session):
    worker = AsyncIndexWorker()
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        inv.stock_count = 4
        inv.reserved_count = 0
        await db.commit()

    async with AsyncSessionLocal() as db:
        sess, _ = await checkout_manager.create_checkout_session(
            db=db, items=[{"sku": "SKU-4471", "quantity": 2}], idempotency_key=f"rmq_exp_{uuid.uuid4().hex[:6]}"
        )
        sess_id = sess.id

    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_id))).scalar_one()
        s_row.expires_at = utcnow_naive() - datetime.timedelta(seconds=5)
        await db.commit()

    evt_id = str(uuid.uuid4().int & 0x7FFFFFFF)
    body = {"id": int(evt_id), "event_type": "checkout.expire_due", "aggregate_id": sess_id, "payload": {"session_id": sess_id}}
    first = await worker.process_rabbitmq_message(rmq.QUEUE_CHECKOUT_EXPIRE, body, {"x-event-id": evt_id})
    second = await worker.process_rabbitmq_message(rmq.QUEUE_CHECKOUT_EXPIRE, body, {"x-event-id": evt_id})

    assert first is True
    assert second is False  # Duplicate delivery deduplicated by processed_events

    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_id))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        assert s_row.status == SessionStatus.EXPIRED
        assert inv.reserved_count == 0
        assert inv.available_count == 4
