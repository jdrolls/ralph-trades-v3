"""
Tests for the edge-validated engine (scripts/edge_validate.py, issue #486).

POLLUTION IMMUNITY (graduated FixIssue gotcha): sibling test files in this suite mock
`pandas` / `src.config` in sys.modules at import time (e.g. test_bar_export_alert.py,
test_live_risk.py). Alphabetical pytest collection can leave those MagicMocks installed
before our tests run. So:
  * The PURE-logic tests (decide_edge_verdict, compute_expectancy_ci) import nothing heavy —
    they're immune by construction.
  * The DataFrame tests (split_oos_insample, validate_winner with a real df) use an autouse
    fixture that restores REAL pandas/numpy into sys.modules at CALL time (after collection),
    so the lazy `import pandas as pd` inside the function gets the real module regardless.

The module under test imports only stdlib at top level (heavy deps are lazy), so loading it
here never triggers the engine venv.
"""

import os
import sys
import types
import math
import random
import importlib.util

import pytest

# ── Load scripts/edge_validate.py by path (stdlib-only at module top → safe) ──
_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "edge_validate.py")
_spec = importlib.util.spec_from_file_location("edge_validate_under_test", _MOD_PATH)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def _restore_real(mod_name):
    """Drop a non-ModuleType (MagicMock) sys.modules entry and re-import the real module."""
    existing = sys.modules.get(mod_name)
    if existing is not None and not isinstance(existing, types.ModuleType):
        del sys.modules[mod_name]
    importlib.import_module(mod_name)


@pytest.fixture
def real_pandas():
    """Ensure REAL pandas/numpy are in sys.modules before a DataFrame test runs."""
    try:
        _restore_real("numpy")
        _restore_real("pandas")
        import pandas as pd  # noqa
    except Exception:
        pytest.skip("pandas/numpy not importable in this environment")
    return pd


@pytest.fixture
def real_numpy():
    """Ensure REAL numpy is in sys.modules before a test that hits the bootstrap numpy path.

    Without this, a sibling's MagicMock numpy makes the numpy bootstrap return a MagicMock
    whose float() silently yields 1.0 — a spurious pass/fail. (Graduated pollution gotcha.)
    """
    try:
        _restore_real("numpy")
        import numpy  # noqa
    except Exception:
        pytest.skip("numpy not importable in this environment")
    return numpy


# ─────────────────────────────────────────────────────────────────────────────
# compute_expectancy_ci — pure
# ─────────────────────────────────────────────────────────────────────────────
def test_ci_empty_is_uncomputable():
    assert ev.compute_expectancy_ci([]) == (None, None, 0)
    assert ev.compute_expectancy_ci(None) == (None, None, 0)


def test_ci_nan_or_inf_poisons_sample_failsafe():
    # A single non-finite mark must yield uncomputable → caller DEFERS (never passes).
    assert ev.compute_expectancy_ci([10.0, 20.0, float("nan"), 30.0]) == (None, None, 0)
    assert ev.compute_expectancy_ci([10.0, float("inf")]) == (None, None, 0)
    assert ev.compute_expectancy_ci([1.0, None, 2.0]) == (None, None, 0)


def test_ci_single_trade_returns_none_ci_low():
    # n==1 → ci_low=None so EVERY caller fail-safes (safe-by-construction, hunter F6).
    exp, ci_low, n = ev.compute_expectancy_ci([42.0])
    assert exp == 42.0 and ci_low is None and n == 1


def test_ci_strongly_positive_excludes_zero(real_numpy):
    profits = [50.0] * 40 + [40.0] * 40 + [60.0] * 40  # all positive, tight
    exp, ci_low, n = ev.compute_expectancy_ci(profits, n_boot=1000)
    assert n == 120
    assert exp > 0
    assert ci_low > 0  # CI excludes zero


def test_ci_centered_on_zero_includes_zero(real_numpy):
    profits = ([100.0] * 30) + ([-100.0] * 30)  # mean 0, wide
    exp, ci_low, n = ev.compute_expectancy_ci(profits, n_boot=1000)
    assert abs(exp) < 1e-9
    assert ci_low <= 0  # CI includes (or sits below) zero


def test_ci_deterministic_same_seed(real_numpy):
    profits = [3.0, -1.0, 5.0, -2.0, 4.0, 1.0, -3.0, 6.0]
    a = ev.compute_expectancy_ci(profits, n_boot=500, seed=486)
    b = ev.compute_expectancy_ci(profits, n_boot=500, seed=486)
    assert a == b


# ─────────────────────────────────────────────────────────────────────────────
# decide_edge_verdict — pure (every gate)
# ─────────────────────────────────────────────────────────────────────────────
def test_verdict_failsafe_none_metrics_defers():
    s, r = ev.decide_edge_verdict(None, None, None, 1.0, 20, 0.5)
    assert s == "discovered"
    assert "fail-safe" in r


def test_verdict_failsafe_non_finite_defers():
    s, _ = ev.decide_edge_verdict(float("nan"), 1.0, 50, 1.0, 20, 0.5)
    assert s == "discovered"
    s2, _ = ev.decide_edge_verdict(1.0, float("inf"), 50, 1.0, 20, 0.5)
    assert s2 == "discovered"


def test_verdict_sub_n_stays_discovered_not_rejected():
    # ISC-4: fewer than N OOS trades → DEFER, never edge_rejected, never edge_validated.
    s, r = ev.decide_edge_verdict(5.0, 2.0, 19, 4.0, 20, 0.5)
    assert s == "discovered"
    assert "< min 20" in r


def test_verdict_hard_floor_min2_even_when_cli_lower():
    # code-reviewer / hunter F6: a CLI --min-oos-trades 1 cannot validate on 1 trade.
    s, r = ev.decide_edge_verdict(5.0, 2.0, 1, 4.0, 1, 0.5)
    assert s == "discovered"
    assert "< min 2" in r


def test_verdict_ci_includes_zero_rejects():
    # ISC-3: ≥N trades but CI lower bound ≤ 0 → edge_rejected.
    s, r = ev.decide_edge_verdict(5.0, -0.01, 50, 4.0, 20, 0.5)
    assert s == "edge_rejected"
    assert "CI includes zero" in r


