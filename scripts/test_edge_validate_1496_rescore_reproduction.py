#!/usr/bin/env python3
"""#1496 AC1 — reproduce a sample of the 4,480 rejections by RE-RUNNING the backtest.

WHAT MAKES THIS DIFFERENT FROM THE FROZEN-INPUT TEST
----------------------------------------------------
`test_edge_validate_1496_calibration.py` re-decides `decide_edge_verdict` from the OOS
statistics the rescore already persisted. That proves the *decision function* is
self-consistent; it cannot prove the *statistics* were right, because it never recomputes
them. AC1 asks for the sampled rejections to be confirmed sound, which means going back to
the trades.

This harness starts one level earlier. For each sampled winner it calls edge_validate's own
`compute_winner_verdict`, which:

    loads the parquet bars -> runs the full-history backtest -> splits OOS at
    `discovery_data_end` -> bootstraps the CI from the individual trades -> decides

and then compares the freshly-computed verdict against the one `rescore-1474-apply` wrote.
Nothing is taken from the winners row except the strategy identity, its parameters, and its
discovery boundary — the expectancy, the CI and the trade count are all re-derived.

THE APPEAL-BAR TRAP (why this is not just a shell loop over --winner-id)
-----------------------------------------------------------------------
`compute_winner_verdict` treats ANY row that is currently `edge_rejected` as its #1473
one-shot appeal and re-decides it at the STRICTER appeal confidence (0.975), not the 0.95
the rescore actually used. Reproducing a rejection at a stricter bar is a weaker claim than
the one AC1 wants: a stricter CI has a lower bound, so it rejects more easily. Running
`edge_validate.py --dry-run --winner-id <id>` naively therefore grades the rejections on a
bar they were never scored against.

This harness pins `appeal_ci_confidence == ci_confidence`, so every winner — rejected or
validated — is re-decided at the SAME 0.95 the batch used. That is the only setting under
which "the verdict reproduces" means what it sounds like.

SCOPE / HONESTY
---------------
* READ-ONLY against the money-path DB (SELECT only; echoes `current_database(),
  inet_server_port()`). Writes nothing.
* Bars have accrued since the 2026-08-06 rescore, so trade counts and expectancies drift a
  few percent. The VERDICT is the assertion; the statistics are reported for inspection,
  not asserted equal.
* A disagreement is not automatically a bug — a winner sitting a hair from the boundary can
  legitimately cross it as data accrues. The harness reports disagreements individually so
  they can be read rather than averaged away.

USAGE (on ralph-discovery — engine venv + parquet bars):
    cd ~/live/ralph-trades-v3/engine
    .venv/bin/python3 ../scripts/test_edge_validate_1496_rescore_reproduction.py --limit 40
"""

import argparse
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.environ.get("EDGE_VALIDATE_DIR",
                                  os.path.dirname(os.path.abspath(__file__))))

import edge_validate as ev  # noqa: E402


# md5(id::text) is a stable pseudo-random order: the same sample every run, with no
# correlation to verdict, instrument or scoring time (an ORDER BY on any real column
# would quietly select a biased slice).
SAMPLE_SQL = """
    SELECT id, strategy_type_id, instrument_id, parameters, discovery_data_end,
           edge_status, oos_expectancy, oos_ci_low, oos_trade_count
      FROM winners
     WHERE edge_rescore_batch = :tag
       AND edge_status IN ('edge_rejected', 'edge_validated')
       AND discovery_data_end IS NOT NULL
     ORDER BY md5(id::text)
     LIMIT :lim
"""


