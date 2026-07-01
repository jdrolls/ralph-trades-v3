#!/usr/bin/env python3
"""bar_drift_analyzer.py — Reusable live vs BT bar-data divergence analyzer.

Issue #309 (parent #301).

Purpose
-------
Given a (live_strategy_id, date) pair, produce a side-by-side diff of the
bar data the LIVE executor saw vs the bar data the BACKTESTER used, plus
EMA crossover and HTF-state divergence maps with per-divergence
classifications.

The sibling tools `scripts/diff_live_vs_bt_bars.py` and
`scripts/diff_ema_inputs.py` ship a similar diff for `trend_mtf` specifically.
This tool is the **generalized investigation lens** — it is the reusable
forensic instrument we point at tomorrow's PMC findings (#357-#362) or any
future F_BUG_EXTRA_TRADES audit hit.

Read-only. Zero writes to PG, parquet, or NT.

Data sources
------------
Live side:
    PG `live_bars` table (PR #333 / migration v5.2.4_live_bars.sql).
    `engine/src/tradovate/ibkr_feed.py:_record_live_bars` writes here on
    every completed 1m bar, gap-fill, and historical-load.

    IMPORTANT — known producer-consumer gap (documented in --help):
    `live_bars` captures what the IBKR feed PERSISTED, not necessarily
    what the executor's in-memory `md_feed` buffer EVALUATED at
    signal-decision time. Per the 2026-05-21 PR #344 follow-up comment
    on #309: the executor's signal-evaluation snapshot may differ from
    the persisted feed. Treat `live_bars` as "best-effort live
    reconstruction" — divergences localized to crossover bars MAY be
    explained by md_feed-vs-live_bars sampling drift, not real bar
    divergence. A future tool (`executor_bars` persistence, not yet
    shipped) would close that gap.

BT side:
    `engine/data/daily_bars/<YYYYMMDD>_<SYMBOL>.parquet` written by the
    executor's per-day OHLCV exporter. Falls back to `ssh ralph-live cat` if
    the file is not present locally.

Acceptance criteria covered (ISC #1-8 from issue #309 body)
-----------------------------------------------------------
1. Bar fetch (1m + HTF) for both live and BT sides over a date.
2. Diff output: per-bar Close delta, timestamp alignment check, bar
   count comparison.
3. EMA computation reads `winners.parameters` JSONB — not hardcoded.
   Per-strategy-type param adapter handles trend_mtf / orb / bb_squeeze
   schemas gracefully.
4. Crossover map: timestamps where fast crosses slow on each series.
5. HTF state map at each crossover.
6. Classification per divergence: LIVE_ONLY_CROSSOVER /
   BT_ONLY_CROSSOVER / HTF_STATE_DIVERGENCE / BAR_DATA_DELTA / UNKNOWN.
7. Output formats: default human-readable + `--json` + persisted
   report at `engine/reports/bar_drift/bar_drift_<sid>_<date>.json`.
8. CLI: `python3 engine/scripts/bar_drift_analyzer.py
   --strategy-id <int> --date YYYY-MM-DD [--json] [--out <path>]`.

Gotchas honored
---------------
- feedback_postgres_tz_cast_date_trap: every date filter uses
  `AT TIME ZONE 'America/Denver'` so we compare on MT business days.
- ema_numba parity: EMA recurrence mirrors
  `engine/src/indicators/numba_lib.py::ema_numba` byte-for-byte
  (alpha = 2/(span+1); seed = close[0]; same recursion).
- Per-strategy param adapter: trend_mtf has htf_ema_period; orb does
  not — we degrade gracefully to "no HTF analysis" rather than crash.
- Anchor-marker parsing: `--json` flag detection is argparse-typed, not
  string-matched; date parsing uses `date.fromisoformat`.
- Synthetic-fixture test: `--self-test` injects divergent live vs BT
  and asserts the analyzer reports them. Without this the tool is
  verified-by-coincidence.

Exit codes
----------
    0   ran successfully; divergence may or may not be present
    1   missing data on one or both sides (live_bars empty AND/OR parquet
        absent); partial report still emitted if at least one side has bars
    2   internal error (PG connect failure, params malformed, etc.)

CLI
---
    python3 engine/scripts/bar_drift_analyzer.py \\
        --strategy-id 85 \\
        --date 2026-05-20
    python3 engine/scripts/bar_drift_analyzer.py \\
        --strategy-id 85 --date 2026-05-20 --json
    python3 engine/scripts/bar_drift_analyzer.py \\
        --strategy-id 85 --date 2026-05-20 \\
        --out /tmp/sid85_20260520.json
    python3 engine/scripts/bar_drift_analyzer.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd


# ----------------------------------------------------------------------------
# Defaults & constants
# ----------------------------------------------------------------------------

DEFAULT_REPORT_DIR = "engine/reports/bar_drift"

# Threshold for tagging a per-bar Close delta as BAR_DATA_DELTA, expressed
# in TICKS (instrument-agnostic). The runtime threshold price is
# `tick_size * threshold_ticks` per instrument.
#
# Issue #366 root cause: prior versions hardcoded a $0.50 absolute-price
# threshold (2 ticks of ES at 0.25), which silently became 50 ticks for
# MCL (tick 0.01) and 5 ticks for RTY (tick 0.10). Different instruments
# were not comparable. The fix is per-instrument tick normalization.
DEFAULT_CLOSE_DELTA_TICKS = 2.0

# Last-resort fallback tick size if PG lookup fails AND `--tick-size` is
# not provided. Matches ES.v.0 for backward-compatibility with pre-#366
# runs, but a WARNING is emitted to stderr whenever we fall back here so
# the operator knows the report is not tick-comparable to other instruments.
DEFAULT_TICK_SIZE = 0.25

# Divergence kinds (ISC #6)
DIV_LIVE_ONLY_CROSSOVER = "LIVE_ONLY_CROSSOVER"
DIV_BT_ONLY_CROSSOVER = "BT_ONLY_CROSSOVER"
DIV_HTF_STATE_DIVERGENCE = "HTF_STATE_DIVERGENCE"
DIV_BAR_DATA_DELTA = "BAR_DATA_DELTA"
DIV_UNKNOWN = "UNKNOWN"


# ----------------------------------------------------------------------------
# EMA — mirrors engine/src/indicators/numba_lib.py::ema_numba exactly
# ----------------------------------------------------------------------------

def ema(close: np.ndarray, span: int) -> np.ndarray:
    """EMA recurrence matching ema_numba byte-for-byte.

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
# Per-strategy-type param adapter
# ----------------------------------------------------------------------------

