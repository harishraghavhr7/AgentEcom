"""
Transactional Outbox Pattern Helper & Relay for AgentEcom.

Guarantees atomic persistence of domain mutations + integration events in the SAME SQL
transaction so crashes, restarts, or downstream broker failures never cause dual-write drift.

Supports:
- `enqueue_outbox_event(db, ...)`: attaches an OutboxEvent row to the caller's session (NEVER commits).
- `execute_idempotent(consumer_name, event_id, handler)`: deduplicates via `processed_events`.
- `OutboxRelay`: atomic claiming (FOR UPDATE SKIP LOCKED on Postgres, conditional UPDATE on SQLite),
  pluggable sinks (`local`, `redis`, `rabbitmq`, `kafka`), exponential backoff, and DEAD state.
"""

import asyncio
import datetime
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentecom.config import settings
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import OutboxEvent, OutboxStatus, ProcessedEvent, utcnow_naive

logger = logging.getLogger("agentecom.outbox")

OutboxSink = Callable[[Dict[str, Any]], Awaitable[None]]


def _supports_skip_locked(db: AsyncSession) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name != "sqlite"


def enqueue_outbox_event(
    db: AsyncSession,
    aggregate_type: str,
    aggregate_id: str,
    event_type: str,
    payload: Optional[Dict[str, Any]] = None,
    delay_seconds: float = 0.0,
) -> OutboxEvent:
    """
    Stage a transactional outbox event inside the caller's active SQLAlchemy session.
    NEVER calls commit() — commits or rolls back atomically with the domain mutation.
    """
    now = utcnow_naive()
    available_at = now + datetime.timedelta(seconds=max(0.0, float(delay_seconds)))
    event = OutboxEvent(
        aggregate_type=str(aggregate_type),
        aggregate_id=str(aggregate_id),
        event_type=str(event_type),
        payload_json=json.dumps(payload or {}, default=str),
        status=OutboxStatus.PENDING,
        attempts=0,
        available_at=available_at,
        created_at=now,
    )
    db.add(event)
    return event


