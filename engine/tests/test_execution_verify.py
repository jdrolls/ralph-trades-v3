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
    # Drop the (possibly-mocked) module AND every cached submodule so importlib rebuilds the real
    # package. Popping only the top name leaves mocked submodules behind, so a real pandas
    # re-import under sibling pollution (test_bar_export_alert mocks pandas+numpy at import) hits
    # MagicMock.__version__. Restore is the documented pollution-immune pattern (do not weaken).
    for name in list(sys.modules):
        if name == module_name or name.startswith(module_name + "."):
            sys.modules.pop(name, None)
    return importlib.import_module(module_name)


@pytest.fixture
def real_pandas():
    # pandas reads numpy.__version__ at import; restore numpy FIRST or the re-import hits the
    # mocked numpy left by a polluting sibling.
    _restore_real("numpy")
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
    coverage_min = xv.DEFAULT_COVERAGE_MIN
    unmatched_live_rate_max = xv.DEFAULT_UNMATCHED_LIVE_RATE_MAX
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
        # Only MATCHED-pair divergences are fatal T0s (issue #507). Wrong action and wrong
        # size on an actually-paired trade still quarantine — "a T0 never rides through".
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


# ═══════════════════════════════════════════════════════════════════════════════
# Coverage gap is NOT a fatal divergence (issue #507)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #507: accumulate_window folded `unmatched_bt + unmatched_live` into t0, so every backtest
# signal the live bench seat did not execute became a fatal T0 -> decide_execution_verdict
# quarantined on t0>0. Bench copy-sim seats structurally execute only a fraction of backtest
# signals (recent enrollment, copy lag, partial sessions), so EVERY seat quarantined -> zero
# execution_verified -> nothing promotes. The fix: unmatched is a COVERAGE GAP feeding a
# coverage ratio + a DEFER gate, never t0. Matched-pair divergences still quarantine.


def test_unmatched_bt_not_counted_as_t0():
    # A backtest signal the live seat never executed: unmatched_bt, NOT t0. The single matched
    # pair is clean (T1). The unmatched count is surfaced separately for coverage.
    session = _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)],
                       [100, 101], unmatched_bt=9)
    acc = xv.accumulate_window([session], 4, 0.25, 180, True)
    assert acc["t0"] == 0, acc
    assert acc["matched"] == 1
    assert acc["unmatched_bt"] == 9
    # coverage = matched / (matched + unmatched_bt) = 1 / 10
    assert abs(acc["coverage"] - 0.1) < 1e-9, acc["coverage"]


def test_unmatched_live_not_counted_as_t0_and_excluded_from_coverage_denominator():
    # An extra live trade with no backtest counterpart (phantom OR timing artifact): it is a
    # diagnostic, NOT t0, and is NOT in the coverage denominator (not a backtest signal).
    session = _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)],
                       [100, 101], unmatched_live=5)
    acc = xv.accumulate_window([session], 4, 0.25, 180, True)
    assert acc["t0"] == 0, acc
    assert acc["matched"] == 1
    assert acc["unmatched_live"] == 5
    # coverage denom excludes unmatched_live -> matched/(matched+unmatched_bt) = 1/1
    assert abs(acc["coverage"] - 1.0) < 1e-9, acc["coverage"]


def test_coverage_gate_defers_low_coverage_seat():
    # 20 clean matched trades but a huge backtest the live seat barely covered -> below the
    # coverage floor -> DEFER ('verifying'), never quarantine (the t0=0 path) and never verify.
    pairs = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.0 + i, 199.0 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs, [100, 100.2, 100.4, 100.8, 101.0], unmatched_bt=200),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6], unmatched_bt=200),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    assert acc["t0"] == 0
    assert acc["matched"] == 20
    # coverage = 20 / (20 + 400) ~= 0.048, below a 0.10 floor
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
        acc["coverage"], 0.10,
    )
    assert status == "verifying", reason
    assert "coverage" in reason


