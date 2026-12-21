"""
Standalone FastMCP Microservice for AgentEcom.
Exposes Model Context Protocol (MCP v2024-11-05) via FastAPI SSE and JSON-RPC.
Can run in an independent Docker container accessible to external AI agents,
Claude Desktop, Cursor, and microservice meshes.
"""

import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from agentecom.config import settings
from agentecom.core.observability import configure_logging, metrics_registry, check_readiness
from agentecom.core.resilience import (
    RequestIDAndMetricsMiddleware,
    PayloadSizeLimitMiddleware,
    RateLimitMiddleware,
    RequestTimeoutMiddleware,
)
from agentecom.db.database import init_db
from agentecom.db.seed import seed_database
from agentecom.mcp import fastmcp_server

configure_logging(service_name="agentecom-mcp")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast in production if required auth/signing secrets are missing
    from agentecom.core.auth import validate_production_secrets
    validate_production_secrets()

    # Gated by AUTO_INIT_DB / AUTO_SEED_DB to prevent concurrent DDL/seed races
    if settings.AUTO_INIT_DB:
        await init_db()
    if settings.AUTO_SEED_DB:
        await seed_database()

    # Subscribe to Redis Pub/Sub cache invalidation fan-out
    from agentecom.core.cache import cache
    if hasattr(cache, "start_invalidation_listener"):
        await cache.start_invalidation_listener()

    # Hydrate and tail compacted Kafka embeddings stream (no-op unless KAFKA_EMBEDDINGS_HYDRATE=true)
    from agentecom.core.kafka_producer import hydrate_embeddings_from_kafka, start_embeddings_consumer
    await hydrate_embeddings_from_kafka()
    await start_embeddings_consumer()
    yield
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
    title="AgentEcom FastMCP Server Microservice",
    version="2.0.0",
    description="Dedicated Model Context Protocol (MCP) server exposing tools, prompts, and catalog resources.",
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
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-API-Key",
    ],
)

# Mount MCP endpoints (both root and /mcp for maximum client compatibility)
fastmcp_server.mount_to_fastapi(app, prefix="")
fastmcp_server.mount_to_fastapi(app, prefix="/mcp")

@app.get("/livez", tags=["Monitoring"])
async def liveness_probe():
    return {"status": "alive", "service": "agentecom-mcp-service"}

@app.get("/readyz", tags=["Monitoring"])
async def readiness_probe():
    ready, checks = await check_readiness(require_search_index=False)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "degraded", "service": "agentecom-mcp-service", "checks": checks},
    )

@app.get("/metrics", response_class=PlainTextResponse, tags=["Monitoring"])
async def prometheus_metrics():
    return PlainTextResponse(
        content=metrics_registry.render_prometheus(service_name="agentecom-mcp-service"),
        media_type="text/plain; version=0.0.4",
    )

@app.get("/health", tags=["Monitoring"])
async def health_check():
    """Health check endpoint verifying DB connectivity for container orchestrators."""
    ready, checks = await check_readiness(require_search_index=False)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "healthy" if ready else "degraded",
            "service": "agentecom-mcp-service",
            "checks": checks,
            "protocol_version": "2024-11-05",
            "tools_count": len(fastmcp_server._tool_definitions),
            "prompts_count": len(fastmcp_server._prompt_definitions),
            "resources_count": len(fastmcp_server._resource_definitions)
        },
    )

@app.get("/", tags=["MCP Discovery"])
async def mcp_service_info():
    """Returns MCP server metadata and supported capabilities."""
    return {
        "name": "AgentEcom FastMCP Server",
        "version": "2.0.0",
        "protocol": "MCP v2024-11-05",
        "endpoints": {
            "sse": "/sse",
            "messages": "/messages",
            "tools": "/tools",
            "prompts": "/prompts",
            "resources": "/resources"
        },
        "capabilities": {
            "tools": list(fastmcp_server._tool_definitions.keys()),
            "prompts": list(fastmcp_server._prompt_definitions.keys()),
            "resources": list(fastmcp_server._resource_definitions.keys())
        }
    }

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("MCP_PORT", 8001))
    uvicorn.run("agentecom.mcp.service:app", host="0.0.0.0", port=port, reload=False)
