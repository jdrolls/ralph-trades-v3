#!/usr/bin/env python3
"""Unit tests for the pure core of session_grid_score.py (#598 P1 CORE).

Covers the DB/engine-free core: Šidák correction, in-sample window selection, the
selection-aware verdict gate (fakes isolate the gate; one integration test wires the REAL
edge_validate primitives), and the canonical session.et_in_window. All heavy imports in
session_grid_score / edge_validate / session are lazy or stdlib-only, so this imports on a
depless Mac py3.9.

Run:  python3 scripts/__tests__/test_session_grid_score.py   (also pytest-collectable)
"""
import contextlib
import inspect
import io
import math
import os
import sys
import types
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "engine"))

import session_grid_score as sgs  # noqa: E402
from src.live.session import et_in_window, SESSION_GRID_VERSION  # noqa: E402


# --------------------------------------------------------------------------- #
# Fakes — isolate the verdict ORCHESTRATION from the stat primitives.
# --------------------------------------------------------------------------- #

def _make_fake_ci(table):
    """table: dict id(list) -> (exp, ci_low, n). Records (id, confidence) per call so a
    test can assert the Šidák confidence the window CI was computed at."""
    calls = []

    def ci(profits, confidence):
        calls.append((id(profits), confidence))
        return table.get(id(profits), (None, None, 0))

    ci.calls = calls
    return ci


def _make_fake_edge(result=("edge_validated", "ok")):
    seen = []

    def edge(oos_exp, oos_ci, oos_n, in_exp, min_oos, frac):
        seen.append((oos_exp, oos_ci, oos_n, in_exp, min_oos, frac))
        return result

    edge.seen = seen
    return edge


# --------------------------------------------------------------------------- #
# sidak_confidence
# --------------------------------------------------------------------------- #

def test_sidak_confidence():
    assert sgs.sidak_confidence(0.95, 1) == 0.95          # K=1 -> no correction
    assert sgs.sidak_confidence(0.95, 0) == 0.95          # K floored to 1
    v5 = sgs.sidak_confidence(0.95, 5)
    assert abs(v5 - 0.95 ** (1.0 / 5)) < 1e-12
    # Higher K -> higher per-window confidence -> WIDER CI (stricter). Direction matters.
    assert v5 > 0.95
    assert sgs.sidak_confidence(0.95, 10) > v5


# --------------------------------------------------------------------------- #
# select_best_window
# --------------------------------------------------------------------------- #

def test_select_best_window():
    ins = {
        "GLOBEX": [1.0] * 100,       # baseline excluded from candidacy
        "RTH":    [1.0] * 30,        # candidate (>=20)
        "OVERLAP": [3.0] * 30,       # candidate, highest in-sample expectancy
        "LONDON": [2.0] * 19,        # NOT a candidate (19 < 20)
        "ASIA":   [],                # no data
    }
    best, k = sgs.select_best_window(ins, "GLOBEX", min_insample_trades=20)
    assert best == "OVERLAP"
    assert k == 2                    # RTH + OVERLAP only

    # K=0 when no window clears the floor.
    best0, k0 = sgs.select_best_window({"GLOBEX": [1.0] * 100, "RTH": [9.0] * 5}, "GLOBEX", 20)
    assert best0 is None and k0 == 0

    # Deterministic tie-break: equal in-sample expectancy -> alphabetically-first window.
    best_tie, k_tie = sgs.select_best_window(
        {"GLOBEX": [1.0] * 100, "RTH": [2.0] * 30, "ASIA": [2.0] * 30}, "GLOBEX", 20)
    assert best_tie == "ASIA" and k_tie == 2


# --------------------------------------------------------------------------- #
# decide_session_verdict — fakes isolate the gate
# --------------------------------------------------------------------------- #

def _sessions(base_in, base_oos, win_name, win_in, win_oos):
    return {
        "GLOBEX": {"insample": base_in, "oos": base_oos},
        win_name: {"insample": win_in, "oos": win_oos},
    }

def test_verdict_baseline_uncomputable_defers():
    # #610: the baseline-OOS defer is the TRANSIENT class — it MUST stay a NULL benign defer
    # (scored=False) so the winner re-scores when more OOS data accrues. It is NOT the permanent
    # <2-in-sample sentinel (that one is terminal GLOBEX; see
    # test_compute_session_score_permanent_defer_sentinel). The #610 care note: never stamp an
    # OOS-growth defer terminal.
    base_oos = [0.0] * 10
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [2.0] * 30, [2.0] * 60)
    ci = _make_fake_ci({id(base_oos): (None, None, 0)})    # baseline OOS uncomputable
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_baseline_oos_trades=50)
    assert r["scored"] is False and r["is_error_defer"] is False
    assert r["best_session"] is None


def test_verdict_baseline_too_few_oos_defers():
    # #610: TRANSIENT (OOS-growth) defer — stays NULL/benign so it retries as OOS data accrues.
    # Deliberately UNCHANGED by the #610 defer-exit sentinel (which only stamps the PERMANENT
    # fixed-in-sample <2-trade case terminal).
    base_oos = [1.0] * 40
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [2.0] * 30, [2.0] * 60)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 40)})     # n=40 < min 50
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_baseline_oos_trades=50)
    assert r["scored"] is False and r["is_error_defer"] is False


def test_compute_session_score_permanent_defer_sentinel():
    """#610: the PERMANENT <2-in-sample benign condition (validation requested but the in-sample
    is too small to carve the SELECT-VALIDATION holdout -> val_boundary=None on a FIXED discovery
    boundary) now returns a TERMINAL sentinel — scored=True, best_session=GLOBEX, sessions_tried=0,
    is_error_defer=False — so persist_chunk WRITES it (session_scored_at set) and the winner LEAVES
    the oldest-first cohort, instead of re-burning a full backtest every night (head-of-line
    starvation). Drives the REAL compute_session_score; the engine backtest + the pandas split are
    stubbed so the sentinel branch is reached depless (restored in finally; pollution-immune)."""
    try:
        import edge_validate as ev
    except Exception as exc:                       # depless Mac w/o edge_validate deps -> dora runs it
        print(f"    (skip: edge_validate import: {exc})")
        return

    class _DF:                                     # minimal trades_df: non-empty + has EntryTime col
        columns = ["EntryTime", "Profit"]
        def __len__(self): return 1

    class _Args:
        validation_frac = 0.3                      # >0 -> the holdout/validation path is active

    saved_bt = ev.run_full_backtest
    saved_split = sgs._split_trades_by_session
    # backtest -> a trivial frame; split -> val_boundary=None (the <2-in-sample carve failure).
    ev.run_full_backtest = lambda *a, **k: {"trades_df": _DF()}
    sgs._split_trades_by_session = lambda df, b, vf: ({}, False, None)
    try:
        winner = {"id": "w-perm-defer", "strategy_type_id": "donchian",
                  "instrument_id": "MNQ", "parameters": {},
                  "discovery_data_end": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        r = sgs.compute_session_score(winner, _Args(), slippage_eta=0.0)
    finally:
        ev.run_full_backtest = saved_bt
        sgs._split_trades_by_session = saved_split

    assert r["scored"] is True, r["reason"]
    assert r["best_session"] == "GLOBEX"           # == sgs.BASELINE_SESSION
    assert r["sessions_tried"] == 0
    assert r["is_error_defer"] is False
    assert "sentinel" in r["reason"]


def test_zero_trade_backtest_returns_terminal_sentinel():
    try:
        import edge_validate as ev
    except Exception as exc:
        print(f"    (skip: edge_validate import: {exc})")
        return

    class _DF:
        columns = ["EntryTime", "Profit"]
        def __len__(self): return 0

    saved_bt = ev.run_full_backtest
    ev.run_full_backtest = lambda *a, **k: {
        "trades_df": _DF(),
        "zero_trade_diag": {"entry_signals": 73, "session_blocked": 73},
    }
    try:
        winner = {"id": "w-zero-trades", "strategy_type_id": "session_mom",
                  "instrument_id": "GC.v.0", "parameters": {},
                  "discovery_data_end": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        r = sgs.compute_session_score(winner, object(), slippage_eta=0.0)
    finally:
        ev.run_full_backtest = saved_bt

    # Must be terminal or head-of-line starvation re-burns a full backtest nightly forever.
    assert r["scored"] is True, r["reason"]
    assert r["best_session"] == "GLOBEX"
    assert r["sessions_tried"] == 0
    assert r["is_error_defer"] is False
    assert r["verdict_kind"] == "sentinel"
    assert "73" in r["reason"] and "session-close" in r["reason"]


def test_malformed_backtest_shape_still_error_defers():
    try:
        import edge_validate as ev
    except Exception as exc:
        print(f"    (skip: edge_validate import: {exc})")
        return

    class _DF:
        columns = ["Profit"]
        def __len__(self): return 1

    saved_bt = ev.run_full_backtest
    ev.run_full_backtest = lambda *a, **k: {"trades_df": _DF()}
    try:
        winner = {"id": "w-malformed", "strategy_type_id": "session_mom",
                  "instrument_id": "GC.v.0", "parameters": {},
                  "discovery_data_end": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        r = sgs.compute_session_score(winner, object(), slippage_eta=0.0)
    finally:
        ev.run_full_backtest = saved_bt

    assert r["is_error_defer"] is True
    assert r["scored"] is False


def test_zero_trade_detail_wording():
    assert sgs._zero_trade_detail(None) == "no diagnostic"
    assert sgs._zero_trade_detail({}) == "no diagnostic"
    assert sgs._zero_trade_detail({"entry_signals": 0, "session_blocked": 0}) == "0 entry signals"
    assert "all 73 entry signals blocked by the 16:59-ET session-close mask" in sgs._zero_trade_detail(
        {"entry_signals": 73, "session_blocked": 73})
    assert "73 entry signals, 40 session-blocked, 0 completed trades" in sgs._zero_trade_detail(
        {"entry_signals": 73, "session_blocked": 40})


def test_convergence_permanent_defers_leave_cohort():
    """#610: convergence on a FIXED dataset. The default cohort = winners with session_scored_at
    IS NULL (mirrors _load_winners's WHERE), and a winner persists session_scored_at IFF its
    verdict is scored=True (persist_chunk only writes scored items). So the permanent sentinel
    (now scored=True) drains; error-defers + transient OOS-growth defers (scored=False) retry.
    The cohort STRICTLY decreases run1->run2, the permanent defer is specifically gone, and it
    then plateaus on the bounded retry set (never re-grows)."""
    # run-1 verdicts on a fixed winner-set — convergence depends only on the `scored` boolean.
    run1 = {
        "scorable":        {"scored": True,  "is_error_defer": False},  # a window or GLOBEX verdict
        "perm_sentinel":   {"scored": True,  "is_error_defer": False},  # #610 sentinel (was scored=False)
        "error_defer":     {"scored": False, "is_error_defer": True},   # must retry + feed the alarm
        "transient_defer": {"scored": False, "is_error_defer": False},  # baseline-OOS<min (OOS-growth)
    }
    persisted = {w for w, v in run1.items() if v["scored"]}      # persist_chunk writes scored only
    cohort_before = set(run1)                                    # all start session_scored_at NULL
    cohort_after = {w for w in run1 if w not in persisted}       # NULL == not persisted
    assert cohort_after < cohort_before                          # STRICT subset == strictly decreases
    assert "perm_sentinel" not in cohort_after                  # the #610 fix: permanent defer drained
    assert "scorable" not in cohort_after
    assert cohort_after == {"error_defer", "transient_defer"}    # only the retry set remains
    # run-2 on the SAME fixed dataset: the retry set never scores -> no new progress -> plateau.
    cohort_after2 = {w for w in cohort_after if not run1[w]["scored"]}
    assert cohort_after2 == cohort_after                         # bounded plateau; never re-grows
    # Pin the fix as the cause: a scored=False perm_sentinel would stay NULL and re-enter forever.
    assert run1["perm_sentinel"]["scored"] is True


def test_verdict_k_zero_falls_back_to_globex():
    base_oos = [1.0] * 60
    # window has too few in-sample trades -> K=0 -> baseline stands (but scored).
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [9.0] * 5, [9.0] * 60)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50)
    assert r["scored"] is True and r["best_session"] == "GLOBEX" and r["sessions_tried"] == 0


def test_verdict_baseline_insample_nonpositive_falls_back():
    base_oos = [1.0] * 60
    win_oos = [5.0] * 60
    # baseline in-sample <= 0 -> cannot anchor -> GLOBEX even though the window looks great.
    s = _sessions([-1.0] * 30, base_oos, "OVERLAP", [5.0] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (5.0, 4.0, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"


def test_verdict_window_passes_all_gates():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [3.0] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    edge = _make_fake_edge(("edge_validated", "ok"))
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   expectancy_bound_frac=0.5, base_ci_confidence=0.95)
    assert r["scored"] is True and r["best_session"] == "OVERLAP" and r["sessions_tried"] == 1
    # Šidák confidence used for the WINDOW CI == base^(1/K), K=1 -> 0.95.
    win_call = [c for c in ci.calls if c[0] == id(win_oos)]
    assert win_call and abs(win_call[-1][1] - 0.95) < 1e-12


def test_verdict_window_not_edge_validated_falls_back():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [3.0] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, -0.1, 60)})
    edge = _make_fake_edge(("edge_rejected", "ci includes zero"))
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_baseline_oos_trades=50)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"


