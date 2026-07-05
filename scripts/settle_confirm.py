#!/usr/bin/env python3
"""
Settle-confirm — nightly-batch bar-finality guard (issue #535, Phase 5).

WHY THIS EXISTS
---------------
The nightly-batch orchestrator (``scripts/nightly-batch.sh``) runs the heavy FT
jobs (winner-refresh, edge-validate/P1, execution-verify/P2, post-market audit)
against the ``*_stitched.parquet`` 1-minute bar cache. If those bars are NOT
final/complete when a job reads them, every downstream verdict is silently
wrong. PRD ``docs/prd/nightly-batch-orchestration.md`` §2.6 flagged this as an
UNCONFIRMED assumption ("bars final at RTH close 14:00 MST") and made
confirming it Phase 5.

THE CORRECTED FINDING (diagnosed against the live system, not the PRD prose)
---------------------------------------------------------------------------
The backfill fetches ``useRTH=False`` **full electronic-session** bars in UTC
(``scripts/ibkr_backfill.py``: ``reqHistoricalData(useRTH=False, formatDate=2,
whatToShow="TRADES", barSizeSetting="1 min")``). The engine's canonical
"session close" is **16:59 ET** (``engine/src/data/loader.py``
``SESSION_CLOSE_HOUR/MINUTE`` — the Apex flatten rule), with per-date
``HOLIDAY_EARLY_CLOSES`` (13:00 ET).

Decisively, the batch **never reads same-day bars**: the batch timer fires at
``14:05 America/Denver`` (20:05 UTC in MDT, 21:05 UTC in MST) while the daily
IBKR backfill timer fires at ``22:30 UTC`` — so in BOTH DST regimes the batch
runs *before* the day's backfill and consumes a cache last written at the
**prior** trading day's 22:30-UTC refresh. Same-day settlement timing is
therefore moot for batch correctness; the real finality guarantee reduces to
two checkable properties of a **completed** trading date:

  1. STABILITY   — IBKR historical 1-min bars for a completed date do not
                   revise (two fetches seconds apart are bit-identical).
  2. COMPLETENESS — the backfill captured bars through the session close
                   (16:59 ET, or that date's early-close), i.e. the session
                   was not truncated.

Optionally (``--cache-check``) it also compares a fresh fetch against the
on-disk ``*_stitched.parquet`` for the date, catching a stale/truncated cache.

This tool is strictly READ-ONLY: it NEVER writes the parquet cache. It fails
loud (non-zero exit) on any FAIL so a cron/operator can trust its verdict.

USAGE
-----
    # Most-recent completed trading day, core instruments:
    python scripts/settle_confirm.py

    # Specific date + instruments, also cross-check the on-disk cache:
    python scripts/settle_confirm.py --date 2026-07-02 \
        --instruments ES.v.0,GC.v.0,CL.v.0 --cache-check

    # Larger gap between the two stability fetches (default 20s):
    python scripts/settle_confirm.py --gap-seconds 60

The pure decision core (``expected_session_close_et`` / ``evaluate_settlement``)
has NO IBKR dependency and is unit-tested in ``scripts/test_settle_confirm.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

# Add engine to path so we reuse the engine's canonical session-close constants
# (Verifier Fidelity: this tool must judge "session close" exactly as the
# consumer pipeline does, not with an independent guess).
_ENGINE = Path(__file__).resolve().parent.parent / "engine"
sys.path.insert(0, str(_ENGINE))

from src.data.loader import (  # noqa: E402
    SESSION_CLOSE_HOUR,
    SESSION_CLOSE_MINUTE,
    HOLIDAY_EARLY_CLOSES,
)

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

# The CME day session for the default (equity index / metals / energy / bonds /
# FX) products ends ~17:00 ET (16:00 CT Globex halt) and the next session
# reopens ~18:00 ET. This cutoff isolates the DAY session (which must reach the
# engine's 16:59-ET close) from the evening-reopen bars that share the same ET
# calendar date under useRTH=False fetches. (Grains reopen 20:00 ET — also
# excluded — but their day session ends earlier and they are not in the default
# instrument set; see docs/prd/nightly-batch-settle-confirm.md.)
DAY_SESSION_CUTOFF = dtime(17, 30)   # ET; after 16:59 close, before ~18:00 reopen
EVENING_REOPEN_HOUR = 18             # ET hour at/after which an evening reopen bar sits

# Core CME/CBOT/NYMEX product set the nightly batch scores. Kept in sync with
# scripts/ibkr_backfill.py INSTRUMENT_MAP (the tool re-imports the real map at
# fetch time; this is only the default --instruments list).
DEFAULT_INSTRUMENTS = [
    "ES.v.0", "NQ.v.0", "YM.v.0",
    "GC.v.0", "CL.v.0",
    "ZN.v.0", "ZB.v.0",
    "6B", "6C.v.0",
]

CACHE_DIR = _ENGINE / "data" / "nt_exports" / "cache"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("settle_confirm")


# ---------------------------------------------------------------------------
# Pure decision core (no IBKR / no I/O — unit-tested directly)
# ---------------------------------------------------------------------------

def expected_session_close_et(d: date) -> dtime:
    """Return the engine's session-close wall-clock time (ET) for date ``d``.

    Mirrors ``engine/src/data/loader.compute_session_close_flags``: default
    16:59 ET, overridden to that date's ``HOLIDAY_EARLY_CLOSES`` entry (13:00
    ET) when present. This is the SAME notion of "session close" the FT
    pipeline flags bars against, so completeness here matches the consumer.
    """
    key = d.strftime("%Y-%m-%d")
    if key in HOLIDAY_EARLY_CLOSES:
        h, m = HOLIDAY_EARLY_CLOSES[key]
        return dtime(hour=h, minute=m)
    return dtime(hour=SESSION_CLOSE_HOUR, minute=SESSION_CLOSE_MINUTE)


def _et_date_slice(df: pd.DataFrame, d: date) -> pd.DataFrame:
    """Bars whose ET wall-clock calendar date equals ``d``.

    ``df`` must have a tz-aware UTC or tz-naive DatetimeIndex. tz-naive is
    treated as UTC (the backfill stores tz-aware UTC in ``*_stitched.parquet``;
    this branch is just defensive).
    """
    if df is None or df.empty:
        return df if df is not None else pd.DataFrame()
    idx = df.index
    if idx.tz is None:
        idx_utc = idx.tz_localize(UTC)
    else:
        idx_utc = idx.tz_convert(UTC)
    et = idx_utc.tz_convert(ET)
    mask = (et.year == d.year) & (et.month == d.month) & (et.day == d.day)
    out = df.loc[mask.to_numpy() if hasattr(mask, "to_numpy") else mask]
    return out


_OHLCV = ["Open", "High", "Low", "Close", "Volume"]


@dataclass
class SettleVerdict:
    symbol: str
    trade_date: str
    passed: bool = False
    reason: str = ""
    stable: bool = False
    complete: bool = False
    cache_consistent: Optional[bool] = None  # None when --cache-check not run
    bar_count_a: int = 0
    bar_count_b: int = 0
    last_bar_et: Optional[str] = None
    expected_close_et: Optional[str] = None
    details: list[str] = field(default_factory=list)

    def to_row(self) -> dict:
        return asdict(self)


def _frames_identical_on_date(a: pd.DataFrame, b: pd.DataFrame, d: date) -> tuple[bool, list[str]]:
    """True iff a and b carry the same bar set AND identical OHLCV for date d."""
    notes: list[str] = []
    a_d = _et_date_slice(a, d)
    b_d = _et_date_slice(b, d)
    if len(a_d) != len(b_d):
        notes.append(f"bar_count_changed a={len(a_d)} b={len(b_d)}")
        return False, notes
    if a_d.empty:
        # Handled as "missing date" upstream; two empties are trivially equal
        # but not a meaningful stability pass.
        return True, notes
    ia = a_d.index
    ib = b_d.index
    ia = ia.tz_convert(UTC) if ia.tz is not None else ia.tz_localize(UTC)
    ib = ib.tz_convert(UTC) if ib.tz is not None else ib.tz_localize(UTC)
    if not ia.equals(ib):
        # Timestamp membership differs (a bar appeared/disappeared).
        missing = ia.symmetric_difference(ib)
        notes.append(f"timestamp_set_changed n_diff={len(missing)}")
        return False, notes
    cols = [c for c in _OHLCV if c in a_d.columns and c in b_d.columns]
    va = a_d[cols].to_numpy()
    vb = b_d[cols].to_numpy()
    # equal_nan: two identical fetches carrying a NaN OHLC cell must compare
    # equal (NaN != NaN would otherwise report a spurious value change).
    if va.shape != vb.shape or not np.array_equal(va, vb, equal_nan=True):
        notes.append("ohlcv_values_changed")
        return False, notes
    return True, notes


def evaluate_settlement(
    trade_date: date,
    symbol: str,
    fetch_a: pd.DataFrame,
    fetch_b: pd.DataFrame,
    cache_df: Optional[pd.DataFrame] = None,
    cache_requested: bool = False,
) -> SettleVerdict:
    """Pure settle decision from two IBKR fetches (+ optional on-disk cache).

    PASS  iff STABLE (two fetches bit-identical over ``trade_date``) AND
             completeness is not a *fatal* shortfall (see below) AND
             (cache not requested OR cache matches a fresh fetch over the date).

    A cache check is considered requested when ``cache_requested`` is True OR a
    ``cache_df`` was supplied; a requested-but-missing/unreadable cache
    (``cache_df is None``) is a FAIL, not a silent skip.
    """
    cache_requested = cache_requested or (cache_df is not None)
    v = SettleVerdict(symbol=symbol, trade_date=trade_date.isoformat())
    close_et = expected_session_close_et(trade_date)
    v.expected_close_et = close_et.strftime("%H:%M ET")

    a_d = _et_date_slice(fetch_a, trade_date)
    b_d = _et_date_slice(fetch_b, trade_date)
    v.bar_count_a = int(len(a_d))
    v.bar_count_b = int(len(b_d))

    if a_d.empty or b_d.empty:
        v.reason = "missing_date_bars"
        v.details.append(
            f"no bars for {trade_date} in fetch_a={len(a_d)} fetch_b={len(b_d)}"
        )
        return v

    # --- STABILITY -------------------------------------------------------
    stable, notes = _frames_identical_on_date(fetch_a, fetch_b, trade_date)
    v.stable = stable
    v.details.extend(notes)

    # --- COMPLETENESS ----------------------------------------------------
    # useRTH=False bars run ~24h, so the ET calendar date ALSO carries the next
    # session's evening-reopen bars (>= ~18:00 ET). Judging completeness off
    # max(all ET-date bars) is defeated by those evening bars — a truncated
    # afternoon still shows a 23:59 "last bar" (Engineer HIGH / Forge MED on
    # PR #921). So restrict to the DAY session (ET time <= DAY_SESSION_CUTOFF)
    # and require IT to reach the close. Evening-reopen presence proves a normal
    # Mon-Thu full trading day whose afternoon SHOULD be present -> an interior
    # truncation is a hard FAIL. When there is NO evening reopen (Friday /
    # pre-holiday / early-close, and the engine early-close table is
    # known-imperfect — Thanksgiving dates, issue #922) the data cannot
    # confirm the close, so a shortfall is a non-fatal WARN and STABILITY
    # governs the verdict.
    idx_et = (
        a_d.index.tz_convert(ET) if a_d.index.tz is not None
        else a_d.index.tz_localize(UTC).tz_convert(ET)
    )
    et_minutes = (idx_et.hour * 60 + idx_et.minute).to_numpy()
    cutoff_min = DAY_SESSION_CUTOFF.hour * 60 + DAY_SESSION_CUTOFF.minute
    day_mask = et_minutes <= cutoff_min
    evening_present = bool((idx_et.hour.to_numpy() >= EVENING_REOPEN_HOUR).any())
    day_idx = idx_et[day_mask]

    if len(day_idx) == 0:
        v.complete = False
        v.details.append("no_day_session_bars (only evening/next-session bars present)")
    else:
        last_day_et = day_idx.max()
        v.last_bar_et = last_day_et.strftime("%Y-%m-%d %H:%M ET")
        last_wall = dtime(hour=int(last_day_et.hour), minute=int(last_day_et.minute))
        v.complete = last_wall >= close_et
        if not v.complete:
            v.details.append(
                f"day_session_short last_day_bar={last_wall.strftime('%H:%M')} "
                f"< close={close_et.strftime('%H:%M')} ET "
                f"(evening_reopen={'present' if evening_present else 'absent'})"
            )
    # A completeness shortfall is FATAL only when an evening reopen proves a
    # normal full day; otherwise it is an advisory WARN.
    completeness_fatal = (not v.complete) and evening_present
    if (not v.complete) and (not evening_present):
        v.details.append(
            "completeness_indeterminate: no evening reopen to confirm a normal "
            "full session (Fri/pre-holiday/early-close); stability governs"
        )

    # --- CACHE CONSISTENCY (optional) ------------------------------------
    if cache_requested:
        if cache_df is None:
            v.cache_consistent = False
            v.details.append("cache_unreadable: on-disk stitched parquet missing or unreadable")
        else:
            cache_ok, cnotes = _frames_identical_on_date(fetch_a, cache_df, trade_date)
            v.cache_consistent = cache_ok
            if not cache_ok:
                v.details.append(
                    "cache_mismatch: " + ("; ".join(cnotes) if cnotes else "differs from fresh fetch")
                )

    v.passed = bool(
        v.stable and (not completeness_fatal) and (v.cache_consistent in (None, True))
    )
    if v.passed:
        v.reason = "settled"
    elif not v.stable:
        v.reason = "unstable_bars"
    elif completeness_fatal:
        v.reason = "incomplete_session"
    elif v.cache_consistent is False:
        v.reason = "cache_mismatch"
    else:
        v.reason = "unknown"
    return v


# ---------------------------------------------------------------------------
# IBKR I/O layer (thin; mocked in tests)
# ---------------------------------------------------------------------------

def most_recent_completed_trading_day(now_utc: Optional[datetime] = None) -> date:
    """The most recent completed CME trading day (weekday, excluding today).

    Uses the engine trading calendar when available; falls back to a plain
    weekday walk. "Completed" = strictly before today's ET date, since the
    backfill for today has not run when this is invoked pre-close.
    """
    now = now_utc or datetime.now(UTC)
    et_today = now.astimezone(ET).date()
    d = et_today - timedelta(days=1)
    try:
        from src.utils.trading_calendar import is_trading_day  # type: ignore

        while not is_trading_day(d):
            d -= timedelta(days=1)
        return d
    except Exception:  # pragma: no cover - calendar optional
        while d.weekday() >= 5:  # Sat/Sun
            d -= timedelta(days=1)
        return d


def _bars_to_df(bars) -> pd.DataFrame:
    """Convert ib_async BarData list to the backfill's tz-aware-UTC OHLCV frame."""
    records = []
    for bar in bars:
        ts = bar.date
        if hasattr(ts, "timestamp"):
            if getattr(ts, "tzinfo", None) is not None:
                ts = ts.astimezone(UTC).replace(tzinfo=None)
        else:
            ts = pd.Timestamp(ts).tz_localize(None)
        records.append({
            "DateTime": ts,
            "Open": bar.open, "High": bar.high, "Low": bar.low,
            "Close": bar.close, "Volume": int(bar.volume),
        })
    if not records:
        return pd.DataFrame()
    df = pd.DataFrame(records).set_index("DateTime")
    df.index = pd.to_datetime(df.index, utc=True)
    df.sort_index(inplace=True)
    df = df[~df.index.duplicated(keep="last")]
    return df


