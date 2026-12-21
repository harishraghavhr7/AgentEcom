"""
Event-Driven Phase 2 — Redis Backends Regression Tests.

Uses an in-memory async Redis test double implementing the exact `redis.asyncio` commands
used by AgentEcom (GET, SET/NX/EX, SETEX, DELETE, EXPIRE, SADD, SREM, SMEMBERS, PIPELINE,
PUBLISH, EVAL sliding-window Lua, PING) so all tests run deterministically with no live daemon.
"""

import json
import time
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from agentecom.agent.engine import AutonomousCommerceAgent
from agentecom.agent.providers import resolve_ollama_model_async
from agentecom.config import settings
from agentecom.core.cache import RedisAgentCache, CACHE_INVALIDATE_CHANNEL
from agentecom.core.checkout import _redis_idempotency_set_nx, _redis_idempotency_get
from agentecom.core.redis_client import set_redis_client_override
from agentecom.core.resilience import CircuitBreaker, CircuitOpenError, SlidingWindowRateLimiter, check_rate_limit_async


class _FakePipeline:
    def __init__(self, r: "_FakeAsyncRedis"):
        self._r = r
        self._ops = []

    def setex(self, key, ttl, value):
        self._ops.append(("setex", key, ttl, value)); return self

    def delete(self, key):
        self._ops.append(("delete", key)); return self

    def sadd(self, key, *members):
        self._ops.append(("sadd", key, members)); return self

    def srem(self, key, *members):
        self._ops.append(("srem", key, members)); return self

    def expire(self, key, ttl):
        self._ops.append(("expire", key, ttl)); return self

    async def execute(self):
        results = []
        for op in self._ops:
            name = op[0]
            if name == "setex":
                results.append(await self._r.setex(op[1], op[2], op[3]))
            elif name == "delete":
                results.append(await self._r.delete(op[1]))
            elif name == "sadd":
                results.append(await self._r.sadd(op[1], *op[2]))
            elif name == "srem":
                results.append(await self._r.srem(op[1], *op[2]))
            elif name == "expire":
                results.append(await self._r.expire(op[1], op[2]))
        self._ops.clear()
        return results


class _FakeAsyncRedis:
    def __init__(self):
        self.kv = {}
        self.sets = {}
        self.ttls = {}
        self.published = []
        self.zsets = {}
        self.healthy = True

    async def ping(self):
        if not self.healthy:
            raise ConnectionError("redis down")
        return True

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key, ttl, value):
        self.kv[key] = value
        self.ttls[key] = ttl
        return True

    async def expire(self, key, ttl):
        self.ttls[key] = ttl
        return True

    async def delete(self, key):
        existed = key in self.kv or key in self.sets
        self.kv.pop(key, None)
        self.sets.pop(key, None)
        self.ttls.pop(key, None)
        return 1 if existed else 0

    async def sadd(self, key, *members):
        s = self.sets.setdefault(key, set())
        before = len(s)
        s.update(members)
        return len(s) - before

    async def srem(self, key, *members):
        s = self.sets.get(key)
        if not s:
            return 0
        before = len(s)
        for m in members:
            s.discard(m)
        if not s:
            self.sets.pop(key, None)
        return before - len(s)

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    def pipeline(self):
        return _FakePipeline(self)

    async def publish(self, channel, message):
        self.published.append((channel, message))
        return 1

    async def eval(self, script, numkeys, key, now, window, max_req, member):
        z = self.zsets.setdefault(key, [])
        cutoff = float(now) - float(window)
        z[:] = [(score, m) for score, m in z if score > cutoff]
        if len(z) >= int(max_req):
            oldest = min(s for s, _ in z)
            retry = max(1, int(float(window) - (float(now) - oldest)))
            return [0, retry]
        z.append((float(now), member))
        self.ttls[key] = int(float(window)) + 1
        return [1, 0]


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeAsyncRedis()
    set_redis_client_override(r)
    monkeypatch.setattr(settings, "CACHE_BACKEND", "redis")
    monkeypatch.setattr(settings, "SESSION_BACKEND", "redis")
    monkeypatch.setattr(settings, "SSE_BACKEND", "redis")
    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "redis")
    try:
        yield r
    finally:
        set_redis_client_override(None)


