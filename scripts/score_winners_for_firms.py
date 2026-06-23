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


def main():
    parser = argparse.ArgumentParser(description="Score winners against multiple prop firms")
    parser.add_argument("--top", type=int, default=100, help="Number of top winners to score (default: 100)")
    parser.add_argument("--firm", type=str, default=None, help="Score against one firm only (tradeify/bulenox/mffu)")
    parser.add_argument("--winner-id", type=str, default=None, help="Score a single winner by UUID")
    parser.add_argument("--account-size", type=int, default=50000, help="Account size to simulate (default: 50000)")
    parser.add_argument("--live", action="store_true", help="Only score live-enabled winners")
    parser.add_argument("--dry-run", action="store_true", help="Score but don't persist to DB")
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
    print(f"  Mode: {'dry-run' if args.dry_run else 'persist'}")
    if args.winner_id:
        print(f"  Single winner: {args.winner_id}")
    if args.live:
        print(f"  Filter: live-enabled only")
    print()

    with get_db() as db:
        # Get winners to score
        if args.winner_id:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.winner_mode,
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
                       st.name as strategy_name
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                JOIN live_strategies ls ON ls.winner_id = w.id
                WHERE ls.is_enabled = true AND w.status != 'archived'
                ORDER BY w.apex_potential_score DESC
                LIMIT :lim
            """)
            result = db.execute(query, {"lim": args.top})
        else:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.winner_mode,
                       st.name as strategy_name
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                WHERE w.status != 'archived'
                  AND w.winner_mode IS NOT NULL
                ORDER BY w.apex_potential_score DESC
                LIMIT :lim
            """)
            result = db.execute(query, {"lim": args.top})

        winners = [dict(zip(result.keys(), row)) for row in result.fetchall()]
        total = len(winners)

        if total == 0:
            print("No winners found matching criteria.")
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

        # Commit all upserts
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
