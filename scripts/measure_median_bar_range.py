#!/usr/bin/env python3
"""Measure the median 1-minute bar range (in ticks) per instrument.

This is the reproducible derivation instrument behind the `bar-range` term of the
`instrument_sl_floor` view (issue #1336). The measured medians are seeded into
`instruments.median_1m_range_ticks` by
`scripts/migrate_2026-07-29_instrument_bar_range_sl_floor.sql`; re-run this script to
re-derive them (e.g. after a volatility regime shift or a new instrument onboarding),
then update that migration's VALUES list.

WHY the median 1m bar range is the right basis: the stop-unplaceable failure mode
(#1336, seat 755) happens when price traverses the whole stop distance in the seconds
between the entry fill and the protective-stop leg being accepted by the broker. At that
horizon the per-minute noise amplitude — not the per-fill slippage figure — bounds how
far price can travel. A stop tighter than one ordinary minute of range sits inside the
noise and is a coin-flip to become unplaceable.

READ-ONLY. Writes nothing, touches no database. Prints a pipe-delimited table on stdout.

Data source: NinjaTrader 1-minute exports, `engine/data/nt_exports/<SYM>_<CONTRACT>_1min.txt`,
one line per bar as `YYYYMMDD HHMMSS;open;high;low;close;volume`. These live on
ralph-discovery (the engine box); the Mac primary checkout does not carry them.

Canonical invocation (2026-07-29 run that produced the seeded values):

    ssh ralph-discovery "cd ~/live/ralph-trades-v3 && python3 scripts/measure_median_bar_range.py"

Usage:
    measure_median_bar_range.py [exports_dir] [--contracts N] [--min-volume V]
"""
from __future__ import annotations

import argparse
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

# Snapshot of `instruments.tick_size` for every active instrument, 2026-07-29.
# Refresh with:
#   PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -tAF'|' \
#     -c "SELECT symbol, tick_size FROM instruments WHERE active=true ORDER BY symbol;"
# Kept inline (rather than read from the DB) so the measurement is deterministic and
# runnable on a box with no database reachable.
TICK_SIZES: dict[str, float] = {
    "6A": 0.0001, "6B": 0.0001, "6C": 5e-05, "6J": 5e-07, "6S": 0.0001,
    "CL": 0.01, "ES": 0.25, "GC": 0.1, "HG": 0.0005, "M2K": 0.1,
    "M6A": 0.0001, "M6E": 0.0001, "MCL": 0.01, "MES": 0.25, "MGC": 0.1,
    "MNG": 0.001, "MNQ": 0.25, "MYM": 1.0, "NG": 0.001, "NQ": 0.25,
    "PL": 0.1, "QM": 0.025, "RTY": 0.1, "SI": 0.005, "UB": 0.03125,
    "YM": 1.0, "ZB": 0.03125, "ZC": 0.25, "ZF": 0.0078125,
    "ZN": 0.015625, "ZS": 0.25, "ZT": 0.0078125,
}

MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
          "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
FNAME = re.compile(r"^(?P<sym>[A-Z0-9]+)_(?P<mon>[A-Z]{3})(?P<yr>\d{2})_1min\.txt$")

# A symbol needs at least this many qualifying bars before we trust its median enough to
# seed a floor from it. Below this the symbol is reported INSUFFICIENT and deliberately
# left unmeasured (NULL median => no bar-range term => today's slippage-only floor).
MIN_BARS = 500


def measure(exports_dir: Path, n_contracts: int, min_volume: float) -> int:
    by_symbol: dict[str, list[tuple[tuple[int, int], Path]]] = defaultdict(list)
    for path in sorted(exports_dir.glob("*_1min.txt")):
        match = FNAME.match(path.name)
        if not match:
            continue
        symbol = match.group("sym")
        if symbol not in TICK_SIZES:
            continue
        contract = (2000 + int(match.group("yr")), MONTHS[match.group("mon")])
        by_symbol[symbol].append((contract, path))

    if not by_symbol:
        print(f"no *_1min.txt exports found under {exports_dir}", file=sys.stderr)
        return 1

    print("symbol|tick_size|bars|p25_ticks|median_ticks|p75_ticks|files")
    for symbol in sorted(by_symbol):
        # Most recent contracts only — an old contract's volatility is not today's.
        files = [p for _, p in sorted(by_symbol[symbol], reverse=True)[:n_contracts]]
        tick_size = TICK_SIZES[symbol]
        ranges: list[float] = []
        for path in files:
            with path.open() as handle:
                for line in handle:
                    parts = line.rstrip("\n").split(";")
                    if len(parts) < 6:
                        continue
                    try:
                        high = float(parts[2])
                        low = float(parts[3])
                        volume = float(parts[5])
                    except ValueError:
                        continue
                    # Thin overnight one-tick prints would drag the median far below what
                    # a live entry actually faces, so require real volume on the bar.
                    if volume < min_volume or high < low:
                        continue
                    ranges.append((high - low) / tick_size)

        if len(ranges) < MIN_BARS:
            print(f"{symbol}|{tick_size}|{len(ranges)}|-|-|-|INSUFFICIENT")
            continue

        quartiles = statistics.quantiles(sorted(ranges), n=4)
        print(
            f"{symbol}|{tick_size}|{len(ranges)}"
            f"|{quartiles[0]:.1f}|{quartiles[1]:.1f}|{quartiles[2]:.1f}"
            f"|{','.join(f.name for f in files)}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "exports_dir", nargs="?", default="engine/data/nt_exports",
        help="directory of NinjaTrader *_1min.txt exports",
    )
    parser.add_argument(
        "--contracts", type=int, default=2,
        help="how many most-recent contract files to read per symbol (default 2)",
    )
    parser.add_argument(
        "--min-volume", type=float, default=10.0,
        help="minimum bar volume for a bar to count (default 10)",
    )
    args = parser.parse_args()
    return measure(Path(args.exports_dir), args.contracts, args.min_volume)


if __name__ == "__main__":
    sys.exit(main())