def test_verdict_window_fails_baseline_anchor_floor():
    base_oos = [1.0] * 60
    win_oos = [4.0] * 60
    # baseline in-sample huge -> floor = 0.5*10 = 5; window OOS 4.0 < 5 -> GLOBEX,
    # even though edge_verdict (own anchor) is faked to pass.
    s = _sessions([10.0] * 30, base_oos, "OVERLAP", [4.0] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (4.0, 3.0, 60)})
    edge = _make_fake_edge(("edge_validated", "ok"))
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"


def test_verdict_window_fails_delta_gate():
    base_oos = [1.0] * 60
    win_oos = [0.6] * 60
    # floor passes (0.5*1.0=0.5, win 0.6>=0.5) and edge faked pass, but 0.6 <= baseline OOS 0.6.
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [0.6] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (0.6, 0.5, 60), id(win_oos): (0.6, 0.5, 60)})
    edge = _make_fake_edge(("edge_validated", "ok"))
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"


def test_verdict_sidak_confidence_scales_with_k():
    # 3 candidate windows -> K=3 -> the selected window's CI uses base^(1/3).
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = {
        "GLOBEX": {"insample": [1.0] * 30, "oos": base_oos},
        "RTH":    {"insample": [2.0] * 30, "oos": [2.0] * 60},
        "OVERLAP": {"insample": [3.0] * 30, "oos": win_oos},   # selected (highest in-sample)
        "LONDON": {"insample": [2.5] * 30, "oos": [2.5] * 60},
    }
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50)
    assert r["sessions_tried"] == 3 and r["best_session"] == "OVERLAP"
    win_call = [c for c in ci.calls if c[0] == id(win_oos)]
    assert win_call and abs(win_call[-1][1] - 0.95 ** (1.0 / 3)) < 1e-12


# --------------------------------------------------------------------------- #
# Integration: wire the REAL edge_validate primitives (verifier fidelity).
# --------------------------------------------------------------------------- #

def _real_fns():
    import edge_validate as ev
    ci = lambda profits, confidence: ev.compute_expectancy_ci(  # noqa: E731
        profits, confidence=confidence, n_boot=2000, seed=486)
    return ci, ev.decide_edge_verdict


def test_integration_real_edge_fns_validate_clear_winner():
    ci, edge = _real_fns()
    # A clearly-superior window: positive, tight, beats the baseline OOS and the floor.
    s = _sessions([1.0] * 30, [1.0] * 60, "OVERLAP", [3.0] * 30, [3.0] * 60)
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_windowed_oos_trades=50,
                                   min_baseline_oos_trades=50, expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "OVERLAP", r["reason"]


def test_integration_real_edge_fns_reject_overfit_window():
    ci, edge = _real_fns()
    # Window selected on a high in-sample expectancy (5.0) but its OOS collapses to 0.1 ->
    # the REAL decide_edge_verdict rejects it on its own within-bound anchor -> GLOBEX.
    s = _sessions([1.0] * 30, [1.0] * 60, "OVERLAP", [5.0] * 30, [0.1] * 60)
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_windowed_oos_trades=50,
                                   min_baseline_oos_trades=50, expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "GLOBEX", r["reason"]


def test_integration_real_edge_fns_defer_too_few_oos():
    ci, edge = _real_fns()
    # Window OOS has only 10 trades (< 50) -> edge DEFERs the window -> GLOBEX (baseline ok).
    s = _sessions([1.0] * 30, [1.0] * 60, "OVERLAP", [3.0] * 30, [3.0] * 10)
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_windowed_oos_trades=50,
                                   min_baseline_oos_trades=50, expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "GLOBEX", r["reason"]


# --------------------------------------------------------------------------- #
# canonical session.et_in_window + version constant
# --------------------------------------------------------------------------- #

def _et(h, m=0):
    return datetime(2026, 6, 1, h, m, tzinfo=ZoneInfo("America/New_York"))

def test_et_in_window_canonical():
    # RTH [09:30, 16:00)
    assert et_in_window(_et(9, 30), time(9, 30), time(16, 0)) is True
    assert et_in_window(_et(9, 29), time(9, 30), time(16, 0)) is False
    assert et_in_window(_et(16, 0), time(9, 30), time(16, 0)) is False   # end exclusive
    assert et_in_window(_et(15, 59), time(9, 30), time(16, 0)) is True
    # ASIA wrap [19:00, 04:00)
    assert et_in_window(_et(20, 0), time(19, 0), time(4, 0)) is True     # evening
    assert et_in_window(_et(2, 0), time(19, 0), time(4, 0)) is True      # after-midnight
    assert et_in_window(_et(4, 0), time(19, 0), time(4, 0)) is False     # end exclusive
    assert et_in_window(_et(12, 0), time(19, 0), time(4, 0)) is False    # midday excluded


def test_grid_version_present():
    assert isinstance(SESSION_GRID_VERSION, int) and SESSION_GRID_VERSION >= 1


# --------------------------------------------------------------------------- #
# Persist path — the rowcount==1 guard + per-winner-SAVEPOINT resilience.
# Fake db so the money-shaped write guard has real coverage (dry-run skips persist).
# sqlalchemy is stubbed only if absent (Mac); on dora the real module is used. Either way
# the fake db.execute ignores the statement and keys rowcount off params["wid"].
# --------------------------------------------------------------------------- #

def _ensure_sqlalchemy_stub():
    try:
        import sqlalchemy  # noqa: F401
    except ImportError:
        import types
        m = types.ModuleType("sqlalchemy")
        m.text = lambda s: s
        sys.modules["sqlalchemy"] = m


class _FakeNested:
    def __enter__(self): return self
    def __exit__(self, exc_type, exc, tb): return False   # propagate (real SAVEPOINT rolls back)


class _FakeRowResult:
    def __init__(self, rowcount): self.rowcount = rowcount


class _FakeDB:
    def __init__(self, rowcounts):
        self.rowcounts = rowcounts   # wid -> rowcount (default 1)
        self.committed = False
        self.executed = []           # list of params dicts
        self.statements = []         # list of SQL strings (sqlalchemy.text is stubbed -> str)
    def begin_nested(self): return _FakeNested()
    def execute(self, stmt, params):
        self.executed.append(params)
        self.statements.append(str(stmt))
        return _FakeRowResult(self.rowcounts.get(params["wid"], 1))
    def commit(self): self.committed = True


class _FakeDBCtx:
    def __init__(self, db): self.db = db
    def __enter__(self): return self.db
    def __exit__(self, *a): return False


def _fake_get_db(db):
    return lambda: _FakeDBCtx(db)


def test_persist_session_rowcount_guard():
    _ensure_sqlalchemy_stub()
    # rc==1 -> writes, no raise; the 4 columns are in the params.
    db1 = _FakeDB({"w1": 1})
    sgs._persist_session(db1, "w1", "OVERLAP", 3, 1, dry_run=False)
    p = db1.executed[0]
    assert p["bs"] == "OVERLAP" and p["k"] == 3 and p["gv"] == 1 and p["wid"] == "w1"
    # rc!=1 -> RuntimeError (mass-write / vanished-winner guard).
    try:
        sgs._persist_session(_FakeDB({"w2": 0}), "w2", "RTH", 2, 1, dry_run=False)
        assert False, "rc!=1 must raise"
    except RuntimeError:
        pass
    # rc is None (driver can't report) -> warn, NO raise.
    sgs._persist_session(_FakeDB({"w3": None}), "w3", "RTH", 1, 1, dry_run=False)
    # dry_run / db None -> true no-op (no execute).
    db_dry = _FakeDB({"w4": 5})
    sgs._persist_session(db_dry, "w4", "RTH", 1, 1, dry_run=True)
    assert db_dry.executed == []
    sgs._persist_session(None, "w5", "RTH", 1, 1, dry_run=False)   # no raise


