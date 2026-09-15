"""Pure evaluation-to-cash adapter tests for #1926."""

from dataclasses import replace

import numpy as np

from src.core.apex import (
    APEX_V4_ACCOUNTS,
    canonical_apex_pa_lifecycle_contract,
    run_equity_path_eval_batch,
)
from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
from src.core.evaluation_lifecycle import _classify_eval_start
from src.core.pa_lifecycle import TradePath


def test_batch_separates_pass_fail_and_calendar_censoring():
    evaluation_config = APEX_V4_ACCOUNTS[50000]
    funded_contract, error = canonical_apex_pa_lifecycle_contract(
        replace(evaluation_config, drawdown_type="eod", daily_loss_limit=1000.0)
    )
    assert error is None and funded_contract is not None

    # Start 0 reaches target. Start 1 breaches the intraday floor. Start 2 is
    # deliberately censored by the caller's complete-horizon mask.
    rows = (
        TradePath(1, 3000.0, (-10.0, 3000.0), 10.0),
        TradePath(2, -2000.0, (-2010.0, -2000.0), 10.0),
        TradePath(3, 100.0, (-10.0, 100.0), 10.0),
    )
    result = evaluate_fresh_attempt_batch(
        rows, (0, 1, 2), (True, True, False), evaluation_config,
        (), replace(funded_contract, drawdown_mode="intraday"), evaluation_fee=35.0, activation_fee=160.0,
        evaluation_rule_version="apex-eval-intraday-v1",
        evidence=("fixture-rule-source",), horizon_days=3, data_end_day=100,
        funded_config=replace(evaluation_config, drawdown_type="intraday"),
    )

    assert result.sample_count == 2
    assert result.censored_count == 1
    assert result.pass_count == 1
    assert result.fail_count == 1
    assert result.expired_count == 0
    assert result.pass_rate == 0.5
    assert result.avg_days_to_pass == 1
    assert result.attempts[0] is not None
    assert result.attempts[0].activation_day == 2
    # The failed fresh attempt pays the evaluation fee; the passing attempt
    # has no funded trades and therefore has no cash receipt.
    assert result.mean_net_cash == -115.0
    assert result.to_dict()["stage"] == "new_eval_attempt"


def test_batch_marks_nonpassing_complete_start_as_expired():
    config = APEX_V4_ACCOUNTS[50000]
    funded_contract, error = canonical_apex_pa_lifecycle_contract(
        replace(config, drawdown_type="eod", daily_loss_limit=1000.0)
    )
    assert error is None and funded_contract is not None
    rows = (TradePath(10, 10.0, (-1.0, 10.0), 1.0),)
    result = evaluate_fresh_attempt_batch(
        rows, (0,), (True,), config, (), replace(funded_contract, drawdown_mode="intraday"),
        evaluation_fee=35.0, activation_fee=160.0,
        evaluation_rule_version="apex-eval-intraday-v1",
        evidence=("fixture-rule-source",), horizon_days=30, data_end_day=100,
        funded_config=replace(config, drawdown_type="intraday"),
    )
    assert result.expired_count == 1
    assert result.fail_count == 0
    assert result.attempts[0] is not None
    assert result.attempts[0].terminal_reason == "evaluation_expired"


def test_reference_classification_differential_matches_eval_kernel():
    config = APEX_V4_ACCOUNTS[50000]
    rows = (
        TradePath(1, 3000.0, (-1.0, 3000.0), 1.0),
        TradePath(2, -2000.0, (-2001.0, -2000.0), 1.0),
        TradePath(3, 10.0, (-1.0, 10.0), 1.0),
        TradePath(4, 10.0, (-1.0, 10.0), 1.0),
        TradePath(5, 10.0, (-1.0, 10.0), 1.0),
    )
    profits = np.array([row.terminal_profit for row in rows], dtype=np.float64)
    dates = np.array([row.session_day for row in rows], dtype=np.int64)
    mae = np.array([abs(min(row.terminal_profit, 0.0)) for row in rows], dtype=np.float64)
    costs = np.array([row.transaction_cost for row in rows], dtype=np.float64)
    paths = np.array([point for row in rows for point in row.path_points], dtype=np.float64)
    offsets = np.array([0, 2, 4, 6, 8, 10], dtype=np.int64)
    successes, durations, _ = run_equity_path_eval_batch(
        profits, dates, mae, np.array([0, 1, 2], dtype=np.int64),
        config.account_size, config.profit_target, config.trailing_drawdown,
        0, config.daily_loss_limit, costs, paths, offsets, 3,
    )
    expected = [
        _classify_eval_start(rows, config, index, horizon_days=3)
        for index in range(3)
    ]
    assert [bool(value) for value in successes] == [item[0] for item in expected]
    assert [int(value) for value in durations] == [item[1] for item in expected]
    assert [item[2] for item in expected] == [
        "evaluation_passed", "evaluation_failed", "evaluation_expired"
    ]


def test_rejects_mismatched_funded_drawdown_contract():
    config = APEX_V4_ACCOUNTS[50000]
    funded, error = canonical_apex_pa_lifecycle_contract(
        replace(config, drawdown_type="eod", daily_loss_limit=1000.0)
    )
    assert error is None and funded is not None
    rows = (TradePath(1, 10.0, (-1.0, 10.0), 1.0),)
    try:
        evaluate_fresh_attempt_batch(
            rows, (0,), (True,), config, (), funded,
            evaluation_fee=20.0, activation_fee=0.0,
            evaluation_rule_version="fixture-v1", evidence=("fixture",),
            data_end_day=100, funded_config=config,
        )
    except ValueError as exc:
        assert "drawdown modes" in str(exc)
    else:
        raise AssertionError("mismatched funded/evaluation modes must fail closed")


def test_intraday_reference_matches_kernel_across_random_chronological_paths():
    rng = np.random.default_rng(1926)
    config = replace(APEX_V4_ACCOUNTS[50000], drawdown_type='intraday', daily_loss_limit=0)
    for _ in range(30):
        dates = np.repeat(np.arange(100, 160, dtype=np.int64), 2)
        paths = []
        for day in dates:
            points = np.concatenate(([-4.0], -4.0 + np.cumsum(rng.normal(30, 220, 4))))
            paths.append(TradePath(int(day), float(points[-1]), tuple(points), 4.0))
        profits = np.array([row.terminal_profit for row in paths])
        costs = np.full(len(paths), 4.0)
        starts = np.array([0, 5, 12, 24, 48], dtype=np.int64)
        successes, durations, _ = run_equity_path_eval_batch(
            profits, dates, np.array([max(0., -min(row.path_points) - row.transaction_cost) for row in paths]), starts,
            config.account_size, config.profit_target, config.trailing_drawdown,
            0, 0., costs, np.array([point for row in paths for point in row.path_points]),
            np.arange(0, (len(paths) + 1) * 5, 5, dtype=np.int64), 30,
        )
        reference = [_classify_eval_start(paths, config, int(start), horizon_days=30) for start in starts]
        assert list(successes.astype(bool)) == [row[0] for row in reference]
        assert list(durations.astype(int)) == [row[1] for row in reference]
