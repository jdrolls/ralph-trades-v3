"""Ralph Trades V3 - Utilities Package"""

from .hashing import hash_params, hash_run, normalize_params
from .logging import configure_logging, get_logger, RunContext
from .trading_calendar import (
    is_trading_day,
    count_trading_days,
    get_trading_days,
    trading_days_from_timestamp,
    get_trading_days_in_year,
    estimate_calendar_days_for_trading_days,
    get_next_trading_day,
    get_previous_trading_day,
    CME_HOLIDAYS,
)

__all__ = [
    "hash_params",
    "hash_run",
    "normalize_params",
    "configure_logging",
    "get_logger",
    "RunContext",
    # Trading calendar
    "is_trading_day",
    "count_trading_days",
    "get_trading_days",
    "trading_days_from_timestamp",
    "get_trading_days_in_year",
    "estimate_calendar_days_for_trading_days",
    "get_next_trading_day",
    "get_previous_trading_day",
    "CME_HOLIDAYS",
]
