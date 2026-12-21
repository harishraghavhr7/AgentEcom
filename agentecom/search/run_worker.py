"""
Standalone Asynchronous Indexing Worker Runner for AgentEcom.
Runs as a dedicated microservice container to process embedding generation,
BM25 catalog indexing, and real-time inventory updates without blocking the web API.
"""

import os
import sys
import asyncio
import signal
import logging

from agentecom.config import settings
from agentecom.core.observability import configure_logging
from agentecom.core.outbox import outbox_relay
from agentecom.db.database import init_db
from agentecom.db.seed import seed_database
from agentecom.search.worker import index_worker

configure_logging(service_name="agentecom-worker")
logger = logging.getLogger("agentecom.worker.runner")

stop_event = asyncio.Event()

def handle_shutdown(sig, frame):
    logger.info(f"Received termination signal {sig}. Initiating graceful shutdown...")
    stop_event.set()

async def run_worker_service():
    logger.info("Starting AgentEcom Indexing Worker Service...")

    # 1. Initialize DB and Seed Catalog only if enabled (prevents startup DDL/seed races)
    if settings.AUTO_INIT_DB:
        await init_db()
    if settings.AUTO_SEED_DB:
        await seed_database()

    # 2. Run initial full catalog re-indexing
    logger.info("Executing initial full catalog indexing (BM25 + Dense Vectors)...")
    await index_worker._process_reindex_all()
    logger.info("Initial catalog indexing completed successfully.")

    # 3. Start Redis Pub/Sub invalidation listener, RabbitMQ consumers, background worker & outbox relay
    from agentecom.core.cache import cache
    from agentecom.core.rabbitmq import is_rabbitmq_enabled, start_consumers
    if hasattr(cache, "start_invalidation_listener"):
        await cache.start_invalidation_listener()
    await index_worker.start()
    if is_rabbitmq_enabled():
        started = await start_consumers(index_worker.process_rabbitmq_message)
        logger.info("RabbitMQ consumers started: %s", started)
    await outbox_relay.start()
    logger.info("Worker consumer loop and OutboxRelay are active.")

    # 4. Periodic health check, DLQ metrics, stale recovery & daily outbox housekeeping loop
    poll_interval = int(os.getenv("WORKER_HEARTBEAT_SECONDS", "30"))
    housekeeping_interval = int(getattr(settings, "HOUSEKEEPING_INTERVAL_SECONDS", 86400))
    last_housekeeping = asyncio.get_running_loop().time()
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
        except asyncio.TimeoutError:
            from agentecom.core.outbox import reclaim_stale_processing_events, run_outbox_housekeeping
            from agentecom.core.rabbitmq import is_rabbitmq_enabled, refresh_dlq_metrics
            await reclaim_stale_processing_events()
            now_mono = asyncio.get_running_loop().time()
            if (now_mono - last_housekeeping) >= housekeeping_interval:
                await run_outbox_housekeeping()
                last_housekeeping = now_mono
            pending_db = await index_worker.pending_db_job_count()
            outbox_stats = await outbox_relay.get_metrics()
            dlq_stats = await refresh_dlq_metrics() if is_rabbitmq_enabled() else {}
            logger.info(
                "Worker heartbeat OK. DB pending jobs: %s, local queue: %s, outbox: %s, dlq: %s",
                pending_db,
                index_worker.queue.qsize(),
                outbox_stats,
                dlq_stats,
            )

    # 5. Graceful shutdown
    logger.info("Stopping outbox relay, worker consumer, and broker connections...")
    from agentecom.core.rabbitmq import close_rabbitmq_connections
    from agentecom.core.redis_client import close_redis_clients
    from agentecom.core.kafka_producer import close_kafka_producer
    await outbox_relay.stop()
    await index_worker.stop()
    if hasattr(cache, "stop_invalidation_listener"):
        await cache.stop_invalidation_listener()
    await close_rabbitmq_connections()
    await close_redis_clients()
    await close_kafka_producer()
    logger.info("Worker service shut down cleanly.")

def main():
    signal.signal(signal.SIGINT, handle_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_shutdown)

    asyncio.run(run_worker_service())

if __name__ == "__main__":
    main()
