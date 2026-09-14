#!/usr/bin/env python3
"""
Bulk Winner Score Refresh — V4.1.9 Parallel Edition

Refreshes fresh/forward/recent scores for all winners (including archived when
requested) using multiprocessing with instrument-level affinity (each worker owns a set of
instruments, keeping DataLoader hot across winners of the same symbol).

Designed for exclusive execution (daily since #1343, weekly before): expects
the engine to be stopped so all CPU/memory resources are available for the
refresh.

Architecture:
    Main process:
      - Query all winners
      - Group by instrument_id
      - Distribute instruments across workers (bin-packing by winner count)
      - Spawn Pool, dispatch work
      - Collect results, report progress, send Telegram updates

    Worker process:
      - Import engine modules (DataLoader, strategies, backtester)
      - Create own DB session
      - Process assigned instruments sequentially (hot DataLoader cache)
      - For each winner: compute fresh/forward/recent, persist, append history

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/bulk_refresh_winners.py --all --include-archived --workers "$(nproc)" --trigger weekly
    python ../scripts/bulk_refresh_winners.py --live                                    # live only
    python ../scripts/bulk_refresh_winners.py --all --dry-run        # no DB writes
"""

import sys
import os
import argparse
import json
import time
import traceback
import multiprocessing as mp
from datetime import datetime, timedelta
from typing import Optional
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from notify import notify  # noqa: E402

# Tag this process as a background worker so the DataLoader preloads sensibly
os.environ.setdefault("RALPH_BULK_REFRESH", "1")


def _telegram(message: str, disable_notification: bool = False):
    """Send Telegram message. Only main process should call this."""
    notify(
        "bulk_winner_refresh_update",
        "-",
        "DIGEST",
        message,
        source="scripts/bulk_refresh_winners.py",
        parse_mode="HTML",
        timeout=10,
    )


def _recent_history_params(recent) -> dict:
    """Map the trailing-30d compute onto the recent_* history columns (#1343 AC7).

    A missing/failed recent window yields all-NULL rather than zeros: the regime
    views treat NULL as `unmeasured` (no evidence) and 0 trades as `insufficient`.
    Collapsing the two would let a failed backtest read as a real flat month.
    """
    if not recent:
        return {
            "recent_net_profit": None,
            "recent_total_trades": None,
            "recent_max_drawdown": None,
            "recent_win_rate": None,
            "recent_data_days": None,
        }
    return {
        "recent_net_profit": recent.get("net_profit"),
        "recent_total_trades": recent.get("total_trades"),
        "recent_max_drawdown": recent.get("max_drawdown"),
        "recent_win_rate": recent.get("win_rate"),
        "recent_data_days": recent.get("data_days"),
    }


def _persist_recency_only(db, *, wid, now, recent_score, recent, trigger, text_fn) -> None:
    """Recency record for a winner whose FRESH backtest failed (#1343 AC2).

    Deliberately does NOT touch fresh_score / fresh_score_at / fresh_data_end: a
    transient fresh failure must not erase a previously-good fresh score, and AC4
    requires fresh staleness to stay visible rather than be papered over.
    """
    db.execute(text_fn("""
        UPDATE winners SET
            recent_score = :recent_score,
            recent_score_at = :now
        WHERE id = :wid
    """), {"wid": wid, "now": now, "recent_score": recent_score})

    db.execute(text_fn("""
        INSERT INTO winner_score_history (
            winner_id, computed_at, recent_score, trigger_type,
            recent_net_profit, recent_total_trades, recent_max_drawdown,
            recent_win_rate, recent_data_days, notes
        ) VALUES (
            :winner_id, :computed_at, :recent_score, :trigger_type,
            :recent_net_profit, :recent_total_trades, :recent_max_drawdown,
            :recent_win_rate, :recent_data_days, 'recency-only: fresh window failed'
        )
    """), {
        "winner_id": wid,
        "computed_at": now,
        "recent_score": recent_score,
        "trigger_type": trigger,
        **_recent_history_params(recent),
    })


