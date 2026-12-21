"""
Database Engine, Connection Pooling, SQLite WAL Mode, and Versioned Migration Runner.

- Replaces NullPool with pooled connections (QueuePool for Postgres/MySQL and file SQLite,
  StaticPool for in-memory SQLite) to avoid per-query connect/disconnect overhead.
- Enables SQLite WAL mode, busy_timeout=30000, synchronous=NORMAL, foreign_keys=ON so
  API, MCP, and Worker containers can operate concurrently without 'database is locked'.
- Tracks applied schema revisions via a `schema_migrations` table alongside Alembic scaffolding
  (`alembic.ini` + `migrations/`).
"""

import asyncio
import contextlib
import datetime
import logging
import os
import time
from typing import Callable, Awaitable, List, Tuple

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

from agentecom.config import settings

logger = logging.getLogger("agentecom.db")

_is_sqlite = "sqlite" in settings.DATABASE_URL.lower()
_is_memory_sqlite = _is_sqlite and (":memory:" in settings.DATABASE_URL)

_engine_kwargs = {
    "echo": False,
    "future": True,
    "pool_pre_ping": True,
}

if _is_memory_sqlite:
    _engine_kwargs["poolclass"] = StaticPool
    _engine_kwargs["connect_args"] = {"timeout": 30, "check_same_thread": False}
elif _is_sqlite:
    _engine_kwargs["pool_size"] = settings.DB_POOL_SIZE
    _engine_kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW
    _engine_kwargs["pool_recycle"] = settings.DB_POOL_RECYCLE_SECONDS
    _engine_kwargs["connect_args"] = {"timeout": 30, "check_same_thread": False}
else:
    _engine_kwargs["pool_size"] = settings.DB_POOL_SIZE
    _engine_kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW
    _engine_kwargs["pool_recycle"] = settings.DB_POOL_RECYCLE_SECONDS

engine = create_async_engine(settings.DATABASE_URL, **_engine_kwargs)

if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=30000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
            cursor.execute("PRAGMA cache_size=-64000;")
        except Exception as e:
            logger.warning(f"Failed setting SQLite PRAGMAs: {e}")
        finally:
            cursor.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


# Versioned schema migrations (aligned with migrations/versions/)
async def _mig_0001_user_id_columns(conn) -> None:
    if not _is_sqlite:
        return
    for table_name in ("checkout_sessions", "orders", "shipment_trackings"):
        res = await conn.execute(text(f"PRAGMA table_info({table_name})"))
        columns = [row[1] for row in res.fetchall()]
        if columns and "user_id" not in columns:
            await conn.execute(
                text(f"ALTER TABLE {table_name} ADD COLUMN user_id VARCHAR(128) DEFAULT 'default_shopper'")
            )
            await conn.execute(
                text(f"CREATE INDEX IF NOT EXISTS ix_{table_name}_user_id ON {table_name} (user_id)")
            )


async def _mig_0002_outbox_events(conn) -> None:
    """Create outbox_events and processed_events tables + indexes if not already present."""
    from agentecom.db.models import OutboxEvent, ProcessedEvent

    await conn.run_sync(
        lambda sync_conn: Base.metadata.create_all(
            bind=sync_conn,
            tables=[OutboxEvent.__table__, ProcessedEvent.__table__],
        )
    )


MIGRATIONS: List[Tuple[str, Callable[[object], Awaitable[None]]]] = [
    ("0001_initial_user_id_columns", _mig_0001_user_id_columns),
    ("0002_outbox_events", _mig_0002_outbox_events),
]


async def _run_versioned_migrations(conn) -> None:
    await conn.execute(text(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            revision VARCHAR(64) PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    ))
    res = await conn.execute(text("SELECT revision FROM schema_migrations"))
    applied = {row[0] for row in res.fetchall()}

    for revision, fn in MIGRATIONS:
        if revision in applied:
            continue
        await fn(conn)
        await conn.execute(
            text("INSERT INTO schema_migrations (revision, applied_at) VALUES (:rev, :ts)"),
            {"rev": revision, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        logger.info(f"Applied schema migration: {revision}")


@contextlib.asynccontextmanager
async def _startup_ddl_lock(timeout_seconds: float = 30.0):
    """
    Cross-process advisory lock preventing concurrent DDL/migration/seed races
    when API, MCP, and Worker containers boot simultaneously.
    """
    if _is_memory_sqlite:
        yield
        return

    if _is_sqlite:
        # Derive lock file path from SQLite URL
        raw_path = settings.DATABASE_URL.split("///", 1)[-1].split("?", 1)[0]
        lock_path = f"{raw_path}.init.lock"
        lock_dir = os.path.dirname(lock_path)
        if lock_dir:
            os.makedirs(lock_dir, exist_ok=True)
        deadline = time.monotonic() + timeout_seconds
        fd = None
        while fd is None:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
            except FileExistsError:
                # Clear stale lock left by a crashed container (>60s old)
                try:
                    if time.time() - os.path.getmtime(lock_path) > 60.0:
                        os.remove(lock_path)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    logger.warning("Timed out waiting for SQLite startup DDL lock; proceeding cautiously.")
                    break
                await asyncio.sleep(0.1)
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
        return

    # Postgres advisory lock
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_lock(98234123)"))
        try:
            yield
        finally:
            await conn.execute(text("SELECT pg_advisory_unlock(98234123)"))


async def init_db():
    async with _startup_ddl_lock():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _run_versioned_migrations(conn)
