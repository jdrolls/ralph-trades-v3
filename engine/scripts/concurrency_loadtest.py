#!/usr/bin/env python3
"""Live concurrency load test for #407 — sim accounts ONLY.

Sends batches of N concurrent bracket orders through the REAL CrossTrade path
(`CrossTradeTrader.place_bracket`, the same call the executor uses) to measure
end-to-end throughput and latency now that dispatch is concurrent. Confirms
CrossTrade + NinjaTrader handle concurrent orders and surfaces the next
bottleneck after the serial loop (the httpx pool `max_connections=10` and the
client's `MAX_REQUESTS_PER_MINUTE=60` rate limit).

SAFETY (hard-gated, non-negotiable):
  * Target account MUST be environment in {sim, demo-test} AND role in
    {test, bench} AND NOT role 'copy_master' AND NOT linked to any
    prop_farm_accounts row with status in (eval, pa_pending, pa_active, funded,
    payout_received). The script ABORTS (exit 2) before sending a single order
    if any check fails. Real-money copy-trade masters (SimCT-*) can never be
    targeted.
  * Tight TP/SL (default 4 ticks each) so positions open and close fast.
  * Flattens the account after every batch (unless --no-flatten).

Usage (run on dora, where the DB + CrossTrade creds live):
    python engine/scripts/concurrency_loadtest.py --account SimRalph-test \
        --instrument MES.v.0 --counts 5,25,50,100 --tp-ticks 4 --sl-ticks 4
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional

# --- safety gate -----------------------------------------------------------

# prop lifecycle statuses that mean "real money downstream" — never target.
_UNSAFE_PROP_STATUSES = {"eval", "pa_pending", "pa_active", "funded", "payout_received"}
_SAFE_ROLES = {"test", "bench"}
_SAFE_ENVIRONMENTS = {"sim", "demo"}


def _get_db_url() -> str:
    import os
    url = os.environ.get("DATABASE_URL")
    if url:
        return "postgresql://" + url[len("postgres://"):] if url.startswith("postgres://") else url
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "ralph")
    pw = os.environ.get("POSTGRES_PASSWORD", "ralph")
    db = os.environ.get("POSTGRES_DB", "ralph")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def assert_account_safe(account_name: str) -> dict[str, Any]:
    """Return the sim_account row if safe to load-test; raise SystemExit(2) otherwise."""
    from sqlalchemy import create_engine, text

    eng = create_engine(_get_db_url(), pool_pre_ping=True)
    try:
        with eng.connect() as conn:
            row = conn.execute(text(
                "SELECT id, name, environment, role FROM sim_accounts WHERE broker_account_name = :n"
            ), {"n": account_name}).fetchone()
            if row is None:
                _abort(f"account '{account_name}' not found in sim_accounts")
            if row.role == "copy_master":
                _abort(f"account '{account_name}' is a copy_master — real-money fan-out risk. REFUSING.")
            if row.role not in _SAFE_ROLES:
                _abort(f"account '{account_name}' role='{row.role}' not in {_SAFE_ROLES}. REFUSING.")
            if row.environment not in _SAFE_ENVIRONMENTS:
                _abort(f"account '{account_name}' environment='{row.environment}' not sim/demo. REFUSING.")
            prop = conn.execute(text(
                """
                SELECT account_name, status FROM prop_farm_accounts
                WHERE sim_account_id = :sid AND status = ANY(:bad)
                """
            ), {"sid": row.id, "bad": list(_UNSAFE_PROP_STATUSES)}).fetchall()
            if prop:
                names = ", ".join(f"{p.account_name}({p.status})" for p in prop)
                _abort(f"account '{account_name}' is linked to live prop accounts: {names}. REFUSING.")
        return {"id": row.id, "name": row.name, "environment": row.environment, "role": row.role}
    finally:
        eng.dispose()


def _abort(msg: str) -> None:
    print(f"[loadtest] SAFETY ABORT: {msg}", file=sys.stderr)
    raise SystemExit(2)


# --- load test -------------------------------------------------------------


@dataclass
class BatchResult:
    n: int
    submitted: int = 0
    accepted: int = 0
    rejected: int = 0
    errors: int = 0
    submit_latencies_s: list[float] = field(default_factory=list)
    filled: int = 0
    fill_detect_latencies_s: list[float] = field(default_factory=list)
    wall_clock_s: float = 0.0

    def summary(self) -> dict[str, Any]:
        def pct(vals, p):
            if not vals:
                return None
            o = sorted(vals)
            k = max(0, min(len(o) - 1, int(round((p / 100) * (len(o) - 1)))))
            return round(o[k], 3)
        return {
            "n": self.n,
            "submitted": self.submitted,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "errors": self.errors,
            "filled": self.filled,
            "submit_p50_s": pct(self.submit_latencies_s, 50),
            "submit_p95_s": pct(self.submit_latencies_s, 95),
            "submit_max_s": round(max(self.submit_latencies_s), 3) if self.submit_latencies_s else None,
            "fill_detect_p50_s": pct(self.fill_detect_latencies_s, 50),
            "fill_detect_p95_s": pct(self.fill_detect_latencies_s, 95),
            "wall_clock_s": round(self.wall_clock_s, 3),
        }


async def _submit_one(trader, account, instrument, action, qty, tp, sl, latencies, counters):
    t0 = time.monotonic()
    try:
        result = await trader.place_bracket(
            account_name=account, instrument_id=instrument,
            action=action, quantity=qty, tp_ticks=tp, sl_ticks=sl,
        )
        latencies.append(time.monotonic() - t0)
        counters["submitted"] += 1
        status = getattr(result, "status", "") or ""
        if status.lower() == "rejected":
            counters["rejected"] += 1
        else:
            counters["accepted"] += 1
    except Exception as e:  # noqa: BLE001 — record, never abort the batch
        counters["errors"] += 1
        print(f"[loadtest] submit error: {e}", file=sys.stderr)


async def run_batch(trader, args, n: int) -> BatchResult:
    res = BatchResult(n=n)
    counters = {"submitted": 0, "accepted": 0, "rejected": 0, "errors": 0}
    start = time.monotonic()
    await asyncio.gather(*[
        _submit_one(trader, args.account, args.instrument, args.action,
                    args.qty, args.tp_ticks, args.sl_ticks, res.submit_latencies_s, counters)
        for _ in range(n)
    ])
    res.submitted = counters["submitted"]
    res.accepted = counters["accepted"]
    res.rejected = counters["rejected"]
    res.errors = counters["errors"]

    # Poll positions to detect fills landing (the same get_positions path the
    # executor's fast-poll uses). Measure time-to-detect from batch start.
    deadline = start + args.fill_timeout_s
    base = args.instrument.replace(".v.0", "")
    detected_qty = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(args.poll_interval_s)
        try:
            positions = await trader.get_positions(args.account)
        except Exception as e:  # noqa: BLE001
            print(f"[loadtest] get_positions error: {e}", file=sys.stderr)
            continue
        total = 0
        for p in positions:
            sym = p.instrument.replace(" ", "").split(" ")[0]
            if sym.startswith(base) or base.startswith(sym):
                total += abs(int(getattr(p, "net_pos", 0) or 0))
        if total > detected_qty:
            now = time.monotonic()
            for _ in range(total - detected_qty):
                res.fill_detect_latencies_s.append(now - start)
            detected_qty = total
        if detected_qty >= res.accepted * args.qty and res.accepted > 0:
            break
    res.filled = detected_qty
    res.wall_clock_s = time.monotonic() - start
    return res


async def flatten(trader, account: str, instrument: str) -> None:
    try:
        await trader.flatten_position(account, instrument)
        print(f"[loadtest] flattened {account} {instrument}")
    except Exception as e:  # noqa: BLE001
        print(f"[loadtest] flatten error (manual cleanup may be needed): {e}", file=sys.stderr)


async def amain(args) -> int:
    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    safe = assert_account_safe(args.account)
    print(f"[loadtest] target OK: {safe['name']} (env={safe['environment']}, role={safe['role']})")
    print(f"[loadtest] instrument={args.instrument} action={args.action} qty={args.qty} "
          f"tp={args.tp_ticks}t sl={args.sl_ticks}t counts={args.counts}")

    trader = CrossTradeTrader(CrossTradeClient(CrossTradeAuth()))
    results: list[dict[str, Any]] = []
    try:
        for n in args.counts:
            print(f"\n[loadtest] === batch N={n} ===")
            res = await run_batch(trader, args, n)
            results.append(res.summary())
            print(json.dumps(res.summary(), indent=2))
            if not args.no_flatten:
                await flatten(trader, args.account, args.instrument)
                await asyncio.sleep(args.cooldown_s)
    finally:
        if not args.no_flatten:
            await flatten(trader, args.account, args.instrument)

    print("\n═══ LOAD TEST SUMMARY (#407) ═══")
    hdr = f"  {'N':>4} {'sub':>4} {'acc':>4} {'rej':>4} {'err':>4} {'fill':>5} {'sub_p50':>8} {'sub_p95':>8} {'fill_p50':>9} {'fill_p95':>9} {'wall':>7}"
    print(hdr); print("  " + "-" * (len(hdr) - 2))
    for r in results:
        print(f"  {r['n']:>4} {r['submitted']:>4} {r['accepted']:>4} {r['rejected']:>4} "
              f"{r['errors']:>4} {r['filled']:>5} {str(r['submit_p50_s']):>8} {str(r['submit_p95_s']):>8} "
              f"{str(r['fill_detect_p50_s']):>9} {str(r['fill_detect_p95_s']):>9} {r['wall_clock_s']:>7}")
    if args.json:
        print("\n" + json.dumps({"account": safe, "batches": results}, indent=2, default=str))
    return 0


def _counts(raw: str) -> list[int]:
    return [int(x) for x in raw.split(",") if x.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="#407 live concurrency load test (sim accounts only).")
    p.add_argument("--account", default="SimRalph-test", help="broker_account_name (sim/test only).")
    p.add_argument("--instrument", default="MES.v.0", help="Ralph instrument id (default MES.v.0).")
    p.add_argument("--action", default="Buy", choices=["Buy", "Sell"])
    p.add_argument("--qty", type=int, default=1)
    p.add_argument("--tp-ticks", type=int, default=4)
    p.add_argument("--sl-ticks", type=int, default=4)
    p.add_argument("--counts", type=_counts, default=[5, 25, 50, 100])
    p.add_argument("--poll-interval-s", type=float, default=0.25)
    p.add_argument("--fill-timeout-s", type=float, default=20.0)
    p.add_argument("--cooldown-s", type=float, default=3.0)
    p.add_argument("--no-flatten", action="store_true", help="Skip flatten (debug only).")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
