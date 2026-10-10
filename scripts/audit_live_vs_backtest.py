#!/usr/bin/env python3
"""
Audit: Live Executor Trades vs Backtest Signals for a Single Day

For each enabled live strategy:
1. Load today's 1m market data
2. Generate signals using the strategy's parameters
3. Run vectorized backtest to get expected trades
4. Compare with actual live_positions from the DB
5. Report discrepancies (missed trades, extra trades, timing differences)

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/audit_live_vs_backtest.py [--date 2026-04-09] [--strategy-id 5]
"""

import sys
import os
import argparse
import json
from datetime import datetime, timedelta, date, time as dtime
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.database.connection import get_db, SyncSessionLocal
from src.data.loader import DataLoader
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import ApexPhaseSimulator

TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}


def get_instrument_config(symbol: str) -> dict:
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    from src.backtest.execution_profile import build_instrument_backtest_config
    return build_instrument_backtest_config(
        base, apex_cfg, slippage_eta=0.1, historical_replay=True
    )


def get_live_strategies(db):
    """Get all enabled live strategies with their parameters."""
    result = db.execute(text("""
        SELECT ls.id, ls.winner_id, w.strategy_type_id, w.instrument_id,
               w.parameters, sa.name as account, ls.contract_size,
               ls.session_start, ls.session_end, ls.daily_pnl, ls.total_pnl,
               st.name as strategy_name,
               -- #2178: same firm resolution as the executor's prop_firms /
               -- has_real_prop_account (every non-terminal prop row, no
               -- account_name filter; a NULL firm is kept as unresolvable).
               COALESCE((
                   SELECT array_agg(DISTINCT pfa.firm)
                   FROM prop_farm_accounts pfa
                   WHERE pfa.sim_account_id = sa.id
                     AND pfa.status IN ('eval', 'eval_passed', 'pa_pending',
                                        'pa_active', 'funded', 'payout_received')
               ), ARRAY[]::text[]) AS prop_firms,
               EXISTS (
                   SELECT 1 FROM prop_farm_accounts pfa
                   WHERE pfa.sim_account_id = sa.id
                     AND pfa.status IN ('eval', 'eval_passed', 'pa_pending',
                                        'pa_active', 'funded', 'payout_received')
               ) AS has_real_prop_account
        FROM live_strategies ls
        JOIN winners w ON ls.winner_id = w.id
        JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        JOIN strategy_types st ON w.strategy_type_id = st.id
        WHERE ls.is_enabled = true
        ORDER BY ls.id
    """))
    rows = result.fetchall()
    columns = result.keys()
    return [dict(zip(columns, row)) for row in rows]


def get_live_positions(db, strategy_id: int, target_date: date):
    """Get actual live positions for a strategy on a given date."""
    start = datetime.combine(target_date, dtime.min)
    end = start + timedelta(days=1)
    result = db.execute(text("""
        SELECT lp.id, lp.quantity, lp.avg_entry_price, lp.realized_pnl,
               lp.opened_at, lp.closed_at
        FROM live_positions lp
        WHERE lp.live_strategy_id = :sid
          AND lp.opened_at >= :start AND lp.opened_at < :end_dt
        ORDER BY lp.opened_at
    """), {"sid": strategy_id, "start": start, "end_dt": end})
    rows = result.fetchall()
    columns = result.keys()
    return [dict(zip(columns, row)) for row in rows]


def get_live_orders(db, strategy_id: int, target_date: date):
    """Get live orders (including rejected) for a strategy on a given date."""
    start = datetime.combine(target_date, dtime.min)
    end = start + timedelta(days=1)
    result = db.execute(text("""
        SELECT lo.id, lo.order_type, lo.action, lo.quantity,
               lo.avg_fill_price, lo.status, lo.created_at, lo.signal_reason, lo.error_message
        FROM live_orders lo
        WHERE lo.live_strategy_id = :sid
          AND lo.created_at >= :start AND lo.created_at < :end_dt
        ORDER BY lo.created_at
    """), {"sid": strategy_id, "start": start, "end_dt": end})
    rows = result.fetchall()
    columns = result.keys()
    return [dict(zip(columns, row)) for row in rows]


