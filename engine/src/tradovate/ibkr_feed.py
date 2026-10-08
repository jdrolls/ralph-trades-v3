"""
IBKR Market Data Feed

Connects to IB Gateway (Docker, localhost:4001) via ib_async and provides
real-time + historical 1-minute bars for the live executor.

Drop-in replacement for MarketDataWebSocket — same interface:
  set_instruments(), connect(), get_bars(), is_ready(), stop()

Architecture: IBKR provides data only. Tradovate handles order execution.
"""

import asyncio
import logging
import math
import os
import time as _time
from collections import defaultdict, deque
from datetime import datetime, timezone
# Unpatchable alias for isinstance checks: tests patch the module-level
# ``datetime`` name with a MagicMock to pin the clock.
from datetime import datetime as _DATETIME_CLS
from datetime import date as _date_cls
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

from src.data.resampling import attach_cme_coverage_provenance
from src.tradovate.instrument_identity import (
    INSTRUMENT_MAP,
    canonical_ibkr_instrument_id,
)

try:
    from ib_async import IB, ContFuture, BarData, Contract
except ImportError:
    raise ImportError(
        "ib_async is required for IBKR market data. "
        "Install with: pip install ib_async"
    )

log = logging.getLogger(__name__)

# Maximum bars to keep in memory per instrument (matches md_websocket.py)
#
# Issue #343: raised 2000 -> 5000 so the widened signal-evaluation window
# (executor._signal_window_bar_limit) is not silently truncated. A 5m strategy
# now requests 5000 1m bars; the old 2000 cap collapsed that to ~400 5m bars
# AND, more importantly, the prior 500-bar request only yielded ~100 5m bars,
# which is too few for ATR(50)/BB warmup to match the backtester's full-history
# indicator state — producing the recurring phantom bb_squeeze fires.
# Reproduction proved: lifting the cap alone is NOT sufficient (the request size
# is the binding constraint), and the request-formula change is NOT sufficient
# alone (it would be capped here). Both changes ship together. 5000 1m bars is
# ~3.5 trading days and trivially cheap in memory (~5 float columns × 5000).
MAX_BARS_PER_INSTRUMENT = 5000

# IB Gateway connection defaults
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4001
DEFAULT_CLIENT_ID = 10  # Avoid conflict with other IB connections
# Issue #1590 ISC-12: DEFAULT_CLIENT_ID=10 is Ralph's client ID.
# NinjaTrader's IBKR connection should use a distinct client ID (e.g. 20)
# so both can connect to the same IB Gateway simultaneously.

# Reconnect backoff
INITIAL_RECONNECT_DELAY = 2.0
MAX_RECONNECT_DELAY = 60.0

# V4.1.10: Stuck-reconnect auto-recovery.
# After N consecutive failed reconnects (~5 minutes at 60s delay), restart
# the IBKR Gateway container to clear wedged clientId slots. See incident
# 2026-04-10: the gateway's 09:00 UTC daily restart left clientId=10
# registered as "in use," causing 22 hours of silent reconnect failures.
STUCK_RECONNECT_THRESHOLD = 5

# Issue #309: live_bars instrumentation.
# Tag stamped on every live_bars row so the diff script can attribute
# observed drift to a specific deploy. Bump on any change to the writer
# semantics or the bar-arrival timing path.
LIVE_BARS_WRITER_VERSION = "v5.2.6-live-bars-completed"

# Historical subscription loads are useful for filling context, but their
# database write time is not evidence that each old bar was observed live near
# its close.  Keep a distinct tag so the first real-time completion callback can
# replace that placeholder without refreshing an already-attested live row on a
# duplicate callback/reconnect.
LIVE_BARS_HISTORICAL_VERSION = "v5.2.5-live-bars-historical"

# #1988: this version could stamp the newly-opened bar at minute rollover,
# before the bar had completed.  A corrected completion callback may replace
# one of those rows only when its timestamp proves that exact failure
# (captured_at earlier than bar_start + one minute).  This bounded exception
# repairs a rollout/reconnect collision without rewriting timely legacy proof.
# Already-snapshotted historical rows stay degraded: changing their capture
# time after the fact would fabricate provenance, while replacing their OHLCV
# could destroy the final signal-evaluation snapshot.
LIVE_BARS_BUGGY_WRITER_VERSION = "v5.2.5-live-bars-instr"

# The pre-#1975 writer used one tag for historical and live rows, then the close
# snapshot overwrote it.  A live completion callback may repair those legacy
# rows only when their stored lag already violates the attestation contract.
# Timely legacy rows remain immutable.
LIVE_BARS_LEGACY_WRITER_VERSION = "v5.2.4-live-bars-instr"
LIVE_BARS_LEGACY_SNAPSHOT_VERSION = "v5.2.4-live-bars-session-snapshot"

# Allow operators to disable the writer at runtime without redeploying
# (e.g. if PG load becomes a concern). Defaults to enabled.
LIVE_BARS_WRITER_ENABLED = os.environ.get("LIVE_BARS_WRITER_ENABLED", "1") != "0"

# Issue #1694: bounded audit-write queue so keepUpToDate callbacks never block
# the event loop on Postgres. Overflow drops the oldest batch.
LIVE_BARS_QUEUE_MAX = 64

# 1m bars are the only granularity the IBKR feed produces directly. Higher
# timeframes are derived via pandas resample at signal-eval time. The
# `timeframe` column in live_bars is reserved for forward-compat.
_LIVE_BARS_TIMEFRAME = "1m"

# Issue #370: session-close snapshot writer version tag. Distinct from the
# intraday writer version so the diff/audit script can tell apart a row that
# was last touched by the original-print intraday path vs. the end-of-session
# snapshot (which reflects accumulated IBKR revisions / refills — i.e. exactly
# what the executor's signal evaluation saw via md_feed.get_bars()).
LIVE_BARS_SNAPSHOT_VERSION = "v5.2.5-live-bars-session-snapshot"


# Issue #2083: fallback finality grace for a trailing bar with no successor
# (overridden by Settings.ralph_ibkr_bar_final_grace_seconds).
DEFAULT_BAR_FINAL_GRACE_SECONDS = 10.0
# Security review (#2112): an out-of-range grace either reintroduces the
# provisional-bar bug (too small) or stalls thin-instrument decisions (too
# large). Clamp to this window; never silently accept outside it.
MIN_BAR_FINAL_GRACE_SECONDS = 2.0
MAX_BAR_FINAL_GRACE_SECONDS = 30.0
_grace_clamp_logged_for: set = set()

# Rate limit for malformed-bar warnings from the keepUpToDate callback, which
# can fire several times per second per instrument.
MALFORMED_BAR_LOG_INTERVAL_SECONDS = 60.0


def _bar_final_grace_seconds() -> float:
    """Configured ``ralph_ibkr_bar_final_grace_seconds``, validated and clamped.

    * Invalid (missing setting, MagicMock from a polluted test module, bool,
      non-number, NaN/inf) → the 10s default.
    * Out of range → clamped to [2s, 30s] with a one-time warning per value.
    """
    try:
        from src.config import get_settings

        value = getattr(
            get_settings(),
            "ralph_ibkr_bar_final_grace_seconds",
            DEFAULT_BAR_FINAL_GRACE_SECONDS,
        )
    except Exception:
        return DEFAULT_BAR_FINAL_GRACE_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_BAR_FINAL_GRACE_SECONDS
    value = float(value)
    if not math.isfinite(value):
        return DEFAULT_BAR_FINAL_GRACE_SECONDS
    clamped = min(max(value, MIN_BAR_FINAL_GRACE_SECONDS), MAX_BAR_FINAL_GRACE_SECONDS)
    if clamped != value and value not in _grace_clamp_logged_for:
        _grace_clamp_logged_for.add(value)
        log.warning(
            "ibkr_bar_final_grace_clamped: configured=%s clamped=%s range=[%s,%s]",
            value, clamped, MIN_BAR_FINAL_GRACE_SECONDS, MAX_BAR_FINAL_GRACE_SECONDS,
        )
    return clamped


def _drop_provisional_trailing_bar(bars: list[dict], now_utc: datetime) -> list[dict]:
    """Issue #2083: the single bar-finality rule for signal-facing reads.

    Shared by ``IBKRFeed.get_bars`` (default ``include_in_progress=False``) and
    the session-close ``snapshot_md_feed_to_live_bars`` so both always agree.

    A buffered 1m bar is FINAL iff a successor bar has been appended after it.
    Every bar except the newest therefore qualifies — and ``_on_bar_update``
    guarantees those carry IBKR's final values (the completed bar delivered
    with ``has_new_bar`` overwrites its buffered intra-bar copy).

    The newest bar has no successor yet. IBKR keepUpToDate keeps revising bar T
    for a few seconds after T+60s and delivers its final value only together
    with the successor, so wall-clock ≥ T+60s is NOT proof of finality (the
    2026-10-01 strategy-913 entry was decided on such a provisional close).
    Fallback for thin instruments where no successor may arrive: the trailing
    bar is accepted once wall-clock ≥ T + 60s + grace.

    Finality is decided on the NORMALIZED series (see ``_normalize_bar_series``):
    after a reconnect/reload the raw buffer may hold the same minute twice, and
    dropping only the raw last record could leave an OLDER provisional copy of
    the trailing minute visible once ``get_bars`` dedups (#2083 review).

    Returns a new normalized list, possibly minus its trailing bar. Never
    mutates the input and never raises on a record with an invalid timestamp
    (such records are ignored).
    """
    bars = _normalize_bar_series(bars)
    if not bars:
        return bars
    last_ts = _bar_ts(bars[-1])
    final_after_s = 60.0 + _bar_final_grace_seconds()
    if (now_utc - last_ts).total_seconds() < final_after_s:
        return bars[:-1]
    return bars