@dataclass
class EMAParams:
    """Normalized EMA parameter set across strategy types.

    `htf_ema_period` is Optional — strategies like orb / bb_squeeze /
    rsi_bounce don't use a higher-timeframe EMA filter, so we degrade
    to 1m-only analysis rather than crash.
    """
    fast_period: Optional[int]
    slow_period: Optional[int]
    htf_ema_period: Optional[int]
    htf_timeframe: Optional[str]  # "15m" by default for trend_mtf
    has_ema_logic: bool


def adapt_params(strategy_type: str, raw_params: dict) -> EMAParams:
    """Translate per-strategy-type JSONB params into a canonical EMA shape.

    trend_mtf: fast_period / slow_period / htf_ema_period (htf="15m")
    trend:     fast_period / slow_period (no HTF)
    orb:       no EMA logic — set has_ema_logic=False, only do bar diff
    bb_squeeze / bb_fade / vwap_bands / rsi_bounce / etc: no EMA crossover
        logic — set has_ema_logic=False
    """
    st = (strategy_type or "").lower()
    if st == "trend_mtf":
        return EMAParams(
            fast_period=int(raw_params.get("fast_period", 9)),
            slow_period=int(raw_params.get("slow_period", 21)),
            htf_ema_period=int(raw_params.get("htf_ema_period", 20)),
            htf_timeframe="15m",
            has_ema_logic=True,
        )
    if st == "trend":
        return EMAParams(
            fast_period=int(raw_params.get("fast_period", 9)),
            slow_period=int(raw_params.get("slow_period", 21)),
            htf_ema_period=None,
            htf_timeframe=None,
            has_ema_logic=True,
        )
    # All other strategy types: no EMA crossover logic to compare; we
    # still do the bar-diff portion of the analysis.
    return EMAParams(
        fast_period=None,
        slow_period=None,
        htf_ema_period=None,
        htf_timeframe=None,
        has_ema_logic=False,
    )


# ----------------------------------------------------------------------------
# Strategy / winner resolution
# ----------------------------------------------------------------------------

def _get_db_url() -> str:
    """Resolve DATABASE_URL with the same fallback chain other scripts use."""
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


def fetch_tick_size_for_instrument(instrument_id: str) -> Optional[float]:
    """Resolve `instruments.tick_size` for an instrument id.

    Returns None on lookup failure (PG down, instrument absent, NULL value)
    so the caller can fall back to `--tick-size` override or
    `DEFAULT_TICK_SIZE` with a warning. Never exits.

    Issue #366: tick-aware drift analysis requires per-instrument tick
    size. ES tick=0.25 / MCL tick=0.01 / RTY tick=0.10 differ by 25x,
    so a fixed price threshold is meaningless across the portfolio.
    """
    try:
        from sqlalchemy import create_engine, text
    except ImportError:
        return None
    url = _get_db_url()
    try:
        eng = create_engine(url, pool_pre_ping=True)
        with eng.connect() as conn:
            row = conn.execute(
                text("SELECT tick_size FROM instruments WHERE id = :iid"),
                {"iid": instrument_id},
            ).fetchone()
    except Exception as e:
        print(
            f"[bar_drift_analyzer] tick_size lookup failed for {instrument_id}: {e}",
            file=sys.stderr,
        )
        return None
    finally:
        try:
            eng.dispose()
        except Exception:
            pass
    if not row or row[0] is None:
        return None
    return float(row[0])


def fetch_winner_for_strategy(strategy_id: int) -> dict:
    """Resolve live_strategies.id → winner fields needed for EMA analysis.

    Returns dict with keys: winner_id, strategy_type, instrument_id, params.
    Exits 2 on failure.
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

    raw_params = row[3]
    params = raw_params if isinstance(raw_params, dict) else json.loads(raw_params)
    return {
        "winner_id": str(row[0]),
        "strategy_type": str(row[1]),
        "instrument_id": str(row[2]),
        "params": params,
    }


# ----------------------------------------------------------------------------
# Bar fetchers
# ----------------------------------------------------------------------------

def fetch_live_bars(instrument_id: str, session_date_mt: date) -> pd.DataFrame:
    """Pull 1m live_bars for an MT session day. Returns UTC-naive indexed.

    feedback_postgres_tz_cast_date_trap: filter via AT TIME ZONE
    'America/Denver' so we compare on MT business days, not UTC days.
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
            rows = conn.execute(
                text(sql),
                {"iid": instrument_id, "d": session_date_mt},
            ).fetchall()
    except Exception as e:
        print(f"live_bars query failed: {e}", file=sys.stderr)
        # Empty frame, NOT exit — caller may still have parquet to diff
        eng.dispose()
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    finally:
        eng.dispose()

    if not rows:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    df = pd.DataFrame(
        rows,
        columns=["bar_start_utc", "open", "high", "low", "close", "volume"],
    )
    df["bar_start_utc"] = (
        pd.to_datetime(df["bar_start_utc"], utc=True)
        .dt.tz_convert("UTC")
        .dt.tz_localize(None)
    )
    df = df.set_index("bar_start_utc").sort_index()
    df = df.rename(columns={
        "open": "Open", "high": "High", "low": "Low",
        "close": "Close", "volume": "Volume",
    })
    return df[["Open", "High", "Low", "Close", "Volume"]]


