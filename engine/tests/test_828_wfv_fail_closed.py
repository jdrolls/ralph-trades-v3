"""Tests for issue #828 (audit C2): Walk-Forward Validation — the only pre-winner
OOS gate — must be FAIL-CLOSED, non-1m-correct, and leakage-free.

Before #828, ``walk_forward_validate`` returned ``True`` (silent PASS) on EVERY
error/uncomputable path (unregistered_strategy / no_data / insufficient_data /
signal_error / backtest_error), so a single ``raise`` in any signal/backtest
helper fleet-wide silently disabled the gate and minted the candidate as a winner
with zero validation. It also lacked the V5.1.4 signal->1m reindex, so a non-1m
single-TF strategy sliced a base_tf-length signal frame with a 1m-scale index —
yielding an empty/misaligned OOS set that either fail-opened (exception path) or
auto-rejected (<5 trades). And the OOS window was the last 25% of the SAME 365d
the optimizer maximized over (leakage).

These tests pin the fixed contract:
  1. FAIL-CLOSED: every error path returns ``passed is False`` (never True).
  2. Error-rate alarm fires when error-rejects exceed the configured fraction.
  3. NON-1m: signals are reindexed + length-asserted before slicing; a 15m
     strategy produces a correctly-aligned, non-empty OOS slice.
  4. LEAKAGE: ``run_backtest`` with a holdout_boundary (the optimizer objective)
     never sees bars at/after the boundary; WFV scores only that holdout.

Pollution-immune: no DB, no network. The engine instance is built via
``RalphEngine.__new__`` (skips __init__/DB) with fake settings + data_loader.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import types

import numpy as np
import pandas as pd
import pytest

import src.main as main_mod
from src.core.session_metrics import calculate_session_metrics
from src.learning.trial_claims import ClaimOutcome
from src.main import RalphEngine


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------
def _fake_settings(**overrides):
    s = types.SimpleNamespace(
        ralph_wfv_enabled=True,
        ralph_wfv_train_pct=0.75,
        ralph_wfv_oos_min_pf=0.8,
        ralph_wfv_exclude_holdout_from_selection=True,
        ralph_wfv_error_defer_alarm_fraction=0.25,
        ralph_wfv_error_alarm_min_sample=4,
        ralph_apex_account_size=50_000,
        ralph_apex_drawdown_type="eod",
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _make_1m(n_bars: int, start="2026-01-05 00:00", price=5000.0, seed=7):
    """Deterministic 1m OHLCV frame with a mild random walk (UTC index)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start=start, periods=n_bars, freq="1min", tz="UTC")
    steps = rng.normal(0, 1.0, n_bars).cumsum()
    close = price + steps
    open_ = np.concatenate([[price], close[:-1]])
    high = np.maximum(open_, close) + rng.uniform(0.25, 2.0, n_bars)
    low = np.minimum(open_, close) - rng.uniform(0.25, 2.0, n_bars)
    vol = rng.integers(100, 1000, n_bars).astype(float)
    return pd.DataFrame(
        {"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol},
        index=idx,
    )


class _FakeLoader:
    def __init__(self, df_1m, df_15m=None):
        self._1m = df_1m
        self._15m = df_15m

    def get_data(self, symbol):
        return self._1m

    def get_dataset_provenance(self, symbol, frame=None, timeframes=None):
        source = self._1m if frame is None else frame
        return {
            "schema_version": "research-provenance/v1",
            "source_contract_policy": "test-memory-v1",
            "symbol": symbol,
            "source_kind": "test_memory",
            "timeframes": timeframes or ["1m"],
            "files": [],
            "rows": len(source),
            "start": source.index[0].isoformat() if not source.empty else None,
            "end": source.index[-1].isoformat() if not source.empty else None,
            "dataset_hash": "d" * 64,
        }

    def get_multi_timeframe_data(self, symbol, tfs):
        out = {"1m": self._1m}
        if self._15m is not None:
            out["15m"] = self._15m
        return out


class _FakeStrategy:
    def __init__(self, sig_fn, timeframes=("1m",)):
        self._sig_fn = sig_fn
        self.required_timeframes = list(timeframes)
        self.slippage_tier = "standard"

    def generate_signals(self, data, params):
        return self._sig_fn(data, params)


def _engine(df_1m, df_15m=None, **settings_overrides):
    eng = RalphEngine.__new__(RalphEngine)
    eng.settings = _fake_settings(**settings_overrides)
    eng.data_loader = _FakeLoader(df_1m, df_15m)
    eng.missing_data_blacklist = {}
    eng.mode = "eval"
    eng._wfv_total = 0
    eng._wfv_error_rejects = 0
    eng._wfv_alarm_fired = False
    # #1689: the run loop claims trials in the DB; these tests stub every DB
    # collaborator, so coordinate no-ops instead of touching a real database.
    eng.trial_claim_manager = types.SimpleNamespace(
        claim=lambda *args, **kwargs: ClaimOutcome.WON,
        complete=lambda *args, **kwargs: True,
        release=lambda *args, **kwargs: True,
    )
    return eng


def _signals_on(index, every=None):
    """Build an entry_long/entry_short frame on ``index``; entries every N bars."""
    sig = pd.DataFrame(
        {"entry_long": np.zeros(len(index), dtype=bool),
         "entry_short": np.zeros(len(index), dtype=bool)},
        index=index,
    )
    if every:
        pos = np.arange(0, len(index), every)
        sig.iloc[pos, sig.columns.get_loc("entry_long")] = True
    return sig


ST = {"id": "orb", "name": "orb"}
INST = {"id": "ES", "symbol": "ES.v.0"}


# ---------------------------------------------------------------------------
# 1. FAIL-CLOSED: every error path returns passed is False (never True)
# ---------------------------------------------------------------------------
def test_fail_closed_unregistered_strategy(monkeypatch):
    def boom(_):
        raise ValueError("not registered")
    monkeypatch.setattr(main_mod, "get_strategy", boom)
    eng = _engine(_make_1m(2000))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False  # was True (silent pass) before #828
    assert info["reason"] == "unregistered_strategy"


def test_fail_closed_no_data(monkeypatch):
    strat = _FakeStrategy(lambda data, p: _signals_on(data.index))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    eng = _engine(pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False
    assert info["reason"] == "no_data"


def test_fail_closed_insufficient_data(monkeypatch):
    strat = _FakeStrategy(lambda data, p: _signals_on(data.index))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    # 50 bars: boundary exists but OOS slice < 100 bars -> reject, never pass.
    eng = _engine(_make_1m(50))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False
    assert info["reason"] == "insufficient_data"


def test_fail_closed_data_load_error(monkeypatch):
    strat = _FakeStrategy(lambda data, p: _signals_on(data.index))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)

    class _RaisingLoader:
        def get_data(self, symbol):
            raise RuntimeError("parquet read failed")
        def get_multi_timeframe_data(self, symbol, tfs):
            raise RuntimeError("parquet read failed")

    eng = RalphEngine.__new__(RalphEngine)
    eng.settings = _fake_settings()
    eng.data_loader = _RaisingLoader()
    eng.missing_data_blacklist = {}
    eng._wfv_total = 0
    eng._wfv_error_rejects = 0
    eng._wfv_alarm_fired = False
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False
    assert info["reason"] == "data_load_error"
    assert eng._wfv_error_rejects == 1  # classified as an error-reject (alarms)


def test_boundary_none_short_data_is_benign(monkeypatch):
    # 1-row frame -> _compute_holdout_boundary returns None -> reject, but BENIGN
    # (must not inflate the error-reject alarm on short-history symbols).
    strat = _FakeStrategy(lambda data, p: _signals_on(data.index))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    eng = _engine(_make_1m(1))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False
    assert info["reason"] == "insufficient_data"
    assert eng._wfv_total == 1 and eng._wfv_error_rejects == 0  # benign, not error


def test_fail_closed_signal_error(monkeypatch):
    def raising_sig(data, p):
        raise RuntimeError("indicator blew up")
    strat = _FakeStrategy(raising_sig)
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    eng = _engine(_make_1m(2000))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False  # was True before #828
    assert info["reason"] == "signal_error"


def test_fail_closed_backtest_error(monkeypatch):
    strat = _FakeStrategy(lambda data, p: _signals_on(data.index, every=50))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)

    class _RaisingBT:
        def __init__(self, cfg):
            pass
        def run(self, *a, **k):
            raise RuntimeError("numba kernel raised")
    monkeypatch.setattr(main_mod, "VectorizedBacktester", _RaisingBT)
    eng = _engine(_make_1m(2000))
    passed, info = eng.walk_forward_validate(ST, INST, {"base_timeframe": "1m"})
    assert passed is False  # was True before #828
    assert info["reason"] == "backtest_error"


