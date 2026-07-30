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
    loaded = sys.modules.get(module_name)
    if isinstance(loaded, types.ModuleType):
        return loaded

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


@pytest.fixture
def real_sqlalchemy():
    # A polluting sibling (test_bar_export_alert.py) does
    # sys.modules.setdefault("sqlalchemy", MagicMock()) at import. Under suite collection
    # that leaves `from sqlalchemy import text` returning a MagicMock, so any test that
    # asserts on the SQL STRING _load_seats / _persist emit would compare against
    # str(MagicMock) and fail (positive asserts) or pass spuriously (negative asserts).
    # Restore the real module so these SQL-contract tests are pollution-immune regardless
    # of collection order. Restoring real (vs. injecting a mock) leaves a correct sys.modules.
    return _restore_real("sqlalchemy")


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
    match_staleness_days = xv.DEFAULT_MATCH_STALENESS_DAYS
    min_matched = xv.DEFAULT_MIN_MATCHED
    t1_rate = xv.DEFAULT_T1_RATE_THRESHOLD
    min_regimes = xv.DEFAULT_MIN_REGIMES
    min_sessions = xv.DEFAULT_MIN_SESSIONS
    band_ticks = xv.DEFAULT_BAND_TICKS
    timing_tol_secs = xv.DEFAULT_TIMING_TOL_SECS
    coverage_min = xv.DEFAULT_COVERAGE_MIN
    unmatched_live_rate_max = xv.DEFAULT_UNMATCHED_LIVE_RATE_MAX
    uncomputable_rate_max = xv.DEFAULT_UNCOMPUTABLE_RATE_MAX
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


def _clean_pair_at(epoch, i=0):
    return _pair(
        "Buy", "Buy",
        100.0 + i, 101.0 + i,
        100.0 + i, 101.0 + i,
        t_bt=epoch, t_live=epoch,
    )


def _bad_pair_at(epoch, i=0):
    return _pair(
        "Buy", "Buy",
        100.0 + i, 101.0 + i,
        100.0 + i, 106.0 + i,
        t_bt=epoch, t_live=epoch,
    )


def _sessions_from_pairs(day0, pair_fn, count, start_epoch, per_day=5, unmatched_bt=0, unmatched_live=0):
    sessions = []
    for offset in range(0, count, per_day):
        pairs = [
            pair_fn(start_epoch + (offset + i) * 60, offset + i)
            for i in range(min(per_day, count - offset))
        ]
        sessions.append(_session(
            day0 + xv.timedelta(days=len(sessions)),
            pairs,
            [100.0, 100.2, 100.4],
            unmatched_bt=unmatched_bt,
            unmatched_live=unmatched_live,
        ))
    return sessions


def _decide_from_acc(acc, min_sessions=3, staleness_days=None):
    # #1174: the t1_rate tick-band gate was REMOVED — genuine price divergence is now caught by
    # the KEPT median/p95 fill-delta gates. Thread the accumulated fill-delta medians + p95 through
    # so the self-heal degradation tests still exercise a real fidelity gate (they previously relied
    # on the now-removed t1_rate gate).
    return xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"],
        20, 0.90, 1, min_sessions,
        acc["coverage"], 0.10,
        acc["unmatched_live"], 0.50,
        staleness_days,
        median_entry_fill_delta_ticks=acc.get("median_entry_fill_delta_ticks"),
        median_exit_fill_delta_ticks=acc.get("median_exit_fill_delta_ticks"),
        entry_fill_delta_p95_ticks=acc.get("entry_fill_delta_p95_ticks"),
        exit_fill_delta_p95_ticks=acc.get("exit_fill_delta_p95_ticks"),
    )


def test_known_good_replay_validates_t0_zero():
    pairs1 = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.25 + i, 101.25 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.25 + i, 199.25 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs1, [100, 100.2, 100.4, 100.8, 101.0]),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6]),
        _session(xv.date(2026, 1, 3), [], [100, 100]),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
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
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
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
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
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
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
    )
    assert acc["matched"] == 20
    assert status == "execution_verified", reason


# ═══════════════════════════════════════════════════════════════════════════════
# Rolling last-N matched verdict window (issue #589)
# ═══════════════════════════════════════════════════════════════════════════════


def test_rolling_slice_recent_20_pass_older_20_bad_do_not_block():
    old_bad = _sessions_from_pairs(xv.date(2026, 1, 1), _bad_pair_at, 20, 1_767_225_600)
    recent_clean = _sessions_from_pairs(xv.date(2026, 1, 10), _clean_pair_at, 20, 1_768_003_200)
    acc = xv.accumulate_window(old_bad + recent_clean, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["matched"] == 20
    assert acc["t1"] == 20 and acc["t2"] == 0
    assert status == "execution_verified", reason


def test_self_heal_forward_bug_era_t2_falls_out_of_recent_slice():
    bug_era = _sessions_from_pairs(xv.date(2026, 2, 1), _bad_pair_at, 20, 1_769_904_000)
    healed = _sessions_from_pairs(xv.date(2026, 2, 20), _clean_pair_at, 20, 1_771_545_600)
    acc = xv.accumulate_window(bug_era + healed, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["t0"] == 0
    assert acc["t1"] == 20 and acc["t2"] == 0
    assert status == "execution_verified", reason


def test_self_heal_inverse_recent_degradation_fails():
    early_clean = _sessions_from_pairs(xv.date(2026, 3, 1), _clean_pair_at, 20, 1_772_323_200)
    recent_bad = _sessions_from_pairs(xv.date(2026, 3, 20), _bad_pair_at, 20, 1_773_964_800)
    acc = xv.accumulate_window(early_clean + recent_bad, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["matched"] == 20
    assert acc["t1"] == 0 and acc["t2"] == 20
    assert status == "exec_failed", reason


def test_low_frequency_accumulates_20_matched_over_six_weeks_within_staleness_window():
    sessions = []
    start_epoch = 1_775_001_600
    for i in range(20):
        day = xv.date(2026, 4, 1) + xv.timedelta(days=i * 2)
        epoch = start_epoch + i * 2 * 86400
        sessions.append(_session(day, [_clean_pair_at(epoch, i)], [100.0, 100.2, 100.4]))
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert (sessions[-1]["session_date"] - sessions[0]["session_date"]).days > xv.DEFAULT_WINDOW_DAYS
    assert acc["matched"] == 20
    assert acc["sessions"] == 20
    assert status == "execution_verified", reason


def test_staleness_defer_reason_when_recent_window_has_too_few_matches():
    sessions = _sessions_from_pairs(xv.date(2026, 5, 1), _clean_pair_at, 10, 1_777_593_600)
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc, min_sessions=1, staleness_days=90)
    assert status == "verifying"
    assert "below minimum 20 within 90d staleness window" in reason


def test_count_floor_reason_unchanged_without_staleness_context():
    status, reason = xv.decide_execution_verdict(
        0, 10, 0, 10, 1, 3, True, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50,
    )
    assert status == "verifying"
    assert reason == "defer: matched trades 10 below minimum 20"


def test_rolling_slice_deterministic_with_equal_timestamps():
    sessions = [
        _session(xv.date(2026, 6, 1), [_bad_pair_at(1_780_272_000, i) for i in range(5)],
                 [100.0, 100.2, 100.4]),
        *_sessions_from_pairs(xv.date(2026, 6, 2), _clean_pair_at, 20, 1_780_272_000),
    ]
    acc1 = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    acc2 = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    verdict1 = _decide_from_acc(acc1)
    verdict2 = _decide_from_acc(acc2)
    assert acc1 == acc2
    assert verdict1 == verdict2
    assert verdict1[0] == "execution_verified"


def test_bug_era_unmatched_excluded_from_recent_span():
    old_polluted = _sessions_from_pairs(
        xv.date(2026, 7, 1), _bad_pair_at, 20, 1_782_864_000,
        unmatched_bt=500, unmatched_live=500,
    )
    recent_clean = _sessions_from_pairs(xv.date(2026, 7, 20), _clean_pair_at, 20, 1_784_505_600)
    acc = xv.accumulate_window(old_polluted + recent_clean, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["matched"] == 20
    assert acc["unmatched_bt"] == 0
    assert acc["unmatched_live"] == 0
    assert acc["coverage"] == 1.0
    assert status == "execution_verified", reason


def test_span_includes_selected_sessions_unmatched_excludes_earlier():
    # #589 review (code-reviewer #1 / pr-test #1): the span boundary keys off the SELECTED
    # sessions' own session_date (not a UTC-epoch-derived date), so unmatched in the recent
    # span ARE counted while earlier non-selected sessions are excluded — host-tz-independent.
    # Distinct from test_bug_era_unmatched_excluded_*: there recent unmatched were 0; here the
    # recent (incl. the boundary/earliest selected) session carries unmatched that MUST count.
    old_polluted = _sessions_from_pairs(
        xv.date(2026, 8, 1), _bad_pair_at, 20, 1_785_542_400,
        unmatched_bt=999, unmatched_live=999,
    )
    recent_clean = _sessions_from_pairs(
        xv.date(2026, 8, 20), _clean_pair_at, 20, 1_787_184_000,
        unmatched_bt=10, unmatched_live=0,
    )  # 20 over 4 sessions × 10 = 40 in-span unmatched_bt
    acc = xv.accumulate_window(old_polluted + recent_clean, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["matched"] == 20 and acc["t1"] == 20
    # recent unmatched counted (incl. the earliest selected session); old 999s excluded.
    assert acc["unmatched_bt"] == 40, acc["unmatched_bt"]
    assert acc["unmatched_live"] == 0
    assert status == "execution_verified", reason


def test_twenty_matched_low_coverage_defers_not_verifies():
    # #589 review (pr-test #2): the seat-196 case — a seat that REACHES min_matched but whose
    # in-span backtest coverage is below the floor must DEFER (verifying), never verify. Locks
    # that the rolling window did not loosen the fidelity bar by zeroing in-span unmatched.
    recent = _sessions_from_pairs(
        xv.date(2026, 9, 1), _clean_pair_at, 20, 1_788_000_000,
        unmatched_bt=50, unmatched_live=0,
    )  # 4 sessions × 50 = 200 in-span unmatched_bt → coverage = 20/220 ≈ 0.091 < 0.10
    acc = xv.accumulate_window(recent, 4, 0.25, 180, True, min_matched=20)
    status, reason = _decide_from_acc(acc)
    assert acc["matched"] == 20 and acc["t1"] == 20
    assert acc["coverage"] < 0.10, acc["coverage"]
    assert status == "verifying" and "coverage" in reason, reason


def test_malformed_timestamp_pair_in_selected_slice_error_defers():
    # #589 review (pr-test #3): a pair with no finite timestamp sorts oldest (_pair_sort_epoch
    # -> -inf) and, in a sparse (<N) slice, IS selected; classify_trade_tier then DEFERs on the
    # non-finite timestamp, so accumulate_window must error_defer (kept-and-deferred, not
    # silently dropped), never producing a partial verdict.
    malformed = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=None, t_live=None)
    sessions = [
        _session(
            xv.date(2026, 10, 1),
            [_clean_pair_at(1_790_000_000, 0), _clean_pair_at(1_790_000_060, 1), malformed],
            [100.0, 100.2, 100.4],
        )
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    assert acc["error_defer"] is True


def test_basis_corrected_band_not_byte_equality():
    pairs = [
        _pair("Buy", "Buy", 100.0 + i, 101.0 + i, 125.0 + i, 126.0 + i)
        for i in range(20)
    ]
    sessions = [_session(xv.date(2026, 1, 1), pairs, [100, 100.2, 100.4, 100.8, 101.0])]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True, min_matched=20)
    assert acc["t1"] == 20
    assert acc["t2"] == 0


def test_persist_rowcount_two_raises():
    db = _FakeDB(rowcount=2)
    with pytest.raises(RuntimeError):
        xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0, 0, 0.0, "bad", False)


def test_persist_rowcount_one_ok():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 7, 3, 4, 0, 0.0, "bad", False)
    assert len(db.calls) == 1
    assert db.calls[0][1]["s"] == "exec_failed"
    assert "unmatched_bt=:ubt, unmatched_live=:ulive" in db.calls[0][0]
    assert db.calls[0][1]["m"] == 7
    assert db.calls[0][1]["ubt"] == 3
    assert db.calls[0][1]["ulive"] == 4


def test_persist_dry_run_noop():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0, 0, 0.0, "bad", True)
    assert db.calls == []


def test_persist_pending_uses_two_updates_and_no_direct_verify_jump(real_sqlalchemy):
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "pending", "execution_verified", 0, 20, 0, 20, 0, 0, 2, 0.0, "ok", False)
    assert len(db.calls) == 2
    first_stmt, first_params = db.calls[0]
    second_stmt, second_params = db.calls[1]
    assert "execution_status='verifying'" in first_stmt
    assert first_params["sid"] == 123
    assert second_params["s"] == "execution_verified"
    assert not ("execution_status=:s" in first_stmt and first_params.get("s") == "execution_verified")


def test_persist_exec_failed_can_defer_back_to_verifying_for_reverification():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "exec_failed", "verifying", 0, 0, 0, 0, 0, 0, 0, 0.0, "needs more evidence", False)
    assert len(db.calls) == 1
    stmt, params = db.calls[0]
    assert "execution_status=:s" in stmt
    assert params["s"] == "verifying"
    assert params["fr"] == "needs more evidence"


def test_persist_exec_failed_can_remain_exec_failed_after_reverification():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "exec_failed", "exec_failed", 0, 2, 18, 20, 0, 0, 2, -50.0, "still failed", False)
    assert len(db.calls) == 1
    stmt, params = db.calls[0]
    assert "execution_status=:s" in stmt
    assert params["s"] == "exec_failed"
    assert params["fr"] == "still failed"
    assert params["m"] == 20


def test_persist_exec_failed_recovers_to_verified_via_intermediate_verifying():
    # #1173: an exec_failed seat whose recomputed verdict is execution_verified must NOT be written
    # directly (the FT transition guard forbids exec_failed -> execution_verified and rolls the
    # commit back). _persist walks it through the legal intermediate 'verifying' first, then the
    # final 'verifying -> execution_verified' write — two UPDATEs, exactly like the pending path.
    db = _FakeDB(rowcount=1)
    # #1142: 14-arg signature (unmatched_bt/unmatched_live after matched).
    xv._persist(db, 254, "exec_failed", "execution_verified", 0, 20, 0, 20, 0, 0, 3, 0.0, "recovered", False)
    assert len(db.calls) == 2
    first_stmt, first_params = db.calls[0]
    second_stmt, second_params = db.calls[1]
    assert "execution_status='verifying'" in first_stmt
    assert first_params["sid"] == 254
    # the intermediate write is a bare literal 'verifying', NOT a direct verified jump
    assert not ("execution_status=:s" in first_stmt and first_params.get("s") == "execution_verified")
    assert second_params["s"] == "execution_verified"
    assert second_params["fr"] == "recovered"


def test_persist_quarantined_recovers_to_verified_via_intermediate_verifying():
    # #1173: same legal-walk for a quarantined seat whose recomputed verdict is execution_verified
    # (quarantined -> execution_verified is also illegal; quarantined -> verifying is permitted).
    db = _FakeDB(rowcount=1)
    xv._persist(db, 258, "quarantined", "execution_verified", 0, 20, 0, 20, 0, 0, 3, 0.0, "recovered", False)
    assert len(db.calls) == 2
    assert "execution_status='verifying'" in db.calls[0][0]
    assert db.calls[1][1]["s"] == "execution_verified"


def test_persist_exec_failed_to_verifying_stays_single_update():
    # #1173 must NOT change the ordinary exec_failed -> verifying re-verification path (a legal
    # single transition) into two writes — the intermediate step is ONLY for the illegal
    # exec_failed/quarantined -> execution_verified jump.
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "exec_failed", "verifying", 0, 0, 0, 0, 0, 0, 0, 0.0, "needs more", False)
    assert len(db.calls) == 1
    assert db.calls[0][1]["s"] == "verifying"


def test_1142_persist_seat_result_writes_null_unmatched_when_evidence_absent():
    # #1142: a result carrying no computed backtest signal set must persist NULL, not 0.
    # A 0 reads downstream as a VERIFIED zero-opportunity window (expected_counterfactual_signal
    # = false -> no_counterfactual_signal), which would be a fabricated diagnosis.
    class _Dry:
        dry_run = False

    db = _FakeDB(rowcount=1)
    xv.persist_seat_result(db, {
        "id": 123, "status": "exec_failed", "current_status": "verifying",
        "t0": 0, "t1": 0, "t2": 0, "matched": 0, "regimes": 0, "pnl_gap": 0.0,
        "reason": "no evidence",
    }, _Dry())
    params = db.calls[-1][1]
    assert params["ubt"] is None and params["ulive"] is None


def test_1142_persist_seat_result_writes_computed_unmatched_counts():
    class _Dry:
        dry_run = False

    db = _FakeDB(rowcount=1)
    xv.persist_seat_result(db, {
        "id": 123, "status": "exec_failed", "current_status": "verifying",
        "t0": 0, "t1": 0, "t2": 0, "matched": 5, "unmatched_bt": 3, "unmatched_live": 2,
        "regimes": 0, "pnl_gap": 0.0, "reason": "counts",
    }, _Dry())
    params = db.calls[-1][1]
    assert params["ubt"] == 3 and params["ulive"] == 2


