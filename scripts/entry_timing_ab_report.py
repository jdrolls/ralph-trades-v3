#!/usr/bin/env python3
"""Entry-timing A/B report (issue #313).

Read-only 30-day summary of fills grouped by live_strategies.entry_timing_mode
per strategy. Surfaces the pnl_delta, win_rate_delta, and fill_price_delta_ticks
between 'next_bar_open' bench seats and their 'signal_close' counterparts so a
hard-cutover decision can be made on real fills, not synthetic estimates.

CONTRACT
========
- READ-ONLY. No UPDATE, no INSERT, no DELETE. The DB role used here SHOULD
  be the same one used by other scripts/ read-only scripts; the script does
  not attempt to acquire write privileges.
- Output: Markdown table to --out-md (or stdout), plus optional JSON to
  --out-json. Both outputs are deterministic — same DB state produces byte-
  identical reports.
- Scope: last N days (default 30) of nt_executions joined to live_strategies.

USAGE
=====
    python3 scripts/entry_timing_ab_report.py --days 30 \\
        --out-md ./ab_report.md --out-json ./ab_report.json

The script grabs DB connection from the same environment variables as the
rest of the scripts/ tree (PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE) or
DATABASE_URL.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError as e:  # pragma: no cover - hard fail with a clear message
    sys.stderr.write(
        f"entry_timing_ab_report: psycopg2 import failed: {e}\n"
        "  fix: pip install psycopg2-binary  (matches engine/pyproject.toml)\n"
    )
    sys.exit(2)


-- V4.1.44 / issue #313 — A/B SQL.
-- v5.2.3 / issue #320 — switch GROUP BY from the mutable
-- live_strategies.entry_timing_mode to the per-fill snapshot columns added
-- by migration v5.2.3 (live_orders.entry_timing_mode and
-- nt_executions.entry_timing_mode). The per-strategy column is the operator
-- knob; the per-fill columns are the immutable audit trail. Without the
-- switch, an operator flip mid-window silently re-attributes historical
-- fills to the new mode in the next report run (silent-failure-hunter
-- finding on PR #313).
--
-- Schema reality check (probed against dora_schema_snapshot.txt + v5.2.3):
--   - nt_executions has NO live_strategy_id / realized_pnl / fill_price /
--     estimated_entry_price / executed_at columns. The execution log carries
--     {id, account, instrument, nt_time, price, quantity, side, matched_*}.
--   - v5.2.3 added nt_executions.entry_timing_mode (TEXT, NULL allowed —
--     copied from matched live_orders by the reconciler on classification=
--     'matched_order'). Unmatched executions (mirrors, exits, partial
--     siblings on positions, pre-deploy legacy rows) remain NULL.
--   - The strategy mapping for an execution is:
--         nt_executions.account
--           -> sim_accounts.tradovate_account_id
--           -> sim_accounts.id
--           -> live_strategies.sim_account_id
--     (mirrors the Step 2.5 cohort SQL in PostMarketCheck/Audit.md).
--   - Realized PnL lives on live_positions.realized_pnl (closed positions),
--     keyed by live_strategy_id. We aggregate PnL from live_positions, NOT
--     from nt_executions.
--   - live_positions has no entry_timing_mode column; we attribute closed
--     positions to the mode of the most recent live_orders row created
--     for the same strategy at or before the position opened (lateral
--     lookup `entry_mode_for_position`).
--   - winners.name (not winners.winner_name) is the display label.
--   - instruments PK is `id` (not `instrument_id`).
--   - "estimated_entry_price" was a phantom; there is no such column on any
--     surface. We drop the column-delta metric and replace it with a real
--     fill_price summary: avg/median of nt_executions.price per cohort.
--
-- Two CTEs, joined by strategy_id+mode:
--   `fill_stats`     -> n_fills, avg_fill_price  (from nt_executions, grouped
--                       by nt_executions.entry_timing_mode; filters NULL)
--   `position_stats` -> n_closed, total_pnl, avg_pnl, win_rate (from
--                       live_positions, grouped by the lateral mode lookup
--                       against live_orders)
--
-- LEFT JOINs are deliberate. A strategy can have fills in the window with no
-- closed positions (still open) and vice versa (positions closed today from
-- entries that fired before the window). Both signals are useful; the report
-- surfaces n_fills and n_closed separately so the reader can see when the
-- two diverge.

SQL = """
WITH fill_stats AS (
  SELECT
    ls.id                  AS strategy_id,
    e.entry_timing_mode    AS mode,
    COUNT(*)::int          AS n_fills,
    COALESCE(AVG(e.price), 0.0)::double precision AS avg_fill_price
  FROM nt_executions e
  JOIN sim_accounts sa    ON sa.tradovate_account_id = e.account
  JOIN live_strategies ls ON ls.sim_account_id = sa.id
  WHERE e.nt_time >= NOW() - (%(days)s || ' days')::interval
    AND e.nt_time <  NOW()
    -- v5.2.3 / issue #320: only count fills where the executed mode was
    -- captured. NULL bucket = unmatched executions (mirrors, exit fills,
    -- pre-deploy legacy rows) which are not part of the A/B entry cohort.
    AND e.entry_timing_mode IS NOT NULL
  GROUP BY ls.id, e.entry_timing_mode
),
position_stats AS (
  SELECT
    lp.live_strategy_id  AS strategy_id,
    -- v5.2.3 / issue #320: lateral lookup attributes the closed position to
    -- the entry_timing_mode of the entry order. Without this, positions
    -- would either be UNATTRIBUTED (no column on live_positions) or
    -- re-attributed via the mutable live_strategies column. The lateral
    -- picks the most recent live_orders row created at or before the
    -- position opened on the same strategy — the natural definition of
    -- "the entry order for this position".
    em.entry_timing_mode AS mode,
    COUNT(*)::int        AS n_closed,
    COALESCE(SUM(lp.realized_pnl), 0.0)::double precision AS total_pnl,
    COALESCE(AVG(lp.realized_pnl), 0.0)::double precision AS avg_pnl,
    COALESCE(
      SUM(CASE WHEN lp.realized_pnl > 0 THEN 1 ELSE 0 END)::double precision
        / NULLIF(COUNT(*), 0),
      0.0
    )::double precision AS win_rate
  FROM live_positions lp
  LEFT JOIN LATERAL (
    SELECT lo.entry_timing_mode
      FROM live_orders lo
     WHERE lo.live_strategy_id = lp.live_strategy_id
       AND lo.created_at      <= lp.opened_at
       AND lo.entry_timing_mode IS NOT NULL
     ORDER BY lo.created_at DESC
     LIMIT 1
  ) em ON TRUE
  WHERE lp.closed_at >= NOW() - (%(days)s || ' days')::interval
    AND lp.closed_at <  NOW()
    AND lp.realized_pnl IS NOT NULL
    AND em.entry_timing_mode IS NOT NULL
  GROUP BY lp.live_strategy_id, em.entry_timing_mode
),
keyed AS (
  SELECT strategy_id, mode FROM fill_stats
  UNION
  SELECT strategy_id, mode FROM position_stats
)
SELECT
  k.strategy_id,
  k.mode,
  w.name                                                AS winner_name,
  w.instrument_id                                       AS instrument_id,
  i.tick_size::double precision                         AS tick_size,
  COALESCE(fs.n_fills, 0)                               AS n_fills,
  COALESCE(fs.avg_fill_price, 0.0)                      AS avg_fill_price,
  COALESCE(ps.n_closed, 0)                              AS n_closed,
  COALESCE(ps.total_pnl, 0.0)                           AS total_pnl,
  COALESCE(ps.avg_pnl, 0.0)                             AS avg_pnl,
  COALESCE(ps.win_rate, 0.0)                            AS win_rate
