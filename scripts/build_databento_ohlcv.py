"""ohlcv-1m streaming builder v3 — volume-based contract stitching.

Selects the active contract for each calendar day as the one with the
highest summed volume that day. Robust across all instrument families
(equity indices, energy, metals, ag, currencies, rates, crypto) without
needing per-family expiry-rule encoding.

Compared to v2 (expiry-based, broken for monthly contracts):
- v2 used 3rd-Friday-of-contract-month + N-day roll lead
- v2 was correct for quarterly indices but wrong for CL/NG/HG/ZC/etc
- v3 derives the active contract from actual market activity
"""
import sys, time, shutil, gc
from pathlib import Path
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import databento as db

API_KEY = (Path.home() / ".databento_key").read_text().strip()
client = db.Historical(API_KEY)

OUT_DIR  = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento")
TMP_ROOT = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/_tmp_ohlcv")
OUT_DIR.mkdir(parents=True, exist_ok=True); TMP_ROOT.mkdir(parents=True, exist_ok=True)

START = "2010-06-06"
END   = "2026-04-23T00:00:00"

INSTRUMENTS = [
    ("ES",  "ES.FUT"),  ("MES", "MES.FUT"), ("NQ",  "NQ.FUT"),  ("MNQ", "MNQ.FUT"),
    ("YM",  "YM.FUT"),  ("MYM", "MYM.FUT"), ("RTY", "RTY.FUT"), ("M2K", "M2K.FUT"),
    ("CL",  "CL.FUT"),  ("MCL", "MCL.FUT"), ("NG",  "NG.FUT"),  ("MNG", "MNG.FUT"),
    ("QM",  "QM.FUT"),  ("GC",  "GC.FUT"),  ("MGC", "MGC.FUT"), ("SI",  "SI.FUT"),
    ("SIL", "SIL.FUT"), ("PL",  "PL.FUT"),  ("HG",  "HG.FUT"),  ("ZN",  "ZN.FUT"),
    ("ZB",  "ZB.FUT"),  ("ZF",  "ZF.FUT"),  ("ZT",  "ZT.FUT"),  ("UB",  "UB.FUT"),
    ("6E",  "6E.FUT"),  ("M6E", "M6E.FUT"), ("6J",  "6J.FUT"),  ("6A",  "6A.FUT"),
    ("M6A", "M6A.FUT"), ("6B",  "6B.FUT"),  ("6C",  "6C.FUT"),  ("6S",  "6S.FUT"),
    ("ZC",  "ZC.FUT"),  ("ZS",  "ZS.FUT"),  ("ZW",  "ZW.FUT"),  ("ZM",  "ZM.FUT"),
    ("ZL",  "ZL.FUT"),  ("MBT", "MBT.FUT"), ("MET", "MET.FUT"),
]


def build_one(name, parent):
    out_path = OUT_DIR / f"{name}_stitched.parquet"
    if out_path.exists():
        print(f"  {name}: exists — skipping"); return out_path

    tmp_dir = TMP_ROOT / name; tmp_dir.mkdir(parents=True, exist_ok=True)

    # PHASE A — pull yearly chunks
    print(f"  {name}: phase A — pulling chunks", flush=True)
    current = pd.Timestamp(START); final = pd.Timestamp(END)
    chunk_idx = 0
    while current < final:
        chunk_end = min(current + pd.Timedelta(days=365), final)
        chunk_path = tmp_dir / f"chunk_{chunk_idx:03d}_{current.date()}.parquet"
        if chunk_path.exists():
            chunk_idx += 1; current = chunk_end; continue
        try:
            t0 = time.time()
            data = client.timeseries.get_range(
                dataset="GLBX.MDP3", symbols=[parent], stype_in="parent",
                schema="ohlcv-1m",
                start=current.strftime("%Y-%m-%dT%H:%M:%S"),
                end=chunk_end.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            df = data.to_df().reset_index()
            if len(df) and "symbol" in df.columns:
                df = df[~df["symbol"].str.contains("-", na=False)]
            ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
            keep = [ts_col, "open", "high", "low", "close", "volume", "symbol"]
            cols = [c for c in keep if c in df.columns]
            df = df[cols].rename(columns={ts_col: "ts"})
            df["ts"] = pd.to_datetime(df["ts"], utc=True)
            df.to_parquet(chunk_path, compression="snappy", index=False)
            print(f"      {current.date()} -> {chunk_end.date()}: {len(df):,} rows ({time.time()-t0:.0f}s)", flush=True)
            del df, data; gc.collect()
        except Exception as e:
            print(f"      {current.date()}: ERROR {e}")
        chunk_idx += 1; current = chunk_end; time.sleep(1)

    chunk_files = sorted(tmp_dir.glob("chunk_*.parquet"))
    if not chunk_files:
        print(f"  {name}: no chunks"); return None

    # PHASE B — VOLUME-BASED roll calendar
    print(f"  {name}: phase B — volume-based roll calendar", flush=True)
    daily_vol_parts = []
    for cf in chunk_files:
        ds = pq.read_table(cf, columns=["symbol", "ts", "volume"])
        df = ds.to_pandas()
        df["date"] = df["ts"].dt.floor("1D")
        # Sum volume per (symbol, date) for this chunk
        agg = df.groupby(["symbol", "date"], as_index=False)["volume"].sum()
        daily_vol_parts.append(agg)
        del df, ds; gc.collect()
    daily_vol = pd.concat(daily_vol_parts, ignore_index=True)
    # If a (symbol, date) appears in multiple chunks (boundary spans), sum.
    daily_vol = daily_vol.groupby(["symbol", "date"], as_index=False)["volume"].sum()

    # For each date, pick the symbol with the highest volume.
    idx = daily_vol.groupby("date")["volume"].idxmax()
    daily_top = daily_vol.loc[idx]
    date_to_contract = dict(zip(daily_top["date"], daily_top["symbol"]))
    print(f"  {name}: roll calendar -> {len(date_to_contract)} days, "
          f"{len(set(date_to_contract.values()))} distinct contracts", flush=True)

    keep_pairs = {(c, d) for d, c in date_to_contract.items()}

    # PHASE C — stream filtered output
    print(f"  {name}: phase C — streaming output", flush=True)
    writer = None; total_rows = 0
    for cf in chunk_files:
        df = pd.read_parquet(cf)
        df["date"] = df["ts"].dt.floor("1D")
        df["pair"] = list(zip(df["symbol"], df["date"]))
        df = df[df["pair"].isin(keep_pairs)].drop(columns=["date","pair"])
        if len(df) == 0: del df; gc.collect(); continue
        df = df.rename(columns={"open":"Open","high":"High","low":"Low","close":"Close","volume":"Volume"})
        df = df[["ts","Open","High","Low","Close","Volume"]].sort_values("ts")
        df = df.drop_duplicates(subset=["ts"], keep="last")
        table = pa.Table.from_pandas(df, preserve_index=False)
        if writer is None:
            writer = pq.ParquetWriter(str(out_path), table.schema, compression="snappy")
        writer.write_table(table)
        total_rows += len(df)
        del df, table; gc.collect()
    if writer is not None: writer.close()
    print(f"  {name}: wrote {total_rows:,} rows  size={out_path.stat().st_size/1e6:.0f} MB", flush=True)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return out_path


print(f"Building ohlcv-1m v3 (volume-based stitch) for {len(INSTRUMENTS)} instruments\n")
for i, (name, parent) in enumerate(INSTRUMENTS, 1):
    print(f"[{i}/{len(INSTRUMENTS)}] {name}")
    build_one(name, parent)
    time.sleep(2)