def test_verdict_below_discovery_bound_rejects():
    # ISC-5: CI>0 but OOS expectancy below frac×discovery expectancy → edge_rejected.
    s, r = ev.decide_edge_verdict(4.0, 1.0, 50, 10.0, 20, 0.5)  # floor=5, oos=4
    assert s == "edge_rejected"
    assert "discovery" in r


def test_verdict_rejects_nonpositive_insample_baseline():
    # Forge C3: lost/break-even money in-sample but OOS CI>0 = overfit signature → REJECT.
    s, r = ev.decide_edge_verdict(8.0, 2.0, 50, -3.0, 20, 0.5)
    assert s == "edge_rejected"
    assert "overfit" in r
    s0, _ = ev.decide_edge_verdict(8.0, 2.0, 50, 0.0, 20, 0.5)
    assert s0 == "edge_rejected"


def test_verdict_defers_uncomputable_insample_baseline():
    # Forge C3: no/uncomputable discovery baseline → DEFER (cannot anchor the bound), never pass.
    s, r = ev.decide_edge_verdict(8.0, 2.0, 50, None, 20, 0.5)
    assert s == "discovered"
    assert "uncomputable" in r
    s2, _ = ev.decide_edge_verdict(8.0, 2.0, 50, float("nan"), 20, 0.5)
    assert s2 == "discovered"


def test_verdict_passes_when_all_gates_clear():
    s, r = ev.decide_edge_verdict(8.0, 2.0, 50, 10.0, 20, 0.5)  # floor=5, oos=8≥5, ci>0
    assert s == "edge_validated"
    assert "validated" in r


# ─────────────────────────────────────────────────────────────────────────────
# split_oos_insample — needs real pandas (autouse-restored)
# ─────────────────────────────────────────────────────────────────────────────
def _make_trades(real_pandas, rows):
    return real_pandas.DataFrame(rows)


def test_split_oos_purity_only_after_boundary(real_pandas):
    # ISC-2: every counted OOS trade entered AFTER the boundary day.
    pd = real_pandas
    boundary = "2026-05-01 00:00:00"  # midnight → whole 05-01 day is in-sample
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime([
            "2026-04-15 10:00", "2026-04-30 23:59", "2026-05-01 00:00",  # in-sample
            "2026-05-02 10:00", "2026-05-10 11:00",                      # OOS
        ]),
        "Profit": [1.0, 2.0, 3.0, 4.0, 5.0],
    })
    oos, ins, bad = ev.split_oos_insample(df, boundary)
    assert bad is False
    assert sorted(oos) == [4.0, 5.0]
    assert sorted(ins) == [1.0, 2.0, 3.0]


def test_split_midnight_boundary_excludes_same_day_afternoon(real_pandas):
    # Forge C1: a same-training-day afternoon trade must NOT leak into OOS.
    pd = real_pandas
    boundary = "2026-05-01 00:00:00"  # date-derived midnight
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-05-01 14:30", "2026-05-02 09:00"]),
        "Profit": [9.0, 3.0],
    })
    oos, ins, bad = ev.split_oos_insample(df, boundary)
    assert bad is False
    assert oos == [3.0]   # only the next-day trade
    assert ins == [9.0]   # the same-day-afternoon trade stays in-sample


def test_split_subday_boundary_is_exact(real_pandas):
    # A sub-day (non-midnight) boundary splits at the exact timestamp, not the calendar day.
    pd = real_pandas
    boundary = "2026-05-01 12:00:00"
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-05-01 11:00", "2026-05-01 13:00"]),
        "Profit": [2.0, 8.0],
    })
    oos, ins, bad = ev.split_oos_insample(df, boundary)
    assert bad is False
    assert oos == [8.0]
    assert ins == [2.0]


def test_split_nan_oos_profit_flags_bad_mark(real_pandas):
    # ISC-6 / hunter F1: a non-finite OOS mark → bad_mark True → caller DEFERS.
    pd = real_pandas
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-05-02 10:00", "2026-05-03 10:00"]),
        "Profit": [4.0, float("nan")],
    })
    _, _, bad = ev.split_oos_insample(df, "2026-05-01 00:00:00")
    assert bad is True


def test_split_nan_insample_profit_flags_bad_mark(real_pandas):
    # Forge C2 / hunter F3: a non-finite IN-SAMPLE mark must ALSO defer (can't trust baseline).
    pd = real_pandas
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-04-15 10:00", "2026-05-05 10:00"]),
        "Profit": [float("nan"), 5.0],
    })
    _, _, bad = ev.split_oos_insample(df, "2026-05-01 00:00:00")
    assert bad is True


def test_split_nat_entry_flags_bad_mark(real_pandas):
    # hunter F1: an unparseable EntryTime → NaT → bad_mark True (can't place vs boundary).
    pd = real_pandas
    df = _make_trades(real_pandas, {
        "EntryTime": ["2026-05-02 10:00", "garbage-not-a-date"],
        "Profit": [4.0, 99.0],
    })
    _, _, bad = ev.split_oos_insample(df, "2026-05-01 00:00:00")
    assert bad is True


def test_split_empty_df(real_pandas):
    oos, ins, bad = ev.split_oos_insample(real_pandas.DataFrame(), "2026-05-01")
    assert oos == [] and ins == [] and bad is False


def test_split_missing_columns_defers(real_pandas):
    # Unexpected df shape (no EntryTime/Profit) → uncomputable → bad_mark True.
    df = real_pandas.DataFrame({"foo": [1, 2]})
    oos, ins, bad = ev.split_oos_insample(df, "2026-05-01")
    assert bad is True


def test_split_tz_aware_entry_times(real_pandas):
    # Boundary naive (timestamp w/o tz, as stored); EntryTime tz-aware → must still split.
    pd = real_pandas
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-04-20 10:00", "2026-05-05 10:00"]).tz_localize("UTC"),
        "Profit": [2.0, 7.0],
    })
    oos, ins, bad = ev.split_oos_insample(df, "2026-05-01 00:00:00")
    assert bad is False
    assert oos == [7.0]
    assert ins == [2.0]


# ─────────────────────────────────────────────────────────────────────────────
# End-to-end verdict path with a fake db (no real DB)
# ─────────────────────────────────────────────────────────────────────────────
class _FakeResult:
    def __init__(self, rowcount=1):
        self.rowcount = rowcount


