#!/usr/bin/env python3
"""Unit tests for the pure core of session_grid_score.py (#598 P1 CORE).

Covers the DB/engine-free core: Šidák correction, in-sample window selection, the
selection-aware verdict gate (fakes isolate the gate; one integration test wires the REAL
edge_validate primitives), and the canonical session.et_in_window. All heavy imports in
session_grid_score / edge_validate / session are lazy or stdlib-only, so this imports on a
depless Mac py3.9.

Run:  python3 scripts/__tests__/test_session_grid_score.py   (also pytest-collectable)
"""
import math
import os
import sys
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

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
    base_oos = [0.0] * 10
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [2.0] * 30, [2.0] * 60)
    ci = _make_fake_ci({id(base_oos): (None, None, 0)})    # baseline OOS uncomputable
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_baseline_oos_trades=50)
    assert r["scored"] is False and r["is_error_defer"] is False
    assert r["best_session"] is None


def test_verdict_baseline_too_few_oos_defers():
    base_oos = [1.0] * 40
    s = _sessions([1.0] * 30, base_oos, "OVERLAP", [2.0] * 30, [2.0] * 60)
    ci = _make_fake_ci({id(base_oos): (1.0, 0.9, 40)})     # n=40 < min 50
    r = sgs.decide_session_verdict(s, ci_fn=ci, edge_verdict_fn=_make_fake_edge(),
                                   min_baseline_oos_trades=50)
    assert r["scored"] is False and r["is_error_defer"] is False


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
        self.executed = []
    def begin_nested(self): return _FakeNested()
    def execute(self, stmt, params):
        self.executed.append(params)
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
