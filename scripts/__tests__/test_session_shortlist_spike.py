#!/usr/bin/env python3
"""Unit tests for the pure core of session_shortlist_spike.py (#598 sub-task 1).

Covers the DB/engine-free core: the OOS-leak guard, coarse hour-coverage, cheap vs
full nomination, and recovery rate. The spike's pandas/engine imports are all inside
functions, so the module imports on a depless Mac py3.9.

Run:  python3 scripts/__tests__/test_session_shortlist_spike.py  (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import session_shortlist_spike as sp  # noqa: E402


def test_assert_no_oos_leak():
    b = datetime(2026, 3, 1, tzinfo=timezone.utc)
    ok = [datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 28, tzinfo=timezone.utc)]
    sp.assert_no_oos_leak(ok, b)  # no raise
    leak = ok + [datetime(2026, 3, 2, tzinfo=timezone.utc)]
    try:
        sp.assert_no_oos_leak(leak, b)
        assert False, "should raise on a post-boundary trade"
    except AssertionError:
        pass
    try:
        sp.assert_no_oos_leak(ok, None)
        assert False, "should raise on None boundary"
    except ValueError:
        pass
    # Production shape: tz-NAIVE boundary (DB 'timestamp without time zone') vs
    # tz-AWARE ET entry times must NOT raise TypeError (the graduated gotcha).
    from zoneinfo import ZoneInfo
    naive_boundary = datetime(2026, 3, 1)  # naive (UTC-assumed)
    aware_ets = [datetime(2026, 2, 28, 10, 0, tzinfo=ZoneInfo("America/New_York"))]  # 15:00Z 02-28, in-sample
    sp.assert_no_oos_leak(aware_ets, naive_boundary)  # no raise
    aware_leak = [datetime(2026, 3, 1, 20, 0, tzinfo=ZoneInfo("America/New_York"))]  # 01:00Z 03-02, OOS
    try:
        sp.assert_no_oos_leak(aware_leak, naive_boundary)
        assert False, "aware entry past naive boundary should raise"
    except AssertionError:
        pass


def test_covered_hours():
    assert sp.covered_hours(9, 30, 16, 0) == {9, 10, 11, 12, 13, 14, 15}     # RTH
    assert sp.covered_hours(8, 0, 11, 30) == {8, 9, 10, 11}                  # OVERLAP
    assert sp.covered_hours(7, 0, 17, 0) == {7, 8, 9, 10, 11, 12, 13, 14, 15, 16}  # NY_EXT
    assert sp.covered_hours(19, 0, 4, 0) == {19, 20, 21, 22, 23, 0, 1, 2, 3}  # ASIA wrap


def test_cheap_shortlist_best():
    hmap = {"A": {9, 10}, "B": {14, 15}}
    trades = [(9, 10.0), (10, 10.0), (14, -5.0), (15, -5.0)]
    assert sp.cheap_shortlist_best(trades, hmap, min_trades=1) == "A"
    # min_trades guard: each window has 2 trades; require 3 -> nothing nominable.
    assert sp.cheap_shortlist_best(trades, hmap, min_trades=3) is None


def test_full_grid_best_with_injected_filter():
    windows = {"A": {9}, "B": {14}, "GLOBEX": set(range(24))}
    def filt(name, et):
        return et.hour in windows[name]
    dt = lambda h: datetime(2026, 6, 15, h, 0, tzinfo=timezone.utc)
    trades = [(dt(9), 10.0), (dt(14), -5.0)]
    assert sp.full_grid_best(trades, ["A", "B"], filt, min_trades=1) == "A"
    # GLOBEX admits all -> mean (10-5)/2 = 2.5; A=10 still wins.
    assert sp.full_grid_best(trades, ["A", "B", "GLOBEX"], filt, min_trades=1) == "A"
    # min_trades guard.
    assert sp.full_grid_best(trades, ["A", "B"], filt, min_trades=2) is None


def test_recovery_rate():
    assert sp.recovery_rate([("A", "A"), ("B", "C")]) == 0.5
    assert sp.recovery_rate([("A", "A"), ("B", "B")]) == 1.0
    # full_best None is excluded from the denominator.
    assert sp.recovery_rate([("A", "A"), ("X", None)]) == 1.0
    assert sp.recovery_rate([("X", None)]) is None
    assert sp.recovery_rate([]) is None


def _run_all():
    fns = [g for n, g in sorted(globals().items()) if n.startswith("test_") and callable(g)]
    passed = failed = 0
    for fn in fns:
        try:
            fn(); passed += 1; print(f"  ok   {fn.__name__}")
        except Exception as ex:  # noqa: BLE001
            failed += 1; print(f"  FAIL {fn.__name__}: {ex!r}")
    print(f"--- PASS={passed} FAIL={failed}")
    return failed == 0


if __name__ == "__main__":
    raise SystemExit(0 if _run_all() else 1)
