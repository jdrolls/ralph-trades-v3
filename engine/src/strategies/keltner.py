"""Keltner Channel Volatility Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import keltner_channel_numba, ema_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class KeltnerChannelStrategy(BaseStrategy):
    """
    Keltner Channel Breakout Strategy.

    Volatility-based breakout using ATR bands around an EMA.
    Unlike Bollinger Bands, uses ATR instead of standard deviation.
    Breakout plus trend confirmation via EMA slope.

    V3.10: 10x faster with Numba-compiled indicators.
    """

    name = "keltner"
    category = "volatility_breakout"
    best_families = ["indices", "currencies", "energy"]

    parameter_schema = {
        "ema_period": {"type": "int", "min": 10, "max": 30, "default": 20},
        "atr_period": {"type": "int", "min": 7, "max": 21, "default": 14},
        "band_mult": {"type": "float", "min": 1.0, "max": 3.0, "default": 2.0},
        "slope_lookback": {"type": "int", "min": 3, "max": 10, "default": 5},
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

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)

            upper, middle, lower = keltner_channel_numba(
                high, low, close, ema_period, band_mult
            )

            # EMA slope filter (using middle which is the EMA)
            ema_slope_up = np.zeros(len(close), dtype=np.bool_)
            ema_slope_down = np.zeros(len(close), dtype=np.bool_)
            for i in range(slope_lookback, len(close)):
                ema_slope_up[i] = middle[i] > middle[i - slope_lookback]
                ema_slope_down[i] = middle[i] < middle[i - slope_lookback]

            # Entry signals
            entry_long = np.zeros(len(close), dtype=np.bool_)
            entry_short = np.zeros(len(close), dtype=np.bool_)
            for i in range(len(close)):
                if not np.isnan(upper[i]) and not np.isnan(lower[i]):
                    if close[i] > upper[i] and ema_slope_up[i]:
                        entry_long[i] = True
                    elif close[i] < lower[i] and ema_slope_down[i]:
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

            signals["entry_long"] = (close > upper) & ema_slope_up
            signals["entry_short"] = (close < lower) & ema_slope_down

        return signals