def test_defer_failsafe():
    # matched below minimum -> defer
    status, _ = xv.decide_execution_verdict(0, 1, 0, 1, 1, 1, True, 0.0, 20, 0.90, 1, 1)
    assert status == "verifying"
    # #1174: sessions/regimes are no longer gates — exercise a REAL remaining defer gate (coverage).
    # coverage 0.05 < coverage_min 0.10 -> under-execution defer.
    status, _ = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 1, True, 0.0, 20, 0.90, 2, 3,
        coverage=0.05, coverage_min=0.10)
    assert status == "verifying"

    bt, live = _pair("Buy", "Buy", None, 101.0, 100.0, 101.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "DEFER"
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    assert acc["error_defer"] is True


# ═══════════════════════════════════════════════════════════════════════════════
# Verdict-gate calibration (issue #507 then #835): band 4->8, min_regimes 2->1->2 (RESTORED to 2
# by #835/H9 — a single-regime verdict is a winner's-curse hazard), roll record-only, real regime
# bars. Tuned so execution_verified is reachable for genuinely-faithful seats while divergent seats
# still fail/quarantine.
# ═══════════════════════════════════════════════════════════════════════════════


def test_default_calibration_constants():
    # band widened 4->8; regime floor RESTORED to 2 (#835/H9); fidelity rate + matched/session kept.
    assert xv.DEFAULT_BAND_TICKS == 8
    assert xv.DEFAULT_MIN_REGIMES == 2   # #835 (H9): restored 1->2
    assert xv.DEFAULT_T1_RATE_THRESHOLD == 0.90
    assert xv.DEFAULT_MIN_MATCHED == 10
    assert xv.DEFAULT_MATCH_STALENESS_DAYS == 90
    assert xv.DEFAULT_MIN_SESSIONS == 3
    # #835 (H9): the P&L-orthogonal fill-fidelity band defaults to the tick band.
    assert xv.DEFAULT_MAX_FILL_DELTA_TICKS == float(xv.DEFAULT_BAND_TICKS)
    # #1174 (§3c): the fill-delta tail-guard multiplier — calibrated to 4.0x the median band from
    # the §6 dry-run (2.0 was outlier-sensitive at small matched-N).
    assert xv.DEFAULT_FILL_DELTA_TAIL_MULT == 4.0


def test_roll_not_intersected_is_record_only_not_a_gate():
    # The gate that blocked ALL 11 dora-ready seats (no in-window contract roll). roll=False must
    # NOT defer when every other gate passes — it is recorded as bonus-confidence only (#507).
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10,
    )
    assert status == "execution_verified", reason


def test_seat_regime_count_demoted_to_diagnostic_1174():
    # #1174 (§3b): the seat-level regime count is DEMOTED to a diagnostic — it no longer gates at
    # the SEAT level (regime diversity is enforced at the ARCHETYPE layer: pooled_regimes >= 2). A
    # single-regime window (regimes=1) now VERIFIES regardless of the min_regimes floor value, which
    # is kept in the signature but no longer read. Both an explicit floor of 1 AND of 2 verify.
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 1, 3, 0.20, 0.10,
    )
    assert status == "execution_verified", reason
    # Even with min_regimes=2 (the historical default), a single-regime seat no longer defers.
    status2, reason2 = xv.decide_execution_verdict(
        0, 20, 0, 20, 1, 3, True, None, 20, 0.90, 2, 3, 0.20, 0.10,
    )
    assert status2 == "execution_verified", reason2
    # regimes count still rides into the (non-gating) reason string as a diagnostic.
    assert "regimes 1" in reason2


def test_band_widening_4_to_8_reclassifies_borderline_slippage():
    # The core calibration: a ~6-tick residual (basis-corrected) is T2 at band=4 (false-fail of a
    # faithful copy-sim seat) but T1 at band=8 (real copy-slippage). tick=0.25 -> 6 ticks = 1.5.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5010.0 + i, 5000.0 + i, 5011.5 + i) for i in range(20)]
    acc4 = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 4, tick, 180, True, min_matched=20)
    acc8 = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True, min_matched=20)
    assert acc4["t1"] == 0 and acc4["t2"] == 20    # 6t > 4t band -> all T2 (false-fail)
    assert acc8["t1"] == 20 and acc8["t2"] == 0    # 6t <= 8t band -> all T1 (faithful)


def test_band8_still_fails_genuine_exit_divergence():
    # The faithful/divergent separation must survive #1174: a ~12-tick exit divergence (mirrors dora
    # seat 221's 11-37t exits) is caught by the KEPT median fill-delta gate (|median| > band=8) ->
    # exec_failed, not verified. (Pre-#1174 this failed via the removed t1_rate gate; the T2 count
    # is now diagnostic, so the median gate is what must catch it — thread the acc medians through.)
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5010.0 + i, 5000.0 + i, 5013.0 + i) for i in range(20)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True, min_matched=20)
    assert acc["t1"] == 0 and acc["t2"] == 20       # 12t > 8t band -> all T2 (diagnostic under #1174)
    assert abs(acc["median_exit_fill_delta_ticks"]) > 8   # the median gate's input is the real signal
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 1, 1, True, None,
        20, 0.90, 1, 1, acc["coverage"], 0.10,
        median_entry_fill_delta_ticks=acc.get("median_entry_fill_delta_ticks"),
        median_exit_fill_delta_ticks=acc.get("median_exit_fill_delta_ticks"),
        entry_fill_delta_p95_ticks=acc.get("entry_fill_delta_p95_ticks"),
        exit_fill_delta_p95_ticks=acc.get("exit_fill_delta_p95_ticks"),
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


def test_pnl_gap_computed_from_both_sides_not_fabricated():
    # #736: pnl_gap is now ACTIVATED (deps #472/#473 closed). It must be the REAL gap between
    # each side's frame-internal realized P&L (live_net - bt_net), never the old fabricated
    # -sum(bt_profit) with live hardcoded 0 (the original F3 anti-fabrication concern). Here live
    # and BT prices are identical (5 long pairs, +1.00/contract each), so both nets are +5.00 and
    # the gap is exactly 0.0 — a fabricated one-sided number could not produce this.
    pairs = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(5)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [100, 101])], 4, 0.25, 180, True)
    # Exact == (not pytest.approx): values are exactly representable, and approx does
    # isinstance(x, numpy.ndarray) which throws under a sibling's numpy MagicMock-pollution.
    assert acc["live_pnl"] == 5.0
    assert acc["bt_pnl"] == 5.0
    assert acc["pnl_gap"] == 0.0


def test_pnl_gap_none_when_no_scored_pairs():
    # #736: with zero scored pairs (no matched trades) realized P&L is absent, so live_pnl/
    # bt_pnl/pnl_gap stay None (NOT a fabricated 0.0) and decide_execution_verdict skips the
    # pnl gate — the seat defers on the min_matched floor instead.
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [], [100, 101])], 4, 0.25, 180, True)
    assert acc["matched"] == 0
    assert acc["live_pnl"] is None
    assert acc["bt_pnl"] is None
    assert acc["pnl_gap"] is None


def test_pnl_realized_short_direction_and_divergence():
    # #736: realized P&L respects direction (Sell = short = -1) and captures a live-vs-BT gap.
    # Short pair: BT enters 101 exits 100 -> +1.00/contract; live enters 101 exits 100.5 ->
    # +0.50/contract (captured half the modeled edge). One long divergent pair: BT +2.00, live
    # +1.00. Nets: bt = 1.0 + 2.0 = 3.0; live = 0.5 + 1.0 = 1.5; gap = -1.5.
    short_pair = _pair("Sell", "Sell", 101.0, 100.0, 101.0, 100.5)
    long_pair = _pair("Buy", "Buy", 100.0, 102.0, 100.0, 101.0)
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), [short_pair, long_pair], [100, 101])], 4, 0.25, 180, True)
    # Exact == (not pytest.approx, per the numpy-pollution gotcha): all values exact.
    assert acc["bt_pnl"] == 3.0
    assert acc["live_pnl"] == 1.5
    assert acc["pnl_gap"] == -1.5


def test_1174_net_negative_but_faithful_seat_now_verifies():
    # #1174 (§3a): the #736 net-P&L floor gate (#10) is REMOVED — verification answers FIDELITY, not
    # profitability. A net-negative seat that never fatally diverges, trades a faithful count, and
    # whose fill prices match the backtest now VERIFIES. Profitability is decided later, at strategy
    # SELECTION. (This is the whole point of the change — was exec_failed, must now verify.)
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=-12.9, bt_pnl=8.0)
    assert status == "execution_verified", reason
    # live_pnl / bt_pnl are still recorded (non-gating) in the reason string.
    assert "live_pnl -12.9" in reason and "non-gating" in reason


def test_1174_low_edge_capture_but_faithful_seat_now_verifies():
    # #1174 (§3a): the #736 edge-capture fraction gate (#11) is REMOVED — under-capturing the
    # modeled edge is a PERFORMANCE signal, not a fidelity divergence. A faithful seat that captures
    # only 40% of the BT edge (live 4.0 vs BT 10.0) now VERIFIES.
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=4.0, bt_pnl=10.0, fidelity_fraction=0.70)
    assert status == "execution_verified", reason


def test_1174_profitable_high_t2_seat_still_verifies():
    # The keystone case survives #1174: a seat with a poor t1_rate (5/20 = 0.25) and mostly-T2 still
    # VERIFIES (it always should — T1/T2 tier counts are diagnostics now, not a gate). The reason
    # string records the diagnostic t1_rate and marks the P&L/tier metrics as non-gating.
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0, fidelity_fraction=0.70)
    assert status == "execution_verified"
    assert "t1_rate 0.250" in reason and "non-gating" in reason


def test_realized_pnl_gate_verifies_when_bt_edge_nonpositive():
    # #736: when the BT counterfactual modeled NO positive edge (bt_pnl <= 0), a net-positive
    # live seat (past the floor) is faithful-and-profitable — the fraction test is not enforced
    # against a non-existent edge.
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=3.0, bt_pnl=-2.0, fidelity_fraction=0.70)
    assert status == "execution_verified"


def test_realized_pnl_gate_t0_still_quarantines_before_pnl():
    # #736: a fatal T0 divergence quarantines BEFORE the pnl gate — a profitable-but-divergent
    # seat never rides through on economics. "a T0 never rides through" is unwaived.
    status, reason = xv.decide_execution_verdict(
        1, 19, 0, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=100.0, bt_pnl=10.0)
    assert status == "quarantined"


def test_1174_t1_rate_gate_removed_low_t1_rate_now_verifies():
    # #1174 (§3a): the legacy t1_rate tick-band gate is REMOVED along with the P&L gate. With no
    # realized P&L supplied and a low t1_rate (5/20 = 0.25), a seat that never fatally diverges and
    # trades a faithful count now VERIFIES — the T1/T2 tier ratio is a diagnostic, not a fidelity
    # gate. Fidelity is measured by T0 + trade-count + fill-delta (median/p95), none of which trip
    # here. (Pre-#1174 this exec_failed on the t1_rate threshold.)
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 1, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50)
    assert status == "execution_verified", reason
    assert "t1_rate 0.250" in reason and "non-gating" in reason


# ═══════════════════════════════════════════════════════════════════════════════
# P&L-ORTHOGONAL execution-fidelity gate (issue #835, H9 — winner's curse at the L2 gate)
# ═══════════════════════════════════════════════════════════════════════════════
#
# The #736 realized-P&L gate is not a fidelity gate: net P&L is dominated by the market move, so a
# seat with systematically sloppy fills verifies on a favorable streak and regresses live. #835
# re-adds a P&L-orthogonal gate on the MEDIAN SIGNED per-leg fill delta (ticks, basis-corrected):
# a consistently adverse fill CENTER fails even when net P&L clears the floor/fraction, while
# symmetric copy-lag NOISE cancels in the median (so the #718/#736 noisy-but-faithful class stays
# passing). Both must pass: economics AND fill faithfulness.


def test_fill_fidelity_gate_fails_consistent_adverse_drift_despite_profit():
    # The keystone H9 case: a NET-PROFITABLE seat (live 9 vs BT 10 = 90% capture, clears the #736
    # floor + 0.70 fraction) whose EXIT fills drift consistently adverse (median +12 ticks) STILL
    # exec_fails on the P&L-orthogonal fidelity gate — the winner's curse the P&L gate alone passes.
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, True, None, 20, 0.90, 2, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0, fidelity_fraction=0.70,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=12.0,
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "adverse fill drift" in reason and "exit" in reason


def test_fill_fidelity_gate_passes_unbiased_noisy_seat():
    # #835 must NOT re-break #736: a seat with poor t1_rate (5/20, mostly T2 from wide per-trade
    # slippage) but an UNBIASED center (median deltas ~0, symmetric copy-lag noise) still verifies.
    # The median cancels the noise the old magnitude/rate gate wrongly failed (the 15m archetype).
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 2, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0, fidelity_fraction=0.70,
        median_entry_fill_delta_ticks=0.5, median_exit_fill_delta_ticks=-1.0,
        max_fill_delta_ticks=8.0)
    assert status == "execution_verified", reason


def test_fill_fidelity_gate_fails_favorable_drift_beyond_band():
    # A median that drifts FAVORABLE beyond the band (live fills systematically BETTER than modeled)
    # is equally suspect — a sim/live price-frame or data anomaly, not real edge — and fails (±band).
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, True, None, 20, 0.90, 2, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0,
        median_entry_fill_delta_ticks=-11.0, median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "entry" in reason


def test_fill_fidelity_gate_skipped_when_medians_absent():
    # Medians None (no scored pairs / legacy positional callers) -> gate skipped, P&L path
    # unchanged. Keeps the pre-#835 positional API byte-compatible (never a false pass on absence).
    status, reason = xv.decide_execution_verdict(
        0, 5, 15, 20, 2, 3, True, None, 20, 0.90, 2, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0, fidelity_fraction=0.70)
    assert status == "execution_verified", reason


def test_fill_fidelity_gate_does_not_override_t0_quarantine():
    # A fatal T0 quarantines BEFORE the fidelity gate — "a T0 never rides through" is unwaived even
    # when a massive fill drift is also present.
    status, _ = xv.decide_execution_verdict(
        1, 19, 0, 20, 2, 3, True, None, 20, 0.90, 2, 3,
        coverage=1.0, coverage_min=0.10, unmatched_live=0, unmatched_live_rate_max=0.50,
        live_pnl=9.0, bt_pnl=10.0,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=99.0,
        max_fill_delta_ticks=8.0)
    assert status == "quarantined"


def test_accumulate_window_computes_adverse_fill_deltas_and_gate_fails():
    # End-to-end: a long seat with exact entries but exits 12 ticks ADVERSE (live sells 3.0 below
    # the modeled exit). accumulate_window produces median entry 0 / exit +12 ticks; net P&L clears
    # the #736 gate (live 17 vs BT 20 = 85%) but the fidelity gate exec_fails it.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5017.0 + i) for i in range(20)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True, min_matched=20)
    assert acc["median_entry_fill_delta_ticks"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 12.0   # (5020 - 5017) / 0.25 = 12 ticks adverse
    assert acc["live_pnl"] == 340.0 and acc["bt_pnl"] == 400.0   # 85% capture, clears 0.70 fraction
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 2, 3, acc["roll_intersected"], acc["pnl_gap"],
        20, 0.90, 1, 3, acc["coverage"], 0.10, acc["unmatched_live"], 0.50, None, 0, 1.0,
        live_pnl=acc["live_pnl"], bt_pnl=acc["bt_pnl"],
        median_entry_fill_delta_ticks=acc["median_entry_fill_delta_ticks"],
        median_exit_fill_delta_ticks=acc["median_exit_fill_delta_ticks"],
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "adverse fill drift" in reason


def test_accumulate_window_unbiased_seat_passes_fidelity_gate():
    # The faithful comparison: exits only 2 ticks adverse (within the 8-tick band) -> median exit
    # delta 2.0, all T1, verifies. Proves the gate separates faithful from divergent end-to-end.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5019.5 + i) for i in range(20)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True, min_matched=20)
    assert acc["median_entry_fill_delta_ticks"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 2.0    # (5020 - 5019.5) / 0.25 = 2 ticks
    assert acc["t1"] == 20 and acc["t2"] == 0
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 2, 3, acc["roll_intersected"], acc["pnl_gap"],
        20, 0.90, 1, 3, acc["coverage"], 0.10, acc["unmatched_live"], 0.50, None, 0, 1.0,
        live_pnl=acc["live_pnl"], bt_pnl=acc["bt_pnl"],
        median_entry_fill_delta_ticks=acc["median_entry_fill_delta_ticks"],
        median_exit_fill_delta_ticks=acc["median_exit_fill_delta_ticks"],
        max_fill_delta_ticks=8.0)
    assert status == "execution_verified", reason


def test_1168_lag_inflated_clean_entry_no_longer_false_fails():
    # #1168: a raw-CLEAN entry (live filled at the BT idealized price -> raw delta 0.0t) must NOT
    # be exec_failed by the lag model alone. On a trending bar the lag adjustment subtracts the
    # market's move, fabricating a large FAVORABLE entry delta (seats 255/256/257: raw ~0.0t
    # inflated to -14..-29t) that the symmetric abs(median)>band gate then fails. The two-model
    # min (mirroring the exit leg) scores the pair against whichever reference it matches better,
    # so the raw-clean entry wins and the favorable, profitable seat verifies.
    tick = 0.25
    # +3.0 price move over the fill lag => lag-only long entry delta = -3.0/0.25 = -12 ticks
    # (favorable, beyond the 8-tick band). Raw entry delta is 0 (live entry == BT idealized entry).
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5020.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20, lag_price_move_fn=lambda _a, _b: 3.0)
    assert acc["median_entry_fill_delta_ticks_raw"] == 0.0
    # #1247 SUPERSEDES the gated half of this test. The min(|raw|,|adj|) mixture #1168 shipped is
    # not order-safe (the median of per-pair minima is bounded by NEITHER single-model median),
    # so #1247 removed it from both legs and applies the lag model with the MEASURED lag. On this
    # fixture the observed lag is a real 3s with a real +3.0 move, so the gated entry median is
    # now the lag-adjusted -12.0t — i.e. this fixture's seat exec_fails again under the default
    # path. That re-exposure of the #1168 false-fail class is a KNOWN, deliberate consequence of
    # #1247 and is called out on the PR; it is NOT silently accepted here. #1168's protection is
    # still pinned below on the rollback lever, so a regression in the legacy path is caught.
    assert acc["median_entry_fill_delta_ticks"] == -12.0
    assert acc["median_exit_fill_delta_ticks"] == 0.0
    # Pre-#1247 behaviour, byte-for-byte, on the rollback lever (--no-evidence-based-fill-model).
    acc_legacy = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20, lag_price_move_fn=lambda _a, _b: 3.0, evidence_based=False)
    assert acc_legacy["median_entry_fill_delta_ticks"] == 0.0
    assert acc_legacy["median_exit_fill_delta_ticks"] == 0.0
    acc = acc_legacy
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 2, 3, acc["roll_intersected"], acc["pnl_gap"],
        20, 0.90, 1, 3, acc["coverage"], 0.10, acc["unmatched_live"], 0.50, None, 0, 1.0,
        live_pnl=acc["live_pnl"], bt_pnl=acc["bt_pnl"],
        median_entry_fill_delta_ticks=acc["median_entry_fill_delta_ticks"],
        median_exit_fill_delta_ticks=acc["median_exit_fill_delta_ticks"],
        max_fill_delta_ticks=8.0)
    assert status == "execution_verified", reason


