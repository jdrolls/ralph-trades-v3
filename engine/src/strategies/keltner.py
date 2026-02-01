"""Keltner Channel Volatility Breakout Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class KeltnerChannelStrategy(BaseStrategy):
    """
    Keltner Channel Breakout Strategy.

    Volatility-based breakout using ATR bands around an EMA.
    Unlike Bollinger Bands, uses ATR instead of standard deviation.
    Breakout plus trend confirmation via EMA slope.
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
        df = extract_df(data, "1m")

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        ema_period = int(params.get("ema_period", 20))
        atr_period = int(params.get("atr_period", 14))
        band_mult = float(params.get("band_mult", 2.0))
        slope_lookback = int(params.get("slope_lookback", 5))

        # Calculate EMA
        ema = close.ewm(span=ema_period).mean()

        # Calculate ATR
        tr = pd.concat(
            [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
            axis=1,
        ).max(axis=1)
        atr = tr.rolling(window=atr_period).mean()

        # Keltner Bands
        upper = ema + (atr * band_mult)
        lower = ema - (atr * band_mult)

        # EMA slope filter
        ema_slope_up = ema > ema.shift(slope_lookback)
        ema_slope_down = ema < ema.shift(slope_lookback)

        # Entry signals
        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = (close > upper) & ema_slope_up
        signals["entry_short"] = (close < lower) & ema_slope_down

        return signals