# ---------------------------------------------------------------------------
# 2. Error-rate alarm
# ---------------------------------------------------------------------------
def test_error_alarm_fires_above_threshold():
    eng = _engine(_make_1m(10), ralph_wfv_error_alarm_min_sample=4,
                  ralph_wfv_error_defer_alarm_fraction=0.25)
    # 2 error-rejects out of 4 = 50% > 25% -> alarm latches.
    eng._record_wfv_outcome(True)
    eng._record_wfv_outcome(False)
    eng._record_wfv_outcome(True)
    assert eng._wfv_alarm_fired is False  # only 3 samples, below min_sample
    eng._record_wfv_outcome(False)
    assert eng._wfv_alarm_fired is True
    assert eng._wfv_total == 4 and eng._wfv_error_rejects == 2


def test_error_alarm_silent_below_threshold():
    eng = _engine(_make_1m(10), ralph_wfv_error_alarm_min_sample=4,
                  ralph_wfv_error_defer_alarm_fraction=0.25)
    for _ in range(10):
        eng._record_wfv_outcome(False)  # all benign verdicts
    assert eng._wfv_alarm_fired is False


# ---------------------------------------------------------------------------
# 3. NON-1m reindex + alignment
# ---------------------------------------------------------------------------
def test_align_signals_reindex_15m_to_1m():
    df_1m = _make_1m(1500)
    # 15m signals: ~1/15 the rows, stamped on the 15m grid (subset of 1m index).
    idx_15m = df_1m.resample("15min").first().dropna().index
    sig_15m = _signals_on(idx_15m, every=3)
    assert len(sig_15m) < len(df_1m)  # base_tf-length frame
    aligned = RalphEngine._align_signals_to_index(sig_15m, df_1m.index)
    assert len(aligned) == len(df_1m)  # now 1m-length -> no more misaligned slice
    assert aligned["entry_long"].dtype == bool
    # rows not present in the 15m frame are filled False
    assert aligned["entry_long"].sum() == int(sig_15m["entry_long"].sum())


