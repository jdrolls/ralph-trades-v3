import sys
for _m in ("numpy", "pandas"):
    _mod = sys.modules.get(_m)
    if _mod is not None and not isinstance(_mod, type(sys)):  # MagicMock, not a real module
        for _k in [k for k in list(sys.modules) if k == _m or k.startswith(_m + ".")]:
            del sys.modules[_k]
import numpy  # noqa: F401  (real)
import pandas as pd  # real

import os
from datetime import time

import pytest


_mod = sys.modules.get("sqlalchemy")
if _mod is not None and not isinstance(_mod, type(sys)):
    for _k in [k for k in list(sys.modules) if k == "sqlalchemy" or k.startswith("sqlalchemy.")]:
        del sys.modules[_k]

_HERE = os.path.dirname(os.path.abspath(__file__))
_ENGINE = os.path.join(_HERE, "..")
_SCRIPTS = os.path.join(_HERE, "..", "..", "scripts")
for _path in (_ENGINE, _SCRIPTS):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from src.live.session import SessionConfig
from refresh_winner_scores import compute_rth_aggregates, _entry_to_et  # noqa


_RTH = SessionConfig(
    start_time=time(9, 30),
    end_time=time(16, 0),
    trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
)


def _trades(rows):
    return pd.DataFrame({
        "EntryTime": [pd.Timestamp(ts) for ts, _profit in rows],
        "Profit": [float(profit) for _ts, profit in rows],
    })


def test_overnight_heavy_rth_less_than_full():
    df = _trades([
        ("2026-06-08 02:00:00", 400.0),
        ("2026-06-08 03:00:00", 300.0),
        ("2026-06-08 06:00:00", 250.0),
        ("2026-06-08 15:00:00", 40.0),
        ("2026-06-08 18:00:00", 60.0),
    ])

    rth = compute_rth_aggregates(df, _RTH)
    full_net = float(df["Profit"].sum())

    assert rth["rth_net_profit"] < full_net
    assert rth["rth_total_trades"] < len(df)
    assert rth["rth_net_profit"] == pytest.approx(100.0)


def test_rth_only_equals_full():
    df = _trades([
        ("2026-06-08 14:30:00", 10.0),
        ("2026-06-08 15:00:00", -5.0),
        ("2026-06-08 18:00:00", 25.0),
        ("2026-06-08 19:00:00", 30.0),
        ("2026-06-08 19:30:00", 40.0),
    ])

    rth = compute_rth_aggregates(df, _RTH)
    full_net = float(df["Profit"].sum())

    assert rth["rth_total_trades"] == len(df)
    assert rth["rth_net_profit"] == pytest.approx(full_net)


def test_empty_df_safe():
    expected = {"rth_net_profit": None, "rth_total_trades": 0, "rth_score": None}

    assert compute_rth_aggregates(pd.DataFrame(), _RTH) == expected
    assert compute_rth_aggregates(pd.DataFrame({"Profit": [10.0]}), _RTH) == expected


def test_nat_entry_skipped():
    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-06-08 15:00:00"), pd.NaT],
        "Profit": [75.0, 500.0],
    })

    rth = compute_rth_aggregates(df, _RTH)

    assert rth["rth_total_trades"] == 1
    assert rth["rth_net_profit"] == pytest.approx(75.0)


def test_entry_to_et_naive_is_utc():
    result = _entry_to_et(pd.Timestamp("2026-06-08 14:30:00"))

    assert result.tzinfo is not None
    assert str(result.tzinfo) == "America/New_York"
    assert result.hour == 10
    assert _entry_to_et(None) is None
    assert _entry_to_et(pd.NaT) is None
