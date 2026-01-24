"""
Ralph Trades V3 - Database Connection Module

Provides async and sync database connections via SQLAlchemy.

V3.4.3: Increased pool sizes for parallel workers.
"""

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager, asynccontextmanager

from src.config import get_settings


settings = get_settings()

# Sync engine (for scripts and simple operations)
# V3.4.3: Increased pool_size from 5 to 20 for parallel workers
sync_engine = create_engine(
    settings.database_url,
    pool_size=20,
    max_overflow=20,
    pool_pre_ping=True,
)

# Async engine (for main loop)
# V3.4.3: Increased pool_size from 10 to 30 for parallel workers
async_engine = create_async_engine(
    settings.async_database_url,
    pool_size=30,
    max_overflow=30,
)

# Session factories
SyncSessionLocal = sessionmaker(bind=sync_engine, class_=Session)
AsyncSessionLocal = sessionmaker(
    bind=async_engine, class_=AsyncSession, expire_on_commit=False
)


@contextmanager
def get_db() -> Session:
    """Get a sync database session."""
    session = SyncSessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@asynccontextmanager
async def get_async_db() -> AsyncSession:
    """Get an async database session."""
    session = AsyncSessionLocal()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