def audit_data_end_utc(target_date: date, exit_session) -> datetime:
    """#2178: last 1m bar label fed to the audit backtest (naive UTC).

    Bars stop AT the live forced-flatten minute (``forced_exit_flatten_time``),
    not the session close one minute later, so the backtest's DATA_END exit
    lands on the same bar as the live flatten (e.g. 16:44 for Tradeify).
    """
    import pytz
    from src.live.session import forced_exit_flatten_time

    eastern = pytz.timezone("America/New_York")
    end_et = eastern.localize(datetime.combine(target_date, forced_exit_flatten_time(exit_session)))
    return end_et.astimezone(pytz.utc).replace(tzinfo=None)


def run_backtest_for_strategy(strategy_info: dict, target_date: date):
    """Run backtest for a single strategy on the target date."""
    strategy_type_id = strategy_info["strategy_type_id"]
    instrument_id = strategy_info["instrument_id"]
    symbol = instrument_id.split(".")[0]
    params = strategy_info["parameters"]

    # Get instrument config
    inst_config = get_instrument_config(symbol)
    if not inst_config:
        return None, f"No instrument config for {symbol}"

    # Load strategy
    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return None, f"Strategy not found: {e}"

    # Load data
    loader = DataLoader()
    base_tf = params.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    params_copy = params.copy()
    params_copy.pop("contract_size", None)

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return None, f"Data load failed: {e}"

    if df_1m.empty:
        return None, f"No data for {symbol}"

    # Filter to target date (RTH: 09:30-16:00 ET = 13:30-20:00 UTC)
    import pytz
    eastern = pytz.timezone("America/New_York")

    session_start_et = eastern.localize(datetime.combine(target_date, dtime(9, 30)))
    session_end_et = eastern.localize(datetime.combine(target_date, dtime(16, 0)))
    session_start_utc = session_start_et.astimezone(pytz.utc).replace(tzinfo=None)
    session_end_utc = session_end_et.astimezone(pytz.utc).replace(tzinfo=None)
    # #2178: the window is ENTRY-ONLY in faithful mode; positions are held to the
    # executor's forced-exit close (16:59 ET, or the seat's prop-firm flat-by
    # deadline, or the legacy session_end for an undeclared firm), so the backtest
    # needs bars through that close. Same helper and firm table the executor uses.
    from src.config import get_settings
    from src.core.firm_configs import FIRM_FLAT_BY_ET
    from src.live.session import exit_session_for, get_session_config
    exit_session = exit_session_for(
        get_session_config(
            strategy_info.get("session_start") or dtime(9, 30),
            strategy_info.get("session_end") or dtime(16, 0),
        ),
        backtest_faithful=getattr(get_settings(), "ralph_live_backtest_faithful", False) is True,
        firms=list(strategy_info.get("prop_firms") or []),
        declared_flat_by_et=FIRM_FLAT_BY_ET,
        has_prop_account=bool(strategy_info.get("has_real_prop_account")),
    )
    data_end_utc = audit_data_end_utc(target_date, exit_session)

    # For signal generation we need warmup data before the session
    # Use last 5 days for indicator warmup
    warmup_days = 5
    data_start = datetime.combine(target_date, dtime.min) - timedelta(days=warmup_days)

    # Make timestamps tz-aware if data index is tz-aware
    def make_ts(dt, tz_aware_index):
        ts = pd.Timestamp(dt)
        if hasattr(tz_aware_index, 'tz') and tz_aware_index.tz is not None:
            ts = ts.tz_localize(tz_aware_index.tz)
        return ts

    if isinstance(data, dict):
        data_filtered = {}
        for tf, df in data.items():
            ts_start = make_ts(data_start, df.index)
            ts_end = make_ts(data_end_utc, df.index)
            mask = (df.index >= ts_start) & (df.index <= ts_end)
            data_filtered[tf] = df.loc[mask]
        df_1m_filtered = data_filtered.get("1m", pd.DataFrame())
    else:
        ts_start = make_ts(data_start, df_1m.index)
        ts_end = make_ts(data_end_utc, df_1m.index)
        mask = (df_1m.index >= ts_start) & (df_1m.index <= ts_end)
        df_1m_filtered = df_1m.loc[mask]
        data_filtered = df_1m_filtered

    if df_1m_filtered.empty:
        return None, f"No data for {symbol} on {target_date}"

    # Generate signals
    try:
        signals = strategy.generate_signals(data_filtered, params_copy)
    except Exception as e:
        return None, f"Signal generation failed: {e}"

    # V5.1.4: Reindex signals to 1m if needed
    if len(signals) != len(df_1m_filtered):
        signals = signals.reindex(df_1m_filtered.index, fill_value=False)

    # Run backtest
    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(df_1m_filtered, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks)
    except Exception as e:
        return None, f"Backtest run failed: {e}"

    if trades_df is None or trades_df.empty:
        return pd.DataFrame(), None

    # Filter trades to only those that entered during today's session
    if not trades_df.empty and "EntryTime" in trades_df.columns:
        entry_times = pd.to_datetime(trades_df["EntryTime"])
        ts_sess_start = pd.Timestamp(session_start_utc)
        ts_sess_end = pd.Timestamp(session_end_utc)
        if entry_times.dt.tz is not None:
            ts_sess_start = ts_sess_start.tz_localize(entry_times.dt.tz)
            ts_sess_end = ts_sess_end.tz_localize(entry_times.dt.tz)
        session_mask = (entry_times >= ts_sess_start) & (entry_times <= ts_sess_end)
        trades_df = trades_df[session_mask].reset_index(drop=True)

    return trades_df, None


