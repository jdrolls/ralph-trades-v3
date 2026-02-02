"""Donchian Channel Breakout Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import generate_donchian_signals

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
    """

    name = "donchian"
    category = "breakout"
    best_families = ["energy", "metals"]

    parameter_schema = {
        "period": {"type": "int", "min": 10, "max": 55, "default": 20},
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

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)
            entry_long, entry_short = generate_donchian_signals(
                high, low, close, period
            )
            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            upper = high.rolling(period).max().shift(1)
            lower = low.rolling(period).min().shift(1)
            signals["entry_long"] = close > upper
            signals["entry_short"] = close < lower

        return signals
