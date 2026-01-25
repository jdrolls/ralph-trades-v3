"""
Ralph V3.5 - Modular Strategy Registry

Each strategy is a class inheriting from BaseStrategy.
New strategies can be added by:
1. Create strategy file in this directory
2. Import and register in STRATEGY_REGISTRY
3. Add to database via seed script
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, List
import pandas as pd


class BaseStrategy(ABC):
    """Base class for all trading strategies."""

    name: str
    category: str
    parameter_schema: Dict[str, Any]
    best_families: List[str] = []

    @abstractmethod
    def generate_signals(self, df: pd.DataFrame, params: dict) -> pd.DataFrame:
        """
        Generate entry signals from OHLC data and parameters.

        Args:
            df: DataFrame with Open, High, Low, Close columns
            params: Dictionary of strategy parameters

        Returns:
            DataFrame with entry_long, entry_short boolean columns
        """
        pass

    def get_family_param_overrides(self, family: str) -> dict:
        """Return family-specific parameter range overrides."""
        return {}


# Import strategy implementations
from .orb import ORBStrategy
from .trend import TrendCrossoverStrategy
from .mr import MeanReversionStrategy
from .donchian import DonchianBreakoutStrategy
from .va import ValueAreaStrategy

# These will be added in A3
# from .keltner import KeltnerChannelStrategy
# from .bb_squeeze import BollingerSqueezeStrategy
# from .stoch_pop import StochasticPopStrategy
# from .session_mom import SessionMomentumStrategy

STRATEGY_REGISTRY: Dict[str, BaseStrategy] = {
    "orb": ORBStrategy(),
    "trend": TrendCrossoverStrategy(),
    "mr": MeanReversionStrategy(),
    "donchian": DonchianBreakoutStrategy(),
    "va": ValueAreaStrategy(),
    # Added in A3:
    # "keltner": KeltnerChannelStrategy(),
    # "bb_squeeze": BollingerSqueezeStrategy(),
    # "stoch_pop": StochasticPopStrategy(),
    # "session_mom": SessionMomentumStrategy(),
}


def get_strategy(name: str) -> BaseStrategy:
    """Get strategy instance by name."""
    # Normalize name to lowercase and strip spaces
    normalized = name.lower().strip().replace("_", "").replace(" ", "")

    # Try exact match first
    if normalized in STRATEGY_REGISTRY:
        return STRATEGY_REGISTRY[normalized]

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
    for key, strategy in STRATEGY_REGISTRY.items():
        if key in normalized or normalized in key:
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
