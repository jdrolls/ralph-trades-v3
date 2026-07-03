#!/usr/bin/env python3
"""
Multi-Firm Winner Scoring — V4.1.11

Scores existing Apex winners against different prop firm rule sets
(Tradeify, Bulenox, MFFU) as a post-discovery validation layer.

This is a read-heavy batch job: load winner -> backtest -> simulate under
each firm's rules -> persist results. Safe to run while engine is running
(uses separate DB connections, read-only on winners table).

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/score_winners_for_firms.py                    # top 100, all firms, 50K
    python ../scripts/score_winners_for_firms.py --top 50 --firm tradeify
    python ../scripts/score_winners_for_firms.py --winner-id abc123
    python ../scripts/score_winners_for_firms.py --account-size 100000
    python ../scripts/score_winners_for_firms.py --live             # only live-enabled winners
"""

import sys
import os
import argparse
import time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text
from src.database.connection import get_db
from src.core.firm_configs import (
    ALL_FIRM_CONFIGS,
    score_winner_for_firm,
    get_firm_config,
)


# Issue #862 (audit epic #826, C1 completion): the funded/PA candidate ranking
# source is winner_firm_scores, which THIS job populates. Historically it selected
# and ranked candidates by the STORED winners.apex_potential_score — a score frozen
# at discovery that, for pre-#827 winners, is look-ahead-INFLATED. The causal
# re-backtest already lands honest metrics in winners.fresh_* (weekly via
# scripts/refresh_winner_scores.py); this job now RANKS and GATES on those honest
# columns so a strategy the causal engine says loses money can no longer be picked
# for a funded seat. The canonical columns (apex_potential_score / profit_factor /
# sharpe_ratio) are NOT touched — they stay as the historical discovery baseline.
DEFAULT_MIN_FRESH_PF = 1.0    # exclude winners whose causal fresh_profit_factor < this (net-losing)
DEFAULT_MIN_FRESH_SCORE = 0.0  # 0 => the fresh_score floor is OFF by default (PF floor is the gate)


def fails_honest_floor(
    fresh_score,
    fresh_pf,
    min_fresh_score: float,
    min_fresh_pf: float,
    require_fresh: bool,
) -> bool:
    """Return True if a winner must be EXCLUDED from funded scoring on honest metrics.

    THE single honest-floor predicate — reused verbatim by both the candidate
    SELECTION exclusion and the demotion sweep, so the two can never drift.

    A winner is excluded when ANY holds:
      * known-losing: a non-NULL causal ``fresh_profit_factor`` below ``min_fresh_pf``
        (default 1.0 — the causal re-backtest says it loses money);
      * below-floor: ``min_fresh_score`` > 0 and a non-NULL ``fresh_score`` below it;
      * unverified (fail-closed only): ``require_fresh`` is set and there is NO
        ``fresh_score`` yet (never honestly re-scored).

    A winner with NULL fresh metrics is NOT excluded by default (fail-OPEN) — it is
    merely ranked last (``ORDER BY fresh_score DESC NULLS LAST``) and the caller
    surfaces a loud coverage-gap count so a stale re-score cadence is never silent.
    Pass ``--require-fresh`` to make missing-fresh a hard exclusion instead.
    """
    if fresh_pf is not None and fresh_pf < min_fresh_pf:
        return True
    if min_fresh_score > 0 and fresh_score is not None and fresh_score < min_fresh_score:
        return True
    if require_fresh and fresh_score is None:
        return True
    return False


