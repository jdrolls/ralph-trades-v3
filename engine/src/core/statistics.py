"""Statistical boundary types for the canonical session-return contract."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from numbers import Real
from typing import Any

import numpy as np

from src.core.session_metrics import (
    ANNUALIZATION_FREQUENCY,
    METRIC_VERSION,
    MINIMUM_DSR_OBSERVATIONS,
    SAMPLE_DDOF,
    empirical_standardized_moments,
)


@dataclass(frozen=True)
class DSRInputs:
    """Validated inputs passed to DSR, with Sharpe measured per session."""

    observed_sharpe: float
    n_observations: int
    skewness: float
    kurtosis: float
    return_frequency: str
    metric_version: str
    eligible: bool


def _ineligible_inputs() -> DSRInputs:
    return DSRInputs(
        observed_sharpe=0.0,
        n_observations=0,
        skewness=0.0,
        kurtosis=3.0,
        return_frequency="unknown",
        metric_version="unknown",
        eligible=False,
    )


def _is_real_integer(value: Any) -> bool:
    return isinstance(value, (int, np.integer)) and not isinstance(value, (bool, np.bool_))


def _finite_real(value: Any) -> bool:
    return isinstance(value, Real) and not isinstance(value, (bool, np.bool_)) and np.isfinite(value)


def _strict_numeric_sample(value: Any) -> np.ndarray | None:
    if not isinstance(value, list):
        return None
    if any(not _finite_real(item) for item in value):
        return None
    sample = np.asarray(value, dtype=float)
    if sample.ndim != 1 or not np.all(np.isfinite(sample)):
        return None
    return sample


def _valid_session_dates(value: Any, observation_count: int) -> bool:
    if not isinstance(value, list) or len(value) != observation_count:
        return False
    try:
        parsed = [date.fromisoformat(item) if isinstance(item, str) else None for item in value]
    except ValueError:
        return False
    return (
        all(item is not None for item in parsed)
        and all(raw == parsed_date.isoformat() for raw, parsed_date in zip(value, parsed))
        and parsed == sorted(set(parsed))
    )


def dsr_inputs_from_session_metrics(metrics: dict[str, Any]) -> DSRInputs:
    """Extract a complete, internally consistent canonical DSR sample without coercion."""
    if not isinstance(metrics, dict):
        return _ineligible_inputs()
    if (
        metrics.get("metric_version") != METRIC_VERSION
        or metrics.get("return_frequency") != "trading_session"
        or not _is_real_integer(metrics.get("annualization_frequency"))
        or int(metrics["annualization_frequency"]) != ANNUALIZATION_FREQUENCY
        or metrics.get("dsr_eligible") is not True
        or metrics.get("dsr_status") != "eligible"
        or metrics.get("calendar_verified") is not True
    ):
        return _ineligible_inputs()
    if not _is_real_integer(metrics.get("observation_count")):
        return _ineligible_inputs()
    observation_count = int(metrics["observation_count"])
    if observation_count < MINIMUM_DSR_OBSERVATIONS:
        return _ineligible_inputs()
    returns = _strict_numeric_sample(metrics.get("session_returns"))
    session_pnl = _strict_numeric_sample(metrics.get("session_pnl"))
    if (
        returns is None
        or session_pnl is None
        or len(returns) != observation_count
        or len(session_pnl) != observation_count
        or not _valid_session_dates(metrics.get("session_dates"), observation_count)
        or not _is_real_integer(metrics.get("downside_observation_count"))
    ):
        return _ineligible_inputs()
    downside_count = int(metrics["downside_observation_count"])
    if downside_count != int(np.count_nonzero(returns < 0.0)):
        return _ineligible_inputs()
    if not _finite_real(metrics.get("capital_denominator")):
        return _ineligible_inputs()
    capital_denominator = float(metrics["capital_denominator"])
    if capital_denominator <= 0.0 or not np.allclose(
        returns, session_pnl / capital_denominator, rtol=1e-12, atol=1e-15
    ):
        return _ineligible_inputs()
    if not all(_finite_real(metrics.get(key)) for key in ("sharpe_per_session", "skewness", "kurtosis")):
        return _ineligible_inputs()
    observed_sharpe = float(metrics["sharpe_per_session"])
    skewness = float(metrics["skewness"])
    kurtosis = float(metrics["kurtosis"])
    sample_std = float(np.std(returns, ddof=SAMPLE_DDOF))
    moments = empirical_standardized_moments(returns)
    if not np.isfinite(sample_std) or sample_std <= 0.0 or moments is None:
        return _ineligible_inputs()
    expected_sharpe = float(np.mean(returns) / sample_std)
    expected_skewness, expected_kurtosis = moments
    if not np.isclose(observed_sharpe, expected_sharpe, rtol=1e-12, atol=1e-15):
        return _ineligible_inputs()
    if not np.isclose(skewness, expected_skewness, rtol=1e-12, atol=1e-15):
        return _ineligible_inputs()
    if not np.isclose(kurtosis, expected_kurtosis, rtol=1e-12, atol=1e-15):
        return _ineligible_inputs()
    return DSRInputs(
        observed_sharpe=observed_sharpe,
        n_observations=observation_count,
        skewness=skewness,
        kurtosis=kurtosis,
        return_frequency="trading_session",
        metric_version=METRIC_VERSION,
        eligible=True,
    )


def serializable_dsr_inputs(metrics: dict[str, Any]) -> dict[str, Any]:
    """Return persisted DSR boundary metadata for result payloads."""
    return asdict(dsr_inputs_from_session_metrics(metrics))
