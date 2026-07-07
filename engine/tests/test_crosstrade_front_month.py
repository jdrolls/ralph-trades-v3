"""Regression tests for _get_front_month_mmyy() in src/crosstrade/trading.py.

The function resolves the NinjaTrader "MM-YY" suffix for the front-month
contract of a given base symbol. Miscategorization (e.g., issue #324: PL
treated as monthly when it actually trades Jan/Apr/Jul/Oct quarterly) causes
NinjaTrader to reject the order with "Instrument not found", leading to
silent live-execution failures.
"""

from datetime import datetime, timedelta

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
        # _SILVER {3,5,7,9,12}; rolls before delivery month.
        ("SI",  datetime(2026, 5, 19), "07-26"),  # May expired before delivery month
        ("SI",  datetime(2026, 7, 7),  "09-26"),  # July expired before delivery month
        # _COPPER {3,5,7,9,12} — same metals cycle as silver (issue #411)
        ("HG",  datetime(2026, 5, 19), "07-26"),  # May expired May 14
        ("HG",  datetime(2026, 5, 10), "05-26"),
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
# Issue #411 — SI / PL / HG must resolve to *listed* contract months on every
# reference date. The bug: HG (copper) fell through to the monthly path, which
# treats all 12 months as valid and can return a month the metal does not list
# (e.g. an HG "Feb"/"Jun"/"Aug" contract that does not exist), producing silent
# CrossTrade/NinjaTrader rejections on a real-money account.
#
# Listed-month grids:
#   SI / HG : Mar, May, Jul, Sep, Dec   (H K N U Z)
#   PL      : Jan, Apr, Jul, Oct        (F J N V)
# ---------------------------------------------------------------------------

_SI_HG_LISTED_MONTHS = {3, 5, 7, 9, 12}
_PL_LISTED_MONTHS = {1, 4, 7, 10}


@pytest.mark.parametrize(
    "ref, expected",
    [
        # SI lists Mar/May/Jul/Sep/Dec but rolls before delivery month.
        (datetime(2026, 1, 5),   "03-26"),
        (datetime(2026, 1, 31),  "03-26"),
        (datetime(2026, 2, 25),  "03-26"),
        (datetime(2026, 2, 26),  "05-26"),
        (datetime(2026, 3, 14),  "05-26"),
        (datetime(2026, 4, 25),  "05-26"),
        (datetime(2026, 4, 26),  "07-26"),
        (datetime(2026, 5, 14),  "07-26"),
        (datetime(2026, 6, 25),  "07-26"),
        (datetime(2026, 6, 26),  "09-26"),
        (datetime(2026, 7, 7),   "09-26"),
        (datetime(2026, 8, 25),  "09-26"),
        (datetime(2026, 8, 26),  "12-26"),
        (datetime(2026, 9, 14),  "12-26"),
        (datetime(2026, 11, 25), "12-26"),
        (datetime(2026, 11, 26), "03-27"),
        (datetime(2026, 12, 14), "03-27"),
    ],
)
def test_si_listed_months_roll_before_delivery_month(ref, expected):
    assert _get_front_month_mmyy("SI", ref_date=ref) == expected


@pytest.mark.parametrize(
    "ref, expected",
    [
        # Early January: Jan/Feb are not listed → front is March (quarterly-style
        # roll, March front until ~Mar 14). Naive monthly fallback would have
        # returned "02-26" (a non-existent Feb metals contract) — the #411 bug.
        (datetime(2026, 1, 5),   "03-26"),
        (datetime(2026, 1, 31),  "03-26"),
        # March front until Mar 14, then rolls to May (April/June not listed).
        (datetime(2026, 3, 14),  "03-26"),
        (datetime(2026, 3, 15),  "05-26"),
        # April is not a listed month — must show May, never "04-26"/"06-26".
        (datetime(2026, 4, 10),  "05-26"),
        # May front until May 14, then July (June not listed).
        (datetime(2026, 5, 14),  "05-26"),
        (datetime(2026, 5, 15),  "07-26"),
        (datetime(2026, 6, 30),  "07-26"),  # June not listed → still July
        # August not listed → September.
        (datetime(2026, 8, 1),   "09-26"),
        # September front until Sep 14, then December (Oct/Nov not listed).
        (datetime(2026, 9, 14),  "09-26"),
        (datetime(2026, 9, 15),  "12-26"),
        (datetime(2026, 11, 1),  "12-26"),  # Oct/Nov not listed → still December
        # December front until Dec 14, then wrap to next year's March.
        (datetime(2026, 12, 14), "12-26"),
        (datetime(2026, 12, 15), "03-27"),
    ],
)
def test_hg_listed_months_only(ref, expected):
    assert _get_front_month_mmyy("HG", ref_date=ref) == expected


@pytest.mark.parametrize(
    "base, listed",
    [("SI", _SI_HG_LISTED_MONTHS), ("HG", _SI_HG_LISTED_MONTHS), ("PL", _PL_LISTED_MONTHS)],
)
def test_metals_never_resolve_to_unlisted_month(base, listed):
    """Across every day of the year, the resolved front month must be listed."""
    d = datetime(2026, 1, 1)
    end = datetime(2027, 1, 1)
    while d < end:
        out = _get_front_month_mmyy(base, ref_date=d)
        mm = int(out.split("-")[0])
        assert mm in listed, f"{base} on {d:%Y-%m-%d} -> {out} (month {mm} not listed)"
        d = d + timedelta(days=1)


# ---------------------------------------------------------------------------
# Regression guard — every active instrument from prod live_strategies
# as of 2026-05-19 must resolve cleanly (return a 5-char "MM-YY" string).
# ---------------------------------------------------------------------------


_ACTIVE_INSTRUMENTS_20260519 = [
    "ES", "NQ", "MES", "M2K", "RTY", "YM", "GC", "MCL", "PL", "SI", "HG", "ZF", "6B",
]


@pytest.mark.parametrize("base", _ACTIVE_INSTRUMENTS_20260519)
def test_active_instruments_resolve_to_valid_mmyy(base):
    out = _get_front_month_mmyy(base, ref_date=datetime(2026, 5, 19))
    assert len(out) == 5 and out[2] == "-", f"{base}: {out!r}"
    mm, yy = out.split("-")
    assert 1 <= int(mm) <= 12
    assert 0 <= int(yy) <= 99
