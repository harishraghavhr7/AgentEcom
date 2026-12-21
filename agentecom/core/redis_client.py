"""
Shared Event-Loop-Aware Async Redis Client Manager for AgentEcom (Phase 2).

Manages pooled `redis.asyncio.Redis` connections via `REDIS_URL`, provides health checks
(`PING`), clean shutdown hooks, and graceful fallback when `REDIS_URL` is unset or the
optional `redis` package is not installed.
"""

import asyncio
import logging
import time
import weakref
from typing import Any, Dict, Optional, Tuple

from agentecom.config import settings

logger = logging.getLogger("agentecom.redis")

_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = weakref.WeakKeyDictionary()
_override_client: Optional[Any] = None
_last_latency_ms: float = 0.0
_redis_hits: int = 0
_redis_misses: int = 0


def record_redis_latency(latency_ms: float) -> None:
    global _last_latency_ms
    _last_latency_ms = max(0.0, float(latency_ms))


def record_redis_cache_outcome(hit: bool) -> None:
    global _redis_hits, _redis_misses
    if hit:
        _redis_hits += 1
    else:
        _redis_misses += 1


def get_redis_metrics() -> Dict[str, float]:
    total = _redis_hits + _redis_misses
    hit_ratio = (_redis_hits / total) if total > 0 else 0.0
    return {
        "latency_ms": round(_last_latency_ms, 3),
        "hits": float(_redis_hits),
        "misses": float(_redis_misses),
        "hit_ratio": round(hit_ratio, 4),
    }


def set_redis_client_override(client: Optional[Any]) -> None:
    """Inject a mock/fake async Redis client (used by unit tests without a live daemon)."""
    global _override_client
    _override_client = client


def is_redis_configured() -> bool:
    return _override_client is not None or bool(getattr(settings, "REDIS_URL", None))


async def get_redis_client() -> Optional[Any]:
    """
    Return the shared pooled async Redis client bound to the current event loop,
    or None if REDIS_URL is unconfigured / `redis` package is unavailable.
    """
    if _override_client is not None:
        return _override_client

    redis_url = getattr(settings, "REDIS_URL", None)
    if not redis_url:
        return None

    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is not None:
        return client

    try:
        import redis.asyncio as aioredis  # type: ignore
    except ImportError:
        logger.warning("REDIS_URL is set, but the 'redis' package is not installed. Falling back to local backend.")
        return None

    client = aioredis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        max_connections=50,
        socket_timeout=2.5,
        socket_connect_timeout=2.5,
        health_check_interval=30,
    )
    _clients[loop] = client
    logger.info("Initialized pooled async Redis client.")
    return client


async def ping_redis() -> Tuple[bool, str]:
    """Execute Redis PING health check and record command RTT latency."""
    client = await get_redis_client()
    if client is None:
        return False, "unconfigured"
    start = time.perf_counter()
    try:
        res = await client.ping()
        record_redis_latency((time.perf_counter() - start) * 1000.0)
        return bool(res), "ok" if res else "unexpected_response"
    except Exception as e:
        record_redis_latency((time.perf_counter() - start) * 1000.0)
        return False, type(e).__name__


async def close_redis_clients() -> None:
    """Close pooled Redis client bound to the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    client = _clients.pop(loop, None)
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            try:
                await client.close()
            except Exception:
                pass
