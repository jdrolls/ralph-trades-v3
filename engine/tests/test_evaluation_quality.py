from types import SimpleNamespace

from src.core.evaluation_quality import evaluate_quality
from src.core.pa_lifecycle import TradePath


def config():
    return SimpleNamespace(account_size=50_000, trailing_drawdown=2_500,
                           profit_target=3_000, drawdown_type="intraday",
                           daily_loss_limit=0)


def test_explicit_decision_day_includes_waiting_before_first_trade():
    result = evaluate_quality(
        (TradePath(3, 3_000, (-1, 3_000)),), (1,), config(), data_end_day=30,
    )
    start = result.starts[0]
    assert start.status == "passed"
    assert start.pass_duration_calendar_days == 3
    assert start.pass_duration_trading_sessions == 3


def test_right_censored_starts_have_bounded_deadline_probability():
    result = evaluate_quality(
        (TradePath(1, 3_000, (-1, 3_000)),), (1, 25), config(),
        data_end_day=30, horizon_days=10,
    )
    assert [item.status for item in result.starts] == ["passed", "censored"]
    deadline = result.deadlines[0]
    assert (deadline.lower_bound, deadline.upper_bound) == (0.5, 1.0)


def test_block_count_exposes_overlapping_start_dependence():
    result = evaluate_quality(
        (), (1, 2, 3, 12, 13), config(), data_end_day=50, horizon_days=10,
    )
    assert result.nonoverlapping_block_count == 2
    assert result.complete_count == 5
    assert result.expired_count == 5
