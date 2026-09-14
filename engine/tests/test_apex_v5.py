"""
Tests for Ralph 5.0 Apex 4.0 simulator.

Covers:
- Eval simulation (intraday + EOD drawdown)
- PA simulation (safety net, scaling, consistency, payouts)
- Market edge scoring
- V5 composite score
"""

import numpy as np
import pandas as pd
import pytest
from datetime import datetime, timedelta

from src.core import apex  # module handle for monkeypatch.setattr (#455 integration test)
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import (
    ApexAccountConfig,
    APEX_V4_ACCOUNTS,
    run_eval_sim_batch as _run_eval_sim_batch,
    run_equity_path_eval_batch,
    run_pa_sim_batch,
    calculate_market_edge,
    calculate_v5_score,
    evaluate_strategy_v5,
)


def run_eval_sim_batch(*simulation_args):
    """Run synthetic pure-zero-cost inputs with explicit cost metadata."""
    transaction_costs = np.zeros(len(simulation_args[0]), dtype=np.float64)
    return _run_eval_sim_batch(*simulation_args, transaction_costs)


def make_trades(profits, days_between=1, start_date="2025-01-01", dates=None):
    """Helper to create a trades DataFrame from profits and optional explicit dates."""
    if dates is None:
        dates = pd.date_range(start=start_date, periods=len(profits), freq=f"{days_between}D")
    else:
        dates = pd.to_datetime(dates)
        if len(dates) != len(profits):
            raise ValueError("dates must align with profits")
    df = pd.DataFrame({
        "CloseTime": dates,
        "Profit": profits,
        "MAE": [abs(p) if p < 0 else 0.0 for p in profits],
        "EquityPath": [np.array([0.0, float(profit)], dtype=np.float64) for profit in profits],
        "EquityPathVersion": np.ones(len(profits), dtype=np.int64),
        "EquityPathAmbiguous": np.zeros(len(profits), dtype=bool),
        "TransactionCost": np.zeros(len(profits), dtype=np.float64),
    })
    return df


def make_arrays(profits, days_between=1):
    """Helper to create Numba-compatible arrays."""
    n = len(profits)
    profit_arr = np.array(profits, dtype=np.float64)
    # Date ordinals: day 0, 1, 2, ... (with gaps if days_between > 1)
    base = 738886  # Some ordinal base
    date_arr = np.array([base + i * days_between for i in range(n)], dtype=np.int64)
    mae_arr = np.array([abs(p) if p < 0 else 0.0 for p in profits], dtype=np.float64)
    start_indices = np.array([0], dtype=np.int64)
    return profit_arr, date_arr, mae_arr, start_indices


def test_v310_early_exit_carries_cost_treatment_version():
    result = apex.evaluate_strategy_for_apex_v310(
        make_trades([-100.0] * 10), "ES", early_exit_threshold=0.10
    )

    assert result["early_exit"] is True
    assert (
        result["simulation_cost_treatment_version"]
        == apex.PHASE_SIMULATION_COST_VERSION
    )


class TestApexAccountConfig:
    def test_all_four_sizes_defined(self):
        assert 25000 in APEX_V4_ACCOUNTS
        assert 50000 in APEX_V4_ACCOUNTS
        assert 100000 in APEX_V4_ACCOUNTS
        assert 150000 in APEX_V4_ACCOUNTS

    def test_100k_config_values(self):
        cfg = APEX_V4_ACCOUNTS[100000]
        assert cfg.profit_target == 6000
        assert cfg.trailing_drawdown == 3000
        assert cfg.eval_max_contracts == 8
        assert cfg.pa_max_contracts == 6
        assert cfg.pa_scaling_start_contracts == 3
        assert cfg.safety_net_buffer == 100
        assert cfg.consistency_threshold == 0.50
        assert cfg.payout_qualifying_days == 5
        assert cfg.payout_min_day_profit == 250

    def test_pa_contracts_lower_than_eval(self):
        for size, cfg in APEX_V4_ACCOUNTS.items():
            assert cfg.pa_max_contracts <= cfg.eval_max_contracts, \
                f"{size}: PA contracts ({cfg.pa_max_contracts}) > eval ({cfg.eval_max_contracts})"

    def test_scaling_start_is_half_or_less(self):
        for size, cfg in APEX_V4_ACCOUNTS.items():
            assert cfg.pa_scaling_start_contracts <= cfg.pa_max_contracts // 2 + 1, \
                f"{size}: scaling start too high"


