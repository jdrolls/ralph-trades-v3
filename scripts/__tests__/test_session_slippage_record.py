#!/usr/bin/env python3
"""Unit tests for the pure core of session_slippage_record.py — Gate C (#635).

Covers ONLY the DB-free survivorship + per-ET-hour verdict logic so the suite runs
depless on Mac py3.9 (SQLAlchemy / engine DB are lazy-imported inside the DB helpers).

Run:  python3 scripts/__tests__/test_session_slippage_record.py
      (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import session_slippage_record as m  # noqa: E402
from session_slippage_check import Entry  # noqa: E402


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


# Floor inputs that make the floors PASS for low-tick slippage:
#   sl_ticks=10 >= 2*median(1)=2  AND  p95_risk = p95 * 0.1 * 1 <= 0.5*1000 = 500.
_PASS_FLOORS = dict(sl_ticks_val=10, tick_value=0.1, contract_size=1.0, daily_loss_limit=1000.0)


def test_et_hour_dst() -> None:
    # Summer (EDT, UTC-4): 13:00 UTC -> 09:00 ET.
    assert m.et_hour(_utc(2026, 6, 15, 13, 0)) == 9
    # Winter (EST, UTC-5): 13:00 UTC -> 08:00 ET (proves DST handled via ZoneInfo).
    assert m.et_hour(_utc(2026, 1, 15, 13, 0)) == 8


def test_survivorship_rate() -> None:
    assert m.survivorship_rate(0, 0, 0) is None
    assert m.survivorship_rate(8, 2, 0) == 0.2
    assert m.survivorship_rate(10, 0, 0) == 0.0
    # DISJOINT universe: instant-stops are a SUBSET of n_pairs, counted once as adverse.
    # (5,3,2): clean=max(0,5-2)=3, total=3+3+2=8, adverse=5 -> 5/8.
    assert m.survivorship_rate(5, 3, 2) == 0.625
    # Forge CRITICAL-1 example: 24 normal + 7 instant-stop all have entry fills -> n_pairs=31.
    # clean=24, total=24+0+7=31, adverse=7 -> 7/31 (NOT the buggy 7/38=0.184).
    assert abs(m.survivorship_rate(31, 0, 7) - 7 / 31) < 1e-9


def test_slips_by_hour_grouping() -> None:
    pairs = [
        (Entry("SimCT-X", "Long", 1.0, _utc(2026, 6, 15, 12, 30), "MNQ"), None, 1.0),  # 08 ET
        (Entry("SimCT-X", "Long", 1.0, _utc(2026, 6, 15, 13, 30), "MNQ"), None, 2.0),  # 09 ET
        (Entry("SimCT-X", "Long", 1.0, _utc(2026, 6, 15, 13, 45), "MNQ"), None, 3.0),  # 09 ET
    ]
    by_hour = m.slips_by_hour_from_pairs(pairs)
    assert by_hour == {8: [1.0], 9: [2.0, 3.0]}


def test_insufficient_data_below_min_total_not_persisted() -> None:
    # 29 clean pairs < 30 -> INSUFFICIENT_DATA, passing False, NOT a persisted verdict.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 29}, unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "INSUFFICIENT_DATA"
    assert rec.passing is False
    assert rec.n_total == 29
    assert rec.verdict not in ("PASS", "FAIL")  # producer persists only PASS/FAIL


def test_pass_when_clean_low_slip_low_survivorship() -> None:
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 20, 9: [1.0] * 15},  # 35 clean pairs
        unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "PASS"
    assert rec.passing is True
    assert rec.n_total == 35
    assert rec.survivorship_rate == 0.0
    assert rec.confidence == "medium"  # 30 <= n_total < 100
    assert all(hr.passed for hr in rec.per_hour)


def test_high_survivorship_fails_even_when_survivors_clean() -> None:
    # 25 clean (clean slips) + 10 unfilled -> survivorship 10/35=0.286 > 0.20 -> FAIL.
    # The surviving pairs look fine; the gate still fails. This is the silver-killer guard.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 25}, unfilled_by_hour={8: 10}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert rec.passing is False
    assert rec.n_total == 35
    assert round(rec.survivorship_rate, 3) == 0.286
    assert any("survivorship" in n for n in rec.notes)


def test_instant_stops_counted_toward_survivorship() -> None:
    # 25 entry-fill pairs (6 of which instant-stopped) + 5 unfilled. Disjoint universe:
    # clean=max(0,25-6)=19, n_total=19+5+6=30, adverse=11 -> 11/30=0.367 > 0.20 -> FAIL.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 25}, unfilled_by_hour={8: 5}, instant_stop_by_hour={8: 6},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert rec.n_unfilled == 5
    assert rec.n_instant_stop == 6
    assert rec.n_total == 30  # deduped: clean(19) + unfilled(5) + instant(6)


def test_dedup_prevents_false_pass_from_instant_stop_double_count() -> None:
    # Forge CRITICAL-1 regression: 31 entry-fill pairs, 7 of which instant-stopped.
    # Disjoint: clean=24, total=31, survivorship=7/31=0.226 > 0.20 -> FAIL. The buggy
    # additive denominator gave 7/38=0.184 -> a FALSE PASS on an unsafe window.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 31}, unfilled_by_hour={}, instant_stop_by_hour={8: 7},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert rec.passing is False
    assert abs(rec.survivorship_rate - 7 / 31) < 1e-9
    assert rec.n_total == 31  # clean(24) + instant(7)


def test_per_hour_survivorship_breach_fails_window_when_pooled_passes() -> None:
    # pr-test HIGH-1: pooled survivorship is fine but ONE ET hour breaches the cap.
    # hour 8: 50 clean, no adverse. hour 9: 4 clean + 4 unfilled -> hsurv=4/8=0.5 > 0.20.
    # Pooled: clean=54, unfilled=4 -> 4/58=0.069 <= 0.20 (overall fine, floors fine). The
    # per-ET-hour survivorship leg must still fail the whole window on hour 9.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 50, 9: [1.0] * 4},
        unfilled_by_hour={9: 4}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert [hr.hour for hr in rec.per_hour if not hr.passed] == [9]
    assert any("ET hour" in n for n in rec.notes)


def test_sparse_dirty_hour_fails_floor_not_skipped() -> None:
    # Forge HIGH-3: a thin hour (<min_hour_pairs clean fills) with TERRIBLE slippage must
    # FAIL its floor, not skip it. hour 8: 40 good fills; hour 9: 2 fills at 200 ticks, no
    # adverse. Pooled floors pass (2 outliers diluted), but hour 9's floor (median 200,
    # sl 10 < 2*200) must fail the window. Pre-fix this hour was floor_ok=True -> PASS.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 40, 9: [200.0] * 2},
        unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert 9 in [hr.hour for hr in rec.per_hour if not hr.passed]


def test_survivorship_boundary_inclusive_at_cap() -> None:
    # The 0.20 cap is INCLUSIVE (<=): exactly 0.20 PASSes, just over FAILs.
    at_cap = m.evaluate_session_record(  # 40 clean + 10 unfilled -> 10/50 = 0.20
        slips_by_hour={8: [1.0] * 40}, unfilled_by_hour={8: 10}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert at_cap.verdict == "PASS"
    assert at_cap.survivorship_rate == 0.20
    over_cap = m.evaluate_session_record(  # 40 clean + 11 unfilled -> 11/51 > 0.20
        slips_by_hour={8: [1.0] * 40}, unfilled_by_hour={8: 11}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert over_cap.verdict == "FAIL"


def test_per_et_hour_floor_fails_window_even_when_pooled_passes() -> None:
    # hour 8: 50 clean pairs at 1 tick (median 1). hour 9: 5 clean pairs at 200 ticks.
    # Pooled median = 1 -> floor1 passes; tiny tick_value keeps pooled p95-risk under the
    # cap -> overall PASS. But hour 9's median=200 fails floor1 (sl 10 < 2*200) -> the
    # per-ET-hour stratification fails the whole window. (docs/12: thin-hour floors bite.)
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 50, 9: [200.0] * 5},
        unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    failing = [hr.hour for hr in rec.per_hour if not hr.passed]
    assert failing == [9]
    assert any("ET hour" in n for n in rec.notes)


def test_missing_floor_inputs_is_insufficient_not_pass() -> None:
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 40}, unfilled_by_hour={}, instant_stop_by_hour={},
        sl_ticks_val=None, tick_value=0.1, contract_size=1.0, daily_loss_limit=1000.0,
    )
    assert rec.verdict == "INSUFFICIENT_DATA"
    assert rec.passing is False


def test_floor_violation_fails_with_enough_clean_pairs() -> None:
    # 35 clean pairs all at 60 ticks: floor1 sl=10 < 2*60=120 -> FAIL.
    rec = m.evaluate_session_record(
        slips_by_hour={8: [60.0] * 35}, unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert rec.passing is False


def test_high_confidence_at_100_plus() -> None:
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 120}, unfilled_by_hour={}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "PASS"
    assert rec.confidence == "high"


def test_almost_no_clean_survivors_is_fail() -> None:
    # 3 clean + 40 unfilled: n_total=43>=30 but only 3 clean pairs (< min_hour_pairs) ->
    # too few survivors to certify; high survivorship -> FAIL (not INSUFFICIENT).
    rec = m.evaluate_session_record(
        slips_by_hour={8: [1.0] * 3}, unfilled_by_hour={8: 40}, instant_stop_by_hour={},
        **_PASS_FLOORS,
    )
    assert rec.verdict == "FAIL"
    assert rec.passing is False


def _run() -> int:
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {fn.__name__}: {e!r}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
