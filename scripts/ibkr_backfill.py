#!/usr/bin/env python3
"""
IBKR Historical Data Backfill

Fetches 1-year of 1-minute bars from IB Gateway for all active instruments
and saves to the parquet cache used by the engine's DataLoader.

Can also re-enable disabled instruments after successful backfill.

Usage:
    # Backfill all active instruments
    python scripts/ibkr_backfill.py

    # Backfill specific instruments
    python scripts/ibkr_backfill.py --instruments ZS,ZC,6S

    # Backfill and re-enable disabled instruments
    python scripts/ibkr_backfill.py --reenable ZS,ZC,6S

    # Custom duration
    python scripts/ibkr_backfill.py --days 365

    # Restart engine after backfill
    python scripts/ibkr_backfill.py --restart-engine
"""

import argparse
import asyncio
import logging
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

# Add engine to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))
from notify import notify
from src.data.loader import (
    _no_source_cache_is_valid,
    _read_complete_cache,
    _validate_market_frame,
    atomic_write_parquet,
    cache_file_lock,
    compute_session_close_flags,
    stitch_manifest_path,
)

try:
    from ib_async import IB, ContFuture, Future
except ImportError:
    print("ERROR: ib_async not installed. Run: pip install ib_async")
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# Force line-buffered output when running inside a pipeline (e.g. tee).
# Without this, Python may block-buffer stderr in non-TTY mode and the
# pipeline's tee process never sees any output until the process exits.
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(line_buffering=True)

# IB Gateway connection
IB_HOST = "127.0.0.1"
IB_PORT = 4001
IB_CLIENT_ID = 50  # Base client ID for backfill (avoid conflict with executor=10)

# Issue #427: candidate client IDs tried in order on a "clientId already in use"
# collision (IBKR Error 326). The base id (50) can wedge when a prior backfill
# crashed mid-session or IBKR's daily gateway restart left the slot registered
# "in use" — the exact failure class the live executor (clientId 10) already
# auto-recovers from in ibkr_feed.py (incident 2026-04-10). Before #427 the
# backfill retried the SAME wedged id forever and burned the full 30-min
# wait_for_gateway cap, then exited 1 with the error buried in a shared log
# (May 22 + May 29 daily failures). Rotating across a small reserved band lets
# the job reclaim a fresh slot instead of trapping itself.
IB_CLIENT_ID_CANDIDATES = [IB_CLIENT_ID, 51, 52, 53, 54]

# IBKR rate limit: max 60 historical data requests per 10 minutes
# We add a small delay between requests to stay safe
REQUEST_DELAY_SECONDS = 3

# IBKR historical data limit: 1-minute bars can only be fetched ~20 days
# at a time (account/subscription dependent). We chunk into this window size.
CHUNK_DAYS = 20

# Default ib_async timeout is 60s, which is too short for large 1-min bar
# requests (~26k bars per 20-day chunk). 300s is generous but safe.
HISTORICAL_DATA_TIMEOUT = 300

# Gap-driven fetch window (issue #928). The daily wrapper fires 22:30 UTC =
# 18:30 ET (EDT) — MID-evening — so every run's first capture of the current
# ET calendar date stops at ~18:31 ET, leaving that day's evening tail
# (18:31→23:59 ET) initially partial. Under a FIXED `--days N` window, an
# outage/skip cluster longer than N days permanently orphans a day's evening
# because no later run reaches back far enough to heal it (the save_to_cache
# keep-last union can only heal what a run actually re-fetches).
#
# Gap-driven mode (`--gap-driven`) removes that fixed cap: each run derives its
# per-instrument window from the detected cache gap (now − last cached bar) so
# the window self-sizes to the outage length, and ANY single successful run
# heals an arbitrarily-old partial as long as the gap is within IBKR's 1-min
# retention. Bounds:
#   - GAP_OVERLAP_DAYS: pad the computed window so a boundary/partial-day gap is
#     always fully re-covered (never fetch a razor-thin window that misses the
#     start of the gap day).
#   - GAP_MIN_WINDOW_DAYS: floor — never fetch a smaller REACH than the fixed
#     window this replaces. #925/#927 deliberately sized the daily window to 7d
#     to bridge the worst realistic US-market full-closure cluster (partial-
#     evening Thu → Fri closure → Sat/Sun → Mon run ≈ 4-5 days back). Pinning
#     the floor to that 7 makes gap-driven a strict SUPERSET of #927: ≥7d of
#     reach on the happy path (identical to the window it replaces, still one
#     CHUNK_DAYS request), and MORE only when a larger gap is actually detected.
#     So gap-driven can never under-reach relative to the just-merged behavior.
#   - GAP_MAX_WINDOW_DAYS: ceiling — a gap larger than this is an extended
#     outage that IBKR 1-min history can't fully serve anyway; the weekly
#     Sunday `--days 365` re-baseline is the designed backstop for that. Capped
#     at CHUNK_DAYS so the gap fetch stays a single chunked request.
GAP_OVERLAP_DAYS = 2
GAP_MIN_WINDOW_DAYS = 7
GAP_MAX_WINDOW_DAYS = 20

