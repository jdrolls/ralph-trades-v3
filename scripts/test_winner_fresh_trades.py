"""Pure payload tests for the #1013 fresh-winner-trades producer."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime
from pathlib import Path

import pandas as pd

try:
    import pytest
except ModuleNotFoundError:
    pytest = None


def _shim_key(key: str) -> bool:
    return (
        key == "sqlalchemy"
        or key.startswith("sqlalchemy.")
        or key == "requests"
        or key == "src"
        or key.startswith("src.")
        or key == "refresh_winner_scores"
    )


def _restore_sys_modules():
    """Restore the engine-import shims after each test."""
    before = {key: sys.modules[key] for key in list(sys.modules) if _shim_key(key)}
    try:
        yield
    finally:
        for key in [key for key in list(sys.modules) if _shim_key(key)]:
            sys.modules.pop(key, None)
        sys.modules.update(before)


if pytest is not None:
    _restore_sys_modules = pytest.fixture(autouse=True)(_restore_sys_modules)


def install_import_shims() -> None:
    """Install the module-load symbols refresh_winner_scores requires."""
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    sys.modules["sqlalchemy"] = sqlalchemy

    requests = types.ModuleType("requests")
    requests.post = lambda *args, **kwargs: None
    sys.modules["requests"] = requests

    src = types.ModuleType("src")
    src.__path__ = []
    sys.modules["src"] = src

    database = types.ModuleType("src.database")
    database.__path__ = []
    sys.modules["src.database"] = database
    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None
    connection.sync_engine = types.SimpleNamespace(dispose=lambda: None)
    sys.modules["src.database.connection"] = connection

    data = types.ModuleType("src.data")
    data.__path__ = []
    sys.modules["src.data"] = data
    loader = types.ModuleType("src.data.loader")
    loader.DataLoader = type("DataLoader", (), {})
    sys.modules["src.data.loader"] = loader

    strategies = types.ModuleType("src.strategies")
    strategies.get_strategy = lambda strategy_type_id: None
    sys.modules["src.strategies"] = strategies

    backtest = types.ModuleType("src.backtest")
    backtest.__path__ = []
    sys.modules["src.backtest"] = backtest
    vectorized = types.ModuleType("src.backtest.vectorized")
    vectorized.VectorizedBacktester = type("VectorizedBacktester", (), {})
    sys.modules["src.backtest.vectorized"] = vectorized

    core = types.ModuleType("src.core")
    core.__path__ = []
    sys.modules["src.core"] = core
    apex = types.ModuleType("src.core.apex")
    apex.ApexPhaseSimulator = type("ApexPhaseSimulator", (), {"INSTRUMENT_CONFIG": {}})
    sys.modules["src.core.apex"] = apex

    live = types.ModuleType("src.live")
    live.__path__ = []
    sys.modules["src.live"] = live
    session = types.ModuleType("src.live.session")
    session.get_session_config = lambda *args, **kwargs: None
    sys.modules["src.live.session"] = session


def import_refresh_module():
    """Import refresh_winner_scores after its engine dependencies are shimmed."""
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("refresh_winner_scores", None)
    return importlib.import_module("refresh_winner_scores")


def build_payload(trades_df, fresh_data_end, window_days: int = 30) -> dict:
    return import_refresh_module().build_fresh_trades_payload(
        trades_df, fresh_data_end, window_days=window_days
    )


def test_windows_to_trailing_30d_by_latest_exit():
    df = pd.DataFrame({
        "EntryTime": pd.to_datetime(["2026-01-01", "2026-01-25", "2026-02-10", "2026-02-28"]),
        "ExitTime": pd.to_datetime(["2026-01-02", "2026-01-26", "2026-02-11", "2026-03-01"]),
        "Direction": ["Long", "Short", "Long", "Short"],
        "EntryPrice": [100, 101, 102, 103],
        "ExitPrice": [101, 100, 103, 102],
        "ExitReason": ["TP", "SL", "TP", "SL"],
        "Profit": [10, -10, 20, -20],
    })

    payload = build_payload(df, datetime(2026, 3, 2), window_days=30)

    assert [trade["Profit"] for trade in payload["trades"]] == [20.0, -20.0]
    assert payload["data_start"] == pd.Timestamp("2026-02-10")


def test_record_shape_and_types():
    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01T09:30:00")],
        "ExitTime": [pd.Timestamp("2026-03-01T10:15:00")],
        "Direction": ["Long"],
        "EntryPrice": [100],
        "ExitPrice": [101],
        "ExitReason": ["TP"],
        "Profit": [12],
    })

    record = build_payload(df, datetime(2026, 3, 2))["trades"][0]

    assert set(record) == {
        "EntryTime", "ExitTime", "CloseTime", "Direction", "EntryPrice",
        "ExitPrice", "ExitReason", "Profit",
    }
    assert all(isinstance(record[key], str) for key in ("EntryTime", "ExitTime", "CloseTime"))
    assert all(type(record[key]) is float for key in ("EntryPrice", "ExitPrice", "Profit"))
    assert record["CloseTime"] == record["ExitTime"]

    missing = build_payload(pd.DataFrame({
        "EntryTime": [pd.NaT],
        "ExitTime": [pd.Timestamp("2026-03-02T10:15:00")],
        "Direction": [None],
        "EntryPrice": [float("nan")],
        "ExitPrice": [float("nan")],
        "ExitReason": [None],
        "Profit": [float("nan")],
    }), datetime(2026, 3, 3))["trades"][0]
    assert missing["EntryTime"] is None
    assert missing["ExitTime"] == missing["CloseTime"]
    assert all(missing[key] is None for key in (
        "Direction", "EntryPrice", "ExitPrice", "ExitReason", "Profit",
    ))


def test_profit_passthrough():
    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01")],
        "ExitTime": [pd.Timestamp("2026-03-02")],
        "Direction": ["Long"],
        "EntryPrice": [100.0],
        "ExitPrice": [101.0],
        "ExitReason": ["TP"],
        "Profit": [123.45],
    })

    assert build_payload(df, datetime(2026, 3, 3))["trades"][0]["Profit"] == 123.45


def test_non_finite_floats_are_none_and_payload_is_json_safe():
    # inf/-inf survive pd.notna (they are not NaN); without the finite-guard they would
    # serialize to an `Infinity` token and break CAST(:trades AS jsonb) at the upsert (#1013).
    import json

    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01")],
        "ExitTime": [pd.Timestamp("2026-03-02")],
        "Direction": ["Long"],
        "EntryPrice": [float("inf")],
        "ExitPrice": [float("-inf")],
        "ExitReason": ["TP"],
        "Profit": [float("inf")],
    })

    record = build_payload(df, datetime(2026, 3, 3))["trades"][0]
    assert record["EntryPrice"] is None
    assert record["ExitPrice"] is None
    assert record["Profit"] is None
    # allow_nan=False rejects any Infinity/NaN token — proves the payload is valid jsonb input.
    json.dumps(build_payload(df, datetime(2026, 3, 3))["trades"], allow_nan=False)


def test_empty_df_returns_empty():
    fresh_data_end = datetime(2026, 3, 3)
    expected = {
        "trades": [],
        "data_start": None,
        "data_end": fresh_data_end,
        "window_days": 14,
    }

    assert build_payload(None, fresh_data_end, window_days=14) == expected
    assert build_payload(pd.DataFrame(), fresh_data_end, window_days=14) == expected


if __name__ == "__main__":
    tests = [
        test_windows_to_trailing_30d_by_latest_exit,
        test_record_shape_and_types,
        test_profit_passthrough,
        test_non_finite_floats_are_none_and_payload_is_json_safe,
        test_empty_df_returns_empty,
    ]
    failures = 0
    for test_fn in tests:
        try:
            test_fn()
            print(f"PASS {test_fn.__name__}")
        except Exception as exc:
            failures += 1
            print(f"FAIL {test_fn.__name__}: {exc}")
    if failures:
        raise SystemExit(failures)
    print(f"PASS {len(tests)}/{len(tests)} tests")
