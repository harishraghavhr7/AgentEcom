"""
Decoupled Asynchronous Indexing Worker with Durable DB-Backed Job Queue.

Fixes P1 bottlenecks:
- Persists indexing jobs in `indexing_jobs` table so standalone `agentecom-worker`
  containers actually receive jobs enqueued by `agentecom-api` (no disconnected asyncio.Queue).
- Eliminates N+1 queries when loading `ProductEmbedding` rows (single batch SELECT).
- Performs incremental single-product upsert/remove on `INDEX_PRODUCT` / `DELETE_PRODUCT`
  instead of reloading and rebuilding the entire catalog matrices on every mutation.
"""

import asyncio
import datetime
import json
import logging
from typing import Optional, Dict, Any, List
from sqlalchemy import select, update, func

from agentecom.config import settings
from agentecom.db.database import AsyncSessionLocal
from agentecom.db.models import Product, ProductEmbedding, IndexingJob, IndexingJobStatus, utcnow_naive
from agentecom.search.hybrid import hybrid_engine
from agentecom.core.cache import cache

logger = logging.getLogger("agentecom.worker")


_order_queue_handlers: Dict[str, Any] = {}


def register_order_handler(queue_name: str, handler: Any) -> None:
    """Register a production side-effect adapter for `orders.rma.q`, `orders.notify.q`, or `orders.shopify_sync.q`."""
    _order_queue_handlers[queue_name] = handler


