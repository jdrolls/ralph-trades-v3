"""#865 — winner_reeval compute-core + silent-failure regression tests.

Guards the class of bug that left the nightly degradation pipeline dead for
months: ``reeval_winner`` called FOUR non-existent APIs (``DataLoader.load``,
``DataLoader.load_multi_timeframe``, ``run_backtest``, ``run_apex_simulation``).
The real runtime path failed at the ``.load`` AttributeError — CAUGHT by an
inner try — so ``run_daily_reeval`` reported ``errors=0`` and ``Finished`` cleanly
while writing ZERO winner_performance rows. An import-smoke test would PASS on
that bug (the dead imports are function-local, the AttributeError is swallowed),
so this is a RUNTIME guard:

  * ``run_reeval_backtest`` drives the REAL VectorizedBacktester + REAL
    evaluate_strategy_for_apex end-to-end and returns real metrics — proving
    every replacement API resolves and the wiring is correct.
  * the dead symbols are gone and their replacements exist.
  * ``run_daily_reeval`` COUNTS + SURFACES winners that wrote no row, and a
    total wipeout alerts loudly (the #865 signature can never be silent again).
"""
import asyncio
import os
import sys
from types import ModuleType

# --- sibling-pollution immunity (graduated gotcha): a sibling test
# (test_bar_export_alert.py) replaces numpy/pandas in sys.modules with MagicMocks
# at import. Drop them (numpy BEFORE pandas — pandas reads numpy.__version__ at
# import) + their submodules and re-import the real packages, so this file's real
# DataFrame work survives suite collection regardless of order.
for _m in ("numpy", "pandas"):
    if _m in sys.modules and not isinstance(sys.modules[_m], ModuleType):
        for _k in [k for k in list(sys.modules) if k == _m or k.startswith(_m + ".")]:
            del sys.modules[_k]

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

_HERE = os.path.dirname(__file__)
_ENGINE = os.path.abspath(os.path.join(_HERE, ".."))
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

from src.jobs import winner_reeval as wr  # noqa: E402


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------

class _FakeStrategy:
    """Trivial single-timeframe strategy: goes long on a fixed bar."""

    required_timeframes = ["1m"]

    def __init__(self, entry_idx=5):
        self.entry_idx = entry_idx

    def generate_signals(self, data, params):
        df = data if not isinstance(data, dict) else data["1m"]
        n = len(df)
        sig = pd.DataFrame(
            {
                "entry_long": [False] * n,
                "entry_short": [False] * n,
                "exit_long": [False] * n,
                "exit_short": [False] * n,
            },
            index=df.index,
        )
        if n > self.entry_idx:
            sig.iloc[self.entry_idx, sig.columns.get_loc("entry_long")] = True
        return sig


class _FakeLoader:
    """Returns a synthetic 1m OHLC frame that climbs enough to hit a TP."""

    def __init__(self, frame):
        self._frame = frame

    def get_data(self, instrument_id, timeframe="1m", resample=False):
        return self._frame

    def get_multi_timeframe_data(self, instrument_id, timeframes=None, resample=False):
        return {"1m": self._frame}


def _climbing_1m_frame(bars=120):
    """Gentle monotonic climb so a long entry closes at TP within a few bars.

    MCL: tick_value=1.0, point_value=1000 → tick_size=0.001. Default tp=40 ticks
    = 0.04 price. A +0.02/bar climb clears that within ~2 bars.
    """
    idx = pd.date_range("2026-06-01 14:00", periods=bars, freq="1min", tz="UTC")
    base = 70.0 + np.arange(bars) * 0.02
    return pd.DataFrame(
        {
            "Open": base,
            "High": base + 0.03,
            "Low": base - 0.005,
            "Close": base + 0.01,
            "Volume": np.full(bars, 1000.0),
        },
        index=idx,
    )


# --------------------------------------------------------------------------
# ISC-2: the dead symbols are gone; their real replacements exist
# --------------------------------------------------------------------------

def test_dead_symbols_are_gone():
    import src.backtest.vectorized as vz
    import src.core.apex as apex

    assert not hasattr(vz, "run_backtest"), "run_backtest never existed — must not be re-imported"
    assert not hasattr(apex, "run_apex_simulation"), "run_apex_simulation never existed"
    # real replacements the fix depends on:
    assert hasattr(vz, "VectorizedBacktester")
    assert hasattr(apex, "evaluate_strategy_for_apex")