def test_non1m_wfv_produces_aligned_nonempty_oos(monkeypatch):
    df_1m = _make_1m(4000)
    df_15m = df_1m.resample("15min").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    ).dropna()

    def sig_fn(data, p):
        # signals generated on the 15m frame (base_tf), like a real single-TF 15m strat
        base = data["15m"] if isinstance(data, dict) else data
        return _signals_on(base.index, every=2)

    strat = _FakeStrategy(sig_fn, timeframes=("15m",))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    eng = _engine(df_1m, df_15m)
    passed, info = eng.walk_forward_validate(
        ST, INST, {"base_timeframe": "15m", "tp_ticks": 20, "sl_ticks": 20}
    )
    # The OOS slice must be non-empty and correctly aligned: NOT an error reason.
    assert info.get("reason") not in {
        "signal_alignment_error", "oos_slice_error", "backtest_error", "no_data",
    }
    assert info.get("oos_bars", 0) > 0
    # With frequent 15m entries there should be enough OOS trades for a real verdict.
    assert "oos_profit_factor" in info
    assert isinstance(passed, bool)


# ---------------------------------------------------------------------------
# 4. LEAKAGE: the optimizer objective (run_backtest) never sees the holdout
# ---------------------------------------------------------------------------
def test_run_backtest_holdout_boundary_excludes_oos(monkeypatch):
    df_1m = _make_1m(3000)
    boundary = df_1m.index[int(len(df_1m) * 0.75)]

    strat = _FakeStrategy(lambda data, p: _signals_on(
        (data if not isinstance(data, dict) else data["1m"]).index, every=30))
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    eng = _engine(df_1m)

    # WITH boundary: every trade entry must be strictly before the boundary.
    res_train = eng.run_backtest(
        ST, INST, {"base_timeframe": "1m", "tp_ticks": 20, "sl_ticks": 20},
        holdout_boundary=boundary,
    )
    trades_train = res_train.get("trades")
    assert trades_train is not None and not trades_train.empty
    assert res_train["session_metrics"]["capital_denominator"] == 50_000.0
    assert res_train["session_metrics"]["calendar_verified"] is True
    assert res_train["evaluated_session_labels"] == res_train["session_metrics"]["session_dates"]
    assert (trades_train["EntryTime"] < boundary).all(), \
        "optimizer objective leaked into the OOS holdout"

    # WITHOUT boundary (pre-#828 behavior): trades extend into the OOS region.
    res_full = eng.run_backtest(
        ST, INST, {"base_timeframe": "1m", "tp_ticks": 20, "sl_ticks": 20},
        holdout_boundary=None,
    )
    trades_full = res_full.get("trades")
    assert trades_full is not None and not trades_full.empty
    assert (trades_full["EntryTime"] >= boundary).any(), \
        "sanity: full-window backtest should trade in the OOS region"


