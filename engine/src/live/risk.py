"""
Risk Manager

Account-level safety rails only. Does NOT modify strategy behavior.

Per PRD Core Principle: "The #1 goal of live trading is to execute
strategies exactly as they were backtested."

Risk management exists to:
- Prevent account blowup (sim account that Apex copies)
- Enforce position limits
- Emergency shutoff on catastrophic drawdown
"""

import logging
import time
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class RiskLimits:
    """Risk limits for a live strategy."""

    max_positions: int = 1
    daily_loss_limit: float = 500.0
    max_drawdown: float = 2000.0
    max_global_positions: int = 10
    global_daily_loss_limit: float = 5000.0


class RiskManager:
    """Account-level safety rails. Does not modify strategy behavior."""

    def __init__(self, global_limits: Optional[RiskLimits] = None):
        self.global_limits = global_limits or RiskLimits()
        self._disabled_strategies: set[int] = set()
        self._global_daily_pnl: float = 0.0
        self._global_position_count: int = 0
        self._last_limit_log: dict[int, float] = {}  # strategy_id -> last log time

    def can_trade(
        self,
        strategy_id: int,
        current_position: int,
        daily_pnl: float,
        total_pnl: float,
        max_positions: Optional[int],
        daily_loss_limit: Optional[float],
        max_drawdown: float,
    ) -> tuple[bool, str]:
        """Check if a strategy is allowed to trade.

        Returns:
            (can_trade, reason) - reason is empty if can_trade is True

        Note: max_positions and daily_loss_limit are optional. When None,
        those checks are skipped to allow faithful backtest execution.
        Only max_drawdown (emergency shutoff) is always enforced.
        """
        # Strategy has been emergency-disabled
        if strategy_id in self._disabled_strategies:
            return False, "emergency_disabled"

        # Strategy daily loss limit (skip if not set or zero — faithful execution).
        # daily_loss_limit=0 means "no limit configured"; treat same as None.
        if daily_loss_limit is not None and daily_loss_limit > 0 and daily_pnl <= -daily_loss_limit:
            now = time.time()
            last = self._last_limit_log.get(strategy_id, 0)
            if now - last >= 300:  # Log at most once per 5 minutes
                log.warning(
                    "daily_loss_limit_hit: strategy_id=%d daily_pnl=%s limit=%s",
                    strategy_id,
                    daily_pnl,
                    -daily_loss_limit,
                )
                self._last_limit_log[strategy_id] = now
            return False, "daily_loss_limit"

        # Strategy position limit (skip if not set — faithful execution)
        if max_positions is not None and abs(current_position) >= max_positions:
            return False, "max_positions"

        # Catastrophic drawdown - emergency disable
        if total_pnl <= -max_drawdown:
            log.error(
                "max_drawdown_hit_disabling: strategy_id=%d total_pnl=%s max_drawdown=%s",
                strategy_id,
                total_pnl,
                -max_drawdown,
            )
            self.disable_strategy(strategy_id)
            return False, "max_drawdown_circuit_breaker"

        # Global position limit
        if self._global_position_count >= self.global_limits.max_global_positions:
            return False, "global_position_limit"

        # Global daily loss limit
        if self._global_daily_pnl <= -self.global_limits.global_daily_loss_limit:
            log.error(
                "global_daily_loss_limit_hit: global_pnl=%s limit=%s",
                self._global_daily_pnl,
                -self.global_limits.global_daily_loss_limit,
            )
            return False, "global_daily_loss_limit"

        return True, ""

    def disable_strategy(self, strategy_id: int) -> None:
        """Emergency-disable a strategy."""
        self._disabled_strategies.add(strategy_id)
        log.warning("strategy_disabled: strategy_id=%d", strategy_id)

    def enable_strategy(self, strategy_id: int) -> None:
        """Re-enable a previously disabled strategy."""
        self._disabled_strategies.discard(strategy_id)
        log.info("strategy_re_enabled: strategy_id=%d", strategy_id)

    def update_global_state(
        self, total_positions: int, total_daily_pnl: float
    ) -> None:
        """Update global tracking state."""
        self._global_position_count = total_positions
        self._global_daily_pnl = total_daily_pnl

    def reset_daily(self) -> None:
        """Reset daily counters (call at start of new trading day)."""
        self._global_daily_pnl = 0.0
        log.info("risk_daily_reset")

    def is_disabled(self, strategy_id: int) -> bool:
        """Check if a strategy has been emergency-disabled."""
        return strategy_id in self._disabled_strategies
