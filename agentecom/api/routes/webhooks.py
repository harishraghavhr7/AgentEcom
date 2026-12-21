from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request, Header
from pydantic import BaseModel, Field
import json
import logging
from typing import Dict, Any, Optional

from agentecom.core.auth import require_webhook_auth, require_webhook_or_merchant
from agentecom.core.cache import cache
from agentecom.core.outbox import enqueue_outbox_event
from agentecom.search.worker import index_worker
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import Product, Inventory
from agentecom.config import settings
from agentecom.integrations.shopify.client import verify_shopify_webhook_hmac
from agentecom.integrations.shopify.sync import shopify_sync
from sqlalchemy import select

logger = logging.getLogger("agentecom.webhooks")
router = APIRouter(prefix="/webhooks", tags=["Merchant Webhook Sync"])

class WebhookEvent(BaseModel):
    event_type: str = Field(..., description="e.g. 'product.updated', 'product.created', 'stock.adjusted', 'catalog.reindex'")
    sku: Optional[str] = None
    product_id: Optional[int] = None
    category_id: Optional[str] = None
    payload: Optional[Dict[str, Any]] = None

@router.post("/merchant-sync", dependencies=[Depends(require_webhook_auth)])
async def merchant_sync_webhook(event: WebhookEvent, background_tasks: BackgroundTasks):
    """
    Generic webhook endpoint for Merchant DB sync.
    Invalidates cache surgically and triggers decoupled async indexing
    instead of blocking the caller or forcing polling.
    """
    invalidated_keys = 0

    if event.event_type == "product.updated":
        if event.sku:
            invalidated_keys = await cache.invalidate_sku(event.sku)
        
        # Enqueue background re-embedding off-request-thread
        if event.product_id:
            await index_worker.enqueue_job("INDEX_PRODUCT", {"product_id": event.product_id})
        elif event.sku:
            async with AsyncSessionLocal() as session:
                stmt = select(Product).where(Product.sku == event.sku)
                res = await session.execute(stmt)
                p = res.scalar_one_or_none()
                if p:
                    await index_worker.enqueue_job("INDEX_PRODUCT", {"product_id": p.id})

    elif event.event_type == "product.created":
        if event.product_id:
            await index_worker.enqueue_job("INDEX_PRODUCT", {"product_id": event.product_id})
        await cache.invalidate_by_tag("search_results")

    elif event.event_type == "stock.adjusted":
        # Price or stock changed -> surgically invalidate SKU cache immediately
        if event.sku:
            invalidated_keys = await cache.invalidate_sku(event.sku)

    elif event.event_type == "catalog.reindex":
        await index_worker.enqueue_job("REINDEX_ALL", {})
        invalidated_keys = await cache.clear()

    return {
        "status": "received",
        "event_type": event.event_type,
        "sku": event.sku,
        "cache_keys_invalidated": invalidated_keys,
        "async_worker_enqueued": True
    }


# ==============================================================================
# Native Shopify Webhook Endpoints
# ==============================================================================

async def _verify_shopify_request(request: Request, hmac_header: Optional[str]) -> bytes:
    """Read raw body and verify Shopify HMAC signature (fail-closed if secret is unset)."""
    body = await request.body()
    secret = settings.SHOPIFY_API_SECRET
    if not secret:
        logger.error("Rejected Shopify webhook: SHOPIFY_API_SECRET is not configured.")
        raise HTTPException(
            status_code=503,
            detail="Shopify webhook verification secret is not configured."
        )
    if not hmac_header or not verify_shopify_webhook_hmac(body, hmac_header, secret):
        from agentecom.core.kafka_producer import TOPIC_SECURITY_AUDIT, emit_telemetry_event

        client_ip = request.client.host if request.client else "unknown"
        await emit_telemetry_event(
            topic=TOPIC_SECURITY_AUDIT,
            partition_key=client_ip,
            event_type="security.invalid_hmac",
            aggregate_id=client_ip,
            payload={"client_ip": client_ip, "reason": "Invalid Shopify HMAC signature"},
        )
        logger.warning("Rejected Shopify webhook with invalid HMAC signature.")
        raise HTTPException(status_code=401, detail="Invalid Shopify HMAC signature")
    return body


