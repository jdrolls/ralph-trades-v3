"""Synthetic tests for bulenox_payout_sizing_experiment.py."""

from __future__ import annotations

from datetime import date, timedelta

from bulenox_payout_sizing_experiment import (
    PolicyCell,
    PayoutRules,
    SimulationResult,
    aggregate_results,
    is_consistency_safe,
    scale_trade_values,
    simulate_policy_from_start,
)


def make_rules() -> PayoutRules:
    """Return compact Bulenox-like rules for synthetic simulations."""
    return PayoutRules(
        account_size=50000.0,
        trailing_drawdown=2500.0,
        safety_net_buffer=100.0,
        consistency_threshold=0.40,
        payout_qualifying_days=10,
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=1500.0,
    )


def make_trade(day: date, profit: float, mae: float = 0.0) -> dict[str, object]:
    """Build one synthetic trade dict with the required raw stream fields."""
    stamp = f"{day.isoformat()}T10:00:00"
    return {"Profit": profit, "MAE": mae, "EntryTime": stamp, "ExitTime": stamp}


def test_size_scaling_multiplies_profit_and_mae_by_target_over_base_size() -> None:
    """Size scaling multiplies Profit and MAE by S/2.0."""
    trade = {"Profit": 200.0, "MAE": 80.0, "EntryTime": "2026-01-01T10:00:00"}

    profit, mae = scale_trade_values(trade, target_size=0.5)

    assert profit == 50.0
    assert mae == 20.0


def test_consistency_rule_passes_and_fails_at_40_percent_boundary() -> None:
    """The 40% consistency boundary is inclusive on the dominant day.

    Rule: the single biggest trading day must be <= 40% of total profit since
    the last payout. Build a 3-day window totaling 1000 so the dominant day can
    sit exactly on, and just over, the 40% line.
    """
    d1 = date(2026, 1, 1)
    d2 = date(2026, 1, 2)
    d3 = date(2026, 1, 3)

    # Dominant day == exactly 40% of total (400 of 1000) -> safe (inclusive boundary).
    assert is_consistency_safe({d1: 400.0, d2: 300.0, d3: 300.0}, 0.40) is True
    # Dominant day just over 40% (401 of 1000) -> unsafe.
    assert is_consistency_safe({d1: 401.0, d2: 300.0, d3: 299.0}, 0.40) is False
    # Dominant day well over 40% (600 of 1000 == 60%) -> unsafe.
    assert is_consistency_safe({d1: 600.0, d2: 400.0}, 0.40) is False
    # Non-positive total profit is never payout-safe.
    assert is_consistency_safe({d1: -100.0, d2: 50.0}, 0.40) is False


def test_ten_trading_day_gate_blocks_early_first_payout() -> None:
    """Nine profitable trading days cannot trigger the first payout."""
    start = date(2026, 1, 1)
    trades = [make_trade(start + timedelta(days=i), 200.0) for i in range(9)]

    result = simulate_policy_from_start(trades, 0, PolicyCell("none", 2.0), make_rules())

    assert result.num_payouts == 0
    assert result.days_to_first_payout is None
    assert result.total_extracted == 0.0


def test_second_payout_waits_until_following_wednesday() -> None:
    """The second payout occurs on the following Wednesday, not before."""
    start = date(2026, 1, 1)
    trades = [make_trade(start + timedelta(days=i), 200.0) for i in range(10)]
    trades.extend(
        [
            make_trade(date(2026, 1, 11), 300.0),
            make_trade(date(2026, 1, 12), 300.0),
            make_trade(date(2026, 1, 13), 300.0),
            make_trade(date(2026, 1, 14), 0.0),
        ]
    )

    result = simulate_policy_from_start(trades, 0, PolicyCell("none", 2.0), make_rules())

    assert result.num_payouts == 2
    assert result.payouts[0].payout_date == date(2026, 1, 10)
    assert result.payouts[1].payout_date == date(2026, 1, 14)
    assert result.days_to_second_payout == 13


def test_lock_and_coast_switches_size_after_first_payout_trigger() -> None:
    """Lock-and-coast keeps base size through the first payout trade, then reduces."""
    start = date(2026, 1, 1)
    trades = [make_trade(start + timedelta(days=i), 200.0) for i in range(10)]
    trades.append(make_trade(date(2026, 1, 11), 400.0))

    result = simulate_policy_from_start(
        trades,
        0,
        PolicyCell("lock-and-coast", base_size=2.0, reduce_to_size=0.5),
        make_rules(),
    )

    assert result.num_payouts == 1
    assert result.size_by_trade[:10] == [2.0] * 10
    assert result.size_by_trade[10] == 0.5


def test_mae_breach_blows_account_before_trade_profit_is_applied() -> None:
    """An intra-trade MAE breach blows the account before realized PnL is applied."""
    trades = [make_trade(date(2026, 1, 1), profit=10000.0, mae=2600.0)]

    result = simulate_policy_from_start(trades, 0, PolicyCell("none", 2.0), make_rules())

    assert result.blown
    assert result.num_payouts == 0
    assert result.total_extracted == 0.0


def test_metric_aggregation_over_multiple_starts() -> None:
    """Aggregate metrics average payouts, extraction, payout probabilities, and blow rate."""
    policy = PolicyCell("none", 2.0)
    results = [
        SimulationResult(
            start_index=0,
            start_date=date(2026, 1, 1),
            blown=False,
            num_payouts=2,
            total_extracted=2500.0,
            days_to_first_payout=10,
            days_to_second_payout=17,
        ),
        SimulationResult(
            start_index=5,
            start_date=date(2026, 2, 1),
            blown=True,
            num_payouts=0,
            total_extracted=0.0,
            days_to_first_payout=None,
            days_to_second_payout=None,
        ),
    ]

    row = aggregate_results(policy, results)

    assert row["p_ge_1_payout"] == 0.5
    assert row["p_ge_2_payouts"] == 0.5
    assert row["mean_days_to_first_payout"] == 10.0
    assert row["mean_days_to_second_payout"] == 17.0
    assert row["mean_num_payouts"] == 1.0
    assert row["mean_total_extracted_90d"] == 1250.0
    assert row["blow_rate"] == 0.5
