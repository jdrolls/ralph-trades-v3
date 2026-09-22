"""Regression tests for _get_front_month_mmyy() in src/crosstrade/trading.py.

The function resolves the NinjaTrader "MM-YY" suffix for the front-month
contract of a given base symbol. Miscategorization (e.g., issue #324: PL
treated as monthly when it actually trades Jan/Apr/Jul/Oct quarterly) causes
NinjaTrader to reject the order with "Instrument not found", leading to
silent live-execution failures.
"""

from datetime import date, datetime, timedelta

import pytest

from src.crosstrade.trading import _get_front_month_mmyy, _instrument_for_nt, _third_friday


# ---------------------------------------------------------------------------
# Cycle membership: representative cases per category
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, ref, expected",
    [
        # _QUARTERLY (3/6/9/12). Equity indices roll Tuesday of expiry week.
        ("ES",  datetime(2026, 5, 19), "06-26"),
        ("NQ",  datetime(2026, 5, 19), "06-26"),
        ("ES",  datetime(2026, 6, 15), "06-26"),  # #1454: roll is Jun 16
        # _BIMONTHLY = Gold {2,4,6,8,12}; first notice day is before delivery.
        ("GC",  datetime(2026, 5, 19), "06-26"),
        # _SILVER {3,5,7,9,12}; rolls before delivery month.
        ("SI",  datetime(2026, 5, 19), "07-26"),  # May expired before delivery month
        ("SI",  datetime(2026, 7, 7),  "09-26"),  # July expired before delivery month
        # _COPPER {3,5,7,9,12} — same metals cycle as silver (issue #411)
        ("HG",  datetime(2026, 5, 19), "07-26"),  # May delivery has begun
        ("HG",  datetime(2026, 5, 10), "07-26"),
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
# Issue #1449 — physically-delivered gold and copper roll before delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, ref, expected",
    [
        ("GC", datetime(2026, 6, 5), "08-26"),
        ("GC", datetime(2026, 7, 10), "08-26"),
        # October gold is listed by CME but not carried by our NT/data setup
        # (issue #1451), so Aug rolls straight to Dec — which is also where the
        # liquidity goes.
        ("GC", datetime(2026, 7, 29), "12-26"),
        ("GC", datetime(2026, 8, 5), "12-26"),
        ("GC", datetime(2026, 8, 20), "12-26"),
        ("GC", datetime(2026, 10, 5), "12-26"),
        ("GC", datetime(2026, 12, 5), "02-27"),
        ("MGC", datetime(2026, 8, 5), "12-26"),
        ("HG", datetime(2026, 9, 5), "12-26"),
        ("HG", datetime(2026, 8, 5), "09-26"),
        ("MHG", datetime(2026, 9, 5), "12-26"),
    ],
)
def test_physically_delivered_gold_and_copper_roll_before_delivery(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


# ---------------------------------------------------------------------------
# Issue #1453 — physically-delivered Treasuries roll before First Position Day
# ---------------------------------------------------------------------------


_TREASURY_SYMBOLS = ("ZN", "ZB", "ZF", "ZT", "UB")


@pytest.mark.parametrize("base", _TREASURY_SYMBOLS)
@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 8, 5), "09-26"),   # Before the September roll: no-op.
        (datetime(2026, 8, 26), "12-26"),  # September delivery notice period.
        (datetime(2026, 9, 5), "12-26"),
        (datetime(2026, 12, 5), "03-27"),  # December -> next-March year wrap.
    ],
)
def test_issue_1453_treasuries_roll_before_delivery_month(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


@pytest.mark.parametrize("base", ("ES", "NQ", "YM", "RTY"))
@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 8, 5), "09-26"),
        (datetime(2026, 8, 26), "09-26"),
        (datetime(2026, 9, 5), "09-26"),
        (datetime(2026, 9, 20), "12-26"),
        (datetime(2026, 12, 5), "12-26"),
    ],
)
def test_issue_1453_preserves_equity_index_futures(base, ref, expected):
    """Expected values captured from the resolver before the Treasury change."""
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


_PHYSICALLY_DELIVERED_SYMBOLS = (
    "GC", "MGC", "SI", "SIL", "HG", "MHG", "PL", "CL", "MCL", "NG", "ZS",
    "ZN", "ZB", "ZF", "ZT", "UB",
)


