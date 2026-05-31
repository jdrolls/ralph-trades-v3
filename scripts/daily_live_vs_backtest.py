#!/usr/bin/env python3
"""
Daily Live vs Backtest Evaluation

Compares today's live trades against what the backtester would have produced
for the same time window and parameters. Detects execution divergence early.

Checks:
1. Signal alignment - signal array length matches 1m data length
2. R:R sanity - TP/SL ratio above breakeven threshold
3. Trade frequency - live trade count vs expected from backtest signal density
4. Win rate - live win rate vs backtest win rate for same period
5. HTF bar adequacy - enough bars for HTF EMA warmup

Sends results via Telegram. Designed to run as a daily cron job.

Usage:
  cd ~/live/ralph-trades-v3/engine
  python ../scripts/daily_live_vs_backtest.py [--days 1] [--no-telegram]
       [--eval-window-days 120] [--soft-budget-secs 1500]
"""

import sys
import os
import argparse
import json
import time
import traceback
import requests
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.database.connection import get_db
from src.data.loader import DataLoader, resample_to_timeframe
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import ApexPhaseSimulator

# Telegram config from environment
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}

# Issue #425: bound the eval data window. The fidelity check only compares
# *recent* live trades against what the backtester would have produced over the
# same window plus enough warmup for HTF EMA. Loading + resampling the full
# ~1244-day / ~867k-bar 1m history for every enabled strategy is what pushed the
# unit past systemd's 1800s start-timeout (SIGTERM, no report ever produced).
#
# 120 days of 1m bars is ample for: signal-density comparison, signal alignment,
# and HTF EMA warmup at the largest timeframe we trade (60m EMA period x 3
# buffer ~ a few thousand 1m bars). Override via --eval-window-days; 0 disables.
DEFAULT_EVAL_WINDOW_DAYS = 120

# Soft internal time budget. systemd's TimeoutStartSec is the hard ceiling that
# SIGTERMs us; this soft budget lets us stop *gracefully* before that, emit a
# partial report, and fire a Telegram warning rather than dying silently
# (gotcha #81 - silence must never be the failure mode). Override via
# --soft-budget-secs; keep comfortably below TimeoutStartSec in the unit.
DEFAULT_SOFT_BUDGET_SECS = 1500


def _bound_df_window(df: pd.DataFrame, window_days: int) -> pd.DataFrame:
    """Tail-slice a 1m DataFrame to the most recent `window_days` of data.

    Bounding the 1m frame *before* resampling is the single biggest runtime win:
    every downstream resample_to_timeframe()/generate_signals() call then
    operates on a few thousand bars instead of ~867k. `window_days <= 0` means
    "no bound" (full history) for callers that explicitly want it.
    """
    if df is None or df.empty or window_days <= 0:
        return df
    cutoff = df.index[-1] - pd.Timedelta(days=window_days)
    bounded = df.loc[df.index >= cutoff]
    # Guard against a degenerate slice (e.g. a single trailing bar): if the
    # bound somehow leaves almost nothing, fall back to full history rather than
    # produce a meaningless comparison.
    if len(bounded) < 2:
        return df
    return bounded


def send_telegram(message: str):
    """Send message via Telegram bot."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("  [Telegram not configured, skipping]")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
        }, timeout=10)
    except Exception as e:
        print(f"  [Telegram error: {e}]")


def get_instrument_config(symbol: str) -> dict:
    """Get backtester config from ApexPhaseSimulator."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    return {
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": 0.1,
    }


def _normalize_dt_index(index) -> pd.DatetimeIndex:
    """Normalize timestamps to UTC-naive values for membership checks.

    DataLoader documents and returns UTC indexes; tz-naive indexes are treated as
    UTC-naive for tests and older cached data.
    """
    dt_index = pd.DatetimeIndex(index)
    if dt_index.tz is not None:
        return dt_index.tz_convert("UTC").tz_localize(None)
    return dt_index


