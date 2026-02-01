"""Multi-Timeframe Trend Strategy - EMA with Higher Timeframe Confirmation."""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy


class TrendMTFStrategy(BaseStrategy):
    """
    Multi-Timeframe EMA Crossover Strategy.

    Uses 1-minute data for entry signals but requires confirmation from
    a higher timeframe (15m by default). Only takes long entries when
    the higher timeframe trend is also bullish, and vice versa.

    This demonstrates how to use multi-timeframe data in Ralph V3.7+.

    Entry Logic:
    - 1m: Fast EMA crosses above slow EMA (standard crossover)
    - 15m: Price above EMA (trend filter)
    - Both must agree for entry

    Benefits:
    - Reduces false signals in choppy markets
    - Aligns entries with the dominant trend
    - Better win rate at cost of fewer signals
    """

    name = "trend_mtf"
    category = "trend_following"
    best_families = ["indices", "energy", "metals"]

    # V3.7: Request multiple timeframes
    required_timeframes = ["1m", "15m"]

    parameter_schema = {
        "fast_period": {"type": "int", "min": 3, "max": 20, "default": 9},
        "slow_period": {"type": "int", "min": 10, "max": 50, "default": 21},
        "htf_ema_period": {
            "type": "int",
            "min": 10,
            "max": 50,
            "default": 20,
            "description": "Higher timeframe EMA period for trend filter",
        },
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """
        Generate EMA crossover signals with higher timeframe confirmation.

        Args:
            data: Dict with "1m" and "15m" DataFrames
            params: Strategy parameters

        Returns:
            DataFrame with entry_long, entry_short columns (indexed on 1m bars)
        """
        # Handle both dict and single DataFrame inputs
        if isinstance(data, dict):
            df_1m = data.get("1m", pd.DataFrame())
            df_15m = data.get("15m", pd.DataFrame())
        else:
            # Fallback: treat as 1m only (no HTF filter)
            df_1m = data
            df_15m = pd.DataFrame()

        if df_1m.empty:
            return pd.DataFrame({"entry_long": [], "entry_short": []})

        close_1m = df_1m["Close"]

        # Parameters
        fast = int(params.get("fast_period", 9))
        slow = int(params.get("slow_period", 21))
        htf_ema = int(params.get("htf_ema_period", 20))

        # 1-minute signals: EMA crossover
        ema_fast = close_1m.ewm(span=fast).mean()
        ema_slow = close_1m.ewm(span=slow).mean()

        # Crossover detection
        cross_long = (ema_fast > ema_slow) & (ema_fast.shift(1) <= ema_slow.shift(1))
        cross_short = (ema_fast < ema_slow) & (ema_fast.shift(1) >= ema_slow.shift(1))

        # Initialize signals
        signals = pd.DataFrame(index=df_1m.index)

        if not df_15m.empty:
            # Calculate 15m trend filter
            close_15m = df_15m["Close"]
            ema_15m = close_15m.ewm(span=htf_ema).mean()
            htf_bullish = close_15m > ema_15m
            htf_bearish = close_15m < ema_15m

            # Align 15m filter to 1m index using forward fill
            # This ensures each 1m bar gets the most recent 15m signal
            htf_bullish_aligned = htf_bullish.reindex(df_1m.index, method="ffill")
            htf_bearish_aligned = htf_bearish.reindex(df_1m.index, method="ffill")

            # Fill any remaining NaNs (start of data)
            htf_bullish_aligned = htf_bullish_aligned.fillna(False)
            htf_bearish_aligned = htf_bearish_aligned.fillna(False)

            # Combine signals: 1m crossover + 15m trend confirmation
            signals["entry_long"] = cross_long & htf_bullish_aligned
            signals["entry_short"] = cross_short & htf_bearish_aligned
        else:
            # No higher timeframe data - use 1m signals only
            signals["entry_long"] = cross_long
            signals["entry_short"] = cross_short

        return signals
