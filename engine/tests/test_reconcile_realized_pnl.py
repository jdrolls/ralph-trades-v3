"""Tests for scripts/reconcile_realized_pnl.py (#814).

Covers the pure `_evaluate` classifier: the SI seat-348 divergence (-$800 booked vs
-$450 truth), the short-position case, the within-threshold no-op, the fail-safe skip
branches (no matched fills, sanity-mismatch, degenerate), and idempotency after a
correction. `_evaluate` is pure (no DB), so these run anywhere; the script imports
sqlalchemy lazily inside the DB functions, so module load needs no DB stack.
"""
import importlib.util
import os
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "reconcile_realized_pnl.py")
_spec = importlib.util.spec_from_file_location("reconcile_realized_pnl_under_test", _MOD_PATH)
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)


def _row(**kw):
    """A candidate row (attr access, matching _row_get's getattr path). Defaults to the
    materialized SI seat-348 case: stored -$800, true -$450."""
    base = dict(
        pos_id=6819, live_strategy_id=348, contract_symbol="SI",
        quantity=2, point_value=5000.0, stored_pnl=-800.0,
        stored_entry=59.75, stored_exit=59.67,
        real_entry=59.715, real_exit=59.67,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_si_case_divergent_true_minus_450():
    status, true_pnl, diff = rc._evaluate(_row(), 50.0)
    assert status == "divergent"
    assert abs(true_pnl - (-450.0)) < 1e-6   # (59.67-59.715)*2*5000
    assert abs(diff - 350.0) < 1e-6          # true - stored = -450 - (-800)


def test_short_position_divergent():
    # qty=-2: stored (59.79-59.75)*-2*5000 = -400; true (59.79-59.715)*-2*5000 = -750.
    row = _row(quantity=-2, stored_entry=59.75, stored_exit=59.79, stored_pnl=-400.0,
               real_entry=59.715, real_exit=59.79)
    status, true_pnl, diff = rc._evaluate(row, 50.0)
    assert status == "divergent"
    assert abs(true_pnl - (-750.0)) < 1e-6
    assert abs(diff - (-350.0)) < 1e-6


def test_within_threshold_is_ok():
    # real_entry 59.751 -> true (59.67-59.751)*2*5000 = -810; |diff|=10 < 50.
    row = _row(real_entry=59.751, real_exit=59.67)
    status, true_pnl, diff = rc._evaluate(row, 50.0)
    assert status == "ok"
    assert abs(true_pnl - (-810.0)) < 1e-6
    assert abs(diff - (-10.0)) < 1e-6


def test_skip_no_fills_when_entry_unmatched():
    assert rc._evaluate(_row(real_entry=None), 50.0)[0] == "skip_no_fills"
    assert rc._evaluate(_row(real_exit=None), 50.0)[0] == "skip_no_fills"


def test_skip_sanity_when_stored_prices_do_not_reproduce_stored_pnl():
    # stored prices (59.75/59.67)*2*5000 = -800, but stored_pnl claims -999 -> the
    # point_value can't be trusted -> DEFER (never miscorrect).
    assert rc._evaluate(_row(stored_pnl=-999.0), 50.0)[0] == "skip_sanity"


def test_skip_degenerate_qty_zero_or_missing_pv():
    assert rc._evaluate(_row(quantity=0), 50.0)[0] == "skip_degenerate"
    assert rc._evaluate(_row(point_value=None), 50.0)[0] == "skip_degenerate"
    assert rc._evaluate(_row(point_value=0), 50.0)[0] == "skip_degenerate"
    assert rc._evaluate(_row(stored_pnl=None), 50.0)[0] == "skip_degenerate"


def test_idempotent_after_correction():
    # After a correction the stored prices == the matched fills and stored_pnl == true:
    # sanity passes, diff 0 -> 'ok', so a re-run corrects nothing.
    row = _row(stored_entry=59.715, stored_exit=59.67, stored_pnl=-450.0,
               real_entry=59.715, real_exit=59.67)
    status, _t, diff = rc._evaluate(row, 50.0)
    assert status == "ok"
    assert abs(diff) < 1e-6


def test_threshold_is_inclusive_boundary():
    # diff exactly == threshold is NOT divergent (strict >). true -750 vs stored -800 = 50.
    row = _row(real_entry=59.725, real_exit=59.67)  # (59.67-59.725)*2*5000 = -550? recompute
    # (59.67-59.725) = -0.055; *2*5000 = -550; diff = -550-(-800)=250 -> divergent at 50.
    # Use an exact-50 construction instead:
    row = _row(stored_pnl=-800.0, real_entry=59.745, real_exit=59.67)
    # true = (59.67-59.745)*2*5000 = (-0.075)*10000 = -750; diff = 50 exactly.
    status, true_pnl, diff = rc._evaluate(row, 50.0)
    assert abs(true_pnl - (-750.0)) < 1e-6
    assert abs(diff - 50.0) < 1e-6
    assert status == "ok"   # strict > threshold, so exactly 50 is NOT divergent
