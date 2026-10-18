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
from datetime import date, timezone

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


def test_split_full_reports_kept_oos_date_bounds_and_empty_bounds(real_pandas):
    pd = real_pandas
    df = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-04-30 10:00", "2026-05-02 09:00", "2026-05-10 16:00"]),
        "Profit": [1.0, 2.0, 3.0],
    })
    full = ev._split_oos_insample_full(df, "2026-05-01 00:00:00")
    assert full == ([2.0, 3.0], ["2026-05-02", "2026-05-10"], [1.0], False,
                    date(2026, 5, 2), date(2026, 5, 10))

    no_oos = _make_trades(real_pandas, {
        "EntryTime": pd.to_datetime(["2026-04-30 10:00", "2026-05-01 23:59"]),
        "Profit": [1.0, 2.0],
    })
    assert ev._split_oos_insample_full(no_oos, "2026-05-01 00:00:00")[4:] == (None, None)


def test_split_three_value_facade_matches_full_prefix(real_pandas):
    df = _make_trades(real_pandas, {
        "EntryTime": real_pandas.to_datetime(["2026-04-30 10:00", "2026-05-02 09:00"]),
        "Profit": [1.0, 2.0],
    })
    full = ev._split_oos_insample_full(df, "2026-05-01 00:00:00")
    facade = ev.split_oos_insample(df, "2026-05-01 00:00:00")
    assert len(facade) == 3
    # The day keys sit at index 1 of the full tuple (#1471), so the 3-tuple facade is the
    # full tuple with the day keys and the #1470 window bounds dropped — not a raw prefix.
    assert facade == (full[0], full[2], full[3])

    with_days = ev.split_oos_insample_with_days(df, "2026-05-01 00:00:00")
    assert len(with_days) == 4
    assert with_days == full[:4]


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


_PERSIST_PROVENANCE = {
    "gate_version": ev.EDGE_GATE_VERSION,
    "fill_model": "pessimistic+conservative_tp",
    "oos_start": date(2026, 5, 2),
    "oos_end": date(2026, 5, 10),
}


def test_fill_model_tags_and_measured_gate_version_are_literal_contracts():
    assert ev.edge_fill_model_tag(True) == (
        "legacy-single-charge/v1+legacy-fill/v1+"
        "stop-at_stop+tp-trade_through+tod-off:eta=pessimistic;"
        "stop_gap=at_stop;tp=trade_through;tod=off;intrabar=stop_first"
    )
    assert ev.edge_fill_model_tag(False) == (
        "legacy-single-charge/v1+legacy-fill/v1+"
        "stop-at_stop+tp-touch+tod-off:eta=pessimistic;"
        "stop_gap=at_stop;tp=touch;tod=off;intrabar=stop_first"
    )
    assert ev.edge_fill_model_tag(
        True, tod_slippage=True, stop_gap_through=True
    ) == (
        "legacy-single-charge/v1+legacy-fill/v1+"
        "stop-observed_open+tp-trade_through+tod-on:eta=pessimistic;"
        "stop_gap=observed_open;tp=trade_through;tod=on;intrabar=stop_first"
    )
    assert not ev.EDGE_GATE_VERSION.endswith("?")
    assert not ev.EDGE_GATE_VERSION_APPEAL.endswith("?")


def test_appeal_gate_version_tracks_the_normal_one(monkeypatch):
    """A HALF-bump is worse than no bump — pin the two constants to one generation (#1471).

    EDGE_GATE_VERSION must be bumped whenever the verdict semantics move. If only the normal
    constant moved, appeal verdicts would keep stamping the OLD generation while being decided
    by the NEW gate — provenance split across two versions, which reads as a real cohort
    difference instead of a missed bump. Deriving the appeal tag from the normal one makes
    that unrepresentable; this test is what keeps it derived.
    """
    assert ev.EDGE_GATE_VERSION_APPEAL == f"{ev.EDGE_GATE_VERSION}-appeal"
    assert ev.EDGE_GATE_VERSION_APPEAL != ev.EDGE_GATE_VERSION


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
    assert len(db.calls) == 2
    assert "INSERT INTO edge_verdict_receipts" in db.calls[0][0]
    _, params = db.calls[-1]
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
    _, params = db.calls[-1]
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


def test_compute_winner_verdict_stamps_provenance_on_every_exit(monkeypatch):
    winner = {"id": "wp", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
              "parameters": {}, "discovery_data_end": "2026-05-01"}

    def assert_provenance(result, fill_model):
        assert result["edge_gate_version"] == ev.EDGE_GATE_VERSION
        assert result["edge_fill_model"] == fill_model

    conservative = ev.edge_fill_model_tag(True)
    optimistic = ev.edge_fill_model_tag(False)
    # NULL discovery_data_end returns before a backtest, but is still a known scoring attempt.
    assert_provenance(ev.compute_winner_verdict(
        {**winner, "discovery_data_end": None}, _Args(), 0.10),
        conservative)

    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"error": "backtest boom"})
    assert_provenance(ev.compute_winner_verdict(
        winner, _Args(tp_optimistic_fill=True), 0.10),
        optimistic)

    monkeypatch.setattr(ev, "run_full_backtest", _bt_normal_regime)
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("split boom")))
    assert_provenance(ev.compute_winner_verdict(winner, _Args(), 0.10),
                      conservative)

    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda *a, **k: ([], [], [], True, None, None))
    assert_provenance(ev.compute_winner_verdict(winner, _Args(), 0.10),
                      conservative)

    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda *a, **k: ([1.0, 1.0], ["2026-05-02", "2026-05-03"], [1.0, 1.0], False,
                                          date(2026, 5, 2), date(2026, 5, 3)))
    monkeypatch.setattr(ev, "compute_expectancy_ci",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("CI boom")))
    assert_provenance(ev.compute_winner_verdict(winner, _Args(), 0.10),
                      conservative)

    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (1.0, 0.5, 2))
    assert_provenance(ev.compute_winner_verdict(winner, _Args(min_oos_trades=2), 0.10),
                      conservative)


