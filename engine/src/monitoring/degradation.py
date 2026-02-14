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
