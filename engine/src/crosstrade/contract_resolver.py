"""Dependency-free NinjaTrader contract resolution shared by live and gates.

This module is the single forward-looking contract authority.  It deliberately
has no HTTP, database, or settings imports so read-only operational gates can
use the exact live-execution decision in minimal environments.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional


# Futures expiry cycles per instrument family.  Keep this module free of HTTP,
# database, and settings imports so operational gates can use the exact live
# resolver in minimal CI/install environments.
_QUARTERLY = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD", "SR3", "PA", "HE", "LE", "GF", "6A", "6B", "6C", "6E", "6J", "6S", "6N", "6M", "M6A", "M6B", "M6E"}
_INDEX_THIRD_FRIDAY = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD"}
_BIMONTHLY = {"GC", "MGC"}
_SILVER = {"SI", "SIL"}
_COPPER = {"HG", "MHG"}
_SOYBEANS = {"ZS"}
_PLATINUM_CYCLE = {"PL"}
_TREASURY_CYCLE = {"ZN", "ZB", "ZF", "ZT", "UB"}
_QUARTERLY_MONTHS = {3, 6, 9, 12}
_BIMONTHLY_MONTHS = {2, 4, 6, 8, 12}
_SILVER_MONTHS = {3, 5, 7, 9, 12}
_COPPER_MONTHS = {3, 5, 7, 9, 12}
_SOYBEAN_MONTHS = (1, 3, 5, 7, 8, 9, 11)
_PLATINUM_MONTHS = {1, 4, 7, 10}
_TREASURY_MONTHS = {3, 6, 9, 12}
_MONTHLY_EARLY_ROLL_DAYS = {"CL": 7, "MCL": 7}


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday of *month*."""
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def _get_front_month_mmyy(base_symbol: str, ref_date: Optional[datetime] = None) -> str:
    """Get NinjaTrader-style ``MM-YY`` for the front-month contract.

    Physical-delivery products roll before delivery month, equity indices roll
    on Tuesday of expiry week, and other quarterlies keep the historical
    after-the-14th rule.
    """
    if ref_date is None:
        ref_date = datetime.now(timezone.utc)
    ref_day = ref_date.date() if isinstance(ref_date, datetime) else ref_date
    month = ref_date.month
    day = ref_date.day
    year = ref_date.year % 100

    if base_symbol in _QUARTERLY:
        valid_months = sorted(_QUARTERLY_MONTHS)
    elif base_symbol in _BIMONTHLY:
        valid_months = sorted(_BIMONTHLY_MONTHS)
    elif base_symbol in _SILVER:
        valid_months = sorted(_SILVER_MONTHS)
    elif base_symbol in _COPPER:
        valid_months = sorted(_COPPER_MONTHS)
    elif base_symbol in _SOYBEANS:
        valid_months = _SOYBEAN_MONTHS
    elif base_symbol in _PLATINUM_CYCLE:
        valid_months = sorted(_PLATINUM_MONTHS)
    elif base_symbol in _TREASURY_CYCLE:
        valid_months = sorted(_TREASURY_MONTHS)
    else:
        valid_months = list(range(1, 13))

    is_monthly = base_symbol not in _QUARTERLY
    roll_day = 25 - _MONTHLY_EARLY_ROLL_DAYS.get(base_symbol, 0)
    for vm in valid_months:
        if is_monthly:
            if vm == 1:
                expired = month >= 1
            else:
                exp_month = vm - 1
                expired = month > exp_month or (month == exp_month and day > roll_day)
        elif base_symbol in _INDEX_THIRD_FRIDAY:
            expired = ref_day >= _third_friday(ref_date.year, vm) - timedelta(days=3)
        else:
            expired = month > vm or (month == vm and day > 14)
        if not expired:
            return f"{vm:02d}-{year:02d}"
    return f"{valid_months[0]:02d}-{(year + 1) % 100:02d}"


def _instrument_for_nt(instrument_id: str, ref_date: Optional[datetime] = None) -> str:
    """Resolve Ralph ``ROOT.v.0`` to the exact NinjaTrader contract string.

    Deliberately do not validate here: this helper is also used by the emergency
    flatten path, where malformed input must reach the broker rejection handling
    rather than raise before a flatten attempt.
    """
    base = instrument_id.removesuffix(".v.0")
    return f"{base} {_get_front_month_mmyy(base, ref_date=ref_date)}"
