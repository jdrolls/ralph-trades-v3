"""
Vectorized Backtester for Ralph Trades V3.

A lightweight, high-performance backtest engine using NumPy/Pandas.
Optimized for speed in the discovery loop.

V3.6 UPDATE: Added mandatory 4:59 PM ET session close per Apex Trader Funding rules.
All trades MUST be closed by 4:59 PM ET - no overnight holds permitted.

V3.6.1 FIX: Properly converts UTC timestamps to Eastern Time for session close checks.
Data is stored in UTC, so we must convert before comparing to ET session close times.
"""

import pandas as pd
import numpy as np
import structlog
from typing import Dict, Any, Tuple
import pytz

log = structlog.get_logger()

# Eastern timezone for session close checks
EASTERN_TZ = pytz.timezone("America/New_York")

# Apex Trader Funding session close time
# All trades must be closed by 4:59 PM ET
SESSION_CLOSE_HOUR = 16  # 4 PM
SESSION_CLOSE_MINUTE = 59  # :59

# Holiday early close times (hour, minute) - ET
# These are CME early closes where markets close before 4:59 PM
HOLIDAY_EARLY_CLOSES: Dict[str, Tuple[int, int]] = {
    # Format: "YYYY-MM-DD": (hour, minute)
    # 2025 Early Closes
    "2025-01-20": (13, 0),  # MLK Day Eve (if applicable)
    "2025-05-23": (13, 0),  # Friday before Memorial Day
    "2025-07-03": (13, 0),  # July 3rd
    "2025-11-26": (13, 0),  # Day before Thanksgiving
    "2025-12-24": (13, 0),  # Christmas Eve
    "2025-12-31": (13, 0),  # New Year's Eve
    # 2026 Early Closes
    "2026-01-19": (13, 0),  # MLK Day Eve
    "2026-05-22": (13, 0),  # Friday before Memorial Day
    "2026-07-02": (13, 0),  # Day before July 4th (observed)
    "2026-11-25": (13, 0),  # Day before Thanksgiving
    "2026-12-24": (13, 0),  # Christmas Eve
    "2026-12-31": (13, 0),  # New Year's Eve
}


def get_session_close_time(bar_date: str) -> Tuple[int, int]:
    """
    Get the session close time for a given date.

    Args:
        bar_date: Date string in YYYY-MM-DD format

    Returns:
        Tuple of (hour, minute) for session close in ET
    """
    if bar_date in HOLIDAY_EARLY_CLOSES:
        return HOLIDAY_EARLY_CLOSES[bar_date]
    return (SESSION_CLOSE_HOUR, SESSION_CLOSE_MINUTE)


