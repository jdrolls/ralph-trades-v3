"""#1174 — execution_verify is a pure execution-FIDELITY gate.

Verification answers "does live execute like the backtest?" ONLY. The #736 realized-P&L gates
(net-P&L floor #10 + edge-capture fraction #11) and the legacy t1_rate tick-band gate are REMOVED;
the seat-level regime (#3), session (#4), and unscorable-rate (#7) gates are DEMOTED to diagnostics.
What remains gating: T0 quarantine (#1), min-matched floor (#2), backtest coverage (#5, under-
execution), unmatched-live rate (#6, over-execution), and the fill-delta CENTER (#8/#9 median) +
TAIL (#9b p95) price-fidelity checks. Profitability is decided later, at strategy SELECTION.

These are the §5 regression tests from the spec. Pure decide_execution_verdict() unit tests.

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify.py -q
"""
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "ev", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

BAND = 8.0  # DEFAULT_MAX_FILL_DELTA_TICKS


def _verdict(**kw):
    """decide_execution_verdict with faithful defaults; override per test.

    Defaults describe a clean, faithful, verifiable seat: no T0, enough matched trades, full
    coverage, no overtrading, small in-band fill deltas, benign p95 tail.
    """
    base = dict(
        t0=0, t1=12, t2=0, matched=12, regimes=2, sessions=3, roll_intersected=True, pnl_gap=None,
        min_matched=10, t1_rate_threshold=0.90, min_regimes=2, min_sessions=3,
        coverage=1.0, coverage_min=0.10,
        unmatched_live=0, unmatched_live_rate_max=0.50,
        matched_unscorable=0, uncomputable_rate_max=0.50,
        live_pnl=None, bt_pnl=None,
        median_entry_fill_delta_ticks=1.0, median_exit_fill_delta_ticks=1.0,
        max_fill_delta_ticks=BAND,
        entry_fill_delta_p95_ticks=2.0, exit_fill_delta_p95_ticks=2.0,
        fill_delta_tail_mult=4.0,  # #1174 §6-calibrated default
    )
    base.update(kw)
    return ev.decide_execution_verdict(
        base.pop("t0"), base.pop("t1"), base.pop("t2"), base.pop("matched"),
        base.pop("regimes"), base.pop("sessions"), base.pop("roll_intersected"),
        base.pop("pnl_gap"), base.pop("min_matched"), base.pop("t1_rate_threshold"),
        base.pop("min_regimes"), base.pop("min_sessions"),
        **base,
    )


def test_1_faithful_but_unprofitable_verifies():
    # THE POINT of #1174: a faithful seat that lost money now verifies (was exec_failed on the
    # #736 P&L floor). matched=12, T0=0, in-band fill deltas, coverage 0.5, unmatched_live_rate 0.2,
    # net-negative P&L (live -50, bt -40).
    status, reason = _verdict(
        coverage=0.5, unmatched_live=3,  # 3/(12+3) = 0.20 unmatched_live_rate
        live_pnl=-50.0, bt_pnl=-40.0)
    assert status == "execution_verified", reason


def test_2_fill_delta_drift_still_fails():
    # The median CENTER fidelity check (#8) is kept: entry median at band+1 exec_fails.
    # #1393: matched raised 12 -> 25 so the seat clears the median gate's new evidence floor
    # (DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED = 20). At the old default matched=12 this same
    # breach now DEFERS rather than exec_failing — a 12-sample median of the measured fleet
    # fill-delta distribution false-fires ~17% of the time on a seat whose true median is
    # inside the band. That below-floor defer is asserted in
    # test_execution_verify_median_min_matched.py; this test pins that a breach on ADEQUATE
    # evidence still fails, which is the property #8 exists for.
    status, reason = _verdict(matched=25, t1=25, median_entry_fill_delta_ticks=BAND + 1)
    assert status == "exec_failed", reason
    assert "median entry fill delta" in reason


