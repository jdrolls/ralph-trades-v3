"""Trend Crossover (EMA) Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class TrendCrossoverStrategy(BaseStrategy):
    """
    EMA Crossover Trend Following Strategy.

    Classic moving average crossover. Long when fast EMA crosses above slow EMA,
    short when fast crosses below slow. Works best in trending markets.
    """

    name = "trend"
    category = "trend_following"
    best_families = ["indices", "energy", "metals"]

    parameter_schema = {
        "fast_period": {"type": "int", "min": 3, "max": 20, "default": 9},
        "slow_period": {"type": "int", "min": 10, "max": 50, "default": 21},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate EMA crossover entry signals."""
        df = extract_df(data, "1m")

        close = df["Close"]

        fast = int(params.get("fast_period", 9))
        slow = int(params.get("slow_period", 21))

        ema_fast = close.ewm(span=fast).mean()
        ema_slow = close.ewm(span=slow).mean()

        signals = pd.DataFrame(index=df.index)

        # Crossover logic - entry on the bar where crossover occurs
        signals["entry_long"] = (ema_fast > ema_slow) & (
            ema_fast.shift(1) <= ema_slow.shift(1)
        )
        signals["entry_short"] = (ema_fast < ema_slow) & (
            ema_fast.shift(1) >= ema_slow.shift(1)
        )

        return signals
