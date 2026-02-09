"""Grid Scalp Strategy - High-frequency range grid trading for Phase 2/3.

V3.13: New "grinder" strategy designed for prop firm consistency rules.

Key characteristics:
- 30-50+ trades per day (highly distributed profits)
- Trades within detected range using grid levels
- Very small targets (4-8 ticks) with tight stops
- Highest trade frequency of all scalping strategies

This strategy is specifically designed to pass Phase 2/3 where the 30%
consistency rule prevents any single day from dominating profits.
The high frequency ensures no single trade dominates daily P&L.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import atr_numba, sma_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class GridScalpStrategy(BaseStrategy):
    """
    Grid Scalp Strategy - High-frequency range trading.

    Detects range-bound conditions and places entries at grid levels.
    Uses ATR to dynamically size grid spacing and range detection.

    Entry Logic (Long):
    1. Market in range (ATR below threshold, no strong trend)
    2. Price at or below lower grid level
    3. Not already at range low (avoid catching falling knives)

    Entry Logic (Short):
    1. Market in range (ATR below threshold, no strong trend)
    2. Price at or above upper grid level
    3. Not already at range high (avoid shorting breakouts)

    Exit: Very small fixed targets (4-8 ticks)

    Designed for: Maximum trade frequency, consistency compliance
    Best on: ES, NQ, ZB, ZN (instruments that range during quiet hours)
    """

    name = "grid_scalp"
    category = "mean_reversion"
    best_families = ["indices", "rates"]
    slippage_tier = "aggressive"  # V3.15: Limit-order scalping, ~1 tick/side

    parameter_schema = {
        # Range detection
        "range_period": {
            "type": "int",
            "min": 20,
            "max": 100,
            "default": 50,
            "description": "Lookback for range detection",
        },
        "atr_period": {
            "type": "int",
            "min": 10,
            "max": 30,
            "default": 14,
            "description": "ATR period",
        },
        "atr_range_mult": {
            "type": "float",
            "min": 0.5,
            "max": 1.5,
            "default": 0.8,
            "description": "ATR multiplier for range detection (lower = tighter range)",
        },
        # Grid parameters
        "grid_atr_mult": {
            "type": "float",
            "min": 0.3,
            "max": 1.0,
            "default": 0.5,
            "description": "ATR multiplier for grid spacing",
        },
        "num_levels": {
            "type": "int",
            "min": 2,
            "max": 5,
            "default": 3,
            "description": "Number of grid levels from center",
        },
        # Trade management - very tight for grid trading
        "tp_ticks": {
            "type": "int",
            "min": 3,
            "max": 10,
            "default": 6,
            "description": "Take profit in ticks (very small)",
        },
        "sl_ticks": {
            "type": "int",
            "min": 4,
            "max": 12,
            "default": 8,
            "description": "Stop loss in ticks",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate grid scalp signals."""
        # V3.12: Use base_timeframe from params
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        range_period = int(params.get("range_period", 50))
        atr_period = int(params.get("atr_period", 14))
        atr_range_mult = float(params.get("atr_range_mult", 0.8))
        grid_atr_mult = float(params.get("grid_atr_mult", 0.5))
        num_levels = int(params.get("num_levels", 3))

        n = len(df)
        if n < range_period + 10:
            return signals

        close = df["Close"].values.astype(np.float64)
        high = df["High"].values.astype(np.float64)
        low = df["Low"].values.astype(np.float64)

        if USE_NUMBA:
            # Numba-optimized path
            atr = atr_numba(high, low, close, atr_period)
            sma = sma_numba(close, range_period)
        else:
            # Pandas fallback
            close_s = pd.Series(close)
            high_s = pd.Series(high)
            low_s = pd.Series(low)

            # True Range
            tr = pd.concat(
                [
                    high_s - low_s,
                    (high_s - close_s.shift()).abs(),
                    (low_s - close_s.shift()).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr = tr.ewm(span=atr_period, adjust=False).mean().values
            sma = close_s.rolling(window=range_period).mean().values

        # Calculate range high/low over lookback
        range_high = np.full(n, np.nan)
        range_low = np.full(n, np.nan)
        range_width = np.full(n, np.nan)

        for i in range(range_period, n):
            range_high[i] = np.max(high[i - range_period : i])
            range_low[i] = np.min(low[i - range_period : i])
            range_width[i] = range_high[i] - range_low[i]

        # Generate signals
        entry_long = np.zeros(n, dtype=np.bool_)
        entry_short = np.zeros(n, dtype=np.bool_)

        for i in range(range_period + 1, n):
            if np.isnan(atr[i]) or np.isnan(sma[i]) or np.isnan(range_width[i]):
                continue

            # Range detection: range width should be small relative to ATR
            # This indicates consolidation, not trending
            expected_range = atr[i] * range_period * atr_range_mult
            is_ranging = range_width[i] < expected_range

            if not is_ranging:
                continue

            # Calculate grid center (using SMA)
            center = sma[i]
            grid_spacing = atr[i] * grid_atr_mult

            # Grid levels
            for level in range(1, num_levels + 1):
                lower_level = center - (grid_spacing * level)
                upper_level = center + (grid_spacing * level)

                # Long: price at or below lower grid level
                # But not at range low (avoid falling knife)
                if close[i] <= lower_level and close[i] > range_low[i]:
                    # Confirm not breaking down (close above previous low)
                    if close[i] > low[i - 1]:
                        entry_long[i] = True
                        break  # Only one signal per bar

                # Short: price at or above upper grid level
                # But not at range high (avoid breakout)
                if close[i] >= upper_level and close[i] < range_high[i]:
                    # Confirm not breaking out (close below previous high)
                    if close[i] < high[i - 1]:
                        entry_short[i] = True
                        break  # Only one signal per bar

        signals["entry_long"] = entry_long
        signals["entry_short"] = entry_short

        return signals