def _bt_symbol(instrument_id: str) -> str:
    """ES.v.0 → ES."""
    return instrument_id.split(".")[0]


def _candidate_parquet_paths(instrument_id: str, session_date_mt: date) -> list[Path]:
    """Local parquet candidates, repo-root-relative first."""
    symbol = _bt_symbol(instrument_id)
    fname = f"{session_date_mt.strftime('%Y%m%d')}_{symbol}.parquet"
    # repo_root: this file is engine/scripts/bar_drift_analyzer.py
    repo_root = Path(__file__).resolve().parent.parent.parent
    paths = [
        repo_root / "engine" / "data" / "daily_bars" / fname,
        Path.home() / "live" / "ralph-trades-v3" / "engine" / "data" / "daily_bars" / fname,
    ]
    return paths


def fetch_bt_bars(
    instrument_id: str,
    session_date_mt: date,
) -> tuple[pd.DataFrame, Optional[str], Optional[str]]:
    """Load BT 1m bars for one MT session day.

    Returns (df, source_path_used, error_msg). Tries local first; if
    not found, attempts `ssh ralph-live cat <path>` and reads via BytesIO.
    Best-effort — caller should handle empty df.
    """
    symbol = _bt_symbol(instrument_id)
    fname = f"{session_date_mt.strftime('%Y%m%d')}_{symbol}.parquet"

    # Local lookup
    for candidate in _candidate_parquet_paths(instrument_id, session_date_mt):
        if candidate.exists():
            try:
                df = pd.read_parquet(candidate)
            except Exception as e:
                return (
                    pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]),
                    str(candidate),
                    f"parquet_read_failed: {e}",
                )
            df = _normalize_parquet_df(df, session_date_mt)
            return df, str(candidate), None

    # Remote fallback: ssh ralph-live cat <path>
    remote_path = f"~/live/ralph-trades-v3/engine/data/daily_bars/{fname}"
    try:
        import subprocess
        from io import BytesIO
        result = subprocess.run(
            ["ssh", "ralph-live", f"cat {remote_path}"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            return (
                pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]),
                None,
                f"parquet_not_found_local_or_remote: ssh_rc={result.returncode}",
            )
        df = pd.read_parquet(BytesIO(result.stdout))
        df = _normalize_parquet_df(df, session_date_mt)
        return df, f"dora:{remote_path}", None
    except Exception as e:
        return (
            pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]),
            None,
            f"parquet_remote_fetch_failed: {e}",
        )


def _normalize_parquet_df(df: pd.DataFrame, session_date_mt: date) -> pd.DataFrame:
    """Normalize parquet bars to UTC-naive index, MT-business-day filter."""
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_convert("UTC").tz_localize(None)

    rename = {}
    for col in df.columns:
        lc = col.lower()
        if lc in ("open", "high", "low", "close", "volume"):
            rename[col] = lc.capitalize()
    if rename:
        df = df.rename(columns=rename)

    needed = {"Open", "High", "Low", "Close", "Volume"}
    for col in needed - set(df.columns):
        df[col] = np.nan

    # Filter to MT business day
    mt_idx = df.index.tz_localize("UTC").tz_convert("America/Denver")
    mask = mt_idx.date == session_date_mt
    sub = df.loc[mask, ["Open", "High", "Low", "Close", "Volume"]].copy()
    return sub


# ----------------------------------------------------------------------------
# Resampling + diff primitives
# ----------------------------------------------------------------------------

def resample_to_htf(df_1m: pd.DataFrame, htf: str) -> pd.DataFrame:
    """Resample 1m → htf using engine loader semantics.

    Mirrors engine/src/data/loader.py::resample_to_timeframe — Open=first,
    High=max, Low=min, Close=last, Volume=sum, then dropna at edges.
    """
    if df_1m.empty:
        return df_1m
    # pandas 2.x uses '15min', '1h'; canonicalize "15m" → "15min" etc.
    pd_freq = htf.replace("m", "min").replace("hmin", "h")
    if htf.endswith("h"):
        pd_freq = htf  # 1h is already valid
    resampled = df_1m.resample(pd_freq).agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }).dropna(subset=["Close"])
    return resampled


def detect_crossovers(close: np.ndarray, fast: int, slow: int) -> tuple[list[int], list[int]]:
    """Return (long_xover_indices, short_xover_indices).

    Mirrors trend_mtf.generate_signals crossover detection exactly.
    """
    n = len(close)
    if n < 2:
        return [], []
    ema_fast = ema(close, fast)
    ema_slow = ema(close, slow)
    longs: list[int] = []
    shorts: list[int] = []
    for i in range(1, n):
        if ema_fast[i] > ema_slow[i] and ema_fast[i - 1] <= ema_slow[i - 1]:
            longs.append(i)
        if ema_fast[i] < ema_slow[i] and ema_fast[i - 1] >= ema_slow[i - 1]:
            shorts.append(i)
    return longs, shorts


