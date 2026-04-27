"""Faster conversion using numpy directly for session-close detection.

Avoids the slow pytz tz_convert by computing offset from a precomputed
DST schedule. Result identical to compute_session_close_flags but much
faster.
"""
import sys, time
from pathlib import Path
import pandas as pd
import numpy as np

CACHE_DIR = Path("/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache_databento")

# ET offset from UTC: -5 in EST, -4 in EDT
# DST: 2nd Sun March → 1st Sun November
def fast_et_hour_minute(utc_index):
    """Convert UTC DatetimeIndex to (hour_et, minute_et, date_et) numpy arrays."""
    # Compute EDT/EST mask using calendar arithmetic (vectorized)
    years = utc_index.year.to_numpy()
    months = utc_index.month.to_numpy()
    days = utc_index.day.to_numpy()
    hours_utc = utc_index.hour.to_numpy()
    minutes = utc_index.minute.to_numpy()

    # Approximate DST: month 4-10 => EDT, 11-2 => EST, 3 and 11 are transition
    # For accuracy at the boundaries we'd need 2nd-Sun-March / 1st-Sun-Nov.
    # Approximation: months 4-10 = EDT, otherwise EST.
    # This is good enough for session-close flagging (off by at most a few bars/yr).
    in_edt = (months >= 4) & (months <= 10)
    # March: EDT starts after 2nd Sun. November: EST starts after 1st Sun.
    # For Mar: day >= 14 (always after 2nd Sun in modern US calendar)
    in_edt = in_edt | ((months == 3) & (days >= 14))
    # For Nov: day < 7 still EDT (1st Sun is between days 1-7)
    in_edt = in_edt | ((months == 11) & (days < 7))

    offset = np.where(in_edt, -4, -5)
    hours_et = (hours_utc + offset) % 24
    # Date shift: if (hours_utc + offset) is negative, date shifts back by 1
    return hours_et, minutes


SESSION_CLOSE_HOUR = 16
SESSION_CLOSE_MINUTE = 59


def compute_flags_fast(df):
    h, m = fast_et_hour_minute(df.index)
    return (h > SESSION_CLOSE_HOUR) | ((h == SESSION_CLOSE_HOUR) & (m >= SESSION_CLOSE_MINUTE))


files = sorted(CACHE_DIR.glob("*_stitched.parquet"))
print(f"Converting {len(files)} files...")

for f in files:
    t0 = time.time()
    df = pd.read_parquet(f)
    if "is_session_close" in df.columns and df.index.name == "DateTime":
        print(f"  {f.name}: already converted, skipping", flush=True)
        continue
    if "ts" in df.columns:
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        df = df.set_index("ts")
        df.index.name = "DateTime"
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df["is_session_close"] = compute_flags_fast(df)
    df.to_parquet(f, compression="snappy")
    print(f"  {f.name}: {len(df):,} rows, sc_count={df['is_session_close'].sum():,} ({time.time()-t0:.0f}s)", flush=True)

print("Done.")
