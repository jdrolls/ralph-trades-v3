"""
Trading Calendar for Ralph V3.5

Tracks CME futures trading days, excluding federal holidays.
Used for accurate phase scoring based on tradeable days.

Key distinction:
- "Days with trades" = days the strategy actually traded
- "Tradeable days" = days the market was open (even if strategy didn't trade)

A strategy that only trades once per week will take 5x longer in tradeable days
than its "days with trades" would suggest.

Holiday sourcing (issue #287):
- Primary: ``pandas_market_calendars`` (``CMEGlobex_Futures`` exchange).
  Holiday rules are bundled in the package — no network call at import.
- Fallback: the ``_CME_HOLIDAYS_SEED`` literal below (covers 2024-2027). Used
  only when ``pandas_market_calendars`` is unavailable. On fallback, a warning
  is emitted at module-import time so silence cannot mask staleness.

The auto-sourced range is ``[current_year - 4, current_year + 5]`` so that
historical backtests still resolve and any forward projection up to five
years out (apex phase planning, etc.) is correct.
"""

import logging
import warnings
from datetime import date, datetime, timedelta
from typing import List, Set, Optional, Union, Any, TYPE_CHECKING
from functools import lru_cache

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)


# Hardcoded seed used ONLY as a fallback when ``pandas_market_calendars`` is
# unavailable. The auto-sourced ``CME_HOLIDAYS`` below supersedes this on
# every healthy import. Do NOT extend this seed annually — fix the source
# dependency instead.
# Source: CME Group Holiday Calendar
_CME_HOLIDAYS_SEED: Set[date] = {
    # 2024
    date(2024, 1, 1),  # New Year's Day
    date(2024, 1, 15),  # MLK Day
    date(2024, 2, 19),  # Presidents Day
    date(2024, 3, 29),  # Good Friday
    date(2024, 5, 27),  # Memorial Day
    date(2024, 6, 19),  # Juneteenth
    date(2024, 7, 4),  # Independence Day
    date(2024, 9, 2),  # Labor Day
    date(2024, 11, 28),  # Thanksgiving
    date(2024, 12, 25),  # Christmas
    # 2025
    date(2025, 1, 1),  # New Year's Day
    date(2025, 1, 20),  # MLK Day
    date(2025, 2, 17),  # Presidents Day
    date(2025, 4, 18),  # Good Friday
    date(2025, 5, 26),  # Memorial Day
    date(2025, 6, 19),  # Juneteenth
    date(2025, 7, 4),  # Independence Day
    date(2025, 9, 1),  # Labor Day
    date(2025, 11, 27),  # Thanksgiving
    date(2025, 12, 25),  # Christmas
    # 2026
    date(2026, 1, 1),  # New Year's Day
    date(2026, 1, 19),  # MLK Day
    date(2026, 2, 16),  # Presidents Day
    date(2026, 4, 3),  # Good Friday
    date(2026, 5, 25),  # Memorial Day
    date(2026, 6, 19),  # Juneteenth
    date(2026, 7, 3),  # Independence Day (observed - July 4 is Saturday)
    date(2026, 9, 7),  # Labor Day
    date(2026, 11, 26),  # Thanksgiving
    date(2026, 12, 25),  # Christmas
    # 2027
    date(2027, 1, 1),  # New Year's Day
    date(2027, 1, 18),  # MLK Day
    date(2027, 2, 15),  # Presidents Day
    date(2027, 3, 26),  # Good Friday
    date(2027, 5, 31),  # Memorial Day
    date(2027, 6, 18),  # Juneteenth (observed - June 19 is Saturday)
    date(2027, 7, 5),  # Independence Day (observed - July 4 is Sunday)
    date(2027, 9, 6),  # Labor Day
    date(2027, 11, 25),  # Thanksgiving
    date(2027, 12, 24),  # Christmas (observed - Dec 25 is Saturday)
}


# How far back / forward to materialise the auto-sourced holiday set.
# Window is ``[current_year - _HOLIDAY_LOOKBACK, current_year + _HOLIDAY_LOOKAHEAD]``.
# Lookahead must cover the longest forward projection any consumer makes
# (apex phase planning is the longest at ~2 years).
_HOLIDAY_LOOKBACK = 4
_HOLIDAY_LOOKAHEAD = 5