async def execute_idempotent(
    consumer_name: str,
    event_id: int,
    handler: Callable[[], Awaitable[Any]],
) -> bool:
    """
    Execute `handler()` exactly once per (consumer_name, event_id) using `processed_events`.
    Returns True if executed, False if already processed (duplicate delivery).
    """
    async with AsyncSessionLocal() as db:
        existing = (
            await db.execute(
                select(ProcessedEvent.id).where(
                    ProcessedEvent.consumer_name == consumer_name,
                    ProcessedEvent.event_id == event_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return False

    # Execute handler; record completion marker atomically after success
    await handler()

    async with AsyncSessionLocal() as db:
        try:
            db.add(ProcessedEvent(consumer_name=consumer_name, event_id=event_id, processed_at=utcnow_naive()))
            await db.commit()
            return True
        except IntegrityError:
            await db.rollback()
            return False


async def _default_local_sink(event: Dict[str, Any]) -> None:
    """
    Built-in zero-infra local sink handling cache invalidation, indexing triggers,
    and delayed checkout expiration idempotently.
    """
    event_id = int(event["id"])
    event_type = event["event_type"]
    payload = event.get("payload") or {}

    async def _handle():
        from agentecom.core.cache import cache

        if event_type == "cache.invalidate":
            for sku in payload.get("skus") or []:
                await cache.invalidate_sku(sku)
            for cat in payload.get("categories") or []:
                await cache.invalidate_category(cat)
            for tag in payload.get("tags") or []:
                await cache.invalidate_by_tag(tag)
            return

        if event_type in ("product.created", "product.updated", "product.upserted"):
            from agentecom.search.worker import index_worker

            product_id = payload.get("product_id")
            if product_id is not None:
                await index_worker.enqueue_job("INDEX_PRODUCT", {"product_id": int(product_id)})
            for sku in payload.get("skus") or ([payload["sku"]] if payload.get("sku") else []):
                await cache.invalidate_sku(sku)
            for cat in payload.get("categories") or ([payload["category"]] if payload.get("category") else []):
                await cache.invalidate_category(cat)
            if payload.get("old_category") and payload.get("old_category") != payload.get("category"):
                await cache.invalidate_category(payload["old_category"])
            return

        if event_type == "product.deleted":
            from agentecom.search.worker import index_worker

            skus = payload.get("skus") or ([payload["sku"]] if payload.get("sku") else [])
            for sku in skus:
                await cache.invalidate_sku(sku)
                await index_worker.enqueue_job("DELETE_PRODUCT", {"sku": sku})
            for cat in payload.get("categories") or ([payload["category"]] if payload.get("category") else []):
                await cache.invalidate_category(cat)
            return

        if event_type == "inventory.updated":
            for sku in payload.get("skus") or ([payload["sku"]] if payload.get("sku") else []):
                await cache.invalidate_sku(sku)
            return

        if event_type == "checkout.expire_due":
            from agentecom.core.checkout import checkout_manager

            session_id = payload.get("session_id") or event.get("aggregate_id")
            if session_id:
                async with AsyncSessionLocal() as db:
                    await checkout_manager.expire_session_by_id(db, str(session_id))
            return

        if event_type in ("checkout.expired", "order.confirmed", "order.cancelled", "order.item_swapped"):
            for sku in payload.get("skus") or []:
                await cache.invalidate_sku(sku)
            return

        # Domain events ready for Phase 2-4 external broker sinks (Redis/RabbitMQ/Kafka)
        logger.info(
            "Outbox event dispatched to local sink: id=%s type=%s aggregate=%s:%s",
            event_id,
            event_type,
            event.get("aggregate_type"),
            event.get("aggregate_id"),
        )

    await execute_idempotent(consumer_name="local", event_id=event_id, handler=_handle)


async def _default_redis_sink(event: Dict[str, Any]) -> None:
    """Publish outbox events to Redis Pub/Sub (cache invalidations & domain notifications)."""
    from agentecom.core.redis_client import get_redis_client
    from agentecom.core.cache import CACHE_INVALIDATE_CHANNEL

    r = await get_redis_client()
    if r is None:
        return

    event_type = event["event_type"]
    payload = event.get("payload") or {}
    if event_type == "cache.invalidate":
        for sku in payload.get("skus") or []:
            await r.publish(CACHE_INVALIDATE_CHANNEL, json.dumps({"tag": f"sku:{sku}", "origin": "outbox_relay"}))
        for cat in payload.get("categories") or []:
            await r.publish(CACHE_INVALIDATE_CHANNEL, json.dumps({"tag": f"category:{cat}", "origin": "outbox_relay"}))
        for tag in payload.get("tags") or []:
            await r.publish(CACHE_INVALIDATE_CHANNEL, json.dumps({"tag": tag, "origin": "outbox_relay"}))
    else:
        await r.publish(f"agentecom:events:{event_type}", json.dumps(event, default=str))


async def _default_rabbitmq_sink(event: Dict[str, Any]) -> None:
    """Publish outbox events to RabbitMQ with publisher confirms and persistent delivery mode."""
    from agentecom.core.rabbitmq import is_rabbitmq_enabled, publish_message, route_outbox_event

    if not is_rabbitmq_enabled():
        return
    route = route_outbox_event(event)
    if route is None:
        return
    exchange_name, routing_key, ttl_ms = route
    ok = await publish_message(
        exchange_name=exchange_name,
        routing_key=routing_key,
        payload=event,
        headers={
            "x-event-id": str(event["id"]),
            "x-event-type": str(event["event_type"]),
            "x-original-routing-key": routing_key,
        },
        ttl_ms=ttl_ms,
    )
    if not ok:
        raise RuntimeError(f"RabbitMQ publish failed for outbox event id={event['id']}")


async def _default_kafka_sink(event: Dict[str, Any]) -> None:
    """Publish committed domain events from `outbox_events` to Kafka with partition-key ordering."""
    from agentecom.core.kafka_producer import (
        build_event_envelope,
        is_kafka_enabled,
        publish_event,
        route_outbox_to_kafka,
    )

    if not is_kafka_enabled():
        return
    route = route_outbox_to_kafka(event)
    if route is None:
        return
    topic, partition_key = route
    envelope = build_event_envelope(
        event_id=event["id"],
        event_type=event["event_type"],
        aggregate_id=event["aggregate_id"],
        payload=event.get("payload"),
    )
    ok = await publish_event(topic, partition_key, envelope)
    if not ok:
        raise RuntimeError(f"Kafka publish failed for outbox event id={event['id']}")


class OutboxRelay:
    """
    Polls due PENDING rows from `outbox_events` and dispatches them to pluggable sinks
    with exponential backoff retries and dead-letter (`DEAD`) transition.
    """

    def __init__(
        self,
        max_attempts: Optional[int] = None,
        batch_size: Optional[int] = None,
        base_backoff_seconds: Optional[float] = None,
        poll_interval_seconds: Optional[float] = None,
    ):
        self.max_attempts = max_attempts if max_attempts is not None else getattr(settings, "OUTBOX_MAX_ATTEMPTS", 5)
        self.batch_size = batch_size if batch_size is not None else getattr(settings, "OUTBOX_BATCH_SIZE", 50)
        self.base_backoff_seconds = (
            base_backoff_seconds
            if base_backoff_seconds is not None
            else getattr(settings, "OUTBOX_BASE_BACKOFF_SECONDS", 2.0)
        )
        self.poll_interval_seconds = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else getattr(settings, "OUTBOX_POLL_INTERVAL_SECONDS", 1.0)
        )
        self._sinks: Dict[str, OutboxSink] = {
            "local": _default_local_sink,
            "redis": _default_redis_sink,
            "rabbitmq": _default_rabbitmq_sink,
            "kafka": _default_kafka_sink,
        }
        self._task: Optional[asyncio.Task] = None
        self._running = False

    def register_sink(self, name: str, sink: OutboxSink) -> None:
        """Register an external publisher sink (e.g., 'redis', 'rabbitmq', 'kafka')."""
        self._sinks[name.lower().strip()] = sink

    def unregister_sink(self, name: str) -> None:
        self._sinks.pop(name.lower().strip(), None)

    def _active_sink_names(self) -> List[str]:
        configured = getattr(settings, "OUTBOX_RELAY_SINKS", "local")
        names = [n.strip().lower() for n in configured.split(",") if n.strip()]
        return [n for n in names if n in self._sinks] or ["local"]

    async def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._run_loop())
            logger.info("OutboxRelay started (sinks=%s, max_attempts=%s).", self._active_sink_names(), self.max_attempts)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while self._running:
            try:
                processed = await self.process_batch()
                if processed == 0:
                    await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("OutboxRelay loop error: %s", e, exc_info=True)
                await asyncio.sleep(self.poll_interval_seconds)

    async def _claim_due_events(self, limit: int) -> List[Dict[str, Any]]:
        now = utcnow_naive()
        claimed: List[Dict[str, Any]] = []

        async with AsyncSessionLocal() as db:
            if _supports_skip_locked(db):
                # PostgreSQL / MySQL 8+: safe concurrent claiming via FOR UPDATE SKIP LOCKED
                stmt = (
                    select(OutboxEvent)
                    .where(OutboxEvent.status == OutboxStatus.PENDING, OutboxEvent.available_at <= now)
                    .order_by(OutboxEvent.available_at.asc(), OutboxEvent.id.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                rows = (await db.execute(stmt)).scalars().all()
                for row in rows:
                    row.status = OutboxStatus.PROCESSING
                    row.attempts = int(row.attempts or 0) + 1
                    claimed.append({
                        "id": row.id,
                        "aggregate_type": row.aggregate_type,
                        "aggregate_id": row.aggregate_id,
                        "event_type": row.event_type,
                        "payload": json.loads(row.payload_json or "{}"),
                        "attempts": row.attempts,
                    })
                if rows:
                    await db.commit()
            else:
                # SQLite: atomic conditional UPDATE per candidate row
                stmt = (
                    select(OutboxEvent.id, OutboxEvent.attempts)
                    .where(OutboxEvent.status == OutboxStatus.PENDING, OutboxEvent.available_at <= now)
                    .order_by(OutboxEvent.available_at.asc(), OutboxEvent.id.asc())
                    .limit(limit)
                )
                candidates = (await db.execute(stmt)).all()
                for cand_id, cand_attempts in candidates:
                    next_attempts = int(cand_attempts or 0) + 1
                    upd = await db.execute(
                        update(OutboxEvent)
                        .where(OutboxEvent.id == cand_id, OutboxEvent.status == OutboxStatus.PENDING)
                        .values(status=OutboxStatus.PROCESSING, attempts=next_attempts)
                    )
                    if upd.rowcount:
                        row = (await db.execute(select(OutboxEvent).where(OutboxEvent.id == cand_id))).scalar_one()
                        claimed.append({
                            "id": row.id,
                            "aggregate_type": row.aggregate_type,
                            "aggregate_id": row.aggregate_id,
                            "event_type": row.event_type,
                            "payload": json.loads(row.payload_json or "{}"),
                            "attempts": next_attempts,
                        })
                if claimed:
                    await db.commit()

        return claimed

    async def process_batch(self, limit: Optional[int] = None) -> int:
        """Claim and dispatch up to `limit` due outbox events. Returns number attempted."""
        events = await self._claim_due_events(limit or self.batch_size)
        if not events:
            return 0

        sink_names = self._active_sink_names()
        for event in events:
            event_id = event["id"]
            attempts = event["attempts"]
            try:
                for sink_name in sink_names:
                    sink = self._sinks[sink_name]
                    await sink(event)

                async with AsyncSessionLocal() as db:
                    await db.execute(
                        update(OutboxEvent)
                        .where(OutboxEvent.id == event_id)
                        .values(
                            status=OutboxStatus.PUBLISHED,
                            published_at=utcnow_naive(),
                            last_error=None,
                        )
                    )
                    await db.commit()
            except Exception as e:
                err_msg = f"{type(e).__name__}: {str(e)}"[:500]
                is_dead = attempts >= self.max_attempts
                next_status = OutboxStatus.DEAD if is_dead else OutboxStatus.PENDING
                delay = self.base_backoff_seconds * (2 ** max(0, attempts - 1))
                next_available = utcnow_naive() + datetime.timedelta(seconds=delay)

                if is_dead:
                    logger.error("Outbox event id=%s moved to DEAD after %s attempts: %s", event_id, attempts, err_msg)
                else:
                    logger.warning(
                        "Outbox event id=%s failed (attempt %s/%s), retrying in %.1fs: %s",
                        event_id,
                        attempts,
                        self.max_attempts,
                        delay,
                        err_msg,
                    )

                async with AsyncSessionLocal() as db:
                    await db.execute(
                        update(OutboxEvent)
                        .where(OutboxEvent.id == event_id)
                        .values(
                            status=next_status,
                            available_at=next_available,
                            last_error=err_msg,
                        )
                    )
                    await db.commit()

        return len(events)

    async def get_metrics(self) -> Dict[str, Any]:
        """Return counts by outbox status plus oldest pending age (seconds) and refresh cache."""
        global _last_outbox_metrics
        try:
            async with AsyncSessionLocal() as db:
                rows = (
                    await db.execute(
                        select(OutboxEvent.status, func.count(OutboxEvent.id)).group_by(OutboxEvent.status)
                    )
                ).all()
                counts: Dict[str, Any] = {s.value: 0 for s in OutboxStatus}
                for st, cnt in rows:
                    key = st.value if hasattr(st, "value") else str(st)
                    counts[key] = int(cnt)

                oldest_created = (
                    await db.execute(
                        select(func.min(OutboxEvent.created_at)).where(
                            OutboxEvent.status == OutboxStatus.PENDING
                        )
                    )
                ).scalar_one_or_none()
                oldest_age = (
                    max(0.0, (utcnow_naive() - oldest_created).total_seconds())
                    if oldest_created is not None
                    else 0.0
                )
                counts["oldest_pending_age_seconds"] = round(oldest_age, 3)

                for k in counts:
                    _last_outbox_metrics[k] = float(counts[k])
                return counts
        except Exception:
            fallback: Dict[str, Any] = {s.value: 0 for s in OutboxStatus}
            fallback["oldest_pending_age_seconds"] = 0.0
            return fallback


_last_outbox_metrics: Dict[str, float] = {
    "PENDING": 0.0,
    "PROCESSING": 0.0,
    "PUBLISHED": 0.0,
    "FAILED": 0.0,
    "DEAD": 0.0,
    "oldest_pending_age_seconds": 0.0,
}


def get_outbox_metrics_snapshot() -> Dict[str, float]:
    """Synchronous snapshot of last refreshed outbox metrics for Prometheus /metrics scrape."""
    return dict(_last_outbox_metrics)


async def reclaim_stale_processing_events(stale_after_seconds: Optional[float] = None) -> int:
    """
    Recover outbox rows left in PROCESSING after a mid-batch worker crash/kill.
    Resets them back to PENDING so another worker can safely reprocess them idempotently.
    """
    cutoff_seconds = (
        float(stale_after_seconds)
        if stale_after_seconds is not None
        else float(getattr(settings, "OUTBOX_STALE_PROCESSING_SECONDS", 300))
    )
    cutoff = utcnow_naive() - datetime.timedelta(seconds=max(0.0, cutoff_seconds))
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.status == OutboxStatus.PROCESSING, OutboxEvent.available_at <= cutoff)
            .values(status=OutboxStatus.PENDING, available_at=utcnow_naive())
        )
        await db.commit()
        reclaimed = int(res.rowcount or 0)
        if reclaimed:
            logger.warning("Reclaimed %s stale PROCESSING outbox events back to PENDING.", reclaimed)
        return reclaimed


async def run_outbox_housekeeping(
    outbox_retention_days: Optional[int] = None,
    processed_retention_days: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, int]:
    """
    Daily purge of old PUBLISHED `outbox_events` and aged `processed_events`.
    Never deletes PENDING, PROCESSING, FAILED, or DEAD outbox rows.
    """
    ob_days = int(
        outbox_retention_days
        if outbox_retention_days is not None
        else getattr(settings, "OUTBOX_RETENTION_DAYS", 7)
    )
    pe_days = int(
        processed_retention_days
        if processed_retention_days is not None
        else getattr(settings, "PROCESSED_EVENTS_RETENTION_DAYS", 30)
    )
    now = utcnow_naive()
    ob_cutoff = now - datetime.timedelta(days=max(0, ob_days))
    pe_cutoff = now - datetime.timedelta(days=max(0, pe_days))

    async with AsyncSessionLocal() as db:
        ob_filter = (
            OutboxEvent.status == OutboxStatus.PUBLISHED,
            OutboxEvent.published_at.is_not(None),
            OutboxEvent.published_at < ob_cutoff,
        )
        pe_filter = (ProcessedEvent.processed_at < pe_cutoff,)

        if dry_run:
            ob_cnt = int((await db.execute(select(func.count(OutboxEvent.id)).where(*ob_filter))).scalar() or 0)
            pe_cnt = int((await db.execute(select(func.count(ProcessedEvent.id)).where(*pe_filter))).scalar() or 0)
            return {"outbox_deleted": ob_cnt, "processed_deleted": pe_cnt, "dry_run": 1}

        ob_res = await db.execute(delete(OutboxEvent).where(*ob_filter))
        pe_res = await db.execute(delete(ProcessedEvent).where(*pe_filter))
        await db.commit()
        stats = {
            "outbox_deleted": int(ob_res.rowcount or 0),
            "processed_deleted": int(pe_res.rowcount or 0),
            "dry_run": 0,
        }
        logger.info("Outbox housekeeping completed: %s", stats)
        return stats


outbox_relay = OutboxRelay()
