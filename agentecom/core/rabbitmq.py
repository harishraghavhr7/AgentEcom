"""
RabbitMQ Topology, Publisher-Confirm Client & Reliable Consumer Helper (Phase 3).

Topology:
- `agentecom.jobs` (topic)     -> `catalog.index.q` (`product.created`, `product.updated`, `product.deleted`, `catalog.reindex`) -> DLQ: `catalog.index.dlq`
- `agentecom.webhooks` (direct) -> `shopify.webhooks.q` (`shopify.products`, `shopify.inventory`) -> DLQ: `shopify.webhooks.dlq`
- `agentecom.delays` (direct)  -> `checkout.expire.wait.q` (`checkout.expire_due`, per-msg TTL -> DLX to `checkout.expire.q`)
- `agentecom.orders` (topic)   -> `orders.rma.q`, `orders.notify.q`, `orders.shopify_sync.q` (`order.*`, `return.*`) -> DLQ: `orders.dlq`
- `agentecom.merchant` (direct) -> `merchant.bulk_stock.q` (`inventory.bulk_adjust`) -> DLQ: `merchant.bulk_stock.dlq`

Supports publisher confirms (`delivery_mode=2`), prefetch=8, manual ACK/NACK with retry backoff -> DLQ,
queue depth / DLQ metric reporting, lazy `aio_pika` import, and test-broker override hook.
"""

import asyncio
import json
import logging
import weakref
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from agentecom.config import settings

logger = logging.getLogger("agentecom.rabbitmq")

# Exchange & Queue Constants
EXCHANGE_JOBS = "agentecom.jobs"
EXCHANGE_WEBHOOKS = "agentecom.webhooks"
EXCHANGE_DELAYS = "agentecom.delays"
EXCHANGE_ORDERS = "agentecom.orders"
EXCHANGE_MERCHANT = "agentecom.merchant"
EXCHANGE_DLX = "agentecom.dlx"

QUEUE_CATALOG_INDEX = "catalog.index.q"
QUEUE_CATALOG_INDEX_DLQ = "catalog.index.dlq"

QUEUE_SHOPIFY_WEBHOOKS = "shopify.webhooks.q"
QUEUE_SHOPIFY_WEBHOOKS_DLQ = "shopify.webhooks.dlq"

QUEUE_CHECKOUT_EXPIRE_WAIT = "checkout.expire.wait.q"
QUEUE_CHECKOUT_EXPIRE = "checkout.expire.q"
QUEUE_CHECKOUT_EXPIRE_DLQ = "checkout.expire.dlq"

QUEUE_ORDERS_RMA = "orders.rma.q"
QUEUE_ORDERS_NOTIFY = "orders.notify.q"
QUEUE_ORDERS_SHOPIFY_SYNC = "orders.shopify_sync.q"
QUEUE_ORDERS_DLQ = "orders.dlq"

QUEUE_MERCHANT_BULK_STOCK = "merchant.bulk_stock.q"
QUEUE_MERCHANT_BULK_STOCK_DLQ = "merchant.bulk_stock.dlq"

ALL_DLQS = (
    QUEUE_CATALOG_INDEX_DLQ,
    QUEUE_SHOPIFY_WEBHOOKS_DLQ,
    QUEUE_CHECKOUT_EXPIRE_DLQ,
    QUEUE_ORDERS_DLQ,
    QUEUE_MERCHANT_BULK_STOCK_DLQ,
)

QUEUE_TO_DLQ: Dict[str, str] = {
    QUEUE_CATALOG_INDEX: QUEUE_CATALOG_INDEX_DLQ,
    QUEUE_SHOPIFY_WEBHOOKS: QUEUE_SHOPIFY_WEBHOOKS_DLQ,
    QUEUE_CHECKOUT_EXPIRE: QUEUE_CHECKOUT_EXPIRE_DLQ,
    QUEUE_ORDERS_RMA: QUEUE_ORDERS_DLQ,
    QUEUE_ORDERS_NOTIFY: QUEUE_ORDERS_DLQ,
    QUEUE_ORDERS_SHOPIFY_SYNC: QUEUE_ORDERS_DLQ,
    QUEUE_MERCHANT_BULK_STOCK: QUEUE_MERCHANT_BULK_STOCK_DLQ,
}

