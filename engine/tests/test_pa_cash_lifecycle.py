"""Deterministic cash-lifecycle regressions for issue #1898."""

from dataclasses import replace
from datetime import date
import json

import numpy as np
import pytest
from src.core.apex import (
    APEX_V4_ACCOUNTS,
    canonical_apex_pa_lifecycle_contract,
    run_pa_cash_lifecycle_batch,
    score_for_pa,
)
from src.core.pa_lifecycle import (
    AccountStartState,
    EvaluationHandoff,
    LifecycleContractError,
    PALifecycleContract,
    PendingPayout,
    PayoutRule,
    PropCost,
    ScalingTier,
    SplitTier,
    TradePath,
    aggregate_lifecycle_results,
    economic_score,
    lifecycle_result_from_dict,
    simulate_pa_lifecycle,
    simulate_fresh_attempt,
    validate_lifecycle_conservation,
    simulate_pa_lifecycle_optimized,
)


def contract(**payout_overrides) -> PALifecycleContract:
    payout_values = {
        "qualifying_days": 3,
        "minimum_qualifying_profit": 100.0,
        "consistency_threshold": 0.40,
        "consistency_equality": "allowed",
        "minimum_gross": 0.0,
        "reserve_balance": 50_000.0,
        "ordinal_caps": (1_500.0,),
        "cap_after_schedule": 1_500.0,
        "split_tiers": (SplitTier(None, 1.0),),
    }
    payout_values.update(payout_overrides)
    payout = PayoutRule(**payout_values)
    return PALifecycleContract(
        firm="synthetic",
        product="cash-lifecycle-fixture",
        plan="50k-eod",
        account_size=50_000.0,
        phase="pa",
        drawdown_mode="eod",
        trailing_distance=2_500.0,
        daily_loss_limit=0.0,
        maximum_contract_ratio=1.0,
        starting_contract_ratio=1.0,
        scaling_trigger_balance=None,
        lock_trigger_balance=52_600.0,
        locked_floor_balance=50_100.0,
        post_payout_floor_balance=50_100.0,
        payout=payout,
        rule_version="synthetic-v1",
        effective_date="2026-09-14",
        session_calendar_id="fixture-session-calendar-v1",
        evidence=("issue-1898-hand-calculated-fixture",),
    )


def test_canonical_apex_cash_contract_is_exact_and_fail_closed():
    eod_50k = replace(
        APEX_V4_ACCOUNTS[50000], drawdown_type="eod", daily_loss_limit=1000.0
    )
    resolved, error = canonical_apex_pa_lifecycle_contract(eod_50k, 2.0)
    assert error is None
    assert resolved is not None
    assert resolved.product == "performance-account"
    assert resolved.plan == "50k-eod-trailing"
    assert resolved.payout.ordinal_caps == (
        1500.0, 1500.0, 2000.0, 2500.0, 2500.0, 3000.0,
    )
    assert resolved.payout.maximum_payouts == 6
    assert resolved.payout.reserve_balance == 52100.0
    assert resolved.lock_trigger_balance == 52100.0
    assert resolved.locked_floor_balance == 50100.0
    assert resolved.payout.minimum_gross == 500.0
    assert resolved.payout.minimum_qualifying_profit == 250.0
    assert resolved.payout.consistency_equality == "blocked"
    assert resolved.inactivity_window_days == 30
    assert resolved.inactivity_required_profit_days == 2
    assert resolved.inactivity_min_day_profit == 50.0
    assert [tier.minimum_balance for tier in resolved.scaling_tiers] == [
        50000.0, 51500.0, 53000.0, 56000.0,
    ]
    # The $500 minimum plus the $52,100 reserve yields the documented $52,600
    # minimum balance for a request without confusing it with the drawdown lock.
    assert resolved.payout.reserve_balance + resolved.payout.minimum_gross == 52600.0
    assert resolved.payout.settlement_delay_days == 11

    default_contract, default_error = canonical_apex_pa_lifecycle_contract(
        replace(APEX_V4_ACCOUNTS[100000], drawdown_type="eod", daily_loss_limit=1750.0),
        3.0,
    )
    assert default_error is None
    assert default_contract is not None
    assert default_contract.plan == "100k-eod-trailing"
    assert default_contract.payout.minimum_qualifying_profit == 300.0
    assert default_contract.payout.ordinal_caps == (
        2000.0, 2500.0, 2500.0, 3000.0, 4000.0, 4000.0,
    )

    unsupported, reason = canonical_apex_pa_lifecycle_contract(
        replace(APEX_V4_ACCOUNTS[100000], drawdown_type="intraday"), 1.0
    )
    assert unsupported is None
    assert "EOD-trailing" in reason


