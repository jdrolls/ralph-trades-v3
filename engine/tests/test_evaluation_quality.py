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


def test_timed_path_does_not_move_future_drawdown_before_source_cutoff():
    from src.core.evaluation_quality import TimedTradePath
    from src.core.apex_evaluation_product import purchased_apex_50k_contracts
    config = purchased_apex_50k_contracts(1, platform='tradovate')[0]
    start = date(2026, 7, 1).toordinal()
    path = TimedTradePath(start + 2, -2100., (0., 100., -2100.),
        entry_session_day=start, point_session_days=(start, start, start + 2))
    prefix = evaluate_quality([path], [start], config, data_end_day=start)
    assert prefix.starts[0].status == 'censored'
    complete = evaluate_quality([path], [start], config, data_end_day=start + 2)
    assert complete.starts[0].status == 'failed'


def test_fresh_account_waits_for_new_entry_and_forced_data_end_is_not_a_pass():
    from src.core.evaluation_quality import TimedTradePath
    from src.core.apex_evaluation_product import purchased_apex_50k_contracts
    config = purchased_apex_50k_contracts(1, platform='tradovate')[0]
    start = date(2026, 7, 1).toordinal()
    inherited = TimedTradePath(start, 3100., (0., 3100.),
        entry_session_day=start - 1, point_session_days=(start - 1, start))
    still_open = TimedTradePath(start + 1, 3100., (0., 3100.),
        entry_session_day=start, point_session_days=(start, start + 1), closed=False)
    quality = evaluate_quality([inherited, still_open], [start], config, data_end_day=start + 1)
    assert quality.starts[0].status == 'censored'
    assert quality.pass_count == 0


def test_timed_eod_path_updates_trailing_floor_only_at_session_boundary():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    eod = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
                          profit_target=3_000, drawdown_type="eod",
                          daily_loss_limit=0)
    # The +$1,500 intraday high must not raise an EOD floor. A later -$1,000
    # point is therefore safe against the original $48K floor.
    path = TimedTradePath(start, -1_000., (0., 1_500., -1_000.),
        entry_session_day=start, point_session_days=(start, start, start))
    quality = evaluate_quality([path], [start], eod, data_end_day=start)
    assert quality.starts[0].status == "censored"


def test_timed_eod_path_applies_prior_close_to_next_session_floor():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    eod = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
                          profit_target=10_000, drawdown_type="eod",
                          daily_loss_limit=0)
    first = TimedTradePath(start, 1_500., (0., 1_500.),
        entry_session_day=start, point_session_days=(start, start))
    # Prior EOD close raises the next session's floor to 49,500. A -$2,100
    # excursion from the 51,500 balance therefore breaches at 49,400.
    second = TimedTradePath(start + 1, -2_100., (0., -2_100.),
        entry_session_day=start + 1, point_session_days=(start + 1, start + 1))
    quality = evaluate_quality([first, second], [start], eod, data_end_day=start + 1)
    assert quality.starts[0].status == "failed"
    assert quality.starts[0].reason == "drawdown"


def test_timed_eod_daily_loss_flattens_and_resumes_next_session():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    eod = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
                          profit_target=3_000, drawdown_type="eod",
                          daily_loss_limit=1_000)
    stopped = TimedTradePath(start, 3_000., (0., -1_000., 3_000.),
        entry_session_day=start, point_session_days=(start, start, start))
    next_day = TimedTradePath(start + 1, 4_000., (0., 4_000.),
        entry_session_day=start + 1, point_session_days=(start + 1, start + 1))
    quality = evaluate_quality([stopped, next_day], [start], eod,
                               data_end_day=start + 1)
    assert quality.starts[0].status == "passed"
    assert quality.starts[0].pass_duration_calendar_days == 2


def test_timed_product_consistency_rejects_concentrated_pass():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    config = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
        profit_target=3_000, drawdown_type="eod", daily_loss_limit=0,
        eval_consistency_threshold=0.50)
    concentrated = TimedTradePath(start, 3_000., (0., 3_000.),
        entry_session_day=start, point_session_days=(start, start))
    result = evaluate_quality([concentrated], [start], config, data_end_day=start)
    assert result.starts[0].status == "failed"
    assert result.starts[0].reason == "consistency"


def test_timed_product_consistency_accepts_distributed_pass():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    config = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
        profit_target=3_000, drawdown_type="eod", daily_loss_limit=0,
        eval_consistency_threshold=0.50)
    paths = [TimedTradePath(start + index, 1_000., (0., 1_000.),
        entry_session_day=start + index,
        point_session_days=(start + index, start + index)) for index in range(3)]
    result = evaluate_quality(paths, [start], config, data_end_day=start + 2)
    assert result.starts[0].status == "passed"


def test_timed_product_consistency_can_fail_exact_threshold_by_product_rule():
    from src.core.evaluation_quality import TimedTradePath
    start = date(2026, 7, 1).toordinal()
    config = SimpleNamespace(account_size=50_000, trailing_drawdown=2_000,
        profit_target=3_000, drawdown_type="eod", daily_loss_limit=0,
        eval_consistency_threshold=0.50, eval_consistency_equality_fails=True)
    paths = [TimedTradePath(start + index, 1_500., (0., 1_500.),
        entry_session_day=start + index,
        point_session_days=(start + index, start + index)) for index in range(2)]
    result = evaluate_quality(paths, [start], config, data_end_day=start + 1)
    assert result.starts[0].status == "failed"
    assert result.starts[0].reason == "consistency"
