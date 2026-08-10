#!/usr/bin/env python3
"""#1496 AC2 — decompose the "+235.52 -> -5.28" expectancy move into its two candidate causes.

THE QUESTION THIS ANSWERS
-------------------------
Batch ``rescore-1474-apply`` flipped 4,480 of 4,692 decided verdicts. Between the June
scoring that produced the *prior* verdicts (all rendered 2026-06-10..2026-06-29) and the
2026-08-06 rescore, TWO things changed at once:

  (W) the OOS **window** grew — June cut-off -> 2026-08-06, roughly doubling the trade count;
  (C) the **backtester itself** changed five times (#1331 HTF bucket-close entry, #1388
      session-close mask split, #1390 per-pair trading-day eligibility, #923 holiday dates,
      #834 realistic-fill — the last landing default-OFF and never wired on).

Both produce the same headline symptom, and they demand opposite conclusions:

  * (W) dominant  -> prior and new measure the same quantity over different spans. The
    comparison decomposes, and the collapse is genuine edge decay in Jul/Aug trades.
  * (C) dominant  -> prior and new are NOT the same measurement. The June number was
    produced by a backtester that no longer exists, so "+235.52 -> -5.28" is a re-pricing
    artifact and the *prior* verdicts are the untrustworthy side.

Arguing from correlation cannot separate them. Re-running the backtest can, because the
one thing we can hold fixed is the trade population:

    Take TODAY's backtester. Score each winner. Keep only the OOS trades whose entry date
    falls at or before that winner's own `edge_prior_verdict_at` — i.e. reconstruct the
    EXACT window June scored — and compute the expectancy over it.

    If that reproduces `edge_prior_oos_expectancy`, the backtester is stable and (W) holds.
    If the SAME window re-prices far lower under today's code, (C) holds.

This is a measurement, not an inference: the window is held constant by construction, so
whatever gap remains is attributable to the code.

SCOPE / HONESTY
---------------
* READ-ONLY against the money-path DB (SELECT only; echoes `current_database(),
  inet_server_port()` per the DB-Safety preamble). It writes nothing, ever.
* It reuses edge_validate's OWN `run_full_backtest` / `_split_oos_insample_full` /
  `compute_expectancy_ci` — the production code path, not a reimplementation.
* `edge_prior_oos_n` is compared as a SANITY rail, not an equality: a few trades drift
  because June's data snapshot ended at its own scoring instant, not at midnight.
* This does not re-derive per-trade P&L independently of the engine. It holds the engine
  fixed and varies only the window, which is exactly the comparison AC2 asks for.

USAGE (on ralph-discovery, which has the engine venv + parquet bars):
    cd ~/live/ralph-trades-v3/engine
    .venv/bin/python3 ../scripts/test_edge_validate_1496_window_decomposition.py --limit 12
"""

import argparse
import os
import sys
from datetime import date

# Normally this file sits beside edge_validate.py. EDGE_VALIDATE_DIR lets it be run from a
# scratch path (e.g. /tmp on ralph-discovery) without dirtying the deploy checkout.
sys.path.insert(0, os.environ.get("EDGE_VALIDATE_DIR",
                                  os.path.dirname(os.path.abspath(__file__))))

import edge_validate as ev  # noqa: E402