_BF_MODULE = None


def _load_backfill_module():
    """Load scripts/ibkr_backfill.py once and cache it (for INSTRUMENT_MAP)."""
    global _BF_MODULE
    if _BF_MODULE is None:
        import importlib.util
        bf_path = Path(__file__).resolve().parent / "ibkr_backfill.py"
        spec = importlib.util.spec_from_file_location("ibkr_backfill", bf_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore
        _BF_MODULE = mod
    return _BF_MODULE


async def fetch_date_bars(ib, symbol: str, trade_date: date):
    """Fetch ~2 days of 1-min bars ending just after ``trade_date`` from IBKR.

    Mirrors ``ibkr_backfill.fetch_historical_bars`` fetch params EXACTLY
    (useRTH=False, formatDate=2, whatToShow=TRADES, 1 min) so this tool sees
    the same bars the cache is built from. Returns a tz-aware-UTC OHLCV frame.
    """
    # Import the real map + contract helpers so we resolve identically to the
    # backfill (not a divergent copy). The backfill module is loaded once and
    # cached (its top-level imports ib_async, so this stays lazy — only the
    # live fetch path pays it).
    from ib_async import ContFuture, Future  # type: ignore

    bf = _load_backfill_module()
    mapping = bf.INSTRUMENT_MAP.get(symbol)
    if not mapping:
        log.warning("no IBKR mapping for %s, skipping", symbol)
        return pd.DataFrame()
    ibkr_symbol, exchange = mapping

    cont = ContFuture(symbol=ibkr_symbol, exchange=exchange)
    qualified = await ib.qualifyContractsAsync(cont)
    if not qualified or qualified[0] is None:
        log.error("failed to qualify %s (%s/%s)", symbol, ibkr_symbol, exchange)
        return pd.DataFrame()
    c = qualified[0]
    resolved = Future(
        conId=c.conId, symbol=c.symbol,
        lastTradeDateOrContractMonth=c.lastTradeDateOrContractMonth,
        multiplier=c.multiplier, exchange=c.exchange, currency=c.currency,
        localSymbol=c.localSymbol, tradingClass=c.tradingClass,
    )
    # endDateTime just after the target date's evening session (UTC), so the
    # 2-day window fully contains trade_date's ET session.
    end_dt = datetime.combine(trade_date + timedelta(days=1), dtime(6, 0), tzinfo=UTC)
    bars = await ib.reqHistoricalDataAsync(
        resolved,
        endDateTime=end_dt.strftime("%Y%m%d-%H:%M:%S"),
        durationStr="2 D",
        barSizeSetting="1 min",
        whatToShow="TRADES",
        useRTH=False,
        formatDate=2,
        timeout=120,
    )
    return _bars_to_df(bars)


def load_cache_for_date(symbol: str, trade_date: date) -> Optional[pd.DataFrame]:
    """Load the on-disk stitched parquet for --cache-check (read-only)."""
    base = symbol.split(".")[0]
    for cand in (symbol, base):
        p = CACHE_DIR / f"{cand}_stitched.parquet"
        if p.exists():
            try:
                df = pd.read_parquet(p)
                df.index = pd.to_datetime(df.index, utc=True)
                df.sort_index(inplace=True)  # fetched frames are sorted; match for positional compare
                return df
            except Exception as e:  # pragma: no cover
                log.warning("could not read cache %s: %s", p, e)
                return None
    return None


async def _run_live(args) -> list[SettleVerdict]:
    from ib_async import IB  # type: ignore

    trade_date = (
        date.fromisoformat(args.date) if args.date else most_recent_completed_trading_day()
    )
    log.info("settle-confirm target trade_date=%s instruments=%s",
             trade_date, ",".join(args.instruments))

    ib = IB()
    await ib.connectAsync(args.host, args.port, clientId=args.client_id, timeout=30)
    verdicts: list[SettleVerdict] = []
    try:
        for symbol in args.instruments:
            try:
                fetch_a = await fetch_date_bars(ib, symbol, trade_date)
                await asyncio.sleep(args.gap_seconds)
                fetch_b = await fetch_date_bars(ib, symbol, trade_date)
                cache_df = load_cache_for_date(symbol, trade_date) if args.cache_check else None
                v = evaluate_settlement(
                    trade_date, symbol, fetch_a, fetch_b,
                    cache_df=cache_df, cache_requested=args.cache_check,
                )
            except Exception as e:  # per-instrument isolation; a fetch error FAILS that symbol
                v = SettleVerdict(symbol=symbol, trade_date=trade_date.isoformat(),
                                  reason=f"fetch_error: {e}")
                v.details.append(repr(e))
            verdicts.append(v)
            log.info("%s -> %s (%s)", symbol, "PASS" if v.passed else "FAIL", v.reason)
    finally:
        ib.disconnect()
    return verdicts


def _write_jsonl(verdicts: list[SettleVerdict], trade_date: str) -> Path:
    out_dir = _ENGINE.parent / "logs" / "settle-confirm"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{trade_date}.jsonl"
    stamp = datetime.now(UTC).isoformat()
    with out.open("a") as f:
        for v in verdicts:
            row = v.to_row()
            row["run_ts"] = stamp
            f.write(json.dumps(row) + "\n")
    return out


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Settle-confirm: nightly-batch bar-finality guard (#535 Phase 5)")
    p.add_argument("--date", default=None, help="Trade date YYYY-MM-DD (default: most recent completed trading day)")
    p.add_argument("--instruments", default=",".join(DEFAULT_INSTRUMENTS),
                   help="Comma-separated instrument ids")
    p.add_argument("--gap-seconds", type=float, default=20.0,
                   help="Seconds between the two stability fetches (default 20)")
    p.add_argument("--cache-check", action="store_true",
                   help="Also compare a fresh fetch against the on-disk *_stitched.parquet")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4001)
    p.add_argument("--client-id", type=int, default=55,
                   help="IB clientId (reserved band, avoid backfill 50-54 / executor 10)")
    args = p.parse_args(argv)
    args.instruments = [s.strip() for s in args.instruments.split(",") if s.strip()]
    if not args.instruments:
        # A misconfigured empty list must never look like a green "checked OK".
        print("ALARM: settle_confirm no instruments to check (empty --instruments)")
        return 2

    verdicts = asyncio.run(_run_live(args))
    if not verdicts:
        print("ALARM: settle_confirm produced no verdicts (nothing checked)")
        return 1
    trade_date = verdicts[0].trade_date
    out = _write_jsonl(verdicts, trade_date)

    n_pass = sum(1 for v in verdicts if v.passed)
    n_fail = len(verdicts) - n_pass
    fails = [f"{v.symbol}={v.reason}" for v in verdicts if not v.passed]
    print(f"SETTLE_CONFIRM date={trade_date} pass={n_pass} fail={n_fail} -> {out}")
    if fails:
        # Fail loud so a cron/operator cannot mistake a broken cache for OK.
        print("ALARM: settle_confirm FAIL " + " ".join(fails))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
