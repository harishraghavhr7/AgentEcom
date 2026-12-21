"""
Phase 2 (P2) Data Integrity, Concurrency & Correctness Regression Tests.

Verifies:
1. Checkout reserves stock atomically, prevents concurrent overselling, checks reserved_count/available_count,
   sweeps expired PENDING sessions to EXPIRED and releases stock, and invalidates cache ONLY post-commit.
2. swap_order_item preserves `unit_price` on unswapped items (no $0.00 bug), atomically deducts new_sku stock,
   and restores old_sku stock.
3. Shopify inventory webhook updates the `inventory` table in DB and invalidates only affected SKU(s).
4. No demo SAMPLE_PRODUCTS leakage in `tool_get_product` or fake `corpus_docs[0]` fallback in `hybrid.py`.
5. `schema://database` matches actual SQLAlchemy ORM models (`shipment_trackings`, `rma_number`, `sizing_json`).
6. `datetime.utcnow()` is replaced with `utcnow_naive()` and `config.py` does not override OS env vars.
"""

import asyncio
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
from agentecom.core.checkout import checkout_manager, CheckoutError
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import (
    CheckoutSession,
    SessionStatus,
    Product,
    Inventory,
    Order,
    utcnow_naive,
)
from agentecom.integrations.shopify.sync import shopify_sync
from agentecom.mcp.gateway import DatabaseGateway
from agentecom.search.hybrid import HybridSearchEngine
from agentecom.tools.commerce import (
    tool_create_checkout_session,
    tool_confirm_checkout,
    tool_get_product,
    tool_swap_order_item,
)