def test_1168_no_lag_path_byte_identical_and_exit_gate_unaffected():
    # #1168 guard: the entry two-model min must not (a) diverge from prior behavior when there is
    # no lag data, nor (b) leak into the exit leg. With lag_price_move_fn absent, _adj_move==0.0 so
    # the lag-adjusted entry == raw entry and min() returns the shared value — byte-identical to the
    # pre-#1168 entry path. Meanwhile a genuine adverse EXIT (live sells 3.0 below the modeled exit,
    # a per-leg divergence that survives basis) still exec_fails: the entry change leaves the exit
    # fidelity gate — the leg that carries the real signal — untouched.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5017.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20)  # no lag_price_move_fn -> _adj_move 0.0, both entry models coincide
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 12.0         # (5020 - 5017) / 0.25, adverse
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], 2, 3, acc["roll_intersected"], acc["pnl_gap"],
        20, 0.90, 1, 3, acc["coverage"], 0.10, acc["unmatched_live"], 0.50, None, 0, 1.0,
        live_pnl=acc["live_pnl"], bt_pnl=acc["bt_pnl"],
        median_entry_fill_delta_ticks=acc["median_entry_fill_delta_ticks"],
        median_exit_fill_delta_ticks=acc["median_exit_fill_delta_ticks"],
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "exit" in reason and "adverse fill drift" in reason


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


def _load_default_seats_sql(include_failed=False):
    """Capture the default (all-seats) SQL string _load_seats emits."""
    import re

    # Pollution immunity: a sibling mocks sqlalchemy in sys.modules, which would make
    # `from sqlalchemy import text` return a MagicMock and corrupt the captured SQL string
    # under suite collection. Restore the real module before emitting the query.
    _restore_real("sqlalchemy")

    class _Args0:
        strategy_id = None
        limit = None
    _Args0.include_failed = include_failed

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
    assert "exec_failed" not in sql, f"default cohort must not reprocess failed seats without flag: {sql}"


def test_load_seats_include_failed_reverifies_exec_failed_only():
    sql = _load_default_seats_sql(include_failed=True).lower()
    assert "ls.execution_status in ('pending','verifying','exec_failed')" in sql, sql
    assert "quarantined" not in sql, f"--include-failed must not pull quarantined seats: {sql}"
    assert "ls.execution_status != 'grandfathered'" in sql, sql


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


def test_load_seats_strategy_id_path_unchanged(real_sqlalchemy):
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


def test_load_seats_filters_disabled_bench_seats():
    # #513: the default cohort must restrict to enabled bench seats. A disabled bench
    # seat is not a promotion candidate, so scoring it is wasted work that ~3x'd the
    # runtime on dora (158 pending/verifying bench seats, only ~48 enabled). The filter
    # mirrors the funnel's enabled cohort (ft_funnel.py: ls.is_enabled = true).
    sql = _load_default_seats_sql().lower()
    assert "ls.is_enabled = true" in sql, f"default cohort must scope to enabled seats: {sql}"


def test_load_seats_strategy_id_path_has_no_is_enabled_filter(real_sqlalchemy):
    # #513 anti-regression: a targeted --strategy-id re-score must verify exactly the
    # named seat regardless of its is_enabled state (an operator re-scoring a disabled
    # seat on purpose), so the explicit path must NOT inherit the cohort is_enabled gate.
    # real_sqlalchemy keeps this negative assert honest — without it a MagicMock'd SQL
    # string would pass the "is_enabled not in sql" check spuriously under collection.
    class _ArgsSid:
        strategy_id = 7
        limit = None

    db = _FakeDB(rowcount=0)
    xv._load_seats(db, _ArgsSid())
    sql = " ".join(db.calls[0][0].split()).lower()
    assert "is_enabled" not in sql, f"--strategy-id path must not gain the is_enabled gate: {sql}"


def test_load_historical_seats_includes_bench_live_with_usable_fills_and_excludes_tests(real_sqlalchemy):
    class _ArgsHist:
        limit = None
        match_staleness_days = 90

    db = _FakeDB(rowcount=0)
    xv._load_historical_seats(db, _ArgsHist())
    sql = " ".join(db.calls[0][0].split()).lower()
    assert "ls.role in ('bench','live')" in sql, sql
    assert "coalesce(ls.role, '') <> 'test'" in sql, sql
    assert "from live_positions lp" in sql and "join nt_executions ne" in sql, sql
    assert "coalesce(ne.classification, '') <> 'pre_session_test'" in sql, sql
    assert (
        "and (ls.execution_evidence_reset_at is null "
        "or lp.opened_at >= ls.execution_evidence_reset_at)"
    ) in sql, sql
    assert "ls.is_enabled = true" not in sql, "historical mode must include disabled rows with fills"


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
# Skip paired-uncomputable + unscorable-rate gate (issue #690 / #704 step 2)
# ═══════════════════════════════════════════════════════════════════════════════
#
# The old `any(uncomputable) -> defer` short-circuit stranded 35 bench seats: a seat whose
# live session overlaps the nightly link-roundtrip -> exec-verify batch window always has
# late-session single-leg round-trips at scoring time (the opposite leg links on the NEXT
# night's run), so one transient uncomputable round-trip deferred a seat with 40+ computable
# ones. The fix KEEPS uncomputable round-trips through pairing so an UNPAIRED one still feeds
# unmatched_live (the #507 overtrading guard — Forge CRITICAL: a pre-pairing filter would erase
# that signal). A PAIRED uncomputable round-trip is BT-sanctioned but unverifiable: accumulate_
# window excludes it from the scored `matched` set (matched_unscorable) WITHOUT error-deferring,
# and decide_execution_verdict DEFERS a seat whose paired trades are MOSTLY unscorable.


def _uncomputable_pair(action="Buy", t_bt=0.0, t_live=0.0):
    """A pair whose LIVE side is single-leg/uncomputable (entry XOR exit price None)."""
    bt_trade, live_trade = _pair(action, action, 100.0, 101.0, None, None, t_bt=t_bt, t_live=t_live)
    live_trade["uncomputable"] = True
    return bt_trade, live_trade


def test_accumulate_excludes_uncomputable_paired_from_matched_no_error_defer():
    # A clean computable pair + a paired-but-uncomputable pair. The uncomputable one is EXCLUDED
    # from `matched` (cannot tier-classify) and counted as matched_unscorable — NOT error-deferred
    # (the old `tier == DEFER -> return error_defer` would have killed the whole seat here).
    # min_matched=2 so the recent-N window spans BOTH pairs (needed=1 would select only the newest).
    clean = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0)
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), [clean, _uncomputable_pair()], [100, 101])],
        4, 0.25, 180, True, min_matched=2)
    assert acc["error_defer"] is False, acc
    assert acc["matched"] == 1
    assert acc["matched_unscorable"] == 1
    assert acc["t0"] == 0


def test_accumulate_only_uncomputable_paired_counts_not_errors():
    # A seat whose only paired round-trip is single-leg: matched=0 (defers downstream on
    # min_matched), matched_unscorable=1, and NO error_defer (benign, not a systemic error).
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), [_uncomputable_pair()], [100, 101])],
        4, 0.25, 180, True, min_matched=1)
    assert acc["error_defer"] is False, acc
    assert acc["matched"] == 0
    assert acc["matched_unscorable"] == 1


def test_unscorable_count_is_windowed_not_full_load():
    # Forge HIGH regression: matched_unscorable must count only the SELECTED recent-N window, NOT
    # the full load — else stale clean history dilutes a CURRENT linkage gap (numerator/denominator
    # window mismatch). Pool (by live open epoch): 3 OLD uncomputable (t=1,2,3) + 1 recent
    # computable (t=100) + 1 recent uncomputable (t=101). needed=2 -> window = 2 newest =
    # {t=100 computable, t=101 uncomputable}. So matched_unscorable must be 1 (windowed), NOT 4.
    old_u = [_uncomputable_pair(t_bt=i, t_live=i) for i in (1, 2, 3)]
    recent_c = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=100, t_live=100)
    recent_u = _uncomputable_pair(t_bt=101, t_live=101)
    sess = _session(xv.date(2026, 1, 1), old_u + [recent_c, recent_u], [100, 101])
    acc = xv.accumulate_window([sess], 4, 0.25, 180, True, min_matched=2)
    assert acc["matched"] == 1, acc            # only the recent computable pair is in the window
    assert acc["matched_unscorable"] == 1, acc  # only the recent uncomputable pair (NOT all 4)
    assert acc["error_defer"] is False, acc


def test_build_session_pairs_threads_uncomputable_flag_true():
    # The single-leg flag must reach the pair's live_trade so accumulate_window can exclude it.
    bt_entries = [{"time": 0.0, "action": "Buy"}]
    bt_trades = [{"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0}]
    live_trades = [{"opened_at": 5.0, "action": "Buy", "size": 1,
                    "entry_price": 100.2, "exit_price": None, "uncomputable": True}]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0}, {0})
    assert len(pairs) == 1
    assert pairs[0]["live_trade"]["uncomputable"] is True


def test_build_session_pairs_uncomputable_defaults_false():
    bt_entries = [{"time": 0.0, "action": "Buy"}]
    bt_trades = [{"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0}]
    live_trades = [{"opened_at": 5.0, "action": "Buy", "size": 1, "entry_price": 100.2, "exit_price": 101.2}]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0}, {0})
    assert pairs[0]["live_trade"]["uncomputable"] is False


def _decide(matched, matched_unscorable, cap=0.50):
    # t0=0, t1==matched (clean), regimes/sessions satisfied, no coverage/overtrading gate.
    return xv.decide_execution_verdict(
        0, matched, 0, matched, 1, 3, True, None,
        1, 0.90, 1, 1, 1.0, 0.0, 0, 1.0, None,
        matched_unscorable, cap)


def test_1174_unscorable_rate_demoted_no_longer_defers():
    # #1174 (§3b): the unscorable-paired rate (#7) is DEMOTED to a diagnostic — it is a sample-
    # QUALITY signal, not a live-vs-BT divergence, so it no longer gates. A seat that is mostly
    # unscorable (15 of 20, rate 0.75) but otherwise faithful now VERIFIES (was: verifying/defer).
    status, reason = _decide(matched=5, matched_unscorable=15)
    assert status == "execution_verified", reason


def test_decide_unscorable_rate_under_cap_verifies():
    # 5 of 20 unscorable (rate 0.25 <= 0.50): not gated -> proceeds to the clean T1-rate verdict.
    status, reason = _decide(matched=15, matched_unscorable=5)
    assert status == "execution_verified", reason


def test_decide_unscorable_rate_boundary_inclusive_passes():
    # rate exactly == cap is NOT > cap -> proceeds (10 of 20 == 0.50).
    status, reason = _decide(matched=10, matched_unscorable=10)
    assert status == "execution_verified", reason


def test_decide_unscorable_gate_denominator_is_paired_not_raw_load():
    # Forge HIGH: the denominator is matched + matched_unscorable (the seat's PAIRED trades in the
    # scored window), NOT a raw 90d load. matched_unscorable=0 -> rate 0 regardless of how many
    # uncomputable round-trips were loaded but never paired (those are unmatched_live, handled by
    # the #507 gate). So a clean seat with zero paired-unscorable never trips this gate.
    status, reason = _decide(matched=20, matched_unscorable=0)
    assert status == "execution_verified", reason


def test_decide_real_t0_still_quarantines_over_unscorable_gate():
    # A real per-trade T0 quarantines BEFORE the unscorable defer — "a T0 never rides through",
    # even when paired-unscorable trades also exist.
    status, reason = xv.decide_execution_verdict(
        2, 5, 0, 7, 1, 3, True, None,
        1, 0.90, 1, 1, 1.0, 0.0, 0, 1.0, None,
        20, 0.50)
    assert status == "quarantined", reason


def test_default_uncomputable_rate_max_constant():
    assert xv.DEFAULT_UNCOMPUTABLE_RATE_MAX == 0.50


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


def test_load_roundtrips_uses_fill_times_and_quantity_weighted_split_legs():
    # lp timestamps can be stale; nt_executions is the source of truth for both timestamps
    # and prices. Two fills per leg reconcile exactly to the two-contract position.
    stale_open = xv.datetime(2026, 6, 1, 9, 0)
    stale_close = xv.datetime(2026, 6, 1, 9, 1)
    entry_early = xv.datetime(2026, 6, 3, 16, 51, 5)
    entry_late = xv.datetime(2026, 6, 3, 16, 52, 5)
    exit_early = xv.datetime(2026, 6, 3, 16, 53, 5)
    exit_late = xv.datetime(2026, 6, 3, 16, 54, 5)
    rows = [
        _fill(3158, 2, stale_open, stale_close, "Long", 100.0, qty=1),
        _fill(3158, 2, stale_open, stale_close, "Long", 102.0, qty=1),
        _fill(3158, 2, stale_open, stale_close, "Short", 103.0, qty=1),
        _fill(3158, 2, stale_open, stale_close, "Short", 105.0, qty=1),
    ]
    for row, nt_time in zip(rows, [entry_late, entry_early, exit_late, exit_early]):
        row["nt_time"] = nt_time

    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    t = trades[0]
    assert t["uncomputable"] is False, t
    assert t["entry_price"] == 101.0
    assert t["exit_price"] == 104.0
    assert t["opened_at"] == entry_early
    assert t["closed_at"] == exit_late


def test_load_roundtrips_overfilled_leg_is_uncomputable():
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, 2, o, c, "Long", 100.0, qty=2),
        _fill(3158, 2, o, c, "Short", 101.0, qty=3),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert trades[0]["uncomputable"] is True
    assert trades[0]["exit_price"] is None


def test_load_roundtrips_underfilled_leg_is_uncomputable():
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, 2, o, c, "Long", 100.0, qty=1),
        _fill(3158, 2, o, c, "Short", 101.0, qty=2),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert trades[0]["uncomputable"] is True
    assert trades[0]["entry_price"] is None


# ═══════════════════════════════════════════════════════════════════════════════
# Cross-seat fill lookup (issue #666)
# ═══════════════════════════════════════════════════════════════════════════════
#
# A freshly enrolled bench seat sees only its own sparse fills and can't reach
# min_matched, even when a live sibling runs the IDENTICAL winner_id (same strategy +
# instrument, same account-agnostic executor path). --cross-seat-fills unions fills
# across all enabled seats sharing the winner_id so the bench seat inherits the live
# sibling's full history. The one account-specific axis — contract size — is preserved
# per source seat so a sibling correctly trading ITS configured size is not false-T0'd.


class _ParamAwareDB:
    """Fake DB that branches on the SELECT params, NOT the SQL string.

    A sibling test mocks sqlalchemy at import time, so str(stmt) can be a MagicMock under
    cross-file collection (see test_verify_seat_no_ground_truth_short_circuits_before_backtest).
    The params dict is pollution-immune. `winner_id` is present iff the loader took the
    cross-seat branch; we return the shared rowset only then.
    """

    def __init__(self, cross_seat_rows):
        self._cross_seat_rows = cross_seat_rows
        self.calls = []

    def execute(self, stmt, params=None):
        params = params or {}
        self.calls.append(params)
        if "winner_id" in params:
            return _FakeResult(rows=self._cross_seat_rows)
        return _FakeResult(rows=[])  # single-seat path: this bench seat has no own fills


def _fill_cs(position_id, position_quantity, opened_at, closed_at, side, price,
             source_contract_size, qty=1):
    row = _fill(position_id, position_quantity, opened_at, closed_at, side, price, qty)
    row["source_contract_size"] = source_contract_size
    return row


def test_cross_seat_off_uses_single_seat_query_no_winner_param():
    # Default path: no winner_id in params, no expected_size on the round-trip (-> classify
    # falls back to bt_trade["size"], byte-identical to pre-#666).
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [_fill(3158, 1, o, c, "Long", 100.0), _fill(3158, 1, o, c, "Short", 101.0)]
    db = _ParamAwareDB(cross_seat_rows=rows)
    trades = xv._load_live_roundtrips(db, 7, xv.date(2026, 6, 1))  # cross_seat defaults False
    assert db.calls[0].get("sid") == 7
    assert "winner_id" not in db.calls[0]
    assert trades == []  # single-seat fake returns no own fills


def test_cross_seat_on_issues_winner_keyed_query_and_inherits_sibling_fills():
    # AC#1/#2/#4: with cross_seat=True the loader queries by winner_id and the bench seat
    # (which has no own fills) inherits the sibling's shared fill history.
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    sibling_rows = [
        _fill_cs(900, 1, o, c, "Long", 100.0, source_contract_size=2),
        _fill_cs(900, 1, o, c, "Short", 101.0, source_contract_size=2),
    ]
    db = _ParamAwareDB(cross_seat_rows=sibling_rows)
    trades = xv._load_live_roundtrips(
        db, 7, xv.date(2026, 6, 1), winner_id="W-uuid", cross_seat=True
    )
    assert db.calls[0].get("sid") == 7
    assert db.calls[0].get("winner_id") == "W-uuid"
    assert len(trades) == 1, trades
    t = trades[0]
    assert t["uncomputable"] is False
    # AC#3: source seat's contract_size flows into expected_size for per-seat size fidelity.
    assert t["expected_size"] == 2, t


