#!/usr/bin/env python3
"""
Edge-Validated Engine — OOS backtest re-score (issue #486, PRD §8.1)

The edge-robustness gate of the Forward-Test → Evidence-Based Verification Pipeline.
Re-scores a discovered winner in BACKTEST on out-of-sample data that arrived strictly
AFTER its discovery boundary (`winners.discovery_data_end`); passes (`edge_validated`)
only if the edge demonstrably generalizes — the OOS expectancy confidence interval
excludes zero AND stays within a bound of the discovery-time expectancy, over ≥N OOS
trades, scored with a worst-case (conservative) fill.

Properties (PRD §8.1):
  * Per-WINNER, backtest-only — NO sim seat consumed (fan out freely across all winners).
  * Conservative fill: pessimistic slippage tier (worst-case spread/slippage).
  * Fail-SAFE: a missing / uncomputable / non-finite mark DEFERS (stays 'discovered') —
    it never passes on bad-data bars.
  * Writes per-winner `winners.edge_status` + OOS metrics through a scoped, single-row
    UPDATE (WHERE id=:wid). There is NO trigger on `winners`; the guarded
    promote_live_strategy() function gates per-SEAT live promotion, not per-winner edge.

Verdict polarity:
  * edge_validated  — ≥N OOS trades, CI lower bound > 0, within bound of discovery expectancy.
  * edge_rejected   — ≥N OOS trades but CI includes zero OR below the discovery-expectancy bound.
  * discovered (DEFER) — sub-N OOS trades, OR any missing/uncomputable mark (re-scores later;
                          edge_status is non-terminal).

This engine ships with ZERO live-money behavior change: nothing on a money path reads
edge_status yet, the P0 cross-product invariant defaults OFF (ft_pipeline_config.invariant_enforced
= FALSE), and this script is not wired into any cron in this PR.

NOTE — only stdlib is imported at module top. pandas / numpy / sqlalchemy / src.* are
imported LAZILY inside the functions that need them so the pure decision/CI logic
(`decide_edge_verdict`, `compute_expectancy_ci`) is importable and unit-testable without
the engine venv (and immune to sibling-test sys.modules pollution).

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/edge_validate.py                       # all discovered winners
    python ../scripts/edge_validate.py --winner-id <uuid>    # single winner
    python ../scripts/edge_validate.py --strategy-id 243     # winner behind a live strategy id
    python ../scripts/edge_validate.py --limit 20 --dry-run  # compute, do NOT write
    python ../scripts/edge_validate.py --min-oos-trades 30 --expectancy-bound-frac 0.5
"""

import sys
import os
import argparse
import math
import random
from datetime import datetime
from typing import Optional

# Conservative fill = the worst-case slippage tier. Kept as a literal fallback so the
# decision/CI path never needs src.config (which would drag the engine venv into tests).
# Cross-checked against engine/src/config.py SLIPPAGE_TIERS["pessimistic"] = 0.10 at write time.
CONSERVATIVE_SLIPPAGE_ETA_FALLBACK = 0.10

# Defaults (tunables — PRD §13). Overridable on the CLI.
DEFAULT_MIN_OOS_TRADES = 20          # floor ~20–30 (PRD §8.1)
DEFAULT_CI_CONFIDENCE = 0.95
DEFAULT_CI_BOOTSTRAP = 2000
DEFAULT_EXPECTANCY_BOUND_FRAC = 0.5  # OOS expectancy must be ≥ frac × discovery expectancy
DEFAULT_CI_SEED = 486                # deterministic bootstrap (reproducible verdicts)