def test_partial_coverage_seat_above_floor_verifies():
    # The acceptance core: a bench seat that executed a STRUCTURAL fraction of its backtest
    # signals (here ~33%, above a 0.10 floor) but tracked them faithfully (clean T1) VERIFIES.
    pairs = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.0 + i, 199.0 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs, [100, 100.2, 100.4, 100.8, 101.0], unmatched_bt=20),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6], unmatched_bt=20),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    assert acc["t0"] == 0
    # coverage = 20 / (20 + 40) ~= 0.333, above a 0.10 floor
    assert acc["coverage"] > 0.10
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
        acc["coverage"], 0.10,
    )
    assert status == "execution_verified", reason


def test_matched_t0_still_quarantines_despite_high_coverage_gap():
    # "A T0 never rides through" must survive the coverage refactor: a real matched-pair
    # divergence (wrong action) quarantines EVEN when unmatched_bt is large (which previously
    # would have been folded in but is now coverage-only).
    session = _session(xv.date(2026, 1, 1),
                       [_pair("Buy", "Sell", 100, 101, 100, 101)], [100, 101], unmatched_bt=50)
    acc = xv.accumulate_window([session], 4, 0.25, 180, True)
    assert acc["t0"] == 1, acc
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 1, 0.90, 1, 1,
        acc["coverage"], 0.10,
    )
    assert status == "quarantined", reason
    assert "T0" in reason


def test_coverage_zero_denominator_safe():
    # No matched and no unmatched_bt -> denom 0 -> coverage 0.0 (no ZeroDivisionError), and the
    # min_matched gate DEFERS before the coverage gate is even consulted.
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [], [100, 101])], 4, 0.25, 180, True)
    assert acc["coverage"] == 0.0
    assert acc["matched"] == 0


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
    # matched below minimum -> defer
    status, _ = xv.decide_execution_verdict(0, 1, 0, 1, 1, 1, True, 0.0, 20, 0.90, 1, 1)
    assert status == "verifying"
    # sessions below minimum -> defer (roll is no longer a gate; exercise a real remaining gate)
    status, _ = xv.decide_execution_verdict(0, 20, 0, 20, 2, 1, True, 0.0, 20, 0.90, 2, 3)
    assert status == "verifying"

    bt, live = _pair("Buy", "Buy", None, 101.0, 100.0, 101.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "DEFER"
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    assert acc["error_defer"] is True


# ═══════════════════════════════════════════════════════════════════════════════
# Verdict-gate calibration (issue #507): band 4->8, min_regimes 2->1, roll record-only,
# real regime bars. Tuned from the dora full-cohort dry-run so execution_verified is reachable
# for genuinely-faithful seats while divergent seats still fail/quarantine.
# ═══════════════════════════════════════════════════════════════════════════════


def test_default_calibration_constants():
    # band widened 4->8; regime floor lowered 2->1; fidelity rate + matched/session floors kept.
    assert xv.DEFAULT_BAND_TICKS == 8
    assert xv.DEFAULT_MIN_REGIMES == 1
    assert xv.DEFAULT_T1_RATE_THRESHOLD == 0.90
    assert xv.DEFAULT_MIN_MATCHED == 20
    assert xv.DEFAULT_MIN_SESSIONS == 3


def test_roll_not_intersected_is_record_only_not_a_gate():
    # The gate that blocked ALL 11 dora-ready seats (no in-window contract roll). roll=False must
    # NOT defer when every other gate passes — it is recorded as bonus-confidence only (#507).
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10,
    )
    assert status == "execution_verified", reason


def test_min_regimes_one_allows_single_regime_window():
    # A quiet window with a single regime (regimes=1) must be verifiable under the lowered floor.
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 1, 3, 0.20, 0.10,
    )
    assert status == "execution_verified", reason
    # ...but min_regimes=2 (explicit, future stricter window) would still defer it.
    status2, _ = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 2, 3, 0.20, 0.10,
    )
    assert status2 == "verifying"


