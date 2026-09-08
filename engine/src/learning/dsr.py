"""
Ralph Trades V3 - Deflated Sharpe Ratio

Prevents false positives by adjusting the required Sharpe ratio
based on the number of trials conducted.

Based on: "The Deflated Sharpe Ratio: Correcting for Selection Bias,
Backtest Overfitting, and Non-Normality" by Marcos Lopez de Prado (2014)

V3.4 Update: Added apply_dsr_confidence() for continuous scoring.
"""

from dataclasses import dataclass
from numbers import Real
from typing import Optional

import numpy as np
from scipy import stats

import structlog

from src.core.session_metrics import MINIMUM_DSR_OBSERVATIONS

log = structlog.get_logger()


# ==============================================================================
# V3.4 DSR Confidence Multiplier
# ==============================================================================


def apply_dsr_confidence(
    raw_score: float,
    n_trials: int,
    observed_sharpe: float,
    sharpe_std: float = 1.0,
    n_observations: int = 252,
    *,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """
    Apply DSR as a confidence multiplier instead of a rejection gate.

    This transforms DSR from binary (pass/fail) to continuous (0.3-1.0 multiplier).
    Strategies with statistical significance get full credit; uncertain ones are
    discounted but not zeroed.

    Args:
        raw_score: The raw phase score (0-100)
        n_trials: Number of backtests/strategies tried globally
        observed_sharpe: The Sharpe ratio of the strategy
        sharpe_std: Standard deviation of Sharpe ratios across trials
        n_observations: Number of return observations

    Returns:
        DSR-adjusted score (raw_score * confidence)
    """
    if not _finite_real(raw_score):
        return 0.0

    # Calculate probability of skill using existing DSR function
    dsr_result = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=n_trials,
        sharpe_std=sharpe_std,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=n_observations,
    )

    if not dsr_result.eligible:
        return 0.0
    if dsr_result.n_trials <= 1:
        return raw_score

    # probability_of_skill ranges 0-1
    # We use it as a confidence multiplier with floor at 0.3
    # This ensures strategies are never completely zeroed
    confidence = max(0.3, min(1.0, dsr_result.probability_of_skill))

    adjusted_score = raw_score * confidence

    log.debug(
        "dsr_confidence_applied",
        raw_score=raw_score,
        confidence=confidence,
        adjusted_score=adjusted_score,
        n_trials=n_trials,
        observed_sharpe=observed_sharpe,
        prob_skill=dsr_result.probability_of_skill,
    )

    return adjusted_score


def get_dsr_confidence(
    n_trials: int,
    observed_sharpe: float,
    sharpe_std: float = 1.0,
    n_observations: int = 252,
    *,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """
    Get the DSR confidence multiplier without applying it to a score.

    Useful when you need to store the confidence separately.

    Args:
        n_trials: Number of backtests/strategies tried globally
        observed_sharpe: The Sharpe ratio of the strategy
        sharpe_std: Standard deviation of Sharpe ratios across trials
        n_observations: Number of return observations

    Returns:
        Confidence multiplier (0.3-1.0)
    """
    dsr_result = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=n_trials,
        sharpe_std=sharpe_std,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=n_observations,
    )
    if not dsr_result.eligible:
        return 0.0
    if dsr_result.n_trials <= 1:
        return 1.0
    return max(0.3, min(1.0, dsr_result.probability_of_skill))


@dataclass
class DSRResult:
    """Result of Deflated Sharpe Ratio calculation."""

    observed_sharpe: float
    deflated_sharpe: float
    minimum_required: float
    n_trials: int
    is_significant: bool
    probability_of_skill: float
    eligible: bool = True


def _ineligible_dsr_result() -> DSRResult:
    return DSRResult(
        observed_sharpe=0.0,
        deflated_sharpe=0.0,
        minimum_required=0.0,
        n_trials=1,
        is_significant=False,
        probability_of_skill=0.0,
        eligible=False,
    )


def _finite_real(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, (bool, np.bool_)) and np.isfinite(value)


