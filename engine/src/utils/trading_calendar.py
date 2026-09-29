"""
Trading Calendar for Ralph V3.5

Tracks CME futures trading days, excluding federal holidays.
Used for accurate phase scoring based on tradeable days.

Key distinction:
- "Days with trades" = days the strategy actually traded
- "Tradeable days" = days the market was open (even if strategy didn't trade)

A strategy that only trades once per week will take 5x longer in tradeable days
than its "days with trades" would suggest.

Holiday sourcing (issue #287, corrected by issue #886):
- Primary: ``pandas_market_calendars`` (``us_futures`` calendar — CME Globex
  FULL-closure days only). Holiday rules are bundled in the package — no
  network call at import.
- Fallback: the ``_CME_HOLIDAYS_SEED`` literal below (covers 2024-2031). Used
  only when ``pandas_market_calendars`` is unavailable. On fallback, a warning
  is emitted at module-import time so silence cannot mask staleness.

Holiday SEMANTICS (issue #886): a "holiday" here means a FULL CME Globex
closure — only New Year's Day, Good Friday, and Christmas (observed). All
other US holidays (MLK, Presidents Day, Memorial Day, Juneteenth,
Independence Day, Labor Day, Thanksgiving) are EARLY-CLOSE sessions on CME:
Globex trades a real (shortened) session, real fills occur, and daily bars
exist — so ``is_trading_day()`` returns True for them. Receipt: 2026-07-03
(the federal "observed" Independence Day for Saturday July 4) traded a full
normal CME session (107 live executions), but the old federal-style holiday
list flagged it closed, which skipped the entire daily_bars export sweep and
blocked the post-market audit. CME does NOT follow the 5 U.S.C. 6103
Saturday→Friday federal observance rule. Never re-add federal-calendar
observance dates to this module.

The auto-sourced range is ``[current_year - 4, current_year + 5]`` so that
historical backtests still resolve and any forward projection up to five
years out (apex phase planning, etc.) is correct.
"""

from __future__ import annotations

import logging
import warnings
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Any, List, Optional, Set