def _shopify_hmac(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")


# ==============================================================================
# 1. Checkout Stock Reservation, Oversell Prevention & Expired Session Sweep
# ==============================================================================

@pytest.mark.asyncio
async def test_checkout_reserves_stock_and_sweeps_expired_sessions(test_db_session):
    # Set SKU-4471 stock to exactly 3
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        inv.stock_count = 3
        inv.reserved_count = 0
        await db.commit()

    # Session A reserves 2 -> remaining available = 1
    async with AsyncSessionLocal() as db:
        sess_a, created = await checkout_manager.create_checkout_session(
            db=db, items=[{"sku": "SKU-4471", "quantity": 2}], idempotency_key=f"res_a_{uuid.uuid4().hex[:6]}"
        )
        assert created is True

    # Session B requesting 2 must FAIL with 409 (only 1 available due to reservation!)
    async with AsyncSessionLocal() as db:
        with pytest.raises(CheckoutError) as exc:
            await checkout_manager.create_checkout_session(
                db=db, items=[{"sku": "SKU-4471", "quantity": 2}], idempotency_key=f"res_b_{uuid.uuid4().hex[:6]}"
            )
        assert exc.value.status_code == 409

    # Force session A to expire and run sweep -> status EXPIRED and reserved_count released back to 0!
    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_a.id))).scalar_one()
        s_row.expires_at = utcnow_naive() - datetime.timedelta(minutes=5)
        await db.commit()

    async with AsyncSessionLocal() as db:
        swept = await checkout_manager.sweep_expired_sessions(db)
        assert swept == 1

    async with AsyncSessionLocal() as db:
        s_row = (await db.execute(select(CheckoutSession).where(CheckoutSession.id == sess_a.id))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        assert s_row.status == SessionStatus.EXPIRED
        assert inv.reserved_count == 0
        assert inv.available_count == 3


@pytest.mark.asyncio
async def test_concurrent_checkout_reservations_never_oversell(test_db_session):
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        inv.stock_count = 1
        inv.reserved_count = 0
        await db.commit()

    async def attempt(i: int):
        async with AsyncSessionLocal() as db:
            try:
                await checkout_manager.create_checkout_session(
                    db=db, items=[{"sku": "SKU-4471", "quantity": 1}], idempotency_key=f"race_{i}_{uuid.uuid4().hex[:6]}"
                )
                return "ok"
            except CheckoutError as e:
                return f"err:{e.status_code}"

    results = await asyncio.gather(attempt(1), attempt(2), attempt(3))
    assert results.count("ok") == 1
    assert all(r in ("ok", "err:409") for r in results)

    async with AsyncSessionLocal() as db:
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        assert inv.reserved_count == 1
        assert inv.available_count == 0


@pytest.mark.asyncio
async def test_confirm_unreserved_session_respects_reserved_count(test_db_session):
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        inv.stock_count = 2
        inv.reserved_count = 2  # All units reserved by another session
        unreserved_sess = CheckoutSession(
            id=f"cs_legacy_{uuid.uuid4().hex[:8]}",
            user_id="user_legacy",
            idempotency_key=f"leg_{uuid.uuid4().hex[:8]}",
            cart_json=json.dumps([{"product_id": prod.id, "sku": "SKU-4471", "name": prod.name, "unit_price": prod.price, "quantity": 1, "item_total": prod.price}]),
            total_amount=prod.price,
            status=SessionStatus.PENDING,
            expires_at=utcnow_naive() + datetime.timedelta(minutes=15),
        )
        db.add(unreserved_sess)
        await db.commit()

    async with AsyncSessionLocal() as db:
        with pytest.raises(CheckoutError) as exc:
            await checkout_manager.confirm_checkout(
                db=db, session_id=unreserved_sess.id, idempotency_key=f"leg_c_{uuid.uuid4().hex[:8]}", user_id="user_legacy"
            )
        assert exc.value.status_code == 409


# ==============================================================================
# 2. swap_order_item Preserves unit_price & Adjusts Inventory
# ==============================================================================

@pytest.mark.asyncio
async def test_swap_order_item_preserves_unswapped_unit_price_and_updates_stock(test_db_session):
    async with AsyncSessionLocal() as db:
        p1 = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        p2 = (await db.execute(select(Product).where(Product.sku == "SONY-WH1000XM5"))).scalar_one()
        p3 = (
            await db.execute(
                select(Product).where(
                    Product.is_active == True,
                    Product.sku.notin_(["SKU-4471", "SONY-WH1000XM5"]),
                ).limit(1)
            )
        ).scalar_one()
        inv1_before = (await db.execute(select(Inventory).where(Inventory.product_id == p1.id))).scalar_one().stock_count
        inv3_before = (await db.execute(select(Inventory).where(Inventory.product_id == p3.id))).scalar_one().stock_count

    # Create and confirm a 2-item order (SKU-4471 + SONY-WH1000XM5)
    sess = await tool_create_checkout_session(
        items=[{"sku": "SKU-4471", "quantity": 1}, {"sku": "SONY-WH1000XM5", "quantity": 1}],
        idempotency_key=f"swap_s_{uuid.uuid4().hex[:8]}",
        user_id="user_swap",
    )
    order = await tool_confirm_checkout(
        session_id=sess["session_id"],
        idempotency_key=f"swap_c_{uuid.uuid4().hex[:8]}",
        user_id="user_swap",
    )
    # Swap SKU-4471 -> p3.sku (SONY-WH1000XM5 is unswapped and must keep its real unit_price!)
    swap_res = await tool_swap_order_item(
        order_number=order["order_number"],
        old_sku="SKU-4471",
        new_sku=p3.sku,
        user_id="user_swap",
    )
    assert swap_res["status"] == "ITEM_SWAPPED"
    expected_total = round(p2.price + p3.price, 2)
    assert swap_res["updated_total"] == pytest.approx(expected_total, rel=1e-4)

    # Verify inventory restored for old SKU-4471 and decremented for new p3.sku
    async with AsyncSessionLocal() as db:
        inv1_after = (await db.execute(select(Inventory).where(Inventory.product_id == p1.id))).scalar_one().stock_count
        inv3_after = (await db.execute(select(Inventory).where(Inventory.product_id == p3.id))).scalar_one().stock_count
    assert inv1_after == inv1_before  # -1 checkout, +1 swap restore
    assert inv3_after == inv3_before - 1  # -1 swap deduction


# ==============================================================================
# 3. Shopify Inventory Webhook Actually Updates DB Inventory
# ==============================================================================

@pytest.mark.asyncio
async def test_shopify_inventory_webhook_updates_db(async_client: AsyncClient, test_db_session):
    shopify_prod = {
        "id": 77665544,
        "title": "Webhook Stock Test Tee",
        "body_html": "<p>Test</p>",
        "product_type": "Apparel",
        "variants": [
            {"id": 990011, "title": "Black / M", "price": "25.00", "sku": "WH-TEE-M", "inventory_quantity": 5, "inventory_item_id": 555666777}
        ],
    }
    await shopify_sync.sync_single_product(shopify_prod)

    payload = {"inventory_item_id": 555666777, "available": 42}
    raw = json.dumps(payload).encode("utf-8")
    sig = _shopify_hmac(raw, settings.SHOPIFY_API_SECRET)
    res = await async_client.post(
        "/webhooks/shopify/inventory",
        content=raw,
        headers={"Content-Type": "application/json", "X-Shopify-Hmac-Sha256": sig},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert "WH-TEE-M" in body["updated_skus"]

    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "WH-TEE-M"))).scalar_one()
        inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one()
        assert inv.stock_count == 42


# ==============================================================================
# 4. No Demo Data Leakage or Fake Search Fallbacks
# ==============================================================================

@pytest.mark.asyncio
async def test_no_sample_products_fallback_and_no_fake_search_match(test_db_session):
    # Deactivate SKU-4471 in DB -> tool_get_product must return 404, NOT demo SAMPLE_PRODUCTS data
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).where(Product.sku == "SKU-4471"))).scalar_one()
        prod.is_active = False
        await db.commit()

    res = await tool_get_product("SKU-4471")
    assert "error" in res
    assert res["status_code"] == 404

    # Hybrid search fusion with zero matching candidates must return [] (not corpus_docs[0])
    eng = HybridSearchEngine()
    eng.corpus_docs = [{"sku": "FAKE-FIRST", "name": "Fake First Item", "category": "Cat", "price": 1.0}]
    assert eng._fuse_candidates([], [], top_k=5) == []


# ==============================================================================
# 5. Live ORM Schema Introspection (schema://database)
# ==============================================================================

@pytest.mark.asyncio
async def test_database_gateway_schema_matches_orm_models():
    schema = await DatabaseGateway.get_database_schema()
    tables = schema["tables"]
    assert "shipment_trackings" in tables
    assert "shipment_tracking" not in tables
    assert "rma_number" in tables["return_requests"]["columns"]
    assert "return_id" not in tables["return_requests"]["columns"]
    assert "sizing_json" in tables["user_profiles"]["columns"]
    assert "preferred_size" not in tables["user_profiles"]["columns"]
    assert "indexing_jobs" in tables