# ─────────────────────────────────────────────────────────────────────────────
# Pure logic — no heavy deps, fully unit-testable in isolation.
# ─────────────────────────────────────────────────────────────────────────────
def compute_expectancy_ci(
    profits,
    confidence: float = DEFAULT_CI_CONFIDENCE,
    n_boot: int = DEFAULT_CI_BOOTSTRAP,
    seed: int = DEFAULT_CI_SEED,
):
    """Percentile-bootstrap CI of the per-trade expectancy (mean profit).

    Returns (expectancy, ci_low, n). Returns (None, None, 0) when uncomputable so the
    caller fail-safes. A bootstrap (vs a t-interval) is robust to the heavy-tailed,
    skewed per-trade P&L distributions futures strategies produce.

    Fail-safe inputs: an empty list, or any non-finite (NaN/inf) value, yields
    (None, None, 0) — a missing/uncomputable mark must DEFER, never pass.
    """
    if profits is None:
        return (None, None, 0)
    vals = list(profits)
    n = len(vals)
    if n == 0:
        return (None, None, 0)
    # Any non-finite mark poisons the whole sample → fail-safe (never pass on bad bars).
    for v in vals:
        if v is None or not math.isfinite(v):
            return (None, None, 0)

    mean = sum(vals) / n
    if n == 1:
        # A single OOS trade cannot bound a CI; report a degenerate point CI. The caller's
        # min-trade floor (≥20) defers this anyway — this only keeps the function total.
        return (mean, mean, 1)

    rng = random.Random(seed)
    boot_means = []
    for _ in range(n_boot):
        s = 0.0
        for _ in range(n):
            s += vals[rng.randrange(n)]
        boot_means.append(s / n)
    boot_means.sort()
    alpha = (1.0 - confidence) / 2.0
    lo_idx = int(alpha * n_boot)
    if lo_idx >= n_boot:
        lo_idx = n_boot - 1
    ci_low = boot_means[lo_idx]
    return (mean, ci_low, n)


def decide_edge_verdict(
    oos_expectancy: Optional[float],
    oos_ci_low: Optional[float],
    oos_n: Optional[int],
    insample_expectancy: Optional[float],
    min_oos_trades: int,
    expectancy_bound_frac: float,
):
    """Pure edge verdict. Returns (edge_status, reason). Never raises.

    Order of gates (each falls through to the next only on success):
      1. fail-safe   — any uncomputable/non-finite OOS metric → DEFER ('discovered').
      2. sub-N       — fewer than min_oos_trades OOS trades   → DEFER ('discovered').
      3. CI>0        — CI lower bound must exclude zero        → else 'edge_rejected'.
      4. within-bound— OOS expectancy ≥ frac × discovery exp   → else 'edge_rejected'
                       (only applied when the discovery baseline is positive & finite).
      5. pass        → 'edge_validated'.
    """
    # 1. Fail-safe: uncomputable mark → DEFER, never pass.
    if oos_expectancy is None or oos_ci_low is None or oos_n is None:
        return ("discovered", "defer: OOS metrics uncomputable (missing/NaN mark) — fail-safe, never pass")
    if not (math.isfinite(oos_expectancy) and math.isfinite(oos_ci_low)):
        return ("discovered", "defer: non-finite OOS metric — fail-safe, never pass")

    # 2. Sub-N → DEFER (stay discovered; NOT rejected — more data may arrive).
    if oos_n < min_oos_trades:
        return ("discovered", f"defer: {oos_n} OOS trades < min {min_oos_trades}")

    # 3. CI must exclude zero (lower bound strictly positive).
    if oos_ci_low <= 0:
        return ("edge_rejected", f"reject: OOS expectancy CI includes zero (ci_low={oos_ci_low:.4f} <= 0)")

    # 4. Within a bound of discovery-time expectancy (only when the baseline is positive).
    if (
        insample_expectancy is not None
        and math.isfinite(insample_expectancy)
        and insample_expectancy > 0
    ):
        floor = expectancy_bound_frac * insample_expectancy
        if oos_expectancy < floor:
            return (
                "edge_rejected",
                f"reject: OOS expectancy {oos_expectancy:.4f} < "
                f"{expectancy_bound_frac:.2f}×discovery {insample_expectancy:.4f} (floor {floor:.4f})",
            )

    # 5. Edge generalizes.
    return (
        "edge_validated",
        f"validated: ci_low={oos_ci_low:.4f}>0, n={oos_n}, oos_exp={oos_expectancy:.4f}",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Backtest + DB — heavy deps imported lazily here, not at module top.
# ─────────────────────────────────────────────────────────────────────────────
def _conservative_slippage_eta() -> float:
    """The worst-case slippage tier from config; literal fallback keeps this import-free for tests."""
    try:
        from src.config import SLIPPAGE_TIERS  # type: ignore
        return float(SLIPPAGE_TIERS.get("pessimistic", CONSERVATIVE_SLIPPAGE_ETA_FALLBACK))
    except Exception:
        return CONSERVATIVE_SLIPPAGE_ETA_FALLBACK


def _get_instrument_config(symbol: str, slippage_eta: float) -> Optional[dict]:
    """Backtester instrument config (mirrors refresh_winner_scores.py) with the conservative eta."""
    from src.core.apex import ApexPhaseSimulator  # type: ignore

    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    return {
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": slippage_eta,
    }


def run_full_backtest(strategy_type_id: str, instrument_id: str, params: dict, slippage_eta: float) -> dict:
    """Run ONE full-history backtest with conservative fill.

    Returns {"trades_df": DataFrame} (cols incl. EntryTime, Profit) or {"error": str}.
    Any failure path returns {"error": ...} so the caller fail-safes (DEFER), never passes.
    """
    import pandas as pd  # type: ignore
    from src.data.loader import DataLoader  # type: ignore
    from src.strategies import get_strategy  # type: ignore
    from src.backtest.vectorized import VectorizedBacktester  # type: ignore

    symbol = instrument_id.split(".")[0]
    inst_config = _get_instrument_config(symbol, slippage_eta)
    if not inst_config:
        return {"error": f"No instrument config for {symbol}"}

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": f"Strategy not found: {e}"}

    loader = DataLoader()
    params_copy = dict(params or {})
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load: {e}"}

    if df_1m is None or df_1m.empty:
        return {"error": f"No data for {symbol}"}

    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    if len(signals) != len(df_1m):
        signals = signals.reindex(df_1m.index, fill_value=False)

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks)
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    return {"trades_df": trades_df}