def test_band_widening_4_to_8_reclassifies_borderline_slippage():
    # The core calibration: a ~6-tick residual (basis-corrected) is T2 at band=4 (false-fail of a
    # faithful copy-sim seat) but T1 at band=8 (real copy-slippage). tick=0.25 -> 6 ticks = 1.5.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5010.0 + i, 5000.0 + i, 5011.5 + i) for i in range(20)]
    acc4 = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 4, tick, 180, True)
    acc8 = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True)
    assert acc4["t1"] == 0 and acc4["t2"] == 20    # 6t > 4t band -> all T2 (false-fail)
    assert acc8["t1"] == 20 and acc8["t2"] == 0    # 6t <= 8t band -> all T1 (faithful)


def test_band8_still_fails_genuine_exit_divergence():
    # The faithful/divergent separation must survive the widening: a ~12-tick exit divergence
    # (mirrors dora seat 221's 11-37t exits) is STILL T2 at band=8 -> exec_failed, not verified.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5010.0 + i, 5000.0 + i, 5013.0 + i) for i in range(20)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True)
    assert acc["t1"] == 0 and acc["t2"] == 20       # 12t > 8t band -> all T2
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 1, 1, True, None,
        20, 0.90, 1, 1, acc["coverage"], 0.10,
    )
    assert status == "exec_failed", reason


def test_load_session_closes_failsafe():
    # Fail-safe contract: empty wanted -> {} (no load); unknown symbol / no engine -> {} (never raises).
    assert xv._load_session_closes("ZZZ.v.0", []) == {}
    out = xv._load_session_closes("ZZZ.v.0", [xv.date(2026, 1, 1)])
    assert isinstance(out, dict)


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


# ═══════════════════════════════════════════════════════════════════════════════
# _load_seats cohort + real-schema contract (issue #501)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #501: the default _load_seats query referenced COALESCE(sa.account_type, 'sim'),
# but sim_accounts has no account_type column on the prod (dora) schema — every
# default run crashed. The unit suite passed anyway because _FakeDB never validates
# columns ("verified-by-coincidence"). These tests replicate the real consumer's
# column contract against the dora schema snapshot so a fabricated/renamed column or
# a dangling alias FAILS here instead of in production.

_SCHEMA_SNAPSHOT = os.path.join(
    _HERE, "..", "..", "scripts", "__tests__", "fixtures", "dora_schema_snapshot.txt"
)


def _load_default_seats_sql():
    """Capture the default (all-seats) SQL string _load_seats emits."""
    import re

    class _Args0:
        strategy_id = None
        limit = None

    db = _FakeDB(rowcount=0)
    xv._load_seats(db, _Args0())
    assert len(db.calls) == 1, "default path must issue exactly one query"
    return re.sub(r"\s+", " ", db.calls[0][0]).strip()


def _schema_pairs():
    """(table, column) set from the authoritative dora schema snapshot."""
    pairs = set()
    with open(_SCHEMA_SNAPSHOT) as fh:
        for line in fh:
            parts = line.rstrip("\n").split("|")
            if len(parts) >= 2 and parts[0] and parts[1]:
                pairs.add((parts[0], parts[1]))
    return pairs


def test_load_seats_no_fabricated_account_type_column():
    # ISC-1: the fabricated column is gone and the JOIN that existed only for it
    # is dropped — no sim_accounts reference survives in the default cohort query.
    sql = _load_default_seats_sql().lower()
    assert "account_type" not in sql, f"sim_accounts.account_type must not return: {sql}"
    assert "sim_accounts" not in sql, f"sim_accounts JOIN existed only for the dead filter: {sql}"


def test_load_seats_scopes_to_bench_role():
    # ISC-2: cohort = promotion candidates (role='bench'), pending/verifying only.
    sql = _load_default_seats_sql().lower()
    assert "ls.role = 'bench'" in sql, f"cohort must be role='bench' (mirrors promote gate): {sql}"
    assert "ls.execution_status in ('pending','verifying')" in sql, sql


