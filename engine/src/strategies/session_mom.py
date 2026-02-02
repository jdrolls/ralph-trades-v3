"""Session Momentum Strategy - Asian to London Transition.

V3.10: Maintains original pandas implementation (time-based, not compute-bound).
"""

import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df


class SessionMomentumStrategy(BaseStrategy):
    """
    Session Momentum Strategy.

    Exploits the Asian to London session transition.
    Calculates Asian session range, then trades breakouts in the first hour of London.
    Captures institutional flow at session open.

    Note: This strategy is time-based rather than indicator-based,
    so Numba optimization provides minimal benefit.
    """

    name = "session_mom"
    category = "time_based"
    best_families = ["currencies", "metals", "indices"]

    parameter_schema = {
        "asian_start": {"type": "int", "min": 21, "max": 23, "default": 22},
        "london_start": {"type": "int", "min": 2, "max": 4, "default": 3},
        "entry_window_min": {"type": "int", "min": 30, "max": 90, "default": 60},
        "filter_ticks": {"type": "int", "min": 2, "max": 10, "default": 4},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate session momentum breakout signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        asian_start = int(params.get("asian_start", 22))
        london_start = int(params.get("london_start", 3))
        entry_window_min = int(params.get("entry_window_min", 60))

        # Get hour from index
        if hasattr(df.index, "hour"):
            hour = df.index.hour
        else:
            hour = pd.to_datetime(df.index).hour

        # Asian session: 22:00 - 03:00 (next day)
        # London session starts: 03:00
        is_asian = (hour >= asian_start) | (hour < london_start)
        is_london_open = (hour >= london_start) & (
            hour < london_start + (entry_window_min // 60) + 1
        )

        # Calculate Asian session range (simplified - uses rolling)
        # In practice, this would need proper session tracking
        asian_high = high.where(is_asian).rolling(window=300, min_periods=60).max()
        asian_low = low.where(is_asian).rolling(window=300, min_periods=60).min()

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = is_london_open & (close > asian_high.shift(1))
        signals["entry_short"] = is_london_open & (close < asian_low.shift(1))

        return signals
