"""Keltner Channel Volatility Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
V3.15: Added ATR expansion filter to strengthen existing EMA slope filter.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import keltner_channel_numba, ema_numba, atr_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class KeltnerChannelStrategy(BaseStrategy):
    """
    Keltner Channel Breakout Strategy.

    Volatility-based breakout using ATR bands around an EMA.
    Unlike Bollinger Bands, uses ATR instead of standard deviation.
    Breakout plus trend confirmation via EMA slope + ATR expansion.

    V3.10: 10x faster with Numba-compiled indicators.
    V3.15: ATR expansion filter stacks with existing EMA slope filter.
    """

    name = "keltner"
    category = "volatility_breakout"
    best_families = ["indices", "currencies", "energy"]

    parameter_schema = {
        "ema_period": {"type": "int", "min": 10, "max": 30, "default": 20},
        "atr_period": {"type": "int", "min": 7, "max": 21, "default": 14},
        "band_mult": {"type": "float", "min": 1.0, "max": 3.0, "default": 2.0},
        "slope_lookback": {"type": "int", "min": 3, "max": 10, "default": 5},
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
        """Generate Keltner channel breakout signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        ema_period = int(params.get("ema_period", 20))
        atr_period = int(params.get("atr_period", 14))
        band_mult = float(params.get("band_mult", 2.0))
        slope_lookback = int(params.get("slope_lookback", 5))
        atr_ratio_threshold = float(params.get("atr_ratio_threshold", 1.0))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)

            upper, middle, lower = keltner_channel_numba(
                high, low, close, ema_period, band_mult
            )

            n = len(close)

            # EMA slope filter (using middle which is the EMA)
            ema_slope_up = np.zeros(n, dtype=np.bool_)
            ema_slope_down = np.zeros(n, dtype=np.bool_)
            for i in range(slope_lookback, n):
                ema_slope_up[i] = middle[i] > middle[i - slope_lookback]
                ema_slope_down[i] = middle[i] < middle[i - slope_lookback]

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

            # Entry signals: channel breakout + EMA slope + ATR expanding
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)
            for i in range(n):
                if not np.isnan(upper[i]) and not np.isnan(lower[i]):
                    if close[i] > upper[i] and ema_slope_up[i] and atr_expanding[i]:
                        entry_long[i] = True
                    elif close[i] < lower[i] and ema_slope_down[i] and atr_expanding[i]:
                        entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]

            ema = close.ewm(span=ema_period).mean()
            tr = pd.concat(
                [
                    high - low,
                    (high - close.shift(1)).abs(),
                    (low - close.shift(1)).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr = tr.rolling(window=atr_period).mean()

            upper = ema + (atr * band_mult)
            lower = ema - (atr * band_mult)

            ema_slope_up = ema > ema.shift(slope_lookback)
            ema_slope_down = ema < ema.shift(slope_lookback)

            # V3.15: ATR expansion filter
            atr_s = tr.rolling(14).mean()
            atr_l = tr.rolling(50).mean()
            atr_expanding = (atr_s / atr_l) > atr_ratio_threshold

            signals["entry_long"] = (close > upper) & ema_slope_up & atr_expanding
            signals["entry_short"] = (close < lower) & ema_slope_down & atr_expanding

        return signals
