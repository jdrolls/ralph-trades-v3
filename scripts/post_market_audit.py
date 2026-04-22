#!/usr/bin/env python3
"""
PostMarketCheck audit script — compares live trades vs backtested signals.

Usage:
    cd ~/live/ralph-trades-v3/engine
    source .venv/bin/activate
    python ../scripts/post_market_audit.py [--date YYYY-MM-DD] [--run-backtests]

Default mode: log-based classification using executor logs + DB (~5 seconds).
--run-backtests: also generates backtest signals for each strategy to enable
    full A/B/C/D/E/F/G/H divergence classification (slow, ~3-5 minutes).

Output: Structured report on stdout, categorizing each strategy's divergence.
"""
import sys
import os
import re
import argparse
import json
from datetime import datetime, date, timedelta, time as dtime
from collections import defaultdict, Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import pytz
from sqlalchemy import text

from src.database.connection import SyncSessionLocal
# NOTE: src.strategies and src.core.apex are lazy-imported inside
# generate_signals_for_strategy() — only loaded when --run-backtests is passed.

ET = pytz.timezone("America/New_York")
RESAMPLE_AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
TF_OFFSET = {"1m": "1min", "2m": "2min", "5m": "5min", "10m": "10min", "15m": "15min", "30m": "30min", "60m": "60min"}
TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}


def load_combined_data(symbol: str, target_date: date) -> pd.DataFrame:
    """Combine parquet cache + daily bar export, handling tz alignment."""
    cache_path = f"data/nt_exports/cache/{symbol}_stitched.parquet"
    daily_path = f"data/daily_bars/{target_date.strftime('%Y%m%d')}_{symbol}.parquet"

    if not os.path.exists(cache_path):
        return pd.DataFrame()
    cache = pd.read_parquet(cache_path)

    if not os.path.exists(daily_path):
        return cache

    daily = pd.read_parquet(daily_path)
    cache_tz = getattr(cache.index, "tz", None)
    daily_tz = getattr(daily.index, "tz", None)

    if cache_tz is not None and daily_tz is None:
        daily.index = daily.index.tz_localize(ET).tz_convert("UTC")
    elif cache_tz is None and daily_tz is not None:
        daily.index = daily.index.tz_convert(None)

    if not cache.empty:
        daily = daily[daily.index > cache.index[-1]]

    if daily.empty:
        return cache

    common = [c for c in cache.columns if c in daily.columns]
    return pd.concat([cache[common], daily[common]])


