"""Mean Reversion (RSI) Strategy."""

import pandas as pd
from . import BaseStrategy


class MeanReversionStrategy(BaseStrategy):
    """
    RSI Mean Reversion Strategy.

    Bets on price returning to average after extreme moves.
    Long when RSI is oversold, short when overbought.
    Works best in ranging/choppy markets.
    """

    name = "mr"
    category = "mean_reversion"
    best_families = ["rates", "indices"]

    parameter_schema = {
        "rsi_period": {"type": "int", "min": 7, "max": 21, "default": 14},
        "rsi_upper": {"type": "float", "min": 60, "max": 85, "default": 70},
        "rsi_lower": {"type": "float", "min": 15, "max": 40, "default": 30},
        "tp_ticks": {"type": "int", "min": 4, "max": 200, "default": 40},
        "sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20},
    }

    def generate_signals(self, df: pd.DataFrame, params: dict) -> pd.DataFrame:
        """Generate RSI mean reversion entry signals."""
        close = df["Close"]

        period = int(params.get("rsi_period", 14))
        upper = float(params.get("rsi_upper", 70))
        lower = float(params.get("rsi_lower", 30))

        # Calculate RSI
        delta = close.diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
        rs = gain / loss
        rsi = 100 - (100 / (1 + rs))

        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = rsi < lower
        signals["entry_short"] = rsi > upper

        return signals
