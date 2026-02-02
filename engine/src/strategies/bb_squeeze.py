"""Bollinger Band Squeeze Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import bollinger_bands_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class BollingerSqueezeStrategy(BaseStrategy):
    """
    Bollinger Band Squeeze Strategy.

    Waits for volatility contraction (squeeze) then trades the expansion.
    When bands tighten for N bars then price breaks out, we enter.
    Filters for high-probability breakouts.

    V3.10: 10x faster with Numba-compiled indicators.
    """

    name = "bb_squeeze"
    category = "volatility_contraction"
    best_families = ["indices", "rates", "metals"]

    parameter_schema = {
        "bb_period": {"type": "int", "min": 10, "max": 30, "default": 20},
        "bb_std": {"type": "float", "min": 1.5, "max": 2.5, "default": 2.0},
        "squeeze_threshold": {
            "type": "float",
            "min": 0.01,
            "max": 0.05,
            "default": 0.02,
        },
        "squeeze_bars": {"type": "int", "min": 3, "max": 10, "default": 6},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate Bollinger squeeze breakout signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        bb_period = int(params.get("bb_period", 20))
        bb_std = float(params.get("bb_std", 2.0))
        squeeze_threshold = float(params.get("squeeze_threshold", 0.02))
        squeeze_bars = int(params.get("squeeze_bars", 6))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            close = df["Close"].values.astype(np.float64)
            upper, middle, lower = bollinger_bands_numba(close, bb_period, bb_std)

            n = len(close)
            bandwidth = np.zeros(n, dtype=np.float64)
            for i in range(n):
                if not np.isnan(middle[i]) and middle[i] != 0:
                    bandwidth[i] = (upper[i] - lower[i]) / middle[i]
                else:
                    bandwidth[i] = np.nan

            # Squeeze detection
            squeeze = bandwidth < squeeze_threshold
            squeeze_count = np.zeros(n, dtype=np.int32)
            for i in range(squeeze_bars - 1, n):
                count = 0
                for j in range(i - squeeze_bars + 1, i + 1):
                    if squeeze[j]:
                        count += 1
                squeeze_count[i] = count

            in_squeeze = squeeze_count >= squeeze_bars

            # Breakout signals
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)
            for i in range(1, n):
                if in_squeeze[i - 1] and not np.isnan(upper[i]):
                    if close[i] > upper[i]:
                        entry_long[i] = True
                    elif close[i] < lower[i]:
                        entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            sma = close.rolling(window=bb_period).mean()
            std = close.rolling(window=bb_period).std()
            upper = sma + (std * bb_std)
            lower = sma - (std * bb_std)

            bandwidth = (upper - lower) / sma
            squeeze = bandwidth < squeeze_threshold
            squeeze_count = squeeze.rolling(window=squeeze_bars).sum()
            in_squeeze = squeeze_count >= squeeze_bars

            signals["entry_long"] = in_squeeze.shift(1) & (close > upper)
            signals["entry_short"] = in_squeeze.shift(1) & (close < lower)

        return signals