def _strict_float(value) -> float:
    """Float from a real number only (int/float/numpy number); strings, bools
    and None raise — a broker field must not be coerced from text."""
    if isinstance(value, bool) or isinstance(value, (str, bytes)) or value is None:
        raise TypeError(f"non-numeric field {type(value).__name__}")
    return float(value)


def _valid_bar_ts(ts) -> Optional[datetime]:
    """UTC-naive ``datetime`` for a bar timestamp, or None if it is not a real
    datetime (None, NaT, wrong type). tz-aware values are converted to UTC."""
    if ts is None:
        return None
    try:
        if pd.isna(ts):
            return None
    except (TypeError, ValueError):
        return None
    if isinstance(ts, pd.Timestamp):
        ts = ts.to_pydatetime()
    if not isinstance(ts, _DATETIME_CLS):
        return None
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts


def _bar_ts(bar: dict) -> Optional[datetime]:
    """Bar timestamp as a UTC-naive ``datetime``; None if missing/invalid."""
    if not isinstance(bar, dict):
        return None
    return _valid_bar_ts(bar.get("timestamp"))


def _normalize_bar_series(bars: list[dict]) -> list[dict]:
    """One bar per timestamp, ascending; the LAST-appended copy wins.

    ``keep=last`` matches ``get_bars``' existing DataFrame dedup, so this only
    moves that normalization ahead of the finality decision. Records whose
    timestamp is not a real datetime are dropped (never raise). Fast path: an
    already strictly-increasing, all-valid buffer (the steady state) is
    returned as a shallow copy without rebuilding.
    """
    prev = None
    for bar in bars:
        ts = _bar_ts(bar)
        if ts is None or (prev is not None and ts <= prev):
            break
        prev = ts
    else:
        return list(bars)
    latest: dict[datetime, dict] = {}
    for bar in bars:
        ts = _bar_ts(bar)
        if ts is not None:
            latest[ts] = bar
    return [latest[ts] for ts in sorted(latest)]


def _in_ibkr_maintenance_window() -> bool:
    """True if the current time falls inside the IBKR Gateway nightly
    maintenance window (23:45–00:15 ET).

    Brief disconnects during this window are expected as IBKR cycles
    internal state. Auto-restart should be skipped so we don't thrash
    the container while the gateway is doing its own housekeeping.
    """
    now_et = datetime.now(ZoneInfo("America/New_York"))
    if now_et.hour == 23 and now_et.minute >= 45:
        return True
    if now_et.hour == 0 and now_et.minute <= 15:
        return True
    return False