def _load_cme_holidays_from_pmc() -> Set[date]:
    """Load CME futures holidays from ``pandas_market_calendars``.

    Returns the set of holidays in the window
    ``[current_year - _HOLIDAY_LOOKBACK, current_year + _HOLIDAY_LOOKAHEAD]``.

    Raises:
        ImportError: if ``pandas_market_calendars`` is not installed.
        Exception: any other failure pulling the holiday list (propagated so
            the caller can decide to fall back).
    """
    import pandas_market_calendars as mcal  # type: ignore[import-untyped]
    import pandas as _pd

    cal = mcal.get_calendar("CMEGlobex_Futures")
    this_year = datetime.utcnow().year
    start = _pd.Timestamp(year=this_year - _HOLIDAY_LOOKBACK, month=1, day=1)
    end = _pd.Timestamp(year=this_year + _HOLIDAY_LOOKAHEAD, month=12, day=31)
    # ``holidays()`` returns an ``AbstractHolidayCalendar`` whose ``.holidays()``
    # accepts a (start, end) range and returns a ``DatetimeIndex``.
    holiday_index = cal.holidays().holidays(start=start, end=end, return_name=False)
    return {_pd.Timestamp(d).date() for d in holiday_index}


def _build_cme_holidays() -> Set[date]:
    """Return the active CME holiday set.

    Tries ``pandas_market_calendars`` first. On any failure, emits a
    ``UserWarning`` and falls back to ``_CME_HOLIDAYS_SEED``.
    """
    try:
        loaded = _load_cme_holidays_from_pmc()
        if not loaded:
            raise RuntimeError("pandas_market_calendars returned empty holiday set")
        return loaded
    except ImportError as exc:
        warnings.warn(
            "pandas_market_calendars not installed; falling back to hardcoded "
            "CME_HOLIDAYS seed (valid through 2027 only). Install it with "
            "`pip install pandas_market_calendars` to keep the holiday set "
            f"current. ({exc})",
            UserWarning,
            stacklevel=2,
        )
    except Exception as exc:  # noqa: BLE001 — defensive, surface any pmc failure
        warnings.warn(
            "Failed to auto-source CME holidays from pandas_market_calendars; "
            "falling back to hardcoded seed (valid through 2027 only). "
            f"Error: {exc!r}",
            UserWarning,
            stacklevel=2,
        )
        logger.exception("pandas_market_calendars CME holiday load failed")

    # Fallback path. Also emit a staleness warning if the seed's max year is
    # already behind the current year + 1.
    max_seed_year = max(d.year for d in _CME_HOLIDAYS_SEED)
    current_year = datetime.utcnow().year
    if max_seed_year < current_year + 1:
        warnings.warn(
            f"CME_HOLIDAYS fallback seed ends at {max_seed_year} but current "
            f"year is {current_year}. is_trading_day() may return True on "
            f"unlisted holidays after {max_seed_year}. Fix by installing "
            "pandas_market_calendars or extending _CME_HOLIDAYS_SEED.",
            UserWarning,
            stacklevel=2,
        )
    return set(_CME_HOLIDAYS_SEED)


# Public holiday set. Mutable Set[date] for API stability with prior versions.
# Tests and downstream callers can ``from src.utils.trading_calendar import
# CME_HOLIDAYS``. Re-populated lazily by ``refresh_holidays()`` if needed.
CME_HOLIDAYS: Set[date] = _build_cme_holidays()


def refresh_holidays() -> Set[date]:
    """Re-source CME_HOLIDAYS in-place.

    Useful for long-running processes that cross year boundaries (e.g. a
    process started in late December that needs the next year's holidays
    without a restart). Mutates the module-level ``CME_HOLIDAYS`` set so
    existing references continue to see the refreshed contents.

    Returns:
        The refreshed holiday set.
    """
    refreshed = _build_cme_holidays()
    CME_HOLIDAYS.clear()
    CME_HOLIDAYS.update(refreshed)
    # Bust the per-year trading-day cache so refresh actually takes effect.
    get_trading_days_in_year.cache_clear()
    return CME_HOLIDAYS


