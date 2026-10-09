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
import json
import logging
import os
import sys
import time

from src.live.executor import start_executor
from src.utils.log_hygiene import apply_log_hygiene

# #1499: Crash-loop detection constants.
# A crash-stamp file records the timestamps of recent fatal exits.
# On startup, if >=CRASH_LOOP_THRESHOLD exits occurred within
# CRASH_LOOP_WINDOW_SEC, fire a Telegram alert before proceeding.
CRASH_STAMP_PATH = "/tmp/ralph-live-crash-stamps.json"
CRASH_LOOP_THRESHOLD = 3
CRASH_LOOP_WINDOW_SEC = 600  # 10 minutes


def _read_crash_stamps() -> list[float]:
    """Read recent crash timestamps from the stamp file."""
    try:
        with open(CRASH_STAMP_PATH) as f:
            stamps = json.load(f)
        if isinstance(stamps, list):
            return [float(s) for s in stamps]
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        pass
    return []


def _write_crash_stamps(stamps: list[float]) -> None:
    """Write crash timestamps, keeping only those within the window."""
    cutoff = time.time() - CRASH_LOOP_WINDOW_SEC
    recent = [s for s in stamps if s > cutoff]
    try:
        with open(CRASH_STAMP_PATH, "w") as f:
            json.dump(recent, f)
    except OSError:
        pass


def _record_crash() -> None:
    """Append the current time to the crash-stamp file."""
    stamps = _read_crash_stamps()
    stamps.append(time.time())
    _write_crash_stamps(stamps)


def _check_crash_loop(log: logging.Logger) -> None:
    """If recent crashes exceed the threshold, fire a Telegram alert.

    #1499: The executor crash-looped for 8.5h / 490 fatals and no alert
    reached the operator.  This detector runs at the earliest possible
    moment (before load_strategies) and alerts on >=3 crashes in 10 min.
    """
    stamps = _read_crash_stamps()
    cutoff = time.time() - CRASH_LOOP_WINDOW_SEC
    recent = [s for s in stamps if s > cutoff]

    if len(recent) < CRASH_LOOP_THRESHOLD:
        return

    msg = (
        f"ralph_live_executor_crash_loop_detected: "
        f"{len(recent)} crashes in last {CRASH_LOOP_WINDOW_SEC}s "
        f"(threshold={CRASH_LOOP_THRESHOLD})"
    )
    log.critical(msg)

    # Best-effort Telegram alert via notify.sh (the only sanctioned chokepoint).
    # Failure must not prevent the executor from attempting to start.
    try:
        import subprocess

        script_dir = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "scripts"
        )
        notify_sh = os.path.join(script_dir, "notify.sh")
        if os.path.isfile(notify_sh):
            subprocess.run(
                [
                    "bash", notify_sh,
                    "--type", "executor_crash_loop",
                    "--subject", "ralph-live",
                    "--severity", "CRITICAL",
                    "--source", "engine/src/live/__main__.py",
                    "--message", (
                        f"🔄 CRASH LOOP: ralph-live has crashed "
                        f"{len(recent)} times in the last "
                        f"{CRASH_LOOP_WINDOW_SEC // 60} minutes. "
                        f"Attempting restart #{len(recent) + 1}."
                    ),
                ],
                timeout=15,
                capture_output=True,
            )
    except Exception as e:
        log.warning("crash_loop_alert_delivery_failed: %s", str(e))


def _configure_logging() -> None:
    """Configure stdlib logging so executor/tradovate modules output to stdout
    (systemd captures stdout → live-executor.log).

    #2117: httpx logs every request URL at INFO, and two of our URLs carry
    credentials (Telegram bot token, CrossTrade webhook secret path).
    ``apply_log_hygiene`` raises httpx/httpcore to WARNING and redacts those
    secrets from any message or traceback that still reaches the journal.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    apply_log_hygiene()


def main():
    _configure_logging()
    log = logging.getLogger(__name__)

    log.info("ralph_live_executor_starting")

    # #1499: Check for crash-loop condition before attempting startup.
    _check_crash_loop(log)

    try:
        asyncio.run(start_executor())
    except KeyboardInterrupt:
        log.info("ralph_live_executor_stopped_by_user")
    except Exception as e:
        log.error("ralph_live_executor_fatal: error=%s", str(e), exc_info=True)
        _record_crash()
        sys.exit(1)


if __name__ == "__main__":
    main()
