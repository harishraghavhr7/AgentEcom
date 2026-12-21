"""Retire legacy DB polling tables (replaced by Redis Pub/Sub, RabbitMQ, and outbox_events).

Revision ID: 0003_retire_legacy_polling_tables
Revises: 0002_outbox_events
Create Date: 2026-12-20

NOTE: Run only AFTER Redis Pub/Sub (Phase 2) and RabbitMQ (Phase 3) are active in
staging/production with LEGACY_POLLING_ENABLED=false on all app/MCP/worker pods.
"""

from alembic import op
from agentecom.db.models import CacheInvalidationEvent, IndexingJob, MCPSSEMessage

revision = "0003_retire_legacy_polling_tables"
down_revision = "0002_outbox_events"
branch_labels = None
depends_on = None

_LEGACY_TABLES = (
    CacheInvalidationEvent.__table__,
    MCPSSEMessage.__table__,
    IndexingJob.__table__,
)


def upgrade() -> None:
    bind = op.get_bind()
    for table in _LEGACY_TABLES:
        table.drop(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    for table in _LEGACY_TABLES:
        table.create(bind=bind, checkfirst=True)