def _coerce_boundary_for_index(boundary, entry_series):
    """Make `boundary` comparable to an EntryTime Series (tz-localize if the series is tz-aware)."""
    import pandas as pd  # type: ignore

    ts = pd.Timestamp(boundary)
    try:
        tz = getattr(entry_series.dt, "tz", None)
    except Exception:
        tz = None
    if tz is not None and ts.tz is None:
        ts = ts.tz_localize(tz)
    elif tz is None and ts.tz is not None:
        ts = ts.tz_localize(None)
    return ts


def split_oos_insample(trades_df, boundary):
    """Split per-trade Profit by EntryTime at the discovery boundary.

    Returns (oos_profits: list[float], insample_profits: list[float], bad_oos_mark: bool).
    OOS = EntryTime STRICTLY AFTER boundary (provable no-overlap, ISC-2). bad_oos_mark is
    True if any OOS trade has a non-finite Profit or a NaT EntryTime → caller DEFERS.
    """
    import pandas as pd  # type: ignore

    if trades_df is None or len(trades_df) == 0:
        return ([], [], False)
    if "EntryTime" not in trades_df.columns or "Profit" not in trades_df.columns:
        # Unexpected shape → treat as uncomputable (fail-safe).
        return ([], [], True)

    df = trades_df.copy()
    entry = pd.to_datetime(df["EntryTime"], errors="coerce")
    bound_ts = _coerce_boundary_for_index(boundary, entry)

    # A NaT entry time means we cannot place the trade relative to the boundary.
    nat_mask = entry.isna()
    oos_mask = (~nat_mask) & (entry > bound_ts)
    insample_mask = (~nat_mask) & (entry <= bound_ts)

    oos_profit = pd.to_numeric(df.loc[oos_mask, "Profit"], errors="coerce")
    insample_profit = pd.to_numeric(df.loc[insample_mask, "Profit"], errors="coerce")

    # Missing/uncomputable mark on the OOS side → fail-safe DEFER.
    bad_oos_mark = bool(oos_mask.any() and (oos_profit.isna().any() or oos_profit.map(lambda x: not math.isfinite(x)).any()))

    oos_profits = [float(x) for x in oos_profit.tolist() if x is not None and math.isfinite(x)]
    insample_profits = [float(x) for x in insample_profit.tolist() if x is not None and math.isfinite(x)]
    return (oos_profits, insample_profits, bad_oos_mark)


