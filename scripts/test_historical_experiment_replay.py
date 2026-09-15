from types import SimpleNamespace

import pandas as pd
import discovery_historical_experiment as runner


class FakeStrategy:
    def __init__(self, required):
        self.required_timeframes = required
        self.seen = None

    def generate_signals(self, data, params):
        self.seen = data
        index = data["5m"].index if "5m" in data else data["1m"].index
        return pd.DataFrame({"signal": [True] * len(index)}, index=index)


class FakeBacktester:
    last_run = None

    def __init__(self, config):
        self.equity_path_contract = SimpleNamespace()

    def run(self, frame, signals, **kwargs):
        FakeBacktester.last_run = (frame, signals, kwargs)
        return pd.DataFrame()


def _setup(monkeypatch, strategy):
    monkeypatch.setattr(runner, "get_strategy", lambda _: strategy)
    monkeypatch.setattr(runner, "purchased_apex_50k_contracts", lambda *a, **k: (SimpleNamespace(session_calendar_id="apex"), None))
    monkeypatch.setattr(runner, "build_instrument_backtest_config", lambda *a, **k: {})
    monkeypatch.setattr(runner, "VectorizedBacktester", FakeBacktester)
    monkeypatch.setattr(runner, "_transaction_costs_for_eval", lambda _: None)


def _row(tf):
    return {"instrument_id": "NQ.v.0", "strategy_type_id": "fake", "parameters": {"base_timeframe": tf}}


def _bars(index):
    return pd.DataFrame({"Open": 1., "High": 1., "Low": 1., "Close": 1., "Volume": 1.}, index=index)


def test_replay_non_mtf_5m_aligns_to_1m_and_forwards_offset(monkeypatch):
    strategy = FakeStrategy(["1m"])
    _setup(monkeypatch, strategy)
    index = pd.date_range("2026-01-01", periods=15, freq="min", tz="UTC")
    runner.replay(_row("5m"), _bars(index))
    frame, signals, kwargs = FakeBacktester.last_run
    assert isinstance(strategy.seen, dict)
    assert set(strategy.seen) == {"1m", "5m"}
    assert frame.index.equals(index)
    assert signals.index.equals(index)
    assert not signals.iloc[:5, 0].any()
    assert bool(signals.iloc[5, 0])
    assert kwargs["entry_offset_bars"] == 0


def test_replay_trend_mtf_uses_declared_1m_15m_and_causal_alignment(monkeypatch):
    strategy = FakeStrategy(["1m", "15m"])
    _setup(monkeypatch, strategy)
    index = pd.date_range("2026-01-01", periods=30, freq="min", tz="UTC")
    runner.replay(_row("5m"), _bars(index))
    frame, signals, kwargs = FakeBacktester.last_run
    assert set(strategy.seen) == {"1m", "15m"}
    assert signals.index.equals(index)
    assert frame.index.equals(index)
    assert kwargs["entry_offset_bars"] == 1
