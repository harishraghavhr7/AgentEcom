"""
High-Performance Bounded Sharded LRU Cache with Surgical Tag Invalidation.

Fixes P1 bottlenecks:
- Bounded max size with true LRU eviction (OrderedDict).
- Cleans up reverse-index `_tag_to_keys` entries on expiry, overwrite, and LRU eviction.
- Surgical SKU/category invalidation no longer wipes the entire `search_results` tag.
- Striped per-shard asyncio locks eliminate global lock contention across concurrent reads/writes.
- Optional cross-process invalidation event log (`cache_invalidation_events` table) so
  API, MCP, and Worker containers stay consistent without requiring Redis.
"""

import asyncio
import datetime
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Set

from agentecom.config import settings

logger = logging.getLogger("agentecom.cache")


class CacheMetrics:
    def __init__(self):
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0
        self.invalidations: int = 0
        self.total_read_time_ms: float = 0.0

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return (self.hits / total) if total > 0 else 0.0

    @property
    def avg_read_latency_ms(self) -> float:
        return (self.total_read_time_ms / self.hits) if self.hits > 0 else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
            "hit_rate_pct": round(self.hit_rate * 100, 2),
            "invalidations": self.invalidations,
            "avg_hit_latency_ms": round(self.avg_read_latency_ms, 4),
        }


class CacheEntry:
    __slots__ = ("value", "expires_at", "tags")

    def __init__(self, value: Any, ttl_seconds: Optional[int] = None, tags: Optional[Set[str]] = None):
        self.value = value
        self.expires_at = time.time() + ttl_seconds if ttl_seconds else None
        self.tags = tags or set()

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at is None:
            return False
        return (now if now is not None else time.time()) > self.expires_at


class _CacheShard:
    """Independent LRU shard with its own reverse tag index and loop-safe lock."""

    def __init__(self, max_size: int):
        self.max_size = max(1, max_size)
        self._store: OrderedDict[str, CacheEntry] = OrderedDict()
        self._tag_to_keys: Dict[str, Set[str]] = {}
        self._actual_lock: Optional[asyncio.Lock] = None
        self._lock_loop = None

    @property
    def lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.Lock()
        if self._lock_loop != loop or self._actual_lock is None:
            self._lock_loop = loop
            self._actual_lock = asyncio.Lock()
        return self._actual_lock

    def _unlink_key_tags(self, key: str, entry: CacheEntry) -> None:
        """Remove key from all reverse-index tag sets and prune empty sets."""
        for tag in entry.tags:
            keys = self._tag_to_keys.get(tag)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    del self._tag_to_keys[tag]

    def _remove_entry(self, key: str) -> bool:
        entry = self._store.pop(key, None)
        if entry is None:
            return False
        self._unlink_key_tags(key, entry)
        return True