def _load_strategy_data(strategy, params: dict, symbol: str,
                        window_days: int = DEFAULT_EVAL_WINDOW_DAYS):
    """Load data using the same adapter shape as live audit/backtest comparisons.

    Mapping contract: strategies may generate signals on 1m, MTF dict data, or a
    resampled single-TF base timeframe. A signal timestamp is aligned when an
    actual entry timestamp, after timezone normalization, exists on the 1m
    timeline. Expected 5m/15m compression is not a bug; only unmappable entry
    timestamps are.

    Issue #425: bound the 1m frame to the recent `window_days` *before*
    resampling so HTF/MTF resamples operate on a small window, not full history.
    """
    loader = DataLoader()
    base_tf = params.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    if is_mtf or base_tf != "1m":
        source_tfs = strategy.required_timeframes if is_mtf else [base_tf]
        requested_tfs = list(dict.fromkeys(source_tfs + ["1m"]))
        # Load 1m once, bound it, then resample the bounded slice to each TF.
        df_1m = _bound_df_window(loader.get_data(symbol), window_days)
        if df_1m.empty:
            data = {tf: pd.DataFrame() for tf in requested_tfs}
        else:
            data = {tf: (df_1m if tf == "1m" else resample_to_timeframe(df_1m, tf))
                    for tf in requested_tfs}
        if not is_mtf and base_tf != "1m":
            data = data.get(base_tf, pd.DataFrame())
    else:
        df_1m = _bound_df_window(loader.get_data(symbol), window_days)
        data = df_1m

    return data, df_1m


def check_signal_alignment(strategy_id: str, params: dict, instrument_id: str = None,
                           window_days: int = DEFAULT_EVAL_WINDOW_DAYS) -> dict:
    """Check that generated entry signal timestamps map back to the 1m timeline."""
    strategy = get_strategy(strategy_id)
    symbol = (instrument_id or params.get("instrument_id") or "").split(".")[0]
    params_copy = params.copy()
    # `contract_size` is execution sizing metadata, not a strategy signal parameter.
    # post_market_audit.py removes it before generate_signals(); mirror that here.
    params_copy.pop("contract_size", None)

    result = {
        "aligned": True,
        "signal_len": 0,
        "data_len": 0,
        "issue": None,
        "issue_type": None,
    }

    if not symbol:
        result["aligned"] = False
        result["issue_type"] = "check_error"
        result["issue"] = "missing instrument_id for data load"
        return result

    try:
        data, df_1m = _load_strategy_data(strategy, params_copy, symbol, window_days=window_days)
        result["data_len"] = len(df_1m)

        if df_1m.empty:
            result["issue_type"] = "skipped"
            result["issue"] = "No 1m data available for signal alignment check"
            return result

        signals = strategy.generate_signals(data, params_copy)
        if signals is None:
            result["aligned"] = False
            result["issue_type"] = "check_error"
            result["issue"] = "strategy returned no signal frame"
            return result

        result["signal_len"] = len(signals)
        entry_cols = [col for col in ("entry_long", "entry_short") if col in signals.columns]
        if not entry_cols:
            result["aligned"] = False
            result["issue_type"] = "check_error"
            result["issue"] = "signal frame missing entry columns"
            return result

        entry_mask = signals[entry_cols].fillna(False).astype(bool).any(axis=1)
        if not entry_mask.any():
            return result

        signal_entry_index = _normalize_dt_index(signals.index[entry_mask])
        data_index = _normalize_dt_index(df_1m.index)
        unmapped = signal_entry_index.difference(data_index)
        if len(unmapped) > 0:
            sample = ", ".join(str(ts) for ts in list(unmapped[:3]))
            result["aligned"] = False
            result["issue_type"] = "misalignment"
            result["issue"] = f"Signal timestamps not present on 1m timeline: {sample}"
            return result

        # Mirrors post_market_audit.py: once timestamps are mappable, reindexing
        # compressed 5m/15m signals to the 1m session timeline is expected.
        if len(signals) != len(df_1m):
            _ = signals.reindex(df_1m.index, fill_value=False)

    except Exception as e:
        result["aligned"] = False
        result["issue_type"] = "check_error"
        result["issue"] = str(e)[:120]

    return result


