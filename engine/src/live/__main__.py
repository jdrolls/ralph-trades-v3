"""
Entry point for the live trading executor.

Usage:
    python -m src.live

Runs the StrategyExecutor which:
1. Loads enabled strategies from live_strategies table
2. Monitors for signals using the same strategy logic as backtesting
3. Executes trades via Tradovate API
4. Faithful execution - strategies run exactly as backtested
"""

import asyncio
import logging
import sys

from src.live.executor import start_executor
from src.utils.logging import configure_logging


def main():
    configure_logging()
    log = logging.getLogger(__name__)

    log.info("ralph_live_executor_starting")
    print("Ralph Live Executor starting...", flush=True)

    try:
        asyncio.run(start_executor())
    except KeyboardInterrupt:
        log.info("ralph_live_executor_stopped_by_user")
    except Exception as e:
        log.error("ralph_live_executor_fatal: error=%s", str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
