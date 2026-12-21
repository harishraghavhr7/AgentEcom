"""
Kafka Event Streaming Producer, Envelope Builder & Compacted Embeddings Hydrator (Phase 4).

Topics:
- `catalog.products.events` (partition key: sku, 30d retention)
- `inventory.levels.events` (partition key: sku, 14d retention)
- `orders.events`           (partition key: order_number, compact + long retention)
- `agent.turns.events`      (partition key: session_id, 30d retention)
- `search.queries.events`   (partition key: session_id, 30d retention)
- `catalog.embeddings`      (partition key: sku, compacted)
- `security.audit.events`   (partition key: user_id / ip, 90d+ retention)

Configures AIOKafkaProducer with `acks="all"` and `enable_idempotence=True`, lazy-imports
`aiokafka`, degrades gracefully when `KAFKA_ENABLED=false`, and strips secrets/PII from
telemetry payloads.
"""

import asyncio
import datetime
import json
import logging
import uuid
import weakref
from typing import Any, Dict, Iterable, List, Optional, Tuple

from agentecom.config import settings
from agentecom.core.observability import get_request_id

logger = logging.getLogger("agentecom.kafka")

TOPIC_CATALOG_PRODUCTS = "catalog.products.events"
TOPIC_INVENTORY_LEVELS = "inventory.levels.events"
TOPIC_ORDERS = "orders.events"
TOPIC_AGENT_TURNS = "agent.turns.events"
TOPIC_SEARCH_QUERIES = "search.queries.events"
TOPIC_CATALOG_EMBEDDINGS = "catalog.embeddings"
TOPIC_SECURITY_AUDIT = "security.audit.events"

# Fields never permitted in telemetry/audit event payloads
_SENSITIVE_KEYS = frozenset({
    "api_key",
    "groq_api_key",
    "gemini_api_key",
    "openrouter_api_key",
    "llm_api_key",
    "authorization",
    "password",
    "secret",
    "token",
    "customer_email",
})

_producers: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = weakref.WeakKeyDictionary()
_producer_override: Optional[Any] = None
_consumer_lag: Dict[Tuple[str, str], int] = {}


def set_kafka_consumer_lag(topic: str, group: str, lag: int) -> None:
    """Update exported Kafka consumer lag gauge for `(topic, group)`."""
    _consumer_lag[(str(topic), str(group))] = max(0, int(lag))


def get_kafka_consumer_lag_metrics() -> Dict[Tuple[str, str], int]:
    """Return a copy of recorded Kafka consumer lag values keyed by `(topic, group)`."""
    return dict(_consumer_lag)


def set_kafka_producer_override(producer: Optional[Any]) -> None:
    """Inject a fake/in-memory Kafka producer for deterministic unit tests."""
    global _producer_override
    _producer_override = producer


def is_kafka_enabled() -> bool:
    if _producer_override is not None:
        return True
    return bool(getattr(settings, "KAFKA_ENABLED", False)) and bool(
        getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", None)
    )


