"""
Daily Data Refresh Pipeline

Runs after market close (~6 PM ET) to:
1. Fetch today's bars for all active instruments from Tradovate
2. Append to parquet cache
3. Validate data integrity
4. Optionally trigger winner re-evaluation

Silent-failure prevention (issue #371):
- "success" is counted ONLY when bars were actually written this cycle
  (bars_written > 0), NOT on attempt completion. Tradovate returning
  no_bars_returned for every symbol previously still incremented success.
- If a cycle returns 0 bars across ALL symbols, a Telegram alert is posted
  with HTTP status-code branching (see feedback_curl_silent_telegram_failure.md).
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta

from src.config import get_settings
from src.database.connection import get_db
from src.database.models import Instrument
from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.data import TradovateDataFetcher

log = logging.getLogger(__name__)

# Telegram config from environment (mirrors eval_threshold_monitor.py pattern).
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10


def send_telegram_alert(message: str) -> None:
    """POST to Telegram with HTTP-code branching.

    Per feedback_curl_silent_telegram_failure.md — never trust requests.post()
    silently. Capture status_code and log loudly on non-200 so a broken
    Telegram channel cannot itself become a silent-failure surface.

    No parse_mode: a stray `<` in a symbol name or error body would otherwise
    cause Telegram to return 400 and lose the alert (same hazard documented
    in eval_threshold_monitor.send_telegram).
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return
    # Local import so the rest of the job runs even if `requests` is unavailable
    # in some restricted env (the pre-existing code did not depend on it).
    try:
        import requests
    except ImportError:  # pragma: no cover
        log.warning("telegram_send_skipped: requests library not available")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
            },
            timeout=TELEGRAM_HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            log.error(
                "telegram_send_non_200: status=%d body=%s",
                resp.status_code,
                resp.text[:300],
            )
        else:
            log.debug("telegram_send_ok")
    except Exception as exc:
        log.warning("telegram_send_exception: %s", exc)


def _bars_in_cache(fetcher: TradovateDataFetcher, symbol: str) -> int:
    """Return current bar count in the symbol's parquet cache, or 0 if absent."""
    try:
        validation = fetcher.validate_cache(symbol)
    except Exception as exc:
        log.debug("cache_bar_count_failed: symbol=%s error=%s", symbol, exc)
        return 0
    if not validation.get("valid"):
        return 0
    return int(validation.get("bars") or 0)