def test_load_seats_columns_exist_in_real_schema():
    # ISC-3 (verifier fidelity): every alias.column the query references must map to a
    # real (table, column) in the dora schema snapshot — no dangling alias, no
    # fabricated column. This is the check that would have caught #501 at test time.
    import re

    sql = _load_default_seats_sql()
    # Derive alias -> table from FROM/JOIN clauses, e.g. "FROM live_strategies ls".
    alias_map = {}
    for table, alias in re.findall(r"(?:FROM|JOIN)\s+(\w+)\s+(\w+)", sql, re.IGNORECASE):
        if alias.upper() not in ("ON", "WHERE"):
            alias_map[alias] = table

    schema = _schema_pairs()
    refs = set(re.findall(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)", sql))
    assert refs, "expected alias.column references in the query"
    for alias, column in refs:
        assert alias in alias_map, f"dangling alias '{alias}' not joined in query: {sql}"
        table = alias_map[alias]
        assert (table, column) in schema, (
            f"{table}.{column} (alias {alias}) is not a real column on the dora schema "
            f"snapshot — fabricated/renamed column would crash prod"
        )


def test_load_seats_strategy_id_path_unchanged():
    # ISC-4: an explicit --strategy-id verifies that one seat directly; it must not
    # gain the bench-role cohort filter or any sim_accounts reference.
    class _ArgsSid:
        strategy_id = 42
        limit = None

    db = _FakeDB(rowcount=0)
    xv._load_seats(db, _ArgsSid())
    sql = " ".join(db.calls[0][0].split()).lower()
    assert "ls.id = :sid" in sql, sql
    assert db.calls[0][1] == {"sid": 42}
    assert "role" not in sql and "sim_accounts" not in sql, sql


# ═══════════════════════════════════════════════════════════════════════════════
# No-ground-truth defer (issue #503)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #503: a bench seat whose live_positions have no matched nt_executions yields zero
# live round-trips. The backtest still produces trades; before this fix every one
# became an unmatched-BT T0 (accumulate_window) -> decide_execution_verdict
# quarantined on t0>0. That mass-quarantines a fill-matching coverage gap (42 bench
# seats on dora) as if it were a fatal execution divergence. The contract is: no
# ground truth -> DEFER ('verifying'), never quarantine. verify_seat now loads ground
# truth FIRST and short-circuits to a benign defer before the backtest runs.


class _EmptyRoundtripDB:
    """execute() always returns zero rows — models a seat with no matched nt_executions."""

    def __init__(self):
        self.calls = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params or {}))
        return _FakeResult(rowcount=1, rows=[])


def _seat(**overrides):
    seat = {
        "id": 5,
        "execution_status": "verifying",
        "winner_id": 1,
        "contract_size": 1,
        "strategy_type_id": 1,
        "instrument_id": 1,
        "parameters": {},
    }
    seat.update(overrides)
    return seat


class _ArgsDry(_Args):
    dry_run = True


def test_verify_seat_no_ground_truth_defers_not_quarantine():
    # The reported cohort: live_positions exist but no matched nt_executions -> the
    # roundtrip query returns []. verify_seat must DEFER ('verifying') with a benign
    # (non-error) reason and t0=0 — never quarantine — and must short-circuit BEFORE the
    # backtest (proven by is_error_defer being False: a reached-but-failed backtest would
    # set is_error_defer True via the outer except).
    db = _EmptyRoundtripDB()
    result = xv.verify_seat(db, _seat(), _ArgsDry(), slippage_eta=None)
    assert result["status"] == "verifying", result
    assert result["t0"] == 0
    assert result["is_error_defer"] is False
    assert "ground-truth" in result["reason"] or "coverage gap" in result["reason"], result["reason"]


