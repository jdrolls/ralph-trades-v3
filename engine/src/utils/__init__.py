"""Ralph Trades V3 - Utilities Package"""

from .hashing import hash_params, hash_run, normalize_params
from .logging import configure_logging, get_logger, RunContext
from .trading_calendar import (
    CME_HOLIDAYS,
    DEFAULT_TRADING_SESSION_CALENDAR_ID,
    TRADING_SESSION_CALENDAR_VERSION,
    TRADING_SESSION_REOPEN_HOUR,
    TRADING_SESSION_TIMEZONE,
    TradingSessionCalendar,
    count_trading_days,
    estimate_calendar_days_for_trading_days,
    get_next_trading_day,
    get_previous_trading_day,
    get_trading_days,
    get_trading_days_in_year,
    get_trading_session_calendar,
    is_trading_day,
    trading_days_from_timestamp,
    trading_session_contract,
    trading_session_date,
    trading_session_dates,
    trading_session_ordinals,
)

__all__ = [
    "hash_params",
    "hash_run",
    "normalize_params",
    "configure_logging",
    "get_logger",
    "RunContext",
    # Trading calendar
    "DEFAULT_TRADING_SESSION_CALENDAR_ID",
    "TRADING_SESSION_CALENDAR_VERSION",
    "TRADING_SESSION_TIMEZONE",
    "TRADING_SESSION_REOPEN_HOUR",
    "TradingSessionCalendar",
    "get_trading_session_calendar",
    "trading_session_dates",
    "trading_session_date",
    "trading_session_ordinals",
    "trading_session_contract",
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