def test_source_has_no_dead_imports():
    src_path = os.path.join(_ENGINE, "src", "jobs", "winner_reeval.py")
    with open(src_path) as fh:
        body = fh.read()
    assert "import run_backtest" not in body
    assert "run_apex_simulation" not in body
    assert ".load_multi_timeframe(" not in body
    # the bare `loader.load(` call (not get_data/get_multi_timeframe_data) is gone
    assert "loader.load(" not in body


# --------------------------------------------------------------------------
# ISC-4: the compute core runs the REAL backtester + apex end-to-end
# --------------------------------------------------------------------------

def _patch_registry(monkeypatch, strategy):
    monkeypatch.setitem(
        __import__("src.strategies", fromlist=["STRATEGY_REGISTRY"]).STRATEGY_REGISTRY,
        "fake_strat",
        strategy,
    )


def test_run_reeval_backtest_produces_real_metrics(monkeypatch):
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    loader = _FakeLoader(_climbing_1m_frame())

    out = wr.run_reeval_backtest(
        strategy_type_id="fake_strat",
        instrument_id="MCL.v.0",
        params={"tp_ticks": 40, "sl_ticks": 20, "_reeval_winner_mode": "eval"},
        base_timeframe="1m",
        contract_size=1.0,
        loader=loader,
    )

    # No swallowed error — every real import resolved and the pipeline ran.
    assert "error" not in out, out
    for k in (
        "net_profit", "sharpe_ratio", "max_drawdown", "win_rate", "profit_factor",
        "total_trades", "apex_score", "p1_pass_rate", "p2_pass_rate", "p3_pass_rate",
        "apex_simulation_cost_version", "apex_evaluation_error",
    ):
        assert k in out, f"missing metric {k}"
    # The climb should have produced at least one closed trade with a real P&L.
    assert out["total_trades"] >= 1
    assert isinstance(out["net_profit"], float)
    # apex pass rates are real floats in [0, 1]
    for k in ("p1_pass_rate", "p2_pass_rate", "p3_pass_rate"):
        assert 0.0 <= out[k] <= 1.0
    assert out["apex_simulation_cost_version"] == "net-profit-no-second-charge/v2"
    assert out["apex_evaluation_error"] is None


def test_run_reeval_requires_explicit_mode(monkeypatch):
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    out = wr.run_reeval_backtest(
        "fake_strat", "MCL.v.0", {}, "1m", 1.0,
        loader=_FakeLoader(_climbing_1m_frame()),
    )
    assert "error" in out
    assert "winner_mode" in out["error"]


def test_pa_reeval_never_falls_back_to_legacy_score(monkeypatch):
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    import src.core.apex as apex

    monkeypatch.setattr(
        apex,
        "evaluate_strategy_v5",
        lambda *args, **kwargs: {
            "eval": {}, "pa": {"pa_economic_score_90d": None}, "market_edge": {},
        },
    )
    out = wr.run_reeval_backtest(
        "fake_strat", "MCL.v.0",
        {"_reeval_winner_mode": "pa"}, "1m", 1.0,
        loader=_FakeLoader(_climbing_1m_frame()),
    )
    assert out["apex_score"] == 0.0
    assert out["comparison_eligible"] is False
    assert "corrected PA cash lifecycle" in out["apex_evaluation_error"]


def test_run_reeval_declares_fresh_backtest_as_one_contract(monkeypatch):
    """A winner target size must not masquerade as the artifact's source size."""
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    loader = _FakeLoader(_climbing_1m_frame())
    captured = {}

    import src.core.apex as apex

    def _capture(_trades, _instrument, base_contracts, **_kwargs):
        captured["base_contracts"] = base_contracts
        return {
            "eval": {"pass_rate_90d": 0.0, "avg_days_to_pass": 30.0},
            "pa": {},
            "market_edge": {},
        }

    monkeypatch.setattr(apex, "evaluate_strategy_v5", _capture)
    out = wr.run_reeval_backtest(
        "fake_strat", "MCL.v.0",
        {"tp_ticks": 40, "sl_ticks": 20, "_reeval_winner_mode": "eval"},
        "1m", 0.1, loader=loader,
    )

    assert "error" not in out
    assert captured["base_contracts"] == 1.0