class _FakeDB:
    def __init__(self, rowcount=1):
        self.calls = []
        self._rowcount = rowcount

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        return _FakeResult(self._rowcount)


class _Args:
    def __init__(self, **kw):
        self.min_oos_trades = kw.get("min_oos_trades", 20)
        self.ci_confidence = kw.get("ci_confidence", 0.95)
        self.ci_bootstrap = kw.get("ci_bootstrap", 500)
        self.ci_seed = kw.get("ci_seed", 486)
        self.expectancy_bound_frac = kw.get("expectancy_bound_frac", 0.5)
        self.dry_run = kw.get("dry_run", False)
        self.tp_optimistic_fill = kw.get("tp_optimistic_fill", False)


def test_validate_winner_defers_on_null_boundary_no_write_when_dry():
    db = _FakeDB()
    w = {"id": "w1", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": None}
    r = ev.validate_winner(db, w, _Args(dry_run=True), 0.10)
    assert r["edge_status"] == "discovered"
    assert r["is_error_defer"] is True
    assert "NULL discovery_data_end" in r["reason"]
    assert db.calls == []  # dry-run writes nothing


def test_validate_winner_defers_on_backtest_error_and_never_passes(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"error": "No data for ZZ"})
    w = {"id": "w2", "strategy_type_id": "orb", "instrument_id": "ZZ.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-01"}
    r = ev.validate_winner(db, w, _Args(dry_run=False), 0.10)
    assert r["edge_status"] == "discovered"     # fail-safe: never edge_validated on error
    assert r["is_error_defer"] is True
    assert "defer" in r["reason"]
    assert len(db.calls) == 1
    _, params = db.calls[0]
    assert params["wid"] == "w2"
    assert params["s"] == "discovered"
    assert params["va"] is None                  # edge_validated_at only set on a pass


def test_validate_winner_defers_on_bad_mark_never_passes(real_pandas, monkeypatch):
    # hunter F1/F3 e2e: a trades_df with a non-finite Profit → DEFER, flagged as error-defer.
    pd = real_pandas
    df = pd.DataFrame({
        "EntryTime": pd.to_datetime(["2026-05-02 10:00", "2026-05-03 10:00"]),
        "Profit": [4.0, float("nan")],
    })
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"trades_df": df})
    db = _FakeDB()
    w = {"id": "wbad", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-01"}
    r = ev.validate_winner(db, w, _Args(dry_run=False), 0.10)
    assert r["edge_status"] == "discovered"
    assert r["is_error_defer"] is True
    assert "fail-safe" in r["reason"]
    _, params = db.calls[0]
    assert params["s"] == "discovered" and params["va"] is None


def test_compute_winner_verdict_passes_adverse_tp_fill_by_default(monkeypatch):
    """#494: edge_validate's verdict path opts into the worst-case adverse-TP fill."""
    captured = {}

    def _capture(stype, instrument, params, eta, conservative_tp_fill=False, **kw):
        # **kw absorbs #1472's with_regime_features so this #494 stub stays a
        # conservative_tp_fill assertion, not an exact-kwarg pin on the callee.
        captured["conservative_tp_fill"] = conservative_tp_fill
        captured.update(kw)
        return {"error": "stop here"}  # short-circuit to DEFER

    monkeypatch.setattr(ev, "run_full_backtest", _capture)
    w = {"id": "wtp", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-01"}
    ev.compute_winner_verdict(w, _Args(), 0.10)
    assert captured["conservative_tp_fill"] is True


def test_compute_winner_verdict_tp_optimistic_flag_reverts_to_legacy(monkeypatch):
    """#494: --tp-optimistic-fill threads through as conservative_tp_fill=False."""
    captured = {}

    def _capture(stype, instrument, params, eta, conservative_tp_fill=False, **kw):
        # **kw absorbs #1472's with_regime_features so this #494 stub stays a
        # conservative_tp_fill assertion, not an exact-kwarg pin on the callee.
        captured["conservative_tp_fill"] = conservative_tp_fill
        captured.update(kw)
        return {"error": "stop here"}

    monkeypatch.setattr(ev, "run_full_backtest", _capture)
    w = {"id": "wtp2", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-01"}
    ev.compute_winner_verdict(w, _Args(tp_optimistic_fill=True), 0.10)
    assert captured["conservative_tp_fill"] is False


def test_get_instrument_config_threads_conservative_tp_fill(monkeypatch):
    """#494: the flag lands in the backtester instrument config; defaults OFF."""
    import types

    fake_apex = types.SimpleNamespace(
        INSTRUMENT_CONFIG={"ES": {"tick_value": 12.5, "point_value": 50.0, "fee": 4.0}}
    )
    fake_mod = types.SimpleNamespace(ApexPhaseSimulator=fake_apex)
    monkeypatch.setitem(sys.modules, "src.core.apex", fake_mod)

    cfg_off = ev._get_instrument_config("ES.v.0", 0.10)
    cfg_on = ev._get_instrument_config("ES.v.0", 0.10, conservative_tp_fill=True)
    assert cfg_off["conservative_tp_fill"] is False        # default OFF — shared callers safe
    assert cfg_on["conservative_tp_fill"] is True


def test_get_instrument_config_resolves_agriculture_symbols():
    """#1362: ZC/ZS are `instruments.active=true` (migrate_v4-0_all.sql), allowed in
    firm_instrument_matrix.py, and fully wired for data (IBKR/Databento backfill, roll
    calendar) — but were missing from the REAL ApexPhaseSimulator.INSTRUMENT_CONFIG, so
    every winner on either symbol permanently ERROR-deferred ("No instrument config for
    ZC/ZS") in every consumer of this dict. This uses the real (non-monkeypatched) apex
    module — the prior sibling test above only proves the plumbing works against a fake
    dict, which would stay green even if the real dict regressed.
    """
    _restore_real("src.core.apex")
    for symbol in ("ZC", "ZS"):
        cfg = ev._get_instrument_config(f"{symbol}.v.0", 0.10)
        assert cfg is not None, f"{symbol}: no instrument config resolved — #1362 regression"
        assert cfg["point_value"] == 50.0
        assert cfg["tick_size"] == pytest.approx(0.25)
        assert cfg["fee"] == 2.5


def test_persist_raises_on_multi_row_update():
    db = _FakeDB(rowcount=7)
    with pytest.raises(RuntimeError):
        ev._persist(db, "w3", "edge_validated", 5.0, 2.0, 50, dry_run=False)


def test_persist_raises_on_zero_row_update():
    # Forge H4: a 0-row UPDATE (winner vanished) means the verdict was NOT written → raise.
    db = _FakeDB(rowcount=0)
    with pytest.raises(RuntimeError):
        ev._persist(db, "w3b", "edge_validated", 5.0, 2.0, 50, dry_run=False)


def test_persist_warns_on_unknown_rowcount(capsys):
    # hunter F4: a driver returning None rowcount can't be verified → warn, do not silently trust.
    db = _FakeDB(rowcount=None)
    ev._persist(db, "w3c", "edge_rejected", -1.0, -2.0, 50, dry_run=False)
    out = capsys.readouterr().out
    assert "unknown rowcount" in out
    assert len(db.calls) == 1


def test_persist_sets_validated_at_only_on_pass():
    db = _FakeDB()
    ev._persist(db, "w4", "edge_validated", 5.0, 2.0, 50, dry_run=False)
    _, params = db.calls[0]
    assert params["s"] == "edge_validated"
    assert params["va"] is not None
    db2 = _FakeDB()
    ev._persist(db2, "w5", "edge_rejected", -1.0, -2.0, 50, dry_run=False)
    _, params2 = db2.calls[0]
    assert params2["va"] is None


# ─────────────────────────────────────────────────────────────────────────────
# #1089 — entry-session gating of the backtest counterfactual
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def rth_session(real_pandas):
    """The real RTH SessionConfig (09:30-16:00 ET, Mon-Fri) the live executor uses."""
    _restore_real("src")
    mod = importlib.import_module("src.live.session")
    return mod.get_session_config(None, None, None)


def _utc_index(real_pandas, day, et_hhmm):
    """Naive-UTC DatetimeIndex for a list of (hour, minute) ET wall-clock times on `day`."""
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    stamps = []
    for h, m in et_hhmm:
        et = _dt(day[0], day[1], day[2], h, m, tzinfo=ZoneInfo("America/New_York"))
        stamps.append(et.astimezone(ZoneInfo("UTC")).replace(tzinfo=None))
    return real_pandas.DatetimeIndex(stamps)


def test_1089_mask_drops_overnight_keeps_rth(real_pandas, rth_session):
    # 2026-06-08 is a Monday. 03:00 ET is a Globex signal the RTH-gated live seat can never
    # take; 10:15 ET is inside the session.
    idx = _utc_index(real_pandas, (2026, 6, 8), [(3, 0), (10, 15)])
    signals = real_pandas.Series([True, True], index=idx)
    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)
    assert list(out) == [False, True]


def test_1089_mask_never_sets_a_false_signal_true(real_pandas, rth_session):
    idx = _utc_index(real_pandas, (2026, 6, 8), [(10, 15), (11, 0)])
    signals = real_pandas.Series([False, True], index=idx)
    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)
    assert list(out) == [False, True]


def test_1089_mask_equals_naive_per_bar_loop(real_pandas, rth_session):
    """The vectorized (weekday, hour, minute) keying must equal a per-bar can_enter loop."""
    from zoneinfo import ZoneInfo
    times = [(h, m) for h in range(0, 24) for m in (0, 17, 29, 30, 31, 54, 55, 59)]
    # Monday through Sunday, so the trading-days axis is exercised too.
    frames = []
    for dom in range(8, 15):
        frames.append(_utc_index(real_pandas, (2026, 6, dom), times))
    idx = frames[0].append(frames[1:])
    signals = real_pandas.Series([True] * len(idx), index=idx)

    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)

    et = ZoneInfo("America/New_York")
    from datetime import timedelta
    expected = [
        bool(rth_session.can_enter(
            ts.tz_localize("UTC").tz_convert(et).to_pydatetime() + timedelta(seconds=60)))
        for ts in idx
    ]
    assert list(out) == expected


