#!/usr/bin/env python3
"""Standalone Bulenox payout sizing experiment for one historical trade stream."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


DEFAULT_WINNER_ID = "f558da9e-55a6-4f97-9eb0-f80d12e559ef"
DEFAULT_RUN_ID = "e131d879-be46-405e-a6e2-20ec3726c4eb"
BASE_STREAM_CONTRACT_SIZE = 2.0
BULENOX_MIN_PAYOUT = 1000.0  # Published Bulenox minimum withdrawal; not present in FirmConfig.
TRADER_FIRST_SPLIT_LIMIT = 10000.0  # Bulenox pays trader 100% of first $10k cumulative withdrawals.
WEDNESDAY = 2


@dataclass(frozen=True)
class PayoutRules:
    """Bulenox payout and drawdown rules needed by this sizing experiment."""

    account_size: float
    trailing_drawdown: float
    safety_net_buffer: float
    consistency_threshold: float
    payout_qualifying_days: int
    payout_split_first: float
    payout_split_after: float
    payout_first_cap: float | None
    first_cap_count: int = 3
    min_payout: float = BULENOX_MIN_PAYOUT
    split_first_limit: float = TRADER_FIRST_SPLIT_LIMIT


@dataclass(frozen=True)
class PayoutEvent:
    """A simulated payout event."""

    payout_number: int
    payout_date: date
    gross_withdrawal: float
    trader_extracted: float
    days_from_start: int


@dataclass(frozen=True)
class PolicyCell:
    """One sizing policy to evaluate across many start dates."""

    policy: str
    base_size: float
    reduce_to_size: float | None = None

    @property
    def label(self) -> str:
        """Return a compact display label for output tables."""
        if self.policy == "none":
            return f"constant {self.base_size:g}"
        return f"lock-and-coast {self.base_size:g}->{self.reduce_to_size:g}"


@dataclass
class SimulationResult:
    """The outcome of one 90-calendar-day simulation from a specific start index."""

    start_index: int
    start_date: date
    blown: bool
    num_payouts: int
    total_extracted: float
    days_to_first_payout: int | None
    days_to_second_payout: int | None
    payouts: list[PayoutEvent] = field(default_factory=list)
    size_by_trade: list[float] = field(default_factory=list)


def parse_trade_datetime(value: Any, field_name: str) -> datetime:
    """Parse a trade timestamp into a datetime, raising a contextual error on failure."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO8601 string or datetime")
    normalized = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"malformed {field_name} timestamp {value!r}") from exc


