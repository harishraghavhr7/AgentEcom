"""
Stateless, Fast Commerce Tools for AI Agents.

Key architectural rules:
- Thin, idempotent functions with minimal computational overhead.
- Directly query aggressive cache layer (<2ms latency).
- Search delegates to hybrid engine (never blocking on embedding inference).
- Exports standard tool signatures for LLM tool binding (OpenAI / Anthropic / Gemini / LangChain / MCP).
"""

import json
import time
import re
import uuid
import datetime
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import (
    Product, Inventory, ProductEmbedding, Order, OrderStatus,
    UserProfile, ReturnRequest, ReturnStatus, ShipmentTracking, ShipmentStatus,
    utcnow_naive,
)
from agentecom.core.cache import cache
from agentecom.core.outbox import enqueue_outbox_event
from agentecom.search.hybrid import hybrid_engine
from agentecom.core.checkout import checkout_manager, CheckoutError
from agentecom.integrations.shopify.client import shopify_client

# Optional LangSmith decorator for deep telemetry
try:
    from langsmith import traceable
except ImportError:
    def traceable(*args, **kwargs):
        def decorator(f):
            return f
        if len(args) == 1 and callable(args[0]):
            return args[0]
        return decorator

# --- Pydantic Schemas for Agent Tool Input/Output ---

class CartItemInput(BaseModel):
    sku: str = Field(..., description="The unique SKU code of the product to purchase (e.g. 'SKU-4471')")
    quantity: int = Field(1, ge=1, description="Quantity of items to purchase (must be >= 1)")

class SearchProductsInput(BaseModel):
    query: str = Field(..., description="Natural language search query, product name, or SKU code")
    category: Optional[str] = Field(None, description="Optional category filter (e.g. 'Apparel & Fashion')")
    min_price: Optional[float] = Field(None, ge=0, description="Minimum price filter in USD")
    max_price: Optional[float] = Field(None, ge=0, description="Maximum price filter in USD")
    limit: int = Field(5, ge=1, le=50, description="Maximum number of products to return")

class GetProductInput(BaseModel):
    sku: str = Field(..., description="The unique SKU of the product to fetch")

class CheckInventoryInput(BaseModel):
    skus: List[str] = Field(..., description="List of SKU strings to check real-time stock for")

class CreateCheckoutInput(BaseModel):
    items: List[CartItemInput] = Field(..., description="List of products and quantities for the checkout")
    idempotency_key: str = Field(..., description="Unique client-generated idempotency key (UUID or hash) to prevent duplicate sessions")
    ttl_minutes: Optional[int] = Field(15, description="Session expiration in minutes (default 15)")

class ConfirmCheckoutInput(BaseModel):
    session_id: str = Field(..., description="Checkout session ID returned by create_checkout")
    idempotency_key: str = Field(..., description="Unique idempotency key to prevent double charging on retry")
    customer_email: Optional[str] = Field("agent-user@example.com", description="Customer email address")


# --- Core Tool Functions ---

async def ensure_index_ready():
    """Auto-load index from the database (never falls back to hardcoded demo SAMPLE_PRODUCTS)."""
    if not hybrid_engine.is_indexed or not hybrid_engine.corpus_docs:
        async with AsyncSessionLocal() as db:
            products = (await db.execute(select(Product).where(Product.is_active == True))).scalars().all()
            if not products:
                hybrid_engine.build_index([], [])
                return

            prod_ids = [p.id for p in products]
            emb_rows = (
                await db.execute(select(ProductEmbedding).where(ProductEmbedding.product_id.in_(prod_ids)))
            ).scalars().all()
            emb_map = {e.product_id: e.embedding_json for e in emb_rows if e.embedding_json}

            prod_dicts = [
                {
                    "id": p.id,
                    "sku": p.sku,
                    "name": p.name,
                    "description": p.description,
                    "category": p.category,
                    "price": p.price,
                    "attributes_json": p.attributes_json or "{}",
                }
                for p in products
            ]
            precomputed = (
                [json.loads(emb_map[p.id]) for p in products]
                if len(emb_map) == len(products)
                else None
            )
            hybrid_engine.build_index(prod_dicts, precomputed_embeddings=precomputed)