def test_1089_boundary_grace_keeps_pre_open_signal(real_pandas, rth_session):
    """#590 boundary pairing: a 09:28 ET signal the live seat executes at ~09:31 must survive.

    Without the grace the pre-simulation gate would drop the backtest side and orphan that
    live trade into unmatched_live — the exact regression #590 warned about.
    """
    idx = _utc_index(real_pandas, (2026, 6, 8), [(9, 28), (3, 0)])
    signals = real_pandas.Series([True, True], index=idx)

    ungraced = ev.mask_signals_to_entry_session(signals, idx, rth_session, 0)
    assert list(ungraced) == [False, False]

    graced = ev.mask_signals_to_entry_session(signals, idx, rth_session, 180)
    assert list(graced) == [True, False]  # boundary kept, overnight still dropped


def test_1089_mask_gates_entry_columns_of_the_real_signals_frame(real_pandas, rth_session):
    """PRODUCTION SHAPE. `generate_signals` returns a DataFrame and VectorizedBacktester.run
    reads only `entry_long`/`entry_short`; exit columns must survive untouched."""
    idx = _utc_index(real_pandas, (2026, 6, 8), [(3, 0), (10, 15)])
    signals = real_pandas.DataFrame({
        "entry_long": [True, True],
        "entry_short": [True, False],
        "exit_long": [True, True],      # exits are NOT gated
        "exit_short": [True, True],
    }, index=idx)

    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)

    assert list(out["entry_long"]) == [False, True]     # 03:00 ET cleared
    assert list(out["entry_short"]) == [False, False]
    assert list(out["exit_long"]) == [True, True]       # untouched
    assert list(out["exit_short"]) == [True, True]
    assert list(signals["entry_long"]) == [True, True]  # caller's frame not mutated


