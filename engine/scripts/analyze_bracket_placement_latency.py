#!/usr/bin/env python3
"""Measure the entry-fill → bracket-stop PLACEMENT gap, per instrument (issue #752).

AC-5 follow-up to #654 / #661. The sibling tool ``analyze_nt_bracket_placement.py``
reconstructs the wire-observable *managed window* from the Rithmic broker trace, but it
cannot see the true local-order placement instant (the stop/TP are local NT orders,
never wire-transmitted until triggered — see docs/NT_BRACKET_PLACEMENT_GAP.md).

This tool reads the DIRECT placement signal now captured by ``RalphFillsExporter.cs``
(Account.OrderUpdate → /order_update → ``nt_order_events``): the earliest
Submitted/Accepted timestamp of each stop leg, joined against the entry fill it
protects (``nt_executions``). gap = stop_submit − entry_fill.

Matching rule: a stop leg is attributed to the LATEST entry fill on the SAME
(account, instrument) at or before the stop's submit time, within ``--window`` seconds.
Any stop with no entry fill inside that window is surfaced as a loud COVERAGE GAP
(never silently dropped), mirroring the sibling tool's honesty discipline.

Stdlib-only + loadable by file path, so the unit test is immune to the engine's
sys.modules-pollution class (matches analyze_nt_bracket_placement.py).

Usage:
    python3 engine/scripts/analyze_bracket_placement_latency.py [--since 2026-07-03] \
        [--account BX103090-04] [--window 120] [--dsn "dbname=ralph ..."]

Forward-looking: the series accumulates going forward — an empty result before any
OrderUpdate rows have been captured is expected, not an error.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass, field

# Stop-order types that constitute the protective bracket leg. Ralph enters with
# market/limit orders, so a StopMarket/StopLimit is unambiguously a protective
# stop — unlike the TP leg (a Limit, indistinguishable by type from a limit entry).
STOP_ORDER_TYPES = ("StopMarket", "StopLimit")

# Order states that represent the order reaching the venue. The EARLIEST of these
# per order is the placement instant.
PLACEMENT_STATES = ("Submitted", "Accepted")

DEFAULT_WINDOW_S = 120.0


@dataclass
class PlacementGap:
    instrument: str
    account: str
    order_id: str
    oco_id: str
    gap_s: float
    stop_submit_epoch: float
    entry_fill_epoch: float


@dataclass
class CoverageGap:
    order_id: str
    account: str
    instrument: str
    reason: str


@dataclass
class Analysis:
    gaps: list = field(default_factory=list)
    coverage_gaps: list = field(default_factory=list)


def _earliest_stop_placement(order_events):
    """Collapse order events to the EARLIEST placement (Submitted/Accepted) time
    per stop order_id. Returns {order_id: {account, instrument, oco_id, epoch}}."""
    best = {}
    for ev in order_events:
        if ev.get("order_type") not in STOP_ORDER_TYPES:
            continue
        if ev.get("order_state") not in PLACEMENT_STATES:
            continue
        epoch = ev.get("nt_time")
        if epoch is None:
            continue
        oid = ev.get("order_id")
        if not oid:
            continue
        cur = best.get(oid)
        if cur is None or epoch < cur["epoch"]:
            best[oid] = {
                "account": ev.get("account") or "unknown",
                "instrument": ev.get("instrument") or "unknown",
                "oco_id": ev.get("oco_id") or "",
                "epoch": epoch,
            }
    return best


def compute_placement_gaps(order_events, fills, window_s=DEFAULT_WINDOW_S) -> Analysis:
    """Pure core. Match each stop leg's earliest placement to the preceding entry
    fill on the same (account, instrument) within ``window_s`` seconds.

    order_events: iterable of dicts {order_id, account, instrument, order_type,
                  order_state, oco_id, nt_time(epoch)}.
    fills:        iterable of dicts {account, instrument, nt_time(epoch)}.
    """
    stops = _earliest_stop_placement(order_events)

    fills_by_key = defaultdict(list)
    for fx in fills:
        epoch = fx.get("nt_time")
        if epoch is None:
            continue
        key = (fx.get("account") or "unknown", fx.get("instrument") or "unknown")
        fills_by_key[key].append(epoch)
    for key in fills_by_key:
        fills_by_key[key].sort()

    out = Analysis()
    for oid in sorted(stops):  # deterministic order
        s = stops[oid]
        key = (s["account"], s["instrument"])
        submit = s["epoch"]
        candidates = fills_by_key.get(key, [])

        # Latest fill at or before the stop submit.
        entry = None
        for ft in candidates:
            if ft <= submit:
                entry = ft
            else:
                break  # sorted ascending — no later fill can qualify
        if entry is None:
            out.coverage_gaps.append(CoverageGap(
                oid, s["account"], s["instrument"],
                "no entry fill on this (account, instrument) at or before stop submit",
            ))
            continue
        gap = submit - entry
        if gap > window_s:
            out.coverage_gaps.append(CoverageGap(
                oid, s["account"], s["instrument"],
                f"nearest preceding fill is {gap:.1f}s before submit (> {window_s:.0f}s window)",
            ))
            continue
        out.gaps.append(PlacementGap(
            instrument=s["instrument"], account=s["account"], order_id=oid,
            oco_id=s["oco_id"], gap_s=gap, stop_submit_epoch=submit,
            entry_fill_epoch=entry,
        ))
    return out


def percentile(values, p):
    """Linear-interpolation percentile (p in [0,100]) over an unsorted list."""
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    rank = (p / 100.0) * (len(xs) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(xs) - 1)
    frac = rank - lo
    return xs[lo] + (xs[hi] - xs[lo]) * frac


def summarize_by_instrument(gaps):
    """Return {instrument: {n, p50, p90, max}} in ms, from PlacementGap list."""
    by_instr = defaultdict(list)
    for g in gaps:
        by_instr[g.instrument].append(g.gap_s)
    summary = {}
    for instr, vals in by_instr.items():
        summary[instr] = {
            "n": len(vals),
            "p50_ms": percentile(vals, 50) * 1000.0,
            "p90_ms": percentile(vals, 90) * 1000.0,
            "max_ms": max(vals) * 1000.0,
        }
    return summary


def render_report(analysis: Analysis) -> str:
    lines = []
    lines.append("=== NT bracket-stop PLACEMENT latency (entry fill → stop submit) ===")
    summary = summarize_by_instrument(analysis.gaps)
    if not summary:
        lines.append("(no matched stop placements — no OrderUpdate stop legs joined to an entry fill yet)")
    else:
        lines.append(f"{'instrument':<16} {'n':>4} {'p50_ms':>10} {'p90_ms':>10} {'max_ms':>10}")
        for instr in sorted(summary):
            s = summary[instr]
            lines.append(f"{instr:<16} {s['n']:>4} {s['p50_ms']:>10.1f} {s['p90_ms']:>10.1f} {s['max_ms']:>10.1f}")
    if analysis.coverage_gaps:
        lines.append("")
        lines.append(f"⚠ COVERAGE GAP — {len(analysis.coverage_gaps)} stop leg(s) not matched to an entry fill:")
        for cg in analysis.coverage_gaps:
            lines.append(f"    order_id={cg.order_id} account={cg.account} instrument={cg.instrument} — {cg.reason}")
    return "\n".join(lines)


def _fetch_from_db(dsn, since, account, window_s):
    import psycopg2  # imported lazily so the module (and its unit tests) load without a DB

    stop_where = ["order_type = ANY(%s)", "order_state = ANY(%s)"]
    stop_args = [list(STOP_ORDER_TYPES), list(PLACEMENT_STATES)]
    fill_where = []
    fill_args = []
    if since:
        stop_where.append("nt_time >= %s")
        stop_args.append(since)
        # Widen the fill window a little so a fill just before `since` can still
        # anchor a stop at `since`.
        fill_where.append("nt_time >= %s::timestamptz - (%s || ' seconds')::interval")
        fill_args.extend([since, str(window_s)])
    if account:
        stop_where.append("account = %s")
        stop_args.append(account)
        fill_where.append("account = %s")
        fill_args.append(account)

    stop_sql = (
        "SELECT order_id, account, instrument, order_type, order_state, oco_id, "
        "EXTRACT(EPOCH FROM nt_time) FROM nt_order_events WHERE "
        + " AND ".join(stop_where)
    )
    fill_sql = (
        "SELECT account, instrument, EXTRACT(EPOCH FROM nt_time) FROM nt_executions"
        + (" WHERE " + " AND ".join(fill_where) if fill_where else "")
    )

    with psycopg2.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(stop_sql, stop_args)
            order_events = [
                {
                    "order_id": r[0], "account": r[1], "instrument": r[2],
                    "order_type": r[3], "order_state": r[4], "oco_id": r[5],
                    "nt_time": float(r[6]),
                }
                for r in cur.fetchall()
            ]
            cur.execute(fill_sql, fill_args)
            fills = [
                {"account": r[0], "instrument": r[1], "nt_time": float(r[2])}
                for r in cur.fetchall()
            ]
    return order_events, fills


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", help="only stops with nt_time >= this (YYYY-MM-DD or ISO ts)")
    ap.add_argument("--account", help="restrict to one account name")
    ap.add_argument("--window", type=float, default=DEFAULT_WINDOW_S,
                    help=f"max entry-fill → stop-submit gap to accept, seconds (default {DEFAULT_WINDOW_S:.0f})")
    ap.add_argument("--dsn", default="dbname=ralph user=ralph password=ralph host=localhost",
                    help="psycopg2 DSN for the ralph DB")
    args = ap.parse_args(argv)

    try:
        order_events, fills = _fetch_from_db(args.dsn, args.since, args.account, args.window)
    except Exception as e:  # noqa: BLE001 — surface DB errors loudly, don't fake a clean run
        print(f"ERROR: DB query failed: {e}", file=sys.stderr)
        return 1

    analysis = compute_placement_gaps(order_events, fills, window_s=args.window)
    print(render_report(analysis))
    return 0


if __name__ == "__main__":
    sys.exit(main())