def test_persist_chunk_isolates_failure_and_still_commits():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"good1": 1, "bad": 0, "good2": 1})
    computed = [
        {"winner_id": "good1", "scored": True, "best_session": "RTH", "sessions_tried": 1},
        {"winner_id": "bad",   "scored": True, "best_session": "OVERLAP", "sessions_tried": 2},
        {"winner_id": "good2", "scored": True, "best_session": "GLOBEX", "sessions_tried": 0},
        {"winner_id": "deferred", "scored": False, "best_session": None, "sessions_tried": None},
    ]
    persisted, failures = sgs.persist_chunk(_fake_get_db(db), computed, 1)
    assert persisted == 2 and failures == 1          # bad isolated; good1/good2 survive
    assert db.committed is True                       # batch NOT aborted; chunk still commits
    wids = [e["wid"] for e in db.executed]
    assert "deferred" not in wids and set(wids) == {"good1", "bad", "good2"}


def test_persist_chunk_no_scored_items_is_noop():
    db = _FakeDB({})
    computed = [{"winner_id": "d", "scored": False, "best_session": None, "sessions_tried": None}]
    persisted, failures = sgs.persist_chunk(_fake_get_db(db), computed, 1)
    assert persisted == 0 and failures == 0 and db.committed is False and db.executed == []