def test_unknown_instrument_is_a_real_error_not_es_default(monkeypatch):
    _patch_registry(monkeypatch, _FakeStrategy())
    loader = _FakeLoader(_climbing_1m_frame())
    out = wr.run_reeval_backtest(
        "fake_strat", "ZZZ.v.0", {"_reeval_winner_mode": "eval"}, "1m", 1.0, loader=loader
    )
    assert "error" in out
    assert "instrument config" in out["error"].lower()


def test_unregistered_strategy_is_a_real_error():
    out = wr.run_reeval_backtest(
        "nope_not_registered", "MCL.v.0",
        {"_reeval_winner_mode": "eval"}, "1m", 1.0
    )
    assert "error" in out
    assert "not registered" in out["error"]


# --------------------------------------------------------------------------
# ISC-5: run_daily_reeval surfaces per-winner failures (silent-failure guard)
# --------------------------------------------------------------------------

class _Row:
    def __init__(self, _id):
        self.id = _id


class _CtxDB:
    """Context-manager DB whose winners query returns fixed ids."""

    def __init__(self, ids):
        self._ids = ids

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        class _R:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self_inner):
                return [_Row(i) for i in self._ids]

        return _R([_Row(i) for i in self._ids])


class _Settings:
    ralph_degradation_auto_disable = False
    ralph_hard_degradation_require_persistence = True


def _run_daily(monkeypatch, ids, per_winner):
    monkeypatch.setattr(wr, "_get_db", lambda: _CtxDB(ids))

    async def _fake_reeval(wid, settings=None):
        return per_winner(wid)

    monkeypatch.setattr(wr, "reeval_winner", _fake_reeval)
    sent = []
    monkeypatch.setattr(
        wr, "send_telegram", lambda msg, no_tel=False: sent.append(msg)
    )
    # live_feedback import happens inside a try; stub it so the test is hermetic.
    fake_lf = ModuleType("src.jobs.live_feedback")
    fake_lf.apply_live_feedback = lambda: {"applied": 0, "skipped_unmapped": 0}
    monkeypatch.setitem(sys.modules, "src.jobs.live_feedback", fake_lf)
    summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))
    return summary, sent


def test_all_winners_erroring_is_surfaced_and_alerted(monkeypatch):
    # The exact #865 signature: every winner returns a swallowed error dict.
    summary, sent = _run_daily(
        monkeypatch, ["w1", "w2", "w3"],
        lambda wid: {"error": "Data load failed: boom"},
    )
    assert summary["total"] == 3
    assert summary["evaluated"] == 0
    assert summary["eval_errors"] == 3
    assert set(summary["eval_error_ids"]) == {"w1", "w2", "w3"}
    # A total wipeout must alert loudly — never silent again.
    assert any("ALL" in m and "failed to re-evaluate" in m for m in sent)


def test_partial_errors_do_not_zero_the_run(monkeypatch):
    def per_winner(wid):
        if wid == "bad":
            return {"error": "Backtest failed: kaboom"}
        return {
            "current": {}, "original": {}, "was_degraded_before": False,
            "degradation": {"is_degraded": False, "reasons": [], "metrics": {}},
            "hard_degradation": {"is_hard": False, "reasons": [], "metrics": {}},
        }

    summary, sent = _run_daily(monkeypatch, ["ok1", "bad", "ok2"], per_winner)
    assert summary["evaluated"] == 2
    assert summary["eval_errors"] == 1
    assert summary["eval_error_ids"] == ["bad"]
    # Not a total wipeout → no ALL-failed alarm.
    assert not any("ALL" in m and "failed to re-evaluate" in m for m in sent)


def test_a_raising_winner_is_isolated(monkeypatch):
    def per_winner(wid):
        if wid == "raiser":
            raise RuntimeError("unexpected explosion")
        return {
            "degradation": {"is_degraded": False, "reasons": []},
            "hard_degradation": {"is_hard": False, "reasons": []},
            "was_degraded_before": False,
        }

    summary, _sent = _run_daily(monkeypatch, ["ok", "raiser"], per_winner)
    # The raise is caught → counted as an eval error, not a crash of the run.
    assert summary["evaluated"] == 1
    assert summary["eval_errors"] == 1
    assert summary["eval_error_ids"] == ["raiser"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