def validate_winner(db, winner: dict, args, slippage_eta: float) -> dict:
    """Compute the edge verdict for one winner and (unless dry-run) persist it."""
    wid = str(winner["id"])
    stype = winner["strategy_type_id"]
    instrument = winner["instrument_id"]
    params = winner["parameters"]
    boundary = winner.get("discovery_data_end")

    result = {
        "winner_id": wid, "strategy_type": stype, "instrument": instrument,
        "edge_status": None, "reason": None, "oos_expectancy": None,
        "oos_ci_low": None, "oos_trade_count": None, "error": None,
    }

    # Fail-safe: no discovery boundary → cannot define OOS → DEFER (never pass).
    if boundary is None:
        result.update(edge_status="discovered", oos_trade_count=0,
                      reason="defer: NULL discovery_data_end — cannot define OOS boundary")
        _persist(db, wid, "discovered", None, None, 0, args.dry_run)
        return result

    bt = run_full_backtest(stype, instrument, params, slippage_eta)
    if "error" in bt:
        # Backtest/data failure → DEFER (fail-safe). Record nothing as a pass.
        result.update(edge_status="discovered", oos_trade_count=0,
                      reason=f"defer: {bt['error']}", error=bt["error"])
        _persist(db, wid, "discovered", None, None, 0, args.dry_run)
        return result

    oos_profits, insample_profits, bad_oos_mark = split_oos_insample(bt["trades_df"], boundary)

    if bad_oos_mark:
        result.update(edge_status="discovered", oos_trade_count=len(oos_profits),
                      reason="defer: non-finite / NaT OOS mark — fail-safe, never pass")
        _persist(db, wid, "discovered", None, None, len(oos_profits), args.dry_run)
        return result

    oos_exp, oos_ci_low, oos_n = compute_expectancy_ci(
        oos_profits, confidence=args.ci_confidence, n_boot=args.ci_bootstrap, seed=args.ci_seed
    )
    insample_exp = (sum(insample_profits) / len(insample_profits)) if insample_profits else None

    status, reason = decide_edge_verdict(
        oos_exp, oos_ci_low, oos_n, insample_exp, args.min_oos_trades, args.expectancy_bound_frac
    )

    result.update(edge_status=status, reason=reason, oos_expectancy=oos_exp,
                  oos_ci_low=oos_ci_low, oos_trade_count=oos_n)
    _persist(db, wid, status, oos_exp, oos_ci_low, oos_n, args.dry_run)
    return result


def _persist(db, wid, status, oos_exp, oos_ci_low, oos_n, dry_run: bool):
    """Scoped single-row write of the verdict + OOS metrics. No-op under dry_run.

    edge_validated_at is set ONLY on a pass. Refuses to touch more than the one PK row.
    """
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore

    validated_at = datetime.now().replace(tzinfo=None) if status == "edge_validated" else None
    res = db.execute(text("""
        UPDATE winners SET
            edge_status       = :s,
            edge_validated_at = :va,
            oos_expectancy    = :e,
            oos_ci_low        = :c,
            oos_trade_count   = :n
        WHERE id = :wid
    """), {
        "s": status, "va": validated_at, "e": oos_exp,
        "c": oos_ci_low, "n": oos_n, "wid": wid,
    })
    # Defensive: a PK-scoped UPDATE must touch exactly one row (0 = winner vanished mid-run).
    rc = getattr(res, "rowcount", None)
    if rc is not None and rc not in (0, 1):
        raise RuntimeError(f"edge_validate: scoped UPDATE on winner {wid} touched {rc} rows (expected 1)")


