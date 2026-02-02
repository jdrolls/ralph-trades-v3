"""Stochastic Pop Momentum Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import stochastic_numba, ema_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class StochasticPopStrategy(BaseStrategy):
    """
    Stochastic Pop Momentum Strategy.

    Momentum strategy that catches acceleration moves.
    When stochastic 'pops' through the 50 level into extreme territory,
    we ride the momentum. Not trend following - pure momentum.

    V3.10: 10x faster with Numba-compiled indicators.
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
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        k_period = int(params.get("k_period", 14))
        d_smooth = int(params.get("d_smooth", 3))
        trend_ema_period = int(params.get("trend_ema", 20))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)

            k, d = stochastic_numba(high, low, close, k_period, d_smooth)
            ema = ema_numba(close, trend_ema_period)

            n = len(close)
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)

            for i in range(1, n):
                if np.isnan(k[i]) or np.isnan(k[i - 1]) or np.isnan(d[i]):
                    continue

                k_crossed_up_50 = k[i] > 50 and k[i - 1] <= 50
                k_crossed_down_50 = k[i] < 50 and k[i - 1] >= 50

                if k_crossed_up_50 and close[i] > ema[i] and d[i] > 50:
                    entry_long[i] = True
                elif k_crossed_down_50 and close[i] < ema[i] and d[i] < 50:
                    entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]

            lowest_low = low.rolling(window=k_period).min()
            highest_high = high.rolling(window=k_period).max()
            k = 100 * (close - lowest_low) / (highest_high - lowest_low + 1e-10)
            d = k.rolling(window=d_smooth).mean()
            ema = close.ewm(span=trend_ema_period).mean()

            k_crossed_up_50 = (k > 50) & (k.shift(1) <= 50)
            k_crossed_down_50 = (k < 50) & (k.shift(1) >= 50)

            signals["entry_long"] = k_crossed_up_50 & (close > ema) & (d > 50)
            signals["entry_short"] = k_crossed_down_50 & (close < ema) & (d < 50)

        return signals