def trade(day: int, profit: float, *path: float, cost: float = 0.0) -> TradePath:
    return TradePath(day, profit, tuple(path or (0.0, profit)), cost)


def test_paid_then_failed_debits_equity_but_keeps_received_cash():
    result = simulate_pa_lifecycle(
        [trade(1, 1_000), trade(2, 1_000), trade(3, 1_000), trade(4, -2_000)],
        contract(),
        horizon_end_day=4,
    )

    assert result.account_terminal is True
    assert result.terminal_reason == "drawdown_breach"
    assert result.gross_withdrawals == pytest.approx(1_500.0)
    assert result.trader_cash_received == pytest.approx(1_500.0)
    assert result.net_cash == pytest.approx(1_500.0)
    assert result.final_balance == pytest.approx(49_500.0)
    assert result.payout_count == 1
    assert result.perspective == "pa_conditional"
    assert result.session_calendar_id == "fixture-session-calendar-v1"
    assert result.starting_state.balance == pytest.approx(50_000.0)


def test_gross_debit_and_trader_split_are_distinct():
    rules = contract(
        qualifying_days=2,
        consistency_threshold=None,
        ordinal_caps=(1_000.0,),
        cap_after_schedule=1_000.0,
        split_tiers=(SplitTier(None, 0.9),),
    )
    result = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], rules, horizon_end_day=2,
    )

    assert result.gross_withdrawals == pytest.approx(1_000.0)
    assert result.trader_cash_received == pytest.approx(900.0)
    assert result.final_balance == pytest.approx(50_000.0)


def test_pending_and_denied_requests_credit_no_cash():
    pending_contract = contract(
        qualifying_days=2,
        consistency_threshold=None,
        ordinal_caps=(1_000.0,),
        cap_after_schedule=1_000.0,
        settlement_delay_days=2,
    )
    pending = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], pending_contract, horizon_end_day=2,
    )
    assert pending.gross_withdrawals == pytest.approx(1_000.0)
    assert pending.trader_cash_received == 0.0
    assert pending.payout_request_count == 1
    assert pending.payout_count == 0
    assert not any(event.kind == "payout_settled" for event in pending.ledger)

    denied_rule = replace(pending_contract.payout, settlement_delay_days=0,
                          denied_ordinals=frozenset({1}))
    denied = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)],
        replace(pending_contract, payout=denied_rule),
        horizon_end_day=2,
    )
    assert denied.gross_withdrawals == 0.0
    assert denied.trader_cash_received == 0.0
    assert denied.payout_request_count == 1
    assert denied.payout_count == 0
    assert any(event.kind == "payout_denied" for event in denied.ledger)


def test_cumulative_split_tier_and_transfer_cost_are_exact():
    result = simulate_pa_lifecycle(
        [trade(1, 1_000), trade(2, 1_000), trade(3, 1_000)],
        contract(
            split_tiers=(SplitTier(1_000.0, 1.0), SplitTier(None, 0.9)),
            transfer_cost=25.0,
        ),
        horizon_end_day=3,
    )

    assert result.gross_withdrawals == pytest.approx(1_500.0)
    assert result.trader_cash_received == pytest.approx(1_425.0)
    assert result.transfer_costs == pytest.approx(25.0)
    assert sum(event.transfer_cost_delta for event in result.ledger) == pytest.approx(25.0)
    validate_lifecycle_conservation(result)


