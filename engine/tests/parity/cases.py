"""Shared replay-case runner for the #1901 parity tests."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import pandas as pd

from tests.parity import harness as H


@dataclass
class Case:
    name: str
    strategy_type: str
    instrument_id: str            # live_strategies → winners.instrument_id
    params: dict
    df_1m: pd.DataFrame
    contract_size: float = 1.0
    entry_timing_mode: str = "signal_close"
    session_start: Any = None     # NULL → executor default RTH 09:30-16:00 ET
    session_end: Any = None
    expected_qty: int = 1
    expected_contract_prefix: str = ""
    warmup_bars: int = 400        # bars visible at executor start
    min_trades: int = 2           # a replay that never trades proves nothing
    settings_env: dict = field(default_factory=dict)


async def replay(case: Case, monkeypatch, *, on_step: Optional[Callable] = None,
                 end_label: Optional[pd.Timestamp] = None):
    """Run backtest reference + live replay; return (bt_trades, live_result, diffs)."""
    symbol = case.instrument_id.split(".")[0]
    cfg = H.instrument_config(symbol)
    store = H.SeatStore(
        seat_id=1901, strategy_type=case.strategy_type, instrument_id=case.instrument_id,
        params=dict(case.params), contract_size=case.contract_size,
        entry_timing_mode=case.entry_timing_mode,
        session_start=case.session_start, session_end=case.session_end,
    )
    live = H.LiveReplay(monkeypatch, df_1m=case.df_1m, store=store, settings_env=case.settings_env)
    start = case.df_1m.index[case.warmup_bars - 1]
    await live.start(start)
    session = live.strategy.session
    bt_df = H.run_backtest_reference(
        case.df_1m, strategy_type=case.strategy_type, symbol=symbol,
        params=case.params, session=session, monkeypatch=monkeypatch,
    )
    bt = [t for t in H.backtest_trades(bt_df, tick_size=cfg["tick_size"]) if t.entry_bar > start + pd.Timedelta(minutes=1)]
    result = await live.run(start, end_label, on_step=on_step)
    diffs = H.diff_trades(
        bt, result.trades,
        tp_ticks=int(case.params["tp_ticks"]), sl_ticks=int(case.params["sl_ticks"]),
        bt_tick_size=cfg["tick_size"], expected_qty=case.expected_qty,
        expected_contract_prefix=case.expected_contract_prefix or symbol,
        expected_timing=case.entry_timing_mode,
    )
    return bt, result, diffs
