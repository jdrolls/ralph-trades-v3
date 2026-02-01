"""Donchian Channel Breakout Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class DonchianBreakoutStrategy(BaseStrategy):
    """
    Donchian Channel Breakout Strategy.

    Channel breakout based on N-period highs and lows.
    Long on new highs, short on new lows. The "Turtle Traders" made this famous.
    Catches big moves but suffers in choppy markets.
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
        df = extract_df(data, "1m")

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        period = int(params.get("period", 20))

        # Donchian Channel (shifted by 1 to avoid look-ahead)
        upper = high.rolling(period).max().shift(1)
        lower = low.rolling(period).min().shift(1)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = close > upper
        signals["entry_short"] = close < lower

        return signals
