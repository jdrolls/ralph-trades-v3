#!/usr/bin/env python3
"""#1339 decisive test — did the executor and the backtest SIGNAL ON THE SAME BAR?

Chain: scored pair (execution_verify --dump-pairs)
         -> live_orders row whose filled_at matches the pair's live open
         -> executor `signal_emit` line whose timestamp matches that order's created_at

The backtest resamples HTF buckets with label="right" (loader.py:296), so its post-#1323
entry stamp IS the bucket's right edge. The live executor resamples with pandas defaults
(label="left", executor.py:2822), so its logged `bar_time` is the bucket's LEFT edge.
Comparable quantity: signal_bar_right_edge = bar_time + bar_period.

  bar_offset == 0  -> both sides signalled on the SAME bar; any dt is executor lateness
                      on a CORRECT pair  => case (b), real slippage.
  bar_offset == +1 -> the executor signalled a bar LATER than the backtest did; the pair
                      may be a mispair (case a) IF the backtest also signalled there.
"""
import re
import sys
import bisect
import collections
from datetime import datetime, timezone

SEATMAP = "/tmp/seatmap_1339.csv"
ORDERS = "/tmp/lo_all_1339.csv"
PAIRS = "/tmp/ev_pairs_1323_after.log"
EMITS = "/tmp/emits_1339.txt"

UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

EMIT_RE = re.compile(
    r"signal_emit: strategy_id=(\d+) strategy_type=(\S+) instrument=(\S+) "
    r"bar_time=(\S+ \S+?) bars_ago=(\d+) action=(\S+) lookback=(\d+)"
)
PAIR_RE = re.compile(
    r"seat=(\d+)\s+sess=(\S+)\s+tier=(\S+)\s+dir=(\S+).*?"
    r"bt_t=([-\d.eE+]+)\s+lv_t=([-\d.eE+]+)\s+dt_s=(None|[-\d.eE+]+)"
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
    if len(p) >= 4:
        seats[p[0]] = (bar_period(p[3], p[1]), p[1], p[2].split(".")[0], p[3])

# --- orders, indexed by root symbol (fill time) and by id -------------------
orders_by_sym = collections.defaultdict(list)
for line in open(ORDERS):
    p = line.rstrip("\n").split("|")
    if len(p) < 7 or not p[5]:
        continue
    oid, seat, sym, action, created, filled, reason = p[:7]
    orders_by_sym[sym.split(".")[0]].append(
        (float(filled), float(created), action, reason, seat, oid))
for k in orders_by_sym:
    orders_by_sym[k].sort()

# --- executor signal emits, indexed by strategy_id (emit wall-clock) --------
emits_by_seat = collections.defaultdict(list)
for line in open(EMITS):
    m = EMIT_RE.search(line)
    if not m:
        continue
    try:
        emit = datetime.fromisoformat(line.split(" ", 1)[0]).timestamp()
    except ValueError:
        continue
    sid, stype, inst, bar_time, bars_ago, action, lookback = m.groups()
    try:
        bt = datetime.fromisoformat(bar_time).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        continue
    emits_by_seat[sid].append((emit, bt, int(bars_ago), action, stype))
for k in emits_by_seat:
    emits_by_seat[k].sort()


def nearest(lst, t, tol):
    if not lst:
        return None
    times = [x[0] for x in lst]
    i = bisect.bisect_left(times, t)
    best = None
    for j in (i - 1, i, i + 1):
        if 0 <= j < len(lst):
            d = abs(lst[j][0] - t)
            if best is None or d < best[0]:
                best = (d, lst[j])
    return best[1] if best and best[0] <= tol else None


def band_of(b):
    if b < -0.25:
        return "neg"
    if b < 0.25:
        return "near0"
    if b < 0.75:
        return "mid"
    if b < 1.25:
        return "ONEBAR"
    return "far"


chain = collections.Counter()
offsets = collections.defaultdict(collections.Counter)
samples = collections.defaultdict(list)

for seat, sess, tier, direction, bt_s, lv_s, dt in PAIR_RE.findall(open(PAIRS).read()):
    if dt == "None" or seat not in seats:
        continue
    per, stype, root, btf = seats[seat]
    bt_t, lv_t, dt_s = float(bt_s), float(lv_s), float(dt)
    band = band_of(dt_s / per)
    chain["pairs"] += 1
    order = nearest(orders_by_sym.get(root) or [], lv_t, 3.0)
    if order is None:
        chain["no_order"] += 1
        continue
    chain["order_resolved"] += 1
    order_seat, created = order[4], order[1]
    emit = nearest(emits_by_seat.get(order_seat) or [], created, 5.0)
    if emit is None:
        chain["no_emit"] += 1
        continue
    chain["emit_resolved"] += 1
    _, sig_bar_left, bars_ago, _, _ = emit
    sig_bar_right = sig_bar_left + per
    off = round((sig_bar_right - bt_t) / per, 2)
    key = int(round(off)) if abs(off - round(off)) < 0.2 else "frac"
    offsets[band][key] += 1
    if len(samples[band]) < 8:
        samples[band].append(
            "seat=%s sess=%s per=%.0f dt_s=%+.1f bars_ago=%d "
            "sig_bar_right-bt_t=%+.1fs (=%+.2f bars) submit-bt=%+.1fs fill-submit=%.2fs"
            % (seat, sess, per, dt_s, bars_ago, sig_bar_right - bt_t, off,
               created - bt_t, order[0] - created))

print("chain:", dict(chain))
print("\n=== signal-bar alignment (executor right-edge MINUS backtest entry stamp), in bars ===")
print("  band     n     offset distribution")
for band in ("neg", "near0", "mid", "ONEBAR", "far"):
    n = sum(offsets[band].values())
    if not n:
        continue
    dist = ", ".join("%s:%d(%.1f%%)" % (k, v, 100.0 * v / n)
                     for k, v in sorted(offsets[band].items(), key=lambda kv: str(kv[0])))
    print("  %-7s %-5d %s" % (band, n, dist))

for band in ("near0", "ONEBAR", "far"):
    if samples[band]:
        print("\n--- %s samples ---" % band)
        for s in samples[band]:
            print("   " + s)