def test_compute_error_defer_stamps_gate_and_fill_provenance():
    winner = {"id": "we", "strategy_type_id": "orb", "instrument_id": "ES.v.0"}
    result = ev._compute_error_defer(winner, RuntimeError("worker boom"),
                                     _Args(tp_optimistic_fill=True))
    assert result["edge_gate_version"] == ev.EDGE_GATE_VERSION
    assert result["edge_fill_model"] == ev.edge_fill_model_tag(False)
    assert result["edge_oos_start"] is None and result["edge_oos_end"] is None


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
        assert cfg["fee_basis"] == "per_side"
        assert cfg["fill_model"] == "baseline"


def test_persist_raises_on_multi_row_update():
    db = _FakeDB(rowcount=7)
    with pytest.raises(RuntimeError):
        ev._persist(db, "w3", "edge_validated", 5.0, 2.0, 50,
                    **_PERSIST_PROVENANCE, dry_run=False)


def test_persist_raises_on_zero_row_update():
    # Forge H4: a 0-row UPDATE (winner vanished) means the verdict was NOT written → raise.
    db = _FakeDB(rowcount=0)
    with pytest.raises(RuntimeError):
        ev._persist(db, "w3b", "edge_validated", 5.0, 2.0, 50,
                    **_PERSIST_PROVENANCE, dry_run=False)


def test_persist_warns_on_unknown_rowcount(capsys):
    # hunter F4: a driver returning None rowcount can't be verified → warn, do not silently trust.
    db = _FakeDB(rowcount=None)
    ev._persist(db, "w3c", "edge_rejected", -1.0, -2.0, 50,
                **_PERSIST_PROVENANCE, dry_run=False)
    out = capsys.readouterr().out
    assert "unknown rowcount" in out
    assert len(db.calls) == 1


def test_persist_writes_provenance_on_rejection():
    db = _FakeDB()
    ev._persist(db, "rejected", "edge_rejected", -1.0, -2.0, 50,
                **_PERSIST_PROVENANCE, dry_run=False)
    stmt, params = db.calls[0]
    assert "edge_scored_at" in stmt
    assert "edge_validated_at" in stmt
    assert params["s"] == "edge_rejected"
    assert params["sa"] is not None
    assert params["va"] is None
    assert params["gv"] == _PERSIST_PROVENANCE["gate_version"]
    assert params["fm"] == _PERSIST_PROVENANCE["fill_model"]
    assert params["os"] == _PERSIST_PROVENANCE["oos_start"]
    assert params["oe"] == _PERSIST_PROVENANCE["oos_end"]


def test_persist_sets_scored_at_on_defer():
    db = _FakeDB()
    ev._persist(db, "deferred", "discovered", None, None, 0,
                **_PERSIST_PROVENANCE, dry_run=False)
    _, params = db.calls[0]
    assert params["s"] == "discovered"
    assert params["sa"] is not None
    assert params["va"] is None


def test_persist_sets_validated_at_only_on_pass():
    db = _FakeDB()
    ev._persist(db, "w4", "edge_validated", 5.0, 2.0, 50,
                **_PERSIST_PROVENANCE, dry_run=False)
    _, params = db.calls[0]
    assert params["s"] == "edge_validated"
    assert params["va"] is not None
    assert params["sa"].tzinfo is timezone.utc
    assert params["va"].tzinfo is None
    assert params["va"] == params["sa"].replace(tzinfo=None)
    db2 = _FakeDB()
    ev._persist(db2, "w5", "edge_rejected", -1.0, -2.0, 50,
                **_PERSIST_PROVENANCE, dry_run=False)
    _, params2 = db2.calls[0]
    assert params2["va"] is None


def test_persist_requires_all_provenance_keywords():
    with pytest.raises(TypeError):
        ev._persist(_FakeDB(), "missing", "edge_rejected", -1.0, -2.0, 50, dry_run=False)


def test_persist_result_forwards_all_provenance_fields(monkeypatch):
    captured = {}

    def capture(db, wid, status, oos_exp, oos_ci_low, oos_n, *, gate_version,
                fill_model, oos_start, oos_end, dry_run,
                appeal_consumed=False, appeal_ci_confidence=None,
                rescore_batch=None, **kw):
        captured.update(db=db, wid=wid, status=status, oos_exp=oos_exp,
                        oos_ci_low=oos_ci_low, oos_n=oos_n, gate_version=gate_version,
                        fill_model=fill_model, oos_start=oos_start, oos_end=oos_end,
                        dry_run=dry_run, appeal_consumed=appeal_consumed,
                        appeal_ci_confidence=appeal_ci_confidence,
                        rescore_batch=rescore_batch, **kw)

    monkeypatch.setattr(ev, "_persist", capture)
    result = {
        "winner_id": "mapped", "edge_status": "edge_rejected", "oos_expectancy": -1.0,
        "oos_ci_low": -2.0, "oos_trade_count": 50,
        "edge_gate_version": "edge_validate/test", "edge_fill_model": "test-fill",
        "edge_oos_start": date(2026, 5, 2), "edge_oos_end": date(2026, 5, 10),
    }
    db = _FakeDB()
    ev._persist_result(db, result, dry_run=True)
    assert captured == {
        "db": db, "wid": "mapped", "status": "edge_rejected", "oos_exp": -1.0,
        "oos_ci_low": -2.0, "oos_n": 50, "gate_version": "edge_validate/test",
        "fill_model": "test-fill", "oos_start": date(2026, 5, 2),
        "oos_end": date(2026, 5, 10), "dry_run": True,
        "appeal_consumed": False, "appeal_ci_confidence": None,
        "rescore_batch": None,
    }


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