def test_cross_seat_size_fidelity_scored_against_source_seat_not_current():
    # AC#3 (the #487 mass-quarantine guard): a sibling running contract_size=2 traded size 2.
    # The current bench seat's BT counterfactual is unit size (bt size=1). WITHOUT per-source
    # expected_size this is a size mismatch -> T0 -> false quarantine of every cross-seat trade.
    # With expected_size=2 it correctly classifies as a faithful (T1) pair.
    bt = {"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0}
    live_ok = {"action": "Buy", "size": 2, "expected_size": 2,
               "entry_price": 100.0, "exit_price": 101.0, "opened_at_s": 0.0}
    assert xv.classify_trade_tier(bt, live_ok, 8, 0.25, 0.0, 180) == "T1"

    # A sibling that traded the WRONG size for ITS OWN config still trips T0 — guard preserved.
    live_bad = {"action": "Buy", "size": 3, "expected_size": 2,
                "entry_price": 100.0, "exit_price": 101.0, "opened_at_s": 0.0}
    assert xv.classify_trade_tier(bt, live_bad, 8, 0.25, 0.0, 180) == "T0"

    # No expected_size (single-seat path) -> falls back to bt size; size 2 vs bt 1 -> T0 (unchanged).
    live_legacy = {"action": "Buy", "size": 2,
                   "entry_price": 100.0, "exit_price": 101.0, "opened_at_s": 0.0}
    assert xv.classify_trade_tier(bt, live_legacy, 8, 0.25, 0.0, 180) == "T0"


def test_build_session_pairs_threads_expected_size():
    # The pairer rebuilds the live_trade dict downstream; expected_size must survive to classify.
    bt_entries = [{"time": 0.0, "action": "Buy"}]
    bt_trades = [{"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0,
                  "entry_time_s": 0.0}]
    live_trades = [{"action": "Buy", "size": 2, "expected_size": 2, "entry_price": 100.0,
                    "exit_price": 101.0, "opened_at": xv.datetime(2026, 6, 3, 16, 51, 5)}]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0}, {0})
    assert len(pairs) == 1
    assert pairs[0]["live_trade"]["expected_size"] == 2


def test_cross_seat_scores_full_window_no_t0_displacement():
    # Forge CRITICAL #1: under cross-seat pooling a CURRENT seat's own old T0 must not be
    # displaced out of the recent-N scored slice by newer (sibling) T1 fills. An OLD wrong-action
    # T0 + 25 newer clean T1s, min_matched=20:
    #   single-seat -> recent-20 are all clean -> t0=0 (the #589 self-heal, preserved)
    #   cross-seat  -> FULL window scored -> the old T0 is fatal (t0=1)
    old_t0 = _pair("Buy", "Sell", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=0.0)  # action mismatch -> T0
    clean = [_clean_pair_at(1000.0 + i * 60, i) for i in range(25)]
    sessions = [
        _session(xv.date(2026, 1, 1), [old_t0], [100, 100.2, 100.4]),
        _session(xv.date(2026, 1, 2), clean, [100, 100.2, 100.4]),
    ]
    acc_single = xv.accumulate_window(sessions, 8, 0.25, 180, True, min_matched=20)
    assert acc_single["t0"] == 0, acc_single
    acc_cross = xv.accumulate_window(sessions, 8, 0.25, 180, True, min_matched=20, cross_seat=True)
    assert acc_cross["t0"] == 1, acc_cross
    # And the cross-seat verdict quarantines on that fatal T0 rather than verifying.
    status, _ = _decide_from_acc(acc_cross, min_sessions=1)
    assert status == "quarantined", acc_cross


def test_cross_seat_query_passes_session_identity_params():
    # Forge CRITICAL #2: the winner-union must be restricted to session-identical siblings, so the
    # current seat's session columns are passed as bind params (cur_ss/cur_se/cur_td).
    db = _ParamAwareDB(cross_seat_rows=[])
    xv._load_live_roundtrips(
        db, 7, xv.date(2026, 6, 1), winner_id="W", cross_seat=True,
        session_start="09:30:00", session_end="16:00:00", trading_days="Mon,Tue,Wed,Thu,Fri",
    )
    p = db.calls[0]
    assert p.get("winner_id") == "W"
    assert p.get("cur_ss") == "09:30:00"
    assert p.get("cur_se") == "16:00:00"
    assert p.get("cur_td") == "Mon,Tue,Wed,Thu,Fri"


def test_cross_seat_with_null_winner_falls_back_to_single_seat_flooring():
    # In-house MED: --cross-seat-fills ON but winner_id NULL must NOT run un-floored down the
    # single-seat loader branch (which applies no reset-epoch floor). _load_roundtrips_for_seat
    # gates un-flooring on winner_id is not None (mirroring the loader's branch), so it falls back
    # to single-seat: window FLOORED at the seat's reset epoch, and a single-seat query (no winner_id).
    class _ArgsCross(_ArgsDry):
        cross_seat_fills = True
    db = _ParamAwareDB(cross_seat_rows=[])
    reset = xv.datetime(2026, 6, 10)
    base = xv.date(2026, 3, 1)
    ws, _ = xv._load_roundtrips_for_seat(
        db, 7, None, reset, base, _ArgsCross(),
        seat={"session_start": None, "session_end": None, "trading_days": None},
    )
    assert ws == xv.date(2026, 6, 10), ws          # floored at reset, not the un-floored base
    assert "winner_id" not in db.calls[0]           # single-seat query, not the winner-union
    assert db.calls[0].get("sid") == 7


def test_historical_single_seat_roundtrip_loader_filters_after_precise_reset(real_sqlalchemy):
    class _ArgsHist(_ArgsDry):
        historical_rescore = True
        cross_seat_fills = False

    db = _FakeDB(rowcount=0)
    reset = xv.datetime(2026, 6, 10, 14, 37, 12)
    base = xv.date(2026, 3, 1)
    ws, roundtrips = xv._load_roundtrips_for_seat(
        db, 7, "winner-a", reset, base, _ArgsHist(),
        seat={"session_start": None, "session_end": None, "trading_days": None},
    )

    sql = " ".join(db.calls[0][0].split()).lower()
    params = db.calls[0][1]
    assert ws == xv.date(2026, 6, 10), ws
    assert roundtrips == []
    assert "and (:reset_after is null or lp.opened_at >= :reset_after)" in sql, sql
    assert params["reset_after"] is reset
    assert params["start"] == xv.date(2026, 6, 10)
    assert "winner_id" not in params


def test_normal_single_seat_roundtrip_loader_does_not_require_reset_after(real_sqlalchemy):
    class _ArgsNormal(_ArgsDry):
        historical_rescore = False
        cross_seat_fills = False

    db = _FakeDB(rowcount=0)
    reset = xv.datetime(2026, 6, 10, 14, 37, 12)
    base = xv.date(2026, 3, 1)
    ws, _ = xv._load_roundtrips_for_seat(
        db, 7, "winner-a", reset, base, _ArgsNormal(),
        seat={"session_start": None, "session_end": None, "trading_days": None},
    )

    sql = " ".join(db.calls[0][0].split()).lower()
    params = db.calls[0][1]
    assert ws == xv.date(2026, 6, 10), ws
    assert "and (:reset_after is null or lp.opened_at >= :reset_after)" in sql, sql
    assert params["reset_after"] is None
    assert params["start"] == xv.date(2026, 6, 10)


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
        _map_bt_to_live=lambda be, lt, tol, expected_lag_secs=0.0: ({0}, {0}, set(), set()),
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
                        lambda inst, sds, ks=None: {sd: [5000.0, 5001.0, 5002.0] for sd in sds})
    captured = {}
    real_decide = xv.decide_execution_verdict

    def spy(*a, **k):
        captured["a"] = a
        return real_decide(*a, **k)

    monkeypatch.setattr(xv, "decide_execution_verdict", spy)
    xv.verify_seat(_computable_roundtrip_db(), _seat(contract_size=1), _ArgsDry(), slippage_eta=0.0)
    a = captured["a"]
    assert len(a) == 19, a
    # idx 12 coverage, 13 coverage_min, 14 unmatched_live, 15 unmatched_live_rate_max
    assert a[12] == 1.0                                  # matched/(matched+unmatched_bt)=1/1
    assert a[13] == xv.DEFAULT_COVERAGE_MIN
    assert a[14] == 0                                    # no unmatched live in this fixture
    assert a[15] == xv.DEFAULT_UNMATCHED_LIVE_RATE_MAX
    assert a[16] == xv.DEFAULT_MATCH_STALENESS_DAYS
    # idx 17 matched_unscorable, 18 uncomputable_rate_max (#690) — a dropped/transposed arg would
    # silently disable the unscorable-paired gate while every other test stays green.
    assert a[17] == 0                                    # one clean computable pair, none unscorable
    assert a[18] == xv.DEFAULT_UNCOMPUTABLE_RATE_MAX


def test_verify_seat_total_regime_blackout_defers_is_error_defer(monkeypatch, real_pandas):
    # F2: computable roundtrips + a real backtest, but _load_session_closes returns {} (bar
    # outage / total misalignment). With min_regimes=1, degenerate low_vol would silently PASS
    # the regime gate; instead the seat must DEFER loudly (is_error_defer) — data integrity, not
    # a fidelity verdict.
    pd = real_pandas
    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _faithful_backtest_module(pd))
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _one_pair_pma())
    monkeypatch.setattr(xv, "_load_session_closes", lambda inst, sds, ks=None: {})   # BLACKOUT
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
                        lambda inst, sds, ks=None: {sd: [5000.0, 5001.0, 5002.0] for sd in sds})
    res = xv.verify_seat(_computable_roundtrip_db(), _seat(contract_size=1), _ArgsDry(), slippage_eta=0.0)
    assert res["is_error_defer"] is False, res
    assert res["status"] == "verifying"            # matched=1 < min_matched -> benign defer
    assert "regime bars unavailable" not in res["reason"]


# ═══════════════════════════════════════════════════════════════════════════════
# Per-seat commit durability (issue #512)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #512: main() committed once AFTER the loop, so a `timeout 3600` kill mid-loop (or a
# crash) rolled back EVERY verdict written that run — "resume" meant redo from scratch.
# main() now owns an explicit SyncSessionLocal() session and commits per seat; a timeout
# keeps the verdicts already landed and only the in-flight seat is re-scored next run.
# A swallowed commit failure must NOT report a healthy run while persisting nothing, so a
# commit failure (a) excludes the seat from the committed counts, (b) prints the canonical
# ALARM token the cron wrapper greps, and (c) makes main() return non-zero. These tests
# drive main() with the heavy deps (SyncSessionLocal / edge_validate / _load_seats /
# verify_seat) stubbed so we can count commits and assert the escalation. The fake session
# has NO commit-on-close, mirroring the explicit-session production path exactly (so the
# commit count is production-faithful — no hidden trailing commit).


class _CommitCountingDB:
    def __init__(self, fail_on_seat_ids=()):
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self._fail = set(fail_on_seat_ids)
        self.last_seat = None  # set by the verify_seat stub before each commit

    def commit(self):
        if self.last_seat in self._fail:
            raise RuntimeError(f"simulated commit failure for seat {self.last_seat}")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def execute(self, *a, **k):
        # #725: bench-mode main() reads the L2-gate tighten multiplier from ft_pipeline_config
        # before loading seats. Model it as a benign no-op (multiplier 1.0) so these tests keep
        # asserting on the per-seat persist commit/rollback accounting only — not the config read.
        class _R:
            def fetchone(self_inner):
                return (1.0,)
        return _R()

    def close(self):
        self.closed = True


def _install_main_stubs(monkeypatch, db, seat_ids, status="verifying"):
    # main() does `from src.database.connection import SyncSessionLocal` then SyncSessionLocal().
    # Inject a fake module whose factory returns our counting session — no real DB opened.
    # monkeypatch.setitem auto-restores at teardown, so this does NOT pollute sibling tests.
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.SyncSessionLocal = lambda: db
    monkeypatch.setitem(sys.modules, "src.database.connection", fake_conn)

    class _EV:
        @staticmethod
        def _conservative_slippage_eta():
            return 0.0

    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _EV())
    monkeypatch.setattr(xv, "_load_seats", lambda _db, _args: [{"id": sid} for sid in seat_ids])
    # #544: main() now READs seats into plain dicts up front (no DB in compute), computes via
    # compute_all_seat_verdicts, and persists via persist_seat_result + per-seat commit. Stub
    # each stage; the commit/rollback/escalation invariants under test are unchanged.
    monkeypatch.setattr(
        xv, "_seat_to_dict",
        # #666: main() now threads `args` into _seat_to_dict; stub accepts it (default None
        # so call sites that omit it keep working).
        lambda seat, _db, _ws, _td, _args=None: {"id": seat["id"]},
    )

    def _fake_compute_all(seats, _args, _eta, _workers):
        return [{
            "id": s["id"], "status": status, "matched": 0, "t0": 0, "t1": 0,
            "t2": 0, "regimes": 0, "reason": "stub",
        } for s in seats]

    monkeypatch.setattr(xv, "compute_all_seat_verdicts", _fake_compute_all)

    def _fake_persist(fake_db, result, _args):
        fake_db.last_seat = result["id"]  # so _CommitCountingDB.commit() knows which seat

    monkeypatch.setattr(xv, "persist_seat_result", _fake_persist)


def test_main_commits_per_seat_not_once(monkeypatch):
    # ISC-3: one commit per seat, not a single commit after the loop. With N=3 seats and a
    # clean run, exactly 3 commits land (no hidden +1 trailing/exit commit), the session is
    # closed, and main() returns 0. A timeout after seat 2 would keep seats 1 and 2.
    db = _CommitCountingDB()
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2, 3])
    rc = xv.main([])
    assert db.commits == 3, f"expected one commit per seat, got {db.commits}"
    assert db.rollbacks == 0
    assert db.closed is True
    assert rc == 0


def test_main_per_seat_commit_failure_rolls_back_and_continues(monkeypatch):
    # ISC-3 resilience: a commit failure on one seat must roll back THAT seat and keep going
    # — one bad seat cannot abort the batch — and the run must escalate (return != 0). Seats
    # 1 and 3 commit; seat 2's commit raises -> rollback.
    db = _CommitCountingDB(fail_on_seat_ids={2})
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2, 3])
    rc = xv.main([])
    assert db.commits == 2, f"good seats must still commit, got {db.commits}"
    assert db.rollbacks == 1, f"the failed seat must roll back once, got {db.rollbacks}"
    assert rc == 1, "any commit failure must make main() return non-zero so the wrapper reports FAILED"


def test_main_last_seat_commit_failure_still_escalates(monkeypatch):
    # pr-test gap: the LAST seat failing (not a middle seat) must behave identically —
    # earlier seats persisted, the failed seat rolls back, run escalates.
    db = _CommitCountingDB(fail_on_seat_ids={3})
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2, 3])
    rc = xv.main([])
    assert db.commits == 2 and db.rollbacks == 1
    assert rc == 1


def test_main_commit_failure_excludes_uncommitted_from_verified_and_alarms(monkeypatch, capsys):
    # Forge CRITICAL: a swallowed commit failure must not let the SUMMARY claim verdicts that
    # never persisted. With all seats scoring 'execution_verified' but seat 2's commit failing,
    # the SUMMARY must report verified=2 (NOT 3) + commit_failures=1, print the canonical ALARM
    # token the wrapper greps, and main() must return non-zero.
    db = _CommitCountingDB(fail_on_seat_ids={2})
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2, 3], status="execution_verified")
    rc = xv.main([])
    out = capsys.readouterr().out
    assert "verified=2 " in out, f"verified count must exclude the uncommitted seat: {out}"
    assert "commit_failures=1" in out, out
    assert "ALARM: systemic execution verification commit failures" in out, "must emit the wrapper-grepped ALARM token"
    assert rc == 1


def test_main_zero_seats_warns_no_alarm(monkeypatch, capsys):
    # pr-test gap + #513: an empty enabled cohort is the normal "all caught up" state — it must
    # WARN (visible in the funnel) but NOT alarm or fail, and must not commit anything.
    db = _CommitCountingDB()
    _install_main_stubs(monkeypatch, db, seat_ids=[])
    rc = xv.main([])
    out = capsys.readouterr().out
    assert db.commits == 0 and db.rollbacks == 0
    assert "WARN: execution_verify loaded 0 seats" in out
    assert "ALARM" not in out
    assert rc == 0


def test_main_dry_run_never_commits(monkeypatch):
    # ISC-3 anti-regression: --dry-run must not write or commit anything, and returns 0.
    db = _CommitCountingDB()
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2])
    rc = xv.main(["--dry-run"])
    assert db.commits == 0 and db.rollbacks == 0
    assert rc == 0


