"""Mean Reversion Strategy - Supports both Z-Score and RSI variants.

V3.10: Uses Numba-compiled indicators for 10-15x faster signal generation.
"""

import numpy as np
import pandas as pd
from typing import Dict, Union
from . import BaseStrategy, extract_df

# V3.10: Import Numba indicators
try:
    from src.indicators.numba_lib import generate_rsi_signals, generate_zscore_signals

    USE_NUMBA = True
except ImportError:
    USE_NUMBA = False


class MeanReversionStrategy(BaseStrategy):
    """
    Mean Reversion Strategy.

    Supports two modes based on parameters:
    1. Z-Score mode (legacy): Uses 'window' and 'dev' parameters
       - Long when price is 'dev' std devs below mean
       - Short when price is 'dev' std devs above mean

    2. RSI mode (current): Uses 'rsi_period', 'rsi_upper', 'rsi_lower'
       - Long when RSI < lower threshold (oversold)
       - Short when RSI > upper threshold (overbought)

    V3.10: 10-15x faster with Numba-compiled indicators.
    """

    name = "mr"
    category = "mean_reversion"
    best_families = ["rates", "indices"]

    parameter_schema = {
        # Z-Score parameters (legacy)
        "window": {
            "type": "int",
            "min": 5,
            "max": 250,
            "default": 20,
            "description": "Lookback period",
        },
        "dev": {
            "type": "float",
            "min": 0.5,
            "max": 5,
            "default": 2.0,
            "description": "Standard deviation multiplier",
        },
        # RSI parameters (current)
        "rsi_period": {"type": "int", "min": 7, "max": 21, "default": 14},
        "rsi_upper": {"type": "float", "min": 60, "max": 85, "default": 70},
        "rsi_lower": {"type": "float", "min": 15, "max": 40, "default": 30},
        # Common
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """Generate mean reversion entry signals."""
        # V3.12: Use base_timeframe from params (set by Bayesian optimizer)
        base_tf = params.get("base_timeframe", "1m")
        df = extract_df(data, base_tf)

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        # Detect mode based on parameters present
        has_zscore_params = "dev" in params and "window" in params
        has_rsi_params = "rsi_period" in params or "rsi_upper" in params

        if has_zscore_params and not has_rsi_params:
            # Z-Score mode (legacy winners)
            window = int(params.get("window", 20))
            dev = float(params.get("dev", 2.0))

            if USE_NUMBA:
                # V3.10: Numba-optimized path
                close = df["Close"].values.astype(np.float64)
                entry_long, entry_short = generate_zscore_signals(close, window, dev)
                signals["entry_long"] = entry_long
                signals["entry_short"] = entry_short
            else:
                # Fallback: pandas path
                close = df["Close"]
                sma = close.rolling(window=window).mean()
                std = close.rolling(window=window).std()
                zscore = (close - sma) / std
                signals["entry_long"] = zscore < -dev
                signals["entry_short"] = zscore > dev
        else:
            # RSI mode (current)
            period = int(params.get("rsi_period", 14))
            upper = float(params.get("rsi_upper", 70))
            lower = float(params.get("rsi_lower", 30))

            if USE_NUMBA:
                # V3.10: Numba-optimized path
                close = df["Close"].values.astype(np.float64)
                entry_long, entry_short = generate_rsi_signals(
                    close, period, upper, lower
                )
                signals["entry_long"] = entry_long
                signals["entry_short"] = entry_short
            else:
                # Fallback: pandas path
                close = df["Close"]
                delta = close.diff()
                gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
                loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
                rs = gain / loss
                rsi = 100 - (100 / (1 + rs))
                signals["entry_long"] = rsi < lower
                signals["entry_short"] = rsi > upper

        return signals
