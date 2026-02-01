"""Opening Range Breakout (ORB) Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class ORBStrategy(BaseStrategy):
    """
    Opening Range Breakout Strategy.

    Trades breakouts from the first N bars of the session.
    Long when price breaks above the range high, short when it breaks below.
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
        df = extract_df(data, "1m")

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        period = int(params.get("range_period", 30))

        # Calculate rolling high/low (simplified ORB)
        rolling_high = high.rolling(period).max().shift(1)
        rolling_low = low.rolling(period).min().shift(1)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = close > rolling_high
        signals["entry_short"] = close < rolling_low

        return signals