def validate_trade_dict(trade: dict[str, Any], index: int) -> dict[str, Any]:
    """Validate required trade fields and return a normalized shallow copy."""
    required_fields = ("Profit", "MAE", "EntryTime")
    missing = [field_name for field_name in required_fields if field_name not in trade]
    if missing:
        raise ValueError(f"trade index {index} is missing required field(s): {', '.join(missing)}")
    try:
        profit = float(trade["Profit"])
        mae = float(trade["MAE"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"trade index {index} has non-numeric Profit or MAE") from exc
    entry_time = parse_trade_datetime(trade["EntryTime"], f"trade[{index}].EntryTime")
    exit_time_raw = trade.get("ExitTime", trade.get("CloseTime", trade["EntryTime"]))
    exit_time = parse_trade_datetime(exit_time_raw, f"trade[{index}].ExitTime")
    normalized = dict(trade)
    normalized["Profit"] = profit
    normalized["MAE"] = mae
    normalized["EntryTime"] = entry_time
    normalized["ExitTime"] = exit_time
    return normalized


def normalize_trades(trades: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and sort a plain trade-dict stream by EntryTime."""
    normalized = [validate_trade_dict(trade, index) for index, trade in enumerate(trades)]
    if not normalized:
        raise ValueError("trade stream is empty")
    return sorted(normalized, key=lambda trade: trade["EntryTime"])


def fetch_trades_for_run(run_id: str) -> list[dict[str, Any]]:
    """Fetch and validate the raw_results->trades stream for one runs.id row."""
    from sqlalchemy import text

    from database.connection import get_db

    with get_db() as session:
        row = session.execute(
            text("SELECT raw_results FROM runs WHERE id = :rid"),
            {"rid": run_id},
        ).fetchone()
    if row is None:
        raise ValueError(f"No run found for run_id={run_id!r}")
    raw = row[0]
    if raw is None:
        raise ValueError(f"run {run_id!r} has NULL raw_results")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"run {run_id!r} raw_results is malformed JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"raw_results for run {run_id!r} is not a dict/JSON object")
    trades = raw.get("trades")
    if not trades:
        raise ValueError(f"run {run_id!r} raw_results has no non-empty 'trades' array")
    if not isinstance(trades, list):
        raise ValueError(f"run {run_id!r} raw_results 'trades' value is not an array")
    return normalize_trades(trades)


def load_bulenox_50k_rules() -> PayoutRules:
    """Read Bulenox 50K values from the engine FirmConfig and return local rule data."""
    from core.firm_configs import get_firm_config

    cfg = get_firm_config("bulenox", 50000)
    payout_first_cap = getattr(cfg, "payout_first_cap", None)
    return PayoutRules(
        account_size=float(cfg.account_size),
        trailing_drawdown=float(cfg.trailing_drawdown),
        safety_net_buffer=float(cfg.safety_net_buffer),
        consistency_threshold=float(cfg.pa_consistency_threshold),
        payout_qualifying_days=int(cfg.payout_qualifying_days),
        payout_split_first=float(cfg.payout_split_first),
        payout_split_after=float(cfg.payout_split_after),
        payout_first_cap=None if payout_first_cap is None else float(payout_first_cap),
    )


def scale_trade_values(trade: dict[str, Any], target_size: float) -> tuple[float, float]:
    """Return Profit and MAE scaled from the source contract size to target_size."""
    scale = target_size / BASE_STREAM_CONTRACT_SIZE
    # Linear same-instrument approximation; ignores slippage and liquidity nonlinearity.
    return float(trade["Profit"]) * scale, float(trade["MAE"]) * scale


def is_consistency_safe(day_profits: dict[date, float], threshold: float) -> bool:
    """Return whether max single-day profit is within the configured consistency threshold."""
    total_profit = sum(day_profits.values())
    if total_profit <= 0:
        return False
    max_day_profit = max(day_profits.values()) if day_profits else 0.0
    return max_day_profit <= threshold * total_profit + 1e-9


def next_wednesday_after(day: date) -> date:
    """Return the first Wednesday strictly after day."""
    days_until_wednesday = (WEDNESDAY - day.weekday()) % 7
    if days_until_wednesday == 0:
        days_until_wednesday = 7
    return day + timedelta(days=days_until_wednesday)


def calculate_trader_extracted(
    gross_withdrawal: float,
    cumulative_gross_withdrawn_before: float,
    rules: PayoutRules,
) -> float:
    """Apply Bulenox trader split to one gross withdrawal amount."""
    first_split_remaining = max(rules.split_first_limit - cumulative_gross_withdrawn_before, 0.0)
    first_split_gross = min(gross_withdrawal, first_split_remaining)
    after_split_gross = max(gross_withdrawal - first_split_gross, 0.0)
    return (
        first_split_gross * rules.payout_split_first
        + after_split_gross * rules.payout_split_after
    )


def gross_withdrawable_amount(current_balance: float, payout_number: int, rules: PayoutRules) -> float:
    """Calculate gross withdrawable dollars while leaving the configured safety buffer."""
    available = current_balance - rules.account_size - rules.safety_net_buffer
    if available <= 0:
        return 0.0
    if rules.payout_first_cap is not None and payout_number <= rules.first_cap_count:
        return min(available, rules.payout_first_cap)
    return available


def make_policy_cells() -> list[PolicyCell]:
    """Build the requested constant-size and lock-and-coast sweep cells."""
    cells = [PolicyCell(policy="none", base_size=size) for size in (0.1, 0.2, 0.5, 1.0, 2.0)]
    for base_size in (1.0, 2.0):
        cells.extend(
            [
                PolicyCell(policy="lock-and-coast", base_size=base_size, reduce_to_size=0.5 * base_size),
                PolicyCell(policy="lock-and-coast", base_size=base_size, reduce_to_size=0.25 * base_size),
                PolicyCell(policy="lock-and-coast", base_size=base_size, reduce_to_size=0.1),
            ]
        )
    return cells


def choose_start_indices(trades: list[dict[str, Any]], requested_count: int) -> list[int]:
    """Choose first-trade-of-day start indices, evenly thinning when there are more than requested."""
    if requested_count <= 0:
        raise ValueError("requested_count must be positive")
    first_index_by_day: dict[date, int] = {}
    for index, trade in enumerate(trades):
        trade_day = parse_trade_datetime(trade["EntryTime"], f"trade[{index}].EntryTime").date()
        if trade_day not in first_index_by_day:
            first_index_by_day[trade_day] = index
    day_indices = list(first_index_by_day.values())
    if len(day_indices) <= requested_count:
        return day_indices
    if requested_count == 1:
        return [day_indices[0]]
    last = len(day_indices) - 1
    selected_positions = [round(i * last / (requested_count - 1)) for i in range(requested_count)]
    return [day_indices[position] for position in selected_positions]


def simulate_policy_from_start(
    trades: list[dict[str, Any]],
    start_index: int,
    policy: PolicyCell,
    rules: PayoutRules,
    window_days: int = 90,
) -> SimulationResult:
    """Simulate one policy from one start index through a 90-calendar-day window."""
    if start_index < 0 or start_index >= len(trades):
        raise ValueError(f"start_index {start_index} is outside trade stream length {len(trades)}")
    if policy.policy == "lock-and-coast" and policy.reduce_to_size is None:
        raise ValueError("lock-and-coast policy requires reduce_to_size")
    if policy.policy not in {"none", "lock-and-coast"}:
        raise ValueError(f"unknown policy {policy.policy!r}")

    normalized = normalize_trades(trades)
    start_time = parse_trade_datetime(normalized[start_index]["EntryTime"], "start EntryTime")
    start_day = start_time.date()
    cutoff_time = start_time + timedelta(days=window_days)

    current_balance = rules.account_size
    max_balance = current_balance
    # CORRECTED 2026-05-28: real Bulenox 50K LOCKS the trailing DD at start + $100 ($50,100) once
    # balance reaches start + trailing_dd + $100 ($52,600) — verified against the live account's
    # "Auto Liquidate Threshold Value: $50,100". firm_configs.py lock_drawdown_after=0 is a BUG
    # (should be 100); the floor does NOT trail forever. Filed as a separate issue.
    max_threshold = rules.account_size + 100.0
    threshold = min(max_balance - rules.trailing_drawdown, max_threshold)

    current_size = policy.base_size
    trading_days_seen: set[date] = set()
    cycle_day_profits: dict[date, float] = {}
    payouts: list[PayoutEvent] = []
    total_extracted = 0.0
    cumulative_gross_withdrawn = 0.0
    next_payout_day: date | None = None
    size_by_trade: list[float] = []
    blown = False

    for trade in normalized[start_index:]:
        entry_time = parse_trade_datetime(trade["EntryTime"], "EntryTime")
        if entry_time >= cutoff_time:
            break

        trade_day = entry_time.date()
        trading_days_seen.add(trade_day)
        size_by_trade.append(current_size)
        pnl, mae = scale_trade_values(trade, current_size)

        if current_balance - mae < threshold:
            blown = True
            break

        current_balance += pnl
        cycle_day_profits[trade_day] = cycle_day_profits.get(trade_day, 0.0) + pnl

        if current_balance < threshold:
            blown = True
            break

        if current_balance > max_balance:
            max_balance = current_balance
            new_threshold = min(max_balance - rules.trailing_drawdown, max_threshold)
            if new_threshold > threshold:
                threshold = new_threshold

        payout_number = len(payouts) + 1
        gross_available = gross_withdrawable_amount(current_balance, payout_number, rules)
        consistency_safe = is_consistency_safe(cycle_day_profits, rules.consistency_threshold)
        first_payout_ready = (
            payout_number == 1
            and len(trading_days_seen) >= rules.payout_qualifying_days
            and sum(cycle_day_profits.values()) >= rules.min_payout
            and consistency_safe
            and gross_available > 0
        )
        later_payout_ready = (
            payout_number > 1
            and next_payout_day is not None
            and trade_day >= next_payout_day
            and trade_day.weekday() == WEDNESDAY
            and consistency_safe
            and gross_available > 0
        )

        if first_payout_ready or later_payout_ready:
            trader_extracted = calculate_trader_extracted(
                gross_available,
                cumulative_gross_withdrawn,
                rules,
            )
            payout = PayoutEvent(
                payout_number=payout_number,
                payout_date=trade_day,
                gross_withdrawal=gross_available,
                trader_extracted=trader_extracted,
                days_from_start=(trade_day - start_day).days,
            )
            payouts.append(payout)
            total_extracted += trader_extracted
            cumulative_gross_withdrawn += gross_available
            current_balance -= gross_available
            cycle_day_profits = {}
            next_payout_day = next_wednesday_after(trade_day)
            if policy.policy == "lock-and-coast" and payout_number == 1:
                current_size = float(policy.reduce_to_size)

    days_to_first = payouts[0].days_from_start if len(payouts) >= 1 else None
    days_to_second = payouts[1].days_from_start if len(payouts) >= 2 else None
    return SimulationResult(
        start_index=start_index,
        start_date=start_day,
        blown=blown,
        num_payouts=len(payouts),
        total_extracted=total_extracted,
        days_to_first_payout=days_to_first,
        days_to_second_payout=days_to_second,
        payouts=payouts,
        size_by_trade=size_by_trade,
    )


def mean_optional(values: list[int | float | None]) -> float | None:
    """Average non-null numeric values, returning None when no values are present."""
    numeric = [float(value) for value in values if value is not None]
    if not numeric:
        return None
    return sum(numeric) / len(numeric)


def aggregate_results(policy: PolicyCell, results: list[SimulationResult]) -> dict[str, Any]:
    """Aggregate per-start simulation results into one output row."""
    if not results:
        raise ValueError("cannot aggregate an empty result list")
    total = len(results)
    return {
        "policy": policy.policy,
        "cell": policy.label,
        "base_size": policy.base_size,
        "reduce_to_size": policy.reduce_to_size,
        "starts": total,
        "p_ge_1_payout": sum(1 for result in results if result.num_payouts >= 1) / total,
        "p_ge_2_payouts": sum(1 for result in results if result.num_payouts >= 2) / total,
        "mean_days_to_first_payout": mean_optional([result.days_to_first_payout for result in results]),
        "mean_days_to_second_payout": mean_optional([result.days_to_second_payout for result in results]),
        "mean_num_payouts": sum(result.num_payouts for result in results) / total,
        "mean_total_extracted_90d": sum(result.total_extracted for result in results) / total,
        "blow_rate": sum(1 for result in results if result.blown) / total,
    }


def run_sweep(
    trades: list[dict[str, Any]],
    rules: PayoutRules,
    requested_start_dates: int,
) -> list[dict[str, Any]]:
    """Run all requested policy cells and return ranked aggregate metrics."""
    normalized = normalize_trades(trades)
    start_indices = choose_start_indices(normalized, requested_start_dates)
    rows: list[dict[str, Any]] = []
    for policy in make_policy_cells():
        results = [
            simulate_policy_from_start(normalized, start_index, policy, rules)
            for start_index in start_indices
        ]
        rows.append(aggregate_results(policy, results))
    return sorted(
        rows,
        key=lambda row: (
            -row["p_ge_2_payouts"],
            math.inf if row["mean_days_to_first_payout"] is None else row["mean_days_to_first_payout"],
        ),
    )


def format_percent(value: float) -> str:
    """Format a fraction as a one-decimal percentage string."""
    return f"{value * 100:.1f}%"


def format_number(value: float | None, digits: int = 2) -> str:
    """Format a nullable numeric value for Markdown output."""
    if value is None:
        return "NA"
    return f"{value:.{digits}f}"


def render_markdown_report(rows: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
    """Render the experiment output as a Markdown report."""
    lines = [
        "# Bulenox Payout Sizing Experiment",
        "",
        f"- Winner ID: `{metadata['winner_id']}`",
        f"- Run ID: `{metadata['run_id']}`",
        f"- Starts requested: {metadata['start_dates_requested']}",
        f"- Starts used: {metadata['starts_used']}",
        f"- Minimum first payout gate: ${BULENOX_MIN_PAYOUT:,.0f}",
        "- Days-to-payout means average only starts that achieved that payout; `NA` means no starts did.",
        "- Ranking: P(>=2 payouts) descending, then mean days-to-first-payout ascending.",
        "",
        "| Rank | Cell | P(>=1) | P(>=2) | Mean days 1st | Mean days 2nd | Mean payouts | Mean extracted 90d | Blow rate |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for rank, row in enumerate(rows, start=1):
        lines.append(
            "| "
            + " | ".join(
                [
                    str(rank),
                    row["cell"],
                    format_percent(row["p_ge_1_payout"]),
                    format_percent(row["p_ge_2_payouts"]),
                    format_number(row["mean_days_to_first_payout"], 1),
                    format_number(row["mean_days_to_second_payout"], 1),
                    format_number(row["mean_num_payouts"], 2),
                    f"${row['mean_total_extracted_90d']:,.2f}",
                    format_percent(row["blow_rate"]),
                ]
            )
            + " |"
        )
    return "\n".join(lines) + "\n"


def write_outputs(
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Write Markdown and JSON result files to output_dir."""
    os.makedirs(output_dir, exist_ok=True)
    markdown_path = output_dir / "bulenox_payout_sizing_results.md"
    json_path = output_dir / "bulenox_payout_sizing_results.json"
    markdown_path.write_text(render_markdown_report(rows, metadata), encoding="utf-8")
    json_path.write_text(
        json.dumps({"metadata": metadata, "rows": rows}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return markdown_path, json_path


@dataclass(frozen=True)
class CurrentState:
    """Seed an in-progress funded account for a forward-to-first-payout simulation."""

    balance: float
    high_water_mark: float
    seed_day_profits: tuple[float, ...]  # realized past trading-day profits at LIVE size (fixed)
    seed_trading_days: int


# Jonathan's live BX-M103090050562 state as of 2026-05-28 (verified from snapshots + Bulenox UI).
LIVE_CURRENT_STATE = CurrentState(
    balance=57762.14,
    high_water_mark=57762.14,
    seed_day_profits=(-350.90, 2045.38, 6067.66),
    seed_trading_days=3,
)


def simulate_to_first_payout(
    trades: list[dict[str, Any]],
    start_index: int,
    size: float,
    rules: PayoutRules,
    state: CurrentState,
    window_days: int = 90,
) -> tuple[bool, int | None, bool]:
    """Simulate forward from an in-progress account at constant `size` until the FIRST payout
    unlocks, the account blows the locked floor, or the window ends. Past (seed) days are fixed
    at the live size; only future trades scale. Returns (reached_payout, days_to_payout, blown)."""
    normalized = normalize_trades(trades)
    start_time = parse_trade_datetime(normalized[start_index]["EntryTime"], "start EntryTime")
    start_day = start_time.date()
    cutoff_time = start_time + timedelta(days=window_days)

    current_balance = state.balance
    max_balance = state.high_water_mark
    max_threshold = rules.account_size + 100.0  # Bulenox locked floor ($50,100)
    threshold = min(max_balance - rules.trailing_drawdown, max_threshold)

    cycle_day_profits: dict[Any, float] = {f"seed-{i}": v for i, v in enumerate(state.seed_day_profits)}
    future_days: set[date] = set()

    for trade in normalized[start_index:]:
        entry_time = parse_trade_datetime(trade["EntryTime"], "EntryTime")
        if entry_time >= cutoff_time:
            break
        trade_day = entry_time.date()
        future_days.add(trade_day)
        pnl, mae = scale_trade_values(trade, size)
        if current_balance - mae < threshold:
            return False, None, True
        current_balance += pnl
        cycle_day_profits[trade_day] = cycle_day_profits.get(trade_day, 0.0) + pnl
        if current_balance < threshold:
            return False, None, True
        if current_balance > max_balance:
            max_balance = current_balance
            new_threshold = min(max_balance - rules.trailing_drawdown, max_threshold)
            if new_threshold > threshold:
                threshold = new_threshold
        total_profit = current_balance - rules.account_size
        trading_days = state.seed_trading_days + len(future_days)
        if (
            trading_days >= rules.payout_qualifying_days
            and total_profit >= rules.min_payout
            and is_consistency_safe(cycle_day_profits, rules.consistency_threshold)
            and current_balance - rules.account_size - rules.safety_net_buffer > 0
        ):
            return True, (trade_day - start_day).days, False
    return False, None, False


def run_current_state_sweep(
    trades: list[dict[str, Any]],
    rules: PayoutRules,
    state: CurrentState,
    requested_start_dates: int,
) -> list[dict[str, Any]]:
    """Run the forward-to-first-payout sim across sizes and many forward windows."""
    normalized = normalize_trades(trades)
    start_indices = choose_start_indices(normalized, requested_start_dates)
    rows: list[dict[str, Any]] = []
    for size in (0.1, 0.2, 0.5, 1.0, 2.0):
        outcomes = [
            simulate_to_first_payout(normalized, idx, size, rules, state)
            for idx in start_indices
        ]
        total = len(outcomes)
        reached = [o for o in outcomes if o[0]]
        rows.append(
            {
                "size": size,
                "starts": total,
                "p_reach_first_payout": len(reached) / total,
                "mean_days_to_unlock": mean_optional([o[1] for o in reached]) if reached else None,
                "blow_rate": sum(1 for o in outcomes if o[2]) / total,
            }
        )
    return rows


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the experiment harness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--winner-id", default=DEFAULT_WINNER_ID, help="Winner ID recorded as provenance metadata.")
    parser.add_argument("--run-id", default=DEFAULT_RUN_ID, help="runs.id row containing raw_results->trades.")
    parser.add_argument("--start-dates", type=int, default=90, help="Number of distinct start dates to sample.")
    parser.add_argument("--mode", choices=("sweep", "current-state"), default="sweep",
                        help="sweep = from-scratch size/policy sweep; current-state = forward-to-first-payout from the live account.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI experiment and write Markdown plus JSON outputs."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    rules = load_bulenox_50k_rules()
    trades = fetch_trades_for_run(args.run_id)
    normalized = normalize_trades(trades)

    if args.mode == "current-state":
        cs_rows = run_current_state_sweep(normalized, rules, LIVE_CURRENT_STATE, args.start_dates)
        print(f"# Current-State Forward-to-First-Payout — BX-M103090050562")
        print(f"# Seed: balance ${LIVE_CURRENT_STATE.balance:,.2f}, floor $50,100 (locked), "
              f"{LIVE_CURRENT_STATE.seed_trading_days}/{rules.payout_qualifying_days} days, "
              f"anchor day ${max(LIVE_CURRENT_STATE.seed_day_profits):,.2f}, need total >= "
              f"${max(LIVE_CURRENT_STATE.seed_day_profits)/rules.consistency_threshold:,.0f}")
        print(f"{'size':>6} | {'P(reach 1st payout)':>20} | {'mean days to unlock':>20} | {'blow rate':>10}")
        for row in cs_rows:
            days = "NA" if row["mean_days_to_unlock"] is None else f"{row['mean_days_to_unlock']:.1f}"
            print(f"{row['size']:>6g} | {row['p_reach_first_payout']*100:>19.1f}% | {days:>20} | {row['blow_rate']*100:>9.1f}%")
        return 0

    starts_used = len(choose_start_indices(normalized, args.start_dates))
    rows = run_sweep(normalized, rules, args.start_dates)
    metadata = {
        "winner_id": args.winner_id,
        "run_id": args.run_id,
        "start_dates_requested": args.start_dates,
        "starts_used": starts_used,
        "rules": {
            "account_size": rules.account_size,
            "trailing_drawdown": rules.trailing_drawdown,
            "safety_net_buffer": rules.safety_net_buffer,
            "consistency_threshold": rules.consistency_threshold,
            "payout_qualifying_days": rules.payout_qualifying_days,
            "min_payout": rules.min_payout,
            "payout_first_cap": rules.payout_first_cap,
            "payout_split_first": rules.payout_split_first,
            "payout_split_after": rules.payout_split_after,
            "split_first_limit": rules.split_first_limit,
        },
    }
    output_dir = Path(__file__).parent / "output"
    markdown_path, json_path = write_outputs(rows, metadata, output_dir)
    print(f"Wrote {markdown_path}")
    print(f"Wrote {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