DLQ_TO_TARGET: Dict[str, Tuple[str, str]] = {
    QUEUE_CATALOG_INDEX_DLQ: (EXCHANGE_JOBS, "product.updated"),
    QUEUE_SHOPIFY_WEBHOOKS_DLQ: (EXCHANGE_WEBHOOKS, "shopify.products"),
    QUEUE_CHECKOUT_EXPIRE_DLQ: (EXCHANGE_DELAYS, "checkout.expire.ready"),
    QUEUE_ORDERS_DLQ: (EXCHANGE_ORDERS, "order.replay"),
    QUEUE_MERCHANT_BULK_STOCK_DLQ: (EXCHANGE_MERCHANT, "inventory.bulk_adjust"),
}

# In-memory DLQ / queue depth cache exported via Prometheus `/metrics`
_dlq_counts: Dict[str, int] = {q: 0 for q in ALL_DLQS}
_queue_depths: Dict[str, int] = {}

_connections: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Tuple[Any, Any, bool]]" = (
    weakref.WeakKeyDictionary()
)
_broker_override: Optional[Any] = None

MessageHandler = Callable[[str, Dict[str, Any], Dict[str, Any]], Awaitable[None]]


def set_rabbitmq_broker_override(broker: Optional[Any]) -> None:
    """Inject a fake/in-memory RabbitMQ broker adapter for unit tests."""
    global _broker_override
    _broker_override = broker


def is_rabbitmq_enabled() -> bool:
    if _broker_override is not None:
        return True
    return (
        getattr(settings, "JOB_QUEUE_BACKEND", "db") == "rabbitmq"
        and bool(getattr(settings, "RABBITMQ_URL", None))
    )


def get_dlq_metrics() -> Dict[str, int]:
    return dict(_dlq_counts)


def get_queue_depths() -> Dict[str, int]:
    return dict(_queue_depths)


def set_dlq_metric(queue_name: str, count: int) -> None:
    _dlq_counts[queue_name] = max(0, int(count))


def route_outbox_event(event: Dict[str, Any]) -> Optional[Tuple[str, str, Optional[int]]]:
    """
    Map an outbox event dictionary to `(exchange_name, routing_key, ttl_ms)`.
    Returns None for events that don't require RabbitMQ dispatch.
    """
    et = str(event.get("event_type", "")).strip()
    payload = event.get("payload") or {}

    if et in ("product.created", "product.updated", "product.upserted", "product.deleted", "catalog.reindex"):
        return (EXCHANGE_JOBS, et, None)

    if et == "checkout.expire_due":
        ttl_seconds = payload.get("ttl_seconds")
        ttl_ms = int(float(ttl_seconds) * 1000) if ttl_seconds is not None else int(settings.CHECKOUT_SESSION_TTL_MINUTES * 60 * 1000)
        return (EXCHANGE_DELAYS, "checkout.expire_due", max(1000, ttl_ms))

    if et.startswith("order.") or et.startswith("return."):
        return (EXCHANGE_ORDERS, et, None)

    if et == "inventory.bulk_adjust":
        return (EXCHANGE_MERCHANT, "inventory.bulk_adjust", None)

    return None