def check_htf_bar_adequacy(strategy_id: str, params: dict) -> dict:
    """Check if executor would have enough HTF bars for EMA warmup."""
    strategy = get_strategy(strategy_id)
    base_tf = params.get("base_timeframe", "1m")
    htf_ema = int(params.get("htf_ema_period", 20))

    result = {
        "adequate": True,
        "bars_needed": 0,
        "bars_available": 0,
        "issue": None,
    }

    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1
    if not is_mtf:
        return result

    # Calculate bar_limit the executor would use
    tf_mult = TF_MINUTES.get(base_tf, 1)
    bar_limit = max(500, 100 * tf_mult)

    # V4.1.3 fix: also consider HTF warmup
    htf_minutes = max(
        TF_MINUTES.get(tf, 1)
        for tf in strategy.required_timeframes if tf != "1m"
    )
    htf_bars_needed_1m = htf_ema * 3 * htf_minutes
    bar_limit_with_fix = max(bar_limit, htf_bars_needed_1m)

    # How many HTF bars we'd get WITHOUT the fix
    htf_bars_without_fix = bar_limit // htf_minutes

    result["bars_needed"] = htf_ema
    result["bars_available"] = bar_limit_with_fix // htf_minutes
    result["bar_limit"] = bar_limit_with_fix

    # Check against the V4.1.3-fixed bar_limit
    htf_bars_with_fix = bar_limit_with_fix // htf_minutes
    if htf_bars_with_fix < htf_ema:
        result["adequate"] = False
        result["issue"] = (
            f"HTF EMA({htf_ema}) needs {htf_ema}+ {htf_minutes}m bars, "
            f"but bar_limit={bar_limit_with_fix} only gives ~{htf_bars_with_fix}"
        )

    return result


