"""
Vectorized Backtester for Ralph Trades V3.

A lightweight, high-performance backtest engine using NumPy/Pandas.
Optimized for speed in the discovery loop.
"""

import pandas as pd
import numpy as np
import structlog
from typing import Dict, Any, Tuple

log = structlog.get_logger()


class VectorizedBacktester:
    """
    Fast vectorized backtester for strategy discovery.
    """

    def __init__(self, instrument_config: Dict[str, Any]):
        """
        Args:
            instrument_config: Dict containing tick_size, point_value, fee
        """
        self.tick_size = instrument_config.get("tick_size", 0.25)
        self.point_value = instrument_config.get("point_value", 20.0)
        self.fee = instrument_config.get("fee", 4.0)  # Round trip
        self.eta = instrument_config.get(
            "slippage_eta", 0.1
        )  # Volatility impact constant

    def run(
        self, data: pd.DataFrame, signals: pd.DataFrame, tp_ticks: int, sl_ticks: int
    ) -> pd.DataFrame:
        """
        Execute trades based on signals.

        Args:
            data: DataFrame with Open, High, Low, Close (1m bars)
            signals: DataFrame with 'entry_long', 'entry_short', 'exit_long', 'exit_short' (bools)
            tp_ticks: Take Profit in ticks
            sl_ticks: Stop Loss in ticks

        Returns:
            DataFrame of trades with CloseTime, Profit, MAE
        """
        # Prepare arrays for speed
        opens = data["Open"].values
        highs = data["High"].values
        lows = data["Low"].values
        closes = data["Close"].values
        times = data.index.values

        # Pre-calc volatility for slippage model (Simple 14-period ATR proxy)
        # TR = max(H-L, |H-Cp|, |L-Cp|)
        h_l = highs - lows
        h_cp = np.abs(highs - np.roll(closes, 1))
        l_cp = np.abs(lows - np.roll(closes, 1))
        tr = np.maximum(h_l, np.maximum(h_cp, l_cp))

        # Rolling mean normalized by price
        # Using pandas for rolling, then back to numpy
        vol_series = pd.Series(tr).rolling(window=14, min_periods=1).mean()
        volatility = (vol_series / pd.Series(opens)).fillna(0.001).values

        entry_long = signals["entry_long"].values
        entry_short = signals["entry_short"].values

        # Convert TP/SL to price distance
        tp_dist = tp_ticks * self.tick_size
        sl_dist = sl_ticks * self.tick_size

        trades = []

        i = 0
        n = len(data)

        # State
        position = 0  # 1=Long, -1=Short, 0=Flat
        entry_price = 0.0
        entry_idx = 0

        # Simple loop is often faster than complex vectorization for path-dependent logic (like TP/SL hits)
        # Numba could make this 100x faster, but Python loop is okay for 1m bars (500k rows max)

        while i < n - 1:  # Stop one bar early to allow exit check
            # Skip until signal if flat
            if position == 0:
                if entry_long[i]:
                    position = 1
                    # Entry Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    entry_price = opens[i + 1] * (1 + impact)  # Pay more

                    entry_idx = i + 1
                    i += 1
                    continue
                elif entry_short[i]:
                    position = -1
                    # Entry Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    entry_price = opens[i + 1] * (1 - impact)  # Sell less

                    entry_idx = i + 1
                    i += 1
                    continue
                else:
                    i += 1
                    continue

            # Manage Position
            # Check OHLC of current bar (i) to see if TP/SL hit
            # Note: We entered at Open of entry_idx. We start checking from entry_idx.

            current_high = highs[i]
            current_low = lows[i]

            # 1. Check Stops/Targets
            exit_price = 0.0
            exit_reason = ""
            mae = 0.0

            if position == 1:
                stop_price = entry_price - sl_dist
                target_price = entry_price + tp_dist

                # Check Low for Stop
                if current_low <= stop_price:
                    # SL Slippage (Market Order)
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = stop_price * (1 - impact)  # Sell lower

                    exit_reason = "SL"
                    mae = sl_dist  # Max Adverse Excursion hit stop
                # Check High for Target
                elif current_high >= target_price:
                    exit_price = target_price  # Limit Order (No slippage)
                    exit_reason = "TP"
                    # Approximate MAE for winning trade
                    mae = max(0.0, entry_price - current_low)

                # Check Time-based exit or Signal exit (optional, implemented simple TP/SL first)

            elif position == -1:
                stop_price = entry_price + sl_dist
                target_price = entry_price - tp_dist

                # Check High for Stop
                if current_high >= stop_price:
                    # SL Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = stop_price * (1 + impact)  # Buy higher

                    exit_reason = "SL"
                    mae = sl_dist
                # Check Low for Target
                elif current_low <= target_price:
                    exit_price = target_price
                    exit_reason = "TP"
                    mae = max(0.0, current_high - entry_price)

            # Process Exit
            if exit_price != 0.0:
                pnl_points = (
                    (exit_price - entry_price)
                    if position == 1
                    else (entry_price - exit_price)
                )
                pnl_dollar = (pnl_points * self.point_value) - self.fee

                trades.append(
                    {
                        "CloseTime": pd.Timestamp(times[i]),  # Exit on this bar
                        "Profit": pnl_dollar,
                        "MAE": mae * self.point_value,
                        "Duration": i - entry_idx,
                    }
                )

                position = 0
                entry_price = 0.0

            i += 1

        return pd.DataFrame(trades)


# Numba Optimized Version (Optional - for V4.1)