def sanitize_payload(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Recursively strip sensitive credentials/PII keys before emitting to Kafka."""
    if not isinstance(payload, dict):
        return {}
    clean: Dict[str, Any] = {}
    for k, v in payload.items():
        if str(k).lower() in _SENSITIVE_KEYS:
            continue
        if isinstance(v, dict):
            clean[k] = sanitize_payload(v)
        else:
            clean[k] = v
    return clean


def build_event_envelope(
    event_id: Any,
    event_type: str,
    aggregate_id: str,
    payload: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct the canonical immutable JSON event envelope for Kafka."""
    return {
        "event_id": str(event_id),
        "event_type": str(event_type),
        "aggregate_id": str(aggregate_id),
        "occurred_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "request_id": request_id or get_request_id(),
        "payload": sanitize_payload(payload),
    }


def route_outbox_to_kafka(event: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Map an outbox event row to `(topic, partition_key)`."""
    et = str(event.get("event_type", "")).strip()
    agg_id = str(event.get("aggregate_id", ""))
    payload = event.get("payload") or {}

    if et in ("product.created", "product.updated", "product.upserted", "product.deleted"):
        return (TOPIC_CATALOG_PRODUCTS, str(payload.get("sku") or agg_id))

    if et in ("inventory.updated", "inventory.bulk_adjust"):
        return (TOPIC_INVENTORY_LEVELS, str(payload.get("sku") or agg_id))

    if et.startswith("order.") or et.startswith("return.") or et.startswith("checkout."):
        return (TOPIC_ORDERS, str(payload.get("order_number") or agg_id))

    if et == "embedding.upserted":
        return (TOPIC_CATALOG_EMBEDDINGS, str(payload.get("sku") or agg_id))

    if et.startswith("security."):
        return (TOPIC_SECURITY_AUDIT, str(payload.get("user_id") or payload.get("client_ip") or agg_id))

    return None


def get_producer_config() -> Dict[str, Any]:
    """Canonical idempotent producer configuration (exported for tests & ops inspection)."""
    return {
        "bootstrap_servers": getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", None) or "localhost:9092",
        "client_id": getattr(settings, "KAFKA_CLIENT_ID", "agentecom"),
        "acks": "all",
        "enable_idempotence": True,
    }


async def _get_producer() -> Optional[Any]:
    if _producer_override is not None:
        return _producer_override
    if not is_kafka_enabled():
        return None

    loop = asyncio.get_running_loop()
    producer = _producers.get(loop)
    if producer is not None:
        return producer

    try:
        from aiokafka import AIOKafkaProducer  # type: ignore
    except ImportError:
        logger.warning("KAFKA_ENABLED=true, but 'aiokafka' is not installed. Skipping Kafka publishing.")
        return None

    cfg = get_producer_config()
    producer = AIOKafkaProducer(
        bootstrap_servers=cfg["bootstrap_servers"],
        client_id=cfg["client_id"],
        acks=cfg["acks"],
        enable_idempotence=cfg["enable_idempotence"],
    )
    await producer.start()
    _producers[loop] = producer
    logger.info("Started idempotent AIOKafkaProducer (acks=all, bootstrap=%s).", cfg["bootstrap_servers"])
    return producer


async def publish_event(
    topic: str,
    partition_key: str,
    envelope: Dict[str, Any],
) -> bool:
    """Publish a JSON event envelope keyed by `partition_key` for strict per-key ordering."""
    if not is_kafka_enabled():
        return False

    producer = await _get_producer()
    if producer is None:
        return False

    key_bytes = str(partition_key).encode("utf-8")
    val_bytes = json.dumps(envelope, default=str).encode("utf-8")
    await producer.send_and_wait(topic, value=val_bytes, key=key_bytes)
    return True


async def emit_telemetry_event(
    topic: str,
    partition_key: str,
    event_type: str,
    aggregate_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Non-blocking, best-effort telemetry/audit producer.
    Never raises or blocks HTTP request paths when Kafka is disabled or degraded.
    """
    if not is_kafka_enabled():
        return False
    try:
        env = build_event_envelope(
            event_id=uuid.uuid4().hex,
            event_type=event_type,
            aggregate_id=aggregate_id,
            payload=payload,
        )
        return await publish_event(topic, partition_key, env)
    except Exception as e:
        logger.debug("Kafka telemetry emit skipped for topic=%s: %s", topic, e)
        return False


def apply_compacted_embedding_records(records: Iterable[Dict[str, Any]]) -> int:
    """
    Hydrate/update the local in-memory `hybrid_engine` from compacted `catalog.embeddings` records.
    Idempotent: replaying from offset 0 converges to the latest embedding per SKU.
    """
    from agentecom.search.hybrid import hybrid_engine

    applied = 0
    for rec in records:
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        sku = payload.get("sku")
        if not sku:
            continue
        if payload.get("deleted"):
            hybrid_engine.remove_product(sku)
            applied += 1
            continue
        embedding = payload.get("embedding")
        doc = {
            "id": payload.get("product_id"),
            "sku": sku,
            "name": payload.get("name", sku),
            "description": payload.get("description", ""),
            "category": payload.get("category", "General"),
            "price": float(payload.get("price", 0.0)),
            "attributes_json": payload.get("attributes_json", "{}"),
        }
        hybrid_engine.upsert_product(doc, embedding=embedding)
        applied += 1
    return applied


async def hydrate_embeddings_from_kafka(max_records: int = 10000) -> int:
    """Consume compacted `catalog.embeddings` from offset 0 on pod startup (optional)."""
    if not is_kafka_enabled() or not getattr(settings, "KAFKA_EMBEDDINGS_HYDRATE", False):
        return 0
    try:
        from aiokafka import AIOKafkaConsumer  # type: ignore
    except ImportError:
        logger.warning("KAFKA_EMBEDDINGS_HYDRATE=true, but 'aiokafka' is not installed.")
        return 0

    consumer = AIOKafkaConsumer(
        TOPIC_CATALOG_EMBEDDINGS,
        bootstrap_servers=getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        consumer_timeout_ms=2000,
    )
    await consumer.start()
    collected: List[Dict[str, Any]] = []
    try:
        async for msg in consumer:
            if msg.value:
                collected.append(json.loads(msg.value.decode("utf-8")))
            if len(collected) >= max_records:
                break
    finally:
        await consumer.stop()
    return apply_compacted_embedding_records(collected)


_embeddings_consumer_task: Optional[asyncio.Task] = None
_embeddings_consumer_running: bool = False


async def start_embeddings_consumer() -> bool:
    """
    Start a continuous background Kafka consumer tailing compacted `catalog.embeddings`
    so API/MCP pods apply incremental vector updates emitted by `agentecom-worker`.
    """
    global _embeddings_consumer_task, _embeddings_consumer_running
    if _embeddings_consumer_running:
        return True
    if not is_kafka_enabled() or not getattr(settings, "KAFKA_EMBEDDINGS_HYDRATE", False):
        return False
    _embeddings_consumer_running = True
    _embeddings_consumer_task = asyncio.create_task(_embeddings_consumer_loop())
    return True


async def stop_embeddings_consumer() -> None:
    """Gracefully stop the continuous `catalog.embeddings` consumer loop."""
    global _embeddings_consumer_task, _embeddings_consumer_running
    _embeddings_consumer_running = False
    if _embeddings_consumer_task is not None:
        _embeddings_consumer_task.cancel()
        try:
            await _embeddings_consumer_task
        except asyncio.CancelledError:
            pass
        _embeddings_consumer_task = None


async def _embeddings_consumer_loop() -> None:
    while _embeddings_consumer_running:
        consumer = None
        try:
            from aiokafka import AIOKafkaConsumer  # type: ignore
        except ImportError:
            logger.warning("KAFKA_EMBEDDINGS_HYDRATE=true, but 'aiokafka' is not installed.")
            return
        try:
            consumer = AIOKafkaConsumer(
                TOPIC_CATALOG_EMBEDDINGS,
                bootstrap_servers=getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
                auto_offset_reset="latest",
                enable_auto_commit=False,
            )
            await consumer.start()
            logger.info("Started continuous Kafka embeddings consumer on '%s'.", TOPIC_CATALOG_EMBEDDINGS)
            async for msg in consumer:
                if not _embeddings_consumer_running:
                    break
                if msg.value:
                    apply_compacted_embedding_records([json.loads(msg.value.decode("utf-8"))])
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Kafka embeddings consumer error; retrying: %s", e)
            await asyncio.sleep(2.0)
        finally:
            if consumer is not None:
                try:
                    await consumer.stop()
                except Exception:
                    pass


async def close_kafka_producer() -> None:
    """Gracefully stop the embeddings consumer and AIOKafkaProducer bound to the current event loop."""
    await stop_embeddings_consumer()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    producer = _producers.pop(loop, None)
    if producer is not None:
        try:
            await producer.stop()
        except Exception:
            pass
