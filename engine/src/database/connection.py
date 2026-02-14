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
# V3.16: Reduced pool_size for 16 workers (16 × 5 = 80 max connections)
sync_engine = create_engine(
    settings.database_url,
    pool_size=3,
    max_overflow=2,
    pool_pre_ping=True,
    pool_recycle=300,
)

# Async engine (for main loop)
# V3.16: Reduced pool_size for 16 workers (16 × 5 = 80 max connections)
async_engine = create_async_engine(
    settings.async_database_url,
    pool_size=3,
    max_overflow=2,
    pool_recycle=300,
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
