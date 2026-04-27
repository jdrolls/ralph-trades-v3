"""CL fix using Databento's c.0 continuous series.

Replaces the v3 volume-stitched CL with Databento's pre-stitched
continuous front-month series. Matches IBKR's roll behavior at ~95%
annual (mismatches only during 5-day-per-quarter roll windows).

Same approach can be used later for MCL, NG, MNG, QM (NYMEX) and
metals if they have similar issues — but those weren't in active
strategies so we'll address them later if needed.
"""
import time
from pathlib import Path
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import databento as db

API_KEY = (Path.home() / ".databento_key").read_text().strip()
client = db.Historical(API_KEY)

OUT_PATH = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento/CL_stitched.parquet")
TMP_DIR  = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/_tmp_cl_c0")
TMP_DIR.mkdir(parents=True, exist_ok=True)

START = "2010-06-06"
END   = "2026-04-23T00:00:00"

print(f"Building CL via Databento c.0 (continuous front-month)")
print(f"  Output: {OUT_PATH}")

# Pull yearly chunks
print(f"\nPhase A — pulling chunks", flush=True)
current = pd.Timestamp(START); final = pd.Timestamp(END)
chunk_idx = 0
while current < final:
    chunk_end = min(current + pd.Timedelta(days=365), final)
    chunk_path = TMP_DIR / f"chunk_{chunk_idx:03d}_{current.date()}.parquet"
    if chunk_path.exists():
        print(f"  {current.date()} -> {chunk_end.date()}: cached", flush=True)
        chunk_idx += 1; current = chunk_end; continue
    try:
        t0 = time.time()
        data = client.timeseries.get_range(
            dataset="GLBX.MDP3", symbols=["CL.c.0"], stype_in="continuous",
            schema="ohlcv-1m",
            start=current.strftime("%Y-%m-%dT%H:%M:%S"),
            end=chunk_end.strftime("%Y-%m-%dT%H:%M:%S"),
        )
        df = data.to_df().reset_index()
        ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
        df[ts_col] = pd.to_datetime(df[ts_col], utc=True)
        keep = [ts_col, "open", "high", "low", "close", "volume"]
        cols = [c for c in keep if c in df.columns]
        df = df[cols].rename(columns={ts_col: "ts"})
        df.to_parquet(chunk_path, compression="snappy", index=False)
        print(f"  {current.date()} -> {chunk_end.date()}: {len(df):,} rows ({time.time()-t0:.0f}s)", flush=True)
    except Exception as e:
        print(f"  {current.date()}: ERROR {e}")
    chunk_idx += 1; current = chunk_end; time.sleep(1)

# Concat and write
print(f"\nPhase B — concat and write", flush=True)
chunk_files = sorted(TMP_DIR.glob("chunk_*.parquet"))
writer = None; total_rows = 0
for cf in chunk_files:
    df = pd.read_parquet(cf)
    df = df.rename(columns={"open":"Open","high":"High","low":"Low","close":"Close","volume":"Volume"})
    df = df[["ts","Open","High","Low","Close","Volume"]].sort_values("ts")
    df = df.drop_duplicates(subset=["ts"], keep="last")
    table = pa.Table.from_pandas(df, preserve_index=False)
    if writer is None:
        writer = pq.ParquetWriter(str(OUT_PATH), table.schema, compression="snappy")
    writer.write_table(table)
    total_rows += len(df)
if writer is not None:
    writer.close()

print(f"\nDone. Wrote {total_rows:,} rows  size={OUT_PATH.stat().st_size/1e6:.0f} MB")

# Quick validation against daily_bars
print(f"\nValidation:")
import random; random.seed(42)
from glob import glob
cache = pd.read_parquet(OUT_PATH)
cache["ts"] = pd.to_datetime(cache["ts"], utc=True)
cache = cache.set_index("ts").sort_index()
# Build dst-shifted (-4h NYMEX) and cst-shifted (-5h) versions
cache_edt = cache.copy(); cache_edt.index = cache_edt.index + pd.Timedelta(hours=-4)
cache_est = cache.copy(); cache_est.index = cache_est.index + pd.Timedelta(hours=-5)
def is_dst(d):
    return ((d.month > 3 and d.month < 11) or
            (d.month == 3 and d >= pd.Timestamp(f"{d.year}-03-08")) or
            (d.month == 11 and d < pd.Timestamp(f"{d.year}-11-01")))
sampled = found = ohlc = vol = 0
for f in sorted(glob("/home/administrator/live/ralph-trades-v3/engine/data/daily_bars/*_CL.parquet")):
    d = pd.read_parquet(f)
    if d.index.tz is None: d.index = d.index.tz_localize("UTC")
    d = d[~d.index.duplicated(keep="last")]
    if len(d) == 0: continue
    file_date = pd.Timestamp(Path(f).stem.split("_")[0])
    c2 = cache_edt if is_dst(file_date) else cache_est
    n = min(200, len(d)); ix = random.sample(range(len(d)), n)
    for i in ix:
        sampled += 1
        ts = d.index[i]
        if ts in c2.index:
            found += 1
            cr = c2.loc[ts]
            if isinstance(cr, pd.DataFrame): cr = cr.iloc[0]
            dr = d.iloc[i]
            if dr["Open"]==cr["Open"] and dr["High"]==cr["High"] and dr["Low"]==cr["Low"] and dr["Close"]==cr["Close"]:
                ohlc += 1
            if dr["Volume"] == cr["Volume"]:
                vol += 1
print(f"  sampled={sampled}  in_cache={found}  OHLC%={100.0*ohlc/max(found,1):.2f}  Vol%={100.0*vol/max(found,1):.2f}")