class AsyncIndexWorker:
    def __init__(self):
        self._queue: Optional[asyncio.Queue] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._is_running = False
        self._poll_interval = float(getattr(settings, "WORKER_POLL_INTERVAL_SECONDS", 2.0))
        self._last_sweep_monotonic: float = 0.0

    @property
    def queue(self) -> asyncio.Queue:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    async def start(self):
        """Start background consumer loop."""
        if not self._is_running:
            self._is_running = True
            self._worker_task = asyncio.create_task(self._consume_loop())
            logger.info("Async Indexing Worker started (DB-backed queue + incremental indexing).")

    async def stop(self):
        """Stop background worker gracefully."""
        self._is_running = False
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def enqueue_job(self, job_type: str, payload: Dict[str, Any], persist: bool = True) -> Optional[int]:
        """Enqueue an indexing job persistently into DB (shared across containers) and local queue."""
        job_id: Optional[int] = None
        if persist and getattr(settings, "LEGACY_POLLING_ENABLED", True):
            try:
                async with AsyncSessionLocal() as session:
                    job = IndexingJob(
                        job_type=job_type,
                        payload_json=json.dumps(payload or {}),
                        status=IndexingJobStatus.PENDING,
                    )
                    session.add(job)
                    await session.commit()
                    await session.refresh(job)
                    job_id = job.id
            except Exception as e:
                logger.warning(f"Failed to persist indexing job '{job_type}' to DB: {e}")

        await self.queue.put({"id": job_id, "type": job_type, "payload": payload})
        logger.info(f"Enqueued indexing job: {job_type} (db_id={job_id})")
        return job_id

    async def pending_db_job_count(self) -> int:
        try:
            async with AsyncSessionLocal() as session:
                stmt = select(func.count(IndexingJob.id)).where(IndexingJob.status == IndexingJobStatus.PENDING)
                return int((await session.execute(stmt)).scalar() or 0)
        except Exception:
            return 0

    async def _claim_next_db_job(self) -> Optional[Dict[str, Any]]:
        """Atomically claim one pending job from the DB queue (legacy polling; retired in Phase 5)."""
        if not getattr(settings, "LEGACY_POLLING_ENABLED", True):
            return None
        async with AsyncSessionLocal() as session:
            stmt = (
                select(IndexingJob)
                .where(IndexingJob.status == IndexingJobStatus.PENDING)
                .order_by(IndexingJob.id.asc())
                .limit(1)
            )
            candidate = (await session.execute(stmt)).scalar_one_or_none()
            if candidate is None:
                return None

            upd = (
                update(IndexingJob)
                .where(IndexingJob.id == candidate.id, IndexingJob.status == IndexingJobStatus.PENDING)
                .values(
                    status=IndexingJobStatus.PROCESSING,
                    attempts=candidate.attempts + 1,
                    updated_at=utcnow_naive(),
                )
            )
            res = await session.execute(upd)
            await session.commit()
            if res.rowcount == 0:
                return None

            return {
                "id": candidate.id,
                "type": candidate.job_type,
                "payload": json.loads(candidate.payload_json or "{}"),
            }

    async def _mark_db_job(self, job_id: Optional[int], status: IndexingJobStatus, error: Optional[str] = None) -> None:
        if job_id is None:
            return
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(
                    update(IndexingJob)
                    .where(IndexingJob.id == job_id)
                    .values(
                        status=status,
                        error_message=error[:500] if error else None,
                        updated_at=utcnow_naive(),
                    )
                )
                await session.commit()
        except Exception as e:
            logger.debug(f"Failed updating job {job_id} status to {status}: {e}")

    async def process_one_db_job(self) -> bool:
        """Claim and execute a single pending DB job. Returns True if a job was processed."""
        job = await self._claim_next_db_job()
        if job is None:
            return False
        await self._execute_job(job)
        return True

    async def _execute_job(self, job: Dict[str, Any]) -> None:
        job_id = job.get("id")
        job_type = job["type"]
        payload = job.get("payload") or {}
        try:
            if job_type == "INDEX_PRODUCT":
                await self._process_index_product(payload["product_id"])
            elif job_type == "REINDEX_ALL":
                await self._process_reindex_all()
            elif job_type == "DELETE_PRODUCT":
                await self._process_delete_product(payload["sku"])
            await self._mark_db_job(job_id, IndexingJobStatus.DONE)
        except Exception as e:
            logger.error(f"Error processing index job {job_type} (id={job_id}): {e}", exc_info=True)
            await self._mark_db_job(job_id, IndexingJobStatus.FAILED, str(e))

    async def _consume_loop(self):
        while self._is_running:
            try:
                # 1. Drain fast in-process queue first
                try:
                    job = await asyncio.wait_for(self.queue.get(), timeout=min(self._poll_interval, 0.5))
                    job_id = job.get("id")
                    if job_id is not None:
                        # Claim DB row if still pending to prevent duplicate execution by standalone worker
                        async with AsyncSessionLocal() as session:
                            res = await session.execute(
                                update(IndexingJob)
                                .where(IndexingJob.id == job_id, IndexingJob.status == IndexingJobStatus.PENDING)
                                .values(status=IndexingJobStatus.PROCESSING, updated_at=utcnow_naive())
                            )
                            await session.commit()
                            if res.rowcount == 0:
                                self.queue.task_done()
                                continue
                    await self._execute_job(job)
                    self.queue.task_done()
                    continue
                except asyncio.TimeoutError:
                    pass

                # 2. Poll durable DB queue only when JOB_QUEUE_BACKEND != 'rabbitmq'
                from agentecom.core.rabbitmq import is_rabbitmq_enabled
                rmq_active = is_rabbitmq_enabled()
                processed = False if rmq_active else await self.process_one_db_job()

                # 3. Sync cross-process cache invalidations (no-op when Redis Pub/Sub active)
                await cache.sync_remote_invalidations()

                # 4. Expired checkout sweep: safety net hourly when RabbitMQ TTL/DLX is active,
                #    otherwise run on idle ticks.
                if not processed:
                    import time as _time
                    now_m = _time.monotonic()
                    sweep_interval = 3600.0 if rmq_active else 0.0
                    if (now_m - self._last_sweep_monotonic) >= sweep_interval:
                        self._last_sweep_monotonic = now_m
                        try:
                            from agentecom.core.checkout import checkout_manager
                            async with AsyncSessionLocal() as db:
                                await checkout_manager.sweep_expired_sessions(db)
                        except Exception as sweep_err:
                            logger.debug(f"Expired session sweep skipped: {sweep_err}")
                    await asyncio.sleep(min(self._poll_interval, 0.25))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in worker consume loop: {e}", exc_info=True)
                await asyncio.sleep(0.5)

    async def _process_index_product(self, product_id: int):
        """
        Compute embedding asynchronously and incrementally update ONLY this product
        in DB, BM25, and Dense vector indices (no O(N) full catalog reload).
        """
        async with AsyncSessionLocal() as session:
            product = (await session.execute(select(Product).where(Product.id == product_id))).scalar_one_or_none()
            if not product:
                return

            if not product.is_active:
                await cache.invalidate_sku(product.sku)
                hybrid_engine.remove_product(product.sku)
                return

            text_to_embed = (
                f"{product.name}. Category: {product.category}. "
                f"Description: {product.description}. Attributes: {product.attributes_json}"
            )
            dense_vector = await hybrid_engine.dense_retriever.encode_text_async(text_to_embed)
            vector_list = dense_vector.tolist()

            emb_obj = (
                await session.execute(select(ProductEmbedding).where(ProductEmbedding.product_id == product_id))
            ).scalar_one_or_none()

            if emb_obj:
                emb_obj.embedding_json = json.dumps(vector_list)
            else:
                session.add(ProductEmbedding(product_id=product_id, embedding_json=json.dumps(vector_list)))
            await session.commit()

            p_dict = {
                "id": product.id,
                "sku": product.sku,
                "name": product.name,
                "description": product.description,
                "category": product.category,
                "price": product.price,
                "attributes_json": product.attributes_json,
            }

            # Surgical cache invalidation & incremental in-memory index update
            await cache.invalidate_sku(product.sku)
            await cache.invalidate_category(product.category)
            if hybrid_engine.is_indexed:
                hybrid_engine.upsert_product(p_dict, embedding=vector_list)
            else:
                await self._reload_hybrid_index_from_db(session)

    async def _process_reindex_all(self):
        """Full re-index of the entire catalog into BM25 and Dense vector indexes."""
        async with AsyncSessionLocal() as session:
            await self._reload_hybrid_index_from_db(session)
            await cache.clear(broadcast=False)
            logger.info("Full catalog re-indexing complete.")

    async def _process_delete_product(self, sku: str):
        """Incrementally remove a deleted/deactivated product without reloading the entire catalog."""
        await cache.invalidate_sku(sku)
        if hybrid_engine.is_indexed:
            hybrid_engine.remove_product(sku)

    async def _reload_hybrid_index_from_db(self, session):
        """Load active catalog and ALL embeddings in 2 queries total (eliminates N+1)."""
        products = (await session.execute(select(Product).where(Product.is_active == True))).scalars().all()
        if not products:
            hybrid_engine.build_index([], [])
            return

        product_ids = [p.id for p in products]
        # Single batch SELECT for all embeddings (fixes N+1)
        emb_rows = (
            await session.execute(select(ProductEmbedding).where(ProductEmbedding.product_id.in_(product_ids)))
        ).scalars().all()
        emb_by_product_id: Dict[int, str] = {e.product_id: e.embedding_json for e in emb_rows if e.embedding_json}

        prod_dicts: List[Dict[str, Any]] = []
        precomputed_embeddings: List[Optional[List[float]]] = []
        missing_embed_prods: List[Product] = []
        missing_texts: List[str] = []

        for p in products:
            prod_dicts.append({
                "id": p.id,
                "sku": p.sku,
                "name": p.name,
                "description": p.description,
                "category": p.category,
                "price": p.price,
                "attributes_json": p.attributes_json,
            })

            raw_emb = emb_by_product_id.get(p.id)
            if raw_emb:
                precomputed_embeddings.append(json.loads(raw_emb))
            else:
                precomputed_embeddings.append(None)
                missing_embed_prods.append(p)
                missing_texts.append(
                    f"{p.name}. Category: {p.category}. Description: {p.description}. Attributes: {p.attributes_json}"
                )

        if missing_texts:
            batch_vecs = await hybrid_engine.dense_retriever.encode_batch_async(missing_texts)
            vec_idx = 0
            for i, emb in enumerate(precomputed_embeddings):
                if emb is None:
                    vec_list = batch_vecs[vec_idx].tolist()
                    precomputed_embeddings[i] = vec_list
                    session.add(ProductEmbedding(
                        product_id=missing_embed_prods[vec_idx].id,
                        embedding_json=json.dumps(vec_list),
                    ))
                    vec_idx += 1
            await session.commit()

        hybrid_engine.build_index(prod_dicts, precomputed_embeddings)

    async def process_rabbitmq_message(
        self,
        queue_name: str,
        body: Dict[str, Any],
        headers: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Dispatch a RabbitMQ queue message idempotently using `processed_events`.
        Handles: catalog.index.q, shopify.webhooks.q, checkout.expire.q, orders.*.q, merchant.bulk_stock.q.
        """
        from agentecom.core.outbox import execute_idempotent
        from agentecom.core import rabbitmq as rmq

        hdrs = headers or {}
        raw_evt_id = hdrs.get("x-event-id") or body.get("id")
        event_id = int(raw_evt_id) if raw_evt_id is not None and str(raw_evt_id).isdigit() else None

        async def _dispatch() -> None:
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
            event_type = body.get("event_type") or hdrs.get("x-event-type") or ""

            if queue_name == rmq.QUEUE_CATALOG_INDEX:
                if event_type in ("product.created", "product.updated", "product.upserted") or "product_id" in payload:
                    await self._process_index_product(int(payload["product_id"]))
                elif event_type == "product.deleted" or "sku" in payload:
                    await self._process_delete_product(str(payload["sku"]))
                elif event_type == "catalog.reindex":
                    await self._process_reindex_all()
                return

            if queue_name == rmq.QUEUE_SHOPIFY_WEBHOOKS:
                topic = body.get("topic") or hdrs.get("x-shopify-topic") or ""
                wh_payload = body.get("payload") or {}
                if topic in ("products/create", "products/update"):
                    from agentecom.integrations.shopify.sync import shopify_sync
                    await shopify_sync.sync_single_product(wh_payload)
                elif topic == "products/delete":
                    prod_id = wh_payload.get("id")
                    deleted_skus: List[str] = []
                    async with AsyncSessionLocal() as db:
                        prods = (
                            await db.execute(select(Product).where(Product.attributes_json.contains(f'"shopify_product_id": {prod_id}')))
                        ).scalars().all()
                        for p in prods:
                            p.is_active = False
                            deleted_skus.append(p.sku)
                        await db.commit()
                    for sku in deleted_skus:
                        await self._process_delete_product(sku)
                elif topic == "inventory_levels/update" or "inventory_item_id" in wh_payload:
                    inv_item_id = wh_payload.get("inventory_item_id")
                    available = max(0, int(wh_payload.get("available", 0)))
                    from agentecom.db.models import Inventory
                    updated_skus: List[str] = []
                    async with AsyncSessionLocal() as db:
                        cands = (
                            await db.execute(select(Product).where(Product.attributes_json.contains(str(inv_item_id))))
                        ).scalars().all()
                        for prod in cands:
                            attrs = json.loads(prod.attributes_json or "{}")
                            if str(attrs.get("shopify_inventory_item_id")) == str(inv_item_id) or str(attrs.get("shopify_variant_id")) == str(inv_item_id):
                                inv = (await db.execute(select(Inventory).where(Inventory.product_id == prod.id))).scalar_one_or_none()
                                if inv:
                                    inv.stock_count = available
                                    inv.updated_at = utcnow_naive()
                                updated_skus.append(prod.sku)
                        if updated_skus:
                            await db.commit()
                    for sku in updated_skus:
                        await cache.invalidate_sku(sku)
                return

            if queue_name == rmq.QUEUE_CHECKOUT_EXPIRE:
                from agentecom.core.checkout import checkout_manager
                sess_id = payload.get("session_id") or body.get("aggregate_id")
                if sess_id:
                    async with AsyncSessionLocal() as db:
                        await checkout_manager.expire_session_by_id(db, str(sess_id))
                return

            if queue_name == rmq.QUEUE_MERCHANT_BULK_STOCK:
                from agentecom.services.merchant import merchant_service, BulkStockItem
                items = [BulkStockItem(**it) for it in (payload.get("items") or [])]
                if items:
                    await merchant_service.bulk_update_stock(items)
                return

            if queue_name in (rmq.QUEUE_ORDERS_RMA, rmq.QUEUE_ORDERS_NOTIFY, rmq.QUEUE_ORDERS_SHOPIFY_SYNC):
                custom_handler = _order_queue_handlers.get(queue_name)
                if custom_handler is not None:
                    await custom_handler(event_type, body, hdrs)
                else:
                    logger.info(
                        "Processed %s event %s (aggregate=%s, no external adapter registered)",
                        queue_name,
                        event_type,
                        body.get("aggregate_id"),
                    )
                return

        if event_id is not None:
            return await execute_idempotent(consumer_name=f"rmq:{queue_name}", event_id=event_id, handler=_dispatch)
        await _dispatch()
        return True


index_worker = AsyncIndexWorker()
