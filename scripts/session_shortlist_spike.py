#!/usr/bin/env python3
"""session_shortlist_spike.py — #598 sub-task 1 (DO FIRST): OOS-leak-safe shortlist spike.

EPIC #595 · P1. A cost-saver wants to bucket the full trade set's P&L by entry-hour
to NOMINATE candidate session windows instead of running the full 6x grid backtest.
Two risks (adversarial-review #9):
  (a) bucketing the WHOLE trade set leaks OOS data into selection — selection must use
      ONLY in-sample trades (EntryTime <= discovery_data_end);
  (b) a 24/5 entry-hour heuristic may not predict a WINDOWED strategy's best window.

This spike measures (b) honestly while enforcing (a): on a sample of winners it
compares the CHEAP entry-hour-bucket nomination vs the FULL session-grid nomination
(both on the SAME in-sample slice) and reports the recovery rate. Adopt the cheap
shortlist for P1 ONLY if recovery >= 0.90; otherwise P1 runs the full grid.

READ-ONLY. Writes nothing; scores/ranks/deploys nothing. The pure core
(assert_no_oos_leak / cheap_shortlist_best / full_grid_best / recovery_rate) is
dependency-INJECTED so it unit-tests on a depless Mac py3.9; the driver runs the
engine backtester on dora to produce each winner's in-sample trades.

Usage (on dora):
  engine/.venv/bin/python scripts/session_shortlist_spike.py --limit 8 --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Callable, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))


# --------------------------------------------------------------------------- #
# Pure core — no DB, no pandas, no engine. Dependency-injected. Unit-tested.
# --------------------------------------------------------------------------- #

def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize to naive-UTC. Aware -> convert to UTC then drop tz; naive -> assume
    UTC (matches the DB's tz-naive 'timestamp without time zone' convention). Guards
    the naive-column-vs-aware-datetime TypeError class — winners.discovery_data_end
    is naive while the ET-converted entry times are aware."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def assert_no_oos_leak(entry_times: list, boundary) -> None:
    """Raise if ANY in-sample entry time is strictly after the discovery boundary.

    The shortlist must nominate from in-sample data only; a single post-boundary
    trade means the slice leaked OOS and any 'best window' it mines is suspect.
    Both operands are normalized to naive-UTC first, so a tz-naive boundary (the DB
    column) and tz-aware entry times compare correctly instead of raising TypeError.
    """
    if boundary is None:
        raise ValueError("no discovery boundary -> cannot define an in-sample slice")
    b = _to_naive_utc(boundary)
    bad = [t for t in entry_times if t is not None and _to_naive_utc(t) > b]
    if bad:
        raise AssertionError(
            f"OOS leak: {len(bad)} of {len(entry_times)} trades have EntryTime > boundary {boundary}"
        )


def _mean(xs: list) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def cheap_shortlist_best(
    trades_by_hour: list, hour_window_map: dict, min_trades: int = 1
) -> Optional[str]:
    """CHEAP nomination. trades_by_hour = [(et_hour:int, profit:float)]. For each
    window, mean profit over the coarse SET of ET clock-hours it covers
    (hour_window_map[name] = {hours}). Returns the best-mean window name, or None.

    Coarse on purpose: hour granularity ignores half-hour edges (11:30), the
    no-new-entries cutoff, and the exact wrap — exactly the imprecision the spike
    measures against the full grid.
    """
    best_name, best_mean = None, None
    for name, hours in hour_window_map.items():
        profs = [p for (h, p) in trades_by_hour if h in hours]
        if len(profs) < min_trades:
            continue
        mu = _mean(profs)
        if mu is not None and (best_mean is None or mu > best_mean):
            best_name, best_mean = name, mu
    return best_name


def full_grid_best(
    trades: list, grid_names, session_filter: Callable[[str, datetime], bool], min_trades: int = 1
) -> Optional[str]:
    """FULL nomination. trades = [(et:datetime, profit:float)]. For each window, mean
    profit over the trades the window's session gate admits
    (session_filter(name, et) True; GLOBEX admits all). Returns best-mean name or None.
    """
    best_name, best_mean = None, None
    for name in grid_names:
        profs = [p for (et, p) in trades if session_filter(name, et)]
        if len(profs) < min_trades:
            continue
        mu = _mean(profs)
        if mu is not None and (best_mean is None or mu > best_mean):
            best_name, best_mean = name, mu
    return best_name


def recovery_rate(pairs: list) -> Optional[float]:
    """pairs = [(cheap_best, full_best)]. Fraction where they AGREE among winners that
    produced a full-grid best (full_best not None). None if no usable winner."""
    usable = [(c, f) for (c, f) in pairs if f is not None]
    if not usable:
        return None
    agree = sum(1 for (c, f) in usable if c == f)
    return agree / len(usable)


def decide_verdict(rate, sampled: int, usable: int) -> tuple:
    """Spike verdict from the recovery rate. `usable` is the count of winners with a
    full-grid best (recovery_rate's denominator) — NOT len(pairs), which can include
    winners whose full_best is None and are excluded from the rate. Requiring
    usable >= min_compared keeps a sliver-of-the-sample run from emitting a confident
    ADOPT/RUN verdict (the count the guard checks must be the same population the rate
    is computed over). Returns (verdict, min_compared)."""
    min_compared = max(3, (sampled + 1) // 2) if sampled else 0
    if rate is None or usable < min_compared:
        return "INSUFFICIENT_SAMPLE", min_compared
    if rate >= 0.90:
        return "ADOPT_SHORTLIST", min_compared
    return "RUN_FULL_GRID", min_compared


def et_in_window(et: datetime, start_t, end_t) -> bool:
    """ET time-of-day membership in [start, end), wrap-aware. PURE window check — NO
    day-of-week filter and NO close-cutoff (those belong to the live executor, not the
    nomination). The spike compares coarse-hour vs exact-WINDOW, so `full` must be the
    pure window: using SessionConfig.can_enter here would add a Mon-Fri trading-day
    filter + a 5-min close cutoff the cheap hour path cannot express, biasing
    recovery_rate in a session-correlated way — worst on overnight windows where the
    futures week opens Sunday evening ET (Forge MED-1)."""
    t = et.time()
    if start_t <= end_t:
        return start_t <= t < end_t
    return t >= start_t or t < end_t  # overnight wrap (ASIA)


def covered_hours(start_hour: int, start_min: int, end_hour: int, end_min: int) -> set:
    """Coarse integer-hour set a window [start, end) covers, handling the wrap. An hour
    is 'covered' if any minute of it lies in the window; the trailing hour is included
    only when the window extends past its top (end_min > 0 -> include end_hour)."""
    last = end_hour if end_min > 0 else (end_hour - 1) % 24
    hours = set()
    h = start_hour
    # Walk forward (mod 24) from start_hour to last inclusive.
    for _ in range(24):
        hours.add(h % 24)
        if h % 24 == last % 24:
            break
        h += 1
    return hours


# --------------------------------------------------------------------------- #
# Driver — engine-coupled, runs on dora. Lazy imports so the pure core above
# imports on a depless Mac.
# --------------------------------------------------------------------------- #

def _build_session_helpers():
    """Return (grid_names, hour_window_map, session_filter) from the shared SESSION_GRID
    — the single source of truth for what a window means. BOTH nominators derive from
    SESSION_GRID: cheap = coarse integer-hour coverage, full = exact ET window
    membership (et_in_window). They differ ONLY in time granularity (hour vs minute +
    half-hour edges) — which is exactly the imprecision the spike measures. Neither
    applies the live executor's day-of-week / close-cutoff (Forge MED-1)."""
    from src.live.session import SESSION_GRID, SESSION_GRID_NAMES

    hour_window_map = {}
    for name, window in SESSION_GRID.items():
        if window is None:  # GLOBEX -> all hours (no filter)
            hour_window_map[name] = set(range(24))
        else:
            s, e = window
            hour_window_map[name] = covered_hours(s.hour, s.minute, e.hour, e.minute)

    def session_filter(name: str, et: datetime) -> bool:
        window = SESSION_GRID[name]
        if window is None:  # GLOBEX -> admit all (no filter)
            return True
        return et_in_window(et, window[0], window[1])

    return list(SESSION_GRID_NAMES), hour_window_map, session_filter


def _instrument_config(symbol: str):
    """Backtester config from ApexPhaseSimulator — replicates
    refresh_winner_scores.get_instrument_config so the spike stays standalone."""
    from src.core.apex import ApexPhaseSimulator

    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    try:
        from src.config import SLIPPAGE_TIERS
        eta = SLIPPAGE_TIERS.get("standard", 0.1)
    except Exception:
        # SLIPPAGE_TIERS unavailable -> standard default. Benign for the spike: eta only
        # scales backtest slippage, identically across all windows, so it cannot change
        # WHICH window a winner nominates (the only thing the spike compares).
        eta = 0.1
    return {
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": eta,
    }


def _winner_in_sample_trades(winner: dict):
    """Run the winner's backtest, return its IN-SAMPLE trades as
    (entry_times_et[list[datetime]], trades_by_hour[(hour,profit)], trades[(et,profit)]).
    Self-contained replication of refresh_winner_scores.run_backtest_on_window's core
    (we need the trades_df, which that fn does not return)."""
    import pandas as pd
    from src.data.loader import DataLoader
    from src.strategies import get_strategy
    from src.backtest.vectorized import VectorizedBacktester

    boundary = winner.get("discovery_data_end")
    if boundary is None:
        return None, None, None, "no discovery_data_end"

    symbol = winner["instrument_id"].split(".")[0]
    inst_config = _instrument_config(symbol)
    if not inst_config:
        return None, None, None, f"no instrument config for {symbol}"
    try:
        strategy = get_strategy(winner["strategy_type_id"])
    except ValueError as e:
        return None, None, None, f"strategy not found: {e}"

    params = dict(winner["parameters"] or {})
    params.pop("contract_size", None)
    base_tf = params.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1
    loader = DataLoader()
    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return None, None, None, f"data load: {e}"
    if df_1m is None or df_1m.empty:
        return None, None, None, f"no data for {symbol}"

    try:
        signals = strategy.generate_signals(data, params)
    except Exception as e:
        return None, None, None, f"signal gen: {e}"
    if len(signals) != len(df_1m):
        signals = signals.reindex(df_1m.index, fill_value=False)

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(df_1m, signals,
                           tp_ticks=int(params.get("tp_ticks", 40)),
                           sl_ticks=int(params.get("sl_ticks", 20)))
    except Exception as e:
        return None, None, None, f"backtest: {e}"
    if trades_df is None or trades_df.empty or "EntryTime" not in trades_df.columns:
        return None, None, None, "no trades"

    from src.live.session import ET  # ZoneInfo(America/New_York)

    def to_et(ts):
        ts = pd.Timestamp(ts)
        ts = ts.tz_localize("UTC") if ts.tz is None else ts.tz_convert("UTC")
        return ts.tz_convert("America/New_York").to_pydatetime()

    # IN-SAMPLE slice: EntryTime <= boundary (naive-UTC compare, as edge_validate does).
    bound_ts = pd.Timestamp(boundary)
    if bound_ts.tz is not None:
        bound_ts = bound_ts.tz_convert("UTC").tz_localize(None)
    # IN-SAMPLE mask: keep EntryTime <= discovery_data_end (naive-UTC compare). This is
    # the EXACT-instant variant; edge_validate.split_oos_insample additionally carries a
    # date-granular (whole-boundary-day) branch, so this is slightly STRICTER at a
    # midnight boundary (it excludes boundary-day intraday trades). Conservative for the
    # spike: it can only shrink the in-sample set, never admit an OOS trade into selection.
    et_naive = pd.to_datetime(trades_df["EntryTime"])
    if getattr(et_naive.dt, "tz", None) is not None:
        et_naive = et_naive.dt.tz_convert("UTC").dt.tz_localize(None)
    ins = trades_df[et_naive <= bound_ts]
    if ins.empty:
        return None, None, None, "no in-sample trades"

    entry_times_et, trades_by_hour, trades = [], [], []
    for _, row in ins.iterrows():
        et = to_et(row["EntryTime"])
        entry_times_et.append(et)
        prof = float(row["Profit"])
        trades_by_hour.append((et.hour, prof))
        trades.append((et, prof))
    return entry_times_et, trades_by_hour, trades, None


def main() -> int:
    ap = argparse.ArgumentParser(description="#598 OOS-leak-safe session shortlist spike.")
    ap.add_argument("--limit", type=int, default=8, help="number of winners to sample (default 8)")
    ap.add_argument("--min-trades", type=int, default=5, help="min trades for a window to be nominable")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    from src.database.connection import get_db
    from sqlalchemy import text

    grid_names, hour_window_map, session_filter = _build_session_helpers()

    with get_db() as db:
        winners = [dict(r._mapping) for r in db.execute(text("""
            SELECT id, strategy_type_id, instrument_id, parameters, discovery_data_end
              FROM winners
             WHERE discovery_data_end IS NOT NULL
               AND parameters IS NOT NULL
             ORDER BY edge_validated_at DESC NULLS LAST, validated_at DESC NULLS LAST
             LIMIT :lim
        """), {"lim": args.limit}).fetchall()]

    results = []
    pairs = []
    for w in winners:
        ets, by_hour, trades, err = _winner_in_sample_trades(w)
        if err:
            results.append({"winner": str(w["id"]), "skipped": err})
            continue
        try:
            assert_no_oos_leak(ets, w["discovery_data_end"])
        except AssertionError as e:
            results.append({"winner": str(w["id"]), "skipped": f"OOS-LEAK: {e}"})
            continue
        cheap = cheap_shortlist_best(by_hour, hour_window_map, min_trades=args.min_trades)
        full = full_grid_best(trades, grid_names, session_filter, min_trades=args.min_trades)
        pairs.append((cheap, full))
        results.append({"winner": str(w["id"]), "instrument": w["instrument_id"],
                        "n_trades": len(trades), "cheap_best": cheap, "full_best": full,
                        "agree": (full is not None and cheap == full)})

    rate = recovery_rate(pairs)
    sampled = len(winners)
    compared = len(pairs)                                  # produced trades + a cheap nomination
    usable = sum(1 for (_, f) in pairs if f is not None)   # ALSO have a full-grid best = the rate's denominator
    skipped = sampled - compared
    # A recovery_rate over only a sliver of the USABLE sample is not a confident verdict
    # — a recurring backtest/data error (or many full_best=None winners) could leave the
    # rate computed over too few comparisons while still printing a clean ADOPT/RUN. The
    # guard must count `usable` (the rate's own denominator), not len(pairs) — Forge MED.
    verdict, min_compared = decide_verdict(rate, sampled, usable)
    summary = {
        "winners_sampled": sampled,
        "winners_compared": compared,
        "winners_usable": usable,
        "winners_skipped": skipped,
        "min_compared_for_verdict": min_compared,
        "recovery_rate": rate,
        "adopt_shortlist": (verdict == "ADOPT_SHORTLIST"),
        "verdict": verdict,
    }
    if args.json:
        print(json.dumps({"summary": summary, "results": results}, default=str))
    else:
        print("== #598 session shortlist spike ==")
        for r in results:
            print(f"   {r}")
        print(f"   ---")
        print(f"   recovery_rate={rate}  ({summary['winners_compared']} compared)  -> {summary['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