def classify_attempted_order_outcomes(live_orders):
    """Classify persisted entry attempts without mistaking them for fills.

    A broker timeout is not evidence of a fill, and a later ``Discarded`` row
    is evidence of an attempted order whose reconciliation found no fill.  In
    either case a zero-position day cannot establish no-trade parity.  A
    persisted fill price is the durable fill evidence available to this narrow
    audit; it deliberately wins over a stale status transition.
    """
    outcomes = []
    for order in live_orders:
        status = str(order.get("status") or "").strip().lower()
        if order.get("avg_fill_price") is not None or status == "filled":
            outcomes.append("verified_broker_fill")
        elif status == "unknown":
            outcomes.append("attempted_unverified")
        elif status == "discarded":
            outcomes.append("attempted_confirmed_no_fill")
    return outcomes


def compare_trades(strategy_info, bt_trades, live_positions, live_orders):
    """Compare backtest trades with actual live positions."""
    attempted_outcomes = classify_attempted_order_outcomes(live_orders)
    unverified_attempts = sum(
        outcome in {"attempted_unverified", "attempted_confirmed_no_fill"}
        for outcome in attempted_outcomes
    )
    report = {
        "strategy_id": strategy_info["id"],
        "strategy_name": strategy_info["strategy_name"],
        "instrument": strategy_info["instrument_id"],
        "account": strategy_info["account"],
        "contract_size": strategy_info["contract_size"],
        "bt_trade_count": len(bt_trades) if bt_trades is not None and not bt_trades.empty else 0,
        "live_trade_count": len(live_positions),
        "live_order_count": len(live_orders),
        "attempted_order_outcomes": attempted_outcomes,
        "unverified_attempt_count": unverified_attempts,
        "rejected_orders": sum(1 for o in live_orders if o.get("status") == "Rejected"),
        "live_pnl": sum(float(p.get("realized_pnl") or 0) for p in live_positions),
        "bt_pnl": 0,
        "discrepancies": [],
        "notes": [],
    }

    if bt_trades is not None and not bt_trades.empty and "Profit" in bt_trades.columns:
        report["bt_pnl"] = float(bt_trades["Profit"].sum())

    # Count rejected orders
    rejected = [o for o in live_orders if o.get("status") == "Rejected"]
    if rejected:
        report["notes"].append(f"{len(rejected)} rejected orders")

    # Compare trade counts. An entry attempt with an Unknown/Discarded outcome
    # is not a position, but it is material execution evidence. Never let it
    # collapse into a clean no-trade result merely because reconciliation found
    # no persisted position.
    bt_count = report["bt_trade_count"]
    live_count = report["live_trade_count"]

    if unverified_attempts:
        unknown_count = attempted_outcomes.count("attempted_unverified")
        confirmed_no_fill_count = attempted_outcomes.count("attempted_confirmed_no_fill")
        report["discrepancies"].append(
            "ATTEMPTED EXECUTION NOT CLEAN: "
            f"{unknown_count} unverified outcome(s), "
            f"{confirmed_no_fill_count} confirmed-flat/no-fill attempt(s); "
            "inspect broker reconciliation and candidate signal evidence"
        )
    elif bt_count == 0 and live_count == 0:
        report["notes"].append("No trades in backtest or live — consistent")
    elif bt_count > 0 and live_count == 0:
        report["discrepancies"].append(f"MISSED ALL: Backtest had {bt_count} trades, live had 0")
    elif bt_count == 0 and live_count > 0:
        report["discrepancies"].append(f"EXTRA TRADES: Live had {live_count} trades, backtest had 0")
    elif abs(bt_count - live_count) > max(1, bt_count * 0.3):
        report["discrepancies"].append(
            f"COUNT MISMATCH: Backtest={bt_count}, Live={live_count} "
            f"(diff={abs(bt_count - live_count)})"
        )
    else:
        report["notes"].append(f"Trade counts close: BT={bt_count}, Live={live_count}")

    # Compare directions if we have both
    if bt_trades is not None and not bt_trades.empty and live_positions:
        bt_directions = []
        if "Direction" in bt_trades.columns:
            bt_directions = bt_trades["Direction"].tolist()

        live_directions = []
        for p in live_positions:
            qty = p.get("quantity", 0)
            if isinstance(qty, str):
                qty = float(qty)
            live_directions.append("Long" if qty > 0 else "Short")

        # Compare first few trades for direction match
        for i in range(min(len(bt_directions), len(live_directions))):
            bt_dir = "Long" if bt_directions[i] == 1 else "Short"
            if bt_dir != live_directions[i]:
                report["discrepancies"].append(
                    f"Trade #{i+1} direction mismatch: BT={bt_dir}, Live={live_directions[i]}"
                )

    # Compare P&L magnitude
    if report["bt_pnl"] != 0 and report["live_pnl"] != 0:
        # Scale BT P&L by contract_size
        contract_size = float(strategy_info.get("contract_size", 1))
        scaled_bt_pnl = report["bt_pnl"] * contract_size
        pnl_diff = abs(scaled_bt_pnl - report["live_pnl"])
        if pnl_diff > abs(scaled_bt_pnl) * 0.5 and pnl_diff > 50:
            report["discrepancies"].append(
                f"P&L divergence: BT=${scaled_bt_pnl:.0f} (scaled), Live=${report['live_pnl']:.0f}"
            )

    return report


