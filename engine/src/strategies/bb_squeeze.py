"""Bollinger Band Squeeze Breakout Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class BollingerSqueezeStrategy(BaseStrategy):
    """
    Bollinger Band Squeeze Strategy.

    Waits for volatility contraction (squeeze) then trades the expansion.
    When bands tighten for N bars then price breaks out, we enter.
    Filters for high-probability breakouts.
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
        df = extract_df(data, "1m")

        close = df["Close"]

        bb_period = int(params.get("bb_period", 20))
        bb_std = float(params.get("bb_std", 2.0))
        squeeze_threshold = float(params.get("squeeze_threshold", 0.02))
        squeeze_bars = int(params.get("squeeze_bars", 6))

        # Bollinger Bands
        sma = close.rolling(window=bb_period).mean()
        std = close.rolling(window=bb_period).std()
        upper = sma + (std * bb_std)
        lower = sma - (std * bb_std)

        # Bandwidth (normalized)
        bandwidth = (upper - lower) / sma

        # Squeeze detection: bandwidth below threshold for N bars
        squeeze = bandwidth < squeeze_threshold
        squeeze_count = squeeze.rolling(window=squeeze_bars).sum()
        in_squeeze = squeeze_count >= squeeze_bars

        # Breakout after squeeze
        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = in_squeeze.shift(1) & (close > upper)
        signals["entry_short"] = in_squeeze.shift(1) & (close < lower)

        return signals