class AgentCache:
    """
    Bounded, sharded in-memory LRU cache with surgical reverse-tag invalidation
    and optional DB-backed cross-process invalidation propagation.
    """

    def __init__(self, max_size: Optional[int] = None, shard_count: Optional[int] = None):
        self.max_size = max(1, max_size if max_size is not None else getattr(settings, "CACHE_MAX_SIZE", 5000))
        self.shard_count = max(1, shard_count if shard_count is not None else getattr(settings, "CACHE_SHARD_COUNT", 16))
        per_shard = max(1, (self.max_size + self.shard_count - 1) // self.shard_count)
        self._shards: List[_CacheShard] = [_CacheShard(per_shard) for _ in range(self.shard_count)]
        self.metrics = CacheMetrics()
        self._instance_id = f"{os.getpid()}-{id(self)}"
        self._last_event_id: int = 0

    def _shard_for(self, key: str) -> _CacheShard:
        digest = hashlib.blake2b(key.encode("utf-8"), digest_size=4).digest()
        idx = int.from_bytes(digest, "little") % self.shard_count
        return self._shards[idx]

    @property
    def _store(self) -> Dict[str, CacheEntry]:
        """Read-only merged view across shards (backward compatibility for inspection/tests)."""
        merged: Dict[str, CacheEntry] = {}
        for shard in self._shards:
            merged.update(shard._store)
        return merged

    @property
    def _tag_to_keys(self) -> Dict[str, Set[str]]:
        """Read-only merged reverse-tag view across shards (backward compatibility for inspection/tests)."""
        merged: Dict[str, Set[str]] = {}
        for shard in self._shards:
            for tag, keys in shard._tag_to_keys.items():
                merged.setdefault(tag, set()).update(keys)
        return merged

    def _generate_search_key(self, query: str, filters: Dict[str, Any]) -> str:
        payload = f"{query.strip().lower()}:{json.dumps(filters, sort_keys=True)}"
        return f"search:{hashlib.sha256(payload.encode()).hexdigest()[:16]}"

    async def get(self, key: str) -> Optional[Any]:
        start = time.perf_counter()
        shard = self._shard_for(key)
        async with shard.lock:
            entry = shard._store.get(key)
            if entry is None:
                self.metrics.misses += 1
                return None

            if entry.is_expired():
                shard._remove_entry(key)
                self.metrics.misses += 1
                return None

            shard._store.move_to_end(key)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.metrics.hits += 1
            self.metrics.total_read_time_ms += elapsed_ms
            return entry.value

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = 3600,
        tags: Optional[List[str]] = None,
    ) -> None:
        shard = self._shard_for(key)
        tag_set = set(tags or [])
        async with shard.lock:
            # Clean up old tag associations if overwriting an existing key
            if key in shard._store:
                shard._remove_entry(key)

            # Evict oldest entries if shard is at capacity (also cleans up tag index)
            while len(shard._store) >= shard.max_size:
                oldest_key, oldest_entry = shard._store.popitem(last=False)
                shard._unlink_key_tags(oldest_key, oldest_entry)
                self.metrics.evictions += 1

            shard._store[key] = CacheEntry(value=value, ttl_seconds=ttl_seconds, tags=tag_set)
            for tag in tag_set:
                shard._tag_to_keys.setdefault(tag, set()).add(key)

    async def _invalidate_local_by_tag(self, tag: str) -> int:
        removed_count = 0
        for shard in self._shards:
            async with shard.lock:
                keys_to_remove = list(shard._tag_to_keys.pop(tag, ()))
                for key in keys_to_remove:
                    entry = shard._store.pop(key, None)
                    if entry is not None:
                        for other_tag in entry.tags:
                            if other_tag == tag:
                                continue
                            other_keys = shard._tag_to_keys.get(other_tag)
                            if other_keys is not None:
                                other_keys.discard(key)
                                if not other_keys:
                                    del shard._tag_to_keys[other_tag]
                        removed_count += 1
        self.metrics.invalidations += removed_count
        return removed_count

    async def invalidate_by_tag(self, tag: str, broadcast: bool = True) -> int:
        """
        Surgically invalidate all cache keys associated with a given tag across all shards,
        and publish an invalidation event so peer processes (API/MCP/Worker) stay synchronized.
        """
        removed = await self._invalidate_local_by_tag(tag)
        if broadcast:
            await self._publish_invalidation_event(tag)
        return removed

    async def invalidate_sku(self, sku: str) -> int:
        """
        Surgically invalidate product cache and only the search entries tagged with this SKU
        (does NOT wipe unrelated cached `search_results`).
        """
        return await self.invalidate_by_tag(f"sku:{sku}")

    async def invalidate_category(self, category_id: str) -> int:
        """
        Surgically invalidate category cache and only the search entries tagged with this category
        (does NOT wipe unrelated cached `search_results`).
        """
        return await self.invalidate_by_tag(f"category:{category_id}")

    async def clear(self, broadcast: bool = False) -> int:
        total_removed = 0
        for shard in self._shards:
            async with shard.lock:
                total_removed += len(shard._store)
                shard._store.clear()
                shard._tag_to_keys.clear()
        self.metrics.invalidations += max(1, total_removed)
        if broadcast:
            await self._publish_invalidation_event("__ALL__")
        return total_removed

    async def _publish_invalidation_event(self, tag: str) -> None:
        """Persist an invalidation event for cross-process cache synchronization (legacy polling; retired in Phase 5)."""
        if not getattr(settings, "LEGACY_POLLING_ENABLED", True):
            return
        try:
            from agentecom.db.database import AsyncSessionLocal
            from agentecom.db.models import CacheInvalidationEvent

            async with AsyncSessionLocal() as session:
                evt = CacheInvalidationEvent(tag=tag, origin=self._instance_id)
                session.add(evt)
                await session.commit()
                await session.refresh(evt)
                self._last_event_id = max(self._last_event_id, evt.id)
        except Exception as e:
            logger.debug(f"Skipped cross-process invalidation publish for '{tag}': {e}")

    async def sync_remote_invalidations(self) -> int:
        """Poll and apply invalidation events emitted by other processes (legacy polling; retired in Phase 5)."""
        if not getattr(settings, "LEGACY_POLLING_ENABLED", True):
            return 0
        try:
            from sqlalchemy import select
            from agentecom.db.database import AsyncSessionLocal
            from agentecom.db.models import CacheInvalidationEvent

            applied = 0
            async with AsyncSessionLocal() as session:
                stmt = (
                    select(CacheInvalidationEvent)
                    .where(CacheInvalidationEvent.id > self._last_event_id)
                    .order_by(CacheInvalidationEvent.id.asc())
                    .limit(200)
                )
                rows = (await session.execute(stmt)).scalars().all()
                for evt in rows:
                    self._last_event_id = max(self._last_event_id, evt.id)
                    if evt.origin == self._instance_id:
                        continue
                    if evt.tag == "__ALL__":
                        await self.clear(broadcast=False)
                        applied += 1
                    else:
                        applied += await self._invalidate_local_by_tag(evt.tag)
            return applied
        except Exception as e:
            logger.debug(f"Skipped remote invalidation sync: {e}")
            return 0