def test_consistency_equality_is_a_versioned_rule_boundary():
    trades = [trade(1, 500), trade(2, 500)]
    allowed = contract(
        qualifying_days=2,
        consistency_threshold=0.5,
        consistency_equality="allowed",
        ordinal_caps=(1_000.0,),
        cap_after_schedule=1_000.0,
    )
    blocked = replace(
        allowed,
        payout=replace(allowed.payout, consistency_equality="blocked"),
        rule_version="synthetic-strict-v1",
    )

    assert simulate_pa_lifecycle(trades, allowed, horizon_end_day=2).payout_count == 1
    assert simulate_pa_lifecycle(trades, blocked, horizon_end_day=2).payout_count == 0


def test_intraday_peak_before_reversal_and_exact_floor_touch_fail():
    intraday = replace(
        contract(qualifying_days=5),
        drawdown_mode="intraday",
        lock_trigger_balance=None,
        locked_floor_balance=None,
    )
    result = simulate_pa_lifecycle(
        [trade(1, 1_000, 0.0, 5_000.0, -100.0, 1_000.0)],
        intraday,
        horizon_end_day=1,
    )
    touch = simulate_pa_lifecycle(
        [trade(1, -2_500.0, 0.0, -2_500.0)],
        intraday,
        horizon_end_day=1,
    )

    assert result.terminal_reason == "drawdown_breach"
    assert touch.terminal_reason == "drawdown_breach"


def test_final_session_closes_once_and_can_settle_a_payout():
    result = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)],
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
        ),
        horizon_end_day=2,
    )

    assert result.payout_count == 1
    assert len([event for event in result.ledger if event.kind == "payout_requested"]) == 1


def test_settlement_after_horizon_is_not_received_within_horizon():
    result = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)],
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
            settlement_delay_days=1,
        ),
        horizon_end_day=2,
    )
    assert result.trader_cash_received == 0.0
    assert result.first_receipt_day is None
    assert result.payout_count == 0


def test_prop_costs_are_itemized_and_transaction_cost_is_not_double_charged():
    result = simulate_pa_lifecycle(
        [trade(1, 500, cost=3.10), trade(2, 500, cost=3.10)],
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
        ),
        horizon_end_day=2,
        prop_costs=[
            PropCost(0, "evaluation", 35.0),
            PropCost(1, "activation", 140.0),
            PropCost(2, "renewal", 20.0, incremental=False),
        ],
    )

    assert result.trader_cash_received == pytest.approx(1_000.0)
    assert result.incremental_prop_costs == pytest.approx(175.0)
    assert result.sunk_prop_costs == pytest.approx(20.0)
    assert result.net_cash == pytest.approx(825.0)


def test_missing_follow_up_is_censored_and_not_economic_evidence():
    result = simulate_pa_lifecycle(
        [trade(1, 100)], contract(qualifying_days=5), horizon_end_day=10,
    )
    aggregate = aggregate_lifecycle_results([result])

    assert result.data_censored is True
    assert aggregate["supported"] is False
    with pytest.raises(ValueError, match="censored"):
        economic_score(result)


def test_unconditional_net_cash_does_not_multiply_by_survival():
    paid_failure = simulate_pa_lifecycle(
        [trade(1, 1_000), trade(2, 1_000), trade(3, 1_000), trade(4, -2_000)],
        contract(), horizon_end_day=4,
    )
    survivor = simulate_pa_lifecycle(
        [trade(1, 100)], contract(qualifying_days=5), horizon_end_day=4,
        require_data_through_horizon=False,
    )
    aggregate = aggregate_lifecycle_results([paid_failure, survivor])

    assert aggregate["failure_probability"] == pytest.approx(0.5)
    assert economic_score(aggregate) == pytest.approx(750.0)
    assert score_for_pa(aggregate) == pytest.approx(750.0)

    with pytest.raises(ValueError, match="model identity"):
        score_for_pa({"supported": True, "mean_net_cash": 750.0})


