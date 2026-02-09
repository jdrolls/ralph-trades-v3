"""VWAP Bands Mean Reversion Strategy - Intraday scalping for Phase 2/3.

V3.13: New "grinder" strategy designed for prop firm consistency rules.

Key characteristics:
- 10-20 trades per day (distributed profits)
- VWAP-based bands reset each session
- Fade extremes, target mean reversion to VWAP
- Best on liquid, mean-reverting instruments

This strategy is specifically designed to pass Phase 2/3 where the 30%
consistency rule prevents any single day from dominating profits.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import rsi_numba, atr_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class VWAPBandsStrategy(BaseStrategy):
    """
    VWAP Bands Mean Reversion Strategy.

    Calculates intraday VWAP with standard deviation bands.
    Fades extremes when price deviates significantly from VWAP.

    Entry Logic (Long):
    1. Price below lower VWAP band (VWAP - N * stddev)
    2. RSI confirms oversold (optional confirmation)
    3. Session has enough data for VWAP calculation

    Entry Logic (Short):
    1. Price above upper VWAP band (VWAP + N * stddev)
    2. RSI confirms overbought (optional confirmation)
    3. Session has enough data for VWAP calculation

    Exit: Target VWAP or take small fixed profit

    Designed for: Intraday mean reversion, consistency-rule compliance
    Best on: ES, NQ, YM, RTY (indices with clear VWAP reactions)
    """

    name = "vwap_bands"
    category = "mean_reversion"
    best_families = ["indices", "rates"]
    slippage_tier = "aggressive"  # V3.15: Limit-order scalping, ~1 tick/side

    parameter_schema = {
        # Band parameters
        "band_std": {
            "type": "float",
            "min": 1.5,
            "max": 3.5,
            "default": 2.0,
            "description": "Standard deviation multiplier for bands",
        },
        "min_bars": {
            "type": "int",
            "min": 30,
            "max": 120,
            "default": 60,
            "description": "Minimum bars into session before trading",
        },
        # RSI confirmation (optional)
        "use_rsi_confirm": {
            "type": "bool",
            "default": True,
            "description": "Use RSI confirmation for entries",
        },
        "rsi_period": {
            "type": "int",
            "min": 5,
            "max": 14,
            "default": 8,
            "description": "RSI period for confirmation",
        },
        "rsi_oversold": {
            "type": "float",
            "min": 25,
            "max": 40,
            "default": 35,
            "description": "RSI oversold for long entry",
        },
        "rsi_overbought": {
            "type": "float",
            "min": 60,
            "max": 75,
            "default": 65,
            "description": "RSI overbought for short entry",
        },
        # Trade management
        "tp_ticks": {
            "type": "int",
            "min": 6,
            "max": 30,
            "default": 12,
            "description": "Take profit in ticks",
        },
        "sl_ticks": {
            "type": "int",
            "min": 6,
            "max": 20,
            "default": 10,
            "description": "Stop loss in ticks",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate VWAP bands mean reversion signals."""
        # V3.12: Use base_timeframe from params
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        band_std = float(params.get("band_std", 2.0))
        min_bars = int(params.get("min_bars", 60))
        use_rsi_confirm = params.get("use_rsi_confirm", True)
        rsi_period = int(params.get("rsi_period", 8))
        rsi_oversold = float(params.get("rsi_oversold", 35))
        rsi_overbought = float(params.get("rsi_overbought", 65))

        n = len(df)
        if n < min_bars + 10:
            return signals

        # Get price and volume data
        close = df["Close"].values.astype(np.float64)
        high = df["High"].values.astype(np.float64)
        low = df["Low"].values.astype(np.float64)
        volume = (
            df["Volume"].values.astype(np.float64)
            if "Volume" in df.columns
            else np.ones(n)
        )

        # Typical price for VWAP
        typical_price = (high + low + close) / 3.0

        # Detect session starts (using is_session_close from previous bar or date changes)
        # For simplicity, we'll use date changes as session boundaries
        if hasattr(df.index, "date"):
            dates = pd.Series(df.index.date, index=df.index)
            session_starts = dates != dates.shift(1)
            session_starts.iloc[0] = True
            session_start_idx = np.where(session_starts.values)[0]
        else:
            # Fallback: treat entire dataset as one session
            session_start_idx = np.array([0])

        # Calculate session-based VWAP and bands
        vwap = np.full(n, np.nan)
        vwap_std = np.full(n, np.nan)

        for i, start in enumerate(session_start_idx):
            end = session_start_idx[i + 1] if i + 1 < len(session_start_idx) else n

            # Cumulative VWAP within session
            cum_vol = np.cumsum(volume[start:end])
            cum_pv = np.cumsum(typical_price[start:end] * volume[start:end])

            session_vwap = np.where(
                cum_vol > 0, cum_pv / cum_vol, typical_price[start:end]
            )
            vwap[start:end] = session_vwap

            # Cumulative std of (price - VWAP) using Welford's online algorithm: O(n)
            # Instead of O(n^2) per session from np.std on growing slices
            w_mean = 0.0
            w_m2 = 0.0
            for j in range(start, end):
                count = j - start + 1
                diff = close[j] - vwap[j]
                delta = diff - w_mean
                w_mean += delta / count
                delta2 = diff - w_mean
                w_m2 += delta * delta2
                if count >= 10:
                    vwap_std[j] = np.sqrt(w_m2 / count)
                else:
                    vwap_std[j] = np.nan

        # Calculate bands
        upper_band = vwap + (vwap_std * band_std)
        lower_band = vwap - (vwap_std * band_std)

        # Calculate RSI if needed
        if use_rsi_confirm:
            if USE_NUMBA:
                rsi = rsi_numba(close, rsi_period)
            else:
                delta = pd.Series(close).diff()
                gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
                loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
                rs = gain / loss
                rsi = (100 - (100 / (1 + rs))).values
        else:
            # No RSI filter - always True
            rsi = np.full(n, 50.0)
            rsi_oversold = 100
            rsi_overbought = 0

        # Count bars in session for min_bars filter (vectorized)
        bars_in_session = np.zeros(n, dtype=np.int32)
        for i, start in enumerate(session_start_idx):
            end = session_start_idx[i + 1] if i + 1 < len(session_start_idx) else n
            bars_in_session[start:end] = np.arange(1, end - start + 1)

        # Generate signals (vectorized)
        valid = (
            ~np.isnan(vwap)
            & ~np.isnan(vwap_std)
            & ~np.isnan(rsi)
            & (bars_in_session >= min_bars)
        )
        # Skip bar 0
        valid[0] = False

        entry_long = valid & (close < lower_band) & (rsi < rsi_oversold)
        entry_short = valid & (close > upper_band) & (rsi > rsi_overbought)

        signals["entry_long"] = entry_long
        signals["entry_short"] = entry_short

        return signals
