#!/usr/bin/env python3
"""
Weekly Winner Score Refresh — V4.1.9

Computes three scores for each active winner on current data:
  fresh_score   — All available data (original + post-discovery)
  forward_score — Out-of-sample data only (from winner.created_at forward)
  recent_score  — Last 30 days only (regime sensitivity)

Stores scores + raw metrics in winners table and appends to winner_score_history
for trajectory analysis.

Runs weekly via ralph-winner-refresh.timer (Monday 11:00 UTC, after Sunday IBKR
backfill). Also runnable manually.

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/refresh_winner_scores.py                  # All active winners
    python ../scripts/refresh_winner_scores.py --live           # Only live-enabled
    python ../scripts/refresh_winner_scores.py --strategy-id 14 # Single winner (by live strategy id)
    python ../scripts/refresh_winner_scores.py --trigger manual --no-telegram
"""

import sys
import os
import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool

# Worker-pool start method = "fork" by design (PRD §4.4): the parent pre-loads each
# instrument's 1m bars ONCE into DataLoader._global_cache (a class-level dict) and
# then forks, so workers INHERIT the populated cache copy-on-write and get cache
# HITS — they never load a parquet. This is what makes --workers>1 viable: the
# 2026-06-09 hang (4% CPU, 0 scored, under BOTH fork and spawn) was 8 workers each
# loading the same multi-hundred-MB stitched parquets concurrently, NOT a fork
# deadlock. spawn cannot inherit the cache (fresh process memory), so it would
# re-load per worker and re-hang — fork + preload is the correct fit. Fork safety:
# main() disposes the SQLAlchemy pool (sync_engine.dispose()) and does no threaded
# work before forking, so no held lock / open fd is inherited. Module-level so the
# determinism test can pin it (determinism is a property of the pure compute fn).
_MP_START_METHOD = "fork"
from datetime import datetime, timedelta, date
from functools import partial
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from notify import notify

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.database.connection import get_db, sync_engine
from src.data.loader import DataLoader
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.signal_align import align_signals_to_1m
from src.backtest.execution_profile import build_instrument_backtest_config
from src.core.apex import ApexPhaseSimulator
from src.live.session import get_session_config

# Telegram
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# Degradation thresholds
DEGRADATION_RATIO_ALERT = 0.5   # fresh_score < 50% of apex_potential_score
LIVE_MIN_SCORE = 30.0           # minimum acceptable fresh_score for live strategies
# #618: a high SYSTEMIC error-defer fraction (worker death / pool break, NOT benign no-data)
# means a fork-pool break mass-deferred winners — surface it loudly so a green run can't mask a
# systemic break that gates live promotion. Mirrors the sibling scorers' threshold.
ERROR_DEFER_ALARM_FRACTION = 0.25

# #1161 — winner-refresh must not overwrite a live score with a stale-bar artifact.
# A FRESH backtest whose last bar ends more than this many days behind the refresh
# timestamp ran on prior-session / truncated data (a broken IBKR daily backfill).
# On 2026-07-20 stale bars scored 124 live strategies cleanly 100->0 (compute_proxy_score
# returns 0.0 when total_trades < 10), dropping them below LIVE_MIN_SCORE into critical_live.
STALE_BARS_MAX_AGE_DAYS = float(os.environ.get("WINNER_REFRESH_STALE_BARS_MAX_AGE_DAYS", "4"))
# Notify when at least this many winners were skipped on stale bars, even if nothing else fired.
STALE_BARS_NOTIFY_MIN = int(os.environ.get("WINNER_REFRESH_STALE_BARS_NOTIFY_MIN", "10"))


def bars_are_stale(fresh_data_end, run_ts):
    """#1161: return (is_stale, age_days) for the FRESH backtest's last bar vs the refresh
    timestamp. A missing data_end -> (False, 0.0): that is a real no-data error handled by the
    existing 'error' path, not a stale-input skip. Tz-robust (naive frames treated as UTC-ish
    by aligning to whichever side is tz-aware)."""
    if fresh_data_end is None:
        return (False, 0.0)
    end = pd.Timestamp(fresh_data_end)
    ref = pd.Timestamp(run_ts)
    if end.tz is not None and ref.tz is None:
        ref = ref.tz_localize(end.tz)
    elif end.tz is None and ref.tz is not None:
        end = end.tz_localize(ref.tz)
    age_days = (ref - end).total_seconds() / 86400.0
    return (age_days > STALE_BARS_MAX_AGE_DAYS, age_days)


