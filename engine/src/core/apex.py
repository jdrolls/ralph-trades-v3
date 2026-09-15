"""
Ralph Trades V3/V5 - Apex Phase Simulator

Evaluates strategies against Apex Trader Funding evaluation criteria.

V5.0 (Apex 4.0 Rules):
- New 2-mode simulator: Eval (simplified) + PA (sustainability)
- EOD drawdown support (session-boundary threshold updates)
- Objective function inversion: market edge primary, Apex as boolean filter
- PA sustainability scoring: survival rate, payout cycles, consistency

Legacy V3.x code preserved below for backward compatibility with:
- Live executor (runs legacy PA accounts)
- Winner re-evaluation jobs
- Historical scoring reference
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from numba import njit
from typing import Optional, Dict, Any, List, Mapping
from dataclasses import dataclass
import structlog
import hashlib
import json

from src.backtest.execution_profile import (
    LEGACY_COST_MODEL_VERSION,
    resolve_transaction_cost,
)

from src.utils.trading_calendar import (
    DEFAULT_TRADING_SESSION_CALENDAR_ID,
    count_trading_days,
    get_trading_days,
    get_trading_session_calendar,
    estimate_calendar_days_for_trading_days,
    apex_entry_window_contract,
    TRADING_SESSION_TIMEZONE,
    trading_session_contract,
    trading_session_ordinals,
)
from src.core.session_metrics import (
    DEFAULT_CAPITAL_DENOMINATOR,
    calculate_session_metrics,
    metric_contract,
)
from src.core.pa_lifecycle import PALifecycleContract, PayoutRule, ScalingTier, SplitTier

log = structlog.get_logger()

# The phase simulator consumes already-net trade profits.  Version the removal
# of its historical second fee subtraction independently from the backtest
# cost/fill contract so downstream artifacts can identify the evaluator epoch.
PHASE_SIMULATION_COST_VERSION = "net-profit-no-second-charge/v2"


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


def calculate_consistency_penalty(
    trades_df: pd.DataFrame,
    session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> float:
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
        trades_df["SessionId"] = trading_session_ordinals(
            trades_df["CloseTime"], calendar_id=session_calendar_id
        )
        daily_pnl = trades_df.groupby("SessionId")["Profit"].sum()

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

    except (TypeError, ValueError, OverflowError):
        # An unknown or malformed session calendar must not silently remove a
        # consistency penalty from a candidate that may reach live execution.
        return 0.3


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
        - ES at 1.0 contracts: $3.10 round trip (1.55 per side)
        - ES at 0.1 contracts (1 MES): $1.04 round trip
        - ES at 0.2 contracts (2 MES): $2.08 round trip
        - ES at 0.5 contracts (5 MES): $5.20 round trip
        - ES at 2.0 contracts: $6.20 round trip
    """
    if instrument_config is None:
        instrument_config = ApexPhaseSimulator.INSTRUMENT_CONFIG

    if isinstance(contract_size, bool):
        raise TypeError("contract_size must be numeric")
    try:
        contract_size = float(contract_size)
    except (TypeError, ValueError) as error:
        raise TypeError("contract_size must be numeric") from error
    if not np.isfinite(contract_size) or contract_size <= 0.0:
        raise ValueError("contract_size must be finite and positive")

    # Get base symbol (remove .v.0 suffix if present)
    if not instrument:
        raise ValueError("instrument is required for transaction-cost scaling")
    base_symbol = instrument.split(".")[0]
    config = instrument_config.get(base_symbol, {})

    if not config:
        raise ValueError(f"No economically declared fee config for {base_symbol}")

    cost_model, cost_contracts = _cost_model_for_contract_size(
        base_symbol,
        contract_size,
        instrument_config,
    )
    return cost_model.round_trip_per_contract * cost_contracts


