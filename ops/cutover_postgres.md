# Phase 5 Production Cutover Runbook — PostgreSQL (+ pgvector) & Legacy Table Retirement

## 1. Switch Database to PostgreSQL (+ optional pgvector)
Start PostgreSQL and run Alembic as a **one-shot pre-deploy job** before starting app pods:

```bash
docker-compose --profile postgres up -d postgres
docker-compose --profile postgres run --rm migrate
```

Configure all app/MCP/worker pods with:
```env
DATABASE_URL=postgresql+asyncpg://agentecom:<STRONG_PASSWORD>@postgres:5432/agentecom
AUTO_INIT_DB=false
AUTO_SEED_DB=false
ENVIRONMENT=production
REQUIRE_AUTH_SECRETS=true
RUN_EMBEDDED_WORKER=false
CACHE_BACKEND=redis
SESSION_BACKEND=redis
SSE_BACKEND=redis
RATE_LIMIT_BACKEND=redis
JOB_QUEUE_BACKEND=rabbitmq
OUTBOX_RELAY_SINKS=local,redis,rabbitmq,kafka
LEGACY_POLLING_ENABLED=false
REDIS_REQUIRED_FOR_READY=true
```

## 2. Retire Legacy Polling Tables
Once `LEGACY_POLLING_ENABLED=false` is rolled out across all pods and Redis Pub/Sub + RabbitMQ are healthy:
```bash
alembic upgrade 0003_retire_legacy_polling_tables
```
This drops `cache_invalidation_events`, `mcp_sse_messages`, and `indexing_jobs`.
To roll back: `alembic downgrade 0002_outbox_events`.

## 3. Outbox Housekeeping (Daily)
Runs automatically in `agentecom-worker` every `HOUSEKEEPING_INTERVAL_SECONDS` (default `86400s`), or manually/via CronJob:
```bash
python -m agentecom.ops.housekeeping --dry-run
python -m agentecom.ops.housekeeping --outbox-days 7 --processed-days 30
```

## 4. Observability & Alerts
- Prometheus scrape endpoint: `GET /metrics`
- Alert rules: `ops/prometheus_alerts.yml`
- Grafana dashboard: `ops/grafana_dashboard.json`
- RabbitMQ DLQ replay CLI: `python -m agentecom.ops.replay_dlq --queue catalog.index.dlq`

## 5. Automated Chaos Drills
```bash
.\.venv\Scripts\pytest tests/test_phase5_cutover_chaos.py -v
```
