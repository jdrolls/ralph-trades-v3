#!/usr/bin/env python3
"""#1339 attribution probe — read-only.

Classifies every scored fidelity pair by (live - bt) offset in ENTRY-BAR units and
joins each pair's live fill back to its `live_orders` row so the executor-side
timestamps (signal emit `bars_ago`, order `created_at`, `filled_at`) can be read
against the bar grid.

Inputs (all produced read-only, see the issue thread):
  /tmp/seatmap_1339.csv     seat_id|strategy_type_id|instrument_id|base_timeframe
  /tmp/lo_all_1339.csv      order_id|seat|contract_symbol|action|created_epoch|filled_epoch|signal_reason
  /tmp/ev_pairs_1323_after.log   execution_verify --dump-pairs output, htf fix ON
"""
import re
import bisect
import collections

SEATMAP = "/tmp/seatmap_1339.csv"
ORDERS = "/tmp/lo_all_1339.csv"
PAIRS = "/tmp/ev_pairs_1323_after.log"

UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def bar_period(base_tf, strategy_type_id):
    # _expected_entry_lag_secs: multi-timeframe strategies enter on their FINEST tf.
    if strategy_type_id == "trend_mtf":
        return 60.0
    try:
        return float(base_tf[:-1]) * UNITS[base_tf[-1]]
    except (ValueError, KeyError, IndexError):
        return 60.0


def load_seatmap():
    out = {}
    for line in open(SEATMAP):
        parts = line.strip().split("|")
        if len(parts) < 4:
            continue
        sid, stype, inst, btf = parts
        out[sid] = (bar_period(btf, stype), stype, inst.split(".")[0], btf)
    return out


def load_orders():
    by_sym = collections.defaultdict(list)
    for line in open(ORDERS):
        parts = line.rstrip("\n").split("|")
        if len(parts) < 7:
            continue
        oid, seat, sym, action, created, filled, reason = parts[:7]
        if not filled:
            continue
        root = sym.split(".")[0]
        by_sym[root].append((float(filled), float(created), action, reason, seat, oid))
    for k in by_sym:
        by_sym[k].sort()
    return by_sym


PAIR_RE = re.compile(
    r"seat=(\d+)\s+sess=(\S+)\s+tier=(\S+)\s+dir=(\S+).*?"
    r"bt_t=([-\d.eE+]+)\s+lv_t=([-\d.eE+]+)\s+dt_s=(None|[-\d.eE+]+)"
)


def load_pairs():
    return PAIR_RE.findall(open(PAIRS).read())


def band_of(bars):
    if bars < -0.25:
        return "neg"
    if bars < 0.25:
        return "near0"
    if bars < 0.75:
        return "mid"
    if bars < 1.25:
        return "ONEBAR"
    return "far"


def nearest_order(by_sym, root, t, tol=3.0):
    lst = by_sym.get(root) or []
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
    if best is None or best[0] > tol:
        return None
    return best[1]


def bars_ago_of(reason):
    m = re.search(r"bars_ago=(\d+)", reason)
    if m:
        return int(m.group(1))
    return 0 if reason else None