def test_incomplete_product_identity_fails_loudly():
    invalid = replace(contract(), product="", evidence=())
    with pytest.raises(LifecycleContractError, match="firm/product/plan"):
        simulate_pa_lifecycle([], invalid, horizon_end_day=1)

    for field in (
        "scaling_trigger_balance",
        "lock_trigger_balance",
        "locked_floor_balance",
        "post_payout_floor_balance",
    ):
        invalid = replace(contract(), **{field: float("nan")})
        with pytest.raises(LifecycleContractError, match="must be finite"):
            simulate_pa_lifecycle([], invalid, horizon_end_day=1)

    invalid_policy = replace(
        contract(),
        payout=replace(
            contract().payout,
            consistency_failure_policy="reset_cycle",
        ),
    )
    with pytest.raises(LifecycleContractError, match="reset policy"):
        simulate_pa_lifecycle([], invalid_policy, horizon_end_day=1)

    with pytest.raises(LifecycleContractError, match="calendar identity"):
        simulate_pa_lifecycle(
            [], replace(contract(), session_calendar_id=""), horizon_end_day=1
        )


def test_continuation_state_excludes_sunk_cash_and_costs():
    state = AccountStartState(
        balance=51_000.0,
        peak_balance=52_600.0,
        liquidation_floor=50_100.0,
        payout_ordinal=1,
        cumulative_payout_requests=1,
        cumulative_gross_withdrawn=1_500.0,
        cumulative_trader_receipts=1_500.0,
        cumulative_prop_costs=175.0,
    )
    result = simulate_pa_lifecycle(
        [trade(10, 300)], contract(qualifying_days=5), horizon_end_day=10,
        start_state=state,
    )

    assert result.trader_cash_received == 0.0
    assert result.incremental_prop_costs == 0.0
    assert result.sunk_prop_costs == pytest.approx(175.0)
    assert result.net_cash == 0.0
    assert result.perspective == "continuation"
    assert result.starting_state == state


def test_continuation_rejects_floor_below_contract_implied_floor():
    state = AccountStartState(
        balance=50_000.0,
        peak_balance=50_000.0,
        liquidation_floor=0.0,
        strategy_identity="fixed-v1",
    )
    with pytest.raises(ValueError, match="contract-implied floor"):
        simulate_pa_lifecycle(
            [trade(1, -2_500.0)],
            contract(qualifying_days=99),
            horizon_end_day=1,
            start_state=state,
        )


def test_future_renewal_is_not_charged_after_terminal_failure():
    result = simulate_pa_lifecycle(
        [trade(1, -2_500.0, 0.0, -2_500.0)],
        contract(qualifying_days=5),
        horizon_end_day=10,
        prop_costs=[PropCost(1, "evaluation", 35.0), PropCost(5, "renewal", 50.0)],
    )

    assert result.account_terminal is True
    assert result.incremental_prop_costs == pytest.approx(35.0)


def test_serialized_result_round_trip_preserves_provenance_and_ledger():
    original = simulate_pa_lifecycle(
        [trade(1, 1_000), trade(2, 1_000), trade(3, 1_000)],
        contract(), horizon_end_day=3,
    )
    restored = lifecycle_result_from_dict(json.loads(json.dumps(original.to_dict())))

    assert restored == original


def test_mixed_rule_versions_cannot_be_aggregated():
    original = simulate_pa_lifecycle(
        [trade(1, 100)], contract(qualifying_days=5), horizon_end_day=1,
    )
    other = replace(original, rule_version="synthetic-v2")
    with pytest.raises(ValueError, match="mixed model identities"):
        aggregate_lifecycle_results([original, other])

    other_calendar = replace(original, session_calendar_id="other-calendar-v1")
    with pytest.raises(ValueError, match="mixed model identities"):
        aggregate_lifecycle_results([original, other_calendar])

    other_horizon = simulate_pa_lifecycle(
        [trade(1, 100)], contract(qualifying_days=5), horizon_end_day=2,
        require_data_through_horizon=False,
    )
    with pytest.raises(ValueError, match="mixed model identities"):
        aggregate_lifecycle_results([original, other_horizon])


