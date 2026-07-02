"""
Degradation Detection

Monitors winner performance over time and flags when strategies degrade
beyond configurable thresholds.
"""

import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class DegradationThresholds:
    """Thresholds for flagging strategy degradation."""

    profit_ratio: float = 0.5  # Current < 50% of original
    sharpe_min: float = 0.5  # Absolute minimum Sharpe
    sharpe_ratio: float = 0.5  # Current < 50% of original
    apex_score_ratio: float = 0.7  # Current < 70% of original
    drawdown_ratio: float = 1.5  # Current > 150% of original
    win_rate_delta: float = 0.10  # Current < original - 10%


@dataclass
class DegradationResult:
    """Result of a degradation check."""

    is_degraded: bool
    reasons: list[str]
    metrics: dict


def check_degradation(
    original: dict,
    current: dict,
    thresholds: Optional[DegradationThresholds] = None,
) -> DegradationResult:
    """Check if a strategy's performance has degraded.

    Args:
        original: Original metrics when winner was discovered
        current: Current re-evaluated metrics
        thresholds: Configurable thresholds

    Returns:
        DegradationResult with flag and reasons
    """
    t = thresholds or DegradationThresholds()
    reasons = []
    metrics = {}

    # Net Profit check
    orig_profit = original.get("net_profit", 0)
    curr_profit = current.get("net_profit", 0)
    if orig_profit > 0:
        profit_ratio = curr_profit / orig_profit
        metrics["profit_ratio"] = round(profit_ratio, 3)
        if profit_ratio < t.profit_ratio:
            reasons.append(
                f"Net profit at {profit_ratio:.0%} of original "
                f"(threshold: {t.profit_ratio:.0%})"
            )

    # Sharpe Ratio check
    orig_sharpe = original.get("sharpe_ratio", 0)
    curr_sharpe = current.get("sharpe_ratio", 0)
    metrics["sharpe_current"] = round(curr_sharpe, 3)

    if curr_sharpe < t.sharpe_min:
        reasons.append(
            f"Sharpe {curr_sharpe:.2f} below minimum {t.sharpe_min}"
        )
    elif orig_sharpe > 0:
        sharpe_ratio = curr_sharpe / orig_sharpe
        metrics["sharpe_ratio"] = round(sharpe_ratio, 3)
        if sharpe_ratio < t.sharpe_ratio:
            reasons.append(
                f"Sharpe at {sharpe_ratio:.0%} of original "
                f"(threshold: {t.sharpe_ratio:.0%})"
            )

    # Apex Score check
    orig_apex = original.get("apex_score", 0)
    curr_apex = current.get("apex_score", 0)
    if orig_apex > 0:
        apex_ratio = curr_apex / orig_apex
        metrics["apex_ratio"] = round(apex_ratio, 3)
        if apex_ratio < t.apex_score_ratio:
            reasons.append(
                f"Apex score at {apex_ratio:.0%} of original "
                f"(threshold: {t.apex_score_ratio:.0%})"
            )

    # Max Drawdown check (higher = worse)
    orig_dd = abs(original.get("max_drawdown", 0))
    curr_dd = abs(current.get("max_drawdown", 0))
    if orig_dd > 0:
        dd_ratio = curr_dd / orig_dd
        metrics["drawdown_ratio"] = round(dd_ratio, 3)
        if dd_ratio > t.drawdown_ratio:
            reasons.append(
                f"Max drawdown at {dd_ratio:.0%} of original "
                f"(threshold: {t.drawdown_ratio:.0%})"
            )

    # Win Rate check
    orig_wr = original.get("win_rate", 0)
    curr_wr = current.get("win_rate", 0)
    metrics["win_rate_current"] = round(curr_wr, 3)
    if orig_wr > 0:
        wr_delta = orig_wr - curr_wr
        metrics["win_rate_delta"] = round(wr_delta, 3)
        if wr_delta > t.win_rate_delta:
            reasons.append(
                f"Win rate dropped {wr_delta:.1%} "
                f"(threshold: {t.win_rate_delta:.1%})"
            )

    return DegradationResult(
        is_degraded=len(reasons) > 0,
        reasons=reasons,
        metrics=metrics,
    )


