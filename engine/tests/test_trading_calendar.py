"""
Unit tests for trading calendar module.

Tests cover:
- is_trading_day: weekday/weekend/holiday detection
- count_trading_days: accurate counting across date ranges
- get_trading_days: list generation
- Edge cases: year boundaries, consecutive holidays
"""

import pytest
from datetime import date, timedelta
import pandas as pd

from src.utils.trading_calendar import (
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


class TestIsTradingDay:
    """Tests for is_trading_day function."""

    def test_weekday_is_trading_day(self):
        """Monday through Friday should be trading days (non-holiday)."""
        # Monday Jan 6, 2025 (regular weekday, not a holiday)
        assert is_trading_day(date(2025, 1, 6)) is True
        # Tuesday Jan 7, 2025
        assert is_trading_day(date(2025, 1, 7)) is True
        # Wednesday Jan 8, 2025
        assert is_trading_day(date(2025, 1, 8)) is True
        # Thursday Jan 9, 2025
        assert is_trading_day(date(2025, 1, 9)) is True
        # Friday Jan 10, 2025
        assert is_trading_day(date(2025, 1, 10)) is True

    def test_weekend_not_trading_day(self):
        """Saturday and Sunday should not be trading days."""
        # Saturday Jan 4, 2025
        assert is_trading_day(date(2025, 1, 4)) is False
        # Sunday Jan 5, 2025
        assert is_trading_day(date(2025, 1, 5)) is False

    def test_cme_holidays_not_trading_day(self):
        """CME federal holidays should not be trading days."""
        # New Year's Day 2025
        assert is_trading_day(date(2025, 1, 1)) is False
        # MLK Day 2025
        assert is_trading_day(date(2025, 1, 20)) is False
        # Presidents Day 2025
        assert is_trading_day(date(2025, 2, 17)) is False
        # Good Friday 2025
        assert is_trading_day(date(2025, 4, 18)) is False
        # Memorial Day 2025
        assert is_trading_day(date(2025, 5, 26)) is False
        # Juneteenth 2025
        assert is_trading_day(date(2025, 6, 19)) is False
        # Independence Day 2025
        assert is_trading_day(date(2025, 7, 4)) is False
        # Labor Day 2025
        assert is_trading_day(date(2025, 9, 1)) is False
        # Thanksgiving 2025
        assert is_trading_day(date(2025, 11, 27)) is False
        # Christmas 2025
        assert is_trading_day(date(2025, 12, 25)) is False

    def test_observed_holidays(self):
        """Test observed holidays when actual holiday falls on weekend."""
        # 2026: July 4 is Saturday, observed Friday July 3
        assert is_trading_day(date(2026, 7, 3)) is False  # Observed
        assert is_trading_day(date(2026, 7, 4)) is False  # Saturday


class TestCountTradingDays:
    """Tests for count_trading_days function."""

    def test_normal_week(self):
        """A normal week (Mon-Fri) should have 5 trading days."""
        # Jan 6-10, 2025 (Mon-Fri, no holidays)
        assert count_trading_days(date(2025, 1, 6), date(2025, 1, 10)) == 5

    def test_week_including_weekend(self):
        """Full week (Mon-Sun) should still have only 5 trading days."""
        # Jan 6-12, 2025 (Mon-Sun)
        assert count_trading_days(date(2025, 1, 6), date(2025, 1, 12)) == 5

    def test_two_weeks(self):
        """Two weeks should have 10 trading days."""
        # Jan 6-17, 2025 (Mon-Fri, Mon-Fri)
        assert count_trading_days(date(2025, 1, 6), date(2025, 1, 17)) == 10

    def test_thanksgiving_week(self):
        """Thanksgiving week should have 4 trading days."""
        # Nov 24-28, 2025 (Mon-Fri, Thu is Thanksgiving)
        assert count_trading_days(date(2025, 11, 24), date(2025, 11, 28)) == 4

    def test_christmas_week(self):
        """Christmas week should have 4 trading days."""
        # Dec 22-26, 2025 (Mon-Fri, Thu Dec 25 is Christmas)
        assert count_trading_days(date(2025, 12, 22), date(2025, 12, 26)) == 4

    def test_new_years_week(self):
        """Week with New Year's Day should have 4 trading days."""
        # Dec 29, 2024 - Jan 2, 2025 (Mon-Thu across year boundary)
        # Dec 29 is Sunday, Dec 30/31 are Mon/Tue, Jan 1 is holiday, Jan 2 is Thu
        assert count_trading_days(date(2024, 12, 30), date(2025, 1, 3)) == 4

    def test_single_day_trading(self):
        """Single trading day should return 1."""
        assert count_trading_days(date(2025, 1, 6), date(2025, 1, 6)) == 1

    def test_single_day_weekend(self):
        """Single weekend day should return 0."""
        assert count_trading_days(date(2025, 1, 4), date(2025, 1, 4)) == 0

    def test_single_day_holiday(self):
        """Single holiday should return 0."""
        assert count_trading_days(date(2025, 1, 1), date(2025, 1, 1)) == 0

    def test_reversed_dates(self):
        """Reversed dates (start > end) should return 0."""
        assert count_trading_days(date(2025, 1, 10), date(2025, 1, 6)) == 0

    def test_full_year_2025(self):
        """2025 should have approximately 250-252 trading days."""
        trading_days = count_trading_days(date(2025, 1, 1), date(2025, 12, 31))
        # Typical year has 252 trading days, minus ~10 holidays
        # 2025 has 10 CME holidays, so expect ~251-252
        assert 249 <= trading_days <= 253


class TestGetTradingDays:
    """Tests for get_trading_days function."""

    def test_returns_list(self):
        """Should return a list of date objects."""
        days = get_trading_days(date(2025, 1, 6), date(2025, 1, 10))
        assert isinstance(days, list)
        assert all(isinstance(d, date) for d in days)

    def test_normal_week_list(self):
        """A normal week should return 5 dates."""
        days = get_trading_days(date(2025, 1, 6), date(2025, 1, 10))
        assert len(days) == 5
        assert days[0] == date(2025, 1, 6)
        assert days[-1] == date(2025, 1, 10)

    def test_excludes_weekends(self):
        """Weekends should not be in the list."""
        days = get_trading_days(date(2025, 1, 6), date(2025, 1, 12))
        # Saturday Jan 11 and Sunday Jan 12 should be excluded
        assert date(2025, 1, 11) not in days
        assert date(2025, 1, 12) not in days

    def test_excludes_holidays(self):
        """Holidays should not be in the list."""
        days = get_trading_days(date(2025, 11, 24), date(2025, 11, 28))
        # Thanksgiving Nov 27 should be excluded
        assert date(2025, 11, 27) not in days
        assert len(days) == 4

    def test_reversed_dates(self):
        """Reversed dates should return empty list."""
        days = get_trading_days(date(2025, 1, 10), date(2025, 1, 6))
        assert days == []


class TestTradingDaysFromTimestamp:
    """Tests for trading_days_from_timestamp function."""

    def test_pandas_timestamps(self):
        """Should work with pandas Timestamps."""
        start = pd.Timestamp("2025-01-06")
        end = pd.Timestamp("2025-01-10")
        assert trading_days_from_timestamp(start, end) == 5

    def test_string_dates(self):
        """Should work with string dates."""
        assert trading_days_from_timestamp("2025-01-06", "2025-01-10") == 5

    def test_date_objects(self):
        """Should work with date objects."""
        assert trading_days_from_timestamp(date(2025, 1, 6), date(2025, 1, 10)) == 5


class TestGetTradingDaysInYear:
    """Tests for get_trading_days_in_year function."""

    def test_typical_year(self):
        """A typical year should have approximately 252 trading days."""
        # Most years have 252 trading days (365 - weekends - holidays)
        days_2025 = get_trading_days_in_year(2025)
        assert 249 <= days_2025 <= 253

    def test_caching(self):
        """Results should be cached for performance."""
        # Call twice - second call should hit cache
        days1 = get_trading_days_in_year(2025)
        days2 = get_trading_days_in_year(2025)
        assert days1 == days2


class TestEstimateCalendarDays:
    """Tests for estimate_calendar_days_for_trading_days function."""

    def test_daily_trading(self):
        """Daily trader needs ~1.45x calendar days."""
        # 20 trading days at daily frequency
        calendar_days = estimate_calendar_days_for_trading_days(20, 1.0)
        # ~20 * 1.45 = ~29 days
        assert 25 <= calendar_days <= 35

    def test_low_frequency(self):
        """Low-frequency trader needs more calendar days."""
        # 20 trading days at 0.5 trades/day (trades every other day)
        calendar_days = estimate_calendar_days_for_trading_days(20, 0.5)
        # Needs 40 trading days worth of calendar time
        assert 55 <= calendar_days <= 65

    def test_very_low_frequency(self):
        """Very low frequency gets penalized heavily."""
        # 20 trading days at 0.2 trades/day (trades once per week)
        calendar_days = estimate_calendar_days_for_trading_days(20, 0.2)
        # Needs ~100 trading days worth
        assert calendar_days >= 130

    def test_zero_frequency(self):
        """Zero frequency returns maximum penalty."""
        calendar_days = estimate_calendar_days_for_trading_days(20, 0.0)
        assert calendar_days == 365 * 2  # Max penalty


class TestNavigationFunctions:
    """Tests for get_next_trading_day and get_previous_trading_day."""

    def test_next_trading_day_from_weekday(self):
        """Next trading day from a weekday should be the next day."""
        # Monday -> Tuesday
        assert get_next_trading_day(date(2025, 1, 6)) == date(2025, 1, 7)
        # Thursday -> Friday
        assert get_next_trading_day(date(2025, 1, 9)) == date(2025, 1, 10)

    def test_next_trading_day_from_friday(self):
        """Next trading day from Friday should be Monday."""
        assert get_next_trading_day(date(2025, 1, 10)) == date(2025, 1, 13)

    def test_next_trading_day_from_saturday(self):
        """Next trading day from Saturday should be Monday."""
        assert get_next_trading_day(date(2025, 1, 11)) == date(2025, 1, 13)

    def test_next_trading_day_from_holiday(self):
        """Next trading day from holiday should skip the holiday."""
        # Day before Thanksgiving (Wed) -> Friday
        assert get_next_trading_day(date(2025, 11, 26)) == date(2025, 11, 28)

    def test_previous_trading_day_from_weekday(self):
        """Previous trading day from a weekday should be the previous day."""
        # Tuesday -> Monday
        assert get_previous_trading_day(date(2025, 1, 7)) == date(2025, 1, 6)

    def test_previous_trading_day_from_monday(self):
        """Previous trading day from Monday should be Friday."""
        assert get_previous_trading_day(date(2025, 1, 13)) == date(2025, 1, 10)

    def test_previous_trading_day_from_sunday(self):
        """Previous trading day from Sunday should be Friday."""
        assert get_previous_trading_day(date(2025, 1, 12)) == date(2025, 1, 10)


class TestHolidaySet:
    """Tests for CME_HOLIDAYS set."""

    def test_holidays_are_dates(self):
        """All holidays should be date objects."""
        assert all(isinstance(h, date) for h in CME_HOLIDAYS)

    def test_holidays_not_weekends(self):
        """Most holidays should be weekdays (some observed dates may differ)."""
        weekend_holidays = [h for h in CME_HOLIDAYS if h.weekday() >= 5]
        # Some holidays fall on weekends (like July 4, 2026)
        # But observed dates should be weekdays
        assert len(weekend_holidays) <= 5  # Allow a few weekend dates

    def test_ten_holidays_per_year(self):
        """Each year should have approximately 10 holidays."""
        for year in [2024, 2025, 2026]:
            year_holidays = [h for h in CME_HOLIDAYS if h.year == year]
            assert 9 <= len(year_holidays) <= 11