def test_sentinel_persists_globex_end_to_end():
    """#610 END-TO-END (closes pr-test + Forge LOW): a permanent <2-in-sample winner's verdict
    from the REAL compute_session_score, fed through the REAL persist_chunk, actually WRITES
    best_session=GLOBEX + the grid_version to the DB (not merely returns scored=True). This is the
    non-tautological convergence proof — it drives compute -> persist -> the row write that
    removes the winner from the `session_scored_at IS NULL` cohort. Engine I/O is stubbed (restored
    in finally); the fake db keys rowcount off params['wid']."""
    _ensure_sqlalchemy_stub()
    try:
        import edge_validate as ev
    except Exception as exc:                       # depless Mac w/o edge_validate deps -> dora runs it
        print(f"    (skip: edge_validate import: {exc})")
        return

    class _DF:
        columns = ["EntryTime", "Profit"]
        def __len__(self): return 1

    class _Args:
        validation_frac = 0.3

    saved_bt = ev.run_full_backtest
    saved_split = sgs._split_trades_by_session
    ev.run_full_backtest = lambda *a, **k: {"trades_df": _DF()}
    sgs._split_trades_by_session = lambda df, b, vf: ({}, False, None)   # val_boundary=None
    try:
        winner = {"id": "w-e2e", "strategy_type_id": "donchian", "instrument_id": "MNQ",
                  "parameters": {}, "discovery_data_end": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        r = sgs.compute_session_score(winner, _Args(), slippage_eta=0.0)   # REAL compute
    finally:
        ev.run_full_backtest = saved_bt
        sgs._split_trades_by_session = saved_split

    assert r["scored"] is True and r["best_session"] == "GLOBEX", r["reason"]
    assert r["verdict_kind"] == "sentinel"   # #612 part 2 — distinct from a real GLOBEX verdict
    db = _FakeDB({"w-e2e": 1})
    persisted, failures = sgs.persist_chunk(_fake_get_db(db), [r], 7)      # REAL persist
    assert persisted == 1 and failures == 0 and db.committed is True
    wrote = db.executed[0]                                                 # the actual row write
    assert wrote["bs"] == "GLOBEX" and wrote["gv"] == 7 and wrote["wid"] == "w-e2e"
    assert wrote["k"] == 0        # sessions_tried=0 persisted -> distinct from a window verdict
    assert wrote["vk"] == "sentinel"   # #612 part 2 — the sentinel kind reaches the row write


def test_cohort_order_prioritizes_edge_validated_then_is_oldest_first_within_bucket():
    """Forge #598 MED (gating): the cron-wired nightly drain is budget-bounded and only
    SCORED winners persist session_scored_at, so the default cohort MUST put
    edge-validated rows first and then drain each bucket oldest-first (FIFO). A
    newest-first bucket would re-touch fresh winners and strand the older tail.
    Raw-SQL ordering invariant → assert the clause structurally."""
    import inspect
    src = inspect.getsource(sgs._load_winners)
    flat = " ".join(src.split())
    assert ("ORDER BY CASE WHEN edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC, "
            "COALESCE(edge_validated_at, validated_at) ASC NULLS LAST, id") in flat, \
        "default cohort must prioritize edge-validated rows then drain each bucket FIFO"
    assert "ORDER BY edge_validated_at DESC" not in src, \
        "the starving newest-first ORDER BY clause must be gone"


def test_assert_no_oos_leak_boundary_day_inclusive():
    """Forge HIGH re-verify: a midnight (date-granular) boundary makes the WHOLE boundary day
    in-sample, so a boundary-day trade (e.g. 14:00) must NOT be flagged as a leak; only a
    next-day trade leaks. A sub-day boundary splits exactly. Mirrors split_oos_insample."""
    from datetime import datetime as _dt
    b_mid = _dt(2026, 5, 1, 0, 0, 0)                     # date-granular midnight
    sgs.assert_no_oos_leak([_dt(2026, 5, 1, 14, 0),      # boundary-day -> in-sample, NO raise
                            _dt(2026, 4, 30, 23, 0)], b_mid)
    try:
        sgs.assert_no_oos_leak([_dt(2026, 5, 2, 0, 1)], b_mid)   # next day -> leak
        assert False, "next-day trade past a midnight boundary must raise"
    except AssertionError:
        pass
    b_sub = _dt(2026, 5, 1, 12, 0)                       # sub-day -> exact split
    sgs.assert_no_oos_leak([_dt(2026, 5, 1, 11, 59)], b_sub)     # before -> NO raise
    try:
        sgs.assert_no_oos_leak([_dt(2026, 5, 1, 12, 1)], b_sub)  # after -> leak
        assert False, "post-boundary sub-day trade must raise"
    except AssertionError:
        pass
    try:
        sgs.assert_no_oos_leak([], None)                # None boundary -> ValueError
        assert False, "None boundary must raise ValueError"
    except ValueError:
        pass


def test_insample_et_agrees_with_split_oos_insample():
    """MED-1 (Forge): _insample_et must produce the SAME in-sample set as split_oos_insample
    on naive AND tz-aware AND sub-day boundaries. pandas/engine-coupled -> skips on a depless
    Mac, runs on dora's real venv where it pins the consistency the fix restores."""
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        print("    (skip: no pandas)")
        return
    import edge_validate as ev
    ets_utc = pd.to_datetime([
        "2026-05-01T03:00:00Z",   # ET 2026-04-30 23:00 (boundary-day, wall-clock)
        "2026-05-01T14:00:00Z",   # ET 2026-05-01 10:00 (boundary day)
        "2026-05-02T14:00:00Z",   # ET 2026-05-02 10:00 (OOS)
    ])
    trades_df = pd.DataFrame({"EntryTime": ets_utc, "Profit": [1.0, 1.0, 1.0]})
    et_ny_series = pd.Series(ets_utc.tz_convert("America/New_York"))
    for boundary in (
        pd.Timestamp("2026-05-01 00:00"),                          # naive (production shape)
        pd.Timestamp("2026-05-01 00:00", tz="America/New_York"),   # tz-aware (the MED-1 case)
        pd.Timestamp("2026-05-01 12:00"),                          # naive sub-day
    ):
        _, insample, _ = ev.split_oos_insample(trades_df, boundary)
        derived = sgs._insample_et(et_ny_series, boundary)
        assert len(derived) == len(insample), (
            f"boundary {boundary}: _insample_et {len(derived)} != split insample {len(insample)}")


# --------------------------------------------------------------------------- #
# Third never-touched holdout (#598) — _session_slices, _val_boundary_from,
# and the SELECT-VALIDATION confirm gate inside decide_session_verdict.
# --------------------------------------------------------------------------- #

def test_session_slices_both_shapes():
    # 2-way legacy shape -> train = insample, selval empty.
    train, selval, ins, oos = sgs._session_slices({"insample": [1.0, 2.0], "oos": [3.0]})
    assert train == [1.0, 2.0] and selval == [] and ins == [1.0, 2.0] and oos == [3.0]
    # 3-way shape -> train/selval split; insample = train + selval.
    t2, sv2, ins2, oos2 = sgs._session_slices({"train": [1.0], "selval": [2.0], "oos": [3.0]})
    assert t2 == [1.0] and sv2 == [2.0] and ins2 == [1.0, 2.0] and oos2 == [3.0]
    # oos returned BY REFERENCE (identity preserved for id()-keyed fake ci_fn).
    o = [9.0] * 3
    assert sgs._session_slices({"insample": [1.0], "oos": o})[3] is o
    # empty / missing -> safe empties.
    assert sgs._session_slices({}) == ([], [], [], [])


def test_val_boundary_from():
    from datetime import datetime as _dt
    assert sgs._val_boundary_from([], 0.3) is None          # no data
    assert sgs._val_boundary_from([_dt(2026, 1, 1)], 0.3) is None   # <2 entries
    xs = [_dt(2026, 1, d) for d in range(1, 11)]            # 10 daily entries
    assert sgs._val_boundary_from(xs, 0.0) is None          # frac 0 -> disabled
    # frac 0.3, n=10 -> idx = floor(0.7*10)-1 = 6 -> the 7th entry is the last TRAIN one.
    b = sgs._val_boundary_from(xs, 0.3)
    assert b == xs[6]
    # unsorted input is sorted internally (deterministic).
    assert sgs._val_boundary_from(list(reversed(xs)), 0.3) == xs[6]
    # extreme frac still leaves >=1 train and >=1 selval (clamp to n-2).
    assert sgs._val_boundary_from(xs, 0.99) == xs[0]


def _sessions3(base_train, base_selval, base_oos, win, win_train, win_selval, win_oos):
    return {
        "GLOBEX": {"train": base_train, "selval": base_selval, "oos": base_oos},
        win: {"train": win_train, "selval": win_selval, "oos": win_oos},
    }


def test_selval_gate_pass_certifies_window():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions3([1.0] * 20, [1.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [3.0] * 20, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20,
                                   expectancy_bound_frac=0.5)
    assert r["scored"] is True and r["best_session"] == "OVERLAP", r["reason"]
    assert r["best_window_selval_n"] == 20 and r["best_window_selval_exp"] == 3.0


def test_selval_gate_nonpositive_falls_back():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    # window is TRAIN-lucky (train 3.0) but SELVAL expectancy <= 0 -> baseline, even though
    # the OOS gates (faked) would pass.
    s = _sessions3([1.0] * 20, [1.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [-1.0] * 20, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert "SELECT-VALIDATION expectancy" in r["reason"]


def test_selval_gate_does_not_beat_baseline_falls_back():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    # window SELVAL 3.0 does NOT beat baseline SELVAL 5.0 -> baseline. base_in = mean([1]*20+[5]*20)=3>0.
    s = _sessions3([1.0] * 20, [5.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [3.0] * 20, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert "does not beat 24/5 baseline" in r["reason"]


def test_selval_gate_insufficient_trades_falls_back():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    # only 10 SELVAL trades (< min 20) -> cannot confirm -> conservative baseline.
    s = _sessions3([1.0] * 20, [1.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [3.0] * 10, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert "cannot confirm" in r["reason"]


def test_selval_gate_inactive_when_validation_disabled():
    # SAME shape whose SELVAL would FAIL, but validation_enabled=False -> SELVAL ignored,
    # OOS gates (faked pass) certify the window. Proves the flag gates the third holdout.
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions3([1.0] * 20, [1.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [-9.0] * 20, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=False)
    assert r["scored"] is True and r["best_session"] == "OVERLAP", r["reason"]


def test_selval_gate_empty_selval_falls_back():
    # An EMPTY SELECT-VALIDATION slice (0 < min) -> cannot confirm -> conservative baseline,
    # even with a TRAIN-lucky pick and faked-pass OOS gates. (G2: ties/same-day can yield
    # empty selval despite frac>0; the length gate must catch it.)
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions3([1.0] * 20, [1.0] * 20, base_oos, "OVERLAP", [3.0] * 30, [], win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert r["best_window_selval_n"] == 0 and "cannot confirm" in r["reason"]


def test_selval_gate_baseline_no_selval_falls_back():
    # G1: window has enough positive SELVAL but the 24/5 baseline has NONE -> cannot validate
    # against the baseline -> conservative baseline fall-back (never certify against an absent
    # comparison). Unreachable in the driver (win_selval subset of base_selval) but the pure
    # function must fail-safe on arbitrary inputs.
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions3([1.0] * 40, [], base_oos, "OVERLAP", [3.0] * 20, [3.0] * 20, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert "no SELECT-VALIDATION data" in r["reason"]


def test_integration_three_way_real_edge_fns_certifies_with_passing_selval():
    ci, edge = _real_fns()
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions3([1.0] * 30, [1.0] * 30, base_oos, "OVERLAP", [3.0] * 30, [3.0] * 30, win_oos)
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=edge,
                                   min_insample_trades=20, min_windowed_oos_trades=50,
                                   min_baseline_oos_trades=50, expectancy_bound_frac=0.5,
                                   validation_enabled=True, min_selval_trades=20)
    assert r["scored"] is True and r["best_session"] == "OVERLAP", r["reason"]


def test_split_trades_three_way_consistency_with_two_way():
    """Driver: train+selval (multiset) MUST equal the 2-way in-sample, and oos MUST be
    identical — the three-way carve only PARTITIONS the in-sample, never changes OOS or the
    in-sample membership. validation_frac=0 must reproduce the 2-way exactly. pandas/engine
    coupled -> skips depless Mac, runs on dora's real venv."""
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        print("    (skip: no pandas)")
        return
    import edge_validate as ev
    from collections import Counter
    # 40 daily ET entries across two months; a date-granular midnight discovery boundary mid-span.
    ets = pd.to_datetime([f"2026-{1 if d <= 20 else 2}-{((d - 1) % 20) + 1:02d}T17:00:00Z"
                          for d in range(1, 41)])
    trades_df = pd.DataFrame({"EntryTime": ets, "Profit": [float(i % 5) - 1.0 for i in range(40)]})
    boundary = pd.Timestamp("2026-02-01 00:00")   # date-granular midnight
    oos2way, full_insample, _ = ev.split_oos_insample(trades_df, boundary)

    # frac=0 -> pure 2-way: GLOBEX (full set) train == in-sample, selval empty, no val boundary.
    s0, bad0, vb0 = sgs._split_trades_by_session(trades_df, boundary, validation_frac=0.0)
    assert bad0 is False and vb0 is None
    assert Counter(s0["GLOBEX"]["train"]) == Counter(full_insample)
    assert s0["GLOBEX"]["selval"] == []
    assert Counter(s0["GLOBEX"]["oos"]) == Counter(oos2way)

    # frac=0.3 -> for EVERY window (filtered + GLOBEX), train+selval multiset == that window's
    # 2-way in-sample (== s0[name]["train"]) and oos is identical. This proves the multiset-subset
    # partition holds on FILTERED windows, not just GLOBEX (pr-test G3).
    s3, bad3, vb3 = sgs._split_trades_by_session(trades_df, boundary, validation_frac=0.3)
    assert bad3 is False and vb3 is not None
    for name in s3:
        two_way_insample = s0[name]["train"]           # frac=0 -> train == full in-sample
        assert Counter(s3[name]["train"]) + Counter(s3[name]["selval"]) == Counter(two_way_insample), \
            f"{name}: train+selval must partition its in-sample exactly"
        assert Counter(s3[name]["oos"]) == Counter(s0[name]["oos"]), f"{name}: OOS must be unchanged"
    assert len(s3["GLOBEX"]["selval"]) > 0, "frac>0 on a multi-day in-sample must yield selval"
    assert len(s3["RTH"]["selval"]) > 0, "the filtered RTH window must also get a non-empty selval"

    # tz-AWARE discovery boundary (the Forge MED-1 shape) must not crash and must still partition.
    b_tz = pd.Timestamp("2026-02-01 00:00", tz="America/New_York")
    _, full_in_tz, _ = ev.split_oos_insample(trades_df, b_tz)
    s_tz, bad_tz, _ = sgs._split_trades_by_session(trades_df, b_tz, validation_frac=0.3)
    assert bad_tz is False
    assert Counter(s_tz["GLOBEX"]["train"]) + Counter(s_tz["GLOBEX"]["selval"]) == Counter(full_in_tz)


def test_split_oos_insample_exact_vs_date_granular_at_midnight():
    """Forge HIGH (primitive): an EXACT-midnight boundary must split exactly when
    date_granular_boundary=False (the session-grid val-boundary contract) — only the 00:00
    trade is in-sample; the same-day 14:00 trade is OOS. The default (True) keeps the whole
    calendar day in-sample (the discovery_data_end contract). Asserts row MEMBERSHIP, not totals."""
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        print("    (skip: no pandas)")
        return
    import edge_validate as ev
    ets = pd.to_datetime(["2026-05-01T00:00:00Z",   # exactly midnight UTC
                          "2026-05-01T14:00:00Z",   # SAME day, later
                          "2026-05-02T09:00:00Z"])  # next day
    df = pd.DataFrame({"EntryTime": ets, "Profit": [1.0, 2.0, 3.0]})
    bnd = pd.Timestamp("2026-05-01 00:00")          # midnight
    oos_g, ins_g, _ = ev.split_oos_insample(df, bnd)                              # default True
    assert sorted(ins_g) == [1.0, 2.0] and oos_g == [3.0], "date-granular keeps whole day in-sample"
    oos_e, ins_e, _ = ev.split_oos_insample(df, bnd, date_granular_boundary=False)  # exact
    assert ins_e == [1.0] and sorted(oos_e) == [2.0, 3.0], "exact instant splits at midnight"


def test_split_trades_val_boundary_at_midnight_keeps_same_day_in_selval():
    """Forge HIGH (driver, end-to-end): craft an in-sample whose (1-frac) quantile lands EXACTLY
    on a midnight EntryTime, with a tagged same-day-later trade. That trade MUST land in
    SELECT-VALIDATION (membership), not TRAIN — proving the scorer passes the exact-instant flag."""
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        print("    (skip: no pandas)")
        return
    # 7 midnight entries (Jan 1..7) + a tagged Jan-7 14:00 entry (profit 99.0) + Jan 8,9,10
    # midnights = 11 in-sample trades. n=11, frac=0.3 -> idx=floor(0.7*11)-1=6 -> val_boundary =
    # the 7th midnight (Jan 7 00:00). Exact split -> Jan-7 14:00 (>) is SELVAL.
    times = [f"2026-01-0{d}T00:00:00Z" for d in range(1, 8)]          # Jan1..Jan7 midnight
    times += ["2026-01-07T14:00:00Z", "2026-01-08T00:00:00Z",
              "2026-01-09T00:00:00Z", "2026-01-10T00:00:00Z"]
    profits = [1.0] * 7 + [99.0, 8.0, 9.0, 10.0]
    df = pd.DataFrame({"EntryTime": pd.to_datetime(times), "Profit": profits})
    boundary = pd.Timestamp("2026-02-01 00:00")                       # all 11 are in-sample
    s, bad, vb = sgs._split_trades_by_session(df, boundary, validation_frac=0.3)
    assert bad is False and vb is not None
    g = s["GLOBEX"]
    assert 99.0 in g["selval"] and 99.0 not in g["train"], \
        "the same-day 14:00 trade must be SELECT-VALIDATION, not TRAIN (exact midnight split)"
    assert len(g["train"]) == 7, "TRAIN = the 7 entries at/<= the midnight val boundary"


def test_split_trades_uncarvable_holdout_returns_none_val_boundary():
    """Forge LOW: validation requested but <2 in-sample trades -> val_boundary None (the signal
    compute_session_score turns into a benign DEFER rather than scoring a baseline under a
    methodology it could not run)."""
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        print("    (skip: no pandas)")
        return
    df = pd.DataFrame({"EntryTime": pd.to_datetime(["2026-01-01T00:00:00Z"]), "Profit": [1.0]})
    _, bad, vb = sgs._split_trades_by_session(df, pd.Timestamp("2026-02-01 00:00"),
                                              validation_frac=0.3)
    assert bad is False and vb is None


# --------------------------------------------------------------------------- #
# #612 part 2 — verdict_kind on decide_session_verdict (discovered|baseline) + the
# 'sentinel' literal flows through persist. The sentinel itself is set in
# compute_session_score (backtest-coupled); covered here at the persist boundary.
# --------------------------------------------------------------------------- #

def test_verdict_kind_discovered_when_window_wins():
    base_oos = [1.0] * 60
    win_oos = [3.0] * 60
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [3.0] * 30, win_oos)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60), id(win_oos): (3.0, 2.5, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50,
                                   expectancy_bound_frac=0.5)
    assert r["best_session"] == "OVERLAP" and r["verdict_kind"] == "discovered"


def test_verdict_kind_baseline_when_globex_stands():
    # K=0 fallback -> GLOBEX won, but the grid WAS evaluated -> 'baseline', NOT 'sentinel'.
    base_oos = [1.0] * 60
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [9.0] * 5, [9.0] * 60)  # window too few in-sample
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 60)})
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_insample_trades=20, min_baseline_oos_trades=50)
    assert r["scored"] is True and r["best_session"] == "GLOBEX"
    assert r["verdict_kind"] == "baseline"   # distinct from #610 sentinel (also GLOBEX,K=0)


def test_verdict_kind_none_on_defer():
    base_oos = [1.0] * 40
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [2.0] * 30, [2.0] * 60)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 40)})   # n=40 < 50 -> baseline-OOS<min defer
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_baseline_oos_trades=50)
    assert r["scored"] is False and r["verdict_kind"] is None