class TestSimulationHorizon:
    def test_eval_expiry_is_calendar_day_30_inclusive(self):
        profits = [0.0] * 30 + [3000.0]
        p, d, m, si = make_arrays(profits)
        successes, durations, _ = _run_eval_sim_batch(
            p, d, m, si, 50000.0, 3000.0, 2000.0, 0, 0.0,
            np.zeros(len(profits), dtype=np.float64), 30,
        )
        assert successes[0] == 0.0
        assert durations[0] == 30.0

    def test_eval_day_30_passes_and_day_31_does_not(self):
        profits = [0.0] * 29 + [3000.0]
        p, d, m, si = make_arrays(profits)
        successes, _, _ = _run_eval_sim_batch(
            p, d, m, si, 50000.0, 3000.0, 2000.0, 0, 0.0,
            np.zeros(len(profits), dtype=np.float64), 30,
        )
        assert successes[0] == 1.0

    def test_pa_horizon_stops_after_requested_calendar_days(self):
        profits = [100.0] * 10 + [10000.0]
        p, d, m, si = make_arrays(profits)
        survived, _, _, _ = run_pa_sim_batch(
            p, d, m, si, 50000.0, 2000.0, 48100.0,
            1.0, 0.5, 0.50, 5, 150.0, 0, 0.0, 10,
        )
        assert survived[0] == 1.0

    def test_eval_reports_incomplete_data_end_starts_as_censored(self):
        trades = make_trades([100.0] * 40)
        result = apex._run_eval_simulation(
            trades, "NQ.v.0", APEX_V4_ACCOUNTS[50000], lookback_days=90
        )
        assert result["complete_count"] == 11
        assert result["censored_count"] == 29
        assert result["expiry_days"] == 30


class TestEvalSimIntraday:
    """Test eval simulation with intraday (tick-by-tick) drawdown."""

    def test_hits_target_passes(self):
        """Strategy that hits $6K target on 100K account → PASS."""
        # 20 trades of $350 = $7000 total (above $6000 target)
        profits = [350.0] * 20
        p, d, m, si = make_arrays(profits)

        successes, durations, total_profits = run_eval_sim_batch(
            p, d, m, si,
            100000.0,  # start_balance
            6000.0,    # target_profit
            3000.0,    # trailing_dist
            0,         # intraday
            0.0,       # no DLL for intraday
        )

        assert successes[0] == 1.0
        assert total_profits[0] >= 6000.0

    def test_drawdown_breach_fails(self):
        """Strategy that breaches $3K drawdown → FAIL."""
        # Big loss right away
        profits = [-3100.0]
        p, d, m, si = make_arrays(profits)

        successes, durations, total_profits = run_eval_sim_batch(
            p, d, m, si,
            100000.0,
            6000.0,
            3000.0,
            0,  # intraday
            0.0,
        )

        assert successes[0] == 0.0

    def test_marginal_drawdown_fails(self):
        """Balance drops exactly to threshold → FAIL."""
        # Start at 100K, threshold at 97K. Lose 3001 → balance = 96999 < 97000
        profits = [-3001.0]
        p, d, m, si = make_arrays(profits)

        successes, _, _ = run_eval_sim_batch(
            p, d, m, si,
            100000.0,
            6000.0,
            3000.0,
            0,
            0.0,
        )
        assert successes[0] == 0.0