@pytest.mark.parametrize("base", _PHYSICALLY_DELIVERED_SYMBOLS)
def test_issue_1449_physical_delivery_never_resolves_current_delivery_month(base):
    """First notice day precedes delivery, so a delivery-month contract is unsafe."""
    ref = datetime(2026, 1, 1)
    end = datetime(2027, 1, 1)
    while ref < end:
        resolved = _get_front_month_mmyy(base, ref_date=ref)
        delivery_month, delivery_year = map(int, resolved.split("-"))
        assert (2000 + delivery_year, delivery_month) > (ref.year, ref.month), (
            f"{base} on {ref:%Y-%m-%d} -> {resolved} has already entered delivery"
        )
        ref += timedelta(days=1)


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
        # Jan/Feb are not listed, and first notice day is before March delivery.
        (datetime(2026, 1, 5),   "03-26"),
        (datetime(2026, 1, 31),  "03-26"),
        # March delivery has begun, so April must resolve to the listed May contract.
        (datetime(2026, 3, 14),  "05-26"),
        (datetime(2026, 3, 15),  "05-26"),
        # April is not a listed month — May remains front until its notice period.
        (datetime(2026, 4, 10),  "05-26"),
        # May delivery has begun, so the listed July contract is front.
        (datetime(2026, 5, 14),  "07-26"),
        (datetime(2026, 5, 15),  "07-26"),
        (datetime(2026, 6, 30),  "09-26"),  # July notice period has begun
        # August is not listed — September remains front until its notice period.
        (datetime(2026, 8, 1),   "09-26"),
        # September delivery has begun, so December is front.
        (datetime(2026, 9, 14),  "12-26"),
        (datetime(2026, 9, 15),  "12-26"),
        (datetime(2026, 11, 1),  "12-26"),  # October/November are not listed
        # December delivery has begun, so the resolver wraps to March.
        (datetime(2026, 12, 14), "03-27"),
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
# Regression guard — settlement conventions unchanged by issue #1449.
# Expected resolutions were captured from the pre-fix resolver.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, ref, expected",
    [
        ("SI", datetime(2026, 1, 5), "03-26"),
        ("SI", datetime(2026, 6, 15), "07-26"),
        ("SI", datetime(2026, 9, 5), "12-26"),
        ("SI", datetime(2026, 12, 5), "03-27"),
        ("PL", datetime(2026, 1, 5), "04-26"),
        ("PL", datetime(2026, 6, 15), "07-26"),
        ("PL", datetime(2026, 9, 5), "10-26"),
        ("PL", datetime(2026, 12, 5), "01-27"),
        ("ES", datetime(2026, 1, 5), "03-26"),
        ("ES", datetime(2026, 6, 15), "06-26"),
        ("ES", datetime(2026, 9, 5), "09-26"),
        ("ES", datetime(2026, 12, 5), "12-26"),
        ("NQ", datetime(2026, 1, 5), "03-26"),
        ("NQ", datetime(2026, 6, 15), "06-26"),
        ("NQ", datetime(2026, 9, 5), "09-26"),
        ("NQ", datetime(2026, 12, 5), "12-26"),
        ("MCL", datetime(2026, 1, 5), "02-26"),
        ("MCL", datetime(2026, 6, 15), "07-26"),
        ("MCL", datetime(2026, 9, 5), "10-26"),
        ("MCL", datetime(2026, 12, 5), "01-27"),
    ],
)
def test_issue_1449_preserves_other_instruments(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


# ---------------------------------------------------------------------------
# Issue #1454 — equity-index futures roll Tuesday of third-Friday expiry week
# ---------------------------------------------------------------------------

_INDEX_THIRD_FRIDAY_SYMBOLS = ("ES", "NQ", "YM", "RTY", "MES", "MNQ", "MYM", "M2K")


@pytest.mark.parametrize("base", _INDEX_THIRD_FRIDAY_SYMBOLS)
@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 6, 15), "06-26"),
        (datetime(2026, 6, 16), "09-26"),
    ],
)
def test_issue_1454_measured_june_2026_roll(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected


@pytest.mark.parametrize(
    "roll_day, front_month, deferred_month",
    [
        (datetime(2026, 3, 17), "03-26", "06-26"),
        (datetime(2026, 9, 15), "09-26", "12-26"),
        (datetime(2026, 12, 15), "12-26", "03-27"),
        (datetime(2027, 6, 15), "06-27", "09-27"),
    ],
)
@pytest.mark.parametrize("base", _INDEX_THIRD_FRIDAY_SYMBOLS)
def test_issue_1454_roll_day_boundary(base, roll_day, front_month, deferred_month):
    assert _get_front_month_mmyy(base, ref_date=roll_day - timedelta(days=1)) == front_month
    assert _get_front_month_mmyy(base, ref_date=roll_day) == deferred_month


@pytest.mark.parametrize(
    "year, month, expected",
    [
        (2026, 3, datetime(2026, 3, 20).date()),
        (2026, 6, datetime(2026, 6, 19).date()),
        (2028, 9, datetime(2028, 9, 15).date()),
        (2028, 12, datetime(2028, 12, 15).date()),
        (2029, 6, datetime(2029, 6, 15).date()),
        (2030, 3, datetime(2030, 3, 15).date()),
    ],
)
def test_issue_1454_third_friday_known_months(year, month, expected):
    assert _third_friday(year, month) == expected


@pytest.mark.parametrize("base", _INDEX_THIRD_FRIDAY_SYMBOLS + ("NKD",))
def test_issue_1454_index_contract_never_within_three_days_of_expiry(base):
    ref = datetime(2026, 1, 1)
    end = datetime(2032, 1, 1)
    while ref < end:
        delivery_month, delivery_year = map(int, _get_front_month_mmyy(base, ref_date=ref).split("-"))
        delivery_year += 2000
        if (delivery_year, delivery_month) == (ref.year, ref.month):
            assert ref.date() < _third_friday(delivery_year, delivery_month) - timedelta(days=3), (
                f"{base} on {ref:%Y-%m-%d} retained {delivery_month:02d}-{delivery_year % 100:02d} "
                "within three days of expiry"
            )
        ref += timedelta(days=1)


@pytest.mark.parametrize("base", _INDEX_THIRD_FRIDAY_SYMBOLS + ("NKD", "6E", "GC", "MCL"))
@pytest.mark.parametrize("day", (15, 16))
def test_issue_1454_accepts_plain_date_ref(base, day):
    """A plain ``date`` has always worked here and must keep working.

    ``_instrument_for_nt`` sits on the flatten path, where an AttributeError
    escaping the resolver would be far worse than a broker rejection.
    """
    as_date = date(2026, 6, day)
    as_datetime = datetime(2026, 6, day)
    assert _get_front_month_mmyy(base, ref_date=as_date) == _get_front_month_mmyy(
        base, ref_date=as_datetime
    )


def _old_quarterly_front_month_mmyy(ref: datetime) -> str:
    """Pre-#1454 rule for non-index quarterly futures."""
    for vm in (3, 6, 9, 12):
        expired = ref.month > vm or (ref.month == vm and ref.day > 14)
        if not expired:
            return f"{vm:02d}-{ref.year % 100:02d}"
    return f"03-{(ref.year + 1) % 100:02d}"


@pytest.mark.parametrize("base", ("6E", "6B", "SR3", "PA"))
def test_issue_1454_non_index_quarterly_symbols_keep_old_rule(base):
    ref = datetime(2026, 1, 1)
    end = datetime(2027, 1, 1)
    while ref < end:
        assert _get_front_month_mmyy(base, ref_date=ref) == _old_quarterly_front_month_mmyy(ref)
        ref += timedelta(days=1)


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


# ---------------------------------------------------------------------------
# Issue #1451 — gold must never resolve to an October contract
# ---------------------------------------------------------------------------

_GOLD_TRADEABLE_MONTHS = {2, 4, 6, 8, 12}


@pytest.mark.parametrize("base", ["GC", "MGC"])
def test_issue_1451_gold_never_resolves_to_october(base):
    """NT rejected 'GC 10-26'/'MGC 10-26' as not found on 2026-08-05.

    October is the thinnest of the six CME-listed gold months and our data
    setup does not carry it, so a resolver that selects it takes gold offline
    with 'Instrument not found' on every order.
    """
    ref = datetime(2026, 1, 1)
    end = datetime(2028, 1, 1)
    while ref < end:
        month = int(_get_front_month_mmyy(base, ref_date=ref).split("-")[0])
        assert month in _GOLD_TRADEABLE_MONTHS, (
            f"{base} on {ref:%Y-%m-%d} resolved to month {month}"
        )
        ref += timedelta(days=1)


# ---------------------------------------------------------------------------
# Soybeans — CBOT ZS lists Jan/Mar/May/Jul/Aug/Sep/Nov. Falling through to
# the all-month resolver generated the nonexistent ZS 10-26 contract.
# ---------------------------------------------------------------------------

_ZS_LISTED_MONTHS = {1, 3, 5, 7, 8, 9, 11}


@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 1, 5), "03-26"),
        (datetime(2026, 6, 25), "07-26"),
        (datetime(2026, 6, 26), "08-26"),
        (datetime(2026, 8, 25), "09-26"),
        (datetime(2026, 8, 26), "11-26"),
        (datetime(2026, 10, 25), "11-26"),
        (datetime(2026, 10, 26), "01-27"),
    ],
)
def test_zs_listed_months_roll_before_delivery(ref, expected):
    assert _get_front_month_mmyy("ZS", ref_date=ref) == expected