def test_persist_session_writes_verdict_kind_and_resets_backoff():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"w1": 1})
    sgs._persist_session(db, "w1", "OVERLAP", 3, 2, dry_run=False, verdict_kind="discovered")
    p, stmt = db.executed[0], db.statements[0]
    assert p["vk"] == "discovered" and p["bs"] == "OVERLAP" and p["gv"] == 2
    # SCORED persist resets the defer-backoff state (the winner leaves the cohort).
    assert "session_verdict_kind" in stmt
    assert "session_defer_count     = 0" in stmt
    assert "session_last_attempt_at = NULL" in stmt
    # The #610 sentinel verdict_kind flows through unchanged.
    db2 = _FakeDB({"s1": 1})
    sgs._persist_session(db2, "s1", "GLOBEX", 0, 2, dry_run=False, verdict_kind="sentinel")
    assert db2.executed[0]["vk"] == "sentinel"


# --------------------------------------------------------------------------- #
# #612 part 1 — defer-backoff persist (_persist_defer_backoff + persist_defer_backoff).
# --------------------------------------------------------------------------- #

def test_persist_defer_backoff_increments_and_guards():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"w1": 1})
    sgs._persist_defer_backoff(db, "w1", dry_run=False)
    p, stmt = db.executed[0], db.statements[0]
    assert p["wid"] == "w1" and "now" in p
    # bump (not set) + stamp; never touches session_scored_at (winner stays unscored/re-eligible).
    assert "session_defer_count     = COALESCE(session_defer_count, 0) + 1" in stmt
    assert "session_last_attempt_at = :now" in stmt
    assert "session_scored_at" not in stmt
    # rc!=1 -> RuntimeError (mass-write / vanished-winner guard).
    try:
        sgs._persist_defer_backoff(_FakeDB({"w2": 0}), "w2", dry_run=False)
        assert False, "rc!=1 must raise"
    except RuntimeError:
        pass
    # rc None -> warn, no raise; dry_run / None db -> true no-op.
    sgs._persist_defer_backoff(_FakeDB({"w3": None}), "w3", dry_run=False)
    db_dry = _FakeDB({"w4": 5})
    sgs._persist_defer_backoff(db_dry, "w4", dry_run=True)
    assert db_dry.executed == []
    sgs._persist_defer_backoff(None, "w5", dry_run=False)


def test_persist_defer_backoff_selects_only_benign_defers():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"benign1": 1, "benignbad": 0, "benign2": 1})
    computed = [
        {"winner_id": "scored", "scored": True, "best_session": "RTH",
         "sessions_tried": 1, "is_error_defer": False},          # excluded (scored)
        {"winner_id": "errdef", "scored": False, "is_error_defer": True},  # excluded (error)
        {"winner_id": "benign1", "scored": False, "is_error_defer": False},
        {"winner_id": "benignbad", "scored": False, "is_error_defer": False},  # rc=0 -> isolated
        {"winner_id": "benign2", "scored": False, "is_error_defer": False},
    ]
    persisted, failures = sgs.persist_defer_backoff(_fake_get_db(db), computed)
    assert persisted == 2 and failures == 1
    assert db.committed is True                                  # chunk still commits
    wids = [e["wid"] for e in db.executed]
    assert set(wids) == {"benign1", "benignbad", "benign2"}      # scored + error NOT touched


def test_persist_defer_backoff_no_benign_is_noop():
    db = _FakeDB({})
    computed = [
        {"winner_id": "a", "scored": True, "best_session": "GLOBEX",
         "sessions_tried": 0, "is_error_defer": False},
        {"winner_id": "b", "scored": False, "is_error_defer": True},
    ]
    persisted, failures = sgs.persist_defer_backoff(_fake_get_db(db), computed)
    assert persisted == 0 and failures == 0 and db.committed is False and db.executed == []


# --------------------------------------------------------------------------- #
# #612 part 1 — cohort cooldown query construction (_load_winners).
# --------------------------------------------------------------------------- #

class _FakeLoadResult:
    def fetchall(self): return []

class _FakeLoadDB:
    def __init__(self): self.calls = []   # list of (sql, params)
    def execute(self, stmt, params):
        self.calls.append((str(stmt), params))
        return _FakeLoadResult()

def _load_args(**over):
    import types
    base = dict(winner_id=None, strategy_id=None, rescore=False, limit=None,
                defer_backoff_base_days=1.0, defer_backoff_cap_days=64.0)
    base.update(over)
    return types.SimpleNamespace(**base)

def test_load_winners_default_branch_has_cooldown_clause():
    _ensure_sqlalchemy_stub()
    db = _FakeLoadDB()
    sgs._load_winners(db, _load_args(), grid_version=2)
    sql, params = db.calls[0]
    assert "session_defer_count" in sql and "make_interval" in sql
    assert "session_last_attempt_at <" in sql
    assert params.get("backoff_base_days") == 1.0 and params.get("backoff_cap_days") == 64.0
    assert params.get("gv") == 2


def test_load_winners_default_prioritizes_edge_validated_then_keeps_fifo_within_bucket():
    _ensure_sqlalchemy_stub()
    db = _FakeLoadDB()
    sgs._load_winners(db, _load_args(), grid_version=2)
    sql, _ = db.calls[0]
    flat = " ".join(sql.split())
    assert ("ORDER BY CASE WHEN edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC, "
            "COALESCE(edge_validated_at, validated_at) ASC NULLS LAST, id") in flat

def test_load_winners_rescore_bypasses_cooldown():
    _ensure_sqlalchemy_stub()
    db = _FakeLoadDB()
    sgs._load_winners(db, _load_args(rescore=True), grid_version=2)
    sql, params = db.calls[0]
    assert "make_interval" not in sql and "session_scored_at" not in sql
    assert "backoff_base_days" not in params and "gv" not in params

def test_load_winners_single_winner_no_cooldown():
    _ensure_sqlalchemy_stub()
    db = _FakeLoadDB()
    sgs._load_winners(db, _load_args(winner_id="w9"), grid_version=2)
    sql, params = db.calls[0]
    assert "make_interval" not in sql and params == {"wid": "w9"}


def test_load_winners_binds_match_real_sqlalchemy():
    """VERIFIER FIDELITY (Forge cross-vendor HIGH, #612): the stub `text` never parses bind names,
    so a `:name::cast` that SQLAlchemy mis-parses (its bind regex collides with the `::` operator,
    dropping the trailing char before `::`) passes every stubbed test yet raises StatementError at
    real execute. Parse the ACTUAL generated SQL with the REAL sqlalchemy.text and assert every
    required bind is supplied. Skips on a depless host (no real sqlalchemy to parse with)."""
    try:
        import sqlalchemy
        from sqlalchemy import text as real_text
    except ImportError:
        print("    (skip: no sqlalchemy)")
        return
    # Detect the identity stub (_ensure_sqlalchemy_stub installs it only when real is ABSENT, so on
    # a capable host this is the real module — but guard anyway: a stub can't parse _bindparams).
    if getattr(sqlalchemy, "__file__", None) is None:
        print("    (skip: stubbed sqlalchemy)")
        return
    db = _FakeLoadDB()
    sgs._load_winners(db, _load_args(), grid_version=2)
    sql, params = db.calls[0]
    required = set(real_text(sql)._bindparams.keys())
    missing = required - set(params.keys())
    assert not missing, (
        f"SQL needs binds {sorted(required)} but params supply {sorted(params)} -> "
        f"missing {sorted(missing)} (the :name::cast bind-parse trap)")
    # And the cooldown binds must really be present (not silently dropped by a cast collision).
    assert {"backoff_base_days", "backoff_cap_days", "gv"} <= required


# --------------------------------------------------------------------------- #
# #625 — pure-core stats: oos_pvalue / sidak_adjust_pvalue / bh_fdr_significant
# --------------------------------------------------------------------------- #

def test_oos_pvalue():
    # strongly positive, non-degenerate variance -> tiny one-sided p.
    p_pos = sgs.oos_pvalue([2.0] * 30 + [1.5] * 30)
    assert p_pos is not None and 0.0 <= p_pos < 0.01
    # symmetric zero-mean -> p ≈ 0.5.
    p_zero = sgs.oos_pvalue([1.0, -1.0] * 50)
    assert p_zero is not None and abs(p_zero - 0.5) < 0.05
    # negative mean -> p > 0.5 (won't reject H0: mean<=0).
    p_neg = sgs.oos_pvalue([-1.0] * 30 + [-0.5] * 30)
    assert p_neg is not None and p_neg > 0.99
    # uncomputable -> None: n<2, empty, zero variance, NaN poison.
    assert sgs.oos_pvalue([1.0]) is None
    assert sgs.oos_pvalue([]) is None
    assert sgs.oos_pvalue([2.0, 2.0, 2.0]) is None
    assert sgs.oos_pvalue([1.0, float("nan"), 2.0]) is None


def test_sidak_adjust_pvalue():
    assert abs(sgs.sidak_adjust_pvalue(0.04, 1) - 0.04) < 1e-12      # K=1 -> no change
    assert abs(sgs.sidak_adjust_pvalue(0.04, 0) - 0.04) < 1e-12      # K floored to 1
    a5 = sgs.sidak_adjust_pvalue(0.04, 5)
    assert abs(a5 - (1.0 - (1.0 - 0.04) ** 5)) < 1e-12 and a5 > 0.04  # K>1 -> larger (stricter)
    assert sgs.sidak_adjust_pvalue(None, 5) is None
    assert sgs.sidak_adjust_pvalue(0.0, 5) == 0.0
    assert sgs.sidak_adjust_pvalue(1.0, 5) == 1.0


def test_bh_fdr_significant():
    # Classic BH step-up: m=5, q=0.05 -> thresholds i/m*q = .01,.02,.03,.04,.05.
    # p_(1)=.001<=.01, p_(2)=.008<=.02, p_(3)=.039>.03 -> max rank 2 -> reject the 2 smallest.
    ps = [0.9, 0.001, 0.041, 0.008, 0.039]
    assert sgs.bh_fdr_significant(ps, 0.05) == [False, True, False, True, False]
    assert sgs.bh_fdr_significant([], 0.05) == []
    assert sgs.bh_fdr_significant([0.0001, 0.0002, 0.0003], 0.05) == [True, True, True]
    assert sgs.bh_fdr_significant([0.5, 0.6, 0.9], 0.05) == [False, False, False]
    assert sgs.bh_fdr_significant([0.0001], 0.0) == [False]          # q<=0 -> none significant
    # None / NaN treated as p=1.0 (never significant), ordering intact.
    sig = sgs.bh_fdr_significant([0.001, None, float("nan")], 0.05)
    assert sig[0] is True and sig[1] is False and sig[2] is False


# --------------------------------------------------------------------------- #
# #625 — verdict records the Šidák-adjusted OOS p-value on a 'discovered' verdict only
# --------------------------------------------------------------------------- #