async def declare_topology(channel: Any) -> Dict[str, Any]:
    """Declare all exchanges, queues, DLQs, and TTL/DLX bindings idempotently."""
    import aio_pika  # type: ignore

    dlx = await channel.declare_exchange(EXCHANGE_DLX, aio_pika.ExchangeType.DIRECT, durable=True)
    jobs_ex = await channel.declare_exchange(EXCHANGE_JOBS, aio_pika.ExchangeType.TOPIC, durable=True)
    webhooks_ex = await channel.declare_exchange(EXCHANGE_WEBHOOKS, aio_pika.ExchangeType.DIRECT, durable=True)
    delays_ex = await channel.declare_exchange(EXCHANGE_DELAYS, aio_pika.ExchangeType.DIRECT, durable=True)
    orders_ex = await channel.declare_exchange(EXCHANGE_ORDERS, aio_pika.ExchangeType.TOPIC, durable=True)
    merchant_ex = await channel.declare_exchange(EXCHANGE_MERCHANT, aio_pika.ExchangeType.DIRECT, durable=True)

    # Declare DLQs bound to DLX
    for dlq_name in ALL_DLQS:
        dlq = await channel.declare_queue(dlq_name, durable=True)
        await dlq.bind(dlx, routing_key=dlq_name)

    # 1. Catalog Indexing Queue (prefetch=8 via channel QoS)
    cat_q = await channel.declare_queue(
        QUEUE_CATALOG_INDEX,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_CATALOG_INDEX_DLQ},
    )
    for rk in ("product.created", "product.updated", "product.upserted", "product.deleted", "catalog.reindex"):
        await cat_q.bind(jobs_ex, routing_key=rk)

    # 2. Shopify Webhooks Queue
    wh_q = await channel.declare_queue(
        QUEUE_SHOPIFY_WEBHOOKS,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_SHOPIFY_WEBHOOKS_DLQ},
    )
    await wh_q.bind(webhooks_ex, routing_key="shopify.products")
    await wh_q.bind(webhooks_ex, routing_key="shopify.inventory")

    # 3. Delayed Checkout Expiry (Wait queue TTL -> dead-letters directly to checkout.expire.q!)
    exp_q = await channel.declare_queue(
        QUEUE_CHECKOUT_EXPIRE,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_CHECKOUT_EXPIRE_DLQ},
    )
    await exp_q.bind(delays_ex, routing_key="checkout.expire.ready")

    wait_q = await channel.declare_queue(
        QUEUE_CHECKOUT_EXPIRE_WAIT,
        durable=True,
        arguments={
            "x-dead-letter-exchange": EXCHANGE_DELAYS,
            "x-dead-letter-routing-key": "checkout.expire.ready",
        },
    )
    await wait_q.bind(delays_ex, routing_key="checkout.expire_due")

    # 4. Orders & Returns fan-out queues
    rma_q = await channel.declare_queue(
        QUEUE_ORDERS_RMA,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_ORDERS_DLQ},
    )
    await rma_q.bind(orders_ex, routing_key="return.*")

    notify_q = await channel.declare_queue(
        QUEUE_ORDERS_NOTIFY,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_ORDERS_DLQ},
    )
    await notify_q.bind(orders_ex, routing_key="order.*")
    await notify_q.bind(orders_ex, routing_key="return.*")

    sync_q = await channel.declare_queue(
        QUEUE_ORDERS_SHOPIFY_SYNC,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_ORDERS_DLQ},
    )
    await sync_q.bind(orders_ex, routing_key="order.*")

    # 5. Merchant Bulk Stock Queue
    bulk_q = await channel.declare_queue(
        QUEUE_MERCHANT_BULK_STOCK,
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE_DLX, "x-dead-letter-routing-key": QUEUE_MERCHANT_BULK_STOCK_DLQ},
    )
    await bulk_q.bind(merchant_ex, routing_key="inventory.bulk_adjust")

    return {
        EXCHANGE_JOBS: jobs_ex,
        EXCHANGE_WEBHOOKS: webhooks_ex,
        EXCHANGE_DELAYS: delays_ex,
        EXCHANGE_ORDERS: orders_ex,
        EXCHANGE_MERCHANT: merchant_ex,
        EXCHANGE_DLX: dlx,
    }


async def _get_channel_and_exchanges() -> Optional[Tuple[Any, Dict[str, Any]]]:
    url = getattr(settings, "RABBITMQ_URL", None)
    if not url:
        return None
    loop = asyncio.get_running_loop()
    entry = _connections.get(loop)
    if entry is not None:
        conn, channel, _ = entry
        if not getattr(conn, "is_closed", False):
            exchanges = entry[2]
            return channel, exchanges

    try:
        import aio_pika  # type: ignore
    except ImportError:
        logger.warning("RABBITMQ_URL is set, but 'aio-pika' is not installed. Falling back to DB queue.")
        return None

    conn = await aio_pika.connect_robust(url)
    # Publisher confirms enabled for guaranteed delivery
    channel = await conn.channel(publisher_confirms=True)
    await channel.set_qos(prefetch_count=int(getattr(settings, "RABBITMQ_PREFETCH_COUNT", 8)))
    exchanges = await declare_topology(channel)
    _connections[loop] = (conn, channel, exchanges)
    return channel, exchanges


