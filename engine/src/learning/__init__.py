"""Ralph Trades V3 - Learning Package"""

from .regime import RegimeDetector, RegimeFeatures, create_default_detector
from .bandit import ThompsonSampler, BanditArm
from .bayesian import BayesianParamOptimizer, OptimizerCache
from .dsr import (
    deflated_sharpe_ratio,
    minimum_sharpe_required,
    quick_hurdle,
    apply_dsr_confidence,
    get_dsr_confidence,
)

__all__ = [
    "RegimeDetector",
    "RegimeFeatures",
    "create_default_detector",
    "ThompsonSampler",
    "BanditArm",
    "BayesianParamOptimizer",
    "OptimizerCache",
    "deflated_sharpe_ratio",
    "minimum_sharpe_required",
    "quick_hurdle",
    "apply_dsr_confidence",
    "get_dsr_confidence",
]
