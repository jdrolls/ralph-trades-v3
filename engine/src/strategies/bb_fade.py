"""Bollinger Band Fade Strategy - Band reversion scalping for Phase 2/3.

V3.13: New "grinder" strategy designed for prop firm consistency rules.

Key characteristics:
- 15-25 trades per day (distributed profits)
- Fades Bollinger Band touches with RSI confirmation
- Small targets (8-15 ticks) targeting mid-band
- Works best in ranging/mean-reverting markets

This strategy is specifically designed to pass Phase 2/3 where the 30%
consistency rule prevents any single day from dominating profits.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import (
        bollinger_bands_numba,
        rsi_numba,
    )

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class BBFadeStrategy(BaseStrategy):
    """
    Bollinger Band Fade Strategy.

    Fades touches of Bollinger Bands when RSI confirms oversold/overbought.
    Targets mean reversion to middle band or small fixed profit.

    Entry Logic (Long):
    1. Price touches or pierces lower Bollinger Band
    2. RSI confirms oversold (< threshold)
    3. Optional: Wait for close back inside bands

    Entry Logic (Short):
    1. Price touches or pierces upper Bollinger Band
    2. RSI confirms overbought (> threshold)
    3. Optional: Wait for close back inside bands

    Exit: Target middle band or small fixed profit

    Designed for: Mean reversion scalping, consistency compliance
    Best on: ES, NQ, GC, ZB (instruments that respect BB bands)
    """

    name = "bb_fade"
    category = "mean_reversion"
    best_families = ["indices", "metals", "rates"]
    slippage_tier = "aggressive"  # V3.15: Limit-order scalping, ~1 tick/side

    parameter_schema = {
        # Bollinger Band parameters
        "bb_period": {
            "type": "int",
            "min": 10,
            "max": 30,
            "default": 20,
            "description": "Bollinger Band period",
        },
        "bb_std": {
            "type": "float",
            "min": 1.5,
            "max": 3.0,
            "default": 2.0,
            "description": "Standard deviation multiplier",
        },
        # RSI confirmation
        "rsi_period": {
            "type": "int",
            "min": 5,
            "max": 14,
            "default": 8,
            "description": "RSI period",
        },
        "rsi_oversold": {
            "type": "float",
            "min": 20,
            "max": 40,
            "default": 30,
            "description": "RSI oversold threshold",
        },
        "rsi_overbought": {
            "type": "float",
            "min": 60,
            "max": 80,
            "default": 70,
            "description": "RSI overbought threshold",
        },
        # Entry refinement
        "require_close_inside": {
            "type": "bool",
            "default": False,
            "description": "Require close back inside bands before entry",
        },
        # Trade management
        "tp_ticks": {
            "type": "int",
            "min": 6,
            "max": 20,
            "default": 12,
            "description": "Take profit in ticks",
        },
        "sl_ticks": {
            "type": "int",
            "min": 6,
            "max": 15,
            "default": 10,
            "description": "Stop loss in ticks",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate BB fade signals."""
        # V3.12: Use base_timeframe from params
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        bb_period = int(params.get("bb_period", 20))
        bb_std = float(params.get("bb_std", 2.0))
        rsi_period = int(params.get("rsi_period", 8))
        rsi_oversold = float(params.get("rsi_oversold", 30))
        rsi_overbought = float(params.get("rsi_overbought", 70))
        require_close_inside = params.get("require_close_inside", False)

        n = len(df)
        if n < bb_period + 10:
            return signals

        close = df["Close"].values.astype(np.float64)
        low = df["Low"].values.astype(np.float64)
        high = df["High"].values.astype(np.float64)

        if USE_NUMBA:
            # Numba-optimized path
            middle, upper, lower = bollinger_bands_numba(close, bb_period, bb_std)
            rsi = rsi_numba(close, rsi_period)
        else:
            # Pandas fallback
            close_s = pd.Series(close)
            middle = close_s.rolling(window=bb_period).mean().values
            std = close_s.rolling(window=bb_period).std().values
            upper = middle + (std * bb_std)
            lower = middle - (std * bb_std)

            delta = close_s.diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
            rs = gain / loss
            rsi = (100 - (100 / (1 + rs))).values

        # Generate signals
        entry_long = np.zeros(n, dtype=np.bool_)
        entry_short = np.zeros(n, dtype=np.bool_)

        for i in range(2, n):
            if np.isnan(rsi[i]) or np.isnan(lower[i]) or np.isnan(upper[i]):
                continue

            # Long: Low touched lower band + RSI oversold
            touched_lower = low[i - 1] <= lower[i - 1]
            rsi_oversold_cond = rsi[i - 1] < rsi_oversold

            if touched_lower and rsi_oversold_cond:
                if require_close_inside:
                    # Wait for close back inside bands
                    if close[i] > lower[i]:
                        entry_long[i] = True
                else:
                    entry_long[i] = True

            # Short: High touched upper band + RSI overbought
            touched_upper = high[i - 1] >= upper[i - 1]
            rsi_overbought_cond = rsi[i - 1] > rsi_overbought

            if touched_upper and rsi_overbought_cond:
                if require_close_inside:
                    # Wait for close back inside bands
                    if close[i] < upper[i]:
                        entry_short[i] = True
                else:
                    entry_short[i] = True

        signals["entry_long"] = entry_long
        signals["entry_short"] = entry_short

        return signals
