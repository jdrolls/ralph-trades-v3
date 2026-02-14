#!/usr/bin/env python3
"""
Backfill Historical Data for All Apex Instruments

Usage:
    python scripts/backfill_instruments.py                    # All instruments, 365 days
    python scripts/backfill_instruments.py --days 180         # All instruments, 180 days
    python scripts/backfill_instruments.py --instruments ES NQ # Specific instruments
"""

import asyncio
import argparse
import logging
import sys
from pathlib import Path

# Add engine to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.jobs.data_refresh import run_backfill

# All Apex-supported instruments
ALL_INSTRUMENTS = [
    # Equity Indices
    "ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K",
    # Metals
    "GC", "MGC", "SI", "SIL", "HG",
    # Energy
    "CL", "MCL", "NG", "MNG",
    # Currencies
    "6E", "M6E", "6J", "6B", "6A", "6C", "6S",
    # Interest Rates
    "ZN", "ZB", "ZF", "ZT",
    # Agriculture
    "ZC", "ZS", "ZW", "ZM", "ZL",
    # Crypto
    "MBT", "MET",
]


async def main():
    parser = argparse.ArgumentParser(
        description="Backfill historical data for Apex instruments via Tradovate API"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=365,
        help="Number of days to backfill (default: 365)",
    )
    parser.add_argument(
        "--instruments",
        nargs="*",
        help="Specific instruments to backfill (default: all 35 Apex instruments)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be fetched without actually fetching",
    )
    args = parser.parse_args()

    instruments = args.instruments or ALL_INSTRUMENTS

    print(f"Backfilling {len(instruments)} instruments, {args.days} days each")
    print(f"Instruments: {', '.join(instruments)}")

    if args.dry_run:
        print("DRY RUN - no data will be fetched")
        return

    result = await run_backfill(days=args.days, instruments=instruments)

    print(f"\nResults:")
    print(f"  Total: {result['total']}")
    print(f"  Success: {result['success']}")
    print(f"  Failed: {result['failed']}")

    if result["failed_instruments"]:
        print(f"  Failed instruments: {', '.join(result['failed_instruments'])}")

    # Print per-instrument details
    for symbol, detail in result["results"].items():
        status = detail.get("status", "unknown")
        bars = detail.get("bars", 0)
        print(f"  {symbol}: {status} ({bars} bars)")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(main())