# ── #2189: the mask probes the absolute timeline, like the live executor ──────────────────


@pytest.fixture
def live_gate(real_pandas):
    """The executor's per-signal session gate — the live/post_market_audit source of truth."""
    _restore_real("src")
    executor = importlib.import_module("src.live.executor")
    session_mod = importlib.import_module("src.live.session")
    return executor._signal_entry_in_session, session_mod


def _minute_range(real_pandas, start_utc, end_utc):
    """Naive-UTC 1m DatetimeIndex [start, end) — the backtest frame's convention."""
    return real_pandas.date_range(start_utc, end_utc, freq="1min", inclusive="left")


def _assert_mask_matches_executor(real_pandas, gate, session, idx):
    signals = real_pandas.Series([True] * len(idx), index=idx)
    out = ev.mask_signals_to_entry_session(signals, idx, session)
    expected = [gate(ts, session, scan_offset_minutes=0) for ts in idx]
    mismatches = [str(ts) for ts, got, want in zip(idx, out, expected) if bool(got) != want]
    assert mismatches == [], f"mask != executor at {mismatches[:5]} (+{len(mismatches)})"
    return out


def test_2189_fall_back_mask_matches_executor(real_pandas, live_gate):
    """2026-11-01: 06:00 UTC is 01:00 EST (clocks fall back from 02:00 EDT). A 05:59 UTC
    signal's entry bar is that 01:00 EST instant — inside a Sunday 20:00-02:00 ET session.
    The pre-#2189 mask added +60s to 01:59 *wall clock* (= 02:00) and dropped it."""
    gate, session_mod = live_gate
    from datetime import time as _t
    session = session_mod.SessionConfig(
        start_time=_t(20, 0), end_time=_t(2, 0), trading_days=["Sun"])
    idx = _minute_range(real_pandas, "2026-11-01 04:00", "2026-11-01 08:00")

    out = _assert_mask_matches_executor(real_pandas, gate, session, idx)

    by_ts = dict(zip(idx, out))
    assert by_ts[real_pandas.Timestamp("2026-11-01 05:59")]        # the repro bar
    assert by_ts[real_pandas.Timestamp("2026-11-01 05:30")]        # 01:31 EDT
    assert by_ts[real_pandas.Timestamp("2026-11-01 06:30")]        # 01:31 EST
    assert by_ts[real_pandas.Timestamp("2026-11-01 06:58")]        # 01:59 EST entry
    assert not by_ts[real_pandas.Timestamp("2026-11-01 06:59")]    # 02:00 EST = session end


def test_2189_spring_forward_mask_matches_executor(real_pandas, live_gate):
    """2027-03-14: 07:00 UTC is 03:00 EDT (02:00 EST never happens). A Sunday session ending
    02:30 ET is over at that instant; the old wall-clock probe saw a non-existent 02:00 and
    kept the 06:59 UTC signal."""
    gate, session_mod = live_gate
    from datetime import time as _t
    session = session_mod.SessionConfig(
        start_time=_t(20, 0), end_time=_t(2, 30), trading_days=["Sun"])
    idx = _minute_range(real_pandas, "2027-03-14 04:00", "2027-03-14 09:00")

    out = _assert_mask_matches_executor(real_pandas, gate, session, idx)

    by_ts = dict(zip(idx, out))
    assert by_ts[real_pandas.Timestamp("2027-03-14 06:58")]        # 01:59 EST entry
    assert not by_ts[real_pandas.Timestamp("2027-03-14 06:59")]    # 03:00 EDT entry


def test_2189_dst_grace_probe_uses_absolute_time(real_pandas, live_gate):
    """The grace probe is bar + offset + grace on the absolute timeline too."""
    _gate, session_mod = live_gate
    from datetime import time as _t
    session = session_mod.SessionConfig(
        start_time=_t(1, 30), end_time=_t(9, 0), trading_days=["Sun"])
    idx = _minute_range(real_pandas, "2026-11-01 04:30", "2026-11-01 07:30")
    signals = real_pandas.Series([True] * len(idx), index=idx)

    out = ev.mask_signals_to_entry_session(signals, idx, session, 600)

    step = real_pandas.Timedelta(seconds=60)
    grace = real_pandas.Timedelta(seconds=600)
    expected = []
    for ts in idx:
        probe = ts.tz_localize("UTC") + step
        expected.append(bool(session.can_enter(probe.to_pydatetime()))
                        or bool(session.can_enter((probe + grace).to_pydatetime())))
    assert list(out) == expected


def test_2189_normal_days_mask_matches_executor(real_pandas, live_gate):
    """Regression: a plain (non-DST) week of 1m bars is unchanged — RTH and an overnight
    Globex-style session agree with the executor bar for bar."""
    gate, session_mod = live_gate
    idx = _minute_range(real_pandas, "2026-06-07 00:00", "2026-06-14 00:00")
    _assert_mask_matches_executor(real_pandas, gate, session_mod.RTH, idx)
    _assert_mask_matches_executor(real_pandas, gate, session_mod.GLOBEX_24, idx)