# A winner is only informative here if June actually scored it and recorded what it saw.
SAMPLE_SQL = """
    SELECT id, strategy_type_id, instrument_id, parameters, discovery_data_end,
           edge_prior_verdict_at, edge_prior_oos_expectancy, edge_prior_oos_n,
           edge_prior_verdict, edge_status, oos_expectancy, oos_trade_count
      FROM winners
     WHERE edge_rescore_batch = :tag
       AND edge_prior_verdict_at IS NOT NULL
       AND edge_prior_oos_expectancy IS NOT NULL
       AND edge_prior_oos_n IS NOT NULL
       AND discovery_data_end IS NOT NULL
     ORDER BY md5(id::text)
     LIMIT :lim
"""


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _fmt(x, nd=2):
    return "n/a" if x is None else f"{x:,.{nd}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="rescore-1474-apply")
    ap.add_argument("--limit", type=int, default=12)
    # Reproduce-the-prior-window threshold: |today_prior_window - recorded_prior| as a
    # fraction of |recorded_prior|. Generous on purpose — we are separating "same number"
    # from "different by an order of magnitude", not chasing the last cent.
    ap.add_argument("--reproduce-tol-frac", type=float, default=0.25)
    args = ap.parse_args()

    from sqlalchemy import text  # type: ignore
    from src.database.connection import get_db  # type: ignore

    with get_db() as db:
        ident = db.execute(text("SELECT current_database(), inet_server_port()")).fetchone()
        print(f"DB-SAFETY: current_database={ident[0]} inet_server_port={ident[1]} (READ-ONLY)")
        rows = db.execute(text(SAMPLE_SQL), {"tag": args.tag, "lim": args.limit}).fetchall()
        cols = ["id", "strategy_type_id", "instrument_id", "parameters", "discovery_data_end",
                "edge_prior_verdict_at", "edge_prior_oos_expectancy", "edge_prior_oos_n",
                "edge_prior_verdict", "edge_status", "oos_expectancy", "oos_trade_count"]
        winners = [dict(zip(cols, r)) for r in rows]

    if not winners:
        print("FAIL: no winners matched the sample query — cannot measure.")
        return 1

    eta = ev._conservative_slippage_eta()
    print(f"\nScoring {len(winners)} winner(s) under TODAY's backtester "
          f"(pessimistic eta={eta}, conservative TP) — production path, not a reimplementation.\n")

    reproduced = 0
    comparable = 0
    scored = 0
    deltas = []

    hdr = (f"{'winner':<10} {'strat/instr':<20} "
           f"{'JUNE n':>7} {'today n':>8} {'JUNE exp':>10} {'today@June':>11} {'today full':>11}  verdict")
    print(hdr)
    print("-" * len(hdr))

    for w in winners:
        wid = str(w["id"])
        boundary = w["discovery_data_end"]
        cutoff = w["edge_prior_verdict_at"]
        cutoff_date = cutoff.date() if hasattr(cutoff, "date") else cutoff

        bt = ev.run_full_backtest(w["strategy_type_id"], w["instrument_id"], w["parameters"],
                                  eta, True)
        if "error" in bt:
            print(f"{wid[:8]:<10} {'-':<20} backtest error: {bt['error']}")
            continue

        try:
            oos_profits, oos_days, _insample, bad_mark, _s, _e = ev._split_oos_insample_full(
                bt["trades_df"], boundary)
        except Exception as exc:  # pragma: no cover - defensive
            print(f"{wid[:8]:<10} {'-':<20} split error: {exc}")
            continue
        if bad_mark or not oos_profits:
            print(f"{wid[:8]:<10} {'-':<20} unusable split (bad_mark={bad_mark}, n={len(oos_profits)})")
            continue

        # Reconstruct June's window: OOS trades entered at or before the prior verdict.
        june_profits = [p for p, d in zip(oos_profits, oos_days)
                        if d and date.fromisoformat(d) <= cutoff_date]

        today_at_june = _mean(june_profits)
        today_full = _mean(oos_profits)
        june_exp = float(w["edge_prior_oos_expectancy"])
        june_n = int(w["edge_prior_oos_n"])

        scored += 1
        label = f"{w['strategy_type_id']}/{w['instrument_id']}"[:20]

        verdict = "no-june-trades"
        if today_at_june is not None:
            denom = abs(june_exp) if abs(june_exp) > 1e-9 else 1.0
            rel = abs(today_at_june - june_exp) / denom
            deltas.append(today_at_june - june_exp)
            if rel <= args.reproduce_tol_frac:
                verdict = "REPRODUCES"
                reproduced += 1
                comparable += 1
            else:
                verdict = f"RE-PRICED ({rel*100:.0f}% off)"

        print(f"{wid[:8]:<10} {label:<20} {june_n:>7} {len(june_profits):>8} "
              f"{_fmt(june_exp):>10} {_fmt(today_at_june):>11} {_fmt(today_full):>11}  {verdict}")

    print()
    if scored == 0:
        print("FAIL: no winner produced a usable OOS split — nothing measured.")
        return 1

    print(f"── #1496 AC2 window decomposition: {scored} winner(s) scored ──")
    print(f"  reproduce June's expectancy on June's own window (±{args.reproduce_tol_frac*100:.0f}%): "
          f"{reproduced}/{scored}")
    if deltas:
        print(f"  mean(today@June − June recorded) = {_fmt(_mean(deltas))} per trade")

    # The discriminator. Neither branch is a test failure — both are findings — but they
    # license opposite conclusions about which side of the comparison to trust.
    frac = reproduced / scored
    print()
    if frac >= 0.7:
        print("VERDICT (W): today's backtester REPRODUCES the June numbers on June's own window.")
        print("  -> prior and new ARE the same measurement over different spans; the comparison")
        print("     decomposes, and the expectancy move is attributable to the added trades.")
    elif frac <= 0.3:
        print("VERDICT (C): the SAME June window RE-PRICES under today's backtester.")
        print("  -> prior and new are NOT the same measurement. '+235.52 -> -5.28' is substantially")
        print("     a re-pricing by the five backtest changes that landed between the two scorings,")
        print("     NOT edge decay — and the PRIOR verdicts are the untrustworthy side, which is")
        print("     the same direction the 912-trade realized-P&L comparison already pointed.")
    else:
        print("VERDICT (MIXED): neither cause dominates the sample; report both and widen the sample.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