def main():
    parser = argparse.ArgumentParser(description="Audit live trades vs backtest")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD (default: today)")
    parser.add_argument("--strategy-id", type=int, default=None, help="Single strategy ID to audit")
    args = parser.parse_args()

    if args.date:
        target_date = date.fromisoformat(args.date)
    else:
        target_date = date.today()

    print(f"=" * 80)
    print(f"LIVE vs BACKTEST AUDIT — {target_date}")
    print(f"=" * 80)

    with get_db() as db:
        # Get all enabled strategies
        strategies = get_live_strategies(db)
        print(f"\nFound {len(strategies)} enabled strategies")

        if args.strategy_id:
            strategies = [s for s in strategies if s["id"] == args.strategy_id]
            if not strategies:
                print(f"Strategy {args.strategy_id} not found or not enabled")
                return

        # Results
        all_reports = []
        matched = 0
        diverged = 0
        errors = 0

        for strat in strategies:
            sid = strat["id"]
            name = strat["strategy_name"]
            instrument = strat["instrument_id"]
            symbol = instrument.split(".")[0]
            account = strat["account"]

            print(f"\n{'─' * 60}")
            print(f"Strategy #{sid}: {name} on {instrument} ({account})")
            print(f"  Params: tp={strat['parameters'].get('tp_ticks')}, sl={strat['parameters'].get('sl_ticks')}, "
                  f"base_tf={strat['parameters'].get('base_timeframe', '1m')}")

            # Get live data
            live_positions = get_live_positions(db, sid, target_date)
            live_orders = get_live_orders(db, sid, target_date)

            print(f"  Live: {len(live_positions)} positions, {len(live_orders)} orders")

            # Run backtest
            bt_trades, error = run_backtest_for_strategy(strat, target_date)

            if error:
                print(f"  BACKTEST ERROR: {error}")
                report = {
                    "strategy_id": sid,
                    "strategy_name": name,
                    "instrument": instrument,
                    "account": account,
                    "error": error,
                    "live_trade_count": len(live_positions),
                    "bt_trade_count": 0,
                    "discrepancies": [f"Backtest failed: {error}"],
                    "notes": [],
                    "live_pnl": sum(float(p.get("realized_pnl") or 0) for p in live_positions),
                    "bt_pnl": 0,
                    "rejected_orders": sum(1 for o in live_orders if o.get("status") == "Rejected"),
                }
                all_reports.append(report)
                errors += 1
                continue

            bt_count = len(bt_trades) if bt_trades is not None and not bt_trades.empty else 0
            print(f"  Backtest: {bt_count} trades")

            if bt_trades is not None and not bt_trades.empty:
                bt_pnl = bt_trades["Profit"].sum()
                print(f"  BT P&L: ${bt_pnl:.2f}")
                if "Direction" in bt_trades.columns:
                    for _, t in bt_trades.iterrows():
                        d = "LONG" if t.get("Direction") == 1 else "SHORT"
                        er = {1: "TP", 2: "SL", 3: "SESSION_CLOSE"}.get(int(t.get("ExitReason", 0)), "?")
                        print(f"    {d} entry={t.get('EntryPrice', '?'):.2f} exit={t.get('ExitPrice', '?'):.2f} "
                              f"P&L=${t.get('Profit', 0):.2f} reason={er} @ {t.get('EntryTime', '?')}")

            # Print live trades
            if live_positions:
                live_pnl = sum(float(p.get("realized_pnl") or 0) for p in live_positions)
                print(f"  Live P&L: ${live_pnl:.2f}")
                for p in live_positions:
                    qty = float(p.get("quantity") or 0)
                    d = "LONG" if qty > 0 else "SHORT"
                    print(f"    {d} entry={float(p.get('avg_entry_price') or 0):.2f} "
                          f"P&L=${float(p.get('realized_pnl') or 0):.2f} "
                          f"opened={p.get('opened_at', '?')} closed={p.get('closed_at', '?')}")

            # Compare
            report = compare_trades(strat, bt_trades, live_positions, live_orders)
            all_reports.append(report)

            if report["discrepancies"]:
                diverged += 1
                for d in report["discrepancies"]:
                    print(f"  ⚠️  {d}")
            else:
                matched += 1
                for n in report["notes"]:
                    print(f"  ✓ {n}")

        # Summary
        print(f"\n{'=' * 80}")
        print(f"SUMMARY — {target_date}")
        print(f"{'=' * 80}")
        print(f"  Strategies audited: {len(all_reports)}")
        print(f"  Matched: {matched}")
        print(f"  Diverged: {diverged}")
        print(f"  Errors: {errors}")

        total_live_pnl = sum(r.get("live_pnl", 0) for r in all_reports)
        total_bt_pnl = sum(r.get("bt_pnl", 0) for r in all_reports)
        print(f"\n  Total Live P&L: ${total_live_pnl:.2f}")
        print(f"  Total BT P&L (unscaled): ${total_bt_pnl:.2f}")

        # Divergence details
        if diverged > 0:
            print(f"\n{'─' * 60}")
            print(f"DIVERGED STRATEGIES:")
            for r in all_reports:
                if r.get("discrepancies"):
                    print(f"\n  #{r['strategy_id']} {r['strategy_name']} ({r['instrument']}, {r['account']}):")
                    print(f"    BT trades: {r['bt_trade_count']}, Live trades: {r['live_trade_count']}")
                    print(f"    Rejected orders: {r.get('rejected_orders', 0)}")
                    for d in r["discrepancies"]:
                        print(f"    → {d}")

        # Strategies with no trades at all
        no_trades = [
            r for r in all_reports
            if r.get("bt_trade_count", 0) == 0
            and r.get("live_trade_count", 0) == 0
            and r.get("unverified_attempt_count", 0) == 0
        ]
        if no_trades:
            print(f"\n{'─' * 60}")
            print(f"NO TRADES (both BT and live):")
            for r in no_trades:
                print(f"  #{r['strategy_id']} {r['strategy_name']} ({r['instrument']})")

        # JSON output for further analysis
        output_file = f"/tmp/audit_live_vs_bt_{target_date}.json"
        with open(output_file, "w") as f:
            json.dump(all_reports, f, indent=2, default=str)
        print(f"\nDetailed results saved to: {output_file}")


if __name__ == "__main__":
    main()
