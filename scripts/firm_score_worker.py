#!/usr/bin/env python3
"""
Firm Score Worker — PRD 06

Nightly sweep (and one-time backfill) that keeps winner_firm_scores fresh
for every non-archived winner × every configured firm × every account size.

Priority order:
  1. Unscored rows (winner has no row for a firm/size pair yet)
  2. Version mismatch (score_version < CURRENT_SCORE_VERSION)
  3. Stale data (data_end_timestamp < latest bar - 1 day)

Batched: loads data + backtests ONCE per winner, then runs firm-specific
eval/PA sims per (firm, size). Shared backtest cuts per-op cost ~6x vs.
score_winner_for_firm() called serially.

CPU-polite: wrap via scripts/run-firm-score.sh with nice + ionice.

Usage:
    python scripts/firm_score_worker.py \
        --max-hours 4 \
        --account-sizes 50000,100000 \
        [--firm tradeify]
        [--run-mode nightly|backfill|manual]
        [--dry-run]
    python scripts/firm_score_worker.py --run-mode backfill --only-priority 1 --shard 0/8
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text

from src.database.connection import get_db
from src.core.firm_configs import (
    ALL_FIRM_CONFIGS,
    CURRENT_SCORE_VERSION,
    get_firm_config,
    score_winner_all_firms_batched,
)
# Issue #862 (audit epic #826, C1): this nightly sweep is the SECOND producer of
# winner_firm_scores. Without the honest floor it would re-INSERT (priority 0) every
# net-losing winner that scripts/score_winners_for_firms.py demotes — resurrecting
# losers as funded candidates within one cycle. It shares the exact same
# fails_honest_floor predicate so the two producers can never disagree.
from src.core.honest_floor import (
    fails_honest_floor,
    DEFAULT_MIN_FRESH_PF,
    DEFAULT_MIN_FRESH_SCORE,
)


DEFAULT_ACCOUNT_SIZES = [50000, 100000]
STALE_DATA_THRESHOLD_DAYS = 1  # Re-score if data_end older than latest - N days
DEFAULT_MAX_HOURS = 4.0
UNSCORED_SCORE_VERSION = 0


def latest_data_date() -> datetime | None:
    """Proxy for 'how fresh is the backtester's input data.'

    engine/data/daily_bars/ gets a new YYYYMMDD_SYMBOL.parquet after every
    session close, so max filename date is a cheap freshness signal that
    does not require loading any data.
    """
    daily_dir = Path(__file__).resolve().parent.parent / "engine" / "data" / "daily_bars"
    if not daily_dir.exists():
        return None
    max_d = None
    for p in daily_dir.glob("*.parquet"):
        try:
            d = datetime.strptime(p.name.split("_", 1)[0], "%Y%m%d")
        except (ValueError, IndexError):
            continue
        if max_d is None or d > max_d:
            max_d = d
    return max_d


def valid_firm_size_pairs(firms: list[str], account_sizes: list[int]) -> list[tuple[str, int]]:
    """Keep only (firm, size) pairs that actually exist in ALL_FIRM_CONFIGS."""
    pairs = []
    for f in firms:
        accounts = ALL_FIRM_CONFIGS.get(f, {})
        for s in account_sizes:
            if s in accounts:
                pairs.append((f, s))
    return pairs


def queue_scope_key(
    firms: list[str], account_sizes: list[int],
    only_priority: set[int] | None, shard: tuple[int, int] | None,
) -> str:
    """Canonical identity of the queue universe this run swept.

    `unscored_remaining` counts slots within whatever universe the run's flags
    selected, so two runs' backlogs are only comparable when that universe matches.
    `--firm`, `--account-sizes`, `--only-priority` and `--shard` each change it.
    Stamped into `firm_score_runs.notes` (an existing, otherwise-unused column — no
    migration, and no consumer reads it) so the convergence check can compare
    like-for-like instead of against an arbitrary predecessor row (#1232).
    """
    return (
        f"scope=firms:{','.join(sorted(firms))}"
        f";sizes:{','.join(str(s) for s in sorted(account_sizes))}"
        f";priority:{','.join(str(p) for p in sorted(only_priority)) if only_priority else 'all'}"
        f";shard:{f'{shard[0]}/{shard[1]}' if shard else 'none'}"
    )


def parse_only_priorities(value: str | None) -> set[int] | None:
    """Parse and validate the queue priority filter supplied by the CLI."""
    if value is None:
        return None
    try:
        priorities = {int(part.strip()) for part in value.split(",")}
    except ValueError as e:
        raise ValueError("must be a comma-separated list drawn from 0,1,2") from e
    if not priorities or priorities - {0, 1, 2}:
        raise ValueError("must be a non-empty comma-separated list drawn from 0,1,2")
    return priorities


def build_priority_queue(
    db, firms: list[str], account_sizes: list[int],
    latest_bar_date: datetime | None,
    shard: tuple[int, int] | None = None,
    only_priority: set[int] | None = None,
) -> list[tuple[str, str, int, int]]:
    """Return list of (winner_id, firm, account_size, priority) needing work.

    priority: 0=unscored, 1=version mismatch, 2=stale data
    """
    stale_cutoff = None
    if latest_bar_date is not None:
        stale_cutoff = latest_bar_date - timedelta(days=STALE_DATA_THRESHOLD_DAYS)

    # Build the cross-join of (winner × firm × size) we ought to have,
    # then LEFT JOIN to find what's missing / stale / version-mismatched.
    # NOTE: SQLAlchemy text() gets confused mixing :name binds with ::cast
    #       syntax, so we format stale_cutoff literally (as a safe SQL
    #       literal or NULL) instead of binding it.
    stale_sql = (
        f"'{stale_cutoff.strftime('%Y-%m-%d %H:%M:%S')}'::timestamp"
        if stale_cutoff is not None else "NULL::timestamp"
    )

    # Build valid (firm, size) pairs as a VALUES list so we don't cross-join
    # impossible combos (e.g., MFFU has 50K only; Tradeify has 50K+100K).
    pairs = valid_firm_size_pairs(firms, account_sizes)
    if not pairs:
        return []
    pair_values_sql = ",\n                ".join(
        f"('{f}', {s})" for f, s in pairs
    )

    # Shard filter: deterministic partition by hash(winner_id) % M == N.
    # Lets N parallel workers split the queue with zero coordination.
    shard_filter = ""
    if shard is not None:
        n, m = shard
        shard_filter = f"AND (abs(hashtext(w.id::text)) % {m}) = {n}"

    priority_predicates = {
        0: "wfs.id IS NULL",
        1: "wfs.score_version < :current_version",
        2: (f"({stale_sql} IS NOT NULL "
            "AND wfs.data_end_timestamp IS NOT NULL "
            f"AND wfs.data_end_timestamp < {stale_sql})"),
    }
    selected_priorities = (0, 1, 2) if only_priority is None else tuple(sorted(only_priority))
    selection_sql = "\n          OR ".join(
        priority_predicates[priority] for priority in selected_priorities
    )

    sql = f"""
        WITH winner_list AS (
            SELECT w.id::text AS winner_id, w.apex_potential_score,
                   w.fresh_score, w.fresh_profit_factor, w.edge_status
            FROM winners w
            WHERE w.status != 'archived'
              AND w.winner_mode IS NOT NULL
              {shard_filter}
        ),
        firm_sizes AS (
            SELECT firm, account_size FROM (VALUES
                {pair_values_sql}
            ) AS fs(firm, account_size)
        ),
        needed AS (
            SELECT wl.winner_id, fs.firm, fs.account_size, wl.apex_potential_score,
                   wl.fresh_score, wl.fresh_profit_factor, wl.edge_status
            FROM winner_list wl
            CROSS JOIN firm_sizes fs
        )
        SELECT n.winner_id, n.firm, n.account_size,
               CASE
                 WHEN wfs.id IS NULL THEN 0
                 WHEN wfs.score_version < :current_version THEN 1
                 WHEN {stale_sql} IS NOT NULL
                      AND wfs.data_end_timestamp IS NOT NULL
                      AND wfs.data_end_timestamp < {stale_sql} THEN 2
                 ELSE -1
               END AS priority,
               n.apex_potential_score, n.fresh_score, n.fresh_profit_factor
        FROM needed n
        LEFT JOIN winner_firm_scores wfs
          ON wfs.winner_id::text = n.winner_id
         AND wfs.firm = n.firm
         AND wfs.account_size = n.account_size
        WHERE
          {selection_sql}
        ORDER BY
          CASE WHEN n.edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC,
          priority ASC,
          n.apex_potential_score DESC NULLS LAST,
          n.winner_id ASC,
          n.firm ASC,
          n.account_size ASC
    """

    rows = db.execute(text(sql), {
        "current_version": CURRENT_SCORE_VERSION,
    }).fetchall()

    # The CASE priority labels have precedence (unscored, then version, then stale),
    # so SQL predicate selection alone can still return a row labeled with a different
    # priority. Drop it here to make --only-priority exact without changing the CASE.
    priority_filtered = [
        r for r in rows if only_priority is None or int(r[3]) in only_priority
    ]

    # Issue #862 honest floor: exclude net-losing winners (causal fresh_profit_factor
    # < 1.0) from the funded scoring queue, using the SAME predicate as
    # score_winners_for_firms.py so this nightly writer can't resurrect a demoted
    # loser. Fail-open on missing fresh (default) — a never-re-scored winner is still
    # scored — matching the batch job's default; the coverage-gap is logged.
    # r[4]=apex_potential_score, r[5]=fresh_score, r[6]=fresh_profit_factor.
    kept = [
        r for r in priority_filtered
        if not fails_honest_floor(
            r[5], r[6], DEFAULT_MIN_FRESH_SCORE, DEFAULT_MIN_FRESH_PF, require_fresh=False
        )
    ]
    excluded = len(priority_filtered) - len(kept)
    if excluded:
        print(f"[honest-floor] excluded {excluded}/{len(priority_filtered)} scoring target(s) "
              f"(fresh_profit_factor < {DEFAULT_MIN_FRESH_PF}) — net-losers are not "
              f"re-scored as funded candidates (#862)")

    return [(r[0], r[1], r[2], int(r[3])) for r in kept]


def upsert_score(
    db, winner_id: str, firm: str, account_size: int,
    result: dict, data_end_ts, duration_ms: int,
):
    """Upsert one (winner, firm, size) row with full metadata."""
    if result.get("error"):
        db.execute(text("""
            INSERT INTO winner_firm_scores
                (winner_id, firm, account_size, contract_compatible,
                 error_message, score_version, scoring_duration_ms, scored_at)
            VALUES
                (:wid, :firm, :acct, false, :err, :ver, :dur, NOW())
            ON CONFLICT (winner_id, firm, account_size)
            DO UPDATE SET
                eval_pass_rate = NULL,
                eval_avg_days = NULL,
                eval_score = NULL,
                pa_survival_rate = NULL,
                pa_avg_cycles = NULL,
                pa_avg_extracted = NULL,
                pa_score = NULL,
                pa_consistency_violation_rate = NULL,
                contract_compatible = false,
                data_end_timestamp = NULL,
                score_version = EXCLUDED.score_version,
                error_message = EXCLUDED.error_message,
                scoring_duration_ms = EXCLUDED.scoring_duration_ms,
                session_calendar_id = NULL,
                session_calendar_version = NULL,
                simulation_contract_version = NULL,
                entry_window_version = NULL,
                early_closes_version = NULL,
                evaluation_expiry_version = NULL,
                evaluation_expiry_days = NULL,
                payout_qualifying_rule_version = NULL,
                payout_qualifying_days = NULL,
                payout_min_day_profit = NULL,
                scored_at = NOW()
        """), {
            "wid": winner_id, "firm": firm, "acct": account_size,
            "err": str(result["error"])[:500],
            "ver": UNSCORED_SCORE_VERSION, "dur": duration_ms,
        })
        return

    simulation_contract = result.get("simulation_contract") or {}
    entry_window = simulation_contract.get("entry_window") or {}
    evaluation_expiry = simulation_contract.get("evaluation_expiry") or {}
    payout_rule = simulation_contract.get("payout_qualifying_rule") or {}

    db.execute(text("""
        INSERT INTO winner_firm_scores
            (winner_id, firm, account_size, eval_pass_rate, eval_avg_days,
             eval_score, pa_survival_rate, pa_avg_cycles, pa_avg_extracted,
             pa_score, pa_consistency_violation_rate, contract_compatible, data_end_timestamp,
             score_version, error_message, scoring_duration_ms,
             session_calendar_id, session_calendar_version,
             simulation_contract_version, entry_window_version, early_closes_version,
             evaluation_expiry_version, evaluation_expiry_days,
             payout_qualifying_rule_version, payout_qualifying_days, payout_min_day_profit,
             news_safe, news_pct_pnl, news_n_trades_in_lockout, scored_at)
        VALUES
            (:wid, :firm, :acct, :epr, :ead, :es, :psr, :pac, :pae, :ps, :pvr,
             :cc, :det, :ver, NULL, :dur,
             :session_calendar_id, :session_calendar_version,
             :simulation_contract_version, :entry_window_version, :early_closes_version,
             :evaluation_expiry_version, :evaluation_expiry_days,
             :payout_qualifying_rule_version, :payout_qualifying_days, :payout_min_day_profit,
             :news_safe, :news_pct_pnl, :news_n, NOW())
        ON CONFLICT (winner_id, firm, account_size)
        DO UPDATE SET
            eval_pass_rate = EXCLUDED.eval_pass_rate,
            eval_avg_days = EXCLUDED.eval_avg_days,
            eval_score = EXCLUDED.eval_score,
            pa_survival_rate = EXCLUDED.pa_survival_rate,
            pa_avg_cycles = EXCLUDED.pa_avg_cycles,
            pa_avg_extracted = EXCLUDED.pa_avg_extracted,
            pa_score = EXCLUDED.pa_score,
            pa_consistency_violation_rate = EXCLUDED.pa_consistency_violation_rate,
            contract_compatible = EXCLUDED.contract_compatible,
            data_end_timestamp = EXCLUDED.data_end_timestamp,
            score_version = EXCLUDED.score_version,
            error_message = NULL,
            scoring_duration_ms = EXCLUDED.scoring_duration_ms,
            session_calendar_id = EXCLUDED.session_calendar_id,
            session_calendar_version = EXCLUDED.session_calendar_version,
            simulation_contract_version = EXCLUDED.simulation_contract_version,
            entry_window_version = EXCLUDED.entry_window_version,
            early_closes_version = EXCLUDED.early_closes_version,
            evaluation_expiry_version = EXCLUDED.evaluation_expiry_version,
            evaluation_expiry_days = EXCLUDED.evaluation_expiry_days,
            payout_qualifying_rule_version = EXCLUDED.payout_qualifying_rule_version,
            payout_qualifying_days = EXCLUDED.payout_qualifying_days,
            payout_min_day_profit = EXCLUDED.payout_min_day_profit,
            news_safe = EXCLUDED.news_safe,
            news_pct_pnl = EXCLUDED.news_pct_pnl,
            news_n_trades_in_lockout = EXCLUDED.news_n_trades_in_lockout,
            scored_at = NOW()
    """), {
        "wid": winner_id, "firm": firm, "acct": account_size,
        "epr": result["eval_pass_rate"], "ead": result["eval_avg_days"],
        "es": result["eval_score"], "psr": result["pa_survival_rate"],
        "pac": result["pa_avg_cycles"], "pae": result["pa_avg_extracted"],
        "ps": result["pa_score"], "pvr": result.get("pa_violation_rate", 0.0),
        "cc": bool(result["contract_compatible"]),
        "det": data_end_ts, "ver": CURRENT_SCORE_VERSION, "dur": duration_ms,
        "session_calendar_id": (
            result.get("session_calendar_contract") or {}
        ).get("calendar_id"),
        "session_calendar_version": (
            result.get("session_calendar_contract") or {}
        ).get("version"),
        "simulation_contract_version": simulation_contract.get("simulation_contract_version"),
        "entry_window_version": entry_window.get("version"),
        "early_closes_version": entry_window.get("early_closes_version"),
        "evaluation_expiry_version": evaluation_expiry.get("version"),
        "evaluation_expiry_days": evaluation_expiry.get("days"),
        "payout_qualifying_rule_version": payout_rule.get("version"),
        "payout_qualifying_days": payout_rule.get("days"),
        "payout_min_day_profit": payout_rule.get("minimum_profit"),
        # News-exposure columns: only populated for firm='bulenox' by the
        # scorer (V4.1.33 / issue #186). For all other firms the result dict
        # carries None — we pass through unchanged so the row stores NULL.
        "news_safe": result.get("news_safe"),
        "news_pct_pnl": result.get("news_pct_pnl"),
        "news_n": result.get("news_n_trades_in_lockout"),
    })


def persist_winner_outcome(outcome: dict) -> None:
    """Persist and commit one computed winner outcome.

    This intentionally opens a short-lived DB session *after* the expensive
    backtest/simulation has completed.  One winner per session means an upsert
    or commit failure cannot hold or roll back progress from any other winner.
    """
    winner_id = outcome["winner_id"]
    pairs = outcome["pairs"]
    with get_db() as db:
        try:
            # The SAVEPOINT keeps a multi-slot winner atomic: an error in one
            # firm/size row rolls back every row for this winner, and no other
            # winner shares this short-lived transaction.
            with db.begin_nested():
                if outcome["error"] is not None:
                    for firm, size in pairs:
                        upsert_score(
                            db, winner_id, firm, size,
                            {"error": outcome["error"]}, None, 0,
                        )
                else:
                    batch = outcome["batch"] or {}
                    for firm, size in pairs:
                        result = batch.get((firm, size), {"error": "missing from batch"})
                        upsert_score(
                            db, winner_id, firm, size,
                            result, outcome["data_end_ts"], outcome["per_pair_ms"],
                        )
            db.commit()
        except Exception:
            # A failed SAVEPOINT has already rolled back this winner's writes.
            # Roll back a failed outer commit too, then let main record a
            # durable-telemetry failure and continue with the next winner.
            try:
                db.rollback()
            except Exception:
                pass
            raise


def maybe_alert_divergence(
    previous_remaining, run_mode: str, remaining: int, time_budget_hit: bool,
    shard: tuple[int, int] | None,
) -> bool:
    """Alert when an unsharded run's durable backlog exceeds its predecessor.

    Issue #1232: the nightly sweep hit its time cap every night while
    unscored_remaining GREW (223,583 → 296,490 over ten runs) with no alarm. This
    is that alarm.

    ``previous_remaining`` is read by main()'s existing telemetry session rather
    than here, so this function opens no DB session of its own — the #541 hygiene
    guards assert this module's DB access stays in short-lived ``with get_db()``
    blocks, and a second session at the tail would break that shape for a value
    the telemetry session can hand over for free.

    Sharded runs are skipped: each shard writes its own firm_score_runs row under
    the same run_mode, so shard N would compare its shard-sized backlog against a
    sibling shard's — spurious in both directions, during exactly the
    ``--only-priority 1 --shard N/M`` backfill this alarm exists to motivate.
    Cross-scope comparison is prevented upstream by the ``notes = :scope`` filter
    on the predecessor query (see ``queue_scope_key``).

    KNOWN LIMITATION (pre-existing, deliberately not changed here): ``remaining``
    is ``total_needed - (committed_scored + committed_errors)``, so a slot that
    committed an ERROR row counts as progress even though a stale
    ``data_end_timestamp`` can make it eligible again next run. The delta is
    computed from the same metric on both sides, so that bias cancels for
    growth detection — but it does mean a permanently-stuck backlog can read flat
    and stay silent. Detecting flat-but-capped stagnation is a follow-up; this
    alarm covers the observed failure mode (monotonic growth, #1232).
    """
    try:
        if shard is not None:
            print("Convergence check skipped because this run is sharded.")
            return False
        if previous_remaining is None or remaining <= previous_remaining:
            return False

        delta = remaining - previous_remaining
        message = (
            f"Firm-score backlog diverged: previous remaining={previous_remaining}, "
            f"current remaining={remaining}, delta=+{delta}, run_mode={run_mode}, "
            f"time_cap_hit={time_budget_hit}. Drain version-mismatch work with "
            f"--only-priority 1 (issue #1232)."
        )
        print(f"🚨 FIRM SCORE SWEEP DIVERGED: {message}")
        notify_script = Path(__file__).resolve().parent / "notify.sh"
        try:
            result = subprocess.run(
                [
                    str(notify_script),
                    "--type", "firm_score_divergence",
                    "--subject", "firm-score-sweep",
                    "--severity", "WARNING",
                    "--source", "firm_score_worker",
                    "--message", message,
                ],
                timeout=30,
                check=False,
            )
            if result.returncode != 0:
                print(f"🚨 CRITICAL: convergence alert FAILED to send: exit "
                      f"{result.returncode}")
        except Exception as e:
            print(f"🚨 CRITICAL: convergence alert FAILED to send: {e}")
        return True
    except Exception as e:
        print(f"🚨 CRITICAL: convergence check FAILED: {e}")
        return False


def main():
    p = argparse.ArgumentParser(description="Nightly firm-score sweep")
    p.add_argument("--max-hours", type=float, default=DEFAULT_MAX_HOURS,
                   help=f"Wall-clock cap in hours (default {DEFAULT_MAX_HOURS})")
    p.add_argument("--account-sizes", type=str,
                   default=",".join(str(s) for s in DEFAULT_ACCOUNT_SIZES),
                   help="Comma-separated account sizes")
    p.add_argument("--firm", type=str, default=None,
                   help="Single firm only (default: all configured)")
    p.add_argument("--run-mode", type=str, default="nightly",
                   choices=["nightly", "backfill", "manual"])
    p.add_argument("--dry-run", action="store_true",
                   help="Score but don't persist")
    p.add_argument("--limit", type=int, default=0,
                   help="Cap total winners processed (0 = no cap)")
    p.add_argument("--shard", type=str, default=None,
                   help="Run only shard N/M (e.g. '0/8' through '7/8'). "
                        "Partitions by hash(winner_id). Lets N workers run in parallel.")
    p.add_argument(
        "--only-priority", type=str, default=None,
        help="Only process comma-separated queue priorities from 0,1,2",
    )
    args = p.parse_args()

    try:
        only_priority = parse_only_priorities(args.only_priority)
    except ValueError as e:
        print(f"ERROR: bad --only-priority {args.only_priority!r}: {e}")
        sys.exit(1)

    shard: tuple[int, int] | None = None
    if args.shard:
        try:
            n_str, m_str = args.shard.split("/")
            shard = (int(n_str), int(m_str))
            if not (0 <= shard[0] < shard[1]):
                raise ValueError("N must be in [0, M)")
        except Exception as e:
            print(f"ERROR: bad --shard '{args.shard}': {e}")
            sys.exit(1)

    sizes = [int(s) for s in args.account_sizes.split(",") if s.strip()]
    if args.firm:
        if args.firm.lower() not in ALL_FIRM_CONFIGS:
            print(f"ERROR: unknown firm {args.firm!r}. Known: {list(ALL_FIRM_CONFIGS)}")
            sys.exit(1)
        firms = [args.firm.lower()]
    else:
        firms = sorted(ALL_FIRM_CONFIGS.keys())

    # Validate firm × size combos
    for f in firms:
        for s in sizes:
            try:
                get_firm_config(f, s)
            except KeyError as e:
                print(f"WARN: {e}")

    deadline = time.monotonic() + args.max_hours * 3600

    data_end_date = latest_data_date()
    print(f"Run mode: {args.run_mode}")
    print(f"Firms: {firms}")
    print(f"Account sizes: {sizes}")
    print(f"Latest data date (from daily_bars): {data_end_date}")
    print(f"Max hours: {args.max_hours}")
    print(f"Score version: {CURRENT_SCORE_VERSION}")
    print(f"Priority filter: {sorted(only_priority) if only_priority is not None else 'all'}")
    scope_key = queue_scope_key(firms, sizes, only_priority, shard)
    print(f"Queue scope: {scope_key}")
    print()

    run_id = None
    started_at = datetime.now()

    with get_db() as db:
        if not args.dry_run:
            result = db.execute(text("""
                INSERT INTO firm_score_runs
                    (started_at, run_mode, data_end_timestamp, notes)
                VALUES (:s, :m, :d, :scope)
                RETURNING id
            """), {"s": started_at, "m": args.run_mode, "d": data_end_date,
                   "scope": scope_key})
            run_id = result.scalar()
            db.commit()

        queue_kwargs = {"shard": shard}
        if only_priority is not None:
            queue_kwargs["only_priority"] = only_priority
        queue = build_priority_queue(db, firms, sizes, data_end_date, **queue_kwargs)
        total_needed = len(queue)
        if total_needed == 0:
            shard_tag = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
            print(f"Queue{shard_tag}: {total_needed} (winner × firm × size) slots need scoring")
            print("Nothing to do. Exiting.")
            if run_id:
                db.execute(text("""
                    UPDATE firm_score_runs
                    SET finished_at = NOW(), scored = 0, errors = 0,
                        skipped = 0, unscored_remaining = 0,
                        time_budget_hit = false
                    WHERE id = :r
                """), {"r": run_id})
                db.commit()
            return

        # Group queue by winner so we batch all (firm, size) for one winner
        from collections import defaultdict
        by_winner: dict[str, list[tuple[str, int]]] = defaultdict(list)
        winner_order: list[str] = []
        for winner_id, firm, size, _prio in queue:
            if winner_id not in by_winner:
                winner_order.append(winner_id)
            by_winner[winner_id].append((firm, size))

        # ``winner_order`` holds winner ids as Python ``str`` (build_priority_queue
        # SELECTs ``w.id::text``). ``winners.id`` is a PG ``UUID`` column, so binding
        # a ``str`` list makes psycopg2 send ``text[]`` and PG has no ``uuid = text``
        # operator (#907: firm-score nightly crashed with
        # ``operator does not exist: uuid = text``). Cast the bind to ``uuid[]`` so the
        # comparison is uuid = uuid; the whole codebase keys winner_id as text elsewhere
        # (e.g. ``wfs.winner_id::text = n.winner_id``), so the str-keyed downstream dict
        # stays correct.
        # Use ``CAST(:ids AS uuid[])`` and NOT the ``:name`` + ``::`` juxtaposition —
        # SQLAlchemy text()'s bindparam regex breaks when a bind name is immediately
        # followed by a ``::`` cast (it drops the ``:ids`` bind and matches a phantom
        # ``:id``, raising a missing-parameter error). This is the exact footgun
        # documented at ~line 112 for ``stale_cutoff``; ``CAST(...)`` sidesteps it
        # entirely. (Verified: text()._bindparams keeps ``ids``.)
        winner_rows_raw = db.execute(text("""
            SELECT id, strategy_type_id, instrument_id, parameters,
                   apex_potential_score, winner_mode
            FROM winners
            WHERE id = ANY(CAST(:ids AS uuid[]))
        """), {"ids": winner_order}).fetchall()
        winner_rows: dict[str, tuple] = {
            str(r[0]): (r[1], r[2], r[3], r[4], r[5])
            for r in winner_rows_raw
        }

    # ---- firm-score queue DB session is now CLOSED ----
    shard_tag = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
    print(f"Queue{shard_tag}: {total_needed} (winner × firm × size) slots need scoring")
    print(f"Grouped into {len(winner_order)} unique winners")
    print()

    scored = 0
    errors = 0
    skipped = 0
    time_budget_hit = False
    processed_winners = 0
    committed_scored = 0
    committed_errors = 0
    persist_failures = 0

    for winner_id in winner_order:
        if time.monotonic() >= deadline:
            time_budget_hit = True
            print(f"\n[TIME CAP] {args.max_hours}h reached; stopping")
            break

        if args.limit and processed_winners >= args.limit:
            print(f"\n[LIMIT] --limit {args.limit} reached; stopping")
            break

        pairs = by_winner[winner_id]
        wid_short = winner_id[:8]
        print(f"[{processed_winners+1}/{len(winner_order)}] {wid_short}"
              f" — {len(pairs)} slot(s): {pairs}")

        t0 = time.time()
        outcome = {
            "winner_id": winner_id,
            "pairs": pairs,
            "batch": None,
            "error": None,
            "data_end_ts": None,
            "per_pair_ms": 0,
            "elapsed_ms": 0,
            # Per-winner scored/error tallies so the PERSIST phase can credit ONLY the
            # winners that actually committed toward the durable telemetry totals (#541).
            "n_scored": 0,
            "n_errors": 0,
        }
        try:
            batch = score_winner_all_firms_batched(
                winner_id, pairs, winner_rows.get(winner_id)
            )
        except Exception as e:
            print(f"  BATCH ERROR: {e}")
            errors += len(pairs)
            outcome["error"] = str(e)[:500]
            outcome["n_errors"] = len(pairs)
        else:
            meta = batch.pop("__meta__", {})
            data_end_ts = meta.get("data_end_timestamp")
            elapsed_ms = int((time.time() - t0) * 1000)
            per_pair_ms = elapsed_ms // max(len(pairs), 1)
            outcome.update({
                "batch": batch,
                "data_end_ts": data_end_ts,
                "per_pair_ms": per_pair_ms,
                "elapsed_ms": elapsed_ms,
            })

            for (firm, size) in pairs:
                result = batch.get((firm, size), {"error": "missing from batch"})
                if result.get("error") is not None:
                    errors += 1
                    print(f"  {firm}/{size}: ERROR - {result['error']}")
                else:
                    scored += 1
                    compat = result["contract_compatible"]
                    tag = "" if compat else " [incompat]"
                    print(f"  {firm}/{size}: eval={result['eval_pass_rate']*100:.0f}%"
                          f" (score={result['eval_score']:.1f})"
                          f" pa_surv={result['pa_survival_rate']*100:.0f}%"
                          f" pa_score={result['pa_score']:.1f}{tag}")

            # Mirror the global scored/errors tally per winner (missing-from-batch counts
            # as an error, exactly like the loop above) so durable telemetry credits only
            # outcomes whose isolated persistence actually committed.
            outcome["n_scored"] = sum(
                1 for (firm, size) in pairs
                if batch.get((firm, size), {"error": "missing from batch"}).get("error") is None
            )
            outcome["n_errors"] = len(pairs) - outcome["n_scored"]
            print(f"  ({elapsed_ms}ms total, {per_pair_ms}ms/slot)")

        processed_winners += 1

        if not args.dry_run:
            try:
                persist_winner_outcome(outcome)
            except Exception as e:
                # This outcome's SAVEPOINT / transaction was rolled back. Continue so
                # later winners can still bank progress, but exit non-zero at the end.
                print(f"  🚨 CRITICAL: firm_score_worker persist FAILED for "
                      f"{winner_id[:8]} — 0 of {len(pairs)} firm scores persisted: {e}")
                persist_failures += 1
            else:
                committed_scored += outcome["n_scored"]
                committed_errors += outcome["n_errors"]

    finished_at = datetime.now()
    # Remaining is based only on outcomes whose own transaction committed, so an
    # internal time-cap reports the durable backlog rather than optimistic compute work.
    remaining = max(total_needed - (committed_scored + committed_errors), 0)

    previous_remaining = None
    if not args.dry_run and run_id:
        with get_db() as db:
            # Read the preceding matching run's durable backlog BEFORE stamping our own,
            # so the convergence check below needs no second DB session (#1232 / #541).
            # `notes = :scope` keeps the comparison like-for-like: a run scoped to one
            # firm, one account size, one priority class or one shard has a backlog
            # that is not comparable to a full sweep's, and comparing across scopes
            # would both fire falsely and mask real divergence.
            previous_remaining = db.execute(text("""
                SELECT unscored_remaining FROM firm_score_runs
                WHERE run_mode = :m AND notes = :scope
                  AND id <> :id AND unscored_remaining IS NOT NULL
                ORDER BY started_at DESC LIMIT 1
            """), {"m": args.run_mode, "scope": scope_key, "id": run_id}).scalar()
            db.execute(text("""
                UPDATE firm_score_runs
                SET finished_at = :f, scored = :s, errors = :e,
                    skipped = :sk, unscored_remaining = :r,
                    time_budget_hit = :t
                WHERE id = :id
            """), {
                "f": finished_at, "s": committed_scored, "e": committed_errors,
                "sk": skipped, "r": remaining, "t": time_budget_hit,
                "id": run_id,
            })
            db.commit()

    print()
    print("=" * 60)
    print(f"RUN SUMMARY ({args.run_mode})")
    print("=" * 60)
    print(f"  Duration:        {(finished_at - started_at).total_seconds()/60:.1f} min")
    print(f"  Winners:         {processed_winners}/{len(winner_order)}")
    print(f"  Scored:          {scored}")
    print(f"  Errors:          {errors}")
    if not args.dry_run:
        print(f"  Persisted:       scored={committed_scored} errors={committed_errors}")
        print(f"  Persist failures:{persist_failures}")
    print(f"  Time cap hit:    {time_budget_hit}")
    print(f"  Slots remaining: {remaining}")
    if args.dry_run:
        print("  (dry-run — no changes persisted)")

    # Check convergence only for persisted runs, after both telemetry and the human
    # summary are complete. Divergence is operationally urgent but does not alter
    # this worker's established exit-code semantics.
    if not args.dry_run and run_id:
        maybe_alert_divergence(
            previous_remaining, args.run_mode, remaining, time_budget_hit, shard,
        )

    # Escalate: a persist failure means firm scores silently did NOT land while the run
    # otherwise looks healthy. Surface it loudly and exit non-zero so the cron wrapper /
    # systemd unit reports FAILED instead of green (the run-firm-score.sh wrapper exec's
    # this script, so a non-zero exit propagates).
    if persist_failures:
        print(f"\n🚨 CRITICAL: firm_score_worker — {persist_failures} winner(s) FAILED to "
              f"persist; firm scores NOT written. Investigate before trusting the "
              f"leaderboard.")
        sys.exit(1)


if __name__ == "__main__":
    main()
