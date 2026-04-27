"""bbo-1m streaming builder v3 — volume-proxy contract stitching.

bbo-1m has no volume column. Use bid_sz_00 + ask_sz_00 (top-of-book
size) summed daily as a proxy for activity. Active contract per day =
the one with highest top-of-book size sum.
"""
import sys, time, shutil, gc
from pathlib import Path
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import databento as db

API_KEY = (Path.home() / ".databento_key").read_text().strip()
client = db.Historical(API_KEY)

OUT_DIR  = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento_bbo1m")
TMP_ROOT = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/_tmp_bbo1m")
OUT_DIR.mkdir(parents=True, exist_ok=True); TMP_ROOT.mkdir(parents=True, exist_ok=True)

START = "2025-04-25T00:00:00"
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
        print(f"  {name}: exists — skipping"); return
    tmp_dir = TMP_ROOT / name; tmp_dir.mkdir(parents=True, exist_ok=True)

    print(f"  {name}: phase A — pulling chunks", flush=True)
    current = pd.Timestamp(START); final = pd.Timestamp(END)
    chunk_idx = 0
    while current < final:
        chunk_end = min(current + pd.Timedelta(days=90), final)
        chunk_path = tmp_dir / f"chunk_{chunk_idx:03d}_{current.date()}.parquet"
        if chunk_path.exists():
            chunk_idx += 1; current = chunk_end; continue
        try:
            t0 = time.time()
            data = client.timeseries.get_range(
                dataset="GLBX.MDP3", symbols=[parent], stype_in="parent",
                schema="bbo-1m",
                start=current.strftime("%Y-%m-%dT%H:%M:%S"),
                end=chunk_end.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            df = data.to_df().reset_index()
            if len(df) and "symbol" in df.columns:
                df = df[~df["symbol"].str.contains("-", na=False)]
            ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
            keep = [ts_col, "bid_px_00", "ask_px_00", "bid_sz_00", "ask_sz_00", "symbol"]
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
    if not chunk_files: return

    # Volume-proxy: bid_sz_00 + ask_sz_00 summed per (symbol, date)
    print(f"  {name}: phase B — top-of-book-size roll calendar", flush=True)
    parts = []
    for cf in chunk_files:
        ds = pq.read_table(cf, columns=["symbol", "ts", "bid_sz_00", "ask_sz_00"])
        df = ds.to_pandas()
        df["date"] = df["ts"].dt.floor("1D")
        df["activity"] = df["bid_sz_00"].fillna(0) + df["ask_sz_00"].fillna(0)
        agg = df.groupby(["symbol", "date"], as_index=False)["activity"].sum()
        parts.append(agg)
        del df, ds; gc.collect()
    daily_act = pd.concat(parts, ignore_index=True)
    daily_act = daily_act.groupby(["symbol", "date"], as_index=False)["activity"].sum()
    idx = daily_act.groupby("date")["activity"].idxmax()
    daily_top = daily_act.loc[idx]
    date_to_contract = dict(zip(daily_top["date"], daily_top["symbol"]))
    keep_pairs = {(c, d) for d, c in date_to_contract.items()}

    print(f"  {name}: phase C — streaming output", flush=True)
    writer = None; total_rows = 0
    for cf in chunk_files:
        df = pd.read_parquet(cf)
        df["date"] = df["ts"].dt.floor("1D")
        df["pair"] = list(zip(df["symbol"], df["date"]))
        df = df[df["pair"].isin(keep_pairs)].drop(columns=["date","pair"])
        if len(df) == 0: del df; gc.collect(); continue
        df = df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last")
        table = pa.Table.from_pandas(df, preserve_index=False)
        if writer is None:
            writer = pq.ParquetWriter(str(out_path), table.schema, compression="snappy")
        writer.write_table(table)
        total_rows += len(df)
        del df, table; gc.collect()
    if writer is not None: writer.close()
    print(f"  {name}: wrote {total_rows:,} rows  size={out_path.stat().st_size/1e6:.0f} MB", flush=True)
    shutil.rmtree(tmp_dir, ignore_errors=True)


print(f"Building bbo-1m v3 (top-of-book-size stitch) for {len(INSTRUMENTS)} instruments\n")
for i, (name, parent) in enumerate(INSTRUMENTS, 1):
    print(f"[{i}/{len(INSTRUMENTS)}] {name}")
    build_one(name, parent)
    time.sleep(2)
