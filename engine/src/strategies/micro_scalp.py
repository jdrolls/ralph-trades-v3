"""Micro Scalp Strategy - Trend micro-pullback scalping for Phase 2/3.

V3.13: New "grinder" strategy designed for prop firm consistency rules.

Key characteristics:
- 15-30 trades per day (distributed profits)
- Trades WITH the short-term trend, not against it
- Enters on micro-pullbacks within trend
- Very small targets (5-12 ticks) with tight stops

This strategy is specifically designed to pass Phase 2/3 where the 30%
consistency rule prevents any single day from dominating profits.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import ema_numba, rsi_numba, atr_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class MicroScalpStrategy(BaseStrategy):
    """
    Micro Scalp Strategy - Trend-following micro-pullback scalping.

    Uses dual EMA for trend direction, then enters on RSI pullbacks
    within the trend. Very small targets for high win rate.

    Entry Logic (Long):
    1. Fast EMA > Slow EMA (uptrend)
    2. RSI pulls back below neutral (40-50 range)
    3. Price above slow EMA (still in trend)
    4. Enter on RSI reversal back up

    Entry Logic (Short):
    1. Fast EMA < Slow EMA (downtrend)
    2. RSI pulls back above neutral (50-60 range)
    3. Price below slow EMA (still in trend)
    4. Enter on RSI reversal back down

    Exit: Very small fixed targets (5-12 ticks)

    Designed for: High-frequency trend scalping, consistency compliance
    Best on: ES, NQ, CL (trending instruments with good liquidity)
    """

    name = "micro_scalp"
    category = "trend_following"
    best_families = ["indices", "energy"]
    slippage_tier = "aggressive"  # V3.15: Limit-order scalping, ~1 tick/side

    parameter_schema = {
        # Trend EMAs
        "fast_ema": {
            "type": "int",
            "min": 5,
            "max": 15,
            "default": 8,
            "description": "Fast EMA period",
        },
        "slow_ema": {
            "type": "int",
            "min": 15,
            "max": 40,
            "default": 21,
            "description": "Slow EMA period",
        },
        # RSI pullback parameters
        "rsi_period": {
            "type": "int",
            "min": 5,
            "max": 14,
            "default": 7,
            "description": "RSI period for pullback detection",
        },
        "rsi_pullback_long": {
            "type": "float",
            "min": 35,
            "max": 50,
            "default": 45,
            "description": "RSI level for long pullback entry",
        },
        "rsi_pullback_short": {
            "type": "float",
            "min": 50,
            "max": 65,
            "default": 55,
            "description": "RSI level for short pullback entry",
        },
        # Trade management - very tight for scalping
        "tp_ticks": {
            "type": "int",
            "min": 4,
            "max": 15,
            "default": 8,
            "description": "Take profit in ticks (very small)",
        },
        "sl_ticks": {
            "type": "int",
            "min": 4,
            "max": 12,
            "default": 6,
            "description": "Stop loss in ticks (tight)",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate micro scalp signals."""
        # V3.12: Use base_timeframe from params
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        fast_ema_period = int(params.get("fast_ema", 8))
        slow_ema_period = int(params.get("slow_ema", 21))
        rsi_period = int(params.get("rsi_period", 7))
        rsi_pullback_long = float(params.get("rsi_pullback_long", 45))
        rsi_pullback_short = float(params.get("rsi_pullback_short", 55))

        n = len(df)
        if n < slow_ema_period + 10:
            return signals

        if USE_NUMBA:
            # Numba-optimized path
            close = df["Close"].values.astype(np.float64)

            # Calculate indicators
            fast_ema = ema_numba(close, fast_ema_period)
            slow_ema = ema_numba(close, slow_ema_period)
            rsi = rsi_numba(close, rsi_period)

            # Generate signals
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)

            for i in range(2, n):
                if np.isnan(rsi[i]) or np.isnan(slow_ema[i]):
                    continue

                # Uptrend: fast > slow, price above slow
                uptrend = fast_ema[i] > slow_ema[i] and close[i] > slow_ema[i]
                # Downtrend: fast < slow, price below slow
                downtrend = fast_ema[i] < slow_ema[i] and close[i] < slow_ema[i]

                # Long: uptrend + RSI pullback + RSI turning up
                if uptrend:
                    if (
                        rsi[i - 1] < rsi_pullback_long
                        and rsi[i] > rsi[i - 1]  # RSI turning up
                    ):
                        entry_long[i] = True

                # Short: downtrend + RSI pullback + RSI turning down
                if downtrend:
                    if (
                        rsi[i - 1] > rsi_pullback_short
                        and rsi[i] < rsi[i - 1]  # RSI turning down
                    ):
                        entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short

        else:
            # Pandas fallback
            close = df["Close"]

            # EMAs
            fast_ema = close.ewm(span=fast_ema_period, adjust=False).mean()
            slow_ema = close.ewm(span=slow_ema_period, adjust=False).mean()

            # RSI
            delta = close.diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
            rs = gain / loss
            rsi = 100 - (100 / (1 + rs))

            # Trend conditions
            uptrend = (fast_ema > slow_ema) & (close > slow_ema)
            downtrend = (fast_ema < slow_ema) & (close < slow_ema)

            # RSI turning
            rsi_prev = rsi.shift(1)
            rsi_turning_up = rsi > rsi_prev
            rsi_turning_down = rsi < rsi_prev

            # Signals
            signals["entry_long"] = (
                uptrend & (rsi_prev < rsi_pullback_long) & rsi_turning_up
            )
            signals["entry_short"] = (
                downtrend & (rsi_prev > rsi_pullback_short) & rsi_turning_down
            )

        return signals
