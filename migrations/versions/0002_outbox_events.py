"""Add transactional outbox_events and processed_events tables.

Revision ID: 0002_outbox_events
Revises: 0001_initial_schema
Create Date: 2026-12-20
"""

from alembic import op
from agentecom.db.database import Base
from agentecom.db.models import OutboxEvent, ProcessedEvent

revision = "0002_outbox_events"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[OutboxEvent.__table__, ProcessedEvent.__table__],
    )


def downgrade() -> None:
    bind = op.get_bind()
    ProcessedEvent.__table__.drop(bind=bind, checkfirst=True)
    OutboxEvent.__table__.drop(bind=bind, checkfirst=True)
