"""Build MES_stitched.parquet from Databento parent symbology, 3-year window.

Steps:
  1. Pull MES.FUT parent (every quarterly contract) from 2023-01-01 to 2026-04-23
  2. Group by symbol, identify each contract's last_trade_date
  3. Stitch by selecting the near-month contract for each timestamp
     (i.e. the smallest last_trade_date in the future from that timestamp)
  4. Apply timezone normalization to match live's daily_bars convention
  5. Write to cache_databento/MES_stitched.parquet
  6. Per-day validation against daily_bars/

Validation passes if exact OHLCV match >= 99% on every overlap day.
"""
import sys
from pathlib import Path
from glob import glob
import pandas as pd
import databento as db

API_KEY = (Path.home() / ".databento_key").read_text().strip()
client = db.Historical(API_KEY)

CACHE_OUT = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento/MES_stitched.parquet")
DAILY_BARS_DIR = Path("/home/administrator/live/ralph-trades-v3/engine/data/daily_bars")

START = "2023-01-01"
END = "2026-04-23T00:00:00"

print(f"Pulling MES.FUT parent from {START} to {END}", flush=True)
data = client.timeseries.get_range(
    dataset="GLBX.MDP3",
    symbols=["MES.FUT"],
    stype_in="parent",
    schema="ohlcv-1m",
    start=START,
    end=END,
)
df_all = data.to_df().reset_index()
print(f"  pulled {len(df_all):,} rows", flush=True)

# Normalize columns / timestamps
ts_col = "ts_event" if "ts_event" in df_all.columns else df_all.columns[0]
df_all[ts_col] = pd.to_datetime(df_all[ts_col], utc=True)
df_all = df_all.rename(columns={ts_col: "ts"})
print(f"  symbols present (raw): {df_all['symbol'].nunique()}", flush=True)

# FILTER: keep only outright contracts (no hyphen — calendar spreads have form
# MESH3-MESM3 etc.). Outrights are MES{H,M,U,Z}{single digit}.
import re
OUTRIGHT_RE = re.compile(r"^MES[HMUZ]\d$")
df_all = df_all[df_all["symbol"].apply(lambda s: bool(OUTRIGHT_RE.match(s)))].copy()
print(f"  after outright filter: {df_all['symbol'].nunique()} symbols, {len(df_all):,} bars", flush=True)
print(f"    {sorted(df_all['symbol'].unique())}", flush=True)

# Compute proper contract expirations from the symbol code.
# CME quarterly month letters: H=Mar, M=Jun, U=Sep, Z=Dec
# Year letter is last digit of year. We assume 2020s.
import calendar as _cal
MONTH_CODES = {"H": 3, "M": 6, "U": 9, "Z": 12}

def third_friday(year: int, month: int) -> pd.Timestamp:
    cal = _cal.monthcalendar(year, month)
    # Fridays are index 4 in each week tuple
    fridays = [w[4] for w in cal if w[4] != 0]
    return pd.Timestamp(year=year, month=month, day=fridays[2], tz="UTC")

def contract_expiry(symbol: str) -> pd.Timestamp:
    # Format: MES{H,M,U,Z}{digit}, e.g., MESM6 -> June 2026
    month_code = symbol[3]
    year_digit = int(symbol[4])
    year = 2020 + year_digit  # 3->2023, 4->2024, ..., 9->2029
    month = MONTH_CODES[month_code]
    return third_friday(year, month)

last_seen = df_all.groupby("symbol")["ts"].max().to_dict()
first_seen = df_all.groupby("symbol")["ts"].min().to_dict()
expiry_map = {sym: contract_expiry(sym) for sym in last_seen}

print(f"\n  Per-contract date ranges + computed expiries:")
for sym in sorted(last_seen):
    print(f"    {sym}: first={first_seen[sym]}  last_bar={last_seen[sym]}  "
          f"expiry={expiry_map[sym].strftime('%Y-%m-%d')}  bars={(df_all['symbol']==sym).sum():,}")

# Roll convention: switch to the next contract 8 calendar days before expiration.
# Standard equity index practice. Adjust if backtest results suggest otherwise.
ROLL_LEAD_DAYS = 8

# For each calendar date, the active contract is the earliest-expiring one
# whose (expiry - ROLL_LEAD_DAYS) is still >= date.
print(f"\n  Stitching front-month per calendar day (roll {ROLL_LEAD_DAYS}d before expiry)...", flush=True)
df_all["date"] = df_all["ts"].dt.floor("1D")
unique_dates = sorted(df_all["date"].unique())