def test_verify_seat_no_ground_truth_short_circuits_before_backtest():
    # Defense against the dead-code / wasted-backtest concern: the only DB call made for a
    # no-ground-truth seat is the nt_executions roundtrip load (dry_run suppresses the
    # persist UPDATE). If the backtest had run, far more would have happened.
    db = _EmptyRoundtripDB()
    xv.verify_seat(db, _seat(id=9), _ArgsDry(), slippage_eta=None)
    assert len(db.calls) == 1, f"expected only the roundtrip load, got {len(db.calls)} calls"
    # Assert on the real params dict, NOT the rendered SQL string: a sibling test
    # (test_live_risk) mocks sqlalchemy at import time, so under cross-file collection
    # `text(...)` is a MagicMock and str(stmt) would not contain 'nt_executions'. The
    # params dict is passed by _load_live_roundtrips and is pollution-immune; the
    # roundtrip load is the only query in this path keyed by sid+start.
    assert db.calls[0][1].get("sid") == 9, db.calls[0][1]
    assert "start" in db.calls[0][1], db.calls[0][1]


def test_no_ground_truth_path_distinct_from_real_t0_quarantine():
    # Sibling guarantee (preserves "a T0 never rides through"): the verdict logic STILL
    # quarantines a real per-trade T0 when ground truth EXISTS. This is the "fills exist and
    # diverge" branch the issue contrasts against the no-ground-truth defer — unchanged by
    # the fix. A wrong-action matched pair (ground truth present) must quarantine.
    bt, live = _pair("Buy", "Sell", 100.0, 101.0, 100.0, 101.0)
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 1, 0.90, 1, 1,
    )
    assert acc["matched"] == 1
    assert status == "quarantined", reason


# ═══════════════════════════════════════════════════════════════════════════════
# Side-vocabulary normalization (issue #505)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #505: nt_executions.side is recorded as Long/Short on the prod schema, but the
# scorer derived a Buy/Sell action from position quantity and filtered fills with a
# raw `==`. "Long" != "Buy" dropped every fill -> entry & exit both None -> every
# round-trip uncomputable -> P2 produced zero verdicts. _norm_side collapses both
# vocabularies onto the buy/sell axis so the open/close legs are actually found.


def test_norm_side_collapses_vocabularies():
    assert xv._norm_side("Long") == "buy"
    assert xv._norm_side("long") == "buy"
    assert xv._norm_side("Buy") == "buy"
    assert xv._norm_side("Short") == "sell"
    assert xv._norm_side("sell") == "sell"
    assert xv._norm_side("B") == "buy"
    assert xv._norm_side("S") == "sell"
    # unknown / None pass through fail-safe (won't match either leg -> None -> DEFER)
    assert xv._norm_side(None) == ""
    assert xv._norm_side("garbage") == "garbage"


class _RoundtripDB:
    """Returns a fixed fill rowset for the _load_live_roundtrips SELECT."""

    def __init__(self, rows):
        self._rows = rows

    def execute(self, stmt, params=None):
        return _FakeResult(rows=self._rows)


def _fill(position_id, position_quantity, opened_at, closed_at, side, price, qty=1):
    return {
        "position_id": position_id,
        "position_quantity": position_quantity,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "nt_time": opened_at,
        "side": side,
        "price": price,
        "fill_quantity": qty,
    }


def test_load_roundtrips_computable_with_long_short_sides_long_position():
    # Long position (+1): entry leg recorded "Long" (==buy), exit leg "Short" (==sell).
    # Before #505 both were dropped (compared to Buy/Sell) -> uncomputable. Now computable.
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, 1, o, c, "Long", 100.0),
        _fill(3158, 1, o, c, "Short", 101.0),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    t = trades[0]
    assert t["uncomputable"] is False, t
    assert t["action"] == "Buy"            # action vocab unchanged (consumed by classify_trade_tier)
    assert t["entry_price"] == 100.0       # open leg = Long
    assert t["exit_price"] == 101.0        # close leg = Short