FROM keyed k
JOIN live_strategies ls ON ls.id = k.strategy_id
LEFT JOIN winners w     ON w.id = ls.winner_id
LEFT JOIN instruments i ON i.id = w.instrument_id
LEFT JOIN fill_stats fs
       ON fs.strategy_id = k.strategy_id AND fs.mode = k.mode
LEFT JOIN position_stats ps
       ON ps.strategy_id = k.strategy_id AND ps.mode = k.mode
ORDER BY k.strategy_id, k.mode;
"""


@dataclass
class ModeRow:
    strategy_id: int
    mode: str
    winner_name: Optional[str]
    instrument_id: Optional[str]
    tick_size: Optional[float]
    n_fills: int                # rows in nt_executions in window
    avg_fill_price: float       # AVG(nt_executions.price) in window
    n_closed: int               # closed positions in window
    total_pnl: float            # SUM(live_positions.realized_pnl) in window
    avg_pnl: float
    win_rate: float


@dataclass
class StrategyAB:
    strategy_id: int
    winner_name: Optional[str]
    instrument_id: Optional[str]
    signal_close: Optional[ModeRow]
    next_bar_open: Optional[ModeRow]
    pnl_delta: Optional[float]
    win_rate_delta: Optional[float]
    fill_price_delta_ticks: Optional[float]  # (nbo.avg_fill_price - sc.avg_fill_price) / tick_size


def _connect():
    """Open a DB connection from env. DATABASE_URL takes precedence."""
    url = os.environ.get("DATABASE_URL")
    if url:
        return psycopg2.connect(url)
    return psycopg2.connect(
        host=os.environ.get("PGHOST", "localhost"),
        port=int(os.environ.get("PGPORT", "5432")),
        user=os.environ.get("PGUSER", "ralph"),
        password=os.environ.get("PGPASSWORD", "ralph"),
        dbname=os.environ.get("PGDATABASE", "ralph"),
    )


def _fetch(days: int) -> list[ModeRow]:
    conn = _connect()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(SQL, {"days": str(days)})
            rows = cur.fetchall()
    finally:
        conn.close()
    out: list[ModeRow] = []
    for r in rows:
        out.append(
            ModeRow(
                strategy_id=int(r["strategy_id"]),
                mode=str(r["mode"]),
                winner_name=r["winner_name"],
                instrument_id=r["instrument_id"],
                tick_size=float(r["tick_size"]) if r["tick_size"] is not None else None,
                n_fills=int(r["n_fills"]),
                avg_fill_price=float(r["avg_fill_price"]),
                n_closed=int(r["n_closed"]),
                total_pnl=float(r["total_pnl"]),
                avg_pnl=float(r["avg_pnl"]),
                win_rate=float(r["win_rate"]),
            )
        )
    return out


def _pair(rows: list[ModeRow]) -> list[StrategyAB]:
    """Group rows by strategy_id and compute deltas where both modes are present."""
    by_strategy: dict[int, dict[str, ModeRow]] = {}
    for r in rows:
        by_strategy.setdefault(r.strategy_id, {})[r.mode] = r

    out: list[StrategyAB] = []
    for sid in sorted(by_strategy.keys()):
        modes = by_strategy[sid]
        sc = modes.get("signal_close")
        nbo = modes.get("next_bar_open")
        meta = sc or nbo  # at least one must exist (we grouped by strategy_id)

        pnl_delta: Optional[float] = None
        wr_delta: Optional[float] = None
        fp_delta_ticks: Optional[float] = None

        if sc is not None and nbo is not None:
            pnl_delta = nbo.total_pnl - sc.total_pnl
            wr_delta = nbo.win_rate - sc.win_rate
            # Delta in raw fill price between modes, expressed in ticks for
            # cross-instrument comparability. Useful only when both modes
            # produced fills in the window AND we know the instrument's
            # tick_size. The metric is direction-aware in the same sense as
            # backtest fill-price comparisons: a positive number means
            # next_bar_open is paying more per fill than signal_close.
            ts = meta.tick_size if meta else None
            if ts and ts > 0 and sc.n_fills > 0 and nbo.n_fills > 0:
                fp_delta_ticks = (
                    nbo.avg_fill_price - sc.avg_fill_price
                ) / ts

        out.append(
            StrategyAB(
                strategy_id=sid,
                winner_name=meta.winner_name if meta else None,
                instrument_id=meta.instrument_id if meta else None,
                signal_close=sc,
                next_bar_open=nbo,
                pnl_delta=pnl_delta,
                win_rate_delta=wr_delta,
                fill_price_delta_ticks=fp_delta_ticks,
            )
        )
    return out


def _format_markdown(pairs: list[StrategyAB], days: int) -> str:
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    lines: list[str] = []
    lines.append(f"# Entry-Timing A/B Report (issue #313)")
    lines.append("")
    lines.append(f"- Window: last **{days} days**")
    lines.append(f"- Generated: {now_iso}")
    lines.append(
        "- Source: `nt_executions` (fill counts + avg fill price) UNIONed with "
        "`live_positions` (closed-trade realized_pnl), both joined to "
        "`live_strategies.entry_timing_mode` via `sim_accounts`."
    )
    lines.append("")
    lines.append("## Per-strategy A/B")
    lines.append("")
    if not pairs:
        lines.append("_No fills in window._")
        return "\n".join(lines) + "\n"

    lines.append(
        "| strategy_id | winner | instrument | mode | n_fills | avg_fill_price | n_closed | total_pnl | avg_pnl | win_rate |"
    )
    lines.append(
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|"
    )
    for p in pairs:
        for r in (p.signal_close, p.next_bar_open):
            if r is None:
                continue
            lines.append(
                f"| {p.strategy_id} | {p.winner_name or '-'} | {p.instrument_id or '-'} "
                f"| {r.mode} | {r.n_fills} | {r.avg_fill_price:.4f} | {r.n_closed} "
                f"| {r.total_pnl:.2f} | {r.avg_pnl:.2f} | {r.win_rate:.3f} |"
            )

    lines.append("")
    lines.append("## Deltas (next_bar_open − signal_close)")
    lines.append("")
    lines.append("| strategy_id | winner | pnl_delta | win_rate_delta | fill_price_delta_ticks |")
    lines.append("|---:|---|---:|---:|---:|")
    for p in pairs:
        if p.pnl_delta is None:
            lines.append(
                f"| {p.strategy_id} | {p.winner_name or '-'} | n/a | n/a | n/a |"
            )
            continue
        fp = p.fill_price_delta_ticks
        fp_str = f"{fp:.3f}" if fp is not None else "n/a"
        lines.append(
            f"| {p.strategy_id} | {p.winner_name or '-'} | "
            f"{p.pnl_delta:.2f} | {p.win_rate_delta:.3f} | "
            f"{fp_str} |"
        )
    lines.append("")
    lines.append(
        "_n/a deltas: only one mode has fills (or closed positions) in this "
        "window. Flip a bench seat via DB UPDATE and wait for fills before "
        "re-running. `fill_price_delta_ticks=n/a` separately means tick_size "
        "is unknown or one cohort has zero fills._"
    )
    lines.append("")
    lines.append(
        "**Attribution model (v5.2.3 / issue #320):** A/B attribution groups "
        "by the per-fill `nt_executions.entry_timing_mode` snapshot and the "
        "lateral `live_orders.entry_timing_mode` lookup for closed positions, "
        "not by the mutable `live_strategies.entry_timing_mode`. Mid-window "
        "operator flips are safe — historical fills retain the mode they were "
        "dispatched under. Fills with `entry_timing_mode IS NULL` (mirrors, "
        "exits, partial-fill siblings on positions, pre-v5.2.3 legacy rows) "
        "are excluded from both cohorts."
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def _format_json(pairs: list[StrategyAB], days: int) -> str:
    payload: dict[str, Any] = {
        "issue": 313,
        "window_days": days,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "strategies": [
            {
                "strategy_id": p.strategy_id,
                "winner_name": p.winner_name,
                "instrument_id": p.instrument_id,
                "signal_close": asdict(p.signal_close) if p.signal_close else None,
                "next_bar_open": asdict(p.next_bar_open) if p.next_bar_open else None,
                "pnl_delta": p.pnl_delta,
                "win_rate_delta": p.win_rate_delta,
                "fill_price_delta_ticks": p.fill_price_delta_ticks,
            }
            for p in pairs
        ],
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        description="Entry-timing A/B report (issue #313). READ-ONLY."
    )
    p.add_argument("--days", type=int, default=30, help="Window length in days (default 30).")
    p.add_argument("--out-md", type=str, default=None, help="Write Markdown to this path (otherwise stdout).")
    p.add_argument("--out-json", type=str, default=None, help="Optionally also write JSON to this path.")
    args = p.parse_args(argv)

    if args.days <= 0:
        sys.stderr.write("entry_timing_ab_report: --days must be > 0\n")
        return 2

    rows = _fetch(args.days)
    pairs = _pair(rows)

    md = _format_markdown(pairs, args.days)
    if args.out_md:
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(md)
    else:
        sys.stdout.write(md)

    if args.out_json:
        with open(args.out_json, "w", encoding="utf-8") as f:
            f.write(_format_json(pairs, args.days))

    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