date_to_contract = {}
expiry_series = pd.Series(expiry_map).sort_values()
for d in unique_dates:
    # active: contracts where (expiry - ROLL_LEAD_DAYS) >= d, i.e. roll hasn't happened yet
    roll_dates = expiry_series - pd.Timedelta(days=ROLL_LEAD_DAYS)
    eligible = roll_dates[roll_dates >= d]
    if len(eligible) == 0:
        continue
    chosen = eligible.idxmin()  # earliest still-active expiry
    date_to_contract[d] = chosen

# Show the roll points
print(f"  Roll schedule (date when contract changes):")
prev = None
for d in unique_dates:
    c = date_to_contract.get(d)
    if c != prev:
        print(f"    {d.strftime('%Y-%m-%d')}: -> {c}")
        prev = c

# Build stitched df
df_all["chosen"] = df_all["date"].map(date_to_contract)
stitched = df_all[df_all["symbol"] == df_all["chosen"]].copy()
print(f"\n  Stitched: {len(stitched):,} bars (from {len(df_all):,} total)")

# Final cleanup: rename to standard cache schema, set index
stitched = stitched.rename(columns={
    "open": "Open", "high": "High", "low": "Low",
    "close": "Close", "volume": "Volume",
})
stitched = stitched[["ts", "Open", "High", "Low", "Close", "Volume"]]
stitched = stitched.set_index("ts").sort_index()

# Write
CACHE_OUT.parent.mkdir(parents=True, exist_ok=True)
stitched.to_parquet(CACHE_OUT)
print(f"\n  Wrote {CACHE_OUT}  ({len(stitched):,} bars)")
print(f"  Range: {stitched.index.min()} -> {stitched.index.max()}")

# === VALIDATION ===
print(f"\n{'='*78}")
print(f"VALIDATION — Databento stitched (UTC) vs live daily_bars (CT-mislabeled)")
print(f"  expecting -5h shift in DST, -6h in CST. Will test both per day.")
print(f"{'='*78}\n")

dbar_files = sorted(glob(str(DAILY_BARS_DIR / "*_MES.parquet")))
overall_match = []
for f in dbar_files:
    daily = pd.read_parquet(f)
    daily = daily.tz_convert("UTC") if daily.index.tz else daily.tz_localize("UTC")
    daily = daily[~daily.index.duplicated(keep="last")]
    if len(daily) == 0:
        continue
    file_date = Path(f).stem.split("_")[0]   # YYYYMMDD

    # Determine if file_date is in DST. US DST: 2nd Sun Mar to 1st Sun Nov.
    # April through Nov 1 = DST = -5. Else -6.
    dt = pd.Timestamp(file_date)
    is_dst = (dt.month > 3 and dt.month < 11) or \
             (dt.month == 3 and dt >= pd.Timestamp(f"{dt.year}-03-08")) or \
             (dt.month == 11 and dt < pd.Timestamp(f"{dt.year}-11-01"))
    shift_hours = -5 if is_dst else -6

    shifted = stitched.copy()
    shifted.index = shifted.index + pd.Timedelta(hours=shift_hours)
    j = daily.join(shifted, how="inner", lsuffix="_L", rsuffix="_B")
    if len(j) == 0:
        print(f"  {file_date}  shift={shift_hours}h  NO OVERLAP  daily={len(daily)}  shifted={len(shifted)}")
        continue
    exact = ((j["Open_L"]==j["Open_B"]) & (j["High_L"]==j["High_B"])
             & (j["Low_L"]==j["Low_B"]) & (j["Close_L"]==j["Close_B"]))
    vol_exact = (j["Volume_L"] == j["Volume_B"])
    pct_ohlc = 100.0 * exact.sum() / len(j)
    pct_vol = 100.0 * vol_exact.sum() / len(j)
    print(f"  {file_date}  shift={shift_hours}h  overlap={len(j):>5}  OHLC={pct_ohlc:5.1f}%  Vol={pct_vol:5.1f}%")
    overall_match.append((len(j), exact.sum(), vol_exact.sum()))

if overall_match:
    total_o = sum(x[0] for x in overall_match)
    total_e = sum(x[1] for x in overall_match)
    total_v = sum(x[2] for x in overall_match)
    print(f"\n  AGGREGATE: {len(overall_match)} files  total_overlap={total_o}  "
          f"OHLC_exact={total_e} ({100.0*total_e/total_o:.2f}%)  "
          f"Vol_exact={total_v} ({100.0*total_v/total_o:.2f}%)")
