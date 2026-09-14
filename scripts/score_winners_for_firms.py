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
    CURRENT_SCORE_VERSION,
    score_winner_for_firm,
    get_firm_config,
)
# Issue #862 (audit epic #826, C1): the funded/PA candidate ranking source is
# winner_firm_scores, which THIS job (and its sibling nightly writer
# scripts/firm_score_worker.py) populates. Both historically ranked candidates by
# the STORED winners.apex_potential_score — a score frozen at discovery that, for
# pre-#827 winners, is look-ahead-INFLATED. The causal re-backtest already lands
# honest metrics in winners.fresh_* (weekly via scripts/refresh_winner_scores.py);
# both producers now RANK and GATE on those honest columns via the SHARED
# fails_honest_floor predicate so neither can resurrect a loser the other demotes.
# The canonical columns (apex_potential_score / profit_factor / sharpe_ratio) are
# NOT touched — they stay as the historical discovery baseline.
from src.core.honest_floor import (
    fails_honest_floor,
    DEFAULT_MIN_FRESH_PF,
    DEFAULT_MIN_FRESH_SCORE,
)
from firm_score_worker import insert_economic_evaluation

UNSCORED_SCORE_VERSION = CURRENT_SCORE_VERSION


def _invalidate_firm_score(
    db, winner_id: str, firm: str, account_size: int, error: str, duration_ms: int,
) -> None:
    """Persist a fail-closed result so a prior valid score cannot survive failure."""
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
        WHERE EXCLUDED.score_version >= winner_firm_scores.score_version
    """), {
        "wid": winner_id,
        "firm": firm,
        "acct": account_size,
        "err": str(error)[:500],
        "ver": UNSCORED_SCORE_VERSION,
        "dur": duration_ms,
    })


def _demote_stale_losers(db, firms_to_score, args) -> int:
    """Remove winner_firm_scores rows for winners that now FAIL the honest floor.

    The selection gate above only stops WRITING new rows for losing winners; a
    winner scored before its fresh re-backtest turned losing would keep a stale
    winner_firm_scores row and stay a funded candidate (the "producer stops but the
    consumer's state persists" trap). This sweep enforces the honest exclusion on
    the EXISTING candidate set too.

    Scope: the processed firms and the run's selection scope (--winner-id / --live /
    batch) — but ALL account_sizes, because fresh_profit_factor is a property of the
    strategy's own backtest, so a net-loser is a loser at every account size; its
    rows are removed at 50K, 100K, etc. together (Forge MED-2, #862).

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
    # firm candidate set. account_size is NOT scoped — a net-loser is removed at
    # every size (a losing strategy is unfundable regardless of account size).
    params = {"firms": list(firms_to_score)}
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
            WHERE wfs.firm IN :firms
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
          f"{', '.join(firms_to_score)}, all account sizes):")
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
        """).bindparams(
            bindparam("ids", expanding=True),
            bindparam("firms", expanding=True),
        ),
        {"ids": loser_ids, "firms": list(firms_to_score)},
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

    # #1899: this older one-connection scorer cannot publish into the
    # epoch-keyed cache safely.  Keep it as a read-only comparison tool, but
    # make every persisted invocation fail before opening a database session
    # or computing a backtest.  The canonical worker owns economic ledger,
    # attempt, and score-cache publication as one short transaction.
    if not args.dry_run:
        print(
            "ERROR: persisted manual scoring is retired by economic epoch fencing; "
            "use scripts/firm_score_worker.py --run-mode manual "
            "--target-epoch <prepared-epoch> instead (or pass --dry-run here).",
            file=sys.stderr,
        )
        sys.exit(2)

    # Determine which firms to score
    if args.firm:
        firm_name = args.firm.lower()
        if firm_name not in {*ALL_FIRM_CONFIGS, "apex"}:
            print(
                f"ERROR: Unknown firm '{args.firm}'. "
                f"Available: {list(ALL_FIRM_CONFIGS.keys()) + ['apex']}"
            )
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
                db.commit()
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
                    if not args.dry_run:
                        try:
                            _invalidate_firm_score(
                                db, wid, firm, args.account_size, e, int((time.time() - t0) * 1000)
                            )
                        except Exception as invalidate_error:
                            print(f"    DB failure invalidation failed: {invalidate_error}")
                    continue

                elapsed = time.time() - t0

                if result.get("error"):
                    print(f"  {firm}: ERROR - {result['error']} ({elapsed:.1f}s)")
                    summary[firm]["errors"] += 1
                    if not args.dry_run:
                        try:
                            _invalidate_firm_score(
                                db, wid, firm, args.account_size, result["error"], int(elapsed * 1000)
                            )
                        except Exception as invalidate_error:
                            print(f"    DB failure invalidation failed: {invalidate_error}")
                    continue

                lifecycle_result = result.get("pa_cash_lifecycle") or {}
                if lifecycle_result.get("supported") is not True:
                    reason = lifecycle_result.get("unsupported_reason") or (
                        "corrected economic lifecycle is unavailable"
                    )
                    summary[firm]["errors"] += 1
                    print(f"  {firm}: ERROR - economic_evaluation_unavailable: {reason}")
                    if not args.dry_run:
                        _invalidate_firm_score(
                            db, wid, firm, args.account_size,
                            f"economic_evaluation_unavailable: {reason}",
                            int(elapsed * 1000),
                        )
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

                # Persist to DB (upsert). Issue #1232: omitting score_version mislabeled
                # fresh rows, making them invisible to or needlessly re-queued by nightly
                # version-mismatch scoring.
                session_contract = result.get("session_calendar_contract") or {}
                simulation_contract = result.get("simulation_contract") or {}
                entry_window = simulation_contract.get("entry_window") or {}
                evaluation_expiry = simulation_contract.get("evaluation_expiry") or {}
                payout_rule = simulation_contract.get("payout_qualifying_rule") or {}
                if not args.dry_run:
                    try:
                        db.execute(
                            text("""
                                INSERT INTO winner_firm_scores
                                    (winner_id, firm, account_size, eval_pass_rate,
                                     eval_avg_days, eval_score, pa_survival_rate,
                                     pa_avg_cycles, pa_avg_extracted, pa_score,
                                     pa_consistency_violation_rate,
                                     contract_compatible, data_end_timestamp, score_version,
                                     session_calendar_id, session_calendar_version,
                                     simulation_contract_version, entry_window_version, early_closes_version,
                                     evaluation_expiry_version, evaluation_expiry_days,
                                     payout_qualifying_rule_version, payout_qualifying_days, payout_min_day_profit,
                                     news_safe, news_pct_pnl,
                                     news_n_trades_in_lockout, scored_at)
                                VALUES
                                    (:wid, :firm, :acct, :epr, :ead, :es,
                                     :psr, :pac, :pae, :ps, :pvr, :cc, :det, :ver,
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
                                WHERE EXCLUDED.score_version >= winner_firm_scores.score_version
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
                                "pvr": result.get("pa_violation_rate", 0.0),
                                "cc": compatible,
                                # Issue #767: persist the actual max bar timestamp of
                                # the data this run scored on, so FindStrategy's
                                # freshness gate reads a column that actually moves.
                                "det": result.get("data_end_timestamp"),
                                "ver": CURRENT_SCORE_VERSION,
                                "session_calendar_id": session_contract.get("calendar_id"),
                                "session_calendar_version": session_contract.get("version"),
                                "simulation_contract_version": simulation_contract.get("simulation_contract_version"),
                                "entry_window_version": entry_window.get("version"),
                                "early_closes_version": entry_window.get("early_closes_version"),
                                "evaluation_expiry_version": evaluation_expiry.get("version"),
                                "evaluation_expiry_days": evaluation_expiry.get("days"),
                                "payout_qualifying_rule_version": payout_rule.get("version"),
                                "payout_qualifying_days": payout_rule.get("days"),
                                "payout_min_day_profit": payout_rule.get("minimum_profit"),
                                # News-exposure columns: V4.1.33 / issue #186.
                                # Only firm='bulenox' populates these; other
                                # firms return None and store NULL.
                                "news_safe": result.get("news_safe"),
                                "news_pct_pnl": result.get("news_pct_pnl"),
                                "news_n": result.get("news_n_trades_in_lockout"),
                            },
                        )
                        insert_economic_evaluation(
                            db, wid, firm, args.account_size, result,
                            result.get("data_end_timestamp"),
                            result.get("backtest_execution_contract"),
                            result.get("dataset_provenance"),
                        )
                    except Exception as e:
                        raise RuntimeError(
                            f"firm score/economic evidence publication failed for "
                            f"{wid}/{firm}/{args.account_size}: {e}"
                        ) from e

        # Issue #862: enforce the honest floor on the EXISTING candidate set too —
        # remove winner_firm_scores rows for winners that have since turned losing.
        demoted = _demote_stale_losers(db, firms_to_score, args)

        # Commit all upserts + the demotion sweep in one transaction.
        if not args.dry_run:
            db.commit()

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