def htf_state_at(df_htf: pd.DataFrame, htf_span: int) -> pd.Series:
    """Return a per-htf-bar boolean Series: True=bullish (close > ema), False=bearish."""
    if df_htf.empty:
        return pd.Series(dtype=bool)
    close = df_htf["Close"].values
    ema_htf = ema(close, htf_span)
    return pd.Series(close > ema_htf, index=df_htf.index)


# ----------------------------------------------------------------------------
# Divergence classification
# ----------------------------------------------------------------------------

@dataclass
class Divergence:
    """One classified divergence point."""
    timestamp_utc: str
    kind: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class BarDriftReport:
    """Complete analyzer output. Serializes to JSON cleanly."""
    strategy_id: int
    winner_id: str
    strategy_type: str
    instrument_id: str
    session_date_mt: str
    params: dict

    # Bar fetch outcomes
    live_bar_count_1m: int
    bt_bar_count_1m: int
    bt_parquet_source: Optional[str]
    bt_parquet_error: Optional[str]
    live_bars_available: bool
    bt_bars_available: bool

    # Bar-level diff — RAW PRICE (preserved for back-compat with prior
    # dashboards that may consume these columns)
    matched_1m_bars: int
    bar_data_deltas: int
    median_abs_close_delta: float
    max_abs_close_delta: float
    timestamp_misalignment_count: int

    # Bar-level diff — TICK-NORMALIZED (issue #366). These are the
    # cross-instrument-comparable numbers. Use these for any analysis
    # that compares ES / MCL / RTY / etc against each other.
    tick_size: float
    tick_size_source: str  # "pg" | "cli_override" | "default_fallback"
    threshold_ticks: float
    median_abs_close_delta_ticks: float
    max_abs_close_delta_ticks: float
    pct_bars_exceeding_threshold: float

    # EMA crossover diff (if has_ema_logic)
    has_ema_logic: bool
    live_xover_count: int
    bt_xover_count: int
    xovers_live_only: int
    xovers_bt_only: int
    xovers_both: int

    # HTF state diff (if htf_ema_period)
    matched_htf_bars: int
    htf_state_disagreement_bars: int
    crossover_htf_state_divergences: int

    # Classified divergences (ISC #6)
    divergences: list[Divergence]

    # Verification
    verified: bool
    exit_code: int
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["divergences"] = [asdict(div) for div in self.divergences]
        return d


