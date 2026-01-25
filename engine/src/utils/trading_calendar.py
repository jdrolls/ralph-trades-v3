"""
Trading Calendar for Ralph V3.5

Tracks CME futures trading days, excluding federal holidays.
Used for accurate phase scoring based on tradeable days.

Key distinction:
- "Days with trades" = days the strategy actually traded
- "Tradeable days" = days the market was open (even if strategy didn't trade)

A strategy that only trades once per week will take 5x longer in tradeable days
than its "days with trades" would suggest.
"""

from datetime import date, timedelta
from typing import List, Set, Optional, Union, Any, TYPE_CHECKING
from functools import lru_cache

if TYPE_CHECKING:
    import pandas as pd


# CME Futures Holidays (market closed or early close treated as closed)
# Source: CME Group Holiday Calendar
# These are the federal holidays when CME futures markets are closed
CME_HOLIDAYS: Set[date] = {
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