def _valid_dsr_inputs(
    observed_sharpe: float,
    n_trials: int,
    sharpe_std: float,
    skewness: float,
    kurtosis: float,
    n_observations: int,
) -> bool:
    if isinstance(n_trials, bool) or isinstance(n_observations, bool):
        return False
    if not isinstance(n_trials, (int, np.integer)) or not isinstance(n_observations, (int, np.integer)):
        return False
    maximum_count = np.iinfo(np.int64).max
    if n_trials > maximum_count or n_observations > maximum_count:
        return False
    values = (observed_sharpe, sharpe_std, skewness, kurtosis)
    if not all(_finite_real(value) for value in values):
        return False
    observed_sharpe = float(observed_sharpe)
    sharpe_std = float(sharpe_std)
    skewness = float(skewness)
    kurtosis = float(kurtosis)
    with np.errstate(over="ignore", invalid="ignore"):
        pearson_lower_bound = skewness * skewness + 1.0
    if not np.isfinite(pearson_lower_bound):
        return False
    if (
        n_trials < 1
        or n_observations < MINIMUM_DSR_OBSERVATIONS
        or sharpe_std < 0.0
        or kurtosis < 1.0
        or kurtosis < np.nextafter(pearson_lower_bound, -np.inf)
    ):
        return False
    return True


def deflated_sharpe_ratio(
    observed_sharpe: float,
    n_trials: int,
    sharpe_std: float = 1.0,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
    n_observations: int = 252,
) -> DSRResult:
    """
    Calculate the probability that an observed Sharpe ratio is genuine skill
    rather than luck from multiple testing.

    Args:
        observed_sharpe: The Sharpe ratio of the strategy
        n_trials: Number of backtests/strategies tried
        sharpe_std: Standard deviation of Sharpe ratios across trials
        skewness: Skewness of returns (0 for normal)
        kurtosis: Kurtosis of returns (3 for normal)
        n_observations: Number of return observations

    Returns:
        DSRResult with deflated metrics
    """
    if not _valid_dsr_inputs(
        observed_sharpe,
        n_trials,
        sharpe_std,
        skewness,
        kurtosis,
        n_observations,
    ):
        return _ineligible_dsr_result()

    observed_sharpe = float(observed_sharpe)
    sharpe_std = float(sharpe_std)
    skewness = float(skewness)
    kurtosis = float(kurtosis)

    if n_trials <= 1:
        return DSRResult(
            observed_sharpe=observed_sharpe,
            deflated_sharpe=observed_sharpe,
            minimum_required=0.0,
            n_trials=n_trials,
            is_significant=observed_sharpe > 1.0,
            probability_of_skill=1.0 if observed_sharpe > 1.0 else 0.5,
        )

    # Expected maximum Sharpe under null hypothesis
    # E[max(Z)] ≈ sqrt(2 * log(N)) - (log(log(N)) + log(4π)) / (2 * sqrt(2 * log(N)))
    log_n = np.log(n_trials)
    expected_max = sharpe_std * (
        np.sqrt(2 * log_n)
        - (np.log(log_n) + np.log(4 * np.pi)) / (2 * np.sqrt(2 * log_n))
    )
    if not np.isfinite(expected_max):
        return _ineligible_dsr_result()

    # Standard error of Sharpe ratio
    # SE(SR) = sqrt((1 + 0.5*SR^2 - γ3*SR + (γ4-3)/4 * SR^2) / (T-1))
    with np.errstate(over="ignore", invalid="ignore"):
        observed_sharpe_squared = observed_sharpe * observed_sharpe
        variance_term = (
            1
            + 0.5 * observed_sharpe_squared
            - skewness * observed_sharpe
            + ((kurtosis - 3) / 4) * observed_sharpe_squared
        ) / (n_observations - 1)
    if not np.isfinite(variance_term) or variance_term < 0.0:
        return _ineligible_dsr_result()
    se_sharpe = np.sqrt(variance_term)

    # Probability that observed Sharpe exceeds expected max under null
    # This is the "Probabilistic Sharpe Ratio" deflated for multiple testing
    if se_sharpe > 0:
        z_score = (observed_sharpe - expected_max) / se_sharpe
        prob_skill = stats.norm.cdf(z_score)
    else:
        prob_skill = 1.0 if observed_sharpe > expected_max else 0.0

    # Deflated Sharpe: The Sharpe that would be expected given N trials
    deflated = observed_sharpe - expected_max

    # Minimum required Sharpe for significance at 95% confidence
    min_required = expected_max + 1.645 * se_sharpe

    if not all(np.isfinite(value) for value in (se_sharpe, prob_skill, deflated, min_required)):
        return _ineligible_dsr_result()
    is_significant = observed_sharpe > min_required and prob_skill > 0.95

    log.debug(
        "dsr_calculated",
        observed=observed_sharpe,
        deflated=deflated,
        min_required=min_required,
        n_trials=n_trials,
        prob_skill=prob_skill,
        is_significant=is_significant,
    )

    return DSRResult(
        observed_sharpe=observed_sharpe,
        deflated_sharpe=deflated,
        minimum_required=min_required,
        n_trials=n_trials,
        is_significant=is_significant,
        probability_of_skill=prob_skill,
    )


