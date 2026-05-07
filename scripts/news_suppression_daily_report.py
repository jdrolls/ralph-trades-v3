#!/usr/bin/env python3
"""Daily news-suppression report — V4.1.33 (issue #186).

Reads engine/data/news_suppressions/YYYYMMDD.jsonl and prints a markdown
table of would-have-traded suppressions grouped by strategy.

Usage:
    python scripts/news_suppression_daily_report.py
    python scripts/news_suppression_daily_report.py --date 2026-05-06
    python scripts/news_suppression_daily_report.py --engine-root /path/to/engine
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily news-suppression report")
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Report date in YYYY-MM-DD (default: today UTC)",
    )
    parser.add_argument(
        "--engine-root",
        type=str,
        default=None,
        help="Override engine/ root (default: <repo>/engine)",
    )
    args = parser.parse_args()

    if args.engine_root:
        engine_root = Path(args.engine_root)
    else:
        engine_root = Path(__file__).resolve().parent.parent / "engine"

    if args.date:
        try:
            d = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            print(f"ERROR: --date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
            return 2
        ymd = d.strftime("%Y%m%d")
    else:
        ymd = datetime.utcnow().strftime("%Y%m%d")

    fname = engine_root / "data" / "news_suppressions" / f"{ymd}.jsonl"

    print(f"# News suppression report — {ymd}")
    print()

    if not fname.exists():
        print("_No suppressions logged._")
        return 0

    by_strategy: dict[int, list[dict]] = defaultdict(list)
    with open(fname) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = rec.get("strategy_id")
            if sid is None:
                continue
            by_strategy[int(sid)].append(rec)

    if not by_strategy:
        print("_No suppressions logged._")
        return 0

    print("| Strategy ID | Strategy | Count | Instruments | Windows |")
    print("|---|---|---|---|---|")
    for sid in sorted(by_strategy):
        recs = by_strategy[sid]
        name = recs[0].get("strategy_name", "")
        instruments = sorted({r.get("instrument", "") for r in recs if r.get("instrument")})
        windows = sorted({r.get("window_event_name", "") for r in recs if r.get("window_event_name")})
        print(
            f"| {sid} | {name} | {len(recs)} | "
            f"{', '.join(instruments) or '_n/a_'} | "
            f"{', '.join(windows) or '_n/a_'} |"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
