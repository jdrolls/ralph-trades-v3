"""Shared proxy semantics for recent, forward and full-window evidence."""
from __future__ import annotations

import math


def proxy_score(net_profit: float, max_drawdown: float, total_trades: int) -> float | None:
    """Insufficient observations are unknown; observed losses score zero.

    Ten trades is the existing display convention, not a validated threshold
    for recommending a strategy. Discovery separately declares its policy.
    """
    if (isinstance(total_trades, bool) or not math.isfinite(total_trades)
            or total_trades < 0 or int(total_trades) != total_trades
            or not math.isfinite(net_profit) or not math.isfinite(max_drawdown)
            or max_drawdown < 0):
        raise ValueError("performance evidence requires finite valid metrics")
    if total_trades < 10:
        return None
    if max_drawdown == 0:
        return 100.0 if net_profit > 0 else 0.0
    return float(max(0.0, min(100.0, net_profit / max_drawdown * 20)))
