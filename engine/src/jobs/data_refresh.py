"""
Daily Data Refresh Pipeline

Runs after market close (~6 PM ET) to:
1. Fetch today's bars for all active instruments from Tradovate
2. Append to parquet cache
3. Validate data integrity
4. Optionally trigger winner re-evaluation
"""

import asyncio
import logging
from datetime import datetime, timedelta

from src.config import get_settings
from src.database.connection import get_db
from src.database.models import Instrument
from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.data import TradovateDataFetcher

log = logging.getLogger(__name__)


async def run_daily_refresh(
    backfill_days: int = 1,
    instruments: list[str] | None = None,
) -> dict:
    """Run the daily data refresh for all active instruments.

    Args:
        backfill_days: Number of days to fetch (1 = today only, 365 = full backfill)
        instruments: Optional list of instrument IDs to refresh (default: all active)

    Returns:
        Summary dict with results per instrument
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

    log.info(
        "data_refresh_starting: instruments=%d backfill_days=%d start=%s",
        len(instrument_ids), backfill_days, start_date.isoformat(),
    )

    for symbol in instrument_ids:
        try:
            cache_path = await fetcher.fetch_and_cache(
                symbol, start_date, end_date
            )
            validation = fetcher.validate_cache(symbol)
            results[symbol] = {
                "status": "ok",
                "cache_path": str(cache_path),
                **validation,
            }
            log.info("instrument_refreshed: symbol=%s bars=%s", symbol, validation.get("bars"))
        except Exception as e:
            log.error("instrument_refresh_failed: symbol=%s error=%s", symbol, str(e))
            results[symbol] = {"status": "error", "error": str(e)}
            failed.append(symbol)

    await client.close()

    summary = {
        "total": len(instrument_ids),
        "success": len(instrument_ids) - len(failed),
        "failed": len(failed),
        "failed_instruments": failed,
        "results": results,
        "timestamp": datetime.utcnow().isoformat(),
    }

    log.info(
        "data_refresh_complete: total=%d success=%d failed=%d",
        summary["total"], summary["success"], summary["failed"],
    )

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
    print(f"Refresh complete: {result['success']}/{result['total']} instruments")
    if result["failed_instruments"]:
        print(f"Failed: {result['failed_instruments']}")


if __name__ == "__main__":
    main()
