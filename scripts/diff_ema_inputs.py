#!/usr/bin/env python3
"""diff_ema_inputs.py — Quantify live vs BT EMA-input drift for trend_mtf strategies.

Issue #309. This is the EMA-input layer follow-on to
`scripts/diff_live_vs_bt_bars.py`. While that script compares OHLCV bars,
this one walks the **EMA computation chain** that `trend_mtf` actually
runs (and that 8 of 30 enabled strategies are sensitive to) and reports:

  - 1m EMA crossover divergence between live IBKR feed and BT parquet cache
  - 15m HTF state divergence (close > ema vs close < ema) at each crossover
  - Per-day + per-instrument aggregation, including a divergence matrix

The 2026-05-20 investigation comment on #309 quantified this for a single
day (n=10 signals on Strategy 85, 4 divergences). The "Sample-size caveat"
section flagged that one day isn't enough — we need ≥5 days of per-bar
diff data. **This tool produces that data.**

Method
------
1. Load winner params (fast_period, slow_period, htf_ema_period) from DB
2. For each trading day in the window:
   a. Pull live 1m bars from `live_bars` (populated by PR #333)
   b. Load BT 1m bars from `engine/data/daily_bars/<YYYYMMDD>_<SYMBOL>.parquet`
   c. Trim both to a common timestamp window (intersection of available bars)
   d. Compute EMA(fast) and EMA(slow) on both 1m close series (same alpha
      formula as engine/src/indicators/numba_lib.py::ema_numba)
   e. Detect 1m crossovers in both; record agree/disagree at every bar
   f. Resample both 1m → 15m using `.resample("15min").agg(...)` matching
      engine/src/data/loader.py::resample_to_timeframe semantics
   g. Compute EMA(htf_ema_period) on both 15m close series
   h. Record HTF state (close > ema = bull / close < ema = bear) at every
      15m bar in both, and at every 1m crossover bar (via 15m ffill onto 1m)

Output
------
- `--format markdown` (default): Markdown report at
  `~/.pai/MEMORY/REPORTS/ema-drift/YYYY-MM-DD_strategy-<N>.md`
- `--format json`: emits a JSON line to stdout in addition to the Markdown
- `--telegram`: posts a short summary to Telegram when divergence > 0

Read-only. Zero writes to PG, parquet, or NT. Safe to run at any time.

Per the inline gotchas:
- feedback_postgres_tz_cast_date_trap: every date filter uses
  `AT TIME ZONE 'America/Denver'` so we compare on MT business days.
- feedback_curl_silent_telegram_failure: Telegram POST captures
  %{http_code} and branches on it.

Usage
-----
    python3 -m scripts.diff_ema_inputs --strategy-id 85
    python3 -m scripts.diff_ema_inputs --strategy-id 85 --days 5
    python3 -m scripts.diff_ema_inputs --strategy-id 85 --days 5 --format json
    python3 -m scripts.diff_ema_inputs --strategy-id 85 --days 5 --telegram

Exit codes
----------
    0   ran successfully (report written); divergence may or may not be present
    2   missing parquet cache, missing live_bars table, PG connection failure,
        or strategy_id not deployed
    3   nothing-to-diff: live_bars has zero overlap with parquet on the requested
        window (benign skip; wrapper treats 3 as success-with-no-alert)
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd


# ----------------------------------------------------------------------------
# Defaults
# ----------------------------------------------------------------------------

DEFAULT_REPORT_DIR = os.path.expanduser("~/.pai/MEMORY/REPORTS/ema-drift")
DEFAULT_DAYS = 5


# ----------------------------------------------------------------------------
# EMA — mirrors engine/src/indicators/numba_lib.py::ema_numba semantics
# ----------------------------------------------------------------------------

def ema(close: np.ndarray, span: int) -> np.ndarray:
    """Exponential moving average — same recursion as ema_numba.

    alpha = 2 / (span + 1)
    result[0] = close[0]
    result[i] = alpha * close[i] + (1 - alpha) * result[i-1]
    """
    n = len(close)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    alpha = 2.0 / (span + 1)
    out[0] = close[0]
    for i in range(1, n):
        out[i] = alpha * close[i] + (1.0 - alpha) * out[i - 1]
    return out


# ----------------------------------------------------------------------------
# Data structures
# ----------------------------------------------------------------------------

@dataclass
class DayDiff:
    """Per-day, per-instrument EMA-input divergence summary."""
    session_date_mt: date
    instrument_id: str

    live_bars: int = 0
    bt_bars: int = 0
    matched_1m_bars: int = 0

    # 1m crossover stats over matched window
    live_1m_xovers: int = 0
    bt_1m_xovers: int = 0
    xovers_both: int = 0
    xovers_live_only: int = 0
    xovers_bt_only: int = 0

    # 15m HTF bull/bear state divergence
    matched_15m_bars: int = 0
    htf_state_disagreement: int = 0
    htf_state_agreement: int = 0

    # HTF state at each 1m crossover (across union of crossover bars)
    crossover_htf_disagree: int = 0

    error: Optional[str] = None

    @property
    def total_xover_bars(self) -> int:
        return self.xovers_both + self.xovers_live_only + self.xovers_bt_only

    @property
    def xover_disagree_pct(self) -> float:
        t = self.total_xover_bars
        return 100.0 * (self.xovers_live_only + self.xovers_bt_only) / t if t else 0.0

    @property
    def htf_disagree_pct(self) -> float:
        t = self.matched_15m_bars
        return 100.0 * self.htf_state_disagreement / t if t else 0.0


@dataclass
class StrategyDiff:
    """Aggregate divergence across all (day, instrument) pairs."""
    strategy_id: int
    winner_id: str
    strategy_type: str
    instruments: list[str]
    params: dict
    days_requested: int

    day_diffs: list[DayDiff] = field(default_factory=list)

    @property
    def total_xover_bars(self) -> int:
        return sum(d.total_xover_bars for d in self.day_diffs)

    @property
    def total_xover_disagreements(self) -> int:
        return sum(d.xovers_live_only + d.xovers_bt_only for d in self.day_diffs)

    @property
    def total_15m_bars(self) -> int:
        return sum(d.matched_15m_bars for d in self.day_diffs)

    @property
    def total_htf_disagreements(self) -> int:
        return sum(d.htf_state_disagreement for d in self.day_diffs)

    @property
    def aggregate_xover_disagree_pct(self) -> float:
        return (
            100.0 * self.total_xover_disagreements / self.total_xover_bars
            if self.total_xover_bars else 0.0
        )

    @property
    def aggregate_htf_disagree_pct(self) -> float:
        return (
            100.0 * self.total_htf_disagreements / self.total_15m_bars
            if self.total_15m_bars else 0.0
        )


# ----------------------------------------------------------------------------
# PG access
# ----------------------------------------------------------------------------

def _get_db_url() -> str:
    """Resolve DATABASE_URL with the same fallback the sibling diff uses.

    Heroku-style ``postgres://`` is normalized to ``postgresql://`` because
    SQLAlchemy 1.4+ removed the bare ``postgres`` dialect alias.
    """
    url = os.environ.get("DATABASE_URL")
    if url:
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        return url
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "ralph")
    pw = os.environ.get("POSTGRES_PASSWORD", "ralph")
    db = os.environ.get("POSTGRES_DB", "ralph")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _fetch_winner_and_strategy(strategy_id: int) -> tuple[str, str, list[str], dict]:
    """Resolve a live_strategies.id to (winner_id, strategy_type, instruments, params).

    Returns winner_id, strategy_type_id, list of instrument_ids (a single
    entry today, but trend_mtf could in principle be deployed across siblings),
    and the parsed JSON params.
    """
    try:
        from sqlalchemy import create_engine, text
    except ImportError as e:
        print(f"sqlalchemy required: {e}", file=sys.stderr)
        sys.exit(2)

    url = _get_db_url()
    eng = create_engine(url, pool_pre_ping=True)

    sql = """
        SELECT w.id::text       AS winner_id,
               w.strategy_type_id AS strategy_type,
               w.instrument_id  AS instrument_id,
               w.parameters     AS params
        FROM live_strategies ls
        JOIN winners w ON w.id = ls.winner_id
        WHERE ls.id = :sid
    """
    try:
        with eng.connect() as conn:
            row = conn.execute(text(sql), {"sid": strategy_id}).fetchone()
    except Exception as e:
        print(f"strategy lookup failed: {e}", file=sys.stderr)
        sys.exit(2)
    finally:
        eng.dispose()

    if not row:
        print(f"strategy_id {strategy_id} not found in live_strategies", file=sys.stderr)
        sys.exit(2)

    winner_id = str(row[0])
    strategy_type = str(row[1])
    instrument_id = str(row[2])
    params_raw = row[3]
    params = params_raw if isinstance(params_raw, dict) else json.loads(params_raw)

    return winner_id, strategy_type, [instrument_id], params


def _fetch_live_bars_for_day(
    session_date_mt: date,
    instrument_id: str,
) -> pd.DataFrame:
    """Pull 1m live_bars for one MT session day. Returns UTC-naive indexed DataFrame.

    Per feedback_postgres_tz_cast_date_trap, we filter
    (bar_start_utc AT TIME ZONE 'America/Denver')::date — never
    bar_start_utc::date directly (the latter casts in dora's UTC).
    """
    try:
        from sqlalchemy import create_engine, text
    except ImportError as e:
        print(f"sqlalchemy required: {e}", file=sys.stderr)
        sys.exit(2)

    url = _get_db_url()
    eng = create_engine(url, pool_pre_ping=True)
    sql = """
        SELECT bar_start_utc, open, high, low, close, volume
        FROM live_bars
        WHERE timeframe = '1m'
          AND instrument_id = :iid
          AND (bar_start_utc AT TIME ZONE 'America/Denver')::date = :d
        ORDER BY bar_start_utc
    """
    try:
        with eng.connect() as conn:
            rows = conn.execute(text(sql), {"iid": instrument_id, "d": session_date_mt}).fetchall()
    except Exception as e:
        print(f"live_bars query failed: {e}", file=sys.stderr)
        sys.exit(2)
    finally:
        eng.dispose()

    if not rows:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    df = pd.DataFrame(rows, columns=["bar_start_utc", "open", "high", "low", "close", "volume"])
    # TIMESTAMPTZ → UTC-naive to match parquet
    df["bar_start_utc"] = (
        pd.to_datetime(df["bar_start_utc"], utc=True).dt.tz_convert("UTC").dt.tz_localize(None)
    )
    df = df.set_index("bar_start_utc").sort_index()
    df = df.rename(columns={
        "open": "Open", "high": "High", "low": "Low",
        "close": "Close", "volume": "Volume",
    })
    return df[["Open", "High", "Low", "Close", "Volume"]]


# ----------------------------------------------------------------------------
# Parquet access
# ----------------------------------------------------------------------------

def _bt_symbol(instrument_id: str) -> str:
    """Strip Ralph instrument-id suffix to the parquet base symbol (ES.v.0 → ES)."""
    return instrument_id.split(".")[0]


def _candidate_daily_bar_paths(
    instrument_id: str,
    session_date_mt: date,
    custom_dir: Optional[str],
) -> list[Path]:
    """Per-day parquet lookup paths (highest priority first).

    Daily bars are written by `executor._export_daily_bars_per_instrument`
    to `engine/data/daily_bars/<YYYYMMDD>_<SYMBOL>.parquet` where
    <YYYYMMDD> is the MT trading-day date (the day the session END falls in).
    """
    symbol = _bt_symbol(instrument_id)
    date_str = session_date_mt.strftime("%Y%m%d")
    fname = f"{date_str}_{symbol}.parquet"
    paths: list[Path] = []
    if custom_dir:
        paths.append(Path(custom_dir).expanduser() / fname)
    repo_root = Path(__file__).resolve().parent.parent
    paths.append(repo_root / "engine" / "data" / "daily_bars" / fname)
    return paths


def _load_bt_bars_for_day(
    instrument_id: str,
    session_date_mt: date,
    custom_cache_dir: Optional[str],
) -> tuple[Optional[pd.DataFrame], Optional[Path], Optional[str]]:
    """Load the day's bars from the per-day daily_bars parquet.

    Returns (df, path, error). df is UTC-naive indexed with
    Open/High/Low/Close/Volume — same shape as live.

    Filters the parquet to the same MT business day as session_date_mt.
    Parquet files cover ~2000 bars (multi-day window ending at the date's
    session end), so we slice to the MT-date bars to avoid contaminating
    the diff with non-overlapping windows.
    """
    for candidate in _candidate_daily_bar_paths(instrument_id, session_date_mt, custom_cache_dir):
        if candidate.exists():
            try:
                df = pd.read_parquet(candidate)
            except Exception as e:
                return None, candidate, f"parquet_read_failed: {e}"

            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)

            # Normalize column case
            rename = {}
            for col in df.columns:
                lc = col.lower()
                if lc in ("open", "high", "low", "close", "volume"):
                    rename[col] = lc.capitalize()
            if rename:
                df = df.rename(columns=rename)

            needed = {"Open", "High", "Low", "Close", "Volume"}
            missing = needed - set(df.columns)
            if missing:
                return None, candidate, f"parquet_missing_cols: {sorted(missing)}"

            # Filter to MT business day (same arithmetic as PG-side AT TIME ZONE)
            mt_idx = df.index.tz_localize("UTC").tz_convert("America/Denver")
            mask = mt_idx.date == session_date_mt
            sub = df.loc[mask, ["Open", "High", "Low", "Close", "Volume"]].copy()
            return sub, candidate, None

    return None, None, "parquet_not_found"


# ----------------------------------------------------------------------------
# Diff engine — the heart of the tool
# ----------------------------------------------------------------------------

def _resample_1m_to_15m(df_1m: pd.DataFrame) -> pd.DataFrame:
    """Resample 1m OHLCV to 15m using engine loader semantics.

    Mirrors engine/src/data/loader.py::resample_to_timeframe — Open=first,
    High=max, Low=min, Close=last, Volume=sum, then drop NaN rows (incomplete
    bars at edges). The strategy reads `df_15m["Close"]` so the Close column
    is the only one that matters for the HTF state, but we preserve the
    full OHLCV shape for parity with the engine path.
    """
    if df_1m.empty:
        return df_1m
    resampled = df_1m.resample("15min").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    })
    return resampled.dropna()


def _detect_crossovers(ema_fast: np.ndarray, ema_slow: np.ndarray) -> np.ndarray:
    """Return a boolean array of bars where fast crosses slow (either direction).

    Same logic as trend_mtf.generate_signals's crossover loop, but folded into
    a single boolean (long OR short crossover). The kind of crossover is
    inferred from the sign of (ema_fast - ema_slow) at that bar.
    """
    n = len(ema_fast)
    out = np.zeros(n, dtype=np.bool_)
    for i in range(1, n):
        # Long: fast crosses above slow
        if ema_fast[i] > ema_slow[i] and ema_fast[i - 1] <= ema_slow[i - 1]:
            out[i] = True
        # Short: fast crosses below slow
        elif ema_fast[i] < ema_slow[i] and ema_fast[i - 1] >= ema_slow[i - 1]:
            out[i] = True
    return out


def diff_one_day(
    instrument_id: str,
    session_date_mt: date,
    live_1m: pd.DataFrame,
    bt_1m: Optional[pd.DataFrame],
    bt_err: Optional[str],
    params: dict,
) -> DayDiff:
    """Compute EMA-input drift between live and BT for one (instrument, day)."""
    d = DayDiff(
        session_date_mt=session_date_mt,
        instrument_id=instrument_id,
    )
    d.live_bars = len(live_1m)

    if bt_1m is None:
        d.error = bt_err or "bt_unavailable"
        return d

    d.bt_bars = len(bt_1m)
    if live_1m.empty or bt_1m.empty:
        d.error = "live_or_bt_empty"
        return d

    # Trim to common 1m timestamp window (inner join on index)
    matched = live_1m.join(bt_1m, how="inner", lsuffix="_live", rsuffix="_bt")
    d.matched_1m_bars = len(matched)
    if d.matched_1m_bars < 30:
        # Too few bars to compute meaningful EMAs / detect crossovers
        d.error = f"insufficient_overlap: matched_bars={d.matched_1m_bars}"
        return d

    # --- 1m EMA layer ---
    fast = int(params.get("fast_period", 9))
    slow = int(params.get("slow_period", 21))

    close_live = matched["Close_live"].to_numpy(dtype=np.float64)
    close_bt = matched["Close_bt"].to_numpy(dtype=np.float64)

    ef_live = ema(close_live, fast)
    es_live = ema(close_live, slow)
    ef_bt = ema(close_bt, fast)
    es_bt = ema(close_bt, slow)

    xover_live = _detect_crossovers(ef_live, es_live)
    xover_bt = _detect_crossovers(ef_bt, es_bt)

    d.live_1m_xovers = int(xover_live.sum())
    d.bt_1m_xovers = int(xover_bt.sum())
    d.xovers_both = int((xover_live & xover_bt).sum())
    d.xovers_live_only = int((xover_live & ~xover_bt).sum())
    d.xovers_bt_only = int((~xover_live & xover_bt).sum())

    # --- 15m HTF layer ---
    # Resample BOTH 1m series to 15m using the engine's loader semantics.
    # We resample the live and BT 1m series separately (since each has its
    # own per-bar OHLC); the resample uses the trimmed common-window 1m
    # data so the 15m series compare like-for-like.
    live_1m_trimmed = live_1m.loc[matched.index, ["Open", "High", "Low", "Close", "Volume"]]
    bt_1m_trimmed = bt_1m.loc[matched.index, ["Open", "High", "Low", "Close", "Volume"]]

    live_15m = _resample_1m_to_15m(live_1m_trimmed)
    bt_15m = _resample_1m_to_15m(bt_1m_trimmed)

    # Inner-join 15m on timestamp
    matched_15m = live_15m.join(bt_15m, how="inner", lsuffix="_live", rsuffix="_bt")
    d.matched_15m_bars = len(matched_15m)

    if d.matched_15m_bars >= 2:
        htf_ema_p = int(params.get("htf_ema_period", 20))
        c15_live = matched_15m["Close_live"].to_numpy(dtype=np.float64)
        c15_bt = matched_15m["Close_bt"].to_numpy(dtype=np.float64)
        ema_15_live = ema(c15_live, htf_ema_p)
        ema_15_bt = ema(c15_bt, htf_ema_p)

        # HTF bull state: close > ema
        bull_live = c15_live > ema_15_live
        bull_bt = c15_bt > ema_15_bt

        d.htf_state_disagreement = int((bull_live != bull_bt).sum())
        d.htf_state_agreement = d.matched_15m_bars - d.htf_state_disagreement

        # HTF state at each 1m crossover bar — ffill 15m bull state onto 1m
        bull_live_15m_series = pd.Series(bull_live, index=matched_15m.index)
        bull_bt_15m_series = pd.Series(bull_bt, index=matched_15m.index)

        bull_live_at_1m = bull_live_15m_series.reindex(matched.index, method="ffill")
        bull_bt_at_1m = bull_bt_15m_series.reindex(matched.index, method="ffill")

        # At every UNION of 1m crossover bars (live ∪ bt), check whether
        # the HTF state agrees between live and BT.
        union_xovers = xover_live | xover_bt
        if union_xovers.any():
            x_idx = matched.index[union_xovers]
            l_state = bull_live_at_1m.loc[x_idx].astype(bool).to_numpy()
            b_state = bull_bt_at_1m.loc[x_idx].astype(bool).to_numpy()
            d.crossover_htf_disagree = int((l_state != b_state).sum())

    return d


# ----------------------------------------------------------------------------
# Trading-day enumeration
# ----------------------------------------------------------------------------

def _enumerate_trading_days(end_date_mt: date, n_days: int) -> list[date]:
    """Return the last n_days trading days (Mon-Fri) ending on end_date_mt.

    Cheap weekday-only filter (does not consult CME holiday calendar — those
    days will simply have no live_bars and skip via the bt_unavailable
    path). This keeps the script standalone-runnable on Mac without the
    engine venv.
    """
    out: list[date] = []
    cur = end_date_mt
    while len(out) < n_days:
        if cur.weekday() < 5:  # Mon=0 ... Fri=4
            out.append(cur)
        cur -= timedelta(days=1)
    return sorted(out)


# ----------------------------------------------------------------------------
# Report rendering
# ----------------------------------------------------------------------------

def render_report(sdiff: StrategyDiff) -> str:
    lines: list[str] = []
    lines.append(
        f"# EMA-Input Drift — Strategy {sdiff.strategy_id} ({sdiff.strategy_type})"
    )
    lines.append("")
    lines.append(
        f"Generated: {datetime.now(timezone.utc).isoformat()} UTC  •  "
        f"Issue #309 quantification tool"
    )
    lines.append("")
    lines.append(f"- **winner_id**: `{sdiff.winner_id}`")
    lines.append(f"- **strategy_type**: `{sdiff.strategy_type}`")
    lines.append(f"- **instruments**: `{', '.join(sdiff.instruments)}`")
    lines.append(
        f"- **params**: fast_period={sdiff.params.get('fast_period')}, "
        f"slow_period={sdiff.params.get('slow_period')}, "
        f"htf_ema_period={sdiff.params.get('htf_ema_period')}"
    )
    lines.append(f"- **days_requested**: {sdiff.days_requested}")
    lines.append(
        f"- **days_with_data**: {sum(1 for d in sdiff.day_diffs if d.error is None)}"
    )
    lines.append("")

    # Aggregate summary
    lines.append("## Aggregate divergence")
    lines.append("")
    if sdiff.total_xover_bars == 0 and sdiff.total_15m_bars == 0:
        lines.append("_No diffable data across the requested window._")
        lines.append("")
        return "\n".join(lines) + "\n"

    lines.append(
        f"- **1m EMA crossover divergence**: "
        f"{sdiff.total_xover_disagreements} / {sdiff.total_xover_bars} crossover bars  "
        f"= **{sdiff.aggregate_xover_disagree_pct:.1f}%** disagree"
    )
    lines.append(
        f"- **15m HTF state divergence**: "
        f"{sdiff.total_htf_disagreements} / {sdiff.total_15m_bars} 15m bars  "
        f"= **{sdiff.aggregate_htf_disagree_pct:.2f}%** disagree"
    )
    lines.append("")

    # Per-day, per-instrument table
    lines.append("## Per-day, per-instrument detail")
    lines.append("")
    lines.append(
        "| Date (MT) | Instrument | Live 1m | BT 1m | Matched 1m | "
        "Live xover | BT xover | Both | Live-only | BT-only | "
        "Matched 15m | HTF disagree | x-bar HTF disagree | Status |"
    )
    lines.append(
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"
    )
    for d in sdiff.day_diffs:
        if d.error:
            lines.append(
                f"| {d.session_date_mt} | {d.instrument_id} | "
                f"{d.live_bars} | {d.bt_bars} | — | — | — | — | — | — | — | — | — | "
                f"`{d.error}` |"
            )
        else:
            lines.append(
                f"| {d.session_date_mt} | {d.instrument_id} | "
                f"{d.live_bars} | {d.bt_bars} | {d.matched_1m_bars} | "
                f"{d.live_1m_xovers} | {d.bt_1m_xovers} | {d.xovers_both} | "
                f"{d.xovers_live_only} | {d.xovers_bt_only} | "
                f"{d.matched_15m_bars} | "
                f"{d.htf_state_disagreement} ({d.htf_disagree_pct:.1f}%) | "
                f"{d.crossover_htf_disagree} | OK |"
            )
    lines.append("")

    # Per-day xover divergence pct rollup
    valid_days = [d for d in sdiff.day_diffs if d.error is None and d.total_xover_bars > 0]
    if valid_days:
        lines.append("## Per-day rollup (days with crossover activity)")
        lines.append("")
        lines.append("| Date (MT) | xover disagree % | HTF disagree % |")
        lines.append("|---|---:|---:|")
        for d in valid_days:
            lines.append(
                f"| {d.session_date_mt} | {d.xover_disagree_pct:.1f}% | "
                f"{d.htf_disagree_pct:.2f}% |"
            )
        lines.append("")

    # Interpretation hint
    lines.append("## How to read this")
    lines.append("")
    lines.append(
        "- **xover disagree** = bars where one source emits an EMA crossover "
        "and the other doesn't (live-only + BT-only / total crossover-bars). "
        "Drives `F_BUG_EXTRA_TRADES` / under-trade classifications by the "
        "post-market audit. The 2026-05-20 investigation comment on #309 saw "
        "2/4 extras (50%) attributable to this layer for the one day it covered."
    )
    lines.append("")
    lines.append(
        "- **HTF disagree** = 15m bars where live and BT disagree on whether "
        "close is above or below EMA(htf_ema_period). Drives the trend_mtf "
        "filter divergence — same 1m crossover, different filter verdict. "
        "The investigation saw 2/4 extras (50%) attributable to this layer."
    )
    lines.append("")
    lines.append(
        "- **x-bar HTF disagree** = HTF disagreement specifically at bars "
        "where either live or BT detected a 1m crossover. This is the "
        "interaction term — it's only those bars where the HTF filter "
        "decision changed the actual signal output."
    )
    lines.append("")
    lines.append(
        "Out of scope per #309 (tooling-only):"
    )
    lines.append("- Fixing the 1m drift root cause")
    lines.append("- Force-aligning the 15m derivation")
    lines.append("- Backfilling IBKR 1m bars into the parquet path")
    lines.append("- Retiring or modifying Strategy 85 / 89 / 93")
    lines.append("")

    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------

def post_telegram(message: str) -> bool:
    """POST a short summary to Telegram. Captures HTTP status code, no silent
    `&& echo OK` chains (per feedback_curl_silent_telegram_failure).
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id or token.startswith("your_") or chat_id.startswith("your_"):
        print("telegram_skipped: placeholder or missing creds", file=sys.stderr)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": message[:4096], "parse_mode": "Markdown"}
    try:
        result = subprocess.run(
            [
                "curl",
                "-sS",
                "-o", "/dev/null",
                "-w", "%{http_code}",
                "-X", "POST",
                "-H", "Content-Type: application/json",
                "-d", json.dumps(payload),
                url,
            ],
            capture_output=True, text=True, timeout=15,
        )
    except Exception as e:
        print(f"telegram_post_failed: {e}", file=sys.stderr)
        return False
    code = (result.stdout or "").strip()
    if code != "200":
        print(f"telegram_post_non_200: code={code} stderr={result.stderr.strip()}", file=sys.stderr)
        return False
    return True


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Quantify live vs BT EMA-input drift for trend_mtf (issue #309).",
    )
    parser.add_argument(
        "--strategy-id",
        type=int,
        required=True,
        help="live_strategies.id — the deployed-strategy row to diff.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"Number of trading days (Mon-Fri) ending today (MT). Default {DEFAULT_DAYS}.",
    )
    parser.add_argument(
        "--end-date",
        default=None,
        help="MT trading-day end (YYYY-MM-DD). Defaults to today in America/Denver.",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Override daily_bars cache dir (default: engine/data/daily_bars relative to repo root).",
    )
    parser.add_argument(
        "--report-dir",
        default=DEFAULT_REPORT_DIR,
        help=f"Report output dir (default {DEFAULT_REPORT_DIR}).",
    )
    parser.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format. Both always write a Markdown report; 'json' "
             "additionally emits the summary as JSON on stdout.",
    )
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="POST a summary to Telegram when any divergence is detected.",
    )
    args = parser.parse_args()

    # Resolve end date in MT
    if args.end_date:
        end_date_mt = date.fromisoformat(args.end_date)
    else:
        try:
            from zoneinfo import ZoneInfo
            end_date_mt = datetime.now(ZoneInfo("America/Denver")).date()
        except Exception:
            end_date_mt = date.today()

    days = _enumerate_trading_days(end_date_mt, args.days)

    # Resolve winner + instruments + params
    winner_id, strategy_type, instruments, params = _fetch_winner_and_strategy(args.strategy_id)

    sdiff = StrategyDiff(
        strategy_id=args.strategy_id,
        winner_id=winner_id,
        strategy_type=strategy_type,
        instruments=instruments,
        params=params,
        days_requested=args.days,
    )

    for d in days:
        for instr in instruments:
            live_df = _fetch_live_bars_for_day(d, instr)
            bt_df, _bt_path, bt_err = _load_bt_bars_for_day(instr, d, args.cache_dir)
            dd = diff_one_day(instr, d, live_df, bt_df, bt_err, params)
            sdiff.day_diffs.append(dd)

    # If literally zero diffable data, exit 3 (benign)
    any_diff = any(
        d.matched_1m_bars > 0 or d.matched_15m_bars > 0 for d in sdiff.day_diffs
    )
    if not any_diff:
        print(
            f"diff_ema_inputs: no overlapping live ∩ BT bars across "
            f"{len(days)} trading days (end={end_date_mt}); exiting 3",
            file=sys.stderr,
        )
        return 3

    # Render & write report
    report = render_report(sdiff)
    rdir = Path(os.path.expanduser(args.report_dir))
    rdir.mkdir(parents=True, exist_ok=True)
    report_path = rdir / f"{end_date_mt.isoformat()}_strategy-{args.strategy_id}.md"
    report_path.write_text(report, encoding="utf-8")
    print(f"report_written: {report_path}")

    summary = {
        "strategy_id": sdiff.strategy_id,
        "winner_id": sdiff.winner_id,
        "strategy_type": sdiff.strategy_type,
        "instruments": sdiff.instruments,
        "days_requested": sdiff.days_requested,
        "days_with_data": sum(1 for d in sdiff.day_diffs if d.error is None),
        "total_xover_bars": sdiff.total_xover_bars,
        "total_xover_disagreements": sdiff.total_xover_disagreements,
        "aggregate_xover_disagree_pct": round(sdiff.aggregate_xover_disagree_pct, 2),
        "total_15m_bars": sdiff.total_15m_bars,
        "total_htf_disagreements": sdiff.total_htf_disagreements,
        "aggregate_htf_disagree_pct": round(sdiff.aggregate_htf_disagree_pct, 2),
        "report_path": str(report_path),
    }
    if args.format == "json":
        print(json.dumps(summary, sort_keys=True))

    if args.telegram and (sdiff.total_xover_disagreements > 0 or sdiff.total_htf_disagreements > 0):
        msg = (
            f"📊 *EMA-input drift* — strategy {sdiff.strategy_id} "
            f"({sdiff.strategy_type})\n"
            f"Window: last {sdiff.days_requested} trading days "
            f"(end {end_date_mt.isoformat()})\n"
            f"1m xover disagree: "
            f"{sdiff.total_xover_disagreements} / {sdiff.total_xover_bars} "
            f"({sdiff.aggregate_xover_disagree_pct:.1f}%)\n"
            f"15m HTF disagree: "
            f"{sdiff.total_htf_disagreements} / {sdiff.total_15m_bars} "
            f"({sdiff.aggregate_htf_disagree_pct:.2f}%)\n"
            f"Report: `{report_path}`"
        )
        ok = post_telegram(msg)
        if not ok:
            print("telegram_summary_failed", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
