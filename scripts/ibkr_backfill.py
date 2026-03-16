#!/usr/bin/env python3
"""
IBKR Historical Data Backfill

Fetches 1-year of 1-minute bars from IB Gateway for all active instruments
and saves to the parquet cache used by the engine's DataLoader.

Can also re-enable disabled instruments after successful backfill.

Usage:
    # Backfill all active instruments
    python scripts/ibkr_backfill.py

    # Backfill specific instruments
    python scripts/ibkr_backfill.py --instruments ZS,ZL,ZW,ZC,ZM,MET,6S

    # Backfill and re-enable disabled instruments
    python scripts/ibkr_backfill.py --reenable ZS,ZL,ZW,ZC,ZM,MET,6S

    # Custom duration
    python scripts/ibkr_backfill.py --days 365

    # Restart engine after backfill
    python scripts/ibkr_backfill.py --restart-engine
"""

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

# Add engine to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

try:
    from ib_async import IB, ContFuture
except ImportError:
    print("ERROR: ib_async not installed. Run: pip install ib_async")
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# IB Gateway connection
IB_HOST = "127.0.0.1"
IB_PORT = 4001
IB_CLIENT_ID = 50  # Unique client ID for backfill (avoid conflict with executor=10)

# IBKR rate limit: max 60 historical data requests per 10 minutes
# We add a small delay between requests to stay safe
REQUEST_DELAY_SECONDS = 3

# Cache directory (matches DataLoader expectations)
CACHE_DIR = Path(__file__).parent.parent / "engine" / "data" / "nt_exports" / "cache"

# Complete instrument mapping: Ralph ID -> (IBKR symbol, exchange)
# Uses ContFuture (continuous front-month) for all instruments
INSTRUMENT_MAP: dict[str, tuple[str, str]] = {
    # Equity indices
    "ES.v.0": ("ES", "CME"),
    "MES.v.0": ("MES", "CME"),
    "NQ.v.0": ("NQ", "CME"),
    "MNQ.v.0": ("MNQ", "CME"),
    "YM.v.0": ("YM", "CBOT"),
    "MYM.v.0": ("MYM", "CBOT"),
    "RTY.v.0": ("RTY", "CME"),
    "M2K.v.0": ("M2K", "CME"),
    # Energy
    "CL.v.0": ("CL", "NYMEX"),
    "MCL.v.0": ("MCL", "NYMEX"),
    "NG.v.0": ("NG", "NYMEX"),
    "MNG.v.0": ("QG", "NYMEX"),
    "QM.v.0": ("QM", "NYMEX"),
    # Metals (suspended on Apex but may want data)
    "GC.v.0": ("GC", "COMEX"),
    "MGC.v.0": ("MGC", "COMEX"),
    "SI.v.0": ("SI", "COMEX"),
    "SIL.v.0": ("SIL", "COMEX"),
    "PL.v.0": ("PL", "NYMEX"),
    "HG.v.0": ("HG", "COMEX"),
    # Interest rates
    "ZN.v.0": ("ZN", "CBOT"),
    "ZB.v.0": ("ZB", "CBOT"),
    "ZF.v.0": ("ZF", "CBOT"),
    "ZT.v.0": ("ZT", "CBOT"),
    "UB.v.0": ("UB", "CBOT"),
    # Currencies
    "6E.v.0": ("EUR", "CME"),
    "M6E.v.0": ("M6E", "CME"),
    "6J.v.0": ("JPY", "CME"),
    "6A.v.0": ("AUD", "CME"),
    "M6A.v.0": ("M6A", "CME"),
    "6B": ("GBP", "CME"),
    "6C.v.0": ("CAD", "CME"),
    "6S": ("CHF", "CME"),
    # Agriculture
    "ZC": ("ZC", "CBOT"),
    "ZS": ("ZS", "CBOT"),
    "ZW": ("ZW", "CBOT"),
    "ZM": ("ZM", "CBOT"),
    "ZL": ("ZL", "CBOT"),
    # Crypto
    "MBT": ("MBT", "CME"),
    "MET": ("MET", "CME"),
}


def get_base_symbol(instrument_id: str) -> str:
    """Strip .v.0 suffix to get base symbol for cache file naming."""
    return instrument_id.split(".")[0].upper()