CACHE_INVALIDATE_CHANNEL = "agentecom:cache:invalidate"


class RedisAgentCache(AgentCache):
    """
    Redis-backed cache with L1 in-memory fallback, Redis Sets reverse-tag indexing,
    and Pub/Sub invalidation fan-out (`agentecom:cache:invalidate`).
    """

    def __init__(self, max_size: Optional[int] = None, shard_count: Optional[int] = None):
        super().__init__(max_size=max_size, shard_count=shard_count)
        self._key_prefix = "agentecom:cache:"
        self._tag_prefix = "agentecom:tag:"
        self._keytags_prefix = "agentecom:keytags:"
        self._pubsub_task: Optional[asyncio.Task] = None
        self._pubsub_running: bool = False

    @staticmethod
    def _use_redis() -> bool:
        return getattr(settings, "CACHE_BACKEND", "memory") == "redis"

    async def _redis(self):
        if not self._use_redis():
            return None
        from agentecom.core.redis_client import get_redis_client
        return await get_redis_client()

    async def get(self, key: str) -> Optional[Any]:
        r = await self._redis()
        if r is None:
            return await super().get(key)

        start = time.perf_counter()
        from agentecom.core.redis_client import record_redis_cache_outcome, record_redis_latency
        try:
            raw = await r.get(f"{self._key_prefix}{key}")
            elapsed_ms = (time.perf_counter() - start) * 1000
            record_redis_latency(elapsed_ms)
            if raw is None:
                self.metrics.misses += 1
                record_redis_cache_outcome(False)
                return None
            self.metrics.hits += 1
            self.metrics.total_read_time_ms += elapsed_ms
            record_redis_cache_outcome(True)
            return json.loads(raw)
        except Exception as e:
            record_redis_latency((time.perf_counter() - start) * 1000)
            logger.debug(f"Redis cache GET failed for '{key}', falling back to L1: {e}")
            return await super().get(key)

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = 3600,
        tags: Optional[List[str]] = None,
    ) -> None:
        r = await self._redis()
        if r is None:
            await super().set(key, value, ttl_seconds=ttl_seconds, tags=tags)
            return

        r_key = f"{self._key_prefix}{key}"
        kt_key = f"{self._keytags_prefix}{key}"
        tag_set = set(tags or [])
        ttl = max(1, int(ttl_seconds or 3600))
        payload = json.dumps(value, default=str)

        try:
            # Clean old reverse tag associations on overwrite
            old_tags = await r.smembers(kt_key)
            pipe = r.pipeline()
            for ot in old_tags or ():
                pipe.srem(f"{self._tag_prefix}{ot}", key)
            pipe.delete(kt_key)

            pipe.setex(r_key, ttl, payload)
            if tag_set:
                pipe.sadd(kt_key, *tag_set)
                pipe.expire(kt_key, ttl)
                for t in tag_set:
                    t_key = f"{self._tag_prefix}{t}"
                    pipe.sadd(t_key, key)
                    pipe.expire(t_key, ttl)
            await pipe.execute()
        except Exception as e:
            logger.debug(f"Redis cache SET failed for '{key}', falling back to L1: {e}")
            await super().set(key, value, ttl_seconds=ttl_seconds, tags=tags)

    async def invalidate_by_tag(self, tag: str, broadcast: bool = True) -> int:
        r = await self._redis()
        if r is None:
            return await super().invalidate_by_tag(tag, broadcast=broadcast)

        t_key = f"{self._tag_prefix}{tag}"
        try:
            keys = list(await r.smembers(t_key) or ())
            removed = 0
            if keys:
                pipe = r.pipeline()
                for k in keys:
                    old_tags = await r.smembers(f"{self._keytags_prefix}{k}")
                    for ot in old_tags or ():
                        if ot != tag:
                            pipe.srem(f"{self._tag_prefix}{ot}", k)
                    pipe.delete(f"{self._key_prefix}{k}")
                    pipe.delete(f"{self._keytags_prefix}{k}")
                    removed += 1
                pipe.delete(t_key)
                await pipe.execute()
            else:
                await r.delete(t_key)

            # Also clear matching keys from local L1 and fan out via Redis Pub/Sub
            removed_l1 = await self._invalidate_local_by_tag(tag)
            total_removed = max(removed, removed_l1)
            self.metrics.invalidations += total_removed
            if broadcast:
                await r.publish(
                    CACHE_INVALIDATE_CHANNEL,
                    json.dumps({"tag": tag, "origin": self._instance_id}),
                )
            return total_removed
        except Exception as e:
            logger.debug(f"Redis tag invalidation failed for '{tag}', falling back to L1: {e}")
            return await super().invalidate_by_tag(tag, broadcast=broadcast)

    async def clear(self, broadcast: bool = False) -> int:
        removed_l1 = await super().clear(broadcast=False)
        r = await self._redis()
        if r is not None:
            try:
                if broadcast:
                    await r.publish(
                        CACHE_INVALIDATE_CHANNEL,
                        json.dumps({"tag": "__ALL__", "origin": self._instance_id}),
                    )
            except Exception as e:
                logger.debug(f"Redis clear publish failed: {e}")
        return removed_l1

    async def apply_pubsub_invalidation(self, raw_message: Any) -> int:
        """Apply a single Redis Pub/Sub invalidation payload to local L1 cache."""
        if not raw_message:
            return 0
        try:
            data = json.loads(raw_message) if isinstance(raw_message, (str, bytes)) else raw_message
        except Exception:
            return 0
        if not isinstance(data, dict):
            return 0
        if data.get("origin") == self._instance_id:
            return 0
        tag = data.get("tag")
        if tag == "__ALL__":
            return await super().clear(broadcast=False)
        if tag:
            return await self._invalidate_local_by_tag(str(tag))
        return 0

    async def start_invalidation_listener(self) -> None:
        """Start background Redis Pub/Sub subscriber evicting stale L1 entries across replicas."""
        if self._pubsub_running or not self._use_redis():
            return
        self._pubsub_running = True
        self._pubsub_task = asyncio.create_task(self._pubsub_loop())

    async def stop_invalidation_listener(self) -> None:
        """Gracefully stop the Redis Pub/Sub invalidation subscriber task."""
        self._pubsub_running = False
        if self._pubsub_task is not None:
            self._pubsub_task.cancel()
            try:
                await self._pubsub_task
            except asyncio.CancelledError:
                pass
            self._pubsub_task = None

    async def _pubsub_loop(self) -> None:
        while self._pubsub_running:
            pubsub = None
            try:
                r = await self._redis()
                if r is None:
                    await asyncio.sleep(2.0)
                    continue
                pubsub = r.pubsub()
                await pubsub.subscribe(CACHE_INVALIDATE_CHANNEL)
                logger.info("Subscribed to Redis Pub/Sub invalidation channel '%s'.", CACHE_INVALIDATE_CHANNEL)
                while self._pubsub_running:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg and msg.get("data") is not None:
                        await self.apply_pubsub_invalidation(msg["data"])
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Redis Pub/Sub invalidation listener error; retrying: %s", e)
                await asyncio.sleep(2.0)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(CACHE_INVALIDATE_CHANNEL)
                        await pubsub.close()
                    except Exception:
                        pass

    async def sync_remote_invalidations(self) -> int:
        """Redis uses push Pub/Sub; only fall back to DB polling when Redis is unavailable."""
        if await self._redis() is not None:
            return 0
        return await super().sync_remote_invalidations()


# Global cache singleton (transparently uses Redis when CACHE_BACKEND=redis & REDIS_URL is set)
cache = RedisAgentCache()