# ─────────────────────────────────────────────────────────────────────────────
# CLI / orchestration
# ─────────────────────────────────────────────────────────────────────────────
def _load_winners(db, args):
    from sqlalchemy import text  # type: ignore

    cols = ["id", "strategy_type_id", "instrument_id", "parameters",
            "created_at", "discovery_data_end", "edge_status", "status",
            "apex_potential_score"]
    sel = ("id, strategy_type_id, instrument_id, parameters, created_at, "
           "discovery_data_end, edge_status, status, apex_potential_score")

    if args.winner_id:
        rows = db.execute(text(f"SELECT {sel} FROM winners WHERE id = :wid"),
                          {"wid": args.winner_id}).fetchall()
    elif args.strategy_id:
        sel_w = ", ".join("w." + c for c in cols)
        rows = db.execute(text(f"""
            SELECT {sel_w}
            FROM winners w JOIN live_strategies ls ON ls.winner_id = w.id
            WHERE ls.id = :sid
        """), {"sid": args.strategy_id}).fetchall()
    else:
        where = "WHERE status != 'archived'"
        if not args.include_all_statuses:
            where += " AND edge_status = 'discovered'"
        rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            {where}
            ORDER BY apex_potential_score DESC NULLS LAST
        """)).fetchall()

    winners = [dict(zip(cols, row)) for row in rows]
    if args.limit:
        winners = winners[: args.limit]
    return winners


def main():
    parser = argparse.ArgumentParser(description="Edge-validated engine — OOS backtest re-score (#486)")
    parser.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    parser.add_argument("--strategy-id", type=int, default=None, help="Single live_strategies.id → its winner")
    parser.add_argument("--limit", type=int, default=None, help="Max winners to process")
    parser.add_argument("--include-all-statuses", action="store_true",
                        help="Re-score winners regardless of current edge_status (default: only 'discovered')")
    parser.add_argument("--min-oos-trades", type=int, default=DEFAULT_MIN_OOS_TRADES)
    parser.add_argument("--ci-confidence", type=float, default=DEFAULT_CI_CONFIDENCE)
    parser.add_argument("--ci-bootstrap", type=int, default=DEFAULT_CI_BOOTSTRAP)
    parser.add_argument("--ci-seed", type=int, default=DEFAULT_CI_SEED)
    parser.add_argument("--expectancy-bound-frac", type=float, default=DEFAULT_EXPECTANCY_BOUND_FRAC)
    parser.add_argument("--dry-run", action="store_true", help="Compute verdicts but do NOT write to the DB")
    args = parser.parse_args()

    slippage_eta = _conservative_slippage_eta()

    print("=" * 80)
    print(f"EDGE-VALIDATED ENGINE (#486) — conservative fill eta={slippage_eta}, "
          f"min_oos_trades={args.min_oos_trades}, ci={args.ci_confidence}, "
          f"bound_frac={args.expectancy_bound_frac}{'  [DRY-RUN]' if args.dry_run else ''}")
    print("=" * 80)

    from src.database.connection import get_db  # type: ignore

    with get_db() as db:
        winners = _load_winners(db, args)
        if not winners:
            print("No winners to process.")
            return

        print(f"Processing {len(winners)} winner(s)...\n")
        counts = {"edge_validated": 0, "edge_rejected": 0, "discovered": 0}
        errors = 0

        for i, w in enumerate(winners, 1):
            wid_short = str(w["id"])[:8]
            try:
                r = validate_winner(db, w, args, slippage_eta)
            except Exception as e:
                print(f"[{i}/{len(winners)}] {wid_short} ERROR: {e}")
                errors += 1
                continue

            counts[r["edge_status"]] = counts.get(r["edge_status"], 0) + 1
            exp = r["oos_expectancy"]
            ci = r["oos_ci_low"]
            exp_s = f"{exp:.3f}" if exp is not None else "—"
            ci_s = f"{ci:.3f}" if ci is not None else "—"
            print(f"[{i}/{len(winners)}] {wid_short} {r['strategy_type']:>12} {r['instrument']:<8} "
                  f"-> {r['edge_status']:<14} n={r['oos_trade_count']} exp={exp_s} ci_low={ci_s}")
            print(f"            {r['reason']}")

        if not args.dry_run:
            db.commit()

        print("\n" + "=" * 80)
        print(f"SUMMARY{'  [DRY-RUN — no writes]' if args.dry_run else ''}")
        print(f"  edge_validated : {counts.get('edge_validated', 0)}")
        print(f"  edge_rejected  : {counts.get('edge_rejected', 0)}")
        print(f"  discovered/defer: {counts.get('discovered', 0)}")
        print(f"  errors         : {errors}")
        print("=" * 80)


if __name__ == "__main__":
    main()