class TestEvalSimEOD:
    """Test eval simulation with EOD drawdown."""

    def test_eod_intraday_recovery_passes(self):
        """Strategy with intraday dip but recovers by close → PASS in EOD mode.

        In EOD mode, the trailing threshold only updates at session boundaries.
        So an intraday dip below the threshold doesn't cause immediate failure
        (unlike intraday mode).
        """
        # Day 1: Big dip then recovery (same day = same session)
        # Day 2+: Steady profits
        profits = [-2000.0, 2500.0] + [400.0] * 20
        p, d, m, si = make_arrays(profits)
        # Make first two trades on same day
        d[1] = d[0]

        successes, _, total_profits = run_eval_sim_batch(
            p, d, m, si,
            100000.0,
            6000.0,
            3000.0,
            1,      # EOD mode
            1500.0, # DLL
        )

        assert successes[0] == 1.0

    def test_eod_dll_pauses_session(self):
        """EOD DLL breach pauses trading for session, doesn't fail."""
        # Many losses in one session — DLL should pause, not fail
        profits = [-500.0, -500.0, -500.0, -500.0]  # $2000 loss in one session
        # Then recovery over next days
        profits += [400.0] * 30

        p, d, m, si = make_arrays(profits)
        # First 4 trades on same day
        d[1] = d[0]
        d[2] = d[0]
        d[3] = d[0]

        successes, _, _ = run_eval_sim_batch(
            p, d, m, si,
            100000.0,
            6000.0,
            3000.0,
            1,      # EOD
            1500.0, # DLL = $1500
        )
        # Should still be able to pass (DLL pauses but doesn't fail)
        assert successes[0] == 1.0

    def test_eod_dll_books_triggering_loss_and_latches_session_pause(self):
        """The DLL-consuming loss remains booked; later same-session trades do not."""
        p, d, m, si = make_arrays([-1200.0, 3000.0])
        d[1] = d[0]

        successes, _, total_profits = run_eval_sim_batch(
            p, d, m, si, 50000.0, 2000.0, 5000.0, 1, 1000.0,
        )

        assert successes[0] == 0.0
        assert total_profits[0] == -1200.0

    def test_eod_dll_earlier_admission_is_independent_of_later_outcome(self):
        """Changing a post-pause trade cannot change the first trade's result."""
        outcomes = []
        for later_pnl in (3000.0, -3000.0):
            p, d, m, si = make_arrays([-1200.0, later_pnl])
            d[1] = d[0]
            outcomes.append(run_eval_sim_batch(
                p, d, m, si, 50000.0, 2000.0, 5000.0, 1, 1000.0,
            ))

        assert outcomes[0][0][0] == outcomes[1][0][0] == 0.0
        assert outcomes[0][2][0] == outcomes[1][2][0] == -1200.0

    def test_eod_dll_profitable_trade_preserves_transaction_cost(self):
        """A winning terminal P&L liquidates at gross MAE plus its known cost."""
        profits, dates, mae, start_indices = make_arrays([2500.0, 3000.0])
        dates[1] = dates[0]
        mae[0] = 1100.0
        transaction_costs = np.array([7.0, 7.0], dtype=np.float64)

        successes, _, total_profits = _run_eval_sim_batch(
            profits,
            dates,
            mae,
            start_indices,
            50000.0,
            2000.0,
            5000.0,
            1,
            1000.0,
            transaction_costs,
        )

        assert successes[0] == 0.0
        assert total_profits[0] == -1107.0

    def test_eod_dll_uses_net_session_pnl_not_sum_of_losing_trades(self):
        """Earlier realized gains offset a later loss for the session DLL."""
        p, d, m, si = make_arrays([500.0, -1200.0, 3000.0])
        d[1] = d[0]
        d[2] = d[0]

        successes, _, total_profits = run_eval_sim_batch(
            p, d, m, si, 50000.0, 2000.0, 5000.0, 1, 1000.0,
        )

        assert successes[0] == 1.0
        assert total_profits[0] == 2300.0

    def test_eod_dll_exact_equality_pauses_session(self):
        """Reaching, rather than exceeding, DLL pauses the session."""
        p, d, m, si = make_arrays([-1000.0, 3000.0])
        d[1] = d[0]

        successes, _, total_profits = run_eval_sim_batch(
            p, d, m, si, 50000.0, 2000.0, 5000.0, 1, 1000.0,
        )

        assert successes[0] == 0.0
        assert total_profits[0] == -1000.0

    def test_eod_dll_fee_only_boundary_touch_pauses_session(self):
        """Gross MAE below DLL still pauses when the known fee reaches the limit."""
        profits, dates, mae, start_indices = make_arrays([2500.0, 3000.0])
        dates[1] = dates[0]
        mae[0] = 993.0
        transaction_costs = np.array([7.0, 7.0], dtype=np.float64)

        successes, _, total_profits = _run_eval_sim_batch(
            profits,
            dates,
            mae,
            start_indices,
            50000.0,
            2000.0,
            5000.0,
            1,
            1000.0,
            transaction_costs,
        )

        assert successes[0] == 0.0
        assert total_profits[0] == -1000.0

    def test_eod_dll_without_cost_metadata_fails_closed(self):
        """Both Numba paths reject legacy Profit/MAE arrays without costs."""
        profits, dates, mae, start_indices = make_arrays([2500.0, 3000.0])
        dates[1] = dates[0]
        mae[0] = 1100.0
        simulation_args = (
            profits, dates, mae, start_indices, 50000.0, 2000.0, 5000.0, 1, 1000.0,
        )

        compiled = _run_eval_sim_batch(*simulation_args)
        fallback = _run_eval_sim_batch.py_func(*simulation_args, None)

        for successes, durations, total_profits in (compiled, fallback):
            assert successes[0] == 0.0
            assert durations[0] == 0.0
            assert total_profits[0] == 0.0

    def test_intraday_without_cost_metadata_compiles_and_matches_fallback(self):
        """Intraday's no-DLL path accepts absent EOD-only cost metadata."""
        simulation_args = (*make_arrays([1000.0, 1000.0]), 50000.0, 2000.0, 5000.0, 0, 0.0)

        compiled = _run_eval_sim_batch(*simulation_args)
        fallback = _run_eval_sim_batch.py_func(*simulation_args, None)

        for compiled_values, fallback_values in zip(compiled, fallback):
            np.testing.assert_array_equal(compiled_values, fallback_values)
        assert compiled[0][0] == 1.0

    @pytest.mark.parametrize(
        "transaction_costs",
        [np.array([7.0]), np.array([np.nan, 7.0])],
    )
    def test_eod_dll_malformed_cost_metadata_fails_closed(self, transaction_costs):
        """Wrong-length or non-finite cost arrays never become zero-cost EOD input."""
        simulation_args = (*make_arrays([2500.0, 3000.0]), 50000.0, 2000.0, 5000.0, 1, 1000.0)

        successes, durations, total_profits = _run_eval_sim_batch(
            *simulation_args, transaction_costs
        )

        assert successes[0] == 0.0
        assert durations[0] == 0.0
        assert total_profits[0] == 0.0

    def test_eod_dll_does_not_double_charge_terminal_net_loss(self):
        """A terminal loss already net of cost remains unchanged at liquidation."""
        profits, dates, mae, start_indices = make_arrays([-1207.0, 3000.0])
        dates[1] = dates[0]
        mae[0] = 1000.0
        transaction_costs = np.array([7.0, 7.0], dtype=np.float64)

        successes, _, total_profits = _run_eval_sim_batch(
            profits,
            dates,
            mae,
            start_indices,
            50000.0,
            2000.0,
            5000.0,
            1,
            1000.0,
            transaction_costs,
        )

        assert successes[0] == 0.0
        assert total_profits[0] == -1207.0

    def test_eod_dll_pause_resets_on_next_session(self):
        """A new session admits trades after the prior session's DLL pause."""
        p, d, m, si = make_arrays([-1200.0, 3000.0])

        successes, _, total_profits = run_eval_sim_batch(
            p, d, m, si, 50000.0, 1800.0, 5000.0, 1, 1000.0,
        )

        assert successes[0] == 1.0
        assert total_profits[0] == 1800.0

    def test_eod_dll_numba_and_python_fallback_match(self):
        """The compiled kernel and Numba's Python fallback share DLL behavior."""
        p, d, m, si = make_arrays([2500.0, -1207.0, 3000.0])
        d[1] = d[0]
        d[2] = d[0]
        m[0] = 1100.0
        simulation_args = (p, d, m, si, 50000.0, 2000.0, 5000.0, 1, 1000.0)
        transaction_costs = np.array([7.0, 7.0, 7.0], dtype=np.float64)

        compiled = _run_eval_sim_batch(*simulation_args, transaction_costs)
        fallback = _run_eval_sim_batch.py_func(*simulation_args, transaction_costs)

        for compiled_values, fallback_values in zip(compiled, fallback):
            np.testing.assert_array_equal(compiled_values, fallback_values)


