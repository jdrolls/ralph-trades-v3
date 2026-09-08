import math
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.core.session_metrics import calculate_session_metrics
from src.core.statistics import dsr_inputs_from_session_metrics
from src.learning.dsr import deflated_sharpe_ratio, dsr_gate_verdict, get_dsr_confidence
from src.main import RalphEngine


def test_dsr_uses_per_session_sharpe_and_actual_sample_moments():
    timestamps = [
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
        "2026-01-07T20:00:00Z", "2026-01-08T20:00:00Z",
    ]
    metrics = calculate_session_metrics(pd.DataFrame([
        {"CloseTime": timestamps[0], "Profit": 100.0},
        {"CloseTime": timestamps[1], "Profit": -50.0},
        {"CloseTime": timestamps[2], "Profit": 75.0},
        {"CloseTime": timestamps[3], "Profit": -25.0},
    ]), evaluated_bars=pd.DataFrame(index=pd.to_datetime(timestamps)), capital_denominator=1_000.0)
    inputs = dsr_inputs_from_session_metrics(metrics)
    result = deflated_sharpe_ratio(
        observed_sharpe=inputs.observed_sharpe,
        n_trials=12,
        skewness=inputs.skewness,
        kurtosis=inputs.kurtosis,
        n_observations=inputs.n_observations,
    )

    assert inputs.eligible
    assert inputs.n_observations == metrics["observation_count"]
    assert inputs.observed_sharpe == metrics["sharpe_per_session"]
    returns = metrics["session_returns"]
    mean_return = sum(returns) / len(returns)
    centered = [value - mean_return for value in returns]
    second_moment = sum(value ** 2 for value in centered) / len(centered)
    expected_skewness = sum(value ** 3 for value in centered) / len(centered) / second_moment ** 1.5
    expected_kurtosis = sum(value ** 4 for value in centered) / len(centered) / second_moment ** 2
    confidence = get_dsr_confidence(
        12,
        inputs.observed_sharpe,
        skewness=inputs.skewness,
        kurtosis=inputs.kurtosis,
        n_observations=inputs.n_observations,
    )
    gate = dsr_gate_verdict(
        True,
        inputs.observed_sharpe,
        12,
        skewness=inputs.skewness,
        kurtosis=inputs.kurtosis,
        n_observations=inputs.n_observations,
        eligible=inputs.eligible,
    )

    assert not math.isclose(inputs.observed_sharpe, metrics["sharpe"])
    assert result.observed_sharpe == metrics["sharpe_per_session"]
    assert math.isclose(inputs.skewness, expected_skewness)
    assert math.isclose(inputs.kurtosis, expected_kurtosis)
    assert inputs.kurtosis >= 1.0
    assert math.isclose(confidence, max(0.3, result.probability_of_skill))
    assert gate is not None
    assert math.isclose(gate.deflated_sharpe, result.deflated_sharpe)


def test_insufficient_session_sample_is_not_dsr_eligible():
    metrics = calculate_session_metrics(pd.DataFrame([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0},
    ]))

    assert not dsr_inputs_from_session_metrics(metrics).eligible


def test_cell_multiplicity_gate_stays_cell_scoped_with_session_sharpe():
    observed_per_session_sharpe = 1.8

    assert dsr_gate_verdict(True, observed_per_session_sharpe, 10) is None
    assert dsr_gate_verdict(True, observed_per_session_sharpe, 5_000) is not None


def test_dsr_confidence_and_gate_forward_canonical_sample_moments():
    observed_sharpe = 0.8
    skewness = -0.6
    kurtosis = 4.2
    observations = 20
    confidence = get_dsr_confidence(
        10,
        observed_sharpe,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=observations,
    )
    expected = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=10,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=observations,
    )
    verdict = dsr_gate_verdict(
        True,
        observed_sharpe,
        5_000,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=observations,
    )
    gate_expected = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=5_000,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=observations,
    )

    assert math.isclose(confidence, max(0.3, expected.probability_of_skill))
    assert verdict is not None
    assert math.isclose(verdict.minimum_required, gate_expected.minimum_required)


def test_malformed_canonical_metrics_cannot_claim_dsr_eligibility():
    timestamps = [
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
        "2026-01-07T20:00:00Z", "2026-01-08T20:00:00Z",
    ]
    metrics = calculate_session_metrics(
        pd.DataFrame([
            {"CloseTime": timestamps[0], "Profit": 100.0},
            {"CloseTime": timestamps[1], "Profit": -50.0},
            {"CloseTime": timestamps[2], "Profit": 75.0},
            {"CloseTime": timestamps[3], "Profit": -25.0},
        ]),
        evaluated_bars=pd.DataFrame(index=pd.to_datetime(timestamps)),
    )
    metrics["dsr_eligible"] = True
    metrics["sharpe_per_session"] = float("nan")

    inputs = dsr_inputs_from_session_metrics(metrics)

    assert inputs.eligible is False
    assert get_dsr_confidence(10, float("nan")) == 0.0
    invalid_verdict = dsr_gate_verdict(True, 0.5, 10, eligible=False)
    assert invalid_verdict is not None
    assert invalid_verdict.eligible is False


