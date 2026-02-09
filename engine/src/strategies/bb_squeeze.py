"""Bollinger Band Squeeze Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
V3.15: Added ATR expansion confirmation - squeeze release must coincide with
       expanding volatility to confirm a real move, not just noise.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import bollinger_bands_numba, atr_numba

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
    V3.15: ATR expansion filter confirms squeeze release is a real trend move.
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
        # V3.15: ATR expansion filter
        "atr_ratio_threshold": {
            "type": "float",
            "min": 0.8,
            "max": 1.5,
            "default": 1.0,
            "description": "ATR(14)/ATR(50) ratio threshold - confirms squeeze release",
        },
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
        atr_ratio_threshold = float(params.get("atr_ratio_threshold", 1.0))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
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

            # V3.15: ATR expansion filter
            atr_short = atr_numba(high, low, close, 14)
            atr_long = atr_numba(high, low, close, 50)
            atr_expanding = np.zeros(n, dtype=np.bool_)
            for i in range(50, n):
                if (
                    not np.isnan(atr_short[i])
                    and not np.isnan(atr_long[i])
                    and atr_long[i] > 0
                ):
                    atr_expanding[i] = atr_short[i] / atr_long[i] > atr_ratio_threshold

            # Breakout signals: squeeze + breakout + ATR expanding
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)
            for i in range(1, n):
                if in_squeeze[i - 1] and not np.isnan(upper[i]) and atr_expanding[i]:
                    if close[i] > upper[i]:
                        entry_long[i] = True
                    elif close[i] < lower[i]:
                        entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]

            sma = close.rolling(window=bb_period).mean()
            std = close.rolling(window=bb_period).std()
            upper = sma + (std * bb_std)
            lower = sma - (std * bb_std)

            bandwidth = (upper - lower) / sma
            squeeze = bandwidth < squeeze_threshold
            squeeze_count = squeeze.rolling(window=squeeze_bars).sum()
            in_squeeze = squeeze_count >= squeeze_bars

            # V3.15: ATR expansion filter
            tr = pd.concat(
                [
                    high - low,
                    (high - close.shift(1)).abs(),
                    (low - close.shift(1)).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr_s = tr.rolling(14).mean()
            atr_l = tr.rolling(50).mean()
            atr_expanding = (atr_s / atr_l) > atr_ratio_threshold

            signals["entry_long"] = (
                in_squeeze.shift(1) & (close > upper) & atr_expanding
            )
            signals["entry_short"] = (
                in_squeeze.shift(1) & (close < lower) & atr_expanding
            )

        return signals