async def wait_for_gateway(max_wait_minutes: int = 30) -> bool:
    """Wait for IB Gateway to become available."""
    log.info(f"Waiting for IB Gateway on {IB_HOST}:{IB_PORT} (max {max_wait_minutes} min)...")
    start = time.time()
    ib = IB()

    while (time.time() - start) < max_wait_minutes * 60:
        try:
            await ib.connectAsync(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=5)
            log.info(f"IB Gateway connected! Server version: {ib.client.serverVersion()}")
            ib.disconnect()
            return True
        except Exception:
            pass
        await asyncio.sleep(30)

    log.error(f"IB Gateway not available after {max_wait_minutes} minutes")
    return False


async def fetch_historical_bars(
    ib: IB,
    instrument_id: str,
    days: int = 365,
) -> pd.DataFrame:
    """Fetch historical 1-minute bars from IBKR for one instrument."""
    mapping = INSTRUMENT_MAP.get(instrument_id)
    if not mapping:
        log.warning(f"No IBKR mapping for {instrument_id}, skipping")
        return pd.DataFrame()

    ibkr_symbol, exchange = mapping
    base_symbol = get_base_symbol(instrument_id)

    # Create continuous front-month contract
    contract = ContFuture(symbol=ibkr_symbol, exchange=exchange)

    try:
        qualified = await ib.qualifyContractsAsync(contract)
        if not qualified or qualified[0] is None:
            log.error(f"Failed to qualify {instrument_id} ({ibkr_symbol} on {exchange})")
            return pd.DataFrame()

        resolved = qualified[0]
        log.info(
            f"Qualified {instrument_id} -> {resolved.symbol} {resolved.exchange} "
            f"exp={resolved.lastTradeDateOrContractMonth}"
        )

        # IBKR limits: max "1 Y" for 1-min bars
        # For >6 months, we may need to chunk requests
        if days <= 365:
            duration = f"{days} D" if days <= 365 else "1 Y"
        else:
            duration = "1 Y"

        bars = await ib.reqHistoricalDataAsync(
            resolved,
            endDateTime="",
            durationStr=duration,
            barSizeSetting="1 min",
            whatToShow="TRADES",
            useRTH=False,  # Include overnight/extended hours
            formatDate=2,  # UTC timestamps
        )

        if not bars:
            log.warning(f"No bars returned for {instrument_id} ({ibkr_symbol})")
            return pd.DataFrame()

        # Convert to DataFrame matching engine format
        records = []
        for bar in bars:
            ts = bar.date
            if hasattr(ts, "timestamp"):
                if ts.tzinfo is not None:
                    ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
            else:
                ts = pd.Timestamp(ts).tz_localize(None)

            records.append({
                "DateTime": ts,
                "Open": bar.open,
                "High": bar.high,
                "Low": bar.low,
                "Close": bar.close,
                "Volume": int(bar.volume),
            })

        df = pd.DataFrame(records)
        df.set_index("DateTime", inplace=True)
        df.index = pd.to_datetime(df.index, utc=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep="last")]

        log.info(
            f"Fetched {instrument_id}: {len(df)} bars, "
            f"{df.index[0]} to {df.index[-1]}"
        )
        return df

    except Exception as e:
        log.error(f"Failed to fetch {instrument_id}: {e}")
        return pd.DataFrame()