def evaluate_strategy(db, strategy_row: dict, lookback_start: datetime, lookback_end: datetime,
                      window_days: int = DEFAULT_EVAL_WINDOW_DAYS) -> dict:
    """Evaluate a single live strategy against backtest expectations."""
    sid = strategy_row["id"]
    strategy_type = strategy_row["strategy_type"]
    instrument_id = strategy_row["instrument_id"]
    symbol = instrument_id.split(".")[0]
    params = strategy_row["parameters"]

    report = {
        "id": sid,
        "name": f"#{sid} {strategy_type} {instrument_id}",
        "issues": [],
        "warnings": [],
        "ok": [],
    }

    # 1. Signal alignment check
    alignment = check_signal_alignment(strategy_row["strategy_type_id"], params, instrument_id,
                                       window_days=window_days)
    if not alignment["aligned"]:
        if alignment.get("issue_type") == "misalignment":
            report["issues"].append(f"SIGNAL MISALIGNMENT: {alignment['issue']}")
        else:
            report["warnings"].append(f"SIGNAL CHECK ERROR: {alignment['issue']}")
    elif alignment.get("issue_type") == "skipped":
        report["warnings"].append(f"SIGNAL CHECK SKIPPED: {alignment['issue']}")
    else:
        report["ok"].append("Signal alignment OK")

    # 2. HTF bar adequacy check
    htf_check = check_htf_bar_adequacy(strategy_row["strategy_type_id"], params)
    if not htf_check["adequate"]:
        report["issues"].append(f"HTF BARS INSUFFICIENT: {htf_check['issue']}")
    elif htf_check["bars_needed"] > 0:
        report["ok"].append(f"HTF bars OK ({htf_check['bars_available']} >= {htf_check['bars_needed']})")

    # 3. R:R analysis
    inst_config = get_instrument_config(symbol)
    if inst_config:
        tp_ticks = int(params.get("tp_ticks", 0))
        sl_ticks = int(params.get("sl_ticks", 0))
        if tp_ticks > 0 and sl_ticks > 0:
            rr = tp_ticks / sl_ticks
            breakeven_wr = sl_ticks / (tp_ticks + sl_ticks)
            tp_dollars = tp_ticks * inst_config["tick_size"] * inst_config["point_value"]
            sl_dollars = sl_ticks * inst_config["tick_size"] * inst_config["point_value"]

            if rr < 1.0:
                report["warnings"].append(
                    f"Negative R:R ({rr:.2f}): TP=${tp_dollars:.0f} vs SL=${sl_dollars:.0f}, "
                    f"needs >{breakeven_wr*100:.0f}% win rate"
                )
            else:
                report["ok"].append(f"R:R={rr:.2f} (breakeven {breakeven_wr*100:.0f}%)")

    # 4. Live trade analysis for period
    result = db.execute(text("""
        SELECT COUNT(*) as trades,
               SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
               SUM(CASE WHEN realized_pnl < 0 THEN 1 ELSE 0 END) as losses,
               SUM(CASE WHEN realized_pnl = 0 THEN 1 ELSE 0 END) as draws,
               COALESCE(SUM(realized_pnl), 0) as total_pnl,
               MIN(opened_at) as first_trade,
               MAX(closed_at) as last_trade
        FROM live_positions
        WHERE live_strategy_id = :sid
          AND opened_at >= :start AND opened_at < :end_dt
          AND closed_at IS NOT NULL
    """), {"sid": sid, "start": lookback_start, "end_dt": lookback_end})
    row = result.fetchone()

    trades = row[0] or 0
    wins = row[1] or 0
    losses = row[2] or 0
    total_pnl = float(row[4] or 0)

    if trades > 0:
        win_rate = wins / trades
        report["ok"].append(f"Traded {trades}x: {wins}W/{losses}L, P&L=${total_pnl:.0f}")

        # Check win rate vs breakeven
        if inst_config and tp_ticks > 0 and sl_ticks > 0:
            if win_rate < breakeven_wr and trades >= 5:
                report["warnings"].append(
                    f"Win rate {win_rate*100:.0f}% below breakeven {breakeven_wr*100:.0f}% "
                    f"({trades} trades)"
                )
    else:
        # Check days since last trade
        result2 = db.execute(text("""
            SELECT MAX(closed_at) FROM live_positions
            WHERE live_strategy_id = :sid AND closed_at IS NOT NULL
        """), {"sid": sid})
        last_trade = result2.scalar()
        if last_trade:
            days_ago = (datetime.now() - last_trade).days
            if days_ago > 3:
                report["warnings"].append(f"No trades in {days_ago} days (last: {last_trade.strftime('%Y-%m-%d')})")
            else:
                report["ok"].append(f"No trades today (last: {last_trade.strftime('%Y-%m-%d')})")
        else:
            report["warnings"].append("Never traded")

    # 5. Run backtest for signal density comparison (if data available)
    try:
        strategy = get_strategy(strategy_row["strategy_type_id"])
        loader = DataLoader()
        base_tf = params.get("base_timeframe", "1m")
        is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

        params_copy = params.copy()
        if "contract_size" in params_copy:
            del params_copy["contract_size"]

        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            # Issue #425: bound 1m before resampling (see _bound_df_window).
            df_1m = _bound_df_window(loader.get_data(symbol), window_days)
            if df_1m.empty:
                data = {tf: pd.DataFrame() for tf in tfs}
            else:
                data = {tf: (df_1m if tf == "1m" else resample_to_timeframe(df_1m, tf))
                        for tf in tfs}
        else:
            df_1m = _bound_df_window(loader.get_data(symbol), window_days)
            data = df_1m

        if not df_1m.empty:
            signals = strategy.generate_signals(data, params_copy)
            total_signals = int(signals["entry_long"].sum() + signals["entry_short"].sum())
            data_days = (df_1m.index[-1] - df_1m.index[0]).days
            if data_days > 0:
                signals_per_day = total_signals / data_days
                report["ok"].append(f"Backtest signal density: ~{signals_per_day:.1f}/day over {data_days}d")

                if trades > 0:
                    lookback_days = max((lookback_end - lookback_start).days, 1)
                    live_trades_per_day = trades / lookback_days
                    # Large divergence in frequency suggests something is off
                    if signals_per_day > 0 and live_trades_per_day > signals_per_day * 3:
                        report["warnings"].append(
                            f"Live trades ({live_trades_per_day:.1f}/day) >> "
                            f"backtest signals ({signals_per_day:.1f}/day)"
                        )
    except Exception as e:
        report["warnings"].append(f"Backtest comparison failed: {str(e)[:80]}")

    return report