@dataclass
class HardDegradationThresholds:
    """Thresholds for a HARD degradation — the kill-switch trigger (#836 / H10).

    These are deliberately far more severe than DegradationThresholds (the
    observe-only flag). A seat that trips a hard threshold isn't merely soft — the
    latest re-backtest says it is broken (profit collapsed, Sharpe non-positive, or
    Apex score halved). The kill path is still gated OFF by default
    (``ralph_degradation_auto_disable``) and, when armed, also requires the
    degradation to have persisted across evals — so noise cannot kill a live seat.
    """

    profit_ratio: float = 0.25   # Current net profit < 25% of original
    sharpe_floor: float = 0.0    # Current Sharpe at or below this (non-positive)
    apex_score_ratio: float = 0.5  # Current Apex score < 50% of original
    min_trades: int = 20         # Evidence floor: don't act on a thin re-backtest


@dataclass
class HardDegradationResult:
    """Result of a hard-degradation check."""

    is_hard: bool
    reasons: list[str]
    metrics: dict


def check_hard_degradation(
    original: dict,
    current: dict,
    thresholds: Optional[HardDegradationThresholds] = None,
) -> HardDegradationResult:
    """Check whether a strategy has degraded SEVERELY enough to auto-kill.

    Distinct from ``check_degradation`` (the observe-only flag). A hard result
    requires (a) an evidence floor — the re-backtest produced at least
    ``min_trades`` trades, so we're not acting on a near-empty sample — AND (b) at
    least one severe breach:

      * net profit collapsed below ``profit_ratio`` of original, OR
      * current Sharpe at or below ``sharpe_floor`` (non-positive by default), OR
      * Apex score below ``apex_score_ratio`` of original.

    If the evidence floor is not met the result is NEVER hard (is_hard=False):
    an ambiguous thin sample must not trigger a money-path kill. Callers gate the
    actual disable behind ``ralph_degradation_auto_disable`` (default OFF) and,
    typically, a persistence requirement across evals.
    """
    t = thresholds or HardDegradationThresholds()
    reasons: list[str] = []
    metrics: dict = {}

    total_trades = int(current.get("total_trades", 0) or 0)
    metrics["total_trades"] = total_trades

    # Evidence floor — a thin re-backtest is ambiguous, never a hard kill.
    if total_trades < t.min_trades:
        metrics["evidence_ok"] = False
        return HardDegradationResult(is_hard=False, reasons=[], metrics=metrics)
    metrics["evidence_ok"] = True

    # Net profit collapse.
    orig_profit = original.get("net_profit", 0)
    curr_profit = current.get("net_profit", 0)
    if orig_profit > 0:
        profit_ratio = curr_profit / orig_profit
        metrics["profit_ratio"] = round(profit_ratio, 3)
        if profit_ratio < t.profit_ratio:
            reasons.append(
                f"HARD: net profit at {profit_ratio:.0%} of original "
                f"(kill threshold: {t.profit_ratio:.0%})"
            )

    # Sharpe non-positive (or below floor).
    curr_sharpe = current.get("sharpe_ratio", 0)
    metrics["sharpe_current"] = round(curr_sharpe, 3)
    if curr_sharpe <= t.sharpe_floor:
        reasons.append(
            f"HARD: Sharpe {curr_sharpe:.2f} at/below floor {t.sharpe_floor}"
        )

    # Apex score halved.
    orig_apex = original.get("apex_score", 0)
    curr_apex = current.get("apex_score", 0)
    if orig_apex > 0:
        apex_ratio = curr_apex / orig_apex
        metrics["apex_ratio"] = round(apex_ratio, 3)
        if apex_ratio < t.apex_score_ratio:
            reasons.append(
                f"HARD: Apex score at {apex_ratio:.0%} of original "
                f"(kill threshold: {t.apex_score_ratio:.0%})"
            )

    return HardDegradationResult(
        is_hard=len(reasons) > 0,
        reasons=reasons,
        metrics=metrics,
    )