# Cache directory (matches DataLoader expectations)
CACHE_DIR = Path(__file__).parent.parent / "engine" / "data" / "nt_exports" / "cache"

# Instruments where ContFuture resolution is unreliable (thin front-month volume or
# missing micro permissions). Lists explicit YYYYMM contract months to try in order
# when ContFuture fails. Silver months: Mar(H) May(K) Jul(N) Sep(U) Dec(Z).
CONTFUT_FALLBACK_MONTHS: dict[str, list[str]] = {
    # SIL.v.0 removed 2026-05-02: no IBKR data for 88+ days (likely delisted). See issue #140.
}

# Complete instrument mapping: Ralph ID -> (IBKR symbol, exchange)
# Uses ContFuture (continuous front-month) for all instruments
INSTRUMENT_MAP: dict[str, tuple[str, str]] = {
    # Equity indices
    "ES.v.0": ("ES", "CME"),
    "MES.v.0": ("MES", "CME"),
    "NQ.v.0": ("NQ", "CME"),
    "MNQ.v.0": ("MNQ", "CME"),
    "YM.v.0": ("YM", "CBOT"),
    "MYM.v.0": ("MYM", "CBOT"),
    "RTY.v.0": ("RTY", "CME"),
    "M2K.v.0": ("M2K", "CME"),
    # Energy
    "CL.v.0": ("CL", "NYMEX"),
    "MCL.v.0": ("MCL", "NYMEX"),
    "NG.v.0": ("NG", "NYMEX"),
    "MNG.v.0": ("QG", "NYMEX"),
    "QM.v.0": ("QM", "NYMEX"),
    # Metals (suspended on Apex; SIL removed 2026-05-02 — no IBKR data 88+ days, issue #140)
    "GC.v.0": ("GC", "COMEX"),
    "MGC.v.0": ("MGC", "COMEX"),
    "SI.v.0": ("SI", "COMEX"),
    "PL.v.0": ("PL", "NYMEX"),
    "HG.v.0": ("HG", "COMEX"),
    # Interest rates
    "ZN.v.0": ("ZN", "CBOT"),
    "ZB.v.0": ("ZB", "CBOT"),
    "ZF.v.0": ("ZF", "CBOT"),
    "ZT.v.0": ("ZT", "CBOT"),
    "UB.v.0": ("UB", "CBOT"),
    # Currencies
    "6E.v.0": ("EUR", "CME"),
    "M6E.v.0": ("M6E", "CME"),
    "6J.v.0": ("JPY", "CME"),
    "6A.v.0": ("AUD", "CME"),
    "M6A.v.0": ("M6A", "CME"),
    "6B": ("GBP", "CME"),
    "6C.v.0": ("CAD", "CME"),
    "6S": ("CHF", "CME"),
    # Agriculture
    "ZC": ("ZC", "CBOT"),
    "ZS": ("ZS", "CBOT"),
}


def _load_telegram_creds() -> tuple[str, str]:
    env_file = Path(__file__).parent.parent / "engine" / ".env"
    token, chat_id = "", ""
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
            elif line.startswith("TELEGRAM_CHAT_ID="):
                chat_id = line.split("=", 1)[1].strip().strip('"').strip("'")
    return token, chat_id


def send_telegram_alert(msg: str) -> None:
    token, chat_id = _load_telegram_creds()
    if not token or not chat_id:
        log.warning("Telegram creds not found — skipping alert")
        return
    alert_type = (
        "ibkr_backfill_zero_bars"
        if "ZERO bars written" in msg
        else "ibkr_backfill_cache_stale"
    )
    try:
        notify(
            alert_type,
            "-",
            "WARNING",
            msg,
            source="scripts/ibkr_backfill.py",
            parse_mode="HTML",
            timeout=10,
        )
    except Exception as exc:
        log.warning(f"Failed to send Telegram alert: {exc}")


