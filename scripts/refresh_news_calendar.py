#!/usr/bin/env python3
"""News-calendar freshness check — V4.1.33 (issue #186).

Stub for monthly cron. Reports current event count, oldest/newest event
dates, and exits 1 if the newest event is < today + N days (alerting that
the hardcoded calendar is going stale and needs manual refresh against
authoritative sources). No actual refresh logic — that comes later.

Usage:
    python scripts/refresh_news_calendar.py
    python scripts/refresh_news_calendar.py --threshold-days 60
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="News-calendar freshness check")
    parser.add_argument(
        "--threshold-days",
        type=int,
        default=30,
        help="Alert if newest_event < today + N days (default: 30)",
    )
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
    from src.core.firm_news_calendar import BULENOX_LOCKOUT_WINDOWS

    n = len(BULENOX_LOCKOUT_WINDOWS)
    if n == 0:
        print("ERROR: no Bulenox windows loaded")
        return 1

    oldest = min(w.event_time_utc for w in BULENOX_LOCKOUT_WINDOWS)
    newest = max(w.event_time_utc for w in BULENOX_LOCKOUT_WINDOWS)

    print("Bulenox news calendar:")
    print(f"  Events: {n}")
    print(f"  Oldest: {oldest.isoformat()}")
    print(f"  Newest: {newest.isoformat()}")

    cutoff = datetime.now(timezone.utc) + timedelta(days=args.threshold_days)
    if newest < cutoff:
        print(
            f"WARN: newest event < today + {args.threshold_days}d — "
            "refresh required against Fed/BLS/ECB calendars"
        )
        return 1
    print(f"OK: calendar fresh (>{args.threshold_days}d ahead)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