@pytest.mark.asyncio
async def test_redis_cache_tag_invalidation_and_pubsub(fake_redis):
    c = RedisAgentCache()
    await c.set("search:a", [{"sku": "SKU-1"}], ttl_seconds=120, tags=["sku:SKU-1", "category:Tech"])
    await c.set("search:b", [{"sku": "SKU-2"}], ttl_seconds=120, tags=["sku:SKU-2", "category:Audio"])

    assert await c.get("search:a") == [{"sku": "SKU-1"}]
    assert await c.get("search:b") == [{"sku": "SKU-2"}]

    # Overwriting search:a with new tag removes old tag link
    await c.set("search:a", [{"sku": "SKU-1"}], ttl_seconds=120, tags=["sku:SKU-1"])
    assert "search:a" not in fake_redis.sets.get("agentecom:tag:category:Tech", set())

    # Invalidating sku:SKU-1 deletes search:a, preserves search:b, and publishes Pub/Sub event
    await c.invalidate_sku("SKU-1")
    assert await c.get("search:a") is None
    assert await c.get("search:b") == [{"sku": "SKU-2"}]
    assert any(ch == CACHE_INVALIDATE_CHANNEL and "sku:SKU-1" in msg for ch, msg in fake_redis.published)


@pytest.mark.asyncio
async def test_redis_session_ttl_and_message_trimming(fake_redis, test_db_session):
    agent = AutonomousCommerceAgent(max_session_messages=4, session_ttl_seconds=3600)
    sid = f"rsess_{uuid.uuid4().hex[:8]}"
    sess = agent.get_or_create_session(sid)
    sess["user_id"] = "alice"
    sess["messages"] = [{"role": "user", "content": f"m{i}"} for i in range(10)]

    assert await agent._save_session_to_redis(sess) is True
    assert fake_redis.ttls.get(f"agentecom:session:{sid}") == 3600

    loaded = await agent._load_session_from_redis(sid)
    assert loaded is not None
    assert len(loaded["messages"]) == 4  # Trimmed to MAX_SESSION_MESSAGES
    assert loaded["user_id"] == "alice"

    assert await agent._delete_session_from_redis(sid) is True
    assert await agent._load_session_from_redis(sid) is None


@pytest.mark.asyncio
async def test_redis_global_rate_limiter_and_circuit_breaker_sync(fake_redis):
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0)
    assert (await check_rate_limit_async(limiter, "10.0.0.1"))[0] is True
    assert (await check_rate_limit_async(limiter, "10.0.0.1"))[0] is True
    allowed, retry = await check_rate_limit_async(limiter, "10.0.0.1")
    assert allowed is False
    assert retry >= 1

    # Pod A opens breaker -> Pod B sees OPEN via Redis immediately
    pod_a = CircuitBreaker(name="groq_shared", failure_threshold=1, recovery_seconds=30.0)
    pod_b = CircuitBreaker(name="groq_shared", failure_threshold=5, recovery_seconds=30.0)
    await pod_a.record_failure_async()
    with pytest.raises(CircuitOpenError):
        await pod_b.check_async()
    await pod_a.record_success_async()
    assert fake_redis.kv.get("agentecom:cb:groq_shared") is None


@pytest.mark.asyncio
async def test_redis_idempotency_nx_and_ollama_cache(fake_redis):
    assert await _redis_idempotency_set_nx("checkout_confirm", "k1", "ORD-1") is True
    assert await _redis_idempotency_set_nx("checkout_confirm", "k1", "ORD-2") is False
    assert await _redis_idempotency_get("checkout_confirm", "k1") == "ORD-1"

    class DummyResp:
        status_code = 200
        def json(self):
            return {"models": [{"name": "llama3.2:3b"}]}

    mock_http = AsyncMock()
    mock_http.get = AsyncMock(return_value=DummyResp())
    url = f"http://redis-ollama-{uuid.uuid4().hex[:6]}:11434"
    with patch("agentecom.agent.providers.get_async_http_client", return_value=mock_http):
        first = await resolve_ollama_model_async("llama3.2", url)
        second = await resolve_ollama_model_async("llama3.2", url)
    assert first == "llama3.2:3b"
    assert second == "llama3.2:3b"
    # Second call served straight from Redis cache without hitting HTTP again
    mock_http.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_sse_cross_replica_pubsub_publish(fake_redis, async_client: AsyncClient, mcp_headers):
    res = await async_client.post(
        "/mcp/messages?sessionId=remote_sess_99",
        headers=mcp_headers,
        json={"id": 1, "method": "ping", "params": {}},
    )
    assert res.status_code == 200
    assert res.json() == {"status": "accepted"}
    assert any(ch == "mcp:sse:remote_sess_99" for ch, _ in fake_redis.published)


@pytest.mark.asyncio
async def test_readyz_checks_redis_ping(fake_redis, async_client: AsyncClient, test_db_session):
    res_ok = await async_client.get("/readyz")
    assert res_ok.status_code == 200
    assert res_ok.json()["checks"]["redis"]["ok"] is True

    fake_redis.healthy = False
    res_fail = await async_client.get("/readyz")
    assert res_fail.status_code == 503
    assert res_fail.json()["checks"]["redis"]["ok"] is False
