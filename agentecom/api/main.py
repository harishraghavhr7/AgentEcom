import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse, PlainTextResponse, JSONResponse
from agentecom.config import settings
from agentecom.core.observability import (
    configure_logging,
    metrics_registry,
    check_readiness,
)
from agentecom.core.resilience import (
    RequestIDAndMetricsMiddleware,
    PayloadSizeLimitMiddleware,
    RateLimitMiddleware,
    RequestTimeoutMiddleware,
)
from agentecom.db.database import init_db
from agentecom.db.seed import seed_database
from agentecom.search.worker import index_worker
from agentecom.api.routes import catalog, search, checkout, webhooks, tools, agent, merchant
from agentecom.mcp import fastmcp_server

configure_logging(service_name="agentecom-api")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast in production if required auth/signing secrets are missing
    from agentecom.core.auth import validate_production_secrets
    validate_production_secrets()

    # Startup: gated by AUTO_INIT_DB / AUTO_SEED_DB (protected by cross-process DDL lock)
    if settings.AUTO_INIT_DB:
        await init_db()
    if settings.AUTO_SEED_DB:
        await seed_database()

    # Subscribe to Redis Pub/Sub cache invalidation fan-out (evicts stale L1 entries across pods)
    from agentecom.core.cache import cache
    if hasattr(cache, "start_invalidation_listener"):
        await cache.start_invalidation_listener()

    # Hydrate and tail compacted Kafka embeddings stream (no-op unless KAFKA_EMBEDDINGS_HYDRATE=true)
    from agentecom.core.kafka_producer import hydrate_embeddings_from_kafka, start_embeddings_consumer
    await hydrate_embeddings_from_kafka()
    await start_embeddings_consumer()

    # Embedded worker & outbox relay (enabled by default in single-node dev; set RUN_EMBEDDED_WORKER=false in multi-replica prod)
    from agentecom.core.outbox import outbox_relay
    if getattr(settings, "RUN_EMBEDDED_WORKER", True):
        await index_worker.start()
        await index_worker.enqueue_job("REINDEX_ALL", {})
        await outbox_relay.start()
    yield
    # Shutdown:
    if getattr(settings, "RUN_EMBEDDED_WORKER", True):
        await outbox_relay.stop()
        await index_worker.stop()
    if hasattr(cache, "stop_invalidation_listener"):
        await cache.stop_invalidation_listener()
    from agentecom.core.http_client import close_async_http_clients
    from agentecom.core.redis_client import close_redis_clients
    from agentecom.core.rabbitmq import close_rabbitmq_connections
    from agentecom.core.kafka_producer import close_kafka_producer
    await close_async_http_clients()
    await close_redis_clients()
    await close_rabbitmq_connections()
    await close_kafka_producer()

app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description="High-throughput, low-latency e-commerce engine optimized for AI agents.",
    lifespan=lifespan
)

app.add_middleware(RequestTimeoutMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(PayloadSizeLimitMiddleware)
app.add_middleware(RequestIDAndMetricsMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "Idempotency-Key",
        "X-Webhook-Secret",
        "X-Webhook-Signature",
    ],
)

# API Routers
app.include_router(catalog.router, prefix=settings.API_V1_STR)
app.include_router(search.router, prefix=settings.API_V1_STR)
app.include_router(checkout.router, prefix=settings.API_V1_STR)
app.include_router(webhooks.router, prefix=settings.API_V1_STR)
app.include_router(webhooks.router)  # Direct /webhooks mounting for standard webhook endpoints
app.include_router(tools.router, prefix=settings.API_V1_STR)
app.include_router(agent.router, prefix=settings.API_V1_STR)
app.include_router(merchant.router, prefix=settings.API_V1_STR)

# Mount FastMCP Server (MCP standard JSON-RPC 2.0, SSE, Tools, Prompts, Resources)
fastmcp_server.mount_to_fastapi(app, prefix="/mcp")

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "web")
INDEX_HTML = os.path.join(WEB_DIR, "index.html")
WIDGET_JS = os.path.join(WEB_DIR, "widget.js")

@app.get("/widget.js")
async def serve_widget_script():
    """Serves the embeddable storefront chat widget JavaScript."""
    if os.path.exists(WIDGET_JS):
        return FileResponse(WIDGET_JS, media_type="application/javascript")
    return HTMLResponse("// widget script not found", status_code=404)

@app.get("/", response_class=HTMLResponse)
@app.get("/chat", response_class=HTMLResponse)
async def serve_chat_ui():
    """Serves the interactive Conversational AI Shopping Agent and Readability Inspector."""
    if os.path.exists(INDEX_HTML):
        return FileResponse(INDEX_HTML)
    return HTMLResponse("<h1>AgentEcom API Online</h1><p>Visit <a href='/docs'>/docs</a> for Swagger.</p>")

@app.get("/livez", tags=["Observability"])
async def liveness_probe():
    """Lightweight liveness probe (process event loop alive)."""
    return {"status": "alive", "service": "agentecom-api"}

@app.get("/readyz", tags=["Observability"])
async def readiness_probe():
    """Readiness probe verifying live DB connectivity and search index status."""
    ready, checks = await check_readiness(require_search_index=False)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "degraded", "service": "agentecom-api", "checks": checks},
    )

@app.get("/metrics", response_class=PlainTextResponse, tags=["Observability"])
async def prometheus_metrics():
    """Prometheus text exposition metrics endpoint."""
    return PlainTextResponse(
        content=metrics_registry.render_prometheus(service_name="agentecom-api"),
        media_type="text/plain; version=0.0.4",
    )

@app.get("/api/v1/health")
async def health_check():
    ready, checks = await check_readiness(require_search_index=False)
    payload = {
        "name": settings.PROJECT_NAME,
        "status": "online" if ready else "degraded",
        "checks": checks,
        "docs": "/docs",
        "chat_ui": "/chat",
        "tools_schema": f"{settings.API_V1_STR}/tools/schema",
        "mcp_server": {
            "server": fastmcp_server.name,
            "version": fastmcp_server.version,
            "protocol": "MCP 2024-11-05",
            "prefix": "/mcp",
            "tools_count": len(fastmcp_server._tools),
            "prompts_count": len(fastmcp_server._prompts),
            "resources_count": len(fastmcp_server._resources),
            "sse_endpoint": "/mcp/sse",
            "rpc_endpoint": "/mcp/rpc"
        }
    }
    return JSONResponse(status_code=200 if ready else 503, content=payload)

if __name__ == '__main__':
    import uvicorn
    port = int(os.getenv('PORT', 8000))
    uvicorn.run('agentecom.api.main:app', host='0.0.0.0', port=port, reload=False)
