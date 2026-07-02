"""Ralph Trades V3 - Learning Package"""

from .regime import RegimeDetector, RegimeFeatures, create_default_detector
from .bandit import ThompsonSampler, BanditArm, HierarchicalThompsonSampler
from .bayesian import BayesianParamOptimizer, OptimizerCache
from .dsr import (
    deflated_sharpe_ratio,
    dsr_gate_verdict,
    minimum_sharpe_required,
    quick_hurdle,
    apply_dsr_confidence,
    get_dsr_confidence,
)
from .refinement import (
    RefinementOptimizer,
    RefinementResult,
    create_refinement_grid_from_preset,
)
from .sensitivity import (
    SensitivityProfile,
    calculate_robustness_score,
    identify_critical_params,
    create_sensitivity_profile,
    sensitivity_from_refinement_results,
)

__all__ = [
    "RegimeDetector",
    "RegimeFeatures",
    "create_default_detector",
    "ThompsonSampler",
    "BanditArm",
    "HierarchicalThompsonSampler",  # V3.11
    "BayesianParamOptimizer",
    "OptimizerCache",
    "deflated_sharpe_ratio",
    "dsr_gate_verdict",
    "minimum_sharpe_required",
    "quick_hurdle",
    "apply_dsr_confidence",
    "get_dsr_confidence",
    # V3.4.1 Refinement
    "RefinementOptimizer",
    "RefinementResult",
    "create_refinement_grid_from_preset",
    "SensitivityProfile",
    "calculate_robustness_score",
    "identify_critical_params",
    "create_sensitivity_profile",
    "sensitivity_from_refinement_results",
]