def test_historical_rescore_writes_report_and_never_persists(monkeypatch, tmp_path):
    class _HistDB:
        def __init__(self):
            self.closed = False
            self.commits = 0
            self.rollbacks = 0

        def commit(self):
            self.commits += 1
            raise AssertionError("historical mode must not commit")

        def rollback(self):
            self.rollbacks += 1
            raise AssertionError("historical mode must not roll back writes")

        def close(self):
            self.closed = True

    db = _HistDB()
    fake_src = types.ModuleType("src")
    fake_db_pkg = types.ModuleType("src.database")
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.SyncSessionLocal = lambda: db
    monkeypatch.setitem(sys.modules, "src", fake_src)
    monkeypatch.setitem(sys.modules, "src.database", fake_db_pkg)
    monkeypatch.setitem(sys.modules, "src.database.connection", fake_conn)

    rows = [
        {
            "id": 101, "execution_status": "exec_failed", "winner_id": "winner-a",
            "contract_size": 0.5, "role": "bench", "is_enabled": False,
            "account_category": "bench", "account_name": "Bench-1",
            "strategy_type_id": "orb", "instrument_id": "MNQ.v.0",
            "base_timeframe": "5m", "parameters": {"sl_ticks": 16},
            "stored_t0": 1, "stored_t1": 2, "stored_t2": 3,
            "stored_matched": 6, "stored_regimes": 1, "stored_pnl_gap": -12.5,
            "has_forward_bench_row": True,
        },
        {
            "id": 202, "execution_status": "execution_verified", "winner_id": "winner-b",
            "contract_size": 1.0, "role": "live", "is_enabled": True,
            "account_category": "funded", "account_name": "Live-1",
            "strategy_type_id": "trend", "instrument_id": "ES.v.0",
            "base_timeframe": "15m", "parameters": {"sl_ticks": 40},
            "stored_t0": 0, "stored_t1": 20, "stored_t2": 0,
            "stored_matched": 20, "stored_regimes": 2, "stored_pnl_gap": 1.0,
            "has_forward_bench_row": False,
        },
    ]

    monkeypatch.setattr(xv, "_load_historical_seats", lambda _db, _args: rows)
    monkeypatch.setattr(
        xv,
        "_seat_to_dict",
        lambda seat, _db, _ws, _td, _args=None: dict(seat, live_roundtrips=[{"stub": True}]),
    )
    monkeypatch.setattr(xv, "_derive_report_archetype_key", lambda seat: f"arch:{seat['id']}")

    def _fake_compute_all(seats, _args, _eta, _workers):
        return [
            {
                "id": 101, "status": "execution_verified", "matched": 21,
                "t0": 0, "t1": 21, "t2": 0, "unmatched_bt": 1,
                "unmatched_live": 0, "matched_unscorable": 0, "coverage": 21 / 22,
                "regimes": 2, "live_pnl": 100.0, "bt_pnl": 90.0,
                "pnl_gap": 10.0, "reason": "stub verified",
            },
            {
                "id": 202, "status": "exec_failed", "matched": 20,
                "t0": 0, "t1": 10, "t2": 10, "unmatched_bt": 0,
                "unmatched_live": 0, "matched_unscorable": 0, "coverage": 1.0,
                "regimes": 2, "live_pnl": -1.0, "bt_pnl": 20.0,
                "pnl_gap": -21.0, "reason": "stub failed",
            },
        ]

    monkeypatch.setattr(xv, "compute_all_seat_verdicts", _fake_compute_all)
    monkeypatch.setattr(
        xv,
        "persist_seat_result",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("persist called")),
    )
    monkeypatch.setattr(
        xv,
        "_persist",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("_persist called")),
    )

    class _ArgsHist:
        dry_run = False
        historical_rescore = True
        historical_report_jsonl = str(tmp_path / "historical.jsonl")
        limit = None
        match_staleness_days = 90
        workers = 1

    rc = xv.run_historical_rescore(_ArgsHist(), 0.0)
    assert rc == 0
    assert db.closed is True
    assert db.commits == 0 and db.rollbacks == 0

    records = [
        __import__("json").loads(line)
        for line in (tmp_path / "historical.jsonl").read_text().splitlines()
    ]
    seats = [r for r in records if r["record_type"] == "seat"]
    assert {r["role"] for r in seats} == {"bench", "live"}
    bench = next(r for r in seats if r["live_strategy_id"] == 101)
    live = next(r for r in seats if r["live_strategy_id"] == 202)
    assert bench["current_stored_status"] == "exec_failed"
    assert bench["recomputed_status"] == "execution_verified"
    assert bench["stale_status"] is True and bench["retry_recommended"] is True
    assert bench["deploy_relevance"] == "disabled_bench_historical_evidence"
    assert live["current_stored_status"] == "execution_verified"
    assert live["recomputed_status"] == "exec_failed"
    assert live["stale_status"] is True and live["retry_recommended"] is False
    summary = next(r for r in records if r["record_type"] == "summary")
    assert summary["role_counts"] == {"bench": 1, "live": 1}
    assert summary["stale_status_count"] == 2


def test_historical_stale_status_flags_preserve_insufficient_evidence_verified_rows():
    assert xv._stale_status_flags("exec_failed", "verifying") == (True, True)
    assert xv._stale_status_flags("execution_verified", "verifying") == (False, False)
    assert xv._stale_status_flags("execution_verified", "exec_failed") == (True, False)


# ═══════════════════════════════════════════════════════════════════════════════
# #590: live-session filter on the backtest counterfactual
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def real_session(real_pandas):
    # _resolve_live_session imports `from src.live.session import get_session_config`. A
    # polluting sibling can mock `src` in sys.modules; restore the real engine package chain
    # so these tests exercise the SAME SessionConfig.can_enter() gate the live executor uses.
    _restore_real("src")
    return _restore_real("src.live.session")


def _et_to_utc_str(day, hour_et, minute_et=0):
    # Build a naive-UTC EntryTime string for a given ET wall-clock time (EDT in June = UTC-4),
    # matching what _normalize_time_series yields. 2026-06-08 is a Monday.
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    et = _dt(day.year, day.month, day.day, hour_et, minute_et, tzinfo=ZoneInfo("America/New_York"))
    utc = et.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    return utc.strftime("%Y-%m-%d %H:%M:%S")


def test_entry_in_live_session_rth_vs_offsession(real_session, real_pandas):
    sess = real_session.get_session_config(None, None, None)  # default RTH 09:30-16:00 Mon-Fri
    pd = real_pandas
    mon = xv.date(2026, 6, 8)  # Monday
    # In RTH: 10:00 ET and 11:00 ET (= 14:00 / 15:00 UTC)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is True
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 11)), sess) is True
    # Pre-open overnight (02:00 ET), and after-close (18:00 ET) — live never enters here.
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 2)), sess) is False
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 18)), sess) is False
    # Last 5 minutes before close (15:57 ET) — can_enter() is False (no_new_entries window).
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 15, 57)), sess) is False


def test_entry_in_live_session_off_day(real_session, real_pandas):
    sess = real_session.get_session_config(None, None, None)
    pd = real_pandas
    sat = xv.date(2026, 6, 6)  # Saturday — not in trading_days
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(sat, 11)), sess) is False


def test_entry_in_live_session_failsafe_keeps_unclassifiable(real_session):
    # A conversion failure must KEEP the entry (return True), never silently drop a signal.
    sess = real_session.get_session_config(None, None, None)
    assert xv._entry_in_live_session(object(), sess) is True
    assert xv._entry_in_live_session(None, sess) is True


def test_resolve_live_session_defaults_to_rth(real_session, real_pandas):
    # #593 executor-mirror: NULL session columns → get_session_config(None, None) → RTH default,
    # exactly as the executor constructs strategy.session (best_session is irrelevant).
    seat = {"session_start": None, "session_end": None, "trading_days": None, "best_session": None}
    sess = xv._resolve_live_session(seat)
    assert sess is not None
    pd = real_pandas
    mon = xv.date(2026, 6, 8)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is True
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 3)), sess) is False


def test_resolve_live_session_globex_mirrors_executor_rth(real_session, real_pandas):
    # #593 (the core regression): the live executor NEVER reads best_session — it builds the
    # session from session_start/session_end with a NULL→RTH default. So a GLOBEX-winner seat with
    # NULL session columns is RTH-gated LIVE, and this resolver must mirror that (NOT return None /
    # "no filter, 24/5" as #664 did — that treated overnight backtest entries the live seat never
    # takes as in-session, crushing coverage). Assert executor-mirror: RTH config, overnight OUT.
    seat = {"session_start": None, "session_end": None, "trading_days": None, "best_session": "GLOBEX"}
    sess = xv._resolve_live_session(seat)
    assert sess is not None, "GLOBEX seat with NULL session cols must mirror the executor's RTH default, not None"
    pd = real_pandas
    mon = xv.date(2026, 6, 8)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is True   # 10:00 ET in RTH
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 3)), sess) is False   # 03:00 ET overnight — OUT


def test_resolve_live_session_best_session_does_not_override_columns(real_session, real_pandas):
    # #593: best_session must NOT override the session columns — the executor ignores best_session
    # entirely. A seat with explicit RTH columns (09:30-16:00) but best_session='GLOBEX' (like the
    # real seat 337) resolves to RTH, matching the executor, so overnight entries stay OUT.
    from datetime import time as _time
    seat = {"session_start": _time(9, 30), "session_end": _time(16, 0),
            "trading_days": "Mon,Tue,Wed,Thu,Fri", "best_session": "GLOBEX"}
    sess = xv._resolve_live_session(seat)
    assert sess is not None
    pd = real_pandas
    mon = xv.date(2026, 6, 8)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 11)), sess) is True   # 11:00 ET in RTH
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 2)), sess) is False   # 02:00 ET overnight — OUT


def test_resolve_live_session_asia_columns_return_wrap_config(real_session, real_pandas):
    # #593 executor-mirror: an ASIA seat is enrolled with populated session columns (19:00→04:00 —
    # confirmed on real seat 358), and the executor reads THOSE. get_session_config is wrap-aware,
    # so the resolver returns the overnight SessionConfig from the columns (not from best_session).
    from datetime import time as _time
    seat = {"session_start": _time(19, 0), "session_end": _time(4, 0),
            "trading_days": "Mon,Tue,Wed,Thu,Fri", "best_session": "ASIA"}
    sess = xv._resolve_live_session(seat)
    assert sess is not None, "ASIA seat with populated wrap columns must resolve to a SessionConfig (not None)"
    pd = real_pandas
    mon = xv.date(2026, 6, 8)
    # 20:00 ET (= 00:00 UTC next day) — in ASIA window (after 19:00 ET)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 20)), sess) is True
    # 03:00 ET next morning — in ASIA window (before 04:00 ET close)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 3)), sess) is True
    # 10:00 ET — OUTSIDE the overnight window (proves it is the wrap config, not RTH)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is False


def test_resolve_live_session_ignores_best_session_value(real_session, real_pandas):
    # #593: best_session is NOT consulted (the executor never reads it), so even a garbage
    # best_session name cannot affect resolution — the seat resolves purely from its session
    # columns (NULL→RTH here). This is strictly safer than #664, where a typo'd best_session
    # changed the verifier's session; now it is inert, matching the executor.
    seat = {"session_start": None, "session_end": None, "trading_days": None, "best_session": "INVALID_FUTURE_SESSION"}
    sess = xv._resolve_live_session(seat)
    assert sess is not None, "best_session value must be inert — seat resolves from columns (RTH default)"
    pd = real_pandas
    mon = xv.date(2026, 6, 8)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is True   # RTH, garbage best_session ignored
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 3)), sess) is False


def test_resolve_live_session_failsafe_returns_none(monkeypatch):
    # If get_session_config cannot be imported/resolved, _resolve_live_session returns None so
    # the caller SKIPS filtering (pre-#590 behavior) rather than crashing the scorer.
    import builtins
    real_import = builtins.__import__

    def _boom(name, *a, **k):
        if name == "src.live.session" or name.startswith("src.live.session"):
            raise ImportError("simulated")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _boom)
    assert xv._resolve_live_session({"session_start": None}) is None


def test_no_session_filter_arg_parsing():
    assert xv._parse_args([]).no_session_filter is False
    assert xv._parse_args(["--no-session-filter"]).no_session_filter is True


class _FilterArgs(_Args):
    no_session_filter = False


def _install_compute_stubs(monkeypatch, entry_utc_strs):
    """Stub compute_seat_verdict's heavy deps so the #590 session filter is the only variable.

    Backtest returns one trade per entry time; NOTHING pairs (mapped_*=[]), so every IN-SCOPE
    backtest entry becomes unmatched_bt. The filter decides which entries are in scope.
    """
    pd = _restore_real("pandas")

    class _EV:
        @staticmethod
        def run_full_backtest(stid, iid, params, eta, **kw):
            rows = [{
                "EntryTime": s, "Direction": "Long",
                "EntryPrice": 100.0 + i, "ExitPrice": 101.0 + i,
            } for i, s in enumerate(entry_utc_strs)]
            return {"trades_df": pd.DataFrame(rows)}

        @staticmethod
        def _get_instrument_config(iid, eta):
            return {"tick_size": 0.25}

    class _PMA:
        @staticmethod
        def _map_bt_to_live(bt_entries, live_trades, tol, expected_lag_secs=0.0):
            # Nothing pairs: every in-scope backtest entry is unmatched_bt.
            return [], [], list(range(len(bt_entries))), []

        @staticmethod
        def detect_contract_roll_days(target_date, instruments):
            return []

    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _EV())
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _PMA())
    return pd


def _filter_seat():
    return {
        "id": 999,
        "execution_status": "verifying",
        "winner_id": "w",
        "contract_size": 1,
        "execution_evidence_reset_at": None,
        "strategy_type_id": "orb",
        "instrument_id": "NQ.v.0",
        "parameters": {"sl_ticks": 20, "tp_ticks": 40},
        "session_start": None, "session_end": None, "trading_days": None, "best_session": None,
        "live_roundtrips": [{
            "opened_at": None, "closed_at": None, "action": "Buy", "size": 1,
            "entry_price": 100.0, "exit_price": 101.0,
            "session_date": xv.date(2026, 6, 8), "uncomputable": False,
        }],
        "window_start": xv.date(2026, 6, 1),
        "target_date": xv.date(2026, 6, 8),
    }


def test_compute_seat_verdict_drops_off_session_bt(real_session, monkeypatch):
    # 2 in-session (10:00, 11:00 ET) + 4 off-session (02:00, 04:00 ET pre-open; 18:00, 19:00 ET
    # post-close) backtest entries, all Monday. The live RTH filter must exclude the 4
    # off-session entries from unmatched_bt and report off_session_bt_dropped=4.
    mon = xv.date(2026, 6, 8)
    entries = [
        _et_to_utc_str(mon, 10), _et_to_utc_str(mon, 11),
        _et_to_utc_str(mon, 2), _et_to_utc_str(mon, 4),
        _et_to_utc_str(mon, 18), _et_to_utc_str(mon, 19),
    ]
    _install_compute_stubs(monkeypatch, entries)
    res = xv.compute_seat_verdict(_filter_seat(), _FilterArgs(), 0.0)
    assert res["off_session_bt_dropped"] == 4
    assert res["unmatched_bt"] == 2  # only the 2 in-session unpaired entries


def test_compute_seat_verdict_no_session_filter_keeps_all(real_session, monkeypatch):
    # With --no-session-filter, ALL 6 backtest entries count as unmatched_bt (pre-#590 behavior).
    mon = xv.date(2026, 6, 8)
    entries = [
        _et_to_utc_str(mon, 10), _et_to_utc_str(mon, 11),
        _et_to_utc_str(mon, 2), _et_to_utc_str(mon, 4),
        _et_to_utc_str(mon, 18), _et_to_utc_str(mon, 19),
    ]
    _install_compute_stubs(monkeypatch, entries)

    class _NoFilter(_Args):
        no_session_filter = True

    res = xv.compute_seat_verdict(_filter_seat(), _NoFilter(), 0.0)
    assert res["off_session_bt_dropped"] == 0
    assert res["unmatched_bt"] == 6


def test_compute_seat_verdict_boundary_pair_is_scored_not_dropped(real_session, monkeypatch):
    # Forge HIGH regression: a backtest signal forming just BEFORE the open (09:28 ET) that the
    # live executor executes just AFTER 09:30 is a legitimate pair within timing tolerance. The
    # filter must NOT drop it pre-pairing (that would orphan the live trade into unmatched_live
    # and mask an open-boundary divergence). It must stay tier-classified (matched). Only the
    # truly off-session UNMATCHED entry (02:00 ET overnight) is dropped from unmatched_bt.
    pd = _restore_real("pandas")
    mon = xv.date(2026, 6, 8)
    entries = [_et_to_utc_str(mon, 9, 28), _et_to_utc_str(mon, 2, 0)]  # boundary-pre-open, overnight

    class _EV:
        @staticmethod
        def run_full_backtest(stid, iid, params, eta, **kw):
            rows = [
                {"EntryTime": entries[0], "Direction": "Long", "EntryPrice": 100.0, "ExitPrice": 101.0},
                {"EntryTime": entries[1], "Direction": "Long", "EntryPrice": 200.0, "ExitPrice": 201.0},
            ]
            return {"trades_df": pd.DataFrame(rows)}

        @staticmethod
        def _get_instrument_config(iid, eta):
            return {"tick_size": 0.25}

    class _PMA:
        @staticmethod
        def _map_bt_to_live(bt_entries, live_trades, tol, expected_lag_secs=0.0):
            # index 0 (09:28, pre-open) pairs with the in-session live trade; index 1 unmapped.
            return {0}, {0}, {1}, set()

        @staticmethod
        def detect_contract_roll_days(target_date, instruments):
            return []

    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _EV())
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _PMA())
    # Provide regime bars so the scored-session regime guard does not error-defer.
    monkeypatch.setattr(xv, "_load_session_closes", lambda iid, dates, ks=None: {mon: [100.0, 101.0, 102.0]})

    seat = _filter_seat()
    from datetime import datetime as _dt
    seat["live_roundtrips"] = [{
        "opened_at": _dt(2026, 6, 8, 13, 30),  # 09:30 ET (naive-UTC), action Buy
        "closed_at": _dt(2026, 6, 8, 14, 0),
        "action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0,
        "session_date": mon, "uncomputable": False,
    }]

    class _LowMin(_Args):
        no_session_filter = False
        min_matched = 1  # so matched=1 is not swamped by the staleness floor for this assertion

    res = xv.compute_seat_verdict(seat, _LowMin(), 0.0)
    assert res["matched"] == 1            # the 09:28 boundary entry PAIRED and was tier-scored
    assert res["unmatched_bt"] == 0       # the overnight 02:00 entry excluded from coverage gap
    assert res["off_session_bt_dropped"] == 1  # exactly that one overnight entry dropped