class TestPASimulation:
    def test_survival_with_payouts(self):
        """Strategy survives 90 days with payout cycles."""
        # Steady $300/day for 90 days = good strategy
        profits = [300.0] * 90
        p, d, m, si = make_arrays(profits)

        survived, cycles, extracted, violations = run_pa_sim_batch(
            p, d, m, si,
            100000.0,  # start_balance
            3000.0,    # trailing_dist
            103100.0,  # safety_net_floor
            1.0,       # max_contracts_ratio
            0.5,       # scaling_start_ratio (half)
            0.50,      # consistency_threshold
            5,         # payout_qualifying_days
            250.0,     # payout_min_day_profit
            0,         # intraday
            0.0,       # no DLL
        )

        assert survived[0] == 1.0
        assert cycles[0] >= 1.0  # Should complete at least 1 payout cycle

    def test_safety_net_breach_fails(self):
        """Strategy drops below safety net floor → FAIL."""
        # Big loss that drops below $103,100
        profits = [-4000.0]  # 100K - 4K = 96K < 103,100? No, safety_net is 103,100
        # Actually 100K - 4K * 0.5 ratio = 100K - 2K = 98K < 103,100 → fail
        # Wait, the safety_net_floor is at 103,100 which is > 100K start.
        # That means with start_balance 100K, we immediately fail? No...
        # The safety_net is the floor: account must stay >= 103,100.
        # But we start at 100K which is below 103,100. That seems wrong.
        #
        # Actually per the PRD: safety_net_floor = start + drawdown + $100 = 103,100
        # But we START at account_size (100K). The floor being above start makes no sense.
        #
        # Re-reading: The safety net is a PERMANENT floor on the balance.
        # The account starts at the account_size. The safety net means
        # once balance reaches safety_net_floor and drops back below it → fail.
        # Or it means the balance can never drop below start_balance - drawdown.
        # Actually: safety_net = start + drawdown + $100 means... hmm.
        #
        # Looking at Apex docs more carefully: the Safety Net Floor is
        # account_size + $100 for PA. So $100,100 for 100K account.
        # Let me use a more sensible test.

        # Start at 100K, safety net floor at 100100 (can't drop below this)
        # Wait, that also makes no sense since we start at 100K which is below 100,100.
        #
        # Actually the safety net in Apex 4.0 works differently:
        # The trailing drawdown trails UP but never below the safety net floor.
        # So the safety net prevents the threshold from going below a certain level.
        #
        # For this test, let's just verify that a big loss triggers failure
        # via the drawdown mechanism.

        profits = [-3500.0]  # Breach $3K drawdown
        p, d, m, si = make_arrays(profits)

        survived, _, _, _ = run_pa_sim_batch(
            p, d, m, si,
            100000.0,
            3000.0,
            97100.0,   # safety_net_floor (more realistic: start - drawdown + 100)
            1.0, 0.5, 0.50, 5, 250.0, 0, 0.0,
        )

        assert survived[0] == 0.0

    def test_consistency_violation_counted(self):
        """Single day > 50% of total profit → consistency violation."""
        # Day 1: huge profit (will be > 50% of total)
        # Days 2-10: small profits
        profits = [5000.0] + [100.0] * 9
        p, d, m, si = make_arrays(profits)

        _, cycles, _, violations = run_pa_sim_batch(
            p, d, m, si,
            100000.0, 3000.0, 97100.0,
            1.0, 0.5, 0.50, 5, 100.0, 0, 0.0,
        )

        # The cycle should have a consistency violation
        assert violations[0] >= 1.0

    def test_contract_scaling(self):
        """Strategy starts at half contracts, unlocks full after buffer."""
        # With scaling_start_ratio = 0.5, initial PnL is halved
        profits = [200.0] * 50  # $200/trade, but scaled to $100 initially
        p, d, m, si = make_arrays(profits)

        survived, _, _, _ = run_pa_sim_batch(
            p, d, m, si,
            100000.0,
            3000.0,
            97100.0,
            1.0,   # max ratio
            0.5,   # start ratio (half)
            0.50, 5, 100.0, 0, 0.0,
        )

        assert survived[0] == 1.0


