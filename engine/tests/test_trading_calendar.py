"""
Unit tests for trading calendar module.

Tests cover:
- is_trading_day: weekday/weekend/holiday detection
- count_trading_days: accurate counting across date ranges
- get_trading_days: list generation
- Edge cases: year boundaries, consecutive holidays
"""

import pytest
from datetime import date, datetime, timedelta, timezone
import pandas as pd

from src.utils import trading_calendar as tc
from src.utils.trading_calendar import (
    is_trading_day,
    count_trading_days,
    get_trading_days,
    trading_days_from_timestamp,
    get_trading_days_in_year,
    estimate_calendar_days_for_trading_days,
    get_next_trading_day,
    get_previous_trading_day,
    refresh_holidays,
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

    def test_full_cme_closures_not_trading_day(self):
        """Full CME closures (New Year's, Good Friday, Christmas) are the
        ONLY holidays that make a weekday a non-trading day (issue #886)."""
        # New Year's Day 2025
        assert is_trading_day(date(2025, 1, 1)) is False
        # Good Friday 2025
        assert is_trading_day(date(2025, 4, 18)) is False
        # Christmas 2025
        assert is_trading_day(date(2025, 12, 25)) is False
        # Good Friday 2026
        assert is_trading_day(date(2026, 4, 3)) is False

    def test_early_close_holidays_are_trading_days(self):
        """Issue #886: CME trades a real (shortened) Globex session on all
        federal holidays other than the three full closures — these MUST be
        trading days or the daily-bar export sweep silently skips days with
        real fills."""
        # MLK Day 2025
        assert is_trading_day(date(2025, 1, 20)) is True
        # Presidents Day 2025
        assert is_trading_day(date(2025, 2, 17)) is True
        # Memorial Day 2025
        assert is_trading_day(date(2025, 5, 26)) is True
        # Juneteenth 2025
        assert is_trading_day(date(2025, 6, 19)) is True
        # Independence Day 2025 (Friday — early close, still trades)
        assert is_trading_day(date(2025, 7, 4)) is True
        # Labor Day 2025
        assert is_trading_day(date(2025, 9, 1)) is True
        # Thanksgiving 2025
        assert is_trading_day(date(2025, 11, 27)) is True

    def test_observed_holidays(self):
        """Observed-date handling when the actual holiday falls on a weekend.

        Issue #886 receipt: 2026-07-03 (federal observed Independence Day for
        Saturday July 4) traded a FULL normal CME session — 107 live
        executions. CME does not follow the federal Saturday→Friday
        observance rule; only Christmas/New Year's observance applies."""
        assert is_trading_day(date(2026, 7, 3)) is True   # CME OPEN (#886)
        assert is_trading_day(date(2026, 7, 4)) is False  # Saturday
        # Christmas 2027: Dec 25 is Saturday, CME closes Friday Dec 24
        assert is_trading_day(date(2027, 12, 24)) is False

    def test_future_holidays_autosourced(self):
        """Issue #287 — holidays past the hardcoded seed (2027) must still be
        flagged correctly once ``pandas_market_calendars`` is loaded.

        Skipped if pandas_market_calendars is not installed (e.g. test env
        intentionally exercising the fallback path)."""
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed; future-year coverage relies on it")

        # 2028 Good Friday (April 14, 2028).
        assert is_trading_day(date(2028, 4, 14)) is False
        # 2029 Good Friday (March 30, 2029).
        assert is_trading_day(date(2029, 3, 30)) is False
        # 2030 Christmas (Wednesday Dec 25, 2030).
        assert is_trading_day(date(2030, 12, 25)) is False
        # 2028 MLK Day is an EARLY-CLOSE trading day (issue #886 semantics).
        assert is_trading_day(date(2028, 1, 17)) is True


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
        """Thanksgiving week has 5 trading days — Thanksgiving Thursday is a
        CME early-close session, not a full closure (issue #886)."""
        # Nov 24-28, 2025 (Mon-Fri, Thu is Thanksgiving = early close)
        assert count_trading_days(date(2025, 11, 24), date(2025, 11, 28)) == 5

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
        # 2025 has 261 weekdays minus 3 full CME closures = 258 (issue #886:
        # early-close holidays count as trading days).
        assert 256 <= trading_days <= 260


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
        """Full-closure holidays should not be in the list."""
        days = get_trading_days(date(2025, 12, 22), date(2025, 12, 26))
        # Christmas Dec 25 (full closure) should be excluded
        assert date(2025, 12, 25) not in days
        assert len(days) == 4
        # Thanksgiving (early close) IS included (issue #886)
        tg_days = get_trading_days(date(2025, 11, 24), date(2025, 11, 28))
        assert date(2025, 11, 27) in tg_days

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
        # 261 weekdays - 3 full closures (issue #886 semantics)
        assert 256 <= days_2025 <= 260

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
        """Next trading day should skip full-closure holidays."""
        # Christmas Eve 2025 (Wed) -> Friday Dec 26 (Dec 25 full closure)
        assert get_next_trading_day(date(2025, 12, 24)) == date(2025, 12, 26)
        # Day before Thanksgiving (Wed) -> Thanksgiving Thursday itself
        # (early close = trading day, issue #886)
        assert get_next_trading_day(date(2025, 11, 26)) == date(2025, 11, 27)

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

    def test_three_full_closures_per_year(self):
        """Each year has exactly 3 full CME closures: New Year's Day, Good
        Friday, Christmas (issue #886 — early closes are trading days)."""
        for year in [2024, 2025, 2026, 2027]:
            year_holidays = [h for h in CME_HOLIDAYS if h.year == year]
            assert len(year_holidays) == 3, (
                f"{year}: expected 3 full closures, got {sorted(year_holidays)}"
            )


class TestAutoSourcedHolidays:
    """Issue #287 — holiday set is sourced from pandas_market_calendars.

    These tests validate the auto-source machinery and the fallback path.
    """

    def test_set_covers_future_years(self):
        """The auto-sourced set must cover at least the next two calendar years.

        Skipped if pandas_market_calendars is not installed (fallback path
        intentionally caps at 2027 — covered separately)."""
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed; coverage test relies on it")

        from datetime import datetime as _dt
        current_year = _dt.utcnow().year
        max_year = max(h.year for h in CME_HOLIDAYS)
        assert max_year >= current_year + 2, (
            f"CME_HOLIDAYS only extends to {max_year}; "
            f"expected ≥ {current_year + 2} so 2028+ holidays resolve correctly"
        )

    def test_refresh_holidays_returns_same_set(self):
        """refresh_holidays() must repopulate the module-level set in place."""
        original_size = len(CME_HOLIDAYS)
        refreshed = refresh_holidays()
        # Same object identity — callers holding a reference to CME_HOLIDAYS
        # must continue to see the refreshed contents.
        assert refreshed is CME_HOLIDAYS
        # Refresh should never shrink the set drastically.
        assert len(CME_HOLIDAYS) >= original_size - 1

    def test_fallback_seed_intact(self):
        """The fallback seed must cover 2024-2031 so the engine keeps running
        even if pandas_market_calendars import fails — full closures only."""
        seed = tc._CME_HOLIDAYS_SEED
        for year in range(2024, 2032):
            year_holidays = [h for h in seed if h.year == year]
            assert len(year_holidays) == 3, (
                f"fallback seed year {year}: expected 3 full closures, "
                f"got {sorted(year_holidays)}"
            )
        # Issue #886: the federal Saturday→Friday observance date must NEVER
        # reappear in the seed — CME traded 2026-07-03 normally.
        assert date(2026, 7, 3) not in seed

    def test_build_emits_warning_when_pmc_missing(self, monkeypatch):
        """If pandas_market_calendars import fails, _build_cme_holidays must
        emit a UserWarning and return the fallback seed."""
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "pandas_market_calendars":
                raise ImportError("forced for test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        with pytest.warns(UserWarning, match="pandas_market_calendars"):
            result = tc._build_cme_holidays()

        # Returned the fallback seed contents.
        assert date(2025, 12, 25) in result
        assert date(2027, 12, 24) in result


class TestIssue886Regression:
    """Issue #886: 2026-07-03 was wrongly flagged a holiday (federal
    Saturday→Friday observance), which skipped the entire daily_bars export
    sweep on a day with 107 real executions and blocked the post-market
    audit. These tests pin the corrected behavior on BOTH source paths."""

    def test_2026_07_03_is_trading_day(self):
        """The #886 date is a trading day regardless of active source."""
        assert is_trading_day(date(2026, 7, 3)) is True
        assert date(2026, 7, 3) not in CME_HOLIDAYS

    def test_pmc_loader_actually_runs(self):
        """Issue #886 root cause 2: PR #294's loader used an unregistered
        calendar name AND called a tuple attribute as a method — it had
        NEVER successfully run. Prove the repaired loader executes and
        returns sane full-closure data."""
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed")

        loaded = tc._load_cme_holidays_from_pmc()
        assert loaded, "loader returned empty set"
        assert date(2026, 12, 25) in loaded   # Christmas 2026 full closure
        assert date(2026, 4, 3) in loaded     # Good Friday 2026 full closure
        assert date(2026, 7, 3) not in loaded  # the #886 date — CME OPEN

    def test_build_uses_pmc_without_fallback_warning(self):
        """With pmc installed, _build_cme_holidays must use the primary path
        and emit NO fallback warning. This is the test that would have
        caught #294's silently-dead loader on day one."""
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed")

        import warnings as _warnings
        with _warnings.catch_warnings(record=True) as caught:
            _warnings.simplefilter("always")
            result = tc._build_cme_holidays()
        fallback_warnings = [
            w for w in caught
            if issubclass(w.category, UserWarning)
            and "falling back" in str(w.message)
        ]
        assert not fallback_warnings, (
            f"pmc is installed but _build_cme_holidays fell back to the "
            f"seed: {[str(w.message)[:120] for w in fallback_warnings]}"
        )
        assert date(2026, 7, 3) not in result


class TestIssue911EarlyClose:
    """Issue #911 / PR #920: get_early_close(date, root) sources the PER-PRODUCT
    CME early-close time so daily-bar completeness checks clamp to that product's
    real halt — never earlier (which would silently swallow a genuine feed-drop
    short) and never later (which would leave the false 'Bar Export Short')."""

    ET = "America/New_York"

    def _require_pmc(self):
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed")

    def _et(self, dt):
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(self.ET))

    def test_equity_root_returns_13et(self):
        """Equity-index roots halt 13:00 ET on early-close days."""
        self._require_pmc()
        for root in ("NQ", "ES", "MNQ", "RTY", "mes"):  # incl. lowercase
            for d in (date(2025, 11, 28), date(2025, 7, 3), date(2025, 5, 26)):
                ec = tc.get_early_close(d, root)
                assert ec is not None, f"{root} {d}: expected early close"
                et = self._et(ec)
                assert et.date() == d
                assert (et.hour, et.minute) == (13, 0), (
                    f"{root} {d}: expected 13:00 ET, got {et.time()}")

    def test_per_product_times_differ_same_date(self):
        """PR #920 HIGH regression pin: on the SAME early-close date, a
        non-equity product's halt is LATER than equity's 13:00 ET — so a single
        equity clamp would suppress real shorts for that product. Gold on
        Memorial Day halts 14:30 ET; on Black Friday 13:45 ET; and 2025-07-03 is
        a FULL session for gold (None) though equity closes early."""
        self._require_pmc()
        # Memorial Day 2025: equity 13:00, gold 14:30.
        eq = self._et(tc.get_early_close(date(2025, 5, 26), "NQ"))
        gold = self._et(tc.get_early_close(date(2025, 5, 26), "GC"))
        assert (eq.hour, eq.minute) == (13, 0)
        assert (gold.hour, gold.minute) == (14, 30), (
            f"gold Memorial Day should halt 14:30 ET, got {gold.time()} — a "
            f"13:00 equity clamp would swallow real shorts 12:55–14:25")
        # Black Friday 2025: gold 13:45; treasuries 13:15.
        assert (self._et(tc.get_early_close(date(2025, 11, 28), "MGC")).hour,
                self._et(tc.get_early_close(date(2025, 11, 28), "MGC")).minute) == (13, 45)
        assert (self._et(tc.get_early_close(date(2025, 11, 28), "UB")).hour,
                self._et(tc.get_early_close(date(2025, 11, 28), "UB")).minute) == (13, 15)
        # 2025-07-03: full session for gold → None (no clamp), equity early.
        assert tc.get_early_close(date(2025, 7, 3), "GC") is None
        assert tc.get_early_close(date(2025, 7, 3), "NQ") is not None

    def test_unmapped_root_returns_none(self):
        """An unknown/unmapped product root never clamps (safe direction)."""
        self._require_pmc()
        assert tc.get_early_close(date(2025, 11, 28), "XYZ") is None
        assert tc.get_early_close(date(2025, 11, 28), None) is None
        assert tc.get_early_close(date(2025, 11, 28)) is None  # default None

    def test_normal_day_returns_none(self):
        """A normal full-length session returns None (zero clamp / no change)."""
        self._require_pmc()
        for root in ("NQ", "GC", "CL", "UB"):
            assert tc.get_early_close(date(2025, 7, 7), root) is None
            assert tc.get_early_close(date(2025, 11, 26), root) is None

    def test_full_closure_returns_none(self):
        """A full CME closure (Christmas) is not in any product schedule, so
        get_early_close returns None — and is_trading_day filters it upstream
        so the clamp is never reached on those days anyway."""
        self._require_pmc()
        assert tc.get_early_close(date(2025, 12, 25), "NQ") is None  # Christmas
        assert is_trading_day(date(2025, 12, 25)) is False

    def test_weekend_returns_none(self):
        """A weekend has no session → None."""
        self._require_pmc()
        assert tc.get_early_close(date(2025, 7, 5), "NQ") is None  # Saturday

    def test_degrades_to_none_when_pmc_unavailable_and_does_not_cache(self, monkeypatch):
        """If pmc import fails inside get_early_close it returns None (callers
        fall back to unclamped behaviour) rather than raising — AND the failure
        is NOT memoized, so a later healthy call still resolves (PR #920 F1)."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "pandas_market_calendars":
                raise ImportError("forced for test")
            return real_import(name, *args, **kwargs)

        d = date(2025, 11, 28)
        tc._early_close_cache.pop((d, "CME_Equity"), None)
        monkeypatch.setattr(builtins, "__import__", fake_import)
        assert tc.get_early_close(d, "NQ") is None
        # The exception path must NOT have cached a None verdict.
        assert (d, "CME_Equity") not in tc._early_close_cache
        # After pmc is restored (monkeypatch auto-undone at teardown) a fresh
        # call resolves; simulate here by removing the fake import.
        monkeypatch.undo()
        self._require_pmc()
        assert tc.get_early_close(d, "NQ") is not None


class TestIssue911PartialSetFloor:
    """Issue #911: _build_cme_holidays() must reject a NON-empty but partial
    pmc holiday set (a year contributing <2 full closures) and fall back to the
    seed — the prior code only rejected a fully-empty set, so a source that
    populated only some years would silently narrow is_trading_day() and trade
    a closed market."""

    def _window_years(self):
        current = datetime.now(timezone.utc).year
        return range(current - tc._HOLIDAY_LOOKBACK, current + tc._HOLIDAY_LOOKAHEAD + 1)

    def _healthy_set(self):
        s: set = set()
        for y in self._window_years():
            s |= {date(y, 1, 1), date(y, 4, 10), date(y, 12, 25)}
        return s

    def test_healthy_full_window_set_is_accepted(self, monkeypatch):
        """A set with ≥2 full closures for every window year passes the floor
        and is returned verbatim — no fallback warning."""
        healthy = self._healthy_set()
        monkeypatch.setattr(tc, "_load_cme_holidays_from_pmc", lambda: healthy)
        import warnings as _w

        with _w.catch_warnings(record=True) as caught:
            _w.simplefilter("always")
            result = tc._build_cme_holidays()
        fallback = [w for w in caught if "falling back" in str(w.message)]
        assert not fallback, f"healthy set should not warn: {[str(w.message) for w in fallback]}"
        assert result == healthy

    def test_exactly_two_closures_per_year_is_accepted(self, monkeypatch):
        """PR #920 F2: the floor is >=2, NOT >=3 — a boundary year with exactly
        2 full closures (a legitimate weekend-observance quirk) must be ACCEPTED,
        not rejected. Pins the exact threshold against a >=3 mutant."""
        two_per_year: set = set()
        for y in self._window_years():
            two_per_year |= {date(y, 1, 1), date(y, 12, 25)}  # exactly 2/yr
        monkeypatch.setattr(tc, "_load_cme_holidays_from_pmc", lambda: two_per_year)
        import warnings as _w

        with _w.catch_warnings(record=True) as caught:
            _w.simplefilter("always")
            result = tc._build_cme_holidays()
        fallback = [w for w in caught if "falling back" in str(w.message)]
        assert not fallback, (
            "exactly 2 closures/yr must pass the >=2 floor, but it fell back: "
            f"{[str(w.message)[:80] for w in fallback]}")
        assert result == two_per_year

    def test_partial_set_thin_year_falls_back_to_seed(self, monkeypatch):
        """A set where one window year has <2 closures trips the floor → warns
        'falling back' and returns the seed."""
        current = datetime.now(timezone.utc).year
        thin = self._healthy_set() - {date(current, 4, 10), date(current, 12, 25)}
        # current year now has only Jan 1 (1 < 2).
        monkeypatch.setattr(tc, "_load_cme_holidays_from_pmc", lambda: thin)

        with pytest.warns(UserWarning, match="falling back"):
            result = tc._build_cme_holidays()
        # Fell back to the seed (full-closure seed contents present).
        assert date(2025, 12, 25) in result
        assert date(2027, 12, 24) in result

    def test_empty_set_still_falls_back(self, monkeypatch):
        """The original empty-set rejection is preserved."""
        monkeypatch.setattr(tc, "_load_cme_holidays_from_pmc", lambda: set())
        with pytest.warns(UserWarning, match="falling back"):
            result = tc._build_cme_holidays()
        assert date(2025, 12, 25) in result

    def test_importerror_branch_logs(self, monkeypatch, caplog):
        """Issue #911 nit: the ImportError fallback branch must ALSO log (not
        just warn), so the fallback is visible in the log file even when stderr
        is discarded (the backfill gate runs under 2>/dev/null)."""
        import builtins
        import logging as _logging

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "pandas_market_calendars":
                raise ImportError("forced for test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        caplog.set_level(_logging.WARNING, logger="src.utils.trading_calendar")
        import warnings as _w

        with _w.catch_warnings():
            _w.simplefilter("ignore")
            tc._build_cme_holidays()
        assert "pandas_market_calendars not installed" in caplog.text, (
            f"ImportError branch must log a warning; caplog: {caplog.text!r}"
        )
