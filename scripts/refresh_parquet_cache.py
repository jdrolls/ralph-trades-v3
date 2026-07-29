#!/usr/bin/env python3
"""
Parquet Cache Health Check

Reports age of every *_stitched.parquet file in nt_exports/cache/ and sends
a Telegram alert when any file exceeds the staleness threshold. Does NOT
require IB Gateway — read-only filesystem check.

Usage:
    # Report cache status (exit 1 if any file is stale)
    python3 scripts/refresh_parquet_cache.py

    # Custom threshold
    python3 scripts/refresh_parquet_cache.py --days 5

    # Alert mode: only send Telegram if stale, no console output
    python3 scripts/refresh_parquet_cache.py --alert

    # Check and alert together
    python3 scripts/refresh_parquet_cache.py --days 3 --alert
"""

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from notify import notify

ENGINE_DIR = SCRIPT_DIR.parent / "engine"
CACHE_DIR = ENGINE_DIR / "data" / "nt_exports" / "cache"
ENV_FILE = ENGINE_DIR / ".env"


def load_telegram_creds() -> tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token and ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip()
            elif line.startswith("TELEGRAM_CHAT_ID="):
                chat_id = line.split("=", 1)[1].strip()
    return token, chat_id


def send_telegram(msg: str) -> None:
    token, chat_id = load_telegram_creds()
    if not token or not chat_id:
        print("WARNING: Telegram credentials not found — skipping alert", file=sys.stderr)
        return
    alert_type = (
        "parquet_cache_directory_missing"
        if "Parquet Cache Directory MISSING" in msg
        else "parquet_cache_stale"
    )
    try:
        notify(
            alert_type,
            "-",
            "CRITICAL" if alert_type == "parquet_cache_directory_missing" else "WARNING",
            msg,
            source="scripts/refresh_parquet_cache.py",
            parse_mode="HTML",
            timeout=10,
        )
    except Exception as exc:
        print(f"WARNING: Failed to send Telegram alert: {exc}", file=sys.stderr)


def check_cache(stale_days: float) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
    """Return (all_files, stale_files) as (symbol, age_days) tuples."""
    if not CACHE_DIR.exists():
        return [], []
    now = time.time()
    all_files = []
    stale = []
    for p in sorted(CACHE_DIR.glob("*_stitched.parquet")):
        age = (now - p.stat().st_mtime) / 86400
        symbol = p.stem.replace("_stitched", "")
        all_files.append((symbol, age))
        if age > stale_days:
            stale.append((symbol, age))
    return all_files, stale


def main() -> int:
    parser = argparse.ArgumentParser(description="Check parquet cache freshness")
    parser.add_argument(
        "--days",
        type=float,
        default=3.0,
        help="Staleness threshold in days (default: 3)",
    )
    parser.add_argument(
        "--alert",
        action="store_true",
        help="Send Telegram alert when stale files found (suppress console output)",
    )
    args = parser.parse_args()

    all_files, stale = check_cache(stale_days=args.days)

    if not CACHE_DIR.exists():
        msg = f"❌ <b>Parquet Cache Directory MISSING</b>\n{CACHE_DIR}"
        print(f"ERROR: Cache directory not found: {CACHE_DIR}", file=sys.stderr)
        if args.alert:
            send_telegram(msg)
        return 1

    if not args.alert:
        # Console report
        print(f"Parquet cache: {len(all_files)} files, threshold={args.days:.1f}d")
        print(f"Directory: {CACHE_DIR}")
        print()
        for symbol, age in all_files:
            marker = "  STALE" if age > args.days else "  ok"
            print(f"  {symbol:<20} {age:5.1f}d  {marker}")
        print()
        if stale:
            print(f"STALE: {len(stale)}/{len(all_files)} files exceed {args.days:.1f}-day threshold")
            print("Fix: ssh ralph-discovery then: cd ~/live/ralph-trades-v3/engine && "
                  "source .venv/bin/activate && "
                  "python3 ../scripts/ibkr_backfill.py --days 90")
        else:
            print(f"All {len(all_files)} files are fresh (< {args.days:.1f}d)")

    if stale:
        stale_lines = "\n".join(
            f"  • {sym} ({age:.1f}d old)" for sym, age in stale[:20]
        )
        if len(stale) > 20:
            stale_lines += f"\n  • ... and {len(stale) - 20} more"
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        msg = (
            f"⚠️ <b>Parquet Cache Stale</b> ({now_str})\n"
            f"{len(stale)}/{len(all_files)} files exceed {args.days:.1f}-day threshold:\n"
            f"{stale_lines}\n"
            f"Fix: <code>ssh ralph-discovery; cd ~/live/ralph-trades-v3/engine; "
            f"source .venv/bin/activate; python3 ../scripts/ibkr_backfill.py --days 90</code>"
        )
        if args.alert:
            send_telegram(msg)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
