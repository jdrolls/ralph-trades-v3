"""
Ralph Trades V3.10 - Numba Indicator Library

High-performance technical indicators compiled to native machine code.
These are 10-50x faster than pandas equivalents.

Usage:
    from src.indicators.numba_lib import ema_numba, rsi_numba, generate_ema_crossover_signals

    # Individual indicators
    ema = ema_numba(close_array, span=9)
    rsi = rsi_numba(close_array, period=14)

    # Complete signal generation
    entry_long, entry_short = generate_ema_crossover_signals(close_array, fast=9, slow=21)
"""

import numpy as np
from numba import njit
from typing import Tuple


# ==============================================================================
# Core Indicators
# ==============================================================================


@njit(cache=True)
def ema_numba(close: np.ndarray, span: int) -> np.ndarray:
    """
    Exponential Moving Average - Numba optimized.

    10-20x faster than pandas .ewm().mean()

    Args:
        close: Price array
        span: EMA period

    Returns:
        EMA values array
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)

    if n == 0:
        return result

    alpha = 2.0 / (span + 1)
    result[0] = close[0]

    for i in range(1, n):
        result[i] = alpha * close[i] + (1.0 - alpha) * result[i - 1]

    return result


@njit(cache=True)
def sma_numba(close: np.ndarray, window: int) -> np.ndarray:
    """
    Simple Moving Average - Numba optimized.

    10x faster than pandas .rolling().mean()

    Args:
        close: Price array
        window: SMA period

    Returns:
        SMA values array (first window-1 values are NaN)
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    if n < window:
        return result

    # First SMA value
    total = 0.0
    for i in range(window):
        total += close[i]
    result[window - 1] = total / window

    # Rolling sum for rest
    for i in range(window, n):
        total = total - close[i - window] + close[i]
        result[i] = total / window

    return result


