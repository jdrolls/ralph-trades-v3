"""Trend Crossover (EMA) Strategy.

V3.10: Uses Numba-compiled indicators for 10-20x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import generate_ema_crossover_signals

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class TrendCrossoverStrategy(BaseStrategy):
    """
    EMA Crossover Trend Following Strategy.

    Classic moving average crossover. Long when fast EMA crosses above slow EMA,
    short when fast crosses below slow. Works best in trending markets.

    V3.10: 10-20x faster with Numba-compiled indicators.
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
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        fast = int(params.get("fast_period", 9))
        slow = int(params.get("slow_period", 21))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path (10-20x faster)
            close = df["Close"].values.astype(np.float64)
            entry_long, entry_short = generate_ema_crossover_signals(close, fast, slow)
            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            ema_fast = close.ewm(span=fast).mean()
            ema_slow = close.ewm(span=slow).mean()

            signals["entry_long"] = (ema_fast > ema_slow) & (
                ema_fast.shift(1) <= ema_slow.shift(1)
            )
            signals["entry_short"] = (ema_fast < ema_slow) & (
                ema_fast.shift(1) >= ema_slow.shift(1)
            )

        return signals