def classify_divergences(
    df_live_1m: pd.DataFrame,
    df_bt_1m: pd.DataFrame,
    df_live_htf: pd.DataFrame,
    df_bt_htf: pd.DataFrame,
    p: EMAParams,
    tick_size: float,
    close_delta_ticks: float,
) -> tuple[list[Divergence], dict]:
    """Walk both sides; emit one Divergence per disagreement bar.

    Returns (divergences, stats_dict). stats_dict carries the aggregate
    counters the BarDriftReport needs.

    Per ISC #6, each divergence is tagged with one of:
        LIVE_ONLY_CROSSOVER
        BT_ONLY_CROSSOVER
        HTF_STATE_DIVERGENCE
        BAR_DATA_DELTA
        UNKNOWN (catch-all reserved for future shapes)
    """
    divs: list[Divergence] = []
    stats: dict[str, Any] = {
        "matched_1m_bars": 0,
        "bar_data_deltas": 0,
        "median_abs_close_delta": 0.0,
        "max_abs_close_delta": 0.0,
        "median_abs_close_delta_ticks": 0.0,
        "max_abs_close_delta_ticks": 0.0,
        "pct_bars_exceeding_threshold": 0.0,
        "timestamp_misalignment_count": 0,
        "live_xover_count": 0,
        "bt_xover_count": 0,
        "xovers_live_only": 0,
        "xovers_bt_only": 0,
        "xovers_both": 0,
        "matched_htf_bars": 0,
        "htf_state_disagreement_bars": 0,
        "crossover_htf_state_divergences": 0,
    }

    # --- Bar-level intersection on 1m timestamps ---
    common_1m = df_live_1m.index.intersection(df_bt_1m.index)
    only_live = df_live_1m.index.difference(df_bt_1m.index)
    only_bt = df_bt_1m.index.difference(df_live_1m.index)
    stats["timestamp_misalignment_count"] = int(len(only_live) + len(only_bt))
    stats["matched_1m_bars"] = int(len(common_1m))

    if len(common_1m) > 0:
        live_aligned = df_live_1m.loc[common_1m, "Close"].to_numpy()
        bt_aligned = df_bt_1m.loc[common_1m, "Close"].to_numpy()
        deltas = np.abs(live_aligned - bt_aligned)
        threshold = tick_size * close_delta_ticks
        stats["median_abs_close_delta"] = float(np.median(deltas)) if len(deltas) else 0.0
        stats["max_abs_close_delta"] = float(np.max(deltas)) if len(deltas) else 0.0
        # Tick-normalized counterparts (issue #366) — these are the
        # numbers that are comparable across instruments.
        if tick_size > 0 and len(deltas):
            deltas_ticks = deltas / tick_size
            stats["median_abs_close_delta_ticks"] = float(np.median(deltas_ticks))
            stats["max_abs_close_delta_ticks"] = float(np.max(deltas_ticks))
        # Emit BAR_DATA_DELTA divergences (cap to first 200 to keep report sane)
        ts_list = common_1m.tolist()
        bd_count = 0
        for i in range(len(ts_list)):
            if deltas[i] > threshold:
                bd_count += 1
                if len(divs) < 200:  # hard cap on emitted divergences
                    divs.append(Divergence(
                        timestamp_utc=pd.Timestamp(ts_list[i]).isoformat(),
                        kind=DIV_BAR_DATA_DELTA,
                        detail={
                            "live_close": float(live_aligned[i]),
                            "bt_close": float(bt_aligned[i]),
                            "delta": float(live_aligned[i] - bt_aligned[i]),
                            "delta_ticks": (
                                float((live_aligned[i] - bt_aligned[i]) / tick_size)
                                if tick_size > 0 else None
                            ),
                            "threshold_ticks": close_delta_ticks,
                            "threshold_price": float(threshold),
                            "tick_size": float(tick_size),
                        },
                    ))
        stats["bar_data_deltas"] = bd_count
        stats["pct_bars_exceeding_threshold"] = (
            float(bd_count) / float(len(common_1m)) * 100.0
        )

    # --- EMA crossover diff (only if strategy has EMA logic) ---
    if p.has_ema_logic and p.fast_period and p.slow_period and len(common_1m) > 1:
        live_close_aligned = df_live_1m.loc[common_1m, "Close"].to_numpy()
        bt_close_aligned = df_bt_1m.loc[common_1m, "Close"].to_numpy()

        live_long, live_short = detect_crossovers(
            live_close_aligned, p.fast_period, p.slow_period
        )
        bt_long, bt_short = detect_crossovers(
            bt_close_aligned, p.fast_period, p.slow_period
        )
        live_xover_idx = set(live_long) | set(live_short)
        bt_xover_idx = set(bt_long) | set(bt_short)
        stats["live_xover_count"] = len(live_xover_idx)
        stats["bt_xover_count"] = len(bt_xover_idx)
        stats["xovers_both"] = len(live_xover_idx & bt_xover_idx)
        stats["xovers_live_only"] = len(live_xover_idx - bt_xover_idx)
        stats["xovers_bt_only"] = len(bt_xover_idx - live_xover_idx)

        # HTF state lookup (if htf params present)
        live_htf_state = pd.Series(dtype=bool)
        bt_htf_state = pd.Series(dtype=bool)
        if p.htf_ema_period and not df_live_htf.empty and not df_bt_htf.empty:
            live_htf_state = htf_state_at(df_live_htf, p.htf_ema_period)
            bt_htf_state = htf_state_at(df_bt_htf, p.htf_ema_period)
            # HTF disagreement on matched HTF bars
            common_htf = live_htf_state.index.intersection(bt_htf_state.index)
            stats["matched_htf_bars"] = int(len(common_htf))
            disagree = (live_htf_state.loc[common_htf] != bt_htf_state.loc[common_htf]).sum()
            stats["htf_state_disagreement_bars"] = int(disagree)

        # Emit LIVE_ONLY / BT_ONLY crossover divergences (cap)
        ts_list = common_1m.tolist()

        def _htf_at(ts: pd.Timestamp, htf_state: pd.Series) -> Optional[bool]:
            if htf_state.empty:
                return None
            # ffill onto 1m: take last htf bar at or before ts
            sub = htf_state.loc[htf_state.index <= ts]
            if sub.empty:
                return None
            return bool(sub.iloc[-1])

        for idx in sorted(live_xover_idx - bt_xover_idx):
            ts = pd.Timestamp(ts_list[idx])
            if len(divs) < 200:
                divs.append(Divergence(
                    timestamp_utc=ts.isoformat(),
                    kind=DIV_LIVE_ONLY_CROSSOVER,
                    detail={
                        "live_htf_bullish": _htf_at(ts, live_htf_state),
                        "bt_htf_bullish": _htf_at(ts, bt_htf_state),
                    },
                ))
        for idx in sorted(bt_xover_idx - live_xover_idx):
            ts = pd.Timestamp(ts_list[idx])
            if len(divs) < 200:
                divs.append(Divergence(
                    timestamp_utc=ts.isoformat(),
                    kind=DIV_BT_ONLY_CROSSOVER,
                    detail={
                        "live_htf_bullish": _htf_at(ts, live_htf_state),
                        "bt_htf_bullish": _htf_at(ts, bt_htf_state),
                    },
                ))

        # HTF_STATE_DIVERGENCE — crossovers that fire on BOTH sides but
        # HTF state disagrees. (This is the case where the same 1m crossover
        # passes the HTF filter on one side and gets filtered on the other.)
        crossover_htf_div = 0
        for idx in sorted(live_xover_idx & bt_xover_idx):
            ts = pd.Timestamp(ts_list[idx])
            live_h = _htf_at(ts, live_htf_state)
            bt_h = _htf_at(ts, bt_htf_state)
            if live_h is not None and bt_h is not None and live_h != bt_h:
                crossover_htf_div += 1
                if len(divs) < 200:
                    divs.append(Divergence(
                        timestamp_utc=ts.isoformat(),
                        kind=DIV_HTF_STATE_DIVERGENCE,
                        detail={
                            "live_htf_bullish": live_h,
                            "bt_htf_bullish": bt_h,
                        },
                    ))
        stats["crossover_htf_state_divergences"] = crossover_htf_div

    return divs, stats


# ----------------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------------

