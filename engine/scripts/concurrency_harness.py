#!/usr/bin/env python3
"""Concurrency / fill-latency harness for issue #407.

Quantifies how the live executor's *serial* dispatch loop staggers the fills
of identical strategies, and how much a *concurrent* dispatch would compress
that stagger.

Background (issue #407)
-----------------------
A bar-close signal is a single event. K identical strategies firing on the
same bar should — in a frictionless simulator — fill at one price. They do
not, because ``engine/src/live/executor.py`` dispatches strategies serially:

    for strategy in self.strategies:          # executor.py ~5650 (serial)
        ...
        await self._send_order_now(...)        # executor.py ~1565 (sync round-trip)
            result = await self._execute_crosstrade(...)   # network round-trip

N strategies firing the same bar dispatch one-at-a-time, each blocking on its
own broker round-trip, each filling at whatever the market is when its turn
comes up. The seconds-apart stagger and sign-flipping fill divergence are
entirely architecture friction, not market reality.

This harness does NOT touch the executor. It answers "where is the bottleneck
and how big is it" with data, and validates the concurrent-dispatch fix
candidate before any executor change lands. Two modes:

  measure-existing  Mine ``live_orders`` for the same-winner duplicate
                    deployments already running (the natural experiment), group
                    orders that fired on the same signal, and report dispatch
                    spread / fill-price spread / broker round-trip as a function
                    of the number of concurrent accounts (N). Read-only.

  bench-dispatch    Controlled async micro-benchmark. Using a per-order
                    round-trip latency (defaulted from real data or overridden
                    with --latency-ms), compare the serial for-loop dispatch
                    against an asyncio.gather dispatch across K = 2..32 and
                    report the dispatch-spread compression. No DB needed.

The two modes connect: measure-existing produces the empirical latency that
bench-dispatch models, and bench-dispatch quantifies the upside of fix
candidate #1 (concurrent dispatch) against that real latency.

SAFETY: this script issues SELECT statements only. It never writes to the DB
and never places an order. bench-dispatch sleeps; it does not call a broker.

Usage
-----
    # On dora (DB local), real-data forensics over the last 7 days:
    python engine/scripts/concurrency_harness.py measure-existing --days 7

    # Same, machine-readable:
    python engine/scripts/concurrency_harness.py measure-existing --days 7 --json

    # Dispatch model driven by a measured 2.3s round-trip:
    python engine/scripts/concurrency_harness.py bench-dispatch --latency-ms 2300
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional

# ---------------------------------------------------------------------------
# DB plumbing — mirrors the fallback chain used by sibling engine scripts
# (engine/scripts/bar_drift_analyzer.py:_get_db_url).
# ---------------------------------------------------------------------------


def _get_db_url() -> str:
    """Resolve DATABASE_URL with the same fallback chain other scripts use."""
    url = os.environ.get("DATABASE_URL")
    if url:
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        return url
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "ralph")
    pw = os.environ.get("POSTGRES_PASSWORD", "ralph")
    db = os.environ.get("POSTGRES_DB", "ralph")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class OrderRow:
    """One row from live_orders joined to its strategy / winner / instrument."""

    winner_id: str
    codename: str
    instrument: str
    strategy_type: str
    sim_account_id: int
    order_id: int
    action: str
    signal_reason: Optional[str]
    created_at: datetime
    filled_at: Optional[datetime]
    avg_fill_price: Optional[float]
    status: str
    tick_size: Optional[float]


@dataclass
class SignalGroup:
    """A cluster of orders judged to be ONE signal fired across N accounts.

    Grouping key is (winner_id, action) with a time-window cut: within a
    winner+action stream sorted by created_at, a gap larger than
    ``window_seconds`` starts a new group. Each group should represent the
    same bar-close signal propagating to each deployed account.
    """

    winner_id: str
    codename: str
    instrument: str
    strategy_type: str
    action: str
    orders: list[OrderRow] = field(default_factory=list)

    @property
    def n_accounts(self) -> int:
        return len({o.sim_account_id for o in self.orders})

    @property
    def first_created(self) -> datetime:
        return min(o.created_at for o in self.orders)

    @property
    def signal_reasons(self) -> list[str]:
        return sorted({(o.signal_reason or "").strip() for o in self.orders})

    def dispatch_spread_s(self) -> float:
        """Seconds between the first and last order's created_at in the group.

        This is the serial-loop stagger: how long the executor took to get
        around to dispatching every account's copy of this one signal.
        """
        ts = [o.created_at for o in self.orders]
        return (max(ts) - min(ts)).total_seconds()

    def fill_spread_price(self) -> Optional[float]:
        """Max - min avg_fill_price across the group (None if <2 filled)."""
        fills = [o.avg_fill_price for o in self.orders if o.avg_fill_price is not None]
        if len(fills) < 2:
            return None
        return max(fills) - min(fills)

    def fill_spread_ticks(self) -> Optional[float]:
        """fill_spread_price expressed in ticks (None if tick_size unknown)."""
        spread = self.fill_spread_price()
        if spread is None:
            return None
        ticks = [o.tick_size for o in self.orders if o.tick_size]
        if not ticks:
            return None
        tick_size = ticks[0]
        if tick_size <= 0:
            return None
        return spread / tick_size

    def roundtrips_s(self) -> list[float]:
        """Per-order broker round-trip: filled_at - created_at, in seconds."""
        out: list[float] = []
        for o in self.orders:
            if o.filled_at is not None and o.created_at is not None:
                out.append((o.filled_at - o.created_at).total_seconds())
        return out


# ---------------------------------------------------------------------------
# Mode A: measure-existing
# ---------------------------------------------------------------------------


def group_orders(rows: list[OrderRow], window_seconds: float) -> list[SignalGroup]:
    """Cluster orders into per-signal groups.

    Sort within (winner_id, action) by created_at; a gap > window_seconds
    starts a new group. Pure function — unit-tested without a DB.
    """
    by_key: dict[tuple[str, str], list[OrderRow]] = {}
    for r in rows:
        by_key.setdefault((r.winner_id, r.action), []).append(r)

    groups: list[SignalGroup] = []
    for (winner_id, action), key_rows in by_key.items():
        key_rows.sort(key=lambda o: o.created_at)
        current: list[OrderRow] = []
        last_ts: Optional[datetime] = None
        for r in key_rows:
            if last_ts is not None and (r.created_at - last_ts).total_seconds() > window_seconds:
                groups.append(_make_group(current))
                current = []
            current.append(r)
            last_ts = r.created_at
        if current:
            groups.append(_make_group(current))
    return groups


def _make_group(orders: list[OrderRow]) -> SignalGroup:
    head = orders[0]
    return SignalGroup(
        winner_id=head.winner_id,
        codename=head.codename,
        instrument=head.instrument,
        strategy_type=head.strategy_type,
        action=head.action,
        orders=list(orders),
    )


def _percentile(values: list[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile; None on empty input."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[k]


def summarize_by_n(
    groups: list[SignalGroup],
    deploy_counts: dict[str, int],
) -> dict[str, Any]:
    """Aggregate group metrics bucketed by N (accounts that fired in the group).

    deploy_counts maps winner_id -> number of enabled bench deployments, so a
    group whose order-count is below the deploy-count is flagged as having
    dropped the signal on some accounts.
    """
    buckets: dict[int, dict[str, list[float]]] = {}
    drops: list[dict[str, Any]] = []

    for g in groups:
        if g.n_accounts < 2:
            continue  # not a multi-account signal — nothing to compare
        n = g.n_accounts
        b = buckets.setdefault(n, {"dispatch_spread": [], "fill_ticks": [], "roundtrip": []})
        b["dispatch_spread"].append(g.dispatch_spread_s())
        ft = g.fill_spread_ticks()
        if ft is not None:
            b["fill_ticks"].append(ft)
        b["roundtrip"].extend(g.roundtrips_s())

        deployed = deploy_counts.get(g.winner_id, 0)
        if deployed and g.n_accounts < deployed:
            drops.append({
                "winner_id": g.winner_id,
                "codename": g.codename,
                "action": g.action,
                "first_created": g.first_created.isoformat(),
                "fired_accounts": g.n_accounts,
                "deployed_accounts": deployed,
                "dropped": deployed - g.n_accounts,
            })

    table: list[dict[str, Any]] = []
    for n in sorted(buckets):
        b = buckets[n]
        table.append({
            "n_accounts": n,
            "groups": len(b["dispatch_spread"]),
            "median_dispatch_spread_s": round(statistics.median(b["dispatch_spread"]), 3),
            "p95_dispatch_spread_s": round(_percentile(b["dispatch_spread"], 95) or 0.0, 3),
            "max_dispatch_spread_s": round(max(b["dispatch_spread"]), 3),
            "median_fill_spread_ticks": (
                round(statistics.median(b["fill_ticks"]), 2) if b["fill_ticks"] else None
            ),
            "max_fill_spread_ticks": (
                round(max(b["fill_ticks"]), 2) if b["fill_ticks"] else None
            ),
            "median_roundtrip_s": (
                round(statistics.median(b["roundtrip"]), 3) if b["roundtrip"] else None
            ),
            "p95_roundtrip_s": (
                round(_percentile(b["roundtrip"], 95) or 0.0, 3) if b["roundtrip"] else None
            ),
        })

    return {"by_n": table, "dropped_signals": drops}


def fetch_orders(days: int) -> tuple[list[OrderRow], dict[str, int]]:
    """Load duplicate-winner bench orders and the per-winner deploy counts."""
    from sqlalchemy import create_engine, text

    eng = create_engine(_get_db_url(), pool_pre_ping=True)
    rows: list[OrderRow] = []
    deploy_counts: dict[str, int] = {}
    # try/finally dispose mirrors the sibling convention in
    # bar_drift_analyzer.py — never leak the connection pool, even on the
    # early-return path when no duplicate winners exist.
    try:
        with eng.connect() as conn:
            deploy_rows = conn.execute(text(
                """
                SELECT winner_id::text AS winner_id, COUNT(*) AS n
                FROM live_strategies
                WHERE role = 'bench' AND is_enabled = true
                GROUP BY winner_id
                HAVING COUNT(*) > 1
                """
            )).fetchall()
            deploy_counts = {r.winner_id: int(r.n) for r in deploy_rows}

            if not deploy_counts:
                return [], {}

            result = conn.execute(text(
            """
            SELECT
              ls.winner_id::text   AS winner_id,
              w.name               AS codename,
              i.symbol             AS instrument,
              st.name              AS strategy_type,
              ls.sim_account_id    AS sim_account_id,
              lo.id                AS order_id,
              lo.action            AS action,
              lo.signal_reason     AS signal_reason,
              lo.created_at        AS created_at,
              lo.filled_at         AS filled_at,
              lo.avg_fill_price    AS avg_fill_price,
              lo.status            AS status,
              i.tick_size          AS tick_size
            FROM live_orders lo
            JOIN live_strategies ls ON lo.live_strategy_id = ls.id
            JOIN winners w          ON ls.winner_id = w.id
            JOIN instruments i      ON w.instrument_id = i.id
            JOIN strategy_types st  ON w.strategy_type_id = st.id
            WHERE ls.role = 'bench' AND ls.is_enabled = true
              AND lo.created_at >= NOW() - (:days || ' days')::interval
              AND ls.winner_id IN (
                  SELECT winner_id FROM live_strategies
                  WHERE role = 'bench' AND is_enabled = true
                  GROUP BY winner_id HAVING COUNT(*) > 1
              )
            ORDER BY ls.winner_id, lo.action, lo.created_at
            """
        ), {"days": days}).fetchall()
    finally:
        eng.dispose()

    for r in result:
        rows.append(OrderRow(
            winner_id=r.winner_id,
            codename=r.codename,
            instrument=r.instrument,
            strategy_type=r.strategy_type,
            sim_account_id=int(r.sim_account_id),
            order_id=int(r.order_id),
            action=r.action,
            signal_reason=r.signal_reason,
            created_at=r.created_at,
            filled_at=r.filled_at,
            avg_fill_price=float(r.avg_fill_price) if r.avg_fill_price is not None else None,
            status=r.status,
            tick_size=float(r.tick_size) if r.tick_size is not None else None,
        ))
    return rows, deploy_counts


def run_measure_existing(args: argparse.Namespace) -> dict[str, Any]:
    rows, deploy_counts = fetch_orders(args.days)
    groups = group_orders(rows, args.window_seconds)
    summary = summarize_by_n(groups, deploy_counts)
    summary["meta"] = {
        "days": args.days,
        "window_seconds": args.window_seconds,
        "total_orders": len(rows),
        "duplicate_winners": len(deploy_counts),
        "multi_account_signal_groups": sum(1 for g in groups if g.n_accounts >= 2),
    }

    # Make an empty / degenerate result LOUD and distinguishable from a healthy
    # "no divergence" run — a silently-broken query, a wrong DB target, or a
    # mistuned window must never read as "all good". (issue #407 review F1)
    warnings: list[str] = []
    if summary["meta"]["duplicate_winners"] == 0:
        warnings.append(
            "NO duplicate-winner bench deployments found — either none exist OR the "
            "query/DB target is wrong. Verify: SELECT winner_id, COUNT(*) FROM "
            "live_strategies WHERE role='bench' AND is_enabled=true GROUP BY winner_id "
            "HAVING COUNT(*)>1;"
        )
    elif summary["meta"]["total_orders"] == 0:
        warnings.append(
            f"{summary['meta']['duplicate_winners']} duplicate winners exist but ZERO "
            f"orders in the last {args.days}d — either no signals fired in the window OR "
            "the live_orders join returned nothing unexpectedly."
        )
    elif summary["meta"]["multi_account_signal_groups"] == 0:
        warnings.append(
            f"{summary['meta']['total_orders']} orders found but ZERO multi-account signal "
            f"groups at window={args.window_seconds}s — check the grouping window or the "
            "deployment topology."
        )
    for w in warnings:
        print(f"[concurrency_harness] WARNING: {w}", file=sys.stderr)
    summary["warnings"] = warnings
    return summary


def print_measure_existing(summary: dict[str, Any]) -> None:
    meta = summary["meta"]
    print("═══ MEASURE-EXISTING — same-signal fill divergence (issue #407) ═══")
    print(f"  lookback: {meta['days']}d   group window: {meta['window_seconds']}s")
    print(f"  duplicate winners: {meta['duplicate_winners']}   "
          f"orders: {meta['total_orders']}   "
          f"multi-account signal groups: {meta['multi_account_signal_groups']}")
    print()
    if not summary["by_n"]:
        print("  (no multi-account signal groups found in the window)")
    else:
        hdr = (f"  {'N':>3} {'groups':>7} {'disp_med_s':>11} {'disp_p95_s':>11} "
               f"{'disp_max_s':>11} {'fill_med_tk':>12} {'fill_max_tk':>12} {'rt_med_s':>9}")
        print(hdr)
        print("  " + "-" * (len(hdr) - 2))
        for row in summary["by_n"]:
            print(f"  {row['n_accounts']:>3} {row['groups']:>7} "
                  f"{row['median_dispatch_spread_s']:>11} "
                  f"{row['p95_dispatch_spread_s']:>11} "
                  f"{row['max_dispatch_spread_s']:>11} "
                  f"{str(row['median_fill_spread_ticks']):>12} "
                  f"{str(row['max_fill_spread_ticks']):>12} "
                  f"{str(row['median_roundtrip_s']):>9}")
    drops = summary["dropped_signals"]
    print()
    print(f"  dropped signals (some deployed accounts missed the signal): {len(drops)}")
    for d in drops[:15]:
        print(f"    {d['codename']:<22} {d['action']:<5} {d['first_created']}  "
              f"fired {d['fired_accounts']}/{d['deployed_accounts']} "
              f"(dropped {d['dropped']})")
    if len(drops) > 15:
        print(f"    ... and {len(drops) - 15} more")


# ---------------------------------------------------------------------------
# Mode B: bench-dispatch (controlled async micro-benchmark)
# ---------------------------------------------------------------------------


async def _dispatch_one(latency_s: float, start: float, offsets: list[float]) -> None:
    """Model one strategy's broker round-trip: sleep, then record completion.

    Mirrors the shape of executor._send_order_now's ``await
    _execute_crosstrade`` — a single awaited round-trip. The recorded offset is
    when this order's fill lands relative to the batch start.
    """
    await asyncio.sleep(latency_s)
    offsets.append(time.monotonic() - start)


async def _dispatch_serial(k: int, latency_s: float) -> list[float]:
    """Current executor model: await each dispatch one after another."""
    offsets: list[float] = []
    start = time.monotonic()
    for _ in range(k):
        await _dispatch_one(latency_s, start, offsets)
    return offsets


async def _dispatch_concurrent(k: int, latency_s: float) -> list[float]:
    """Fix-candidate model: dispatch all K via asyncio.gather."""
    offsets: list[float] = []
    start = time.monotonic()
    await asyncio.gather(*[_dispatch_one(latency_s, start, offsets) for _ in range(k)])
    return offsets


def _spread(offsets: list[float]) -> float:
    return (max(offsets) - min(offsets)) if offsets else 0.0


def run_bench_dispatch(args: argparse.Namespace) -> dict[str, Any]:
    latency_s = args.latency_ms / 1000.0
    ks = args.k_values
    rows: list[dict[str, Any]] = []
    for k in ks:
        serial = asyncio.run(_dispatch_serial(k, latency_s))
        concurrent = asyncio.run(_dispatch_concurrent(k, latency_s))
        serial_spread = _spread(serial)
        concurrent_spread = _spread(concurrent)
        serial_total = max(serial) if serial else 0.0
        concurrent_total = max(concurrent) if concurrent else 0.0
        rows.append({
            "k": k,
            "serial_dispatch_spread_s": round(serial_spread, 4),
            "serial_total_s": round(serial_total, 4),
            "concurrent_dispatch_spread_s": round(concurrent_spread, 4),
            "concurrent_total_s": round(concurrent_total, 4),
            # End-to-end speedup of dispatching all K concurrently vs serially.
            # Trends toward K (concurrent finishes in ~one round-trip; serial in K).
            # We deliberately report this stable ratio rather than the
            # spread ratio, whose denominator (concurrent spread) is ~0 and
            # produces meaningless precision.
            "total_speedup_x": (
                round(serial_total / concurrent_total, 1)
                if concurrent_total > 1e-9 else None
            ),
        })
    return {
        "meta": {"latency_ms": args.latency_ms, "k_values": ks},
        "by_k": rows,
    }


def print_bench_dispatch(result: dict[str, Any]) -> None:
    meta = result["meta"]
    print("═══ BENCH-DISPATCH — serial vs concurrent dispatch model (issue #407) ═══")
    print(f"  per-order round-trip latency: {meta['latency_ms']}ms")
    print("  (models executor _send_order_now dispatch ordering — sleeps, no broker call)")
    print()
    hdr = (f"  {'K':>4} {'serial_spread_s':>16} {'serial_total_s':>15} "
           f"{'concur_spread_s':>16} {'concur_total_s':>15} {'speedup_x':>10}")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    for row in result["by_k"]:
        print(f"  {row['k']:>4} {row['serial_dispatch_spread_s']:>16} "
              f"{row['serial_total_s']:>15} {row['concurrent_dispatch_spread_s']:>16} "
              f"{row['concurrent_total_s']:>15} "
              f"{str(row['total_speedup_x']):>10}")
    print()
    print("  Serial spread grows ~linearly with K (each order waits for the prior).")
    print("  Concurrent spread stays ~flat — all K fire within one round-trip.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_k_values(raw: str) -> list[int]:
    return [int(x) for x in raw.split(",") if x.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Concurrency / fill-latency harness for issue #407 (read-only).",
    )
    sub = p.add_subparsers(dest="mode", required=True)

    m = sub.add_parser("measure-existing", help="Mine live_orders for same-signal fill divergence.")
    m.add_argument("--days", type=int, default=7, help="Lookback window in days (default 7).")
    m.add_argument("--window-seconds", type=float, default=120.0,
                   help="Max created_at gap to treat orders as one signal (default 120).")
    m.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    b = sub.add_parser("bench-dispatch", help="Serial-vs-concurrent dispatch micro-benchmark.")
    b.add_argument("--latency-ms", type=float, default=2300.0,
                   help="Per-order broker round-trip latency in ms (default 2300, ~real CL).")
    b.add_argument("--k-values", type=_parse_k_values, default=[2, 4, 8, 16, 32],
                   help="Comma-separated strategy counts to test (default 2,4,8,16,32).")
    b.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.mode == "measure-existing":
            summary = run_measure_existing(args)
            if args.json:
                print(json.dumps(summary, indent=2, default=str))
            else:
                print_measure_existing(summary)
        elif args.mode == "bench-dispatch":
            result = run_bench_dispatch(args)
            if args.json:
                print(json.dumps(result, indent=2, default=str))
            else:
                print_bench_dispatch(result)
        else:  # pragma: no cover — argparse enforces required subcommand
            return 2
    except Exception as e:  # surface, do not swallow
        print(f"[concurrency_harness] ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