def send_telegram(message: str, disable_notification: bool = False):
    """Send message via Telegram bot."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram not configured, skipping]")
        return
    if "Systemic break:" in message:
        alert_type, severity = "winner_refresh_systemic_break", "CRITICAL"
    elif "Partial failure:" in message:
        alert_type, severity = "winner_refresh_partial_failure", "CRITICAL"
    elif "Critical Live Strategies:" in message:
        alert_type, severity = "winner_refresh_critical_live_degradation", "WARNING"
    else:
        alert_type, severity = "winner_refresh_stale_input_bars", "WARNING"
    try:
        if not notify(
            alert_type,
            "-",
            severity,
            message,
            source="scripts/refresh_winner_scores.py",
            parse_mode="HTML",
            timeout=10,
        ):
            print("[Telegram error: notification not delivered]")
    except Exception as e:
        print(f"[Telegram error: {e}]")


def build_actionable_notification(
    *,
    trigger: str,
    processed: int,
    errors: int,
    degraded: list[dict],
    critical_live: list[dict],
    systemic_alarm: Optional[str],
    systemic_defers: int,
    total_winners: int,
    skipped_stale: int = 0,
) -> Optional[str]:
    """Render only failure/action notifications; routine success lives in the digest.

    Issue #800 classifies the weekly winner-refresh summary as T3.  The daily
    digest already reports fresh scoring evidence, so an ordinary successful
    refresh must not produce a second Telegram page.  Partial errors, systemic
    pool failure, and critical live degradation remain immediate because they
    require operator attention.
    """
    if not (errors or systemic_alarm or critical_live or skipped_stale >= STALE_BARS_NOTIFY_MIN):
        return None

    lines = [
        f"<b>🚨 Weekly Winner Refresh needs attention — {trigger}</b>",
        f"Processed: {processed}  Errors: {errors}",
        f"Degraded: {len(degraded)}  Critical live: {len(critical_live)}",
    ]
    if skipped_stale:
        lines.append(f"Skipped (stale bars): {skipped_stale}")
    if systemic_alarm:
        lines.extend([
            "",
            f"🚨 <b>Systemic break:</b> {systemic_defers}/{total_winners} winners "
            "error-deferred (worker death / pool break) — scores gate live "
            "promotion, do NOT trust this run.",
        ])
    elif errors:
        lines.extend([
            "",
            f"⚠️ <b>Partial failure:</b> {errors} winner(s) did not refresh. "
            "Inspect ralph-winner-refresh.service logs.",
        ])
    if skipped_stale:
        lines.extend([
            "",
            f"⏭️ <b>{skipped_stale} winner(s) skipped — stale input bars</b> "
            "(prior score kept, NOT zeroed; re-run after IBKR daily backfill is fresh).",
        ])
    if critical_live:
        lines.extend(["", "<b>⚠ Critical Live Strategies:</b>"])
        for item in critical_live[:10]:
            lines.append(
                f"• #{item['live_id']} {item['strategy']} {item['instrument']} "
                f"({item['account']}): {item['old_score']:.0f}→{item['fresh_score']:.0f}"
            )
    return "\n".join(lines)


def notify_refresh_result(*, no_telegram: bool, **result) -> bool:
    """Run the production sender policy; return whether a page was attempted."""
    if no_telegram:
        return False
    notification = build_actionable_notification(**result)
    if notification is None:
        return False
    send_telegram(notification, disable_notification=False)
    return True


def get_instrument_config(symbol: str) -> Optional[dict]:
    """Get backtester config from ApexPhaseSimulator."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    try:
        from src.config import SLIPPAGE_TIERS
        eta = SLIPPAGE_TIERS.get("standard", 0.1)
    except Exception:
        eta = 0.1
    return build_instrument_backtest_config(
        base, apex_cfg, slippage_eta=eta, historical_replay=False,
        fill_profile="baseline",
    )


def compute_proxy_score(net_profit: float, max_drawdown: float, total_trades: int) -> float:
    """Compute a 0-100 proxy score from raw metrics.

    Formula: min(100, (net_profit / max_drawdown) * 20) with thresholds.
    This is a consistent, interpretable proxy — NOT directly comparable to
    apex_potential_score (which uses the full Apex phase simulator), but
    captures the same core signal: does this strategy make more than it loses?
    """
    if total_trades < 10:
        return 0.0
    if max_drawdown <= 0:
        return 100.0 if net_profit > 0 else 0.0
    ratio = net_profit / max_drawdown
    return float(max(0.0, min(100.0, ratio * 20)))


def _entry_to_et(ts):
    """Convert a backtest EntryTime to tz-aware US/Eastern.

    Backtest EntryTimes are naive-UTC (VectorizedBacktester emits pd.Timestamp from the bar
    index). Mirrors scripts/execution_verify.py #590 (lines 914-926): naive frames are treated
    as UTC, then converted to ET -- no invented offset. Returns None for NaT/None.
    """
    if ts is None or pd.isna(ts):
        return None
    ts = pd.Timestamp(ts)
    if ts.tz is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.tz_convert("America/New_York").to_pydatetime()


def compute_rth_aggregates(trades_df, session) -> dict:
    """Recompute net P&L + proxy score on the slice of trades whose ENTRY falls inside the live
    session's entry window (session.can_enter) -- mirroring the live executor's gate.

    PURE: no DB, no backtest, no I/O. There is NO live-vs-backtest pairing here (we re-score a
    winner's OWN backtest on the RTH slice), so a simple per-entry pre-filter is correct -- the
    #590 'filter the count after pairing' concern does NOT apply. Returns
    {"rth_net_profit", "rth_total_trades", "rth_score"}; net/score are None when nothing to compute.
    """
    if trades_df is None or trades_df.empty or "EntryTime" not in trades_df.columns:
        return {"rth_net_profit": None, "rth_total_trades": 0, "rth_score": None}
    mask = trades_df["EntryTime"].apply(
        lambda ts: ((_et := _entry_to_et(ts)) is not None) and session.can_enter(_et)
    )
    rth = trades_df[mask]
    total = int(len(rth))
    if total == 0:
        return {"rth_net_profit": 0.0, "rth_total_trades": 0, "rth_score": 0.0}
    net = float(rth["Profit"].sum())
    # Same max-drawdown formula as fresh_score (run_backtest_on_window):
    cumsum = rth["Profit"].cumsum()
    running_max = cumsum.cummax()
    drawdown_series = running_max - cumsum
    max_dd = float(drawdown_series.max()) if not drawdown_series.empty else 0.0
    score = compute_proxy_score(net, max_dd, total)
    return {"rth_net_profit": net, "rth_total_trades": total, "rth_score": score}


def _finite_float(v):
    """float(v) for a finite value, else None. NaN/NaT AND +-inf both map to None so
    the serialized trade never emits a non-finite token (``NaN``/``Infinity``) that would
    make ``json.dumps`` output invalid JSON and blow up ``CAST(:trades AS jsonb)`` at the
    upsert (#1013 review hardening — inf survives ``pd.notna`` but breaks jsonb)."""
    if v is None or not pd.notna(v):
        return None
    f = float(v)
    return f if np.isfinite(f) else None