def test_firm_required_scaling_tiers_move_up_and_down_at_session_close():
    tiered = replace(
        contract(qualifying_days=99),
        starting_contract_ratio=0.5,
        scaling_tiers=(
            ScalingTier(50_000.0, 0.5, 500.0),
            ScalingTier(52_000.0, 1.0, 1_000.0),
        ),
    )
    result = simulate_pa_lifecycle(
        [trade(1, 4_000), trade(2, -1_000), trade(3, 1_000)],
        tiered, horizon_end_day=3,
    )

    # +2000 at level 1, -1000 at level 2, +500 after the EOD tier-down.
    assert result.final_balance == pytest.approx(51_500.0)


def test_expiry_and_inactivity_are_explicit_terminal_events():
    expiring = replace(contract(qualifying_days=99), account_expiry_days=2)
    expired = simulate_pa_lifecycle(
        [trade(1, 100), trade(3, 5_000)], expiring, horizon_end_day=3,
    )
    assert expired.terminal_reason == "expired"
    assert expired.final_balance == pytest.approx(50_100.0)

    inactivity = replace(
        contract(qualifying_days=99),
        inactivity_window_days=2,
        inactivity_required_profit_days=1,
        inactivity_min_day_profit=50.0,
    )
    inactive = simulate_pa_lifecycle(
        [trade(1, 0), trade(3, 5_000)], inactivity, horizon_end_day=3,
    )
    assert inactive.terminal_reason == "inactivity"
    assert inactive.final_balance == pytest.approx(50_000.0)


def test_pending_payout_does_not_settle_after_expiry_unless_rules_allow_it():
    expiring = replace(
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            settlement_delay_days=1,
            debit_timing="settlement",
            ordinal_caps=(1_000.0,),
        ),
        account_expiry_days=2,
    )
    expired = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], expiring, horizon_end_day=4,
    )

    assert expired.terminal_reason == "expired"
    assert expired.trader_cash_received == 0.0
    assert expired.payout_count == 0
    assert [event.kind for event in expired.ledger][-2:] == [
        "account_expired", "payout_canceled"
    ]

    surviving = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)],
        replace(
            expiring,
            payout=replace(expiring.payout, pending_survives_failure=True),
        ),
        horizon_end_day=4,
    )
    assert surviving.terminal_reason == "expired"
    assert surviving.trader_cash_received == pytest.approx(1_000.0)
    assert surviving.payout_count == 1


def test_request_weekday_window_is_deterministic():
    monday = date(2026, 9, 14).toordinal()
    weekday_rule = contract(
        qualifying_days=2,
        consistency_threshold=None,
        request_weekdays=(2,),
        ordinal_caps=(1_500.0,),
        cap_after_schedule=1_500.0,
    )
    result = simulate_pa_lifecycle(
        [trade(monday, 500), trade(monday + 1, 500), trade(monday + 2, 500)],
        weekday_rule, horizon_end_day=monday + 2,
    )
    assert result.payout_count == 1
    assert result.first_receipt_day == monday + 2


def test_no_trade_calendar_day_can_request_and_settle():
    monday = date(2026, 9, 14).toordinal()
    result = simulate_pa_lifecycle(
        [trade(monday, 500), trade(monday + 1, 500)],
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            request_weekdays=(2,),
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
        ),
        horizon_end_day=monday + 2,
        require_data_through_horizon=False,
    )

    assert result.payout_count == 1
    assert result.first_receipt_day == monday + 2
    assert result.first_receipt_elapsed_days == 3


def test_pending_request_round_trips_through_continuation_state():
    delayed = replace(
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
            settlement_delay_days=2,
        ),
        post_payout_floor_balance=None,
    )
    first = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], delayed, horizon_end_day=2,
    )
    assert first.ending_state.pending_payout is not None

    continued = simulate_pa_lifecycle(
        [], delayed, horizon_end_day=4, start_state=first.ending_state,
        require_data_through_horizon=False,
    )
    assert continued.trader_cash_received == pytest.approx(1_000.0)
    assert continued.payout_count == 1
    assert continued.ending_state.pending_payout is None


