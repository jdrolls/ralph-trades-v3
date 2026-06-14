#!/usr/bin/env python3
"""Unit tests for the pure helpers of session_slippage_check.py (#597 gate-3 tool).

Covers ONLY the DB-free pure core (slip math, ET-window incl. DST + wrap,
percentile, 1:1 pairing, floor evaluation / fail-closed verdicts) so the suite
runs on a depless Mac py3.9 (the engine venv is dead; SQLAlchemy is lazy-imported
inside the module's DB helpers, never at import time).

Run:  python3 scripts/__tests__/test_session_slippage_check.py
      (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, time, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import session_slippage_check as m  # noqa: E402


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


def test_parse_hhmm():
    assert m.parse_hhmm("08:00") == time(8, 0)
    assert m.parse_hhmm("09:30") == time(9, 30)
    for bad in ("8", "25:00", "08:61", "abc", "08:00:00"):
        try:
            m.parse_hhmm(bad)
            assert False, f"{bad!r} should have raised"
        except ValueError:
            pass


def test_slip_ticks_sign():
    # Long: follower paid MORE -> positive (worse). tick 0.25.
    assert m.slip_ticks("Long", 100.00, 100.50, 0.25) == 2
    # Short: follower sold LOWER -> positive (worse).
    assert m.slip_ticks("Short", 100.00, 99.50, 0.25) == 2
    # Follower better-or-equal -> non-positive.
    assert m.slip_ticks("Long", 100.00, 100.00, 0.25) == 0
    assert m.slip_ticks("Long", 100.00, 99.75, 0.25) == -1
    # Bad inputs drop out.
    assert m.slip_ticks("sideways", 1, 2, 0.25) is None
    assert m.slip_ticks("Long", 1, 2, 0.0) is None


def test_et_window_normal_and_dst():
    s, e = time(8, 0), time(9, 30)
    # Summer (EDT, UTC-4): 12:30 UTC = 08:30 ET -> in.
    assert m.et_time_in_window(_utc(2026, 6, 15, 12, 30), s, e) is True
    # Winter (EST, UTC-5): 13:30 UTC = 08:30 ET -> in (proves DST handled via ZoneInfo).
    assert m.et_time_in_window(_utc(2026, 1, 15, 13, 30), s, e) is True
    # Summer 13:30 UTC = 09:30 ET -> NOT in (end exclusive).
    assert m.et_time_in_window(_utc(2026, 6, 15, 13, 30), s, e) is False
    # Summer 11:59 UTC = 07:59 ET -> NOT in (before start).
    assert m.et_time_in_window(_utc(2026, 6, 15, 11, 59), s, e) is False
    # Naive timestamp treated as UTC.
    assert m.et_time_in_window(datetime(2026, 6, 15, 12, 30), s, e) is True


def test_et_window_overnight_wrap():
    s, e = time(19, 0), time(4, 0)  # ASIA
    assert m.et_time_in_window(_utc(2026, 6, 15, 23, 0), s, e) is True   # 19:00 ET
    assert m.et_time_in_window(_utc(2026, 6, 16, 7, 0), s, e) is True    # 03:00 ET (before end)
    assert m.et_time_in_window(_utc(2026, 6, 15, 20, 0), s, e) is False  # 16:00 ET (mid-day gap)


def test_percentile_cont():
    assert m.percentile_cont([], 0.5) is None
    assert m.percentile_cont([5], 0.5) == 5.0
    assert m.percentile_cont([1, 2, 3, 4], 0.5) == 2.5          # median, interpolated
    assert m.percentile_cont([1, 2, 3, 4], 0.0) == 1.0
    assert m.percentile_cont([1, 2, 3, 4], 1.0) == 4.0


def test_pair_entries_nearest_1to1_and_exclusions():
    base = _utc(2026, 6, 15, 13, 0)
    from datetime import timedelta
    e = lambda acct, side, px, dt, root="MNQ": m.Entry(acct, side, px, dt, root)
    entries = [
        e("SimCT-Apex-1", "Long", 100.00, base),                       # sim master
        e("APEX-123",     "Long", 100.50, base + timedelta(seconds=1)),# eligible follower (1 tick? 0.25 -> 2t)
        e("APEX-123",     "Long", 100.25, base + timedelta(seconds=8)),# too far (>5s) for this sim
        e("SimRalph-7",   "Long", 100.50, base + timedelta(seconds=1)),# bench follower -> EXCLUDED
    ]
    pairs = m.pair_entries(entries, max_gap_secs=5.0)
    assert len(pairs) == 1, pairs
    sim, fol, slip = pairs[0]
    assert sim.account == "SimCT-Apex-1" and fol.account == "APEX-123"
    assert slip == 2  # (100.50-100.00)/0.25
    # Wrong-side / different-root followers do not pair.
    entries2 = [
        e("SimCT-Apex-1", "Long", 100.00, base),
        e("APEX-123",     "Short", 100.50, base),       # opposite side
        e("APEX-123",     "Long", 100.50, base, "ES"),  # different root
    ]
    assert m.pair_entries(entries2) == []


def test_pair_entries_consume_once():
    base = _utc(2026, 6, 15, 13, 0)
    from datetime import timedelta
    e = lambda acct, side, px, dt: m.Entry(acct, side, px, dt, "MNQ")
    # Two sim entries, one follower: only one pair (follower consumed once).
    entries = [
        e("SimCT-Apex-1", "Long", 100.00, base),
        e("SimCT-Apex-1", "Long", 100.00, base + timedelta(seconds=1)),
        e("APEX-123",     "Long", 100.50, base + timedelta(milliseconds=500)),
    ]
    pairs = m.pair_entries(entries)
    assert len(pairs) == 1


def test_evaluate_floors_pass():
    v = m.evaluate_floors(n_pairs=30, median_ticks=1.0, p95_ticks=2.0, sl_ticks_val=6,
                          tick_value=0.5, contract_size=2.0, daily_loss_limit=400.0, min_pairs=20)
    assert v.verdict == "PASS", v
    assert all(f.passed for f in v.floors)


def test_evaluate_floors_floor1_fail():
    # sl_ticks=2 < 2*median(2.0)=4 -> floor1 fails.
    v = m.evaluate_floors(n_pairs=30, median_ticks=2.0, p95_ticks=3.0, sl_ticks_val=2,
                          tick_value=0.5, contract_size=1.0, daily_loss_limit=2500.0, min_pairs=20)
    assert v.verdict == "FAIL", v


def test_evaluate_floors_floor2_fail():
    # SI-like blowout: p95=130 * $25 * 1 = $3250 > 0.5*2500=$1250.
    v = m.evaluate_floors(n_pairs=30, median_ticks=35.0, p95_ticks=130.0, sl_ticks_val=300,
                          tick_value=25.0, contract_size=1.0, daily_loss_limit=2500.0, min_pairs=20)
    assert v.verdict == "FAIL", v


def test_evaluate_floors_insufficient_data():
    v = m.evaluate_floors(n_pairs=3, median_ticks=1.0, p95_ticks=2.0, sl_ticks_val=6,
                          tick_value=0.5, contract_size=1.0, daily_loss_limit=400.0, min_pairs=20)
    assert v.verdict == "INSUFFICIENT_DATA", v


def test_evaluate_floors_missing_input_not_pass():
    # sl_ticks unknown -> floor1 n/a -> must NOT be PASS (fail-closed).
    v = m.evaluate_floors(n_pairs=30, median_ticks=1.0, p95_ticks=2.0, sl_ticks_val=None,
                          tick_value=0.5, contract_size=1.0, daily_loss_limit=400.0, min_pairs=20)
    assert v.verdict == "INSUFFICIENT_DATA", v
    # missing tick_value -> floor2 n/a -> not PASS.
    v2 = m.evaluate_floors(n_pairs=30, median_ticks=1.0, p95_ticks=2.0, sl_ticks_val=6,
                           tick_value=None, contract_size=1.0, daily_loss_limit=400.0, min_pairs=20)
    assert v2.verdict == "INSUFFICIENT_DATA", v2


def _run_all():
    fns = [g for n, g in sorted(globals().items()) if n.startswith("test_") and callable(g)]
    passed = failed = 0
    for fn in fns:
        try:
            fn()
            passed += 1
            print(f"  ok   {fn.__name__}")
        except Exception as ex:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {fn.__name__}: {ex!r}")
    print(f"--- PASS={passed} FAIL={failed}")
    return failed == 0


if __name__ == "__main__":
    raise SystemExit(0 if _run_all() else 1)
