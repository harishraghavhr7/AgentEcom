"""Initial AgentEcom schema including P1 worker, cache, session, and SSE tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-20
"""

from alembic import op
from agentecom.db.database import Base
from agentecom.db import models  # noqa: F401

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