def test_2189_grain_holiday_is_not_cached_onto_normal_days(real_pandas, live_gate, monkeypatch):
    """Grain seats read the product calendar inside can_enter, but the mask keeps the pre-#2189
    contract that holidays are NOT modelled: each key is evaluated in the representative June
    week, so a key first seen on a holiday can never be cached onto the ordinary days after it.
    The window STARTS on a (fake) full closure, 2026-11-26, followed by an early close."""
    _gate, session_mod = live_gate
    import datetime as _d
    from zoneinfo import ZoneInfo
    cal = importlib.import_module("src.utils.trading_calendar")
    holiday, early = _d.date(2026, 11, 26), _d.date(2026, 11, 27)
    monkeypatch.setattr(cal, "is_trading_day", lambda d: d.weekday() < 5 and d != holiday)

    def _early_close(d, instrument_root=None, *, fail_closed=False):
        if d == early:
            return _d.datetime(2026, 11, 27, 13, 5, tzinfo=ZoneInfo("America/New_York"))
        return None

    monkeypatch.setattr(cal, "get_early_close", _early_close)
    session = session_mod.SessionConfig(
        start_time=_d.time(20, 0), end_time=_d.time(14, 20),
        trading_days=["Sun", "Mon", "Tue", "Wed", "Thu", "Fri"], instrument="ZC.v.0")
    idx = _minute_range(real_pandas, "2026-11-26 05:00", "2026-12-05 00:00")
    signals = real_pandas.Series([True] * len(idx), index=idx)

    by_ts = dict(zip(idx, ev.mask_signals_to_entry_session(signals, idx, session)))

    # 10:00 ET entry bar (Thursday): the live gate refuses the holiday itself …
    assert not session.can_enter(
        real_pandas.Timestamp("2026-11-26 15:00", tz="UTC").to_pydatetime())
    # … but the mask does not model holidays, and the next Thursday is open either way.
    assert by_ts[real_pandas.Timestamp("2026-11-26 14:59")]
    assert by_ts[real_pandas.Timestamp("2026-12-03 14:59")]
    # 13:30 ET entry bar (Friday): past the 11-27 early close live, open the next Friday.
    assert by_ts[real_pandas.Timestamp("2026-12-04 18:29")]
    # Product hours still apply: 09:00 ET is the 08:45-09:30 grain break every weekday.
    assert not by_ts[real_pandas.Timestamp("2026-12-03 13:59")]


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
    _, params = db.calls[-1]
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


# ═════════════════════════════════════════════════════════════════════════════
# #1473 — one-shot 90d appeal, edge_rejected_final, overturn-rate kill-switch
# ═════════════════════════════════════════════════════════════════════════════
import datetime as _dt


class _AppealArgs(_Args):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.appeal_ci_confidence = kw.get("appeal_ci_confidence", ev.DEFAULT_APPEAL_CI_CONFIDENCE)
        self.appeal_window_days = kw.get("appeal_window_days", ev.APPEAL_WINDOW_DAYS)
        self.appeal_batch_size = kw.get("appeal_batch_size", ev.DEFAULT_APPEAL_BATCH_SIZE)
        self.no_appeals = kw.get("no_appeals", False)


_NOW = _dt.datetime(2026, 8, 6, 12, 0, 0)


def _rejected(**kw):
    w = {"id": kw.get("id", "wr"), "strategy_type_id": "orb", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-01-01",
         "edge_status": "edge_rejected", "edge_appeal_count": 0,
         "oos_trade_count": 20, "edge_first_oos_n": None,
         "created_at": _NOW - _dt.timedelta(days=200)}
    w.update(kw)
    return w


# ── the calendar leg ─────────────────────────────────────────────────────────
def test_appeal_due_at_the_90d_boundary_not_before():
    assert ev.appeal_is_due(_NOW - _dt.timedelta(days=90), _NOW) is True
    assert ev.appeal_is_due(_NOW - _dt.timedelta(days=89), _NOW) is False


def test_appeal_not_due_on_unknown_discovery_date_failsafe():
    # An appeal is a one-shot resource; spending it on an unestablished schedule
    # is strictly worse than waiting.
    assert ev.appeal_is_due(None, _NOW) is False
    assert ev.appeal_is_due("not-a-date", _NOW) is False


def test_appeal_due_tolerates_tz_aware_created_at():
    aware = (_NOW - _dt.timedelta(days=120)).replace(tzinfo=_dt.timezone.utc)
    assert ev.appeal_is_due(aware, _NOW) is True


# ── the OOS leg + the state machine ──────────────────────────────────────────
def test_appeal_pass_overturns_and_consumes():
    status, reason, consumed = ev.decide_appeal_outcome("edge_validated", "ci ok", 40, 20)
    assert (status, consumed) == ("edge_validated", True)
    assert "appeal PASSED" in reason


def test_appeal_fail_is_terminal_and_consumes():
    status, reason, consumed = ev.decide_appeal_outcome("edge_rejected", "ci<=0", 40, 20)
    assert (status, consumed) == (ev.EDGE_REJECTED_FINAL, True)
    assert "no third look" in reason


def test_appeal_below_2x_first_n_is_not_ripe_and_preserves_the_look():
    status, reason, consumed = ev.decide_appeal_outcome("edge_validated", "ci ok", 39, 20)
    assert (status, consumed) == ("edge_rejected", False)   # NOT overturned early
    assert "not ripe" in reason and "appeal preserved" in reason