def is_trading_day(d: date) -> bool:
    """
    Check if a given date is a CME trading day.

    A trading day is any weekday (Mon-Fri) that is not a CME holiday.

    Args:
        d: The date to check

    Returns:
        True if the market is open, False otherwise
    """
    # Weekend check (Saturday = 5, Sunday = 6)
    if d.weekday() >= 5:
        return False

    # Holiday check
    if d in CME_HOLIDAYS:
        return False

    return True


def count_trading_days(start: date, end: date) -> int:
    """
    Count trading days between two dates (inclusive).

    Args:
        start: Start date (inclusive)
        end: End date (inclusive)

    Returns:
        Number of trading days in the range
    """
    if start > end:
        return 0

    count = 0
    current = start
    while current <= end:
        if is_trading_day(current):
            count += 1
        current += timedelta(days=1)

    return count


def get_trading_days(start: date, end: date) -> List[date]:
    """
    Get list of trading days between two dates (inclusive).

    Args:
        start: Start date (inclusive)
        end: End date (inclusive)

    Returns:
        List of dates that are trading days
    """
    if start > end:
        return []

    days = []
    current = start
    while current <= end:
        if is_trading_day(current):
            days.append(current)
        current += timedelta(days=1)

    return days


def trading_days_from_timestamp(start_ts: Any, end_ts: Any) -> int:
    """
    Convert timestamps to dates and count trading days.

    Convenience function for working with pandas timestamps.

    Args:
        start_ts: Start timestamp/date (pandas Timestamp, string, or date)
        end_ts: End timestamp/date (pandas Timestamp, string, or date)

    Returns:
        Number of trading days between the timestamps
    """
    # Import pandas only when needed (deferred import)
    import pandas as _pd  # noqa: F401

    # Convert start to date
    if isinstance(start_ts, date):
        start: date = start_ts
    elif hasattr(start_ts, "date") and callable(getattr(start_ts, "date")):
        start = start_ts.date()
    else:
        start = _pd.to_datetime(start_ts).date()

    # Convert end to date
    if isinstance(end_ts, date):
        end: date = end_ts
    elif hasattr(end_ts, "date") and callable(getattr(end_ts, "date")):
        end = end_ts.date()
    else:
        end = _pd.to_datetime(end_ts).date()

    return count_trading_days(start, end)


@lru_cache(maxsize=128)
def get_trading_days_in_year(year: int) -> int:
    """
    Get the number of trading days in a given year.

    Results are cached for performance.

    Args:
        year: The year to count

    Returns:
        Number of trading days in that year
    """
    return count_trading_days(date(year, 1, 1), date(year, 12, 31))


def estimate_calendar_days_for_trading_days(
    trading_days: int, trades_per_trading_day: float = 1.0
) -> int:
    """
    Estimate calendar days needed to accumulate N trading days.

    This is used for projecting how long a phase will take.
    On average, there are ~252 trading days per 365 calendar days.

    Args:
        trading_days: Target number of trading days
        trades_per_trading_day: How often the strategy trades (1.0 = daily)

    Returns:
        Estimated calendar days
    """
    # Average ratio of calendar to trading days
    CALENDAR_TO_TRADING_RATIO = 365.0 / 252.0  # ~1.45

    if trades_per_trading_day <= 0:
        return 365 * 2  # Maximum penalty

    # If strategy trades less than once per trading day, it needs more trading days
    effective_trading_days = trading_days / min(trades_per_trading_day, 1.0)

    return int(effective_trading_days * CALENDAR_TO_TRADING_RATIO)


def get_next_trading_day(d: date) -> date:
    """
    Get the next trading day after the given date.

    Args:
        d: The reference date

    Returns:
        The next trading day
    """
    next_day = d + timedelta(days=1)
    while not is_trading_day(next_day):
        next_day += timedelta(days=1)
    return next_day


def get_previous_trading_day(d: date) -> date:
    """
    Get the previous trading day before the given date.

    Args:
        d: The reference date

    Returns:
        The previous trading day
    """
    prev_day = d - timedelta(days=1)
    while not is_trading_day(prev_day):
        prev_day -= timedelta(days=1)
    return prev_day