def test_3_fat_tail_fails_even_with_good_median():
    # The tail guard (#9b): a clean median but a p95 beyond tail_mult x band exec_fails. tail_mult
    # 4.0 x band 8 = 32; p95 40 > 32 -> fail, even though the median is ~0. (A p95 just over the old
    # 2.0x threshold of 16-32 now correctly PASSES — the §6 recalibration.)
    # #1178: matched set to 25 (>= the tail-guard floor) so the tail actually gates — the "genuine
    # fat tail at large N" case. At the small default matched=12 the tail is now a no-op (test_9b_*).
    status, reason = _verdict(
        matched=25, t1=25,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=40.0, exit_fill_delta_p95_ticks=2.0)
    assert status == "exec_failed", reason
    assert "p95" in reason and "tail" in reason


def test_9b_small_n_fat_single_fill_verifies():
    # #1178: small matched-N (12 < floor 20) with a fat single-fill p95 (40 > 4x band 32) must NOT
    # exec_fail — at small N p95 ≈ the worst 1 fill, an outlier/linkage artifact, not a real tail.
    # The median is clean, so with the tail guard inactive below the floor the seat VERIFIES.
    status, reason = _verdict(
        matched=12, t1=12,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=40.0, exit_fill_delta_p95_ticks=2.0)
    assert status == "execution_verified", reason


def test_9b_large_n_genuine_fat_tail_still_fails():
    # #1178: at large matched-N (25 >= floor 20) a genuine fat tail (p95 40 > 32) STILL exec_fails —
    # the floor removes small-N sensitivity without weakening the guard where p95 is representative.
    status, reason = _verdict(
        matched=25, t1=25,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=40.0, exit_fill_delta_p95_ticks=2.0)
    assert status == "exec_failed", reason
    assert "p95" in reason and "tail" in reason


def test_9b_floor_boundary_exact_gates():
    # #1178: matched == floor (20) is inclusive — the tail guard is active at exactly the floor.
    status, reason = _verdict(
        matched=20, t1=20, fill_delta_tail_min_matched=20,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=40.0, exit_fill_delta_p95_ticks=2.0)
    assert status == "exec_failed", reason
    # matched == floor - 1 (19) is below the floor -> tail inactive -> verifies.
    status2, reason2 = _verdict(
        matched=19, t1=19, fill_delta_tail_min_matched=20,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=40.0, exit_fill_delta_p95_ticks=2.0)
    assert status2 == "execution_verified", reason2


def test_3b_moderate_tail_under_4x_now_passes():
    # #1174 §6 recalibration: a p95 of 20t (over the old 2.0x=16 threshold, under the new 4.0x=32)
    # now VERIFIES — this is the small-N outlier-sensitivity the dry-run surfaced.
    status, reason = _verdict(
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=20.0, exit_fill_delta_p95_ticks=20.0)
    assert status == "execution_verified", reason


def test_4_overtrading_still_defers():
    # unmatched_live rate > 0.50 (#6) -> verifying (can't assess fidelity of unmapped trades).
    status, reason = _verdict(unmatched_live=18)  # 18/(12+18) = 0.60 > 0.50
    assert status == "verifying", reason
    assert "unmatched_live" in reason


def test_5_under_execution_still_defers():
    # coverage < 0.10 (#5) -> verifying (executed too small a share of BT signals to trust).
    status, reason = _verdict(coverage=0.05)
    assert status == "verifying", reason
    assert "coverage" in reason


def test_6_demoted_gates_do_not_gate():
    # #3 regimes, #4 sessions demoted: a single-regime, single-session seat still verifies at the
    # seat level, and both counts remain present in the (non-gating) diagnostic reason string.
    status, reason = _verdict(regimes=1, sessions=1)
    assert status == "execution_verified", reason
    assert "regimes 1" in reason and "sessions 1" in reason


def test_7_t0_still_quarantines():
    # A fatal T0 divergence (#1) quarantines before everything — "a T0 never rides through".
    status, reason = _verdict(t0=1)
    assert status == "quarantined", reason


def test_8_insufficient_sample_still_defers():
    # matched below the min_matched floor (#2) -> verifying (not enough evidence to trust the stat).
    status, reason = _verdict(matched=5, t1=5)
    assert status == "verifying", reason


def test_unscorable_rate_demoted_does_not_gate():
    # #7 demoted: a mostly-unscorable seat (15 of 20 paired trades single-leg) no longer defers.
    status, reason = _verdict(matched=20, t1=20, matched_unscorable=15)
    assert status == "execution_verified", reason
