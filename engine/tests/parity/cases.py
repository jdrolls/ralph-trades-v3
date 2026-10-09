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
    bt = [t for t in H.backtest_trades(bt_df, tick_size=cfg["tick_size"]) if t.entry_bar > start + pd.Timedelta(minutes=1)
          and (end_label is None or t.entry_bar <= end_label)]
    result = await live.run(start, end_label, on_step=on_step)
    diffs = H.diff_trades(
        bt, result.trades,
        tp_ticks=int(case.params["tp_ticks"]), sl_ticks=int(case.params["sl_ticks"]),
        bt_tick_size=cfg["tick_size"], expected_qty=case.expected_qty,
        expected_contract_prefix=case.expected_contract_prefix or symbol,
        expected_timing=case.entry_timing_mode,
        order_mechanics=H.declared_order_mechanics(H.declared_fill_model(symbol)),
    )
    return bt, result, diffs


# ---------------------------------------------------------------------------
# Deterministic fixtures shared by the parity tests
# ---------------------------------------------------------------------------
from datetime import time as _time  # noqa: E402

NY_EXT = (_time(7, 0), _time(17, 0))   # prod seat window (e.g. stoch_pop NQ); flatten 16:59 ET


def week_bars(seed: int = 11, *, price: float = 20000.0, tick: float = 0.25, vol: float = 6.0,
              start: str = "2026-10-05 12:00", end: str = "2026-10-09 20:00") -> pd.DataFrame:
    """Mon-Fri NQ-like tape: trend up, trend down, chop, with a flat 06:00-07:00 ET tape."""
    return H.synthetic_bars(
        start, end, seed=seed, start_price=price, tick_size=tick, vol_ticks=vol, quiet_et=(6, 7),
        regimes=[(start, 0, 1.0), ("2026-10-06 14:00", 1.2, 1.0), ("2026-10-06 18:00", -1.2, 1.2),
                 ("2026-10-07 15:00", 0, 0.8), ("2026-10-08 14:00", 1.0, 1.0), ("2026-10-09 14:00", -1.0, 1.0)],
    )


MR_1M = {"window": 20, "dev": 2.0, "rsi_period": 14, "rsi_upper": 70, "rsi_lower": 30,
         "tp_ticks": 80, "sl_ticks": 60, "base_timeframe": "1m"}
ORB_15M = {"range_period": 5, "atr_ratio_threshold": 0.8, "tp_ticks": 80, "sl_ticks": 60, "base_timeframe": "15m"}
DONCHIAN_5M = {"period": 10, "atr_ratio_threshold": 0.8, "tp_ticks": 80, "sl_ticks": 60, "base_timeframe": "5m"}
TREND_MTF = {"fast_period": 5, "slow_period": 15, "htf_ema_period": 10, "tp_ticks": 80, "sl_ticks": 60,
             "base_timeframe": "1m"}


def assert_parity(bt, result, diffs, *, min_trades: int) -> None:
    assert len(bt) >= min_trades, f"fixture produced only {len(bt)} backtest trades"
    assert len(result.trades) >= min_trades
    assert diffs == [], f"{len(diffs)} live-vs-backtest differences; first 12:\n" + "\n".join(diffs[:12])


def two_day_bars(seed: int = 11) -> pd.DataFrame:
    return week_bars(seed, end="2026-10-07 23:30")


def signal_bars(df_1m: pd.DataFrame, strategy_type: str, params: dict) -> set:
    """Actionable signal labels of a native-1m strategy (the real strategy module)."""
    from src.strategies import get_strategy

    sig = get_strategy(strategy_type).generate_signals(df_1m, dict(params))
    mask = sig["entry_long"].astype(bool) | sig["entry_short"].astype(bool)
    return set(sig.index[mask.to_numpy()])


async def replay_live(case: Case, monkeypatch, *, configure=None, restart_after_fills=(), on_step=None,
                      real_reconcile: bool = False, end_label=None):
    """Like replay(), but lets a test configure the LiveReplay (broker knobs, restarts)."""
    symbol = case.instrument_id.split(".")[0]
    cfg = H.instrument_config(symbol)
    store = H.SeatStore(
        seat_id=1901, strategy_type=case.strategy_type, instrument_id=case.instrument_id,
        params=dict(case.params), contract_size=case.contract_size,
        entry_timing_mode=case.entry_timing_mode,
        session_start=case.session_start, session_end=case.session_end,
    )
    live = H.LiveReplay(monkeypatch, df_1m=case.df_1m, store=store, settings_env=case.settings_env,
                        real_reconcile=real_reconcile)
    start = case.df_1m.index[case.warmup_bars - 1]
    await live.start(start)
    live.restart_after_fills = set(restart_after_fills)
    if configure is not None:
        configure(live)
    bt_df = H.run_backtest_reference(case.df_1m, strategy_type=case.strategy_type, symbol=symbol,
                                     params=case.params, session=live.strategy.session, monkeypatch=monkeypatch)
    bt = [t for t in H.backtest_trades(bt_df, tick_size=cfg["tick_size"]) if t.entry_bar > start + pd.Timedelta(minutes=1)
          and (end_label is None or t.entry_bar <= end_label)]
    result = await live.run(start, end_label, on_step=on_step)
    diffs = H.diff_trades(
        bt, result.trades, tp_ticks=int(case.params["tp_ticks"]), sl_ticks=int(case.params["sl_ticks"]),
        bt_tick_size=cfg["tick_size"], expected_qty=case.expected_qty,
        expected_contract_prefix=case.expected_contract_prefix or symbol, expected_timing=case.entry_timing_mode,
        order_mechanics=H.declared_order_mechanics(H.declared_fill_model(symbol)),
    )
    return bt, result, diffs, live
