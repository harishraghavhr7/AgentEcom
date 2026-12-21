"""
LangChain Tools definitions for AgentEcom.

Delegates commerce tool execution through the FastMCP server adapter (`mcp_adapter.py` / `fastmcp_server`)
instead of bypassing the MCP layer, while preserving the named tool exports consumed by `graph.py`.
"""

from typing import List, Dict, Any, Optional
import json
import uuid
from langchain_core.tools import tool

from agentecom.agent.mcp_adapter import get_langchain_tools_from_mcp
from agentecom.mcp.server import fastmcp_server
from agentecom.tools.commerce import (
    tool_get_product,
    tool_create_return_request,
    tool_update_user_profile,
)

# Registered FastMCP -> LangChain adapter tools (single source of truth)
MCP_ADAPTED_TOOLS = get_langchain_tools_from_mcp(fastmcp_server)


async def _call_mcp_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    return await fastmcp_server.call_tool(name, arguments)


@tool
async def search_products(
    query: str,
    category: Optional[str] = None,
    max_price: Optional[float] = None,
    min_price: Optional[float] = None,
    limit: int = 5,
) -> str:
    """
    Search product catalog using Hybrid BM25 Lexical + Dense Vector retrieval with Reciprocal Rank Fusion.
    Call this tool when the user wants to browse, find, discover, or search for products (e.g. 'find running shoes', 'cozy sweater under $60', 'show all products', 'what do you have').
    Do NOT call this tool for order tracking or past purchases.
    """
    try:
        limit = int(limit) if limit is not None else 5
    except (ValueError, TypeError):
        limit = 5

    res = await _call_mcp_tool(
        "search_catalog",
        {"query": query, "category": category, "min_price": min_price, "max_price": max_price, "limit": limit},
    )
    products = res.get("products", [])
    if not products:
        return f"No products found for search query: '{query}'."

    summary = [
        {
            "sku": p.get("sku"),
            "name": p.get("name"),
            "price": p.get("price"),
            "category": p.get("category"),
            "description": p.get("description", "")[:120],
            "rrf_score": p.get("_rrf_score"),
        }
        for p in products
    ]
    return json.dumps(summary, indent=2)


@tool
async def get_product_details(sku: str) -> str:
    """
    Get full product specifications, attributes (material, warranty, dimensions, battery, colors), pricing, and stock for a specific product SKU.
    """
    res = await _call_mcp_tool("get_product_details", {"sku": sku})
    if "error" in res:
        return f"Product with SKU '{sku}' not found."
    return json.dumps(res["product"], indent=2)


@tool
async def check_inventory_stock(skus: List[str]) -> str:
    """Check real-time stock levels and availability count for one or more SKU codes."""
    res = await _call_mcp_tool("check_inventory_stock", {"skus": skus})
    return json.dumps(res["inventory"], indent=2)


@tool
async def add_to_cart(sku: str, quantity: int = 1) -> str:
    """Add a product to the user's shopping cart by SKU and quantity."""
    res = await tool_get_product(sku=sku)
    if "error" in res:
        return f"Cannot add product with SKU '{sku}' to cart: not found."
    return f"Successfully added {res['product']['name']} ({sku}) x{quantity} to cart."


@tool
async def get_order_history(order_number: Optional[str] = None, limit: int = 5) -> str:
    """Look up past orders, order details, order status, purchase dates, order totals, or tracking information."""
    res = await _call_mcp_tool("get_order_history", {"order_number": order_number, "limit": limit})
    orders = res.get("orders", [])
    if not orders:
        return "No orders found in purchase history."
    return json.dumps(orders, indent=2)


@tool
async def create_checkout_session(skus_and_quantities: Optional[List[Dict[str, Any]]] = None, ttl_minutes: int = 15) -> str:
    """Create a short-lived isolated checkout session for items currently in cart or active product."""
    idempotency_key = f"idem_sess_{uuid.uuid4().hex[:12]}"
    res = await _call_mcp_tool(
        "create_checkout_session",
        {"items": skus_and_quantities or [], "idempotency_key": idempotency_key, "ttl_minutes": ttl_minutes},
    )
    return json.dumps(res, indent=2)


@tool
async def confirm_checkout_order(session_id: Optional[str] = None, customer_email: str = "agent-shopper@internal.ai") -> str:
    """Confirm an isolated checkout session to convert it into a confirmed Order."""
    idempotency_key = f"idem_order_{uuid.uuid4().hex[:12]}"
    res = await _call_mcp_tool(
        "confirm_checkout_order",
        {
            "session_id": session_id or "active_session",
            "idempotency_key": idempotency_key,
            "customer_email": customer_email,
        },
    )
    return json.dumps(res, indent=2)


@tool
async def cancel_order(order_number: str) -> str:
    """Cancel an existing unfulfilled order and issue an instant refund."""
    res = await _call_mcp_tool("cancel_order", {"order_number": order_number})
    return json.dumps(res, indent=2)


@tool
async def swap_order_item(order_number: str, old_sku: str, new_sku: str) -> str:
    """Swap an item size, color, or variant on an existing order before shipment."""
    res = await _call_mcp_tool(
        "swap_order_item",
        {"order_number": order_number, "old_sku": old_sku, "new_sku": new_sku},
    )
    return json.dumps(res, indent=2)


@tool
async def create_return_request(order_number: str, sku: str, reason: str, days_since_order: int = 5) -> str:
    """Initiate a return merchandise request (RMA) and generate prepaid shipping labels."""
    res = await tool_create_return_request(
        order_number=order_number,
        sku=sku,
        reason=reason,
        days_since_order=days_since_order,
    )
    return json.dumps(res, indent=2)


@tool
async def track_shipment(order_number: str) -> str:
    """Track live courier delivery checkpoints and estimated delivery time."""
    res = await _call_mcp_tool("track_shipment", {"order_number": order_number})
    return json.dumps(res, indent=2)


@tool
async def update_user_persona(
    user_id: str,
    sizing: Optional[Dict[str, Any]] = None,
    brand_affinities: Optional[List[str]] = None,
    allergies: Optional[List[str]] = None,
) -> str:
    """Persist long-term customer sizing, brand affinities, or constraints across sessions."""
    updates: Dict[str, Any] = {}
    if sizing:
        updates["sizing"] = sizing
    if brand_affinities:
        updates["brand_affinities"] = brand_affinities
    if allergies:
        updates["allergies"] = allergies
    res = await tool_update_user_profile(user_id=user_id, updates=updates)
    return json.dumps(res, indent=2)


COMMERCE_TOOLS = [
    search_products,
    get_product_details,
    check_inventory_stock,
    add_to_cart,
    get_order_history,
    create_checkout_session,
    confirm_checkout_order,
    cancel_order,
    swap_order_item,
    create_return_request,
    track_shipment,
    update_user_persona,
]