def test_appeal_ripeness_is_exactly_2x_inclusive():
    assert ev.decide_appeal_outcome("edge_validated", "r", 40, 20)[2] is True
    assert ev.decide_appeal_outcome("edge_validated", "r", 39, 20)[2] is False


def test_appeal_defer_never_consumes_and_never_launders_to_discovered():
    # A DEFER is not a decision. It must not spend the look — and critically it
    # must not drop the winner back into the un-gated 'discovered' pool.
    status, _, consumed = ev.decide_appeal_outcome("discovered", "sub-N", 400, 20)
    assert (status, consumed) == ("edge_rejected", False)


def test_appeal_unknown_first_n_is_not_ripe():
    status, _, consumed = ev.decide_appeal_outcome("edge_validated", "r", 999, None)
    assert (status, consumed) == ("edge_rejected", False)


# ── the eligibility chokepoint (every entry path funnels through it) ─────────
def test_final_state_is_never_re_scored_by_any_path():
    w = _rejected(edge_status=ev.EDGE_REJECTED_FINAL, edge_appeal_count=1)
    eligible, skipped = ev.filter_appeal_eligible([w], now=_NOW)
    assert eligible == [] and "no third look" in skipped[0][1]


def test_consumed_appeal_is_never_re_scored():
    eligible, skipped = ev.filter_appeal_eligible([_rejected(edge_appeal_count=1)], now=_NOW)
    assert eligible == [] and "already consumed" in skipped[0][1]


def test_rejected_inside_the_window_is_skipped():
    w = _rejected(created_at=_NOW - _dt.timedelta(days=10))
    eligible, skipped = ev.filter_appeal_eligible([w], now=_NOW)
    assert eligible == [] and "window not reached" in skipped[0][1]


def test_due_rejected_winner_is_admitted():
    eligible, skipped = ev.filter_appeal_eligible([_rejected()], now=_NOW)
    assert len(eligible) == 1 and skipped == []


def test_no_appeals_flag_freezes_rejected_but_not_discovered():
    disc = {"id": "wd", "edge_status": "discovered", "created_at": _NOW}
    eligible, skipped = ev.filter_appeal_eligible(
        [_rejected(), disc], appeals_enabled=False, now=_NOW)
    assert [w["id"] for w in eligible] == ["wd"]
    assert len(skipped) == 1


# #1472 × #1473: `compute_winner_verdict` now asks the backtest for regime features and
# fail-safe DEFERs a terminal verdict when they are absent. An appeal-path stub that
# returns only {"trades_df": ...} therefore never reaches the appeal mapping. These stubs
# carry a BY-CONSTRUCTION-NORMAL window (identical days either side of the boundary → the
# OOS median sits at the baseline's midrank p50) so each test still measures the appeal
# behaviour it was written for, not the regime gate.
_NORMAL_REGIME = ([(f"2025-12-{d:02d}", 0.010, 0.40) for d in range(1, 32)]
                  + [(f"2026-01-{d:02d}", 0.010, 0.40) for d in range(2, 32)])


def _bt_normal_regime(*a, **k):
    return {"trades_df": object(), "daily_regime": _NORMAL_REGIME}

# ── the stricter bar is actually applied ─────────────────────────────────────
def test_appeal_re_scores_at_the_stricter_ci(monkeypatch):
    seen = {}

    def _fake_ci(profits, confidence=None, n_boot=None, seed=None, days=None):
        seen["confidence"] = confidence
        return (1.0, 0.5, 40)

    monkeypatch.setattr(ev, "run_full_backtest", _bt_normal_regime)
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda df, b, **k: ([1.0] * 40, ["2026-05-%02d" % (i % 28 + 1) for i in range(40)],
                                            [1.0] * 40, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", _fake_ci)

    r = ev.compute_winner_verdict(_rejected(), _AppealArgs(), 0.10)
    assert seen["confidence"] == 0.975            # NOT the 0.95 first-test bar
    assert r["is_appeal"] is True
    assert r["appeal_ci_confidence"] == 0.975
    assert r["edge_status"] == "edge_validated"
    assert r["appeal_consumed"] is True


def test_discovered_winner_still_uses_the_normal_bar(monkeypatch):
    seen = {}

    def _fake_ci(profits, confidence=None, n_boot=None, seed=None, days=None):
        seen["confidence"] = confidence
        return (1.0, 0.5, 40)

    monkeypatch.setattr(ev, "run_full_backtest", _bt_normal_regime)
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda df, b, **k: ([1.0] * 40, ["2026-05-%02d" % (i % 28 + 1) for i in range(40)],
                                            [1.0] * 40, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", _fake_ci)

    w = _rejected(edge_status="discovered")
    r = ev.compute_winner_verdict(w, _AppealArgs(), 0.10)
    assert seen["confidence"] == 0.95
    assert r["is_appeal"] is False


def test_appeal_error_defer_stays_rejected_never_discovered(monkeypatch):
    # The fail-safe DEFER path must not launder a rejection into 'discovered'.
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"error": "No data"})
    r = ev.compute_winner_verdict(_rejected(), _AppealArgs(), 0.10)
    assert r["edge_status"] == "edge_rejected"
    assert r["appeal_consumed"] is False


# ── the write path ───────────────────────────────────────────────────────────
# #1470 made the four provenance fields mandatory on every verdict dict (the mapper reads
# them with [] so a producer that drops one fails loudly). Appeal-path fixtures therefore
# have to carry them too — a fixture that invents a smaller result shape than production
# emits is exactly how a mapper gap hides from a green suite.
_RECEIPT = {
    "decisive_reason": "pass_edge_generalizes", "failed_conditions": [],
    "attempt_kind": "validation", "scoring_fingerprint": "a" * 64,
    "gate_config": {}, "data_context": {},
}