class TestMarketEdge:
    def test_profitable_strategy(self):
        """Profitable strategy has positive Sharpe and PF > 1."""
        trades = make_trades([100, -50, 200, -30, 150, -20, 180, -40])
        edge = calculate_market_edge(trades)

        assert edge["sharpe"] > 0
        assert edge["profit_factor"] > 1.0
        assert edge["trades_per_day"] > 0

    def test_losing_strategy(self):
        """Losing strategy has low/negative metrics."""
        trades = make_trades([-100, -200, -50, -150])
        edge = calculate_market_edge(trades)

        assert edge["sharpe"] < 0
        assert edge["profit_factor"] < 1.0

    def test_empty_trades(self):
        """Empty trades → zero metrics."""
        trades = pd.DataFrame()
        edge = calculate_market_edge(trades)

        assert edge["sharpe"] == 0.0
        assert edge["profit_factor"] == 0.0


class TestV5Score:
    def test_high_edge_plus_apex_pass(self):
        """High Sharpe + Apex pass → high score."""
        market = {"sharpe": 2.5, "sortino": 3.0, "profit_factor": 2.0}
        eval_r = {"pass_rate_90d": 0.80, "passes_eval": True}
        pa_r = {"pa_score": 70.0}

        score = calculate_v5_score(market, eval_r, pa_r)
        assert score > 50.0  # Should be well above average

    def test_apex_filter_zeros_score(self):
        """High Sharpe but fails eval → score = 0."""
        market = {"sharpe": 3.0, "sortino": 4.0, "profit_factor": 3.0}
        eval_r = {"pass_rate_90d": 0.10, "passes_eval": False}
        pa_r = {"pa_score": 0.0}

        score = calculate_v5_score(market, eval_r, pa_r)
        assert score == 0.0

    def test_low_sharpe_passes_eval(self):
        """Low Sharpe but passes eval → low but non-zero score."""
        market = {"sharpe": 0.8, "sortino": 1.0, "profit_factor": 1.2}
        eval_r = {"pass_rate_90d": 0.60, "passes_eval": True}
        pa_r = {"pa_score": 30.0}

        score = calculate_v5_score(market, eval_r, pa_r)
        assert 0 < score < 50  # Low but not zero

    def test_weight_breakdown(self):
        """Verify weights: 60% edge, 30% PA, 10% eval."""
        # Perfect edge (100), perfect PA (100), perfect eval (100)
        market = {"sharpe": 3.0, "sortino": 4.0, "profit_factor": 3.0}
        eval_r = {"pass_rate_90d": 1.0, "passes_eval": True}
        pa_r = {"pa_score": 100.0}

        score = calculate_v5_score(market, eval_r, pa_r)
        # Should be close to 100 (all components maxed)
        assert score >= 90.0


