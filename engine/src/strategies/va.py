"""Value Area Reversion Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import sma_numba, std_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class ValueAreaStrategy(BaseStrategy):
    """
    Value Area Reversion Strategy.

    Uses volume profile concepts (simplified). Trades reversions to value area
    when price extends beyond it. Assumes price spends 70% of time in value area.

    V3.10: 10x faster with Numba-compiled indicators.
    """

    name = "va"
    category = "mean_reversion"
    best_families = ["indices"]

    parameter_schema = {
        "lookback": {"type": "int", "min": 20, "max": 100, "default": 50},
        "std_mult": {"type": "float", "min": 1.0, "max": 3.0, "default": 2.0},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate value area reversion entry signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        lookback = int(params.get("lookback", 50))
        std_mult = float(params.get("std_mult", 2.0))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            close = df["Close"].values.astype(np.float64)

            va_mid = sma_numba(close, lookback)
            va_std = std_numba(close, lookback)

            n = len(close)
            va_high = np.empty(n, dtype=np.float64)
            va_low = np.empty(n, dtype=np.float64)

            for i in range(n):
                if np.isnan(va_mid[i]) or np.isnan(va_std[i]):
                    va_high[i] = np.nan
                    va_low[i] = np.nan
                else:
                    va_high[i] = va_mid[i] + (va_std[i] * std_mult)
                    va_low[i] = va_mid[i] - (va_std[i] * std_mult)

            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)

            for i in range(1, n):
                if np.isnan(va_high[i - 1]) or np.isnan(va_low[i - 1]):
                    continue

                was_above = close[i - 1] > va_high[i - 1]
                was_below = close[i - 1] < va_low[i - 1]

                if was_above and close[i] <= va_high[i]:
                    entry_short[i] = True
                elif was_below and close[i] >= va_low[i]:
                    entry_long[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            va_mid = close.rolling(lookback).mean()
            va_std = close.rolling(lookback).std()
            va_high = va_mid + (va_std * std_mult)
            va_low = va_mid - (va_std * std_mult)

            was_above = close.shift(1) > va_high.shift(1)
            was_below = close.shift(1) < va_low.shift(1)

            signals["entry_short"] = was_above & (close <= va_high)
            signals["entry_long"] = was_below & (close >= va_low)

        return signals