async def run_daily_refresh(
    backfill_days: int = 1,
    instruments: list[str] | None = None,
) -> dict:
    """Run the daily data refresh for all active instruments.

    Args:
        backfill_days: Number of days to fetch (1 = today only, 365 = full backfill)
        instruments: Optional list of instrument IDs to refresh (default: all active)

    Returns:
        Summary dict with results per instrument. The `success` count reflects
        symbols where new bars were actually persisted this cycle
        (bars_written > 0). Symbols that returned no_bars_returned are counted
        as `no_bars` (not success, not error) so a degenerate "all silent"
        cycle is visible in the summary.
    """
    settings = get_settings()
    auth = TradovateAuth()
    client = TradovateClient(auth)
    fetcher = TradovateDataFetcher(client)

    # Get active instruments from DB
    if instruments is None:
        with get_db() as db:
            active = db.query(Instrument).filter(Instrument.active == True).all()
            instrument_ids = [i.id for i in active]
    else:
        instrument_ids = instruments

    end_date = datetime.utcnow()
    start_date = end_date - timedelta(days=backfill_days)

    results = {}
    failed = []
    no_bars = []
    succeeded = []
    total_written = 0
    cycle_start = time.monotonic()

    log.info(
        "data_refresh_starting: instruments=%d backfill_days=%d start=%s",
        len(instrument_ids), backfill_days, start_date.isoformat(),
    )

    for symbol in instrument_ids:
        bars_before = _bars_in_cache(fetcher, symbol)
        try:
            cache_path = await fetcher.fetch_and_cache(
                symbol, start_date, end_date
            )
            validation = fetcher.validate_cache(symbol)
            bars_after = int(validation.get("bars") or 0) if validation.get("valid") else 0
            bars_written = max(0, bars_after - bars_before)

            entry = {
                "cache_path": str(cache_path),
                "bars_written": bars_written,
                "bars_before": bars_before,
                "bars_after": bars_after,
                **validation,
            }

            if bars_written > 0:
                entry["status"] = "ok"
                succeeded.append(symbol)
                total_written += bars_written
                log.info(
                    "instrument_refreshed: symbol=%s bars_written=%d total_bars=%d",
                    symbol, bars_written, bars_after,
                )
            else:
                # Tradovate returned no_bars_returned (or merge produced no new
                # rows). This is NOT a success — issue #371. Anything that
                # consumes the parquet cache will read stale data.
                entry["status"] = "no_bars"
                no_bars.append(symbol)
                log.warning(
                    "instrument_no_bars: symbol=%s bars_before=%d bars_after=%d "
                    "(Tradovate returned no_bars_returned or merge was a no-op)",
                    symbol, bars_before, bars_after,
                )

            results[symbol] = entry
        except Exception as e:
            log.error("instrument_refresh_failed: symbol=%s error=%s", symbol, str(e))
            results[symbol] = {"status": "error", "error": str(e), "bars_written": 0}
            failed.append(symbol)

    await client.close()

    duration_s = round(time.monotonic() - cycle_start, 2)

    summary = {
        "total": len(instrument_ids),
        "success": len(succeeded),
        "no_bars": len(no_bars),
        "failed": len(failed),
        "no_bars_instruments": no_bars,
        "failed_instruments": failed,
        "total_bars_written": total_written,
        "duration_s": duration_s,
        "results": results,
        "timestamp": datetime.utcnow().isoformat(),
    }

    log.info(
        "data_refresh_complete: total=%d success=%d no_bars=%d failed=%d "
        "total_bars_written=%d duration=%.2fs",
        summary["total"], summary["success"], summary["no_bars"],
        summary["failed"], summary["total_bars_written"], duration_s,
    )

    # Silent-failure alarm (issue #371): if NOT A SINGLE BAR was written
    # across the entire instrument set, the refresh cycle is degenerate
    # regardless of how many "success" buckets the old logic would have
    # incremented. Anything consuming the parquet cache will eat stale data.
    if instrument_ids and total_written == 0:
        msg = (
            f"🚨 data_refresh: cycle returned 0 bars across all "
            f"{len(instrument_ids)} symbols.\n"
            f"   duration: {duration_s}s\n"
            f"   action: investigate Tradovate API connectivity or "
            f"symbol-mapping (issue #371)"
        )
        log.error("data_refresh_zero_bars_alert: %s", msg.replace("\n", " | "))
        send_telegram_alert(msg)

    return summary


async def run_backfill(days: int = 365, instruments: list[str] | None = None) -> dict:
    """Run a full historical backfill.

    This is a one-time operation to populate the cache with
    historical data for new instruments.
    """
    return await run_daily_refresh(backfill_days=days, instruments=instruments)


def main():
    """CLI entry point for the data refresh job."""
    import argparse

    parser = argparse.ArgumentParser(description="Ralph V4 Data Refresh")
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=1,
        help="Number of days to backfill (default: 1)",
    )
    parser.add_argument(
        "--instruments",
        nargs="*",
        help="Specific instruments to refresh (default: all)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    result = asyncio.run(
        run_daily_refresh(
            backfill_days=args.backfill_days,
            instruments=args.instruments,
        )
    )
    print(
        f"Refresh complete: {result['success']}/{result['total']} instruments "
        f"({result['total_bars_written']} bars written; "
        f"{result['no_bars']} no_bars; {result['failed']} failed)"
    )
    if result["no_bars_instruments"]:
        print(f"No bars returned: {result['no_bars_instruments']}")
    if result["failed_instruments"]:
        print(f"Failed: {result['failed_instruments']}")


if __name__ == "__main__":
    main()