def test_zs_never_resolves_to_unlisted_month():
    ref = datetime(2026, 1, 1)
    end = datetime(2028, 1, 1)
    while ref < end:
        resolved = _get_front_month_mmyy("ZS", ref_date=ref)
        month = int(resolved.split("-")[0])
        assert month in _ZS_LISTED_MONTHS, (
            f"ZS on {ref:%Y-%m-%d} resolved to unlisted month {month}"
        )
        ref += timedelta(days=1)


def test_zs_wrapper_emits_exact_nt_contract():
    assert _instrument_for_nt("ZS.v.0", ref_date=datetime(2026, 8, 26)) == "ZS 11-26"


@pytest.mark.parametrize("base", ("CL", "MCL", "QM"))
@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 9, 18), "10-26"),
        (datetime(2026, 9, 19), "11-26"),
        # October QM terminated September 21; never route to it on the 22nd.
        (datetime(2026, 9, 22), "11-26"),
        (datetime(2026, 11, 18), "12-26"),
        (datetime(2026, 11, 19), "01-27"),
    ],
)
def test_crude_oil_family_early_roll(base, ref, expected):
    assert _get_front_month_mmyy(base, ref_date=ref) == expected
    assert _instrument_for_nt(f"{base}.v.0", ref_date=ref) == f"{base} {expected}"


def test_qm_early_roll_does_not_change_natural_gas():
    assert _instrument_for_nt("NG.v.0", datetime(2026, 9, 22)) == "NG 10-26"