def persist_bulk_winner_refresh(
    db,
    *,
    wid: str,
    now: datetime,
    fresh_score,
    forward_score,
    recent_score,
    fresh: dict,
    trigger: str,
    fresh_trades_payload: dict,
    entry_model: str,
    text_fn,
    recent: dict = None,
) -> None:
    """Persist one bulk refresh, isolating the additive evidence payload write.

    The winners/history writes gate promotion and remain authoritative. The
    ``winner_fresh_trades`` write is Explorer evidence: its failure is observable as
    a timestamp mismatch, but must not poison or roll back the score transaction.

    ``fresh`` may be None (#1343 AC2): a winner whose FRESH backtest failed still
    gets its recency record written, rather than being skipped out of the coverage
    population entirely. In that mode only the recent_* fields are touched -- the
    previously-persisted fresh_* values are LEFT INTACT rather than overwritten with
    NULL, so a transient fresh failure cannot erase a good fresh score.

    ``recent`` carries the trailing-30d metrics. The pre-existing history columns
    (net_profit, total_trades, ...) are FRESH-window figures despite their bare
    names; the 30-day dollars live in recent_* only (#1343).
    """
    if fresh is None:
        _persist_recency_only(
            db, wid=wid, now=now, recent_score=recent_score, recent=recent,
            trigger=trigger, text_fn=text_fn,
        )
        return

    db.execute(text_fn("""
        UPDATE winners SET
            fresh_score = :fresh_score,
            fresh_score_at = :now,
            fresh_data_end = :fresh_data_end,
            fresh_net_profit = :fresh_net_profit,
            fresh_total_trades = :fresh_total_trades,
            fresh_win_rate = :fresh_win_rate,
            fresh_profit_factor = :fresh_profit_factor,
            fresh_max_drawdown = :fresh_max_drawdown,
            forward_score = :forward_score,
            forward_score_at = :now,
            recent_score = :recent_score,
            recent_score_at = :now,
            metrics_entry_model = :entry_model
        WHERE id = :wid
    """), {
        "wid": wid,
        "now": now,
        "fresh_score": fresh_score,
        "fresh_data_end": fresh["data_end"],
        "fresh_net_profit": fresh["net_profit"],
        "fresh_total_trades": fresh["total_trades"],
        "fresh_win_rate": fresh["win_rate"],
        "fresh_profit_factor": min(fresh["profit_factor"], 999.0),
        "fresh_max_drawdown": fresh["max_drawdown"],
        "forward_score": forward_score,
        "recent_score": recent_score,
        "entry_model": entry_model,
    })

    db.execute(text_fn("""
        INSERT INTO winner_score_history (
            winner_id, computed_at, fresh_score, forward_score, recent_score,
            net_profit, total_trades, win_rate, profit_factor, max_drawdown, avg_trade,
            data_start, data_end, data_days, trigger_type,
            recent_net_profit, recent_total_trades, recent_max_drawdown,
            recent_win_rate, recent_data_days
        ) VALUES (
            :winner_id, :computed_at, :fresh_score, :forward_score, :recent_score,
            :net_profit, :total_trades, :win_rate, :profit_factor, :max_drawdown, :avg_trade,
            :data_start, :data_end, :data_days, :trigger_type,
            :recent_net_profit, :recent_total_trades, :recent_max_drawdown,
            :recent_win_rate, :recent_data_days
        )
    """), {
        "winner_id": wid,
        "computed_at": now,
        "fresh_score": fresh_score,
        "forward_score": forward_score,
        "recent_score": recent_score,
        "net_profit": fresh["net_profit"],
        "total_trades": fresh["total_trades"],
        "win_rate": fresh["win_rate"],
        "profit_factor": min(fresh["profit_factor"], 999.0),
        "max_drawdown": fresh["max_drawdown"],
        "avg_trade": fresh["avg_trade"],
        "data_start": fresh["data_start"],
        "data_end": fresh["data_end"],
        "data_days": fresh["data_days"],
        "trigger_type": trigger,
        **_recent_history_params(recent),
    })

    try:
        with db.begin_nested():
            db.execute(text_fn("""
                INSERT INTO winner_fresh_trades (
                    winner_id, computed_at, data_start, data_end, window_days, trades
                ) VALUES (
                    :winner_id, :computed_at, :data_start, :data_end, :window_days,
                    CAST(:trades AS jsonb)
                ) ON CONFLICT (winner_id) DO UPDATE SET
                    computed_at = EXCLUDED.computed_at,
                    data_start = EXCLUDED.data_start,
                    data_end = EXCLUDED.data_end,
                    window_days = EXCLUDED.window_days,
                    trades = EXCLUDED.trades
            """), {
                "winner_id": wid,
                "computed_at": now,
                "data_start": fresh_trades_payload["data_start"],
                "data_end": fresh_trades_payload["data_end"],
                "window_days": fresh_trades_payload["window_days"],
                "trades": json.dumps(fresh_trades_payload["trades"]),
            })
    except Exception as e:
        print(
            f"[bulk] winner_fresh_trades upsert skipped for {wid[:8]} "
            f"(score refresh preserved): {e}",
            flush=True,
        )


# ═══════════════════════════════════════════════════════════════════════════
# Worker process
# ═══════════════════════════════════════════════════════════════════════════