def run_eval(args) -> dict:
    """Run the full evaluation and return a status dict.

    Returns: {"evaluated", "total", "partial", "reports", "lookback_start",
              "budget_overrun"}. Raises only on genuinely unexpected errors,
    which main() catches and turns into a FAILED Telegram alert.
    """
    now = datetime.now()
    lookback_end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    lookback_start = lookback_end - timedelta(days=args.days)

    print(f"Daily Live vs Backtest Evaluation")
    print(f"Period: {lookback_start.strftime('%Y-%m-%d')} to {lookback_end.strftime('%Y-%m-%d')}")
    print(f"Eval window: {args.eval_window_days}d | soft budget: {args.soft_budget_secs}s")
    print(f"{'='*70}")

    start_clock = time.monotonic()
    all_reports = []
    budget_overrun = False

    with get_db() as db:
        # Load enabled strategies
        result = db.execute(text("""
            SELECT ls.id, st.name as strategy_type, st.id as strategy_type_id,
                   w.instrument_id, w.parameters, w.base_timeframe,
                   ls.daily_pnl, ls.total_pnl
            FROM live_strategies ls
            JOIN winners w ON w.id = ls.winner_id
            JOIN strategy_types st ON st.id = w.strategy_type_id
            WHERE ls.is_enabled = true
            ORDER BY ls.id
        """))

        strategies = []
        for row in result.fetchall():
            strategies.append({
                "id": row[0],
                "strategy_type": row[1],
                "strategy_type_id": row[2],
                "instrument_id": row[3],
                "parameters": row[4],
                "base_timeframe": row[5],
                "daily_pnl": float(row[6] or 0),
                "total_pnl": float(row[7] or 0),
            })

        total = len(strategies)
        if total == 0:
            print("No enabled strategies found")
            return {"evaluated": 0, "total": 0, "partial": False, "reports": [],
                    "lookback_start": lookback_start, "budget_overrun": False}

        for strat in strategies:
            # Soft time budget (gotcha #81): stop gracefully BEFORE systemd's hard
            # SIGTERM so we still emit a partial report + a Telegram warning.
            elapsed = time.monotonic() - start_clock
            if args.soft_budget_secs > 0 and elapsed > args.soft_budget_secs:
                budget_overrun = True
                print(f"\n[SOFT BUDGET EXCEEDED at {elapsed:.0f}s after "
                      f"{len(all_reports)}/{total} strategies - emitting partial report]")
                break

            print(f"\n--- #{strat['id']} {strat['strategy_type']} {strat['instrument_id']} ---")
            report = evaluate_strategy(db, strat, lookback_start, lookback_end,
                                       window_days=args.eval_window_days)
            all_reports.append(report)

            for item in report["issues"]:
                print(f"  ❌ ISSUE: {item}")
            for item in report["warnings"]:
                print(f"  ⚠️  WARN: {item}")
            for item in report["ok"]:
                print(f"  ✅ {item}")

    partial = budget_overrun or (len(all_reports) < total)
    return {
        "evaluated": len(all_reports),
        "total": total,
        "partial": partial,
        "reports": all_reports,
        "lookback_start": lookback_start,
        "budget_overrun": budget_overrun,
    }