def build_fresh_trades_payload(
    trades_df, fresh_data_end, *, window_end, window_days: int = 30
) -> dict:
    """Serialize trailing ``window_days`` of FRESH backtest trades into the
    RawBacktestTrade wire shape consumed by ``filterBacktestWindow()`` (#1013).

    The floor is anchored to the refresh timestamp, exactly matching the
    ``recent_score`` backtest window. Anchoring to the latest exit would admit
    older trades whenever an instrument had stopped trading before refresh time,
    inflating the sample used by the deployment gate.
    ``data_end`` is the FRESH backtest bar-window end (``winners.fresh_data_end``).
    Returns ``{"trades": [...], "data_start": <ts|None>, "data_end": <ts|None>,
    "window_days": int}``; Profit remains unchanged per-1-contract dollars.
    Empty or None data frames produce an empty ``trades`` list.
    """
    end = pd.Timestamp(window_end)
    floor = end - pd.Timedelta(days=window_days) if pd.notna(end) else None
    if trades_df is None or trades_df.empty:
        return {
            "trades": [],
            "data_start": floor,
            "data_end": fresh_data_end,
            "window_days": window_days,
        }

    if pd.isna(end):
        sliced = trades_df.iloc[0:0]
    else:
        # The comparison must be dtype-safe: window_end arrives tz-naive (the DB
        # convention, #1013) while ``ExitTime`` is tz-aware UTC whenever the trade
        # frame comes straight from the vectorized engine's ``_utc_datetime_index``
        # (the cold in-memory path, hit on the first sweep after new engine code
        # invalidated the backtest cache — issue #1762). Anchor both bounds to UTC;
        # naive ExitTime localizes as UTC, matching the engine's bar convention.
        exits = pd.to_datetime(trades_df["ExitTime"], utc=True)
        end_utc = pd.Timestamp(end)
        end_utc = end_utc.tz_localize("UTC") if end_utc.tzinfo is None else end_utc.tz_convert("UTC")
        floor_utc = end_utc - pd.Timedelta(days=window_days)
        sliced = trades_df[(exits >= floor_utc) & (exits <= end_utc)]

    trades = []
    for _, row in sliced.iterrows():
        entry_time = row["EntryTime"]
        exit_time = row["ExitTime"]
        entry_price = row["EntryPrice"]
        exit_price = row["ExitPrice"]
        direction = row["Direction"]
        exit_reason = row["ExitReason"]
        profit = row["Profit"]
        trades.append({
            "EntryTime": entry_time.isoformat() if pd.notna(entry_time) else None,
            "ExitTime": exit_time.isoformat() if pd.notna(exit_time) else None,
            "CloseTime": exit_time.isoformat() if pd.notna(exit_time) else None,
            "Direction": str(direction) if pd.notna(direction) else None,
            "EntryPrice": _finite_float(entry_price),
            "ExitPrice": _finite_float(exit_price),
            "ExitReason": str(exit_reason) if pd.notna(exit_reason) else None,
            "Profit": _finite_float(profit),
            "TransactionCost": _finite_float(row.get("TransactionCost")),
            "CostModelVersion": row.get("CostModelVersion"),
            "FillModelVersion": row.get("FillModelVersion"),
            "CostModelHash": row.get("CostModelHash"),
            "FillModelHash": row.get("FillModelHash"),
            "ExecutionAssumptionsHash": row.get("ExecutionAssumptionsHash"),
            "ContractQuantity": _finite_float(row.get("ContractQuantity")),
            "ContractQuantityUnit": row.get("ContractQuantityUnit"),
        })

    return {
        "trades": trades,
        "data_start": floor,
        "data_end": fresh_data_end,
        "window_days": window_days,
    }


def run_backtest_on_window(
    strategy_type_id: str,
    instrument_id: str,
    params: dict,
    data_start: Optional[datetime] = None,
    data_end: Optional[datetime] = None,
    return_trades: bool = False,
) -> dict:
    """Run a backtest within an optional date window.

    Returns dict with raw metrics or {"error": str}.
    """
    symbol = instrument_id.split(".")[0]
    inst_config = get_instrument_config(symbol)
    if not inst_config:
        return {"error": f"No instrument config for {symbol}"}

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": f"Strategy not found: {e}"}

    loader = DataLoader()
    params_copy = params.copy()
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

    if df_1m.empty:
        return {"error": f"No data for {symbol}"}

    # Apply date window if specified
    if data_start is not None or data_end is not None:
        def make_ts(dt, idx):
            ts = pd.Timestamp(dt)
            if hasattr(idx, 'tz') and idx.tz is not None and ts.tz is None:
                ts = ts.tz_localize(idx.tz)
            return ts

        if isinstance(data, dict):
            data_filtered = {}
            for tf, df in data.items():
                mask = pd.Series(True, index=df.index)
                if data_start is not None:
                    mask &= df.index >= make_ts(data_start, df.index)
                if data_end is not None:
                    mask &= df.index <= make_ts(data_end, df.index)
                data_filtered[tf] = df.loc[mask]
            df_1m_filtered = data_filtered.get("1m", pd.DataFrame())
        else:
            mask = pd.Series(True, index=df_1m.index)
            if data_start is not None:
                mask &= df_1m.index >= make_ts(data_start, df_1m.index)
            if data_end is not None:
                mask &= df_1m.index <= make_ts(data_end, df_1m.index)
            df_1m_filtered = df_1m.loc[mask]
            data_filtered = df_1m_filtered
    else:
        df_1m_filtered = df_1m
        data_filtered = data

    if df_1m_filtered.empty:
        return {"error": "No data in window"}

    # Generate signals
    try:
        signals = strategy.generate_signals(data_filtered, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m_filtered.index, base_timeframe=base_tf
    )

    # Run backtest
    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m_filtered, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    if trades_df is None or trades_df.empty:
        return {
            "total_trades": 0,
            "net_profit": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "avg_trade": 0.0,
            "rth_net_profit": None,
            "rth_total_trades": 0,
            "rth_score": None,
            "data_start": df_1m_filtered.index[0] if not df_1m_filtered.empty else None,
            "data_end": df_1m_filtered.index[-1] if not df_1m_filtered.empty else None,
            "data_days": (df_1m_filtered.index[-1] - df_1m_filtered.index[0]).days if not df_1m_filtered.empty else 0,
            "backtest_execution_contract": bt.execution_assumptions,
        }

    total_trades = len(trades_df)
    wins_mask = trades_df["Profit"] > 0
    losses_mask = trades_df["Profit"] < 0
    wins_sum = float(trades_df.loc[wins_mask, "Profit"].sum())
    losses_sum = float(abs(trades_df.loc[losses_mask, "Profit"].sum()))

    net_profit = float(trades_df["Profit"].sum())
    win_rate = float(wins_mask.mean())
    profit_factor = float(wins_sum / losses_sum) if losses_sum > 0 else float('inf')
    avg_trade = float(net_profit / total_trades)

    cumsum = trades_df["Profit"].cumsum()
    running_max = cumsum.cummax()
    drawdown_series = running_max - cumsum
    max_drawdown = float(drawdown_series.max()) if not drawdown_series.empty else 0.0

    rth = compute_rth_aggregates(trades_df, get_session_config())

    result = {
        "total_trades": total_trades,
        "net_profit": net_profit,
        "win_rate": win_rate,
        "profit_factor": profit_factor if profit_factor != float('inf') else 999.0,
        "max_drawdown": max_drawdown,
        "avg_trade": avg_trade,
        "rth_net_profit": rth["rth_net_profit"],
        "rth_total_trades": rth["rth_total_trades"],
        "rth_score": rth["rth_score"],
        "data_start": df_1m_filtered.index[0],
        "data_end": df_1m_filtered.index[-1],
        "data_days": (df_1m_filtered.index[-1] - df_1m_filtered.index[0]).days,
        "backtest_execution_contract": bt.execution_assumptions,
    }
    if return_trades:
        result["trades_df"] = trades_df
    return result