def test_load_roundtrips_computable_with_long_short_sides_short_position():
    # Short position (-1): entry leg "Short" (==sell), exit leg "Long" (==buy).
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, -1, o, c, "Short", 7574.75),
        _fill(3158, -1, o, c, "Long", 7574.0),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    t = trades[0]
    assert t["uncomputable"] is False, t
    assert t["action"] == "Sell"
    assert t["entry_price"] == 7574.75     # open leg of a short = Short
    assert t["exit_price"] == 7574.0       # close leg of a short = Long


def test_load_roundtrips_single_leg_still_uncomputable():
    # Only the close leg linked (the #505 Bug A residue): side-vocab fix alone can't
    # compute a round-trip -> still uncomputable (correctly DEFERS until the linker runs).
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [_fill(3158, -1, o, c, "Long", 7574.0)]  # only exit leg of a short
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    assert trades[0]["uncomputable"] is True


# ═══════════════════════════════════════════════════════════════════════════════
# unmatched_live gate + regime-load fail-safe + wiring (issue #507, Forge F1/F2 + verifier gaps)
# ═══════════════════════════════════════════════════════════════════════════════
#
# F1 (CRITICAL): dropping unmatched_bt from t0 also dropped ALL gating on unmatched_live (extra
# live trades with no backtest counterpart, never tier-classified -> bypass T0). An overtrading
# seat could verify. Replaced with a DEFER rate gate (never quarantine: some are timing artifacts;
# never silently pass). F2 (HIGH): a total regime-bar blackout must DEFER (is_error_defer), not
# silently pass min_regimes=1 on degenerate low_vol.


def test_unmatched_live_rate_gate_defers_overtrading_not_faithful():
    # faithful seat: unmatched_live 5 / (20+5) = 0.20 < 0.50 -> verifies.
    s, _ = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 1, 3, 1.0, 0.10, 5, 0.50)
    assert s == "execution_verified"
    # overtrading seat: 60 / (20+60) = 0.75 > 0.50 -> DEFER (not quarantine, not verify).
    s2, r2 = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 1, 3, 1.0, 0.10, 60, 0.50)
    assert s2 == "verifying", r2
    assert "unmatched_live" in r2
    # default no-gate (rate_max=1.0) preserves legacy positional callers.
    s3, _ = xv.decide_execution_verdict(0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 1, 3)
    assert s3 == "execution_verified"


def test_min_matched_defers_before_coverage_and_unmatched_live_zero_denom():
    # matched=0 -> the min_matched gate fires first; coverage (denom 0) and unmatched_live
    # (denom 0) never raise and never mis-promote.
    s, r = xv.decide_execution_verdict(
        0, 0, 0, 0, 0, 0, True, None, 20, 0.90, 1, 3, 0.0, 0.10, 0, 0.50)
    assert s == "verifying"
    assert "matched trades" in r


def test_load_session_closes_success_path(monkeypatch, real_pandas):
    # Sev-6 / silent-fallback: the REAL load+tz-normalize+groupby+NaN-drop path, not just the
    # no-op exits. A fake DataLoader returns a tz-aware frame; closes are grouped per UTC date
    # and NaN is dropped. This is the path that actually unblocks `regimes`.
    pd = real_pandas
    idx = pd.to_datetime(
        ["2026-06-03 14:30", "2026-06-03 14:31", "2026-06-04 14:30"], utc=True)
    df = pd.DataFrame({"Close": [5000.0, float("nan"), 5005.0]}, index=idx)
    fake_mod = types.ModuleType("src.data.loader")

    class _DL:
        def get_data(self, sym):
            return df

    fake_mod.DataLoader = _DL
    monkeypatch.setitem(sys.modules, "src.data.loader", fake_mod)
    out = xv._load_session_closes("ES.v.0", [xv.date(2026, 6, 3), xv.date(2026, 6, 4)])
    assert out[xv.date(2026, 6, 3)] == [5000.0]   # NaN dropped, real close kept
    assert out[xv.date(2026, 6, 4)] == [5005.0]