def build_report_message(status: dict) -> str:
    """Render the per-strategy fidelity report into a Telegram HTML message."""
    all_reports = status["reports"]
    lookback_start = status["lookback_start"]

    has_issues = any(r["issues"] for r in all_reports)
    has_warnings = any(r["warnings"] for r in all_reports)

    if status["partial"]:
        header = "⚠️ Ralph Live-Eval - PARTIAL (time budget)"
    elif has_issues:
        header = "⛔ Ralph Live - Execution Issues Detected"
    elif has_warnings:
        header = "⚠️ Ralph Live - Warnings"
    else:
        header = "✅ Ralph Live - All Strategies OK"

    lines = [f"<b>{header}</b>", f"Period: {lookback_start.strftime('%Y-%m-%d')}"]
    if status["partial"]:
        lines.append(f"Evaluated {status['evaluated']}/{status['total']} strategies "
                     f"before soft budget - RE-RUN / RAISE BUDGET")
    lines.append("")

    for r in all_reports:
        lines.append(f"<b>{r['name']}</b>")
        for item in r["issues"]:
            lines.append(f"  ❌ {item}")
        for item in r["warnings"]:
            lines.append(f"  ⚠️ {item}")
        if not r["issues"] and not r["warnings"]:
            # Just show trade summary
            trade_lines = [x for x in r["ok"] if "Traded" in x or "No trades" in x]
            for item in trade_lines:
                lines.append(f"  ✅ {item}")
        lines.append("")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Daily live vs backtest evaluation")
    parser.add_argument("--days", type=int, default=1, help="Days to look back (default: 1)")
    parser.add_argument("--no-telegram", action="store_true", help="Skip Telegram notification")
    parser.add_argument("--eval-window-days", type=int, default=DEFAULT_EVAL_WINDOW_DAYS,
                        help=f"Bound loaded data to the most recent N days "
                             f"(default: {DEFAULT_EVAL_WINDOW_DAYS}; 0 = full history)")
    parser.add_argument("--soft-budget-secs", type=int, default=DEFAULT_SOFT_BUDGET_SECS,
                        help=f"Soft time budget; emit a partial report + Telegram warning "
                             f"if exceeded (default: {DEFAULT_SOFT_BUDGET_SECS}; 0 = no budget)")
    args = parser.parse_args()

    send_alert = not args.no_telegram

    # Gotcha #81: announce STARTING so a future hang/SIGTERM is diagnosable by the
    # ABSENCE of an OK/FAILED follow-up rather than total silence.
    if send_alert:
        send_telegram("⏳ <b>Ralph Live-Eval</b> - STARTING "
                      f"(--days {args.days}, window {args.eval_window_days}d)")

    try:
        status = run_eval(args)
    except Exception as e:
        # Any unexpected failure must be LOUD, not silent.
        print(f"\n[FATAL] live-eval crashed: {e}")
        traceback.print_exc()
        if send_alert:
            send_telegram("⛔ <b>Ralph Live-Eval</b> - FAILED\n"
                          f"Crashed before producing a report:\n<code>{str(e)[:300]}</code>")
        sys.exit(1)

    message = build_report_message(status)
    print(f"\n{'='*70}")
    print(message)

    if send_alert:
        send_telegram(message)
        # Explicit OK/FAILED tail line so the run's terminal state is unambiguous.
        if status["partial"]:
            send_telegram("⚠️ <b>Ralph Live-Eval</b> - FAILED (partial, soft budget hit)\n"
                          f"Only {status['evaluated']}/{status['total']} strategies evaluated.")
        else:
            send_telegram(f"✅ <b>Ralph Live-Eval</b> - OK "
                          f"({status['evaluated']}/{status['total']} strategies)")
        print("\n[Telegram notification sent]")

    # Exit non-zero on a partial run so systemd/cron records the degradation.
    if status["partial"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