def test_compute_seat_verdict_asia_straddle_pairs(real_session, real_pandas, monkeypatch):
    # #629 INTEGRATION: an ASIA seat (19:00->04:00 ET wrap). A BT entry at 19:58 ET and the live
    # round-trip opened at 20:02 ET are the SAME ASIA session (2026-06-15, EDT) but straddle
    # UTC-midnight at 20:00 ET, so the OLD naive-UTC .date() keying split them across 06-15/06-16
    # and _map_bt_to_live (per-day) never paired them. The shared session_date re-key buckets both
    # under the session-START date 06-15 -> ONE _map_bt_to_live call with both sides -> they pair.
    pd = real_pandas
    from datetime import datetime as _dt, time as _t
    d = xv.date(2026, 6, 15)  # Monday, EDT
    bt_entry_utc = _et_to_utc_str(d, 19, 58)        # 23:58 UTC 06-15
    live_opened = _dt(2026, 6, 16, 0, 2)            # 20:02 ET = 00:02 UTC 06-16 (naive-UTC)

    class _EV:
        @staticmethod
        def run_full_backtest(stid, iid, params, eta, **kw):
            return {"trades_df": pd.DataFrame(
                [{"EntryTime": bt_entry_utc, "Direction": "Long",
                  "EntryPrice": 100.0, "ExitPrice": 101.0}])}

        @staticmethod
        def _get_instrument_config(iid, eta):
            return {"tick_size": 0.25}

    calls = []

    class _PMA:
        @staticmethod
        def _map_bt_to_live(bt, live, tol, expected_lag_secs=0.0):
            calls.append((len(bt), len(live)))
            if bt and live:
                return {0}, {0}, set(), set()  # co-bucketed -> pair index 0<->0
            return set(), set(), set(range(len(bt))), set(range(len(live)))

        @staticmethod
        def detect_contract_roll_days(target_date, instruments):
            return []

    monkeypatch.setattr(xv, "_import_edge_validate", lambda: _EV())
    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _PMA())
    monkeypatch.setattr(xv, "_load_session_closes",
                        lambda iid, dates, ks=None: {dd: [100.0, 101.0, 102.0] for dd in dates})

    seat = _filter_seat()
    seat["session_start"] = _t(19, 0)
    seat["session_end"] = _t(4, 0)
    seat["trading_days"] = "Sun,Mon,Tue,Wed,Thu"
    seat["window_start"] = xv.date(2026, 6, 1)
    seat["target_date"] = xv.date(2026, 6, 16)
    seat["live_roundtrips"] = [{
        "opened_at": live_opened, "closed_at": _dt(2026, 6, 16, 0, 30),
        "action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0,
        "session_date": xv.date(2026, 6, 16), "uncomputable": False,  # stale load-time key; re-keyed
    }]

    class _LowMin(_Args):
        no_session_filter = False
        min_matched = 1

    res = xv.compute_seat_verdict(seat, _LowMin(), 0.0)
    assert res["matched"] == 1, res            # the straddle PAIRED through compute_seat_verdict
    # Co-bucketing proof: exactly ONE map call with BOTH sides present (a split would show
    # (1,0) and (0,1) separately — the old per-day-keying failure mode).
    assert (1, 1) in calls and (1, 0) not in calls and (0, 1) not in calls, calls


def test_compute_seat_verdict_opened_at_none_falls_back_to_stored_key(real_session, real_pandas, monkeypatch):
    # #629 fallback: a live round-trip with opened_at=None (synthetic; lp.opened_at is NOT NULL in
    # prod) must fall back to its stored session_date rather than bucket under None — which would
    # otherwise poison sorted(session_dates) with a date-vs-None TypeError. Nothing pairs here;
    # the assertion is simply that compute_seat_verdict does not raise and produces a result.
    mon = xv.date(2026, 6, 8)
    _install_compute_stubs(monkeypatch, [_et_to_utc_str(mon, 10)])
    seat = _filter_seat()  # live_roundtrip already has opened_at=None, session_date=2026-06-08
    res = xv.compute_seat_verdict(seat, _FilterArgs(), 0.0)
    assert "status" in res and res.get("is_error_defer") in (False, None), res


def test_load_session_closes_asia_keys_bars_by_session_start(real_session, real_pandas, monkeypatch):
    # #629 Forge HIGH: bars MUST key by the SAME session_date helper. An ASIA session's
    # post-UTC-midnight tail bar (06:00 UTC = 02:00 ET 06-16) belongs to session-START 06-15; under
    # the OLD naive idx.date keying it filed under 06-16 and dropped from the wanted={06-15} bucket.
    pd = real_pandas
    from datetime import time as _t
    idx = pd.DatetimeIndex(["2026-06-15 23:30:00",   # 19:30 ET 06-15 (evening) -> 06-15
                            "2026-06-16 06:00:00"])  # 02:00 ET 06-16 (tail)    -> 06-15
    df = pd.DataFrame({"Close": [100.0, 200.0]}, index=idx)

    import src.data.loader as _loader_mod

    class _FakeLoader:
        def get_data(self, symbol):
            return df

    monkeypatch.setattr(_loader_mod, "DataLoader", _FakeLoader)
    asia = real_session.SessionConfig(start_time=_t(19, 0), end_time=_t(4, 0),
                                      trading_days=["Sun", "Mon", "Tue", "Wed", "Thu"])
    out = xv._load_session_closes("NQ.v.0", {xv.date(2026, 6, 15)}, asia)
    assert xv.date(2026, 6, 15) in out
    # BOTH the evening bar AND the post-midnight tail bar land in the session-START bucket.
    assert sorted(out[xv.date(2026, 6, 15)]) == [100.0, 200.0], out
    # Regression: under the old naive keying the 200.0 tail bar would be absent.
    assert 200.0 in out[xv.date(2026, 6, 15)]


def test_entry_in_live_session_overnight_session(real_session, real_pandas):
    # pr-test gap: an overnight (start > end) session — get_session_config with start 18:00, end
    # 17:00 next day. can_enter is active OUTSIDE 17:00-18:00. Verifies the start>end branch runs.
    from datetime import time as _t
    pd = real_pandas
    sess = real_session.get_session_config(_t(18, 0), _t(17, 0), "Sun,Mon,Tue,Wed,Thu")
    mon = xv.date(2026, 6, 8)  # Monday (in trading_days)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 22)), sess) is True   # 22:00 ET active
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 10)), sess) is True   # 10:00 ET active
    # The 17:00-18:00 ET maintenance gap is inactive; can_enter False there.
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 17, 30)), sess) is False


def test_entry_in_live_session_exact_boundaries(real_session, real_pandas):
    # pr-test gap: pin the inclusive-open / exclusive-cutoff edges (no_new_entries=5 -> 15:55).
    pd = real_pandas
    sess = real_session.get_session_config(None, None, None)
    mon = xv.date(2026, 6, 8)
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 9, 30)), sess) is True   # 09:30:00 inclusive open
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 15, 54)), sess) is True  # last enterable minute
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(mon, 15, 55)), sess) is False # cutoff (no new entries)


def test_entry_in_live_session_winter_est_offset(real_session, real_pandas):
    # pr-test gap: pin the UTC->ET localization across DST. January is EST (UTC-5), not EDT (UTC-4).
    pd = real_pandas
    sess = real_session.get_session_config(None, None, None)
    jan = xv.date(2026, 1, 12)  # Monday in winter (EST)
    # 09:00 EST is pre-open -> off-session; 10:00 EST is in-session. _et_to_utc_str builds from ET
    # wall-clock so it emits 14:00 / 15:00 UTC respectively (UTC-5).
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(jan, 9)), sess) is False
    assert xv._entry_in_live_session(pd.Timestamp(_et_to_utc_str(jan, 10)), sess) is True


def test_summary_warns_on_fleetwide_silent_noop(monkeypatch, capsys):
    # silent-failure HIGH regression: filter ENABLED but resolved on 0 backtested seats -> the
    # SUMMARY must emit the dead-gate WARN (not a healthy run). Drive main() with stubbed compute
    # returning session_filter_resolved=False for every seat.
    db = _CommitCountingDB()
    _install_main_stubs(monkeypatch, db, seat_ids=[1, 2])

    def _all_unresolved(seats, _args, _eta, _workers):
        return [{
            "id": s["id"], "status": "verifying", "matched": 0, "t0": 0, "t1": 0, "t2": 0,
            "regimes": 0, "reason": "stub", "off_session_bt_dropped": 0,
            "session_filter_resolved": False,
        } for s in seats]

    monkeypatch.setattr(xv, "compute_all_seat_verdicts", _all_unresolved)
    rc = xv.main(["--dry-run"])
    out = capsys.readouterr().out
    assert "session_filter_resolved_seats=0/2" in out
    assert "silent no-op" in out
    assert rc == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ----------------------------------------------------------------------------
# #566: bar-aware match window (expected directional live-vs-BT entry lag).
# The live fill lands ~one ENTRY bar after the backtest's idealized next-bar-open
# stamp, so the pairing + T1 timing tier are centered on that expected lag instead
# of a symmetric tolerance around dt=0 (which stranded coarse-bar seats at 0 matched).
# ----------------------------------------------------------------------------

def _load_pma_real():
    # _map_bt_to_live uses only stdlib datetime, but the module imports pandas/numpy at
    # top — restore them first so a polluting sibling can't hand us MagicMocks.
    _restore_real("numpy")
    _restore_real("pandas")
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", "..", "scripts", "post_market_audit.py")
    spec = importlib.util.spec_from_file_location("post_market_audit_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_566_bar_period_secs():
    assert xv._bar_period_secs("1m") == 60.0
    assert xv._bar_period_secs("5m") == 300.0
    assert xv._bar_period_secs("15m") == 900.0
    assert xv._bar_period_secs("1h") == 3600.0
    assert xv._bar_period_secs("30s") == 30.0
    # missing / unparsable → 1m floor (never 0 — a 0 would silently revert to raw-gap)
    assert xv._bar_period_secs(None) == 60.0
    assert xv._bar_period_secs("garbage") == 60.0
    assert xv._bar_period_secs("0m") == 60.0


def test_566_classify_tier_default_lag_byte_identical():
    # expected_lag_secs defaults to 0.0 → the pre-#566 raw-gap timing check.
    # live 200s after bt, tol 180 → timing fails → T2 (clean prices).
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=200.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "T2"
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=0.0) == "T2"


def test_566_classify_tier_bar_offset_pairs_as_t1():
    # live exactly one 5m bar (300s) after bt, clean prices. Without the lag it is T2
    # (300 > 180); WITH expected_lag=300 the timing residual is 0 → T1.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=300.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "T2"
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0) == "T1"


def test_566_classify_tier_real_timing_divergence_still_t2():
    # live 600s after bt with a 5m (300s) expected lag → residual abs(600-300)=300 > 180
    # → NOT timing_ok → T2. A genuinely mis-timed entry is not masked by the lag center.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=600.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0) == "T2"


def test_566_classify_tier_price_divergence_not_masked_by_lag():
    # timing is on-lag (T1-eligible) but the exit price is far outside the band → T2.
    # Proves the lag leniency applies ONLY to timing; the price band still scores slippage.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 106.0, t_bt=0.0, t_live=300.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0) == "T2"