_PROV = {
    "edge_gate_version": "edge_validate/test",
    "edge_fill_model": "test-fill",
    "edge_oos_start": None,
    "edge_oos_end": None,
}


def test_non_consuming_appeal_records_attempt_without_winner_update(monkeypatch):
    # Load-bearing: the ripeness test reads the first test's n from the very
    # columns a write would overwrite. Rewriting them each night would raise the
    # 2x target by exactly the amount the evidence grew — a receding horizon.
    db = _FakeDB()
    r = {"winner_id": "w", "edge_status": "edge_rejected", "oos_expectancy": 1.0,
         "oos_ci_low": 0.1, "oos_trade_count": 30, "is_appeal": True,
         "appeal_consumed": False, "appeal_ci_confidence": 0.975, **_PROV, **_RECEIPT}
    r["attempt_kind"] = "appeal" if r["is_appeal"] else "validation"
    assert ev.persist_result(db, r, dry_run=False) is False
    assert len(db.calls) == 1
    assert "INSERT INTO edge_verdict_receipts" in db.calls[0][0]


def test_consumed_appeal_write_is_one_shot_guarded_and_snapshots_both_verdicts():
    db = _FakeDB()
    r = {"winner_id": "w", "edge_status": ev.EDGE_REJECTED_FINAL, "oos_expectancy": -1.0,
         "oos_ci_low": -0.5, "oos_trade_count": 41, "is_appeal": True,
         "appeal_consumed": True, "appeal_ci_confidence": 0.975, **_PROV, **_RECEIPT}
    r["attempt_kind"] = "appeal" if r["is_appeal"] else "validation"
    assert ev.persist_result(db, r, dry_run=False) is True
    sql, params = db.calls[-1]
    # The UPDATE predicate itself enforces "exactly one appeal".
    assert "edge_status = 'edge_rejected'" in sql
    assert "edge_appeal_count = 0" in sql
    assert "edge_appeal_count         = 1" in sql
    # Both verdicts survive: the snapshot reads OLD values via COALESCE.
    assert "COALESCE(edge_first_oos_n, oos_trade_count)" in sql
    assert "COALESCE(edge_first_verdict, edge_status)" in sql
    assert params["aci"] == 0.975


def test_second_appeal_write_matching_zero_rows_refuses_loudly():
    db = _FakeDB(rowcount=0)
    with pytest.raises(RuntimeError) as exc:
        ev._persist(db, "w", ev.EDGE_REJECTED_FINAL, -1.0, -0.5, 41, dry_run=False,
                    gate_version="edge_validate/test", fill_model="test-fill",
                    oos_start=None, oos_end=None,
                    appeal_consumed=True, appeal_ci_confidence=0.975)
    assert "Refusing to grant a second appeal" in str(exc.value)


def test_normal_write_path_is_unchanged_by_the_appeal_feature():
    db = _FakeDB()
    r = {"winner_id": "w", "edge_status": "edge_validated", "oos_expectancy": 1.0,
         "oos_ci_low": 0.2, "oos_trade_count": 30, "is_appeal": False,
         "appeal_consumed": False, "appeal_ci_confidence": None, **_PROV, **_RECEIPT}
    ev.persist_result(db, r, dry_run=False)
    sql, _ = db.calls[-1]
    assert "edge_appeal_count" not in sql       # discovered drain writes exactly as before


# ── the kill-switch measurement ──────────────────────────────────────────────
def test_overturn_rate_below_sample_floor_reports_but_never_trips():
    line, tripped = ev.overturn_report_line(10, 9, "cumulative")   # 90%, n=10
    assert tripped is False
    assert "9/10" in line and "below sample floor" in line         # visible, not hidden


def test_overturn_rate_trips_above_threshold_at_sample():
    line, tripped = ev.overturn_report_line(100, 45, "cumulative")
    assert tripped is True and "THRESHOLD EXCEEDED" in line


def test_overturn_rate_at_threshold_does_not_trip():
    _, tripped = ev.overturn_report_line(100, 40, "cumulative")    # exactly 40% is not ">40%"
    assert tripped is False


def test_overturn_rate_with_no_decisions_is_not_a_divide_by_zero():
    line, tripped = ev.overturn_report_line(0, 0, "this run")
    assert tripped is False and "n/a" in line


def test_appeal_ci_must_be_STRICTLY_stricter_than_the_first_bar():
    """A second look at the SAME bar is resurrect-until-lucky, not an appeal.

    Argparse-level, so this drives the real CLI in a subprocess: the parse error
    fires before any DB import, which is exactly the guarantee under test.
    """
    import subprocess
    script = os.path.join(_HERE, "..", "..", "scripts", "edge_validate.py")
    proc = subprocess.run(
        [sys.executable, script, "--ci-confidence", "0.95", "--appeal-ci-confidence", "0.95"],
        capture_output=True, text=True)
    assert proc.returncode != 0
    assert "STRICTLY GREATER" in proc.stderr

    # ...and a laxer appeal bar is likewise refused.
    proc = subprocess.run(
        [sys.executable, script, "--ci-confidence", "0.95", "--appeal-ci-confidence", "0.90"],
        capture_output=True, text=True)
    assert proc.returncode != 0
    assert "STRICTLY GREATER" in proc.stderr