def _demote_stale_losers(db, firms_to_score, args) -> int:
    """Remove winner_firm_scores rows for winners that now FAIL the honest floor.

    The selection gate above only stops WRITING new rows for losing winners; a
    winner scored before its fresh re-backtest turned losing would keep a stale
    winner_firm_scores row and stay a funded candidate (the "producer stops but the
    consumer's state persists" trap). This sweep enforces the honest exclusion on
    the EXISTING candidate set too — scoped to exactly the firms + account_size this
    run processes, so it never touches an out-of-scope row.

    Uses the SAME ``fails_honest_floor`` predicate as selection, so the two agree by
    construction. ``winner_firm_scores`` is a regenerable derived cache (a passing
    winner is re-scored on the next run), so a scoped DELETE is reversible, not a
    ledger mutation. Honors ``--dry-run`` (reports, deletes nothing). Returns the
    number of rows deleted (0 in dry-run).
    """
    from sqlalchemy import bindparam

    # The sweep's blast radius MATCHES the run's selection scope, so a narrow run
    # never demotes out-of-scope rows: --winner-id sweeps only that winner; --live
    # sweeps only live-enabled winners; the default batch run sweeps the whole
    # firm+account_size candidate set (the intended global floor enforcement).
    params = {"firms": list(firms_to_score), "acct": args.account_size}
    scope_sql = ""
    if args.winner_id:
        scope_sql = "AND w.id = :wid"
        params["wid"] = args.winner_id
    elif args.live:
        scope_sql = ("AND EXISTS (SELECT 1 FROM live_strategies ls "
                     "WHERE ls.winner_id = w.id AND ls.is_enabled = true)")

    rows = db.execute(
        text(f"""
            SELECT DISTINCT w.id, w.strategy_type_id, w.instrument_id,
                   w.fresh_score, w.fresh_profit_factor
            FROM winners w
            JOIN winner_firm_scores wfs ON wfs.winner_id = w.id
            WHERE wfs.firm IN :firms AND wfs.account_size = :acct
              {scope_sql}
        """).bindparams(bindparam("firms", expanding=True)),
        params,
    ).fetchall()

    losers = [
        r for r in rows
        if fails_honest_floor(r[3], r[4], args.min_fresh_score, args.min_fresh_pf, args.require_fresh)
    ]
    if not losers:
        return 0

    loser_ids = [str(r[0]) for r in losers]
    print(f"\nDEMOTION SWEEP: {len(losers)} already-scored winner(s) now fail the honest "
          f"floor — removing their winner_firm_scores rows (scope: "
          f"{', '.join(firms_to_score)} @ ${args.account_size:,}):")
    for r in losers:
        fs = f"{r[3]:.1f}" if r[3] is not None else "NULL"
        fpf = f"{r[4]:.2f}" if r[4] is not None else "NULL"
        print(f"  - {str(r[0])[:8]} {r[1]} {r[2]}: fresh_score={fs} fresh_pf={fpf}")

    if args.dry_run:
        print("  (dry-run — no rows deleted)")
        return 0

    deleted = db.execute(
        text("""
            DELETE FROM winner_firm_scores
            WHERE winner_id::text IN :ids
              AND firm IN :firms
              AND account_size = :acct
        """).bindparams(
            bindparam("ids", expanding=True),
            bindparam("firms", expanding=True),
        ),
        {"ids": loser_ids, "firms": list(firms_to_score), "acct": args.account_size},
    ).rowcount
    print(f"  DEMOTED {deleted} winner_firm_scores row(s).")
    return deleted