def test_verdict_records_oos_pvalue_on_discovered():
    base_in, base_oos = [1.0] * 60, [0.5] * 60
    win_in, win_oos = [2.0] * 60, [2.0] * 30 + [1.5] * 30   # positive, non-degenerate -> small p
    s = _sessions(base_in, base_oos, "OVERLAP", win_in, win_oos)
    ci = _make_fake_ci({id(base_oos): (0.5, 0.4, 60), id(win_oos): (2.0, 1.8, 60)})
    r = sgs.decide_session_verdict(
        s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(("edge_validated", "ok")),
        min_baseline_oos_trades=50, min_windowed_oos_trades=50)
    assert r["verdict_kind"] == "discovered" and r["best_session"] == "OVERLAP"
    assert r["oos_pvalue"] is not None and 0.0 <= r["oos_pvalue"] < 0.05
    # A scored-but-baseline verdict carries oos_pvalue None (not a discovered candidate).
    r2 = sgs.decide_session_verdict(
        {"GLOBEX": {"insample": base_in, "oos": base_oos}},
        ci_fn=_make_fake_ci({id(base_oos): (0.5, 0.4, 60)}),
        edge_verdict_fn=_make_fake_edge(), min_baseline_oos_trades=50)
    assert r2["scored"] is True and r2["best_session"] == "GLOBEX" and r2.get("oos_pvalue") is None


# --------------------------------------------------------------------------- #
# #625 — persist writes the two FDR columns; selected_window only for discovered
# --------------------------------------------------------------------------- #

def test_persist_session_writes_fdr_columns():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"w1": 1})
    sgs._persist_session(db, "w1", "OVERLAP", 3, 3, dry_run=False,
                         verdict_kind="discovered", oos_pvalue=0.012, selected_window="OVERLAP")
    p = db.executed[0]
    assert p["pv"] == 0.012 and p["sw"] == "OVERLAP" and p["vk"] == "discovered"
    assert "session_oos_pvalue" in db.statements[0] and "session_selected_window" in db.statements[0]
    # Defaults None when omitted (baseline/sentinel write).
    db2 = _FakeDB({"w2": 1})
    sgs._persist_session(db2, "w2", "GLOBEX", 0, 3, dry_run=False, verdict_kind="baseline")
    assert db2.executed[0]["pv"] is None and db2.executed[0]["sw"] is None


def test_persist_chunk_sets_selected_window_for_discovered_only():
    _ensure_sqlalchemy_stub()
    db = _FakeDB({"disc": 1, "base": 1})
    computed = [
        {"winner_id": "disc", "scored": True, "best_session": "RTH", "sessions_tried": 2,
         "verdict_kind": "discovered", "oos_pvalue": 0.01},
        {"winner_id": "base", "scored": True, "best_session": "GLOBEX", "sessions_tried": 3,
         "verdict_kind": "baseline", "oos_pvalue": None},
    ]
    persisted, failures = sgs.persist_chunk(_fake_get_db(db), computed, 3)
    assert persisted == 2 and failures == 0
    by_wid = {e["wid"]: e for e in db.executed}
    assert by_wid["disc"]["sw"] == "RTH" and by_wid["disc"]["pv"] == 0.01
    assert by_wid["base"]["sw"] is None and by_wid["base"]["pv"] is None


# --------------------------------------------------------------------------- #
# #625 — block BH-FDR demotion (pure) + idempotency, and the end-to-end pass
# --------------------------------------------------------------------------- #

def _fdr_block():
    return [
        {"id": "a", "pvalue": 0.001, "selected_window": "RTH",     "best_session": "RTH",     "verdict_kind": "discovered"},
        {"id": "b", "pvalue": 0.008, "selected_window": "ASIA",    "best_session": "ASIA",    "verdict_kind": "discovered"},
        {"id": "c", "pvalue": 0.039, "selected_window": "LONDON",  "best_session": "LONDON",  "verdict_kind": "discovered"},
        {"id": "d", "pvalue": 0.041, "selected_window": "OVERLAP", "best_session": "OVERLAP", "verdict_kind": "discovered"},
        {"id": "e", "pvalue": 0.900, "selected_window": "NY_EXT",  "best_session": "NY_EXT",  "verdict_kind": "discovered"},
    ]


def test_compute_fdr_demotions_and_idempotent():
    block = _fdr_block()
    updates, stats = sgs.compute_fdr_demotions(block, 0.05)
    assert stats["kept_discovered"] == 2 and stats["demoted_fdr_rejected"] == 3
    assert stats["non_globex_before"] == 5 and stats["non_globex_after"] == 2
    assert stats["rows_changed"] == 3
    chg = {u["id"]: (u["target_best_session"], u["target_verdict_kind"]) for u in updates}
    assert chg == {"c": ("GLOBEX", "fdr_rejected"), "d": ("GLOBEX", "fdr_rejected"),
                   "e": ("GLOBEX", "fdr_rejected")}
    # IDEMPOTENT: apply the outcome (incl. fdr_rejected rows in the family) -> re-run writes nothing.
    applied = [{**r, "best_session": "GLOBEX", "verdict_kind": "fdr_rejected"}
               if r["id"] in chg else r for r in block]
    updates2, stats2 = sgs.compute_fdr_demotions(applied, 0.05)
    assert updates2 == [] and stats2["rows_changed"] == 0
    assert stats2["kept_discovered"] == 2 and stats2["non_globex_after"] == 2


class _FakeFdrRows:
    def __init__(self, rows): self._rows = rows
    def fetchall(self): return self._rows


class _FakeFdrDB:
    """Fake db for the BH-FDR pass: SELECT -> fetchall(rows); UPDATE -> rowcount keyed on wid.
    Records (sql, params) per call for bind-fidelity parsing."""
    def __init__(self, rows, rowcounts=None):
        self._rows = rows
        self.rowcounts = rowcounts or {}
        self.updates = []           # params dicts of UPDATEs
        self.calls = []             # (sql, params)
        self.committed = False
    def begin_nested(self): return _FakeNested()
    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        if str(stmt).lstrip().upper().startswith("SELECT"):
            return _FakeFdrRows(self._rows)
        self.updates.append(params)
        return _FakeRowResult(self.rowcounts.get(params["wid"], 1))
    def commit(self): self.committed = True


def test_run_bh_fdr_pass_end_to_end():
    _ensure_sqlalchemy_stub()
    rows = [("a", 0.001, "RTH", "RTH", "discovered"),
            ("b", 0.008, "ASIA", "ASIA", "discovered"),
            ("c", 0.039, "LONDON", "LONDON", "discovered"),
            ("d", 0.041, "OVERLAP", "OVERLAP", "discovered"),
            ("e", 0.900, "NY_EXT", "NY_EXT", "discovered")]
    db = _FakeFdrDB(rows)
    rc = sgs.run_bh_fdr_pass(_fake_get_db(db), grid_version=3, q=0.05,
                             dry_run=False, json_out=True)
    assert rc == 0 and db.committed is True
    by_wid = {u["wid"]: u for u in db.updates}
    assert set(by_wid) == {"c", "d", "e"}                  # only the demoted rows written
    for w in ("c", "d", "e"):
        assert by_wid[w]["bs"] == "GLOBEX" and by_wid[w]["vk"] == "fdr_rejected"
    # Dry-run writes nothing.
    db2 = _FakeFdrDB(rows)
    sgs.run_bh_fdr_pass(_fake_get_db(db2), grid_version=3, q=0.05, dry_run=True, json_out=True)
    assert db2.updates == [] and db2.committed is False
    # Empty block -> rc 0, no write.
    db3 = _FakeFdrDB([])
    assert sgs.run_bh_fdr_pass(_fake_get_db(db3), grid_version=3, q=0.05,
                               dry_run=False, json_out=True) == 0


def test_fdr_sql_binds_match_real_sqlalchemy():
    """VERIFIER FIDELITY (#612 bind-parse trap, applied to #625's new SQL): the stub `text` never
    parses bind names, so a `:name::cast` mis-parse passes every stubbed test yet raises at real
    execute. Parse the REAL SQL of _load_fdr_block / _persist_fdr_result / _persist_session with
    real sqlalchemy.text and assert every required bind is supplied. Skip on a depless host."""
    try:
        import sqlalchemy
        from sqlalchemy import text as real_text
    except ImportError:
        print("    (skip: no sqlalchemy)"); return
    if getattr(sqlalchemy, "__file__", None) is None:
        print("    (skip: stubbed sqlalchemy)"); return

    # _load_fdr_block — SELECT binds {gv, rej}.
    dbl = _FakeFdrDB([])
    sgs._load_fdr_block(dbl, grid_version=3)
    sql_l, params_l = dbl.calls[0]
    req_l = set(real_text(sql_l)._bindparams.keys())
    assert req_l == {"gv", "rej"} and req_l <= set(params_l.keys())

    # _persist_fdr_result — UPDATE binds {bs, vk, wid}.
    dbp = _FakeFdrDB([], rowcounts={"w": 1})
    sgs._persist_fdr_result(dbp, "w", "GLOBEX", "fdr_rejected", dry_run=False)
    sql_p, params_p = dbp.calls[0]
    req_p = set(real_text(sql_p)._bindparams.keys())
    assert req_p == {"bs", "vk", "wid"} and req_p == set((params_p or {}).keys())

    # _persist_session — UPDATE now includes the new {pv, sw} binds.
    dbs = _FakeDB({"w": 1})
    sgs._persist_session(dbs, "w", "RTH", 1, 3, dry_run=False, verdict_kind="discovered",
                         oos_pvalue=0.01, selected_window="RTH")
    req_s = set(real_text(dbs.statements[0])._bindparams.keys())
    assert {"pv", "sw"} <= req_s and req_s == set(dbs.executed[0].keys())


def test_bh_fdr_ties():
    # Tied p's: rank-2 threshold qualifies, so BOTH tied .03's reject (step-up covers them).
    assert sgs.bh_fdr_significant([0.03, 0.03, 0.5], 0.05) == [True, True, False]


def test_oos_pvalue_edges():
    # n==2 minimum-computable: finite p in [0,1].
    p2 = sgs.oos_pvalue([1.0, 2.0])
    assert p2 is not None and 0.0 <= p2 <= 1.0
    # Large separation / large n -> fp underflow clamps to exactly 0.0.
    assert sgs.oos_pvalue([100.0] * 50 + [101.0] * 50) == 0.0