async def publish_message(
    exchange_name: str,
    routing_key: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, Any]] = None,
    ttl_ms: Optional[int] = None,
) -> bool:
    """
    Publish a persistent JSON message (`delivery_mode=2`) with publisher confirms.
    Returns True on broker confirm, False if RabbitMQ is unconfigured/unavailable.
    """
    if _broker_override is not None:
        return bool(
            await _broker_override.publish(
                exchange=exchange_name,
                routing_key=routing_key,
                payload=payload,
                headers=headers or {},
                ttl_ms=ttl_ms,
                delivery_mode=2,
            )
        )

    res = await _get_channel_and_exchanges()
    if res is None:
        return False

    _, exchanges = res
    exchange = exchanges.get(exchange_name)
    if exchange is None:
        raise KeyError(f"Unknown RabbitMQ exchange '{exchange_name}'")

    import aio_pika  # type: ignore

    msg_headers = dict(headers or {})
    msg = aio_pika.Message(
        body=json.dumps(payload, default=str).encode("utf-8"),
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        headers=msg_headers,
        expiration=(ttl_ms / 1000.0) if ttl_ms is not None else None,
    )
    await exchange.publish(msg, routing_key=routing_key)
    return True


async def handle_with_retry_and_dlq(
    queue_name: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, Any]],
    handler: MessageHandler,
    max_retries: Optional[int] = None,
    retry_base_seconds: Optional[float] = None,
) -> str:
    """
    Execute a consumer handler with bounded retries (`x-retry-count` header) and backoff.
    Returns outcome: 'ack' | 'retried' | 'dlq'.
    """
    hdrs = dict(headers or {})
    retries = int(hdrs.get("x-retry-count", 0))
    limit = max_retries if max_retries is not None else int(getattr(settings, "RABBITMQ_MAX_RETRIES", 3))
    base_delay = retry_base_seconds if retry_base_seconds is not None else float(getattr(settings, "RABBITMQ_RETRY_BASE_SECONDS", 2.0))

    try:
        await handler(queue_name, payload, hdrs)
        return "ack"
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {str(exc)}"[:300]
        if retries < limit:
            next_retry = retries + 1
            delay_ms = int(base_delay * (2 ** retries) * 1000)
            hdrs["x-retry-count"] = next_retry
            hdrs["x-last-error"] = err_text
            logger.warning(
                "RabbitMQ job on %s failed (retry %s/%s in %sms): %s",
                queue_name,
                next_retry,
                limit,
                delay_ms,
                err_text,
            )
            await asyncio.sleep(min(delay_ms / 1000.0, 0.05))  # short async yield for in-process retries
            target_ex = (
                EXCHANGE_WEBHOOKS if queue_name == QUEUE_SHOPIFY_WEBHOOKS else
                EXCHANGE_MERCHANT if queue_name == QUEUE_MERCHANT_BULK_STOCK else
                EXCHANGE_ORDERS if queue_name.startswith("orders.") else
                EXCHANGE_DELAYS if queue_name == QUEUE_CHECKOUT_EXPIRE else
                EXCHANGE_JOBS
            )
            await publish_message(
                exchange_name=target_ex,
                routing_key=str(hdrs.get("x-original-routing-key") or queue_name.replace(".q", "")),
                payload=payload,
                headers=hdrs,
            )
            return "retried"

        dlq_name = QUEUE_TO_DLQ.get(queue_name, QUEUE_CATALOG_INDEX_DLQ)
        hdrs["x-dead-letter-reason"] = err_text
        hdrs["x-original-queue"] = queue_name
        await publish_message(
            exchange_name=EXCHANGE_DLX,
            routing_key=dlq_name,
            payload=payload,
            headers=hdrs,
        )
        _dlq_counts[dlq_name] = _dlq_counts.get(dlq_name, 0) + 1
        logger.error("RabbitMQ poison job from %s routed to DLQ %s after %s retries: %s", queue_name, dlq_name, retries, err_text)
        return "dlq"