def analyze(
    strategy_id: int,
    session_date_mt: date,
    close_delta_ticks: float = DEFAULT_CLOSE_DELTA_TICKS,
    tick_size: Optional[float] = None,
    tick_size_source_hint: Optional[str] = None,
) -> BarDriftReport:
    """Top-level orchestration. Returns a populated BarDriftReport.

    Exit code policy is set on the report (0 / 1 / 2); caller maps to
    sys.exit().

    Tick-size resolution chain (issue #366):
        1. `tick_size` arg (CLI `--tick-size` override) — wins if not None.
        2. `instruments.tick_size` PG lookup by `winners.instrument_id`.
        3. `DEFAULT_TICK_SIZE` fallback, with a stderr WARNING.
    `tick_size_source_hint` is propagated from the CLI layer when the
    operator explicitly passed `--tick-size` so we report "cli_override"
    instead of "pg".
    """
    notes: list[str] = []

    # 1. Resolve winner + strategy params
    w = fetch_winner_for_strategy(strategy_id)
    p = adapt_params(w["strategy_type"], w["params"])
    if not p.has_ema_logic:
        notes.append(
            f"strategy_type={w['strategy_type']} has no EMA-crossover logic; "
            "only bar-data diff portion of analysis applies"
        )

    # 1b. Resolve tick_size with provenance
    if tick_size is not None:
        resolved_tick = float(tick_size)
        tick_source = tick_size_source_hint or "cli_override"
    else:
        pg_tick = fetch_tick_size_for_instrument(w["instrument_id"])
        if pg_tick is not None and pg_tick > 0:
            resolved_tick = pg_tick
            tick_source = "pg"
        else:
            resolved_tick = DEFAULT_TICK_SIZE
            tick_source = "default_fallback"
            warn_msg = (
                f"[bar_drift_analyzer] WARNING: tick_size not resolved from "
                f"PG for instrument_id={w['instrument_id']} and no "
                f"--tick-size override supplied; falling back to "
                f"DEFAULT_TICK_SIZE={DEFAULT_TICK_SIZE}. Tick-normalized "
                f"columns in this report are NOT comparable to other "
                f"instruments. Re-run with --tick-size <float> or fix the "
                f"instruments table to silence this warning."
            )
            print(warn_msg, file=sys.stderr)
            notes.append(warn_msg)

    # 2. Fetch bars
    df_live = fetch_live_bars(w["instrument_id"], session_date_mt)
    df_bt, bt_src, bt_err = fetch_bt_bars(w["instrument_id"], session_date_mt)

    live_avail = len(df_live) > 0
    bt_avail = len(df_bt) > 0
    if not live_avail:
        notes.append("live_bars empty for this (instrument, MT-date)")
    if not bt_avail:
        notes.append(
            f"BT parquet unavailable: error={bt_err or 'unknown'}"
        )

    # 3. HTF resample (if applicable)
    if p.has_ema_logic and p.htf_timeframe:
        df_live_htf = resample_to_htf(df_live, p.htf_timeframe)
        df_bt_htf = resample_to_htf(df_bt, p.htf_timeframe)
    else:
        df_live_htf = pd.DataFrame()
        df_bt_htf = pd.DataFrame()

    # 4. Classify
    divs: list[Divergence] = []
    stats: dict[str, Any] = {
        "matched_1m_bars": 0,
        "bar_data_deltas": 0,
        "median_abs_close_delta": 0.0,
        "max_abs_close_delta": 0.0,
        "median_abs_close_delta_ticks": 0.0,
        "max_abs_close_delta_ticks": 0.0,
        "pct_bars_exceeding_threshold": 0.0,
        "timestamp_misalignment_count": 0,
        "live_xover_count": 0,
        "bt_xover_count": 0,
        "xovers_live_only": 0,
        "xovers_bt_only": 0,
        "xovers_both": 0,
        "matched_htf_bars": 0,
        "htf_state_disagreement_bars": 0,
        "crossover_htf_state_divergences": 0,
    }
    if live_avail and bt_avail:
        divs, stats = classify_divergences(
            df_live, df_bt, df_live_htf, df_bt_htf, p,
            tick_size=resolved_tick,
            close_delta_ticks=close_delta_ticks,
        )

    # 5. Exit code policy
    if not live_avail and not bt_avail:
        exit_code = 1
        notes.append("both sides empty — no diff possible")
    elif not live_avail or not bt_avail:
        exit_code = 1
        notes.append("one side empty — partial report only")
    else:
        exit_code = 0

    return BarDriftReport(
        strategy_id=strategy_id,
        winner_id=w["winner_id"],
        strategy_type=w["strategy_type"],
        instrument_id=w["instrument_id"],
        session_date_mt=session_date_mt.isoformat(),
        params=w["params"],
        live_bar_count_1m=len(df_live),
        bt_bar_count_1m=len(df_bt),
        bt_parquet_source=bt_src,
        bt_parquet_error=bt_err,
        live_bars_available=live_avail,
        bt_bars_available=bt_avail,
        matched_1m_bars=stats["matched_1m_bars"],
        bar_data_deltas=stats["bar_data_deltas"],
        median_abs_close_delta=stats["median_abs_close_delta"],
        max_abs_close_delta=stats["max_abs_close_delta"],
        timestamp_misalignment_count=stats["timestamp_misalignment_count"],
        tick_size=resolved_tick,
        tick_size_source=tick_source,
        threshold_ticks=close_delta_ticks,
        median_abs_close_delta_ticks=stats["median_abs_close_delta_ticks"],
        max_abs_close_delta_ticks=stats["max_abs_close_delta_ticks"],
        pct_bars_exceeding_threshold=stats["pct_bars_exceeding_threshold"],
        has_ema_logic=p.has_ema_logic,
        live_xover_count=stats["live_xover_count"],
        bt_xover_count=stats["bt_xover_count"],
        xovers_live_only=stats["xovers_live_only"],
        xovers_bt_only=stats["xovers_bt_only"],
        xovers_both=stats["xovers_both"],
        matched_htf_bars=stats["matched_htf_bars"],
        htf_state_disagreement_bars=stats["htf_state_disagreement_bars"],
        crossover_htf_state_divergences=stats["crossover_htf_state_divergences"],
        divergences=divs,
        verified=True,
        exit_code=exit_code,
        notes=notes,
    )


