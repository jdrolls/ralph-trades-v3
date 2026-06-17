"""Heartbeat Safety Strategy.

Deterministic monitoring seat that emits one long signal at a configured ET
minute. It has no market-edge logic by design.
"""

from typing import Dict, Union

import pandas as pd

from . import BaseStrategy, extract_df


class HeartbeatSafetyStrategy(BaseStrategy):
    """Clock-driven heartbeat entry for live-executor safety monitoring."""

    name = "heartbeat_safety"
    category = "monitoring"
    required_timeframes = ["1m"]
    slippage_tier = "standard"

    parameter_schema = {
        "entry_time_et": {
            "type": "str",
            "default": "09:35",
            "description": "ET clock minute for the deterministic heartbeat entry",
        },
        "sl_ticks": {"type": "int", "min": 1, "max": 1000, "default": 100},
        "tp_ticks": {"type": "int", "min": 1, "max": 5000, "default": 600},
        "max_hold_minutes": {"type": "int", "min": 1, "max": 120, "default": 10},
        "max_entries_per_day": {"type": "int", "min": 1, "max": 10, "default": 1},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate one deterministic long signal per ET day at entry_time_et."""
        df = extract_df(data, "1m")
        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        if df.empty:
            return signals

        entry_time = str(params.get("entry_time_et", "09:35")).strip()
        try:
            entry_hour_s, entry_minute_s = entry_time.split(":", 1)
            entry_hour = int(entry_hour_s)
            entry_minute = int(entry_minute_s)
        except (TypeError, ValueError):
            entry_hour = 9
            entry_minute = 35

        if not (0 <= entry_hour <= 23 and 0 <= entry_minute <= 59):
            entry_hour = 9
            entry_minute = 35

        # Bars may be tz-naive UTC (#590/#629 pattern) or already tz-aware.
        # Normalize to ET before matching the configured wall-clock minute.
        idx = pd.DatetimeIndex(df.index)
        aware = idx if idx.tz is not None else idx.tz_localize("UTC")
        et_index = aware.tz_convert("America/New_York")
        entry_mask = (et_index.hour == entry_hour) & (et_index.minute == entry_minute)
        signals.loc[entry_mask, "entry_long"] = True

        return signals
