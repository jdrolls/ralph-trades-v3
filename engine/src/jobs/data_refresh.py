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

Loud-failure pipeline (issue #399 — gotcha #81 class):
- A STARTING Telegram line fires at the top of every run so future silence is
  itself diagnostic: the unit either reports STARTING then OK/FAILED, or it
  never ran at all — and those two states are now distinguishable.
- main() returns a NON-ZERO exit code when the cycle is degenerate (no bars
  written across the whole set, or every instrument failed). The systemd unit
  is Type=oneshot, so a zero exit was previously logged as status=0/SUCCESS
  even when the job wrote no data for days — the timer's "last result" stayed
  green while winner_firm_scores rotted (April-stale). A non-zero exit makes
  the unit FAILED and surfaces in `systemctl --user status`.
- The service unit MUST carry EnvironmentFile=.../engine/.env (issue #399) or
  TELEGRAM_* is unset and every alert here degrades to telegram_skipped — which
  is exactly how the #371 zero-bars alert was silent on dora 2026-05-29/30.
"""

import asyncio
import logging
import os
import sys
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

    # STARTING line (issue #399, gotcha #81): emit BEFORE the work so that an
    # absence of any STARTING/OK/FAILED message for a given day is itself
    # diagnostic — it means the unit never ran, not that it ran and stayed quiet.
    send_telegram_alert(
        f"⏳ data_refresh STARTING: {len(instrument_ids)} instruments, "
        f"backfill_days={backfill_days}"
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

    # A cycle is "degenerate" (issue #371 + #399) when it had work to do but
    # produced no usable data: either not a single bar was written across the
    # whole instrument set, or every single instrument errored out. Either way
    # anything consuming the parquet cache will eat stale data, so the run must
    # NOT be reported as a success.
    degenerate = bool(instrument_ids) and (
        total_written == 0 or len(failed) == len(instrument_ids)
    )

    summary = {
        "total": len(instrument_ids),
        "success": len(succeeded),
        "no_bars": len(no_bars),
        "failed": len(failed),
        "no_bars_instruments": no_bars,
        "failed_instruments": failed,
        "total_bars_written": total_written,
        "duration_s": duration_s,
        "degenerate": degenerate,
        "results": results,
        "timestamp": datetime.utcnow().isoformat(),
    }

    log.info(
        "data_refresh_complete: total=%d success=%d no_bars=%d failed=%d "
        "total_bars_written=%d duration=%.2fs",
        summary["total"], summary["success"], summary["no_bars"],
        summary["failed"], summary["total_bars_written"], duration_s,
    )

    if degenerate:
        # Silent-failure alarm (issue #371 + #399): the refresh cycle is
        # degenerate. Emit a LOUD FAILED line. The non-zero exit lives in
        # main() so systemd (Type=oneshot) marks the unit FAILED, not green.
        msg = (
            f"🚨 data_refresh FAILED: 0 usable bars across "
            f"{len(instrument_ids)} symbols "
            f"(no_bars={len(no_bars)}, failed={len(failed)}).\n"
            f"   duration: {duration_s}s\n"
            f"   action: investigate Tradovate API connectivity or "
            f"symbol-mapping (issues #371, #399)"
        )
        log.error("data_refresh_zero_bars_alert: %s", msg.replace("\n", " | "))
        send_telegram_alert(msg)
    else:
        # OK line (issue #399): completes the STARTING/OK/FAILED lifecycle so a
        # healthy run is positively attested, not merely inferred from silence.
        send_telegram_alert(
            f"✅ data_refresh OK: {len(succeeded)}/{len(instrument_ids)} "
            f"instruments, {total_written} bars written, {duration_s}s"
        )

    return summary


async def run_backfill(days: int = 365, instruments: list[str] | None = None) -> dict:
    """Run a full historical backfill.

    This is a one-time operation to populate the cache with
    historical data for new instruments.
    """
    return await run_daily_refresh(backfill_days=days, instruments=instruments)


def main() -> int:
    """CLI entry point for the data refresh job.

    Returns a process exit code (issue #399):
      0 — at least one bar was written and the cycle was not degenerate.
      1 — degenerate cycle (0 usable bars, or every instrument errored), OR an
          uncaught exception aborted the run. Because the systemd unit is
          Type=oneshot, this non-zero code is what flips the unit to FAILED and
          makes the failure visible in `systemctl --user status` instead of a
          silent green "last result".
    """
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
    try:
        result = asyncio.run(
            run_daily_refresh(
                backfill_days=args.backfill_days,
                instruments=args.instruments,
            )
        )
    except Exception as exc:
        # A fatal exception (Tradovate auth down, DB unreachable, etc.) must be
        # LOUD, not a swallowed traceback that systemd might still treat oddly.
        log.exception("data_refresh_fatal: %s", exc)
        send_telegram_alert(f"🚨 data_refresh FAILED (fatal): {exc}")
        return 1

    print(
        f"Refresh complete: {result['success']}/{result['total']} instruments "
        f"({result['total_bars_written']} bars written; "
        f"{result['no_bars']} no_bars; {result['failed']} failed)"
    )
    if result["no_bars_instruments"]:
        print(f"No bars returned: {result['no_bars_instruments']}")
    if result["failed_instruments"]:
        print(f"Failed: {result['failed_instruments']}")

    return 1 if result.get("degenerate") else 0


if __name__ == "__main__":
    sys.exit(main())
