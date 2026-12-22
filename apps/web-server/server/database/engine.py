"""
Async SQLAlchemy engine and session management for SQLite.

Uses aiosqlite for async access with WAL mode enabled for
concurrent read/write support across multiple connections.
"""

import logging
from collections.abc import AsyncGenerator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ..paths import get_data_dir
from .models import Base

logger = logging.getLogger(__name__)

# Database file location: ~/.openmagic-ai/data.db
DATABASE_DIR = get_data_dir()
DATABASE_PATH = DATABASE_DIR / "data.db"
DATABASE_URL = f"sqlite+aiosqlite:///{DATABASE_PATH}"

# Create the async engine
engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    # Pool settings tuned for SQLite
    pool_pre_ping=True,
    connect_args={"check_same_thread": False},
)

# Async session factory
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def _enable_wal_mode(dbapi_connection, connection_record):
    """Enable WAL mode on every new SQLite connection.

    WAL (Write-Ahead Logging) mode allows concurrent readers and a
    single writer, which is essential for a web server handling
    multiple simultaneous requests.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


# Register the WAL mode listener on the sync engine
# (aiosqlite wraps a sync connection under the hood)
event.listen(engine.sync_engine, "connect", _enable_wal_mode)


async def init_db() -> None:
    """Initialize the database by creating all tables.

    Ensures the data directory exists and creates all tables defined
    in the ORM models. Safe to call multiple times -- existing tables
    are not recreated.  ``create_all`` never adds columns to existing
    tables, so a lightweight idempotent column migration runs for
    ``llm_endpoints`` right after (see :func:`_ensure_llm_endpoint_columns`).
    """
    # Ensure directory exists
    DATABASE_DIR.mkdir(parents=True, exist_ok=True)

    logger.info(f"Initializing database at {DATABASE_PATH}")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_llm_endpoint_columns)

    # Verify WAL mode is active
    async with engine.connect() as conn:
        result = await conn.execute(text("PRAGMA journal_mode"))
        mode = result.scalar()
        logger.info(f"SQLite journal mode: {mode}")

    # Ensure a default user exists when auth is disabled
    from ..config import get_settings
    settings = get_settings()
    if settings.DISABLE_AUTH:
        from .models import User
        async with async_session_factory() as session:
            from sqlalchemy import select
            existing = await session.execute(
                select(User).where(User.id == "default")
            )
            if not existing.scalar_one_or_none():
                session.add(User(
                    id="default",
                    email="default@localhost",
                    name="Default User",
                    password_hash="disabled",
                    role="admin",
                    is_active=True,
                ))
                await session.commit()
                logger.info("Created default user for auth-disabled mode")

    logger.info("Database initialization complete")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session.

    Usage in route handlers::

        @router.get("/items")
        async def list_items(db: AsyncSession = Depends(get_db)):
            result = await db.execute(select(Item))
            return result.scalars().all()

    The session is automatically closed when the request finishes.
    Commits must be done explicitly within the route handler.
    """
    async with async_session_factory() as session:
        try:
            yield session
        finally:
            await session.close()


# Columns added to llm_endpoints after the initial release. The project has
# no Alembic; ``Base.metadata.create_all`` does not ALTER existing tables, so
# these are added idempotently via PRAGMA table_info + ALTER TABLE (SQLite).
_LLM_ENDPOINT_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("auto_discovered", "BOOLEAN NOT NULL DEFAULT 0"),
    ("models_json", "TEXT"),
    ("last_seen_at", "DATETIME"),
)


def _ensure_llm_endpoint_columns(conn) -> None:
    """Idempotently add missing llm_endpoints columns.

    Takes a SQLAlchemy sync ``Connection`` (the facade handed to
    ``run_sync`` inside ``init_db``).  Runs inside the surrounding
    transaction — the caller commits the DDL.
    """
    rows = conn.exec_driver_sql("PRAGMA table_info(llm_endpoints)").fetchall()
    if not rows:
        # Table does not exist yet — create_all creates it with the full
        # schema, nothing to migrate.
        return

    existing = {row[1] for row in rows}  # PRAGMA: cid, name, type, ...
    for name, ddl in _LLM_ENDPOINT_ADDED_COLUMNS:
        if name not in existing:
            conn.exec_driver_sql(f"ALTER TABLE llm_endpoints ADD COLUMN {name} {ddl}")
            logger.info("Added missing column llm_endpoints.%s", name)
