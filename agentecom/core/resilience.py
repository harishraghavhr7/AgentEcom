"""
Resilience & Request Protection Primitives for AgentEcom (P3):
- CircuitBreaker for external LLM & Shopify API calls.
- Bounded per-IP SlidingWindowRateLimiter.
- ASGI middlewares: RequestID + Prometheus metrics, PayloadSizeLimit, RateLimit, RequestTimeout.
"""

import asyncio
import collections
import re
import time
import uuid
from typing import Deque, Dict, Optional

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.types import ASGIApp

from agentecom.config import settings

_VALID_REQ_ID = re.compile(r"^[A-Za-z0-9\-_]{1,64}$")
_PROBE_PATHS = frozenset({"/livez", "/readyz", "/health", "/api/v1/health", "/mcp/health", "/metrics"})


class CircuitOpenError(RuntimeError):
    """Raised when an upstream dependency circuit breaker is OPEN."""


class CircuitBreaker:
    """Lightweight state-machine circuit breaker (closed -> open -> half_open -> closed)."""

    def __init__(
        self,
        name: str,
        failure_threshold: Optional[int] = None,
        recovery_seconds: Optional[float] = None,
    ):
        self.name = name
        self.failure_threshold = failure_threshold or getattr(settings, "CIRCUIT_BREAKER_FAILURE_THRESHOLD", 5)
        self.recovery_seconds = recovery_seconds or getattr(settings, "CIRCUIT_BREAKER_RECOVERY_SECONDS", 30.0)
        self._state: str = "closed"
        self._failure_count: int = 0
        self._opened_at: float = 0.0

    @property
    def state(self) -> str:
        if self._state == "open" and (time.monotonic() - self._opened_at) >= self.recovery_seconds:
            self._state = "half_open"
        return self._state

    def check(self) -> None:
        if self.state == "open":
            raise CircuitOpenError(f"Circuit breaker '{self.name}' is OPEN; skipping upstream call.")

    async def check_async(self) -> None:
        """Check local breaker state and sync OPEN state from Redis if shared."""
        self.check()
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is not None:
            try:
                remote_state = await r.get(f"agentecom:cb:{self.name}")
                if remote_state == "open":
                    self._state = "open"
                    self._opened_at = time.monotonic()
                    raise CircuitOpenError(f"Circuit breaker '{self.name}' is OPEN (shared via Redis).")
            except CircuitOpenError:
                raise
            except Exception:
                pass

    async def record_success_async(self) -> None:
        self.record_success()
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is not None:
            try:
                await r.delete(f"agentecom:cb:{self.name}")
            except Exception:
                pass

    async def record_failure_async(self) -> None:
        self.record_failure()
        if self._state == "open":
            from agentecom.core.redis_client import get_redis_client
            r = await get_redis_client()
            if r is not None:
                try:
                    await r.setex(f"agentecom:cb:{self.name}", max(1, int(self.recovery_seconds)), "open")
                except Exception:
                    pass

    def record_success(self) -> None:
        self._failure_count = 0
        self._state = "closed"

    def record_failure(self) -> None:
        self._failure_count += 1
        if self._state == "half_open" or self._failure_count >= self.failure_threshold:
            self._state = "open"
            self._opened_at = time.monotonic()

    def reset(self) -> None:
        self._failure_count = 0
        self._state = "closed"
        self._opened_at = 0.0


# Shared circuit breakers for external services
_breakers: Dict[str, CircuitBreaker] = {
    "groq": CircuitBreaker("groq"),
    "gemini": CircuitBreaker("gemini"),
    "openrouter": CircuitBreaker("openrouter"),
    "ollama": CircuitBreaker("ollama"),
    "shopify": CircuitBreaker("shopify"),
}


def get_circuit_breaker(name: str) -> CircuitBreaker:
    key = name.lower().strip()
    if key not in _breakers:
        _breakers[key] = CircuitBreaker(key)
    return _breakers[key]


def get_all_circuit_breaker_states() -> Dict[str, str]:
    return {name: cb.state for name, cb in _breakers.items()}