def test_continuation_rejects_pending_payout_that_cannot_reconcile():
    rules = contract(
        qualifying_days=2,
        consistency_threshold=None,
        settlement_delay_days=2,
        debit_timing="settlement",
        ordinal_caps=(1_000.0,),
    )
    pending = PendingPayout(
        ordinal=1,
        request_day=2,
        settlement_day=4,
        gross=1_000.0,
        gross_trader_share=1_100.0,
        transfer_cost=10.0,
        trader_cash=1_090.0,
    )
    state = AccountStartState(
        balance=51_000.0,
        peak_balance=51_000.0,
        liquidation_floor=48_500.0,
        strategy_identity="fixed-v1",
        payout_ordinal=1,
        cumulative_payout_requests=1,
        pending_payout=pending,
    )
    with pytest.raises(ValueError, match="pending payout"):
        simulate_pa_lifecycle([], rules, horizon_end_day=4, start_state=state)

    bad_cash = replace(
        pending,
        gross_trader_share=900.0,
        transfer_cost=10.0,
        trader_cash=900.0,
    )
    with pytest.raises(ValueError, match="pending payout"):
        simulate_pa_lifecycle(
            [], rules, horizon_end_day=4,
            start_state=replace(state, pending_payout=bad_cash),
        )


def test_direct_batch_adapter_censors_unverified_follow_up():
    aggregate, results = run_pa_cash_lifecycle_batch(
        np.asarray([100.0]),
        np.asarray([1], dtype=np.int64),
        np.asarray([0.0]),
        np.asarray([0], dtype=np.int64),
        np.asarray([0.0]),
        np.asarray([0.0, 100.0]),
        np.asarray([0, 2], dtype=np.int64),
        contract(qualifying_days=99),
        follow_up_days=10,
    )

    assert results[0].data_censored is True
    assert aggregate["supported"] is False


def test_future_trade_row_does_not_fake_in_horizon_coverage():
    result = simulate_pa_lifecycle(
        [trade(1, 100.0), trade(20, 100.0)],
        contract(qualifying_days=99),
        horizon_end_day=10,
    )
    assert result.last_observed_day == 1
    assert result.data_censored is True


def test_terminal_payout_limit_is_success_not_failure():
    capped = replace(
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
            maximum_payouts=1,
        ),
        post_payout_floor_balance=None,
    )
    result = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], capped, horizon_end_day=2,
    )
    aggregate = aggregate_lifecycle_results([result])

    assert result.terminal_outcome == "success"
    assert aggregate["failure_probability"] == 0.0
    assert aggregate["successful_terminal_probability"] == 1.0


def test_contract_enum_typos_fail_loudly():
    invalid = replace(contract(), drawdown_mode="intradayy")  # type: ignore[arg-type]
    with pytest.raises(LifecycleContractError, match="drawdown mode"):
        invalid.validate()


def test_post_payout_floor_is_distinct_from_peak_lock_and_reserve():
    distinct = replace(
        contract(
            qualifying_days=2,
            consistency_threshold=None,
            ordinal_caps=(1_000.0,),
            cap_after_schedule=1_000.0,
            reserve_balance=50_000.0,
        ),
        lock_trigger_balance=60_000.0,
        locked_floor_balance=57_500.0,
        post_payout_floor_balance=50_100.0,
    )
    result = simulate_pa_lifecycle(
        [trade(1, 500), trade(2, 500)], distinct, horizon_end_day=2,
    )

    assert result.terminal_reason == "post_payout_floor_breach"
    assert result.final_balance == pytest.approx(50_000.0)
    assert result.final_liquidation_floor == pytest.approx(50_100.0)
    assert result.trader_cash_received == pytest.approx(1_000.0)


def test_fresh_evaluation_failure_charges_only_incurred_costs():
    result = simulate_fresh_attempt(
        EvaluationHandoff(
            purchase_day=1,
            decision_day=5,
            passed=False,
            evaluation_fee=35.0,
            activation_fee=140.0,
            activation_delay_days=2,
            rule_version="synthetic-eval-v1",
            evidence=("fixture",),
        ),
        [],
        contract(qualifying_days=99),
        horizon_end_day=10,
        additional_costs=(PropCost(6, "reset", 25.0),),
    )

    assert result.lifecycle is None
    assert result.incremental_prop_costs == pytest.approx(35.0)
    assert result.net_cash == pytest.approx(-35.0)
    assert all(event.kind != "cost_activation" for event in result.ledger)