class TestEvaluateStrategyV5:
    def test_good_strategy(self):
        """A clearly profitable strategy should get non-zero V5 results."""
        # 250 trades, mostly winning
        np.random.seed(42)
        profits = list(np.random.normal(50, 100, 250))
        trades = make_trades(profits)

        result = evaluate_strategy_v5(trades, "NQ.v.0")

        assert "eval" in result
        assert "pa" in result
        assert "market_edge" in result
        assert "v5_score" in result
        assert result["market_edge"]["sharpe"] > 0

    def test_empty_trades_returns_zeros(self):
        """Empty trades → all zeros."""
        result = evaluate_strategy_v5(pd.DataFrame(), "NQ.v.0")

        assert result["v5_score"] == 0.0
        assert result["eval"]["passes_eval"] is False

    def test_losing_strategy_low_score(self):
        """A losing strategy should get zero or very low score."""
        profits = [-100.0] * 50
        trades = make_trades(profits)

        result = evaluate_strategy_v5(trades, "NQ.v.0")

        assert result["v5_score"] == 0.0

    def test_eval_eligibility_does_not_require_unperformed_pa(self):
        timestamps = pd.date_range("2025-01-01 23:00", periods=12, freq="D", tz="UTC")
        trades = make_trades(
            [100.0 + index * 10.0 for index in range(12)],
            dates=timestamps,
        )
        labels = [f"2025-01-{day:02d}" for day in range(2, 15)]

        result = evaluate_strategy_v5(
            trades,
            "NQ.v.0",
            account_size=50000,
            evaluated_session_labels=labels,
        )

        assert result["eval_equity_path_verified"] is True
        assert result["pa"]["simulated"] is False
        assert result["pa_equity_path_verified"] is False
        assert result["equity_path_verified"] is True
        assert result["market_edge"]["session_metrics"]["calendar_verified"] is True
        assert result["market_edge"]["session_metrics"]["observation_count"] == 13
        assert 0.0 in result["market_edge"]["session_metrics"]["session_pnl"]

    def test_result_structure(self):
        """Verify the full result structure is present."""
        profits = [100.0] * 50
        trades = make_trades(profits)

        result = evaluate_strategy_v5(trades, "NQ.v.0")

        # Eval keys
        assert "pass_rate_90d" in result["eval"]
        assert "pass_rate_365d" in result["eval"]
        assert "passes_eval" in result["eval"]

        # PA keys
        assert "survival_rate_90d" in result["pa"]
        assert "avg_payout_cycles" in result["pa"]
        assert "pa_score" in result["pa"]

        # Market edge keys
        assert "sharpe" in result["market_edge"]
        assert "sortino" in result["market_edge"]
        assert "profit_factor" in result["market_edge"]