def _faithful_backtest_module(pd):
    return types.SimpleNamespace(
        run_full_backtest=lambda *a, **k: {"trades_df": pd.DataFrame({
            "EntryTime": [pd.Timestamp("2026-06-03 16:51:00", tz="UTC")],
            "Direction": ["Long"], "EntryPrice": [5000.0], "ExitPrice": [5010.0],
        })},
        _get_instrument_config=lambda *a, **k: {"tick_size": 0.25},
    )


def _one_pair_pma():
    return types.SimpleNamespace(
        _map_bt_to_live=lambda be, lt, tol: ({0}, {0}, set(), set()),
        detect_contract_roll_days=lambda *a, **k: [],
    )


def _computable_roundtrip_db():
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    return _RoundtripDB([_fill(1, 1, o, c, "Long", 5000.0), _fill(1, 1, o, c, "Short", 5010.0)])


def test_verify_seat_wires_coverage_and_unmatched_live_into_decide(monkeypatch, real_pandas):
    # Sev-4: prove verify_seat passes coverage/coverage_min AND unmatched_live/rate_max to
    # decide_execution_verdict in the right positions — a transposed/dropped arg would silently
    # disable a money-path gate while every other test stays green.
    pd = real_pandas
    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _faithful_backtest_module(pd))
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _one_pair_pma())
    monkeypatch.setattr(xv, "_load_session_closes",
                        lambda inst, sds: {sd: [5000.0, 5001.0, 5002.0] for sd in sds})
    captured = {}
    real_decide = xv.decide_execution_verdict

    def spy(*a, **k):
        captured["a"] = a
        return real_decide(*a, **k)

    monkeypatch.setattr(xv, "decide_execution_verdict", spy)
    xv.verify_seat(_computable_roundtrip_db(), _seat(contract_size=1), _ArgsDry(), slippage_eta=0.0)
    a = captured["a"]
    assert len(a) == 16, a
    # idx 12 coverage, 13 coverage_min, 14 unmatched_live, 15 unmatched_live_rate_max
    assert a[12] == 1.0                                  # matched/(matched+unmatched_bt)=1/1
    assert a[13] == xv.DEFAULT_COVERAGE_MIN
    assert a[14] == 0                                    # no unmatched live in this fixture
    assert a[15] == xv.DEFAULT_UNMATCHED_LIVE_RATE_MAX


def test_verify_seat_total_regime_blackout_defers_is_error_defer(monkeypatch, real_pandas):
    # F2: computable roundtrips + a real backtest, but _load_session_closes returns {} (bar
    # outage / total misalignment). With min_regimes=1, degenerate low_vol would silently PASS
    # the regime gate; instead the seat must DEFER loudly (is_error_defer) — data integrity, not
    # a fidelity verdict.
    pd = real_pandas
    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _faithful_backtest_module(pd))
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _one_pair_pma())
    monkeypatch.setattr(xv, "_load_session_closes", lambda inst, sds: {})   # BLACKOUT
    res = xv.verify_seat(_computable_roundtrip_db(), _seat(contract_size=1), _ArgsDry(), slippage_eta=0.0)
    assert res["status"] == "verifying", res
    assert res["is_error_defer"] is True, res
    assert "regime bars unavailable" in res["reason"], res["reason"]


def test_verify_seat_partial_regime_bars_proceeds(monkeypatch, real_pandas):
    # The blackout guard must NOT over-fire: if the single scored session HAS real bars, the seat
    # proceeds to a normal verdict (here it defers on min_matched, not on the blackout guard).
    pd = real_pandas
    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _faithful_backtest_module(pd))
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _one_pair_pma())
    monkeypatch.setattr(xv, "_load_session_closes",
                        lambda inst, sds: {sd: [5000.0, 5001.0, 5002.0] for sd in sds})
    res = xv.verify_seat(_computable_roundtrip_db(), _seat(contract_size=1), _ArgsDry(), slippage_eta=0.0)
    assert res["is_error_defer"] is False, res
    assert res["status"] == "verifying"            # matched=1 < min_matched -> benign defer
    assert "regime bars unavailable" not in res["reason"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
