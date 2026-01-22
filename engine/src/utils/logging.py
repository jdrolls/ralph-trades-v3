"""
Ralph Trades V3 - Structured Logging

Configures structlog for consistent, JSON-formatted logging.
"""

import sys
import structlog
from datetime import datetime


def configure_logging(level: str = "INFO", json_output: bool = False):
    """
    Configure structlog for the application.

    Args:
        level: Log level (DEBUG, INFO, WARNING, ERROR)
        json_output: If True, output JSON; otherwise pretty console output
    """

    # Shared processors
    shared_processors = [
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
    ]

    if json_output:
        # JSON output for production/log aggregation
        processors = shared_processors + [
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ]
    else:
        # Pretty console output for development
        processors = shared_processors + [
            structlog.dev.ConsoleRenderer(colors=True),
        ]

    # Map level names to integers
    level_map = {
        "DEBUG": 10,
        "INFO": 20,
        "WARNING": 30,
        "ERROR": 40,
    }
    log_level = level_map.get(level.upper(), 20)
    
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = None):
    """Get a logger instance."""
    return structlog.get_logger(name)


class RunContext:
    """
    Context manager for logging a complete run with timing.

    Usage:
        with RunContext(strategy="orb", instrument="NQ") as ctx:
            # Do backtest
            ctx.add("trades", 42)
            ctx.add("profit", 1234.56)
    """

    def __init__(self, **initial_context):
        self.context = initial_context
        self.start_time = None
        self.log = structlog.get_logger()

    def __enter__(self):
        self.start_time = datetime.now()
        self.log.info("run_started", **self.context)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        duration_ms = (datetime.now() - self.start_time).total_seconds() * 1000
        self.context["duration_ms"] = round(duration_ms, 1)

        if exc_type:
            self.context["error"] = str(exc_val)
            self.log.error("run_failed", **self.context)
        else:
            self.log.info("run_completed", **self.context)

        return False  # Don't suppress exceptions

    def add(self, key: str, value):
        """Add a value to the run context."""
        self.context[key] = value