# ----------------------------------------------------------------------------
# Output rendering
# ----------------------------------------------------------------------------

def render_human(report: BarDriftReport) -> str:
    """Plain-text summary for the operator. [FAIL] markers grep-able."""
    lines: list[str] = []
    lines.append("=" * 76)
    lines.append(f"bar_drift_analyzer report  |  strategy_id={report.strategy_id}")
    lines.append("=" * 76)
    lines.append(f"winner_id           : {report.winner_id}")
    lines.append(f"strategy_type       : {report.strategy_type}")
    lines.append(f"instrument_id       : {report.instrument_id}")
    lines.append(f"session_date_mt     : {report.session_date_mt}")
    lines.append(f"params              : {json.dumps(report.params)}")
    lines.append("")
    lines.append("--- Bar fetch ---")
    lines.append(f"  live 1m bars      : {report.live_bar_count_1m}  "
                 f"({'available' if report.live_bars_available else 'EMPTY'})")
    lines.append(f"  BT 1m bars        : {report.bt_bar_count_1m}  "
                 f"({'available' if report.bt_bars_available else 'EMPTY'})")
    lines.append(f"  BT parquet source : {report.bt_parquet_source or 'N/A'}")
    if report.bt_parquet_error:
        lines.append(f"  BT parquet error  : {report.bt_parquet_error}")
    lines.append("")

    lines.append("--- Bar-level diff ---")
    lines.append(f"  matched 1m bars       : {report.matched_1m_bars}")
    lines.append(f"  timestamp misalign    : {report.timestamp_misalignment_count}")
    lines.append(
        f"  tick_size             : {report.tick_size}  "
        f"(source={report.tick_size_source})"
    )
    lines.append(
        f"  bar_data_deltas       : {report.bar_data_deltas}  "
        f"(threshold {report.threshold_ticks} ticks = "
        f"{report.tick_size * report.threshold_ticks:.4f} price)"
    )
    lines.append(
        f"  pct bars > threshold  : {report.pct_bars_exceeding_threshold:.2f}%"
    )
    lines.append("  --- raw price ---")
    lines.append(f"  median |close delta|  : {report.median_abs_close_delta:.4f}")
    lines.append(f"  max |close delta|     : {report.max_abs_close_delta:.4f}")
    lines.append("  --- ticks (cross-instrument-comparable; issue #366) ---")
    lines.append(
        f"  median |delta ticks|  : {report.median_abs_close_delta_ticks:.2f}"
    )
    lines.append(
        f"  max |delta ticks|     : {report.max_abs_close_delta_ticks:.2f}"
    )
    lines.append("")

    if report.has_ema_logic:
        lines.append("--- EMA crossover diff ---")
        lines.append(f"  live xovers           : {report.live_xover_count}")
        lines.append(f"  BT xovers             : {report.bt_xover_count}")
        lines.append(f"  xovers both           : {report.xovers_both}")
        lines.append(f"  xovers LIVE_ONLY      : {report.xovers_live_only}")
        lines.append(f"  xovers BT_ONLY        : {report.xovers_bt_only}")
        lines.append("")
        lines.append("--- HTF state diff ---")
        lines.append(f"  matched HTF bars      : {report.matched_htf_bars}")
        lines.append(f"  HTF state disagree    : {report.htf_state_disagreement_bars}")
        lines.append(f"  xover HTF divergence  : {report.crossover_htf_state_divergences}")
        lines.append("")
    else:
        lines.append("--- EMA / HTF diff: SKIPPED (strategy has no EMA logic) ---")
        lines.append("")

    if report.divergences:
        lines.append(f"--- First {min(20, len(report.divergences))} of "
                     f"{len(report.divergences)} classified divergences ---")
        for div in report.divergences[:20]:
            lines.append(f"  [FAIL] {div.timestamp_utc}  {div.kind:25s}  "
                         f"{json.dumps(div.detail)}")
        lines.append("")
    else:
        lines.append("--- No classified divergences ---")
        lines.append("")

    if report.notes:
        lines.append("--- Notes ---")
        for n in report.notes:
            lines.append(f"  - {n}")
        lines.append("")

    lines.append(f"exit_code: {report.exit_code}")
    return "\n".join(lines)


def write_json_report(report: BarDriftReport, out_path: Optional[str]) -> Path:
    """Persist JSON report. Default location follows ISC #7."""
    if out_path:
        p = Path(out_path).expanduser()
    else:
        repo_root = Path(__file__).resolve().parent.parent.parent
        p = (
            repo_root / DEFAULT_REPORT_DIR
            / f"bar_drift_{report.strategy_id}_{report.session_date_mt}.json"
        )
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report.to_dict(), indent=2, default=str))
    return p


# ----------------------------------------------------------------------------
# Self-test (gotcha #4 — synthetic fixture)
# ----------------------------------------------------------------------------