def test_run_loop_persists_retained_calendar_for_a_robust_empty_result(monkeypatch):
    labels = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    quick_result = {
        "sharpe_ratio": 1.0,
        "net_profit": 100.0,
        "evaluated_session_labels": labels,
    }
    saved = []
    eng = RalphEngine.__new__(RalphEngine)
    eng.settings = types.SimpleNamespace(
        ralph_wfv_enabled=False,
        ralph_tiered_eval=True,
        ralph_quick_filter_sharpe=0.5,
        ralph_apex_account_size=50_000,
    )
    eng.instruments = [INST]
    eng.strategy_types = [{"id": ST["id"], "parameter_schema": {}}]
    eng.missing_data_blacklist = {}
    eng.mode = "eval"
    # #1689: the claim step derives the trial identity from dataset provenance.
    eng.data_loader = types.SimpleNamespace(
        get_dataset_provenance=lambda *args, **kwargs: {"dataset_hash": "d" * 64}
    )
    # #1689: the run loop claims trials in the DB; stub coordination no-ops.
    eng.trial_claim_manager = types.SimpleNamespace(
        claim=lambda *args, **kwargs: ClaimOutcome.WON,
        complete=lambda *args, **kwargs: True,
        release=lambda *args, **kwargs: True,
    )
    eng.shutdown_event = None
    eng.worker_id = "test-worker"
    eng.runs_this_session = 0
    eng.start_time = datetime.now()
    eng.winners_this_session = 0
    eng.optimizer_cache = types.SimpleNamespace(
        cache={},
        get_or_create=lambda **kwargs: types.SimpleNamespace(
            is_exhausted=False,
            suggest=lambda: types.SimpleNamespace(
                is_exhausted=False,
                suggested_params={"base_timeframe": "1m"},
            ),
            record=lambda *args, **kwargs: None,
        ),
    )
    eng.bandit = types.SimpleNamespace(update=lambda *args, **kwargs: None)
    eng.load_from_database = lambda: None
    eng.save_optimizer_states = lambda: None
    eng.check_status = lambda: True
    eng.update_status = lambda *args, **kwargs: None
    eng.select_instrument = lambda instruments: instruments[0]
    eng.get_current_regime = lambda instrument_id: 1
    eng._select_strategy_with_exploration_floor = lambda *args: ST["id"]
    eng._get_optimizer_saved_state = lambda key: None
    eng.check_duplicate = lambda *args: None
    eng.run_backtest = lambda *args, **kwargs: quick_result
    eng.run_robust_backtest = lambda *args, **kwargs: {}
    eng.save_run = lambda **kwargs: saved.append(kwargs) or "failed-run"
    eng.update_bandit_in_db = lambda *args, **kwargs: None
    eng.increment_global_trials = lambda: monkeypatch.setattr(main_mod, "shutdown_requested", True)
    monkeypatch.setattr(main_mod, "shutdown_requested", False)

    asyncio.run(eng.run_loop())

    assert len(saved) == 1
    failed_result = saved[0]["result"]
    assert saved[0]["failure_reason"] == "No trades in robust backtest"
    assert failed_result["dsr_confidence"] == 0.0
    assert failed_result["session_metrics"]["session_dates"] == labels
    assert failed_result["session_metrics"]["calendar_verified"] is True
    assert failed_result["session_metrics"]["dsr_eligible"] is False
    assert failed_result["dsr_inputs"]["eligible"] is False