def test_fdr_family_includes_baselines_and_is_stricter():
    # Forge HIGH #625: BH must run over the a-priori family (all scored K>=1 winners), NOT just the
    # discovered survivors. A marginal discovery (p=.018) survives BH ALONE but is correctly demoted
    # once the baseline winners that also tested a window are counted in m.
    cands = [
        {"id": "a", "pvalue": 0.001, "selected_window": "RTH",  "best_session": "RTH",  "verdict_kind": "discovered"},
        {"id": "b", "pvalue": 0.018, "selected_window": "ASIA", "best_session": "ASIA", "verdict_kind": "discovered"},
    ]
    _, trunc = sgs.compute_fdr_demotions(cands, 0.05)
    assert trunc["kept_discovered"] == 2                      # truncated family -> both survive
    baselines = [{"id": f"base{i}", "pvalue": None, "selected_window": None,
                  "best_session": "GLOBEX", "verdict_kind": "baseline"} for i in range(8)]
    updates, stats = sgs.compute_fdr_demotions(cands + baselines, 0.05)
    assert stats["family_size"] == 10 and stats["candidates"] == 2
    assert stats["kept_discovered"] == 1 and stats["demoted_fdr_rejected"] == 1   # .018 now demoted
    chg = {u["id"]: (u["target_best_session"], u["target_verdict_kind"]) for u in updates}
    assert chg == {"b": ("GLOBEX", "fdr_rejected")}          # baselines never written


def test_fdr_discovered_null_pvalue_fails_closed():
    # Forge MED #625: a 'discovered' winner whose OOS p is uncomputable (NULL — degenerate variance)
    # must be DEMOTED (fail closed), not silently keep its window by being filtered out.
    block = [{"id": "x", "pvalue": None, "selected_window": "RTH",
              "best_session": "RTH", "verdict_kind": "discovered"}]
    updates, stats = sgs.compute_fdr_demotions(block, 0.05)
    assert stats["candidates"] == 1 and stats["kept_discovered"] == 0
    assert stats["demoted_fdr_rejected"] == 1
    assert updates[0]["id"] == "x" and updates[0]["target_best_session"] == "GLOBEX" \
        and updates[0]["target_verdict_kind"] == "fdr_rejected"


def test_persist_fdr_result_rowcount_guard():
    _ensure_sqlalchemy_stub()
    db1 = _FakeDB({"w1": 1})
    sgs._persist_fdr_result(db1, "w1", "GLOBEX", "fdr_rejected", dry_run=False)
    p = db1.executed[0]
    assert p["bs"] == "GLOBEX" and p["vk"] == "fdr_rejected" and p["wid"] == "w1"
    try:                                                      # rc!=1 -> mass-write guard raises
        sgs._persist_fdr_result(_FakeDB({"w2": 5}), "w2", "GLOBEX", "fdr_rejected", dry_run=False)
        assert False, "rc!=1 must raise"
    except RuntimeError:
        pass
    sgs._persist_fdr_result(_FakeDB({"w3": None}), "w3", "GLOBEX", "fdr_rejected", dry_run=False)  # rc None -> warn
    dbd = _FakeDB({"w4": 9})
    sgs._persist_fdr_result(dbd, "w4", "GLOBEX", "fdr_rejected", dry_run=True)
    assert dbd.executed == []                                 # dry_run no-op
    sgs._persist_fdr_result(None, "w5", "GLOBEX", "fdr_rejected", dry_run=False)  # None db no-op


def _all_discovered_rows():
    return [("a", 0.001, "RTH", "RTH", "discovered"),
            ("b", 0.008, "ASIA", "ASIA", "discovered"),
            ("c", 0.039, "LONDON", "LONDON", "discovered"),
            ("d", 0.041, "OVERLAP", "OVERLAP", "discovered"),
            ("e", 0.900, "NY_EXT", "NY_EXT", "discovered")]


class _FakeFdrDBCommitFails(_FakeFdrDB):
    def commit(self): raise RuntimeError("commit boom")


def test_run_bh_fdr_pass_persist_anomaly_isolated_returns_1():
    _ensure_sqlalchemy_stub()
    # c/d/e are the demotions; make c's UPDATE touch 5 rows -> RuntimeError, isolated by SAVEPOINT.
    db = _FakeFdrDB(_all_discovered_rows(), rowcounts={"c": 5})
    rc = sgs.run_bh_fdr_pass(_fake_get_db(db), grid_version=3, q=0.05, dry_run=False, json_out=True)
    assert rc == 1                                            # a persist anomaly -> non-zero exit
    written = {u["wid"] for u in db.updates}
    assert "d" in written and "e" in written                 # other demotions still attempted/persist
    assert db.committed is True                               # batch still commits the survivors


def test_run_bh_fdr_pass_commit_failure_reraises():
    _ensure_sqlalchemy_stub()
    db = _FakeFdrDBCommitFails([("c", 0.9, "LONDON", "LONDON", "discovered")])   # 1 demotion -> commit
    try:
        sgs.run_bh_fdr_pass(_fake_get_db(db), grid_version=3, q=0.05, dry_run=False, json_out=True)
        assert False, "commit failure must re-raise"
    except RuntimeError:
        pass


def test_run_bh_fdr_pass_idempotent_on_post_fdr_state():
    _ensure_sqlalchemy_stub()
    # Rows ALREADY in post-FDR state (a/b kept; c/d/e demoted but window preserved) -> re-run writes
    # nothing. Proves driver-layer idempotency, not just the pure fn (pr-test MED).
    rows = [("a", 0.001, "RTH", "RTH", "discovered"),
            ("b", 0.008, "ASIA", "ASIA", "discovered"),
            ("c", 0.039, "LONDON", "GLOBEX", "fdr_rejected"),
            ("d", 0.041, "OVERLAP", "GLOBEX", "fdr_rejected"),
            ("e", 0.900, "NY_EXT", "GLOBEX", "fdr_rejected")]
    db = _FakeFdrDB(rows)
    rc = sgs.run_bh_fdr_pass(_fake_get_db(db), grid_version=3, q=0.05, dry_run=False, json_out=True)
    assert rc == 0 and db.updates == [] and db.committed is False


def test_grid_version_is_v3():
    # #625 bumped the vintage so the nightly scorer re-drains the fleet to populate p-values.
    assert SESSION_GRID_VERSION == 3


# --------------------------------------------------------------------------- #
# Deploy-drift schema-contract preflight (#753)
# --------------------------------------------------------------------------- #

class _FakeSchemaResult:
    def __init__(self, rows): self._rows = rows
    def fetchall(self): return self._rows


class _FakeSchemaDB:
    """Mimics the REAL preflight consumer path: execute(text("SELECT column_name ...")).fetchall()
    yields 1-tuples of column names (exactly information_schema.columns' shape). Single positional
    arg to execute() — the preflight query carries no bind params, unlike the persist path."""
    def __init__(self, present_columns):
        self.present = list(present_columns)
        self.statements = []
    def execute(self, stmt):
        self.statements.append(str(stmt))
        return _FakeSchemaResult([(c,) for c in self.present])


def test_missing_required_columns_all_present():
    # Full contract present -> nothing missing. Extra unrelated columns don't matter.
    assert sgs._missing_required_columns(sgs.REQUIRED_WINNER_COLUMNS) == []
    present = list(sgs.REQUIRED_WINNER_COLUMNS) + ["id", "instrument_id", "raw_results"]
    assert sgs._missing_required_columns(present) == []


def test_missing_required_columns_flags_absent_one():
    # THE #753 case: plumbing correct (table + every OTHER required column present) but the one
    # migration-added column absent -> the preflight FLAGS it (not verified-by-coincidence).
    present = [c for c in sgs.REQUIRED_WINNER_COLUMNS if c != "session_oos_pvalue"]
    assert sgs._missing_required_columns(present) == ["session_oos_pvalue"]


def test_missing_required_columns_order_preserved_multi():
    present = [c for c in sgs.REQUIRED_WINNER_COLUMNS
               if c not in ("session_oos_pvalue", "session_selected_window")]
    # Missing list follows REQUIRED_WINNER_COLUMNS order, not the input's.
    assert sgs._missing_required_columns(present) == [
        "session_oos_pvalue", "session_selected_window"]


def test_preflight_schema_contract_reads_real_consumer_path():
    _ensure_sqlalchemy_stub()
    # (a) full schema -> [] ; and the query hits information_schema for the winners table.
    db_ok = _FakeSchemaDB(list(sgs.REQUIRED_WINNER_COLUMNS) + ["id"])
    assert sgs.preflight_schema_contract(_fake_get_db(db_ok)) == []
    assert "information_schema.columns" in db_ok.statements[0]
    assert "winners" in db_ok.statements[0]
    # (b) one migration column absent -> flagged (the deploy-drift signal the fleet-stall hid).
    db_drift = _FakeSchemaDB(
        [c for c in sgs.REQUIRED_WINNER_COLUMNS if c != "session_verdict_kind"])
    assert sgs.preflight_schema_contract(_fake_get_db(db_drift)) == ["session_verdict_kind"]


def test_main_aborts_exit3_on_schema_drift():
    # main() must return 3 + print the loud 🚨 SCHEMA CONTRACT VIOLATION line (routing the wrapper
    # to its FAILED page) when the preflight finds a missing column, BEFORE any bar-load. Runs only
    # where main()'s heavy imports resolve (dora venv); skips cleanly on a depless host.
    try:
        import edge_validate  # noqa: F401
        import src.database.connection  # noqa: F401
    except Exception:
        print("SKIP test_main_aborts_exit3_on_schema_drift (engine deps absent — runs on dora venv)")
        return
    import io
    import contextlib
    orig_preflight = sgs.preflight_schema_contract
    orig_argv = sys.argv[:]
    sgs.preflight_schema_contract = lambda *a, **k: ["session_oos_pvalue"]
    sys.argv = ["session_grid_score.py", "--dry-run"]
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = sgs.main()
        out = buf.getvalue()
    finally:
        sgs.preflight_schema_contract = orig_preflight
        sys.argv = orig_argv
    assert rc == 3, f"expected exit 3 on schema drift, got {rc}"
    assert "SCHEMA CONTRACT VIOLATION" in out
    assert "session_oos_pvalue" in out
    assert "🚨" in out


# --------------------------------------------------------------------------- #
# #1241 — dead connections invalidate the outer transaction; retry the atomic
# persistence pass once on a fresh session instead of burying the root cause in
# one PendingRollbackError per remaining row.
# --------------------------------------------------------------------------- #

def _install_fake_sqlalchemy(monkeypatch):
    """Install only the sqlalchemy surface these persistence fakes need."""
    import types

    class PendingRollbackError(Exception):
        pass

    class DBAPIError(Exception):
        def __init__(self, message="dbapi error", *, connection_invalidated=False):
            super().__init__(message)
            self.connection_invalidated = connection_invalidated

    class InterfaceError(Exception):
        pass

    class OperationalError(DBAPIError):
        pass

    module = types.ModuleType("sqlalchemy")
    module.text = lambda sql: sql
    module.exc = types.SimpleNamespace(
        PendingRollbackError=PendingRollbackError,
        DBAPIError=DBAPIError,
        InterfaceError=InterfaceError,
        OperationalError=OperationalError,
    )
    monkeypatch.setitem(sys.modules, "sqlalchemy", module)
    return module.exc


