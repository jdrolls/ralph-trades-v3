"""Multi-Timeframe Trend Strategy - EMA with Higher Timeframe Confirmation."""

import pandas as pd
import numpy as np
from typing import Dict, Union
from . import BaseStrategy

# V3.10: Try to use Numba-accelerated EMA
try:
    from ..indicators.numba_lib import ema_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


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

        close_1m = df_1m["Close"].values
        n = len(close_1m)

        # Parameters
        fast = int(params.get("fast_period", 9))
        slow = int(params.get("slow_period", 21))
        htf_ema = int(params.get("htf_ema_period", 20))

        # V3.10: Use Numba EMA if available
        if USE_NUMBA:
            ema_fast = ema_numba(close_1m, fast)
            ema_slow = ema_numba(close_1m, slow)
        else:
            # Fallback to pandas
            close_series = df_1m["Close"]
            ema_fast = close_series.ewm(span=fast).mean().values
            ema_slow = close_series.ewm(span=slow).mean().values

        # Crossover detection (numpy operations)
        entry_long = np.zeros(n, dtype=np.bool_)
        entry_short = np.zeros(n, dtype=np.bool_)

        for i in range(1, n):
            # Long: fast crosses above slow
            if ema_fast[i] > ema_slow[i] and ema_fast[i - 1] <= ema_slow[i - 1]:
                entry_long[i] = True
            # Short: fast crosses below slow
            if ema_fast[i] < ema_slow[i] and ema_fast[i - 1] >= ema_slow[i - 1]:
                entry_short[i] = True

        # Apply HTF filter if available
        if not df_15m.empty:
            close_15m = df_15m["Close"].values

            # Calculate 15m EMA
            if USE_NUMBA:
                ema_15m = ema_numba(close_15m, htf_ema)
            else:
                ema_15m = df_15m["Close"].ewm(span=htf_ema).mean().values

            htf_bullish_15m = close_15m > ema_15m
            htf_bearish_15m = close_15m < ema_15m

            # Align 15m filter to 1m index using forward fill.
            #
            # #827 (look-ahead fix): correctness here depends on df_15m being
            # labelled at each bar's CLOSE boundary (right edge). In backtest,
            # df_15m comes from loader.resample_to_timeframe, which now emits
            # right-edge labels — so ``method='ffill'`` maps each 1m bar to the
            # most recent 15m bar whose CLOSE has already occurred (label <= t):
            # causal, no future trend state bleeding onto earlier 1m bars.
            # (Left-edge labels stamped the bar at its OPEN, so the [09:00,09:15)
            # trend state was ffilled onto 1m bars 09:00..09:14 — up to 14 min
            # of look-ahead.) In live, df_15m comes from the executor's own
            # resample; it is causal by a different mechanism (#578 drops the
            # partial trailing bucket and the executor acts on the last COMPLETE
            # bar at wall-clock). Do NOT add a manual +tf shift here: it would
            # double-shift the backtest's already-right-labelled frame.
            htf_bullish = pd.Series(htf_bullish_15m, index=df_15m.index).reindex(
                df_1m.index, method="ffill"
            )
            htf_bearish = pd.Series(htf_bearish_15m, index=df_15m.index).reindex(
                df_1m.index, method="ffill"
            )

            # Fill any remaining NaNs (start of data)
            htf_bullish = htf_bullish.fillna(False).values
            htf_bearish = htf_bearish.fillna(False).values

            # Apply HTF filter
            entry_long = entry_long & htf_bullish
            entry_short = entry_short & htf_bearish

        # Create signals DataFrame
        signals = pd.DataFrame(index=df_1m.index)
        signals["entry_long"] = entry_long
        signals["entry_short"] = entry_short

        return signals
