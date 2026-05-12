import importlib.util
from pathlib import Path

import pandas as pd

MODULE_PATH = Path(__file__).resolve().parents[1] / "daily_live_vs_backtest.py"
spec = importlib.util.spec_from_file_location("daily_live_vs_backtest_under_test", MODULE_PATH)
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)


class SingleTfStrategy:
    required_timeframes = ["1m"]

    def __init__(self, entry_index):
        self.entry_index = entry_index

    def generate_signals(self, data, params):
        signals = pd.DataFrame(False, index=data.index, columns=["entry_long", "entry_short"])
        for ts in self.entry_index:
            if ts not in signals.index:
                signals.loc[ts, ["entry_long", "entry_short"]] = [True, False]
            else:
                signals.loc[ts, "entry_long"] = True
        return signals.sort_index()


class EmptySignalStrategy:
    required_timeframes = ["1m"]

    def generate_signals(self, data, params):
        return pd.DataFrame(False, index=data.index, columns=["entry_long", "entry_short"])


class RaisingStrategy:
    required_timeframes = ["1m"]

    def generate_signals(self, data, params):
        raise RuntimeError("boom")


class MissingEntryColumnsStrategy:
    required_timeframes = ["1m"]

    def generate_signals(self, data, params):
        return pd.DataFrame(index=data.index, columns=["exit_long", "exit_short"])


class ExplicitIndexStrategy:
    required_timeframes = ["1m"]

    def __init__(self, index, entry_positions=(0,)):
        self.index = index
        self.entry_positions = entry_positions

    def generate_signals(self, data, params):
        signals = pd.DataFrame(False, index=self.index, columns=["entry_long", "entry_short"])
        for pos in self.entry_positions:
            signals.iloc[pos, signals.columns.get_loc("entry_long")] = True
        return signals


class MultiTfStrategy:
    required_timeframes = ["1m", "15m"]

    def generate_signals(self, data, params):
        signals = pd.DataFrame(False, index=data["1m"].index, columns=["entry_long", "entry_short"])
        signals.loc[signals.index[0], "entry_long"] = True
        return signals


class FakeLoader:
    one_minute_index = pd.date_range("2026-05-12 14:30", periods=60, freq="1min", tz="UTC")

    def get_data(self, symbol):
        return pd.DataFrame(
            {"open": 1, "high": 1, "low": 1, "close": 1, "volume": 1},
            index=self.one_minute_index,
        )

    def get_multi_timeframe_data(self, symbol, timeframes):
        df_1m = self.get_data(symbol)
        data = {"1m": df_1m}
        if "5m" in timeframes:
            data["5m"] = df_1m.resample("5min").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
            ).dropna()
        if "15m" in timeframes:
            data["15m"] = df_1m.resample("15min").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
            ).dropna()
        return data


def patch_deps(monkeypatch, strategy):
    monkeypatch.setattr(daily, "DataLoader", FakeLoader)
    monkeypatch.setattr(daily, "get_strategy", lambda strategy_id: strategy)


def test_single_tf_5m_maps_to_one_minute_timeline(monkeypatch):
    patch_deps(monkeypatch, SingleTfStrategy([FakeLoader.one_minute_index[5]]))

    result = daily.check_signal_alignment("orb", {"base_timeframe": "5m"}, "ES.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None
    assert result["signal_len"] < result["data_len"]


def test_single_tf_15m_maps_to_one_minute_timeline(monkeypatch):
    patch_deps(monkeypatch, SingleTfStrategy([FakeLoader.one_minute_index[15]]))

    result = daily.check_signal_alignment("orb", {"base_timeframe": "15m"}, "NQ.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None
    assert result["signal_len"] < result["data_len"]


def test_single_tf_1m_still_aligns(monkeypatch):
    patch_deps(monkeypatch, SingleTfStrategy([FakeLoader.one_minute_index[3]]))

    result = daily.check_signal_alignment("orb", {"base_timeframe": "1m"}, "MES.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None
    assert result["signal_len"] == result["data_len"]


def test_unmappable_entry_timestamp_still_fails(monkeypatch):
    unmappable_index = pd.DatetimeIndex([pd.Timestamp("2026-05-12 14:30:30", tz="UTC")])
    patch_deps(monkeypatch, ExplicitIndexStrategy(unmappable_index))

    result = daily.check_signal_alignment("orb", {"base_timeframe": "5m"}, "ES.v.0")

    assert result["aligned"] is False
    assert result["issue_type"] == "misalignment"
    assert "Signal timestamps not present on 1m timeline" in result["issue"]


def test_empty_signals_do_not_create_false_misalignment(monkeypatch):
    patch_deps(monkeypatch, EmptySignalStrategy())

    result = daily.check_signal_alignment("orb", {"base_timeframe": "15m"}, "ES.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None


def test_timezone_aware_signal_maps_to_naive_one_minute_timeline(monkeypatch):
    class NaiveLoader(FakeLoader):
        one_minute_index = pd.date_range("2026-05-12 14:30", periods=60, freq="1min")

    aware_signal_index = pd.date_range("2026-05-12 14:30", periods=4, freq="15min", tz="UTC")
    monkeypatch.setattr(daily, "DataLoader", NaiveLoader)
    monkeypatch.setattr(
        daily,
        "get_strategy",
        lambda strategy_id: ExplicitIndexStrategy(aware_signal_index, entry_positions=(1,)),
    )

    result = daily.check_signal_alignment("orb", {"base_timeframe": "15m"}, "ES.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None


def test_signal_generation_exception_is_explicit_error(monkeypatch):
    patch_deps(monkeypatch, RaisingStrategy())

    result = daily.check_signal_alignment("orb", {"base_timeframe": "15m"}, "ES.v.0")

    assert result["aligned"] is False
    assert result["issue_type"] == "check_error"
    assert "boom" in result["issue"]


def test_missing_entry_columns_is_check_error_not_misalignment(monkeypatch):
    patch_deps(monkeypatch, MissingEntryColumnsStrategy())

    result = daily.check_signal_alignment("orb", {"base_timeframe": "5m"}, "ES.v.0")

    assert result["aligned"] is False
    assert result["issue_type"] == "check_error"
    assert "missing entry columns" in result["issue"]


def test_empty_one_minute_data_is_explicit_skip(monkeypatch):
    class EmptyLoader(FakeLoader):
        def get_data(self, symbol):
            return pd.DataFrame()

        def get_multi_timeframe_data(self, symbol, timeframes):
            return {"1m": pd.DataFrame(), "5m": pd.DataFrame()}

    monkeypatch.setattr(daily, "DataLoader", EmptyLoader)
    monkeypatch.setattr(daily, "get_strategy", lambda strategy_id: EmptySignalStrategy())

    result = daily.check_signal_alignment("orb", {"base_timeframe": "5m"}, "ES.v.0")

    assert result["aligned"] is True
    assert result["issue_type"] == "skipped"
    assert "No 1m data" in result["issue"]


def test_evaluate_strategy_does_not_label_check_errors_as_misalignment():
    source = MODULE_PATH.read_text()

    assert 'SIGNAL CHECK ERROR' in source
    assert 'SIGNAL MISALIGNMENT: {alignment' in source


def test_multi_timeframe_strategy_still_uses_mtf_data(monkeypatch):
    patch_deps(monkeypatch, MultiTfStrategy())

    result = daily.check_signal_alignment("trend_mtf", {"base_timeframe": "1m"}, "ES.v.0")

    assert result["aligned"] is True
    assert result["issue"] is None
    assert result["signal_len"] == result["data_len"]
