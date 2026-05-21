#!/usr/bin/env python3
"""diff_live_vs_bt_bars.py — Live IBKR feed vs backtest parquet cache diff.

Issue #309 follow-up. The `live_bars` table is populated in real time by
`engine/src/tradovate/ibkr_feed.py::IBKRFeed._record_live_bars`; the
backtest cache is populated offline by NT exports + the parquet
stitcher. This script compares the two for any (instrument, day) where
live and BT both have coverage, and reports:

  - Bar count delta (live ∩ BT, live \\ BT, BT \\ live)
  - Per-bar Close delta (mean abs, max abs, p95 abs)
  - Per-bar Volume delta
  - Timestamp alignment (offset bars, off-grid bars)
  - Overall PASS / DRIFT verdict per instrument per day

By default it scans all instruments that have rows in `live_bars` for
today (MT) and writes a Markdown report to
`~/.pai/MEMORY/REPORTS/bar-drift/YYYY-MM-DD.md`. With `--telegram`, it
also posts a short summary to Telegram when drift exceeds the threshold.

Read-only: zero writes to PG, zero writes to parquet, zero NT pokes.

Usage
-----
    python3 scripts/diff_live_vs_bt_bars.py
    python3 scripts/diff_live_vs_bt_bars.py --date 2026-05-19
    python3 scripts/diff_live_vs_bt_bars.py --date 2026-05-19 --instrument NQ.v.0
    python3 scripts/diff_live_vs_bt_bars.py --threshold-ticks 1.0 --telegram

Exit codes
----------
    0   ran successfully (report written); drift may or may not be present
    2   missing parquet cache, missing live_bars table, or PG connection failure
    3   nothing-to-diff: live_bars has no rows for the requested date, OR the
        parquet cache is stale (newest parquet mtime < MT session date) — both
        are benign skips. The wrapper treats exit 3 as success-with-no-alert.

Per gotchas:
  - feedback_postgres_tz_cast_date_trap: every date filter uses
    `AT TIME ZONE 'America/Denver'` so we compare on MT business days.
  - feedback_curl_silent_telegram_failure: Telegram POST captures
    %{http_code} and branches on it.

Issue #334:
  Parquet-freshness preflight prevents false-positive drift alerts on every
  weekday between Saturday-night IBKR backfills. If the newest parquet mtime
  is older than the MT session date, the script writes a stub report and
  exits 3 — same benign path as empty live_bars.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd


# ----------------------------------------------------------------------------
# Defaults
# ----------------------------------------------------------------------------

DEFAULT_REPORT_DIR = os.path.expanduser("~/.pai/MEMORY/REPORTS/bar-drift")

# OHLC drift thresholds.
#
# Close delta is reported in absolute price units. We don't have a
# per-instrument tick-size in the DB at script scope (would need a JOIN to
# `instruments` for `tick_size`); the default 0.10 catches macro drift
# while leaving micro-noise tolerable across the major futures contracts
# (ES = 0.25/tick, NQ = 0.25/tick, CL = 0.01/tick, etc).
#
# This threshold is intentionally LOOSE for v1. The diff REPORTS exact
# numbers in the Markdown; the PASS/DRIFT verdict is a coarse triage flag.
DEFAULT_MAX_CLOSE_DELTA = 0.10

# Bar-count drift: if more than N completed bars in BT have no live
# counterpart (or vice versa), flag the day as drifting.
DEFAULT_MAX_COUNT_DELTA = 5

# Instrument → backtest symbol mapping. Parquet files are named
# `{symbol}_stitched.parquet` per loader._load_from_nt_exports. The
# stripped base symbol (no `.v.0`) is the parquet key.
def _bt_symbol(instrument_id: str) -> str:
    """Strip the Ralph instrument-id suffix to the parquet base symbol."""
    return instrument_id.split(".")[0]


# Parquet-cache lookup paths (highest priority first). Matches loader.py
# resolution order: vault → NT exports cache.
def _candidate_parquet_paths(symbol: str, custom_dir: Optional[str]) -> list[Path]:
    paths: list[Path] = []
    if custom_dir:
        paths.append(Path(custom_dir).expanduser() / f"{symbol}_stitched.parquet")
    paths.append(
        Path.home() / "vault" / "Trading" / "data" / "cache" / f"{symbol}_stitched.parquet"
    )
    # NT exports cache (dora-side primary)
    repo_root = Path(__file__).resolve().parent.parent
    paths.append(
        repo_root / "engine" / "data" / "nt_exports" / "cache" / f"{symbol}_stitched.parquet"
    )
    return paths


# Cache-dir resolution order for the preflight: same as the per-symbol
# resolver, but at the DIRECTORY level so we can glob `*_stitched.parquet`
# and probe newest mtime without knowing which instruments will be queried.
def _candidate_cache_dirs(custom_dir: Optional[str]) -> list[Path]:
    dirs: list[Path] = []
    if custom_dir:
        dirs.append(Path(custom_dir).expanduser())
    dirs.append(Path.home() / "vault" / "Trading" / "data" / "cache")
    repo_root = Path(__file__).resolve().parent.parent
    dirs.append(repo_root / "engine" / "data" / "nt_exports" / "cache")
    return dirs


def _newest_parquet_date(custom_dir: Optional[str]) -> tuple[Optional[date], Optional[Path]]:
    """Probe newest *_stitched.parquet mtime across candidate cache dirs.

    Returns (date_of_newest_mtime_utc, cache_dir_used) or (None, None) if no
    cache dir has any *_stitched.parquet files. Sync-conflict files (the
    `* sync-conflict-*` suffix Syncthing creates) are excluded — they
    represent stale duplicates, not the canonical cache state.

    Issue #334: this is the gate for the parquet-freshness preflight. If
    the returned date is < session_date_mt, we exit 3 instead of running
    the diff loop (which would emit false-positive DRIFT alerts because
    BT=0 for every instrument).
    """
    for cache_dir in _candidate_cache_dirs(custom_dir):
        if not cache_dir.is_dir():
            continue
        parquets = [
            p for p in cache_dir.glob("*_stitched.parquet")
            if "sync-conflict" not in p.name
        ]
        if not parquets:
            continue
        newest_mtime = max(p.stat().st_mtime for p in parquets)
        newest_date = datetime.utcfromtimestamp(newest_mtime).date()
        return newest_date, cache_dir
    return None, None


def write_stub_report(
    report_dir: str,
    session_date_mt: date,
    reason: str,
    max_close_delta: float,
    max_count_delta: int,
) -> Path:
    """Write a stub Markdown report for a benign skip (issue #334).

    Used for both empty live_bars and stale-parquet cache paths so the
    operator gets a daily breadcrumb even when the diff is short-circuited.
    Returns the report path.
    """
    lines: list[str] = []
    lines.append(f"# Bar-Drift Diff — {session_date_mt.isoformat()} (MT)")
    lines.append("")
    lines.append(
        f"Generated: {datetime.now(timezone.utc).isoformat()} UTC  •  "
        f"Source: `live_bars` table vs `*_stitched.parquet`"
    )
    lines.append("")
    lines.append(
        f"Drift thresholds: max_abs_close_delta ≥ {max_close_delta}  "
        f"OR  (live_only + bt_only bars) > {max_count_delta}"
    )
    lines.append("")
    lines.append(f"**Skipped — {reason}**")
    lines.append("")
    lines.append(
        "This is a benign skip (exit 3). No Telegram alert is fired. "
        "The diff will resume normal operation when the precondition is satisfied "
        "(live_bars populated for the MT session date AND parquet cache mtime ≥ that date)."
    )
    lines.append("")

    report = "\n".join(lines) + "\n"
    report_path = Path(os.path.expanduser(report_dir)) / f"{session_date_mt.isoformat()}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    return report_path


# ----------------------------------------------------------------------------
# Data structures
# ----------------------------------------------------------------------------

@dataclass
class InstrumentDiff:
    instrument_id: str
    bt_path: Optional[Path]
    session_date_mt: date

    live_bar_count: int = 0
    bt_bar_count: int = 0
    matched_bars: int = 0
    live_only_bars: int = 0
    bt_only_bars: int = 0

    close_deltas_abs: list[float] = field(default_factory=list)
    volume_deltas_abs: list[int] = field(default_factory=list)

    error: Optional[str] = None

    @property
    def mean_abs_close_delta(self) -> float:
        return statistics.fmean(self.close_deltas_abs) if self.close_deltas_abs else 0.0

    @property
    def max_abs_close_delta(self) -> float:
        return max(self.close_deltas_abs) if self.close_deltas_abs else 0.0

    @property
    def p95_abs_close_delta(self) -> float:
        if not self.close_deltas_abs:
            return 0.0
        s = sorted(self.close_deltas_abs)
        idx = max(0, int(len(s) * 0.95) - 1)
        return s[idx]

    @property
    def mean_abs_volume_delta(self) -> float:
        return statistics.fmean(self.volume_deltas_abs) if self.volume_deltas_abs else 0.0

    def is_drifting(self, max_close_delta: float, max_count_delta: int) -> bool:
        if self.error:
            return True
        count_delta = abs(self.live_only_bars - self.bt_only_bars)
        if (self.live_only_bars + self.bt_only_bars) > max_count_delta:
            return True
        if self.max_abs_close_delta > max_close_delta:
            return True
        return False


# ----------------------------------------------------------------------------
# PG access
# ----------------------------------------------------------------------------

def _get_db_url() -> str:
    """Resolve DATABASE_URL from env, with the same fallback the engine uses.

    Heroku-style ``postgres://`` is normalized to ``postgresql://`` because
    SQLAlchemy 1.4+ removed the bare ``postgres`` dialect alias.
    """
    url = os.environ.get("DATABASE_URL")
    if url:
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        return url
    # Fallback to discrete POSTGRES_* (mirrors makeClient() in scripts/refresh_bench.ts)
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "ralph")
    pw = os.environ.get("POSTGRES_PASSWORD", "ralph")
    db = os.environ.get("POSTGRES_DB", "ralph")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _fetch_live_bars(
    session_date_mt: date,
    instrument_filter: Optional[str] = None,
) -> dict[str, pd.DataFrame]:
    """Pull all 1m live_bars for the given MT session date.

    Returns {instrument_id: DataFrame indexed by bar_start_utc with
    columns Open/High/Low/Close/Volume}.

    Per feedback_postgres_tz_cast_date_trap, we filter
    bar_start_utc::date AT TIME ZONE 'America/Denver' — never
    ::date directly.
    """
    try:
        from sqlalchemy import create_engine, text
    except ImportError as e:
        print(f"sqlalchemy required: {e}", file=sys.stderr)
        sys.exit(2)

    url = _get_db_url()
    engine = create_engine(url, pool_pre_ping=True)

    sql = """
        SELECT
            instrument_id,
            bar_start_utc,
            open, high, low, close, volume
        FROM live_bars
        WHERE timeframe = '1m'
          AND (bar_start_utc AT TIME ZONE 'America/Denver')::date = :session_date_mt
    """
    params: dict[str, Any] = {"session_date_mt": session_date_mt}
    if instrument_filter:
        sql += " AND instrument_id = :instrument_id"
        params["instrument_id"] = instrument_filter
    sql += " ORDER BY instrument_id, bar_start_utc"

    out: dict[str, pd.DataFrame] = {}
    try:
        with engine.connect() as conn:
            rs = conn.execute(text(sql), params)
            rows = rs.fetchall()
    except Exception as e:
        print(f"live_bars query failed: {e}", file=sys.stderr)
        sys.exit(2)
    finally:
        engine.dispose()

    if not rows:
        return {}

    df = pd.DataFrame(rows, columns=["instrument_id", "bar_start_utc", "open", "high", "low", "close", "volume"])
    for instrument_id, sub in df.groupby("instrument_id"):
        sub = sub.copy()
        # bar_start_utc comes back tz-aware (TIMESTAMPTZ); normalize to UTC-naive
        # to align with the parquet cache (which stores UTC-naive datetimes).
        sub["bar_start_utc"] = pd.to_datetime(sub["bar_start_utc"], utc=True).dt.tz_convert("UTC").dt.tz_localize(None)
        sub = sub.set_index("bar_start_utc").sort_index()
        sub = sub.rename(columns={
            "open": "Open", "high": "High", "low": "Low",
            "close": "Close", "volume": "Volume",
        })
        out[str(instrument_id)] = sub[["Open", "High", "Low", "Close", "Volume"]]
    return out


# ----------------------------------------------------------------------------
# Parquet access
# ----------------------------------------------------------------------------

def _load_bt_bars(
    instrument_id: str,
    session_date_mt: date,
    custom_cache_dir: Optional[str],
) -> tuple[Optional[pd.DataFrame], Optional[Path], Optional[str]]:
    """Load the day's bars from the backtest parquet cache.

    Returns (df, path, error_message). df is indexed by UTC-naive datetime
    with columns Open/High/Low/Close/Volume — same shape as live.

    Filters to the same MT business day as `session_date_mt`.
    """
    symbol = _bt_symbol(instrument_id)
    for candidate in _candidate_parquet_paths(symbol, custom_cache_dir):
        if candidate.exists():
            try:
                df = pd.read_parquet(candidate)
            except Exception as e:
                return None, candidate, f"parquet_read_failed: {e}"

            # The loader normalizes index to UTC-naive datetime, but be
            # defensive — historical parquet might be tz-aware.
            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)

            # Normalize column case (parquet may use lowercase)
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

            # Filter to MT business day. We convert the UTC-naive index to
            # MT via tz_localize('UTC').tz_convert('America/Denver') and
            # filter on .date == session_date_mt — same arithmetic as the
            # PG-side AT TIME ZONE clause.
            mt_idx = df.index.tz_localize("UTC").tz_convert("America/Denver")
            mask = mt_idx.date == session_date_mt
            sub = df.loc[mask, ["Open", "High", "Low", "Close", "Volume"]].copy()
            return sub, candidate, None

    return None, None, "parquet_not_found"


# ----------------------------------------------------------------------------
# Diff engine
# ----------------------------------------------------------------------------

def diff_instrument(
    instrument_id: str,
    live: pd.DataFrame,
    bt: Optional[pd.DataFrame],
    bt_path: Optional[Path],
    bt_err: Optional[str],
    session_date_mt: date,
) -> InstrumentDiff:
    """Compare live vs BT for one instrument-day."""
    d = InstrumentDiff(
        instrument_id=instrument_id,
        bt_path=bt_path,
        session_date_mt=session_date_mt,
    )

    d.live_bar_count = len(live)

    if bt is None:
        d.error = bt_err or "bt_unavailable"
        return d

    d.bt_bar_count = len(bt)

    # Bars present in both (joined on timestamp).
    joined = live.join(bt, how="inner", lsuffix="_live", rsuffix="_bt")
    d.matched_bars = len(joined)
    d.live_only_bars = d.live_bar_count - d.matched_bars
    d.bt_only_bars = d.bt_bar_count - d.matched_bars

    if not joined.empty:
        d.close_deltas_abs = (joined["Close_live"] - joined["Close_bt"]).abs().tolist()
        d.volume_deltas_abs = (
            (joined["Volume_live"] - joined["Volume_bt"]).abs().astype(int).tolist()
        )

    return d


# ----------------------------------------------------------------------------
# Report rendering
# ----------------------------------------------------------------------------

def render_report(
    diffs: list[InstrumentDiff],
    session_date_mt: date,
    max_close_delta: float,
    max_count_delta: int,
) -> str:
    lines: list[str] = []
    lines.append(f"# Bar-Drift Diff — {session_date_mt.isoformat()} (MT)")
    lines.append("")
    lines.append(
        f"Generated: {datetime.now(timezone.utc).isoformat()} UTC  •  "
        f"Source: `live_bars` table vs `*_stitched.parquet`"
    )
    lines.append("")
    lines.append(
        f"Drift thresholds: max_abs_close_delta ≥ {max_close_delta}  "
        f"OR  (live_only + bt_only bars) > {max_count_delta}"
    )
    lines.append("")

    if not diffs:
        lines.append("**No instruments to diff** — `live_bars` empty for this MT date.")
        lines.append("")
        return "\n".join(lines) + "\n"

    drifting = [d for d in diffs if d.is_drifting(max_close_delta, max_count_delta)]
    lines.append(f"**{len(drifting)} / {len(diffs)} instruments flagged as drifting.**")
    lines.append("")

    # Summary table
    lines.append("| Instrument | live | BT | matched | live-only | BT-only | mean |Δclose| | max |Δclose| | p95 |Δclose| | verdict |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|")
    for d in diffs:
        verdict = "DRIFT" if d.is_drifting(max_close_delta, max_count_delta) else "PASS"
        if d.error:
            lines.append(
                f"| {d.instrument_id} | {d.live_bar_count} | — | — | — | — | — | — | — | "
                f"ERROR ({d.error}) |"
            )
        else:
            lines.append(
                f"| {d.instrument_id} | {d.live_bar_count} | {d.bt_bar_count} | "
                f"{d.matched_bars} | {d.live_only_bars} | {d.bt_only_bars} | "
                f"{d.mean_abs_close_delta:.4f} | {d.max_abs_close_delta:.4f} | "
                f"{d.p95_abs_close_delta:.4f} | {verdict} |"
            )
    lines.append("")

    # Per-instrument detail for any drifting rows
    if drifting:
        lines.append("## Drifting instruments")
        lines.append("")
        for d in drifting:
            lines.append(f"### {d.instrument_id}")
            if d.error:
                lines.append(f"- ERROR: `{d.error}`")
                if d.bt_path:
                    lines.append(f"- bt_path: `{d.bt_path}`")
            else:
                lines.append(f"- bt_path: `{d.bt_path}`")
                lines.append(f"- live bars: {d.live_bar_count}")
                lines.append(f"- BT bars:   {d.bt_bar_count}")
                lines.append(f"- matched:   {d.matched_bars}")
                lines.append(f"- live-only: {d.live_only_bars}")
                lines.append(f"- BT-only:   {d.bt_only_bars}")
                lines.append(
                    f"- |Δclose|: mean={d.mean_abs_close_delta:.4f}  "
                    f"max={d.max_abs_close_delta:.4f}  "
                    f"p95={d.p95_abs_close_delta:.4f}"
                )
                lines.append(f"- mean |Δvolume|: {d.mean_abs_volume_delta:.2f}")
            lines.append("")

    lines.append("")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------

def post_telegram(message: str) -> bool:
    """POST a short summary to Telegram. Returns True on HTTP 200, False
    otherwise (placeholder creds, network error, 4xx/5xx). Per
    feedback_curl_silent_telegram_failure, we capture and branch on the
    HTTP status — no silent `&& echo OK` chains.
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
        description="Diff live_bars vs backtest parquet cache (issue #309)."
    )
    parser.add_argument(
        "--date",
        default=None,
        help="MT session date (YYYY-MM-DD). Defaults to today in America/Denver.",
    )
    parser.add_argument(
        "--instrument",
        default=None,
        help="Single instrument id to diff (e.g. NQ.v.0). Defaults to all "
             "instruments present in live_bars for the date.",
    )
    parser.add_argument(
        "--threshold-close",
        type=float,
        default=DEFAULT_MAX_CLOSE_DELTA,
        help=f"Max abs Close delta before flagging DRIFT (default {DEFAULT_MAX_CLOSE_DELTA}).",
    )
    parser.add_argument(
        "--threshold-count",
        type=int,
        default=DEFAULT_MAX_COUNT_DELTA,
        help=f"Max bar-count delta before flagging DRIFT (default {DEFAULT_MAX_COUNT_DELTA}).",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Override parquet cache dir (default: vault then engine/data/nt_exports/cache).",
    )
    parser.add_argument(
        "--report-dir",
        default=DEFAULT_REPORT_DIR,
        help=f"Report output dir (default {DEFAULT_REPORT_DIR}).",
    )
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="POST summary to Telegram when DRIFT is detected.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON line on stdout in addition to writing the Markdown report.",
    )
    args = parser.parse_args()

    # Resolve session date in MT (matches PG-side AT TIME ZONE filter).
    if args.date:
        session_date_mt = date.fromisoformat(args.date)
    else:
        try:
            from zoneinfo import ZoneInfo
            session_date_mt = datetime.now(ZoneInfo("America/Denver")).date()
        except Exception:
            # zoneinfo missing — last-ditch fallback. Should never hit on dora.
            session_date_mt = date.today()

    # Issue #334: parquet-freshness preflight.
    #
    # The diff verdict `(live_only + bt_only) > 5 → DRIFT` fires when BT=0,
    # but BT=0 is not actual drift — it's just stale parquet cache. IBKR
    # backfill runs weekly (Sat 23:00 UTC), so the parquet cache will
    # always lag live by 1-6 days. Without this preflight, the cron emits
    # 12/12 DRIFTING every weekday between backfills.
    #
    # Fix: if newest parquet mtime is older than the MT session date, write
    # a stub report and exit 3 (wrapper treats 3 as benign, suppresses
    # Telegram). Real drift signal is restored — only fires when parquet
    # AND live both cover the same day.
    newest_parquet_date, cache_dir_used = _newest_parquet_date(args.cache_dir)
    if newest_parquet_date is None:
        # No cache dir had any *_stitched.parquet at all — treat as a hard
        # missing-cache failure (distinct from "cache exists but stale").
        # Exit 2 mirrors the other "missing parquet cache" path documented
        # in the module docstring.
        msg = (
            f"diff_live_vs_bt_bars: no parquet cache found under any of "
            f"{[str(p) for p in _candidate_cache_dirs(args.cache_dir)]}"
        )
        print(msg, file=sys.stderr)
        return 2
    if newest_parquet_date < session_date_mt:
        reason = (
            f"cache_stale: newest_parquet_date={newest_parquet_date.isoformat()}, "
            f"session_date_mt={session_date_mt.isoformat()}, "
            f"cache_dir={cache_dir_used}"
        )
        msg = f"diff_live_vs_bt_bars: {reason} — emitting stub report and exiting 3"
        print(msg, file=sys.stderr)
        report_path = write_stub_report(
            args.report_dir,
            session_date_mt,
            reason,
            args.threshold_close,
            args.threshold_count,
        )
        print(f"report_written: {report_path}", file=sys.stderr)
        return 3

    live_by_inst = _fetch_live_bars(session_date_mt, args.instrument)
    if not live_by_inst:
        reason = (
            f"live_bars_empty: instrument={args.instrument or 'ALL'}"
        )
        msg = (
            f"diff_live_vs_bt_bars: live_bars empty for session_date_mt="
            f"{session_date_mt.isoformat()}  (instrument="
            f"{args.instrument or 'ALL'})"
        )
        print(msg, file=sys.stderr)
        # Still write a stub report so the cron leaves a daily breadcrumb.
        report_path = write_stub_report(
            args.report_dir,
            session_date_mt,
            reason,
            args.threshold_close,
            args.threshold_count,
        )
        print(f"report_written: {report_path}", file=sys.stderr)
        return 3

    diffs: list[InstrumentDiff] = []
    for instrument_id, live_df in sorted(live_by_inst.items()):
        bt_df, bt_path, bt_err = _load_bt_bars(instrument_id, session_date_mt, args.cache_dir)
        d = diff_instrument(
            instrument_id, live_df, bt_df, bt_path, bt_err, session_date_mt,
        )
        diffs.append(d)

    report = render_report(
        diffs, session_date_mt, args.threshold_close, args.threshold_count,
    )
    report_path = Path(os.path.expanduser(args.report_dir)) / f"{session_date_mt.isoformat()}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    print(f"report_written: {report_path}")

    drifting = [d for d in diffs if d.is_drifting(args.threshold_close, args.threshold_count)]
    summary = {
        "session_date_mt": session_date_mt.isoformat(),
        "instruments_total": len(diffs),
        "instruments_drifting": len(drifting),
        "drifting_ids": [d.instrument_id for d in drifting],
        "report_path": str(report_path),
    }
    if args.json:
        print(json.dumps(summary, sort_keys=True))

    if args.telegram and drifting:
        msg = (
            f"🚨 *bar-drift detected* — {session_date_mt.isoformat()}\n"
            f"{len(drifting)} / {len(diffs)} instruments drifting:\n"
            + "\n".join(f"• `{d.instrument_id}` "
                        f"(max |Δclose|={d.max_abs_close_delta:.4f}, "
                        f"live_only={d.live_only_bars}, bt_only={d.bt_only_bars})"
                        for d in drifting[:10])
            + f"\n\nReport: `{report_path}`"
        )
        ok = post_telegram(msg)
        if not ok:
            print("telegram_summary_failed", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