import numpy as np
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Versioned simulation session contract (#1683)
# ---------------------------------------------------------------------------
# Session IDs are deliberately separate from:
#   * entry windows (backtest/vectorized.py),
#   * calendar-day evaluation expiry (apex.py), and
#   * payout qualifying-day rules (the selected firm configuration).
# This contract only answers which trading session owns a timestamp. Keeping
# it here gives simulation, market-edge metrics, and backtest output one source
# for the DST-aware session boundary.
DEFAULT_TRADING_SESSION_CALENDAR_ID = "cme-globex"
TRADING_SESSION_CALENDAR_VERSION = "cme-globex-session-v1"
TRADING_SESSION_TIMEZONE = "America/New_York"
TRADING_SESSION_REOPEN_HOUR = 18
APEX_ENTRY_WINDOW_VERSION = "apex-entry-window-v1"
APEX_EARLY_CLOSES_VERSION = "apex-early-closes-v1"
APEX_SESSION_CLOSE_HOUR = 16
APEX_SESSION_CLOSE_MINUTE = 59

# Entry-window overrides are part of the same explicit contract as the session
# ID, but remain a separate rule from session ownership and expiry. This table
# is the shared source used by the vectorized backtester and its persisted
# simulation contract. Product-specific export completeness continues to use
# ``get_early_close`` below, which is intentionally a separate contract.
APEX_HOLIDAY_EARLY_CLOSES: dict[str, tuple[int, int]] = {
    "2025-01-20": (13, 0),
    "2025-05-23": (13, 0),
    "2025-07-03": (13, 0),
    "2025-11-28": (13, 0),
    "2025-12-24": (13, 0),
    "2025-12-31": (13, 0),
    "2026-01-19": (13, 0),
    "2026-05-22": (13, 0),
    "2026-07-02": (13, 0),
    "2026-11-27": (13, 0),
    "2026-12-24": (13, 0),
    "2026-12-31": (13, 0),
}


@dataclass(frozen=True)
class TradingSessionCalendar:
    """Immutable identity and boundary contract for a trading-session calendar."""

    calendar_id: str
    version: str
    timezone: str
    reopen_hour: int


CME_GLOBEX_SESSION_CALENDAR = TradingSessionCalendar(
    calendar_id=DEFAULT_TRADING_SESSION_CALENDAR_ID,
    version=TRADING_SESSION_CALENDAR_VERSION,
    timezone=TRADING_SESSION_TIMEZONE,
    reopen_hour=TRADING_SESSION_REOPEN_HOUR,
)

# The registry is intentionally explicit. A caller cannot silently fall back
# to UTC dates when a firm/product calendar is unknown.
TRADING_SESSION_CALENDARS = {
    DEFAULT_TRADING_SESSION_CALENDAR_ID: CME_GLOBEX_SESSION_CALENDAR,
}


def get_trading_session_calendar(
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> TradingSessionCalendar:
    """Resolve a supported firm/product session calendar or fail closed."""
    try:
        calendar = TRADING_SESSION_CALENDARS[calendar_id]
    except (KeyError, TypeError):
        raise ValueError(f"unsupported trading session calendar: {calendar_id!r}") from None
    return calendar


def trading_session_dates(
    times: Any,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
):
    """Return timezone-aware local-midnight session IDs for timestamp values.

    Naive timestamps follow the engine-wide input contract and are interpreted
    as UTC. The 18:00 ET reopen starts the following session. Conversion is
    performed before extracting the local date, so both DST transitions and
    UTC-midnight crossings retain the correct session identity.
    """
    import pandas as _pd

    calendar = get_trading_session_calendar(calendar_id)
    try:
        timestamps = _pd.DatetimeIndex(_pd.to_datetime(times, utc=True, errors="raise"))
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("trading session timestamps must be datetime-coercible") from error
    if timestamps.hasnans:
        raise ValueError("trading session timestamps must not contain NaT")

    local = timestamps.tz_convert(calendar.timezone)
    # Build the date labels while naive, then localize them at midnight. Adding
    # a 24-hour timedelta to a tz-aware midnight is not a calendar-day add: on
    # the fall DST transition it lands at 23:00 of the prior local date.
    local_dates = _pd.DatetimeIndex(local.date)
    session_dates = local_dates + _pd.to_timedelta(
        (local.hour >= calendar.reopen_hour).astype(np.int64), unit="D"
    )
    return session_dates.tz_localize(calendar.timezone)


def trading_session_date(
    value: Any,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
):
    """Return one session ID as a naive midnight ``pandas.Timestamp``."""
    return trading_session_dates([value], calendar_id=calendar_id)[0].tz_localize(None)


def trading_session_ordinals(
    times: Any,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> np.ndarray:
    """Return integer session IDs suitable for the Numba simulation kernels."""
    sessions = trading_session_dates(times, calendar_id=calendar_id)
    return np.fromiter(
        (session.date().toordinal() for session in sessions),
        dtype=np.int64,
        count=len(sessions),
    )


def trading_session_contract(
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> dict[str, Any]:
    """Return serializable version metadata for persisted simulation results."""
    calendar = get_trading_session_calendar(calendar_id)
    contract = asdict(calendar)
    contract.update(
        session_id_semantics="local_date_after_reopen",
        boundary=f"{calendar.reopen_hour:02d}:00 local time",
    )
    return contract


def apex_entry_window_contract() -> dict[str, Any]:
    """Return the versioned Apex entry/close-window contract."""
    return {
        "version": APEX_ENTRY_WINDOW_VERSION,
        "timezone": TRADING_SESSION_TIMEZONE,
        "session_close": f"{APEX_SESSION_CLOSE_HOUR:02d}:{APEX_SESSION_CLOSE_MINUTE:02d}",
        "overnight_holds_allowed": False,
        "early_closes_version": APEX_EARLY_CLOSES_VERSION,
        "early_close_count": len(APEX_HOLIDAY_EARLY_CLOSES),
    }


# Hardcoded seed used ONLY as a fallback when ``pandas_market_calendars`` is
# unavailable. The auto-sourced ``CME_HOLIDAYS`` below supersedes this on
# every healthy import. Do NOT extend this seed annually — fix the source
# dependency instead.
#
# FULL-CLOSURE days only (issue #886): New Year's Day, Good Friday, and
# Christmas (observed). Mirrors ``pandas_market_calendars`` ``us_futures``
# verbatim for 2024-2031. Early-close holidays (MLK, Presidents, Memorial,
# Juneteenth, Independence Day, Labor Day, Thanksgiving) are TRADING days —
# see module docstring. NEVER add a federal Saturday→Friday "observed" date
# (e.g. 2026-07-03): CME trades those days.
_CME_HOLIDAYS_SEED: Set[date] = {
    # 2024
    date(2024, 1, 1),    # New Year's Day
    date(2024, 3, 29),   # Good Friday
    date(2024, 12, 25),  # Christmas
    # 2025
    date(2025, 1, 1),    # New Year's Day
    date(2025, 4, 18),   # Good Friday
    date(2025, 12, 25),  # Christmas
    # 2026
    date(2026, 1, 1),    # New Year's Day
    date(2026, 4, 3),    # Good Friday
    date(2026, 12, 25),  # Christmas
    # 2027
    date(2027, 1, 1),    # New Year's Day
    date(2027, 3, 26),   # Good Friday
    date(2027, 12, 24),  # Christmas (observed - Dec 25 is Saturday; CME closes Fri)
    # 2028
    date(2028, 1, 1),    # New Year's Day (Saturday — weekend rule already covers)
    date(2028, 4, 14),   # Good Friday
    date(2028, 12, 25),  # Christmas
    # 2029
    date(2029, 1, 1),    # New Year's Day
    date(2029, 3, 30),   # Good Friday
    date(2029, 12, 25),  # Christmas
    # 2030
    date(2030, 1, 1),    # New Year's Day
    date(2030, 4, 19),   # Good Friday
    date(2030, 12, 25),  # Christmas
    # 2031
    date(2031, 1, 1),    # New Year's Day
    date(2031, 4, 11),   # Good Friday
    date(2031, 12, 25),  # Christmas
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

    # ``us_futures`` = CME Globex FULL-closure days only (New Year's, Good
    # Friday, Christmas). Issue #886: the previous name "CMEGlobex_Futures"
    # is NOT a registered pmc calendar (get_calendar raised RuntimeError),
    # and ``cal.holidays().holidays`` is a TUPLE attribute, not a method —
    # the old ``.holidays(start=..., end=...)`` call raised TypeError. Both
    # bugs meant this loader had NEVER successfully run and every import
    # silently fell back to the (also-wrong) hardcoded seed.
    cal = mcal.get_calendar("us_futures")
    this_year = datetime.now(timezone.utc).year
    lo = date(this_year - _HOLIDAY_LOOKBACK, 1, 1)
    hi = date(this_year + _HOLIDAY_LOOKAHEAD, 12, 31)
    # ``cal.holidays()`` returns a ``CustomBusinessDay`` whose ``.holidays``
    # attribute is a tuple of numpy.datetime64 spanning the calendar's full
    # rule range; filter it to our materialisation window.
    all_holidays = cal.holidays().holidays
    out: Set[date] = set()
    for d in all_holidays:
        dd = _pd.Timestamp(d).date()
        if lo <= dd <= hi:
            out.add(dd)
    return out


def _build_cme_holidays() -> Set[date]:
    """Return the active CME holiday set.

    Tries ``pandas_market_calendars`` first. On any failure, emits a
    ``UserWarning`` and falls back to ``_CME_HOLIDAYS_SEED``.
    """
    try:
        loaded = _load_cme_holidays_from_pmc()
        if not loaded:
            raise RuntimeError("pandas_market_calendars returned empty holiday set")
        # Issue #911: partial-set sanity floor. A healthy ``us_futures`` load
        # yields exactly 3 full closures per year (New Year's, Good Friday,
        # Christmas). The prior empty-check let a NON-empty but partial/garbage
        # set through — a source that populated only some years would silently
        # NARROW the holiday set and make ``is_trading_day()`` return True on
        # real full closures (the dangerous direction: trading a closed market).
        # Require every year in the materialisation window to contribute ≥2 full
        # closures (≥2, not 3, tolerates a boundary weekend-observance quirk);
        # otherwise treat the load as untrustworthy and fall back to the seed.
        this_year = datetime.now(timezone.utc).year
        per_year: dict[int, int] = {}
        for h in loaded:
            per_year[h.year] = per_year.get(h.year, 0) + 1
        thin_years = [
            y
            for y in range(
                this_year - _HOLIDAY_LOOKBACK, this_year + _HOLIDAY_LOOKAHEAD + 1
            )
            if per_year.get(y, 0) < 2
        ]
        if thin_years:
            raise RuntimeError(
                "pandas_market_calendars us_futures returned a partial holiday "
                f"set: years {thin_years} have <2 full closures (expected 3/yr)"
            )
        return loaded
    except ImportError as exc:
        warnings.warn(
            "pandas_market_calendars not installed; falling back to hardcoded "
            "CME_HOLIDAYS seed (valid through 2031 only). Install it with "
            "`pip install pandas_market_calendars` to keep the holiday set "
            f"current. ({exc})",
            UserWarning,
            stacklevel=2,
        )
        # Issue #911 nit: mirror the general-Exception branch and ALSO log, so
        # the fallback is visible in the log file even when Python warnings are
        # silenced or stderr is discarded (the daily-ibkr-backfill gate runs the
        # importing process under ``2>/dev/null``, which swallows warn output).
        logger.warning(
            "pandas_market_calendars not installed; using hardcoded CME_HOLIDAYS "
            "seed (valid through 2031). Install it to keep the set current. (%s)",
            exc,
        )
    except Exception as exc:  # noqa: BLE001 — defensive, surface any pmc failure
        warnings.warn(
            "Failed to auto-source CME holidays from pandas_market_calendars; "
            "falling back to hardcoded seed (valid through 2031 only). "
            f"Error: {exc!r}",
            UserWarning,
            stacklevel=2,
        )
        logger.exception("pandas_market_calendars CME holiday load failed")

    # Fallback path. Also emit a staleness warning if the seed's max year is
    # already behind the current year + 1.
    max_seed_year = max(d.year for d in _CME_HOLIDAYS_SEED)
    current_year = datetime.now(timezone.utc).year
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

    A trading day is any weekday (Mon-Fri) that is not a FULL CME closure
    (New Year's Day, Good Friday, Christmas). Early-close holidays (MLK,
    Memorial Day, Thanksgiving, etc.) ARE trading days — Globex trades a
    shortened session with real fills and real daily bars (issue #886).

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


# Instrument-root → pandas_market_calendars calendar for early-close
# resolution (issue #911, PR #920). This is a STATIC PRODUCT taxonomy (which
# CME product a root belongs to), NOT a date list — so it does not go stale
# annually the way a hardcoded holiday seed would; the dates/times come from
# pmc. CRITICAL (money-path): the early-close time is PER PRODUCT — on the same
# calendar date CME equity index halts ~13:00 ET while metals/energy trade to
# ~13:45/14:30 ET (or a full session) and treasuries to ~13:00/13:15 ET. A
# single equity clamp applied to a gold/crude seat would set the completeness
# threshold EARLIER than that product's real halt and SILENTLY SWALLOW a
# genuine feed-drop 'Bar Export Short'. A root ABSENT here resolves to no clamp
# at all — the safe direction (a tolerated false alarm, never a suppressed real
# short). All calendar→time pairs verified live against the CME early-close
# schedule (2025-05-26 / 2025-07-03 / 2025-11-28).
_EARLY_CLOSE_CALENDAR: dict[str, str] = {
    # Equity index — halt 13:00 ET on early-close days.
    "ES": "CME_Equity", "MES": "CME_Equity",
    "NQ": "CME_Equity", "MNQ": "CME_Equity",
    "RTY": "CME_Equity", "M2K": "CME_Equity",
    "YM": "CME_Equity", "MYM": "CME_Equity",
    # Metals — halt 14:30 (e.g. Memorial Day) / 13:45 (Black Friday); some
    # equity-holiday dates are a FULL session for metals (e.g. 2025-07-03).
    "GC": "CMEGlobex_Gold", "MGC": "CMEGlobex_Gold",
    "SI": "CMEGlobex_Silver", "SIL": "CMEGlobex_Silver",
    # Energy — same shape as metals.
    "CL": "CMEGlobex_Crude", "MCL": "CMEGlobex_Crude",
    "NG": "CMEGlobex_NatGas", "QG": "CMEGlobex_NatGas",
    # CBOT grains and oilseeds share the CME agriculture holiday close
    # schedule. CMEGlobex_Grains exposes the regular 13:20 CT close but omits
    # the shortened 12:00 CT holiday closes; CBOT_Agriculture provides those
    # date-specific early closes while retaining the 13:20 CT regular close.
    "ZC": "CBOT_Agriculture", "ZS": "CBOT_Agriculture",
    "ZW": "CBOT_Agriculture", "ZO": "CBOT_Agriculture",
    "ZM": "CBOT_Agriculture", "ZL": "CBOT_Agriculture",
    # Treasuries — halt 13:00 ET / 13:15 (Black Friday).
    "UB": "CME_Bond", "ZB": "CME_Bond", "ZN": "CME_Bond",
    "ZF": "CME_Bond", "ZT": "CME_Bond",
}

# Determined-result cache keyed by (date, calendar). Unlike lru_cache this does
# NOT memoize the exception path, so a transient pmc hiccup at one export tick
# does not stick a "no clamp" verdict for the rest of a long-running process
# (PR #920 review). Keyed by calendar (not root) so roots sharing a calendar
# share one entry.
_early_close_cache: dict = {}


@lru_cache(maxsize=128)
def _bulk_early_closes(
    start: date, end: date, calendar_name: str
) -> tuple[tuple[date, datetime], ...]:
    """Resolve a calendar's early closes with one schedule construction."""
    import pandas_market_calendars as mcal  # type: ignore[import-untyped]

    cal = mcal.get_calendar(calendar_name)
    sched = cal.schedule(start.isoformat(), end.isoformat())
    early = cal.early_closes(sched)
    return tuple(
        (pd_ts.date(), pd_ts.to_pydatetime())
        for pd_ts in early["market_close"]
    )


def get_early_closes(
    start: date, end: date, instrument_root: Optional[str] = None
) -> dict[date, datetime]:
    """Return product-specific early closes for a date range in one lookup.

    As with :func:`get_early_close`, calendar/provider failure returns an empty
    mapping so callers retain the conservative normal-session boundary.
    """
    cal_name = _EARLY_CLOSE_CALENDAR.get((instrument_root or "").upper())
    if cal_name is None or start > end:
        return {}
    try:
        return dict(_bulk_early_closes(start, end, cal_name))
    except Exception:  # noqa: BLE001 — calendar failure must not break callers
        logger.debug(
            "get_early_closes: could not source %s..%s for %s; no clamp applied",
            start,
            end,
            cal_name,
            exc_info=True,
        )
        return {}


def get_early_close(
    d: date, instrument_root: Optional[str] = None, *, fail_closed: bool = False,
) -> Optional[datetime]:
    """Return the CME early-close time (UTC, tz-aware) for ``d`` and product.

    On ~11 sessions/year (MLK, Presidents Day, Memorial Day, Juneteenth, the
    day before and of Independence Day, Labor Day, Thanksgiving, Black Friday,
    Christmas Eve) CME Globex halts hours short of the RTH 16:00 ET close.
    Daily-bar completeness checks must clamp their expected session end to this
    time on those days, or they false-alarm a "Bar Export Short" against a
    market that closed early (issue #911).

    The halt time is PER PRODUCT (equity index ~13:00 ET, metals/energy
    ~13:45/14:30 ET, treasuries ~13:00/13:15 ET), so the caller MUST pass the
    instrument root and this resolves the product-specific calendar. Passing a
    single calendar for all products would clamp non-equity seats EARLIER than
    their real halt and silently swallow genuine feed-drop shorts (PR #920).

    Args:
        d: The date to check.
        instrument_root: The instrument root (e.g. ``"NQ"``, ``"GC"``,
            ``"MCL"``). Case-insensitive. Roots not in
            ``_EARLY_CLOSE_CALENDAR`` (or ``None``) resolve to ``None`` — no
            clamp, the safe direction.
        fail_closed: Raise if a mapped product's schedule is unavailable or
            empty, so a closeposition guard never assumes regular hours.

    Returns:
        The early-close instant as a tz-aware UTC ``datetime`` if ``d`` is an
        early-close day for that product; otherwise ``None`` (normal full
        session, full closure, weekend, or unmapped/unknown product. When
        ``fail_closed`` is false, schedule errors also return ``None`` and are
        not cached; strict callers instead raise.

    Source: ``pandas_market_calendars`` product calendars. NOTE: ``us_futures``
    (the full-closure source used by ``is_trading_day``) does NOT model early
    closes — its ``early_closes()`` is empty — so it cannot be reused here
    (issue #911). ``is_trading_day`` filters full closures (New Year's, Good
    Friday, Christmas) upstream, so those never reach this clamp.
    """
    cal_name = _EARLY_CLOSE_CALENDAR.get((instrument_root or "").upper())
    if cal_name is None:
        return None  # unmapped/unknown product → never clamp (safe)

    key = (d, cal_name)
    if key in _early_close_cache:
        return _early_close_cache[key]

    try:
        import pandas_market_calendars as mcal  # type: ignore[import-untyped]

        cal = mcal.get_calendar(cal_name)
        iso = d.isoformat()
        sched = cal.schedule(iso, iso)
        if sched.empty:
            if fail_closed:
                # is_trading_day already rejects the canonical full CME
                # closures. For a mapped root, an otherwise-trading date with
                # no product schedule is an unknown halt, not proof of a normal
                # 17:00 close.
                raise RuntimeError(f"empty mapped product schedule for {d} / {cal_name}")
            # A non-strict caller may interpret this as a full closure, but a
            # later exit guard must still re-read and reject the unknown
            # product schedule. Do not cache this None as a normal session.
            return None
        else:
            early = cal.early_closes(sched)
            if early.empty:
                result = None  # normal full-length session
            else:
                # tz-aware pandas Timestamp (UTC) → plain tz-aware datetime.
                result = early.iloc[0]["market_close"].to_pydatetime()
    except Exception as exc:  # noqa: BLE001 — caller chooses its failure policy
        logger.debug(
            "get_early_close: could not source early close for %s (%s); "
            "no clamp applied", d, cal_name, exc_info=True,
        )
        if fail_closed:
            raise RuntimeError(
                f"early-close schedule unavailable for {d} / {cal_name}"
            ) from exc
        return None  # NOT cached — retry on the next tick

    # Bound the cache (PR #920 review): a long-running executor would otherwise
    # accrue ~one entry per (date, calendar) forever. A flat clear on overflow
    # is fine — values are deterministic and repopulate on demand.
    if len(_early_close_cache) > 4096:
        _early_close_cache.clear()
    _early_close_cache[key] = result
    return result


# Regular (non-holiday) day-session close per product, in ET wall clock. Some
# CME products close the day session EARLIER than the 16:00 ET equity close the
# executor otherwise assumes from the strategy session (default RTH). A grain
# whose day session ends 13:20 CT = 14:20 ET therefore looks permanently
# "101 minutes short" against a 16:00 ET expectation and false-alarms Bar
# Export Short every session (issue #1845: ZS fired 7,760x in 2 days).
# CBOT grains: day session 08:30-13:20 CT (Mon-Fri), DST-stable vs ET.
CBOT_GRAIN_ROOTS = frozenset({"ZC", "ZS", "ZW", "ZO", "ZM", "ZL"})

_REGULAR_CLOSE_ET: dict[str, time] = {
    "ZC": time(14, 20),  # Corn
    "ZS": time(14, 20),  # Soybeans
    "ZW": time(14, 20),  # Wheat
    "ZO": time(14, 20),  # Oats
    "ZM": time(14, 20),  # Soybean Meal
    "ZL": time(14, 20),  # Soybean Oil
}


def get_regular_close(
    d: date, instrument_root: Optional[str] = None
) -> Optional[datetime]:
    """Return the regular day-session close (tz-aware UTC) for ``d``/product.

    Companion to :func:`get_early_close` for the opposite mis-fit: products
    whose NORMAL day session ends before the strategy-derived session end the
    export otherwise expects. Bars can never exist after the market's close,
    so a completeness threshold past it false-alarms on complete data every
    session (issue #1845).

    Same doctrine as the early-close clamp (#911): a root ABSENT from
    ``_REGULAR_CLOSE_ET`` resolves to ``None`` — no clamp, the safe direction
    (a tolerated false alarm, never a suppressed real short). Callers clamp
    their expected session end to ``min(session_end, regular_close)``.

    Args:
        d: The session-ending trading date.
        instrument_root: The instrument root (e.g. ``"ZS"``). Case-insensitive.

    Returns:
        The day-session close instant as a tz-aware UTC ``datetime``, or
        ``None`` when the product is unmapped (never clamp).

    Note: the ET wall clock is DST-stable against CT (both US zones shift
    together), but the UTC instant is not — the date localizes the close in
    America/New_York before converting, so threshold math in UTC stays exact
    across DST transitions.
    """
    close_et = _REGULAR_CLOSE_ET.get((instrument_root or "").upper())
    if close_et is None:
        return None  # unmapped/unknown product → never clamp (safe)
    eastern = ZoneInfo("America/New_York")
    return (
        datetime.combine(d, close_et, tzinfo=eastern)
        .astimezone(timezone.utc)
    )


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