def main():
    seats = load_seatmap()
    by_sym = load_orders()
    rows = []
    for seat, sess, tier, direction, bt, lv, dt in load_pairs():
        if dt == "None" or seat not in seats:
            continue
        per, stype, root, btf = seats[seat]
        dt_s = float(dt)
        rows.append(
            dict(seat=seat, sess=sess, tier=tier, dir=direction, bt=float(bt),
                 lv=float(lv), dt=dt_s, bars=dt_s / per, per=per, stype=stype,
                 root=root, btf=btf, band=band_of(dt_s / per))
        )
    print("pairs=%d" % len(rows))

    # --- band shares -------------------------------------------------------
    tot = len(rows)
    counts = collections.Counter(r["band"] for r in rows)
    for b in ("neg", "near0", "mid", "ONEBAR", "far"):
        print("  %-7s %5d  %5.1f%%" % (b, counts[b], 100.0 * counts[b] / tot))

    # --- executor-side attribution ----------------------------------------
    print("\n=== bars_ago distribution per band (orders resolved within 3s of the live fill) ===")
    per_band = collections.defaultdict(collections.Counter)
    resolved = collections.Counter()
    unresolved = collections.Counter()
    submit_lag = collections.defaultdict(list)
    for r in rows:
        o = nearest_order(by_sym, r["root"], r["lv"])
        if o is None:
            unresolved[r["band"]] += 1
            continue
        resolved[r["band"]] += 1
        ba = bars_ago_of(o[3])
        per_band[r["band"]][ba] += 1
        r["order"] = o
        # how late was the SUBMIT itself, relative to the backtest entry stamp
        submit_lag[r["band"]].append(o[1] - r["bt"])
        # broker-side latency
        r["fill_latency"] = o[0] - o[1]
    for b in ("neg", "near0", "mid", "ONEBAR", "far"):
        n = resolved[b]
        if not n:
            continue
        dist = ", ".join("bars_ago=%s:%d(%.1f%%)" % (k, v, 100.0 * v / n)
                         for k, v in sorted(per_band[b].items(), key=lambda kv: (kv[0] is None, kv[0])))
        print("  %-7s resolved=%-5d unresolved=%-5d  %s" % (b, n, unresolved[b], dist))

    # --- where does the lateness live: submit or fill? ---------------------
    print("\n=== lateness decomposition (resolved pairs) ===")
    print("  band     n     median(submit-bt)  median(fill-submit)  median(dt_s)")
    for b in ("near0", "mid", "ONEBAR", "far"):
        sel = [r for r in rows if r["band"] == b and "order" in r]
        if not sel:
            continue
        def med(xs):
            xs = sorted(xs)
            return xs[len(xs) // 2]
        print("  %-7s %-5d %14.1fs %19.2fs %13.1fs" % (
            b, len(sel), med([r["order"][1] - r["bt"] for r in sel]),
            med([r["fill_latency"] for r in sel]), med([r["dt"] for r in sel])))

    # --- concentration checks (mispair scatter vs real-cause concentration) --
    print("\n=== ONEBAR concentration ===")
    ob = [r for r in rows if r["band"] == "ONEBAR"]
    allr = rows
    for key in ("root", "stype", "btf"):
        tot_by = collections.Counter(r[key] for r in allr)
        ob_by = collections.Counter(r[key] for r in ob)
        print("  by %s:" % key)
        for k in sorted(tot_by, key=lambda k: -ob_by[k]):
            if tot_by[k] < 30:
                continue
            print("    %-10s onebar=%-4d of %-5d  %5.1f%%" % (k, ob_by[k], tot_by[k],
                                                              100.0 * ob_by[k] / tot_by[k]))

    # --- mispair test: is there a NEARER backtest counterpart? --------------
    # Within a (seat, session), does another scored pair's bt entry sit closer to
    # THIS live fill than its own bt entry does, same direction?
    print("\n=== mispair probe: same-seat/session same-direction bt entry nearer to this live fill ===")
    by_key = collections.defaultdict(list)
    for r in rows:
        by_key[(r["seat"], r["sess"])].append(r)
    nearer = collections.Counter()
    band_tot = collections.Counter()
    for key, group in by_key.items():
        for r in group:
            band_tot[r["band"]] += 1
            own = abs(r["lv"] - r["bt"])
            for other in group:
                if other is r or other["dir"] != r["dir"]:
                    continue
                if abs(r["lv"] - other["bt"]) < own:
                    nearer[r["band"]] += 1
                    break
    for b in ("neg", "near0", "mid", "ONEBAR", "far"):
        if band_tot[b]:
            print("  %-7s %4d of %-5d  %5.1f%% have a nearer same-direction scored bt entry"
                  % (b, nearer[b], band_tot[b], 100.0 * nearer[b] / band_tot[b]))


if __name__ == "__main__":
    main()
