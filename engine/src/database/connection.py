"""
Ralph Trades V3 - Database Connection Module

Provides async and sync database connections via SQLAlchemy.
"""

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager, asynccontextmanager

from src.config import get_settings


settings = get_settings()

# Sync engine (for scripts and simple operations)
sync_engine = create_engine(
    settings.database_url,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True,
)

# Async engine (for main loop)
async_engine = create_async_engine(
    settings.async_database_url,
    pool_size=10,
    max_overflow=20,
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