def _fmt(x, nd=3):
    return "n/a" if x is None else f"{x:,.{nd}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="rescore-1474-apply")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--ci-confidence", type=float, default=ev.DEFAULT_CI_CONFIDENCE)
    ap.add_argument("--min-oos-trades", type=int, default=ev.DEFAULT_MIN_OOS_TRADES)
    ap.add_argument("--expectancy-bound-frac", type=float,
                    default=ev.DEFAULT_EXPECTANCY_BOUND_FRAC)
    cli = ap.parse_args()

    # The whole point: the appeal override is neutralised so rejections are re-decided at
    # the bar the rescore used, not the stricter one-shot-appeal bar.
    args = SimpleNamespace(
        ci_confidence=cli.ci_confidence,
        appeal_ci_confidence=cli.ci_confidence,
        ci_bootstrap=ev.DEFAULT_CI_BOOTSTRAP,
        ci_seed=ev.DEFAULT_CI_SEED,
        min_oos_trades=cli.min_oos_trades,
        expectancy_bound_frac=cli.expectancy_bound_frac,
        tp_optimistic_fill=False,
        ci_iid_bootstrap=False,
    )

    from sqlalchemy import text  # type: ignore
    from src.database.connection import get_db  # type: ignore

    with get_db() as db:
        ident = db.execute(text("SELECT current_database(), inet_server_port()")).fetchone()
        print(f"DB-SAFETY: current_database={ident[0]} inet_server_port={ident[1]} (READ-ONLY)")
        rows = db.execute(text(SAMPLE_SQL), {"tag": cli.tag, "lim": cli.limit}).fetchall()
        cols = ["id", "strategy_type_id", "instrument_id", "parameters", "discovery_data_end",
                "edge_status", "oos_expectancy", "oos_ci_low", "oos_trade_count"]
        winners = [dict(zip(cols, r)) for r in rows]

    if not winners:
        print("FAIL: sample query returned no winners — nothing measured.")
        return 1

    eta = ev._conservative_slippage_eta()
    print(f"\nRe-running the FULL backtest for {len(winners)} winner(s) from raw bars "
          f"(eta={eta}, conservative TP, ci={cli.ci_confidence}, appeal bar pinned to match).\n")

    hdr = (f"{'winner':<10} {'strat/instr':<20} {'persisted':<15} {'recomputed':<15} "
           f"{'n':>6} {'exp':>10} {'ci_low':>10}  match")
    print(hdr)
    print("-" * len(hdr))

    agree = deferred = errored = 0
    disagreements = []

    for w in winners:
        wid = str(w["id"])
        persisted = w["edge_status"]
        # compute_winner_verdict reads edge_status off the row to detect an appeal; the
        # pinned appeal confidence above makes that detection verdict-neutral.
        res = ev.compute_winner_verdict(dict(w), args, eta)
        got = res["edge_status"]
        label = f"{w['strategy_type_id']}/{w['instrument_id']}"[:20]

        if res.get("error"):
            errored += 1
            print(f"{wid[:8]:<10} {label:<20} {persisted:<15} {'ERROR':<15} "
                  f"{'':>6} {'':>10} {'':>10}  {res['error'][:40]}")
            continue
        if got == "discovered":
            deferred += 1
            print(f"{wid[:8]:<10} {label:<20} {persisted:<15} {'defer':<15} "
                  f"{res['oos_trade_count'] or 0:>6} {'':>10} {'':>10}  (insufficient OOS)")
            continue

        ok = got == persisted
        if ok:
            agree += 1
        else:
            disagreements.append((wid, persisted, got, res))
        print(f"{wid[:8]:<10} {label:<20} {persisted:<15} {got:<15} "
              f"{res['oos_trade_count'] or 0:>6} {_fmt(res['oos_expectancy']):>10} "
              f"{_fmt(res['oos_ci_low']):>10}  {'OK' if ok else 'DIFFERS'}")

    decided = agree + len(disagreements)
    print()
    print(f"── #1496 AC1 rescore reproduction: {len(winners)} sampled, {decided} decided, "
          f"{deferred} deferred, {errored} errored ──")
    if decided:
        print(f"  verdict reproduced from a fresh backtest: {agree}/{decided} "
              f"({100.0 * agree / decided:.1f}%)")
    for wid, persisted, got, res in disagreements:
        print(f"  DIFFERS {wid[:8]}: persisted={persisted} recomputed={got} "
              f"n={res['oos_trade_count']} exp={_fmt(res['oos_expectancy'])} "
              f"ci_low={_fmt(res['oos_ci_low'])} — {res.get('reason')}")

    if not decided:
        print("\nFAIL: nothing was decided — the sample proves nothing.")
        return 1
    # A single borderline crossing as bars accrue is expected; a systematic failure is not.
    if agree / decided < 0.9:
        print(f"\nFAIL: only {agree}/{decided} verdicts reproduce — the persisted rescore "
              f"verdicts are NOT reproducible from the trades.")
        return 1
    print(f"\nALL PASSED — the sampled rescore verdicts reproduce from a fresh backtest "
          f"off raw bars, at the bar the batch actually used.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
