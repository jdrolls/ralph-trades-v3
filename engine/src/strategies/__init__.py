"""
Ralph V3.5 - Modular Strategy Registry

Each strategy is a class inheriting from BaseStrategy.
New strategies can be added by:
1. Create strategy file in this directory
2. Import and register in STRATEGY_REGISTRY
3. Add to database via seed script

V3.7: Multi-Timeframe Support
- Strategies can declare required_timeframes (default: ["1m"])
- generate_signals receives Dict[str, DataFrame] instead of single DataFrame
- Backward compatible: single-timeframe strategies still work
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, List, Union
import pandas as pd


# Default timeframe for backward compatibility
DEFAULT_TIMEFRAME = "1m"


class BaseStrategy(ABC):
    """
    Base class for all trading strategies.

    V3.7: Multi-Timeframe Support
    - Override `required_timeframes` to request additional timeframes
    - `generate_signals` now receives a dict of DataFrames keyed by timeframe
    - For backward compatibility, single-timeframe strategies can still
      receive just df (the 1m data) if required_timeframes = ["1m"]
    """

    name: str
    category: str
    parameter_schema: Dict[str, Any]
    best_families: List[str] = []

    # V3.15: Slippage tier controls the eta (volatility impact) constant
    # Override in subclasses: "aggressive" for scalpers, "pessimistic" for breakout/momentum
    slippage_tier: str = "standard"

    # V3.7: Multi-timeframe support
    # Override this in subclasses to request additional timeframes
    # Example: ["1m", "5m", "15m"] for a strategy using 5m and 15m confirmation
    required_timeframes: List[str] = ["1m"]

    @abstractmethod
    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """
        Generate entry signals from OHLC data and parameters.

        V3.7: Multi-Timeframe Support
        - If required_timeframes == ["1m"], data is a single DataFrame (backward compatible)
        - If required_timeframes has multiple entries, data is Dict[str, DataFrame]

        Args:
            data: Either:
                  - DataFrame with Open, High, Low, Close columns (single timeframe)
                  - Dict mapping timeframe strings to DataFrames (multi-timeframe)
                    Example: {"1m": df_1m, "5m": df_5m, "15m": df_15m}
            params: Dictionary of strategy parameters

        Returns:
            DataFrame with entry_long, entry_short boolean columns
            Index should match the 1m data index for proper backtesting
        """
        pass

    def get_family_param_overrides(self, family: str) -> dict:
        """Return family-specific parameter range overrides."""
        return {}

    def is_multi_timeframe(self) -> bool:
        """Check if this strategy uses multiple timeframes."""
        return len(self.required_timeframes) > 1 or self.required_timeframes != ["1m"]


def extract_df(
    data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], timeframe: str = "1m"
) -> pd.DataFrame:
    """
    Helper to extract a DataFrame from the data argument.

    Supports both old (single DataFrame) and new (Dict) calling conventions.

    Args:
        data: Either a DataFrame or Dict[str, DataFrame]
        timeframe: Which timeframe to extract (default "1m")

    Returns:
        The DataFrame for the requested timeframe
    """
    if isinstance(data, pd.DataFrame):
        return data
    elif isinstance(data, dict):
        if timeframe in data:
            return data[timeframe]
        # Fallback to first available if requested not found
        if data:
            return next(iter(data.values()))
        return pd.DataFrame()
    else:
        raise TypeError(f"Expected DataFrame or Dict, got {type(data)}")


# Import strategy implementations
from .orb import ORBStrategy
from .trend import TrendCrossoverStrategy
from .trend_mtf import TrendMTFStrategy  # V3.7: Multi-timeframe example
from .mr import MeanReversionStrategy
from .donchian import DonchianBreakoutStrategy
from .va import ValueAreaStrategy
from .keltner import KeltnerChannelStrategy
from .bb_squeeze import BollingerSqueezeStrategy
from .stoch_pop import StochasticPopStrategy
from .session_mom import SessionMomentumStrategy

# V3.13: Scalping strategies for Phase 2/3 consistency
from .rsi_bounce import RSIBounceStrategy
from .vwap_bands import VWAPBandsStrategy
from .micro_scalp import MicroScalpStrategy
from .bb_fade import BBFadeStrategy
from .grid_scalp import GridScalpStrategy
from .heartbeat_safety import HeartbeatSafetyStrategy

STRATEGY_REGISTRY: Dict[str, BaseStrategy] = {
    "orb": ORBStrategy(),
    "trend": TrendCrossoverStrategy(),
    "trend_mtf": TrendMTFStrategy(),  # V3.7: Multi-timeframe strategy
    "mr": MeanReversionStrategy(),
    "donchian": DonchianBreakoutStrategy(),
    "va": ValueAreaStrategy(),
    "keltner": KeltnerChannelStrategy(),
    "bb_squeeze": BollingerSqueezeStrategy(),
    "stoch_pop": StochasticPopStrategy(),
    "session_mom": SessionMomentumStrategy(),
    # V3.13: Scalping strategies for Phase 2/3 consistency
    "rsi_bounce": RSIBounceStrategy(),
    "vwap_bands": VWAPBandsStrategy(),
    "micro_scalp": MicroScalpStrategy(),
    "bb_fade": BBFadeStrategy(),
    "grid_scalp": GridScalpStrategy(),
    "heartbeat_safety": HeartbeatSafetyStrategy(),
}


def get_strategy(name: str) -> BaseStrategy:
    """Get strategy instance by name."""
    # Try exact match first (with original name)
    if name in STRATEGY_REGISTRY:
        return STRATEGY_REGISTRY[name]

    # Normalize name to lowercase and strip spaces
    normalized = name.lower().strip().replace("_", "").replace(" ", "")

    # Try normalized match
    if normalized in STRATEGY_REGISTRY:
        return STRATEGY_REGISTRY[normalized]

    # Try matching normalized against normalized keys
    for key, strategy in STRATEGY_REGISTRY.items():
        key_normalized = key.replace("_", "").replace(" ", "")
        if key_normalized == normalized:
            return strategy

    # Alias mappings for backwards compatibility
    aliases = {
        "meanreversion": "mr",
        "rsimr": "mr",
        "rsi": "mr",
        "mean": "mr",
        "trendcrossover": "trend",
        "emacrossover": "trend",
        "ema": "trend",
        "orbbreakout": "orb",
        "openingrange": "orb",
        "breakout": "orb",
        "donchianbreakout": "donchian",
        "channel": "donchian",
        "turtle": "donchian",
        "valuearea": "va",
        "volume": "va",
    }

    if normalized in aliases:
        return STRATEGY_REGISTRY[aliases[normalized]]

    # Try partial match (for backwards compatibility with old names)
    # Be more careful - only match if it's a proper prefix/suffix
    for key, strategy in STRATEGY_REGISTRY.items():
        key_normalized = key.replace("_", "")
        if key_normalized in normalized or normalized in key_normalized:
            return strategy

    raise ValueError(
        f"Unknown strategy: {name}. Available: {list(STRATEGY_REGISTRY.keys())}"
    )


def register_strategy(name: str, strategy: BaseStrategy):
    """Register a new strategy at runtime."""
    STRATEGY_REGISTRY[name] = strategy


def list_strategies() -> List[str]:
    """List all registered strategy names."""
    return list(STRATEGY_REGISTRY.keys())


def strategy_exists(name: str) -> bool:
    """Check if a strategy is registered."""
    normalized = name.lower().strip()
    if normalized in STRATEGY_REGISTRY:
        return True
    for key in STRATEGY_REGISTRY:
        if key in normalized or normalized in key:
            return True
    return False
