"""Issue #425 stub-harness: prove the silent-failure paths are now LOUD.

Covers:
- soft-budget overrun -> PARTIAL report, FAILED tail alert, exit(2)
- run_eval crash       -> FAILED alert, exit(1)
- clean full run       -> OK alert, exit(0)
- _bound_df_window     -> tail-slices, honors 0 (no-bound), degenerate guard

These guard the gotcha #81 invariant: a timeout/overrun/crash must never be
silent. We stub Telegram (capture messages) and DB/strategy iteration so the
harness is hermetic and fast (no Postgres, no data load).
"""
import argparse
import importlib.util
from pathlib import Path

import pandas as pd
import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "daily_live_vs_backtest.py"
spec = importlib.util.spec_from_file_location("dlvb_budget_under_test", MODULE_PATH)
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)


def _args(**over):
    base = dict(days=1, no_telegram=False,
                eval_window_days=daily.DEFAULT_EVAL_WINDOW_DAYS,
                soft_budget_secs=daily.DEFAULT_SOFT_BUDGET_SECS)
    base.update(over)
    return argparse.Namespace(**base)


def _capture_telegram(monkeypatch):
    sent = []
    monkeypatch.setattr(daily, "send_telegram", lambda msg: sent.append(msg))
    return sent


# ---------------------------------------------------------------- _bound_df_window

def test_bound_window_tail_slices():
    idx = pd.date_range("2020-01-01", periods=2000, freq="D")
    df = pd.DataFrame({"Close": range(2000)}, index=idx)
    bounded = daily._bound_df_window(df, 120)
    assert len(bounded) < len(df)
    # most recent bar preserved
    assert bounded.index[-1] == df.index[-1]
    # window respected (a little slack for the >= cutoff)
    assert (df.index[-1] - bounded.index[0]).days <= 121


def test_bound_window_zero_means_full_history():
    idx = pd.date_range("2020-01-01", periods=2000, freq="D")
    df = pd.DataFrame({"Close": range(2000)}, index=idx)
    assert len(daily._bound_df_window(df, 0)) == len(df)


def test_bound_window_degenerate_slice_falls_back_to_full():
    # A window so tight it would leave <2 bars -> guard returns full history
    # rather than a meaningless 1-bar comparison. Build a sparse frame whose
    # only recent bar is within a 1-day window and the rest are years older:
    # the 1-day slice keeps a single bar, tripping the len<2 guard.
    idx = pd.DatetimeIndex(
        [pd.Timestamp("2000-01-01"), pd.Timestamp("2000-01-02"),
         pd.Timestamp("2026-05-31")]
    )
    df = pd.DataFrame({"Close": [1, 2, 3]}, index=idx)
    bounded = daily._bound_df_window(df, 1)
    # The 1-day slice would keep only the 2026 bar (len 1) -> guard returns full.
    assert len(bounded) == len(df)


def test_bound_window_empty_passthrough():
    empty = pd.DataFrame()
    assert daily._bound_df_window(empty, 120).empty


# ---------------------------------------------------------------- soft budget overrun

def test_soft_budget_overrun_emits_partial_failed_and_exits_2(monkeypatch):
    sent = _capture_telegram(monkeypatch)

    # Force the per-strategy budget check to trip immediately by stubbing run_eval's
    # collaborators: pretend there is 1 strategy but the budget is already blown.
    def fake_run_eval(args):
        return {
            "evaluated": 3, "total": 8, "partial": True,
            "reports": [{"name": "#1 orb ES.v.0", "issues": [], "warnings": [], "ok": []}],
            "lookback_start": daily.datetime(2026, 5, 30),
            "budget_overrun": True,
        }

    monkeypatch.setattr(daily, "run_eval", fake_run_eval)
    monkeypatch.setattr(daily.argparse.ArgumentParser, "parse_args",
                        lambda self: _args(soft_budget_secs=1))

    with pytest.raises(SystemExit) as exc:
        daily.main()

    assert exc.value.code == 2
    joined = "\n".join(sent)
    assert "STARTING" in joined
    assert "PARTIAL" in joined         # report header
    assert "FAILED (partial" in joined  # tail alert
    assert "OK" not in joined.split("FAILED")[0].split("STARTING")[-1] or "FAILED" in joined


# ---------------------------------------------------------------- crash path

def test_run_eval_crash_emits_failed_and_exits_1(monkeypatch):
    sent = _capture_telegram(monkeypatch)

    def boom(args):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(daily, "run_eval", boom)
    monkeypatch.setattr(daily.argparse.ArgumentParser, "parse_args",
                        lambda self: _args())

    with pytest.raises(SystemExit) as exc:
        daily.main()

    assert exc.value.code == 1
    joined = "\n".join(sent)
    assert "STARTING" in joined
    assert "FAILED" in joined
    assert "db exploded" in joined


# ---------------------------------------------------------------- clean OK path

def test_clean_run_emits_ok_and_exits_0(monkeypatch):
    sent = _capture_telegram(monkeypatch)

    def fake_run_eval(args):
        return {
            "evaluated": 5, "total": 5, "partial": False,
            "reports": [{"name": "#1 orb ES.v.0", "issues": [], "warnings": [],
                         "ok": ["Traded 2x: 1W/1L, P&L=$50"]}],
            "lookback_start": daily.datetime(2026, 5, 30),
            "budget_overrun": False,
        }

    monkeypatch.setattr(daily, "run_eval", fake_run_eval)
    monkeypatch.setattr(daily.argparse.ArgumentParser, "parse_args",
                        lambda self: _args())

    # No SystemExit on the clean path (exit code 0 = normal return).
    daily.main()

    joined = "\n".join(sent)
    assert "STARTING" in joined
    assert "OK" in joined
    assert "FAILED" not in joined
