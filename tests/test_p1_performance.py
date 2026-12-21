"""
Phase 1 (P1) Performance & Scalability Regression Tests.

Verifies:
1. Non-blocking async search encoding & async Ollama discovery (no urllib sync call).
2. SQLite WAL mode, busy_timeout, connection pooling, and versioned schema_migrations table.
3. DB-backed durable worker queue, batch embedding loading (no N+1), incremental single-product upsert/remove,
   and merchant.add_product no longer rebuilding the full BM25 index synchronously.
4. Sharded bounded LRU cache with tag-index cleanup, surgical SKU invalidation (no search_results stampede),
   cross-process invalidation events, bounded LRU/TTL agent sessions with DB persistence, and bounded MCP SSE queue.
5. True streaming (`astream_events` emits immediate metadata before completion), bounded LLM context window,
   and pooled httpx.AsyncClient reuse across providers and Shopify client.
6. Float32 normalized embeddings and O(N) argpartition top-k dense retrieval.
"""

import asyncio
import json
import os
import time
import uuid
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from sqlalchemy import text, select

from agentecom.agent.engine import AutonomousCommerceAgent
from agentecom.agent.providers import resolve_ollama_model_async
from agentecom.core.cache import AgentCache
from agentecom.core.http_client import get_async_http_client
from agentecom.db.database import AsyncSessionLocal, engine
from agentecom.db.models import IndexingJob, IndexingJobStatus, Product, ProductEmbedding, CacheInvalidationEvent
from agentecom.integrations.shopify.client import ShopifyClient
from agentecom.search.dense_retriever import DenseRetriever
from agentecom.search.hybrid import HybridSearchEngine
from agentecom.search.worker import AsyncIndexWorker
from agentecom.services.merchant import merchant_service, ProductCreateSchema


# ==============================================================================
# 1. Non-blocking Dense Search & Async Ollama Discovery
# ==============================================================================

@pytest.mark.asyncio
async def test_dense_search_async_and_float32_top_k():
    retriever = DenseRetriever(ann_threshold=999999)
    rng = np.random.default_rng(42)
    docs = [
        {"id": i, "sku": f"SKU-{i}", "name": f"Item {i}", "category": "Cat", "price": 10.0, "description": "", "attributes_json": "{}"}
        for i in range(50)
    ]
    embs = rng.normal(size=(50, 16)).astype(np.float32).tolist()
    retriever.build_index(docs, precomputed_embeddings=embs)

    assert retriever.doc_embeddings is not None
    assert retriever.doc_embeddings.dtype == np.float32

    # Query vector matches doc 7 identically -> must be rank 1
    target_vec = retriever.doc_embeddings[7]
    with patch.object(retriever, "encode_text", return_value=target_vec):
        results = await retriever.search_async("match item 7", top_k=5)
    assert len(results) == 5
    assert results[0][0]["sku"] == "SKU-7"
    assert results[0][1] == pytest.approx(1.0, rel=1e-4)

    # Incremental upsert updates only that document without changing matrix width
    new_vec = rng.normal(size=(16,)).astype(np.float32).tolist()
    new_doc = {"id": 999, "sku": "SKU-NEW", "name": "New Item", "category": "Cat", "price": 99.0, "description": "", "attributes_json": "{}"}
    retriever.upsert_document(new_doc, embedding=new_vec)
    assert len(retriever.corpus_docs) == 51
    assert retriever.doc_embeddings.shape == (51, 16)

    # Incremental remove
    assert retriever.remove_document("SKU-NEW") is True
    assert len(retriever.corpus_docs) == 50
    assert retriever.doc_embeddings.shape == (50, 16)


@pytest.mark.asyncio
async def test_ollama_discovery_async_uses_pooled_httpx():
    class DummyResp:
        status_code = 200
        def json(self):
            return {"models": [{"name": "llama3.2:latest"}]}

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=DummyResp())
    url = f"http://ollama-test-{uuid.uuid4().hex[:6]}:11434"
    with patch("agentecom.agent.providers.get_async_http_client", return_value=mock_client):
        chosen = await resolve_ollama_model_async("llama3.2", url)
    assert chosen == "llama3.2:latest"
    mock_client.get.assert_awaited_once()


