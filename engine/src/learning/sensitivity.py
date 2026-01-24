"""
Ralph Trades V3.4.1 - Sensitivity Metrics

Module for calculating and analyzing parameter sensitivity.
Used to understand which strategies are robust vs fragile.
"""

from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import structlog

log = structlog.get_logger()


@dataclass
class SensitivityProfile:
    """
    Parameter sensitivity profile for a strategy.

    Low sensitivity = robust, works across parameter ranges
    High sensitivity = fragile, only works at specific values
    """

    param_sensitivities: dict[str, float]
    overall_robustness: float  # 0-1, higher = more robust
    critical_params: list[str]  # Parameters with sensitivity > threshold
    interpretation: str = ""  # Human-readable summary


def calculate_robustness_score(sensitivities: dict[str, float]) -> float:
    """
    Calculate overall robustness from parameter sensitivities.

    Robustness = 1 / (1 + avg_sensitivity)

    Args:
        sensitivities: Dict of param -> sensitivity score

    Returns:
        Score from 0-1 where 1 = perfectly robust
    """
    if not sensitivities:
        return 1.0

    avg_sensitivity = np.mean(list(sensitivities.values()))
    return 1.0 / (1.0 + avg_sensitivity)


def identify_critical_params(
    sensitivities: dict[str, float], threshold: float = 0.5
) -> list[str]:
    """
    Identify parameters with high sensitivity (fragile).

    These parameters require careful tuning and may indicate
    overfitting risk.

    Args:
        sensitivities: Dict of param -> sensitivity score
        threshold: Sensitivity above this is "critical"

    Returns:
        List of parameter names that are highly sensitive
    """
    return [param for param, sens in sensitivities.items() if sens > threshold]


def interpret_sensitivity(
    robustness: float, critical_params: list[str], sensitivities: dict[str, float]
) -> str:
    """
    Generate human-readable interpretation of sensitivity profile.

    Args:
        robustness: Overall robustness score (0-1)
        critical_params: List of highly sensitive parameters
        sensitivities: Full sensitivity dict

    Returns:
        Interpretation string
    """
    if robustness >= 0.8:
        base = "Highly robust strategy. Works across a wide range of parameters."
    elif robustness >= 0.6:
        base = "Moderately robust strategy. Some parameter sensitivity but stable."
    elif robustness >= 0.4:
        base = "Sensitive strategy. Requires careful parameter tuning."
    else:
        base = "Fragile strategy. High overfitting risk - parameters are knife-edge."

    if critical_params:
        critical_str = ", ".join(critical_params)
        base += f" Critical parameters: {critical_str}."

    return base


def create_sensitivity_profile(
    sensitivities: dict[str, float], threshold: float = 0.5
) -> SensitivityProfile:
    """
    Create a complete sensitivity profile from raw sensitivity scores.

    Args:
        sensitivities: Dict of param -> sensitivity score
        threshold: Threshold for identifying critical params

    Returns:
        Complete SensitivityProfile
    """
    robustness = calculate_robustness_score(sensitivities)
    critical = identify_critical_params(sensitivities, threshold)
    interpretation = interpret_sensitivity(robustness, critical, sensitivities)

    return SensitivityProfile(
        param_sensitivities=sensitivities,
        overall_robustness=robustness,
        critical_params=critical,
        interpretation=interpretation,
    )


def compare_sensitivity_profiles(
    profile_a: SensitivityProfile, profile_b: SensitivityProfile
) -> dict:
    """
    Compare two sensitivity profiles to understand
    which strategy variant is more robust.

    Args:
        profile_a: First profile
        profile_b: Second profile

    Returns:
        Comparison dict with differences and recommendation
    """
    robustness_diff = profile_a.overall_robustness - profile_b.overall_robustness

    # Get all params from both profiles
    all_params = set(profile_a.param_sensitivities.keys()) | set(
        profile_b.param_sensitivities.keys()
    )

    param_diffs = {
        param: profile_a.param_sensitivities.get(param, 0)
        - profile_b.param_sensitivities.get(param, 0)
        for param in all_params
    }

    return {
        "robustness_diff": robustness_diff,
        "more_robust": "a" if robustness_diff > 0 else "b",
        "param_diffs": param_diffs,
        "recommendation": (
            "Profile A is more robust"
            if robustness_diff > 0.1
            else (
                "Profile B is more robust"
                if robustness_diff < -0.1
                else "Both profiles have similar robustness"
            )
        ),
    }


def sensitivity_from_refinement_results(
    results: list[dict], base_params: dict
) -> dict[str, float]:
    """
    Calculate parameter sensitivity from a list of refinement results.

    This is a standalone function that can be used without the
    RefinementOptimizer class.

    Args:
        results: List of {"params": dict, "score": float}
        base_params: The original parameter set

    Returns:
        Dict mapping param names to sensitivity scores
    """
    sensitivities = {}

    for param_name in base_params.keys():
        # Filter results to those where only this param varies
        relevant = []
        for r in results:
            params = r["params"]
            other_params_match = all(
                params.get(k) == base_params.get(k)
                for k in base_params.keys()
                if k != param_name
            )
            if other_params_match:
                relevant.append(r)

        if len(relevant) < 2:
            sensitivities[param_name] = 0.0
            continue

        scores = [r["score"] for r in relevant]
        mean_score = np.mean(scores)

        if mean_score == 0:
            sensitivities[param_name] = 0.0
        else:
            sensitivities[param_name] = (max(scores) - min(scores)) / abs(mean_score)

    return sensitivities


def aggregate_sensitivity_insights(profiles: list[SensitivityProfile]) -> dict:
    """
    Aggregate insights from multiple sensitivity profiles.

    Useful for understanding patterns across many strategies.

    Args:
        profiles: List of sensitivity profiles

    Returns:
        Aggregated insights
    """
    if not profiles:
        return {"error": "No profiles provided"}

    avg_robustness = np.mean([p.overall_robustness for p in profiles])

    # Count which params are most often critical
    critical_counts: dict[str, int] = {}
    for profile in profiles:
        for param in profile.critical_params:
            critical_counts[param] = critical_counts.get(param, 0) + 1

    # Sort by frequency
    most_critical = sorted(critical_counts.items(), key=lambda x: -x[1])

    return {
        "total_profiles": len(profiles),
        "avg_robustness": avg_robustness,
        "most_critical_params": most_critical[:5],  # Top 5
        "robust_count": sum(1 for p in profiles if p.overall_robustness >= 0.6),
        "fragile_count": sum(1 for p in profiles if p.overall_robustness < 0.4),
    }