def _worker_process_instruments(args):
    """Process all winners for a set of instruments.

    Runs in a child process. Creates its own DB session and backtest helpers.
    Returns a summary dict.
    """
    worker_id, instruments, winners_by_instrument, admissions, trigger, dry_run = args

    # Import inside worker to avoid fork issues with threading libs
    import pandas as pd
    import numpy as np
    from sqlalchemy import text
    from src.database.connection import get_db, sync_engine, async_engine
    from src.data.loader import DataLoader
    from src.strategies import get_strategy
    from src.backtest.vectorized import VectorizedBacktester
    from src.backtest.execution_profile import build_instrument_backtest_config
    from src.backtest.session_entry_model import (
        ENTRY_MODEL_CALENDAR_DAY,
        ENTRY_MODEL_TRADING_DAY,
        entry_model_to_trading_day_entries,
        resolve_entry_model,
    )
    from src.backtest.signal_align import align_signals_to_1m
    from src.core.apex import ApexPhaseSimulator
    from refresh_winner_scores import build_fresh_trades_payload

    # CRITICAL: dispose of the engine inherited from parent fork.
    # SQLAlchemy connection pools are NOT safe to share across forked processes.
    # Workers that inherit a pool will see "SSL decryption failed" errors because
    # both parent and child use the same TCP socket concurrently. dispose() here
    # forces each worker to create its own fresh connections on first use.
    try:
        sync_engine.dispose()
    except Exception:
        pass
    try:
        # async_engine.dispose() is async; skip — we only use sync in workers
        pass
    except Exception:
        pass

    try:
        from src.config import SLIPPAGE_TIERS
        SLIPPAGE_ETA_STD = SLIPPAGE_TIERS.get("standard", 0.1)
    except Exception:
        SLIPPAGE_ETA_STD = 0.1

    def _get_instrument_config(symbol: str):
        base = symbol.split(".")[0]
        apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
        if not apex_cfg:
            return None
        return build_instrument_backtest_config(
            base,
            apex_cfg,
            slippage_eta=SLIPPAGE_ETA_STD,
            historical_replay=False,
            fill_profile="baseline",
        )

    def _compute_score(net_profit, max_drawdown, total_trades):
        if total_trades < 10:
            return None  # Return None instead of 0 so dashboard shows "—"
        if max_drawdown <= 0:
            return 100.0 if net_profit > 0 else 0.0
        ratio = net_profit / max_drawdown
        return float(max(0.0, min(100.0, ratio * 20)))

    def _make_ts(dt, idx):
        ts = pd.Timestamp(dt)
        if hasattr(idx, "tz") and idx.tz is not None and ts.tz is None:
            ts = ts.tz_localize(idx.tz)
        return ts

    loader = DataLoader()

    # Warmup: preload data for all assigned instruments ONCE
    # Subsequent loads hit the in-memory cache
    preloaded = {}
    for instrument_id in instruments:
        symbol = instrument_id.split(".")[0]
        try:
            df = loader.get_data(symbol)
            if df is not None and not df.empty:
                preloaded[instrument_id] = symbol
        except Exception as e:
            print(f"[worker {worker_id}] preload failed {symbol}: {e}", flush=True)

    summary = {
        "worker_id": worker_id,
        "instruments": list(instruments),
        "processed": 0,
        "errors": 0,
        "skipped": 0,
        "degraded": [],  # winners where fresh < 50% of original
        "critical": [],  # winners where fresh < 30
        "entry_model_refreshed": {
            ENTRY_MODEL_CALENDAR_DAY: 0,
            ENTRY_MODEL_TRADING_DAY: 0,
        },
        "total_time": 0.0,
    }

    t_worker_start = time.time()

    with get_db() as db:
        for instrument_id in instruments:
            if instrument_id not in preloaded:
                continue
            winners = winners_by_instrument.get(instrument_id, [])
            symbol = instrument_id.split(".")[0]
            inst_config = _get_instrument_config(symbol)
            if not inst_config:
                print(f"[worker {worker_id}] no config for {symbol}, skipping {len(winners)} winners", flush=True)
                summary["skipped"] += len(winners)
                continue

            t_inst_start = time.time()
            for w in winners:
                # #617 fix-2: every per-winner step is wrapped so a deterministic crash on
                # ONE winner is error-deferred (errors += 1; continue) inside the worker and
                # never re-raised out of mp.Pool.map (main() wraps pool.map in nothing, so an
                # escaping exception would abort the WHOLE refresh run). Setup guard covers the
                # row dict-access + dict(params) + strategy load.
                try:
                    wid = str(w["id"])
                    stype = w["strategy_type_id"]
                    params = w["parameters"]
                    created_at = w["created_at"]
                    old_score = float(w.get("apex_potential_score") or 0)
                    strategy = get_strategy(stype)
                    params_copy = dict(params)
                    params_copy.pop("contract_size", None)
                except Exception as e:
                    summary["errors"] += 1
                    print(f"[worker {worker_id}] winner setup error: {e}", flush=True)
                    continue

                base_tf = params_copy.get("base_timeframe", "1m")
                is_mtf = (
                    hasattr(strategy, "required_timeframes")
                    and len(strategy.required_timeframes) > 1
                )

                # Load data (hot cache from preload)
                try:
                    if is_mtf or base_tf != "1m":
                        tfs = list(
                            set(
                                (strategy.required_timeframes if is_mtf else [base_tf])
                                + ["1m"]
                            )
                        )
                        data = loader.get_multi_timeframe_data(symbol, tfs)
                        df_1m = data.get("1m", pd.DataFrame())
                    else:
                        df_1m = loader.get_data(symbol)
                        data = df_1m
                except Exception as e:
                    summary["errors"] += 1
                    continue

                if df_1m is None or df_1m.empty:
                    summary["errors"] += 1
                    continue

                # #617 fix-2: resolving the model, building the per-winner config,
                # VectorizedBacktester(), and tp/sl coercion are error-deferred so one
                # winner cannot abort the pool. Do not fall back after a resolve failure:
                # a guessed model would create a mixed baseline.
                try:
                    entry_model = resolve_entry_model(
                        instrument_id.split(".")[0].upper(), stype, admissions
                    )
                    winner_inst_config = dict(
                        inst_config,
                        trading_day_entries=entry_model_to_trading_day_entries(entry_model),
                    )
                    bt = VectorizedBacktester(winner_inst_config)
                    tp_ticks = int(params.get("tp_ticks", 40))
                    sl_ticks = int(params.get("sl_ticks", 20))
                except Exception as e:
                    summary["errors"] += 1
                    print(f"[worker {worker_id}] setup error {wid[:8]}: {e}", flush=True)
                    continue

                # Helper to run one window
                def _run_window(start=None, end=None, return_trades=False):
                    if start is None and end is None:
                        data_win = data
                        df_win = df_1m
                    else:
                        if isinstance(data, dict):
                            data_win = {}
                            for tf, d in data.items():
                                mask = pd.Series(True, index=d.index)
                                if start is not None:
                                    mask &= d.index >= _make_ts(start, d.index)
                                if end is not None:
                                    mask &= d.index <= _make_ts(end, d.index)
                                data_win[tf] = d.loc[mask]
                            df_win = data_win.get("1m", pd.DataFrame())
                        else:
                            mask = pd.Series(True, index=df_1m.index)
                            if start is not None:
                                mask &= df_1m.index >= _make_ts(start, df_1m.index)
                            if end is not None:
                                mask &= df_1m.index <= _make_ts(end, df_1m.index)
                            df_win = df_1m.loc[mask]
                            data_win = df_win

                    if df_win is None or df_win.empty:
                        return None

                    try:
                        signals = strategy.generate_signals(data_win, params_copy)
                    except Exception:
                        return None

                    signals, entry_offset_bars = align_signals_to_1m(
                        signals, df_win.index, base_timeframe=base_tf
                    )

                    try:
                        trades_df = bt.run(
                            df_win, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
                            entry_offset_bars=entry_offset_bars,
                        )
                    except Exception:
                        return None

                    if trades_df is None or trades_df.empty:
                        result = {
                            "total_trades": 0,
                            "net_profit": 0.0,
                            "win_rate": 0.0,
                            "profit_factor": 0.0,
                            "max_drawdown": 0.0,
                            "avg_trade": 0.0,
                            "data_start": df_win.index[0],
                            "data_end": df_win.index[-1],
                            "data_days": (df_win.index[-1] - df_win.index[0]).days,
                        }
                        if return_trades:
                            result["trades_df"] = trades_df
                        return result

                    wins_mask = trades_df["Profit"] > 0
                    losses_mask = trades_df["Profit"] < 0
                    wins_sum = float(trades_df.loc[wins_mask, "Profit"].sum())
                    losses_sum = float(abs(trades_df.loc[losses_mask, "Profit"].sum()))
                    net = float(trades_df["Profit"].sum())
                    total = len(trades_df)

                    cumsum = trades_df["Profit"].cumsum()
                    dd = float((cumsum.cummax() - cumsum).max()) if not cumsum.empty else 0.0

                    result = {
                        "total_trades": total,
                        "net_profit": net,
                        "win_rate": float(wins_mask.mean()),
                        "profit_factor": (wins_sum / losses_sum) if losses_sum > 0 else 999.0,
                        "max_drawdown": dd,
                        "avg_trade": net / total if total > 0 else 0.0,
                        "data_start": df_win.index[0],
                        "data_end": df_win.index[-1],
                        "data_days": (df_win.index[-1] - df_win.index[0]).days,
                    }
                    if return_trades:
                        result["trades_df"] = trades_df
                    return result

                # 1. FRESH — all data. #617 fix-2: guard the call + metric read — _run_window's
                # metric-extraction tail (trades_df["Profit"], cumsum, df_win.index[...]) runs
                # AFTER its two inner try/excepts, so a malformed trades_df would otherwise raise
                # out of the worker and abort the whole pool.map run. (forward/recent below are
                # already wrapped; this closes the fresh call site.)
                # #1343 AC2: FRESH is NO LONGER A HARD GATE on the recency record.
                # It used to `continue`, which skipped the winner out of its recency
                # coverage entirely (~306 winners measured on the 2026-07-29 sweep) --
                # exactly the population #1343 AC1 must cover. A fresh failure now
                # degrades to a recency-only write further down instead of a skip.
                fresh = None
                fresh_score = None
                try:
                    fresh = _run_window(return_trades=True)
                    fresh_score = (
                        None if fresh is None
                        else _compute_score(
                            fresh["net_profit"], fresh["max_drawdown"], fresh["total_trades"]
                        )
                    )
                except Exception as e:
                    fresh = None
                    print(f"[worker {worker_id}] fresh compute error {wid[:8]}: {e}", flush=True)
                if fresh is None:
                    summary["errors"] += 1

                # 2. FORWARD — from discovery date. Skipped when FRESH failed: the
                # forward window shares the fresh window's data path, so it is
                # near-certain to fail too and only costs wall clock.
                forward_score = None
                if fresh is not None:
                    try:
                        forward = _run_window(start=created_at)
                        if forward is not None:
                            forward_score = _compute_score(
                                forward["net_profit"], forward["max_drawdown"], forward["total_trades"]
                            )
                    except Exception:
                        pass

                # One timestamp owns fresh/recent score rows and their evidence payload.
                now = datetime.now().replace(tzinfo=None)

                # 3. RECENT — last 30 days
                recent_score = None
                recent = None
                try:
                    recent_start = now - timedelta(days=30)
                    recent = _run_window(start=recent_start, return_trades=True)
                    if recent is not None:
                        recent_score = _compute_score(
                            recent["net_profit"], recent["max_drawdown"], recent["total_trades"]
                        )
                except Exception:
                    pass

                fresh_trades_payload = None
                if fresh is not None:
                    fresh_trades_payload = build_fresh_trades_payload(
                        recent.get("trades_df") if recent is not None else None,
                        fresh["data_end"], window_end=now,
                        window_days=30
                    )

                # Persist
                if not dry_run:
                    try:
                        persist_bulk_winner_refresh(
                            db,
                            wid=wid,
                            now=now,
                            fresh_score=fresh_score,
                            forward_score=forward_score,
                            recent_score=recent_score,
                            fresh=fresh,
                            trigger=trigger,
                            fresh_trades_payload=fresh_trades_payload,
                            entry_model=entry_model,
                            text_fn=text,
                            recent=recent,
                        )
                        # Commit per-winner so the connection returns to `idle`
                        # (NOT `idle in transaction`) during the next winner's
                        # backtest. Batching commits across backtests is what left
                        # the session `idle in transaction` for minutes, holding
                        # locks that pile-block live-table DDL (#533/#531). A
                        # backtest is seconds, so the per-winner round-trip is noise.
                        db.commit()
                    except Exception as e:
                        summary["errors"] += 1
                        print(f"[worker {worker_id}] DB error {wid[:8]}: {e}", flush=True)
                        try:
                            db.rollback()
                        except Exception:
                            pass
                        continue

                summary["processed"] += 1
                if fresh is not None:
                    summary["entry_model_refreshed"][entry_model] += 1

                # Track degradation
                if old_score > 0 and fresh_score is not None:
                    ratio = fresh_score / old_score
                    if ratio < 0.5:
                        summary["degraded"].append({
                            "id": wid,
                            "strategy": stype,
                            "instrument": instrument_id,
                            "old": old_score,
                            "fresh": fresh_score,
                        })
                if fresh_score is not None and fresh_score < 30:
                    summary["critical"].append({
                        "id": wid,
                        "strategy": stype,
                        "instrument": instrument_id,
                        "old": old_score,
                        "fresh": fresh_score,
                    })

            t_inst_end = time.time()
            print(
                f"[worker {worker_id}] {instrument_id}: "
                f"{len(winners)} winners in {t_inst_end - t_inst_start:.0f}s",
                flush=True,
            )

        # No final batch commit: every winner is committed in-loop above, so nothing
        # is pending here (and get_db()'s own exit-commit is a no-op). A swallowing
        # final commit would only hide a failure on work that can no longer exist.
        # (Forge LOW-3 / silent-failure-hunter LOW-1, #533)

    summary["total_time"] = time.time() - t_worker_start
    return summary