def test_fresh_pass_charges_activation_once_and_rejects_pre_handoff_trades():
    handoff = EvaluationHandoff(
        purchase_day=1,
        decision_day=5,
        passed=True,
        evaluation_fee=35.0,
        activation_fee=140.0,
        activation_delay_days=2,
        rule_version="synthetic-eval-v1",
        evidence=("fixture",),
    )
    funded = replace(contract(qualifying_days=99), phase="funded")
    result = simulate_fresh_attempt(
        handoff,
        [trade(7, 100.0)],
        funded,
        horizon_end_day=7,
    )

    assert result.activation_day == 7
    assert result.incremental_prop_costs == pytest.approx(175.0)
    assert len([event for event in result.ledger if event.kind == "cost_activation"]) == 1
    assert result.net_cash == pytest.approx(-175.0)

    with pytest.raises(ValueError, match="precedes"):
        simulate_fresh_attempt(
            handoff, [trade(6, 100.0)], funded, horizon_end_day=7,
        )


@pytest.mark.parametrize("passed", [False, True])
def test_purchased_evaluation_preserves_sunk_fee_and_charges_future_activation(passed):
    handoff = EvaluationHandoff(
        purchase_day=1, decision_day=5, passed=passed,
        evaluation_fee=35.0, activation_fee=140.0,
        activation_delay_days=2, rule_version="synthetic-eval-v1",
        evidence=("fixture",), economic_context="purchased_untouched",
    )
    rows = [trade(7, 100.0)] if passed else []
    funded = replace(contract(qualifying_days=99), phase="funded")
    purchased = simulate_fresh_attempt(handoff, rows, funded, horizon_end_day=7)
    new_purchase = simulate_fresh_attempt(
        replace(handoff, economic_context="new_purchase"), rows, funded,
        horizon_end_day=7,
    )
    assert purchased.sunk_prop_costs == pytest.approx(35.0)
    assert purchased.to_dict()["economic_context"] == "purchased_untouched"
    assert new_purchase.to_dict()["economic_context"] == "new_purchase"
    assert purchased.incremental_prop_costs == pytest.approx(140.0 if passed else 0.0)
    assert purchased.net_cash == pytest.approx(new_purchase.net_cash + 35.0)
    assert purchased.trader_cash_received == 0.0
    assert [event.detail for event in purchased.ledger if event.kind == "cost_evaluation"] == ["sunk"]
    with pytest.raises(ValueError, match="economic context"):
        simulate_fresh_attempt(
            replace(handoff, economic_context="unknown"), rows, funded,
            horizon_end_day=7,
        )


def test_reference_and_compiled_hot_path_have_identical_randomized_ledgers():
    rng = np.random.default_rng(1898)
    reference_results = []
    optimized_results = []
    for case in range(30):
        rows = []
        for day in range(1, 9):
            terminal = float(rng.integers(-900, 1_200))
            favorable = float(max(terminal, rng.integers(0, 1_600)))
            adverse = float(min(terminal, -rng.integers(0, 1_200)))
            rows.append(trade(day, terminal, 0.0, favorable, adverse, terminal))
        rules = replace(
            contract(
                qualifying_days=2,
                consistency_threshold=0.6,
                ordinal_caps=(750.0, 1_000.0),
                cap_after_schedule=1_250.0,
                settlement_delay_days=case % 3,
            ),
            drawdown_mode="intraday" if case % 2 else "eod",
        )
        kwargs = {
            "horizon_end_day": 8,
            "prop_costs": (PropCost(1, "activation", 25.0),),
        }
        reference = simulate_pa_lifecycle(rows, rules, **kwargs)
        optimized = simulate_pa_lifecycle_optimized(rows, rules, **kwargs)

        assert optimized == reference
        if case % 6 == 0:
            reference_results.append(reference)
            optimized_results.append(optimized)

    assert aggregate_lifecycle_results(optimized_results) == (
        aggregate_lifecycle_results(reference_results)
    )
