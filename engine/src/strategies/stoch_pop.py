"""Stochastic Pop Momentum Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class StochasticPopStrategy(BaseStrategy):
    """
    Stochastic Pop Momentum Strategy.

    Momentum strategy that catches acceleration moves.
    When stochastic 'pops' through the 50 level into extreme territory,
    we ride the momentum. Not trend following - pure momentum.
    """

    name = "stoch_pop"
    category = "momentum"
    best_families = ["energy", "indices", "currencies"]

    parameter_schema = {
        "k_period": {"type": "int", "min": 5, "max": 21, "default": 14},
        "d_smooth": {"type": "int", "min": 2, "max": 5, "default": 3},
        "overbought": {"type": "int", "min": 75, "max": 90, "default": 80},
        "oversold": {"type": "int", "min": 10, "max": 25, "default": 20},
        "trend_ema": {"type": "int", "min": 20, "max": 50, "default": 20},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate stochastic pop momentum signals."""
        df = extract_df(data, "1m")

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        k_period = int(params.get("k_period", 14))
        d_smooth = int(params.get("d_smooth", 3))
        trend_ema_period = int(params.get("trend_ema", 20))

        # Stochastic %K
        lowest_low = low.rolling(window=k_period).min()
        highest_high = high.rolling(window=k_period).max()
        k = 100 * (close - lowest_low) / (highest_high - lowest_low + 1e-10)

        # %D (smoothed %K)
        d = k.rolling(window=d_smooth).mean()

        # Trend filter
        ema = close.ewm(span=trend_ema_period).mean()

        # Pop signals: %K crosses through 50 with trend confirmation
        k_crossed_up_50 = (k > 50) & (k.shift(1) <= 50)
        k_crossed_down_50 = (k < 50) & (k.shift(1) >= 50)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = k_crossed_up_50 & (close > ema) & (d > 50)
        signals["entry_short"] = k_crossed_down_50 & (close < ema) & (d < 50)

        return signals