# ═══════════════════════════════════════════════════════════════════════════
# Main process
# ═══════════════════════════════════════════════════════════════════════════

def _bin_pack_instruments(winners_by_instrument: dict, n_workers: int):
    """Distribute instruments across workers to balance total winner count.

    Uses longest-processing-time (LPT) scheduling: sort instruments by winner
    count desc, assign each to the worker with the smallest current load.
    """
    items = sorted(
        winners_by_instrument.items(),
        key=lambda x: len(x[1]),
        reverse=True,
    )

    workers = [{"instruments": [], "count": 0} for _ in range(n_workers)]
    for instrument, winners in items:
        # Assign to worker with smallest count
        target = min(workers, key=lambda w: w["count"])
        target["instruments"].append(instrument)
        target["count"] += len(winners)

    return workers


def main():
    parser = argparse.ArgumentParser(description="Bulk winner score refresh (parallel)")
    parser.add_argument("--all", action="store_true", help="Refresh ALL winners (non-archived by default)")
    parser.add_argument(
        "--include-archived", action="store_true",
        help="With --all, include archived winners in the refresh population",
    )
    parser.add_argument("--live", action="store_true", help="Refresh only live-enabled winners")
    parser.add_argument("--workers", type=int, default=None,
                        help="Number of parallel workers (default: cpu_count - 2)")
    parser.add_argument("--trigger", type=str, default="weekly",
                        choices=["weekly", "manual", "post_backfill", "pre_enable"])
    parser.add_argument("--limit", type=int, default=None, help="Max winners (for testing)")
    parser.add_argument("--dry-run", action="store_true", help="No DB writes")
    parser.add_argument("--no-telegram", action="store_true", help="Skip Telegram")
    parser.add_argument(
        "--instruments", type=str, default=None,
        help="Comma-separated instrument roots to refresh (for example ES,NQ)",
    )
    parser.add_argument(
        "--stale-first", action="store_true",
        help="Process oldest recent_score_at values first",
    )
    parser.add_argument(
        "--stale-days", type=int, default=1,
        help="Only refresh winners whose recent_score_at is older than N days or is missing "
             "(default: 1). Use 0 to force refresh everything (bypass stale filter).",
    )
    args = parser.parse_args()

    if not args.all and not args.live:
        print("ERROR: must specify --all or --live")
        sys.exit(1)

    instruments = None
    if args.instruments is not None:
        instruments = [symbol.strip() for symbol in args.instruments.split(",") if symbol.strip()]
        if not instruments:
            parser.error("--instruments must contain at least one instrument root")

    n_workers = args.workers or max(1, mp.cpu_count() - 2)

    print("=" * 80)
    print(f"BULK WINNER REFRESH — trigger={args.trigger} workers={n_workers} dry_run={args.dry_run}")
    print("=" * 80)

    t_start = time.time()

    # Load winners and pair admissions once in the parent before workers fork.
    from src.database.connection import get_db
    from src.backtest.session_entry_model import (
        ENTRY_MODEL_CALENDAR_DAY,
        ENTRY_MODEL_TRADING_DAY,
        load_admissions,
    )
    from sqlalchemy import text

    # V4.1.10: Stale-only filter guarantees RECENCY coverage. Discovery stamps
    # fresh_score_at=created_at, but a newly discovered winner has recent_score_at
    # NULL and must be included even when it was discovered within the stale window.
    stale_clause = ""
    if args.stale_days > 0:
        stale_clause = (
            " AND (w.recent_score_at IS NULL "
            f"OR w.recent_score_at < NOW() - INTERVAL '{int(args.stale_days)} days')"
        )

    instrument_clause = ""
    query_params = {}
    if instruments is not None:
        instrument_clause = " AND split_part(w.instrument_id, '.', 1) = ANY(:instruments)"
        query_params["instruments"] = instruments
    # Use the same recency timestamp for stale ordering as the coverage gate.
    order_by = (
        "w.recent_score_at ASC NULLS FIRST"
        if args.stale_first else "w.apex_potential_score DESC NULLS LAST"
    )

    with get_db() as db:
        admissions = load_admissions(db)
        if args.live:
            query = text(f"""
                SELECT DISTINCT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                                w.apex_potential_score, w.created_at
                FROM winners w
                JOIN live_strategies ls ON ls.winner_id = w.id
                WHERE ls.is_enabled = true AND w.status != 'archived'
                {stale_clause}{instrument_clause}
                ORDER BY {order_by}
            """)
        else:
            # Keep the bare-column variant for the unaliased SELECT fields.
            stale_clause_bare = stale_clause.replace("w.recent_score_at", "recent_score_at")
            archived_clause = "" if args.include_archived else " AND status != 'archived'"
            query = text(f"""
                SELECT id, strategy_type_id, instrument_id, parameters,
                       apex_potential_score, created_at
                FROM winners w
                WHERE TRUE{archived_clause}
                {stale_clause_bare}{instrument_clause}
                ORDER BY {order_by}
            """)

        rows = db.execute(query, query_params).fetchall()
        cols = ["id", "strategy_type_id", "instrument_id", "parameters",
                "apex_potential_score", "created_at"]
        all_winners = [dict(zip(cols, row)) for row in rows]

    if args.limit:
        all_winners = all_winners[:args.limit]

    # Key the message on the branch that actually built the query: the --live
    # branch always hard-filters archived regardless of --include-archived.
    population_choice = (
        "archived included" if not args.live and args.include_archived else "non-archived only"
    )
    print(f"Loaded {len(all_winners)} winners ({population_choice})")

    # Group by instrument
    by_instrument = defaultdict(list)
    for w in all_winners:
        by_instrument[w["instrument_id"]].append(w)

    print(f"Grouped into {len(by_instrument)} instruments")
    for instrument in sorted(by_instrument.keys(), key=lambda k: -len(by_instrument[k]))[:10]:
        print(f"  {instrument}: {len(by_instrument[instrument])} winners")
    if len(by_instrument) > 10:
        print(f"  ... + {len(by_instrument) - 10} more instruments")

    # Bin-pack instruments into workers
    worker_assignments = _bin_pack_instruments(dict(by_instrument), n_workers)
    print(f"\nWorker assignments:")
    for i, wkr in enumerate(worker_assignments):
        if wkr["count"] > 0:
            print(f"  worker {i}: {len(wkr['instruments'])} instruments, {wkr['count']} winners")

    # Prepare tasks
    # Use a dict-of-dicts for winners_by_instrument since it will be pickled
    winners_by_instrument_dict = {k: v for k, v in by_instrument.items()}
    tasks = []
    for i, wkr in enumerate(worker_assignments):
        if wkr["count"] == 0:
            continue
        task_winners = {inst: winners_by_instrument_dict[inst] for inst in wkr["instruments"]}
        tasks.append((
            i, wkr["instruments"], task_winners, admissions, args.trigger, args.dry_run
        ))

    if not args.no_telegram:
        stale_note = (
            f"Stale filter: &gt;{args.stale_days}d" if args.stale_days > 0 else "Stale filter: off (forced full)"
        )
        _telegram(
            f"<b>🔄 Bulk Winner Refresh Started</b>\n"
            f"Winners: {len(all_winners)}\n"
            f"Instruments: {len(by_instrument)}\n"
            f"Workers: {n_workers}\n"
            f"Trigger: {args.trigger}\n"
            f"{stale_note}",
            disable_notification=True,
        )

    # Spawn pool
    #
    # #614 fork-pool hardening mapping (this scorer uses a DIFFERENT parallel architecture
    # than edge_validate / execution_verify / session_grid_score, so the two LOWs map as):
    #   • Fix 1 (null the executor after a break → later chunks serial) is N/A: there is no
    #     ProcessPoolExecutor and no chunk loop here — a single `pool.map` dispatches one task
    #     per worker (instrument-affinity bin-packing), so there is no dead executor to reuse
    #     across later chunks.
    #   • Fix 2 (error-defer a deterministic per-winner crash, never propagate it): main()
    #     wraps `pool.map` in NOTHING, so any exception escaping a worker re-raises in the
    #     parent and aborts the WHOLE refresh run. So _worker_process_instruments now wraps
    #     EVERY per-winner step — row dict-access, strategy load, data load, backtester
    #     construction + tp/sl coercion, each backtest window (fresh/forward/recent incl. the
    #     metric-extraction tail), and persist/commit — in try/except → `errors += 1; continue`.
    #     A single winner's deterministic crash is error-deferred inside the worker; the run
    #     keeps going. (#617 closed the unguarded fresh/setup surfaces #614/#616 left; locked by
    #     test_bulk_worker_error_defers_per_winner_not_propagates.)
    #
    # #618 (fail-closed: error-defer gap items instead of inline-recompute-in-parent) is N/A
    # here for the SAME architectural reason: there is no inline-recompute-in-parent to remove.
    # The other four scorers recompute a pool-break's unfilled gap items in the parent (the
    # #618 risk); this scorer does NOT — `pool.map` returns per-worker summaries and the
    # per-winner try/except inside the worker (above) is the error-defer path. A whole-worker
    # native death under `pool.map` is a distinct concern (the map call would raise) outside
    # #618's "no inline-recompute" scope; not reworked here.
    print(f"\nSpawning {len(tasks)} workers...")
    sys.stdout.flush()

    with mp.get_context("fork").Pool(processes=len(tasks)) as pool:
        results = pool.map(_worker_process_instruments, tasks)

    # Aggregate
    total_processed = sum(r["processed"] for r in results)
    total_errors = sum(r["errors"] for r in results)
    total_skipped = sum(r["skipped"] for r in results)
    entry_model_refreshed = {
        ENTRY_MODEL_CALENDAR_DAY: sum(
            r["entry_model_refreshed"][ENTRY_MODEL_CALENDAR_DAY] for r in results
        ),
        ENTRY_MODEL_TRADING_DAY: sum(
            r["entry_model_refreshed"][ENTRY_MODEL_TRADING_DAY] for r in results
        ),
    }
    all_degraded = []
    all_critical = []
    for r in results:
        all_degraded.extend(r["degraded"])
        all_critical.extend(r["critical"])

    elapsed = time.time() - t_start

    print(f"\n{'=' * 80}")
    print(f"SUMMARY")
    print(f"{'=' * 80}")
    print(f"  Total winners:    {len(all_winners)}")
    print(f"  Processed:        {total_processed}")
    print(f"  Errors:           {total_errors}")
    print(f"  Skipped:          {total_skipped}")
    print(f"  Degraded (<50%):  {len(all_degraded)}")
    print(f"  Critical (<30):   {len(all_critical)}")
    print(f"  Elapsed:          {elapsed/60:.1f} min")
    print(f"  Avg per winner:   {elapsed/max(total_processed,1):.1f}s")
    print(
        "ENTRY_MODEL_REFRESH "
        f"{ENTRY_MODEL_CALENDAR_DAY}={entry_model_refreshed[ENTRY_MODEL_CALENDAR_DAY]} "
        f"{ENTRY_MODEL_TRADING_DAY}={entry_model_refreshed[ENTRY_MODEL_TRADING_DAY]}"
    )

    # Check which critical winners are LIVE
    live_critical = []
    if all_critical and not args.dry_run:
        critical_ids = [c["id"] for c in all_critical]
        with get_db() as db:
            rows = db.execute(text("""
                SELECT ls.id, w.id::text, w.strategy_type_id, w.instrument_id,
                       w.apex_potential_score, w.fresh_score, sa.name
                FROM live_strategies ls
                JOIN winners w ON ls.winner_id = w.id
                JOIN sim_accounts sa ON ls.sim_account_id = sa.id
                WHERE ls.is_enabled = true
                  AND w.id = ANY(CAST(:ids AS uuid[]))
            """), {"ids": critical_ids}).fetchall()
            for row in rows:
                live_critical.append({
                    "live_id": row[0],
                    "winner_id": row[1],
                    "strategy": row[2],
                    "instrument": row[3],
                    "old": float(row[4] or 0),
                    "fresh": float(row[5] or 0),
                    "account": row[6],
                })

    if live_critical:
        print(f"\n{'─' * 60}")
        print(f"⚠ CRITICAL LIVE STRATEGIES (consider disabling):")
        for c in live_critical:
            print(f"  live_id={c['live_id']} {c['strategy']} {c['instrument']} ({c['account']}): "
                  f"{c['old']:.0f} -> {c['fresh']:.0f}")

    # Telegram summary
    if not args.no_telegram:
        lines = [
            f"<b>✅ Bulk Winner Refresh Complete</b>",
            f"Processed: {total_processed}/{len(all_winners)}  Errors: {total_errors}",
            f"Degraded: {len(all_degraded)}  Critical: {len(all_critical)}",
            f"Elapsed: {elapsed/60:.1f} min",
        ]
        if live_critical:
            lines.append("")
            lines.append("<b>⚠ Critical Live Strategies:</b>")
            for c in live_critical[:10]:
                lines.append(
                    f"• #{c['live_id']} {c['strategy']} {c['instrument']} "
                    f"({c['account']}): {c['old']:.0f}→{c['fresh']:.0f}"
                )
        _telegram("\n".join(lines), disable_notification=(len(live_critical) == 0))

    # Exit code
    sys.exit(0 if total_errors < total_processed * 0.1 else 1)


if __name__ == "__main__":
    main()