def test_566_map_bt_to_live_default_zero_pairs_same_time():
    pma = _load_pma_real()
    from datetime import datetime
    bt = [{"time": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"}]
    live = [{"opened_at": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"}]
    mb, ml, ub, ul = pma._map_bt_to_live(bt, live, 180)  # default lag 0.0
    assert mb == {0} and ml == {0} and ub == set() and ul == set()


def test_566_map_bt_to_live_lag_pairs_shifted_not_default():
    pma = _load_pma_real()
    from datetime import datetime
    bt = [{"time": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"}]
    live = [{"opened_at": datetime(2026, 1, 1, 14, 5, 0), "action": "Buy"}]  # +300s
    # default (lag 0): 300s gap > 180 tol → unmapped
    mb0, ml0, ub0, ul0 = pma._map_bt_to_live(bt, live, 180)
    assert mb0 == set() and ub0 == {0} and ul0 == {0}
    # with expected_lag=300: residual 0 → pairs
    mb, ml, ub, ul = pma._map_bt_to_live(bt, live, 180, expected_lag_secs=300.0)
    assert mb == {0} and ml == {0} and ub == set() and ul == set()


def _inject_fake_strategy_registry(monkeypatch, required_timeframes):
    fake = types.ModuleType("src.strategies")
    class _S:
        pass
    s = _S()
    s.required_timeframes = list(required_timeframes)
    fake.get_strategy = lambda name: s
    # ensure the parent package exists so the submodule import resolves
    monkeypatch.setitem(sys.modules, "src", sys.modules.get("src") or types.ModuleType("src"))
    monkeypatch.setitem(sys.modules, "src.strategies", fake)


def test_566_expected_entry_lag_singletf_uses_base_timeframe(monkeypatch):
    # single-tf (required == ["1m"]) → the strategy resamples to its base_timeframe and
    # enters there → expected lag = base_timeframe period (stoch_pop / donchian: 5m).
    _inject_fake_strategy_registry(monkeypatch, ["1m"])
    assert xv._expected_entry_lag_secs("stoch_pop", {"base_timeframe": "5m"}) == 300.0


def test_566_expected_entry_lag_multitf_uses_finest_not_param(monkeypatch):
    # multi-tf (required == ["1m","15m"], e.g. trend_mtf) → enters on the FINEST tf (1m),
    # NOT the base_timeframe param (15m, the trend-filter tf). 15m would over-shift → re-strand.
    _inject_fake_strategy_registry(monkeypatch, ["1m", "15m"])
    assert xv._expected_entry_lag_secs("trend_mtf", {"base_timeframe": "15m"}) == 60.0


def test_566_expected_entry_lag_registry_failure_falls_back_to_param(monkeypatch):
    # any registry import/resolve failure → base_timeframe param (then the 1m floor).
    monkeypatch.setitem(sys.modules, "src.strategies", None)  # forces ImportError
    assert xv._expected_entry_lag_secs("stoch_pop", {"base_timeframe": "5m"}) == 300.0


# --- #566 asymmetric-window regressions (Forge CRITICAL on PR #717) ---------
# Recentering the window on +lag wrongly orphaned FAST fills (dt~0) into unmatched_live
# and mis-paired lagged fills to the NEXT signal. The fix is an asymmetric interval window
# [bt - tol, bt + lag + tol] via _lag_interval_distance. These lock that in.

def test_566_lag_interval_distance_shape():
    # inside [0, lag] -> 0 ; before bt -> magnitude ; past one bar -> overshoot ; lag=0 -> abs
    assert xv._lag_interval_distance(0.0, 300.0) == 0.0
    assert xv._lag_interval_distance(150.0, 300.0) == 0.0
    assert xv._lag_interval_distance(300.0, 300.0) == 0.0
    assert xv._lag_interval_distance(-40.0, 300.0) == 40.0
    assert xv._lag_interval_distance(360.0, 300.0) == 60.0
    assert xv._lag_interval_distance(120.0, 0.0) == 120.0
    assert xv._lag_interval_distance(-120.0, 0.0) == 120.0


def test_566_fast_fill_still_t1_with_large_lag():
    # a fast live fill (+5s) must stay T1 even when expected_lag is a full 5m bar — the
    # recentered window [lag-tol, lag+tol] wrongly dropped it to T2.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=5.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0) == "T1"


def test_566_map_fast_fill_pairs_with_large_lag():
    pma = _load_pma_real()
    from datetime import datetime
    bt = [{"time": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"}]
    live = [{"opened_at": datetime(2026, 1, 1, 14, 0, 3), "action": "Buy"}]  # +3s fast
    mb, ml, ub, ul = pma._map_bt_to_live(bt, live, 180, expected_lag_secs=300.0)
    assert mb == {0} and ml == {0} and ul == set()  # fast fill NOT orphaned


def test_566_map_fast_and_lagged_fills_both_pair_no_orphan():
    # Direct Forge reproduction: fast fill (14:00:05) + normal fill (14:05:10) for two 5m
    # signals must BOTH pair to their own bt with zero unmatched_live (false overtrading).
    pma = _load_pma_real()
    from datetime import datetime
    bt = [{"time": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"},
          {"time": datetime(2026, 1, 1, 14, 5, 0), "action": "Buy"}]
    live = [{"opened_at": datetime(2026, 1, 1, 14, 0, 5), "action": "Buy"},
            {"opened_at": datetime(2026, 1, 1, 14, 5, 10), "action": "Buy"}]
    mb, ml, ub, ul = pma._map_bt_to_live(bt, live, 180, expected_lag_secs=300.0)
    assert ul == set(), f"fast fill orphaned into unmatched_live: {ul}"
    assert mb == {0, 1} and ml == {0, 1} and ub == set()


def test_566_map_lagged_fill_pairs_own_signal_not_next():
    # a one-bar-lagged fill (bt+280s) is distance 0 to ITS OWN bt and 20s to the NEXT bt,
    # so mutual-nearest pairs it to its own signal — not the temporally-closer next one.
    pma = _load_pma_real()
    from datetime import datetime
    bt = [{"time": datetime(2026, 1, 1, 14, 0, 0), "action": "Buy"},
          {"time": datetime(2026, 1, 1, 14, 5, 0), "action": "Buy"}]
    live = [{"opened_at": datetime(2026, 1, 1, 14, 4, 40), "action": "Buy"},   # bt0 + 280s
            {"opened_at": datetime(2026, 1, 1, 14, 9, 40), "action": "Buy"}]   # bt1 + 280s
    mb, ml, ub, ul = pma._map_bt_to_live(bt, live, 180, expected_lag_secs=300.0)
    assert mb == {0, 1} and ml == {0, 1} and ub == set() and ul == set()


# ═══════════════════════════════════════════════════════════════════════════════
# #1089: the counterfactual is entry-gated BEFORE simulation, so its OCCUPANCY
# mirrors the live seat's. #590 removed off-session backtest ENTRIES from the
# coverage gap after the fact, but the simulator still opened overnight positions
# and held them into RTH — so it could not take the in-session entry the (flat)
# live seat took, and that live trade was booked as unmatched_live "overtrading".
# ═══════════════════════════════════════════════════════════════════════════════


def _occupancy_stub_ev(signal_specs, hold_minutes):
    """A backtest stub that HONORS entry_session and models position occupancy.

    `signal_specs` are naive-UTC EntryTime strings. The stub walks them in order and takes a
    trade only when it is FLAT and the bar survives the entry gate — the same two constraints
    the real VectorizedBacktester applies. That is what makes this a reproduction of the #1089
    signature rather than a test of the stub: with the gate OFF an overnight signal is taken
    and blocks the in-session one; with the gate ON it is never taken and the in-session
    signal fills.
    """
    from datetime import timedelta

    class _EV:
        @staticmethod
        def run_full_backtest(stid, iid, params, eta, entry_session=None,
                              entry_session_grace_secs=0, **kw):
            # Bind pandas at CALL time: a sibling helper may have re-imported it since this
            # stub was installed, and a trades_df built by a stale pandas instance is not
            # datetimelike to the module under test (this suite's pollution hazard).
            import pandas as pd
            stamps = pd.to_datetime(pd.Series(signal_specs))
            if entry_session is not None:
                idx = pd.DatetimeIndex(stamps)
                keep = _real_edge_validate().mask_signals_to_entry_session(
                    pd.Series([True] * len(idx), index=idx), idx, entry_session,
                    entry_session_grace_secs)
                stamps = pd.Series([s for s, k in zip(stamps, list(keep)) if k])
            rows, free_at = [], None
            for i, s in enumerate(stamps):
                if free_at is not None and s < free_at:
                    continue                      # still in a position — cannot enter
                free_at = s + timedelta(minutes=hold_minutes)
                rows.append({"EntryTime": s, "Direction": "Long",
                             "EntryPrice": 100.0, "ExitPrice": 101.0})
            return {"trades_df": pd.DataFrame(rows)}

        @staticmethod
        def _get_instrument_config(iid, eta):
            return {"tick_size": 0.25}

    return _EV()


_EDGE_VALIDATE_1089 = None


def _real_edge_validate():
    """Load scripts/edge_validate.py ONCE. Re-loading it per call re-binds its lazy pandas
    import against whatever a sibling test left in sys.modules, which makes index objects
    from two pandas instances collide (this suite's documented pollution hazard)."""
    global _EDGE_VALIDATE_1089
    if _EDGE_VALIDATE_1089 is None:
        import importlib.util as _ilu
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "..", "scripts", "edge_validate.py")
        spec = _ilu.spec_from_file_location("edge_validate_for_1089", path)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _EDGE_VALIDATE_1089 = mod
    return _EDGE_VALIDATE_1089


def _occupancy_seat(live_et_hour, live_et_minute=15):
    mon = xv.date(2026, 6, 8)
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    et = _dt(mon.year, mon.month, mon.day, live_et_hour, live_et_minute,
             tzinfo=ZoneInfo("America/New_York"))
    opened = et.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    seat = _filter_seat()
    seat["strategy_type_id"] = "donchian"
    seat["instrument_id"] = "MNQ.v.0"
    # Mirror the real blocked seats: donchian on a 5m entry bar, so the #566 expected-lag
    # window is the one production actually uses.
    seat["parameters"] = {"sl_ticks": 1682, "tp_ticks": 100, "base_timeframe": "5m"}
    seat["live_roundtrips"] = [{
        "opened_at": opened, "closed_at": None, "action": "Buy", "size": 1,
        "entry_price": 100.0, "exit_price": 101.0,
        "session_date": mon, "uncomputable": False,
    }]
    return seat


def _install_occupancy_stubs(monkeypatch, signal_specs, hold_minutes):
    monkeypatch.setattr(xv, "_import_edge_validate",
                        lambda: _occupancy_stub_ev(signal_specs, hold_minutes))

    class _PMA:
        @staticmethod
        def _map_bt_to_live(bt_entries, live_trades, tol, expected_lag_secs=0.0):
            return _load_pma_real()._map_bt_to_live(
                bt_entries, live_trades, tol, expected_lag_secs=expected_lag_secs)

        @staticmethod
        def detect_contract_roll_days(target_date, instruments):
            return []

    monkeypatch.setattr(xv, "_import_post_market_audit", lambda: _PMA())
    # Real 1m bars for 2026-06-08 are not in the test cache, so the regime loader would return
    # {} for every session — a TOTAL blackout, which error-defers the seat before matched/
    # unmatched are reported. Supply synthetic closes so the pairing counts are observable.
    monkeypatch.setattr(xv, "_load_session_closes",
                        lambda iid, dates, keying=None: {d: [100.0, 101.0, 99.5, 102.0]
                                                         for d in dates})
    # Keep #1089 focused on occupancy; real bars can trigger pollution-sensitive imports.
    monkeypatch.setattr(xv, "_load_1m_close_points", lambda instrument_id: None)


class _OccGated(_Args):
    """One-pair fixtures: min_matched/regimes/sessions are floored to 1 so the reported
    `matched` count is observable (the real floors would collapse it to a defer)."""
    no_session_filter = False
    min_matched = 1
    min_regimes = 1
    min_sessions = 1


class _OccUngated(_OccGated):
    no_session_filter = True


def test_1089_offsession_occupancy_no_longer_orphans_the_live_trade(real_pandas, real_session, monkeypatch):
    """THE SIGNATURE. Backtest signals at 03:00 ET (off-session) and 10:10 ET, a 12h hold, and
    one live entry at 10:15 ET.

    UNGATED (--no-session-filter): the 03:00 entry is taken and still held at 10:10, so the
    in-session signal is skipped and the live trade has no counterpart → unmatched_live=1.
    GATED (default): 03:00 is never entered, 10:10 fills, and the live trade PAIRS.
    """
    mon = xv.date(2026, 6, 8)
    specs = [_et_to_utc_str(mon, 3), _et_to_utc_str(mon, 10, 10)]
    _install_occupancy_stubs(monkeypatch, specs, hold_minutes=12 * 60)

    ungated = xv.compute_seat_verdict(_occupancy_seat(10), _OccUngated(), 0.0)
    assert ungated["unmatched_live"] == 1, ungated   # the bug, reproduced
    assert ungated["matched"] == 0, ungated

    gated = xv.compute_seat_verdict(_occupancy_seat(10), _OccGated(), 0.0)
    assert gated["unmatched_live"] == 0, gated       # occupancy repaired at source
    assert gated["matched"] == 1, gated.get("reason")


def test_1089_genuinely_extra_live_trade_stays_fail_closed(real_pandas, real_session, monkeypatch):
    """Anti-suppression guard: a live trade with the counterfactual FLAT and no nearby signal
    must STILL count toward unmatched_live with the gate active."""
    mon = xv.date(2026, 6, 8)
    # One in-session signal at 10:10 ET, a short hold, and a live entry at 14:30 ET — hours
    # away, backtest flat. Nothing about the session gate may excuse it.
    specs = [_et_to_utc_str(mon, 10, 10)]
    _install_occupancy_stubs(monkeypatch, specs, hold_minutes=5)

    res = xv.compute_seat_verdict(_occupancy_seat(14, 30), _OccGated(), 0.0)
    assert res["unmatched_live"] == 1, res
    assert res["matched"] == 0, res


# ═══════════════════════════════════════════════════════════════════════════════
# #1245 — fill-delta observability (pure-adjusted medians, p95 siblings, --dump-pairs,
# honest direction wording). Every assertion here is about what the scorer RECORDS and
# SAYS; none of it may move a verdict. See test_1245_verdict_invariance_* below.
# ═══════════════════════════════════════════════════════════════════════════════


def _1245_lagged_acc(dump_pairs=False, seat_id=None, evidence_based=True):
    # 20 raw-clean long entries (live fills at the BT idealized price) on a trending bar:
    # lag_price_move_fn returns +3.0, so the pure-LAG-ADJUSTED entry is -12.0t while raw is
    # 0.0t. The shipped mixture takes min(|raw|,|adj|) = raw = 0.0t. That three-way split is
    # exactly what #1245 must expose. Exits are clean in both models.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5020.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    return xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20, lag_price_move_fn=lambda _a, _b: 3.0,
        dump_pairs=dump_pairs, seat_id=seat_id, evidence_based=evidence_based)


def test_1245_pure_adjusted_medians_recorded_alongside_raw_and_mixture():
    # The gap #1244 had to hand-patch the scorer to close: raw and mixture were recorded,
    # the consistently-applied adjusted model was not, so a breach could not be attributed.
    acc = _1245_lagged_acc()
    assert acc["median_entry_fill_delta_ticks_raw"] == 0.0        # un-adjusted model
    assert acc["median_entry_fill_delta_ticks_adj"] == -12.0      # pure adjusted (+3.0/0.25)
    # #1247: the GATED series is no longer the min-abs mixture — it is the evidence-chosen model
    # (here the lag-adjusted one, because the pairs carry a real measured lag). The mixture value
    # this line used to assert is still reachable on the rollback lever, asserted just below, so
    # #1245's three-way-split contract stays pinned on both paths.
    assert acc["median_entry_fill_delta_ticks"] == -12.0          # gated — evidence-chosen model
    assert _1245_lagged_acc(evidence_based=False)["median_entry_fill_delta_ticks"] == 0.0
    # All three keys must exist on the exit leg too, even when the models coincide.
    assert acc["median_exit_fill_delta_ticks_adj"] == acc["median_exit_fill_delta_ticks"] == 0.0


def test_1245_p95_raw_and_adjusted_differ_where_the_models_differ():
    # p95 is taken over abs(x). The entry leg's models disagree (0.0 vs -12.0), so their tails
    # must differ; the gated p95 must keep tracking the MIXTURE, not either sibling.
    acc = _1245_lagged_acc()
    # #1247: the gated tail tracks the EVIDENCE-CHOSEN model (lag-adjusted here), not the mixture.
    assert acc["entry_fill_delta_p95_ticks"] == 12.0       # gated tail — evidence-chosen model
    assert acc["entry_fill_delta_p95_ticks_raw"] == 0.0
    assert acc["entry_fill_delta_p95_ticks_adj"] == 12.0   # magnitude of the adjusted tail
    # Pre-#1247 mixture tail, still pinned on the rollback lever.
    assert _1245_lagged_acc(evidence_based=False)["entry_fill_delta_p95_ticks"] == 0.0


def test_1245_adj_selection_counts_and_scored_pair_denominator():
    # #1247: this test characterises the pre-#1247 MIN-ABS MIXTURE by name, so it is
    # pinned to evidence_based=False. That keeps it testing exactly what it claims and
    # doubles as the regression test for --no-evidence-based-fill-model, the one-cycle
    # rollback lever. The evidence-based path is covered by the #1247 suite.
    # How often the mixture actually preferred the adjusted value. Here the raw entry is
    # strictly closer to zero on every pair, so the adjusted model is never selected — a leg
    # scored purely raw despite the adjustment being ON, which the old output could not show.
    acc = _1245_lagged_acc(evidence_based=False)
    assert acc["n_scored_pairs"] == 20
    assert acc["n_entry_adj_selected"] == 0
    assert acc["n_exit_adj_selected"] == 0


def test_1245_adj_series_equals_raw_when_adjustment_inactive():
    # 'next_bar_open' seats and --no-lag-aware-fill-delta take the raw path. Both models
    # coincide there, so the adjusted series must be the raw series — recorded explicitly,
    # never None-by-omission (a None would read as "no evidence" to #1246's labeling tool).
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5017.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    acc = xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20, lag_aware=False)
    assert acc["median_entry_fill_delta_ticks_adj"] == acc["median_entry_fill_delta_ticks_raw"]
    assert acc["median_exit_fill_delta_ticks_adj"] == acc["median_exit_fill_delta_ticks_raw"] == 12.0
    assert acc["n_scored_pairs"] == 20


def test_1245_dump_pairs_off_emits_nothing(capsys):
    # Acceptance criterion: absent the flag, stdout is byte-identical to before.
    _1245_lagged_acc(dump_pairs=False)
    assert capsys.readouterr().out == ""


def test_1245_dump_pairs_on_emits_one_line_per_scored_pair(capsys):
    acc = _1245_lagged_acc(dump_pairs=True, seat_id=588)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR ")]
    assert len(lines) == acc["n_scored_pairs"] == 20
    first = lines[0]
    # Every field #1246's classifiers need must be present and parseable.
    for token in ("seat=588", "sess=2026-01-01", "tier=", "dir=L", "basis=",
                  "bt_e=", "lv_e=", "bt_x=", "lv_x=",
                  "d_e=", "d_x=", "d_e_adj=", "d_x_adj=", "bt_t=", "lv_t=", "dt_s="):
        assert token in first, first
    fields = dict(tok.split("=", 1) for tok in first.split() if "=" in tok)
    assert float(fields["d_e"]) == 0.0            # raw entry delta
    assert float(fields["d_e_adj"]) == -12.0      # pure-adjusted entry delta
    assert float(fields["dt_s"]) == 3.0           # 1003.0 - 1000.0


def test_1245_reason_says_favorable_for_a_negative_median():
    # #1244: 8 of 10 breaching seats have FAVORABLE (negative) medians while the string
    # asserted "adverse", actively misdirecting triage. The gate is symmetric by design and
    # stays symmetric — only the wording is fixed.
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks=-12.0,
        median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "favorable fill drift" in reason, reason
    assert "adverse" not in reason, reason


def test_1245_reason_still_says_adverse_for_a_positive_median():
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks=12.0,
        median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0)
    assert status == "exec_failed", reason
    assert "adverse fill drift" in reason, reason


def test_1245_tail_reason_is_two_sided_not_adverse():
    # The tail guard's p95 is over abs(x) — a MAGNITUDE tail — so it cannot assert direction.
    # It now reports a two-sided tail and carries the signed median for the direction.
    status, reason = xv.decide_execution_verdict(
        0, 40, 0, 40, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks=0.0,
        median_exit_fill_delta_ticks=-1.0,
        max_fill_delta_ticks=8.0,
        exit_fill_delta_p95_ticks=44.0,
        fill_delta_tail_mult=4.0,
        fill_delta_tail_min_matched=20)
    assert status == "exec_failed", reason
    assert "fat two-sided fill-delta tail" in reason, reason
    assert "fat adverse slippage tail" not in reason, reason
    assert "favorable" in reason, reason           # signed median direction rides along


def test_1245_reason_renders_all_three_models():
    # _fmt_leg must show mixture (raw X / adj Y) so a breach is attributable from the reason
    # string alone — the thing whose absence made #1244 a hand-patching exercise.
    _status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks=-12.0,
        median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0,
        median_entry_fill_delta_ticks_raw=-25.06,
        median_entry_fill_delta_ticks_adj=-4.45)
    assert "raw -25.06" in reason, reason
    assert "adj -4.45" in reason, reason


def test_1245_verdict_invariance_new_kwargs_do_not_move_a_verdict():
    # Load-bearing: this issue is observability ONLY. Feeding the new adj medians must produce
    # the same (status, gate outcome) as omitting them — the wording differs, the verdict cannot.
    common = dict(
        median_entry_fill_delta_ticks=0.0,
        median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0,
        exit_fill_delta_p95_ticks=10.0,
        fill_delta_tail_mult=4.0,
        fill_delta_tail_min_matched=20)
    base_status, _ = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        **common)
    with_adj_status, _ = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks_adj=-999.0,   # absurd value; must not gate
        median_exit_fill_delta_ticks_adj=+999.0,
        **common)
    assert base_status == with_adj_status == "execution_verified"


def test_1245_dump_pairs_does_not_change_the_accumulator():
    # The dump is a print, not a computation. Every recorded number must be identical with
    # the flag on and off.
    off = _1245_lagged_acc(dump_pairs=False)
    on = _1245_lagged_acc(dump_pairs=True, seat_id=1)
    assert off == on


def test_1265_dump_pairs_emits_the_gated_value_selected_by_the_mixture(capsys):
    # #1247: this test characterises the pre-#1247 MIN-ABS MIXTURE by name, so it is
    # pinned to evidence_based=False. That keeps it testing exactly what it claims and
    # doubles as the regression test for --no-evidence-based-fill-model, the one-cycle
    # rollback lever. The evidence-based path is covered by the #1247 suite.
    # #1265 pins the selected gate value, not merely its raw/pure-adjusted inputs: this lagged
    # fixture has raw entry 0.0t and pure-adjusted entry -12.0t, so the min-abs mixture selects raw.
    _1245_lagged_acc(dump_pairs=True, seat_id=588, evidence_based=False)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR "))
    fields = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
    assert "d_e_gate" in fields and "d_x_gate" in fields
    assert float(fields["d_e_gate"]) == 0.0
    assert float(fields["d_e_gate"]) == float(fields["d_e"])
    assert float(fields["d_e_adj"]) == -12.0


def test_1265_dump_pairs_gate_matches_the_accumulator_the_gate_reads(capsys):
    # #1265 makes the dump an exact projection of the gate's appended series, so its per-pair
    # medians must equal the accumulator medians that decide_execution_verdict consumes.
    from statistics import median

    acc = _1245_lagged_acc(dump_pairs=True, seat_id=588)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR ")]
    fields = [dict(tok.split("=", 1) for tok in line.split() if "=" in tok) for line in lines]
    assert median(float(pair["d_e_gate"]) for pair in fields) == acc["median_entry_fill_delta_ticks"]
    assert median(float(pair["d_x_gate"]) for pair in fields) == acc["median_exit_fill_delta_ticks"]


def test_1265_dump_pairs_gate_follows_the_raw_branch_when_adjustment_is_inactive(capsys):
    # #1265 also covers the inactive else-branch: with lag_aware=False, gate values must be raw,
    # and the non-zero exit delta proves this is not a vacuous equality between zero-valued fields.
    tick = 0.25
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i, 5000.0 + i, 5017.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, tick, 180, True,
        min_matched=20, lag_aware=False, dump_pairs=True, seat_id=1265)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR ")]
    assert lines
    for line in lines:
        fields = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
        assert float(fields["d_e_gate"]) == float(fields["d_e"])
        assert float(fields["d_x_gate"]) == float(fields["d_x"])
        assert float(fields["d_x_gate"]) != 0.0


def test_1265_dump_pairs_gate_emit_does_not_change_the_accumulator():
    # #1265 is observability only: adding reads from the appended series and printing them must
    # leave every accumulator value—and therefore every eventual verdict input—unchanged.
    off = _1245_lagged_acc(dump_pairs=False)
    on = _1245_lagged_acc(dump_pairs=True, seat_id=1265)
    assert off == on


def test_1265_dump_gate_follows_a_swapped_entry_selection_model(monkeypatch, capsys):
    # This is the test #1265 exists for — a consumer that re-derives min(|d_e|,|d_e_adj|) would
    # still print 0.0 here and fail, rather than following the scorer's swapped selection model.
    monkeypatch.setattr(xv, "select_gated_entry_delta",
                        lambda raw, adj, **_kw: adj)  # #1247 widened the seam contract
    acc = _1245_lagged_acc(dump_pairs=True, seat_id=588)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR "))
    fields = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
    assert float(fields["d_e_gate"]) == -12.0
    assert float(fields["d_e"]) == 0.0
    assert float(fields["d_e_adj"]) == -12.0
    assert acc["median_entry_fill_delta_ticks"] == -12.0


def _1265_split_drift_acc(**kwargs):
    # Half the pairs fill their live entry 3.0 points high, half fill it clean. A CONSTANT entry
    # offset is absorbed by the session basis (both exit models then coincide and nothing is
    # observable), so the drift has to VARY across the pair set — that variation is what makes
    # the anchored exit model disagree with the raw one. Worked numbers: basis is the median
    # entry drift = 1.5, so EVERY pair reads raw exit +6.0t, while the anchored model reads
    # +12.0t on the drifted half and 0.0t on the clean half. The shipped min-abs model therefore
    # gates at 6.0t / 0.0t (median 3.0t) against a pure-anchored median of 6.0t.
    pairs = [_pair("Buy", "Buy", 5000.0 + i, 5020.0 + i,
                   5000.0 + i + (3.0 if i < 10 else 0.0), 5020.0 + i,
                   t_bt=1000.0, t_live=1003.0) for i in range(20)]
    return xv.accumulate_window(
        [_session(xv.date(2026, 1, 1), pairs, [5000, 5001])], 8, 0.25, 180, True,
        min_matched=20, lag_price_move_fn=lambda _a, _b: 3.0, **kwargs)


def test_1265_dump_gate_follows_a_swapped_exit_selection_model(monkeypatch, capsys):
    # Exit-leg mirror of the entry test. Under the SHIPPED min-abs model this fixture gates the
    # first pair at +6.0t (median 3.0t); a consumer re-deriving min(|d_x|,|d_x_adj|) would print
    # that and pass. Swap the seam and both the dump and the accumulator must move to the
    # anchored model — per pair (+12.0t) AND at the median (6.0t).
    monkeypatch.setattr(xv, "select_gated_exit_delta",
                        lambda raw, adj, **_kw: adj)  # #1247 widened the seam contract
    acc = _1265_split_drift_acc(dump_pairs=True, seat_id=1265)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PAIR "))
    fields = dict(tok.split("=", 1) for tok in line.split() if "=" in tok)
    assert float(fields["d_x_gate"]) == 12.0     # follows the swapped (anchored) model
    assert float(fields["d_x"]) == 6.0           # raw sibling unmoved
    assert float(fields["d_x_adj"]) == 12.0      # pure-anchored sibling unmoved
    assert acc["median_exit_fill_delta_ticks"] == 6.0


def test_1265_swapped_exit_fixture_separates_the_two_models_under_shipped_behavior():
    # #1247: this test characterises the pre-#1247 MIN-ABS MIXTURE by name, so it is
    # pinned to evidence_based=False. That keeps it testing exactly what it claims and
    # doubles as the regression test for --no-evidence-based-fill-model, the one-cycle
    # rollback lever. The evidence-based path is covered by the #1247 suite.
    # Guards the test above from going vacuous. If the shipped min-abs model ever started gating
    # this fixture at the anchored value, the swapped-model assertions would still pass while
    # proving nothing. Pin the un-swapped baseline the swap is measured against.
    acc = _1265_split_drift_acc(evidence_based=False)
    assert acc["median_exit_fill_delta_ticks"] == 3.0        # shipped min-abs mixture
    assert acc["median_exit_fill_delta_ticks_adj"] == 6.0    # pure-anchored model differs


def test_1265_adj_selection_counters_follow_the_seam_not_a_re_derivation(monkeypatch):
    # #1247: this test characterises the pre-#1247 MIN-ABS MIXTURE by name, so it is
    # pinned to evidence_based=False. That keeps it testing exactly what it claims and
    # doubles as the regression test for --no-evidence-based-fill-model, the one-cycle
    # rollback lever. The evidence-based path is covered by the #1247 suite.
    # Raised in independent review: n_entry_adj_selected / n_exit_adj_selected are the same class
    # of defect #1265 removes — they used to re-derive abs(adj) < abs(raw), so once the seam is
    # swapped they would keep describing the OLD model's selection. Under the shipped model this
    # fixture selects the adjusted value zero times; force the seam to always take it and the
    # counters must report all 20 pairs, on both legs.
    assert _1245_lagged_acc(evidence_based=False)["n_entry_adj_selected"] == 0  # mixture baseline
    monkeypatch.setattr(xv, "select_gated_entry_delta",
                        lambda raw, adj, **_kw: adj)  # #1247 widened the seam contract
    monkeypatch.setattr(xv, "select_gated_exit_delta",
                        lambda raw, adj, **_kw: adj)  # #1247 widened the seam contract
    acc = _1265_split_drift_acc(evidence_based=False)
    # Every pair's anchored exit differs from its raw exit here (+12.0t on the drifted half,
    # 0.0t on the clean half, against a uniform +6.0t raw), so a seam that always takes the
    # adjusted value is recorded as having done so on all 20 — on both legs.
    assert acc["n_entry_adj_selected"] == 20
    assert acc["n_exit_adj_selected"] == 20


def test_1265_selection_seam_is_the_shipped_min_abs_model():
    # #1265 keeps the named seam behavior-identical: ties retain the raw (first) value and a
    # strictly smaller adjusted magnitude wins, for both independently patchable gate legs.
    for selector in (xv.select_gated_entry_delta, xv.select_gated_exit_delta):
        assert selector(-3.0, 3.0) == -3.0
        assert selector(5.0, -2.0) == -2.0


def test_1245_verified_seat_reason_also_renders_all_three_models():
    # Caught in review: the two BREACH strings got the three-model rendering but the
    # execution_verified string did not. That is the seat-461 shape — a seat that PASSES while
    # one model zeroes a large divergence (exit Δ +0.00t, raw -25.06t) — i.e. exactly the
    # masked-false-pass class #1247 must surface. The passing string needs `adj` most of all.
    status, reason = xv.decide_execution_verdict(
        0, 20, 0, 20, 2, 3, False, None, 20, 0.90, 1, 3, 1.0, 0.10, 0, 0.50, None, 0, 1.0,
        median_entry_fill_delta_ticks=0.0,
        median_exit_fill_delta_ticks=0.0,
        max_fill_delta_ticks=8.0,
        median_exit_fill_delta_ticks_raw=-25.06,
        median_exit_fill_delta_ticks_adj=0.0)
    assert status == "execution_verified", reason
    assert "raw -25.06" in reason, reason


# ═══════════════════════════════════════════════════════════════════════════════
# #1339 — physical lag-price credit ceiling and late-entry diagnostics
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("entry_bar_secs", "expected"),
    [(60.0, 30.0), (300.0, 60.0), (900.0, 60.0)],
)
def test_1339_physical_entry_lag_caps_credit_below_every_real_bar(entry_bar_secs, expected):
    result = xv._physical_entry_lag_secs(entry_bar_secs)
    assert result == expected
    assert result > 0.0
    assert result < entry_bar_secs


