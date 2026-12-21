"""
Phase 0 (P0) Security & Authentication Regression Tests.

Verifies:
1. Missing authentication & RBAC enforcement across merchant, webhooks, agent sessions, tools, and MCP endpoints.
2. Elimination of spoofable X-User-Id identity / IDOR bypass in checkout.
3. Fail-closed Shopify and internal webhook HMAC verification.
4. Explicit CORS allowlist (no wildcard '*' with allow_credentials=True).
5. No API key leakage in Gemini request URLs and no raw exception exposure in HTTP 500 / JSON-RPC responses.
"""

import base64
import hashlib
import hmac
import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient, ASGITransport
from langchain_core.messages import HumanMessage

from agentecom.agent.providers import ChatGemini
from agentecom.api.main import app as main_app
from agentecom.config import settings
from agentecom.core.auth import create_access_token
from agentecom.mcp.service import app as mcp_app
from agentecom.mcp.server import fastmcp_server
from agentecom.services.merchant import merchant_service


def _shopify_hmac(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")


def _hex_hmac(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


# ==============================================================================
# 1. Merchant RBAC & Raw 500 Exception Sanitization
# ==============================================================================

@pytest.mark.asyncio
async def test_merchant_endpoints_require_auth_and_rbac(
    async_client: AsyncClient, test_db_session, customer_headers, merchant_headers
):
    # Unauthenticated -> 401
    for method, path, kwargs in [
        ("GET", "/api/v1/merchant/products", {}),
        ("GET", "/api/v1/merchant/metrics", {}),
        ("POST", "/api/v1/merchant/products", {"json": {"sku": "X", "name": "X", "category": "C", "price": 1.0, "stock": 1, "description": "D"}}),
        ("DELETE", "/api/v1/merchant/products/SKU-4471", {}),
        ("POST", "/api/v1/merchant/products/SKU-4471/stock", {"json": {"quantity": 5, "mode": "set"}}),
    ]:
        res = await async_client.request(method, path, **kwargs)
        assert res.status_code == 401, f"{method} {path} should return 401 without auth"

    # Customer JWT -> 403 Forbidden
    res_cust = await async_client.get("/api/v1/merchant/products", headers=customer_headers)
    assert res_cust.status_code == 403

    res_cust_del = await async_client.delete("/api/v1/merchant/products/SKU-4471", headers=customer_headers)
    assert res_cust_del.status_code == 403

    # Merchant API Key -> 200 OK
    res_merch = await async_client.get("/api/v1/merchant/metrics", headers=merchant_headers)
    assert res_merch.status_code == 200


@pytest.mark.asyncio
async def test_merchant_500_does_not_leak_raw_exception(async_client: AsyncClient, merchant_headers):
    secret_marker = "SUPER_SECRET_DB_PASSWORD_123"
    with patch.object(merchant_service, "get_store_metrics", new=AsyncMock(side_effect=RuntimeError(secret_marker))):
        res = await async_client.get("/api/v1/merchant/metrics", headers=merchant_headers)
    assert res.status_code == 500
    assert secret_marker not in res.text


# ==============================================================================
# 2. Webhook Auth & Fail-Closed HMAC Verification
# ==============================================================================

@pytest.mark.asyncio
async def test_merchant_sync_webhook_auth_and_hmac(async_client: AsyncClient, test_db_session, monkeypatch):
    payload = {"event_type": "stock.adjusted", "sku": "SKU-4471"}
    raw = json.dumps(payload).encode("utf-8")

    # No credentials -> 401
    res = await async_client.post("/webhooks/merchant-sync", content=raw, headers={"Content-Type": "application/json"})
    assert res.status_code == 401

    # Invalid secret -> 401
    res_bad = await async_client.post(
        "/webhooks/merchant-sync",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Secret": "wrong"},
    )
    assert res_bad.status_code == 401

    # Valid X-Webhook-Secret -> 200
    res_secret = await async_client.post(
        "/webhooks/merchant-sync",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Secret": settings.WEBHOOK_SECRET},
    )
    assert res_secret.status_code == 200

    # Valid X-Webhook-Signature HMAC -> 200
    sig = _hex_hmac(raw, settings.WEBHOOK_SECRET)
    res_hmac = await async_client.post(
        "/webhooks/merchant-sync",
        content=raw,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
    )
    assert res_hmac.status_code == 200

    # Fail-closed when WEBHOOK_SECRET is unset -> 503
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", None)
    res_unset = await async_client.post("/webhooks/merchant-sync", content=raw, headers={"Content-Type": "application/json"})
    assert res_unset.status_code == 503


@pytest.mark.asyncio
async def test_shopify_webhooks_fail_closed(async_client: AsyncClient, test_db_session, customer_headers, merchant_headers, monkeypatch):
    raw = json.dumps({"inventory_item_id": 123, "available": 5}).encode("utf-8")

    # Missing HMAC -> 401
    res_no_hmac = await async_client.post("/webhooks/shopify/inventory", content=raw, headers={"Content-Type": "application/json"})
    assert res_no_hmac.status_code == 401

    # Invalid HMAC -> 401
    res_bad_hmac = await async_client.post(
        "/webhooks/shopify/inventory",
        content=raw,
        headers={"Content-Type": "application/json", "X-Shopify-Hmac-Sha256": "invalid"},
    )
    assert res_bad_hmac.status_code == 401

    # Valid HMAC -> 200
    valid_hmac = _shopify_hmac(raw, settings.SHOPIFY_API_SECRET)
    res_ok = await async_client.post(
        "/webhooks/shopify/inventory",
        content=raw,
        headers={"Content-Type": "application/json", "X-Shopify-Hmac-Sha256": valid_hmac},
    )
    assert res_ok.status_code == 200

    # Fail-closed when SHOPIFY_API_SECRET is unset -> 503
    monkeypatch.setattr(settings, "SHOPIFY_API_SECRET", None)
    res_unset = await async_client.post("/webhooks/shopify/inventory", content=raw, headers={"Content-Type": "application/json"})
    assert res_unset.status_code == 503

    # /webhooks/shopify/sync-catalog requires webhook secret or merchant auth
    res_sync_unauth = await async_client.post("/webhooks/shopify/sync-catalog")
    assert res_sync_unauth.status_code == 401
    res_sync_cust = await async_client.post("/webhooks/shopify/sync-catalog", headers=customer_headers)
    assert res_sync_cust.status_code == 403


# ==============================================================================
# 3. Checkout Identity Spoofing / IDOR Prevention
# ==============================================================================

@pytest.mark.asyncio
async def test_checkout_ignores_spoofed_x_user_id(
    async_client: AsyncClient, test_db_session, customer_headers, other_customer_headers
):
    # Unauthenticated request even with X-User-Id -> 401
    res_unauth = await async_client.post(
        "/api/v1/checkout/session",
        headers={"X-User-Id": "user_alice", "Idempotency-Key": f"k_{uuid.uuid4().hex[:8]}"},
        json={"items": [{"sku": "SKU-4471", "quantity": 1}]},
    )
    assert res_unauth.status_code == 401

    # Alice creates a checkout session (attempts to spoof Bob via X-User-Id, must be ignored)
    sess_res = await async_client.post(
        "/api/v1/checkout/session",
        headers={**customer_headers, "X-User-Id": "user_bob", "Idempotency-Key": f"alice_{uuid.uuid4().hex[:8]}"},
        json={"items": [{"sku": "SKU-4471", "quantity": 1}]},
    )
    assert sess_res.status_code == 200
    session_id = sess_res.json()["session_id"]

    # Bob tries to confirm Alice's session while spoofing X-User-Id: user_alice -> 403!
    bob_res = await async_client.post(
        "/api/v1/checkout/confirm",
        headers={**other_customer_headers, "X-User-Id": "user_alice", "Idempotency-Key": f"bob_{uuid.uuid4().hex[:8]}"},
        json={"session_id": session_id},
    )
    assert bob_res.status_code == 403

    # Alice confirms her own session -> 200 and order belongs to user_alice
    alice_res = await async_client.post(
        "/api/v1/checkout/confirm",
        headers={**customer_headers, "Idempotency-Key": f"alice_conf_{uuid.uuid4().hex[:8]}"},
        json={"session_id": session_id},
    )
    assert alice_res.status_code == 200
    assert alice_res.json()["user_id"] == "user_alice"


# ==============================================================================
# 4. Agent Session Auth & Ownership Checks
# ==============================================================================

@pytest.mark.asyncio
async def test_agent_sessions_require_auth_and_ownership(
    async_client: AsyncClient, test_db_session, customer_headers, other_customer_headers, merchant_headers
):
    sess_id = f"sec_sess_{uuid.uuid4().hex[:8]}"

    # Alice creates session via chat (spoofed user_id in body is ignored)
    chat_res = await async_client.post(
        "/api/v1/agent/chat",
        headers=customer_headers,
        json={"message": "what are the products there", "session_id": sess_id, "user_id": "user_bob", "llm_provider": "local"},
    )
    assert chat_res.status_code == 200

    # Unauthenticated GET & DELETE -> 401
    assert (await async_client.get(f"/api/v1/agent/sessions/{sess_id}")).status_code == 401
    assert (await async_client.delete(f"/api/v1/agent/sessions/{sess_id}")).status_code == 401

    # Bob tries to GET, DELETE, or hijack via chat -> 403
    assert (await async_client.get(f"/api/v1/agent/sessions/{sess_id}", headers=other_customer_headers)).status_code == 403
    assert (await async_client.delete(f"/api/v1/agent/sessions/{sess_id}", headers=other_customer_headers)).status_code == 403
    hijack_res = await async_client.post(
        "/api/v1/agent/chat",
        headers=other_customer_headers,
        json={"message": "hello", "session_id": sess_id, "llm_provider": "local"},
    )
    assert hijack_res.status_code == 403

    # Alice can inspect her own session (and user_id is user_alice, not spoofed user_bob)
    owner_res = await async_client.get(f"/api/v1/agent/sessions/{sess_id}", headers=customer_headers)
    assert owner_res.status_code == 200
    assert owner_res.json()["user_id"] == "user_alice"

    # Merchant can inspect and Alice can delete
    assert (await async_client.get(f"/api/v1/agent/sessions/{sess_id}", headers=merchant_headers)).status_code == 200
    del_res = await async_client.delete(f"/api/v1/agent/sessions/{sess_id}", headers=customer_headers)
    assert del_res.status_code == 200
    assert del_res.json()["status"] == "reset"


# ==============================================================================
# 5. Tools & MCP Auth + user_id Ownership Enforcement
# ==============================================================================

@pytest.mark.asyncio
async def test_tools_execute_requires_auth(async_client: AsyncClient):
    res = await async_client.post(
        "/api/v1/tools/execute",
        json={"tool_name": "search_products", "arguments": {"query": "sweater"}},
    )
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_mcp_endpoints_require_auth_and_enforce_user_id(
    async_client: AsyncClient, test_db_session, customer_headers, other_customer_headers
):
    # /mcp/health remains public for orchestrators
    assert (await async_client.get("/mcp/health")).status_code == 200

    # All operational MCP endpoints require auth
    assert (await async_client.get("/mcp/tools")).status_code == 401
    assert (await async_client.get("/mcp/prompts")).status_code == 401
    assert (await async_client.get("/mcp/resources")).status_code == 401
    assert (await async_client.post("/mcp/rpc", json={"id": 1, "method": "tools/list"})).status_code == 401
    assert (await async_client.post("/mcp/messages", json={"id": 1, "method": "tools/list"})).status_code == 401
    assert (await async_client.get("/mcp/sse")).status_code == 401

    # Alice places an order via checkout API
    sess = await async_client.post(
        "/api/v1/checkout/session",
        headers={**customer_headers, "Idempotency-Key": f"mcp_a_{uuid.uuid4().hex[:8]}"},
        json={"items": [{"sku": "SKU-4471", "quantity": 1}]},
    )
    ord_res = await async_client.post(
        "/api/v1/checkout/confirm",
        headers={**customer_headers, "Idempotency-Key": f"mcp_ac_{uuid.uuid4().hex[:8]}"},
        json={"session_id": sess.json()["session_id"]},
    )
    alice_order_num = ord_res.json()["order_number"]

    # Bob tries to spoof user_id="user_alice" via MCP tools/call get_order_history -> returns 0 orders!
    bob_mcp_orders = await async_client.post(
        "/mcp/rpc",
        headers=other_customer_headers,
        json={
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "get_order_history",
                "arguments": {"order_number": alice_order_num, "user_id": "user_alice"},
            },
        },
    )
    assert bob_mcp_orders.status_code == 200
    parsed = json.loads(bob_mcp_orders.json()["result"]["content"][0]["text"])
    assert parsed["count"] == 0

    # Bob tries to read Alice's order via MCP resource orders://{order_number} -> not found / unauthorized!
    bob_mcp_res = await async_client.post(
        "/mcp/rpc",
        headers=other_customer_headers,
        json={"id": 3, "method": "resources/read", "params": {"uri": f"orders://{alice_order_num}"}},
    )
    assert bob_mcp_res.status_code == 200
    res_text = bob_mcp_res.json()["result"]["contents"][0]["text"]
    assert "not found" in res_text.lower() or "not authorized" in res_text.lower()

    # Alice reads her own order via MCP resource -> succeeds!
    alice_mcp_res = await async_client.post(
        "/mcp/rpc",
        headers=customer_headers,
        json={"id": 4, "method": "resources/read", "params": {"uri": f"orders://{alice_order_num}"}},
    )
    assert alice_mcp_res.status_code == 200
    alice_res_json = json.loads(alice_mcp_res.json()["result"]["contents"][0]["text"])
    assert alice_res_json["order_number"] == alice_order_num


@pytest.mark.asyncio
async def test_mcp_rpc_does_not_leak_raw_exception(async_client: AsyncClient, mcp_headers):
    secret_marker = "INTERNAL_TRACEBACK_SECRET_XYZ"
    with patch.object(fastmcp_server, "call_tool", new=AsyncMock(side_effect=RuntimeError(secret_marker))):
        res = await async_client.post(
            "/mcp/rpc",
            headers=mcp_headers,
            json={"id": 10, "method": "tools/call", "params": {"name": "check_inventory_stock", "arguments": {"skus": ["SKU-4471"]}}},
        )
    assert res.status_code == 200
    assert secret_marker not in res.text


# ==============================================================================
# 6. CORS Lock-down & Gemini API Key URL Removal
# ==============================================================================

def test_cors_no_wildcard_with_credentials():
    for app_obj in (main_app, mcp_app):
        cors_mw = [m for m in app_obj.user_middleware if m.cls.__name__ == "CORSMiddleware"]
        assert cors_mw, f"CORSMiddleware missing on {app_obj.title}"
        opts = cors_mw[0].kwargs
        assert "*" not in opts.get("allow_origins", []), f"Wildcard CORS origin forbidden on {app_obj.title}"
        assert len(opts.get("allow_origins", [])) >= 1


@pytest.mark.asyncio
async def test_gemini_does_not_pass_api_key_in_url():
    captured = {}

    class DummyResponse:
        status_code = 200
        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            return DummyResponse()

    secret_key = "AIza_TEST_SECRET_KEY_VALUE"
    model = ChatGemini(api_key=secret_key, model_name="gemini-1.5-flash")
    with patch("agentecom.agent.providers.httpx.AsyncClient", DummyClient):
        res = await model._agenerate([HumanMessage(content="hi")])

    assert res.generations[0].message.content == "ok"
    assert "key=" not in captured["url"]
    assert secret_key not in captured["url"]
    assert captured["headers"].get("x-goog-api-key") == secret_key
