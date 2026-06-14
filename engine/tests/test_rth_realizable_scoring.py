import sys
import os
import types as _types

# --- sibling-pollution immunity (graduated FixIssue gotcha) ---
# Sibling tests (e.g. test_bar_export_alert) replace pandas/numpy/sqlalchemy AND src.* in
# sys.modules with MagicMocks at import time; pytest imports ALL test modules during collection,
# so those mocks are cached by the time this module imports. Set sys.path, then drop every
# MagicMock-contaminated entry for the modules we depend on (real modules are KEPT) so the imports
# below resolve to the REAL source — making this test order-independent. Without dropping the
# mocked `src.live.session`, `SessionConfig` would be a MagicMock and `can_enter()` a mock value.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ENGINE = os.path.join(_HERE, "..")
_SCRIPTS = os.path.join(_HERE, "..", "..", "scripts")
for _path in (_SCRIPTS, _ENGINE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

for _prefix in ("numpy", "pandas", "sqlalchemy", "src", "refresh_winner_scores"):
    for _k in [k for k in list(sys.modules) if k == _prefix or k.startswith(_prefix + ".")]:
        if not isinstance(sys.modules[_k], _types.ModuleType):  # MagicMock, not a real module
            del sys.modules[_k]

import numpy  # noqa: F401  (real)
import pandas as pd  # real

from datetime import time

import pytest

from src.live.session import SessionConfig  # real (mock dropped above)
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


def test_off_session_excludes_cutoff_and_weekend():
    # Mirrors the live can_enter gate's edges: the last-5-min cutoff and the Mon-Fri day gate.
    df = _trades([
        ("2026-06-08 19:54:00", 11.0),   # 15:54 ET Mon -> inside (before 15:55 cutoff)
        ("2026-06-08 19:55:00", 99.0),   # 15:55 ET Mon -> AT cutoff, excluded (no_new_entries=5)
        ("2026-06-07 15:00:00", 77.0),   # Sunday -> excluded (RTH is Mon-Fri)
        ("2026-06-08 02:00:00", 50.0),   # 22:00 ET Sun (overnight) -> excluded
    ])
    rth = compute_rth_aggregates(df, _RTH)
    assert rth["rth_total_trades"] == 1
    assert rth["rth_net_profit"] == pytest.approx(11.0)


def test_all_overnight_realizes_zero():
    # All entries off-session -> RTH slice empty -> a genuine $0 live-realizable (0.0, not None).
    df = _trades([
        ("2026-06-08 02:00:00", 400.0),
        ("2026-06-08 04:00:00", 300.0),
    ])
    rth = compute_rth_aggregates(df, _RTH)
    assert rth["rth_total_trades"] == 0
    assert rth["rth_net_profit"] == 0.0
    assert rth["rth_score"] == 0.0


def test_entry_to_et_winter_is_est():
    # January -> EST (UTC-5): 14:30 UTC = 09:30 ET. Locks the DST-aware conversion.
    result = _entry_to_et(pd.Timestamp("2026-01-12 14:30:00"))  # Monday
    assert result.hour == 9
    assert str(result.tzinfo) == "America/New_York"


def test_rth_slice_score_positive_on_ge10_trades():
    # >=10 in-session trades with a drawdown -> the proxy score path runs (not the <10 floor=0.0).
    from refresh_winner_scores import compute_proxy_score
    rows = [(f"2026-06-08 1{4 + (i % 2)}:{(i * 3) % 60:02d}:00", 100.0 if i % 3 else -40.0)
            for i in range(12)]
    df = _trades(rows)
    rth = compute_rth_aggregates(df, _RTH)
    net = float(df["Profit"].sum())
    cumsum = df["Profit"].cumsum()
    max_dd = float((cumsum.cummax() - cumsum).max())
    assert rth["rth_total_trades"] == 12
    assert rth["rth_score"] == pytest.approx(compute_proxy_score(net, max_dd, 12))
    assert rth["rth_score"] > 0.0


def test_compute_winner_scores_threads_rth_and_ratio_guard(monkeypatch):
    # Orchestration wiring: rth_* must thread fresh->result and forward->rth_forward_score, and
    # rth_net_ratio must be NULL when the 24/5 net is not strictly positive (F1).
    import refresh_winner_scores as rws
    from datetime import datetime

    def _fake(stype, instrument, params, data_start=None, data_end=None):
        return {
            "total_trades": 20, "net_profit": 200.0, "win_rate": 0.6, "profit_factor": 1.8,
            "max_drawdown": 50.0, "avg_trade": 10.0, "data_start": None, "data_end": None,
            "data_days": 30, "rth_net_profit": 100.0, "rth_total_trades": 12, "rth_score": 42.0,
        }
    monkeypatch.setattr(rws, "run_backtest_on_window", _fake)
    winner = {"id": "w1", "strategy_type_id": "donchian", "instrument_id": "MNQ.v.0",
              "parameters": {}, "created_at": datetime(2026, 1, 1), "apex_potential_score": 50.0}

    res = rws.compute_winner_scores(winner, "manual", datetime(2026, 6, 8))
    assert res["rth_realizable_net"] == 100.0
    assert res["rth_fresh_score"] == 42.0
    assert res["rth_forward_score"] == 42.0
    assert res["rth_total_trades"] == 12
    assert res["rth_net_ratio"] == pytest.approx(0.5)   # 100 / 200

    def _fake_neg(stype, instrument, params, data_start=None, data_end=None):
        d = _fake(stype, instrument, params, data_start, data_end)
        d["net_profit"] = -200.0          # 24/5 loss -> ratio must be NULL, not -0.5
        return d
    monkeypatch.setattr(rws, "run_backtest_on_window", _fake_neg)
    res2 = rws.compute_winner_scores(winner, "manual", datetime(2026, 6, 8))
    assert res2["rth_net_ratio"] is None
    assert res2["rth_realizable_net"] == 100.0