def test_robust_backtest_preserves_base_metadata_and_forwards_configured_capital(monkeypatch):
    eng = _engine(_make_1m(10), ralph_apex_account_size=50_000)
    base_trades = pd.DataFrame([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 75.0},
        {"CloseTime": "2026-01-08T20:00:00Z", "Profit": -25.0},
    ])
    labels = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    base_metadata = calculate_session_metrics(
        base_trades,
        evaluated_session_labels=labels,
        capital_denominator=50_000.0,
    )
    base_result = {
        "sharpe_ratio": 1.0,
        "net_profit": 100.0,
        "trades": base_trades,
        "evaluated_session_labels": labels,
        "session_metrics": base_metadata,
    }
    jitter_result = {
        "sharpe_ratio": 0.5,
        "net_profit": 50.0,
        "trades": base_trades.copy(),
        "evaluated_session_labels": labels,
    }
    calls = []

    def fake_run_backtest(*args, **kwargs):
        calls.append((args, kwargs))
        return [base_result, jitter_result, jitter_result][len(calls) - 1]

    v5_calls = []

    def fake_evaluate(trades_df, instrument, **kwargs):
        v5_calls.append((trades_df, instrument, kwargs))
        return {"v5_score": 1.0, "pa": {"pa_economic_score_90d": 1.0}}

    eng.run_backtest = fake_run_backtest
    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", fake_evaluate)

    result = eng.run_robust_backtest(
        ST,
        INST,
        {"base_timeframe": "1m", "tp_ticks": 20, "sl_ticks": 20},
    )

    assert result is base_result
    assert result["trades"] is base_trades
    assert result["session_metrics"] is base_metadata
    assert len(calls) == 3
    assert len(v5_calls) == 3
    assert v5_calls[0][0] is base_trades
    assert v5_calls[0][2]["account_size"] == 50_000
    assert v5_calls[0][2]["evaluated_session_labels"] == labels


def test_robust_backtest_keeps_contract_fixed_and_retains_calendar(monkeypatch):
    eng = _engine(_make_1m(10), ralph_apex_account_size=50_000)
    base_trades = pd.DataFrame([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0,
         "TransactionCost": 5.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0,
         "TransactionCost": 5.0},
    ])
    labels = ["2026-01-05", "2026-01-06"]
    base_result = {
        "sharpe_ratio": 1.0,
        "net_profit": 50.0,
        "trades": base_trades,
        "evaluated_session_labels": labels,
    }
    jitter_result = {
        "sharpe_ratio": 0.5,
        "net_profit": 25.0,
        "trades": base_trades.copy(),
        "evaluated_session_labels": labels,
    }
    run_calls = []
    v5_calls = []

    def fake_run_backtest(*args, **kwargs):
        run_calls.append((args, kwargs))
        return [base_result, jitter_result, jitter_result][len(run_calls) - 1]

    def fake_evaluate(trades_df, instrument, **kwargs):
        v5_calls.append((trades_df, instrument, kwargs))
        return {"v5_score": 1.0, "pa": {"pa_economic_score_90d": 1.0}}

    eng.run_backtest = fake_run_backtest
    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", fake_evaluate)

    eng.run_robust_backtest(
        ST,
        INST,
        {
            "base_timeframe": "1m",
            "tp_ticks": 20,
            "sl_ticks": 20,
            "contract_size": 2.0,
        },
    )

    # #1687: contract_size is a fixed position-sizing param — it must NOT be
    # jittered; every variant scales trades by the same 2.0 contracts.
    assert [call[2]["base_contracts"] for call in v5_calls] == pytest.approx(
        [2.0, 2.0, 2.0]
    )
    np.testing.assert_allclose(
        [call[0]["Profit"].to_numpy() for call in v5_calls],
        [[200.0, -100.0], [200.0, -100.0], [200.0, -100.0]],
    )
    assert all(
        call[2]["evaluated_session_labels"] == labels for call in v5_calls
    )