@router.post("/shopify/products")
async def shopify_products_webhook(
    request: Request,
    x_shopify_hmac_sha256: Optional[str] = Header(None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_topic: Optional[str] = Header(None, alias="X-Shopify-Topic"),
    x_shopify_shop_domain: Optional[str] = Header(None, alias="X-Shopify-Shop-Domain")
):
    """
    Receives real-time product updates from Shopify (products/create, products/update, products/delete).
    Syncs variants, price, description, and stock into AgentEcom Hybrid Search index.
    """
    raw_body = await _verify_shopify_request(request, x_shopify_hmac_sha256)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed JSON body")

    topic = x_shopify_topic or "products/update"
    logger.info(f"Received Shopify product webhook: topic={topic}, shop={x_shopify_shop_domain}")

    # Fast webhook ingestion path: enqueue verified raw event to RabbitMQ and return 200 immediately
    from agentecom.core.rabbitmq import is_rabbitmq_enabled, publish_message, EXCHANGE_WEBHOOKS
    if is_rabbitmq_enabled():
        queued = await publish_message(
            exchange_name=EXCHANGE_WEBHOOKS,
            routing_key="shopify.products",
            payload={"topic": topic, "shop_domain": x_shopify_shop_domain, "payload": payload},
            headers={"x-original-routing-key": "shopify.products", "x-shopify-topic": topic},
        )
        if queued:
            return {"status": "queued", "topic": topic, "product_id": payload.get("id")}

    if topic in ["products/create", "products/update"]:
        affected_skus = await shopify_sync.sync_single_product(payload)
        return {
            "status": "success",
            "topic": topic,
            "product_id": payload.get("id"),
            "affected_skus": affected_skus
        }
    elif topic == "products/delete":
        prod_id = payload.get("id")
        deleted_skus = []
        # Soft-deactivate product + write transactional outbox event in SAME commit
        # (Fixes pre-commit cache.invalidate_sku bug!)
        async with AsyncSessionLocal() as db:
            stmt = select(Product).where(Product.attributes_json.contains(f'"shopify_product_id": {prod_id}'))
            res = await db.execute(stmt)
            prods = res.scalars().all()
            for p in prods:
                p.is_active = False
                deleted_skus.append(p.sku)
                enqueue_outbox_event(
                    db=db,
                    aggregate_type="product",
                    aggregate_id=p.sku,
                    event_type="product.deleted",
                    payload={"sku": p.sku, "category": p.category, "shopify_product_id": prod_id},
                )
                enqueue_outbox_event(
                    db=db,
                    aggregate_type="product",
                    aggregate_id=p.sku,
                    event_type="cache.invalidate",
                    payload={"skus": [p.sku], "categories": [p.category]},
                )
            await db.commit()

        # Post-commit immediate local invalidation + search index refresh
        for sku in deleted_skus:
            await cache.invalidate_sku(sku)
        await shopify_sync.reload_hybrid_index()
        return {"status": "success", "topic": topic, "deleted_product_id": prod_id, "affected_skus": deleted_skus}

    return {"status": "ignored", "topic": topic}


@router.post("/shopify/inventory")
async def shopify_inventory_webhook(
    request: Request,
    x_shopify_hmac_sha256: Optional[str] = Header(None, alias="X-Shopify-Hmac-Sha256"),
    x_shopify_topic: Optional[str] = Header(None, alias="X-Shopify-Topic")
):
    """
    Receives real-time stock adjustments from Shopify (inventory_levels/update).
    Updates the inventory table in DB and surgically invalidates affected SKU cache post-commit.
    """
    raw_body = await _verify_shopify_request(request, x_shopify_hmac_sha256)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed JSON body")

    inv_item_id = payload.get("inventory_item_id")
    if inv_item_id is None:
        raise HTTPException(status_code=400, detail="Missing 'inventory_item_id' in payload.")
    try:
        available = max(0, int(payload.get("available", 0)))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid 'available' stock count.")

    # Fast webhook ingestion path: enqueue verified inventory event to RabbitMQ
    from agentecom.core.rabbitmq import is_rabbitmq_enabled, publish_message, EXCHANGE_WEBHOOKS
    if is_rabbitmq_enabled():
        queued = await publish_message(
            exchange_name=EXCHANGE_WEBHOOKS,
            routing_key="shopify.inventory",
            payload={"topic": x_shopify_topic or "inventory_levels/update", "payload": payload},
            headers={"x-original-routing-key": "shopify.inventory"},
        )
        if queued:
            return {"status": "queued", "inventory_item_id": inv_item_id, "available": available}

    from agentecom.db.models import utcnow_naive

    updated_skus = []
    async with AsyncSessionLocal() as db:
        stmt = select(Product).where(
            Product.attributes_json.contains(str(inv_item_id))
        )
        candidates = (await db.execute(stmt)).scalars().all()
        now = utcnow_naive()

        for prod in candidates:
            try:
                attrs = json.loads(prod.attributes_json or "{}")
            except Exception:
                continue
            # Exact JSON match prevents substring collisions (e.g. 123 matching 1234)
            if (
                str(attrs.get("shopify_inventory_item_id")) == str(inv_item_id)
                or str(attrs.get("shopify_variant_id")) == str(inv_item_id)
            ):
                inv = (
                    await db.execute(select(Inventory).where(Inventory.product_id == prod.id))
                ).scalar_one_or_none()
                if inv:
                    inv.stock_count = available
                    inv.updated_at = now
                else:
                    db.add(Inventory(product_id=prod.id, stock_count=available, reserved_count=0, updated_at=now))
                updated_skus.append(prod.sku)
                enqueue_outbox_event(
                    db=db,
                    aggregate_type="inventory",
                    aggregate_id=prod.sku,
                    event_type="inventory.updated",
                    payload={
                        "product_id": prod.id,
                        "sku": prod.sku,
                        "inventory_item_id": inv_item_id,
                        "current_stock": available,
                        "source": "shopify_webhook",
                    },
                )
                enqueue_outbox_event(
                    db=db,
                    aggregate_type="inventory",
                    aggregate_id=prod.sku,
                    event_type="cache.invalidate",
                    payload={"skus": [prod.sku]},
                )

        if updated_skus:
            await db.commit()

    # Post-commit surgical cache invalidation
    for sku in updated_skus:
        await cache.invalidate_sku(sku)

    return {
        "status": "success" if updated_skus else "not_found",
        "inventory_item_id": inv_item_id,
        "available": available,
        "updated_skus": updated_skus,
        "updated_count": len(updated_skus),
    }


@router.post("/shopify/sync-catalog", dependencies=[Depends(require_webhook_or_merchant)])
async def shopify_trigger_catalog_sync(limit: int = 100):
    """
    Manual or scheduled endpoint to fetch and index full Shopify store catalog.
    """
    res = await shopify_sync.sync_catalog(limit=limit)
    return res