def _self_test() -> int:
    """Synthesize divergent live vs BT bars and assert the analyzer reports them.

    Without this, the tool is verified-by-coincidence — a refactor could
    silently turn the diff into a no-op and we'd never notice.
    """
    print("[self-test] building synthetic fixture …")
    # 1m bars over 120 minutes — long enough for EMA seeds to settle so
    # the initial alignment-driven crossover does not pollute the diff.
    idx = pd.date_range("2026-05-20 13:00:00", periods=120, freq="1min")
    # BT path: monotonic uptrend (no crossovers after seed)
    bt_close = np.linspace(100.0, 160.0, 120)
    df_bt = pd.DataFrame({
        "Open": bt_close,
        "High": bt_close + 0.1,
        "Low": bt_close - 0.1,
        "Close": bt_close,
        "Volume": 100,
    }, index=idx)
    # Live path: same trend but with a deep dip mid-way that flips the
    # fast EMA below the slow EMA, then recovers — creating crossovers
    # that BT does NOT have.
    live_close = bt_close.copy()
    live_close[40:80] = live_close[40:80] - 25.0  # 40-bar 25-pt dip
    df_live = pd.DataFrame({
        "Open": live_close,
        "High": live_close + 0.1,
        "Low": live_close - 0.1,
        "Close": live_close,
        "Volume": 100,
    }, index=idx)

    p = EMAParams(
        fast_period=5,
        slow_period=15,
        htf_ema_period=10,
        htf_timeframe="15m",
        has_ema_logic=True,
    )

    df_live_htf = resample_to_htf(df_live, "15m")
    df_bt_htf = resample_to_htf(df_bt, "15m")

    divs, stats = classify_divergences(
        df_live, df_bt, df_live_htf, df_bt_htf, p,
        tick_size=0.25,
        close_delta_ticks=2.0,
    )

    bar_deltas = sum(1 for d in divs if d.kind == DIV_BAR_DATA_DELTA)
    live_only = sum(1 for d in divs if d.kind == DIV_LIVE_ONLY_CROSSOVER)
    bt_only = sum(1 for d in divs if d.kind == DIV_BT_ONLY_CROSSOVER)

    print(f"[self-test] matched_1m_bars       = {stats['matched_1m_bars']}")
    print(f"[self-test] bar_data_deltas       = {bar_deltas}")
    print(f"[self-test] xovers_live_only      = {live_only}")
    print(f"[self-test] xovers_bt_only        = {bt_only}")
    print(f"[self-test] live xover count      = {stats['live_xover_count']}")
    print(f"[self-test] bt xover count        = {stats['bt_xover_count']}")

    failed: list[str] = []
    if stats["matched_1m_bars"] != 120:
        failed.append(f"matched_1m_bars: want 120, got {stats['matched_1m_bars']}")
    if bar_deltas == 0:
        failed.append("expected BAR_DATA_DELTA divergences from 5pt dip, got 0")
    if stats["live_xover_count"] == 0:
        failed.append("live should have produced at least one crossover from the dip")
    # The dip creates xovers in live that BT does not have
    if live_only == 0 and bt_only == 0:
        failed.append(
            "expected ≥1 LIVE_ONLY or BT_ONLY crossover divergence from "
            "the synthetic dip — got 0"
        )

    if failed:
        print("[self-test] FAIL:")
        for f in failed:
            print(f"  - {f}")
        return 1
    print("[self-test] PASS — divergence reported correctly on synthetic fixture")
    return 0


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bar_drift_analyzer",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--strategy-id",
        type=int,
        help="live_strategies.id to analyze (required unless --self-test)",
    )
    parser.add_argument(
        "--date",
        type=lambda s: date.fromisoformat(s),
        default=None,
        help="Session date YYYY-MM-DD (MT business day). Default: today (MT).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout in addition to writing the persisted report.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help=(
            "Override persisted-report path. Default: "
            f"{DEFAULT_REPORT_DIR}/bar_drift_<sid>_<date>.json"
        ),
    )
    parser.add_argument(
        "--threshold-ticks",
        "--close-delta-ticks",  # backward-compat alias
        type=float,
        default=DEFAULT_CLOSE_DELTA_TICKS,
        dest="threshold_ticks",
        help=(
            f"BAR_DATA_DELTA threshold in ticks (issue #366). "
            f"Default {DEFAULT_CLOSE_DELTA_TICKS}. The runtime price "
            f"threshold is `tick_size * threshold_ticks` per instrument."
        ),
    )
    parser.add_argument(
        "--tick-size",
        type=float,
        default=None,
        help=(
            "Instrument tick size override. Default: auto-resolve from "
            "`instruments.tick_size` PG column (joined via "
            "winners.instrument_id). Falls back to "
            f"{DEFAULT_TICK_SIZE} (ES.v.0) with a stderr WARNING if PG "
            "lookup fails. Explicit override wins."
        ),
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run synthetic-fixture self-test (gotcha #4) and exit.",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if args.strategy_id is None:
        parser.error("--strategy-id is required unless --self-test")

    if args.date is None:
        # Default to today in MT
        now_mt = datetime.now(timezone.utc).astimezone()
        args.date = now_mt.date()

    try:
        report = analyze(
            strategy_id=args.strategy_id,
            session_date_mt=args.date,
            close_delta_ticks=args.threshold_ticks,
            tick_size=args.tick_size,
            tick_size_source_hint="cli_override" if args.tick_size is not None else None,
        )
    except SystemExit:
        raise
    except Exception as e:
        print(f"[internal-error] {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2

    # Persist
    path = write_json_report(report, args.out)

    # Render
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        print(render_human(report))
        print(f"\nreport written: {path}")

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
