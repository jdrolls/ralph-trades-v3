"""Donchian Channel Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
V3.15: Added ATR expansion filter to suppress false breakouts in ranging markets.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import generate_donchian_signals, atr_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class DonchianBreakoutStrategy(BaseStrategy):
    """
    Donchian Channel Breakout Strategy.

    Channel breakout based on N-period highs and lows.
    Long on new highs, short on new lows. The "Turtle Traders" made this famous.
    Catches big moves but suffers in choppy markets.

    V3.10: 10x faster with Numba-compiled indicators.
    V3.15: ATR expansion filter - only takes breakouts when volatility is expanding.
    """

    name = "donchian"
    category = "breakout"
    best_families = ["energy", "metals"]

    parameter_schema = {
        "period": {"type": "int", "min": 10, "max": 55, "default": 20},
        # V3.15: ATR expansion filter
        "atr_ratio_threshold": {
            "type": "float",
            "min": 0.8,
            "max": 1.5,
            "default": 1.0,
            "description": "ATR(14)/ATR(50) ratio threshold - higher = stricter trend filter",
        },
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate Donchian breakout entry signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        period = int(params.get("period", 20))
        atr_ratio_threshold = float(params.get("atr_ratio_threshold", 1.0))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)
            entry_long, entry_short = generate_donchian_signals(
                high, low, close, period
            )

            # V3.15: ATR expansion filter
            n = len(close)
            atr_short = atr_numba(high, low, close, 14)
            atr_long = atr_numba(high, low, close, 50)
            for i in range(50, n):
                if (
                    not np.isnan(atr_short[i])
                    and not np.isnan(atr_long[i])
                    and atr_long[i] > 0
                ):
                    if atr_short[i] / atr_long[i] <= atr_ratio_threshold:
                        entry_long[i] = False
                        entry_short[i] = False
                else:
                    entry_long[i] = False
                    entry_short[i] = False

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            upper = high.rolling(period).max().shift(1)
            lower = low.rolling(period).min().shift(1)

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

            signals["entry_long"] = (close > upper) & atr_expanding
            signals["entry_short"] = (close < lower) & atr_expanding

        return signals
