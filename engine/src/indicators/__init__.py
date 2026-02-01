"""
Ralph Trades V3.10 - Numba Indicator Library

High-performance technical indicators compiled to native machine code.
"""

from .numba_lib import (
    # Core indicators
    ema_numba,
    sma_numba,
    std_numba,
    rsi_numba,
    atr_numba,
    stochastic_numba,
    bollinger_bands_numba,
    donchian_channel_numba,
    keltner_channel_numba,
    zscore_numba,
    momentum_numba,
    rolling_high_numba,
    rolling_low_numba,
    # Signal generators
    generate_ema_crossover_signals,
    generate_rsi_signals,
    generate_zscore_signals,
    generate_breakout_signals,
    generate_stochastic_signals,
    generate_bollinger_squeeze_signals,
    generate_keltner_signals,
    generate_donchian_signals,
    generate_momentum_signals,
    # Utilities
    crossover,
    crossunder,
)

__all__ = [
    # Core indicators
    "ema_numba",
    "sma_numba",
    "std_numba",
    "rsi_numba",
    "atr_numba",
    "stochastic_numba",
    "bollinger_bands_numba",
    "donchian_channel_numba",
    "keltner_channel_numba",
    "zscore_numba",
    "momentum_numba",
    "rolling_high_numba",
    "rolling_low_numba",
    # Signal generators
    "generate_ema_crossover_signals",
    "generate_rsi_signals",
    "generate_zscore_signals",
    "generate_breakout_signals",
    "generate_stochastic_signals",
    "generate_bollinger_squeeze_signals",
    "generate_keltner_signals",
    "generate_donchian_signals",
    "generate_momentum_signals",
    # Utilities
    "crossover",
    "crossunder",
]