def generate_signals_for_strategy(strategy_type_id, instrument_id, parameters, target_date):
    """Run strategy.generate_signals() on combined data, return session entries.

    Lazy-imports src.strategies — only runs when --run-backtests is passed.
    """
    from src.strategies import get_strategy  # lazy import for performance

    symbol = instrument_id.split(".")[0]
    strategy = get_strategy(strategy_type_id)
    params = parameters.copy()
    params.pop("contract_size", None)
    base_tf = params.get("base_timeframe", "1m")

    df_1m = load_combined_data(symbol, target_date)
    if df_1m.empty:
        return None, f"No data for {symbol}"

    # V4.1.15: BT data freshness guard. If the combined feed doesn't extend past
    # the live session close for target_date, we cannot fairly classify any
    # live trade as a "phantom signal" — the BT literally has no bars for it.
    # The 2026-04-21 audit hit this: parquet cache ended 04-17 and today's
    # daily_bars export only covered MNQ/NQ through session; strategies on
    # YM/RTY/MES/CL got 0 BT signals and were falsely flagged as phantom_trades.
    _session_close = ET.localize(datetime.combine(target_date, dtime(16, 0))).astimezone(pytz.utc)
    _last_bar = df_1m.index[-1]
    if getattr(_last_bar, "tzinfo", None) is None:
        _session_close = _session_close.replace(tzinfo=None)
    if _last_bar < _session_close:
        hours_short = (_session_close - _last_bar).total_seconds() / 3600.0
        return None, f"BT_DATA_STALE: last bar {_last_bar} is {hours_short:.1f}h before session close ({_session_close})"

    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1
    if is_mtf:
        data = {"1m": df_1m}
        for tf in strategy.required_timeframes:
            if tf == "1m":
                continue
            offset = TF_OFFSET.get(tf)
            if offset:
                data[tf] = df_1m.resample(offset).agg(RESAMPLE_AGG).dropna()
    elif base_tf != "1m":
        offset = TF_OFFSET.get(base_tf)
        if offset:
            data = df_1m.resample(offset).agg(RESAMPLE_AGG).dropna()
            if len(data) < 50:
                return None, "Insufficient bars after resample"
        else:
            data = df_1m
    else:
        data = df_1m

    try:
        signals = strategy.generate_signals(data, params)
    except Exception as e:
        return None, f"Signal generation failed: {e}"

    # Reindex to 1m if needed (V5.1.4)
    if len(signals) != len(df_1m):
        signals = signals.reindex(df_1m.index, fill_value=False)

    session_start = ET.localize(datetime.combine(target_date, dtime(9, 30))).astimezone(pytz.utc)
    session_end = ET.localize(datetime.combine(target_date, dtime(16, 0))).astimezone(pytz.utc)

    if signals.index.tz is None:
        session_start = session_start.replace(tzinfo=None)
        session_end = session_end.replace(tzinfo=None)

    session_signals = signals[(signals.index >= session_start) & (signals.index <= session_end)]

    entries = []
    for ts in session_signals.index:
        row = session_signals.loc[ts]
        if row.get("entry_long", False):
            entries.append({"time": ts, "action": "Buy"})
        elif row.get("entry_short", False):
            entries.append({"time": ts, "action": "Sell"})

    return entries, None