def compute_winner_scores(winner: dict, trigger: str, run_ts: datetime) -> dict:
    """Compute scores and the synchronized recent-trade payload for one winner."""
    wid = str(winner["id"])
    stype = winner["strategy_type_id"]
    instrument = winner["instrument_id"]
    params = winner["parameters"]
    created_at = winner["created_at"]
    old_score = float(winner.get("apex_potential_score") or 0)

    result = {
        "winner_id": wid,
        "strategy_type": stype,
        "instrument": instrument,
        "old_score": old_score,
        "error": None,
        "trigger": trigger,
        "run_ts": run_ts,
    }

    try:
        # 1. FRESH — all available data
        # Every successful refresh needs the same evidence payload, including non-live
        # winners. The API deliberately treats a missing/mismatched payload as unavailable,
        # so limiting this to live winners would make most Explorer rows permanently stale.
        fresh = run_backtest_on_window(stype, instrument, params, return_trades=True)
        if "error" in fresh:
            result["error"] = f"fresh: {fresh['error']}"
            return result

        # #1161 stale-bar guard: if the FRESH input bars end too far behind the refresh
        # timestamp, the backtest ran on prior-session / truncated data. Scoring it produces
        # a false collapse (compute_proxy_score -> 0 when total_trades < 10). Skip persisting
        # so the prior score is preserved, and flag it (distinct bucket, NOT an error).
        is_stale, age_days = bars_are_stale(fresh.get("data_end"), run_ts)
        if is_stale:
            result["stale_input"] = True
            result["stale_reason"] = (
                f"stale_bars: fresh data ends {fresh.get('data_end')} "
                f"({age_days:.1f}d behind refresh, max {STALE_BARS_MAX_AGE_DAYS}d)"
            )
            return result

        fresh_score = compute_proxy_score(
            fresh["net_profit"], fresh["max_drawdown"], fresh["total_trades"]
        )

        # 2. FORWARD — from winner's discovery date forward (pure OOS)
        forward = run_backtest_on_window(
            stype, instrument, params, data_start=created_at
        )
        forward_score = None
        if "error" not in forward:
            forward_score = compute_proxy_score(
                forward["net_profit"], forward["max_drawdown"], forward["total_trades"]
            )

        # 3. RECENT — last 30 days
        recent_start = run_ts - timedelta(days=30)
        recent = run_backtest_on_window(
            stype, instrument, params, data_start=recent_start, return_trades=True
        )
        recent_score = None
        if "error" not in recent:
            recent_score = compute_proxy_score(
                recent["net_profit"], recent["max_drawdown"], recent["total_trades"]
            )

        rth_realizable_net = fresh.get("rth_net_profit")
        rth_fresh_score = fresh.get("rth_score")
        rth_total_trades = fresh.get("rth_total_trades")
        rth_forward_score = forward.get("rth_score") if "error" not in forward else None
        # Fraction of the 24/5 net that the live RTH session captures. Only meaningful when the
        # 24/5 net is POSITIVE: a negative denominator flips the sign (e.g. +50 / -200 = -0.25,
        # rendering "-25% of 24/5" beside a genuinely positive RTH net — silent-failure-hunter F1).
        # NULL otherwise; the dashboard hides nulls and the dollar figure beside it is always exact.
        _fnp = fresh.get("net_profit")
        rth_net_ratio = (
            float(rth_realizable_net / _fnp)
            if (rth_realizable_net is not None and _fnp is not None and _fnp > 0)
            else None
        )

        result.update({
            "fresh_score": fresh_score,
            "fresh_data_end": fresh["data_end"],
            "fresh_net_profit": fresh["net_profit"],
            "fresh_total_trades": fresh["total_trades"],
            "fresh_win_rate": fresh["win_rate"],
            "fresh_profit_factor": fresh["profit_factor"],
            "fresh_max_drawdown": fresh["max_drawdown"],
            "fresh_avg_trade": fresh["avg_trade"],
            "fresh_data_start": fresh["data_start"],
            "fresh_data_days": fresh["data_days"],
            "forward_score": forward_score,
            "recent_score": recent_score,
            # #1343 AC7: the trailing-30d DOLLARS and trade count. The bare
            # net_profit/total_trades history columns are FRESH-window figures
            # despite their names -- regime arbitration must read these instead.
            # A failed recent window stays NULL (unmeasured), never 0 (which the
            # views read as a real thin-sample month).
            "recent_net_profit": recent.get("net_profit") if "error" not in recent else None,
            "recent_total_trades": recent.get("total_trades") if "error" not in recent else None,
            "recent_max_drawdown": recent.get("max_drawdown") if "error" not in recent else None,
            "recent_win_rate": recent.get("win_rate") if "error" not in recent else None,
            "recent_data_days": recent.get("data_days") if "error" not in recent else None,
            "rth_realizable_net": rth_realizable_net,
            "rth_fresh_score": rth_fresh_score,
            "rth_forward_score": rth_forward_score,
            "rth_total_trades": rth_total_trades,
            "rth_net_ratio": rth_net_ratio,
            "backtest_execution_contract": fresh.get(
                "backtest_execution_contract"
            ),
        })
        result["fresh_trades_payload"] = build_fresh_trades_payload(
            recent.get("trades_df") if "error" not in recent else None,
            fresh["data_end"], window_end=run_ts,
            window_days=30
        )
        return result
    except Exception as e:
        result["error"] = str(e)
        return result


