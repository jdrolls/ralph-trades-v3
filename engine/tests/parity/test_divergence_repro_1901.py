"""#1901 part A — differential replay repro: live re-enters on signals the backtest cannot take.

STATUS: FAILING BY DESIGN until routed. Per the #1901 brief this is reported, not
xfailed and not fixed here (the fix belongs in ``StrategyExecutor.generate_signal``).

Repro: ``bash scripts/run_parity_suite.sh`` (or run this file alone with pytest).

Divergence D1 — exit-bar re-entry.
  ``run_backtest_equity_path_numba`` tests exits on bar i and, after an exit,
  resumes entry scanning at bar i+1: a signal on the bar where the position
  exited is never an entry.  Live, a bracket leg fills intrabar, the reconciler
  books the seat flat, and at that bar's close ``generate_signal`` evaluates the
  same bar as an unseen bar and enters at market on the next bar.

Divergence D2 — in-position signal catch-up.
  While a position is open ``generate_signal`` returns before advancing
  ``_last_evaluated_bar_time``.  After the exit, every bar since the entry is
  "unseen", the lookback widens to up to 30 bars, and the newest actionable bar
  formed WHILE the position was open is entered at market (only the #837
  adverse-move gate and the 30-minute age ceiling can refuse it).  The backtest
  ignores signals that occur while it holds a position.
"""
from __future__ import annotations

import pytest

from tests.parity import harness as H
from tests.parity.cases import Case, replay


def _mr_case() -> Case:
    df = H.synthetic_bars(
        "2026-10-05 12:00", "2026-10-07 21:00", seed=7, start_price=20000.0,
        tick_size=0.25, vol_ticks=6,
        regimes=[("2026-10-05 12:00", 0, 1.0), ("2026-10-06 14:00", 1.5, 1.0),
                 ("2026-10-06 16:00", -1.5, 1.2)],
    )
    return Case(
        "mr-NQ-1m-RTH", "mr", "NQ.v.0",
        {"window": 20, "dev": 2.0, "rsi_period": 14, "rsi_upper": 70, "rsi_lower": 30,
         "tp_ticks": 40, "sl_ticks": 20, "base_timeframe": "1m"},
        df,
    )


@pytest.mark.asyncio
async def test_live_never_enters_on_a_signal_bar_at_or_before_the_previous_exit(monkeypatch):
    bt, result, _diffs = await replay(_mr_case(), monkeypatch)
    live = result.trades
    assert len(bt) >= 10 and len(live) >= 10, "fixture must trade"
    # The backtest property this asserts against, proven on the same fixture:
    bt_violations = [
        (p.exit_bar, t.entry_bar) for p, t in zip(bt, bt[1:])
        if t.entry_bar - __import__("pandas").Timedelta(minutes=1) <= p.exit_bar
    ]
    assert bt_violations == []
    violations = [
        f"prev {p.entry_bar}->{p.exit_bar} ({p.exit_reason}) | next signal_bar={t.signal_bar} entry={t.entry_bar}"
        for p, t in zip(live, live[1:])
        if t.signal_bar is not None and p.exit_bar is not None and t.signal_bar <= p.exit_bar
    ]
    assert violations == [], (
        f"#1901 D1/D2: {len(violations)} live entries acted on a signal bar at/before the "
        f"previous exit bar (backtest: 0). First: " + "; ".join(violations[:3])
    )


@pytest.mark.asyncio
async def test_mr_replay_matches_backtest_trade_for_trade(monkeypatch):
    _bt, _result, diffs = await replay(_mr_case(), monkeypatch)
    assert diffs == [], f"{len(diffs)} differences; first 10:\n" + "\n".join(diffs[:10])