def test_1339_physical_entry_lag_falls_back_for_invalid_bars():
    for value in (None, 0, float("nan"), "abc"):
        result = xv._physical_entry_lag_secs(value)
        assert result == xv.MEASURED_PHYSICAL_ENTRY_LAG_SECS
        assert result > 0.0


def _1339_pair_fields(lines):
    return {
        float(fields["dt_s"]): fields
        for fields in (
            dict(token.split("=", 1) for token in line.split() if "=" in token)
            for line in lines
            if line.startswith("PAIR ")
        )
    }


def test_1339_physical_clamp_preserves_one_bar_late_fill_delta_and_reports_it(capsys):
    # Pair B's live entry is exactly the market's +270s drift. Pair A's opposite frame
    # offset keeps the session basis at zero, so B's old-model credit can collapse to zero;
    # A is an on-time control whose selected delta must not move between models.
    on_time = _pair("Buy", "Buy", 100.0, 101.0, 97.3, 98.3, t_bt=0.0, t_live=10.0)
    one_bar_late = _pair("Buy", "Buy", 200.0, 201.0, 202.7, 203.7,
                         t_bt=1000.0, t_live=1270.0)
    sessions = [_session(xv.date(2026, 1, 1), [on_time, one_bar_late], [100.0, 101.0])]
    common = dict(
        min_matched=2,
        expected_lag_secs=300.0,
        physical_lag_secs=60.0,
        lag_price_move_fn=lambda t0, t1: (t1 - t0) * 0.01,
        backtest_entry_semantic="legacy",
        dump_pairs=True,
    )

    measured = xv.accumulate_window(
        sessions, 8, 0.01, 180, True, late_entry_clamp=True, **common)
    measured_fields = _1339_pair_fields(capsys.readouterr().out.splitlines())
    legacy = xv.accumulate_window(
        sessions, 8, 0.01, 180, True, late_entry_clamp=False, **common)
    legacy_fields = _1339_pair_fields(capsys.readouterr().out.splitlines())

    assert measured["late_entry_pairs"] == legacy["late_entry_pairs"] == 1
    assert measured["late_entry_rate"] == legacy["late_entry_rate"] == 0.5
    assert measured["physical_lag_secs"] == 60.0
    assert measured["late_entry_clamp"] is True
    assert legacy["physical_lag_secs"] == 480.0
    assert legacy["late_entry_clamp"] is False
    assert measured_fields[270.0]["late_entry"] == legacy_fields[270.0]["late_entry"] == "1"
    assert measured_fields[270.0]["entry_lateness_s"] == "+270.0"
    # The measured 60s credit leaves 210s of one-bar-late drift (60 ticks), which breaches
    # the 8-tick band. The legacy 480s credit reaches the full 270s and masks it as zero.
    assert abs(float(measured_fields[270.0]["d_e_gate"])) > 8.0
    assert float(legacy_fields[270.0]["d_e_gate"]) == 0.0
    # On-time pair A uses its actual 10s lag under both ceilings.
    assert measured_fields[10.0]["d_e_gate"] == legacy_fields[10.0]["d_e_gate"]


def test_1339_late_entry_rate_is_none_without_scored_pairs():
    acc = xv.accumulate_window([], 8, 0.25, 180, True)
    assert acc["late_entry_pairs"] == 0
    assert acc["late_entry_rate"] is None
    assert acc["median_entry_lateness_secs"] is None
    assert acc["p95_entry_lateness_secs"] is None


def test_1339_legacy_clamp_preserves_existing_accumulator_outputs():
    pairs = [_pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=10.0)]
    sessions = [_session(xv.date(2026, 1, 1), pairs, [100.0, 101.0])]
    common = dict(min_matched=1, expected_lag_secs=300.0,
                  lag_price_move_fn=lambda t0, t1: (t1 - t0) * 0.01,
                  backtest_entry_semantic="legacy")
    omitted = xv.accumulate_window(sessions, 8, 0.25, 180, True, **common)
    legacy = xv.accumulate_window(
        sessions, 8, 0.25, 180, True,
        physical_lag_secs=60.0, late_entry_clamp=False, **common)
    for key in ("median_entry_fill_delta_ticks", "t0", "t1", "t2", "matched"):
        assert legacy[key] == omitted[key]


# ═══════════════════════════════════════════════════════════════════════════════
# #1323 step 2 — tier TIMING scored against the measured physical envelope,
# while PAIRING keeps the bar-wide window
# ═══════════════════════════════════════════════════════════════════════════════


def test_1323_classify_tier_timing_lag_defaults_to_expected_lag():
    # Omitting timing_lag_secs (and passing it as None) must be byte-identical to the
    # pre-#1323-step-2 behaviour, where the bar-wide pairing window also judged timing.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=270.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0) == "T1"
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0,
                                  timing_lag_secs=None) == "T1"


@pytest.mark.parametrize(
    ("entry_bar_secs", "t_live"),
    [(300.0, 270.0), (900.0, 870.0)],
)
def test_1323_one_bar_late_entry_no_longer_scores_timing_ok(entry_bar_secs, t_live):
    # A ~one-bar-late entry with otherwise CLEAN prices. The bar-wide window scores it
    # on-time (the flat [0, expected_lag] plateau); the measured envelope does not.
    # 15m is the starker case — the legacy window accepted up to +1080s.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=t_live)
    physical = xv._physical_entry_lag_secs(entry_bar_secs)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180,
                                  expected_lag_secs=entry_bar_secs) == "T1"
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180,
                                  expected_lag_secs=entry_bar_secs,
                                  timing_lag_secs=physical) == "T2"


@pytest.mark.parametrize("t_live", [-60.0, 0.0, 10.0, 60.0, 200.0])
def test_1323_on_time_and_fast_fills_unaffected_by_narrower_envelope(t_live):
    # The measured on-time population sits at ~10s median / 60.8s p90 (#1339), and the
    # window stays ASYMMETRIC — a FAST fill must not be demoted by recentring (#566 /
    # PR #717 CRITICAL). Everything inside [-tol, physical + tol] is still T1.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=t_live)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0,
                                  timing_lag_secs=60.0) == "T1"


def test_1323_narrower_timing_envelope_does_not_mask_a_price_divergence():
    # The narrower envelope only ever moves a pair T1 -> T2; a price breach is still T2.
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 106.0, t_bt=0.0, t_live=10.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180, expected_lag_secs=300.0,
                                  timing_lag_secs=60.0) == "T2"


def _1323_late_and_on_time_sessions():
    # Clean prices on BOTH pairs, so the tier is decided by timing alone.
    on_time = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, t_bt=0.0, t_live=10.0)
    one_bar_late = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0,
                         t_bt=1000.0, t_live=1270.0)
    return [_session(xv.date(2026, 1, 1), [on_time, one_bar_late], [100.0, 101.0])]


def test_1323_accumulate_window_demotes_one_bar_late_pair_and_counts_it():
    sessions = _1323_late_and_on_time_sessions()
    common = dict(min_matched=2, expected_lag_secs=300.0,
                  backtest_entry_semantic="next_bar_open")

    measured = xv.accumulate_window(sessions, 8, 0.25, 180, True,
                                    physical_lag_secs=60.0, **common)
    legacy = xv.accumulate_window(sessions, 8, 0.25, 180, True, physical_lag_secs=60.0,
                                  physical_timing_envelope=False, **common)

    # Mutation check on the fix itself: flip the one flag and the demotion disappears.
    assert (measured["t1"], measured["t2"]) == (1, 1)
    assert (legacy["t1"], legacy["t2"]) == (2, 0)
    assert measured["timing_demoted_pairs"] == 1
    assert legacy["timing_demoted_pairs"] == 0
    assert measured["tier_timing_lag_secs"] == 60.0
    assert legacy["tier_timing_lag_secs"] == 300.0
    assert measured["physical_timing_envelope"] is True
    assert legacy["physical_timing_envelope"] is False
    # PAIRING is untouched: the demoted pair is still MATCHED and reported, never dropped
    # into unmatched_live — that would turn a visible divergence into a silent one.
    assert measured["matched"] == legacy["matched"] == 2
    assert measured["unmatched_live"] == legacy["unmatched_live"] == 0
    # It is also still counted by the #1339 late-entry reporting, under both models.
    assert measured["late_entry_pairs"] == legacy["late_entry_pairs"] == 1


def test_1323_missing_physical_input_preserves_bar_wide_timing_judgment():
    # Fail-safe: no physical envelope available -> byte-identical to the legacy judgment.
    sessions = _1323_late_and_on_time_sessions()
    common = dict(min_matched=2, expected_lag_secs=300.0,
                  backtest_entry_semantic="next_bar_open")
    acc = xv.accumulate_window(sessions, 8, 0.25, 180, True, **common)
    assert acc["tier_timing_lag_secs"] == 300.0
    assert acc["timing_demoted_pairs"] == 0
    assert (acc["t1"], acc["t2"]) == (2, 0)


def test_1323_expected_entry_lag_still_returns_the_bar_period_for_pairing(monkeypatch):
    # The #1323-step-2 correction is to the PREMISE and the consumers, not the return: the
    # pairing window must stay bar-wide or a late execution vanishes into unmatched_live.
    _inject_fake_strategy_registry(monkeypatch, ["1m"])
    lag = xv._expected_entry_lag_secs("stoch_pop", {"base_timeframe": "5m"})
    assert lag == 300.0
    assert xv._physical_entry_lag_secs(lag) < lag
