"""
Ralph Trades V3.4.1 - Refinement Optimizer

Dense local search optimizer for winner refinement.
Performs exhaustive grid search in a ±30% neighborhood
around a known-good parameter set to find true optima.
"""

import itertools
from dataclasses import dataclass, field
from typing import Optional, Any

import numpy as np
import structlog

log = structlog.get_logger()


@dataclass
class RefinementResult:
    """Result of a refinement sweep."""

    original_score: float
    best_refined_score: float
    improvement_pct: float
    best_params: dict
    sensitivity: dict[str, float]  # param_name -> sensitivity score
    all_results: list[dict]  # Full sweep results for analysis
    robustness_score: float = 0.0  # 0-1, higher = more robust
    critical_params: list[str] = field(default_factory=list)


class RefinementOptimizer:
    """
    Dense local search optimizer for winner refinement.

    Unlike Bayesian optimization which explores globally,
    this does an exhaustive grid search in a ±30% neighborhood
    around a known-good parameter set.

    Use Case:
    - Discovery phase finds ORB with tp=100 scores well
    - Refinement phase tests tp=[70, 77, 85, 92, 100, 107, 115, 122, 130]
    - Discovers tp=85 is actually 15% better due to market microstructure
    """

    # Default refinement range (percentage of original value)
    DEFAULT_RANGE_PCT = 0.30

    # Number of points per parameter dimension (reduced from 7 in V4.1.7 for throughput)
    DEFAULT_RESOLUTION = 5

    # Maximum grid combinations before auto-reducing resolution
    MAX_COMBINATIONS = 20_000

    def __init__(
        self,
        base_params: dict,
        parameter_schema: dict,
        range_pct: float = DEFAULT_RANGE_PCT,
        resolution: int = DEFAULT_RESOLUTION,
        max_combinations: int = MAX_COMBINATIONS,
    ):
        """
        Initialize refinement optimizer.

        Args:
            base_params: The winning parameter set to refine around
            parameter_schema: Schema defining parameter types and bounds
            range_pct: How far to explore (0.30 = ±30%)
            resolution: Number of points per dimension
            max_combinations: Cap on total grid size; resolution is reduced
                              dynamically when the full grid would exceed this
        """
        self.base_params = base_params
        self.parameter_schema = parameter_schema
        self.range_pct = range_pct
        self.resolution = resolution
        self.max_combinations = max_combinations

    def generate_grid(self) -> list[dict]:
        """
        Generate a dense grid of parameter combinations
        centered on base_params with ±range_pct variation.

        Automatically reduces resolution when the full grid would exceed
        max_combinations to avoid combinatorial explosion with many params.

        Returns:
            List of parameter dictionaries to test
        """
        # Count variable dimensions to check for combinatorial explosion
        n_variable = 0
        for param_name, value in self.base_params.items():
            schema = self.parameter_schema.get(param_name, {})
            param_type = schema.get("type", "int")
            if param_type in ("int", "float") and isinstance(value, (int, float)) and value != 0:
                n_variable += 1
            elif param_type == "bool":
                n_variable += 1

        # Auto-reduce resolution if grid would be too large
        effective_resolution = self.resolution
        if n_variable > 0:
            estimated_size = effective_resolution ** n_variable
            while estimated_size > self.max_combinations and effective_resolution > 3:
                effective_resolution -= 1
                estimated_size = effective_resolution ** n_variable
            if effective_resolution != self.resolution:
                log.info(
                    "refinement_resolution_reduced",
                    original=self.resolution,
                    effective=effective_resolution,
                    n_variable_params=n_variable,
                    estimated_grid=effective_resolution ** n_variable,
                )

        grids = {}

        for param_name, value in self.base_params.items():
            schema = self.parameter_schema.get(param_name, {})
            param_type = schema.get("type", "int")

            if param_type in ("int", "float") and isinstance(value, (int, float)):
                # Skip if value is 0 (can't compute percentage)
                if value == 0:
                    grids[param_name] = [value]
                    continue

                # Calculate range
                low = value * (1 - self.range_pct)
                high = value * (1 + self.range_pct)

                # Respect schema bounds
                if "min" in schema:
                    low = max(low, schema["min"])
                if "max" in schema:
                    high = min(high, schema["max"])

                # Generate points
                if param_type == "int":
                    points = np.linspace(low, high, effective_resolution)
                    int_points = [int(round(p)) for p in points]
                    # Remove duplicates while preserving order
                    grids[param_name] = list(dict.fromkeys(int_points))
                else:
                    grids[param_name] = np.linspace(low, high, effective_resolution).tolist()
            elif param_type == "bool":
                # Test both values for booleans
                grids[param_name] = [True, False]
            else:
                # Non-numeric params stay fixed
                grids[param_name] = [value]

        # Generate all combinations
        param_names = list(grids.keys())
        all_values = [grids[name] for name in param_names]

        combinations = []
        for combo in itertools.product(*all_values):
            combinations.append(dict(zip(param_names, combo)))

        log.info(
            "refinement_grid_generated",
            base_params=self.base_params,
            total_combinations=len(combinations),
            dimensions={k: len(v) for k, v in grids.items()},
        )

        return combinations

    def calculate_sensitivity(self, results: list[dict]) -> dict[str, float]:
        """
        Calculate parameter sensitivity from refinement results.

        Sensitivity = (max_score - min_score) / mean_score
        when varying that parameter while holding others at base.

        Higher sensitivity = more fragile to parameter changes.
        Lower sensitivity = more robust.

        Args:
            results: List of {"params": dict, "score": float}

        Returns:
            Dict mapping param names to sensitivity scores
        """
        sensitivities = {}

        for param_name in self.base_params.keys():
            # Filter results to those where only this param varies
            # (others at base values)
            relevant = []
            for r in results:
                params = r["params"]
                other_params_match = all(
                    params.get(k) == self.base_params.get(k)
                    for k in self.base_params.keys()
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
                sensitivities[param_name] = (max(scores) - min(scores)) / abs(
                    mean_score
                )

        return sensitivities

    def calculate_robustness_score(self, sensitivities: dict[str, float]) -> float:
        """
        Calculate overall robustness from parameter sensitivities.

        Robustness = 1 / (1 + avg_sensitivity)

        Returns:
            Score from 0-1 where 1 = perfectly robust
        """
        if not sensitivities:
            return 1.0

        avg_sensitivity = np.mean(list(sensitivities.values()))
        return 1.0 / (1.0 + avg_sensitivity)

    def identify_critical_params(
        self, sensitivities: dict[str, float], threshold: float = 0.5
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

    def analyze_results(
        self, results: list[dict], original_score: float
    ) -> RefinementResult:
        """
        Analyze refinement sweep results.

        Args:
            results: List of {"params": dict, "score": float}
            original_score: Score of the original winner

        Returns:
            RefinementResult with complete analysis
        """
        if not results:
            return RefinementResult(
                original_score=original_score,
                best_refined_score=original_score,
                improvement_pct=0.0,
                best_params=self.base_params,
                sensitivity={},
                all_results=[],
                robustness_score=1.0,
                critical_params=[],
            )

        best = max(results, key=lambda r: r["score"])
        best_score = best["score"]

        improvement = 0.0
        if original_score > 0:
            improvement = (best_score - original_score) / original_score * 100

        sensitivity = self.calculate_sensitivity(results)
        robustness = self.calculate_robustness_score(sensitivity)
        critical = self.identify_critical_params(sensitivity)

        log.info(
            "refinement_analyzed",
            original_score=original_score,
            best_score=best_score,
            improvement_pct=round(improvement, 2),
            robustness=round(robustness, 3),
            critical_params=critical,
        )

        return RefinementResult(
            original_score=original_score,
            best_refined_score=best_score,
            improvement_pct=improvement,
            best_params=best["params"],
            sensitivity=sensitivity,
            all_results=results,
            robustness_score=robustness,
            critical_params=critical,
        )


def create_refinement_grid_from_preset(
    base_params: dict,
    preset_grid: dict,
) -> list[dict]:
    """
    Create refinement grid using a preset (from strategy_presets_v2.json).

    Instead of ±30% around base, uses the exact grid values from preset
    but filters to those "near" the base params.

    Args:
        base_params: The winning parameter set
        preset_grid: Grid from refinement preset (e.g., Refine_ORB)

    Returns:
        List of parameter combinations to test
    """
    grids = {}

    for param_name, preset_values in preset_grid.items():
        if param_name in base_params:
            # Use preset values
            grids[param_name] = preset_values
        elif param_name in base_params:
            # Keep base value if not in preset
            grids[param_name] = [base_params[param_name]]

    # Add any base params not in preset
    for param_name, value in base_params.items():
        if param_name not in grids:
            grids[param_name] = [value]

    # Generate all combinations
    param_names = list(grids.keys())
    all_values = [grids[name] for name in param_names]

    combinations = []
    for combo in itertools.product(*all_values):
        combinations.append(dict(zip(param_names, combo)))

    return combinations