def load_live_data(db, target_date):
    """Load enabled strategies, live positions, and orders for the target date."""
    start_dt = datetime.combine(target_date, dtime.min)
    end_dt = start_dt + timedelta(days=1)

    strats = db.execute(text("""
        SELECT ls.id, w.strategy_type_id, w.instrument_id, w.parameters::text,
               sa.name, ls.contract_size, ls.daily_loss_limit, ls.max_drawdown,
               ls.session_start, ls.session_end
        FROM live_strategies ls
        JOIN winners w ON ls.winner_id = w.id
        JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE ls.is_enabled = true
        ORDER BY ls.id
    """)).fetchall()

    positions = db.execute(text("""
        SELECT live_strategy_id, quantity, avg_entry_price, realized_pnl,
               opened_at, closed_at,
               EXTRACT(EPOCH FROM (closed_at - opened_at)) as duration_secs
        FROM live_positions
        WHERE opened_at >= :start AND opened_at < :end_dt
        ORDER BY live_strategy_id, opened_at
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()

    orders = db.execute(text("""
        SELECT live_strategy_id, status, error_message, created_at, signal_reason
        FROM live_orders
        WHERE created_at >= :start AND created_at < :end_dt
        ORDER BY live_strategy_id, created_at
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()

    return strats, positions, orders


def classify_divergence(strategy, bt_entries, live_trades, rejections, tf_minutes_val):
    """Classify the divergence into categories A-H (requires backtest signals)."""
    bt_count = len(bt_entries) if bt_entries else 0
    live_count = len(live_trades)

    if bt_count == 0 and live_count == 0:
        return "A_MATCH", "No trades in BT or live (ok)"

    # Direction comparison
    bt_dirs = [e["action"] for e in (bt_entries or [])]
    live_dirs = [t["action"] for t in live_trades]

    # Timing tolerance: within base_tf bars
    timing_tolerance_secs = tf_minutes_val * 60 * 3  # 3 bars of slack

    # Check C: flat-gate divergence (BT >> Live)
    if bt_count > live_count * 10 and live_count > 0:
        # Verify first trade timing matches within 3 bars
        if bt_entries:
            bt_first = pd.Timestamp(bt_entries[0]["time"]).tz_convert(None) if pd.Timestamp(bt_entries[0]["time"]).tzinfo else pd.Timestamp(bt_entries[0]["time"])
            live_first = pd.Timestamp(live_trades[0]["opened_at"])
            if abs((bt_first - live_first).total_seconds()) < timing_tolerance_secs * 5:
                return "C_FLAT_GATE", f"BT={bt_count} >> Live={live_count} (high-frequency strategy, flat gate expected)"

    # Check A: exact match
    if bt_count == live_count and bt_dirs == live_dirs:
        return "A_MATCH", f"BT={bt_count} Live={live_count} directions match"

    # Check F: phantom trades (live with no BT signal)
    if bt_count == 0 and live_count > 0:
        return "F_BUG_PHANTOM_TRADES", f"{live_count} live trades with 0 BT signals"

    # Check B/F: signal count close but direction mismatch
    if abs(bt_count - live_count) <= 2:
        # Check direction alignment
        mismatches = sum(1 for i in range(min(bt_count, live_count)) if bt_dirs[i] != live_dirs[i])
        if mismatches > 0:
            # Check if first trade is at session open (data-source divergence)
            if live_trades and bt_entries:
                live_first = pd.Timestamp(live_trades[0]["opened_at"])
                session_open = live_first.replace(hour=13, minute=30, second=0, microsecond=0)
                if abs((live_first - session_open).total_seconds()) < 1800:  # 30 min of open
                    return "B_DATA_SOURCE", f"Direction mismatch near session open ({mismatches} mismatches)"
            return "F_BUG_DIRECTION_MISMATCH", f"{mismatches} direction mismatches mid-session"
        return "B_DATA_SOURCE", f"BT={bt_count} Live={live_count} close (timing drift)"

    # Live > BT significantly (possible dedup issue)
    if live_count > bt_count + 2:
        return "F_BUG_EXTRA_TRADES", f"Live={live_count} > BT={bt_count} (dedup failure?)"

    # BT > Live, not grid-like
    if bt_count > live_count:
        return "D_RISK_GATE", f"BT={bt_count} > Live={live_count} (risk gates suppressed {bt_count - live_count})"

    return "UNKNOWN", f"BT={bt_count} Live={live_count} uncategorized"


def classify_strategy_log_based(strategy_id, strategy_type_id, instrument_id, live_trades, rejections, log_info):
    """Log-based classification — uses executor logs + DB, no backtest signal generation.

    Less precise than full backtest comparison but runs in milliseconds per strategy.
    Use --run-backtests for A/B/C/D/E/F/G/H classification.
    """
    live_count = len(live_trades)
    total_pnl = sum(t["pnl"] for t in live_trades)

    # G: persistent data quality issues
    data_unavail_count = sum(1 for r in rejections if r and "Market data unavailable" in r)
    if data_unavail_count >= 2 and live_count == 0:
        return "G_DATA_QUALITY", f"Market data unavailable ({data_unavail_count} rejections, 0 fills)"

    # D: emergency_disabled (max_drawdown) from log
    if strategy_id in log_info.get("emergency_disabled_strategy_ids", set()):
        return "D_RISK_GATE", "emergency_disabled — max_drawdown exceeded at session open"

    # D: daily_loss_limit from log
    if strategy_id in log_info.get("daily_loss_limit_strategy_ids", set()):
        if live_count == 0:
            return "D_RISK_GATE", "daily_loss_limit hit (no new entries)"
        return "D_RISK_GATE", f"daily_loss_limit hit mid-session after {live_count} trade(s)"

    if live_count == 0:
        return "D_RISK_GATE", "no trades — max_positions or session gate (no log evidence of bug)"

    # Strategy had trades — summarize but note no BT comparison available
    avg_dur = sum(t["duration_secs"] for t in live_trades) / live_count if live_count else 0
    return "LIVE_NO_BT", (
        f"{live_count} trade(s), pnl=${total_pnl:,.2f}, avg_dur={avg_dur:.0f}s "
        f"(pass --run-backtests for A/B/C/D/E/F/G/H classification)"
    )


def parse_executor_logs(ssh_date_str):
    """Parse today's executor logs for gate/dedup/rejection events.

    This runs on the VPS where the script is executed, so the log file is local.
    Also extracts per-strategy IDs for emergency_disabled and daily_loss_limit events.
    """
    import subprocess
    log_file = os.path.expanduser("~/live/ralph-trades-v3/engine/live-executor.log")
    if not os.path.exists(log_file):
        return {}

    patterns = {
        "risk_block_breakdown": [],
        "order_rejected": [],
        "signal_bar_dedup_skip": 0,
        "ibkr_stale_bars_detected": 0,
        "session_close_flattening": 0,
        "post_session_sweep_flattening": 0,
        "flatten_failed_after_retries": 0,
        "daily_loss_limit_hit": [],
        "max_drawdown_hit": [],
        # Per-strategy ID sets — used for log-based classification
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
    }

    try:
        result = subprocess.run(
            ["grep", ssh_date_str, log_file],
            capture_output=True, text=True, timeout=30,
        )
        for line in result.stdout.splitlines():
            if "risk_block_breakdown" in line:
                patterns["risk_block_breakdown"].append(line)
            elif "order_rejected" in line:
                patterns["order_rejected"].append(line)
            elif "signal_bar_dedup_skip" in line:
                patterns["signal_bar_dedup_skip"] += 1
            elif "ibkr_stale_bars_detected" in line:
                patterns["ibkr_stale_bars_detected"] += 1
            elif "session_close_flattening" in line:
                patterns["session_close_flattening"] += 1
            elif "post_session_sweep_flattening" in line:
                patterns["post_session_sweep_flattening"] += 1
            elif "flatten_failed_after_retries" in line:
                patterns["flatten_failed_after_retries"] += 1
            elif "daily_loss_limit_hit" in line:
                patterns["daily_loss_limit_hit"].append(line)
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["daily_loss_limit_strategy_ids"].add(int(m.group(1)))
            elif "max_drawdown_hit_disabling" in line:
                patterns["max_drawdown_hit"].append(line)
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["emergency_disabled_strategy_ids"].add(int(m.group(1)))
    except Exception as e:
        print(f"Log parse failed: {e}", file=sys.stderr)

    # Aggregate risk_block_breakdown by reason
    risk_reasons = Counter()
    for line in patterns["risk_block_breakdown"]:
        # Extract the dict from the log line
        if "{" in line and "}" in line:
            try:
                dict_str = line[line.index("{"):line.rindex("}") + 1]
                d = eval(dict_str)  # safe: controlled log format
                for reason, count in d.items():
                    risk_reasons[reason] += count
            except Exception:
                pass
    patterns["_risk_reasons_aggregate"] = dict(risk_reasons)

    return patterns


def check_preflight(target_date):
    """Run preflight checks. Returns (passed, warnings)."""
    warnings = []

    # Check 1: daily bars exported
    daily_dir = "data/daily_bars"
    if os.path.exists(daily_dir):
        today_str = target_date.strftime("%Y%m%d")
        today_files = [f for f in os.listdir(daily_dir) if f.startswith(today_str)]
        if len(today_files) < 15:
            warnings.append(f"Only {len(today_files)} daily bar files for {today_str} (expected ≥15)")
    else:
        warnings.append("daily_bars directory not found")

    # Check 2: parquet cache freshness
    cache_dir = "data/nt_exports/cache"
    if os.path.exists(cache_dir):
        cache_files = [f for f in os.listdir(cache_dir) if f.endswith("_stitched.parquet")]
        stale_count = 0
        import time as _t
        for f in cache_files:
            fpath = os.path.join(cache_dir, f)
            age_days = (_t.time() - os.path.getmtime(fpath)) / 86400
            if age_days > 7:
                stale_count += 1
        if stale_count > 0:
            warnings.append(f"{stale_count} parquet cache files > 7 days old")

    # Check 3: contract roll detection (simple calendar check)
    # Quarterly: Mar/Jun/Sep/Dec 14th ±2 days
    # Monthly: 25th of any month ±2 days
    d = target_date
    near_quarterly = d.month in (3, 6, 9, 12) and abs(d.day - 14) <= 2
    near_monthly = abs(d.day - 25) <= 2
    if near_quarterly:
        warnings.append(f"QUARTERLY CONTRACT ROLL WEEK: {d} — direction mismatches may be data artifacts")
    if near_monthly:
        warnings.append(f"MONTHLY CONTRACT ROLL WEEK: {d} — NG/CL/HG/PL direction mismatches may be data artifacts")

    return warnings


def load_crosstrade_rejections_by_account(target_date: date) -> dict:
    """Query CrossTrade for rejected orders and group by account.

    Distinct from DB rejections (which only capture Ralph's direct sim-account
    orders). CrossTrade sees ALL copy-trade rejections on prop firm accounts,
    which the DB never records. This is what caught today's silent Apex/MFFU
    failures invisible to the sim-account audit.

    Returns {account_name: [{instrument, error, action, time}, ...]}
    """
    try:
        import asyncio
        from src.crosstrade.client import CrossTradeClient
        from dotenv import load_dotenv
        load_dotenv()
        client = CrossTradeClient()

        async def _fetch():
            return await client.get_orders()

        orders = asyncio.run(_fetch())
    except Exception as e:
        return {"__error__": str(e)[:200]}

    by_acct = defaultdict(list)
    target_str = target_date.isoformat()
    for o in orders:
        if o.get("orderState") != "Rejected":
            continue
        t = o.get("time", "")
        # CrossTrade returns ISO format like "2026-04-20T15:30:00Z"
        if not t.startswith(target_str):
            continue
        acct = o.get("account", "?")
        by_acct[acct].append({
            "instrument": o.get("instrument", ""),
            "action": o.get("orderAction", ""),
            "native_error": o.get("nativeError", "")[:200],
            "time": t,
        })
    return dict(by_acct)


def detect_contract_roll_days(target_date: date, instruments: list) -> list:
    """Flag instruments that rolled (or are rolling) within ±2 days of target_date.

    Compares _get_front_month_mmyy output across a 5-day window. Roll-day
    divergence in live-vs-BT is expected — don't treat as a bug.
    """
    try:
        from src.crosstrade.trading import _get_front_month_mmyy
    except Exception:
        return []

    from datetime import datetime as _dt, timedelta as _td
    rolls = []
    for base in set(i.split(".")[0] for i in instruments):
        prev_mmyy = None
        prev_day = None
        for offset in range(-2, 3):
            check = _dt.combine(target_date + _td(days=offset), dtime.min)
            mmyy = _get_front_month_mmyy(base, check)
            if prev_mmyy is not None and mmyy != prev_mmyy:
                rolls.append({
                    "base": base,
                    "from_contract": prev_mmyy,
                    "to_contract": mmyy,
                    "roll_between": f"{prev_day.isoformat()} -> {(target_date + _td(days=offset)).isoformat()}",
                })
            prev_mmyy = mmyy
            prev_day = target_date + _td(days=offset)
    return rolls


def main():
    parser = argparse.ArgumentParser(description="PostMarketCheck audit script")
    parser.add_argument("--date", type=str, default=None,
                        help="Audit date YYYY-MM-DD (default: today)")
    parser.add_argument("--run-backtests", action="store_true",
                        help="Run backtest signal generation per strategy for full A/B/C/D/E/F/G/H "
                             "classification. Slow (~3-5 min). Default: log-based classification only.")
    args = parser.parse_args()

    target_date = date.fromisoformat(args.date) if args.date else date.today()
    mode_label = "FULL (backtests)" if args.run_backtests else "LOG-BASED (fast)"

    print("=" * 80)
    print(f"POST-MARKET AUDIT — {target_date}  [{mode_label}]")
    print("=" * 80)

    # Preflight
    warnings = check_preflight(target_date)
    if warnings:
        print("\nPREFLIGHT WARNINGS:")
        for w in warnings:
            print(f"  ⚠ {w}")
    else:
        print("\nPREFLIGHT: All checks passed ✓")

    # Contract-roll awareness — G flag: divergence on roll days is expected
    db_pre = SyncSessionLocal()
    try:
        active_instruments = [r[0] for r in db_pre.execute(text(
            "SELECT DISTINCT w.instrument_id FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id WHERE ls.is_enabled = true"
        )).fetchall()]
    finally:
        db_pre.close()

    roll_events = detect_contract_roll_days(target_date, active_instruments)
    if roll_events:
        print("\nCONTRACT ROLL EVENTS (±2 days)")
        print("  ℹ Signal divergence on these instruments is EXPECTED, not a bug:")
        for r in roll_events:
            print(f"    {r['base']}: {r['from_contract']} -> {r['to_contract']} ({r['roll_between']})")
        rolled_instruments = {r['base'] for r in roll_events}
    else:
        rolled_instruments = set()

    db = SyncSessionLocal()
    try:
        strats, positions, orders = load_live_data(db, target_date)
    finally:
        db.close()

    # Build position map
    pos_map = defaultdict(list)
    for p in positions:
        pos_map[p[0]].append({
            "action": "Buy" if p[1] > 0 else "Sell",
            "quantity": p[1],
            "entry_price": float(p[2]),
            "pnl": float(p[3]) if p[3] else 0,
            "opened_at": p[4],
            "closed_at": p[5],
            "duration_secs": float(p[6]) if p[6] else 0,
        })

    # Build rejection map
    rej_map = defaultdict(list)
    for o in orders:
        if o[1] == "Rejected":
            rej_map[o[0]].append(o[2])

    # Parse executor logs
    log_info = parse_executor_logs(target_date.isoformat())

    if args.run_backtests:
        print(f"\n⏳ Running backtest signal generation for {len(strats)} strategies...")
        print(f"   (this may take 3-5 minutes — use without --run-backtests for fast mode)")

    print(f"\nSESSION SUMMARY")
    print(f"  Enabled strategies: {len(strats)}")
    print(f"  Strategies with trades: {len([s for s in strats if pos_map.get(s[0])])}")
    print(f"  Total live trades: {sum(len(v) for v in pos_map.values())}")
    print(f"  Total live P&L: ${sum(t['pnl'] for v in pos_map.values() for t in v):,.2f}")
    print(f"  Signal dedup skips: {log_info.get('signal_bar_dedup_skip', 0)}")
    print(f"  IBKR stale bar events: {log_info.get('ibkr_stale_bars_detected', 0)}")
    print(f"  Session flattens: {log_info.get('session_close_flattening', 0)}")
    print(f"  Post-session sweep flattens: {log_info.get('post_session_sweep_flattening', 0)}")
    print(f"  Flatten failures: {log_info.get('flatten_failed_after_retries', 0)}")

    if log_info.get("emergency_disabled_strategy_ids"):
        ids = sorted(log_info["emergency_disabled_strategy_ids"])
        print(f"  Emergency-disabled strategies: {ids}")
    if log_info.get("daily_loss_limit_strategy_ids"):
        ids = sorted(log_info["daily_loss_limit_strategy_ids"])
        print(f"  Daily-loss-limit-hit strategies: {ids}")

    risk_reasons = log_info.get("_risk_reasons_aggregate", {})
    if risk_reasons:
        print(f"\nRISK GATE IMPACT")
        for reason, count in sorted(risk_reasons.items(), key=lambda x: -x[1]):
            print(f"  {reason}: {count}")

    print(f"\nDIVERGENCE CLASSIFICATION")

    categories = defaultdict(list)
    for s in strats:
        sid, stype, instr = s[0], s[1], s[2]
        params = json.loads(s[3])
        account = s[4]

        live_trades = pos_map.get(sid, [])
        rejections = rej_map.get(sid, [])

        if args.run_backtests:
            # Full mode: generate backtest signals and compare
            try:
                entries, error = generate_signals_for_strategy(stype, instr, params, target_date)
            except Exception as e:
                error = str(e)[:60]
                entries = None

            if error and "No data" in error:
                cat = "G_DATA_QUALITY"
                explanation = error
            elif error and error.startswith("BT_DATA_STALE"):
                # V4.1.15: BT feed doesn't cover today's session — cannot classify.
                # Prevents false "phantom_trades" reports when weekly backfill is
                # behind. Surface loudly so the operator knows to backfill.
                cat = "G_DATA_QUALITY"
                explanation = error
            elif error:
                cat = "ERROR"
                explanation = f"BT failed: {error}"
            else:
                base_tf = params.get("base_timeframe", "1m")
                tf_mins = TF_MINUTES.get(base_tf, 1)
                cat, explanation = classify_divergence(s, entries, live_trades, rejections, tf_mins)
                # G: downgrade F_BUG to B_DATA_SOURCE if the instrument rolled today
                # (contract-roll divergence is expected, not an executor bug)
                base_sym = instr.split(".")[0]
                if base_sym in rolled_instruments and cat.startswith("F_"):
                    cat = "B_DATA_SOURCE"
                    explanation = f"[ROLL DAY] {explanation} — expected divergence across contract change"
        else:
            # Log-based mode: fast classification from logs + DB
            entries = None
            cat, explanation = classify_strategy_log_based(
                sid, stype, instr, live_trades, rejections, log_info
            )

        categories[cat].append({
            "id": sid, "type": stype, "instr": instr, "account": account,
            "bt_count": len(entries) if entries else None,
            "live_count": len(live_trades),
            "live_pnl": sum(t["pnl"] for t in live_trades),
            "rejections": len(rejections),
            "explanation": explanation,
            "bt_entries": entries,
            "live_trades": live_trades,
        })

    # Summary
    all_cats = [
        "A_MATCH", "B_DATA_SOURCE", "C_FLAT_GATE", "D_RISK_GATE", "E_DEDUP",
        "F_BUG_PHANTOM_TRADES", "F_BUG_DIRECTION_MISMATCH", "F_BUG_EXTRA_TRADES",
        "G_DATA_QUALITY", "H_PARAMETER_RACE", "LIVE_NO_BT", "UNKNOWN", "ERROR",
    ]
    for cat in all_cats:
        count = len(categories.get(cat, []))
        if count > 0:
            marker = "⚠" if cat.startswith("F_") or cat == "UNKNOWN" else " "
            print(f"  {marker} {cat:30} {count} strategies")

    if not args.run_backtests and categories.get("LIVE_NO_BT"):
        print(f"\n  ℹ {len(categories['LIVE_NO_BT'])} strategies classified as LIVE_NO_BT.")
        print(f"    Run with --run-backtests for full divergence analysis.")

    # Bugs (Category F) detail
    bug_cats = [c for c in categories if c.startswith("F_")]
    if bug_cats:
        print(f"\nEXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX")
        for cat in bug_cats:
            for item in categories[cat]:
                print(f"  [{cat}] Strategy {item['id']} ({item['type']} on {item['instr']}, {item['account']})")
                print(f"    {item['explanation']}")
                if item["bt_entries"]:
                    for e in item["bt_entries"][:5]:
                        print(f"      BT: {e['action']} @ {e['time']}")
                for t in item["live_trades"][:5]:
                    print(f"      Live: {t['action']} @ {t['opened_at']} pnl={t['pnl']:.2f}")

    # Tight-SL churn detection
    print(f"\nTIGHT-SL CHURN DETECTION")
    churn_found = False
    for cat_list in categories.values():
        for item in cat_list:
            if item["live_count"] >= 3:
                avg_duration = sum(t["duration_secs"] for t in item["live_trades"]) / item["live_count"]
                if avg_duration < 60:
                    churn_found = True
                    print(f"  ⚠ Strategy {item['id']} ({item['type']} on {item['instr']}): avg duration {avg_duration:.0f}s")
    if not churn_found:
        print(f"  ✓ No tight-SL churn detected")

    # Rejection summary (DB-side — sim accounts only)
    total_rejections = sum(len(rej_map.get(s[0], [])) for s in strats)
    if total_rejections > 0:
        print(f"\nREJECTIONS — DB (sim-account orders, {total_rejections} total)")
        for sid, errors in rej_map.items():
            error_counts = Counter(errors)
            for err, cnt in error_counts.items():
                cat_label = "G_DATA_QUALITY" if err and "Market data unavailable" in err else "transient"
                print(f"  Strategy {sid}: {cnt}x — {err}  [{cat_label}]")

    # CrossTrade-side rejections — catches silent copy failures on prop accounts
    # that the DB never sees (Apex CL MAY, MFFU MNQ, etc.)
    ct_rej = load_crosstrade_rejections_by_account(target_date)
    if "__error__" in ct_rej:
        print(f"\nREJECTIONS — CrossTrade fetch failed: {ct_rej['__error__']}")
    elif ct_rej:
        total_ct = sum(len(v) for v in ct_rej.values())
        print(f"\nREJECTIONS — CrossTrade (BY ACCOUNT, {total_ct} total)")
        prop_prefixes = ("APEX", "MFFU", "TDFY", "BLX", "LCDEV")
        for acct, rejs in sorted(ct_rej.items(), key=lambda x: -len(x[1])):
            is_prop = any(acct.startswith(p) for p in prop_prefixes)
            flag = "🚨 PROP-FIRM" if is_prop else "sim"
            print(f"  [{flag}] {acct}: {len(rejs)} rejections")
            # Show distinct error messages
            by_err = defaultdict(int)
            for r in rejs:
                by_err[(r['instrument'], r['native_error'][:80])] += 1
            for (instr, err), cnt in sorted(by_err.items(), key=lambda x: -x[1])[:3]:
                print(f"      {cnt}x {instr} — {err}")
    else:
        print(f"\nREJECTIONS — CrossTrade: none today ✓")

    # Per-strategy P&L table
    print(f"\nPER-STRATEGY SUMMARY")
    print(f"  {'ID':>4}  {'Type':<16}  {'Instrument':<12}  {'Trades':>6}  {'P&L':>10}  {'Rejections':>10}  Category")
    print(f"  {'-'*4}  {'-'*16}  {'-'*12}  {'-'*6}  {'-'*10}  {'-'*10}  {'-'*20}")
    for cat_list in categories.values():
        for item in sorted(cat_list, key=lambda x: x["id"]):
            bt_label = f"bt={item['bt_count']}" if item["bt_count"] is not None else "no-bt"
            print(
                f"  {item['id']:>4}  {item['type']:<16}  {item['instr']:<12}  "
                f"{item['live_count']:>6}  {item['live_pnl']:>10.2f}  {item['rejections']:>10}  "
                f"{item['explanation'][:45]}"
            )

    # Recommendations
    print(f"\nRECOMMENDATIONS")
    recs = []

    if bug_cats:
        recs.append("SYSTEM: Investigate Category F bugs in executor code — see detail above")
    for item in categories.get("F_BUG_EXTRA_TRADES", []):
        recs.append(f"SYSTEM: Strategy {item['id']} signal-bar dedup may have failed — check logs for signal_bar_dedup_skip events")
    for item in categories.get("F_BUG_PHANTOM_TRADES", []):
        recs.append(f"SYSTEM: Strategy {item['id']} produced phantom trades — check executor state machine")
    for item in categories.get("F_BUG_DIRECTION_MISMATCH", []):
        recs.append(f"DATA: Strategy {item['id']} has mid-session direction divergence — check IBKR vs NT data for this instrument")

    if total_rejections > 5:
        recs.append(f"OPS: {total_rejections} rejections today — check CrossTrade/NinjaTrader account config")

    if log_info.get("flatten_failed_after_retries", 0) > 0:
        recs.append(f"CRITICAL: {log_info['flatten_failed_after_retries']} flatten failures — orphaned positions possible")

    for sid in sorted(log_info.get("emergency_disabled_strategy_ids", set())):
        recs.append(f"OPS: Strategy {sid} is emergency-disabled (max_drawdown exceeded) — will re-disable on restart. Consider replacing winner.")

    if not recs:
        recs.append("No actionable issues found — executor is running faithfully")

    for i, r in enumerate(recs, 1):
        print(f"  {i}. {r}")

    print("\n" + "=" * 80)


if __name__ == "__main__":
    main()
