"""Daily-loss distribution for strategies live on Apex (sid 189/190/243).
Recent-regime window (last ~9 months) at LIVE contract size. Read-only."""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from collections import defaultdict
import numpy as np
import pandas as pd
from sqlalchemy import text
from database.connection import sync_engine as engine
from data.loader import DataLoader
from strategies import get_strategy
from backtest.vectorized import VectorizedBacktester
from backtest.execution_profile import build_instrument_backtest_config
from core.apex import ApexPhaseSimulator

DLL = 1000.0
STRATS = [189, 190, 243]
RECENT_DAYS = 270  # ~9 months "current regime"


def run_bt(st, inst, params, dl):
    symbol = inst.replace(".v.0", "")
    df = dl.get_data(symbol)
    if df is None or df.empty:
        return None
    cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(symbol, {})
    if not cfg:
        raise ValueError(f"No economically declared instrument config for {symbol}")
    config = build_instrument_backtest_config(
        symbol, cfg, slippage_eta=0.1, historical_replay=True
    )
    strat = get_strategy(st)
    signals = strat.generate_signals(df, params)
    bt = VectorizedBacktester(config)
    return bt.run(df, signals, params.get("tp_ticks", 40) * config["tick_size"], params.get("sl_ticks", 20) * config["tick_size"])


def stats(daily, label, csize):
    days = sorted(daily.values())
    n = len(days)
    if n == 0:
        print(f"  {label}: no days")
        return
    over = [v for v in days if v < -DLL]
    arr = np.array(days)
    capped = sum(max(v, -DLL) for v in days)
    print(f"  [{label}] {n} trading days | net ${sum(days):,.0f} (at {csize}x)")
    print(f"     days losing >${DLL:.0f}: {len(over)} ({100*len(over)/n:.2f}%) | worst day ${min(days):,.0f}")
    print(f"     daily P1 ${np.percentile(arr,1):,.0f} | P5 ${np.percentile(arr,5):,.0f} | median ${np.median(arr):,.0f}")
    print(f"     net if EOD-capped at -${DLL:.0f}: ${capped:,.0f}  (DLL cost ${capped-sum(days):,.0f})")


dl = DataLoader()
with engine.connect() as conn:
    rows = conn.execute(
        text(
            """SELECT ls.id, w.strategy_type_id, w.instrument_id, ls.contract_size, w.parameters, w.fresh_data_end
               FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id
               WHERE ls.id = ANY(:ids) ORDER BY ls.id"""
        ),
        {"ids": STRATS},
    ).fetchall()

print("=" * 80)
print(f"APEX DAILY-LOSS — $1,000 EOD DLL, LIVE size, recent {RECENT_DAYS}d regime")
print("=" * 80)

for sid, st, inst, csize, params, fde in rows:
    if isinstance(params, str):
        params = json.loads(params)
    csize = float(csize)
    scored = float(params.get("contract_size", 1.0))
    try:
        tdf = run_bt(st, inst, params, dl)
    except Exception as e:
        print(f"\nsid {sid} ({st} {inst}): error {e}")
        continue
    if tdf is None or len(tdf) == 0:
        print(f"\nsid {sid} ({st} {inst}): NO TRADES")
        continue
    cols = {c.lower(): c for c in tdf.columns}
    ctc = cols.get("closetime") or cols.get("exittime") or cols.get("exit_time")
    pc = cols.get("profit") or cols.get("pnl")
    daily_all, daily_recent = defaultdict(float), defaultdict(float)
    cutoff = pd.Timestamp(fde) - pd.Timedelta(days=RECENT_DAYS)
    for _, t in tdf.iterrows():
        ts = pd.Timestamp(str(t[ctc]))
        d = str(ts)[:10]
        p = float(t[pc]) * float(csize)
        daily_all[d] += p
        if ts >= cutoff:
            daily_recent[d] += p
    flag = "" if abs(scored - csize) < 0.01 else f"  ⚠️ SIZE MISMATCH: scored {scored}x vs live {csize}x ({csize/scored:.1f}x)"
    print(f"\n=== sid {sid} | {st} {inst} | live {csize}x{flag} ===")
    print(f"  ({len(tdf)} trades total)")
    stats(daily_all, "full history", csize)
    stats(daily_recent, f"recent {RECENT_DAYS}d", csize)

print("\n" + "=" * 80)
