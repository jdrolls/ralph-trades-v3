"""
Strategy Executor

The core live trading loop. Loads enabled strategies from the database,
monitors for signals, and executes trades via CrossTrade (primary) or Tradovate (fallback).

Core Principle: Faithful execution - strategies run exactly as backtested.
No special handling, no interference, no "improvements."
"""

import asyncio
import html
import json
import logging
import math
import os
import signal
import time as _time_mod
from dataclasses import dataclass, field
from datetime import datetime, date, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

from src.database.connection import (
    PRE_SEND_LOCK_TIMEOUT,
    PRE_SEND_STATEMENT_TIMEOUT,
    get_db,
    get_db_bounded,
)
from src.database.models import Winner, Instrument
from src.live.feature_router import FeatureRouter, feature_enabled
from src.live.canary_signal_evidence import exercised_signal_context
from src.live.signal_evidence import (
    build_candidate_decision_evidence,
    persist_candidate_decision_evidence,
    source_bars_from_dataframe,
)
from src.live.execution_ledger import ShadowExecutionLedger
from src.live._containment_audit import ContainmentAudit
from src.live._loop_timing import LoopTiming
from src.live.copy_episode import (
    CopyEpisode,
    CopyEpisodeTracker,
    CopyRoute,
    CopyRouteKey,
    load_active_copy_route_halts,
    load_open_copy_episodes,
    notify_missed_roundtrip,
    persist_copy_episode,
    persist_copy_route_halt,
    persist_rejected_entry_route_halt,
    rearm_copy_route_halt,
)
from src.live.risk import RiskManager, RiskLimits
from src.live._alert_audit import (
    ACTION_DROP,
    ACTION_IMMEDIATE,
    OUTCOME_BENIGN_CLOSE_LAG,
    OUTCOME_EXPECTED_SUPPRESSED,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    audited_send,
    record_fire,
)
from src.live.session import (
    ET as _SESSION_ET,
    SessionConfig,
    cme_globex_open,
    grain_can_enter,
    get_session_config,
    instrument_market_open,
    in_cme_maintenance_halt,
    session_date,
)
from src.config import MINI_INSTRUMENT_MAP
from src.data.resampling import (
    SELECTION_ELIGIBLE,
    filter_selection_eligible,
    resample_ohlcv_with_coverage,
)
from src.tradovate.ibkr_feed import IBKRFeed, canonical_ibkr_instrument_id

# Tradovate imports (kept for fallback)
from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.contracts import ContractManager
from src.tradovate.data import TradovateDataFetcher
from src.tradovate.trading import TradovateTrader

# CrossTrade imports
from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader

# V4.1.37 (issue #221): Post-quarantine auto-recovery + structured retry log.
from src.live._flatten_recovery import (
    attempt_second_path_flatten,
    build_recovery_backoff,
    clear_recovered_seat_leftover_legs,
    format_recovered_seat_leftover_msg,
    format_recovery_exhausted_msg,
    format_recovery_success_msg,
    instrument_matches,
    instrument_root,
    log_flatten_attempt,
    match_bracket_orders,
    orders_for_instrument,
    reverify_siblings_after_global_cancel,
    working_orders_with_remaining_qty,
)

log = logging.getLogger(__name__)

# Deliberately a module seam: evidence uses its own short-lived SQLAlchemy
# session and must never share the order transaction. Tests monkeypatch this
# factory to prove a failed receipt cannot affect dispatch.
candidate_evidence_session_factory = get_db
CANDIDATE_EVIDENCE_MAX_IN_FLIGHT = 2

ET = ZoneInfo("America/New_York")
MT = ZoneInfo("America/Denver")  # Jonathan's local time for Telegram notifications

# #599: backstop mirror of firm_news_calendar._NEWS_ENFORCED_FIRMS, consulted by
# _check_firm_news_lockout ONLY on the except path (when the calendar registry
# itself failed to import, so news_enforced_firms() is unreadable). MUST stay in
# sync with the live registry — test_news_backstop_mirror_matches_registry pins
# this invariant so a second enrolled firm can't silently fail-open on a fault.
_KNOWN_NEWS_ENFORCED_FIRMS: set[str] = {"bulenox"}


def emit_canary_selfcheck(router: object, strategy: object) -> bool:
    """Exercise #1097 canary plumbing without changing market behavior.

    The return value exists only for the isolated unit harness.  The production
    call site ignores it and continues into the byte-identical signal path after
    emitting a structured receipt to the executor log for an enabled seat.
    """
    if not feature_enabled(router, "canary_selfcheck", strategy):
        return False
    log.info(
        "executor_canary_selfcheck: strategy_id=%s role=%s executor_revision=%s",
        getattr(strategy, "id", "unknown"),
        getattr(strategy, "role", "unknown"),
        getattr(strategy, "executor_revision", "unknown"),
    )
    return True



def emit_canary_evaluation(router: object, strategy: object, bar_time: object, signal_rows: int) -> bool:
    """Receipt real bar evaluation without claiming a trade or canary SLO pass.

    A quiet strategy still exercises routing. This diagnostic is restricted to
    designated sim seats and is deliberately distinct from execution evidence.
    """
    if getattr(strategy, "role", None) not in {"bench", "test"}:
        return False
    if getattr(strategy, "executor_revision", None) != "canary":
        return False
    if not isinstance(signal_rows, int) or isinstance(signal_rows, bool) or signal_rows <= 0:
        return False
    if not feature_enabled(router, "canary_selfcheck", strategy):
        return False
    log.info(
        "executor_canary_evaluation: strategy_id=%s role=%s executor_revision=canary "
        "bar_time=%s signal_rows=%d evidence_kind=evaluation_only",
        getattr(strategy, "id", "unknown"), getattr(strategy, "role", "unknown"),
        bar_time, signal_rows,
    )
    return True


def _ensure_tz_naive_utc(ts: pd.Timestamp) -> pd.Timestamp:
    """Normalize a Timestamp to tz-naive UTC for safe comparison with IBKR bars."""
    if ts.tzinfo is not None:
        return ts.tz_convert("UTC").tz_localize(None)
    return ts  # Already tz-naive, assume UTC


def _unrealized_dll_breached(
    daily_pnl: float,
    unrealized_pnl: float,
    daily_loss_limit: Optional[float],
) -> bool:
    if daily_loss_limit is None or daily_loss_limit <= 0:
        return False
    return (daily_pnl + unrealized_pnl) <= -daily_loss_limit


def _coerce_max_entries_per_day(parameters: Optional[dict]) -> int:
    """Hydrate LiveStrategy.max_entries_per_day without changing legacy default."""
    try:
        return int((parameters or {}).get("max_entries_per_day", 10))
    except (TypeError, ValueError):
        return 10


# Issue #343: signal-evaluation input-window sizing.
#
# The live executor only holds 1m bars and resamples them up to the strategy's
# base_timeframe on every signal evaluation. The backtester, by contrast,
# computes indicators over the entire multi-month history, so by the time it
# reaches any given calendar bar the rolling indicators (BB std, ATR(50), the
# squeeze bandwidth threshold) are fully warmed on a long, statistically-stable
# base. The live path recomputes those same indicators from scratch over a tiny
# trailing window, so the SAME calendar bar can carry a different indicator
# value live than in backtest — producing phantom / stale signals.
#
# The old formula `max(500, 100 * tf_mult)` requested only ~500 1m bars for a
# 5m strategy, which resample+dropna collapses to ~100 5m bars. ATR(50) eats 50
# of those just to warm up, leaving the squeeze/BB indicators evaluated on a
# window far shorter than the backtester's. Reproduction on Strategy 89's exact
# production params (ES bb_squeeze 5m) showed a phantom `entry_long` on
# 2026-05-28 12:35 that the full-history backtest did NOT emit; widening the
# request to this formula drove the divergence to zero across a 400-bar sample.
#
# The multiplier of ~1000 1m bars per base_tf-minute (4× the old 100 to absorb
# the ~3.7× overnight-ETH inflation of a 24h futures day vs ~390 RTH minutes,
# plus a comfortable warmup buffer) ensures the resampled window carries enough
# warmed base_tf bars to match backtester indicator state. The companion change
# raises IBKRFeed.MAX_BARS_PER_INSTRUMENT so this wider request is not silently
# truncated by the ring-buffer cap — validation proved raising the cap alone is
# NOT sufficient (the request size is the binding constraint).
#
# #1448: the original floor of 500 left 1m strategies on only ~1000 bars (via
# max(500, 1000*1)). 1000 1m bars ≈ 16.7 hours — enough for indicator warmup
# but not for the rolling statistics to converge to the backtester's multi-month
# baseline. Strategy 467 (bb_squeeze NQ.v.0) produced a phantom Buy on
# 2026-08-05 because its ATR(50) ratio and BB bandwidth, computed over a ~16h
# trailing window, diverged from the full-history values at the same timestamp.
# Raising the floor to 3000 gives 1m strategies ~50 hours of depth, matching
# the time-equivalent depth that validated the 5m fix (5000 1m bars → 1000 5m
# bars → same ~83h window, well within MAX_BARS_PER_INSTRUMENT=5000).
# #578 (Forge LOW-1): single source of truth for timeframe -> minutes. Must
# stay key-aligned with StrategyExecutor._TF_TO_OFFSET — a TF present there
# but missing here would silently fall back to 1 minute and disable the
# partial-bucket drop for that timeframe (pinned by a dict-parity test).
_TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}


def _signal_window_bar_limit(base_tf: str) -> int:
    """Return the number of trailing 1m bars to request for signal evaluation.

    Sized so that, after resampling 1m -> base_tf and dropping incomplete edge
    bars, the strategy sees a window long enough for its rolling indicators to
    warm to backtester-equivalent values. See the module-level note for #343.
    """
    tf_minutes = _TF_MINUTES
    tf_mult = tf_minutes.get(base_tf, 1)
    # 1000 1m bars per base_tf-minute => 5m -> 5000, 15m -> 15000 (capped by
    # MAX_BARS_PER_INSTRUMENT). Floor raised from 500 to 3000 (#1448) so 1m
    # strategies get ~50h of depth — enough for rolling indicators to converge
    # to backtester-equivalent values.
    return max(3000, 1000 * tf_mult)


# Issue #578: resampled higher-timeframe frames must not include the trailing
# PARTIAL bucket.
#
# The IBKR feed already excludes the in-progress 1m bar (issue #243), but the
# resample step `df.resample(offset).agg(...)` re-creates the exact same
# phantom class one level up: at 16:16:00 the 15m bucket labeled 16:15 holds
# only ONE completed 1m bar, yet it is evaluated as if it were a full bar.
# Combined with the watermark lookback (V4.1.42), every base_tf != 1m bucket
# was evaluated exactly once — at its FIRST minute, as a ~1-minute partial —
# and never again once complete. The backtester only ever sees completed
# buckets, so this is pure live-vs-backtest divergence.
#
# Concrete inversion (2026-06-11, ORB PL.v.0, sids 170/244/251): the 16:15
# partial bucket's close (1685.7 = the 16:15 1m close) poked 0.2 above the
# rolling 5-bar high (1685.5) -> live emitted Buy; the completed 16:15 bar
# closed at 1671.0, far below the rolling low (1675.1) -> the backtest emitted
# Sell on the very same bar. Live bought the top of a 19-pt collapse.
#
# A bucket labeled T at timeframe N minutes is complete once the source 1m
# data covers its full period: last_1m_label + 1min >= T + N. Coverage-based
# (not wall-clock) completeness is deterministic and matches what the
# backtester would see; on sparse instruments the bucket is evaluated when the
# first print of the NEXT bucket arrives. The delay never changes the bar's
# VALUES, but a bucket completing more than max_age (30 min) after its close
# — e.g. the session-final bucket, only completable at reopen — is then
# discarded by the stale-break as too old to act on. That discard is
# intentional fail-safe behavior (chasing an hour-old breakout at reopen
# prices is worse than the divergence it creates) and surfaces in the journal
# as signal_lookback_stale_break PLUS the distinct late_bucket_skipped marker
# (#586 item 1: bucket label + completion delay + count of discarded actionable
# signals) that PostMarketCheck greps to treat the never-emitted trade as an
# EXPECTED-MISS rather than an execution-fidelity divergence.
def _count_actionable_signals(df: pd.DataFrame) -> int:
    """Count rows carrying an entry_long OR entry_short True (#586 item 1).

    Used at the late-bucket stale-break to report how many ACTIONABLE signals
    were in the discarded stale tail, so PostMarketCheck can treat them as an
    expected-miss. Robust to a frame missing either column and to NaN cells
    (a strategy module may emit only one of the two columns, or NaN). Pure +
    column-agnostic so it can be unit-tested without the live executor.
    """
    if df is None or len(df) == 0:
        return 0
    el = (
        df["entry_long"].fillna(False).astype(bool)
        if "entry_long" in df.columns
        else pd.Series(False, index=df.index)
    )
    es = (
        df["entry_short"].fillna(False).astype(bool)
        if "entry_short" in df.columns
        else pd.Series(False, index=df.index)
    )
    return int((el | es).sum())


def _drop_incomplete_trailing_bucket(
    resampled: pd.DataFrame, source_index: pd.DatetimeIndex, tf_minutes: int
) -> pd.DataFrame:
    """Drop the trailing resample bucket if the 1m source doesn't cover it.

    Args:
        resampled: base_tf frame produced by ``df.resample(...).agg(...).dropna()``.
        source_index: index of the 1m source frame (completed 1m bars only).
        tf_minutes: bucket size in minutes (e.g. 15 for "15m").

    Returns:
        ``resampled`` unchanged, or with the last row removed when that row is
        a partial bucket. Never mutates the input.
    """
    if resampled.empty or len(source_index) == 0 or tf_minutes <= 1:
        return resampled
    if SELECTION_ELIGIBLE in resampled.columns:
        # Coverage-aware resampling has already classified temporal/session
        # completion and the live wrapper removed ineligible rows. Reapplying
        # the legacy nominal-width test would wrongly drop a valid shortened
        # session-boundary or explicitly sparse/no-trade bucket.
        if bool(resampled.iloc[-1][SELECTION_ELIGIBLE]):
            return resampled
        return resampled.iloc[:-1]
    bucket_end = resampled.index[-1] + pd.Timedelta(minutes=tf_minutes)
    # A completed 1m bar labeled t covers [t, t+1min).
    source_end = source_index[-1] + pd.Timedelta(minutes=1)
    if source_end < bucket_end:
        return resampled.iloc[:-1]
    return resampled


def _eval_frame_index(data) -> pd.DatetimeIndex:
    """Index generate_signals would watermark.

    MTF dict → data['1m'].index (trend_mtf emits 1m-indexed signals).
    DataFrame → data.index (already resampled+dropped for base_tf != 1m).
    Missing/empty frame → empty index (caller must not treat that as a
    watermark skip; it is "cannot evaluate", not "unchanged input").
    """
    if isinstance(data, dict):
        frame = data.get("1m")
        if frame is None:
            return pd.DatetimeIndex([])
        return pd.DatetimeIndex(frame.index)
    if data is None:
        return pd.DatetimeIndex([])
    return pd.DatetimeIndex(data.index)


def _completed_input_unchanged(eval_index, watermark) -> bool:
    """True iff watermark is not None AND newest eval ts <= watermark (tz-naive UTC).

    Comparison is timestamp only (preserve #270: OHLC revisions of an
    already-seen bar must still skip). Empty index → True (nothing new to
    evaluate; caller still handles empty data earlier).
    """
    if watermark is None:
        return False
    if eval_index is None or len(eval_index) == 0:
        return True
    newest = _ensure_tz_naive_utc(pd.Timestamp(eval_index[-1]))
    wm = _ensure_tz_naive_utc(pd.Timestamp(watermark))
    return bool(newest <= wm)


def _signal_feature_cache_key(
    instrument_id, strategy_type_id, parameters, required_timeframes, eval_index
) -> tuple:
    """Immutable computation identity. MUST NOT include seat id / position / warmup /
    pending / last_entry / pnl / risk.
    """
    if eval_index is None or len(eval_index) == 0:
        window = ("", "", 0)
    else:
        window = (
            str(_ensure_tz_naive_utc(pd.Timestamp(eval_index[0]))),
            str(_ensure_tz_naive_utc(pd.Timestamp(eval_index[-1]))),
            int(len(eval_index)),
        )
    return (
        instrument_id,
        strategy_type_id,
        json.dumps(parameters or {}, sort_keys=True, default=str),
        tuple(required_timeframes or ()),
        window,
    )


def _resample_live_bars_with_coverage(
    df: pd.DataFrame, offset: str, timeframe: str
) -> pd.DataFrame:
    """Resample live 1m bars using the same coverage contract as history.

    The live executor intentionally keeps the old left-labelled frame here:
    #578's completed-tail watermark is based on that label and the strategy
    # consumes the newest completed bar only.  The shared helper adds coverage
    # metadata without changing OHLCV values or bucket membership.  The
    # existing tail helper remains the final actionability guard, while an
    # interior incomplete bucket is visibly marked for post-market diagnostics
    # instead of silently becoming a valid selection bar.
    """
    provenance = getattr(df, "attrs", {})
    resampled = resample_ohlcv_with_coverage(
        df,
        timeframe,
        freq=offset,
        label="left",
        closed="left",
        session_windows=provenance.get("coverage_session_windows"),
        known_feed_gaps=provenance.get("known_feed_gaps"),
        known_no_trade_intervals=provenance.get("known_no_trade_intervals"),
    )
    # A signal must never consume an interior feed-gap aggregate.  The
    # completed-tail helper still runs immediately after this function and is
    # retained as the wall-clock/actionability guard required by #578.
    if SELECTION_ELIGIBLE in resampled.columns:
        resampled = filter_selection_eligible(resampled)
        summary = resampled.attrs.get("coverage_summary", {})
        rejected = int(summary.get("selection_rejected_bars", 0))
        if rejected:
            log_method = (
                log.warning
                if summary.get("known_feed_gap_bars", 0) or resampled.empty
                else log.debug
            )
            log_method(
                "live_resample_coverage_rejected: timeframe=%s "
                "rejected_bars=%d status_counts=%s",
                timeframe,
                rejected,
                summary.get("status_counts", {}),
            )
    return resampled


# V4.1.40 (issue #239): Forward-test alert suppression.
#
# Strategies running on SimRalph-* sim masters are warm-up / forward-testing
# rows that have not yet been promoted to a real prop-firm PA account. They
# still execute, write DB rows, and render on the dashboard, but emitting
# Telegram alerts on those rows drowns the actionable copy-trade signal in
# noise.
#
# Convention (matches sim_accounts.broker_account_name produced by the
# coordinator and seen on live_strategies.broker_account_name):
#   - "SimRalph-N"  -> forward testing (suppress alerts)
#   - "SimCT-*"     -> copy-trade master backing one or more PA accounts (alert)
#   - "<anything else>" -> real PA account name or unset (alert — fail open)
#
# Fail-open on empty/unknown names so an account-naming refactor never
# silently suppresses real-money alerts. Forward-test rows ALWAYS carry
# the literal "SimRalph" prefix; any deviation belongs in the alert path.
_FWD_TEST_PREFIX = "simralph"

# issue #448 Layer 2: escalate a dark-instrument recovery (resubscribe) failure
# only after this many CONSECUTIVE failures, so a persistent feed problem pages
# the operator distinctly from the hourly "instrument dark" detection alert
# without crying wolf on a single transient resubscribe miss. With the default
# resubscribe cooldown (300s) and the ~5-min dark-check cadence, 3 failures
# ≈ 15+ min of failed self-heal.
_DARK_RECOVERY_ESCALATE_AFTER = 3

# issue #620: escalate a self-heal (_ensure_strategy_subscriptions) resubscribe
# that keeps failing to restore the feed after this many CONSECUTIVE ineffective
# cycles. Mirrors _DARK_RECOVERY_ESCALATE_AFTER: with the shared 300s resubscribe
# cooldown, 3 ineffective attempts ≈ 15+ min of failed self-heal before paging.
_ENSURE_SUB_ESCALATE_AFTER = 3

# #906/PR#916: consecutive post-session flatten failures before the keep-pending
# retry escalates to a Telegram page (a persistent broker/webhook outage leaving a
# real position open outside RTH). 3 ticks ≈ 15s of the 5s pending loop.
_POST_SESSION_FLATTEN_ALERT_AFTER = 3

# PR #623: how long _feed_recovery_loop may go without completing a cycle before
# _heartbeat_loop surfaces it. The recovery loop stamps _last_recovery_iteration
# at the top of each cycle; a hung/crashed recovery task stops stamping and the
# heartbeat loop logs+pages recovery_loop_stalled once it exceeds this age.
_RECOVERY_STALL_WARN_SECONDS = 600

# Issue #352: lower-bound grace for the NT-execution recovery entry search.
#
# Both `_try_nt_execution_recovery` and `_try_nt_entry_only_recovery` search
# `nt_executions` for the entry fill belonging to a pending order that hit the
# 60s discard threshold. The naive bound `nt_time >= placed_at` is WRONG:
# `placed_at` is `datetime.utcnow()` captured AFTER the order is dispatched,
# while `nt_executions.nt_time` is the BROKER's fill clock — which is routinely
# a fraction of a second to (observed) up to ~50s EARLIER than placed_at.
# Measured over 30 days of Discarded-with-matching-NT-fill orders, the skew
# `nt_time - created_at` ranged -50.3s .. +0.14s (avg -0.7s). With the tight
# lower bound, the recovery query excluded the very fill it was looking for,
# returned False, and the order was discarded despite a real, reconciler-
# matched NT fill — the dominant residual cause behind same-winner forward-test
# fill divergence (issue #352, persisting after PR #368/#372).
#
# 90s comfortably covers the worst observed -50.3s skew with margin. A 7-day
# collision probe confirmed every Discarded order matched EXACTLY ONE candidate
# entry fill in [created_at - 90s, created_at + 120s] on the same
# account+instrument+side (max_positions=1 prevents overlapping same-side
# entries), so widening the lower bound cannot pull in a foreign order's fill.
NT_RECOVERY_ENTRY_LOOKBACK_SECONDS = 90


# #476: a real prop-firm balance older than this is treated as STALE for the
# max_drawdown breaker — the balance-update timer fires Mon–Fri 13:30 + 20:05 UTC, so
# the longest normal gap is Fri 20:05 → Mon 13:30 (~65h); a holiday-Monday pushes that
# toward ~96h. 4.5 days leaves margin so a normal weekend is never falsely "stale",
# while a genuinely broken update path (multi-day) is flagged and falls back to the
# stricter breaker.
REAL_BALANCE_STALENESS_SECONDS = 4.5 * 24 * 3600  # 388800


def _compute_real_balance_stale(
    updated_at: Optional[datetime],
    now: datetime,
    threshold_seconds: float = REAL_BALANCE_STALENESS_SECONDS,
) -> bool:
    """#476: decide whether a real prop-firm balance is STALE for the max_drawdown breaker.

    Pure function (no I/O) so it is unit-testable. Returns True when the balance
    is stale OR when its freshness cannot be proven — on a money-path circuit
    breaker, un-checkable freshness must fail toward the *stricter* breaker, never
    toward optimistic trust:

    - ``updated_at is None`` (real balance present but never timestamped) → True.
    - tz-aware ``updated_at`` (DB column is naive UTC, but be defensive) is
      normalized to naive UTC before the comparison so the subtraction cannot raise.
    - otherwise True iff ``now - updated_at`` exceeds ``threshold_seconds``.

    ``now`` must be naive UTC (callers pass ``datetime.utcnow()``).
    """
    if updated_at is None:
        return True
    ts = updated_at
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return (now - ts).total_seconds() > threshold_seconds


# #829/#929/#965: a broker snapshot arrival (nt_account_snapshots.received_at)
# older than this is treated as STALE by the firm-floor breaker → BLOCK
# (fail-closed). A 2026-07-08 RTH fleet-wide query across all real funded
# accounts showed normal CrossTrade/NT snapshot gaps at p90 300-420s with
# routine maxes 600-1260s, so 180s was tighter than normal delivery cadence.
# 900s clears ordinary cadence while remaining far tighter than the multi-hour
# outage patterns this gate must still catch (see #620/#888). This is the
# DEFAULT; the live value is read from
# settings.ralph_firm_floor_snapshot_max_age_seconds at call time.
NT_SNAPSHOT_STALENESS_SECONDS = 900.0

# #1437: how long an armed stale-tick entry gate may act on the last completed
# detector evaluation. `_check_stale_ticks` runs once per recovery cycle (~60s in
# production), so five missed cycles expire the verdict and the gate fails OPEN.
# Without this, a wedged recovery loop would freeze the last suspect set forever
# and silently phantom-disable every seat on those contracts.
_STALE_TICK_EVAL_MAX_AGE_S = 300.0


def _compute_snapshot_stale(
    snapshot_received_at: Optional[datetime],
    now: datetime,
    threshold_seconds: float = NT_SNAPSHOT_STALENESS_SECONDS,
) -> bool:
    """#829: decide whether an nt_account_snapshots row is STALE for the firm-floor breaker.

    Pure, unit-testable. Freshness is computed as ``now − received_at`` where
    ``received_at`` is the timestamp of the latest confirmed snapshot arrival in
    the DB. Idle real accounts can keep sending current account snapshots while
    NT's source-side ``observed_at`` stays old; using arrival time proves the
    snapshot stream is alive while still failing closed if arrivals stop. Returns
    True (stale → the caller BLOCKS) whenever freshness cannot be proven fresh,
    so the money-path gate fails CLOSED:

    - ``snapshot_received_at is None`` (no snapshot / untimestamped) → True.
    - tz-aware ``snapshot_received_at`` is normalized to naive UTC before comparison.
    - a FUTURE-dated snapshot (``snapshot_received_at`` more than a small skew ahead of
      ``now``) is suspect (clock skew / bad data) → True.
    - otherwise True iff ``now − snapshot_received_at`` exceeds ``threshold_seconds``.

    ``now`` must be naive UTC (callers pass ``datetime.utcnow()``).
    """
    if snapshot_received_at is None:
        return True
    ts = snapshot_received_at
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    age = (now - ts).total_seconds()
    # Future-dated beyond a 60s skew tolerance → do not trust it.
    if age < -60.0:
        return True
    return age > threshold_seconds


def _derive_has_real_account(
    has_real_prop_account: bool,
    follower_accounts,
) -> bool:
    """#553: real-account discriminant passed to RiskManager.can_trade(has_real_account=...).

    Pure function (no I/O) so the EXACT production derivation is unit-testable —
    a test must assert THIS, not a re-implementation, or an AND/OR regression at
    the call site ships green (pr-test / Forge #553).

    UNION of two balance-INDEPENDENT, real-account-ONLY signals over the same 6
    non-terminal prop_farm_accounts statuses:
      • has_real_prop_account (#553) — EXISTS of ANY such prop row, account_name-
        INDEPENDENT; covers a funded row with a NULL account_name.
      • bool(follower_accounts) (#550) — account_name-gated, but runtime-refreshed
        between full reloads, so it flips True faster for a row that gains an
        account_name mid-session.
    A bench/SimRalph seat has neither → False → phantom-path behavior unchanged,
    so the union never over-broadly soft-blocks a paper seat.
    """
    return bool(has_real_prop_account) or bool(follower_accounts)


def _is_apex_intraday_eval(strategy: "LiveStrategy") -> bool:
    """Only the Apex eval product has the uncapped intraday equity trail."""
    return (
        _derive_has_real_account(
            strategy.has_real_prop_account, strategy.follower_accounts
        )
        and str(strategy.real_firm or "").strip().lower() == "apex"
        and str(strategy.real_account_status or "").strip().lower() == "eval"
        and str(strategy.real_apex_trail_type or "").strip().lower() == "intraday"
    )


def _should_alert_for_strategy(strategy: "LiveStrategy") -> bool:
    """Return True if Telegram alerts on this strategy should fire.

    Forward-testing rows (SimRalph-*) suppress; everything else alerts.
    """
    name = (strategy.broker_account_name or "").strip().lower()
    return not name.startswith(_FWD_TEST_PREFIX)


# #472: the #461 basis-correct unrealized-P&L fix marks both legs in the `.v.0`
# frame on the assumption that the `.v.0`-vs-traded-contract basis (contango /
# roll spread) is CONSTANT over the hold. That holds intraday (Ralph's only
# regime today), but across a session boundary or a contract roll the basis
# drifts — so `(current_v0 - entry_v0)` diverges from the true traded-contract
# delta and can UNDER-report a real loss (the inverse-phantom risk). This is the
# minimum per-contract entry basis, in dollars, above which an instrument counts
# as a `.v.0`-offset instrument (gold/metals: ~25pt × point_value) for which that
# drift is material. ES/NQ have ~0 basis and never trip the boundary alert.
BASIS_DRIFT_ALERT_MIN_DOLLARS = 100.0


def _basis_drift_boundary_risk(
    entry_v0_mark: Optional[float],
    avg_entry_price: Optional[float],
    point_value: float,
    opened_at: Optional[datetime],
    session: Optional["SessionConfig"],
    now_utc: Optional[datetime] = None,
) -> bool:
    """#472: True when an OPEN `.v.0`-offset position (material entry basis) has
    survived a session boundary, so the #461 constant-basis assumption no longer
    holds and the breaker may under-report a real loss.

    Pure + side-effect-free so it is unit-testable without the executor. Two
    independent boundary signals (either trips):
      (a) ``opened_at`` and now fall on different SESSION trading days — keyed by
          the shared wrap-aware ``session_date`` (#629), NOT a raw ET calendar
          date, so an intraday hold across midnight ET in an overnight/wrap
          session (ASIA/GLOBEX) does not false-trip; only a real session-day
          change does.
      (b) the position's ``session`` is known and currently INACTIVE — it
          survived the session-close force-flatten.
    Gated by a material per-contract ENTRY basis so ~0-basis instruments
    (ES/NQ) never fire. NULL/garbage inputs fail closed (return False).

    ``opened_at`` from ``live_positions`` is a tz-NAIVE column storing UTC
    (#473 trap), so a naive datetime is treated as UTC before the ET conversion.

    Note: the floor gates on the ENTRY basis, so a gold fill booked in the same
    frame as the ``.v.0`` mark (basis ~0 at entry) whose basis only drifts later
    would not trip — acceptable for an observe-only tripwire; the real fix for
    that case is #472 options 1/2 (a live traded-contract feed).
    """
    if entry_v0_mark is None or avg_entry_price is None or opened_at is None:
        return False
    try:
        basis_dollars = abs(float(entry_v0_mark) - float(avg_entry_price)) * float(point_value)
    except (TypeError, ValueError):
        return False
    if basis_dollars < BASIS_DRIFT_ALERT_MIN_DOLLARS:
        return False

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    oa = opened_at
    if oa.tzinfo is None:                       # #473: naive DB timestamp is UTC
        oa = oa.replace(tzinfo=timezone.utc)

    # (a) multi session-day hold — wrap-aware so overnight sessions don't false-trip.
    if session_date(oa, session) != session_date(now, session):
        return True
    # (b) session known and inactive while the position is still open.
    if session is not None and not session.is_active(now):
        return True
    return False


def _basis_drift_throttle_open(
    last_alert_monotonic: Optional[float],
    now_monotonic: float,
    cooldown_s: float = 3600.0,
) -> bool:
    """#472: True when a basis-drift alert may fire — never alerted before
    (``last_alert_monotonic is None``) or the cooldown has elapsed.

    The 'never' sentinel is None, NOT 0.0: ``time.monotonic()``'s epoch is
    undefined (Linux = seconds since boot), so a 0.0 seed would suppress the
    FIRST alert during the process's first ``cooldown_s`` of uptime — a real
    producer fail-open, acute because ralph-live auto-restarts overnight
    (#643/#649) exactly when a gold position is most likely surviving a boundary.
    """
    if last_alert_monotonic is None:
        return True
    return (now_monotonic - last_alert_monotonic) >= cooldown_s


# Issue #658 (Component 3 of #653): NT stop-through-market SL rejection.
# When the market moves through the intended stop price during the ~3.5s
# entry round-trip, NT rejects the SL leg with one of these two messages.
_STOP_THROUGH_MARKET_PATTERNS = (
    "can't be placed below the market",
    "can't be placed above the market",
)


def _is_stop_through_market_error(error_msg: str) -> bool:
    """Return True when a bracket rejection is a stop-through-market SL leg failure.

    NT error classes:
      "Buy stop or buy stop limit orders can't be placed below the market."
      "Sell stop or sell stop limit orders can't be placed above the market."

    The entry fills before NT tries to attach the SL stop; the position is
    then naked. The caller should immediately fire an emergency flatten.
    """
    if not error_msg:
        return False
    lower = error_msg.lower()
    return any(p in lower for p in _STOP_THROUGH_MARKET_PATTERNS)


# Issue #1307: CrossTrade/NT can transiently fail its front-month instrument
# lookup before placing an order. Retry this narrow, pre-placement class once;
# all other rejections retain their existing handling below.
_TRANSIENT_QUOTE_PATTERNS = ("failed to quote instrument",)
_TRANSIENT_QUOTE_RETRY_DELAY_S = 1.0
_TRANSIENT_QUOTE_RETRY_MAX_AGE_S = 5.0


def _ct_position_matches_symbol(position: object, base_symbol: str) -> bool:
    """#1854: collision-safe root match of a CT position against a base symbol.

    Delegates to the shared #898 matcher so an SI seat is never matched onto a
    SIL position (or vice versa) — prefix matching is BANNED for instrument
    identity in this codebase.
    """
    return instrument_matches(getattr(position, "instrument", "") or "", base_symbol)


def _is_transient_quote_error(error_msg: str) -> bool:
    """Return True when CrossTrade rejected its pre-placement quote lookup."""
    if not error_msg:
        return False
    lower = error_msg.lower()
    return any(p in lower for p in _TRANSIENT_QUOTE_PATTERNS)


def _transient_retry_price_guard_ok(
    original_price: Optional[float],
    fresh_price: Optional[float],
    sl_ticks: Optional[float],
    tick_size: Optional[float],
) -> bool:
    """Fail closed unless the fresh quote remains within half the SL distance.

    An unbounded retry is exactly the materially different trade from the
    backtest fill that this guard exists to refuse; a bound we cannot compute
    is not a bound.
    """
    if original_price is None or fresh_price is None or sl_ticks is None or tick_size is None:
        return False
    try:
        original = float(original_price)
        fresh = float(fresh_price)
        stop_ticks = float(sl_ticks)
        tick = float(tick_size)
    except (TypeError, ValueError):
        return False
    from math import isfinite
    if stop_ticks <= 0 or tick <= 0 or not all(isfinite(value) for value in (
        original, fresh, stop_ticks, tick,
    )):
        return False
    return abs(fresh - original) <= (stop_ticks / 2.0) * tick


def _transient_retry_within_age(
    elapsed_s: float,
    max_age_s: float = _TRANSIENT_QUOTE_RETRY_MAX_AGE_S,
) -> bool:
    """Return whether the original signal is old enough to retry safely."""
    try:
        elapsed = float(elapsed_s)
        maximum = float(max_age_s)
    except (TypeError, ValueError):
        return False
    from math import isfinite
    if not isfinite(elapsed) or not isfinite(maximum):
        return False
    return 0.0 <= elapsed <= maximum


# #564/#570: fallback for the stale-fill move multiple when config can't be read.
# MUST mirror config.Settings.ralph_stale_fill_move_mult's default. #570 (v2)
# dropped 2.5 -> 1.5: the exit-kind gate (bracket-only) + the frame-consistent
# compare (entry/exit resolved to one frame via entry_v0_mark) closed the two
# false-positive sources that forced the wider 2.5, so 1.5 still fires the 243
# phantom (45.5pt vs 13.9pt = 3.3x) without flagging normal gold round-trips.
_DEFAULT_STALE_FILL_MOVE_MULT = 1.5

# #570 (M2): fallback for the absolute per-contract dollar move cap (second
# OR-gate) when config can't be read. MUST mirror
# config.Settings.ralph_stale_fill_abs_move_cap_usd's default. 0.0 disables it.
_DEFAULT_STALE_FILL_ABS_MOVE_CAP_USD = 2800.0

# #837: fallback for the bracket-scaled stale-signal adverse-move coefficient when
# config can't be read. MUST mirror config.Settings.ralph_stale_signal_move_k's
# default. <= 0 disables the gate entirely.
_DEFAULT_STALE_SIGNAL_MOVE_K = 0.5


def _stale_signal_move_tolerance_ticks(
    sl_ticks: int, tp_ticks: int, k: float
) -> Optional[float]:
    """#837: bracket-scaled tolerance (in ticks) for how far the market may run
    IN THE SIGNAL'S FAVOR, measured from the signal bar's close, before a
    catch-up / stale entry is a materially different trade than the backtest's
    ``opens[i+1]`` fill (adverse selection on already-run momentum).

    Returns the TIGHTER of ``k * sl_ticks`` (bound the fraction of the stop the
    late fill eats) and ``tp_ticks / 2`` (bound how much of the target has
    already been given up). Scaling to the bracket keeps gap catch-up available
    for slow, wide-bracket strategies while clamping fast, tight-bracket ones.

    Returns ``None`` when the gate cannot / should not apply:
      * ``k <= 0``            -> gate disabled by config,
      * neither bracket set   -> a bracketless seat has nothing to scale to.
    """
    if k <= 0:
        return None
    bounds: list[float] = []
    if sl_ticks and sl_ticks > 0:
        bounds.append(k * float(sl_ticks))
    if tp_ticks and tp_ticks > 0:
        bounds.append(float(tp_ticks) / 2.0)
    if not bounds:
        return None
    return min(bounds)


def _stale_signal_adverse_move_ticks(
    signal_close: float, current_price: float, is_long: bool, tick_size: float
) -> Optional[float]:
    """#837: SIGNED adverse move in ticks between the signal bar's close and the
    price the executor would fill at now.

    Positive => the market has already run IN THE SIGNAL'S DIRECTION (a long
    signal whose price rose, a short whose price fell) — i.e. the late entry is
    CHASING and eats into the trade's expectancy. Negative/zero => the market
    moved against the signal (a strictly better entry than the backtest assumed)
    or hasn't moved, which we never reject. Returns ``None`` when it cannot be
    computed (bad tick_size / missing price).
    """
    if tick_size is None or tick_size <= 0:
        return None
    if signal_close is None or current_price is None:
        return None
    try:
        delta = (
            (float(current_price) - float(signal_close))
            if is_long
            else (float(signal_close) - float(current_price))
        )
    except (TypeError, ValueError):
        return None
    return delta / float(tick_size)


# #570 (M1): exit-kind discriminant threaded into _close_position. The move-vs-
# bracket physical-impossibility invariant holds for a BRACKET exit — a confirmed
# round-trip whose exit is pinned to the bracket: the two paths that INFER a TP/SL
# exit from the broker position being gone (tp_sl_exit_detected,
# ct_tp_sl_exit_detected) AND the two that close against a REAL matched
# opposite-side exit fill (exit_fill_detected, nt_recovery — Forge CRITICAL-B,
# these carry the detector's stale-entry/fast-real-exit target class). A market
# FLATTEN (session/signal close via bar-close, reconcile, heartbeat) can
# legitimately settle far from the bracket, so the detector must NOT fire there
# (that was the alarm-fatigue source the wider 2.5 mult papered over). The default
# is "flatten" so a NEW (or accidentally-unclassified) call site fails SAFE — it
# cannot raise a spurious phantom alarm, only at worst miss one on an observe-only
# detector. (Currently 4 bracket call sites + 7 flatten; do NOT re-flip the four
# bracket sites to flatten without re-reading Forge CRITICAL-B on PR #682.)
_EXIT_KIND_BRACKET = "bracket"
_EXIT_KIND_FLATTEN = "flatten"

# #1337: persisted exit-attribution literals for live_positions.close_reason. exit_kind
# ("bracket"/"flatten") was never persisted and every emergency flatten collapsed to
# "flatten", so the post-market audit could not distinguish a naked-position remediation
# from a DLL/session/eval flatten. These are the values written to the column.
_CLOSE_REASON_NAKED_BRACKET = "naked_bracket_remediation"

# #1854: SL-equivalent exit attribution. Both values distinguish a DESIGNED-STOP
# remediation from the generic naked-bracket incident class:
#   - sl_overlap_flatten: the signal bar had already traded through the SL level
#     (sl_bar_overlap_observed), so the entry was dispatched WITHOUT a bracket
#     (NT would reject the stop leg) and the position is market-flattened on fill.
#   - sl_reject_flatten: the SL leg was rejected by NT (sync via CT status, or
#     async via the #752 OrderUpdate webhook) and the open entry was flattened.
_CLOSE_REASON_SL_OVERLAP = "sl_overlap_flatten"
_CLOSE_REASON_SL_REJECT = "sl_reject_flatten"

# #1854: bounded windows for the post-dispatch safety tasks. The overlap
# flatten-after-fill waits this long for the entry fill to appear in
# nt_executions (200ms-class local DB reads — zero CT REST budget) before
# falling back to a single CT REST position check; the async SL-reject watcher
# polls nt_order_events for the same style of window before handing the seat
# back to #1337 + reconcile.
_SL_OVERLAP_FILL_WAIT_S = 20.0
_SL_OVERLAP_POLL_INTERVAL_S = 0.25
_ASYNC_SL_REJECT_WINDOW_S = 30.0
_ASYNC_SL_REJECT_POLL_INTERVAL_S = 0.25
_COPY_ENTRY_REJECT_WINDOW_S = 120.0
_COPY_ENTRY_REJECT_POLL_INTERVAL_S = 1.0
# Keep a bounded week-long recovery window so a weekend restart still sees a
# reject that could not be persisted before shutdown. Verified rearm timestamps
# remain the authoritative lower bound, so this does not re-halt old incidents.
_COPY_ENTRY_REJECT_RECOVERY_LOOKBACK_S = 7 * 24 * 60 * 60
_COPY_REJECT_UNKNOWN_SOURCE_TRADE = "unknown-source-follower-reject"

# #577: grace floor (seconds) for the exit-window anchor. When THIS position's real
# entry fill cannot be matched in nt_executions (or fails the price-identity gate),
# the exit window is floored at opened_at - this grace so a fast NT-side TP/SL exit
# (whose fill can land 70ms-4s BEFORE the live_positions INSERT, receipts 4222/4189)
# is still inside the lookup window, while staying tight enough that a prior
# round-trip's exit is only matchable if it landed within this grace of the INSERT
# AND our own exit fill is absent.
_EXIT_FILL_ANCHOR_GRACE_S = 5.0

# #577 (review SFH MED-1 / Forge HIGH-1): lookback (seconds) for the entry-fill
# anchor lookup. The receipts (4222/4189) show the entry fill beats the
# live_positions INSERT by 70ms-4.3s, so 15s is generous for the legitimate case
# while making a same-price prior-entry collision (donchian/ORB re-entry at the
# same breakout level) require a sub-15s flip — and a sub-15s prior trip's exit
# is already inside the grace floor. A wider window buys nothing legitimate.
_ENTRY_FILL_ANCHOR_LOOKBACK_S = 15.0

# #584 (Forge MED): tight ACCEPTANCE proximity window (seconds) for the exit-fill
# set. The #577 candidacy window ([entry-anchor, now+30s]) spans the whole position
# lifetime, so a DIFFERENT same-account/same-instrument strategy's closing-side fills
# can fall inside it. Mirroring the #508 link-script ``MAX_LEG_DELTA_SECS`` (120s),
# only fills within this window of the most-recent (just-happened) exit fill compose
# the exit — split fills of one exit land within seconds of each other, while a
# neighbor strategy's fill earlier in the lifetime sits far from the burst. 120s is
# generous for any legitimate near-simultaneous bracket/market split fill while
# excluding an entry-adjacent neighbor fill; an exit legitimately staggered beyond it
# fails CLOSED (DEFER -> passed price), never booking a wrong-set weighted average.
_EXIT_FILL_CLUSTER_SECS = 120.0


def _fill_nt_epoch(row):
    """Epoch seconds of an ``nt_executions`` row's ``nt_time``, or ``None`` when the
    timestamp is absent or unparseable. Tz-aware and tz-naive timestamps both work
    (production reads both the anchor and the rows from the same UTC column, so they
    share a frame); ``None`` disables proximity filtering for that row."""
    ts = getattr(row, "nt_time", None)
    if ts is None:
        return None
    try:
        return ts.timestamp()
    except Exception:  # noqa: BLE001 — unknown timestamp shape -> treat as absent
        return None


def _cluster_exit_fills(rows, cluster_secs):
    """Tight ACCEPTANCE proximity gate for the exit-fill set (#584, mirrors the #508
    ``MAX_LEG_DELTA_SECS`` candidacy-vs-acceptance split).

    ``rows``: closing-side ``nt_executions`` row-likes ordered most-recent-first.
    ``cluster_secs``: keep only fills within this many seconds of the most-recent fill.

    The SQL candidacy window is generous (the whole position lifetime); this is the
    tight bound that keeps a same-account/same-instrument NEIGHBOR strategy's EARLIER
    closing-side fills out of the set, so a coincidental neighbor sum cannot book a
    weighted average over the WRONG fills. KNOWN LIMITATION (#508-class): this lookup
    attributes fills by account+base-instrument+close-side+time, NOT by position id —
    so if THIS position's own exit fill is missing/late in nt_executions AND a neighbor
    strategy runs the SAME account+instrument+close-side, the anchor can land on the
    neighbor's most-recent cluster and (if it sums to abs(position_qty)) book the
    neighbor's price. True position-scoped attribution needs a fill->position join key,
    which does not exist today (CrossTrade bracket order ids vs nt_executions.order_id
    are different namespaces) — tracked in #708. GUARD (#708): until then,
    `_lookup_broker_exit_fill_price` DEFERS to the passed price (and `load_strategies`
    pages the operator) for any seat whose (account, base instrument) is shared by two
    or more enabled seats, so this collision can never silently corrupt realized P&L;
    the current live config has no such shared seat, so the guard is a no-op. Fail-safe:
    when no row carries a usable
    ``nt_time`` (pure-logic tests / pre-timestamp rows) the rows are returned unchanged
    (back-compat — assembly + DEFER still applies); a row lacking a timestamp while
    others have one is dropped (production rows all carry ``nt_time``); any error
    returns the input unchanged so the caller's assembly + DEFER still governs."""
    try:
        if not rows:
            return rows
        anchor_e = _fill_nt_epoch(rows[0])  # rows ordered nt_time DESC -> most recent first
        if anchor_e is None:
            return rows  # no usable timestamp -> no proximity filtering (back-compat)
        kept = []
        for r in rows:
            e = _fill_nt_epoch(r)
            if e is None:
                continue  # timestamped anchor but this row has none -> drop
            if 0 <= anchor_e - e <= cluster_secs:
                kept.append(r)
        return kept
    except Exception:  # noqa: BLE001 — proximity gate must never break the close path
        return rows


def _exit_fill_qty(row):
    """Best-effort positive int contract quantity of an ``nt_executions`` exit-fill
    row, or ``None`` when it carries no usable quantity (NULL column / non-int).
    ``None`` disables quantity-matching for that row -> single-most-recent fallback
    (#584, mirrors the #508 link-script ``_cand_qty``)."""
    q = getattr(row, "quantity", None)
    if q is None:
        return None
    try:
        qi = abs(int(q))
    except (TypeError, ValueError):
        return None
    return qi if qi > 0 else None


def _assemble_exit_fill_price(rows, leg_size):
    """Resolve ONE position's realized exit price from its closing-side
    ``nt_executions`` rows (#584 multi-lot / split-fill fix), returning the
    quantity-WEIGHTED average price or ``0.0`` to DEFER.

    ``rows``: list of ``nt_executions`` row-likes (``.price``, ``.quantity``) for
        THIS position's closing side within the #577-anchored window, ordered
        most-recent-first.
    ``leg_size``: ``abs(position.quantity)`` — the contract count the exit must total.

    Mirrors the #508 ``_assemble_leg_fills`` UNAMBIGUOUS rule — it NEVER greedily
    guesses a subset. The bug #584 fixes is exactly that greedy default: the old
    ``ORDER BY nt_time DESC LIMIT 1`` booked ONE partial fill's price against the
    whole signed quantity, so a multi-lot exit landing as multiple rows at different
    prices realized P&L off one partial instead of the weighted average. Cases, in
    order:

      1. No row carries a usable quantity (NULL column / pure-logic tests): book the
         single most-recent fill ONLY if ``leg_size == 1`` (one fill IS the leg) —
         this preserves the pre-#584 behaviour for 1-lot seats. A multi-lot leg with
         no reliable quantities cannot be assembled -> DEFER (0.0).
      2. SOME but not all rows carry a quantity (mixed known/NULL): ambiguous — a
         single-nearest fallback would book one partial against a multi-lot leg
         (#508 Forge CRITICAL) -> DEFER.
      3. EVERY row carries a quantity (production path — ``nt_executions.quantity``
         populated): when the quantities sum EXACTLY to ``leg_size`` the rows ALL
         compose this exit unambiguously -> book the quantity-weighted average price.
         Otherwise (sum > ``leg_size`` means an extra neighbor-round-trip fill is
         in-window; sum < ``leg_size`` means the exit is incompletely filled / a leg
         is still late in ``nt_executions``) there is no unambiguous assembly ->
         DEFER (0.0). A row that composes the leg but has a NULL price also -> DEFER
         (cannot weight it).

    DEFER (0.0) leaves the realized leg on the passed price (the documented
    #473/#577 fail-safe) and NEVER books a wrong-quantity partial's price against the
    full position — the exact silent P&L corruption #584 is about."""
    if not rows or leg_size <= 0:
        return 0.0
    qtys = [_exit_fill_qty(r) for r in rows]
    prices = [getattr(r, "price", None) for r in rows]
    if all(q is None for q in qtys):
        # No reliable quantities: single most-recent fill is safe only for a 1-lot leg.
        return float(prices[0]) if leg_size == 1 and prices[0] is not None else 0.0
    if any(q is None for q in qtys):
        # Mixed known/NULL quantities -> cannot reconcile safely -> DEFER.
        return 0.0
    if any(p is None for p in prices):
        # A composing fill has no price -> cannot weight the average -> DEFER.
        return 0.0
    total = sum(qtys)
    if total != leg_size:
        # Extra (neighbor) or incomplete exit -> no unambiguous assembly -> DEFER.
        return 0.0
    weighted = sum(float(p) * q for p, q in zip(prices, qtys))
    return weighted / leg_size


def _frame_consistent_move(
    entry_price: float,
    exit_price: float,
    exit_source: str,
    entry_v0_mark: Optional[float],
) -> float:
    """#570 (M3, Forge): the realized round-trip move with entry and exit resolved
    into a SINGLE reference frame, so gold's ~25pt ``.v.0``-vs-traded-contract
    basis offset does not register as a spurious move on a normal round-trip.

    ``entry_price`` is the real (traded-contract) frame (``avg_entry_price``,
    #461). ``entry_v0_mark`` is the ``.v.0`` continuous mark snapshotted at entry
    (#461), so ``basis = entry_v0_mark - entry_price`` is the (assumed ~constant
    intraday) frame offset.

    The exit's frame depends on how it was resolved (``_resolve_exit_fill_price``):
      • ``"broker"`` — the real ``nt_executions`` traded-contract fill. Same frame
        as ``entry_price`` already (this is the production gold path post-#473),
        so the move is simply ``|exit - entry_price|``; no basis adjustment.
      • ``"passed"`` — the bar-close / bracket mark, whose frame is path-dependent
        (a ``_compute_bracket_exit_price`` result is already real-frame; a raw
        ``.v.0`` bar-close fallback is the ``.v.0`` frame). Since we cannot know
        which, take the MINIMUM of the real-frame move and the basis-corrected
        move: ``min(|exit - entry|, |(exit - basis) - entry|)``. This is
        false-positive-PROOF — whichever interpretation is the truthful same-frame
        one yields the small move, and the wrong interpretation (off by ~basis)
        is discarded by the min. A NULL ``entry_v0_mark`` (non-gold / pre-#461)
        gives basis 0, so both terms collapse to ``|exit - entry|`` unchanged.

    KNOWN LIMITATION (Forge/SFH MEDIUM, accepted for an observe-only detector):
    the ``min()`` can UNDER-report a TRUE phantom on a ``"passed"`` exit in the
    narrow case where the real entry fill was stale while the ``.v.0`` mark was
    simultaneously live (divergent basis), shrinking a real move. The modeled
    #564 class is a WHOLE-feed freeze where entry and ``entry_v0_mark`` are
    snapshotted at the same stale instant (basis ~0 -> both terms large -> still
    fires), and the dominant production gold path uses ``exit_source == "broker"``
    which bypasses ``min()``. The caller logs the RAW move next to ``fc_move`` so a
    borderline under-report is visible in post-market review.
    """
    try:
        e = float(entry_price)
        x = float(exit_price)
    except (TypeError, ValueError):
        return 0.0
    move_real = abs(x - e)
    if exit_source == "broker" or entry_v0_mark is None:
        return move_real
    try:
        basis = float(entry_v0_mark) - e
    except (TypeError, ValueError):
        return move_real
    move_basis_adj = abs((x - basis) - e)
    return min(move_real, move_basis_adj)


def _is_stale_fill_roundtrip(
    entry_price: float,
    exit_price: float,
    tp_ticks: int,
    sl_ticks: int,
    tick_size: float,
    move_mult: float,
    *,
    exit_source: str = "broker",
    entry_v0_mark: Optional[float] = None,
    point_value: float = 0.0,
    abs_move_cap_usd: float = 0.0,
) -> bool:
    """Issue #564/#570: is this closed BRACKET round-trip's realized move
    physically impossible under correct fills — i.e. a stale-entry-fill phantom?

    A bracketed strategy's TP/SL exit can only realize a move up to ~its widest
    bracket leg. When the NT sim-master feed froze on 2026-06-10 the GC entry
    booked at a ~45pt-stale price while the exit booked at the real market,
    producing a 45.5pt realized move against a 13.9pt TP bracket (3.3x) — an
    impossibility that booked a phantom +$4,550.

    #570 (v2) refinements:
      • Frame-consistent compare (M3): the move is ``_frame_consistent_move`` —
        entry and exit resolved into one frame via ``entry_v0_mark`` — so gold's
        ~25pt ``.v.0`` basis offset is no longer a spurious move and the ratio
        threshold can use the tighter 1.5 mult.
      • Absolute cap (M2): a second OR-gate fires when the per-contract dollar
        move BOTH exceeds ``abs_move_cap_usd`` AND exceeds the bracket distance,
        catching wide-bracket phantoms (259-class) the ratio is too loose for,
        without flagging a legit at-bracket exit on a very wide bracket.

    NOTE: the exit-kind gate (M1) lives in ``_close_position`` — this helper is
    only invoked for bracket exits, so it assumes the move-vs-bracket invariant
    applies.

    Returns True when the frame-consistent move exceeds either gate. Guard: a
    strategy with NO bracket (tp_ticks == sl_ticks == 0) or a non-positive
    ``tick_size``/``move_mult`` has no reference distance, so it can never be
    flagged (returns False) — never divide-by-zero, never false-flag a
    bracketless strategy.
    """
    try:
        bracket_dist = max(int(tp_ticks or 0), int(sl_ticks or 0)) * float(tick_size or 0.0)
    except (TypeError, ValueError):
        return False
    if bracket_dist <= 0 or move_mult <= 0:
        return False

    move = _frame_consistent_move(entry_price, exit_price, exit_source, entry_v0_mark)

    # Gate 1 (ratio): move dwarfs the bracket by more than move_mult.
    if move > move_mult * bracket_dist:
        return True

    # Gate 2 (absolute $ cap, M2): a wide bracket can make move_mult*bracket too
    # loose to catch a real phantom. Fire when the per-contract dollar move clears
    # the absolute cap AND the move exceeds the bracket (so a legitimate
    # at-bracket exit — move ~= bracket — on an even wider bracket is never
    # flagged). Disabled when cap or point_value is non-positive.
    try:
        cap = float(abs_move_cap_usd or 0.0)
        pv = float(point_value or 0.0)
    except (TypeError, ValueError) as _cap_e:
        # Gate 1 already ran; the absolute cap is a backstop. Make the swallow
        # visible (Forge/SFH LOW) rather than silently disabling Gate 2.
        log.debug("stale_fill_abs_cap_cast_failed: %s — Gate 2 skipped (#570)", _cap_e)
        return False
    if cap > 0 and pv > 0 and move > bracket_dist and (move * pv) > cap:
        return True

    return False


@dataclass
class LiveStrategy:
    """A strategy enabled for live trading."""

    id: int  # live_strategies.id
    winner_id: str  # UUID
    winner_name: str  # winners.name (e.g., "Alpha Monk")
    strategy_type_id: str
    instrument_id: str
    parameters: dict
    sim_account_id: int
    tradovate_account_id: str
    role: str
    broker_account_name: str = ""  # CrossTrade: NinjaTrader sim account name (e.g., "SimRalph-1")
    # #1097: per-seat executor cohort. Existing and defensively-constructed
    # strategies stay on stable unless explicitly designated by the guarded CLI.
    executor_revision: str = "stable"
    # #1943: monotonically increasing assignment authorization revision.  This
    # is loaded with the DB eligibility snapshot so a grant/revoke/configuration
    # change is visible to the hot-reload fingerprint and dispatch guard.
    authorization_revision: int = 0
    configuration_fingerprint: str = ""
    winner_instrument_id: str = ""  # Preserve DB identity alongside the canonical feed key.
    contract_size: float = 1.0
    max_positions: Optional[int] = None
    daily_loss_limit: Optional[float] = None
    max_drawdown: Optional[float] = None
    session: Optional[SessionConfig] = None

    # Runtime state
    current_position: int = 0
    # #1659: local execution-intent UUID for the currently observed source round.
    # It is never presented as a NinjaTrader-native order or execution identifier.
    current_execution_intent_id: Optional[str] = None
    daily_pnl: float = 0.0
    total_pnl: float = 0.0
    unrealized_pnl: float = 0.0  # V4.1.14: refreshed each tick by _update_position_prices; used for daily_loss_limit check
    last_signal_time: Optional[datetime] = None
    last_trade_date: Optional[date] = None

    # Tradovate contract ID and symbol (resolved at startup)
    contract_id: Optional[int] = None
    contract_symbol: Optional[str] = None  # e.g., "NQH6" — required by Tradovate API

    # Instrument config for P&L and tick conversion
    point_value: float = 20.0  # Dollar value per point (NQ=20, GC=100, ES=50)
    tick_size: float = 0.25  # Price distance per tick (ES/MES=0.25, NQ/MNQ=0.25, GC=0.1)

    # V4.0.4: Translated instrument/quantity for fractional contract sizes
    # When contract_size < 1.0 on a has-mini instrument, we trade the mini instead
    live_instrument_id: Optional[str] = None
    live_quantity: Optional[int] = None

    # V4.1.7: Signal warmup state — tracks simulated position from replaying
    # today's signal history on startup. Prevents opposite-direction entries.
    warmup_position: int = 0  # 0=flat, 1=long, -1=short
    warmup_entry_price: float = 0.0

    # V4.1.9: Daily entry counter — prevents churning strategies from
    # racking up excessive round-trips (commission drag). Reset at session start.
    entries_today: int = 0
    max_entries_per_day: int = 10  # Default cap; overridable per strategy

    # V4.1.12: Signal-bar deduplication — prevents re-entry on the same signal
    # bar after a fast SL exit. The backtester takes one trade per signal bar;
    # without this, the executor re-enters 4x in 90 seconds on tight-SL strategies.
    _last_entry_bar_time: Optional[datetime] = None

    # V4.1.42 (issues #270, #271): Watermark of newest bar evaluated by
    # generate_signal. When set, generate_signal evaluates only bars NEW since
    # this timestamp — preventing phantom trades from data-revision-induced
    # signal flips (#270) and widening the lookback after a gap to catch missed
    # signals (#271). Reset to None on the daily boundary so each session
    # starts fresh; also None on startup/restart, in which case the narrow
    # base_lookback runs to preserve V4.1.7 startup semantics.
    _last_evaluated_bar_time: Optional[datetime] = None

    # V4.1.16: Orphan-quarantine state. Set when a flatten fails after retries —
    # the broker still holds the position but Ralph cannot close it. Cleared
    # only by clear_orphan CLI after operator verifies broker is flat. While
    # set, risk.disable_strategy keeps new entries blocked.
    orphan_quarantined_at: Optional[datetime] = None

    # V4.1.28 (issue #102): Copy-trade follower account names that mirror this
    # strategy's sim master via CrossTrade copy-trade. Populated from the
    # prop_farm_accounts JOIN at load_strategies time. Empty list means
    # sim-only strategy (no real-money follower) and follower-divergence
    # checks are skipped — no DB or CT calls fire.
    follower_accounts: list[str] = field(default_factory=list)

    # V4.1.33 (issue #186): Distinct prop-firm names attached to follower
    # accounts (e.g., ['bulenox', 'mffu']). Empty list means sim-only
    # strategy with no real-money follower. Used by the news-lockout gate
    # in _check_firm_news_lockout to decide whether to suppress entries.
    follower_firms: list[str] = field(default_factory=list)

    # V4.1.44 (issue #313): Per-strategy entry-timing A/B flag.
    # 'signal_close' (DEFAULT) — V4.1.43 behavior verbatim, market order
    # submitted on the signal bar's close.
    # 'next_bar_open' — order is deferred until the next bar prints in the
    # live md_feed; the deferred dispatch fires from
    # StrategyExecutor._process_pending_next_bar_entries on the tick after
    # the next bar's close is observed. This is executor dispatch ONLY; never
    # use it to infer backtest fills (see execution_verify._backtest_entry_semantic).
    # Default value is 'signal_close' so
    # any defensively-constructed in-memory LiveStrategy (tests, future
    # refactors) inherits legacy semantics. DB-side NOT NULL + CHECK
    # constraint (migration v4-1-44) is the canonical guarantee.
    entry_timing_mode: str = "signal_close"

    # #387 (real-balance drawdown gate): live balance + firm context for the
    # most-at-risk non-terminal prop_farm_accounts row linked to this sim
    # master. All None when there is no real-money follower (e.g. SimRalph
    # bench seats) — in which case the risk gate is a no-op (fail-open).
    real_balance: Optional[float] = None
    real_hwm: Optional[float] = None
    real_account_size: Optional[float] = None
    real_firm: Optional[str] = None
    real_drawdown_type: Optional[str] = None
    real_account_status: Optional[str] = None
    real_apex_trail_type: Optional[str] = None
    real_account_created_at: Optional[datetime] = None
    # #829: NT account_name of the most-at-risk prop_farm_accounts row (the SAME
    # row that supplies real_hwm / real_firm above). This is the join key into
    # nt_account_snapshots (keyed on account_name) for the fail-closed firm-floor
    # snapshot breaker. None for bench seats or a real row with a NULL account_name
    # (the #553 gap) — in which case no snapshot resolves and the breaker fails
    # CLOSED (blocks) for that real seat.
    real_account_name: Optional[str] = None
    # #476: when prop_farm_accounts.balance_updated_at was last stamped. Naive UTC
    # (mirrors the DB TIMESTAMP column). Drives the max_drawdown breaker's staleness
    # guard via _compute_real_balance_stale(); None → treated as STALE (fail-safe).
    real_balance_updated_at: Optional[datetime] = None

    # #388 (historical_pnl carry-forward): cumulative P&L carried across
    # strategy-switch / data-refresh resets of live_strategies.total_pnl.
    # Defaults to 0.0 so the max_drawdown breaker is unchanged when absent.
    historical_pnl: float = 0.0

    # #516: profit-target dollar amount for the linked prop_farm_accounts row,
    # populated ONLY when that row's status='eval'. A non-None value is the
    # eval-seat sentinel for the real-time eval-take: it both carries the target
    # AND means "this is an eval seat." None for funded/pa/bench seats means the
    # eval-take never fires.
    real_profit_target: Optional[float] = None
    real_eval_account_id: Optional[int] = None

    # #553: True when this sim master has ANY non-terminal prop_farm_accounts row
    # (status IN eval/eval_passed/pa_pending/pa_active/funded/payout_received),
    # regardless of account_name. This is the balance-INDEPENDENT and
    # account_name-INDEPENDENT real-account signal that drives has_real_account in
    # risk.can_trade. follower_accounts (the prior #550 signal) is account_name-
    # gated (its LATERAL join requires pfa.account_name IS NOT NULL), so a funded
    # row with a NULL account_name yielded has_real_account=False and fell to the
    # phantom .v.0 path the #550 family exists to kill. Defaults False so bench /
    # SimRalph seats (no prop row) keep byte-identical phantom-path behavior.
    has_real_prop_account: bool = False


class StrategyExecutor:
    """Live strategy executor."""

    def _containment_audit_state(self) -> ContainmentAudit:
        """Lazily build observation-only evidence for full and logic-only executors."""
        audit = getattr(self, "_containment_audit", None)
        if audit is None:
            audit = ContainmentAudit()
            self._containment_audit = audit
        return audit

    def _containment_policy_snapshot(
        self, strategy=None, *, follower: str | None = None, halt_enabled: bool | None = None,
    ) -> dict:
        """Return bounded, allowlisted identity and only known effective policy facts."""
        if strategy is None:
            return {}
        raw_followers = getattr(strategy, "follower_accounts", None)
        followers = (
            sorted({item for item in raw_followers if isinstance(item, str) and item.strip()})
            if isinstance(raw_followers, (list, tuple)) else []
        )
        # The audit writer bounds identities at 64. Preserve total cardinality so
        # an oversized topology remains observable without dropping its receipt.
        bounded_followers = followers[:64]
        source = getattr(strategy, "broker_account_name", None)
        contract = self._copy_episode_canonical_contract(strategy)
        bindings = [
            {
                "source_account": source,
                "follower_account": account,
                "canonical_contract": contract,
                "enabled": True,
            }
            for account in bounded_followers
            if isinstance(source, str) and source.strip() and contract
        ]
        snapshot = {
            "binding": self._copy_episode_route_is_exact(strategy, follower)
            if follower is not None else False,
            "follower_count": len(followers),
            "follower_accounts": bounded_followers,
            "bindings": bindings,
        }
        strategy_type = getattr(strategy, "strategy_type_id", None)
        if isinstance(strategy_type, str) and strategy_type:
            snapshot["strategy_type"] = strategy_type
        elif isinstance(strategy_type, int) and not isinstance(strategy_type, bool):
            # The audit writer accepts normalized text policy identities only.
            snapshot["strategy_type"] = str(strategy_type)
        if halt_enabled is not None:
            # Callers pass this only after the effective policy was evaluated at
            # the observation boundary; do not infer True from a route callback.
            snapshot["halt_enabled"] = halt_enabled
        return snapshot

    def _containment_policy_snapshot_best_effort(
        self, strategy=None, *, follower: str | None = None, halt_enabled: bool | None = None,
    ) -> dict:
        """Build observation-only policy evidence without affecting operations."""
        try:
            return self._containment_policy_snapshot(
                strategy, follower=follower, halt_enabled=halt_enabled,
            )
        except Exception as exc:
            # Keep the error evidence bounded: the ledger accepts an unknown
            # policy as {}, while this fixed-shape log identifies instrumentation
            # failure without retaining strategy/configuration payloads.
            log.warning("containment_policy_snapshot_failed: error=%s", type(exc).__name__)
            return {}

    def _record_containment(
        self, event_kind: str, outcome: str, *, strategy=None, follower: str | None = None,
        before: dict | None = None, after: dict | None = None,
        halt_enabled: bool | None = None, policy_snapshot: dict | None = None,
        source_account: str | None = None, canonical_contract: str | None = None,
    ) -> None:
        """Best-effort lifecycle receipt; no audit failure may alter execution."""
        try:
            source = source_account if source_account is not None else (
                getattr(strategy, "broker_account_name", None) if strategy is not None else None
            )
            contract = canonical_contract if canonical_contract is not None else (
                self._copy_episode_canonical_contract(strategy) if strategy is not None else None
            )
            snapshot = policy_snapshot if policy_snapshot is not None else self._containment_policy_snapshot_best_effort(
                strategy, follower=follower, halt_enabled=halt_enabled,
            )
            self._containment_audit_state().record(
                event_kind, outcome, strategy_id=getattr(strategy, "id", None),
                source_account=source, follower_account=follower, canonical_contract=contract,
                before=before, after=after, policy_snapshot=snapshot,
            )
        except Exception as exc:
            log.warning("containment_audit_record_failed: event=%s error=%s", event_kind, type(exc).__name__)

    def _record_copy_episode_containment(
        self, event_kind: str, outcome: str, route: CopyRoute, before: dict, after: dict,
    ) -> None:
        """Adapter passed to CopyEpisodeTracker without giving it DB access."""
        try:
            contexts = getattr(self, "_copy_episode_policy_context", {})
            context = contexts.get(route.halt_key, {})
            strategy_id = context.get("strategy_id") if isinstance(context, dict) else None
            snapshot = context.get("policy_snapshot", {}) if isinstance(context, dict) else {}
            # Tracker callbacks can also occur during startup hydration/rearm,
            # when no live strategy observation supplied an identity. Keep that
            # unknown rather than attributing the route to a guessed strategy.
            if not isinstance(strategy_id, int) or isinstance(strategy_id, bool):
                strategy_id = None
            self._containment_audit_state().record(
                event_kind, outcome, strategy_id=strategy_id,
                source_account=route.source_account, follower_account=route.follower_account,
                canonical_contract=route.canonical_contract, before=before, after=after,
                policy_snapshot=snapshot,
            )
        except Exception as exc:
            log.warning("copy_episode_containment_schedule_failed: %s", type(exc).__name__)

    def _timing_begin_pass(self) -> None:
        try:
            timing = getattr(self, "_loop_timing", None)
            if timing is not None:
                timing.begin_pass()
        except Exception as exc:
            log.debug("executor_timing_begin_failed: error=%s", type(exc).__name__)

    def _timing_start(self, phase: str, *, context: str | int | None = None) -> bool:
        """Best-effort timing boundary; return whether this call opened a frame."""
        try:
            timing = getattr(self, "_loop_timing", None)
            if timing is None:
                return False
            timing.start(phase, context=context)
            return True
        except Exception as exc:
            log.debug("executor_timing_start_failed: phase=%s error=%s", phase, type(exc).__name__)
            return False

    def _timing_finish(self, outcome: str = "success") -> None:
        try:
            timing = getattr(self, "_loop_timing", None)
            if timing is not None:
                timing.finish_active(outcome)
        except Exception as exc:
            log.debug("executor_timing_finish_failed: error=%s", type(exc).__name__)

    def _timing_finish_pass(self, outcome: str) -> None:
        """Finish a pass and expose a bounded slow-pass receipt without I/O."""
        try:
            timing = getattr(self, "_loop_timing", None)
            result = timing.finish_pass(outcome) if timing is not None else None
            if result is None or not result["slow"]:
                return
            now = _time_mod.monotonic()
            last_log = getattr(self, "_last_slow_timing_log", 0.0)
            if now - last_log < 30.0:
                return
            self._last_slow_timing_log = now
            log.warning(
                "executor_slow_pass: elapsed_seconds=%.3f outcome=%s slowest_phase=%s "
                "slowest_phase_seconds=%.3f slowest_strategy=%s position_read_count=%d "
                "position_read_seconds=%.3f sample_overflow=%d",
                result["elapsed_seconds"], result["outcome"], result["slowest_phase"],
                result["slowest_phase_seconds"], result["slowest_strategy"],
                result["position_read_count"], result["position_read_seconds"],
                result["sample_overflow"],
            )
        except Exception as exc:
            log.debug("executor_timing_pass_failed: error=%s", type(exc).__name__)

    def _copy_episode_state(self) -> CopyEpisodeTracker:
        """Return the #1659 tracker, including for logic-only ``__new__`` tests.

        The tracker is intentionally local until a complete position observation
        is available.  This avoids treating a missing/degraded follower read as
        proof that a copy occurred.
        """
        tracker = getattr(self, "_copy_episode_tracker", None)
        if tracker is None:
            try:
                from src.config import get_settings
                exit_debounce_seconds = float(
                    get_settings().ralph_copy_episode_exit_debounce_seconds
                )
            except Exception:
                exit_debounce_seconds = 5.0
            tracker = CopyEpisodeTracker(
                exit_debounce=timedelta(seconds=max(0.0, exit_debounce_seconds)),
                persist=lambda episode: persist_copy_episode(get_db, episode, logger=log),
                persist_halt=lambda route, episode: persist_copy_route_halt(get_db, route, episode, logger=log),
                record_containment=self._record_copy_episode_containment,
            )
            self._copy_episode_tracker = tracker
            self._copy_episode_halts_hydrated = False
            self._copy_episode_halt_load_failed = False
        return tracker

    def _hydrate_copy_episode_halts(self, *, force: bool = False) -> bool:
        """Load durable halts before normal-entry dispatch; DB uncertainty blocks.

        ``load_active_copy_route_halts`` historically returns an empty set for a
        read failure, so use its strict mode here rather than mistaking failure
        for a verified absence of active route halts.
        """
        tracker = self._copy_episode_state()
        if (getattr(self, "_copy_episode_halts_hydrated", False)
                and not getattr(self, "_copy_episode_halt_load_failed", False)
                and not force):
            return True
        try:
            tracker.restore_halts(load_active_copy_route_halts(get_db, logger=log, strict=True))
            tracker.restore_rejected_entry_halts(load_active_copy_route_halts(
                get_db, logger=log, strict=True, reason="follower_entry_rejected",
            ))
            tracker.restore_episodes(load_open_copy_episodes(get_db, logger=log, strict=True))
        except Exception as exc:
            self._copy_episode_halts_hydrated = False
            self._copy_episode_halt_load_failed = True
            self._record_containment("containment_hydration", "failed", before={}, after={"error": type(exc).__name__})
            log.error("copy_episode_halt_hydration_failed: %s", type(exc).__name__)
            return False
        self._copy_episode_halts_hydrated = True
        self._copy_episode_halt_load_failed = False
        halted_routes = sorted(
            tracker.halted_routes,
            key=lambda route: (route.source_account, route.follower_account, route.canonical_contract),
        )
        # One bounded receipt per restored route keeps identity evidence intact
        # even when an account has more than the audit's 64-binding batch cap.
        if not halted_routes:
            self._record_containment(
                "containment_hydration", "baseline_observed", before={},
                after={"halted_routes": 0},
            )
        for route in halted_routes:
            self._record_containment(
                "containment_hydration", "halted_route_observed", follower=route.follower_account,
                source_account=route.source_account, canonical_contract=route.canonical_contract,
                before={}, after={"halted": True, "halted_routes": len(halted_routes)},
                # `enabled` is the observed restored route state. Do not claim
                # that the current effective halt policy is enabled.
                policy_snapshot={"bindings": [{
                    "source_account": route.source_account,
                    "follower_account": route.follower_account,
                    "canonical_contract": route.canonical_contract,
                    "enabled": True,
                }]},
            )
        return True

    @staticmethod
    def _copy_episode_canonical_contract(strategy) -> str:
        """Resolve the exact durable contract key used by #1659 route state."""
        for attribute in ("canonical_contract", "live_instrument_id", "instrument_id"):
            value = getattr(strategy, attribute, None)
            if isinstance(value, str) and value.strip():
                return value
        return ""

    @staticmethod
    def _copy_episode_route_is_exact(strategy, follower_account: str) -> bool:
        """Prove the currently-supported one-source/one-follower topology."""
        followers = getattr(strategy, "follower_accounts", None)
        source = getattr(strategy, "broker_account_name", None)
        return (
            isinstance(source, str) and bool(source.strip())
            and isinstance(followers, (list, tuple))
            and len(followers) == 1
            and isinstance(followers[0], str) and followers[0].strip() == follower_account
        )

    def _lookup_copy_episode_source_identity(
        self, source_account: str, canonical_contract: str
    ) -> str | None:
        """Recover one durable local source identity after an executor restart."""
        try:
            from sqlalchemy import text
            with get_db() as db:
                rows = db.execute(text("""
                    SELECT ei.id::text
                      FROM execution_intents ei
                      JOIN live_orders lo ON lo.id = ei.live_order_id
                     WHERE ei.source_account = :source_account
                       AND ei.canonical_contract = :canonical_contract
                       AND lo.status IN ('Sent', 'Pending', 'PartiallyFilled', 'Filled', 'Unknown', 'Uncertain')
                     ORDER BY ei.created_at DESC
                     LIMIT 2
                """), {
                    "source_account": source_account,
                    "canonical_contract": canonical_contract,
                }).fetchall()
        except Exception as exc:
            log.warning("copy_episode_source_identity_lookup_failed: %s", type(exc).__name__)
            return None
        if len(rows) != 1:
            return None
        value = rows[0][0]
        return value if isinstance(value, str) and value.strip() else None

    def _copy_episode_halts_enabled(self, strategy=None) -> bool:
        """Return whether #1659 containment, rather than observation, is armed."""
        override = getattr(self, "_copy_episode_halt_enabled", None)
        if isinstance(override, bool):
            return override
        try:
            from src.config import get_settings
            settings = get_settings()
            if bool(settings.ralph_copy_episode_route_halt_enabled):
                return True
            source = getattr(strategy, "broker_account_name", "") if strategy is not None else ""
            allowlist = getattr(settings, "ralph_copy_episode_route_halt_source_allowlist", "")
            return bool(source and source in {item.strip() for item in allowlist.split(",") if item.strip()})
        except Exception:
            return False

    def _copy_episode_entry_permitted(self, strategy, canonical_contract: str) -> tuple[bool, str | None]:
        """Gate only a *new normal source entry* on exact durable route state."""
        followers = getattr(strategy, "follower_accounts", None)
        source = getattr(strategy, "broker_account_name", None)
        if not isinstance(source, str) or not source.strip() or not isinstance(followers, (list, tuple)):
            if not isinstance(followers, (list, tuple)) or followers:
                return False, "copy_episode_topology_unverified"
            if not self._copy_episode_halts_enabled(strategy):
                return True, None
            return False, "copy_episode_topology_unverified"
        if not followers and not self._copy_episode_halts_enabled(strategy):
            # Sim-only/no-follower seats do not participate in copy containment.
            # Keep their existing observe-only behavior even if the shared halt
            # store is unavailable.
            return True, None
        if followers and (not isinstance(canonical_contract, str) or not canonical_contract.strip()):
            return False, "copy_episode_contract_unverified"
        if len(followers) != 1 or not isinstance(followers[0], str) or not followers[0].strip():
            # Rejected-entry halts remain authoritative for every exact route,
            # including legacy multi-follower seats that #1659 cannot observe.
            if not self._copy_episode_halts_enabled(strategy):
                if not self._hydrate_copy_episode_halts():
                    return False, "copy_episode_reject_state_unavailable"
                tracker = self._copy_episode_state()
                valid_followers = []
                for follower in followers:
                    if not isinstance(follower, str) or not follower.strip():
                        continue
                    valid_followers.append(follower)
                    route = CopyRouteKey(source, follower, canonical_contract)
                    if tracker.is_rejected_entry_halted(route):
                        return False, "copy_episode_follower_entry_rejected"
                    if tracker.halt_persistence_failed_for(route):
                        return False, "copy_episode_reject_state_unavailable"
                if len(valid_followers) != len(followers):
                    return False, "copy_episode_topology_unverified"
                if not getattr(self, "_copy_entry_reject_recovery_enabled", True):
                    return True, None
                for follower in valid_followers:
                    route = CopyRouteKey(source, follower, canonical_contract)
                    try:
                        recovered = self._lookup_recent_copy_entry_rejection(
                            route, max_age_seconds=_COPY_ENTRY_REJECT_RECOVERY_LOOKBACK_S,
                            strategy_id=getattr(strategy, "id", None),
                        )
                    except Exception as exc:
                        log.error("copy_entry_reject_recovery_unavailable: %s", type(exc).__name__)
                        tracker.arm_route_unavailable(CopyRoute(
                            source, follower, canonical_contract, "recovery-unavailable",
                        ))
                        return False, "copy_episode_reject_state_unavailable"
                    if recovered is not None:
                        event_time = recovered.get("nt_time")
                        event_iso = event_time.isoformat() if hasattr(event_time, "isoformat") else event_time
                        tracker.arm_rejected_entry_halt(
                            CopyRoute(source, follower, canonical_contract,
                                      _COPY_REJECT_UNKNOWN_SOURCE_TRADE),
                            evidence={"event": {**recovered, "nt_time": event_iso},
                                      "nt_time": event_iso, "source_entry_at": event_iso,
                                      "source_entry_at_kind": "follower_reject_time",
                                      "source_trade_id_kind": "unknown",
                                      "recovered_after_restart": True},
                            persist=lambda r, e: persist_rejected_entry_route_halt(get_db, r, e, logger=log),
                        )
                        return False, "copy_episode_follower_entry_rejected"
                return True, None
            return False, f"copy_episode_topology_not_one_to_one: fanout={len(followers)}"
        if not isinstance(canonical_contract, str) or not canonical_contract.strip():
            return False, "copy_episode_contract_unverified"
        if not self._hydrate_copy_episode_halts():
            # A durable-state read failure is global: no route can prove that it
            # is safe while active halts are unavailable.
            return False, "copy_episode_halt_state_unavailable"
        route = CopyRouteKey(source, followers[0], canonical_contract)
        tracker = self._copy_episode_state()
        # This containment is always armed: a broker rejection can mean the
        # follower is liquidation-only even while #1659 remains shadow-only.
        if tracker.is_rejected_entry_halted(route):
            return False, "copy_episode_follower_entry_rejected"
        if tracker.halt_persistence_failed_for(route):
            return False, (
                "copy_episode_halt_persistence_unavailable"
                if self._copy_episode_halts_enabled(strategy)
                else "copy_episode_reject_state_unavailable"
            )
        if tracker.halt_persistence_failed:
            if not self._hydrate_copy_episode_halts(force=True):
                return False, "copy_episode_halt_state_unavailable"
        if tracker.has_pending_exit(route) and self._copy_episode_halts_enabled(strategy):
            return False, "copy_episode_episode_pending"
        if tracker.is_halted(route) and self._copy_episode_halts_enabled(strategy):
            return False, "copy_episode_route_halted"
        # Recover a rejection that landed after a CT send but before an
        # executor restart. The native event is authoritative and the join
        # excludes events that predate a verified operator rearm.
        if not getattr(self, "_copy_entry_reject_recovery_enabled", True):
            return True, None
        try:
            recovered = self._lookup_recent_copy_entry_rejection(
                route, max_age_seconds=_COPY_ENTRY_REJECT_RECOVERY_LOOKBACK_S,
                strategy_id=getattr(strategy, "id", None),
            )
        except Exception as exc:
            log.error("copy_entry_reject_recovery_unavailable: %s", type(exc).__name__)
            return False, "copy_episode_reject_state_unavailable"
        if recovered is not None:
            evidence = {
                "event": {**recovered, "nt_time": recovered.get("nt_time").isoformat() if hasattr(recovered.get("nt_time"), "isoformat") else recovered.get("nt_time")},
                "nt_time": recovered.get("nt_time").isoformat() if hasattr(recovered.get("nt_time"), "isoformat") else recovered.get("nt_time"),
                "source_entry_at": recovered.get("nt_time").isoformat() if hasattr(recovered.get("nt_time"), "isoformat") else recovered.get("nt_time"),
                "source_entry_at_kind": "follower_reject_time",
                "source_trade_id_kind": "unknown",
                "recovered_after_restart": True,
            }
            tracker.arm_rejected_entry_halt(
                CopyRoute(route.source_account, route.follower_account, route.canonical_contract,
                          _COPY_REJECT_UNKNOWN_SOURCE_TRADE),
                evidence=evidence,
                persist=lambda r, e: persist_rejected_entry_route_halt(get_db, r, e, logger=log),
            )
            return False, "copy_episode_follower_entry_rejected"
        if not self._copy_episode_halts_enabled(strategy):
            return True, None
        # A failed armed halt write is route-local only after a strict reload
        # proves durable halt state is still readable. If that reload fails,
        # containment must fail closed for every route rather than silently
        # treating a global durable-state outage as one route's write failure.
        if tracker.halt_persistence_failed:
            if not self._hydrate_copy_episode_halts(force=True):
                return False, "copy_episode_halt_state_unavailable"
            if tracker.halt_persistence_failed_for(route):
                return False, "copy_episode_halt_persistence_unavailable"
        if tracker.is_halted(route):
            return False, "copy_episode_route_halted"
        return True, None

    def _lookup_recent_copy_entry_rejection(
        self, route: CopyRouteKey, *, max_age_seconds: int, strategy_id: int | None = None,
    ) -> Optional[dict]:
        """Find an un-rearmed copied-entry rejection for restart recovery."""
        from sqlalchemy import text
        if strategy_id is None:
            raise ValueError("strategy identity is required for rejection recovery")
        with get_db() as db:
            db.execute(text("SET LOCAL statement_timeout = '250ms'"))
            row = db.execute(text("""
                SELECT e.order_id, e.order_action, e.order_type, e.nt_time, e.native_reason
                  FROM nt_order_events e
             LEFT JOIN follower_copy_route_halts h
                    ON h.source_account = :source_account
                   AND h.follower_account = :follower_account
                   AND h.canonical_contract = :canonical_contract
                 WHERE e.account = :follower_account
                   AND e.instrument LIKE :instrument_pattern
                   AND BTRIM(e.order_name) = 'Copied'
                   AND e.order_state IN ('Rejected', 'Reject')
                   AND e.order_type = 'Market'
                   AND e.nt_time >= CURRENT_TIMESTAMP - (:lookback * INTERVAL '1 second')
                   AND e.nt_time > COALESCE(h.rearmed_at, '-infinity'::timestamptz)
                   AND EXISTS (
                       SELECT 1
                         FROM execution_intents ei
                         JOIN live_orders lo ON lo.id = ei.live_order_id
                        WHERE lo.live_strategy_id = :strategy_id
                          AND ei.source_account = :source_account
                          AND ei.canonical_contract = :canonical_contract
                          AND lo.action = e.order_action
                          AND lo.signal_reason LIKE CASE
                              WHEN e.order_action = 'Buy' THEN 'entry_long%%'
                              ELSE 'entry_short%%' END
                          AND ei.created_at <= e.nt_time
                          -- live_orders.created_at is UTC timestamp without time zone.
                          AND e.nt_time BETWEEN
                              (lo.created_at AT TIME ZONE 'UTC') - INTERVAL '120 seconds'
                              AND (lo.created_at AT TIME ZONE 'UTC') + INTERVAL '120 seconds'
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM nt_order_events f
                        WHERE f.account = e.account
                          AND f.order_id = e.order_id
                          AND f.order_state IN ('Filled', 'Fill')
                          AND f.nt_time > e.nt_time
                   )
                 ORDER BY e.nt_time DESC
                 LIMIT 1
            """), {
                "source_account": route.source_account, "follower_account": route.follower_account,
                "canonical_contract": route.canonical_contract,
                "instrument_pattern": f"{instrument_root(route.canonical_contract)} %",
                "lookback": max_age_seconds, "strategy_id": strategy_id,
            }).fetchone()
        if row is None:
            return None
        return {"order_id": row[0], "order_action": row[1], "order_type": row[2], "nt_time": row[3], "native_reason": row[4]}

    def _copy_episode_entry_block_reason(self, strategy, canonical_contract: str) -> str | None:
        """Return an auditable normal-entry block reason, if containment applies."""
        permitted, reason = self._copy_episode_entry_permitted(strategy, canonical_contract)
        return None if permitted else reason

    async def _observe_copy_episodes_from_divergences(self, strategy, divergences) -> None:
        """Bridge the complete follower check to #1659 before its handler.

        `_check_follower_divergence` sets both fields only after its settled
        CrossTrade read and reconfirmation.  An empty divergence set is evidence
        of equality only when that read succeeded; otherwise this method does
        nothing rather than manufacturing a follower fill/pass.
        """
        if self._copy_episode_halts_enabled(strategy) and not getattr(self, "_copy_episode_halts_hydrated", False):
            if not self._hydrate_copy_episode_halts():
                return
        if getattr(self, "_last_follower_check_ok", False) is not True:
            return
        source_position = getattr(self, "_last_follower_check_sim_net", None)
        if not isinstance(source_position, int):
            return
        followers = getattr(strategy, "follower_accounts", None)
        if not isinstance(followers, (list, tuple)) or len(followers) != 1:
            return
        follower = followers[0]
        if not isinstance(follower, str) or not follower.strip():
            return
        source_account = getattr(strategy, "broker_account_name", None)
        if not isinstance(source_account, str) or not source_account.strip():
            # A source account is part of both the durable route and transient
            # cache key; no substitute identity is safe here.
            log.warning("copy_episode_source_account_unavailable")
            return
        matching_divergences = [
            item for item in divergences
            if isinstance(item, (tuple, list)) and len(item) >= 1 and item[0] == follower
        ]
        follower_positions: list[int] = []
        for item in matching_divergences:
            if len(item) < 3 or not isinstance(item[2], int):
                # A malformed record for this follower is not evidence of
                # equality. Keep #1659 observation fail-closed and leave the
                # existing divergence handler to process its full response.
                log.warning(
                    "copy_episode_invalid_follower_divergence: source=%s follower=%s",
                    source_account, follower,
                )
                return
            follower_positions.append(item[2])
        if len(set(follower_positions)) > 1:
            # Different settled follower positions cannot be safely collapsed.
            # The existing divergence handler still receives the full list.
            log.error(
                "copy_episode_conflicting_follower_divergences: source=%s follower=%s positions=%s",
                source_account, follower, sorted(set(follower_positions)),
            )
            return
        # Duplicate tuples are one settled observation only when every valid
        # tuple reports the same follower position. A clean full comparison is
        # evidence of equality; otherwise use that agreed observed net.
        follower_position = source_position if not follower_positions else follower_positions[0]
        canonical_contract = self._copy_episode_canonical_contract(strategy)
        if not canonical_contract:
            return
        identities = getattr(self, "_copy_episode_source_identities", None)
        if identities is None:
            identities = {}
            self._copy_episode_source_identities = identities
        # Source account prevents absent strategy IDs from merging state from
        # distinct source routes.  Never invent a missing source identity.
        identity_key = (getattr(strategy, "id", None), source_account, follower, canonical_contract)
        source_trade_id = identities.get(identity_key)
        current_intent = getattr(strategy, "current_execution_intent_id", None)
        if source_position != 0 and isinstance(current_intent, str) and current_intent.strip():
            # A live source intent is authoritative over any stale rehydrated
            # episode left by an earlier source trade.
            source_trade_id = current_intent
            identities[identity_key] = source_trade_id
        elif source_trade_id is None:
            restored = self._copy_episode_state().open_episode_for_route(
                source_account, follower, canonical_contract,
            )
            if restored is not None:
                source_trade_id = restored.route.source_trade_id
                identities[identity_key] = source_trade_id
        if source_position != 0 and source_trade_id is None:
            candidate = current_intent
            if isinstance(candidate, str) and candidate.strip():
                # Set immediately after the source execution intent is created.
                # It is a durable Ralph identity, never an invented NT identity.
                source_trade_id = candidate
            else:
                source_trade_id = self._lookup_copy_episode_source_identity(
                    source_account, canonical_contract,
                )
            if source_trade_id is not None:
                identities[identity_key] = source_trade_id
        if source_trade_id is None:
            # Never invent an observation-time UUID as source trade evidence.
            # Existing divergence/position-integrity controls still own the
            # unsafe state until a durable local identity can be recovered.
            log.warning(
                "copy_episode_source_identity_unavailable: strategy_id=%s source=%s contract=%s",
                getattr(strategy, "id", "unknown"),
                getattr(strategy, "broker_account_name", "unknown"),
                canonical_contract,
            )
            return
        await self._observe_copy_episode(
            strategy, follower_account=follower, canonical_contract=canonical_contract,
            source_position=source_position, follower_position=follower_position,
            observed_at=datetime.now(timezone.utc), source_trade_id=source_trade_id,
            complete=True,
        )
        if source_position == 0:
            # Keep identity while source-flat debounce is pending; dropping it
            # here would make the next settled confirmation start a new route.
            episode = self._copy_episode_state().episode(
                CopyRoute(source_account, follower, canonical_contract, source_trade_id)
            )
            if episode is not None and episode.state in (
                "follower_missed_roundtrip", "follower_early_exit", "copy_pass",
            ):
                identities.pop(identity_key, None)

    async def _observe_copy_episode(
        self,
        strategy,
        *,
        follower_account: str,
        canonical_contract: str,
        source_position: int,
        follower_position: int,
        observed_at,
        source_trade_id: str,
        source_order_id: str | None = None,
        follower_order_id: str | None = None,
        complete: bool,
    ) -> None:
        """Record one complete settled observation before divergence handling.

        Callers must provide exact canonical contract and a local durable source
        order identity (or the current matching execution-intent UUID).  No
        inference is attempted from divergence tuples or failed reads.
        """
        if not complete or not self._copy_episode_route_is_exact(strategy, follower_account):
            return
        try:
            route = CopyRoute(
                str(strategy.broker_account_name), follower_account,
                canonical_contract, source_trade_id,
            )
            tracker = self._copy_episode_state()
            was_missed = (tracker.episode(route) is not None and tracker.episode(route).state in ("follower_missed_roundtrip", "follower_early_exit"))
            halt_enabled = self._copy_episode_halts_enabled(strategy)
            # Tracker callbacks are synchronous. Keep context only for this exact
            # observation so repeated route identities cannot grow a stale cache.
            # Snapshot construction is observability-only: it must never prevent
            # the operational tracker.observe call.
            try:
                strategy_id = getattr(strategy, "id", None)
                self._copy_episode_policy_context = {
                    route.halt_key: {
                        "strategy_id": strategy_id if isinstance(strategy_id, int) and not isinstance(strategy_id, bool) else None,
                        "policy_snapshot": self._containment_policy_snapshot_best_effort(
                            strategy, follower=follower_account, halt_enabled=halt_enabled,
                        ),
                    },
                }
            except Exception as context_exc:
                log.debug("copy_episode_policy_context_unavailable: %s", type(context_exc).__name__)
                self._copy_episode_policy_context = {}
            try:
                episode = tracker.observe(
                    route, source_position=source_position, follower_position=follower_position,
                    observed_at=observed_at, source_order_id=source_order_id,
                    follower_order_id=follower_order_id, halt_enabled=halt_enabled,
                )
            finally:
                self._copy_episode_policy_context = {}
            if (
                halt_enabled
                and not was_missed
                and episode is not None
                and episode.state in ("follower_missed_roundtrip", "follower_early_exit")
            ):
                # The chokepoint is deliberately best-effort and can never undo
                # the already-applied in-memory/durable route containment.
                await notify_missed_roundtrip(
                    episode,
                    lambda item: self._notify_copy_episode_missed_roundtrip(strategy, item),
                    record_drop=self._record_copy_episode_drop,
                )
        except Exception as exc:
            log.warning("copy_episode_observation_failed: %s", type(exc).__name__)

    @staticmethod
    def _record_copy_episode_drop(alert_type: str, subject: str, reason: str) -> None:
        """Keep the audit adapter explicit for the alert binding safety guard."""
        record_fire(
            alert_type, subject, severity=SEVERITY_CRITICAL,
            delivery_action=ACTION_DROP, delivered=False, message=reason,
        )

    def rearm_copy_episode_route(
        self, strategy, *, follower_account: str, canonical_contract: str,
        verified_by: str, verification_evidence: str, observation_complete: bool,
        source_position: int | None, follower_position: int | None,
        broker_entry_acceptance_verified: bool = False,
    ) -> bool:
        """Explicit local operator seam; it never mutates a copier.

        A rearm is not triggered by polling, alert acknowledgement, restart, or
        a missing response.  The caller must deliberately supply a complete,
        non-divergent observation plus durable operator evidence.
        """
        if (
            observation_complete is not True
            or not isinstance(source_position, int)
            or not isinstance(follower_position, int)
            or source_position != follower_position
        ):
            return False
        if not self._copy_episode_route_is_exact(strategy, follower_account):
            return False
        key = CopyRouteKey(str(strategy.broker_account_name), follower_account, canonical_contract)
        return self._copy_episode_state().rearm(
            key, verified_by=verified_by, verification_evidence=verification_evidence,
            persist_rearm=lambda route, operator, evidence: rearm_copy_route_halt(
                get_db, route, operator, evidence, logger=log,
                broker_entry_acceptance_verified=broker_entry_acceptance_verified,
            ),
        )

    # #1591: no entry may rely on an unrefreshed health verdict.
    from src.live.canonical_feed_gate import CanonicalFeedGateDecision as _CanonicalFeedGateDecision
    _canonical_feed_gate_decision = _CanonicalFeedGateDecision(
        allowed=False,
        maintenance_mode=True,
        healthy_streak=0,
        reasons=("canonical_health_not_refreshed",),
    )
    del _CanonicalFeedGateDecision
    """Main live trading execution loop."""

    def __init__(
        self,
        tick_interval_ms: int = 1000,
        global_max_positions: int = 10,
        global_daily_loss_limit: float = 5000.0,
        broker: str = "crosstrade",
        concurrent_dispatch: bool = True,
    ):
        self.tick_interval = tick_interval_ms / 1000.0
        self.running = False
        from src.live.canonical_feed_gate import CanonicalFeedGateDecision
        self._canonical_feed_gate_decision = CanonicalFeedGateDecision(
            allowed=False,
            maintenance_mode=True,
            healthy_streak=0,
            reasons=("canonical_health_not_refreshed",),
        )
        # #1591 (review repair): a cached HEALTHY verdict is honored at entry
        # read time only while bound to (a) a monotonic evaluation timestamp
        # within the startup-cached TTL and (b) the exact enabled fleet set of
        # (live_strategy_id, canonical NT contract) it was evaluated against.
        # Both start empty -> every healthy verdict fails closed until the
        # watchdog stamps them.
        self._canonical_feed_healthy_evaluated_mono = None
        self._canonical_feed_healthy_fleet = None
        self._canonical_feed_healthy_cache_ttl = None
        self.strategies: list[LiveStrategy] = []
        # #1097: empty until a DB snapshot is loaded. Empty means every feature
        # is disabled, so startup/partial-migration ambiguity fails closed.
        self.feature_router = FeatureRouter({})
        self.broker = broker  # "crosstrade" or "tradovate"
        # Issue #1590 ISC-17: IBKR is data-only and must NEVER be selectable
        # as an order destination. This is defense-in-depth — the broker
        # parameter only accepts "crosstrade" or "tradovate" today, but an
        # explicit guard prevents a future regression from silently routing
        # orders to IBKR.
        if self.broker.lower() == "ibkr":
            raise ValueError(
                "IBKR is a data-only feed and cannot be used as an order "
                "destination (issue #1590 ISC-17). Use 'crosstrade' or 'tradovate'."
            )
        # #407: when True, same-tick signals dispatch concurrently (asyncio.gather)
        # instead of serially. The per-strategy risk/session/cooldown gating still
        # runs serially against tick-start state (unchanged) — only the broker
        # dispatch (execute_signal) is batched, so behavior is identical except
        # that the N webhook round-trips overlap instead of laying end-to-end.
        self.concurrent_dispatch = concurrent_dispatch

        # Broker clients — initialize based on selected broker
        if self.broker == "crosstrade":
            self.ct_auth = CrossTradeAuth()
            self.ct_client = CrossTradeClient(self.ct_auth)
            self.ct_trader = CrossTradeTrader(self.ct_client)
            log.info("broker_selected: crosstrade (webhook + REST)")
            # Tradovate still needed for contract resolution (contract IDs)
            # and as a fallback — but not for order execution
            self.auth = TradovateAuth()
            self.client = TradovateClient(self.auth)
            self.trader = TradovateTrader(self.client)
            self.contracts = ContractManager(self.client)
        else:
            self.ct_auth = None
            self.ct_client = None
            self.ct_trader = None
            self.auth = TradovateAuth()
            self.client = TradovateClient(self.auth)
            self.trader = TradovateTrader(self.client)
            self.contracts = ContractManager(self.client)
            log.info("broker_selected: tradovate")

        self.fetcher = TradovateDataFetcher(TradovateClient(TradovateAuth()))  # Kept for data jobs

        # V4.0.5: IBKR market data — replaces Tradovate WebSocket for live bar data
        # IBKR provides data only; broker handles order execution.
        # Issue #1590 ISC-12: use config-driven client ID so Ralph's IBKR
        # connection is distinct from NinjaTrader's IBKR connection.
        from src.config import get_settings as _get_ibkr_settings
        _ibkr_settings = _get_ibkr_settings()
        self.md_feed = IBKRFeed(client_id=_ibkr_settings.ralph_ibkr_client_id)
        self._md_feed_task: Optional[asyncio.Task] = None
        # PR #623: the liveness heartbeat and the feed-recovery work are split
        # into two independent tasks. They were ONE task (_watchdog_loop) until
        # a hung IB-Gateway resubscribe await inside the recovery section froze
        # the shared coroutine, stopping the heartbeat the issue #203 watchdog
        # reads and SIGTERM-looping the executor (2026-06-15: 3 restarts/40min).
        # The heartbeat loop now awaits ONLY asyncio.sleep + sync work, so no
        # recovery await (IB socket OR DB) can ever freeze it.
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._feed_recovery_task: Optional[asyncio.Task] = None
        # Stamped at the top of every feed-recovery cycle; the heartbeat loop
        # surfaces (log only, non-fatal) a recovery loop that has itself hung,
        # since a stuck recovery loop no longer restarts the executor.
        self._last_recovery_iteration: float = 0.0
        # Throttles the recovery_loop_stalled log+page (see _heartbeat_loop).
        self._recovery_stall_last_alert: float = 0.0

        # V4.1.4: Independent watchdog — tracks main loop liveness.
        # If main loop hasn't completed an iteration in WATCHDOG_STALL_SECONDS,
        # the watchdog kills the process so systemd restarts it.
        # 2026-05-26: raised 300→1200 — cold-start serial bar-load for 11
        # instruments takes ~880s, longer than the prior limit, causing a
        # restart loop where the executor killed itself every 5 min before
        # bars finished loading. 1200s gives headroom past full warm-up.
        self._last_loop_iteration: float = _time_mod.monotonic()
        # Observation only: synchronous monotonic timing never schedules work or
        # moves the watchdog stamp, which intentionally remains after _check_fills.
        self._loop_timing = LoopTiming(clock=_time_mod.monotonic)
        WATCHDOG_STALL_SECONDS = 1200  # 20 minutes
        self._watchdog_stall_limit = WATCHDOG_STALL_SECONDS

        # V4.1.35 (issue #203): Track whether SIGTERM came from the watchdog
        # vs an operator/systemd-initiated stop. Watchdog kills MUST exit
        # non-zero so systemd's `Restart=on-failure` actually fires; operator
        # stops MUST exit zero so `systemctl stop ralph-live` doesn't trigger
        # a restart loop. _graceful_shutdown() reads this flag to decide.
        self._watchdog_initiated_kill: bool = False

        # V4.1.10: IBKR stuck-reconnect alert dedupe.
        # The watchdog pages once per sustained stuck episode (not every 30s).
        # _ibkr_stuck_detected_at delays the page while auto-recovery has a
        # configurable chance to succeed (#800). Both reset on recovery.
        self._ibkr_alert_sent: bool = False
        self._ibkr_stuck_detected_at: Optional[float] = None

        # V4.0.5: Fill tracking — maps contract_id -> pending order info
        self._pending_orders: list[dict] = []  # Orders waiting for fill confirmation
        self._last_fill_check: float = 0.0
        self._fill_check_interval: float = 5.0  # Check every 5 seconds (V4.1.2: reduced from 10s)

        # V4.1.44 (issue #313): Pending deferred entries for next_bar_open mode.
        # Keyed by strategy.id (one pending entry per strategy at a time — the
        # signal-bar dedup at line 1097 already guarantees only one pending
        # signal per bar; a second signal on a fresh bar would replace any
        # older pending record, which is what we want because a strategy
        # re-firing means a stronger fresh signal). Each value is a dict:
        #   {
        #     "strategy": LiveStrategy,
        #     "signal": dict (the original signal payload),
        #     "bar_close_ts": str | datetime (the signal bar's close time),
        #     "registered_at": datetime (UTC),
        #     "timeout_at": float (monotonic clock deadline; absolute drop
        #       after this — NO fallback to signal_close, the signal is
        #       discarded with an entry_deferred_timed_out log line).
        #   }
        # Cleared per-tick by _process_pending_next_bar_entries when either
        # the next bar prints or the timeout elapses.
        self._pending_next_bar_entries: dict[int, dict] = {}
        # Bounded INFO telemetry for entry gates. Keyed by strategy and aligned
        # base-timeframe bucket so audit replay can correlate a blocked signal
        # without turning a hot-loop gate into a log flood.
        self._entry_gate_blocked_buckets: dict[tuple[int, str], int] = {}

        # V4.1.3: Track strategies being session-flattened to prevent _check_fills race
        self._flatten_pending: set[int] = set()
        # #1653: bounded strong references for off-loop receipt writes. Evidence
        # persistence is observational; saturation drops evidence loudly rather
        # than delaying any broker dispatch.
        self._candidate_evidence_tasks: set["asyncio.Task[bool]"] = set()
        # Issue #658: strong references to in-flight emergency flatten tasks so
        # asyncio.create_task results are not GC'd mid-execution.
        self._sl_reject_tasks: set["asyncio.Task[None]"] = set()
        # Issue #975: retain post-close follower checks through both delayed
        # divergence probes so their tasks cannot be GC'd mid-execution.
        self._post_close_follower_check_tasks: set["asyncio.Task[None]"] = set()
        # #575: strong references to in-flight naked-bracket alert/flatten tasks
        # (bracket filled but TP/SL never became Working orders). Same GC guard.
        self._naked_bracket_tasks: set["asyncio.Task[None]"] = set()
        # #1854: strategy ids with an SL-overlap entry in flight — the entry was
        # dispatched WITHOUT bracket legs and must be market-flattened once the
        # fill lands. Also suppresses the #1337 naked-bracket poll for these
        # (no bracket was placed, so "no Working STOP" is expected, not naked).
        self._sl_overlap_flatten_pending: set[int] = set()
        # #1854: strong references for the overlap flatten-after-fill tasks and
        # the async SL-reject watchers (GC guard, same pattern as #658).
        self._sl_overlap_tasks: set["asyncio.Task[None]"] = set()
        self._async_sl_reject_watchers: set["asyncio.Task[None]"] = set()
        # #2020: retain follower entry-reject watchers so liquidation-only
        # accounts become durable route halts even while #1659 is shadow-only.
        self._copy_entry_reject_watchers: set["asyncio.Task[None]"] = set()
        self._copy_entry_reject_recovery_enabled = True
        # #1379: retain copy-aware post-master-flatten reconciliation tasks.
        self._copy_reconcile_tasks: set["asyncio.Task[None]"] = set()
        # #472: throttle (position id -> monotonic ts) + strong-ref task set for
        # the gold basis-drift boundary-survival alert fired from
        # _update_position_prices. Cooldown keeps a stuck position to ~1 alert/hr.
        self._basis_drift_last_alert: dict[int, float] = {}
        self._basis_drift_tasks: set["asyncio.Task[None]"] = set()
        # #1694: last bar timestamp that successfully wrote a mark for a
        # position id. Skip-unchanged is keyed by bar timestamp, not price.
        self._last_position_mark_bar_ts: dict[int, object] = {}
        self._event_loop_lag_ms: float = 0.0
        # #516/#1580: strategies whose buffered net-liq triggered a protective
        # flatten and are waiting for a newer settled NT CashValue.  This is a
        # dedicated entry gate — never share ownership with RiskManager's
        # emergency-disable set, or cleanup could clear an unrelated breaker.
        self._eval_pass_pending: set[int] = set()
        self._eval_pending_sim_accounts: set[int] = set()
        self._eval_settlement_tasks: dict[int, "asyncio.Task[None]"] = {}

        # Consecutive failure tracking — pause strategy after 3 failures
        self._consecutive_failures: dict[int, int] = {}  # strategy_id -> failure count
        self._failure_pause_until: dict[int, float] = {}  # strategy_id -> pause until timestamp
        # #906 (P1): consecutive post-session flatten failures per strategy. A
        # persistently-failing flatten keeps the order pending (retry), but a broker/
        # webhook outage would otherwise retry silently — escalate (page) after N.
        self._post_session_flatten_failures: dict[int, int] = {}
        # V4.1.2: Gradual recovery after pause — extra cooldown on first retries
        self._failure_recovery_until: dict[int, float] = {}  # strategy_id -> gradual retry cooldown
        # V4.1.2: Daily rejection counter for Telegram alerts
        self._daily_rejections: dict[int, int] = {}  # strategy_id -> rejection count today
        self._daily_rejection_date: Optional[date] = None

        # V4.1.18 (issue #102): Periodic position reconciliation during session hours
        self._last_reconcile_check: float = 0.0
        # Dedup: don't send a reconcile-mismatch Telegram more than once per 5 min per strategy
        self._last_mismatch_alert_sent: dict[int, float] = {}

        # #571 Ask #2 / #904: NT tick clocks currently suspected FROZEN.
        # Populated by _check_stale_ticks each recovery cycle. Roots are kept for
        # operator-readable alarms; contracts are the entry-gate authority so a
        # fresh back month cannot mask a stale traded/front contract on roll day.
        self._stale_tick_suspect_roots: set[str] = set()
        self._stale_tick_suspect_contracts: set[str] = set()
        # #571 noise guard: require a root to be stale across consecutive probes
        # before paging, while preserving _stale_tick_suspect_roots immediately
        # for future observe-only gating/inspection.
        self._stale_tick_suspect_counts: dict[str, int] = {}
        # #1437 arming guard: the ENTRY GATE blocks on the CONTRACT, so its
        # persistence must be counted per contract too. Counting only roots (as
        # #571's alert guard does) would let a single-probe blip block a live
        # entry — the safety property #1437's body assumed was already in force.
        self._stale_tick_suspect_contract_counts: dict[str, int] = {}
        # #1437: when the last COMPLETED detector evaluation ran. The armed gate
        # refuses to act on a verdict older than _STALE_TICK_EVAL_MAX_AGE_S.
        self._stale_tick_last_eval_utc: Optional[datetime] = None
        # #1437: last gate-scope value we warned about (typo diagnostic, once each).
        self._stale_tick_scope_warned_for: Optional[str] = None

        # V4.1.28 (issue #102): Follower-divergence alert dedup keyed by
        # (strategy_id, follower_account); 5-min window matches sim mismatch.
        self._last_follower_alert_sent: dict[tuple[int, str], float] = {}

        # V4.1.41 (issue #252 M1): Track (strategy_id, follower_account) pairs
        # currently in the divergent state so we can call
        # `_alert_dedup.acknowledge(...)` on transition-to-clear. Without this,
        # the 30-min `follower_divergence` dedup window lingers after a
        # divergence resolves and silently suppresses a new unrelated
        # divergence on the same (strategy, follower) inside that window.
        self._follower_divergence_active: set[tuple[int, str]] = set()

        # Issue #1432: consecutive FIRED divergence alerts per (strategy_id, follower).
        self._follower_divergence_streak: dict[tuple[int, str], int] = {}
        # Issue #1432: monotonic time of each pair's most recent fired alert.
        self._follower_divergence_streak_ts: dict[tuple[int, str], float] = {}
        # Issue #1432: strategy_id -> human-readable halt reason. Presence == new entries
        # are halted for that seat. Cleared on the divergence resolve transition.
        self._copy_leg_halted: dict[int, str] = {}
        # Issue #1432: monotonic time of a seat's most recent fired divergence.
        self._copy_leg_halt_last_divergence: dict[int, float] = {}
        # Issue #1432: did the last _check_follower_divergence complete a real read?
        # `[]` from that detector means "no divergence" OR "CT read failed"; only a
        # successful read may disarm the copy-leg halt.
        self._last_follower_check_ok: bool = False
        # Issue #1432: sim net from the last clean CT follower read. A zero net
        # is non-informative: matching flats do not prove the copy leg is alive.
        self._last_follower_check_sim_net: Optional[int] = None

        # V4.1.41 (issue #252 H3): Per-export-tick buffer for the
        # bar-export-short rollup. Filled by `_export_daily_bars_per_instrument`
        # as each instrument's completeness check fails, then flushed once via
        # `_flush_bar_export_short_rollup` at the end of the tick — a SINGLE
        # Telegram listing all affected instruments. Per-instrument dedup was
        # reverted in PR #230 because suppressing N-1 of N concurrent fan-out
        # alerts hid the fan-out signal operators needed for triage; this is
        # the proper fix. Empty dict between ticks.
        self._bar_export_short_pending: dict[str, tuple[object, int]] = {}

        # issue #448: dark-instrument watchdog state (heartbeat-hosted,
        # detection-only). get_stale_instruments only checks instruments in the
        # feed's own _history_complete set, so an instrument that drops out of
        # the feed entirely (or keeps receiving duplicate bars) goes dark
        # silently — exactly what happened to MNQ on 2026-06-01, taking 3 live
        # prop strategies offline with no alert. This watchdog iterates the
        # ENABLED LIVE strategies instead and flags an instrument whose newest
        # bar timestamp has stopped advancing during its session window.
        #   _dark_watch: instrument_id -> (last_seen_newest_bar_ts, monotonic_at_that_ts)
        self._dark_watch: dict[str, tuple[object, float]] = {}
        self._dark_watch_active: set[str] = set()  # instruments currently alerted-dark (ack-on-clear)
        self._dark_watch_last_check: float = 0.0   # monotonic of last watchdog pass (5-min throttle)

        # issue #888: feed-wide-blackout → forced-reconnect escalation state.
        #   _feed_wide_dark_since: monotonic when the CURRENT feed-wide-dark episode
        #     first appeared (None when the feed is not feed-wide-dark). A full
        #     reconnect fires only after the episode persists long enough that a
        #     per-instrument resubscribe has provably NOT restored the feed.
        #   _feed_wide_reconnect_last_at: monotonic of the last forced reconnect, so a
        #     reconnect (which itself takes ~15-30s to re-establish and stays dark
        #     meanwhile) is not re-triggered before its cooldown elapses.
        self._feed_wide_dark_since: Optional[float] = None
        self._feed_wide_reconnect_last_at: float = 0.0
        #   _feed_wide_reconnect_count: forced reconnects fired in the CURRENT episode;
        #     capped per episode (PR #912 review) so an unmodeled legitimate closure
        #     can't re-drop the feed once per cooldown across the whole session window.
        self._feed_wide_reconnect_count: int = 0

        # #829: short-TTL cache for the firm-floor breaker's nt_account_snapshots
        # read. Keyed on account_name → (monotonic_fetched_at, snapshot_or_None).
        # A ~5s TTL keeps the read event-driven per entry attempt (≪ the 60s snapshot
        # cadence, so a new snapshot is seen within ~5s of landing) without a DB
        # round-trip on every single tick. Freshness is still computed from the
        # snapshot's received_at arrival timestamp, so the cache TTL never masks a
        # stopped snapshot stream.
        self._snapshot_cache: dict[str, tuple[float, Optional[tuple]]] = {}
        self._snapshot_cache_ttl_s: float = 5.0
        # #2022: Apex intraday telemetry is sampled on every open-position tick.
        # Keep its diagnostic output bounded per active strategy/reason/channel;
        # a healthy sample clears the active reason so the next incident is loud.
        self._intraday_apex_diagnostic_active: dict[tuple[int, str], str] = {}
        self._intraday_apex_diagnostic_last_logged: dict[tuple[int, str, str], float] = {}
        self._intraday_apex_read_failure_last_logged: dict[str, float] = {}

        # Strategy type name cache (populated in load_strategies)
        self._strategy_names: dict[str, str] = {}  # strategy_type_id -> human name

        # Risk manager
        self.risk = RiskManager(
            RiskLimits(
                max_global_positions=global_max_positions,
                global_daily_loss_limit=global_daily_loss_limit,
            )
        )
        # #1142: retain current per-seat gate evidence for the allocator without
        # turning a diagnostic write failure into a trading-loop failure.
        self._risk_block_accum: dict[tuple[int, str], dict] = {}
        self._risk_block_flush_at: float = 0.0

        # Strategy modules (lazy loaded)
        self._strategy_modules: dict[str, object] = {}

        # #708: set of (account_lower, base_instrument_lower) keys for which two or
        # more enabled seats share a broker account + base instrument. The exit-fill
        # lookup matches nt_executions by account+instrument+side+time (not position
        # id), so a shared account+instrument makes a neighbour-fill misattribution
        # reachable; the lookup DEFERs to the passed price for any seat in this set.
        # Recomputed by load_strategies; empty in the current (non-sharing) live config.
        self._exit_attribution_collisions: set[tuple[str, str]] = set()

        # #1963: direct operator deployments promise a bounded, sub-60-second
        # acknowledgement. Keep the inexpensive strategy-set/fingerprint check
        # frequent enough that a just-missed tick still reloads promptly.
        self._last_reload_check: float = 0.0
        self._reload_interval: float = 5.0

    def _accumulate_risk_block_events(self, reasons: dict[int, str]) -> None:
        """Best-effort, bounded persistence of current per-seat risk blocks (#1142)."""
        try:
            # Naive-UTC is this file's storage convention for every other timestamp;
            # only session_date is ET, because that is the trading-session boundary.
            observed_at = datetime.utcnow()
            session_date = datetime.now(ET).date()
            for live_strategy_id, reason in reasons.items():
                # Keyed by session_date too, so a flush spanning the ET session
                # boundary never attributes yesterday's blocks to today's row.
                key = (live_strategy_id, session_date, reason)
                entry = self._risk_block_accum.get(key)
                if entry is None:
                    self._risk_block_accum[key] = {"count": 1, "first_at": observed_at, "last_at": observed_at}
                else:
                    entry["count"] += 1
                    entry["last_at"] = observed_at
            dropped = 0
            while len(self._risk_block_accum) > 5000:
                self._risk_block_accum.pop(next(iter(self._risk_block_accum)))
                dropped += 1
            if dropped:
                log.warning("risk_block_accumulator_capped: dropped_oldest=%d retained=%d", dropped, len(self._risk_block_accum))

            now = _time_mod.monotonic()
            if not self._risk_block_accum or now < self._risk_block_flush_at:
                return
            from sqlalchemy import text
            with get_db() as db:
                for (live_strategy_id, entry_session_date, reason), entry in self._risk_block_accum.items():
                    last_at = entry["last_at"]
                    db.execute(
                        text("""
                            INSERT INTO live_risk_block_events
                              (live_strategy_id, session_date, reason, block_count, first_blocked_at, last_blocked_at)
                            VALUES (:sid, :session_date, :reason, :block_count, :first_at, :last_at)
                            ON CONFLICT (live_strategy_id, session_date, reason) DO UPDATE
                            SET block_count = live_risk_block_events.block_count + EXCLUDED.block_count,
                                last_blocked_at = GREATEST(live_risk_block_events.last_blocked_at, EXCLUDED.last_blocked_at)
                        """),
                        {"sid": live_strategy_id, "session_date": entry_session_date, "reason": reason,
                         "block_count": entry["count"], "first_at": entry["first_at"], "last_at": last_at},
                    )
            self._risk_block_accum.clear()
            self._risk_block_flush_at = now + 60.0
        except Exception as exc:  # noqa: BLE001 — diagnostic persistence must never interrupt trading
            self._risk_block_flush_at = _time_mod.monotonic() + 60.0
            while len(self._risk_block_accum) > 5000:
                self._risk_block_accum.pop(next(iter(self._risk_block_accum)))
            log.warning("risk_block_event_flush_failed: retained=%d error=%s", len(self._risk_block_accum), str(exc))

    @staticmethod
    def _feature_router_from_db(db: object) -> FeatureRouter:
        """Read one fail-closed feature-phase snapshot from ``db``.

        A missing table, DB error, malformed row, or unknown phase can never
        enable changed behavior. Unknown phases may remain in the snapshot;
        ``FeatureRouter.enabled`` rejects them deterministically.
        """
        from sqlalchemy import text

        try:
            # A failed SELECT (for example during a migration-order mismatch)
            # aborts the PostgreSQL transaction even if Python catches it. The
            # savepoint rolls back only this optional config read, allowing the
            # outer strategy snapshot transaction to close cleanly with the
            # empty fail-closed router returned below.
            with db.begin_nested():
                rows = db.execute(
                    text("""
                        SELECT feature_name, phase
                        FROM executor_feature_flags
                        ORDER BY feature_name
                    """)
                ).fetchall()
            flags: dict[str, str] = {}
            for row in rows:
                feature_name = getattr(row, "feature_name", None)
                phase = getattr(row, "phase", None)
                if isinstance(feature_name, str) and isinstance(phase, str):
                    flags[feature_name] = phase
            return FeatureRouter(flags)
        except Exception as exc:  # noqa: BLE001 - empty router is fail-closed
            log.error(
                "executor_feature_flags_load_failed: error=%s — all routed features disabled",
                str(exc),
            )
            return FeatureRouter({})

    async def load_strategies(self) -> None:
        """Load enabled strategies from database."""
        from sqlalchemy import text

        with get_db() as db:
            rows = db.execute(
                text("""
                    SELECT ls.id, ls.winner_id, w.strategy_type_id, w.instrument_id,
                           -- #488 FT-pipeline P5 cutover: role + execution_status drive the
                           -- real-seat enable predicate (WHERE clause below) and feed the
                           -- live-trading-check canary. Selected so the loaded LiveStrategy
                           -- can be inspected/logged.
                           ls.role, ls.execution_status, ls.executor_revision,
                           COALESCE((live_strategy_entry_eligibility(ls.id)->>'authorization_revision')::bigint, 0)
                               AS authorization_revision,
                           live_strategy_configuration_fingerprint(ls.id) AS configuration_fingerprint,
                           w.parameters, w.name as winner_name, ls.sim_account_id, sa.tradovate_account_id,
                           COALESCE(sa.broker_account_name, sa.name) as broker_account_name,
                           ls.contract_size, ls.max_positions, ls.daily_loss_limit,
                           ls.max_drawdown, ls.session_start, ls.session_end,
                           ls.trading_days, ls.current_position, ls.daily_pnl,
                           ls.total_pnl, ls.last_signal_time, ls.last_trade_date, i.point_value,
                           i.tick_value, st.name as strategy_name,
                           ls.orphan_quarantined_at,
                           -- V4.1.44 (issue #313): per-strategy entry-timing A/B flag.
                           -- DB column is TEXT NOT NULL DEFAULT 'signal_close' with a CHECK
                           -- constraint enforcing IN ('signal_close', 'next_bar_open').
                           -- Hydrated into LiveStrategy.entry_timing_mode below; the
                           -- executor branches on it inside execute_signal.
                           ls.entry_timing_mode,
                           -- V4.1.28 (issue #102): list of copy-trade follower account_names
                           -- for this sim master. status filter excludes 'blown' / 'paid_out' /
                           -- 'closed' rows so retired accounts don't trigger divergence alerts.
                           COALESCE(followers.follower_accounts, ARRAY[]::text[]) AS follower_accounts,
                           -- V4.1.33 (issue #186): distinct firm names across followers.
                           -- Used by the Bulenox news-lockout gate to suppress live orders
                           -- during firm-side news-lockout windows.
                           COALESCE(followers.follower_firms, ARRAY[]::text[]) AS follower_firms,
                           -- #387: real-balance fields for the most-at-risk non-terminal
                           -- prop-firm account linked to this sim master. Picks the row
                           -- with the LARGEST drawdown drawn down from its high-water mark
                           -- (= smallest distance-to-floor). NULL when there is no
                           -- non-terminal prop_farm row (e.g. SimRalph bench seats), in
                           -- which case the new risk gate is a no-op (fail-open).
                           real_bal.current_balance AS real_balance,
                           real_bal.high_water_mark AS real_hwm,
                           real_bal.account_size AS real_account_size,
                           real_bal.firm AS real_firm,
                           real_bal.drawdown_type AS real_drawdown_type,
                           real_bal.status AS real_account_status,
                           real_bal.apex_trail_type AS real_apex_trail_type,
                           real_bal.created_at AS real_account_created_at,
                           real_bal.balance_updated_at AS real_balance_updated_at,
                           -- #829: NT account_name of the most-at-risk prop row —
                           -- the join key into nt_account_snapshots for the
                           -- fail-closed firm-floor snapshot breaker.
                           real_bal.account_name AS real_account_name,
                           -- #516: profit target and account id surfaced ONLY
                           -- for status='eval' rows. NULL for every other
                           -- status so real_profit_target acts as the eval-seat
                           -- sentinel in the real-time eval-take. If a sim
                           -- master has both eval and funded rows, the existing
                           -- #387 single-most-at-risk LATERAL choice still
                           -- decides which account is represented here.
                           CASE WHEN real_bal.status = 'eval'
                                THEN real_bal.profit_target_amount
                                ELSE NULL END AS real_profit_target,
                           CASE WHEN real_bal.status = 'eval'
                                THEN real_bal.id
                                ELSE NULL END AS real_eval_account_id,
                           -- #388: carried cumulative P&L so a strategy-switch / data-refresh
                           -- reset of live_strategies.total_pnl does not erase drawdown.
                           COALESCE(ls.historical_pnl, 0) AS historical_pnl,
                           -- #553: balance- AND account_name-INDEPENDENT real-account
                           -- existence flag. True iff this sim master has ANY non-terminal
                           -- prop_farm_accounts row (same 6 statuses as the followers join),
                           -- WITHOUT the account_name IS NOT NULL filter that gates
                           -- follower_accounts. A funded row with a NULL account_name is
                           -- therefore still recognized as a real account → has_real_account
                           -- stays True instead of falling to the phantom .v.0 path (#550).
                           EXISTS (
                               SELECT 1 FROM prop_farm_accounts pfa_real
                               WHERE pfa_real.sim_account_id = sa.id
                                 AND pfa_real.status IN (
                                     'eval', 'eval_passed', 'pa_pending',
                                     'pa_active', 'funded', 'payout_received'
                                 )
                           ) AS has_real_prop_account
                    FROM live_strategies ls
                    JOIN winners w ON w.id = ls.winner_id
                    JOIN strategy_types st ON st.id = w.strategy_type_id
                    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                    JOIN instruments i ON i.id = w.instrument_id
                    LEFT JOIN LATERAL (
                        -- prop_farm_accounts.status CHECK constraint allows:
                        -- 'eval','eval_passed','pa_pending','pa_active','funded',
                        -- 'blown','payout_received','closed'.
                        -- Include every status where the account is still
                        -- being traded (= can have a divergence). Exclude
                        -- only terminal states ('blown','closed').
                        SELECT array_agg(DISTINCT pfa.account_name) AS follower_accounts,
                               array_agg(DISTINCT pfa.firm) AS follower_firms
                        FROM prop_farm_accounts pfa
                        WHERE pfa.sim_account_id = sa.id
                          AND pfa.account_name IS NOT NULL
                          AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                          )
                    ) followers ON TRUE
                    LEFT JOIN LATERAL (
                        -- #387: the single most-at-risk non-terminal prop-firm
                        -- account for this sim master. Order by the realized
                        -- drawdown from high-water mark (hwm - balance) DESC so
                        -- the account closest to its trailing floor wins. NULLs
                        -- in balance/hwm sort last so a fully-populated row is
                        -- always preferred when one exists.
                        SELECT pfa.id, pfa.current_balance, pfa.high_water_mark,
                               pfa.account_size, pfa.firm, pfa.drawdown_type,
                               pfa.apex_trail_type, pfa.created_at,
                               pfa.balance_updated_at, pfa.profit_target_amount,
                               pfa.status, pfa.account_name
                        FROM prop_farm_accounts pfa
                        WHERE pfa.sim_account_id = sa.id
                          AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                          )
                          AND pfa.current_balance IS NOT NULL
                          AND pfa.high_water_mark IS NOT NULL
                        ORDER BY (pfa.high_water_mark - pfa.current_balance) DESC
                        LIMIT 1
                    ) real_bal ON TRUE
                    WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
                      -- #1943: the DB function is the single eligibility contract
                      -- shared with API/guard. It includes assignment-scoped
                      -- authorization and must fail closed on missing/degraded data.
                      AND (ls.role <> 'live' OR live_strategy_entry_eligible(ls.id))
                """)
            ).fetchall()
            # #1097: cache an immutable rollout snapshot alongside the strategy
            # snapshot. A read failure produces an empty (all-disabled) router.
            self.feature_router = self._feature_router_from_db(db)

        today = datetime.now(ET).date()

        self.strategies = []
        for row in rows:
            session = get_session_config(
                session_start=row.session_start,
                session_end=row.session_end,
                trading_days=row.trading_days,
                instrument=row.instrument_id,
            )

            # Reset daily_pnl if last trade was on a previous day
            daily_pnl = float(row.daily_pnl or 0)
            if row.last_trade_date and row.last_trade_date < today and daily_pnl != 0:
                log.info(
                    "startup_daily_pnl_reset: strategy_id=%d last_trade=%s daily_pnl=%.2f → 0",
                    row.id, row.last_trade_date, daily_pnl,
                )
                daily_pnl = 0.0
                try:
                    with get_db() as db2:
                        db2.execute(
                            text("UPDATE live_strategies SET daily_pnl = 0 WHERE id = :id"),
                            {"id": row.id},
                        )
                except Exception:
                    # #1498: The FT verification guard trigger rejects UPDATEs on
                    # live+enabled rows whose winner is not edge_validated.  A
                    # daily_pnl reset is non-critical bookkeeping — log and continue
                    # so a poison row cannot crash-loop the entire executor.
                    log.critical(
                        "startup_daily_pnl_reset_guard_rejected: strategy_id=%d — "
                        "FT guard rejected daily_pnl reset (winner likely not edge_validated); "
                        "proceeding with in-memory daily_pnl=0",
                        row.id,
                        exc_info=True,
                    )
            elif row.last_trade_date and row.last_trade_date == today and daily_pnl != 0:
                # V4.1.7: Same-day restart — reconcile daily_pnl against actual
                # closed positions in DB rather than trusting stale in-memory values.
                # Prevents global_daily_loss_limit from blocking all strategies on restart.
                try:
                    with get_db() as db2:
                        reconciled = db2.execute(
                            text("""
                                SELECT COALESCE(SUM(realized_pnl), 0) as actual_pnl
                                FROM live_positions
                                WHERE live_strategy_id = :sid
                                  AND closed_at IS NOT NULL
                                  AND opened_at::date = :today
                            """),
                            {"sid": row.id, "today": today},
                        ).fetchone()
                        actual_pnl = float(reconciled[0]) if reconciled else 0.0
                        if abs(actual_pnl - daily_pnl) > 0.01:
                            log.warning(
                                "startup_daily_pnl_reconciled: strategy_id=%d stale=%.2f actual=%.2f",
                                row.id, daily_pnl, actual_pnl,
                            )
                            daily_pnl = actual_pnl
                            db2.execute(
                                text("UPDATE live_strategies SET daily_pnl = :pnl WHERE id = :id"),
                                {"pnl": daily_pnl, "id": row.id},
                            )
                except Exception:
                    # #1498: Same guard-rejection risk on same-day reconciliation.
                    # Keep the stale daily_pnl rather than crashing.
                    log.critical(
                        "startup_daily_pnl_reconcile_guard_rejected: strategy_id=%d — "
                        "FT guard rejected daily_pnl reconciliation; "
                        "proceeding with stale daily_pnl=%.2f",
                        row.id, daily_pnl,
                        exc_info=True,
                    )

            strat = LiveStrategy(
                id=row.id,
                winner_id=str(row.winner_id),
                winner_name=row.winner_name or "",
                strategy_type_id=row.strategy_type_id,
                # Winners retain their DB identity (for example bare ``ZS``), while
                # the executor uses the map-supported IBKR feed key everywhere it
                # reads or subscribes to bars (``ZS.v.0``). Unknown IDs stay raw so
                # IBKRFeed keeps its existing loud unsupported-instrument failure.
                instrument_id=canonical_ibkr_instrument_id(row.instrument_id),
                winner_instrument_id=row.instrument_id,
                parameters=row.parameters or {},
                sim_account_id=row.sim_account_id,
                tradovate_account_id=str(row.tradovate_account_id or "0"),
                role=(row.role if row.role in ("live", "bench", "test") else ""),
                broker_account_name=row.broker_account_name or "",
                # DB NOT NULL/CHECK is canonical. The fallback is stable so a
                # partial rollout can never designate a seat canary by accident.
                executor_revision=(
                    row.executor_revision
                    if row.executor_revision in ("stable", "canary")
                    else "stable"
                ),
                authorization_revision=int(row.authorization_revision or 0),
                configuration_fingerprint=row.configuration_fingerprint or "",
                contract_size=float(row.contract_size or 1.0),
                max_positions=row.max_positions,  # None = no limit (faithful execution)
                daily_loss_limit=float(row.daily_loss_limit) if row.daily_loss_limit is not None else None,
                max_drawdown=float(row.max_drawdown) if row.max_drawdown is not None else None,
                point_value=float(row.point_value or 20.0),
                tick_size=float(row.tick_value or 12.5) / float(row.point_value or 20.0),
                session=session,
                current_position=row.current_position or 0,
                daily_pnl=daily_pnl,
                total_pnl=float(row.total_pnl or 0),
                # V4.1.40 (issue #236): hydrate last_signal_time from DB so that
                # reload (every 60s when fingerprint changes) and process restart
                # do NOT wipe accumulated signal-time history. Prior bug:
                # load_strategies omitted this column from the SELECT, so the
                # LiveStrategy dataclass default of None was carried into memory.
                # The very next _save_strategy_state call (fill check, position
                # close, P&L update — all of which fire before a fresh signal in
                # the new process) overwrote DB last_signal_time to NULL.
                # Result: Gate 8 silent-since-deployment detector false-positive
                # fired daily on every actively-trading strategy.
                last_signal_time=row.last_signal_time,
                # V3.0+: last_trade_date is also persisted across restart so daily
                # PnL reset logic above can compare against the right date.
                last_trade_date=row.last_trade_date,
                orphan_quarantined_at=row.orphan_quarantined_at,
                # V4.1.28 (issue #102): copy-trade followers for divergence detection
                follower_accounts=list(row.follower_accounts or []),
                # V4.1.33 (issue #186): distinct follower firms for news-lockout gate
                follower_firms=[
                    f.lower() for f in (row.follower_firms or []) if f
                ],
                # V4.1.44 (issue #313): A/B flag hydrated from DB. The CHECK
                # constraint guarantees the value is one of the two known modes;
                # the `or "signal_close"` is defense-in-depth against an
                # unexpected NULL slipping past the NOT NULL constraint (only
                # possible during a partial-migration rollout — fail SAFE to the
                # legacy behavior, never to next_bar_open).
                entry_timing_mode=(row.entry_timing_mode or "signal_close"),
                # #387: real-balance fields for the most-at-risk prop-firm
                # account. None when no non-terminal prop_farm row exists.
                real_balance=(
                    float(row.real_balance) if row.real_balance is not None else None
                ),
                real_hwm=(
                    float(row.real_hwm) if row.real_hwm is not None else None
                ),
                real_account_size=(
                    float(row.real_account_size)
                    if row.real_account_size is not None
                    else None
                ),
                real_firm=row.real_firm,
                real_drawdown_type=row.real_drawdown_type,
                real_account_status=row.real_account_status,
                real_apex_trail_type=row.real_apex_trail_type,
                real_account_created_at=row.real_account_created_at,
                real_balance_updated_at=row.real_balance_updated_at,
                # #829: NT account_name join key into nt_account_snapshots.
                real_account_name=row.real_account_name,
                # #388: carried cumulative P&L (defaults to 0).
                historical_pnl=float(row.historical_pnl or 0),
                # Heartbeat-safety + any other per-strategy cap: hydrate the
                # per-day entry cap from the winner parameters. Without this the
                # dataclass default of 10 silently overrides a tighter configured
                # cap (e.g. the heartbeat seat's max_entries_per_day=1), so the
                # gate at _live_only_entry_block (search "max_entries_per_day")
                # would never fire at 1. Bad/missing values fall back to 10 — every
                # existing seat with no such key keeps the identical default.
                max_entries_per_day=_coerce_max_entries_per_day(row.parameters),
                # #516: eval profit target/account id (None unless the linked
                # prop_farm_accounts row selected by #387 is status='eval').
                real_profit_target=(
                    float(row.real_profit_target)
                    if row.real_profit_target is not None
                    else None
                ),
                real_eval_account_id=(
                    int(row.real_eval_account_id)
                    if row.real_eval_account_id is not None
                    else None
                ),
                # #553: balance/account_name-independent real-account flag.
                has_real_prop_account=bool(row.has_real_prop_account),
            )

            if strat.follower_accounts:
                log.info(
                    "follower_accounts_loaded: strategy_id=%d sim=%s followers=%s",
                    strat.id, strat.broker_account_name, strat.follower_accounts,
                )

            # V4.1.16: Note orphan-quarantine state at startup.
            # The strategy-loop gate (search "orphan_quarantined") refuses new
            # entries while orphan_quarantined_at is set. We do NOT touch
            # risk._disabled_strategies here — that set is for max_drawdown
            # circuit-breaker (a separate concern).
            if row.orphan_quarantined_at is not None:
                log.warning(
                    "orphan_quarantine_restored: strategy_id=%d quarantined_at=%s",
                    row.id, row.orphan_quarantined_at,
                )

            # V4.0.4: Translate fractional contract_size to mini instrument
            # V4.0.6: Also update point_value/tick_size to match the mini instrument
            # for correct P&L calculation (ES=$50/pt, MES=$5/pt — 10x difference)
            if strat.contract_size < 1.0 and strat.instrument_id in MINI_INSTRUMENT_MAP:
                mini_id = MINI_INSTRUMENT_MAP[strat.instrument_id]
                mini_qty = int(round(strat.contract_size * 10))
                if mini_qty > 0:
                    strat.live_instrument_id = mini_id
                    strat.live_quantity = mini_qty
                    # Look up mini instrument's point_value for correct P&L
                    with get_db() as db:
                        mini_row = db.execute(
                            text("SELECT point_value, tick_value FROM instruments WHERE id = :id"),
                            {"id": mini_id},
                        ).fetchone()
                    if mini_row and mini_row.point_value:
                        strat.point_value = float(mini_row.point_value)
                        strat.tick_size = float(mini_row.tick_value or 1.25) / strat.point_value
                        log.info(
                            "pnl_config_updated: strategy_id=%d mini=%s point_value=%.2f tick_size=%.4f",
                            strat.id, mini_id, strat.point_value, strat.tick_size,
                        )
                    log.info(
                        "instrument_translated: strategy_id=%d %s x%.1f → %s x%d",
                        strat.id, strat.instrument_id, strat.contract_size,
                        mini_id, mini_qty,
                    )
                else:
                    log.error(
                        "invalid_mini_quantity: strategy_id=%d contract_size=%f → qty=0, skipping",
                        strat.id, strat.contract_size,
                    )
                    continue

            # Resolve contract ID and symbol
            resolve_instrument = strat.live_instrument_id or strat.instrument_id
            if self.broker == "crosstrade":
                # CrossTrade uses base symbol — NinjaTrader resolves front-month
                strat.contract_symbol = resolve_instrument.replace(".v.0", "")
                strat.contract_id = 0  # Not used for CrossTrade
                log.info(
                    "contract_resolved_crosstrade: strategy_id=%d instrument=%s nt_symbol=%s account=%s",
                    strat.id, resolve_instrument, strat.contract_symbol, strat.broker_account_name,
                )
            else:
                # Tradovate needs numeric contract ID from API
                contract_id, contract_symbol = await self.contracts.get_contract_id_and_symbol(resolve_instrument)
                strat.contract_id = contract_id
                strat.contract_symbol = contract_symbol
                log.info(
                    "contract_resolved_tradovate: strategy_id=%d instrument=%s contract_id=%s symbol=%s",
                    strat.id, resolve_instrument, contract_id, contract_symbol,
                )

            self.strategies.append(strat)
            self._strategy_names[row.strategy_type_id] = row.strategy_name

        # Warn about strategies with no effective daily loss limit so operators
        # can catch misconfigured rows at startup rather than silently at runtime.
        zero_limit_ids = [
            s.id for s in self.strategies
            if s.daily_loss_limit is None or s.daily_loss_limit <= 0
        ]
        if zero_limit_ids:
            log.warning(
                "startup_no_daily_loss_limit: strategy_ids=%s — daily_loss_limit is NULL or ≤0, no DLL check will run",
                sorted(zero_limit_ids),
            )
        no_mdd_ids = [
            s.id for s in self.strategies
            if s.max_drawdown is None or s.max_drawdown <= 0
        ]
        if no_mdd_ids:
            log.warning(
                "startup_no_max_drawdown: strategy_ids=%s — max_drawdown is NULL or ≤0, no per-seat maxDD breaker will run",
                sorted(no_mdd_ids),
            )

        log.info("strategies_loaded: count=%d", len(self.strategies))
        self._persist_runtime_acknowledgements()

        # #708: exit-fill attribution collision guard. `_lookup_broker_exit_fill_price`
        # matches nt_executions rows by account + base-instrument + close-side + time,
        # NOT by position id — CrossTrade bracket order ids (live_positions.*_order_id)
        # and nt_executions.order_id are different namespaces, so no join key exists for
        # true position-scoped attribution (tracked in #708). That heuristic is safe
        # ONLY while no two enabled seats share the same broker_account_name + base
        # instrument; if they do, a neighbour strategy's closing-side fill can be
        # misattributed into THIS position's realized P&L. Compute the colliding
        # (account, base_instrument) keys once here so the exit lookup can fail-safe
        # DEFER to the passed price for those seats, and page the operator so the latent
        # hazard can never silently become reachable when a second seat is enabled.
        collisions = self._compute_exit_attribution_collisions()
        self._exit_attribution_collisions = set(collisions.keys())
        if collisions:
            for (acct, base), ids in sorted(collisions.items()):
                log.critical(
                    "exit_attribution_collision_detected: account=%s base_instrument=%s "
                    "strategy_ids=%s — exit-fill lookup is not position-id-scoped (#708); "
                    "booking will DEFER to the passed price for these seats to avoid "
                    "neighbour-fill misattribution",
                    acct, base, sorted(ids),
                )
            # Paging must never abort startup or the 60s reload loop: the DEFER
            # protection is already armed (self._exit_attribution_collisions set
            # above), so a should_fire/get_settings/httpx failure here is log-only.
            try:
                await self._notify_exit_attribution_collision(collisions)
            except Exception as e:  # noqa: BLE001 — page failure must not break load/reload
                log.warning("exit_attribution_collision_page_failed: %s", str(e))

    def _compute_exit_attribution_collisions(self) -> dict[tuple[str, str], list[int]]:
        """#708: group loaded seats by (broker account, base instrument) and return
        only the keys shared by TWO OR MORE seats — the configurations in which the
        non-position-scoped exit-fill lookup could misattribute a neighbour's fill.

        Normalisation MUST mirror `_resolve_exit_fill_price`'s base-symbol derivation
        (strip ``.v.0``/spaces, first token) and the account lower-casing the lookup's
        ``LOWER(account)`` SQL applies, so the collision key matches the membership
        test in `_lookup_broker_exit_fill_price`. Over-approximates by ignoring the
        close side (a long-only and short-only seat on the same account+instrument
        close on opposite sides and would not actually collide) — that only ever
        DEFERs to the safe passed price, never books a wrong fill, so the conservative
        grouping is correct. Returns ``{(account_lower, base_lower): [strategy_id,...]}``.
        """
        groups: dict[tuple[str, str], list[int]] = {}
        for s in self.strategies:
            acct = (s.broker_account_name or "").strip().lower()
            if not acct:
                continue
            instrument = s.live_instrument_id or s.instrument_id or ""
            base = instrument.replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
            if not base:
                continue
            groups.setdefault((acct, base), []).append(s.id)
        return {k: ids for k, ids in groups.items() if len(ids) >= 2}

    def _flatten_cross_close_risk(self, account: str, ct_instrument: str) -> bool:
        """#906 (P2): True if an account-wide flatten of ``(account, instrument)``
        would cross-close a sibling seat's position — i.e. ≥2 loaded seats share
        this broker account + base instrument.

        CrossTrade ``closeposition`` / ``flatten_position`` is keyed on
        ``(broker_account_name, instrument)``, NOT the owning strategy, and a netted
        broker account cannot close only one seat's share. Diversification doctrine
        (one winner per PA account) forbids two seats sharing an account+instrument,
        so this is a defensive guard, not an expected path. Normalisation MUST mirror
        `_compute_exit_attribution_collisions` (#708) — strip ``.v.0``/spaces, first
        token, lower-cased account — so the two collision notions agree. Computed
        fresh from ``self.strategies`` (cheap; few seats) rather than the reload-time
        `_exit_attribution_collisions` set so a safety flatten never fires on a stale
        snapshot.
        """
        acct = (account or "").strip().lower()
        base = (ct_instrument or "").replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
        if not acct or not base:
            return False
        n = 0
        for s in self.strategies:
            s_acct = (s.broker_account_name or "").strip().lower()
            s_inst = s.live_instrument_id or s.instrument_id or ""
            s_base = s_inst.replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
            if s_acct == acct and s_base == base:
                n += 1
                if n >= 2:
                    return True
        return False

    @staticmethod
    def _strategy_field_fingerprint(s: "LiveStrategy") -> tuple:
        """Comparable tuple of hot-reloadable fields for an in-memory strategy.

        Session fields use the same defaults as get_session_config so that a
        strategy loaded with session_start=NULL compares equal to a DB row that
        still has session_start=NULL (both resolve to the 09:30 default).

        Issue #237: orphan_quarantined_at is encoded as a boolean (is-set / not-set)
        because clear_orphan.py toggles between NULL and a timestamp; we only need
        to detect the transition so the next _maybe_reload_strategies tick rebuilds
        the in-memory LiveStrategy from the DB row.
        """
        _default_start = time(9, 30)
        _default_end = time(16, 0)
        _default_days = "Mon,Tue,Wed,Thu,Fri"
        return (
            s.daily_loss_limit,
            s.max_drawdown,
            s.contract_size,
            s.max_positions,
            s.session.start_time if s.session else _default_start,
            s.session.end_time if s.session else _default_end,
            ",".join(s.session.trading_days) if s.session else _default_days,
            s.orphan_quarantined_at is not None,
            # V4.1.44 (issue #313 / #316 CATO-R2): include the A/B flag so an
            # operator flip via DB UPDATE picks up within the 60s reload tick
            # instead of waiting for an executor restart. Without this entry
            # the in-memory mode stays stale and the A/B report starts lying
            # from minute zero of the first flip.
            getattr(s, "entry_timing_mode", "signal_close") or "signal_close",
            # #1097: role and executor cohort jointly own the canary boundary.
            # Both must hot-reload; a stale value here would make routing consult
            # a seat identity that no longer matches the DB.
            getattr(s, "role", "") or "",
            getattr(s, "executor_revision", "stable") or "stable",
            int(getattr(s, "authorization_revision", 0) or 0),
            getattr(s, "configuration_fingerprint", "") or "",
        )

    @staticmethod
    def _row_value(row, name: str, index: int = 0):
        """Read a SQLAlchemy or lightweight test row without widening failures."""
        value = getattr(row, name, None)
        if value is not None:
            return value
        try:
            return row[index]
        except (IndexError, KeyError, TypeError):
            return None

    def _entry_eligibility_snapshot(
        self, strategy_id: int, expected_fingerprint: str = ""
    ) -> tuple[bool, int | None]:
        """Read the shared DB entry gate immediately before a new order.

        The function is deliberately authoritative: a missing row, false result,
        malformed revision, or DB error all fail closed.  The revision is returned
        separately so the in-memory config acknowledgement and reload fingerprint
        identify the exact authorization generation that was observed.
        """
        from sqlalchemy import text

        try:
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT live_strategy_entry_eligible(ls.id) AS eligible,
                               live_strategy_entry_eligibility(ls.id) AS eligibility,
                               live_strategy_configuration_fingerprint(ls.id) AS configuration_fingerprint,
                               COALESCE((live_strategy_entry_eligibility(ls.id)->>'authorization_revision')::bigint, 0)
                                   AS authorization_revision
                        FROM live_strategies ls
                        WHERE ls.id = :strategy_id AND ls.is_enabled = TRUE
                    """),
                    {"strategy_id": strategy_id},
                ).fetchone()
            if row is None:
                log.error(
                    "entry_authorization_blocked: strategy_id=%d reason=assignment_missing",
                    strategy_id,
                )
                return False, None
            eligible = self._row_value(row, "eligible", 0)
            current_fingerprint = self._row_value(row, "configuration_fingerprint", 2)
            revision_raw = self._row_value(row, "authorization_revision", 3)
            revision = int(revision_raw)
            if expected_fingerprint and current_fingerprint != expected_fingerprint:
                log.warning(
                    "entry_authorization_blocked: strategy_id=%d reason=config_fingerprint_changed",
                    strategy_id,
                )
                return False, revision if revision >= 0 else None
            if eligible is not True or revision < 0:
                log.warning(
                    "entry_authorization_blocked: strategy_id=%d eligible=%s revision=%s",
                    strategy_id, eligible, revision_raw,
                )
                return False, revision if revision >= 0 else None
            return True, revision
        except Exception as exc:  # noqa: BLE001 - money gate must fail closed
            log.error(
                "entry_authorization_read_failed: strategy_id=%d error=%s — entry blocked",
                strategy_id, type(exc).__name__,
            )
            return False, None

    def _entry_authorization_required(self, strategy: "LiveStrategy") -> bool:
        """Apply #1943 only to real live assignments.

        Bench/test seats remain executor-managed so forward-test evidence can
        continue to accumulate; the shared SQL contract adjudicates those seats
        separately when they are promoted to ``role='live'``.
        """
        return getattr(strategy, "role", "") == "live"

    def _persist_runtime_acknowledgements(self) -> None:
        """Persist the loaded assignment/config/authorization acknowledgement.

        This is an additive rollout seam. Older databases have no acknowledgement
        table or canonical fingerprint function, so the capability is discovered
        without referencing absent objects; once the migration is present, every
        successfully loaded assignment gets a narrow row-scoped acknowledgement.
        A failed acknowledgement never turns a valid load into an empty executor,
        but is logged for operator visibility.
        """
        if not self.strategies:
            return
        from sqlalchemy import text

        try:
            with get_db() as db:
                supported = db.execute(
                    text("SELECT to_regclass('public.live_strategy_runtime_acknowledgements') IS NOT NULL"),
                ).scalar()
                if supported is not True:
                    return
                fingerprint_fn = db.execute(
                    text("""
                        SELECT to_regprocedure(
                            'public.live_strategy_configuration_fingerprint(integer,jsonb)'
                        ) IS NOT NULL
                    """),
                ).scalar()
                if fingerprint_fn is not True:
                    return
                for strategy in self.strategies:
                    eligibility_row = db.execute(
                        text("""
                            SELECT live_strategy_entry_eligibility(:strategy_id) AS eligibility,
                                   live_strategy_configuration_fingerprint(:strategy_id) AS config_fingerprint
                        """),
                        {"strategy_id": strategy.id},
                    ).fetchone()
                    config_fingerprint = self._row_value(eligibility_row, "config_fingerprint", 1)
                    if not isinstance(config_fingerprint, str) or not config_fingerprint:
                        log.error(
                            "runtime_strategy_acknowledgement_skipped: strategy_id=%d "
                            "reason=missing_config_fingerprint",
                            strategy.id,
                        )
                        continue
                    eligibility = self._row_value(eligibility_row, "eligibility", 0) or {}
                    if isinstance(eligibility, str):
                        eligibility = json.loads(eligibility)
                    auth_id = eligibility.get("authorization_id") if isinstance(eligibility, dict) else None
                    db_revision = eligibility.get("authorization_revision") if isinstance(eligibility, dict) else None
                    db.execute(
                        text("""
                            INSERT INTO live_strategy_runtime_acknowledgements
                                (live_strategy_id, configuration_fingerprint, authorization_id,
                                 authorization_revision, state, detail, observed_at)
                            VALUES (:strategy_id, :config_fingerprint, :authorization_id,
                                    :authorization_revision, 'loaded', CAST(:detail AS jsonb), NOW())
                            ON CONFLICT (live_strategy_id) DO UPDATE SET
                                configuration_fingerprint = EXCLUDED.configuration_fingerprint,
                                authorization_id = EXCLUDED.authorization_id,
                                authorization_revision = EXCLUDED.authorization_revision,
                                state = EXCLUDED.state,
                                detail = EXCLUDED.detail,
                                observed_at = EXCLUDED.observed_at,
                                received_at = NOW()
                        """),
                        {
                            "strategy_id": strategy.id,
                            "config_fingerprint": config_fingerprint,
                            "authorization_id": int(auth_id) if auth_id is not None else None,
                            "authorization_revision": int(db_revision) if db_revision is not None else 0,
                            "detail": json.dumps(eligibility, sort_keys=True, default=str),
                        },
                    )
        except Exception as exc:  # noqa: BLE001 - acknowledgement is observability
            log.error(
                "runtime_strategy_acknowledgement_failed: loaded=%d error=%s",
                len(self.strategies), type(exc).__name__,
            )

    async def _maybe_reload_strategies(self) -> None:
        """Check if enabled strategies changed in DB and reload if needed."""
        from sqlalchemy import text

        with get_db() as db:
            rows = db.execute(
                text("""
                    SELECT ls.id, ls.daily_loss_limit, ls.max_drawdown, ls.contract_size,
                           ls.max_positions, ls.session_start, ls.session_end, ls.trading_days,
                           ls.orphan_quarantined_at, ls.entry_timing_mode,
                           ls.role, ls.executor_revision,
                           COALESCE((live_strategy_entry_eligibility(ls.id)->>'authorization_revision')::bigint, 0)
                               AS authorization_revision,
                           live_strategy_configuration_fingerprint(ls.id) AS configuration_fingerprint
                    FROM live_strategies ls
                    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                    WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
                      -- #1943: keep reload membership on the same DB eligibility
                      -- contract used by startup and dispatch.
                      AND (ls.role <> 'live' OR live_strategy_entry_eligible(ls.id))
                """)
            ).fetchall()
            # Feature phase transitions are rollout state in their own right;
            # refresh on every 60s poll even when no strategy field changed.
            self.feature_router = self._feature_router_from_db(db)

        db_ids = {row.id for row in rows}
        current_ids = {s.id for s in self.strategies}

        if db_ids != current_ids:
            added = db_ids - current_ids
            removed = current_ids - db_ids
            log.info(
                "strategy_change_detected: added=%s removed=%s",
                sorted(added) if added else "none",
                sorted(removed) if removed else "none",
            )
            await self._reload_strategies()
            # V4.1.37 (issue #222): always verify subscription coverage after a
            # reload — the initial subscribe inside _reload_strategies can fail
            # silently (IBKR not yet connected, qualify failure, etc.). The
            # coverage check retries any missing instrument so a transient
            # subscribe failure doesn't permanently silence a strategy.
            await self._ensure_strategy_subscriptions()
            return

        # Same set of IDs — check for field-level changes on existing strategies.
        strat_map = {s.id: s for s in self.strategies}
        diverged = []
        for row in rows:
            s = strat_map[row.id]
            db_dll = float(row.daily_loss_limit) if row.daily_loss_limit is not None else None
            db_mdd = float(row.max_drawdown) if row.max_drawdown is not None else None
            db_cs = float(row.contract_size or 1.0)
            db_fp = (
                db_dll, db_mdd, db_cs,
                row.max_positions,
                row.session_start or time(9, 30),
                row.session_end or time(16, 0),
                row.trading_days or "Mon,Tue,Wed,Thu,Fri",
                # Issue #237: encode quarantine state so clear_orphan.py (which
                # writes orphan_quarantined_at = NULL) actually triggers a reload
                # within 60s instead of waiting for an executor restart.
                row.orphan_quarantined_at is not None,
                # V4.1.44 (issue #313 / #316 CATO-R2): include the A/B flag so
                # an operator UPDATE flips the in-memory strategy mode within
                # the next 60s reload tick. Order matches
                # _strategy_field_fingerprint above so equality compares.
                row.entry_timing_mode or "signal_close",
                # Sanitize identically to load_strategies' hydration so a non-whitelist
                # role (e.g. a future 'pa'/'eval') doesn't make db_fp ('pa') differ from
                # the in-memory sanitized role (''), forcing a 60s reload/resubscribe loop.
                (row.role if row.role in ("live", "bench", "test") else ""),
                (row.executor_revision if row.executor_revision in ("stable", "canary") else "stable"),
                int(row.authorization_revision or 0),
                row.configuration_fingerprint or "",
            )
            if db_fp != self._strategy_field_fingerprint(s):
                diverged.append(row.id)

        if diverged:
            log.info("strategies_diverged: strategy_ids=%s — reloading", sorted(diverged))
            await self._reload_strategies()

        # V4.1.37 (issue #222): even when the strategy ID set and fingerprints
        # match, the IBKR subscription set can drift out of sync with the
        # enabled-strategy instrument set. Sources of drift:
        #   - Initial reload subscribe failed (e.g. _ib.isConnected() returned
        #     False because reload landed during IBKR reconnect window).
        #   - IBKR connection dropped + reconnected without resubscribing every
        #     instrument that was added via reload (only set_instruments() at
        #     startup is replayed by connect()).
        #   - A new live_strategy row was enabled and the fingerprint diff
        #     short-circuited (db_ids == current_ids, no fingerprint diff)
        #     because the row was already in memory from a prior poll but the
        #     subscribe failed.
        # The remediation is cheap (one subscribe call per missing instrument,
        # idempotent for already-subscribed ones) and runs at most once per
        # 60s reload tick, so it's safe to invoke unconditionally.
        await self._ensure_strategy_subscriptions()
        # Issue #445: follower account names affect divergence detection and
        # firm news-lockout only. Refresh them in place after the regular
        # reload checks so a DB correction clears stale validation failures
        # without forcing the heavy strategy reload / IBKR resubscribe path.
        await self._maybe_refresh_follower_accounts()
        # Refresh the exact-revision runtime receipt on every reload poll so
        # the dashboard can distinguish a live executor from a stale matching
        # acknowledgement left by a stopped process.
        self._persist_runtime_acknowledgements()

    def _read_latest_account_snapshot(
        self, account_name: Optional[str]
    ) -> Optional[tuple[float, datetime]]:
        """#829/#929: latest nt_account_snapshots (balance, received_at) for an account.

        Returns ``(balance, received_at)`` where ``balance`` is the more
        conservative of cash_value / net_liquidation (equal at entry time, since
        entries are flat-gated) and ``received_at`` is the DB-side confirmed
        snapshot arrival timestamp used for the NOW − received_at freshness
        computation. Returns ``None`` on a missing account_name, no snapshot row,
        NULL received_at, no usable balance, or ANY error. The caller preserves
        that absence as an explicit telemetry observation; it never fabricates a
        fresh balance or converts this read into entry authority.

        A ~5s in-process cache (keyed on account_name) keeps this event-driven per
        entry attempt without a per-tick DB round-trip; the cached value still
        carries the real received_at, so staleness is never masked by the cache.
        """
        if not account_name:
            return None
        key = str(account_name)
        now_mono = _time_mod.monotonic()
        cached = self._snapshot_cache.get(key)
        if cached is not None and (now_mono - cached[0]) < self._snapshot_cache_ttl_s:
            return cached[1]

        from sqlalchemy import text

        result: Optional[tuple[float, datetime]] = None
        try:
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT cash_value, net_liquidation, received_at
                        FROM nt_latest_account_snapshots
                        WHERE account_name = :acct
                    """),
                    {"acct": key},
                ).fetchone()
            if row is not None and row.received_at is not None:
                cash = float(row.cash_value) if row.cash_value is not None else None
                netliq = (
                    float(row.net_liquidation)
                    if row.net_liquidation is not None
                    else None
                )
                # Conservative equity: the lower of the two when both present (a
                # losing open position pulls net_liquidation below cash_value; at
                # entry time — flat — they are equal). NOT NULL in schema, but be
                # defensive so a NULL never crashes the money-path read.
                candidates = [v for v in (cash, netliq) if v is not None]
                if candidates:
                    result = (min(candidates), row.received_at)
        except Exception as exc:  # noqa: BLE001 — retain unavailable telemetry
            log.warning(
                "firm_floor_snapshot_telemetry_read_failed: account=%s err=%s — "
                "snapshot telemetry unavailable; configured entry continues",
                key, exc,
            )
            result = None

        self._snapshot_cache[key] = (now_mono, result)
        return result

    def _should_log_intraday_apex_diagnostic(
        self, strategy_id: int, reason: Optional[str], channel: str
    ) -> bool:
        """Return whether an Apex telemetry diagnostic may log this tick.

        Each strategy/channel pair has a five-minute cooldown, while a change
        in reason (or a healthy observation between incidents) logs immediately.
        A healthy observation rearms every channel for that strategy. The lazy
        state setup also keeps focused ``__new__`` executor tests valid.
        """
        active = getattr(self, "_intraday_apex_diagnostic_active", None)
        if active is None:
            active = {}
            self._intraday_apex_diagnostic_active = active
        last_logged = getattr(self, "_intraday_apex_diagnostic_last_logged", None)
        if last_logged is None:
            last_logged = {}
            self._intraday_apex_diagnostic_last_logged = last_logged

        if reason is None:
            # A healthy sample is strategy-wide recovery evidence: rearm every
            # diagnostic channel so a later relapse is immediately visible.
            for active_key in [key for key in active if key[0] == strategy_id]:
                active.pop(active_key, None)
            return False

        now = _time_mod.monotonic()
        active_key = (strategy_id, channel)
        transitioned = active.get(active_key) != reason
        active[active_key] = reason
        key = (strategy_id, reason, channel)
        last = last_logged.get(key)
        if transitioned or last is None or now - last >= 300.0:
            last_logged[key] = now
            return True
        return False

    def _should_log_intraday_apex_read_failure(self, account_name: str) -> bool:
        """Bound DB-read errors separately because they have no strategy id."""
        last_logged = getattr(self, "_intraday_apex_read_failure_last_logged", None)
        if last_logged is None:
            last_logged = {}
            self._intraday_apex_read_failure_last_logged = last_logged
        now = _time_mod.monotonic()
        last = last_logged.get(account_name)
        if last is None or now - last >= 300.0:
            last_logged[account_name] = now
            return True
        return False

    def _read_intraday_apex_equity(
        self, account_name: Optional[str], account_created_at: Optional[datetime]
    ) -> Optional[tuple[float, float, datetime]]:
        """Read current equity and its lifetime peak for an Apex intraday eval.

        Cash-only high-water marks miss unrealized peaks.  The archived snapshot
        view is required because a peak can leave the hot telemetry partition.
        Missing or degraded evidence is reported as a distinct diagnostic; it
        cannot turn into the stale cash-balance fallback or fake equity.
        """
        if not account_name or account_created_at is None:
            return None
        key = (str(account_name), account_created_at)

        from sqlalchemy import text

        result = None
        try:
            with get_db() as db:
                row = db.execute(text("""
                    SELECT latest.net_liquidation, latest.received_at,
                           latest.observed_at,
                           (SELECT MAX(history.net_liquidation)
                              FROM nt_account_snapshots_all history
                             WHERE history.account_name = :acct
                               AND history.observed_at >= :since) AS peak_equity
                      FROM nt_latest_account_snapshots latest
                     WHERE latest.account_name = :acct
                       AND latest.observed_at >= :since
                """), {"acct": key[0], "since": account_created_at}).fetchone()
            if (
                row is not None
                and row.net_liquidation is not None
                and row.peak_equity is not None
                and row.received_at is not None
                and row.observed_at is not None
            ):
                current = float(row.net_liquidation)
                peak = float(row.peak_equity)
                if math.isfinite(current) and math.isfinite(peak):
                    result = (current, peak, row.received_at)
        except Exception as exc:  # noqa: BLE001 — preserve diagnostic distinction
            if self._should_log_intraday_apex_read_failure(key[0]):
                log.error(
                    "intraday_apex_equity_read_failed: account=%s error=%s — telemetry unavailable",
                    key[0], type(exc).__name__,
                )
        else:
            # A completed read, including a legitimately absent/stale snapshot,
            # re-arms a later transport/query failure for an immediate alert.
            getattr(self, "_intraday_apex_read_failure_last_logged", {}).pop(key[0], None)
        return result

    def _intraday_apex_entry_state(
        self, strategy: LiveStrategy, now: datetime
    ) -> tuple[Optional[tuple[float, float]], Optional[str]]:
        """Return Apex intraday telemetry or its distinct diagnostic reason.

        This read is observational under the core activation policy.  Callers
        must report a non-empty reason but must not use it to resize, veto, or
        flatten a configured source strategy.
        """
        try:
            equity = self._read_intraday_apex_equity(
                strategy.real_account_name, strategy.real_account_created_at
            )
            from src.config import get_settings
            max_age = float(get_settings().ralph_firm_floor_snapshot_max_age_seconds)
            if not math.isfinite(max_age) or max_age <= 0:
                raise ValueError("invalid Apex intraday snapshot max age")
        except Exception as exc:
            if self._should_log_intraday_apex_diagnostic(
                strategy.id, "intraday_apex_equity_unavailable", "entry_state"
            ):
                log.error("intraday_apex_equity_unavailable: strategy_id=%d error=%s",
                          strategy.id, type(exc).__name__)
            return None, "intraday_apex_equity_unavailable"
        try:
            if equity is None or _compute_snapshot_stale(equity[2], now, max_age):
                # This must update the entry-state channel even when the generic
                # telemetry reporter emits the user-facing warning. Otherwise a
                # missing or stale sample leaves a prior floor breach active and
                # suppresses an immediate, newly measured breach after recovery.
                self._should_log_intraday_apex_diagnostic(
                    strategy.id, "intraday_apex_equity_unavailable", "entry_state"
                )
                return None, "intraday_apex_equity_unavailable"
        except Exception as exc:
            if self._should_log_intraday_apex_diagnostic(
                strategy.id, "intraday_apex_equity_unavailable", "entry_state"
            ):
                log.error("intraday_apex_freshness_error: strategy_id=%d error=%s",
                          strategy.id, type(exc).__name__)
            return None, "intraday_apex_equity_unavailable"
        current_equity, observed_peak, _received = equity
        try:
            account_size = float(strategy.real_account_size)
            stored_peak = float(strategy.real_hwm or account_size)
            if not all(math.isfinite(value) for value in (current_equity, observed_peak, stored_peak)):
                raise ValueError("non-finite Apex intraday equity or peak")
            if not math.isfinite(account_size) or account_size <= 0:
                raise ValueError("invalid Apex intraday account size")
            from src.core.firm_configs import get_firm_config
            config = get_firm_config("apex", int(account_size))
            trail = float(config.trailing_drawdown)
            target = float(config.profit_target)
            if not all(math.isfinite(value) and value > 0 for value in (trail, target)):
                raise ValueError("invalid Apex intraday trail or target")
            # Bound broker telemetry against this evaluation's actual scale.
            # Higher-size evals can legitimately exceed the old flat $10K cap.
            low = account_size - min(10000.0, 4 * trail)
            high = account_size + 2 * target
            if any(value < low or value > high for value in (current_equity, observed_peak, stored_peak)):
                if self._should_log_intraday_apex_diagnostic(
                    strategy.id, "intraday_apex_equity_implausible", "entry_state"
                ):
                    log.error(
                        "intraday_apex_equity_implausible: strategy_id=%d equity=%.2f peak=%.2f stored=%.2f range=[%.2f, %.2f] — telemetry diagnostic only",
                        strategy.id, current_equity, observed_peak, stored_peak, low, high,
                    )
                return None, "intraday_apex_equity_implausible"
            peak = max(stored_peak, observed_peak, current_equity)
        except Exception as exc:
            if self._should_log_intraday_apex_diagnostic(
                strategy.id, "intraday_apex_floor_unavailable", "entry_state"
            ):
                log.error("intraday_apex_floor_unavailable: strategy_id=%d error=%s",
                          strategy.id, type(exc).__name__)
            return None, "intraday_apex_floor_unavailable"
        if current_equity <= peak - trail:
            if self._should_log_intraday_apex_diagnostic(
                strategy.id, "intraday_apex_floor_breached", "entry_state"
            ):
                log.critical(
                    "intraday_apex_floor_breached: strategy_id=%d account=%s equity=%.2f peak=%.2f floor=%.2f — measured telemetry diagnostic only",
                    strategy.id, strategy.real_account_name,
                    current_equity, peak, peak - trail,
                )
            # This is fresh, plausible measured evidence. Preserve it for the
            # risk observation path even though the breached floor remains a
            # diagnostic-only reason under #2022.
            return (current_equity, peak), "intraday_apex_floor_breached"
        self._should_log_intraday_apex_diagnostic(strategy.id, None, "entry_state")
        return (current_equity, peak), None

    def _report_intraday_apex_telemetry(
        self, strategy: LiveStrategy, now: datetime, *, source: str
    ) -> tuple[Optional[tuple[float, float]], Optional[str]]:
        """Emit and return Apex telemetry without changing entry or exit authority."""
        state, reason = self._intraday_apex_entry_state(strategy, now)
        if reason and self._should_log_intraday_apex_diagnostic(
            strategy.id, reason, "telemetry_report"
        ):
            log.warning(
                "intraday_apex_telemetry_diagnostic: strategy_id=%d account=%s "
                "source=%s reason=%s — configured execution continues",
                strategy.id, strategy.real_account_name, source, reason,
            )
        return state, reason

    def _observe_open_intraday_apex_positions(
        self, now: datetime
    ) -> dict[int, tuple[Optional[tuple[float, float]], Optional[str]]]:
        """Sample open Apex intraday positions once per tick, for diagnostics only.

        This deliberately runs before entry gates: configured DLL, capacity, and
        operator-disable returns in ``RiskManager.can_trade`` must not hide a
        fresh floor breach or unavailable equity snapshot while a source position
        remains open.  The returned per-tick values let the entry path reuse the
        same DB observation instead of increasing its established read cadence.
        """
        observations: dict[int, tuple[Optional[tuple[float, float]], Optional[str]]] = {}
        for strategy in self.strategies:
            if strategy.current_position == 0 or not _is_apex_intraday_eval(strategy):
                continue
            try:
                observations[strategy.id] = self._report_intraday_apex_telemetry(
                    strategy, now, source="open_position"
                )
            except Exception as exc:  # noqa: BLE001 — diagnostics must fail open
                if self._should_log_intraday_apex_diagnostic(
                    strategy.id,
                    "intraday_apex_equity_unavailable",
                    "open_position_observer_error",
                ):
                    log.error(
                        "intraday_apex_open_position_telemetry_failed: strategy_id=%d "
                        "account=%s source=open_position error=%s — configured position management continues",
                        strategy.id, getattr(strategy, "real_account_name", None), type(exc).__name__,
                    )
                observations[strategy.id] = (None, "intraday_apex_equity_unavailable")
        return observations

    def _read_follower_accounts_from_db(self, ids: list[int]) -> dict[int, list[str]]:
        """Read current follower account names for loaded live strategies."""
        from sqlalchemy import text

        if not ids:
            return {}

        with get_db() as db:
            rows = db.execute(
                text("""
                    SELECT ls.id AS strategy_id,
                           COALESCE(followers.follower_accounts, ARRAY[]::text[]) AS follower_accounts
                    FROM live_strategies ls
                    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                    LEFT JOIN LATERAL (
                        SELECT array_agg(DISTINCT pfa.account_name) AS follower_accounts
                        FROM prop_farm_accounts pfa
                        WHERE pfa.sim_account_id = sa.id
                          AND pfa.account_name IS NOT NULL
                          AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                          )
                    ) followers ON TRUE
                    WHERE ls.id = ANY(:ids)
                """),
                {"ids": ids},
            ).fetchall()

        return {
            int(row.strategy_id): list(row.follower_accounts or [])
            for row in rows
        }

    async def _maybe_refresh_follower_accounts(self) -> None:
        """Refresh copy-trade follower names in place without reloading strategies."""
        # getattr-default so a partially-constructed executor (e.g. a reload-path
        # unit test) doesn't AttributeError here; production __init__ always sets it.
        if getattr(self, "broker", None) != "crosstrade":
            return

        strategy_ids = [int(s.id) for s in self.strategies]
        if not strategy_ids:
            return

        try:
            follower_accounts_by_id = self._read_follower_accounts_from_db(strategy_ids)
        except Exception as e:
            log.warning("follower_refresh_db_error: %s", str(e))
            return

        changed = False
        for strat in self.strategies:
            old_followers = list(getattr(strat, "follower_accounts", []) or [])
            new_followers = list(follower_accounts_by_id.get(int(strat.id), []))
            if set(old_followers) == set(new_followers):
                continue

            log.info(
                "follower_accounts_refreshed: strategy_id=%d old=%s new=%s",
                strat.id, old_followers, new_followers,
            )
            before_policy = self._containment_policy_snapshot_best_effort(strat)
            strat.follower_accounts = new_followers
            after_policy = self._containment_policy_snapshot_best_effort(strat)
            # Frozen state remains scalar-only; policy snapshots retain the exact
            # allowlisted topology. This keeps refresh receipts schema-valid while
            # distinguishing same-cardinality binding replacements.
            self._record_containment(
                "follower_binding", "before_refresh", strategy=strat,
                before={"followers": len(old_followers)}, after={"followers": len(old_followers)},
                policy_snapshot=before_policy,
            )
            self._record_containment(
                "follower_binding", "after_refresh", strategy=strat,
                before={"followers": len(old_followers)}, after={"followers": len(new_followers)},
                policy_snapshot=after_policy,
            )
            changed = True

        if changed:
            # Heartbeat safety: _validate_follower_accounts_against_broker awaits a
            # CrossTrade GET /accounts HTTP call, and this method runs inside the main
            # tick loop (via _maybe_reload_strategies). An UNBOUNDED await on a hung CT
            # socket would stall the loop until the 1200s watchdog SIGTERMs the executor
            # — the same failure mode the dark-instrument resubscribe path guards against
            # with asyncio.wait_for. Bound it the same way; a timeout just defers the
            # re-validation to the next follower change.
            try:
                await asyncio.wait_for(
                    self._validate_follower_accounts_against_broker(),
                    timeout=15,
                )
            except asyncio.TimeoutError:
                log.warning(
                    "follower_revalidation_timeout: CrossTrade /accounts did not respond "
                    "within 15s; deferring revalidation to the next follower change"
                )
            except Exception as e:  # noqa: BLE001 — must not escape the tick loop
                # Matches the house style of the file's other wait_for sites: a
                # non-Timeout escape (malformed CT shape, etc.) is logged with an
                # attributable marker and contained, never propagated into the loop.
                log.warning("follower_revalidation_error: %s", str(e))

    async def _ensure_strategy_subscriptions(self) -> None:
        """V4.1.37 (issue #222): verify every enabled-strategy instrument has
        an active IBKR subscription, subscribe any that are missing.

        Issue #222 root cause: five strategies (79, 81, 82, 83, 93) were
        enabled in the DB for 12-15 days with last_signal_time=NULL. The
        strategy load path imported their LiveStrategy objects into memory,
        but the IBKR market-data subscription for their instruments never
        landed — generate_signal() short-circuited every tick on
        `md_feed.is_ready(instrument_id) == False` and the strategies
        produced zero signals from deployment forward.

        The reload subscribe call inside _reload_strategies covers the
        instant a new strategy is enabled, but does NOT retry on failure:
        a transient IBKR-disconnected window when reload fires means the
        subscribe returns False and the strategy is silent forever.

        This method closes that gap: every reload tick (60s), diff the
        currently-enabled strategy instruments against the IBKR feed's
        qualified contracts and re-subscribe any that are missing.

        Safe to call unconditionally — subscribe_instrument is idempotent
        for already-subscribed instruments and quickly returns True. The
        per-tick cost is O(n) set membership checks plus at most one
        subscribe call per missing instrument.
        """
        if not self.strategies:
            return

        # Set of base instrument IDs that at least one enabled strategy uses.
        # IBKR always subscribes the base instrument (gotcha #19), so the
        # diff is against strategy.instrument_id, NOT live_instrument_id.
        required = {s.instrument_id for s in self.strategies}

        # PR #233 review CRITICAL (code-reviewer): use `is_ready()` rather
        # than `_contracts` membership. `_contracts` is written BEFORE
        # `reqHistoricalDataAsync` runs in subscribe_instrument — so the
        # "qualified but no bars" failure mode (ibkr_no_bars branch) would
        # leave _contracts populated and trick this coverage check into
        # thinking the strategy is healthy when it never receives bars.
        # `is_ready()` checks `_history_complete` + ≥50 buffered bars,
        # which is what `generate_signal` actually gates on. Belt-and-
        # suspenders with the ibkr_feed.py fix that pops _contracts on
        # the failure paths.
        try:
            ready = {i for i in required if self.md_feed.is_ready(i)}
        except AttributeError:
            # Defensive: md_feed.is_ready missing → log and bail.
            log.warning("ensure_subscriptions_md_feed_missing")
            return

        missing = required - ready
        subscribed = ready  # for the log line below

        # issue #620: clear ineffective-counters for any instrument that has
        # recovered (now ready / no longer required) — whether via this path or
        # another (dark watchdog, manual restart) — so a fresh drop starts from
        # zero rather than escalating on a stale count. Runs before the no-missing
        # early-return so a fully recovered feed prunes everything.
        if getattr(self, "_ensure_sub_ineffective", None):
            for gone in [k for k in self._ensure_sub_ineffective if k not in missing]:
                self._ensure_sub_ineffective.pop(gone, None)

        if not missing:
            return

        log.warning(
            "ensure_subscriptions_gap_detected: missing=%s required=%d subscribed=%d",
            sorted(missing), len(required), len(subscribed),
        )

        # issue #620: the original loop called md_feed.subscribe_instrument(),
        # whose top-of-function short-circuit `if instrument_id in self._contracts:
        # return True` makes it a SILENT NO-OP for an instrument that is qualified
        # (still in _contracts) but no longer is_ready() — exactly the dropped-feed
        # state this self-heal exists to recover. It returned an OPTIMISTIC True, we
        # logged "subscribed", but the historical reqHistoricalData precursor never
        # re-ran, so the feed stayed dark for 28+ minutes (stuck-at-5) until a full
        # restart. Two changes fix it: (1) use resubscribe_instrument(), which pops
        # _contracts + discards _history_complete BEFORE re-subscribing so the bar
        # load actually re-runs; (2) confirm recovery against is_ready() AFTER the
        # attempt rather than trusting the return value, and escalate after K
        # consecutive ineffective cycles. Recovery reuses the dark-watchdog
        # kill-switch + the SHARED resubscribe cooldown ledger so the self-heal and
        # the dark-instrument path never double-resubscribe the same instrument
        # within one cooldown window (no IB Gateway thrash).
        try:
            from src.config import get_settings
            settings = get_settings()
            if not getattr(settings, "ralph_dark_instrument_recovery_enabled", True):
                # Kill-switch off → detection-only (gap already logged above),
                # no resubscribe. Strictly safer than the old optimistic subscribe.
                return
            cooldown = int(getattr(
                settings, "ralph_watchdog_resubscribe_cooldown_seconds", 300,
            ))
        except Exception as e:
            log.error("ensure_subscriptions_settings_error: %s", str(e))
            return

        # Shared cooldown ledger — same dict the dark-instrument and
        # get_stale_instruments watchdog paths use (lazily created in each).
        if not hasattr(self, "_watchdog_resubscribe_last_at"):
            self._watchdog_resubscribe_last_at: dict[str, float] = {}
        if not hasattr(self, "_ensure_sub_ineffective"):
            self._ensure_sub_ineffective: dict[str, int] = {}

        for instrument_id in sorted(missing):
            now_mono = _time_mod.monotonic()
            last = self._watchdog_resubscribe_last_at.get(instrument_id, 0.0)
            if last and (now_mono - last) < cooldown:
                # Another recovery path (dark watchdog / stale watchdog / a prior
                # self-heal tick) already resubscribed this instrument inside the
                # cooldown window — skip so we don't thrash IB Gateway. The other
                # path owns the failure counter + escalation for this window.
                log.debug(
                    "ensure_subscriptions_cooldown: instrument=%s remaining=%.0fs",
                    instrument_id, cooldown - (now_mono - last),
                )
                continue

            # Write the ledger BEFORE the await so a slow/looping resubscribe
            # cannot re-enter and stack a second attempt (mirrors the dark path).
            self._watchdog_resubscribe_last_at[instrument_id] = now_mono

            ok = False
            try:
                # Bound the per-instrument resubscribe — IB Gateway can hang on a
                # half-open socket and this runs inside the reload loop. An
                # UNBOUNDED await would stall the loop (same class as the dark
                # path's 15s bound; executor-heartbeat-await memory).
                ok = await asyncio.wait_for(
                    self.md_feed.resubscribe_instrument(instrument_id),
                    timeout=15,
                )
            except asyncio.TimeoutError:
                log.error(
                    "ensure_subscriptions_resubscribe_timeout: instrument=%s timeout=15s",
                    instrument_id,
                )
            except Exception as e:
                # Don't blow up the reload loop — next eligible tick retries.
                # Do NOT continue here: fall through to the ineffective counter
                # so a persistently-erroring resubscribe eventually escalates
                # to Telegram instead of looping silently forever. ok=False
                # (set above) ensures we don't take the "recovered" early-exit.
                log.error(
                    "ensure_subscriptions_subscribe_error: instrument=%s error=%s",
                    instrument_id, str(e),
                )

            # issue #620: trust is_ready(), NOT the resubscribe return. A True
            # return with the instrument STILL not is_ready() is the exact silent
            # no-op this fix exists to kill — only claim success when the feed
            # actually advanced.
            try:
                effective = bool(self.md_feed.is_ready(instrument_id))
            except Exception:
                # Any exception from is_ready() (AttributeError, TypeError,
                # RuntimeError …) → treat as not-ready rather than propagating
                # and skipping the remaining instruments in this tick.
                effective = False

            if ok and effective:
                self._ensure_sub_ineffective.pop(instrument_id, None)
                log.info(
                    "ensure_subscriptions_subscribed: instrument=%s — backfilled silent strategy",
                    instrument_id,
                )
                continue

            # Resubscribe returned True but is_ready() did NOT advance (the silent
            # no-op), OR it returned False / timed out. Either way the recovery was
            # INEFFECTIVE. Count consecutive misses per instrument and escalate
            # once the self-heal has demonstrably failed K times, so a persistently
            # stuck feed (e.g. Error 162 cancelling the historical precursor) pages
            # a human instead of looping silently as it did for 28+ min on
            # 2026-06-15. Counter clears on a confirmed recovery (above).
            n = self._ensure_sub_ineffective.get(instrument_id, 0) + 1
            self._ensure_sub_ineffective[instrument_id] = n
            log.warning(
                "ensure_subscriptions_subscribe_ineffective: instrument=%s "
                "consecutive=%d ok=%s ready=%s — resubscribe did not restore the feed",
                instrument_id, n, ok, effective,
            )
            if n >= _ENSURE_SUB_ESCALATE_AFTER:
                await self._notify_ensure_subscriptions_failing(instrument_id, n)

    async def _notify_ensure_subscriptions_failing(self, instrument: str, consecutive: int) -> None:
        """issue #620: escalation Telegram when the subscription self-heal
        (_ensure_strategy_subscriptions) has failed to restore an instrument's
        feed ``consecutive`` times in a row. Distinct from the dark-instrument
        detection/recovery alerts: this fires from the 60s reload self-heal (which
        also covers pre-open / forward-test instruments the session-gated dark
        watchdog skips) and says the auto-resubscribe is NOT re-establishing the
        feed and a restart-class intervention is likely needed. Deduped 60-min,
        keyed on the full instrument id so mini/micro siblings cannot cross-suppress.

        Suppressed while CME Globex is closed (weekend / daily maintenance): with no
        market data to deliver, a failed resubscribe is expected, not actionable. The
        alert still fires during live trading hours, when a dark feed actually matters.
        """
        if not cme_globex_open(datetime.now(_SESSION_ET)):
            record_fire(
                "ensure_subscriptions_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.live._alert_dedup import should_fire
        if not await should_fire("ensure_subscriptions_failing", instrument, window_minutes=60):
            record_fire(
                "ensure_subscriptions_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "ensure_subscriptions_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        root = instrument.split(".")[0]
        msg = (
            "🛠️ <b>Ralph Subscription Self-Heal FAILING</b>\n\n"
            f"<b>{root}</b> — auto-resubscribe failed {consecutive}× in a row\n"
            f"The subscription self-heal is not re-establishing the feed; the "
            f"instrument is dark and may stay dark until a <code>ralph-live</code> restart.\n"
            f"Check IBKR Gateway / historical-data pacing (Error 162) / line limit."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
            if resp.status_code != 200:
                delivered = False
                log.warning(
                    "telegram_ensure_subscriptions_failing_bad_status: "
                    "status=%d body=%.200s",
                    resp.status_code, resp.text,
                )
        except Exception as e:
            log.warning("telegram_ensure_subscriptions_failing_failed: %s", str(e))
        record_fire(
            "ensure_subscriptions_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _reload_strategies(self) -> None:
        """Reload strategies from DB while preserving in-flight state."""
        # Snapshot state to preserve
        saved_pending = list(self._pending_orders)
        saved_failures = dict(self._consecutive_failures)
        saved_pauses = dict(self._failure_pause_until)
        saved_follower_divergence_streak = dict(self._follower_divergence_streak)
        saved_follower_divergence_streak_ts = dict(self._follower_divergence_streak_ts)
        saved_copy_leg_halted = dict(self._copy_leg_halted)
        saved_copy_leg_halt_last_divergence = dict(self._copy_leg_halt_last_divergence)
        old_strategy_map = {s.id: s for s in self.strategies}
        old_instruments = {s.instrument_id for s in self.strategies}

        # Rebuild strategy list from DB
        await self.load_strategies()

        new_strategy_map = {s.id: s for s in self.strategies}

        # Restore pending orders — update strategy references
        restored_pending = []
        for pending in saved_pending:
            old_strat = pending["strategy"]
            new_strat = new_strategy_map.get(old_strat.id)
            if new_strat:
                pending["strategy"] = new_strat
                restored_pending.append(pending)
            else:
                # Strategy was disabled but has in-flight order — keep monitoring
                log.warning(
                    "reload_orphaned_pending: strategy_id=%d order_db_id=%d — keeping for fill resolution",
                    old_strat.id, pending.get("order_db_id", 0),
                )
                restored_pending.append(pending)
        self._pending_orders = restored_pending

        # Restore failure tracking
        for sid, count in saved_failures.items():
            if sid in new_strategy_map:
                self._consecutive_failures[sid] = count
        for sid, until in saved_pauses.items():
            if sid in new_strategy_map:
                self._failure_pause_until[sid] = until
        for key, streak in saved_follower_divergence_streak.items():
            if key[0] in new_strategy_map:
                self._follower_divergence_streak[key] = streak
        for key, timestamp in saved_follower_divergence_streak_ts.items():
            if key[0] in new_strategy_map:
                self._follower_divergence_streak_ts[key] = timestamp
        for sid, reason in saved_copy_leg_halted.items():
            if sid in new_strategy_map:
                self._copy_leg_halted[sid] = reason
        for sid, timestamp in saved_copy_leg_halt_last_divergence.items():
            if sid in new_strategy_map:
                self._copy_leg_halt_last_divergence[sid] = timestamp
        # Issue #1432: evict copy-leg state for seats that vanished from the reload,
        # so a removed strategy cannot leave a latent halt or retained alert
        # timestamp behind. PRUNE, never rebuild-from-snapshot: `load_strategies()`
        # above is an await, and a concurrent follower-divergence task can arm a
        # halt inside that window. Replacing the live dicts with the pre-await
        # snapshot would silently discard that halt and re-open the entry gate.
        self._follower_divergence_streak = {
            key: streak
            for key, streak in self._follower_divergence_streak.items()
            if key[0] in new_strategy_map
        }
        self._follower_divergence_streak_ts = {
            key: timestamp
            for key, timestamp in self._follower_divergence_streak_ts.items()
            if key[0] in new_strategy_map
        }
        self._copy_leg_halted = {
            sid: reason
            for sid, reason in self._copy_leg_halted.items()
            if sid in new_strategy_map
        }
        self._copy_leg_halt_last_divergence = {
            sid: timestamp
            for sid, timestamp in self._copy_leg_halt_last_divergence.items()
            if sid in new_strategy_map
        }
        # Observe the saved halt only after the original live-map prune. A removed
        # seat is now actually absent, while a concurrent arm during the reload
        # await remains intact. The removed seat retains its pre-reload identity.
        for sid, reason in saved_copy_leg_halted.items():
            current = new_strategy_map.get(sid)
            if current is None:
                self._record_containment(
                    "strategy_reload", "removed_seat_pruned", strategy=old_strategy_map.get(sid),
                    before={"strategy_id": sid, "halted": True, "reason": reason},
                    after={"strategy_id": sid, "halted": False},
                )
            else:
                self._record_containment(
                    "strategy_reload", "retained_binding", strategy=current,
                    before={"halted": True, "reason": reason}, after={"halted": True},
                )
        for sid, reason in self._copy_leg_halted.items():
            if sid not in saved_copy_leg_halted:
                self._record_containment(
                    "strategy_reload", "halt_armed_during_reload", strategy=new_strategy_map[sid],
                    before={"halted": False}, after={"halted": True, "reason": reason},
                )

        # Update IBKR instrument subscriptions
        new_instruments = {s.instrument_id for s in self.strategies}
        to_add = new_instruments - old_instruments
        to_remove = old_instruments - new_instruments

        for inst_id in to_add:
            ok = await self.md_feed.subscribe_instrument(inst_id)
            if ok:
                log.info("reload_instrument_subscribed: %s", inst_id)
            else:
                log.error("reload_instrument_subscribe_failed: %s", inst_id)

        for inst_id in to_remove:
            # Only unsubscribe if no remaining strategy uses this instrument
            still_used = any(s.instrument_id == inst_id for s in self.strategies)
            if not still_used:
                self.md_feed.unsubscribe_instrument(inst_id)
                log.info("reload_instrument_unsubscribed: %s", inst_id)

        log.info(
            "strategies_reloaded: total=%d added_instruments=%s removed_instruments=%s",
            len(self.strategies),
            sorted(to_add) if to_add else "none",
            sorted(to_remove) if to_remove else "none",
        )

        # Reconcile positions after reload
        await self._reconcile_positions()

    def _get_strategy_module(self, strategy_type_id: str):
        """Lazy-load a strategy module."""
        if strategy_type_id not in self._strategy_modules:
            from src.strategies import STRATEGY_REGISTRY

            if strategy_type_id in STRATEGY_REGISTRY:
                self._strategy_modules[strategy_type_id] = STRATEGY_REGISTRY[
                    strategy_type_id
                ]
            else:
                log.error("strategy_not_found: strategy_type_id=%s", strategy_type_id)
                return None
        return self._strategy_modules[strategy_type_id]

    # Timeframe resample rules for OHLCV
    _RESAMPLE_AGG = {
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }

    # Map strategy timeframe strings to pandas resample offsets
    _TF_TO_OFFSET = {
        "1m": "1min", "2m": "2min", "5m": "5min",
        "10m": "10min", "15m": "15min", "30m": "30min", "60m": "60min",
    }

    def _nt_contract_key_for_strategy(self, strategy: "LiveStrategy") -> str:
        """Resolve the actual NT traded contract for stale-tick gating (#904)."""
        effective_instrument = strategy.live_instrument_id or strategy.instrument_id
        base = (effective_instrument or "").replace(".v.0", "")
        if not base:
            return ""
        try:
            from src.crosstrade.trading import _get_front_month_mmyy
            from src.live.stale_tick_detector import canonical_nt_contract
            return canonical_nt_contract(f"{base} {_get_front_month_mmyy(base)}")
        except Exception as exc:  # noqa: BLE001 — fail-open, but loudly
            log.warning(
                "stale_tick_contract_resolve_failed: strategy_id=%d instrument=%s err=%s — entry gate skipped",
                strategy.id, effective_instrument, exc,
            )
            return ""

    def _warn_unmatched_stale_tick_scope(self, settings) -> None:
        """Surface a stale-tick gate scope that names roots no live seat trades.

        A typo (`GCC` for `GC`) silently narrows the ARMED gate to nothing, and
        the only other symptom would be an entry that quietly is not blocked.
        Warn once per distinct scope value, never more (this runs every cycle).
        """
        try:
            if not bool(getattr(settings, "ralph_stale_tick_entry_gate_enabled", False)):
                return
            scope_raw = str(getattr(settings, "ralph_stale_tick_entry_gate_roots", "") or "")
            if getattr(self, "_stale_tick_scope_warned_for", None) == scope_raw:
                return
            tokens = [p.strip() for p in scope_raw.replace(";", ",").split(",") if p.strip()]
            if not tokens or "*" in tokens:
                self._stale_tick_scope_warned_for = scope_raw
                return
            from src.live.stale_tick_detector import normalize_root
            seat_roots = {
                normalize_root(getattr(s, "live_instrument_id", None) or s.instrument_id)
                for s in (self.strategies or [])
            }
            unmatched = sorted({normalize_root(t) for t in tokens} - seat_roots)
            if unmatched:
                log.warning(
                    "stale_tick_entry_gate_scope_unmatched: roots=%s in "
                    "ralph_stale_tick_entry_gate_roots=%r match no enabled seat — those "
                    "roots are NOT gated (check for a typo)",
                    unmatched, scope_raw,
                )
            self._stale_tick_scope_warned_for = scope_raw
        except Exception as exc:  # noqa: BLE001 — a diagnostic must never break detection
            log.debug("stale_tick_scope_warn_failed: %s", exc)

    def _clear_stale_tick_suspects(self) -> None:
        """Drop every standing stale-tick suspect and invalidate the eval clock.

        #1437 fail-open: an armed gate must never block an entry on evidence the
        current cycle could not re-confirm. Every ``_check_stale_ticks`` path that
        returns without completing an evaluation calls this.
        """
        self._stale_tick_suspect_roots = set()
        self._stale_tick_suspect_contracts = set()
        self._stale_tick_suspect_counts = {}
        self._stale_tick_suspect_contract_counts = {}
        self._stale_tick_last_eval_utc = None

    def _canonical_feed_gate_decision_for_read(self):
        """Return the cached #1591 verdict, defaulting to a blocked decision."""
        from src.live.canonical_feed_gate import CanonicalFeedGateDecision

        decision = getattr(self, "_canonical_feed_gate_decision", None)
        if isinstance(decision, CanonicalFeedGateDecision):
            return decision
        return CanonicalFeedGateDecision(
            allowed=False,
            maintenance_mode=True,
            healthy_streak=0,
            reasons=("canonical_health_not_refreshed",),
        )

    def _canonical_feed_enabled_seats(self):
        """Exact enabled fleet as (live_strategy_id, canonical NT contract, IBKR instrument).

        Shared by the watchdog refresh (evidence construction) and the entry
        read path (healthy-cache fleet binding) so both derive the fleet
        identically.  Raises on ANY underivable enabled seat — both callers
        fail closed on a raise (#1591).
        """
        from src.live.stale_tick_detector import canonical_nt_contract

        seats = []
        for strategy in getattr(self, "strategies", ()) or ():
            if not getattr(strategy, "is_enabled", True):
                continue
            contract = canonical_nt_contract(self._nt_contract_key_for_strategy(strategy))
            if not contract:
                raise ValueError("enabled strategy has no exact NT contract")
            strategy_id = getattr(strategy, "id", None)
            if not isinstance(strategy_id, int) or isinstance(strategy_id, bool):
                raise ValueError("enabled strategy has no integer live strategy id")
            instrument = getattr(strategy, "instrument_id", None)
            if not isinstance(instrument, str) or not instrument:
                raise ValueError("enabled strategy has no Ralph IBKR instrument")
            seats.append((strategy_id, contract, instrument))
        return tuple(seats)

    def _canonical_feed_healthy_cache_ttl_seconds(self) -> float:
        """Startup-cached healthy-verdict TTL (validated positive; default 45s).

        The health watchdog evaluates on the 30s loop cadence, so the 45s
        default tolerates exactly one missed refresh before a cached healthy
        verdict expires and entries fail closed.  A missing/invalid/nonpositive
        configured value falls back to the safe default — never to "unbounded".
        """
        cached = getattr(self, "_canonical_feed_healthy_cache_ttl", None)
        if cached is None:
            ttl = 45.0
            try:
                from src.config import get_settings
                candidate = float(get_settings().ralph_canonical_feed_healthy_cache_ttl_seconds)
                if candidate > 0:
                    ttl = candidate
                else:
                    log.error(
                        "canonical_feed_healthy_cache_ttl_invalid: value=%s — using safe default %.1fs",
                        candidate, ttl,
                    )
            except Exception as exc:  # noqa: BLE001 — config failure must fail safe, not crash an entry read
                log.error(
                    "canonical_feed_healthy_cache_ttl_unavailable: %s — using safe default %.1fs",
                    exc, ttl,
                )
            self._canonical_feed_healthy_cache_ttl = ttl
            cached = ttl
        if isinstance(cached, bool) or not isinstance(cached, (int, float)) or cached <= 0:
            return 45.0
        return float(cached)

    def _canonical_feed_healthy_cache_valid(self) -> bool:
        """Fail-closed validity check for a cached HEALTHY #1591 verdict.

        Local state + monotonic clock only — no DB/network I/O in the entry
        path.  Returns False (block) when the healthy metadata is missing or
        malformed, the verdict is older than the TTL, or the executor's current
        enabled fleet set differs from the set evaluated: a hot-loaded or
        changed seat blocks the WHOLE fleet, not just itself.
        """
        try:
            evaluated_mono = getattr(self, "_canonical_feed_healthy_evaluated_mono", None)
            fleet = getattr(self, "_canonical_feed_healthy_fleet", None)
            if isinstance(evaluated_mono, bool) or not isinstance(evaluated_mono, (int, float)):
                return False  # missing/malformed evaluation timestamp
            if not isinstance(fleet, frozenset):
                return False  # missing/malformed fleet binding
            age_s = _time_mod.monotonic() - evaluated_mono
            if not (0.0 <= age_s <= self._canonical_feed_healthy_cache_ttl_seconds()):
                return False  # stale (or clock-insane) healthy verdict
            current = frozenset(
                (strategy_id, contract)
                for strategy_id, contract, _instrument in self._canonical_feed_enabled_seats()
            )
            return current == fleet
        except Exception as exc:  # noqa: BLE001 — a fleet-derivation raise blocks everything
            log.warning("canonical_feed_healthy_cache_check_failed: %s", exc)
            return False

    def _canonical_feed_entry_allowed(self, strategy) -> bool:
        """Read the watchdog-populated #1591 decision without entry-path I/O.

        A HEALTHY cached verdict is honored only while fresh (monotonic TTL)
        and bound to the exact enabled fleet it was evaluated against.  A
        stale, malformed, or fleet-mismatched healthy cache is converted to a
        blocked maintenance decision — fail closed for normal seats.  The exact
        SimRalph-Test canary exception is unchanged: it applies only to a
        maintenance-latched decision, never to a fresh healthy verdict.
        """
        from src.live.canonical_feed_gate import CanonicalFeedGateDecision, entry_allowed

        decision = self._canonical_feed_gate_decision_for_read()
        cache_valid = self._canonical_feed_healthy_cache_valid() if decision.allowed else False
        if cache_valid:
            try:
                from src.live.stale_tick_detector import canonical_nt_contract

                strategy_id = getattr(strategy, "id", None)
                contract = canonical_nt_contract(self._nt_contract_key_for_strategy(strategy))
                cache_valid = (
                    isinstance(strategy_id, int)
                    and not isinstance(strategy_id, bool)
                    and bool(contract)
                    and (strategy_id, contract) in self._canonical_feed_healthy_fleet
                )
            except Exception as exc:  # noqa: BLE001 — an unbound dispatch candidate must fail closed
                log.warning(
                    "canonical_feed_strategy_binding_check_failed: strategy_id=%s error=%s",
                    getattr(strategy, "id", None), exc,
                )
                cache_valid = False
        if decision.allowed and not cache_valid:
            log.warning(
                "canonical_feed_healthy_cache_invalid: strategy_id=%s — treating cached healthy verdict as blocked",
                getattr(strategy, "id", None),
            )
            decision = CanonicalFeedGateDecision(
                allowed=False,
                maintenance_mode=True,
                healthy_streak=0,
                reasons=("canonical_health_cache_invalid",),
            )
        account_name = getattr(strategy, "broker_account_name", None)
        if account_name is None:
            account_name = getattr(strategy, "sim_master_account_name", None)
        return entry_allowed(
            decision,
            account_name=account_name,
        )

    def _record_canonical_feed_risk_block(self, strategy) -> None:
        """Log the cached block reason; the run loop owns risk counters."""
        decision = self._canonical_feed_gate_decision_for_read()
        log.warning(
            "canonical_feed_entry_block: strategy_id=%s reasons=%s maintenance_mode=%s",
            getattr(strategy, "id", None),
            ",".join(decision.reasons),
            decision.maintenance_mode,
        )

    async def _refresh_canonical_feed_health(self) -> None:
        """Refresh #1591 fleet evidence once per watchdog pass, fail closed."""
        import inspect
        import json
        from datetime import datetime, timezone

        from sqlalchemy import text
        from src.config import get_settings
        from src.live.canonical_feed_gate import (
            CanonicalFeedEvidence,
            CanonicalFeedGateConfig,
            CanonicalFeedGateDecision,
            CanonicalFeedHealthState,
            ContractCertification,
            evaluate_canonical_feed_gate,
        )
        from src.live.stale_tick_detector import (
            HeartbeatWindow,
            canonical_nt_contract,
            classify_stale_mode,
        )

        blocked = CanonicalFeedGateDecision(
            allowed=False,
            maintenance_mode=True,
            healthy_streak=0,
            reasons=("canonical_health_refresh_failed",),
        )
        try:
            settings = get_settings()
            config = CanonicalFeedGateConfig(
                ibkr_reference_max_age_seconds=settings.ralph_canonical_feed_ibkr_reference_max_age_seconds,
                nt_heartbeat_max_age_seconds=settings.ralph_canonical_feed_nt_heartbeat_max_age_seconds,
                nt_tick_max_age_seconds=settings.ralph_canonical_feed_nt_tick_max_age_seconds,
                certification_max_age_seconds=settings.ralph_canonical_feed_certification_max_age_seconds,
                rearm_healthy_cycles=settings.ralph_canonical_feed_rearm_healthy_cycles,
            )
            seat_rows = self._canonical_feed_enabled_seats()
            seats = [(strategy_id, contract) for strategy_id, contract, _ in seat_rows]
            instruments = [instrument for _, _, instrument in seat_rows]

            # Feed I/O belongs here, never in the individual new-entry loop.
            ibkr_bars = {}
            for instrument in sorted(set(instruments)):
                bars = self.md_feed.get_bars(instrument, limit=1, include_in_progress=True)
                if inspect.isawaitable(bars):
                    bars = await bars
                if bars is None or getattr(bars, "empty", True):
                    raise ValueError(f"no IBKR reference bar for {instrument}")
                bar_at = bars.index[-1]
                ibkr_bars[instrument] = bar_at.to_pydatetime() if hasattr(bar_at, "to_pydatetime") else bar_at

            now = datetime.now(timezone.utc)
            with get_db() as db:
                state_row = db.execute(
                    text("SELECT maintenance_mode, healthy_streak FROM canonical_feed_health_state WHERE singleton = TRUE")
                ).mappings().first()
                if state_row is None:
                    state = CanonicalFeedHealthState(maintenance_mode=True, healthy_streak=0)
                else:
                    maintenance_mode = state_row["maintenance_mode"]
                    healthy_streak = state_row["healthy_streak"]
                    if type(maintenance_mode) is not bool or type(healthy_streak) is not int or healthy_streak < 0:
                        raise ValueError("malformed canonical feed health state")
                    state = CanonicalFeedHealthState(maintenance_mode, healthy_streak)
                heartbeat_rows = db.execute(
                    text(
                        """
                        SELECT instrument, last_tick_utc, tick_count, provider, received_at
                        FROM nt_tick_heartbeats
                        WHERE received_at >= NOW() - INTERVAL '5 minutes'
                        ORDER BY instrument, received_at
                        """
                    )
                ).fetchall()
                certification_rows = db.execute(
                    text(
                        """
                        SELECT DISTINCT ON (live_strategy_id, contract_symbol)
                               live_strategy_id, contract_symbol, status, certified_at
                        FROM canonical_contract_certifications
                        WHERE live_strategy_id = ANY(:strategy_ids)
                        ORDER BY live_strategy_id, contract_symbol, certified_at DESC, id DESC
                        """
                    ),
                    {"strategy_ids": [strategy_id for strategy_id, _ in seats]},
                ).fetchall()

                by_contract = {contract: [] for _, contract in seats}
                for row in heartbeat_rows:
                    contract = canonical_nt_contract(getattr(row, "instrument", None))
                    if contract in by_contract:
                        by_contract[contract].append(row)
                # #1591 (review repair): a THIN exact contract may have no
                # heartbeat rows at all while remaining tradable — its #1592
                # exact-contract certification is the authoritative seat proof,
                # and another contract's explicit-IBKR heartbeat window proves
                # fleet feed health.  Missing rows must therefore NOT raise.
                # Windows are built only from available well-formed rows for
                # expected contracts; the pure evaluator requires at least one
                # valid window and blocks on any classified delayed window.
                windows = []
                window_records = []  # (contract, HeartbeatWindow, provider, raw_row_count)
                heartbeat_ats = []
                tick_ats = []
                providers = []
                for contract, rows in by_contract.items():
                    well_formed = []
                    for row in rows:
                        received_at = getattr(row, "received_at", None)
                        last_tick_at = getattr(row, "last_tick_utc", None)
                        if received_at is None or last_tick_at is None:
                            continue  # malformed row: excluded from evidence, never fatal
                        try:
                            lag_s = (received_at - last_tick_at).total_seconds()
                        except Exception:  # noqa: BLE001 — mixed naive/aware or non-datetime: malformed
                            continue
                        well_formed.append((received_at, last_tick_at, lag_s, getattr(row, "tick_count", 0), row))
                    if not well_formed:
                        continue  # no usable rows for this (possibly thin) contract
                    # Classify the CURRENT regime, not the entire five-minute
                    # query history. Keeping healthy-era rows after a delayed-feed
                    # transition makes min_lag_s look current and can mask a fixed
                    # offset for nearly five minutes. Four heartbeats are the
                    # classifier's minimum sample size and represent roughly one
                    # minute at the exporter's 15-second cadence.
                    well_formed.sort(key=lambda item: item[0])
                    current_regime = well_formed[-4:]
                    try:
                        tick_total = sum(max(0, int(item[3] or 0)) for item in current_regime)
                    except (TypeError, ValueError):
                        continue  # malformed tick counts: no window from bad data
                    received = [item[0] for item in current_regime]
                    ticks = [item[1] for item in current_regime]
                    lags = [item[2] for item in current_regime]
                    latest = current_regime[-1]
                    provider = getattr(latest[4], "provider", None)
                    providers.append(provider)
                    heartbeat_ats.append(latest[0])
                    tick_ats.append(max(ticks))
                    window = HeartbeatWindow(
                        first_received_utc=min(received), last_received_utc=max(received),
                        first_last_tick_utc=min(ticks), last_last_tick_utc=max(ticks),
                        tick_count=tick_total,
                        samples=len(current_regime), min_lag_s=min(lags),
                    )
                    windows.append((contract, window))
                    window_records.append((contract, window, provider, len(rows)))
                certifications = tuple(
                    ContractCertification(
                        live_strategy_id=int(getattr(row, "live_strategy_id")),
                        contract=str(getattr(row, "contract_symbol")),
                        status=str(getattr(row, "status")),
                        certified_at=getattr(row, "certified_at"),
                    )
                    for row in certification_rows
                )
                # Freshness predicates use the FRESHEST available heartbeat and
                # Last tick, not the minimum across contracts: a thin certified
                # contract's legitimately old Last tick must not stale out a
                # fleet whose feed health is proven by another contract's
                # explicit-IBKR window (#1592 certification carries the seat).
                evidence = CanonicalFeedEvidence(
                    ralph_ibkr_bar_at=min(ibkr_bars.values()) if len(ibkr_bars) == len(set(instruments)) else None,
                    nt_heartbeat_at=max(heartbeat_ats) if heartbeat_ats else None,
                    nt_provider="IBKR" if providers and all(provider == "IBKR" for provider in providers) else None,
                    nt_last_tick_at=max(tick_ats) if tick_ats else None,
                    nt_heartbeat_windows=tuple(windows),
                    enabled_seats=tuple(seats),
                    certifications=certifications,
                )
                decision = evaluate_canonical_feed_gate(
                    now_utc=now, evidence=evidence, state=state, config=config
                )
                # #1591 (review repair): durable evidence must be ACCURATE.
                # certification_observed_at is the latest ACTUAL certification
                # timestamp observed (NULL when no certificate row exists) —
                # never NOW()-on-empty.  fixed_delay_observed_at is set only
                # when this evaluation positively observed delayed evidence.
                certified_ats = []
                for cert in certifications:
                    certified_at = cert.certified_at
                    if isinstance(certified_at, datetime):
                        certified_ats.append(
                            certified_at if certified_at.tzinfo is not None
                            else certified_at.replace(tzinfo=timezone.utc)
                        )
                certification_observed_at = max(certified_ats) if certified_ats else None
                fixed_delay_observed_at = now if "nt_heartbeat_delayed" in decision.reasons else None

                def _iso(value):
                    return value.isoformat() if isinstance(value, datetime) else None

                predicate_evidence = {
                    "enabled_seats": [[strategy_id, contract] for strategy_id, contract in seats],
                    "heartbeat_contracts": {
                        contract: {
                            "provider": provider,
                            "raw_rows": raw_rows,
                            "window": {
                                "samples": window.samples,
                                "tick_count": window.tick_count,
                                "first_received_utc": _iso(window.first_received_utc),
                                "last_received_utc": _iso(window.last_received_utc),
                                "first_last_tick_utc": _iso(window.first_last_tick_utc),
                                "last_last_tick_utc": _iso(window.last_last_tick_utc),
                                "min_lag_s": window.min_lag_s,
                            },
                            "classification": classify_stale_mode(
                                window, stale_threshold_s=config.nt_tick_max_age_seconds
                            ),
                        }
                        for contract, window, provider, raw_rows in window_records
                    },
                    # Expected contracts with no usable heartbeat rows (thin,
                    # certification-carried seats) — auditable, not an error.
                    "contracts_without_heartbeat_rows": sorted(
                        contract for contract in by_contract
                        if all(record[0] != contract for record in window_records)
                    ),
                    "certifications": {
                        f"{cert.live_strategy_id}:{cert.contract}": {
                            "status": cert.status,
                            "certified_at": _iso(cert.certified_at),
                        }
                        for cert in certifications
                    },
                }
                db.execute(
                    text(
                        """
                        INSERT INTO canonical_feed_health_state
                          (singleton, maintenance_mode, healthy_streak, last_blocked_at,
                           last_recovered_at, last_transition, ralph_ibkr_reference_at,
                           nt_heartbeat_at, nt_last_tick_at, fixed_delay_observed_at,
                           certification_observed_at, reasons, predicate_evidence,
                           evaluated_at, updated_at)
                        VALUES
                          (TRUE, :maintenance_mode, :healthy_streak,
                           CASE WHEN :transition = 'blocked' THEN NOW() END,
                           CASE WHEN :transition = 'recovered' THEN NOW() END,
                           :transition, :ralph_ibkr_reference_at, :nt_heartbeat_at,
                           :nt_last_tick_at, :fixed_delay_observed_at,
                           :certification_observed_at, CAST(:reasons AS jsonb),
                           CAST(:predicate_evidence AS jsonb), NOW(), NOW())
                        ON CONFLICT (singleton) DO UPDATE SET
                          maintenance_mode = EXCLUDED.maintenance_mode,
                          healthy_streak = EXCLUDED.healthy_streak,
                          last_blocked_at = CASE WHEN :transition = 'blocked' THEN NOW()
                                                 ELSE canonical_feed_health_state.last_blocked_at END,
                          last_recovered_at = CASE WHEN :transition = 'recovered' THEN NOW()
                                                   ELSE canonical_feed_health_state.last_recovered_at END,
                          last_transition = COALESCE(:transition, canonical_feed_health_state.last_transition),
                          ralph_ibkr_reference_at = EXCLUDED.ralph_ibkr_reference_at,
                          nt_heartbeat_at = EXCLUDED.nt_heartbeat_at,
                          nt_last_tick_at = EXCLUDED.nt_last_tick_at,
                          fixed_delay_observed_at = EXCLUDED.fixed_delay_observed_at,
                          certification_observed_at = EXCLUDED.certification_observed_at,
                          reasons = EXCLUDED.reasons,
                          predicate_evidence = EXCLUDED.predicate_evidence,
                          evaluated_at = EXCLUDED.evaluated_at,
                          updated_at = NOW()
                        """
                    ),
                    {
                        "maintenance_mode": decision.maintenance_mode,
                        "healthy_streak": decision.healthy_streak,
                        "transition": decision.transition,
                        "ralph_ibkr_reference_at": evidence.ralph_ibkr_bar_at,
                        "nt_heartbeat_at": evidence.nt_heartbeat_at,
                        "nt_last_tick_at": evidence.nt_last_tick_at,
                        "fixed_delay_observed_at": fixed_delay_observed_at,
                        "certification_observed_at": certification_observed_at,
                        "reasons": json.dumps(list(decision.reasons)),
                        "predicate_evidence": json.dumps(predicate_evidence),
                    },
                )
                db.commit()
            self._canonical_feed_gate_decision = decision
            # Bind a HEALTHY verdict to a monotonic evaluation timestamp and the
            # exact enabled fleet set it was evaluated against; anything else
            # clears the binding so the entry read path fails closed (#1591).
            if decision.allowed:
                self._canonical_feed_healthy_evaluated_mono = _time_mod.monotonic()
                self._canonical_feed_healthy_fleet = frozenset(seats)
            else:
                self._canonical_feed_healthy_evaluated_mono = None
                self._canonical_feed_healthy_fleet = None
            if decision.transition is not None:
                try:
                    await self._notify_canonical_feed_transition(decision)
                except Exception:
                    # Notification transport/audit failure must not rewrite a
                    # successfully persisted health verdict into a contradictory
                    # state. Keep the safety decision and retry visibility on the
                    # next actual transition.
                    log.exception(
                        "canonical_feed_health_transition_notification_failed: transition=%s",
                        decision.transition,
                    )
        except Exception:
            # Refresh failure invalidates the healthy cache immediately: the
            # next entry read must NOT honor a verdict whose freshness/fleet
            # binding can no longer be trusted.
            self._canonical_feed_healthy_evaluated_mono = None
            self._canonical_feed_healthy_fleet = None
            previous = self._canonical_feed_gate_decision_for_read()
            if previous.allowed or not previous.maintenance_mode:
                blocked = CanonicalFeedGateDecision(
                    allowed=False,
                    maintenance_mode=True,
                    healthy_streak=0,
                    reasons=blocked.reasons,
                    transition="blocked",
                )
            self._canonical_feed_gate_decision = blocked
            log.exception(
                "canonical_feed_health_refresh_failed: cache forced blocked; "
                "durable persistence may be unavailable"
            )
            if blocked.transition == "blocked":
                try:
                    await self._notify_canonical_feed_transition(blocked)
                except Exception:
                    log.exception(
                        "canonical_feed_health_refresh_failure_notification_failed"
                    )

    async def _notify_canonical_feed_transition(self, decision) -> None:
        """Emit one transition alert through the audited notification chokepoint."""
        import asyncio
        from pathlib import Path
        import sys

        scripts_dir = Path(__file__).resolve().parents[3] / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from notify import notify

        blocked = decision.transition == "blocked"
        severity = "CRITICAL" if blocked else "WARNING"
        # #1591 (review repair): blocked and recovered transitions use DISTINCT
        # stable dedup subjects. Sharing one key let a recovery WARNING's
        # 60-minute dedup window suppress a later CRITICAL block (and vice
        # versa). The alert_type, severities, source, 60-minute per-transition
        # dedup, and the scripts/notify.py::notify chokepoint are unchanged.
        subject = "canonical_feed_health:unhealthy" if blocked else "canonical_feed_health:recovered"
        message = (
            "Canonical IBKR feed health is unhealthy. Health monitoring remains active; "
            "normal Ralph entries continue through standard risk controls. Reasons: "
            + ", ".join(decision.reasons)
            if blocked
            else "Canonical IBKR feed health recovered. Health monitoring remains active; "
            "normal Ralph entries continue through standard risk controls."
        )
        await asyncio.to_thread(
            notify,
            "canonical_feed_health",
            subject,
            severity,
            message,
            source="engine/src/live/executor.py",
            dedup_minutes=60,
            payload={
                "transition": decision.transition,
                "reasons": list(decision.reasons),
            },
        )

    def _stale_tick_entry_block(self, strategy: "LiveStrategy") -> Optional[str]:
        """ARMED (#1437) pre-entry gate for proven stale NT tick clocks (#904).

        Five independent conditions must ALL hold before a new entry is blocked:

          1. ``ralph_stale_tick_entry_gate_enabled`` (default True since #1437).
          2. The seat's traded NT contract RESOLVES. Missing heartbeat or an
             unresolved contract stays UNKNOWN and never gates — no root
             fallback, because a root-only block can phantom-disable the traded
             contract on a roll day when a sibling contract is the real suspect.
          3. That exact contract is currently ``stale_tick_suspect`` AND has been
             for ``ralph_stale_tick_persistence_probes`` consecutive probes. #571
             applied persistence to the ALERT only; an armed gate needs it too,
             or a single-probe blip can block a live entry.
          4. The suspect set comes from a RECENT evaluation
             (``_STALE_TICK_EVAL_MAX_AGE_S``). If ``_check_stale_ticks`` stopped
             running, the last verdict expires instead of gating forever.
          5. The contract's root is in ``ralph_stale_tick_entry_gate_roots``
             (default ``GC,MGC``). An out-of-scope root stays observe-only and
             logs ``stale_tick_entry_gate_would_block`` — the per-ENTRY would-be
             block rate #1437 asks for, which a per-probe alarm count cannot give.

        Exits and flattens are never gated: this is called only from the entry
        path, which ``generate_signal`` already restricts to flat seats.
        """
        try:
            from src.config import get_settings
            settings = get_settings()
            enabled = bool(getattr(settings, "ralph_stale_tick_entry_gate_enabled", False))
            scope_raw = getattr(settings, "ralph_stale_tick_entry_gate_roots", "GC,MGC")
            persistence_probes = max(
                1, int(getattr(settings, "ralph_stale_tick_persistence_probes", 2))
            )
        except Exception as exc:  # noqa: BLE001 — config read failure must not phantom-disable
            log.warning(
                "stale_tick_entry_gate_config_failed: strategy_id=%d err=%s — entry gate skipped",
                strategy.id, exc,
            )
            return None
        if not enabled:
            return None

        contract = self._nt_contract_key_for_strategy(strategy)
        if not contract:
            # Contract resolution failed or produced no key -> UNKNOWN, never gate.
            return None
        if contract not in self._stale_tick_suspect_contracts:
            return None

        # (3) Persistence — the suspect must survive N consecutive probes.
        contract_counts = getattr(self, "_stale_tick_suspect_contract_counts", None) or {}
        probes_seen = int(contract_counts.get(contract, 0))
        if probes_seen < persistence_probes:
            log.info(
                "stale_tick_entry_gate_probe_pending: strategy_id=%d nt_contract=%s probes=%d/%d "
                "— entry allowed until the suspect persists",
                strategy.id, contract, probes_seen, persistence_probes,
            )
            return None

        # (4) Evaluation freshness — a verdict nobody re-confirmed expires.
        last_eval = getattr(self, "_stale_tick_last_eval_utc", None)
        eval_age = None if last_eval is None else (
            datetime.now(timezone.utc) - last_eval
        ).total_seconds()
        if eval_age is None or eval_age > _STALE_TICK_EVAL_MAX_AGE_S:
            log.warning(
                "stale_tick_entry_gate_eval_stale: strategy_id=%d nt_contract=%s eval_age=%s "
                "max=%.0fs — entry ALLOWED (no fresh detector verdict to gate on)",
                strategy.id, contract,
                "never" if eval_age is None else "%.0fs" % eval_age,
                _STALE_TICK_EVAL_MAX_AGE_S,
            )
            return None

        # (5) Scope — metals-first arming; every other root stays observe-only.
        #     `*` is a TOKEN, not a substring: "GC,*oops" must not silently go
        #     fleet-wide (cross-vendor review finding on PR #1536).
        from src.live.stale_tick_detector import normalize_root
        scope_tokens = [
            part.strip()
            for part in str(scope_raw or "").replace(";", ",").split(",")
            if part.strip()
        ]
        scope = {normalize_root(part) for part in scope_tokens}
        fleet_wide = (not scope_tokens) or ("*" in scope_tokens)
        root = normalize_root(contract)
        instrument = strategy.live_instrument_id or strategy.instrument_id
        if not fleet_wide and root not in scope:
            log.warning(
                "stale_tick_entry_gate_would_block: strategy_id=%d instrument=%s nt_contract=%s "
                "root=%s probes=%d — observe-only (root outside gate scope %s); entry ALLOWED",
                strategy.id, instrument, contract, root, probes_seen, sorted(scope),
            )
            return None

        log.warning(
            "stale_tick_entry_gate_block: strategy_id=%d instrument=%s nt_contract=%s probes=%d "
            "— stale_tick_suspect active",
            strategy.id, instrument, contract, probes_seen,
        )
        return "stale_tick_suspect"

    def _live_only_entry_block(
        self,
        strategy: "LiveStrategy",
        *,
        now_utc: datetime,
        now_et: datetime,
    ) -> Optional[str]:
        """#511: the three LIVE-ONLY pre-entry gates the backtester does not model.

        Returns a block-reason tag — one of ``"cooldown"``,
        ``"max_entries_per_day"``, ``"close_window"`` — or ``None`` to proceed.

        The three gates are the wall-clock trade cooldown (V4.1.12), the per-day
        entry cap (V4.1.9), and the 30-minutes-to-close no-entry window (V4.1.9).
        The backtester has no equivalent of any of them — the signal-bar dedup in
        ``generate_signal`` already enforces the backtester's one-trade-per-signal-
        bar rule, which is what the cooldown otherwise approximates. When
        ``RALPH_LIVE_BACKTEST_FAITHFUL`` is ON all three are skipped so live takes
        the same entries the backtest would; default OFF → every gate fires
        exactly as before.

        Side-effect-free by design (the caller owns the ``_dbg_*`` counters and
        the ``continue``) so the gate logic is unit-testable in both modes — see
        ``tests/test_live_risk.py::TestLiveOnlyEntryGates``. ``now_utc`` / ``now_et``
        are injected for the same testability reason.

        Explicitly NOT folded behind faithful mode (still always enforced, and
        therefore not handled here): the failure-pause / gradual-recovery cooldown
        (broker-rejection backoff — the backtest never sees real rejections), the
        signal-bar dedup, and every per-strategy / account-survival gate in
        ``risk.can_trade`` (daily_loss_limit, max_positions, max_drawdown).
        """
        if self.risk.backtest_faithful:
            return None

        # Trade cooldown — 1 bar of the strategy's base timeframe (min 15s, max 900s).
        if strategy.last_signal_time:
            _tf_secs = {"1m": 60, "2m": 120, "5m": 300, "10m": 600, "15m": 900, "30m": 900, "60m": 900}
            _base_tf = strategy.parameters.get("base_timeframe", "1m")
            _cooldown = _tf_secs.get(_base_tf, 60)
            elapsed = (now_utc - strategy.last_signal_time).total_seconds()
            if elapsed < _cooldown:
                return "cooldown"

        # Max entries per day — prevent churning.
        if strategy.entries_today >= strategy.max_entries_per_day:
            return "max_entries_per_day"

        # Close window — no new entries within 30 min of session end. (The separate
        # session can_enter() window and should_flatten() logic are NOT touched.)
        if strategy.session and strategy.session.is_active(now_et):
            _sess_end = strategy.session.end_time or time(16, 0)
            _mins_to_close = (
                _sess_end.hour * 60 + _sess_end.minute
            ) - (now_et.hour * 60 + now_et.minute)
            if 0 < _mins_to_close <= 30 and strategy.current_position == 0:
                return "close_window"

        return None

    def _log_entry_gate_blocked(self, strategy: LiveStrategy, reason: str) -> None:
        """Emit bounded evidence when an early entry gate blocks evaluation.

        This is telemetry only. A bucket is aligned to the strategy's base
        timeframe and keyed by strategy/reason, so repeated ticks cannot flood
        the journal while each signal-close bucket remains observable.
        """
        base_tf = str(strategy.parameters.get("base_timeframe", "1m"))
        bucket_seconds = int(_TF_MINUTES.get(base_tf, 1)) * 60
        bucket = int(datetime.now(timezone.utc).timestamp()) // max(bucket_seconds, 60)
        key = (int(strategy.id), reason)
        buckets = getattr(self, "_entry_gate_blocked_buckets", None)
        if buckets is None:
            buckets = self._entry_gate_blocked_buckets = {}
        if buckets.get(key) == bucket:
            return
        buckets[key] = bucket
        log.info(
            "entry_gate_blocked: strategy_id=%d reason=%s",
            strategy.id,
            reason,
        )

    async def generate_signal(self, strategy: LiveStrategy) -> Optional[dict]:
        """Generate a trading signal for a strategy.

        V4.0.5: Reads bars from IBKR feed (via IB Gateway)
        instead of Tradovate WebSocket.
        V4.0.6: Multi-timeframe support — resamples 1m bars to higher
        timeframes when strategy requires them (e.g., trend_mtf needs 15m).
        V4.0.6: Flat-position gate — only generates signals when flat,
        matching the backtester's one-position-at-a-time behavior.

        Uses the same strategy logic as backtesting - faithful execution.
        """
        # V4.0.6: Only generate signals when flat (matches backtester behavior).
        # The backtester's core loop: `if position == 0: check for entry`.
        # Without this gate, the executor stacks multiple positions on rapid signals.
        if strategy.current_position != 0:
            return None

        # A webhook acknowledgement is not a broker fill. Keep the durable position
        # flat until the fill reconciler books it, but suppress another signal while
        # the first entry's outcome remains unresolved.
        if any(
            pending.get("strategy") is strategy
            for pending in getattr(self, "_pending_orders", [])
        ):
            return None

        # V4.1.7: Warmup position suppression — if signal replay determined
        # we "should" be in a position, suppress new entries. Check if the
        # simulated position would have exited (TP/SL hit) on recent bars.
        if strategy.warmup_position != 0:
            # Check if the warmup position has exited
            if self.md_feed.is_ready(strategy.instrument_id):
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=5)
                if not bars.empty:
                    tp_ticks = int(strategy.parameters.get("tp_ticks", 0))
                    sl_ticks = int(strategy.parameters.get("sl_ticks", 0))
                    tp_dist = tp_ticks * strategy.tick_size
                    sl_dist = sl_ticks * strategy.tick_size
                    ep = strategy.warmup_entry_price

                    for _, bar in bars.iterrows():
                        h, l = float(bar["High"]), float(bar["Low"])
                        if strategy.warmup_position == 1:
                            if (tp_dist > 0 and h >= ep + tp_dist) or (sl_dist > 0 and l <= ep - sl_dist):
                                log.info(
                                    "warmup_position_exited: strategy_id=%d tp_or_sl_hit",
                                    strategy.id,
                                )
                                strategy.warmup_position = 0
                                strategy.warmup_entry_price = 0.0
                                break
                        elif strategy.warmup_position == -1:
                            if (tp_dist > 0 and l <= ep - tp_dist) or (sl_dist > 0 and h >= ep + sl_dist):
                                log.info(
                                    "warmup_position_exited: strategy_id=%d tp_or_sl_hit",
                                    strategy.id,
                                )
                                strategy.warmup_position = 0
                                strategy.warmup_entry_price = 0.0
                                break

                # Also clear warmup if session is no longer active
                if strategy.session and not strategy.session.is_active():
                    strategy.warmup_position = 0
                    strategy.warmup_entry_price = 0.0

            if strategy.warmup_position != 0:
                self._log_entry_gate_blocked(strategy, "warmup_position")
                return None  # Still in simulated position, suppress signals

        module = self._get_strategy_module(strategy.strategy_type_id)
        if module is None:
            return None

        # Read bars from the IBKR feed buffer
        if not self.md_feed.is_ready(strategy.instrument_id):
            return None

        # V4.1.1: Request enough 1m bars so that resampling to higher timeframes
        # still yields >= 50 bars. 500 1m bars only gives ~33 15m bars, which
        # fails the < 50 check and silently prevents signal generation.
        #
        # V4.1.3: For MTF strategies, also account for the HTF EMA warmup period.
        # A strategy with htf_ema_period=45 on 15m needs 45+ fifteen-minute bars,
        # which requires 675+ 1m bars. Without this, the HTF filter runs on
        # incomplete data and produces unreliable trend signals.
        base_tf = strategy.parameters.get("base_timeframe", "1m")
        tf_minutes = _TF_MINUTES
        tf_mult = tf_minutes.get(base_tf, 1)
        bar_limit = _signal_window_bar_limit(base_tf)

        # V4.1.3: Ensure enough bars for HTF EMA warmup on MTF strategies
        if hasattr(module, "required_timeframes") and len(module.required_timeframes) > 1:
            htf_minutes = max(
                tf_minutes.get(tf, 1)
                for tf in module.required_timeframes if tf != "1m"
            )
            htf_ema_period = int(strategy.parameters.get("htf_ema_period", 20))
            # Need 3x the EMA period in HTF bars for stable warmup, converted to 1m bars
            htf_bars_needed = htf_ema_period * 3 * htf_minutes
            bar_limit = max(bar_limit, htf_bars_needed)
        df = self.md_feed.get_bars(strategy.instrument_id, limit=bar_limit)

        if df.empty or len(df) < 50:
            return None

        # V4.0.6: Build multi-timeframe data when strategy requires it.
        # The backtester (main.py) passes a dict {"1m": df_1m, "15m": df_15m}
        # for MTF strategies. Without this, the 15m HTF filter is never applied.
        #
        # V4.1: Also resample for single-TF strategies with base_timeframe != "1m".
        # The backtester fetches data at the base_timeframe directly, but the live
        # executor always receives 1m bars from IBKR. If a strategy's base_timeframe
        # is "15m", we must resample before passing to generate_signals.
        data = df  # Default: single DataFrame for single-timeframe strategies

        if hasattr(module, "required_timeframes") and len(module.required_timeframes) > 1:
            # Multi-timeframe strategy (e.g., trend_mtf): pass dict of DataFrames
            data = {"1m": df}
            for tf in module.required_timeframes:
                if tf == "1m":
                    continue
                offset = self._TF_TO_OFFSET.get(tf)
                if offset:
                    resampled = _resample_live_bars_with_coverage(df, offset, tf)
                    # #578: never evaluate a partial trailing bucket.
                    resampled = _drop_incomplete_trailing_bucket(
                        resampled, df.index, tf_minutes.get(tf, 1)
                    )
                    if not resampled.empty:
                        data[tf] = resampled
                        log.debug(
                            "resampled_bars: instrument=%s timeframe=%s bars=%d",
                            strategy.instrument_id, tf, len(resampled),
                        )
                    else:
                        # #578 (review): a required HTF frame we cannot build
                        # must not silently degrade the strategy into trading
                        # WITHOUT its trend filter — skip this eval loudly.
                        log.warning(
                            "mtf_htf_frame_empty_skipping_eval: strategy_id=%d "
                            "instrument=%s timeframe=%s input_bars=%d",
                            strategy.id, strategy.instrument_id, tf, len(df),
                        )
                        return None
        elif base_tf != "1m":
            # Single-TF strategy with non-1m base (e.g., trend on 15m):
            # resample 1m bars to match what the backtester would provide
            offset = self._TF_TO_OFFSET.get(base_tf)
            if offset:
                data = _resample_live_bars_with_coverage(df, offset, base_tf)
                # #578: never evaluate a partial trailing bucket — the
                # backtester only sees completed bars (root cause of the
                # ORB PL direction inversion).
                data = _drop_incomplete_trailing_bucket(data, df.index, tf_mult)
                if data.empty or len(data) < 50:
                    return None

        # #1695: skip unchanged completed input before the expensive rebuild.
        # Same-tick cache shares the rebuild across identical seats.
        eval_index = _eval_frame_index(data)
        if len(eval_index) == 0:
            return None
        if _completed_input_unchanged(eval_index, strategy._last_evaluated_bar_time):
            self._feature_watermark_skips = (
                getattr(self, "_feature_watermark_skips", 0) + 1
            )
            return None

        cache = getattr(self, "_signal_feature_cache", None)
        if cache is None:
            cache = {}
            self._signal_feature_cache = cache
        cache_key = _signal_feature_cache_key(
            strategy.instrument_id,
            strategy.strategy_type_id,
            strategy.parameters,
            getattr(module, "required_timeframes", None),
            eval_index,
        )
        cached_signals = cache.get(cache_key)
        if cached_signals is not None:
            self._feature_cache_hits = getattr(self, "_feature_cache_hits", 0) + 1
            # Copy so a later in-place write cannot poison the next seat.
            signals = cached_signals.copy()
        else:
            # Run strategy's generate_signals method (same as backtest)
            try:
                _rebuild_t0 = _time_mod.perf_counter()
                signals = module.generate_signals(data, strategy.parameters)
                _rebuild_ms = (_time_mod.perf_counter() - _rebuild_t0) * 1000.0
            except Exception as e:
                log.error(
                    "signal_generation_failed: strategy=%s error=%s",
                    strategy.strategy_type_id,
                    str(e),
                )
                return None
            cache[cache_key] = signals.copy()
            self._feature_rebuilds = getattr(self, "_feature_rebuilds", 0) + 1
            self._feature_rebuild_ms = (
                getattr(self, "_feature_rebuild_ms", 0.0) + _rebuild_ms
            )

        # #1095: prove the designated sim route evaluates actual bars even when
        # no entry fires. The receipt grants no execution/certification evidence.
        emit_canary_evaluation(getattr(self, "feature_router", None), strategy,
                               df.index[-1], len(signals))

        # Issue #343: log input-window shape whenever a signal fires so we can
        # empirically confirm the bb_squeeze input-window bug (500 1m bars →
        # ~80-100 5m bars heavily contaminated with overnight ETH, producing
        # phantom Strategy 89 fires). Behavior-neutral diagnostic — precursor to
        # the structural fix (Wave 2B: widen bar_limit + MAX_BARS_PER_INSTRUMENT).
        if not signals.empty and (signals.iloc[-1].get("entry_long", False) or signals.iloc[-1].get("entry_short", False)):
            log.info(
                "signal_eval_window: strategy_id=%d strategy_type=%s instrument=%s "
                "base_tf=%s input_bars=%d resampled_bars=%d "
                "oldest_bar=%s newest_bar=%s",
                strategy.id, strategy.strategy_type_id, strategy.instrument_id,
                base_tf, len(df), len(data) if isinstance(data, pd.DataFrame) else len(data.get(base_tf, df)),
                df.index[0] if not df.empty else "n/a",
                df.index[-1] if not df.empty else "n/a",
            )

        # V4.1.7: Check recent bars for a signal (not just the last bar).
        # On startup or after bar-boundary delays, a signal from 1-2 bars ago
        # would be lost if we only check iloc[-1]. Lookback scales with timeframe.
        if signals.empty:
            return None

        # V4.1.42 (issues #270, #271): Watermark-bounded lookback.
        # - First call after startup/restart (watermark None): use base_lookback,
        #   preserving V4.1.7's narrow window so we don't re-fire on signals from
        #   prior days that still sit in the data buffer.
        # - Normal operation (watermark set): evaluate only bars truly NEW since
        #   the last call. This both:
        #     (a) prevents phantom trades when a previously-False bar flips True
        #         due to data revision (issue #270), and
        #     (b) widens the lookback to up to MAX_LOOKBACK_BARS to catch
        #         signals from gaps >3 min — IBKR bar formation lag, executor
        #         pause, or any blocked tick (issue #271).
        # - Per-bar age ceiling at max_age below is the final stale-bar guard.
        MAX_LOOKBACK_BARS = 30
        base_lookback = 3 if base_tf == "1m" else 2

        # #586 item 1: the PRE-advance watermark (tz-naive), captured so the
        # late-bucket skip count below can be anchored to UNSEEN bars only. The
        # lookback window overlaps 2-3 bars tick-to-tick, so without this anchor
        # a trickle/sparse/halt scenario (new stale bars arriving one-per-tick)
        # would re-count the same actionable bars every tick, and PMC's per-line
        # SUM would over-subtract from expected_but_not_emitted and mask a
        # genuine divergence. None on startup → count the whole stale tail once.
        prev_watermark_naive = None
        if strategy._last_evaluated_bar_time is None:
            # Startup/restart — narrow window, preserves V4.1.7 semantics.
            lookback = min(base_lookback, len(signals))
        else:
            # Normalize watermark + index for tz-naive comparison.
            # IBKR feed strips tzinfo (ibkr_feed.py:528-536); other feeds may differ.
            last_eval = pd.Timestamp(strategy._last_evaluated_bar_time)
            if last_eval.tzinfo is not None:
                last_eval = last_eval.tz_convert("UTC").tz_localize(None)
            prev_watermark_naive = last_eval
            sig_idx = pd.DatetimeIndex(signals.index)
            if sig_idx.tz is not None:
                sig_idx_naive = sig_idx.tz_convert("UTC").tz_localize(None)
            else:
                sig_idx_naive = sig_idx
            unseen_count = int((sig_idx_naive > last_eval).sum())
            if unseen_count == 0:
                # No new bars since last call — phantom prevention (issue #270).
                return None
            lookback = min(MAX_LOOKBACK_BARS, max(base_lookback, unseen_count), len(signals))

        recent = signals.iloc[-lookback:]

        # V4.1.42 (issue #271): Tz-naive max_age check that actually fires.
        # Pre-V4.1.42 code gated this on bar_time.tzinfo is not None, but
        # IBKR feed always strips tzinfo, so the age filter never ran on live
        # bars — silently letting stale signals slip through after a long pause.
        # Raised ceiling from 5 to 30 min to match the widened lookback window.
        now_utc = pd.Timestamp.utcnow().tz_localize(None)
        max_age = pd.Timedelta(minutes=30)

        # #586 item 2: SURFACE (do not silently act on) a base_timeframe /
        # signals-index-spacing mismatch. The staleness grace below (the bar's
        # own duration, label -> close) uses tf_mult, derived from the
        # base_timeframe param. For every healthy seat the signals are indexed at
        # the base frame, so tf_mult == the real spacing and this is exact. The
        # #586 review flagged a latent case: if an MTF row ever carried
        # base_timeframe != its signals' index granularity, tf_mult would
        # MIS-estimate the bucket duration. We deliberately do NOT derive the
        # grace from the observed spacing instead: on an irregular index the
        # median could fall BELOW the true bucket size and UNDER-grant the age
        # window, dropping a genuinely-fresh bar as stale — a missed real trade,
        # which on money-path is worse than the bounded (30-min-capped) over-grant
        # it would fix. Instead we keep the conservative tf_mult grace and WARN so
        # the operator can correct the seat config. No seat trips this today.
        if len(signals.index) >= 2:
            _sp_deltas = pd.DatetimeIndex(signals.index).to_series().diff().dropna()
            if not _sp_deltas.empty:
                _spacing_min = _sp_deltas.median().total_seconds() / 60.0
                # Only warn when the observed spacing is FINER than tf_mult — i.e.
                # the param claims a coarser bucket than the index actually has,
                # the over-grant condition #586 flags. A COARSER median (a sparse
                # instrument's dropped empty buckets widen the gaps) is expected
                # and safe; warning on it would be per-tick telemetry noise
                # (#586 re-verify NEW-LOW).
                if _spacing_min > 0 and _spacing_min < tf_mult - 0.5:
                    log.warning(
                        "signal_index_spacing_mismatch: strategy_id=%d base_tf=%s "
                        "tf_mult=%d index_spacing_min=%.2f — staleness grace uses "
                        "tf_mult; verify base_timeframe matches the signals index "
                        "(issue #586 item 2)",
                        strategy.id, base_tf, tf_mult, _spacing_min,
                    )

        # V4.1.42 (issue #270): Advance watermark BEFORE the dedup/return path
        # so a no-signal or dedup-skipped bar still moves the watermark forward
        # and we don't re-evaluate it next tick (phantom prevention).
        newest_idx = signals.index[-1]
        nt = pd.Timestamp(newest_idx)
        if nt.tzinfo is not None:
            nt = nt.tz_convert("UTC").tz_localize(None)
        strategy._last_evaluated_bar_time = nt.to_pydatetime()

        # #837: Bracket-scaled stale-signal adverse-move gate — resolve inputs
        # once per tick. The 30-min max_age ceiling above bounds staleness by
        # TIME, but a fast instrument can run a long way inside that window: the
        # backtest entered at opens[i+1] the instant after the signal bar, while
        # the executor market-enters NOW. We reject a candidate whose price has
        # already run in the signal's favor past a bracket-scaled tolerance. The
        # check itself is applied at the emit site below so it gates only the bar
        # we would ACTUALLY trade (dedup-skipped bars must not consume it).
        try:
            from src.config import get_settings as _get_settings
            _sig_move_k = float(
                getattr(
                    _get_settings(), "ralph_stale_signal_move_k",
                    _DEFAULT_STALE_SIGNAL_MOVE_K,
                )
            )
        except Exception:
            _sig_move_k = _DEFAULT_STALE_SIGNAL_MOVE_K
        _sig_sl_ticks = int(strategy.parameters.get("sl_ticks", 0) or 0)
        _sig_tp_ticks = int(strategy.parameters.get("tp_ticks", 0) or 0)
        _sig_move_tol_ticks = _stale_signal_move_tolerance_ticks(
            _sig_sl_ticks, _sig_tp_ticks, _sig_move_k
        )
        # The OHLC frame the signals are indexed on (for the signal bar's close):
        # single-TF -> `data` IS that frame; MTF -> signals are on the 1m frame.
        _sig_ohlc = data.get("1m", df) if isinstance(data, dict) else data
        # Current fill-reference price = the freshest completed 1m close (the best
        # proxy for the market-now price the executor would fill at).
        try:
            _sig_now_price = float(df["Close"].iloc[-1])
        except Exception:
            _sig_now_price = None

        for i in range(len(recent) - 1, -1, -1):  # Most recent first
            bar_time = recent.index[i]
            # V4.1.42 (issue #271): Tz-strip the bar for comparison so the
            # max_age check actually runs (was dead code).
            bt = pd.Timestamp(bar_time)
            if bt.tzinfo is not None:
                bt = bt.tz_convert("UTC").tz_localize(None)
            # #578: measure staleness from the bar's CLOSE, not its label.
            # Post-#578 a base_tf bucket is evaluated when it completes
            # (label + tf_minutes), so label-based age would burn most of the
            # 30-min budget on the bar's own duration (and would make a 60m
            # strategy permanently stale). For 1m bars this shifts the
            # threshold by exactly one minute.
            bar_close = bt + pd.Timedelta(minutes=tf_mult)
            if now_utc - bar_close > max_age:
                # V4.1.42 (issue #271): break, not continue — loop runs
                # newest-to-oldest, so once we hit a stale bar every older bar
                # is also stale.
                completion_delay = now_utc - bar_close
                log.info(
                    "signal_lookback_stale_break: strategy_id=%d bar_time=%s age=%s",
                    strategy.id, bt, completion_delay,
                )
                # #586 item 1: the discard above is intentional fail-safe
                # behavior (a base_tf bucket completing > max_age after its close
                # — the session-final bucket only completable at reopen, a halt,
                # or a very sparse instrument — is too old to act on). Emit a
                # DISTINCT, greppable `late_bucket_skipped` marker carrying the
                # bucket label, base_tf, completion delay, and the number of
                # ACTIONABLE (entry_long/entry_short) signals in the discarded
                # stale tail. The loop runs newest-first, so every bar at index
                # 0..i is also stale and discarded — recent.iloc[:i+1] is the
                # discarded set.
                #
                # GATED ON STEADY-STATE (prev_watermark_naive is not None): we
                # emit the EXPECTED-MISS marker ONLY when the executor was
                # already running and a bucket completed late (the session-final
                # bucket at reopen, a halt, a sparse instrument). On a cold
                # startup/restart (watermark None) the stale discard may instead
                # be an executor-DOWNTIME catch-up — real missed trades the
                # operator MUST see — so we do NOT emit late_bucket_skipped there;
                # the generic signal_lookback_stale_break above keeps it visible
                # and PMC (correctly) still counts the gap. (#586 review HIGH —
                # subtracting a downtime gap would mask a real divergence.)
                #
                # We also count only the UNSEEN bars (index > the pre-advance
                # watermark): the lookback window overlaps 2-3 bars tick-to-tick,
                # so counting the whole tail every tick would re-count the same
                # actionable bar, and PMC's per-line SUM would over-subtract and
                # mask a real divergence (#586 review HIGH).
                if prev_watermark_naive is not None:
                    stale_tail = recent.iloc[: i + 1]
                    if not stale_tail.empty:
                        _tail_idx = pd.DatetimeIndex(stale_tail.index)
                        _tail_idx_naive = (
                            _tail_idx.tz_convert("UTC").tz_localize(None)
                            if _tail_idx.tz is not None
                            else _tail_idx
                        )
                        stale_tail = stale_tail[_tail_idx_naive > prev_watermark_naive]
                    skipped_signals = _count_actionable_signals(stale_tail)
                    # PostMarketCheck greps this marker to treat the
                    # would-be-but-never-emitted trade as an EXPECTED-MISS class
                    # (subtracted from expected_but_not_emitted) so it doesn't
                    # pollute the execution-fidelity funnel as a phantom
                    # divergence.
                    log.info(
                        "late_bucket_skipped: strategy_id=%d bucket_label=%s base_tf=%s "
                        "completion_delay=%s skipped_signals=%d",
                        strategy.id, bt, base_tf, completion_delay, skipped_signals,
                    )
                break
            bar = recent.iloc[i]
            bars_ago = len(recent) - 1 - i
            if bar.get("entry_long", False) or bar.get("entry_short", False):
                # V4.1.12: Signal-bar deduplication — skip if this bar already
                # triggered an entry. Prevents re-entering 4x in 90s on tight-SL
                # strategies (e.g., CL sl_ticks=6 = $0.06 stop, exited in 9s).
                # The backtester only takes one trade per signal bar.
                if strategy._last_entry_bar_time is not None:
                    # Compare bar timestamps, handling tz-naive vs tz-aware
                    last_ts = pd.Timestamp(strategy._last_entry_bar_time)
                    curr_ts = pd.Timestamp(bar_time)
                    if last_ts.tzinfo is not None and curr_ts.tzinfo is None:
                        last_ts = last_ts.tz_localize(None)
                    elif last_ts.tzinfo is None and curr_ts.tzinfo is not None:
                        curr_ts = curr_ts.tz_localize(None)
                    if last_ts == curr_ts:
                        # INFO (not DEBUG) — post_market_audit.parse_executor_logs
                        # greps this line to populate dedup_skip_strategy_ids,
                        # which feeds the B_DATA_SOURCE_DRIFT classifier
                        # branch (#308). At DEBUG it never lands in the log
                        # file under the executor's level=INFO config, leaving
                        # the dedup-evidence axis silently dead in production.
                        log.info(
                            "signal_bar_dedup_skip: strategy_id=%d bar_time=%s "
                            "— already traded this signal bar",
                            strategy.id, bar_time,
                        )
                        continue  # Skip this bar, try older bars in lookback

                # #837: bracket-scaled stale-signal adverse-move gate. Reject this
                # candidate if the market has already run in the signal's favor
                # past min(k*sl_ticks, tp_ticks/2) since the signal bar closed —
                # the backtest's opens[i+1] fill is no longer reachable, so
                # entering at market now is a different, worse (chased) trade. A
                # fresh signal (price hasn't moved), a move AGAINST the signal (a
                # strictly better-than-backtest entry), or a bracketless seat
                # (tolerance None -> nothing to scale to) always pass. This is the
                # freshest actionable bar we would trade this tick; if it is
                # chased we take no entry rather than reaching for an even-staler
                # older bar (return None, not continue).
                _cand_is_long = bool(bar.get("entry_long", False))
                if _sig_move_tol_ticks is not None:
                    _cand_close = None
                    try:
                        _cand_close = float(_sig_ohlc.loc[bar_time, "Close"])
                    except Exception as _e:
                        # Fail-open (do NOT block a real entry on a lookup miss),
                        # but do NOT do it SILENTLY: a frame/index/tz mismatch
                        # that makes the signal-bar close unresolvable would
                        # quietly disable the whole gate and let a chased entry
                        # through. Surface it so a genuine wiring regression is
                        # loud (Engineer review MEDIUM).
                        log.warning(
                            "stale_signal_close_lookup_failed: strategy_id=%d "
                            "bar_time=%s base_tf=%s frame_is_dict=%s err=%s — "
                            "adverse-move gate SKIPPED for this candidate (#837)",
                            strategy.id, bar_time, base_tf, isinstance(data, dict), _e,
                        )
                    _adv_ticks = _stale_signal_adverse_move_ticks(
                        _cand_close, _sig_now_price, _cand_is_long, strategy.tick_size
                    )
                    if _adv_ticks is not None and _adv_ticks > _sig_move_tol_ticks:
                        # #837 review (Engineer, BLOCKING): the lookback window
                        # overlaps 2-3 bars tick-to-tick, so a bar that stays the
                        # freshest actionable signal across ticks (new bars arrive
                        # but carry no signal) would re-emit this marker every
                        # tick — and PMC counts every line, over-subtracting from
                        # expected_but_not_emitted and MASKING genuine Category-I
                        # divergences. Mirror #586's UNSEEN-only accounting: emit
                        # the PMC marker ONCE, on the bar's FIRST sighting
                        # (prev_watermark_naive is None on cold start, else the
                        # bar is newer than the pre-advance watermark). The reject
                        # itself (return None) is unconditional — we never enter
                        # the chased trade, we just don't DOUBLE-COUNT it.
                        _first_sighting = (
                            prev_watermark_naive is None or bt > prev_watermark_naive
                        )
                        if _first_sighting:
                            # Greppable EXPECTED-MISS marker for PostMarketCheck:
                            # an intentional fidelity reject, NOT a phantom
                            # divergence.
                            log.info(
                                "stale_signal_price_moved_reject: strategy_id=%d "
                                "bar_time=%s bars_ago=%d action=%s signal_close=%.4f "
                                "now_price=%.4f adverse_move_ticks=%.2f tol_ticks=%.2f "
                                "sl_ticks=%d tp_ticks=%d move_k=%.3f",
                                strategy.id, bar_time, bars_ago,
                                "Buy" if _cand_is_long else "Sell",
                                _cand_close if _cand_close is not None else float("nan"),
                                _sig_now_price if _sig_now_price is not None else float("nan"),
                                _adv_ticks, _sig_move_tol_ticks,
                                _sig_sl_ticks, _sig_tp_ticks, _sig_move_k,
                            )
                        else:
                            # Re-seen chased bar — still refuse the entry, but at
                            # DEBUG so PMC's per-line subtraction stays 1:1 with
                            # distinct rejected signal bars.
                            log.debug(
                                "stale_signal_price_moved_reject_reseen: "
                                "strategy_id=%d bar_time=%s (already counted)",
                                strategy.id, bar_time,
                            )
                        return None

                if bar.get("entry_long", False):
                    reason = f"entry_long (bars_ago={bars_ago})" if bars_ago > 0 else "entry_long"
                    log.info(
                        "signal_emit: strategy_id=%d strategy_type=%s instrument=%s "
                        "bar_time=%s bars_ago=%d action=Buy lookback=%d",
                        strategy.id, strategy.strategy_type_id,
                        strategy.instrument_id, bar_time, bars_ago, lookback,
                    )
                    candidate = {"action": "Buy", "reason": reason, "_bar_time": bar_time}
                    try:
                        candidate["_candidate_decision_evidence"] = (
                            build_candidate_decision_evidence(
                                live_strategy_id=int(strategy.id),
                                candidate_time=bar_time,
                                action="Buy",
                                reason=reason,
                                source_bars=source_bars_from_dataframe(df),
                                strategy_parameters=dict(strategy.parameters),
                                base_timeframe=base_tf,
                            )
                        )
                    except Exception as exc:
                        log.warning(
                            "candidate_decision_evidence_build_failed: strategy_id=%s "
                            "candidate_time=%s action=Buy error=%s",
                            getattr(strategy, "id", "?"), bar_time, exc,
                        )
                    return candidate
                elif bar.get("entry_short", False):
                    reason = f"entry_short (bars_ago={bars_ago})" if bars_ago > 0 else "entry_short"
                    log.info(
                        "signal_emit: strategy_id=%d strategy_type=%s instrument=%s "
                        "bar_time=%s bars_ago=%d action=Sell lookback=%d",
                        strategy.id, strategy.strategy_type_id,
                        strategy.instrument_id, bar_time, bars_ago, lookback,
                    )
                    candidate = {"action": "Sell", "reason": reason, "_bar_time": bar_time}
                    try:
                        candidate["_candidate_decision_evidence"] = (
                            build_candidate_decision_evidence(
                                live_strategy_id=int(strategy.id),
                                candidate_time=bar_time,
                                action="Sell",
                                reason=reason,
                                source_bars=source_bars_from_dataframe(df),
                                strategy_parameters=dict(strategy.parameters),
                                base_timeframe=base_tf,
                            )
                        )
                    except Exception as exc:
                        log.warning(
                            "candidate_decision_evidence_build_failed: strategy_id=%s "
                            "candidate_time=%s action=Sell error=%s",
                            getattr(strategy, "id", "?"), bar_time, exc,
                        )
                    return candidate

        return None

    async def _dispatch_collected(
        self, to_dispatch: "list[tuple[LiveStrategy, dict]]"
    ) -> None:
        """#407: Dispatch a tick's worth of (strategy, signal) pairs.

        Concurrent mode (self.concurrent_dispatch=True, default): fire every
        pair's execute_signal at once via asyncio.gather so the N broker
        round-trips overlap instead of running end-to-end. The CrossTrade
        webhook call (`await _execute_crosstrade` → httpx.AsyncClient) is true
        async I/O, so the awaits genuinely yield and the round-trips overlap;
        the cheap synchronous DB writes inside each dispatch (get_db() opens a
        fresh session per call) naturally serialize on the single-threaded loop
        without contention.

        Serial mode (flag False): the legacy path — await each dispatch in
        order. Preserved verbatim as a kill-switch fallback.

        In BOTH modes a single strategy's dispatch failure is logged and
        contained — it must never abort the other dispatches or the tick.
        return_exceptions=True is what guarantees that for the gather path.
        """
        if not to_dispatch:
            return
        if self.concurrent_dispatch:
            results = await asyncio.gather(
                *[self.execute_signal(s, sig) for s, sig in to_dispatch],
                return_exceptions=True,
            )
            for (s, _sig), result in zip(to_dispatch, results):
                if isinstance(result, Exception):
                    log.error(
                        "concurrent_dispatch_error: strategy_id=%d error=%s",
                        s.id, str(result), exc_info=result,
                    )
            log.info(
                "concurrent_dispatch_tick: dispatched=%d", len(to_dispatch),
            )
        else:
            for s, sig in to_dispatch:
                try:
                    await self.execute_signal(s, sig)
                except Exception as e:  # noqa: BLE001 — contain per-strategy
                    log.error(
                        "serial_dispatch_error: strategy_id=%d error=%s",
                        s.id, str(e), exc_info=e,
                    )

    async def execute_signal(self, strategy: LiveStrategy, signal: dict) -> None:
        """Execute a trading signal via the selected broker.

        V4.1.44 (issue #313): Per-strategy A/B branch on strategy.entry_timing_mode.

          'signal_close' (DEFAULT) — preserves V4.1.43 behavior verbatim: pop the
          signal's _bar_time for dedup, then synchronously call _send_order_now.

          'next_bar_open' — defer the broker dispatch until the next bar prints
          in the live md_feed. Registers a pending entry record keyed by
          strategy.id; _process_pending_next_bar_entries (called once per
          executor tick) probes md_feed.get_bars() each tick and fires the
          deferred dispatch once the next bar's close timestamp exceeds the
          signal bar's close timestamp. Times out at base_timeframe * 1.5 with
          NO fallback to signal_close — the signal is dropped with an
          entry_deferred_timed_out log marker.
        """
        # #1097 demonstration feature: log-only, no mutation or order-path
        # branch. Every future changed behavior must use the same router API.
        if emit_canary_selfcheck(getattr(self, "feature_router", None), strategy):
            try:
                context = exercised_signal_context(strategy)
                evidence = signal.get("_candidate_decision_evidence")
                if context is not None and isinstance(evidence, dict):
                    evidence["_canary_exercise"] = context
            except Exception as exc:
                log.error("canary_signal_evidence_failed: strategy_id=%s error=%s", strategy.id, exc)

        # V4.1.12: Record signal bar time for deduplication BEFORE placing order.
        # This prevents re-entry on the same signal bar if the SL exits in seconds.
        bar_time = signal.pop("_bar_time", None)
        if bar_time is not None:
            strategy._last_entry_bar_time = bar_time

        # V4.1.44 (issue #313): A/B branch.
        mode = getattr(strategy, "entry_timing_mode", "signal_close") or "signal_close"
        if mode == "next_bar_open":
            self._register_pending_next_bar_entry(strategy, signal, bar_time)
            return

        # mode == 'signal_close' (DEFAULT) — synchronous dispatch.
        # Anti-criterion ISC-24: if mode is somehow neither 'signal_close' nor
        # 'next_bar_open' (DB CHECK constraint should make this impossible, but
        # defense-in-depth matters in real-money code), we fall through to the
        # legacy synchronous path. We do NOT silently treat an unknown mode as
        # next_bar_open (which would be the dangerous direction — it would defer
        # a real-money order on a flag value the operator never set).
        await self._send_order_now(strategy, signal, mode="signal_close")

    def _register_pending_next_bar_entry(
        self,
        strategy: "LiveStrategy",
        signal: dict,
        bar_time: object,
    ) -> None:
        """V4.1.44 (issue #313): Register a deferred-entry record for next_bar_open mode.

        Called from execute_signal on the signal bar's close. Stores the
        signal in self._pending_next_bar_entries keyed by strategy.id; the
        actual broker dispatch fires from _process_pending_next_bar_entries
        on the tick after the next bar prints in md_feed.

        Timeout = base_timeframe seconds * 1.5. If the next bar fails to print
        within that window, the pending entry is dropped (ISC-23: NO fallback
        to signal_close on timeout).
        """
        from datetime import timezone as _timezone
        import time as _time

        # Compute timeout from base_timeframe. Matches the cooldown _tf_secs
        # table in the run() loop so a 5m strategy gets 7.5min, a 1m strategy
        # gets 90s, a 15m strategy gets 22.5min — generous enough that a
        # transient md_feed stall doesn't drop signals, tight enough that a
        # stuck mode doesn't silently accumulate stale pending entries.
        _tf_secs = {
            "1m": 60, "2m": 120, "5m": 300, "10m": 600,
            "15m": 900, "30m": 1800, "60m": 3600,
        }
        base_tf = strategy.parameters.get("base_timeframe", "1m")
        timeout_seconds = _tf_secs.get(base_tf, 60) * 1.5

        # #586 item 3: AUDIT + TRIPWIRE for the next-bucket-open alignment gap.
        # _process_pending_next_bar_entries fires the deferred dispatch on the
        # next 1m PRINT in md_feed (latest_ts > signal_ts), but the backtester's
        # next_bar_open reference for a non-1m seat is the next BASE_TF BUCKET
        # open. For a 1m seat the two coincide, so the current behavior is exact.
        # For a non-1m seat they diverge (the live fill references a ~1-min-later
        # bar, the BT references a full-bucket-later open) — a fill-reference
        # divergence, NOT a regression (Forge MED-2 on PR #583).
        #
        # Live-DB audit (2026-06-19): ZERO live_strategies rows use
        # entry_timing_mode='next_bar_open' (every seat is 'signal_close'), so
        # this path is dormant and the alignment gap cannot bite today. Rather
        # than carry the risk of an untestable next-bucket-alignment rewrite for
        # a feature no seat uses, we DOCUMENT the gap here and emit a loud
        # tripwire the moment a non-1m seat ever enables it — so the divergence
        # is operator-visible at activation instead of silently mispricing fills.
        if base_tf != "1m":
            log.warning(
                "next_bar_open_nonbase_tf_alignment: strategy_id=%d base_tf=%s "
                "— deferred dispatch fires on the next 1m print, NOT the next "
                "%s bucket open; live fill reference diverges from the backtest's "
                "next-bucket-open (issue #586 item 3). Audit/fix before relying "
                "on this seat's fidelity.",
                strategy.id, base_tf, base_tf,
            )

        now_utc = datetime.now(_timezone.utc)
        pending = {
            "strategy": strategy,
            "signal": dict(signal),  # defensive copy — caller may mutate
            "bar_close_ts": bar_time,
            "registered_at": now_utc,
            # Monotonic-clock deadline for the timeout path. We use
            # time.monotonic() (not wall-clock) so a system clock jump
            # cannot cause an early-drop or stuck-pending entry.
            "timeout_at_monotonic": _time.monotonic() + timeout_seconds,
            "timeout_seconds": timeout_seconds,
        }
        # Replace any older pending entry for the same strategy (a fresh signal
        # on a newer bar supersedes a stale one).
        self._pending_next_bar_entries[strategy.id] = pending

        log.info(
            "entry_deferred_registered: strategy_id=%d bar_close_ts=%s mode=next_bar_open "
            "base_tf=%s timeout_s=%.1f instrument=%s action=%s",
            strategy.id, bar_time, base_tf, timeout_seconds,
            strategy.instrument_id, signal.get("action", "<unknown>"),
        )

    async def _process_pending_next_bar_entries(self) -> None:
        """V4.1.44 (issue #313): Tick handler for deferred-entry dispatch.

        Called once per executor tick from run(). For each strategy with a
        pending entry:

          (1) Probe self.md_feed.get_bars(strategy.instrument_id, limit=1)
              for the most recent bar's timestamp.

          (2) If that timestamp is strictly greater than the pending entry's
              bar_close_ts → the next bar has printed. Pop, log
              entry_deferred_fired, dispatch via _send_order_now with
              mode='next_bar_open' (which gates off the sl_bar_overlap_observed
              log; that diagnostic is signal_close-only by design).

          (3) Else if time.monotonic() > timeout_at_monotonic → drop with
              entry_deferred_timed_out. NO fallback. Caller-visible behavior is
              "the strategy did not fire" — same as if a risk gate had blocked
              it. This is ISC-23 / ISC-26 (no sleep, no silent fallback).

        Iterates a snapshot of keys so a concurrent mutation (e.g., a fresh
        signal during dispatch) can't break the loop.
        """
        if not self._pending_next_bar_entries:
            return

        from datetime import timezone as _timezone
        import time as _time
        import pandas as _pd

        now_mono = _time.monotonic()
        now_utc = datetime.now(_timezone.utc)

        for strategy_id in list(self._pending_next_bar_entries.keys()):
            pending = self._pending_next_bar_entries.get(strategy_id)
            if pending is None:
                continue

            strategy: "LiveStrategy" = pending["strategy"]
            signal: dict = pending["signal"]
            signal_bar_close_ts = pending["bar_close_ts"]

            sim_account_id = getattr(strategy, "sim_account_id", None)
            if sim_account_id in getattr(self, "_eval_pending_sim_accounts", set()):
                self._pending_next_bar_entries.pop(strategy_id, None)
                log.warning(
                    "entry_deferred_dropped_eval_settlement_pending: strategy_id=%d "
                    "sim_account_id=%s",
                    strategy_id,
                    sim_account_id,
                )
                continue

            # Timeout check first — if the next bar never printed, drop the
            # signal regardless of any subsequent bar that might arrive.
            if now_mono > pending["timeout_at_monotonic"]:
                self._pending_next_bar_entries.pop(strategy_id, None)
                log.warning(
                    "entry_deferred_timed_out: strategy_id=%d bar_close_ts=%s "
                    "reason=next_bar_did_not_print timeout_s=%.1f instrument=%s action=%s",
                    strategy_id, signal_bar_close_ts, pending["timeout_seconds"],
                    strategy.instrument_id, signal.get("action", "<unknown>"),
                )
                continue

            # Probe the live md_feed for the most recent bar's timestamp.
            try:
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
            except Exception as e:
                # md_feed transient failure — do NOT drop the pending entry,
                # the timeout path will eventually catch a persistent failure.
                log.debug(
                    "entry_deferred_bar_probe_failed: strategy_id=%d err=%s",
                    strategy_id, str(e),
                )
                continue

            if bars is None or getattr(bars, "empty", True):
                continue

            # Latest bar's index value is the bar-close timestamp in
            # md_feed's convention (matches the bar_time string emitted by
            # generate_signal at line ~1020).
            try:
                latest_idx = bars.index[-1]
                latest_ts = _pd.Timestamp(latest_idx)
                signal_ts = _pd.Timestamp(signal_bar_close_ts)
                # Normalize tz so the comparison is well-defined (matches
                # the V4.1.12 dedup normalization at line ~1050).
                if latest_ts.tzinfo is not None and signal_ts.tzinfo is None:
                    latest_ts = latest_ts.tz_localize(None)
                elif latest_ts.tzinfo is None and signal_ts.tzinfo is not None:
                    signal_ts = signal_ts.tz_localize(None)
            except Exception as e:
                log.debug(
                    "entry_deferred_ts_parse_failed: strategy_id=%d err=%s",
                    strategy_id, str(e),
                )
                continue

            if latest_ts > signal_ts:
                # The next bar has printed. Pop, log, dispatch.
                self._pending_next_bar_entries.pop(strategy_id, None)
                log.info(
                    "entry_deferred_fired: strategy_id=%d bar_close_ts=%s "
                    "dispatched_at=%s next_bar_ts=%s instrument=%s action=%s",
                    strategy_id, signal_bar_close_ts, now_utc.isoformat(),
                    latest_ts, strategy.instrument_id,
                    signal.get("action", "<unknown>"),
                )
                # Re-inject _bar_time for downstream _record_order audit trails
                # (the synchronous path popped it before the dispatcher branch).
                signal_for_dispatch = dict(signal)
                if "_bar_time" not in signal_for_dispatch and signal_bar_close_ts is not None:
                    signal_for_dispatch["_bar_time"] = signal_bar_close_ts
                try:
                    await self._send_order_now(
                        strategy, signal_for_dispatch, mode="next_bar_open"
                    )
                except Exception as e:
                    # _send_order_now mirrors the original execute_signal body
                    # and contains its own broker-error handling. A bare
                    # exception escaping here would only come from a defect.
                    log.error(
                        "entry_deferred_dispatch_error: strategy_id=%d err=%s",
                        strategy_id, str(e),
                    )

    def _in_cme_maintenance_halt(self, now: Optional[datetime] = None) -> bool:
        """Session-independent CME maintenance-halt check for the entry chokepoint (#644).

        Pure decision seam consumed by _send_order_now so the halt suppression covers the
        deferred next_bar_open path and GLOBEX/None-session seats that bypass
        SessionConfig.can_enter(). `now` defaults to wall-clock; a naive value is treated as
        ET. ET-anchored via the shared in_cme_maintenance_halt helper (DST-correct).
        """
        now = now or datetime.now(_SESSION_ET)
        if now.tzinfo is None:
            now = now.replace(tzinfo=_SESSION_ET)
        return in_cme_maintenance_halt(now.astimezone(_SESSION_ET))

    def _is_cme_market_open(
        self, now: Optional[datetime] = None, instrument: Optional[str] = None,
    ) -> bool:
        """Standard CME market-open seam for safety recovery paths (#1011).

        Uses product trading hours, not the strategy's entry window: an RTH
        strategy can need an exit at the evening reopen. Grains close at
        14:20 ET and reopen at 20:00 ET, outside the global Globex envelope.
        Other products retain the existing weekend/maintenance semantics.
        """
        now = now or datetime.now(_SESSION_ET)
        if now.tzinfo is None:
            now = now.replace(tzinfo=_SESSION_ET)
        return instrument_market_open(instrument, now.astimezone(_SESSION_ET))

    @staticmethod
    def _orphan_alert_subject(strategy: LiveStrategy) -> str:
        """Stable dedup subject for one quarantine event, not one strategy forever."""
        quarantined_at = strategy.orphan_quarantined_at
        if isinstance(quarantined_at, datetime):
            return f"{strategy.id}:{quarantined_at.isoformat()}"
        return f"{strategy.id}:unknown"

    def _candidate_evidence_write_done(self, task: "asyncio.Task[bool]") -> None:
        """Release one writer slot and surface failures without touching dispatch."""
        tasks = getattr(self, "_candidate_evidence_tasks", None)
        if tasks is not None:
            tasks.discard(task)
        try:
            persisted = task.result()
        except asyncio.CancelledError:
            log.warning("candidate_decision_evidence_write_task_cancelled")
        except Exception as exc:
            log.error(
                "candidate_decision_evidence_write_task_failed: error=%s",
                exc,
                exc_info=exc,
            )
        else:
            if not persisted:
                log.error("candidate_decision_evidence_write_reported_failure")

    def _schedule_candidate_evidence_write(self, evidence: dict) -> None:
        """Schedule one independent sync writer without ever awaiting it."""
        tasks = getattr(self, "_candidate_evidence_tasks", None)
        if tasks is None:
            tasks = set()
            self._candidate_evidence_tasks = tasks

        # A done callback normally removes completed tasks. Clean first as a
        # capacity backstop when this tick runs before callbacks are serviced.
        for completed in tuple(task for task in tasks if task.done()):
            tasks.discard(completed)

        fingerprint = str(evidence.get("decision_fingerprint") or "")
        if len(tasks) >= CANDIDATE_EVIDENCE_MAX_IN_FLIGHT:
            log.error(
                "candidate_decision_evidence_dropped_inflight_full: "
                "strategy_id=%s fingerprint=%s in_flight=%d limit=%d",
                evidence.get("live_strategy_id", "?"),
                fingerprint[:12] or "missing",
                len(tasks),
                CANDIDATE_EVIDENCE_MAX_IN_FLIGHT,
            )
            return None

        task = asyncio.create_task(
            asyncio.to_thread(
                persist_candidate_decision_evidence,
                candidate_evidence_session_factory,
                evidence,
                logger=log,
            ),
            name=(
                "candidate-evidence-"
                f"{evidence.get('live_strategy_id', 'unknown')}-"
                f"{fingerprint[:12] or 'missing'}"
            ),
        )
        tasks.add(task)
        task.add_done_callback(self._candidate_evidence_write_done)
        return None

    def _shadow_execution_ledger(self) -> ShadowExecutionLedger:
        """Return this executor's bounded, observational CrossTrade ledger."""
        ledger = getattr(self, "_execution_shadow_ledger", None)
        if ledger is None:
            ledger = ShadowExecutionLedger()
            self._execution_shadow_ledger = ledger
        return ledger

    async def _send_order_now(
        self,
        strategy: "LiveStrategy",
        signal: dict,
        mode: str = "signal_close",
    ) -> None:
        """V4.1.44 (issue #313): Synchronous broker dispatch.

        This is the body of the legacy execute_signal — broker-call + state
        save + Telegram notify. Factored out so both 'signal_close' (the
        legacy path, called directly from execute_signal) and 'next_bar_open'
        (called from _process_pending_next_bar_entries after the next bar
        prints) hit identical broker-dispatch logic.

        Only one path differs across modes: the V4.1.43 sl_bar_overlap_observed
        observability log is signal_close-only (ISC-13). Under next_bar_open
        the entry-bar is the bar AFTER the signal bar, so the overlap concept
        is undefined for that mode — the log block is gated off.
        """
        # Deferred dispatch still samples Apex intraday telemetry at the broker
        # chokepoint, but telemetry is diagnostic only.  It cannot resize or veto
        # the configured order, and it cannot authorize a source flatten.
        if _is_apex_intraday_eval(strategy):
            self._report_intraday_apex_telemetry(
                strategy, datetime.utcnow(), source=f"dispatch:{mode}"
            )
        # CME maintenance-halt suppression (#644, EPIC #595 P3-D) — session-INDEPENDENT
        # entry gate at the single broker-dispatch chokepoint. SessionConfig.can_enter()
        # already suppresses windowed sessions, but this is the only entry path that ALSO
        # covers (a) the next_bar_open deferred dispatch (fires from
        # _process_pending_next_bar_entries AFTER can_enter passed on the prior bar) and
        # (b) GLOBEX / None-session seats (session=None -> the executor's
        # `if strategy.session and not can_enter()` guard never calls can_enter). Fail-closed:
        # no entry into the daily Globex maintenance halt (no live market -> stale/illiquid
        # fill). Entry-only — exits and session-close flattening use separate paths, so this
        # never blocks a flatten.
        if self._in_cme_maintenance_halt():
            log.info(
                "cme_maintenance_halt_entry_suppressed: strategy_id=%d mode=%s action=%s",
                strategy.id, mode, signal.get("action", "<unknown>"),
            )
            return

        # Product hours also guard deferred and None-session entry dispatch.
        entry_instrument = (
            getattr(strategy, "live_instrument_id", None)
            or getattr(strategy, "instrument_id", None)
        )
        if not grain_can_enter(entry_instrument, datetime.now(_SESSION_ET)):
            log.info(
                "grain_session_entry_suppressed: strategy_id=%d instrument=%s",
                strategy.id, entry_instrument,
            )
            return

        candidate_evidence = signal.pop("_candidate_decision_evidence", None)
        decision_fingerprint: Optional[str] = None
        if candidate_evidence is None:
            log.warning(
                "candidate_decision_evidence_missing_source_frame: strategy_id=%s",
                getattr(strategy, "id", "?"),
            )
        else:
            candidate_fingerprint = candidate_evidence.get("decision_fingerprint")
            if (
                isinstance(candidate_fingerprint, str)
                and len(candidate_fingerprint) == 64
                and all(char in "0123456789abcdef" for char in candidate_fingerprint)
            ):
                decision_fingerprint = candidate_fingerprint
            else:
                log.error(
                    "candidate_decision_evidence_invalid_fingerprint: strategy_id=%s",
                    getattr(strategy, "id", "?"),
                )
            try:
                self._schedule_candidate_evidence_write(candidate_evidence)
            except Exception as exc:
                # Scheduling is observability-only. Even event-loop/task creation
                # failure cannot interfere with a real-money broker dispatch.
                log.error(
                    "candidate_decision_evidence_schedule_failed: strategy_id=%s "
                    "fingerprint=%s error=%s",
                    getattr(strategy, "id", "?"),
                    (decision_fingerprint or "missing")[:12],
                    exc,
                    exc_info=exc,
                )

        action = signal["action"]

        # V4.0.4: Use translated quantity if available (fractional → mini)
        quantity = strategy.live_quantity or int(strategy.contract_size)
        if quantity <= 0:
            log.error(
                "zero_quantity: strategy_id=%d contract_size=%f — skipping",
                strategy.id, strategy.contract_size,
            )
            return
        tp_ticks = int(strategy.parameters.get("tp_ticks", 0))
        sl_ticks = int(strategy.parameters.get("sl_ticks", 0))

        # Resolve instrument for order placement (mini-translated if applicable)
        instrument = strategy.live_instrument_id or strategy.instrument_id

        log.info(
            "executing_signal: strategy_id=%d instrument=%s action=%s quantity=%d tp_ticks=%d sl_ticks=%d reason=%s broker=%s mode=%s",
            strategy.id, instrument, action, quantity, tp_ticks, sl_ticks,
            signal["reason"], self.broker, mode,
        )

        # Capture send-time and entry-price estimate (latest IBKR bar close).
        # IBKR subscribes to the base instrument (e.g., ES.v.0) not the mini.
        sent_time = datetime.now(MT)
        entry_price: Optional[float] = None
        _bars = None  # initialize before try so accessible after the block
        # #1854: set by the overlap check below. When the signal bar already
        # traded through the SL level, the entry still goes out (backtest parity,
        # #313) but WITHOUT bracket legs — NT cannot place a stop on the far side
        # of a market that has already crossed it (2026-09-10 SI 65.27 /
        # NQ 29228.5 rejections). The position is market-flattened on fill
        # instead; see _sl_overlap_flatten_after_fill.
        _sl_overlap_exit = False
        try:
            _bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
            if not _bars.empty:
                entry_price = float(_bars.iloc[-1]["Close"])
        except Exception as _e:
            log.debug("entry_price_estimate_failed: strategy_id=%d err=%s", strategy.id, str(_e))

        # V4.1.43 (modified from V4.1.24): Bar-range SL-proximity OBSERVABILITY only.
        # Previously this guard SKIPPED entries when the signal bar's range had already
        # swept the SL distance, on the heuristic that the next bar would too. That
        # diverged from backtest semantics (engine/src/backtest/vectorized.py:185 —
        # backtest enters at next bar's open and counts immediate-SL-on-entry-bar as
        # a normal SL loss already priced into the strategy's win-rate, PF, max DD).
        # Refusing the trade live made the live strategy a strict subset of backtest
        # and stripped asymmetric-R winners (e.g. ls 97 Turbo Giant YM 5m donchian
        # 35:1 R: 3 valid signals blocked on 2026-05-18; 2 fills in 30 days vs ~66
        # expected). We now log the overlap for audit and let the trade proceed; the
        # bracket OCO order handles the immediate-SL case the same way backtest's
        # exit-on-entry-bar logic does.
        #
        # V4.1.44 (issue #313, ISC-13): This block is signal_close-only. Under
        # next_bar_open the entry bar is the bar AFTER the signal bar — the
        # "overlap" semantic from V4.1.43 ("signal bar's range swept SL") does
        # not apply, because we are NOT entering on the signal bar anymore.
        # Gating prevents a misleading log line that would attribute the
        # overlap to the wrong bar.
        if mode == "signal_close" and sl_ticks > 0 and entry_price is not None and _bars is not None and not _bars.empty:
            _bar_high = float(_bars.iloc[-1]["High"])
            _bar_low  = float(_bars.iloc[-1]["Low"])
            _sl_dist  = sl_ticks * strategy.tick_size
            _overlaps_sl = (
                (action == "Buy"  and _bar_low  <= entry_price - _sl_dist) or
                (action == "Sell" and _bar_high >= entry_price + _sl_dist)
            )
            if _overlaps_sl:
                log.info(
                    "sl_bar_overlap_observed: strategy_id=%d instrument=%s action=%s "
                    "entry=%.4f bar_hi=%.4f bar_lo=%.4f sl_dist=%.4f sl_ticks=%d "
                    "(proceeding — backtest counts these as SL losses)",
                    strategy.id, instrument, action,
                    entry_price, _bar_high, _bar_low, _sl_dist, sl_ticks,
                )
                # #1854: the market has already traded through the SL level, so a
                # bracket stop leg would be rejected by NT ("can't be placed
                # below/above the market") — the seat would sit naked until the
                # #1337 poll (~3s) noticed. Dispatch the entry WITHOUT bracket
                # legs and market-flatten on fill (SL-equivalent exit). The entry
                # still proceeds — #313's skip-on-overlap is NOT restored.
                # (CrossTrade only — the Tradovate fallback keeps its designed
                # bracket and its existing #658/#1337 semantics.)
                _sl_overlap_exit = True
                log.error(
                    "sl_bar_overlap_flatten_planned: strategy_id=%d instrument=%s "
                    "action=%s entry=%.4f sl_ticks=%d broker=%s — dispatching entry "
                    "WITHOUT bracket legs; market-flatten on fill (SL-equivalent, issue #1854)",
                    strategy.id, instrument, action, entry_price, sl_ticks, self.broker,
                )
                # V4.1.43: no return — control falls through to broker dispatch below.

        # V4.1.33 / #599: Firm news-lockout pre-trade gate.
        # Enrolled firm-side admin lockouts can silently reject orders during
        # high-impact news. Suppress BEFORE the broker call when any follower's
        # firm has an active known lockout window. Fail-CLOSED.
        from datetime import timezone as _timezone
        _now_utc = datetime.now(_timezone.utc)
        suppression_event = self._check_firm_news_lockout(strategy, _now_utc)
        if suppression_event is not None:
            log.warning(
                "firm_news_lockout_suppressed strategy_id=%d follower=%s window=%s",
                strategy.id,
                ",".join(strategy.follower_accounts) or "<unknown>",
                suppression_event,
            )
            self._record_news_suppression(
                strategy=strategy,
                now_utc=_now_utc,
                window_event_name=suppression_event,
                instrument=instrument,
                side=action,
            )
            if not hasattr(self, "_suppressed_today"):
                self._suppressed_today = []
            self._suppressed_today.append({
                "strategy_id": strategy.id,
                "strategy_name": strategy.winner_name,
                "instrument": instrument,
                "side": action,
                "window_event_name": suppression_event,
                "ts_utc": _now_utc.isoformat(),
            })
            return

        # #750: CrossTrade order-format for the detect-lag A/B — resolved per seat
        # (None for tradovate; stamped onto the pending dict so the fast-poll
        # telemetry can tag `order_format=`). The limit→atomic FALLBACK is applied
        # HERE (where entry_price lives): "limit" needs a bracket (tp+sl>0) AND a
        # positive reference price; otherwise it degrades to atomic and is tagged
        # honestly (Verifier-Fidelity: tag what actually ran).
        original_entry_price = entry_price
        _order_format_used: Optional[str] = None
        execution_ledger = None
        shadow_intent = None
        # #1854: bracket legs actually DISPATCHED. On an SL-bar overlap the CT
        # entry goes out without TP/SL (NT would reject the doomed stop); DB and
        # audit records keep the DESIGNED tick counts from strategy.parameters.
        # The Tradovate FALLBACK path keeps its designed bracket — the #1854
        # flatten-after-fill + nt_order_events watcher are CrossTrade-specific
        # (NT-addon feeds), so stripping the bracket there would lose protection
        # with no replacement.
        _dispatch_tp_ticks = tp_ticks
        _dispatch_sl_ticks = sl_ticks
        if _sl_overlap_exit and self.broker == "crosstrade":
            _dispatch_tp_ticks = 0
            _dispatch_sl_ticks = 0
        for attempt in range(1, 3):
            _order_format_used = None
            # #1943: do not create an unresolved-entry quarantine for a row that
            # is already disabled or ineligible.  The shared DB function is
            # re-read again immediately before the broker call below because a
            # disable/revoke may race this preparation work.
            if self._entry_authorization_required(strategy):
                entry_allowed, authorization_revision = self._entry_eligibility_snapshot(
                    strategy.id, strategy.configuration_fingerprint
                )
            else:
                entry_allowed, authorization_revision = True, getattr(strategy, "authorization_revision", 0)
            if not entry_allowed:
                log.warning(
                    "entry_dispatch_suppressed: strategy_id=%d reason=authorization_gate",
                    strategy.id,
                )
                return
            expected_revision = getattr(strategy, "authorization_revision", 0)
            if authorization_revision != expected_revision:
                log.warning(
                    "entry_dispatch_suppressed: strategy_id=%d "
                    "reason=authorization_revision_changed loaded=%s current=%s",
                    strategy.id, expected_revision, authorization_revision,
                )
                return
            if authorization_revision is not None:
                strategy.authorization_revision = authorization_revision
            if self.broker == "crosstrade":
                # Persist the entry gate BEFORE the fire-and-forget webhook.
                # A process crash after an accepted send must restart into a
                # quarantined seat rather than treat the broker outcome as flat.
                if not await asyncio.to_thread(self._quarantine_unconfirmed_entry, strategy, instrument, 0):
                    log.critical(
                        "ct_entry_dispatch_blocked_unpersisted_gate: strategy_id=%d instrument=%s",
                        strategy.id, instrument,
                    )
                    return
                _order_format_used = self._resolve_crosstrade_order_format(strategy)
                if _order_format_used == "limit" and not self._crosstrade_limit_eligible(
                    _dispatch_tp_ticks, _dispatch_sl_ticks, entry_price, getattr(strategy, "tick_size", None),
                ):
                    _order_format_used = "atomic"

                # #1660 Phase 1 shadow-only evidence. This schedules a bounded
                # writer immediately before normal ENTRY dispatch, but never awaits
                # it or treats it as durable-before-send. The Phase 0 FK anchors the
                # actual DB insert to existing post-dispatch live_orders persistence.
                if shadow_intent is None:
                    try:
                        execution_ledger = self._shadow_execution_ledger()
                        shadow_intent = execution_ledger.begin_intent(
                            source_account=str(getattr(strategy, "broker_account_name", "") or ""),
                            canonical_contract=instrument,
                            requested_action=action,
                            requested_quantity=quantity,
                        )
                        # #1659 uses this immutable local ID to join settled
                        # source/follower observations without claiming it is a
                        # NinjaTrader-native order identifier.
                        strategy.current_execution_intent_id = str(shadow_intent.id)
                    except Exception as exc:
                        log.warning(
                            "execution_ledger_intent_schedule_isolated: strategy_id=%s error=%s",
                            getattr(strategy, "id", "?"), type(exc).__name__,
                        )

                # #1943: final fail-closed check at the order-dispatch boundary.
                # Existing-position management uses separate close paths and
                # never reaches this entry-only gate.
                if self._entry_authorization_required(strategy):
                    entry_allowed, authorization_revision = self._entry_eligibility_snapshot(
                        strategy.id, strategy.configuration_fingerprint
                    )
                else:
                    entry_allowed, authorization_revision = True, getattr(strategy, "authorization_revision", 0)
                if not entry_allowed:
                    log.warning(
                        "entry_dispatch_suppressed: strategy_id=%d reason=authorization_changed",
                        strategy.id,
                    )
                    return
                if authorization_revision != getattr(strategy, "authorization_revision", 0):
                    log.warning(
                        "entry_dispatch_suppressed: strategy_id=%d "
                        "reason=authorization_revision_changed_at_dispatch loaded=%s current=%s",
                        strategy.id, getattr(strategy, "authorization_revision", 0),
                        authorization_revision,
                    )
                    return

                try:
                    result = await self._execute_crosstrade(
                        strategy, action, quantity, _dispatch_tp_ticks, _dispatch_sl_ticks, instrument,
                        entry_price=entry_price, order_format=_order_format_used,
                    )
                except Exception as exc:
                    if execution_ledger is not None and shadow_intent is not None:
                        execution_ledger.record_transport(
                            shadow_intent, outcome="Exception", error=exc
                        )
                        execution_ledger.resolve_live_order(shadow_intent, None)
                    raise
                if execution_ledger is not None and shadow_intent is not None:
                    execution_ledger.record_transport(
                        shadow_intent,
                        outcome=getattr(result, "status", "Unknown"),
                        error=getattr(result, "error", None),
                    )
            else:
                # #1943: the fallback broker has the same fresh entry gate as
                # CrossTrade.  Exit/position-management methods do not call
                # this entry dispatch loop.
                if self._entry_authorization_required(strategy):
                    entry_allowed, authorization_revision = self._entry_eligibility_snapshot(
                        strategy.id, strategy.configuration_fingerprint
                    )
                else:
                    entry_allowed, authorization_revision = True, getattr(strategy, "authorization_revision", 0)
                if not entry_allowed:
                    log.warning(
                        "entry_dispatch_suppressed: strategy_id=%d reason=authorization_changed",
                        strategy.id,
                    )
                    return
                if authorization_revision != getattr(strategy, "authorization_revision", 0):
                    log.warning(
                        "entry_dispatch_suppressed: strategy_id=%d "
                        "reason=authorization_revision_changed_at_dispatch loaded=%s current=%s",
                        strategy.id, getattr(strategy, "authorization_revision", 0),
                        authorization_revision,
                    )
                    return
                result = await self._execute_tradovate(strategy, action, quantity, _dispatch_tp_ticks, _dispatch_sl_ticks)

            if getattr(result, "status", "") != "Rejected":
                break

            err = getattr(result, "error", "") or ""
            if not (
                attempt == 1
                and self.broker == "crosstrade"
                and _is_transient_quote_error(err)
                and not _is_stop_through_market_error(err)
            ):
                break

            # #1307: this error is emitted during CrossTrade/NT front-month lookup,
            # before an order reaches the exchange, so retrying cannot double-submit
            # a partially accepted bracket. Asynchronous NT rejections bypass this
            # synchronous path (#658); reconciliation remains their backstop.
            await asyncio.sleep(_TRANSIENT_QUOTE_RETRY_DELAY_S)
            fresh_price: Optional[float] = None
            try:
                _fresh_bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                if not _fresh_bars.empty:
                    fresh_price = float(_fresh_bars.iloc[-1]["Close"])
            except Exception as _e:
                log.debug("entry_price_estimate_failed: strategy_id=%d err=%s", strategy.id, str(_e))

            elapsed = (datetime.now(MT) - sent_time).total_seconds()
            refusal_action: Optional[str] = None
            refusal_reason: Optional[str] = None
            if not _transient_retry_within_age(elapsed):
                refusal_action = "refused_stale"
                refusal_reason = "stale_signal"
            elif fresh_price is None:
                refusal_action = "refused_price_unavailable"
                refusal_reason = "price_unavailable"
            elif not _transient_retry_price_guard_ok(
                original_entry_price, fresh_price, sl_ticks, getattr(strategy, "tick_size", None),
            ):
                refusal_action = "refused_price_moved"
                refusal_reason = "price_moved"

            if refusal_action is not None:
                log.warning(
                    "transient_quote_retry_refused: strategy_id=%d instrument=%s "
                    "reason=%s elapsed_s=%.2f orig_price=%s fresh_price=%s error=%s",
                    strategy.id, instrument, refusal_reason, elapsed, original_entry_price,
                    fresh_price, err,
                )
                self._record_rejection_event(
                    event_type="entry_rejection_retry",
                    strategy_id=strategy.id,
                    instrument=instrument,
                    reason=err,
                    action_taken=refusal_action,
                )
                break

            retry_order_db_id = None
            try:
                # Preserve the rejected pre-placement attempt in the audit trail.
                retry_order_db_id = self._record_order(
                    strategy,
                    signal,
                    result,
                    entry_timing_mode=mode,
                    decision_fingerprint=decision_fingerprint,
                )
            except Exception as e:
                log.error("record_order_failed: strategy_id=%d error=%s", strategy.id, str(e))
            finally:
                if execution_ledger is not None and shadow_intent is not None:
                    execution_ledger.resolve_live_order(shadow_intent, retry_order_db_id)
            self._record_rejection_event(
                event_type="entry_rejection_retry",
                strategy_id=strategy.id,
                instrument=instrument,
                reason=err,
                action_taken="retry_attempted",
            )
            log.warning(
                "transient_quote_retry: strategy_id=%d instrument=%s attempt=%d "
                "elapsed_s=%.2f orig_price=%s fresh_price=%s error=%s",
                strategy.id, instrument, attempt + 1, elapsed, original_entry_price,
                fresh_price, err,
            )
            # Rebuild a marketable limit bracket from the post-delay quote.
            entry_price = fresh_price

        # A synchronous rejection is terminal at the broker, so it releases the
        # pre-dispatch outcome gate. Unknown and successful acknowledgements remain
        # quarantined until actual fill evidence resolves them.
        if self.broker == "crosstrade" and getattr(result, "status", "") == "Rejected":
            self._clear_orphan_state(strategy)

        # Check for rejection
        if getattr(result, "status", "") == "Rejected":
            instrument = strategy.live_instrument_id or strategy.instrument_id
            log.error(
                "order_rejected: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, getattr(result, "error", "unknown"),
            )
            # Count rejections toward failure pause BEFORE _record_order
            # (which can throw on DB errors, preventing the counter from incrementing)
            import time as _time
            count = self._consecutive_failures.get(strategy.id, 0) + 1
            self._consecutive_failures[strategy.id] = count
            if count >= 3:
                pause_until = _time.time() + 1800  # 30 min pause
                self._failure_pause_until[strategy.id] = pause_until
                # V4.1.2: Set gradual recovery — 60s extra cooldown after pause expires
                self._failure_recovery_until[strategy.id] = pause_until + 60
                log.warning(
                    "failure_pause_activated: strategy_id=%d instrument=%s failures=%d paused_until=%s",
                    strategy.id, instrument, count, datetime.utcfromtimestamp(pause_until).strftime("%H:%M:%S"),
                )
            # V4.1.18 (issue #102): Alert on first rejection (was: 10+).
            # Silent NT rejections are the highest-risk failure mode — immediate
            # alert is required regardless of daily count.
            today = datetime.now(ET).date()
            if self._daily_rejection_date != today:
                self._daily_rejections = {}
                self._daily_rejection_date = today
            daily_count = self._daily_rejections.get(strategy.id, 0) + 1
            self._daily_rejections[strategy.id] = daily_count
            if daily_count == 1:
                asyncio.ensure_future(self._notify_rejection_alert(strategy, instrument, daily_count))
            # Issue #658: stop-through-market SL rejection → immediate emergency flatten.
            # CrossTrade sends entry+TP+SL as one bracket webhook. NT fills the
            # market entry first, then attaches the stop — if the market moved
            # through the stop price during the ~3.5s round-trip, NT rejects the
            # SL leg and the position sits naked. Fire an async flatten task now
            # rather than waiting ~60s for the reconcile orphan detector to catch it.
            #
            # Scope: detects synchronous rejections only. If CrossTrade returns
            # status="Sent" but NT rejects the SL leg asynchronously, this path
            # does not fire — #1854's async watcher (nt_order_events) plus the
            # #1337 naked poll are the fallbacks for that case.
            #
            # Note: _consecutive_failures was already incremented above, so 3
            # consecutive stop-throughs trigger the 30-min pause even if the
            # emergency flatten succeeds. This is intentional (fast market → pause),
            # but the strategy remains paused for 30 min post-flatten.
            if self.broker == "crosstrade" and _is_stop_through_market_error(
                getattr(result, "error", "") or ""
            ):
                # Use create_task + strong-ref set so the task is not GC'd
                # mid-execution (asyncio GC footgun: unreferenced tasks can
                # be collected before they complete). The done-callback
                # removes the task from the set once it finishes.
                _task = asyncio.create_task(
                    self._sl_reject_emergency_flatten(
                        strategy, instrument, getattr(result, "error", "") or ""
                    )
                )
                self._sl_reject_tasks.add(_task)
                _task.add_done_callback(self._sl_reject_tasks.discard)
            rejected_order_db_id = None
            try:
                # v5.2.3 / issue #320: pass the entry_timing_mode the order was
                # dispatched under (the parameter `mode`), NOT the current live
                # value on `strategy`. The latter is mutable and would defeat
                # the whole point of the per-fill snapshot.
                rejected_order_db_id = self._record_order(
                    strategy,
                    signal,
                    result,
                    entry_timing_mode=mode,
                    decision_fingerprint=decision_fingerprint,
                )
            except Exception as e:
                log.error("record_order_failed: strategy_id=%d error=%s", strategy.id, str(e))
            finally:
                if execution_ledger is not None and shadow_intent is not None:
                    execution_ledger.resolve_live_order(shadow_intent, rejected_order_db_id)
            return

        # #1379: a webhook TIMEOUT is an UNKNOWN outcome, not a rejection. The order
        # may have reached the broker and filled (2026-07-31: it did — 10s before the
        # 15s timeout expired). Treating it as Rejected skipped pending-order
        # registration entirely, so no fill poll ran, no live_positions row was
        # created, and a funded Apex account held an unmanaged NQ short for 8 minutes.
        # We do NOT retry (blind resend = double-fill risk). We fall through into the
        # normal pending-order path so the existing fast-poll / 60s CT recheck /
        # nt_executions recovery ladder can adopt a real fill with its broker price
        # and bracket capture. An unresolved outcome stays quarantined; eventual-
        # consistency reads never declare the broker entry impossible.
        outcome_unknown = getattr(result, "status", "") == "Unknown"
        if outcome_unknown:
            log.critical(
                "order_outcome_unknown: strategy_id=%d instrument=%s error=%s — "
                "NOT a rejection; registering pending order for fill reconciliation "
                "(no resend)",
                strategy.id, strategy.live_instrument_id or strategy.instrument_id,
                getattr(result, "error", "") or "webhook_timeout",
            )
            self._record_rejection_event(
                event_type="entry_outcome_unknown",
                strategy_id=strategy.id,
                instrument=strategy.live_instrument_id or strategy.instrument_id,
                reason=getattr(result, "error", "") or "webhook_timeout",
                action_taken="pending_reconcile",
            )

        # A CrossTrade webhook acknowledgement is not a fill confirmation. Persist
        # dispatch metadata now, but leave current_position flat until the fill
        # reconciler creates the live_positions row from broker evidence.
        strategy.last_signal_time = datetime.utcnow()
        strategy.last_trade_date = datetime.now(ET).date()

        # V4.1.9: Increment daily entry counter.
        strategy.entries_today += 1
        self._save_strategy_state(strategy)

        # Record order in live_orders table.
        # v5.2.3 / issue #320: pass the entry_timing_mode the order was
        # dispatched under (the parameter `mode`), NOT the current live value
        # on `strategy`. The latter is mutable and would defeat the per-fill
        # snapshot the A/B report depends on.
        try:
            order_db_id = self._record_order(
                strategy,
                signal,
                result,
                entry_timing_mode=mode,
                decision_fingerprint=decision_fingerprint,
            )
        except Exception:
            if execution_ledger is not None and shadow_intent is not None:
                execution_ledger.resolve_live_order(shadow_intent, None)
            raise
        if execution_ledger is not None and shadow_intent is not None:
            execution_ledger.resolve_live_order(shadow_intent, order_db_id)

        # Track pending order for fill checking
        order_id = getattr(result, "order_id", 0) or getattr(result, "entry_order_id", 0)
        # #1379: for an UNKNOWN (timed-out) send the fill may have landed up to
        # `timeout` seconds BEFORE we got control back. `placed_at` seeds the
        # forward-only nt_executions lookup, so stamping it "now" would put the real
        # fill BEFORE the window and the reconciler would never see it. Use the actual
        # pre-send timestamp instead.
        _placed_at = datetime.utcnow()
        if outcome_unknown and sent_time is not None:
            try:
                _st = sent_time
                _placed_at = (
                    _st.astimezone(timezone.utc).replace(tzinfo=None)
                    if _st.tzinfo is not None else _st
                )
            except Exception:  # noqa: BLE001 — never let a tz edge break dispatch
                _placed_at = datetime.utcnow()
        if order_db_id:
            self._pending_orders.append({
                "order_db_id": order_db_id,
                "tradovate_order_id": order_id,  # 0 for CrossTrade webhook
                "strategy": strategy,
                "action": action,
                "quantity": quantity,
                "_unconfirmed_entry_quarantined": self.broker == "crosstrade",
                "placed_at": _placed_at,
                "broker": self.broker,
                "instrument": instrument,
                # #750: order-format for the detect-lag A/B (atomic|limit for
                # CrossTrade; None for tradovate/legacy). Read by _fast_poll_after_send.
                "order_format": _order_format_used,
            })
            # #1854 review round-3 MED: `_placed_at` is the post-ack clock — a
            # reject/fill that NT stamped BETWEEN the actual send and the CT
            # acknowledgement (the ~3.5s blocking webhook) would be INVISIBLE
            # to the forward-only matchers. Seed the #1854 safety tasks from
            # the PRE-SEND timestamp instead (same normalization as #1379).
            _since_ts = _placed_at
            if not outcome_unknown and sent_time is not None:
                try:
                    _st = sent_time
                    _since_ts = (
                        _st.astimezone(timezone.utc).replace(tzinfo=None)
                        if _st.tzinfo is not None else _st
                    )
                except Exception:  # noqa: BLE001 — tz edge must not break dispatch
                    _since_ts = _placed_at
            # #2020: CrossTrade's Sent acknowledgement does not include the
            # follower's NT result. Watch the authoritative local NT feed and
            # durably halt the exact source/follower/contract route on a copied
            # entry rejection. This is independent of the #1659 shadow flag.
            _copy_followers = getattr(strategy, "follower_accounts", None)
            if self.broker == "crosstrade" and isinstance(_copy_followers, (list, tuple)):
                for _follower in _copy_followers:
                    if not isinstance(_follower, str) or not _follower.strip():
                        continue
                    _reject_task = asyncio.create_task(self._watch_async_copy_entry_reject(
                        strategy, instrument, action, _since_ts, str(order_db_id), _follower,
                    ))
                    self._copy_entry_reject_watchers.add(_reject_task)
                    _reject_task.add_done_callback(self._copy_entry_reject_watchers.discard)
            # V4.1.15: Post-send fast poll for CrossTrade to catch tight-SL trades
            # that open and close inside one regular (5s) poll cycle. Addresses
            # 2026-04-21 s54 Tradeify-1 miss where trade opened at T and SL'd at
            # T+5, leaving Ralph with no record of the fill.
            if self.broker == "crosstrade":
                asyncio.create_task(self._fast_poll_after_send(self._pending_orders[-1]))
                if _sl_overlap_exit:
                    # #1854 Fix 1: the entry went out WITHOUT a bracket (doomed
                    # stop suppressed). Flatten the position as soon as the fill
                    # lands — SL-equivalent exit, not a naked-bracket incident.
                    self._sl_overlap_flatten_pending.add(strategy.id)
                    _overlap_task = asyncio.create_task(
                        self._sl_overlap_flatten_after_fill(
                            strategy, instrument, action, _since_ts,
                        )
                    )
                    self._sl_overlap_tasks.add(_overlap_task)
                    _overlap_task.add_done_callback(self._sl_overlap_tasks.discard)
                elif _dispatch_tp_ticks > 0 and _dispatch_sl_ticks > 0:
                    # #1854 Fix 2: CT acknowledged the bracket as Sent, but NT
                    # can still reject the SL leg asynchronously (stop-through-
                    # market). Watch the #752 nt_order_events feed for the
                    # rejection and fire the #658 flatten immediately instead of
                    # waiting for the #1337 REST poll (~3s) to notice a missing
                    # Working STOP. Bounded window; #1337 + reconcile backstop.
                    _watcher_task = asyncio.create_task(
                        self._watch_async_sl_reject(
                            strategy, instrument, action, _since_ts,
                        )
                    )
                    self._async_sl_reject_watchers.add(_watcher_task)
                    _watcher_task.add_done_callback(self._async_sl_reject_watchers.discard)
        elif self.broker == "crosstrade":
            # A successful webhook with no durable live_orders row cannot be
            # reconciled after a restart. Quarantine immediately rather than
            # accepting another signal against an entry Ralph cannot prove absent.
            log.critical(
                "ct_entry_untracked_order_quarantined: strategy_id=%d instrument=%s "
                "— live_orders persistence failed after webhook acknowledgement",
                strategy.id, instrument,
            )
            self._quarantine_unconfirmed_entry(strategy, instrument, 0)

        # Send Telegram notification
        order_status = getattr(result, "status", "Unknown")
        # #1854 review round-3 LOW: report the ticks actually DISPATCHED — on an
        # overlap send no bracket exists, so the operator must not be told one
        # does (designed ticks stay in live_orders/live_positions for audit).
        await self._notify_trade(
            strategy, signal, quantity, _dispatch_tp_ticks, _dispatch_sl_ticks, order_status,
            sent_time=sent_time, entry_price=entry_price,
        )

    def _check_firm_news_lockout(
        self, strategy: "LiveStrategy", now_utc: datetime,
    ) -> Optional[str]:
        """V4.1.33 / #599: Pre-trade per-firm news-lockout gate.

        Returns "firm:event_name" if the trade should be suppressed because
        a follower firm has an active configured news-lockout window. The
        first matching follower firm wins. Otherwise returns None and the
        caller proceeds to the broker.

        Anti-criteria:
          - Never suppress when there is no real-money follower.
          - Never suppress a firm with no registered calendar windows.

        Naive datetimes are treated as UTC for caller convenience; the
        underlying calendar requires tz-aware UTC for the comparison.

        Fail-CLOSED contract: any unexpected exception inside the gate
        (calendar import failure, tz library oddity, follower_firms parse
        error) returns the sentinel string ``"unknown_calendar_error"`` so
        the caller suppresses the trade rather than placing it. The gate is
        unit-tested for the happy path; this guard is the production backstop
        for paths the tests can't anticipate.
        """
        if not strategy.follower_firms:
            return None

        try:
            from src.core.firm_news_calendar import (
                get_active_window,
                news_enforced_firms,
            )

            # Restrict the gate to firms actually enrolled in the news calendar.
            # A strategy with no news-enforced follower (e.g. apex-only) is never
            # suppressed AND never reaches get_active_window — preserving the
            # prior design's guarantee that a calendar fault cannot block firms
            # that have no news policy (issue #599 review: blast-radius fix).
            enforced = set(news_enforced_firms())
            relevant = [f for f in strategy.follower_firms if f in enforced]
            if not relevant:
                return None

            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=ZoneInfo("UTC"))
            for firm in relevant:
                window = get_active_window(firm, now_utc)
                if window is not None:
                    return f"{firm}:{window.event_name}"
            return None
        except Exception as e:
            # Fail-CLOSED, but scope the blast radius: only suppress when a
            # KNOWN news-enforced firm is a follower. If the calendar registry
            # itself could not load we cannot read news_enforced_firms(), so we
            # consult the module-level backstop mirror of
            # firm_news_calendar._NEWS_ENFORCED_FIRMS (except-path only; the happy
            # path uses the live registry above). This keeps an
            # apex/tradeify/mffu/lucid-only strategy trading on a calendar fault
            # instead of being suppressed by an unrelated error.
            log.error(
                "firm_news_lockout_gate_internal_error strategy_id=%d err=%s",
                getattr(strategy, "id", -1), repr(e), exc_info=True,
            )
            if any(f in _KNOWN_NEWS_ENFORCED_FIRMS for f in strategy.follower_firms):
                return "unknown_calendar_error"
            return None

    def _resolve_bulenox_followers(self, strategy: "LiveStrategy") -> list[str]:
        """Return the actual Bulenox follower account_name(s) for `strategy`.

        Runs only on the suppression branch — not the hot path. Failures
        are logged and we fall back to all known follower_accounts so the
        suppression record never goes missing.
        """
        from sqlalchemy import text

        try:
            with get_db() as db:
                rows = db.execute(
                    text(
                        """
                        SELECT pfa.account_name
                          FROM prop_farm_accounts pfa
                         WHERE pfa.sim_account_id = :sid
                           AND pfa.firm = 'bulenox'
                           AND pfa.account_name IS NOT NULL
                           AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                           )
                        """
                    ),
                    {"sid": strategy.sim_account_id},
                ).fetchall()
                return [r[0] for r in rows]
        except Exception as e:
            log.error(
                "resolve_bulenox_followers_failed: strategy_id=%d err=%s",
                strategy.id, str(e), exc_info=True,
            )
            # Fail-soft: callers still log the suppression even if DB hiccups.
            return list(strategy.follower_accounts)

    def _record_news_suppression(
        self,
        strategy: "LiveStrategy",
        now_utc: datetime,
        window_event_name: str,
        instrument: str,
        side: str,
    ) -> None:
        """Append a JSONL record to engine/data/news_suppressions/YYYYMMDD.jsonl.

        Idempotent file open: directory created on first write; missing dir
        is not an error path. Failures are LOGGED, never raised — a missing
        report line must not block live execution.
        """
        import json
        from pathlib import Path

        try:
            engine_root = Path(__file__).resolve().parents[2]
            out_dir = engine_root / "data" / "news_suppressions"
            out_dir.mkdir(parents=True, exist_ok=True)
            fname = out_dir / f"{now_utc.strftime('%Y%m%d')}.jsonl"

            bulenox_followers = self._resolve_bulenox_followers(strategy)
            # If the DB query returned nothing (e.g. transient failure), still
            # write at least one record using the generic follower_accounts list,
            # so the daily report is not silent.
            followers_to_log = (
                bulenox_followers
                if bulenox_followers
                else (strategy.follower_accounts or [None])
            )
            for follower in followers_to_log:
                record = {
                    "timestamp": now_utc.isoformat(),
                    "strategy_id": strategy.id,
                    "strategy_name": strategy.winner_name or "",
                    "follower_account": follower,
                    "instrument": instrument,
                    "side": side,
                    "window_event_name": window_event_name,
                    "sim_master_account": strategy.broker_account_name,
                }
                with open(fname, "a") as f:
                    f.write(json.dumps(record) + "\n")
                    f.flush()
                    try:
                        import os as _os
                        _os.fsync(f.fileno())
                    except OSError:
                        # fsync failure is non-fatal — the write+flush
                        # already pushed the line to the page cache.
                        pass
        except Exception as e:
            log.error(
                "news_suppression_record_failed: strategy_id=%d err=%s",
                strategy.id, str(e), exc_info=True,
            )

    async def _notify_trade(
        self,
        strategy: LiveStrategy,
        signal: dict,
        quantity: int,
        tp_ticks: int,
        sl_ticks: int,
        order_status: str,
        sent_time: Optional[datetime] = None,
        entry_price: Optional[float] = None,
    ) -> None:
        """Send a Telegram notification about an executed trade when opted in.

        Issue #800: ``digest`` (the default) and ``off`` preserve the order,
        position, and journal records produced before this call but do not page.
        Only ``realtime`` retains the legacy per-entry Telegram message.
        """
        from src.config import get_settings

        settings = get_settings()
        notify_mode = settings.ralph_trade_notify
        if notify_mode != "realtime":
            log.info(
                "trade_notification_deferred: strategy_id=%d mode=%s order_status=%s",
                strategy.id, notify_mode, order_status,
            )
            record_fire(
                "trade", str(strategy.id), severity=SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        # V4.1.40 (issue #239): Suppress entries for forward-testing rows.
        # DB record/order pipeline above this call is unaffected.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=trade_entry strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "trade", str(strategy.id), severity=SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "trade", str(strategy.id), severity=SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        instrument = strategy.live_instrument_id or strategy.instrument_id
        action = signal["action"]
        emoji = "\U0001f7e2" if action == "Buy" else "\U0001f534"

        # Strategy-type display name (e.g., "Donchian Breakout")
        type_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        # Per-winner display name (e.g., "Alpha Monk"); fall back to type name
        winner_display = strategy.winner_name or type_name
        account = strategy.broker_account_name or f"account-{strategy.sim_account_id}"

        # Sent time in Mountain Time ("MST" label per user preference)
        _st = sent_time if sent_time is not None else datetime.now(MT)
        if _st.tzinfo is None:
            _st = _st.replace(tzinfo=MT)
        else:
            _st = _st.astimezone(MT)
        sent_str = _st.strftime("%H:%M")

        # Entry price estimate (latest IBKR bar close at submit time)
        if entry_price is not None:
            # Decimals based on tick_size: 0.01 -> 2, 0.1 -> 1, 1.0 -> 0
            import math
            try:
                decimals = max(0, -int(math.floor(math.log10(strategy.tick_size))))
            except Exception:
                decimals = 2
            entry_str = f"{entry_price:.{decimals}f}"
        else:
            entry_str = "n/a"

        msg = (
            f"{emoji} <b>Ralph Trade Executed</b>\n\n"
            f"<b>{action} {quantity}x {instrument}</b>\n"
            f"Account: {account}\n"
            f"Strategy: {winner_display} (id={strategy.id})\n"
            f"Type: {type_name}\n"
            f"Sent Time: {sent_str} (MST)\n"
            f"Entry Price: {entry_str}\n"
            f"TP: {tp_ticks} ticks | SL: {sl_ticks} ticks"
        )

        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx

            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_notify_failed: %s", str(e))
        record_fire(
            "trade", str(strategy.id), severity=SEVERITY_INFO, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_rejection_alert(self, strategy: LiveStrategy, instrument: str, count: int) -> None:
        """V4.1.18 (issue #102): Telegram alert on first entry-order rejection per day."""
        # V4.1.40 (issue #239): Suppress rejections on forward-testing rows.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=rejection strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            # Still record the audit event below — drop only the Telegram emit.
            self._record_rejection_event(
                event_type="entry_rejection",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                instrument=instrument,
                reason=f"daily_rejection_count={count}",
                action_taken="alert_skipped_forward_test",
            )
            record_fire(
                "rejection", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "rejection", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        msg = (
            "\u26a0\ufe0f <b>Ralph Order Rejected</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Instrument: {instrument}\n"
            f"Rejections today: {count}\n"
            f"Check NinjaTrader \u2014 may be silent downstream rejection"
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_rejection_alert_failed: %s", str(e))
        record_fire(
            "rejection", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        # V4.1.28 (issue #102): persist for audit
        self._record_rejection_event(
            event_type="entry_rejection",
            strategy_id=strategy.id,
            sim_account=strategy.broker_account_name,
            instrument=instrument,
            reason=f"daily_rejection_count={count}",
        )

    async def _sl_reject_emergency_flatten(
        self, strategy: LiveStrategy, instrument: str, error_msg: str,
    ) -> None:
        """Issue #658: emergency flatten after a stop-through-market SL rejection.

        Runs in its own asyncio task via ensure_future — never blocks the caller.
        The entry leg filled but the SL stop was rejected (stop landed on the wrong
        side of market during the ~3.5s round-trip). Calls _flatten_with_verify to
        close the naked position immediately rather than waiting for the reconcile
        loop (~60s) to catch it as an orphan.
        """
        ok = False
        # Guard concurrent reconcile/session-sweep flattens on the same strategy
        # (matches _flatten_with_verify call sites at lines 4160, 8269, 8359).
        self._flatten_pending.add(strategy.id)
        try:
            # #1854: attribute the exit as an SL-equivalent remediation, NOT the
            # generic naked-bracket class. First-writer-wins: if the #1337 poll
            # already stamped naked_bracket_remediation this is a logged no-op.
            # Best-effort — the position row may not exist yet (fill not booked).
            self._stamp_position_close_reason(strategy, _CLOSE_REASON_SL_REJECT)
            log.error(
                "sl_reject_flatten_triggered: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, error_msg,
            )
            ok = await self._flatten_with_verify(strategy, instrument)
            # Re-stamp: the live_positions row may only have been created while
            # the flatten ran (first-writer-wins keeps the earliest stamp; this
            # catches the late-row race on the sync-reject path).
            self._stamp_position_close_reason(strategy, _CLOSE_REASON_SL_REJECT)
            if ok:
                log.error(
                    "sl_reject_flatten_success: strategy_id=%d instrument=%s",
                    strategy.id, instrument,
                )
            else:
                log.error(
                    "sl_reject_flatten_failed: strategy_id=%d instrument=%s"
                    " — paging naked-bracket remediation (fail-safe)",
                    strategy.id, instrument,
                )
                # #1854 review round-3 MED: this method is now the PRIMARY
                # handler for post-Sent NT stop rejections (the async watcher
                # funnels here) — a failed flatten is a naked seat Ralph may
                # believe is protected. Page + re-attempt via the #575 path
                # instead of logs-and-hopes for the ~60s reconcile.
                self._handle_naked_bracket(
                    strategy, instrument,
                    reason="sl_reject_flatten failed — protective stop was rejected and the emergency flatten could not verify flat (#1854)",
                    confirmed_naked=True,
                )
        except Exception as e:
            log.error(
                "sl_reject_flatten_exception: strategy_id=%d instrument=%s error=%s "
                "— paging naked-bracket remediation (fail-safe)",
                strategy.id, instrument, str(e),
            )
            # #1854 review round-4: same contract as the ok=False branch — this
            # method is the primary post-Sent reject handler, so a raised
            # flatten must page, not logs-and-hopes for the reconcile loop.
            try:
                self._handle_naked_bracket(
                    strategy, instrument,
                    reason=f"sl_reject_flatten raised: {e} — protective stop was rejected and the emergency flatten crashed (#1854)",
                    confirmed_naked=True,
                )
            except Exception:  # noqa: BLE001 — scheduling must never mask the log
                pass
        finally:
            self._flatten_pending.discard(strategy.id)

        self._schedule_follower_reconcile_after_master_flatten(
            strategy, instrument, "sl_reject",
        )

        # Telegram notify is outside the flatten try/except so a notify failure
        # cannot mask the flatten outcome in the journal.
        try:
            await self._notify_sl_reject_flatten(strategy, instrument, error_msg, ok)
        except Exception as e:
            log.warning(
                "sl_reject_flatten_notify_failed: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )

    async def _notify_sl_reject_flatten(
        self,
        strategy: LiveStrategy,
        instrument: str,
        error_msg: str,
        flatten_ok: bool,
    ) -> None:
        """Issue #658: Telegram alert for stop-through-market SL rejection + emergency flatten."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=sl_reject_flatten strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "sl_reject_flatten", str(strategy.id), severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "sl_reject_flatten", str(strategy.id), severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        status_label = "SENT (verify in NT)" if flatten_ok else "FAILED — manual flatten required"
        msg = (
            "\U0001f6a8 <b>Ralph SL Rejected → Emergency Flatten</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Instrument: {instrument}\n"
            f"Account: {strategy.broker_account_name}\n"
            f"NT error: {error_msg}\n"
            f"Emergency flatten: <b>{status_label}</b>\n\n"
            "Entry filled but SL leg rejected (stop-through-market). "
            "Verify position is flat in NinjaTrader."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_sl_reject_flatten_alert_failed: %s", str(e))
        record_fire(
            "sl_reject_flatten", str(strategy.id), severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _sl_overlap_flatten_after_fill(
        self,
        strategy: LiveStrategy,
        instrument: str,
        action: str,
        since_ts: datetime,
    ) -> None:
        """#1854 Fix 1: market-flatten an SL-overlap entry once its fill lands.

        The entry was dispatched WITHOUT bracket legs because the signal bar had
        already traded through the SL level — NT would reject the stop leg
        ("can't be placed below/above the market"), leaving the seat naked until
        the #1337 poll noticed. Backtest prices this trade as an SL loss, so the
        faithful live counterpart is: take the entry, exit immediately at market
        (SL-equivalent), and stamp ``live_positions.close_reason`` with
        ``sl_overlap_flatten`` so the post-market audit never classifies it as a
        naked-bracket incident.

        Fill detection uses the ROOT-MATCHED variant of the #654 fast-poll
        primitive (split_part root equality over nt_executions — 200ms-class
        local DB reads, zero CT REST budget, and an SIL fill can never trigger
        an SI seat's flatten). ``since_ts`` is the PRE-SEND clock so a fill NT
        stamped during the blocking webhook window is still visible. On timeout
        the CT REST position is checked once (raise_on_degraded — a degraded
        read pages, never reads as flat): a real position flattens, a genuinely
        unfilled entry exits silently (the pre-dispatch quarantine gate owns
        that case).
        """
        base_symbol = instrument.replace(".v.0", "")
        account = strategy.broker_account_name
        deadline_s = _SL_OVERLAP_FILL_WAIT_S
        waited_s = 0.0
        filled_price = 0.0
        booked = False
        try:
            # Loop shape (review round 2): LOOKUP FIRST, then sleep — a fill
            # already in nt_executions flattens on the first tick, not +250ms.
            while waited_s < deadline_s:
                if strategy.id not in self._sl_overlap_flatten_pending:
                    return  # superseded by another flatten owner
                # #1854 review HARDEN-3: the fill may already be BOOKED by the
                # fast-poll CT-REST fallback (Path 2) while the nt_executions
                # webhook is lagged — an nt_executions-only wait would leave the
                # (unbracketed!) booked position naked for the full window. A
                # booked row means the fill is known: flatten NOW.
                if getattr(strategy, "current_position", 0) != 0:
                    booked = True
                    break
                filled_price = await asyncio.to_thread(
                    self._lookup_broker_fill_price_since_root,
                    account, base_symbol, action, since_ts,
                )
                if filled_price > 0:
                    break
                await asyncio.sleep(_SL_OVERLAP_POLL_INTERVAL_S)
                waited_s += _SL_OVERLAP_POLL_INTERVAL_S
            if filled_price <= 0 and not booked:
                # #1854 review round-2 HIGH-2: booking can land during the final
                # sleep of the loop — re-sample before declaring the entry
                # unfilled, or a booked unbracketed seat gets abandoned after
                # the #1337 skip.
                if getattr(strategy, "current_position", 0) != 0:
                    booked = True
            if filled_price <= 0 and not booked:
                # Fill never appeared within the window. Check CT REST once
                # before giving up — a missed webhook must not leave an
                # UNBRACKETED position standing unmanaged.
                # #1854 review round-2 HIGH-1: a DEGRADED position response must
                # fail loud, not normalize to [] and read as "never filled"
                # (#677/#832 fail-open class). raise_on_degraded funnels
                # degraded reads into the escalation below.
                try:
                    ct_positions = await self.ct_trader.get_positions(
                        account, raise_on_degraded=True,
                    )
                except Exception as e:  # noqa: BLE001
                    log.error(
                        "sl_overlap_flatten_timeout_positions_error: strategy_id=%d "
                        "instrument=%s error=%s — cannot confirm flat on an "
                        "UNBRACKETED send; paging naked-bracket remediation (fail-safe)",
                        strategy.id, instrument, str(e),
                    )
                    self._handle_naked_bracket(
                        strategy, instrument,
                        reason="sl_overlap flatten timeout: CT REST position query failed on an unbracketed entry (#1854)",
                        confirmed_naked=True,
                    )
                    self._sl_overlap_flatten_pending.discard(strategy.id)
                    return
                has_position = any(
                    _ct_position_matches_symbol(p, base_symbol)
                    for p in ct_positions
                    if getattr(p, "net_pos", 0) != 0
                )
                if not has_position:
                    # #1854 review round-3 HIGH: the CT REST call above awaited
                    # for seconds — a concurrent booker (late Path-1 /
                    # _check_fills) can land DURING it, skip #1337 (this flag is
                    # still set), and leave this task as the only flatten owner.
                    # Re-sample before declaring the seat unfilled.
                    if getattr(strategy, "current_position", 0) != 0:
                        log.error(
                            "sl_overlap_flatten_booked_during_rest_check: "
                            "strategy_id=%d instrument=%s — position booked while "
                            "the CT REST check ran; flattening (issue #1854)",
                            strategy.id, instrument,
                        )
                        has_position = True
                if not has_position:
                    log.info(
                        "sl_overlap_flatten_timeout_no_fill: strategy_id=%d "
                        "instrument=%s waited_s=%.1f — entry never filled; "
                        "quarantine gate owns the unresolved send",
                        strategy.id, instrument, waited_s,
                    )
                    return
                log.error(
                    "sl_overlap_flatten_timeout_position_found: strategy_id=%d "
                    "instrument=%s — fill missed by nt_executions but CT REST "
                    "shows a position; flattening (fail-safe, issue #1854)",
                    strategy.id, instrument,
                )

            ok = False
            self._flatten_pending.add(strategy.id)
            try:
                # First-writer-wins attribution BEFORE the flatten so the
                # generic _close_position "flatten" pass can never claim it.
                self._stamp_position_close_reason(strategy, _CLOSE_REASON_SL_OVERLAP)
                log.error(
                    "sl_overlap_flatten_triggered: strategy_id=%d instrument=%s "
                    "fill_price=%.4f booked=%s — SL-equivalent exit (issue #1854)",
                    strategy.id, instrument, filled_price, booked,
                )
                ok = await self._flatten_with_verify(strategy, instrument)
                # Re-stamp: on a timeout/booked fast-path the live_positions row
                # may only have been created during the wait (first-writer-wins
                # keeps whichever stamp landed first; this catches the late row).
                self._stamp_position_close_reason(strategy, _CLOSE_REASON_SL_OVERLAP)
                if ok:
                    log.error(
                        "sl_overlap_flatten_success: strategy_id=%d instrument=%s",
                        strategy.id, instrument,
                    )
                else:
                    log.error(
                        "sl_overlap_flatten_failed: strategy_id=%d instrument=%s "
                        "— position is UNBRACKETED; paging naked-bracket remediation",
                        strategy.id, instrument,
                    )
                    # The flatten failed and there is NO protective stop on this
                    # position (by design). Escalate to the #575 naked path — it
                    # pages immediately and re-attempts the flatten when
                    # ralph_auto_flatten_on_naked_bracket is on.
                    self._handle_naked_bracket(
                        strategy, instrument,
                        reason="sl_overlap_flatten failed — entry was dispatched without a protective stop (#1854)",
                        confirmed_naked=True,
                    )
            except Exception as e:  # noqa: BLE001
                # #1854 review HARDEN-2: an exception here must fail LOUD, not
                # just log — the seat is unbracketed and #1337 was suppressed
                # for this send. Escalate exactly like the ok=False branch.
                log.error(
                    "sl_overlap_flatten_exception: strategy_id=%d instrument=%s error=%s "
                    "— paging naked-bracket remediation (fail-safe)",
                    strategy.id, instrument, str(e),
                )
                try:
                    self._handle_naked_bracket(
                        strategy, instrument,
                        reason=f"sl_overlap_flatten raised: {e} — entry was dispatched without a protective stop (#1854)",
                        confirmed_naked=True,
                    )
                except Exception:  # noqa: BLE001 — scheduling must never mask the log
                    pass
            finally:
                self._flatten_pending.discard(strategy.id)
                self._sl_overlap_flatten_pending.discard(strategy.id)

            # Gotcha #112: any flatten of a sim master must reconcile its copy
            # followers in the same operation.
            self._schedule_follower_reconcile_after_master_flatten(
                strategy, instrument, "sl_overlap",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # #1854 review round-2 HIGH-2: this is a BACKGROUND task — a crash
            # here cannot break dispatch, but it CAN abandon an unbracketed seat
            # (the #1337 poll is suppressed for this send). Escalate exactly
            # like the in-loop failure paths.
            log.error(
                "sl_overlap_flatten_watcher_error: strategy_id=%d instrument=%s error=%s "
                "— paging naked-bracket remediation (fail-safe)",
                strategy.id, instrument, str(e),
            )
            if strategy.id in self._sl_overlap_flatten_pending:
                try:
                    self._handle_naked_bracket(
                        strategy, instrument,
                        reason=f"sl_overlap flatten-after-fill task crashed: {e} — entry was dispatched without a protective stop (#1854)",
                        confirmed_naked=True,
                    )
                except Exception:  # noqa: BLE001 — scheduling must never mask the log
                    pass
                self._sl_overlap_flatten_pending.discard(strategy.id)
        finally:
            self._sl_overlap_flatten_pending.discard(strategy.id)

    async def _watch_async_sl_reject(
        self,
        strategy: LiveStrategy,
        instrument: str,
        action: str,
        since_ts: datetime,
    ) -> None:
        """#1854 Fix 2: catch an ASYNC NT rejection of the SL leg after CT 'Sent'.

        #658 only sees SYNCHRONOUS rejections (CT webhook returns status=
        "Rejected"). When CT returns "Sent" and NT later rejects the stop leg
        (stop-through-market), the first signals are the #752 OrderUpdate
        webhook rows landing in nt_order_events (~ms after the rejection). This
        watcher polls that local feed every 250ms for a bounded 30s window and
        fires the #658 emergency flatten on a match — instead of waiting for the
        #1337 REST poll (~3s after fill booking) to notice the missing Working
        STOP while an NT error modal sits on the operator's screen.

        ``since_ts`` is the PRE-SEND clock (review round 3): an OrderUpdate NT
        stamped during the blocking webhook window must still match. Match is
        forward-only (no stale-event trap) and keys on Rejected + stop order
        type + the protective-side action (BuyToCover/Buy for shorts,
        Sell/SellShort for longs) at #898 root equality — the exporter does not
        transmit NT's rejection reason text, so native_reason is informational
        only. A rejected protective stop on a FILLED entry is flatten-worthy
        regardless of reason text. #1337 and the reconcile loop remain the
        backstop when neither overlap nor webhook fires.
        """
        base_symbol = instrument.replace(".v.0", "")
        account = strategy.broker_account_name
        window_s = _ASYNC_SL_REJECT_WINDOW_S
        waited_s = 0.0
        lookup_warned = False
        try:
            while waited_s < window_s:
                if strategy.id in self._flatten_pending:
                    return  # a flatten already owns this seat
                # LOOKUP FIRST (review round 3): a reject already persisted must
                # fire on the first tick, not one poll interval later.
                try:
                    event = await asyncio.to_thread(
                        self._lookup_rejected_stop_event,
                        account, base_symbol, action, since_ts,
                    )
                except Exception as e:  # noqa: BLE001
                    # #1854 review HARDEN-9: a dead nt_order_events feed must be
                    # visible, not look like a clean watch_complete. Warn ONCE
                    # per watcher, then stay quiet while #1337 keeps backstop.
                    if not lookup_warned:
                        log.warning(
                            "async_sl_reject_lookup_error: strategy_id=%d instrument=%s error=%s "
                            "— #1337 remains the backstop for this send",
                            strategy.id, instrument, str(e),
                        )
                        lookup_warned = True
                    await asyncio.sleep(_ASYNC_SL_REJECT_POLL_INTERVAL_S)
                    waited_s += _ASYNC_SL_REJECT_POLL_INTERVAL_S
                    continue
                if event is None:
                    await asyncio.sleep(_ASYNC_SL_REJECT_POLL_INTERVAL_S)
                    waited_s += _ASYNC_SL_REJECT_POLL_INTERVAL_S
                    continue
                # #1854 review HARDEN-5: a rejected protective stop can only
                # matter once the ENTRY FILLED (NT attaches the stop leg to the
                # position). If Ralph has not booked a position yet, keep
                # polling — the event stays inside the forward window and the
                # flatten fires on a later tick once booking lands. This kills
                # the false-positive class where an unrelated rejected stop on
                # an unfilled account pages/flattens nothing-in-particular.
                if getattr(strategy, "current_position", 0) == 0:
                    await asyncio.sleep(_ASYNC_SL_REJECT_POLL_INTERVAL_S)
                    waited_s += _ASYNC_SL_REJECT_POLL_INTERVAL_S
                    continue
                native = event.get("native_reason")
                reason = (
                    f"NT async SL-leg reject: {event.get('order_action')} "
                    f"{event.get('order_type')} stop_price={event.get('stop_price')}"
                    + (f" ({native})" if native else " (no reason text — exporter sends none)")
                )
                log.error(
                    "async_sl_reject_detected: strategy_id=%d instrument=%s "
                    "waited_s=%.2f order_id=%s — firing #658 emergency flatten "
                    "(issue #1854)",
                    strategy.id, instrument, waited_s, event.get("order_id"),
                )
                _task = asyncio.create_task(
                    self._sl_reject_emergency_flatten(strategy, instrument, reason)
                )
                self._sl_reject_tasks.add(_task)
                _task.add_done_callback(self._sl_reject_tasks.discard)
                return
            # Window elapsed with no rejection: the bracket's stop is presumed
            # working; #1337 + the reconcile orphan detector own the rest.
            log.debug(
                "async_sl_reject_watch_complete: strategy_id=%d instrument=%s "
                "window_s=%.0f — no rejected stop event",
                strategy.id, instrument, window_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — watcher must never break dispatch
            log.warning(
                "async_sl_reject_watch_error: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )

    async def _watch_async_copy_entry_reject(
        self, strategy: LiveStrategy, instrument: str, action: str,
        since_ts: datetime, source_trade_id: str, follower_account: str,
    ) -> None:
        """#2020: contain a copied follower entry rejected by NT.

        A CrossTrade ``Sent`` response says nothing about the follower's NT
        account.  A persisted ``Copied`` entry rejection is authoritative
        evidence that this exact route may be liquidation-only.  The route is
        halted even when the #1659 episode detector is observe-only; only the
        existing documented operator rearm can clear it.
        """
        waited_s = 0.0
        had_successful_read = False
        skipped_event_ids: list[int] = []
        try:
            while waited_s < _COPY_ENTRY_REJECT_WINDOW_S:
                try:
                    event = await asyncio.to_thread(
                        self._lookup_rejected_copy_entry_event,
                        follower_account, instrument, action, since_ts,
                        self._copy_episode_canonical_contract(strategy),
                        str(strategy.broker_account_name),
                        strategy.id, source_trade_id,
                        skipped_event_ids,
                    )
                except Exception as exc:
                    log.warning(
                        "copy_entry_reject_lookup_retry: strategy_id=%d follower=%s error=%s",
                        strategy.id, follower_account, type(exc).__name__,
                    )
                    self._copy_episode_state().arm_route_unavailable(CopyRoute(
                        str(strategy.broker_account_name), follower_account,
                        self._copy_episode_canonical_contract(strategy), source_trade_id,
                    ))
                    return
                had_successful_read = True
                if event is None:
                    await asyncio.sleep(_COPY_ENTRY_REJECT_POLL_INTERVAL_S)
                    waited_s += _COPY_ENTRY_REJECT_POLL_INTERVAL_S
                    continue
                canonical = self._copy_episode_canonical_contract(strategy)
                route = CopyRoute(
                    str(strategy.broker_account_name), follower_account, canonical, source_trade_id,
                )
                evidence = {
                    "event": {**event, "nt_time": event.get("nt_time").isoformat() if hasattr(event.get("nt_time"), "isoformat") else event.get("nt_time")},
                    "source_entry_at": since_ts.isoformat() if hasattr(since_ts, "isoformat") else since_ts,
                    "nt_time": event.get("nt_time").isoformat() if hasattr(event.get("nt_time"), "isoformat") else event.get("nt_time"),
                }
                tracker = self._copy_episode_state()
                if tracker.is_rejected_entry_halted(route):
                    return
                persisted = tracker.arm_rejected_entry_halt(
                    route, evidence=evidence,
                    persist=lambda r, e: persist_rejected_entry_route_halt(get_db, r, e, logger=log),
                )
                if not persisted and not tracker.halt_persistence_failed_for(route):
                    # A verified rearm raced this old event. Keep watching for
                    # a later rejection of this dispatch rather than declaring
                    # the whole window clear from a stale candidate. Exclude
                    # this event ID so LIMIT 1 cannot return it indefinitely.
                    event_id = event.get("event_id")
                    if not isinstance(event_id, int):
                        tracker.arm_route_unavailable(route)
                        return
                    skipped_event_ids.append(event_id)
                    await asyncio.sleep(_COPY_ENTRY_REJECT_POLL_INTERVAL_S)
                    waited_s += _COPY_ENTRY_REJECT_POLL_INTERVAL_S
                    continue
                log.critical(
                    "copy_follower_entry_rejected_route_halted: strategy_id=%d source=%s follower=%s "
                    "instrument=%s order_id=%s native_reason=%s",
                    strategy.id, strategy.broker_account_name, follower_account,
                    instrument, event.get("order_id"), event.get("native_reason"),
                )
                return
            if not had_successful_read:
                self._copy_episode_state().arm_route_unavailable(CopyRoute(
                    str(strategy.broker_account_name), follower_account,
                    self._copy_episode_canonical_contract(strategy), source_trade_id,
                ))
        except asyncio.CancelledError:
            self._copy_episode_state().arm_route_unavailable(CopyRoute(
                str(strategy.broker_account_name), follower_account,
                self._copy_episode_canonical_contract(strategy), source_trade_id,
            ))
            raise
        except Exception as exc:
            log.warning(
                "copy_entry_reject_watch_error: strategy_id=%d follower=%s error=%s",
                strategy.id, follower_account, type(exc).__name__,
            )
            self._copy_episode_state().arm_route_unavailable(CopyRoute(
                str(strategy.broker_account_name), follower_account,
                self._copy_episode_canonical_contract(strategy), source_trade_id,
            ))

    def _lookup_rejected_copy_entry_event(
        self, account: str, instrument: str, action: str, since_ts,
        canonical_contract: str | None = None, source_account: str | None = None,
        strategy_id: int | None = None, source_trade_id: str | None = None,
        skipped_event_ids: list[int] | None = None,
    ) -> Optional[dict]:
        """Read a forward-only NT rejection tied to this source dispatch."""
        from datetime import timedelta
        from sqlalchemy import text

        if not account or action not in ("Buy", "Sell"):
            return None
        base_root = instrument_root(instrument.replace(".v.0", ""))
        if not base_root:
            return None
        if strategy_id is None or source_trade_id is None:
            raise ValueError("source strategy and order identity required for rejection watch")
        live_order_id = int(source_trade_id)
        # The pre-send clock is deliberately naive UTC in the live order path.
        # Bind an aware UTC instant for comparison with NT's timestamptz.
        if since_ts.tzinfo is None:
            since_ts = since_ts.replace(tzinfo=timezone.utc)
        end_t = since_ts + timedelta(seconds=120)
        with get_db() as db:
            db.execute(text("SET LOCAL statement_timeout = '250ms'"))
            row = db.execute(text("""
                SELECT e.id, e.order_id, e.order_action, e.order_type, e.nt_time, e.native_reason
                  FROM nt_order_events e
             LEFT JOIN follower_copy_route_halts h
                    ON h.source_account = :source_account
                   AND h.follower_account = :account
                   AND h.canonical_contract = :canonical_contract
                 WHERE e.account = :account
                   AND e.instrument LIKE :instrument_pattern
                   AND BTRIM(e.order_name) = 'Copied'
                   AND e.order_state IN ('Rejected', 'Reject')
                   AND e.order_type = 'Market'
                   AND e.order_action = :action
                   AND e.id <> ALL(CAST(:skipped_event_ids AS bigint[]))
                   AND e.nt_time > COALESCE(h.rearmed_at, '-infinity'::timestamptz)
                   AND e.nt_time >= :since_ts AND e.nt_time <= :end_t
                   AND EXISTS (
                       SELECT 1 FROM execution_intents ei
                         JOIN live_orders lo ON lo.id = ei.live_order_id
                        WHERE lo.id = :live_order_id
                          AND lo.live_strategy_id = :strategy_id
                          AND ei.source_account = :source_account
                          AND ei.canonical_contract = :canonical_contract
                          AND lo.action = e.order_action
                          AND lo.signal_reason LIKE CASE
                              WHEN e.order_action = 'Buy' THEN 'entry_long%%'
                              ELSE 'entry_short%%' END
                          AND ei.created_at <= e.nt_time
                          AND e.nt_time BETWEEN
                              (lo.created_at AT TIME ZONE 'UTC') - INTERVAL '120 seconds'
                              AND (lo.created_at AT TIME ZONE 'UTC') + INTERVAL '120 seconds'
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM nt_order_events f
                        WHERE f.account = e.account
                          AND f.order_id = e.order_id
                          AND f.order_state IN ('Filled', 'Fill')
                          AND f.nt_time > e.nt_time
                   )
                 ORDER BY e.nt_time ASC
                 LIMIT 1
            """), {
                "account": account, "source_account": source_account or "",
                "canonical_contract": canonical_contract or instrument,
                "instrument_pattern": f"{base_root} %", "action": action,
                "since_ts": since_ts, "end_t": end_t,
                "strategy_id": strategy_id, "live_order_id": live_order_id,
                "skipped_event_ids": skipped_event_ids or [],
            }).fetchone()
        if row is None:
            return None
        return {
            "event_id": row[0], "order_id": row[1], "order_action": row[2],
            "order_type": row[3], "nt_time": row[4], "native_reason": row[5],
        }

    def _lookup_rejected_stop_event(
        self, account: str, base_symbol: str, action: str, since_ts,
    ) -> Optional[dict]:
        """#1854: forward-only nt_order_events lookup for a rejected SL stop leg.

        Same shape as ``_lookup_broker_fill_price_since`` (#654): sync SQLAlchemy
        read called via ``asyncio.to_thread``, forward-only window from
        ``since_ts`` so a prior trade's rejected stop can never match, and
        ``split_part(instrument,' ',1)`` ROOT equality because the exporter
        transmits NT full names ("SI DEC26") while Ralph keys on base symbols
        (#898 — a plain prefix match would let SIL collide with SI).

        Match is deliberately WIDE on the closing action (BuyToCover|Buy for a
        short's SL, Sell|SellShort for a long's) — #1854 review HARDEN-4: an
        entry leg is never a stop order type, so within the stop-type filter
        any protective-side rejection is flatten-worthy. Instrument identity is
        the #898 collision-safe ROOT (exact first-token equality via
        split_part) — a plain ``LIKE 'SI%'`` would match a SIL position on the
        same account and flatten the wrong market. DB errors PROPAGATE to the
        watcher (which warns once per window) instead of being swallowed here —
        a dead feed must not masquerade as a clean watch.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account or not action:
            return None
        if action not in ("Sell", "Buy"):
            return None
        base_root = instrument_root(base_symbol)
        if not base_root:
            return None
        end_t = since_ts + timedelta(seconds=120)
        with get_db() as db:
            row = db.execute(
                text("""
                    SELECT order_id, order_action, order_type, stop_price,
                           nt_time, native_reason
                    FROM nt_order_events
                    WHERE LOWER(account) = LOWER(:account)
                      AND split_part(instrument, ' ', 1) = :base_root
                      AND order_state IN ('Rejected', 'Reject')
                      AND order_type IN ('StopMarket', 'StopLimit', 'Stop')
                      AND ((:action = 'Sell'
                            AND order_action IN ('BuyToCover', 'Buy'))
                           OR (:action = 'Buy'
                               AND order_action IN ('Sell', 'SellShort')))
                      AND nt_time >= :since_ts
                      AND nt_time <= :end_t
                    ORDER BY nt_time ASC
                    LIMIT 1
                """),
                {
                    "account": account,
                    "base_root": base_root,
                    "action": action,
                    "since_ts": since_ts,
                    "end_t": end_t,
                },
            ).fetchone()
        if row is None:
            return None
        return {
            "order_id": row[0],
            "order_action": row[1],
            "order_type": row[2],
            "stop_price": row[3],
            "nt_time": row[4],
            "native_reason": row[5],
        }

    def _stamp_position_close_reason(
        self, strategy: "LiveStrategy", reason: str, pos_id: Optional[int] = None,
    ) -> None:
        """#1337: best-effort, first-writer-wins position-close attribution. Its own
        txn + try/except means a missing ``close_reason`` column (code deployed
        before the additive migration) degrades to "attribution skipped" and can
        NEVER block a position close."""
        try:
            from sqlalchemy import text

            with get_db() as db:
                if pos_id is None:
                    result = db.execute(
                        text("""
                            UPDATE live_positions
                            SET close_reason = :reason
                            WHERE id = (
                                SELECT id FROM live_positions
                                WHERE live_strategy_id = :sid AND closed_at IS NULL
                                ORDER BY opened_at DESC
                                LIMIT 1
                            )
                            AND close_reason IS NULL
                        """),
                        {"reason": reason, "sid": strategy.id},
                    )
                else:
                    result = db.execute(
                        text("""
                            UPDATE live_positions
                            SET close_reason = :reason
                            WHERE id = :pos_id AND close_reason IS NULL
                        """),
                        {"reason": reason, "pos_id": pos_id},
                    )
            if getattr(result, "rowcount", 0) == 0:
                if pos_id is None:
                    log.debug(
                        "position_close_reason_stamp_noop: strategy_id=%d reason=%s",
                        strategy.id, reason,
                    )
                else:
                    log.debug(
                        "position_close_reason_stamp_noop: strategy_id=%d pos_id=%d reason=%s",
                        strategy.id, pos_id, reason,
                    )
            elif pos_id is None:
                log.info(
                    "position_close_reason_stamped: strategy_id=%d reason=%s",
                    strategy.id, reason,
                )
            else:
                log.info(
                    "position_close_reason_stamped: strategy_id=%d pos_id=%d reason=%s",
                    strategy.id, pos_id, reason,
                )
        except Exception as e:  # noqa: BLE001 — observability must never block a close
            if pos_id is None:
                log.warning(
                    "position_close_reason_stamp_failed: strategy_id=%s reason=%s error=%s",
                    getattr(strategy, "id", None), reason, str(e),
                )
            else:
                log.warning(
                    "position_close_reason_stamp_failed: strategy_id=%s pos_id=%s reason=%s error=%s",
                    getattr(strategy, "id", None), pos_id, reason, str(e),
                )

    def _handle_naked_bracket(
        self,
        strategy: LiveStrategy,
        instrument: str,
        reason: str,
        confirmed_naked: bool,
    ) -> None:
        """#575: respond to a filled bracket entry whose protective TP/SL never
        became trackable Working orders.

        Two callers in `_try_save_bracket_order_ids`:
          - confirmed_naked=True : CT REST poll SUCCEEDED but returned no matching
            Working orders after the full retry window → the position is open with
            no protective stop (the seat-243 incident). Page immediately, and
            emergency-flatten when ``ralph_auto_flatten_on_naked_bracket`` is on.
          - confirmed_naked=False: the CT REST /orders query itself FAILED, so we
            cannot confirm the bracket state. Page for visibility, but never
            auto-flatten an unconfirmable (possibly-bracketed) real position.

        Runs from the async fill-booking path (a loop is running), but only
        SCHEDULES the response as a background task — it must never block the
        fast-poll booking loop (a flatten verify can take several seconds), and it
        must never raise into the booking caller (the position is already booked).
        Mirrors the #658 create_task + strong-ref-set pattern.
        """
        try:
            _task = asyncio.create_task(
                self._naked_bracket_response(strategy, instrument, reason, confirmed_naked)
            )
            self._naked_bracket_tasks.add(_task)
            _task.add_done_callback(self._naked_bracket_tasks.discard)
        except RuntimeError as e:
            # No running loop (sync unit-test context / loop-policy edge). The
            # CRITICAL/WARNING log at the call site is the durable record; the
            # scheduled alert+flatten are best-effort and must not break booking.
            log.warning(
                "naked_bracket_schedule_failed: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )

    async def _naked_bracket_response(
        self,
        strategy: LiveStrategy,
        instrument: str,
        reason: str,
        confirmed_naked: bool,
    ) -> None:
        """#575: immediate page (always) + gated emergency flatten (confirmed-naked only)."""
        from src.config import get_settings
        settings = get_settings()
        do_flatten = bool(
            confirmed_naked and getattr(settings, "ralph_auto_flatten_on_naked_bracket", False)
        )

        if confirmed_naked:
            flatten_label = "DISPATCHING" if do_flatten else "DISABLED — manual flatten required NOW"
        else:
            flatten_label = "N/A — bracket state unconfirmed, verify manually"

        # 1. Immediate page — this is the core #575 win: collapse the ~12-min
        #    reconcile-detection gap to seconds. Fired before the flatten so the
        #    operator is paged even if the flatten verify takes several seconds.
        try:
            await self._notify_naked_bracket(
                strategy, instrument, reason, confirmed_naked, flatten_label
            )
        except Exception as e:  # noqa: BLE001 — never let a notify failure abort the flatten
            log.warning(
                "naked_bracket_notify_failed: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )

        if not do_flatten:
            return

        # 2. Emergency flatten the naked position. Guard concurrent
        #    reconcile/session-sweep flattens on the same strategy, mirroring
        #    #658's _sl_reject_emergency_flatten.
        ok = False
        self._flatten_pending.add(strategy.id)
        self._stamp_position_close_reason(strategy, _CLOSE_REASON_NAKED_BRACKET)
        try:
            log.error(
                "naked_bracket_flatten_triggered: strategy_id=%d instrument=%s reason=%s",
                strategy.id, instrument, reason,
            )
            ok = await self._flatten_with_verify(strategy, instrument)
            log.error(
                "naked_bracket_flatten_%s: strategy_id=%d instrument=%s",
                "success" if ok else "failed", strategy.id, instrument,
            )
        except Exception as e:  # noqa: BLE001
            log.error(
                "naked_bracket_flatten_exception: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )
        finally:
            self._flatten_pending.discard(strategy.id)

        self._schedule_follower_reconcile_after_master_flatten(
            strategy, instrument, "naked_bracket",
        )

        # 3. Page again ONLY on flatten failure — a still-naked real position
        #    needs a second escalation. Success is captured by the log above and
        #    the initial DISPATCHING page.
        if not ok:
            try:
                await self._notify_naked_bracket(
                    strategy, instrument, reason, confirmed_naked,
                    "FAILED — manual flatten required NOW",
                )
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "naked_bracket_flatten_notify_failed: strategy_id=%d instrument=%s error=%s",
                    strategy.id, instrument, str(e),
                )

    async def _notify_naked_bracket(
        self,
        strategy: LiveStrategy,
        instrument: str,
        reason: str,
        confirmed_naked: bool,
        flatten_label: str,
    ) -> None:
        """#575: Telegram page for a filled bracket whose protective orders never confirmed."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=naked_bracket strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "naked_bracket", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "naked_bracket", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        headline = (
            "Naked Position — No Protective Stop"
            if confirmed_naked
            else "Bracket Unconfirmed — Verify Position"
        )
        msg = (
            f"\U0001f6a8 <b>Ralph {headline}</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Instrument: {instrument}\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Detail: {reason}\n"
            f"Auto-flatten: <b>{flatten_label}</b>\n\n"
            "Bracket entry filled but TP/SL never became Working orders. "
            "Confirm the position is flat/protected in NinjaTrader."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_naked_bracket_alert_failed: %s", str(e))
        record_fire(
            "naked_bracket", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_basis_drift_boundary(
        self,
        strategy: LiveStrategy,
        pos,
        basis_pts: float,
    ) -> None:
        """#472: Telegram alert when a material-basis (.v.0-offset, e.g. gold)
        position survives a session boundary, so the #461 constant-basis
        unrealized-P&L assumption no longer holds and the drawdown breaker may
        UNDER-report a real loss. Best-effort — the log.warning at the call site
        is the durable record; this is the operator page."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=basis_drift_boundary strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "basis_drift_boundary", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "basis_drift_boundary", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        msg = (
            "⚠️ <b>Ralph Basis-Drift Risk — gold position survived a session boundary</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Instrument: {strategy.instrument_id}\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Entry basis: ~{basis_pts:.1f} pts\n"
            f"Opened: {getattr(pos, 'opened_at', None)}\n\n"
            "The #461 basis-correct unrealized P&L assumes a constant .v.0-vs-traded "
            "basis, which only holds intraday. This position has crossed a session "
            "boundary, so the drawdown breaker may UNDER-report a real loss. "
            "Reconcile the position against the real traded-contract mark."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_basis_drift_boundary_alert_failed: %s", str(e))
        record_fire(
            "basis_drift_boundary", str(strategy.id), severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_reconcile_mismatch(
        self,
        strategy: "LiveStrategy",
        instrument: str,
        db_pos: int,
        nt_pos: int,
        suppress_telegram: bool = False,
    ) -> None:
        """V4.1.18 (issue #102): Telegram alert when DB and NinjaTrader positions disagree.

        Deduped by the caller (_last_mismatch_alert_sent) so this fires at most once
        per 5 minutes per strategy.

        Issue #783: ``suppress_telegram`` drops only the Telegram PAGE while still
        recording the audit row, for the benign DB-close-lag case (broker flat,
        DB still open, explained by a recent broker exit fill). Same posture the
        forward-test path already uses — keep the forensic trail, kill the noise.

        V5.4 (issues #1802 + #1781): the two deliberately-dropped paths now tag
        their ``alert_fires`` row with an ``outcome`` literal
        (``expected_suppressed`` / ``benign_close_lag``) so the repeat-alert and
        critical-promoter routines stop counting expected events as chronic
        pages. The row itself remains append-only forensic evidence, and the
        missing-credentials and real-page paths stay unclassified (actionable).

        #1781 classification precedence: benign close lag wins BEFORE the
        generic forward-test branch at the outcome level — the forward-test
        branch's outcome is ``benign_close_lag if suppress_telegram else
        expected_suppressed`` — so a genuine orphan / open-position mismatch
        that also explains as close lag is never blanket-ignored as expected,
        while the write branches themselves keep their existing
        forward-test-first order.
        """
        # V4.1.40 (issue #239): Suppress position-mismatch alerts on forward-testing rows.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=reconcile_mismatch strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            # Still record the audit event — drop only the Telegram emit.
            self._record_rejection_event(
                event_type="position_mismatch",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                instrument=instrument,
                sim_pos=nt_pos,
                follower_pos=None,
                reason=f"db_pos={db_pos} nt_pos={nt_pos}",
                action_taken="alert_skipped_forward_test",
            )
            # V5.4 (issues #1802 + #1781) + #1781 precedence: outcome is
            # classified benign-close-lag FIRST even though the write branches
            # stay forward-test-first — a genuine orphan / open-position
            # mismatch must not be blanket-ignored as expected. Severity stays
            # CRITICAL — selection keys on outcome, not severity (gotcha #105).
            record_fire(
                "reconcile_mismatch", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
                outcome=OUTCOME_BENIGN_CLOSE_LAG if suppress_telegram else OUTCOME_EXPECTED_SUPPRESSED,
            )
            return
        # Issue #783: benign DB-close lag — keep the audit row, drop the page.
        if suppress_telegram:
            self._record_rejection_event(
                event_type="position_mismatch",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                instrument=instrument,
                sim_pos=nt_pos,
                follower_pos=None,
                reason=f"db_pos={db_pos} nt_pos={nt_pos}",
                action_taken="alert_suppressed_db_lag",
            )
            # V5.4 (issues #1802 + #1781): same outcome tagging as the
            # forward-test path — benign close lag is forensic, not actionable.
            record_fire(
                "reconcile_mismatch", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
                outcome=OUTCOME_BENIGN_CLOSE_LAG,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            # #1781: this drop is a genuine silent failure, deliberately left
            # unclassified (outcome NULL) so every consumer treats it as
            # actionable — it must never read as a known-safe drop.
            record_fire(
                "reconcile_mismatch", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        side = "LONG" if nt_pos > 0 else ("SHORT" if nt_pos < 0 else "FLAT")
        msg = (
            "\U0001f6a8 <b>Ralph Position Mismatch</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Instrument: {instrument}\n"
            f"DB thinks: {db_pos:+d}\n"
            f"NinjaTrader: {nt_pos:+d} ({side})\n\n"
            "Reconcile will auto-correct. Check NT for silent rejection."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_reconcile_mismatch_alert_failed: %s", str(e))
        record_fire(
            "reconcile_mismatch", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        # V4.1.28 (issue #102): persist for audit
        self._record_rejection_event(
            event_type="position_mismatch",
            strategy_id=strategy.id,
            sim_account=strategy.broker_account_name,
            instrument=instrument,
            sim_pos=nt_pos,
            follower_pos=None,
            reason=f"db_pos={db_pos} nt_pos={nt_pos}",
        )

    def _had_recent_broker_fill(
        self, account: str, base_symbol: str, db_pos: int, within_secs: int = 120
    ) -> bool:
        """Issue #783: True iff ``nt_executions`` has a CLOSING-side fill for this
        account+instrument within the last ``within_secs`` — i.e. a fill that
        plausibly closed THIS position (``db_pos``).

        Distinguishes the benign DB-close lag (a fast exit fill left the broker
        flat before the executor closed the DB row) from a genuinely unexpected
        broker-side close. ``nt_executions`` is fed by the ralph-nt-webhook in
        ~ms, so the broker fill lands here BEFORE the executor processes the exit
        — which is exactly why the reconcile sweep can race it. ``nt_time`` is the
        broker clock (TIMESTAMPTZ); the window is backed off to 120s to absorb
        broker-clock skew (mirrors the 120s backoff in the exit-fill lookups).

        Match-narrowing (Forge HIGH, #786 review): this gates a money-path PAGE
        suppression, so the match must not be over-broad —
          * SIDE: only a fill on the CLOSING side of ``db_pos`` counts (a long is
            closed by a Sell → ``nt_executions.side='Short'``; a short by a Buy →
            'Long'). An unrelated same-direction ENTRY fill no longer suppresses.
          * COLLISION: if this (account, base) is a #708 exit-attribution
            collision (≥2 seats share it), a neighbour's fill could be
            misattributed — refuse to suppress (return False → PAGE), reusing the
            same collision set the exit-fill lookup arms.

        Fail-OPEN to alerting: any error (or no account) returns False so an
        uncertain reconcile still PAGES — never silently swallows a real mismatch.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account:
            return False
        # #708 collision guard: ambiguous attribution under shared seats → PAGE.
        base_norm = base_symbol.replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
        collisions = getattr(self, "_exit_attribution_collisions", set()) or set()
        if (account.strip().lower(), base_norm) in collisions:
            return False
        # Closing side of db_pos: long (>0) closes via a Sell (side='Short');
        # short (<0) closes via a Buy (side='Long').
        closing_side = "Short" if db_pos > 0 else "Long"
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=within_secs)
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT 1
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :closing_side
                          AND nt_time >= :cutoff
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "closing_side": closing_side,
                        "cutoff": cutoff,
                    },
                ).fetchone()
            return row is not None
        except Exception as e:  # noqa: BLE001 — discriminant must never break reconcile
            log.debug(
                "recent_broker_fill_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
            return False

    # ------------------------------------------------------------------
    # V4.1.28 (issue #102): Copy-trade follower divergence detection
    #
    # The V4.1.18 reconcile only sees the sim master account where the
    # bracket was sent. Real prop-firm follower accounts (BX, TDFY, MFFU,
    # LTE) receive copies via CrossTrade copy-trade and can have rejected
    # stops/TPs that leave the follower open with no protective order
    # (2026-04-29 Bulenox incident). The helpers below detect, alert, and
    # optionally auto-flatten that divergence. Every alert path also writes
    # an nt_rejection_events row for audit.
    # ------------------------------------------------------------------

    def _record_rejection_event(
        self,
        event_type: str,
        strategy_id: Optional[int] = None,
        sim_account: Optional[str] = None,
        follower_account: Optional[str] = None,
        instrument: Optional[str] = None,
        sim_pos: Optional[int] = None,
        follower_pos: Optional[int] = None,
        reason: Optional[str] = None,
        action_taken: Optional[str] = None,
    ) -> None:
        """V4.1.28: Best-effort audit row for rejection / divergence events.

        Failures are caught and logged — never raised. The audit trail is
        a nice-to-have for forensics; trading paths must never block on a
        DB write to nt_rejection_events. If the table doesn't exist yet
        (migration not applied), the INSERT fails and we just log.
        """
        from sqlalchemy import text
        try:
            with get_db() as db:
                db.execute(
                    text("""
                        INSERT INTO nt_rejection_events
                            (strategy_id, sim_account, follower_account, instrument,
                             event_type, sim_pos, follower_pos, reason, action_taken)
                        VALUES
                            (:strategy_id, :sim_account, :follower_account, :instrument,
                             :event_type, :sim_pos, :follower_pos, :reason, :action_taken)
                    """),
                    {
                        "strategy_id": strategy_id,
                        "sim_account": sim_account,
                        "follower_account": follower_account,
                        "instrument": instrument,
                        "event_type": event_type,
                        "sim_pos": sim_pos,
                        "follower_pos": follower_pos,
                        "reason": reason,
                        "action_taken": action_taken,
                    },
                )
        except Exception as e:
            log.warning(
                "rejection_event_record_failed: event_type=%s strategy_id=%s error=%s",
                event_type, strategy_id, str(e),
            )

    async def _validate_follower_accounts_against_broker(self) -> None:
        """V4.1.34 (issue #195): Cross-reference every loaded strategy's
        copy-trade follower_accounts against the actual CrossTrade account
        list at startup. A mismatch would otherwise generate hours of
        false-positive follower_divergence alerts (sim shows position,
        but the misnamed follower never matches in CT /positions, so the
        detector reports follower_pos=0 indefinitely).

        Same shape as PreMarketCheck Step 2.5i but enforced at executor
        load — so a misformatted prop_farm_accounts.account_name surfaces
        on first contact rather than 24+ alerts later.

        Warn-loud, not fail-fast: a single bad row should NEVER block all
        trading. Mismatches are logged at ERROR and a single Telegram
        message lists every affected strategy. Operator decides when to
        fix and restart.

        Skipped when:
          - broker != "crosstrade" (tradovate path doesn't have copy-trade
            followers stored as account_name strings)
          - no strategy has follower_accounts populated (sim-only run)
          - CT /accounts call fails or returns empty (transient API
            errors must not crash startup)
        """
        if self.broker != "crosstrade":
            return

        expected: set[str] = set()
        for strat in self.strategies:
            for follower in strat.follower_accounts:
                if follower:
                    expected.add(follower)

        if not expected:
            return

        try:
            accounts = await self.ct_trader.get_accounts()
        except Exception as e:
            log.warning(
                "follower_account_validation_skipped: get_accounts_failed error=%s",
                str(e),
            )
            return

        actual_names = {a.get("name") for a in accounts if a.get("name")}
        if not actual_names:
            log.warning(
                "follower_account_validation_skipped: get_accounts_returned_empty"
            )
            return

        missing = expected - actual_names
        if not missing:
            log.info(
                "follower_account_validation_passed: %d follower(s) present in CrossTrade",
                len(expected),
            )
            return

        affected: list[tuple[int, str, list[str]]] = []
        for strat in self.strategies:
            bad = [f for f in strat.follower_accounts if f in missing]
            if bad:
                affected.append((strat.id, strat.winner_name, bad))

        log.error(
            "follower_account_validation_FAILED: %d name(s) missing from CrossTrade: %s",
            len(missing), sorted(missing),
        )
        for strat_id, name, bad in affected:
            log.error(
                "  strategy_id=%d (%s) → followers=%s will produce false divergence alerts",
                strat_id, name, bad,
            )

        await self._notify_follower_account_mismatch(sorted(missing), affected)

    async def _notify_follower_account_mismatch(
        self,
        missing: list[str],
        affected: list[tuple[int, str, list[str]]],
    ) -> None:
        """V4.1.34 (issue #195): Single consolidated Telegram alert listing
        every prop_farm_accounts.account_name that doesn't exist in the
        CrossTrade account list, plus every strategy whose divergence
        detection will mis-report because of the mismatch."""
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "follower_account_mismatch", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        lines = [
            "⚠️ <b>Ralph Follower Account Validation FAILED</b>",
            "",
            (
                "These prop_farm_accounts.account_name values do NOT exist "
                "in the CrossTrade account list. Divergence alerts on these "
                "followers will be guaranteed false positives until corrected:"
            ),
            "",
        ]
        for n in missing:
            lines.append(f"  • <code>{n}</code>")
        lines.append("")
        lines.append("<b>Affected strategies:</b>")
        for strat_id, name, bad in affected:
            lines.append(f"  • strategy_id={strat_id} ({name}) → {bad}")
        lines.append("")
        lines.append(
            "Fix prop_farm_accounts.account_name to match the CrossTrade "
            "name, then restart ralph-live."
        )
        msg = "\n".join(lines)

        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                delivered = True
        except Exception as e:
            log.warning(
                "telegram_follower_account_mismatch_alert_failed: %s", str(e)
            )
        record_fire(
            "follower_account_mismatch", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _check_follower_divergence(
        self, strategy: "LiveStrategy"
    ) -> list[tuple[str, int, int]]:
        """V4.1.28 (issue #102): Detect follower position divergence from sim.

        Returns a list of (follower_account, sim_pos, follower_pos) tuples
        for every follower whose live broker net disagrees with the SIM
        MASTER's live broker net. Empty list = no divergence (or no followers).

        Issue #783: ``sim_pos`` is the sim master's LIVE BROKER net (read from
        the same unfiltered CT ``/positions`` fetch), NOT the DB
        ``current_position``. After a fast exit fill the DB ``current_position``
        lags the real broker flat-state by 24-41s; comparing a follower's live
        broker net against that stale DB value fired false-positive
        ``follower_divergence`` alerts during the lag window. Comparing
        broker-net to broker-net makes the DB lag irrelevant: if the sim master
        and the follower agree at the broker, there is no real divergence
        regardless of where the DB row sits. The genuine CRITICAL (sim flat at
        broker, follower still open) is preserved — the two broker nets differ.

        Anti-flap: requires TWO consecutive divergent reads ~3s apart before
        reporting. Mirrors the V4.1.19 reconcile flat-confirmation pattern
        (executor.py:reconcile_db_pos_not_on_ct) and prevents false alerts
        from transient CT lag during the copy-trade replication window.

        CT REST `/positions` is unfiltered (gotcha #22) — single fetch
        returns positions for ALL accounts (incl. the sim master). We filter
        client-side per account. Errors are swallowed with log.warning so a
        transient CT failure NEVER propagates into the bracket-send or
        reconcile paths.
        """
        if not strategy.follower_accounts or self.broker != "crosstrade":
            return []

        instrument = strategy.live_instrument_id or strategy.instrument_id
        base_symbol = instrument.replace(".v.0", "")
        sim_master = strategy.broker_account_name

        async def _read_nets() -> Optional[tuple[int, dict[str, int]]]:
            """Return (sim_master_net, {follower_account: net_pos}) from ONE
            unfiltered fetch, or None on a CT read failure (distinct from the
            all-flat case, which is a populated dict of zeros)."""
            timing = getattr(self, "_loop_timing", None)
            try:
                timing_follower_read = (
                    asyncio.current_task() is getattr(self, "_timing_reconcile_follower_task", None)
                    and bool(timing and timing.is_active("reconciliation.follower_sweep"))
                )
            except Exception:
                timing_follower_read = False
            timing_follower_read = (
                self._timing_start("reconciliation.follower_position_read", context=strategy.id)
                if timing_follower_read
                else False
            )
            timing_outcome = "success"
            try:
                # Single unfiltered fetch — caller filters per-account client-side.
                # raise_on_degraded=True (#677): a malformed/204/error-envelope CT
                # body must NOT normalize to [] here — an empty read would be
                # mis-seen as "sim master + every follower flat" and could MASK a
                # real divergence (the regression #783's broker-to-broker switch
                # would otherwise introduce by dropping the DB backstop). On a
                # degraded read we raise → return None → report NO divergence.
                positions = await self.ct_trader.get_positions(raise_on_degraded=True)
            except asyncio.CancelledError:
                timing_outcome = "cancelled"
                raise
            except Exception as e:
                timing_outcome = "error"
                log.warning(
                    "follower_check_error: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )
                return None
            finally:
                if timing_follower_read:
                    self._timing_finish(timing_outcome)

            sim_net = 0
            by_follower: dict[str, int] = {acct: 0 for acct in strategy.follower_accounts}
            for pos in positions:
                pos_inst = pos.instrument.replace(" ", "").split(" ")[0]
                if not (pos_inst.startswith(base_symbol) or base_symbol.startswith(pos_inst)):
                    continue
                if pos.account_name == sim_master:
                    sim_net += pos.net_pos
                elif pos.account_name in by_follower:
                    by_follower[pos.account_name] += pos.net_pos
            return sim_net, by_follower

        first_read = await _read_nets()
        if not getattr(self, "running", True):
            return []
        if first_read is None:
            self._last_follower_check_ok = False  # CT read failed; never disarm a halt.
            self._last_follower_check_sim_net = None
            return []
        sim_pos, first_followers = first_read

        candidates = [
            (acct, pos) for acct, pos in first_followers.items() if pos != sim_pos
        ]
        if not candidates:
            self._last_follower_check_ok = True  # Clean CT read confirmed no divergence.
            self._last_follower_check_sim_net = sim_pos
            return []

        # Anti-flap: reconfirm divergent followers after a short sleep. Re-read
        # BOTH the sim master and the followers (broker-to-broker, both live) so
        # an in-flight replication that settles during the sleep clears.
        await asyncio.sleep(3.0)
        if not getattr(self, "running", True):
            return []
        second_read = await _read_nets()
        if second_read is None:
            # Couldn't reconfirm — be conservative, do not report. Next
            # poll cycle will try again.
            self._last_follower_check_ok = False  # Reconfirm CT read failed; keep any halt armed.
            self._last_follower_check_sim_net = None
            return []
        sim_pos, second_followers = second_read

        divergences: list[tuple[str, int, int]] = []
        for acct, _first_pos in candidates:
            second_pos = second_followers.get(acct, 0)
            if second_pos != sim_pos:
                divergences.append((acct, sim_pos, second_pos))
        self._last_follower_check_ok = True  # Both CT reads completed successfully.
        self._last_follower_check_sim_net = sim_pos
        return divergences

    def _ensure_copy_leg_halt_state(self) -> None:
        """Provide #1432 state to legacy lightweight executor test doubles."""
        # Required by TestFollowerDivergenceAckOnResolve and
        # test_executor_alert_dedup_wiring's __new__-constructed executors.
        if not hasattr(self, "_follower_divergence_streak"):
            self._follower_divergence_streak = {}
        if not hasattr(self, "_follower_divergence_streak_ts"):
            self._follower_divergence_streak_ts = {}
        if not hasattr(self, "_copy_leg_halted"):
            self._copy_leg_halted = {}
        if not hasattr(self, "_copy_leg_halt_last_divergence"):
            self._copy_leg_halt_last_divergence = {}
        if not hasattr(self, "_last_follower_check_sim_net"):
            self._last_follower_check_sim_net = None

    async def _handle_follower_divergences(
        self,
        strategy: "LiveStrategy",
        divergences: list[tuple[str, int, int]],
    ) -> None:
        """V4.1.28: Per-follower safety handling + optional auto-flatten.

        Dedup keyed (strategy_id, follower_account). Auto-flatten is gated by
        ralph_auto_flatten_follower_divergence (default OFF) and only fires
        when sim is flat AND follower is non-zero (no-stop risk).

        #1475: auto-flatten waits a settle window, reconfirms the naked state,
        and refuses to close over a still-working broker bracket.

        V4.1.38 / issue #224: dedup moved from in-memory 300s window
        (`_last_follower_alert_sent`) to Postgres-backed `alert_dedup` with a
        30-minute window. Old behavior re-fired roughly every 5 min for hours
        on persistent divergence (2026-05-13: 8 identical alerts in 35 min on
        strategy 56). Auto-flatten attempts share the same dedup key so we
        never spam closeposition webhooks.

        Issue #800: the edge-triggered Follower-Heartbeat is the canonical
        divergence paging channel. This executor therefore keeps the warning,
        durable rejection-event audit, dedup, and optional emergency flatten,
        but no longer sends the duplicate routine divergence page. The T1
        sim-flat/follower-open case is a naked real-money position and retains
        its immediate CRITICAL page.

        `action_taken`: `telegram_sent` is the naked-follower page; `recorded_no_remediation`
        is non-naked observation (no auto-flatten or page beyond the warning); `ct_closeposition_sent`,
        `ct_closeposition_failed`, and `ct_closeposition_exception:*` are auto-flatten attempts.
        Empty/NULL signals an incomplete handler, not no action (ralph #1414).
        """
        if not divergences:
            return

        from src.config import get_settings
        from src.live._alert_dedup import should_fire
        import time
        self._ensure_copy_leg_halt_state()
        settings = get_settings()
        instrument = strategy.live_instrument_id or strategy.instrument_id

        for follower, sim_pos, follower_pos in divergences:
            subject_id = f"{strategy.id}:{follower}"
            if not await should_fire(
                "follower_divergence", subject_id, window_minutes=30
            ):
                continue

            log.warning(
                "follower_divergence: strategy_id=%d sim=%s follower=%s "
                "instrument=%s sim_pos=%d follower_pos=%d",
                strategy.id, strategy.broker_account_name, follower,
                instrument, sim_pos, follower_pos,
            )
            # Issue #1432: count only FIRED alerts, never the 5-min poll ticks
            # suppressed by the 30-min Postgres dedup window. A persistent dead
            # copy leg then halts fresh source entries without touching exits.
            key = (strategy.id, follower)
            now = time.monotonic()
            ttl_minutes = getattr(
                settings, "ralph_follower_divergence_streak_ttl_minutes", 180
            )
            prior = self._follower_divergence_streak_ts.get(key)
            if (
                ttl_minutes > 0
                and prior is not None
                and now - prior > ttl_minutes * 60
            ):
                self._follower_divergence_streak.pop(key, None)
            streak = self._follower_divergence_streak.get(key, 0) + 1
            self._follower_divergence_streak[key] = streak
            self._follower_divergence_streak_ts[key] = now
            self._copy_leg_halt_last_divergence[strategy.id] = now
            halt_streak = getattr(settings, "ralph_follower_divergence_halt_streak", 3)
            if (
                halt_streak > 0
                and streak >= halt_streak
                and strategy.id not in self._copy_leg_halted
            ):
                self._copy_leg_halted[strategy.id] = (
                    f"follower={follower} streak={streak} instrument={instrument}"
                )
                self._record_containment(
                    "legacy_copy_leg_halt", "activated", strategy=strategy, follower=follower,
                    before={"halted": False, "streak": streak - 1},
                    after={"halted": True, "streak": streak, "cause": "consecutive_unresolved_divergence"},
                    halt_enabled=self._copy_episode_halts_enabled(strategy),
                )
                log.error(
                    "copy_leg_halt_activated: strategy_id=%d sim=%s follower=%s "
                    "instrument=%s streak=%d — NEW ENTRIES HALTED until divergence resolves",
                    strategy.id, strategy.broker_account_name, follower, instrument, streak,
                )
                self._record_rejection_event(
                    event_type="follower_divergence_halt",
                    strategy_id=strategy.id,
                    sim_account=strategy.broker_account_name,
                    follower_account=follower,
                    instrument=instrument,
                    sim_pos=sim_pos,
                    follower_pos=follower_pos,
                    reason="consecutive_unresolved_divergence",
                    action_taken=f"new_entries_halted_streak_{streak}",
                )
                asyncio.ensure_future(
                    self._notify_copy_leg_halt(strategy, follower, streak, halted=True)
                )
            is_naked_follower = sim_pos == 0 and follower_pos != 0
            if is_naked_follower:
                asyncio.ensure_future(
                    self._notify_follower_divergence(
                        strategy, follower, sim_pos, follower_pos
                    )
                )
            else:
                self._record_rejection_event(
                    event_type="follower_divergence",
                    strategy_id=strategy.id,
                    sim_account=strategy.broker_account_name,
                    follower_account=follower,
                    instrument=instrument,
                    sim_pos=sim_pos,
                    follower_pos=follower_pos,
                    reason="sim_vs_follower_disagreement",
                    action_taken="recorded_no_remediation",
                )

            # #1475: the flatten DECISION now waits a settle window, reconfirms the
            # naked state, and refuses to close over a still-working broker bracket
            # (scenario A, gotcha #88). The CRITICAL page above already fired —
            # scheduling keeps the alert path unblocked.
            if (
                settings.ralph_auto_flatten_follower_divergence
                and is_naked_follower
            ):
                log.warning(
                    "follower_emergency_flatten_scheduled: strategy_id=%d follower=%s "
                    "instrument=%s follower_pos=%d settle_s=%.1f",
                    strategy.id, follower, instrument, follower_pos,
                    self._flatten_settle_seconds(),
                )
                self._schedule_follower_divergence_auto_flatten(
                    strategy, follower, instrument, sim_pos, follower_pos,
                )

    def _flatten_settle_seconds(self) -> float:
        """#1475: single source of truth for the copy-aware flatten settle window.

        Both remediation paths — the #1379 post-master-flatten reconcile and the
        #1475 follower-divergence auto-flatten — read the settle window through
        this helper so they cannot drift apart again.
        """
        try:
            from src.config import get_settings
            return float(get_settings().ralph_copy_aware_flatten_settle_s)
        except Exception:
            return 15.0

    def _schedule_follower_divergence_auto_flatten(
        self,
        strategy: "LiveStrategy",
        follower: str,
        instrument: str,
        sim_pos: int,
        follower_pos: int,
    ) -> None:
        """#1475: run the settle+reconfirm+working-order gate off the alert path.

        The CRITICAL naked-follower page must fire IMMEDIATELY; only the
        `closeposition` decision waits for the settle window.
        """
        try:
            gate = self._settle_reconfirm_and_flatten_follower
            if not asyncio.iscoroutinefunction(gate):
                return
            tasks = getattr(self, "_auto_flatten_tasks", None)
            if not isinstance(tasks, set):
                tasks = set()
                self._auto_flatten_tasks = tasks
            task = asyncio.create_task(
                gate(strategy, follower, instrument, sim_pos, follower_pos)
            )
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        except RuntimeError as e:
            log.warning(
                "follower_auto_flatten_schedule_failed: strategy_id=%d follower=%s instrument=%s error=%s",
                strategy.id, follower, instrument, str(e),
            )

    async def _settle_reconfirm_and_flatten_follower(
        self,
        strategy: "LiveStrategy",
        follower: str,
        instrument: str,
        sim_pos: int,
        follower_pos: int,
    ) -> None:
        """#1475/#326/#1379: flatten only after settle, naked reconfirmation, and no
        working broker order. This avoids racing copier latency (scenario C) or a
        partial bracket fill (scenario A, gotcha #88), while retaining scenario B.
        """
        def record(action_taken: str) -> None:
            self._record_rejection_event(
                event_type="auto_flatten_attempt",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=follower,
                instrument=instrument,
                sim_pos=sim_pos,
                follower_pos=follower_pos,
                reason="sim_flat_follower_open",
                action_taken=action_taken,
            )

        try:
            await asyncio.sleep(self._flatten_settle_seconds())
            divergences = await self._check_follower_divergence(strategy)
            if not getattr(self, "_last_follower_check_ok", False):
                log.warning(
                    "follower_auto_flatten_skipped_degraded_read: strategy_id=%d follower=%s instrument=%s",
                    strategy.id, follower, instrument,
                )
                record("settle_reconfirm_read_degraded")
                return

            confirmed = next((d for d in divergences if d[0] == follower), None)
            if not confirmed or confirmed[1] != 0 or confirmed[2] == 0:
                log.info(
                    "follower_auto_flatten_resolved_during_settle: strategy_id=%d follower=%s instrument=%s",
                    strategy.id, follower, instrument,
                )
                record("resolved_during_settle")
                return
            _, sim_pos, follower_pos = confirmed

            base_symbol = instrument.replace(".v.0", "")
            try:
                orders = await self.ct_trader.get_orders(follower, raise_on_degraded=True)
            except Exception as e:
                record(f"working_order_check_failed:{type(e).__name__}")
                log.warning(
                    "follower_auto_flatten_skipped_orders_unreadable: strategy_id=%d follower=%s instrument=%s error=%s",
                    strategy.id, follower, instrument, str(e),
                )
                return
            working = working_orders_with_remaining_qty(orders, base_symbol)
            if working:
                record("working_order_present:" + ",".join(working[:5]))
                log.warning(
                    "follower_auto_flatten_skipped_working_order: strategy_id=%d follower=%s instrument=%s orders=%s",
                    strategy.id, follower, instrument, working,
                )
                return

            log.warning(
                "follower_emergency_flatten: strategy_id=%d follower=%s instrument=%s follower_pos=%d",
                strategy.id, follower, instrument, follower_pos,
            )
            action = "ct_closeposition_sent"
            try:
                ok = await self.ct_trader.flatten_position(follower, instrument)
                if not ok:
                    action = "ct_closeposition_failed"
            except Exception as e:
                log.error(
                    "follower_emergency_flatten_error: strategy_id=%d follower=%s error=%s",
                    strategy.id, follower, str(e),
                )
                action = f"ct_closeposition_exception:{type(e).__name__}"
            record(action)
            asyncio.ensure_future(
                self._notify_auto_flatten(strategy, follower, follower_pos, action)
            )
        except Exception as e:
            log.error(
                "follower_auto_flatten_gate_error: strategy_id=%d follower=%s error=%s",
                strategy.id, follower, str(e), exc_info=True,
            )

    def _schedule_follower_reconcile_after_master_flatten(
        self, strategy: LiveStrategy, instrument: str, reason: str,
    ) -> None:
        """Schedule #1379 copy-aware reconciliation without blocking a master flatten."""
        if not getattr(self, "running", True):
            log.info(
                "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                strategy.id,
            )
            return

        try:
            reconcile = self._reconcile_followers_after_master_flatten
            # Lightweight test stubs may not provide this real async seam.
            if not asyncio.iscoroutinefunction(reconcile):
                return
            tasks = getattr(self, "_copy_reconcile_tasks", None)
            if not isinstance(tasks, set):
                tasks = set()
                self._copy_reconcile_tasks = tasks
            _task = asyncio.create_task(reconcile(strategy, instrument, reason))
            tasks.add(_task)
            _task.add_done_callback(tasks.discard)
        except RuntimeError as e:
            # Sync unit-test contexts have no running loop; the master flatten remains
            # complete and the durable master-side error log is not obscured.
            log.warning(
                "follower_reconcile_after_flatten_schedule_failed: strategy_id=%d instrument=%s error=%s",
                strategy.id, instrument, str(e),
            )

    async def _reconcile_followers_after_master_flatten(
        self, strategy: LiveStrategy, instrument: str, reason: str,
    ) -> None:
        """#1379: after Ralph EMERGENCY-flattens a sim master (orphan / naked bracket /
        SL-reject), resolve the copy followers and flatten any that are still open on the
        same instrument.

        2026-07-31: orphan remediation flattened SimCT-Apex-1 and left the mapped funded
        follower APEX2573690000058 short 1 NQ with no master to mirror and no system
        oversight for 8 minutes. A follower still open after the master has been
        emergency-flattened is by definition an unmanaged real-money position.

        Settle window first: NinjaTrader copy-trade replicates the master's flatten with a
        lag, so we wait `ralph_copy_aware_flatten_settle_s` (default 15s) and then use
        `_check_follower_divergence`'s own 3s anti-flap re-read. Flattening inside the
        copier's replication window would leave the mirrored close to open a REVERSE
        position — the settle window is what makes this safe.

        Never raises into the caller (the master position is already handled).
        """
        if self.broker != "crosstrade" or not strategy.follower_accounts:
            return

        if not getattr(self, "running", True):
            log.info(
                "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                strategy.id,
            )
            return

        try:
            from src.config import get_settings
            settings = get_settings()
            settle_s = self._flatten_settle_seconds()
            await asyncio.sleep(settle_s)
            if not getattr(self, "running", True):
                log.info(
                    "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                    strategy.id,
                )
                return
            divergences = await self._check_follower_divergence(strategy)
            if not getattr(self, "running", True):
                log.info(
                    "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                    strategy.id,
                )
                return
            base_symbol = instrument.replace(".v.0", "")

            for follower, sim_pos, follower_pos in divergences:
                if not getattr(self, "running", True):
                    log.info(
                        "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                        strategy.id,
                    )
                    return
                if sim_pos != 0 or follower_pos == 0:
                    continue
                log.critical(
                    "follower_orphan_after_master_flatten: strategy_id=%d master=%s "
                    "follower=%s instrument=%s follower_pos=%d reason=%s",
                    strategy.id, strategy.broker_account_name, follower, instrument,
                    follower_pos, reason,
                )
                try:
                    await self._notify_follower_divergence(
                        strategy, follower, sim_pos, follower_pos,
                    )
                except Exception as e:
                    log.error(
                        "follower_orphan_after_master_flatten_notify_error: strategy_id=%d "
                        "follower=%s error=%s",
                        strategy.id, follower, str(e), exc_info=True,
                    )

                if not getattr(self, "running", True):
                    log.info(
                        "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                        strategy.id,
                    )
                    return

                action_taken = "copy_aware_flatten_disabled"
                if getattr(settings, "ralph_copy_aware_emergency_flatten", True):
                    try:
                        ok = await self.ct_trader.flatten_position(follower, instrument)
                        if not getattr(self, "running", True):
                            log.info(
                                "follower_reconcile_after_flatten_skipped_shutdown: strategy_id=%d",
                                strategy.id,
                            )
                            return
                        if not ok:
                            action_taken = "ct_closeposition_failed"
                        else:
                            positions = await self.ct_trader.get_positions(
                                follower, raise_on_degraded=True,
                            )
                            still_open = any(
                                p.instrument.replace(" ", "").split(" ")[0].startswith(base_symbol)
                                for p in positions
                            )
                            action_taken = (
                                "ct_closeposition_unverified" if still_open
                                else "ct_closeposition_verified_flat"
                            )
                    except Exception as e:
                        action_taken = f"ct_closeposition_exception:{type(e).__name__}"
                        log.error(
                            "follower_orphan_after_master_flatten_error: strategy_id=%d "
                            "follower=%s error=%s",
                            strategy.id, follower, str(e), exc_info=True,
                        )
                self._record_rejection_event(
                    event_type="auto_flatten_attempt",
                    strategy_id=strategy.id,
                    sim_account=strategy.broker_account_name,
                    follower_account=follower,
                    instrument=instrument,
                    sim_pos=sim_pos,
                    follower_pos=follower_pos,
                    reason=f"master_emergency_flatten:{reason}",
                    action_taken=action_taken,
                )
        except Exception as e:
            log.error(
                "follower_reconcile_after_flatten_error: strategy_id=%d error=%s",
                strategy.id, str(e), exc_info=True,
            )

    async def _describe_follower_working_orders(
        self, follower_account: str, instrument: str,
    ) -> str:
        """#1379: return a short human description of the follower's ACTUAL working
        protective orders from CT REST, or an explicit 'unavailable' string. The
        divergence alert must report observed state instead of asserting a cause it
        has not checked."""
        try:
            base_symbol = instrument.replace(".v.0", "")
            orders = await self.ct_trader.get_orders(
                follower_account, raise_on_degraded=True,
            )
            tp_id, sl_id = match_bracket_orders(orders, base_symbol)
            if tp_id and sl_id:
                return f"STOP working (id={sl_id}) + TP working (id={tp_id})"
            if sl_id:
                return f"STOP working (id={sl_id}); NO take-profit working"
            if tp_id:
                return f"TP working (id={tp_id}); NO protective STOP working — position is NAKED"
            other_ids = orders_for_instrument(orders, base_symbol)
            if other_ids:
                return "no protective STOP or TP; other working order(s): " + ", ".join(other_ids)
            return "NO working orders on this instrument — position is NAKED"
        except Exception as e:
            return f"unavailable (CT /orders read failed: {type(e).__name__}: {e})"

    async def _notify_follower_divergence(
        self,
        strategy: "LiveStrategy",
        follower_account: str,
        sim_pos: int,
        follower_pos: int,
    ) -> None:
        """V4.1.28: Telegram alert when copy-trade follower diverges from sim.

        Uses CRITICAL severity tag when sim is flat but follower is open
        (= no protective bracket on a real-money account). All other
        divergences are flagged WARNING.
        """
        # V4.1.40 (issue #239): Defensive suppression on forward-testing rows.
        # SimRalph-* strategies should never have follower_accounts populated
        # (those are reserved for copy-trade masters), but if a misconfig leaks
        # a follower onto a forward-test row, suppress the alert and audit it.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=follower_divergence strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            self._record_rejection_event(
                event_type="follower_divergence",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=follower_account,
                instrument=strategy.live_instrument_id or strategy.instrument_id,
                sim_pos=sim_pos,
                follower_pos=follower_pos,
                reason="sim_vs_follower_disagreement",
                action_taken="alert_skipped_forward_test",
            )
            record_fire(
                "follower_divergence", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if sim_pos == 0 and follower_pos != 0 else SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            self._record_rejection_event(
                event_type="follower_divergence",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=follower_account,
                instrument=strategy.live_instrument_id or strategy.instrument_id,
                sim_pos=sim_pos,
                follower_pos=follower_pos,
                reason="sim_vs_follower_disagreement",
                action_taken="alert_skipped_no_telegram",
            )
            record_fire(
                "follower_divergence", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if sim_pos == 0 and follower_pos != 0 else SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        strategy_name = self._strategy_names.get(
            strategy.strategy_type_id, strategy.strategy_type_id
        )
        instrument = strategy.live_instrument_id or strategy.instrument_id
        try:
            observed = await self._describe_follower_working_orders(
                follower_account, instrument,
            )
        except Exception as e:  # noqa: BLE001 — order-state detail must not block paging
            observed = f"unavailable (working-order description failed: {type(e).__name__}: {e})"
        is_critical = sim_pos == 0 and follower_pos != 0
        severity = "\U0001f6a8 <b>CRITICAL — Follower Open While Sim Flat</b>" if is_critical else (
            "⚠️ <b>Ralph Follower Divergence</b>"
        )
        recommend = (
            "Sim is FLAT but the follower is OPEN — this is unmanaged real-money "
            f"exposure. Observed working orders on the follower: {observed}. "
            "Do NOT assume the cause; act on the observed order set above — if a "
            "protective STOP is working, downside is capped at that stop; if none is "
            "working, the position is naked. Flatten manually now, or set "
            "RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE=true / "
            "RALPH_COPY_AWARE_EMERGENCY_FLATTEN=true. See gotcha #88, issue #1379."
            if is_critical
            else "Investigate broker: copy-trade may have missed a fill or rejected an order."
        )
        msg = (
            f"{severity}\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Sim account: {strategy.broker_account_name}\n"
            f"Follower account: {follower_account}\n"
            f"Instrument: {instrument}\n"
            f"Sim position: {sim_pos:+d}\n"
            f"Follower position: {follower_pos:+d}\n"
            f"Working orders: {observed}\n\n"
            f"{recommend}"
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                delivered = True
        except Exception as e:
            log.warning("telegram_follower_divergence_alert_failed: %s", str(e))
        record_fire(
            "follower_divergence", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if is_critical else SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        self._record_rejection_event(
            event_type="follower_divergence",
            strategy_id=strategy.id,
            sim_account=strategy.broker_account_name,
            follower_account=follower_account,
            instrument=instrument,
            sim_pos=sim_pos,
            follower_pos=follower_pos,
            reason="sim_vs_follower_disagreement",
            action_taken="telegram_sent",
        )

    async def _notify_auto_flatten(
        self,
        strategy: "LiveStrategy",
        follower_account: str,
        follower_pos: int,
        action: str,
    ) -> None:
        """V4.1.28: Separate Telegram alert for auto-flatten attempts so the
        operator sees that Ralph took an action, distinct from the divergence
        alert that announced the underlying problem."""
        # V4.1.40 (issue #239): Defensive suppression on forward-testing rows.
        # Paired with _notify_follower_divergence — SimRalph rows shouldn't
        # reach this path, but suppress consistently if they do.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=auto_flatten strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "auto_flatten", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "auto_flatten", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        instrument = strategy.live_instrument_id or strategy.instrument_id
        result_label = "SENT" if action == "ct_closeposition_sent" else action.upper()
        msg = (
            "\U0001f6a8 <b>Ralph Auto-Flatten Triggered</b>\n\n"
            f"Strategy id: {strategy.id}\n"
            f"Follower account: {follower_account}\n"
            f"Instrument: {instrument}\n"
            f"Follower position: {follower_pos:+d}\n"
            f"Action: {result_label}\n\n"
            "Verify the follower account on broker UI — closeposition is fire-and-forget."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                delivered = True
        except Exception as e:
            log.warning("telegram_auto_flatten_alert_failed: %s", str(e))
        record_fire(
            "auto_flatten", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_copy_episode_missed_roundtrip(
        self,
        strategy: "LiveStrategy",
        episode: CopyEpisode,
    ) -> None:
        """Page a durable #1659 copy episode through the audited chokepoint."""
        alert_type = episode.state
        subject = episode.route.alert_subject
        instrument = (
            getattr(strategy, "live_instrument_id", None)
            or getattr(strategy, "instrument_id", "unknown")
        )
        escaped_strategy_id = html.escape(str(strategy.id))
        escaped_source = html.escape(episode.route.source_account)
        escaped_follower = html.escape(episode.route.follower_account)
        escaped_contract = html.escape(episode.route.canonical_contract)
        escaped_instrument = html.escape(str(instrument))
        escaped_trade_id = html.escape(episode.route.source_trade_id)
        if not _should_alert_for_strategy(strategy):
            record_fire(
                alert_type, subject,
                severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                alert_type, subject,
                severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        message = (
            f"🚨 <b>CRITICAL — Follower Copy Episode {html.escape(episode.state)}</b>\n\n"
            f"Strategy id: {escaped_strategy_id}\n"
            f"Source account: {escaped_source}\n"
            f"Follower account: {escaped_follower}\n"
            f"Contract: {escaped_contract}\n"
            f"Instrument: {escaped_instrument}\n"
            f"Source trade: {escaped_trade_id}\n"
            f"Source entry: {episode.source_entry_at.isoformat()}\n"
            f"Source exit: {episode.source_exit_at.isoformat() if episode.source_exit_at else 'unobserved'}\n\n"
            "New source entries for this exact route are halted. Exits and protection remain available. "
            "A documented verified rearm is required."
        )
        delivered = False
        try:
            import httpx
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    url,
                    json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"},
                )
                response.raise_for_status()
                delivered = True
        except Exception as exc:
            log.warning("telegram_follower_missed_roundtrip_alert_failed: %s", exc)
        record_fire(
            alert_type, subject,
            severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE,
            delivered=delivered, message=message,
        )

    async def _notify_copy_leg_halt(
        self,
        strategy: "LiveStrategy",
        follower_account: str,
        streak: int,
        halted: bool,
    ) -> None:
        """Issue #1432: page copy-leg halt state changes without blocking trading."""
        instrument = strategy.live_instrument_id or strategy.instrument_id
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=follower_divergence_halt "
                "strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            self._record_rejection_event(
                event_type="follower_divergence_halt",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=follower_account,
                instrument=instrument,
                reason="consecutive_unresolved_divergence" if halted else "divergence_resolved",
                action_taken="alert_skipped_forward_test",
            )
            record_fire(
                "copy_leg_halt", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if halted else SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            self._record_rejection_event(
                event_type="follower_divergence_halt",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=follower_account,
                instrument=instrument,
                reason="consecutive_unresolved_divergence" if halted else "divergence_resolved",
                action_taken="alert_skipped_no_telegram",
            )
            record_fire(
                "copy_leg_halt", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if halted else SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        strategy_name = self._strategy_names.get(
            strategy.strategy_type_id, strategy.strategy_type_id
        )
        if halted:
            msg = (
                "\U0001f6a8 <b>CRITICAL — Copy-Leg Halted</b>\n\n"
                f"Strategy: {strategy_name} (id={strategy.id})\n"
                f"Sim account: {strategy.broker_account_name}\n"
                f"Follower account: {follower_account}\n"
                f"Instrument: {instrument}\n"
                f"Unresolved fired-alert streak: {streak}\n\n"
                "NEW source entries are halted. The follower is probably disconnected "
                "or missing from the NT Copier's per-instrument list — check its "
                "connection on <code>nt-windows</code>, then the copier instrument "
                "selection (gotcha #103 / issue #1243). New entries resume "
                "automatically once the divergence resolves. Set "
                "RALPH_FOLLOWER_DIVERGENCE_HALT_STREAK=0 to disable this halt."
            )
        else:
            msg = (
                "✅ <b>Ralph Copy-Leg Halt Cleared</b>\n\n"
                f"Strategy: {strategy_name} (id={strategy.id})\n"
                f"Sim account: {strategy.broker_account_name}\n"
                f"Resolved follower account(s): {follower_account}\n"
                f"Instrument: {instrument}\n\n"
                "The follower divergence resolved; new source entries are re-enabled."
            )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                delivered = True
        except Exception as e:
            log.warning("telegram_copy_leg_halt_alert_failed: %s", str(e))
        record_fire(
            "copy_leg_halt", f"{strategy.id}:{follower_account}", severity=SEVERITY_CRITICAL if halted else SEVERITY_INFO, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        self._record_rejection_event(
            event_type="follower_divergence_halt",
            strategy_id=strategy.id,
            sim_account=strategy.broker_account_name,
            follower_account=follower_account,
            instrument=instrument,
            reason="consecutive_unresolved_divergence" if halted else "divergence_resolved",
            action_taken="telegram_sent_halt" if halted else "telegram_sent_halt_cleared",
        )

    async def _notify_ibkr_stuck(self, age_seconds: float, failures: int) -> None:
        """V4.1.10: Telegram alert when the IBKR feed has been disconnected
        for >2 minutes with active reconnect failures.

        Fires once per stuck episode (deduped via self._ibkr_alert_sent).
        Paired with _notify_ibkr_recovered() which resets the flag.
        """
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "ibkr_stuck", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        minutes = int(age_seconds / 60)
        msg = (
            "\u26a0\ufe0f <b>Ralph IBKR Feed Stuck</b>\n\n"
            f"Last successful connect: {minutes}m ago\n"
            f"Consecutive failures: {failures}\n"
            f"Auto-recovery will trigger at 5 failures (~5 min).\n"
            f"No signals will be generated until the feed recovers."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_ibkr_stuck_alert_failed: %s", str(e))
        record_fire(
            "ibkr_stuck", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_ibkr_recovered(self) -> None:
        """V4.1.10: Telegram notice when the IBKR feed reconnects after a stuck episode."""
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "ibkr_recovered", "-", severity=SEVERITY_INFO, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = "\u2705 <b>Ralph IBKR Feed Recovered</b>\n\nSignals resuming normally."
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_ibkr_recovered_failed: %s", str(e))
        record_fire(
            "ibkr_recovered", "-", severity=SEVERITY_INFO, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _check_ibkr_stuck_state(self) -> None:
        """Track one IBKR stuck episode and page only after recovery grace.

        The grace clock begins on first *observed stuck state*, not at the last
        successful connection. That distinction prevents an expected weekend
        disconnect age from causing an immediate page when the first reconnect
        attempt begins. Recovery inside the threshold is log-only; recovery
        after a sustained episode retains the existing recovery notification.
        """
        from src.config import get_settings

        since_last = self.md_feed.seconds_since_last_connect()
        failures = self.md_feed.consecutive_connect_failures()
        now_mono = _time_mod.monotonic()

        if since_last is not None and since_last > 120 and failures > 0:
            if self._ibkr_stuck_detected_at is None:
                self._ibkr_stuck_detected_at = now_mono
                log.warning(
                    "ibkr_feed_stuck_detected: %.0fs since last connect, %d "
                    "consecutive failures — allowing auto-recovery grace",
                    since_last, failures,
                )

            threshold = max(
                0,
                int(get_settings().ralph_ibkr_stuck_recovery_threshold_seconds),
            )
            stuck_for = now_mono - self._ibkr_stuck_detected_at
            if not self._ibkr_alert_sent and stuck_for >= threshold:
                log.warning(
                    "ibkr_feed_stuck: %.0fs since last connect, %d consecutive "
                    "failures, observed stuck for %.0fs (threshold=%ds)",
                    since_last, failures, stuck_for, threshold,
                )
                await self._notify_ibkr_stuck(since_last, failures)
                self._ibkr_alert_sent = True
            return

        if since_last is not None and since_last < 60 and failures == 0:
            if self._ibkr_stuck_detected_at is not None:
                if self._ibkr_alert_sent:
                    log.info("ibkr_feed_recovered: resuming normal operation")
                    await self._notify_ibkr_recovered()
                else:
                    log.info(
                        "ibkr_feed_auto_recovered_within_threshold: no page sent"
                    )
            self._ibkr_alert_sent = False
            self._ibkr_stuck_detected_at = None

    async def _check_dark_instruments(self) -> None:
        """issue #448: heartbeat-hosted dark-instrument watchdog. DETECTION + RECOVERY.

        For each ENABLED LIVE (non-bench) strategy's instrument, checks whether
        the newest bar timestamp from md_feed is ADVANCING. If an instrument's
        newest bar has not advanced for >DARK_THRESHOLD during the strategy's
        session window (and outside CME maintenance): Telegram-alerts (Layer 1
        detection) AND fires a cooldown-gated resubscribe (Layer 2 recovery, via
        _recover_dark_instrument). This is the duplicate-bar / dropped-
        subscription dark mode that get_stale_instruments (which only iterates
        the feed's own _history_complete set, keyed on tick-receipt / bar-
        presence rather than bar advancement) silently misses — see MNQ
        2026-06-01.

        Recovery is feed-level only: never disables a strategy, never touches a
        position. The caller wraps this in try/except; it also guards its own
        md_feed reads (and the recovery helper guards itself) so a single bad
        instrument cannot abort the pass.
        """
        now_et = datetime.now(ET)
        # Skip CME daily maintenance (17:00–18:00 ET) — bars legitimately halt.
        if now_et.hour == 17:
            return

        now_mono = _time_mod.monotonic()
        DARK_THRESHOLD = 600.0  # 10 min with no NEW bar during session = dark

        # instrument_id -> [affected live-strategy display names], only for
        # enabled non-bench strategies whose trading session is currently active.
        # Uses SessionConfig.is_active() (the canonical accessor — handles the
        # overnight wrap and trading-days; GOTCHA #48: LiveStrategy has no
        # session_start/session_end attrs, the window lives in s.session).
        watch: dict[str, list[str]] = {}
        for s in self.strategies:
            acct = (s.broker_account_name or "").strip().lower()
            if acct.startswith(_FWD_TEST_PREFIX):
                continue  # bench / forward-test seat — never alerts (mirrors _should_alert_for_strategy)
            if not (s.session and s.session.is_active(now_et)):
                continue  # outside this strategy's session — bars may legitimately lag
            instr = s.live_instrument_id or s.instrument_id
            watch.setdefault(instr, []).append(s.winner_name or str(s.id))

        for instr, names in watch.items():
            try:
                bars = self.md_feed.get_bars(instr, limit=1)
            except Exception:
                bars = None
            newest = None
            if bars is not None and not bars.empty:
                newest = bars.index[-1]

            prev = self._dark_watch.get(instr)
            advancing = newest is not None and (
                prev is None or prev[0] is None or newest > prev[0]
            )
            if advancing:
                self._dark_watch[instr] = (newest, now_mono)
                # Bars are flowing again — clear any recovery-failure streak so a
                # future dark episode starts the escalation counter fresh.
                if hasattr(self, "_dark_recovery_failures"):
                    self._dark_recovery_failures.pop(instr, None)
                if instr in self._dark_watch_active:
                    self._dark_watch_active.discard(instr)
                    try:
                        from src.live._alert_dedup import acknowledge
                        await acknowledge("instrument_dark", instr)
                    except Exception:
                        pass
                continue

            # newest is frozen (or no bars at all) — start/continue the dark clock.
            if prev is None:
                self._dark_watch[instr] = (newest, now_mono)
                continue
            stall = now_mono - prev[1]
            if stall >= DARK_THRESHOLD:
                self._dark_watch_active.add(instr)
                minutes = int(stall / 60)
                log.warning(
                    "instrument_dark_detected: instrument=%s minutes=%d strategies=%s",
                    instr, minutes, ",".join(names),
                )
                await self._notify_instrument_dark(instr, minutes, names)
                # issue #448 Layer 2: RECOVERY. The advancing-bar signal that
                # detected the dark instrument also drives a cooldown-gated,
                # fully-guarded resubscribe. This is the ONLY recovery path keyed
                # on bar ADVANCEMENT — get_stale_instruments (tick-receipt / bar-
                # presence) missed MNQ 2026-06-01 because a duplicate-bar dribble
                # kept its freshness markers alive. Feed-level op only: never
                # disables a strategy, never touches a position.
                await self._recover_dark_instrument(instr)

    async def _recover_dark_instrument(self, instrument_id: str) -> None:
        """issue #448 Layer 2: cooldown-gated resubscribe for a dark instrument.

        Called from _check_dark_instruments when an enabled LIVE strategy's
        instrument has stopped advancing bars during its session. Promotes the
        dark watchdog from detection-only to detection + RECOVERY.

        Safety contract:
          - Kill-switch: ralph_dark_instrument_recovery_enabled (default True).
            When False, detection/alerting still fire; this method is a no-op.
          - Cooldown: reuses the SHARED _watchdog_resubscribe_last_at ledger +
            ralph_watchdog_resubscribe_cooldown_seconds so the dark-path and the
            get_stale_instruments stale-path never double-resubscribe the same
            instrument within one cooldown window (no IB Gateway thrash). The
            ledger is written BEFORE the await so a slow resubscribe cannot
            re-enter and stack a second attempt.
          - Fully guarded: every exception is swallowed + logged; recovery can
            never abort the dark pass, the heartbeat, or the trading loop.
          - Feed-level only: md_feed.resubscribe_instrument cancels + re-requests
            the bar subscription. It never disables a strategy or touches a
            position (existing bars are kept as fallback until fresh ones arrive).
        """
        try:
            from src.config import get_settings
            settings = get_settings()
            if not getattr(settings, "ralph_dark_instrument_recovery_enabled", True):
                return
            cooldown = int(getattr(
                settings, "ralph_watchdog_resubscribe_cooldown_seconds", 300,
            ))
        except Exception as e:
            log.error("instrument_dark_recovery_settings_error: %s", str(e))
            return

        # Shared cooldown ledger — same dict the get_stale_instruments watchdog
        # path uses (lazily created there too via hasattr).
        if not hasattr(self, "_watchdog_resubscribe_last_at"):
            self._watchdog_resubscribe_last_at: dict[str, float] = {}
        now_mono = _time_mod.monotonic()
        last = self._watchdog_resubscribe_last_at.get(instrument_id, 0.0)
        if last and (now_mono - last) < cooldown:
            log.debug(
                "instrument_dark_recovery_cooldown: instrument=%s remaining=%.0fs",
                instrument_id, cooldown - (now_mono - last),
            )
            return

        # Write the ledger BEFORE the await so a slow/looping resubscribe cannot
        # re-enter and stack a second attempt within the cooldown window (mirrors
        # the get_stale_instruments watchdog path).
        self._watchdog_resubscribe_last_at[instrument_id] = now_mono
        if not hasattr(self, "_dark_recovery_failures"):
            self._dark_recovery_failures: dict[str, int] = {}

        ok = False
        try:
            # Bound the per-instrument resubscribe — IB Gateway can hang on a
            # half-open socket, and this await runs inside the heartbeat
            # coroutine. An UNBOUNDED await here would stall the heartbeat and
            # let the watchdog SIGTERM the whole executor (silent-failure-hunter
            # PR #474 HIGH). 15s mirrors the pre-export resubscribe sibling.
            ok = await asyncio.wait_for(
                self.md_feed.resubscribe_instrument(instrument_id),
                timeout=15,
            )
        except asyncio.TimeoutError:
            log.error(
                "instrument_dark_resubscribe_timeout: instrument=%s timeout=15s",
                instrument_id,
            )
        except Exception as e:
            log.error(
                "instrument_dark_recovery_error: instrument=%s error=%s",
                instrument_id, str(e),
            )

        if ok:
            self._dark_recovery_failures.pop(instrument_id, None)
            log.warning(
                "instrument_dark_resubscribed: instrument=%s — Layer 2 recovery fired",
                instrument_id,
            )
            return

        # Recovery did NOT succeed (False / timeout / exception). The hourly
        # detection alert already says "dark"; escalate separately once the
        # auto-heal has demonstrably failed N consecutive times so a persistent
        # failure doesn't sit silent behind a log.error for an hour
        # (silent-failure-hunter PR #474 HIGH). Counter clears on a successful
        # resubscribe (above) or when the instrument starts advancing again
        # (_check_dark_instruments advancing branch).
        fails = self._dark_recovery_failures.get(instrument_id, 0) + 1
        self._dark_recovery_failures[instrument_id] = fails
        log.error(
            "instrument_dark_resubscribe_failed: instrument=%s consecutive=%d — retry after cooldown",
            instrument_id, fails,
        )
        if fails >= _DARK_RECOVERY_ESCALATE_AFTER:
            await self._notify_dark_recovery_failing(instrument_id, fails)

    async def _notify_dark_recovery_failing(self, instrument: str, consecutive: int) -> None:
        """issue #448 Layer 2: escalation Telegram when auto-recovery (resubscribe)
        for a dark instrument has failed ``consecutive`` times in a row. Distinct
        from the detection alert (which says the instrument is dark): this says the
        self-heal is NOT recovering the feed and a human should intervene. Deduped
        60-min, keyed on the full instrument id (consistent with the detection
        alert) so mini/micro siblings cannot cross-suppress.
        """
        from src.live._alert_dedup import should_fire
        if not await should_fire("instrument_dark_recovery_failing", instrument, window_minutes=60):
            record_fire(
                "instrument_dark_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "instrument_dark_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        root = instrument.split(".")[0]
        msg = (
            "🛠️ <b>Ralph Dark-Instrument Recovery FAILING</b>\n\n"
            f"<b>{root}</b> — auto-resubscribe failed {consecutive}× in a row\n"
            f"The dark-instrument self-heal is not recovering the feed.\n"
            f"Manual intervention likely needed — check IBKR Gateway / line limit."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_dark_recovery_failing_failed: %s", str(e))
        record_fire(
            "instrument_dark_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _recover_stale_instrument(self, instrument_id: str) -> bool:
        """PR #623: bounded resubscribe + escalation for a stale-bar instrument.
        Sibling of _recover_dark_instrument, extracted from _feed_recovery_loop so
        it is unit-testable. Writes the shared cooldown ledger BEFORE the await,
        bounds the resubscribe at 15s (so one hung half-open IB socket can't stall
        recovery for the OTHER stale instruments), and escalates via
        _notify_stale_recovery_failing after _DARK_RECOVERY_ESCALATE_AFTER
        consecutive failures — a half-open gateway reads isConnected()=True so the
        ibkr_feed_stuck check never catches it, and the bounded await no longer
        SIGTERM-loops the executor, so this escalation is the only remaining alarm.
        Returns True on a successful resubscribe.
        """
        if not hasattr(self, "_watchdog_resubscribe_last_at"):
            self._watchdog_resubscribe_last_at: dict[str, float] = {}
        if not hasattr(self, "_stale_resubscribe_failures"):
            self._stale_resubscribe_failures: dict[str, int] = {}
        # Ledger BEFORE the await so a slow/looping resubscribe can't re-enter
        # within the cooldown window (mirrors _recover_dark_instrument).
        self._watchdog_resubscribe_last_at[instrument_id] = _time_mod.monotonic()
        _ok = False
        try:
            _ok = await asyncio.wait_for(
                self.md_feed.resubscribe_instrument(instrument_id),
                timeout=15,
            )
        except asyncio.TimeoutError:
            log.error(
                "ibkr_watchdog_resubscribe_timeout: instrument=%s timeout=15s",
                instrument_id,
            )
        except Exception as _re:
            # Per-instrument guard so one odd resubscribe error doesn't abort
            # recovery for the rest of the stale batch (mirrors the dark path).
            log.error(
                "ibkr_watchdog_resubscribe_error: instrument=%s error=%s",
                instrument_id, str(_re),
            )
        if _ok:
            self._stale_resubscribe_failures.pop(instrument_id, None)
            log.info(
                "ibkr_watchdog_resubscribed: instrument=%s stale_age>=300s",
                instrument_id,
            )
            return True
        _fails = self._stale_resubscribe_failures.get(instrument_id, 0) + 1
        self._stale_resubscribe_failures[instrument_id] = _fails
        log.error(
            "ibkr_watchdog_resubscribe_failed: instrument=%s consecutive=%d",
            instrument_id, _fails,
        )
        if _fails >= _DARK_RECOVERY_ESCALATE_AFTER:
            await self._notify_stale_recovery_failing(instrument_id, _fails)
        return False

    async def _check_feed_wide_blackout(self) -> None:
        """issue #888: escalate a FEED-WIDE dark feed to a forced full IB reconnect.

        The per-instrument resubscribe paths (get_stale_instruments →
        _recover_stale_instrument, dark-watchdog → _recover_dark_instrument) re-run
        reqHistoricalData, which returns the STALE historical snapshot and logs
        ``ibkr_resubscribed`` "success" even when IB's market-data farm connection has
        wedged and keepUpToDate never resumes (the API socket stays isConnected()=True,
        so connect()'s own reconnect path never fires and ibkr_feed_stuck never trips).
        When that happens FEED-WIDE — every instrument that should be delivering data
        goes dark at once and stays dark across resubscribe attempts — the only proven
        recovery is a full reconnect (md_feed.force_reconnect), the in-process
        equivalent of a ralph-live restart. This is the escalation the 2026-07-03
        5.5-hour blackout (#888) lacked.

        Guards (all must hold to force a reconnect):
          - CME Globex OPEN (cme_globex_open) — a closed market (weekend, overnight,
            daily 16:55-18:05 ET maintenance halt) legitimately delivers no data, so a
            reconnect there would only thrash IB Gateway. This is the SAME gate every
            sibling feed-health path uses. KNOWN RESIDUAL: cme_globex_open does not
            model CME holiday EARLY-CLOSES (e.g. 2026-07-03) or unmodeled full-closure
            weekdays, so a forced reconnect can fire on such a day — but the per-episode
            cap (below) bounds it to max_per_episode reconnects (default 2), which is
            harmless (data-only feed, no new positions open on stale bars). Modelling
            early-closes belongs to the #886/#910 holiday-calendar family, not here.
          - Per-episode reconnect CAP (max_per_episode): at most N forced reconnects per
            continuous feed-wide-dark episode. A real transient farm-drop recovers within
            1-2 reconnects; beyond that more re-drops don't help (upstream outage) — the
            standing per-instrument alarms + this page cover it. Reset when the feed
            recovers.
          - EVERY expected-live instrument (enabled non-bench strategy with an ACTIVE
            session) is dark, AND there are >= min_instruments of them. A single dark
            instrument is a per-instrument subscription drop the resubscribe paths own;
            simultaneous feed-wide darkness is the farm-connection-drop signature.
          - The feed-wide-dark episode has persisted >= reconnect_after seconds, so a
            per-instrument resubscribe has had a full confirmation window (a live
            resubscribe restores 1-min bars within ~1-2 min).
          - No forced reconnect within reconnect_cooldown seconds (a reconnect's own
            re-establish window keeps the feed dark; don't re-drop before it recovers).

        Feed-level only: never disables a strategy, never touches a position. Fully
        guarded by the caller; also guards its own md_feed reads.
        """
        from src.config import get_settings

        now_et = datetime.now(ET)
        # Closed market → no data expected. Disarm the episode so a fresh one after
        # re-open counts cleanly, and never reconnect while closed.
        if not cme_globex_open(now_et):
            self._disarm_feed_wide()
            return

        settings = get_settings()
        stale_threshold = int(getattr(settings, "ralph_feed_wide_stale_threshold_seconds", 300))
        reconnect_after = int(getattr(settings, "ralph_feed_wide_reconnect_after_seconds", 180))
        reconnect_cooldown = int(getattr(settings, "ralph_feed_wide_reconnect_cooldown_seconds", 600))
        min_instruments = int(getattr(settings, "ralph_feed_wide_reconnect_min_instruments", 2))
        # PR #912 review (Forge HIGH): cap forced reconnects per feed-wide-dark
        # EPISODE. cme_globex_open does not model CME holiday early-closes (e.g.
        # 2026-07-03) or unmodeled full-closure weekdays, so on such a day sessions
        # read active while the market is legitimately closed → every in-session
        # instrument legitimately stale. Without a cap the escalation would re-drop the
        # IB connection once per cooldown across the whole session window (~17×),
        # thrashing IB Gateway with a clientId-slot-wedge risk. A real transient
        # farm-drop recovers within 1-2 full reconnects; if it does not, more re-drops
        # won't help (upstream outage) — fall through to the existing
        # _notify_stale_recovery_failing / ibkr_feed_stuck alarms + the page below.
        # (A calendar gate is deliberately NOT used: is_trading_day is calendar-day
        # based and would wrongly suppress legitimate Sunday-evening / overnight
        # sessions that span a non-trading calendar day. The cap bounds the residual
        # calendar-independently. Modelling early-closes belongs to the #886/#910
        # holiday-calendar family, not here.)
        max_per_episode = int(getattr(settings, "ralph_feed_wide_reconnect_max_per_episode", 2))

        # Expected-live instruments: enabled non-bench strategies whose trading session
        # is currently active (mirrors _check_dark_instruments' watch-set construction —
        # GOTCHA #48: the window lives in s.session, not on LiveStrategy directly). Keyed
        # on the BASE instrument_id — the feed is seeded via set_instruments() on
        # {s.instrument_id} (base ids; the discovery/signal instrument), so
        # get_stale_instruments returns base ids. Using live_instrument_id (the mini/
        # micro EXECUTION contract for a remapped seat) would make expected.issubset(stale)
        # permanently False whenever a remapped seat is enabled → escalation disarmed
        # portfolio-wide (PR #912 review, Forge MED namespace mask).
        expected: set[str] = set()
        for s in self.strategies:
            acct = (s.broker_account_name or "").strip().lower()
            if acct.startswith(_FWD_TEST_PREFIX):
                continue  # bench / forward-test seat — never drives a live reconnect
            if not (s.session and s.session.is_active(now_et)):
                continue  # outside this strategy's session — bars may legitimately lag
            expected.add(s.instrument_id)

        if len(expected) < min_instruments:
            # Too few active instruments to distinguish a farm-drop from a normal
            # single-instrument drop — leave recovery to the per-instrument resubscribe.
            self._disarm_feed_wide()
            return

        try:
            stale = set(self.md_feed.get_stale_instruments(max_age_seconds=stale_threshold))
        except Exception as e:
            log.error("feed_wide_blackout_stale_check_error: %s", str(e))
            return

        now_mono = _time_mod.monotonic()
        feed_wide = expected.issubset(stale)  # EVERY expected-live instrument dark

        if not feed_wide:
            # At least one expected instrument is delivering data — not a farm-wide drop.
            # This also ends the episode: a recovered feed resets the per-episode cap.
            self._disarm_feed_wide()
            return

        # Feed-wide dark. Start / continue the episode clock.
        if self._feed_wide_dark_since is None:
            self._feed_wide_dark_since = now_mono
            log.warning(
                "feed_wide_blackout_detected: instruments=%s — arming forced-reconnect "
                "escalation (fires after %ds if still feed-wide dark)",
                ",".join(sorted(expected)), reconnect_after,
            )
            return

        dark_for = now_mono - self._feed_wide_dark_since
        if dark_for < reconnect_after:
            return  # still inside the resubscribe confirmation window

        # Per-episode cap: once we've force-reconnected max_per_episode times without the
        # feed recovering, stop re-dropping (a legitimate closure or an upstream outage —
        # more reconnects won't help). The episode's page already fired; the standing
        # per-instrument alarms remain. Count resets only when the feed recovers (the
        # not-feed-wide branch above → _disarm_feed_wide).
        if self._feed_wide_reconnect_count >= max_per_episode:
            return

        # Cooldown: a prior forced reconnect is still re-establishing (feed stays dark
        # meanwhile) — don't re-drop before it has had time to recover.
        if (
            self._feed_wide_reconnect_last_at
            and (now_mono - self._feed_wide_reconnect_last_at) < reconnect_cooldown
        ):
            return

        log.error(
            "feed_wide_blackout_escalation: %d instrument(s) dark feed-wide for %.0fs "
            "(per-instrument resubscribe ineffective) — forcing full IB reconnect "
            "(attempt %d/%d this episode). instruments=%s",
            len(expected), dark_for, self._feed_wide_reconnect_count + 1,
            max_per_episode, ",".join(sorted(expected)),
        )
        dropped = False
        try:
            dropped = self.md_feed.force_reconnect(reason="feed_wide_blackout")
        except Exception as e:
            log.error("feed_wide_force_reconnect_error: %s", str(e))
        # Stamp the cooldown + increment the episode count BEFORE the notify await so a
        # slow Telegram send cannot re-enter this branch. Do NOT reset _feed_wide_dark_since
        # here — the episode stays OPEN across cooldown windows so the per-episode cap
        # holds; it clears only when the feed recovers (_disarm_feed_wide).
        self._feed_wide_reconnect_last_at = now_mono
        self._feed_wide_reconnect_count += 1
        await self._notify_feed_wide_reconnect(sorted(expected), int(dark_for), dropped)

    def _disarm_feed_wide(self) -> None:
        """PR #912: end the current feed-wide-blackout episode. Clears both the episode
        clock and the per-episode forced-reconnect counter so a fresh episode (after the
        feed recovers, the market closes, or too few instruments are active) starts a
        clean count."""
        self._feed_wide_dark_since = None
        self._feed_wide_reconnect_count = 0

    async def _notify_feed_wide_reconnect(
        self, instruments: list[str], dark_seconds: int, dropped: bool
    ) -> None:
        """issue #888: deduped Telegram page when a feed-wide blackout forced a full IB
        reconnect. Suppressed while Globex is closed (the caller already gates on it;
        the guard here keeps a direct call safe). Mirrors the sibling notify helpers,
        including the httpx 4xx/5xx status check (#620 review-gate finding — httpx does
        not raise on error responses, so a bad token/chat_id is otherwise swallowed)."""
        if not cme_globex_open(datetime.now(_SESSION_ET)):
            record_fire(
                "feed_wide_reconnect", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.live._alert_dedup import should_fire
        if not await should_fire("feed_wide_reconnect", "all", window_minutes=30):
            record_fire(
                "feed_wide_reconnect", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "feed_wide_reconnect", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        action = (
            "dropped IB connection — full re-subscribe in flight"
            if dropped
            else "connection already down — reconnect in flight"
        )
        msg = (
            "🔌 <b>Ralph IBKR feed-wide blackout — forced reconnect (#888)</b>\n\n"
            f"All {len(instruments)} in-session instrument(s) went dark for "
            f"~{dark_seconds}s with per-instrument resubscribe ineffective.\n"
            f"Action: {action}.\n"
            f"instruments: {', '.join(instruments)}\n\n"
            "If bars do not resume within ~2 min, restart ralph-live."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}
                )
                delivered = True
                if resp.status_code >= 400:
                    delivered = False
                    log.warning(
                        "telegram_feed_wide_reconnect_http_%d: %s",
                        resp.status_code, resp.text[:200],
                    )
        except Exception as e:
            log.warning("telegram_feed_wide_reconnect_failed: %s", str(e))
        record_fire(
            "feed_wide_reconnect", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    def _on_critical_task_done(self, name: str, task: "asyncio.Task") -> None:
        """PR #623: done-callback for the heartbeat / feed-recovery tasks. A task
        ending UNEXPECTEDLY (an exception escaping its while/try, NOT a cancel
        during stop() and NOT a clean return on self.running=False) means a core
        safety loop is gone for the process lifetime. Surface it loudly — CRITICAL
        log + a non-blocking Telegram page — rather than letting it vanish (the
        implicit coupling that used to expose this died with the loop split).
        Sync (asyncio requires the callback be sync); the page is scheduled via
        ensure_future so it cannot block the event loop.
        """
        if task.cancelled():
            return  # expected during stop()
        exc = task.exception()
        if exc is None:
            return  # clean exit (self.running went False)
        log.critical(
            "critical_task_exited: task=%s error=%r — safety loop is DOWN",
            name, exc,
        )
        try:
            asyncio.ensure_future(self._notify_critical_task_down(name, repr(exc)))
        except Exception as e:
            log.error(
                "critical_task_down_notify_schedule_failed: task=%s error=%s",
                name, str(e),
            )

    async def _notify_critical_task_down(self, name: str, error: str) -> None:
        """PR #623: deduped page when a heartbeat/feed-recovery task has died."""
        from src.live._alert_dedup import should_fire
        if not await should_fire("critical_task_down", name, window_minutes=60):
            record_fire(
                "critical_task_down", name, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "critical_task_down", name, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            "🚨 <b>Ralph executor safety loop DOWN</b>\n\n"
            f"The <b>{name}</b> task exited unexpectedly and is not running.\n"
            f"error: {error}\n"
            f"Restart ralph-live — feed recovery / liveness is degraded."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_critical_task_down_failed: %s", str(e))
        record_fire(
            "critical_task_down", name, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_exit_attribution_collision(
        self, collisions: dict[tuple[str, str], list[int]]
    ) -> None:
        """#708: page when ≥2 enabled seats share a broker account + base instrument,
        making the non-position-scoped exit-fill lookup's neighbour misattribution
        reachable. Deduped (per collision-key set) so a restart loop doesn't spam."""
        from src.live._alert_dedup import should_fire
        key = ",".join(f"{a}:{b}" for a, b in sorted(collisions.keys()))
        if not await should_fire("exit_attribution_collision", key, window_minutes=360):
            record_fire(
                "exit_attribution_collision", key, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "exit_attribution_collision", key, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        lines = "\n".join(
            f"• <b>{a}</b> / {b}: seats {sorted(ids)}"
            for (a, b), ids in sorted(collisions.items())
        )
        msg = (
            "🚨 <b>Exit-fill attribution collision (#708)</b>\n\n"
            "Two or more enabled seats share the same broker account + base instrument. "
            "The exit-fill lookup matches nt_executions by account+instrument+side+time, "
            "NOT by position id, so a neighbour strategy's fill could be misattributed "
            "into the wrong position's realized P&L.\n\n"
            f"{lines}\n\n"
            "Booking now DEFERS to the passed price for these seats (no misattribution, "
            "reduced fidelity). Add position-scoped fill attribution before relying on "
            "broker exit fills on a shared account+instrument."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_exit_attribution_collision_failed: %s", str(e))
        record_fire(
            "exit_attribution_collision", key, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_flatten_cross_close_blocked(
        self, strategy: "LiveStrategy", ct_instrument: str, source: str
    ) -> None:
        """#906 (P2): page when a safety flatten was REFUSED because ≥2 seats share
        the broker account + base instrument, so an account-wide `closeposition`
        would cross-close a sibling's live position. Deduped (per account+base key)
        so a 5s/300s retry loop doesn't spam.

        #1871: strategy-bound like every other `_notify_*` path — forward-test
        (SimRalph-*) rows suppress before BOTH creds-check and dedup (#239
        doctrine: SimRalph has zero real-money exposure; the CRITICAL log at the
        call site is the durable record), and the creds-check runs before dedup
        (#231 M2) so a silent no-op run can never burn the dedup window."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=flatten_cross_close_blocked strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            return
        from src.live._alert_dedup import should_fire
        acct = (strategy.broker_account_name or "").strip().lower()
        base = (ct_instrument or "").replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
        if not await should_fire("flatten_cross_close_blocked", f"{acct}:{base}", window_minutes=360):
            record_fire(
                "flatten_cross_close_blocked", f"{acct}:{base}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            "🚨 <b>Flatten refused — cross-close risk (#906)</b>\n\n"
            f"A <b>{source}</b> safety flatten for strategy {strategy.id} on "
            f"<b>{strategy.broker_account_name}</b> / {ct_instrument} was REFUSED: "
            "≥2 loaded seats share this broker account + instrument, so an account-wide "
            "<code>closeposition</code> would cross-close a sibling seat's live position.\n\n"
            "The position was left as-is and the order kept pending (post-session). "
            "Diversification doctrine forbids two seats on one PA account+instrument — "
            "resolve the shared-account config, then flatten manually if needed."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_flatten_cross_close_blocked_failed: %s", str(e))
        record_fire(
            "flatten_cross_close_blocked", f"{acct}:{base}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_post_session_flatten_stuck(
        self, strategy: "LiveStrategy", ct_instrument: str, consecutive_failures: int
    ) -> None:
        """#906/PR#916: page when a post-session safety flatten has FAILED
        `_POST_SESSION_FLATTEN_ALERT_AFTER`+ consecutive ticks. The order is kept
        pending and retried every 5s, but a persistent broker/webhook outage would
        otherwise retry silently while a real position stays open outside RTH.
        Deduped (per account+base key) so the 5s retry loop doesn't spam.

        #1871: same #239/#231 M2 ordering as `_notify_flatten_cross_close_blocked`
        — forward-test (SimRalph-*) rows suppress before creds-check and dedup,
        and the creds-check runs before dedup so a silent no-op run can never
        burn the dedup window."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=post_session_flatten_stuck strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            return
        from src.live._alert_dedup import should_fire
        acct = (strategy.broker_account_name or "").strip().lower()
        base = (ct_instrument or "").replace(".v.0", "").replace(" ", "").split(" ")[0].lower()
        if not await should_fire("post_session_flatten_stuck", f"{acct}:{base}", window_minutes=30):
            record_fire(
                "post_session_flatten_stuck", f"{acct}:{base}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            "🚨 <b>Post-session flatten STUCK (#906)</b>\n\n"
            f"Strategy {strategy.id} on <b>{strategy.broker_account_name}</b> / {ct_instrument}: "
            f"the post-session safety flatten has failed <b>{consecutive_failures}</b> consecutive "
            "ticks. The order is kept pending and retried every 5s, but a real position may be "
            "open outside RTH.\n\n"
            "Check CrossTrade/NinjaTrader connectivity and flatten manually if the position is live."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_post_session_flatten_stuck_failed: %s", str(e))
        record_fire(
            "post_session_flatten_stuck", f"{acct}:{base}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_recovery_loop_stalled(self, age_seconds: float) -> None:
        """PR #623: deduped page when _feed_recovery_loop has stopped completing
        cycles (hung await) for longer than _RECOVERY_STALL_WARN_SECONDS. The
        heartbeat stays alive (so #203 won't restart), but feed recovery is
        paused — surface it so a wedged recovery loop isn't a log-only event."""
        from src.live._alert_dedup import should_fire
        if not await should_fire("recovery_loop_stalled", "feed_recovery", window_minutes=60):
            record_fire(
                "recovery_loop_stalled", "feed_recovery", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "recovery_loop_stalled", "feed_recovery", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            "🛠️ <b>Ralph feed-recovery loop STALLED</b>\n\n"
            f"No recovery cycle completed in {age_seconds:.0f}s.\n"
            f"Liveness heartbeat is unaffected, but stale/dark-bar recovery is paused.\n"
            f"Check IBKR Gateway; consider restarting ralph-live."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_recovery_loop_stalled_failed: %s", str(e))
        record_fire(
            "recovery_loop_stalled", "feed_recovery", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_stale_recovery_failing(self, instrument: str, consecutive: int) -> None:
        """PR #623: escalation Telegram when the V4.1.5 stale-bar resubscribe has
        failed ``consecutive`` times in a row. Sibling of
        _notify_dark_recovery_failing. Needed because (a) the bounded resubscribe
        await no longer SIGTERM-loops the executor — so a persistently-dead feed
        would otherwise rot silently behind a log.error — and (b) a half-open IB
        Gateway socket reads as isConnected()=True, so the ibkr_feed_stuck alert
        cannot catch it. Deduped 60-min, keyed on the full instrument id so
        mini/micro siblings cannot cross-suppress. Runs in the recovery loop, so
        its DB/HTTP awaits can never freeze the heartbeat.

        Suppressed while CME Globex is closed (weekend / daily maintenance): with no
        market data to deliver, a failed resubscribe is expected, not actionable. The
        alert still fires during live trading hours, when a dark feed actually matters.
        """
        if not cme_globex_open(datetime.now(_SESSION_ET)):
            record_fire(
                "instrument_stale_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.live._alert_dedup import should_fire
        if not await should_fire("instrument_stale_recovery_failing", instrument, window_minutes=60):
            record_fire(
                "instrument_stale_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "instrument_stale_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        root = instrument.split(".")[0]
        msg = (
            "🛠️ <b>Ralph Stale-Bar Resubscribe FAILING</b>\n\n"
            f"<b>{root}</b> — stale-bar resubscribe failed {consecutive}× in a row\n"
            f"Bars are stale and the auto-resubscribe is not recovering the feed.\n"
            f"Manual intervention likely needed — check IBKR Gateway / line limit."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_stale_recovery_failing_failed: %s", str(e))
        record_fire(
            "instrument_stale_recovery_failing", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_instrument_dark(
        self, instrument: str, minutes_dark: int, strategy_names: list,
    ) -> None:
        """issue #448: Telegram alert when a LIVE strategy's instrument has
        produced no new bar for >threshold during its session. Detection-only.
        Deduped via _alert_dedup (60-min window keyed on the instrument root) so
        a persistently-dark instrument re-pages at most hourly; acknowledged on
        recovery in _check_dark_instruments so a fresh episode is not suppressed.
        """
        from src.live._alert_dedup import should_fire
        root = instrument.split(".")[0]
        # Dedup subject is the FULL instrument id (consistent with _dark_watch /
        # _dark_watch_active keys) so a shared root (mini+micro, .v.0/.v.1 rolls)
        # cannot cross-suppress — code review #448 finding 2.
        if not await should_fire("instrument_dark", instrument, window_minutes=60):
            record_fire(
                "instrument_dark", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "instrument_dark", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        names = ", ".join(strategy_names[:6]) or "n/a"
        msg = (
            "⚠️ <b>Ralph Instrument Dark</b>\n\n"
            f"<b>{root}</b> — no new bar for {minutes_dark}m during session\n"
            f"Live strategies affected: {names}\n"
            f"Feed may be delivering duplicate bars or dropped the subscription.\n"
            f"These strategies are NOT trading their backtest edge. Check IBKR lines."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_instrument_dark_failed: %s", str(e))
        record_fire(
            "instrument_dark", instrument, severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _check_stale_ticks(self) -> None:
        """Fail-open wrapper around the stale-tick evaluation (#1437).

        ANY unexpected failure means this cycle produced no verdict, so the
        standing suspect set is dropped before the error propagates to the
        recovery loop's `stale_tick_check_error` log. Without this, an exception
        raised before the inner guards (e.g. a settings read/convert failure)
        would leave the armed gate blocking entries on the previous cycle's
        evidence for up to `_STALE_TICK_EVAL_MAX_AGE_S`.
        """
        try:
            await self._check_stale_ticks_impl()
        except Exception:
            self._clear_stale_tick_suspects()
            raise

    async def _check_stale_ticks_impl(self) -> None:
        """#571 Ask #2 — stale-tick PREVENTION (NT data-health).

        Compare the NT sim-master's per-instrument market-data liveness clock
        (nt_tick_heartbeats.last_tick_utc, exported by RalphTickHeartbeatExporter)
        against the executor's OWN live IBKR bar freshness. When NT's tick clock
        for an instrument is frozen (older than the threshold) WHILE the IBKR feed
        for it is proven-live, the NT feed is suspect and any fill it produces may
        be stale (the 2026-06-10/06-11 GC incident class). Fires the alarm and, since
        #1437, publishes the suspect set the ARMED entry gate reads. The pure
        decision lives in stale_tick_detector so it unit-tests without the
        executor stack.

        FAIL-SAFE (ISC-4): a MISSING NT heartbeat is UNKNOWN, never stale — an
        empty heartbeat table (before the NT addon is deployed) yields ZERO
        alarms. Only a heartbeat that EXISTS and is old, with a proven-fresh IBKR
        reference, alarms.

        FAIL-OPEN (#1437): every path that returns WITHOUT a completed evaluation
        first clears the suspect set. Once the gate is armed, a suspect set left
        standing by a DB error / disabled detector / empty seat list would keep
        blocking entries from evidence nobody re-confirmed — the phantom-disable
        class (#476/#550). No fresh evaluation means no gating, never stale gating.
        """
        from src.config import get_settings
        settings = get_settings()
        if not getattr(settings, "ralph_stale_tick_detection_enabled", True):
            self._clear_stale_tick_suspects()
            return
        if not self.strategies:
            self._clear_stale_tick_suspects()
            return

        nt_threshold = float(getattr(settings, "ralph_stale_tick_nt_threshold_seconds", 60.0))
        ibkr_fresh_max = float(getattr(settings, "ralph_stale_tick_ibkr_fresh_max_age_seconds", 60.0))
        persistence_probes = max(
            1,
            int(getattr(settings, "ralph_stale_tick_persistence_probes", 2)),
        )
        self._warn_unmatched_stale_tick_scope(settings)

        # 1) IBKR reference freshness per live-seat instrument (executor's own feed).
        #    Only instruments with a ready feed contribute — an un-ready seat has no
        #    reference to attribute NT staleness against.
        ibkr_last_bar_utc: dict[str, Optional[datetime]] = {}
        instrument_nt_contracts: dict[str, str] = {}
        for s in self.strategies:
            inst = s.instrument_id
            contract_key = self._nt_contract_key_for_strategy(s)
            detector_key = f"{inst}|{contract_key}" if contract_key else inst
            if contract_key:
                instrument_nt_contracts[detector_key] = contract_key
            if detector_key in ibkr_last_bar_utc:
                continue
            ts: Optional[datetime] = None
            try:
                if self.md_feed.is_ready(inst):
                    # get_bars returns a pd.DataFrame indexed by a UTC-naive
                    # DatetimeIndex (NOT a list of dicts). include_in_progress=True
                    # gives the freshest (current) tick — correct for a liveness
                    # watchdog per get_bars' docstring; the default excludes the
                    # in-progress bar and would make the IBKR reference up to 60s
                    # staler than reality, weakening freshness detection.
                    df = self.md_feed.get_bars(inst, limit=1, include_in_progress=True)
                    if df is not None and not df.empty:
                        last_ts = df.index[-1]
                        ts = last_ts.to_pydatetime() if isinstance(last_ts, pd.Timestamp) else last_ts
            except Exception as e:
                log.debug("stale_tick_ibkr_bar_probe_failed: instrument=%s err=%s", inst, str(e))
                ts = None
            ibkr_last_bar_utc[detector_key] = ts

        if not ibkr_last_bar_utc:
            self._clear_stale_tick_suspects()
            return

        # 2) Latest NT heartbeat per instrument (bounded to a recent window so the
        #    scan stays cheap and a long-dead heartbeat can't masquerade as live).
        from src.live.stale_tick_detector import HeartbeatWindow, detect_stale_ticks

        nt_last_tick_utc: dict[str, Optional[datetime]] = {}
        nt_heartbeat_windows: dict[str, HeartbeatWindow] = {}
        try:
            from sqlalchemy import text  # local import, per this file's DB-method convention
            with get_db() as db:
                # One aggregate over the SAME 10-minute window that already
                # feeds the freshest-tick lookup. MAX(last_tick_utc) is the
                # value the detector ages; the MIN/MAX pairs and tick sum are
                # what `classify_stale_mode` needs to say WHY a clock is behind
                # (#1537) — a clock advancing 1:1 behind a fixed offset is a
                # DELAYED feed, not a frozen one. No extra round-trip.
                rows = db.execute(
                    text(
                        """
                        SELECT instrument,
                               MAX(last_tick_utc)  AS last_tick_utc,
                               MIN(last_tick_utc)  AS first_last_tick_utc,
                               MIN(received_at)    AS first_received_at,
                               MAX(received_at)    AS last_received_at,
                               COALESCE(SUM(tick_count), 0) AS tick_count,
                               COUNT(*)            AS samples,
                               MIN(EXTRACT(EPOCH FROM (received_at - last_tick_utc)))
                                                   AS min_lag_s,
                               (ARRAY_AGG(source ORDER BY received_at DESC))[1] AS source,
                               (ARRAY_AGG(provider ORDER BY received_at DESC))[1] AS provider
                        FROM nt_tick_heartbeats
                        WHERE received_at > NOW() - INTERVAL '10 minutes'
                        GROUP BY instrument
                        """
                    )
                ).fetchall()
            for row in rows:
                nt_last_tick_utc[row.instrument] = row.last_tick_utc
                # The window is DIAGNOSTIC (#1537) and must never be able to cost
                # us a finding: read every window column defensively so a row
                # shape that lacks them degrades that instrument to mode=unknown
                # instead of raising into the except below — which would clear the
                # suspect set and silently unarm the gate for the whole fleet.
                try:
                    min_lag_raw = getattr(row, "min_lag_s", None)
                    nt_heartbeat_windows[row.instrument] = HeartbeatWindow(
                        first_received_utc=getattr(row, "first_received_at", None),
                        last_received_utc=getattr(row, "last_received_at", None),
                        first_last_tick_utc=getattr(row, "first_last_tick_utc", None),
                        last_last_tick_utc=row.last_tick_utc,
                        tick_count=int(getattr(row, "tick_count", 0) or 0),
                        samples=int(getattr(row, "samples", 0) or 0),
                        min_lag_s=None if min_lag_raw is None else float(min_lag_raw),
                        source=getattr(row, "source", None),
                        provider=getattr(row, "provider", None),
                    )
                except Exception as e:  # noqa: BLE001 — diagnostic only, never fatal
                    log.debug(
                        "stale_tick_window_build_failed: instrument=%s err=%s",
                        row.instrument, str(e),
                    )
        except Exception as e:
            # No heartbeat data (table absent / empty / query error) → nothing to
            # attribute. Fail-safe silence: never fabricate a stale finding, and
            # (#1437) drop any standing suspect so the armed gate cannot keep
            # blocking entries off evidence this cycle could not re-confirm.
            log.debug("stale_tick_heartbeat_query_failed: %s", str(e))
            self._clear_stale_tick_suspects()
            return

        # 3) Pure detection.
        findings = detect_stale_ticks(
            now_utc=datetime.now(timezone.utc),
            ibkr_last_bar_utc=ibkr_last_bar_utc,
            nt_last_tick_utc=nt_last_tick_utc,
            nt_stale_threshold_s=nt_threshold,
            ibkr_fresh_max_age_s=ibkr_fresh_max,
            instrument_nt_contracts=instrument_nt_contracts,
            nt_heartbeat_windows=nt_heartbeat_windows,
        )
        if not findings:
            # Clear any prior suspect set — the feed recovered. This IS a completed
            # evaluation, so re-stamp the freshness clock the armed gate reads.
            self._clear_stale_tick_suspects()
            self._stale_tick_last_eval_utc = datetime.now(timezone.utc)
            return

        # Expose suspect roots/contracts for the default-OFF #904 entry gate.
        # Contracts are authoritative when available; roots stay useful in logs.
        findings_by_root = {}
        for f in findings:
            existing = findings_by_root.get(f.root)
            if existing is None or f.nt_last_tick_age_s > existing.nt_last_tick_age_s:
                findings_by_root[f.root] = f
        current_roots = set(findings_by_root)
        self._stale_tick_suspect_roots = current_roots
        self._stale_tick_suspect_contracts = {
            f.nt_contract for f in findings if f.nt_contract
        }

        if not hasattr(self, "_stale_tick_suspect_counts"):
            self._stale_tick_suspect_counts = {}
        for root in list(self._stale_tick_suspect_counts):
            if root not in current_roots:
                self._stale_tick_suspect_counts.pop(root, None)
        for root in current_roots:
            self._stale_tick_suspect_counts[root] = (
                self._stale_tick_suspect_counts.get(root, 0) + 1
            )

        # #1437: the ARMED entry gate blocks per CONTRACT, so persistence is
        # counted per contract as well. A contract that clears (fresh tick, or a
        # roll onto a live month) resets to zero, exactly like the root counter.
        if not hasattr(self, "_stale_tick_suspect_contract_counts"):
            self._stale_tick_suspect_contract_counts = {}
        current_contracts = set(self._stale_tick_suspect_contracts)
        for contract in list(self._stale_tick_suspect_contract_counts):
            if contract not in current_contracts:
                self._stale_tick_suspect_contract_counts.pop(contract, None)
        for contract in current_contracts:
            self._stale_tick_suspect_contract_counts[contract] = (
                self._stale_tick_suspect_contract_counts.get(contract, 0) + 1
            )

        # Completed evaluation — the armed gate may act on this suspect set until
        # it goes stale (_STALE_TICK_EVAL_MAX_AGE_S).
        self._stale_tick_last_eval_utc = datetime.now(timezone.utc)

        from src.live._alert_dedup import should_fire

        for f in findings:
            log.warning(
                "stale_tick_suspect: root=%s instrument=%s nt_contract=%s nt_last_tick_age=%.0fs "
                "ibkr_bar_age=%.0fs threshold=%.0fs mode=%s source=%s provider=%s",
                f.root, f.instrument_id, f.nt_contract or "unknown",
                f.nt_last_tick_age_s, f.ibkr_bar_age_s, nt_threshold, f.mode,
                f.source or "unknown", f.provider or "unknown",
            )

        eligible_roots = sorted(
            root for root, count in self._stale_tick_suspect_counts.items()
            if root in current_roots and count >= persistence_probes
        )
        if not eligible_roots:
            return

        eligible_findings = [findings_by_root[root] for root in eligible_roots]
        dedup_subject = "rollup"
        try:
            # Dedup the class, not the exact root list: if SI pages and NG joins
            # five minutes later, the operator still gets ONE stale-tick rollup
            # per window instead of root-list churn re-opening the floodgate.
            # should_fire is async — MUST be awaited.
            if await should_fire(
                "stale_tick_suspect",
                dedup_subject,
                window_minutes=30,
            ):
                await self._notify_stale_tick_suspect(eligible_findings, nt_threshold)
        except Exception as e:
            log.warning(
                "stale_tick_notify_failed: roots=%s err=%s",
                ",".join(eligible_roots),
                str(e),
            )

    async def _notify_stale_tick_suspect(self, finding, nt_threshold_s: float) -> None:
        """#571 Ask #2 — observe-only Telegram alarm for a suspected FROZEN NT feed.

        Fires when the NT sim-master's tick clock for an instrument is stale while
        the executor's own IBKR feed is live — the stale-fill PREVENTION signal.
        Observe-only: this does NOT gate, disable, or flatten anything. Fail-open:
        a creds miss or POST failure logs and returns (the log.warning in
        _check_stale_ticks is the durable record). Data-health alarm — sent
        regardless of forward-test suppression, like _notify_bar_export_short /
        _notify_ibkr_stuck.
        """
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "stale_tick_suspect", "-", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        findings = list(finding) if isinstance(finding, (list, tuple, set)) else [finding]
        findings = sorted(findings, key=lambda f: f.root)
        roots = ", ".join(f.root for f in findings)
        lines = "\n".join(
            f"- {f.root} ({f.nt_contract or 'contract unknown'}): NT tick {f.nt_last_tick_age_s:.0f}s ago "
            f"(threshold {nt_threshold_s:.0f}s); IBKR {f.instrument_id} live "
            f"({f.ibkr_bar_age_s:.0f}s old) [{f.mode}] "
            f"source={f.source or 'unknown'} provider={f.provider or 'unknown'}"
            for f in findings
        )
        # #1537: `mode` tells the operator which runbook to open. `delayed` = NT
        # is on its delayed-data fallback (check the connection / "Instrument with
        # delayed data" in the NT log) — restart-induced and fleet-wide. `frozen`
        # = that contract is not printing at all; the usual cause is a stale
        # contract binding (we are still on a contract that entered its delivery
        # period), so check the roll before you check the feed.
        msg = (
            f"🚨 <b>Ralph Stale-Tick Suspect: {roots}</b>\n\n"
            f"{lines}\n"
            f"NT market-data feed may be FROZEN — fills on these roots risk "
            f"being stale. mode=frozen → check the contract roll first (a "
            f"delivery-period contract stops printing); mode=delayed → NT is on "
            f"delayed data, check the connection on nt-windows.\n"
            f"(observe-only — no auto-disable; #571)"
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}
                )
                delivered = True
        except Exception as e:
            log.warning("telegram_stale_tick_suspect_failed: %s", str(e))
        record_fire(
            "stale_tick_suspect", roots, severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_bar_export_short(self, instrument: str, last_bar, gap_minutes: int) -> None:
        """V4.1.17: Telegram alert when daily bar export has a mid-session gap.

        V4.1.41 / issue #252 H3: this single-instrument formatter remains
        for backward-compat with unit tests and for any caller that still
        wants a per-instrument message. The production export path no
        longer calls it directly — it routes through
        `_buffer_bar_export_short` + `_flush_bar_export_short_rollup` so
        the operator receives ONE Telegram per export tick listing every
        affected instrument (60-min dedup on the combined-list signature
        keyed `bar_export_short_rollup`). The fan-out signal that
        per-instrument dedup hid is now preserved; the spam that
        per-instrument-fire created is gone.

        Background (issue #224 / PR #230 / PR #251 / #252):
          - PR #228/V4.1.37 added in-memory per-instrument dedup; reverted
            in PR #230 because suppressing N-1 of N concurrent fan-out
            alerts hid the fan-out signal operators needed for triage.
          - Until #252 H3 shipped, the executor accepted simultaneous
            fan-out (handful per quarter) rather than ship the worse
            alternative.
          - #252 H3 adds buffered roll-up: SINGLE Telegram per tick
            listing all affected instruments, 60-min dedup on the
            combined-list signature.
        """
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "bar_export_short", instrument, severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            f"⚠️ <b>Ralph Bar Export Short: {instrument.split('.')[0]}</b>\n\n"
            f"Last bar: {last_bar} UTC\n"
            f"Gap: {gap_minutes}m of session data missing\n"
            f"Post-session audits will have a hole.\n"
            f"Check IBKR logs for subscription drop."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:
            log.warning("telegram_bar_export_short_failed: %s", str(e))
        record_fire(
            "bar_export_short", instrument, severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    def _buffer_bar_export_short(
        self, instrument: str, last_bar, gap_minutes: int
    ) -> None:
        """V4.1.41 / issue #252 H3: buffer one instrument for the rollup.

        Synchronous and cheap — called per failing instrument inside the
        export-tick loop. The buffer is flushed once at the end of the tick
        by `_flush_bar_export_short_rollup` (which emits a SINGLE Telegram
        listing every entry). Last-write-wins on the rare case the same
        instrument lands twice in one tick — the gap/last-bar values are
        from the most recent check.
        """
        self._bar_export_short_pending[instrument] = (last_bar, gap_minutes)

    async def _flush_bar_export_short_rollup(self) -> None:
        """V4.1.41 / issue #252 H3: flush the buffered bar-export-short list
        as ONE Telegram per export tick.

        Dedup:
          - alert_type = "bar_export_short_rollup" (NEW; orphan-quarantine
            and follower-divergence keep their existing alert_types).
          - subject_id = sorted-tuple signature of root symbols (e.g.
            "ES,NQ,RTY") so a different combination on the next tick is a
            different dedup key and re-fires.
          - window_minutes = 60.

        Creds-check FIRST (per #231 M2 doctrine): if Telegram is not
        configured, the dedup row is NOT mutated. The buffer IS cleared
        at the end of every flush regardless so the next tick starts
        fresh — dedup tracks "alerts sent" not "buffers seen".

        Fail-OPEN: if the dedup helper or the Telegram POST fails, the
        rollup alert is the recovery signal — we log and move on, never
        crash the export loop.
        """
        # Always pop the buffer at the end of the flush, regardless of the
        # path taken below. Capture-then-clear pattern so the next export
        # tick starts with a fresh dict even if dedup/Telegram errors out.
        pending = self._bar_export_short_pending
        self._bar_export_short_pending = {}

        if not pending:
            # Nothing was buffered this tick, so no alert FIRED — an empty flush is
            # not a suppressed alert and must not appear in the ledger (#1315).
            return

        # Sorted root symbols → stable combined-list signature. The list
        # of affected instruments IS the key — same set next tick is the
        # same dedup row (suppressed within window); different set is a
        # different row (re-fires).
        #
        # #1315: computed BEFORE the creds check so every audit row below can key on
        # it. Pure computation with no dedup side effect, so the #231 M2 doctrine
        # below is untouched.
        roots = sorted(inst.split(".")[0] for inst in pending.keys())
        subject_id = ",".join(roots)

        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            # #231 M2 doctrine: never mutate dedup state for an alert we
            # cannot send. The next real alert after creds appear would
            # otherwise be silently suppressed by the dedup row this
            # no-op wrote.
            record_fire(
                "bar_export_short_rollup", subject_id, severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        from src.live._alert_dedup import should_fire
        if not await should_fire(
            "bar_export_short_rollup", subject_id, window_minutes=60
        ):
            log.info(
                "bar_export_short_rollup_suppressed: instruments=%s "
                "reason=dedup_window_active",
                subject_id,
            )
            record_fire(
                "bar_export_short_rollup", subject_id, severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return

        # Build the per-instrument list. Sorted alphabetically by root so
        # the order is stable across ticks (helps operator triage).
        lines = []
        for instrument in sorted(pending.keys(), key=lambda i: i.split(".")[0]):
            last_bar, gap_minutes = pending[instrument]
            root = instrument.split(".")[0]
            lines.append(f"• <b>{root}</b> — last bar {last_bar} UTC, gap {gap_minutes}m")

        count = len(pending)
        plural = "s" if count != 1 else ""
        msg = (
            f"⚠️ <b>Ralph Bar Export Short: {count} instrument{plural}</b>\n\n"
            + "\n".join(lines)
            + "\n\nPost-session audits will have a hole.\n"
            + "Check IBKR logs for subscription drop."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                delivered = True
        except (httpx.HTTPError, httpx.TimeoutException, OSError, asyncio.TimeoutError) as e:
            # Narrow except per PR #230 review CRITICAL #1 — programming
            # errors propagate. Transport-level failures are logged and
            # swallowed (alert IS the recovery signal; one missed Telegram
            # is preferable to crashing the export loop).
            log.warning("telegram_bar_export_short_rollup_failed: %s", str(e))
        record_fire(
            "bar_export_short_rollup", subject_id, severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_bar_export_failed(self, instrument_id: str, error: Exception) -> None:
        """Issue #1845: alert when the daily bar export itself FAILED.

        A failed export means no parquet for that instrument-day — the
        post-market audit runs with a hole and nothing downstream can
        recover it in-process. Previously this path only logged a warning
        while the unmarked `_bars_exported_today` slot re-armed the export
        every tick (~0.5 Hz), so a real total-write failure surfaced as
        alert-flood noise instead of one actionable signal. Bounded to ONE
        fire per instrument-day by the export loop's finally-block.
        """
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        root = instrument_id.split(".")[0]
        if not token or not chat_id:
            record_fire(
                "bar_export_failed", root, severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        msg = (
            f"🚨 <b>Ralph Bar Export Failed: {root}</b>\n\n"
            f"No parquet written for today — post-session audit will have a hole.\n"
            f"Error: <code>{str(error)[:300]}</code>\n"
            f"Check ralph-live logs (daily_bar_export_failed) and disk state."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}
                )
                delivered = True
        except Exception as e:
            log.warning("telegram_bar_export_failed_alert: %s", str(e))
        record_fire(
            "bar_export_failed", root, severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_flatten_failure(self, strategy: LiveStrategy, instrument: str) -> None:
        """V4.1.2: Telegram alert when session flatten fails after retries.

        V4.1.38 / issue #224 and #1011: deduped via Postgres-backed
        `alert_dedup` so the same orphan-quarantined strategy emits exactly
        one initial alert until that orphan is cleared.
        Replaces the in-memory `_orphan_alerted` set introduced in V4.1.37
        (PR #228) — that was an explicit stopgap with a forward-compat note
        pointing at #224. The incident key includes the quarantine timestamp,
        so a failed acknowledgement cannot suppress a later orphan event, and
        `_clear_orphan_state` calls `acknowledge` so a fresh orphan on the
        same strategy in the next session re-alerts immediately instead of
        being suppressed under the prior incident's window.

        V4.1.39 / issue #231 M2: creds-check runs BEFORE dedup so the
        dedup row is only mutated on an alert we actually *send*. The prior
        order ("dedup first, then bail if no creds") mutated the dedup state
        even when Telegram was unconfigured, so if creds were added at
        runtime (env reload, settings rotation) the first real alert would
        be suppressed under the dedup window created by silent no-op runs.
        Dedup per-alert-SENT, not per-alert-attempted.

        V4.1.40 (issue #239): SimRalph-* forward-test rows are filtered out
        before BOTH creds-check and dedup — those rows never alert, so we
        also never mutate dedup state on their behalf.
        """
        # V4.1.40 (issue #239): Suppress orphan/flatten-failure alerts on
        # forward-testing rows. SimRalph orphans have zero real-money exposure
        # and the auto-recovery loop / dashboard still surface them.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=flatten_failure strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            return

        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            return

        from src.live._alert_dedup import has_fired_once, record_fired_once
        subject = self._orphan_alert_subject(strategy)
        if await has_fired_once("orphan_quarantine", subject):
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        msg = (
            "\U0001f6a8 <b>Ralph ORPHANED POSITION</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Instrument: {instrument}\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Session flatten failed 3x — position still open on NinjaTrader!\n"
            f"Strategy is now quarantined; auto-recovery loop running.\n"
            f"If auto-recovery fails you will receive ONE more message with next steps.\n"
            f"(See logs/flatten_retry.log for per-attempt forensic detail.)"
        )
        delivered = await self._send_telegram(msg)
        record_fire(
            "orphan_quarantine", subject, severity=SEVERITY_CRITICAL,
            delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        if delivered:
            await record_fired_once("orphan_quarantine", subject)

    async def _send_telegram(self, msg: str) -> bool:
        """V4.1.37 (issue #221): minimal Telegram helper for recovery outcome alerts.

        Centralized so the recovery-success and recovery-exhausted messages
        share one transport with the rest of the live executor's alerts.

        V4.1.37 hardening (PR #228 review): narrowed exception handling —
        only transport-level errors are swallowed. Programming errors
        (ImportError / NameError / AttributeError / TypeError / KeyError)
        propagate so they surface during development instead of vanishing
        into a `log.warning` line.
        """
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    url,
                    json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                )
                response.raise_for_status()
                return True
        except (httpx.HTTPError, httpx.TimeoutException, OSError, asyncio.TimeoutError) as e:
            log.warning("telegram_recovery_alert_failed: %s", str(e))
            return False

    def _is_heartbeat_time_exit_due(
        self, strategy: LiveStrategy, *, now_utc: datetime,
    ) -> bool:
        """True iff `strategy` is a heartbeat seat with an open position held >= max_hold_minutes.

        The heartbeat gate is BOTH conditions, belt-and-suspenders, so the
        time-exit can never touch a non-heartbeat seat:
          1. the resolved strategy-type human name is exactly "heartbeat_safety", AND
          2. the seat carries a positive `max_hold_minutes` parameter.

        Side-effect-free and `now_utc`-injected so it is unit-testable without a
        live broker or DB (see tests/test_heartbeat_safety.py). Returns False on
        any ambiguity (no open position, no open time, unparsable parameter) — the
        time-exit is a safety convenience, never a thing that fires on bad data.

        The position open time is read from `live_positions.opened_at` (tz-NAIVE
        UTC in this schema), falling back to the in-memory `LiveStrategy` state if
        no DB row is found. `opened_at` is normalized to aware-UTC before the
        subtraction: comparing a naive `opened_at` to an aware `now_utc` raises a
        TypeError that an outer `except` would silently swallow (the 2026-06-08
        #473 incident class), so the normalization is explicit and mandatory.
        """
        # Gate condition 1: strategy type name. The executor resolves the
        # strategy_type_id -> human name in load_strategies (_strategy_names).
        type_name = self._strategy_names.get(
            strategy.strategy_type_id, strategy.strategy_type_id,
        )
        if type_name != "heartbeat_safety":
            return False

        # Gate condition 2: a positive max_hold_minutes parameter.
        try:
            max_hold_minutes = int((strategy.parameters or {}).get("max_hold_minutes", 0))
        except (TypeError, ValueError):
            return False
        if max_hold_minutes <= 0:
            return False

        if strategy.current_position == 0:
            return False

        # Resolve the open time: prefer the live_positions DB row, fall back to
        # in-memory state (`last_signal_time` is the entry-signal instant the seat
        # records on a fill — the closest in-memory proxy when no DB row is read).
        from sqlalchemy import text

        opened_at = None
        try:
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT opened_at
                        FROM live_positions
                        WHERE live_strategy_id = :sid AND closed_at IS NULL
                        ORDER BY opened_at DESC LIMIT 1
                    """),
                    {"sid": strategy.id},
                ).fetchone()
            if row is not None and row.opened_at is not None:
                opened_at = row.opened_at
        except Exception as e:  # noqa: BLE001 — DB read failure must not throw into the tick
            log.warning(
                "heartbeat_open_time_db_read_failed: strategy_id=%d error=%s — using in-memory fallback",
                strategy.id, str(e),
            )

        if opened_at is None:
            opened_at = strategy.last_signal_time
        if opened_at is None:
            # No resolvable open time — do not flatten on a guess.
            return False

        # Normalize the (naive-UTC by schema) open time to aware-UTC. Mandatory:
        # a naive-vs-aware subtraction raises TypeError (#473-class swallowed bug).
        try:
            opened_at_utc = (
                opened_at.replace(tzinfo=timezone.utc)
                if getattr(opened_at, "tzinfo", None) is None
                else opened_at.astimezone(timezone.utc)
            )
        except Exception:  # noqa: BLE001 — unknown opened_at shape; do not flatten on a guess
            return False

        held = now_utc - opened_at_utc
        return held >= timedelta(minutes=max_hold_minutes)

    async def _flatten_with_verify(
        self, strategy: LiveStrategy, ct_instrument: str, retries: int = 3, sleep_s: float = 3.0,
    ) -> bool:
        """V4.1.16: Flatten + verify the broker actually closed the position.

        Returns True only if a follow-up CT /positions check shows the position
        gone. Webhook success is fire-and-forget on CrossTrade — verification is
        the only way to know it actually executed.

        V4.1.37 (issue #221): every attempt also writes a forensic record to
        logs/flatten_retry.log via log_flatten_attempt so 2026-05-13-style
        triple-failure incidents can be diagnosed without journal parsing.
        """
        base_symbol = ct_instrument.replace(".v.0", "")
        for attempt in range(retries):
            t0 = _time_mod.monotonic()
            send_error: Optional[str] = None
            verify_error: Optional[str] = None
            still_open: Optional[bool] = None
            try:
                await self.ct_trader.flatten_position(
                    strategy.broker_account_name, ct_instrument,
                )
            except Exception as e:
                send_error = str(e)
                log.warning(
                    "flatten_send_error: strategy_id=%d attempt=%d error=%s",
                    strategy.id, attempt + 1, send_error,
                )
            await asyncio.sleep(sleep_s)
            try:
                # #832 (H1): a silently-degraded /positions body (204/empty/
                # {success:false}) must NOT read as "verified flat". With
                # raise_on_degraded it raises instead of normalizing to [],
                # so the except-below treats it as a verify FAILURE (retry /
                # return False) rather than reporting a flatten that never
                # happened as success. Fail-closed.
                ct_positions = await self.ct_trader.get_positions(
                    strategy.broker_account_name,
                    raise_on_degraded=True,
                )
                still_open = any(
                    p.instrument.replace(" ", "").split(" ")[0].startswith(base_symbol)
                    for p in ct_positions
                )
                if not still_open:
                    log_flatten_attempt(
                        strategy_id=strategy.id,
                        instrument=ct_instrument,
                        method="closeposition",
                        attempt=attempt + 1,
                        success=True,
                        elapsed_ms=int((_time_mod.monotonic() - t0) * 1000),
                        send_error=send_error,
                        still_open_after=False,
                    )
                    return True
                log.warning(
                    "flatten_verify_failed: strategy_id=%d attempt=%d — position still open",
                    strategy.id, attempt + 1,
                )
            except Exception as e:
                # If we can't verify, treat as failure rather than silently
                # assuming success (the V4.1.16 lesson — never trust the
                # webhook ack alone).
                verify_error = str(e)
                log.warning(
                    "flatten_verify_error: strategy_id=%d attempt=%d error=%s — treating as failed",
                    strategy.id, attempt + 1, verify_error,
                )
            log_flatten_attempt(
                strategy_id=strategy.id,
                instrument=ct_instrument,
                method="closeposition",
                attempt=attempt + 1,
                success=False,
                elapsed_ms=int((_time_mod.monotonic() - t0) * 1000),
                send_error=send_error,
                verify_error=verify_error,
                still_open_after=still_open,
            )
        return False

    def _eval_profit_target_reached(
        self,
        strategy: LiveStrategy,
        *,
        now: datetime,
        buffer: float,
    ) -> bool:
        """Return True when fresh eval net-liq authorizes a protective flatten."""
        if (
            strategy.id in self._eval_pass_pending
            or strategy.sim_account_id
            in getattr(self, "_eval_pending_sim_accounts", set())
        ):
            return False

        real_profit_target: Optional[float] = strategy.real_profit_target
        real_balance: Optional[float] = strategy.real_balance
        unrealized_pnl: Optional[float] = strategy.unrealized_pnl
        real_account_size: Optional[float] = strategy.real_account_size
        if (
            real_profit_target is None
            or real_balance is None
            or unrealized_pnl is None
            or real_account_size is None
        ):
            return False

        try:
            if _compute_real_balance_stale(strategy.real_balance_updated_at, now):
                return False
        except Exception as exc:  # noqa: BLE001 - fail safe on money-path freshness
            log.error(
                "eval_profit_take_staleness_compute_failed: strategy_id=%d ts=%r err=%s",
                strategy.id, strategy.real_balance_updated_at, exc,
            )
            return False

        net_liq = real_balance + unrealized_pnl
        target_balance = real_account_size + real_profit_target + buffer
        return net_liq >= target_balance

    async def _maybe_record_blowout_event(self, strategy: LiveStrategy) -> None:
        """Persist a historical maxDD cliff stamp if a legacy producer supplied one.

        Under #2022 RiskManager no longer stamps automatic maxDD disables, so
        ordinary configured entries take the no-op path. The append-only writer
        remains for compatibility with previously recorded cliff events. A
        persistence failure is logged but never interrupts the trading loop.
        """
        # consume-once: pop so a stale entry can never be re-written on a later tick.
        detail = self.risk._last_cliff_detail.pop(strategy.id, None)
        if detail is None:
            return  # not a maxDD-cliff tick — nothing to record.

        from sqlalchemy import text

        insert_query = text(
            """
            INSERT INTO blowout_events
                (strategy_id, winner_id, sim_account_id, firm, reason,
                 cliff_pnl, max_drawdown_threshold)
            VALUES
                (:strategy_id, CAST(:winner_id AS UUID), :sim_account_id, :firm,
                 :reason, :cliff_pnl, :max_drawdown_threshold)
            """
        )
        params = {
            "strategy_id": strategy.id,
            "winner_id": strategy.winner_id,
            "sim_account_id": strategy.sim_account_id,
            "firm": strategy.real_firm,
            "reason": detail["reason"],
            "cliff_pnl": detail["cliff_pnl"],
            "max_drawdown_threshold": detail["max_drawdown_threshold"],
        }
        try:
            with get_db() as db:
                db.execute(insert_query, params)
            log.warning(
                "blowout_event_recorded: strategy_id=%d winner_id=%s firm=%s "
                "reason=%s cliff_pnl=%s max_drawdown_threshold=%s",
                strategy.id, strategy.winner_id, strategy.real_firm,
                detail["reason"], detail["cliff_pnl"],
                detail["max_drawdown_threshold"],
            )
        except Exception as exc:  # noqa: BLE001 — never crash the trading loop on an audit write
            log.error(
                "🚨 blowout_event_write_failed: strategy_id=%d winner_id=%s "
                "reason=%s error=%s — durable cliff record NOT persisted; the "
                "FindStrategy recent-blowout filter may miss this winner. Trading "
                "loop unaffected (entry already blocked by can_trade).",
                strategy.id, strategy.winner_id, detail["reason"], str(exc),
            )

    def _set_eval_pending_gate(self, strategy: LiveStrategy) -> None:
        self._eval_pass_pending.add(strategy.id)
        if strategy.sim_account_id is not None:
            self._eval_pending_sim_accounts.add(int(strategy.sim_account_id))
        # A deferred next-bar signal was approved before the protective take;
        # remove it now so it cannot bypass the account-level gate.
        for strategy_id, pending in list(self._pending_next_bar_entries.items()):
            pending_strategy = pending.get("strategy")
            if (
                pending_strategy is not None
                and strategy.sim_account_id is not None
                and pending_strategy.sim_account_id == strategy.sim_account_id
            ):
                self._pending_next_bar_entries.pop(strategy_id, None)

    def _clear_eval_pending_gate(self, strategy: LiveStrategy) -> None:
        self._eval_pass_pending.discard(strategy.id)
        sim_account_id = strategy.sim_account_id
        if sim_account_id is None:
            return
        # One durable transition is permitted per account. Clear the account
        # gate only when no remaining pending transition protects this sim master.
        from sqlalchemy import text
        try:
            with get_db() as db:
                remaining = db.execute(
                    text(
                        """
                        SELECT 1 FROM eval_auto_transitions
                         WHERE sim_account_id = :sim_account_id
                           AND state IN ('flattening', 'awaiting_settlement')
                         LIMIT 1
                        """
                    ),
                    {"sim_account_id": sim_account_id},
                ).fetchone()
            if remaining is None:
                self._eval_pending_sim_accounts.discard(int(sim_account_id))
        except Exception as exc:  # noqa: BLE001 — fail-closed, leave gate set
            log.error(
                "eval_pending_gate_clear_failed: sim_account_id=%s error=%s",
                sim_account_id,
                exc,
            )

    def _read_eval_settlement_snapshot(
        self,
        account_name: Optional[str],
        *,
        after_snapshot_id: Optional[int],
        flatten_confirmed_at: datetime,
    ) -> Optional[tuple[int, float, datetime]]:
        """Return a newer settled CashValue for an eval protective take.

        Unlike the entry-time firm-floor helper, this deliberately reads cash
        only and bypasses the short cache: confirmation must prove a NEW broker
        snapshot arrived after the flatten attempt, never recycle pre-flatten
        net-liq or a cached row.
        """
        if not account_name:
            return None
        from sqlalchemy import text

        try:
            with get_db() as db:
                row = db.execute(
                    text(
                        """
                        SELECT id, cash_value, observed_at, received_at
                          FROM nt_account_snapshots
                         WHERE account_name = :account_name
                           AND cash_value IS NOT NULL
                           AND observed_at > :flatten_confirmed_at
                           AND received_at > :flatten_confirmed_at
                           AND (:after_snapshot_id IS NULL OR id > :after_snapshot_id)
                         ORDER BY id DESC
                         LIMIT 1
                        """
                    ),
                    {
                        "account_name": account_name,
                        "flatten_confirmed_at": flatten_confirmed_at,
                        "after_snapshot_id": after_snapshot_id,
                    },
                ).fetchone()
            if row is None or row.received_at is None or row.observed_at is None:
                return None
            return int(row.id), float(row.cash_value), row.received_at
        except Exception as exc:  # noqa: BLE001 — confirmation stays fail-closed
            log.error(
                "eval_settlement_snapshot_read_failed: account=%s error=%s",
                account_name,
                exc,
            )
            return None

    def _start_eval_settlement_confirmation(
        self,
        strategy: LiveStrategy,
        transition_id: int,
        pre_snapshot_id: Optional[int],
        flatten_confirmed_at: datetime,
        target_balance: float,
    ) -> None:
        tasks = getattr(self, "_eval_settlement_tasks", None)
        if tasks is None:
            tasks = {}
            self._eval_settlement_tasks = tasks
        existing = tasks.get(strategy.id)
        current = asyncio.current_task()
        if existing is not None and not existing.done() and existing is not current:
            return
        task = asyncio.create_task(
            self._confirm_eval_settlement(
                strategy,
                transition_id,
                pre_snapshot_id,
                flatten_confirmed_at,
                target_balance,
            )
        )
        tasks[strategy.id] = task

        def _discard(completed: "asyncio.Task[None]", sid: int = strategy.id) -> None:
            if self._eval_settlement_tasks.get(sid) is completed:
                self._eval_settlement_tasks.pop(sid, None)
            self._on_critical_task_done(f"eval_settlement:{transition_id}", completed)

        task.add_done_callback(_discard)

    async def _confirm_eval_settlement(
        self,
        strategy: LiveStrategy,
        transition_id: int,
        pre_snapshot_id: Optional[int],
        flatten_confirmed_at: datetime,
        target_balance: float,
    ) -> None:
        """Keep entries blocked until post-flatten settled cash is authoritative."""
        from sqlalchemy import text

        warned = False
        while self.running and strategy.id in self._eval_pass_pending:
            snapshot = self._read_eval_settlement_snapshot(
                strategy.real_account_name,
                after_snapshot_id=pre_snapshot_id,
                flatten_confirmed_at=flatten_confirmed_at,
            )
            if snapshot is None:
                if not warned and (datetime.now(timezone.utc) - flatten_confirmed_at).total_seconds() >= 180:
                    warned = True
                    log.error(
                        "eval_settlement_snapshot_overdue: transition_id=%d strategy_id=%d account=%s",
                        transition_id,
                        strategy.id,
                        strategy.real_account_name,
                    )
                await asyncio.sleep(5)
                continue

            snapshot_id, cash_value, _received_at = snapshot
            if cash_value < target_balance:
                with get_db() as db:
                    db.execute(
                        text(
                            """
                            UPDATE eval_auto_transitions
                               SET state = 'released_below_target',
                                   settled_snapshot_id = :snapshot_id,
                                   settled_cash = :cash_value,
                                   completed_at = NOW(),
                                   updated_at = NOW()
                             WHERE id = :transition_id
                               AND state = 'awaiting_settlement'
                            """
                        ),
                        {
                            "transition_id": transition_id,
                            "snapshot_id": snapshot_id,
                            "cash_value": round(cash_value, 2),
                        },
                    )
                self._clear_eval_pending_gate(strategy)
                log.warning(
                    "eval_profit_take_released_below_target: transition_id=%d "
                    "strategy_id=%d cash=%.2f target=%.2f",
                    transition_id,
                    strategy.id,
                    cash_value,
                    target_balance,
                )
                return

            # The settled monitor owns the persistent pass. Keep polling until
            # it changes status/ledger; returning here would drop the task while
            # leaving only an in-memory set with no recovery observer.
            with get_db() as db:
                state = db.execute(
                    text(
                        """
                        SELECT eat.state, pfa.status
                          FROM eval_auto_transitions eat
                          JOIN prop_farm_accounts pfa ON pfa.id = eat.account_id
                         WHERE eat.id = :transition_id
                        """
                    ),
                    {"transition_id": transition_id},
                ).fetchone()
            if state is not None and (state.state == "passed" or state.status != "eval"):
                self._clear_eval_pending_gate(strategy)
                return
            log.warning(
                "eval_profit_take_settled_target_reached: transition_id=%d "
                "strategy_id=%d cash=%.2f target=%.2f — awaiting monitor graduation",
                transition_id,
                strategy.id,
                cash_value,
                target_balance,
            )
            await asyncio.sleep(5)

    def _hydrate_eval_settlement_tasks_on_startup(self) -> None:
        """Restore durable eval pending gates before the first entry tick."""
        from sqlalchemy import text

        strategy_by_id = {s.id: s for s in self.strategies}
        try:
            with get_db() as db:
                rows = db.execute(
                    text(
                        """
                        SELECT id, state, sim_account_id, trigger_strategy_id,
                               pre_trigger_snapshot_id, triggered_at,
                               flatten_confirmed_at, target_balance
                          FROM eval_auto_transitions
                         WHERE state IN ('flattening', 'awaiting_settlement')
                         ORDER BY id
                        """
                    )
                ).fetchall()
        except Exception as exc:  # noqa: BLE001 — missing migration must be loud
            log.error("eval_transition_hydration_failed: %s", exc)
            return

        self._eval_pending_sim_accounts.update(
            int(row.sim_account_id)
            for row in rows
            if getattr(row, "sim_account_id", None) is not None
        )
        for row in rows:
            strategy = strategy_by_id.get(int(row.trigger_strategy_id or 0))
            if strategy is None:
                log.error(
                    "eval_transition_hydration_strategy_missing: transition_id=%s strategy_id=%s",
                    row.id,
                    row.trigger_strategy_id,
                )
                continue
            self._set_eval_pending_gate(strategy)
            if row.state == "flattening" and strategy.current_position != 0:
                ct_instrument = strategy.live_instrument_id or strategy.instrument_id
                task = asyncio.create_task(self._take_eval_profit(strategy, ct_instrument))
                self._eval_settlement_tasks[strategy.id] = task

                def _discard_recovery(
                    completed: "asyncio.Task[None]", sid: int = strategy.id,
                    transition_id: int = int(row.id),
                ) -> None:
                    if self._eval_settlement_tasks.get(sid) is completed:
                        self._eval_settlement_tasks.pop(sid, None)
                    self._on_critical_task_done(
                        f"eval_flatten_recovery:{transition_id}", completed
                    )

                task.add_done_callback(_discard_recovery)
                continue
            # If the broker/local position is already flat, the durable attempt
            # only needs settlement confirmation; promote stale flattening rows
            # to the same awaiting state before starting the observer.
            flatten_confirmed_at = row.flatten_confirmed_at
            if row.state == "flattening":
                with get_db() as db:
                    promoted = db.execute(
                        text(
                            """
                            UPDATE eval_auto_transitions
                               SET state = 'awaiting_settlement',
                                   flatten_confirmed_at = COALESCE(flatten_confirmed_at, NOW()),
                                   updated_at = NOW()
                             WHERE id = :transition_id AND state = 'flattening'
                         RETURNING flatten_confirmed_at
                            """
                        ),
                        {"transition_id": row.id},
                    ).fetchone()
                if promoted is not None:
                    flatten_confirmed_at = promoted.flatten_confirmed_at
            if flatten_confirmed_at is None:
                log.error(
                    "eval_transition_hydration_missing_flatten_time: transition_id=%s",
                    row.id,
                )
                continue
            self._start_eval_settlement_confirmation(
                strategy,
                int(row.id),
                int(row.pre_trigger_snapshot_id) if row.pre_trigger_snapshot_id is not None else None,
                flatten_confirmed_at,
                float(row.target_balance),
            )

    async def _take_eval_profit(
        self,
        strategy: LiveStrategy,
        ct_instrument: str,
    ) -> None:
        """Protect a reached eval target, then wait for broker-settled cash."""
        from sqlalchemy import text
        from src.config import get_settings

        real_balance = strategy.real_balance
        unrealized_pnl = strategy.unrealized_pnl
        real_account_size = strategy.real_account_size
        real_profit_target = strategy.real_profit_target
        real_eval_account_id = strategy.real_eval_account_id
        real_account_name = strategy.real_account_name
        if (
            real_balance is None
            or unrealized_pnl is None
            or real_account_size is None
            or real_profit_target is None
            or real_eval_account_id is None
            or not real_account_name
        ):
            log.error(
                "eval_profit_take_missing_fields: strategy_id=%d account_id=%s "
                "account_name=%s balance=%s unrealized=%s account_size=%s target=%s",
                strategy.id,
                real_eval_account_id,
                real_account_name,
                real_balance,
                unrealized_pnl,
                real_account_size,
                real_profit_target,
            )
            return

        settings = get_settings()
        trigger_net_liq = real_balance + unrealized_pnl
        canonical_target = real_account_size + real_profit_target
        buffered_target = canonical_target + settings.ralph_eval_pass_buffer
        triggered_at = datetime.now(timezone.utc)

        with get_db() as db:
            pre_snapshot = db.execute(
                text(
                    """
                    SELECT id
                      FROM nt_latest_account_snapshots
                     WHERE account_name = :account_name
                    """
                ),
                {"account_name": real_account_name},
            ).fetchone()
            transition = db.execute(
                text(
                    """
                    INSERT INTO eval_auto_transitions (
                        account_id, sim_account_id, trigger_strategy_id, source,
                        state, trigger_net_liq, target_balance,
                        pre_trigger_snapshot_id, triggered_at
                    ) VALUES (
                        :account_id, :sim_account_id, :strategy_id,
                        'executor_protective_take', 'flattening', :trigger_net_liq,
                        :target_balance, :pre_snapshot_id, :triggered_at
                    )
                    ON CONFLICT (account_id)
                        WHERE state IN ('flattening', 'awaiting_settlement')
                    DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "account_id": real_eval_account_id,
                    "sim_account_id": strategy.sim_account_id,
                    "strategy_id": strategy.id,
                    "trigger_net_liq": round(trigger_net_liq, 2),
                    "target_balance": round(canonical_target, 2),
                    "pre_snapshot_id": int(pre_snapshot.id) if pre_snapshot else None,
                    "triggered_at": triggered_at,
                },
            ).fetchone()
        pre_snapshot_id = int(pre_snapshot.id) if pre_snapshot else None
        if transition is None:
            with get_db() as db:
                existing = db.execute(
                    text(
                        """
                        SELECT id, state, pre_trigger_snapshot_id, triggered_at,
                               flatten_confirmed_at, target_balance
                          FROM eval_auto_transitions
                         WHERE account_id = :account_id
                           AND state IN ('flattening', 'awaiting_settlement')
                         ORDER BY id DESC LIMIT 1
                        """
                    ),
                    {"account_id": real_eval_account_id},
                ).fetchone()
            if existing is None:
                log.error(
                    "eval_profit_take_transition_conflict_without_row: "
                    "strategy_id=%d account_id=%d",
                    strategy.id,
                    real_eval_account_id,
                )
                return
            self._set_eval_pending_gate(strategy)
            if existing.state == "awaiting_settlement":
                if existing.flatten_confirmed_at is None:
                    log.error(
                        "eval_profit_take_pending_missing_flatten_time: transition_id=%s",
                        existing.id,
                    )
                    return
                self._start_eval_settlement_confirmation(
                    strategy,
                    int(existing.id),
                    int(existing.pre_trigger_snapshot_id)
                    if existing.pre_trigger_snapshot_id is not None else None,
                    existing.flatten_confirmed_at,
                    float(existing.target_balance),
                )
                return
            transition_id = int(existing.id)
            pre_snapshot_id = (
                int(existing.pre_trigger_snapshot_id)
                if existing.pre_trigger_snapshot_id is not None else None
            )
            triggered_at = existing.triggered_at
            canonical_target = float(existing.target_balance)
        else:
            transition_id = int(transition.id)
        self._set_eval_pending_gate(strategy)
        log.warning(
            "eval_profit_take_triggered: transition_id=%d strategy_id=%d account_id=%d "
            "net_liq=%.2f target_balance=%.2f instrument=%s",
            transition_id,
            strategy.id,
            real_eval_account_id,
            trigger_net_liq,
            buffered_target,
            ct_instrument,
        )

        self._flatten_pending.add(strategy.id)
        try:
            if self.broker == "crosstrade":
                flatten_success = await self._flatten_with_verify(strategy, ct_instrument)
            else:
                await self.trader.flatten_position(
                    strategy.tradovate_account_id, strategy.contract_id
                )
                flatten_success = True

            if not flatten_success:
                with get_db() as db:
                    db.execute(
                        text(
                            """
                            UPDATE eval_auto_transitions
                               SET state = 'flatten_failed',
                                   failure_reason = 'broker_flatten_not_confirmed',
                                   completed_at = NOW(), updated_at = NOW()
                             WHERE id = :transition_id AND state = 'flattening'
                            """
                        ),
                        {"transition_id": transition_id},
                    )
                self._clear_eval_pending_gate(strategy)
                log.error(
                    "eval_profit_take_flatten_failed: strategy_id=%d instrument=%s - ORPHANED POSITION",
                    strategy.id,
                    ct_instrument,
                )
                self._quarantine_orphan(strategy, ct_instrument)
                await self._notify_flatten_failure(strategy, ct_instrument)
                return

            # Broker flatness is the safety boundary. Persist it before local
            # bookkeeping so a bar/state-write failure cannot reopen the sim
            # master without a settled-cash verdict.
            with get_db() as db:
                promoted = db.execute(
                    text(
                        """
                        UPDATE eval_auto_transitions
                           SET state = 'awaiting_settlement',
                               flatten_confirmed_at = NOW(), updated_at = NOW()
                         WHERE id = :transition_id AND state = 'flattening'
                     RETURNING flatten_confirmed_at
                        """
                    ),
                    {"transition_id": transition_id},
                ).fetchone()
            if promoted is None or promoted.flatten_confirmed_at is None:
                raise RuntimeError(
                    f"transition {transition_id} lost flattening ownership"
                )

            try:
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
                if self._close_position(strategy, exit_price, _EXIT_KIND_FLATTEN):
                    strategy._last_entry_bar_time = None

            except Exception as exc:  # noqa: BLE001 — broker is flat; keep gate closed
                log.exception(
                    "eval_profit_take_local_close_failed: transition_id=%d "
                    "strategy_id=%d error=%s — awaiting settlement remains active",
                    transition_id,
                    strategy.id,
                    exc,
                )

            self._start_eval_settlement_confirmation(
                strategy,
                transition_id,
                pre_snapshot_id,
                promoted.flatten_confirmed_at,
                canonical_target,
            )
            log.warning(
                "eval_profit_take_flattened_awaiting_settlement: transition_id=%d "
                "strategy_id=%d account_id=%d net_liq=%.2f canonical_target=%.2f",
                transition_id,
                strategy.id,
                real_eval_account_id,
                trigger_net_liq,
                canonical_target,
            )
            eval_protective_flatten_msg = (
                "<b>Ralph Eval Protective Flatten</b>\n\n"
                f"Strategy: {strategy.winner_name} (id={strategy.id})\n"
                f"Account: {real_account_name}\n"
                f"Prop account id: {real_eval_account_id}\n"
                f"Trigger net-liq estimate: ${trigger_net_liq:,.2f}\n"
                f"Canonical target: ${canonical_target:,.2f}\n"
                "Position flattened; awaiting a newer settled CashValue before graduation."
            )
            if _should_alert_for_strategy(strategy):
                eval_protective_delivered = await self._send_telegram(eval_protective_flatten_msg)
            else:
                eval_protective_delivered = False
            record_fire(
                "eval_protective_flatten", str(strategy.id),
                severity=SEVERITY_WARNING,
                delivery_action=ACTION_IMMEDIATE,
                delivered=eval_protective_delivered,
                message=eval_protective_flatten_msg,
            )
        except Exception as exc:  # noqa: BLE001 — persist failure, never fake a pass
            with get_db() as db:
                failed = db.execute(
                    text(
                        """
                        UPDATE eval_auto_transitions
                           SET state = 'flatten_failed', failure_reason = :reason,
                               completed_at = NOW(), updated_at = NOW()
                         WHERE id = :transition_id AND state = 'flattening'
                        """
                    ),
                    {"transition_id": transition_id, "reason": str(exc)[:1000]},
                )
            if failed.rowcount == 1:
                self._clear_eval_pending_gate(strategy)

            else:
                log.critical(
                    "eval_profit_take_post_flatten_failure: transition_id=%d "
                    "strategy_id=%d error=%s — durable settlement gate retained",
                    transition_id,
                    strategy.id,
                    exc,
                )
            raise
        finally:
            self._flatten_pending.discard(strategy.id)

    def _hydrate_recovery_tasks_on_startup(self) -> None:
        """V4.1.37 hardening (PR #228 review, CRITICAL #1): re-spawn recovery
        tasks for strategies that were quarantined when the process died.

        Called once at executor startup, after load_strategies() has
        populated self.strategies. For every already-quarantined strategy
        with a non-zero current_position, re-attaches the recovery loop so
        it can keep trying second-path flatten + alert on exhaustion. If
        no quarantine is in flight (the common case) this is a no-op.

        Idempotent: skips strategies whose recovery task is already alive
        (defence in depth — startup runs once but the method is safe to
        call multiple times).
        """
        if self.broker != "crosstrade":
            return
        if not hasattr(self, "_recovery_tasks"):
            self._recovery_tasks: dict[int, asyncio.Task] = {}

        for s in self.strategies:
            if s.orphan_quarantined_at is None:
                continue
            if s.current_position == 0:
                # Quarantine flag is stale (operator hand-flattened but
                # forgot to run clear_orphan). The post-session sweep /
                # operator workflow handles this — no need to spawn
                # recovery for a position that's already flat.
                log.info(
                    "orphan_hydrate_skip_flat: strategy_id=%d quarantined_at=%s "
                    "current_position=0 — stale quarantine flag",
                    s.id, s.orphan_quarantined_at,
                )
                continue
            existing = self._recovery_tasks.get(s.id)
            if existing is not None and not existing.done():
                continue
            ct_instrument = s.live_instrument_id or s.instrument_id
            log.warning(
                "orphan_recovery_hydrated_after_restart: strategy_id=%d "
                "instrument=%s position=%d quarantined_at=%s",
                s.id, ct_instrument, s.current_position, s.orphan_quarantined_at,
            )
            self._spawn_orphan_recovery(s, ct_instrument)

    def _quarantine_unconfirmed_entry(
        self, strategy: LiveStrategy, ct_instrument: str, order_db_id: int,
    ) -> bool:
        """Persist the entry gate while a CrossTrade outcome is unresolved.

        Called before the fire-and-forget webhook and retained through the pending
        reconciliation window. CrossTrade REST and ``nt_executions`` are eventually
        consistent reads, not a broker-correlated cancellation receipt. This
        deliberately does not start orphan flatten recovery: Ralph has no confirmed
        broker position to flatten.
        """
        if strategy.orphan_quarantined_at is not None:
            return True

        from sqlalchemy import text

        now = datetime.utcnow()
        try:
            with get_db_bounded(
                statement_timeout=PRE_SEND_STATEMENT_TIMEOUT,
                lock_timeout=PRE_SEND_LOCK_TIMEOUT,
            ) as db:
                result = db.execute(
                    text("""
                        UPDATE live_strategies
                        SET orphan_quarantined_at = :ts, updated_at = NOW()
                        WHERE id = :id AND orphan_quarantined_at IS NULL
                    """),
                    {"id": strategy.id, "ts": now},
                )
            if getattr(result, "rowcount", 0) != 1:
                log.warning(
                    "unconfirmed_entry_quarantine_not_applied: strategy_id=%d order_id=%d "
                    "— preserving pending order for retry",
                    strategy.id, order_db_id,
                )
                return False
        except Exception as error:
            log.critical(
                "unconfirmed_entry_quarantine_persist_failed: strategy_id=%d order_id=%d error=%s",
                strategy.id, order_db_id, str(error), exc_info=True,
            )
            return False

        strategy.orphan_quarantined_at = now
        log.critical(
            "unconfirmed_entry_quarantined: strategy_id=%d instrument=%s order_id=%d "
            "— entry outcome unresolved; no new entries until broker fill evidence "
            "or operator-confirmed cancellation clears the quarantine",
            strategy.id, ct_instrument, order_db_id,
        )
        return True

    def _quarantine_orphan(self, strategy: LiveStrategy, ct_instrument: str) -> None:
        """V4.1.16: Mark a strategy orphaned after a failed flatten.

        Idempotent. Sets orphan_quarantined_at in DB + on the in-memory object.
        The strategy-loop gate refuses new entries while this is set; the
        post-session sweep keeps retrying with backoff (see _orphan_retry_due).

        Cleared by `python -m src.live.clear_orphan --strategy-id N --confirm`
        after the operator verifies the broker is flat.

        V4.1.37 (issue #221): on the NEW-quarantine transition only, spawn
        the auto-recovery task. Re-entries into this method while
        orphan_quarantined_at is already set are no-ops (idempotent for the
        recovery task too — we only start one per orphan event).
        """
        from sqlalchemy import text

        first_quarantine = strategy.orphan_quarantined_at is None
        if first_quarantine:
            now = datetime.utcnow()
            strategy.orphan_quarantined_at = now
            try:
                with get_db() as db:
                    db.execute(
                        text("""
                            UPDATE live_strategies
                            SET orphan_quarantined_at = :ts
                            WHERE id = :id AND orphan_quarantined_at IS NULL
                        """),
                        {"id": strategy.id, "ts": now},
                    )
            except Exception as e:
                log.error(
                    "orphan_quarantine_persist_failed: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )
            log.error(
                "orphan_quarantined: strategy_id=%d instrument=%s position=%d — manual clear required",
                strategy.id, ct_instrument, strategy.current_position,
            )

            # V4.1.37 (issue #221): spawn second-path recovery loop in the
            # background. Only on first-transition so re-quarantine calls
            # (which happen on every post-session sweep retry that fails)
            # don't accumulate parallel recovery tasks.
            if self.broker == "crosstrade":
                self._spawn_orphan_recovery(strategy, ct_instrument)
        elif self.broker == "crosstrade":
            # V4.1.37 hardening (PR #228 review, CRITICAL #1): re-entry from
            # restart. DB says quarantined but the in-memory _recovery_tasks
            # dict was wiped when the process restarted. Without this branch
            # the strategy reloads quarantined, the post-session sweep
            # re-enters _quarantine_orphan, the first_quarantine gate
            # evaluates False, and auto-recovery is permanently dead for
            # this strategy until clear_orphan runs.
            #
            # _spawn_orphan_recovery is idempotent on live tasks (it checks
            # `existing.done()` at the spawn site) so calling it here is
            # safe even when a recovery is already running on the same id.
            if strategy.current_position != 0:
                self._spawn_orphan_recovery(strategy, ct_instrument)

    def _spawn_orphan_recovery(
        self, strategy: LiveStrategy, ct_instrument: str,
    ) -> None:
        """V4.1.37 (issue #221): schedule the post-quarantine auto-recovery task.

        Tracked in self._recovery_tasks keyed by strategy_id so we never run
        two recovery loops on the same orphan in parallel. If a previous task
        finished (success OR exhaustion), a new quarantine on the same
        strategy will start a fresh one.
        """
        if not hasattr(self, "_recovery_tasks"):
            self._recovery_tasks: dict[int, asyncio.Task] = {}

        existing = self._recovery_tasks.get(strategy.id)
        if existing is not None and not existing.done():
            log.info(
                "orphan_recovery_already_running: strategy_id=%d", strategy.id,
            )
            return

        task = asyncio.create_task(
            self._run_orphan_recovery(strategy, ct_instrument)
        )
        self._recovery_tasks[strategy.id] = task

    async def _run_orphan_recovery(
        self, strategy: LiveStrategy, ct_instrument: str,
    ) -> None:
        """V4.1.37 (issue #221): second-path flatten loop after quarantine.

        Runs for at most RALPH_FLATTEN_RECOVERY_MINUTES (default 10), retrying
        cancelallorders + counter-direction market order on the schedule from
        build_recovery_backoff. On success: clears quarantine + single-shot
        Telegram. On total failure: single-shot Telegram with what was tried
        and the manual clear_orphan command.

        Re-entered safely: if the strategy is no longer quarantined (operator
        ran clear_orphan, primary post-session sweep got through, etc.) the
        loop exits early without sending any alert.
        """
        from src.config import get_settings
        settings = get_settings()
        window_minutes = int(settings.ralph_flatten_recovery_minutes or 0)
        if window_minutes <= 0:
            log.info(
                "orphan_recovery_disabled: strategy_id=%d (ralph_flatten_recovery_minutes=0)",
                strategy.id,
            )
            return

        delays = build_recovery_backoff(window_minutes)
        if not delays:
            return

        strategy_name = self._strategy_names.get(
            strategy.strategy_type_id, strategy.strategy_type_id,
        )
        last_detail: Optional[dict] = None
        recovery_attempts = 0
        recovered = False
        recovery_method: Optional[str] = None
        # #841 HIGH-1: set once any iteration SKIPS the global cancel (fleet
        # protection). While set, the recovering seat's own bracket legs may still
        # rest, so a NON-recovered flat exit (operator clear, external flatten, a
        # leftover leg itself filling) must still clear/page them — the recovered
        # block below only covers the recover-here path.
        cancel_skipped = False

        async def _wait_for_market_open() -> None:
            parked = False
            while not self._is_cme_market_open(instrument=ct_instrument):
                if not parked:
                    parked = True
                    log.info(
                        "orphan_recovery_parked_market_closed: strategy_id=%d instrument=%s",
                        strategy.id, ct_instrument,
                    )
                # Keep this task alive through the closure so GLOBEX/None-session
                # seats resume at reopen; the post-session sweep only owns
                # windowed sessions.
                await asyncio.sleep(60)

        async def _clear_leftover_before_flat_exit() -> None:
            # Idempotent safety net: a no-op read when there are no leftover legs.
            # Only meaningful once a cancel was skipped this run. Best-effort — never
            # blocks the flat-exit return.
            if not cancel_skipped:
                return
            try:
                await self._clear_recovered_seat_leftover_legs(strategy, ct_instrument)
            except Exception as e:  # noqa: BLE001
                log.error(
                    "recovered_seat_leftover_leg_net_failed: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )

        from sqlalchemy import text

        await _wait_for_market_open()
        for delay in delays:
            await asyncio.sleep(delay)

            # The market may close while waiting for a later backoff slot.
            # Park without a broker call or terminal alert, then resume this
            # same task when CME reopens.
            await _wait_for_market_open()

            # Early-exit conditions: quarantine cleared from under us, or
            # position became flat via some other path (e.g., NT auto-flat
            # finally caught up). In either case there is no orphan to
            # recover and no alert to send.
            #
            # V4.1.37 hardening (PR #228 review, CRITICAL #2): re-read state
            # from the DB before each attempt. The operator's clear_orphan
            # CLI is a separate Python process — it sets
            # orphan_quarantined_at = NULL and current_position = 0 in the
            # DB only, not on this in-memory LiveStrategy object. Without
            # this re-read, the recovery loop would see stale in-memory
            # state (still quarantined, still non-zero), fire a counter-
            # market on the already-flat broker, and open a NEW position in
            # the opposite direction. Reading fresh DB state on every
            # iteration is cheap and closes that race.
            try:
                with get_db() as db:
                    row = db.execute(
                        text(
                            "SELECT orphan_quarantined_at, current_position "
                            "FROM live_strategies WHERE id = :id"
                        ),
                        {"id": strategy.id},
                    ).fetchone()
            except Exception as e:
                # If we cannot reach the DB to re-check, fall back to
                # in-memory state (best-effort) rather than spinning. A
                # transient DB outage shouldn't kill recovery on its own.
                log.warning(
                    "orphan_recovery_db_recheck_failed: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )
                row = None

            if row is not None:
                db_quarantined = row.orphan_quarantined_at
                db_position = row.current_position or 0
                if db_quarantined is None or db_position == 0:
                    log.info(
                        "orphan_recovery_aborted_db_cleared: strategy_id=%d "
                        "db_quarantined_at=%s db_position=%s",
                        strategy.id, db_quarantined, db_position,
                    )
                    # Sync in-memory object so callers further up the stack
                    # see the cleared state too.
                    strategy.orphan_quarantined_at = db_quarantined
                    strategy.current_position = db_position
                    await _clear_leftover_before_flat_exit()
                    return
                # Sync the in-memory side so the counter-trade math below
                # uses the freshest position we have.
                strategy.orphan_quarantined_at = db_quarantined
                strategy.current_position = db_position

            if strategy.orphan_quarantined_at is None:
                log.info(
                    "orphan_recovery_aborted_cleared: strategy_id=%d",
                    strategy.id,
                )
                await _clear_leftover_before_flat_exit()
                return
            if strategy.current_position == 0:
                log.info(
                    "orphan_recovery_aborted_flat: strategy_id=%d",
                    strategy.id,
                )
                await _clear_leftover_before_flat_exit()
                return

            # V4.1.37 hardening (PR #228 review, CRITICAL #2 belt-and-braces):
            # right before placing the counter-market order, ask the broker
            # whether the position is actually still open. If CT shows flat
            # but the DB / in-memory state hasn't been synced yet (e.g.
            # clear_orphan ran but executor hasn't reloaded), we'd otherwise
            # open a fresh OPPOSITE position. Abort instead of trading.
            base_symbol = ct_instrument.replace(".v.0", "")
            try:
                # #841: fail-CLOSED — a degraded /positions read must NOT be treated
                # as 'broker flat' (it would abandon a real orphan on a false-flat,
                # contradicting the V4.1.16 lesson the except-branch below cites).
                # raise_on_degraded=True → a degraded read RAISES → the except falls
                # through to the recovery attempt instead of aborting. Mirrors the
                # strict mode threaded into the #841 sibling-count broker reads.
                broker_positions = await self.ct_trader.get_positions(
                    strategy.broker_account_name, raise_on_degraded=True,
                )
                broker_open = False
                for p in broker_positions:
                    instr_token = (p.instrument or "").replace(" ", "").split(" ")[0]
                    if instr_token.startswith(base_symbol) and getattr(p, "net_pos", 0) != 0:
                        broker_open = True
                        break
                if not broker_open:
                    log.info(
                        "orphan_recovery_aborted_broker_flat: strategy_id=%d "
                        "account=%s instrument=%s — broker shows no open position",
                        strategy.id, strategy.broker_account_name, ct_instrument,
                    )
                    await _clear_leftover_before_flat_exit()
                    return
            except Exception as e:
                # If we cannot query the broker, fall through to the
                # primary path — failing to verify must not be silently
                # treated as flat (V4.1.16 lesson). Logged for forensics.
                log.warning(
                    "orphan_recovery_broker_precheck_failed: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )

            recovery_attempts += 1

            # #831: the second-path flatten fires a GLOBAL cancelallorders that
            # would strip EVERY other seat's protective stops. Count sibling
            # seats holding an open position so attempt_second_path_flatten can
            # SKIP the global cancel when the fleet is exposed.
            # #841: the DB live_positions count misses a sibling that FILLED on the
            # broker but is not yet booked (sub-second fast-poll window) — combine it
            # with a broker /positions (all accounts, unfiltered) count so a
            # filled-but-unbooked sibling still triggers the skip. max() preserves
            # each side's fail-safe: either returns >=1 on its own query error → skip.
            sibling_open = max(
                self._count_open_sibling_positions(strategy.id),
                await self._count_open_sibling_positions_broker(
                    strategy.broker_account_name, ct_instrument,
                ),
            )

            # Counter-direction market order: opposite of current side, qty
            # equals abs(current_position). The executor stores LONG as +N
            # and SHORT as -N; counter is Sell for long, Buy for short.
            counter_action = "Sell" if strategy.current_position > 0 else "Buy"
            counter_qty = abs(strategy.current_position)
            try:
                ok, detail = await attempt_second_path_flatten(
                    ct_trader=self.ct_trader,
                    strategy=strategy,
                    ct_instrument=ct_instrument,
                    counter_action=counter_action,
                    counter_qty=counter_qty,
                    sibling_open_positions=sibling_open,
                )
            except Exception as e:
                log.error(
                    "orphan_recovery_exception: strategy_id=%d attempt=%d error=%s",
                    strategy.id, recovery_attempts, str(e),
                )
                detail = {"unexpected_error": str(e)}
                ok = False

            # #841 HIGH-1: once any attempt SKIPS the global cancel, the seat's own
            # bracket legs may still rest → arm the flat-exit leftover net.
            if isinstance(detail, dict) and detail.get("cancel_all_skipped_reason"):
                cancel_skipped = True

            # #831: if the global cancel DID fire (no siblings were flagged at
            # snapshot time, or a webhook that may already have reached NT), the
            # fleet's stops were just stripped. Re-verify every loaded sibling's
            # protective stop and route confirmed-naked seats through the #575
            # naked-bracket machinery (page + gated flatten). Covers the
            # concurrent race where a sibling opened mid-sequence. Best-effort —
            # never let the net break the recovery loop.
            if isinstance(detail, dict) and detail.get("cancel_all_fired"):
                try:
                    await self._reverify_fleet_brackets_after_global_cancel(strategy.id)
                except Exception as e:  # noqa: BLE001
                    log.error(
                        "fleet_bracket_reverify_failed: strategy_id=%d error=%s",
                        strategy.id, str(e),
                    )

            last_detail = detail
            if ok:
                recovered = True
                recovery_method = "cancelallorders + counter_market"
                break

        if recovered:
            # The broker flatten is necessary but not sufficient: keep the
            # quarantine until the ledger close and P&L receipt are durable.
            close_durable = False
            try:
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
                close_durable = self._close_position(strategy, exit_price, _EXIT_KIND_FLATTEN)
                if close_durable:
                    strategy._last_entry_bar_time = None
            except Exception as e:
                log.warning(
                    "orphan_recovery_close_position_failed: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )
            if not close_durable:
                log.error(
                    "orphan_recovery_close_not_durable: strategy_id=%d "
                    "broker_flat=true — retaining quarantine for ledger retry",
                    strategy.id,
                )
                return
            self._clear_orphan_state(strategy)
            log.warning(
                "orphan_recovery_succeeded: strategy_id=%d method=%s attempts=%d",
                strategy.id, recovery_method, recovery_attempts,
            )
            # #841: when the GLOBAL cancel did NOT confirm success, the recovering
            # seat's own wedged TP/SL legs may still be resting. On a now-flat
            # quarantined seat a later fill of a leftover leg = phantom re-entry.
            # Clear them if the fleet is now safe to global-cancel, else page
            # (CrossTrade exposes no per-order cancel). Gate on cancel_all_ok NOT
            # being True — covers the SKIP path (never attempted → None) AND the
            # FIRE path where the cancel webhook errored/was rejected (fired but
            # cancel_all_ok False/None → legs may remain). A confirmed-ok fired
            # cancel (cancel_all_ok is True) already cleared this seat's own legs →
            # net skipped. Best-effort; never let the net break recovery-success.
            if isinstance(last_detail, dict) and last_detail.get("cancel_all_ok") is not True:
                try:
                    await self._clear_recovered_seat_leftover_legs(strategy, ct_instrument)
                except Exception as e:  # noqa: BLE001
                    log.error(
                        "recovered_seat_leftover_leg_net_failed: strategy_id=%d error=%s",
                        strategy.id, str(e),
                    )
            # V4.1.40 (issue #239): Suppress orphan-recovery success alert on
            # forward-testing rows. The log line above is the audit trail.
            if not _should_alert_for_strategy(strategy):
                log.debug(
                    "telegram_suppressed_forward_test: alert=recovery_success strategy_id=%d account=%s",
                    strategy.id, strategy.broker_account_name,
                )
                record_fire(
                    "orphan_recovery_success", self._orphan_alert_subject(strategy),
                    severity=SEVERITY_INFO,
                    delivery_action=ACTION_DROP, delivered=False,
                )
            else:
                success_msg = format_recovery_success_msg(
                    strategy_name=strategy_name,
                    strategy_id=strategy.id,
                    instrument=ct_instrument,
                    account=strategy.broker_account_name,
                    method=recovery_method,
                )
                await audited_send(
                    self._send_telegram(success_msg),
                    alert_type="orphan_recovery_success",
                    subject_id=self._orphan_alert_subject(strategy),
                    severity=SEVERITY_INFO,
                    message=success_msg,
                )
            return

        # Auto-recovery exhausted. Send ONE final alert with everything we
        # tried and the manual clear_orphan command.  Suppress if the
        # strategy was cleared by an operator while we were sleeping
        # between attempts.
        if strategy.orphan_quarantined_at is None:
            return
        log.error(
            "orphan_recovery_exhausted: strategy_id=%d attempts=%d window_min=%d",
            strategy.id, recovery_attempts, window_minutes,
        )
        # V4.1.40 (issue #239): Suppress orphan-exhausted alert on forward-testing rows.
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=recovery_exhausted strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            return
        from src.live._alert_dedup import has_fired_once, record_fired_once
        subject = self._orphan_alert_subject(strategy)
        if await has_fired_once("orphan_recovery_exhausted", subject):
            log.info(
                "orphan_recovery_exhausted_alert_suppressed: strategy_id=%d",
                strategy.id,
            )
            return
        msg = format_recovery_exhausted_msg(
                strategy_name=strategy_name,
                strategy_id=strategy.id,
                instrument=ct_instrument,
                account=strategy.broker_account_name,
                primary_attempts=3,
                recovery_attempts=recovery_attempts,
                last_detail=last_detail,
            )
        delivered = await self._send_telegram(msg)
        record_fire(
            "orphan_recovery_exhausted", subject, severity=SEVERITY_CRITICAL,
            delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )
        if delivered:
            await record_fired_once("orphan_recovery_exhausted", subject)

    def _count_open_sibling_positions(self, exclude_strategy_id: int) -> int:
        """#831: count OPEN live_positions rows on strategies OTHER than this one.

        Drives the skip decision in attempt_second_path_flatten: when any other
        seat holds an open position, the GLOBAL cancelallorders would strip its
        protective stop, so recovery skips the cancel. Counts raw DB rows
        (loaded or not) — the global cancel strips a seat's stop regardless of
        whether it is currently loaded in memory. Fail-safe: on a DB error,
        return 1 so recovery ERRS TOWARD skipping the fleet-stripping cancel
        rather than firing it blind.
        """
        from sqlalchemy import text
        try:
            with get_db() as db:
                row = db.execute(
                    text(
                        "SELECT COUNT(*) AS n FROM live_positions "
                        "WHERE closed_at IS NULL AND live_strategy_id != :ex"
                    ),
                    {"ex": exclude_strategy_id},
                ).fetchone()
            return int(row.n) if row is not None else 0
        except Exception as e:  # noqa: BLE001
            log.warning(
                "count_open_sibling_positions_failed: exclude=%d error=%s — "
                "assuming siblings exposed (skip global cancel) (#831)",
                exclude_strategy_id, str(e),
            )
            return 1

    async def _count_open_sibling_positions_broker(
        self, exclude_account_name: str, exclude_instrument: str = "",
    ) -> int:
        """#841: count broker-OPEN sibling positions from CrossTrade /positions
        (all accounts, unfiltered).

        Closes the DB-vs-broker TOCTOU in the skip decision: a sibling that FILLED
        on the broker but is not yet booked to live_positions (sub-second fast-poll
        window) counts as 0 in _count_open_sibling_positions → the global cancel
        would fire and strip its stop. Broker /positions is the ground truth, so
        combining the two (max) closes the window.

        #898 gap-1: a sibling is any open broker position that is NOT the recovering
        seat's OWN — keyed on (account, instrument-root). The old code excluded the
        WHOLE recovering account (`account != exclude_account_name`), so a
        filled-but-unbooked sibling on the SAME account but a DIFFERENT instrument
        counted 0 and the global cancel could strip its stop. Now only the recovering
        seat's own (exclude_account_name, root(exclude_instrument)) pair is excluded;
        a same-account other-instrument open position counts as an exposed sibling.
        exclude_instrument defaults to "" (root "") — a value no real position carries
        — so an unspecified instrument excludes nothing and errs TOWARD skip (safe).

        CrossTrade's ?account= filter is broken, so get_positions(None) returns
        EVERY account's open positions; PositionInfo already drops flat (qty==0)
        rows. Counts DISTINCT (account, instrument-root) sibling pairs. Fail-safe:
        on a query error return 1 so recovery ERRS TOWARD skipping the
        fleet-stripping cancel, mirroring the DB counter's posture.

        raise_on_degraded=True (#841/#677) is CRITICAL here: without it a degraded
        /positions read (204/null/error-envelope) normalizes to [] — NOT an
        exception — so the count would be 0 and the fail-safe never fires, letting
        the global cancel strip a live sibling's stop. With it, a degraded read
        RAISES → the except below returns 1 (skip).
        """
        try:
            positions = await self.ct_trader.get_positions(None, raise_on_degraded=True)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "count_open_sibling_positions_broker_failed: exclude_account=%s error=%s — "
                "assuming siblings exposed (skip global cancel) (#841)",
                exclude_account_name, str(e),
            )
            return 1
        exclude_root = instrument_root(exclude_instrument)
        sibling_keys = {
            (p.account_name, instrument_root(getattr(p, "instrument", "") or ""))
            for p in positions
            if getattr(p, "net_pos", 0) != 0
            and not (
                p.account_name == exclude_account_name
                and instrument_root(getattr(p, "instrument", "") or "") == exclude_root
            )
        }
        return len(sibling_keys)

    async def _reverify_fleet_brackets_after_global_cancel(
        self, exclude_strategy_id: int,
    ) -> None:
        """#831: after a global cancelallorders fires in orphan recovery, that
        cancel strips the protective Working stop from EVERY account. Re-verify
        each loaded sibling seat holding an open bracketed position and route any
        confirmed-naked seat through the #575 _handle_naked_bracket machinery
        (immediate page + gated emergency-flatten).

        Scope: loaded siblings (self.strategies) with bracket-intent (tp_ticks>0
        AND sl_ticks>0) and an open live_positions row — the actively-trading
        seats a global cancel endangers. Prevention (skipping the cancel when
        siblings are exposed) protects ALL seats; this net is defense-in-depth
        for the loaded set and the concurrent race where a sibling opened between
        the snapshot and a fired cancel.

        Best-effort: a per-seat get_orders failure routes confirmed_naked=False
        (page-only — never auto-flatten an unconfirmable, possibly-still-bracketed
        position); nothing here raises into the recovery loop.
        """
        from sqlalchemy import text

        try:
            with get_db() as db:
                rows = db.execute(
                    text(
                        "SELECT DISTINCT live_strategy_id FROM live_positions "
                        "WHERE closed_at IS NULL AND live_strategy_id != :ex"
                    ),
                    {"ex": exclude_strategy_id},
                ).fetchall()
            open_ids = {r.live_strategy_id for r in rows}
        except Exception as e:  # noqa: BLE001
            log.error(
                "fleet_bracket_reverify_query_failed: exclude=%d error=%s",
                exclude_strategy_id, str(e),
            )
            return

        # #841: the DB open_ids set misses a sibling that FILLED on the broker but
        # is not yet booked to live_positions (the same TOCTOU the skip decision
        # closes). Union in loaded siblings whose BROKER account+instrument holds an
        # open position so a filled-but-unbooked sibling still gets re-verified for a
        # stripped stop. Key on account AND instrument (not account alone): a FLAT
        # loaded seat sharing a broker account with a DIFFERENT open seat must NOT be
        # dragged in — the #831 re-verify would then report the flat seat
        # confirmed-naked and, with auto-flatten on, closeposition against the open
        # sibling's REAL position. raise_on_degraded=True (#677): a degraded
        # /positions read RAISES (→ fall back to the DB set) instead of silently
        # returning [] and shrinking coverage below the #831 DB-only set.
        broker_open: list = []
        try:
            positions = await self.ct_trader.get_positions(None, raise_on_degraded=True)
            broker_open = [p for p in positions if getattr(p, "net_pos", 0) != 0]
        except Exception as e:  # noqa: BLE001
            log.warning(
                "fleet_bracket_reverify_broker_query_failed: exclude=%d error=%s — "
                "re-verifying DB-booked siblings only (#841)",
                exclude_strategy_id, str(e),
            )

        def _broker_has_open(seat) -> bool:
            seat_instr = (
                getattr(seat, "live_instrument_id", None)
                or getattr(seat, "instrument_id", "")
                or ""
            )
            for p in broker_open:
                if p.account_name != seat.broker_account_name:
                    continue
                # #898 gap-5: collision-safe ROOT equality (the shared matcher),
                # not the old bidirectional startswith — an SI seat must not be
                # dragged in by a SIL position on the same account.
                if instrument_matches(getattr(p, "instrument", "") or "", seat_instr):
                    return True
            return False

        siblings = [
            s for s in self.strategies
            if s.id != exclude_strategy_id
            and (s.id in open_ids or _broker_has_open(s))
        ]
        if not siblings:
            return

        log.warning(
            "fleet_bracket_reverify_start: global cancelallorders fired for strategy_id=%d — "
            "re-verifying %d sibling seat(s) for stripped protective stops (#831)",
            exclude_strategy_id, len(siblings),
        )

        # #898 gap-3: fail-CLOSED /orders read for the sibling re-verify. Without
        # raise_on_degraded a degraded /orders body normalizes to [] → the pure core
        # sees 'no Working STOP' → declares a bracketed sibling confirmed_naked (and,
        # with ralph_auto_flatten_on_naked_bracket on, flattens a HEALTHY seat).
        # raise_on_degraded=True RAISES → the core retries then pages 'unconfirmed'
        # (confirmed_naked=False), never auto-flattening on a degraded read. Mirrors
        # the #841 leftover-net _get_orders_fail_closed wrapper.
        async def _get_orders_strict(account_name):
            return await self.ct_trader.get_orders(account_name, raise_on_degraded=True)

        # Delegate to the dependency-injected pure core (unit-testable without
        # the executor). It reuses match_bracket_orders (identical naked-detection
        # as _try_save_bracket_order_ids) and routes confirmed-naked seats through
        # _handle_naked_bracket (page + gated emergency-flatten).
        outcomes = await reverify_siblings_after_global_cancel(
            siblings=siblings,
            get_orders=_get_orders_strict,
            on_naked=self._handle_naked_bracket,
        )
        naked = [o for o in outcomes if o.get("action") == "routed_naked"]
        if naked:
            log.error(
                "fleet_bracket_reverify_naked: global cancelallorders (strategy_id=%d) left "
                "%d sibling seat(s) routed to naked-bracket response: %s (#831)",
                exclude_strategy_id, len(naked), [o["strategy_id"] for o in naked],
            )

    async def _clear_recovered_seat_leftover_legs(
        self, strategy: LiveStrategy, ct_instrument: str,
    ) -> None:
        """#841 executor wiring for clear_recovered_seat_leftover_legs.

        After a recovered seat's flatten where the GLOBAL cancel was SKIPPED to
        protect the fleet (#831), the recovering seat's own wedged TP/SL legs may
        still be resting; on a now-flat seat a later fill = phantom re-entry.
        CrossTrade has no per-order cancel — so clear via the now-safe global cancel
        when no sibling is exposed, else page the operator. Best-effort; the pure
        core never raises. Injects the same DB+broker sibling re-check the skip
        decision uses (#841 TOCTOU close) and the #831 fleet re-verify net.
        """
        exclude_account = strategy.broker_account_name

        async def _siblings_exposed() -> int:
            return max(
                self._count_open_sibling_positions(strategy.id),
                await self._count_open_sibling_positions_broker(
                    exclude_account, ct_instrument,
                ),
            )

        def _on_unclearable(strat, instrument, order_ids, *, reason) -> None:
            self._notify_recovered_seat_leftover(strat, instrument, order_ids, reason)

        async def _fleet_reverify() -> None:
            await self._reverify_fleet_brackets_after_global_cancel(strategy.id)

        async def _get_orders_fail_closed(account_name):
            # #841 CRITICAL: fail-CLOSED read. A degraded /orders body normalizes to
            # [] without raise_on_degraded, so the leftover net would see 'no legs'
            # and declare the seat clean while a resting leg still rests (silent
            # phantom re-entry). raise_on_degraded=True RAISES → the pure core pages
            # 'unconfirmed' instead of assuming clean.
            return await self.ct_trader.get_orders(account_name, raise_on_degraded=True)

        outcome = await clear_recovered_seat_leftover_legs(
            strategy=strategy,
            ct_instrument=ct_instrument,
            get_orders=_get_orders_fail_closed,
            siblings_exposed=_siblings_exposed,
            cancel_all_orders=self.ct_trader.cancel_all_orders,
            on_unclearable=_on_unclearable,
            on_naked_reverify=_fleet_reverify,
        )
        log.info(
            "recovered_seat_leftover_leg_net_done: strategy_id=%d action=%s leftover=%s (#841)",
            strategy.id, outcome.get("action"), outcome.get("leftover_order_ids"),
        )

    def _notify_recovered_seat_leftover(
        self, strategy: LiveStrategy, instrument: str, order_ids: list, reason: str,
    ) -> None:
        """#841: single-shot operator page for leftover bracket legs on a recovered
        seat that could not be auto-cleared. Suppressed (log-only) on forward-test
        rows, mirroring the recovery-success/exhausted alerts. Schedules the
        telegram as a background task (mirrors _handle_naked_bracket) so it never
        blocks the recovery path, and never raises into the caller.
        """
        log.error(
            "recovered_seat_leftover_legs_page: strategy_id=%d account=%s instrument=%s "
            "order_ids=%s reason=%s (#841)",
            strategy.id, strategy.broker_account_name, instrument, order_ids, reason,
        )
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=leftover_legs strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            return
        strategy_name = self._strategy_names.get(
            strategy.strategy_type_id, strategy.strategy_type_id
        )
        msg = format_recovered_seat_leftover_msg(
            strategy_name=strategy_name,
            strategy_id=strategy.id,
            instrument=instrument,
            account=strategy.broker_account_name,
            order_ids=list(order_ids),
            reason=reason,
        )
        try:
            _task = asyncio.create_task(
                audited_send(
                    self._send_telegram(msg),
                    alert_type="leftover_legs", subject_id=f"{strategy.id}:{instrument}",
                    severity=SEVERITY_CRITICAL, message=msg,
                )
            )
            self._naked_bracket_tasks.add(_task)
            _task.add_done_callback(self._naked_bracket_tasks.discard)
        except RuntimeError as e:
            # No running loop (sync unit-test context). The ERROR log above is the
            # durable record; the telegram is best-effort.
            log.warning(
                "leftover_legs_page_schedule_failed: strategy_id=%d error=%s",
                strategy.id, str(e),
            )

    def _orphan_retry_due(self, strategy_id: int) -> bool:
        """V4.1.16: Throttled retry schedule for quarantined orphans.

        First retry at +60s, then +5m, +15m, +1h, then hourly. Avoids spamming
        CT every executor tick (~1s) while still attempting auto-recovery if
        broker comes back.
        """
        import time as _t
        if not hasattr(self, "_orphan_retry_state"):
            self._orphan_retry_state: dict[int, tuple[float, int]] = {}
        last, attempts = self._orphan_retry_state.get(strategy_id, (0.0, 0))
        backoffs = (60, 300, 900, 3600)
        wait = backoffs[min(attempts, len(backoffs) - 1)]
        now = _t.time()
        if now - last >= wait:
            self._orphan_retry_state[strategy_id] = (now, attempts + 1)
            return True
        return False

    def _clear_orphan_state(self, strategy: LiveStrategy) -> None:
        """V4.1.16: Clear orphan quarantine after successful auto-recovery.

        Called from the post-session sweep when a previously failed flatten
        finally succeeds. Manual clear (operator confirms broker is flat after
        a hand-flatten in NinjaTrader) goes through the clear_orphan CLI
        instead, which adds DB-side verification of broker state.

        V4.1.38 / issue #224: also acknowledges the Postgres-backed orphan
        dedup rows so the NEXT orphan-quarantine on this strategy re-alerts
        immediately instead of being suppressed under the prior incident's
        120-min dedup window. This supersedes the V4.1.37 in-memory
        `_orphan_alerted` set (PR #228) which was an explicit stopgap with
        a forward-compat note pointing here. Fired as a background task
        because this method is sync but `acknowledge` is async.
        """
        from sqlalchemy import text

        strategy.orphan_quarantined_at = None
        if hasattr(self, "_orphan_retry_state"):
            self._orphan_retry_state.pop(strategy.id, None)
        if hasattr(self, "_recovery_tasks"):
            self._recovery_tasks.pop(strategy.id, None)
        try:
            with get_db() as db:
                db.execute(
                    text("UPDATE live_strategies SET orphan_quarantined_at = NULL WHERE id = :id"),
                    {"id": strategy.id},
                )
        except Exception as e:
            log.error(
                "orphan_clear_persist_failed: strategy_id=%d error=%s",
                strategy.id, str(e),
            )
        # PR #230 review CRITICAL #3: do the ack DELETE SYNCHRONOUSLY here,
        # not via asyncio.ensure_future. The fire-and-forget version had a
        # real race: if _clear_orphan_state was called during shutdown, the
        # scheduled task could be silently dropped when the loop closed,
        # leaving a stale dedup row that suppresses the NEXT orphan alert
        # for up to 120 minutes. Sync DELETE is fast (one round-trip on a
        # PK-indexed row) and lands deterministically before this method
        # returns. Errors are swallowed: incident subjects include the
        # quarantine timestamp, so a stale row cannot suppress a later
        # distinct orphan event.
        try:
            with get_db() as db:
                db.execute(
                    text(
                        "DELETE FROM alert_dedup "
                        "WHERE alert_type IN ('orphan_quarantine', 'orphan_recovery_exhausted') "
                        "AND (subject_id = :s OR subject_id LIKE :prefix)"
                    ),
                    {"s": str(strategy.id), "prefix": f"{strategy.id}:%"},
                )
        except Exception as e:
            log.warning(
                "alert_dedup_acknowledge_inline_failed: strategy_id=%d error=%s",
                strategy.id, str(e),
            )

    @staticmethod
    def _crosstrade_limit_eligible(
        tp_ticks: int, sl_ticks: int, entry_price: Optional[float], tick_size: Optional[float],
    ) -> bool:
        """#750: single source of truth for "is the LIMIT format usable for this order?"

        Used by BOTH `_send_order_now` (to pick + honestly TAG the format) and
        `_execute_crosstrade` (to ROUTE), so the tag and the broker method invoked
        can never diverge (PR #913 review: a duplicated predicate that drifts would
        silently mis-tag an A/B sample). "limit" needs a real bracket (tp+sl>0), a
        positive reference price to anchor the marketable limit, AND a positive
        tick_size (else the limit can't be offset/aligned and would rest
        non-marketable). Anything else → atomic market entry.
        """
        return (
            tp_ticks > 0 and sl_ticks > 0
            and entry_price is not None and entry_price > 0
            and tick_size is not None and tick_size > 0
        )

    def _resolve_crosstrade_order_format(self, strategy: "LiveStrategy") -> str:
        """#750: pick the CrossTrade entry-order FORMAT for this seat.

        Per-seat allowlist (`ralph_crosstrade_limit_format_seats`, comma-separated
        live_strategies IDs) wins so BOTH formats can run concurrently on sim for a
        clean (non-time-confounded) A/B; otherwise the global default
        (`ralph_crosstrade_order_format`) applies. Fail-safe to "atomic" (the
        production format) on any settings/parse error — format selection must
        never block or change a real order beyond the A/B intent.

        SIM-ONLY ENFORCEMENT (PR #913 review): the marketable-limit format can
        no-fill/strand in a fast market where the atomic market entry cannot, so
        it must never drive a FUNDED account. The CrossTrade order is placed on a
        sim master, but a seat with `follower_accounts` fans the fill out to
        funded NT-Copier accounts — so a seat with ANY follower is treated as
        money-path and DOWNGRADED to atomic (loud WARN). This makes the SIM-ONLY
        intent structural, not doc-only.
        """
        try:
            from src.config import get_settings as _gs
            s = _gs()
            seats_raw = str(getattr(s, "ralph_crosstrade_limit_format_seats", "") or "")
            limit_seats = {tok.strip() for tok in seats_raw.split(",") if tok.strip()}
            if str(strategy.id) in limit_seats:
                fmt = "limit"
            else:
                default = str(getattr(s, "ralph_crosstrade_order_format", "atomic") or "atomic").strip().lower()
                fmt = "limit" if default == "limit" else "atomic"
            if fmt == "limit" and getattr(strategy, "follower_accounts", None):
                log.warning(
                    "crosstrade_limit_downgraded_funded_followers: strategy_id=%s followers=%d "
                    "— limit format is SIM-ONLY, using atomic",
                    getattr(strategy, "id", "?"), len(strategy.follower_accounts),
                )
                return "atomic"
            return fmt
        except Exception as e:  # noqa: BLE001
            log.warning(
                "crosstrade_order_format_resolve_error: strategy_id=%s error=%s — defaulting atomic",
                getattr(strategy, "id", "?"), str(e),
            )
            return "atomic"

    async def _execute_crosstrade(
        self, strategy: LiveStrategy, action: str, quantity: int,
        tp_ticks: int, sl_ticks: int, instrument: str,
        entry_price: Optional[float] = None,
        order_format: str = "atomic",
    ):
        """Execute via CrossTrade webhook. TP/SL in ticks — no conversion needed.

        `order_format` is the ALREADY-RESOLVED format for this seat
        ("atomic" | "limit"); the caller (`_send_order_now`) owns resolution and
        the limit→atomic fallback (it holds `entry_price`). "limit" (the #750
        marketable-limit-entry bracket) delegates to `place_limit_bracket`;
        "atomic" (or anything else) is the existing market-entry `place_bracket`.
        Returns the single broker result (unchanged contract).
        """
        if tp_ticks > 0 and sl_ticks > 0:
            if order_format == "limit" and self._crosstrade_limit_eligible(
                tp_ticks, sl_ticks, entry_price, getattr(strategy, "tick_size", None),
            ):
                try:
                    from src.config import get_settings as _gs
                    buffer_ticks = max(0, int(_gs().ralph_crosstrade_limit_buffer_ticks))
                except Exception:  # noqa: BLE001
                    buffer_ticks = 4
                return await self.ct_trader.place_limit_bracket(
                    account_name=strategy.broker_account_name,
                    instrument_id=instrument,
                    action=action,
                    quantity=quantity,
                    entry_price=entry_price,
                    tick_size=float(strategy.tick_size or 0.0),
                    tp_ticks=tp_ticks,
                    sl_ticks=sl_ticks,
                    buffer_ticks=buffer_ticks,
                )
            return await self.ct_trader.place_bracket(
                account_name=strategy.broker_account_name,
                instrument_id=instrument,
                action=action,
                quantity=quantity,
                tp_ticks=tp_ticks,
                sl_ticks=sl_ticks,
            )
        else:
            return await self.ct_trader.place_order(
                account_name=strategy.broker_account_name,
                instrument_id=instrument,
                action=action,
                order_type="MARKET",
                quantity=quantity,
            )

    async def _execute_tradovate(
        self, strategy: LiveStrategy, action: str, quantity: int,
        tp_ticks: int, sl_ticks: int,
    ):
        """Execute via Tradovate API. Converts ticks to points."""
        if strategy.contract_id is None:
            log.error("no_contract_id: strategy_id=%d", strategy.id)
            from src.tradovate.trading import OrderResult
            return OrderResult(order_id=0, status="Rejected", error="No contract ID")

        if tp_ticks > 0 and sl_ticks > 0:
            tp_points = tp_ticks * strategy.tick_size
            sl_points = sl_ticks * strategy.tick_size
            log.info(
                "tick_to_point_conversion: tp_ticks=%d sl_ticks=%d tick_size=%f tp_points=%f sl_points=%f",
                tp_ticks, sl_ticks, strategy.tick_size, tp_points, sl_points,
            )
            return await self.trader.place_bracket(
                account_id=strategy.tradovate_account_id,
                contract_id=strategy.contract_id,
                action=action,
                quantity=quantity,
                take_profit_points=tp_points,
                stop_loss_points=sl_points,
                symbol=strategy.contract_symbol,
            )
        else:
            return await self.trader.place_order(
                account_id=strategy.tradovate_account_id,
                contract_id=strategy.contract_id,
                action=action,
                order_type="Market",
                quantity=quantity,
                symbol=strategy.contract_symbol,
            )

    def _save_strategy_state(self, strategy: LiveStrategy) -> None:
        """Persist strategy runtime state to database."""
        from sqlalchemy import text

        with get_db() as db:
            db.execute(
                text("""
                    UPDATE live_strategies
                    SET current_position = :pos, daily_pnl = :dpnl,
                        total_pnl = :tpnl, last_signal_time = :lst,
                        last_trade_date = :ltd, updated_at = NOW()
                    WHERE id = :id
                """),
                {
                    "id": strategy.id,
                    "pos": strategy.current_position,
                    "dpnl": strategy.daily_pnl,
                    "tpnl": strategy.total_pnl,
                    "lst": strategy.last_signal_time,
                    "ltd": strategy.last_trade_date,
                },
            )

    def _write_session_events(self, session_date: date) -> None:
        """Write one session_events row per enabled live_strategy for the given session_date.

        Wired into the daily-reset boundary in run() (and once at startup) so the
        session_events table records true session-eligibility — every enabled
        strategy gets a row regardless of whether it actually fired a signal that
        day. scripts/refresh_bench.ts observeSim queries this table directly.

        Idempotent: ON CONFLICT (session_date, live_strategy_id) DO NOTHING means a
        same-day re-invocation (post-restart, post-reload) is a no-op.

        Source spec: GitHub issue #262 (FU-2026-05-20-SESSION-EVENTS-TABLE).
        Migration:   engine/migrations/v5.2.1_session_events.sql.

        ANTI-CRITERION: this method does NOT touch the signal-emission or
        trade-execution path. It writes one INSERT per strategy at a day-boundary
        moment that the executor is already at; nothing downstream branches on
        its success or failure.
        """
        from sqlalchemy import text

        if not self.strategies:
            return

        rows_written = 0
        errors = 0
        for strat in self.strategies:
            session = strat.session
            if session is None:
                # No session config = always-on strategy; skip eligibility tracking.
                # (load_strategies always attaches a SessionConfig from
                # session_start/session_end DB columns, so this branch is
                # defensive.)
                continue

            try:
                tz = ZoneInfo(session.timezone)
                start_dt = datetime.combine(session_date, session.start_time, tzinfo=tz)
                # Overnight window: end_time falls on the next calendar day.
                if session.start_time > session.end_time:
                    end_date = session_date.fromordinal(session_date.toordinal() + 1)
                else:
                    end_date = session_date
                end_dt = datetime.combine(end_date, session.end_time, tzinfo=tz)

                with get_db() as db:
                    result = db.execute(
                        text("""
                            INSERT INTO session_events (
                                session_date,
                                live_strategy_id,
                                sim_account_id,
                                eligibility_window_start,
                                eligibility_window_end
                            ) VALUES (
                                :session_date,
                                :live_strategy_id,
                                :sim_account_id,
                                :window_start,
                                :window_end
                            )
                            ON CONFLICT (session_date, live_strategy_id) DO NOTHING
                        """),
                        {
                            "session_date": session_date,
                            "live_strategy_id": strat.id,
                            "sim_account_id": strat.sim_account_id,
                            "window_start": start_dt,
                            "window_end": end_dt,
                        },
                    )
                    if result.rowcount and result.rowcount > 0:
                        rows_written += 1
            except Exception as e:
                errors += 1
                # Failure-mode discipline (feedback_schema_column_existence_vs_population):
                # log.error so the operator sees the gap, but DO NOT propagate.
                # session_events writes are non-blocking for trade execution.
                log.error(
                    "session_event_write_failed: strategy_id=%d session_date=%s err=%s",
                    strat.id, session_date, str(e),
                )

        log.info(
            "session_events_written: session_date=%s rows=%d errors=%d total_strategies=%d",
            session_date, rows_written, errors, len(self.strategies),
        )

    def _record_order(
        self,
        strategy: LiveStrategy,
        signal: dict,
        result,
        entry_timing_mode: Optional[str] = None,
        decision_fingerprint: Optional[str] = None,
    ) -> Optional[int]:
        """Record an order in the live_orders table. Returns the DB row id.

        v5.2.3 / issue #320: persist `entry_timing_mode` as an immutable
        per-fill snapshot at INSERT time. The caller (`_send_order_now`) passes
        the mode the order was dispatched under — NOT the current live value
        on `strategy.entry_timing_mode`, which is mutable and would re-attribute
        historical fills if an operator flips the strategy mid-window. The
        A/B report (scripts/entry_timing_ab_report.py) GROUPs BY this column
        instead of live_strategies.entry_timing_mode for exactly this reason.

        Backwards-compatible: `entry_timing_mode=None` leaves the column NULL,
        which the backfill in migration v5.2.3 will set to 'signal_close' for
        legacy rows. New rows must always pass the mode.
        """
        from sqlalchemy import text

        order_id = getattr(result, "order_id", 0) or getattr(
            result, "entry_order_id", 0
        )
        status = getattr(result, "status", "Unknown")

        error_msg = getattr(result, "error", None) or ""

        with get_db() as db:
            row = db.execute(
                text("""
                    INSERT INTO live_orders
                    (live_strategy_id, tradovate_order_id, contract_symbol,
                     action, order_type, quantity, status, signal_reason,
                     error_message, entry_timing_mode, effective_account,
                     decision_fingerprint)
                    VALUES (:sid, :oid, :sym, :act, :otype, :qty, :status,
                            :reason, :err, :etm, :effective_account,
                            :decision_fingerprint)
                    RETURNING id
                """),
                {
                    "sid": strategy.id,
                    "oid": order_id,
                    "sym": strategy.live_instrument_id or strategy.instrument_id,
                    "act": signal["action"],
                    "otype": "Bracket" if "tp_ticks" in strategy.parameters else "Market",
                    "qty": strategy.live_quantity or int(strategy.contract_size),
                    "status": status,
                    "reason": signal.get("reason", ""),
                    "err": error_msg[:500] if error_msg else None,
                    "etm": entry_timing_mode,
                    "effective_account": strategy.broker_account_name or None,
                    "decision_fingerprint": decision_fingerprint,
                },
            ).fetchone()
            return row[0] if row else None

    async def _check_fills(self) -> None:
        """Check broker for fill status.

        CrossTrade: Uses REST API position queries + IBKR bar data for fill detection.
        Tradovate: Uses orderStrategy + fills APIs (original V4.0.5 logic).
        """
        import time as _time

        now = _time.time()
        if now - self._last_fill_check < self._fill_check_interval:
            return
        self._last_fill_check = now

        if self.broker == "crosstrade":
            await self._check_fills_crosstrade()
            return

        # === Tradovate fill checking (original logic) ===

        # Collect all account IDs from strategies
        account_ids = {s.tradovate_account_id for s in self.strategies}
        if not account_ids:
            return

        # Fetch Tradovate data: order strategies, fills, and positions
        all_tv_strategies: dict[int, dict] = {}  # strategyId -> strategy data
        all_fills: list[dict] = []
        all_positions: dict[tuple[int, int], dict] = {}  # (accountId, contractId) -> position

        for account_id in account_ids:
            try:
                tv_strategies = await self.client.get_order_strategies(account_id)
                for s in tv_strategies:
                    all_tv_strategies[s["id"]] = s
            except Exception as e:
                log.warning("fill_check_strategy_error: account=%d error=%s", account_id, str(e))

            try:
                fills = await self.client.get_fills(account_id)
                all_fills.extend(fills)
            except Exception as e:
                log.warning("fill_check_fills_error: account=%d error=%s", account_id, str(e))

            try:
                positions = await self.client.get_positions(account_id)
                for p in positions:
                    cid = p.get("contractId")
                    if cid:
                        all_positions[(account_id, cid)] = p
            except Exception as e:
                log.warning("fill_check_position_error: account=%d error=%s", account_id, str(e))

        # Build fill lookup: orderId -> fill data
        fill_by_order_id: dict[int, dict] = {f["orderId"]: f for f in all_fills if "orderId" in f}
        # Also index by (contractId, action) for fallback matching
        fills_by_contract: dict[int, list[dict]] = {}
        for f in all_fills:
            cid = f.get("contractId")
            if cid:
                fills_by_contract.setdefault(cid, []).append(f)

        # 1. Check pending orders (just-placed, in memory) AND stuck DB orders
        await self._process_order_updates(all_tv_strategies, fill_by_order_id, fills_by_contract)

        # 2. Detect TP/SL exits via position check (fallback for edge cases)
        strategies_with_pending = {o["strategy"].id for o in self._pending_orders}
        for strategy in self.strategies:
            if strategy.current_position == 0:
                continue
            if strategy.id in strategies_with_pending:
                continue

            key = (strategy.tradovate_account_id, strategy.contract_id)
            pos = all_positions.get(key)

            if pos is None or pos.get("netPos", 0) == 0:
                # Try to get exit price from fills first
                exit_price = self._find_exit_price(
                    strategy, fills_by_contract.get(strategy.contract_id, [])
                )
                if not exit_price:
                    instrument = strategy.live_instrument_id or strategy.instrument_id
                    bars = self.md_feed.get_bars(instrument, limit=1)
                    exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0

                log.info(
                    "tp_sl_exit_detected: strategy_id=%d prev_pos=%d exit_price=%.2f",
                    strategy.id, strategy.current_position, exit_price,
                )
                if not self._close_position(strategy, exit_price, _EXIT_KIND_BRACKET):
                    log.error(
                        "tp_sl_exit_close_not_durable: strategy_id=%d "
                        "exit_price=%.4f — preserving retryable state",
                        strategy.id, exit_price,
                    )

        # 3. Update current prices for all open positions
        await self._update_position_prices()

    async def _process_order_updates(
        self,
        tv_strategies: dict[int, dict],
        fill_by_order_id: dict[int, dict],
        fills_by_contract: dict[int, list[dict]],
    ) -> None:
        """Process fill updates for pending orders and stuck DB orders."""
        from sqlalchemy import text

        # Combine: in-memory pending orders + stuck DB orders
        orders_to_check: list[dict] = []

        # Add pending orders (from current session)
        for pending in self._pending_orders:
            orders_to_check.append({
                "source": "pending",
                "pending": pending,
                "order_db_id": pending["order_db_id"],
                "tradovate_order_id": pending["tradovate_order_id"],
                "strategy": pending["strategy"],
                "action": pending["action"],
                "quantity": pending["quantity"],
            })

        # Add stuck orders from DB (handles restart recovery)
        pending_db_ids = [o["order_db_id"] for o in self._pending_orders]
        with get_db() as db:
            stuck = db.execute(
                text("""
                    SELECT lo.id, lo.tradovate_order_id, lo.action, lo.quantity,
                           lo.live_strategy_id, lo.contract_symbol
                    FROM live_orders lo
                    WHERE lo.status = 'ActiveStrategy'
                    AND lo.tradovate_order_id IS NOT NULL
                    AND NOT (lo.id = ANY(:pending_ids))
                """),
                {"pending_ids": pending_db_ids or [0]},
            ).fetchall()

        for row in stuck:
            # Find the matching strategy
            strategy = None
            for s in self.strategies:
                if s.id == row.live_strategy_id:
                    strategy = s
                    break

            orders_to_check.append({
                "source": "db_stuck",
                "pending": None,
                "order_db_id": row.id,
                "tradovate_order_id": row.tradovate_order_id,
                "strategy": strategy,
                "action": row.action,
                "quantity": row.quantity,
            })

        # Process each order
        resolved_pending = []
        for order in orders_to_check:
            tv_id = order["tradovate_order_id"]
            tv_strat = tv_strategies.get(tv_id)

            if not tv_strat:
                continue  # Not found on Tradovate — may be too old or different account

            tv_status = tv_strat.get("status", "")

            # Still active — nothing to do yet
            if tv_status == "ActiveStrategy":
                continue

            # Strategy completed or failed — find fill data
            if tv_status == "ExecutionFailed":
                log.warning(
                    "order_execution_failed: order_db_id=%d tv_id=%d",
                    order["order_db_id"], tv_id,
                )
                self._update_order_status(order["order_db_id"], "Failed")
                if order["source"] == "pending":
                    resolved_pending.append(order["pending"])
                    # Reverse the position change that was optimistically applied
                    if order["strategy"]:
                        strat = order["strategy"]
                        if order["action"] == "Buy":
                            strat.current_position -= order["quantity"]
                        else:
                            strat.current_position += order["quantity"]
                        self._save_strategy_state(strat)

                        # Track consecutive failures — pause after 3
                        import time as _time
                        fails = self._consecutive_failures.get(strat.id, 0) + 1
                        self._consecutive_failures[strat.id] = fails
                        if fails >= 3:
                            pause_minutes = 30
                            self._failure_pause_until[strat.id] = _time.time() + pause_minutes * 60
                            log.error(
                                "strategy_paused_consecutive_failures: strategy_id=%d failures=%d pause_minutes=%d",
                                strat.id, fails, pause_minutes,
                            )
                continue

            # Strategy completed (ExecutionInterrupted, etc.) — look for entry fill
            contract_id = tv_strat.get("contractId")
            entry_fill = fill_by_order_id.get(tv_id + 1)  # Entry order = strategy + 1

            if not entry_fill and contract_id:
                # Fallback: match by contractId + action + timestamp
                tv_timestamp = tv_strat.get("timestamp", "")
                entry_fill = self._find_matching_fill(
                    fills_by_contract.get(contract_id, []),
                    order["action"],
                    tv_timestamp,
                )

            if entry_fill:
                fill_price = float(entry_fill.get("price", 0))
                fill_qty = int(entry_fill.get("qty", order["quantity"]))
                fill_ts = entry_fill.get("timestamp", "")

                log.info(
                    "fill_detected: order_db_id=%d tv_id=%d price=%.2f qty=%d ts=%s",
                    order["order_db_id"], tv_id, fill_price, fill_qty, fill_ts,
                )

                # Reset consecutive failure counter on success
                if order["strategy"]:
                    self._consecutive_failures[order["strategy"].id] = 0

                self._update_order_fill(
                    order["order_db_id"],
                    fill_price=fill_price,
                    quantity=fill_qty,
                    fill_timestamp=fill_ts,
                )
                self._record_fill(order["order_db_id"], fill_price, fill_qty)

                # Create position if strategy is known and this is a fresh detection
                if order["strategy"] and order["source"] == "pending":
                    self._create_position(order["strategy"], order, fill_price)

                # Look for exit fill (opposite direction, later timestamp)
                if contract_id:
                    exit_action = "Sell" if order["action"] == "Buy" else "Buy"
                    exit_fill = self._find_matching_fill(
                        fills_by_contract.get(contract_id, []),
                        exit_action,
                        fill_ts,  # Must be after entry
                    )
                    if exit_fill and order["strategy"]:
                        exit_price = float(exit_fill.get("price", 0))
                        log.info(
                            "exit_fill_detected: order_db_id=%d exit_price=%.2f",
                            order["order_db_id"], exit_price,
                        )
                        # #570 (Forge CRITICAL-B): a confirmed round-trip closed
                        # against a REAL matched opposite-side exit fill is the
                        # detector's target class (stale entry + real exit), so it
                        # is BRACKET, not flatten — the move-vs-bracket invariant
                        # applies and a stale-entry phantom here must not be missed.
                        if not self._close_position(order["strategy"], exit_price, _EXIT_KIND_BRACKET):
                            log.error(
                                "exit_fill_close_not_durable: order_db_id=%d "
                                "exit_price=%.4f — preserving retryable state",
                                order["order_db_id"], exit_price,
                            )
            else:
                # No fill found but strategy completed — mark as completed without fill
                log.warning(
                    "order_completed_no_fill: order_db_id=%d tv_id=%d tv_status=%s",
                    order["order_db_id"], tv_id, tv_status,
                )
                self._update_order_status(order["order_db_id"], tv_status)

            if order["source"] == "pending":
                resolved_pending.append(order["pending"])

        # Remove resolved pending orders
        for p in resolved_pending:
            if p in self._pending_orders:
                self._pending_orders.remove(p)

    def _find_matching_fill(
        self, fills: list[dict], action: str, after_timestamp: str
    ) -> Optional[dict]:
        """Find a fill matching action that occurred after the given timestamp."""
        for f in sorted(fills, key=lambda x: x.get("timestamp", "")):
            if f.get("action") == action and f.get("timestamp", "") >= after_timestamp:
                return f
        return None

    def _find_exit_price(self, strategy: LiveStrategy, fills: list[dict]) -> float:
        """Try to find exit fill price from Tradovate fills data."""
        if not fills:
            return 0.0

        # Exit is opposite of current position direction
        exit_action = "Sell" if strategy.current_position > 0 else "Buy"
        # Sort by timestamp descending — most recent fill is likely the exit
        for f in sorted(fills, key=lambda x: x.get("timestamp", ""), reverse=True):
            if f.get("action") == exit_action:
                return float(f.get("price", 0))
        return 0.0

    def _update_order_fill(
        self, order_db_id: int, fill_price: float, quantity: int,
        fill_timestamp: str = "",
    ) -> None:
        """Update a live_order with fill information."""
        from sqlalchemy import text

        # Use Tradovate fill timestamp if available, otherwise NOW()
        if fill_timestamp:
            with get_db() as db:
                db.execute(
                    text("""
                        UPDATE live_orders
                        SET status = 'Filled', avg_fill_price = :price,
                            filled_quantity = :qty, filled_at = CAST(:ts AS timestamptz)
                        WHERE id = :id AND status != 'Filled'
                    """),
                    {"id": order_db_id, "price": fill_price, "qty": quantity, "ts": fill_timestamp},
                )
        else:
            with get_db() as db:
                db.execute(
                    text("""
                        UPDATE live_orders
                        SET status = 'Filled', avg_fill_price = :price,
                            filled_quantity = :qty, filled_at = NOW()
                        WHERE id = :id AND status != 'Filled'
                    """),
                    {"id": order_db_id, "price": fill_price, "qty": quantity},
                )

    def _lookup_broker_fill_time(
        self, account: str, base_symbol: str, action: str, placed_at,
    ) -> str:
        """Issue #409 (Tier 1): return the BROKER's real fill timestamp for this
        entry, as an ISO string, or "" if no matching execution is found.

        CrossTrade fill detection is poll-based, so `_update_order_fill` otherwise
        stamps `filled_at = NOW()` at the moment the poll *notices* the fill —
        inflating the measured `created_at → filled_at` round-trip by the poll
        lag (~3s), not broker execution time. NinjaTrader pushes the real fill to
        `nt_executions` (`nt_time`) in ~ms via the ralph-nt-webhook channel. When a
        matching entry execution exists we stamp its broker time; otherwise the
        caller falls back to NOW() (current behavior), so this can only improve
        fidelity, never block a fill.

        Match = account + base instrument + entry side within a window around
        placed_at. `nt_time` is the BROKER clock and routinely precedes placed_at
        (the order is dispatched before the fill stamp propagates back), so the
        lower bound is backed off 120s. `max_positions=1` means at most one matching
        entry fill exists in the window, so this cannot grab a foreign order's fill.
        Reusing the exact match shape of `_try_nt_execution_recovery`.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account or not action:
            return ""
        entry_side = "Long" if action == "Buy" else "Short"
        try:
            start_t = placed_at - timedelta(seconds=120)
            end_t = placed_at + timedelta(seconds=120)
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": entry_side,
                        "start_t": start_t,
                        "end_t": end_t,
                    },
                ).fetchone()
            if row and row.nt_time is not None:
                return row.nt_time.isoformat()
        except Exception as e:  # noqa: BLE001 — fill-time lookup must never break fill handling
            log.debug(
                "broker_fill_time_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
        return ""

    def _lookup_broker_entry_fill_price(
        self, account: str, base_symbol: str, action: str, placed_at,
    ) -> float:
        """Issue #461: return the BROKER's REAL traded-contract entry fill price
        (``nt_executions.price``) for this entry, or 0.0 if none/error.

        The entry-side sibling of #454's ``_lookup_broker_exit_fill_price``. The
        live executor marks gold against the ``.v.0`` continuous (~4505) while the
        real NinjaTrader-traded contract fills ~24pts lower (~4480); CrossTrade's
        REST ``/positions`` avg_price and the IBKR ``.v.0`` mark are in different
        reference frames. NinjaTrader pushes the real traded-contract fill to
        ``nt_executions`` (``price``) in ~ms. When a matching entry execution
        exists we prefer its real fill price; otherwise the caller falls back to
        the CT price (current behavior), so this can only improve fidelity, never
        block a fill.

        Match shape is identical to ``_lookup_broker_fill_time``: account + base
        instrument + entry side within ``placed_at`` +/- 120s.

        #570 (M4, Forge): a single logical entry can split into multiple partial
        fills at different prices. The prior ``ORDER BY nt_time ASC LIMIT 1`` took
        only the FIRST partial, mis-stating the effective entry for a multi-fill
        entry. Return the QUANTITY-WEIGHTED average ``SUM(price*quantity)/
        SUM(quantity)`` across the partials — but ANCHORED to the earliest matching
        fill's ``order_id`` (Forge CRITICAL-A): aggregating the whole ``placed_at
        +/- 120s`` window UNANCHORED would blend a prior/next same-side trip's fill
        into the booked entry (this result feeds ``_resolve_entry_fill_price`` ->
        realized P&L AND the stale-fill detector, so contamination corrupts the
        money path). ``nt_executions.order_id`` is 100% populated and partials of
        one entry share it, so the order_id anchor captures exactly this entry's
        partials and excludes other trips. Equals the single price for a one-fill
        entry (strict superset of the old behaviour); falls back to the single
        earliest fill if ``order_id`` is NULL, and to ``AVG(price)`` if quantities
        are all NULL/0. Fail-safe: any error returns 0.0, logged at debug.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account or not action:
            return 0.0
        entry_side = "Long" if action == "Buy" else "Short"
        try:
            start_t = placed_at - timedelta(seconds=120)
            end_t = placed_at + timedelta(seconds=120)
            params = {
                "account": account,
                "instr_like": base_symbol + "%",
                "side": entry_side,
                "start_t": start_t,
                "end_t": end_t,
            }
            with get_db() as db:
                # 1) Earliest matching fill -> anchor order_id for THIS entry.
                first = db.execute(
                    text("""
                        SELECT order_id, price
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                          AND price IS NOT NULL
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    params,
                ).fetchone()
                if first is None or first.price is None:
                    return 0.0
                # No order_id to anchor a partial cluster -> single earliest fill
                # (exactly the old LIMIT 1 behaviour; never contaminate).
                if first.order_id is None:
                    return float(first.price)
                # 2) Quantity-weighted average over ONLY this order's partials.
                agg = db.execute(
                    text("""
                        SELECT
                          SUM(price * COALESCE(quantity, 0)) AS pq,
                          SUM(COALESCE(quantity, 0))         AS q,
                          AVG(price)                         AS avg_price,
                          COUNT(*)                           AS n
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND order_id = :order_id
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                          AND price IS NOT NULL
                    """),
                    {**params, "order_id": first.order_id},
                ).fetchone()
            if agg is None or not agg.n:
                return float(first.price)
            # Quantity-weighted average when quantities are present and positive;
            # otherwise fall back to the simple price average, then the single fill,
            # so a NULL/0-quantity row never discards a real price.
            if agg.q is not None and float(agg.q) > 0 and agg.pq is not None:
                return float(agg.pq) / float(agg.q)
            if agg.avg_price is not None:
                return float(agg.avg_price)
            return float(first.price)
        except Exception as e:  # noqa: BLE001 — entry-fill-price lookup must never break fill handling
            log.debug(
                "broker_entry_fill_price_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
        return 0.0

    def _lookup_broker_fill_price_since(
        self, account: str, base_symbol: str, action: str, since_ts,
    ) -> float:
        """#654 detection helper: forward-only variant of ``_lookup_broker_entry_fill_price``.

        The existing helper uses a ±120 s window so it can match fills from
        *before* ``since_ts`` — correct when refining price from an already-
        confirmed CT REST position, but a false-positive source when used as a
        detection trigger.  A fast-close/fast-reopen cycle within 120 s would
        return the *prior* entry fill, phantom-detecting a fill before the
        broker executes the new order.

        This variant starts the window at ``since_ts`` (no backward extension),
        ensuring only fills AFTER order placement can trigger detection.

        Called via ``asyncio.to_thread`` from ``_fast_poll_after_send`` so the
        sync ``get_db()`` call does not block the event loop.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account or not action:
            return 0.0
        entry_side = "Long" if action == "Buy" else "Short"
        try:
            end_t = since_ts + timedelta(seconds=120)
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT price
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :since_ts
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": entry_side,
                        "since_ts": since_ts,
                        "end_t": end_t,
                    },
                ).fetchone()
            if row and row.price is not None:
                return float(row.price)
        except Exception as e:  # noqa: BLE001 — detection helper must never break fill handling
            log.debug(
                "broker_fill_price_since_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
        return 0.0

    def _lookup_broker_fill_price_since_root(
        self, account: str, base_symbol: str, action: str, since_ts,
    ) -> float:
        """#1854: root-equality variant of ``_lookup_broker_fill_price_since``.

        Identical contract (forward-only entry-fill price from nt_executions,
        called via ``asyncio.to_thread``), but instrument identity is the #898
        collision-safe ROOT (``split_part(instrument,' ',1)`` equality) instead
        of a ``LIKE 'base%'`` prefix — a SIL fill on the same account must never
        trigger an SI seat's flatten. nt_executions instrument values are NT
        full names ("SI DEC26"), so first-token equality is the faithful
        collision-safe match; a glued form would false-NEGATIVE (missed trigger)
        and fall through to the CT REST failsafe, never false-positive.
        """
        from datetime import timedelta
        from sqlalchemy import text

        if not account or not action:
            return 0.0
        entry_side = "Long" if action == "Buy" else "Short"
        root = instrument_root(base_symbol)
        if not root:
            return 0.0
        try:
            end_t = since_ts + timedelta(seconds=120)
            with get_db() as db:
                row = db.execute(
                    text("""
                        SELECT price
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND split_part(instrument, ' ', 1) = :root
                          AND side = :side
                          AND nt_time >= :since_ts
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "root": root,
                        "side": entry_side,
                        "since_ts": since_ts,
                        "end_t": end_t,
                    },
                ).fetchone()
            if row and row.price is not None:
                return float(row.price)
        except Exception as e:  # noqa: BLE001 — detection helper must never break fill handling
            log.debug(
                "broker_fill_price_since_root_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
        return 0.0

    def _resolve_entry_fill_price(
        self, strategy: "LiveStrategy", ct_price: float, instrument: str,
        account: str, action: str, placed_at,
    ) -> tuple[float, str]:
        """Issue #461 (fix #1+#3): resolve the entry price to BOOK, preferring the
        real traded-contract fill over the CrossTrade ``avg_price`` / ``.v.0`` mark.

        Returns ``(price_to_book, source)`` with ``source`` one of
        ``"broker"`` | ``"ct"`` | ``"ct_suspect"``. This method NEVER returns a
        signal to leave the order pending — a detected CT fill is a REAL broker
        position and MUST be booked + exit-managed by Ralph (#461 fix #3
        invariant; supersedes #453's leave-pending-on-price-quality semantics).
        Under ``RALPH_LIVE_BACKTEST_FAITHFUL`` this is automatically observe-only
        because no path here can block a fill.

        Resolution order:
          1. If NinjaTrader has the real traded-contract entry fill
             (``_lookup_broker_entry_fill_price`` > 0) -> BOOK that price. Log an
             observe-only divergence line + audit row if it materially diverges
             from the CT price (gold's ~24pt frame offset).
          2. Otherwise -> BOOK the CT price. If the CT price deviates from the
             ``.v.0`` mark beyond the band, tag it ``"ct_suspect"`` and emit an
             observe-only audit row (the old reject-and-leave-pending path is
             gone — we book and watch).
        """
        base_symbol = instrument.replace(".v.0", "").replace(" ", "").split(" ")[0]
        broker = self._lookup_broker_entry_fill_price(account, base_symbol, action, placed_at)

        # Band: 2 * sl_ticks * tick_size, else 0.5% of the reference price.
        sl_ticks = int(strategy.parameters.get("sl_ticks", 0) or 0)

        if broker > 0:
            band = 2.0 * sl_ticks * strategy.tick_size if sl_ticks > 0 else 0.005 * broker
            if abs(broker - float(ct_price)) > band:
                log.info(
                    "entry_fill_ct_vs_broker_divergence: strategy_id=%d instrument=%s "
                    "ct=%.4f broker=%.4f band=%.4f — booking real traded-contract fill (#461)",
                    strategy.id, instrument, float(ct_price), broker, band,
                )
                self._record_rejection_event(
                    event_type="entry_fill_ct_broker_divergence",
                    strategy_id=strategy.id,
                    sim_account=account,
                    instrument=instrument,
                    reason=f"ct={ct_price:.4f} broker={broker:.4f} band={band:.4f}",
                    action_taken="booked_broker_price",
                )
            return (broker, "broker")

        # No broker corroboration yet — fall back to the CT price, but flag a
        # suspect deviation from the .v.0 mark for observability (observe-only;
        # we BOOK regardless).
        try:
            bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
        except Exception as e:  # noqa: BLE001 — never let marking break dispatch
            log.warning(
                "entry_fill_resolve_no_mark: strategy_id=%d instrument=%s error=%s "
                "— booking CT price unvalidated (#461)",
                strategy.id, instrument, str(e), exc_info=True,
            )
            return (float(ct_price), "ct")
        if bars is None or bars.empty:
            return (float(ct_price), "ct")
        mark = float(bars.iloc[-1]["Close"])
        if mark <= 0:
            return (float(ct_price), "ct")
        band = 2.0 * sl_ticks * strategy.tick_size if sl_ticks > 0 else 0.005 * mark
        deviation = abs(float(ct_price) - mark)
        if deviation > band:
            log.warning(
                "entry_fill_suspect_no_broker_corroboration: strategy_id=%d instrument=%s "
                "ct=%.4f mark=%.4f deviation=%.4f band=%.4f — booking CT price "
                "(observe-and-proceed, #461)",
                strategy.id, instrument, float(ct_price), mark, deviation, band,
            )
            self._record_rejection_event(
                event_type="entry_fill_suspect_no_broker",
                strategy_id=strategy.id,
                sim_account=account,
                instrument=instrument,
                reason=f"ct={ct_price:.4f} mark={mark:.4f} deviation={deviation:.4f} band={band:.4f}",
                action_taken="booked_ct_price_observe_only",
            )
            return (float(ct_price), "ct_suspect")
        return (float(ct_price), "ct")

    async def _notify_suspect_fill_booked(
        self, strategy: "LiveStrategy", instrument: str, price: float,
    ) -> None:
        """Issue #461: a SUSPECT entry price (no NinjaTrader corroboration, deviates
        from the .v.0 mark) was BOOKED under book-at-fill. The resolver already wrote
        the ``entry_fill_suspect_no_broker`` audit row; this restores the loud operator
        Telegram alert that the old leave-pending path provided — so a possibly-corrupt
        CrossTrade fill (the 2026-06-03 incident class) is still surfaced for manual
        reconciliation even though we now book + exit-manage it instead of dropping it.

        Mirrors ``_notify_rejection_alert``: forward-test rows are suppressed (Telegram
        only — the audit row is already persisted by the resolver); the emit is
        best-effort and never raises into the booking path. Fires once per suspect
        booking (the order resolves out of _pending_orders after booking, so there is
        no poll-repeat to rate-limit)."""
        if not _should_alert_for_strategy(strategy):
            log.debug(
                "telegram_suppressed_forward_test: alert=suspect_fill_booked strategy_id=%d account=%s",
                strategy.id, strategy.broker_account_name,
            )
            record_fire(
                "suspect_fill_booked", f"{strategy.id}:{instrument}", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "suspect_fill_booked", f"{strategy.id}:{instrument}", severity=SEVERITY_WARNING, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        msg = (
            "⚠️ <b>Ralph Suspect Fill BOOKED</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Instrument: {instrument}\n"
            f"Booked price: {price:.4f}\n"
            "CrossTrade avg_price deviated from the mark with NO NinjaTrader "
            "corroboration. Booked + exit-managed (book-at-fill, #461) — verify the "
            "entry vs NinjaTrader and reconcile if the fill is wrong."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:  # noqa: BLE001 — alert emit must never break the booking path
            log.warning("telegram_suspect_fill_booked_alert_failed: %s", str(e))
        record_fire(
            "suspect_fill_booked", f"{strategy.id}:{instrument}", severity=SEVERITY_WARNING, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    async def _notify_grandfather_race(
        self, strategy: "LiveStrategy", instrument: str, price: float,
    ) -> None:
        """Issue #521: a live_positions row was booked on a seat that was DISABLED
        concurrently by begin_grandfather_verification() (#492). The position is real
        and recorded, but the executor stops monitoring a disabled seat — surface it
        loudly so the operator (who initiated the forced-verify walk) reconciles.

        Mirrors ``_notify_suspect_fill_booked``: the CRITICAL log in _create_position
        is the durable record; this Telegram emit is best-effort and never raises into
        the booking path.

        Deliberately OMITS the ``_should_alert_for_strategy`` forward-test suppression its
        sibling carries: begin_grandfather_verification only walks role='live' grandfathered
        seats, so a race here is always on a real live seat (suppression would never fire
        anyway), and an unmanaged position on a disabled live seat is important enough to
        surface unconditionally."""
        from src.config import get_settings
        settings = get_settings()
        token = settings.telegram_bot_token
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            record_fire(
                "grandfather_race", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
            )
            return
        strategy_name = self._strategy_names.get(strategy.strategy_type_id, strategy.strategy_type_id)
        msg = (
            "🚨 <b>Ralph Grandfather-Verification Race</b>\n\n"
            f"Strategy: {strategy_name} (id={strategy.id})\n"
            f"Account: {strategy.broker_account_name}\n"
            f"Instrument: {instrument}\n"
            f"Booked price: {price:.4f}\n"
            "A position opened on a seat that was DISABLED at the same moment "
            "(begin_grandfather_verification, #521). The fill is recorded but the "
            "executor is not monitoring this seat. Reconcile: re-enable to manage, "
            "or flatten."
        )
        delivered = False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
                delivered = True
        except Exception as e:  # noqa: BLE001 — alert emit must never break the booking path
            log.warning("telegram_grandfather_race_alert_failed: %s", str(e))
        record_fire(
            "grandfather_race", f"{strategy.id}:{instrument}", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
        )

    def _update_order_status(self, order_db_id: int, status: str) -> None:
        """Update a live_order status (e.g., Failed, Cancelled)."""
        from sqlalchemy import text

        with get_db() as db:
            db.execute(
                text("UPDATE live_orders SET status = :status WHERE id = :id"),
                {"id": order_db_id, "status": status},
            )

    def _mark_order_discarded(self, order_db_id: int) -> None:
        """Mark a confirmed non-fill without creating a phantom position row."""
        from sqlalchemy import text

        with get_db() as db:
            db.execute(
                text("""
                    UPDATE live_orders
                    SET status = 'Discarded',
                        error_message = COALESCE(error_message, 'no_ct_fill_within_60s')
                    WHERE id = :id AND status NOT IN ('Filled', 'Rejected')
                """),
                {"id": order_db_id},
            )

    def _record_fill(self, order_db_id: int, price: float, quantity: int) -> None:
        """Record a fill in the live_fills table."""
        from sqlalchemy import text

        with get_db() as db:
            db.execute(
                text("""
                    INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
                    VALUES (:oid, :qty, :price, NOW())
                """),
                {"oid": order_db_id, "qty": quantity, "price": price},
            )

    def _record_fill_detection_metrics(
        self,
        *,
        order_db_id: int,
        strategy_id: int,
        instrument: str,
        detect_method: str,
        detect_lag_s: float,
        db_poll_count: int,
        lag_from_placed_s: float,
        fill_source: str,
    ) -> None:
        """#751: persist the #654 AC-3 detection telemetry per fast-poll entry fill.

        Mirrors the `fast_poll_entry_fill_detected` journal line into the
        `fill_detection_metrics` table (keyed by live_order_id) so the
        db-vs-ct_rest distribution can be queried from SQL and joined to fills,
        instead of scraping the finite-retention journal.

        Best-effort and NON-FATAL: instrumentation must never break order
        dispatch, so every failure is swallowed (logged at warning). The caller
        has already logged the detection, so a lost row degrades only the
        analytics surface, never execution.
        """
        from sqlalchemy import text

        try:
            with get_db() as db:
                db.execute(
                    text("""
                        INSERT INTO fill_detection_metrics (
                            live_order_id, strategy_id, instrument, detect_method,
                            detect_lag_s, db_poll_count, lag_from_placed_s, fill_source
                        ) VALUES (
                            :oid, :sid, :instrument, :method,
                            :lag, :polls, :lag_placed, :source
                        )
                    """),
                    {
                        "oid": order_db_id,
                        "sid": strategy_id,
                        "instrument": instrument,
                        "method": detect_method,
                        "lag": detect_lag_s,
                        "polls": db_poll_count,
                        "lag_placed": lag_from_placed_s,
                        "source": fill_source,
                    },
                )
        except Exception as e:  # noqa: BLE001 — never let instrumentation break dispatch
            log.warning(
                "fill_detection_metrics_write_error: strategy_id=%s order_db_id=%s "
                "method=%s error=%s — detection telemetry not persisted (journal line still emitted)",
                strategy_id, order_db_id, detect_method, str(e), exc_info=True,
            )

    def _create_position(self, strategy: LiveStrategy, order_info: dict, fill_price: float) -> None:
        """Create a live_positions record for an opened position.

        Checks for existing open position to avoid duplicates.

        #521 — phantom-insert-race coordination: the dup-check, an ``is_enabled``
        re-read, and the INSERT all run in ONE transaction that FIRST takes the
        ``pg_advisory_xact_lock(1163218053)`` — the SAME single-writer key
        ``begin_grandfather_verification()`` (#492) and ``promote_live_strategy()``
        hold. Acquiring that lock establishes a happens-before with the walk:
          * executor wins the lock → it books the position and commits (releasing
            the lock); the walk then acquires the lock and its gotcha-#83 open-position
            check — taken on a snapshot AFTER the executor committed — sees the position
            and REFUSES (no orphan).
          * the walk wins the lock → it disables an empty seat and commits; the
            executor then acquires the lock, reads ``is_enabled=false`` on a fresh
            snapshot, and still BOOKS the real broker fill (a fill must never be
            silently dropped) but logs CRITICAL + alerts the operator so the rare,
            operator-initiated race is reconciled (re-enable to manage, or flatten).
        A ``SELECT ... FOR UPDATE`` row-lock on the live_strategies row is NOT
        sufficient: the walk's disable predicate re-checks ``NOT EXISTS(open
        live_positions)`` — a subquery on a DIFFERENT table. Under READ COMMITTED,
        EvalPlanQual re-evaluates the locked target row but the cross-table subquery
        still uses the walk's original statement snapshot (taken before the executor
        committed), so the row-lock alone lets the walk miss the position and disable
        the seat anyway. The shared advisory lock is what forces the walk's snapshot to
        post-date the executor's commit. (Same reason the issue recommended the lock.)
        """
        from sqlalchemy import text

        # #521: serialize the position-open with begin_grandfather_verification /
        # promote_live_strategy on the shared single-writer key (xact-scoped — released
        # at the get_db() commit below). It is a global lock, but _create_position is
        # post-fill bookkeeping (the order already executed), opens are infrequent, and
        # the critical section is a couple of DB statements — so the serialization adds
        # negligible latency and never delays actual order execution.
        ADVISORY_KEY = 1163218053  # 0x45554C85 — keep in lockstep with the SQL functions

        quantity = order_info["quantity"]
        if order_info["action"] == "Sell":
            quantity = -quantity

        # #461: snapshot the .v.0 mark at entry so unrealized P&L can be computed
        # in a single (.v.0) reference frame later — the entry price booked below
        # may be the real traded-contract fill (a different frame than the .v.0
        # current price used by _update_position_prices). Best-effort; NULL falls
        # back to the legacy mixed-frame P&L. Computed OUTSIDE the locked txn so the
        # md-feed read never extends the advisory-lock hold.
        entry_v0_mark = None
        try:
            _b = self.md_feed.get_bars(strategy.instrument_id, limit=1)
            if _b is not None and not _b.empty:
                _m = float(_b.iloc[-1]["Close"])
                if _m > 0:
                    entry_v0_mark = _m
        except Exception:  # noqa: BLE001 — marking is best-effort; NULL is a valid fallback
            entry_v0_mark = None

        seat_disabled = False
        with get_db() as db:
            # #521: take the shared single-writer lock FIRST — established happens-before
            # vs the grandfather-verification disable. Blocks only against that rare
            # operator walk / promote; released when this txn commits at get_db() exit.
            db.execute(
                text("SELECT pg_advisory_xact_lock(:k)"),
                {"k": ADVISORY_KEY},
            )
            # Fresh snapshot under the lock → sees a disable the walk committed before us.
            seat = db.execute(
                text("SELECT is_enabled FROM live_strategies WHERE id = :sid"),
                {"sid": strategy.id},
            ).fetchone()
            # Row gone (deleted) → treat as disabled (book + alert): never silently drop a fill.
            seat_disabled = (seat is None) or (not seat[0])

            # Avoid duplicate positions (held under the same row-lock).
            existing = db.execute(
                text("""
                    SELECT id, quantity FROM live_positions
                    WHERE live_strategy_id = :sid AND closed_at IS NULL
                    LIMIT 1
                """),
                {"sid": strategy.id},
            ).fetchone()

            if existing:
                position_quantity = int(existing.quantity)
            else:
                db.execute(
                    text("""
                        INSERT INTO live_positions
                        (live_strategy_id, contract_symbol, quantity, avg_entry_price,
                         entry_v0_mark, opened_at, effective_account)
                        VALUES (:sid, :sym, :qty, :price, :ev0, NOW(), :effective_account)
                    """),
                    {
                        "sid": strategy.id,
                        "sym": strategy.contract_symbol or strategy.instrument_id,
                        "qty": quantity,
                        "price": fill_price,
                        "ev0": entry_v0_mark,
                        "effective_account": strategy.broker_account_name or None,
                    },
                )
                position_quantity = quantity

            # Publish the durable position state in the same transaction as the
            # ledger row. A webhook acknowledgement never changes this field.
            db.execute(
                text("""
                    UPDATE live_strategies
                    SET current_position = :position, updated_at = NOW()
                    WHERE id = :sid
                """),
                {"position": position_quantity, "sid": strategy.id},
            )

        # The transaction is committed before the in-memory state becomes non-flat.
        # A 60-second hot reload may have replaced the object retained by a pending
        # webhook with a fresh strategy object. Keep the active object in sync so a
        # late fill is exit-managed in this loop, not after another reload interval.
        strategy.current_position = position_quantity
        active_strategy = next(
            (candidate for candidate in self.strategies if candidate.id == strategy.id),
            strategy,
        )
        active_strategy.current_position = position_quantity
        if order_info.get("_unconfirmed_entry_quarantined"):
            # The previously ambiguous webhook is now a managed position. Its
            # uncertainty quarantine has served its purpose and must not strand
            # the seat after this real position later closes.
            self._clear_orphan_state(active_strategy)
            strategy.orphan_quarantined_at = active_strategy.orphan_quarantined_at

        # #521: the walk won the advisory lock and disabled the seat before we booked the
        # (real) fill. The position IS recorded above; surface it loudly so the operator
        # reconciles. Outside the txn so the alert never extends the advisory-lock hold.
        if seat_disabled:
            log.critical(
                "grandfather_verification_race: booked a live_positions row on a DISABLED "
                "seat (live_strategy_id=%d, account=%s) — a position opened concurrently "
                "with a seat disable (e.g. begin_grandfather_verification, #521/#492). The "
                "fill is real and is recorded, but the executor is not monitoring this seat. "
                "Reconcile: re-enable to manage, or flatten.",
                strategy.id, strategy.broker_account_name,
            )
            try:
                asyncio.ensure_future(
                    self._notify_grandfather_race(
                        strategy,
                        strategy.contract_symbol or strategy.instrument_id,
                        fill_price,
                    )
                )
            except Exception:  # noqa: BLE001
                # All 6 _create_position callers are async, so in prod a running loop exists and
                # this never fires. The CRITICAL log above is the DURABLE operator record either
                # way; scheduling the Telegram is best-effort, so ANY failure (no running loop in a
                # sync unit-test context, a loop-policy edge, etc.) must degrade to log-only and
                # must NEVER break the booking path.
                pass

    async def _try_save_bracket_order_ids(self, strategy: "LiveStrategy", account_name: str) -> None:
        """V4.1.31: Retry-aware bracket order ID capture (issue #166).

        Retries the CrossTrade REST /orders query up to 3 attempts with 500ms
        delay between each to cover the common race between bracket placement
        and CT REST availability. Final failure logs at WARNING (was DEBUG) so
        any downstream possibly_external misclassification is traceable.

        CrossTrade's webhook is fire-and-forget and returns no order IDs. After
        a bracket entry fills, we query the REST /orders endpoint and match the
        newest Working limit (TP) and stop (SL) orders for the account+instrument.
        Stores them in live_positions.take_profit_order_id / stop_order_id so the
        executor can cancel protective orders after a restart (issue #100 RC2).

        Failure is non-fatal — leaves the IDs NULL (previous behavior).
        """
        from sqlalchemy import text

        instrument = strategy.live_instrument_id or strategy.instrument_id
        base_symbol = instrument.replace(".v.0", "")

        # #575: a bracket (protective TP/SL) is only placed when BOTH tick counts
        # are positive (see _execute_crosstrade / _execute_tradovate); otherwise a
        # plain MARKET order is sent and the strategy exits on the next opposite
        # signal (signal_close), so finding NO protective stop is EXPECTED, not
        # naked. Gate the naked-condition escalation on bracket-intent so a
        # legitimately stopless market-only strategy is never paged/flattened.
        _params = strategy.parameters or {}
        _tp_ticks = int(_params.get("tp_ticks", 0) or 0)
        _sl_ticks = int(_params.get("sl_ticks", 0) or 0)
        placed_bracket = _tp_ticks > 0 and _sl_ticks > 0
        if not placed_bracket:
            # Market-only / signal_close strategy — no protective bracket was
            # placed, so there are no bracket order IDs to capture and finding no
            # Working stop is EXPECTED, not naked. Skip the poll entirely (the
            # prior code fell through to a misleading bracket_ids_not_found here).
            log.debug(
                "bracket_ids_skip_no_bracket: strategy_id=%d tp_ticks=%d sl_ticks=%d",
                strategy.id, _tp_ticks, _sl_ticks,
            )
            return

        # #1854: an SL-overlap entry was deliberately dispatched WITHOUT bracket
        # legs (the stop would be rejected stop-through-market). Strategy
        # parameters still carry the DESIGNED tp/sl ticks, so the bracket-intent
        # gate above is true — but "no Working STOP" is the DESIGNED outcome and
        # the #1854 flatten owns the exit. Skip before the poll can mislabel the
        # seat as a naked-bracket incident.
        if strategy.id in getattr(self, "_sl_overlap_flatten_pending", set()):
            log.info(
                "bracket_ids_skip_overlap_flatten: strategy_id=%d — SL-overlap "
                "entry dispatched without bracket; flatten-after-fill owns the "
                "exit (#1854)",
                strategy.id,
            )
            return

        for attempt in range(3):
            try:
                ct_orders = await self.ct_trader.get_orders(account_name)
            except Exception as e:
                if attempt < 2:
                    log.debug(
                        "bracket_ids_fetch_failed attempt %d: strategy_id=%d error=%s",
                        attempt + 1, strategy.id, str(e),
                    )
                    await asyncio.sleep(0.5)
                    continue
                log.warning(
                    "bracket_ids_not_found after 3 attempts: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )
                # #575: the entry filled (position is open) but we could not even
                # QUERY the protective orders — ambiguous. The bracket MAY be
                # working; we just cannot confirm. Escalate visibility with an
                # immediate operator page, but do NOT auto-flatten (a transient CT
                # REST glitch on a properly-bracketed real position must not be
                # closed). confirmed_naked=False → alert-only. (Non-bracket
                # strategies already returned at the top, so this is a bracket.)
                self._handle_naked_bracket(
                    strategy, instrument,
                    reason=f"CT REST /orders query failed: {e}",
                    confirmed_naked=False,
                )
                return

            # V4.1.25 (issue #141): CrossTrade order IDs are 32-char hex UUID strings,
            # not integers. Storing as str preserves them; live_positions.{stop,take_profit}_order_id
            # are TEXT as of migrate_v4-1-25_text_order_ids.sql.
            # #831: matching extracted to _flatten_recovery.match_bracket_orders so the
            # post-cancel sibling re-verify uses the IDENTICAL naked-detection logic.
            tp_id, sl_id = match_bracket_orders(ct_orders, base_symbol)

            # #575: the PROTECTIVE STOP is what bounds the loss, so the naked
            # condition keys on a missing Working STOP order (sl_id is None), NOT
            # on both legs being absent. A bracket that produced a TP limit but no
            # Working stop is naked on the LOSS side — strictly more dangerous than
            # the both-missing case (live_positions 4192 had both NULL, but the
            # TP-without-SL variant is the same risk and would otherwise be logged
            # as a healthy "saved"). Retry the full 3x500ms window on the stop so
            # CT REST indexing lag on the stop leg doesn't false-trip.
            # (Non-bracket strategies already returned at the top.)
            if sl_id is None:
                if attempt < 2:
                    await asyncio.sleep(0.5)
                    continue
                _tp_state = "a TP limit WAS present (orphan TP)" if tp_id is not None else "no TP either"
                log.critical(
                    "bracket_ids_not_found after 3 attempts: strategy_id=%d — CT orders returned no protective Working STOP (%s) — NAKED position",
                    strategy.id, _tp_state,
                )
                # CONFIRMED naked condition — the entry filled and a live_positions
                # row is open, but the CT REST /orders poll succeeded and returned
                # NO Working stop order after the full retry window. This is the
                # failure mode that left gold seat 243 net -1 with no stop,
                # discovered only 12 min later via reconcile. Page immediately, and
                # emergency-flatten when ralph_auto_flatten_on_naked_bracket is on.
                self._handle_naked_bracket(
                    strategy, instrument,
                    reason=f"CT REST returned no protective Working STOP ({_tp_state}); bracket placed, stop never confirmed",
                    confirmed_naked=True,
                )
                return

            try:
                with get_db() as db:
                    db.execute(
                        text("""
                            UPDATE live_positions
                            SET take_profit_order_id = :tp, stop_order_id = :sl
                            WHERE id = (
                                SELECT id FROM live_positions
                                WHERE live_strategy_id = :sid AND closed_at IS NULL
                                ORDER BY opened_at DESC
                                LIMIT 1
                            )
                        """),
                        {"tp": tp_id, "sl": sl_id, "sid": strategy.id},
                    )
                log.info(
                    "bracket_order_ids_saved: strategy_id=%d tp_order_id=%s sl_order_id=%s",
                    strategy.id, tp_id, sl_id,
                )
            except Exception as e:
                log.warning("bracket_ids_save_failed: strategy_id=%d error=%s", strategy.id, str(e))
            return

    def _select_open_positions(self):
        """Thread-bound SELECT of open live_positions (#1694)."""
        from sqlalchemy import text

        with get_db_bounded() as db:
            return db.execute(
                text("""
                    SELECT lp.id, lp.live_strategy_id, lp.quantity, lp.avg_entry_price,
                           lp.contract_symbol, lp.entry_v0_mark, lp.opened_at,
                           lp.current_price, lp.unrealized_pnl
                    FROM live_positions lp
                    WHERE lp.closed_at IS NULL
                """)
            ).fetchall()

    def _batch_update_position_marks(self, marks: list) -> list:
        """Thread-bound batched mark UPDATE in ONE get_db_bounded session (#1694).

        ``AND closed_at IS NULL`` is load-bearing: the SELECT of open rows
        yields the event loop before this write, so a close can commit in
        between. Without the guard the mark UPDATE would resurrect
        current_price / unrealized_pnl on a just-closed row.
        """
        from sqlalchemy import text

        updated: list[tuple] = []
        if not marks:
            return updated
        with get_db_bounded() as db:
            for pos_id, current_price, unrealized_pnl, bar_ts in marks:
                result = db.execute(
                    text("""
                        UPDATE live_positions
                        SET current_price = :cprice, unrealized_pnl = :upnl
                        WHERE id = :id AND closed_at IS NULL
                    """),
                    {"id": pos_id, "cprice": current_price, "upnl": unrealized_pnl},
                )
                if getattr(result, "rowcount", 0) == 1 and bar_ts is not None:
                    updated.append((pos_id, bar_ts))
        return updated

    async def _update_position_prices(self) -> None:
        """Update current prices and P&L for all open positions using IBKR market data."""
        try:
            open_positions = await asyncio.to_thread(self._select_open_positions)
        except Exception as e:
            # A cancelled/timed-out SELECT must not abort fill-check, and must
            # not zero unrealized P&L (that would hide a real daily-loss).
            log.warning("position_price_select_failed: error=%s", e)
            return

        # V4.1.14: Reset unrealized P&L for all strategies before recomputing.
        # This ensures closed positions don't leave stale unrealized values that
        # would false-trigger the mid-session daily_loss_limit force-flatten.
        # Done AFTER a successful SELECT so a DB failure cannot wipe marks.
        for s in self.strategies:
            s.unrealized_pnl = 0.0

        if not open_positions:
            return

        pending_marks: list[tuple] = []
        for pos in open_positions:
            # Find the strategy to get instrument_id and point_value
            strategy = None
            for s in self.strategies:
                if s.id == pos.live_strategy_id:
                    strategy = s
                    break

            if not strategy:
                continue

            # Get current price from IBKR feed
            # Use base instrument_id (ES.v.0) — IBKR subscribes to base, not mini (MES.v.0)
            bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
            if bars.empty:
                continue

            current_price = float(bars.iloc[-1]["Close"])
            quantity = pos.quantity  # Signed: positive=long, negative=short

            entry_v0 = getattr(pos, "entry_v0_mark", None)
            if entry_v0 is not None and float(entry_v0) > 0:
                # #461: basis-correct P&L. The current price is the .v.0 mark; the
                # booked entry may be the real traded-contract fill (a different
                # frame). Marking BOTH legs in the .v.0 frame makes the constant
                # contract-vs-continuous basis cancel, so a gold position no longer
                # shows a phantom ~25pt loss the instant it opens.
                # #472 (documented limitation): this assumes the basis is CONSTANT
                # over the hold. True intraday; across a session boundary / roll the
                # basis drifts and this can UNDER-report a real loss. The boundary
                # tripwire below alerts if a material-basis position ever survives a
                # session boundary so the operator reconciles before the breaker
                # reads a too-rosy number. Fixing the drift itself (re-snapshot the
                # basis, or mark vs the resolved front month) is deferred — it needs
                # a live traded-contract feed (#472 options 1/2).
                unrealized_pnl = (
                    (current_price - float(entry_v0)) * quantity * strategy.point_value
                )
            else:
                # Fallback (pre-migration rows / feed gap at entry) — byte-identical
                # to the prior mixed-frame behavior.
                unrealized_pnl = (
                    (current_price - float(pos.avg_entry_price)) * quantity * strategy.point_value
                )

            rounded_pnl = round(unrealized_pnl, 2)
            strategy.unrealized_pnl += rounded_pnl  # V4.1.14: accumulate for risk check

            # #472: tripwire — a material-basis (.v.0-offset, e.g. gold) position
            # that survived a session boundary breaks the #461 constant-basis
            # assumption above; (current_v0 - entry_v0) can now under-report a
            # real loss. Alert (throttled, best-effort) so the operator reconciles.
            # Observe-only: never mutates P&L, never blocks the price loop.
            try:
                # Guard on `> 0` to match the #461 P&L branch above — an
                # entry_v0 of 0 uses the FALLBACK (avg_entry_price) frame, so the
                # constant-basis assumption is not in effect and must not page.
                if (
                    entry_v0 is not None
                    and float(entry_v0) > 0
                    and _basis_drift_boundary_risk(
                        entry_v0,
                        pos.avg_entry_price,
                        strategy.point_value,
                        getattr(pos, "opened_at", None),
                        strategy.session,
                    )
                ):
                    _now_m = _time_mod.monotonic()
                    if _basis_drift_throttle_open(
                        self._basis_drift_last_alert.get(pos.id), _now_m
                    ):
                        self._basis_drift_last_alert[pos.id] = _now_m
                        _basis_pts = abs(float(entry_v0) - float(pos.avg_entry_price))
                        log.warning(
                            "basis_drift_boundary_survival: position_id=%s strategy_id=%s "
                            "instrument=%s basis_pts=%.2f opened_at=%s — #461 constant-basis "
                            "unrealized P&L may UNDER-report a real loss; reconcile.",
                            pos.id, strategy.id, strategy.instrument_id,
                            _basis_pts, getattr(pos, "opened_at", None),
                        )
                        _t = asyncio.ensure_future(
                            self._notify_basis_drift_boundary(strategy, pos, _basis_pts)
                        )
                        self._basis_drift_tasks.add(_t)
                        _t.add_done_callback(self._basis_drift_tasks.discard)
            except Exception as _e:  # noqa: BLE001 — observability tripwire never breaks the loop
                # log.warning (not debug): a guard malfunction on a real boundary
                # event would otherwise be invisible below the default threshold.
                log.warning("basis_drift_guard_error: position_id=%s error=%s", pos.id, str(_e))

            try:
                bar_ts = bars.index[-1]
            except Exception:
                bar_ts = None
            if (
                bar_ts is not None
                and self._last_position_mark_bar_ts.get(pos.id) == bar_ts
            ):
                continue
            pending_marks.append((pos.id, current_price, rounded_pnl, bar_ts))

        if pending_marks:
            try:
                updated = await asyncio.to_thread(
                    self._batch_update_position_marks, pending_marks
                )
            except Exception as e:
                log.warning("position_price_update_failed: error=%s", e)
            else:
                for pos_id, bar_ts in updated:
                    self._last_position_mark_bar_ts[pos_id] = bar_ts

        # #472: bound the basis-drift throttle map to currently-open positions so
        # it cannot grow unbounded over the long-lived executor process (a closed
        # position drops out of open_positions and its throttle key is pruned).
        _open_ids = {p.id for p in open_positions}
        self._basis_drift_last_alert = {
            k: v for k, v in self._basis_drift_last_alert.items() if k in _open_ids
        }
        self._last_position_mark_bar_ts = {
            k: v for k, v in self._last_position_mark_bar_ts.items() if k in _open_ids
        }

    async def _fast_poll_after_send(self, pending: dict) -> None:
        """V4.1.15 + #654: Dual-path fill detection after a CrossTrade bracket send.

        **Path 1 — event-driven DB (NEW, #654):** polls `nt_executions` every
        200 ms WITHIN each CT REST delay window. The NT→dora:8900→nt_executions
        push pipeline (RalphFillsExporter.cs + nt-webhook/server.py) delivers
        fills in ~ms of actual NT execution, so DB detection typically fires at
        T+200 ms vs T+1000 ms for the first CrossTrade REST check. When DB wins,
        the CT REST call for that window is skipped entirely (saves rate budget —
        gotcha #91). Enabled by `ralph_event_driven_fills=True` (default).

        **Path 2 — CT REST fallback (existing):** fires at T+1, T+3, T+5 s via
        `ct_trader.get_positions()`. Always runs when DB doesn't detect within the
        window (e.g. nt-webhook is lagged / no NT fill yet).

        Both paths produce `fast_poll_entry_fill_detected` log lines with:
          detect_method=db|ct_rest  — which path won
          detect_lag_s              — seconds from placed_at to detection
          db_poll_count             — how many 200 ms DB checks were made
        This quantifies the detection-lag delta (#654 AC-3).

        The regular `_check_fills_crosstrade` loop runs every 5 s. A tight-SL
        trade can open and close entirely inside that window (e.g., 2026-04-21
        s54 Tradeify-1: entry and SL-out in 5 seconds, both events missed).
        First match claims the entry and records the fill.
        """
        strategy = pending.get("strategy")
        if not strategy:
            return
        instrument = pending.get("instrument", strategy.instrument_id)
        base_symbol = instrument.replace(".v.0", "")
        account = strategy.broker_account_name
        action = pending.get("action", "")

        # #409: detection lag — cuttable component of the round-trip.
        _fp_start = _time_mod.monotonic()
        _fp_tick = 0
        _db_poll_count = 0

        # #654: load flag once, fail-safe to True (DB path is additive / never blocks).
        try:
            from src.config import get_settings as _gs
            _use_db_poll = _gs().ralph_event_driven_fills
        except Exception as e:  # noqa: BLE001
            log.warning(
                "event_driven_fills_settings_error: %s — defaulting to True", e, exc_info=True
            )
            _use_db_poll = True

        _DB_POLL_INTERVAL_S = 0.2  # 200 ms — cheap local query, zero CT rate-budget cost

        for delay in (1.0, 2.0, 2.0):  # V4.1.18: T+1, T+3, T+5 (was T+1, T+2.5, T+4)
            # ------------------------------------------------------------------
            # #654 DB POLL PHASE — interleave 200 ms DB checks within each delay
            # ------------------------------------------------------------------
            if _use_db_poll:
                _db_elapsed = 0.0
                while _db_elapsed < delay:
                    if pending not in self._pending_orders:
                        return  # resolved elsewhere
                    _sleep_for = min(_DB_POLL_INTERVAL_S, delay - _db_elapsed)
                    await asyncio.sleep(_sleep_for)
                    _db_elapsed += _sleep_for
                    _db_poll_count += 1

                    # Forward-only detection: only fills AFTER placed_at avoid
                    # the stale-fill trap (_lookup_broker_entry_fill_price's
                    # −120 s backward window matches a prior closed trade on
                    # fast-close/fast-reopen cycles).  Run in a thread so the
                    # sync SQLAlchemy get_db() call does not block the event loop.
                    db_fill_price = await asyncio.to_thread(
                        self._lookup_broker_fill_price_since,
                        account, base_symbol, action, pending["placed_at"],
                    )
                    if db_fill_price <= 0:
                        continue

                    # DB detected the fill — claim + book immediately.
                    book_price, fill_source = self._resolve_entry_fill_price(
                        strategy, db_fill_price, instrument, account, action, pending["placed_at"],
                    )
                    try:
                        self._pending_orders.remove(pending)
                    except ValueError:
                        return  # claimed by a concurrent path
                    _detect_elapsed = _time_mod.monotonic() - _fp_start
                    try:
                        _lag_from_placed = (datetime.utcnow() - pending["placed_at"]).total_seconds()
                    except Exception:  # noqa: BLE001
                        _lag_from_placed = -1.0
                    log.info(
                        "fast_poll_entry_fill_detected: strategy_id=%d instrument=%s fill_price=%.2f "
                        "detect_lag_s=%.3f poll_tick=%d lag_from_placed_s=%.2f source=%s "
                        "detect_method=db db_poll_count=%d order_format=%s",
                        strategy.id, instrument, book_price,
                        _detect_elapsed, _fp_tick + 1, _lag_from_placed, fill_source,
                        _db_poll_count, pending.get("order_format") or "unspecified",
                    )
                    # #751: persist the AC-3 detection telemetry (best-effort, non-fatal).
                    self._record_fill_detection_metrics(
                        order_db_id=pending["order_db_id"],
                        strategy_id=strategy.id,
                        instrument=instrument,
                        detect_method="db",
                        detect_lag_s=_detect_elapsed,
                        db_poll_count=_db_poll_count,
                        lag_from_placed_s=_lag_from_placed,
                        fill_source=fill_source,
                    )
                    try:
                        _bft = self._lookup_broker_fill_time(
                            account, base_symbol, action, pending["placed_at"],
                        )
                        self._update_order_fill(
                            pending["order_db_id"], fill_price=book_price,
                            quantity=pending["quantity"], fill_timestamp=_bft,
                        )
                        self._record_fill(pending["order_db_id"], book_price, pending["quantity"])
                        self._create_position(strategy, pending, book_price)
                        await self._try_save_bracket_order_ids(strategy, account)
                        self._consecutive_failures[strategy.id] = 0
                        if fill_source == "ct_suspect":
                            await self._notify_suspect_fill_booked(strategy, instrument, book_price)
                        # #654: bracket-atomicity probe — fire-and-forget.
                        asyncio.create_task(
                            self._measure_bracket_atomicity(account, base_symbol, pending["placed_at"])
                        )
                    except Exception as e:
                        log.error(
                            "fast_poll_record_error: strategy_id=%d error=%s — "
                            "booking failed; re-adding to pending for _check_fills_crosstrade retry",
                            strategy.id, str(e), exc_info=True,
                        )
                        # Un-claim so the regular 5 s loop can retry booking.
                        if pending not in self._pending_orders:
                            self._pending_orders.append(pending)
                        return
                    if strategy.follower_accounts:
                        asyncio.create_task(self._post_bracket_follower_check(strategy))
                    return
            else:
                # DB polling disabled — sleep the full CT REST delay unchanged.
                await asyncio.sleep(delay)

            # ------------------------------------------------------------------
            # CT REST FALLBACK — fires if DB didn't detect within the delay window
            # ------------------------------------------------------------------
            _fp_tick += 1
            if pending not in self._pending_orders:
                return  # resolved by regular poll or earlier fast-poll tick
            try:
                ct_positions = await self.ct_trader.get_positions(account)
            except Exception as e:
                log.debug("fast_poll_positions_error: strategy_id=%d error=%s", strategy.id, str(e))
                continue
            fill_price = 0.0
            for pos in ct_positions:
                pos_instrument = pos.instrument.replace(" ", "").split(" ")[0]
                if pos_instrument.startswith(base_symbol) or base_symbol.startswith(pos_instrument):
                    if pos.avg_price > 0:
                        fill_price = pos.avg_price
                        break
            if fill_price <= 0:
                continue
            # #461: resolve to BOOK — prefer the real traded-contract fill price.
            book_price, fill_source = self._resolve_entry_fill_price(
                strategy, fill_price, instrument, account, action, pending["placed_at"],
            )
            # Claim before DB writes so the regular poll skips it.
            try:
                self._pending_orders.remove(pending)
            except ValueError:
                return
            _detect_elapsed = _time_mod.monotonic() - _fp_start
            try:
                _lag_from_placed = (datetime.utcnow() - pending["placed_at"]).total_seconds()
            except Exception:  # noqa: BLE001 — never let instrumentation break dispatch
                _lag_from_placed = -1.0
            log.info(
                "fast_poll_entry_fill_detected: strategy_id=%d instrument=%s fill_price=%.2f "
                "detect_lag_s=%.2f poll_tick=%d lag_from_placed_s=%.2f source=%s "
                "detect_method=ct_rest db_poll_count=%d order_format=%s",
                strategy.id, instrument, book_price,
                _detect_elapsed, _fp_tick, _lag_from_placed, fill_source,
                _db_poll_count, pending.get("order_format") or "unspecified",
            )
            # #751: persist the AC-3 detection telemetry (best-effort, non-fatal).
            self._record_fill_detection_metrics(
                order_db_id=pending["order_db_id"],
                strategy_id=strategy.id,
                instrument=instrument,
                detect_method="ct_rest",
                detect_lag_s=_detect_elapsed,
                db_poll_count=_db_poll_count,
                lag_from_placed_s=_lag_from_placed,
                fill_source=fill_source,
            )
            try:
                _bft = self._lookup_broker_fill_time(
                    account, base_symbol, action, pending["placed_at"],
                )
                self._update_order_fill(
                    pending["order_db_id"], fill_price=book_price, quantity=pending["quantity"],
                    fill_timestamp=_bft,
                )
                self._record_fill(pending["order_db_id"], book_price, pending["quantity"])
                self._create_position(strategy, pending, book_price)
                # V4.1.19: Best-effort bracket order ID capture (issue #100 RC2)
                await self._try_save_bracket_order_ids(strategy, account)
                self._consecutive_failures[strategy.id] = 0
                # #461: suspect price — page operator so fill is reconciled.
                if fill_source == "ct_suspect":
                    await self._notify_suspect_fill_booked(strategy, instrument, book_price)
            except Exception as e:
                # V4.1.30 (issue #155): exc_info so the callsite is visible in journalctl.
                log.error(
                    "fast_poll_record_error: strategy_id=%d error=%s",
                    strategy.id, str(e), exc_info=True,
                )
            # V4.1.28 (issue #102): post-bracket follower divergence check.
            if strategy.follower_accounts:
                asyncio.create_task(self._post_bracket_follower_check(strategy))
            return

    async def _measure_bracket_atomicity(
        self, account: str, base_symbol: str, placed_at
    ) -> None:
        """#654 AC-2: probe whether one bracket webhook → atomic OCO at NT.

        After detecting an entry fill we wait 5 s then query `nt_executions`
        for any SAME-instrument fill on the SAME account with `nt_time` within
        a 10 s window of the entry fill.  An exit fill within < 1 s of entry
        suggests the bracket submitted the stop/TP atomically; a gap of 1–5 s
        suggests sequential placement (stop submitted after entry fill confirmed),
        meaning there is a window where the position is unprotected.

        Results are logged only — no action taken.  The log line is:
          bracket_atomicity_probe: account=... instr=... entry_nt_time=...
            exit_nt_time=... gap_ms=... or no_exit_fill

        NOTE: this only fires when the trade closes within 10 s of entry (fast
        TP/SL triggers). Long-running trades are not measured here.  A separate
        NT order-log analysis (follow-up: AC-5 in #654) is needed to measure
        the stop-PLACEMENT gap (vs stop-EXECUTION gap) for slower trades.
        """
        await asyncio.sleep(5.0)
        from datetime import timedelta
        from sqlalchemy import text

        try:
            with get_db() as db:
                # Step 1: find the entry fill nt_time for this order.
                entry_row = db.execute(
                    text("""
                        SELECT nt_time, price, side
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "start_t": placed_at - timedelta(seconds=120),
                        "end_t": placed_at + timedelta(seconds=120),
                    },
                ).fetchone()

            if not entry_row or entry_row.nt_time is None:
                return  # no entry fill in nt_executions yet — skip probe

            entry_nt_time = entry_row.nt_time
            entry_side = entry_row.side  # "Long" or "Short"
            exit_side = "Short" if entry_side == "Long" else "Long"

            # Step 2: look for an exit fill within 10 s of the entry.
            with get_db() as db:
                exit_row = db.execute(
                    text("""
                        SELECT nt_time, price
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :exit_side
                          AND nt_time > :entry_t
                          AND nt_time <= :window_end
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "exit_side": exit_side,
                        "entry_t": entry_nt_time,
                        "window_end": entry_nt_time + timedelta(seconds=10),
                    },
                ).fetchone()

            if exit_row and exit_row.nt_time is not None:
                gap_ms = (exit_row.nt_time - entry_nt_time).total_seconds() * 1000
                log.info(
                    "bracket_atomicity_probe: account=%s instrument=%s "
                    "entry_nt_time=%s exit_nt_time=%s gap_ms=%.0f "
                    "entry_price=%.4f exit_price=%.4f",
                    account, base_symbol,
                    entry_nt_time.isoformat(), exit_row.nt_time.isoformat(),
                    gap_ms, entry_row.price, exit_row.price,
                )
            else:
                log.debug(
                    "bracket_atomicity_probe: account=%s instrument=%s "
                    "entry_nt_time=%s no_exit_fill_within_10s",
                    account, base_symbol, entry_nt_time.isoformat(),
                )
        except Exception as e:  # noqa: BLE001 — measurement probe never breaks the executor
            log.warning(
                "bracket_atomicity_probe_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e), exc_info=True,
            )

    async def _post_bracket_follower_check(self, strategy: "LiveStrategy") -> None:
        """V4.1.28 (issue #102): Two-shot follower divergence check after a sim
        bracket fills. Fires at +5s and +15s relative to the calling fast-poll
        tick. Each check wraps _check_follower_divergence (which itself
        contains a 3s anti-flap reconfirm) and routes results through
        _handle_follower_divergences for dedup + alert + optional auto-flatten.
        Errors swallowed — never raise into the executor.

        V4.1.41 / issue #252 M1: routes through
        `_check_and_track_follower_divergences` so a (strategy, follower) pair
        that transitions back to clear has its dedup row acknowledged —
        otherwise the 30-min `follower_divergence` window lingers and the
        next unrelated divergence on the same key is silently suppressed.
        """
        for delay in (5.0, 10.0):  # absolute T+5s, then T+15s
            try:
                await asyncio.sleep(delay)
                await self._check_and_track_follower_divergences(strategy)
            except Exception as e:
                log.warning(
                    "post_bracket_follower_check_error: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )

    async def _post_close_follower_check(self, strategy: "LiveStrategy") -> None:
        """Two-shot follower divergence check after a confirmed position close.

        Fires at T+5s and T+15s relative to the close.  This deliberately
        reuses the tracked check so its broker re-read, anti-flap confirmation,
        alert deduplication, and resolution acknowledgement remain intact.
        """
        for delay in (5.0, 10.0):  # absolute T+5s, then T+15s
            try:
                await asyncio.sleep(delay)
                await self._check_and_track_follower_divergences(strategy)
            except Exception as e:
                log.warning(
                    "post_close_follower_check_error: strategy_id=%d error=%s",
                    strategy.id, str(e),
                )

    def _schedule_post_close_follower_check(self, strategy: "LiveStrategy") -> None:
        """Schedule the post-close check without ever disturbing a position close."""
        if not bool(getattr(strategy, "follower_accounts", []) or []):
            return

        if not getattr(self, "running", True):
            log.info(
                "post_close_follower_check_skipped_shutdown: strategy_id=%d",
                strategy.id,
            )
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug(
                "post_close_follower_check_not_scheduled: strategy_id=%d "
                "reason=no_running_event_loop",
                strategy.id,
            )
            return

        check = self._post_close_follower_check(strategy)
        try:
            task = loop.create_task(check)
            self._post_close_follower_check_tasks.add(task)
            task.add_done_callback(self._post_close_follower_check_tasks.discard)
        except Exception as e:  # noqa: BLE001 — never let observability block P&L persistence
            check.close()  # Avoid an un-awaited coroutine if task creation fails.
            log.warning(
                "post_close_follower_check_not_scheduled: strategy_id=%d error=%s",
                strategy.id, str(e),
            )

    async def _check_and_track_follower_divergences(
        self, strategy: "LiveStrategy"
    ) -> None:
        """V4.1.41 / issue #252 M1: wrap divergence check + handle + ack-on-resolve.

        Three states per (strategy.id, follower) pair, tracked across calls
        via `_follower_divergence_active`:

          1. Was-clear, still-clear  → no-op
          2. Was-clear, now-divergent → add to tracker, handle via existing
             `_handle_follower_divergences` (dedup-then-alert)
          3. Was-divergent, now-clear → call
             `_alert_dedup.acknowledge("follower_divergence", "{sid}:{follower}")`
             so a fresh divergence on the same key inside the 30-min window
             starts fresh instead of being suppressed under the old dedup row

        Errors during the divergence check itself propagate to the caller
        (existing behavior). Errors during acknowledge are swallowed by the
        dedup helper's fail-OPEN posture.
        """
        self._ensure_copy_leg_halt_state()
        if not strategy.follower_accounts or self.broker != "crosstrade":
            # No-op + cheap guard. Important: also clean up any stale active
            # tracker entries (e.g. the strategy lost its follower_accounts
            # between calls).
            self._follower_divergence_active = {
                key
                for key in self._follower_divergence_active
                if key[0] != strategy.id
            }
            self._follower_divergence_streak = {
                key: streak
                for key, streak in self._follower_divergence_streak.items()
                if key[0] != strategy.id
            }
            self._follower_divergence_streak_ts = {
                key: timestamp
                for key, timestamp in self._follower_divergence_streak_ts.items()
                if key[0] != strategy.id
            }
            prior_halt = self._copy_leg_halted.pop(strategy.id, None)
            self._copy_leg_halt_last_divergence.pop(strategy.id, None)
            if prior_halt is not None:
                self._record_containment(
                    "legacy_copy_leg_halt", "follower_removed_pruned", strategy=strategy,
                    before={"halted": True, "reason": prior_halt}, after={"halted": False},
                    halt_enabled=self._copy_episode_halts_enabled(strategy),
                )
            return

        divergences = await self._check_follower_divergence(strategy)
        sim_net = getattr(self, "_last_follower_check_sim_net", None)
        read_ok = getattr(self, "_last_follower_check_ok", False)
        informative = read_ok and sim_net not in (None, 0)
        # The set of follower accounts currently divergent for this strategy.
        now_divergent_followers = {follower for follower, _, _ in divergences}

        # Pairs that WERE divergent for this strategy on the prior check.
        was_divergent_followers = {
            key[1]
            for key in self._follower_divergence_active
            if key[0] == strategy.id
        }

        # Transition-to-clear: in was_divergent but not in now_divergent.
        resolved_followers = was_divergent_followers - now_divergent_followers
        if resolved_followers:
            # `acknowledge` is internally fail-OPEN on transport/DB errors
            # (logs a warning and swallows OSError/ConnectionError/
            # SQLAlchemyError), so no outer try/except is needed here —
            # programming errors should propagate to surface the bug.
            from src.live._alert_dedup import acknowledge
            for follower in resolved_followers:
                subject_id = f"{strategy.id}:{follower}"
                log.info(
                    "follower_divergence_resolved: strategy_id=%d follower=%s "
                    "instrument=%s — acknowledging dedup row",
                    strategy.id, follower,
                    strategy.live_instrument_id or strategy.instrument_id,
                )
                await acknowledge("follower_divergence", subject_id)
                self._follower_divergence_active.discard((strategy.id, follower))
                if informative:
                    self._follower_divergence_streak.pop((strategy.id, follower), None)
                    self._follower_divergence_streak_ts.pop((strategy.id, follower), None)
                # Classify topology removal only at this original
                # divergent-to-clear transition. It is not a pre-read prune and
                # does not claim that the broker copy leg recovered.
                outcome = (
                    "follower_removed_pruned"
                    if follower not in strategy.follower_accounts
                    else "divergence_resolved"
                )
                self._record_containment(
                    "follower_divergence", outcome, strategy=strategy,
                    follower=follower, before={"active": True}, after={"active": False},
                )

        # Issue #1432: an unread/failed CT poll must not disarm the halt; the
        # next successful, informative poll will clear it if the divergence is
        # genuinely gone. A matching flat read proves nothing about the copy leg.
        # The pre-existing acknowledge(...) dedup-reset path above has the same
        # blind spot, but changing it alters #783/#252 dedup behavior and is
        # deliberately out of scope here. A multi-follower seat remains halted
        # until ALL followers are clear.
        clear_reason: Optional[str] = None
        if (
            not now_divergent_followers
            and read_ok
            and strategy.id in self._copy_leg_halted
        ):
            import time

            try:
                from src.config import get_settings
                settings = get_settings()
                clear_minutes = getattr(
                    settings, "ralph_follower_divergence_halt_clear_minutes", 0
                )
            except Exception as exc:
                # The import itself must sit inside the guard: a config-module
                # failure here would otherwise propagate out of a clean-read
                # clear path that previously imported nothing, aborting the whole
                # per-strategy tracking pass instead of falling back.
                clear_minutes = 0
                log.warning(
                    "copy_leg_halt_clear_config_unavailable: strategy_id=%d "
                    "default=sticky error=%s",
                    strategy.id, str(exc),
                )
            now_mono = time.monotonic()
            # An armed halt ALWAYS gets a timestamp when it arms, and reload
            # prunes the two together — but if the pair is ever out of sync, the
            # dwell must still be able to elapse. Backfill once (starting the
            # dwell now) rather than defaulting inline, which would re-anchor to
            # "now" on every poll and wedge the seat halted forever.
            if strategy.id not in self._copy_leg_halt_last_divergence:
                self._copy_leg_halt_last_divergence[strategy.id] = now_mono
            dwell_elapsed = (
                clear_minutes > 0
                and now_mono - self._copy_leg_halt_last_divergence[strategy.id]
                >= clear_minutes * 60
            )
            if informative:
                clear_reason = "divergence_resolved"
            elif dwell_elapsed:
                clear_reason = "divergence_quiet_dwell"

        if clear_reason is not None:
            reason = self._copy_leg_halted.pop(strategy.id)
            # This legacy notification predates exact-route receipts and expects
            # a display subject. Keep its compatibility value separate from the
            # receipt identity: a comma-joined list (or a reason) is not an exact
            # follower account and must never be stored as one.
            resolved_follower_accounts = ",".join(sorted(resolved_followers)) or reason
            configured_followers = set(strategy.follower_accounts)
            resolved_configured_followers = resolved_followers & configured_followers
            removed_followers = resolved_followers - configured_followers
            instrument = strategy.live_instrument_id or strategy.instrument_id
            halt_enabled = self._copy_episode_halts_enabled(strategy)
            # A halt is strategy-scoped, but any route evidence must name an
            # actual account. Emit bounded per-route facts for resolved configured
            # legs and topology-pruned legs separately; the aggregate transition
            # intentionally carries no follower because its route is unknown.
            for follower in sorted(resolved_configured_followers):
                self._record_containment(
                    "legacy_copy_leg_halt", "configured_follower_resolved", strategy=strategy,
                    follower=follower, before={"halted": True, "reason": reason},
                    after={"halted": False}, halt_enabled=halt_enabled,
                )
            for follower in sorted(removed_followers):
                self._record_containment(
                    "legacy_copy_leg_halt", "follower_removed_pruned", strategy=strategy,
                    follower=follower, before={"halted": True, "reason": reason},
                    after={"halted": False}, halt_enabled=halt_enabled,
                )
            receipt_outcome = (
                "cleared_after_follower_removal"
                if resolved_followers and not resolved_configured_followers
                else clear_reason
            )
            self._record_containment(
                "legacy_copy_leg_halt", receipt_outcome, strategy=strategy,
                follower=None,
                before={"halted": True, "reason": reason, "route": "unknown"},
                after={"halted": False, "route": "unknown"},
                halt_enabled=halt_enabled,
            )
            log.warning(
                "copy_leg_halt_cleared: strategy_id=%d instrument=%s prior=%s reason=%s "
                "— new entries re-enabled",
                strategy.id, instrument, reason, clear_reason,
            )
            self._record_rejection_event(
                event_type="follower_divergence_halt",
                strategy_id=strategy.id,
                sim_account=strategy.broker_account_name,
                follower_account=resolved_follower_accounts,
                instrument=instrument,
                reason=clear_reason,
                action_taken="halt_cleared",
            )
            asyncio.ensure_future(
                self._notify_copy_leg_halt(
                    strategy, resolved_follower_accounts, 0, halted=False
                )
            )

        # Add now-divergent pairs to the tracker (set semantics — re-add is
        # idempotent). Existing dedup logic inside _handle_follower_divergences
        # handles the alert side; we just track presence here.
        for follower in now_divergent_followers:
            self._follower_divergence_active.add((strategy.id, follower))

        if read_ok:
            await self._observe_copy_episodes_from_divergences(strategy, divergences)
        if divergences:
            await self._handle_follower_divergences(strategy, divergences)

    def _try_nt_execution_recovery(self, pending: dict) -> bool:
        """V4.1.18: NT-execution-backed fill recovery for fast-SL race misses.

        When a pending order hits the 60s discard threshold and CT still shows
        no open position, the fill may have happened and closed (entry+SL in
        <5s) before any fast-poll tick could observe it. This method checks
        nt_executions for a matching entry fill AND a subsequent exit fill.
        If both are present, synthesizes the closed position so Ralph DB has
        a realized_pnl row rather than a 'Discarded' order.

        Returns True if recovery succeeded (caller should mark order Filled),
        False if insufficient data (caller should discard as before).

        Only creates a position when BOTH entry and exit fills are confirmed —
        avoids phantom open positions when just the entry exists.
        """
        from datetime import timedelta
        from sqlalchemy import text

        strategy = pending.get("strategy")
        if not strategy:
            return False

        instrument = pending.get("instrument", strategy.instrument_id)
        base_symbol = instrument.replace(".v.0", "")
        action = pending.get("action", "")
        if not action:
            return False

        entry_side = "Long" if action == "Buy" else "Short"
        exit_side = "Short" if entry_side == "Long" else "Long"
        placed_at = pending["placed_at"]  # naive UTC datetime
        account = strategy.broker_account_name or ""
        if not account:
            return False

        try:
            # Issue #352: the broker fill clock (nt_time) frequently precedes
            # placed_at — back off the lower bound by the measured worst-case
            # skew so the entry fill is not excluded. See
            # NT_RECOVERY_ENTRY_LOOKBACK_SECONDS for the data behind 90s.
            search_start = placed_at - timedelta(
                seconds=NT_RECOVERY_ENTRY_LOOKBACK_SECONDS
            )
            search_end = placed_at + timedelta(seconds=120)
            with get_db() as db:
                entry_row = db.execute(
                    text("""
                        SELECT id, price, quantity, nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": entry_side,
                        "start_t": search_start,
                        "end_t": search_end,
                    },
                ).fetchone()

                if not entry_row:
                    return False

                entry_price = float(entry_row.price)
                entry_nt_time = entry_row.nt_time

                exit_end = entry_nt_time + timedelta(seconds=300)
                exit_row = db.execute(
                    text("""
                        SELECT id, price, quantity, nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time > :entry_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": exit_side,
                        "entry_t": entry_nt_time,
                        "end_t": exit_end,
                    },
                ).fetchone()

                if not exit_row:
                    return False

                exit_price = float(exit_row.price)

        except Exception as e:
            log.debug("nt_recovery_query_error: strategy_id=%d error=%s", strategy.id, str(e))
            return False

        try:
            self._update_order_fill(pending["order_db_id"], fill_price=entry_price, quantity=pending["quantity"])
            self._record_fill(pending["order_db_id"], entry_price, pending["quantity"])
            self._create_position(strategy, pending, entry_price)
            # #570 (Forge CRITICAL-B): nt_recovery reconstructs a CONFIRMED real
            # entry fill + real opposite-side exit fill pair (both from
            # nt_executions) — exactly the #564 stale-entry/fast-real-exit class.
            # Close as BRACKET so the detector runs; classifying it FLATTEN would
            # silently miss a phantom reconstructed through this funded-money path.
            if not self._close_position(strategy, exit_price, _EXIT_KIND_BRACKET):
                log.error(
                    "nt_recovery_close_not_durable: strategy_id=%d "
                    "exit_price=%.4f — preserving retryable recovery state",
                    strategy.id, exit_price,
                )
                return False
            # V4.1.20: Directly link the exit NT execution to the recovery position.
            # The reconciler's 60s match window can't cover the gap between NT exec
            # time and when nt_recovery fires (up to 120s later) — link directly here.
            if exit_row:
                try:
                    with get_db() as db:
                        recovery_pos = db.execute(
                            text("""
                                SELECT id FROM live_positions
                                WHERE live_strategy_id = :sid
                                ORDER BY closed_at DESC NULLS LAST
                                LIMIT 1
                            """),
                            {"sid": strategy.id},
                        ).fetchone()
                        if recovery_pos:
                            # Issue #280: also persist classification='matched_position'
                            # so audit queries reading the column directly see this
                            # exit-fill link. Without this, NULL classification + non-NULL
                            # matched_position_id silently accumulates on copy-trade sim
                            # accounts (SimCT-*-*) where nt_recovery handles the exit
                            # after the reconciler's match window has elapsed.
                            db.execute(
                                text("""
                                    UPDATE nt_executions
                                    SET matched_position_id = :pos_id,
                                        reconciled_at = NOW(),
                                        classification = 'matched_position'
                                    WHERE id = :nt_id
                                      AND reconciled_at IS NULL
                                """),
                                {"pos_id": recovery_pos.id, "nt_id": exit_row.id},
                            )
                            log.info(
                                "nt_recovery_exit_linked: strategy_id=%d nt_exec_id=%d position_id=%d",
                                strategy.id, exit_row.id, recovery_pos.id,
                            )
                except Exception as link_e:
                    log.warning("nt_recovery_link_error: strategy_id=%d error=%s", strategy.id, str(link_e))
            realized_pnl = (exit_price - entry_price) * (
                pending["quantity"] if action == "Buy" else -pending["quantity"]
            ) * strategy.point_value
            log.info(
                "nt_recovery_fill_created: strategy_id=%d instrument=%s entry=%.4f exit=%.4f pnl=%.2f",
                strategy.id, instrument, entry_price, exit_price, realized_pnl,
            )
            return True
        except Exception as e:
            log.error("nt_recovery_record_error: strategy_id=%d error=%s", strategy.id, str(e))
            return False

    def _try_nt_entry_only_recovery(self, pending: dict) -> bool:
        """Issue #352: NT-execution-backed entry-only recovery for CT-lag misses.

        When a pending order hits the 60s discard threshold, CT REST still shows
        no open position, AND `_try_nt_execution_recovery` failed because no
        exit fill exists yet — but an entry fill IS already present in
        `nt_executions` — that means the entry was real and the position is
        genuinely still open. CrossTrade's `/positions` REST cache simply lagged
        long enough to miss the 60s window (observed lag: 30-120s on bracket
        fills per existing V4.1 notes around line 4363).

        Without this recovery, ~$450/week of realized P&L silently disappears
        across 6 SimRalph forward-test accounts (8-29% discard rate per
        account, biased against fast-SL strategies that hit this race more
        often). Wave 1 / Agent C confirmed 100% of `Discarded` orders in the
        last 5 days have a matching `nt_executions` entry row.

        Returns True if recovery succeeded (caller should mark order Filled
        and let the existing exit-detection path close the position normally
        when CT lag clears OR an exit fill lands in nt_executions). Returns
        False if no matching entry fill exists — caller MUST still fire the
        V4.1.16 discard path to preserve the phantom-position guard for the
        genuine "CT acked, NT silently refused" case (April 22 episode).

        Sibling of `_try_nt_execution_recovery`: that method requires BOTH
        entry AND exit fills (closes the position in one shot). This method
        requires only the entry and lets the regular exit-detection loop
        close it later. The two recovery paths are non-overlapping: caller
        invokes the entry+exit recovery first, then falls through to this
        entry-only recovery, then finally to the discard fallback.
        """
        from datetime import timedelta
        from sqlalchemy import text

        strategy = pending.get("strategy")
        if not strategy:
            return False

        instrument = pending.get("instrument", strategy.instrument_id)
        base_symbol = instrument.replace(".v.0", "")
        action = pending.get("action", "")
        if not action:
            return False

        entry_side = "Long" if action == "Buy" else "Short"
        placed_at = pending["placed_at"]  # naive UTC datetime
        account = strategy.broker_account_name or ""
        if not account:
            return False

        try:
            # Issue #352: the entry fill's broker clock (nt_time) routinely
            # precedes placed_at (placed_at is captured AFTER dispatch; nt_time
            # is the broker fill stamp). Measured skew over 30d of
            # Discarded-with-NT-fill orders: -50.3s .. +0.14s. The prior bound
            # `nt_time >= placed_at` excluded the fill outright, causing the
            # order to be discarded despite a real, reconciler-matched NT fill
            # — the residual fill-divergence cause this PR closes. Back the
            # lower bound off by NT_RECOVERY_ENTRY_LOOKBACK_SECONDS (90s). Upper
            # bound stays placed_at+120s; nt_time is broker-clock not
            # Ralph-clock. A 7-day collision probe confirmed exactly one
            # candidate fill per order in this window (max_positions=1), so the
            # wider window cannot match a foreign order's fill.
            search_start = placed_at - timedelta(
                seconds=NT_RECOVERY_ENTRY_LOOKBACK_SECONDS
            )
            search_end = placed_at + timedelta(seconds=120)
            with get_db() as db:
                entry_row = db.execute(
                    text("""
                        SELECT id, price, quantity, nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time ASC
                        LIMIT 1
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": entry_side,
                        "start_t": search_start,
                        "end_t": search_end,
                    },
                ).fetchone()

                if not entry_row:
                    # No entry fill → V4.1.16 phantom-position guard fires.
                    # Caller's discard path takes over.
                    return False

                entry_price = float(entry_row.price)

        except Exception as e:
            log.debug(
                "nt_entry_only_recovery_query_error: strategy_id=%d error=%s",
                strategy.id, str(e),
            )
            return False

        try:
            self._update_order_fill(
                pending["order_db_id"],
                fill_price=entry_price,
                quantity=pending["quantity"],
            )
            self._record_fill(
                pending["order_db_id"], entry_price, pending["quantity"],
            )
            # _create_position is idempotent — guards against duplicate open rows
            self._create_position(strategy, pending, entry_price)
            # V4.1.19 parity with the regular CT entry-fill path: best-effort
            # bracket order ID capture so a later restart can cancel TP/SL legs.
            # Note: scheduled outside the try-without-await scope intentionally
            # — this is a sync method; callers awaiting it is handled in
            # `_check_fills_crosstrade` if we ever need it. For now we mirror
            # `_try_nt_execution_recovery` which also omits the bracket-ID call.
            log.info(
                "nt_entry_only_recovery_fill_created: strategy_id=%d instrument=%s "
                "entry=%.4f side=%s — position open, exit-detection will close normally",
                strategy.id, instrument, entry_price, entry_side,
            )
            return True
        except Exception as e:
            log.error(
                "nt_entry_only_recovery_record_error: strategy_id=%d error=%s",
                strategy.id, str(e),
            )
            return False

    async def _check_fills_crosstrade(self) -> None:
        """Check CrossTrade positions via REST API for fill detection.

        CrossTrade webhook is fire-and-forget (no order IDs). Fill detection
        uses a simpler approach:
        1. For strategies with current_position != 0 (we think we're in a trade):
           - Check CrossTrade REST /positions for the account+instrument
           - If position gone → TP/SL hit, close with IBKR bar price
        2. For strategies where we just sent an order (pending):
           - Check if CrossTrade now shows a position → entry fill confirmed

        Known: CrossTrade /positions has a 30-120s lag after a bracket TP/SL fill
        (observed on 2026-04-29: API showed open position 18 ticks past TP with
        unrealizedProfitLoss still updating, while DB closed_at was already written).
        This is acceptable — the 5s poll loop eventually sees the position gone.
        The lag does not cause data corruption (issue #100 RC3, no code fix needed).
        """
        # Check pending orders — did entries fill?
        resolved = []
        for pending in self._pending_orders:
            strategy = pending["strategy"]
            if not strategy:
                resolved.append(pending)
                continue

            instrument = pending.get("instrument", strategy.instrument_id)
            base_symbol = instrument.replace(".v.0", "")

            # V4.1.13: Session gate — if session has ended, don't create post-session positions.
            # Orders placed near close may still be pending when the session window closes;
            # we must not let fill detection silently open new DB positions outside RTH.
            if strategy.session and not strategy.session.is_active():
                # Check CT to see if a real position actually opened (requires flatten)
                try:
                    # #846 (H1 residual): raise_on_degraded so a malformed/empty
                    # /positions body RAISES instead of normalizing to [] (= a
                    # false "no position"). See the except-branch below.
                    ct_check = await self.ct_trader.get_positions(
                        strategy.broker_account_name, raise_on_degraded=True,
                    )
                    post_session_ct_pos = any(
                        p.instrument.replace(" ", "").split(" ")[0].startswith(base_symbol)
                        or base_symbol.startswith(p.instrument.replace(" ", "").split(" ")[0])
                        for p in ct_check
                    )
                except Exception as e:
                    # #846: fail-CLOSED. A degraded/failed read must NOT discard
                    # the pending order as "no position" — a position that opened
                    # at the session boundary during a degraded read would be left
                    # un-flattened outside RTH, and (no DB position is created) it
                    # is invisible to the db_pos!=0 reconcile path — only the
                    # db_pos==0/nt_pos!=0 orphan-flatten branch could later recover
                    # it. Treat "cannot confirm flat" as "position may exist" →
                    # flatten. A flatten of a genuinely-flat account is a harmless
                    # no-op at the broker.
                    log.warning(
                        "post_session_ct_check_degraded: strategy_id=%d instrument=%s "
                        "error=%s — cannot confirm flat, flattening fail-closed",
                        strategy.id, instrument, str(e),
                    )
                    post_session_ct_pos = True

                if post_session_ct_pos:
                    ct_instrument = strategy.live_instrument_id or strategy.instrument_id
                    # #906 (P2): CrossTrade `closeposition` is scoped by
                    # (account, instrument), not strategy — it cannot close only
                    # this seat's share of a netted account position. If ≥2 loaded
                    # seats share this broker account + base instrument, an
                    # account-wide flatten would cross-close a sibling's live
                    # position. Diversification doctrine forbids that config; guard
                    # defensively and PAGE rather than fire an ambiguous flatten.
                    # Keep the order PENDING (do not resolve) so the state stays
                    # loud, never silently discarded.
                    if self._flatten_cross_close_risk(strategy.broker_account_name, ct_instrument):
                        log.critical(
                            "post_session_flatten_cross_close_blocked: strategy_id=%d account=%s "
                            "instrument=%s — ≥2 seats share this account+instrument; refusing "
                            "account-wide flatten (would cross-close a sibling). Order kept pending.",
                            strategy.id, strategy.broker_account_name, ct_instrument,
                        )
                        try:
                            await self._notify_flatten_cross_close_blocked(
                                strategy, ct_instrument, "post_session",
                            )
                        except Exception as _e:  # noqa: BLE001 — paging must never break the tick
                            log.warning("post_session_flatten_cross_close_page_failed: %s", str(_e))
                        # Do NOT resolve — leave pending for operator/next tick.
                        continue

                    log.warning(
                        "post_session_fill_detected_flattening: strategy_id=%d instrument=%s — session ended, flattening real position",
                        strategy.id, instrument,
                    )
                    flat_ok = False
                    try:
                        flat_ok = await self.ct_trader.flatten_position(strategy.broker_account_name, ct_instrument)
                    except Exception as e:
                        log.error("post_session_flatten_failed: strategy_id=%d error=%s", strategy.id, str(e))
                        flat_ok = False
                    if not flat_ok:
                        # #906 (P1): #846 made the flatten DECISION fail-closed; this
                        # is the EXECUTION half. flatten_position returns False (or
                        # raised) on a failed flatten — the position may still be
                        # open outside RTH. Do NOT resolve/discard the pending order:
                        # keep it pending so the next 5s tick retries, backstopped by
                        # the 300s reconcile db_pos==0/nt_pos!=0 orphan-flatten branch.
                        fails = self._post_session_flatten_failures.get(strategy.id, 0) + 1
                        self._post_session_flatten_failures[strategy.id] = fails
                        log.error(
                            "post_session_flatten_unconfirmed: strategy_id=%d instrument=%s "
                            "consecutive_failures=%d — flatten returned False/failed; keeping order pending for retry",
                            strategy.id, instrument, fails,
                        )
                        # #906/PR#916 review: a persistent flatten failure (broker/
                        # webhook outage) would otherwise retry SILENTLY. Escalate
                        # after N consecutive failures so a real position stuck open
                        # outside RTH is operator-visible (deduped inside the notify).
                        if fails >= _POST_SESSION_FLATTEN_ALERT_AFTER:
                            try:
                                await self._notify_post_session_flatten_stuck(
                                    strategy, ct_instrument, fails,
                                )
                            except Exception as _e:  # noqa: BLE001 — paging must never break the tick
                                log.warning("post_session_flatten_stuck_page_failed: %s", str(_e))
                        continue
                    # Flatten confirmed — clear the consecutive-failure counter.
                    self._post_session_flatten_failures.pop(strategy.id, None)
                else:
                    self._post_session_flatten_failures.pop(strategy.id, None)
                    log.warning(
                        "post_session_pending_order_discarded: strategy_id=%d instrument=%s — session ended, no CT position",
                        strategy.id, instrument,
                    )
                resolved.append(pending)
                continue

            # Check CrossTrade positions for this account
            try:
                ct_positions = await self.ct_trader.get_positions(strategy.broker_account_name)
            except Exception as e:
                log.debug("ct_fill_check_error: %s", str(e))
                continue

            # Look for a matching position
            has_position = False
            fill_price = 0.0
            for pos in ct_positions:
                pos_instrument = pos.instrument.replace(" ", "").split(" ")[0]  # Strip month codes
                # Match base symbol (CrossTrade may return "ES 06-26" or just "ES")
                if pos_instrument.startswith(base_symbol) or base_symbol.startswith(pos_instrument):
                    has_position = True
                    fill_price = pos.avg_price
                    break

            if has_position and fill_price > 0:
                # #461: resolve the price to BOOK (prefer real traded-contract
                # fill); never leaves the order pending.
                book_price, fill_source = self._resolve_entry_fill_price(
                    strategy, fill_price, instrument, strategy.broker_account_name,
                    pending.get("action", ""), pending["placed_at"],
                )
                log.info(
                    "ct_entry_fill_detected: strategy_id=%d instrument=%s fill_price=%.2f source=%s",
                    strategy.id, instrument, book_price, fill_source,
                )
                # Update order status — #409: stamp the real broker fill time
                # (nt_executions.nt_time) instead of NOW() when a matching
                # execution exists, so filled_at reflects execution, not poll lag.
                _bft = self._lookup_broker_fill_time(
                    strategy.broker_account_name, base_symbol,
                    pending.get("action", ""), pending["placed_at"],
                )
                self._update_order_fill(
                    pending["order_db_id"],
                    fill_price=book_price,
                    quantity=pending["quantity"],
                    fill_timestamp=_bft,
                )
                self._record_fill(pending["order_db_id"], book_price, pending["quantity"])
                self._create_position(strategy, pending, book_price)
                # V4.1.19: Best-effort bracket order ID capture (issue #100 RC2)
                await self._try_save_bracket_order_ids(strategy, strategy.broker_account_name)

                # Reset failure counter
                self._consecutive_failures[strategy.id] = 0
                # #461: page the operator when book-at-fill booked a suspect price.
                if fill_source == "ct_suspect":
                    await self._notify_suspect_fill_booked(strategy, instrument, book_price)
                resolved.append(pending)

            else:
                # Check if order was placed long enough ago to consider it failed
                elapsed = (datetime.utcnow() - pending["placed_at"]).total_seconds()
                if elapsed > 60:
                    # V4.1.16: Re-poll CT one more time. If no broker position
                    # exists, the webhook ack ("success: True") was meaningless —
                    # NinjaTrader never executed. Discard the order. NEVER write
                    # a phantom position from the IBKR bar.
                    #
                    # The previous behavior (ct_fill_assumed) wrote a fake
                    # live_positions row at IBKR-bar Close, corrupting every
                    # downstream stat. 24 events on 2026-04-22 produced 13
                    # phantom positions across s49/s54/s59/s65 with zero broker
                    # executions in the NinjaTrader CSV.
                    try:
                        # #846 (H1 residual): raise_on_degraded so a malformed/
                        # empty /positions body RAISES instead of normalizing to
                        # [] — which would discard a genuinely-filled order as a
                        # never-executed phantom. A degraded read hits the except
                        # → leave pending another tick (fail-safe); the 300s
                        # reconcile orphan-flatten branch backstops a real
                        # untracked fill.
                        ct_recheck = await self.ct_trader.get_positions(
                            strategy.broker_account_name, raise_on_degraded=True,
                        )
                    except Exception as e:
                        log.warning(
                            "ct_fill_recheck_error: strategy_id=%d error=%s — leaving pending another tick",
                            strategy.id, str(e),
                        )
                        continue
                    late_pos = None
                    for pos in ct_recheck:
                        pi = pos.instrument.replace(" ", "").split(" ")[0]
                        if pi.startswith(base_symbol) or base_symbol.startswith(pi):
                            late_pos = pos
                            break
                    if late_pos is not None and late_pos.avg_price > 0:
                        # #459: CT confirms a REAL open position (>60s elapsed).
                        # It MUST be booked + exit-managed by Ralph — the old
                        # leave-pending path silently dropped real broker fills.
                        # Resolve the price (prefer real traded-contract fill);
                        # never leave pending.
                        book_price, fill_source = self._resolve_entry_fill_price(
                            strategy, late_pos.avg_price, instrument,
                            strategy.broker_account_name,
                            pending.get("action", ""), pending["placed_at"],
                        )
                        log.info(
                            "ct_late_fill_booked: strategy_id=%d instrument=%s fill_price=%.4f "
                            "elapsed=%.1fs source=%s",
                            strategy.id, instrument, book_price, elapsed, fill_source,
                        )
                        _bft = self._lookup_broker_fill_time(
                            strategy.broker_account_name, base_symbol,
                            pending.get("action", ""), pending["placed_at"],
                        )
                        self._update_order_fill(
                            pending["order_db_id"],
                            fill_price=book_price,
                            quantity=pending["quantity"],
                            fill_timestamp=_bft,
                        )
                        self._record_fill(
                            pending["order_db_id"], book_price, pending["quantity"],
                        )
                        self._create_position(strategy, pending, book_price)
                        # V4.1.19: Best-effort bracket order ID capture (issue #100 RC2)
                        await self._try_save_bracket_order_ids(strategy, strategy.broker_account_name)
                        self._consecutive_failures[strategy.id] = 0
                        # #461/#459: a confirmed-REAL late position booked at a suspect
                        # price is the most urgent case — page the operator (audit row
                        # already written by the resolver).
                        if fill_source == "ct_suspect":
                            await self._notify_suspect_fill_booked(strategy, instrument, book_price)
                        resolved.append(pending)
                    else:
                        # V4.1.18: Before discarding, check nt_executions for a
                        # fast-SL fill pair (entry+exit both completed before CT
                        # could show the position). This recovers the 8.4% race-miss
                        # class where tight-SL strategies open+close in <5s.
                        recovered = self._try_nt_execution_recovery(pending)
                        if recovered:
                            self._consecutive_failures[strategy.id] = 0
                            resolved.append(pending)
                        else:
                            # Issue #352: Before discarding, check nt_executions
                            # for an entry-only fill — position is genuinely
                            # open in NT but CT REST `/positions` cache lagged
                            # past the 60s window. Recovers the bulk of the
                            # 8-29%-per-account silent-discard class (~$450/wk
                            # unrecorded P&L across 6 SimRalph accounts). Exit
                            # will close normally via the regular ct exit-
                            # detection loop OR a later nt_executions exit row.
                            recovered_entry_only = self._try_nt_entry_only_recovery(pending)
                            if recovered_entry_only:
                                self._consecutive_failures[strategy.id] = 0
                                resolved.append(pending)
                            else:
                                # No combination of eventually-consistent CrossTrade
                                # snapshots and NT execution polling proves that an
                                # accepted webhook can no longer fill. Preserve the
                                # pending order and quarantine the seat rather than
                                # freeing it into a possible delayed broker entry.
                                if not pending.get("_unconfirmed_entry_quarantined"):
                                    if self._quarantine_unconfirmed_entry(
                                        strategy, instrument, pending["order_db_id"],
                                    ):
                                        pending["_unconfirmed_entry_quarantined"] = True

        for p in resolved:
            if p in self._pending_orders:
                self._pending_orders.remove(p)

        # Check for TP/SL exits — strategies where we have a position
        for strategy in self.strategies:
            if strategy.current_position == 0:
                continue

            # V4.1.3: Skip strategies being session-flattened — flatten handler owns P&L
            if strategy.id in self._flatten_pending:
                continue

            # Skip strategies with pending orders (still waiting for entry fill)
            if any(p["strategy"].id == strategy.id for p in self._pending_orders if p["strategy"]):
                continue

            instrument = strategy.live_instrument_id or strategy.instrument_id
            base_symbol = instrument.replace(".v.0", "")

            try:
                # #832 (H1): raise_on_degraded so a malformed/empty /positions
                # body raises instead of masquerading as "no position" (= flat).
                # A degraded read must NEVER book a phantom exit while the broker
                # still holds the position with live TP/SL — leave it for the
                # next tick / the 300s reconcile backstop. Fail-closed.
                ct_positions = await self.ct_trader.get_positions(
                    strategy.broker_account_name, raise_on_degraded=True,
                )
            except Exception:
                continue

            # Check if position still exists on CrossTrade/NinjaTrader
            still_open = False
            for pos in ct_positions:
                pos_instrument = pos.instrument.replace(" ", "").split(" ")[0]
                if pos_instrument.startswith(base_symbol) or base_symbol.startswith(pos_instrument):
                    still_open = True
                    break

            if not still_open:
                # Position appears gone — TP or SL hit. #832 (H1): a SINGLE
                # /positions read showing flat is not enough to book a bracket
                # exit. A transient (well-formed) empty or lagged body would
                # zero a still-held position and free the seat to re-enter at
                # double size. Confirm with a SECOND read (the same two-read
                # protocol the reconcile path uses at :9608) before booking. If
                # the confirm read shows the position — or is degraded/raises —
                # preserve the position and let a later tick / the 300s
                # reconcile resolve it. Fail-closed.
                await asyncio.sleep(0.5)
                try:
                    ct_confirm = await self.ct_trader.get_positions(
                        strategy.broker_account_name, raise_on_degraded=True,
                    )
                except Exception as _e:
                    log.warning(
                        "ct_exit_confirm_degraded: strategy_id=%d error=%s "
                        "— preserving position, not booking exit",
                        strategy.id, str(_e),
                    )
                    continue
                confirm_open = False
                for pos in ct_confirm:
                    pos_instrument = pos.instrument.replace(" ", "").split(" ")[0]
                    if pos_instrument.startswith(base_symbol) or base_symbol.startswith(pos_instrument):
                        confirm_open = True
                        break
                if confirm_open:
                    log.info(
                        "ct_exit_flat_retracted: strategy_id=%d — position "
                        "reappeared on confirm read (CT lag), exit not booked",
                        strategy.id,
                    )
                    continue

                # Both reads confirmed flat — TP or SL hit.
                # V4.1.2: Compute exit price from known bracket levels instead of
                # using IBKR bar close (which can be 2-15 ticks off).
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                ibkr_close = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0

                # Phantom-exit fix (2026-06-02): prefer the broker's REAL exit fill
                # over the bracket/bar-close computation. Bracketless strategies
                # (e.g. donchian) fall back to ibkr_close inside
                # _compute_bracket_exit_price; on high-point instruments (GC: a 27pt
                # intrabar gap x $100 = $2,680 phantom) that tripped the global daily
                # loss limit.
                #
                # #473 (MED-1): _close_position is now the SINGLE point that resolves
                # the real nt_executions exit fill. Do NOT pre-resolve here too — a
                # second lookup could match a different row if an NT insert lands
                # between the two reads, booking one price while logging another.
                # Compute only the frame-consistent .v.0 fallback; _close_position
                # prefers the real fill over it when one exists.
                exit_price, source = self._compute_bracket_exit_price(
                    strategy, ibkr_close,
                )

                log.info(
                    "ct_tp_sl_exit_detected: strategy_id=%d prev_pos=%d fallback_exit=%.4f fallback_source=%s ibkr_close=%.4f",
                    strategy.id, strategy.current_position, exit_price, source, ibkr_close,
                )
                if not self._close_position(strategy, exit_price, _EXIT_KIND_BRACKET):
                    log.error(
                        "ct_tp_sl_exit_close_not_durable: strategy_id=%d "
                        "exit_price=%.4f — preserving retryable state",
                        strategy.id, exit_price,
                    )

        # Update prices for all open positions
        await self._update_position_prices()

    def _lookup_broker_exit_fill_price(
        self, account: str, base_symbol: str, position_qty: int, not_before=None,
    ) -> float:
        """Return the broker's REAL exit fill price from nt_executions for a
        just-closed position, or 0.0 if none found. Mirrors the #409
        _lookup_broker_fill_time match shape (account + base instrument + side
        within a recent window). The CLOSING fill's market-position side is the
        opposite of the held position: a long (qty>0) closes with a Short-side
        fill, a short (qty<0) closes with a Long-side fill. Additive +
        fallback-safe: never raises into the close path.

        #584 (multi-lot exit): a multi-contract exit can land as MULTIPLE
        nt_executions rows at different prices. The old behaviour took the single
        most-recent row (``ORDER BY nt_time DESC LIMIT 1``) and ``_close_position``
        applied that one price to the WHOLE signed quantity — booking realized P&L
        off one partial instead of the quantity-weighted average (silent P&L
        corruption proportional to the intra-exit price spread). This lookup now
        fetches every closing-side row in the anchored window and delegates to
        ``_assemble_exit_fill_price`` to book the quantity-weighted average ONLY
        when the rows compose the exit unambiguously (their quantities sum EXACTLY
        to ``abs(position_qty)``), mirroring the #508 ``_assemble_leg_fills``
        unambiguous-set rule. An incomplete/ambiguous/mixed-quantity set DEFERS
        (returns 0.0 -> caller keeps the passed price), never guessing a subset.

        #473 (per-close anchor): the ``[now-180s, now+30s]`` window most-recent
        match is unlinked to a specific position. Once #473 routes EVERY close
        path through this lookup (via ``_resolve_exit_fill_price`` in
        ``_close_position``), a fast-flipping seat (e.g. donchian gold opening +
        closing within 180s) could match the PRIOR round-trip's exit fill when
        the current fill has not yet landed in ``nt_executions``. ``not_before``
        (the position's ``opened_at``) lower-bounds ``nt_time`` so a matched fill
        must have occurred during THIS position's lifetime; if the current fill
        is not present yet the lookup returns 0.0 (caller keeps the passed price)
        rather than booking a stale prior-trip fill. ``None`` preserves the
        original window (back-compat for any caller that does not pass it).
        """
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import text

        if not account or position_qty == 0:
            return 0.0
        # #708: fail-safe DEFER when this (account, base instrument) has ≥2 enabled
        # seats. The lookup attributes fills by account+base-instrument+close-side+time
        # with no position-id join key (CrossTrade bracket ids vs nt_executions.order_id
        # are different namespaces), so on a shared account+instrument a neighbour
        # strategy's closing-side fill can be misattributed into THIS position. Rather
        # than risk booking a wrong fill's price, return 0.0 so the caller keeps the
        # passed price (the documented #473/#577 fail-safe). The set is empty in the
        # current live config -> no-op, behaviour byte-identical. Defensive getattr:
        # the unit tests build the executor via __new__ without __init__.
        collisions = getattr(self, "_exit_attribution_collisions", None)
        if collisions and (account.strip().lower(), base_symbol.strip().lower()) in collisions:
            log.warning(
                "exit_fill_attribution_collision_defer: account=%s base_instrument=%s — "
                "shared account+instrument seat (#708); DEFERring to passed price to avoid "
                "neighbour-fill misattribution",
                account, base_symbol,
            )
            return 0.0
        exit_side = "Short" if position_qty > 0 else "Long"
        try:
            now = datetime.now(timezone.utc)
            start_t = now - timedelta(seconds=180)
            # #473: never look before the position opened — excludes a prior
            # round-trip's exit fill on a fast-flipping seat. live_positions.opened_at
            # is a tz-NAIVE column (DateTime, read via raw SQL → naive); treat it as
            # UTC (dora postgres stores UTC) so it is comparable to the tz-aware
            # window. A naive-vs-aware ``>`` would raise TypeError → swallowed by the
            # except below → silent 0.0 → re-booking the .v.0 phantom, so normalize
            # FIRST (mirrors the tzinfo guards elsewhere in this file).
            if not_before is not None:
                if getattr(not_before, "tzinfo", None) is None:
                    not_before = not_before.replace(tzinfo=timezone.utc)
                if not_before > start_t:
                    start_t = not_before
            end_t = now + timedelta(seconds=30)
            with get_db() as db:
                rows = db.execute(
                    text("""
                        SELECT price, quantity, nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time DESC
                        LIMIT 50
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": exit_side,
                        "start_t": start_t,
                        "end_t": end_t,
                    },
                ).fetchall()
            # #584: tighten the generous candidacy window to the just-happened exit
            # burst (#508 acceptance-proximity gate) so a same-account neighbor's
            # earlier closing-side fills cannot enter the set, then book the
            # quantity-weighted average across the composing fills (unambiguous-set
            # rule), or 0.0 to DEFER to the caller's passed price.
            rows = _cluster_exit_fills(rows, _EXIT_FILL_CLUSTER_SECS)
            return _assemble_exit_fill_price(rows, abs(int(position_qty)))
        except Exception as e:  # noqa: BLE001 - must never break close handling
            log.debug(
                "broker_exit_fill_price_lookup_error: account=%s instr=%s error=%s",
                account, base_symbol, str(e),
            )
        return 0.0

    def _lookup_broker_entry_fill_time(
        self, account: str, base_symbol: str, position_qty: int, opened_at_utc=None,
    ):
        """Return THIS position's broker ENTRY fill row (price + nt_time), or None.

        #577 uses this row to anchor the exit-fill lower bound to "after THIS
        entry" instead of "after the DB INSERT": receipts 4222/4189 show the
        NinjaTrader-side TP/SL round-trip can beat the live_positions INSERT by
        milliseconds to seconds, so an ``opened_at`` floor can exclude the real
        exit fill and book a fabricated flat close. Match shape intentionally
        mirrors ``_lookup_broker_exit_fill_price`` (account + base instrument +
        side) but entry side is the held side: Long for positive quantity, Short
        for negative quantity. Ambiguity fail-safe (#577 review, Forge HIGH-1 /
        MED): if MORE than one entry-side fill sits in the lookback window (fast
        same-side re-entry, or a multi-row partial/scale-in entry whose
        ``avg_entry_price`` matches no single row), return None — the caller's
        grace floor is the safe anchor; never guess between candidate fills.
        Defensive contract: guards query nothing, naive timestamps are normalized
        to aware UTC before any comparison/query use, returned ``nt_time`` is
        never naive, and all lookup failures return None.
        """
        from datetime import timedelta, timezone
        from types import SimpleNamespace
        from sqlalchemy import text

        if not account or position_qty == 0 or opened_at_utc is None:
            return None
        entry_side = "Long" if position_qty > 0 else "Short"
        try:
            if getattr(opened_at_utc, "tzinfo", None) is None:
                opened_at_utc = opened_at_utc.replace(tzinfo=timezone.utc)
            start_t = opened_at_utc - timedelta(seconds=_ENTRY_FILL_ANCHOR_LOOKBACK_S)
            end_t = opened_at_utc + timedelta(seconds=5)
            with get_db() as db:
                rows = db.execute(
                    text("""
                        SELECT price, nt_time
                        FROM nt_executions
                        WHERE LOWER(account) = LOWER(:account)
                          AND instrument LIKE :instr_like
                          AND side = :side
                          AND nt_time >= :start_t
                          AND nt_time <= :end_t
                        ORDER BY nt_time DESC
                        LIMIT 2
                    """),
                    {
                        "account": account,
                        "instr_like": base_symbol + "%",
                        "side": entry_side,
                        "start_t": start_t,
                        "end_t": end_t,
                    },
                ).fetchall()
            if rows and len(rows) > 1:
                log.info(
                    "entry_fill_anchor_ambiguous: account=%s instr=%s candidates=%d "
                    "— using grace-floor anchor (#577)",
                    account, base_symbol, len(rows),
                )
                return None
            row = rows[0] if rows else None
            if row is not None and getattr(row, "nt_time", None) is not None:
                nt_time = row.nt_time
                if getattr(row.nt_time, "tzinfo", None) is None:
                    nt_time = row.nt_time.replace(tzinfo=timezone.utc)
                    return SimpleNamespace(price=row.price, nt_time=nt_time)
                return row
        except Exception as e:  # noqa: BLE001 - must never break close handling
            # WARNING not debug (#577 review SFH HIGH-1): the live executor runs at
            # INFO, and a persistent failure here (schema drift, pool exhaustion)
            # silently degrades EVERY close's anchor to the grace floor fleet-wide.
            log.warning(
                "broker_entry_fill_time_lookup_error: account=%s instr=%s error=%s "
                "— falling back to grace-floor anchor (#577)",
                account, base_symbol, str(e),
            )
        return None

    def _compute_exit_fill_anchor(
        self, strategy, account: str, base_symbol: str, position_qty: int,
        opened_at=None, entry_price=None,
    ):
        """Compute the #577 exit-fill lower-bound anchor for THIS position.

        ``opened_at`` is too late for fast NT-side TP/SL round-trips: receipts
        4222 and 4189 show the real broker exit can land 70ms-4s before the
        live_positions INSERT, so flooring the lookup at the DB row write drops
        the real fill and books exit==entry. The preferred anchor is therefore
        THIS position's real entry-fill ``nt_time`` from ``nt_executions``.

        #473 HIGH-2 remains protected because exit fills must follow this
        position's entry. The entry row is accepted only through a price-identity
        gate: our position entry was resolved from broker fills, so its
        ``avg_entry_price`` should equal the matching entry-side row, while a
        prior round-trip's entry-side row almost never sits at the identical
        price. If our entry is missing or fails that gate, the fallback is a tight
        5s grace floor; a prior trip's exit can only match if it landed within 5s
        of THIS INSERT and our own exit fill is absent, instead of losing every
        fast-round-trip real fill as the old ``opened_at`` anchor did.

        Naive/aware contract: ``live_positions.opened_at`` is tz-naive and
        ``nt_executions.nt_time`` is tz-aware, so normalize to aware UTC before
        any comparison. The #473 failure mode was a TypeError swallowed by a broad
        except; this helper normalizes first and fail-safes to the unchanged
        ``opened_at`` on any unexpected error, never raising into close handling.
        """
        from datetime import timedelta, timezone

        if opened_at is None:
            return None

        # Normalize BEFORE the main try so the error fallback below can return an
        # aware-UTC anchor (#577 review SFH LOW-1: a naive fallback is safe today
        # only because the sole consumer re-normalizes; don't rely on courtesy).
        # The normalize itself is guarded — an unexpected opened_at shape falls
        # back to the unchanged value (pre-#577 behavior).
        try:
            opened_at_utc = (
                opened_at.replace(tzinfo=timezone.utc)
                if getattr(opened_at, "tzinfo", None) is None
                else opened_at
            )
        except Exception:  # noqa: BLE001 — unknown opened_at shape; keep pre-#577 anchor
            return opened_at

        try:
            grace_floor = opened_at_utc - timedelta(seconds=_EXIT_FILL_ANCHOR_GRACE_S)
            row = self._lookup_broker_entry_fill_time(
                account, base_symbol, position_qty, opened_at_utc,
            )

            anchor = grace_floor
            anchor_source = "grace_floor"
            if (
                entry_price is not None
                and row is not None
                and getattr(row, "price", None) is not None
            ):
                entry_price_f = float(entry_price)
                tick_size = getattr(strategy, "tick_size", None)
                band = (
                    2 * tick_size
                    if tick_size and tick_size > 0
                    else 0.0005 * entry_price_f
                )
                if abs(float(row.price) - entry_price_f) <= band:
                    nt_time = getattr(row, "nt_time", None)
                    if nt_time is not None:
                        nt_time_utc = (
                            nt_time.replace(tzinfo=timezone.utc)
                            if getattr(nt_time, "tzinfo", None) is None
                            else nt_time
                        )
                        # Strictly-tightening clamp (#577 Forge re-review HIGH-1
                        # residual): the entry-fill anchor may only NARROW the
                        # window relative to the grace floor, never widen it — a
                        # single same-price prior-trip entry inside the lookback
                        # could otherwise pass the price gate and re-open up to
                        # 10s of prior-trip exposure. Both receipts (entry-fill
                        # lag 1.0s / 4.3s) sit inside the 5s grace, so the clamp
                        # costs nothing legitimate; an exit fill landing >5s
                        # before its own INSERT fails LOUD (pnl=0 + the
                        # exit_equals_entry_suspect alarm) instead of risking a
                        # silent wrong-fill booking.
                        anchor = max(nt_time_utc, grace_floor)
                        anchor_source = (
                            "entry_fill" if nt_time_utc >= grace_floor
                            else "grace_floor_clamped"
                        )
            # #577 review SFH LOW-3: record which anchor each close used so the
            # next P&L incident triage reads it from the journal instead of
            # reconstructing the decision by hand.
            log.info(
                "exit_fill_anchor_resolved: strategy_id=%s source=%s anchor=%s",
                getattr(strategy, "id", None), anchor_source, anchor.isoformat(),
            )
            return anchor
        except Exception as e:  # noqa: BLE001 — exit anchor must never break a close
            log.warning(
                "exit_fill_anchor_compute_error: strategy_id=%s error=%s — using opened_at anchor (#577)",
                getattr(strategy, "id", None), str(e), exc_info=True,
            )
            return opened_at_utc

    def _resolve_exit_fill_price(
        self, strategy: "LiveStrategy", passed_exit_price: float, position_qty: int,
        opened_at=None, entry_price=None,
    ) -> tuple[float, str]:
        """Issue #473: resolve the realized/exit price to BOOK, preferring the real
        traded-contract exit fill (``nt_executions.price``) over the passed ``.v.0``
        bar-close / bracket mark.

        Exit-side sibling of #461's ``_resolve_entry_fill_price`` — it closes the
        realized-leg frame-mix #461 left open (#461 fixed the entry leg and the
        unrealized mark; the realized exit still booked the ``.v.0`` frame on the
        non-CT-TP/SL close paths). Mirrors that method's resolution + band logic:

          1. If NinjaTrader has the real traded-contract exit fill
             (``_lookup_broker_exit_fill_price`` > 0) -> BOOK that price. Log an
             observe-only divergence line + audit row when it materially diverges
             from the passed mark (gold's ~25pt frame offset).
          2. Otherwise -> BOOK the passed price (current behaviour). Non-gold
             instruments have no frame offset, so the matched real fill ~= the
             passed bar-close and no divergence is flagged.

        #577: the ``not_before`` anchor is now THIS position's real entry-fill
        time (or a tight 5s grace floor), not the ``live_positions.opened_at`` DB
        INSERT time. Fast NinjaTrader-side TP/SL fills can arrive in
        ``nt_executions`` before the row INSERT, and anchoring at ``opened_at``
        excluded the real exit fill, falling back to exit==entry and realized
        P&L 0.0.

        Returns ``(price_to_book, source)`` with ``source`` one of
        ``"broker"`` | ``"passed"``. Fail-safe: any error keeps the passed price
        and is logged; this NEVER raises into the close path and can only improve
        fidelity, never block a close.
        """
        try:
            instrument = strategy.live_instrument_id or strategy.instrument_id
            base_symbol = instrument.replace(".v.0", "").replace(" ", "").split(" ")[0]
            anchor = self._compute_exit_fill_anchor(
                strategy, strategy.broker_account_name, base_symbol, position_qty,
                opened_at=opened_at, entry_price=entry_price,
            )
            broker = self._lookup_broker_exit_fill_price(
                strategy.broker_account_name, base_symbol, position_qty, not_before=anchor,
            )
        except Exception as e:  # noqa: BLE001 — exit-fill lookup must never break the close path
            log.warning(
                "exit_fill_resolve_error: strategy_id=%d error=%s — booking passed price (#473)",
                strategy.id, str(e), exc_info=True,
            )
            return (float(passed_exit_price), "passed")

        # Once we have a real broker fill, ALWAYS book it — the observe-only
        # divergence log + audit row below must never be able to downgrade the
        # decision back to the .v.0 passed price (the exact bug #473 fixes). The
        # band/audit work is wrapped in its own guard so a math/audit error can
        # only drop the diagnostics, not the booked price.
        if broker > 0:
            try:
                sl_ticks = int(strategy.parameters.get("sl_ticks", 0) or 0)
                band = 2.0 * sl_ticks * strategy.tick_size if sl_ticks > 0 else 0.005 * broker
                if abs(broker - float(passed_exit_price)) > band:
                    # WARNING (not INFO): the #473 phantom went unnoticed because
                    # nothing surfaced the .v.0-vs-real exit gap. Expected on every
                    # gold close (~25pt basis), so it is logged + audited, not paged.
                    log.warning(
                        "exit_fill_passed_vs_broker_divergence: strategy_id=%d instrument=%s "
                        "passed=%.4f broker=%.4f band=%.4f — booking real traded-contract exit fill (#473)",
                        strategy.id, instrument, float(passed_exit_price), broker, band,
                    )
                    self._record_rejection_event(
                        event_type="exit_fill_passed_broker_divergence",
                        strategy_id=strategy.id,
                        sim_account=strategy.broker_account_name,
                        instrument=instrument,
                        reason=f"passed={passed_exit_price:.4f} broker={broker:.4f} band={band:.4f}",
                        action_taken="booked_broker_exit_price",
                    )
            except Exception as e:  # noqa: BLE001 — diagnostics must never drop the real fill
                log.warning(
                    "exit_fill_divergence_audit_error: strategy_id=%d error=%s — still booking broker fill (#473)",
                    strategy.id, str(e), exc_info=True,
                )
            return (broker, "broker")

        return (float(passed_exit_price), "passed")

    def _compute_bracket_exit_price(
        self, strategy: LiveStrategy, ibkr_close: float,
    ) -> tuple[float, str]:
        """Compute exit price from known bracket TP/SL levels.

        V4.1.2: When a bracket order's TP/SL fires on NinjaTrader, the fill
        happens at a precise tick level. Instead of using the IBKR bar close
        (which can be 2-15 ticks off), we compute the exact exit price from
        the strategy's TP/SL parameters.

        Issue #473: the IBKR bar close (``ibkr_close``) is in the ``.v.0``
        continuous frame, but the bracket TP/SL levels are computed from the
        real-frame ``avg_entry_price`` (#461). For ``.v.0``-offset instruments
        (gold: ~25pt basis) mixing the two frames flipped the TP/SL direction
        heuristic AND blew the 50-tick sanity gate (25pt = 250 GC ticks >> 50),
        so the function fell through to returning the ``.v.0`` close — the
        realized phantom this issue is about. Convert ``ibkr_close`` into the
        real (broker) frame FIRST using the per-position basis
        ``entry_v0_mark - avg_entry_price`` (#461 snapshotted the ``.v.0`` mark at
        entry), then every comparison and the returned price live in the real
        frame. A NULL ``entry_v0_mark`` (non-gold, or a pre-#461 position) yields
        basis 0 -> unchanged behaviour.

        Returns (exit_price, source) where source is "computed" or "ibkr". The
        returned price is always in the real (broker) frame.
        """
        from sqlalchemy import text

        if ibkr_close <= 0:
            return 0.0, "none"

        # Get the open position's entry price + the .v.0 mark snapshotted at entry.
        with get_db() as db:
            pos = db.execute(
                text("""
                    SELECT avg_entry_price, quantity, entry_v0_mark
                    FROM live_positions
                    WHERE live_strategy_id = :sid AND closed_at IS NULL
                    ORDER BY opened_at DESC LIMIT 1
                """),
                {"sid": strategy.id},
            ).fetchone()

        if not pos:
            return ibkr_close, "ibkr"

        entry_price = float(pos.avg_entry_price)
        quantity = pos.quantity  # Signed: positive=long, negative=short
        tp_ticks = int(strategy.parameters.get("tp_ticks", 0))
        sl_ticks = int(strategy.parameters.get("sl_ticks", 0))
        tick_size = strategy.tick_size

        # #473: basis = .v.0 mark at entry - real-frame entry. Convert the .v.0 bar
        # close into the real frame so it is comparable to the real-frame entry +
        # bracket levels. NULL entry_v0_mark -> basis 0 (non-gold / pre-#461).
        entry_v0 = getattr(pos, "entry_v0_mark", None)
        basis = (float(entry_v0) - entry_price) if entry_v0 is not None else 0.0
        ibkr_close_real = ibkr_close - basis

        if tp_ticks <= 0 or sl_ticks <= 0 or tick_size <= 0:
            return ibkr_close_real, "ibkr"

        # Determine if TP or SL hit based on the real-frame close direction.
        is_long = quantity > 0
        if is_long:
            tp_price = entry_price + (tp_ticks * tick_size)
            sl_price = entry_price - (sl_ticks * tick_size)
            likely_tp = ibkr_close_real >= entry_price
        else:
            tp_price = entry_price - (tp_ticks * tick_size)
            sl_price = entry_price + (sl_ticks * tick_size)
            likely_tp = ibkr_close_real <= entry_price

        computed_exit = tp_price if likely_tp else sl_price

        # V4.1.14: Reject wildly-wrong IBKR close before trusting the fallback.
        # A stale/bogus IBKR bar (e.g. stuck subscription returning last week's
        # price) can sit hundreds of ticks from entry. If so, the IBKR close is
        # more suspect than the computed TP/SL, so prefer computed. Threshold:
        # 4x the bracket's wider side — legitimate session-flatten drift can
        # exceed TP/SL by ~3x, so 4x gives a safe margin while catching bad bars.
        # V4.1.14 used 10x which was too loose: 2026-04-17 phantom ($5170, IBKR
        # 80.2 vs actual 83.27 = 307 ticks, caught) but 2026-04-20 phantom ($3570,
        # IBKR 85.52 vs actual 87.31 = 179 ticks) slipped under the 250-tick cap.
        # #473: compared in the real frame (ibkr_close_real) so the gold basis no
        # longer registers as a spurious "wild" move.
        max_sane_move_ticks = max(tp_ticks, sl_ticks) * 4
        entry_to_ibkr_ticks = abs(ibkr_close_real - entry_price) / tick_size
        if entry_to_ibkr_ticks > max_sane_move_ticks:
            log.warning(
                "exit_price_ibkr_suspect: strategy_id=%d entry=%.4f ibkr_real=%.4f ibkr_raw=%.4f ticks_off=%.0f max=%d — using computed",
                strategy.id, entry_price, ibkr_close_real, ibkr_close, entry_to_ibkr_ticks, max_sane_move_ticks,
            )
            return computed_exit, "computed_ibkr_rejected"

        # Sanity check: computed exit should be within 50 ticks of the real-frame
        # close. If not, this was likely a session flatten or manual close — use
        # the real-frame close. V4.1.3: Widened from 20 to 50 — bracket fills are
        # exact but IBKR 1m bar close can drift 25+ ticks from fill price on
        # volatile instruments. #473: delta computed in the real frame.
        max_delta = 50 * tick_size
        delta = abs(computed_exit - ibkr_close_real)
        if delta > max_delta:
            log.info(
                "exit_price_sanity_failed: strategy_id=%d computed=%.4f ibkr_real=%.4f delta=%.4f max=%.4f — using ibkr",
                strategy.id, computed_exit, ibkr_close_real, delta, max_delta,
            )
            return ibkr_close_real, "ibkr"

        delta_ticks = delta / tick_size if tick_size > 0 else 0
        log.info(
            "exit_price_computed: strategy_id=%d entry=%.4f computed=%.4f ibkr_real=%.4f delta_ticks=%.1f type=%s",
            strategy.id, entry_price, computed_exit, ibkr_close_real, delta_ticks,
            "tp" if likely_tp else "sl",
        )
        return computed_exit, "computed"

    def _close_position(
        self, strategy: LiveStrategy, exit_price: float,
        exit_kind: str = _EXIT_KIND_FLATTEN,
    ) -> bool:
        """Durably close one open position and its matching strategy state.

        Returns ``True`` only after the position row and strategy P&L/flat state
        commit together and the committed rows are verified.  Callers must leave
        their runtime state retryable when this returns ``False``.

        #570 (M1): ``exit_kind`` is ``_EXIT_KIND_BRACKET`` only for a TP/SL bracket
        exit (``tp_sl_exit_detected`` / ``ct_tp_sl_exit_detected``); every other
        path (market flatten, reconcile, recovery, heartbeat) passes the default
        ``_EXIT_KIND_FLATTEN``. The stale-fill round-trip detector fires ONLY on a
        bracket exit — a market flatten can legitimately settle far from the
        bracket, so flagging it is alarm-fatigue noise. The default fails SAFE
        (a new/unclassified site cannot raise a spurious phantom alarm).

        Issue #473: the passed ``exit_price`` is the ``.v.0`` bar-close / bracket
        mark on almost every close path — only the CT-TP/SL path
        (``ct_tp_sl_exit_detected``) pre-resolves the real fill before calling here.
        For ``.v.0``-offset instruments (gold/metals) that mark sits ~25pt from the
        real traded-contract fill, so booking it against the real-frame
        ``avg_entry_price`` (#461) produced a mixed-frame phantom realized P&L
        (seat 243 booked -$2340 on a real +$470 gold round-trip via
        ``session_close_flattening`` on 2026-06-08). Resolve the real broker exit
        fill HERE so EVERY close path books a real-frame exit — the realized-leg
        sibling of #461's entry + unrealized fixes. Fail-safe: keeps the passed
        price when no real fill is matched (non-gold, Tradovate-only, or no fill
        in ``nt_executions`` yet), so it can only improve fidelity, never block a
        close.
        """
        from sqlalchemy import text

        # Read the open position first — the signed quantity is needed to resolve
        # the exit-fill side. Done in its own txn so the exit-fill lookup below is
        # NOT a nested get_db() inside the write transaction. The executor close
        # path is single-threaded async (no await between here and the write), so
        # there is no concurrent-close window; the write still re-guards on
        # ``closed_at IS NULL`` for defence in depth.
        with get_db() as db:
            pos = db.execute(
                text("""
                    SELECT id, quantity, avg_entry_price, opened_at, entry_v0_mark
                    FROM live_positions
                    WHERE live_strategy_id = :sid AND closed_at IS NULL
                    ORDER BY opened_at DESC LIMIT 1
                """),
                {"sid": strategy.id},
            ).fetchone()

        if not pos:
            log.warning("position_close_no_open_row: strategy_id=%d", strategy.id)
            return False

        entry_price = float(pos.avg_entry_price)
        quantity = pos.quantity  # Signed
        entry_v0_mark = getattr(pos, "entry_v0_mark", None)  # #570 (M3): .v.0 mark at entry

        # #473: prefer the broker's REAL traded-contract exit fill over the passed
        # .v.0 mark so the realized leg shares the entry's reference frame. Anchor
        # the lookup to this position's real entry-fill time (#577) so a fast
        # round-trip can still match its exit fill when the fill beat the DB row
        # write, while preserving the #473 prior-trip exclusion.
        exit_price, exit_source = self._resolve_exit_fill_price(
            strategy, exit_price, quantity,
            opened_at=getattr(pos, "opened_at", None),
            entry_price=entry_price,
        )
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            exit_price = 0.0
        if not math.isfinite(exit_price) or exit_price <= 0:
            log.error(
                "position_close_unresolved_exit_price: strategy_id=%d pos_id=%d "
                "passed_exit=%r resolved_source=%s — preserving retryable state",
                strategy.id, pos.id, exit_price, exit_source,
            )
            return False

        # #577: observe-only fabricated-flat diagnostic. If the exit price came from a
        # non-fill source ("passed") AND it landed ~equal to the entry (within half a
        # tick) on a non-zero-qty close, the real exit fill was very likely missing/late
        # in nt_executions and we just booked a phantom flat close (realized_pnl 0.0).
        # Greppable for the post-market audit. No DB write; never raises.
        # NOTE the #564 interaction: a fabricated exit==entry blinds the stale-fill
        # detector (|move|=0); once the real fill is booked the detector evaluates the
        # true move — do NOT change the detector here (#570 owns v2).
        try:
            _suspect_tick = float(getattr(strategy, "tick_size", 0) or 0)
            # Falsy tick_size must not silently disable the alarm (#577 review SFH
            # LOW-4): fall back to an exact-equality epsilon.
            _suspect_eps = _suspect_tick / 2.0 if _suspect_tick > 0 else 1e-9
            if (
                exit_source == "passed"
                and quantity != 0
                and abs(exit_price - entry_price) < _suspect_eps
            ):
                log.warning(
                    "🚨 exit_equals_entry_suspect: strategy_id=%d pos_id=%d entry=%.4f "
                    "exit_source=passed — booked flat close from a non-fill source; real "
                    "exit fill may be missing/late in nt_executions (#577). P&L 0.0 is SUSPECT.",
                    strategy.id, pos.id, entry_price,
                )
        except Exception as _diag_e:  # noqa: BLE001 — observe-only diagnostic must never break a close
            # Never-empty (#577 review SFH HIGH-2): this WARNING is the only signal
            # for the fabricated-flat class — a broken alarm must itself be loud,
            # or the system silently regresses to the pre-#577 dark state.
            log.warning(
                "exit_equals_entry_suspect_check_failed: strategy_id=%s error=%s (#577)",
                getattr(strategy, "id", None), str(_diag_e),
            )

        realized_pnl = (exit_price - entry_price) * quantity * strategy.point_value

        # #564: stale-fill round-trip guard (read-only here — the suspect MARK is a
        # separate best-effort UPDATE after the critical close below, so a missing
        # entry_suspect column can never brick a position close). If the realized
        # move dwarfs the strategy's own bracket distance the entry fill was almost
        # certainly a stale/frozen-feed price (the 2026-06-10 GC 15:01 phantom).
        _stale_mult = _DEFAULT_STALE_FILL_MOVE_MULT
        _abs_cap = _DEFAULT_STALE_FILL_ABS_MOVE_CAP_USD
        try:
            from src.config import get_settings
            _settings = get_settings()
            _stale_mult = float(_settings.ralph_stale_fill_move_mult)
            _abs_cap = float(_settings.ralph_stale_fill_abs_move_cap_usd)
        except Exception as _cfg_e:  # noqa: BLE001 — config read must never break a close
            log.warning(
                "stale_fill_config_read_failed: %s — using defaults mult=%.2f abs_cap=%.2f (#564/#570)",
                _cfg_e, _DEFAULT_STALE_FILL_MOVE_MULT, _DEFAULT_STALE_FILL_ABS_MOVE_CAP_USD,
            )
        # #570 (M1): the move-vs-bracket invariant only holds for a bracket TP/SL
        # exit; a market flatten can legitimately exceed the bracket, so the
        # detector is gated to bracket exits only. #570 (M3): the detector resolves
        # entry vs exit into one frame via entry_v0_mark + exit_source so gold's
        # ~25pt .v.0 basis is not a spurious move.
        is_suspect = exit_kind == _EXIT_KIND_BRACKET and _is_stale_fill_roundtrip(
            entry_price=entry_price,
            exit_price=exit_price,
            tp_ticks=int(strategy.parameters.get("tp_ticks", 0) or 0),
            sl_ticks=int(strategy.parameters.get("sl_ticks", 0) or 0),
            tick_size=strategy.tick_size,
            move_mult=_stale_mult,
            exit_source=exit_source,
            entry_v0_mark=entry_v0_mark,
            point_value=getattr(strategy, "point_value", 0.0),
            abs_move_cap_usd=_abs_cap,
        )

        # Calculate all persisted values before entering the transaction, but do
        # not publish them to the runtime object until the commit is verified.
        realized_pnl = round(realized_pnl, 2)
        next_daily_pnl = strategy.daily_pnl + realized_pnl
        next_total_pnl = strategy.total_pnl + realized_pnl
        try:
            with get_db() as db:
                position_result = db.execute(
                    text("""
                        UPDATE live_positions
                        SET closed_at = NOW(), realized_pnl = :rpnl,
                            current_price = :eprice, unrealized_pnl = 0
                        WHERE id = :id AND closed_at IS NULL
                    """),
                    {"id": pos.id, "rpnl": realized_pnl, "eprice": exit_price},
                )
                if getattr(position_result, "rowcount", 0) != 1:
                    raise RuntimeError("open position update affected zero rows")

                strategy_result = db.execute(
                    text("""
                        UPDATE live_strategies
                        SET current_position = 0, daily_pnl = :dpnl,
                            total_pnl = :tpnl, last_signal_time = :lst,
                            last_trade_date = :ltd, updated_at = NOW()
                        WHERE id = :id
                          AND daily_pnl = :old_dpnl
                          AND total_pnl = :old_tpnl
                    """),
                    {
                        "id": strategy.id,
                        "dpnl": next_daily_pnl,
                        "tpnl": next_total_pnl,
                        "old_dpnl": strategy.daily_pnl,
                        "old_tpnl": strategy.total_pnl,
                        "lst": getattr(strategy, "last_signal_time", None),
                        "ltd": getattr(strategy, "last_trade_date", None),
                    },
                )
                if getattr(strategy_result, "rowcount", 0) != 1:
                    raise RuntimeError("strategy state update affected zero rows")
        except Exception as close_error:  # context manager rolls the paired writes back
            log.error(
                "position_close_rolled_back: strategy_id=%d pos_id=%d error=%s "
                "— preserving retryable runtime state",
                strategy.id, pos.id, str(close_error), exc_info=True,
            )
            return False

        # A separate read occurs only after the write context has committed.  The
        # predicates verify the exact position and matching strategy values rather
        # than trusting a successful execute() call as a durable close receipt.
        try:
            with get_db() as db:
                verified = db.execute(
                    text("""
                        SELECT 1
                        FROM live_positions AS lp
                        JOIN live_strategies AS ls ON ls.id = lp.live_strategy_id
                        WHERE lp.id = :pos_id
                          AND lp.live_strategy_id = :strategy_id
                          AND lp.closed_at IS NOT NULL
                          AND lp.realized_pnl = :rpnl
                          AND lp.current_price = :eprice
                          AND lp.unrealized_pnl = 0
                          AND ls.current_position = 0
                          AND ls.daily_pnl = :dpnl
                          AND ls.total_pnl = :tpnl
                    """),
                    {
                        "pos_id": pos.id,
                        "strategy_id": strategy.id,
                        "rpnl": realized_pnl,
                        "eprice": exit_price,
                        "dpnl": next_daily_pnl,
                        "tpnl": next_total_pnl,
                    },
                ).fetchone()
        except Exception as verify_error:
            log.critical(
                "position_close_verification_error: strategy_id=%d pos_id=%d error=%s "
                "— attempting authoritative post-commit recovery",
                strategy.id, pos.id, str(verify_error), exc_info=True,
            )
            verified = None
        if verified is None:
            # A different durable close may have updated this strategy's P&L in
            # the short window after our commit.  Do not strand runtime as
            # non-flat when the exact position close is durable and the final
            # strategy row is still flat; publish that authoritative P&L.
            try:
                with get_db() as db:
                    superseded = db.execute(
                        text("""
                            SELECT ls.current_position, ls.daily_pnl, ls.total_pnl
                            FROM live_positions AS lp
                            JOIN live_strategies AS ls ON ls.id = lp.live_strategy_id
                            WHERE lp.id = :pos_id
                              AND lp.live_strategy_id = :strategy_id
                              AND lp.closed_at IS NOT NULL
                              AND lp.realized_pnl = :rpnl
                              AND lp.current_price = :eprice
                              AND lp.unrealized_pnl = 0
                              AND ls.current_position = 0
                        """),
                        {
                            "pos_id": pos.id,
                            "strategy_id": strategy.id,
                            "rpnl": realized_pnl,
                            "eprice": exit_price,
                        },
                    ).fetchone()
            except Exception as superseded_error:
                log.critical(
                    "position_close_verification_error: strategy_id=%d pos_id=%d "
                    "error=%s — durable state is unknown; runtime preserved for operator recovery",
                    strategy.id, pos.id, str(superseded_error), exc_info=True,
                )
                return False

            if superseded is None:
                log.critical(
                    "position_close_verification_failed: strategy_id=%d pos_id=%d "
                    "— committed close/state receipt did not match; runtime preserved",
                    strategy.id, pos.id,
                )
                return False

            mapping = getattr(superseded, "_mapping", {})
            settled_position = getattr(
                superseded, "current_position", mapping.get("current_position")
            )
            settled_daily = getattr(
                superseded, "daily_pnl", mapping.get("daily_pnl")
            )
            settled_total = getattr(
                superseded, "total_pnl", mapping.get("total_pnl")
            )
            try:
                settled_position = int(settled_position)
                settled_daily = float(settled_daily)
                settled_total = float(settled_total)
            except (TypeError, ValueError):
                settled_position = 1
            if (
                settled_position != 0
                or not math.isfinite(settled_daily)
                or not math.isfinite(settled_total)
            ):
                log.critical(
                    "position_close_verification_failed: strategy_id=%d pos_id=%d "
                    "— superseded receipt was not flat with finite P&L; runtime preserved",
                    strategy.id, pos.id,
                )
                return False
            next_daily_pnl = settled_daily
            next_total_pnl = settled_total
            log.warning(
                "position_close_receipt_superseded: strategy_id=%d pos_id=%d "
                "— later durable P&L update observed; publishing authoritative flat state",
                strategy.id, pos.id,
            )

        strategy.daily_pnl = next_daily_pnl
        strategy.total_pnl = next_total_pnl
        strategy.current_position = 0
        log.info(
            "position_closed: strategy_id=%d entry=%.2f exit=%.2f pnl=%.2f exit_source=%s",
            strategy.id, entry_price, exit_price, realized_pnl, exit_source,
        )

        # #1337: durable exit attribution, best-effort AFTER the critical close and
        # in its OWN txn + try/except (the #564 _mark_position_suspect precedent) so a
        # missing close_reason column — code deployed before the additive migration
        # migrate_2026-07-29_position_close_reason.sql — degrades to "attribution
        # skipped" and can NEVER block a position close. First-writer-wins inside the
        # helper preserves a specific naked_bracket_remediation stamp against this
        # generic exit_kind.
        self._stamp_position_close_reason(strategy, exit_kind, pos_id=pos.id)

        # Issue #975: a follower can partially fill a source-position exit after
        # the source has already closed. Check at T+5/T+15 through the tracked
        # divergence workflow, which owns its alert and guarded remediation paths.
        self._schedule_post_close_follower_check(strategy)

        # #564: loud alarm + best-effort suspect MARK, AFTER the critical close
        # (the early `return` on a 0-row UPDATE above means we only reach here on a
        # confirmed close). The alarm is a synchronous greppable WARNING — the
        # post-market audit + deploy-parity cron scrape the journal, so it surfaces
        # without an async Telegram call. The DB mark runs in its OWN txn +
        # try/except so a missing entry_suspect column (code deployed before the
        # additive migration) degrades to "alarm logged, mark skipped" and can
        # NEVER block a position close.
        if is_suspect:
            _bracket_dist = max(
                int(strategy.parameters.get("tp_ticks", 0) or 0),
                int(strategy.parameters.get("sl_ticks", 0) or 0),
            ) * strategy.tick_size
            # #570: log the FRAME-CONSISTENT move the detector actually used (not
            # the raw exit-entry delta, which can carry gold's .v.0 basis offset).
            _fc_move = _frame_consistent_move(
                entry_price, exit_price, exit_source, entry_v0_mark,
            )
            # #570 (Forge C): log RAW move next to fc_move so a borderline
            # frame-consistent under-report is visible in post-market review.
            _raw_move = abs(exit_price - entry_price)
            log.warning(
                "🚨 stale_fill_suspect: strategy_id=%d account=%s instrument=%s "
                "exit_kind=%s exit_source=%s entry=%.4f exit=%.4f fc_move=%.4f "
                "raw_move=%.4f bracket_dist=%.4f move_mult=%.2f abs_cap=%.2f "
                "pnl=%.2f — bracket round-trip move dwarfs the bracket (ratio or "
                "absolute cap); entry fill likely stale/frozen-feed (#564/#570). "
                "P&L flagged SUSPECT.",
                strategy.id, strategy.broker_account_name, strategy.instrument_id,
                exit_kind, exit_source, entry_price, exit_price, _fc_move,
                _raw_move, _bracket_dist, _stale_mult, _abs_cap, realized_pnl,
            )
            try:
                self._mark_position_suspect(strategy.id, pos.id)
            except Exception as mark_error:  # noqa: BLE001 — close is already durable
                log.warning(
                    "stale_fill_suspect_mark_failed: strategy_id=%d pos_id=%d error=%s "
                    "— alarm already logged (#564)",
                    strategy.id, pos.id, str(mark_error),
                )

        return True

    def _mark_position_suspect(self, strategy_id: int, pos_id: int) -> None:
        """#564: best-effort suspect MARK on a closed position. Its own txn +
        try/except so a missing ``entry_suspect`` column (code deployed before the
        additive migration) degrades to "alarm logged, mark skipped" and can NEVER
        block a position close. Called only after a confirmed close + a fired
        ``🚨 stale_fill_suspect`` alarm."""
        from sqlalchemy import text

        try:
            with get_db() as db:
                db.execute(
                    text("UPDATE live_positions SET entry_suspect = TRUE WHERE id = :id"),
                    {"id": pos_id},
                )
        except Exception as _mark_e:  # noqa: BLE001 — marking must never break a close
            log.warning(
                "stale_fill_suspect_mark_failed: strategy_id=%d pos_id=%d error=%s "
                "(entry_suspect column missing pre-migration?) — alarm already logged (#564)",
                strategy_id, pos_id, str(_mark_e),
            )

    async def _warmup_position_state(self) -> None:
        """Replay today's signal history to determine simulated position state.

        V4.1.7: On mid-session restart, the executor starts flat (NinjaTrader
        has no positions). But the backtester would have entered positions based
        on earlier signals. This method replays the signal history to determine
        what position each strategy SHOULD be in, preventing opposite-direction
        entries that cause direction mismatches.

        Does NOT place orders — only sets warmup_position/warmup_entry_price.
        """
        today_et = datetime.now(ET).date()
        # Only warmup during trading hours (not overnight restarts)
        now_et = datetime.now(ET)
        session_start_hour = 9
        session_start_min = 30
        if now_et.hour < session_start_hour or (
            now_et.hour == session_start_hour and now_et.minute < session_start_min
        ):
            log.info("warmup_skipped: before session start")
            return

        warmed_up = 0
        for strategy in self.strategies:
            # Only warmup flat strategies in active sessions
            if strategy.current_position != 0:
                continue
            if strategy.session and not strategy.session.can_enter():
                continue
            if not self.md_feed.is_ready(strategy.instrument_id):
                continue

            module = self._get_strategy_module(strategy.strategy_type_id)
            if module is None:
                continue

            # Fetch bars (same logic as generate_signal)
            base_tf = strategy.parameters.get("base_timeframe", "1m")
            tf_minutes = _TF_MINUTES
            tf_mult = tf_minutes.get(base_tf, 1)
            bar_limit = _signal_window_bar_limit(base_tf)

            if hasattr(module, "required_timeframes") and len(module.required_timeframes) > 1:
                htf_minutes = max(
                    tf_minutes.get(tf, 1)
                    for tf in module.required_timeframes if tf != "1m"
                )
                htf_ema_period = int(strategy.parameters.get("htf_ema_period", 20))
                htf_bars_needed = htf_ema_period * 3 * htf_minutes
                bar_limit = max(bar_limit, htf_bars_needed)

            df = self.md_feed.get_bars(strategy.instrument_id, limit=bar_limit)
            if df.empty or len(df) < 50:
                continue

            # Build data for signal generation (same as generate_signal)
            is_mtf = hasattr(module, "required_timeframes") and len(module.required_timeframes) > 1
            data = df

            if is_mtf:
                data = {"1m": df}
                for tf in module.required_timeframes:
                    if tf == "1m":
                        continue
                    offset = self._TF_TO_OFFSET.get(tf)
                    if offset:
                        resampled = _resample_live_bars_with_coverage(df, offset, tf)
                        # #578: warmup replay must not see partial buckets
                        # either, or it can fabricate a phantom warmup
                        # position from a transient partial-bar signal.
                        resampled = _drop_incomplete_trailing_bucket(
                            resampled, df.index, tf_minutes.get(tf, 1)
                        )
                        if not resampled.empty:
                            data[tf] = resampled
                        else:
                            # A required HTF frame rejected by coverage must
                            # not silently degrade warmup replay into the
                            # strategy's no-HTF fallback.  That could create a
                            # phantom replay position and suppress a valid
                            # opposite-direction live entry.
                            log.warning(
                                "warmup_mtf_htf_frame_empty_skipping_replay: "
                                "strategy_id=%d instrument=%s timeframe=%s "
                                "input_bars=%d",
                                strategy.id,
                                strategy.instrument_id,
                                tf,
                                len(df),
                            )
                            data = None
                            break
                if data is None:
                    continue
            elif base_tf != "1m":
                offset = self._TF_TO_OFFSET.get(base_tf)
                if offset:
                    data = _resample_live_bars_with_coverage(df, offset, base_tf)
                    # #578: see generate_signal — completed buckets only.
                    data = _drop_incomplete_trailing_bucket(data, df.index, tf_mult)
                    if data.empty or len(data) < 50:
                        continue

            # Generate signals for all bars
            try:
                signals = module.generate_signals(data, strategy.parameters)
            except Exception as e:
                # #586 item 4: warmup replay must never crash the executor, but
                # a SILENT swallow here degrades the seat to "no warmup position"
                # — which can re-introduce the opposite-direction entry this
                # method exists to prevent. Log loudly (warning lands at the
                # executor's INFO level) so a broken replay path is debuggable
                # instead of vanishing.
                log.warning(
                    "warmup_signal_generation_failed: strategy_id=%d instrument=%s err=%s",
                    strategy.id, strategy.instrument_id, str(e),
                )
                continue

            if signals.empty:
                continue

            # Get today's session start in UTC (tz-naive to match IBKR bar index)
            session_start_utc = _ensure_tz_naive_utc(pd.Timestamp(
                datetime(today_et.year, today_et.month, today_et.day,
                         session_start_hour, session_start_min, tzinfo=ET)
            ))

            # Defensive: normalize indices to tz-naive UTC regardless of source
            if hasattr(signals.index, 'tz') and signals.index.tz is not None:
                signals.index = signals.index.tz_convert("UTC").tz_localize(None)
            if hasattr(df.index, 'tz') and df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)

            # Filter signals to today's session only
            today_signals = signals[signals.index >= session_start_utc]
            today_bars = df[df.index >= session_start_utc]

            if today_signals.empty or today_bars.empty:
                continue

            # Replay position state
            tp_ticks = int(strategy.parameters.get("tp_ticks", 0))
            sl_ticks = int(strategy.parameters.get("sl_ticks", 0))
            tick_size = strategy.tick_size
            tp_dist = tp_ticks * tick_size
            sl_dist = sl_ticks * tick_size

            position = 0  # 0=flat, 1=long, -1=short
            entry_price = 0.0

            # Walk through today's 1m bars to replay position state
            for bar_idx in range(len(today_bars) - 1):  # Skip last bar (current)
                bar_time = today_bars.index[bar_idx]
                high = float(today_bars.iloc[bar_idx]["High"])
                low = float(today_bars.iloc[bar_idx]["Low"])
                close = float(today_bars.iloc[bar_idx]["Close"])

                if position != 0 and entry_price > 0:
                    # Check for exit (TP/SL)
                    if position == 1:
                        if tp_dist > 0 and high >= entry_price + tp_dist:
                            position = 0
                            entry_price = 0.0
                        elif sl_dist > 0 and low <= entry_price - sl_dist:
                            position = 0
                            entry_price = 0.0
                    elif position == -1:
                        if tp_dist > 0 and low <= entry_price - tp_dist:
                            position = 0
                            entry_price = 0.0
                        elif sl_dist > 0 and high >= entry_price + sl_dist:
                            position = 0
                            entry_price = 0.0

                if position == 0:
                    # Check for entry signal on this bar
                    if bar_time in today_signals.index:
                        sig_row = today_signals.loc[bar_time]
                        if isinstance(sig_row, pd.DataFrame):
                            sig_row = sig_row.iloc[0]
                        if sig_row.get("entry_long", False):
                            position = 1
                            # Entry on next bar's open (matching backtester)
                            next_open = float(today_bars.iloc[bar_idx + 1]["Open"])
                            entry_price = next_open
                        elif sig_row.get("entry_short", False):
                            position = -1
                            next_open = float(today_bars.iloc[bar_idx + 1]["Open"])
                            entry_price = next_open

            if position != 0:
                strategy.warmup_position = position
                strategy.warmup_entry_price = entry_price
                warmed_up += 1
                log.info(
                    "warmup_simulated_position: strategy_id=%d instrument=%s "
                    "position=%s entry_price=%.4f",
                    strategy.id, strategy.instrument_id,
                    "Long" if position == 1 else "Short", entry_price,
                )

        log.info("warmup_complete: strategies_with_simulated_positions=%d", warmed_up)

    def _active_canary_lease(
        self, account: str, symbol_root: str,
    ) -> Optional[dict]:
        """Return the copy-path canary's ownership lease for this exact seat (#1538).

        The scheduled canary (#1268) intentionally opens a synthetic position on a
        sim master. To this reconciler that is indistinguishable from an orphan,
        so on 2026-08-10 it flattened a canary GC hold 53s in — mirroring the
        close onto a funded follower — and paged a mismatch against strategy 913,
        a seat that had not traded. `copy_path_canary_leases` is the shared
        ownership protocol the two components lacked.

        EVERY uncertain path returns None, which restores the pre-#1538 orphan
        behaviour exactly:

          * no row, a released row, or an expired row — nothing to defer to;
          * a different account or a different symbol root — a lease is never
            wildcard and never account-wide;
          * a malformed row (wrong types, blank run_id, missing expiry);
          * ANY database error, including the table not existing on a box where
            the migration has not been applied yet.

        Expiry is evaluated against the DATABASE clock (`NOW()` selected
        alongside the row), not this process's clock, so a skewed executor host
        can neither extend nor curtail a lease.
        """
        if not account or not symbol_root:
            return None
        from sqlalchemy import text

        try:
            with get_db() as db:
                row = db.execute(text("""
                    SELECT run_id, account, symbol_root, expires_at, NOW() AS db_now
                      FROM copy_path_canary_leases
                     WHERE account = :account
                       AND symbol_root = :symbol
                       AND released_at IS NULL
                     ORDER BY expires_at DESC
                     LIMIT 1
                """), {"account": account, "symbol": symbol_root.upper()}).fetchone()
        except Exception as e:
            log.warning(
                "canary_lease_lookup_failed: account=%s symbol=%s error=%s "
                "— treating as UNLEASED (orphan handling proceeds)",
                account, symbol_root, str(e),
            )
            return None

        if row is None:
            return None
        mapping = getattr(row, "_mapping", None)
        if mapping is None:
            return None
        run_id = mapping.get("run_id")
        lease_account = mapping.get("account")
        lease_symbol = mapping.get("symbol_root")
        expires_at = mapping.get("expires_at")
        db_now = mapping.get("db_now")
        if (
            not isinstance(run_id, str) or not run_id
            or not isinstance(expires_at, datetime) or not isinstance(db_now, datetime)
            # Re-assert the key in Python. The WHERE clause already filtered, but
            # a lease is an authorization to skip flattening a real money-path
            # position — it gets checked on both sides of the wire.
            or lease_account != account
            or not isinstance(lease_symbol, str)
            or lease_symbol.upper() != symbol_root.upper()
        ):
            log.warning(
                "canary_lease_malformed: account=%s symbol=%s row=%r "
                "— treating as UNLEASED (orphan handling proceeds)",
                account, symbol_root, dict(mapping),
            )
            return None
        if expires_at <= db_now:
            log.info(
                "canary_lease_expired: account=%s symbol=%s run_id=%s expired_at=%s "
                "— orphan handling proceeds",
                account, symbol_root, run_id, expires_at.isoformat(),
            )
            return None
        return {"run_id": run_id, "expires_at": expires_at}

    async def _reconcile_positions(self) -> None:
        """Reconcile DB position state with actual NinjaTrader positions.

        Runs at startup and after hot-reload. For each strategy, compares the
        DB's current_position with what CrossTrade reports. Resolves mismatches
        by trusting NinjaTrader as the source of truth.
        """
        def mark_parent_partial() -> None:
            """Finish only the enclosing reconciliation timing frame as partial."""
            try:
                timing = getattr(self, "_loop_timing", None)
                if timing is not None and timing.active_name == "reconciliation":
                    self._timing_finish("partial")
            except Exception as exc:
                log.debug("reconciliation_partial_timing_failed: error=%s", type(exc).__name__)

        if self.broker != "crosstrade":
            return
        if not getattr(self, "running", True):
            log.info("position_reconciliation_shutdown_interrupted: phase=before_start")
            mark_parent_partial()
            return

        from sqlalchemy import text

        # A flat runtime state may hide an open ledger row after a restart-time
        # phantom close.  Read every potentially affected strategy in one bounded
        # query; never issue a per-strategy ledger probe in this safety sweep.
        flat_strategy_ids = [s.id for s in self.strategies if s.current_position == 0]
        open_ledger_rows: dict[int, list[object]] = {}
        ledger_probe_failed = False
        if flat_strategy_ids:
            try:
                with get_db() as db:
                    rows = db.execute(
                        text("""
                            SELECT id, live_strategy_id, quantity
                            FROM live_positions
                            WHERE closed_at IS NULL
                              AND live_strategy_id = ANY(:strategy_ids)
                            ORDER BY live_strategy_id, opened_at DESC
                        """),
                        {"strategy_ids": flat_strategy_ids},
                    ).fetchall()
                for row in rows:
                    sid = getattr(row, "live_strategy_id", None)
                    if sid is None:
                        mapping = getattr(row, "_mapping", {})
                        sid = mapping.get("live_strategy_id")
                    if sid is not None:
                        open_ledger_rows.setdefault(int(sid), []).append(row)
            except Exception as ledger_error:
                log.critical(
                    "reconcile_open_ledger_query_failed: strategy_ids=%s error=%s "
                    "— refusing equality-based flat confirmation for this cycle",
                    flat_strategy_ids, str(ledger_error), exc_info=True,
                )
                ledger_probe_failed = True

        for strategy in self.strategies:
            if not getattr(self, "running", True):
                log.info("position_reconciliation_shutdown_interrupted: phase=before_next_strategy")
                mark_parent_partial()
                return
            instrument = strategy.live_instrument_id or strategy.instrument_id
            base_symbol = instrument.replace(".v.0", "")

            timing = getattr(self, "_loop_timing", None)
            try:
                timing_source_read = bool(timing and timing.is_active("reconciliation"))
            except Exception:
                timing_source_read = False
            timing_source_read = (
                self._timing_start("reconciliation.source_position_read", context=strategy.id)
                if timing_source_read
                else False
            )
            timing_outcome = "success"
            try:
                # #832 (H1): raise_on_degraded so a malformed/empty body raises
                # (→ warn + continue, position preserved) rather than reading as
                # flat and driving the db_pos!=0 / nt_pos==0 phantom-close branch
                # below on a degraded read. Fail-closed.
                ct_positions = await self.ct_trader.get_positions(
                    strategy.broker_account_name, raise_on_degraded=True,
                )
                if not getattr(self, "running", True):
                    timing_outcome = "partial"
                    log.info(
                        "position_reconciliation_shutdown_interrupted: "
                        "phase=after_position_read strategy_id=%d",
                        strategy.id,
                    )
                    return
            except asyncio.CancelledError:
                timing_outcome = "cancelled"
                raise
            except Exception as e:
                timing_outcome = "error"
                log.warning("reconcile_error: strategy_id=%d error=%s", strategy.id, str(e))
                continue
            finally:
                if timing_source_read:
                    self._timing_finish(timing_outcome)
                if timing_outcome == "partial":
                    mark_parent_partial()

            # Find matching position on NinjaTrader
            nt_pos = 0
            nt_price = 0.0
            for pos in ct_positions:
                pos_inst = pos.instrument.replace(" ", "").split(" ")[0]
                if pos_inst.startswith(base_symbol) or base_symbol.startswith(pos_inst):
                    nt_pos = pos.net_pos
                    nt_price = pos.avg_price
                    break

            db_pos = strategy.current_position
            restored_from_ledger = False
            if db_pos == 0 and strategy.id in open_ledger_rows:
                ledger_rows = open_ledger_rows[strategy.id]
                if len(ledger_rows) != 1:
                    log.critical(
                        "reconcile_ambiguous_open_ledger: strategy_id=%d open_rows=%d "
                        "nt_pos=%d — refusing to guess or flatten",
                        strategy.id, len(ledger_rows), nt_pos,
                    )
                    asyncio.ensure_future(
                        self._notify_reconcile_mismatch(strategy, instrument, db_pos, nt_pos)
                    )
                    continue
                ledger_row = ledger_rows[0]
                ledger_qty = getattr(ledger_row, "quantity", None)
                if ledger_qty is None:
                    ledger_qty = getattr(ledger_row, "_mapping", {}).get("quantity")
                try:
                    ledger_qty = int(ledger_qty)
                except (TypeError, ValueError):
                    ledger_qty = 0
                if ledger_qty == 0:
                    log.critical(
                        "reconcile_invalid_open_ledger_quantity: strategy_id=%d "
                        "quantity=%r — refusing equality-based flat confirmation",
                        strategy.id, ledger_qty,
                    )
                    asyncio.ensure_future(
                        self._notify_reconcile_mismatch(strategy, instrument, db_pos, nt_pos)
                    )
                    continue
                strategy.current_position = ledger_qty
                db_pos = ledger_qty
                restored_from_ledger = True
                log.warning(
                    "reconcile_runtime_state_restored_from_open_ledger: strategy_id=%d "
                    "quantity=%d nt_pos=%d",
                    strategy.id, ledger_qty, nt_pos,
                )

            if db_pos == nt_pos:
                if db_pos == 0 and ledger_probe_failed:
                    log.warning(
                        "reconcile_flat_equality_deferred: strategy_id=%d "
                        "— open-ledger probe failed; retrying next cycle",
                        strategy.id,
                    )
                    continue
                # A stale flat strategy row has just been repaired from the ledger;
                # persist that repair before taking the equality fast path.
                if restored_from_ledger:
                    try:
                        self._save_strategy_state(strategy)
                    except Exception as save_error:
                        log.critical(
                            "reconcile_ledger_state_restore_save_failed: strategy_id=%d "
                            "error=%s — runtime remains non-flat for retry",
                            strategy.id, str(save_error), exc_info=True,
                        )
                        continue
                # Positions in sync — clear any pending mismatch alert dedup state
                self._last_mismatch_alert_sent.pop(strategy.id, None)
                continue  # In sync

            log.warning(
                "reconcile_mismatch: strategy_id=%d account=%s db_pos=%d nt_pos=%d nt_price=%.2f",
                strategy.id, strategy.broker_account_name, db_pos, nt_pos, nt_price,
            )

            # #1538: the copy-path canary (#1268) holds an intentional synthetic
            # position that looks exactly like an orphan from here. Defer ONLY on
            # the orphan direction (db flat, broker open) and ONLY for an exact,
            # unreleased, unexpired lease on this account + symbol root; every
            # other state fails closed through _active_canary_lease(). Deferring
            # also suppresses the page, because attributing a canary hold to this
            # strategy is what made the 2026-08-10 alert misleading — it named
            # strategy 913 for a trade 913 never placed.
            if db_pos == 0 and nt_pos != 0:
                canary_lease = self._active_canary_lease(
                    strategy.broker_account_name, base_symbol,
                )
                if canary_lease is not None:
                    log.warning(
                        "reconcile_canary_lease_deferred: strategy_id=%d account=%s "
                        "symbol=%s nt_pos=%d canary_run_id=%s lease_expires_at=%s "
                        "— intentional copy-path-canary hold, NOT an orphan; "
                        "flatten and mismatch page both deferred until the lease "
                        "is released or expires",
                        strategy.id, strategy.broker_account_name, base_symbol,
                        nt_pos, canary_lease["run_id"],
                        canary_lease["expires_at"].isoformat(),
                    )
                    continue
            # Issue #783: the dominant false positive is the benign DB-close lag —
            # a fast exit fill leaves the broker flat (nt_pos==0) while the DB
            # current_position hasn't been closed yet. PAGE-suppress (keep the
            # audit row + warning log + the reconcile-close below) for THAT one
            # case when a recent broker fill explains it. The dangerous orphan
            # direction (db==0, nt!=0) and a genuine two-position disagreement
            # always page; so does a broker-flat/DB-open state with NO recent
            # fill (a genuinely unexpected close).
            benign_db_lag = (
                db_pos != 0
                and nt_pos == 0
                and self._had_recent_broker_fill(strategy.broker_account_name, base_symbol, db_pos)
            )
            # V4.1.18 (issue #102): Alert on any position mismatch, deduped per strategy.
            if benign_db_lag:
                log.info(
                    "reconcile_mismatch_suppressed_db_lag: strategy_id=%d db_pos=%d nt_pos=0 "
                    "— recent broker fill, benign exit lag (#783)",
                    strategy.id, db_pos,
                )
                # Keep the audit row, drop the page; do NOT bump the dedup timer
                # so a later genuine mismatch can still alert promptly.
                asyncio.ensure_future(
                    self._notify_reconcile_mismatch(
                        strategy, instrument, db_pos, nt_pos, suppress_telegram=True
                    )
                )
            else:
                _now_t = _time_mod.monotonic()
                if _now_t - self._last_mismatch_alert_sent.get(strategy.id, 0.0) > 300:
                    self._last_mismatch_alert_sent[strategy.id] = _now_t
                    asyncio.ensure_future(
                        self._notify_reconcile_mismatch(strategy, instrument, db_pos, nt_pos)
                    )

            if db_pos != 0 and nt_pos == 0:
                # DB thinks we have a position but NinjaTrader appears flat.
                # V4.1.19: Confirm with a second CT query before writing a phantom close.
                # get_positions() no longer swallows exceptions — a transient API failure
                # used to silently return [] here, causing the reconcile to zero the
                # position and write a phantom close (issue #100).
                log.warning(
                    "reconcile_db_pos_not_on_ct: strategy_id=%d db_pos=%d — confirming before close",
                    strategy.id, db_pos,
                )
                await asyncio.sleep(0.5)
                if not getattr(self, "running", True):
                    log.info(
                        "position_reconciliation_shutdown_interrupted: "
                        "phase=before_flat_reconfirm strategy_id=%d",
                        strategy.id,
                    )
                    mark_parent_partial()
                    return
                timing_source_reconfirm = (
                    self._timing_start("reconciliation.source_position_reconfirm", context=strategy.id)
                    if timing_source_read
                    else False
                )
                timing_outcome = "success"
                try:
                    # #832 (H1): degraded confirm read must preserve the position,
                    # not fall through to the phantom close. raise_on_degraded so
                    # a malformed body hits the except (position preserved) rather
                    # than normalizing to [] and confirming a false flat.
                    ct_reconfirm = await self.ct_trader.get_positions(
                        strategy.broker_account_name, raise_on_degraded=True,
                    )
                    if not getattr(self, "running", True):
                        timing_outcome = "partial"
                        log.info(
                            "position_reconciliation_shutdown_interrupted: "
                            "phase=after_flat_reconfirm strategy_id=%d",
                            strategy.id,
                        )
                        return
                except asyncio.CancelledError:
                    timing_outcome = "cancelled"
                    raise
                except Exception as _e:
                    timing_outcome = "error"
                    log.warning(
                        "reconcile_confirm_failed: strategy_id=%d error=%s — preserving position",
                        strategy.id, str(_e),
                    )
                    continue
                finally:
                    if timing_source_reconfirm:
                        self._timing_finish(timing_outcome)
                    if timing_outcome == "partial":
                        mark_parent_partial()
                reconfirm_nt_pos = 0
                for _pos in ct_reconfirm:
                    _pos_inst = _pos.instrument.replace(" ", "").split(" ")[0]
                    if _pos_inst.startswith(base_symbol) or base_symbol.startswith(_pos_inst):
                        reconfirm_nt_pos = _pos.net_pos
                        break
                if reconfirm_nt_pos != 0:
                    # Position reappeared — first query was a transient CT lag.
                    log.info(
                        "reconcile_flat_retracted: strategy_id=%d nt_pos=%d — CT lag, position preserved",
                        strategy.id, reconfirm_nt_pos,
                    )
                    if reconfirm_nt_pos != db_pos:
                        strategy.current_position = reconfirm_nt_pos
                        self._save_strategy_state(strategy)
                    continue
                # Both queries confirmed flat — close the DB position.
                log.info(
                    "reconcile_closing_db_position: strategy_id=%d db_pos=%d (confirmed flat on 2 queries)",
                    strategy.id, db_pos,
                )
                bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
                # With no bar fallback, _close_position may still close from a
                # uniquely matched broker exit fill.  It alone publishes flat
                # runtime state after the paired DB commit is verified.
                if not self._close_position(strategy, exit_price, _EXIT_KIND_FLATTEN):
                    log.error(
                        "reconcile_close_not_durable: strategy_id=%d db_pos=%d "
                        "exit_price=%.4f — preserving retryable non-flat state",
                        strategy.id, db_pos, exit_price,
                    )

            elif db_pos == 0 and nt_pos != 0:
                # NinjaTrader has a position but DB thinks we're flat
                # This is an orphan position — flatten it on NinjaTrader
                # #906 (P2): same account-wide cross-close guard as the post-session
                # flatten — an orphan flatten of (account, instrument) would also
                # cross-close a sibling seat's live position when ≥2 seats share the
                # account+instrument. Doctrine forbids that config; PAGE + skip the
                # ambiguous flatten rather than cross-close a sibling.
                if self._flatten_cross_close_risk(strategy.broker_account_name, instrument):
                    log.critical(
                        "reconcile_orphan_flatten_cross_close_blocked: strategy_id=%d account=%s "
                        "instrument=%s nt_pos=%d — ≥2 seats share this account+instrument; refusing "
                        "account-wide orphan flatten (would cross-close a sibling).",
                        strategy.id, strategy.broker_account_name, instrument, nt_pos,
                    )
                    try:
                        await self._notify_flatten_cross_close_blocked(
                            strategy, instrument, "reconcile_orphan",
                        )
                    except Exception as _e:  # noqa: BLE001 — paging must never break the sweep
                        log.warning("reconcile_orphan_flatten_cross_close_page_failed: %s", str(_e))
                    continue
                log.warning(
                    "reconcile_flattening_orphan: strategy_id=%d account=%s nt_pos=%d",
                    strategy.id, strategy.broker_account_name, nt_pos,
                )
                try:
                    await self.ct_trader.flatten_position(strategy.broker_account_name, instrument)
                except Exception as e:
                    log.error("reconcile_flatten_failed: %s", str(e))
                self._schedule_follower_reconcile_after_master_flatten(
                    strategy, instrument, "reconcile_orphan",
                )

            elif db_pos != 0 and nt_pos != 0 and db_pos != nt_pos:
                # Both have positions but they disagree — trust NinjaTrader
                log.warning(
                    "reconcile_position_mismatch: strategy_id=%d db=%d nt=%d — trusting NinjaTrader",
                    strategy.id, db_pos, nt_pos,
                )
                strategy.current_position = nt_pos
                self._save_strategy_state(strategy)

        # V4.1.28 (issue #102): periodic follower divergence sweep. Reuses
        # this 300s reconcile cadence rather than starting a separate timer.
        # _check_follower_divergence skips strategies without followers, so
        # the additional CT calls only fire for the (currently 6) prop-firm
        # accounts. Errors are caught inside the helper.
        #
        # V4.1.41 / issue #252 M1: route through
        # `_check_and_track_follower_divergences` so transitions-to-clear
        # ack the dedup row and the next unrelated divergence on the same
        # (strategy, follower) inside the 30-min window is not silently
        # suppressed.
        timing = getattr(self, "_loop_timing", None)
        try:
            timing_follower_sweep = bool(timing and timing.is_active("reconciliation"))
        except Exception:
            timing_follower_sweep = False
        timing_follower_sweep = (
            self._timing_start("reconciliation.follower_sweep")
            if timing_follower_sweep
            else False
        )
        timing_outcome = "success"
        try:
            for strategy in self.strategies:
                if not getattr(self, "running", True):
                    timing_outcome = "partial"
                    log.info("position_reconciliation_shutdown_interrupted: phase=before_follower_strategy")
                    return
                if not strategy.follower_accounts:
                    continue
                try:
                    self._timing_reconcile_follower_task = asyncio.current_task()
                    await self._check_and_track_follower_divergences(strategy)
                except asyncio.CancelledError:
                    timing_outcome = "cancelled"
                    raise
                except Exception as e:
                    timing_outcome = "partial"
                    log.warning(
                        "follower_reconcile_error: strategy_id=%d error=%s",
                        strategy.id, str(e),
                    )
                finally:
                    self._timing_reconcile_follower_task = None
        finally:
            if timing_follower_sweep:
                self._timing_finish(timing_outcome)
            if timing_outcome == "partial":
                mark_parent_partial()

        log.info("position_reconciliation_complete")

    async def _graceful_shutdown(self, sig: signal.Signals) -> None:
        """Handle SIGTERM/SIGINT for clean IBKR disconnection.

        V4.1.35 (issue #203): If the SIGTERM was sent by the watchdog
        (self._watchdog_initiated_kill = True), the process MUST exit with
        a non-zero status so systemd's `Restart=on-failure` triggers.
        Without this, V4.1.8's clean shutdown path would let the executor
        exit 0 even when killed by the watchdog — systemd would treat that
        as an operator-requested stop and never restart, leaving a zombie
        window (10h observed 2026-05-08 02:18 → 12:51 UTC).
        """
        log.info(
            "graceful_shutdown_received: signal=%s watchdog_initiated=%s",
            sig.name, self._watchdog_initiated_kill,
        )
        self.running = False
        try:
            await asyncio.wait_for(self.stop(), timeout=10.0)
        except asyncio.TimeoutError:
            log.warning("graceful_shutdown_timeout: stop() took >10s")
        except Exception as e:
            log.error("graceful_shutdown_error: %s", e)

        # V4.1.35 (issue #203): exit non-zero on watchdog-initiated kill so
        # systemd's `Restart=on-failure` fires. Operator-initiated SIGTERM
        # (systemctl stop) leaves the flag False → exit 0 (no auto-restart
        # loop on intentional stops).
        if self._watchdog_initiated_kill:
            log.error(
                "graceful_shutdown_exit_nonzero: watchdog-initiated SIGTERM — "
                "exiting status=1 to trigger systemd Restart=on-failure"
            )
            # os._exit bypasses asyncio cleanup that may already be torn down
            # and guarantees the exit status — sys.exit() raises SystemExit
            # which the asyncio loop may swallow inside a Task.
            os._exit(1)

    async def _probe_alert_dedup_table(self) -> None:
        """V4.1.41 / issue #252 M3: startup probe for the `alert_dedup` table.

        The dedup helper at `engine/src/live/_alert_dedup.py` fails OPEN if
        the table is missing — better duplicate than drop, the alert IS the
        recovery signal. But fail-OPEN means a missed migration silently
        degrades to permanent spam (the very thing #224 / V4.1.38 fixed).
        There is no loud signal during the deploy gap.

        This probe runs once at executor startup and emits:
          - log.error("MIGRATION_MISSING_alert_dedup") — NOT warning, because
            the operator needs the migration applied loudly. Logged at error
            so it pops in `journalctl -u ralph-live -p err`.
          - one-shot Telegram if creds are present (creds-check FIRST per
            #231 M2 doctrine — we do NOT mutate alert_dedup state here even
            though that's the table we're probing; the probe is a pure SELECT).

        Probe SQL is intentionally cheap: `SELECT 1 FROM alert_dedup LIMIT 1`.
        Any SQLAlchemy/Postgres exception that names the table as missing is
        treated as "migration not applied". Other failures (transient network,
        auth) are logged and treated as a probe inconclusive — we do NOT
        page Telegram in that case to avoid false alarms on flaky DB
        connectivity. The dedup helper's own fail-OPEN logging already
        surfaces transport errors on every alert attempt.
        """
        from sqlalchemy import text
        from sqlalchemy import exc as sqlalchemy_exc
        try:
            from src.database.connection import get_async_db
        except (ImportError, AttributeError) as e:  # pragma: no cover — defensive
            log.warning(
                "alert_dedup_probe_import_failed: error=%s — skipping migration probe",
                str(e),
            )
            return

        sql = text("SELECT 1 FROM alert_dedup LIMIT 1")

        try:
            async with get_async_db() as db:
                await db.execute(sql)
            log.info("alert_dedup_probe_ok: alert_dedup table exists")
            return
        except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
            # Narrow except per PR #230 review CRITICAL #1 — mirrors the
            # exception posture in `_alert_dedup.should_fire` and
            # `_alert_dedup.acknowledge`. Programming errors (NameError,
            # TypeError, AttributeError) propagate so dev sees them;
            # transport/DB errors are inspected for the missing-table
            # signal below.
            #
            # Distinguish "table missing" (migration gap) from transient
            # transport errors. ProgrammingError with 'UndefinedTableError'
            # / 'relation "alert_dedup" does not exist' is the migration
            # gap. Anything else gets a warning-level log and no Telegram.
            err_str = str(e).lower()
            is_missing_table = (
                'relation "alert_dedup" does not exist' in err_str
                or "undefinedtable" in err_str
                or "no such table" in err_str
            )
            if not is_missing_table:
                log.warning(
                    "alert_dedup_probe_inconclusive: error=%s — "
                    "migration status unknown, dedup helper will fail-OPEN",
                    str(e),
                )
                return

            # Migration gap — loud signal.
            log.error(
                "MIGRATION_MISSING_alert_dedup: alert_dedup table not found. "
                "Apply scripts/migrate_v4-1-38_alert_dedup.sql before relying "
                "on Telegram alert dedup. Helper will fail-OPEN until then "
                "(every orphan_quarantine / follower_divergence / "
                "bar_export_short_rollup alert will re-fire on its window "
                "instead of being deduped)."
            )

            # One-shot Telegram if creds present. Creds-check FIRST per
            # #231 M2 doctrine — even though the alert_dedup table is the
            # subject here (not a dedup row we'd mutate), we still respect
            # the "no silent state changes when creds missing" rule.
            try:
                from src.config import get_settings
                settings = get_settings()
                token = getattr(settings, "telegram_bot_token", None)
                chat_id = getattr(settings, "telegram_chat_id", None)
            except (ImportError, AttributeError) as cfg_e:  # pragma: no cover — defensive
                # Narrow except — `from src.config import get_settings`
                # can fail with ImportError under test stubbing or a
                # genuine broken install; pydantic-settings validation
                # surfaces as ValidationError which is its own type but
                # is structurally an AttributeError-shaped failure for
                # our purposes here. Anything wider would mask programming
                # errors.
                log.warning(
                    "alert_dedup_probe_creds_check_failed: %s", str(cfg_e)
                )
                record_fire(
                    "alert_dedup_migration_missing", "-", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
                )
                return
            if not token or not chat_id:
                record_fire(
                    "alert_dedup_migration_missing", "-", severity=SEVERITY_CRITICAL, delivery_action=ACTION_DROP, delivered=False,
                )
                return

            msg = (
                "\U0001f6a8 <b>Ralph MIGRATION MISSING: alert_dedup</b>\n\n"
                "The <code>alert_dedup</code> table is not present in the "
                "Postgres database. The dedup helper is failing OPEN — every "
                "orphan_quarantine / follower_divergence / "
                "bar_export_short_rollup alert will re-fire on its window "
                "with no suppression.\n\n"
                "Apply <code>scripts/migrate_v4-1-38_alert_dedup.sql</code> "
                "and restart <code>ralph-live</code>."
            )
            delivered = False
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            try:
                import httpx
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(
                        url,
                        json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
                    )
                    delivered = True
            except (httpx.HTTPError, httpx.TimeoutException, OSError, asyncio.TimeoutError) as tg_e:
                # Narrow except per PR #230 review — transport-level only.
                log.warning(
                    "alert_dedup_probe_telegram_failed: %s", str(tg_e)
                )
            record_fire(
                "alert_dedup_migration_missing", "-", severity=SEVERITY_CRITICAL, delivery_action=ACTION_IMMEDIATE, delivered=delivered, message=msg,
            )

    async def run(self) -> None:
        """Main execution loop."""
        self.running = True

        # V4.1.8: Register signal handlers for graceful IBKR disconnection
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig, lambda s=sig: asyncio.create_task(self._graceful_shutdown(s))
            )

        # V4.1.41 / issue #252 M3: probe alert_dedup table at startup.
        # Fail-OPEN dedup helper silently degrades to permanent spam if the
        # migration was never applied; the probe surfaces that gap with a
        # log.error + one-shot Telegram instead of a quiet deploy. Runs
        # before load_strategies so the failure mode is loud even on a
        # zero-strategy environment.
        await self._probe_alert_dedup_table()

        await self.load_strategies()

        # Emit bounded, exact startup binding evidence before the first tick.
        # Effective halt policy is included only after this synchronous policy
        # evaluation; no broker call or await is introduced on this path.
        for strategy in self.strategies:
            self._record_containment(
                "containment_startup", "binding_baseline", strategy=strategy,
                after={"active": True, "followers": len(getattr(strategy, "follower_accounts", []) or [])},
                halt_enabled=self._copy_episode_halts_enabled(strategy),
            )

        if not self.strategies:
            log.warning("no_live_strategies_enabled")
            return

        # V4.1.37 hardening (PR #228 review, CRITICAL #1): restart hydration
        # for already-quarantined strategies. If the executor died/restarted
        # while a recovery loop was in flight, the asyncio.Task was killed
        # silently and self._recovery_tasks is now empty. Re-spawn recovery
        # for every strategy that still has a non-zero current_position and
        # an active orphan_quarantined_at flag, so auto-recovery resumes
        # instead of waiting permanently for the next quarantine event.
        self._hydrate_recovery_tasks_on_startup()
        # #1580: restore protective-take pending gates from the durable ledger
        # before the first strategy tick can evaluate a fresh entry.
        self._hydrate_eval_settlement_tasks_on_startup()

        # V4.1.34 (issue #195): warn-loud if any prop_farm_accounts.account_name
        # in a loaded strategy's follower_accounts doesn't match a real
        # CrossTrade account. Catches mismatches like APEX-257369-54 vs
        # APEX2573690000054 at executor load — before they generate hours
        # of false-positive follower_divergence alerts.
        await self._validate_follower_accounts_against_broker()

        # V4.0.5: Start IBKR market data connection
        instruments = list({s.instrument_id for s in self.strategies})
        self.md_feed.set_instruments(instruments)
        self._md_feed_task = asyncio.create_task(self.md_feed.connect())
        log.info(
            "executor_starting: strategies=%d instruments=%s tick_interval=%s",
            len(self.strategies),
            instruments,
            self.tick_interval,
        )

        # Wait briefly for IBKR to connect and load historical bars
        await asyncio.sleep(5)

        # V4.1: Reconcile DB position state with actual NinjaTrader positions
        await self._reconcile_positions()
        if not self.running:
            log.info("executor_shutdown_after_position_reconciliation")
            return

        # V4.1.7: Replay today's signal history to set warmup position state
        await self._warmup_position_state()

        # V4.1.4 / PR #623: Start the liveness heartbeat and feed-recovery as
        # two INDEPENDENT tasks so a hung recovery await cannot freeze the
        # heartbeat that the issue #203 watchdog reads.
        self._last_loop_iteration = _time_mod.monotonic()
        self._last_recovery_iteration = _time_mod.monotonic()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._feed_recovery_task = asyncio.create_task(self._feed_recovery_loop())
        # PR #623: splitting the loops removed the implicit coupling that used to
        # surface a dead task, so attach explicit done-callbacks — a heartbeat or
        # feed-recovery loop ending UNEXPECTEDLY means a core safety loop is gone
        # for the process lifetime and must page, not vanish silently.
        self._heartbeat_task.add_done_callback(
            lambda t: self._on_critical_task_done("heartbeat", t)
        )
        self._feed_recovery_task.add_done_callback(
            lambda t: self._on_critical_task_done("feed_recovery", t)
        )

        last_daily_reset = datetime.now(ET).date()
        self._last_reload_check = _time_mod.monotonic()
        self._last_reconcile_check = _time_mod.monotonic()  # startup reconcile already ran

        # Issue #262 — startup session_events write so the FIRST trading day
        # after a deploy/restart records eligibility, not just subsequent
        # day-boundaries. Idempotent via ON CONFLICT, so a restart inside the
        # same session_date does NOT create duplicates.
        self._write_session_events(last_daily_reset)

        # V4.1.7: Log startup risk state so operators can see if risk gate will fire
        _startup_pnl = sum(s.daily_pnl for s in self.strategies)
        _startup_limit = self.risk.global_limits.global_daily_loss_limit
        log.info(
            "startup_risk_state: strategies=%d global_daily_pnl=%.2f "
            "global_limit=%.2f headroom=%.2f",
            len(self.strategies), _startup_pnl,
            -_startup_limit, _startup_limit + _startup_pnl,
        )

        log.info("executor_entering_main_loop")
        while self.running:
            self._timing_begin_pass()
            _loop_timing_outcome = "success"
            try:
                # Daily reset check
                today = datetime.now(ET).date()
                if today != last_daily_reset:
                    self.risk.reset_daily()
                    for s in self.strategies:
                        s.daily_pnl = 0.0
                        s.entries_today = 0  # V4.1.9: Reset daily entry counter
                        s._last_entry_bar_time = None  # V4.1.12: Reset signal dedup
                        s._last_evaluated_bar_time = None  # V4.1.42 (issues #270, #271): Reset evaluation watermark
                        self._save_strategy_state(s)
                    last_daily_reset = today
                    # Issue #262 — write session_events row per enabled strategy
                    # at the day-boundary. This is the per-market-open writer
                    # PRD §8.1/§8.2 expects; refresh_bench.ts observeSim queries
                    # this table for true session-eligibility (vs the legacy
                    # nt_executions distinct-dates approximation).
                    self._write_session_events(today)

                # Update global risk state
                total_pos = sum(abs(s.current_position) for s in self.strategies)
                total_pnl = sum(s.daily_pnl for s in self.strategies)
                self.risk.update_global_state(total_pos, total_pnl)

                # V4.0.5: Check for fills and update positions/P&L
                self._timing_start("fills")
                try:
                    await self._check_fills()
                except asyncio.CancelledError:
                    self._timing_finish("cancelled")
                    raise
                except Exception:
                    self._timing_finish("error")
                    raise
                else:
                    self._timing_finish()

                # #2022: retain the Apex intraday equity/peak sampler for OPEN
                # positions even when entry gates will short-circuit below. This is
                # observation only: it cannot flatten, send an order, or modify DLL.
                _open_intraday_apex_observations = (
                    self._observe_open_intraday_apex_positions(datetime.utcnow())
                )

                # V4.1.4: Update watchdog timestamp — proves main loop is alive.
                # Heartbeat moved to independent _heartbeat_loop task.
                self._last_loop_iteration = _time_mod.monotonic()

                # V4.1: Hot-reload strategies from DB (picks up new/disabled strategies)
                now = _time_mod.monotonic()
                if now - self._last_reload_check > self._reload_interval:
                    self._last_reload_check = now
                    self._timing_start("reload")
                    try:
                        await self._maybe_reload_strategies()
                    except asyncio.CancelledError:
                        self._timing_finish("cancelled")
                        raise
                    except Exception as e:
                        self._timing_finish("error")
                        log.error("strategy_reload_error: %s", str(e))
                    else:
                        self._timing_finish()

                # V4.1.18 (issue #102): Periodic position reconciliation during session hours.
                # Runs every 5 min only while at least one strategy is in session — detects
                # silent NT order rejections (entry or exit) that CrossTrade accepted at the
                # webhook layer but NinjaTrader refused downstream.
                if (
                    self.broker == "crosstrade"
                    and now - self._last_reconcile_check > 300
                    and any(s.session and s.session.is_active() for s in self.strategies)
                ):
                    self._last_reconcile_check = now
                    self._timing_start("reconciliation")
                    try:
                        await self._reconcile_positions()
                    except asyncio.CancelledError:
                        self._timing_finish("cancelled")
                        raise
                    except Exception as e:
                        self._timing_finish("error")
                        log.error("periodic_reconcile_error: %s", str(e))
                    else:
                        self._timing_finish()

                # V4.1.5: Debug counters for signal pipeline diagnosis
                _dbg_session_blocked = 0
                _dbg_risk_blocked = 0
                _dbg_pause_blocked = 0
                _dbg_cooldown_blocked = 0
                _dbg_copy_leg_halt_blocked = 0
                _dbg_has_position = 0
                _dbg_signal_checked = 0
                # V4.1.7: Track which risk gate blocked each strategy
                _dbg_risk_reasons: dict[int, str] = {}
                _dbg_signal_none = 0
                _dbg_signal_found = 0

                # V4.1.6: Snapshot strategies needing flatten BEFORE iterating.
                # The flatten window is 1 minute (15:59-16:00 ET). Each flatten takes ~3s
                # with verification. With 14+ strategies, the loop can blow past 16:00,
                # causing is_active()/should_flatten() to return False for later strategies.
                # Snapshot once so the decision is time-independent.
                _strategies_to_flatten = set()
                for s in self.strategies:
                    if (
                        s.session
                        and s.session.is_active()
                        and s.session.should_flatten()
                        and s.current_position != 0
                    ):
                        _strategies_to_flatten.add(s.id)
                if _strategies_to_flatten:
                    log.info(
                        "session_flatten_snapshot: strategies=%s",
                        sorted(_strategies_to_flatten),
                    )

                self._timing_start("protective_flatten")
                # V4.1.14: Mid-session force-flatten when unrealized + realized P&L
                # breaches daily_loss_limit. Without this, an open position accumulates
                # unrealized losses all session without triggering the limit, since
                # daily_pnl only increments on position close. Incident: strategy 33
                # (bb_fade MNQ) lost $740.50 against a $700 limit on 2026-04-15.
                for _s in list(self.strategies):
                    if (
                        _s.current_position != 0
                        and _unrealized_dll_breached(
                            _s.daily_pnl,
                            _s.unrealized_pnl,
                            _s.daily_loss_limit,
                        )
                        and _s.id not in self._flatten_pending
                    ):
                        log.warning(
                            "daily_loss_limit_unrealized_hit: strategy_id=%d "
                            "daily_pnl=%.2f unrealized=%.2f limit=%.2f — flattening",
                            _s.id, _s.daily_pnl, _s.unrealized_pnl, _s.daily_loss_limit,
                        )
                        _ct_instr = _s.live_instrument_id or _s.instrument_id
                        self._flatten_pending.add(_s.id)
                        try:
                            if self.broker == "crosstrade":
                                _flatten_ok = await self._flatten_with_verify(_s, _ct_instr)
                            else:
                                await self.trader.flatten_position(_s.tradovate_account_id, _s.contract_id)
                                _flatten_ok = True

                            if _flatten_ok:
                                _bars = self.md_feed.get_bars(_s.instrument_id, limit=1)
                                _exit = float(_bars.iloc[-1]["Close"]) if not _bars.empty else 0.0
                                if self._close_position(_s, _exit, _EXIT_KIND_FLATTEN):
                                    _s._last_entry_bar_time = None
                            else:
                                # V4.1.16: DLL-triggered flatten failed at the broker.
                                # Quarantine — DO NOT zero current_position or write
                                # phantom close. Sweep will retry with backoff.
                                log.error(
                                    "daily_loss_limit_flatten_failed: strategy_id=%d instrument=%s — ORPHANED",
                                    _s.id, _ct_instr,
                                )
                                self._quarantine_orphan(_s, _ct_instr)
                                await self._notify_flatten_failure(_s, _ct_instr)
                        except Exception as _e:
                            log.error(
                                "daily_loss_limit_flatten_error: strategy_id=%d error=%s",
                                _s.id, str(_e),
                            )
                        finally:
                            self._flatten_pending.discard(_s.id)

                # Heartbeat-safety per-trade TIME-EXIT. A heartbeat seat opens one
                # deterministic clock-driven position per day (see
                # strategies/heartbeat_safety.py) and must force-flatten it once it
                # has been held >= max_hold_minutes. This is a MONITORING exit, not
                # a risk exit; it reuses the EXACT proven flatten path as the V4.1.14
                # DLL force-flatten block above (_flatten_with_verify → _close_position,
                # or _quarantine_orphan on failure) — it places NO order of its own and
                # CANNOT bypass the atomic place_bracket entry path (it only closes an
                # already-open, already-bracketed position).
                #
                # ZERO BLAST RADIUS: this branch is gated to heartbeat seats only via
                # _is_heartbeat_time_exit_due, which requires BOTH (a) the resolved
                # strategy-type name == "heartbeat_safety" AND (b) a positive
                # max_hold_minutes parameter. A non-heartbeat seat fails the gate and
                # its exit timing is left completely unchanged.
                _now_utc_hb = datetime.now(timezone.utc)
                for _hb in list(self.strategies):
                    if _hb.current_position == 0 or _hb.id in self._flatten_pending:
                        continue
                    # Gate call wrapped: a gate bug (e.g. AttributeError) must not
                    # propagate to the outer loop try and starve the rest of the
                    # tick body (deferred-entry dispatch, signal eval). Skip this
                    # seat on gate error; the protective stop + session-close
                    # flatten still cap the position.
                    try:
                        _hb_due = self._is_heartbeat_time_exit_due(_hb, now_utc=_now_utc_hb)
                    except Exception as _hb_gate_e:  # noqa: BLE001
                        log.error(
                            "heartbeat_time_exit_gate_error: strategy_id=%d error=%s",
                            _hb.id, str(_hb_gate_e),
                        )
                        continue
                    if not _hb_due:
                        continue
                    log.info(
                        "heartbeat_time_exit_flattening: strategy_id=%d held>=max_hold_minutes",
                        _hb.id,
                    )
                    _hb_instr = _hb.live_instrument_id or _hb.instrument_id
                    self._flatten_pending.add(_hb.id)
                    try:
                        if self.broker == "crosstrade":
                            _hb_ok = await self._flatten_with_verify(_hb, _hb_instr)
                        else:
                            await self.trader.flatten_position(
                                _hb.tradovate_account_id, _hb.contract_id,
                            )
                            _hb_ok = True

                        if _hb_ok:
                            _hb_bars = self.md_feed.get_bars(_hb.instrument_id, limit=1)
                            _hb_exit = (
                                float(_hb_bars.iloc[-1]["Close"])
                                if not _hb_bars.empty
                                else 0.0
                            )
                            if self._close_position(_hb, _hb_exit, _EXIT_KIND_FLATTEN):
                                _hb._last_entry_bar_time = None
                            else:
                                log.error(
                                    "heartbeat_time_exit_close_not_durable: strategy_id=%d "
                                    "— preserving retryable non-flat state",
                                    _hb.id,
                                )
                        else:
                            # Flatten failed at the broker. Mirror the DLL path:
                            # do NOT zero current_position or book a phantom close —
                            # the broker still holds it. Quarantine + page the operator.
                            log.error(
                                "heartbeat_time_exit_flatten_failed: strategy_id=%d instrument=%s — ORPHANED",
                                _hb.id, _hb_instr,
                            )
                            self._quarantine_orphan(_hb, _hb_instr)
                            await self._notify_flatten_failure(_hb, _hb_instr)
                    except Exception as _hb_e:  # noqa: BLE001 — log + continue, never break the tick
                        log.error(
                            "heartbeat_time_exit_error: strategy_id=%d error=%s",
                            _hb.id, str(_hb_e),
                        )
                    finally:
                        self._flatten_pending.discard(_hb.id)

                self._timing_finish()

                # V4.1.44 (issue #313): Tick handler for deferred-entry dispatch.
                # Fires BEFORE the signal-evaluation loop so the next bar's
                # presence is checked promptly: a deferred entry registered on
                # tick T (signal bar close) can fire as early as the first tick
                # AFTER the next bar appears in md_feed — typically the very
                # next executor tick (1s cadence) after the bar's wall-clock
                # close. Calls _send_order_now internally; errors there are
                # logged but do not break the surrounding tick — the legacy
                # signal-evaluation loop below still runs for every strategy.
                self._timing_start("deferred_entries")
                try:
                    await self._process_pending_next_bar_entries()
                except asyncio.CancelledError:
                    self._timing_finish("cancelled")
                    raise
                except Exception as _e:
                    self._timing_finish("error")
                    log.error(
                        "process_pending_next_bar_entries_error: error=%s", str(_e),
                    )
                else:
                    self._timing_finish()

                # #407: collect (strategy, signal) pairs that pass all gates this
                # tick, then dispatch them together after the loop. Gating below
                # stays serial and unchanged (shared risk state, tick-start
                # global snapshot); only the broker dispatch is batched.
                to_dispatch: list[tuple[LiveStrategy, dict]] = []

                # #516: read the eval-take buffer once per tick (hoisted out of the
                # per-strategy loop). get_settings() is lru_cached, but reading it once
                # keeps the hot loop clean.
                from src.config import get_settings
                _eval_pass_buffer = get_settings().ralph_eval_pass_buffer

                # #1695: same-tick feature cache. Cross-tick skip is the watermark.
                self._signal_feature_cache = {}
                self._timing_start("strategy_evaluation")
                for strategy in self.strategies:
                    # #516/#1580: realtime protective take. A fresh buffered
                    # net-liq may flatten the open position, but it never graduates
                    # the eval. The account-scoped entry gate stays closed until a
                    # newer post-flatten CashValue is below target (release) or the
                    # settled-cash monitor atomically records the pass.
                    if strategy.current_position != 0 and self._eval_profit_target_reached(
                        strategy,
                        now=datetime.utcnow(),
                        buffer=_eval_pass_buffer,
                    ):
                        ct_instrument = strategy.live_instrument_id or strategy.instrument_id
                        await self._take_eval_profit(strategy, ct_instrument)
                        continue

                    # Check session
                    if strategy.session and not strategy.session.can_enter():
                        # V4.1.6: Use snapshot to decide flatten, not wall clock
                        if strategy.id in _strategies_to_flatten:
                            log.info(
                                "session_close_flattening: strategy_id=%d",
                                strategy.id,
                            )
                            # V4.1.3: CrossTrade uses live_instrument_id (NinjaTrader name),
                            # IBKR bar lookup uses instrument_id (base) — IBKR subscribes to base only
                            ct_instrument = strategy.live_instrument_id or strategy.instrument_id
                            # V4.1.3: Guard against _check_fills racing to close this position
                            self._flatten_pending.add(strategy.id)
                            try:
                                if self.broker == "crosstrade":
                                    flatten_success = await self._flatten_with_verify(
                                        strategy, ct_instrument,
                                    )
                                else:
                                    # Tradovate path — older code, no verify loop yet.
                                    # Treat as success since we don't have a CT-equivalent
                                    # position-poll abstraction here. (V4.1.16 stays
                                    # focused on CrossTrade — primary broker.)
                                    await self.trader.flatten_position(
                                        strategy.tradovate_account_id,
                                        strategy.contract_id,
                                    )
                                    flatten_success = True

                                if flatten_success:
                                    # V4.1.3: Get price AFTER flatten — fresher than pre-flatten bar
                                    # Use instrument_id (base) for IBKR lookup, not live_instrument_id (mini)
                                    bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                                    exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
                                    if self._close_position(strategy, exit_price, _EXIT_KIND_FLATTEN):
                                        strategy._last_entry_bar_time = None  # V4.1.12: Reset dedup on flatten
                                else:
                                    # V4.1.16: ORPHANED. Do NOT close the DB position.
                                    # Do NOT zero current_position. The broker still has
                                    # the position; lying to ourselves causes the daily
                                    # phantom-exit incident from 2026-04-22.
                                    log.error(
                                        "flatten_failed_after_retries: strategy_id=%d instrument=%s — ORPHANED POSITION",
                                        strategy.id, ct_instrument,
                                    )
                                    self._quarantine_orphan(strategy, ct_instrument)
                                    await self._notify_flatten_failure(strategy, ct_instrument)
                            finally:
                                self._flatten_pending.discard(strategy.id)
                        _dbg_session_blocked += 1
                        continue

                    # #1580: an eval protective take is account-scoped. Every seat
                    # on the sim master stays entry-blocked until post-flatten cash
                    # reaches a terminal transition state.
                    if (
                        strategy.id in self._eval_pass_pending
                        or strategy.sim_account_id in self._eval_pending_sim_accounts
                    ):
                        _dbg_risk_blocked += 1
                        _dbg_risk_reasons[strategy.id] = "eval_settlement_pending"
                        continue

                    # V4.1.16: Orphan-quarantine gate. Tracked separately from
                    # risk._disabled_strategies (which is for max_drawdown);
                    # cleared by clear_orphan CLI after operator verifies the
                    # broker is flat.
                    if strategy.orphan_quarantined_at is not None:
                        _dbg_risk_blocked += 1
                        _dbg_risk_reasons[strategy.id] = "orphan_quarantined"
                        self._log_entry_gate_blocked(strategy, "orphan_quarantined")
                        continue

                    # #387: worst-case single-trade loss = sl_ticks x tick_value
                    # x contract_size. This is retained as an observation input;
                    # telemetry cannot resize or veto the configured order.
                    _contract_worst_case_loss = None
                    try:
                        _sl_ticks = int(strategy.parameters.get("sl_ticks", 0))
                        if _sl_ticks > 0:
                            _tick_value = strategy.tick_size * strategy.point_value
                            _contract_worst_case_loss = (
                                _sl_ticks * _tick_value * strategy.contract_size
                            )
                    except Exception:  # noqa: BLE001 — best-effort telemetry only
                        _contract_worst_case_loss = None

                    # Preserve the real-balance freshness observation for every
                    # real value. A computation failure is explicitly stale, not
                    # silently treated as fresh.
                    _real_balance_stale = None
                    if strategy.real_balance is not None:
                        try:
                            _real_balance_stale = _compute_real_balance_stale(
                                strategy.real_balance_updated_at, datetime.utcnow()
                            )
                        except Exception as _stale_exc:  # noqa: BLE001
                            log.error(
                                "real_balance_staleness_compute_failed: strategy_id=%d "
                                "ts=%r err=%s — telemetry marked stale",
                                strategy.id, strategy.real_balance_updated_at, _stale_exc,
                            )
                            _real_balance_stale = True

                    _has_real_account = _derive_has_real_account(
                        strategy.has_real_prop_account,
                        strategy.follower_accounts,
                    )
                    _snapshot_balance = None
                    _snapshot_stale = None
                    _entry_real_balance = strategy.real_balance
                    _entry_real_hwm = strategy.real_hwm

                    # Apex intraday evaluation telemetry includes the live equity
                    # peak. An open position reuses the sample taken above so it
                    # remains one DB read per tick; flat seats take their normal
                    # entry sample. These values are diagnostics only: RiskManager
                    # must receive the stored authoritative cash balance, HWM, and
                    # freshness state regardless of whether the sample is healthy,
                    # breached, or unavailable.
                    if _is_apex_intraday_eval(strategy):
                        _used_open_position_observation = (
                            strategy.id in _open_intraday_apex_observations
                        )
                        try:
                            if _used_open_position_observation:
                                _entry_equity, _intraday_reason = (
                                    _open_intraday_apex_observations[strategy.id]
                                )
                            else:
                                _entry_equity, _intraday_reason = (
                                    self._intraday_apex_entry_state(
                                        strategy, datetime.utcnow()
                                    )
                                )
                        except Exception as _intraday_exc:  # noqa: BLE001
                            # Apex telemetry must not block configured entry.
                            _entry_equity = None
                            _intraday_reason = "intraday_apex_equity_unavailable"
                            if (
                                not _used_open_position_observation
                                and self._should_log_intraday_apex_diagnostic(
                                    strategy.id,
                                    _intraday_reason,
                                    "telemetry_report",
                                )
                            ):
                                log.warning(
                                    "intraday_apex_telemetry_diagnostic: strategy_id=%d "
                                    "account=%s source=signal reason=%s — telemetry read "
                                    "failed (%s); diagnostic-only; stored risk inputs retained; "
                                    "configured execution continues",
                                    strategy.id,
                                    strategy.real_account_name,
                                    _intraday_reason,
                                    type(_intraday_exc).__name__,
                                )
                        if _entry_equity is not None:
                            if (
                                _intraday_reason
                                and not _used_open_position_observation
                                and self._should_log_intraday_apex_diagnostic(
                                    strategy.id, _intraday_reason, "telemetry_report"
                                )
                            ):
                                log.warning(
                                    "intraday_apex_telemetry_diagnostic: strategy_id=%d "
                                    "account=%s source=signal reason=%s measured_equity=%.2f "
                                    "measured_peak=%.2f — diagnostic-only; stored risk inputs "
                                    "retained; configured execution continues",
                                    strategy.id,
                                    strategy.real_account_name,
                                    _intraday_reason,
                                    _entry_equity[0],
                                    _entry_equity[1],
                                )
                        elif (
                            not _used_open_position_observation
                            and _intraday_reason
                            and self._should_log_intraday_apex_diagnostic(
                                strategy.id, _intraday_reason, "telemetry_report"
                            )
                        ):
                            log.warning(
                                "intraday_apex_telemetry_diagnostic: strategy_id=%d "
                                "account=%s source=signal reason=%s — stored balance/hwm "
                                "retained; intraday equity telemetry unavailable; configured "
                                "execution continues",
                                strategy.id, strategy.real_account_name, _intraday_reason,
                            )

                    # Retain the bounded broker snapshot read and its freshness
                    # derivation. RiskManager records this as non-blocking telemetry.
                    if self.risk.firm_floor_breaker_enabled and _has_real_account:
                        _dll_inert = (
                            strategy.daily_loss_limit is None
                            or strategy.daily_loss_limit <= 0
                        )
                        if _dll_inert:
                            try:
                                _snap = self._read_latest_account_snapshot(
                                    strategy.real_account_name
                                )
                            except Exception as _snap_exc:  # noqa: BLE001
                                log.warning(
                                    "firm_floor_snapshot_telemetry_lookup_failed: "
                                    "strategy_id=%d err=%s — snapshot telemetry unavailable; "
                                    "configured entry continues",
                                    strategy.id, _snap_exc,
                                )
                                _snap = None
                            if _snap is not None:
                                _snapshot_balance = _snap[0]
                                try:
                                    from src.config import get_settings as _get_settings
                                    _max_age = float(
                                        getattr(
                                            _get_settings(),
                                            "ralph_firm_floor_snapshot_max_age_seconds",
                                            NT_SNAPSHOT_STALENESS_SECONDS,
                                        )
                                    )
                                except Exception:  # noqa: BLE001 — conservative observation
                                    _max_age = NT_SNAPSHOT_STALENESS_SECONDS
                                _snapshot_stale = _compute_snapshot_stale(
                                    _snap[1], datetime.utcnow(), _max_age
                                )
                            else:
                                # Missing telemetry stays visible to RiskManager.
                                _snapshot_stale = True

                    can_trade, reason = self.risk.can_trade(
                        strategy_id=strategy.id,
                        current_position=strategy.current_position,
                        daily_pnl=strategy.daily_pnl + strategy.unrealized_pnl,  # V4.1.14: include open position unrealized loss
                        total_pnl=strategy.total_pnl,
                        max_positions=strategy.max_positions,
                        daily_loss_limit=strategy.daily_loss_limit,
                        max_drawdown=strategy.max_drawdown,
                        historical_pnl=strategy.historical_pnl,
                        current_balance=_entry_real_balance,
                        high_water_mark=_entry_real_hwm,
                        account_size=strategy.real_account_size,
                        firm=strategy.real_firm,
                        drawdown_type=strategy.real_drawdown_type,
                        real_balance_stale=_real_balance_stale,
                        contract_worst_case_loss=_contract_worst_case_loss,
                        has_real_account=_has_real_account,
                        snapshot_balance=_snapshot_balance,
                        snapshot_stale=_snapshot_stale,
                    )

                    if not can_trade:
                        _dbg_risk_blocked += 1
                        _dbg_risk_reasons[strategy.id] = reason
                        # #624 legacy writer: consume a historical cliff stamp if
                        # present. Under #2022 the risk manager never auto-disables
                        # or stamps maxDD cliffs, so configured DLL/position/operator
                        # stops take the writer's no-op path.
                        await self._maybe_record_blowout_event(strategy)
                        continue

                    # Failure pause: skip if strategy has 3+ consecutive failures
                    import time as _time
                    now = _time.time()
                    pause_until = self._failure_pause_until.get(strategy.id, 0)
                    if now < pause_until:
                        _dbg_pause_blocked += 1
                        continue
                    # V4.1.2: Gradual recovery — extra cooldown after pause expires
                    recovery_until = self._failure_recovery_until.get(strategy.id, 0)
                    if now < recovery_until:
                        _dbg_pause_blocked += 1
                        continue

                    # Issue #1432: copy-leg halt — this seat's real-money mirror leg has been
                    # divergent across N consecutive dedup-surviving alerts with no resolve, so
                    # stop opening NEW positions. Exits, reconcile and flatten are unaffected;
                    # the halt clears itself the moment the divergence resolves.
                    _legacy_halt = self._copy_leg_halted.get(strategy.id)
                    _halt_reason = _legacy_halt or self._copy_episode_entry_block_reason(
                        strategy,
                        self._copy_episode_canonical_contract(strategy),
                    )
                    if _halt_reason:
                        _dbg_copy_leg_halt_blocked += 1
                        # Keep the marker's reason a stable parser contract;
                        # detailed halt context remains in the existing logs.
                        _gate_reason = "copy_leg_halted" if _legacy_halt else _halt_reason
                        self._log_entry_gate_blocked(strategy, _gate_reason)
                        continue

                    # #511: LIVE-ONLY pre-entry gates — trade cooldown, max-entries-per-day,
                    # and the 30-min-to-close no-entry window. None of the three has a
                    # backtest equivalent, so they are folded behind backtest-faithful mode
                    # in the pure helper _live_only_entry_block (default OFF → every gate
                    # fires exactly as before). The caller owns the _dbg_* counters and the
                    # `continue` so the gate logic stays side-effect-free and unit-testable.
                    _live_block = self._live_only_entry_block(
                        strategy,
                        now_utc=datetime.utcnow(),
                        now_et=datetime.now(ZoneInfo("America/New_York")),
                    )
                    if _live_block == "cooldown":
                        _dbg_cooldown_blocked += 1
                        continue
                    if _live_block == "max_entries_per_day":
                        _dbg_risk_blocked += 1
                        _dbg_risk_reasons[strategy.id] = "max_entries_per_day"
                        continue
                    if _live_block == "close_window":
                        _dbg_session_blocked += 1
                        continue

                    # Generate signal.
                    # IMPORTANT: Do NOT name this local variable `signal` — that
                    # shadows the stdlib `signal` module imported at the top of
                    # the file, and Python will treat every `signal.SIGTERM` /
                    # `signal.SIGKILL` reference inside run() as an unbound
                    # local (UnboundLocalError on startup). Use trade_signal
                    # instead. Bug found during V4.1.10 deploy on 2026-04-10.
                    self._timing_start("strategy_evaluation.signal", context=strategy.id)
                    try:
                        trade_signal = await self.generate_signal(strategy)
                    except asyncio.CancelledError:
                        self._timing_finish("cancelled")
                        raise
                    except Exception:
                        self._timing_finish("error")
                        raise
                    else:
                        self._timing_finish()
                    _dbg_signal_checked += 1
                    if trade_signal:
                        _stale_tick_block = self._stale_tick_entry_block(strategy)
                        if _stale_tick_block == "stale_tick_suspect":
                            _dbg_risk_blocked += 1
                            _dbg_risk_reasons[strategy.id] = "stale_tick_suspect"
                            continue
                        _dbg_signal_found += 1
                        # #407: defer dispatch — collect now, fire together below.
                        to_dispatch.append((strategy, trade_signal))
                    elif strategy.current_position != 0:
                        _dbg_has_position += 1
                    else:
                        _dbg_signal_none += 1

                # Evaluation excludes broker dispatch and final sweeping. On an
                # escaping error it remains active for finish_pass(error) to mark.
                self._timing_finish()

                # #407: dispatch this tick's signals — concurrently (gather) when
                # self.concurrent_dispatch, else serially. All gating already ran
                # above; this is the only place the broker is hit for entries.
                self._timing_start("dispatch")
                try:
                    await self._dispatch_collected(to_dispatch)
                except asyncio.CancelledError:
                    self._timing_finish("cancelled")
                    raise
                except Exception:
                    self._timing_finish("error")
                    raise
                else:
                    self._timing_finish()

                # #1142: diagnostic gate evidence is recorded AFTER dispatch so its
                # throttled DB write can never sit in front of an order send (#409).
                self._accumulate_risk_block_events(_dbg_risk_reasons)

                # V4.1.5: Log pipeline stats every 5 minutes for diagnosis
                if not hasattr(self, '_last_pipeline_log'):
                    self._last_pipeline_log = 0.0
                _now_pl = _time_mod.monotonic()
                if _now_pl - self._last_pipeline_log >= 300:
                    self._last_pipeline_log = _now_pl
                    _fr = getattr(self, "_feature_rebuilds", 0)
                    _fch = getattr(self, "_feature_cache_hits", 0)
                    _fws = getattr(self, "_feature_watermark_skips", 0)
                    _frm = getattr(self, "_feature_rebuild_ms", 0.0)
                    log.info(
                        "signal_pipeline: total=%d session_blocked=%d risk_blocked=%d "
                        "pause_blocked=%d cooldown_blocked=%d copy_leg_halt_blocked=%d checked=%d "
                        "has_position=%d no_signal=%d signal_found=%d "
                        "feature_rebuilds=%d feature_cache_hits=%d feature_watermark_skips=%d "
                        "feature_rebuild_ms=%.1f",
                        len(self.strategies), _dbg_session_blocked, _dbg_risk_blocked,
                        _dbg_pause_blocked, _dbg_cooldown_blocked, _dbg_copy_leg_halt_blocked,
                        _dbg_signal_checked,
                        _dbg_has_position, _dbg_signal_none, _dbg_signal_found,
                        _fr, _fch, _fws, _frm,
                    )
                    self._feature_rebuilds = 0
                    self._feature_cache_hits = 0
                    self._feature_watermark_skips = 0
                    self._feature_rebuild_ms = 0.0
                    # V4.1.7: Log risk gate breakdown when strategies are blocked
                    if _dbg_risk_blocked > 0 and _dbg_risk_reasons:
                        from collections import Counter
                        reason_counts = Counter(_dbg_risk_reasons.values())
                        log.info(
                            "risk_block_breakdown: %s",
                            dict(reason_counts),
                        )
                        # Highlight global blocks — they affect all strategies
                        global_blocked = [
                            sid for sid, r in _dbg_risk_reasons.items()
                            if r == "global_daily_loss_limit"
                        ]
                        if global_blocked:
                            log.warning(
                                "global_daily_loss_limit_blocking: count=%d global_pnl=%.2f limit=%.2f",
                                len(global_blocked),
                                self.risk._global_daily_pnl,
                                -self.risk.global_limits.global_daily_loss_limit,
                            )

                self._timing_start("final_sweep_export")
                # V4.1.6: Post-session sweep — catch any positions that should have
                # been flattened but were missed (e.g., entered during flatten loop,
                # or clock raced past window). Runs every tick — cheap when nothing to do.
                for strategy in self.strategies:
                    if not self.running:
                        log.info("post_session_sweep_shutdown_interrupted: before_next_strategy")
                        break

                    if not (
                        strategy.session
                        and not strategy.session.is_active()
                        and strategy.current_position != 0
                        and strategy.id not in self._flatten_pending
                    ):
                        continue
                    # A recovery cannot succeed while the standard CME market
                    # is closed. Do not issue futile closeposition calls or
                    # spawn a recovery task that will only page during the
                    # weekend / daily maintenance break (#1011).
                    if not self._is_cme_market_open(
                        instrument=strategy.live_instrument_id or strategy.instrument_id,
                    ):
                        continue
                    # V4.1.16: Throttle retries on already-quarantined strategies
                    # so we don't hammer CT every executor tick (~1s).
                    if (
                        strategy.orphan_quarantined_at is not None
                        and not self._orphan_retry_due(strategy.id)
                    ):
                        continue
                    log.warning(
                        "post_session_sweep_flattening: strategy_id=%d position=%d — missed by timed flatten",
                        strategy.id, strategy.current_position,
                    )
                    ct_instrument = strategy.live_instrument_id or strategy.instrument_id
                    self._flatten_pending.add(strategy.id)
                    try:
                        if self.broker == "crosstrade":
                            flatten_success = await self._flatten_with_verify(
                                strategy, ct_instrument,
                            )
                        else:
                            await self.trader.flatten_position(
                                strategy.tradovate_account_id,
                                strategy.contract_id,
                            )
                            flatten_success = True

                        if not self.running:
                            log.info(
                                "post_session_sweep_shutdown_interrupted: "
                                "after_flatten_attempt strategy_id=%d",
                                strategy.id,
                            )
                            break

                        if flatten_success:
                            bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
                            exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
                            if self._close_position(strategy, exit_price, _EXIT_KIND_FLATTEN):
                                strategy._last_entry_bar_time = None
                                # V4.1.16: Sweep recovered the orphan (broker came back).
                                # Clear quarantine so the strategy can resume next session.
                                if strategy.orphan_quarantined_at is not None:
                                    self._clear_orphan_state(strategy)
                                    log.warning(
                                        "orphan_quarantine_auto_cleared: strategy_id=%d — sweep flatten succeeded",
                                        strategy.id,
                                    )
                        else:
                            # V4.1.16: Sweep also failed. Quarantine (idempotent)
                            # and keep retrying with backoff.
                            log.error(
                                "post_sweep_flatten_failed: strategy_id=%d instrument=%s — ORPHANED",
                                strategy.id, ct_instrument,
                            )
                            self._quarantine_orphan(strategy, ct_instrument)
                            await self._notify_flatten_failure(strategy, ct_instrument)
                    finally:
                        self._flatten_pending.discard(strategy.id)

                if not self.running:
                    log.info("executor_shutdown_breaking_after_post_session_sweep")
                    break

                # V4.1.9 / V4.1.16: Export daily bars per-instrument after session close.
                # Per-instrument so an orphaned strategy on one symbol does NOT
                # block tomorrow's backtest data on every other symbol. Each
                # instrument is exported as soon as every strategy on it is
                # flat AND off-session. (Pre-V4.1.16 the trigger was all-or-
                # nothing: a single orphan blocked the entire export — which
                # was exactly the situation on 2026-04-22.)
                if not hasattr(self, '_bars_exported_today'):
                    self._bars_exported_today: dict[str, str] = {}  # instrument -> YYYY-MM-DD
                _today_str = datetime.now(ET).date().isoformat()

                # V4.1.29 (issue #159): Pre-export resubscribe — fires in the
                # 5–10 min before each instrument's session_end and force-
                # resubscribes any stale instrument so the export reads a
                # fresh buffer instead of relying on the post-export gap-fill
                # to recover hours of missing data on its own.
                await self._pre_export_resubscribe_check(_today_str)

                if not hasattr(self, '_bar_export_task') or self._bar_export_task.done():
                    self._bar_export_task = asyncio.create_task(
                        self._export_daily_bars_per_instrument(_today_str)
                    )
                self._timing_finish()

            except asyncio.CancelledError:
                _loop_timing_outcome = "cancelled"
                raise
            except Exception as e:
                _loop_timing_outcome = "error"
                log.error("executor_loop_error: error=%s", str(e))
            finally:
                self._timing_finish_pass(_loop_timing_outcome)

            # Deliberate cadence sleep is outside the measured work pass.
            await asyncio.sleep(self.tick_interval)

    def _export_daily_bars(self) -> None:
        """V4.1.9: Export IBKR in-memory 1m bars to parquet for post-session analysis.

        Saves today's bars for each instrument to the data loader's cache directory.
        This enables next-day backtest verification and keeps the parquet cache fresh
        between weekly IBKR backfills.
        """
        from pathlib import Path
        import pytz

        export_dir = Path(__file__).parent.parent.parent / "data" / "daily_bars"
        export_dir.mkdir(parents=True, exist_ok=True)

        today_str = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")
        exported = 0

        # Get unique instrument IDs from strategies
        instrument_ids = set(s.instrument_id for s in self.strategies)

        for instrument_id in instrument_ids:
            try:
                # V4.1.12: Request full buffer (2000 bars) without date filter.
                # The old date filter used UTC date comparison on bars that may
                # be tz-naive ET, causing the last hour of session to be dropped.
                # Export the full buffer — analysis tools handle date filtering.
                bars = self.md_feed.get_bars(instrument_id, limit=2000)
                if bars is None or bars.empty:
                    continue

                symbol = instrument_id.split(".")[0]
                filepath = export_dir / f"{today_str}_{symbol}.parquet"
                bars.to_parquet(filepath)
                exported += 1
                log.debug(
                    "daily_bar_exported: instrument=%s bars=%d first=%s last=%s",
                    instrument_id, len(bars), bars.index[0], bars.index[-1],
                )
            except Exception as e:
                log.warning("daily_bar_export_failed: instrument=%s error=%s", instrument_id, str(e))

        if exported > 0:
            log.info("daily_bars_exported: count=%d date=%s path=%s", exported, today_str, str(export_dir))

    async def _pre_export_resubscribe_check(self, today_iso: str) -> None:
        """V4.1.29 (issue #159): Pre-export stale-bar resubscribe sweep.

        Fires every main-loop tick. For each unique active-strategy instrument,
        if we are within ``ralph_pre_export_resubscribe_lead_minutes`` of the
        instrument's session_end AND the instrument's last bar is older than
        ``ralph_pre_export_stale_threshold_seconds``, force a resubscribe so
        the post-session export reads a fresh ``keepUpToDate`` buffer rather
        than relying on the post-export one-shot gap-fill.

        Idempotent per (instrument, today_iso) via
        ``_pre_export_resubscribe_done`` so a misconfigured tick rate cannot
        thrash IB Gateway.

        Pre-session and post-export skips are explicit anti-criteria (gotcha
        #63 lesson): the lead window is bounded on BOTH sides.
        """
        from collections import defaultdict
        from datetime import time as _time_t, timedelta, timezone as _tz
        from src.config import get_settings

        settings = get_settings()
        lead_minutes = int(getattr(settings, "ralph_pre_export_resubscribe_lead_minutes", 10))
        stale_threshold = int(getattr(settings, "ralph_pre_export_stale_threshold_seconds", 180))
        cooldown_s = int(getattr(settings, "ralph_watchdog_resubscribe_cooldown_seconds", 300))

        if not hasattr(self, "_pre_export_resubscribe_done"):
            self._pre_export_resubscribe_done: dict[str, str] = {}
        # V4.1.29: share cooldown state with the watchdog stale-sweep so the
        # two safety nets don't double-fire on the same instrument within the
        # cooldown window. Either layer counts as the "last resubscribe".
        if not hasattr(self, "_watchdog_resubscribe_last_at"):
            self._watchdog_resubscribe_last_at: dict[str, float] = {}

        # V4.1.29: skip during CME daily maintenance (17:00–18:00 ET) — futures
        # halt bar delivery for that hour and resubscribing into the halt is
        # exactly the noise gotcha #36's watchdog suppression was added to
        # prevent. Pre-export inherits the same gate.
        et_tz_now = ZoneInfo("America/New_York")
        _now_et = datetime.now(et_tz_now)
        if 17 <= _now_et.hour < 18:
            return

        # Group strategies by instrument — same shape as _export_daily_bars_per_instrument
        # so the session_end calc matches exactly.
        by_instr: dict[str, list[LiveStrategy]] = defaultdict(list)
        for s in self.strategies:
            by_instr[s.instrument_id].append(s)

        if not by_instr:
            return

        et_tz = ZoneInfo("America/New_York")
        today_et = datetime.now(et_tz).date()
        now_utc_naive = datetime.utcnow()

        # Pull a single stale-set for the whole tick (cheap snapshot).
        try:
            stale_set = set(self.md_feed.get_stale_instruments(max_age_seconds=stale_threshold))
        except Exception as e:
            log.error("pre_export_resubscribe_stale_check_error: %s", str(e))
            return

        if not stale_set:
            return

        for instrument_id, strats in by_instr.items():
            # Skip instruments already exported today and instruments not stale.
            if self._bars_exported_today.get(instrument_id) == today_iso:
                continue
            if instrument_id not in stale_set:
                continue
            if self._pre_export_resubscribe_done.get(instrument_id) == today_iso:
                continue

            max_end_et = max(
                (s.session.end_time for s in strats if s.session),
                default=_time_t(16, 0),
            )
            session_end_et = datetime.combine(today_et, max_end_et, tzinfo=et_tz)
            session_end_utc = session_end_et.astimezone(_tz.utc).replace(tzinfo=None)
            lead_start = session_end_utc - timedelta(minutes=lead_minutes)

            # In-window guard: post-session-start is fine; pre-window AND post-window are not.
            if not (lead_start <= now_utc_naive < session_end_utc):
                continue

            # V4.1.29: respect shared cooldown — if the watchdog (or a prior
            # pre-export tick) just resubscribed this instrument, do not
            # immediately re-fire. Cheaper to skip than to thrash IB Gateway.
            _last_resub = self._watchdog_resubscribe_last_at.get(instrument_id, 0.0)
            if _last_resub and (_time_mod.monotonic() - _last_resub) < cooldown_s:
                continue

            try:
                # V4.1.29: bound the per-instrument resubscribe — IB Gateway
                # can hang on a half-open socket; one stuck instrument must
                # not stall the main loop and block signal generation on the
                # other 8 healthy instruments in this tick.
                ok = await asyncio.wait_for(
                    self.md_feed.resubscribe_instrument(instrument_id),
                    timeout=15,
                )
            except asyncio.TimeoutError:
                log.warning(
                    "pre_export_resubscribe_timeout: instrument=%s timeout=15s",
                    instrument_id,
                )
                self._pre_export_resubscribe_done[instrument_id] = today_iso
                self._watchdog_resubscribe_last_at[instrument_id] = _time_mod.monotonic()
                continue
            except Exception as e:
                log.warning(
                    "pre_export_resubscribe_failed: instrument=%s error=%s",
                    instrument_id, str(e),
                )
                # Mark as attempted regardless to avoid thrashing on persistent failures;
                # the watchdog stale-sweep + post-export gap-fill remain as fallbacks.
                self._pre_export_resubscribe_done[instrument_id] = today_iso
                self._watchdog_resubscribe_last_at[instrument_id] = _time_mod.monotonic()
                continue

            self._pre_export_resubscribe_done[instrument_id] = today_iso
            self._watchdog_resubscribe_last_at[instrument_id] = _time_mod.monotonic()
            log.info(
                "pre_export_resubscribe_fired: instrument=%s stale_threshold=%ds lead=%dmin success=%s",
                instrument_id, stale_threshold, lead_minutes, bool(ok),
            )

    async def _export_daily_bars_per_instrument(self, today_iso: str) -> None:
        """V4.1.17: Per-instrument bar export with completeness check and gap fill.

        For each unique active-strategy instrument: if every strategy on that
        instrument is flat AND off-session AND we haven't exported it today,
        write today's parquet. Skips instruments that still have an open or
        active strategy. Idempotent within a session (won't re-export the
        same instrument the same day).

        New in V4.1.17: checks that the exported bars reach within 5 minutes
        of the expected session end. If they fall short (e.g. IBKR subscription
        dropped mid-session), attempts a one-shot gap fill via fetch_gap_bars()
        before writing, then logs daily_bar_export_short + sends a Telegram
        alert if still incomplete after the fill attempt.
        """
        from collections import defaultdict
        from datetime import time as _time_t, timedelta, timezone as _tz
        from pathlib import Path

        # Group strategies by instrument
        by_instr: dict[str, list[LiveStrategy]] = defaultdict(list)
        for s in self.strategies:
            by_instr[s.instrument_id].append(s)

        export_dir = Path(__file__).parent.parent.parent / "data" / "daily_bars"
        export_dir.mkdir(parents=True, exist_ok=True)
        today_str = today_iso.replace("-", "")
        exported_now = []

        et_tz = ZoneInfo("America/New_York")
        today_et = datetime.now(et_tz).date()

        # Issue #279: skip the entire export sweep on closed-market days
        # (weekends + CME holidays). Otherwise the export tick fires at
        # "today 16:00 ET" on Saturday/Sunday/holiday, finds no new bars
        # since the prior session close, and emits a junk Ralph Bar
        # Export Short Telegram for every active instrument plus writes
        # a stale parquet under today's date. `is_trading_day` is already
        # used by apex.py + main.py for backtest math; weekend- and CME-
        # holiday-aware.
        from src.utils.trading_calendar import is_trading_day
        if not is_trading_day(today_et):
            log.debug(
                "daily_bar_export_skipped_non_trading_day: date=%s", today_et,
            )
            return

        for instrument_id, strats in by_instr.items():
            if self._bars_exported_today.get(instrument_id) == today_iso:
                continue
            # Only export when every strategy on this instrument is flat AND
            # past its own session window. Active strategies still need their
            # IBKR buffer; orphaned strategies must NOT block other instruments.
            ready = all(
                s.session
                and not s.session.is_active()
                and (s.current_position == 0 or s.orphan_quarantined_at is not None)
                for s in strats
            )
            if not ready:
                continue

            # V4.1.18 (issue #96): Compute session end before the bars check so we
            # can apply the pre-session guard.  A restart at e.g. 8:51 ET satisfies
            # `not is_active()` (pre-session) but must NOT export yet — the session
            # hasn't run.  Comparing now_utc < session_end_utc is the reliable gate.
            max_end_et = max(
                (s.session.end_time for s in strats if s.session),
                default=_time_t(16, 0),
            )
            session_end_et = datetime.combine(today_et, max_end_et, tzinfo=et_tz)
            session_end_utc = session_end_et.astimezone(_tz.utc).replace(tzinfo=None)

            if datetime.utcnow() < session_end_utc:
                continue  # session not yet over — export deferred until after 4 PM ET

            try:
                bars = self.md_feed.get_bars(instrument_id, limit=2000)
                if bars is None or bars.empty:
                    # Marking-as-attempted for the no-bars case happens in the
                    # `finally` below (issue #1845: single ownership of the
                    # once-per-day invariant).
                    log.warning("daily_bar_export_no_bars: instrument=%s", instrument_id)
                    continue

                # V4.1.17: Compute expected session end in naive UTC for comparison.
                # Bars index is naive UTC (see ibkr_feed._bar_to_dict → tzinfo stripped).
                #
                # Issue #911: on CME equity-index early-close days (~11/yr — MLK,
                # Presidents, Memorial, Juneteenth, day-before/of July 4, Labor,
                # Thanksgiving, Black Friday, Christmas Eve) Globex halts ~13:00 ET,
                # so the last bar legitimately lands hours short of the strategy's
                # nominal 16:00 ET session end. Without clamping, that fires a
                # futile ~3h gap-fill against a halted market plus a false
                # 'Bar Export Short' Telegram. Clamp the expected end to the
                # actual early close for the date; get_early_close() returns None
                # on normal days (zero behaviour change) or if pmc is unavailable.
                # A REAL feed drop BEFORE the early close still shorts the clamped
                # threshold, so genuine subscription failures remain detected.
                effective_session_end_utc = session_end_utc
                try:
                    from src.utils.trading_calendar import get_early_close
                    # PER-PRODUCT clamp: pass the instrument root so the correct
                    # product calendar is used. A single equity calendar would
                    # clamp gold/crude/treasury seats earlier than their real
                    # halt and silently swallow genuine feed-drop shorts (#911).
                    early_close = get_early_close(
                        today_et, instrument_id.split(".")[0]
                    )
                    if early_close is not None:
                        early_close_utc = early_close.astimezone(_tz.utc).replace(
                            tzinfo=None
                        )
                        if early_close_utc < effective_session_end_utc:
                            effective_session_end_utc = early_close_utc
                            log.info(
                                "daily_bar_export_early_close_clamp: instrument=%s "
                                "date=%s nominal_end=%s clamped_end=%s",
                                instrument_id, today_et, session_end_utc,
                                effective_session_end_utc,
                            )

                    # Issue #1845: products whose REGULAR day session ends before
                    # the strategy-derived session end (grains close 14:20 ET
                    # vs the default RTH 16:00 ET) can never have bars past
                    # their close — clamp so complete data does not read as a
                    # permanent ~101-minute "short". Unmapped roots return None
                    # (safe direction: never clamp).
                    from src.utils.trading_calendar import get_regular_close
                    regular_close = get_regular_close(
                        today_et, instrument_id.split(".")[0]
                    )
                    if regular_close is not None:
                        regular_close_utc = regular_close.astimezone(
                            _tz.utc
                        ).replace(tzinfo=None)
                        if regular_close_utc < effective_session_end_utc:
                            effective_session_end_utc = regular_close_utc
                            log.info(
                                "daily_bar_export_regular_close_clamp: "
                                "instrument=%s date=%s nominal_end=%s "
                                "clamped_end=%s",
                                instrument_id, today_et, session_end_utc,
                                effective_session_end_utc,
                            )
                except Exception as ec_err:  # noqa: BLE001 — never break the export
                    log.debug(
                        "daily_bar_export_session_clamp_skipped: instrument=%s "
                        "date=%s error=%s", instrument_id, today_et, str(ec_err),
                    )

                completeness_threshold = effective_session_end_utc - timedelta(minutes=5)

                last_bar = bars.index.max()

                if last_bar < completeness_threshold:
                    # Buffer is short — attempt one-shot gap fill before writing.
                    gap_start = last_bar.to_pydatetime() + timedelta(minutes=1)
                    log.warning(
                        "daily_bar_export_gap_detected: instrument=%s last_bar=%s "
                        "expected_end=%s — fetching gap",
                        instrument_id, last_bar, effective_session_end_utc,
                    )
                    # V4.1.29 (issue #159): chunked retry — partial recovery
                    # beats none. 1h chunks ride well under IB's 86400 S limit
                    # and let one bad chunk leave neighbors intact.
                    await self.md_feed.fetch_gap_bars(
                        instrument_id, gap_start, max_chunk_hours=1,
                    )
                    bars = self.md_feed.get_bars(instrument_id, limit=2000)
                    if not bars.empty:
                        last_bar = bars.index.max()

                # Final completeness assertion — log + buffer for rollup if still short.
                # V4.1.41 / issue #252 H3: route through the per-tick rollup
                # buffer instead of firing an immediate per-instrument
                # Telegram. The buffer is flushed once at the end of this
                # export-tick by `_flush_bar_export_short_rollup` — ONE
                # Telegram listing all affected instruments, 60-min dedup on
                # the combined-list signature.
                if last_bar < completeness_threshold:
                    gap_minutes = int((effective_session_end_utc - last_bar).total_seconds() / 60)
                    log.warning(
                        "daily_bar_export_short: instrument=%s last_bar=%s "
                        "expected_end=%s gap_minutes=%d",
                        instrument_id, last_bar, effective_session_end_utc, gap_minutes,
                    )
                    self._buffer_bar_export_short(instrument_id, last_bar, gap_minutes)

                symbol = instrument_id.split(".")[0]
                filepath = export_dir / f"{today_str}_{symbol}.parquet"
                bars.to_parquet(filepath)
                exported_now.append(symbol)
                log.debug(
                    "daily_bar_exported: instrument=%s bars=%d first=%s last=%s",
                    instrument_id, len(bars), bars.index[0], bars.index[-1],
                )

                # Issue #370 (Option A): snapshot the SAME in-memory bar buffer
                # we just wrote to parquet into PG `live_bars` (ON CONFLICT DO
                # UPDATE). This aligns the audit's "live bar" source with what
                # signal-eval actually saw (md_feed.get_bars() == the parquet
                # source), zeroing the bar_drift_analyzer false-positive cluster
                # (issue #366/#370). AUDIT-ONLY: does not touch trading; the
                # snapshot writer is itself try/except-guarded so it can never
                # crash this export or the executor.
                try:
                    self.md_feed.snapshot_md_feed_to_live_bars(instrument_id)
                except Exception as snap_err:
                    log.warning(
                        "live_bars_snapshot_call_failed: instrument=%s error=%s",
                        instrument_id, str(snap_err),
                    )
            except Exception as e:
                log.warning("daily_bar_export_failed: instrument=%s error=%s", instrument_id, str(e))
                # Issue #1845: fail LOUD, not silent — the day's parquet is
                # lost and the post-market audit will have a hole. One alert
                # per instrument-day (the finally below marks the attempt).
                await self._notify_bar_export_failed(instrument_id, e)
            finally:
                # Issue #1845: attempted-once-per-day invariant. A failure
                # ABOVE (e.g. the parquet write) previously left this
                # instrument unmarked, so the main loop re-attempted the
                # export every ~tick — re-fetching a futile gap fill from
                # IBKR and re-firing the rollup alert ~2000x/hour for the
                # rest of the evening (7,760 fires in 2 days). Every failure
                # mode is now bounded to ONE attempt + ONE alert per day;
                # tomorrow's export slot recovers naturally.
                self._bars_exported_today[instrument_id] = today_iso

        if exported_now:
            log.info(
                "daily_bars_exported: count=%d symbols=%s date=%s path=%s",
                len(exported_now), ",".join(sorted(exported_now)), today_str, str(export_dir),
            )

        # V4.1.41 / issue #252 H3: flush the per-tick bar-export-short buffer.
        # Emits at most ONE Telegram per export tick listing all affected
        # instruments; no-op if nothing got buffered. Schedule rather than
        # await so the export loop never blocks on Telegram I/O.
        if self._bar_export_short_pending:
            asyncio.ensure_future(self._flush_bar_export_short_rollup())

    async def _heartbeat_loop(self) -> None:
        """Liveness guardian — heartbeat log + main-loop stall watchdog ONLY.

        Split from feed recovery (PR #623; the two were one _watchdog_loop task)
        so that NO recovery await — IB-socket resubscribe OR DB-backed dark
        check — can ever freeze the heartbeat. The per-loop `executor_heartbeat`
        log is what the external issue #203 heartbeat watchdog reads to decide
        whether ralph-live is alive; coupling it to recovery I/O let a hung IB
        Gateway socket SIGTERM-loop the executor (2026-06-15: 3 restarts/40min).
        This loop awaits ONLY asyncio.sleep and otherwise does sync work, so it
        cannot hang on feed/DB I/O. Main-loop (trading) liveness is still tracked
        via _last_loop_iteration and enforced by the stall watchdog below.
        """
        while self.running:
            try:
                loop = asyncio.get_running_loop()
                scheduled = loop.time()
                await asyncio.sleep(30)
                lag_ms = max(0.0, (loop.time() - scheduled - 30.0) * 1000.0)
                self._event_loop_lag_ms = lag_ms

                # Heartbeat: touch IBKR bars (sync) to keep the event loop warm
                # + log loop_age so the external #203 watchdog sees liveness.
                for s in self.strategies:
                    try:
                        _ = self.md_feed.get_bars(s.instrument_id, limit=1)
                    except Exception:
                        pass
                stall_seconds = _time_mod.monotonic() - self._last_loop_iteration
                try:
                    timing = getattr(self, "_loop_timing", None)
                    timing_fields = timing.heartbeat_fields() if timing is not None else {
                        "active_phase": None, "active_phase_age_seconds": 0.0,
                    }
                except Exception:
                    timing_fields = {"active_phase": None, "active_phase_age_seconds": 0.0}
                try:
                    audit = getattr(self, "_containment_audit", None)
                    audit_health = audit.health() if audit is not None else {
                        "pending": 0, "next_sequence": 0, "losses": {},
                    }
                except Exception:
                    audit_health = {"pending": 0, "next_sequence": 0, "losses": {}}
                log.info(
                    "executor_heartbeat: strategies=%d loop_age=%.0fs event_loop_lag_ms=%.1f "
                    "active_phase=%s active_phase_age=%.1fs timing_completed=%d timing_slow_retained=%d "
                    "position_read_count=%d position_read_seconds=%.3f slowest_phase=%s "
                    "slowest_strategy=%s timing_overflow=%s containment_epoch=%s containment_sequence=%d "
                    "containment_last_completed_sequence=%d containment_pending=%d containment_losses=%s",
                    len(self.strategies), stall_seconds, self._event_loop_lag_ms,
                    timing_fields["active_phase"], timing_fields["active_phase_age_seconds"],
                    timing_fields.get("completed_passes", 0), timing_fields.get("slow_passes_retained", 0),
                    timing_fields.get("position_read_count", 0), timing_fields.get("position_read_seconds", 0.0),
                    timing_fields.get("slowest_phase"), timing_fields.get("slowest_strategy"),
                    timing_fields.get("timing_overflow", {}), audit_health.get("epoch"),
                    audit_health.get("next_sequence", 0), audit_health.get("last_completed_sequence", 0),
                    audit_health.get("pending", 0), audit_health.get("losses", {}),
                )

                # PR #623: surface a feed-recovery loop that has itself hung. It
                # no longer restarts the executor, so it must not fail silently.
                # Detection only (sync log) — keeps this loop free of any await
                # that could itself hang.
                if self._last_recovery_iteration:
                    _rec_age = _time_mod.monotonic() - self._last_recovery_iteration
                    if _rec_age > _RECOVERY_STALL_WARN_SECONDS:
                        # Throttle to once per warn-interval so a real recovery
                        # outage doesn't relog/repage every 30s.
                        _now_m = _time_mod.monotonic()
                        if _now_m - self._recovery_stall_last_alert >= _RECOVERY_STALL_WARN_SECONDS:
                            self._recovery_stall_last_alert = _now_m
                            log.error(
                                "recovery_loop_stalled: age=%.0fs (>%ds) — feed "
                                "recovery paused; heartbeat unaffected",
                                _rec_age, _RECOVERY_STALL_WARN_SECONDS,
                            )
                            # Page WITHOUT awaiting — keep this loop hang-proof.
                            asyncio.ensure_future(
                                self._notify_recovery_loop_stalled(_rec_age)
                            )

                # Watchdog: detect main loop stall
                if stall_seconds > self._watchdog_stall_limit:
                    log.error(
                        "WATCHDOG: main loop stalled for %.0fs (limit=%ds) — "
                        "sending SIGTERM for graceful shutdown. strategies=%d",
                        stall_seconds, self._watchdog_stall_limit,
                        len(self.strategies),
                    )
                    # V4.1.35 (issue #203): Mark this kill as watchdog-initiated
                    # BEFORE sending SIGTERM so _graceful_shutdown() can exit
                    # non-zero — otherwise systemd's `Restart=on-failure`
                    # treats the clean exit as operator-requested and never
                    # restarts (10h zombie window observed 2026-05-08).
                    self._watchdog_initiated_kill = True
                    # V4.1.8: SIGTERM first for graceful IBKR disconnect
                    os.kill(os.getpid(), signal.SIGTERM)
                    # If still alive after 12s, SIGKILL as fallback
                    await asyncio.sleep(12)
                    log.error("WATCHDOG: graceful shutdown failed — SIGKILL")
                    os.kill(os.getpid(), signal.SIGKILL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("heartbeat_error: %s", str(e))

    async def _feed_recovery_loop(self) -> None:
        """Feed recovery — stale-bar resubscribe, stuck-reconnect alerting, and
        dark-instrument detection/recovery. Split from the heartbeat (PR #623)
        so an await that hangs here pauses ONLY recovery, never the liveness
        heartbeat. _last_recovery_iteration is stamped at the top of each cycle
        so _heartbeat_loop can surface a stalled recovery loop.
        """
        while self.running:
            try:
                await asyncio.sleep(30)
                # Stamp at the TOP so only a true hang (an await that never
                # returns) grows the age; a transient exception that loops still
                # re-stamps next cycle and won't trip the stalled-recovery alert.
                self._last_recovery_iteration = _time_mod.monotonic()

                # V4.1.5: Check for stale IBKR bar subscriptions and resubscribe.
                # keepUpToDate can silently stop delivering updates — without this,
                # bars go stale and no signals are generated for hours.
                # V4.1.9: Skip during CME maintenance only (17:00–18:00 ET) — futures
                # halt bar delivery for that hour. All other hours (including overnight)
                # should be monitored; subscription drops before open leave strategies
                # running on stale data through the entire pre-open warmup window.
                # V4.1.29 (issue #159): per-instrument cooldown so a feed-wide stuck
                # set doesn't fire `resubscribe_instrument` every 30s on the same
                # instruments and thrash IB Gateway. Defaults to 300s, overridable
                # via settings.ralph_watchdog_resubscribe_cooldown_seconds.
                try:
                    _et_tz = ZoneInfo("America/New_York")
                    _now_et = datetime.now(_et_tz)
                    _in_maintenance = 17 <= _now_et.hour < 18  # CME daily maintenance 5–6 PM ET
                    if not _in_maintenance:
                        stale = self.md_feed.get_stale_instruments(max_age_seconds=300)
                        if stale:
                            from src.config import get_settings
                            _settings = get_settings()
                            _cooldown = int(getattr(
                                _settings, "ralph_watchdog_resubscribe_cooldown_seconds", 300,
                            ))
                            if not hasattr(self, "_watchdog_resubscribe_last_at"):
                                self._watchdog_resubscribe_last_at: dict[str, float] = {}
                            _now_mono = _time_mod.monotonic()
                            log.warning(
                                "ibkr_stale_bars_detected: instruments=%s — resubscribing",
                                ",".join(stale),
                            )
                            for instrument_id in stale:
                                _last = self._watchdog_resubscribe_last_at.get(instrument_id, 0.0)
                                _age = _now_mono - _last
                                if _last and _age < _cooldown:
                                    log.debug(
                                        "ibkr_watchdog_resubscribe_cooldown: instrument=%s remaining=%.0fs",
                                        instrument_id, _cooldown - _age,
                                    )
                                    continue
                                await self._recover_stale_instrument(instrument_id)
                except Exception as e:
                    log.error("ibkr_staleness_check_error: %s", str(e))

                # #571 Ask #2: stale-tick PREVENTION (NT data-health). Detect a
                # FROZEN NT sim-master feed (NT tick clock old while IBKR is live)
                # and fire an observe-only alarm BEFORE a stale fill is booked.
                # Wrapped so a failure here never breaks feed recovery.
                try:
                    await self._check_stale_ticks()
                except Exception as e:
                    log.error("stale_tick_check_error: %s", str(e))
                try:
                    await self._refresh_canonical_feed_health()
                except Exception as e:
                    log.error("canonical_feed_health_watchdog_failed: %s", str(e))

                # V4.1.10: Stuck-reconnect detection and alerting.
                # The IBKRFeed's own self-healing (auto-restart gateway at 5
                # consecutive failures) handles recovery. The watchdog's job
                # here is human visibility: page once when the feed goes down,
                # page once when it recovers. See incident 2026-04-10 where
                # 22 hours of "ibkr_reconnecting" went undetected.
                try:
                    await self._check_ibkr_stuck_state()
                except Exception as e:
                    log.error("ibkr_stuck_check_error: %s", str(e))

                # issue #448: dark-instrument watchdog — DETECTION + RECOVERY.
                # Throttled to ~5 min and fully guarded so a watchdog bug can
                # never disrupt the heartbeat, the resubscribe path, or the
                # trading loop. Catches the duplicate-bar / dropped-subscription
                # dark mode that get_stale_instruments (keyed on the feed's own
                # tracked set) misses, and (Layer 2) drives a cooldown-gated
                # resubscribe to recover it — not just alert.
                try:
                    _dw_mono = _time_mod.monotonic()
                    if _dw_mono - self._dark_watch_last_check >= 300:
                        self._dark_watch_last_check = _dw_mono
                        await self._check_dark_instruments()
                except Exception as e:
                    log.error("dark_watchdog_error: %s", str(e))

                # issue #888: feed-wide-blackout escalation. When EVERY instrument
                # that should be delivering data (enabled non-bench strategy with an
                # active session) is dark simultaneously and per-instrument
                # resubscribe has provably not restored it, force a full IB reconnect
                # (the in-process ralph-live-restart equivalent). Gated on
                # cme_globex_open so it never fires during a legitimate closure
                # (weekend/overnight/holiday early-close). Fully guarded so a bug
                # here can never disrupt the heartbeat or the trading loop.
                try:
                    await self._check_feed_wide_blackout()
                except Exception as e:
                    log.error("feed_wide_blackout_check_error: %s", str(e))

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("recovery_loop_error: %s", str(e))

    async def stop(self) -> None:
        """Stop the execution loop."""
        self.running = False
        await self.md_feed.stop()
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        if self._feed_recovery_task:
            self._feed_recovery_task.cancel()
        if self._md_feed_task:
            self._md_feed_task.cancel()
        for task in list(getattr(self, "_copy_reconcile_tasks", set())):
            task.cancel()

        for task in list(getattr(self, "_post_close_follower_check_tasks", set())):
            task.cancel()

        for task in getattr(self, "_eval_settlement_tasks", {}).values():
            task.cancel()
        if self.ct_client:
            await self.ct_client.close()
        await self.client.close()
        log.info("executor_stopped")


async def start_executor():
    """Entry point for starting the live trading executor."""
    from src.config import get_settings

    settings = get_settings()
    tick_interval = getattr(settings, "ralph_live_tick_interval_ms", 1000)
    max_positions = getattr(settings, "ralph_live_max_global_positions", 10)
    daily_limit = getattr(settings, "ralph_live_global_daily_loss_limit", 5000)
    broker = getattr(settings, "ralph_live_broker", "crosstrade")
    concurrent_dispatch = getattr(settings, "ralph_live_concurrent_dispatch", True)

    executor = StrategyExecutor(
        tick_interval_ms=tick_interval,
        global_max_positions=max_positions,
        global_daily_loss_limit=daily_limit,
        broker=broker,
        concurrent_dispatch=concurrent_dispatch,
    )
    log.info("executor_dispatch_mode: concurrent=%s", concurrent_dispatch)

    await executor.run()
