"""#1901 part A: differential replay across representative supported archetypes.

Each case replays a deterministic week of 1m bars through the selection-time
backtest (edge_validate.run_full_backtest) and the real live executor path, then
asserts trade-for-trade parity: entry bar, side, quantity, contract, order type,
timing mode, tick-rounded SL/TP prices, exit reason, exit bar, exit price.

Coverage (all `signal_close`, the only mode enabled in prod as of 2026-10-09):
  * orb 15m on NQ        — breakout, single-TF HTF (left-labelled live / right-labelled backtest)
  * mr 1m on NQ          — mean reversion, native 1m
  * donchian 5m on MNQ×2 — channel breakout, micro contract, multi-contract quantity
  * trend_mtf on NQ      — multi-timeframe (1m signals with a 15m HTF filter)
  * mr 1m on NQ @ contract_size 0.5 → MNQ×5 — fractional mini→micro translation (load_strategies)

Seat window is NY_EXT 07:00-17:00 ET, a prod session whose 16:59 ET flatten is the
backtester's forced session exit. RTH (09:30-16:00) seats flatten at 15:59 ET, which
the backtest does not model — that is open divergence D4 (test_divergences_open.py).
"""
from __future__ import annotations

import collections

import pytest

from tests.parity.cases import (
    DONCHIAN_5M, MR_1M, NY_EXT, ORB_15M, TREND_MTF, Case, assert_parity, replay, week_bars,
)

ARCHETYPES = {
    "orb-15m-NQ": dict(strategy_type="orb", instrument_id="NQ.v.0", params=ORB_15M, min_trades=20),
    "mr-1m-NQ": dict(strategy_type="mr", instrument_id="NQ.v.0", params=MR_1M, min_trades=40),
    "donchian-5m-MNQx2": dict(strategy_type="donchian", instrument_id="MNQ.v.0", params=DONCHIAN_5M,
                              contract_size=2, expected_qty=2, expected_contract_prefix="MNQ", min_trades=20),
    "trend_mtf-NQ": dict(strategy_type="trend_mtf", instrument_id="NQ.v.0", params=TREND_MTF, min_trades=10),
    "mr-1m-NQ-half-to-MNQx5": dict(strategy_type="mr", instrument_id="NQ.v.0", params=MR_1M, contract_size=0.5,
                                   expected_qty=5, expected_contract_prefix="MNQ", min_trades=40),
}


@pytest.mark.parametrize("name", list(ARCHETYPES))
@pytest.mark.asyncio
async def test_archetype_replay_matches_backtest(name, monkeypatch):
    kw = dict(ARCHETYPES[name])
    min_trades = kw.pop("min_trades")
    case = Case(name, df_1m=week_bars(), warmup_bars=900, session_start=NY_EXT[0], session_end=NY_EXT[1], **kw)
    bt, result, diffs = await replay(case, monkeypatch)
    assert_parity(bt, result, diffs, min_trades=min_trades)
    # The replay must exercise both bracket legs, not just one exit path.
    reasons = collections.Counter(t.exit_reason for t in bt)
    assert reasons["SL"] > 0 and reasons["TP"] > 0, reasons
    # No live-only gate fired on a healthy replay (faithful mode, no DLL/caps/cooldown).
    blocked = collections.Counter(o.blocked for _, o in result.ticks if o.blocked)
    assert set(blocked) <= {"session"}, blocked


@pytest.mark.asyncio
async def test_mini_translation_scales_dollars_not_prices(monkeypatch):
    """NQ x0.5 → MNQ x5: same tick prices as the backtest; P&L = 0.5 × NQ P&L."""
    case = Case("mini", "mr", "NQ.v.0", MR_1M, week_bars(), warmup_bars=900, contract_size=0.5,
                expected_qty=5, expected_contract_prefix="MNQ", session_start=NY_EXT[0], session_end=NY_EXT[1])
    bt, result, diffs = await replay(case, monkeypatch)
    assert diffs == []
    s = result.strategy
    assert (s.live_instrument_id, s.live_quantity, s.point_value) == ("MNQ.v.0", 5, 2.0)
    closed = [t for t in result.trades if t.exit_price is not None]
    live_pnl = sum((t.exit_price - t.entry_price) * (1 if t.side == "Long" else -1) * t.quantity * s.point_value
                   for t in closed)
    bt_by_entry = {t.entry_bar: t for t in bt}
    bt_pnl = sum((bt_by_entry[t.entry_bar].exit_price - bt_by_entry[t.entry_bar].entry_price)
                 * (1 if t.side == "Long" else -1) * 20.0 * 0.5 for t in closed)
    assert live_pnl == pytest.approx(bt_pnl)