def test_worker_crash_on_an_appeal_never_launders_it_to_discovered():
    """A compute crash must not be a promotion path.

    _compute_error_defer is the WORKER-POOL exception path and builds its own
    result dict. Emitting a bare 'discovered' there would drop a rejected winner
    into the un-gated pool, where the next nightly drain re-scores it at the LAX
    0.95 bar — bypassing both the one-shot bound and the stricter bar — and would
    null the oos_trade_count the ripeness test falls back on.
    """
    db = _FakeDB()
    r = ev._compute_error_defer(_rejected(), RuntimeError("worker died"), _AppealArgs())
    assert r["edge_status"] == "edge_rejected"      # NOT 'discovered'
    assert r["is_appeal"] is True
    assert r["appeal_consumed"] is False
    assert ev.persist_result(db, r, dry_run=False) is False
    assert len(db.calls) == 1
    assert "INSERT INTO edge_verdict_receipts" in db.calls[0][0]                            # no winner UPDATE


def test_worker_crash_on_a_discovered_winner_is_unchanged():
    db = _FakeDB()
    r = ev._compute_error_defer(_rejected(edge_status="discovered"), RuntimeError("boom"),
                            _AppealArgs())
    assert r["edge_status"] == "discovered"
    assert r["is_appeal"] is False
    assert ev.persist_result(db, r, dry_run=False) is True
    assert len(db.calls) == 2


def test_a_producer_that_omits_is_appeal_is_refused_not_silently_written():
    db = _FakeDB()
    r = {"winner_id": "w", "edge_status": "discovered", "oos_expectancy": None,
         "oos_ci_low": None, "oos_trade_count": None}          # no 'is_appeal'
    with pytest.raises(RuntimeError) as exc:
        ev.persist_result(db, r, dry_run=False)
    assert "no 'is_appeal' key" in str(exc.value)
    assert db.calls == []


def test_every_result_dict_producer_declares_is_appeal(monkeypatch):
    """Enumerates the producers so a future one cannot forget the field."""
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"error": "no data"})
    produced = [
        ev.compute_winner_verdict(_rejected(), _AppealArgs(), 0.10),
        ev.compute_winner_verdict(_rejected(edge_status="discovered"), _AppealArgs(), 0.10),
        ev._compute_error_defer(_rejected(), RuntimeError("x"), _AppealArgs()),
        ev._compute_error_defer(_rejected(edge_status="discovered"), RuntimeError("x"),
                                _AppealArgs()),
    ]
    for r in produced:
        assert "is_appeal" in r, f"producer omitted is_appeal: {r.get('reason')}"
        assert "appeal_consumed" in r


def test_spent_appeal_rejecting_again_lands_terminal_not_appealable(monkeypatch):
    """An overturned winner re-scored later by the all-statuses sweep has no look left.

    Landing it in plain 'edge_rejected' would advertise an appeal it cannot have and
    would put it in the overturn view's denominator while matching neither outcome —
    silently deflating the rate the kill-switch reads.
    """
    monkeypatch.setattr(ev, "run_full_backtest", _bt_normal_regime)
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda df, b, **k: ([1.0] * 40, ["2026-05-%02d" % (i % 28 + 1) for i in range(40)],
                                            [1.0] * 40, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda p, **k: (1.0, -0.5, 40))  # ci<=0 -> reject
    w = _rejected(edge_status="edge_validated", edge_appeal_count=1)
    r = ev.compute_winner_verdict(w, _AppealArgs(), 0.10)
    assert r["edge_status"] == ev.EDGE_REJECTED_FINAL
    assert r["is_appeal"] is False          # no second appeal was consumed
    assert r["appeal_consumed"] is False
    assert "appeal already spent" in r["reason"]


def test_unspent_winner_rejecting_normally_stays_appealable(monkeypatch):
    monkeypatch.setattr(ev, "run_full_backtest", _bt_normal_regime)
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda df, b, **k: ([1.0] * 40, ["2026-05-%02d" % (i % 28 + 1) for i in range(40)],
                                            [1.0] * 40, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda p, **k: (1.0, -0.5, 40))
    w = _rejected(edge_status="discovered", edge_appeal_count=0)
    r = ev.compute_winner_verdict(w, _AppealArgs(), 0.10)
    assert r["edge_status"] == "edge_rejected"     # first rejection is appealable
    assert r["is_appeal"] is False


def test_consuming_an_appeal_without_being_one_is_refused():
    # The appeal UPDATE stamps the counter, so reaching it from a non-appeal verdict
    # would mint a terminal rejection no stricter-bar re-test ever produced.
    db = _FakeDB()
    r = {"winner_id": "w", "edge_status": ev.EDGE_REJECTED_FINAL, "oos_expectancy": -1.0,
         "oos_ci_low": -0.5, "oos_trade_count": 41, "is_appeal": False,
         "appeal_consumed": True, "appeal_ci_confidence": 0.975, **_PROV}
    with pytest.raises(RuntimeError) as exc:
        ev.persist_result(db, r, dry_run=False)
    assert "without is_appeal" in str(exc.value)
    assert db.calls == []


def test_appeal_write_records_the_decision_not_just_the_status():
    for status, outcome in ((ev.EDGE_REJECTED_FINAL, "upheld"), ("edge_validated", "overturned")):
        db = _FakeDB()
        r = {"winner_id": "w", "edge_status": status, "oos_expectancy": 1.0,
             "oos_ci_low": 0.2, "oos_trade_count": 41, "is_appeal": True,
             "appeal_consumed": True, "appeal_ci_confidence": 0.975, **_PROV, **_RECEIPT}
        ev.persist_result(db, r, dry_run=False)
        sql, params = db.calls[-1]
        assert "edge_appeal_outcome       = :aout" in sql
        assert params["aout"] == outcome


