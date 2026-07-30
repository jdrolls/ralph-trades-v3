#!/usr/bin/env python3
"""#1339 — executor-side lateness measured DIRECTLY from the executor's own log,
with no reference to execution_verify's pairing at all.

`signal_emit` carries the signal bar's label (`bar_time`) and how many bars back it
was (`bars_ago`). The journald receive timestamp is when the executor acted. The
difference, expressed in the seat's ENTRY-BAR units, is executor lateness — the same
quantity execution_verify reports as dt_s, but derived without pairing, so it cannot
be a pairing artifact.
"""
import re
import sys
import collections
from datetime import datetime, timezone

SEATMAP = "/tmp/seatmap_1339.csv"
UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

EMIT_RE = re.compile(
    r"signal_emit: strategy_id=(\d+) strategy_type=(\S+) instrument=(\S+) "
    r"bar_time=(\S+ \S+?) bars_ago=(\d+) action=(\S+) lookback=(\d+)"
)


def bar_period(base_tf, stype):
    if stype == "trend_mtf":
        return 60.0
    try:
        return float(base_tf[:-1]) * UNITS[base_tf[-1]]
    except (ValueError, KeyError, IndexError):
        return 60.0


seats = {}
for line in open(SEATMAP):
    p = line.strip().split("|")
    if len(p) < 4:
        continue
    seats[p[0]] = (bar_period(p[3], p[1]), p[1], p[2], p[3])

rows = []
for line in sys.stdin:
    # journald short-iso prefix: 2026-07-29T14:03:11+0000 host proc[pid]: MESSAGE
    m = EMIT_RE.search(line)
    if not m:
        continue
    ts = line.split(" ", 1)[0]
    try:
        emit = datetime.fromisoformat(ts).timestamp()
    except ValueError:
        continue
    sid, stype, inst, bar_time, bars_ago, action, lookback = m.groups()
    try:
        bt = datetime.fromisoformat(bar_time).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        continue
    per = seats.get(sid, (bar_period("1m", stype),))[0]
    rows.append((sid, stype, inst, per, bt, emit, int(bars_ago), action))

print("signal_emit rows parsed: %d" % len(rows))
if not rows:
    sys.exit(0)

lat = [(e - b) / p for _, _, _, p, b, e, _, _ in rows]
lat_s = sorted(lat)
n = len(lat_s)
def q(x):
    return lat_s[min(n - 1, int(x * n))]
print("emit-lateness in ENTRY-BAR units: n=%d p10=%.3f p50=%.3f p75=%.3f p90=%.3f p95=%.3f max=%.3f"
      % (n, q(.10), q(.50), q(.75), q(.90), q(.95), lat_s[-1]))

bands = collections.Counter()
for v in lat:
    if v < 0.25:
        bands["<0.25 (same bar)"] += 1
    elif v < 0.75:
        bands["[0.25,0.75)"] += 1
    elif v < 1.25:
        bands["[0.75,1.25) ONE BAR LATE"] += 1
    elif v < 1.75:
        bands["[1.25,1.75)"] += 1
    else:
        bands[">=1.75"] += 1
for k in ("<0.25 (same bar)", "[0.25,0.75)", "[0.75,1.25) ONE BAR LATE", "[1.25,1.75)", ">=1.75"):
    print("  %-26s %5d  %5.1f%%" % (k, bands[k], 100.0 * bands[k] / n))

print("\nbars_ago vs measured emit-lateness (bar units):")
g = collections.defaultdict(list)
for sid, stype, inst, per, b, e, ba, act in rows:
    g[ba].append((e - b) / per)
for ba in sorted(g):
    xs = sorted(g[ba])
    print("  bars_ago=%d  n=%-5d median=%.3f bars   p90=%.3f" %
          (ba, len(xs), xs[len(xs) // 2], xs[min(len(xs) - 1, int(.9 * len(xs)))]))

print("\none-bar-late emits by strategy_type:")
tot = collections.Counter()
late = collections.Counter()
for sid, stype, inst, per, b, e, ba, act in rows:
    tot[stype] += 1
    if 0.75 <= (e - b) / per < 1.25:
        late[stype] += 1
for k in sorted(tot, key=lambda k: -late[k]):
    print("  %-12s %4d of %-5d  %5.1f%%" % (k, late[k], tot[k], 100.0 * late[k] / tot[k]))