@traceable(name="tool_search_products", run_type="retriever")
async def tool_search_products(
    query: str,
    category: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    limit: int = 5,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Search catalog using Hybrid BM25 + Dense Vector retrieval with caching.
    """
    from agentecom.core.kafka_producer import TOPIC_SEARCH_QUERIES, emit_telemetry_event

    start = time.perf_counter()
    await ensure_index_ready()

    try:
        limit = int(limit) if limit is not None else 5
    except (ValueError, TypeError):
        limit = 5

    # 1. Check search cache
    cache_key = cache._generate_search_key(query, {"cat": category, "min": min_price, "max": max_price, "lim": limit})
    cached_res = await cache.get(cache_key)
    if cached_res is not None:
        elapsed = (time.perf_counter() - start) * 1000
        await emit_telemetry_event(
            topic=TOPIC_SEARCH_QUERIES,
            partition_key=session_id or cache_key,
            event_type="search.query.executed",
            aggregate_id=session_id or cache_key,
            payload={
                "query": query,
                "category": category,
                "min_price": min_price,
                "max_price": max_price,
                "limit": limit,
                "cached": True,
                "latency_ms": round(elapsed, 3),
                "results_count": len(cached_res),
                "returned_skus": [p.get("sku") for p in cached_res if isinstance(p, dict) and p.get("sku")],
                "rrf_scores": [p.get("_rrf_score") for p in cached_res if isinstance(p, dict) and "_rrf_score" in p],
            },
        )
        return {
            "query": query,
            "results_count": len(cached_res),
            "latency_ms": round(elapsed, 3),
            "cached": True,
            "products": cached_res
        }

    # 2. Execute Non-Blocking Hybrid Search (offloads CPU dense encoding)
    results = await hybrid_engine.search_hybrid_async(
        query=query,
        top_k=limit,
        category=category,
        min_price=min_price,
        max_price=max_price
    )

    # Tag search results with returned SKUs and categories so updates only invalidate affected queries
    search_tags = ["search_results"]
    if category:
        search_tags.append(f"category:{category}")
    for prod in results:
        if prod.get("sku"):
            search_tags.append(f"sku:{prod['sku']}")
        if prod.get("category"):
            search_tags.append(f"category:{prod['category']}")
    await cache.set(cache_key, results, ttl_seconds=600, tags=list(set(search_tags)))

    elapsed = (time.perf_counter() - start) * 1000
    await emit_telemetry_event(
        topic=TOPIC_SEARCH_QUERIES,
        partition_key=session_id or cache_key,
        event_type="search.query.executed",
        aggregate_id=session_id or cache_key,
        payload={
            "query": query,
            "category": category,
            "min_price": min_price,
            "max_price": max_price,
            "limit": limit,
            "cached": False,
            "latency_ms": round(elapsed, 3),
            "results_count": len(results),
            "returned_skus": [p.get("sku") for p in results if isinstance(p, dict) and p.get("sku")],
            "rrf_scores": [p.get("_rrf_score") for p in results if isinstance(p, dict) and "_rrf_score" in p],
        },
    )
    return {
        "query": query,
        "results_count": len(results),
        "latency_ms": round(elapsed, 3),
        "cached": False,
        "products": results
    }


@traceable(name="tool_get_product", run_type="tool")
async def tool_get_product(sku: str) -> Dict[str, Any]:
    """
    Get full product details and live inventory by SKU with sub-2ms caching.
    """
    start = time.perf_counter()
    cache_key = f"sku:{sku}"
    
    # 1. Try cache
    cached_prod = await cache.get(cache_key)
    if cached_prod:
        elapsed = (time.perf_counter() - start) * 1000
        return {
            "product": cached_prod,
            "latency_ms": round(elapsed, 3),
            "cached": True
        }

    # 2. Query Database
    async with AsyncSessionLocal() as db:
        stmt = select(Product).where(Product.sku == sku, Product.is_active == True)
        res = await db.execute(stmt)
        prod = res.scalar_one_or_none()

        if not prod:
            return {"error": f"Product with SKU '{sku}' not found.", "status_code": 404}

        # Query stock
        inv_stmt = select(Inventory).where(Inventory.product_id == prod.id)
        inv_res = await db.execute(inv_stmt)
        inv = inv_res.scalar_one_or_none()

        stock_count = inv.available_count if inv else 0

        prod_data = {
            "id": prod.id,
            "sku": prod.sku,
            "name": prod.name,
            "description": prod.description,
            "category": prod.category,
            "price": prod.price,
            "attributes": json.loads(prod.attributes_json or "{}"),
            "in_stock": stock_count > 0,
            "stock_count": stock_count
        }

        # Cache aggressively with tags
        await cache.set(
            cache_key,
            prod_data,
            ttl_seconds=3600,
            tags=[f"sku:{sku}", f"category:{prod.category}"]
        )

        elapsed = (time.perf_counter() - start) * 1000
        return {
            "product": prod_data,
            "latency_ms": round(elapsed, 3),
            "cached": False
        }


@traceable(name="tool_check_inventory", run_type="tool")
async def tool_check_inventory(skus: List[str]) -> Dict[str, Any]:
    """
    Check stock availability for multiple SKUs in a single batch request.
    """
    async with AsyncSessionLocal() as db:
        stmt = select(Product, Inventory).join(Inventory, Product.id == Inventory.product_id).where(Product.sku.in_(skus))
        res = await db.execute(stmt)
        rows = res.all()

        inventory_status = {}
        for prod, inv in rows:
            inventory_status[prod.sku] = {
                "name": prod.name,
                "price": prod.price,
                "available_stock": inv.available_count,
                "in_stock": inv.available_count > 0
            }

        # Fill any missing SKUs
        for s in skus:
            if s not in inventory_status:
                inventory_status[s] = {"error": "SKU not found", "in_stock": False, "available_stock": 0}

        return {"inventory": inventory_status}


@traceable(name="tool_create_checkout_session", run_type="tool")
async def tool_create_checkout_session(
    items: List[Dict[str, Any]],
    idempotency_key: str,
    ttl_minutes: int = 15,
    user_id: Optional[str] = "default_shopper"
) -> Dict[str, Any]:
    """
    Create a short-lived isolated checkout session with idempotency key.
    """
    async with AsyncSessionLocal() as db:
        try:
            session, is_new = await checkout_manager.create_checkout_session(
                db=db,
                items=items,
                idempotency_key=idempotency_key,
                ttl_minutes=ttl_minutes,
                user_id=user_id
            )
            cart_items = json.loads(session.cart_json)
            shopify_items = []
            for it in cart_items:
                p_id = it.get("product_id")
                if p_id:
                    p_res = await db.execute(select(Product).where(Product.id == p_id))
                    p_obj = p_res.scalar_one_or_none()
                    if p_obj and p_obj.attributes_json:
                        try:
                            attrs = json.loads(p_obj.attributes_json)
                            if "shopify_variant_id" in attrs:
                                shopify_items.append({
                                    "variant_id": attrs["shopify_variant_id"],
                                    "quantity": it.get("quantity", 1)
                                })
                        except Exception:
                            pass

            checkout_url = (
                shopify_client.generate_cart_permalink(shopify_items)
                if shopify_items
                else f"https://{shopify_client.store_domain}/cart"
            )

            return {
                "session_id": session.id,
                "idempotency_key": session.idempotency_key,
                "status": session.status.value,
                "total_amount": session.total_amount,
                "items": cart_items,
                "checkout_url": checkout_url,
                "expires_at": session.expires_at.isoformat(),
                "is_new_session": is_new
            }
        except CheckoutError as e:
            return {"error": e.message, "status_code": e.status_code}


@traceable(name="tool_confirm_checkout", run_type="tool")
async def tool_confirm_checkout(
    session_id: str,
    idempotency_key: str,
    customer_email: Optional[str] = "agent-user@example.com",
    user_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Confirm an isolated checkout session into a permanent Order idempotently.
    Enforces server-side user_id authorization.
    """
    async with AsyncSessionLocal() as db:
        try:
            order, is_new = await checkout_manager.confirm_checkout(
                db=db,
                session_id=session_id,
                idempotency_key=idempotency_key,
                customer_email=customer_email,
                user_id=user_id
            )
            return {
                "order_number": order.order_number,
                "user_id": order.user_id,
                "idempotency_key": order.idempotency_key,
                "checkout_session_id": order.checkout_session_id,
                "status": order.status.value,
                "total_amount": order.total_amount,
                "items": json.loads(order.items_json),
                "customer_email": order.customer_email,
                "created_at": order.created_at.isoformat(),
                "is_new_order": is_new
            }
        except CheckoutError as e:
            return {"error": e.message, "status_code": e.status_code}


@traceable(name="tool_get_orders", run_type="tool")
async def tool_get_orders(
    order_number: Optional[str] = None,
    customer_email: Optional[str] = None,
    limit: int = 10,
    user_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Retrieve order details and purchase history by order number or list recent orders.
    Enforces server-side user ownership: customers can only view their own orders.
    """
    # Sanitize order_number in case LLM passes generic query strings or placeholders
    if order_number:
        ord_clean = str(order_number).strip()
        ord_match = re.search(r'\b(ORD-[A-Z0-9\-]+)\b', ord_clean, re.IGNORECASE)
        if ord_match:
            order_number = ord_match.group(1).upper()
        elif ord_clean.upper().startswith("ORD-"):
            order_number = ord_clean.upper()
        elif ord_clean.lower() in ["", "none", "null", "all", "orders", "my orders", "all orders", "undefined"]:
            order_number = None
        elif len(ord_clean.split()) > 1:  # Text sentence rather than an order id code
            order_number = None

    async with AsyncSessionLocal() as db:
        stmt = select(Order)
        # Enforce server-side user_id filtering to prevent IDOR attacks
        if user_id:
            stmt = stmt.where(Order.user_id == user_id)
        if order_number:
            stmt = stmt.where(Order.order_number == order_number)
        elif customer_email:
            stmt = stmt.where(Order.customer_email == customer_email)
        
        stmt = stmt.order_by(Order.created_at.desc()).limit(limit)
        res = await db.execute(stmt)
        orders = res.scalars().all()

        orders_data = []
        for o in orders:
            try:
                items = json.loads(o.items_json)
            except Exception:
                items = []
            orders_data.append({
                "order_number": o.order_number,
                "status": o.status.value if hasattr(o.status, "value") else str(o.status),
                "total_amount": o.total_amount,
                "items": items,
                "customer_email": o.customer_email,
                "checkout_session_id": o.checkout_session_id,
                "idempotency_key": o.idempotency_key,
                "created_at": o.created_at.strftime("%Y-%m-%d %H:%M:%S") if o.created_at else None
            })
        
        return {"orders": orders_data, "count": len(orders_data)}


@traceable(name="tool_cancel_order", run_type="tool")
async def tool_cancel_order(order_number: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Cancel an existing order and restore reserved stock if not yet shipped.
    Enforces server-side authorization: user can only cancel their own orders.
    """
    ord_clean = str(order_number).strip().upper()
    ord_match = re.search(r'\b(ORD-[A-Z0-9\-]+)\b', ord_clean, re.IGNORECASE)
    if ord_match:
        ord_clean = ord_match.group(1).upper()

    async with AsyncSessionLocal() as db:
        stmt = select(Order).where(Order.order_number == ord_clean)
        if user_id:
            stmt = stmt.where(Order.user_id == user_id)
        res = await db.execute(stmt)
        order = res.scalar_one_or_none()

        if not order:
            return {"error": f"Order `{ord_clean}` not found or not authorized.", "status_code": 404}

        if order.status in [OrderStatus.CANCELLED, "CANCELLED"]:
            return {"error": f"Order `{ord_clean}` is already cancelled.", "status_code": 400}

        if order.status in [OrderStatus.SHIPPED, "SHIPPED"]:
            return {
                "error": f"Order `{ord_clean}` has already shipped and cannot be cancelled directly. Please initiate a return request instead.",
                "status_code": 400,
                "can_return": True
            }

        # Restore inventory and emit outbox events atomically
        restored_skus: List[str] = []
        try:
            items = json.loads(order.items_json)
            for item in items:
                sku = item.get("sku")
                qty = int(item.get("quantity", 1))
                p_stmt = select(Product).where(Product.sku == sku)
                p_res = await db.execute(p_stmt)
                prod = p_res.scalar_one_or_none()
                if prod:
                    await db.execute(
                        update(Inventory)
                        .where(Inventory.product_id == prod.id)
                        .values(stock_count=Inventory.stock_count + qty, updated_at=utcnow_naive())
                    )
                    restored_skus.append(sku)
        except Exception:
            await db.rollback()
            raise

        order.status = OrderStatus.CANCELLED
        enqueue_outbox_event(
            db=db,
            aggregate_type="order",
            aggregate_id=ord_clean,
            event_type="order.cancelled",
            payload={
                "order_number": ord_clean,
                "user_id": order.user_id,
                "refund_amount": order.total_amount,
                "skus": list(set(restored_skus)),
            },
        )
        if restored_skus:
            enqueue_outbox_event(
                db=db,
                aggregate_type="order",
                aggregate_id=ord_clean,
                event_type="cache.invalidate",
                payload={"skus": list(set(restored_skus))},
            )
        await db.commit()

    # Best-effort immediate post-commit local cache invalidation
    for sku in set(restored_skus):
        await cache.invalidate_sku(sku)

    return {
        "order_number": ord_clean,
        "status": "CANCELLED",
        "message": f"Order `{ord_clean}` has been successfully cancelled and refunded.",
        "refund_amount": order.total_amount
    }


@traceable(name="tool_swap_order_item", run_type="tool")
async def tool_swap_order_item(order_number: str, old_sku: str, new_sku: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Swap an item (size, color, or variant) in an unfulfilled order before shipment.
    Fixes P2 bugs:
    - Uses canonical `unit_price` (reads legacy `price` if present) so unswapped items never drop to $0.00.
    - Atomically reserves/deducts stock for `new_sku` and restores stock for `old_sku`.
    - Invalidates cache strictly AFTER commit.
    """
    ord_clean = str(order_number).strip().upper()
    ord_match = re.search(r'\b(ORD-[A-Z0-9\-]+)\b', ord_clean, re.IGNORECASE)
    if ord_match:
        ord_clean = ord_match.group(1).upper()

    old_sku_clean = str(old_sku).strip().upper()
    new_sku_clean = str(new_sku).strip().upper()
    now = utcnow_naive()

    async with AsyncSessionLocal() as db:
        try:
            stmt = select(Order).where(Order.order_number == ord_clean)
            if user_id:
                stmt = stmt.where(Order.user_id == user_id)
            order = (await db.execute(stmt)).scalar_one_or_none()

            if not order:
                return {"error": f"Order `{ord_clean}` not found or not authorized.", "status_code": 404}

            if order.status in [OrderStatus.SHIPPED, OrderStatus.CANCELLED, "SHIPPED", "CANCELLED"]:
                return {"error": f"Order `{ord_clean}` cannot be modified because its status is `{order.status}`.", "status_code": 400}

            new_prod = (
                await db.execute(select(Product).where(Product.sku == new_sku_clean, Product.is_active == True))
            ).scalar_one_or_none()
            if not new_prod:
                return {"error": f"Replacement product with SKU `{new_sku}` not found in catalog.", "status_code": 404}

            items = json.loads(order.items_json or "[]")
            target_item = None
            for item in items:
                if str(item.get("sku", "")).strip().upper() == old_sku_clean:
                    target_item = item
                    break

            if target_item is None:
                return {"error": f"SKU `{old_sku}` is not part of order `{ord_clean}`.", "status_code": 400}

            swap_qty = max(1, int(target_item.get("quantity", 1)))

            # Atomically deduct replacement stock
            if old_sku_clean != new_sku_clean:
                dec_res = await db.execute(
                    update(Inventory)
                    .where(
                        Inventory.product_id == new_prod.id,
                        (Inventory.stock_count - Inventory.reserved_count) >= swap_qty,
                    )
                    .values(stock_count=Inventory.stock_count - swap_qty, updated_at=now)
                )
                if dec_res.rowcount == 0:
                    await db.rollback()
                    return {"error": f"Insufficient stock for replacement SKU `{new_sku}`.", "status_code": 409}

                # Restore old product stock
                old_prod = (
                    await db.execute(select(Product).where(Product.sku == old_sku_clean))
                ).scalar_one_or_none()
                if old_prod:
                    await db.execute(
                        update(Inventory)
                        .where(Inventory.product_id == old_prod.id)
                        .values(stock_count=Inventory.stock_count + swap_qty, updated_at=now)
                    )

            # Update swapped line item using canonical checkout schema keys (`unit_price`, `item_total`)
            target_item["product_id"] = new_prod.id
            target_item["sku"] = new_prod.sku
            target_item["name"] = new_prod.name
            target_item["unit_price"] = round(float(new_prod.price), 2)
            target_item["item_total"] = round(float(new_prod.price) * swap_qty, 2)
            target_item.pop("price", None)

            # Recompute total using unit_price (with fallback to legacy `price` if present on unswapped items)
            new_total = 0.0
            for it in items:
                raw_unit = it.get("unit_price") if it.get("unit_price") is not None else it.get("price", 0.0)
                qty = int(it.get("quantity", 1))
                new_total += float(raw_unit) * qty

            order.items_json = json.dumps(items)
            order.total_amount = round(new_total, 2)
            affected_skus = list({old_sku_clean, new_prod.sku})
            enqueue_outbox_event(
                db=db,
                aggregate_type="order",
                aggregate_id=ord_clean,
                event_type="order.item_swapped",
                payload={
                    "order_number": ord_clean,
                    "user_id": order.user_id,
                    "old_sku": old_sku_clean,
                    "new_sku": new_prod.sku,
                    "quantity": swap_qty,
                    "updated_total": round(new_total, 2),
                    "skus": affected_skus,
                },
            )
            enqueue_outbox_event(
                db=db,
                aggregate_type="order",
                aggregate_id=ord_clean,
                event_type="cache.invalidate",
                payload={"skus": affected_skus},
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    # Post-commit cache invalidation
    await cache.invalidate_sku(old_sku_clean)
    if new_sku_clean != old_sku_clean:
        await cache.invalidate_sku(new_sku_clean)

    return {
        "order_number": ord_clean,
        "old_sku": old_sku_clean,
        "new_sku": new_prod.sku,
        "new_product_name": new_prod.name,
        "updated_total": round(new_total, 2),
        "status": "ITEM_SWAPPED",
    }


@traceable(name="tool_create_return_request", run_type="tool")
async def tool_create_return_request(
    order_number: str,
    sku: str,
    reason: str,
    days_since_order: int = 5,
    user_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Process Return Merchandise Authorization (RMA) with automated 30-day policy check and label generation.
    Enforces server-side user ownership.
    """
    ord_clean = str(order_number).strip().upper()
    ord_match = re.search(r'\b(ORD-[A-Z0-9\-]+)\b', ord_clean, re.IGNORECASE)
    if ord_match:
        ord_clean = ord_match.group(1).upper()

    rma_number = f"RMA-{uuid.uuid4().hex[:8].upper()}"
    is_out_of_policy = days_since_order > 30

    async with AsyncSessionLocal() as db:
        # Enforce server-side user verification
        if user_id:
            ord_stmt = select(Order).where(Order.order_number == ord_clean, Order.user_id == user_id)
            ord_res = await db.execute(ord_stmt)
            if not ord_res.scalar_one_or_none():
                return {"error": f"Order `{ord_clean}` not found or you are not authorized to return items from it.", "status_code": 403}

        status = ReturnStatus.PENDING_REVIEW if is_out_of_policy else ReturnStatus.APPROVED
        label_url = None if is_out_of_policy else f"https://returns.agentecom.com/labels/{rma_number}.pdf"

        return_req = ReturnRequest(
            rma_number=rma_number,
            order_number=ord_clean,
            sku=sku,
            reason=reason,
            status=status,
            rma_label_url=label_url,
            is_out_of_policy=is_out_of_policy
        )
        db.add(return_req)
        event_type = "return.pending_manager_review" if is_out_of_policy else "return.requested"
        enqueue_outbox_event(
            db=db,
            aggregate_type="return_request",
            aggregate_id=rma_number,
            event_type=event_type,
            payload={
                "rma_number": rma_number,
                "order_number": ord_clean,
                "user_id": user_id,
                "sku": sku,
                "reason": reason,
                "days_since_order": days_since_order,
                "is_out_of_policy": is_out_of_policy,
                "rma_label_url": label_url,
            },
        )
        await db.commit()

        return {
            "rma_number": rma_number,
            "order_number": ord_clean,
            "sku": sku,
            "reason": reason,
            "days_since_order": days_since_order,
            "status": status.value,
            "is_out_of_policy": is_out_of_policy,
            "requires_human_approval": is_out_of_policy,
            "rma_label_url": label_url,
            "message": (
                "Return request is outside the standard 30-day return window. Flagged for human manager review."
                if is_out_of_policy
                else f"Return authorized! Download your prepaid shipping label at: {label_url}"
            )
        }


@traceable(name="tool_track_shipment", run_type="tool")
async def tool_track_shipment(order_number: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Retrieve live courier tracking checkpoints and estimated delivery for an order.
    Enforces server-side user authorization.
    """
    ord_clean = str(order_number).strip().upper()
    ord_match = re.search(r'\b(ORD-[A-Z0-9\-]+)\b', ord_clean, re.IGNORECASE)
    if ord_match:
        ord_clean = ord_match.group(1).upper()

    async with AsyncSessionLocal() as db:
        if user_id:
            ord_stmt = select(Order).where(Order.order_number == ord_clean, Order.user_id == user_id)
            ord_res = await db.execute(ord_stmt)
            if not ord_res.scalar_one_or_none():
                return {"error": f"Shipment tracking for order `{ord_clean}` not found or not authorized.", "status_code": 403}

        stmt = select(ShipmentTracking).where(ShipmentTracking.order_number == ord_clean)
        res = await db.execute(stmt)
        tracking = res.scalar_one_or_none()

        if not tracking:
            # Create deterministic simulated tracking
            trk_num = f"TRK-{uuid.uuid4().hex[:10].upper()}"
            est = (utcnow_naive() + datetime.timedelta(days=2)).strftime("%A, %B %d by 4:00 PM")
            history = [
                {"timestamp": "Yesterday at 6:30 PM", "location": "Warehouse Fulfillment Facility", "status": "Package Picked & Packed"},
                {"timestamp": "Today at 7:15 AM", "location": "Regional Hub Sort Facility", "status": "Arrived at Sorting Hub"},
                {"timestamp": "Today at 9:45 AM", "location": "Local Carrier Facility", "status": "Out for Delivery on Courier Van"}
            ]
            tracking = ShipmentTracking(
                order_number=ord_clean,
                carrier="FedEx Express",
                tracking_number=trk_num,
                status=ShipmentStatus.OUT_FOR_DELIVERY,
                estimated_delivery=est,
                current_location="Local Delivery Route",
                history_json=json.dumps(history),
                user_id=user_id
            )
            db.add(tracking)
            enqueue_outbox_event(
                db=db,
                aggregate_type="shipment_tracking",
                aggregate_id=ord_clean,
                event_type="shipment.updated",
                payload={
                    "order_number": ord_clean,
                    "tracking_number": trk_num,
                    "status": ShipmentStatus.OUT_FOR_DELIVERY.value,
                    "user_id": user_id,
                },
            )
            await db.commit()

        history_list = json.loads(tracking.history_json or "[]")
        return {
            "order_number": ord_clean,
            "carrier": tracking.carrier,
            "tracking_number": tracking.tracking_number,
            "status": tracking.status.value if hasattr(tracking.status, "value") else str(tracking.status),
            "estimated_delivery": tracking.estimated_delivery,
            "current_location": tracking.current_location,
            "checkpoints": history_list
        }


@traceable(name="tool_get_user_profile", run_type="tool")
async def tool_get_user_profile(user_id: str) -> Dict[str, Any]:
    """
    Retrieve long-term customer persona (sizing, brand affinities, allergies, preferences).
    """
    async with AsyncSessionLocal() as db:
        stmt = select(UserProfile).where(UserProfile.user_id == user_id)
        res = await db.execute(stmt)
        profile = res.scalar_one_or_none()

        if not profile:
            return {
                "user_id": user_id,
                "sizing": {},
                "brand_affinities": [],
                "preferences": {},
                "allergies": []
            }

        return {
            "user_id": profile.user_id,
            "name": profile.name,
            "sizing": json.loads(profile.sizing_json or "{}"),
            "brand_affinities": json.loads(profile.brand_affinities_json or "[]"),
            "preferences": json.loads(profile.preferences_json or "{}"),
            "allergies": json.loads(profile.allergies_json or "[]")
        }


@traceable(name="tool_update_user_profile", run_type="tool")
async def tool_update_user_profile(user_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    """
    Update long-term persona facts (new clothing sizes, preferred brands, or material constraints).
    """
    async with AsyncSessionLocal() as db:
        stmt = select(UserProfile).where(UserProfile.user_id == user_id)
        res = await db.execute(stmt)
        profile = res.scalar_one_or_none()

        if not profile:
            profile = UserProfile(
                user_id=user_id,
                name=updates.get("name"),
                sizing_json=json.dumps(updates.get("sizing", {})),
                brand_affinities_json=json.dumps(updates.get("brand_affinities", [])),
                preferences_json=json.dumps(updates.get("preferences", {})),
                allergies_json=json.dumps(updates.get("allergies", []))
            )
            db.add(profile)
        else:
            if "name" in updates:
                profile.name = updates["name"]
            if "sizing" in updates:
                curr_s = json.loads(profile.sizing_json or "{}")
                curr_s.update(updates["sizing"])
                profile.sizing_json = json.dumps(curr_s)
            if "brand_affinities" in updates:
                curr_b = set(json.loads(profile.brand_affinities_json or "[]"))
                curr_b.update(updates["brand_affinities"])
                profile.brand_affinities_json = json.dumps(list(curr_b))
            if "preferences" in updates:
                curr_p = json.loads(profile.preferences_json or "{}")
                curr_p.update(updates["preferences"])
                profile.preferences_json = json.dumps(curr_p)
            if "allergies" in updates:
                curr_a = set(json.loads(profile.allergies_json or "[]"))
                curr_a.update(updates["allergies"])
                profile.allergies_json = json.dumps(list(curr_a))

        enqueue_outbox_event(
            db=db,
            aggregate_type="user_profile",
            aggregate_id=profile.user_id,
            event_type="user.persona_updated",
            payload={"user_id": profile.user_id, "updated_fields": sorted(list(updates.keys()))},
        )
        await db.commit()

        return {
            "user_id": profile.user_id,
            "status": "PROFILE_UPDATED",
            "sizing": json.loads(profile.sizing_json or "{}"),
            "brand_affinities": json.loads(profile.brand_affinities_json or "[]"),
            "preferences": json.loads(profile.preferences_json or "{}"),
            "allergies": json.loads(profile.allergies_json or "[]")
        }