def test_1089_mask_gates_the_entry_bar_not_the_signal_bar(real_pandas, rth_session):
    """VectorizedBacktester enters at the NEXT bar (entry_idx = i+1), so the gate must be
    evaluated there. RTH's no_new_entries_minutes=5 makes the 15:55 cutoff the sharp edge:

      15:53 signal -> 15:54 entry -> legal   -> kept
      15:54 signal -> 15:55 entry -> ILLEGAL -> dropped (a live seat would never take it)

    Gating the signal bar instead would admit the 15:54 signal and let a spurious live 15:55
    fill pair with it (cross-vendor review of PR #1141, HIGH).
    """
    idx = _utc_index(real_pandas, (2026, 6, 8), [(15, 53), (15, 54)])
    signals = real_pandas.Series([True, True], index=idx)

    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)
    assert list(out) == [True, False]

    # entry_offset_secs=0 reproduces the reviewed hole, proving the assertion above is real
    # and not an artifact of the fixture.
    unshifted = ev.mask_signals_to_entry_session(signals, idx, rth_session, 0, 0)
    assert list(unshifted) == [True, True]


def test_1089_mask_raises_on_length_mismatch(real_pandas, rth_session):
    """Masking is positional, so a length mismatch must raise rather than mis-align."""
    idx = _utc_index(real_pandas, (2026, 6, 8), [(10, 15), (10, 16)])
    with pytest.raises(ValueError):
        ev.mask_signals_to_entry_session(real_pandas.Series([True]), idx, rth_session)


def test_1089_mask_raises_when_frame_has_no_entry_column(real_pandas, rth_session):
    """A frame we cannot gate must RAISE (→ loud WARN + ungated) rather than silently
    returning something that only looks gated."""
    idx = _utc_index(real_pandas, (2026, 6, 8), [(3, 0), (10, 15)])
    signals = real_pandas.DataFrame({"long": [True, True]}, index=idx)
    with pytest.raises(ValueError):
        ev.mask_signals_to_entry_session(signals, idx, rth_session)


def test_1089_mask_raises_on_garbage_session(real_pandas):
    """The helper must RAISE on a malformed session — run_full_backtest owns the fail-safe."""
    idx = _utc_index(real_pandas, (2026, 6, 8), [(10, 15)])
    signals = real_pandas.Series([True], index=idx)

    class _Garbage:
        def can_enter(self, dt):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        ev.mask_signals_to_entry_session(signals, idx, _Garbage())


def test_1089_run_full_backtest_defers_on_mask_failure(real_pandas, monkeypatch, capsys):
    """A mask failure must WARN loudly and DEFER — never silently score the seat against an
    ungated counterfactual the caller did not ask for (cross-vendor review of PR #1141, HIGH)."""
    idx = _utc_index(real_pandas, (2026, 6, 8), [(3, 0), (10, 15)])
    df = real_pandas.DataFrame({"Close": [1.0, 2.0]}, index=idx)
    seen = {}

    monkeypatch.setattr(ev, "_get_instrument_config",
                        lambda *a, **k: {"symbol": "MNQ", "tick_size": 0.25})

    class _Strategy:
        required_timeframes = ["1m"]

        def generate_signals(self, data, params):
            return real_pandas.Series([True, True], index=idx)

    class _BT:
        def __init__(self, cfg):
            pass

        def run(self, data, signals, tp_ticks=0, sl_ticks=0):
            seen["signals"] = list(signals)
            return real_pandas.DataFrame({"EntryTime": list(idx), "Profit": [1.0, 1.0]})

    loader_mod = types.ModuleType("src.data.loader")
    loader_mod.DataLoader = lambda: types.SimpleNamespace(
        get_data=lambda s: df, get_multi_timeframe_data=lambda s, tfs: {"1m": df})
    strat_mod = types.ModuleType("src.strategies")
    strat_mod.get_strategy = lambda sid: _Strategy()
    vec_mod = types.ModuleType("src.backtest.vectorized")
    vec_mod.VectorizedBacktester = _BT
    for name, mod in (("src.data.loader", loader_mod), ("src.strategies", strat_mod),
                      ("src.backtest.vectorized", vec_mod)):
        monkeypatch.setitem(sys.modules, name, mod)

    def _boom(*a, **k):
        raise RuntimeError("mask exploded")

    monkeypatch.setattr(ev, "mask_signals_to_entry_session", _boom)

    out = ev.run_full_backtest("donchian", "MNQ.v.0", {"base_timeframe": "1m"}, 0.0,
                               entry_session=object())

    assert "entry-session mask failed" in out.get("error", "")
    assert "signals" not in seen                    # the backtest never ran
    assert "#1089 entry-session mask failed" in capsys.readouterr().out


# ─────────────────────────────────────────────────────────────────────────────
# #1472 Change A — regime-anomaly DEFER (epic #1469)
# ─────────────────────────────────────────────────────────────────────────────
def _regime_days(start_day: int, n: int, vol: float, eff: float, month: str = "2026-05"):
    """n synthetic regime rows (day, vol, efficiency) — all identical by default."""
    return [(f"{month}-{start_day + i:02d}", vol, eff) for i in range(n)]


def test_percentile_rank_flat_sample_is_midrank_not_extreme():
    # A flat in-sample distribution must read as p50 (midrank), NOT p0/p100 — otherwise
    # every low-variance instrument would false-fire the anomaly gate.
    assert ev._percentile_rank([1.0, 1.0, 1.0, 1.0], 1.0) == 50.0
    assert ev._percentile_rank([1.0, 2.0, 3.0, 4.0], 0.5) == 0.0
    assert ev._percentile_rank([1.0, 2.0, 3.0, 4.0], 9.0) == 100.0
    assert ev._percentile_rank([], 1.0) is None
    assert ev._percentile_rank([1.0], float("nan")) is None


def test_regime_anomaly_quiet_on_a_comparable_window():
    # AC3: a normal window changes nothing. Same vol distribution, same trend mix.
    ins_vol = [0.010, 0.011, 0.012, 0.013, 0.014, 0.015, 0.016, 0.017, 0.018, 0.019]
    oos_vol = [0.012, 0.013, 0.014, 0.015, 0.016]
    ins_eff = [0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 1.00]
    oos_eff = [0.20, 0.40, 0.55, 0.70, 0.90]
    anomalous, why = ev.decide_regime_anomaly(ins_vol, oos_vol, ins_eff, oos_eff)
    assert anomalous is False and why is None


