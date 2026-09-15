"""Bounded evaluation-to-funded cash adapter.

This module joins the existing evaluation path simulation to the typed funded
cash lifecycle.  It deliberately does not invent product rules: callers must
provide the complete evaluation account configuration and funded lifecycle
contract, together with verified chronological trade paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from src.core.apex import ApexAccountConfig
from src.core.pa_lifecycle import (
    AttemptCashResult,
    EvaluationHandoff,
    PALifecycleContract,
    TradePath,
    simulate_fresh_attempt,
)


@dataclass(frozen=True)
class EvaluationCashBatch:
    """Aggregate of independent, calendar-bounded fresh attempts."""

    attempts: tuple[AttemptCashResult | None, ...]
    sample_count: int
    censored_count: int
    pass_count: int
    fail_count: int
    expired_count: int
    cash_censored_count: int
    pass_rate: float
    avg_days_to_pass: float
    mean_trader_cash_received: float
    mean_incremental_prop_costs: float
    mean_sunk_prop_costs: float
    mean_net_cash: float
    net_cash_distribution: tuple[float, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "stage": "new_eval_attempt",
            "sample_count": self.sample_count,
            "censored_count": self.censored_count,
            "pass_count": self.pass_count,
            "fail_count": self.fail_count,
            "expired_count": self.expired_count,
            "cash_censored_count": self.cash_censored_count,
            "pass_rate": self.pass_rate,
            "avg_days_to_pass": self.avg_days_to_pass,
            "mean_trader_cash_received": self.mean_trader_cash_received,
            "mean_incremental_prop_costs": self.mean_incremental_prop_costs,
            "mean_sunk_prop_costs": self.mean_sunk_prop_costs,
            "mean_net_cash": self.mean_net_cash,
            "net_cash_distribution": list(self.net_cash_distribution),
        }


def _classify_eval_start(
    trades: Sequence[TradePath],
    config: ApexAccountConfig,
    start_index: int,
    *,
    horizon_days: int,
) -> tuple[bool, int, str]:
    """Replay one start to distinguish loss from expiry.

    The public Numba evaluator intentionally returns only aggregate arrays.
    This small reference replay supplies the missing terminal classification
    without changing that stable API.  It mirrors the evaluator's path-level
    trailing and EOD rules, including the post-trade target check.
    """
    balance = float(config.account_size)
    peak = balance
    floor = balance - float(config.trailing_drawdown)
    start_day = trades[start_index].session_day
    session_day = start_day
    session_pnl = 0.0
    session_paused = False
    intraday = config.drawdown_type == "intraday"
    for row in trades[start_index:]:
        if row.session_day - start_day + 1 > horizon_days:
            return False, horizon_days, "evaluation_expired"
        if row.session_day != session_day:
            if not intraday and balance > peak:
                peak = balance
                floor = max(floor, peak - float(config.trailing_drawdown))
            session_day = row.session_day
            session_pnl = 0.0
            session_paused = False
        if session_paused:
            continue
        for point in row.path_points:
            equity = balance + point
            if equity <= floor:
                return False, row.session_day - start_day + 1, "evaluation_failed"
            if not intraday and config.daily_loss_limit > 0 and session_pnl + point <= -config.daily_loss_limit:
                balance += point
                session_pnl += point
                session_paused = True
                break
            if intraday and equity > peak:
                peak = equity
                floor = max(floor, peak - float(config.trailing_drawdown))
        else:
            balance += row.terminal_profit
            session_pnl += row.terminal_profit
            if balance <= floor:
                return False, row.session_day - start_day + 1, "evaluation_failed"
            if balance - config.account_size >= config.profit_target:
                return True, row.session_day - start_day + 1, "evaluation_passed"
            continue
        # A daily-loss pause is not an account loss; later rows can continue.
    return False, horizon_days, "evaluation_expired"


def _validate_trade_paths(rows: Sequence[TradePath]) -> None:
    previous_day = None
    for row in rows:
        if isinstance(row.session_day, bool) or not isinstance(row.session_day, (int, np.integer)) or row.session_day < 1:
            raise ValueError("trade session day must be a positive integer ordinal")
        if previous_day is not None and row.session_day < previous_day:
            raise ValueError("trade paths must be ordered by session_day")
        if not row.path_points:
            raise ValueError("every trade requires at least one chronological path point")
        values = (row.terminal_profit, row.transaction_cost, *row.path_points)
        if any(not np.isfinite(value) for value in values) or row.transaction_cost < 0:
            raise ValueError("trade path values must be finite and transaction cost non-negative")
        if not np.isclose(row.path_points[-1], row.terminal_profit, atol=1e-9, rtol=0):
            raise ValueError("trade path terminal point must equal terminal_profit")
        if row.path_points[0] > -row.transaction_cost + 1e-9:
            raise ValueError("equity path must begin at or below the declared round-trip cost")
        previous_day = row.session_day


def evaluate_fresh_attempt_batch(
    evaluation_trades: Sequence[TradePath],
    start_indices: Sequence[int],
    complete_mask: Sequence[bool],
    evaluation_config: ApexAccountConfig,
    funded_trades: Iterable[TradePath],
    funded_contract: PALifecycleContract,
    *,
    evaluation_fee: float,
    activation_fee: float,
    activation_delay_days: int = 1,
    evaluation_rule_version: str,
    evidence: tuple[str, ...],
    horizon_days: int = 30,
    cash_horizon_days: int = 90,
    additional_costs: Iterable = (),
    economic_context: str = "new_purchase",
    strategy_identity: str = "fresh-attempt-fixed-funded-path",
    funded_config: ApexAccountConfig | None = None,
    data_end_day: int | None = None,
) -> EvaluationCashBatch:
    """Evaluate and join each complete start to its subsequent funded path.

    ``complete_mask`` is authoritative calendar censoring supplied by the
    caller.  Incomplete starts are excluded from all rates and cash means.
    ``evaluation_trades`` and ``funded_trades`` must already contain verified
    path points in chronological order; no resampling or cost inference occurs.
    """
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (horizon_days, cash_horizon_days)):
        raise ValueError("evaluation and cash horizons must be integer calendar days")
    if horizon_days <= 0 or horizon_days > 30 or cash_horizon_days <= 0:
        raise ValueError("evaluation and cash horizons must be positive")
    if cash_horizon_days < horizon_days:
        raise ValueError("cash horizon cannot end before evaluation horizon")
    if evaluation_config.drawdown_type not in {"intraday", "eod"}:
        raise ValueError("evaluation drawdown_type must be intraday or eod")
    if not isinstance(activation_delay_days, int) or isinstance(activation_delay_days, bool) or activation_delay_days < 1:
        raise ValueError("activation_delay_days must be a positive integer")
    if economic_context not in {"new_purchase", "purchased_untouched"}:
        raise ValueError("unsupported evaluation economic context")
    if funded_config is None:
        raise ValueError("funded_config is required; do not infer funded rules")
    if funded_config.account_size != evaluation_config.account_size:
        raise ValueError("funded and evaluation account sizes must match")
    if funded_contract.account_size != funded_config.account_size:
        raise ValueError("funded lifecycle and funded config account sizes must match")
    if funded_contract.drawdown_mode != evaluation_config.drawdown_type:
        raise ValueError("funded and evaluation drawdown modes must match")
    if funded_contract.firm != "apex" or funded_contract.product != "performance-account":
        raise ValueError("Apex evaluation requires the corresponding Apex performance account")
    if data_end_day is None or isinstance(data_end_day, bool) or not isinstance(data_end_day, (int, np.integer)):
        raise ValueError("data_end_day is required and must be an integer")
    data_end_day = int(data_end_day)
    starts = tuple(start_indices)
    if any(isinstance(value, bool) or not isinstance(value, (int, np.integer)) for value in starts):
        raise ValueError("start_indices must contain integers")
    starts = tuple(int(value) for value in starts)
    if any(not isinstance(value, (bool, np.bool_)) for value in complete_mask):
        raise ValueError("complete_mask must contain booleans")
    mask = tuple(bool(value) for value in complete_mask)
    if len(starts) != len(mask):
        raise ValueError("start_indices and complete_mask must have equal length")
    rows = tuple(evaluation_trades)
    funded = tuple(funded_trades)
    _validate_trade_paths(rows)
    _validate_trade_paths(funded)
    if any(row.session_day > data_end_day for row in (*rows, *funded)):
        raise ValueError("trade paths extend past the declared dataset cutoff")
    additional_costs = tuple(additional_costs)
    attempts: list[AttemptCashResult | None] = []
    passes = failures = expired = 0
    pass_days: list[int] = []
    included: list[AttemptCashResult] = []
    cash_censored = 0
    for start, complete in zip(starts, mask):
        if start < 0 or start >= len(rows):
            raise ValueError("evaluation start index is outside trade paths")
        if not complete:
            attempts.append(None)
            continue
        passed, duration, reason = _classify_eval_start(
            rows, evaluation_config, start, horizon_days=horizon_days
        )
        if passed:
            passes += 1
            pass_days.append(duration)
        elif reason == "evaluation_expired":
            expired += 1
        else:
            failures += 1
        purchase_day = rows[start].session_day
        if purchase_day + cash_horizon_days - 1 > data_end_day:
            raise ValueError("complete evaluation start exceeds the declared cash data horizon")
        decision_day = purchase_day + duration - 1
        handoff_kwargs = dict(
            purchase_day=purchase_day,
            decision_day=decision_day,
            passed=passed,
            evaluation_fee=float(evaluation_fee),
            activation_fee=float(activation_fee),
            activation_delay_days=int(activation_delay_days),
            rule_version=evaluation_rule_version,
            evidence=evidence,
            failed_reason=reason if reason == "evaluation_expired" else "evaluation_failed",
        )
        handoff = EvaluationHandoff(**handoff_kwargs, economic_context=economic_context)
        funded_end = purchase_day + cash_horizon_days - 1
        post_eval = tuple(row for row in funded if row.session_day <= funded_end)
        result = simulate_fresh_attempt(
            handoff,
            (row for row in post_eval if row.session_day >= decision_day + activation_delay_days),
            funded_contract,
            horizon_end_day=funded_end,
            additional_costs=additional_costs,
            # The caller has proven the complete source cutoff through this
            # horizon. A no-trade tail is therefore observed, not censored.
            require_data_through_horizon=False,
            funded_strategy_identity=strategy_identity,
        )
        attempts.append(result)
        included.append(result)
        if result.data_censored:
            cash_censored += 1
    cash_results = [result for result in included if not result.data_censored]
    cash = [result.net_cash for result in cash_results]
    return EvaluationCashBatch(
        attempts=tuple(attempts),
        sample_count=len(included),
        censored_count=sum(not value for value in mask),
        pass_count=passes,
        fail_count=failures,
        expired_count=expired,
        pass_rate=passes / len(included) if included else 0.0,
        avg_days_to_pass=sum(pass_days) / len(pass_days) if pass_days else 0.0,
        cash_censored_count=cash_censored,
        mean_trader_cash_received=sum(r.trader_cash_received for r in cash_results) / len(cash_results) if cash_results else 0.0,
        mean_incremental_prop_costs=sum(r.incremental_prop_costs for r in cash_results) / len(cash_results) if cash_results else 0.0,
        mean_sunk_prop_costs=sum(r.sunk_prop_costs for r in cash_results) / len(cash_results) if cash_results else 0.0,
        mean_net_cash=sum(cash) / len(cash) if cash else 0.0,
        net_cash_distribution=tuple(cash),
    )
