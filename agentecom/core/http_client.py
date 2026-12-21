"""
Shared Connection-Pooled HTTP Clients for AgentEcom.

Reuses persistent TCP/TLS connections across LLM calls (OpenRouter, Gemini, Ollama)
and Shopify REST/GraphQL requests instead of instantiating a new httpx.AsyncClient per call.
Event-loop aware so each asyncio loop (e.g. pytest-asyncio tests) safely gets its own pool.
"""

import asyncio
import weakref
from typing import Dict, Optional, Tuple

import httpx

_DEFAULT_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)

# Map (loop -> {timeout: AsyncClient}) without preventing loop garbage collection
_async_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[float, httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)
_sync_clients: Dict[float, httpx.Client] = {}


def get_async_http_client(timeout: float = 35.0) -> httpx.AsyncClient:
    """Return a shared, pooled httpx.AsyncClient bound to the current event loop."""
    key = float(timeout)
    loop = asyncio.get_running_loop()
    per_loop = _async_clients.get(loop)
    if per_loop is None:
        per_loop = {}
        _async_clients[loop] = per_loop

    client = per_loop.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=key, limits=_DEFAULT_LIMITS)
        per_loop[key] = client
    return client


def get_sync_http_client(timeout: float = 1.5) -> httpx.Client:
    """Return a shared, pooled synchronous httpx.Client."""
    key = float(timeout)
    client = _sync_clients.get(key)
    if client is None or client.is_closed:
        client = httpx.Client(timeout=key, limits=_DEFAULT_LIMITS)
        _sync_clients[key] = client
    return client


async def close_async_http_clients() -> None:
    """Gracefully close all pooled async HTTP clients on the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    per_loop = _async_clients.pop(loop, {})
    for client in per_loop.values():
        if not client.is_closed:
            await client.aclose()
