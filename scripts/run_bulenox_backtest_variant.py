#!/usr/bin/env python3
"""Bulenox news-filter backtest variant — V4.1.33 (issue #186).

For each winner with a winner_firm_scores row for firm='bulenox', re-runs
the backtest and produces two P&L numbers:
  - raw (all trades)
  - filtered (trades closed inside Bulenox lockout windows REMOVED)

Outputs JSON to /tmp/bulenox_variant_YYYYMMDD.json AND a markdown table to
stdout, ranked by delta P&L.

Usage:
    python scripts/run_bulenox_backtest_variant.py
    python scripts/run_bulenox_backtest_variant.py --limit 10
    python scripts/run_bulenox_backtest_variant.py --out /tmp/custom.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from sqlalchemy import text  # noqa: E402

from src.core.news_exposure import filter_trades_by_lockout  # noqa: E402
from src.database.connection import get_db  # noqa: E402


def _backtest_winner(db, winner_id: str, params: dict, instrument: str, strategy_type_id: str):
    """Re-run backtest for a winner. Returns (trades_df, error_str)."""
    from src.backtest.vectorized import VectorizedBacktester
    from src.backtest.execution_profile import build_instrument_backtest_config
    from src.config import SLIPPAGE_TIERS
    from src.core.apex import ApexPhaseSimulator
    from src.data.loader import DataLoader
    from src.strategies import get_strategy

    base_symbol = instrument.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base_symbol, {})
    if not apex_cfg:
        return None, f"no inst cfg for {base_symbol}"

    inst_config = build_instrument_backtest_config(
        base_symbol,
        apex_cfg,
        slippage_eta=SLIPPAGE_TIERS.get("standard", 0.1),
        historical_replay=True,
    )
    try:
        strategy = get_strategy(strategy_type_id)
    except Exception as e:
        return None, f"strategy: {e}"

    loader = DataLoader()
    params_copy = dict(params)
    params_copy.pop("contract_size", None)
    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = (
        hasattr(strategy, "required_timeframes")
        and len(getattr(strategy, "required_timeframes", [])) > 1
    )
    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(base_symbol, tfs)
            df_1m = data.get("1m")
        else:
            df_1m = loader.get_data(base_symbol)
            data = df_1m
    except Exception as e:
        return None, f"data: {e}"

    if df_1m is None or df_1m.empty:
        return None, "no data"

    try:
        signals = strategy.generate_signals(data, params_copy)
        if len(signals) != len(df_1m):
            signals = signals.reindex(df_1m.index, fill_value=False)
    except Exception as e:
        return None, f"signals: {e}"

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    try:
        bt = VectorizedBacktester(inst_config)
        trades_df = bt.run(df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks)
    except Exception as e:
        return None, f"backtest: {e}"
    return trades_df, None


def main() -> int:
    parser = argparse.ArgumentParser(description="Bulenox news-filter backtest variant")
    parser.add_argument("--limit", type=int, default=0, help="Cap number of winners (0=no cap)")
    parser.add_argument("--out", type=str, default=None, help="Override output JSON path")
    args = parser.parse_args()

    if args.out:
        out_path = Path(args.out)
    else:
        ymd = datetime.utcnow().strftime("%Y%m%d")
        out_path = Path(f"/tmp/bulenox_variant_{ymd}.json")

    rows_out: list[dict] = []
    with get_db() as db:
        sql = """
            SELECT DISTINCT w.id::text, w.strategy_type_id, w.instrument_id,
                   w.parameters, w.apex_potential_score
              FROM winner_firm_scores_current wfs
              JOIN winners w ON w.id = wfs.winner_id
             WHERE wfs.firm = :firm
               AND w.status != 'archived'
               AND w.winner_mode IS NOT NULL
             ORDER BY w.apex_potential_score DESC NULLS LAST
        """
        params: dict = {"firm": "bulenox"}
        if args.limit:
            sql += " LIMIT :lim"
            params["lim"] = args.limit
        winners = db.execute(text(sql), params).fetchall()

        for wid, stype, inst, params_json, apex_score in winners:
            params_dict = params_json if isinstance(params_json, dict) else {}
            trades_df, err = _backtest_winner(db, wid, params_dict, inst, stype)
            if err is not None:
                rows_out.append({"winner_id": wid, "instrument": inst, "error": err})
                continue
            if trades_df is None or trades_df.empty:
                rows_out.append({
                    "winner_id": wid, "instrument": inst,
                    "strategy_type": stype,
                    "raw_pnl": 0.0, "filtered_pnl": 0.0, "delta_pnl": 0.0,
                    "n_raw": 0, "n_filtered": 0,
                })
                continue
            raw_pnl = float(trades_df["Profit"].sum())
            filtered = filter_trades_by_lockout(trades_df, "bulenox")
            filtered_pnl = float(filtered["Profit"].sum()) if not filtered.empty else 0.0
            rows_out.append({
                "winner_id": wid,
                "instrument": inst,
                "strategy_type": stype,
                "raw_pnl": raw_pnl,
                "filtered_pnl": filtered_pnl,
                "delta_pnl": raw_pnl - filtered_pnl,
                "n_raw": int(len(trades_df)),
                "n_filtered": int(len(filtered)),
            })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(
            {"generated_at": datetime.utcnow().isoformat(), "rows": rows_out},
            f,
            indent=2,
        )

    print(f"# Bulenox news-filter backtest variant — {datetime.utcnow().isoformat()}")
    print(f"_{len(rows_out)} winners; full JSON at {out_path}_")
    print()
    print("| Winner | Instrument | Raw P&L | Filtered P&L | Delta | N Raw | N Filtered |")
    print("|---|---|---|---|---|---|---|")
    rankable = [r for r in rows_out if not r.get("error")]
    rankable.sort(key=lambda r: r.get("delta_pnl", 0), reverse=True)
    for r in rankable:
        print(
            f"| {r['winner_id'][:8]} | {r['instrument']} | "
            f"${r['raw_pnl']:.2f} | ${r['filtered_pnl']:.2f} | "
            f"${r['delta_pnl']:.2f} | {r['n_raw']} | {r['n_filtered']} |"
        )
    for r in rows_out:
        if r.get("error"):
            print(f"| {r['winner_id'][:8]} | _error_ | _{r['error']}_ | | | | |")

    return 0


if __name__ == "__main__":
    sys.exit(main())