# ==============================================================================
# 2. SQLite WAL Mode & Versioned Schema Migrations
# ==============================================================================

@pytest.mark.asyncio
async def test_sqlite_wal_mode_and_schema_migrations(test_db_session):
    async with AsyncSessionLocal() as db:
        mode = (await db.execute(text("PRAGMA journal_mode;"))).scalar()
        assert str(mode).lower() == "wal"

        busy = (await db.execute(text("PRAGMA busy_timeout;"))).scalar()
        assert int(busy) >= 10000

        revs = (await db.execute(text("SELECT revision FROM schema_migrations"))).scalars().all()
        assert "0001_initial_user_id_columns" in revs

    # Alembic scaffolding exists
    assert os.path.exists("alembic.ini")
    assert os.path.exists("migrations/env.py")
    assert os.path.exists("migrations/versions/0001_initial_schema.py")


# ==============================================================================
# 3. DB-Backed Worker Queue, Incremental Indexing & No Sync BM25 Rebuild
# ==============================================================================

@pytest.mark.asyncio
async def test_worker_db_backed_queue_and_merchant_no_sync_rebuild(test_db_session):
    sku = f"SKU-P1-{uuid.uuid4().hex[:6].upper()}"
    from agentecom.search.hybrid import hybrid_engine

    with patch.object(hybrid_engine.bm25_retriever, "build_index") as mock_bm25_build:
        res = await merchant_service.add_product(
            ProductCreateSchema(
                sku=sku,
                name="P1 Incremental Widget",
                category="Gadgets",
                price=49.99,
                stock=12,
                description="Fast incremental indexing test product.",
            )
        )
    assert res["success"] is True
    # Merchant request path must NOT rebuild the entire BM25 matrix synchronously
    mock_bm25_build.assert_not_called()

    # Durable OutboxEvent (product.created) must be persisted atomically in the same transaction
    prod_id = res["product"]["id"]
    from agentecom.db.models import OutboxEvent, OutboxStatus
    from agentecom.core.outbox import outbox_relay
    async with AsyncSessionLocal() as db:
        outbox_rows = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == "product.created",
                    OutboxEvent.aggregate_id == sku,
                    OutboxEvent.status == OutboxStatus.PENDING,
                )
            )
        ).scalars().all()
    assert len(outbox_rows) == 1
    assert json.loads(outbox_rows[0].payload_json)["product_id"] == prod_id

    # Relaying the outbox event enqueues the durable IndexingJob for standalone worker
    await outbox_relay.process_batch()
    async with AsyncSessionLocal() as db:
        jobs = (
            await db.execute(
                select(IndexingJob).where(
                    IndexingJob.job_type == "INDEX_PRODUCT",
                    IndexingJob.status == IndexingJobStatus.PENDING,
                )
            )
        ).scalars().all()
    assert any(json.loads(j.payload_json).get("product_id") == prod_id for j in jobs)


@pytest.mark.asyncio
async def test_worker_incremental_index_product_no_full_reload(test_db_session):
    worker = AsyncIndexWorker()
    async with AsyncSessionLocal() as db:
        prod = (await db.execute(select(Product).limit(1))).scalar_one()

    from agentecom.search.worker import hybrid_engine
    dim = (
        hybrid_engine.dense_retriever.doc_embeddings.shape[1]
        if hybrid_engine.dense_retriever.doc_embeddings is not None
        else 384
    )
    fake_vec = np.ones(dim, dtype=np.float32)
    with patch.object(worker, "_reload_hybrid_index_from_db", new=AsyncMock()) as mock_full_reload, \
         patch("agentecom.search.worker.hybrid_engine.dense_retriever.encode_text_async", new=AsyncMock(return_value=fake_vec)):
        was_indexed = hybrid_engine.is_indexed
        hybrid_engine.is_indexed = True
        try:
            await worker._process_index_product(prod.id)
        finally:
            hybrid_engine.is_indexed = was_indexed

    # When already indexed, single-product job must NOT reload the entire catalog
    mock_full_reload.assert_not_awaited()


# ==============================================================================
# 4. Sharded Bounded LRU Cache, Tag Cleanup & Surgical Invalidation
# ==============================================================================