def test_leaky_overfit_rejected_by_oos(monkeypatch):
    """An overfit config (profitable in-sample, unprofitable OOS) must be REJECTED.

    Signals are engineered so OOS entries systematically lose (entries just before
    down-moves), driving OOS profit factor below the min and OOS profit negative.
    """
    n = 3000
    df_1m = _make_1m(n, seed=3)
    boundary_idx = int(n * 0.75)

    def sig_fn(data, p):
        idx = (data if not isinstance(data, dict) else data["1m"]).index
        sig = _signals_on(idx)
        # OOS-region long entries right before engineered drawdowns.
        oos_positions = np.arange(boundary_idx + 5, n - 5, 25)
        sig.iloc[oos_positions, sig.columns.get_loc("entry_long")] = True
        return sig

    # Force the OOS bars after each entry to drop hard so longs hit SL / lose.
    df_1m = df_1m.copy()
    strat = _FakeStrategy(sig_fn)
    monkeypatch.setattr(main_mod, "get_strategy", lambda _: strat)
    # Make the OOS region trend down sharply so long entries lose.
    df_1m.iloc[boundary_idx:, df_1m.columns.get_loc("Close")] = (
        df_1m["Close"].iloc[boundary_idx]
        - np.arange(n - boundary_idx) * 3.0
    )
    df_1m["Low"] = np.minimum(df_1m["Low"], df_1m["Close"] - 1.0)
    df_1m["High"] = np.maximum(df_1m["High"], df_1m["Close"] + 1.0)
    df_1m["Open"] = df_1m["Close"].shift(1).fillna(df_1m["Close"].iloc[0])

    eng = _engine(df_1m)
    passed, info = eng.walk_forward_validate(
        ST, INST, {"base_timeframe": "1m", "tp_ticks": 40, "sl_ticks": 20}
    )
    # Either genuinely rejected on OOS profitability, or too-few/valid — but NEVER
    # a silent pass and NEVER an error fail-open.
    assert passed is False
    assert (
        info.get("reason") == "too_few_oos_trades"
        or info.get("oos_profit", 0) <= 0
        or info.get("oos_profit_factor", 0) < eng.settings.ralph_wfv_oos_min_pf
    )
def test_missing_corrected_pa_cash_is_not_fabricated_as_zero():
    with pytest.raises(ValueError, match="pa_economic_score_90d unavailable"):
        main_mod.require_pa_economic_score({
            "pa": {
                "pa_economic_score_90d": None,
                "cash_lifecycle_90d": {"unsupported_reason": "missing exact product"},
            }
        })


def test_pa_winner_gate_does_not_reapply_legacy_survival_or_cycle_penalties():
    v5 = {
        "pa": {
            "pa_economic_score_90d": 750.0,
            "survival_rate_90d": 0.0,
            "avg_payout_cycles": 0.0,
        }
    }
    assert main_mod.pa_winner_qualifies(v5, 500.0) is True
    assert main_mod.pa_winner_qualifies(v5, 800.0) is False


def test_unknown_apex_size_never_substitutes_other_product_rules():
    with pytest.raises(ValueError, match="unsupported Apex account_size"):
        main_mod.require_apex_account_config(999999)
