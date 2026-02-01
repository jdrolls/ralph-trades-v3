"""Value Area Reversion Strategy."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class ValueAreaStrategy(BaseStrategy):
    """
    Value Area Reversion Strategy.

    Uses volume profile concepts (simplified). Trades reversions to value area
    when price extends beyond it. Assumes price spends 70% of time in value area.
    """

    name = "va"
    category = "mean_reversion"
    best_families = ["indices"]

    parameter_schema = {
        "lookback": {"type": "int", "min": 20, "max": 100, "default": 50},
        "std_mult": {"type": "float", "min": 1.0, "max": 3.0, "default": 2.0},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate value area reversion entry signals."""
        df = extract_df(data, "1m")

        close = df["Close"]

        lookback = int(params.get("lookback", 50))
        std_mult = float(params.get("std_mult", 2.0))

        # Simplified value area using rolling mean and std
        va_mid = close.rolling(lookback).mean()
        va_std = close.rolling(lookback).std()

        va_high = va_mid + (va_std * std_mult)
        va_low = va_mid - (va_std * std_mult)

        signals = pd.DataFrame(index=df.index)

        # Enter when price reverts back into value area from outside
        was_above = close.shift(1) > va_high.shift(1)
        was_below = close.shift(1) < va_low.shift(1)

        signals["entry_short"] = was_above & (close <= va_high)  # Reverted from above
        signals["entry_long"] = was_below & (close >= va_low)  # Reverted from below

        return signals