def test_appeal_window_cannot_be_lowered_below_the_pre_registered_90d():
    """The schedule is pre-registered, not a per-run knob to shop for an early appeal."""
    import subprocess
    script = os.path.join(_HERE, "..", "..", "scripts", "edge_validate.py")
    for bad in ("0", "-5", "89"):
        proc = subprocess.run([sys.executable, script, "--appeal-window-days", bad],
                              capture_output=True, text=True)
        assert proc.returncode != 0, f"--appeal-window-days {bad} was accepted"
        assert "may not be lower than the pre-registered" in proc.stderr


# ═════════════════════════════════════════════════════════════════════════════
# #1472 × #1473 interaction — the two decisions the MERGE of these siblings owns.
# Each was silently wrong when the two branches were composed naively, and each
# would have shipped green: the sibling suites do not cross the boundary.
# ═════════════════════════════════════════════════════════════════════════════
def test_regime_hold_never_spends_the_one_shot_appeal(monkeypatch):
    """The ordering that matters: the regime gate runs BEFORE the appeal is decided.

    A failed appeal mints `edge_rejected_final`, which is permanently terminal. Deciding
    an appeal inside a hostile window would spend the single remaining look on a calendar
    artifact and then close the door forever — #1469's failure upgraded to a life sentence.
    Held, the appeal must survive: not consumed, nothing written, and NOT laundered into
    'discovered' (which would move a rejection into the un-gated pool).
    """
    hostile = (_regime_days(1, 20, 0.012, 0.5, month="2025-12")
               + _regime_days(2, 20, 0.30, 0.5, month="2026-01"))
    monkeypatch.setattr(ev, "run_full_backtest",
                        lambda *a, **k: {"trades_df": object(), "daily_regime": hostile})
    # 6-tuple per #1471 (PR #1476): (oos_profits, oos_days, insample_profits, bad_mark,
    # oos_start, oos_end). The day keys are index-aligned with oos_profits and span >=
    # MIN_CI_DAY_CLUSTERS distinct days, so the clustered-bootstrap path this test does
    # not exercise would still be well-formed if compute_expectancy_ci were unstubbed.
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda df, b, **k: ([1.0] * 40, ["2026-05-%02d" % (i % 28 + 1) for i in range(40)],
                                            [1.0] * 40, False, None, None))
    # Would REJECT at the stricter bar → would mint edge_rejected_final if it got through.
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda p, **k: (1.0, -0.5, 40))

    r = ev.compute_winner_verdict(_rejected(edge_first_oos_n=20), _AppealArgs(), 0.10)

    assert r["is_appeal"] is True
    assert r["edge_status"] == "edge_rejected"        # NOT edge_rejected_final
    assert r["edge_status"] != ev.EDGE_REJECTED_FINAL
    assert r["edge_status"] != "discovered"           # NOT laundered into the un-gated pool
    assert r["appeal_consumed"] is False              # the look survives
    assert ev.REGIME_ANOMALY_REASON in r["reason"]
    # And the non-consuming outcome writes nothing, so the first test's n stays authoritative.
    db = _FakeDB()
    assert ev.persist_result(db, {**r, **_PROV}, dry_run=False) is False
    assert len(db.calls) == 1
    assert "INSERT INTO edge_verdict_receipts" in db.calls[0][0]


def test_tripwire_counts_edge_rejected_final_as_a_rejection():
    """`edge_rejected_final` is what a FAILED appeal mints — a terminal rejection.

    Counting only 'edge_rejected' would shrink the tripwire's numerator by every upheld
    appeal, and an --include-all-statuses sweep (the mode #1469's evidence came from) is
    dominated by appeal verdicts. A 100%-rejection sweep could then sit below the 80%
    threshold: the mass-rejection alarm deflated by the sibling that shipped beside it.
    """
    assert ev.run_rejection_count({"edge_validated": 2, "edge_rejected": 40,
                                   ev.EDGE_REJECTED_FINAL: 70}) == 110
    assert ev.run_rejection_count({}) == 0

    # A sweep whose rejections are ALL terminal-final must still fire.
    winners = [{"id": str(i), "created_at": "2026-07-02 10:00:00"} for i in range(150)]
    computed = ([{"edge_status": ev.EDGE_REJECTED_FINAL}] * 145
                + [{"edge_status": "edge_validated"}] * 5)
    counts = {"edge_validated": 5, ev.EDGE_REJECTED_FINAL: 145}
    fires, frac = ev.decide_mass_rejection(counts.get("edge_validated", 0),
                                           ev.run_rejection_count(counts))
    assert fires is True and frac > 0.9
    # Pre-fix numerator (edge_rejected only) was 0 decided → provably silent.
    assert ev.decide_mass_rejection(5, counts.get("edge_rejected", 0)) == (False, 0.0)

    # And the per-cohort breakdown must bucket it as REJECTED, not as a defer.
    out = ev.cohort_verdict_breakdown(winners, computed)
    assert out["2026-07"] == {"validated": 5, "rejected": 145, "deferred": 0}


def test_2189_nat_in_index_raises_instead_of_borrowing_a_verdict(real_pandas, rth_session):
    """Cato #2189: a NaT bar must fail loudly, never read another group's verdict."""
    import pytest
    idx = real_pandas.DatetimeIndex(["2026-06-08 14:00", None, "2026-06-08 03:00"])
    with pytest.raises(ValueError, match="NaT"):
        ev.mask_signals_to_entry_session(
            real_pandas.Series([True] * 3, index=idx), idx, rth_session)
