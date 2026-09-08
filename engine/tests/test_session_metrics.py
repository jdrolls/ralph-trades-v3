import math

import pandas as pd

from src.core.apex import calculate_market_edge
from src.core.session_metrics import calculate_session_metrics, session_key


def trades(rows):
    return pd.DataFrame(rows)


def test_initial_loss_drawdown_uses_starting_capital():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": -100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": 200.0},
    ]), capital_denominator=1_000.0)

    assert metrics["max_drawdown"] == 100.0
    assert metrics["max_drawdown_pct"] == 0.1


def test_no_downside_has_no_invented_sortino_multiplier():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 10.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": 20.0},
    ]))

    assert metrics["status"] == "no_downside"
    assert metrics["sortino"] == 0.0


def test_one_downside_uses_target_downside_semideviation():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 10.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -5.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 15.0},
    ]), capital_denominator=1_000.0)

    expected = ((10.0 - 5.0 + 15.0) / 3.0) / (5.0 / math.sqrt(3.0)) * math.sqrt(252)
    assert metrics["sortino_status"] == "valid"
    assert math.isclose(metrics["sortino"], expected)


def test_insufficient_constant_and_malformed_data_return_no_confidence():
    single = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 10.0},
    ]))
    constant = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 0.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": 0.0},
    ]))
    malformed = calculate_session_metrics(trades([
        {"CloseTime": "not-a-time", "Profit": 10.0},
    ]))

    assert single["status"] == "insufficient_observations"
    assert constant["status"] == "constant_returns"
    assert malformed["status"] == "malformed"
    assert not single["dsr_eligible"]
    assert not constant["dsr_eligible"]
    assert not malformed["dsr_eligible"]


def test_session_boundary_uses_new_york_1800_including_dst():
    assert session_key("2026-03-09T21:59:00Z").date().isoformat() == "2026-03-09"
    assert session_key("2026-03-09T22:00:00Z").date().isoformat() == "2026-03-10"


def test_flat_sessions_only_come_from_actual_evaluated_bars():
    trade_data = trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": -50.0},
    ])
    bars = pd.DataFrame(index=pd.to_datetime([
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z", "2026-01-07T20:00:00Z",
    ]))

    metrics = calculate_session_metrics(trade_data, evaluated_bars=bars, capital_denominator=1_000.0)

    assert metrics["session_pnl"] == [100.0, 0.0, -50.0]
    assert metrics["observation_count"] == 3


def test_market_edge_uses_the_canonical_initial_equity_drawdown():
    edge = calculate_market_edge(
        trades([
            {"CloseTime": "2026-01-05T20:00:00Z", "Profit": -100.0},
            {"CloseTime": "2026-01-06T20:00:00Z", "Profit": 200.0},
        ]),
        capital_denominator=1_000.0,
        evaluated_session_labels=["2026-01-05", "2026-01-06"],
    )

    assert edge["metric_contract"]["metric_version"] == "session-return-v2"
    assert edge["session_metrics"]["calendar_verified"] is True
    assert edge["max_drawdown_pct"] == 0.1


def test_trade_partition_does_not_change_session_returns_or_metrics():
    combined = trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 75.0},
        {"CloseTime": "2026-01-08T20:00:00Z", "Profit": -25.0},
    ])
    partitioned = trades([
        {"CloseTime": "2026-01-05T19:00:00Z", "Profit": 40.0},
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 60.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -20.0},
        {"CloseTime": "2026-01-06T21:00:00Z", "Profit": -30.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 75.0},
        {"CloseTime": "2026-01-08T20:00:00Z", "Profit": -25.0},
    ])

    combined_metrics = calculate_session_metrics(combined)
    partitioned_metrics = calculate_session_metrics(partitioned)

    assert combined_metrics["session_returns"] == partitioned_metrics["session_returns"]
    assert math.isclose(combined_metrics["sharpe"], partitioned_metrics["sharpe"])


def test_calendar_spacing_with_observed_flat_sessions_changes_statistics():
    consecutive = trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0},
    ])
    spaced_bars = pd.DataFrame(index=pd.to_datetime([
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z", "2026-01-07T20:00:00Z",
        "2026-01-08T20:00:00Z", "2026-01-09T20:00:00Z",
    ]))
    spaced = calculate_session_metrics(consecutive, evaluated_bars=spaced_bars)
    compact = calculate_session_metrics(consecutive)

    assert spaced["observation_count"] == 5
    assert compact["observation_count"] == 2
    assert spaced["sharpe"] != compact["sharpe"]


def test_equal_losses_use_full_sample_target_downside_semideviation():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": -10.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -10.0},
    ]), capital_denominator=1_000.0)

    assert metrics["sortino_status"] == "valid"
    assert math.isclose(metrics["sortino"], -math.sqrt(252))


def test_sortino_readiness_is_independent_of_sharpe_readiness():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": -10.0},
    ]), capital_denominator=1_000.0)

    assert metrics["status"] == "insufficient_observations"
    assert metrics["sharpe_status"] == "insufficient_observations"
    assert metrics["sortino_status"] == "valid"
    assert math.isclose(metrics["sortino"], -math.sqrt(252))


def test_all_positive_returns_keep_sortino_finite_and_unavailable():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 10.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": 20.0},
    ]))

    assert metrics["sortino"] == 0.0
    assert metrics["sortino_status"] == "no_downside"


def test_empty_trades_preserve_evidenced_zero_return_sessions():
    bars = pd.DataFrame(index=pd.to_datetime([
        "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
    ]))
    metrics = calculate_session_metrics(pd.DataFrame(), evaluated_bars=bars)

    assert metrics["session_pnl"] == [0.0, 0.0]
    assert metrics["observation_count"] == 2
    assert metrics["status"] == "constant_returns"
    assert metrics["calendar_verified"] is True


def test_session_labels_preserve_dst_session_dates_without_utc_round_trip():
    metrics = calculate_session_metrics(
        trades([{"CloseTime": "2026-03-09T22:00:00Z", "Profit": 10.0}]),
        evaluated_session_labels=["2026-03-10"],
    )

    assert metrics["status"] == "insufficient_observations"
    assert metrics["session_dates"] == ["2026-03-10"]
    assert metrics["calendar_verified"] is True


def test_sparse_trade_only_sample_cannot_become_dsr_eligible():
    metrics = calculate_session_metrics(trades([
        {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
        {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -25.0},
        {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 50.0},
        {"CloseTime": "2026-01-08T20:00:00Z", "Profit": -10.0},
    ]))

    assert metrics["calendar_verified"] is False
    assert metrics["dsr_eligible"] is False
