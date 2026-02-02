"""Opening Range Breakout (ORB) Strategy.

V3.10: Uses Numba-compiled indicators for 10x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import generate_breakout_signals

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class ORBStrategy(BaseStrategy):
    """
    Opening Range Breakout Strategy.

    Trades breakouts from the first N bars of the session.
    Long when price breaks above the range high, short when it breaks below.

    V3.10: 10x faster with Numba-compiled indicators.
    """

    name = "orb"
    category = "breakout"
    best_families = ["indices", "energy"]

    parameter_schema = {
        "range_period": {"type": "int", "min": 5, "max": 60, "default": 30},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate ORB entry signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        period = int(params.get("range_period", 30))

        signals = pd.DataFrame(index=df.index)

        if USE_NUMBA:
            # V3.10: Numba-optimized path
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            close = df["Close"].values.astype(np.float64)
            entry_long, entry_short = generate_breakout_signals(
                high, low, close, period
            )
            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short
        else:
            # Fallback: pandas path
            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            rolling_high = high.rolling(period).max().shift(1)
            rolling_low = low.rolling(period).min().shift(1)
            signals["entry_long"] = close > rolling_high
            signals["entry_short"] = close < rolling_low

        return signals