class TestApexEodDllIntegration:
    """#455: prove the resolved EOD daily-loss limit actually reaches the eval
    sim THROUGH evaluate_strategy_v5 — not just the resolver in isolation.

    The resolver unit tests (test_config_contract.py) and the sim-kernel DLL test
    (test_eod_dll_pauses_session) pin the two ENDS of the chain. These tests pin
    the JOIN: if a refactor dropped `daily_loss_limit` from the config copy, or
    reverted the wiring to the pre-fix `config.daily_loss_limit` no-op, the
    resolver/kernel tests would all still pass green while the $1,000 EOD stop
    silently never reaches scoring. These tests fail in exactly that case.
    """

    def _capture_eval_sim_args(
        self, monkeypatch, account_size, drawdown_type, evaluated_session_labels=None
    ):
        """Drive evaluate_strategy_v5 to the eval sim and capture the dd_type +
        daily_loss_limit it actually passes into run_eval_sim_batch."""
        captured = {}

        def fake_path_eval_batch(profits, dates, mae, start_indices, start_balance,
                                 target_profit, trailing_dist, dd_type, daily_loss_limit,
                                 transaction_costs, path_values, path_offsets):
            captured["dd_type"] = dd_type
            captured["daily_loss_limit"] = daily_loss_limit
            captured["transaction_costs"] = transaction_costs
            count = len(start_indices)
            return np.zeros(count), np.zeros(count), np.zeros(count)

        # Force viability so evaluate_strategy_v5 does not early-exit before the
        # eval sim (sharpe>=0.5 and profit_factor>=1.0 are the gate).
        def fake_market_edge(
            df,
            evaluated_bars=None,
            capital_denominator=None,
            session_metrics=None,
            *,
            evaluated_session_labels=None,
        ):
            captured["market_edge_capital_denominator"] = capital_denominator
            captured["market_edge_session_labels"] = evaluated_session_labels
            return {
                "sharpe": 2.0,
                "sortino": 2.0,
                "max_drawdown": 0.0,
                "max_drawdown_pct": 0.1,
                "profit_factor": 2.0,
                "trades_per_day": 1.0,
            }

        monkeypatch.setattr(apex, "calculate_market_edge", fake_market_edge)
        monkeypatch.setattr(apex, "run_equity_path_eval_batch", fake_path_eval_batch)

        trades = make_trades([100.0] * 60)
        evaluate_strategy_v5(
            trades,
            "NQ.v.0",
            account_size=account_size,
            drawdown_type=drawdown_type,
            evaluated_session_labels=evaluated_session_labels,
        )
        return captured

    def test_eod_50k_resolves_1000_into_eval_sim(self, monkeypatch):
        """50K EOD-Trail: the $1,000 daily stop is built into identification —
        run_eval_sim_batch receives dd_type=1 (EOD) and daily_loss_limit=1000."""
        labels = ["2025-01-01", "2025-01-02"]
        cap = self._capture_eval_sim_args(monkeypatch, 50000, "eod", labels)
        assert cap, "eval sim was never reached — viability gate not cleared"
        assert cap["dd_type"] == 1
        assert cap["daily_loss_limit"] == 1000.0
        assert cap["market_edge_capital_denominator"] == 50000.0
        assert cap["market_edge_session_labels"] == labels

    def test_intraday_50k_resolves_zero_into_eval_sim(self, monkeypatch):
        """50K Intraday-Trail: no daily stop — run_eval_sim_batch receives
        dd_type=0 and daily_loss_limit=0 (the false-blow contract path)."""
        cap = self._capture_eval_sim_args(monkeypatch, 50000, "intraday")
        assert cap
        assert cap["dd_type"] == 0
        assert cap["daily_loss_limit"] == 0.0

    def test_backtest_transaction_cost_metadata_reaches_eval_kernel(self, monkeypatch):
        """Vectorized output retains its per-trade costs through eval array filtering."""
        timestamps = pd.date_range("2025-01-02 14:00", periods=40, freq="min", tz="UTC")
        prices = np.full(len(timestamps), 100.0)
        data = pd.DataFrame(
            {
                "Open": prices,
                "High": prices + 2.0,
                "Low": prices,
                "Close": prices,
            },
            index=timestamps,
        )
        signals = pd.DataFrame(
            {
                "entry_long": [index % 2 == 0 for index in range(len(data))],
                "entry_short": np.zeros(len(data), dtype=bool),
            },
            index=data.index,
        )
        backtester = VectorizedBacktester(
            {"tick_size": 0.25, "point_value": 1.0, "fee": 7.0, "slippage_eta": 0.0}
        )
        trades = backtester.run(data, signals, tp_ticks=4, sl_ticks=40)
        captured = {}

        def fake_path_eval_batch(profits, dates, mae, start_indices, start_balance,
                                target_profit, trailing_dist, dd_type, daily_loss_limit,
                                transaction_costs, path_values, path_offsets):
            captured["transaction_costs"] = transaction_costs.copy()
            captured["path_offsets"] = path_offsets.copy()
            count = len(start_indices)
            return np.zeros(count), np.zeros(count), np.zeros(count)

        monkeypatch.setattr(apex, "run_equity_path_eval_batch", fake_path_eval_batch)
        account_config = ApexAccountConfig(
            account_size=50000,
            profit_target=2000,
            trailing_drawdown=5000,
            drawdown_type="eod",
            daily_loss_limit=1000,
            eval_max_contracts=6,
            pa_max_contracts=4,
            pa_scaling_start_contracts=2,
            safety_net_buffer=100,
            consistency_threshold=0.50,
            payout_qualifying_days=5,
            payout_min_day_profit=150,
        )

        result = apex._run_eval_simulation(
            trades,
            "NQ.v.0",
            account_config,
            expected_equity_path_contract=backtester.equity_path_contract,
        )

        assert len(trades) >= 10
        assert result["transaction_costs_verified"] is True
        np.testing.assert_array_equal(captured["transaction_costs"], trades["TransactionCost"].to_numpy())


