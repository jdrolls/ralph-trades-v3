"""Fee-independent evaluation suitability evidence."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from typing import Sequence

from src.core.pa_lifecycle import TradePath
from src.core.evaluation_lifecycle import _validate_trade_paths
from src.utils.trading_calendar import count_trading_days


@dataclass(frozen=True, kw_only=True)
class TimedTradePath(TradePath):
    """A verified path with a session for every chronological equity point."""
    entry_session_day: int
    point_session_days: tuple[int, ...]
    closed: bool = True


@dataclass(frozen=True)
class EvaluationStart:
    decision_day: int
    status: str
    reason: str
    pass_duration_calendar_days: int | None
    pass_duration_trading_sessions: int | None
    max_drawdown: float


@dataclass(frozen=True)
class DeadlineProbability:
    deadline_trading_sessions: int
    observed_count: int
    passed_count: int
    censored_count: int
    lower_bound: float
    upper_bound: float


@dataclass(frozen=True)
class EvaluationQuality:
    starts: tuple[EvaluationStart, ...]
    complete_count: int
    censored_count: int
    pass_count: int
    failure_count: int
    expired_count: int
    deadlines: tuple[DeadlineProbability, ...]
    nonoverlapping_block_count: int
    block_horizon_days: int


def _validate_config(config) -> None:
    for name in ("account_size", "trailing_drawdown", "profit_target"):
        if not hasattr(config, name):
            raise ValueError(f"evaluation config missing {name}")
    if config.drawdown_type not in {"intraday", "eod"}:
        raise ValueError("drawdown_type must be intraday or eod")
    for name in ("account_size", "trailing_drawdown", "profit_target"):
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"evaluation config {name} must be positive finite numeric")
    daily_loss_limit = getattr(config, "daily_loss_limit", 0)
    if isinstance(daily_loss_limit, bool) or not isinstance(daily_loss_limit, (int, float)) or not math.isfinite(daily_loss_limit) or daily_loss_limit < 0:
        raise ValueError("daily loss limit must be finite nonnegative numeric")


def _replay_start(rows: Sequence[TradePath], start: int, config, decision_day: int,
                  horizon_days: int) -> EvaluationStart:
    balance = float(config.account_size)
    peak = balance
    floor = balance - float(config.trailing_drawdown)
    max_dd = 0.0
    current_session = decision_day
    day_pnl = 0.0
    paused = False
    session_open_equity = balance
    last_equity = balance
    daily_profits: dict[int, float] = {}

    def target_result(terminal_day: int, max_drawdown: float) -> EvaluationStart | None:
        total_profit = balance - float(config.account_size)
        if total_profit < float(config.profit_target):
            return None
        consistency = float(getattr(config, "eval_consistency_threshold", 0))
        max_day = max(daily_profits.values()) if daily_profits else 0.0
        threshold = total_profit * consistency
        consistency_failed = consistency > 0 and daily_profits and (
            max_day > threshold
            or (bool(getattr(config, "eval_consistency_equality_fails", False))
                and max_day >= threshold)
        )
        if consistency_failed:
            return EvaluationStart(decision_day, "failed", "consistency", None, None, max_drawdown)
        return EvaluationStart(
            decision_day, "passed", "target_reached",
            terminal_day - decision_day + 1,
            count_trading_days(date.fromordinal(decision_day), date.fromordinal(terminal_day)),
            max_drawdown,
        )

    for row in rows[start:]:
        if isinstance(row, TimedTradePath):
            # A fresh account waits for the next new strategy trade. It never
            # inherits the simulated P&L of an already-open historical position.
            if row.entry_session_day < decision_day:
                continue
            if row.entry_session_day - decision_day + 1 > horizon_days:
                break
            completed = True
            for point, point_day in zip(row.path_points, row.point_session_days):
                if point_day - decision_day + 1 > horizon_days:
                    completed = False
                    break
                if point_day != current_session:
                    if config.drawdown_type == "eod" and last_equity > peak:
                        peak = last_equity
                        floor = max(floor, peak - float(config.trailing_drawdown))
                    current_session = point_day
                    session_open_equity = last_equity
                    day_pnl = 0.0
                    paused = False
                if paused:
                    completed = False
                    break
                equity = balance + float(point)
                max_dd = max(max_dd, peak - equity)
                if equity <= floor:
                    return EvaluationStart(decision_day, 'failed', 'drawdown', None, None, max_dd)
                if config.drawdown_type == "intraday" and equity > peak:
                    peak = equity
                    floor = max(floor, peak - float(config.trailing_drawdown))
                daily_loss_limit = float(getattr(config, "daily_loss_limit", 0))
                if daily_loss_limit > 0 and equity - session_open_equity <= -daily_loss_limit:
                    # Match the established non-timed simulator: flatten at the
                    # limit and ignore the rest of that session, then resume on
                    # the next independent strategy trade.
                    daily_profits[point_day] = daily_profits.get(point_day, 0.0) + equity - balance
                    balance = equity
                    last_equity = equity
                    day_pnl = equity - session_open_equity
                    paused = True
                    completed = False
                    break
                last_equity = equity
            if not completed or not row.closed:
                if paused:
                    continue
                break
            balance += float(row.terminal_profit)
            daily_profits[row.session_day] = daily_profits.get(row.session_day, 0.0) + float(row.terminal_profit)
            last_equity = balance
            day_pnl = balance - session_open_equity
            terminal = target_result(row.session_day, max_dd)
            if terminal is not None:
                return terminal
            continue
        if row.session_day < decision_day:
            continue
        elapsed = row.session_day - decision_day + 1
        if elapsed > horizon_days:
            break
        if row.session_day != current_session:
            if config.drawdown_type == "eod" and balance > peak:
                peak = balance
                floor = max(floor, peak - float(config.trailing_drawdown))
            current_session, day_pnl, paused = row.session_day, 0.0, False
        if paused:
            continue
        for point in row.path_points:
            equity = balance + float(point)
            max_dd = max(max_dd, peak - equity)
            if equity <= floor:
                return EvaluationStart(decision_day, "failed", "drawdown", None, None, max_dd)
            if config.drawdown_type == "intraday" and equity > peak:
                peak = equity
                floor = max(floor, peak - float(config.trailing_drawdown))
            if config.drawdown_type == "eod" and getattr(config, "daily_loss_limit", 0) > 0 \
                    and day_pnl + point <= -float(config.daily_loss_limit):
                balance += float(point)
                day_pnl += float(point)
                paused = True
                break
        else:
            balance += float(row.terminal_profit)
            day_pnl += float(row.terminal_profit)
            daily_profits[row.session_day] = daily_profits.get(row.session_day, 0.0) + float(row.terminal_profit)
            if balance <= floor:
                return EvaluationStart(decision_day, "failed", "drawdown", None, None, max_dd)
            terminal = target_result(row.session_day, max_dd)
            if terminal is not None:
                return terminal
    return EvaluationStart(decision_day, "expired", "evaluation_expired", None, None, max_dd)


def _block_count(decision_days: Sequence[int], horizon_days: int) -> int:
    count, last = 0, None
    for day in sorted(set(int(value) for value in decision_days)):
        if last is None or day - last >= horizon_days:
            count, last = count + 1, day
    return count


def evaluate_quality(
    trade_paths: Sequence[TradePath],
    decision_session_ordinals: Sequence[int],
    config,
    *,
    data_end_day: int,
    horizon_days: int = 30,
    deadlines: Sequence[int] = (3, 5, 10),
) -> EvaluationQuality:
    """Replay explicit decision days and retain right-censored starts.

    Censored starts remain in deadline denominators.  Each deadline therefore
    reports conservative lower/upper bounds rather than pretending censoring is
    failure or success.  Decision days are never inferred from first trades.
    """
    _validate_config(config)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (horizon_days, data_end_day)) or horizon_days <= 0 or not 1 <= data_end_day <= date.max.toordinal():
        raise ValueError("horizon_days and data_end_day must be positive")
    rows = tuple(trade_paths)
    _validate_trade_paths(rows)
    for row in rows:
        if isinstance(row, TimedTradePath):
            days = row.point_session_days
            if len(days) != len(row.path_points) or not days or any(type(day) is not int for day in days) \
                    or type(row.entry_session_day) is not int or row.entry_session_day < 1 \
                    or days[0] < row.entry_session_day or days[-1] != row.session_day \
                    or any(a > b for a, b in zip(days, days[1:])):
                raise ValueError('invalid timed equity path session alignment')
    if any(isinstance(day, bool) or not isinstance(day, int) for day in decision_session_ordinals):
        raise ValueError("decision session ordinals must be integers")
    starts = tuple(int(day) for day in decision_session_ordinals)
    if any(day < 1 or day > data_end_day for day in starts):
        raise ValueError("decision session ordinals must be positive")
    if not starts:
        raise ValueError("at least one observed decision session is required")
    if len(set(starts)) != len(starts):
        raise ValueError("decision session ordinals must be unique")
    results = []
    for decision_day in starts:
        first = next((i for i, row in enumerate(rows) if row.session_day >= decision_day), None)
        available_days = min(horizon_days, data_end_day - decision_day + 1)
        item = (_replay_start(rows, first, config, decision_day, available_days)
                if first is not None else EvaluationStart(decision_day, "expired", "no_trades_observed", None, None, 0.0))
        # A prefix that reaches a terminal outcome is observed even when the
        # later part of the requested horizon is unavailable.
        if available_days < horizon_days and item.status == "expired":
            item = EvaluationStart(decision_day, "censored", "source_cutoff", None, None, item.max_drawdown)
        results.append(item)
    complete = [item for item in results if item.status != "censored"]
    deadline_results = []
    total = len(results)
    for deadline in deadlines:
        if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline <= 0:
            raise ValueError("deadlines must be positive")
        passed = sum(item.status == "passed" and item.pass_duration_trading_sessions is not None
                     and item.pass_duration_trading_sessions <= deadline for item in results)
        unknown = sum(item.status == "censored" and
                      count_trading_days(date.fromordinal(item.decision_day),
                                         date.fromordinal(min(data_end_day, item.decision_day + horizon_days - 1))) < deadline
                      for item in results)
        observed = total - unknown
        deadline_results.append(DeadlineProbability(int(deadline), observed, passed, unknown,
            passed / total if total else 0.0, (passed + unknown) / total if total else 0.0))
    complete_starts = [item.decision_day for item in complete]
    return EvaluationQuality(tuple(results), len(complete), total - len(complete),
        sum(item.status == "passed" for item in complete), sum(item.status == "failed" for item in complete),
        sum(item.status == "expired" for item in complete), tuple(deadline_results),
        _block_count(complete_starts, horizon_days), horizon_days)
