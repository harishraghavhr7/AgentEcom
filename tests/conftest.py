import pytest
import pytest_asyncio
import asyncio
from httpx import AsyncClient, ASGITransport

from agentecom.db.database import init_db, AsyncSessionLocal
from agentecom.db.models import Product, Inventory
from agentecom.db.seed import seed_database, SAMPLE_PRODUCTS
from agentecom.core.cache import cache
from agentecom.search.hybrid import hybrid_engine
from agentecom.config import settings
from agentecom.core.auth import create_access_token
from agentecom.api.main import app

TEST_AUTH_SECRET = "test-auth-secret-key-for-pytest-only-32bytes"
TEST_MERCHANT_API_KEY = "test-merchant-api-key"
TEST_WEBHOOK_SECRET = "test-webhook-secret"
TEST_MCP_API_KEY = "test-mcp-api-key"
TEST_SHOPIFY_SECRET = "test-shopify-webhook-secret"

@pytest.fixture(autouse=True)
def configure_test_security(monkeypatch):
    """Configure deterministic security secrets for automated tests."""
    monkeypatch.setattr(settings, "AUTH_SECRET_KEY", TEST_AUTH_SECRET)
    monkeypatch.setattr(settings, "MERCHANT_API_KEY", TEST_MERCHANT_API_KEY)
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)
    monkeypatch.setattr(settings, "MCP_API_KEY", TEST_MCP_API_KEY)
    monkeypatch.setattr(settings, "SHOPIFY_API_SECRET", TEST_SHOPIFY_SECRET)

@pytest.fixture
def customer_headers():
    token = create_access_token(user_id="user_alice", role="customer", secret=TEST_AUTH_SECRET)
    return {"Authorization": f"Bearer {token}"}

@pytest.fixture
def other_customer_headers():
    token = create_access_token(user_id="user_bob", role="customer", secret=TEST_AUTH_SECRET)
    return {"Authorization": f"Bearer {token}"}

@pytest.fixture
def merchant_headers():
    return {"X-API-Key": TEST_MERCHANT_API_KEY}

@pytest.fixture
def mcp_headers():
    return {"X-API-Key": TEST_MCP_API_KEY}

@pytest.fixture(autouse=True)
def force_testing_local_fallback(monkeypatch):
    """
    Ensures all automated test runs use the local deterministic fallback planner
    so tests execute reliably and quickly without requiring an external Ollama daemon or API key.
    """
    monkeypatch.setenv("DEFAULT_LLM_PROVIDER", "local")
    monkeypatch.setattr(settings, "DEFAULT_LLM_PROVIDER", "local")

@pytest_asyncio.fixture(scope="function")
async def test_db_session():
    await init_db()
    await seed_database(force_reset=True)
    yield

@pytest_asyncio.fixture(autouse=True)
async def reset_cache_and_search():
    await cache.clear()
    cache.metrics.hits = 0
    cache.metrics.misses = 0
    cache.metrics.invalidations = 0
    cache.metrics.total_read_time_ms = 0.0

    if not hybrid_engine.is_indexed:
        prod_dicts = [
            {
                "id": i + 1,
                "sku": p["sku"],
                "name": p["name"],
                "description": p["description"],
                "category": p["category"],
                "price": p["price"],
                "attributes_json": str(p.get("attributes", {}))
            }
            for i, p in enumerate(SAMPLE_PRODUCTS)
        ]
        hybrid_engine.build_index(prod_dicts)
    yield

@pytest_asyncio.fixture
async def async_client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