@njit(cache=True)
def std_numba(close: np.ndarray, window: int) -> np.ndarray:
    """
    Rolling Standard Deviation - Numba optimized.

    Args:
        close: Price array
        window: Period

    Returns:
        Standard deviation array
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    if n < window:
        return result

    for i in range(window - 1, n):
        segment = close[i - window + 1 : i + 1]
        mean = 0.0
        for j in range(window):
            mean += segment[j]
        mean /= window

        variance = 0.0
        for j in range(window):
            diff = segment[j] - mean
            variance += diff * diff
        variance /= window

        result[i] = np.sqrt(variance)

    return result


@njit(cache=True)
def rsi_numba(close: np.ndarray, period: int) -> np.ndarray:
    """
    Relative Strength Index - Numba optimized.

    15x faster than pandas implementation.
    Uses Wilder's smoothing method (same as standard RSI).

    Args:
        close: Price array
        period: RSI period (typically 14)

    Returns:
        RSI values array (0-100 scale)
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    if n < period + 1:
        return result

    # Calculate price changes
    delta = np.empty(n, dtype=np.float64)
    delta[0] = 0.0
    for i in range(1, n):
        delta[i] = close[i] - close[i - 1]

    # Separate gains and losses
    gains = np.zeros(n, dtype=np.float64)
    losses = np.zeros(n, dtype=np.float64)

    for i in range(1, n):
        if delta[i] > 0:
            gains[i] = delta[i]
        else:
            losses[i] = -delta[i]

    # First average (simple average)
    avg_gain = 0.0
    avg_loss = 0.0
    for i in range(1, period + 1):
        avg_gain += gains[i]
        avg_loss += losses[i]
    avg_gain /= period
    avg_loss /= period

    # First RSI value
    if avg_loss == 0:
        result[period] = 100.0
    else:
        rs = avg_gain / avg_loss
        result[period] = 100.0 - (100.0 / (1.0 + rs))

    # Subsequent values using Wilder's smoothing
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

        if avg_loss == 0:
            result[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            result[i] = 100.0 - (100.0 / (1.0 + rs))

    return result


@njit(cache=True)
def atr_numba(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int
) -> np.ndarray:
    """
    Average True Range - Numba optimized.

    Args:
        high: High prices
        low: Low prices
        close: Close prices
        period: ATR period

    Returns:
        ATR values array
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    if n < period + 1:
        return result

    # Calculate True Range
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]

    for i in range(1, n):
        hl = high[i] - low[i]
        hc = abs(high[i] - close[i - 1])
        lc = abs(low[i] - close[i - 1])
        tr[i] = max(hl, max(hc, lc))

    # First ATR (simple average)
    total = 0.0
    for i in range(period):
        total += tr[i]
    result[period - 1] = total / period

    # Subsequent ATRs (Wilder's smoothing)
    for i in range(period, n):
        result[i] = (result[i - 1] * (period - 1) + tr[i]) / period

    return result


@njit(cache=True)
def stochastic_numba(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, k_period: int, d_period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Stochastic Oscillator - Numba optimized.

    Args:
        high: High prices
        low: Low prices
        close: Close prices
        k_period: %K period (typically 14)
        d_period: %D smoothing period (typically 3)

    Returns:
        Tuple of (%K array, %D array)
    """
    n = len(close)
    k = np.empty(n, dtype=np.float64)
    d = np.empty(n, dtype=np.float64)
    k[:] = np.nan
    d[:] = np.nan

    if n < k_period:
        return k, d

    # Calculate %K
    for i in range(k_period - 1, n):
        highest = high[i]
        lowest = low[i]
        for j in range(i - k_period + 1, i + 1):
            if high[j] > highest:
                highest = high[j]
            if low[j] < lowest:
                lowest = low[j]

        if highest == lowest:
            k[i] = 50.0
        else:
            k[i] = 100.0 * (close[i] - lowest) / (highest - lowest)

    # Calculate %D (SMA of %K)
    if n >= k_period + d_period - 1:
        for i in range(k_period + d_period - 2, n):
            total = 0.0
            count = 0
            for j in range(i - d_period + 1, i + 1):
                if not np.isnan(k[j]):
                    total += k[j]
                    count += 1
            if count > 0:
                d[i] = total / count

    return k, d


@njit(cache=True)
def bollinger_bands_numba(
    close: np.ndarray, period: int, std_dev: float
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Bollinger Bands - Numba optimized.

    Args:
        close: Close prices
        period: SMA period (typically 20)
        std_dev: Standard deviation multiplier (typically 2.0)

    Returns:
        Tuple of (upper_band, middle_band, lower_band)
    """
    n = len(close)
    upper = np.empty(n, dtype=np.float64)
    middle = np.empty(n, dtype=np.float64)
    lower = np.empty(n, dtype=np.float64)
    upper[:] = np.nan
    middle[:] = np.nan
    lower[:] = np.nan

    if n < period:
        return upper, middle, lower

    for i in range(period - 1, n):
        # Calculate SMA
        total = 0.0
        for j in range(i - period + 1, i + 1):
            total += close[j]
        sma = total / period

        # Calculate standard deviation
        variance = 0.0
        for j in range(i - period + 1, i + 1):
            diff = close[j] - sma
            variance += diff * diff
        std = np.sqrt(variance / period)

        middle[i] = sma
        upper[i] = sma + std_dev * std
        lower[i] = sma - std_dev * std

    return upper, middle, lower


@njit(cache=True)
def donchian_channel_numba(
    high: np.ndarray, low: np.ndarray, period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Donchian Channel - Numba optimized.

    Args:
        high: High prices
        low: Low prices
        period: Lookback period

    Returns:
        Tuple of (upper_channel, lower_channel)
    """
    n = len(high)
    upper = np.empty(n, dtype=np.float64)
    lower = np.empty(n, dtype=np.float64)
    upper[:] = np.nan
    lower[:] = np.nan

    if n < period:
        return upper, lower

    for i in range(period - 1, n):
        highest = high[i - period + 1]
        lowest = low[i - period + 1]
        for j in range(i - period + 2, i + 1):
            if high[j] > highest:
                highest = high[j]
            if low[j] < lowest:
                lowest = low[j]
        upper[i] = highest
        lower[i] = lowest

    return upper, lower


@njit(cache=True)
def keltner_channel_numba(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int, atr_mult: float
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Keltner Channel - Numba optimized.

    Args:
        high: High prices
        low: Low prices
        close: Close prices
        period: EMA/ATR period
        atr_mult: ATR multiplier

    Returns:
        Tuple of (upper_channel, middle_ema, lower_channel)
    """
    n = len(close)

    # Calculate EMA
    middle = ema_numba(close, period)

    # Calculate ATR
    atr = atr_numba(high, low, close, period)

    # Calculate bands
    upper = np.empty(n, dtype=np.float64)
    lower = np.empty(n, dtype=np.float64)

    for i in range(n):
        if np.isnan(atr[i]):
            upper[i] = np.nan
            lower[i] = np.nan
        else:
            upper[i] = middle[i] + atr_mult * atr[i]
            lower[i] = middle[i] - atr_mult * atr[i]

    return upper, middle, lower


@njit(cache=True)
def zscore_numba(close: np.ndarray, window: int) -> np.ndarray:
    """
    Z-Score - Numba optimized.

    Args:
        close: Close prices
        window: Lookback period

    Returns:
        Z-score values array
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    if n < window:
        return result

    for i in range(window - 1, n):
        # Calculate mean
        total = 0.0
        for j in range(i - window + 1, i + 1):
            total += close[j]
        mean = total / window

        # Calculate std
        variance = 0.0
        for j in range(i - window + 1, i + 1):
            diff = close[j] - mean
            variance += diff * diff
        std = np.sqrt(variance / window)

        if std == 0:
            result[i] = 0.0
        else:
            result[i] = (close[i] - mean) / std

    return result


@njit(cache=True)
def momentum_numba(close: np.ndarray, period: int) -> np.ndarray:
    """
    Price Momentum - Numba optimized.

    Args:
        close: Close prices
        period: Momentum period

    Returns:
        Momentum values (price difference)
    """
    n = len(close)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    for i in range(period, n):
        result[i] = close[i] - close[i - period]

    return result


@njit(cache=True)
def rolling_high_numba(high: np.ndarray, period: int) -> np.ndarray:
    """
    Rolling Highest High - Numba optimized.

    Args:
        high: High prices
        period: Lookback period

    Returns:
        Rolling max values (shifted by 1 for signal generation)
    """
    n = len(high)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    for i in range(period, n):
        highest = high[i - period]
        for j in range(i - period + 1, i):  # Exclude current bar
            if high[j] > highest:
                highest = high[j]
        result[i] = highest

    return result


@njit(cache=True)
def rolling_low_numba(low: np.ndarray, period: int) -> np.ndarray:
    """
    Rolling Lowest Low - Numba optimized.

    Args:
        low: Low prices
        period: Lookback period

    Returns:
        Rolling min values (shifted by 1 for signal generation)
    """
    n = len(low)
    result = np.empty(n, dtype=np.float64)
    result[:] = np.nan

    for i in range(period, n):
        lowest = low[i - period]
        for j in range(i - period + 1, i):  # Exclude current bar
            if low[j] < lowest:
                lowest = low[j]
        result[i] = lowest

    return result


# ==============================================================================
# Complete Signal Generators (Strategy-Ready)
# ==============================================================================


@njit(cache=True)
def generate_ema_crossover_signals(
    close: np.ndarray, fast_period: int, slow_period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate EMA crossover signals - complete Numba implementation.

    Args:
        close: Close prices
        fast_period: Fast EMA period
        slow_period: Slow EMA period

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    if n < slow_period + 1:
        return entry_long, entry_short

    # Calculate EMAs
    ema_fast = ema_numba(close, fast_period)
    ema_slow = ema_numba(close, slow_period)

    # Generate crossover signals
    for i in range(1, n):
        # Long: fast crosses above slow
        if ema_fast[i] > ema_slow[i] and ema_fast[i - 1] <= ema_slow[i - 1]:
            entry_long[i] = True
        # Short: fast crosses below slow
        elif ema_fast[i] < ema_slow[i] and ema_fast[i - 1] >= ema_slow[i - 1]:
            entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_rsi_signals(
    close: np.ndarray, period: int, upper: float, lower: float
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate RSI oversold/overbought signals - complete Numba implementation.

    Args:
        close: Close prices
        period: RSI period
        upper: Overbought threshold (e.g., 70)
        lower: Oversold threshold (e.g., 30)

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    rsi = rsi_numba(close, period)

    for i in range(n):
        if not np.isnan(rsi[i]):
            if rsi[i] < lower:
                entry_long[i] = True
            elif rsi[i] > upper:
                entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_zscore_signals(
    close: np.ndarray, window: int, dev: float
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate Z-Score mean reversion signals.

    Args:
        close: Close prices
        window: Lookback window
        dev: Standard deviation threshold

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    zscore = zscore_numba(close, window)

    for i in range(n):
        if not np.isnan(zscore[i]):
            if zscore[i] < -dev:
                entry_long[i] = True
            elif zscore[i] > dev:
                entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_breakout_signals(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate breakout signals (ORB/Donchian style).

    Long when price breaks above previous period high.
    Short when price breaks below previous period low.

    Args:
        high: High prices
        low: Low prices
        close: Close prices
        period: Lookback period

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    rolling_high = rolling_high_numba(high, period)
    rolling_low = rolling_low_numba(low, period)

    for i in range(n):
        if not np.isnan(rolling_high[i]) and not np.isnan(rolling_low[i]):
            if close[i] > rolling_high[i]:
                entry_long[i] = True
            elif close[i] < rolling_low[i]:
                entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_stochastic_signals(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    k_period: int,
    d_period: int,
    upper: float,
    lower: float,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate Stochastic pop signals.

    Long when %K crosses above lower from oversold.
    Short when %K crosses below upper from overbought.

    Args:
        high, low, close: Price arrays
        k_period: %K period
        d_period: %D period
        upper: Overbought threshold
        lower: Oversold threshold

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    k, d = stochastic_numba(high, low, close, k_period, d_period)

    for i in range(1, n):
        if np.isnan(k[i]) or np.isnan(k[i - 1]):
            continue

        # Long: %K crosses above oversold
        if k[i] > lower and k[i - 1] <= lower:
            entry_long[i] = True
        # Short: %K crosses below overbought
        elif k[i] < upper and k[i - 1] >= upper:
            entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_bollinger_squeeze_signals(
    close: np.ndarray, period: int, std_dev: float, squeeze_threshold: float
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate Bollinger Squeeze breakout signals.

    Enters when bandwidth is tight (squeeze) and price breaks out.

    Args:
        close: Close prices
        period: BB period
        std_dev: BB standard deviation
        squeeze_threshold: Bandwidth threshold for squeeze detection

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    upper, middle, lower = bollinger_bands_numba(close, period, std_dev)

    for i in range(1, n):
        if np.isnan(upper[i]) or np.isnan(lower[i]) or np.isnan(middle[i]):
            continue

        # Calculate bandwidth
        bandwidth = (upper[i] - lower[i]) / middle[i] if middle[i] != 0 else 0

        # Check for squeeze (low bandwidth)
        if bandwidth < squeeze_threshold:
            # Breakout direction based on close position relative to bands
            if close[i] > upper[i]:
                entry_long[i] = True
            elif close[i] < lower[i]:
                entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_keltner_signals(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int, atr_mult: float
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate Keltner Channel breakout signals.

    Args:
        high, low, close: Price arrays
        period: Channel period
        atr_mult: ATR multiplier

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    upper, middle, lower = keltner_channel_numba(high, low, close, period, atr_mult)

    for i in range(1, n):
        if np.isnan(upper[i]) or np.isnan(lower[i]):
            continue

        # Breakout signals
        if close[i] > upper[i] and close[i - 1] <= upper[i - 1]:
            entry_long[i] = True
        elif close[i] < lower[i] and close[i - 1] >= lower[i - 1]:
            entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_donchian_signals(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate Donchian Channel breakout signals.

    Args:
        high, low, close: Price arrays
        period: Channel period

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    upper, lower = donchian_channel_numba(high, low, period)

    for i in range(1, n):
        if np.isnan(upper[i - 1]) or np.isnan(lower[i - 1]):
            continue

        # Break above previous upper channel
        if close[i] > upper[i - 1]:
            entry_long[i] = True
        # Break below previous lower channel
        elif close[i] < lower[i - 1]:
            entry_short[i] = True

    return entry_long, entry_short


@njit(cache=True)
def generate_momentum_signals(
    close: np.ndarray, period: int
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Generate simple momentum signals.

    Args:
        close: Close prices
        period: Momentum period

    Returns:
        Tuple of (entry_long, entry_short) boolean arrays
    """
    n = len(close)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)

    mom = momentum_numba(close, period)

    for i in range(1, n):
        if np.isnan(mom[i]) or np.isnan(mom[i - 1]):
            continue

        # Momentum turns positive
        if mom[i] > 0 and mom[i - 1] <= 0:
            entry_long[i] = True
        # Momentum turns negative
        elif mom[i] < 0 and mom[i - 1] >= 0:
            entry_short[i] = True

    return entry_long, entry_short


# ==============================================================================
# Utility Functions
# ==============================================================================


@njit(cache=True)
def crossover(series1: np.ndarray, series2: np.ndarray) -> np.ndarray:
    """
    Detect crossover: series1 crosses above series2.

    Args:
        series1: First series
        series2: Second series

    Returns:
        Boolean array where True indicates crossover
    """
    n = len(series1)
    result = np.zeros(n, dtype=np.bool_)

    for i in range(1, n):
        if series1[i] > series2[i] and series1[i - 1] <= series2[i - 1]:
            result[i] = True

    return result


@njit(cache=True)
def crossunder(series1: np.ndarray, series2: np.ndarray) -> np.ndarray:
    """
    Detect crossunder: series1 crosses below series2.

    Args:
        series1: First series
        series2: Second series

    Returns:
        Boolean array where True indicates crossunder
    """
    n = len(series1)
    result = np.zeros(n, dtype=np.bool_)

    for i in range(1, n):
        if series1[i] < series2[i] and series1[i - 1] >= series2[i - 1]:
            result[i] = True

    return result