def _cost_model_for_contract_size(
    instrument: str,
    contract_size: float,
    instrument_config: dict,
    *,
    historical_replay: bool = False,
):
    """Return the actual product cost model and number of its contracts."""
    base_symbol = instrument.split(".")[0]
    config = instrument_config.get(base_symbol, {})
    if not config:
        raise ValueError(f"No economically declared fee config for {base_symbol}")

    cost_symbol = base_symbol
    cost_config = config
    cost_contracts = contract_size
    if contract_size < 1.0 and config.get("micro_equivalent"):
        cost_symbol = config["micro_equivalent"]
        cost_config = instrument_config.get(cost_symbol, {})
        if not cost_config:
            raise ValueError(f"No economically declared fee config for {cost_symbol}")
        base_point_value = float(config.get("point_value", 0.0))
        micro_point_value = float(cost_config.get("point_value", 0.0))
        if (
            not np.isfinite(base_point_value)
            or not np.isfinite(micro_point_value)
            or base_point_value <= 0.0
            or micro_point_value <= 0.0
        ):
            raise ValueError("instrument point values must be finite and positive")
        cost_contracts = contract_size * base_point_value / micro_point_value

    if historical_replay:
        model = resolve_transaction_cost(
            {
                "symbol": cost_symbol,
                "normalized_round_trip_fee": cost_config.get("fee"),
                "cost_model_version": LEGACY_COST_MODEL_VERSION,
                "fee_evidence_source": (
                    "legacy single-charge replay; not corrected economics"
                ),
                "fee_economically_verified": False,
            }
        )
    else:
        model = resolve_transaction_cost({"symbol": cost_symbol, **cost_config})
    return model, cost_contracts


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
    if isinstance(contract_size, bool) or isinstance(base_contract_size, bool):
        raise TypeError("contract sizes must be numeric")
    try:
        target_size = float(contract_size)
        source_size = float(base_contract_size)
    except (TypeError, ValueError) as error:
        raise TypeError("contract sizes must be numeric") from error
    if not np.isfinite(target_size) or not np.isfinite(source_size):
        raise ValueError("contract sizes must be finite")
    if target_size <= 0.0 or source_size <= 0.0:
        raise ValueError("contract sizes must be positive")
    if "Profit" not in trades_df.columns:
        raise ValueError("trades must contain Profit")

    df = trades_df.copy(deep=True)
    try:
        profits = df["Profit"].to_numpy(dtype=np.float64)
    except (TypeError, ValueError) as error:
        raise ValueError("Profit must be finite numeric data") from error
    if not np.all(np.isfinite(profits)):
        raise ValueError("Profit must be finite")

    scale = target_size / source_size
    versions = (
        {str(value) for value in df["CostModelVersion"].dropna().unique()}
        if "CostModelVersion" in df.columns
        else set()
    )
    if len(versions) > 1:
        raise ValueError("mixed cost model versions cannot be scaled together")
    historical_replay = versions == {LEGACY_COST_MODEL_VERSION}
    source_model, source_cost_contracts = _cost_model_for_contract_size(
        instrument,
        source_size,
        ApexPhaseSimulator.INSTRUMENT_CONFIG,
        historical_replay=historical_replay,
    )
    target_model, target_cost_contracts = _cost_model_for_contract_size(
        instrument,
        target_size,
        ApexPhaseSimulator.INSTRUMENT_CONFIG,
        historical_replay=historical_replay,
    )
    source_fee = source_model.round_trip_per_contract * source_cost_contracts
    target_fee = target_model.round_trip_per_contract * target_cost_contracts
    if (
        not np.isfinite(source_fee)
        or not np.isfinite(target_fee)
        or source_fee < 0.0
        or target_fee < 0.0
    ):
        raise ValueError("contract fee calculation must be finite and non-negative")
    if "TransactionCost" not in df.columns:
        raise ValueError(
            "trades must contain TransactionCost; choose an explicit legacy "
            "adapter before scaling metadata-free artifacts"
        )
    try:
        source_costs = df["TransactionCost"].to_numpy(dtype=np.float64)
    except (TypeError, ValueError) as error:
        raise ValueError("TransactionCost must be finite numeric data") from error
    if (
        len(source_costs) != len(df)
        or not np.all(np.isfinite(source_costs))
        or np.any(source_costs < 0.0)
    ):
        raise ValueError("TransactionCost must be finite and non-negative")

    source_product = source_model.instrument
    target_product = target_model.instrument
    same_product = source_product == target_product
    declared_source_hashes = (
        {str(value) for value in df["CostModelHash"].dropna().unique()}
        if "CostModelHash" in df.columns
        else set()
    )
    if len(declared_source_hashes) > 1:
        raise ValueError("mixed cost model hashes cannot be scaled together")
    if declared_source_hashes == {source_model.identity_hash} and not np.allclose(
        source_costs, source_fee, rtol=0.0, atol=1e-9
    ):
        raise ValueError("TransactionCost does not match its declared cost model")

    if same_product:
        target_costs = source_costs * target_cost_contracts / source_cost_contracts
    elif declared_source_hashes:
        if declared_source_hashes != {source_model.identity_hash}:
            raise ValueError(
                "custom cost model cannot be converted to a different product "
                "without a declared target model"
            )
        target_costs = np.full(len(df), target_fee, dtype=np.float64)
    elif source_fee > 0.0:
        # Unversioned historical artifacts retain their observed cost ratio and
        # are labeled artifact-derived below; they never masquerade as verified
        # current economics.
        target_costs = source_costs * (target_fee / source_fee)
    else:
        target_costs = np.zeros(len(df), dtype=np.float64)

    scaled_profits = (profits + source_costs) * scale - target_costs
    if (
        not np.all(np.isfinite(scaled_profits))
        or not np.all(np.isfinite(target_costs))
        or np.any(target_costs < 0.0)
    ):
        raise ValueError("scaled Profit and TransactionCost must be finite")
    df["Profit"] = scaled_profits
    if "MAE" in df.columns:
        mae = df["MAE"].to_numpy(dtype=np.float64)
        scaled_mae = mae * scale
        if (
            not np.all(np.isfinite(mae))
            or np.any(mae < 0.0)
            or not np.all(np.isfinite(scaled_mae))
        ):
            raise ValueError("MAE must be finite and non-negative")
        df["MAE"] = scaled_mae
    if "EquityPath" in df.columns:
        transformed_paths = []
        for row_index, path in enumerate(df["EquityPath"]):
            if isinstance(path, (str, bytes)):
                raise ValueError("EquityPath must contain numeric arrays")
            try:
                values = np.asarray(path)
            except (TypeError, ValueError) as error:
                raise ValueError("EquityPath must contain numeric arrays") from error
            if values.ndim != 1 or len(values) == 0 or values.dtype.kind not in "fiu":
                raise ValueError("EquityPath must contain finite non-empty numeric arrays")
            numeric_values = values.astype(np.float64, copy=False)
            if not np.all(np.isfinite(numeric_values)):
                raise ValueError("EquityPath must contain finite non-empty numeric arrays")
            if not np.isclose(
                numeric_values[-1], profits[row_index], rtol=0.0, atol=1e-9
            ):
                raise ValueError("EquityPath terminal value must equal Profit")
            transformed = (
                (numeric_values + source_costs[row_index]) * scale
                - target_costs[row_index]
            )
            if not np.all(np.isfinite(transformed)) or not np.isclose(
                transformed[-1], scaled_profits[row_index], rtol=0.0, atol=1e-9
            ):
                raise ValueError("scaled EquityPath must be finite and terminally aligned")
            transformed_paths.append(transformed)
        df["EquityPath"] = transformed_paths
    df["TransactionCost"] = target_costs
    df["SourceContractQuantity"] = source_size
    df["ContractQuantity"] = target_size
    df["ContractQuantityUnit"] = "mini_contract_equivalent"
    if "CostModelVersion" in df.columns:
        df["DeclaredSourceCostModelVersion"] = df["CostModelVersion"]
    source_version = (
        df["CostModelVersion"]
        if declared_source_hashes
        else "artifact-derived-cost/v1"
    )
    source_hash = df.get(
        "CostModelHash",
        hashlib.sha256(
            json.dumps(
                {
                    "version": "artifact-derived-cost/v1",
                    "instrument": source_product,
                    "transaction_costs": source_costs.tolist(),
                    "cost_contract_quantity": source_cost_contracts,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest(),
    )
    df["SourceCostModelVersion"] = source_version
    df["SourceCostModelHash"] = source_hash
    df["SourceCostModelInstrument"] = df.get(
        "CostModelInstrument", source_model.instrument
    )
    if same_product and declared_source_hashes:
        target_version = source_version
        target_hash = source_hash
    elif declared_source_hashes:
        target_version = target_model.version
        target_hash = target_model.identity_hash
    else:
        target_version = "artifact-derived-cost/v1"
        target_hash = hashlib.sha256(
            json.dumps(
                {
                    "version": target_version,
                    "instrument": target_product,
                    "transaction_costs": target_costs.tolist(),
                    "cost_contract_quantity": target_cost_contracts,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    df["CostModelVersion"] = target_version
    df["CostModelHash"] = target_hash
    df["CostModelInstrument"] = target_product
    df["SourceCostModelContractQuantity"] = source_cost_contracts
    df["CostModelContractQuantity"] = target_cost_contracts
    if "ExecutionAssumptionsHash" in df.columns:
        # Preserve the exact producer contract before quantity/cost scaling
        # derives a new execution identity.  Equity-path consumers can then
        # verify lineage against the backtester that actually emitted the
        # path rather than trusting row metadata in isolation.
        if "SourceExecutionAssumptionsHash" not in df.columns:
            df["SourceExecutionAssumptionsHash"] = df["ExecutionAssumptionsHash"]
        scaled_hashes = []
        fill_hashes = df.get(
            "FillModelHash", pd.Series(["unknown"] * len(df), index=df.index)
        )
        for original_hash, fill_hash, target_cost, target_cost_hash in zip(
            df["ExecutionAssumptionsHash"],
            fill_hashes,
            target_costs,
            df["CostModelHash"],
        ):
            payload = json.dumps(
                {
                    "source_execution_assumptions_hash": str(original_hash),
                    "target_cost_model_hash": str(target_cost_hash),
                    "fill_model_hash": str(fill_hash),
                    "target_transaction_cost": float(target_cost),
                    "source_contract_quantity": source_size,
                    "contract_quantity": target_size,
                    "quantity_unit": "mini_contract_equivalent",
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            scaled_hashes.append(hashlib.sha256(payload.encode("utf-8")).hexdigest())
        df["ExecutionAssumptionsHash"] = scaled_hashes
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
        "6A": {
            "tick_value": 10.0,
            "point_value": 100000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
            "micro_equivalent": "M6A",
        },
        "6J": {
            "tick_value": 6.25,
            "point_value": 12500000.0,
            "fee": 1.77,
            "slippage_ticks": 2,
        },
        "6S": {
            # Swiss Franc: 125,000 CHF contract, 0.0001 minimum tick.
            "tick_value": 12.5,
            "point_value": 125000.0,
            "fee": 2.5,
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
        # Agriculture (#1362 — ZC/ZS are active=true in `instruments` (migrate_v4-0_all.sql),
        # allowed in engine/src/core/firm_instrument_matrix.py, and fully wired for data
        # (IBKR/Databento backfill, roll calendar), but were never added here. Every winner
        # on these two symbols was permanently ERROR-deferring (never benign, never resolves)
        # in every consumer of this dict — session_grid_score, edge_validate,
        # execution_verify, refresh_winner_scores, revalidate_winners, winner_reeval — which
        # was the dominant cause (214/274 = 78% on a sampled night) of the chronic
        # session_grid_score >25% error-defer alarm. Values from the `instruments` row
        # (tick_size 0.25 = tick_value/point_value, fee 2.50); no micro contract exists for
        # either symbol in this system, unlike ZW/ZM/ZL which stay omitted here because they
        # are `instruments.active=false` (no winners reach this dict for them, matching the
        # MBT precedent at #789 — a globally-inactive instrument is excluded upstream by the
        # cohort query, not by a config gap).
        "ZC": {
            "tick_value": 12.5,
            "point_value": 50.0,
            "fee": 2.5,
            "slippage_ticks": 2,
        },
        "ZS": {
            "tick_value": 12.5,
            "point_value": 50.0,
            "fee": 2.5,
            "slippage_ticks": 2,
        },
    }

    # #1900: make the unit contract explicit at the authoritative source.  The
    # numeric rates predate statement-level reconciliation, so they remain
    # intentionally unverified rather than being presented as today's tariff.
    for _symbol, _instrument_cost in INSTRUMENT_CONFIG.items():
        _instrument_cost.setdefault("fee_basis", "per_side")
        _instrument_cost.setdefault("fee_rate_kind", "commission_only")
        _instrument_cost.setdefault("fee_currency", "USD")
        _instrument_cost.setdefault("fee_exchange_nfa_per_side", 0.0)
        _instrument_cost.setdefault("fee_effective_from", None)
        _instrument_cost.setdefault("fee_effective_through", None)
        _instrument_cost.setdefault(
            "fee_evidence_source",
            "historical instrument table; broker statement reconciliation pending",
        )
        _instrument_cost.setdefault("fee_economically_verified", False)
        _instrument_cost.setdefault("fee_evidence_sample_count", 0)
    del _symbol, _instrument_cost

    def __init__(
        self,
        trades_df: pd.DataFrame,
        base_contracts: float = 1.0,
        instrument: Optional[str] = None,
        session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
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
        self.session_calendar_id = session_calendar_id
        get_trading_session_calendar(session_calendar_id)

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
        self.original_df["DateInt"] = trading_session_ordinals(
            self.original_df["CloseTime"],
            calendar_id=self.session_calendar_id,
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
        Scale already-net trades to a specific contract size.

        If contracts < 1.0 and a micro equivalent exists, automatically
        switches to the micro version. Transaction costs are reconstructed and
        scaled by ``scale_trades_for_contract_size``; this evaluator must never
        subtract a second fee from net backtest Profit.
        """
        if not self.instrument:
            raise ValueError("instrument is required for contract scaling")
        self.df = scale_trades_for_contract_size(
            self.original_df,
            contracts,
            self.instrument,
            base_contract_size=self.base_contracts,
        )
        self.df["MAE_Scaled"] = self.df["MAE"]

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
        "simulation_cost_treatment_version": PHASE_SIMULATION_COST_VERSION,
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
            "simulation_cost_treatment_version": PHASE_SIMULATION_COST_VERSION,
        }

    # Full evaluation (only for viable strategies)
    result = evaluate_strategy_for_apex(trades_df, instrument, base_contracts)
    result["early_exit"] = False
    return result


# ==============================================================================
# V5.0: Apex 4.0 Simulator — New Eval + PA Modes
# ==============================================================================


@dataclass
class ApexAccountConfig:
    """Configuration for a specific Apex account size and type."""
    account_size: int
    profit_target: float
    trailing_drawdown: float
    drawdown_type: str  # 'intraday' or 'eod'
    # Apex has NO daily loss limit on ANY account size — the only kill
    # condition is the trailing/intraday drawdown floor. This MUST be 0 for
    # every Apex config. A non-zero value here is the #397/#398 false-blow
    # bug: scripts/update_prop_farm_balances.py reads this field and treats
    # `account_size - daily_loss_limit` as a STATIC balance floor, which
    # pulled APEX2573690000055 offline for ~17h while it was ~$1K above its
    # real trailing floor. Enforced by engine/tests/test_config_contract.py
    # (any intraday/trailing account must carry daily_loss_limit == 0).
    daily_loss_limit: float  # 0 for Apex / any intraday/trailing account
    eval_max_contracts: int
    pa_max_contracts: int
    pa_scaling_start_contracts: int
    safety_net_buffer: float  # $100 above drawdown floor
    consistency_threshold: float  # 0.50 (50% rule)
    payout_qualifying_days: int
    payout_min_day_profit: float
    # Session IDs are selected by firm/product configuration. The evaluation
    # expiry and PA qualifying-day count remain separate rules.
    session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID

    def __post_init__(self) -> None:
        get_trading_session_calendar(self.session_calendar_id)


APEX_V4_ACCOUNTS = {
    25000: ApexAccountConfig(
        account_size=25000, profit_target=1500, trailing_drawdown=1000,
        drawdown_type='intraday', daily_loss_limit=0,  # #398: Apex has no DLL
        eval_max_contracts=4, pa_max_contracts=2, pa_scaling_start_contracts=1,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=100,
    ),
    50000: ApexAccountConfig(
        account_size=50000, profit_target=3000, trailing_drawdown=2000,
        drawdown_type='intraday', daily_loss_limit=0,  # #398: Apex has no DLL
        eval_max_contracts=6, pa_max_contracts=4, pa_scaling_start_contracts=2,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=150,
    ),
    100000: ApexAccountConfig(
        account_size=100000, profit_target=6000, trailing_drawdown=3000,
        drawdown_type='intraday', daily_loss_limit=0,  # #398: Apex has no DLL
        eval_max_contracts=8, pa_max_contracts=6, pa_scaling_start_contracts=3,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=250,
    ),
    150000: ApexAccountConfig(
        account_size=150000, profit_target=9000, trailing_drawdown=4000,
        drawdown_type='intraday', daily_loss_limit=0,  # #398: Apex has no DLL
        eval_max_contracts=12, pa_max_contracts=9, pa_scaling_start_contracts=5,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=350,
    ),
}

# NOTE (#440): there is intentionally NO `APEX_V4_SUSPENDED` set here.
# A static "suspended instruments" constant used to live at this line but was
# vestigial — imported in src/main.py yet never read in any membership test, so
# it gated nothing while reading like an authoritative metals ban. On 2026-05-31
# it was mistaken for the gate during a FindStrategy eval and cost ~a day of
# wrong gold/silver eliminations (gold winners carried fresh apex_pass_rate
# scores the whole time, proving the set never gated scoring).
#
# The CANONICAL Apex instrument-deployability gate is `instruments.active` in
# the database (plus the executor's `live_strategies.is_enabled AND
# sim_accounts.is_active`). To suspend an instrument, flip `instruments.active`
# — do NOT reintroduce a hardcoded suspended set here. See
# engine/tests/test_config_contract.py::test_no_vestigial_apex_suspended_constant.


# ---------------------------------------------------------------------------
# Apex EOD-Trail daily-loss limit (#455)
# ---------------------------------------------------------------------------
# Apex's drawdown PRODUCT — not the account size — determines whether a daily
# loss limit applies (operator-confirmed from apextraderfunding.com, 2026-06-02):
#   - Intraday Trail -> NO daily loss limit; the only kill is the trailing-DD floor.
#   - EOD Trail      -> a real, fixed daily-loss limit (50K = $1,000).
#
# `APEX_V4_ACCOUNTS` above is the INTRADAY source of truth and MUST stay
# daily_loss_limit == 0 (enforced by engine/tests/test_config_contract.py — the
# #397/#398 false-blow guard). The EOD daily-loss limit is a SEPARATE, size-keyed
# per-session stop that the EOD scoring path layers on top. It is NOT an absolute
# account floor and is never consumed by scripts/update_prop_farm_balances.py as a
# blow trigger (#398 removed that path — auto-blow keys on the trailing-DD floor
# exclusively), so carrying a non-zero EOD DLL here cannot re-introduce the
# #397/#398 false-blow.
#
# Current values are published by Apex for every supported EOD evaluation size.
# PA daily-loss limits then move with the explicit scaling tiers in
# ``canonical_apex_pa_lifecycle_contract``. Keep unknown sizes fail-visible in
# ``apex_daily_loss_limit`` rather than borrowing a nearby account's value.
APEX_EOD_DAILY_LOSS_LIMIT = {
    25000: 500.0,
    50000: 1000.0,
    100000: 1500.0,
    150000: 2000.0,
}

# The current Apex evaluation product grants 30 calendar days, including the
# session on which the simulated account starts.  Keep this separate from the
# lookback used to choose representative starts.
APEX_EVAL_ACCESS_DAYS = 30
APEX_SIMULATION_CONTRACT_VERSION = "apex-simulation-v3-declared-equity-path"
APEX_EOD_PA_RULE_VERSION = "apex-eod-pa-25k-150k-verified-2026-09-14-v1"


def canonical_apex_pa_lifecycle_contract(
    account_config: ApexAccountConfig,
    strategy_contracts: float = 1.0,
) -> tuple[Optional[PALifecycleContract], Optional[str]]:
    """Return the verified current Apex EOD PA cash contract used by discovery.

    Intraday and legacy products remain unsupported rather than inheriting rules
    from a nearby EOD product.  The source identity is deliberately literal so a
    rules change forces an explicit version/epoch change.
    """
    size = int(account_config.account_size)
    if size not in {25000, 50000, 100000, 150000} or account_config.drawdown_type != "eod":
        return None, (
            "corrected Apex cash lifecycle supports only current 25K/50K/100K/150K "
            "EOD-trailing PA products"
        )
    product_rules = {
        25000: {
            "qualifying_profit": 100.0,
            "caps": (1000.0,) * 6,
            "tiers": ((25000.0, 1.0, 500.0), (26000.0, 2.0, 500.0),
                      (27000.0, 2.0, 1250.0)),
        },
        50000: {
            "qualifying_profit": 250.0,
            "caps": (1500.0, 1500.0, 2000.0, 2500.0, 2500.0, 3000.0),
            "tiers": ((50000.0, 2.0, 1000.0), (51500.0, 3.0, 1000.0),
                      (53000.0, 4.0, 2000.0), (56000.0, 4.0, 3000.0)),
        },
        100000: {
            "qualifying_profit": 300.0,
            "caps": (2000.0, 2500.0, 2500.0, 3000.0, 4000.0, 4000.0),
            "tiers": ((100000.0, 3.0, 1750.0), (102000.0, 4.0, 1750.0),
                      (103000.0, 5.0, 1750.0), (105000.0, 6.0, 2500.0),
                      (110000.0, 6.0, 3500.0)),
        },
        150000: {
            "qualifying_profit": 350.0,
            "caps": (2500.0, 3000.0, 3000.0, 3000.0, 4000.0, 5000.0),
            "tiers": ((150000.0, 4.0, 2500.0), (152000.0, 5.0, 2500.0),
                      (153000.0, 7.0, 2500.0), (155000.0, 10.0, 3000.0),
                      (160000.0, 10.0, 4000.0)),
        },
    }[size]
    effective_contracts = max(float(strategy_contracts), 0.1)
    maximum_ratio = min(1.0, account_config.pa_max_contracts / effective_contracts)
    starting_ratio = min(
        maximum_ratio,
        account_config.pa_scaling_start_contracts / effective_contracts,
    )
    # Current EOD PA rules distinguish the safety-net balance from the minimum
    # request balance: the latter is safety net + the $500 minimum payout.
    safety_net = float(size + account_config.trailing_drawdown + 100.0)
    locked_floor = float(size + 100.0)
    scaling_tiers = tuple(
        ScalingTier(balance, min(maximum_ratio, contracts / effective_contracts), dll)
        for balance, contracts, dll in product_rules["tiers"]
    )
    contract = PALifecycleContract(
        firm="apex",
        product="performance-account",
        plan=f"{size // 1000}k-eod-trailing",
        account_size=float(size),
        phase="funded",
        drawdown_mode="eod",
        trailing_distance=float(account_config.trailing_drawdown),
        daily_loss_limit=float(account_config.daily_loss_limit),
        maximum_contract_ratio=maximum_ratio,
        starting_contract_ratio=starting_ratio,
        scaling_trigger_balance=None,
        lock_trigger_balance=safety_net,
        locked_floor_balance=locked_floor,
        post_payout_floor_balance=locked_floor,
        payout=PayoutRule(
            qualifying_days=5,
            minimum_qualifying_profit=product_rules["qualifying_profit"],
            consistency_threshold=0.50,
            consistency_equality="blocked",
            minimum_gross=500.0,
            reserve_balance=safety_net,
            ordinal_caps=product_rules["caps"],
            cap_after_schedule=None,
            split_tiers=(SplitTier(None, 1.0),),
            request_fraction=1.0,
            request_basis="available_above_reserve",
            request_cadence_days=7,
            settlement_delay_days=11,
            debit_timing="request",
            maximum_payouts=6,
        ),
        rule_version=APEX_EOD_PA_RULE_VERSION,
        effective_date="2026-03-01",
        session_calendar_id=account_config.session_calendar_id,
        scaling_tiers=scaling_tiers,
        inactivity_window_days=30,
        inactivity_required_profit_days=2,
        inactivity_min_day_profit=50.0,
        evidence=(
            "https://apextraderfunding.com/help-center/eod-trailing-drawdown-accounts/eod-payouts/",
            "https://apextraderfunding.com/help-center/eod-trailing-drawdown-accounts/eod-drawdown-explained/",
            "https://apextraderfunding.com/help-center/additional-helpful-items/scaling-levels-pa-explained/",
            "https://apextraderfunding.com/help-center/billing/inactivity-policy-on-performance-accounts-pa/",
            "11-day settlement is the conservative end of the documented 5-11 day range",
        ),
    )
    contract.validate()
    return contract, None


def apex_simulation_contract(account_config: ApexAccountConfig) -> dict:
    """Return versioned simulation metadata without conflating rule concepts."""
    return {
        "simulation_contract_version": APEX_SIMULATION_CONTRACT_VERSION,
        "session_calendar": trading_session_contract(account_config.session_calendar_id),
        "entry_window": apex_entry_window_contract(),
        "evaluation_expiry": {
            "version": "apex-eval-expiry-v1",
            "days": APEX_EVAL_ACCESS_DAYS,
            "counting": "calendar_days_inclusive",
        },
        "payout_qualifying_rule": {
            "version": "apex-pa-qualifying-day-v1",
            "days": int(account_config.payout_qualifying_days),
            "identity": "trading_session_id",
            "minimum_profit": float(account_config.payout_min_day_profit),
        },
        # Keep the scalar fields for consumers written before the nested
        # contract was introduced.
        "eval_expiry_days": APEX_EVAL_ACCESS_DAYS,
        "payout_qualifying_days": int(account_config.payout_qualifying_days),
        "payout_day_identity": "trading_session_id",
    }


def apex_daily_loss_limit(account_size: int, drawdown_type: str) -> float:
    """Resolve the Apex daily-loss limit for an account size + trail type (#455).

    Single source of truth for the Apex EOD-Trail DLL. The intraday product has
    no DLL (returns 0.0); the EOD-Trail product has a real, size-keyed DLL that
    the EOD scoring path enforces as a per-session stop.

    Raises for a size not present in APEX_EOD_DAILY_LOSS_LIMIT. Missing a real
    daily stop is incomplete money-path evidence and must never degrade to a
    no-DLL simulation.
    """
    if drawdown_type != "eod":
        return 0.0
    dll = APEX_EOD_DAILY_LOSS_LIMIT.get(account_size)
    if dll is None:
        raise ValueError(
            "no confirmed Apex EOD daily-loss limit for "
            f"account_size={account_size}; refusing to score"
        )
        return 0.0
    return float(dll)


@njit(cache=True)
def run_eval_sim_batch(
    profits,
    dates,
    mae,
    start_indices,
    start_balance,
    target_profit,
    trailing_dist,
    drawdown_type,
    daily_loss_limit,
    transaction_costs=None,
    follow_up_days=APEX_EVAL_ACCESS_DAYS,
):
    """Run batched Apex 4.0 eval simulations.

    ``profits`` are terminal net P&L. ``mae`` is the gross price excursion and
    ``transaction_costs`` is the known, non-negative full round-trip cost already
    deducted from each matching terminal P&L. EOD DLL liquidation evaluates the
    cost-adjusted adverse equity as ``-(mae + transaction_cost)`` and chooses the
    worse of that value and terminal net P&L, so a terminal loss is never charged
    twice. Arrays must have identical trade ordering and length.

    EOD evaluation with a positive DLL fails closed when transaction costs are
    absent, malformed, or non-finite; an old Profit/MAE array cannot establish
    whether gross MAE includes costs. A deliberately zero-cost array is supported
    only by supplying an explicit zero-valued ``transaction_costs`` array. Intraday
    evaluation does not consume this metadata because its DLL invariant is zero.
    The aggregate inputs still do not represent chronological equity or fills.
    """
    n_starts = len(start_indices)
    n_trades = len(profits)

    successes = np.zeros(n_starts, dtype=np.float64)
    durations = np.zeros(n_starts, dtype=np.float64)
    total_profits = np.zeros(n_starts, dtype=np.float64)

    if transaction_costs is None:
        transaction_costs = np.empty(0, dtype=np.float64)
    costs_available = len(transaction_costs) == n_trades

    for simulation_index in range(n_starts):
        start_idx = start_indices[simulation_index]

        if start_idx >= n_trades:
            continue
        if drawdown_type == 1 and daily_loss_limit > 0 and not costs_available:
            continue

        current_balance = start_balance
        max_balance = start_balance
        threshold = start_balance - trailing_dist
        start_date = dates[start_idx]
        session_date = dates[start_idx]
        session_pnl = 0.0
        session_paused = False

        for trade_index in range(start_idx, n_trades):
            pnl = profits[trade_index]
            trade_date = dates[trade_index]
            if follow_up_days > 0 and trade_date - start_date + 1 > follow_up_days:
                durations[simulation_index] = float(follow_up_days)
                total_profits[simulation_index] = current_balance - start_balance
                break
            adverse_excursion = mae[trade_index]

            if trade_date != session_date:
                if drawdown_type == 1 and current_balance > max_balance:
                    max_balance = current_balance
                    new_threshold = max_balance - trailing_dist
                    if new_threshold > threshold:
                        threshold = new_threshold
                session_date = trade_date
                session_pnl = 0.0
                session_paused = False

            if drawdown_type == 1 and daily_loss_limit > 0 and session_paused:
                continue

            if drawdown_type == 0:
                if (current_balance - adverse_excursion) <= threshold:
                    total_profits[simulation_index] = (
                        current_balance - adverse_excursion - start_balance
                    )
                    durations[simulation_index] = float(trade_date - start_date + 1)
                    break

            if drawdown_type == 1 and daily_loss_limit > 0:
                transaction_cost = transaction_costs[trade_index]
                if not np.isfinite(transaction_cost) or transaction_cost < 0.0:
                    break
                liquidation_pnl = -(adverse_excursion + transaction_cost)
                if pnl < liquidation_pnl:
                    liquidation_pnl = pnl

                if session_pnl + liquidation_pnl <= -daily_loss_limit:
                    current_balance += liquidation_pnl
                    session_pnl += liquidation_pnl
                    session_paused = True
                else:
                    current_balance += pnl
                    session_pnl += pnl
            else:
                current_balance += pnl

            if drawdown_type == 0:
                if current_balance <= threshold:
                    total_profits[simulation_index] = current_balance - start_balance
                    durations[simulation_index] = float(trade_date - start_date + 1)
                    break
                if current_balance > max_balance:
                    max_balance = current_balance
                    new_threshold = max_balance - trailing_dist
                    if new_threshold > threshold:
                        threshold = new_threshold

            if drawdown_type == 1 and current_balance <= threshold:
                total_profits[simulation_index] = current_balance - start_balance
                durations[simulation_index] = float(trade_date - start_date + 1)
                break

            profit_so_far = current_balance - start_balance
            if profit_so_far >= target_profit:
                durations[simulation_index] = float(trade_date - start_date + 1)
                total_profits[simulation_index] = profit_so_far
                successes[simulation_index] = 1.0
                break
        else:
            total_profits[simulation_index] = current_balance - start_balance
            if n_trades > 0:
                durations[simulation_index] = float(dates[n_trades - 1] - start_date + 1)

    return successes, durations, total_profits


@njit(cache=True)
def run_pa_sim_batch(
    profits,
    dates,
    mae,
    start_indices,
    start_balance,
    trailing_dist,
    safety_net_floor,
    max_contracts_ratio,       # pa_max / strategy_contracts (scaling factor for PnL)
    scaling_start_ratio,       # pa_scaling_start / strategy_contracts
    consistency_threshold,     # 0.50
    payout_qualifying_days,    # 5
    payout_min_day_profit,     # 250.0
    drawdown_type,             # 0 = intraday, 1 = eod
    daily_loss_limit,
    follow_up_days=90,
):
    """
    Apex 4.0 PA sustainability simulation (batched).

    Returns per simulation:
    - survived: 1.0 if did not breach drawdown or safety net
    - payout_cycles: number of payout cycles completed
    - total_extracted: total $ withdrawn
    - consistency_violations: count of violations
    """
    n_starts = len(start_indices)
    n_trades = len(profits)

    survived = np.zeros(n_starts, dtype=np.float64)
    payout_cycles = np.zeros(n_starts, dtype=np.float64)
    total_extracted = np.zeros(n_starts, dtype=np.float64)
    consistency_violations = np.zeros(n_starts, dtype=np.float64)

    for s in range(n_starts):
        start_idx = start_indices[s]

        if start_idx >= n_trades:
            continue

        current_balance = start_balance
        max_balance = start_balance
        threshold = start_balance - trailing_dist
        start_date = dates[start_idx]

        # Scaling state
        at_full_contracts = False  # Start at scaling_start level
        contract_ratio = scaling_start_ratio  # PnL scaling factor

        # Payout cycle tracking
        cycle_profit = 0.0
        cycle_qualifying_days = 0
        cycle_day_profits = np.zeros(500)
        cycle_day_count = 0

        # Session tracking
        session_date = dates[start_idx]
        session_pnl = 0.0
        session_loss = 0.0

        sim_failed = False

        for i in range(start_idx, n_trades):
            pnl_raw = profits[i]
            d = dates[i]
            if follow_up_days > 0 and d - start_date + 1 > follow_up_days:
                break
            m_raw = mae[i]

            # Scale PnL by current contract ratio
            pnl = pnl_raw * contract_ratio
            m = m_raw * contract_ratio

            # Session boundary
            if d != session_date:
                # End of previous session — record daily P&L
                if cycle_day_count < 500:
                    cycle_day_profits[cycle_day_count] = session_pnl
                    cycle_day_count += 1

                # Check qualifying day
                if session_pnl >= payout_min_day_profit:
                    cycle_qualifying_days += 1

                # Accumulate cycle profit
                cycle_profit += session_pnl

                # EOD: update threshold at session boundary
                if drawdown_type == 1:
                    if current_balance > max_balance:
                        max_balance = current_balance
                        new_threshold = max_balance - trailing_dist
                        if new_threshold > threshold:
                            threshold = new_threshold

                # Check payout cycle completion
                if cycle_qualifying_days >= payout_qualifying_days and cycle_profit > 0:
                    # Check consistency: no single day > threshold of total
                    max_day_pnl = -1e10
                    for j in range(cycle_day_count):
                        if cycle_day_profits[j] > max_day_pnl:
                            max_day_pnl = cycle_day_profits[j]

                    if max_day_pnl <= cycle_profit * consistency_threshold:
                        # Payout cycle complete
                        payout_cycles[s] += 1.0
                        # Historical proxy retained byte-for-byte for score replay.
                        # It does not conserve account equity; new economic evidence
                        # must use the versioned cash-lifecycle implementation.
                        total_extracted[s] += cycle_profit * 0.5
                        # Reset cycle
                        cycle_profit = 0.0
                        cycle_qualifying_days = 0
                        cycle_day_count = 0
                    else:
                        consistency_violations[s] += 1.0
                        # Keep accumulating, the violation day dilutes over time

                # Check contract scaling unlock
                if not at_full_contracts:
                    unlock_threshold = start_balance + trailing_dist + 100.0
                    if current_balance >= unlock_threshold:
                        at_full_contracts = True
                        contract_ratio = max_contracts_ratio

                # Reset session
                session_date = d
                session_pnl = 0.0
                session_loss = 0.0

            # EOD mode: DLL check
            if drawdown_type == 1 and daily_loss_limit > 0:
                if session_loss >= daily_loss_limit:
                    continue  # Paused for session

            # Intraday: MAE check
            if drawdown_type == 0:
                if (current_balance - m) < threshold:
                    sim_failed = True
                    break

            # Apply trade
            current_balance += pnl
            session_pnl += pnl
            if pnl < 0:
                session_loss += abs(pnl)

            # Safety net check (permanent floor)
            if current_balance < safety_net_floor:
                sim_failed = True
                break

            # Post-trade drawdown check
            if current_balance < threshold:
                sim_failed = True
                break

            # Intraday: update threshold
            if drawdown_type == 0:
                if current_balance > max_balance:
                    max_balance = current_balance
                    new_threshold = max_balance - trailing_dist
                    if new_threshold > threshold:
                        threshold = new_threshold

        if not sim_failed:
            survived[s] = 1.0

    return survived, payout_cycles, total_extracted, consistency_violations


def calculate_market_edge(
    trades_df: pd.DataFrame,
    evaluated_bars: Optional[pd.DataFrame] = None,
    capital_denominator: float = DEFAULT_CAPITAL_DENOMINATOR,
    session_metrics: Optional[dict] = None,
    *,
    evaluated_session_labels: Optional[list[str]] = None,
    session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> dict:
    """Calculate market-edge metrics by recomputing the canonical session sample."""
    canonical = calculate_session_metrics(
        trades_df,
        evaluated_bars=evaluated_bars,
        capital_denominator=capital_denominator,
        evaluated_session_labels=evaluated_session_labels,
        session_calendar_id=session_calendar_id,
    )
    if trades_df is None or trades_df.empty or "Profit" not in trades_df.columns:
        return {
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "max_drawdown_pct": 0.0,
            "profit_factor": 0.0,
            "trades_per_day": 0.0,
            "session_metrics": canonical,
            "metric_contract": metric_contract(session_calendar_id),
        }

    profits = pd.to_numeric(trades_df["Profit"], errors="coerce").to_numpy(dtype=float)
    if not np.all(np.isfinite(profits)):
        return {
            "sharpe": 0.0, "sortino": 0.0, "max_drawdown": 0.0,
            "max_drawdown_pct": 0.0, "profit_factor": 0.0, "trades_per_day": 0.0,
            "session_metrics": canonical, "metric_contract": metric_contract(session_calendar_id),
        }
    wins = profits[profits > 0].sum()
    losses = abs(profits[profits < 0].sum())
    profit_factor = wins / losses if losses > 0 else (10.0 if wins > 0 else 0.0)
    trading_sessions = max(1, int(canonical.get("observation_count", 0)))

    return {
        "sharpe": float(canonical["sharpe"]),
        "sortino": float(canonical["sortino"]),
        "max_drawdown": float(canonical["max_drawdown"]),
        "max_drawdown_pct": float(canonical["max_drawdown_pct"]),
        "profit_factor": float(min(profit_factor, 10.0)),
        "trades_per_day": float(len(profits) / trading_sessions),
        "session_metrics": canonical,
        "metric_contract": metric_contract(session_calendar_id),
    }


def calculate_v5_score(market_edge: dict, eval_result: dict, pa_result: dict) -> float:
    """
    Ralph 5.0 composite score (legacy, kept for backward compatibility).
    V5.1 uses score_for_eval() and score_for_pa() instead.
    """
    # Market edge score (0-100)
    sharpe = market_edge.get("sharpe", 0)
    sortino = market_edge.get("sortino", 0)
    pf = market_edge.get("profit_factor", 0)

    edge_score = min(100, max(0, sharpe * 40))
    edge_score += min(10, max(0, (sortino - sharpe) * 10))
    edge_score += min(10, max(0, (pf - 1.5) * 10))
    edge_score = min(100, edge_score)

    pa_score = pa_result.get("pa_score", 0)
    eval_pass_rate = eval_result.get("pass_rate_90d", 0)
    eval_score = eval_pass_rate * 100

    raw_score = (edge_score * 0.60) + (pa_score * 0.30) + (eval_score * 0.10)
    apex_filter = 1.0 if eval_result.get("passes_eval", False) else 0.0

    return raw_score * apex_filter


def score_for_eval(eval_result: dict, market_edge: dict) -> float:
    """
    V5.1 Eval mode scoring (0-100).

    Components:
    - pass_rate_90d × 80 (reliability, 0-80)
    - speed_bonus (0-20): faster pass = higher score

    Returns 0 if strategy can't pass eval at all.
    """
    pass_rate = eval_result.get("pass_rate_90d", 0)
    if pass_rate <= 0:
        return 0.0

    # Base: reliability (0-80)
    base_score = pass_rate * 80

    # Speed bonus: avg_days <= 5 = full 20 points, >= 30 = 0 points
    avg_days = eval_result.get("avg_days_to_pass", 30)
    speed_bonus = max(0.0, 20.0 * (1.0 - avg_days / 30.0))

    return min(100.0, base_score + speed_bonus)


def score_for_pa(pa_result: dict) -> float:
    """
    Score a PA result using its explicitly identified metric contract.

    Versioned lifecycle results use unconditional mean net received cash.  The
    legacy four-key proxy remains available only so #1899 can migrate persisted
    producers without mixing epochs; callers cannot accidentally combine the
    two because the lifecycle key takes precedence and is validated strictly.

    Score = survival_rate × avg_total_extracted
            × consistency_factor × cycle_factor

    - consistency_factor = (1 - consistency_violation_rate)^2
      Penalizes strategies whose simulated daily-P&L distribution trips the
      firm's max-day/total-profit consistency rule. violation_rate is computed
      by the PA sim per payout-cycle attempt under the FIRM's
      pa_consistency_threshold (bulenox 0.40 ≠ apex 0.50), so this term is
      firm-parameterized via the sim inputs. Squared: violating on half the
      cycle attempts costs 75% of the score.
    - cycle_factor = avg_payout_cycles / (avg_payout_cycles + 1)
      N smaller completed payout cycles beat one large unwithdrawable
      balance: at equal extraction, more cycles always scores higher.

    Still dollar-scaled (both factors ≤ 1), so downstream dollar thresholds
    (settings.ralph_min_pa_extraction_ev) keep their semantics — the score is
    now "consistency-adjusted extraction EV".

    Keys are accessed strictly: a caller passing a stripped dict (the pre-#405
    bug) must fail loudly with KeyError, not silently score with the old formula.
    """
    if "mean_net_cash" in pa_result:
        from src.core.pa_lifecycle import economic_score

        return economic_score(pa_result)

    survival_rate = pa_result["survival_rate_90d"]
    avg_extracted = pa_result["avg_total_extracted"]
    avg_cycles = pa_result["avg_payout_cycles"]
    violation_rate = pa_result["consistency_violation_rate"]

    consistency_factor = (1.0 - violation_rate) ** 2
    cycle_factor = avg_cycles / (avg_cycles + 1.0)

    return survival_rate * avg_extracted * consistency_factor * cycle_factor


EQUITY_PATH_METRICS_VERSION = "equity-path-declared-ambiguity-policy-v2"
LEGACY_PA_PROXY_VERSION = "pa-legacy-proxy-v1"
EQUITY_PATH_FLOAT_TOLERANCE = 1e-9
FLOAT64_MAXIMUM = np.finfo(np.float64).max


def _unsupported_pa_cash_metrics(reason: str) -> dict:
    """Typed fail-closed cash result for callers without a product contract."""
    return {
        "result_version": "pa-cash-result-v1",
        "lifecycle_version": "pa-cash-lifecycle-v1",
        "rule_version": "unknown",
        "withdrawal_policy_version": "earliest-valid-maximum-v1",
        "supported": False,
        "complete_count": 0,
        "censored_or_unsupported_count": 0,
        "unsupported_reason": reason,
    }


def _finite_float64_array(values: np.ndarray) -> Optional[np.ndarray]:
    try:
        with np.errstate(over="ignore", invalid="ignore"):
            normalized_values = values.astype(np.float64, copy=False)
    except (TypeError, ValueError, OverflowError):
        return None
    if not np.all(np.isfinite(normalized_values)):
        return None
    return normalized_values


def _path_matches_declared_trade(path: np.ndarray, profit: float, mae: float, cost: float) -> bool:
    # The first mark includes both the full round-trip cost and adverse entry
    # impact.  Requiring exactly -cost rejects every non-zero-slippage path.
    # Positive initial equity would be impossible under the supported adverse
    # entry model and remains fail-closed.
    if (
        path[0] > -cost + EQUITY_PATH_FLOAT_TOLERANCE
        or path[0] < -(mae + cost) - EQUITY_PATH_FLOAT_TOLERANCE
    ):
        return False
    if not np.isclose(path[-1], profit, rtol=0.0, atol=EQUITY_PATH_FLOAT_TOLERANCE):
        return False
    if mae > FLOAT64_MAXIMUM - cost:
        return False
    # The declared minimum can differ from the scaled trade arithmetic by a
    # few float64 ulps.  Apply the same absolute tolerance used for the path
    # endpoints; do not widen this boundary relative to the trade size.
    return bool(np.min(path) <= -(mae + cost) + EQUITY_PATH_FLOAT_TOLERANCE)


def _session_date_ordinals(
    close_times: pd.Series,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> np.ndarray:
    """Backward-compatible alias for the shared session-ID contract."""
    return trading_session_ordinals(close_times, calendar_id=calendar_id)


def _equity_paths_for_simulation(
    trades_df: pd.DataFrame,
    expected_contract: Optional[Mapping[str, str]] = None,
) -> tuple[np.ndarray, np.ndarray, bool]:
    """Validate and flatten exact net-equity paths by trade row.

    Version 2 paths may retain ``EquityPathAmbiguous=True`` to record that a
    bar touched both stop and target.  They are accepted only when the caller
    supplies the exact backtester fill identity and the artifact declares the
    supported conservative ``stop_first`` resolution.  Metadata without that
    independent expected contract is deliberately insufficient.
    """
    empty_values = np.empty(0, dtype=np.float64)
    empty_offsets = np.empty(0, dtype=np.int64)
    required_columns = {
        "EquityPath", "EquityPathVersion", "EquityPathAmbiguous", "Profit",
        "MAE", "TransactionCost",
    }
    if not isinstance(trades_df, pd.DataFrame) or trades_df.empty or not required_columns.issubset(trades_df.columns):
        return empty_values, empty_offsets, False
    raw_profits = trades_df["Profit"].to_numpy()
    raw_maes = trades_df["MAE"].to_numpy()
    raw_costs = trades_df["TransactionCost"].to_numpy()
    if any(not _is_real_numeric_array(values) for values in (raw_profits, raw_maes, raw_costs)):
        return empty_values, empty_offsets, False
    profits = _finite_float64_array(raw_profits)
    maes = _finite_float64_array(raw_maes)
    costs = _finite_float64_array(raw_costs)
    if profits is None or maes is None or costs is None:
        return empty_values, empty_offsets, False
    if np.any(maes < 0.0) or np.any(costs < 0.0):
        return empty_values, empty_offsets, False
    v2_metadata = {
        "EquityPathAmbiguityPolicy", "FillModelVersion", "FillModelHash",
        "ExecutionAssumptionsHash",
    }
    expected_keys = {
        "ambiguity_policy", "fill_model_version", "fill_model_hash",
        "execution_assumptions_hash",
    }
    if expected_contract is not None and not isinstance(expected_contract, Mapping):
        return empty_values, empty_offsets, False
    path_versions: set[int] = set()
    for row_index, (version, ambiguous) in enumerate(zip(
        trades_df["EquityPathVersion"], trades_df["EquityPathAmbiguous"]
    )):
        if isinstance(version, (bool, np.bool_)) or not isinstance(version, (int, float, np.integer, np.floating)):
            return empty_values, empty_offsets, False
        if not np.isfinite(version) or int(version) != version or int(version) not in (1, 2):
            return empty_values, empty_offsets, False
        path_versions.add(int(version))
        if len(path_versions) != 1:
            return empty_values, empty_offsets, False
        if not isinstance(ambiguous, (bool, np.bool_)):
            return empty_values, empty_offsets, False
        if version == 1:
            # Historical v1 did not carry an ordering policy.  It is usable
            # only when the source bar was unambiguous and entry impact was
            # exactly zero, matching the old validated contract.
            if bool(ambiguous):
                return empty_values, empty_offsets, False
            continue
        if not v2_metadata.issubset(trades_df.columns):
            return empty_values, empty_offsets, False
        if expected_contract is None or not expected_keys.issubset(expected_contract):
            return empty_values, empty_offsets, False
        intrabar_order = trades_df["EquityPathAmbiguityPolicy"].iloc[row_index]
        fill_version = trades_df["FillModelVersion"].iloc[row_index]
        fill_hash = trades_df["FillModelHash"].iloc[row_index]
        execution_hash = trades_df["ExecutionAssumptionsHash"].iloc[row_index]
        source_execution_hash = (
            trades_df["SourceExecutionAssumptionsHash"].iloc[row_index]
            if "SourceExecutionAssumptionsHash" in trades_df.columns
            else execution_hash
        )
        if (
            intrabar_order != "stop_first"
            or intrabar_order != expected_contract["ambiguity_policy"]
            or fill_version != expected_contract["fill_model_version"]
            or fill_hash != expected_contract["fill_model_hash"]
            or source_execution_hash != expected_contract["execution_assumptions_hash"]
        ):
            return empty_values, empty_offsets, False
        if not isinstance(fill_version, str) or not fill_version.strip():
            return empty_values, empty_offsets, False
        if any(
            not isinstance(value, str)
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
            for value in (fill_hash, execution_hash, source_execution_hash)
        ):
            return empty_values, empty_offsets, False
    flattened_values: list[float] = []
    offsets = np.zeros(len(trades_df) + 1, dtype=np.int64)
    for row_index, path in enumerate(trades_df["EquityPath"]):
        if isinstance(path, (str, bytes)):
            return empty_values, empty_offsets, False
        try:
            raw_path = np.asarray(path)
        except (TypeError, ValueError):
            return empty_values, empty_offsets, False
        if raw_path.ndim != 1 or len(raw_path) == 0 or raw_path.dtype.kind not in "fiu":
            return empty_values, empty_offsets, False
        numeric_path = _finite_float64_array(raw_path)
        if int(trades_df["EquityPathVersion"].iloc[row_index]) == 1 and not np.isclose(
            numeric_path[0] if numeric_path is not None else np.nan,
            -costs[row_index], rtol=0.0, atol=EQUITY_PATH_FLOAT_TOLERANCE,
        ):
            return empty_values, empty_offsets, False
        if numeric_path is None or not _path_matches_declared_trade(
            numeric_path, profits[row_index], maes[row_index], costs[row_index]
        ):
            return empty_values, empty_offsets, False
        flattened_values.extend(numeric_path.tolist())
        offsets[row_index + 1] = len(flattened_values)
    return np.asarray(flattened_values, dtype=np.float64), offsets, True


@njit(cache=True)
def _run_equity_path_eval_kernel(
    profits, dates, mae, start_indices, start_balance, target_profit,
    trailing_dist, drawdown_type, daily_loss_limit, transaction_costs,
    path_values, path_offsets, follow_up_days=0,
):
    n_starts = len(start_indices)
    successes = np.zeros(n_starts, dtype=np.float64)
    durations = np.zeros(n_starts, dtype=np.float64)
    total_profits = np.zeros(n_starts, dtype=np.float64)
    n_trades = len(profits)
    valid_paths = len(path_offsets) == n_trades + 1 and len(path_offsets) > 0
    valid_costs = len(transaction_costs) == n_trades
    if valid_paths:
        if path_offsets[0] != 0 or path_offsets[n_trades] != len(path_values):
            valid_paths = False
        for trade_index in range(n_trades):
            path_start = path_offsets[trade_index]
            path_end = path_offsets[trade_index + 1]
            if path_start < 0 or path_end <= path_start or path_end > len(path_values):
                valid_paths = False
            else:
                if not np.isfinite(path_values[path_end - 1]) or abs(path_values[path_end - 1] - profits[trade_index]) > 1e-9:
                    valid_paths = False
                for path_index in range(path_start, path_end):
                    if not np.isfinite(path_values[path_index]):
                        valid_paths = False
            if not np.isfinite(profits[trade_index]) or not np.isfinite(mae[trade_index]) or mae[trade_index] < 0.0:
                valid_paths = False
    for simulation_index in range(n_starts):
        start_index = start_indices[simulation_index]
        if start_index < 0 or start_index >= n_trades or not valid_paths:
            continue
        if drawdown_type == 1 and daily_loss_limit > 0.0 and not valid_costs:
            continue
        current_balance = start_balance
        max_balance = start_balance
        threshold = start_balance - trailing_dist
        start_date = dates[start_index]
        session_date = dates[start_index]
        session_pnl = 0.0
        session_paused = False
        failed = False
        for trade_index in range(start_index, n_trades):
            trade_date = dates[trade_index]
            if follow_up_days > 0 and trade_date - start_date + 1 > follow_up_days:
                durations[simulation_index] = float(follow_up_days)
                total_profits[simulation_index] = current_balance - start_balance
                break
            if trade_date != session_date:
                if drawdown_type == 1 and current_balance > max_balance:
                    max_balance = current_balance
                    threshold = max(threshold, max_balance - trailing_dist)
                session_date = trade_date
                session_pnl = 0.0
                session_paused = False
            if drawdown_type == 1 and daily_loss_limit > 0.0 and session_paused:
                continue
            path_start = path_offsets[trade_index]
            path_end = path_offsets[trade_index + 1]
            liquidated = False
            for path_index in range(path_start, path_end):
                path_pnl = path_values[path_index]
                equity = current_balance + path_pnl
                if equity <= threshold:
                    total_profits[simulation_index] = equity - start_balance
                    durations[simulation_index] = float(trade_date - start_date + 1)
                    failed = True
                    break
                if drawdown_type == 1 and daily_loss_limit > 0.0:
                    if session_pnl + path_pnl <= -daily_loss_limit:
                        current_balance += path_pnl
                        session_pnl += path_pnl
                        session_paused = True
                        liquidated = True
                        break
                if drawdown_type == 0 and equity > max_balance:
                    max_balance = equity
                    threshold = max(threshold, max_balance - trailing_dist)
            if failed:
                break
            if liquidated:
                continue
            pnl = profits[trade_index]
            current_balance += pnl
            session_pnl += pnl
            if current_balance <= threshold:
                total_profits[simulation_index] = current_balance - start_balance
                durations[simulation_index] = float(trade_date - start_date + 1)
                failed = True
                break
            profit_so_far = current_balance - start_balance
            if profit_so_far >= target_profit:
                successes[simulation_index] = 1.0
                durations[simulation_index] = float(trade_date - start_date + 1)
                total_profits[simulation_index] = profit_so_far
                break
        else:
            total_profits[simulation_index] = current_balance - start_balance
            durations[simulation_index] = float(dates[n_trades - 1] - start_date + 1)
    return successes, durations, total_profits


def _invalid_path_result(start_indices) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    count = len(start_indices) if isinstance(start_indices, np.ndarray) and start_indices.ndim == 1 else 0
    return np.zeros(count), np.zeros(count), np.zeros(count)


def _is_finite_real_scalar(value) -> bool:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
        return False
    try:
        with np.errstate(over="ignore", invalid="ignore"):
            normalized_value = np.float64(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(np.isfinite(normalized_value))


def _is_real_numeric_array(array) -> bool:
    return isinstance(array, np.ndarray) and array.ndim == 1 and array.dtype.kind in "fiu"


def _is_integer_array(array) -> bool:
    return isinstance(array, np.ndarray) and array.ndim == 1 and array.dtype.kind in "iu"


def _fits_int64(array) -> bool:
    return array.dtype.kind != "u" or bool(np.all(array <= np.iinfo(np.int64).max))


def _validated_path_arrays(profits, dates, mae, start_indices, start_balance, target_profit, trailing_dist, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets) -> bool:
    real_arrays = (profits, mae, transaction_costs, path_values)
    integer_arrays = (dates, start_indices, path_offsets)
    if any(not _is_real_numeric_array(array) for array in real_arrays) or any(not _is_integer_array(array) for array in integer_arrays) or any(not _fits_int64(array) for array in integer_arrays):
        return False
    if isinstance(drawdown_type, (bool, np.bool_)) or not isinstance(drawdown_type, (int, np.integer)) or drawdown_type not in (0, 1):
        return False
    numeric_inputs = (start_balance, target_profit, trailing_dist, daily_loss_limit)
    if any(not _is_finite_real_scalar(value) for value in numeric_inputs):
        return False
    if start_balance <= 0.0 or target_profit <= 0.0 or trailing_dist <= 0.0 or daily_loss_limit < 0.0:
        return False
    trade_count = len(profits)
    if trade_count == 0 or len(dates) != trade_count or len(mae) != trade_count or len(transaction_costs) != trade_count or len(path_offsets) != trade_count + 1 or len(start_indices) == 0:
        return False
    normalized_profits = _finite_float64_array(profits)
    normalized_mae = _finite_float64_array(mae)
    normalized_costs = _finite_float64_array(transaction_costs)
    normalized_path_values = _finite_float64_array(path_values)
    if normalized_profits is None or normalized_mae is None or normalized_costs is None or normalized_path_values is None:
        return False
    if np.any(normalized_mae < 0.0) or np.any(normalized_costs < 0.0):
        return False
    if int(dates[0]) <= 0:
        return False
    for index in range(1, trade_count):
        if int(dates[index]) <= 0 or int(dates[index]) < int(dates[index - 1]):
            return False
    for index in range(len(start_indices)):
        start_index = int(start_indices[index])
        if start_index < 0 or start_index >= trade_count:
            return False
        if index > 0 and start_index < int(start_indices[index - 1]):
            return False
    if int(path_offsets[0]) != 0 or int(path_offsets[-1]) != len(path_values):
        return False
    for trade_index in range(trade_count):
        path_start = int(path_offsets[trade_index])
        path_end = int(path_offsets[trade_index + 1])
        if path_start < 0 or path_end <= path_start or path_end > len(path_values):
            return False
        if not _path_matches_declared_trade(
            normalized_path_values[path_start:path_end],
            normalized_profits[trade_index],
            normalized_mae[trade_index],
            normalized_costs[trade_index],
        ):
            return False
    return True


def _validated_pa_parameters(safety_net_floor, max_contracts_ratio, scaling_start_ratio, consistency_threshold, payout_qualifying_days, payout_min_day_profit) -> bool:
    values = (safety_net_floor, max_contracts_ratio, scaling_start_ratio, consistency_threshold, payout_min_day_profit)
    if any(not _is_finite_real_scalar(value) for value in values):
        return False
    if safety_net_floor <= 0.0 or max_contracts_ratio <= 0.0 or max_contracts_ratio > 1.0:
        return False
    if scaling_start_ratio <= 0.0 or scaling_start_ratio > max_contracts_ratio:
        return False
    if consistency_threshold <= 0.0 or consistency_threshold > 1.0 or payout_min_day_profit < 0.0:
        return False
    return not isinstance(payout_qualifying_days, (bool, np.bool_)) and isinstance(payout_qualifying_days, (int, np.integer)) and payout_qualifying_days > 0


def run_equity_path_eval_batch(profits, dates, mae, start_indices, start_balance, target_profit, trailing_dist, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets, follow_up_days=APEX_EVAL_ACCESS_DAYS):
    """Validate and normalize public arrays before the typed Numba kernel."""
    if not isinstance(follow_up_days, (int, np.integer)) or isinstance(follow_up_days, (bool, np.bool_)) or follow_up_days <= 0 or not _validated_path_arrays(profits, dates, mae, start_indices, start_balance, target_profit, trailing_dist, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets):
        return _invalid_path_result(start_indices)
    return _run_equity_path_eval_kernel(
        profits.astype(np.float64, copy=False), dates.astype(np.int64, copy=False),
        mae.astype(np.float64, copy=False), start_indices.astype(np.int64, copy=False),
        float(start_balance), float(target_profit), float(trailing_dist), int(drawdown_type),
        float(daily_loss_limit), transaction_costs.astype(np.float64, copy=False),
        path_values.astype(np.float64, copy=False), path_offsets.astype(np.int64, copy=False), int(follow_up_days),
    )


@njit(cache=True)
def _run_equity_path_pa_kernel(profits, dates, mae, start_indices, start_balance, trailing_dist, safety_net_floor, max_contracts_ratio, scaling_start_ratio, consistency_threshold, payout_qualifying_days, payout_min_day_profit, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets, follow_up_days=0):
    """Run the typed chronological PA path simulation after boundary validation."""
    survived = np.zeros(len(start_indices))
    cycles = np.zeros(len(start_indices))
    extracted = np.zeros(len(start_indices))
    violations = np.zeros(len(start_indices))
    for simulation_index, start_index in enumerate(start_indices):
        balance = float(start_balance)
        peak = float(start_balance)
        threshold = float(start_balance - trailing_dist)
        ratio = float(scaling_start_ratio)
        at_full_contracts = False
        session_date = dates[start_index]
        session_pnl = 0.0
        session_paused = False
        cycle_profit = 0.0
        qualifying_days = 0
        day_profits = np.zeros(500, dtype=np.float64)
        day_count = 0
        failed = False
        for trade_index in range(start_index, len(profits)):
            trade_date = dates[trade_index]
            if follow_up_days > 0 and trade_date - dates[start_index] + 1 > follow_up_days:
                break
            if trade_date != session_date:
                if day_count < 500:
                    day_profits[day_count] = session_pnl
                    day_count += 1
                cycle_profit += session_pnl
                if session_pnl >= payout_min_day_profit:
                    qualifying_days += 1
                if qualifying_days >= payout_qualifying_days and cycle_profit > 0.0:
                    max_day_profit = -1e10
                    for day_index in range(day_count):
                        if day_profits[day_index] > max_day_profit:
                            max_day_profit = day_profits[day_index]
                    if max_day_profit <= cycle_profit * consistency_threshold:
                        cycles[simulation_index] += 1.0
                        # Historical proxy retained byte-for-byte for score replay.
                        # It does not conserve account equity; new economic evidence
                        # must use the versioned cash-lifecycle implementation.
                        extracted[simulation_index] += cycle_profit * 0.5
                        cycle_profit = 0.0
                        qualifying_days = 0
                        day_profits = np.zeros(500, dtype=np.float64)
                        day_count = 0
                    else:
                        violations[simulation_index] += 1.0
                if drawdown_type == 1 and balance > peak:
                    peak = balance
                    threshold = max(threshold, peak - trailing_dist)
                if not at_full_contracts and balance >= start_balance + trailing_dist + 100.0:
                    at_full_contracts = True
                    ratio = float(max_contracts_ratio)
                session_date = trade_date
                session_pnl = 0.0
                session_paused = False
            if drawdown_type == 1 and daily_loss_limit > 0.0 and session_paused:
                continue
            liquidated = False
            for path_index in range(path_offsets[trade_index], path_offsets[trade_index + 1]):
                path_pnl = path_values[path_index] * ratio
                equity = balance + path_pnl
                if equity <= threshold or equity <= safety_net_floor:
                    failed = True
                    break
                if drawdown_type == 1 and daily_loss_limit > 0.0 and session_pnl + path_pnl <= -daily_loss_limit:
                    balance += path_pnl
                    session_pnl += path_pnl
                    session_paused = True
                    liquidated = True
                    break
                if drawdown_type == 0 and equity > peak:
                    peak = equity
                    threshold = max(threshold, peak - trailing_dist)
            if failed:
                break
            if liquidated:
                continue
            terminal_pnl = profits[trade_index] * ratio
            balance += terminal_pnl
            session_pnl += terminal_pnl
            if balance <= threshold or balance <= safety_net_floor:
                failed = True
                break
        if not failed:
            survived[simulation_index] = 1.0
    return survived, cycles, extracted, violations


def run_equity_path_pa_batch(profits, dates, mae, start_indices, start_balance, trailing_dist, safety_net_floor, max_contracts_ratio, scaling_start_ratio, consistency_threshold, payout_qualifying_days, payout_min_day_profit, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets, follow_up_days=90):
    """Run the quarantined historical PA proxy after boundary validation.

    New economic evidence must use :func:`run_pa_cash_lifecycle_batch`.  This
    tuple API is retained for replaying stored legacy scores until #1899 moves
    persisted producers to the versioned result contract.
    """
    if not isinstance(follow_up_days, (int, np.integer)) or isinstance(follow_up_days, (bool, np.bool_)) or follow_up_days <= 0 or not _validated_path_arrays(profits, dates, mae, start_indices, start_balance, 1.0, trailing_dist, drawdown_type, daily_loss_limit, transaction_costs, path_values, path_offsets) or not _validated_pa_parameters(safety_net_floor, max_contracts_ratio, scaling_start_ratio, consistency_threshold, payout_qualifying_days, payout_min_day_profit):
        count = len(start_indices) if isinstance(start_indices, np.ndarray) and start_indices.ndim == 1 else 0
        return np.zeros(count), np.zeros(count), np.zeros(count), np.zeros(count)
    return _run_equity_path_pa_kernel(
        profits.astype(np.float64, copy=False), dates.astype(np.int64, copy=False),
        mae.astype(np.float64, copy=False), start_indices.astype(np.int64, copy=False),
        float(start_balance), float(trailing_dist), float(safety_net_floor),
        float(max_contracts_ratio), float(scaling_start_ratio), float(consistency_threshold),
        int(payout_qualifying_days), float(payout_min_day_profit), int(drawdown_type),
        float(daily_loss_limit), transaction_costs.astype(np.float64, copy=False),
        path_values.astype(np.float64, copy=False), path_offsets.astype(np.int64, copy=False), int(follow_up_days),
    )


def run_pa_cash_lifecycle_batch(
    profits,
    dates,
    mae,
    start_indices,
    transaction_costs,
    path_values,
    path_offsets,
    lifecycle_contract,
    *,
    follow_up_days=90,
    complete_horizons_verified=False,
    strategy_identity="caller-fixed-trade-path",
):
    """Run complete starts through the readable, versioned cash lifecycle.

    This adapter intentionally returns both the aggregate and per-start ledgers.
    It performs no persistence and accepts an explicit product contract rather
    than guessing rules from a firm name and account size.
    """
    from src.core.pa_lifecycle import (
        TradePath,
        aggregate_lifecycle_results,
        simulate_pa_lifecycle_optimized,
        unsupported_result,
    )

    if not isinstance(follow_up_days, (int, np.integer)) or isinstance(follow_up_days, (bool, np.bool_)) or follow_up_days <= 0:
        result = unsupported_result("follow_up_days must be a positive integer")
        return aggregate_lifecycle_results([result]), (result,)
    # Reuse the hardened equity-path validator.  Account-rule boundaries are
    # validated independently by PALifecycleContract.validate().
    try:
        start_balance = float(lifecycle_contract.account_size)
        trailing_distance = float(lifecycle_contract.trailing_distance)
        drawdown_type = 0 if lifecycle_contract.drawdown_mode == "intraday" else 1
        daily_loss_limit = float(lifecycle_contract.daily_loss_limit)
    except (AttributeError, TypeError, ValueError):
        result = unsupported_result("missing or malformed lifecycle contract")
        return aggregate_lifecycle_results([result]), (result,)
    if not _validated_path_arrays(
        profits, dates, mae, start_indices, start_balance, 1.0,
        trailing_distance, drawdown_type, daily_loss_limit, transaction_costs,
        path_values, path_offsets,
    ):
        result = unsupported_result("unverified or malformed equity paths")
        return aggregate_lifecycle_results([result]), (result,)
    try:
        lifecycle_contract.validate()
    except (TypeError, ValueError) as error:
        result = unsupported_result(f"invalid lifecycle contract: {error}")
        return aggregate_lifecycle_results([result]), (result,)

    normalized_profits = profits.astype(np.float64, copy=False)
    normalized_dates = dates.astype(np.int64, copy=False)
    normalized_costs = transaction_costs.astype(np.float64, copy=False)
    normalized_values = path_values.astype(np.float64, copy=False)
    normalized_offsets = path_offsets.astype(np.int64, copy=False)
    results = []
    for raw_start_index in start_indices.astype(np.int64, copy=False):
        start_index = int(raw_start_index)
        start_day = int(normalized_dates[start_index])
        horizon_end = start_day + int(follow_up_days) - 1
        paths = []
        for trade_index in range(start_index, len(normalized_profits)):
            session_day = int(normalized_dates[trade_index])
            if session_day > horizon_end:
                break
            path_start = int(normalized_offsets[trade_index])
            path_end = int(normalized_offsets[trade_index + 1])
            paths.append(TradePath(
                session_day=session_day,
                terminal_profit=float(normalized_profits[trade_index]),
                path_points=tuple(float(value) for value in normalized_values[path_start:path_end]),
                transaction_cost=float(normalized_costs[trade_index]),
            ))
        results.append(simulate_pa_lifecycle_optimized(
            paths,
            lifecycle_contract,
            horizon_end_day=horizon_end,
            # Only callers that applied the shared complete-calendar-horizon
            # gate may treat a final no-trade span as observed.
            require_data_through_horizon=not complete_horizons_verified,
            strategy_identity=strategy_identity,
        ))
    return aggregate_lifecycle_results(results), tuple(results)


def _transaction_costs_for_eval(trades_df: pd.DataFrame) -> Optional[np.ndarray]:
    """Return verified, row-aligned per-trade costs or ``None``.

    ``TransactionCost`` is a full round-trip cost already deducted from ``Profit``.
    It must be finite, non-negative, and aligned to the sorted/filtered trade rows.
    Missing metadata is intentionally not interpreted as zero because legacy
    Profit/MAE inputs cannot establish whether MAE is gross or cost-adjusted.
    """
    if "TransactionCost" not in trades_df.columns:
        return None
    try:
        transaction_costs = trades_df["TransactionCost"].to_numpy(dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if len(transaction_costs) != len(trades_df):
        return None
    if not np.all(np.isfinite(transaction_costs)) or np.any(transaction_costs < 0.0):
        return None
    return transaction_costs


def _bounded_start_indices(
    dates: np.ndarray,
    candidate_dates: np.ndarray,
    end_date: int,
    follow_up_days: int,
) -> tuple[np.ndarray, int, np.ndarray]:
    """Return starts with a complete calendar follow-up window and censored count.

    A start is anchored to its first trading session (the modeled purchase/start
    timestamp).  Calendar days, not observed trade rows, determine completeness;
    weekends and data gaps therefore cannot manufacture a full observation.
    """
    complete_mask = (candidate_dates + follow_up_days - 1) <= end_date
    start_indices = np.array(
        [np.searchsorted(dates, d) for d in candidate_dates], dtype=np.int64
    )
    return start_indices, int(len(candidate_dates) - np.sum(complete_mask)), complete_mask


def _horizon_result(censored_count: int, follow_up_days: int) -> dict:
    return {
        "observation_days": int(follow_up_days),
        "complete_count": 0,
        "censored_count": int(censored_count),
    }


def _run_eval_simulation(
    trades_df: pd.DataFrame,
    instrument: str,
    account_config: ApexAccountConfig,
    lookback_days: int = 90,
    expected_equity_path_contract: Optional[Mapping[str, str]] = None,
) -> dict:
    """
    Run Apex 4.0 Eval simulation on trade data.

    Returns dict with pass_rate, avg_days_to_pass, passes_eval, and
    transaction_costs_verified. Sorted and lookback-filtered arrays retain one
    shared row order for Profit, MAE, and TransactionCost.
    """
    if trades_df.empty or len(trades_df) < 10:
        return {
            "pass_rate": 0.0,
            "avg_days_to_pass": 0.0,
            "passes_eval": False,
            "transaction_costs_verified": False,
            **_horizon_result(0, APEX_EVAL_ACCESS_DAYS),
        }

    df = trades_df.copy()
    df["CloseTime"] = pd.to_datetime(df["CloseTime"], utc=True)
    df = df.sort_values("CloseTime", kind="stable")
    df["DateInt"] = _session_date_ordinals(
        df["CloseTime"], calendar_id=account_config.session_calendar_id
    )

    if "MAE" not in df.columns:
        df["MAE"] = df["Profit"].apply(lambda x: abs(x) if x < 0 else 0.0)

    # Filter to lookback period
    end_date = df["CloseTime"].max()
    start_limit = end_date - timedelta(days=lookback_days)
    sim_data = df[df["CloseTime"] >= (start_limit - timedelta(days=30))]

    if sim_data.empty:
        return {
            "pass_rate": 0.0,
            "avg_days_to_pass": 0.0,
            "passes_eval": False,
            "transaction_costs_verified": False,
            **_horizon_result(0, APEX_EVAL_ACCESS_DAYS),
        }

    # Get unique starting dates
    unique_dates = sim_data[sim_data["CloseTime"] >= start_limit]["DateInt"].unique()
    if len(unique_dates) == 0:
        return {
            "pass_rate": 0.0,
            "avg_days_to_pass": 0.0,
            "passes_eval": False,
            "transaction_costs_verified": False,
            **_horizon_result(len(unique_dates), APEX_EVAL_ACCESS_DAYS),
        }

    start_indices, censored_count, complete_mask = _bounded_start_indices(
        sim_data["DateInt"].values.astype(np.int64),
        unique_dates.astype(np.int64),
        int(sim_data["DateInt"].max()),
        APEX_EVAL_ACCESS_DAYS,
    )
    profits_arr = sim_data["Profit"].values.astype(np.float64)
    dates_arr = sim_data["DateInt"].values.astype(np.int64)
    mae_arr = sim_data["MAE"].values.astype(np.float64)
    transaction_costs = _transaction_costs_for_eval(sim_data)
    path_values, path_offsets, paths_verified = _equity_paths_for_simulation(
        sim_data, expected_equity_path_contract
    )

    if not paths_verified:
        return {
            "pass_rate": 0.0,
            "avg_days_to_pass": 0.0,
            "passes_eval": False,
            "transaction_costs_verified": transaction_costs is not None,
            "equity_path_verified": False,
            **_horizon_result(censored_count, APEX_EVAL_ACCESS_DAYS),
        }

    dd_type = 0 if account_config.drawdown_type == "intraday" else 1
    costs_for_kernel = transaction_costs
    if costs_for_kernel is None:
        costs_for_kernel = np.empty(0, dtype=np.float64)

    successes, durations, _ = run_equity_path_eval_batch(
        profits_arr, dates_arr, mae_arr, start_indices,
        float(account_config.account_size),
        account_config.profit_target,
        account_config.trailing_drawdown,
        dd_type,
        account_config.daily_loss_limit,
        costs_for_kernel,
        path_values,
        path_offsets,
    )

    passes = int(np.sum(successes[complete_mask]))
    count = int(np.sum(complete_mask))
    pass_rate = passes / count if count > 0 else 0.0

    avg_days = 0.0
    if passes > 0:
        passed_mask = (successes > 0) & complete_mask
        avg_days = float(np.mean(durations[passed_mask]))

    return {
        "pass_rate": pass_rate,
        "avg_days_to_pass": avg_days,
        "passes_eval": pass_rate >= 0.50,
        "transaction_costs_verified": transaction_costs is not None,
        "equity_path_verified": True,
        "observation_days": APEX_EVAL_ACCESS_DAYS,
        "complete_count": count,
        "censored_count": censored_count,
        "expiry_days": APEX_EVAL_ACCESS_DAYS,
    }


def _run_pa_simulation(
    trades_df: pd.DataFrame,
    instrument: str,
    account_config: ApexAccountConfig,
    strategy_contracts: float = 1.0,
    lookback_days: int = 90,
    lifecycle_contract=None,
    lifecycle_strategy_identity=None,
    expected_equity_path_contract: Optional[Mapping[str, str]] = None,
) -> dict:
    """
    Run Apex 4.0 PA sustainability simulation.

    Returns dict with survival_rate, avg_payout_cycles, avg_total_extracted,
    consistency_violation_rate, pa_score.
    """
    if trades_df.empty or len(trades_df) < 10:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0, "equity_path_verified": False,
            "cash_lifecycle": _unsupported_pa_cash_metrics("insufficient trade history"),
            "cash_lifecycle_starts": (),
            **_horizon_result(0, lookback_days),
        }

    df = trades_df.copy()
    df["CloseTime"] = pd.to_datetime(df["CloseTime"], utc=True)
    df = df.sort_values("CloseTime", kind="stable")
    df["DateInt"] = _session_date_ordinals(
        df["CloseTime"], calendar_id=account_config.session_calendar_id
    )

    if "MAE" not in df.columns:
        df["MAE"] = df["Profit"].apply(lambda x: abs(x) if x < 0 else 0.0)

    end_date = df["CloseTime"].max()
    start_limit = end_date - timedelta(days=lookback_days)
    sim_data = df[df["CloseTime"] >= (start_limit - timedelta(days=30))]

    if sim_data.empty:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0, "equity_path_verified": False,
            "cash_lifecycle": _unsupported_pa_cash_metrics("empty simulation window"),
            "cash_lifecycle_starts": (),
            **_horizon_result(0, lookback_days),
        }

    unique_dates = sim_data[sim_data["CloseTime"] >= start_limit]["DateInt"].unique()
    if len(unique_dates) == 0:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0, "equity_path_verified": False,
            "cash_lifecycle": _unsupported_pa_cash_metrics("no eligible start sessions"),
            "cash_lifecycle_starts": (),
            **_horizon_result(0, lookback_days),
        }

    start_indices, censored_count, complete_mask = _bounded_start_indices(
        sim_data["DateInt"].values.astype(np.int64),
        unique_dates.astype(np.int64),
        int(sim_data["DateInt"].max()),
        lookback_days,
    )
    profits_arr = sim_data["Profit"].values.astype(np.float64)
    dates_arr = sim_data["DateInt"].values.astype(np.int64)
    mae_arr = sim_data["MAE"].values.astype(np.float64)
    transaction_costs = _transaction_costs_for_eval(sim_data)
    path_values, path_offsets, paths_verified = _equity_paths_for_simulation(
        sim_data, expected_equity_path_contract
    )
    if not paths_verified or transaction_costs is None:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0, "equity_path_verified": False,
            "cash_lifecycle": _unsupported_pa_cash_metrics("unverified equity-path data"),
            "cash_lifecycle_starts": (),
            **_horizon_result(censored_count, lookback_days),
        }

    # Contract scaling ratios
    pa_max = account_config.pa_max_contracts
    pa_start = account_config.pa_scaling_start_contracts
    effective_contracts = max(strategy_contracts, 0.1)
    max_ratio = min(1.0, pa_max / effective_contracts)
    start_ratio = min(max_ratio, pa_start / effective_contracts)

    safety_net = float(account_config.account_size - account_config.trailing_drawdown + account_config.safety_net_buffer)
    dd_type = 0 if account_config.drawdown_type == "intraday" else 1

    survived_arr, cycles_arr, extracted_arr, violations_arr = run_equity_path_pa_batch(
        profits_arr, dates_arr, mae_arr, start_indices,
        float(account_config.account_size),
        account_config.trailing_drawdown,
        safety_net,
        max_ratio,
        start_ratio,
        account_config.consistency_threshold,
        account_config.payout_qualifying_days,
        account_config.payout_min_day_profit,
        dd_type,
        account_config.daily_loss_limit,
        transaction_costs,
        path_values,
        path_offsets,
        lookback_days,
    )

    count = int(np.sum(complete_mask))
    survival_rate = float(np.sum(survived_arr[complete_mask])) / count if count > 0 else 0.0
    avg_cycles = float(np.mean(cycles_arr[complete_mask])) if count > 0 else 0.0
    avg_extracted = float(np.mean(extracted_arr[complete_mask])) if count > 0 else 0.0

    total_violations = float(np.sum(violations_arr[complete_mask]))
    total_cycles_attempted = float(np.sum(cycles_arr[complete_mask])) + total_violations
    violation_rate = total_violations / total_cycles_attempted if total_cycles_attempted > 0 else 0.0

    # PA composite score (0-100)
    # 50% survival, 30% payout cycles, 20% low consistency violations
    survival_score = survival_rate * 50
    cycle_score = min(30, avg_cycles * 10)  # 3+ cycles = max
    consistency_score = max(0, 20 * (1.0 - violation_rate))
    pa_score = survival_score + cycle_score + consistency_score

    if lifecycle_contract is None or not lifecycle_strategy_identity:
        cash_lifecycle = _unsupported_pa_cash_metrics(
            "firm/product/plan/effective rules and fixed strategy identity were not supplied"
        )
        cash_lifecycle_starts = ()
    else:
        complete_starts = start_indices[complete_mask]
        cash_lifecycle, cash_lifecycle_starts = run_pa_cash_lifecycle_batch(
            profits_arr, dates_arr, mae_arr, complete_starts, transaction_costs,
            path_values, path_offsets, lifecycle_contract,
            follow_up_days=lookback_days,
            complete_horizons_verified=True,
            strategy_identity=lifecycle_strategy_identity,
        )
        cash_lifecycle_starts = tuple(
            result.to_dict() for result in cash_lifecycle_starts
        )

    return {
        "survival_rate": survival_rate,
        "avg_payout_cycles": avg_cycles,
        "avg_total_extracted": avg_extracted,
        "consistency_violation_rate": violation_rate,
        "pa_score": pa_score,
        "equity_path_verified": True,
        "cash_lifecycle": cash_lifecycle,
        "cash_lifecycle_starts": cash_lifecycle_starts,
        "legacy_proxy_version": LEGACY_PA_PROXY_VERSION,
        "observation_days": lookback_days,
        "complete_count": count,
        "censored_count": censored_count,
        "censoring": "starts without the full calendar horizon are excluded from rates",
    }


def evaluate_strategy_v5(
    trades_df: pd.DataFrame,
    instrument: str,
    base_contracts: float = 1.0,
    account_size: int = 100000,
    drawdown_type: str = "eod",
    evaluated_bars: Optional[pd.DataFrame] = None,
    session_metrics: Optional[dict] = None,
    *,
    evaluated_session_labels: Optional[list[str]] = None,
    session_calendar_id: Optional[str] = None,
    lifecycle_contract=None,
    lifecycle_strategy_identity=None,
    expected_equity_path_contract: Optional[Mapping[str, str]] = None,
) -> dict:
    """
    Ralph 5.0 strategy evaluation.

    Returns:
        {
            'eval': {pass_rate_90d, pass_rate_365d, avg_days_to_pass, passes_eval,
                     transaction_costs_verified},
            'pa': {survival_rate_90d, survival_rate_365d, avg_payout_cycles, ...},
            'market_edge': {sharpe, sortino, max_drawdown_pct, profit_factor, ...},
            'v5_score': float (0-100 composite),
        }
    """
    source_config = APEX_V4_ACCOUNTS.get(account_size)
    if source_config is None:
        raise ValueError(
            f"unsupported Apex account_size={account_size}; refusing to substitute another size"
        )
    selected_calendar_id = (
        source_config.session_calendar_id
        if session_calendar_id is None
        else session_calendar_id
    )
    config = ApexAccountConfig(
        account_size=source_config.account_size,
        profit_target=source_config.profit_target,
        trailing_drawdown=source_config.trailing_drawdown,
        drawdown_type=source_config.drawdown_type,
        daily_loss_limit=source_config.daily_loss_limit,
        eval_max_contracts=source_config.eval_max_contracts,
        pa_max_contracts=source_config.pa_max_contracts,
        pa_scaling_start_contracts=source_config.pa_scaling_start_contracts,
        safety_net_buffer=source_config.safety_net_buffer,
        consistency_threshold=source_config.consistency_threshold,
        payout_qualifying_days=source_config.payout_qualifying_days,
        payout_min_day_profit=source_config.payout_min_day_profit,
        session_calendar_id=selected_calendar_id,
    )
    if trades_df is None or trades_df.empty:
        return {
            "eval": {
                "pass_rate_90d": 0,
                "pass_rate_365d": 0,
                "avg_days_to_pass": 0,
                "passes_eval": False,
                "transaction_costs_verified": False,
                "observation_days": APEX_EVAL_ACCESS_DAYS,
                "expiry_days": APEX_EVAL_ACCESS_DAYS,
                "complete_count_90d": 0, "censored_count_90d": 0,
                "complete_count_365d": 0, "censored_count_365d": 0,
            },
            "pa": {"survival_rate_90d": 0, "survival_rate_365d": 0, "avg_payout_cycles": 0,
                   "avg_total_extracted": 0, "consistency_violation_rate": 0, "pa_score": 0,
                   "cash_lifecycle_90d": _unsupported_pa_cash_metrics("strategy failed viability gate"),
                   "cash_lifecycle_365d": _unsupported_pa_cash_metrics("strategy failed viability gate"),
                   "cash_lifecycle_starts_90d": (), "cash_lifecycle_starts_365d": (),
                   "pa_economic_score_90d": None, "pa_economic_score_365d": None,
                   "complete_count_90d": 0, "censored_count_90d": 0,
                   "complete_count_365d": 0, "censored_count_365d": 0,
                   "observation_days_90d": 90, "observation_days_365d": 365},
            "market_edge": calculate_market_edge(
                trades_df,
                evaluated_bars=evaluated_bars,
                capital_denominator=float(account_size),
                session_metrics=session_metrics,
                evaluated_session_labels=evaluated_session_labels,
                **(
                    {"session_calendar_id": config.session_calendar_id}
                    if config.session_calendar_id != DEFAULT_TRADING_SESSION_CALENDAR_ID
                    else {}
                ),
            ),
            "v5_score": 0.0,
            "simulation_contract": apex_simulation_contract(config),
        }

    # Get account config (override drawdown_type if specified)
    # Create a copy with the requested drawdown type. The daily-loss limit is
    # resolved from the trail type (#455): EOD-Trail layers the real per-session
    # stop ($1,000 for 50K) on top of the trailing floor, while Intraday-Trail
    # carries none. The intraday APEX_V4_ACCOUNTS source stays DLL=0 (the
    # #397/#398 false-blow contract); apex_daily_loss_limit() owns the EOD value.
    config = ApexAccountConfig(
        account_size=config.account_size,
        profit_target=config.profit_target,
        trailing_drawdown=config.trailing_drawdown,
        drawdown_type=drawdown_type,
        daily_loss_limit=apex_daily_loss_limit(config.account_size, drawdown_type),
        eval_max_contracts=config.eval_max_contracts,
        pa_max_contracts=config.pa_max_contracts,
        pa_scaling_start_contracts=config.pa_scaling_start_contracts,
        safety_net_buffer=config.safety_net_buffer,
        consistency_threshold=config.consistency_threshold,
        payout_qualifying_days=config.payout_qualifying_days,
        payout_min_day_profit=config.payout_min_day_profit,
        session_calendar_id=config.session_calendar_id,
    )
    if lifecycle_contract is None:
        lifecycle_contract, _lifecycle_error = canonical_apex_pa_lifecycle_contract(
            config, base_contracts
        )
    if lifecycle_contract is not None and lifecycle_strategy_identity is None:
        lifecycle_strategy_identity = (
            f"apex:{instrument};contracts:{float(base_contracts):g};fixed"
        )

    market_edge_kwargs = {}
    if config.session_calendar_id != DEFAULT_TRADING_SESSION_CALENDAR_ID:
        market_edge_kwargs["session_calendar_id"] = config.session_calendar_id
    market_edge = calculate_market_edge(
        trades_df,
        evaluated_bars=evaluated_bars,
        capital_denominator=float(config.account_size),
        session_metrics=session_metrics,
        evaluated_session_labels=evaluated_session_labels,
        **market_edge_kwargs,
    )

    # 2. Quick viability check — skip expensive sims for clearly bad strategies
    if market_edge["sharpe"] < 0.5 or market_edge["profit_factor"] < 1.0:
        return {
            "eval": {
                "pass_rate_90d": 0,
                "pass_rate_365d": 0,
                "avg_days_to_pass": 0,
                "passes_eval": False,
                "transaction_costs_verified": False,
                "observation_days": APEX_EVAL_ACCESS_DAYS,
                "expiry_days": APEX_EVAL_ACCESS_DAYS,
                "complete_count_90d": 0, "censored_count_90d": 0,
                "complete_count_365d": 0, "censored_count_365d": 0,
            },
            "pa": {"survival_rate_90d": 0, "survival_rate_365d": 0, "avg_payout_cycles": 0,
                   "avg_total_extracted": 0, "consistency_violation_rate": 0, "pa_score": 0,
                   "cash_lifecycle_90d": _unsupported_pa_cash_metrics("strategy failed viability gate"),
                   "cash_lifecycle_365d": _unsupported_pa_cash_metrics("strategy failed viability gate"),
                   "cash_lifecycle_starts_90d": (), "cash_lifecycle_starts_365d": (),
                   "pa_economic_score_90d": None, "pa_economic_score_365d": None,
                   "complete_count_90d": 0, "censored_count_90d": 0,
                   "complete_count_365d": 0, "censored_count_365d": 0,
                   "observation_days_90d": 90, "observation_days_365d": 365},
            "market_edge": market_edge,
            "v5_score": 0.0,
            "simulation_contract": apex_simulation_contract(config),
        }

    # 3. Eval simulation (90-day and 365-day lookbacks)
    eval_90 = _run_eval_simulation(
        trades_df, instrument, config, lookback_days=90,
        expected_equity_path_contract=expected_equity_path_contract,
    )
    eval_365 = _run_eval_simulation(
        trades_df, instrument, config, lookback_days=365,
        expected_equity_path_contract=expected_equity_path_contract,
    )

    eval_result = {
        "pass_rate_90d": eval_90["pass_rate"],
        "pass_rate_365d": eval_365["pass_rate"],
        "avg_days_to_pass": eval_90["avg_days_to_pass"],
        "passes_eval": eval_90["passes_eval"] or eval_365["passes_eval"],
        "transaction_costs_verified": (
            eval_90["transaction_costs_verified"]
            and eval_365["transaction_costs_verified"]
        ),
        "equity_path_verified": (
            eval_90.get("equity_path_verified", False)
            and eval_365.get("equity_path_verified", False)
        ),
        "observation_days": APEX_EVAL_ACCESS_DAYS,
        "complete_count_90d": eval_90["complete_count"],
        "censored_count_90d": eval_90["censored_count"],
        "complete_count_365d": eval_365["complete_count"],
        "censored_count_365d": eval_365["censored_count"],
        "expiry_days": APEX_EVAL_ACCESS_DAYS,
    }

    # 4. PA simulation (only if eval passes — early exit saves compute)
    if eval_result["passes_eval"]:
        lifecycle_kwargs = {}
        if lifecycle_contract is not None:
            lifecycle_kwargs = {
                "lifecycle_contract": lifecycle_contract,
                "lifecycle_strategy_identity": lifecycle_strategy_identity,
            }
        pa_90 = _run_pa_simulation(
            trades_df, instrument, config, base_contracts, lookback_days=90,
            expected_equity_path_contract=expected_equity_path_contract,
            **lifecycle_kwargs,
        )
        pa_365 = _run_pa_simulation(
            trades_df, instrument, config, base_contracts, lookback_days=365,
            expected_equity_path_contract=expected_equity_path_contract,
            **lifecycle_kwargs,
        )
        pa_cash_90 = pa_90.get(
            "cash_lifecycle", _unsupported_pa_cash_metrics("legacy PA adapter result")
        )
        pa_cash_365 = pa_365.get(
            "cash_lifecycle", _unsupported_pa_cash_metrics("legacy PA adapter result")
        )
        pa_result = {
            "survival_rate_90d": pa_90["survival_rate"],
            "survival_rate_365d": pa_365["survival_rate"],
            "avg_payout_cycles": pa_90["avg_payout_cycles"],
            "avg_total_extracted": pa_90["avg_total_extracted"],
            "consistency_violation_rate": pa_90["consistency_violation_rate"],
            "pa_score": pa_90["pa_score"],
            "cash_lifecycle_90d": pa_cash_90,
            "cash_lifecycle_365d": pa_cash_365,
            "cash_lifecycle_starts_90d": pa_90.get("cash_lifecycle_starts", ()),
            "cash_lifecycle_starts_365d": pa_365.get("cash_lifecycle_starts", ()),
            "pa_economic_score_90d": (
                score_for_pa(pa_cash_90)
                if pa_cash_90.get("supported") is True else None
            ),
            "pa_economic_score_365d": (
                score_for_pa(pa_cash_365)
                if pa_cash_365.get("supported") is True else None
            ),
            "equity_path_verified": bool(
                pa_90.get("equity_path_verified", False)
                and pa_365.get("equity_path_verified", False)
            ),
            "simulated": True,
            "complete_count_90d": pa_90["complete_count"],
            "censored_count_90d": pa_90["censored_count"],
            "complete_count_365d": pa_365["complete_count"],
            "censored_count_365d": pa_365["censored_count"],
            "observation_days_90d": pa_90["observation_days"],
            "observation_days_365d": pa_365["observation_days"],
            "censoring": pa_90["censoring"],
        }
    else:
        pa_result = {
            "survival_rate_90d": 0, "survival_rate_365d": 0,
            "avg_payout_cycles": 0, "avg_total_extracted": 0,
            "consistency_violation_rate": 0, "pa_score": 0,
            "cash_lifecycle_90d": _unsupported_pa_cash_metrics(
                "PA simulation skipped because evaluation did not pass"
            ),
            "cash_lifecycle_365d": _unsupported_pa_cash_metrics(
                "PA simulation skipped because evaluation did not pass"
            ),
            "cash_lifecycle_starts_90d": (), "cash_lifecycle_starts_365d": (),
            "pa_economic_score_90d": None, "pa_economic_score_365d": None,
            "equity_path_verified": False, "simulated": False,
            "complete_count_90d": 0, "censored_count_90d": 0,
            "complete_count_365d": 0, "censored_count_365d": 0,
            "observation_days_90d": 90, "observation_days_365d": 365,
            "censoring": "PA simulation skipped because evaluation did not pass",
        }

    # 5. Composite score
    v5_score = calculate_v5_score(market_edge, eval_result, pa_result)

    return {
        "eval": eval_result,
        "pa": pa_result,
        "market_edge": market_edge,
        "v5_score": v5_score,
        "simulation_contract": apex_simulation_contract(config),
        "equity_path_metrics_version": EQUITY_PATH_METRICS_VERSION,
        "eval_equity_path_verified": bool(eval_result.get("equity_path_verified", False)),
        "pa_equity_path_verified": bool(pa_result.get("equity_path_verified", False)),
        "equity_path_verified": bool(eval_result.get("equity_path_verified", False)),
    }