def save_to_cache(symbol: str, df: pd.DataFrame) -> Path:
    """Save DataFrame to parquet cache in engine-expected format."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / f"{symbol}_stitched.parquet"

    # If existing cache exists, merge (keep old data, append new)
    if cache_path.exists():
        try:
            existing = pd.read_parquet(cache_path)
            combined = pd.concat([existing, df])
            combined = combined[~combined.index.duplicated(keep="last")]
            combined.sort_index(inplace=True)
            df = combined
            log.info(f"Merged with existing cache: {len(existing)} + {len(df) - len(existing)} new bars")
        except Exception as e:
            log.warning(f"Could not read existing cache for {symbol}, overwriting: {e}")

    df.to_parquet(cache_path)
    log.info(f"Saved {symbol}: {len(df)} bars -> {cache_path}")
    return cache_path


def reenable_instruments(instrument_ids: list[str]) -> None:
    """Re-enable instruments in the database."""
    try:
        import psycopg2
        conn = psycopg2.connect(
            host="localhost", dbname="ralph", user="ralph", password="ralph"
        )
        cur = conn.cursor()
        for inst_id in instrument_ids:
            cur.execute(
                "UPDATE instruments SET active = true WHERE id = %s OR symbol = %s",
                (inst_id, inst_id),
            )
        conn.commit()
        cur.close()
        conn.close()
        log.info(f"Re-enabled {len(instrument_ids)} instruments: {instrument_ids}")
    except Exception as e:
        log.error(f"Failed to re-enable instruments: {e}")


def restart_engine() -> None:
    """Restart the Ralph engine to pick up new data."""
    try:
        subprocess.run(
            ["systemctl", "--user", "stop", "ralph-engine"],
            timeout=120, check=False,
        )
        time.sleep(3)
        subprocess.run(
            ["systemctl", "--user", "start", "ralph-engine"],
            timeout=30, check=True,
        )
        log.info("Engine restarted successfully")
    except Exception as e:
        log.error(f"Failed to restart engine: {e}")


async def run_backfill(
    instruments: list[str] | None = None,
    days: int = 365,
    reenable: list[str] | None = None,
    do_restart: bool = False,
    wait_for_gw: bool = False,
) -> dict:
    """Run the full backfill pipeline."""

    # Wait for gateway if requested
    if wait_for_gw:
        available = await wait_for_gateway(max_wait_minutes=60)
        if not available:
            return {"success": False, "error": "IB Gateway not available"}

    # Connect to IB Gateway
    ib = IB()
    try:
        await ib.connectAsync(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=10)
    except Exception as e:
        log.error(f"Cannot connect to IB Gateway: {e}")
        return {"success": False, "error": str(e)}

    log.info(f"Connected to IB Gateway (server v{ib.client.serverVersion()})")

    # Determine which instruments to backfill
    if instruments:
        target_ids = instruments
    else:
        # All instruments we have mappings for
        target_ids = list(INSTRUMENT_MAP.keys())

    results = {}
    success_count = 0
    fail_count = 0

    for i, instrument_id in enumerate(target_ids):
        log.info(f"[{i+1}/{len(target_ids)}] Fetching {instrument_id}...")

        df = await fetch_historical_bars(ib, instrument_id, days=days)

        if not df.empty:
            base_symbol = get_base_symbol(instrument_id)
            cache_path = save_to_cache(base_symbol, df)
            results[instrument_id] = {
                "status": "ok",
                "bars": len(df),
                "start": str(df.index[0]),
                "end": str(df.index[-1]),
                "cache_path": str(cache_path),
            }
            success_count += 1
        else:
            results[instrument_id] = {"status": "no_data"}
            fail_count += 1

        # Rate limit: pause between requests
        if i < len(target_ids) - 1:
            await asyncio.sleep(REQUEST_DELAY_SECONDS)

    ib.disconnect()
    log.info(f"Backfill complete: {success_count} success, {fail_count} failed")

    # Re-enable instruments if requested
    if reenable:
        reenable_instruments(reenable)

    # Restart engine if requested
    if do_restart:
        restart_engine()

    return {
        "success": True,
        "total": len(target_ids),
        "success_count": success_count,
        "fail_count": fail_count,
        "results": results,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description="IBKR Historical Data Backfill")
    parser.add_argument(
        "--instruments",
        type=str,
        default=None,
        help="Comma-separated instrument IDs (default: all mapped instruments)",
    )
    parser.add_argument(
        "--days", type=int, default=365, help="Number of days to backfill (default: 365)"
    )
    parser.add_argument(
        "--reenable",
        type=str,
        default=None,
        help="Comma-separated instrument IDs to re-enable in DB after backfill",
    )
    parser.add_argument(
        "--restart-engine",
        action="store_true",
        help="Restart ralph-engine after backfill",
    )
    parser.add_argument(
        "--wait-for-gateway",
        action="store_true",
        help="Wait up to 60 minutes for IB Gateway to become available",
    )
    args = parser.parse_args()

    instruments = args.instruments.split(",") if args.instruments else None
    reenable = args.reenable.split(",") if args.reenable else None

    result = asyncio.run(
        run_backfill(
            instruments=instruments,
            days=args.days,
            reenable=reenable,
            do_restart=args.restart_engine,
            wait_for_gw=args.wait_for_gateway,
        )
    )

    # Print summary
    print(f"\n{'='*60}")
    print(f"IBKR Backfill Summary")
    print(f"{'='*60}")
    if result.get("success"):
        print(f"Total: {result['total']}")
        print(f"Success: {result['success_count']}")
        print(f"Failed: {result['fail_count']}")
        for inst, info in result.get("results", {}).items():
            status = info.get("status", "?")
            bars = info.get("bars", "N/A")
            print(f"  {inst}: {status} ({bars} bars)")
    else:
        print(f"FAILED: {result.get('error')}")

    sys.exit(0 if result.get("success") else 1)


if __name__ == "__main__":
    main()