def persist_winner_scores(db, winner: dict, computed: dict) -> dict:
    """Persist precomputed winner scores and return summary result data."""
    wid = str(winner["id"])
    now = computed["run_ts"]

    # Update winners table
    db.execute(text("""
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
            rth_realizable_net = :rth_realizable_net,
            rth_fresh_score = :rth_fresh_score,
            rth_forward_score = :rth_forward_score,
            rth_total_trades = :rth_total_trades,
            rth_net_ratio = :rth_net_ratio,
            rth_scored_at = :now
        WHERE id = :wid
    """), {
        "wid": wid,
        "now": now,
        "fresh_score": computed["fresh_score"],
        "fresh_data_end": computed["fresh_data_end"],
        "fresh_net_profit": computed["fresh_net_profit"],
        "fresh_total_trades": computed["fresh_total_trades"],
        "fresh_win_rate": computed["fresh_win_rate"],
        "fresh_profit_factor": min(computed["fresh_profit_factor"], 999.0),
        "fresh_max_drawdown": computed["fresh_max_drawdown"],
        "forward_score": computed["forward_score"],
        "recent_score": computed["recent_score"],
        "rth_realizable_net": computed.get("rth_realizable_net"),
        "rth_fresh_score": computed.get("rth_fresh_score"),
        "rth_forward_score": computed.get("rth_forward_score"),
        "rth_total_trades": computed.get("rth_total_trades"),
        "rth_net_ratio": computed.get("rth_net_ratio"),
    })

    # Append to history
    db.execute(text("""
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
        "fresh_score": computed["fresh_score"],
        "forward_score": computed["forward_score"],
        "recent_score": computed["recent_score"],
        "recent_net_profit": computed.get("recent_net_profit"),
        "recent_total_trades": computed.get("recent_total_trades"),
        "recent_max_drawdown": computed.get("recent_max_drawdown"),
        "recent_win_rate": computed.get("recent_win_rate"),
        "recent_data_days": computed.get("recent_data_days"),
        "net_profit": computed["fresh_net_profit"],
        "total_trades": computed["fresh_total_trades"],
        "win_rate": computed["fresh_win_rate"],
        "profit_factor": min(computed["fresh_profit_factor"], 999.0),
        "max_drawdown": computed["fresh_max_drawdown"],
        "avg_trade": computed["fresh_avg_trade"],
        "data_start": computed["fresh_data_start"],
        "data_end": computed["fresh_data_end"],
        "data_days": computed["fresh_data_days"],
        "trigger_type": computed["trigger"],
    })

    payload = computed.get("fresh_trades_payload")
    if payload is not None:
        # #1013 is a PURELY ADDITIVE dashboard feature. Isolate its upsert in its OWN
        # nested savepoint so a fresh-trades write failure (e.g. migration not yet applied
        # on this box, or a bad jsonb payload) can NEVER roll back the promotion-gating
        # UPDATE winners + INSERT winner_score_history above it. Failing the display write
        # must degrade to "no fresh trades this run", not discard the score refresh that
        # gates live promotion (#533/#531 partial-loss posture; review finding on PR #1016).
        try:
            with db.begin_nested():
                db.execute(text("""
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
                    "data_start": payload["data_start"],
                    "data_end": payload["data_end"],
                    "window_days": payload["window_days"],
                    "trades": json.dumps(payload["trades"]),
                })
        except Exception as e:
            print(f"  ⚠ winner_fresh_trades upsert skipped for {wid[:8]} "
                  f"(score refresh preserved): {e}")

    return {
        "winner_id": computed["winner_id"],
        "strategy_type": computed["strategy_type"],
        "instrument": computed["instrument"],
        "old_score": computed["old_score"],
        "error": computed["error"],
        "fresh_score": computed["fresh_score"],
        "forward_score": computed["forward_score"],
        "recent_score": computed["recent_score"],
        "net_profit": computed["fresh_net_profit"],
        "total_trades": computed["fresh_total_trades"],
        "win_rate": computed["fresh_win_rate"],
        "data_end": computed["fresh_data_end"],
    }


def _worker_error_result(winner: dict, trigger: str, run_ts: datetime, error: str) -> dict:
    # is_error_defer marks a SYSTEMIC infra error-defer (worker death / pool_broke gap) so
    # main() can alarm on the systemic fraction (#618). Distinct from a benign per-winner
    # compute error (e.g. "No data for X"), which compute_winner_scores returns WITHOUT this
    # flag and must NOT trip the systemic-break alarm.
    return {
        "winner_id": str(winner["id"]),
        "strategy_type": winner["strategy_type_id"],
        "instrument": winner["instrument_id"],
        "old_score": float(winner.get("apex_potential_score") or 0),
        "error": error,
        "is_error_defer": True,
        "trigger": trigger,
        "run_ts": run_ts,
    }


def _systemic_break_alarm(systemic_defers: int, total_winners: int) -> str | None:
    """#618: the greppable systemic-break ALARM line when the SYSTEMIC error-defer fraction
    (worker death / fork-pool break — NOT benign no-data) STRICTLY exceeds the threshold, else
    None. A fork-pool break mass-error-defers winners (fail-closed); without this a green run
    masks a systemic break on data that gates live promotion. Pure + unit-testable (no main())."""
    if total_winners and (systemic_defers / total_winners) > ERROR_DEFER_ALARM_FRACTION:
        return (
            f"🚨 ALARM: systemic winner-refresh break — {systemic_defers}/{total_winners} "
            f"({systemic_defers / total_winners * 100:.0f}%) winners ERROR-DEFERRED by a worker "
            f"death / fork-pool break, exceeding the {ERROR_DEFER_ALARM_FRACTION * 100:.0f}% "
            f"threshold. These scores gate live promotion — do NOT trust this run; investigate "
            f"the break before relying on it (#618)."
        )
    return None


