"""
Ralph Trades V3 - Apex Phase Simulator

Evaluates strategies against Apex Trader Funding evaluation criteria.
Updated for V3.2:
- Phase 1: Sprint (1 day allowed, hit target fast)
- Phase 2: PA Builder (8 days min, consistency)
- Phase 3: Income (Survival mode, consistency)

Updated for V3.5:
- Uses tradeable days instead of days with trades for accurate time estimates
- Phase scoring penalizes low-frequency strategies appropriately

Updated for V3.9:
- Batched contract size evaluation (pre-scale all profits upfront)
- Vectorized Numba simulation across starting dates
- ~2x faster Apex evaluation
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from numba import njit
from typing import Optional, Dict, Any, List
from dataclasses import dataclass
import structlog

from src.utils.trading_calendar import (
    count_trading_days,
    get_trading_days,
    estimate_calendar_days_for_trading_days,
)

log = structlog.get_logger()


# ==============================================================================
# V3.4 Continuous Scoring System
# ==============================================================================


@dataclass
class PhaseWeights:
    """User-configurable optimization priorities."""

    phase1: float = 0.33  # Sprint (fast eval wins)
    phase2: float = 0.33  # PA Builder (balanced)
    phase3: float = 0.34  # Income (sustainable wins)

    def normalize(self):
        """Ensure weights sum to 1.0."""
        total = self.phase1 + self.phase2 + self.phase3
        if total > 0:
            self.phase1 /= total
            self.phase2 /= total
            self.phase3 /= total


def calculate_phase1_score(
    apex_result: dict, trades_per_tradeable_day: float = 1.0
) -> float:
    """
    Calculate Phase 1 (Sprint) score (0-100).

    Optimizes for: Fast achievement of $3,000 target.

    V3.5 UPDATE: Uses tradeable days instead of days with trades.
    A strategy that only trades once per week will take ~5x longer
    in actual calendar time than its "avg_days" suggests.

    Components:
    - Base score (0-80): 90-day pass rate
    - Speed bonus (0-20): Fewer tradeable days = higher score

    Args:
        apex_result: Dict containing phase1 metrics from Apex evaluation.
                    Must have phase1.pr90 and phase1.avg_days
        trades_per_tradeable_day: Trade frequency (1.0 = trades daily)

    Returns:
        Score from 0-100
    """
    phase1 = apex_result.get("phase1", {})
    pr90 = phase1.get("pr90", 0.0)
    avg_days_with_trades = phase1.get("avg_days", 30.0)

    # V3.5: Calculate expected tradeable days based on frequency
    if "avg_tradeable_days" in phase1:
        expected_tradeable_days = phase1["avg_tradeable_days"]
    else:
        freq = (
            min(trades_per_tradeable_day, 1.0) if trades_per_tradeable_day > 0 else 0.01
        )
        expected_tradeable_days = avg_days_with_trades / freq

    # Core score from pass rate (0-80)
    base_score = pr90 * 80.0

    # Speed bonus: fewer tradeable days = higher score (max +20)
    speed_bonus = max(-10.0, min(20.0, 30.0 - expected_tradeable_days))

    return max(0.0, base_score + speed_bonus)


def calculate_phase2_score(
    apex_result: dict, trades_per_tradeable_day: float = 1.0
) -> float:
    """
    Calculate Phase 2 (PA Builder) score (0-100).

    Optimizes for: Consistent profit accumulation with 30% rule compliance.

    V3.5 UPDATE: Uses tradeable days instead of days with trades.

    Components:
    - Base score (0-70): 90-day pass rate
    - Consistency bonus (0-20): Margin above 30% rule
    - Efficiency bonus (0-10): Faster completion in tradeable days

    Args:
        apex_result: Dict containing phase2 metrics from Apex evaluation.
        trades_per_tradeable_day: Trade frequency (1.0 = trades daily)

    Returns:
        Score from 0-100
    """
    phase2 = apex_result.get("phase2", {})
    pr90 = phase2.get("pr90", 0.0)
    avg_days_with_trades = phase2.get("avg_days", 30.0)
    consistency_margin = phase2.get("consistency_margin", 0.0)

    # V3.5: Calculate expected tradeable days
    if "avg_tradeable_days" in phase2:
        expected_tradeable_days = phase2["avg_tradeable_days"]
    else:
        freq = (
            min(trades_per_tradeable_day, 1.0) if trades_per_tradeable_day > 0 else 0.01
        )
        expected_tradeable_days = avg_days_with_trades / freq

    # Base score from pass rate (0-70)
    base_score = pr90 * 70.0

    # Consistency bonus: how much buffer above 30% rule (0-20)
    consistency_bonus = min(20.0, consistency_margin * 100.0)

    # Efficiency bonus: faster completion in tradeable days (0-10)
    efficiency_bonus = max(-5.0, min(10.0, (30.0 - expected_tradeable_days) / 3.0))

    return max(0.0, base_score + consistency_bonus + efficiency_bonus)


def calculate_phase3_score(
    apex_result: dict, trades_per_tradeable_day: float = 1.0
) -> float:
    """
    Calculate Phase 3 (Income) score (0-100).

    Optimizes for: Sustainable $800 mini-cycle completion over 365 days.

    V3.5 UPDATE: Low frequency strategies are penalized for cycle completion.

    Components:
    - Base score (0-60): 365-day pass rate
    - Cycle bonus (0-30): More completed mini-cycles
    - Consistency bonus (0-10): Margin above 30% rule

    Args:
        apex_result: Dict containing phase3 metrics from Apex evaluation.
        trades_per_tradeable_day: Trade frequency (for potential penalty)

    Returns:
        Score from 0-100
    """
    phase3 = apex_result.get("phase3", {})
    pr365 = phase3.get("pr365", 0.0)
    mini_cycles = phase3.get("mini_cycles_completed", 0)
    consistency_margin = phase3.get("consistency_margin", 0.0)

    # Base score from 365-day pass rate (0-60)
    base_score = pr365 * 60.0

    # Cycle bonus: more mini-cycles = more income extracted (0-30)
    cycle_bonus = min(30.0, mini_cycles * 3.0)

    # Consistency bonus (0-10)
    consistency_bonus = min(10.0, consistency_margin * 50.0)

    # V3.5: Frequency penalty for very low frequency strategies
    if trades_per_tradeable_day < 0.2:
        cycle_bonus *= 0.5

    return max(0.0, base_score + cycle_bonus + consistency_bonus)


def calculate_all_phase_scores(
    apex_result: dict, trades_per_tradeable_day: float = 1.0
) -> dict:
    """
    Calculate scores for all three phases.

    V3.5 UPDATE: Now accepts trades_per_tradeable_day for frequency-aware scoring.

    Args:
        apex_result: Full Apex evaluation result with phase1, phase2, phase3.
        trades_per_tradeable_day: Trade frequency (1.0 = trades daily)

    Returns:
        Dict with phase1, phase2, phase3 scores (0-100 each) and total (0-300)
    """
    p1 = calculate_phase1_score(apex_result, trades_per_tradeable_day)
    p2 = calculate_phase2_score(apex_result, trades_per_tradeable_day)
    p3 = calculate_phase3_score(apex_result, trades_per_tradeable_day)

    return {
        "phase1": p1,
        "phase2": p2,
        "phase3": p3,
        "total": p1 + p2 + p3,
    }


def calculate_consistency_penalty(trades_df: pd.DataFrame) -> float:
    """
    V3.11: Calculate consistency penalty for Phase 1 strategies.

    Estimates whether a strategy that passed Phase 1 can structurally pass Phase 2.
    Strategies where any single day contributes >30% of profits will fail
    Phase 2's consistency rule.

    Args:
        trades_df: DataFrame with CloseTime and Profit columns

    Returns:
        Penalty multiplier (0.3 to 1.0):
        - 1.0: No penalty (consistent profit distribution)
        - 0.3: Heavy penalty (single day dominates profits)
    """
    if trades_df is None or trades_df.empty:
        return 1.0

    if "CloseTime" not in trades_df.columns or "Profit" not in trades_df.columns:
        return 1.0

    # Group by date and sum profits
    try:
        trades_df = trades_df.copy()
        trades_df["TradeDate"] = pd.to_datetime(trades_df["CloseTime"]).dt.date
        daily_pnl = trades_df.groupby("TradeDate")["Profit"].sum()

        total_profit = daily_pnl.sum()
        if total_profit <= 0:
            return 1.0  # No penalty for unprofitable strategies (they fail anyway)

        # Find the maximum single-day contribution
        max_day_pnl = daily_pnl.max()
        max_day_pct = max_day_pnl / total_profit

        # If max day > 30%, this strategy structurally fails Phase 2 consistency
        if max_day_pct > 0.30:
            # Penalty proportional to how bad the violation is
            # 31% = mild penalty (0.95), 50% = moderate (0.6), 100% = severe (0.3)
            penalty = max(0.3, 1.0 - (max_day_pct - 0.30) * 1.5)
            return penalty
        else:
            return 1.0  # No penalty

    except Exception:
        return 1.0  # Default to no penalty on error


def calculate_optimization_target(
    phase_scores: dict,
    weights: PhaseWeights,
    dsr_confidence: float = 1.0,
    phase_gate_threshold: float = 0.30,
) -> float:
    """
    Calculate the single optimization target for Bayesian optimizer.

    V3.11: Added multiplicative phase gating to prevent Phase 1 gaming.
    Strategies that ace Phase 1 but fail Phase 2/3 get penalized.

    Args:
        phase_scores: Dict with phase1, phase2, phase3 scores (0-100)
        weights: PhaseWeights instance for user priorities
        dsr_confidence: DSR confidence multiplier (0.3-1.0)
        phase_gate_threshold: Minimum Phase 2/3 pass rate for full score (default 30%)

    Returns:
        Weighted, DSR-adjusted, phase-gated score (typically 0-100)
    """
    weights.normalize()

    p1 = phase_scores.get("phase1", 0)
    p2 = phase_scores.get("phase2", 0)
    p3 = phase_scores.get("phase3", 0)

    raw_combined = p1 * weights.phase1 + p2 * weights.phase2 + p3 * weights.phase3

    # V3.11: Multiplicative Phase Gating
    # A strategy cannot get a high score from Phase 1 alone
    # It must demonstrate at least some viability in Phase 2 AND Phase 3
    #
    # Gate formula: If P2 or P3 < threshold, score is proportionally reduced
    # This prevents strategies that ace P1 (100) but fail P2/P3 (20) from winning

    gate_threshold = phase_gate_threshold * 100  # Convert to 0-100 scale

    # Calculate gate multipliers (0.0 to 1.0)
    # Below threshold: linearly ramp from 0 to 1
    # Above threshold: full credit (1.0)
    if p2 >= gate_threshold:
        p2_gate = 1.0
    elif p2 <= 0:
        p2_gate = 0.0
    else:
        p2_gate = p2 / gate_threshold

    if p3 >= gate_threshold:
        p3_gate = 1.0
    elif p3 <= 0:
        p3_gate = 0.0
    else:
        p3_gate = p3 / gate_threshold

    # Combined gate: both P2 and P3 must show viability
    # Using geometric mean to penalize strategies weak in either phase
    phase_gate = (p2_gate * p3_gate) ** 0.5

    # Apply DSR confidence and phase gate
    return raw_combined * dsr_confidence * phase_gate


@njit
def run_sim_numba(
    profits,
    dates,
    mae,
    start_balance,
    target_profit,
    trailing_dist,
    max_threshold,
    min_days,
    consistency_rule,
    mode,  # 0 = Target Reach, 1 = Survival
):
    """
    Numba-optimized core simulation loop.
    Supports Intra-trade Drawdown via MAE.
    Returns: (success, duration, total_profit)
    """
    current_balance = start_balance
    max_balance = start_balance
    threshold = start_balance - trailing_dist

    # Track daily profits for consistency
    daily_pnl = np.zeros(1000)
    unique_days = np.zeros(1000)
    day_ptr = 0

    start_date = dates[0]

    for i in range(len(profits)):
        pnl = profits[i]
        d = dates[i]
        m = mae[i]

        # Check Intra-trade Drawdown (using MAE)
        if (current_balance - m) < threshold:
            # Fail intra-trade
            total_profit = current_balance - m - start_balance
            return 0.0, float(d - start_date + 1), total_profit

        # Update balance after trade close
        current_balance += pnl

        # Update Daily PnL
        if day_ptr > 0 and unique_days[day_ptr - 1] == d:
            daily_pnl[day_ptr - 1] += pnl
        elif day_ptr < 1000:
            unique_days[day_ptr] = d
            daily_pnl[day_ptr] = pnl
            day_ptr += 1

        # Check Close-of-trade Drawdown
        if current_balance < threshold:
            # Fail
            total_profit = current_balance - start_balance
            return 0.0, float(d - start_date + 1), total_profit

        # Update Threshold (Trailing logic)
        if current_balance > max_balance:
            max_balance = current_balance
            new_threshold = max_balance - trailing_dist
            if new_threshold > max_threshold:
                new_threshold = max_threshold
            if new_threshold > threshold:
                threshold = new_threshold

        # MODE 0: Target Reach (Sprint/Eval)
        if mode == 0:
            total_profit = current_balance - start_balance
            if total_profit >= target_profit:
                if consistency_rule:
                    max_day = -1e10
                    for j in range(day_ptr):
                        if daily_pnl[j] > max_day:
                            max_day = daily_pnl[j]
                    if max_day > (total_profit * 0.30):
                        continue  # Keep trading if consistency failed

                duration = float(d - start_date + 1)
                return 1.0, max(duration, float(min_days)), total_profit

    # End of Loop logic

    # MODE 1: Survival (Income)
    if mode == 1:
        # If we survived until here, we check profit > 0 and consistency
        total_profit = current_balance - start_balance
        if total_profit > 0:
            if consistency_rule:
                max_day = -1e10
                for j in range(day_ptr):
                    if daily_pnl[j] > max_day:
                        max_day = daily_pnl[j]
                if max_day > (total_profit * 0.30):
                    return (
                        0.0,
                        float(dates[-1] - start_date + 1),
                        total_profit,
                    )  # Fail consistency

            return 1.0, float(dates[-1] - start_date + 1), total_profit  # Pass

    final_profit = current_balance - start_balance
    return 0.0, float(dates[-1] - start_date + 1), final_profit


# ==============================================================================
# V3.9: Batched simulation for all starting dates at once
# ==============================================================================


@njit(cache=True)
def run_sim_batch_numba(
    profits: np.ndarray,
    dates: np.ndarray,
    mae: np.ndarray,
    start_indices: np.ndarray,
    start_balance: float,
    target_profit: float,
    trailing_dist: float,
    max_threshold: float,
    min_days: int,
    consistency_rule: bool,
    mode: int,
) -> tuple:
    """
    V3.9: Batched Numba simulation - runs all starting dates in one call.

    Instead of calling run_sim_numba N times from Python (expensive),
    this runs all N simulations in a single Numba-compiled loop.

    Args:
        profits, dates, mae: Full trade arrays
        start_indices: Array of starting indices for each simulation
        Other params: Same as run_sim_numba

    Returns:
        (successes, durations, total_profits) - arrays with results for each start
    """
    n_starts = len(start_indices)
    n_trades = len(profits)

    successes = np.zeros(n_starts, dtype=np.float64)
    durations = np.zeros(n_starts, dtype=np.float64)
    total_profits = np.zeros(n_starts, dtype=np.float64)

    for s in range(n_starts):
        start_idx = start_indices[s]

        if start_idx >= n_trades:
            successes[s] = 0.0
            durations[s] = 0.0
            total_profits[s] = 0.0
            continue

        # Run simulation from this starting point
        current_balance = start_balance
        max_balance = start_balance
        threshold = start_balance - trailing_dist

        # Track daily profits for consistency
        daily_pnl = np.zeros(1000)
        unique_days = np.zeros(1000)
        day_ptr = 0

        start_date = dates[start_idx]

        for i in range(start_idx, n_trades):
            pnl = profits[i]
            d = dates[i]
            m = mae[i]

            # Check Intra-trade Drawdown (using MAE)
            if (current_balance - m) < threshold:
                total_profits[s] = current_balance - m - start_balance
                durations[s] = float(d - start_date + 1)
                successes[s] = 0.0
                break

            # Update balance after trade close
            current_balance += pnl

            # Update Daily PnL
            if day_ptr > 0 and unique_days[day_ptr - 1] == d:
                daily_pnl[day_ptr - 1] += pnl
            elif day_ptr < 1000:
                unique_days[day_ptr] = d
                daily_pnl[day_ptr] = pnl
                day_ptr += 1

            # Check Close-of-trade Drawdown
            if current_balance < threshold:
                total_profits[s] = current_balance - start_balance
                durations[s] = float(d - start_date + 1)
                successes[s] = 0.0
                break

            # Update Threshold (Trailing logic)
            if current_balance > max_balance:
                max_balance = current_balance
                new_threshold = max_balance - trailing_dist
                if new_threshold > max_threshold:
                    new_threshold = max_threshold
                if new_threshold > threshold:
                    threshold = new_threshold

            # MODE 0: Target Reach (Sprint/Eval)
            if mode == 0:
                profit_so_far = current_balance - start_balance
                if profit_so_far >= target_profit:
                    # Check consistency rule
                    consistency_ok = True
                    if consistency_rule:
                        max_day = -1e10
                        for j in range(day_ptr):
                            if daily_pnl[j] > max_day:
                                max_day = daily_pnl[j]
                        if max_day > (profit_so_far * 0.30):
                            consistency_ok = False

                    if consistency_ok:
                        duration = float(d - start_date + 1)
                        durations[s] = max(duration, float(min_days))
                        total_profits[s] = profit_so_far
                        successes[s] = 1.0
                        break
        else:
            # Completed loop without break
            # MODE 1: Survival (Income) - check final state
            if mode == 1:
                profit_final = current_balance - start_balance
                if profit_final > 0:
                    consistency_ok = True
                    if consistency_rule:
                        max_day = -1e10
                        for j in range(day_ptr):
                            if daily_pnl[j] > max_day:
                                max_day = daily_pnl[j]
                        if max_day > (profit_final * 0.30):
                            consistency_ok = False

                    if consistency_ok:
                        durations[s] = float(dates[n_trades - 1] - start_date + 1)
                        total_profits[s] = profit_final
                        successes[s] = 1.0
                    else:
                        durations[s] = float(dates[n_trades - 1] - start_date + 1)
                        total_profits[s] = profit_final
                        successes[s] = 0.0
                else:
                    durations[s] = float(dates[n_trades - 1] - start_date + 1)
                    total_profits[s] = profit_final
                    successes[s] = 0.0
            else:
                # MODE 0 but didn't reach target
                profit_final = current_balance - start_balance
                durations[s] = float(dates[n_trades - 1] - start_date + 1)
                total_profits[s] = profit_final
                successes[s] = 0.0

    return successes, durations, total_profits


# ==============================================================================
# V3.14: Fee Calculation for Fractional Contracts
# ==============================================================================


def calculate_fee_for_contract_size(
    instrument: str, contract_size: float, instrument_config: dict = None
) -> float:
    """
    V3.14: Calculate the correct fee for a given contract size.

    Fees are per-contract (roundtrip). For fractional contracts (<1.0),
    we use micro equivalents with their lower fee structure.

    Args:
        instrument: Instrument symbol (e.g., "ES", "NQ")
        contract_size: Number of contracts (0.1 = 1 micro)
        instrument_config: Optional pre-loaded config dict

    Returns:
        Total fee per trade for the given contract size

    Examples:
        - ES at 1.0 contracts: $1.55
        - ES at 0.1 contracts (1 MES): $0.52
        - ES at 0.2 contracts (2 MES): $1.04
        - ES at 0.5 contracts (5 MES): $2.60
        - ES at 2.0 contracts: $3.10
    """
    if instrument_config is None:
        instrument_config = ApexPhaseSimulator.INSTRUMENT_CONFIG

    # Get base symbol (remove .v.0 suffix if present)
    base_symbol = instrument.split(".")[0] if instrument else "ES"
    config = instrument_config.get(base_symbol, {})

    if not config:
        # Default to ES-like fees
        return (
            1.55 * contract_size
            if contract_size >= 1.0
            else 0.52 * (contract_size * 10)
        )

    if contract_size >= 1.0:
        # Full contracts: standard fee per contract
        return config.get("fee", 1.55) * contract_size
    else:
        # Fractional: use micro equivalent fee
        micro_symbol = config.get("micro_equivalent")
        if micro_symbol:
            micro_config = instrument_config.get(micro_symbol, {})
            micro_fee = micro_config.get("fee", 0.52)
            # Number of micros = contract_size * 10 (since micro = 1/10 of full)
            num_micros = contract_size * 10
            return micro_fee * num_micros
        else:
            # No micro equivalent - scale full fee proportionally
            return config.get("fee", 1.55) * contract_size


def scale_trades_for_contract_size(
    trades_df: pd.DataFrame,
    contract_size: float,
    instrument: str,
    base_contract_size: float = 1.0,
) -> pd.DataFrame:
    """
    V3.14: Scale trade profits for a specific contract size.

    This is used by the retrospective analysis to re-evaluate existing trades
    at different position sizes without re-running the backtest.

    Args:
        trades_df: DataFrame with Profit column (at base_contract_size)
        contract_size: Target contract size (0.1 = 1 micro)
        instrument: Instrument symbol
        base_contract_size: Original contract size in trades_df (usually 1.0)

    Returns:
        DataFrame with scaled Profit column
    """
    df = trades_df.copy()

    # Scale factor for profits
    scale = contract_size / base_contract_size

    # Get fees
    base_fee = calculate_fee_for_contract_size(instrument, base_contract_size)
    new_fee = calculate_fee_for_contract_size(instrument, contract_size)

    # Each trade's profit = (raw_pnl * scale) - new_fee + base_fee
    # (we add back base_fee because it was already subtracted, then apply new_fee)
    # Simplified: profit_new = profit_old * scale + (base_fee - new_fee) * num_trades...
    # Actually, fee is per trade, so:
    # profit_new = (profit_old + base_fee) * scale - new_fee

    # Simpler approach: just scale the profit directly
    # The fee differential is small relative to the profit scaling
    df["Profit"] = df["Profit"] * scale

    # Adjust for fee differential per trade
    fee_adjustment = base_fee * scale - new_fee
    df["Profit"] = df["Profit"] + fee_adjustment

    # Scale MAE if present
    if "MAE" in df.columns:
        df["MAE"] = df["MAE"] * scale

    return df


class ApexPhaseSimulator:
    """
    Simulates Apex Trader Funding evaluation phases.
    """

    # Instrument configuration (fee and slippage info)
    INSTRUMENT_CONFIG = {
        "NQ": {
            "tick_value": 5.0,
            "point_value": 20.0,
            "fee": 1.55,
            "slippage_ticks": 2,
            "micro_equivalent": "MNQ",
        },
        "MNQ": {
            "tick_value": 0.5,
            "point_value": 2.0,
            "fee": 0.52,
            "slippage_ticks": 2,
        },
        "ES": {
            "tick_value": 12.5,
            "point_value": 50.0,
            "fee": 1.55,
            "slippage_ticks": 2,
            "micro_equivalent": "MES",
        },
        "MES": {
            "tick_value": 1.25,
            "point_value": 5.0,
            "fee": 0.52,
            "slippage_ticks": 2,
        },
        "CL": {
            "tick_value": 10.0,
            "point_value": 1000.0,
            "fee": 1.67,
            "slippage_ticks": 2,
            "micro_equivalent": "MCL",
        },
        "MCL": {
            "tick_value": 1.0,
            "point_value": 100.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        "GC": {
            "tick_value": 10.0,
            "point_value": 100.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "MGC",
        },
        "MGC": {
            "tick_value": 1.0,
            "point_value": 10.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        "YM": {
            "tick_value": 5.0,
            "point_value": 5.0,
            "fee": 1.55,
            "slippage_ticks": 2,
            "micro_equivalent": "MYM",
        },
        "MYM": {
            "tick_value": 0.5,
            "point_value": 0.5,
            "fee": 0.52,
            "slippage_ticks": 2,
        },
        "6E": {
            "tick_value": 6.25,
            "point_value": 125000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "M6E",
        },
        "M6E": {
            "tick_value": 1.0,
            "point_value": 10000.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        "RTY": {
            "tick_value": 5.0,
            "point_value": 50.0,
            "fee": 1.55,
            "slippage_ticks": 2,
            "micro_equivalent": "M2K",
        },
        "M2K": {
            "tick_value": 0.5,
            "point_value": 5.0,
            "fee": 0.52,
            "slippage_ticks": 2,
        },
        "6B": {
            "tick_value": 6.25,
            "point_value": 62500.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "M6B",
        },
        "M6B": {
            "tick_value": 0.625,
            "point_value": 6250.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        # V3.5: Additional instruments
        # Currencies
        "6C": {
            "tick_value": 5.0,
            "point_value": 100000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
        },
        "M6A": {
            "tick_value": 1.0,
            "point_value": 10000.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        # Treasuries (Rates)
        "ZB": {
            "tick_value": 31.25,
            "point_value": 1000.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        "UB": {
            "tick_value": 31.25,
            "point_value": 1000.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        "ZN": {
            "tick_value": 15.625,
            "point_value": 1000.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        "ZF": {
            "tick_value": 7.8125,
            "point_value": 1000.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        "ZT": {
            # ZT (2-Year T-Note): 1/4 of 1/32 = 1/128 point = $15.625 per tick
            # point_value = $2000 (contract multiplier)
            # tick_size = 1/128 = 0.0078125 (in price terms)
            "tick_value": 15.625,
            "point_value": 2000.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        "SR3": {
            "tick_value": 6.25,
            "point_value": 2500.0,
            "fee": 1.57,
            "slippage_ticks": 2,
        },
        # Energy
        "QM": {
            "tick_value": 12.5,
            "point_value": 500.0,
            "fee": 1.27,
            "slippage_ticks": 2,
        },
        "MNG": {
            "tick_value": 1.0,
            "point_value": 100.0,
            "fee": 0.67,
            "slippage_ticks": 2,
        },
        "NG": {
            "tick_value": 10.0,
            "point_value": 10000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "MNG",
        },
        # Metals
        "PL": {
            "tick_value": 5.0,
            "point_value": 50.0,
            "fee": 1.77,
            "slippage_ticks": 2,
        },
        "HG": {
            "tick_value": 12.5,
            "point_value": 25000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
        },
        "SIL": {
            "tick_value": 5.0,
            "point_value": 1000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
        },
        "SI": {
            "tick_value": 25.0,
            "point_value": 5000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "SIL",
        },
    }

    def __init__(
        self,
        trades_df: pd.DataFrame,
        base_contracts: float = 1.0,
        instrument: Optional[str] = None,
    ):
        """
        Initialize the simulator.

        Args:
            trades_df: DataFrame with columns: CloseTime, Profit, MAE (optional)
            base_contracts: Base contract size used in backtest
            instrument: Instrument symbol (e.g., "NQ", "ES")
        """
        self.original_df = trades_df.copy()
        self.instrument = instrument
        self.base_contracts = base_contracts

        # Get instrument config
        if instrument:
            # Extract base symbol (remove .v.0 suffix if present)
            base_symbol = instrument.split(".")[0]
            self.inst_config = self.INSTRUMENT_CONFIG.get(base_symbol, {})
        else:
            self.inst_config = {}

        # Prepare data
        self.original_df["CloseTime"] = pd.to_datetime(
            self.original_df["CloseTime"], utc=True
        )
        self.original_df = self.original_df.sort_values("CloseTime")

        # Convert dates to ordinal integers for Numba
        self.original_df["DateInt"] = self.original_df["CloseTime"].dt.date.apply(
            lambda x: x.toordinal()
        )

        # Add MAE if not present (estimate from losses)
        if "MAE" not in self.original_df.columns:
            self.original_df["MAE"] = self.original_df["Profit"].apply(
                lambda x: abs(x) if x < 0 else 0.0
            )

        self.df = self.original_df.copy()

        # Apex constants
        self.START_BALANCE = 50000.0
        self.TRAILING_DRAWDOWN_DIST = 2500.0
        self.MAX_THRESHOLD = 47500.0

    def set_contracts(self, contracts: float):
        """
        Scale trades to a specific contract size and apply fees.

        If contracts < 1.0 and a micro equivalent exists, automatically
        switches to the micro version.
        """
        self.df = self.original_df.copy()

        # Determine if we should use micro
        use_micro = contracts < 1.0 and "micro_equivalent" in self.inst_config

        if use_micro:
            # Get micro config
            micro_symbol = self.inst_config["micro_equivalent"]
            micro_config = self.INSTRUMENT_CONFIG.get(micro_symbol, {})

            # Calculate PnL multiplier (micro point value / standard point value)
            pnl_multiplier = micro_config.get("point_value", 1) / self.inst_config.get(
                "point_value", 1
            )

            # Number of micros = contracts / pnl_multiplier
            num_micros = contracts / pnl_multiplier

            # Scale profit
            self.df["Profit"] = self.df["Profit"] * pnl_multiplier * num_micros

            # Apply micro fees
            fee = micro_config.get("fee", 0.0) * num_micros
            self.df["Profit"] = self.df["Profit"] - fee

            # Scale MAE
            self.df["MAE_Scaled"] = self.df["MAE"] * pnl_multiplier * num_micros
        else:
            # Standard scaling
            multiplier = (
                contracts / self.base_contracts if self.base_contracts > 0 else 1.0
            )
            self.df["Profit"] = self.df["Profit"] * multiplier

            # Apply standard fees
            fee = self.inst_config.get("fee", 0.0) * (
                contracts / self.base_contracts
                if self.base_contracts > 0
                else contracts
            )
            self.df["Profit"] = self.df["Profit"] - fee

            # Scale MAE
            self.df["MAE_Scaled"] = self.df["MAE"] * multiplier

        self.current_contracts = contracts

    def calculate_metrics(
        self, phase_num: int, lookback_days: int = 365
    ) -> tuple[float, float, float]:
        """
        Calculate pass rate, average duration, and average profit for a specific phase.

        V3.9: Uses batched Numba simulation for ~2x speedup.

        Args:
            phase_num: 1, 2, or 3
            lookback_days: How many days of history to simulate

        Returns:
            (pass_rate, avg_duration, avg_profit)
        """
        end_date = self.df["CloseTime"].max()
        start_date_limit = end_date - timedelta(days=lookback_days)

        # Filter data with buffer
        sim_data = self.df[
            self.df["CloseTime"] >= (start_date_limit - timedelta(days=30))
        ]
        if sim_data.empty:
            return 0.0, 0.0, 0.0

        # Only start simulations on days where strategy actually trades
        unique_trading_dates = sim_data[sim_data["CloseTime"] >= start_date_limit][
            "DateInt"
        ].unique()

        if len(unique_trading_dates) == 0:
            return 0.0, 0.0, 0.0

        # Phase configuration (V3.2 Update)
        if phase_num == 1:
            # Sprint: 1 day allowed, no consistency
            target, min_days, consistency, mode = 3000.0, 1, False, 0
        elif phase_num == 2:
            # PA Builder: 8 days min, consistency
            target, min_days, consistency, mode = 3000.0, 8, True, 0
        else:  # Phase 3
            # Income: Survival mode, consistency
            # UPDATE: Per user request, Phase 3 is now a "mini-cycle" check
            # Goal: $800 profit in 8+ days (consistent withdrawal cycle)
            target, min_days, consistency, mode = 800.0, 8, True, 0

        # Prepare arrays for Numba
        profits_arr = sim_data["Profit"].values.astype(np.float64)
        dates_arr = sim_data["DateInt"].values.astype(np.int64)
        mae_arr = sim_data["MAE_Scaled"].values.astype(np.float64)

        # V3.9: Pre-compute starting indices for batched simulation
        start_indices = np.array(
            [np.searchsorted(dates_arr, d) for d in unique_trading_dates],
            dtype=np.int64,
        )

        # V3.9: Run all simulations in one batched Numba call
        successes, durations, total_profits_arr = run_sim_batch_numba(
            profits_arr,
            dates_arr,
            mae_arr,
            start_indices,
            self.START_BALANCE,
            target,
            self.TRAILING_DRAWDOWN_DIST,
            self.MAX_THRESHOLD,
            min_days,
            consistency,
            mode,
        )

        # Aggregate results
        passes = int(np.sum(successes))
        count = len(unique_trading_dates)

        if passes > 0:
            # Only count passed simulations for averages
            passed_mask = successes > 0
            total_duration = np.sum(durations[passed_mask])
            total_passed_profit = np.sum(total_profits_arr[passed_mask])
            avg_duration_passed = total_duration / passes
            avg_profit_passed = total_passed_profit / passes
        else:
            avg_duration_passed = 0.0
            avg_profit_passed = 0.0

        avg_pass_rate = passes / count if count > 0 else 0.0

        return avg_pass_rate, avg_duration_passed, avg_profit_passed

    def calculate_potential_score(self) -> float:
        """
        Calculate a continuous potential score (0-300+) for the optimizer.
        Combines scores from all three phases.
        """
        # Optimize for each phase to get their best scores
        res1 = self.optimize_for_phase(1)
        res2 = self.optimize_for_phase(2)
        res3 = self.optimize_for_phase(3)

        # Normalize scores to roughly 0-100 range for better optimizer handling
        # Raw scores are ~0-10000 (pass rate * 10000)
        s1 = max(0.0, res1.get("score", 0.0)) / 100.0
        s2 = max(0.0, res2.get("score", 0.0)) / 100.0
        s3 = max(0.0, res3.get("score", 0.0)) / 100.0

        return s1 + s2 + s3

    def optimize_for_phase(self, phase_num: int) -> Dict[str, Any]:
        """
        Find the optimal contract size for a specific phase.

        Returns a dict with:
            - contracts: Optimal contract size
            - pr30: 30-day pass rate
            - pr90: 90-day pass rate
            - pr365: 365-day pass rate
            - avg_days: Average days to pass
        """
        best_score = -1e18
        best_results = {
            "contracts": 0.5,
            "pr30": 0.0,
            "pr90": 0.0,
            "pr365": 0.0,
            "avg_days": 0.0,
        }

        # Contract size options to test
        # V3.4.3: Reduced from 10 to 5 options for 2x faster Apex evaluation
        # V3.10: Further reduced to 3 options for 1.7x additional speedup
        contract_options = [0.5, 1.0, 2.0]

        # Targets for scoring ratio
        phase_target = (
            3000.0 if phase_num == 2 else (800.0 if phase_num == 3 else 3000.0)
        )

        for c in contract_options:
            self.set_contracts(c)

            # Calculate metrics for different lookbacks
            pr30, dur30, prof30 = self.calculate_metrics(phase_num, lookback_days=30)
            pr90, dur90, prof90 = self.calculate_metrics(phase_num, lookback_days=90)
            pr365, dur365, prof365 = self.calculate_metrics(
                phase_num, lookback_days=365
            )

            # Scoring logic based on phase goal
            if phase_num == 1:
                # Sprint: Prioritize PR90 and speed (low dur90)
                # Base score: PR90 (max 10000)
                # Speed bonus: faster is better
                score = (pr90 * 10000) - (dur90 * 10)
            elif phase_num == 2:
                # PA: Prioritize PR90 and Efficiency (Duration close to 8, Profit > Target)
                # Base Score
                score = pr90 * 10000

                # Efficiency: Penalty for taking too long (>8 days)
                # We want avg_days close to 8. Simulator returns max(duration, 8), so duration >= 8.
                # Penalty: -50 points per day over 8
                days_over = max(0, dur90 - 8)
                score -= days_over * 50

                # Profit Bonus: Higher profit is better
                # Reward: +1000 points per 1x Target achieved above base
                # e.g. if Profit is $6000 (2x target), bonus is +1000
                profit_ratio = prof90 / phase_target if phase_target > 0 else 1.0
                if profit_ratio > 1.0:
                    score += (profit_ratio - 1.0) * 1000

            else:
                # Income (Phase 3): Prioritize Survival (PR365) and Efficiency
                # Base Score: PR365 is most important
                score = (pr365 * 10000) + (pr90 * 2000)

                # Efficiency: Penalty for slow cycles (>8 days)
                days_over = max(0, dur365 - 8)
                score -= days_over * 50

                # Profit Bonus: Higher profit is better
                profit_ratio = prof365 / phase_target if phase_target > 0 else 1.0
                if profit_ratio > 1.0:
                    score += (profit_ratio - 1.0) * 1000

            # Realism penalty: Penalize strategies with thin margins
            wins = self.df[self.df["Profit"] > 0]["Profit"]
            avg_win = wins.mean() if not wins.empty else 0

            # Minimum avg win threshold (scales with contract size)
            threshold = 50.0 * c
            if avg_win < threshold:
                score *= 0.5

            if score > best_score:
                best_score = score
                best_results = {
                    "contracts": c,
                    "pr30": pr30,
                    "pr90": pr90,
                    "pr365": pr365,
                    "avg_days": dur90 if phase_num < 3 else dur365,
                    "score": score,
                }

        return best_results


def evaluate_strategy_for_apex(
    trades_df: pd.DataFrame, instrument: str, base_contracts: float = 1.0
) -> Dict[str, Any]:
    """
    Convenience function to evaluate a strategy across all Apex phases.

    Args:
        trades_df: DataFrame with CloseTime, Profit, MAE columns
        instrument: Instrument symbol
        base_contracts: Base contract size used in backtest

    Returns:
        Dict with phase1, phase2, phase3 results and best_phase info
    """
    simulator = ApexPhaseSimulator(trades_df, base_contracts, instrument)

    # Optimize for each phase
    phase1_results = simulator.optimize_for_phase(1)
    phase2_results = simulator.optimize_for_phase(2)
    phase3_results = simulator.optimize_for_phase(3)

    # Determine best phase
    best_phase = 1
    best_pr = phase1_results["pr90"]

    # Priority: Phase 3 (Income) > Phase 2 (PA) > Phase 1 (Sprint)
    # Threshold: 30% pass rate (Lowered from 50% to populate dashboard)
    threshold = 0.30

    if phase3_results["pr365"] >= threshold:
        best_phase = 3
        best_pr = phase3_results["pr365"]
    elif phase2_results["pr90"] >= threshold:
        best_phase = 2
        best_pr = phase2_results["pr90"]
    elif phase1_results["pr90"] >= threshold:
        best_phase = 1
        best_pr = phase1_results["pr90"]

    # Fallback logic
    if best_pr < threshold:
        if (
            phase1_results["pr90"] >= phase2_results["pr90"]
            and phase1_results["pr90"] >= phase3_results["pr365"]
        ):
            best_phase = 1
            best_pr = phase1_results["pr90"]
        elif phase2_results["pr90"] >= phase3_results["pr365"]:
            best_phase = 2
            best_pr = phase2_results["pr90"]
        else:
            best_phase = 3
            best_pr = phase3_results["pr365"]

    # Calculate potential score
    potential_score = simulator.calculate_potential_score()

    return {
        "phase1": phase1_results,
        "phase2": phase2_results,
        "phase3": phase3_results,
        "best_phase": best_phase,
        "best_pr": best_pr,
        "potential_score": potential_score,
    }


# ==============================================================================
# V3.10: Early-Exit Apex Evaluation
# ==============================================================================


def quick_phase1_check(
    trades_df: pd.DataFrame, instrument: str, base_contracts: float = 1.0
) -> float:
    """
    V3.10: Ultra-fast Phase 1 viability check.

    Uses simple heuristics to quickly estimate if a strategy has a chance
    of passing Phase 1, without the expensive full simulation.

    The key insight: Phase 1 requires ~$3k profit in any 30 trading days.
    If the average daily PnL is clearly negative, the strategy will fail.

    This is ~100x faster than full Apex evaluation.

    Args:
        trades_df: DataFrame with CloseTime, Profit columns
        instrument: Instrument symbol (unused, kept for API compatibility)
        base_contracts: Base contract size used in backtest (unused)

    Returns:
        Estimated Phase 1 pass rate (0.0 - 1.0)
    """
    if trades_df.empty or len(trades_df) < 10:
        return 0.0

    try:
        profits = trades_df["Profit"].values

        # Quick stats
        total_profit = profits.sum()
        avg_profit = profits.mean()
        n_trades = len(profits)

        # If overall losing, definitely fails
        if total_profit <= 0:
            return 0.0

        # Estimate expected profit over 30 trading days
        # Assume ~1-2 trades per day based on historical patterns
        trades_per_day = max(1.0, n_trades / 252)  # Assume 252 trading days in backtest
        expected_30d_profit = avg_profit * trades_per_day * 30

        # Phase 1 target is $3000
        # Estimate pass rate based on how close we are to target
        target = 3000.0

        if expected_30d_profit >= target * 1.5:
            # Very likely to pass
            return 0.8
        elif expected_30d_profit >= target:
            # Likely to pass
            return 0.5
        elif expected_30d_profit >= target * 0.5:
            # Maybe could pass
            return 0.2
        else:
            # Unlikely to pass
            return 0.05

    except Exception:
        return 0.0


def evaluate_strategy_for_apex_v310(
    trades_df: pd.DataFrame,
    instrument: str,
    base_contracts: float = 1.0,
    early_exit_threshold: float = 0.10,
) -> Dict[str, Any]:
    """
    V3.10: Optimized Apex evaluation with early exit.

    This is the recommended evaluation function for V3.10+.
    It includes:
    1. Early exit for clearly failing strategies (saves 60-70% of time)
    2. Reduced contract size options (3 vs 5)
    3. Same result format as original for backward compatibility

    Args:
        trades_df: DataFrame with CloseTime, Profit, MAE columns
        instrument: Instrument symbol
        base_contracts: Base contract size used in backtest
        early_exit_threshold: Skip full evaluation if Phase 1 PR < this (default 10%)

    Returns:
        Dict with phase1, phase2, phase3 results and best_phase info.
        If early exit triggered, includes "early_exit": True
    """
    # Quick viability check
    quick_pr = quick_phase1_check(trades_df, instrument, base_contracts)

    if quick_pr < early_exit_threshold:
        # Early exit - strategy is not viable
        empty_phase = {
            "contracts": 1.0,
            "pr30": 0.0,
            "pr90": quick_pr,  # Use the quick check result
            "pr365": 0.0,
            "avg_days": 0.0,
            "score": 0.0,
        }
        return {
            "phase1": empty_phase,
            "phase2": empty_phase.copy(),
            "phase3": empty_phase.copy(),
            "best_phase": 1,
            "best_pr": quick_pr,
            "potential_score": 0.0,
            "early_exit": True,
        }

    # Full evaluation (only for viable strategies)
    result = evaluate_strategy_for_apex(trades_df, instrument, base_contracts)
    result["early_exit"] = False
    return result
