"""Fast sampling validation: for each instrument, sample 200 random
timestamps from each daily_bars file, look them up in the cache (after
shift), compare OHLCV. Bounded memory, bounded time.
"""
import random
from glob import glob
from pathlib import Path
import pandas as pd

CACHE_DIR = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento")
DAILY_DIR = Path("/home/administrator/live/ralph-trades-v3/engine/data/daily_bars")

ACTIVE = ["MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM", "CL"]
SAMPLE_PER_FILE = 200
random.seed(42)

def is_dst(date):
    return ((date.month > 3 and date.month < 11) or
            (date.month == 3 and date >= pd.Timestamp(f"{date.year}-03-08")) or
            (date.month == 11 and date < pd.Timestamp(f"{date.year}-11-01")))

print(f"{'name':<6} {'cache_bars':>12} {'sampled':>8} {'in_cache':>9} {'OHLC%':>8} {'Vol%':>8} {'last_bar'}")
print("-" * 90)

for name in ACTIVE:
    cp = CACHE_DIR / f"{name}_stitched.parquet"
    if not cp.exists():
        print(f"  {name:<4} MISSING"); continue
    cache = pd.read_parquet(cp)
    if "ts" in cache.columns:
        cache["ts"] = pd.to_datetime(cache["ts"], utc=True)
        cache = cache.set_index("ts").sort_index()
    elif cache.index.tz is None:
        cache.index = cache.index.tz_localize("UTC")

    daily_files = sorted(glob(str(DAILY_DIR / f"*_{name}.parquet")))
    sampled = found = ohlc_match = vol_match = 0
    for f in daily_files:
        d = pd.read_parquet(f)
        if d.index.tz is None: d.index = d.index.tz_localize("UTC")
        d = d[~d.index.duplicated(keep="last")]
        if len(d) == 0: continue
        n = min(SAMPLE_PER_FILE, len(d))
        sample_idx = random.sample(range(len(d)), n)
        file_date = pd.Timestamp(Path(f).stem.split("_")[0])
        shift = pd.Timedelta(hours=-5 if is_dst(file_date) else -6)
        for i in sample_idx:
            sampled += 1
            ts = d.index[i]
            cache_ts = ts - shift   # convert daily-bars-time back to cache-UTC
            if cache_ts in cache.index:
                found += 1
                cache_row = cache.loc[cache_ts]
                # Handle duplicates (loc on duplicate index returns DataFrame)
                if isinstance(cache_row, pd.DataFrame):
                    cache_row = cache_row.iloc[0]
                d_row = d.iloc[i]
                if (d_row["Open"] == cache_row["Open"] and d_row["High"] == cache_row["High"]
                    and d_row["Low"] == cache_row["Low"] and d_row["Close"] == cache_row["Close"]):
                    ohlc_match += 1
                if d_row["Volume"] == cache_row["Volume"]:
                    vol_match += 1
    if sampled == 0:
        print(f"  {name:<4} no daily_bars"); continue
    if found == 0:
        print(f"  {name:<4} NO_OVERLAP  cache last={cache.index[-1]}"); continue
    pct_o = 100.0 * ohlc_match / found
    pct_v = 100.0 * vol_match / found
    print(f"  {name:<4} {len(cache):>12,} {sampled:>8} {found:>9} {pct_o:>7.2f}% {pct_v:>7.2f}% {cache.index[-1]}")