def preload_bars(winners: list[dict]) -> None:
    """PRD §4.4 shared bar pre-load. Load each distinct instrument's 1m bars ONCE
    into DataLoader._global_cache (class-level) in the PARENT process, BEFORE the
    fork. Fork workers then inherit the populated cache copy-on-write and hit it on
    every get_data() — so they never read a parquet concurrently (the cause of the
    --workers>1 hang). Backtests only READ bars, so the COW pages stay shared (one
    copy of the cache across all workers, not one per worker).

    Fail-soft: a symbol that fails to preload is logged and left to load on demand
    in the worker (degrades to the old behavior for that one symbol, doesn't abort).
    """
    symbols = sorted({str(w["instrument_id"]).split(".")[0].upper() for w in winners})
    loader = DataLoader()
    loaded = 0
    for sym in symbols:
        try:
            df = loader.get_data(sym)
            if df is not None and not df.empty:
                loaded += 1
        except Exception as e:
            print(f"  ⚠ preload {sym} failed ({e}) — worker will load on demand")
    try:
        mb = DataLoader.get_cache_stats().get("memory_mb", "?")
    except Exception:
        mb = "?"
    print(f"  preloaded {loaded}/{len(symbols)} instruments into shared cache ({mb} MB)")


def compute_all_winner_scores(
    winners: list[dict], trigger: str, run_ts: datetime, workers: int,
) -> list[dict]:
    """Compute scores in INPUT ORDER, optionally across worker processes.

    Resilient to worker death (money-path: these scores gate live promotion, so a
    silently-dropped winner = stale score gating a real strategy):
      - results are indexed by input position, so order is identical regardless of
        worker count or completion order;
      - a genuine per-winner compute crash in a worker is recorded as THAT winner's
        error and not retried;
      - FAIL-CLOSED (#618): if the POOL breaks (segfault/OOM → BrokenProcessPool), the
        completed worker results are KEPT and the not-yet-computed winners are
        ERROR-DEFERRED in the parent — NEVER recomputed inline. A BrokenProcessPool can
        be a deterministic per-winner native crash/OOM; recomputing that poison winner
        inline in the parent would re-crash the parent (a native segfault is uncatchable
        by the surrounding try/except) and zero the whole run. Deferred winners carry an
        error (feeds the alarm) and re-score next run; no winner is silently dropped.
    """
    n = len(winners)
    if workers <= 1:
        return [
            compute_winner_scores(w, trigger, run_ts)
            for w in winners
        ]

    # Never oversubscribe the box (defensive; the orchestrator passes a sane N).
    eff = max(1, min(workers, os.cpu_count() or 1))
    compute_one = partial(
        compute_winner_scores,
        trigger=trigger,
        run_ts=run_ts,
    )
    results: list = [None] * n
    mp_ctx = multiprocessing.get_context(_MP_START_METHOD)

    try:
        with ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx) as executor:
            fut_to_idx = {executor.submit(compute_one, w): i for i, w in enumerate(winners)}
            for fut in as_completed(fut_to_idx):
                i = fut_to_idx[fut]
                try:
                    results[i] = fut.result()
                except BrokenProcessPool:
                    break  # pool is dead — error-defer the remainder below (fail-closed, #618)
                except Exception as e:
                    results[i] = _worker_error_result(winners[i], trigger, run_ts, f"worker: {e}")
    except BrokenProcessPool:
        pass  # fall through to error-defer anything unfinished (fail-closed, #618)

    # Fail-closed (#618): keep completed worker results; error-defer every unfinished winner.
    # NEVER inline-recompute a gap winner — a deterministic worker-killing input (native
    # crash/OOM) would re-crash the parent and zero the whole run. The deferred winner carries
    # an error (feeds the alarm) and re-scores next run. Gap slots only exist when the pool
    # broke (a clean run fills every slot).
    #
    # #614 fix 1 (null the executor after a break so LATER CHUNKS take the serial path) is
    # N/A for this scorer: unlike edge_validate / execution_verify / session_grid_score —
    # which keep ONE executor in main() and reuse it across chunks — this scorer submits ALL
    # winners in a SINGLE batch inside one `with ProcessPoolExecutor` block that is torn down
    # per run (the #533/#531 "compute everything before the persist transaction opens" design).
    # There is no chunk loop reusing a dead executor, so there is no per-chunk re-warn / silent
    # multi-chunk degrade to guard against — the `with` block already shuts the pool down once.
    for i, w in enumerate(winners):
        if results[i] is None:
            results[i] = _worker_error_result(
                w, trigger, run_ts,
                "pool_broke: gap item error-deferred (fail-closed, #618)")

    assert all(r is not None for r in results), "compute_all_winner_scores: result gap"
    return results


def compute_winner_results(
    winners: list[dict], trigger: str, run_ts: datetime, workers: int,
) -> list[dict]:
    """Compute ALL winner scores BEFORE any persist transaction opens (#533/#531).

    Root-fix for the idle-in-transaction leak: a backtest is multi-minute, so it
    must NOT run inside an open ``with get_db()`` transaction. If it does, the
    transaction sits ``idle in transaction`` for the whole run, holds an
    ``AccessShareLock``, and pile-blocks DDL on the live tables — the 2026-06-08
    #531 incident (a 55-min idle ``INSERT INTO winner_score_history`` backend
    blocked the #530 ``ALTER TABLE live_strategies``). Computing here means the
    persist loop only does fast INSERT/UPDATE inside the transaction.

    ``workers>1`` forks a pool — dispose the inherited DB pool (clean fork: no fd or
    lock inherited) and warm ``DataLoader._global_cache`` first so fork workers hit
    it copy-on-write (the PRD §4.4 hang fix). ``workers==1`` computes inline.
    ``compute_all_winner_scores`` already returns the sequential list for
    ``workers<=1``, so both paths return a list aligned 1:1 with ``winners``.
    """
    if workers > 1:
        sync_engine.dispose()
        preload_bars(winners)
    return compute_all_winner_scores(winners, trigger, run_ts, workers)