def check_cache_health(stale_days: int = 8) -> list[str]:
    """Return instrument names where the parquet file is older than stale_days.

    Only checks files for instruments currently in INSTRUMENT_MAP — orphaned
    parquet files from removed instruments are silently skipped.
    """
    stale: list[str] = []
    if not CACHE_DIR.exists():
        return stale
    known_symbols = {get_base_symbol(iid) for iid in INSTRUMENT_MAP}
    now = time.time()
    for p in sorted(CACHE_DIR.glob("*_stitched.parquet")):
        symbol = p.stem.replace("_stitched", "")
        if symbol not in known_symbols:
            continue
        age = (now - p.stat().st_mtime) / 86400
        if age > stale_days:
            stale.append(f"{symbol} ({age:.1f}d)")
    return stale


def compute_gap_days(
    base_symbol: str,
    fallback_days: int,
    now: datetime | None = None,
) -> int:
    """Derive the per-instrument fetch window from the cache gap (issue #928).

    Reads ``{base_symbol}_stitched.parquet`` and returns the number of days the
    next fetch should cover so the window self-sizes to any outage length,
    instead of a fixed ``--days N`` that can permanently orphan a day's evening
    when an outage runs longer than ``N``.

    Rules (fail-safe toward a LARGER window — under-fetching would leave a gap
    unhealed, so every ambiguous/error path returns the fixed ``fallback_days``,
    never a smaller window):

      - No cache file / unreadable parquet / empty frame / bad index → return
        ``fallback_days`` (the caller's ``--days`` value). A missing cache is a
        fresh-instrument case the weekly 365-day re-baseline owns; the daily job
        just uses its normal fallback window.
      - Future-dated last bar (clock skew / corrupt timestamp — an anomaly, not
        a measurable gap) → return ``fallback_days`` too, honoring the invariant
        rather than silently flooring to a small window.
      - Otherwise gap_days = ceil(now − last_cached_bar) + GAP_OVERLAP_DAYS,
        clamped to [GAP_MIN_WINDOW_DAYS, GAP_MAX_WINDOW_DAYS]. A gap wider than
        the ceiling is logged LOUDLY (the daily job can only heal the most recent
        GAP_MAX_WINDOW_DAYS; the older remainder needs the weekly re-baseline).

    ``now`` is injectable for deterministic tests; defaults to UTC now.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    # Defensive: treat a naive `now` as UTC so the comparison below can never
    # raise "can't compare offset-naive and offset-aware" (graduated tz gotcha).
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    cache_path = CACHE_DIR / f"{base_symbol}_stitched.parquet"
    if not cache_path.exists():
        return fallback_days

    try:
        existing = pd.read_parquet(cache_path)
        if existing.empty:
            return fallback_days
        last_bar = existing.index[-1]
        last_bar = pd.Timestamp(last_bar)
        # A NaT final index entry (partially-corrupt parquet) survives
        # pd.Timestamp() + tz coercion WITHOUT raising, then makes gap_seconds
        # NaN — which the `gap_seconds < 0` guard does NOT catch, and math.ceil
        # would raise ValueError and abort the WHOLE backfill (run_backfill's loop
        # has no try/except). Treat it as a bad index → fallback_days, honoring
        # the documented invariant (Forge #928 re-verify MED).
        if pd.isna(last_bar):
            log.warning(
                f"compute_gap_days: {base_symbol} cache has NaT/invalid final "
                f"index entry; using fallback --days {fallback_days}"
            )
            return fallback_days
        # Cache index is written UTC-aware (save_to_cache); localize defensively
        # if a legacy file is tz-naive so the subtraction stays valid.
        if last_bar.tzinfo is None:
            last_bar = last_bar.tz_localize(timezone.utc)
        else:
            last_bar = last_bar.tz_convert(timezone.utc)
    except Exception as e:
        log.warning(
            f"compute_gap_days: could not read cache for {base_symbol} "
            f"({e}); using fallback --days {fallback_days}"
        )
        return fallback_days

    gap_seconds = (now - last_bar.to_pydatetime()).total_seconds()

    # A future-dated last bar (last_bar AHEAD of now) is an ANOMALY — clock skew
    # or a corrupt timestamp — not a measurable gap. Honor the fail-safe
    # invariant (ambiguous/error path → fixed fallback, never a smaller window)
    # rather than silently flooring to the minimum window (Forge #928 HIGH).
    if gap_seconds < 0:
        log.warning(
            f"compute_gap_days: {base_symbol} last cached bar {last_bar} is AHEAD "
            f"of now {now} (clock skew / corrupt ts); using fallback "
            f"--days {fallback_days}"
        )
        return fallback_days

    gap_days = math.ceil(gap_seconds / 86400.0)
    raw_window = gap_days + GAP_OVERLAP_DAYS
    window = max(GAP_MIN_WINDOW_DAYS, min(raw_window, GAP_MAX_WINDOW_DAYS))

    # A gap wider than the daily ceiling means this run can only heal the most
    # recent GAP_MAX_WINDOW_DAYS; the older remainder [last_bar, now − ceiling]
    # is left as an interior hole that a LATER gap-driven run (anchored on the
    # new, fresh index[-1]) will not re-touch. Make that LOUD so an operator
    # triggers the weekly --days 365 re-baseline (the designed backstop for
    # extended outages) instead of the hole going silently unhealed (Forge #928
    # MED). An extended >GAP_MAX_WINDOW_DAYS daily outage is well beyond the 4-5
    # day worst-case cluster this job targets.
    if raw_window > GAP_MAX_WINDOW_DAYS:
        log.warning(
            f"compute_gap_days: {base_symbol} cache gap ~{gap_days}d exceeds the "
            f"daily window ceiling {GAP_MAX_WINDOW_DAYS}d — fetching {window}d now; "
            f"the older remainder needs the weekly --days 365 re-baseline to heal "
            f"(issue #928)."
        )
    return window


def get_base_symbol(instrument_id: str) -> str:
    """Strip .v.0 suffix to get base symbol for cache file naming."""
    return instrument_id.split(".")[0].upper()


def _is_client_id_collision(exc: Exception) -> bool:
    """True if an exception looks like IBKR Error 326 (clientId already in use).

    ib_async surfaces this as a generic connect failure (often a TimeoutError
    after the peer closes the socket), so we match on the human-readable text
    rather than an exception type. Conservative: any "client id"/"326" mention
    is treated as a collision worth rotating away from. Issue #427.
    """
    text = str(exc).lower()
    return "326" in text or "client id is already in use" in text or "already in use" in text


async def connect_ib(ib: IB, *, timeout: int) -> int | None:
    """Connect `ib` to the gateway, rotating clientId on collision (issue #427).

    Tries each id in IB_CLIENT_ID_CANDIDATES in order. On a clientId-collision
    failure (Error 326), disconnects cleanly — so we never leave a half-open
    socket that wedges the NEXT attempt — and moves to the next candidate. On a
    non-collision failure (gateway genuinely down / not yet up), bails after the
    first candidate so the caller's outer wait/retry loop owns the backoff.

    Returns the clientId that connected, or None if all candidates failed.
    """
    last_exc: Exception | None = None
    for client_id in IB_CLIENT_ID_CANDIDATES:
        try:
            await ib.connectAsync(IB_HOST, IB_PORT, clientId=client_id, timeout=timeout)
            log.info(f"IB Gateway connected with clientId {client_id} (server v{ib.client.serverVersion()})")
            return client_id
        except Exception as e:  # noqa: BLE001 - ib_async raises bare Exception subtypes
            last_exc = e
            # ALWAYS disconnect on failure: a partial connect (TCP up, login
            # done, then Error 326) leaves a half-open socket that re-wedges the
            # clientId for the next attempt. This is the core #427 leak fix.
            try:
                ib.disconnect()
            except Exception:  # noqa: BLE001
                pass
            if _is_client_id_collision(e):
                log.warning(f"clientId {client_id} already in use — rotating to next candidate")
                continue
            # Not a collision: the gateway is down/unreachable. Rotating won't
            # help; let the caller's wait loop handle backoff + retry.
            log.debug(f"connect attempt with clientId {client_id} failed (non-collision): {e}")
            break
    if last_exc is not None:
        log.debug(f"connect_ib exhausted candidates; last error: {last_exc}")
    return None


async def wait_for_gateway(max_wait_minutes: int | None = None) -> bool:
    """Wait for IB Gateway to become available.

    Cap is configurable via env var `IBKR_GATEWAY_WAIT_MINUTES` (default 30, issue #268).
    Raising the cap is the right move when Sunday cron historically hit a 30-min
    timeout against the IBKR maintenance window; setting `IBKR_GATEWAY_WAIT_MINUTES=60`
    in the systemd EnvironmentFile gives the Gateway login flow more slack without
    requiring a code change. The explicit `max_wait_minutes` argument still wins if
    a caller passes one, so unit tests are unaffected.

    Issue #427: each probe uses a FRESH IB() and connect_ib(), which disconnects
    cleanly on every failure path and rotates clientId on an Error-326 collision.
    The old code reused one IB() and retried the same wedged clientId for the
    full cap, which is exactly how the May 22/29 daily runs burned 30 min then
    exited 1 with the error buried in the shared log.
    """
    if max_wait_minutes is None:
        try:
            max_wait_minutes = int(os.environ.get("IBKR_GATEWAY_WAIT_MINUTES", "30"))
        except ValueError:
            log.warning("IBKR_GATEWAY_WAIT_MINUTES is not an int, falling back to 30")
            max_wait_minutes = 30
    log.info(f"Waiting for IB Gateway on {IB_HOST}:{IB_PORT} (max {max_wait_minutes} min)...")
    start = time.time()

    while (time.time() - start) < max_wait_minutes * 60:
        ib = IB()
        client_id = await connect_ib(ib, timeout=5)
        if client_id is not None:
            ib.disconnect()
            log.info(f"IB Gateway available (probed with clientId {client_id}).")
            return True
        # connect_ib already disconnected on every failure path.
        await asyncio.sleep(30)

    log.error(f"IB Gateway not available after {max_wait_minutes} minutes")
    return False


async def fetch_historical_bars(
    ib: IB,
    instrument_id: str,
    days: int = 365,
) -> pd.DataFrame:
    """Fetch historical 1-minute bars from IBKR for one instrument."""
    mapping = INSTRUMENT_MAP.get(instrument_id)
    if not mapping:
        log.warning(f"No IBKR mapping for {instrument_id}, skipping")
        return pd.DataFrame()

    ibkr_symbol, exchange = mapping
    base_symbol = get_base_symbol(instrument_id)

    # Resolve to a concrete Future contract (not ContFuture) so we can set
    # endDateTime for chunked requests. ContFuture gives error 10339 when
    # endDateTime is non-empty.
    cont_contract = ContFuture(symbol=ibkr_symbol, exchange=exchange)

    try:
        qualified = await ib.qualifyContractsAsync(cont_contract)
        if not qualified or qualified[0] is None:
            fallback_months = CONTFUT_FALLBACK_MONTHS.get(instrument_id, [])
            for month in fallback_months:
                fallback = Future(symbol=ibkr_symbol, exchange=exchange, lastTradeDateOrContractMonth=month)
                qualified = await ib.qualifyContractsAsync(fallback)
                if qualified and qualified[0] is not None:
                    log.info(f"ContFuture failed for {instrument_id}, using explicit month {month}")
                    break
            else:
                log.error(f"Failed to qualify {instrument_id} ({ibkr_symbol} on {exchange})")
                return pd.DataFrame()

        cont = qualified[0]
        log.info(
            f"Qualified {instrument_id} -> {cont.symbol} {cont.exchange} "
            f"exp={cont.lastTradeDateOrContractMonth}"
        )

        # Build a concrete Future from the resolved ContFuture fields
        resolved = Future(
            conId=cont.conId,
            symbol=cont.symbol,
            lastTradeDateOrContractMonth=cont.lastTradeDateOrContractMonth,
            multiplier=cont.multiplier,
            exchange=cont.exchange,
            currency=cont.currency,
            localSymbol=cont.localSymbol,
            tradingClass=cont.tradingClass,
        )

        # IBKR limits for 1-minute bars: ~20 days max per request.
        # Chunk into CHUNK_DAYS windows, walking backwards from now.
        all_records: list[dict] = []
        remaining_days = days
        end_dt = ""  # Empty string = now

        chunk_num = 0
        while remaining_days > 0:
            chunk_size = min(remaining_days, CHUNK_DAYS)
            duration = f"{chunk_size} D"
            chunk_num += 1

            log.info(
                f"  Chunk {chunk_num}: requesting {duration} "
                f"(remaining: {remaining_days}d, endDateTime={end_dt or 'now'})"
            )

            bars = await ib.reqHistoricalDataAsync(
                resolved,
                endDateTime=end_dt,
                durationStr=duration,
                barSizeSetting="1 min",
                whatToShow="TRADES",
                useRTH=False,  # Include overnight/extended hours
                formatDate=2,  # UTC timestamps
                timeout=HISTORICAL_DATA_TIMEOUT,
            )

            if not bars:
                if chunk_num == 1:
                    log.warning(f"No bars returned for {instrument_id} ({ibkr_symbol})")
                else:
                    log.info(
                        f"  No more bars available for {instrument_id} after chunk {chunk_num} "
                        f"({len(all_records)} bars total so far)"
                    )
                break

            for bar in bars:
                ts = bar.date
                if hasattr(ts, "timestamp"):
                    if ts.tzinfo is not None:
                        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
                else:
                    ts = pd.Timestamp(ts).tz_localize(None)

                all_records.append({
                    "DateTime": ts,
                    "Open": bar.open,
                    "High": bar.high,
                    "Low": bar.low,
                    "Close": bar.close,
                    "Volume": int(bar.volume),
                })

            log.info(f"  Chunk {chunk_num}: got {len(bars)} bars")

            # Move endDateTime to the earliest bar in this chunk for the next request
            earliest_bar = bars[0]
            earliest_ts = earliest_bar.date
            if hasattr(earliest_ts, "strftime"):
                end_dt = earliest_ts.strftime("%Y%m%d-%H:%M:%S")
            else:
                end_dt = str(earliest_ts).replace("-", "").replace(" ", "-").replace(":", "")

            remaining_days -= chunk_size

            # Rate limit between chunks
            if remaining_days > 0:
                await asyncio.sleep(REQUEST_DELAY_SECONDS)

        if not all_records:
            return pd.DataFrame()

        df = pd.DataFrame(all_records)
        df.set_index("DateTime", inplace=True)
        df.index = pd.to_datetime(df.index, utc=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep="last")]

        log.info(
            f"Fetched {instrument_id}: {len(df)} bars across {chunk_num} chunks, "
            f"{df.index[0]} to {df.index[-1]}"
        )
        return df

    except Exception as e:
        log.error(f"Failed to fetch {instrument_id}: {e}")
        return pd.DataFrame()


def save_to_cache(symbol: str, df: pd.DataFrame) -> Path:
    """Merge and atomically publish a DataFrame in engine-expected format.

    The per-cache lock covers the read/merge/write transaction, including a
    concurrent DataLoader rebuild or the other backfill timer. An unreadable
    existing cache is a hard failure: replacing years of history with one short
    fetch window would be silent data loss.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / f"{symbol}_stitched.parquet"
    _validate_market_frame(df, f"IBKR fetch for {symbol}")

    with cache_file_lock(cache_path):
        # If existing cache exists, merge (keep old data, append new).
        if cache_path.exists():
            try:
                existing = _read_complete_cache(cache_path, symbol)
                # A structurally valid parquet can still have been changed
                # behind its embedded/sidecar provenance. Never canonize that
                # tampering by clearing the manifest during an IBKR merge.
                if not _no_source_cache_is_valid(cache_path, existing, symbol):
                    raise RuntimeError("existing cache provenance is invalid")
            except Exception as exc:
                raise RuntimeError(
                    f"refusing to overwrite unreadable existing cache for {symbol}: {exc}"
                ) from exc
            combined = pd.concat([existing, df])
            combined = combined[~combined.index.duplicated(keep="last")]
            combined.sort_index(inplace=True)
            df = combined
            log.info(
                f"Merged with existing cache: {len(existing)} + "
                f"{len(df) - len(existing)} new bars"
            )

        # Recompute this derived column across the complete merged index. If it
        # survived only on the historical half, new nulls would cast to False in
        # the vectorized backtester and could permit post-close entries.
        df = df.drop(columns=["is_session_close"], errors="ignore").copy()
        df["is_session_close"] = compute_session_close_flags(df)
        _validate_market_frame(df, f"merged IBKR cache for {symbol}")

        # pandas may propagate attrs through concat. An IBKR-written cache must
        # not carry the superseded NT manifest embedded in the prior parquet.
        df = df.copy()
        df.attrs.clear()
        # An IBKR refresh supersedes any NT-source provenance for the prior file.
        # Removing the stale sidecar also preserves the loader's safe legacy
        # mtime fast path instead of triggering a rebuild from old NT exports.
        stitch_manifest_path(cache_path).unlink(missing_ok=True)
        atomic_write_parquet(df, cache_path)
        log.info(f"Saved {symbol}: {len(df)} bars -> {cache_path}")
    return cache_path


def reenable_instruments(instrument_ids: list[str]) -> None:
    """Re-enable instruments in the database."""
    try:
        import psycopg2
        conn = psycopg2.connect(
            host="localhost", dbname="ralph", user="ralph", password="ralph"
        )
        cur = conn.cursor()
        for inst_id in instrument_ids:
            cur.execute(
                "UPDATE instruments SET active = true WHERE id = %s OR symbol = %s",
                (inst_id, inst_id),
            )
        conn.commit()
        cur.close()
        conn.close()
        log.info(f"Re-enabled {len(instrument_ids)} instruments: {instrument_ids}")
    except Exception as e:
        log.error(f"Failed to re-enable instruments: {e}")


def restart_engine() -> None:
    """Restart the Ralph engine to pick up new data."""
    try:
        subprocess.run(
            ["systemctl", "--user", "stop", "ralph-engine"],
            timeout=120, check=False,
        )
        # Wait for coordinator processes to fully exit — systemctl stop can return before
        # all workers have terminated, leaving zombies that the next start will stack on.
        for _ in range(30):
            result = subprocess.run(
                ["pgrep", "-u", "administrator", "-f", "src.coordinator"],
                capture_output=True,
            )
            if result.returncode != 0:
                break
            time.sleep(2)
        else:
            log.warning("Coordinators still running after 60s — sending SIGKILL")
            subprocess.run(
                ["pkill", "-9", "-u", "administrator", "-f", "src.coordinator"],
                check=False,
            )
            time.sleep(2)
        subprocess.run(
            ["systemctl", "--user", "start", "ralph-engine"],
            timeout=30, check=True,
        )
        log.info("Engine restarted successfully")
    except Exception as e:
        log.error(f"Failed to restart engine: {e}")


async def run_backfill(
    instruments: list[str] | None = None,
    days: int = 365,
    reenable: list[str] | None = None,
    do_restart: bool = False,
    wait_for_gw: bool = False,
    gap_driven: bool = False,
) -> dict:
    """Run the full backfill pipeline.

    ``gap_driven`` (issue #928): when True, each instrument's fetch window is
    self-sized from its cache gap via ``compute_gap_days`` (bounded, fail-safe
    toward ``days``) instead of using the fixed ``days`` for every instrument.
    Used by the daily wrapper so an outage longer than the old fixed window can
    still heal on the first successful run.
    """

    # Wait for gateway if requested. Cap defaults to 30 min but is overridable via
    # env var IBKR_GATEWAY_WAIT_MINUTES (issue #268). Background: historically this
    # was 60 min, lowered to 30 to bound Sunday cron silent-polling. After the timer
    # was rescheduled off the IBKR maintenance window (Sun 22:30 UTC → Sat 23:00 UTC,
    # also issue #268), the env-var hook lets ops dial the cap up to 60+ if Saturday
    # login flow ever proves slower than 30 min without code/redeploy.
    # The wrapper (sunday-ibkr-backfill.sh) runs an `nc -z` pre-flight first so
    # an unreachable Gateway aborts in ~5s before this path is even entered.
    if wait_for_gw:
        available = await wait_for_gateway()
        if not available:
            return {"success": False, "error": "IB Gateway not available"}

    # Connect to IB Gateway. Issue #427: use connect_ib() so the data session
    # rotates clientId on a wedged-slot collision exactly like the wait probe —
    # otherwise the probe could succeed on a rotated id while this connect still
    # tried the wedged base id and failed.
    ib = IB()
    client_id = await connect_ib(ib, timeout=10)
    if client_id is None:
        msg = (
            "Cannot connect to IB Gateway: all clientId candidates "
            f"{IB_CLIENT_ID_CANDIDATES} failed (gateway down or all slots wedged)"
        )
        log.error(msg)
        return {"success": False, "error": msg}

    log.info(f"Connected to IB Gateway with clientId {client_id} (server v{ib.client.serverVersion()})")

    # Determine which instruments to backfill
    if instruments:
        target_ids = instruments
    else:
        # All instruments we have mappings for
        target_ids = list(INSTRUMENT_MAP.keys())

    results = {}
    success_count = 0
    fail_count = 0

    for i, instrument_id in enumerate(target_ids):
        # Self-size the window from the cache gap when gap-driven (issue #928),
        # else use the fixed --days for every instrument (prior behavior).
        if gap_driven:
            base_symbol = get_base_symbol(instrument_id)
            fetch_days = compute_gap_days(base_symbol, days)
            log.info(
                f"[{i+1}/{len(target_ids)}] Fetching {instrument_id} "
                f"(gap-driven window: {fetch_days}d)..."
            )
        else:
            fetch_days = days
            log.info(f"[{i+1}/{len(target_ids)}] Fetching {instrument_id}...")

        df = await fetch_historical_bars(ib, instrument_id, days=fetch_days)

        if not df.empty:
            base_symbol = get_base_symbol(instrument_id)
            cache_path = save_to_cache(base_symbol, df)
            results[instrument_id] = {
                "status": "ok",
                "bars": len(df),
                "start": str(df.index[0]),
                "end": str(df.index[-1]),
                "cache_path": str(cache_path),
            }
            success_count += 1
        else:
            log.warning(f"[{i+1}/{len(target_ids)}] {instrument_id}: NO DATA returned — cache NOT updated")
            results[instrument_id] = {"status": "no_data"}
            fail_count += 1

        # Rate limit: pause between requests
        if i < len(target_ids) - 1:
            await asyncio.sleep(REQUEST_DELAY_SECONDS)

    ib.disconnect()
    log.info(f"Backfill complete: {success_count} success, {fail_count} failed")

    # Alert if every instrument returned empty (gateway connected but no data).
    if success_count == 0 and fail_count > 0:
        msg = (
            f"⚠️ <b>IBKR Backfill: ZERO bars written</b>\n"
            f"All {fail_count} instruments returned no data — cache NOT updated.\n"
            f"Check IB Gateway data subscriptions and account status."
        )
        log.error(msg)
        send_telegram_alert(msg)
        # Re-enable + restart still run so the engine isn't left stopped.

    # Post-run cache health check: alert if any file is still older than 3 days.
    stale = check_cache_health(stale_days=3)
    if stale:
        instruments_list = "\n".join(f"  • {s}" for s in stale[:20])
        msg = (
            f"⚠️ <b>IBKR Cache Still Stale After Backfill</b>\n"
            f"{len(stale)} instrument(s) have cache older than 3 days:\n"
            f"{instruments_list}"
        )
        log.warning(msg)
        send_telegram_alert(msg)

    # Re-enable instruments if requested — only those that successfully received data.
    # Instruments returning no_data remain disabled so stale-cache alerts don't cycle weekly.
    if reenable:
        success_base_syms = {get_base_symbol(k) for k, v in results.items() if v.get("status") == "ok"}
        reenable_success = [r for r in reenable if r.split(".")[0].upper() in success_base_syms]
        skipped_reenable = [r for r in reenable if r not in reenable_success]
        if skipped_reenable:
            log.warning(
                f"Skipping re-enable for {skipped_reenable} — backfill returned no_data. "
                f"Investigate IBKR subscription/availability before re-enabling."
            )
        if reenable_success:
            reenable_instruments(reenable_success)

    # Restart engine if requested
    if do_restart:
        restart_engine()

    all_failed = success_count == 0 and fail_count > 0
    return {
        "success": not all_failed,
        "total": len(target_ids),
        "success_count": success_count,
        "fail_count": fail_count,
        "results": results,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description="IBKR Historical Data Backfill")
    parser.add_argument(
        "--instruments",
        type=str,
        default=None,
        help="Comma-separated instrument IDs (default: all mapped instruments)",
    )
    parser.add_argument(
        "--days", type=int, default=365, help="Number of days to backfill (default: 365)"
    )
    parser.add_argument(
        "--reenable",
        type=str,
        default=None,
        help="Comma-separated instrument IDs to re-enable in DB after backfill",
    )
    parser.add_argument(
        "--restart-engine",
        action="store_true",
        help="Restart ralph-engine after backfill",
    )
    parser.add_argument(
        "--wait-for-gateway",
        action="store_true",
        help=(
            "Wait for IB Gateway to become available. Cap defaults to 30 minutes; "
            "override with env IBKR_GATEWAY_WAIT_MINUTES=<int> (issue #268)."
        ),
    )
    parser.add_argument(
        "--gap-driven",
        action="store_true",
        help=(
            "Self-size each instrument's fetch window from its cache gap "
            "(now - last cached bar), bounded to "
            f"[{GAP_MIN_WINDOW_DAYS}, {GAP_MAX_WINDOW_DAYS}] days and failing "
            "safe to --days when no cache exists. Removes the fixed-window "
            "orphan-a-day-on-long-outage failure mode (issue #928). Used by the "
            "daily wrapper; the weekly re-baseline still uses a fixed --days 365."
        ),
    )
    args = parser.parse_args()

    instruments = args.instruments.split(",") if args.instruments else None
    reenable = args.reenable.split(",") if args.reenable else None

    result = asyncio.run(
        run_backfill(
            instruments=instruments,
            days=args.days,
            reenable=reenable,
            do_restart=args.restart_engine,
            wait_for_gw=args.wait_for_gateway,
            gap_driven=args.gap_driven,
        )
    )

    # Print summary
    print(f"\n{'='*60}")
    print(f"IBKR Backfill Summary")
    print(f"{'='*60}")
    if result.get("success"):
        print(f"Total: {result['total']}")
        print(f"Success: {result['success_count']}")
        print(f"Failed: {result['fail_count']}")
        for inst, info in result.get("results", {}).items():
            status = info.get("status", "?")
            bars = info.get("bars", "N/A")
            print(f"  {inst}: {status} ({bars} bars)")
    else:
        print(f"FAILED: {result.get('error')}")

    sys.exit(0 if result.get("success") else 1)


if __name__ == "__main__":
    main()