class IBKRFeed:
    """IBKR market data feed via IB Gateway.

    Provides the same interface as MarketDataWebSocket so the executor
    can swap data sources without changing signal generation logic.
    """

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        client_id: int = DEFAULT_CLIENT_ID,
    ):
        self.host = host
        self.port = port
        self.client_id = client_id

        self._ib = IB()
        self._running = False

        # Instruments to subscribe to (set by executor before connect)
        self._instruments: list[str] = []

        # Qualified IBKR contracts: instrument_id -> Contract
        self._contracts: dict[str, Contract] = {}

        # Bar buffers: instrument_id -> list of bar dicts
        self._bars: dict[str, list[dict]] = defaultdict(list)

        # Track which instruments have finished receiving history
        self._history_complete: set[str] = set()

        # Active bar subscriptions for cleanup
        self._bar_subscriptions: list = []

        # V4.1.5: Bar staleness tracking — monotonic timestamp of last update per instrument
        self._last_bar_update: dict[str, float] = {}

        # V4.1.10: Stuck-reconnect tracking.
        # _last_successful_connect is set after a full qualify+subscribe cycle
        # (not just after connectAsync), so it reflects a usable feed, not a
        # bare TCP handshake. None until the first successful connection.
        self._last_successful_connect: Optional[float] = None
        self._consecutive_connect_failures: int = 0

        # #1685: retain provider outages as coverage provenance. Historical
        # replay on reconnect normally fills them; any residual missing minute
        # that overlaps one of these intervals is a known feed gap, not a
        # legitimate sparse/no-trade minute.
        self._feed_gap_started_at: Optional[datetime] = None
        self._known_feed_gaps: list[tuple[datetime, datetime]] = []

        # #1694: off-loop live_bars audit writer. Callbacks enqueue; a single
        # drain task writes one batch at a time via asyncio.to_thread.
        self._live_bars_queue: deque = deque()
        self._live_bars_backlog: int = 0
        self._live_bars_overflow_count: int = 0
        self._live_bars_drain_task: Optional[asyncio.Task] = None

    def _begin_feed_gap(self) -> None:
        if self._feed_gap_started_at is None:
            self._feed_gap_started_at = datetime.now(timezone.utc).replace(
                second=0, microsecond=0, tzinfo=None
            )

    def _end_feed_gap(self) -> None:
        if self._feed_gap_started_at is None:
            return
        ended = datetime.now(timezone.utc).replace(
            second=0, microsecond=0, tzinfo=None
        ) + pd.Timedelta(minutes=1)
        if ended > self._feed_gap_started_at:
            self._known_feed_gaps.append((self._feed_gap_started_at, ended))
            self._known_feed_gaps = self._known_feed_gaps[-64:]
        self._feed_gap_started_at = None

    def set_instruments(self, instrument_ids: list[str]) -> None:
        """Set the instruments to subscribe to.

        Call before connect(). Instrument IDs use .v.0 format (e.g., 'ES.v.0').
        """
        self._instruments = instrument_ids

    def get_bars(
        self,
        instrument_id: str,
        limit: int = 500,
        include_in_progress: bool = False,
    ) -> pd.DataFrame:
        """Get the latest bars for an instrument as a DataFrame.

        Returns DataFrame with columns: Open, High, Low, Close, Volume
        Index: DatetimeIndex (UTC-naive, matching MarketDataWebSocket format)

        Issue #243 (V4.1.41): Excludes the in-progress 1-minute bar by default.

        The ib_async ``keepUpToDate=True`` subscription pushes intra-bar updates
        for the most recent bar via ``_on_bar_update(has_new_bar=False)``,
        which overwrites ``buf[-1]`` tick-by-tick with the partially-formed
        bar. Returning that bar lets the executor evaluate strategy signals on
        OHLC values that fluctuate every second — and an in-progress 5-minute
        resampled bar (4 of 5 expected 1m bars present) can momentarily
        breach a Bollinger band, producing a phantom ``entry_short`` signal
        that vanishes once the bar completes. The backtester only ever sees
        completed bars, so this is pure live-vs-backtest divergence.

        Completion rule (issue #2083, supersedes the original T+60s rule): a
        1m bar timestamped ``T`` covers ``[T, T+60s)``, but IBKR keeps revising
        it for a few seconds after T+60s and delivers its FINAL value together
        with the successor bar. The trailing bar is therefore returned only
        once a successor has been appended — or, fallback for thin
        instruments, once wall-clock ≥ T+60s+``ralph_ibkr_bar_final_grace_seconds``.
        See ``_drop_provisional_trailing_bar``.

        Set ``include_in_progress=True`` only for diagnostic/monitoring code
        that needs the current tick (e.g., stale-bar watchdog, price-lookup
        for exit fills). Signal generation MUST use the default
        ``include_in_progress=False``.
        """
        bars = self._bars.get(instrument_id, [])
        if not bars:
            return pd.DataFrame()

        # V4.1.41 (issue #243): drop the in-progress bar before honoring `limit`.
        # Otherwise `bars[-limit:]` may include the partial bar AND silently
        # short the caller by one completed bar (limit=500 -> 499 completed).
        # Issue #2083: finality is decided by the shared helper (successor
        # appended, or T+60s+grace fallback) — identical to the snapshot writer.
        if not include_in_progress and bars:
            bars = _drop_provisional_trailing_bar(bars, self._now_utc_naive())
            if not bars:
                return pd.DataFrame()

        recent = bars[-limit:]

        records = []
        for bar in recent:
            records.append({
                "datetime": bar["timestamp"],
                "Open": bar["open"],
                "High": bar["high"],
                "Low": bar["low"],
                "Close": bar["close"],
                "Volume": bar["volume"],
            })

        df = pd.DataFrame(records)
        if df.empty:
            return df

        df.set_index("datetime", inplace=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep="last")]
        active_gaps = list(self._known_feed_gaps)
        if self._feed_gap_started_at is not None:
            active_gaps.append(
                (
                    self._feed_gap_started_at,
                    datetime.now(timezone.utc).replace(tzinfo=None),
                )
            )
        return attach_cme_coverage_provenance(
            df, instrument_id, known_feed_gaps=active_gaps
        )

    def is_ready(self, instrument_id: str) -> bool:
        """Check if an instrument has enough historical bars for signal generation."""
        return (
            instrument_id in self._history_complete
            and len(self._bars.get(instrument_id, [])) >= 50
        )

    @staticmethod
    def _check_gateway_health(port: int = DEFAULT_PORT, threshold: int = 10) -> bool:
        """Check for CLOSE-WAIT zombie connections on the IBKR Gateway port.

        Returns True if healthy, False if CLOSE-WAIT count exceeds threshold.
        V4.1.8: Prevents connection failures from zombie socket saturation.
        """
        import subprocess
        try:
            result = subprocess.run(
                ["ss", "-tn", "state", "close-wait", f"dst :{port}"],
                capture_output=True, text=True, timeout=5,
            )
            close_wait_count = len([
                l for l in result.stdout.strip().splitlines()
                if l.strip() and not l.startswith("State") and not l.startswith("Recv-Q")
            ])
            if close_wait_count > 0:
                log.warning("ibkr_close_wait_detected: count=%d threshold=%d", close_wait_count, threshold)
            if close_wait_count >= threshold:
                return False
            return True
        except Exception as e:
            log.warning("ibkr_health_check_failed: %s", e)
            return True  # Assume healthy if check fails

    @staticmethod
    def _restart_gateway(container_name: str = "ib-gateway") -> bool:
        """Restart the IBKR Gateway Docker container to clear zombie connections."""
        import subprocess
        try:
            log.warning("ibkr_gateway_restart: clearing CLOSE-WAIT zombies by restarting %s", container_name)
            result = subprocess.run(
                ["docker", "restart", container_name],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                log.info("ibkr_gateway_restarted: container=%s", container_name)
                return True
            else:
                log.error("ibkr_gateway_restart_failed: %s", result.stderr.strip())
                return False
        except Exception as e:
            log.error("ibkr_gateway_restart_error: %s", e)
            return False

    async def connect(self) -> None:
        """Connect to IB Gateway and subscribe to market data.

        This coroutine runs indefinitely (until stop() is called).
        Handles reconnection with exponential backoff.
        """
        self._running = True
        reconnect_delay = INITIAL_RECONNECT_DELAY

        # V4.1.8: Check for CLOSE-WAIT zombie saturation before connecting
        if not self._check_gateway_health(self.port):
            if self._restart_gateway():
                await asyncio.sleep(15)  # Wait for gateway to accept connections

        while self._running:
            try:
                log.info(
                    "ibkr_connecting: host=%s port=%d client_id=%d",
                    self.host, self.port, self.client_id,
                )

                await self._ib.connectAsync(
                    self.host, self.port, clientId=self.client_id
                )

                log.info("ibkr_connected: server_version=%s", self._ib.client.serverVersion())

                # Qualify contracts and subscribe to bars
                await self._qualify_and_subscribe()

                # V4.1.10: Mark successful connection AFTER qualify+subscribe
                # completes, not just after the bare TCP handshake. This ensures
                # _last_successful_connect reflects a usable feed, not a slot
                # that will immediately reject the next request.
                self._last_successful_connect = _time.monotonic()
                self._consecutive_connect_failures = 0
                self._end_feed_gap()

                # Reset reconnect delay on successful connection
                reconnect_delay = INITIAL_RECONNECT_DELAY

                # Run the event loop — ib_async handles message processing internally.
                # We just need to keep the connection alive and detect disconnects.
                while self._running and self._ib.isConnected():
                    await asyncio.sleep(1)

                if self._running:
                    self._begin_feed_gap()
                    log.warning("ibkr_disconnected: will reconnect")

            except ConnectionRefusedError:
                if self._running:
                    self._begin_feed_gap()
                    self._consecutive_connect_failures += 1
                    log.warning(
                        "ibkr_connection_refused: host=%s port=%d — is IB Gateway running? (consecutive=%d)",
                        self.host, self.port, self._consecutive_connect_failures,
                    )
            except asyncio.TimeoutError:
                if self._running:
                    self._begin_feed_gap()
                    self._consecutive_connect_failures += 1
                    log.warning(
                        "ibkr_connection_timeout (consecutive=%d)",
                        self._consecutive_connect_failures,
                    )
            except Exception as e:
                if self._running:
                    self._begin_feed_gap()
                    self._consecutive_connect_failures += 1
                    log.error(
                        "ibkr_error: %s (consecutive=%d)",
                        str(e), self._consecutive_connect_failures,
                    )
            finally:
                self._cleanup_subscriptions()
                if self._ib.isConnected():
                    self._ib.disconnect()

            if self._running:
                # V4.1.10: Self-healing — if we've been failing for ~5 minutes
                # straight, the gateway's clientId slot is likely wedged (see
                # incident 2026-04-10). Restart the container to clear it.
                # Skip during the 23:45-00:15 ET nightly maintenance window
                # where brief disconnects are expected.
                if self._consecutive_connect_failures >= STUCK_RECONNECT_THRESHOLD:
                    if _in_ibkr_maintenance_window():
                        log.warning(
                            "ibkr_stuck_reconnecting_during_maintenance: failures=%d "
                            "— skipping auto-restart (23:45-00:15 ET window)",
                            self._consecutive_connect_failures,
                        )
                    else:
                        log.error(
                            "ibkr_stuck_reconnecting: failures=%d — auto-restarting gateway",
                            self._consecutive_connect_failures,
                        )
                        if self._restart_gateway():
                            # Reset so we don't thrash: give the fresh gateway
                            # a full THRESHOLD cycles to prove it before
                            # restarting again.
                            self._consecutive_connect_failures = 0
                            await asyncio.sleep(15)  # Wait for gateway startup

                log.info("ibkr_reconnecting: delay=%ss", reconnect_delay)
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, MAX_RECONNECT_DELAY)

    async def _qualify_and_subscribe(self) -> None:
        """Qualify IBKR contracts and subscribe to historical + live bars."""
        for instrument_id in self._instruments:
            mapping = INSTRUMENT_MAP.get(instrument_id)
            if mapping is None:
                log.error("ibkr_unknown_instrument: %s — no IBKR mapping", instrument_id)
                continue

            symbol, exchange = mapping

            # Create a continuous front-month futures contract
            contract = ContFuture(symbol=symbol, exchange=exchange)

            try:
                # Qualify: resolves to the specific front-month contract
                qualified = await self._ib.qualifyContractsAsync(contract)
                if not qualified or qualified[0] is None:
                    log.error(
                        "ibkr_qualify_failed: instrument=%s symbol=%s exchange=%s",
                        instrument_id, symbol, exchange,
                    )
                    continue

                resolved = qualified[0]
                if not hasattr(resolved, 'symbol') or not resolved.symbol:
                    log.error(
                        "ibkr_qualify_empty: instrument=%s — resolved contract has no symbol",
                        instrument_id,
                    )
                    continue
                self._contracts[instrument_id] = resolved
                log.info(
                    "ibkr_contract_qualified: instrument=%s -> %s %s exp=%s",
                    instrument_id, resolved.symbol, resolved.exchange,
                    resolved.lastTradeDateOrContractMonth,
                )

                # Request historical bars with keepUpToDate for live streaming
                # Use the async variant to avoid event loop conflicts
                bars = await self._ib.reqHistoricalDataAsync(
                    resolved,
                    endDateTime="",
                    durationStr="3 D",  # ~500 1-min bars across trading hours
                    barSizeSetting="1 min",
                    whatToShow="TRADES",
                    useRTH=False,  # Include extended/overnight hours
                    keepUpToDate=True,
                )

                if bars is not None:
                    # Register the update callback
                    bars.updateEvent += lambda b, has_new, inst=instrument_id: (
                        self._on_bar_update(inst, b, has_new)
                    )

                    self._bar_subscriptions.append(bars)

                    # Process initial historical bars
                    self._process_historical_bars(instrument_id, bars)
                else:
                    log.error(
                        "ibkr_no_bars: instrument=%s — reqHistoricalData returned None",
                        instrument_id,
                    )

            except Exception as e:
                log.error(
                    "ibkr_subscribe_failed: instrument=%s error=%s",
                    instrument_id, str(e),
                )

    def _safe_bar_dict(self, instrument_id: str, bar, context: str) -> Optional[dict]:
        """``_bar_to_dict`` + validation; None (with a rate-limited warning) for
        a malformed broker bar.

        Security review (#2112): a broker bar whose timestamp is not a real
        datetime (None, NaT, wrong type) or whose OHLC is not finite must never
        enter the signal-evaluation buffer — it would poison ordering /
        finality comparisons or feed NaN/inf into indicators. Finiteness reuses
        the live_bars writer's ``_live_bar_violations`` predicate; OHLC
        *ordering* is deliberately NOT enforced here (the buffer has always
        carried IBKR's values verbatim; the audit writer still rejects them).
        """
        try:
            # #2112 r2: gate the ORIGINAL broker type before _bar_to_dict's
            # permissive pd.Timestamp() coercion (which would turn a bare
            # int/float epoch or an arbitrary string into a plausible-looking
            # timestamp). ib_async yields datetime (intraday) or date (daily
            # bars); pd.Timestamp is a datetime subclass.
            raw_ts = getattr(bar, "date", None)
            if not isinstance(raw_ts, (_DATETIME_CLS, _date_cls)) or isinstance(raw_ts, bool):
                raise ValueError(f"unsupported timestamp type {type(raw_ts).__name__}")
            d = self._bar_to_dict(bar)
            ts = _valid_bar_ts(d.get("timestamp"))
            if ts is None:
                raise ValueError(f"invalid timestamp {d.get('timestamp')!r}")
            o, h, l, c = (_strict_float(getattr(bar, k)) for k in ("open", "high", "low", "close"))
            if "nonfinite_ohlc" in self._live_bar_violations(o, h, l, c, 0):
                raise ValueError(f"nonfinite ohlc o={o} h={h} l={l} c={c}")
            vol = _strict_float(getattr(bar, "volume"))
            if not math.isfinite(vol):
                raise ValueError(f"nonfinite volume {vol}")
            # Store the VALIDATED numeric values, never the broker's originals.
            d.update(timestamp=ts, open=o, high=h, low=l, close=c, volume=int(vol))
            return d
        except Exception as e:  # noqa: BLE001 — any malformed shape is skipped
            self._warn_malformed_bar(instrument_id, context, e)
            return None

    def _warn_malformed_bar(self, instrument_id: str, context: str, err) -> None:
        """Rate-limited (per instrument) warning for skipped malformed bars."""
        state = self.__dict__.setdefault("_malformed_bar_log", {})
        now = _time.monotonic()
        last, suppressed = state.get(instrument_id, (None, 0))
        if last is not None and now - last < MALFORMED_BAR_LOG_INTERVAL_SECONDS:
            state[instrument_id] = (last, suppressed + 1)
            return
        state[instrument_id] = (now, 0)
        log.warning(
            "ibkr_malformed_bar_skipped: instrument=%s context=%s err=%s "
            "suppressed_since_last=%d",
            instrument_id, context, err, suppressed,
        )

    @staticmethod
    def _rejected_bar_minute(raw_bar) -> Optional[datetime]:
        """Minute (UTC-naive) a rejected broker bar refers to, or None when its
        raw timestamp is not a real datetime/date and so cannot name it."""
        raw_ts = getattr(raw_bar, "date", None)
        if not isinstance(raw_ts, (_DATETIME_CLS, _date_cls)) or isinstance(raw_ts, bool):
            return None
        try:
            return _valid_bar_ts(pd.Timestamp(raw_ts))
        except Exception:  # noqa: BLE001
            return None

    def _drop_rejected_completed_minute(
        self, instrument_id: str, buf: list, raw_bar, current_ts: Optional[datetime]
    ) -> None:
        """Remove buffered copies of a minute whose final bar failed validation.

        The minute is named from the raw broker timestamp when that is a real
        datetime/date. If the timestamp itself is unusable, the minute cannot
        be named; then the newest buffered bar is removed iff it is older than
        the incoming successor — exactly the bar the successor would otherwise
        promote to final (fail closed). Searches back like the write-back does
        and never reorders.
        """
        minute = self._rejected_bar_minute(raw_bar)
        removed = 0
        if minute is None:
            last_ts = _bar_ts(buf[-1]) if buf else None
            if last_ts is not None and (current_ts is None or last_ts < current_ts):
                minute = last_ts
                buf.pop()
                removed = 1
        else:
            for i in range(len(buf) - 1, max(len(buf) - 16, -1), -1):
                if _bar_ts(buf[i]) == minute:
                    del buf[i]
                    removed += 1
        if removed:
            log.warning(
                "ibkr_rejected_completed_bar_removed: instrument=%s minute=%s removed=%d",
                instrument_id, minute, removed,
            )

    def _append_bar(self, instrument_id: str, bar_dict: dict) -> list:
        """Append to the instrument buffer and enforce MAX_BARS_PER_INSTRUMENT.

        Returns the (possibly reassigned) live buffer so callers holding a
        local alias stay consistent with ``self._bars[instrument_id]``.
        """
        buf = self._bars[instrument_id]
        buf.append(bar_dict)
        if len(buf) > MAX_BARS_PER_INSTRUMENT:
            buf = buf[-MAX_BARS_PER_INSTRUMENT:]
            self._bars[instrument_id] = buf
        return buf

    def _process_historical_bars(self, instrument_id: str, bars: list) -> None:
        """Process the initial historical bar load."""
        buf = self._bars[instrument_id]

        # Issue #309: capture historical bars to live_bars too. The PK
        # ON CONFLICT DO NOTHING means re-runs across restarts/reconnects
        # are no-ops; the FIRST historical load after live_bars goes live
        # populates the past ~2000 bars of trailing context.
        # #2112: malformed broker bars are skipped before any buffer mutation.
        records: list[dict] = []
        rejected_minutes: set = set()
        for bar in bars:
            d = self._safe_bar_dict(instrument_id, bar, "historical")
            if d is not None:
                records.append(d)
            else:
                # #2112 r3: a rejected reloaded minute must not let a retained
                # (possibly provisional) buffer copy survive the merge — drop
                # it so the minute stays a coverage gap (#578/#1685). A record
                # whose timestamp cannot name its minute is simply skipped.
                minute = self._rejected_bar_minute(bar)
                if minute is not None:
                    rejected_minutes.add(minute)
        if rejected_minutes:
            # A valid reloaded copy of the same minute still wins.
            rejected_minutes -= {r["timestamp"] for r in records}
        if rejected_minutes:
            kept = [b for b in buf if _bar_ts(b) not in rejected_minutes]
            log.warning(
                "ibkr_rejected_historical_minutes_removed: instrument=%s minutes=%d "
                "buffer_rows_removed=%d",
                instrument_id, len(rejected_minutes), len(buf) - len(kept),
            )
            buf = kept

        # #2083 review: a reconnect reload overlaps the retained buffer. Merge
        # by timestamp (the reloaded copy — newer data — wins) instead of
        # blindly appending, so the buffer stays one-bar-per-minute ascending:
        # buf[-1] is then truly the newest minute (has_new_bar write-back and
        # the finality rule rely on that) and duplicates don't eat the
        # MAX_BARS_PER_INSTRUMENT budget.
        merged = _normalize_bar_series(list(buf) + records)

        # Trim to max size
        if len(merged) > MAX_BARS_PER_INSTRUMENT:
            merged = merged[-MAX_BARS_PER_INSTRUMENT:]
        self._bars[instrument_id] = merged

        self._history_complete.add(instrument_id)
        self._last_bar_update[instrument_id] = _time.monotonic()
        log.info(
            "ibkr_bars_loaded: instrument=%s bars=%d",
            instrument_id, len(self._bars[instrument_id]),
        )

        # Bulk write historical bars to live_bars (best-effort, non-blocking).
        if records:
            self._record_live_bars(instrument_id, records, source="historical")

    def _on_bar_update(self, instrument_id: str, bars: list, has_new_bar: bool) -> None:
        """Callback for real-time bar updates from keepUpToDate.

        #2112: never raises — one bad bar must not break the ib_async callback.
        """
        try:
            self._apply_bar_update(instrument_id, bars, has_new_bar)
        except Exception:  # noqa: BLE001
            log.exception(
                "ibkr_bar_update_failed: instrument=%s has_new_bar=%s",
                instrument_id, has_new_bar,
            )

    def _apply_bar_update(self, instrument_id: str, bars: list, has_new_bar: bool) -> None:
        if not bars:
            return

        if has_new_bar:
            # ib_async sets has_new_bar=True when a NEW in-progress bar is
            # appended. bars[-2] is therefore the bar that just completed;
            # bars[-1] is the newly-opened minute. Persisting bars[-1] stamps
            # captured_at near bar START and makes the audit correctly reject
            # the row as capture_before_bar_completed (#1988).
            completed_dict = (
                self._safe_bar_dict(instrument_id, bars[-2], "completed")
                if len(bars) >= 2 else None
            )
            current_bar_dict = self._safe_bar_dict(instrument_id, bars[-1], "current")
            if current_bar_dict is not None:
                # Freshness only for a usable bar (unchanged for valid bars).
                self._last_bar_update[instrument_id] = _time.monotonic()
            buf = self._bars[instrument_id]

            # Issue #2083: the completed bar arrives here with IBKR's FINAL
            # values, which can differ from the last intra-bar update the
            # buffer holds (strategy 913: buffered close 4201.6, final 4201.4).
            # Write it back BEFORE appending the successor so the buffer holds
            # final values for every completed bar — that is what makes
            # "has a successor" a valid finality proof in get_bars().
            if completed_dict is None and len(bars) >= 2:
                # #2112 r2: IBKR's final value for this minute was rejected.
                # The buffered copy is provisional; appending the successor
                # would promote it to "final". Remove it so the minute is a
                # gap the #578/#1685 coverage logic treats as incomplete.
                self._drop_rejected_completed_minute(
                    instrument_id, buf, bars[-2],
                    current_bar_dict["timestamp"] if current_bar_dict else None,
                )
            if completed_dict is not None:
                completed_ts = completed_dict["timestamp"]
                last_ts = _bar_ts(buf[-1]) if buf else None
                if last_ts is None or last_ts < completed_ts:
                    # The buffer never saw this minute (e.g. no intra-bar
                    # update reached us); add it so it isn't a silent hole.
                    buf = self._append_bar(instrument_id, completed_dict)
                else:
                    # Overwrite the LAST copy of this minute in place (the
                    # copy normalization keeps — keep=last). Normally that is
                    # buf[-1]; after a reload it may sit a few rows back. No
                    # match → never insert into or reorder settled history.
                    for i in range(len(buf) - 1, max(len(buf) - 16, -1), -1):
                        if _bar_ts(buf[i]) == completed_ts:
                            buf[i] = completed_dict
                            break

            if current_bar_dict is not None:
                if buf and _bar_ts(buf[-1]) == current_bar_dict["timestamp"]:
                    buf[-1] = current_bar_dict  # never duplicate the open minute
                else:
                    buf = self._append_bar(instrument_id, current_bar_dict)

            # Issue #309/#1988: write the just-completed 1m bar to live_bars,
            # never the newly-opened incomplete bar.
            # This is the steady-state arrival path — one DB upsert per
            # (instrument, minute). Idempotent via PK ON CONFLICT DO NOTHING.
            if completed_dict is not None:
                self._record_live_bars(
                    instrument_id,
                    [dict(completed_dict)],
                    source="live",
                )
        else:
            # Update to the current (incomplete) bar — update last entry
            bar_dict = self._safe_bar_dict(instrument_id, bars[-1], "intrabar")
            if bar_dict is None:
                return
            buf = self._bars[instrument_id]
            last_ts = _bar_ts(buf[-1]) if buf else None
            if last_ts is None or last_ts < bar_dict["timestamp"]:
                # #2083 review: a newer minute than buf[-1] must be appended,
                # never written over a different (completed) minute.
                self._append_bar(instrument_id, bar_dict)
            elif last_ts == bar_dict["timestamp"]:
                buf[-1] = bar_dict
            # else: an update for a minute OLDER than buf[-1] — ignore rather
            # than clobber the newer bar.

    @staticmethod
    def _bar_to_dict(bar: BarData) -> dict:
        """Convert an ib_async BarData to our internal dict format.

        Timestamps are normalized to **UTC-naive** to match the rest of the
        live executor (`_ensure_tz_naive_utc`) and the existing comparison
        path in :meth:`get_stale_instruments`.

        Issue #218: IBKR returns tz-aware bar timestamps in the *exchange*
        timezone (CME → US/Central). Previously we stripped ``tzinfo`` via
        ``replace(tzinfo=None)`` without converting first, producing a naive
        Central-clock timestamp that the staleness watchdog compared against
        naive UTC ``now`` — bars looked ~5 hours stale on every fetch and
        the watchdog resubscribed in a loop. Fix: convert to UTC *before*
        stripping ``tzinfo``.
        """
        # bar.date is a datetime object from ib_async
        ts = bar.date
        if hasattr(ts, "timestamp"):
            # datetime: convert to UTC before stripping tzinfo
            if ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            # pd.Timestamp / date-only: tz_convert preserves UTC semantics
            ts = pd.Timestamp(ts)
            if ts.tzinfo is not None:
                ts = ts.tz_convert("UTC").tz_localize(None)
            else:
                ts = ts.tz_localize(None)

        return {
            "timestamp": ts,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": int(bar.volume),
        }

    def _record_live_bars(
        self,
        instrument_id: str,
        records: list[dict],
        source: str = "live",
    ) -> None:
        """Issue #309: write captured bars to the `live_bars` table.

        Best-effort, non-blocking, idempotent. The signal-evaluation path
        does NOT consume this table — it remains a write-through audit
        ledger for post-hoc drift diffing against the parquet cache.

        Parameters
        ----------
        instrument_id
            Ralph canonical instrument id (e.g. "NQ.v.0"). Stored verbatim.
        records
            List of bar dicts as produced by ``_bar_to_dict`` —
            keys: ``timestamp``, ``open``, ``high``, ``low``, ``close``, ``volume``.
            ``timestamp`` is UTC-naive ``datetime``.
        source
            Free-form tag for the log line ("historical" | "live"). Used to
            diagnose write-rate spikes (historical replays write hundreds of
            rows at once; live writes write one row per minute per instrument).

        Failure semantics
        -----------------
        Per feedback_schema_column_existence_vs_population: a DB-side schema
        miss (table does not exist, migration not applied) must NOT crash the
        executor. Log at ``log.error`` so the operator sees the gap, then
        return. Same for transient DB errors — the next bar arrival will
        retry, and historical replays on reconnect fill any gaps.

        Issue #1694: when an event loop is running this enqueues onto a bounded
        deque and a drain task writes via ``asyncio.to_thread``. Sync callers
        (unit tests) still write inline so existing snapshot tests stay green.
        """
        if not LIVE_BARS_WRITER_ENABLED:
            return
        if not records:
            return

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._flush_live_bars_batch(instrument_id, records, source)
            return

        try:
            self._enqueue_live_bars(instrument_id, records, source)
        except Exception as e:
            log.error(
                "live_bars_write_failed: instrument=%s source=%s count=%d err=%s",
                instrument_id, source, len(records), str(e),
            )

    def _enqueue_live_bars(
        self, instrument_id: str, records: list[dict], source: str
    ) -> None:
        """Enqueue one audit batch; drop the oldest if the queue is full."""
        batch = (instrument_id, list(records), source)
        q = self._live_bars_queue
        if len(q) >= LIVE_BARS_QUEUE_MAX:
            dropped_id, dropped_recs, dropped_source = q.popleft()
            self._live_bars_overflow_count += 1
            q.append(batch)
            self._live_bars_backlog = len(q)
            log.warning(
                "live_bars_audit_overflow: dropped=%d backlog=%d overflow_count=%d "
                "instrument=%s source=%s",
                len(dropped_recs),
                self._live_bars_backlog,
                self._live_bars_overflow_count,
                dropped_id,
                dropped_source,
            )
        else:
            q.append(batch)
            self._live_bars_backlog = len(q)
        self._ensure_live_bars_drain_task()

    def _ensure_live_bars_drain_task(self) -> None:
        """Start the single in-flight drain task if it is not already running."""
        task = getattr(self, "_live_bars_drain_task", None)
        if task is not None and not task.done():
            return
        loop = asyncio.get_running_loop()
        self._live_bars_drain_task = loop.create_task(self._drain_live_bars_queue())

    async def _drain_live_bars_queue(self) -> None:
        """Drain queued live_bars batches one at a time off the event loop."""
        try:
            while self._live_bars_queue:
                instrument_id, records, source = self._live_bars_queue.popleft()
                self._live_bars_backlog = len(self._live_bars_queue)
                try:
                    await asyncio.to_thread(
                        self._flush_live_bars_batch, instrument_id, records, source
                    )
                except Exception as e:
                    log.error(
                        "live_bars_write_failed: instrument=%s source=%s count=%d err=%s",
                        instrument_id, source, len(records), str(e),
                    )
        finally:
            self._live_bars_drain_task = None
            if self._live_bars_queue:
                try:
                    self._ensure_live_bars_drain_task()
                except Exception as e:
                    log.error(
                        "live_bars_write_failed: instrument=%s source=%s count=%d err=%s",
                        "queue", "drain-restart", len(self._live_bars_queue), str(e),
                    )

    def _flush_live_bars_batch(
        self,
        instrument_id: str,
        records: list[dict],
        source: str = "live",
    ) -> None:
        """Thread-bound live_bars write (intraday DO NOTHING)."""
        if not records:
            return

        # Import inside the method so unit tests can stub the IBKRFeed
        # without dragging the SQLAlchemy stack into the import graph.
        try:
            from src.database.connection import get_db_bounded
        except Exception as e:  # pragma: no cover — dev-only path
            log.error("live_bars_import_failed: err=%s", str(e))
            return

        try:
            with get_db_bounded() as db:
                rows_attempted, rows_written, rows_malformed = self._write_live_bars_rows(
                    db,
                    instrument_id,
                    records,
                    executor_version=(
                        LIVE_BARS_WRITER_VERSION
                        if source == "live"
                        else LIVE_BARS_HISTORICAL_VERSION
                    ),
                    upsert=False,
                    replace_historical=(source == "live"),
                )

                # Quiet log on the steady-state single-bar path; informative on
                # historical batches, on any duplicate-drop deltas, and whenever
                # a malformed-OHLC bar was skipped (issue #781) so the skip stays
                # visible even on the otherwise-quiet live path.
                if source != "live" or rows_written != rows_attempted or rows_malformed:
                    log.info(
                        "live_bars_written: instrument=%s source=%s "
                        "attempted=%d written=%d duplicates=%d malformed_skipped=%d",
                        instrument_id, source,
                        rows_attempted, rows_written,
                        rows_attempted - rows_written, rows_malformed,
                    )
        except Exception as e:
            log.error(
                "live_bars_write_failed: instrument=%s source=%s count=%d err=%s",
                instrument_id, source, len(records), str(e),
            )

    @staticmethod
    def _normalize_bar_start_utc(ts):
        """Normalize a bar timestamp to a tz-aware UTC datetime for Postgres.

        `_bar_to_dict` produces UTC-naive datetimes. Attach UTC explicitly so
        Postgres TIMESTAMPTZ stores the correct instant — feeding a naive value
        gets coerced via the session's TimeZone setting and silently drifts by
        the dora-host offset.
        """
        if isinstance(ts, datetime) and ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        if isinstance(ts, pd.Timestamp):
            ts = ts.to_pydatetime()
            if ts.tzinfo is None:
                return ts.replace(tzinfo=timezone.utc)
        return ts

    @staticmethod
    def _ohlc_violations(o: float, h: float, l: float, c: float) -> list[str]:
        """Return the ``live_bars_ohlc_ordered`` CHECK predicates this bar breaks.

        Mirrors ``engine/migrations/v5.2.4_live_bars.sql`` EXACTLY:
            low <= open AND low <= close AND high >= open
            AND high >= close AND high >= low
        An empty list means the bar satisfies the ordering constraint. Pure
        ordering only — finiteness/volume live in ``_live_bar_violations``.
        """
        bad: list[str] = []
        if not (l <= o):
            bad.append("low<=open")
        if not (l <= c):
            bad.append("low<=close")
        if not (h >= o):
            bad.append("high>=open")
        if not (h >= c):
            bad.append("high>=close")
        if not (h >= l):
            bad.append("high>=low")
        return bad

    @staticmethod
    def _live_bar_violations(
        o: float, h: float, l: float, c: float, volume: int
    ) -> list[str]:
        """Return EVERY ``live_bars`` CHECK predicate this bar breaks (empty == clean).

        Covers the full CHECK surface of ``engine/migrations/v5.2.4_live_bars.sql``
        so that NO malformed bar reaches ``db.execute`` (issue #781 — a bar that
        passes ordering but violates a SIBLING CHECK, e.g. ``volume >= 0``, would
        otherwise raise ``CheckViolation`` mid-loop and abort the whole batch,
        the exact failure class this fix eliminates):
          * ``live_bars_ohlc_ordered``  → :meth:`_ohlc_violations`
          * ``live_bars_volume_nonneg`` → ``volume >= 0``
          * a finiteness guard — an ``inf`` PASSES every ordering predicate but is
            a garbage DOUBLE PRECISION the audit ledger must never store; ordering
            comparisons on NaN/inf are meaningless, so finiteness is checked first.

        ``live_bars_timeframe_known`` is NOT checked: ``timeframe`` is the
        hardcoded module constant ``_LIVE_BARS_TIMEFRAME`` ('1m'), provably in
        the allowed set, so a check would be dead code.
        """
        bad: list[str] = []
        if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
            bad.append("nonfinite_ohlc")
        else:
            bad.extend(IBKRFeed._ohlc_violations(o, h, l, c))
        if volume < 0:
            bad.append("volume>=0")
        return bad

    def _write_live_bars_rows(
        self,
        db,
        instrument_id: str,
        records: list[dict],
        executor_version: str,
        upsert: bool,
        replace_historical: bool = False,
    ) -> tuple[int, int, int]:
        """Write bar records to `live_bars`, reusing ONE column set + conflict key.

        Historical placeholders use ``DO NOTHING``.  A completed real-time bar
        may replace only a historical placeholder, recording honest row-aligned
        capture provenance.  The issue #370 session-close snapshot updates the
        OHLCV values signal evaluation actually saw while preserving that
        original capture timestamp.  All paths share one column list and
        conflict target.

        A bar whose OHLC ordering violates the ``live_bars_ohlc_ordered`` CHECK
        (issue #781 — the IBKR live feed occasionally emits an inverted/malformed
        NG print) is SKIPPED with a loud ``WARNING`` carrying the offending
        ``open/high/low/close`` + ``bar_start_utc``, rather than inserted raw.
        Inserting it raw raises ``CheckViolation`` which aborts the WHOLE
        ``get_db()`` transaction — dropping every valid sibling bar in the same
        batch and logging only a bare ``ERROR`` with no values. Per-row skip
        keeps the batch's good bars, makes the failure non-silent (greppable
        token + counter), and does NOT fabricate a clamped bar into this audit
        ledger (which is diffed against the parquet cache).

        Returns ``(rows_attempted, rows_affected, rows_malformed)`` where
        ``rows_attempted`` counts only the well-formed rows actually sent to the
        DB (malformed-skipped rows are excluded so the duplicate delta stays
        accurate) and ``rows_malformed`` is the count of skipped bad bars.
        """
        from sqlalchemy import text

        # Identical column list + conflict target for both paths. The ONLY
        # difference is the conflict ACTION.  Snapshot OHLCV revisions must not
        # destroy the original live-capture timestamp: doing so stamps every
        # morning bar at session close and makes exact-source attestation report
        # capture_too_late (#1975).  A live callback may replace only a tagged
        # historical placeholder; duplicate live callbacks leave the first
        # attested capture untouched.
        if upsert:
            conflict_clause = (
                "ON CONFLICT (instrument_id, timeframe, bar_start_utc) "
                "DO UPDATE SET "
                "    open = EXCLUDED.open, "
                "    high = EXCLUDED.high, "
                "    low = EXCLUDED.low, "
                "    close = EXCLUDED.close, "
                "    volume = EXCLUDED.volume, "
                "    executor_version = EXCLUDED.executor_version"
            )
        elif replace_historical:
            conflict_clause = (
                "ON CONFLICT (instrument_id, timeframe, bar_start_utc) "
                "DO UPDATE SET "
                "    open = EXCLUDED.open, "
                "    high = EXCLUDED.high, "
                "    low = EXCLUDED.low, "
                "    close = EXCLUDED.close, "
                "    volume = EXCLUDED.volume, "
                "    captured_at = now(), "
                "    executor_version = EXCLUDED.executor_version "
                "WHERE live_bars.executor_version = :historical_executor_version "
                "   OR (live_bars.executor_version IN "
                "       (:legacy_writer_version, :legacy_snapshot_version) "
                "       AND live_bars.captured_at - live_bars.bar_start_utc "
                "           > INTERVAL '6 minutes') "
                "   OR (live_bars.executor_version = :buggy_writer_version "
                "       AND live_bars.captured_at < "
                "           live_bars.bar_start_utc + INTERVAL '1 minute')"
            )
        else:
            conflict_clause = (
                "ON CONFLICT (instrument_id, timeframe, bar_start_utc) "
                "DO NOTHING"
            )

        stmt = text(
            """
            INSERT INTO live_bars (
                instrument_id, timeframe, bar_start_utc,
                open, high, low, close, volume,
                executor_version
            ) VALUES (
                :instrument_id, :timeframe, :bar_start_utc,
                :open, :high, :low, :close, :volume,
                :executor_version
            )
            """
            + conflict_clause
        )

        rows_attempted = 0
        rows_affected = 0
        rows_malformed = 0
        for rec in records:
            # Issue #781: a single bad bar must NEVER abort the batch. A
            # CheckViolation OR a parse error (None/missing key) raised mid-loop
            # poisons the get_db() transaction and rolls back every valid sibling
            # already written. So we PARSE then VALIDATE the full CHECK surface
            # entirely BEFORE db.execute — no malformed row ever reaches the DB.
            try:
                ts = self._normalize_bar_start_utc(rec["timestamp"])
                # _normalize_bar_start_utc returns a None/non-datetime input
                # UNCHANGED (no raise); a None ts would reach db.execute and trip
                # bar_start_utc TIMESTAMPTZ NOT NULL — another mid-loop abort path.
                # Force it into the parse-guard so it is skipped, not sent.
                if not isinstance(ts, datetime):
                    raise TypeError(f"timestamp not a datetime: {type(ts).__name__}")
                o = float(rec["open"])
                h = float(rec["high"])
                l = float(rec["low"])
                c = float(rec["close"])
                vol = int(rec["volume"])
            except (KeyError, TypeError, ValueError, OverflowError) as e:
                rows_malformed += 1
                log.warning(
                    "live_bars_unparseable_record_skipped: instrument=%s err=%s",
                    instrument_id, e,
                )
                continue

            violations = self._live_bar_violations(o, h, l, c, vol)
            if violations:
                rows_malformed += 1
                log.warning(
                    "live_bars_malformed_ohlc_skipped: instrument=%s "
                    "bar_start_utc=%s open=%s high=%s low=%s close=%s volume=%s "
                    "violated=%s",
                    instrument_id, ts, o, h, l, c, vol, ",".join(violations),
                )
                continue

            result = db.execute(
                stmt,
                {
                    "instrument_id": instrument_id,
                    "timeframe": _LIVE_BARS_TIMEFRAME,
                    "bar_start_utc": ts,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": vol,
                    "executor_version": executor_version,
                    "historical_executor_version": LIVE_BARS_HISTORICAL_VERSION,
                    "legacy_writer_version": LIVE_BARS_LEGACY_WRITER_VERSION,
                    "legacy_snapshot_version": LIVE_BARS_LEGACY_SNAPSHOT_VERSION,
                    "buggy_writer_version": LIVE_BARS_BUGGY_WRITER_VERSION,
                },
            )
            rows_attempted += 1
            if result.rowcount and result.rowcount > 0:
                rows_affected += 1

        return rows_attempted, rows_affected, rows_malformed

    @staticmethod
    def _now_utc_naive() -> datetime:
        """Current wall-clock UTC as a tz-naive datetime.

        Isolated as a seam so the session-close snapshot's in-progress-bar
        exclusion can be unit-tested deterministically without patching the
        module-level ``datetime`` (which would break ``isinstance(_, datetime)``
        checks elsewhere in the write path).
        """
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def snapshot_md_feed_to_live_bars(
        self,
        instrument_id: str,
        source: str = "session-close",
    ) -> None:
        """Issue #370 (Option A): snapshot the in-memory bar buffer to `live_bars`.

        Called from the executor's session-close path (right after the
        ``daily_bars`` parquet write) so the persisted ``live_bars`` rows for
        each minute reflect **what signal evaluation actually saw** — i.e. the
        SAME ``self._bars`` ring buffer that ``get_bars()`` (and therefore the
        parquet) reads, including accumulated IBKR revisions, late-trade
        adjustments, and reconnect-triggered historical refills.

        Mechanism
        ---------
        Reuses the EXACT column set + conflict-target columns of the intraday
        ``_record_live_bars`` writer, but with ``ON CONFLICT DO UPDATE`` so the
        snapshot overwrites the original intraday print for the same minute.
        The analyzer's false-positive drift cluster (issue #366/#370) vanishes
        by construction: the audit's "live bar" source now equals the
        ring-buffer source it is being diffed against.

        Bar selection mirrors ``get_bars()`` default semantics: the in-progress
        (incomplete) trailing bar is excluded, so the snapshot only ever
        persists COMPLETED bars — the same surface signal-eval consumes.

        Audit-only / trading-safe guarantees
        ------------------------------------
        * Does NOT touch ``self._bars`` (read-only over the buffer).
        * Does NOT alter the intraday ``_on_bar_update`` write (still DO NOTHING).
        * Does NOT participate in any trade decision or signal evaluation.
        * Wrapped in try/except so a snapshot failure can NEVER crash the
          executor or affect trading — identical failure posture to the
          parquet export it sits next to.
        """
        if not LIVE_BARS_WRITER_ENABLED:
            return

        buf = self._bars.get(instrument_id, [])
        if not buf:
            return

        # Mirror get_bars() default via the SAME finality helper (#2083): drop
        # the trailing provisional 1m bar so the snapshot reflects only final
        # bars (== what signal-eval saw).
        records = _drop_provisional_trailing_bar(list(buf), self._now_utc_naive())
        if not records:
            return

        try:
            from src.database.connection import get_db
        except Exception as e:  # pragma: no cover — dev-only path
            log.error("live_bars_snapshot_import_failed: err=%s", str(e))
            return

        try:
            with get_db() as db:
                rows_attempted, rows_affected, rows_malformed = self._write_live_bars_rows(
                    db,
                    instrument_id,
                    records,
                    executor_version=LIVE_BARS_SNAPSHOT_VERSION,
                    upsert=True,
                )
            log.info(
                "live_bars_snapshot_written: instrument=%s source=%s "
                "attempted=%d upserted=%d malformed_skipped=%d",
                instrument_id, source, rows_attempted, rows_affected, rows_malformed,
            )
        except Exception as e:
            log.error(
                "live_bars_snapshot_failed: instrument=%s source=%s count=%d err=%s",
                instrument_id, source, len(records), str(e),
            )

    async def subscribe_instrument(self, instrument_id: str) -> bool:
        """Subscribe to a new instrument after initial connection.

        Returns True if subscription succeeded, False otherwise.
        Safe to call for already-subscribed instruments (no-op).
        """
        if instrument_id in self._contracts:
            return True  # Already subscribed

        mapping = INSTRUMENT_MAP.get(instrument_id)
        if mapping is None:
            log.error("ibkr_unknown_instrument: %s — no IBKR mapping", instrument_id)
            return False

        if not self._ib.isConnected():
            log.error("ibkr_subscribe_not_connected: %s", instrument_id)
            return False

        symbol, exchange = mapping
        contract = ContFuture(symbol=symbol, exchange=exchange)

        try:
            qualified = await self._ib.qualifyContractsAsync(contract)
            if not qualified or qualified[0] is None:
                log.error("ibkr_qualify_failed: instrument=%s", instrument_id)
                return False

            resolved = qualified[0]
            if not hasattr(resolved, "symbol") or not resolved.symbol:
                log.error("ibkr_qualify_empty: instrument=%s", instrument_id)
                return False

            self._contracts[instrument_id] = resolved
            log.info(
                "ibkr_contract_qualified: instrument=%s -> %s %s exp=%s",
                instrument_id, resolved.symbol, resolved.exchange,
                resolved.lastTradeDateOrContractMonth,
            )

            bars = await self._ib.reqHistoricalDataAsync(
                resolved,
                endDateTime="",
                durationStr="3 D",
                barSizeSetting="1 min",
                whatToShow="TRADES",
                useRTH=False,
                keepUpToDate=True,
            )

            if bars is not None:
                bars.updateEvent += lambda b, has_new, inst=instrument_id: (
                    self._on_bar_update(inst, b, has_new)
                )
                self._bar_subscriptions.append(bars)
                self._process_historical_bars(instrument_id, bars)
                if instrument_id not in self._instruments:
                    self._instruments.append(instrument_id)
                return True
            else:
                # V4.1.39 (PR #233 review CRITICAL): pop _contracts on the
                # no-bars path. Without this, the short-circuit at the top
                # of subscribe_instrument (`if instrument_id in self._contracts:
                # return True`) suppresses every future retry attempt —
                # the strategy stays silent forever even though _contracts
                # makes it look "subscribed." Same root-cause class as
                # issue #222 we're trying to fix.
                self._contracts.pop(instrument_id, None)
                log.error("ibkr_no_bars: instrument=%s", instrument_id)
                return False

        except Exception as e:
            # V4.1.39 (PR #233 review CRITICAL): same retry-blocking issue
            # — pop _contracts so subsequent subscribe attempts actually run.
            self._contracts.pop(instrument_id, None)
            log.error("ibkr_subscribe_failed: instrument=%s error=%s", instrument_id, str(e))
            return False

    def unsubscribe_instrument(self, instrument_id: str) -> None:
        """Unsubscribe from an instrument's market data.

        Bar buffers are kept for a grace period (pending orders may reference them).
        """
        if instrument_id not in self._contracts:
            return

        # Cancel the bar subscription
        new_subs = []
        for bars in self._bar_subscriptions:
            # ib_async bar objects have a contract attribute
            contract = getattr(bars, "contract", None)
            if contract and contract == self._contracts.get(instrument_id):
                try:
                    if self._ib.isConnected():
                        self._ib.cancelHistoricalData(bars)
                        log.info("ibkr_unsubscribed: instrument=%s", instrument_id)
                except Exception:
                    pass
            else:
                new_subs.append(bars)
        self._bar_subscriptions = new_subs

        # Remove from tracking (keep _bars for grace period)
        self._contracts.pop(instrument_id, None)
        self._history_complete.discard(instrument_id)
        if instrument_id in self._instruments:
            self._instruments.remove(instrument_id)

    def _cleanup_subscriptions(self) -> None:
        """Cancel all bar subscriptions and clear state."""
        for bars in self._bar_subscriptions:
            try:
                if self._ib.isConnected():
                    self._ib.cancelHistoricalData(bars)
            except Exception:
                pass

        self._bar_subscriptions.clear()
        self._contracts.clear()
        self._history_complete.clear()
        # Keep bar buffers — they'll be refreshed on reconnect

    def get_stale_instruments(self, max_age_seconds: int = 300) -> list[str]:
        """V4.1.5: Return instruments whose bar data is stale by clock or content age.

        Only checks instruments that have completed initial history load.
        Returns empty list if no instruments are stale.
        """
        now = _time.monotonic()
        now_utc = datetime.now(timezone.utc)
        stale = []
        for instrument_id in self._history_complete:
            last_update = self._last_bar_update.get(instrument_id)
            if last_update is None:
                continue
            age = now - last_update
            if age > max_age_seconds:
                stale.append(instrument_id)
                continue

            bars = self._bars.get(instrument_id)
            if not bars:
                continue

            last_bar = bars[-1]
            last_bar_ts = last_bar.get("timestamp") if isinstance(last_bar, dict) else None
            if last_bar_ts is None:
                continue
            if not isinstance(last_bar_ts, datetime):
                continue

            if last_bar_ts.tzinfo is not None:
                last_bar_ts = last_bar_ts.astimezone(timezone.utc).replace(tzinfo=None)

            if (now_utc.replace(tzinfo=None) - last_bar_ts).total_seconds() > max_age_seconds:
                stale.append(instrument_id)
                continue
        return stale

    def seconds_since_last_connect(self) -> Optional[float]:
        """V4.1.10: Seconds since the last successful IBKR connection.

        "Successful" means the full qualify+subscribe path completed, not
        just a bare TCP handshake. Returns None if the feed has never
        connected successfully (first startup or persistent failure).
        """
        if self._last_successful_connect is None:
            return None
        return _time.monotonic() - self._last_successful_connect

    def consecutive_connect_failures(self) -> int:
        """V4.1.10: Number of failed connect attempts since the last success.

        Reset to 0 after each successful qualify+subscribe cycle. Used by
        the executor's watchdog to decide whether to alert on a stuck feed.
        """
        return self._consecutive_connect_failures

    async def resubscribe_instrument(self, instrument_id: str) -> bool:
        """V4.1.5: Cancel stale subscription and re-subscribe to fresh bars.

        Returns True if resubscribe succeeded.
        """
        if not self._ib.isConnected():
            log.warning("ibkr_resubscribe_not_connected: %s", instrument_id)
            return False

        # Cancel existing subscription for this instrument
        contract = self._contracts.get(instrument_id)
        if contract:
            new_subs = []
            for bars in self._bar_subscriptions:
                bar_contract = getattr(bars, "contract", None)
                if bar_contract and bar_contract == contract:
                    try:
                        self._ib.cancelHistoricalData(bars)
                    except Exception:
                        pass
                else:
                    new_subs.append(bars)
            self._bar_subscriptions = new_subs

        # Clear old state so subscribe_instrument treats it as new
        self._contracts.pop(instrument_id, None)
        self._history_complete.discard(instrument_id)
        # Keep existing bars as fallback until new ones arrive

        # Re-subscribe (reuses the existing subscribe_instrument logic)
        success = await self.subscribe_instrument(instrument_id)
        if success:
            log.info("ibkr_resubscribed: instrument=%s", instrument_id)
        else:
            log.error("ibkr_resubscribe_failed: instrument=%s", instrument_id)
        return success

    def force_reconnect(self, reason: str = "feed_wide_blackout") -> bool:
        """Issue #888: force a FULL IB reconnect by dropping the live connection.

        Why this exists: when IB's market-data farm connection wedges but the API
        socket stays up, ``isConnected()`` keeps returning True, so ``connect()``
        never enters its except/reconnect branch and per-instrument
        ``resubscribe_instrument`` re-runs ``reqHistoricalDataAsync`` — which returns
        the STALE historical snapshot (logging ``ibkr_resubscribed`` "success") while
        ``keepUpToDate`` live updates never resume. The feed stays dark for hours; the
        only proven recovery is a full ``ralph-live`` restart, which re-runs the
        startup qualify+subscribe path against a fresh connection.

        This method reproduces that recovery IN-PROCESS: dropping the connection makes
        the ``connect()`` keep-alive loop's ``while self._running and
        self._ib.isConnected()`` condition go False → the finally block cancels all
        subscriptions (``_cleanup_subscriptions``) → the loop reconnects and re-runs
        ``_qualify_and_subscribe`` (fresh ``reqHistoricalData`` for every instrument).
        The IBKRFeed is DATA-ONLY (reqHistoricalData/qualifyContracts — no order
        methods), and order execution runs on a separate CrossTrade/NT path, so
        dropping this connection cannot disturb an in-flight order — it only refreshes
        bar delivery, which is already dark.

        Returns True if a live connection was actually dropped (a reconnect is now in
        flight). Returns False if not connected — in which case ``connect()`` is
        already reconnecting on its own and no action is needed.
        """
        if not self._ib.isConnected():
            log.warning(
                "ibkr_force_reconnect_skipped: not connected — connect() loop already reconnecting (reason=%s)",
                reason,
            )
            return False
        log.error(
            "ibkr_force_reconnect: dropping IB connection to force full re-subscribe (reason=%s)",
            reason,
        )
        try:
            self._begin_feed_gap()
            self._ib.disconnect()
            return True
        except Exception as e:
            log.error("ibkr_force_reconnect_error: reason=%s error=%s", reason, str(e))
            return False

    async def fetch_gap_bars(
        self,
        instrument_id: str,
        from_dt: datetime,
        max_chunk_hours: int | None = None,
    ) -> list[dict]:
        """V4.1.17: One-shot historical fetch to fill a mid-session bar gap.

        Uses keepUpToDate=False — safe to call after session close without
        creating a new live subscription. Merges fetched bars into _bars buffer
        so subsequent get_bars() calls see the complete data.

        Returns the list of newly fetched bar dicts (may be empty on failure).

        V4.1.29 (issue #159): when ``max_chunk_hours`` is provided, the
        requested window is split into ``max_chunk_hours``-hour chunks and one
        ``reqHistoricalDataAsync`` is issued per chunk in chronological order.
        Each chunk's bars are merged into the buffer immediately, so a failure
        on chunk N preserves chunks 0..N-1 — partial recovery beats none. When
        ``max_chunk_hours`` is None (default) the legacy one-shot behavior is
        preserved bytewise for existing callers.
        """
        contract = self._contracts.get(instrument_id)
        if not contract:
            log.warning("ibkr_fetch_gap_bars_no_contract: %s — not subscribed", instrument_id)
            return []
        if not self._ib.isConnected():
            log.warning("ibkr_fetch_gap_bars_not_connected: %s", instrument_id)
            return []

        if max_chunk_hours is not None and max_chunk_hours > 0:
            return await self._fetch_gap_bars_chunked(
                contract, instrument_id, from_dt, max_chunk_hours,
            )

        gap_seconds = int((datetime.utcnow() - from_dt).total_seconds()) + 7200  # 2h buffer
        if gap_seconds <= 86400:
            duration_str = f"{gap_seconds} S"
        else:
            gap_days = (gap_seconds + 86399) // 86400  # ceiling division
            duration_str = f"{gap_days} D"
        try:
            bars = await self._ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr=duration_str,
                barSizeSetting="1 min",
                whatToShow="TRADES",
                useRTH=False,
                keepUpToDate=False,
            )
            if not bars:
                log.warning("ibkr_fetch_gap_bars_empty: instrument=%s", instrument_id)
                return []

            gap_dicts = [self._bar_to_dict(b) for b in bars]

            # Merge into in-memory buffer (dedup happens in get_bars via sort+unique index)
            buf = self._bars[instrument_id]
            buf.extend(gap_dicts)
            if len(buf) > MAX_BARS_PER_INSTRUMENT:
                self._bars[instrument_id] = buf[-MAX_BARS_PER_INSTRUMENT:]
            self._last_bar_update[instrument_id] = _time.monotonic()

            log.info(
                "ibkr_fetch_gap_bars_ok: instrument=%s fetched=%d from=%s",
                instrument_id, len(gap_dicts), from_dt,
            )

            # Issue #309: capture gap-fill bars to live_bars too. ON CONFLICT
            # DO NOTHING means an overlap with the live-arrival path or with
            # an earlier gap-fill on the same minute is a no-op.
            if gap_dicts:
                self._record_live_bars(instrument_id, gap_dicts, source="gap-fill")

            return gap_dicts
        except Exception as e:
            log.warning("ibkr_fetch_gap_bars_failed: instrument=%s error=%s", instrument_id, str(e))
            return []

    async def _fetch_gap_bars_chunked(
        self,
        contract,
        instrument_id: str,
        from_dt: datetime,
        max_chunk_hours: int,
    ) -> list[dict]:
        """V4.1.29 (issue #159): chunked variant of fetch_gap_bars.

        Splits the [from_dt, utcnow] window into max_chunk_hours-hour ranges
        and requests one chunk at a time, merging into the buffer per-chunk
        so partial failures preserve already-fetched data. The IB API docs
        recommend keeping single historical-bars requests well below the
        86400 S limit; 1h chunks ride comfortably under any pacing limit.
        """
        from datetime import timedelta as _td

        chunk_seconds = max_chunk_hours * 3600
        now_utc = datetime.utcnow()
        total_seconds = int((now_utc - from_dt).total_seconds()) + 7200  # 2h tail buffer

        # Single-chunk fast path keeps parity with the non-chunked branch when
        # the requested window fits inside one chunk.
        if total_seconds <= chunk_seconds:
            chunks = [(from_dt, now_utc)]
        else:
            chunks = []
            cursor = from_dt
            while cursor < now_utc:
                chunk_end = min(cursor + _td(seconds=chunk_seconds), now_utc)
                chunks.append((cursor, chunk_end))
                # Advance one full minute past chunk_end so the next chunk's
                # bar window does not overlap the current one's last 1m bar.
                # `get_bars` dedups via index, but avoiding the duplicate at
                # the source keeps the in-memory buffer cleaner and prevents
                # MAX_BARS_PER_INSTRUMENT trim from firing prematurely.
                cursor = chunk_end + _td(seconds=60)

        all_bars: list[dict] = []
        # IB historical-data pacing limit is ~6 requests / 2s per contract; a
        # short inter-chunk sleep keeps a 5h gap-fill comfortably under the
        # ceiling even when 9 instruments are recovering serially through one
        # connection.
        _PACING_SLEEP_S = 0.3
        for idx, (chunk_start, chunk_end) in enumerate(chunks, start=1):
            # IB API expects endDateTime as 'YYYYMMDD HH:MM:SS UTC' or '' for now.
            end_str = "" if chunk_end >= now_utc else chunk_end.strftime("%Y%m%d %H:%M:%S UTC")
            chunk_span_s = int((chunk_end - chunk_start).total_seconds()) + 60  # +1m guard
            duration_str = f"{chunk_span_s} S"
            if idx > 1:
                await asyncio.sleep(_PACING_SLEEP_S)
            try:
                bars = await self._ib.reqHistoricalDataAsync(
                    contract,
                    endDateTime=end_str,
                    durationStr=duration_str,
                    barSizeSetting="1 min",
                    whatToShow="TRADES",
                    useRTH=False,
                    keepUpToDate=False,
                )
            except Exception as e:
                log.warning(
                    "ibkr_fetch_gap_bars_chunk_failed: instrument=%s chunk=%d/%d error=%s",
                    instrument_id, idx, len(chunks), str(e),
                )
                continue

            if not bars:
                log.warning(
                    "ibkr_fetch_gap_bars_chunk_empty: instrument=%s chunk=%d/%d",
                    instrument_id, idx, len(chunks),
                )
                continue

            chunk_dicts = [self._bar_to_dict(b) for b in bars]
            buf = self._bars[instrument_id]
            buf.extend(chunk_dicts)
            if len(buf) > MAX_BARS_PER_INSTRUMENT:
                self._bars[instrument_id] = buf[-MAX_BARS_PER_INSTRUMENT:]
            self._last_bar_update[instrument_id] = _time.monotonic()
            all_bars.extend(chunk_dicts)

            log.info(
                "ibkr_fetch_gap_bars_chunk_ok: instrument=%s chunk=%d/%d fetched=%d",
                instrument_id, idx, len(chunks), len(chunk_dicts),
            )

            # Issue #309: capture chunked gap-fill bars to live_bars too.
            if chunk_dicts:
                self._record_live_bars(
                    instrument_id, chunk_dicts, source="gap-fill-chunked"
                )

        if not all_bars:
            log.warning(
                "ibkr_fetch_gap_bars_chunked_empty: instrument=%s chunks=%d",
                instrument_id, len(chunks),
            )
        return all_bars

    async def stop(self) -> None:
        """Stop the IBKR feed and disconnect."""
        self._running = False
        self._cleanup_subscriptions()
        if self._ib.isConnected():
            self._ib.disconnect()
        log.info("ibkr_stopped")
