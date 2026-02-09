"""Value Area Strategy - Session VWAP with ATR bands mean reversion.

V3.15: Complete rewrite from SMA+std to session-resetting VWAP + ATR bands.

The old implementation was functionally identical to `mr` (both used SMA + std_dev * mult).
This version tests a genuinely different hypothesis: volume-weighted fair value (VWAP)
with volatility-based bands (ATR), which captures different market microstructure.

Key differences from vwap_bands (scalper):
- Uses ATR bands instead of std-dev bands (adaptive to volatility regimes)
- Wider targets/stops for swing-style trades (not scalping)
- Standard slippage tier (market orders, not limit orders)
- Best families include metals/energy (not just indices)
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import atr_numba, rsi_numba

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class ValueAreaStrategy(BaseStrategy):
    """
    Value Area Strategy - VWAP + ATR Bands Mean Reversion.

    Uses session-resetting VWAP as fair value anchor with ATR-based bands.
    Trades reversion when price deviates beyond ATR bands from VWAP.

    Entry Logic (Long):
    1. Price below lower band (VWAP - ATR * multiplier)
    2. RSI confirms oversold
    3. Session has enough data for stable VWAP

    Entry Logic (Short):
    1. Price above upper band (VWAP + ATR * multiplier)
    2. RSI confirms overbought
    3. Session has enough data for stable VWAP

    Exit: Fixed tick-based TP/SL

    Designed for: Swing-style mean reversion with volume-weighted anchoring
    Best on: ES, NQ, GC, CL (liquid instruments with clear VWAP reactions)
    """

    name = "va"
    category = "mean_reversion"
    best_families = ["indices", "metals", "energy"]

    parameter_schema = {
        # ATR band parameters
        "atr_period": {
            "type": "int",
            "min": 10,
            "max": 30,
            "default": 14,
            "description": "ATR period for band width",
        },
        "band_mult": {
            "type": "float",
            "min": 1.0,
            "max": 3.0,
            "default": 1.5,
            "description": "ATR multiplier for VWAP bands",
        },
        # Session / VWAP
        "min_session_bars": {
            "type": "int",
            "min": 20,
            "max": 120,
            "default": 60,
            "description": "Minimum bars into session before trading",
        },
        # RSI confirmation
        "rsi_period": {
            "type": "int",
            "min": 5,
            "max": 21,
            "default": 14,
            "description": "RSI period for confirmation",
        },
        "rsi_oversold": {
            "type": "float",
            "min": 20,
            "max": 40,
            "default": 30,
            "description": "RSI oversold threshold for long entries",
        },
        "rsi_overbought": {
            "type": "float",
            "min": 60,
            "max": 80,
            "default": 70,
            "description": "RSI overbought threshold for short entries",
        },
        # Trade management
        "tp_ticks": {
            "type": "int",
            "min": 10,
            "max": 200,
            "default": 40,
            "description": "Take profit in ticks",
        },
        "sl_ticks": {
            "type": "int",
            "min": 8,
            "max": 100,
            "default": 25,
            "description": "Stop loss in ticks",
        },
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate VWAP + ATR band reversion signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Extract parameters
        atr_period = int(params.get("atr_period", 14))
        band_mult = float(params.get("band_mult", 1.5))
        min_session_bars = int(params.get("min_session_bars", 60))
        rsi_period = int(params.get("rsi_period", 14))
        rsi_oversold = float(params.get("rsi_oversold", 30))
        rsi_overbought = float(params.get("rsi_overbought", 70))

        n = len(df)
        if n < min_session_bars + atr_period + 10:
            return signals

        # Get OHLCV data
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

        # --- Session-resetting VWAP ---
        # Detect session boundaries via date changes
        if hasattr(df.index, "date"):
            dates = pd.Series(df.index.date, index=df.index)
            session_starts = dates != dates.shift(1)
            session_starts.iloc[0] = True
            session_start_idx = np.where(session_starts.values)[0]
        else:
            session_start_idx = np.array([0])

        vwap = np.full(n, np.nan)
        bars_in_session = np.zeros(n, dtype=np.int32)

        for i, start in enumerate(session_start_idx):
            end = session_start_idx[i + 1] if i + 1 < len(session_start_idx) else n

            # Cumulative VWAP within session
            cum_vol = np.cumsum(volume[start:end])
            cum_pv = np.cumsum(typical_price[start:end] * volume[start:end])

            session_vwap = np.where(
                cum_vol > 0, cum_pv / cum_vol, typical_price[start:end]
            )
            vwap[start:end] = session_vwap

            # Track bars into session
            for j in range(start, end):
                bars_in_session[j] = j - start + 1

        # --- ATR for band width ---
        if USE_NUMBA:
            atr = atr_numba(high, low, close, atr_period)
            rsi = rsi_numba(close, rsi_period)
        else:
            # Pandas fallback for ATR
            tr = np.maximum(
                high - low,
                np.maximum(
                    np.abs(high - np.roll(close, 1)),
                    np.abs(low - np.roll(close, 1)),
                ),
            )
            tr[0] = high[0] - low[0]
            atr = pd.Series(tr).rolling(atr_period).mean().values

            # Pandas fallback for RSI
            delta = pd.Series(close).diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
            rs = gain / loss
            rsi = (100 - (100 / (1 + rs))).values

        # --- Bands: VWAP +/- ATR * multiplier ---
        upper_band = vwap + (atr * band_mult)
        lower_band = vwap - (atr * band_mult)

        # --- Generate signals ---
        entry_long = np.zeros(n, dtype=np.bool_)
        entry_short = np.zeros(n, dtype=np.bool_)

        for i in range(1, n):
            if np.isnan(vwap[i]) or np.isnan(atr[i]) or np.isnan(rsi[i]):
                continue

            # Must have enough bars in session for stable VWAP
            if bars_in_session[i] < min_session_bars:
                continue

            # Long: price below lower band + RSI oversold
            if close[i] < lower_band[i] and rsi[i] < rsi_oversold:
                entry_long[i] = True

            # Short: price above upper band + RSI overbought
            if close[i] > upper_band[i] and rsi[i] > rsi_overbought:
                entry_short[i] = True

        signals["entry_long"] = entry_long
        signals["entry_short"] = entry_short

        return signals