def test_dsr_boundary_rejects_nested_coerced_and_inconsistent_metric_payloads():
    timestamps = [
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
        "2026-01-07T20:00:00Z", "2026-01-08T20:00:00Z",
    ]
    canonical = calculate_session_metrics(
        pd.DataFrame([
            {"CloseTime": timestamps[0], "Profit": 100.0},
            {"CloseTime": timestamps[1], "Profit": -50.0},
            {"CloseTime": timestamps[2], "Profit": 75.0},
            {"CloseTime": timestamps[3], "Profit": -25.0},
        ]),
        evaluated_bars=pd.DataFrame(index=pd.to_datetime(timestamps)),
        capital_denominator=1_000.0,
    )
    malformed_payloads = [
        {"session_returns": [[0.1], [-0.05], [0.075], [-0.025]]},
        {"session_returns": [True, -0.05, 0.075, -0.025]},
        {"session_returns": ["0.1", -0.05, 0.075, -0.025]},
        {"session_returns": [0.1, -0.05, float("inf"), -0.025]},
        {"observation_count": True},
        {"observation_count": 5},
        {"annualization_frequency": 365},
        {"annualization_frequency": 252.0},
        {"return_frequency": "daily"},
        {"metric_version": "session-return-v0"},
        {"capital_denominator": "1000"},
        {"session_pnl": [100.0, -50.0, 75.0]},
        {"session_dates": timestamps[:3]},
        {"session_dates": ["2026-01-05", "2026-01-06", "2026-01-06", "2026-01-08"]},
        {"downside_observation_count": 1},
        {"skewness": "0.0"},
        {"kurtosis": 0.5},
    ]

    for update in malformed_payloads:
        metrics = canonical.copy()
        metrics.update(update)
        assert dsr_inputs_from_session_metrics(metrics).eligible is False


def test_low_level_dsr_rejects_finite_but_illegal_moments_and_sample_counts():
    assert not deflated_sharpe_ratio(0.5, 10, n_observations=3).eligible
    assert not deflated_sharpe_ratio(0.5, 10, skewness=0.0, kurtosis=0.5).eligible
    assert not deflated_sharpe_ratio(0.5, 10, skewness=2.0, kurtosis=2.0).eligible
    assert not deflated_sharpe_ratio(True, 10).eligible


def test_low_level_dsr_rejects_non_real_overflowing_and_invalid_boundary_inputs():
    invalid_cases = [
        {"observed_sharpe": 0.5 + 0.1j, "n_trials": 10},
        {"observed_sharpe": np.array([0.5]), "n_trials": 10},
        {"observed_sharpe": True, "n_trials": 10},
        {"observed_sharpe": 1e308, "n_trials": 10},
        {"observed_sharpe": 0.5, "n_trials": True},
        {"observed_sharpe": 0.5, "n_trials": 10, "n_observations": np.array([4])},
        {"observed_sharpe": 0.5, "n_trials": 10, "skewness": 1e308},
        {"observed_sharpe": 1e200, "n_trials": 10, "kurtosis": 1e308},
    ]

    for case in invalid_cases:
        assert not deflated_sharpe_ratio(**case).eligible


def test_dsr_accepts_a_one_ulp_pearson_moment_boundary_roundoff():
    skewness = 1.0
    kurtosis = np.nextafter(skewness * skewness + 1.0, -np.inf)

    result = deflated_sharpe_ratio(
        observed_sharpe=0.5,
        n_trials=10,
        skewness=skewness,
        kurtosis=kurtosis,
        n_observations=4,
    )

    assert result.eligible is True


def test_save_run_persists_canonical_raw_results_without_database_access():
    timestamps = [
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
        "2026-01-07T20:00:00Z", "2026-01-08T20:00:00Z",
    ]
    session_metrics = calculate_session_metrics(
        pd.DataFrame([
            {"CloseTime": timestamps[0], "Profit": 100.0},
            {"CloseTime": timestamps[1], "Profit": -50.0},
            {"CloseTime": timestamps[2], "Profit": 75.0},
            {"CloseTime": timestamps[3], "Profit": -25.0},
        ]),
        evaluated_bars=pd.DataFrame(index=pd.to_datetime(timestamps)),
        capital_denominator=1_000.0,
    )
    persisted = []

    class RecordingRun:
        def __init__(self, **values):
            self.__dict__.update(values)
            self.id = "recorded-run"

    class RecordingDatabase:
        def add(self, run):
            persisted.append(run)

        def flush(self):
            return None

        def commit(self):
            return None

    class RecordingContext:
        def __enter__(self):
            return RecordingDatabase()

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine._pair_trial_cache = {}
    engine._instrument_trial_cache = {}
    result = {
        "net_profit": 100.0,
        "sharpe_ratio": session_metrics["sharpe"],
        "sortino_ratio": session_metrics["sortino"],
        "max_drawdown": session_metrics["max_drawdown"],
        "max_drawdown_pct": session_metrics["max_drawdown_pct"],
        "total_trades": 4,
        "win_rate": 0.5,
        "avg_trade_value": 25.0,
        "profit_factor": 2.0,
        "session_metrics": session_metrics,
        "metric_contract": {"metric_version": session_metrics["metric_version"]},
        "dsr_inputs": {"eligible": True},
    }

    with patch("src.main.get_db", return_value=RecordingContext()), patch(
        "src.main.Run", RecordingRun
    ):
        run_id = engine.save_run(
            {"id": "strategy"},
            {"id": "instrument"},
            {"parameter": 1},
            7,
            result,
            True,
            None,
            12.0,
        )

    assert run_id == "recorded-run"
    assert len(persisted) == 1
    assert persisted[0].raw_results["session_metrics"] == session_metrics
    assert persisted[0].raw_results["metric_contract"]["metric_version"] == "session-return-v2"