class VectorizedBacktester:
    """
    Fast vectorized backtester for strategy discovery.

    V3.6: Enforces Apex Trader Funding session close rules.
    All positions must be closed by 4:59 PM ET (or earlier on holidays).
    """

    def __init__(self, instrument_config: Dict[str, Any]):
        """
        Args:
            instrument_config: Dict containing tick_size, point_value, fee
        """
        self.tick_size = instrument_config.get("tick_size", 0.25)
        self.point_value = instrument_config.get("point_value", 20.0)
        self.fee = instrument_config.get("fee", 4.0)  # Round trip
        self.eta = instrument_config.get(
            "slippage_eta", 0.1
        )  # Volatility impact constant

    def run(
        self, data: pd.DataFrame, signals: pd.DataFrame, tp_ticks: int, sl_ticks: int
    ) -> pd.DataFrame:
        """
        Execute trades based on signals.

        V3.6: Enforces 4:59 PM ET session close per Apex rules.

        Args:
            data: DataFrame with Open, High, Low, Close (1m bars)
            signals: DataFrame with 'entry_long', 'entry_short', 'exit_long', 'exit_short' (bools)
            tp_ticks: Take Profit in ticks
            sl_ticks: Stop Loss in ticks

        Returns:
            DataFrame of trades with CloseTime, Profit, MAE
        """
        # Prepare arrays for speed
        opens = data["Open"].values
        highs = data["High"].values
        lows = data["Low"].values
        closes = data["Close"].values
        times = data.index.values

        # Pre-calc volatility for slippage model (Simple 14-period ATR proxy)
        # TR = max(H-L, |H-Cp|, |L-Cp|)
        h_l = highs - lows
        h_cp = np.abs(highs - np.roll(closes, 1))
        l_cp = np.abs(lows - np.roll(closes, 1))
        tr = np.maximum(h_l, np.maximum(h_cp, l_cp))

        # Rolling mean normalized by price
        # Using pandas for rolling, then back to numpy
        vol_series = pd.Series(tr).rolling(window=14, min_periods=1).mean()
        volatility = (vol_series / pd.Series(opens)).fillna(0.001).values

        entry_long = signals["entry_long"].values
        entry_short = signals["entry_short"].values

        # Convert TP/SL to price distance
        tp_dist = tp_ticks * self.tick_size
        sl_dist = sl_ticks * self.tick_size

        trades = []

        i = 0
        n = len(data)

        # State
        position = 0  # 1=Long, -1=Short, 0=Flat
        entry_price = 0.0
        entry_idx = 0

        # V3.8.2: Pre-compute session close flags VECTORIZED (huge speedup!)
        # Convert entire datetime index to Eastern Time once, then compute flags
        times_idx = pd.DatetimeIndex(times)
        if times_idx.tzinfo is None:
            times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
        else:
            times_et = times_idx.tz_convert(EASTERN_TZ)

        # Extract hours and minutes as numpy arrays
        hours = times_et.hour.values
        minutes = times_et.minute.values
        dates = times_et.strftime("%Y-%m-%d").values

        # Pre-compute session close flags for each bar
        # Default: after 16:59 ET
        is_session_close_arr = (hours > SESSION_CLOSE_HOUR) | (
            (hours == SESSION_CLOSE_HOUR) & (minutes >= SESSION_CLOSE_MINUTE)
        )

        # Handle holiday early closes
        for date_str, (close_h, close_m) in HOLIDAY_EARLY_CLOSES.items():
            mask = dates == date_str
            if mask.any():
                is_session_close_arr[mask] = (hours[mask] > close_h) | (
                    (hours[mask] == close_h) & (minutes[mask] >= close_m)
                )

        while i < n - 1:  # Stop one bar early to allow exit check
            is_session_close = is_session_close_arr[i]

            # Skip entry signals after session close time
            if is_session_close and position == 0:
                i += 1
                continue

            # Skip until signal if flat
            if position == 0:
                if entry_long[i]:
                    position = 1
                    # Entry Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    entry_price = opens[i + 1] * (1 + impact)  # Pay more

                    entry_idx = i + 1
                    i += 1
                    continue
                elif entry_short[i]:
                    position = -1
                    # Entry Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    entry_price = opens[i + 1] * (1 - impact)  # Sell less

                    entry_idx = i + 1
                    i += 1
                    continue
                else:
                    i += 1
                    continue

            # Manage Position
            # Check OHLC of current bar (i) to see if TP/SL hit
            # Note: We entered at Open of entry_idx. We start checking from entry_idx.

            current_high = highs[i]
            current_low = lows[i]
            current_close = closes[i]

            # 1. Check Stops/Targets
            exit_price = 0.0
            exit_reason = ""
            mae = 0.0

            if position == 1:
                stop_price = entry_price - sl_dist
                target_price = entry_price + tp_dist

                # Check Low for Stop
                if current_low <= stop_price:
                    # SL Slippage (Market Order)
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = stop_price * (1 - impact)  # Sell lower

                    exit_reason = "SL"
                    mae = sl_dist  # Max Adverse Excursion hit stop
                # Check High for Target
                elif current_high >= target_price:
                    exit_price = target_price  # Limit Order (No slippage)
                    exit_reason = "TP"
                    # Approximate MAE for winning trade
                    mae = max(0.0, entry_price - current_low)
                # V3.6: Check Session Close (APEX RULE - 4:59 PM ET)
                elif is_session_close:
                    # Must exit at session close - use close price with slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = current_close * (1 - impact)  # Market order to exit
                    exit_reason = "SESSION_CLOSE"
                    mae = max(0.0, entry_price - current_low)

            elif position == -1:
                stop_price = entry_price + sl_dist
                target_price = entry_price - tp_dist

                # Check High for Stop
                if current_high >= stop_price:
                    # SL Slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = stop_price * (1 + impact)  # Buy higher

                    exit_reason = "SL"
                    mae = sl_dist
                # Check Low for Target
                elif current_low <= target_price:
                    exit_price = target_price
                    exit_reason = "TP"
                    mae = max(0.0, current_high - entry_price)
                # V3.6: Check Session Close (APEX RULE - 4:59 PM ET)
                elif is_session_close:
                    # Must exit at session close - use close price with slippage
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = current_close * (1 + impact)  # Market order to cover
                    exit_reason = "SESSION_CLOSE"
                    mae = max(0.0, current_high - entry_price)

            # Process Exit
            if exit_price != 0.0:
                pnl_points = (
                    (exit_price - entry_price)
                    if position == 1
                    else (entry_price - exit_price)
                )
                pnl_dollar = (pnl_points * self.point_value) - self.fee

                trades.append(
                    {
                        "EntryTime": pd.Timestamp(times[entry_idx]),  # Entry bar time
                        "ExitTime": pd.Timestamp(times[i]),  # Exit on this bar
                        "Direction": "Long" if position == 1 else "Short",
                        "EntryPrice": entry_price,
                        "ExitPrice": exit_price,
                        "ExitReason": exit_reason,
                        "Profit": pnl_dollar,
                        "MAE": mae * self.point_value,
                        "Duration": i - entry_idx,
                    }
                )

                position = 0
                entry_price = 0.0

            i += 1

        # V3.6: Handle any position still open at end of data
        # This shouldn't happen in production since we enforce session close,
        # but handle edge case where data ends mid-session
        if position != 0:
            i = n - 1
            current_close = closes[i]
            vol = volatility[i]
            impact = self.eta * vol

            if position == 1:
                exit_price = current_close * (1 - impact)
                mae = max(0.0, entry_price - lows[i])
            else:
                exit_price = current_close * (1 + impact)
                mae = max(0.0, highs[i] - entry_price)

            pnl_points = (
                (exit_price - entry_price)
                if position == 1
                else (entry_price - exit_price)
            )
            pnl_dollar = (pnl_points * self.point_value) - self.fee

            trades.append(
                {
                    "EntryTime": pd.Timestamp(times[entry_idx]),
                    "ExitTime": pd.Timestamp(times[i]),
                    "Direction": "Long" if position == 1 else "Short",
                    "EntryPrice": entry_price,
                    "ExitPrice": exit_price,
                    "ExitReason": "DATA_END",
                    "Profit": pnl_dollar,
                    "MAE": mae * self.point_value,
                    "Duration": i - entry_idx,
                }
            )

        df = pd.DataFrame(trades)

        # Add CloseTime alias for Apex simulator compatibility
        if not df.empty and "ExitTime" in df.columns:
            df["CloseTime"] = df["ExitTime"]

        return df


# Numba Optimized Version (Optional - for V4.1)
