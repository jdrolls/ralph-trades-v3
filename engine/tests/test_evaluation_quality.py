from types import SimpleNamespace
from datetime import date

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
    # Six source days are available after day 25, enough to resolve the
    # three-session deadline but not the ten-session deadline.
    assert (result.deadlines[0].lower_bound, result.deadlines[0].upper_bound) == (0.5, 0.5)
    deadline = result.deadlines[2]
    assert (deadline.lower_bound, deadline.upper_bound) == (0.5, 1.0)


def test_trading_sessions_skip_weekends_and_terminal_pass_is_observed_in_prefix():
    friday = date(2026, 1, 2).toordinal()
    monday = date(2026, 1, 5).toordinal()
    result = evaluate_quality(
        (TradePath(monday, 3_000, (-1, 3_000)),), (friday,), config(),
        data_end_day=monday, horizon_days=10, deadlines=(2, 3),
    )
    start = result.starts[0]
    assert start.status == "passed"
    assert start.pass_duration_calendar_days == 4
    assert start.pass_duration_trading_sessions == 2


def test_prefix_failure_is_observed_even_when_full_horizon_is_censored():
    monday = date(2026, 1, 5).toordinal()
    result = evaluate_quality(
        (TradePath(monday, -2_501, (-2_501, -2_501)),), (monday,), config(),
        data_end_day=monday, horizon_days=10,
    )
    assert result.starts[0].status == "failed"
    assert result.starts[0].pass_duration_calendar_days is None


def test_censoring_is_deadline_specific_after_enough_sessions_are_observed():
    monday = date(2026, 1, 5).toordinal()
    friday = date(2026, 1, 9).toordinal()
    result = evaluate_quality(
        (), (monday,), config(), data_end_day=friday, horizon_days=10,
        deadlines=(3, 10),
    )
    assert result.starts[0].status == "censored"
    assert result.deadlines[0].censored_count == 0
    assert result.deadlines[0].lower_bound == result.deadlines[0].upper_bound == 0
    assert result.deadlines[1].censored_count == 1


def test_block_count_exposes_overlapping_start_dependence():
    result = evaluate_quality(
        (), (1, 2, 3, 12, 13), config(), data_end_day=50, horizon_days=10,
    )
    assert result.nonoverlapping_block_count == 2
    assert result.complete_count == 5
    assert result.expired_count == 5
