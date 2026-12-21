"""Alembic migration environment for AgentEcom."""

from logging.config import fileConfig
from alembic import context
from sqlalchemy import engine_from_config, pool

from agentecom.config import settings
from agentecom.db.database import Base
from agentecom.db import models  # noqa: F401 - register all ORM models

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

def _to_sync_sqlalchemy_url(url: str) -> str:
    """Convert async driver URLs to sync Alembic URLs (preferring psycopg2, falling back to psycopg)."""
    sync = url.replace("+aiosqlite", "")
    if "+asyncpg" in sync:
        try:
            import psycopg2  # noqa: F401
            return sync.replace("+asyncpg", "+psycopg2")
        except ImportError:
            try:
                import psycopg  # noqa: F401
                return sync.replace("+asyncpg", "+psycopg")
            except ImportError:
                return sync.replace("+asyncpg", "")
    return sync


sync_url = _to_sync_sqlalchemy_url(settings.DATABASE_URL)
config.set_main_option("sqlalchemy.url", sync_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
