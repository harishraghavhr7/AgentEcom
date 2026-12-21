"""
Event-Driven Phase 1 — Transactional Outbox Pattern Regression Tests.

Verifies:
1. Rollback leaves ZERO outbox rows (atomicity with domain transaction).
2. Commit persists domain rows + outbox events atomically across merchant, checkout, commerce, webhooks, and sync.
3. OutboxRelay retries failed deliveries with exponential backoff and transitions to DEAD after max_attempts.
4. Consumer idempotency via `processed_events` executes handlers exactly once on duplicate delivery.
5. `webhooks.py` `products/delete` does NOT invalidate cache before `db.commit()`.
6. Delayed `checkout.expire_due` outbox event expires session and releases `reserved_count`.
7. Schema migration `0002_outbox_events` is applied and tracked in `schema_migrations`.
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from agentecom.config import settings
from agentecom.core.cache import cache
from agentecom.core.checkout import checkout_manager
from agentecom.core.outbox import (
    OutboxRelay,
    enqueue_outbox_event,
    execute_idempotent,
)
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import (
    CheckoutSession,
    Inventory,
    OutboxEvent,
    OutboxStatus,
    ProcessedEvent,
    Product,
    SessionStatus,
    utcnow_naive,
)
from agentecom.integrations.shopify.sync import shopify_sync
from agentecom.services.merchant import merchant_service, ProductCreateSchema, ProductUpdateSchema
from agentecom.tools.commerce import (
    tool_cancel_order,
    tool_confirm_checkout,
    tool_create_checkout_session,
    tool_create_return_request,
    tool_swap_order_item,
    tool_track_shipment,
    tool_update_user_profile,
)


def _shopify_hmac(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")


@pytest.mark.asyncio
async def test_outbox_migration_registered(test_db_session):
    async with AsyncSessionLocal() as db:
        revs = (await db.execute(text("SELECT revision FROM schema_migrations"))).scalars().all()
    assert "0002_outbox_events" in revs
    assert os.path.exists("migrations/versions/0002_outbox_events.py")


@pytest.mark.asyncio
async def test_outbox_rollback_leaves_zero_rows(test_db_session):
    agg_id = f"ROLLBACK-{uuid.uuid4().hex[:6]}"
    async with AsyncSessionLocal() as db:
        enqueue_outbox_event(db, "product", agg_id, "product.created", {"sku": agg_id})
        await db.rollback()

    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == agg_id))).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_merchant_lifecycle_emits_atomic_outbox_events(test_db_session):
    sku = f"SKU-OBX-{uuid.uuid4().hex[:6].upper()}"
    await merchant_service.add_product(
        ProductCreateSchema(sku=sku, name="Outbox Test Lamp", category="Home", price=39.99, stock=10)
    )
    await merchant_service.update_product(sku, ProductUpdateSchema(price=44.99, category="Lighting"))
    await merchant_service.update_stock(sku, quantity=25, mode="set", reason="restock")
    await merchant_service.delete_product(sku, soft_delete=True)

    async with AsyncSessionLocal() as db:
        events = (
            await db.execute(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == sku).order_by(OutboxEvent.id.asc())
            )
        ).scalars().all()
    types = [e.event_type for e in events]
    assert "product.created" in types
    assert "product.updated" in types
    assert "inventory.updated" in types
    assert "product.deleted" in types
    assert types.count("cache.invalidate") >= 4


@pytest.mark.asyncio
async def test_checkout_and_post_purchase_emit_outbox_events(test_db_session):
    async with AsyncSessionLocal() as db:
        alt = (
            await db.execute(select(Product).where(Product.is_active == True, Product.sku != "SKU-4471").limit(1))
        ).scalar_one()

    # 1. Create checkout session -> emits checkout.created + delayed checkout.expire_due
    sess = await tool_create_checkout_session(
        items=[{"sku": "SKU-4471", "quantity": 1}],
        idempotency_key=f"obx_s_{uuid.uuid4().hex[:6]}",
        ttl_minutes=15,
        user_id="user_obx",
    )
    s_id = sess["session_id"]

    # 2. Confirm -> order.confirmed
    order = await tool_confirm_checkout(
        session_id=s_id,
        idempotency_key=f"obx_c_{uuid.uuid4().hex[:6]}",
        user_id="user_obx",
    )
    ord_num = order["order_number"]

    # 3. Swap -> order.item_swapped
    await tool_swap_order_item(ord_num, "SKU-4471", alt.sku, user_id="user_obx")
    # 4. Return (out of policy) -> return.pending_manager_review
    rma_res = await tool_create_return_request(ord_num, alt.sku, "Late return", days_since_order=45, user_id="user_obx")
    # 5. Track -> shipment.updated
    await tool_track_shipment(ord_num, user_id="user_obx")
    # 6. Cancel -> order.cancelled
    await tool_cancel_order(ord_num, user_id="user_obx")
    # 7. Persona update -> user.persona_updated
    await tool_update_user_profile("user_obx", {"sizing": {"shirt": "M"}})

    async with AsyncSessionLocal() as db:
        all_events = (await db.execute(select(OutboxEvent))).scalars().all()
    all_types = {e.event_type for e in all_events}
    assert "checkout.created" in all_types
    assert "checkout.expire_due" in all_types
    assert "order.confirmed" in all_types
    assert "order.item_swapped" in all_types
    assert "return.pending_manager_review" in all_types
    assert "shipment.updated" in all_types
    assert "order.cancelled" in all_types
    assert "user.persona_updated" in all_types
    assert rma_res["is_out_of_policy"] is True


@pytest.mark.asyncio
async def test_relay_retries_with_backoff_and_marks_dead(test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "OUTBOX_RELAY_SINKS", "failing_sink")
    relay = OutboxRelay(max_attempts=3, batch_size=10, base_backoff_seconds=0.01)

    async def always_fail(event):
        raise RuntimeError("broker down")

    relay.register_sink("failing_sink", always_fail)

    agg_id = f"DEAD-{uuid.uuid4().hex[:6]}"
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM processed_events"))
        await db.execute(text("DELETE FROM outbox_events"))
        ev = enqueue_outbox_event(db, "test", agg_id, "test.boom", {"x": 1})
        await db.commit()
        await db.refresh(ev)
        ev_id = ev.id

    # Attempt 1 -> stays PENDING with attempts=1 and future available_at
    await relay.process_batch()
    async with AsyncSessionLocal() as db:
        row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == ev_id))).scalar_one()
        assert row.status == OutboxStatus.PENDING
        assert row.attempts == 1
        assert "broker down" in (row.last_error or "")
        # Fast-forward backoff window
        row.available_at = utcnow_naive() - datetime.timedelta(seconds=1)
        await db.commit()

    # Attempt 2 -> still PENDING
    await relay.process_batch()
    async with AsyncSessionLocal() as db:
        row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == ev_id))).scalar_one()
        assert row.status == OutboxStatus.PENDING
        assert row.attempts == 2
        row.available_at = utcnow_naive() - datetime.timedelta(seconds=1)
        await db.commit()

    # Attempt 3 -> hits max_attempts=3 -> transitions to DEAD
    await relay.process_batch()
    async with AsyncSessionLocal() as db:
        row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == ev_id))).scalar_one()
        assert row.status == OutboxStatus.DEAD
        assert row.attempts == 3


@pytest.mark.asyncio
async def test_consumer_idempotency_via_processed_events(test_db_session):
    run_count = 0
    evt_id = uuid.uuid4().int & 0x7FFFFFFF

    async def handler():
        nonlocal run_count
        run_count += 1

    first = await execute_idempotent("email_sender", event_id=evt_id, handler=handler)
    second = await execute_idempotent("email_sender", event_id=evt_id, handler=handler)
    assert first is True
    assert second is False
    assert run_count == 1

    # Independent consumer group still runs once
    other_group = await execute_idempotent("analytics_writer", event_id=evt_id, handler=handler)
    assert other_group is True
    assert run_count == 2


@pytest.mark.asyncio
async def test_shopify_delete_webhook_invalidates_only_post_commit(async_client: AsyncClient, test_db_session):
    shopify_prod = {
        "id": 123456789,
        "title": "Delete Order Test Hoodie",
        "body_html": "<p>Test</p>",
        "product_type": "Apparel",
        "variants": [
            {"id": 987654321, "title": "Default Title", "price": "55.00", "sku": "DEL-OBX-1", "inventory_quantity": 4}
        ],
    }
    await shopify_sync.sync_single_product(shopify_prod)

    call_order = []
    orig_commit = None

    from sqlalchemy.ext.asyncio import AsyncSession
    orig_commit = AsyncSession.commit
    orig_invalidate = cache.invalidate_sku

    async def tracked_commit(self):
        call_order.append("commit")
        return await orig_commit(self)

    async def tracked_invalidate(sku):
        if sku == "DEL-OBX-1":
            call_order.append("invalidate")
        return await orig_invalidate(sku)

    raw = json.dumps({"id": 123456789}).encode("utf-8")
    sig = _shopify_hmac(raw, settings.SHOPIFY_API_SECRET)
    with patch.object(AsyncSession, "commit", tracked_commit), \
         patch.object(cache, "invalidate_sku", tracked_invalidate), \
         patch.object(shopify_sync, "reload_hybrid_index", return_value=0):
        res = await async_client.post(
            "/webhooks/shopify/products",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Shopify-Topic": "products/delete",
                "X-Shopify-Hmac-Sha256": sig,
            },
        )
    assert res.status_code == 200
    assert "commit" in call_order and "invalidate" in call_order
    # Every cache invalidation must occur strictly AFTER commit
    assert call_order.index("commit") < call_order.index("invalidate")

    async with AsyncSessionLocal() as db:
        del_events = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == "DEL-OBX-1",
                    OutboxEvent.event_type == "product.deleted",
                )
            )
        ).scalars().all()
    assert len(del_events) == 1


@pytest.mark.asyncio
async def test_delayed_checkout_expire_due_outbox_event_releases_stock(test_db_session):
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM processed_events"))
        await db.execute(text("DELETE FROM outbox_events"))
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        inv.stock_count = 5
        inv.reserved_count = 0
        await db.commit()

    async with AsyncSessionLocal() as db:
        sess, _ = await checkout_manager.create_checkout_session(
            db=db, items=[{"sku": "SKU-4471", "quantity": 2}], idempotency_key=f"dly_{uuid.uuid4().hex[:6]}", ttl_minutes=15
        )
        sess_id = sess.id

    # Move both session expiry and delayed outbox row into the past
    past = utcnow_naive() - datetime.timedelta(minutes=1)
    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_id))).scalar_one()
        s_row.expires_at = past
        ev_row = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == sess_id,
                    OutboxEvent.event_type == "checkout.expire_due",
                )
            )
        ).scalar_one()
        ev_row.available_at = past
        await db.commit()

    relay = OutboxRelay()
    await relay.process_batch()

    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_id))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        assert s_row.status == SessionStatus.EXPIRED
        assert inv.reserved_count == 0
        assert inv.available_count == 5
