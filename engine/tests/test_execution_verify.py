"""
Tests for scripts/execution_verify.py.

POLLUTION IMMUNITY: sibling tests mock pandas/src.config in sys.modules; pure
tests are immune by construction. DataFrame tests restore real modules at call
time.
"""

import os
import sys
import types
import importlib.util

import pytest


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "execution_verify.py")
_spec = importlib.util.spec_from_file_location("execution_verify_under_test", _MOD_PATH)
xv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(xv)


def _restore_real(module_name):
    sys.modules.pop(module_name, None)
    return importlib.import_module(module_name)


@pytest.fixture
def real_pandas():
    return _restore_real("pandas")


@pytest.fixture
def real_numpy():
    return _restore_real("numpy")


class _FakeResult:
    def __init__(self, rowcount=1, rows=None):
        self.rowcount = rowcount
        self._rows = rows or []

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, rowcount=1):
        self.rowcount = rowcount
        self.calls = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params or {}))
        return _FakeResult(self.rowcount)


class _Args:
    window_days = xv.DEFAULT_WINDOW_DAYS
    min_matched = xv.DEFAULT_MIN_MATCHED
    t1_rate = xv.DEFAULT_T1_RATE_THRESHOLD
    min_regimes = xv.DEFAULT_MIN_REGIMES
    min_sessions = xv.DEFAULT_MIN_SESSIONS
    band_ticks = xv.DEFAULT_BAND_TICKS
    timing_tol_secs = xv.DEFAULT_TIMING_TOL_SECS
    dry_run = False


def _pair(action_bt, action_live, ep_bt, xp_bt, ep_live, xp_live,
          t_bt=0.0, t_live=0.0, size_live=1, size_bt=1):
    bt_trade = {
        "action": action_bt,
        "size": size_bt,
        "entry_price": ep_bt,
        "exit_price": xp_bt,
        "entry_time_s": t_bt,
    }
    live_trade = {
        "action": action_live,
        "size": size_live,
        "entry_price": ep_live,
        "exit_price": xp_live,
        "opened_at_s": t_live,
    }
    return bt_trade, live_trade


def _session(day, pairs, bars, unmatched_bt=0, unmatched_live=0):
    return {
        "session_date": day,
        "pairs": pairs,
        "session_bars": bars,
        "unmatched_bt": unmatched_bt,
        "unmatched_live": unmatched_live,
    }


def test_known_good_replay_validates_t0_zero():
    pairs1 = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.25 + i, 101.25 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.25 + i, 199.25 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs1, [100, 100.2, 100.4, 100.8, 101.0]),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6]),
        _session(xv.date(2026, 1, 3), [], [100, 100]),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
    )
    assert acc["t0"] == 0
    assert acc["matched"] == 20
    assert status == "execution_verified", reason


@pytest.mark.parametrize(
    "session",
    [
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)], [100, 101], unmatched_live=1),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)], [100, 101], unmatched_bt=1),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Sell", 100, 101, 100, 101)], [100, 101]),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101, size_live=2)], [100, 101]),
    ],
)
def test_t0_blockers_quarantine(session):
    acc = xv.accumulate_window([session], 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 1, 0.90, 1, 1,
    )
    assert acc["t0"] >= 1
    assert status == "quarantined"
    assert "T0" in reason


def test_cumulative_not_per_day():
    pairs1 = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.0 + i, 199.0 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs1, [100, 100.2, 100.4, 100.8, 101.0]),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6]),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
    )
    assert acc["matched"] == 20
    assert status == "execution_verified", reason


def test_basis_corrected_band_not_byte_equality():
    pairs = [
        _pair("Buy", "Buy", 100.0 + i, 101.0 + i, 125.0 + i, 126.0 + i)
        for i in range(20)
    ]
    sessions = [_session(xv.date(2026, 1, 1), pairs, [100, 100.2, 100.4, 100.8, 101.0])]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    assert acc["t1"] == 20
    assert acc["t2"] == 0


def test_persist_rowcount_two_raises():
    db = _FakeDB(rowcount=2)
    with pytest.raises(RuntimeError):
        xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", False)


def test_persist_rowcount_one_ok():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", False)
    assert len(db.calls) == 1
    assert db.calls[0][1]["s"] == "exec_failed"


def test_persist_dry_run_noop():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", True)
    assert db.calls == []


