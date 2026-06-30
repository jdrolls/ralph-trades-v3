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
from unittest.mock import patch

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
        real_entry_qty=2, real_exit_qty=2,   # matched fills sum to the position's qty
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


def test_skip_qty_mismatch_when_matched_fills_underaccount():
    """PR #817 Forge HIGH: matched fills that don't sum to the position's contract
    count on a leg (partial / over-matched linkage) -> DEFER, never miscorrect."""
    # Only 1 of the 2 entry contracts linked -> a weighted price over the wrong count.
    assert rc._evaluate(_row(real_entry_qty=1), 50.0)[0] == "skip_qty_mismatch"
    assert rc._evaluate(_row(real_exit_qty=1), 50.0)[0] == "skip_qty_mismatch"
    # Over-matched (a neighbor/prior fill bled in) -> DEFER too.
    assert rc._evaluate(_row(real_entry_qty=3), 50.0)[0] == "skip_qty_mismatch"
    # Missing qty (NULL sum) -> DEFER.
    assert rc._evaluate(_row(real_entry_qty=None), 50.0)[0] == "skip_qty_mismatch"
    # Short position with both legs fully accounted -> NOT a mismatch.
    row = _row(quantity=-2, real_entry_qty=2, real_exit_qty=2,
               stored_entry=59.75, stored_exit=59.79, stored_pnl=-400.0,
               real_entry=59.715, real_exit=59.79)
    assert rc._evaluate(row, 50.0)[0] == "divergent"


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


# ---------------------------------------------------------------------------
# run() / verify money-path orchestration (#817 Forge MED). _FakeDB routes by
# the bound-param keys (no SQL-string inspection), so it is pollution-immune.
# ---------------------------------------------------------------------------

class _FakeResult:
    def __init__(self, rowcount=None):
        self.rowcount = rowcount


class _FakeDB:
    def __init__(self, update_rowcount=1):
        self.update_rowcount = update_rowcount
        self.updates = []
        self.audits = []
        self.committed = False

    def execute(self, stmt, params=None):
        p = params or {}
        if "rpnl" in p:            # UPDATE live_positions
            self.updates.append(p)
            return _FakeResult(rowcount=self.update_rowcount)
        if "reason" in p:          # INSERT nt_rejection_events
            self.audits.append(p)
            return _FakeResult(rowcount=1)
        return _FakeResult()

    def commit(self):
        self.committed = True


def _args(apply=False, threshold_usd=50.0):
    return SimpleNamespace(apply=apply, threshold_usd=threshold_usd,
                           position_id=None, since="2026-06-30", limit=None)


def test_run_apply_corrects_only_clean_divergent_and_audits():
    rows = [
        _row(pos_id=6819),                                     # divergent, qty clean -> correct
        _row(pos_id=700, real_entry_qty=1),                    # qty mismatch -> DEFER
        _row(pos_id=701, real_entry=59.751, real_exit=59.67),  # within threshold -> ok
        _row(pos_id=702, real_entry=None),                     # no fills -> DEFER
    ]
    db = _FakeDB()
    with patch.object(rc, "_load_candidates", return_value=rows):
        counts = rc.run(db, _args(apply=True))
    assert counts["examined"] == 4
    assert counts["divergent"] == 1
    assert counts["corrected"] == 1
    assert counts["skip_qty_mismatch"] == 1
    assert counts["ok"] == 1
    assert counts["skip_no_fills"] == 1
    # Exactly the one clean divergent position was written + audited + committed.
    assert len(db.updates) == 1
    assert db.updates[0]["pid"] == 6819
    assert abs(db.updates[0]["rpnl"] - (-450.0)) < 1e-6
    assert abs(db.updates[0]["entry"] - 59.715) < 1e-6
    assert abs(db.updates[0]["exit"] - 59.67) < 1e-6
    assert len(db.audits) == 1
    assert db.audits[0]["pos"] == 6819
    assert db.committed is True


def test_run_dry_run_writes_nothing():
    db = _FakeDB()
    with patch.object(rc, "_load_candidates", return_value=[_row()]):
        counts = rc.run(db, _args(apply=False))
    assert counts["divergent"] == 1 and counts["corrected"] == 0
    assert db.updates == [] and db.audits == [] and db.committed is False


def test_run_rowcount_not_one_does_not_audit_or_count_corrected():
    """A 0-row UPDATE (row changed concurrently) must NOT audit or count corrected."""
    db = _FakeDB(update_rowcount=0)
    with patch.object(rc, "_load_candidates", return_value=[_row()]):
        counts = rc.run(db, _args(apply=True))
    assert counts["divergent"] == 1
    assert counts["corrected"] == 0
    assert db.audits == []


def test_verify_reconciliation_true_when_no_residual_else_false():
    corrected = _row(stored_entry=59.715, stored_exit=59.67, stored_pnl=-450.0,
                     real_entry=59.715, real_exit=59.67)
    with patch.object(rc, "_load_candidates", return_value=[corrected]):
        assert rc.verify_reconciliation(_FakeDB(), _args()) is True
    with patch.object(rc, "_load_candidates", return_value=[_row()]):
        assert rc.verify_reconciliation(_FakeDB(), _args()) is False
