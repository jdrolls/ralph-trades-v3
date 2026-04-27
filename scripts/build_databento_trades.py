"""trades builder v2 — same streaming approach as tbbo v2."""
import sys, time, shutil, gc
import calendar as _cal
from pathlib import Path
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import databento as db

API_KEY = (Path.home() / ".databento_key").read_text().strip()
client = db.Historical(API_KEY)

OUT_DIR  = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento_trades")
TMP_ROOT = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/_tmp_trades")
OUT_DIR.mkdir(parents=True, exist_ok=True); TMP_ROOT.mkdir(parents=True, exist_ok=True)

START = "2026-01-23T00:00:00"
END   = "2026-04-23T00:00:00"

QUARTERLY = {"H": 3, "M": 6, "U": 9, "Z": 12}
ALL_MONTHS = {"F":1,"G":2,"H":3,"J":4,"K":5,"M":6,"N":7,"Q":8,"U":9,"V":10,"X":11,"Z":12}

INSTRUMENTS = [
    ("MES", "MES.FUT", QUARTERLY, 8),
    ("NQ",  "NQ.FUT",  QUARTERLY, 8),
    ("MNQ", "MNQ.FUT", QUARTERLY, 8),
    ("RTY", "RTY.FUT", QUARTERLY, 8),
    ("M2K", "M2K.FUT", QUARTERLY, 8),
    ("YM",  "YM.FUT",  QUARTERLY, 8),
    ("MYM", "MYM.FUT", QUARTERLY, 8),
    ("CL",  "CL.FUT",  ALL_MONTHS, 5),
]


def third_friday(year, month):
    cal = _cal.monthcalendar(year, month)
    fridays = [w[4] for w in cal if w[4] != 0]
    return pd.Timestamp(year=year, month=month, day=fridays[2], tz="UTC")


def parse_expiry(symbol, parent_root, month_codes):
    root = parent_root.split(".")[0]
    if not symbol.startswith(root): return None
    rest = symbol[len(root):]
    if len(rest) < 2 or rest[0] not in month_codes: return None
    month = month_codes[rest[0]]
    yd = rest[1:]
    try:
        if len(yd) == 1: year = 2020 + int(yd)
        elif len(yd) == 2:
            yy = int(yd); year = 2000 + yy if yy < 50 else 1900 + yy
        else: return None
    except ValueError: return None
    return third_friday(year, month)


def build_one(name, parent, month_codes, roll_lead_days):
    out_path = OUT_DIR / f"{name}_stitched.parquet"
    if out_path.exists():
        print(f"  {name}: exists — skipping"); return
    tmp_dir = TMP_ROOT / name; tmp_dir.mkdir(parents=True, exist_ok=True)

    print(f"  {name}: phase A — pulling chunks", flush=True)
    current = pd.Timestamp(START); final = pd.Timestamp(END)
    chunk_idx = 0
    while current < final:
        chunk_end = min(current + pd.Timedelta(days=15), final)
        chunk_path = tmp_dir / f"chunk_{chunk_idx:03d}_{current.date()}.parquet"
        if chunk_path.exists():
            chunk_idx += 1; current = chunk_end; continue
        try:
            t0 = time.time()
            data = client.timeseries.get_range(
                dataset="GLBX.MDP3", symbols=[parent], stype_in="parent",
                schema="trades",
                start=current.strftime("%Y-%m-%dT%H:%M:%S"),
                end=chunk_end.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            df = data.to_df().reset_index()
            if len(df) and "symbol" in df.columns:
                df = df[~df["symbol"].str.contains("-", na=False)]
            ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
            keep = [ts_col, "price", "size", "side", "symbol"]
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

    print(f"  {name}: phase B — roll calendar", flush=True)
    syms_dates = []
    for cf in chunk_files:
        ds = pq.read_table(cf, columns=["symbol", "ts"])
        df = ds.to_pandas()
        df["date"] = df["ts"].dt.floor("1D")
        syms_dates.append(df[["symbol", "date"]].drop_duplicates())
        del df, ds; gc.collect()
    sd = pd.concat(syms_dates, ignore_index=True).drop_duplicates()
    expiries = {}
    for sym in sd["symbol"].unique():
        exp = parse_expiry(sym, parent, month_codes)
        if exp is not None: expiries[sym] = exp
    sd = sd[sd["symbol"].isin(expiries)]
    expiry_series = pd.Series(expiries).sort_values()
    roll_dates = expiry_series - pd.Timedelta(days=roll_lead_days)
    date_to_contract = {}
    for d in sorted(sd["date"].unique()):
        eligible = roll_dates[roll_dates >= d]
        if len(eligible) == 0: continue
        date_to_contract[d] = eligible.idxmin()
    keep_pairs = {(c, d) for d, c in date_to_contract.items()}

    print(f"  {name}: phase C — streaming output", flush=True)
    writer = None; total_rows = 0
    for cf in chunk_files:
        df = pd.read_parquet(cf)
        df["date"] = df["ts"].dt.floor("1D")
        df["pair"] = list(zip(df["symbol"], df["date"]))
        df = df[df["pair"].isin(keep_pairs)].drop(columns=["date","pair"])
        if len(df) == 0: del df; gc.collect(); continue
        df = df.set_index("ts").sort_index()
        df = df[~df.index.duplicated(keep="last")]
        table = pa.Table.from_pandas(df.reset_index())
        if writer is None:
            writer = pq.ParquetWriter(str(out_path), table.schema, compression="snappy")
        writer.write_table(table)
        total_rows += len(df)
        del df, table; gc.collect()
    if writer is not None: writer.close()
    print(f"  {name}: wrote {total_rows:,} rows  size={out_path.stat().st_size/1e9:.2f} GB", flush=True)
    shutil.rmtree(tmp_dir, ignore_errors=True)


print(f"Building trades (streaming) for {len(INSTRUMENTS)} instruments\n")
for i, (name, parent, mc, lead) in enumerate(INSTRUMENTS, 1):
    print(f"[{i}/{len(INSTRUMENTS)}] {name}")
    build_one(name, parent, mc, lead)
    time.sleep(2)