class _FailingExecuteDB(_FakeDB):
    def __init__(self, rowcounts, error, fail_on_execute=1):
        super().__init__(rowcounts)
        self.error = error
        self.fail_on_execute = fail_on_execute
        self.execute_calls = 0

    def execute(self, stmt, params):
        self.execute_calls += 1
        if self.execute_calls == self.fail_on_execute:
            raise self.error
        return super().execute(stmt, params)


class _FailingCommitDB(_FakeDB):
    def __init__(self, rowcounts, error):
        super().__init__(rowcounts)
        self.error = error

    def commit(self):
        raise self.error


def _fake_get_db_sequence(*dbs):
    remaining = list(dbs)

    def get_db():
        assert remaining, "persistence opened more sessions than expected"
        return _FakeDBCtx(remaining.pop(0))

    return get_db


def _scored_items(n=3):
    return [{"winner_id": f"scored-{i}", "scored": True, "best_session": "RTH",
             "sessions_tried": 1} for i in range(n)]


def _backoff_items(n=3):
    return [{"winner_id": f"backoff-{i}", "scored": False, "is_error_defer": False}
            for i in range(n)]


def test_is_connection_error_discriminates_transaction_death(monkeypatch):
    exc = _install_fake_sqlalchemy(monkeypatch)
    assert sgs._is_connection_error(RuntimeError("rowcount guard")) is False
    assert sgs._is_connection_error(exc.OperationalError("ordinary operational error")) is False
    assert sgs._is_connection_error(exc.PendingRollbackError("pending rollback")) is True
    assert sgs._is_connection_error(
        exc.DBAPIError("SSL connection closed", connection_invalidated=True)) is True


def test_is_connection_error_against_real_sqlalchemy_types():
    """Fidelity guard for the classifier: the fake above cannot prove the discriminator holds for
    the types production actually raises. It matters because the real 2026-07-29 failure was a
    `(psycopg2.OperationalError) SSL connection has been closed unexpectedly`, and the real
    OperationalError IS a DBAPIError subclass — so `connection_invalidated` is the ONLY thing
    separating 'retry the pass' from 'abort a whole chunk on one ordinary row error'.
    """
    sa_exc = pytest.importorskip("sqlalchemy.exc")   # skipped on a depless interpreter

    def op_error(msg, *, invalidated):
        return sa_exc.OperationalError("UPDATE winners SET ...", {},
                                       Exception(msg), connection_invalidated=invalidated)

    # An ordinary OperationalError must NOT abort the chunk, even though it is a DBAPIError.
    assert sgs._is_connection_error(op_error("deadlock detected", invalidated=False)) is False
    # The exact production shape must abort-and-retry.
    assert sgs._is_connection_error(
        op_error("SSL connection has been closed unexpectedly", invalidated=True)) is True
    assert sgs._is_connection_error(sa_exc.PendingRollbackError("pending rollback")) is True
    assert sgs._is_connection_error(
        sa_exc.InterfaceError("connection already closed", {}, Exception("gone"))) is True
    # The existing rowcount!=1 guard raises RuntimeError — must stay SAVEPOINT-isolated.
    assert sgs._is_connection_error(RuntimeError("touched 0 rows (expected 1)")) is False


def test_persist_chunk_retries_dead_connection_without_anomaly_spam(monkeypatch, capsys):
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingExecuteDB({}, exc.DBAPIError(
        "SSL connection has been closed unexpectedly", connection_invalidated=True))
    second = _FakeDB({})
    sgs._PERSIST_RECONNECTS = 0
    persisted, failures = sgs.persist_chunk(_fake_get_db_sequence(first, second), _scored_items(), 1)
    out = capsys.readouterr().out
    assert persisted == 3 and failures == 0 and second.committed is True
    assert sgs._PERSIST_RECONNECTS == 1
    assert "🚨 ALARM:" in out and "SSL connection has been closed unexpectedly" in out
    assert out.count("persist anomaly winner") == 0, "dead session must abort, not emit derivatives"


def test_connection_loss_at_commit_is_in_doubt_and_never_retried(monkeypatch, capsys):
    """A commit-time loss must NOT be retried — the server may already have committed, so
    re-running would double-apply _persist_defer_backoff's non-idempotent counter bump.
    """
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingCommitDB({}, exc.DBAPIError("SSL connection lost at commit",
                                                connection_invalidated=True))
    unused = _FakeDB({})       # must never be opened
    sgs._PERSIST_RECONNECTS = 0
    with pytest.raises(exc.DBAPIError):
        sgs.persist_chunk(_fake_get_db_sequence(first, unused), _scored_items(), 1)
    out = capsys.readouterr().out
    assert sgs._PERSIST_RECONNECTS == 0, "an in-doubt commit must not count as a reconnect"
    assert unused.committed is False, "in-doubt commit must not reopen a session and retry"
    assert "IN DOUBT" in out and "NOT retried" in out
    assert "🚨 ALARM:" not in out, "an in-doubt commit is CRITICAL, never a retry ALARM"


def test_defer_backoff_connection_loss_at_commit_is_in_doubt_and_never_retried(monkeypatch, capsys):
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingCommitDB({}, exc.DBAPIError("SSL connection lost at commit",
                                                connection_invalidated=True))
    unused = _FakeDB({})
    sgs._PERSIST_RECONNECTS = 0
    with pytest.raises(exc.DBAPIError):
        sgs.persist_defer_backoff(_fake_get_db_sequence(first, unused), _backoff_items())
    out = capsys.readouterr().out
    assert sgs._PERSIST_RECONNECTS == 0 and unused.committed is False
    assert "IN DOUBT" in out and "backoff bumps" in out


def test_persist_defer_backoff_retries_dead_connection_without_anomaly_spam(monkeypatch, capsys):
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingExecuteDB({}, exc.DBAPIError(
        "SSL connection has been closed unexpectedly", connection_invalidated=True))
    second = _FakeDB({})
    sgs._PERSIST_RECONNECTS = 0
    persisted, failures = sgs.persist_defer_backoff(
        _fake_get_db_sequence(first, second), _backoff_items())
    out = capsys.readouterr().out
    assert persisted == 3 and failures == 0 and second.committed is True
    assert sgs._PERSIST_RECONNECTS == 1
    assert "🚨 ALARM:" in out and "SSL connection has been closed unexpectedly" in out
    assert out.count("defer-backoff anomaly winner") == 0, "dead session must abort, not spam"


def test_persist_chunk_reraises_after_second_connection_loss(monkeypatch, capsys):
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingExecuteDB({}, exc.DBAPIError("first loss", connection_invalidated=True))
    second = _FailingExecuteDB({}, exc.DBAPIError("second loss", connection_invalidated=True))
    with pytest.raises(exc.DBAPIError):
        sgs.persist_chunk(_fake_get_db_sequence(first, second), _scored_items(), 1)
    out = capsys.readouterr().out
    assert "🚨 CRITICAL:" in out and "connection lost twice" in out and "3 verdicts" in out


def test_persist_defer_backoff_reraises_after_second_connection_loss(monkeypatch, capsys):
    exc = _install_fake_sqlalchemy(monkeypatch)
    first = _FailingExecuteDB({}, exc.DBAPIError("first loss", connection_invalidated=True))
    second = _FailingExecuteDB({}, exc.DBAPIError("second loss", connection_invalidated=True))
    with pytest.raises(exc.DBAPIError):
        sgs.persist_defer_backoff(_fake_get_db_sequence(first, second), _backoff_items())
    out = capsys.readouterr().out
    assert "🚨 CRITICAL:" in out and "connection lost twice" in out and "3 backoff bumps" in out


def test_persist_chunk_nonconnection_row_error_keeps_old_savepoint_path(monkeypatch, capsys):
    _install_fake_sqlalchemy(monkeypatch)
    db = _FakeDB({"scored-1": 0})
    persisted, failures = sgs.persist_chunk(_fake_get_db(db), _scored_items(), 1)
    out = capsys.readouterr().out
    assert persisted == 2 and failures == 1 and db.committed is True
    assert out.count("persist anomaly winner") == 1


def test_persist_defer_backoff_nonconnection_row_error_keeps_old_savepoint_path(monkeypatch, capsys):
    _install_fake_sqlalchemy(monkeypatch)
    db = _FakeDB({"backoff-1": 0})
    persisted, failures = sgs.persist_defer_backoff(_fake_get_db(db), _backoff_items())
    out = capsys.readouterr().out
    assert persisted == 2 and failures == 1 and db.committed is True
    assert out.count("defer-backoff anomaly winner") == 1


# pytest.skip/importorskip raise Skipped, which derives from BaseException (NOT Exception) — the
# standalone runner must catch it explicitly or one skipped test aborts the whole run (#1241 review
# LOW). `pytest.skip.Exception` is the public handle for that class and is the same object as
# `_pytest.outcomes.Skipped`; note `pytest.outcomes` is NOT an attribute of `pytest`, so reaching
# for it silently yields nothing and re-opens the bug.
_SKIP_EXCEPTION = getattr(pytest.skip, "Exception", None)
assert _SKIP_EXCEPTION is not None, "cannot resolve pytest's Skipped class — skips would abort"
_SKIP_EXCEPTIONS = (_SKIP_EXCEPTION,)


def _run_all():
    fns = [g for n, g in sorted(globals().items()) if n.startswith("test_") and callable(g)]
    passed = failed = skipped = 0
    for fn in fns:
        monkeypatch = pytest.MonkeyPatch()
        stdout, stderr = io.StringIO(), io.StringIO()
        capsys = types.SimpleNamespace(
            readouterr=lambda: types.SimpleNamespace(out=stdout.getvalue(), err=stderr.getvalue()))
        kwargs = {}
        for name in inspect.signature(fn).parameters:
            if name == "monkeypatch":
                kwargs[name] = monkeypatch
            elif name == "capsys":
                kwargs[name] = capsys
            else:
                raise AssertionError(f"_run_all cannot provide fixture {name!r}")
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                fn(**kwargs)
            passed += 1; print(f"  ok   {fn.__name__}")
        # pytest's Skipped derives from BaseException, so a plain `except Exception` would let an
        # importorskip ESCAPE this runner instead of being reported as a skip (#1241 review LOW).
        except _SKIP_EXCEPTIONS as ex:  # noqa: BLE001
            skipped += 1; print(f"  skip {fn.__name__}: {ex}")
        except Exception as ex:  # noqa: BLE001
            failed += 1; print(f"  FAIL {fn.__name__}: {ex!r}")
        finally:
            monkeypatch.undo()
    print(f"--- PASS={passed} FAIL={failed} SKIP={skipped}")
    return failed == 0


if __name__ == "__main__":
    raise SystemExit(0 if _run_all() else 1)