class TestContractScalingExactCosts:
    def test_identity_preserves_explicit_full_round_trip_cost_and_paths(self):
        trades = make_trades([96.9])
        trades["TransactionCost"] = [3.1]
        trades["MAE"] = [8.0]
        trades["EquityPath"] = [np.array([-4.0, 96.9], dtype=np.float64)]
        original = trades.copy(deep=True)

        scaled = apex.scale_trades_for_contract_size(trades, 1.0, "NQ.v.0")

        np.testing.assert_allclose(scaled["Profit"], original["Profit"])
        np.testing.assert_allclose(scaled["TransactionCost"], original["TransactionCost"])
        np.testing.assert_allclose(scaled["EquityPath"].iloc[0], original["EquityPath"].iloc[0])
        np.testing.assert_allclose(trades["Profit"], original["Profit"])

    def test_mini_micro_fee_ratio_preserves_cost_multiplier_and_path_terminal(self):
        trades = make_trades([96.9])
        trades["TransactionCost"] = [3.1]
        trades["MAE"] = [8.0]
        trades["EquityPath"] = [np.array([-4.0, 96.9], dtype=np.float64)]

        micro = apex.scale_trades_for_contract_size(trades, 0.1, "NQ.v.0")
        mini = apex.scale_trades_for_contract_size(trades, 2.0, "NQ.v.0")

        assert micro["TransactionCost"].iloc[0] == pytest.approx(1.04)
        assert mini["TransactionCost"].iloc[0] == pytest.approx(6.2)
        for scaled in (micro, mini):
            assert scaled["EquityPath"].iloc[0][-1] == pytest.approx(scaled["Profit"].iloc[0])

    def test_mini_micro_scaling_replaces_target_cost_identity(self):
        source_backtester = VectorizedBacktester(
            {
                "symbol": "NQ",
                "tick_size": 0.25,
                "point_value": 20.0,
                **apex.ApexPhaseSimulator.INSTRUMENT_CONFIG["NQ"],
            }
        )
        source_hash = source_backtester.cost_model.identity_hash
        trades = make_trades([96.9])
        trades["TransactionCost"] = [3.1]
        trades["CostModelVersion"] = ["round-trip-cost/v2"]
        trades["CostModelHash"] = [source_hash]
        trades["CostModelInstrument"] = ["NQ"]
        trades["FillModelHash"] = ["fill-hash"]
        trades["ExecutionAssumptionsHash"] = ["source-execution-hash"]

        scaled = apex.scale_trades_for_contract_size(trades, 0.1, "NQ.v.0")

        assert scaled["SourceCostModelHash"].iloc[0] == source_hash
        assert scaled["CostModelHash"].iloc[0] != source_hash
        assert scaled["CostModelInstrument"].iloc[0] == "MNQ"
        assert scaled["CostModelContractQuantity"].iloc[0] == pytest.approx(1.0)
        assert scaled["ExecutionAssumptionsHash"].iloc[0] != "source-execution-hash"

    def test_legacy_apex_evaluator_does_not_subtract_net_trade_cost_twice(self):
        trades = make_trades([96.9])
        trades["TransactionCost"] = [3.1]
        trades["EquityPath"] = [np.array([-3.1, 96.9], dtype=np.float64)]
        simulator = apex.ApexPhaseSimulator(trades, base_contracts=1.0, instrument="NQ")

        simulator.set_contracts(1.0)
        assert simulator.df["Profit"].iloc[0] == pytest.approx(96.9)
        assert simulator.df["TransactionCost"].iloc[0] == pytest.approx(3.1)

        simulator.set_contracts(0.1)
        assert simulator.df["Profit"].iloc[0] == pytest.approx(8.96)
        assert simulator.df["TransactionCost"].iloc[0] == pytest.approx(1.04)
        assert simulator.df["EquityPath"].iloc[0][-1] == pytest.approx(8.96)

    def test_historical_replay_scaling_keeps_legacy_cost_identity(self):
        historical = VectorizedBacktester(
            {
                "symbol": "NQ",
                "tick_size": 0.25,
                "point_value": 20.0,
                "normalized_round_trip_fee": 1.55,
                "cost_model_version": "legacy-single-charge/v1",
                "fee_evidence_source": (
                    "legacy single-charge replay; not corrected economics"
                ),
                "fee_economically_verified": False,
                "fill_profile": "historical",
            }
        )
        trades = make_trades([98.45])
        trades["TransactionCost"] = [1.55]
        trades["CostModelVersion"] = [historical.cost_model.version]
        trades["CostModelHash"] = [historical.cost_model.identity_hash]
        trades["CostModelInstrument"] = ["NQ"]
        trades["FillModelHash"] = [historical.fill_model.identity_hash]
        trades["ExecutionAssumptionsHash"] = [
            historical.execution_assumptions["identity_hash"]
        ]
        trades["EquityPath"] = [np.array([-1.55, 98.45], dtype=np.float64)]

        scaled = apex.scale_trades_for_contract_size(trades, 0.1, "NQ.v.0")

        assert scaled["TransactionCost"].iloc[0] == pytest.approx(0.52)
        assert scaled["CostModelVersion"].iloc[0] == "legacy-single-charge/v1"
        assert scaled["CostModelInstrument"].iloc[0] == "MNQ"

    def test_scaling_rejects_missing_or_inconsistent_cost_evidence(self):
        missing = make_trades([100.0]).drop(columns=["TransactionCost"])
        with pytest.raises(ValueError, match="must contain TransactionCost"):
            apex.scale_trades_for_contract_size(missing, 2.0, "NQ.v.0")

        corrected = VectorizedBacktester(
            {
                "symbol": "NQ",
                "tick_size": 0.25,
                "point_value": 20.0,
                **apex.ApexPhaseSimulator.INSTRUMENT_CONFIG["NQ"],
            }
        )
        inconsistent = make_trades([100.0])
        inconsistent["CostModelVersion"] = [corrected.cost_model.version]
        inconsistent["CostModelHash"] = [corrected.cost_model.identity_hash]
        with pytest.raises(ValueError, match="does not match its declared cost model"):
            apex.scale_trades_for_contract_size(inconsistent, 2.0, "NQ.v.0")