def test_regime_anomaly_fires_on_hostile_vol_window():
    # The #1469 executioner shape: the OOS month's TYPICAL day is more volatile than
    # every discovery-period day → the verdict is a property of the calendar.
    ins_vol = [0.010 + 0.001 * i for i in range(20)]
    oos_vol = [0.20, 0.22, 0.25, 0.21, 0.24]
    ins_eff = [0.5] * 20
    oos_eff = [0.5] * 5
    anomalous, why = ev.decide_regime_anomaly(ins_vol, oos_vol, ins_eff, oos_eff)
    assert anomalous is True
    assert "median daily range" in why


def test_regime_anomaly_fires_on_trend_chop_composition_flip():
    # Vol identical, but the typical OOS day is far more one-way than any baseline day.
    ins_vol = [0.012] * 20
    oos_vol = [0.012] * 10
    ins_eff = [0.1 * i for i in range(1, 21)]
    oos_eff = [8.0] * 10
    anomalous, why = ev.decide_regime_anomaly(ins_vol, oos_vol, ins_eff, oos_eff)
    assert anomalous is True
    assert "directional efficiency" in why


def test_regime_anomaly_trend_axis_is_skew_robust():
    """The first cut counted days-above-the-baseline-median against a 0.5 null and fired on
    35-38 of 60 live winners. Efficiency is right-skewed, so a mild median shift moves most
    of the mass across it — that must NOT read as a regime event."""
    ins_eff = [0.5, 0.8, 1.0, 1.2, 1.3, 1.5, 1.8, 2.2, 3.0, 4.5, 6.0, 9.0]
    oos_eff = [0.55, 0.7, 0.9, 1.0, 1.1, 1.25]   # every day below the baseline median
    assert sum(1 for e in oos_eff if e >= ev._median(ins_eff)) == 0   # the old statistic: 0%
    anomalous, why = ev.decide_regime_anomaly([0.012] * 12, [0.012] * 6, ins_eff, oos_eff)
    assert anomalous is False, why


def test_regime_anomaly_empty_input_is_failsafe_anomalous():
    # Never certify a window as normal on evidence we do not have.
    assert ev.decide_regime_anomaly([], [1.0], [1.0], [1.0])[0] is True
    assert ev.decide_regime_anomaly([1.0], [], [1.0], [1.0])[0] is True


def test_split_regime_days_mirrors_the_trade_split_boundary_rule():
    # Date-granular rule: the ENTIRE discovery-end calendar day is in-sample.
    rows = [("2026-04-30", 1.0, 0.1), ("2026-05-01", 2.0, 0.2), ("2026-05-02", 3.0, 0.3)]
    ins_v, oos_v, ins_e, oos_e = ev.split_regime_days(rows, "2026-05-01", baseline_days=0)
    assert ins_v == [1.0, 2.0] and oos_v == [3.0]
    assert ins_e == [0.1, 0.2] and oos_e == [0.3]


def test_split_regime_days_trims_baseline_to_recency_matched_window():
    """The in-sample side must be the days IMMEDIATELY preceding the boundary.

    Measured live (ralph-discovery 2026-08-06), both features drift monotonically over a
    multi-year frame — MGC median efficiency ran 6.24 → 2.27 → 0.97 across three half-years.
    An all-history baseline therefore reads secular drift as a permanent regime shift.
    """
    old = [(f"2026-01-{d:02d}", 9.0, 9.0) for d in range(1, 29)]     # ancient, extreme
    recent = [(f"2026-05-{d:02d}", 1.0, 1.0) for d in range(1, 21)]  # the real baseline
    oos = [(f"2026-06-{d:02d}", 1.0, 1.0) for d in range(1, 11)]
    ins_v, oos_v, _, _ = ev.split_regime_days(old + recent + oos, "2026-05-31", baseline_days=20)
    assert len(ins_v) == 20 and set(ins_v) == {1.0}, ins_v   # the 9.0 era is out of frame
    assert len(oos_v) == 10

    # A longer OOS window extends the baseline rather than being judged against a shorter one.
    long_oos = [(f"2026-06-{d:02d}", 1.0, 1.0) for d in range(1, 26)]
    ins_v2, oos_v2, _, _ = ev.split_regime_days(old + recent + long_oos, "2026-05-31",
                                                baseline_days=20)
    assert len(oos_v2) == 25
    assert len(ins_v2) == 25, ins_v2   # max(baseline_days, len(oos))


def test_all_history_baseline_would_have_false_fired():
    """Differential against the pre-fix comparison window, on the live drift shape.

    This is the regression the live run caught: with an all-history baseline the drifted
    OOS window is an 'anomaly'; with the recency-matched baseline it is normal. Nothing in
    the unit suite would have seen it — only the differential does.
    """
    # The old era DOMINATES an all-history baseline (years of bars vs weeks) — that
    # asymmetry is the whole mechanism, so the fixture reproduces it.
    old = [(f"2025-{(d // 28) + 1:02d}-{(d % 28) + 1:02d}", 0.003, 6.2) for d in range(200)]
    recent = [(f"2026-05-{d:02d}", 0.021, 1.0) for d in range(1, 21)]
    oos = [(f"2026-06-{d:02d}", 0.021, 1.0) for d in range(1, 11)]
    rows = old + recent + oos

    all_hist = ev.split_regime_days(rows, "2026-05-31", baseline_days=0)
    assert ev.decide_regime_anomaly(*all_hist)[0] is True     # pre-fix: false fire

    matched = ev.split_regime_days(rows, "2026-05-31", baseline_days=20)
    assert ev.decide_regime_anomaly(*matched)[0] is False     # post-fix: correctly quiet


def test_evaluate_regime_anomaly_missing_features_is_error_defer():
    defer, reason, is_error = ev.evaluate_regime_anomaly(None, "2026-05-01")
    assert defer is True and is_error is True
    assert ev.REGIME_ANOMALY_REASON in reason


def test_evaluate_regime_anomaly_thin_window_defers_without_inflating_error_rate():
    # A window too short to compare is BENIGN and self-healing (it grows nightly) —
    # it must not count toward the systemic-break error-defer rate or a fleet of
    # short-window winners would page every night for a non-break.
    rows = _regime_days(1, 20, 0.012, 0.5) + _regime_days(21, 2, 0.012, 0.5)
    defer, reason, is_error = ev.evaluate_regime_anomaly(rows, "2026-05-20")
    assert defer is True and is_error is False
    assert "insufficient regime history" in reason