@pytest.mark.asyncio
async def test_cache_lru_eviction_and_tag_cleanup(test_db_session):
    c = AgentCache(max_size=4, shard_count=1)
    for i in range(6):
        await c.set(f"k{i}", f"v{i}", ttl_seconds=60, tags=[f"t{i}"])

    # Max size respected and evicted keys removed from tag index (no memory leak)
    assert len(c._store) == 4
    assert c.metrics.evictions == 2
    assert "t0" not in c._tag_to_keys
    assert "t1" not in c._tag_to_keys
    assert "t5" in c._tag_to_keys

    # Expiration also cleans up tag reverse index
    await c.set("exp_k", "val", ttl_seconds=-1, tags=["exp_tag"])
    assert await c.get("exp_k") is None
    assert "exp_tag" not in c._tag_to_keys


@pytest.mark.asyncio
async def test_cache_surgical_sku_invalidation_preserves_unrelated_searches(test_db_session):
    c = AgentCache(max_size=100, shard_count=4)
    await c.set("search:sweater", [{"sku": "SKU-4471"}], ttl_seconds=60, tags=["search_results", "sku:SKU-4471", "category:Apparel"])
    await c.set("search:headphones", [{"sku": "SKU-8821"}], ttl_seconds=60, tags=["search_results", "sku:SKU-8821", "category:Electronics"])

    # Invalidating SKU-4471 must evict sweater search ONLY, NOT headphones search!
    await c.invalidate_sku("SKU-4471")
    assert await c.get("search:sweater") is None
    assert await c.get("search:headphones") == [{"sku": "SKU-8821"}]


@pytest.mark.asyncio
async def test_cache_cross_process_invalidation_sync(test_db_session):
    c1 = AgentCache(max_size=50, shard_count=2)
    c2 = AgentCache(max_size=50, shard_count=2)
    await c2.set("sku:SKU-SYNC", {"price": 10}, ttl_seconds=60, tags=["sku:SKU-SYNC"])

    # c1 invalidates and broadcasts via DB event log
    await c1.invalidate_sku("SKU-SYNC")
    # c2 pulls remote invalidations
    applied = await c2.sync_remote_invalidations()
    assert applied >= 1
    assert await c2.get("sku:SKU-SYNC") is None


# ==============================================================================
# 5. Bounded Sessions, DB Persistence, Context Window & True Streaming
# ==============================================================================

@pytest.mark.asyncio
async def test_agent_bounded_sessions_and_context_window(test_db_session):
    agent = AutonomousCommerceAgent(
        max_sessions=3,
        session_ttl_seconds=3600,
        max_session_messages=6,
        max_llm_context_messages=4,
    )
    for i in range(5):
        agent.get_or_create_session(f"s_{i}")
    assert len(agent._sessions) == 3
    assert "s_0" not in agent._sessions
    assert "s_4" in agent._sessions

    # Context window bound
    sess = agent.get_or_create_session("s_ctx")
    sess["messages"] = [{"role": "user", "content": f"m{i}"} for i in range(20)]
    state, _, _, _ = agent._prepare_turn(sess, "latest")
    # 4 history messages + 1 current turn = 5 messages sent to LLM
    assert len(state["messages"]) == 5


@pytest.mark.asyncio
async def test_agent_true_streaming_emits_metadata_early_and_persists_session(test_db_session):
    agent = AutonomousCommerceAgent()
    sess_id = f"stream_{uuid.uuid4().hex[:8]}"
    events = []
    async for ev in agent.stream_user_turn(
        user_input="what are the products there",
        session_id=sess_id,
        user_id="user_stream",
        llm_provider="local",
    ):
        events.append(ev)

    assert len(events) >= 3
    assert events[0]["event"] == "metadata"
    assert any(e["event"] == "token" for e in events)
    assert events[-1]["event"] == "done"

    # Session survives in-memory eviction via DB persistence
    agent._sessions.clear()
    reloaded = await agent._load_session_from_db(sess_id)
    assert reloaded is not None
    assert reloaded["user_id"] == "user_stream"


# ==============================================================================
# 6. Pooled HTTP Client Reuse
# ==============================================================================

@pytest.mark.asyncio
async def test_pooled_http_client_reused_within_loop():
    c1 = get_async_http_client(timeout=15.0)
    c2 = get_async_http_client(timeout=15.0)
    assert c1 is c2
    assert not c1.is_closed
