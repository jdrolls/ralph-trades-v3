"""
Ralph Trades V3 - Database Connection Module

Provides async and sync database connections via SQLAlchemy.

V3.4.3: Increased pool sizes for parallel workers.
"""

import re

from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager, asynccontextmanager

from src.config import get_settings


settings = get_settings()

# Issue #1694: bound connect + hot-path statement/lock timeouts so a wedged
# Postgres cannot stall the live executor event loop. NOT a global engine
# statement_timeout — discovery + weekend refresh share this module.
CONNECT_TIMEOUT_SECONDS = 5
HOT_PATH_STATEMENT_TIMEOUT = "1s"
HOT_PATH_LOCK_TIMEOUT = "250ms"
# Required pre-send persist needs more headroom than mark/audit writes, but
# still must not hang forever on a wedged connection (issue #1694 review).
PRE_SEND_STATEMENT_TIMEOUT = "5s"
PRE_SEND_LOCK_TIMEOUT = "2s"
_PG_TIMEOUT_RE = re.compile(r"^\d+(ms|s|min|h)$")

# Sync engine (for scripts and simple operations)
# V3.16: Reduced pool_size for 16 workers (16 × 5 = 80 max connections)
sync_engine = create_engine(
    settings.database_url,
    pool_size=3,
    max_overflow=2,
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
)

# Async engine (for main loop)
# V3.16: Reduced pool_size for 16 workers (16 × 5 = 80 max connections)
async_engine = create_async_engine(
    settings.async_database_url,
    pool_size=3,
    max_overflow=2,
    pool_recycle=300,
    connect_args={"timeout": CONNECT_TIMEOUT_SECONDS},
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


def apply_hot_path_timeouts(
    session,
    statement_timeout=HOT_PATH_STATEMENT_TIMEOUT,
    lock_timeout=HOT_PATH_LOCK_TIMEOUT,
) -> None:
    """SET LOCAL lock/statement timeouts on an already-open transaction.

    LOCAL so the bound is per-transaction and cannot leak onto the next
    checkout of a pooled connection (discovery workers share this engine).
    PostgreSQL cannot bind SET arguments, so values are interpolated after
    a closed-form duration check.
    """
    if not _PG_TIMEOUT_RE.match(str(lock_timeout)):
        raise ValueError(f"invalid lock_timeout: {lock_timeout!r}")
    if not _PG_TIMEOUT_RE.match(str(statement_timeout)):
        raise ValueError(f"invalid statement_timeout: {statement_timeout!r}")
    # set_config(..., true) == SET LOCAL, but accepts a bound value.
    session.execute(
        text("SELECT set_config('lock_timeout', :lock_timeout, true)"),
        {"lock_timeout": str(lock_timeout)},
    )
    session.execute(
        text("SELECT set_config('statement_timeout', :statement_timeout, true)"),
        {"statement_timeout": str(statement_timeout)},
    )


@contextmanager
def get_db_bounded(
    statement_timeout=HOT_PATH_STATEMENT_TIMEOUT,
    lock_timeout=HOT_PATH_LOCK_TIMEOUT,
):
    """Sync session with hot-path lock/statement timeouts applied."""
    with get_db() as session:
        apply_hot_path_timeouts(session, statement_timeout, lock_timeout)
        yield session