def test_evaluate_regime_anomaly_quiet_on_comparable_windows():
    rows = [(f"2026-05-{d:02d}", 0.010 + 0.0005 * (d % 7), 0.3 + 0.05 * (d % 5))
            for d in range(1, 29)]
    defer, reason, is_error = ev.evaluate_regime_anomaly(rows, "2026-05-18")
    assert defer is False and reason is None and is_error is False


def test_regime_anomaly_holds_a_would_be_rejection(real_pandas, monkeypatch):
    """AC1 e2e: a hostile OOS window turns a terminal REJECT into a distinct DEFER."""
    pd = real_pandas
    # 30 OOS trades, all losers → decide_edge_verdict would reject on CI<=0.
    entry = list(pd.to_datetime([f"2026-06-{(i % 28) + 1:02d} 10:00" for i in range(30)]))
    entry += list(pd.to_datetime([f"2026-05-{(i % 20) + 1:02d} 10:00" for i in range(30)]))
    df = pd.DataFrame({"EntryTime": entry, "Profit": [-5.0] * 30 + [8.0] * 30})
    hostile = (_regime_days(1, 20, 0.012, 0.5, month="2026-05")
               + _regime_days(1, 20, 0.30, 0.5, month="2026-06"))
    monkeypatch.setattr(ev, "run_full_backtest",
                        lambda *a, **k: {"trades_df": df, "daily_regime": hostile})
    db = _FakeDB()
    w = {"id": "wreg", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-31"}
    r = ev.validate_winner(db, w, _Args(dry_run=False), 0.10)

    assert r["edge_status"] == "discovered"           # held, not rejected
    assert ev.REGIME_ANOMALY_REASON in r["reason"]    # distinct, greppable reason
    assert r["is_error_defer"] is False               # a regime hold is not a systemic break
    assert r["oos_trade_count"] == 30                 # metrics still persisted for telemetry
    _, params = db.calls[0]
    assert params["s"] == "discovered" and params["va"] is None   # visible in the DB, non-terminal


def test_normal_regime_leaves_the_rejection_terminal(real_pandas, monkeypatch):
    """AC3: identical verdict path when the OOS window is NOT anomalous."""
    pd = real_pandas
    entry = list(pd.to_datetime([f"2026-06-{(i % 28) + 1:02d} 10:00" for i in range(30)]))
    entry += list(pd.to_datetime([f"2026-05-{(i % 20) + 1:02d} 10:00" for i in range(30)]))
    df = pd.DataFrame({"EntryTime": entry, "Profit": [-5.0] * 30 + [8.0] * 30})
    calm = [(f"2026-05-{d:02d}", 0.010 + 0.0004 * (d % 6), 0.3 + 0.04 * (d % 5))
            for d in range(1, 29)]
    calm += [(f"2026-06-{d:02d}", 0.011 + 0.0004 * (d % 6), 0.32 + 0.04 * (d % 5))
             for d in range(1, 29)]
    monkeypatch.setattr(ev, "run_full_backtest",
                        lambda *a, **k: {"trades_df": df, "daily_regime": calm})
    db = _FakeDB()
    w = {"id": "wnorm", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-31"}
    r = ev.validate_winner(db, w, _Args(dry_run=False), 0.10)
    assert r["edge_status"] == "edge_rejected"
    assert ev.REGIME_ANOMALY_REASON not in r["reason"]


def test_regime_check_never_relabels_a_sub_n_defer(real_pandas, monkeypatch):
    """Ordering: decide_edge_verdict's own DEFER reasons survive (no info destroyed)."""
    pd = real_pandas
    df = pd.DataFrame({
        "EntryTime": pd.to_datetime(["2026-06-02 10:00", "2026-06-03 10:00"]),
        "Profit": [1.0, 2.0],
    })
    hostile = (_regime_days(1, 20, 0.012, 0.5, month="2026-05")
               + _regime_days(1, 20, 0.30, 0.5, month="2026-06"))
    monkeypatch.setattr(ev, "run_full_backtest",
                        lambda *a, **k: {"trades_df": df, "daily_regime": hostile})
    r = ev.compute_winner_verdict(
        {"id": "wsub", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-31"},
        _Args(), 0.10)
    assert r["edge_status"] == "discovered"
    assert "OOS trades < min" in r["reason"]
    assert ev.REGIME_ANOMALY_REASON not in r["reason"]


def test_compute_winner_verdict_requests_regime_features(monkeypatch):
    """The verdict path must ASK for the features; the default stays off for siblings."""
    captured = {}

    def _capture(stype, instrument, params, eta, conservative_tp_fill=False, **kw):
        captured.update(kw)
        return {"error": "stop here"}

    monkeypatch.setattr(ev, "run_full_backtest", _capture)
    ev.compute_winner_verdict(
        {"id": "wrf", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-05-01"}, _Args(), 0.10)
    assert captured.get("with_regime_features") is True


def test_daily_regime_rows_shape_and_failsafe(real_pandas):
    pd = real_pandas
    idx = pd.date_range("2026-05-01 09:00", periods=120, freq="1min")
    df = pd.DataFrame({
        "Open": [100.0 + i * 0.1 for i in range(120)],
        "High": [100.5 + i * 0.1 for i in range(120)],
        "Low": [99.5 + i * 0.1 for i in range(120)],
        "Close": [100.0 + i * 0.1 for i in range(120)],
        "Volume": [1] * 120,
    }, index=idx)
    rows = ev._daily_regime_rows(df)
    assert rows and len(rows) == 1
    day, vol, eff = rows[0]
    assert day == "2026-05-01"
    assert vol > 0
    # A pure one-way trend day has raw ER == 1, so the normalized value is √n_bars.
    assert eff == pytest.approx(math.sqrt(120), rel=1e-6)
    # Fail-safe: anything unusable yields None (→ the caller's fail-safe DEFER), never a
    # fabricated feature that could certify a window as normal.
    assert ev._daily_regime_rows(None) is None
    assert ev._daily_regime_rows(pd.DataFrame()) is None
    assert ev._daily_regime_rows(pd.DataFrame({"Close": [1.0]})) is None


def _walk_day(pd, day: str, n: int, seed: int):
    """A synthetic mean-reverting/chop day of n 1m bars (deterministic)."""
    rng = random.Random(seed)
    idx = pd.date_range(f"{day} 09:00", periods=n, freq="1min")
    close, series = 100.0, []
    for _ in range(n):
        close += rng.choice((-0.25, 0.25))
        series.append(close)
    return pd.DataFrame({
        "Open": series, "High": [c + 0.25 for c in series],
        "Low": [c - 0.25 for c in series], "Close": series, "Volume": [1] * n,
    }, index=idx)


def test_daily_regime_efficiency_is_invariant_to_bar_count(real_pandas):
    """The #1472 regression this fix exists for.

    Raw |net|/Σ|move| falls as ~1/√n, so a history whose bar density drifts reads as a
    regime shift. Measured live on 60 winners (ralph-discovery, 2026-08-06) the raw ratio
    fired the trend axis on 37 of them, all in the same direction — a 62% false-fire rate.
    The √n normalization makes a chop day score the SAME whether it has 120 or 1080 bars.
    """
    pd = real_pandas
    short_day = ev._daily_regime_rows(_walk_day(pd, "2026-05-01", 120, seed=7))
    long_day = ev._daily_regime_rows(_walk_day(pd, "2026-05-02", 1080, seed=7))
    assert short_day and long_day
    eff_short, eff_long = short_day[0][2], long_day[0][2]
    # Same random-walk process, 9x the bars: normalized efficiency stays the same order
    # (random-walk expectation ≈ 1.25). The RAW ratio would differ by ~3x (√9).
    assert 0.2 < eff_short < 4.0, eff_short
    assert 0.2 < eff_long < 4.0, eff_long
    assert abs(eff_short - eff_long) < 1.5, (eff_short, eff_long)


def test_daily_regime_rows_drops_stub_days(real_pandas):
    """A holiday/half-session day is noise at tiny n — it must not inject a composition shift."""
    pd = real_pandas
    full = _walk_day(pd, "2026-05-01", 400, seed=3)
    stub = _walk_day(pd, "2026-05-02", ev.REGIME_MIN_BARS_PER_DAY - 1, seed=4)
    rows = ev._daily_regime_rows(pd.concat([full, stub]))
    assert [r[0] for r in rows] == ["2026-05-01"]


# ─────────────────────────────────────────────────────────────────────────────
# #1472 Change B — cohort mass-rejection tripwire (epic #1469)
# ─────────────────────────────────────────────────────────────────────────────
def test_tripwire_fires_on_the_1469_july_run_shape():
    """AC2: backtested against the epic's live July cohort shape (16 validated / 6400 rejected)."""
    fires, frac = ev.decide_mass_rejection(16, 6400)
    assert fires is True
    assert round(frac * 100, 1) == 99.8


def test_tripwire_fires_on_every_1469_collapsed_cohort():
    # The three cohorts the epic flagged as the collapse; and the three that preceded it.
    for validated, rejected in [(57, 3380), (16, 6400), (17, 1061)]:
        assert ev.decide_mass_rejection(validated, rejected)[0] is True, (validated, rejected)
    for validated, rejected in [(246, 644), (3363, 3381), (1068, 576)]:
        assert ev.decide_mass_rejection(validated, rejected)[0] is False, (validated, rejected)


def test_tripwire_ignores_small_runs_and_boundary():
    assert ev.decide_mass_rejection(0, 99)[0] is False        # below the decided floor
    assert ev.decide_mass_rejection(0, 100)[0] is True        # at the floor, 100% rejects
    assert ev.decide_mass_rejection(20, 80)[0] is False       # exactly 80% — NOT >80%
    assert ev.decide_mass_rejection(19, 81)[0] is True
    assert ev.decide_mass_rejection(0, 0) == (False, 0.0)     # empty run never divides by zero


def test_tripwire_denominator_excludes_defers():
    # 90 rejections out of 100 DECIDED fires even when 900 winners deferred — defers are
    # the non-terminal population and would dilute the exact signal being watched.
    assert ev.decide_mass_rejection(10, 90)[0] is True


def test_cohort_breakdown_keys_on_created_at_month():
    winners = [
        {"id": "a", "created_at": "2026-07-02 10:00:00"},
        {"id": "b", "created_at": "2026-07-09 10:00:00"},
        {"id": "c", "created_at": "2026-06-11 10:00:00"},
        {"id": "d", "created_at": None},
    ]
    computed = [
        {"edge_status": "edge_rejected"},
        {"edge_status": "edge_validated"},
        {"edge_status": "edge_rejected"},
        {"edge_status": "discovered"},
    ]
    out = ev.cohort_verdict_breakdown(winners, computed)
    assert out["2026-07"] == {"validated": 1, "rejected": 1, "deferred": 0}
    assert out["2026-06"] == {"validated": 0, "rejected": 1, "deferred": 0}
    assert out["unknown"] == {"validated": 0, "rejected": 0, "deferred": 1}


def test_tripwire_block_is_marker_prefixed_on_every_line(capsys):
    """The wrapper captures the block with ONE grep — so every line must carry the marker."""
    winners = [{"id": str(i), "created_at": "2026-07-02 10:00:00"} for i in range(150)]
    computed = ([{"edge_status": "edge_rejected"}] * 145) + ([{"edge_status": "edge_validated"}] * 5)
    fired = ev._print_mass_rejection_tripwire(winners, computed, 5, 145)
    assert fired is True
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines, "tripwire printed nothing"
    assert all(ev.MASS_REJECTION_MARKER in ln for ln in lines), lines
    assert any("cohort 2026-07" in ln for ln in lines)
    # Must NOT collide with the systemic-break grep the wrapper already runs.
    assert not any("🚨 WARNING" in ln for ln in lines)


def test_tripwire_silent_on_a_healthy_run(capsys):
    winners = [{"id": str(i), "created_at": "2026-05-02 10:00:00"} for i in range(150)]
    computed = ([{"edge_status": "edge_validated"}] * 100) + ([{"edge_status": "edge_rejected"}] * 50)
    assert ev._print_mass_rejection_tripwire(winners, computed, 100, 50) is False
    assert capsys.readouterr().out == ""


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
