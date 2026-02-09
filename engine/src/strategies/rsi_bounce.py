"""RSI Bounce Scalping Strategy - High-frequency mean reversion for Phase 2/3.

V3.13: New "grinder" strategy designed for prop firm consistency rules.

Key characteristics:
- 20-40 trades per day (distributed profits)
- Small targets (6-15 ticks) with tight stops
- RSI extremes + price confirmation for entries
- Works best on liquid instruments (ES, NQ, CL)

This strategy is specifically designed to pass Phase 2/3 where the 30%
consistency rule prevents any single day from dominating profits.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import rsi_numba, ema_numba, atr_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class RSIBounceStrategy(BaseStrategy):
    """
    RSI Bounce Scalping Strategy.

    Entry Logic (Long):
    1. RSI crosses below oversold level (25-35)
    2. Price touches or breaks lower band (EMA - ATR multiplier)
    3. Next bar opens above previous low (rejection)

    Entry Logic (Short):
    1. RSI crosses above overbought level (65-75)
    2. Price touches or breaks upper band (EMA + ATR multiplier)
    3. Next bar opens below previous high (rejection)

    Exit: Small fixed targets (6-15 ticks) with tight stops

    Designed for: High-frequency, small wins, consistency-rule compliance
    Best on: ES, NQ, CL, GC (liquid instruments)
    """

    name = "rsi_bounce"
    category = "mean_reversion"
    best_families = ["indices", "energy", "metals"]
    slippage_tier = "aggressive"  # V3.15: Limit-order scalping, ~1 tick/side

    parameter_schema = {
        # RSI parameters - tighter thresholds for scalping
        "rsi_period": {
            "type": "int",
            "min": 5,
            "max": 14,
            "default": 8,
            "description": "RSI lookback period (shorter = more signals)",
        },
        "rsi_oversold": {
            "type": "float",
            "min": 20,
            "max": 35,
            "default": 28,
            "description": "RSI oversold threshold",
        },
        "rsi_overbought": {
            "type": "float",
            "min": 65,
            "max": 80,
            "default": 72,
            "description": "RSI overbought threshold",
        },
        # Band parameters
        "ema_period": {
            "type": "int",
            "min": 10,
            "max": 50,
            "default": 20,
            "description": "EMA period for band center",
        },
        "atr_period": {
            "type": "int",
            "min": 5,
            "max": 20,
            "default": 10,
            "description": "ATR period for band width",
        },
        "band_mult": {
            "type": "float",
            "min": 1.0,
            "max": 3.0,
            "default": 1.8,
            "description": "ATR multiplier for bands",
        },
        # Trade management - tight targets for scalping
        "tp_ticks": {
            "type": "int",
            "min": 4,
            "max": 20,
            "default": 10,
            "description": "Take profit in ticks (small for scalping)",
        },
        "sl_ticks": {
            "type": "int",
            "min": 4,
            "max": 15,
            "default": 8,
            "description": "Stop loss in ticks (tight for scalping)",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate RSI bounce scalping signals."""
        # V3.12: Use base_timeframe from params
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        rsi_period = int(params.get("rsi_period", 8))
        rsi_oversold = float(params.get("rsi_oversold", 28))
        rsi_overbought = float(params.get("rsi_overbought", 72))
        ema_period = int(params.get("ema_period", 20))
        atr_period = int(params.get("atr_period", 10))
        band_mult = float(params.get("band_mult", 1.8))

        n = len(df)
        if n < max(rsi_period, ema_period, atr_period) + 5:
            return signals

        if USE_NUMBA:
            # Numba-optimized path
            close = df["Close"].values.astype(np.float64)
            high = df["High"].values.astype(np.float64)
            low = df["Low"].values.astype(np.float64)
            open_price = df["Open"].values.astype(np.float64)

            # Calculate indicators
            rsi = rsi_numba(close, rsi_period)
            ema = ema_numba(close, ema_period)
            atr = atr_numba(high, low, close, atr_period)

            # Calculate bands
            upper_band = ema + (atr * band_mult)
            lower_band = ema - (atr * band_mult)

            # Generate signals
            entry_long = np.zeros(n, dtype=np.bool_)
            entry_short = np.zeros(n, dtype=np.bool_)

            for i in range(2, n):
                if np.isnan(rsi[i]) or np.isnan(atr[i]):
                    continue

                # Long: RSI oversold + price at/below lower band + rejection
                if (
                    rsi[i - 1] < rsi_oversold
                    and low[i - 1] <= lower_band[i - 1]
                    and open_price[i] > low[i - 1]
                ):
                    entry_long[i] = True

                # Short: RSI overbought + price at/above upper band + rejection
                if (
                    rsi[i - 1] > rsi_overbought
                    and high[i - 1] >= upper_band[i - 1]
                    and open_price[i] < high[i - 1]
                ):
                    entry_short[i] = True

            signals["entry_long"] = entry_long
            signals["entry_short"] = entry_short

        else:
            # Pandas fallback
            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            open_price = df["Open"]

            # RSI
            delta = close.diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
            rs = gain / loss
            rsi = 100 - (100 / (1 + rs))

            # EMA and ATR
            ema = close.ewm(span=ema_period, adjust=False).mean()

            # True Range
            tr = pd.concat(
                [
                    high - low,
                    (high - close.shift()).abs(),
                    (low - close.shift()).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr = tr.ewm(span=atr_period, adjust=False).mean()

            # Bands
            upper_band = ema + (atr * band_mult)
            lower_band = ema - (atr * band_mult)

            # Signals
            rsi_prev = rsi.shift(1)
            low_prev = low.shift(1)
            high_prev = high.shift(1)
            lower_band_prev = lower_band.shift(1)
            upper_band_prev = upper_band.shift(1)

            signals["entry_long"] = (
                (rsi_prev < rsi_oversold)
                & (low_prev <= lower_band_prev)
                & (open_price > low_prev)
            )

            signals["entry_short"] = (
                (rsi_prev > rsi_overbought)
                & (high_prev >= upper_band_prev)
                & (open_price < high_prev)
            )

        return signals
