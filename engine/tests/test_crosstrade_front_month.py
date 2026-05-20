"""Regression tests for _get_front_month_mmyy() in src/crosstrade/trading.py.

The function resolves the NinjaTrader "MM-YY" suffix for the front-month
contract of a given base symbol. Miscategorization (e.g., issue #324: PL
treated as monthly when it actually trades Jan/Apr/Jul/Oct quarterly) causes
NinjaTrader to reject the order with "Instrument not found", leading to
silent live-execution failures.
"""

from datetime import datetime

import pytest

from src.crosstrade.trading import _get_front_month_mmyy


# ---------------------------------------------------------------------------
# Cycle membership: representative cases per category
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, ref, expected",
    [
        # _QUARTERLY (3/6/9/12). Roll after 14th of delivery month.
        ("ES",  datetime(2026, 5, 19), "06-26"),
        ("NQ",  datetime(2026, 5, 19), "06-26"),
        ("ES",  datetime(2026, 6, 15), "09-26"),  # June expired Jun 14
        # _BIMONTHLY = Gold {2,4,6,8,10,12}
        ("GC",  datetime(2026, 5, 19), "06-26"),
        ("GC",  datetime(2026, 6, 15), "08-26"),
        # _SILVER {3,5,7,9,12}
        ("SI",  datetime(2026, 5, 19), "07-26"),  # May expired May 14
        ("SI",  datetime(2026, 5, 10), "05-26"),
        # Monthly fallback: every month valid, expire ~25th of prior month
        ("MCL", datetime(2026, 5, 19), "07-26"),  # CL/MCL has _MONTHLY_EARLY_ROLL_DAYS=7 → rolls May 18 (25-7=18)
        ("NG",  datetime(2026, 5, 19), "06-26"),  # NG: no early-roll, May 19 < May 25
        # _PLATINUM_CYCLE (issue #324) — quarterly grid {1,4,7,10}, monthly-style roll
        ("PL",  datetime(2026, 5, 19), "07-26"),
    ],
)
def test_cycle_membership_representative_cases(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


# ---------------------------------------------------------------------------
# Issue #324 — PL across the entire year
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref, expected",
    [
        # Early January: Jan PL expired ~Dec 25 of prior year, next is April
        (datetime(2026, 1, 5),   "04-26"),
        (datetime(2026, 1, 31),  "04-26"),
        # April contract is front until ~Mar 25
        (datetime(2026, 3, 24),  "04-26"),
        (datetime(2026, 3, 25),  "04-26"),  # roll boundary inclusive (>25 to expire)
        (datetime(2026, 3, 26),  "07-26"),  # day=26 triggers roll
        # July contract front until ~Jun 25
        (datetime(2026, 5, 19),  "07-26"),  # today
        (datetime(2026, 6, 25),  "07-26"),
        (datetime(2026, 6, 26),  "10-26"),
        # October contract front until ~Sep 25
        (datetime(2026, 8, 15),  "10-26"),
        (datetime(2026, 9, 25),  "10-26"),
        (datetime(2026, 9, 26),  "01-27"),  # all this year's expired → wrap
        # Late year: all expired, wrap to next year's Jan
        (datetime(2026, 11, 15), "01-27"),
        (datetime(2026, 12, 31), "01-27"),
    ],
)
def test_pl_across_year(ref, expected):
    assert _get_front_month_mmyy("PL", ref_date=ref) == expected


# ---------------------------------------------------------------------------
# Regression guard — every active instrument from prod live_strategies
# as of 2026-05-19 must resolve cleanly (return a 5-char "MM-YY" string).
# ---------------------------------------------------------------------------


_ACTIVE_INSTRUMENTS_20260519 = [
    "ES", "NQ", "MES", "M2K", "RTY", "YM", "GC", "MCL", "PL", "ZF", "6B",
]


@pytest.mark.parametrize("base", _ACTIVE_INSTRUMENTS_20260519)
def test_active_instruments_resolve_to_valid_mmyy(base):
    out = _get_front_month_mmyy(base, ref_date=datetime(2026, 5, 19))
    assert len(out) == 5 and out[2] == "-", f"{base}: {out!r}"
    mm, yy = out.split("-")
    assert 1 <= int(mm) <= 12
    assert 0 <= int(yy) <= 99