class SlidingWindowRateLimiter:
    """Bounded per-IP sliding window rate limiter (zero external dependencies)."""

    def __init__(self, max_requests: int = 120, window_seconds: float = 60.0, max_clients: int = 10000):
        self.max_requests = max(1, max_requests)
        self.window_seconds = float(window_seconds)
        self.max_clients = max_clients
        self._hits: "collections.OrderedDict[str, Deque[float]]" = collections.OrderedDict()

    def allow(self, client_key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        dq = self._hits.get(client_key)
        if dq is None:
            if len(self._hits) >= self.max_clients:
                self._hits.popitem(last=False)
            dq = collections.deque()
            self._hits[client_key] = dq
        else:
            self._hits.move_to_end(client_key)

        while dq and dq[0] <= cutoff:
            dq.popleft()

        if len(dq) >= self.max_requests:
            retry_after = max(1, int(self.window_seconds - (now - dq[0])))
            return False, retry_after

        dq.append(now)
        return True, 0


_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_req = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now - window
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= max_req then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry = math.max(1, math.ceil(window - (now - tonumber(oldest[2] or now))))
    return {0, retry}
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, math.ceil(window) + 1)
return {1, 0}
"""


async def check_rate_limit_async(
    limiter: SlidingWindowRateLimiter,
    client_ip: str,
) -> tuple[bool, int]:
    """Enforce global Redis sliding-window rate limit when RATE_LIMIT_BACKEND=redis, else local."""
    if getattr(settings, "RATE_LIMIT_BACKEND", "memory") == "redis":
        from agentecom.core.redis_client import get_redis_client
        r = await get_redis_client()
        if r is not None:
            try:
                now = time.time()
                key = f"agentecom:rl:{client_ip}"
                res = await r.eval(
                    _SLIDING_WINDOW_LUA,
                    1,
                    key,
                    now,
                    limiter.window_seconds,
                    limiter.max_requests,
                    f"{now}:{uuid.uuid4().hex[:8]}",
                )
                return bool(int(res[0])), int(res[1])
            except Exception:
                pass
    return limiter.allow(client_ip)


class RequestIDAndMetricsMiddleware(BaseHTTPMiddleware):
    """Assigns/propagates X-Request-ID and records Prometheus request count & latency."""

    async def dispatch(self, request: Request, call_next):
        from agentecom.core.observability import request_id_var, metrics_registry

        incoming = request.headers.get("X-Request-ID", "")
        req_id = incoming if _VALID_REQ_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(req_id)
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = req_id
            return response
        finally:
            elapsed = time.perf_counter() - start
            metrics_registry.record_http_request(request.method, request.url.path, status_code, elapsed)
            request_id_var.reset(token)


class PayloadSizeLimitMiddleware(BaseHTTPMiddleware):
    """Rejects requests whose Content-Length exceeds MAX_REQUEST_BODY_BYTES with HTTP 413."""

    def __init__(self, app: ASGIApp, max_bytes: Optional[int] = None):
        super().__init__(app)
        self.max_bytes = max_bytes if max_bytes is not None else getattr(settings, "MAX_REQUEST_BODY_BYTES", 1024 * 1024)

    async def dispatch(self, request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl:
            try:
                if int(cl) > self.max_bytes:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": f"Request payload exceeds limit of {self.max_bytes} bytes."},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-IP sliding window rate limiter middleware (skips probes and metrics)."""

    def __init__(self, app: ASGIApp, limiter: Optional[SlidingWindowRateLimiter] = None):
        super().__init__(app)
        self.limiter = limiter or SlidingWindowRateLimiter(
            max_requests=getattr(settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 120),
            window_seconds=60.0,
        )

    async def dispatch(self, request: Request, call_next):
        if not getattr(settings, "RATE_LIMIT_ENABLED", True) or request.url.path in _PROBE_PATHS:
            return await call_next(request)

        client_ip = (request.client.host if request.client else "unknown") or "unknown"
        allowed, retry_after = await check_rate_limit_async(self.limiter, client_ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Please retry shortly."},
                headers={"Retry-After": str(retry_after)},
            )
        return await call_next(request)


class RequestTimeoutMiddleware(BaseHTTPMiddleware):
    """Enforces request execution timeout on non-streaming endpoints (HTTP 504)."""

    def __init__(self, app: ASGIApp, timeout_seconds: Optional[float] = None):
        super().__init__(app)
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else getattr(settings, "REQUEST_TIMEOUT_SECONDS", 60.0)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.endswith("/sse") or path.endswith("/stream") or path in _PROBE_PATHS:
            return await call_next(request)
        try:
            return await asyncio.wait_for(call_next(request), timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return JSONResponse(status_code=504, content={"detail": "Request timed out."})