def dsr_gate_verdict(
    enabled: bool,
    observed_sharpe: float,
    cell_trials: int,
    *,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
    n_observations: int = 252,
    eligible: bool = True,
) -> Optional[DSRResult]:
    """Issue #833 (H7): the multiplicity REJECTION decision for a winner.

    The legacy DSR was decorative — a 0.3-floored confidence multiplier applied
    to a score the winner gates never read, computed against the saturated
    GLOBAL trial counter. This is a real gate: the observed Sharpe is deflated
    by the expected maximum under the null over the candidate's OWN search cell
    (``cell_trials``), and a non-positive deflated Sharpe means the edge is not
    distinguishable from the best of ``cell_trials`` lucky draws.

    Args:
        enabled: whether the gate is armed (``settings.ralph_dsr_gate_enabled``).
            When False this ALWAYS returns None — the backward-safe default, so
            no winner is ever rejected by this path unless deliberately armed.
        observed_sharpe: the candidate's Sharpe ratio.
        cell_trials: number of trials drilled in this search cell (strategy ×
            instrument × regime). Clamped to >= 1.

    Returns:
        The cell-scoped ``DSRResult`` when the winner should be REJECTED (gate
        armed AND deflated Sharpe <= 0), else ``None`` (accept / gate off). The
        result is returned on rejection so the caller can log the hurdle detail.
    """
    if not enabled:
        return None

    if eligible is not True:
        return _ineligible_dsr_result()
    if isinstance(cell_trials, bool) or not isinstance(cell_trials, (int, np.integer)):
        return _ineligible_dsr_result()
    res = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=max(cell_trials, 1),
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=n_observations,
    )
    return res if not res.eligible or res.deflated_sharpe <= 0 else None


def minimum_sharpe_required(
    n_trials: int, confidence: float = 0.95, sharpe_std: float = 1.0
) -> float:
    """
    Calculate the minimum Sharpe ratio required to be statistically significant
    given the number of trials conducted.

    This is a simplified version for quick filtering.

    Args:
        n_trials: Number of backtests/strategies tried
        confidence: Desired confidence level (default 0.95)
        sharpe_std: Standard deviation of Sharpe ratios

    Returns:
        Minimum Sharpe ratio required
    """
    if n_trials <= 1:
        return 1.0

    # Expected max under null
    log_n = np.log(n_trials)
    expected_max = sharpe_std * (
        np.sqrt(2 * log_n)
        - (np.log(log_n) + np.log(4 * np.pi)) / (2 * np.sqrt(2 * log_n))
    )

    # Add margin for confidence
    z_conf = stats.norm.ppf(confidence)

    return expected_max + z_conf * 0.1  # 0.1 is approximate SE


def get_hurdle_table(max_trials: int = 10000) -> dict[int, float]:
    """
    Generate a lookup table of minimum Sharpe requirements.

    Useful for quick lookups without recalculation.
    """
    trial_counts = [1, 10, 50, 100, 500, 1000, 5000, 10000]
    trial_counts = [t for t in trial_counts if t <= max_trials]

    return {n: round(minimum_sharpe_required(n), 2) for n in trial_counts}


# Pre-computed hurdle table for common trial counts
SHARPE_HURDLES = {
    1: 1.0,
    10: 1.5,
    50: 1.9,
    100: 2.1,
    500: 2.5,
    1000: 2.7,
    5000: 3.1,
    10000: 3.3,
}


def quick_hurdle(n_trials: int) -> float:
    """
    Quick lookup of Sharpe hurdle from pre-computed table.
    Uses linear interpolation between known values.
    """
    if n_trials <= 1:
        return 1.0

    sorted_keys = sorted(SHARPE_HURDLES.keys())

    # Find surrounding values
    lower_key = max(k for k in sorted_keys if k <= n_trials)
    upper_key = min((k for k in sorted_keys if k > n_trials), default=sorted_keys[-1])

    if lower_key == upper_key:
        return SHARPE_HURDLES[lower_key]

    # Linear interpolation
    lower_val = SHARPE_HURDLES[lower_key]
    upper_val = SHARPE_HURDLES[upper_key]

    ratio = (n_trials - lower_key) / (upper_key - lower_key)
    return lower_val + ratio * (upper_val - lower_val)
