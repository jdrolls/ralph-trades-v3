"""
Strategy Executor

The core live trading loop. Loads enabled strategies from the database,
monitors for signals, and executes trades via Tradovate.

Core Principle: Faithful execution - strategies run exactly as backtested.
No special handling, no interference, no "improvements."
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, date, time
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

from src.database.connection import get_db
from src.database.models import Winner, Instrument
from src.live.risk import RiskManager, RiskLimits
from src.live.session import SessionConfig, get_session_config
from src.config import MINI_INSTRUMENT_MAP
from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.contracts import ContractManager
from src.tradovate.data import TradovateDataFetcher
from src.tradovate.trading import TradovateTrader

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")


@dataclass
class LiveStrategy:
    """A strategy enabled for live trading."""

    id: int  # live_strategies.id
    winner_id: str  # UUID
    strategy_type_id: str
    instrument_id: str
    parameters: dict
    sim_account_id: int
    tradovate_account_id: int
    contract_size: float = 1.0
    max_positions: Optional[int] = None
    daily_loss_limit: Optional[float] = None
    max_drawdown: float = 2000.0
    session: Optional[SessionConfig] = None

    # Runtime state
    current_position: int = 0
    daily_pnl: float = 0.0
    total_pnl: float = 0.0
    last_signal_time: Optional[datetime] = None
    last_trade_date: Optional[date] = None

    # Tradovate contract ID (resolved at startup)
    contract_id: Optional[int] = None

    # V4.0.4: Translated instrument/quantity for fractional contract sizes
    # When contract_size < 1.0 on a has-mini instrument, we trade the mini instead
    live_instrument_id: Optional[str] = None
    live_quantity: Optional[int] = None


class StrategyExecutor:
    """Main live trading execution loop."""

    def __init__(
        self,
        tick_interval_ms: int = 1000,
        global_max_positions: int = 10,
        global_daily_loss_limit: float = 5000.0,
    ):
        self.tick_interval = tick_interval_ms / 1000.0
        self.running = False
        self.strategies: list[LiveStrategy] = []

        # Tradovate clients
        self.auth = TradovateAuth()
        self.client = TradovateClient(self.auth)
        self.trader = TradovateTrader(self.client)
        self.contracts = ContractManager(self.client)
        self.fetcher = TradovateDataFetcher(self.client)

        # Risk manager
        self.risk = RiskManager(
            RiskLimits(
                max_global_positions=global_max_positions,
                global_daily_loss_limit=global_daily_loss_limit,
            )
        )

        # Strategy modules (lazy loaded)
        self._strategy_modules: dict[str, object] = {}

    async def load_strategies(self) -> None:
        """Load enabled strategies from database."""
        from sqlalchemy import text

        with get_db() as db:
            rows = db.execute(
                text("""
                    SELECT ls.id, ls.winner_id, w.strategy_type_id, w.instrument_id,
                           w.parameters, ls.sim_account_id, sa.tradovate_account_id,
                           ls.contract_size, ls.max_positions, ls.daily_loss_limit,
                           ls.max_drawdown, ls.session_start, ls.session_end,
                           ls.trading_days, ls.current_position, ls.daily_pnl,
                           ls.total_pnl
                    FROM live_strategies ls
                    JOIN winners w ON w.id = ls.winner_id
                    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                    WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
                """)
            ).fetchall()

        self.strategies = []
        for row in rows:
            session = get_session_config(
                session_start=row.session_start,
                session_end=row.session_end,
                trading_days=row.trading_days,
            )

            strat = LiveStrategy(
                id=row.id,
                winner_id=str(row.winner_id),
                strategy_type_id=row.strategy_type_id,
                instrument_id=row.instrument_id,
                parameters=row.parameters or {},
                sim_account_id=row.sim_account_id,
                tradovate_account_id=row.tradovate_account_id,
                contract_size=float(row.contract_size or 1.0),
                max_positions=row.max_positions,  # None = no limit (faithful execution)
                daily_loss_limit=float(row.daily_loss_limit) if row.daily_loss_limit is not None else None,
                max_drawdown=float(row.max_drawdown or 2000),
                session=session,
                current_position=row.current_position or 0,
                daily_pnl=float(row.daily_pnl or 0),
                total_pnl=float(row.total_pnl or 0),
            )

            # V4.0.4: Translate fractional contract_size to mini instrument
            if strat.contract_size < 1.0 and strat.instrument_id in MINI_INSTRUMENT_MAP:
                mini_id = MINI_INSTRUMENT_MAP[strat.instrument_id]
                mini_qty = int(round(strat.contract_size * 10))
                if mini_qty > 0:
                    strat.live_instrument_id = mini_id
                    strat.live_quantity = mini_qty
                    log.info(
                        "instrument_translated: strategy_id=%d %s x%.1f → %s x%d",
                        strat.id, strat.instrument_id, strat.contract_size,
                        mini_id, mini_qty,
                    )
                else:
                    log.error(
                        "invalid_mini_quantity: strategy_id=%d contract_size=%f → qty=0, skipping",
                        strat.id, strat.contract_size,
                    )
                    continue

            # Resolve Tradovate contract ID (use translated instrument if applicable)
            resolve_instrument = strat.live_instrument_id or strat.instrument_id
            contract_id = await self.contracts.get_contract_id(resolve_instrument)
            strat.contract_id = contract_id

            self.strategies.append(strat)

        log.info("strategies_loaded: count=%d", len(self.strategies))

    def _get_strategy_module(self, strategy_type_id: str):
        """Lazy-load a strategy module."""
        if strategy_type_id not in self._strategy_modules:
            from src.strategies import STRATEGY_REGISTRY

            if strategy_type_id in STRATEGY_REGISTRY:
                self._strategy_modules[strategy_type_id] = STRATEGY_REGISTRY[
                    strategy_type_id
                ]
            else:
                log.error("strategy_not_found: strategy_type_id=%s", strategy_type_id)
                return None
        return self._strategy_modules[strategy_type_id]

    async def generate_signal(self, strategy: LiveStrategy) -> Optional[dict]:
        """Generate a trading signal for a strategy.

        Uses the same strategy logic as backtesting - faithful execution.
        """
        module = self._get_strategy_module(strategy.strategy_type_id)
        if module is None:
            return None

        # Fetch recent bar data
        lookback_bars = 500  # Enough for most indicators
        now = datetime.utcnow()
        start = now - pd.Timedelta(hours=lookback_bars)

        try:
            df = await self.fetcher.fetch_bars(
                strategy.instrument_id, start, now
            )
        except Exception as e:
            log.error(
                "data_fetch_failed: strategy=%s instrument=%s error=%s",
                strategy.strategy_type_id,
                strategy.instrument_id,
                str(e),
            )
            return None

        if df.empty or len(df) < 50:
            return None

        # Run strategy's generate_signals method (same as backtest)
        try:
            signals = module.generate_signals(df, strategy.parameters)
        except Exception as e:
            log.error(
                "signal_generation_failed: strategy=%s error=%s",
                strategy.strategy_type_id,
                str(e),
            )
            return None

        # Check the latest bar for a signal
        if signals.empty:
            return None

        last = signals.iloc[-1]
        if last.get("entry_long", False):
            return {"action": "Buy", "reason": "entry_long"}
        elif last.get("entry_short", False):
            return {"action": "Sell", "reason": "entry_short"}

        return None

    async def execute_signal(self, strategy: LiveStrategy, signal: dict) -> None:
        """Execute a trading signal."""
        if strategy.contract_id is None:
            log.error("no_contract_id: strategy_id=%d", strategy.id)
            return

        action = signal["action"]
        # V4.0.4: Use translated quantity if available (fractional → mini)
        quantity = strategy.live_quantity or int(strategy.contract_size)
        if quantity <= 0:
            log.error(
                "zero_quantity: strategy_id=%d contract_size=%f — skipping",
                strategy.id, strategy.contract_size,
            )
            return
        tp_ticks = int(strategy.parameters.get("tp_ticks", 0))
        sl_ticks = int(strategy.parameters.get("sl_ticks", 0))

        log.info(
            "executing_signal: strategy_id=%d instrument=%s action=%s quantity=%d tp_ticks=%d sl_ticks=%d reason=%s",
            strategy.id,
            strategy.instrument_id,
            action,
            quantity,
            tp_ticks,
            sl_ticks,
            signal["reason"],
        )

        if tp_ticks > 0 and sl_ticks > 0:
            result = await self.trader.place_bracket(
                account_id=strategy.tradovate_account_id,
                contract_id=strategy.contract_id,
                action=action,
                quantity=quantity,
                take_profit_ticks=tp_ticks,
                stop_loss_ticks=sl_ticks,
            )
        else:
            result = await self.trader.place_order(
                account_id=strategy.tradovate_account_id,
                contract_id=strategy.contract_id,
                action=action,
                order_type="Market",
                quantity=quantity,
            )

        # Update state
        if action == "Buy":
            strategy.current_position += quantity
        else:
            strategy.current_position -= quantity

        strategy.last_signal_time = datetime.utcnow()
        strategy.last_trade_date = datetime.now(ET).date()

        # Persist state to DB
        self._save_strategy_state(strategy)

        # Record order in live_orders table
        self._record_order(strategy, signal, result)

    def _save_strategy_state(self, strategy: LiveStrategy) -> None:
        """Persist strategy runtime state to database."""
        from sqlalchemy import text

        with get_db() as db:
            db.execute(
                text("""
                    UPDATE live_strategies
                    SET current_position = :pos, daily_pnl = :dpnl,
                        total_pnl = :tpnl, last_signal_time = :lst,
                        last_trade_date = :ltd, updated_at = NOW()
                    WHERE id = :id
                """),
                {
                    "id": strategy.id,
                    "pos": strategy.current_position,
                    "dpnl": strategy.daily_pnl,
                    "tpnl": strategy.total_pnl,
                    "lst": strategy.last_signal_time,
                    "ltd": strategy.last_trade_date,
                },
            )

    def _record_order(self, strategy: LiveStrategy, signal: dict, result) -> None:
        """Record an order in the live_orders table."""
        from sqlalchemy import text

        order_id = getattr(result, "order_id", 0) or getattr(
            result, "entry_order_id", 0
        )
        status = getattr(result, "status", "Unknown")

        with get_db() as db:
            db.execute(
                text("""
                    INSERT INTO live_orders
                    (live_strategy_id, tradovate_order_id, contract_symbol,
                     action, order_type, quantity, status, signal_reason)
                    VALUES (:sid, :oid, :sym, :act, :otype, :qty, :status, :reason)
                """),
                {
                    "sid": strategy.id,
                    "oid": order_id,
                    "sym": strategy.live_instrument_id or strategy.instrument_id,
                    "act": signal["action"],
                    "otype": "Bracket" if "tp_ticks" in strategy.parameters else "Market",
                    "qty": strategy.live_quantity or int(strategy.contract_size),
                    "status": status,
                    "reason": signal.get("reason", ""),
                },
            )

    async def run(self) -> None:
        """Main execution loop."""
        self.running = True
        await self.load_strategies()

        if not self.strategies:
            log.warning("no_live_strategies_enabled")
            return

        log.info(
            "executor_starting: strategies=%d tick_interval=%s",
            len(self.strategies),
            self.tick_interval,
        )

        last_daily_reset = datetime.now(ET).date()

        while self.running:
            try:
                # Daily reset check
                today = datetime.now(ET).date()
                if today != last_daily_reset:
                    self.risk.reset_daily()
                    for s in self.strategies:
                        s.daily_pnl = 0.0
                    last_daily_reset = today

                # Update global risk state
                total_pos = sum(abs(s.current_position) for s in self.strategies)
                total_pnl = sum(s.daily_pnl for s in self.strategies)
                self.risk.update_global_state(total_pos, total_pnl)

                for strategy in self.strategies:
                    # Check session
                    if strategy.session and not strategy.session.can_enter():
                        # If session is active but near close, flatten
                        if (
                            strategy.session.is_active()
                            and strategy.session.should_flatten()
                            and strategy.current_position != 0
                        ):
                            log.info(
                                "session_close_flattening: strategy_id=%d",
                                strategy.id,
                            )
                            await self.trader.flatten_position(
                                strategy.tradovate_account_id,
                                strategy.contract_id,
                            )
                            strategy.current_position = 0
                            self._save_strategy_state(strategy)
                        continue

                    # Check risk
                    can_trade, reason = self.risk.can_trade(
                        strategy_id=strategy.id,
                        current_position=strategy.current_position,
                        daily_pnl=strategy.daily_pnl,
                        total_pnl=strategy.total_pnl,
                        max_positions=strategy.max_positions,
                        daily_loss_limit=strategy.daily_loss_limit,
                        max_drawdown=strategy.max_drawdown,
                    )

                    if not can_trade:
                        continue

                    # Generate signal
                    signal = await self.generate_signal(strategy)
                    if signal:
                        await self.execute_signal(strategy, signal)

            except Exception as e:
                log.error("executor_loop_error: error=%s", str(e))

            await asyncio.sleep(self.tick_interval)

    async def stop(self) -> None:
        """Stop the execution loop."""
        self.running = False
        await self.client.close()
        log.info("executor_stopped")


async def start_executor():
    """Entry point for starting the live trading executor."""
    from src.config import get_settings

    settings = get_settings()
    tick_interval = getattr(settings, "ralph_live_tick_interval_ms", 1000)
    max_positions = getattr(settings, "ralph_live_max_global_positions", 10)
    daily_limit = getattr(settings, "ralph_live_global_daily_loss_limit", 5000)

    executor = StrategyExecutor(
        tick_interval_ms=tick_interval,
        global_max_positions=max_positions,
        global_daily_loss_limit=daily_limit,
    )

    await executor.run()