def main():
    parser = argparse.ArgumentParser(description="Score winners against multiple prop firms")
    parser.add_argument("--top", type=int, default=100, help="Number of top winners to score (default: 100)")
    parser.add_argument("--firm", type=str, default=None, help="Score against one firm only (tradeify/bulenox/mffu)")
    parser.add_argument("--winner-id", type=str, default=None, help="Score a single winner by UUID")
    parser.add_argument("--account-size", type=int, default=50000, help="Account size to simulate (default: 50000)")
    parser.add_argument("--live", action="store_true", help="Only score live-enabled winners")
    parser.add_argument("--dry-run", action="store_true", help="Score but don't persist to DB")
    # Issue #862 — honest fresh-score gate (audit epic #826, C1).
    parser.add_argument(
        "--min-fresh-pf", type=float, default=DEFAULT_MIN_FRESH_PF,
        help=(f"Exclude winners whose causal fresh_profit_factor < this (default "
              f"{DEFAULT_MIN_FRESH_PF}: net-losing strategies are never picked). 0 disables."),
    )
    parser.add_argument(
        "--min-fresh-score", type=float, default=DEFAULT_MIN_FRESH_SCORE,
        help=(f"Exclude winners whose fresh_score < this (default "
              f"{DEFAULT_MIN_FRESH_SCORE}: OFF; the PF floor is the primary gate)."),
    )
    parser.add_argument(
        "--require-fresh", action="store_true",
        help=("Fail-closed: also exclude winners with NO honest fresh_score yet "
              "(never causally re-scored). Default fail-open (they rank last)."),
    )
    args = parser.parse_args()

    # Determine which firms to score
    if args.firm:
        firm_name = args.firm.lower()
        if firm_name not in ALL_FIRM_CONFIGS:
            print(f"ERROR: Unknown firm '{args.firm}'. Available: {list(ALL_FIRM_CONFIGS.keys())}")
            sys.exit(1)
        firms_to_score = [firm_name]
    else:
        firms_to_score = list(ALL_FIRM_CONFIGS.keys())

    # Validate account size exists for all requested firms
    for firm in firms_to_score:
        try:
            get_firm_config(firm, args.account_size)
        except KeyError as e:
            print(f"ERROR: {e}")
            sys.exit(1)

    print("=" * 80)
    print("MULTI-FIRM WINNER SCORING")
    print("=" * 80)
    print(f"  Firms: {', '.join(firms_to_score)}")
    print(f"  Account size: ${args.account_size:,}")
    print(f"  Top winners: {args.top}")
    print(f"  Honest floor: fresh_pf >= {args.min_fresh_pf}"
          + (f", fresh_score >= {args.min_fresh_score}" if args.min_fresh_score > 0 else "")
          + (", require-fresh" if args.require_fresh else " (missing-fresh allowed, ranked last)"))
    print(f"  Mode: {'dry-run' if args.dry_run else 'persist'}")
    if args.winner_id:
        print(f"  Single winner: {args.winner_id}")
    if args.live:
        print(f"  Filter: live-enabled only")
    print()

    with get_db() as db:
        # Get winners to score
        # Issue #862: SELECT the honest fresh_* columns and RANK candidates
        # fresh-first (NULLS LAST) with apex_potential_score as a stable tiebreak.
        # The --top LIMIT therefore now keeps the honestly-best winners, not the
        # look-ahead-inflated-best.
        if args.winner_id:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.winner_mode,
                       w.fresh_score, w.fresh_profit_factor, w.fresh_score_at,
                       st.name as strategy_name
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                WHERE w.id = :wid AND w.status != 'archived'
            """)
            result = db.execute(query, {"wid": args.winner_id})
        elif args.live:
            query = text("""
                SELECT DISTINCT w.id, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.winner_mode,
                       w.fresh_score, w.fresh_profit_factor, w.fresh_score_at,
                       st.name as strategy_name
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                JOIN live_strategies ls ON ls.winner_id = w.id
                WHERE ls.is_enabled = true AND w.status != 'archived'
                ORDER BY w.fresh_score DESC NULLS LAST, w.apex_potential_score DESC
                LIMIT :lim
            """)
            result = db.execute(query, {"lim": args.top})
        else:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.winner_mode,
                       w.fresh_score, w.fresh_profit_factor, w.fresh_score_at,
                       st.name as strategy_name
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                WHERE w.status != 'archived'
                  AND w.winner_mode IS NOT NULL
                ORDER BY w.fresh_score DESC NULLS LAST, w.apex_potential_score DESC
                LIMIT :lim
            """)
            result = db.execute(query, {"lim": args.top})

        fetched = [dict(zip(result.keys(), row)) for row in result.fetchall()]

        # Issue #862 honest-floor gate: partition the fetched set into winners that
        # PASS the causal fresh floor (get scored) and those that FAIL (excluded from
        # winner_firm_scores — a losing strategy is not a fundable candidate). The
        # exact same predicate (fails_honest_floor) drives the demotion sweep below,
        # so selection and demotion can never disagree.
        winners = []
        excluded = []
        null_fresh_scored = 0
        for w in fetched:
            if fails_honest_floor(
                w.get("fresh_score"), w.get("fresh_profit_factor"),
                args.min_fresh_score, args.min_fresh_pf, args.require_fresh,
            ):
                excluded.append(w)
            else:
                winners.append(w)
                if w.get("fresh_score") is None:
                    null_fresh_scored += 1

        total = len(winners)

        if excluded:
            print(f"Honest floor EXCLUDED {len(excluded)} winner(s) from funded scoring "
                  f"(losing/below-floor per causal re-backtest):")
            for w in excluded:
                fs = w.get("fresh_score")
                fpf = w.get("fresh_profit_factor")
                fs_s = f"{fs:.1f}" if fs is not None else "NULL"
                fpf_s = f"{fpf:.2f}" if fpf is not None else "NULL"
                print(f"  - {str(w['id'])[:8]} {w['strategy_name']} {w['instrument_id']}: "
                      f"fresh_score={fs_s} fresh_pf={fpf_s}")
        if null_fresh_scored and not args.require_fresh:
            print(f"⚠ COVERAGE GAP: {null_fresh_scored} winner(s) scored with NO honest "
                  f"fresh_score (never causally re-scored; ranked last). Run "
                  f"refresh_winner_scores.py, or pass --require-fresh to exclude them.")

        if total == 0:
            print("No eligible winners after the honest floor.")
            # Still run the demotion sweep so already-scored losers are removed even
            # when this run scores nothing new.
            _demote_stale_losers(db, firms_to_score, args)
            if not args.dry_run:
                try:
                    db.commit()
                except Exception as e:
                    print(f"\nWARNING: demotion-sweep commit failed: {e}")
            return

        print(f"Scoring {total} winners against {len(firms_to_score)} firm(s)...\n")

        # Track results for summary
        summary = {firm: {"scored": 0, "compatible": 0, "eval_pass": 0, "errors": 0}
                   for firm in firms_to_score}
        all_results = []

        for i, winner in enumerate(winners, 1):
            wid = str(winner["id"])
            wid_short = wid[:8]
            stype = winner["strategy_name"]
            instrument = winner["instrument_id"]
            apex_score = float(winner["apex_potential_score"] or 0)

            print(f"[{i}/{total}] {wid_short} {stype} on {instrument} (Apex={apex_score:.1f})")

            for firm in firms_to_score:
                t0 = time.time()

                try:
                    result = score_winner_for_firm(
                        wid, firm, args.account_size, db,
                    )
                except Exception as e:
                    print(f"  {firm}: ERROR - {e}")
                    summary[firm]["errors"] += 1
                    continue

                elapsed = time.time() - t0

                if result.get("error"):
                    print(f"  {firm}: ERROR - {result['error']} ({elapsed:.1f}s)")
                    summary[firm]["errors"] += 1
                    continue

                summary[firm]["scored"] += 1
                compatible = result["contract_compatible"]
                eval_pr = result["eval_pass_rate"]
                eval_score = result["eval_score"]
                pa_surv = result["pa_survival_rate"]
                pa_ext = result["pa_avg_extracted"]
                pa_score = result["pa_score"]

                if compatible:
                    summary[firm]["compatible"] += 1
                if eval_pr >= 0.50:
                    summary[firm]["eval_pass"] += 1

                compat_tag = "" if compatible else " [INCOMPATIBLE]"
                print(
                    f"  {firm}: eval={eval_pr*100:.0f}% (score={eval_score:.1f}) "
                    f"pa_surv={pa_surv*100:.0f}% ext=${pa_ext:.0f} "
                    f"(score={pa_score:.1f}) ({elapsed:.1f}s){compat_tag}"
                )

                all_results.append({
                    "winner_id": wid,
                    "firm": firm,
                    "account_size": args.account_size,
                    **result,
                })

                # Persist to DB (upsert)
                if not args.dry_run:
                    try:
                        db.execute(
                            text("""
                                INSERT INTO winner_firm_scores
                                    (winner_id, firm, account_size, eval_pass_rate,
                                     eval_avg_days, eval_score, pa_survival_rate,
                                     pa_avg_cycles, pa_avg_extracted, pa_score,
                                     contract_compatible, data_end_timestamp,
                                     news_safe, news_pct_pnl,
                                     news_n_trades_in_lockout, scored_at)
                                VALUES
                                    (:wid, :firm, :acct, :epr, :ead, :es,
                                     :psr, :pac, :pae, :ps, :cc, :det,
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
                                    contract_compatible = EXCLUDED.contract_compatible,
                                    data_end_timestamp = EXCLUDED.data_end_timestamp,
                                    news_safe = EXCLUDED.news_safe,
                                    news_pct_pnl = EXCLUDED.news_pct_pnl,
                                    news_n_trades_in_lockout = EXCLUDED.news_n_trades_in_lockout,
                                    scored_at = NOW()
                            """),
                            {
                                "wid": wid,
                                "firm": firm,
                                "acct": args.account_size,
                                "epr": eval_pr,
                                "ead": result["eval_avg_days"],
                                "es": eval_score,
                                "psr": pa_surv,
                                "pac": result["pa_avg_cycles"],
                                "pae": pa_ext,
                                "ps": pa_score,
                                "cc": compatible,
                                # Issue #767: persist the actual max bar timestamp of
                                # the data this run scored on, so FindStrategy's
                                # freshness gate reads a column that actually moves.
                                "det": result.get("data_end_timestamp"),
                                # News-exposure columns: V4.1.33 / issue #186.
                                # Only firm='bulenox' populates these; other
                                # firms return None and store NULL.
                                "news_safe": result.get("news_safe"),
                                "news_pct_pnl": result.get("news_pct_pnl"),
                                "news_n": result.get("news_n_trades_in_lockout"),
                            },
                        )
                    except Exception as e:
                        print(f"    DB upsert failed: {e}")
                        # Don't abort — continue scoring

        # Issue #862: enforce the honest floor on the EXISTING candidate set too —
        # remove winner_firm_scores rows for winners that have since turned losing.
        demoted = _demote_stale_losers(db, firms_to_score, args)

        # Commit all upserts + the demotion sweep in one transaction.
        if not args.dry_run:
            try:
                db.commit()
            except Exception as e:
                print(f"\nWARNING: Final commit failed: {e}")

        # Print summary
        print(f"\n{'=' * 80}")
        print("SCORING SUMMARY")
        print(f"{'=' * 80}")
        print(f"  Winners scored: {total}")
        print(f"  Excluded by honest floor: {len(excluded)}")
        print(f"  Scored with no fresh score: {null_fresh_scored}")
        print(f"  Demoted (winner_firm_scores rows removed): {demoted}")
        print(f"  Account size: ${args.account_size:,}")
        print()

        header = f"  {'Firm':<12} {'Scored':>7} {'Compat':>7} {'EvalPass':>9} {'Errors':>7}"
        print(header)
        print(f"  {'-'*12} {'-'*7} {'-'*7} {'-'*9} {'-'*7}")

        for firm in firms_to_score:
            s = summary[firm]
            print(
                f"  {firm:<12} {s['scored']:>7} {s['compatible']:>7} "
                f"{s['eval_pass']:>9} {s['errors']:>7}"
            )

        # Top performers per firm
        for firm in firms_to_score:
            firm_results = [r for r in all_results if r["firm"] == firm and r.get("contract_compatible", True)]
            if not firm_results:
                continue

            # Sort by eval_score descending
            firm_results.sort(key=lambda r: r.get("eval_score", 0), reverse=True)

            print(f"\n  Top 5 {firm.upper()} winners (by eval score):")
            for r in firm_results[:5]:
                wid_short = r["winner_id"][:8]
                print(
                    f"    {wid_short}: eval={r['eval_pass_rate']*100:.0f}% "
                    f"(score={r['eval_score']:.1f}) "
                    f"pa_surv={r['pa_survival_rate']*100:.0f}% "
                    f"ext=${r['pa_avg_extracted']:.0f} "
                    f"apex={r['apex_score']:.1f}"
                )

        print(f"\nCompleted at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        if args.dry_run:
            print("(dry-run — no changes persisted)")


if __name__ == "__main__":
    main()