def test_persist_pending_uses_two_updates_and_no_direct_verify_jump():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "pending", "execution_verified", 0, 20, 0, 20, 2, 0.0, "ok", False)
    assert len(db.calls) == 2
    first_stmt, first_params = db.calls[0]
    second_stmt, second_params = db.calls[1]
    assert "execution_status='verifying'" in first_stmt
    assert first_params["sid"] == 123
    assert second_params["s"] == "execution_verified"
    assert not ("execution_status=:s" in first_stmt and first_params.get("s") == "execution_verified")


def test_defer_failsafe():
    status, _ = xv.decide_execution_verdict(0, 1, 0, 1, 1, 1, True, 0.0, 20, 0.90, 1, 1)
    assert status == "verifying"
    status, _ = xv.decide_execution_verdict(0, 20, 0, 20, 2, 2, False, 0.0, 20, 0.90, 2, 2)
    assert status == "verifying"

    bt, live = _pair("Buy", "Buy", None, 101.0, 100.0, 101.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "DEFER"
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    assert acc["error_defer"] is True


def test_classify_session_regime_pure_cases():
    assert xv.classify_session_regime([]) == "low_vol"
    assert xv.classify_session_regime([100]) == "low_vol"
    assert xv.classify_session_regime([100, 101, 99, 102, 98, 103]) == "high_vol"
    assert xv.classify_session_regime([100, 100.2, 100.4, 100.7, 101.0]) == "trend"


def test_expected_contract_qty_resolution():
    # >=1.0 -> int(contract_size); <1.0 -> mini resolution int(round(cs*10)); floored at 1.
    assert xv._expected_contract_qty(1) == 1
    assert xv._expected_contract_qty(1.0) == 1
    assert xv._expected_contract_qty(2.0) == 2
    assert xv._expected_contract_qty(3) == 3
    assert xv._expected_contract_qty(0.5) == 5      # mini seat: 0.5 -> 5 contracts
    assert xv._expected_contract_qty(0.2) == 2      # mini seat: 0.2 -> 2 contracts
    assert xv._expected_contract_qty(None) == 1     # fail-safe default
    assert xv._expected_contract_qty(0) == 1        # non-positive floored to 1
    assert xv._expected_contract_qty(-3) == 1       # garbage floored to 1


def test_expected_contract_qty_removes_false_size_t0():
    # F1 regression: a 2x seat trades size 2 live; with the resolved baseline this is T1, NOT
    # a size-mismatch T0 (the old literal-1 baseline quarantined every contract_size>1 seat).
    qty = xv._expected_contract_qty(2.0)
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, size_live=qty, size_bt=qty)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "T1"


def test_build_session_pairs_no_live_reuse():
    # F2 regression: two same-direction BT entries but only ONE mapped live trade must yield a
    # SINGLE pair (the live index is consumed once) — not two (which inflated matched/T1/T2).
    bt_entries = [{"time": 0.0, "action": "Buy"}, {"time": 100.0, "action": "Buy"}]
    bt_trades = [
        {"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0},
        {"action": "Buy", "size": 1, "entry_price": 110.0, "exit_price": 111.0, "entry_time_s": 100.0},
    ]
    live_trades = [{"opened_at": 5.0, "action": "Buy", "size": 1, "entry_price": 100.2, "exit_price": 101.2}]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0, 1}, {0})
    assert len(pairs) == 1


def test_build_session_pairs_clean_one_to_one():
    bt_entries = [{"time": 0.0, "action": "Buy"}, {"time": 100.0, "action": "Buy"}]
    bt_trades = [
        {"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0},
        {"action": "Buy", "size": 1, "entry_price": 110.0, "exit_price": 111.0, "entry_time_s": 100.0},
    ]
    live_trades = [
        {"opened_at": 5.0, "action": "Buy", "size": 1, "entry_price": 100.2, "exit_price": 101.2},
        {"opened_at": 105.0, "action": "Buy", "size": 1, "entry_price": 110.2, "exit_price": 111.2},
    ]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0, 1}, {0, 1})
    assert len(pairs) == 2
    # nearest-by-time, each consumed once
    assert pairs[0]["live_trade"]["entry_price"] == 100.2
    assert pairs[1]["live_trade"]["entry_price"] == 110.2


def test_pnl_gap_not_fabricated():
    # F3 regression: pnl_gap must be NULL (None), never a fabricated -sum(bt_profit).
    pairs = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(5)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [100, 101])], 4, 0.25, 180, True)
    assert acc["pnl_gap"] is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
