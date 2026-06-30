#!/usr/bin/env python3
"""Reconcile live_positions.realized_pnl against the broker's matched fills (#814).

A closed position's realized_pnl is computed at close from ``avg_entry_price`` (the
entry-time #461 booking — which is the CrossTrade price when the async NinjaTrader
fill has not yet landed) and the #473-resolved exit. When the entry fill races the
fill exporter (classification ``matched_position_backfill``), ``avg_entry_price``
keeps the CT-frame price and realized_pnl is booked in a mixed frame. Materialized
2026-06-30: SI seat 348 on funded ``SimCT-Bulenox-3`` booked -$800 realized vs the
-$450 truth from the real broker entry fill 59.715 (broker exit 59.67, qty 2,
point_value 5000).

This post-market job recomputes realized_pnl from the broker's matched fills
(``nt_executions.matched_position_id``, populated on BOTH legs after the nightly
``link_roundtrip_fills.py`` linker runs) and corrects divergent positions. It runs at
the post-market layer — where attribution is EXACT — unlike the live close path, where
the entry leg is not yet position-linked (the reconciler writes ``matched_order_id`` on
entry fills and ``matched_position_id`` only on exit fills in real time; PR #815).

Design (mirrors ``link_roundtrip_fills.py``):
- DRY-RUN BY DEFAULT. Writes only with ``--apply``.
- ``verify_reconciliation()`` returns bool; ``main()`` exits 1 on any failure
  (money-path discipline).
- A correction sets ``realized_pnl`` AND ``avg_entry_price`` / ``current_price`` to the
  matched broker fills, so the row is internally consistent and the job is idempotent
  (a re-run sees stored == true and corrects nothing).
- It does NOT touch the live executor's in-memory P&L accumulators — those are the
  executor's own running state, and the #476/#550 drawdown breaker keys off the real
  account balance, not this row. A correction can only improve recorded fidelity.
- SANITY GATE: a position is corrected only when the stored prices + the instrument's
  point_value reproduce the stored realized_pnl (so the point_value we recompute with
  is provably the one that booked it); otherwise it is SKIPPED, never miscorrected.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

# Default mismatch threshold — matches the PostMarketCheck cross-check ($50).
DEFAULT_THRESHOLD_USD = 50.0
# The stored prices * point_value must reproduce the stored realized_pnl within this
# (in dollars) for the point_value to be trusted; else DEFER (skip_sanity).
SANITY_EPS_USD = 0.01


def _row_get(row, key, default=None):
    """SQLAlchemy Row / mapping / attr access (mirror of link_roundtrip_fills)."""
    try:
        if hasattr(row, "_mapping"):
            return row._mapping.get(key, default)
    except Exception:
        pass
    try:
        return getattr(row, key)
    except Exception:
        return default


def _evaluate(row, threshold):
    """Classify a candidate position. PURE (no DB) — unit-testable.

    Returns (status, true_pnl, diff) where status is one of:
      'divergent'        — |true - stored| > threshold and safe to correct
      'ok'               — within threshold
      'skip_no_fills'    — entry and/or exit leg not matched to this position yet
      'skip_qty_mismatch'— matched-fill quantities don't sum to the position's contract
                           count on each leg (partial / over-matched linkage) — DEFER
      'skip_sanity'      — stored prices + point_value do NOT reproduce stored_pnl
                           (cannot trust the point_value) — DEFER
      'skip_degenerate'  — missing qty / point_value / stored_pnl, or qty 0
    """
    qty = _row_get(row, "quantity")
    pv = _row_get(row, "point_value")
    stored_pnl = _row_get(row, "stored_pnl")
    stored_entry = _row_get(row, "stored_entry")
    stored_exit = _row_get(row, "stored_exit")
    real_entry = _row_get(row, "real_entry")
    real_exit = _row_get(row, "real_exit")
    entry_qty = _row_get(row, "real_entry_qty")
    exit_qty = _row_get(row, "real_exit_qty")

    if qty in (None, 0) or pv in (None, 0) or stored_pnl is None:
        return ("skip_degenerate", None, None)
    if real_entry is None or real_exit is None:
        # One or both legs not yet linked (fast round-trip before the nightly linker,
        # or never matched) — no ground truth, DEFER.
        return ("skip_no_fills", None, None)
    if stored_entry is None or stored_exit is None:
        return ("skip_sanity", None, None)

    qty = float(qty)
    pv = float(pv)
    abs_qty = abs(qty)

    # Quantity-attribution guard (PR #817 Forge HIGH): the matched fills on EACH leg
    # must sum to exactly the position's contract count. Otherwise a partial /
    # over-matched linkage yields a weighted price over the WRONG contract count that we
    # then multiply by the FULL position quantity — a wrong realized_pnl that would pass
    # the price sanity gate. DEFER (never correct) on any per-leg quantity mismatch.
    if (entry_qty is None or exit_qty is None
            or abs(float(entry_qty)) != abs_qty or abs(float(exit_qty)) != abs_qty):
        return ("skip_qty_mismatch", None, None)

    stored_pnl_r = round(float(stored_pnl), 2)

    # Sanity: the booked prices + this point_value must reproduce the booked
    # realized_pnl, proving point_value is the one that booked it (guards against a
    # mini-substitution / wrong-pv miscorrection). Else DEFER.
    expected_stored = round((float(stored_exit) - float(stored_entry)) * qty * pv, 2)
    if abs(stored_pnl_r - expected_stored) > SANITY_EPS_USD:
        return ("skip_sanity", None, None)

    # Round the matched-fill prices to the precision actually WRITTEN (run() writes
    # round(real_*, 6)); computing true_pnl from the same rounded prices makes the
    # corrected row self-consistent, so a re-run reproduces stored_pnl exactly and
    # classifies 'ok' rather than skip_sanity (PR #817 Forge LOW — exact idempotency).
    re_price = round(float(real_entry), 6)
    rx_price = round(float(real_exit), 6)
    true_pnl = round((rx_price - re_price) * qty * pv, 2)
    diff = round(true_pnl - stored_pnl_r, 2)
    if abs(diff) > threshold:
        return ("divergent", true_pnl, diff)
    return ("ok", true_pnl, diff)


def _load_candidates(db, args):
    from sqlalchemy import text

    where = ["lp.closed_at IS NOT NULL", "lp.realized_pnl IS NOT NULL", "lp.quantity <> 0"]
    params = {}
    if args.position_id is not None:
        where.append("lp.id = :pid")
        params["pid"] = args.position_id
    else:
        where.append("lp.closed_at >= :since")
        params["since"] = args.since
    limit_sql = ""
    if args.limit:
        limit_sql = "LIMIT :lim"
        params["lim"] = args.limit

    # Per-position weighted broker entry/exit from the EXACTLY-attributed matched fills
    # (matched_position_id keys this position; CASE picks the entry vs exit side from the
    # signed position quantity). nt_executions.side is the broker fill side (Long/Short).
    sql = f"""
        SELECT lp.id AS pos_id, lp.live_strategy_id, lp.quantity, lp.contract_symbol,
               lp.avg_entry_price AS stored_entry, lp.current_price AS stored_exit,
               lp.realized_pnl AS stored_pnl, lp.closed_at, i.point_value,
               (SELECT SUM(price * quantity) / NULLIF(SUM(quantity), 0)
                  FROM nt_executions
                 WHERE matched_position_id = lp.id
                   AND LOWER(side) = CASE WHEN lp.quantity > 0 THEN 'long' ELSE 'short' END
                   AND price IS NOT NULL) AS real_entry,
               (SELECT SUM(quantity)
                  FROM nt_executions
                 WHERE matched_position_id = lp.id
                   AND LOWER(side) = CASE WHEN lp.quantity > 0 THEN 'long' ELSE 'short' END
                   AND price IS NOT NULL) AS real_entry_qty,
               (SELECT SUM(price * quantity) / NULLIF(SUM(quantity), 0)
                  FROM nt_executions
                 WHERE matched_position_id = lp.id
                   AND LOWER(side) = CASE WHEN lp.quantity > 0 THEN 'short' ELSE 'long' END
                   AND price IS NOT NULL) AS real_exit,
               (SELECT SUM(quantity)
                  FROM nt_executions
                 WHERE matched_position_id = lp.id
                   AND LOWER(side) = CASE WHEN lp.quantity > 0 THEN 'short' ELSE 'long' END
                   AND price IS NOT NULL) AS real_exit_qty
          FROM live_positions lp
          JOIN instruments i ON i.symbol = lp.contract_symbol
         WHERE {' AND '.join(where)}
         ORDER BY lp.closed_at
         {limit_sql}
    """
    return db.execute(text(sql), params).fetchall()


def _audit(db, row, stored_pnl, true_pnl, diff):
    from sqlalchemy import text

    db.execute(
        text("""
            INSERT INTO nt_rejection_events
                (strategy_id, instrument, event_type, sim_pos, reason, action_taken)
            VALUES
                (:sid, :instr, 'realized_pnl_reconciled', :pos, :reason,
                 'realized_pnl_corrected')
        """),
        {
            "sid": _row_get(row, "live_strategy_id"),
            "instr": _row_get(row, "contract_symbol"),
            "pos": _row_get(row, "pos_id"),
            "reason": (
                f"stored={stored_pnl} corrected={true_pnl} diff={diff:+.2f} "
                f"real_entry={float(_row_get(row, 'real_entry')):.4f} "
                f"real_exit={float(_row_get(row, 'real_exit')):.4f} (#814)"
            ),
        },
    )


def run(db, args):
    """Plan + (optionally) apply realized_pnl corrections. Returns a counts dict."""
    from sqlalchemy import text

    rows = _load_candidates(db, args)
    counts = {
        "examined": 0, "divergent": 0, "corrected": 0, "ok": 0,
        "skip_no_fills": 0, "skip_qty_mismatch": 0, "skip_sanity": 0, "skip_degenerate": 0,
    }
    for row in rows:
        counts["examined"] += 1
        status, true_pnl, diff = _evaluate(row, args.threshold_usd)
        if status != "divergent":
            counts[status] += 1
            continue

        counts["divergent"] += 1
        pos_id = _row_get(row, "pos_id")
        stored_pnl = round(float(_row_get(row, "stored_pnl")), 2)
        real_entry = round(float(_row_get(row, "real_entry")), 6)
        real_exit = round(float(_row_get(row, "real_exit")), 6)
        print(
            f"[DIVERGENT] pos_id={pos_id} instrument={_row_get(row, 'contract_symbol')} "
            f"stored={stored_pnl} true={true_pnl} diff={diff:+.2f} "
            f"real_entry={real_entry} real_exit={real_exit}"
        )
        if args.apply:
            # Correct realized_pnl AND the constituent prices to the broker fills, so the
            # row is internally consistent and a re-run is a no-op (idempotent). Re-guard
            # on closed_at so a concurrently-reopened row is never clobbered.
            res = db.execute(
                text("""
                    UPDATE live_positions
                       SET realized_pnl = :rpnl,
                           avg_entry_price = :entry,
                           current_price = :exit
                     WHERE id = :pid AND closed_at IS NOT NULL
                """),
                {"rpnl": true_pnl, "entry": real_entry, "exit": real_exit, "pid": pos_id},
            )
            if getattr(res, "rowcount", 0) == 1:
                _audit(db, row, stored_pnl, true_pnl, diff)
                counts["corrected"] += 1
                print(f"[CORRECTED] pos_id={pos_id} realized_pnl {stored_pnl} -> {true_pnl}")
            else:
                print(
                    f"[WARN] pos_id={pos_id} UPDATE rowcount="
                    f"{getattr(res, 'rowcount', None)} — not corrected (already changed?)"
                )

    if args.apply:
        db.commit()
    return counts


def verify_reconciliation(db, args) -> bool:
    """Post-apply audit: re-load the cohort and assert NO position is still divergent
    beyond threshold (idempotency / correction proof). Fail-safe: any exception -> False.
    """
    try:
        rows = _load_candidates(db, args)
        residual = 0
        for row in rows:
            status, _t, _d = _evaluate(row, args.threshold_usd)
            if status == "divergent":
                residual += 1
        if residual:
            print(
                f"[FAIL] verify_reconciliation: {residual} position(s) still divergent "
                f"beyond ${args.threshold_usd:.2f}"
            )
            return False
        print("[OK] verify_reconciliation: no positions divergent beyond threshold")
        return True
    except Exception as exc:  # noqa: BLE001 — verify must fail closed
        print(f"[FAIL] verify_reconciliation: audit error: {exc}")
        return False


def _parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Reconcile live_positions.realized_pnl against matched broker fills (#814)."
    )
    p.add_argument("--apply", action="store_true", help="write corrections (default: dry-run)")
    p.add_argument("--since", default=None,
                   help="ISO timestamp lower bound on closed_at (default: today UTC midnight)")
    p.add_argument("--position-id", type=int, default=None,
                   help="reconcile a single position id (ignores --since)")
    p.add_argument("--threshold-usd", type=float, default=DEFAULT_THRESHOLD_USD,
                   help=f"divergence threshold in USD (default {DEFAULT_THRESHOLD_USD})")
    p.add_argument("--limit", type=int, default=None)
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.since is None and args.position_id is None:
        now = datetime.now(timezone.utc)
        args.since = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import get_db

    print("reconcile_realized_pnl: post-market realized P&L reconciliation (#814)")
    print(
        f"apply={args.apply} since={args.since} position_id={args.position_id} "
        f"threshold_usd={args.threshold_usd} limit={args.limit}"
    )

    with get_db() as db:
        counts = run(db, args)
        print("SUMMARY " + " ".join(f"{k}={v}" for k, v in counts.items()))
        if counts["skip_sanity"]:
            print(f"NOTE: {counts['skip_sanity']} position(s) skipped — stored prices "
                  f"did not reproduce stored_pnl with the instrument point_value (DEFER).")
        ok = True
        if args.apply:
            ok = verify_reconciliation(db, args)

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