async def replay_dlq(dlq_name: str, max_messages: int = 100) -> int:
    """Drain up to `max_messages` from a DLQ and republish them to their primary exchange."""
    if dlq_name not in DLQ_TO_TARGET:
        raise ValueError(f"Unknown DLQ '{dlq_name}'. Expected one of: {list(DLQ_TO_TARGET.keys())}")
    target_ex, target_rk = DLQ_TO_TARGET[dlq_name]

    if _broker_override is not None:
        replayed = await _broker_override.replay_dlq(dlq_name, target_ex, target_rk, max_messages)
        _dlq_counts[dlq_name] = max(0, _dlq_counts.get(dlq_name, 0) - replayed)
        return replayed

    res = await _get_channel_and_exchanges()
    if res is None:
        return 0
    channel, exchanges = res
    import aio_pika  # type: ignore

    dlq = await channel.declare_queue(dlq_name, durable=True)
    replayed = 0
    for _ in range(max_messages):
        msg = await dlq.get(fail=False)
        if msg is None:
            break
        headers = dict(msg.headers or {})
        headers["x-retry-count"] = 0
        headers["x-replayed-from-dlq"] = dlq_name
        repub = aio_pika.Message(
            body=msg.body,
            content_type=msg.content_type or "application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            headers=headers,
        )
        await exchanges[target_ex].publish(repub, routing_key=headers.get("x-original-routing-key") or target_rk)
        await msg.ack()
        replayed += 1
    _dlq_counts[dlq_name] = max(0, _dlq_counts.get(dlq_name, 0) - replayed)
    return replayed


async def refresh_dlq_metrics() -> Dict[str, int]:
    """Query live broker DLQ & primary queue depths when connected."""
    if _broker_override is not None:
        counts = await _broker_override.get_dlq_counts()
        _dlq_counts.update(counts)
        return dict(_dlq_counts)

    res = await _get_channel_and_exchanges()
    if res is None:
        return dict(_dlq_counts)
    channel, _ = res
    for dlq_name in ALL_DLQS:
        try:
            q = await channel.declare_queue(dlq_name, durable=True, passive=True)
            _dlq_counts[dlq_name] = int(q.declaration_result.message_count)
        except Exception:
            pass
    for q_name in QUEUE_TO_DLQ:
        try:
            q = await channel.declare_queue(q_name, durable=True, passive=True)
            _queue_depths[q_name] = int(q.declaration_result.message_count)
        except Exception:
            pass
    return dict(_dlq_counts)


_consumer_tags: List[Tuple[Any, str]] = []
_consumers_running: bool = False


async def start_consumers(handler: MessageHandler, queues: Optional[List[str]] = None) -> int:
    """
    Start manual-ACK `aio_pika` consumers on all primary work queues (`prefetch=8`).
    Dispatches every incoming message through `handle_with_retry_and_dlq(...)`.
    Returns the number of active consumers started.
    """
    global _consumers_running
    if _broker_override is not None:
        _consumers_running = True
        if hasattr(_broker_override, "start_consumers"):
            return int(await _broker_override.start_consumers(handler, queues or list(QUEUE_TO_DLQ.keys())))
        return 0

    if not is_rabbitmq_enabled():
        return 0

    res = await _get_channel_and_exchanges()
    if res is None:
        return 0
    channel, _ = res
    target_queues = queues or list(QUEUE_TO_DLQ.keys())
    started = 0

    for q_name in target_queues:
        queue = await channel.declare_queue(
            q_name,
            durable=True,
            arguments={
                "x-dead-letter-exchange": EXCHANGE_DLX,
                "x-dead-letter-routing-key": QUEUE_TO_DLQ.get(q_name, QUEUE_CATALOG_INDEX_DLQ),
            },
        )

        async def _make_callback(qn: str):
            async def _on_message(message: Any) -> None:
                async with message.process(requeue=False):
                    try:
                        body = json.loads(message.body.decode("utf-8")) if message.body else {}
                    except Exception:
                        body = {}
                    headers = dict(message.headers or {})
                    await handle_with_retry_and_dlq(
                        queue_name=qn,
                        payload=body,
                        headers=headers,
                        handler=handler,
                    )

            return _on_message

        tag = await queue.consume(await _make_callback(q_name), no_ack=False)
        _consumer_tags.append((queue, tag))
        started += 1

    _consumers_running = started > 0
    logger.info("Started %s RabbitMQ queue consumers: %s", started, target_queues)
    return started


async def stop_consumers() -> None:
    """Cancel all active RabbitMQ queue consumers gracefully."""
    global _consumers_running
    _consumers_running = False
    while _consumer_tags:
        queue, tag = _consumer_tags.pop()
        try:
            await queue.cancel(tag)
        except Exception:
            pass


async def close_rabbitmq_connections() -> None:
    """Cancel active consumers and close RabbitMQ connection bound to the current event loop."""
    await stop_consumers()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _connections.pop(loop, None)
    if entry is not None:
        conn = entry[0]
        try:
            await conn.close()
        except Exception:
            pass