def main():
    parser = argparse.ArgumentParser(description="Refresh winner scores on current data")
    parser.add_argument("--live", action="store_true", help="Only live-enabled winners")
    parser.add_argument("--seated", action="store_true",
                        help="All winners seated on a live_strategies row (any is_enabled/role), "
                             "excluding archived — superset of --live (issue #1186)")
    parser.add_argument("--strategy-id", type=int, default=None, help="Single live_strategy.id")
    parser.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    parser.add_argument("--limit", type=int, default=None, help="Max winners to process")
    parser.add_argument("--before-vintage", type=str, default=None,
                        help="Only winners whose fresh_score_at < this timestamp (e.g. '2026-07-02 05:29') — drains the stale-ruler C1 backlog")
    parser.add_argument("--stale-first", action="store_true",
                        help="Order by fresh_score_at ASC NULLS FIRST (oldest re-score first) instead of apex_potential_score DESC")
    parser.add_argument("--trigger", type=str, default="manual",
                        choices=["weekly", "manual", "post_backfill", "pre_enable"])
    parser.add_argument("--no-telegram", action="store_true", help="Skip Telegram")
    parser.add_argument("--workers", type=int, default=1, help="Score compute worker processes")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    run_ts = datetime.now(tz=None).replace(tzinfo=None)

    print("=" * 80)
    print(f"WINNER SCORE REFRESH — trigger={args.trigger}")
    print("=" * 80)

    with get_db() as db:
        # Get winners to process
        if args.winner_id:
            query = text("""
                SELECT id, strategy_type_id, instrument_id, parameters,
                       apex_potential_score, created_at, status
                FROM winners WHERE id = :wid
            """)
            rows = db.execute(query, {"wid": args.winner_id}).fetchall()
        elif args.strategy_id:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                       w.apex_potential_score, w.created_at, w.status
                FROM winners w
                JOIN live_strategies ls ON ls.winner_id = w.id
                WHERE ls.id = :sid
            """)
            rows = db.execute(query, {"sid": args.strategy_id}).fetchall()
        elif args.seated:
            # issue #1186: every winner seated on a live_strategies row keeps a fresh
            # backtest-history payload — regardless of ls.is_enabled or role. The --live
            # scope's `is_enabled = true` filter froze payloads for ~150 disabled seats
            # (bench + live + test) whose explorer pages stay live. This is the superset
            # of --live: same JOIN, no is_enabled filter, still excluding archived winners.
            seated_where = "WHERE w.status != 'archived'"
            if args.before_vintage:
                seated_where += " AND (w.fresh_score_at IS NULL OR w.fresh_score_at < CAST(:before_vintage AS timestamp))"
            seated_order_by = (
                "ORDER BY w.fresh_score_at ASC NULLS FIRST"
                if args.stale_first
                else "ORDER BY w.apex_potential_score DESC NULLS LAST"
            )
            query = text("""
                SELECT DISTINCT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                                w.apex_potential_score, w.created_at, w.status, w.fresh_score_at
                FROM winners w
                JOIN live_strategies ls ON ls.winner_id = w.id
            """ + seated_where + "\n                " + seated_order_by)
            rows = (
                db.execute(query, {"before_vintage": args.before_vintage}).fetchall()
                if args.before_vintage else db.execute(query).fetchall()
            )
        elif args.live:
            live_where = "WHERE ls.is_enabled = true AND w.status != 'archived'"
            if args.before_vintage:
                live_where += " AND (w.fresh_score_at IS NULL OR w.fresh_score_at < CAST(:before_vintage AS timestamp))"
            live_order_by = (
                "ORDER BY w.fresh_score_at ASC NULLS FIRST"
                if args.stale_first
                else "ORDER BY w.apex_potential_score DESC NULLS LAST"
            )
            query = text("""
                SELECT DISTINCT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                                w.apex_potential_score, w.created_at, w.status, w.fresh_score_at
                FROM winners w
                JOIN live_strategies ls ON ls.winner_id = w.id
            """ + live_where + "\n                " + live_order_by)
            rows = (
                db.execute(query, {"before_vintage": args.before_vintage}).fetchall()
                if args.before_vintage else db.execute(query).fetchall()
            )
        else:
            all_where = "WHERE status != 'archived'"
            if args.before_vintage:
                all_where += " AND (fresh_score_at IS NULL OR fresh_score_at < CAST(:before_vintage AS timestamp))"
            all_order_by = (
                "ORDER BY fresh_score_at ASC NULLS FIRST"
                if args.stale_first
                else "ORDER BY apex_potential_score DESC NULLS LAST"
            )
            query = text("""
                SELECT id, strategy_type_id, instrument_id, parameters,
                       apex_potential_score, created_at, status, fresh_score_at
                FROM winners
            """ + all_where + "\n                " + all_order_by)
            rows = (
                db.execute(query, {"before_vintage": args.before_vintage}).fetchall()
                if args.before_vintage else db.execute(query).fetchall()
            )

        cols = ["id", "strategy_type_id", "instrument_id", "parameters",
                "apex_potential_score", "created_at", "status", "fresh_score_at"]
        winners = [dict(zip(cols, row)) for row in rows]

        if args.limit:
            winners = winners[:args.limit]

    # ---- winners-query DB session is now CLOSED ----
    if not winners:
        print("No winners found")
        return

    print(f"\nProcessing {len(winners)} winner(s)...")

    results = []
    errors = 0
    systemic_defers = 0   # #618: SYSTEMIC error-defers (worker death / pool break), feeds the alarm
    skipped_stale = 0     # #1161: winners skipped because their FRESH input bars were stale
    degraded = []
    critical_live = []

    # Compute ALL scores BEFORE opening the persist transaction (#533/#531 root-fix).
    # A backtest must never run inside an open `with get_db()` session — otherwise the
    # transaction sits `idle in transaction` for the whole run, holds locks, and
    # pile-blocks DDL on the live tables. compute_winner_results does the fork
    # dispose/preload for workers>1 (PRD §4.4) and computes inline for workers==1.
    computed_results = compute_winner_results(winners, args.trigger, run_ts, args.workers)

    # Second DB session: persist the precomputed scores (fast INSERT/UPDATE only —
    # no compute happens inside this transaction).
    with get_db() as db:
        for i, w in enumerate(winners, 1):
            wid_short = str(w["id"])[:8]
            stype = w["strategy_type_id"]
            instrument = w["instrument_id"]
            old = float(w.get("apex_potential_score") or 0)

            print(f"\n[{i}/{len(winners)}] {wid_short} {stype} {instrument} (old={old:.1f})")

            # Precomputed before the persist session opened — never compute here
            # (no backtest inside an open transaction; #533/#531 idle-in-tx leak).
            computed = computed_results[i - 1]

            # #1161: stale input bars -> skip (prior score preserved), distinct from errors.
            if computed.get("stale_input"):
                print(f"  ⏭ SKIPPED (stale bars): {computed.get('stale_reason')}")
                skipped_stale += 1
                continue

            if computed.get("error"):
                print(f"  ERROR: {computed['error']}")
                errors += 1
                if computed.get("is_error_defer"):   # #618: systemic infra defer, not benign no-data
                    systemic_defers += 1
                continue

            # SAVEPOINT per winner: a single winner's DB error rolls back ONLY that
            # winner, keeping the shared transaction usable. Without it, one persist
            # error poisons the transaction ("current transaction is aborted, commands
            # ignored ...") so every later winner's execute also fails and the final
            # commit silently discards the good rows — a partial-loss footgun on data
            # that gates live promotion. (Forge MED-1, #533)
            try:
                with db.begin_nested():
                    r = persist_winner_scores(db, w, computed)
            except Exception as e:
                print(f"  ERROR: {e}")
                errors += 1
                continue

            results.append(r)
            fresh = r["fresh_score"]
            forward = r.get("forward_score")
            recent = r.get("recent_score")

            f_str = f"{fresh:.1f}" if fresh is not None else "?"
            fw_str = f"{forward:.1f}" if forward is not None else "?"
            rc_str = f"{recent:.1f}" if recent is not None else "?"

            print(f"  fresh={f_str} forward={fw_str} recent={rc_str} "
                  f"trades={r['total_trades']} wr={r.get('win_rate', 0)*100:.0f}% "
                  f"pnl=${r.get('net_profit', 0):.0f}")

            # Degradation check
            ratio = fresh / old if old > 0 else 1.0
            if ratio < DEGRADATION_RATIO_ALERT:
                degraded.append({**r, "ratio": ratio})
                print(f"  ⚠ DEGRADED: fresh/original={ratio*100:.0f}%")

        # Commit all updates. A failed commit means ZERO scores persisted despite
        # the per-winner "ok" prints above — make it LOUD (it gates live promotion)
        # and re-raise so the caller (the #535 orchestrator) sees a non-zero exit
        # and reports the job FAILED, instead of a green run that persisted nothing.
        try:
            db.commit()
        except Exception as e:
            print(f"  🚨 CRITICAL: winner-refresh commit FAILED — 0 of {len(results)} "
                  f"winner score updates persisted: {e}")
            raise

        # Check for critical live strategies (fresh_score below threshold)
        live_check = db.execute(text("""
            SELECT ls.id, w.id as winner_id, w.strategy_type_id, w.instrument_id,
                   w.apex_potential_score, w.fresh_score, w.recent_score, sa.name
            FROM live_strategies ls
            JOIN winners w ON ls.winner_id = w.id
            JOIN sim_accounts sa ON ls.sim_account_id = sa.id
            WHERE ls.is_enabled = true
              AND w.fresh_score IS NOT NULL
              AND w.fresh_score < :threshold
            ORDER BY w.fresh_score ASC
        """), {"threshold": LIVE_MIN_SCORE}).fetchall()

        for row in live_check:
            critical_live.append({
                "live_id": row[0],
                "winner_id": str(row[1]),
                "strategy": row[2],
                "instrument": row[3],
                "old_score": float(row[4] or 0),
                "fresh_score": float(row[5] or 0),
                "recent_score": float(row[6] or 0) if row[6] is not None else None,
                "account": row[7],
            })

        # Summary
        print(f"\n{'=' * 80}")
        print(f"SUMMARY")
        print(f"{'=' * 80}")
        print(f"  Processed: {len(results)}")
        print(f"  Errors: {errors}  (of which systemic infra defers: {systemic_defers})")
        print(f"  Skipped (stale input bars): {skipped_stale}")
        print(f"  Degraded (< {int(DEGRADATION_RATIO_ALERT*100)}% of original): {len(degraded)}")
        print(f"  Critical live (fresh_score < {LIVE_MIN_SCORE}): {len(critical_live)}")

        # #618 systemic-break alarm: a fork-pool break mass-error-defers winners (fail-closed),
        # which previously printed a benign "Errors: N" and exited green — masking a systemic
        # break on data that gates live promotion. Surface it loudly (greppable ALARM token) and
        # in Telegram. Denominator is total winners attempted (len(winners)), not the persisted
        # subset. Benign per-winner no-data compute errors are NOT is_error_defer, so they never
        # trip this. Logic is in _systemic_break_alarm() so it is unit-testable without main().
        total_winners = len(winners)
        systemic_alarm = _systemic_break_alarm(systemic_defers, total_winners)
        if systemic_alarm:
            print(f"\n{systemic_alarm}")

        if critical_live:
            print(f"\n{'─' * 60}")
            print("CRITICAL LIVE STRATEGIES (consider disabling):")
            for c in critical_live:
                print(f"  live_id={c['live_id']} {c['strategy']} {c['instrument']} ({c['account']}): "
                      f"old={c['old_score']:.1f} -> fresh={c['fresh_score']:.1f}")

        # Telegram: failure/action-only.  The routine success summary is already
        # represented in the 14:30 MT daily digest (#800).
        notify_refresh_result(
            no_telegram=args.no_telegram,
            trigger=args.trigger,
            processed=len(results),
            errors=errors,
            degraded=degraded,
            critical_live=critical_live,
            systemic_alarm=systemic_alarm,
            systemic_defers=systemic_defers,
            total_winners=total_winners,
            skipped_stale=skipped_stale,
        )


if __name__ == "__main__":
    main()
