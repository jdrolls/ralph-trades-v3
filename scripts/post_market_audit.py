#!/usr/bin/env python3
"""
PostMarketCheck audit script — compares live trades vs backtested signals.

Usage:
    cd ~/live/ralph-trades-v3/engine
    source .venv/bin/activate
    python ../scripts/post_market_audit.py [--date YYYY-MM-DD] [--run-backtests]

Default mode: log-based classification using executor logs + DB (~5 seconds).
--run-backtests: also generates backtest signals for each strategy to enable
    full A/B/C/D/E/F/G/H divergence classification (bounded scheduled job).

Output: Structured report on stdout, categorizing each strategy's divergence.
"""
from __future__ import annotations

import sys
import os
import re
import math
import argparse
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime, date, timedelta, time as dtime, timezone
from collections import defaultdict, Counter
from collections.abc import Mapping, MutableMapping

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import pytz
from sqlalchemy import bindparam, text

from src.config import MINI_INSTRUMENT_MAP
from src.database.connection import SyncSessionLocal
from src.live.canary_signal_evidence import PROCESS_COMMIT as AUDIT_SOURCE_COMMIT
from src.tradovate.instrument_identity import canonical_ibkr_instrument_id
import execution_fidelity_evidence as fidelity_evidence
import execution_fill_drift as fill_drift
from src.live.signal_evidence import (
    build_source_window_receipt,
    build_strategy_snapshot,
    source_bars_from_dataframe,
)
from live_bar_source_contract import (
    AuditBar,
    FreshExactLiveAttestation,
    SourceSelectionRequest,
    reconcile_cache_daily_live,
    select_exact_live_bars,
)
from single_frame_price_sanity import (
    assess_frozen_tick_frames,
    assess_single_frame_prices,
    build_frozen_tick_findings,
    build_single_frame_findings,
    format_single_frame_alert_cohort,
    print_frozen_tick_frames,
    print_single_frame_sanity,
)
from notify import notify  # noqa: E402
# NOTE: src.strategies and src.core.apex are lazy-imported inside
# generate_signals_for_strategy() — only loaded when --run-backtests is passed.

ET = pytz.timezone("America/New_York")
MT = pytz.timezone("America/Denver")  # Issue #312 — MT-local civil-day windows
RESAMPLE_AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
TF_OFFSET = {"1m": "1min", "2m": "2min", "5m": "5min", "10m": "10min", "15m": "15min", "30m": "30min", "60m": "60min"}
TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}

# Audit parquet files are named from an instrument root (for example, ``NQ``
# from ``NQ.v.0``). Restrict that root to the repository's established ASCII
# futures-symbol form before it reaches a filesystem path.
_AUDIT_PARQUET_SYMBOL_RE = re.compile(r"^[A-Za-z0-9]+$")
_READER_ERROR_MAX_CHARS = 240


def _sanitize_line_text(value, *, limit: int = _READER_ERROR_MAX_CHARS) -> str:
    """Return bounded, single-line text safe for machine-readable audit output."""
    text = str(value)
    # Include CR/LF, tabs, ASCII controls, C1 controls, and Unicode line
    # separators. Collapse runs so an exception cannot inject a second marker.
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", text)
    text = " ".join(text.split())
    if len(text) > limit:
        return f"{text[:max(0, limit - 3)]}..."
    return text


def _format_reader_error(prefix: str, exc_or_detail) -> str:
    """Preserve error type/detail without allowing line-oriented output injection."""
    if isinstance(exc_or_detail, BaseException):
        detail = f"{type(exc_or_detail).__name__}: {exc_or_detail}"
    else:
        detail = str(exc_or_detail)
    return _sanitize_line_text(f"{prefix}: {detail}")


def _audit_parquet_paths(symbol: str, target_date: date) -> tuple[str, str]:
    """Build audit parquet paths only for a single safe symbol path component."""
    if not isinstance(symbol, str) or not _AUDIT_PARQUET_SYMBOL_RE.fullmatch(symbol):
        raise ValueError("unsafe instrument symbol for audit parquet path")
    return (
        f"data/nt_exports/cache/{symbol}_stitched.parquet",
        f"data/daily_bars/{target_date.strftime('%Y%m%d')}_{symbol}.parquet",
    )


def strategy_execution_base(strategy) -> str:
    """Return the broker instrument root this current strategy actually trades.

    This positional-row helper mirrors executor hydration and dispatch.  The
    executor hydrates ``float(row.contract_size or 1.0)``; therefore absent,
    None, and falsy numeric sizes execute as one full contract.  Fractional
    mapped instruments route to their micro only if their rounded micro
    quantity is positive.  Every other path must have a positive ``int(size)``
    dispatch quantity to own an audit slot.
    """
    try:
        instrument_id = strategy[2]
    except (IndexError, TypeError):
        return ""
    if not instrument_id:
        return ""
    try:
        raw_contract_size = strategy[5]
    except (IndexError, TypeError):
        raw_contract_size = None
    try:
        contract_size = float(raw_contract_size or 1.0)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not math.isfinite(contract_size):
        return ""

    execution_instrument = instrument_id
    if instrument_id in MINI_INSTRUMENT_MAP and contract_size < 1.0:
        try:
            mini_qty = int(round(contract_size * 10))
        except (ValueError, OverflowError):
            return ""
        if mini_qty <= 0:
            return ""
        execution_instrument = MINI_INSTRUMENT_MAP[instrument_id]
    else:
        try:
            dispatch_qty = int(contract_size)
        except (ValueError, OverflowError):
            return ""
        if dispatch_qty <= 0:
            return ""
    return _instrument_contract_root(execution_instrument)


def _instrument_contract_root(value) -> str:
    """Normalize persisted IDs and NinjaTrader contract strings to a root.

    The executor stores the contract it actually submitted, which may be a
    Ralph ID (``MYM.v.0``), a spaced NinjaTrader contract (``MYM SEP26`` or
    ``YM 09-26``), or the compact NinjaTrader form (``MYMU6``).  Keep this
    normalization at the audit boundary so historical routing remains stable
    when a winner or live-strategy configuration is subsequently edited.
    """
    if value is None:
        return ""
    symbol = str(value).strip().split()[0] if str(value).strip() else ""
    if not symbol:
        return ""
    symbol = symbol.split(".")[0].upper()
    # Compact NT symbols append the one-letter futures month code and one or
    # two year digits (MYMU6, MESZ26).  Spaced contracts were reduced above.
    return re.sub(r"[FGHJKMNQUVXZ]\d{1,2}$", "", symbol)

# Absolute upper bound on the COMPOUND-coincidence window (#683). The mapping /
# timing tolerance scales as 3×base_tf, which is correct for PAIRING a drifted
# signal with its execution. But the compound-coincidence signature ("the
# executor missed a real BT signal AND emitted an extra at NEARLY THE SAME
# instant") needs an ABSOLUTE small window — at 3×15m = 2700s (45 min) an
# over-firing drift strategy trivially has an unmapped live within window of any
# unmapped BT purely by trade density, not compound badness. 180s matches the
# execution_verify pairing tolerance and the "nearly the same time" semantic;
# genuine same-bar double-fires stay covered by the clustered-extras gate.
COMPOUND_COINCIDENCE_MAX_SECS = 180
NT_PHANTOM_MATCH_TOLERANCE_SECS = 30
NT_RACE_MATCH_TOLERANCE_SECS = 60
NT_EXIT_CLOSE_TOLERANCE_SECS = 60
# The Grid export formats timestamps only to whole seconds while the webhook
# persists NT's sub-second timestamp.  A physical-persistence match therefore
# uses the source second as a half-open [second, second+1s) bucket.
NT_PERSISTENCE_MATCH_TOLERANCE_SECS = 1

# C_FLAT_GATE / grid signature: a seat whose signal-only BT count exceeds live's by this
# factor is a grid/HFT strategy where live holds one position and can't re-enter at every
# grid level (max_positions / position-holding), NOT a risk-gate throttle. This is (1) the
# threshold classify_divergence uses to label C_FLAT_GATE, and (2) the gate that scopes the
# #895 max_positions position-window model so every non-grid seat stays byte-identical.
C_FLAT_GATE_BT_LIVE_RATIO = 10

# Strategy types whose live-vs-BT divergence is CONFIRMED data-source drift
# (#301/#309): razor-edge EMA-crossover families where sub-tick IBKR-feed vs
# parquet differences flip crossovers and HTF bull/bear state. For these ONLY,
# an OPPOSITE-action compound coincidence is an EMA whipsaw, not an executor
# bug, so the compound counter applies the mapper's action-direction guard
# (same-action only). For every OTHER type the guard stays OFF — an
# opposite-direction over-fire there (e.g. a stale-signal executor bug) must
# still surface loudly as F_BUG, not be silently downgraded to drift (#700
# masking-hole guard). Extend only as a type is empirically confirmed as drift.
DRIFT_PRONE_STRATEGY_TYPES = frozenset({"trend_mtf"})

# --- Category groupings for the audit summary rollup (issue #761 Workstream B) ---
# Benign-by-design BT-vs-live differences fold into ONE "matched + acceptable
# variance" subtotal and NEVER into the findings tally:
#   - A_MATCH               perfect fidelity
#   - B_DATA_SOURCE         bar-boundary timing / stateful re-entry skip drift (|BT-Live|<=2, no real flip)
#   - B_DATA_SOURCE_DRIFT   trend_mtf EMA extras (isolated/distributed) + executor-faithful flips (#694)
#   - C_FLAT_GATE           live session-end flatten / HFT churn suppression (expected)
#   - D_RISK_GATE           live risk-manager suppressed entries (expected; never a bug)
#   - E_DEDUP               reserved benign class
#   - G_DATA_QUALITY        market-data unavailable (data quality, not an executor bug)
#   - LIVE_NO_BT            log-only mode, no backtest comparison performed
# FINDING_CATS require operator attention (real execution-logic bugs / suppression
# divergence). NEEDS_REVIEW_CATS are surfaced separately — neither matched nor a
# confirmed finding. These frozensets are the single source of truth for the rollup;
# the per-category ⚠/blank marker logic in main() stays unchanged.
ACCEPTABLE_VARIANCE_CATS = frozenset({
    "A_MATCH",
    "B_COPY_TRADE_VARIANCE",
    "B_DATA_SOURCE",
    "B_DATA_SOURCE_DRIFT",
    "C_FLAT_GATE",
    "D_RISK_GATE",
    "E_DEDUP",
    "G_DATA_QUALITY",
    "LIVE_NO_BT",
})
FINDING_CATS = frozenset({
    "F_COPY_TRADE_PNL_DIVERGENCE",
    "F_BUG_PHANTOM_TRADES",
    "F_BUG_DIRECTION_MISMATCH",
    "F_BUG_EXTRA_TRADES",
    "I_SUPPRESSION_DIVERGENCE",
})
NEEDS_REVIEW_CATS = frozenset({
    "G_DATA_QUALITY_DEGRADED",
    "G_EXECUTION_OUTCOME_DEGRADED",
    "H_PARAMETER_RACE",
    "UNKNOWN",
    "ERROR",
    "J_SEAT_NO_LIVE_ACCOUNT",
})
CATEGORY_ROSTER = (
    "A_MATCH",
    "B_COPY_TRADE_VARIANCE",
    "B_DATA_SOURCE",
    "B_DATA_SOURCE_DRIFT",
    "C_FLAT_GATE",
    "D_RISK_GATE",
    "E_DEDUP",
    "F_COPY_TRADE_PNL_DIVERGENCE",
    "F_BUG_PHANTOM_TRADES",
    "F_BUG_DIRECTION_MISMATCH",
    "F_BUG_EXTRA_TRADES",
    "G_DATA_QUALITY",
    "G_DATA_QUALITY_DEGRADED",
    "G_EXECUTION_OUTCOME_DEGRADED",
    "H_PARAMETER_RACE",
    "I_SUPPRESSION_DIVERGENCE",
    "J_SEAT_NO_LIVE_ACCOUNT",
    "LIVE_NO_BT",
    "UNKNOWN",
    "ERROR",
)

COPY_TRADE_WINDOW_PADDING_SECS = 120
COPY_TRADE_EXTENDED_WINDOW_PADDING_SECS = 300
COPY_TRADE_PNL_TOLERANCE_DOLLARS = 1.0

# Issue #1413 — a paired source/mirror leg whose prices disagree by more than this many
# DOLLARS (price delta x instrument point value) is a price-FRAME divergence, not copy
# slippage. Real copy slippage on these seats is <=1-2 ticks; the 2026-07-31 GC seat
# booked 3.9-7.4 points ($390-$740) per leg against a mirror that filled every leg.
COPY_TRADE_PRICE_FRAME_DIVERGENCE_USD = 100.0

# Point value per full price point. Used only by the post-market copy-trade
# parity audit when reconstructing mirror P&L from nt_executions.
#
# SINGLE SOURCE OF TRUTH: this map must mirror
# ``ApexPhaseSimulator.INSTRUMENT_CONFIG[root]["point_value"]`` (engine/src/core/apex.py)
# exactly — same roots, same values. A root missing here (the #1191 bug: the entire
# rates/currency complex — ZT/ZN/ZB/ZF/UB, 6E/6B/6C/6A/6J, SR3, QM, ... — was absent)
# makes ``reconstruct_copy_trade_mirror_pnl`` return $0.00 + a "missing point value"
# warning, which force-flags a spurious F_COPY_TRADE_PNL_DIVERGENCE finding. The
# ``test_copy_trade_point_value_map_matches_apex_instrument_config`` drift-guard
# enforces this parity at test time (loud failure if apex adds a root or a value
# drifts) without importing the heavy apex module into the money-path runtime.
COPY_TRADE_POINT_VALUE_BY_ROOT = {
    # Index futures
    "ES": 50.0,
    "MES": 5.0,
    "NQ": 20.0,
    "MNQ": 2.0,
    "YM": 5.0,
    "MYM": 0.5,
    "RTY": 50.0,
    "M2K": 5.0,
    # Energy
    "CL": 1000.0,
    "MCL": 100.0,
    "NG": 10000.0,
    "MNG": 100.0,
    "QM": 500.0,
    # Metals
    "GC": 100.0,
    "MGC": 10.0,
    "SI": 5000.0,
    "SIL": 1000.0,
    "HG": 25000.0,
    "PL": 50.0,
    # Rates (2Y/5Y/10Y notes, 30Y bonds, SOFR) — #1191: were entirely missing
    "ZT": 2000.0,
    "ZF": 1000.0,
    "ZN": 1000.0,
    "ZB": 1000.0,
    "UB": 1000.0,
    "SR3": 2500.0,
    # Currencies
    "6E": 125000.0,
    "M6E": 10000.0,
    "6B": 62500.0,
    "M6B": 6250.0,
    "6A": 100000.0,
    "M6A": 10000.0,
    "6C": 100000.0,
    "6J": 12500000.0,
    "6S": 125000.0,
    # Agriculture — #1362: ZC/ZS added to apex's INSTRUMENT_CONFIG (were missing there
    # entirely, causing every ZC/ZS winner to permanently error-defer); mirrored here
    # per the same #1191 parity contract this map documents above.
    "ZC": 50.0,
    "ZS": 50.0,
}


def summarize_category_rollup(categories: dict) -> dict:
    """Roll per-category strategy counts into three buckets for the audit summary
    (issue #761 Workstream B). Benign feed-drift and live safety-gate categories
    fold into ``acceptable_variance`` and never into ``findings``.

    ``categories`` maps category-name -> list of strategy dicts. Unknown keys are
    ignored (never silently counted as a finding). Returns a dict with integer
    subtotals: ``acceptable_variance``, ``findings``, ``needs_review``.
    """
    bucket_by_cat = {}
    for cat in ACCEPTABLE_VARIANCE_CATS:
        bucket_by_cat[cat] = "acceptable_variance"
    for cat in NEEDS_REVIEW_CATS:
        bucket_by_cat[cat] = "needs_review"
    for cat in FINDING_CATS:
        bucket_by_cat[cat] = "findings"

    # Supplemental copy-trade categories can coexist with the primary A-H row.
    # Count each strategy once, at the highest-precedence bucket it reached.
    precedence = {"acceptable_variance": 1, "needs_review": 2, "findings": 3}
    bucket_by_strategy_id = {}
    for cat, rows in (categories or {}).items():
        bucket = bucket_by_cat.get(cat)
        if bucket is None:
            continue
        for row in rows or []:
            strategy_id = row.get("id") if isinstance(row, dict) else None
            if strategy_id is None:
                continue
            current = bucket_by_strategy_id.get(strategy_id)
            if current is None or precedence[bucket] > precedence[current]:
                bucket_by_strategy_id[strategy_id] = bucket

    counts = Counter(bucket_by_strategy_id.values())

    return {
        "acceptable_variance": counts.get("acceptable_variance", 0),
        "findings": counts.get("findings", 0),
        "needs_review": counts.get("needs_review", 0),
    }


def _normalize_to_utc(df: pd.DataFrame) -> pd.DataFrame:
    """Force a bar frame's scalar timestamp index to tz-aware UTC.

    Parquet readers may represent an empty frame with ``RangeIndex``.  Normalize
    that case to an empty ``DatetimeIndex`` too: later session-bound comparisons
    must remain timestamp comparisons rather than invoking NumPy's unsupported
    integer-array-versus-``Timestamp`` ordering.
    """
    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex):
        if df.empty:
            df = df.copy()
            df.index = pd.DatetimeIndex([], tz="UTC")
            return df
        raise ValueError("bar frame index must be a DatetimeIndex")
    if idx.tz is None:
        df.index = idx.tz_localize("UTC")
    else:
        df.index = idx.tz_convert("UTC")
    return df


def load_combined_data(symbol: str, target_date: date) -> pd.DataFrame:
    """Combine parquet cache + daily bar export, handling tz alignment.

    V4.1.16: Made defensive so that whenever the day-of daily_bars/ file exists,
    its bars actually reach the strategy. Pre-V4.1.16 a tz mismatch between the
    stitched cache (tz-aware UTC) and the executor's exported daily bars
    (sometimes tz-naive ET) silently filtered the day's bars out, producing
    BT_DATA_STALE for every strategy on 2026-04-22 even though 6 daily files
    were present.
    """
    cache_path, daily_path = _audit_parquet_paths(symbol, target_date)

    cache = pd.read_parquet(cache_path) if os.path.exists(cache_path) else pd.DataFrame()
    daily = pd.read_parquet(daily_path) if os.path.exists(daily_path) else pd.DataFrame()

    cache = _normalize_to_utc(cache)
    daily = _normalize_to_utc(daily)

    if daily.empty:
        return cache
    if cache.empty:
        return daily

    # Drop overlapping bars (prefer cache for older bars; daily wins past cache end).
    daily = daily[daily.index > cache.index[-1]]
    if daily.empty:
        return cache
    common = [c for c in cache.columns if c in daily.columns]
    return pd.concat([cache[common], daily[common]])


""" #1661 intentionally lives entirely in this audit module: it reads the executor ledger but never changes execution. """


def _load_cache_and_daily_frames(symbol: str, target_date: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load the two parquet inputs separately so reconciliation precedes selection."""
    cache_path, daily_path = _audit_parquet_paths(symbol, target_date)
    cache = pd.read_parquet(cache_path) if os.path.exists(cache_path) else pd.DataFrame()
    daily = pd.read_parquet(daily_path) if os.path.exists(daily_path) else pd.DataFrame()
    return _normalize_to_utc(cache), _normalize_to_utc(daily)


def _frame_to_audit_bars(frame: pd.DataFrame, *, source: str) -> list[AuditBar]:
    """Losslessly map a normalized parquet frame into the contract's comparison shape."""
    if frame is None or frame.empty:
        return []
    required = ("Open", "High", "Low", "Close", "Volume")
    missing = [name for name in required if name not in frame.columns]
    if missing:
        raise ValueError(f"{source} missing OHLCV columns: {', '.join(missing)}")
    bars = []
    for timestamp, row in frame.iterrows():
        ts = _to_utc_timestamp(timestamp).to_pydatetime()
        bars.append(AuditBar(
            bar_start_utc=ts,
            open=float(row["Open"]), high=float(row["High"]), low=float(row["Low"]),
            close=float(row["Close"]), volume=int(row["Volume"]),
        ))
    return bars


def _live_bars_dataframe(live_bars) -> pd.DataFrame:
    """Map attested contract bars back to the exact pre-resample dataframe shape."""
    rows = [
        {"Open": bar.bar.open, "High": bar.bar.high, "Low": bar.bar.low,
         "Close": bar.bar.close, "Volume": bar.bar.volume}
        for bar in live_bars
    ]
    index = pd.DatetimeIndex([bar.bar.bar_start_utc for bar in live_bars])
    return pd.DataFrame(rows, index=index)


def read_exact_live_bars(db, query):
    """Read only exact, bounded live_bars rows; no identity expansion or writes.

    The explicit aliases are the persisted schema contract.  Keeping the mapping
    here prevents a positional row or driver-specific type from becoming a
    silent last-write-wins conversion at the audit boundary.
    """
    rows = db.execute(text("""
        SELECT instrument_id, timeframe, bar_start_utc, open, high, low, close,
               volume, captured_at, executor_version
        FROM live_bars
        WHERE instrument_id = :instrument_id
          AND timeframe = :timeframe
          AND bar_start_utc >= :session_start_utc
          AND bar_start_utc < :session_end_utc
        ORDER BY bar_start_utc ASC
    """), {
        "instrument_id": query.instrument_id,
        "timeframe": query.timeframe,
        "session_start_utc": query.session_start_utc,
        "session_end_utc": query.session_end_utc,
    }).fetchall()
    mapped = []
    names = (
        "instrument_id", "timeframe", "bar_start_utc", "open", "high", "low",
        "close", "volume", "captured_at", "executor_version",
    )
    for row in rows:
        values = getattr(row, "_mapping", None)
        mapped.append(dict(values) if values is not None else dict(zip(names, row)))
    return mapped


def _source_receipt_metadata(reconciliation) -> dict:
    """Expose every source gap and value conflict without choosing a winner."""
    conflicts = [receipt for receipt in reconciliation.receipts if receipt.disagreement_fields]
    missing = [receipt for receipt in reconciliation.receipts if receipt.missing_sources]

    def _receipt(receipt) -> dict:
        return {
            "bar_start_utc": receipt.bar_start_utc.isoformat(),
            "fields": list(receipt.disagreement_fields),
            "missing_sources": list(receipt.missing_sources),
        }

    return {
        "status": reconciliation.status.value,
        "receipt_count": len(reconciliation.receipts),
        "missing_source_receipt_count": len(missing),
        "missing_source_receipts": [_receipt(receipt) for receipt in missing],
        "conflicts": [_receipt(receipt) for receipt in conflicts],
    }


def _combine_cache_daily(cache: pd.DataFrame, daily: pd.DataFrame) -> pd.DataFrame:
    """Keep the established cache-first selection after explicit equality proof."""
    if cache.empty:
        return daily.copy()
    if daily.empty:
        return cache.copy()
    # Identical overlap remains cache-owned; only non-overlapping daily tail is appended.
    tail = daily[~daily.index.isin(cache.index)]
    return pd.concat([cache, tail]).sort_index()


def _session_reconciliation_frame(
    frame: pd.DataFrame,
    session_start_utc: datetime,
    session_end_utc: datetime,
) -> pd.DataFrame:
    """Return only bars that can participate in the target-session proof.

    The stitched cache intentionally carries months of historical context for
    strategy signal generation. Daily and exact-live sources carry only the
    target session. Reconciling the whole cache against those session-scoped
    sources manufactures hundreds of thousands of ``missing_sources`` receipts
    per strategy. At the current enabled population that expanded the audit to
    roughly 16 GB and prevented it completing.

    Keep the full frame for the later backtest, but constrain the three-source
    equality proof to the exact session all three sources are able to describe.
    """
    if frame.empty:
        return frame
    start = pd.Timestamp(session_start_utc)
    end = pd.Timestamp(session_end_utc)
    if frame.index.tz is None:
        start = start.tz_localize(None)
        end = end.tz_localize(None)
    return frame[(frame.index >= start) & (frame.index < end)]


def _mark_live_bar_source_degraded(metadata: dict, source_error: str) -> str:
    """Retain a single-line live-bar source failure beyond category selection."""
    safe_error = _sanitize_line_text(source_error)
    metadata["live_bar_source_degraded"] = True
    metadata["live_bar_source_error"] = safe_error
    attestation = metadata.get("live_attestation") or {}
    metadata["live_bar_source_reason"] = attestation.get("reason", "unavailable")
    return safe_error


def _format_live_bar_degraded_marker(items: list[dict]) -> str:
    """Render the parser-facing live-bar degradation marker as exactly one line."""
    ids = sorted({item["id"] for item in items})
    reasons = sorted({
        _sanitize_line_text(item.get("live_bar_source_error") or "unavailable")
        for item in items
    })
    return (
        "AUDIT_LIVE_BAR_DEGRADED=true "
        f"strategies={ids} reason={'; '.join(reasons)}"
    )


def _format_raw_bar_source_provenance(item: Mapping[str, object]) -> str | None:
    """Render source provenance without allowing reader text to add audit lines."""
    source = item.get("source_metadata")
    if not isinstance(source, Mapping):
        return None
    attestation = source.get("live_attestation")
    if not isinstance(attestation, Mapping):
        attestation = {}
    selected = _sanitize_line_text(source.get("selected_source") or "none")
    reason = _sanitize_line_text(
        attestation.get("reason", source.get("reader_error", "not_checked"))
    )
    source_error = source.get("live_bar_source_error")
    source_error_part = (
        f" source_error={_sanitize_line_text(source_error)}"
        if source_error else ""
    )
    return (
        f"  strategy_id={item['id']} selected={selected} "
        f"live_attestation={_sanitize_line_text(attestation.get('status', 'not_checked'))} "
        f"reason={reason}{source_error_part}"
    )


def prepare_audit_bar_source(db, strategy, target_date: date, *, as_of_utc=None) -> tuple[pd.DataFrame | None, dict, str | None]:
    """Reconcile cache/daily/live and select an audit-only raw source.

    Daily/cache remain preferred.  An attested exact live sequence replaces the
    target-session segment only when the daily export is absent. Any conflicting
    overlapping OHLCV stays visible and blocks selection. Daily/cache retains
    source precedence when it is valid, but any unavailable or unattested exact
    live evidence is retained as explicit audit degradation.
    """
    instrument_id = str(strategy[2])
    live_instrument_id = canonical_ibkr_instrument_id(instrument_id)
    symbol = instrument_id.split(".")[0]
    metadata = {
        "selected_source": None,
        "instrument_id": instrument_id,
        "live_instrument_id": live_instrument_id,
    }
    try:
        cache, daily = _load_cache_and_daily_frames(symbol, target_date)
        # Keep the source-selection boundary typed even when a caller/test
        # injects a raw frame rather than using the parquet loader.
        cache = _normalize_to_utc(cache)
        daily = _normalize_to_utc(daily)
        from src.live.session import get_session_config
        session = get_session_config(
            strategy[8] if len(strategy) > 8 else None,
            strategy[9] if len(strategy) > 9 else None,
            strategy[10] if len(strategy) > 10 else None,
            instrument=instrument_id,
        )
        request = SourceSelectionRequest(
            # Mirror executor hydration exactly.  Winners may retain a bare DB
            # identity such as ``ZS`` while the executor subscribes, evaluates,
            # and records bars under the supported feed key ``ZS.v.0``.  This is
            # still one exact source identity; it is not a root/sibling search.
            strategy_instrument_id=live_instrument_id,
            requested_live_instrument_id=live_instrument_id,
            target_session_date=target_date,
            timeframe="1m",
            session=session,
        )
        session_start_utc, session_end_utc = _session_bounds_utc(
            target_date, session
        )
        evidence = select_exact_live_bars(
            request,
            lambda query: read_exact_live_bars(db, query),
            as_of_utc=as_of_utc or datetime.now(timezone.utc),
            # Use this module's established session semantics directly.  The
            # contract default imports by module name, which is unsafe when the
            # audit is loaded through an importlib test/worker alias.
            session_bounds_resolver=_session_bounds_utc,
        )
        metadata["live_attestation"] = {
            "status": evidence.status.value,
            "reason": evidence.reason.value,
            "detail": _sanitize_line_text(evidence.detail),
            "exact_live_instrument_id": evidence.exact_live_instrument_id,
            "capture_provenance": {
                "bar_count": evidence.capture_provenance.bar_count,
                "first_bar_start_utc": str(evidence.capture_provenance.first_bar_start_utc),
                "last_bar_start_utc": str(evidence.capture_provenance.last_bar_start_utc),
                "earliest_captured_at": str(evidence.capture_provenance.earliest_captured_at),
                "latest_captured_at": str(evidence.capture_provenance.latest_captured_at),
                "executor_versions": list(evidence.capture_provenance.executor_versions),
            },
        }
        # A reader/DB failure means this audit cannot establish whether a live
        # source should have participated. Do not silently proceed on cache or
        # daily parquet as though the read never happened.
        if evidence.reason.value == "reader_failed":
            metadata["reader_error"] = _format_reader_error(
                "reader failure", evidence.detail
            )
            source_error = _mark_live_bar_source_degraded(
                metadata,
                _format_reader_error("exact live-bar reader failed", evidence.detail),
            )
            return None, metadata, source_error
        # Reconcile only the target-session slice. Historical cache rows remain
        # available below as signal-generation context, but are outside the
        # daily/live evidence contract and must not become missing-source receipt
        # objects (#1969).
        cache_session = _session_reconciliation_frame(
            cache, session_start_utc, session_end_utc
        )
        daily_session = _session_reconciliation_frame(
            daily, session_start_utc, session_end_utc
        )
        cache_bars = _frame_to_audit_bars(cache_session, source="cache")
        daily_bars = _frame_to_audit_bars(daily_session, source="daily")
        live_bars = [row.bar for row in evidence.bars]
        reconciliation = reconcile_cache_daily_live(cache_bars, daily_bars, live_bars)
        metadata["reconciliation"] = _source_receipt_metadata(reconciliation)
        if metadata["reconciliation"]["conflicts"]:
            source_error = _mark_live_bar_source_degraded(
                metadata,
                "cache/daily/live OHLCV disagreement; no source was merged or selected",
            )
            return None, metadata, source_error

        if not daily_session.empty:
            # Daily/cache retains precedence, but a failed live attestation is
            # still material audit evidence. Keep the valid legacy frame while
            # making the overall verdict PARTIAL rather than silently passing.
            if evidence.fresh_exact_live_attested is not FreshExactLiveAttestation.ATTESTED:
                _mark_live_bar_source_degraded(
                    metadata,
                    _sanitize_line_text(
                        "exact live-bar source unattested while daily/cache was selected: "
                        f"{evidence.reason.value}: {evidence.detail}"
                    ),
                )
            metadata["selected_source"] = "cache_daily_preferred"
            return _combine_cache_daily(cache, daily), metadata, None

        if evidence.fresh_exact_live_attested is not FreshExactLiveAttestation.ATTESTED:
            source_error = _mark_live_bar_source_degraded(
                metadata,
                _sanitize_line_text(
                    "daily parquet absent and exact live fallback is unattested: "
                    f"{evidence.reason.value}: {evidence.detail}"
                ),
            )
            return None, metadata, source_error
        live_frame = _live_bars_dataframe(evidence.bars)
        # Cache is context only; target-session truth is the exact attested
        # ledger.  Empty injected/read frames can carry RangeIndex, so avoid
        # comparing an integer index with a Timestamp before source selection.
        if cache.empty:
            context = cache.copy()
        else:
            context = cache[cache.index < pd.Timestamp(evidence.session_start_utc)]
        metadata["selected_source"] = "live_bars_attested_with_cache_context"
        metadata["live_attested_fallback"] = True
        return pd.concat([context, live_frame]).sort_index(), metadata, None
    except Exception as exc:
        metadata["reader_error"] = _format_reader_error("reader failure", exc)
        source_error = _mark_live_bar_source_degraded(
            metadata, _format_reader_error("audit live/cache/daily reader failed", exc)
        )
        return None, metadata, source_error


def _current_session_close(target_date: date, instrument_id: str | None = None) -> datetime:
    """Return the expected close, clamped to a mapped product's regular close."""
    close = ET.localize(datetime.combine(target_date, dtime(16, 0)))
    if instrument_id:
        from src.utils.trading_calendar import CBOT_GRAIN_ROOTS, get_regular_close
        root = instrument_id.split(".")[0].upper()
        if root in CBOT_GRAIN_ROOTS:
            regular_close = get_regular_close(target_date, root)
            if regular_close is not None:
                close = min(close, regular_close.astimezone(ET))
    return close.astimezone(pytz.utc)


def _previous_trading_session_close(target_date: date, instrument_id: str | None = None) -> datetime:
    # Weekend audits still compare against the most recent Friday close.
    days_back = {0: 3, 5: 1, 6: 2}.get(target_date.weekday(), 1)
    previous_session_date = target_date - timedelta(days=days_back)
    return _current_session_close(previous_session_date, instrument_id)


def _check_bar_freshness(
    df_1m: pd.DataFrame, target_date: date, instrument_id: str | None = None,
) -> tuple[str, str | None]:
    """V4.1.36: classify combined-bar freshness for signal-comparison routing."""
    if df_1m.empty:
        return "STALE", "No bars loaded"

    last_bar = df_1m.index[-1]
    current_session_close = _current_session_close(target_date, instrument_id)
    previous_session_close = _previous_trading_session_close(target_date, instrument_id)
    if getattr(last_bar, "tzinfo", None) is None:
        current_session_close = current_session_close.replace(tzinfo=None)
        previous_session_close = previous_session_close.replace(tzinfo=None)

    # IBKR 1m bars are open-timestamped; 10 minutes matches the executor/export slack.
    stale_threshold = current_session_close - timedelta(minutes=10)
    if last_bar >= stale_threshold:
        return "OK", None

    previous_session_threshold = previous_session_close - timedelta(minutes=10)
    gap_minutes = (current_session_close - last_bar).total_seconds() / 60.0
    if last_bar >= previous_session_threshold:
        return (
            "DEGRADED",
            f"today's IBKR bars stale ({gap_minutes:.0f}m short of session close); "
            f"signal comparison ran on prior-session bars (last bar {last_bar})",
        )

    hours_short = (current_session_close - last_bar).total_seconds() / 3600.0
    return (
        "STALE",
        f"last bar {last_bar} is {hours_short:.1f}h before session close ({current_session_close})",
    )


def _to_utc_timestamp(ts) -> pd.Timestamp:
    out = pd.Timestamp(ts)
    if out.tzinfo is None:
        return out.tz_localize("UTC")
    return out.tz_convert("UTC")


def _session_bounds_utc(target_date: date, session) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Return one continuous session segment; reject grain windows spanning closures."""
    start_et = ET.localize(datetime.combine(target_date, session.start_time))
    end_date = (
        target_date + timedelta(days=1)
        if session.start_time > session.end_time
        else target_date
    )
    end_et = ET.localize(datetime.combine(end_date, session.end_time))
    instrument = getattr(session, "instrument", None)
    from src.utils.trading_calendar import CBOT_GRAIN_ROOTS, get_regular_close
    root = (instrument or "").split(".")[0].upper()
    if root in CBOT_GRAIN_ROOTS:
        regular_close = get_regular_close(target_date, root)
        grain_close = regular_close.astimezone(ET) if regular_close else None
        grain_close_time = grain_close.time() if grain_close else None
        if (
            start_et.date() == target_date
            and session.start_time >= dtime(9, 30)
            and grain_close_time is not None
            and session.start_time < grain_close_time
        ):
            # The grain RTH closes at 14:20 ET. Clamp the executor's standard
            # 16:00 RTH expectation to this product close, while preserving any
            # shorter configured session.
            grain_reopen = ET.localize(datetime.combine(target_date, dtime(20, 0)))
            if end_et > grain_reopen:
                raise ValueError("grain audit session spans multiple market segments")
            if end_et > grain_close:
                end_et = grain_close
            if end_et <= start_et:
                raise ValueError("grain session has no open RTH segment")
        elif (
            start_et.date() == target_date
            and session.start_time >= dtime(20, 0)
            and end_date == target_date
            and session.end_time > session.start_time
        ):
            # Same-day part of the overnight segment, e.g. 20:00-23:00 ET.
            pass
        elif (
            start_et.date() == target_date
            and session.start_time >= dtime(20, 0)
            and end_date == target_date + timedelta(days=1)
            and session.end_time <= dtime(8, 45)
        ):
            # A narrow overnight window contained in the continuous grain
            # Globex segment is auditable. Any other overnight/custom window
            # may cross the 08:45-09:30 or 14:20-20:00 closures and fails closed.
            pass
        else:
            raise ValueError("grain audit session spans multiple or closed market segments")
    return pd.Timestamp(start_et.astimezone(pytz.utc)), pd.Timestamp(end_et.astimezone(pytz.utc))


def _signal_is_live_entryable(signal_time, session, base_tf: str, *,
                              multi_timeframe: bool = False) -> bool:
    """Mirror executor entryability for a signal bar — EXACTLY the executor's predicate.

    #2180: the executor refuses a signal whose backtest ENTRY bar is outside the
    session (``_signal_entry_in_session``, mirroring the selection backtest's
    ``mask_signals_to_entry_session``): ``can_enter`` at the signal's 1m scan bar
    + 60s. This used to probe the bucket CLOSE (label + base_tf), which agrees for
    1m but is one minute early for a single-TF HTF bucket (label + tf + 60s), so an
    intentionally refused near-cutoff 2m/5m signal was booked as a missed entry.
    The probe and scan-offset mapping are imported from the executor so the two
    cannot drift. ``can_enter`` errors still raise here (the executor fails closed;
    the audit must stay loud rather than silently dropping an expected entry).
    """
    from src.live.executor import _signal_entry_probe, _signal_scan_offset_minutes

    probe = _signal_entry_probe(
        _to_utc_timestamp(signal_time),
        scan_offset_minutes=_signal_scan_offset_minutes(
            base_tf, multi_timeframe=multi_timeframe),
    )
    return bool(session.can_enter(probe))


def reference_entry_prices(entries, frame_1m: pd.DataFrame, entry_offset_bars: int) -> list[dict]:
    """#1901 D: backtester reference entry price for each signal entry.

    Mirrors ``vectorized.py``: a signal labelled at 1m index ``i`` enters at
    ``opens[i + entry_offset_bars]`` (before modeled slippage). A signal with no
    executable bar, or whose label is absent from the frame, gets ``None`` —
    unavailable, never a guessed price.
    """
    out = []
    index = frame_1m.index if frame_1m is not None else pd.Index([])
    opens = frame_1m["Open"] if frame_1m is not None and "Open" in frame_1m else None
    for entry in entries or []:
        ref_price = ref_time = None
        try:
            loc = index.get_loc(entry["time"])
        except (KeyError, TypeError, ValueError):
            loc = None
        if isinstance(loc, (int,)) and opens is not None:
            target = loc + int(entry_offset_bars)
            if 0 <= target < len(index):
                value = opens.iloc[target]
                if value is not None and not pd.isna(value):
                    ref_price = float(value)
                    ref_time = index[target]
        out.append({
            "time": entry["time"],
            "action": entry["action"],
            "reference_price": ref_price,
            "reference_time": ref_time,
        })
    return out


def generate_signals_for_strategy(
    strategy_type_id,
    instrument_id,
    parameters,
    target_date,
    session_start: dtime | None = None,
    session_end: dtime | None = None,
    trading_days: str | None = None,
    raw_frame: pd.DataFrame | None = None,
    source_is_fresh_attested: bool = False,
    reference_out: dict | None = None,
):
    """Run strategy.generate_signals() on combined data, return live-entryable session entries.

    Lazy-imports src.strategies — only runs when --run-backtests is passed.

    #1901 D: when ``reference_out`` is a dict it receives
    ``{"entry_offset_bars", "entries"}`` where ``entries`` carry the backtester's
    reference entry price/time for each returned entry. The returned entry dicts
    themselves are unchanged (they feed persisted evidence bundles).
    """
    from src.strategies import get_strategy  # lazy import for performance
    from src.backtest.signal_align import align_signals_to_1m

    symbol = instrument_id.split(".")[0]
    strategy = get_strategy(strategy_type_id)
    params = parameters.copy()
    params.pop("contract_size", None)
    base_tf = params.get("base_timeframe", "1m")

    df_1m = raw_frame.copy() if raw_frame is not None else load_combined_data(symbol, target_date)
    if df_1m.empty:
        return None, f"No data for {symbol}"
    df_1m = _normalize_to_utc(df_1m).sort_index()
    if not df_1m.index.is_unique:
        return None, "BT_DATA_STALE: selected raw source has duplicate timestamps"

    # The live fallback is independently attested by exact session coverage and
    # row-aligned capture provenance; do not reclassify it with the legacy fixed
    # RTH-close freshness probe (which cannot represent custom sessions).
    freshness_status, freshness_reason = (
        ("OK", None) if source_is_fresh_attested else _check_bar_freshness(
            df_1m, target_date, instrument_id
        )
    )
    if freshness_status == "STALE":
        return None, f"BT_DATA_STALE: {freshness_reason}"
    if freshness_status not in {"OK", "DEGRADED"}:
        return None, f"BT_DATA_STALE: unexpected freshness status {freshness_status}"

    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1
    if is_mtf:
        data = {"1m": df_1m}
        for tf in strategy.required_timeframes:
            if tf == "1m":
                continue
            offset = TF_OFFSET.get(tf)
            if offset:
                data[tf] = df_1m.resample(offset).agg(RESAMPLE_AGG).dropna()
    elif base_tf != "1m":
        offset = TF_OFFSET.get(base_tf)
        if offset:
            data = df_1m.resample(offset).agg(RESAMPLE_AGG).dropna()
            if len(data) < 50:
                return None, "Insufficient bars after resample"
        else:
            data = df_1m
    else:
        data = df_1m

    try:
        signals = strategy.generate_signals(data, params)
    except Exception as e:
        return None, f"Signal generation failed: {e}"

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    from src.live.session import get_session_config  # lazy import: only --run-backtests

    session = get_session_config(
        session_start, session_end, trading_days, instrument=instrument_id
    )
    session_start_dt, session_end_dt = _session_bounds_utc(target_date, session)

    if signals.index.tz is None:
        session_start_dt = session_start_dt.tz_localize(None)
        session_end_dt = session_end_dt.tz_localize(None)

    # Mirror the live executor's entryability boundary, not just the broad
    # session window: the executor refuses a signal whose backtest entry bar
    # (scan bar + 60s, #2180 — the same predicate as the selection mask) fails
    # SessionConfig.can_enter(), and a signal is only knowable once its
    # base-timeframe bucket has completed. A 16:00 ET RTH bar (and the final no-new-entry window before it)
    # is therefore not a live-tradeable missed entry; including it false-flags
    # F_BUG_EXTRA_TRADES when live correctly stops opening new positions near the
    # close (#685/#686).
    #
    # #823: the broad-window LOWER bound must key off the signal bar's CLOSE, not
    # its start-label. A base-tf bar is labelled at its START (left-labelled
    # resample), but the signal is only actionable — and the executor only enters
    # (signal_close) — once the bar CLOSES (start + base_tf). A bar that STARTS one
    # bucket before session open yet CLOSES at/after open is a legitimate live
    # entry, which _signal_is_live_entryable (below, evaluated at the executor's
    # entry probe: scan bar + 60s, #2180) already confirms. Comparing the start-label directly against session_start_dt
    # dropped that boundary bar BEFORE the precise entryability check could keep
    # it, yielding a false BT=0 and mislabelling a legitimately-executed live trade
    # as F_BUG_PHANTOM_TRADES (strat 227 stoch_pop MGC 2026-07-01: the day's only
    # signal was the 13:15 UTC bar closing at 13:30 = RTH open). Pad the lower
    # bound by one base-tf bucket and let _signal_is_live_entryable make the precise
    # entry-bar decision. The UPPER bound is unchanged — the near-close trim above
    # is intentional (#685/#686).
    tf_lower_pad = pd.Timedelta(minutes=TF_MINUTES.get(base_tf, 1))
    broad_session = signals[
        (signals.index >= session_start_dt - tf_lower_pad)
        & (signals.index < session_end_dt)
    ]
    entryable_mask = [
        _signal_is_live_entryable(ts, session, base_tf, multi_timeframe=is_mtf)
        for ts in broad_session.index
    ]
    session_signals = broad_session.loc[entryable_mask]

    entries = []
    for ts in session_signals.index:
        row = session_signals.loc[ts]
        if row.get("entry_long", False):
            entries.append({"time": ts, "action": "Buy"})
        elif row.get("entry_short", False):
            entries.append({"time": ts, "action": "Sell"})

    if reference_out is not None:
        reference_out["entry_offset_bars"] = entry_offset_bars
        reference_out["entries"] = reference_entry_prices(entries, df_1m, entry_offset_bars)

    # V4.1.36: degraded mode still returns entries so signal comparison can run.
    if freshness_status == "DEGRADED":
        return entries, f"BT_DATA_DEGRADED: {freshness_reason}"
    return entries, None


def load_live_data(db, target_date):
    """Load enabled seats plus seats with same-day stop or trading evidence.

    All time filters use America/Denver (MT) civil-day windows via
    `AT TIME ZONE 'America/Denver'`. Dora postgres runs in UTC, so a naive
    `::date = CURRENT_DATE` cast loses the MT business day for evening or
    overnight audit runs (feedback_postgres_tz_cast_date_trap.md).

    The bench cohort (sim_accounts.role = 'bench') is returned separately
    so the signal-parity step (issue #312) can exclude bench strategies
    from HARD alerts and Category I findings — bench seats are paper
    forward-tests, not execution-fidelity-critical.
    """
    # MT-local civil day → UTC bounds. timedelta(days=1) is safe across DST
    # because the resulting boundaries are still strict half-open ordinals
    # against UTC-stamped rows; we only lose/gain ≤1h of fringe coverage
    # twice a year, which post_market reruns naturally absorb.
    mt_start = MT.localize(datetime.combine(target_date, dtime.min))
    mt_end = MT.localize(datetime.combine(target_date + timedelta(days=1), dtime.min))
    start_dt = mt_start.astimezone(pytz.utc).replace(tzinfo=None)
    end_dt = mt_end.astimezone(pytz.utc).replace(tzinfo=None)

    # field [4] is the EFFECTIVE BROKER ACCOUNT, not sa.name. CrossTrade and
    # NinjaTrader execute/report fills under sim_accounts.broker_account_name
    # when that override is set (e.g. sa.name='SimCT-Apex-3' but the broker
    # account is 'SimCT-Apex3' — the deliberate, load-bearing CrossTrade-routing
    # override; do NOT "fix" the name itself). Keying NT-exec / CrossTrade-
    # position matching on raw sa.name misses every override account and emits
    # false PHANTOM_DB_FILL / unreconciled RACE_FILL_MISS findings (issue #563:
    # 5 false phantoms on sid 243, 2026-06-10). COALESCE resolves the override.
    strat_rows = db.execute(text("""
        SELECT ls.id, w.strategy_type_id, w.instrument_id, w.parameters::text,
               COALESCE(sa.broker_account_name, sa.name), ls.contract_size,
               ls.daily_loss_limit, ls.max_drawdown,
               ls.session_start, ls.session_end, ls.trading_days, sa.role,
               ls.max_positions, w.id AS winner_id, w.run_id AS winner_run_id,
               ls.sim_account_id
        FROM live_strategies ls
        JOIN winners w ON ls.winner_id = w.id
        JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE ls.is_enabled = true
           OR EXISTS (
               SELECT 1 FROM live_strategy_operator_events oe
               WHERE oe.live_strategy_id = ls.id AND oe.action = 'disable'
                 AND oe.created_at >= :start AND oe.created_at < :end_dt
           )
           OR EXISTS (
               SELECT 1 FROM eval_auto_transitions eat
               WHERE eat.source = 'executor_protective_take'
                 AND (eat.sim_account_id = ls.sim_account_id
                      OR (eat.sim_account_id IS NULL AND eat.trigger_strategy_id = ls.id))
                 AND eat.triggered_at < :end_dt
                 AND ls.created_at AT TIME ZONE 'UTC' < :end_dt
                 AND ls.created_at AT TIME ZONE 'UTC' <= COALESCE(
                     CASE WHEN eat.state IN ('passed', 'reconciled_below_target')
                          THEN eat.passed_at
                          WHEN eat.state IN ('released_below_target', 'flatten_failed')
                          THEN eat.completed_at ELSE NULL END,
                     :end_dt)
                 AND (eat.state NOT IN ('passed', 'released_below_target',
                                        'reconciled_below_target', 'flatten_failed')
                      OR COALESCE(
                          CASE WHEN eat.state IN ('passed', 'reconciled_below_target')
                               THEN eat.passed_at
                               ELSE eat.completed_at END, :end_dt) >= :start)
           )
           OR EXISTS (
               SELECT 1 FROM live_positions lp
               WHERE lp.live_strategy_id = ls.id
                 AND lp.opened_at >= :start AND lp.opened_at < :end_dt
           )
           OR EXISTS (
               SELECT 1 FROM eval_auto_transitions graduation
               WHERE ls.id = ANY(graduation.disabled_strategy_ids)
                 AND graduation.passed_at >= :start
                 AND graduation.passed_at < :end_dt
           )
           OR EXISTS (
               SELECT 1 FROM live_orders lo
               WHERE lo.live_strategy_id = ls.id
                 AND lo.created_at >= :start AND lo.created_at < :end_dt
           )
        ORDER BY ls.id
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()
    # Carve role into a side-table; keep `strats` shape backward-compatible
    # so the existing loop indices [0]=id, [1]=strategy_type_id, etc. still
    # work without touching every call site.
    bench_strategy_ids: set[int] = set()
    strats = []
    for r in strat_rows:
        sid = int(r[0])
        role = r[11] if len(r) > 11 else None
        if isinstance(role, str) and role.strip().lower() == "bench":
            bench_strategy_ids.add(sid)
        strats.append(tuple(r[:16]))

    positions = db.execute(text("""
        SELECT lp.live_strategy_id, lp.quantity, lp.avg_entry_price, lp.realized_pnl,
               lp.opened_at, lp.closed_at,
               EXTRACT(EPOCH FROM (lp.closed_at - lp.opened_at)) as duration_secs,
               COALESCE(lp.entry_suspect, FALSE) AS entry_suspect,
               COALESCE(NULLIF(BTRIM(lp.effective_account), ''),
                        sa.broker_account_name, sa.name) AS effective_account,
               COALESCE(NULLIF(BTRIM(lp.contract_symbol), ''), w.instrument_id) AS instrument_id,
               UPPER(REGEXP_REPLACE(
                   SPLIT_PART(COALESCE(NULLIF(BTRIM(lp.contract_symbol), ''), w.instrument_id), ' ', 1),
                   '(\\..*|[FGHJKMNQUVXZ][0-9]{1,2})$', '', 'i'
               )) AS instrument_base,
               -- #2180: durable position id, appended LAST so positional consumers
               -- (p[0..10]) are unaffected; links a trade to its entry order chain.
               lp.id AS position_id
        FROM live_positions lp
        LEFT JOIN live_strategies ls ON lp.live_strategy_id = ls.id
        LEFT JOIN winners w ON ls.winner_id = w.id
        LEFT JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE lp.opened_at >= :start AND lp.opened_at < :end_dt
        ORDER BY lp.live_strategy_id, lp.opened_at
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()

    orders = db.execute(text("""
        SELECT lo.live_strategy_id, lo.status, lo.error_message, lo.created_at, lo.signal_reason,
               COALESCE(NULLIF(BTRIM(lo.effective_account), ''),
                        sa.broker_account_name, sa.name) AS effective_account,
               COALESCE(NULLIF(BTRIM(lo.contract_symbol), ''), w.instrument_id) AS instrument_id,
               UPPER(REGEXP_REPLACE(
                   SPLIT_PART(COALESCE(NULLIF(BTRIM(lo.contract_symbol), ''), w.instrument_id), ' ', 1),
                   '(\\..*|[FGHJKMNQUVXZ][0-9]{1,2})$', '', 'i'
               )) AS instrument_base,
               lo.avg_fill_price,
               lo.decision_fingerprint,
               -- A rejected retry that later fills is not a terminal rejection.
               -- Search siblings across day boundaries; the index on
               -- (live_strategy_id, decision_fingerprint) scopes this probe.
               CASE WHEN LOWER(BTRIM(lo.status)) IN ('reject', 'rejected')
                         AND lo.decision_fingerprint IS NOT NULL
                         AND NOT EXISTS (
                             SELECT 1 FROM live_orders sibling
                             WHERE sibling.live_strategy_id = lo.live_strategy_id
                               AND sibling.decision_fingerprint = lo.decision_fingerprint
                               AND (
                                   COALESCE(LOWER(BTRIM(sibling.status)), '') NOT IN ('reject', 'rejected')
                                   OR (sibling.created_at, sibling.id) > (lo.created_at, lo.id)
                               )
                         )
                    THEN TRUE ELSE FALSE END AS terminal_rejection
        FROM live_orders lo
        LEFT JOIN live_strategies ls ON lo.live_strategy_id = ls.id
        LEFT JOIN winners w ON ls.winner_id = w.id
        LEFT JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE lo.created_at >= :start AND lo.created_at < :end_dt
        ORDER BY lo.live_strategy_id, lo.created_at
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()

    return strats, positions, orders, bench_strategy_ids


# ---------------------------------------------------------------------------
# #1901 GAP-1: the reference strategy is the seat's FIRST persisted contract
# ---------------------------------------------------------------------------

REFERENCE_SOURCE_FIRST_CONTRACT = "first_contract"
REFERENCE_SOURCE_NO_CONTRACT = "current_winner (no frozen contract)"
REFERENCE_SOURCE_IDENTITY_DRIFT = "current_winner (frozen contract identity drift)"
REFERENCE_SOURCE_READ_FAILED = "current_winner (frozen contract read failed)"
FROZEN_CONTRACT_DRIFT = "frozen_contract_drift"


def _decode_params(raw) -> dict:
    if raw in (None, ""):
        return {}
    value = json.loads(raw) if isinstance(raw, str) else raw
    return dict(value) if isinstance(value, Mapping) else {}


def resolve_frozen_reference(strats, first_contracts) -> tuple[list, dict[int, dict]]:
    """Swap each seat's reference parameters (``s[3]``) for its FIRST persisted
    executable contract's parameters. Pure.

    * No contract → keep the current winner params, labelled
      ``REFERENCE_SOURCE_NO_CONTRACT``.
    * Contract for a different winner / strategy type / instrument → the
      frozen strategy cannot be replayed on this seat's current identity, so
      keep the current params, label ``REFERENCE_SOURCE_IDENTITY_DRIFT`` and
      report ``frozen_contract_drift`` (kind=identity). Never mixed.
    * Same identity, different parameters → reference = first-contract params
      and report ``frozen_contract_drift`` (kind=parameters) naming every key.
    """
    from src.live.execution_contract import canonical_json

    resolved: list = []
    info: dict[int, dict] = {}
    for s in strats:
        sid = int(s[0])
        first = (first_contracts or {}).get(sid)
        contract = first.get("contract") if isinstance(first, Mapping) else None
        if not isinstance(contract, Mapping):
            resolved.append(s)
            info[sid] = {"reference_source": REFERENCE_SOURCE_NO_CONTRACT, "drift": None}
            continue
        executable = contract.get("executable") or {}
        frozen = executable.get("strategy") or {}
        frozen_instrument = (executable.get("instrument") or {}).get("winner_instrument_id")
        base = {"first_contract_id": first.get("id"),
                "first_executable_hash": first.get("executable_hash"),
                "first_recorded_at": str(first.get("recorded_at"))}
        current_winner = str(s[13]) if len(s) > 13 and s[13] is not None else None
        identity = [
            (field, ref, cur) for field, ref, cur in (
                ("winner_id", frozen.get("winner_id"), current_winner),
                ("strategy_type_id", frozen.get("strategy_type_id"), s[1]),
                ("instrument_id", frozen_instrument, s[2]),
            ) if str(ref) != str(cur)
        ]
        if identity:
            resolved.append(s)
            info[sid] = {**base, "reference_source": REFERENCE_SOURCE_IDENTITY_DRIFT, "drift": {
                "kind": "identity",
                "changes": [{"key": f, "first": r, "current": c} for f, r, c in identity]}}
            continue
        frozen_params = _decode_params(frozen.get("parameters"))
        current_params = _decode_params(s[3])
        changed = sorted(
            key for key in set(frozen_params) | set(current_params)
            if key not in frozen_params or key not in current_params
            or canonical_json(frozen_params[key]) != canonical_json(current_params[key])
        )
        drift = None
        if changed:
            drift = {"kind": "parameters", "changes": [
                {"key": k, "first": frozen_params.get(k, "<missing>"),
                 "current": current_params.get(k, "<missing>")} for k in changed]}
            s = tuple(s[:3]) + (json.dumps(frozen_params, sort_keys=True),) + tuple(s[4:])
        resolved.append(s)
        info[sid] = {**base, "reference_source": REFERENCE_SOURCE_FIRST_CONTRACT, "drift": drift}
    return resolved, info


def load_frozen_reference(strats, session_factory=None) -> tuple[list, dict[int, dict]]:
    """Read first contracts (own read-only session) and resolve. Never raises:
    on any read failure every seat keeps its current params, labelled
    ``REFERENCE_SOURCE_READ_FAILED``."""
    ids = [int(s[0]) for s in strats]
    try:
        from src.live.execution_contract import load_first_contracts

        db = (session_factory or SyncSessionLocal)()
        try:
            firsts = load_first_contracts(db, ids)
        finally:
            db.close()
        return resolve_frozen_reference(strats, firsts)
    except Exception as exc:  # noqa: BLE001 - the audit must still run
        print(f"frozen_reference: {_format_reader_error('read failed', exc)}", file=sys.stderr)
        return list(strats), {sid: {"reference_source": REFERENCE_SOURCE_READ_FAILED, "drift": None}
                              for sid in ids}


def render_frozen_reference_lines(info: Mapping[int, Mapping]) -> list[str]:
    """Report section + additive ``AUDIT_FROZEN_REFERENCE_SUMMARY=`` marker.
    Not verdict-bearing: AUDIT_VERDICT / AUDIT_CAT_F_COUNT are untouched.

    Every DB-derived token (parameter keys/values, contract ids) is JSON-encoded
    and every line is single-line sanitized, so a crafted parameter key can
    never inject a second machine marker such as ``AUDIT_VERDICT=``.
    """
    def enc(value) -> str:
        return json.dumps(value, default=str, ensure_ascii=True, sort_keys=True)

    counts = Counter(str(item["reference_source"]) for item in info.values())
    drifted = {int(sid): item for sid, item in info.items() if item.get("drift")}
    lines = ["FROZEN EXECUTION REFERENCE (#1901) — reference = seat's first persisted contract"]
    for source, count in sorted(counts.items()):
        lines.append(f"  reference_source={source}: {int(count)} strategies")
    for sid in sorted(info):
        item = info[sid]
        if item["reference_source"] != REFERENCE_SOURCE_FIRST_CONTRACT and not item.get("drift"):
            lines.append(f"  Strategy {int(sid)}: reference_source={item['reference_source']}")
    for sid in sorted(drifted):
        item = drifted[sid]
        changes = "; ".join(
            f"key={enc(c['key'])}: first={enc(c['first'])} current={enc(c['current'])}"
            for c in item["drift"]["changes"])
        lines.append(
            f"  ⚠ {FROZEN_CONTRACT_DRIFT} Strategy {sid} kind={enc(item['drift']['kind'])} "
            f"reference_source={item['reference_source']} "
            f"first_contract_id={enc(item.get('first_contract_id'))} — {changes}")
    if not drifted:
        lines.append(f"  ✓ no {FROZEN_CONTRACT_DRIFT}")
    safe = [""] + [_sanitize_line_text(line, limit=4000) for line in lines]
    safe.append("AUDIT_FROZEN_REFERENCE_SUMMARY=" + json.dumps({
        "reference_sources": dict(sorted(counts.items())),
        FROZEN_CONTRACT_DRIFT: sorted(drifted),
    }, separators=(",", ":"), sort_keys=True, ensure_ascii=True))
    return safe


def print_frozen_reference(info: Mapping[int, Mapping]) -> None:
    try:
        for line in render_frozen_reference_lines(info):
            print(line)
    except Exception as exc:  # noqa: BLE001 - never block AUDIT_VERDICT
        print(f"frozen_reference: {_format_reader_error('render failed', exc)}", file=sys.stderr)


def hydrate_operator_disable_evidence(db, target_date, log_info):
    """Read committed operator actions and bound each disable by reactivation.

    The executor journal does not emit the synthetic operator-disable marker
    historically parsed here. The append-only operator ledger records the
    disable. The row-level live_strategies audit also records enable transitions:
    legacy enable paths did not always write an operator activation event.
    Both reads must succeed or the stop remains an unexplained audit gap.
    """
    start = MT.localize(datetime.combine(target_date, dtime.min)).astimezone(pytz.utc)
    end = MT.localize(
        datetime.combine(target_date + timedelta(days=1), dtime.min)
    ).astimezone(pytz.utc)
    rows = db.execute(text("""
        WITH disabled_assignments AS (
            SELECT live_strategy_id, min(created_at) AS first_disable_at
            FROM live_strategy_operator_events
            WHERE action = 'disable' AND created_at < :end_dt
            GROUP BY live_strategy_id
        ), action_history AS (
            SELECT live_strategy_id, action, created_at, id, 0 AS source_order
            FROM live_strategy_operator_events
            WHERE created_at < :end_dt
              AND action IN ('disable', 'activate_normal', 'activate_override', 'activate_direct')
            UNION ALL
            SELECT a.row_id AS live_strategy_id, 'activate_normal' AS action,
                   a.changed_at AT TIME ZONE 'UTC' AS created_at,
                   a.id, 1 AS source_order
            FROM live_strategies_audit a
            JOIN disabled_assignments d ON d.live_strategy_id = a.row_id
            WHERE a.changed_at >= (d.first_disable_at AT TIME ZONE 'UTC')
              AND a.changed_at < :end_utc_naive
              AND a.operation = 'UPDATE'
              AND a.changed_columns @> ARRAY['is_enabled']::text[]
              AND a.before_state->>'is_enabled' = 'false'
              AND a.after_state->>'is_enabled' = 'true'
        ), opening_action AS (
            SELECT DISTINCT ON (live_strategy_id)
                   live_strategy_id, action, created_at, id, source_order
            FROM action_history
            WHERE created_at < :start
            ORDER BY live_strategy_id, created_at DESC, source_order DESC, id DESC
        )
        SELECT live_strategy_id, action, created_at
        FROM (
            SELECT live_strategy_id, action, created_at, id, source_order FROM opening_action
            UNION ALL
            SELECT live_strategy_id, action, created_at, id, source_order
            FROM action_history
            WHERE created_at >= :start
        ) actions
        ORDER BY live_strategy_id, created_at, source_order, id
    """), {"start": start, "end_dt": end,
           "end_utc_naive": end.replace(tzinfo=None)}).fetchall()
    windows = defaultdict(list)
    open_starts = {}
    day_start = _ts_naive(start)
    for sid_raw, action, created_at in rows:
        sid = int(sid_raw)
        when = _ts_naive(created_at)
        if when < day_start:
            if action == "disable":
                # A prior-day stop is active from this session's first instant.
                # None is the explicit session-start sentinel in the window model.
                open_starts[sid] = None
            continue
        if action == "disable":
            open_starts.setdefault(sid, when)
        elif sid in open_starts:
            windows[sid].append((open_starts.pop(sid), when))
    for sid, when in open_starts.items():
        windows[sid].append((when, None))
    log_info["operator_disable_windows_by_strategy"] = dict(windows)
    log_info.setdefault("operator_disabled_strategy_ids", set()).update(windows)
    for sid, spans in windows.items():
        first = spans[0][0]
        if first is None:
            continue  # opening state is a session-start window, not a new cutoff
        by_reason = log_info.setdefault(
            "risk_gate_cutoff_ts_by_strategy_reason", defaultdict(dict)
        ).setdefault(sid, {})
        old = by_reason.get("operator_disable")
        if old is None or first < _ts_naive(old):
            by_reason["operator_disable"] = first


def hydrate_eval_lifecycle_evidence(db, target_date, log_info):
    """Use committed settlement state to bound eval stops if journal lines are lost."""
    start = MT.localize(datetime.combine(target_date, dtime.min)).astimezone(pytz.utc)
    end = MT.localize(
        datetime.combine(target_date + timedelta(days=1), dtime.min)
    ).astimezone(pytz.utc)
    rows = db.execute(text("""
        SELECT ls.id, ls.created_at AT TIME ZONE 'UTC' AS assignment_created_at,
               eat.triggered_at, eat.state, eat.completed_at, eat.passed_at
        FROM eval_auto_transitions eat
        JOIN live_strategies ls
          ON ls.sim_account_id = eat.sim_account_id
          OR (eat.sim_account_id IS NULL AND ls.id = eat.trigger_strategy_id)
        WHERE eat.source = 'executor_protective_take'
          AND eat.trigger_strategy_id IS NOT NULL
          AND eat.triggered_at < :end_dt
          AND ls.created_at AT TIME ZONE 'UTC' < :end_dt
          AND (eat.state NOT IN ('released_below_target',
                                 'reconciled_below_target', 'flatten_failed', 'passed')
               OR CASE WHEN eat.state IN ('passed', 'reconciled_below_target')
                       THEN eat.passed_at
                       ELSE eat.completed_at END IS NULL
               OR CASE WHEN eat.state IN ('passed', 'reconciled_below_target')
                       THEN eat.passed_at
                       ELSE eat.completed_at END > :start)
        ORDER BY ls.id, eat.triggered_at, eat.id
    """), {"start": start, "end_dt": end}).fetchall()
    durable = defaultdict(list)
    invalid_sids = set()
    day_start, day_end = _ts_naive(start), _ts_naive(end)
    for sid_raw, assignment_created_at, triggered_at, state, completed_at, passed_at in rows:
        sid = int(sid_raw)
        opened = max(_ts_naive(triggered_at), _ts_naive(assignment_created_at))
        if state in ("passed", "reconciled_below_target"):
            if passed_at is None:
                invalid_sids.add(sid)
                print(f"eval_lifecycle_evidence_incomplete: strategy {sid} lacks pass time",
                      file=sys.stderr)
                continue
            closed = _ts_naive(passed_at)
        elif state in ("released_below_target", "flatten_failed"):
            if completed_at is None:
                invalid_sids.add(sid)
                print(f"eval_lifecycle_evidence_incomplete: strategy {sid} lacks release time",
                      file=sys.stderr)
                continue
            closed = _ts_naive(completed_at)
        else:
            closed = None
        if closed is not None:
            if closed <= day_start:
                continue
            if closed < opened:
                continue  # assignment did not exist while this hold was active
        durable[sid].append((
            None if opened < day_start else opened,
            closed if closed is not None and closed < day_end else None,
        ))
    windows = log_info.setdefault("lifecycle_stop_windows_by_strategy", {})
    # A journal release positively bounds a stop. An unclosed journal marker
    # alone cannot establish that the hold persisted when durable state is
    # missing or malformed, so retain only bounded journal episodes.
    bounded_journal = {
        sid: [(opened, closed) for opened, closed in spans if closed is not None]
        for sid, spans in windows.items()
    }
    windows.clear()
    windows.update({sid: spans for sid, spans in bounded_journal.items() if spans})
    for sid in invalid_sids:
        durable.pop(sid, None)
    for sid, spans in durable.items():
        # A logged release can precede a delayed or stale durable state update.
        # In that conflict, stop explaining missing submissions at the earlier
        # release; a later unmatched signal must remain visible.
        bounded = bounded_journal.get(sid, [])
        safe_spans = []
        for opened, closed in spans:
            release_times = [journal_end for journal_start, journal_end in bounded
                             if (opened is None or _ts_naive(journal_end) > _ts_naive(opened))
                             and (closed is None or journal_start is None
                                  or _ts_naive(journal_start) < _ts_naive(closed))]
            if release_times:
                earliest_release = min(release_times, key=_ts_naive)
                if closed is None or _ts_naive(earliest_release) < _ts_naive(closed):
                    print(f"eval_lifecycle_release_conflict: strategy {sid} "
                          "journal release bounds durable hold", file=sys.stderr)
                    closed = earliest_release
            safe_spans.append((opened, closed))
        # A separate later journal episode may have no corresponding durable
        # row yet. Preserve it only when it is positively closed and does not
        # overlap a durable episode; an open journal marker stays untrusted.
        def overlaps(left, right):
            left_start = day_start if left[0] is None else _ts_naive(left[0])
            left_end = day_end if left[1] is None else _ts_naive(left[1])
            right_start = day_start if right[0] is None else _ts_naive(right[0])
            right_end = day_end if right[1] is None else _ts_naive(right[1])
            return left_start < right_end and right_start < left_end

        safe_spans.extend(
            journal for journal in bounded
            if not any(overlaps(journal, committed) for committed in safe_spans)
        )
        windows[sid] = sorted(dict.fromkeys(safe_spans),
                              key=lambda span: day_start if span[0] is None else _ts_naive(span[0]))
        log_info.setdefault("lifecycle_stop_strategy_ids", set()).add(sid)


def hydrate_graduation_disable_evidence(db, target_date, log_info):
    """Bound each monitor-disabled seat, without stopping later seats on its master."""
    start = MT.localize(datetime.combine(target_date, dtime.min)).astimezone(pytz.utc)
    end = MT.localize(
        datetime.combine(target_date + timedelta(days=1), dtime.min)
    ).astimezone(pytz.utc)
    rows = db.execute(text("""
        SELECT disabled.live_strategy_id, eat.passed_at, eat.state,
               eat.completed_at,
               (SELECT min(reactivation_at)
                FROM (
                    SELECT min(oe.created_at) AS reactivation_at
                    FROM live_strategy_operator_events oe
                    WHERE oe.live_strategy_id = disabled.live_strategy_id
                      AND oe.action IN ('activate_normal', 'activate_override', 'activate_direct')
                      AND oe.created_at > eat.passed_at
                    UNION ALL
                    SELECT min(a.changed_at AT TIME ZONE 'UTC') AS reactivation_at
                    FROM live_strategies_audit a
                    WHERE a.row_id = disabled.live_strategy_id
                      AND a.changed_at > (eat.passed_at AT TIME ZONE 'UTC')
                      AND a.operation = 'UPDATE'
                      AND a.changed_columns @> ARRAY['is_enabled']::text[]
                      AND a.before_state->>'is_enabled' = 'false'
                      AND a.after_state->>'is_enabled' = 'true'
                ) committed_reactivations) AS reactivated_at
        FROM eval_auto_transitions eat
        CROSS JOIN LATERAL unnest(eat.disabled_strategy_ids)
            AS disabled(live_strategy_id)
        WHERE eat.passed_at < :end_dt
          AND (eat.state <> 'reconciled_below_target'
               OR eat.completed_at IS NULL OR eat.completed_at > :start)
        ORDER BY disabled.live_strategy_id, eat.passed_at, eat.id
    """), {"start": start, "end_dt": end}).fetchall()
    spans = defaultdict(list)
    invalid_sids = set()
    day_start, day_end = _ts_naive(start), _ts_naive(end)
    for sid_raw, passed_at, state, completed_at, reactivated_at in rows:
        sid = int(sid_raw)
        opened = _ts_naive(passed_at)
        closes = []
        if state == "reconciled_below_target":
            if completed_at is None:
                invalid_sids.add(sid)
                print(f"graduation_evidence_incomplete: strategy {sid} lacks completion time",
                      file=sys.stderr)
                continue
            closes.append(_ts_naive(completed_at))
        if reactivated_at is not None:
            closes.append(_ts_naive(reactivated_at))
        closed = min(closes) if closes else None
        if closed is not None and closed < opened:
            invalid_sids.add(sid)
            print(f"graduation_evidence_incomplete: strategy {sid} closes before pass",
                  file=sys.stderr)
            continue
        if closed is not None and closed <= day_start:
            continue
        spans[sid].append((
            None if opened < day_start else opened,
            closed if closed is not None and closed < day_end else None,
        ))
    for sid in invalid_sids:
        spans.pop(sid, None)
    log_info["graduation_disable_windows_by_strategy"] = dict(spans)
    log_info.setdefault("lifecycle_stop_strategy_ids", set()).update(spans)


def hydrate_permissible_stop_evidence(session_factory, target_date, log_info):
    """Read independent ledgers in independent PostgreSQL transactions."""
    for hydrator, name in (
        (hydrate_operator_disable_evidence, "operator_disable"),
        (hydrate_eval_lifecycle_evidence, "eval_lifecycle"),
        (hydrate_graduation_disable_evidence, "graduation_disable"),
    ):
        db = session_factory()
        try:
            hydrator(db, target_date, log_info)
        except Exception as exc:
            if name == "operator_disable":
                log_info["operator_disable_windows_by_strategy"] = {}
            elif name == "eval_lifecycle":
                # Preserve positively logged release bounds for unrelated
                # strategies, but never infer an unbounded hold from a journal
                # marker when the durable read failed.
                prior = log_info.get("lifecycle_stop_windows_by_strategy") or {}
                log_info["lifecycle_stop_windows_by_strategy"] = {
                    sid: bounded for sid, spans in prior.items()
                    if (bounded := [(opened, closed) for opened, closed in spans
                                    if closed is not None])
                }
            elif name == "graduation_disable":
                log_info["graduation_disable_windows_by_strategy"] = {}
            print(
                f"{name}_evidence_unavailable: {exc} — "
                "leaving missing submissions Category I fail-loud",
                file=sys.stderr,
            )
        finally:
            db.close()


def _parse_enabled_flag(value):
    """Parse a jsonb ``is_enabled`` text value; None means unknown."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def session_enabled_from_history(
    strategy_ids, current_enabled, transitions, window_start, window_end,
) -> set[int]:
    """Return the strategy IDs enabled at ANY instant in [window_start, window_end).

    #2103 — Category I and AUDIT_CAT_F_COUNT must cover only seats that were
    enabled during the session. ``transitions`` are ``live_strategies_audit``
    rows that changed ``is_enabled`` (or INSERT/DELETE), as tuples
    ``(row_id, operation, before_is_enabled, after_is_enabled, changed_at)``
    with ``changed_at`` naive UTC. The opening state comes from the last
    transition before the window, else the before-state of the first later
    transition, else ``current_enabled``. Any unknown state is fail-safe
    enabled, so findings are never silently dropped on ambiguous history.
    """
    window_start, window_end = _ts_naive(window_start), _ts_naive(window_end)
    by_sid = defaultdict(list)
    for row_id, operation, before, after, changed_at in transitions:
        op = str(operation or "").upper()
        before_flag = False if op == "INSERT" else _parse_enabled_flag(before)
        after_flag = False if op == "DELETE" else _parse_enabled_flag(after)
        by_sid[int(row_id)].append((_ts_naive(changed_at), before_flag, after_flag))

    enabled: set[int] = set()
    for sid in {int(s) for s in strategy_ids}:
        rows = sorted(by_sid.get(sid, []), key=lambda row: row[0])
        prior = [row for row in rows if row[0] < window_start]
        later = [row for row in rows if row[0] >= window_start]
        if prior:
            opening = prior[-1][2]
        elif later:
            opening = later[0][1]
        else:
            opening = current_enabled.get(sid)
        in_window = [row for row in later if row[0] < window_end]
        # Either side of an in-window transition being enabled (or unknown)
        # proves/admits the seat was live during the window, even when the
        # prior history disagrees — contradictory evidence stays alerting.
        if opening is None or opening or any(
            row[1] is None or row[1] or row[2] is None or row[2]
            for row in in_window
        ):
            enabled.add(sid)
    return enabled


def load_session_enabled_strategy_ids(db, strategy_ids, target_date) -> set[int]:
    """Read enablement history for the MT civil day of ``target_date``.

    ``changed_at`` is a server-local (UTC on Dora postgres) naive timestamp,
    compared against naive-UTC bounds exactly like the operator-disable
    hydrator above. Raises on query failure; callers own the fail-safe.
    """
    ids = sorted({int(s) for s in strategy_ids})
    if not ids:
        return set()
    start = MT.localize(datetime.combine(target_date, dtime.min)).astimezone(pytz.utc)
    end = MT.localize(
        datetime.combine(target_date + timedelta(days=1), dtime.min)
    ).astimezone(pytz.utc)
    current_rows = db.execute(text("""
        SELECT id, is_enabled FROM live_strategies WHERE id = ANY(:ids)
    """), {"ids": ids}).fetchall()
    transitions = db.execute(text("""
        SELECT row_id, operation,
               before_state->>'is_enabled' AS before_enabled,
               after_state->>'is_enabled' AS after_enabled,
               changed_at
        FROM live_strategies_audit
        WHERE row_id = ANY(:ids)
          AND (operation IN ('INSERT', 'DELETE')
               OR (operation = 'UPDATE'
                   AND (before_state->>'is_enabled')
                       IS DISTINCT FROM (after_state->>'is_enabled')))
        ORDER BY row_id, changed_at, id
    """), {"ids": ids}).fetchall()
    current = {int(sid): _parse_enabled_flag(flag) for sid, flag in current_rows}
    return session_enabled_from_history(
        ids, current, transitions,
        start.replace(tzinfo=None), end.replace(tzinfo=None),
    )


def resolve_disabled_all_session_ids(
    session_factory, strats, target_date, active_strategy_ids,
) -> tuple[set[int], str | None]:
    """Return (seats disabled for the whole session, fail-safe note or None).

    Seats with same-day live positions/orders are never treated as disabled:
    live activity contradicts the history, so those stay alerting. On any
    read failure, every seat is treated as enabled and a note is returned.
    """
    sids = {int(s[0]) for s in strats}
    db = None
    try:
        db = session_factory()
        enabled = load_session_enabled_strategy_ids(db, sids, target_date)
    except Exception as exc:  # noqa: BLE001 — fail-safe toward alerting
        return set(), (
            f"session-enablement history unavailable ({exc}) — treating every "
            "audited seat as enabled; Category I stays fail-loud"
        )
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
    active = {int(s) for s in active_strategy_ids}
    return {sid for sid in sids if sid not in enabled and sid not in active}, None


# #2203 — prefix for the explained Category-I gate of a seat that is enabled but
# NOT entry-eligible. Display/JSONL text only; never a DB column value.
ENTRY_INELIGIBLE_GATE_PREFIX = "entry_ineligible"


def _entry_ineligible_gate_label(eligibility) -> str:
    """Render ``entry_ineligible:<codes>`` from ``live_strategy_entry_eligibility``.

    ``eligibility`` is the function's JSONB (dict from psycopg2, or a JSON
    string). Gate codes come verbatim from the DB contract — this never
    re-derives eligibility. Falls back to the authorization state, then to
    ``unspecified``, so the label is never empty.
    """
    payload = eligibility
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = None
    codes: list[str] = []
    auth_state = None
    if isinstance(payload, Mapping):
        raw_codes = payload.get("gate_codes")
        if isinstance(raw_codes, (list, tuple)):
            codes = [str(c) for c in raw_codes if c not in (None, "")]
        auth_state = payload.get("authorization_state")
    if not codes and auth_state not in (None, ""):
        codes = [f"authorization_{auth_state}"]
    if not codes:
        codes = ["unspecified"]
    return f"{ENTRY_INELIGIBLE_GATE_PREFIX}:{','.join(codes)}"


def load_entry_ineligible_strategy_gates(db, strategy_ids) -> dict[int, str]:
    """#2203 — enabled live seats the executor refuses to load, keyed to a gate label.

    Uses the SAME DB contract as the executor's strategy load
    (``engine/src/live/executor.py`` — ``ls.role <> 'live' OR
    live_strategy_entry_eligible(ls.id)``): only ``role = 'live'`` rows are
    eligibility-gated, and only a literal ``FALSE`` counts as ineligible. A NULL
    result is ambiguous and stays alerting. Raises on query failure; callers own
    the fail-safe.
    """
    ids = sorted({int(s) for s in strategy_ids})
    if not ids:
        return {}
    rows = db.execute(text("""
        SELECT ls.id,
               live_strategy_entry_eligible(ls.id) AS eligible,
               live_strategy_entry_eligibility(ls.id) AS eligibility
        FROM live_strategies ls
        WHERE ls.id = ANY(:ids)
          AND ls.is_enabled = TRUE
          AND ls.role = 'live'
    """), {"ids": ids}).fetchall()
    gates: dict[int, str] = {}
    for sid, eligible, eligibility in rows:
        if eligible is False:
            gates[int(sid)] = _entry_ineligible_gate_label(eligibility)
    return gates


def resolve_entry_ineligible_strategy_gates(
    session_factory, strats, active_strategy_ids, excluded_strategy_ids=(),
) -> tuple[dict[int, str], str | None]:
    """Return ({sid: entry_ineligible gate label}, fail-safe note or None).

    Seats with same-day live positions/orders are never treated as ineligible:
    the executor demonstrably loaded them, so the current (audit-time)
    eligibility cannot explain their session. ``excluded_strategy_ids``
    (e.g. #2103 disabled-all-session seats) are already non-alerting. On any
    read failure no seat is treated as ineligible (Category I stays fail-loud).
    """
    sids = {int(s[0]) for s in strats}
    db = None
    try:
        db = session_factory()
        gates = load_entry_ineligible_strategy_gates(db, sids)
    except Exception as exc:  # noqa: BLE001 — fail-safe toward alerting
        return {}, (
            f"entry-eligibility read unavailable ({exc}) — treating every "
            "enabled seat as entry-eligible; Category I stays fail-loud"
        )
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
    skip = {int(s) for s in active_strategy_ids} | {int(s) for s in excluded_strategy_ids}
    return {sid: gate for sid, gate in gates.items() if sid in sids and sid not in skip}, None


def extract_entry_ineligible_observations(
    categories: MutableMapping[str, list[dict]],
    entry_ineligible_gates: Mapping[int, str] | None,
) -> list[dict]:
    """#2203 — move I_SUPPRESSION_DIVERGENCE rows of entry-ineligible seats out.

    The executor never loads an enabled-but-ineligible live seat, so its
    BT>live gap is an expected, explained miss — not a suppression
    divergence. Only Category I rows move; every other category (F_*,
    J_SEAT_NO_LIVE_ACCOUNT ops hint, …) is left in place. Moved rows keep
    ``original_category`` and gain ``top_gate`` = the entry_ineligible label.
    """
    gates = dict(entry_ineligible_gates or {})
    observations: list[dict] = []
    if not gates:
        return observations
    rows = categories.get("I_SUPPRESSION_DIVERGENCE") if categories else None
    if not rows:
        return observations
    retained = []
    for row in rows:
        try:
            strategy_id = _canonical_strategy_id(row.get("id"))
        except (AttributeError, TypeError, ValueError):
            retained.append(row)
            continue
        gate = gates.get(strategy_id)
        if gate is None:
            retained.append(row)
            continue
        observation = dict(row)
        observation["original_category"] = "I_SUPPRESSION_DIVERGENCE"
        observation["top_gate"] = gate
        observations.append(observation)
    categories["I_SUPPRESSION_DIVERGENCE"] = retained
    return observations


def load_candidate_decision_evidence(
    db, target_date: date, linked_fingerprints=None,
) -> tuple[dict[int, list[dict]], str | None]:
    """Load day receipts plus exact order-linked receipts across day boundaries."""
    start, end = _mt_business_day_utc_range(target_date)
    fingerprints = sorted({
        str(value) for value in (linked_fingerprints or []) if value
    })
    where_clause = "candidate_time >= :start AND candidate_time < :end_dt"
    statement = text(f"""
        SELECT live_strategy_id, candidate_time, action, decision_fingerprint,
               source_bars, source_window, strategy_snapshot, candidate
        FROM live_signal_decisions
        WHERE ({where_clause})
          OR decision_fingerprint IN :linked_fingerprints
        ORDER BY live_strategy_id, candidate_time, id
    """).bindparams(bindparam("linked_fingerprints", expanding=True))
    try:
        rows = db.execute(statement, {
            "start": start.replace(tzinfo=None),
            "end_dt": end.replace(tzinfo=None),
            "linked_fingerprints": fingerprints,
        }).fetchall()
    except Exception as exc:  # migration/reader failure must remain visible to outcome findings
        return {}, f"candidate decision evidence unavailable: {type(exc).__name__}: {exc}"
    by_strategy = defaultdict(list)
    for row in rows:
        by_strategy[int(row[0])].append({
            "candidate_time": row[1], "action": row[2],
            "decision_fingerprint": row[3], "source_bars": row[4],
            "source_window": row[5], "strategy_snapshot": row[6], "candidate": row[7],
        })
    return dict(by_strategy), None


def assess_candidate_decision_replay(
    candidate_records, replayed_entries, reconstructed_inputs=None,
) -> tuple[str, str]:
    """Assess an attempted candidate without allowing a false clean result.

    A candidate only reproduces when the audit rebuilt both the immutable input
    digest and strategy snapshot *and* generated the recorded action/time.  A
    changed source frame or parameters is named ``decision_input_drift`` rather
    than misattributed to strategy behavior.  Legacy/no receipt cases are a
    ``historical_reconstruction_gap``.
    """
    records = candidate_records or []
    if not records:
        return "historical_reconstruction_gap", "no candidate decision receipt exists"
    if isinstance(reconstructed_inputs, Mapping):
        inputs = [
            reconstructed_inputs.get(
                str((receipt or {}).get("decision_fingerprint") or "")
            )
            for receipt in records
        ]
    else:
        inputs = reconstructed_inputs or []
    if len(inputs) != len(records):
        return "historical_reconstruction_gap", "receipt exists but exact input reconstruction is unavailable"

    entries = replayed_entries or []
    for receipt, reconstructed in zip(records, inputs):
        expected_window = receipt.get("source_window") or {}
        expected_params = receipt.get("strategy_snapshot") or {}
        current_window = (reconstructed or {}).get("source_window") or {}
        current_params = (reconstructed or {}).get("strategy_snapshot") or {}
        if not expected_window or not expected_params:
            return "historical_reconstruction_gap", "legacy receipt lacks source-window or parameter fingerprint"
        if (
            current_window.get("fingerprint") != expected_window.get("fingerprint")
            or current_window.get("count") != expected_window.get("count")
            or current_params.get("fingerprint") != expected_params.get("fingerprint")
        ):
            return (
                "decision_input_drift",
                "reconstruction mismatch: source-window or effective-parameter fingerprint differs",
            )
        try:
            receipt_time = _ts_naive(receipt["candidate_time"])
            receipt_action = receipt["action"]
        except (KeyError, TypeError, ValueError):
            return "historical_reconstruction_gap", "receipt candidate identity is malformed"
        for entry in entries:
            try:
                if _ts_naive(entry["time"]) == receipt_time and entry["action"] == receipt_action:
                    return (
                        "decision_replay_match",
                        f"replay matched candidate with identical input fingerprint {expected_window['fingerprint'][:12]}",
                    )
            except (KeyError, TypeError, ValueError):
                continue
        return (
            "decision_replay_mismatch",
            f"identical reconstructed input did not reproduce candidate {receipt.get('decision_fingerprint', '?')[:12]}",
        )
    return "historical_reconstruction_gap", "no valid candidate receipt could be assessed"


def assess_terminal_order_receipts(
    terminal_orders, candidate_records, reconstructed_inputs=None,
) -> tuple[str, str]:
    """Assess every terminal attempt against only its exact receipt fingerprint."""
    outcomes = terminal_orders or []
    if not outcomes:
        return "historical_reconstruction_gap", "no terminal order outcome exists"

    records = candidate_records or []
    reconstructed_by_fingerprint = reconstructed_inputs or {}
    receipts_by_fingerprint = {}
    for receipt in records:
        fingerprint = str((receipt or {}).get("decision_fingerprint") or "")
        if not fingerprint:
            continue
        receipts_by_fingerprint[fingerprint] = receipt

    assessed = []
    for index, outcome in enumerate(outcomes, start=1):
        order_status = str((outcome or {}).get("status") or "unknown")
        fingerprint = str((outcome or {}).get("decision_fingerprint") or "")
        if not fingerprint:
            status = "historical_reconstruction_gap"
            detail = "terminal order has no candidate decision fingerprint"
        else:
            receipt = receipts_by_fingerprint.get(fingerprint)
            if receipt is None:
                status = "historical_reconstruction_gap"
                detail = (
                    "no candidate decision receipt exists for exact fingerprint "
                    f"{fingerprint[:12]}"
                )
            else:
                candidate = receipt.get("candidate") or {}
                normalized_receipt = dict(receipt)
                normalized_receipt.setdefault(
                    "candidate_time", candidate.get("candidate_time")
                )
                normalized_receipt.setdefault("action", candidate.get("action"))
                reconstructed = reconstructed_by_fingerprint.get(fingerprint)
                if reconstructed is None:
                    status = "historical_reconstruction_gap"
                    detail = "exact bounded source-frame reconstruction is unavailable"
                else:
                    exact_entries = reconstructed.get("exact_replayed_entries")
                    if exact_entries is None:
                        # Preserve input-drift classification before reporting a
                        # replay capability gap on an otherwise-identical frame.
                        probe_status, probe_detail = assess_candidate_decision_replay(
                            [normalized_receipt], [], [reconstructed]
                        )
                        if probe_status in {
                            "decision_input_drift",
                            "historical_reconstruction_gap",
                        }:
                            status, detail = probe_status, probe_detail
                        else:
                            status = "historical_reconstruction_gap"
                            detail = (
                                reconstructed.get("exact_replay_error")
                                or "exact bounded-frame replay is unavailable"
                            )
                    else:
                        status, detail = assess_candidate_decision_replay(
                            [normalized_receipt], exact_entries, [reconstructed]
                        )
        assessed.append((status, (
            f"outcome {index} status={order_status} fingerprint="
            f"{fingerprint[:12] or 'missing'}: {status}: {detail}"
        )))

    # Any unlinked outcome makes the day's terminal-attempt evidence incomplete.
    # Otherwise preserve the most diagnostic non-match across all outcomes.
    precedence = (
        "historical_reconstruction_gap",
        "decision_input_drift",
        "decision_replay_mismatch",
        "decision_replay_match",
    )
    overall = next(
        status for status in precedence
        if any(result_status == status for result_status, _ in assessed)
    )
    return overall, "; ".join(detail for _, detail in assessed)


def _load_strategy_for_exact_candidate_replay(strategy_type_id):
    """Lazy strategy loader seam for exact receipt replay tests."""
    from src.strategies import get_strategy

    return get_strategy(strategy_type_id)


def replay_candidate_on_exact_source_frame(
    strategy_type_id, source_bars, strategy_snapshot, candidate,
):
    """Replay one receipt's bounded raw frame with executor resampling semantics."""
    try:
        from src.live.executor import (
            StrategyExecutor,
            _TF_MINUTES,
            _drop_incomplete_trailing_bucket,
        )

        strategy = _load_strategy_for_exact_candidate_replay(strategy_type_id)
        parameters = dict((strategy_snapshot or {}).get("parameters") or {})
        base_tf = str((strategy_snapshot or {}).get("base_timeframe") or "")
        if not base_tf:
            return None, "receipt strategy snapshot has no base timeframe"

        rows = []
        timestamps = []
        for bar in source_bars or []:
            timestamps.append(_ts_naive(bar["timestamp"]))
            rows.append({
                "Open": bar.get("Open", bar.get("open")),
                "High": bar.get("High", bar.get("high")),
                "Low": bar.get("Low", bar.get("low")),
                "Close": bar.get("Close", bar.get("close")),
                "Volume": bar.get("Volume", bar.get("volume")),
            })
        df = pd.DataFrame(rows, index=pd.DatetimeIndex(timestamps)).sort_index()
        if df.empty or len(df) < 50:
            return None, "exact bounded source frame has fewer than 50 bars"
        if not df.index.is_unique or df.isna().any().any():
            return None, "exact bounded source frame is malformed"

        is_mtf = (
            hasattr(strategy, "required_timeframes")
            and len(strategy.required_timeframes) > 1
        )
        data = df
        if is_mtf:
            data = {"1m": df}
            for tf in strategy.required_timeframes:
                if tf == "1m":
                    continue
                offset = StrategyExecutor._TF_TO_OFFSET.get(tf)
                if not offset:
                    return None, f"unsupported required timeframe {tf}"
                resampled = df.resample(offset).agg(
                    StrategyExecutor._RESAMPLE_AGG
                ).dropna()
                resampled = _drop_incomplete_trailing_bucket(
                    resampled, df.index, _TF_MINUTES.get(tf, 1)
                )
                if resampled.empty:
                    return None, f"required timeframe {tf} has no completed bars"
                data[tf] = resampled
        elif base_tf != "1m":
            offset = StrategyExecutor._TF_TO_OFFSET.get(base_tf)
            if not offset:
                return None, f"unsupported base timeframe {base_tf}"
            data = df.resample(offset).agg(
                StrategyExecutor._RESAMPLE_AGG
            ).dropna()
            data = _drop_incomplete_trailing_bucket(
                data, df.index, _TF_MINUTES.get(base_tf, 1)
            )
            if data.empty or len(data) < 50:
                return None, "exact bounded frame has insufficient completed base bars"

        signals = strategy.generate_signals(data, parameters)
        if signals is None or signals.empty:
            return [], None

        candidate_time = _ts_naive((candidate or {})["candidate_time"])
        for signal_time, row in signals.iterrows():
            if _ts_naive(signal_time) != candidate_time:
                continue
            if row.get("entry_long", False):
                return [{"time": signal_time, "action": "Buy"}], None
            if row.get("entry_short", False):
                return [{"time": signal_time, "action": "Sell"}], None
            return [], None
        return [], None
    except Exception as exc:
        return None, f"exact bounded-frame replay failed: {type(exc).__name__}: {exc}"


def reconstruct_candidate_decision_inputs(
    candidate_records, source_bars, parameters, base_timeframe,
    strategy_type_id=None,
):
    """Rebuild receipt inputs from the audit's current raw bar source.

    The caller supplies the raw bars that the audit used before resampling.  A
    receipt's exact start/end/count bounds are applied before hashing. Results
    are keyed by immutable decision_fingerprint, so receipt ordering cannot
    change correlation. An absent or incomplete interval maps to unavailable.
    """
    reconstructed_by_fingerprint = {}
    for receipt in candidate_records or []:
        fingerprint = str((receipt or {}).get("decision_fingerprint") or "")
        if not fingerprint:
            continue
        window = receipt.get("source_window") or {}
        try:
            start, end, expected_count = window["start"], window["end"], int(window["count"])
            selected = [
                bar for bar in source_bars
                if _ts_naive(bar["timestamp"]) >= _ts_naive(start)
                and _ts_naive(bar["timestamp"]) <= _ts_naive(end)
            ]
            rebuilt_window = build_source_window_receipt(selected)
            if rebuilt_window["count"] != expected_count:
                rebuilt_window["count"] = len(selected)  # make count drift explicit
            rebuilt_params = build_strategy_snapshot(parameters, base_timeframe)
            reconstructed = {
                "source_window": rebuilt_window,
                "strategy_snapshot": rebuilt_params,
                "exact_replayed_entries": None,
                "exact_replay_error": None,
            }
            expected_window = receipt.get("source_window") or {}
            expected_snapshot = receipt.get("strategy_snapshot") or {}
            input_matches = (
                rebuilt_window.get("fingerprint") == expected_window.get("fingerprint")
                and rebuilt_window.get("count") == expected_window.get("count")
                and rebuilt_params.get("fingerprint") == expected_snapshot.get("fingerprint")
            )
            if input_matches:
                if strategy_type_id:
                    replayed, replay_error = replay_candidate_on_exact_source_frame(
                        strategy_type_id,
                        selected,
                        expected_snapshot,
                        receipt.get("candidate") or {},
                    )
                    reconstructed["exact_replayed_entries"] = replayed
                    reconstructed["exact_replay_error"] = replay_error
                else:
                    reconstructed["exact_replay_error"] = (
                        "strategy type unavailable for exact bounded-frame replay"
                    )
            reconstructed_by_fingerprint[fingerprint] = reconstructed
        except (KeyError, TypeError, ValueError):
            reconstructed_by_fingerprint[fingerprint] = None
    return reconstructed_by_fingerprint


def _raw_source_bars_from_dataframe(frame) -> list[dict]:
    """Use the exact executor receipt shape for the pre-resample raw frame."""
    return source_bars_from_dataframe(frame)


def _ts_naive(value):
    """Return pandas Timestamp, dropped to tz-naive for comparison."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(None) if hasattr(ts, "tz_convert") else ts.tz_localize(None)
    return ts


def _lag_interval_distance(delta_secs, expected_lag_secs):
    """#566: distance from a signed (live − bt) delta to the EXPECTED fill interval
    [0, expected_lag_secs].

    The live fill of a backtest signal lands anywhere from ~0 (a fast fill right at the
    bar edge) up to ~one ENTRY bar after the backtest's idealized next-bar-open stamp, so
    BOTH a fast fill AND a one-bar-lagged fill are on-time. The acceptance window is therefore
    ASYMMETRIC — [bt − tol, bt + lag + tol] — NOT recentered on +lag: recentering excludes
    dt=0 and orphans fast fills into unmatched_live, tripping the #507 overtrading guard and
    mis-pairing a lagged fill to the NEXT signal (Forge CRITICAL on PR #717). Returns 0 inside
    the interval and the signed overshoot outside it, so a fill within its own bar's expected
    window is distance 0 to its OWN bt (and a small positive distance to the next bt), which
    keeps mutual-nearest correct. expected_lag_secs=0.0 (default) → abs(delta), byte-identical
    to the pre-#566 raw-gap behaviour for every post_market_audit caller.

    #1339: execution_verify caps the lag-price-move CREDIT at its measured physical envelope
    (`_physical_entry_lag_secs`), rather than at this interval's ceiling.

    #1323 step 2: execution_verify additionally scores the TIER TIMING judgment
    (`classify_trade_tier`) against that same measured envelope, because this interval is FLAT
    across the whole `[0, expected_lag]` plateau — passing a bar-wide `expected_lag_secs`
    therefore scores a full-bar-late entry as on-time. The split is in the CALLER's choice of
    `expected_lag_secs`, not in this arithmetic: PAIRING still passes the bar period (a late
    execution must pair, or it goes silent into unmatched_live), TIER TIMING passes the
    physical envelope. This function's behaviour is unchanged and both copies remain identical.

    Every post_market_audit caller passes the 0.0 default (pairing only, `_map_bt_to_live`), so
    the split above changes nothing here — but a future non-zero caller must pick the width
    deliberately, per role. KEEP IN SYNC with execution_verify._lag_interval_distance.
    """
    if delta_secs < 0.0:
        return -delta_secs
    if delta_secs > expected_lag_secs:
        return delta_secs - expected_lag_secs
    return 0.0


def _map_bt_to_live(bt_entries, live_trades, timing_tolerance_secs, expected_lag_secs=0.0):
    """Mutual-nearest BT ↔ live mapping within an (asymmetric, #566) timing tolerance.

    Used by the B_DATA_SOURCE_DRIFT branch in classify_divergence (#308).
    Returns four sets: (mapped_bt_idx, mapped_live_idx, unmapped_bt_idx, unmapped_live_idx).

    #566 expected_lag_secs: the backtest stamps an entry at the NEXT bar's OPEN
    (`vectorized.py` entry_idx = i+1), an idealized instantaneous fill at a clean
    bar edge, while live `opened_at` is the wall-clock fill that lands LATER — after
    the signal bar completes, the executor evaluates it, and the order round-trips.
    The displacement is directional (live AFTER bt) and scales with the entry bar
    period (~5min for a 5m strategy, ~0.5min for 1m), so a SYMMETRIC tolerance around
    dt=0 strands every coarse-bar seat (matched_trades=0 fleet-wide, #566). Centering
    the match window on the expected bar-proportional lag — `residual = (live - bt) -
    expected_lag` — pairs the SAME trade while keeping the tolerance tight enough that
    a genuinely mis-timed entry still fails. DEFAULT 0.0 → byte-identical for every
    existing caller (the post_market_audit B_DATA_SOURCE_DRIFT / unmatched-BT paths),
    which pass no lag; only execution_verify opts in with the seat's base_timeframe.

    Mutual-nearest semantics — pair (i, j) is kept only if:
      - lt[j] is the closest action-matched live trade to bt[i] within tolerance, AND
      - bt[i] is the closest action-matched BT entry to lt[j] within tolerance.

    Why not greedy: greedy `BT order → nearest live` silently mis-pairs a BT
    signal with an EXTRA live trade when the true match is later, hiding a
    compound F_BUG (missed signal + extra) as B_DATA_SOURCE_DRIFT. Hunter
    H-2 receipts: BT [A@10:00, B@10:03] + Live [X@10:02 extra, Y@10:03 real B]
    → greedy maps A→X (dt=120s), B→Y (dt=0s), bt_unmatched=0, FALSE DRIFT.
    Mutual-nearest correctly drops A→X (X is closer to B than to A) and
    surfaces bt_unmatched=1 → F_BUG.

    Action-direction guard — a Buy signal does not pair with a Sell live
    trade regardless of timing. Reduces false pairings when adjacent BT
    entries flip direction.
    """
    entries = bt_entries or []
    bt_count = len(entries)
    live_count = len(live_trades)

    # Forward: for each BT, closest action-matched live within tolerance.
    forward = {}
    for i, bt in enumerate(entries):
        bt_ts = _ts_naive(bt["time"])
        bt_action = bt.get("action")
        best_j, best_dt, best_raw = None, None, None
        for j, lt in enumerate(live_trades):
            if lt.get("action") != bt_action:
                continue
            lt_ts = _ts_naive(lt["opened_at"])
            # #566: distance to the expected fill interval [bt, bt+lag] (asymmetric window).
            # expected_lag_secs=0.0 (default) reduces this to abs(lt_ts - bt_ts).
            signed = (lt_ts - bt_ts).total_seconds()
            dt = _lag_interval_distance(signed, expected_lag_secs)
            # #719: `_lag_interval_distance` is FLAT (0) across the whole [0, lag] plateau,
            # so when one fill sits inside two same-direction BT windows the strict `<`
            # tie-break would keep the FIRST-indexed bt, not the temporally nearest one,
            # degrading mutual-nearest to first-index. Break dt ties by raw |delta| so the
            # truly nearest pair wins (lag=0.0 → dt already == raw, so this is a no-op there).
            raw = abs(signed)
            if dt <= timing_tolerance_secs and (
                best_dt is None or dt < best_dt or (dt == best_dt and raw < best_raw)
            ):
                best_j, best_dt, best_raw = j, dt, raw
        if best_j is not None:
            forward[i] = best_j

    # Reverse: for each live, closest action-matched BT within tolerance.
    reverse = {}
    for j, lt in enumerate(live_trades):
        lt_ts = _ts_naive(lt["opened_at"])
        lt_action = lt.get("action")
        best_i, best_dt, best_raw = None, None, None
        for i, bt in enumerate(entries):
            if bt.get("action") != lt_action:
                continue
            bt_ts = _ts_naive(bt["time"])
            # #566: distance to the expected fill interval (mirror of forward).
            signed = (lt_ts - bt_ts).total_seconds()
            dt = _lag_interval_distance(signed, expected_lag_secs)
            # #719: raw-|delta| secondary tie-break on the flat [0, lag] plateau (mirror of
            # forward) — keeps the temporally nearest bt when interval-distances tie.
            raw = abs(signed)
            if dt <= timing_tolerance_secs and (
                best_dt is None or dt < best_dt or (dt == best_dt and raw < best_raw)
            ):
                best_i, best_dt, best_raw = i, dt, raw
        if best_i is not None:
            reverse[j] = best_i

    # Keep only mutually-nearest pairs — these are the unambiguous mappings.
    mapped_bt = set()
    mapped_live = set()
    for i, j in forward.items():
        if reverse.get(j) == i:
            mapped_bt.add(i)
            mapped_live.add(j)

    unmapped_bt = {i for i in range(bt_count) if i not in mapped_bt}
    unmapped_live = {j for j in range(live_count) if j not in mapped_live}
    return mapped_bt, mapped_live, unmapped_bt, unmapped_live


def count_unmatched_bt_entries(bt_entries, live_trades, timing_tolerance_secs):
    """Number of BT entries with no live trade within timing_tolerance_secs (#308)."""
    _, _, unmapped_bt, _ = _map_bt_to_live(bt_entries, live_trades, timing_tolerance_secs)
    return len(unmapped_bt)


def count_unmatched_bt_inside_live_envelope(bt_entries, live_trades, timing_tolerance_secs):
    """Split unmapped BT entries by whether they fall inside live's trading envelope (#457).

    The live trading envelope is [first_live_entry - tol, last_live_entry + tol].
    An unmapped BT entry is interpreted differently depending on where it lands:

      - INSIDE the envelope: live WAS actively trading then; it simply took a
        slightly different set of bars than the BT parquet (IBKR-feed vs cache
        bar-drift). On an over-firing tight-SL churner this is expected — live
        takes so many entries that some BT signals fall in the gaps between
        them. Benign data-source drift.

      - OUTSIDE the envelope (before the first or after the last live entry):
        live was NOT trading when the BT signalled — a genuine missed-signal or
        session-window concern. This must stay loud (preserves #308
        anti-criterion #3: a 19:00 BT signal when live stopped at 17:30).

    Returns (inside_count, outside_count).
    """
    _, _, unmapped_bt, _ = _map_bt_to_live(bt_entries, live_trades, timing_tolerance_secs)
    if not unmapped_bt:
        return 0, 0
    if not live_trades:
        # No live envelope to fall inside — every unmapped BT is "outside".
        return 0, len(unmapped_bt)

    live_ts = sorted(_ts_naive(lt["opened_at"]) for lt in live_trades)
    first_live, last_live = live_ts[0], live_ts[-1]
    tol = pd.Timedelta(seconds=timing_tolerance_secs)
    lo, hi = first_live - tol, last_live + tol

    entries = bt_entries or []
    inside = outside = 0
    for i in unmapped_bt:
        bt_ts = _ts_naive(entries[i]["time"])
        if lo <= bt_ts <= hi:
            inside += 1
        else:
            outside += 1
    return inside, outside


def count_compound_coincident_unmapped(
    bt_entries, live_trades, timing_tolerance_secs, same_action_only=False
):
    """Unmapped BT entries that have a coincident unmapped LIVE trade within tolerance (#308 H-2).

    A missed BT signal that coincides in time with an unmapped (extra) live
    trade is COMPOUND badness — the executor missed the real signal AND emitted
    an extra at nearly the same time (the H-2 case mutual-nearest mapping is
    built to surface, e.g. greedy hiding A→X when X's true match is a later B).
    An unmapped BT with NO coincident unmapped live is an ISOLATED entry —
    bar-drift when it lands inside the live envelope (#457).

    `same_action_only` (#691/#692/#693, 2026-06-18) — when True, only a
    SAME-action coincidence counts; an opposite-action near-coincidence is
    skipped. `_map_bt_to_live` already refuses to pair a Buy with a Sell, so
    opposite-action entries land in the unmapped sets *by design*; on a
    CONFIRMED-drift EMA-crossover strategy (trend_mtf ES.v.0, #301/#309) a
    late-session EMA whipsaw (BT Buy@19:32 vs live Sell@19:34, ≈125s — inside
    #687's 180s cap) is a DIRECTION divergence, not a missed-signal +
    same-direction-extra double-fire. The caller sets this True ONLY for
    `DRIFT_PRONE_STRATEGY_TYPES`. It defaults False so every other strategy
    keeps the original behavior: an opposite-direction over-fire (e.g. a
    stale-signal executor bug) still counts as compound and surfaces F_BUG
    rather than being silently downgraded to drift (#700 masking-hole guard).

    Returns the count of unmapped BT entries with >= 1 qualifying coincident
    unmapped live.
    """
    _, _, unmapped_bt, unmapped_live = _map_bt_to_live(
        bt_entries, live_trades, timing_tolerance_secs
    )
    if not unmapped_bt or not unmapped_live:
        return 0
    entries = bt_entries or []
    live_ts = {j: _ts_naive(live_trades[j]["opened_at"]) for j in unmapped_live}
    count = 0
    for i in unmapped_bt:
        bt_ts = _ts_naive(entries[i]["time"])
        bt_action = entries[i].get("action")
        for j in unmapped_live:
            # Action-direction guard (drift-prone types only): an opposite-action
            # near-coincidence is a direction whipsaw (drift), not a compound bug.
            if same_action_only and live_trades[j].get("action") != bt_action:
                continue
            if abs((bt_ts - live_ts[j]).total_seconds()) <= timing_tolerance_secs:
                count += 1
                break
    return count


def check_extras_clustered_on_single_bar(
    live_trades, bt_entries, timing_tolerance_secs, bar_seconds
):
    """True iff the unmapped live 'extras' form one tight same-bar re-entry burst.

    Clustered extras = the classic dedup-failure signature: one signal bar
    triggered N entries within ~one bar of each other (#43 + V4.1.12:
    "re-entering 4x in 90s"). Distributed extras = different bars fired in live
    but not in BT — data-source drift between the live IBKR feed and the BT
    parquet cache (#457, an over-firing churner whose extras are minutes apart).

    Single-linkage on the SORTED extra timestamps, NOT fixed-bucket
    floor-division (#457 silent-failure F-1): the prior `int(ts // bar_seconds)`
    bucketing split a burst straddling a bar boundary (e.g. 14:00:59 + 14:01:01)
    into two buckets and silently misclassified a real misfire as drift. Here
    the extras are a cluster iff EVERY consecutive gap is <= bar_seconds — one
    contiguous burst no wider than a bar between adjacent entries — which is
    boundary-agnostic. This is the genuine dedup-misfire detector that justifies
    retiring the old `signal_bar_dedup_skip`-log gate (that log meant the dedup
    WORKED, not that it misfired).

    Returns False when there are 0 or 1 extras (insufficient evidence to label
    as a cluster) — those route through the compound/envelope gates instead.
    """
    _, _, _, unmapped_live = _map_bt_to_live(bt_entries, live_trades, timing_tolerance_secs)
    if len(unmapped_live) <= 1:
        return False
    if bar_seconds <= 0:
        return False

    ts_sorted = sorted(_ts_naive(live_trades[j]["opened_at"]) for j in unmapped_live)
    for earlier, later in zip(ts_sorted, ts_sorted[1:]):
        if (later - earlier).total_seconds() > bar_seconds:
            return False
    return True


def check_dedup_log_for_strategy(strategy_id, log_info):
    """True iff the executor emitted a signal_bar_dedup_skip for this strategy (#308)."""
    if not log_info:
        return False
    return strategy_id in log_info.get("dedup_skip_strategy_ids", set())


def detect_direction_flips(bt_entries, live_trades, timing_tolerance_secs):
    """Genuine direction flips, paired by bar-time rather than list index (#460).

    The bug this replaces: the `abs(bt_count - live_count) <= 2` branch in
    classify_divergence compared bt_dirs[i] vs live_dirs[i] by list position.
    One legitimately-skipped BT signal shifts every later live entry by one
    index, so subsequent same-bar matches get compared against the wrong BT
    entry and read as a direction flip — over-filing false
    F_BUG_DIRECTION_MISMATCH (12 false positives on the 2026-06-04 audit).

    Approach:
      1. Run _map_bt_to_live (mutual-nearest, action-GUARDED) to remove all
         correctly-paired same-direction signals. Benign single skips (live
         omits a same-direction BT re-entry, PL-229) and pure data-source
         drift (CL-209, GC-205) leave the missed BT entry UNMAPPED with no
         time-coincident unmapped live trade — they produce zero flips.
      2. A REAL flip leaves both the live trade and the time-coincident BT
         entry unmapped (the action guard prevents pairing opposite actions).
         Pair the leftovers by nearest-time, IGNORING action; an
         opposite-action pair within tolerance is a true flip.

    Returns a list of flip records: each a dict with the unmapped BT signal's
    tz-naive timestamp + action and the live trade's timestamp + action. The
    BT timestamp is what the session-open exemption tests (#460) — the SIGNAL
    that diverged, not live_trades[0].
    """
    entries = bt_entries or []
    _, _, unmapped_bt, unmapped_live = _map_bt_to_live(
        entries, live_trades, timing_tolerance_secs
    )

    flips = []
    used_bt = set()
    # Stable order so the same input yields the same flip set / count.
    for j in sorted(unmapped_live):
        lt = live_trades[j]
        lt_ts = _ts_naive(lt["opened_at"])
        lt_action = lt.get("action")
        best_i, best_dt = None, None
        for i in unmapped_bt:
            if i in used_bt:
                continue
            # Only an OPPOSITE-action BT signal at the same bar is a flip. A
            # same-action unmapped BT is a benign missed/extra signal and must
            # NOT compete for nearest — otherwise, at an exact-distance tie, a
            # same-action entry could shadow a real opposite-action flip and
            # silently downgrade it to B_DATA_SOURCE (a false negative on a
            # money-path audit). Filter to opposite-action candidates up front.
            if entries[i].get("action") == lt_action:
                continue
            bt_ts = _ts_naive(entries[i]["time"])
            dt = abs((bt_ts - lt_ts).total_seconds())
            if dt <= timing_tolerance_secs and (best_dt is None or dt < best_dt):
                best_i, best_dt = i, dt
        if best_i is not None:
            used_bt.add(best_i)
            flips.append(
                {
                    "bt_time": _ts_naive(entries[best_i]["time"]),
                    "bt_action": entries[best_i].get("action"),
                    "live_time": lt_ts,
                    "live_action": lt.get("action"),
                }
            )
    return flips


def _live_fill_matches_nearest_emit(live_time, live_action, emit_events, tolerance_secs):
    """#694 — True iff the strategy's emit NEAREST in time to a live FILL has
    the SAME action as that fill (executor faithfully executed the emitted
    direction).

    `emit_events` is a list of (utc_ts, action) from the signal_emit log. The
    fill (`live_positions`, via `live_time`/`live_action`) and the emit log are
    INDEPENDENT sources: the executor sends signal["action"] verbatim, so a
    faithful execution produces a fill whose direction equals its producing
    emit (the emit a few seconds earlier, hence the nearest one). A fill whose
    direction differs from its nearest emit is a genuine executor-side flip.

    Returns False when there is NO emit within tolerance — fidelity cannot be
    confirmed, so the caller must fail loud (keep F_BUG).
    """
    lt = _ts_naive(live_time)
    best_action, best_dt = None, None
    for ts, action in emit_events:
        dt = abs((_ts_naive(ts) - lt).total_seconds())
        if dt <= tolerance_secs and (best_dt is None or dt < best_dt):
            best_action, best_dt = action, dt
    return best_action is not None and best_action == live_action


def _strategy_id_of(strategy):
    """Extract the strategy ID from the strategy row (SQLAlchemy Row or tuple)."""
    if hasattr(strategy, "id"):
        try:
            return int(getattr(strategy, "id"))
        except (TypeError, ValueError):
            pass
    try:
        return int(strategy[0])
    except (TypeError, ValueError, IndexError):
        return None


def _strategy_had_risk_gate(strategy, log_info) -> bool:
    """True only when a permitted stop has enough timing evidence to replay.

    A marker without a parseable DLL cutoff or durable disable window cannot
    explain a missing submission or excuse a retired policy-veto marker.
    """
    if not log_info:
        return False
    sid = _strategy_id_of(strategy)
    if sid is None:
        return False
    return bool(_permissible_gate_windows(log_info, sid))


def _strategy_type_of(strategy):
    """Extract the strategy_type_id from the strategy row (#700).

    The production row `s` built in run_audit is `(id, strategy_type_id,
    instrument_id, ...)` — index [1] is the type (the main loop unpacks
    `sid, stype, instr = s[0], s[1], s[2]`). Returns None when unavailable
    (e.g. a bare test row with only `.id`), which is treated as NOT
    drift-prone → the compound action-guard stays OFF (the safe default).
    """
    try:
        return strategy[1]
    except (TypeError, KeyError, IndexError):
        pass
    return getattr(strategy, "strategy_type_id", None)


def _risk_gate_cutoff_for_reason(log_info, strategy_id, reason):
    """Return a selected stop reason's cutoff without borrowing another's.

    ``risk_gate_cutoff_ts_by_strategy`` remains the legacy earliest-cutoff
    forensic summary. Parsed logs additionally carry per-strategy, per-reason
    timestamps. Only use the legacy summary when reason-specific data is absent
    entirely, preserving compatibility for historical callers while preventing
    a recoverable DLL timestamp from backdating a lifecycle/operator stop.
    """
    by_strategy_reason = log_info.get("risk_gate_cutoff_ts_by_strategy_reason")
    if by_strategy_reason is not None:
        return (by_strategy_reason.get(strategy_id) or {}).get(reason)
    return (log_info.get("risk_gate_cutoff_ts_by_strategy") or {}).get(strategy_id)


def _permissible_gate_windows(log_info, strategy_id):
    """Return every positively evidenced stop window for one strategy.

    Independent stops are a union. A later operator action must not hide an
    earlier graduation, and a reactivation ends only its own disable window.
    """
    windows = []
    # The durable operator ledger is required to establish the end of a disable.
    # A lone journal marker cannot prove the strategy stayed disabled afterward.
    windows.extend(
        ("operator_disable", start, end)
        for start, end in (
            log_info.get("operator_disable_windows_by_strategy") or {}
        ).get(strategy_id, [])
    )
    lifecycle_windows = log_info.get("lifecycle_stop_windows_by_strategy")
    if lifecycle_windows is not None:
        windows.extend(
            ("graduation_or_payout_lifecycle_stop", start, end)
            for start, end in lifecycle_windows.get(strategy_id, [])
        )
    elif strategy_id in log_info.get("lifecycle_stop_strategy_ids", set()):
        windows.append((
            "graduation_or_payout_lifecycle_stop",
            _risk_gate_cutoff_for_reason(log_info, strategy_id, "lifecycle_stop"),
            None,
        ))
    windows.extend(
        ("graduation_or_payout_lifecycle_stop", start, end)
        for start, end in (
            log_info.get("graduation_disable_windows_by_strategy") or {}
        ).get(strategy_id, [])
    )
    # DLL can recover intraday. Do not carry an earlier one-shot marker past
    # another stop, but retain a new DLL hit after every other stop was released.
    if strategy_id in log_info.get("daily_loss_limit_strategy_ids", set()):
        cutoff = _risk_gate_cutoff_for_reason(log_info, strategy_id, "daily_loss_limit")
        if cutoff is not None and all(
            end is not None and _ts_naive(cutoff) >= _ts_naive(end)
            for _, _, end in windows
        ):
            windows.append(("daily_loss_limit", cutoff, None))
    return windows


_UNSPECIFIED_BASE_TIMEFRAME = object()


def _actionable_close_offset(base_timeframe=_UNSPECIFIED_BASE_TIMEFRAME):
    """Resolve an explicit strategy timeframe to its signal-bar close offset.

    A missing timeframe is legacy evidence and retains the historical label-time
    behavior. An explicitly malformed or unsupported value fails closed: callers
    must keep BT entries and must not claim that a stop explains them.
    """
    if base_timeframe is _UNSPECIFIED_BASE_TIMEFRAME:
        return pd.Timedelta(0), None
    if not isinstance(base_timeframe, str) or base_timeframe not in TF_MINUTES:
        return None, "base_timeframe is unavailable or unsupported"
    return pd.Timedelta(minutes=TF_MINUTES[base_timeframe]), None


def _strategy_actionable_close_offset(strategy):
    """Read an optional explicit timeframe from a strategy row's params field."""
    params_raw = strategy[3] if len(strategy) > 3 else None
    if params_raw in (None, ""):
        return _actionable_close_offset()
    if isinstance(params_raw, str):
        try:
            params_raw = json.loads(params_raw)
        except (TypeError, ValueError):
            return None, "base_timeframe metadata is malformed"
    if not isinstance(params_raw, dict):
        return None, "base_timeframe metadata is malformed"
    # Signal generation uses params.get("base_timeframe", "1m"). Mirror that
    # default for real rows with a valid params object. Only rows with no params
    # metadata at all retain the legacy label-time convention.
    return _actionable_close_offset(params_raw.get("base_timeframe", "1m"))


def apply_risk_gate_to_bt_entries(entries, strategy_id, log_info, live_trades=None,
                                  timing_tolerance_secs=0,
                                  base_timeframe=_UNSPECIFIED_BASE_TIMEFRAME):
    """#761 Workstream A (A2 — replay live's logged gate events). Drop BT counterfactual
    entries that fall AFTER live's OWN logged risk-gate event for this strategy, so the
    backtest declines the same trades live's risk manager declined — bringing the BT up
    to live's reality (the issue's framing) instead of re-simulating the risk manager.

    SAFE BY CONSTRUCTION (anti-masking — preserves the post_market_audit.py:509 anti-criterion):
      * Suppresses ONLY when there is POSITIVE logged gate evidence for THIS strategy —
        never speculatively. A strategy with no gate event is returned unchanged.
      * Reduces ONLY the BT count (entries), never live trades. A live-side bug
        (phantom/flip — classified off the live side) is untouched, and a missed signal
        BEFORE the cutoff is untouched. So a real divergence can never be masked.
      * Cutoff is live's ACTUAL gate-fire timestamp; entries at/before it are kept.

    Permissible sources under the activation contract:
      1. explicit operator disable — session-wide only when positively logged.
      2. configured daily_loss_limit — live took no NEW entries after the limit hit.
      3. configured evaluation graduation/payout lifecycle stop — bounded by
         any logged below-target settlement release.

    Historical max-drawdown, unloaded-balance, and firm-floor markers remain
    parsed for forensics but are deliberately excluded: they were discretionary
    policy vetoes and cannot explain a missing submission.

    Returns (filtered_entries, note); note is None when nothing was suppressed.
    """
    if not entries or not log_info:
        return entries, None

    bar_close_offset, timeframe_error = _actionable_close_offset(base_timeframe)
    if timeframe_error:
        return entries, None  # cannot safely replay a stop without actionable times

    windows = _permissible_gate_windows(log_info, strategy_id)
    if not windows:
        return entries, None  # no permissible positive gate evidence -> never suppress

    # Proximity guard (anti-masking + accuracy): suppress a post-gate BT entry ONLY if live
    # did NOT take a trade near it. If a live trade sits within timing tolerance, the gate did
    # not actually stop live there (daily_loss_limit throttles 1/5min and re-opens on pnl
    # recovery, so live CAN re-enter after the earliest hit) — keep the BT entry so classify
    # still pairs it (or surfaces a flip/phantom). Dropping it would let a missed pre-gate BT
    # signal + a phantom post-gate live trade collapse into a false count match.
    live_ts = []
    for lt in (live_trades or []):
        try:
            live_ts.append(_ts_naive(lt["opened_at"]))
        except (KeyError, TypeError):
            continue

    def _live_near(entry_ts) -> bool:
        return any(abs((entry_ts - lts).total_seconds()) <= timing_tolerance_secs for lts in live_ts)

    def _matching_window(et):
        for reason, cutoff_start, cutoff_end in windows:
            if (cutoff_start is None or et > _ts_naive(cutoff_start)) and (
                cutoff_end is None or et <= _ts_naive(cutoff_end)
            ):
                return reason, cutoff_start, cutoff_end
        return None

    try:
        actionable_times = [
            _ts_naive(e["time"]) + bar_close_offset for e in entries
        ]
    except (KeyError, TypeError, ValueError):
        return entries, None  # malformed time evidence must not partially suppress

    kept, suppressed = [], 0
    matched_windows = []
    for e, et in zip(entries, actionable_times):
        window = _matching_window(et)
        if window is not None and not _live_near(et):
            suppressed += 1            # live genuinely declined this in-gate-window signal
            matched_windows.append(window)
        else:
            kept.append(e)

    if suppressed <= 0:
        return entries, None
    def _describe_window(window):
        reason, cutoff_start, cutoff_end = window
        if cutoff_start is None:
            where = (
                f"from session start until {_ts_naive(cutoff_end):%H:%M:%S}Z"
                if cutoff_end is not None else "session-wide"
            )
        elif cutoff_end is not None:
            where = f"in {cutoff_start:%H:%M:%S}-{cutoff_end:%H:%M:%S}Z"
        else:
            where = f"after {cutoff_start:%H:%M:%S}Z"
        return f"{reason}, {where}"

    unique_windows = list(dict.fromkeys(matched_windows))
    description = "; ".join(_describe_window(window) for window in unique_windows[:3])
    if len(unique_windows) > 3:
        description += f"; +{len(unique_windows) - 3} more evidenced windows"
    return kept, (
        f"suppressed {suppressed} BT entr{'y' if suppressed == 1 else 'ies'} "
        f"({description}; {len(kept)} kept)"
    )


def _permissible_stop_assessment(
    strategy,
    bt_entries,
    live_trades,
    log_info,
    timing_tolerance_secs,
) -> tuple[str | None, str | None]:
    """Assess whether positive stop evidence explains every unmatched BT entry.

    This is deliberately a classifier-only check. ``apply_risk_gate_to_bt_entries``
    remains the counterfactual replay mechanism and, in particular, must not
    suppress a DLL event without a timestamp. Here a timestampless DLL is still
    important evidence, but it cannot establish that any missing submission
    happened after the gate, so it stays Category I with an honest explanation.

    Explicit operator and configured lifecycle stops require positive evidence.
    Their start and end timestamps bound the state: every unmatched BT entry
    must fall inside an evidenced window. This keeps missed entries before a
    stop or after its release loud.
    """
    if not log_info:
        return None, None
    strategy_id = _strategy_id_of(strategy)
    if strategy_id is None:
        return None, None

    windows = _permissible_gate_windows(log_info, strategy_id)
    if not windows:
        if strategy_id in (log_info.get("daily_loss_limit_strategy_ids") or set()):
            return (
                None,
                "daily_loss_limit was positively logged, but its timestamp is unavailable; "
                "cannot establish that missing submissions occurred after the gate",
            )
        return None, None
    try:
        bar_close_offset, timeframe_error = _strategy_actionable_close_offset(strategy)
        if timeframe_error:
            return (
                None,
                "A permissible stop was positively logged, but BT "
                f"{timeframe_error}; cannot establish actionable close times",
            )
        pairing_entries = bt_entries
        if bar_close_offset:
            pairing_entries = [
                {**entry, "time": _ts_naive(entry["time"]) + bar_close_offset}
                for entry in bt_entries
            ]
        _, _, unmatched_bt, _ = _map_bt_to_live(
            pairing_entries, live_trades, timing_tolerance_secs
        )
        # A live executor cannot act until the base-timeframe bar closes, so
        # compare that actionable close against stop windows rather than
        # treating a 5m 14:55 label as actionable at 14:55.
        unmatched_times = [
            _ts_naive(bt_entries[index]["time"]) + bar_close_offset
            for index in unmatched_bt
        ]
    except (KeyError, TypeError, ValueError):
        return (
            None,
            "A permissible stop was positively logged, but its BT evidence is malformed; "
            "cannot establish the missing-submission window",
        )

    def _covers(entry_time, window):
        _, start, end = window
        return (start is None or entry_time > _ts_naive(start)) and (
            end is None or entry_time <= _ts_naive(end)
        )

    if unmatched_times and all(
        any(_covers(entry_time, window) for window in windows)
        for entry_time in unmatched_times
    ):
        reasons = {
            "operator_disable": "explicit operator disable",
            "graduation_or_payout_lifecycle_stop": "configured graduation/payout lifecycle stop",
            "daily_loss_limit": "daily_loss_limit",
        }
        covering = [
            window for window in windows
            if any(_covers(entry_time, window) for entry_time in unmatched_times)
        ]
        if len(covering) == 1:
            reason, cutoff, cutoff_end = covering[0]
            label = reasons[reason]
            if cutoff is None and cutoff_end is not None:
                when = (
                    f"was active from session start until {_ts_naive(cutoff_end):%H:%M:%S}Z "
                    f"and explains all {len(unmatched_times)} unmatched BT submission(s)"
                )
            elif cutoff is None:
                when = "positively logged as a session-wide entry stop"
            elif cutoff_end is not None:
                when = (
                    f"was active from {_ts_naive(cutoff):%H:%M:%S}Z until "
                    f"{_ts_naive(cutoff_end):%H:%M:%S}Z and explains all "
                    f"{len(unmatched_times)} unmatched BT submission(s)"
                )
            else:
                when = (
                    f"at {_ts_naive(cutoff):%H:%M:%S}Z precedes all "
                    f"{len(unmatched_times)} unmatched BT submission(s)"
                )
            return "D_RISK_GATE", f"{label} {when}"
        return (
            "D_RISK_GATE",
            "independent permissible stop windows jointly explain all "
            f"{len(unmatched_times)} unmatched BT submission(s): "
            + ", ".join(sorted({reasons[window[0]] for window in covering})),
        )

    uncovered = sum(
        not any(_covers(entry_time, window) for window in windows)
        for entry_time in unmatched_times
    )
    first = min(
        windows,
        key=lambda window: _ts_naive(window[1]) if window[1] is not None else pd.Timestamp.min,
    )
    first_reason = {
        "operator_disable": "explicit operator disable",
        "graduation_or_payout_lifecycle_stop": "configured graduation/payout lifecycle stop",
        "daily_loss_limit": "daily_loss_limit",
    }[first[0]]
    first_at = (
        "session-wide" if first[1] is None else f"at {_ts_naive(first[1]):%H:%M:%S}Z"
    )
    return (
        None,
        f"{first_reason} was positively logged {first_at}, but "
        f"{uncovered} unmatched BT submission(s) occurred outside every evidenced stop window",
    )


def _position_window_applies(max_positions, bt_count, live_count) -> bool:
    """Gate the positive-evidence max_positions replay (#895, generalized by #1195).

    Apply whenever a single-position seat has more signal-only BT entries than
    live entries.  The replay itself suppresses only signals strictly inside an
    observed live-held-position window, so the old grid-only ``>10x`` threshold
    was unnecessary and left ordinary held-position sequences (sid 561: 6 vs 1)
    exposed as false Category I findings.

    Pyramiding (``max_positions > 1``) and uncapped (``None``) seats stay
    unchanged: they could legitimately stack while another position is open.
    No live entry also remains a no-op because there is no positive window
    evidence to replay.
    """
    return live_count > 0 and bt_count > live_count and max_positions == 1


def apply_position_window_to_bt_entries(entries, live_trades, timing_tolerance_secs=0):
    """#761 follow-up (#895/#1195) — model live's max_positions / position-holding in the BT
    counterfactual. The signal-only BT counterfactual can emit additional entries while live
    holds one position and cannot re-enter until that position exits. Drop BT
    re-entries that fall STRICTLY INSIDE a window where live PROVABLY held an open position (from
    live's OWN live_positions entry/exit fills), so the BT declines the same re-entries live's
    position cap declined — collapsing grid_scalp C_FLAT_GATE (BT>>live, seats 322/329) to
    A_MATCH (the issue's cosmetic count-to-~0 goal) WITHOUT re-simulating strategy state.

    SAFE BY CONSTRUCTION (anti-masking — preserves the post_market_audit.py:509 anti-criterion):
      * Suppresses ONLY inside a proven live-held-position window (opened_at, closed_at) —
        positive-evidence-only, never speculative. No live position => returned unchanged.
      * STRICT-inside only: a BT entry AT or AFTER live's actual exit fill (closed_at) is KEPT,
        so a real "live should have re-entered after its position closed" bug still surfaces as
        a divergence (the #895 masking-regression check). Boundary entries at opened_at are kept.
      * Proximity guard: a BT entry with a nearby live trade is KEPT (that's a real pairing, not
        a position-cap decline) — mirrors apply_risk_gate_to_bt_entries's guard exactly.
      * Reduces ONLY the BT count, never live trades. A live-side bug (phantom/flip) is
        classified off the live side and untouched. A stuck / should-have-closed position is
        caught by the exit-side checks (#564/#570 stale-fill, entry_suspect), not by this
        entry-count comparison.
      * closed_at is None (position still open at audit time) => the window is open-ended to
        session end (live held through the rest of the session and could not re-enter).

    Returns (filtered_entries, note); note is None when nothing was suppressed.
    """
    if not entries or not live_trades:
        return entries, None

    # Build live-held-position windows (opened_at, closed_at) and the live entry timestamps
    # for the proximity guard. closed_at None => open-ended (still holding).
    windows = []
    live_ts = []
    for lt in live_trades:
        try:
            o = _ts_naive(lt["opened_at"])
        except (KeyError, TypeError):
            continue
        live_ts.append(o)
        c_raw = lt.get("closed_at")
        c = None
        if c_raw is not None:
            try:
                c = _ts_naive(c_raw)
            except (KeyError, TypeError):
                c = None
        windows.append((o, c))

    if not windows:
        return entries, None

    def _strictly_inside_held_window(et) -> bool:
        for (o, c) in windows:
            if c is None:
                if et > o:      # open-ended: live still holding after this entry
                    return True
            elif o < et < c:    # strict-inside a bounded held window
                return True
        return False

    def _live_near(et) -> bool:
        return any(abs((et - lts).total_seconds()) <= timing_tolerance_secs for lts in live_ts)

    kept, suppressed = [], 0
    for e in entries:
        et = _ts_naive(e["time"])
        if _strictly_inside_held_window(et) and not _live_near(et):
            suppressed += 1     # live held a position across this signal and did not re-enter
        else:
            kept.append(e)

    if suppressed <= 0:
        return entries, None
    return kept, (
        f"suppressed {suppressed} BT re-entr{'y' if suppressed == 1 else 'ies'} inside "
        f"live-held-position window(s) (max_positions model; {len(kept)} kept)"
    )


def _base_timeframe_of_strategy(strategy) -> str:
    """Read `base_timeframe` out of the strategy tuple's params blob (index [3]).

    load_live_data hands the params through as a JSON *string*; the parity unit
    fixtures use short tuples and plain dicts. Anything unreadable degrades to
    "1m", which makes the #1481 actionable-time offset a no-op rather than a
    wrong-by-a-bar comparison.
    """
    raw = strategy[3] if len(strategy) > 3 else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return "1m"
    if isinstance(raw, dict):
        tf = raw.get("base_timeframe")
        if isinstance(tf, str) and tf in TF_MINUTES:
            return tf
    return "1m"


# #1503 — maximum seconds between an `order_outcome_unknown` marker and the
# `ct_fill_discarded` that resolved it. The reconciliation ladder rechecks CT at
# 60s and then runs two nt_executions recovery probes; the observed 2026-08-07
# pairs landed at 88-120s. 300s leaves headroom for a slow probe while keeping
# the window far too short for an UNRELATED discard — a CT-acked order NT
# silently refused, the April-22 phantom class — to be mispaired against an
# unknown outcome from earlier in the session.
UNKNOWN_OUTCOME_DISCARD_PAIR_WINDOW_SECONDS = 300.0


def _pair_unknown_outcome_discards(
    unknown_events,
    discard_events,
    window_secs: float = UNKNOWN_OUTCOME_DISCARD_PAIR_WINDOW_SECONDS,
) -> int:
    """#1503 — count orders whose UNKNOWN webhook outcome was PROVEN fill-less.

    ``unknown_events`` is ``[(utc_ts, reason), ...]`` from the #1379
    ``order_outcome_unknown`` marker; ``discard_events`` is ``[utc_ts, ...]``
    from ``ct_fill_discarded``. Returns the number of unknown-outcome orders
    that a discard resolved within ``window_secs``.

    **Pairing, not counting** — deliberately. ``ct_fill_discarded`` also fires
    for an order that was cleanly ACKed and simply never filled (CT acked, NT
    silently refused: the V4.1.16 phantom-position class). That is a genuine
    divergence and must keep reaching Category I, so a bare per-day count of
    discards would over-attribute. Each discard is consumed at most once, must
    fall at or AFTER its unknown outcome, and must land inside the window.

    Greedy earliest-first matching is optimal here because both sequences are
    sorted and every unknown shares one window length: taking the earliest
    eligible discard can never strand a later unknown that the same discard
    would have served.
    """
    unknowns = sorted(ts for ts, _ in (unknown_events or []) if ts is not None)
    discards = sorted(ts for ts in (discard_events or []) if ts is not None)
    consumed = [False] * len(discards)
    paired = 0
    for u in unknowns:
        for i, d in enumerate(discards):
            delta = (d - u).total_seconds()
            if delta < 0:
                continue
            if delta > window_secs:
                # Sorted ascending — every later discard is further out too.
                break
            if consumed[i]:
                continue
            consumed[i] = True
            paired += 1
            break
    return paired


def classify_order_outcome_evidence(
    strategy_id: int, log_info: dict | None, persisted_outcomes=None
) -> tuple[str | None, str | None]:
    """Classify terminal evidence for timeout-originated entry attempts.

    This intentionally does not infer an outcome from a later position: without
    an order-level linkage, that position could be a different candidate.  A
    paired discard is positive evidence that this attempt was flat/no-fill;
    an unpaired UNKNOWN remains unverified.  Both are audit-degraded, never a
    clean no-trade result.
    """
    log_info = log_info or {}
    unknowns = list(
        (log_info.get("order_outcome_unknown_events_by_strategy") or {}).get(
            strategy_id, []
        ) or []
    )
    persisted = [str(status).lower() for status in (persisted_outcomes or [])]
    # A durable Discarded row is itself an attempted, confirmed-flat/no-fill
    # execution even if the journal rotated before its UNKNOWN marker can be
    # parsed. It must not be collapsed into a quiet no-trade day.
    if not unknowns:
        if "discarded" in persisted:
            return (
                "attempted_confirmed_no_fill",
                f"{persisted.count('discarded')} persisted Discarded order(s) have no fill price",
            )
        if "unknown" in persisted:
            return (
                "attempted_unverified",
                f"{persisted.count('unknown')} persisted Unknown order(s) have no fill price",
            )
        return None, None
    discarded = _pair_unknown_outcome_discards(
        unknowns,
        (log_info.get("ct_fill_discarded_events_by_strategy") or {}).get(
            strategy_id, []) or [],
    )
    unresolved = len(unknowns) - discarded
    if unresolved:
        return (
            "attempted_unverified",
            f"{unresolved} UNKNOWN broker outcome(s) remain unverified; "
            f"{discarded} attempt(s) were confirmed flat/no-fill",
        )
    return (
        "attempted_confirmed_no_fill",
        f"{discarded} attempted order(s) were confirmed flat/no-fill by reconciliation",
    )


def _count_position_cap_declines(entries, live_trades, base_tf: str, max_positions) -> int:
    """#1481 — count BT signals a ``max_positions=1`` seat could not take because
    live PROVABLY held an open position at the moment the signal became
    ACTIONABLE: its base-timeframe bar CLOSE (``signal_time + base_tf``), the
    same boundary ``_signal_is_live_entryable`` already uses.

    This is the Category-I sibling of ``apply_position_window_to_bt_entries``
    (#895/#1195), which models the same position cap for ``classify_divergence``
    but on different terms: it compares the signal's START label and keeps any
    entry with a live fill within 3 base-tf bars. On a 15m seat that shields
    both (a) a signal whose bar had not yet closed when the position opened and
    (b) a signal sitting a few minutes after a live entry — which is exactly how
    the two 2026-08-06 sid-803 signals (bars 14:45 and 16:00 UTC, actionable at
    15:00 and 16:15 inside live-held windows 14:45:28-15:13:33 and
    15:47:10-17:18:47) reached Category I as `expected_but_not_emitted` with
    `top_gate=None`. Counting them here keeps `classify_divergence` untouched.

    SAFE BY CONSTRUCTION (same anti-masking contract as #895):
      * Positive evidence only — a seat with no live position window returns 0.
      * ``max_positions == 1`` only; pyramiding/uncapped seats return 0, since
        they could legitimately stack entries while another position is open.
      * STRICT-inside only — a signal actionable AT or AFTER live's own exit
        fill is NOT counted, so "live should have re-entered once it was flat"
        still surfaces as a Category I divergence.
      * Returns a COUNT; the caller clamps the subtraction to the gap the
        #586/#837 subtractions left, so this can never over-explain a gap or
        drive the reported value negative.
    """
    if max_positions != 1 or not entries or not live_trades:
        return 0

    windows = []
    for lt in live_trades:
        try:
            opened = _ts_naive(lt["opened_at"])
        except (KeyError, TypeError, ValueError):
            continue
        closed_raw = lt.get("closed_at") if hasattr(lt, "get") else None
        closed = None
        if closed_raw is not None:
            try:
                closed = _ts_naive(closed_raw)
            except (KeyError, TypeError, ValueError):
                closed = None
        windows.append((opened, closed))

    if not windows:
        return 0

    bar_close_offset = pd.Timedelta(minutes=TF_MINUTES.get(base_tf, 1))
    declines = 0
    for entry in entries:
        try:
            actionable = _ts_naive(entry["time"]) + bar_close_offset
        except (KeyError, TypeError, ValueError):
            continue
        for opened, closed in windows:
            # closed_at None => still open at audit time: live held from
            # `opened` through the rest of the session and could not re-enter.
            if (actionable > opened) if closed is None else (opened < actionable < closed):
                declines += 1
                break
    return declines


def classify_divergence(strategy, bt_entries, live_trades, rejections, tf_minutes_val, log_info=None,
                        position_window_suppressed=False):
    """Classify the divergence into categories A-H (requires backtest signals).

    `log_info` (optional, #308): the parse_executor_logs() result. When
    passed, the F_BUG_EXTRA_TRADES branch consults dedup_skip_strategy_ids
    to distinguish data-source drift (`B_DATA_SOURCE_DRIFT`) from an
    actual executor bug. When `log_info` is None (legacy callers, unit
    tests without log fixtures), behavior is unchanged.
    """
    bt_count = len(bt_entries) if bt_entries else 0
    live_count = len(live_trades)

    if bt_count == 0 and live_count == 0:
        return "A_MATCH", "No trades in BT or live (ok)"

    # Direction comparison
    bt_dirs = [e["action"] for e in (bt_entries or [])]
    live_dirs = [t["action"] for t in live_trades]

    # Timing tolerance: within base_tf bars
    timing_tolerance_secs = tf_minutes_val * 60 * 3  # 3 bars of slack

    # Check C: flat-gate divergence (BT >> Live)
    if bt_count > live_count * C_FLAT_GATE_BT_LIVE_RATIO and live_count > 0:
        # Verify first trade timing matches within 3 bars
        if bt_entries:
            bt_first = pd.Timestamp(bt_entries[0]["time"]).tz_convert(None) if pd.Timestamp(bt_entries[0]["time"]).tzinfo else pd.Timestamp(bt_entries[0]["time"])
            live_first = pd.Timestamp(live_trades[0]["opened_at"])
            if abs((bt_first - live_first).total_seconds()) < timing_tolerance_secs * 5:
                return "C_FLAT_GATE", f"BT={bt_count} >> Live={live_count} (high-frequency strategy, flat gate expected)"

    # Check A: exact match
    if bt_count == live_count and bt_dirs == live_dirs:
        # #761 anti-masking: for a strategy whose BT was risk-gate-suppressed
        # (apply_risk_gate_to_bt_entries dropped post-gate entries) OR position-window-
        # suppressed (#895 apply_position_window_to_bt_entries dropped in-position re-entries),
        # equal count+direction is NOT sufficient. Suppression can manufacture a count
        # coincidence — a MISSED pre-suppression BT signal + a PHANTOM live trade both reduce
        # to count 1, same direction — that the count-only check would false-label A_MATCH,
        # masking two real bugs (the :509 anti-criterion). For these strategies require the
        # surviving entries to actually PAIR within timing tolerance; otherwise fall through so
        # the divergence is surfaced. Non-suppressed strategies are unaffected (byte-identical).
        if (not _strategy_had_risk_gate(strategy, log_info) and not position_window_suppressed) or (
            count_unmatched_bt_entries(bt_entries, live_trades, timing_tolerance_secs) == 0
        ):
            # #571 Ask #3a — a would-be A_MATCH whose fill is entry_suspect is a
            # stale-fill phantom (correct entry signal, frozen price), NOT a clean
            # match → B_DATA_SOURCE (its phantom P&L, the 2026-06-10 +$9,724 day /
            # real follower −$920, is then broken out by build_suspect_pnl_line).
            # SCOPED to the A_MATCH path ONLY (PR #894 Forge HIGH / Engineer MED): a
            # co-occurring real executor bug fails this count/direction match and
            # falls through to the F_ branches below, so it still surfaces as F_BUG
            # rather than being masked into the acceptable-variance B_DATA_SOURCE
            # bucket (#700 "surface F_BUG loudly, never silently downgrade" doctrine).
            n_suspect = sum(1 for t in live_trades if t.get("entry_suspect"))
            if n_suspect:
                return "B_DATA_SOURCE", (
                    f"{n_suspect} entry_suspect stale-fill round-trip(s) — frozen NT "
                    f"feed (#564/#571); phantom P&L, not a clean match"
                )
            return "A_MATCH", f"BT={bt_count} Live={live_count} directions match"

    # Check F: phantom trades (live with no BT signal)
    if bt_count == 0 and live_count > 0:
        return "F_BUG_PHANTOM_TRADES", f"{live_count} live trades with 0 BT signals"

    # Check B/F: signal count close — pair by BAR-TIME, not list index (#460).
    #
    # The old code compared bt_dirs[i] vs live_dirs[i] positionally. One
    # legitimately-skipped BT signal (an in-position re-entry live doesn't
    # take, or an IBKR-vs-parquet data-source miss) shifts every later live
    # entry by one index, so same-bar matches get compared against the wrong
    # BT entry and read as a direction flip. detect_direction_flips pairs by
    # mutual-nearest bar-time and only counts an OPPOSITE-action coincident
    # pair as a real flip; benign skips/drift produce zero flips.
    if abs(bt_count - live_count) <= 2:
        flips = detect_direction_flips(bt_entries, live_trades, timing_tolerance_secs)
        if flips:
            # Session-open exemption (#460): a flipped SESSION-OPEN signal is
            # data-source divergence, not an executor bug. Test each flip's
            # UNMAPPED BT-signal timestamp — NOT live_trades[0], which can land
            # later in the session precisely when the open signal was the one
            # that diverged (GC-205 shape).
            mid_session_flips = [
                f
                for f in flips
                if abs(
                    (
                        f["bt_time"]
                        - f["bt_time"].replace(hour=13, minute=30, second=0, microsecond=0)
                    ).total_seconds()
                )
                >= 1800  # outside 30 min of 13:30 UTC session open
            ]
            if not mid_session_flips:
                return "B_DATA_SOURCE", f"Direction mismatch near session open ({len(flips)} flip(s))"
            # Executor direction-fidelity gate (#694). F_BUG_DIRECTION_MISMATCH
            # attributes a BT-vs-live direction flip to the EXECUTOR — but the
            # executor executes the strategy's emitted signal VERBATIM; it never
            # independently picks direction. A flip is an executor bug ONLY when
            # the actual FILL direction (live_positions.quantity sign — an
            # INDEPENDENT source from the emit log) differs from the strategy's
            # nearest emitted direction. When every flipped fill matches its
            # nearest emit (executor faithful), the BT-vs-live divergence is
            # upstream signal/data drift (RTY.v.0 orb = the #366 41%-bar-drift
            # class) → B_DATA_SOURCE_DRIFT. Fail LOUD — keep F_BUG — when
            # log_info/emit data is absent, a flipped fill has NO nearby emit to
            # validate against, or any fill's direction differs from its nearest
            # emit (a real executor-side flip; the #700 masking-hole guard).
            #
            # NOTE: this compares the emit log vs the broker FILL — NOT
            # signal_emit vs executing_signal, which both echo the same signal
            # dict and so can never disagree (a vacuous self-comparison).
            strategy_id = _strategy_id_of(strategy)
            emit_events = []
            if log_info is not None and strategy_id is not None:
                emit_events = (
                    log_info.get("signal_emit_events_by_strategy") or {}
                ).get(strategy_id) or []
            if emit_events and all(
                _live_fill_matches_nearest_emit(
                    f["live_time"], f["live_action"], emit_events, timing_tolerance_secs
                )
                for f in mid_session_flips
            ):
                return "B_DATA_SOURCE_DRIFT", (
                    f"{len(mid_session_flips)} BT-vs-live direction flip(s) mid-session, but every "
                    f"flipped live fill matched the strategy's nearest emitted direction (executor "
                    f"faithful) — upstream signal/data drift, not an executor bug (#694)"
                )
            return "F_BUG_DIRECTION_MISMATCH", f"{len(mid_session_flips)} direction mismatch(es) mid-session"
        return "B_DATA_SOURCE", f"BT={bt_count} Live={live_count} close (timing/skip drift)"

    # Live > BT significantly — distinguish data-source drift from executor bug
    # (#308, refined #457).
    #
    # On an OVER-firing strategy (live > bt + 2), only three signatures are
    # genuine executor bugs:
    #   (a) extras CLUSTERED on a single bar → dedup misfire (#43, V4.1.12)
    #   (b) an unmapped BT signal with a time-COINCIDENT unmapped live extra →
    #       compound badness: the executor missed the real signal AND emitted an
    #       extra at nearly the same time (#308 H-2, either action direction)
    #   (c) an unmapped BT signal OUTSIDE the live trading envelope → live was
    #       not trading when BT signalled (isolated missed signal /
    #       session-window bug; preserves #308 anti-criterion #3)
    #
    # Everything else is B_DATA_SOURCE_DRIFT — bar-drift between the live IBKR
    # feed and the BT parquet cache. Two #308 signals were retired here because
    # they false-flagged churny-but-faithful strategies (#457, S75 YM ORB):
    #   - An unmapped BT entry that is ISOLATED (no coincident unmapped live)
    #     and falls INSIDE the live envelope is NOT a missed signal: a tight-SL
    #     churner takes so many entries that some BT signals land in the gaps
    #     between live's (more frequent) entries. The old check required
    #     bt_unmatched == 0 regardless of WHERE/whether an extra coincided; the
    #     (b)+(c) split keeps only the genuine cases loud.
    #   - A `signal_bar_dedup_skip` log is the dedup WORKING (it caught a
    #     same-bar re-entry), NOT a misfire. A real misfire surfaces as
    #     CLUSTERED extras (a), checked independently. The old code treated the
    #     skip-log's mere PRESENCE as bug-evidence — the exact inversion that
    #     mislabeled S75 "dedup misfired" while the dedup was working correctly.
    if live_count > bt_count + 2:
        # Conservative-default rule (hunter H-1): if we can't identify the
        # strategy ID, route to F_BUG_EXTRA_TRADES (loud) rather than silently
        # downgrade on missing metadata.
        strategy_id = _strategy_id_of(strategy)
        if strategy_id is None:
            return "F_BUG_EXTRA_TRADES", (
                f"Live={live_count} > BT={bt_count} "
                "(strategy_id unavailable from row metadata — cannot validate drift hypothesis)"
            )

        bar_seconds = tf_minutes_val * 60
        extras_clustered = check_extras_clustered_on_single_bar(
            live_trades, bt_entries, timing_tolerance_secs, bar_seconds
        )
        # Compound coincidence is "missed signal + extra at NEARLY THE SAME
        # instant" — an ABSOLUTE window, NOT the 3×base_tf mapping tolerance.
        # On a 15m base_tf the latter is 2700s (45 min): an over-firing drift
        # strategy then has an unmapped live within window of nearly every
        # unmapped BT by density alone, false-flagging F_BUG (#683: S210/S220
        # 15m trend_mtf ES.v.0 flagged while S311 1m — MORE extras — correctly
        # read DRIFT). Cap so the bar-scaled window can't inflate the signature;
        # genuine same-bar double-fires remain covered by extras_clustered.
        compound_window = min(timing_tolerance_secs, COMPOUND_COINCIDENCE_MAX_SECS)
        # Action-direction guard for the compound signature applies ONLY to
        # confirmed-drift EMA-crossover types (#691/#692/#693). For those an
        # opposite-action near-coincidence is a benign EMA whipsaw; for every
        # other type it stays a loud compound F_BUG (a genuine opposite-direction
        # over-fire must not be silently downgraded to drift — #700 masking hole,
        # caught by cross-vendor audit: the over-firing branch never reaches
        # detect_direction_flips, so this branch is the only surface for it).
        drift_prone = _strategy_type_of(strategy) in DRIFT_PRONE_STRATEGY_TYPES
        compound_coincident = count_compound_coincident_unmapped(
            bt_entries, live_trades, compound_window, same_action_only=drift_prone
        )
        _, bt_unmatched_outside = count_unmatched_bt_inside_live_envelope(
            bt_entries, live_trades, timing_tolerance_secs
        )

        if not extras_clustered and compound_coincident == 0 and bt_unmatched_outside == 0:
            return "B_DATA_SOURCE_DRIFT", (
                f"Live={live_count} > BT={bt_count} — extras isolated and distributed "
                f"across bars within the live trading envelope "
                f"({live_count - bt_count} extras likely from data-feed drift on an "
                "over-firing strategy, not an executor bug)"
            )

        reasons = []
        if bt_unmatched_outside > 0:
            reasons.append(f"{bt_unmatched_outside} unmapped BT outside live envelope")
        if compound_coincident > 0:
            reasons.append(f"{compound_coincident} unmapped BT with coincident live extra")
        if extras_clustered:
            reasons.append("extras clustered on single bar")
        reason_str = "; ".join(reasons) if reasons else "executor-bug signature"
        return "F_BUG_EXTRA_TRADES", f"Live={live_count} > BT={bt_count} ({reason_str})"

    # BT > Live: only positively logged permissible stops can explain the
    # missing submissions. A timestamped stop must precede EVERY unmatched BT
    # entry; a DLL event without a timestamp stays loud because it cannot bound
    # the missing-submission window. This branch remains after phantom/data
    # quality classification, so those stronger evidence categories retain
    # priority over a risk-gate explanation.
    if bt_count > live_count:
        stop_category, stop_detail = _permissible_stop_assessment(
            strategy, bt_entries, live_trades, log_info, timing_tolerance_secs
        )
        if stop_category is not None:
            return (
                stop_category,
                f"BT={bt_count} > Live={live_count} ({bt_count - live_count} missing submission(s); "
                f"{stop_detail})",
            )
        detail = stop_detail or "no permissible DLL/lifecycle stop established"
        return (
            "I_SUPPRESSION_DIVERGENCE",
            f"BT={bt_count} > Live={live_count} ({bt_count - live_count} missing submission(s); "
            f"{detail})",
        )

    return "UNKNOWN", f"BT={bt_count} Live={live_count} uncategorized"


def _historical_policy_veto_counts(
    deprecated_blocks: Mapping[str, int] | None,
) -> dict[str, int]:
    """Return positive same-audit-day retired-veto marker counts only.

    ``parse_executor_logs`` is MT-day bounded and persisted maxDD hydration adds
    a count only for an event inside that same window.  Keep this normalization
    at the display boundary too: a carried ``historical_max_drawdown_*`` ID or
    prior-day persisted row must never manufacture current-day parity detail.
    """
    return {
        str(reason): int(count)
        for reason, count in (deprecated_blocks or {}).items()
        if int(count) > 0
    }


def _historical_policy_veto_forensic_note(
    deprecated_blocks: Mapping[str, int] | None,
) -> str:
    """Render retired policy markers as forensic context, never outcome proof."""
    counts = _historical_policy_veto_counts(deprecated_blocks)
    if not counts:
        return ""
    reasons = ", ".join(
        f"{reason}={count}" for reason, count in sorted(counts.items())
    )
    marker_count = sum(counts.values())
    return (
        " [HISTORICAL RALPH POLICY VETO] same-day historical Ralph policy-veto "
        f"marker(s): {reasons} (markers={marker_count}, not trades or submissions). "
        "This is not proof of broker rejection and cannot explain missing submissions."
    )


def _format_historical_maxdd_policy_marker_strategies(strategy_ids) -> str:
    """Render compatibility-key maxDD IDs without claiming a live disable."""
    ids = sorted(int(strategy_id) for strategy_id in strategy_ids)
    return (
        f"Historical maxDD policy-marker strategies: {ids} "
        "(historical Ralph veto telemetry only; maxDD is diagnostic-only, "
        "not a live disable)"
    )


def _apply_historical_policy_veto_context(
    category: str,
    explanation: str,
    deprecated_blocks: Mapping[str, int] | None,
    *,
    live_count: int,
    broker_rejection_count: int = 0,
    permissible_stop_established: bool = False,
) -> tuple[str, str]:
    """Attach retired-veto telemetry without erasing stronger live evidence.

    Historical discretionary markers are forensic receipts, not submissions or
    trades. They can turn only a no-fill, otherwise quiet outcome into Category
    I when no current permissible stop was established; concrete B/F/G,
    broker-outcome, and positive DLL/operator/lifecycle-stop verdicts retain
    their own classifications.
    """
    if not deprecated_blocks:
        return category, explanation

    counts = _historical_policy_veto_counts(deprecated_blocks)
    if not counts:
        return category, explanation
    # Retain the established wording for existing log consumers, while the
    # shared note explicitly states that this is historical Ralph telemetry,
    # not broker-rejection evidence.
    broker_note = (
        f" Broker rejection evidence remains separate: {broker_rejection_count} order(s)."
        if broker_rejection_count > 0 else ""
    )
    note = (
        "[HISTORICAL POLICY VETO] historical discretionary policy-veto marker(s)."
        + _historical_policy_veto_forensic_note(counts)
        + broker_note
    )
    if note not in explanation:
        explanation = f"{explanation} {note}".strip()

    # A same-day retired veto is a Category-I forensic concern only when the
    # strategy has no real fill and the base outcome is otherwise quietly clean
    # or unexplained. A positively established DLL/operator/lifecycle gate is
    # stronger current-day evidence and remains D_RISK_GATE; the retired marker
    # is appended above for forensics only. Never overwrite B/F/G/broker-outcome
    # verdicts, and never let a carried historical marker manufacture Category I.
    if (
        live_count == 0
        and not permissible_stop_established
        and category in {"A_MATCH", "UNKNOWN"}
    ):
        category = "I_SUPPRESSION_DIVERGENCE"
    return category, explanation


def classify_strategy_log_based(strategy_id, strategy_type_id, instrument_id, live_trades, rejections, log_info):
    """Log-based classification — uses executor logs + DB, no backtest signal generation.

    Less precise than full backtest comparison but runs in milliseconds per strategy.
    Use --run-backtests for A/B/C/D/E/F/G/H classification.
    """
    live_count = len(live_trades)
    total_pnl = sum(t["pnl"] for t in live_trades)

    # G: persistent data quality issues
    data_unavail_count = sum(1 for r in rejections if r and "Market data unavailable" in r)
    if data_unavail_count >= 2 and live_count == 0:
        return _apply_historical_policy_veto_context(
            "G_DATA_QUALITY",
            f"Market data unavailable ({data_unavail_count} rejections, 0 fills)",
            (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(strategy_id, {}),
            live_count=live_count,
            broker_rejection_count=len(rejections),
        )

    # D: only explicit operator/lifecycle stops and configured DLL remain
    # permissible under the activation contract. Historical maxDD markers are
    # handled below as deprecated policy evidence, never as D_RISK_GATE.
    operator_windows = log_info.get("operator_disable_windows_by_strategy") or {}
    operator_still_disabled = any(
        end is None for _, end in operator_windows.get(strategy_id, [])
    )
    if strategy_id in log_info.get("operator_disabled_strategy_ids", set()) and operator_still_disabled:
        return _apply_historical_policy_veto_context(
            "D_RISK_GATE", "explicit operator disable — entry stop is permitted",
            (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(strategy_id, {}),
            live_count=live_count,
            broker_rejection_count=len(rejections),
        )
    lifecycle_windows = log_info.get("lifecycle_stop_windows_by_strategy")
    graduation_windows = log_info.get("graduation_disable_windows_by_strategy")
    lifecycle_still_active = (
        lifecycle_windows is None
        or any(end is None for _, end in lifecycle_windows.get(strategy_id, []))
        or any(end is None for _, end in (graduation_windows or {}).get(strategy_id, []))
    )
    if strategy_id in log_info.get("lifecycle_stop_strategy_ids", set()) and lifecycle_still_active:
        return _apply_historical_policy_veto_context(
            "D_RISK_GATE", "configured graduation/payout lifecycle stop",
            (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(strategy_id, {}),
            live_count=live_count,
            broker_rejection_count=len(rejections),
        )

    # D: daily_loss_limit from log
    dll_logged = strategy_id in log_info.get("daily_loss_limit_strategy_ids", set())
    if dll_logged and _risk_gate_cutoff_for_reason(log_info, strategy_id, "daily_loss_limit") is not None:
        return _apply_historical_policy_veto_context(
            "D_RISK_GATE",
            (
                "daily_loss_limit hit (no new entries)"
                if live_count == 0
                else f"daily_loss_limit hit mid-session after {live_count} trade(s)"
            ),
            (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(strategy_id, {}),
            live_count=live_count,
            broker_rejection_count=len(rejections),
        )
    if dll_logged and live_count == 0:
        return _apply_historical_policy_veto_context(
            "I_SUPPRESSION_DIVERGENCE",
            "daily_loss_limit was logged, but its timestamp is unavailable; "
            "the marker cannot establish when missing submissions were permitted to stop",
            (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(strategy_id, {}),
            live_count=live_count,
            broker_rejection_count=len(rejections),
        )

    if live_count == 0:
        category, explanation = (
            "UNKNOWN", "no trades and no permissible DLL/lifecycle stop evidence"
        )
    else:
        # #571 Ask #3a — a would-be LIVE_NO_BT with an entry_suspect fill is a
        # stale-fill phantom → B_DATA_SOURCE. SCOPED to the LIVE_NO_BT path (below the
        # G_DATA_QUALITY / D_RISK_GATE returns above) so an emergency-disabled or
        # data-quality strategy isn't masked into acceptable-variance (PR #894 review).
        n_suspect = sum(1 for t in live_trades if t.get("entry_suspect"))
        if n_suspect:
            category, explanation = "B_DATA_SOURCE", (
                f"{n_suspect} entry_suspect stale-fill round-trip(s) — frozen NT feed "
                f"(#564/#571); phantom P&L, not LIVE_NO_BT"
            )
        else:
            # Strategy had trades — summarize but note no BT comparison available.
            avg_dur = sum(t["duration_secs"] for t in live_trades) / live_count
            category, explanation = "LIVE_NO_BT", (
                f"{live_count} trade(s), pnl=${total_pnl:,.2f}, avg_dur={avg_dur:.0f}s "
                f"(pass --run-backtests for A/B/C/D/E/F/G/H classification)"
            )

    deprecated = (log_info.get("deprecated_policy_blocks_by_strategy") or {}).get(
        strategy_id, {}
    )
    return _apply_historical_policy_veto_context(
        category,
        explanation,
        deprecated,
        live_count=live_count,
        broker_rejection_count=max(
            len(rejections),
            int((log_info.get("order_rejected_by_strategy") or {}).get(strategy_id, 0)),
        ),
    )


def _mt_business_day_utc_range(target_date) -> tuple[datetime, datetime]:
    """Return the (utc_start, utc_end) datetime pair bounding the MT-local
    civil day for `target_date` (issue #322 MEDIUM 1).

    The MT business day [00:00 MT, 23:59:59 MT] straddles a UTC date
    boundary — its UTC range is [06:00 UTC `target_date`, 05:59:59 UTC
    `target_date + 1`] (DST-aware via pytz). Returning the UTC datetimes
    lets the log-line filter accept lines stamped either UTC date.

    Critical fix shape for `parse_executor_logs`: a substring-grep for
    `target_date.isoformat()` against UTC-stamped log lines silently
    skips signals emitted 21:00-23:59 MT (which are stamped with the
    NEXT UTC calendar date). See issue #322 for receipts.
    """
    if isinstance(target_date, datetime):
        target_date = target_date.date()
    mt_midnight = MT.localize(datetime.combine(target_date, dtime(0, 0, 0)))
    mt_end_of_day = MT.localize(
        datetime.combine(target_date, dtime(23, 59, 59, 999999))
    )
    utc_start = mt_midnight.astimezone(pytz.UTC)
    utc_end = mt_end_of_day.astimezone(pytz.UTC)
    return utc_start, utc_end


# Log timestamp format produced by engine/src/live/__main__.py — `logging.basicConfig`
# emits `%(asctime)s` = `YYYY-MM-DD HH:MM:SS,mmm` in UTC (dora VPS runs UTC).
# Anchored at column 0 with a 4-digit year so we never substring-match a stray
# date elsewhere in the line body.
_LOG_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})")


def _has_historical_policy_marker(line: str, marker: str) -> bool:
    """Match a retired blocking marker, never its diagnostic-only successor.

    Current producers emit ``*_observed`` and ``*_telemetry_missing`` to report
    missing telemetry without claiming an entry was blocked. Historical bare
    markers remain forensic evidence of an actual discretionary veto. The
    original max-drawdown breaker also emitted the exact ``*_real`` variant;
    retain that durable spelling without accepting new diagnostic suffixes.
    """
    accepted_markers = (marker,)
    if marker == "max_drawdown_hit_disabling":
        accepted_markers += ("max_drawdown_hit_disabling_real",)
    alternatives = "|".join(re.escape(value) for value in accepted_markers)
    return re.search(
        rf"(?<![A-Za-z0-9_])(?:{alternatives})(?![A-Za-z0-9_])", line
    ) is not None


def _record_softblock_span(patterns: dict, sid: int, line: str) -> None:
    """Update the [first_ts, last_ts] datetime span of a strategy's risk-gate
    soft-block run (#581). The unloaded-balance warning is throttled ~1/5min in
    risk.py, so the span between the first and last marker measures how much of
    the session the soft-block covered. Lines without a parseable timestamp are
    ignored (they cannot bound the span)."""
    tm = _LOG_TIMESTAMP_RE.match(line)
    if not tm:
        return
    try:
        ts = datetime.strptime(f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    span = patterns["risk_gate_softblock_span_by_strategy"].get(sid)
    if span is None:
        patterns["risk_gate_softblock_span_by_strategy"][sid] = [ts, ts]
    else:
        if ts < span[0]:
            span[0] = ts
        if ts > span[1]:
            span[1] = ts


def _record_firm_floor_span(patterns: dict, sid: int, reason: str, line: str) -> None:
    """#969 — per (sid, reason) first/last parseable timestamps. Reasons are
    tracked independently (the chronic check must attribute the span to the
    SAME reason that produced the count). A direct helper input without a
    parseable timestamp is ignored because it cannot safely bound a target-day
    span."""
    tm = _LOG_TIMESTAMP_RE.match(line)
    if not tm:
        return
    try:
        ts = datetime.strptime(f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    span_map = patterns["firm_floor_span_by_strategy_reason"]
    span = span_map.get((sid, reason))
    if span is None:
        span_map[(sid, reason)] = [ts, ts]
    else:
        if ts < span[0]:
            span[0] = ts
        if ts > span[1]:
            span[1] = ts


def _record_deprecated_policy_block(patterns: dict, sid: int, reason: str, line: str) -> None:
    """Preserve an old discretionary veto as forensic telemetry, not a gate.

    Counts describe parsed log markers only. They are never converted into a
    submission/trade count and never feed counterfactual suppression.
    """
    patterns["deprecated_policy_blocks_by_strategy"][sid][reason] += 1
    tm = _LOG_TIMESTAMP_RE.match(line)
    if not tm:
        return
    try:
        timestamp = datetime.strptime(
            f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return
    patterns["deprecated_policy_block_timestamps_by_strategy"][sid].append(timestamp)
    # Keep journal-origin evidence distinct from persisted evidence. The
    # hydration path uses this to avoid double-counting one same-day breaker
    # that appears in both the journal and blowout_events, while preserving
    # every actual journal marker (including repeated historical emissions).
    patterns["journal_deprecated_policy_block_timestamps_by_strategy_reason"][sid][reason].append(timestamp)


_RETIRED_INTRADAY_ENTRY_GATE_REASONS = frozenset({
    "intraday_apex_equity_unavailable",
    "intraday_apex_equity_implausible",
    "intraday_apex_floor_unavailable",
    "intraday_apex_floor_breached",
})


def _record_retired_intraday_entry_gate(patterns: dict, line: str) -> None:
    """Keep the removed discretionary Apex entry veto visible as forensics only.

    These historical markers describe why old executor builds declined an
    entry. They are not positive evidence for a current gate and must never be
    added to suppression counts, gate windows, or expected-miss arithmetic.
    """
    sid_match = re.search(r"\bstrategy_id=(\d+)\b", line)
    reason_match = re.search(r"\breason=([A-Za-z0-9_]+)\b", line)
    reason = reason_match.group(1) if reason_match else None
    if sid_match and reason in _RETIRED_INTRADAY_ENTRY_GATE_REASONS:
        _record_deprecated_policy_block(
            patterns, int(sid_match.group(1)), reason, line
        )
        return

    # Malformed or future/unrecognized producer variants cannot silently
    # disappear. Bound both retained sample size and printed detail.
    patterns["retired_intraday_entry_gate_parse_misses"] += 1
    samples = patterns["retired_intraday_entry_gate_parse_miss_samples"]
    if len(samples) < 5:
        samples.append(line.strip()[:200])
    if patterns["retired_intraday_entry_gate_parse_misses"] <= 5:
        print(
            "intraday_apex_entry_blocked_parse_miss: expected strategy_id and "
            "a recognized reason; " + line.strip()[:200],
            file=sys.stderr,
        )
    elif patterns["retired_intraday_entry_gate_parse_misses"] == 6:
        print(
            "intraday_apex_entry_blocked_parse_miss: further malformed or "
            "unrecognized markers suppressed",
            file=sys.stderr,
        )


def _record_risk_gate_cutoff(
    patterns: dict, sid: int, line: str, reason: str = "daily_loss_limit"
) -> None:
    """Record the earliest parseable cutoff for one strategy and stop reason.

    Keep the legacy earliest-per-strategy value for forensic compatibility, but
    never use it to select a different reason's activation window. A DLL can
    recover and reopen, so an earlier DLL timestamp must not backdate a later
    lifecycle or operator stop.
    """
    tm = _LOG_TIMESTAMP_RE.match(line)
    if not tm:
        return
    try:
        ts = datetime.strptime(f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    by_reason = patterns.setdefault(
        "risk_gate_cutoff_ts_by_strategy_reason", defaultdict(dict)
    )[sid]
    cur = by_reason.get(reason)
    if cur is None or ts < cur:
        by_reason[reason] = ts
    cur = patterns["risk_gate_cutoff_ts_by_strategy"].get(sid)
    if cur is None or ts < cur:
        patterns["risk_gate_cutoff_ts_by_strategy"][sid] = ts


def _record_lifecycle_stop_event(patterns: dict, sid: int, line: str, action: str) -> None:
    """Keep start/release receipts so a settled eval hold cannot mask later gaps."""
    tm = _LOG_TIMESTAMP_RE.match(line)
    if not tm:
        return
    try:
        ts = datetime.strptime(f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    patterns["_lifecycle_stop_events_by_strategy"][sid].append((ts, action))


def hydrate_persisted_max_drawdown_evidence(db, target_date: date, log_info: dict) -> int:
    """Carry durable max-drawdown disables across audit-day log boundaries (#1195, #1230).

    Historical breaker rows can cross audit-day journal boundaries. Preserve the
    earliest unbroken latch run as forensic evidence, but never rehydrate it into
    a current entry veto or counterfactual filter: max-drawdown is not permitted
    to explain missing submissions under the activation contract.

    Returns the number of strategy IDs recorded. Query failure leaves Category I
    loud rather than guessing a policy explanation.
    """
    if log_info is None:
        return 0

    audit_start, audit_end = _mt_business_day_utc_range(target_date)
    rows = db.execute(text("""
        WITH last_live_entry AS (
            SELECT lp.live_strategy_id AS strategy_id,
                   MAX(lp.opened_at) AS last_entry_at
            FROM live_positions lp
            WHERE lp.opened_at <= :audit_end
            GROUP BY lp.live_strategy_id
        ),
        latch_run_start AS (
            SELECT be.strategy_id, MIN(be.occurred_at) AS occurred_at
            FROM blowout_events be
            LEFT JOIN last_live_entry le ON le.strategy_id = be.strategy_id
            WHERE be.reason IN (
                    'max_drawdown_hit_disabling',
                    'max_drawdown_hit_disabling_real'
                  )
              AND be.occurred_at <= :audit_end
              AND (le.last_entry_at IS NULL
                   OR be.occurred_at > (le.last_entry_at AT TIME ZONE 'UTC'))
            GROUP BY be.strategy_id
        )
        SELECT r.strategy_id, r.occurred_at
        FROM latch_run_start r
        JOIN live_strategies ls ON ls.id = r.strategy_id
        WHERE ls.is_enabled = true
          AND ls.max_drawdown IS NOT NULL
          AND ls.max_drawdown > 0
          AND COALESCE(ls.total_pnl, 0) + COALESCE(ls.historical_pnl, 0)
                <= -ls.max_drawdown
    """), {"audit_end": audit_end}).fetchall()

    # Retain durable historical breaker evidence for forensic reporting, but do
    # not rehydrate it into a current entry veto or counterfactual suppression.
    # A row from a preceding MT business day remains in the historical ID and
    # timestamp stores, but must not fabricate a current-day policy marker.
    historical = log_info.setdefault("historical_max_drawdown_strategy_ids", set())
    deprecated = log_info.setdefault(
        "deprecated_policy_blocks_by_strategy", defaultdict(lambda: defaultdict(int))
    )
    timestamps = log_info.setdefault(
        "deprecated_policy_block_timestamps_by_strategy", defaultdict(list)
    )
    journal_timestamps = log_info.setdefault(
        "journal_deprecated_policy_block_timestamps_by_strategy_reason",
        defaultdict(lambda: defaultdict(list)),
    )
    reason = "max_drawdown_circuit_breaker"
    added = 0
    for row in rows:
        sid = int(row[0])
        cutoff = _ts_naive(row[1]).to_pydatetime()
        event_utc = _to_utc_timestamp(row[1]).to_pydatetime()
        if sid not in historical:
            added += 1
        historical.add(sid)
        # Retain the persisted event timestamp even when its current-day
        # marker is deduplicated against the journal; it remains durable
        # forensic evidence independent of the rendered marker count.
        timestamps[sid].append(cutoff)
        # Compare against the DST-aware MT civil-day UTC range, never a naive
        # UTC calendar date. Only a breaker that actually fired in this audit
        # day is a current forensic marker; it still never filters BT entries.
        if audit_start <= event_utc <= audit_end:
            same_day_journal_marker = any(
                audit_start <= _to_utc_timestamp(timestamp).to_pydatetime() <= audit_end
                for timestamp in (journal_timestamps.get(sid, {}) or {}).get(reason, [])
            )
            # A persisted row fills a missing current-day journal receipt, but
            # never duplicates it. Journal multiplicity is already represented
            # by the parser's counter and is deliberately left untouched.
            if not same_day_journal_marker:
                deprecated[sid][reason] += 1
    return added


def _line_within_mt_day(line: str, utc_start: datetime, utc_end: datetime) -> bool:
    """Return True iff the UTC-stamped log line falls inside the MT-day
    [utc_start, utc_end] window. Lines that don't begin with a parseable
    timestamp are rejected (defense — they cannot be assigned to any day).
    """
    m = _LOG_TIMESTAMP_RE.match(line)
    if not m:
        return False
    try:
        ts = datetime.strptime(
            f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=pytz.UTC)
    except ValueError:
        return False
    return utc_start <= ts <= utc_end


def parse_executor_logs(ssh_date_str, target_date=None):
    """Parse today's executor logs for gate/dedup/rejection events.

    This runs on the VPS where the script is executed, so the journal is local.
    Also extracts per-strategy IDs for historical maxDD policy markers (under
    the compatibility ``emergency_disabled_strategy_ids`` key) and daily-loss-limit events.

    Issue #322 MEDIUM 1 — UTC log-grep drift:
      Pre-fix, this function matched only `ssh_date_str`, matching
      lines whose UTC timestamp substring contained the audit date. Signals
      emitted between 21:00-23:59 MT on `target_date` are UTC-stamped with
      the NEXT calendar day and were silently missed.

      Post-fix, the log source is the systemd journal (`journalctl -u
      ralph-live -o json`, since ralph-live logs to journal not a file as of
      2026-04-18 — issue #447). When `target_date` is provided we bound the
      journalctl window to the MT-business-day UTC range via `@epoch` args,
      then Python-filter each line precisely against the UTC range.
      Backwards-compatible: callers passing only `ssh_date_str` fall back to
      a `--since today` journalctl window.
    """
    import subprocess

    patterns = {
        "risk_block_breakdown": [],
        "order_rejected": [],
        "signal_bar_dedup_skip": 0,
        # Per-strategy dedup-misfire IDs. The classifier's
        # B_DATA_SOURCE_DRIFT branch (#308) needs to distinguish "this
        # strategy had a dedup skip" from "some other strategy in the
        # session had one" — the global count above is too coarse.
        "dedup_skip_strategy_ids": set(),
        "ibkr_stale_bars_detected": 0,
        "session_close_flattening": 0,
        "post_session_sweep_flattening": 0,
        "flatten_failed_after_retries": 0,
        "daily_loss_limit_hit": [],
        # Retired #1999 entry vetoes are retained only as same-day forensic
        # policy markers. Parse misses are counted with a bounded sample so
        # unknown legacy variants stay visible without flooding the report.
        "retired_intraday_entry_gate_parse_misses": 0,
        "retired_intraday_entry_gate_parse_miss_samples": [],
        "max_drawdown_hit": [],
        # V4.1.16: Phantom-fill / orphan telemetry. ct_fill_assumed must be 0
        # after V4.1.16 deploys (the path was removed); ct_fill_discarded > 0
        # confirms the new code is firing in production.
        "ct_fill_assumed": 0,
        "ct_fill_discarded": 0,
        "ct_late_fill_detected": 0,
        "orphan_quarantined": 0,
        "orphan_quarantine_auto_cleared": 0,
        "orphan_quarantined_strategy_ids": set(),
        # Per-strategy ID sets — used for log-based classification
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
        # Current contract: only explicit operator disable and the configured
        # graduation/payout lifecycle stop are permissible non-DLL stops.
        "operator_disabled_strategy_ids": set(),
        "lifecycle_stop_strategy_ids": set(),
        "lifecycle_stop_windows_by_strategy": {},
        "_lifecycle_stop_events_by_strategy": defaultdict(list),
        # Retain historical discretionary markers without allowing them to
        # justify a missing submission. Values are telemetry-line counts, not
        # trade counts.
        "deprecated_policy_blocks_by_strategy": defaultdict(lambda: defaultdict(int)),
        "deprecated_policy_block_timestamps_by_strategy": defaultdict(list),
        # Journal-origin timestamps are kept separately so persisted breaker
        # evidence can fill a missing journal receipt without duplicating one.
        "journal_deprecated_policy_block_timestamps_by_strategy_reason": defaultdict(
            lambda: defaultdict(list)
        ),
        # Issue #312 — signal-emission parity. Per-strategy counts of
        # `signal_emit:` log lines and per-strategy per-gate suppression-
        # marker counts so we can detect signal-suppression divergence
        # (live engine emitted N signals but executed M < N because some
        # downstream gate refused them).
        "signal_emit_by_strategy": defaultdict(int),
        "suppression_gates_by_strategy": defaultdict(lambda: defaultdict(int)),
        # Issue #694 — per-strategy signal_emit events as (utc_ts, action)
        # tuples. The F_BUG_DIRECTION_MISMATCH branch correlates each flipped
        # live FILL (live_positions.quantity sign — the ACTUAL executed
        # direction) against the strategy's nearest emitted direction. The
        # executor executes signal["action"] verbatim, so the fill direction
        # equals the producing emit's direction iff the executor was faithful;
        # a fill whose direction differs from its nearest emit is a genuine
        # executor-side flip (real F_BUG). NOTE: this compares two INDEPENDENT
        # sources (the emit log vs the broker fill) — NOT signal_emit vs
        # executing_signal, which both echo the same signal dict and so can
        # never disagree (a vacuous self-comparison; #694 cross-vendor catch).
        "signal_emit_events_by_strategy": defaultdict(list),
        # Entry gates run before signal_emit. Keep exact strategy/bar receipts
        # so a backtest-only signal can be attributed without a daily count
        # masking a different missed signal (#2004).
        "signal_emit_bar_events_by_strategy": defaultdict(set),
        "entry_gate_block_markers_by_strategy": defaultdict(list),
        # The legacy copy-leg latch is process-local.  Keep structured journal
        # identity for audit receipts, but do not treat PID/boot identity as
        # lifecycle/config continuity proof for interval attribution.
        "entry_gate_marker_receipts_by_strategy": defaultdict(list),
        # Issue #581 — per-strategy risk-gate SOFT-BLOCK capture. The
        # unloaded-balance marker is retained as historical forensic telemetry.
        # Under #2022 it cannot explain a missing submission or demote Category
        # I; its count and span preserve the evidence without inventing a stop.
        #   - by_strategy[sid][reason] -> count of soft-block markers
        #   - persistent_strategy_ids   -> seats that hit the one-shot
        #       `_persistent` escalation (risk.py: ≥15min unmeasurable = the
        #       balance feed never loaded → soft-blocked the whole gap)
        #   - span_by_strategy[sid]     -> [first_ts, last_ts] of the run
        "risk_gate_softblock_by_strategy": defaultdict(lambda: defaultdict(int)),
        "risk_gate_softblock_persistent_strategy_ids": set(),
        "risk_gate_softblock_span_by_strategy": {},
        # #969 — per (sid, reason) span map for firm-floor markers. Chronic
        # detection only consults the three PROTECTIVE reasons (#965 keeps
        # config_missing / config_error loud Category I).
        "firm_floor_span_by_strategy_reason": {},
        # Legacy forensic summary: earliest cutoff regardless of reason. Selection
        # uses the reason-specific map below so a recoverable DLL cannot backdate
        # a later lifecycle/operator stop.
        "risk_gate_cutoff_ts_by_strategy": {},
        "risk_gate_cutoff_ts_by_strategy_reason": defaultdict(dict),
        # Issue #586 item 1 — per-strategy count of ACTIONABLE signals the
        # executor discarded via the late-bucket stale-break (`late_bucket_skipped`
        # marker, emitted from generate_signal). A base_tf bucket completing
        # > max_age after its close (session-final bucket completable only at
        # reopen, halts, sparse instruments) is intentionally not acted on — the
        # backtester WOULD have taken that trade, so without this evidence the
        # gap inflates `expected_but_not_emitted` and surfaces as a phantom
        # Category I fidelity divergence. compute_signal_parity subtracts this
        # count as an EXPECTED-MISS class.
        "late_bucket_skip_by_strategy": defaultdict(int),
        # Issue #1308 — attribute broker refusals per strategy, not as suppression.
        "order_rejected_by_strategy": defaultdict(int),
        "order_rejected_reasons_by_strategy": defaultdict(list),
        # Issue #1503 — a webhook TIMEOUT is an UNKNOWN outcome, NOT a rejection
        # (#1379): the executor registers a pending order and lets the
        # reconciliation ladder decide the true outcome. When that ladder
        # exhausts every recovery it has (CT `/positions`, the nt_executions
        # fast-SL pair probe, the nt_executions entry-only probe) it logs
        # `ct_fill_discarded` — POSITIVE evidence that no broker fill exists.
        # The signal WAS emitted and the order DID leave; nothing came back.
        # That is a broker-transport miss, not an engine suppression, but it
        # fires no suppression gate, so the residual lands in Category I with
        # `top_gate=unknown` and the #982 filing rule auto-files it. Stored as
        # per-strategy (ts, reason) / ts lists so compute_signal_parity can PAIR
        # each unknown outcome with the discard that resolved it rather than
        # trusting a bare daily count.
        "order_outcome_unknown_events_by_strategy": defaultdict(list),
        "ct_fill_discarded_events_by_strategy": defaultdict(list),
        # Issue #837 — per-strategy count of actionable signals the executor
        # rejected because the market had already run in the signal's favor past
        # the bracket-scaled tolerance since the signal bar closed
        # (`stale_signal_price_moved_reject` marker, emitted from
        # generate_signal). The backtester enters at opens[i+1] the instant after
        # the signal bar, so it WOULD have taken that trade; the live executor
        # intentionally refuses to chase the already-run momentum (adverse
        # selection). Same EXPECTED-MISS class as late_bucket_skip — without this
        # evidence the gap inflates `expected_but_not_emitted` and surfaces as a
        # phantom Category I fidelity divergence. compute_signal_parity subtracts
        # this count too.
        "stale_signal_move_reject_by_strategy": defaultdict(int),
        "_log_source_empty": False,
    }

    # Issue #322 MEDIUM 1 — compute MT-bounded UTC range so signals emitted
    # 21:00-23:59 MT (stamped with the NEXT UTC date) are not silently missed.
    utc_start = utc_end = None
    if target_date is not None:
        utc_start, utc_end = _mt_business_day_utc_range(target_date)

    def _structured_journal_lines(raw: str):
        """Preserve journal boot/PID/invocation identity while accepting old text fixtures."""
        decoded = []
        for raw_line in (raw or "").splitlines():
            try:
                record = json.loads(raw_line)
            except (TypeError, ValueError):
                decoded.append((raw_line, {}))
                continue
            if not isinstance(record, Mapping) or not isinstance(record.get("MESSAGE"), str):
                decoded.append((raw_line, {}))
                continue
            line = record["MESSAGE"]
            # journald MESSAGE normally omits the logging formatter's timestamp.
            # Reconstruct it only from journald's authoritative realtime field;
            # malformed/missing timestamps stay unparseable and therefore loud.
            if not _LOG_TIMESTAMP_RE.match(line):
                try:
                    realtime = datetime.fromtimestamp(
                        int(record["__REALTIME_TIMESTAMP"]) / 1_000_000,
                        tz=timezone.utc,
                    )
                    line = f"{realtime:%Y-%m-%d %H:%M:%S},{realtime.microsecond // 1000:03d} {line}"
                except (KeyError, TypeError, ValueError, OSError):
                    pass
            decoded.append((line, {
                "boot_id": record.get("_BOOT_ID"),
                "pid": record.get("_PID"),
                "invocation_id": record.get("_SYSTEMD_INVOCATION_ID"),
            }))
        return decoded

    candidate_lines = []
    if utc_start is not None and utc_end is not None:
        start_epoch = int(utc_start.timestamp())
        end_epoch = int(utc_end.timestamp())
        try:
            result = subprocess.run(
                [
                    "journalctl",
                    "-u",
                    "ralph-live",
                    "-o",
                    "json",
                    "--since",
                    f"@{start_epoch}",
                    "--until",
                    f"@{end_epoch}",
                    "--no-pager",
                ],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode == 0:
                candidate_lines = [
                    (line, identity) for line, identity in _structured_journal_lines(result.stdout)
                    if _line_within_mt_day(line, utc_start, utc_end)
                ]
            else:
                # Distinguish "journalctl is broken/misconfigured" from a
                # genuinely quiet day — both otherwise surface as the same
                # empty freshness-guard marker (issue #447).
                print(
                    f"parse_executor_logs: journalctl exited {result.returncode}: "
                    f"{result.stderr.strip()[:500]} — treating log source as EMPTY "
                    f"(issue #447)",
                    file=sys.stderr,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # OSError covers FileNotFoundError (binary missing) +
            # PermissionError (journal ACL) + spawn-time errors, so a broken
            # journalctl routes to the guarded-empty path instead of crashing
            # the whole audit (issue #447).
            print(
                f"parse_executor_logs: journalctl spawn failed ({exc}) — "
                "treating log source as EMPTY (issue #447)",
                file=sys.stderr,
            )
            candidate_lines = []
    else:
        # Legacy today path — kept for callers that haven't been updated to
        # pass `target_date`. Logs an UTC-drift warning so the operator sees
        # that the fix is not engaged.
        try:
            result = subprocess.run(
                [
                    "journalctl",
                    "-u",
                    "ralph-live",
                    "-o",
                    "json",
                    "--since",
                    "today",
                    "--no-pager",
                ],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode == 0:
                candidate_lines = _structured_journal_lines(result.stdout)
            else:
                print(
                    f"parse_executor_logs: journalctl exited {result.returncode}: "
                    f"{result.stderr.strip()[:500]} — treating log source as EMPTY "
                    f"(issue #447)",
                    file=sys.stderr,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(
                f"parse_executor_logs: journalctl spawn failed ({exc}) — "
                "treating log source as EMPTY (issue #447)",
                file=sys.stderr,
            )
            candidate_lines = []
        print(
            "parse_executor_logs: target_date=None — falling back to legacy "
            "journalctl `--since today` window. Signals 21:00-23:59 MT may be "
            "silently missed (issue #322 MEDIUM 1).",
            file=sys.stderr,
        )

    if not candidate_lines:
        print(
            "parse_executor_logs: journalctl returned 0 lines for the audit window — log-derived telemetry will be empty (issue #447 freshness guard)",
            file=sys.stderr,
        )
        patterns["_log_source_empty"] = True
    else:
        patterns["_log_source_empty"] = False

    try:
        for line, journal_identity in candidate_lines:
            if "intraday_apex_entry_blocked" in line:
                _record_retired_intraday_entry_gate(patterns, line)
            elif "risk_block_breakdown" in line:
                patterns["risk_block_breakdown"].append(line)
            elif "order_rejected" in line:
                patterns["order_rejected"].append(line)
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    reason_match = re.search(r"error=(.*)$", line)
                    reason = reason_match.group(1).strip()[:200] if reason_match else "unknown"
                    patterns["order_rejected_by_strategy"][sid] += 1
                    patterns["order_rejected_reasons_by_strategy"][sid].append(reason)
                else:
                    print(
                        f"order_rejected_parse_miss: unparseable marker "
                        f"(missing strategy_id=): {line.strip()[:200]}",
                        file=sys.stderr,
                    )
            elif "order_outcome_unknown" in line:
                # #1503 — #1379's UNKNOWN-outcome marker. Needs BOTH a
                # strategy_id and a timestamp: the timestamp is what lets the
                # pairing below bind this order to the discard that resolved
                # it, so a timeless marker is a parse MISS, never a silent
                # zero-second event (gotcha #81 / #586 review LOW).
                m = re.search(r"strategy_id=(\d+)", line)
                tm = _LOG_TIMESTAMP_RE.match(line)
                ts = None
                if tm:
                    try:
                        ts = datetime.strptime(
                            f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        ts = None
                if m and ts is not None:
                    reason_match = re.search(r"error=(.*)$", line)
                    reason = (
                        reason_match.group(1).strip().split(" — ")[0].strip()[:200]
                        if reason_match else ""
                    ) or "unknown"
                    patterns["order_outcome_unknown_events_by_strategy"][
                        int(m.group(1))
                    ].append((ts, reason))
                else:
                    print(
                        f"order_outcome_unknown_parse_miss: unparseable marker "
                        f"(missing strategy_id= or timestamp): {line.strip()[:200]}",
                        file=sys.stderr,
                    )
            elif "signal_bar_dedup_skip" in line:
                patterns["signal_bar_dedup_skip"] += 1
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["dedup_skip_strategy_ids"].add(int(m.group(1)))
            elif "late_bucket_skipped" in line:
                # Issue #586 item 1 — a late-completing base_tf bucket whose
                # actionable signals the executor intentionally discarded. Sum
                # the per-line `skipped_signals=N` so compute_signal_parity can
                # subtract them from expected_but_not_emitted (EXPECTED-MISS).
                m = re.search(r"strategy_id=(\d+)", line)
                sm = re.search(r"skipped_signals=(\d+)", line)
                if m and sm:
                    patterns["late_bucket_skip_by_strategy"][int(m.group(1))] += int(sm.group(1))
                else:
                    # A malformed marker (producer reword dropping a field) must
                    # NOT silently no-op — the subtraction it feeds is money-path
                    # (#586 review LOW). Surface it so a contract break is loud.
                    print(
                        f"late_bucket_skipped_parse_miss: unparseable marker "
                        f"(missing strategy_id= or skipped_signals=): {line.strip()[:200]}",
                        file=sys.stderr,
                    )
            elif "stale_signal_price_moved_reject" in line:
                # Issue #837 — one actionable signal the executor rejected as a
                # chased/stale entry (price ran past the bracket-scaled tolerance
                # since the signal bar closed). Each marker line == one
                # would-be-but-never-emitted trade; sum per strategy so
                # compute_signal_parity can subtract them from
                # expected_but_not_emitted (EXPECTED-MISS), mirroring
                # late_bucket_skipped.
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["stale_signal_move_reject_by_strategy"][int(m.group(1))] += 1
                else:
                    # Malformed marker (producer reword dropping strategy_id)
                    # must NOT silently no-op — it feeds a money-path subtraction.
                    print(
                        f"stale_signal_move_reject_parse_miss: unparseable marker "
                        f"(missing strategy_id=): {line.strip()[:200]}",
                        file=sys.stderr,
                    )
            elif "ibkr_stale_bars_detected" in line:
                patterns["ibkr_stale_bars_detected"] += 1
            elif "session_close_flattening" in line:
                patterns["session_close_flattening"] += 1
            elif "post_session_sweep_flattening" in line:
                patterns["post_session_sweep_flattening"] += 1
            elif "flatten_failed_after_retries" in line:
                patterns["flatten_failed_after_retries"] += 1
            elif "daily_loss_limit_hit" in line:
                patterns["daily_loss_limit_hit"].append(line)
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["daily_loss_limit_strategy_ids"].add(sid)
                    _record_risk_gate_cutoff(
                        patterns, sid, line, "daily_loss_limit"
                    )
            elif _has_historical_policy_marker(line, "max_drawdown_hit_disabling"):
                # Historical incident evidence only. The current activation
                # contract no longer permits a maxDD breaker to veto entries.
                patterns["max_drawdown_hit"].append(line)
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["emergency_disabled_strategy_ids"].add(sid)
                    _record_deprecated_policy_block(
                        patterns, sid, "max_drawdown_circuit_breaker", line
                    )
            elif "strategy_disabled_by_operator" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["operator_disabled_strategy_ids"].add(sid)
                    _record_risk_gate_cutoff(
                        patterns, sid, line, "operator_disable"
                    )
            elif (
                "eval_profit_take_flattened_awaiting_settlement" in line
                or "entry_deferred_dropped_eval_settlement_pending" in line
            ):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["lifecycle_stop_strategy_ids"].add(sid)
                    _record_risk_gate_cutoff(
                        patterns, sid, line, "lifecycle_stop"
                    )
                    _record_lifecycle_stop_event(patterns, sid, line, "stop")
            elif "eval_profit_take_released_below_target" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    _record_lifecycle_stop_event(
                        patterns, int(m.group(1)), line, "release"
                    )
            # Issue #581 — risk-gate SOFT-BLOCK (unloaded real balance). The
            # `_persistent` escalation line CONTAINS the base marker substring,
            # so it MUST be matched FIRST, else the base branch swallows it and
            # the persistent (session-covering) signal is lost.
            elif _has_historical_policy_marker(
                line, "max_drawdown_real_balance_unloaded_persistent"
            ):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["risk_gate_softblock_persistent_strategy_ids"].add(sid)
                    patterns["risk_gate_softblock_by_strategy"][sid]["max_drawdown_real_balance_unloaded"] += 1
                    _record_softblock_span(patterns, sid, line)
                    _record_deprecated_policy_block(
                        patterns, sid, "max_drawdown_real_balance_unloaded", line
                    )
            elif _has_historical_policy_marker(
                line, "max_drawdown_real_balance_unloaded"
            ):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["risk_gate_softblock_by_strategy"][sid]["max_drawdown_real_balance_unloaded"] += 1
                    _record_softblock_span(patterns, sid, line)
                    _record_deprecated_policy_block(
                        patterns, sid, "max_drawdown_real_balance_unloaded", line
                    )
            elif "ct_fill_assumed" in line:
                patterns["ct_fill_assumed"] += 1
            elif "ct_fill_discarded" in line:
                patterns["ct_fill_discarded"] += 1
                # #1503 — per-strategy timestamps so an unknown-outcome order
                # can be paired with the discard that PROVED no broker fill
                # exists. The aggregate counter above is unchanged.
                m = re.search(r"strategy_id=(\d+)", line)
                tm = _LOG_TIMESTAMP_RE.match(line)
                ts = None
                if tm:
                    try:
                        ts = datetime.strptime(
                            f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        ts = None
                if m and ts is not None:
                    patterns["ct_fill_discarded_events_by_strategy"][
                        int(m.group(1))
                    ].append(ts)
                else:
                    print(
                        f"ct_fill_discarded_parse_miss: unparseable marker "
                        f"(missing strategy_id= or timestamp): {line.strip()[:200]}",
                        file=sys.stderr,
                    )
            elif "ct_late_fill_detected" in line:
                patterns["ct_late_fill_detected"] += 1
            elif "orphan_quarantined:" in line or "orphan_quarantine_restored" in line:
                patterns["orphan_quarantined"] += 1
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["orphan_quarantined_strategy_ids"].add(int(m.group(1)))
            elif "orphan_quarantine_auto_cleared" in line:
                patterns["orphan_quarantine_auto_cleared"] += 1
            # Issue #312 — signal-emission parity (per-strategy)
            # signal_emit: each occurrence is one live signal emission. The
            # classifier compares this count against fills + backtest
            # signals to surface "live engine emitted but downstream gate
            # refused" — exactly the V4.1.24 class PMC missed for weeks.
            elif "signal_emit:" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid = int(m.group(1))
                    patterns["signal_emit_by_strategy"][sid] += 1
                    # #694 — record (utc_ts, action) so a flipped live fill can
                    # be correlated against the strategy's emitted direction.
                    am = re.search(r"action=(\w+)", line)
                    tm = _LOG_TIMESTAMP_RE.match(line)
                    if am and tm:
                        try:
                            ts = datetime.strptime(
                                f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S"
                            )
                        except ValueError:
                            ts = None
                        if ts is not None:
                            patterns["signal_emit_events_by_strategy"][sid].append(
                                (ts, am.group(1))
                            )
                    bm = re.search(r"bar_time=(\d{4}-\d{2}-\d{2}T?\s?\d{2}:\d{2}:\d{2})", line)
                    if bm and am:
                        try:
                            bar_ts = _ts_naive(bm.group(1)).to_pydatetime()
                            patterns["signal_emit_bar_events_by_strategy"][sid].add(
                                (bar_ts, am.group(1))
                            )
                        except (TypeError, ValueError):
                            pass
            elif "entry_gate_blocked:" in line:
                sid_match = re.search(r"strategy_id=(\d+)", line)
                reason_match = re.search(r"reason=([a-z_]+)", line)
                tm = _LOG_TIMESTAMP_RE.match(line)
                if sid_match and reason_match and tm:
                    try:
                        ts = datetime.strptime(
                            f"{tm.group(1)} {tm.group(2)}", "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        pass
                    else:
                        reason = reason_match.group(1)
                        sid = int(sid_match.group(1))
                        patterns["entry_gate_block_markers_by_strategy"][sid].append(
                            (ts, reason)
                        )
                        patterns["entry_gate_marker_receipts_by_strategy"][sid].append({
                            "marker_at": ts.isoformat(), "reason": reason,
                            "journal_identity": dict(journal_identity),
                        })
            # Issue #312 — per-strategy suppression-marker counts. Each gate
            # below intercepts a signal-shaped event between emission and
            # execution. When emitted > executed for a strategy, the gate
            # that fired most often is the explanation.
            elif "sl_bar_overlap_observed" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["sl_bar_overlap"] += 1
            elif "bulenox_news_lockout_suppressed" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["news_lockout"] += 1
            elif (
                "stale_tick_entry_gate_block:" in line
                or "stale_tick_entry_gate_block_fleet:" in line
            ):
                # #2088 — the ARMED #1437 entry gate (or its #2115 fleet arm)
                # refused a signal because the seat's NT contract has a frozen
                # tick clock. The observe-only `stale_tick_entry_gate_would_block`
                # sibling does NOT match. The ID must be a whole `strategy_id=`
                # field of bounded length, so a malformed line cannot misattribute
                # an explainable gate or abort the parse on int() overflow.
                m = re.search(r"(?<![A-Za-z0-9_])strategy_id=(\d{1,9})(?!\d)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["stale_tick_suspect"] += 1
            elif "zero_quantity:" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["zero_quantity"] += 1
            elif "failure_pause_activated" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["failure_pause"] += 1
            elif "daily_loss_limit_unrealized_hit" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["daily_loss_limit"] += 1
            elif _has_historical_policy_marker(line, "firm_floor_config_missing"):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid_ff = int(m.group(1))
                    patterns["suppression_gates_by_strategy"][sid_ff]["firm_floor_config_missing"] += 1
                    _record_firm_floor_span(patterns, sid_ff, "firm_floor_config_missing", line)
                    _record_deprecated_policy_block(patterns, sid_ff, "firm_floor_config_missing", line)
            elif _has_historical_policy_marker(line, "firm_floor_no_snapshot"):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid_ff = int(m.group(1))
                    patterns["suppression_gates_by_strategy"][sid_ff]["firm_floor_no_snapshot"] += 1
                    _record_firm_floor_span(patterns, sid_ff, "firm_floor_no_snapshot", line)
                    _record_deprecated_policy_block(patterns, sid_ff, "firm_floor_no_snapshot", line)
            elif _has_historical_policy_marker(line, "firm_floor_stale_snapshot"):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid_ff = int(m.group(1))
                    patterns["suppression_gates_by_strategy"][sid_ff]["firm_floor_stale_snapshot"] += 1
                    _record_firm_floor_span(patterns, sid_ff, "firm_floor_stale_snapshot", line)
                    _record_deprecated_policy_block(patterns, sid_ff, "firm_floor_stale_snapshot", line)
            elif _has_historical_policy_marker(line, "firm_floor_config_error"):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid_ff = int(m.group(1))
                    patterns["suppression_gates_by_strategy"][sid_ff]["firm_floor_config_error"] += 1
                    _record_firm_floor_span(patterns, sid_ff, "firm_floor_config_error", line)
                    _record_deprecated_policy_block(patterns, sid_ff, "firm_floor_config_error", line)
            elif _has_historical_policy_marker(line, "firm_floor_snapshot_breaker"):
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    sid_ff = int(m.group(1))
                    patterns["suppression_gates_by_strategy"][sid_ff]["firm_floor_snapshot_breaker"] += 1
                    _record_firm_floor_span(patterns, sid_ff, "firm_floor_snapshot_breaker", line)
                    _record_deprecated_policy_block(patterns, sid_ff, "firm_floor_snapshot_breaker", line)
            elif "startup_no_daily_loss_limit" in line:
                # Session-wide marker — strategy_ids=[a,b,c] list, not a single id.
                ids = re.findall(r"\b(\d+)\b", line.split("strategy_ids=", 1)[-1] if "strategy_ids=" in line else "")
                for sid in ids:
                    patterns["suppression_gates_by_strategy"][int(sid)]["startup_no_daily_loss_limit"] += 1
            elif "startup_no_max_drawdown" in line:
                # #565 sibling of the DLL marker — seats running with the
                # per-seat maxDD breaker disabled (NULL/0; by design for bench).
                ids = re.findall(r"\b(\d+)\b", line.split("strategy_ids=", 1)[-1] if "strategy_ids=" in line else "")
                for sid in ids:
                    patterns["suppression_gates_by_strategy"][int(sid)]["startup_no_max_drawdown"] += 1
            elif "entry_price_estimate_failed" in line:
                m = re.search(r"strategy_id=(\d+)", line)
                if m:
                    patterns["suppression_gates_by_strategy"][int(m.group(1))]["entry_price_estimate_failed"] += 1
            # NOTE: there is no `entry_skipped` marker emitted by executor.py.
            # Verified 2026-05-19 against engine/src/live/executor.py — the
            # canonical entry-refusal markers are the twelve cases above.
            # If a new marker is added there, append the branch HERE and
            # add the gate key to SUPPRESSION_GATE_ORDER below.
    except Exception as e:
        print(f"Log parse failed: {e}", file=sys.stderr)

    # Aggregate risk_block_breakdown by reason
    risk_reasons = Counter()
    for line in patterns["risk_block_breakdown"]:
        # Extract the dict from the log line
        if "{" in line and "}" in line:
            try:
                dict_str = line[line.index("{"):line.rindex("}") + 1]
                d = eval(dict_str)  # safe: controlled log format
                for reason, count in d.items():
                    risk_reasons[reason] += count
            except Exception:
                pass
    patterns["_risk_reasons_aggregate"] = dict(risk_reasons)

    for sid, events in patterns.pop("_lifecycle_stop_events_by_strategy").items():
        spans = []
        opened = None
        for when, action in sorted(events, key=lambda event: event[0]):
            if action == "stop":
                if opened is None:
                    opened = when
            elif opened is not None:
                spans.append((opened, when))
                opened = None
        if opened is not None:
            spans.append((opened, None))
        patterns["lifecycle_stop_windows_by_strategy"][sid] = spans

    return patterns


def merge_persisted_order_rejections(log_info: dict, orders) -> dict:
    """Merge persisted rejected ``live_orders`` into broker rejection evidence.

    The executor journal and ``live_orders`` are two receipts for the same
    rejection. Only a terminal fingerprint receipt can be credited: a rejected
    attempt followed by a retry must not explain another signal's missing
    execution. Use the per-strategy maximum instead of adding the journal and
    persisted counts for the same terminal rejection.
    This evidence only feeds emitted-gap broker attribution; expected-gap
    calculations remain counterfactual and are intentionally unchanged.
    """
    if log_info is None:
        return log_info

    persisted_counts = defaultdict(int)
    persisted_reasons = defaultdict(list)
    for order in orders or []:
        if len(order) <= 10 or not order[10]:
            continue
        status = str(order[1] or "").strip().lower()
        if status not in {"reject", "rejected"}:
            continue
        try:
            sid = int(order[0])
        except (TypeError, ValueError):
            continue
        persisted_counts[sid] += 1
        reason = str(order[2] or "").strip()
        if reason and reason not in persisted_reasons[sid]:
            persisted_reasons[sid].append(reason[:200])

    journal_counts = log_info.setdefault("order_rejected_by_strategy", defaultdict(int))
    journal_reasons = log_info.setdefault(
        "order_rejected_reasons_by_strategy", defaultdict(list)
    )
    for sid, persisted_count in persisted_counts.items():
        journal_count = int(journal_counts.get(sid, 0) or 0)
        journal_counts[sid] = max(journal_count, persisted_count)
        existing = journal_reasons.setdefault(sid, [])
        for reason in persisted_reasons[sid]:
            if reason not in existing:
                existing.append(reason)
    return log_info


ENTRY_GATE_EXPLAINABLE_REASONS = frozenset({
    "orphan_quarantined", "warmup_position", "copy_episode_route_halted",
    "copy_episode_episode_pending", "copy_leg_halted",
})

HALT_MARKER_REASONS = frozenset({"copy_episode_route_halted", "copy_leg_halted"})


def _audit_timestamp(value):
    """Parse only real audit timestamp values; never coerce arbitrary objects."""
    if not isinstance(value, (str, datetime, pd.Timestamp)):
        raise TypeError("audit timestamp must be str, datetime, or Timestamp")
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("missing timestamp")
    return (
        timestamp.tz_convert("UTC").tz_localize(None)
        if timestamp.tzinfo is not None else timestamp
    )


def _audit_cutoff_timestamp(value):
    """Require the persisted audit boundary to be an explicit UTC instant."""
    if not isinstance(value, (str, datetime, pd.Timestamp)):
        raise TypeError("audit cutoff must be str, datetime, or Timestamp")
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError("audit cutoff must be timezone-aware")
    return timestamp.tz_convert("UTC")


def _validated_emitted_bar_labels(emitted_bar_events) -> tuple[set[datetime], bool]:
    """Return emitted labels only when every emitted event has a usable identity.

    Count parity alone cannot tell which backtest bar emitted.  A malformed
    event therefore invalidates the whole label set rather than allowing a
    different bar to receive entry-gate credit.
    """
    labels = set()
    for event in emitted_bar_events or []:
        if not isinstance(event, (tuple, list)) or len(event) != 2:
            return set(), False
        try:
            labels.add(_audit_timestamp(event[0]).to_pydatetime())
        except (TypeError, ValueError):
            return set(), False
    return labels, True


def _entry_gate_bar_attributions(
    entries, emitted_bar_events, markers, base_tf: str, halt_observation=None,
    marker_receipts=None,
) -> list[dict]:
    """Build auditable exact-marker and unresolved-close receipts per BT bar.

    Joined durable halt/episode rows are only observed context: current mutable
    routing and policy state cannot prove historical strategy containment.
    Consequently only an exact marker can be a candidate for applied credit.
    """
    bucket = timedelta(minutes=TF_MINUTES.get(base_tf, 1))
    grace = min(timedelta(minutes=2), bucket)
    emitted_labels, _emitted_identity_complete = _validated_emitted_bar_labels(
        emitted_bar_events
    )

    normalized_markers = []
    for marker in markers or []:
        try:
            marker_ts, reason = marker[0], marker[1]
            normalized_markers.append((_audit_timestamp(marker_ts), str(reason)))
        except (IndexError, TypeError, ValueError):
            continue
    normalized_markers.sort(key=lambda item: item[0])

    # Join structured journal identity only by this strategy's supplied marker
    # timestamp *and* reason.  Never correlate an identity merely by nearest
    # time: concurrent strategy/route markers can share a timestamp.
    marker_receipts_by_identity = defaultdict(list)
    for raw_receipt in marker_receipts or []:
        if not isinstance(raw_receipt, Mapping):
            continue
        try:
            marker_ts = _audit_timestamp(raw_receipt["marker_at"])
            reason = str(raw_receipt["reason"])
        except (KeyError, TypeError, ValueError):
            continue
        raw_identity = raw_receipt.get("journal_identity")
        marker_receipts_by_identity[(marker_ts, reason)].append({
            "marker_at": marker_ts.isoformat(),
            "reason": reason,
            # Text-only legacy journal records intentionally carry an empty
            # identity; this remains diagnostic metadata, never continuity proof.
            "journal_identity": dict(raw_identity) if isinstance(raw_identity, Mapping) else {},
        })

    def _marker_receipts_for(marker):
        if marker is None:
            return []
        marker_ts, reason = marker
        return list(marker_receipts_by_identity.get((marker_ts, reason), []))

    receipts = []
    seen_labels = set()
    observed_halt = (halt_observation or {}).get("observed")
    halt_withholding = (halt_observation or {}).get("withholding_reason")
    for entry in entries or []:
        action = entry.get("action") if isinstance(entry, Mapping) else None
        try:
            label = _audit_timestamp(entry["time"])
        except (KeyError, TypeError, ValueError):
            receipts.append({
                "action": action, "bar_label": None, "actionable_close": None,
                "reason": None, "proof_kind": None, "proof_bounds": None,
                "candidate": False, "applied": False,
                "entry_gate_marker_receipts": {
                    "exact": [], "nearest": {"before": [], "after": []},
                },
                "withholding_reason": "malformed_bar_timestamp",
            })
            continue
        label_key = label.to_pydatetime()
        if label_key in seen_labels:
            continue
        seen_labels.add(label_key)
        close = label + pd.Timedelta(bucket)
        before = [item for item in normalized_markers if item[0] < close]
        after = [item for item in normalized_markers if item[0] >= close]
        before_marker = before[-1] if before else None
        after_marker = after[0] if after else None
        receipt = {
            "action": action, "bar_label": label.isoformat(),
            "actionable_close": close.isoformat(), "reason": None,
            "proof_kind": None, "proof_bounds": None,
            "candidate": False, "applied": False,
            # Neighboring markers diagnose why exact half-open coverage failed;
            # they are explicitly not interval proof.
            "nearest_gate_markers": {
                "before": before_marker[0].isoformat() if before_marker else None,
                "after": after_marker[0].isoformat() if after_marker else None,
            },
            "entry_gate_marker_receipts": {
                "exact": [],
                "nearest": {
                    "before": _marker_receipts_for(before_marker),
                    "after": _marker_receipts_for(after_marker),
                },
            },
        }
        if label_key in emitted_labels:
            receipt["withholding_reason"] = "emitted_bar_excluded"
            receipts.append(receipt)
            continue

        exact = [
            (marker_ts, reason) for marker_ts, reason in normalized_markers
            if reason in ENTRY_GATE_EXPLAINABLE_REASONS
            and close <= marker_ts < close + pd.Timedelta(grace)
        ]
        if exact:
            receipt["entry_gate_marker_receipts"]["exact"] = [
                structured_receipt
                for marker in exact
                for structured_receipt in _marker_receipts_for(marker)
            ]
            marker_ts, reason = exact[0]
            receipt.update({
                "candidate": True, "reason": reason, "proof_kind": "exact_marker",
                "proof_bounds": {
                    "start": close.isoformat(),
                    "end": (close + pd.Timedelta(grace)).isoformat(),
                    "marker": marker_ts.isoformat(),
                },
            })
        else:
            observed_reasons = sorted({
                reason for _marker_ts, reason in normalized_markers
                if reason in HALT_MARKER_REASONS
            })
            if "copy_leg_halted" in observed_reasons:
                receipt["withholding_reason"] = "legacy_lifecycle_continuity_unproven"
            elif observed_reasons:
                receipt["withholding_reason"] = (
                    halt_withholding or "historical_route_or_policy_continuity_unproven"
                )
            else:
                receipt["withholding_reason"] = "no_covering_entry_gate_evidence"
            receipt["observed_gate_reasons"] = observed_reasons
            if observed_halt is not None:
                receipt["observed_halt"] = observed_halt
        receipts.append(receipt)
    return receipts


def load_durable_route_halt_interval_evidence(db, strategy, observation_as_of) -> dict:
    """Observe a durable halt lifetime without claiming historical attribution.

    The tables prove an episode identity but not that this strategy was bound to
    that follower/contract with containment continuously enabled for later bar
    closes.  Their lifetime is persisted as candidate context only; no interval
    is returned and callers cannot use it for expected-miss credit. The
    observation time is the DB read boundary, which may be later than the
    historical audit being replayed.
    """
    def unavailable(reason, cutoff_value=None):
        return {
            "intervals": [], "observed_as_of": cutoff_value,
            "observed": None, "withholding_reason": reason,
        }

    try:
        source_account = str(strategy[4])
        contract = str(strategy[2])
        cutoff = _audit_cutoff_timestamp(observation_as_of)
    except (IndexError, TypeError, ValueError):
        return unavailable("durable_halt_identity_or_cutoff_unavailable")
    cutoff_iso = cutoff.isoformat()
    try:
        rows = db.execute(text("""
            SELECT h.source_account, h.follower_account, h.canonical_contract,
                   h.source_trade_id, h.source_entry_at, h.halted_at, h.rearmed_at,
                   h.reason,
                   e.source_account AS episode_source_account,
                   e.follower_account AS episode_follower_account,
                   e.canonical_contract AS episode_canonical_contract,
                   e.source_trade_id AS episode_source_trade_id,
                   e.source_entry_at AS episode_source_entry_at,
                   e.state AS episode_state,
                   e.causal_classification AS episode_causal_classification
              FROM follower_copy_route_halts h
              JOIN follower_copy_episodes e
                ON e.source_account = h.source_account
               AND e.follower_account = h.follower_account
               AND e.canonical_contract = h.canonical_contract
               AND e.source_trade_id = h.source_trade_id
               AND e.source_entry_at = h.source_entry_at
             WHERE h.source_account = :source_account
               AND h.canonical_contract = :canonical_contract
               AND h.reason = 'follower_exited_while_source_open'
               AND e.state = 'follower_early_exit'
               AND h.halted_at <= :observation_as_of
             ORDER BY h.halted_at ASC
        """), {
            "source_account": source_account, "canonical_contract": contract,
            "observation_as_of": cutoff.to_pydatetime(),
        }).fetchall()
    except Exception as exc:
        return unavailable(_format_reader_error("durable halt evidence unavailable", exc), cutoff_iso)
    if len(rows) != 1:
        return unavailable(
            "durable_halt_binding_ambiguous" if len(rows) > 1
            else "durable_halt_historical_binding_unavailable", cutoff_iso,
        )
    names = (
        "source_account", "follower_account", "canonical_contract", "source_trade_id",
        "source_entry_at", "halted_at", "rearmed_at", "reason", "episode_source_account",
        "episode_follower_account", "episode_canonical_contract", "episode_source_trade_id",
        "episode_source_entry_at", "episode_state", "episode_causal_classification",
    )
    row = rows[0]
    values = getattr(row, "_mapping", None)
    data = dict(values) if values is not None else dict(zip(names, row))
    try:
        identity = (
            str(data["source_account"]), str(data["follower_account"]),
            str(data["canonical_contract"]), str(data["source_trade_id"]),
            _audit_timestamp(data["source_entry_at"]),
        )
        episode_identity = (
            str(data["episode_source_account"]), str(data["episode_follower_account"]),
            str(data["episode_canonical_contract"]), str(data["episode_source_trade_id"]),
            _audit_timestamp(data["episode_source_entry_at"]),
        )
        start = _audit_timestamp(data["halted_at"])
        rearmed = data.get("rearmed_at")
        rearm_end = _audit_timestamp(rearmed) if rearmed is not None else None
    except (KeyError, TypeError, ValueError):
        return unavailable("durable_halt_evidence_malformed", cutoff_iso)
    if identity[0] != source_account or identity[2] != contract:
        return unavailable("current_route_identity_mismatch", cutoff_iso)
    if identity != episode_identity or data.get("episode_state") != "follower_early_exit":
        return unavailable("durable_halt_historical_binding_mismatch", cutoff_iso)
    cutoff_naive = cutoff.tz_localize(None)
    end = min(rearm_end, cutoff_naive) if rearm_end is not None else cutoff_naive
    if start >= end:
        return unavailable("durable_halt_activation_lifetime_invalid", cutoff_iso)
    return {
        "intervals": [], "observed_as_of": cutoff_iso,
        "observed": {
            "proof_status": "observed_candidate_not_applied",
            "route_identity": {
                "source_account": identity[0], "follower_account": identity[1],
                "canonical_contract": identity[2], "source_trade_id": identity[3],
                "source_entry_at": identity[4].isoformat(),
            },
            "halt_lifetime": {"start": start.isoformat(), "end": end.isoformat()},
        },
        "withholding_reason": "historical_route_or_policy_continuity_unproven",
    }


def _entry_gate_expected_misses(
    entries, emitted_bar_events, markers, base_tf: str,
) -> Counter:
    """Count only backtest bars blocked by a same-seat live entry gate.

    The executor emits the marker once per base bucket while the gate is
    active. A marker shortly after that bucket's close proves the entry gate
    was active when the signal became actionable. Match the exact backtest
    bar against emitted bars first; a broker rejection or direction mismatch
    belongs to the emitted gap and must never receive expected-gap credit here.
    """
    misses = Counter()
    if not entries or not markers:
        return misses
    bucket = timedelta(minutes=TF_MINUTES.get(base_tf, 1))
    grace = min(timedelta(minutes=2), bucket)
    emitted_labels, emitted_identity_complete = _validated_emitted_bar_labels(
        emitted_bar_events
    )
    if not emitted_identity_complete:
        return misses
    for entry in entries:
        try:
            label = _ts_naive(entry["time"]).to_pydatetime()
        except (KeyError, TypeError, ValueError):
            continue
        if label in emitted_labels:
            continue
        close = label + bucket
        covering = [
            (marker_ts, reason) for marker_ts, reason in markers
            if reason in ENTRY_GATE_EXPLAINABLE_REASONS
            and close <= marker_ts < close + grace
        ]
        if covering:
            misses[min(covering)[1]] += 1
    return misses


def _ceil_ratio_count(total: int, ratio: float) -> int:
    """Return ceil(total * ratio) without importing math for one integer."""
    return int(total * ratio + 0.999999)


def _parse_bt_data_stale(explanation: str | None) -> dict | None:
    """Extract last-bar/session-close fields from a BT_DATA_STALE explanation."""
    if not explanation or not explanation.startswith("BT_DATA_STALE"):
        return None
    m = re.search(
        r"BT_DATA_STALE: last bar (?P<last_bar>.+?) is (?P<hours_short>-?\d+(?:\.\d+)?)h "
        r"before session close \((?P<session_close>.+?)\)",
        explanation,
    )
    if not m:
        return {"last_bar": "?", "session_close": "?", "hours_short": "?"}
    return m.groupdict()


def compute_audit_degradation(categories: dict, enabled_strategy_count: int, run_backtests: bool) -> dict:
    """Detect when data quality blocks enough strategies to downgrade the audit.

    Category G is not an execution bug, but when it covers all/most enabled
    strategies in full backtest mode, the audit can only attest DB↔NT
    reconciliation — not strategy-signal fidelity. That is PARTIAL, not clean.
    """
    degraded_items = list(categories.get("G_DATA_QUALITY_DEGRADED", []))
    mirror_entry_execution_missing_count = sum(
        1 for item in degraded_items
        if item.get("degraded_cause") == "mirror_entry_execution_missing"
    )
    if not run_backtests or enabled_strategy_count <= 0:
        return {
            "degraded": False,
            "blocked_count": 0,
            "degraded_signal_count": 0,
            "mirror_telemetry_absent_count": 0,
            "mirror_account_terminal_count": 0,
            "mirror_entry_execution_missing_count": mirror_entry_execution_missing_count,
            "enabled_strategy_count": enabled_strategy_count,
            "coverage_pct": 0.0,
            "severity": None,
            "stale_items": [],
        }

    data_quality_items = list(categories.get("G_DATA_QUALITY", []))
    blocked_count = len(data_quality_items)
    mirror_telemetry_absent_count = sum(
        1 for item in degraded_items
        if item.get("degraded_cause") == "mirror_telemetry_absent"
    )
    mirror_account_terminal_count = sum(
        1 for item in degraded_items
        if item.get("degraded_cause") == "mirror_account_terminal"
    )
    degraded_signal_count = (
        len(degraded_items)
        - mirror_telemetry_absent_count
        - mirror_account_terminal_count
        - mirror_entry_execution_missing_count
    )
    if (
        blocked_count <= 0
        and degraded_signal_count <= 0
        and mirror_telemetry_absent_count <= 0
        and mirror_account_terminal_count <= 0
        and mirror_entry_execution_missing_count <= 0
    ):
        return {
            "degraded": False,
            "blocked_count": 0,
            "degraded_signal_count": 0,
            "mirror_telemetry_absent_count": 0,
            "mirror_account_terminal_count": 0,
            "mirror_entry_execution_missing_count": 0,
            "enabled_strategy_count": enabled_strategy_count,
            "coverage_pct": 0.0,
            "severity": None,
            "stale_items": [],
        }

    most_threshold = max(3, _ceil_ratio_count(enabled_strategy_count, 0.80))
    is_blocked = blocked_count == enabled_strategy_count or blocked_count >= most_threshold

    stale_items = []
    for item in data_quality_items:
        parsed = _parse_bt_data_stale(item.get("explanation"))
        if not parsed:
            continue
        stale_items.append({
            "id": item.get("id"),
            "type": item.get("type"),
            "instr": item.get("instr"),
            "last_bar": parsed.get("last_bar", "?"),
            "session_close": parsed.get("session_close", "?"),
            "hours_short": parsed.get("hours_short", "?"),
        })

    return {
        "degraded": is_blocked,
        "blocked_count": blocked_count,
        "degraded_signal_count": degraded_signal_count,
        "mirror_telemetry_absent_count": mirror_telemetry_absent_count,
        "mirror_account_terminal_count": mirror_account_terminal_count,
        "mirror_entry_execution_missing_count": mirror_entry_execution_missing_count,
        "enabled_strategy_count": enabled_strategy_count,
        "coverage_pct": round((blocked_count / enabled_strategy_count) * 100, 1) if enabled_strategy_count else 0.0,
        "severity": (
            "all" if blocked_count == enabled_strategy_count and blocked_count > 0
            else "most" if is_blocked
            else None
        ),
        "stale_items": stale_items,
    }


def audit_degradation_recommendation(degradation: dict) -> str | None:
    """Return the recommendation that prevents a degraded run from looking clean."""
    mirror_telemetry_absent_count = degradation.get("mirror_telemetry_absent_count", 0)
    mirror_account_terminal_count = degradation.get("mirror_account_terminal_count", 0)
    mirror_entry_execution_missing_count = degradation.get("mirror_entry_execution_missing_count", 0)

    telemetry_sentence = (
        f" Copy-trade parity also could not be attested for {mirror_telemetry_absent_count} "
        "strategies because the follower execution stream is absent; this is a copier/telemetry problem, "
        "not an executor-fidelity problem."
        if mirror_telemetry_absent_count > 0 else ""
    )
    terminal_sentence = (
        f" Copy-trade divergence for {mirror_account_terminal_count}/"
        f"{degradation['enabled_strategy_count']} strategies is explained by a terminal "
        "(blown/closed) mirror prop account, not an executor bug; disable the strategy or re-seat it."
        if mirror_account_terminal_count > 0 else ""
    )
    entry_execution_sentence = (
        f" {mirror_entry_execution_missing_count} copy-trade group(s) have a corroborated "
        "copied-order roundtrip but a missing entry execution row; treat mirror P&L as "
        "unattestable and investigate NT execution telemetry."
        if mirror_entry_execution_missing_count > 0 else ""
    )

    if degradation.get("degraded"):
        return (
            "AUDIT-DEGRADED: Backtest signal comparison was blocked by "
            f"G_DATA_QUALITY for {degradation['blocked_count']}/{degradation['enabled_strategy_count']} strategies — "
            "treat this run as PARTIAL, inspect the stale daily-bar table, and fix exporter/data freshness before claiming full fidelity."
            + telemetry_sentence + terminal_sentence + entry_execution_sentence
        )
    if degradation.get("degraded_signal_count", 0) > 0:
        return (
            "AUDIT-DEGRADED-SIGNAL: Signal comparison ran on prior-session bars for "
            f"{degradation['degraded_signal_count']}/{degradation['enabled_strategy_count']} strategies — "
            "today's IBKR bars stale; signal-comparison verdicts are lower-confidence but execution-fidelity verdicts (DB↔NT) remain authoritative."
            + telemetry_sentence + terminal_sentence + entry_execution_sentence
        )
    if mirror_telemetry_absent_count > 0:
        return (
            "AUDIT-DEGRADED-COPY-TRADE: Copy-trade parity could not be attested for "
            f"{mirror_telemetry_absent_count}/{degradation['enabled_strategy_count']} strategies because "
            "the follower execution stream is absent; this is a copier/telemetry problem, "
            "not an executor-fidelity problem."
            + terminal_sentence
        )
    if mirror_account_terminal_count > 0:
        return (
            "AUDIT-DEGRADED-COPY-TRADE-TERMINAL: Copy-trade divergence for "
            f"{mirror_account_terminal_count}/{degradation['enabled_strategy_count']} strategies is "
            "explained by a terminal (blown/closed) mirror prop account, not an executor bug; "
            "disable the strategy or re-seat it."
        )
    if mirror_entry_execution_missing_count > 0:
        return (
            "AUDIT-DEGRADED-COPY-TRADE-ENTRY-TELEMETRY: A copied-order roundtrip is "
            f"corroborated for {mirror_entry_execution_missing_count}/"
            f"{degradation['enabled_strategy_count']} strategies, but its entry execution "
            "row is missing; mirror P&L is unattestable until NT execution telemetry is repaired."
        )
    return None


def print_audit_degradation(degradation: dict) -> None:
    """Print operator-visible audit-degraded markers and stale-bar table."""
    is_audit_degraded = degradation.get("degraded", False)
    blocked = degradation.get("blocked_count", 0)
    degraded_signal_count = degradation.get("degraded_signal_count", 0)
    mirror_telemetry_absent_count = degradation.get("mirror_telemetry_absent_count", 0)
    mirror_account_terminal_count = degradation.get("mirror_account_terminal_count", 0)
    mirror_entry_execution_missing_count = degradation.get("mirror_entry_execution_missing_count", 0)
    if (
        not is_audit_degraded
        and degraded_signal_count <= 0
        and mirror_telemetry_absent_count <= 0
        and mirror_account_terminal_count <= 0
        and mirror_entry_execution_missing_count <= 0
    ):
        return

    total = degradation["enabled_strategy_count"]
    if is_audit_degraded:
        pct = degradation["coverage_pct"]
        print("\nAUDIT DEGRADED — BACKTEST SIGNAL-FIDELITY LAYER BLOCKED")
        print(f"  ❌ BLOCKED   G_DATA_QUALITY           {blocked} strategies ({pct}% of enabled)")
        print("  ⚠ Verdict semantics: DB↔NT reconciliation may be clean, but signal comparison is PARTIAL.")
        print("AUDIT_DATA_DEGRADED=true")
        print("AUDIT_VERDICT=PARTIAL")
        print(f"AUDIT_DEGRADED_REASON=G_DATA_QUALITY blocked {blocked}/{total} enabled strategies")
    elif degraded_signal_count > 0:
        print("\nAUDIT SIGNAL DEGRADATION — PRIOR-SESSION FALLBACK USED")

    if degraded_signal_count > 0:
        print(
            "  ⚠ DEGRADED  G_DATA_QUALITY_DEGRADED  "
            f"{degraded_signal_count} strategies — signal comparison ran on prior-session bars "
            "(today's IBKR bars stale)"
        )
    if mirror_telemetry_absent_count > 0:
        print(
            "  ⚑ DEGRADED  G_DATA_QUALITY_DEGRADED  "
            f"{mirror_telemetry_absent_count} strategies — copy-trade parity unverifiable "
            "(mirror execution telemetry absent for the session)"
        )
    if mirror_account_terminal_count > 0:
        print(
            "  ⚑ DEGRADED  G_DATA_QUALITY_DEGRADED  "
            f"{mirror_account_terminal_count} strategies — copy-trade divergence expected "
            "(mirror prop account terminal)"
        )
    if mirror_entry_execution_missing_count > 0:
        print(
            "  ⚑ DEGRADED  G_DATA_QUALITY_DEGRADED  "
            f"{mirror_entry_execution_missing_count} strategies — copied-order roundtrip "
            "corroborated, but entry execution telemetry is missing (mirror P&L unattestable)"
        )
        print(
            "AUDIT_COPY_TRADE_ENTRY_EXECUTION_TELEMETRY_DEGRADED=true "
            f"strategies={mirror_entry_execution_missing_count}"
        )
        print("AUDIT_VERDICT=PARTIAL")

    stale_items = degradation.get("stale_items", [])
    if stale_items:
        print("\nSTALE DAILY-BAR MAX TIMESTAMPS")
        print(f"  {'ID':>4}  {'Type':<16}  {'Instrument':<12}  {'Last BT bar':<30}  {'Gap(h)':>6}  Session close")
        print(f"  {'-'*4}  {'-'*16}  {'-'*12}  {'-'*30}  {'-'*6}  {'-'*24}")
        for item in sorted(stale_items, key=lambda x: (x.get("instr") or "", x.get("id") or 0)):
            print(
                f"  {item.get('id', '?'):>4}  {str(item.get('type', '?')):<16}  {str(item.get('instr', '?')):<12}  "
                f"{str(item.get('last_bar', '?')):<30}  {str(item.get('hours_short', '?')):>6}  {item.get('session_close', '?')}"
            )


def check_preflight(target_date, expected_unique_instruments: int = 0):
    """Run preflight checks. Returns warnings list.

    V4.1.16: `expected_unique_instruments` is the number of distinct
    instrument_id values across all enabled strategies. The pre-V4.1.16 check
    hard-coded "≥15 files" which made no sense — 15 strategies often share
    instruments (today: 15 strategies / 6 unique instruments).
    """
    warnings = []

    # Check 1: daily bars exported (per unique instrument)
    daily_dir = "data/daily_bars"
    if os.path.exists(daily_dir):
        today_str = target_date.strftime("%Y%m%d")
        today_files = [f for f in os.listdir(daily_dir) if f.startswith(today_str)]
        threshold = max(1, expected_unique_instruments) if expected_unique_instruments else 1
        if len(today_files) < threshold:
            warnings.append(
                f"Only {len(today_files)} daily bar files for {today_str} "
                f"(expected ≥{threshold} — one per unique active-strategy instrument)"
            )
    else:
        warnings.append("daily_bars directory not found")

    # Check 2: parquet cache freshness
    cache_dir = "data/nt_exports/cache"
    if os.path.exists(cache_dir):
        cache_files = [f for f in os.listdir(cache_dir) if f.endswith("_stitched.parquet")]
        stale_count = 0
        import time as _t
        for f in cache_files:
            fpath = os.path.join(cache_dir, f)
            age_days = (_t.time() - os.path.getmtime(fpath)) / 86400
            if age_days > 7:
                stale_count += 1
        if stale_count > 0:
            warnings.append(f"{stale_count} parquet cache files > 7 days old")

    # Check 3: contract roll detection (simple calendar check)
    # Quarterly: index roll day (third Friday - 3) ±2 days — issue #1454. The roll
    # day floats with the third Friday (the 12th through the 18th), so the old
    # fixed "14th ±2" window silently missed late-third-Friday quarters.
    # Monthly: 25th of any month ±2 days
    d = target_date
    if d.month in (3, 6, 9, 12):
        try:
            from src.crosstrade.trading import _third_friday
            roll_day = (_third_friday(d.year, d.month) - timedelta(days=3)).day
        except Exception as exc:
            # Degrade LOUDLY. The stale 14th window can sit up to 4 days off the
            # real roll day, so a silent fallback would suppress the very warning
            # this check exists to emit — exactly when the resolver is broken.
            roll_day = 14
            warnings.append(
                f"ROLL-WINDOW DEGRADED: could not resolve the index roll day ({exc}); "
                f"falling back to the stale 14th +/- 2 window — roll-week warnings may be missed"
            )
        near_quarterly = abs(d.day - roll_day) <= 2
    else:
        near_quarterly = False
    near_monthly = abs(d.day - 25) <= 2
    if near_quarterly:
        warnings.append(f"QUARTERLY CONTRACT ROLL WEEK: {d} — direction mismatches may be data artifacts")
    if near_monthly:
        warnings.append(f"MONTHLY CONTRACT ROLL WEEK: {d} — NG/CL/HG/PL direction mismatches may be data artifacts")

    return warnings


def load_crosstrade_rejections_by_account(target_date: date) -> dict:
    """Query CrossTrade for rejected orders and group by account.

    Distinct from DB rejections (which only capture Ralph's direct sim-account
    orders). CrossTrade sees ALL copy-trade rejections on prop firm accounts,
    which the DB never records. This is what caught today's silent Apex/MFFU
    failures invisible to the sim-account audit.

    Returns {account_name: [{instrument, error, action, time}, ...]}
    """
    try:
        import asyncio
        from src.crosstrade.client import CrossTradeClient
        from dotenv import load_dotenv
        load_dotenv()
        client = CrossTradeClient()

        async def _fetch():
            return await client.get_orders()

        orders = asyncio.run(_fetch())
    except Exception as e:
        return {"__error__": str(e)[:200]}

    by_acct = defaultdict(list)
    target_str = target_date.isoformat()
    for o in orders:
        if o.get("orderState") != "Rejected":
            continue
        t = o.get("time", "")
        # CrossTrade returns ISO format like "2026-04-20T15:30:00Z"
        if not t.startswith(target_str):
            continue
        acct = o.get("account", "?")
        by_acct[acct].append({
            "instrument": o.get("instrument", ""),
            "action": o.get("orderAction", ""),
            "native_error": o.get("nativeError", "")[:200],
            "time": t,
        })
    return dict(by_acct)


def detect_contract_roll_days(target_date: date, instruments: list) -> list:
    """Flag instruments that rolled (or are rolling) within ±2 days of target_date.

    Compares _get_front_month_mmyy output across a 5-day window. Roll-day
    divergence in live-vs-BT is expected — don't treat as a bug.
    """
    try:
        from src.crosstrade.trading import _get_front_month_mmyy
    except Exception:
        return []

    from datetime import datetime as _dt, timedelta as _td
    rolls = []
    for base in set(i.split(".")[0] for i in instruments):
        prev_mmyy = None
        prev_day = None
        for offset in range(-2, 3):
            check = _dt.combine(target_date + _td(days=offset), dtime.min)
            mmyy = _get_front_month_mmyy(base, check)
            if prev_mmyy is not None and mmyy != prev_mmyy:
                rolls.append({
                    "base": base,
                    "from_contract": prev_mmyy,
                    "to_contract": mmyy,
                    "roll_between": f"{prev_day.isoformat()} -> {(target_date + _td(days=offset)).isoformat()}",
                })
            prev_mmyy = mmyy
            prev_day = target_date + _td(days=offset)
    return rolls


def check_broker_orphans(strats, positions=None) -> list:
    """V4.1.16: Live CrossTrade /positions check.

    Returns a list of dicts describing positions present at the broker but
    NOT reflected in any enabled strategy's current_position. These are the
    F-2 orphans (broker holds, Ralph thinks closed). The 2026-04-22 incident:
    4 such positions across SimRalph-2/8, SimCT-MFFU-1, SimCT-Lucid-1.
    """
    if positions is None:
        try:
            import asyncio
            from src.crosstrade.client import CrossTradeClient
            from src.crosstrade.trading import CrossTradeTrader
            from src.crosstrade.auth import CrossTradeAuth
            from dotenv import load_dotenv
            load_dotenv()
            client = CrossTradeClient(CrossTradeAuth())
            trader = CrossTradeTrader(client)

            async def _fetch():
                try:
                    return await trader.get_positions()
                finally:
                    await client.close()

            positions = asyncio.run(_fetch())
        except Exception as e:
            return [{"__error__": str(e)[:200]}]

    # account+actual execution base → strategy id.
    # Alarm loudly if two strategies share the same (effective_account, base) key — the
    # detector guards true duplicate execution slots: they silently
    # cross-attribute or suppress orphan findings (issue #569).
    sid_by_acct_instr = {}
    for s in strats:
        sid, account = s[0], s[4]
        base = strategy_execution_base(s)
        if not base:
            continue
        key = (account, base)
        if key in sid_by_acct_instr and sid_by_acct_instr[key] != sid:
            print(
                f"ALARM: effective-account collision — account={key[0]} "
                f"instrument={key[1]} maps to sids {sid_by_acct_instr[key]} AND {sid}; "
                f"orphan attribution is unreliable for this slot (#569)",
                flush=True,
            )
        sid_by_acct_instr[key] = sid

    orphans = []
    for p in positions:
        instr_base = _instrument_contract_root(p.instrument)
        sid = sid_by_acct_instr.get((p.account_name, instr_base))
        orphans.append({
            "account": p.account_name,
            "instrument": p.instrument,
            "qty": p.net_pos,
            "avg_price": p.avg_price,
            "unrealized": p.unrealized_pnl,
            "matched_strategy_id": sid,
        })
    return orphans


def find_nt_csv_for_date(target_date: date) -> str | None:
    """V4.1.16: Discover the NinjaTrader Grid CSV for target_date.

    File naming: 'NinjaTrader Grid YYYY-MM-DD HH-MM PM.csv'. Only considers
    files dated on-or-after target_date (d >= target_date). Among those, returns
    the path of the file closest to target_date, within a 1-day lookahead window.
    Prefers exact date match; accepts target_date + 1 only for midnight-straddle
    session exports. Returns None if no qualifying file exists.

    Also skips pre-session exports whose filename time is before 09:30 AM ET.
    """
    nt_dir = os.path.expanduser("~/live/ninjatrader/backtests")
    if not os.path.isdir(nt_dir):
        return None
    candidates = []
    for fn in os.listdir(nt_dir):
        if not fn.startswith("NinjaTrader Grid ") or not fn.endswith(".csv"):
            continue
        m = re.search(r"(\d{4}-\d{2}-\d{2})", fn)
        if not m:
            continue
        try:
            d = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if d >= target_date:
            tm = re.search(r"(\d{2})-(\d{2})\s+(AM|PM)\.csv$", fn)
            if not tm:
                continue
            hour = int(tm.group(1))
            minute = int(tm.group(2))
            ampm = tm.group(3)
            if hour < 1 or hour > 12 or minute > 59:
                continue
            # NT Grid filenames encode Eastern Time, not the NT machine's UTC clock.
            hour24 = hour % 12
            if ampm == "PM":
                hour24 += 12
            if hour24 * 60 + minute < 9 * 60 + 30:
                if d == target_date:
                    print(
                        f"NT CSV: found only pre-session file {fn} "
                        f"(time {hour:02d}:{minute:02d} {ampm} < 09:30 ET) — skipping"
                    )
                continue
            candidates.append((d, os.path.getmtime(os.path.join(nt_dir, fn)), fn))
    if not candidates:
        return None
    candidates.sort(key=lambda x: ((x[0] - target_date).days, -x[1]))
    best_date, _, best_fn = candidates[0]
    if (best_date - target_date).days > 1:
        return None
    return os.path.join(nt_dir, best_fn)


def parse_nt_grid_export_ts_from_filename(csv_path: str) -> datetime | None:
    """Parse ``NinjaTrader Grid YYYY-MM-DD HH-MM AM/PM.csv`` as ET → naive UTC."""
    fn = os.path.basename(csv_path or "")
    m = re.fullmatch(
        r"NinjaTrader Grid (\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2}) (AM|PM)\.csv",
        fn,
    )
    if not m:
        return None
    date_s, hour_s, minute_s, ampm = m.groups()
    try:
        hour = int(hour_s)
        minute = int(minute_s)
        if hour < 1 or hour > 12 or minute > 59:
            return None
        hour24 = hour % 12
        if ampm == "PM":
            hour24 += 12
        local_dt = datetime.combine(date.fromisoformat(date_s), dtime(hour24, minute))
    except ValueError:
        return None
    return ET.localize(local_dt).astimezone(pytz.utc).replace(tzinfo=None)


def run_nt_csv_recheck(target_date: date, nt_csv_override: str | None = None) -> int:
    """Issue #784: re-run ONLY the NT CSV cross-reference for ``target_date``.

    The nightly-batch audit runs its NT CSV cross-reference ~5 min after the
    close, which races the NT Grid CSV copy (15:15 CT) + Syncthing propagation to
    dora (~10-15 min after the 16:05-ET export). On a clean day the CSV simply is
    not on dora yet when the batch looks, so the batch artifact carries a FALSE
    ``AUDIT_CSV_SKIPPED=true``. The orchestrator runs ~2h later (22:00 UTC) when
    the CSV is reliably present and calls THIS to upgrade the attestation without
    re-running the expensive backtests.

    Reuses the EXACT same functions the full audit's CSV layer uses
    (``find_nt_csv_for_date`` → ``parse_nt_executions`` → ``cross_check_nt``) so
    the recheck is faithful to the real consumer path, not a parallel
    reimplementation. Emits exactly one machine-readable signal the orchestrator
    parses:

        AUDIT_CSV_RECHECK=present phantom=<n> race=<n> collisions=<n>
        AUDIT_CSV_RECHECK=absent

    Always returns 0: a recheck that finds no CSV (``absent``) just means the run
    stays PARTIAL — it must never fail the orchestrator. A genuine error also
    yields ``absent`` (fail toward staying PARTIAL, never a false upgrade).
    """
    print(f"NT CSV RECHECK — {target_date}")
    try:
        nt_csv_path = nt_csv_override or find_nt_csv_for_date(target_date)
        if not (nt_csv_path and os.path.exists(nt_csv_path)):
            print(f"  no CSV for {target_date} found (still absent) — staying PARTIAL")
            print("AUDIT_CSV_RECHECK=absent")
            return 0

        db = SyncSessionLocal()
        try:
            strats, positions, orders, _bench = load_live_data(db, target_date)
            persisted_nt_execs = load_persisted_nt_executions(db, target_date)
        finally:
            db.close()

        nt_execs = parse_nt_executions(nt_csv_path, target_date)
        nt_coverage_max_ts = parse_nt_grid_export_ts_from_filename(nt_csv_path) or max(
            (e.get("ts_utc") for e in nt_execs if e.get("ts_utc") is not None),
            default=None,
        )
        findings = cross_check_nt(
            strats, orders, positions, nt_execs,
            nt_csv_coverage_max_ts=nt_coverage_max_ts,
            persisted_nt_execs=persisted_nt_execs,
        )
        phantom = [f for f in findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]
        race = [f for f in findings if f["kind"] == "F_BUG_RACE_FILL_MISS"]
        collisions = [f for f in findings if f["kind"] == "F_BUG_ACCOUNT_COLLISION"]
        degraded = [
            f for f in findings
            if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
        ]

        print(f"  Source: {nt_csv_path}")
        print(f"  NT executions for {target_date}: {len(nt_execs)}")
        print(f"  Phantom DB fills (Ralph Filled, no NT exec): {len(phantom)}")
        print(f"  Race-condition misses (NT exec, no Ralph row): {len(race)}")
        for f in phantom[:10]:
            print(f"    [PHANTOM] sid={f['strategy_id']} {f['account']} {f['instrument']} @ {f['ralph_time']}")
        for f in race[:10]:
            print(f"    [RACE]    sid={f['strategy_id']} {f['account']} {f['instrument']} @ {f['nt_time']}: {f['detail']}")
        if collisions:
            print(f"  ⚠ Account collisions: {len(collisions)}")

        if degraded:
            print(
                f"  ⚠ NT persistence reconciliation degraded: {len(degraded)} "
                "ambiguous CSV execution(s)"
            )
            for f in degraded[:10]:
                print(f"    [DEGRADED] {f['detail']}")
            print(f"AUDIT_NT_PERSISTENCE_DEGRADED=true count={len(degraded)}")
            # The CSV exists, but ambiguous physical matching cannot upgrade a
            # PARTIAL audit to present/attested.  Keep the established recheck
            # contract fail-closed while the loud marker preserves the cause.
            print("AUDIT_CSV_RECHECK=absent")
            return 0

        print(
            f"AUDIT_CSV_RECHECK=present phantom={len(phantom)} "
            f"race={len(race)} collisions={len(collisions)}"
        )
        return 0
    except Exception as e:  # noqa: BLE001 — a recheck failure must never break the orchestrator
        print(f"  recheck error: {e} — staying PARTIAL")
        print("AUDIT_CSV_RECHECK=absent")
        return 0


def parse_nt_executions(csv_path: str, target_date: date) -> list:
    """V4.1.16: Parse NT execution rows for the target date.

    NT timestamps are 12-hour AM/PM in UTC (Jonathan's NT machine clock = UTC).
    Excludes SimRalph-Test (manual trades).
    """
    import csv as _csv
    pat = re.compile(
        r"Execution='([^']+)' Instrument='([^']+)' Account='([^']+)' Exchange=\S+ "
        r"Price=(\S+) Quantity=(\d+) Market position=(\w+) Operation=(\w+) "
        r"Order='([^']+)'"
    )
    out = []
    try:
        with open(csv_path, newline="") as f:
            reader = _csv.reader(f)
            next(reader, None)  # header
            for row in reader:
                if len(row) < 3 or row[1] != "Execution":
                    continue
                ts_s, _cat, msg = row[0], row[1], row[2]
                m = pat.search(msg)
                if not m:
                    continue
                exec_id, instr, acct, price, qty, mkt_pos, op, order_id = m.groups()
                if acct == "SimRalph-Test":
                    continue
                try:
                    ts = datetime.strptime(ts_s.strip(), "%m/%d/%Y %I:%M:%S %p")
                except ValueError:
                    continue
                if ts.date() != target_date:
                    continue
                out.append({
                    "ts_utc": ts,
                    "exec_id": exec_id,
                    "instrument": instr,
                    "account": acct,
                    "price": float(price),
                    "quantity": int(qty),
                    "mkt_pos": mkt_pos,
                    "operation": op,
                    "order_id": order_id,
                })
    except Exception as e:
        print(f"  ⚠ NT CSV parse failed: {e}", file=sys.stderr)
        return []
    return out


def load_persisted_nt_executions(db, target_date: date) -> list[dict]:
    """Read the target UTC day's physical NT fills from Ralph's persistence SSOT."""
    start_dt = pytz.utc.localize(datetime.combine(target_date, dtime.min))
    end_dt = start_dt + timedelta(days=1)
    rows = db.execute(text("""
        SELECT id, execution_id, order_id, account, instrument, side,
               price, quantity, nt_time, received_at
        FROM nt_executions
        WHERE nt_time >= :start
          AND nt_time < :end_dt
        ORDER BY nt_time, id
    """), {"start": start_dt, "end_dt": end_dt}).fetchall()
    return [
        {
            "id": row[0],
            "execution_id": row[1],
            "order_id": row[2],
            "account": row[3],
            "instrument": row[4],
            "side": row[5],
            "price": row[6],
            "quantity": row[7],
            "nt_time": row[8],
            "received_at": row[9],
        }
        for row in rows
    ]


def _numeric_identity_equal(left, right) -> bool:
    """Compare DB numerics and CSV floats without adding a price tolerance."""
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, TypeError, ValueError):
        return False


def _csv_exec_matches_persisted(csv_exec: dict, persisted: dict) -> bool:
    """True when both records can be the same physical NinjaTrader fill."""
    if str(csv_exec.get("account") or "") != str(persisted.get("account") or ""):
        return False
    if str(csv_exec.get("instrument") or "") != str(persisted.get("instrument") or ""):
        return False
    if str(csv_exec.get("mkt_pos") or "").lower() != str(persisted.get("side") or "").lower():
        return False
    if str(csv_exec.get("order_id") or "").strip() != str(persisted.get("order_id") or "").strip():
        return False
    if not _numeric_identity_equal(csv_exec.get("quantity"), persisted.get("quantity")):
        return False
    if not _numeric_identity_equal(csv_exec.get("price"), persisted.get("price")):
        return False
    try:
        delta = (_ts_naive(persisted.get("nt_time")) - _ts_naive(csv_exec.get("ts_utc"))).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= delta < NT_PERSISTENCE_MATCH_TOLERANCE_SECS


def reconcile_nt_csv_persistence(
    nt_execs: list[dict], persisted_nt_execs: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Split Grid rows into true source-only fills and loud ambiguous evidence.

    The Grid export truncates timestamps to whole seconds, so legitimate partial
    fills can form an indistinguishable cohort even though ``nt_executions``
    retains their distinct sub-second timestamps.  Reconcile that cohort by
    maximum cardinality: when every CSV row has a distinct persisted candidate,
    physical persistence is proven without inventing an individual pairing.

    If a cohort has fewer persisted candidates than CSV rows, the unmatched row
    remains degraded rather than becoming an attributed race miss.  We still do
    not know *which* indistinguishable native execution failed to persist.
    """
    duplicate_stable_identities: dict[str, list[str]] = {}
    duplicate_row_indexes: set[int] = set()
    for field in ("id", "execution_id"):
        indexes_by_value: dict[str, list[int]] = defaultdict(list)
        for row_idx, row in enumerate(persisted_nt_execs):
            value = row.get(field)
            if value is not None and value != "":
                indexes_by_value[str(value)].append(row_idx)
        duplicate_values = {
            value: indexes
            for value, indexes in indexes_by_value.items()
            if len(indexes) > 1
        }
        if duplicate_values:
            duplicate_stable_identities[field] = sorted(duplicate_values)
            for indexes in duplicate_values.values():
                duplicate_row_indexes.update(indexes)
    if duplicate_stable_identities:
        affected_accounts = sorted({
            str(persisted_nt_execs[idx].get("account"))
            for idx in duplicate_row_indexes
            if persisted_nt_execs[idx].get("account")
        })
        affected_instruments = sorted({
            str(persisted_nt_execs[idx].get("instrument"))
            for idx in duplicate_row_indexes
            if persisted_nt_execs[idx].get("instrument")
        })
        duplicate_summary = "; ".join(
            f"{field}={values[:5]}" + ("..." if len(values) > 5 else "")
            for field, values in duplicate_stable_identities.items()
        )
        candidate_persisted_ids = [
            persisted_nt_execs[idx].get("id")
            for idx in sorted(duplicate_row_indexes)
        ]
        return [], [{
            "kind": "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED",
            "account": affected_accounts[0] if len(affected_accounts) == 1 else None,
            "instrument": (
                affected_instruments[0] if len(affected_instruments) == 1 else None
            ),
            "nt_time": None,
            "unattributed": True,
            "candidate_persisted_ids": candidate_persisted_ids,
            "duplicate_stable_identities": duplicate_stable_identities,
            "affected_accounts": affected_accounts,
            "affected_instruments": affected_instruments,
            "detail": (
                "persisted nt_executions input contains duplicate stable identity "
                f"values ({duplicate_summary}) for accounts={affected_accounts or ['?']} "
                f"instruments={affected_instruments or ['?']}; candidate capacity "
                "is untrustworthy, so F_BUG_RACE_FILL_MISS classification was suppressed"
            ),
        }]

    candidates_by_csv: dict[int, list[int]] = {}
    for csv_idx, csv_exec in enumerate(nt_execs):
        matches = [
            persisted_idx
            for persisted_idx, persisted in enumerate(persisted_nt_execs)
            if _csv_exec_matches_persisted(csv_exec, persisted)
        ]
        candidates_by_csv[csv_idx] = matches

    # Find a one-to-one assignment across the candidate graph. Candidate
    # edges already require exact account/instrument/side/order/qty/price and the
    # same half-open source-second bucket, so today's graph decomposes into disjoint
    # complete-bipartite identity cohorts: two CSV rows either have the same
    # candidate list or disjoint lists. Greedy selection is therefore maximum
    # cardinality without recursion. A full assignment proves cohort-level physical
    # persistence even when multiple assignments are equivalent. It is used only
    # for presence/absence; it is never exposed as exact native-execution attribution.
    used_persisted: set[int] = set()
    matched_csv: set[int] = set()
    for csv_idx, candidates in candidates_by_csv.items():
        distinct_candidate = next(
            (idx for idx in candidates if idx not in used_persisted),
            None,
        )
        if distinct_candidate is not None:
            used_persisted.add(distinct_candidate)
            matched_csv.add(csv_idx)

    source_only = []
    degraded = []
    for csv_idx, csv_exec in enumerate(nt_execs):
        candidates = candidates_by_csv[csv_idx]
        if csv_idx in matched_csv:
            continue
        if not candidates:
            source_only.append(csv_exec)
            continue
        degraded.append({
            "kind": "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED",
            "account": csv_exec.get("account"),
            "instrument": csv_exec.get("instrument"),
            "nt_time": csv_exec.get("ts_utc"),
            "unattributed": True,
            "candidate_persisted_ids": [
                persisted_nt_execs[idx].get("id") for idx in candidates
            ],
            "detail": (
                f"Grid execution {csv_exec.get('exec_id') or '?'} at "
                f"{csv_exec.get('ts_utc')} could not obtain a distinct persisted "
                f"candidate from {len(candidates)} candidate(s); same-second/partial-fill "
                "cardinality is insufficient, so no strategy or "
                "F_BUG_RACE_FILL_MISS attribution was guessed"
            ),
        })
    return source_only, degraded


def _append_unique(mapping: dict, key: tuple, value) -> None:
    if value not in mapping[key]:
        mapping[key].append(value)


def _activity_account_base(row, account_idx: int, instrument_idx: int, base_idx: int):
    """Return trailing account/base metadata appended by load_live_data, if present."""
    try:
        account = row[account_idx]
    except (IndexError, TypeError):
        account = None
    try:
        base = row[base_idx]
    except (IndexError, TypeError):
        base = None
    if not base:
        try:
            instrument_id = row[instrument_idx]
        except (IndexError, TypeError):
            instrument_id = None
        if instrument_id:
            base = instrument_id
    return account, _instrument_contract_root(base)


def _order_expected_side(order) -> str | None:
    """Derive entry side from live_orders.signal_reason when present."""
    try:
        signal_reason = order[4]
    except (IndexError, TypeError):
        return None
    if not signal_reason:
        return None
    reason = str(signal_reason).lower()
    if "entry_long" in reason:
        return "Long"
    if "entry_short" in reason:
        return "Short"
    return None


def _position_exit_expected_side(position) -> str | None:
    """Derive NT exit side from live_positions.quantity when present."""
    try:
        if len(position) <= 8:
            return None
    except TypeError:
        return None
    try:
        qty = position[1]
    except (IndexError, TypeError):
        return None
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return None
    if qty > 0:
        return "Short"
    if qty < 0:
        return "Long"
    return None


def _side_matches(expected_side: str | None, nt_exec) -> bool:
    """Preserve legacy matching unless both sides are known and contradictory."""
    if expected_side is None:
        return True
    nt_side = nt_exec.get("mkt_pos") if isinstance(nt_exec, dict) else None
    if not nt_side:
        return True
    return str(nt_side).lower() == expected_side.lower()


_PERSISTENCE_RECONCILIATION_NOT_REQUESTED = object()


def cross_check_nt(
    strats,
    orders,
    positions,
    nt_execs,
    nt_csv_coverage_max_ts=None,
    persisted_nt_execs=_PERSISTENCE_RECONCILIATION_NOT_REQUESTED,
) -> list:
    """V4.1.16: Reconcile Ralph DB against NinjaTrader executions.

    Emits findings:
      - PHANTOM_DB_FILL: Ralph order Filled but no NT exec on same account+instr within 30s.
      - RACE_FILL_MISS: NT exec on Sim* account but no Ralph order/position within 60s.
      - PHANTOM_DB_CLOSE: Ralph live_position closed but no NT exit exec.

    Skips firm-mirror accounts (APEX*, MFFUEVFLX*, TDFYSL*, LTE*) for the
    RACE_FILL_MISS check (those mirror Sim* accounts and shouldn't generate
    independent findings).

    Pre-session NT connectivity-test trades (before 09:30 ET / 13:30 UTC) are
    excluded from the RACE_FILL_MISS check — they never produce DB rows and are
    correctly classified as pre_session_test by the reconciler (Gotcha #69).
    """
    findings = []
    SIM_PREFIX = ("Sim",)
    FIRM_PREFIX = ("APEX", "MFFUEVFLX", "TDFYSL", "LTE", "BLX")

    def _account_base_key(account, base):
        if not account or not base:
            return None
        return account, base

    # The Grid layer answers whether NT emitted a fill; nt_executions answers
    # whether Ralph physically persisted it.  Prove physical absence before
    # attempting the weaker order/position attribution below (#1398).
    race_candidates = nt_execs
    if persisted_nt_execs is not _PERSISTENCE_RECONCILIATION_NOT_REQUESTED:
        if persisted_nt_execs is None:
            race_candidates = []
            findings.append({
                "kind": "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED",
                "unattributed": True,
                "detail": (
                    "persisted nt_executions could not be loaded; "
                    "F_BUG_RACE_FILL_MISS classification was suppressed rather than guessed"
                ),
            })
        else:
            race_candidates, persistence_degraded = reconcile_nt_csv_persistence(
                nt_execs, persisted_nt_execs
            )
            findings.extend(persistence_degraded)

    # Build the complete Grid index for phantom-DB-fill checks.
    by_acct_instr = defaultdict(list)
    for e in nt_execs:
        base = _instrument_contract_root(e["instrument"])
        by_acct_instr[(e["account"], base)].append(e)

    # Only source-only Grid rows are eligible for RACE_FILL_MISS.  A physically
    # persisted row may still lack an attribution object, but that is not a
    # webhook/poll-loss incident.
    race_by_acct_instr = defaultdict(list)
    for e in race_candidates:
        base = _instrument_contract_root(e["instrument"])
        race_by_acct_instr[(e["account"], base)].append(e)

    # sid → effective broker account (field [4] is already COALESCE(broker_account_name,
    # name); see load_live_data). NT execs report under the broker account, so this
    # map keys phantom-fill matching on the same name space the NT side uses (issue #563).
    sid_account = {s[0]: s[4] for s in strats}

    # Pre-build (effective_account, base) → [sid, ...] for RACE_FILL_MISS. A collision
    # (>1 sids per key) means two strategies share the same broker routing slot — the
    # pre-#569 loop was first-match-wins and silently suppressed or mis-attributed
    # findings for the second sid. Emit F_BUG_ACCOUNT_COLLISION upfront so the operator
    # can fix the duplicate before mis-attribution occurs (issue #569).
    _acct_base_to_sids: dict[tuple, list] = defaultdict(list)
    for s in strats:
        _key = _account_base_key(s[4], strategy_execution_base(s))
        if _key:
            _append_unique(_acct_base_to_sids, _key, s[0])
    for (_c_acct, _c_base), _c_sids in sorted(_acct_base_to_sids.items()):
        if len(_c_sids) > 1:
            findings.append({
                "kind": "F_BUG_ACCOUNT_COLLISION",
                "account": _c_acct,
                "instrument": _c_base,
                "strategy_ids": _c_sids,
                "detail": (
                    f"duplicate effective-account+base mapping: "
                    f"sids {_c_sids} both route to account={_c_acct} base={_c_base}; "
                    f"RACE_FILL_MISS attribution is unreliable for this slot (#569)"
                ),
            })

    # Race matching needs historical activity, not only currently-enabled
    # strategies: an NT exec for account+base can already be reconciled to an
    # order/position under a now-disabled live_strategy_id. Keep collision
    # detection above scoped to current rows; historical rows are candidates
    # for suppression/attribution only.
    _activity_acct_base_to_sids: dict[tuple, list] = defaultdict(list)
    for _key, _sids in _acct_base_to_sids.items():
        for _sid in _sids:
            _append_unique(_activity_acct_base_to_sids, _key, _sid)
    for o in orders:
        _acct, _base = _activity_account_base(o, 5, 6, 7)
        _key = _account_base_key(_acct, _base)
        if _key:
            _append_unique(_activity_acct_base_to_sids, _key, o[0])
    for p in positions:
        _acct, _base = _activity_account_base(p, 8, 9, 10)
        _key = _account_base_key(_acct, _base)
        if _key:
            _append_unique(_activity_acct_base_to_sids, _key, p[0])

    coverage_cutoff = None
    if nt_csv_coverage_max_ts is not None:
        coverage_cutoff = _ts_naive(nt_csv_coverage_max_ts) + pd.Timedelta(
            seconds=NT_PHANTOM_MATCH_TOLERANCE_SECS
        )

    # 1. Phantom DB fills: Ralph Filled but no NT exec
    for o in orders:
        sid, status, _err, created_at = o[0], o[1], o[2], o[3]
        if status != "Filled":
            continue
        created_ts = _ts_naive(created_at)
        if coverage_cutoff is not None and created_ts > coverage_cutoff:
            continue
        meta_account, meta_base = _activity_account_base(o, 5, 6, 7)
        # Historical rows carry the immutable execution-time account. The
        # strategy map is only a legacy fallback for pre-#1583 tuple shapes.
        account = meta_account or sid_account.get(sid)
        if not account or not account.startswith(SIM_PREFIX):
            continue
        # Find strategy instrument
        strat = next((s for s in strats if s[0] == sid), None)
        # The order's contract symbol records what was actually submitted.
        # A currently-enabled seat may have since changed contract size, so it
        # must not rewrite this historical expected instrument.
        base = meta_base or strategy_execution_base(strat)
        if not base:
            continue
        # Look for any NT exec on the actual execution instrument within ±30s.
        candidates = by_acct_instr.get((account, base), [])
        expected_side = _order_expected_side(o)
        matched = any(
            abs((_ts_naive(c["ts_utc"]) - created_ts).total_seconds())
            <= NT_PHANTOM_MATCH_TOLERANCE_SECS
            and _side_matches(expected_side, c)
            for c in candidates
        )
        if not matched:
            findings.append({
                "kind": "F_BUG_PHANTOM_DB_FILL",
                "strategy_id": sid,
                "account": account,
                "instrument": base,
                "ralph_time": created_at,
                "detail": "Ralph order Filled, no NT execution within 30s",
            })

    # 2. Race fill miss: NT exec on Sim* with no Ralph order/position within 60s
    # NT fires connectivity-test trades before session open; skip them (reconciler
    # classifies these as pre_session_test using the same 09:30 ET boundary).
    SESSION_START_UTC_MINUTES = 13 * 60 + 30  # 13:30 UTC = 09:30 EDT (session open)
    by_sid_orders = defaultdict(list)
    for o in orders:
        by_sid_orders[o[0]].append((_ts_naive(o[3]), _order_expected_side(o)))

    # Build exit-fill index from live_positions.closed_at.  Exit fills (SL/TP/
    # flatten) never produce a live_orders row — the executor only records entry
    # orders there.  NT exit execs would otherwise always appear as race misses.
    # We strip tzinfo so naive NT timestamps subtract cleanly.
    by_sid_closed_at = defaultdict(list)
    for p in positions:
        if p[5] is not None:  # closed_at
            ct = p[5]
            if hasattr(ct, "tzinfo") and ct.tzinfo is not None:
                ct = ct.replace(tzinfo=None)
            by_sid_closed_at[p[0]].append(
                (_ts_naive(ct), _position_exit_expected_side(p))
            )

    for (acct, base), execs in race_by_acct_instr.items():
        if not acct.startswith(SIM_PREFIX) or acct.startswith(FIRM_PREFIX):
            continue
        # Which strategies plausibly map to this account+instrument? Use current
        # enabled rows plus historical order/position metadata. Any current-row
        # collision (>1 sids) is already reported above as F_BUG_ACCOUNT_COLLISION.
        _key_sids = _activity_acct_base_to_sids.get((acct, base))
        if not _key_sids:
            continue
        current_sids = _acct_base_to_sids.get((acct, base)) or []
        sid_match = current_sids[0] if current_sids else _key_sids[0]
        for e in execs:
            # Pre-session NT test fills have no DB rows — skip before any matching.
            if (e["ts_utc"].hour * 60 + e["ts_utc"].minute) < SESSION_START_UTC_MINUTES:
                continue
            e_ts = _ts_naive(e["ts_utc"])
            close = any(
                abs((e_ts - rt).total_seconds()) <= NT_RACE_MATCH_TOLERANCE_SECS
                and _side_matches(expected_side, e)
                for candidate_sid in _key_sids
                for rt, expected_side in by_sid_orders.get(candidate_sid, [])
            )
            if not close:
                # Exit fills (SL/TP/flatten) are not in live_orders — match
                # against live_positions.closed_at instead. 60s covers the
                # observed CT/position close lag while aligning with order
                # race matching.
                close = any(
                    abs((e_ts - et).total_seconds()) <= NT_EXIT_CLOSE_TOLERANCE_SECS
                    and _side_matches(expected_side, e)
                    for candidate_sid in _key_sids
                    for et, expected_side in by_sid_closed_at.get(candidate_sid, [])
                )
            if not close:
                findings.append({
                    "kind": "F_BUG_RACE_FILL_MISS",
                    "strategy_id": sid_match,
                    "account": acct,
                    "instrument": e["instrument"],
                    "nt_time": e["ts_utc"],
                    "detail": f"NT execution {e['mkt_pos']} qty={e['quantity']} px={e['price']} unmatched in Ralph DB",
                })
    return findings


def _copy_trade_instrument_root(value) -> str:
    """Normalize DB/NT instrument strings to a comparable root (e.g. SI JUL26 -> SI)."""
    if value is None:
        return ""
    root = str(value).strip().split(" ")[0].split(".")[0].upper()
    return root


def _copy_trade_side_sign(side) -> int | None:
    side_s = str(side or "").strip().lower()
    if side_s == "long":
        return 1
    if side_s == "short":
        return -1
    return None


def _copy_trade_pairing_side_sign(side) -> int | None:
    """Side sign for #1413 fill PAIRING only — deliberately NOT the P&L helper.

    ``nt_executions.side`` is Long/Short in production (verified 2026-08-03: 14298
    Long / 14283 Short, zero Buy/Sell). Broker/CSV-shaped ``Buy``/``Sell`` synonyms are
    accepted here so a price-frame divergence is still *detected* if that vocabulary
    ever appears, but they are intentionally NOT taught to
    ``_copy_trade_side_sign``: there an unknown side raises a reconstruction warning
    that feeds ``missing_or_bad_mirror_fills``. Widening that helper would silently
    disarm an existing guard on the money-path P&L reconstruction path, which is out
    of scope for #1413.
    """
    sign = _copy_trade_side_sign(side)
    if sign is not None:
        return sign
    side_s = str(side or "").strip().lower()
    if side_s == "buy":
        return 1
    if side_s == "sell":
        return -1
    return None


def reconstruct_copy_trade_mirror_pnl(fills: list[dict], instrument_root: str | None = None) -> dict:
    """Reconstruct mirror round-trip P&L from actual NT mirror executions.

    NinjaTrader mirror rows do not carry realized P&L. For post-market parity we
    replay the mirror execution stream as FIFO lots, so split/partial fills on
    either leg still reconstruct the same economic roundtrip instead of becoming
    false same-side warnings.
    """
    sorted_fills = sorted(fills or [], key=lambda f: _ts_naive(f.get("nt_time")))
    root = _copy_trade_instrument_root(
        instrument_root or (sorted_fills[0].get("instrument") if sorted_fills else "")
    )
    point_value = COPY_TRADE_POINT_VALUE_BY_ROOT.get(root)
    roundtrips = []
    warnings = []
    open_lots: list[dict] = []

    if point_value is None:
        return {
            "pnl": 0.0,
            "roundtrips": [],
            "warnings": [f"missing point value for instrument root {root or '?'}"],
        }

    for idx, fill in enumerate(sorted_fills):
        sign = _copy_trade_side_sign(fill.get("side"))
        try:
            qty_remaining = abs(float(fill.get("quantity") or 0))
            price = float(fill.get("price"))
        except (TypeError, ValueError):
            warnings.append(f"invalid fill price/quantity at index {idx}")
            continue

        if sign is None:
            warnings.append(f"invalid fill side at index {idx}: {fill.get('side')}")
            continue
        if qty_remaining <= 0:
            warnings.append(f"non-positive fill quantity at index {idx}")
            continue

        while qty_remaining > 0 and open_lots and open_lots[0]["sign"] != sign:
            lot = open_lots[0]
            close_qty = min(qty_remaining, lot["quantity"])
            pnl = (price - lot["price"]) * lot["sign"] * close_qty * point_value
            roundtrips.append({
                "entry": lot["fill"],
                "exit": fill,
                "quantity": close_qty,
                "point_value": point_value,
                "pnl": pnl,
            })
            lot["quantity"] -= close_qty
            qty_remaining -= close_qty
            if lot["quantity"] <= 1e-9:
                open_lots.pop(0)

        if qty_remaining > 1e-9:
            open_lots.append({
                "sign": sign,
                "price": price,
                "quantity": qty_remaining,
                "fill": fill,
            })

    if open_lots:
        leftover = sum(lot["quantity"] for lot in open_lots)
        warnings.append(f"unclosed mirror quantity {leftover:g} after replay")

    return {
        "pnl": sum(rt["pnl"] for rt in roundtrips),
        "roundtrips": roundtrips,
        "warnings": warnings,
    }


def detect_price_frame_divergence(
    source_fills: list[dict],
    mirror_fills: list[dict],
    instrument_root: str | None = None,
    pair_window_secs: float = 60.0,
    threshold_usd: float = COPY_TRADE_PRICE_FRAME_DIVERGENCE_USD,
) -> dict:
    """Pair source and mirror legs by side+time and report price-frame disagreement."""
    source_fills = source_fills or []
    mirror_fills = mirror_fills or []
    first_fill = next(iter(source_fills or mirror_fills), {})
    root = _copy_trade_instrument_root(instrument_root or first_fill.get("instrument"))
    point_value = COPY_TRADE_POINT_VALUE_BY_ROOT.get(root)
    if point_value is None:
        return {
            "pairs": [],
            "max_delta_usd": None,
            "diverged": False,
            "diverged_pair_count": 0,
            "warnings": [f"missing point value for instrument root {root or '?'}"],
        }
    if not source_fills or not mirror_fills:
        return {
            "pairs": [],
            "max_delta_usd": None,
            "diverged": False,
            "diverged_pair_count": 0,
            "warnings": ["source or mirror fills are empty; price-frame divergence cannot be assessed"],
        }

    warnings = []

    def _parse_fill(fill: dict, idx: int, label: str) -> dict | None:
        try:
            nt_time = _ts_naive(fill.get("nt_time"))
        except (TypeError, ValueError):
            warnings.append(f"invalid {label} fill timestamp at index {idx}")
            return None
        sign = _copy_trade_pairing_side_sign(fill.get("side"))
        if sign is None:
            warnings.append(f"invalid {label} fill side at index {idx}: {fill.get('side')}")
            return None
        try:
            price = float(fill.get("price"))
            quantity = abs(float(fill.get("quantity") or 0))
        except (TypeError, ValueError):
            warnings.append(f"invalid {label} fill price/quantity at index {idx}")
            return None
        if not math.isfinite(price) or not math.isfinite(quantity) or quantity <= 0:
            warnings.append(f"invalid {label} fill price/quantity at index {idx}")
            return None
        return {
            "idx": idx,
            "nt_time": nt_time,
            "sign": sign,
            "price": price,
            "side": fill.get("side"),
        }

    parsed_sources = [
        parsed for idx, fill in enumerate(source_fills)
        if (parsed := _parse_fill(fill, idx, "source")) is not None
    ]
    parsed_mirrors = [
        parsed for idx, fill in enumerate(mirror_fills)
        if (parsed := _parse_fill(fill, idx, "mirror")) is not None
    ]
    used_source_indices = set()
    pairs = []
    for mirror in sorted(parsed_mirrors, key=lambda fill: (fill["nt_time"], fill["idx"])):
        candidates = []
        for source in parsed_sources:
            if source["idx"] in used_source_indices or source["sign"] != mirror["sign"]:
                continue
            delta_secs = abs((mirror["nt_time"] - source["nt_time"]).total_seconds())
            if delta_secs <= pair_window_secs:
                candidates.append((delta_secs, source["nt_time"], source["idx"], source))
        if not candidates:
            continue
        _, _, _, source = min(candidates, key=lambda candidate: candidate[:3])
        used_source_indices.add(source["idx"])
        delta_price = mirror["price"] - source["price"]
        delta_usd = abs(delta_price) * point_value
        diverged = delta_usd > threshold_usd
        pairs.append({
            "side": mirror["side"],
            "nt_time": mirror["nt_time"],
            "source_nt_time": source["nt_time"],
            "source_price": source["price"],
            "mirror_price": mirror["price"],
            "delta_price": delta_price,
            "delta_usd": delta_usd,
            "diverged": diverged,
        })

    max_delta_usd = max((pair["delta_usd"] for pair in pairs), default=None)
    diverged_pair_count = sum(1 for pair in pairs if pair["diverged"])
    return {
        "pairs": pairs,
        "max_delta_usd": max_delta_usd,
        "diverged": diverged_pair_count > 0,
        "diverged_pair_count": diverged_pair_count,
        "warnings": warnings,
    }


# Source executions the live reconciler has never classified. Since #2049 the
# reconciler deliberately leaves an executor-issued exit (EOD flatten, market
# close) pending forever when the fill carries a native order ID but no saved
# bracket identity, so those exits never become matched_* rows. The loader admits
# such a fill only when its native order is a Filled NinjaTrader "Close" order —
# an order that can only flatten an existing position, never open one — and tags
# it with this label. The builder uses it ONLY as an unlinked time-window
# fallback for an EXIT leg; it never carries matched_position_id, so the
# exact-link path cannot select it (#2092).
COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION = "unreconciled_close"

# #1901 D: kind for a copy-trade group with no finding. Only produced with
# ``include_clean=True``; never a Category and never reaches the roster.
COPY_TRADE_CLEAN_KIND = "A_COPY_TRADE_MATCH"


def _copy_trade_source_fill_classification(fill: dict) -> bool:
    classification = str(fill.get("classification") or "").lower()
    return (
        classification == "matched_order"
        or classification.startswith("matched_position")
        or (
            classification == "partial_fill"
            and _copy_trade_fill_matched_position_id(fill) is not None
        )
        or (
            classification == COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION
            and _copy_trade_fill_matched_position_id(fill) is None
        )
    )


def _copy_trade_fill_matched_position_id(fill: dict) -> int | None:
    raw = fill.get("matched_position_id")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _copy_trade_fill_qty(fill: dict) -> float:
    try:
        return abs(float(fill.get("quantity") or 0))
    except (TypeError, ValueError):
        return 0.0


def build_copy_trade_parity_records(
    source_positions: list[dict],
    mirror_fills: list[dict],
    source_fills: list[dict] | None = None,
    mirror_rejections: list[dict] | None = None,
    copied_filled_orders: list[dict] | None = None,
    *,
    window_padding_secs: int = COPY_TRADE_WINDOW_PADDING_SECS,
    extended_window_padding_secs: int = COPY_TRADE_EXTENDED_WINDOW_PADDING_SECS,
    pnl_tolerance: float = COPY_TRADE_PNL_TOLERANCE_DOLLARS,
    include_clean: bool = False,
) -> list[dict]:
    """Compare source live_positions P&L against actual source/mirror NT executions.

    ``include_clean`` (#1901 D) additionally returns groups with no finding as
    ``COPY_TRADE_CLEAN_KIND`` so the fill-drift report can reuse this leg
    assignment for every follower; callers that classify findings must filter
    that kind out. Default False is byte-identical.

    ``source_positions`` rows must include source/mirror account names plus the
    source live_position window. ``mirror_fills`` are raw nt_executions rows with
    ``classification='mirror'``. Returns actionable ``F_*`` records, honest
    ``G_DATA_QUALITY_DEGRADED`` records when a mirror account is completely dark
    for the session (visible "can't attest", not a silent pass), and
    benign-but-visible ``B_COPY_TRADE_VARIANCE`` context records. Persisted
    copied-order rejections are positive runtime telemetry: they keep a missing
    mirror fill actionable instead of misclassifying it as an unverifiable dark
    follower. No DB writes; this is pure audit logic.
    """
    mirror_by_account_root: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    for idx, fill in enumerate(mirror_fills or []):
        if str(fill.get("classification") or "mirror").lower() != "mirror":
            continue
        account = fill.get("account")
        root = _copy_trade_instrument_root(fill.get("instrument"))
        if account and root:
            mirror_by_account_root[(account, root)].append((idx, fill))
    # #1191: when NO mirror account produced classified fills this session the
    # feed itself was dark and copy-trade parity cannot be attested. One dark
    # follower beside live ones is a replication failure, not a feed outage (#2092).
    mirror_accounts_with_telemetry = {
        account for account, _root in mirror_by_account_root
    }
    configured_follower_accounts = {
        str(pos.get("mirror_account")).strip()
        for pos in source_positions or []
        if pos.get("mirror_account") and str(pos.get("mirror_account")).strip()
    }
    mirror_by_contract_side: dict[tuple[str, str], list[tuple[str, int, dict]]] = defaultdict(list)
    for (account, _root), account_fills in mirror_by_account_root.items():
        for fill_idx, fill in account_fills:
            contract = " ".join(str(fill.get("instrument") or "").upper().split())
            side = str(fill.get("side") or "").strip().lower()
            if contract and side in {"long", "short"}:
                mirror_by_contract_side[(contract, side)].append((account, fill_idx, fill))

    rejection_by_account_root: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    for idx, event in enumerate(mirror_rejections or []):
        if str(event.get("order_state") or "").strip().lower() not in {"reject", "rejected"}:
            continue
        if str(event.get("order_name") or "").strip().lower() != "copied":
            continue
        account = event.get("account")
        root = _copy_trade_instrument_root(event.get("instrument"))
        if account and root:
            rejection_by_account_root[(account, root)].append((idx, event))

    copied_order_by_account_root: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    close_copied_order_by_account_root: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    for idx, event in enumerate(copied_filled_orders or []):
        if str(event.get("order_state") or "").strip().lower() != "filled":
            continue
        account = event.get("account")
        root = _copy_trade_instrument_root(event.get("instrument"))
        name = str(event.get("order_name") or "").strip().lower()
        if str(event.get("order_type") or "").strip().lower() != "market":
            continue
        if account and root and event.get("order_id"):
            if name == "copied":
                copied_order_by_account_root[(account, root)].append((idx, event))
            elif name == "close copied":
                close_copied_order_by_account_root[(account, root)].append((idx, event))

    source_by_account_root: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    for idx, fill in enumerate(source_fills or []):
        if not _copy_trade_source_fill_classification(fill):
            continue
        account = fill.get("account")
        root = _copy_trade_instrument_root(fill.get("instrument"))
        if account and root:
            source_by_account_root[(account, root)].append((idx, fill))

    grouped: dict[tuple[int, str], dict] = {}
    used_fill_indices_by_leg: dict[tuple, set[int]] = defaultdict(set)

    def _select_time_window_leg(
        all_fills: list[tuple[int, dict]],
        used_indices: set[int],
        center,
        expected_side: str,
        needed_qty: float,
        padding_secs: int,
        *,
        only_unlinked: bool = False,
        not_before: pd.Timestamp | None = None,
        before: pd.Timestamp | None = None,
        allow_unreconciled_close: bool = False,
    ) -> list[tuple[int, dict]]:
        center_ts = _ts_naive(center)
        candidates = []
        for fill_idx, fill in all_fills:
            if fill_idx in used_indices:
                continue
            if only_unlinked and _copy_trade_fill_matched_position_id(fill) is not None:
                continue
            if (
                not allow_unreconciled_close
                and str(fill.get("classification") or "").lower()
                == COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION
            ):
                continue
            if str(fill.get("side") or "").strip().lower() != expected_side.lower():
                continue
            fill_ts = _ts_naive(fill.get("nt_time"))
            if not_before is not None and fill_ts < not_before:
                continue
            if before is not None and fill_ts >= before:
                continue
            delta = abs((fill_ts - center_ts).total_seconds())
            if delta <= padding_secs:
                candidates.append((delta, fill_ts, fill_idx, fill))
        selected = []
        qty_seen = 0.0
        for _, _, fill_idx, fill in sorted(candidates, key=lambda x: (x[0], x[1], x[2])):
            selected.append((fill_idx, fill))
            qty_seen += _copy_trade_fill_qty(fill)
            if qty_seen >= needed_qty:
                break
        return selected

    def _leg_qty(selected: list[tuple[int, dict]]) -> float:
        return sum(_copy_trade_fill_qty(fill) for _, fill in selected)

    def _source_position_fills(
        all_fills: list[tuple[int, dict]],
        used_indices: set[int],
        pos: dict,
        opened: pd.Timestamp,
        closed: pd.Timestamp,
        next_entry_anchor: pd.Timestamp | None = None,
    ) -> tuple[list[dict], list[str], pd.Timestamp | None, pd.Timestamp | None]:
        expected_entry_side = "Long" if float(pos.get("quantity") or 0) > 0 else "Short"
        expected_exit_side = "Short" if expected_entry_side == "Long" else "Long"
        needed_qty = abs(float(pos.get("quantity") or 0)) or 1.0
        position_id = pos.get("position_id")
        try:
            position_id_int = int(position_id)
        except (TypeError, ValueError):
            position_id_int = None

        notes: list[str] = []

        exact = [
            (fill_idx, fill)
            for fill_idx, fill in all_fills
            if position_id_int is not None
            and fill_idx not in used_indices
            and _copy_trade_fill_matched_position_id(fill) == position_id_int
        ]

        def _select_exact_leg(expected_side: str) -> list[tuple[int, dict]]:
            selected = []
            qty_seen = 0.0
            candidates = (
                (fill_idx, fill)
                for fill_idx, fill in exact
                if str(fill.get("side") or "").strip().lower() == expected_side.lower()
            )
            for fill_idx, fill in sorted(candidates, key=lambda item: (_ts_naive(item[1].get("nt_time")), item[0])):
                selected.append((fill_idx, fill))
                qty_seen += _copy_trade_fill_qty(fill)
                if qty_seen >= needed_qty:
                    break
            return selected

        selected_entry = _select_exact_leg(expected_entry_side)
        selected_exit = _select_exact_leg(expected_exit_side)
        reserved_indices = used_indices | {fill_idx for fill_idx, _ in [*selected_entry, *selected_exit]}
        exact_entry_anchor = (
            max(_ts_naive(fill.get("nt_time")) for _, fill in selected_entry)
            if selected_entry else None
        )
        entry_floor = exact_entry_anchor or opened

        def _select_leg_with_fallback(
            center,
            expected_side: str,
            leg_name: str,
            leg_needed_qty: float,
            not_before: pd.Timestamp | None = None,
        ) -> list[tuple[int, dict]]:
            # Legacy source nt_executions rows did not always carry
            # matched_position_id. Exact links win per leg; only truly
            # unlinked legacy rows can supplement the still-missing quantity,
            # bounded before the next source position's entry anchor.
            # A pending Close-order fill can only ever be an exit (#2092).
            allow_close = leg_name == "exit"
            strict = _select_time_window_leg(
                all_fills, reserved_indices, center, expected_side, leg_needed_qty,
                window_padding_secs, only_unlinked=True,
                not_before=not_before, before=next_entry_anchor,
                allow_unreconciled_close=allow_close,
            )
            if _leg_qty(strict) >= leg_needed_qty or extended_window_padding_secs <= window_padding_secs:
                return strict
            extended = _select_time_window_leg(
                all_fills, reserved_indices, center, expected_side, leg_needed_qty,
                extended_window_padding_secs, only_unlinked=True,
                not_before=not_before, before=next_entry_anchor,
                allow_unreconciled_close=allow_close,
            )
            if _leg_qty(extended) <= _leg_qty(strict):
                return strict
            max_delta = max(
                abs((_ts_naive(fill.get("nt_time")) - _ts_naive(center)).total_seconds())
                for _, fill in extended
            )
            if _leg_qty(extended) >= leg_needed_qty:
                notes.append(
                    f"{leg_name} leg matched {max_delta:.0f}s from anchor (beyond the strict "
                    f"{window_padding_secs}s window) — likely source/mirror fill-recording skew, "
                    "not a real economic divergence"
                )
            else:
                # Extended search helped but still didn't fully close the leg —
                # do NOT claim "not a real divergence" here. The position still
                # carries a genuine unclosed-quantity warning from the replay
                # below; this note must not contradict it.
                notes.append(
                    f"{leg_name} leg partially recovered at {max_delta:.0f}s from anchor "
                    f"(found {_leg_qty(extended):g} of {leg_needed_qty:g} needed) — still short; "
                    "treat as a genuine divergence, not fully explained by fill-recording skew"
                )
            return extended

        missing_entry_qty = max(0.0, needed_qty - _leg_qty(selected_entry))
        missing_exit_qty = max(0.0, needed_qty - _leg_qty(selected_exit))
        if missing_entry_qty > 0:
            selected_entry = [
                *selected_entry,
                *_select_leg_with_fallback(opened, expected_entry_side, "entry", missing_entry_qty),
            ]
            entry_floor = (
                max(_ts_naive(fill.get("nt_time")) for _, fill in selected_entry)
                if selected_entry else opened
            )
        if missing_exit_qty > 0:
            selected_exit = [
                *selected_exit,
                *_select_leg_with_fallback(
                    closed, expected_exit_side, "exit", missing_exit_qty,
                    not_before=entry_floor,
                ),
            ]
        selected_pairs = sorted(
            {fill_idx: fill for fill_idx, fill in [*selected_entry, *selected_exit]}.items(),
            key=lambda item: (_ts_naive(item[1].get("nt_time")), item[0]),
        )
        for fill_idx, _ in selected_pairs:
            used_indices.add(fill_idx)
        source_entry_anchor = (
            max(_ts_naive(fill.get("nt_time")) for _, fill in selected_entry)
            if selected_entry else None
        )
        return [fill for _, fill in selected_pairs], notes, source_entry_anchor, exact_entry_anchor

    def _mirror_position_fills(
        all_fills: list[tuple[int, dict]],
        used_indices: set[int],
        pos: dict,
        opened: pd.Timestamp,
        closed: pd.Timestamp,
        selected_entry: list[tuple[int, dict]],
        next_entry_anchor: pd.Timestamp | None = None,
    ) -> tuple[list[dict], list[str], bool]:
        expected_entry_side = "Long" if float(pos.get("quantity") or 0) > 0 else "Short"
        expected_exit_side = "Short" if expected_entry_side == "Long" else "Long"
        needed_qty = abs(float(pos.get("quantity") or 0)) or 1.0
        notes: list[str] = []
        delayed_lifecycle = False

        if selected_entry:
            max_entry_delta = max(
                abs((_ts_naive(fill.get("nt_time")) - opened).total_seconds())
                for _, fill in selected_entry
            )
            if max_entry_delta > window_padding_secs:
                notes.append(
                    f"entry leg matched {max_entry_delta:.0f}s from anchor (beyond the strict "
                    f"{window_padding_secs}s window)"
                )

        selected_exit: list[tuple[int, dict]] = []
        if _leg_qty(selected_entry) > 0:
            entry_anchor = max(_ts_naive(fill.get("nt_time")) for _, fill in selected_entry)
            candidates = []
            for fill_idx, fill in all_fills:
                if fill_idx in used_indices:
                    continue
                if any(fill_idx == entry_idx for entry_idx, _ in selected_entry):
                    continue
                if str(fill.get("side") or "").strip().lower() != expected_exit_side.lower():
                    continue
                fill_ts = _ts_naive(fill.get("nt_time"))
                if fill_ts < entry_anchor:
                    continue
                if next_entry_anchor is not None and fill_ts >= next_entry_anchor:
                    continue
                candidates.append((fill_ts, fill_idx, fill))
            qty_seen = 0.0
            for fill_ts, fill_idx, fill in sorted(candidates, key=lambda x: (x[0], x[1])):
                selected_exit.append((fill_idx, fill))
                qty_seen += _copy_trade_fill_qty(fill)
                if (fill_ts - closed).total_seconds() > extended_window_padding_secs:
                    delayed_lifecycle = True
                if qty_seen >= needed_qty:
                    break
            if selected_exit:
                max_exit_delta = max(
                    abs((_ts_naive(fill.get("nt_time")) - closed).total_seconds())
                    for _, fill in selected_exit
                )
                if max_exit_delta > extended_window_padding_secs:
                    if delayed_lifecycle:
                        notes.append(
                            f"exit leg matched {max_exit_delta:.0f}s after source close "
                            f"(beyond the benign {extended_window_padding_secs}s window)"
                        )
                    else:
                        notes.append(
                            f"exit leg matched {max_exit_delta:.0f}s before source close "
                            f"(beyond the strict {window_padding_secs}s window) — "
                            "compare source execution time before attributing this to reconciliation lag"
                        )
                elif max_exit_delta > window_padding_secs:
                    if _leg_qty(selected_exit) >= needed_qty:
                        notes.append(
                            f"exit leg matched {max_exit_delta:.0f}s from anchor (beyond the strict "
                            f"{window_padding_secs}s window) — likely source/mirror fill-recording skew, "
                            "not a real economic divergence"
                        )
                    else:
                        notes.append(
                            f"exit leg partially recovered at {max_exit_delta:.0f}s from anchor "
                            f"(found {_leg_qty(selected_exit):g} of {needed_qty:g} needed) — still short; "
                            "treat as a genuine divergence, not fully explained by fill-recording skew"
                        )

        selected_pairs = sorted(
            {fill_idx: fill for fill_idx, fill in [*selected_entry, *selected_exit]}.items(),
            key=lambda item: (_ts_naive(item[1].get("nt_time")), item[0]),
        )
        for fill_idx, _ in selected_pairs:
            used_indices.add(fill_idx)
        return [fill for _, fill in selected_pairs], notes, delayed_lifecycle

    sortable_positions = []
    for order_idx, pos in enumerate(source_positions or []):
        sortable_positions.append((
            int(pos.get("live_strategy_id") or 0),
            str(pos.get("mirror_account") or ""),
            _copy_trade_instrument_root(
                pos.get("contract_symbol") or pos.get("instrument") or pos.get("instrument_id")
            ),
            _ts_naive(pos.get("opened_at")) if pos.get("opened_at") is not None else pd.Timestamp.max,
            order_idx,
            pos,
        ))

    sorted_positions = sorted(sortable_positions, key=lambda x: (x[3], x[4], x[0], x[1], x[2]))
    source_stream_sorted_indices: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    mirror_stream_sorted_indices: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, current in enumerate(sorted_positions):
        _, mirror_account, root = current[:3]
        pos = current[5]
        source_account = pos.get("source_account")
        if source_account and mirror_account and root:
            source_stream_sorted_indices[(source_account, root, mirror_account)].append(idx)
        if mirror_account and root:
            mirror_stream_sorted_indices[(mirror_account, root)].append(idx)

    def _position_entry_side(pos: dict) -> str:
        return "Long" if float(pos.get("quantity") or 0) > 0 else "Short"

    def _position_needed_qty(pos: dict) -> float:
        return abs(float(pos.get("quantity") or 0)) or 1.0

    def _position_opened(sorted_idx: int) -> pd.Timestamp:
        return _ts_naive(sorted_positions[sorted_idx][5].get("opened_at"))

    def _exact_source_entry_anchor(pos: dict, all_fills: list[tuple[int, dict]]) -> pd.Timestamp | None:
        try:
            position_id_int = int(pos.get("position_id"))
        except (TypeError, ValueError):
            return None
        expected_side = _position_entry_side(pos)
        candidates = [
            (fill_idx, fill)
            for fill_idx, fill in all_fills
            if _copy_trade_fill_matched_position_id(fill) == position_id_int
            and str(fill.get("side") or "").strip().lower() == expected_side.lower()
        ]
        selected = []
        qty_seen = 0.0
        for fill_idx, fill in sorted(candidates, key=lambda item: (_ts_naive(item[1].get("nt_time")), item[0])):
            selected.append((fill_idx, fill))
            qty_seen += _copy_trade_fill_qty(fill)
            if qty_seen >= _position_needed_qty(pos):
                break
        if not selected:
            return None
        return max(_ts_naive(fill.get("nt_time")) for _, fill in selected)

    source_diag_by_sorted_idx: dict[int, list[dict]] = {}
    source_notes_by_sorted_idx: dict[int, list[str]] = {}
    source_entry_anchor_by_sorted_idx: dict[int, pd.Timestamp] = {}
    exact_source_entry_anchor_by_sorted_idx: dict[int, pd.Timestamp] = {}
    if source_fills is not None:
        for stream_key, sorted_indices in source_stream_sorted_indices.items():
            source_account, root, _mirror_account = stream_key
            stream_fills = source_by_account_root.get((source_account, root), [])
            used_source_indices = used_fill_indices_by_leg[stream_key]
            exact_anchor_by_idx = {
                sorted_idx: _exact_source_entry_anchor(sorted_positions[sorted_idx][5], stream_fills)
                for sorted_idx in sorted_indices
            }
            for sorted_idx, exact_anchor in exact_anchor_by_idx.items():
                if exact_anchor is not None:
                    exact_source_entry_anchor_by_sorted_idx[sorted_idx] = exact_anchor
            for pos_idx, sorted_idx in enumerate(sorted_indices):
                pos = sorted_positions[sorted_idx][5]
                opened_at = pos.get("opened_at")
                closed_at = pos.get("closed_at")
                if opened_at is None or closed_at is None:
                    continue
                next_entry_anchor = None
                if pos_idx + 1 < len(sorted_indices):
                    next_sorted_idx = sorted_indices[pos_idx + 1]
                    next_entry_anchor = exact_anchor_by_idx.get(next_sorted_idx) or _position_opened(next_sorted_idx)
                fills, notes, source_entry_anchor, exact_entry_anchor = _source_position_fills(
                    stream_fills,
                    used_source_indices,
                    pos,
                    _ts_naive(opened_at),
                    _ts_naive(closed_at),
                    next_entry_anchor,
                )
                source_diag_by_sorted_idx[sorted_idx] = fills
                source_notes_by_sorted_idx[sorted_idx] = notes
                if source_entry_anchor is not None:
                    source_entry_anchor_by_sorted_idx[sorted_idx] = source_entry_anchor
                if exact_entry_anchor is not None:
                    exact_source_entry_anchor_by_sorted_idx[sorted_idx] = exact_entry_anchor

    mirror_entry_by_sorted_idx: dict[int, list[tuple[int, dict]]] = {}
    mirror_fills_by_sorted_idx: dict[int, list[dict]] = {}
    mirror_notes_by_sorted_idx: dict[int, list[str]] = {}
    mirror_delayed_by_sorted_idx: dict[int, bool] = {}
    mirror_rejections_by_sorted_idx: dict[int, list[dict]] = {}
    mirror_unrecorded_entry_by_sorted_idx: dict[int, dict] = {}
    mirror_next_entry_anchor_by_sorted_idx: dict[int, pd.Timestamp] = {}
    consumed_mirror_fill_indices_by_account_root: dict[tuple[str, str], set[int]] = {}
    for stream_key, sorted_indices in mirror_stream_sorted_indices.items():
        mirror_account, root = stream_key
        stream_fills = mirror_by_account_root.get((mirror_account, root), [])
        stream_rejections = rejection_by_account_root.get((mirror_account, root), [])
        used_mirror_indices = used_fill_indices_by_leg[stream_key]
        consumed_mirror_fill_indices_by_account_root[(mirror_account, root)] = used_mirror_indices
        used_rejection_indices: set[int] = set()
        for pos_idx, sorted_idx in enumerate(sorted_indices):
            pos = sorted_positions[sorted_idx][5]
            opened_at = pos.get("opened_at")
            closed_at = pos.get("closed_at")
            mirror_entry_by_sorted_idx[sorted_idx] = []
            if opened_at is None or closed_at is None:
                continue
            next_entry_anchor = None
            if pos_idx + 1 < len(sorted_indices):
                next_sorted_idx = sorted_indices[pos_idx + 1]
                next_entry_anchor = (
                    exact_source_entry_anchor_by_sorted_idx.get(next_sorted_idx)
                    or _position_opened(next_sorted_idx)
                )
            if next_entry_anchor is not None:
                mirror_next_entry_anchor_by_sorted_idx[sorted_idx] = next_entry_anchor
            entry_anchor = source_entry_anchor_by_sorted_idx.get(sorted_idx) or _ts_naive(opened_at)
            expected_entry_side = _position_entry_side(pos)
            needed_qty = _position_needed_qty(pos)
            expected_rejection_actions = (
                {"buy"} if expected_entry_side == "Long" else {"sell", "sellshort"}
            )
            rejection_candidates = []
            for rejection_idx, event in stream_rejections:
                if rejection_idx in used_rejection_indices:
                    continue
                if str(event.get("order_type") or "").strip().lower() != "market":
                    continue
                event_action = str(event.get("order_action") or "").replace("_", "").strip().lower()
                if event_action not in expected_rejection_actions:
                    continue
                event_ts = _ts_naive(event.get("nt_time"))
                if next_entry_anchor is not None and event_ts >= next_entry_anchor:
                    continue
                delta = abs((event_ts - entry_anchor).total_seconds())
                if delta <= extended_window_padding_secs:
                    rejection_candidates.append((delta, event_ts, rejection_idx, event))
            selected_rejections = []
            ordered_rejections = sorted(
                rejection_candidates, key=lambda item: (item[0], item[1], item[2])
            )
            if ordered_rejections:
                _, _, rejection_idx, event = ordered_rejections[0]
                selected_rejections.append(event)
                used_rejection_indices.add(rejection_idx)
            mirror_rejections_by_sorted_idx[sorted_idx] = selected_rejections
            entry_candidates = []
            for fill_idx, fill in stream_fills:
                if fill_idx in used_mirror_indices:
                    continue
                if str(fill.get("side") or "").strip().lower() != expected_entry_side.lower():
                    continue
                fill_ts = _ts_naive(fill.get("nt_time"))
                if next_entry_anchor is not None and fill_ts >= next_entry_anchor:
                    continue
                delta = abs((fill_ts - entry_anchor).total_seconds())
                if delta <= extended_window_padding_secs:
                    entry_candidates.append((delta, fill_ts, fill_idx, fill))
            qty_seen = 0.0
            for _, _, fill_idx, fill in sorted(entry_candidates, key=lambda x: (x[0], x[1], x[2])):
                mirror_entry_by_sorted_idx[sorted_idx].append((fill_idx, fill))
                qty_seen += _copy_trade_fill_qty(fill)
                if qty_seen >= needed_qty:
                    break
            fills, notes, delayed = _mirror_position_fills(
                stream_fills,
                used_mirror_indices,
                pos,
                entry_anchor,
                _ts_naive(closed_at),
                mirror_entry_by_sorted_idx.get(sorted_idx, []),
                next_entry_anchor,
            )
            mirror_fills_by_sorted_idx[sorted_idx] = fills
            mirror_notes_by_sorted_idx[sorted_idx] = notes
            mirror_delayed_by_sorted_idx[sorted_idx] = delayed

    # A Filled copied entry order with no nt_executions row is not enough to
    # attest a copy. When a single such order and a single opposite-side exit
    # execution independently agree with one source position, however, the
    # roundtrip likely happened and the fill telemetry is incomplete. Require
    # strict account/root/side/quantity/time matches and reserve both identities
    # one-to-one; ambiguous concurrent-position evidence remains actionable F.
    candidate_pairs: dict[int, list[tuple[int, int, dict, dict]]] = defaultdict(list)
    for sorted_idx, (_, _, _, _, _, pos) in enumerate(sorted_positions):
        present_fills = mirror_fills_by_sorted_idx.get(sorted_idx, [])
        # Any assigned mirror execution makes this a real observed lifecycle
        # (possibly an orphaned entry), so it must remain visible as F.
        if present_fills:
            continue
        opened_at, closed_at = pos.get("opened_at"), pos.get("closed_at")
        account = pos.get("mirror_account")
        root = _copy_trade_instrument_root(pos.get("contract_symbol") or pos.get("instrument") or pos.get("instrument_id"))
        # live_positions.contract_symbol is often just the root ("GC"). The
        # matched source executions carry the traded NT contract ("GC DEC26").
        # Require one unambiguous traded contract before accepting copied-order
        # evidence; a root-only match could borrow a fill from another expiry.
        source_contracts = {
            " ".join(str(fill.get("instrument") or "").upper().split())
            for fill in source_diag_by_sorted_idx.get(sorted_idx, [])
        } - {""}
        if opened_at is None or closed_at is None or not account or not root or len(source_contracts) != 1:
            continue
        contract = next(iter(source_contracts))
        expected_entry = _position_entry_side(pos)
        expected_exit = "Short" if expected_entry == "Long" else "Long"
        needed_qty = _position_needed_qty(pos)
        entry_anchor = source_entry_anchor_by_sorted_idx.get(sorted_idx, _ts_naive(opened_at))
        source_position_fills = source_diag_by_sorted_idx.get(sorted_idx, [])
        source_exit_candidates = []
        for source_fill in source_position_fills:
            if str(source_fill.get("side") or "").strip().lower() != expected_exit.lower():
                continue
            try:
                if abs(float(source_fill.get("quantity") or 0)) != needed_qty:
                    continue
            except (TypeError, ValueError):
                continue
            source_exit_candidates.append(source_fill)
        if len(source_exit_candidates) != 1:
            continue
        source_exit = source_exit_candidates[0]
        next_entry_anchor = mirror_next_entry_anchor_by_sorted_idx.get(sorted_idx)
        for order_idx, event in copied_order_by_account_root.get((account, root), []):
            try:
                order_qty = abs(float(event.get("quantity") or 0))
            except (TypeError, ValueError):
                continue
            action = str(event.get("order_action") or "").replace("_", "").strip().lower()
            event_side = "Long" if action in {"buy", "buytocover"} else "Short" if action in {"sell", "sellshort"} else ""
            event_ts = _ts_naive(event.get("nt_time"))
            event_contract = " ".join(str(event.get("instrument") or "").upper().split())
            if (event_contract != contract or event_side != expected_entry or abs(order_qty - needed_qty) > 1e-9
                    or abs((event_ts - entry_anchor).total_seconds()) > window_padding_secs):
                continue
            # Exact order identity is authoritative for whether the entry fill
            # was persisted. The event itself remains eligible only if no exec
            # row for that order exists, even if another nearby fill is present.
            if any(str(fill.get("order_id") or "") == str(event["order_id"])
                   for _, fill in mirror_by_account_root.get((account, root), [])):
                continue
            exits = []
            for fill_idx, fill in mirror_by_account_root.get((account, root), []):
                if fill_idx in used_fill_indices_by_leg[(account, root)]:
                    continue
                fill_ts = _ts_naive(fill.get("nt_time"))
                try:
                    fill_qty = abs(float(fill.get("quantity") or 0))
                except (TypeError, ValueError):
                    continue
                matching_close_orders = [
                    close for _, close in close_copied_order_by_account_root.get((account, root), [])
                    if fill.get("order_id") not in (None, "")
                    and close.get("order_id") not in (None, "")
                    and str(close.get("order_id")) == str(fill.get("order_id"))
                    and " ".join(str(close.get("instrument") or "").upper().split()) == contract
                    and str(close.get("order_type") or "").strip().lower() == "market"
                    and str(close.get("order_action") or "").replace("_", "").strip().lower()
                        in ({"buy", "buytocover"} if expected_exit == "Long" else {"sell", "sellshort"})
                    and abs(float(close.get("quantity") or 0)) == needed_qty
                    and abs((_ts_naive(close.get("nt_time")) - fill_ts).total_seconds()) <= 5
                ]
                if (str(fill.get("side") or "").strip().lower() == expected_exit.lower()
                        and " ".join(str(fill.get("instrument") or "").upper().split()) == contract
                        and abs(fill_qty - needed_qty) <= 1e-9
                        and fill_ts >= event_ts
                        and (next_entry_anchor is None or fill_ts < next_entry_anchor)
                        and abs((fill_ts - _ts_naive(source_exit.get("nt_time"))).total_seconds()) <= 5
                        and len(matching_close_orders) == 1):
                    exit_frame = detect_price_frame_divergence(
                        [source_exit], [fill], root,
                        pair_window_secs=5,
                        threshold_usd=COPY_TRADE_PRICE_FRAME_DIVERGENCE_USD,
                    )
                    if len(exit_frame["pairs"]) == 1 and not exit_frame["diverged"]:
                        exits.append((fill_idx, fill))
            if len(exits) == 1:
                exit_idx, exit_fill = exits[0]
                candidate_pairs[sorted_idx].append((order_idx, exit_idx, event, exit_fill))
    order_candidate_owners: dict[str, set[int]] = defaultdict(set)
    exit_candidate_owners: dict[str, set[int]] = defaultdict(set)
    for sorted_idx, pairs in candidate_pairs.items():
        for order_idx, _exit_idx, event, exit_fill in pairs:
            order_candidate_owners[str(event.get("order_id"))].add(sorted_idx)
            exit_candidate_owners[str(exit_fill.get("order_id"))].add(sorted_idx)
    for sorted_idx, pairs in candidate_pairs.items():
        if len(pairs) != 1:
            continue
        _order_idx, _exit_idx, event, exit_fill = pairs[0]
        if (len(order_candidate_owners[str(event.get("order_id"))]) == 1
                and len(exit_candidate_owners[str(exit_fill.get("order_id"))]) == 1):
            mirror_unrecorded_entry_by_sorted_idx[sorted_idx] = {
                "order": event, "exit_fill": exit_fill,
            }

    # Cross-follower matches are per-fill evidence hints only. They never
    # establish a route or quantity-complete copy: candidates are shown only
    # when each unconsumed fill could contribute to the missing residual.
    possible_cross_follower_fills_by_sorted_idx: dict[int, list[dict]] = defaultdict(list)
    all_consumed_mirror_fill_indices = {
        (account, root, fill_idx)
        for (account, root), used_indices in consumed_mirror_fill_indices_by_account_root.items()
        for fill_idx in used_indices
    }
    for sorted_idx, (_, _, _, _, _, pos) in enumerate(sorted_positions):
        mirror_account = pos.get("mirror_account")
        if not mirror_account:
            continue
        expected_entry_side = _position_entry_side(pos)
        needed_qty = _position_needed_qty(pos)
        expected_entry_qty = sum(
            _copy_trade_fill_qty(fill)
            for _, fill in mirror_entry_by_sorted_idx.get(sorted_idx, [])
        )
        residual_qty = max(0.0, needed_qty - expected_entry_qty)
        source_entry_anchor = source_entry_anchor_by_sorted_idx.get(sorted_idx)
        source_fills_for_position = source_diag_by_sorted_idx.get(sorted_idx, [])
        source_contracts = {
            " ".join(str(fill.get("instrument") or "").upper().split())
            for fill in source_fills_for_position
            if str(fill.get("side") or "").strip().lower() == expected_entry_side.lower()
        } - {""}
        if (residual_qty <= 1e-9 or source_entry_anchor is None or len(source_contracts) != 1):
            continue
        source_contract = next(iter(source_contracts))
        for candidate_account, candidate_idx, candidate in mirror_by_contract_side.get(
            (source_contract, expected_entry_side.lower()), []
        ):
            if (candidate_account == mirror_account
                    or candidate_account not in configured_follower_accounts):
                continue
            candidate_root = _copy_trade_instrument_root(candidate.get("instrument"))
            if (candidate_account, candidate_root, candidate_idx) in all_consumed_mirror_fill_indices:
                continue
            candidate_qty = _copy_trade_fill_qty(candidate)
            if not math.isfinite(candidate_qty) or candidate_qty <= 0 or candidate_qty > residual_qty + 1e-9:
                continue
            try:
                candidate_time = _ts_naive(candidate.get("nt_time"))
                if pd.isna(candidate_time):
                    continue
                delta_secs = abs((candidate_time - source_entry_anchor).total_seconds())
            except (TypeError, ValueError, OverflowError):
                # Malformed execution telemetry is not allowed to abort
                # classification of the source position or the audit.
                continue
            if not math.isfinite(delta_secs) or delta_secs > window_padding_secs:
                continue
            possible_cross_follower_fills_by_sorted_idx[sorted_idx].append({
                "account": candidate_account,
                "instrument": candidate.get("instrument"),
                "side": candidate.get("side"),
                "quantity": candidate_qty,
                "nt_time": candidate.get("nt_time"),
                "delta_seconds": round(delta_secs, 3),
            })

    for sorted_idx, (_, _, _, _, _, pos) in enumerate(sorted_positions):
        closed_at = pos.get("closed_at")
        opened_at = pos.get("opened_at")
        if opened_at is None or closed_at is None:
            continue

        sid = int(pos["live_strategy_id"])
        mirror_account = pos.get("mirror_account")
        source_account = pos.get("source_account")
        root = _copy_trade_instrument_root(
            pos.get("contract_symbol") or pos.get("instrument") or pos.get("instrument_id")
        )
        if not mirror_account or not root:
            continue

        fills = mirror_fills_by_sorted_idx.get(sorted_idx, [])
        rejections = mirror_rejections_by_sorted_idx.get(sorted_idx, [])
        confirmed_mirror_rejection = bool(rejections)
        unrecorded_entry = mirror_unrecorded_entry_by_sorted_idx.get(sorted_idx)
        fill_window_notes = mirror_notes_by_sorted_idx.get(sorted_idx, [])
        delayed_mirror_lifecycle = mirror_delayed_by_sorted_idx.get(sorted_idx, False)
        source_diag_fills = []
        source_reconstructed = None
        source_fill_pnl = None
        copy_slippage_pnl = None
        source_warnings = []
        source_window_notes = source_notes_by_sorted_idx.get(sorted_idx, [])
        source_missing_diagnostics = False
        if source_fills is not None and source_account:
            source_diag_fills = source_diag_by_sorted_idx.get(sorted_idx, [])
            source_reconstructed = reconstruct_copy_trade_mirror_pnl(source_diag_fills, root)
            source_fill_pnl = float(source_reconstructed["pnl"])
            source_warnings = source_reconstructed["warnings"]
            source_missing_diagnostics = not source_diag_fills
        reconstructed = reconstruct_copy_trade_mirror_pnl(fills, root)
        price_frame = detect_price_frame_divergence(source_diag_fills, fills, root)
        source_pnl = float(pos.get("realized_pnl") or 0.0)
        mirror_pnl = float(reconstructed["pnl"])
        if source_fill_pnl is not None:
            copy_slippage_pnl = source_fill_pnl - mirror_pnl
        diff = source_pnl - mirror_pnl
        entry_suspect = bool(pos.get("entry_suspect"))
        missing_or_bad_mirror_fills = len(fills) < 2 or bool(reconstructed["warnings"])
        telemetry_incomplete_roundtrip = bool(unrecorded_entry) and not confirmed_mirror_rejection
        missing_or_bad_source_fills = (
            source_missing_diagnostics
            or (source_reconstructed is not None and (len(source_diag_fills) < 2 or bool(source_warnings)))
        )
        # A delayed live_positions.closed_at alone does not prove the follower
        # exited early (#964). Complete native source and mirror exit legs do:
        # #2000's follower flattened 59 minutes before the source's actual NT
        # exit, while the old window note called that source reconciliation lag.
        early_mirror_lifecycle = False
        if not missing_or_bad_source_fills and not missing_or_bad_mirror_fills:
            exit_side = "short" if float(pos.get("quantity") or 0) > 0 else "long"
            source_exits = [
                _ts_naive(fill.get("nt_time")) for fill in source_diag_fills
                if str(fill.get("side") or "").strip().lower() == exit_side
            ]
            mirror_exits = [
                _ts_naive(fill.get("nt_time")) for fill in fills
                if str(fill.get("side") or "").strip().lower() == exit_side
            ]
            if source_exits and mirror_exits:
                exit_lead_secs = (max(source_exits) - max(mirror_exits)).total_seconds()
                early_mirror_lifecycle = exit_lead_secs > extended_window_padding_secs
                if early_mirror_lifecycle:
                    fill_window_notes.append(
                        f"mirror exit preceded actual source execution by {exit_lead_secs:.0f}s "
                        "— confirmed follower early exit"
                    )
        source_sign_pnl = (
            source_fill_pnl
            if source_fill_pnl is not None and not missing_or_bad_source_fills
            else source_pnl
        )
        sign_mismatch = (
            abs(source_sign_pnl) > pnl_tolerance
            and abs(mirror_pnl) > pnl_tolerance
            and ((source_sign_pnl > 0) != (mirror_pnl > 0))
        )
        actionable = (
            entry_suspect
            or sign_mismatch
            or missing_or_bad_source_fills
            or missing_or_bad_mirror_fills
            or delayed_mirror_lifecycle
            or early_mirror_lifecycle
            or price_frame["diverged"]
            or telemetry_incomplete_roundtrip
        )
        actionable_beyond_mirror_fills = (
            entry_suspect
            or sign_mismatch
            or missing_or_bad_source_fills
            or delayed_mirror_lifecycle
            or early_mirror_lifecycle
            or price_frame["diverged"]
            or confirmed_mirror_rejection
        )
        telemetry_gap_only = (
            telemetry_incomplete_roundtrip
            and not fills
            and not reconstructed["warnings"]
            and not entry_suspect
            and not sign_mismatch
            and not missing_or_bad_source_fills
            and not delayed_mirror_lifecycle
            and not price_frame["diverged"]
            and not confirmed_mirror_rejection
        )
        # #2101: the SOURCE replay is diagnostic only — the authoritative source
        # P&L is live_positions.realized_pnl. When the mirror replays a complete,
        # flat roundtrip that matches it, a source replay warning (e.g. an exit
        # fill the loader could not admit) is an audit-coverage gap, not
        # evidence the copy diverged. Mirror-side replay warnings stay
        # actionable: an unclosed mirror quantity can be a live follower position.
        source_replay_gap_only = (
            bool(source_warnings)
            and not source_missing_diagnostics
            and not missing_or_bad_mirror_fills
            and not entry_suspect
            and not sign_mismatch
            and not delayed_mirror_lifecycle
            and not early_mirror_lifecycle
            and not price_frame["diverged"]
            and not telemetry_incomplete_roundtrip
            and not confirmed_mirror_rejection
            and abs(diff) <= pnl_tolerance
        )
        variance = (
            abs(diff) > pnl_tolerance
            or sign_mismatch
            or (
                source_fill_pnl is not None
                and (
                    abs(source_fill_pnl - mirror_pnl) > pnl_tolerance
                    or abs(source_fill_pnl - source_pnl) > pnl_tolerance
                )
            )
        )

        possible_cross_follower_fills = possible_cross_follower_fills_by_sorted_idx.get(
            sorted_idx, []
        )
        possible_cross_follower_fills.sort(
            key=lambda item: (item["account"], item["delta_seconds"], str(item["nt_time"]))
        )

        group_key = (sid, mirror_account)
        group = grouped.setdefault(group_key, {
            "kind": None,
            "live_strategy_id": sid,
            "source_account": source_account,
            "mirror_account": mirror_account,
            "instrument": root,
            "source_pnl": 0.0,
            "source_fill_pnl": None,
            "mirror_pnl": 0.0,
            "source_vs_mirror_slippage": None,
            "copy_slippage_pnl": None,
            "diff": 0.0,
            "entry_suspect_count": 0,
            "mirror_rejection_count": 0,
            "positions": [],
            "_has_actionable": False,
            "_has_actionable_beyond_mirror": False,
            # #1191 / PR #1261: "can't attest" means the mirror feed was dark
            # for EVERY follower this session (a telemetry outage). A single
            # dark follower while others stream is positive evidence the copier
            # did not replicate (e.g. a tab bound to an expired contract, #2092)
            # and stays actionable.
            "_mirror_telemetry_absent": (
                mirror_account not in mirror_accounts_with_telemetry
                and not mirror_accounts_with_telemetry
            ),
            "_mirror_account_status": pos.get("mirror_account_status"),
            "_mirror_account_blown_date": pos.get("mirror_account_blown_date"),
            "_has_variance": False,
        })
        group["source_pnl"] += source_pnl
        if source_fill_pnl is not None:
            group["source_fill_pnl"] = (group["source_fill_pnl"] or 0.0) + source_fill_pnl
        group["mirror_pnl"] += mirror_pnl
        if copy_slippage_pnl is not None:
            group["source_vs_mirror_slippage"] = (
                (group["source_vs_mirror_slippage"] or 0.0) + copy_slippage_pnl
            )
            group["copy_slippage_pnl"] = (
                (group["copy_slippage_pnl"] or 0.0) + copy_slippage_pnl
            )
        group["entry_suspect_count"] += 1 if entry_suspect else 0
        group["mirror_rejection_count"] += len(rejections)
        group["_has_actionable"] = group["_has_actionable"] or actionable
        group["_has_actionable_beyond_mirror"] = (
            group["_has_actionable_beyond_mirror"] or actionable_beyond_mirror_fills
        )
        group["_has_variance"] = group["_has_variance"] or variance
        group["positions"].append({
            "position_id": pos.get("position_id"),
            "source_pnl": source_pnl,
            "source_fill_pnl": source_fill_pnl,
            "mirror_pnl": mirror_pnl,
            "source_vs_mirror_slippage": copy_slippage_pnl,
            "copy_slippage_pnl": copy_slippage_pnl,
            "diff": diff,
            "entry_suspect": entry_suspect,
            "opened_at": opened_at,
            "closed_at": closed_at,
            "source_fills": source_diag_fills,
            "source_roundtrips": source_reconstructed["roundtrips"] if source_reconstructed else [],
            "source_warnings": source_warnings,
            "fills": fills,
            "mirror_rejections": rejections,
            "confirmed_mirror_rejection": confirmed_mirror_rejection,
            "unrecorded_filled_entry_order": unrecorded_entry["order"] if unrecorded_entry else None,
            "corroborating_exit_execution": unrecorded_entry["exit_fill"] if unrecorded_entry else None,
            "roundtrips": reconstructed["roundtrips"],
            "warnings": reconstructed["warnings"],
            "missing_or_bad_mirror_fills": missing_or_bad_mirror_fills,
            "missing_or_bad_source_fills": missing_or_bad_source_fills,
            "price_frame_divergence": price_frame["diverged"],
            "price_frame_max_delta_usd": price_frame["max_delta_usd"],
            "price_frame_pairs": price_frame["pairs"],
            "fill_window_notes": [*fill_window_notes, *source_window_notes],
            "delayed_mirror_lifecycle": delayed_mirror_lifecycle,
            "early_mirror_lifecycle": early_mirror_lifecycle,
            "source_missing_diagnostics": source_missing_diagnostics,
            "possible_cross_follower_fills": possible_cross_follower_fills,
            "actionable": actionable,
            "telemetry_gap_only": telemetry_gap_only,
            "source_replay_gap_only": source_replay_gap_only,
            "variance": variance,
            "diverged": actionable or variance,
        })

    records = []
    for group in grouped.values():
        group["diff"] = group["source_pnl"] - group["mirror_pnl"]
        # #1283: `diff` is a NET aggregate — opposite-signed per-position errors
        # cancel inside it. On 2026-07-29 sid 596 booked $31.00 of excess mirror
        # loss across three mirrored positions plus one $25.00 position that was
        # never mirrored at all; those cancelled to a headline `diff=$6.00` that
        # reads as rounding noise, and the finding was twice closed on a wrong
        # root cause. Carry the NON-cancelling gross divergence and the
        # un-mirrored position ids so the operator sees the real magnitude and
        # the actual actionable trigger.
        group["gross_diff"] = sum(abs(p["diff"]) for p in group["positions"])
        verified_positions = [
            p for p in group["positions"]
            if not p.get("missing_or_bad_mirror_fills")
            and not p.get("missing_or_bad_source_fills")
        ]
        group["verified_complete_position_count"] = len(verified_positions)
        group["verified_complete_source_pnl"] = sum(
            float(p.get("source_fill_pnl") if p.get("source_fill_pnl") is not None else p.get("source_pnl") or 0.0)
            for p in verified_positions
        )
        group["verified_complete_mirror_pnl"] = sum(
            float(p.get("mirror_pnl") or 0.0) for p in verified_positions
        )
        group["verified_complete_diff"] = sum(
            float(p.get("source_fill_pnl") if p.get("source_fill_pnl") is not None else p.get("source_pnl") or 0.0)
            - float(p.get("mirror_pnl") or 0.0)
            for p in verified_positions
        )
        group["verified_complete_gross_diff"] = sum(
            abs(
                float(p.get("source_fill_pnl") if p.get("source_fill_pnl") is not None else p.get("source_pnl") or 0.0)
                - float(p.get("mirror_pnl") or 0.0)
            )
            for p in verified_positions
        )
        group["verified_complete_variance"] = any(
            abs(
                float(p.get("source_fill_pnl") if p.get("source_fill_pnl") is not None else p.get("source_pnl") or 0.0)
                - float(p.get("mirror_pnl") or 0.0)
            ) > pnl_tolerance
            for p in verified_positions
        )
        group["unmirrored_position_ids"] = [
            p["position_id"] for p in group["positions"]
            if not p["fills"] and not p.get("unrecorded_filled_entry_order")
        ]
        group["telemetry_incomplete_position_ids"] = [
            p["position_id"] for p in group["positions"]
            if p.get("unrecorded_filled_entry_order")
        ]
        group["price_frame_divergence_position_count"] = sum(
            1 for p in group["positions"] if p.get("price_frame_divergence")
        )
        group["price_frame_max_delta_usd"] = max(
            (
                p["price_frame_max_delta_usd"]
                for p in group["positions"]
                if p.get("price_frame_max_delta_usd") is not None
            ),
            default=None,
        )
        group["terminal_amnesty_refused"] = False
        total_sign_mismatch = (
            abs(group["source_pnl"]) > pnl_tolerance
            and abs(group["mirror_pnl"]) > pnl_tolerance
            and ((group["source_pnl"] > 0) != (group["mirror_pnl"] > 0))
        )
        has_actionable = group.pop("_has_actionable")
        has_actionable_beyond_mirror = group.pop("_has_actionable_beyond_mirror")
        mirror_telemetry_absent = group.pop("_mirror_telemetry_absent")
        mirror_account_status = group.pop("_mirror_account_status")
        mirror_account_blown_date = group.pop("_mirror_account_blown_date")
        mirror_fill_gap = any(
            p.get("missing_or_bad_mirror_fills") for p in group["positions"]
        )
        mirror_account_status_terminal = mirror_account_status in {"blown", "closed"}
        mirror_account_terminal = mirror_account_status_terminal and mirror_fill_gap
        group_fill_variance = (
            group["source_fill_pnl"] is not None
            and (
                abs(group["source_fill_pnl"] - group["mirror_pnl"]) > pnl_tolerance
                or abs(group["source_fill_pnl"] - group["source_pnl"]) > pnl_tolerance
            )
        )
        has_variance = (
            group.pop("_has_variance")
            or abs(group["diff"]) > pnl_tolerance
            or total_sign_mismatch
            or group_fill_variance
        )
        telemetry_incomplete_roundtrip = any(
            p.get("unrecorded_filled_entry_order") is not None
            for p in group["positions"]
        )
        # #2101: a group whose only actionable signal is a source replay gap,
        # with net AND gross source-vs-mirror divergence inside tolerance, is a
        # coverage note — never Category F.
        source_replay_coverage_gap_only = (
            abs(group["diff"]) <= pnl_tolerance
            and group["gross_diff"] <= pnl_tolerance
            and all(
                not p.get("actionable") or p.get("source_replay_gap_only")
                for p in group["positions"]
            )
        )
        if has_actionable:
            if mirror_account_terminal:
                as_of_part = (
                    f" as of {mirror_account_blown_date}"
                    if mirror_account_blown_date is not None else ""
                )
                group["kind"] = "G_DATA_QUALITY_DEGRADED"
                group["degraded_cause"] = "mirror_account_terminal"
                group["degraded_reason"] = (
                    "[MIRROR ACCOUNT TERMINAL] mirror account "
                    f"{group['mirror_account']} is {mirror_account_status}"
                    f"{as_of_part}; the follower could not execute after the account "
                    "was revoked/closed, so source-vs-mirror divergence is expected by "
                    "construction and is NOT an executor bug"
                )
            elif mirror_telemetry_absent and not has_actionable_beyond_mirror:
                group["kind"] = "G_DATA_QUALITY_DEGRADED"
                group["degraded_cause"] = "mirror_telemetry_absent"
                group["degraded_reason"] = (
                    "[MIRROR TELEMETRY ABSENT] mirror account "
                    f"{group['mirror_account']} contributed no classified mirror fills "
                    "in the session; copy-trade parity cannot be attested"
                )
            elif telemetry_incomplete_roundtrip and all(
                not p.get("actionable") or p.get("telemetry_gap_only")
                for p in group["positions"]
            ):
                group["kind"] = "G_DATA_QUALITY_DEGRADED"
                group["degraded_cause"] = "mirror_entry_execution_missing"
                group["degraded_reason"] = (
                    "[MIRROR ENTRY EXECUTION MISSING] a unique Filled copied-order event "
                    "and opposite-side exit execution corroborate a roundtrip, but the "
                    "entry execution row is absent; mirror P&L cannot be reconstructed"
                )
            elif source_replay_coverage_gap_only:
                group["kind"] = "B_COPY_TRADE_VARIANCE"
                group["audit_coverage_note"] = (
                    "[SOURCE REPLAY INCOMPLETE] mirror replayed a complete roundtrip "
                    "matching the source realized P&L (net and gross diff within "
                    f"${pnl_tolerance:,.2f}); the source execution replay could not be "
                    "closed, so this is an audit-coverage gap, not a copy divergence"
                )
            else:
                if mirror_account_status_terminal and not mirror_fill_gap:
                    group["terminal_amnesty_refused"] = True
                    group["terminal_amnesty_refused_reason"] = (
                        f"mirror account {group['mirror_account']} is {mirror_account_status} "
                        "but executed every source leg (no missing mirror fills); divergence "
                        "is NOT explained by the terminal account"
                    )
                group["kind"] = "F_COPY_TRADE_PNL_DIVERGENCE"
            records.append(group)
            if (
                group.get("kind") == "G_DATA_QUALITY_DEGRADED"
                and group.get("degraded_cause") == "mirror_entry_execution_missing"
                and group.get("verified_complete_position_count", 0) > 0
                and group.get("verified_complete_gross_diff", 0.0) > pnl_tolerance
            ):
                # Keep the telemetry gap as its own G record, and report the
                # fully attested siblings separately as benign-but-visible B
                # variance context. Never mix the missing-entry position's
                # unverified mirror P&L into this record.
                variance_record = dict(group)
                complete_positions = []
                for position in verified_positions:
                    source_value = float(
                        position.get("source_fill_pnl")
                        if position.get("source_fill_pnl") is not None
                        else position.get("source_pnl") or 0.0
                    )
                    mirror_value = float(position.get("mirror_pnl") or 0.0)
                    complete_positions.append({
                        **position,
                        "source_pnl": source_value,
                        "diff": source_value - mirror_value,
                        "source_vs_mirror_slippage": (
                            float(position["source_fill_pnl"]) - mirror_value
                            if position.get("source_fill_pnl") is not None else None
                        ),
                        "copy_slippage_pnl": (
                            float(position["source_fill_pnl"]) - mirror_value
                            if position.get("source_fill_pnl") is not None else None
                        ),
                    })
                verified_source_fill_values = [
                    float(p["source_fill_pnl"])
                    for p in complete_positions
                    if p.get("source_fill_pnl") is not None
                ]
                has_complete_source_fills = len(verified_source_fill_values) == len(complete_positions)
                variance_record.update({
                    "kind": "B_COPY_TRADE_VARIANCE",
                    "degraded_cause": None,
                    "degraded_reason": None,
                    "positions": complete_positions,
                    "source_pnl": group["verified_complete_source_pnl"],
                    "source_fill_pnl": (
                        sum(verified_source_fill_values) if has_complete_source_fills else None
                    ),
                    "mirror_pnl": group["verified_complete_mirror_pnl"],
                    "diff": group["verified_complete_diff"],
                    "gross_diff": group["verified_complete_gross_diff"],
                    "source_vs_mirror_slippage": (
                        group["verified_complete_source_pnl"]
                        - group["verified_complete_mirror_pnl"]
                        if has_complete_source_fills else None
                    ),
                    "copy_slippage_pnl": (
                        group["verified_complete_source_pnl"]
                        - group["verified_complete_mirror_pnl"]
                        if has_complete_source_fills else None
                    ),
                    "unmirrored_position_ids": [],
                    "telemetry_incomplete_position_ids": [],
                    "entry_suspect_count": sum(
                        1 for p in complete_positions if p.get("entry_suspect")
                    ),
                    "mirror_rejection_count": sum(
                        len(p.get("mirror_rejections") or []) for p in complete_positions
                    ),
                })
                records.append(variance_record)
        elif has_variance:
            group["kind"] = "B_COPY_TRADE_VARIANCE"
            records.append(group)
        elif include_clean:
            group["kind"] = COPY_TRADE_CLEAN_KIND
            records.append(group)
    return records


def build_copy_trade_parity_findings(
    source_positions: list[dict],
    mirror_fills: list[dict],
    source_fills: list[dict] | None = None,
    **kwargs,
) -> list[dict]:
    """Compatibility wrapper returning only actionable copy-trade parity records."""
    return [
        r for r in build_copy_trade_parity_records(source_positions, mirror_fills, source_fills, **kwargs)
        if r.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE"
    ]


def load_copy_trade_parity_records(db, target_date: date, *, include_clean: bool = False) -> list[dict]:
    """Read source live_positions + nt_executions and compute copy-trade parity records."""
    mt_start = MT.localize(datetime.combine(target_date, dtime.min))
    mt_end = MT.localize(datetime.combine(target_date + timedelta(days=1), dtime.min))
    start_dt = mt_start.astimezone(pytz.utc).replace(tzinfo=None)
    end_dt = mt_end.astimezone(pytz.utc).replace(tzinfo=None)

    source_rows = db.execute(text("""
        SELECT DISTINCT
               ls.id AS live_strategy_id,
               COALESCE(NULLIF(BTRIM(lp.effective_account), ''),
                        sa.broker_account_name, sa.name) AS source_account,
               pfa.account_name AS mirror_account,
               w.instrument_id,
               lp.id AS position_id,
               lp.contract_symbol,
               lp.quantity,
               lp.avg_entry_price,
               lp.opened_at,
               lp.closed_at,
               lp.realized_pnl,
               COALESCE(lp.entry_suspect, FALSE) AS entry_suspect,
               pfa.status AS mirror_account_status,
               pfa.blown_date AS mirror_account_blown_date
        FROM live_strategies ls
        JOIN winners w ON w.id = ls.winner_id
        JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        JOIN prop_farm_accounts pfa
          ON pfa.sim_account_id = ls.sim_account_id
        JOIN live_positions lp ON lp.live_strategy_id = ls.id
        WHERE lp.opened_at >= :start
          AND lp.opened_at < :end_dt
          AND lp.closed_at IS NOT NULL
          AND pfa.account_name IS NOT NULL
          -- #1399: terminal mirrors are admitted only when they can be shown
          -- to have survived into this audited session. Terminal generations
          -- dated before this session remain excluded: admitting a stale
          -- generation fabricates phantom parity groups on seats carrying both
          -- stale terminal and live mirror generations.
          AND (
                pfa.status IN (
                    'eval', 'eval_passed', 'pa_pending',
                    'pa_active', 'funded', 'payout_received'
                )
             OR (
                    pfa.status IN ('blown', 'closed')
                    AND pfa.blown_date IS NOT NULL
                    AND pfa.blown_date >= :target_date
                )
             OR (
                    -- #1403: `blown_date` is only ever populated for 'blown'; every
                    -- 'closed' row carries NULL, so the dated leg above drops closed
                    -- mirrors entirely instead of reporting them informationally.
                    -- With no terminal date, generation recency is the survival proof:
                    -- admit an undated terminal only when it is still the current
                    -- generation for its seat as of the audited session. A generation
                    -- already superseded by a newer pfa row is not the binding the
                    -- copier used, so admitting it would fabricate the phantom parity
                    -- groups #1399 removed (measured: naive NULL-admission re-creates
                    -- one on 2026-07-28, seat 731 / pfa 30).
                    pfa.status IN ('blown', 'closed')
                    AND pfa.blown_date IS NULL
                    AND pfa.created_at::date <= :target_date
                    AND NOT EXISTS (
                        SELECT 1 FROM prop_farm_accounts newer
                        WHERE newer.sim_account_id = pfa.sim_account_id
                          AND newer.created_at::date <= :target_date
                          AND (newer.created_at, newer.id) > (pfa.created_at, pfa.id)
                    )
             )
          )
        ORDER BY ls.id, pfa.account_name, lp.opened_at
    """), {"start": start_dt, "end_dt": end_dt, "target_date": target_date}).fetchall()

    source_positions = [
        {
            "live_strategy_id": int(r[0]),
            "source_account": r[1],
            "mirror_account": r[2],
            "instrument_id": r[3],
            "position_id": int(r[4]),
            "contract_symbol": r[5],
            "quantity": r[6],
            "avg_entry_price": r[7],
            "opened_at": r[8],
            "closed_at": r[9],
            "realized_pnl": r[10],
            "entry_suspect": bool(r[11]),
            "mirror_account_status": r[12],
            "mirror_account_blown_date": r[13],
        }
        for r in source_rows
    ]
    if not source_positions:
        return []

    mirror_accounts = sorted({p["mirror_account"] for p in source_positions if p.get("mirror_account")})
    source_accounts = sorted({p["source_account"] for p in source_positions if p.get("source_account")})
    if not mirror_accounts:
        return []

    fill_start = start_dt - timedelta(seconds=COPY_TRADE_EXTENDED_WINDOW_PADDING_SECS)
    fill_end = end_dt + timedelta(seconds=COPY_TRADE_EXTENDED_WINDOW_PADDING_SECS)
    fill_stmt = text("""
        SELECT account, instrument, side, quantity, price, nt_time, classification, matched_position_id, order_id, id
        FROM nt_executions
        WHERE classification = 'mirror'
          AND account IN :accounts
          AND nt_time >= :start
          AND nt_time < :end_dt
        ORDER BY account, instrument, nt_time
    """).bindparams(bindparam("accounts", expanding=True))
    fill_rows = db.execute(fill_stmt, {
        "accounts": mirror_accounts,
        "start": fill_start,
        "end_dt": fill_end,
    }).fetchall()
    mirror_fills = [
        {
            "account": r[0],
            "instrument": r[1],
            "side": r[2],
            "quantity": r[3],
            "price": r[4],
            "nt_time": r[5],
            "classification": r[6],
            "matched_position_id": r[7],
            "order_id": r[8],
            "id": r[9],
        }
        for r in fill_rows
    ]
    source_fill_rows = []
    if source_accounts:
        source_fill_stmt = text("""
            SELECT account, instrument, side, quantity, price, nt_time,
                   CASE
                       WHEN classification IS NULL AND reconciled_at IS NULL
                           THEN :unreconciled
                       ELSE classification
                   END AS classification,
                   matched_position_id
            FROM nt_executions
            WHERE account IN :accounts
              AND nt_time >= :start
              AND nt_time < :end_dt
                  AND (
                    classification = 'matched_order'
                    OR classification LIKE 'matched_position%'
                    OR (
                        classification = 'partial_fill'
                        AND matched_position_id IS NOT NULL
                    )
                    -- #2092: executor-issued exits the reconciler leaves
                    -- pending (ambiguous_entry since #2049). Admitted only
                    -- when the native order is a Filled NT "Close" order,
                    -- which can never open a position. Exit-leg fallback only.
                    OR (
                        classification IS NULL
                        AND reconciled_at IS NULL
                        AND matched_position_id IS NULL
                        AND EXISTS (
                            SELECT 1
                            FROM nt_order_events oe
                            WHERE oe.account = nt_executions.account
                              AND oe.order_id = nt_executions.order_id
                              AND LOWER(BTRIM(COALESCE(oe.order_name, ''))) = 'close'
                              AND LOWER(BTRIM(oe.order_state)) IN ('filled', 'fill')
                        )
                    )
                  )
            ORDER BY account, instrument, nt_time
        """).bindparams(bindparam("accounts", expanding=True))
        source_fill_rows = db.execute(source_fill_stmt, {
            "accounts": source_accounts,
            "unreconciled": COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION,
            "start": fill_start,
            "end_dt": fill_end,
        }).fetchall()
    source_fills = [
        {
            "account": r[0],
            "instrument": r[1],
            "side": r[2],
            "quantity": r[3],
            "price": r[4],
            "nt_time": r[5],
            "classification": r[6],
            "matched_position_id": r[7],
        }
        for r in source_fill_rows
    ]
    rejection_stmt = text("""
        SELECT id, order_id, account, instrument, order_name, order_type,
               order_action, order_state, quantity, nt_time, native_reason
        FROM nt_order_events
        WHERE account IN :accounts
          AND nt_time >= :start
          AND nt_time < :end_dt
          AND LOWER(BTRIM(order_state)) IN ('reject', 'rejected')
          AND LOWER(BTRIM(COALESCE(order_name, ''))) = 'copied'
        ORDER BY account, instrument, nt_time
    """).bindparams(bindparam("accounts", expanding=True))
    rejection_rows = db.execute(rejection_stmt, {
        "accounts": mirror_accounts,
        "start": fill_start,
        "end_dt": fill_end,
    }).fetchall()
    mirror_rejections = [
        {
            "event_id": r[0],
            "order_id": r[1],
            "account": r[2],
            "instrument": r[3],
            "order_name": r[4],
            "order_type": r[5],
            "order_action": r[6],
            "order_state": r[7],
            "quantity": r[8],
            "nt_time": r[9],
            "native_reason": r[10],
        }
        for r in rejection_rows
    ]
    copied_order_rows = db.execute(text("""
        SELECT id, order_id, account, instrument, order_name, order_type,
               order_action, order_state, quantity, nt_time
        FROM nt_order_events
        WHERE account IN :accounts
          AND nt_time >= :start
          AND nt_time < :end_dt
          AND LOWER(BTRIM(order_state)) = 'filled'
          AND LOWER(BTRIM(COALESCE(order_name, ''))) IN ('copied', 'close copied')
          AND LOWER(BTRIM(order_type)) = 'market'
          AND (
              LOWER(BTRIM(COALESCE(order_name, ''))) = 'close copied'
              OR NOT EXISTS (
                  SELECT 1 FROM nt_executions ne
                  WHERE ne.account = nt_order_events.account
                    AND ne.order_id = nt_order_events.order_id
              )
          )
        ORDER BY account, instrument, nt_time
    """).bindparams(bindparam("accounts", expanding=True)), {
        "accounts": mirror_accounts,
        "start": fill_start,
        "end_dt": fill_end,
    }).fetchall()
    copied_filled_orders = [
        {
            "event_id": r[0], "order_id": r[1], "account": r[2],
            "instrument": r[3], "order_name": r[4], "order_type": r[5],
            "order_action": r[6], "order_state": r[7],
            "quantity": r[8], "nt_time": r[9],
        }
        for r in copied_order_rows
    ]
    return build_copy_trade_parity_records(
        source_positions, mirror_fills, source_fills, mirror_rejections,
        copied_filled_orders=copied_filled_orders,
        include_clean=include_clean,
    )


def load_single_frame_price_sanity(db, target_date: date, sessions=8) -> dict:
    """Load source executions and assess their basis-relative price frame.

    This is intentionally a read-only, best-effort audit supplement: missing bar
    parquet becomes a visible no-reference cohort rather than aborting the
    money-path audit.
    """
    empty = {
        "cohorts": [], "outlier_count": 0, "outlier_cohort_count": 0,
        "basis_shift_count": 0, "unassessed_cohort_count": 0,
        "roll_transition_unassessed_count": 0,
        "unmatched_fill_count": 0, "assessed_cohort_count": 0,
        "sensitivity_usd_by_root": {},
    }
    try:
        sessions = int(sessions)
        if sessions < 1:
            raise ValueError("sessions must be positive")
        start_date = target_date - timedelta(days=sessions - 1)
        start_dt = datetime.combine(start_date, dtime.min)
        end_dt = datetime.combine(target_date + timedelta(days=1), dtime.min)
        rows = db.execute(text("""
            SELECT account, instrument, price, nt_time
            FROM nt_executions
            WHERE classification IN (
                'matched_position', 'matched_position_backfill', 'matched_order'
            )
              AND nt_time >= :start
              AND nt_time < :end_dt
            ORDER BY nt_time, account
        """), {"start": start_dt, "end_dt": end_dt}).fetchall()
        fills = [
            {
                "account": row[0], "instrument": row[1], "price": row[2],
                "nt_time": row[3],
            }
            for row in rows
        ]

        bar_cache = {}

        def _bar_lookup(root, session_date):
            key = (root, session_date)
            if key in bar_cache:
                return bar_cache[key]
            try:
                frame = load_combined_data(root, session_date)
                if frame is None or frame.empty:
                    bar_cache[key] = None
                    return None
                # Window to the cohort's own UTC session BEFORE materialising, and build
                # the mapping vectorised. The stitched cache is the full history (measured:
                # 388,247 rows for GC on 2026-08-03); an unwindowed `iterrows()` over it
                # once per (root, day) cohort would add minutes to the daily money-path
                # audit for data that is discarded on lookup anyway.
                index = pd.DatetimeIndex(frame.index)
                if index.tz is not None:
                    index = index.tz_convert("UTC").tz_localize(None)
                index = index.floor("min")
                day_start = pd.Timestamp(session_date)
                day_end = day_start + pd.Timedelta(days=1)
                mask = (index >= day_start) & (index < day_end)
                if not mask.any():
                    bar_cache[key] = None
                    return None
                bars = dict(zip(
                    index[mask].to_pydatetime(),
                    zip(
                        frame["High"].to_numpy()[mask].tolist(),
                        frame["Low"].to_numpy()[mask].tolist(),
                    ),
                ))
                bar_cache[key] = bars or None
            except Exception:  # missing/corrupt parquet is a no-reference cohort
                bar_cache[key] = None
            return bar_cache[key]

        def _utc_date(value):
            timestamp = pd.Timestamp(value)
            if timestamp.tzinfo is not None:
                timestamp = timestamp.tz_convert("UTC").tz_localize(None)
            return timestamp.date()

        prior_fills = [fill for fill in fills if _utc_date(fill["nt_time"]) < target_date]
        target_fills = [fill for fill in fills if _utc_date(fill["nt_time"]) == target_date]
        prior_assessment = assess_single_frame_prices(
            prior_fills, _bar_lookup, COPY_TRADE_POINT_VALUE_BY_ROOT
        )
        trailing_basis = defaultdict(list)
        for cohort in prior_assessment["cohorts"]:
            # ONLY fully-assessed cohorts may seed the trailing basis. An
            # `insufficient_cohort` still reports `basis_points` (so the history is not
            # starved), but a median over 1-7 fills is noise — measured cohorts that
            # small exist in production (CL 2026-07-31 n=2, SI 2026-07-28 n=6), and
            # admitting them would manufacture false H_SINGLE_FRAME_BASIS_SHIFT alarms.
            if cohort.get("status") == "assessed" and cohort.get("basis_points") is not None:
                trailing_basis[cohort["root"]].append(cohort["basis_points"])
        # Use the same dated resolver that execution uses.  This lets the
        # detector identify a whole-root basis move that overlaps the outgoing
        # contract's final session.  Calendar metadata is explanatory, not
        # exculpatory: the basis-shift alert remains active until independent
        # exact-contract market evidence clears it.
        from src.crosstrade.trading import _instrument_for_nt

        return assess_single_frame_prices(
            target_fills,
            _bar_lookup,
            COPY_TRADE_POINT_VALUE_BY_ROOT,
            trailing_basis=dict(trailing_basis),
            contract_resolver=lambda root, session_date: _instrument_for_nt(
                f"{root}.v.0", ref_date=session_date
            ),
        )
    except Exception as exc:  # noqa: BLE001 — sanity supplement must never abort the audit
        print(f"⚠ single-frame price sanity unavailable: {exc} — continuing audit")
        return empty


def load_frozen_tick_frames(db, target_date: date) -> dict:
    """Load target-day source fills and NT heartbeats for frozen-tick assessment.

    This read-only supplement is best-effort: missing heartbeat telemetry remains
    visibly unassessed and any loader failure must not abort the money-path audit.
    """
    empty = {
        "cohorts": [], "frozen_fill_count": 0, "frozen_cohort_count": 0,
        "unassessed_cohort_count": 0, "uncovered_fill_count": 0,
        "assessed_cohort_count": 0, "max_frozen_age_s": None,
    }
    try:
        start_dt = datetime.combine(target_date, dtime.min)
        end_dt = datetime.combine(target_date + timedelta(days=1), dtime.min)
        hb_start = start_dt - timedelta(hours=1)
        fill_rows = db.execute(text("""
            SELECT account, instrument, price, nt_time
            FROM nt_executions
            WHERE classification IN (
                'matched_position', 'matched_position_backfill', 'matched_order'
            )
              AND nt_time >= :start
              AND nt_time < :end_dt
            ORDER BY nt_time, account
        """), {"start": start_dt, "end_dt": end_dt}).fetchall()
        heartbeat_rows = db.execute(text("""
            SELECT instrument, last_tick_utc, received_at, source, provider,
                   CASE
                     WHEN raw_json->>'quote_snapshot_ok' IN ('true', 'false')
                     THEN (raw_json->>'quote_snapshot_ok')::boolean
                     ELSE NULL
                   END AS quote_snapshot_ok
            FROM nt_tick_heartbeats
            WHERE received_at >= :hb_start
              AND received_at < :end_dt
            ORDER BY instrument, received_at
        """), {"hb_start": hb_start, "end_dt": end_dt}).fetchall()
        fills = [
            {
                "account": row[0], "instrument": row[1], "price": row[2],
                "nt_time": row[3],
            }
            for row in fill_rows
        ]
        heartbeats = [
            {
                "instrument": row[0], "last_tick_utc": row[1], "received_at": row[2],
                "source": row[3], "provider": row[4], "quote_snapshot_ok": row[5],
            }
            for row in heartbeat_rows
        ]
        return assess_frozen_tick_frames(fills, heartbeats)
    except Exception as exc:  # noqa: BLE001 — sanity supplement must never abort the audit
        print(f"⚠ frozen-tick frame check unavailable: {exc} — continuing audit")
        return empty


def load_terminal_seat_strategies(db) -> list[dict]:
    """Enabled live_strategies whose sim seat maps ONLY to terminal prop_farm_accounts."""
    rows = db.execute(text("""
        SELECT ls.id AS live_strategy_id,
               ls.sim_account_id,
               COALESCE(sa.broker_account_name, sa.name) AS source_account,
               w.instrument_id,
               count(pfa.id) AS mapped_accounts,
               string_agg(pfa.account_name || ':' || pfa.status, ', ' ORDER BY pfa.id) AS mirrors
        FROM live_strategies ls
        JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        JOIN winners w ON w.id = ls.winner_id
        JOIN prop_farm_accounts pfa ON pfa.sim_account_id = ls.sim_account_id
        WHERE ls.is_enabled = TRUE
        GROUP BY 1, 2, 3, 4
        HAVING count(*) FILTER (
                 WHERE pfa.status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
               ) = 0
        ORDER BY ls.id
    """)).fetchall()
    return [
        {
            "live_strategy_id": int(row[0]),
            "sim_account_id": row[1],
            "source_account": row[2],
            "instrument_id": row[3],
            "mapped_accounts": int(row[4]),
            "mirrors": row[5],
        }
        for row in rows
    ]


def load_copy_trade_parity_findings(db, target_date: date) -> list[dict]:
    """Compatibility wrapper returning only actionable copy-trade parity findings."""
    return [
        r for r in load_copy_trade_parity_records(db, target_date)
        if r.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE"
    ]


def print_copy_trade_parity(records: list[dict]) -> None:
    print("\nCOPY-TRADE PARITY — source sim vs prop-farm mirror executions")
    if not records:
        print("  ✓ No source-vs-mirror P&L divergence detected")
        return

    findings = [r for r in records if r.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE"]
    contexts = [r for r in records if r.get("kind") == "B_COPY_TRADE_VARIANCE"]
    degraded = [r for r in records if r.get("kind") == "G_DATA_QUALITY_DEGRADED"]
    if findings:
        print(f"  ⚠ {len(findings)} copy-trade parity failure(s)")
    if contexts:
        print(f"  · {len(contexts)} complete copy-trade variance context record(s)")
    degraded_telemetry_absent = [
        r for r in degraded if r.get("degraded_cause") == "mirror_telemetry_absent"
    ]
    degraded_terminal = [
        r for r in degraded if r.get("degraded_cause") == "mirror_account_terminal"
    ]
    degraded_missing_entry = [
        r for r in degraded if r.get("degraded_cause") == "mirror_entry_execution_missing"
    ]
    if degraded_telemetry_absent:
        print(
            f"  ⚑ {len(degraded_telemetry_absent)} copy-trade parity unverifiable "
            "(mirror telemetry absent)"
        )
    if degraded_terminal:
        print(
            f"  ⚑ {len(degraded_terminal)} copy-trade divergence expected — "
            "mirror prop account terminal (blown/closed)"
        )
    if degraded_missing_entry:
        print(
            f"  ⚑ {len(degraded_missing_entry)} copy-trade roundtrip(s) have incomplete "
            "mirror entry execution telemetry"
        )
    for f in records:
        source_fill_part = (
            f" source_fill_pnl=${f['source_fill_pnl']:,.2f}"
            if f.get("source_fill_pnl") is not None else ""
        )
        slippage_part = (
            f" copy_slippage_pnl=${f['copy_slippage_pnl']:,.2f}"
            if f.get("copy_slippage_pnl") is not None else ""
        )
        if f.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE":
            marker = "⚠"
        elif f.get("kind") == "B_COPY_TRADE_VARIANCE":
            marker = "·"
        else:
            marker = "⚑"
        degraded_reason = (
            f" degraded_reason={f['degraded_reason']}"
            if f.get("degraded_reason") else ""
        )
        if f.get("audit_coverage_note"):
            degraded_reason += f" coverage_note={f['audit_coverage_note']}"
        gross_part = (
            f" gross_diff=${f['gross_diff']:,.2f}"
            if f.get("gross_diff") is not None else ""
        )
        unmirrored_ids = f.get("unmirrored_position_ids") or []
        unmirrored_part = (
            f" unmirrored_positions=[{', '.join(str(i) for i in unmirrored_ids)}]"
            if unmirrored_ids else ""
        )
        rejection_part = (
            f" mirror_entry_rejections={f['mirror_rejection_count']}"
            if f.get("mirror_rejection_count") else ""
        )
        price_frame_part = (
            f" price_frame_divergence={f['price_frame_divergence_position_count']}pos "
            f"max_delta=${f['price_frame_max_delta_usd']:,.2f}"
            if f.get("price_frame_divergence_position_count")
            and f.get("price_frame_max_delta_usd") is not None else ""
        )
        terminal_amnesty_refused_part = (
            f" terminal_amnesty_refused={f['terminal_amnesty_refused_reason']}"
            if f.get("terminal_amnesty_refused") else ""
        )
        verified_variance_part = (
            f" complete_positions={f['verified_complete_position_count']}"
            f" verified_diff=${f['verified_complete_diff']:,.2f}"
            f" verified_gross_diff=${f['verified_complete_gross_diff']:,.2f}"
            if f.get("degraded_cause") == "mirror_entry_execution_missing"
            and f.get("verified_complete_position_count") else ""
        )
        print(
            f"  {marker} [{f.get('kind')}] sid={f['live_strategy_id']} "
            f"source={f.get('source_account') or '?'} mirror={f.get('mirror_account') or '?'} "
            f"instr={f.get('instrument') or '?'} source_pnl=${f['source_pnl']:,.2f} "
            + (
                "mirror_pnl=UNATTESTABLE (entry execution telemetry missing) "
                "diff=UNATTESTABLE gross_diff=UNATTESTABLE"
                if f.get("degraded_cause") == "mirror_entry_execution_missing"
                else f"mirror_pnl=${f['mirror_pnl']:,.2f}{source_fill_part}{slippage_part} "
                     f"diff=${f['diff']:,.2f}{gross_part}"
            )
            + f"{unmirrored_part}{price_frame_part}{verified_variance_part} "
            f"entry_suspect={f.get('entry_suspect_count', 0)}{rejection_part}{degraded_reason}"
            f"{terminal_amnesty_refused_part}"
        )
        for p in f.get("positions", [])[:8]:
            unrecorded_order = p.get("unrecorded_filled_entry_order")
            corroborating_exit = p.get("corroborating_exit_execution")
            if unrecorded_order and corroborating_exit:
                fills_desc = (
                    "entry execution missing; copied order Filled "
                    f"id={unrecorded_order.get('order_id')}; exit execution present "
                    f"id={corroborating_exit.get('order_id')}"
                )
            else:
                fills_desc = ", ".join(
                    f"{fill.get('side')} {float(fill.get('price')):.3f} @{fill.get('nt_time')}"
                    for fill in p.get("fills", [])[:4]
                ) or "no mirror fills"
            warn = f" warnings={'; '.join(p['warnings'])}" if p.get("warnings") else ""
            source_warn = (
                f" source_warnings={'; '.join(p['source_warnings'])}"
                if p.get("source_warnings") else ""
            )
            source_diag = (
                " source_missing_diagnostics=true"
                if p.get("source_missing_diagnostics") else ""
            )
            source_fill_part = (
                f" source_fill=${p['source_fill_pnl']:,.2f}"
                if p.get("source_fill_pnl") is not None else ""
            )
            slippage_part = (
                f" copy_slip=${p['copy_slippage_pnl']:,.2f}"
                if p.get("copy_slippage_pnl") is not None else ""
            )
            window_note = (
                f" note={'; '.join(p['fill_window_notes'])}"
                if p.get("fill_window_notes") else ""
            )
            price_frame_part = (
                f" price_frame_max_delta=${p['price_frame_max_delta_usd']:,.2f}"
                if p.get("price_frame_divergence")
                and p.get("price_frame_max_delta_usd") is not None else ""
            )
            cross_follower_part = ""
            cross_candidates = p.get("possible_cross_follower_fills") or []
            if cross_candidates:
                candidates_text = ", ".join(
                    f"{item['account']} {item['side']} {item['quantity']:g} "
                    f"{item['instrument']} @{item['nt_time']} "
                    f"({item['delta_seconds']:g}s)"
                    for item in cross_candidates[:4]
                )
                omitted_count = max(0, len(cross_candidates) - 4)
                truncation = f" (+{omitted_count} more; total={len(cross_candidates)})" if omitted_count else ""
                cross_follower_part = (
                    f" possible_cross_follower_fills=[{candidates_text}]{truncation} "
                    "(nearby fill is not proof of route causation)"
                )
            rejection_diag = (
                f" mirror_entry_rejections={len(p.get('mirror_rejections', []))}"
                if p.get("mirror_rejections") else ""
            )
            print(
                f"    pos={p.get('position_id')} source=${p['source_pnl']:,.2f} "
                + (
                    "mirror=UNATTESTABLE"
                    if unrecorded_order else f"mirror=${p['mirror_pnl']:,.2f}{source_fill_part}{slippage_part}"
                )
                + " "
                f"suspect={str(p.get('entry_suspect')).lower()} "
                f"fills=[{fills_desc}]{warn}{source_warn}{source_diag}{window_note}"
                f"{price_frame_part}{rejection_diag}{cross_follower_part}"
            )


def print_bench_copy_trade_observations(records: list[dict]) -> None:
    """Render bench copy gaps without Category-F/warning syntax."""
    if not records:
        return
    print(f"\n  ℹ Bench copy-parity observations (non-alerting): {len(records)}")
    for record in records[:10]:
        print(
            "    bench copy observation: "
            f"sid={record.get('live_strategy_id', '?')} "
            f"source={record.get('source_account') or '?'} "
            f"mirror={record.get('mirror_account') or '?'} "
            f"diff=${float(record.get('diff') or 0.0):,.2f}"
        )


# =============================================================================
# Issue #312 — Signal-Emission Parity
# =============================================================================

# Known suppression-gate codes, ordered most→least specific. The first key
# in this dict wins the "top gate" label for the Telegram summary so noisy
# session-wide markers (startup_no_daily_loss_limit) don't outrank specific
# strategy-day events (news_lockout, stale_tick_suspect).
SUPPRESSION_GATE_ORDER = [
    "news_lockout",
    "daily_loss_limit",
    "stale_tick_suspect",
    "firm_floor_snapshot_breaker",
    "firm_floor_stale_snapshot",
    "firm_floor_no_snapshot",
    "firm_floor_config_error",
    "firm_floor_config_missing",
    "failure_pause",
    "zero_quantity",
    "entry_price_estimate_failed",
    "startup_no_daily_loss_limit",
    "startup_no_max_drawdown",
    "sl_bar_overlap",
]

# #2088 — markers counted for forensics that never refused anything:
# `sl_bar_overlap_observed` is logged and the entry is submitted anyway
# (executor V4.1.43 / #313). It must never become top_gate (it once outranked a
# real blocking gate for sid 913), and it is deliberately absent from
# EXPLAINABLE_GATES so it can never explain or demote a gap either.
OBSERVATION_ONLY_GATES = frozenset({
    "sl_bar_overlap",
})

# Suppression gates whose presence makes a non-zero
# expected_but_not_emitted EXPLAINABLE (Category A-E behaviour) and
# therefore MUST NOT trigger a HARD alert. Bulenox news lockout is the
# canonical example — firm-side admin lockout is by design.
#
# #965 review note: firm_floor_config_missing / firm_floor_config_error are
# deliberately EXCLUDED here. Unlike the three snapshot-freshness markers
# (which are the breaker doing its protective job on a healthy seat), a
# config-missing/config-error state on a real NULL-DLL seat is an
# OPERATIONAL MISCONFIGURATION — the seat is fail-closed (blocked, money is
# safe), but demoting it to "explainable" would silence the post-market
# audit's only visibility into that misconfiguration (the seat would just
# look like a routine gate-covered gap forever). Leave it as the louder
# Category I finding so a broken deployment doesn't hide behind this gate.
#
# #2088: stale_tick_suspect is the ARMED #1437 money-path protection. It blocks
# an entry only after the seat's exact NT contract was confirmed frozen while
# IBKR was proven live — a fill there would have been at a stale price. That is
# a protective gate doing its job, not a missed submission.
EXPLAINABLE_GATES = frozenset({
    "news_lockout",
    "daily_loss_limit",
    "stale_tick_suspect",
})

# These legacy markers remain parsable so historical reports stay forensic,
# but under the activation contract they are deprecated discretionary policy
# blocks. They must never make a missing submission explainable or D_RISK_GATE.
DEPRECATED_DISCRETIONARY_POLICY_GATES = frozenset({
    "firm_floor_snapshot_breaker",
    "firm_floor_stale_snapshot",
    "firm_floor_no_snapshot",
    "firm_floor_config_error",
    "firm_floor_config_missing",
    "max_drawdown_circuit_breaker",
    "max_drawdown_real_balance_unloaded",
})

FIRM_FLOOR_LOUD_CONFIG_GATES = frozenset({
    "firm_floor_config_missing",
    "firm_floor_config_error",
})

# #969 — the three historical PROTECTIVE firm-floor reasons
# (snapshot-freshness protection). Their parsed counts and spans remain
# forensic telemetry; under #2022 they do not explain missing submissions or
# demote Category I to D_RISK_GATE. config_missing / config_error are likewise
# excluded from permissible stops. Alphabetically-sorted tuple for deterministic
# iteration in compute_signal_parity → firm_floor_blocks → daily summary / JSONL.
FIRM_FLOOR_PROTECTIVE_GATES = (
    "firm_floor_no_snapshot",
    "firm_floor_snapshot_breaker",
    "firm_floor_stale_snapshot",
)


def _loud_firm_floor_config_gate(gates: dict | None) -> str | None:
    """Pick count-dominant firm-floor config failure attribution.

    Ties follow SUPPRESSION_GATE_ORDER so render output is deterministic.
    """
    gates = gates or {}
    gate_rank = {name: idx for idx, name in enumerate(SUPPRESSION_GATE_ORDER)}
    candidates = [
        (name, int(gates.get(name, 0)))
        for name in SUPPRESSION_GATE_ORDER
        if name in FIRM_FLOOR_LOUD_CONFIG_GATES
        and int(gates.get(name, 0)) > 0
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda kv: (kv[1], -gate_rank.get(kv[0], 999)),
    )[0]


def _loud_firm_floor_config_detail(
    *,
    loud_config_gate: str,
    gates: dict,
    record_top_gate: str | None,
) -> str:
    loud_count = int(gates.get(loud_config_gate, 0))
    return (
        f" Loud firm-floor config failure `{loud_config_gate}` "
        f"was observed count={loud_count}; finding.top_gate "
        f"uses this dominant loud attribution while the record "
        f"top_gate remains `{record_top_gate or 'unknown'}`. "
        "This remains a Category I finding; firm-floor markers are not "
        "permitted entry stops."
    )


def _startup_no_daily_loss_limit_forensic_detail(gates: Mapping[str, int]) -> str:
    """Retain the parsed startup diagnostic without treating it as a stop."""
    count = int(gates.get("startup_no_daily_loss_limit", 0))
    if count <= 0:
        return ""
    return (
        " [FORENSIC STARTUP MARKER] "
        f"startup_no_daily_loss_limit={count}; configuration diagnostic only, "
        "not a permitted entry stop."
    )

# Issue #384 — execution cross-check tolerance for the `expected_but_not_emitted`
# HARD alert. A strategy that EXECUTED approximately its backtest count is NOT a
# real non-emission; the `signals_emitted_today` counter is a broken telemetry
# read (the emission marker is not logged on the path that yields an executed
# fill). The fill IS the ground truth — the strategy demonstrably emitted and
# acted on its signals. We suppress the Category I HARD alert in that case
# rather than page the operator over a counter artifact.
#
# The band mirrors the per-strategy execution classifier's timing-drift
# tolerance (`abs(bt_count - live_count) <= 2` → B_DATA_SOURCE "timing drift",
# and the flat-gate / A_MATCH bands above it). If executions are within this
# many trades of the backtest count, the live engine clearly ran the strategy
# and the only thing reading zero is the emission counter. Only raise Category I
# when the strategy ALSO failed to execute — i.e. BT signals exist but neither
# the emission counter NOR the broker fills account for them.
EXPECTED_NOT_EMITTED_EXEC_DRIFT_TOLERANCE = 2

# Issue #581 — a risk-gate soft-block spans the session when the first and last
# markers are at least this far apart. The max-drawdown unloaded-balance marker
# remains historical forensic telemetry under #2022 and cannot demote Category
# I. The threshold is retained solely to characterize bounded evidence without
# treating a brief startup marker as session coverage.
RISK_GATE_SESSION_COVERAGE_SECONDS = 1800



def _is_data_fresh_for_strategy(strategy_tuple, target_date) -> tuple[str, str]:
    """Return (status, reason). status ∈ {'fresh', 'stale', 'unknown'}.

    Tri-state lets the HARD-alert gate distinguish three operationally
    distinct cases that were previously collapsed into a single False:

      'fresh'   → bars exist and cover the session close. HARD-alert
                  fires on `expected_but_not_emitted > 0`. This is the
                  V4.1.24 silent-suppression signature.
      'stale'   → bars exist but are old. Category G, no HARD alert.
      'unknown' → parquet load failed (corrupt file, fs error, OSError,
                  MemoryError, etc.). NEITHER fresh nor stale — the
                  freshness probe ITSELF is broken. Operator MUST see
                  this in the audit row.

    The previous (False, "data_load_failed:...") return silently gated
    out Category I findings on every strategy whose parquet was
    unreadable. Verifier silent-failure-hunter flagged this as the
    backdoor by which V4.1.24 could re-appear: corrupt-parquet day →
    HARD alert never fires → silent suppression goes undetected.

    Emits an explicit log line on 'unknown' so operators see the
    probe failure even when the JSONL field is read by a downstream
    tool that hasn't been updated for tri-state.
    """
    instr = strategy_tuple[2]
    symbol = instr.split(".")[0]
    try:
        df = load_combined_data(symbol, target_date)
    except (OSError, MemoryError, ValueError) as exc:
        # Corrupt parquet, fs error, memory pressure, etc.
        reason = f"data_load_failed:{type(exc).__name__}:{exc!s}"
        print(
            f"signal_parity_unavailable: strategy_id={strategy_tuple[0]} "
            f"reason={reason}",
            file=sys.stderr,
        )
        return "unknown", reason
    except Exception as exc:  # pragma: no cover — defense for unforeseen
        reason = f"data_load_failed:{type(exc).__name__}:{exc!s}"
        print(
            f"signal_parity_unavailable: strategy_id={strategy_tuple[0]} "
            f"reason={reason}",
            file=sys.stderr,
        )
        return "unknown", reason
    if df is None or df.empty:
        # Empty DF is "no bars loaded" — knowable, not a probe failure.
        # Treat as stale so HARD gate stays closed but the row surfaces
        # the explanation. (Prior behaviour also returned False here.)
        return "stale", "no_bars_loaded"
    freshness_status, freshness_reason = _check_bar_freshness(
        df, target_date, instr
    )
    if freshness_status == "OK":
        return "fresh", "ok"
    return "stale", f"{freshness_status}:{freshness_reason or 'unknown'}"


# #1156 — the signal-comparison F_ verdicts (from classify_divergence) all derive from
# comparing live trades against backtest signals GENERATED FROM THE IBKR DAILY BARS. When
# those bars are stale/prior-session, the backtest emits ~0 signals for today's session, so a
# faithful live trade reads as a phantom / extra / direction bug that isn't real. On 2026-07-20
# this manufactured 70/70 phantom-signature strategies — every one on stale bars, zero on fresh.
# ONLY these three are bar-derived; F_BUG_ACCOUNT_COLLISION / F_BUG_PHANTOM_DB_FILL /
# F_BUG_RACE_FILL_MISS / F_COPY_TRADE_PNL_DIVERGENCE come from non-bar checks and must NOT be
# downgraded on stale IBKR bars.
_STALE_DOWNGRADABLE_F_CATEGORIES = frozenset({
    "F_BUG_PHANTOM_TRADES",
    "F_BUG_EXTRA_TRADES",
    "F_BUG_DIRECTION_MISMATCH",
})

# Forward-Test F6 excludes bench fills from fidelity alarms. Copy parity is
# also a live-fidelity comparison, while NT/DB reconciliation needs
# finding-level routing because an account collision can span mixed cohorts.
_BENCH_NON_ALERTING_F_CATEGORIES = _STALE_DOWNGRADABLE_F_CATEGORIES | {
    "F_COPY_TRADE_PNL_DIVERGENCE",
}


def _canonical_strategy_id(value) -> int:
    """Parse only canonical integer strategy IDs; never truncate numerics."""
    if isinstance(value, bool):
        raise ValueError("boolean strategy id")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ValueError("non-canonical strategy id")


def downgrade_signal_divergence_on_stale_bars(
    cat, explanation, strategy_tuple, target_date, freshness_fn=_is_data_fresh_for_strategy
):
    """#1156: a bar-derived signal-comparison BUG verdict cannot be attested when the
    strategy's IBKR bars are stale — the backtest ran on prior-session data, so the
    divergence is a data artifact, not an executor bug. Downgrade it to
    G_DATA_QUALITY_DEGRADED (honest "can't attest", visible — NOT a silent A_MATCH).

    ONLY fires when (a) cat is one of the three bar-derived F_ verdicts AND (b) the
    authoritative freshness (same probe the signal_parity report uses) is 'stale'. Fresh
    bars are byte-identical: a real phantom on fresh bars still surfaces as F_BUG. 'unknown'
    (unreadable parquet) is deliberately NOT downgraded — operators must still see it.
    Returns (cat, explanation)."""
    if cat not in _STALE_DOWNGRADABLE_F_CATEGORIES:
        return cat, explanation
    status, reason = freshness_fn(strategy_tuple, target_date)
    if status == "stale":
        return "G_DATA_QUALITY_DEGRADED", f"[BARS STALE] {cat}: {explanation}; {reason}"
    return cat, explanation


def downgrade_signal_divergence_on_live_bar_degradation(
    cat, explanation, source_metadata: Mapping[str, object] | None
):
    """Fail closed when exact live-bar provenance is explicitly degraded.

    A daily/cache frame can remain usable enough to run the counterfactual while
    the exact bars observed by the executor are unavailable, unattested, or in
    conflict. In that state a bar-derived live-vs-backtest mismatch is not a
    proven execution bug: the audit cannot establish that both sides evaluated
    the same immutable input. Keep the row visible as data-quality degradation
    and let the existing ``AUDIT_LIVE_BAR_DEGRADED`` marker make the run PARTIAL.

    Non-bar findings (copy parity, DB/NT reconciliation, account collision) are
    intentionally untouched because exact live bars are not their evidence.
    """
    if cat not in _STALE_DOWNGRADABLE_F_CATEGORIES:
        return cat, explanation
    if not (
        isinstance(source_metadata, Mapping)
        and source_metadata.get("live_bar_source_degraded") is True
    ):
        return cat, explanation

    reason = _sanitize_line_text(
        source_metadata.get("live_bar_source_error")
        or "exact live-bar provenance unavailable or unattested"
    )
    return (
        "G_DATA_QUALITY_DEGRADED",
        f"[LIVE BAR SOURCE DEGRADED] {cat}: {explanation}; {reason}",
    )


def bt_entries_suppressed_by_open_live_window(pre_entries, post_entries, live_trades) -> int:
    """#2204 — count BT entries the max_positions model dropped on an OPEN live window.

    ``apply_position_window_to_bt_entries`` treats a live position with
    ``closed_at`` None (still open / unreconciled at audit time) as held through
    session end. That window is not proven: the exit may simply be unrecorded
    (e.g. an NT outage). Returns how many suppressed BT entries fall strictly
    after the open of such a position; 0 means the suppression rests only on
    closed, bounded windows (or nothing was suppressed).
    """
    if not pre_entries or not live_trades:
        return 0
    kept_ids = {id(e) for e in (post_entries or [])}
    suppressed = [e for e in pre_entries if id(e) not in kept_ids]
    if not suppressed:
        return 0
    open_starts = []
    for lt in live_trades:
        if lt.get("closed_at") is not None:
            continue
        try:
            open_starts.append(_ts_naive(lt["opened_at"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not open_starts:
        return 0
    count = 0
    for e in suppressed:
        try:
            et = _ts_naive(e["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if any(et > o for o in open_starts):
            count += 1
    return count


def downgrade_phantom_on_unattestable_evidence(
    cat,
    explanation,
    strategy_tuple,
    target_date,
    open_window_suppressed: int = 0,
    freshness_fn=_is_data_fresh_for_strategy,
    live_attested_fallback: bool = False,
):
    """#2204 — F_BUG_PHANTOM_TRADES cannot be attested when either:

    (a) the strategy's signal-parity freshness (the SAME probe
        ``compute_signal_parity`` reports as ``data_freshness``) is ``stale`` —
        EXCEPT when the BT ran on an attested exact live-bar fallback
        (#1661/#1671): that stale verdict describes the absent daily parquet,
        not the bars the BT used, so a phantom on fresh attested bars stays
        F_BUG (same exemption the #1156 downgrade honours); or
    (b) the max_positions model suppressed BT entries inside a live-held window
        whose position is still open/unreconciled at audit time.

    Downgrades to the existing ``G_DATA_QUALITY_DEGRADED`` (NEEDS_REVIEW,
    visible). Only F_BUG_PHANTOM_TRADES is touched; fresh data with closed
    positions stays F_BUG. 'unknown' freshness is NOT a downgrade trigger.
    """
    if cat != "F_BUG_PHANTOM_TRADES":
        return cat, explanation
    reasons = []
    if open_window_suppressed and int(open_window_suppressed) > 0:
        n = int(open_window_suppressed)
        reasons.append(
            f"[OPEN POSITION WINDOW] {n} BT entr{'y' if n == 1 else 'ies'} suppressed "
            "inside a live-held window whose position is still open/unreconciled at audit time"
        )
    status, reason = (
        ("attested", None) if live_attested_fallback
        else freshness_fn(strategy_tuple, target_date)
    )
    if status == "stale":
        reasons.append(f"[PARITY BARS STALE] signal-parity data_freshness=stale ({reason})")
    if not reasons:
        return cat, explanation
    return (
        "G_DATA_QUALITY_DEGRADED",
        f"{' '.join(reasons)} {cat}: {explanation}",
    )


def has_live_attested_fallback(source_metadata: Mapping[str, object] | None) -> bool:
    """Return whether source metadata proves the selected live-bar fallback.

    Only the literal boolean ``True`` is an attestation. Missing, empty, false,
    or malformed metadata must retain legacy stale/missing-daily safeguards.
    """
    return (
        isinstance(source_metadata, Mapping)
        and source_metadata.get("live_attested_fallback") is True
    )


def extract_bench_fidelity_observations(
    categories: MutableMapping[str, list[dict]], bench_strategy_ids: set[int]
) -> list[dict]:
    """Remove bench-only Category-F rows from the fidelity-alarm cohort.

    Forward-test bench seats are paper-trade observations. Policy requires
    tracking their fills separately, but they must never contribute to the
    Category-F count, HARD verdict, evidence-filing lane, or GitHub issue
    creation. Preserve each removed row with its original category so the
    report can render a distinct non-alerting bench section.

    Category I already excludes bench rows in ``render_signal_parity``. This
    helper closes the equivalent gap in the older Category-F classifier.
    """
    if not bench_strategy_ids:
        return []

    observations: list[dict] = []
    for category, rows in list((categories or {}).items()):
        if category not in _BENCH_NON_ALERTING_F_CATEGORIES:
            continue
        retained = []
        for row in rows or []:
            try:
                strategy_id = _canonical_strategy_id(row.get("id"))
            except (AttributeError, TypeError, ValueError):
                retained.append(row)
                continue
            if strategy_id not in bench_strategy_ids:
                retained.append(row)
                continue
            observation = dict(row)
            observation["original_category"] = category
            observations.append(observation)
        categories[category] = retained
    return observations


def extract_inactive_finding_observations(
    categories: MutableMapping[str, list[dict]],
    bench_strategy_ids: set[int],
    disabled_all_session_ids: set[int],
) -> tuple[list[dict], list[dict]]:
    """#2103 — remove bench and disabled-all-session rows from FINDING_CATS.

    The classifier can assign I_SUPPRESSION_DIVERGENCE to bench seats and to
    seats that were disabled for the whole session (BT > live with no stop).
    Neither is an execution-fidelity finding, so neither may count toward
    AUDIT_CAT_F_COUNT or issue filing. Rows are preserved with their original
    category as (bench_observations, disabled_observations); a seat that is
    both bench and disabled is reported as bench.
    """
    bench_ids = set(bench_strategy_ids or ())
    disabled_ids = set(disabled_all_session_ids or ())
    bench_obs: list[dict] = []
    disabled_obs: list[dict] = []
    if not bench_ids and not disabled_ids:
        return bench_obs, disabled_obs
    for category, rows in list((categories or {}).items()):
        if category not in FINDING_CATS:
            continue
        retained = []
        for row in rows or []:
            try:
                strategy_id = _canonical_strategy_id(row.get("id"))
            except (AttributeError, TypeError, ValueError):
                retained.append(row)
                continue
            if strategy_id in bench_ids:
                target = bench_obs
            elif strategy_id in disabled_ids:
                target = disabled_obs
            else:
                retained.append(row)
                continue
            observation = dict(row)
            observation["original_category"] = category
            target.append(observation)
        categories[category] = retained
    return bench_obs, disabled_obs


def format_cat_f_count_lines(
    findings_count: int, bench_observations, disabled_observations,
) -> list[str]:
    """Machine-readable Category F/I count lines (#1155, #2103).

    ``AUDIT_CAT_F_COUNT`` stays the only verdict-bearing line, in its exact
    ``^AUDIT_CAT_F_COUNT=[0-9]+$`` shape. Bench and disabled-all-session
    counts are informational and counted as distinct strategies.
    """
    def _distinct(observations):
        return len({
            row.get("id") for row in observations or []
            if row.get("original_category") in FINDING_CATS
        })

    return [
        f"AUDIT_CAT_F_COUNT={int(findings_count)}",
        f"AUDIT_CAT_F_BENCH_COUNT={_distinct(bench_observations)}",
        f"AUDIT_CAT_F_DISABLED_COUNT={_distinct(disabled_observations)}",
    ]


def partition_bench_nt_findings(
    nt_findings: list[dict], bench_strategy_ids: set[int]
) -> tuple[list[dict], list[dict]]:
    """Split bench-only NT/DB findings out of the alerting cohort.

    F6 keeps bench fills observable without paging or filing Category F. A
    collision that includes any non-bench (or unresolved/malformed) strategy
    remains alerting; only findings whose complete resolved strategy set is
    bench-only become report-only observations. Non-F/degraded findings are
    untouched so malformed or unavailable reconciliation stays loud.
    """
    if not bench_strategy_ids:
        return list(nt_findings or []), []

    routed_kinds = {
        "F_BUG_PHANTOM_DB_FILL",
        "F_BUG_RACE_FILL_MISS",
        "F_BUG_ACCOUNT_COLLISION",
    }
    alerting: list[dict] = []
    observations: list[dict] = []
    for finding in nt_findings or []:
        if not isinstance(finding, Mapping) or finding.get("kind") not in routed_kinds:
            alerting.append(finding)
            continue
        raw_ids = finding.get("strategy_ids") or [finding.get("strategy_id")]
        try:
            if not raw_ids:
                raise ValueError("missing strategy id")
            strategy_ids = {_canonical_strategy_id(value) for value in raw_ids}
            if not strategy_ids:
                raise ValueError("unresolved strategy id")
        except (TypeError, ValueError):
            alerting.append(finding)
            continue
        if strategy_ids.issubset(bench_strategy_ids):
            observations.append(dict(finding))
        else:
            alerting.append(finding)
    return alerting, observations


def filter_alerting_copy_trade_findings(
    copy_trade_records: list[dict], bench_strategy_ids: set[int]
) -> list[dict]:
    """Return Category-F copy findings for non-bench/unresolved seats only."""
    report_records, _observations = partition_bench_copy_trade_records(
        copy_trade_records, bench_strategy_ids
    )
    return [
        record for record in report_records
        if isinstance(record, Mapping)
        and record.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE"
    ]


def partition_bench_copy_trade_records(
    copy_trade_records: list[dict], bench_strategy_ids: set[int]
) -> tuple[list[dict], list[dict]]:
    """Route bench Category-F copy gaps to a non-alerting report lane."""
    report_records: list[dict] = []
    observations: list[dict] = []
    for record in copy_trade_records or []:
        if not isinstance(record, Mapping) or (
            record.get("kind") != "F_COPY_TRADE_PNL_DIVERGENCE"
        ):
            report_records.append(record)
            continue
        raw_strategy_id = record.get("live_strategy_id")
        # Malformed/unresolved identity stays alerting; only positive bench
        # identity may remove a fidelity finding from the page/file cohort.
        try:
            is_bench = _canonical_strategy_id(raw_strategy_id) in bench_strategy_ids
        except ValueError:
            is_bench = False
        if is_bench:
            observations.append(dict(record))
        else:
            report_records.append(record)
    return report_records, observations


def collect_live_bar_source_degradation(categories: Mapping[str, list[dict]]) -> list[dict]:
    """Collect no-daily live-bar degradation independently of final category.

    A strategy can carry a source failure and a stronger/different terminal
    execution-outcome classification at the same time.  Search every final
    category so the latter cannot erase the former from the audit verdict.
    """
    degraded = []
    for items in (categories or {}).values():
        for item in items or []:
            if item.get("live_bar_source_degraded") is True:
                degraded.append(item)
    return degraded


def _daily_bar_present_for_strategy(strategy_tuple, target_date) -> tuple[bool, str]:
    """#1155: does the day-of daily-bar parquet exist for this strategy's instrument?

    The --run-backtests counterfactual generates today's-session signals from the IBKR daily-bar
    export (data/daily_bars/{YYYYMMDD}_{symbol}.parquet — same path load_combined_data() reads).
    When that file is absent at run time (not yet landed / never exported), the backtest emits 0
    signals for the session, so a faithful live trade reads as a phantom/extra/direction bug that
    isn't real. This is DISTINCT from bar STALENESS (#1156): when the daily bar is missing,
    load_combined_data() falls back to the stitched cache, and if that cache is intraday-fresh the
    freshness probe returns 'fresh' -> the #1156 stale-downgrade never fires, yet the backtest
    (which needs the daily bar) still got BT=0. Returns (present, reason)."""
    symbol = strategy_tuple[2].split(".")[0]
    _, daily_path = _audit_parquet_paths(symbol, target_date)
    if os.path.exists(daily_path):
        return True, "ok"
    return False, f"no daily-bar export for {symbol} on {target_date.strftime('%Y%m%d')}"


def downgrade_signal_divergence_on_missing_daily_bar(
    cat, explanation, strategy_tuple, target_date, presence_fn=_daily_bar_present_for_strategy
):
    """#1155: a bar-derived signal-comparison BUG verdict cannot be attested when the strategy's
    day-of daily bar is MISSING — the --run-backtests counterfactual ran with no bars for the
    instrument's session (synthetic BT=0), so the divergence is a data-availability artifact, not
    an executor bug. Downgrade it to G_DATA_QUALITY_DEGRADED (honest "can't attest", visible — NOT
    a silent A_MATCH).

    ONLY fires when (a) cat is one of the three bar-derived F_ verdicts (same set #1156 downgrades —
    the non-bar F_COPY_TRADE_PNL_DIVERGENCE / F_BUG_ACCOUNT_COLLISION / F_BUG_PHANTOM_DB_FILL /
    F_BUG_RACE_FILL_MISS come from non-bar checks and are untouched) AND (b) the day-of daily-bar
    parquet is absent. Present bars are byte-identical: a real phantom with the daily bar present
    still surfaces as F_BUG. Complements #1156 — which catches STALE (present-but-old) bars; this
    catches MISSING bars, the hole where the cache fallback reads 'fresh'. On 2026-07-20 this
    signature manufactured 70 phantoms on ES/NQ/SI/YM (daily bars landed ~36m after the batch);
    2026-07-21 recurred on GC/SI/YM. Returns (cat, explanation)."""
    if cat not in _STALE_DOWNGRADABLE_F_CATEGORIES:
        return cat, explanation
    present, reason = presence_fn(strategy_tuple, target_date)
    if not present:
        return "G_DATA_QUALITY_DEGRADED", f"[DAILY BAR MISSING] {cat}: {explanation}; {reason}"
    return cat, explanation


def _raw_actionable_signal_index(strategy_type_id, instrument_id, params, target_date):
    """#1170: recompute a strategy's RAW (pre-session-filter) actionable signal timestamps for
    target_date, so the near-open phantom discriminator can tell a data-source timing divergence
    from a genuine phantom. Returns a tz-naive pd.DatetimeIndex of bars carrying entry_long OR
    entry_short, or None when it cannot be computed safely (MTF strategy, missing data, resample
    too short, or any error) — None makes the caller fail LOUD (keep F_BUG). Mirrors
    generate_signals_for_strategy's single-timeframe data prep (RESAMPLE_AGG / TF_OFFSET)."""
    try:
        from src.strategies import get_strategy

        symbol = instrument_id.split(".")[0]
        strategy = get_strategy(strategy_type_id)
        p = params.copy()
        p.pop("contract_size", None)
        base_tf = p.get("base_timeframe", "1m")
        # MTF strategies resample multiple frames — out of scope for this discriminator; fail loud.
        if hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1:
            return None
        df_1m = load_combined_data(symbol, target_date)
        if df_1m.empty:
            return None
        if base_tf != "1m":
            offset = TF_OFFSET.get(base_tf)
            if not offset:
                return None
            data = df_1m.resample(offset).agg(RESAMPLE_AGG).dropna()
            if len(data) < 50:
                return None
        else:
            data = df_1m
        signals = strategy.generate_signals(data, p)
        if "entry_long" not in signals.columns and "entry_short" not in signals.columns:
            return None
        false_series = pd.Series(False, index=signals.index)
        el = signals["entry_long"].fillna(False).astype(bool) if "entry_long" in signals.columns else false_series
        es = signals["entry_short"].fillna(False).astype(bool) if "entry_short" in signals.columns else false_series
        mask = el | es
        return pd.DatetimeIndex([_ts_naive(t) for t in signals.index[mask]])
    except Exception:
        return None


def load_entry_signal_chains(db, strategy_id: int, position_ids) -> dict:
    """Read-only (#2180): ``{position_id: chain}`` for one strategy's positions.

    Same durable path as ``load_execution_drift_trades``: entry fills linked by
    ``nt_executions.matched_position_id`` -> ``matched_order_id`` -> ``live_orders``
    (this strategy only) -> ``decision_fingerprint`` -> this strategy's
    ``live_signal_decisions`` receipts, resolved by ``fill_drift.resolve_entry_chain``
    (which reports unresolved/ambiguous rather than guessing).
    """
    sid = int(strategy_id)
    pids = sorted({int(p) for p in position_ids if p is not None})
    if not pids:
        return {}
    pos_rows = db.execute(text("""
        SELECT id, quantity FROM live_positions
        WHERE id IN :pids AND live_strategy_id = :sid
    """).bindparams(bindparam("pids", expanding=True)), {"pids": pids, "sid": sid}).fetchall()
    quantity_by_pid = {int(r[0]): r[1] for r in pos_rows}
    fills_by_pid: dict[int, list[dict]] = defaultdict(list)
    if quantity_by_pid:
        for r in db.execute(text("""
            SELECT matched_position_id, side, matched_order_id
            FROM nt_executions
            WHERE matched_position_id IN :pids AND COALESCE(classification, '') <> 'mirror'
            ORDER BY nt_time, id
        """).bindparams(bindparam("pids", expanding=True)),
                {"pids": sorted(quantity_by_pid)}).fetchall():
            fills_by_pid[int(r[0])].append({"side": r[1], "matched_order_id": r[2]})
    order_ids = sorted({
        int(f["matched_order_id"]) for fills in fills_by_pid.values() for f in fills
        if f.get("matched_order_id") not in (None, "")
    })
    orders_by_id: dict[int, dict] = {}
    if order_ids:
        for r in db.execute(text("""
            SELECT id, created_at, decision_fingerprint FROM live_orders
            WHERE id IN :oids AND live_strategy_id = :sid
        """).bindparams(bindparam("oids", expanding=True)),
                {"oids": order_ids, "sid": sid}).fetchall():
            orders_by_id[int(r[0])] = {
                "id": int(r[0]), "created_at": r[1],
                "decision_fingerprint": str(r[2]).strip() if r[2] else None,
            }
    fingerprints = sorted({o["decision_fingerprint"] for o in orders_by_id.values()
                           if o["decision_fingerprint"]})
    decisions: dict[str, list[dict]] = defaultdict(list)
    if fingerprints:
        for r in db.execute(text("""
            SELECT decision_fingerprint, candidate_time, action FROM live_signal_decisions
            WHERE decision_fingerprint IN :fps AND live_strategy_id = :sid
            ORDER BY id
        """).bindparams(bindparam("fps", expanding=True)),
                {"fps": fingerprints, "sid": sid}).fetchall():
            decisions[str(r[0]).strip()].append({"candidate_time": r[1], "action": r[2]})
    chains = {}
    for pid in pids:
        if pid not in quantity_by_pid:
            chains[pid] = {"status": "unresolved", "reason": "position not found for strategy"}
            continue
        entry_fills, _exit = _split_legs_by_side(fills_by_pid.get(pid, []), quantity_by_pid[pid])
        chains[pid] = fill_drift.resolve_entry_chain(entry_fills, orders_by_id, decisions)
    return chains


def _entry_signal_chains_readonly(strategy_id: int, position_ids):
    """Open a short-lived session for ``load_entry_signal_chains``; None on any failure."""
    db = SyncSessionLocal()
    try:
        return load_entry_signal_chains(db, strategy_id, position_ids)
    except Exception:  # noqa: BLE001 — caller fails loud (keeps F_BUG)
        return None
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def _strategy_is_multi_timeframe(strategy_type_id):
    """True/False like generate_signals_for_strategy's ``is_mtf``; None when unresolvable."""
    try:
        from src.strategies import get_strategy

        strategy = get_strategy(strategy_type_id)
    except Exception:  # noqa: BLE001 — unknown → callers fail loud
        return None
    return bool(hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1)


def reclassify_nearopen_datasource_phantom(
    cat, explanation, live_trades, strategy_tuple, target_date, base_tf, raw_signal_fetcher,
    *, live_entry_chain_resolver=None, multi_timeframe=None,
):
    """#1170: reclassify a near-open F_BUG_PHANTOM_TRADES to B_DATA_SOURCE when the backtest's
    RAW (pre-session-filter) signals carried an actionable entry within ±1 base_tf bucket of the
    live entry. Returns (cat, explanation).

    Mechanism (reproduced 2026-07-21, strat 431 bb_squeeze MYM 5m): live runs on IBKR bars, the
    audit backtest on the NT stitched cache. Near the open the two bar sources disagree by one
    bucket, so the bb_squeeze release fires one bar apart — the backtest's raw entry_long landed
    at 13:20 UTC (09:20 ET, correctly filtered as pre-open / non-entryable) while live entered
    the 13:25 bucket (13:30:21, real +$50 fill). That is a DATA-SOURCE / timing divergence
    (B_DATA_SOURCE, the same category used for contract-roll divergence), NOT a from-nothing
    executor phantom. Same class as #823 (strat 227 MGC 15m, 2026-07-01).

    This is POSITIVE evidence — the strategy demonstrably wanted to enter at the open in the
    backtest — replacing the timing-only heuristic a prior revision used (Cato REQUEST_CHANGES,
    PR #1172): a genuine phantom has NO raw backtest signal near the entry and stays F_BUG.

    NARROW + LOUD — fires ONLY when (a) cat is F_BUG_PHANTOM_TRADES, (b) >=1 live trade, (c) NO
    entry is entry_suspect, (d) EVERY live entry opened within the first base_tf bucket of the
    session, AND (e) EVERY such entry has a raw backtest actionable signal within ±1 base_tf
    bucket of its signal bar. Any unmet gate keeps F_BUG. `raw_signal_fetcher` is a 0-arg
    callable returning a DatetimeIndex (or None → keep F_BUG); it is invoked ONLY after the cheap
    gates (a)-(d) pass, so the signal recompute is paid only for genuine near-open candidates.

    #2180 (Sol r2/r3) — (f) LIVE's own signal bar must be entryable. The phase-shift premise
    is that live entered its OWN in-session bucket (13:25 5m, entry probe 13:31) while the
    audit's raw signal sits one bucket earlier and pre-open. Since #2180 the executor refuses a
    signal whose backtest entry bar is outside the session; a live entry on such a bar (13:20,
    the session-open catch-up coming back) is an executor bug and a nearby raw signal must NOT
    excuse it. Live's signal bar is read ONLY through durable linkage, never by time proximity:
    trade ``position_id`` -> ``nt_executions.matched_position_id`` entry fills ->
    ``matched_order_id`` -> ``live_orders.decision_fingerprint`` -> the strategy's
    ``live_signal_decisions`` receipt (``candidate_time`` = the executor's emitted
    ``_bar_time``), resolved by ``execution_fill_drift.resolve_entry_chain``.
    ``live_entry_chain_resolver(position_ids)`` returns ``{position_id: chain}`` (or None) and is
    invoked only after the cheap gates. The receipt's action must match the trade and its bar
    must pass the shared ``_signal_is_live_entryable`` predicate (``multi_timeframe`` selects
    the scan offset). No position id, no resolver/chain, an unresolved or ambiguous chain
    (missing fill/order link, NULL fingerprint, no receipt, several fingerprints), unknown
    ``multi_timeframe``, an action mismatch, or a non-entryable live bar keeps F_BUG (fail
    loud). The RAW audit signal is still allowed to be non-entryable — that is the phase shift.
    """
    if cat != "F_BUG_PHANTOM_TRADES" or not live_trades:
        return cat, explanation
    if any(bool(lt.get("entry_suspect", False)) for lt in live_trades):
        return cat, explanation
    from src.live.session import get_session_config  # lazy import (parity with generate_signals_for_strategy)

    session = get_session_config(
        strategy_tuple[8] if len(strategy_tuple) > 8 else None,
        strategy_tuple[9] if len(strategy_tuple) > 9 else None,
        strategy_tuple[10] if len(strategy_tuple) > 10 else None,
        # #2180 (Sol r4): instrument-aware like the executor (grain gates), so the
        # live-signal-bar entryability check below matches what live enforces.
        instrument=strategy_tuple[2] if len(strategy_tuple) > 2 else None,
    )
    try:
        session_start_dt, _ = _session_bounds_utc(target_date, session)
    except ValueError:
        # Grain windows spanning closures are unauditable here → keep F_BUG (fail loud).
        return cat, explanation
    session_start_dt = _ts_naive(session_start_dt)
    bucket = pd.Timedelta(minutes=TF_MINUTES.get(base_tf, 1))
    boundary_end = session_start_dt + bucket
    entries_ts = [_ts_naive(lt["opened_at"]) for lt in live_trades]
    if not all(session_start_dt <= ts < boundary_end for ts in entries_ts):
        return cat, explanation  # not a first-bucket near-open phantom

    # (f) #2180: live's own signal bar, via durable order->receipt linkage, must be entryable.
    position_ids = [lt.get("position_id") for lt in live_trades]
    if multi_timeframe is None or live_entry_chain_resolver is None or any(
        pid is None for pid in position_ids
    ):
        return cat, explanation  # live signal bar unprovable -> keep F_BUG (fail loud)
    try:
        chains = live_entry_chain_resolver(position_ids)
    except Exception:  # noqa: BLE001 — an unreadable chain is not evidence
        chains = None
    if not chains:
        return cat, explanation
    for trade, pid in zip(live_trades, position_ids):
        chain = chains.get(pid) or {}
        if chain.get("status") != "resolved" or chain.get("candidate_time") is None:
            return cat, explanation  # unresolved / ambiguous linkage -> F_BUG
        action = trade.get("action")
        if action and chain.get("action") != action:
            return cat, explanation
        if not _signal_is_live_entryable(
            _ts_naive(chain["candidate_time"]), session, base_tf,
            multi_timeframe=bool(multi_timeframe),
        ):
            return cat, explanation  # live entered a non-entryable bar -> F_BUG

    raw_idx = raw_signal_fetcher()
    if raw_idx is None or len(raw_idx) == 0:
        return cat, explanation  # cannot confirm the divergence → keep F_BUG (fail loud)

    # A signal_close entry filled at ~T sits on the bar that CLOSED at its bucket edge, so the
    # signal bar's label = floor(T, base_tf) − base_tf. Require a raw backtest actionable signal
    # within ±1 bucket of that label for EVERY near-open entry.
    bucket_freq = f"{TF_MINUTES.get(base_tf, 1)}min"

    def _has_nearby_raw(entry_ts):
        signal_bar_label = entry_ts.floor(bucket_freq) - bucket
        return any(abs(rt - signal_bar_label) <= bucket for rt in raw_idx)

    if all(_has_nearby_raw(ts) for ts in entries_ts):
        return (
            "B_DATA_SOURCE",
            f"[NEAR-OPEN DATA-SOURCE PHASE #1170] {cat}: {explanation} — backtest raw signal "
            "within 1 bar of the live entry but filtered pre-open (live IBKR vs audit NT-cache "
            "bar phase shift at the open); reclassified from phantom",
        )
    return cat, explanation


def compute_signal_parity(
    strats,
    pos_map,
    log_info,
    bench_strategy_ids: set,
    target_date,
    run_backtests: bool,
    bt_entry_counts: dict | None = None,
    bt_entry_map: dict | None = None,
    source_degradation_by_strategy: dict[int, str] | None = None,
    halt_interval_evidence_by_strategy: dict[int, dict] | None = None,
    disabled_all_session_ids: set | None = None,
    entry_ineligible_gates: Mapping[int, str] | None = None,
) -> list[dict]:
    """Per-strategy signal-emission parity (issue #312).

    Returns one record per enabled live_strategy with:
      - strategy_id
      - is_bench (excluded from HARD alerts / Category I)
      - signals_emitted_today      (journalctl `signal_emit:` count)
      - signals_executed_today     (count of live_positions opened today)
      - backtest_signals_today     (count of bt_entries when --run-backtests,
                                    otherwise None)
      - matched                    (= signals_executed_today)
      - emitted_but_not_executed   (max(emitted - executed, 0))
      - expected_but_not_emitted   (max(backtest - emitted, 0) when bt known)
      - suppression_gates_fired    ({"gate_name": count, ...})
      - top_gate                   (name of the leading gate, or None)
      - data_fresh                 (bool — Category G suppressor for HARD)
      - data_fresh_reason
      - explainable                (True iff every suppressed signal maps
                                    to an EXPLAINABLE_GATES marker hit)
      - risk_gate_softblock        (#581 — {reason, count, persistent,
                                    span_secs, session_covering}; forensic
                                    telemetry, never a #2022 stop)
      - entry_ineligible           (#2203 — enabled seat the executor never
                                    loads; top_gate = ``entry_ineligible:<codes>``,
                                    an explained miss that never reaches
                                    Category I / HARD)

    Loud-on-empty: every numeric field is an `int`, never `None` masked to
    0; consumers can rely on `>= 1` semantics without `${VAR:-0}` fallback
    (gotcha #81). When a count is genuinely unknown (no --run-backtests),
    the value is Python `None`, not 0 — so a downstream `if bt is None`
    check never collides with a real zero.
    """
    emit_counts = log_info.get("signal_emit_by_strategy", {}) if log_info else {}
    gate_counts = log_info.get("suppression_gates_by_strategy", {}) if log_info else {}
    bt_counts = bt_entry_counts or {}
    # Issue #581 — per-strategy risk-gate soft-block evidence (see
    # parse_executor_logs). It remains forensic telemetry; #2022 does not
    # permit the historical max-drawdown marker to demote Category I.
    sb_counts = log_info.get("risk_gate_softblock_by_strategy", {}) if log_info else {}
    sb_persistent = (
        log_info.get("risk_gate_softblock_persistent_strategy_ids", set())
        if log_info else set()
    )
    sb_spans = log_info.get("risk_gate_softblock_span_by_strategy", {}) if log_info else {}
    # Issue #586 item 1 — per-strategy count of actionable signals the executor
    # discarded as late-completing buckets (see parse_executor_logs). These are
    # an EXPECTED-MISS class: the backtester would have taken the trade, but the
    # live executor intentionally refused to chase an hour-old breakout at reopen
    # prices. They are subtracted from expected_but_not_emitted so they don't
    # surface as phantom Category I divergences.
    late_skip_counts = log_info.get("late_bucket_skip_by_strategy", {}) if log_info else {}
    # Issue #837 — per-strategy count of actionable signals the executor rejected
    # as chased/stale entries (price ran past the bracket-scaled tolerance since
    # the signal bar closed). Same EXPECTED-MISS class as late_bucket_skip: the
    # backtester would have taken the trade at opens[i+1], the live executor
    # intentionally refused the adverse-selection fill. Subtracted from
    # expected_but_not_emitted so it doesn't surface as a phantom divergence.
    stale_move_reject_counts = (
        log_info.get("stale_signal_move_reject_by_strategy", {}) if log_info else {}
    )
    rejection_counts = log_info.get("order_rejected_by_strategy", {}) if log_info else {}
    rejection_reasons = log_info.get("order_rejected_reasons_by_strategy", {}) if log_info else {}
    # Retired discretionary vetoes are scoped to this audit's MT day by the
    # parser/hydrator. Preserve their reason/count as forensic display context,
    # but do not feed either gap arithmetic or explainability.
    deprecated_policy_blocks = (
        log_info.get("deprecated_policy_blocks_by_strategy", {}) if log_info else {}
    )
    # #1503 — per-strategy #1379 UNKNOWN-outcome orders and the ct_fill_discarded
    # events that resolved them. Paired (not counted) below.
    unknown_outcome_events = (
        log_info.get("order_outcome_unknown_events_by_strategy", {}) if log_info else {}
    )
    ct_discard_events = (
        log_info.get("ct_fill_discarded_events_by_strategy", {}) if log_info else {}
    )
    # #969 — (sid, reason) firm-floor first/last timestamps captured at
    # parse time. A protective reason's span clearing the 1800s session
    # coverage threshold is chronic forensic telemetry for the summary and
    # JSONL; #2022 keeps the associated missing submission in Category I.
    ff_span_map = (
        log_info.get("firm_floor_span_by_strategy_reason", {}) if log_info else {}
    )

    records: list[dict] = []
    for s in strats:
        sid = int(s[0])
        is_bench = sid in bench_strategy_ids
        # #2103 — seats disabled for the whole session stay visible but never
        # raise Category I / HARD (see render_signal_parity).
        disabled_all_session = sid in (disabled_all_session_ids or set())

        emitted = int(emit_counts.get(sid, 0))
        executed = len(pos_map.get(sid, []))
        backtest = bt_counts.get(sid) if run_backtests else None
        late_bucket_skips = int(late_skip_counts.get(sid, 0))
        stale_move_rejects = int(stale_move_reject_counts.get(sid, 0))
        broker_rejections = int(rejection_counts.get(sid, 0))
        broker_rejection_reasons = list(rejection_reasons.get(sid, []) or [])
        historical_policy_vetoes = _historical_policy_veto_counts(
            deprecated_policy_blocks.get(sid, {})
        )
        # #1503 — orders whose webhook outcome was UNKNOWN (#1379) AND whose
        # reconciliation ladder then PROVED no broker fill exists.
        unknown_outcome_evs = list(unknown_outcome_events.get(sid, []) or [])
        order_outcome_unknown = len(unknown_outcome_evs)
        order_outcome_unknown_discarded = _pair_unknown_outcome_discards(
            unknown_outcome_evs, ct_discard_events.get(sid, []) or []
        )
        order_outcome_unknown_reasons = list(
            dict.fromkeys(reason for _, reason in unknown_outcome_evs)
        )

        # max(...,0) defends against the rare case where a position was
        # opened from a stale signal carried across an executor restart
        # (V4.1.41 watermark backfill scope). Reporting a negative
        # `emitted_but_not_executed` is meaningless — clamp at zero and
        # let the explanation field carry the nuance.
        emitted_but_not_executed = max(emitted - executed, 0)
        # #586 item 1: the raw backtest-vs-emitted gap, BEFORE the expected-miss
        # subtraction, kept for observability so the EXPECTED-MISS reduction is
        # auditable (raw - late_bucket_skips = reported expected_but_not_emitted).
        expected_but_not_emitted_raw = (
            max(backtest - emitted, 0) if isinstance(backtest, int) else 0
        )
        # Subtract late-bucket skips AND #837 stale-signal move-rejects (clamped
        # ≥ 0) — both are would-be-but-never-emitted trades explained by an
        # intentional executor fail-safe (late-bucket discard / adverse-selection
        # reject), not a fidelity divergence.
        expected_after_marker_evidence = max(
            expected_but_not_emitted_raw - late_bucket_skips - stale_move_rejects, 0
        )
        # #1481 — position-cap EXPECTED-MISS. A `max_positions=1` seat cannot
        # enter while it already holds a position, but the signal-only backtest
        # counterfactual has no such cap, so those signals arrive here as
        # `expected_but_not_emitted` with NO suppression gate (`top_gate=None`)
        # and the #982 filing rule auto-files them as Category I. Subtract them
        # — but only from what the marker-backed subtractions above left. The
        # clamp keeps the arithmetic auditable (raw - late - stale - poscap =
        # reported) and stops an over-attribution from swallowing an unrelated,
        # genuinely-unexplained gap. Never silent: render_signal_parity prints a
        # mandatory `#1481 position-cap EXPECTED-MISS` attribution line, and the
        # observed-vs-applied counts land in the JSONL sidecar.
        position_cap_declines = _count_position_cap_declines(
            (bt_entry_map or {}).get(sid),
            pos_map.get(sid, []),
            _base_timeframe_of_strategy(s),
            s[12] if len(s) > 12 else None,
        )
        position_cap_applied = min(position_cap_declines, expected_after_marker_evidence)
        expected_but_not_emitted = expected_after_marker_evidence - position_cap_applied

        # #2004 — pre-emission safety gates are not downstream suppression
        # markers. Credit only exact backtest bars with a same-seat gate marker
        # shortly after their actionable close, and only when every emitted
        # signal's bar identity parsed successfully. Existing EXPECTED-MISS
        # deductions may overlap this evidence; leave those mixed cases loud
        # rather than double-subtracting an unrelated unexplained miss.
        emitted_bar_events = (
            log_info.get("signal_emit_bar_events_by_strategy", {}).get(sid, set())
            if log_info else set()
        )
        entry_gate_markers = (
            log_info.get("entry_gate_block_markers_by_strategy", {}).get(sid, [])
            if log_info else []
        )
        entry_gate_marker_receipts = (
            log_info.get("entry_gate_marker_receipts_by_strategy", {}).get(sid, [])
            if log_info else []
        )
        emitted_identity_complete = _validated_emitted_bar_labels(
            emitted_bar_events
        )[1]
        entry_gate_applied = Counter()
        halt_observation = (halt_interval_evidence_by_strategy or {}).get(sid) or {
            "intervals": [], "observed_as_of": None, "observed": None,
            "withholding_reason": None,
        }
        entry_gate_receipts = _entry_gate_bar_attributions(
            (bt_entry_map or {}).get(sid), emitted_bar_events, entry_gate_markers,
            _base_timeframe_of_strategy(s), halt_observation,
            entry_gate_marker_receipts,
        )
        entry_gate_candidate_counts = Counter(
            receipt.get("reason") for receipt in entry_gate_receipts
            if receipt.get("candidate") and receipt.get("reason")
        )
        has_loud_config_gate = any(
            int(gate_counts.get(sid, {}).get(name, 0)) > 0
            for name in FIRM_FLOOR_LOUD_CONFIG_GATES
        )
        can_apply_entry_gate = (
            expected_but_not_emitted > 0
            and emitted_identity_complete
            and len(emitted_bar_events) == emitted
            and not (late_bucket_skips or stale_move_rejects or position_cap_applied)
            and not has_loud_config_gate
        )
        if can_apply_entry_gate:
            remaining = expected_but_not_emitted
            # Only exact post-close markers are candidates. Observed durable
            # lifetimes remain receipts because continuity is not historically proven.
            for receipt in entry_gate_receipts:
                if not receipt.get("candidate"):
                    continue
                if remaining > 0:
                    receipt["applied"] = True
                    entry_gate_applied[receipt["reason"]] += 1
                    remaining -= 1
                else:
                    receipt["withholding_reason"] = "residual_gap_exhausted"
            expected_but_not_emitted = remaining
        else:
            if not emitted_identity_complete or len(emitted_bar_events) != emitted:
                withholding_reason = "incomplete_emitted_identity"
            elif late_bucket_skips or stale_move_rejects or position_cap_applied:
                withholding_reason = "mixed_deduction_exclusion"
            elif has_loud_config_gate:
                withholding_reason = "loud_config_exclusion"
            else:
                withholding_reason = "no_residual_expected_gap"
            for receipt in entry_gate_receipts:
                if receipt.get("candidate"):
                    receipt["withholding_reason"] = withholding_reason

        gates_raw = gate_counts.get(sid, {}) if gate_counts else {}
        gates = {k: int(v) for k, v in gates_raw.items() if int(v) > 0}

        top_gate = None
        for name in SUPPRESSION_GATE_ORDER:
            if name in OBSERVATION_ONLY_GATES:
                continue  # #2088: observed, never refused — cannot attribute a gap
            if gates.get(name, 0) > 0:
                top_gate = name
                break

        # #2203 — an enabled live seat that live_strategy_entry_eligible() rejects
        # is never loaded by the executor, so its BT>live gap is an expected,
        # explained miss. Positive evidence only: any same-day emission or fill
        # proves the executor DID run it, so the audit-time eligibility cannot
        # explain the session and the row stays fail-loud.
        entry_ineligible_gate = (entry_ineligible_gates or {}).get(sid)
        entry_ineligible = (
            entry_ineligible_gate is not None
            and not disabled_all_session
            and emitted == 0
            and executed == 0
        )
        if entry_ineligible:
            top_gate = entry_ineligible_gate

        # #969 — per-strategy protective firm-floor evidence. Only the
        # three PROTECTIVE reasons (config_missing/error excluded per #965).
        # A reason with no parseable span pair gets span_secs=0.0 /
        # chronic=False (timeless lines cannot bound a span).
        firm_floor_blocks: list[dict] = []
        for ff_name in FIRM_FLOOR_PROTECTIVE_GATES:
            ff_count = int(gates.get(ff_name, 0))
            if ff_count <= 0:
                continue
            span_pair = ff_span_map.get((sid, ff_name))
            ff_span_secs = (
                (span_pair[1] - span_pair[0]).total_seconds()
                if span_pair else 0.0
            )
            firm_floor_blocks.append({
                "reason": ff_name,
                "count": ff_count,
                "span_secs": round(ff_span_secs, 1),
                "chronic": ff_span_secs >= RISK_GATE_SESSION_COVERAGE_SECONDS,
            })

        data_freshness, data_reason = _is_data_fresh_for_strategy(s, target_date)
        # #1988 — freshness of a fallback parquet does not establish that the
        # reconstructed bars are the exact bars the executor evaluated. When
        # prepare_audit_bar_source retained an unavailable/unattested exact-live
        # source, close the HARD Category-I gate for that strategy and preserve
        # the source failure as an explicit unknown reason. The run remains
        # visibly PARTIAL via AUDIT_LIVE_BAR_DEGRADED; this only prevents an
        # unauthoritative counterfactual from being mislabeled as a live-money
        # execution defect.
        source_degradation = (source_degradation_by_strategy or {}).get(sid)
        if source_degradation:
            data_freshness = "unknown"
            data_reason = f"exact live-bar source degraded: {source_degradation}"
        # Backwards-compatibility: existing JSONL consumers + the
        # HARD-gate logic below still read `data_fresh` as a bool.
        # 'fresh' → True. 'stale' AND 'unknown' → False (HARD stays
        # closed; the new `data_freshness` field carries the nuance).
        data_fresh = (data_freshness == "fresh")

        # A signal-gap is "explainable" iff every refused signal maps to
        # an EXPLAINABLE gate AND the gate counts cover the gap. When both
        # emitted and expected gaps are non-zero, allocate gate hits to the
        # emitted gap first; the expected gap is explainable only if the same
        # gate evidence covers the combined missing-signal surface. This avoids
        # double-counting one gate hit against two independent gaps.
        explainable_gate_hits = sum(
            gates.get(name, 0) for name in EXPLAINABLE_GATES
        )
        loud_config_gate_fired = any(
            gates.get(name, 0) > 0 for name in FIRM_FLOOR_LOUD_CONFIG_GATES
        )
        emitted_gap_explainable = (
            emitted_but_not_executed >= 1
            and explainable_gate_hits >= emitted_but_not_executed
            and not loud_config_gate_fired
        )
        # A terminal broker rejection is an execution failure, not a policy
        # veto. Attribute it only when terminal rejections cover the whole
        # emitted gap, but never include it in explainable gate arithmetic or
        # use it to demote Category I. Partial coverage remains loud too.
        emitted_gap_broker_rejected = (
            emitted_but_not_executed >= 1
            and broker_rejections >= emitted_but_not_executed
        )
        # #1503 — transport-side attribution, same discipline as #1308: the gap
        # number and every gate field stay untouched; we only assert the gap is
        # EXPLAINED. Positive evidence only — each covered signal needs an
        # UNKNOWN-outcome order that a ct_fill_discarded PROVED never filled.
        # A partial cover is NOT a demotion (Category I still files, with the
        # evidence inlined), and a loud firm-floor config gate blocks it
        # outright exactly as it blocks the #1308 demotion.
        emitted_gap_outcome_unknown = (
            emitted_but_not_executed >= 1
            and order_outcome_unknown_discarded >= emitted_but_not_executed
            and not loud_config_gate_fired
        )
        expected_gap_explainable = (
            expected_but_not_emitted >= 1
            and explainable_gate_hits >= (
                emitted_but_not_executed + expected_but_not_emitted
            )
            and not loud_config_gate_fired
        )
        if entry_ineligible and expected_but_not_emitted >= 1:
            expected_gap_explainable = True
        explainable = emitted_gap_explainable or expected_gap_explainable

        # Issue #581 — summarise this seat's risk-gate soft-block run as
        # forensic telemetry. The currently parsed unloaded-balance reason is
        # deprecated under #2022 and cannot explain missing submissions or
        # demote Category I.
        #
        # `session_covering` is SPAN-based: the first→last soft-block marker span
        # must clear RISK_GATE_SESSION_COVERAGE_SECONDS. We deliberately do NOT
        # let the one-shot `_persistent` escalation latch session_covering on its
        # own — a single persistent marker fires once (risk.py, at ~open+15min)
        # and would otherwise imply whole-session coverage even if the balance
        # loaded seconds later, masking a genuine later divergence (Forge HIGH,
        # PR #711). Requiring a corroborating span keeps the safe direction:
        # when coverage is uncertain we leave the finding as the louder Category
        # I. This is sound for the only soft-block reason captured today —
        # `max_drawdown_real_balance_unloaded` is driven by a TWICE-DAILY balance
        # feed (~13:30/20:05 UTC), so within an RTH session it is binary: either
        # the balance loads at open (≈0 blocks) or it never loads that session
        # (blocks every bar, span ≈ whole session). `persistent` is retained for
        # observability/messaging only. If a NON-binary soft-block reason is
        # added to the parser, revisit this coverage model (overlap with the
        # missed-signal window) before trusting span alone.
        sb_for_sid = sb_counts.get(sid, {}) if sb_counts else {}
        sb_total = sum(int(v) for v in sb_for_sid.values())
        sb_reason = (
            max(sb_for_sid.items(), key=lambda kv: kv[1])[0] if sb_for_sid else None
        )
        sb_is_persistent = sid in sb_persistent
        span_pair = sb_spans.get(sid)
        sb_span_secs = (
            (span_pair[1] - span_pair[0]).total_seconds()
            if span_pair else 0.0
        )
        risk_gate_softblock = {
            "reason": sb_reason,
            "count": sb_total,
            "persistent": sb_is_persistent,
            "span_secs": round(sb_span_secs, 1),
            "session_covering": (
                bool(sb_total)
                and sb_span_secs >= RISK_GATE_SESSION_COVERAGE_SECONDS
            ),
        }

        records.append({
            "strategy_id": sid,
            "is_bench": is_bench,
            "disabled_all_session": disabled_all_session,
            "entry_ineligible": entry_ineligible,
            "signals_emitted_today": emitted,
            "signals_executed_today": executed,
            "backtest_signals_today": backtest,
            "matched": executed,
            "emitted_but_not_executed": emitted_but_not_executed,
            "expected_but_not_emitted": expected_but_not_emitted,
            # #586 item 1 — EXPECTED-MISS observability: the raw gap and the
            # late-bucket subtraction that produced the reported value above.
            "expected_but_not_emitted_raw": expected_but_not_emitted_raw,
            "late_bucket_skips": late_bucket_skips,
            # #837 — EXPECTED-MISS observability: stale-signal move-rejects also
            # subtracted (raw - late - stale_move = reported).
            "stale_move_rejects": stale_move_rejects,
            # #1481 — EXPECTED-MISS observability: BT signals a max_positions=1
            # seat could not take because live held a position at the signal's
            # bar close. `_declines` is what was OBSERVED, `_applied` is what was
            # actually subtracted after the residual clamp (raw - late - stale -
            # position_cap_applied = reported).
            "position_cap_declines": position_cap_declines,
            "position_cap_applied": position_cap_applied,
            "entry_gate_expected_misses": dict(entry_gate_applied),
            # Exact candidates and per-bar receipts remain distinct from applied
            # credit; observed halt context can never make a clean zero by itself.
            "entry_gate_candidate_misses": dict(entry_gate_candidate_counts),
            "entry_gate_attribution_receipts": entry_gate_receipts,
            "entry_gate_halt_evidence": halt_observation,
            "broker_rejections": broker_rejections,
            "broker_rejection_reasons": broker_rejection_reasons,
            # Same-day historical Ralph policy-veto telemetry. It is strictly
            # display/forensic evidence, never a gap subtraction or broker
            # outcome attribution.
            "historical_policy_vetoes": historical_policy_vetoes,
            "emitted_gap_broker_rejected": emitted_gap_broker_rejected,
            # #1503 — transport attribution observability. `_unknown` is what
            # was OBSERVED (#1379 markers), `_discarded` is how many of those
            # a ct_fill_discarded PROVED never filled — only the latter
            # explains a gap.
            "order_outcome_unknown": order_outcome_unknown,
            "order_outcome_unknown_discarded": order_outcome_unknown_discarded,
            "order_outcome_unknown_reasons": order_outcome_unknown_reasons,
            "emitted_gap_outcome_unknown": emitted_gap_outcome_unknown,
            "suppression_gates_fired": gates,
            "top_gate": top_gate,
            "data_fresh": data_fresh,                  # legacy bool
            "data_freshness": data_freshness,          # tri-state #315
            "data_fresh_reason": data_reason,
            "explainable": explainable,
            "emitted_gap_explainable": emitted_gap_explainable,
            "expected_gap_explainable": expected_gap_explainable,
            "loud_config_gate_fired": loud_config_gate_fired,
            "risk_gate_softblock": risk_gate_softblock,  # #581
            "firm_floor_blocks": firm_floor_blocks,  # #969
        })

    return records


def render_signal_parity(records: list[dict]) -> tuple[list[str], list[dict]]:
    """Produce the operator-facing SIGNAL PARITY block + Category I findings.

    Returns (printable_lines, category_i_findings). The findings list is
    a flat list of dicts ready to merge into the existing `categories`
    dict under the new key "I_SUPPRESSION_DIVERGENCE".
    """
    lines: list[str] = []
    findings: list[dict] = []

    # #2103 — a seat disabled for the whole session cannot have suppressed
    # anything; it is reported informationally and never reaches Category I.
    disabled_all_session = [
        r for r in records
        if not r["is_bench"] and r.get("disabled_all_session")
    ]
    # #2203 — enabled but NOT entry-eligible: the executor never loads the
    # seat, so a BT>live gap is an expected, explained miss (never Category I).
    entry_ineligible = [
        r for r in records
        if not r["is_bench"] and not r.get("disabled_all_session")
        and r.get("entry_ineligible")
    ]
    non_bench = [
        r for r in records
        if not r["is_bench"] and not r.get("disabled_all_session")
        and not r.get("entry_ineligible")
    ]
    bench = [r for r in records if r["is_bench"]]

    lines.append("\nSIGNAL-EMISSION PARITY (issue #312)")
    disabled_with_gap = [
        r for r in disabled_all_session
        if r["emitted_but_not_executed"] > 0 or r["expected_but_not_emitted"] > 0
    ]
    if disabled_with_gap:
        lines.append(
            f"  ℹ Disabled all session (informational, no Category I/HARD — #2103): "
            + ", ".join(
                f"id={r['strategy_id']}(emit_gap={r['emitted_but_not_executed']},"
                f"expect_gap={r['expected_but_not_emitted']})"
                for r in sorted(disabled_with_gap, key=lambda x: x["strategy_id"])
            )
        )
    ineligible_with_gap = [
        r for r in entry_ineligible
        if r["emitted_but_not_executed"] > 0 or r["expected_but_not_emitted"] > 0
    ]
    if ineligible_with_gap:
        lines.append(
            "  ℹ Enabled but NOT entry-eligible — executor never loads these seats "
            "(expected/explained miss, no Category I/HARD — #2203): "
            + ", ".join(
                f"id={r['strategy_id']}(expect_gap={r['expected_but_not_emitted']},"
                f"top_gate={r['top_gate']})"
                for r in sorted(ineligible_with_gap, key=lambda x: x["strategy_id"])
            )
        )
        lines.append(
            "    → ops: an enabled seat that can never enter burns a slot — disable it "
            "or restore its entry eligibility"
        )
    if not non_bench:
        lines.append("  (no non-bench strategies enabled — nothing to compare)")
        return lines, findings

    # Aggregate roll-up
    total_emitted = sum(r["signals_emitted_today"] for r in non_bench)
    total_executed = sum(r["signals_executed_today"] for r in non_bench)
    total_emitted_gap = sum(r["emitted_but_not_executed"] for r in non_bench)
    total_expected_gap = sum(r["expected_but_not_emitted"] for r in non_bench)
    backtest_known = [r for r in non_bench if isinstance(r["backtest_signals_today"], int)]
    total_backtest = sum(r["backtest_signals_today"] for r in backtest_known)

    bt_label = (
        f"backtest={total_backtest} ({len(backtest_known)}/{len(non_bench)} strategies)"
        if backtest_known else "backtest=N/A (log-based mode)"
    )
    lines.append(
        f"  Non-bench: emitted={total_emitted} executed={total_executed} "
        f"emit_gap={total_emitted_gap} expect_gap={total_expected_gap} {bt_label}"
    )

    # Per-strategy detail — only show strategies with non-zero activity
    # OR a non-zero gap. Silent strategies are not interesting.
    interesting = [
        r for r in non_bench
        if r["signals_emitted_today"] > 0
        or r["signals_executed_today"] > 0
        or r["emitted_but_not_executed"] > 0
        or r["expected_but_not_emitted"] > 0
        # #586 review MEDIUM: a row whose gap was fully explained by a
        # late-bucket EXPECTED-MISS subtraction (adjusted gap 0) must still be
        # visible, else the subtraction is un-auditable.
        or r.get("late_bucket_skips", 0) > 0
        # #837: same visibility guarantee for a row fully explained by a
        # stale-signal move-reject EXPECTED-MISS subtraction.
        or r.get("stale_move_rejects", 0) > 0
        or r.get("entry_gate_expected_misses")
        or r.get("broker_rejections", 0) > 0
        # #1503: a row whose emit gap was fully attributed to an UNKNOWN-outcome
        # order must stay visible too, else the attribution is un-auditable.
        or r.get("order_outcome_unknown", 0) > 0
    ]
    if interesting:
        lines.append(
            f"  {'ID':>4}  {'Emit':>4}  {'Exec':>4}  {'BT':>4}  "
            f"{'EmitGap':>7}  {'ExpGap':>7}  Top gate (count)"
        )
        for r in sorted(interesting, key=lambda x: x["strategy_id"]):
            bt_cell = (
                str(r["backtest_signals_today"])
                if isinstance(r["backtest_signals_today"], int)
                else "—"
            )
            gate_cell = (
                f"{r['top_gate']}={r['suppression_gates_fired'].get(r['top_gate'], 0)}"
                if r["top_gate"] else ""
            )
            explain_flag = "  [explainable]" if r["explainable"] else ""
            broker_rejected_flag = (
                "  [broker-rejected]" if r.get("emitted_gap_broker_rejected") else ""
            )
            unknown_outcome_flag = (
                "  [unknown-outcome]" if r.get("emitted_gap_outcome_unknown") else ""
            )
            lines.append(
                f"  {r['strategy_id']:>4}  {r['signals_emitted_today']:>4}  "
                f"{r['signals_executed_today']:>4}  {bt_cell:>4}  "
                f"{r['emitted_but_not_executed']:>7}  "
                f"{r['expected_but_not_emitted']:>7}  {gate_cell}{explain_flag}"
                f"{broker_rejected_flag}{unknown_outcome_flag}"
            )
    else:
        lines.append("  (no non-bench strategies had signals or fills today)")

    # #586 item 1 / review MEDIUM — surface the EXPECTED-MISS subtraction so it
    # is auditable: raw gap, what was subtracted as a late-bucket discard, and
    # the per-strategy breakdown. Without this the adjusted-to-0 rows would
    # vanish and the subtraction would be invisible.
    late_rows = [r for r in non_bench if r.get("late_bucket_skips", 0) > 0]
    if late_rows:
        total_late = sum(r["late_bucket_skips"] for r in late_rows)
        total_raw = sum(r.get("expected_but_not_emitted_raw", r["expected_but_not_emitted"]) for r in late_rows)
        lines.append(
            f"  ℹ #586 late-bucket EXPECTED-MISS: subtracted {total_late} signal(s) "
            f"from expect_gap across {len(late_rows)} strategy/strategies "
            f"(raw expect_gap on those rows was {total_raw}). Per strategy: "
            + ", ".join(
                f"id={r['strategy_id']}(raw={r.get('expected_but_not_emitted_raw', r['expected_but_not_emitted'])}"
                f"-late={r['late_bucket_skips']}→{r['expected_but_not_emitted']})"
                for r in sorted(late_rows, key=lambda x: x["strategy_id"])
            )
        )

    # #1481 — the position-cap subtraction must never be silent either: name
    # every seat whose expect_gap was reduced because live PROVABLY held a
    # position when the signal became actionable, and show both the observed
    # decline count and the (clamped) amount actually subtracted.
    poscap_rows = [r for r in non_bench if r.get("position_cap_applied", 0) > 0]
    if poscap_rows:
        total_poscap = sum(r["position_cap_applied"] for r in poscap_rows)
        lines.append(
            f"  ℹ #1481 position-cap EXPECTED-MISS: subtracted {total_poscap} signal(s) "
            f"from expect_gap across {len(poscap_rows)} strategy/strategies "
            "(max_positions=1 seats holding an open position at the signal's bar "
            "close). Per strategy: "
            + ", ".join(
                f"id={r['strategy_id']}("
                f"raw={r.get('expected_but_not_emitted_raw', r['expected_but_not_emitted'])}"
                f"-late={r.get('late_bucket_skips', 0)}"
                f"-stale={r.get('stale_move_rejects', 0)}"
                f"-poscap={r['position_cap_applied']}"
                f"→{r['expected_but_not_emitted']}; "
                f"{r.get('position_cap_declines', 0)} position-cap decline(s) observed)"
                for r in sorted(poscap_rows, key=lambda x: x["strategy_id"])
            )
        )

    entry_gate_rows = [
        r for r in non_bench if r.get("entry_gate_expected_misses")
    ]
    if entry_gate_rows:
        lines.append(
            "  ℹ #2004 pre-emission entry gates: "
            + "; ".join(
                f"id={r['strategy_id']}("
                + ", ".join(
                    f"{reason}={count}"
                    for reason, count in sorted(r["entry_gate_expected_misses"].items())
                )
                + f"; residual expected gap={r['expected_but_not_emitted']})"
                for r in sorted(entry_gate_rows, key=lambda row: row["strategy_id"])
            )
        )

    # #2013 — route/legacy halt markers are protective context, not evidence
    # that a later bar was covered. Make that limitation visible while retaining
    # Category-I/HARD eligibility for the residual.
    evidence_gap_rows = []
    for r in non_bench:
        unresolved_reasons = sorted({
            reason
            for receipt in r.get("entry_gate_attribution_receipts", [])
            for reason in receipt.get("observed_gate_reasons", [])
        })
        if r.get("expected_but_not_emitted", 0) > 0 and unresolved_reasons:
            evidence_gap_rows.append((r, unresolved_reasons))
    if evidence_gap_rows:
        lines.append(
            "  ⚠ #2013 gate-evidence coverage insufficient: "
            + "; ".join(
                f"id={r['strategy_id']}(observed gate(s)={','.join(reasons)}; "
                "no exact half-open post-close marker proof; Category I/HARD remains eligible)"
                for r, reasons in evidence_gap_rows
            )
        )

    # #1308 — show partial coverage too; it remains a Category I finding.
    rejection_rows = [r for r in non_bench if r.get("broker_rejections", 0) > 0]
    if rejection_rows:
        lines.append(
            "  ℹ #1308 broker-rejection attribution: "
            + "; ".join(
                f"id={r['strategy_id']}(emit_gap={r['emitted_but_not_executed']}, "
                f"rejected={r['broker_rejections']}, reasons="
                f"{(', '.join(dict.fromkeys(r.get('broker_rejection_reasons', []) or []))[:200] or 'unknown')}; "
                "broker submission failure; Category I remains eligible)"
                for r in sorted(rejection_rows, key=lambda x: x["strategy_id"])
            )
        )

    # #1503 — the transport attribution must never be silent either. Name every
    # seat that had an UNKNOWN webhook outcome, show how many of those the
    # reconciliation ladder PROVED fill-less, and say plainly whether that
    # covered the emit gap. Partial coverage still files Category I.
    unknown_rows = [r for r in non_bench if r.get("order_outcome_unknown", 0) > 0]
    if unknown_rows:
        lines.append(
            "  ℹ #1503 unknown-outcome attribution: "
            + "; ".join(
                f"id={r['strategy_id']}(emit_gap={r['emitted_but_not_executed']}, "
                f"unknown={r['order_outcome_unknown']}, "
                f"proven-no-fill={r.get('order_outcome_unknown_discarded', 0)}, reasons="
                f"{(', '.join(r.get('order_outcome_unknown_reasons', []) or [])[:200] or 'unknown')}; "
                f"{'fully-covered gap demoted from Category I' if r.get('emitted_gap_outcome_unknown') else 'partial coverage; Category I remains eligible'})"
                for r in sorted(unknown_rows, key=lambda x: x["strategy_id"])
            )
        )

    # Tri-state freshness telemetry — operators MUST see how many
    # strategies couldn't be probed for freshness. 'unknown' means the
    # parquet load failed; HARD alerts are closed for that strategy
    # until the operator fixes the data layer. Silent before #315.
    unknown_freshness = [
        r for r in non_bench if r.get("data_freshness") == "unknown"
    ]
    if unknown_freshness:
        lines.append(
            f"  ⚠ data_freshness=unknown for {len(unknown_freshness)} "
            "strategy/strategies — source freshness/authority unavailable; "
            "HARD gate closed. "
            f"Strategy IDs: {sorted(r['strategy_id'] for r in unknown_freshness)}"
        )

    # Bench cohort — paper forward tests; report separately, never findings.
    if bench:
        b_emit = sum(r["signals_emitted_today"] for r in bench)
        b_exec = sum(r["signals_executed_today"] for r in bench)
        lines.append(
            f"  🪑 Bench cohort: emit={b_emit} exec={b_exec} "
            f"strategies={len(bench)} (excluded from Category I + HARD alerts)"
        )

    gate_rank = {name: idx for idx, name in enumerate(SUPPRESSION_GATE_ORDER)}

    def _expected_gap_explainable_gate(r: dict) -> str | None:
        gates = r.get("suppression_gates_fired") or {}
        if any(
            int(gates.get(name, 0)) > 0
            for name in FIRM_FLOOR_LOUD_CONFIG_GATES
        ):
            return None
        # Legacy records can carry `expected_gap_explainable=True` from the
        # former boolean-only policy. Revalidate every record against the
        # current count contract: one permissible gate event cannot explain
        # multiple missing signals or be spent on both the emitted and expected
        # gap. An explicit False remains nonexplainable.
        if (
            r.get("expected_gap_explainable") is False
            or r["expected_but_not_emitted"] < 1
        ):
            return None
        hits = sum(int(gates.get(name, 0)) for name in EXPLAINABLE_GATES)
        total_gap = (
            int(r.get("emitted_but_not_executed", 0))
            + int(r["expected_but_not_emitted"])
        )
        if hits < total_gap:
            return None
        candidates = [
            (name, int(gates.get(name, 0)))
            for name in EXPLAINABLE_GATES
            if int(gates.get(name, 0)) > 0
        ]
        if not candidates:
            return r.get("top_gate")
        return max(
            candidates,
            key=lambda kv: (kv[1], -gate_rank.get(kv[0], 999)),
        )[0]

    def _chronic_firm_floor_contributors(r: dict) -> list[dict]:
        chronic = [
            b for b in (r.get("firm_floor_blocks") or [])
            if b.get("chronic") and int(b.get("count", 0)) > 0
        ]
        if not chronic:
            return []
        return sorted(
            chronic,
            key=lambda b: (
                -float(b.get("span_secs", 0.0)),
                str(b.get("reason", "")),
            ),
        )

    def _entry_gate_evidence_gap_detail(r: dict) -> str:
        observed = sorted({
            reason
            for receipt in r.get("entry_gate_attribution_receipts", [])
            for reason in receipt.get("observed_gate_reasons", [])
        })
        if not observed:
            return ""
        return (
            " Verified protective gate marker(s) "
            f"({', '.join(observed)}) were observed, but gate-evidence coverage "
            "is insufficient: no exact half-open post-close proof exists for the "
            "residual. Category I/HARD remains eligible; this is not proven "
            "suppression or copier recovery."
        )

    # Build Category I findings — ONLY for non-bench, non-explainable rows.
    for r in non_bench:
        if r["is_bench"]:
            continue
        emitted_gap_explainable = r.get("emitted_gap_explainable", r["explainable"])
        if (
            r["emitted_but_not_executed"] >= 1
            and not emitted_gap_explainable
            and not r.get("emitted_gap_outcome_unknown", False)
        ):
            loud_config_gate = _loud_firm_floor_config_gate(
                r.get("suppression_gates_fired")
            )
            hard_top_gate = loud_config_gate or r["top_gate"]
            hard_gates = dict(r["suppression_gates_fired"])
            loud_config_detail = (
                _loud_firm_floor_config_detail(
                    loud_config_gate=loud_config_gate,
                    gates=hard_gates,
                    record_top_gate=r.get("top_gate"),
                )
                if loud_config_gate else ""
            )
            broker_rejection_detail = ""
            if r.get("broker_rejections", 0) > 0:
                reasons = ", ".join(dict.fromkeys(r.get("broker_rejection_reasons", []) or []))[:200] or "unknown"
                broker_rejection_detail = (
                    f" Broker rejected {r['broker_rejections']} order(s): {reasons}."
                )
            # #1503 — partial transport coverage: the gap still files, but the
            # operator must see the evidence that explains PART of it inline.
            unknown_outcome_detail = ""
            if r.get("order_outcome_unknown", 0) > 0:
                u_reasons = ", ".join(
                    r.get("order_outcome_unknown_reasons", []) or []
                )[:200] or "unknown"
                unknown_outcome_detail = (
                    f" {r['order_outcome_unknown']} order(s) returned an UNKNOWN "
                    f"webhook outcome ({u_reasons}); "
                    f"{r.get('order_outcome_unknown_discarded', 0)} proven fill-less "
                    f"by the reconciliation ladder."
                )
            historical_veto_detail = _historical_policy_veto_forensic_note(
                r.get("historical_policy_vetoes")
            )
            findings.append({
                "kind": "I_SUPPRESSION_DIVERGENCE",
                "strategy_id": r["strategy_id"],
                "subkind": "emitted_but_not_executed",
                "count": r["emitted_but_not_executed"],
                "top_gate": hard_top_gate,
                "gates": hard_gates,
                "detail": (
                    f"Engine emitted {r['signals_emitted_today']} signal(s) but only "
                    f"{r['signals_executed_today']} reached the broker. Top gate: "
                    f"{hard_top_gate or 'unknown'}."
                    f"{broker_rejection_detail}"
                    f"{unknown_outcome_detail}"
                    f"{historical_veto_detail}"
                    f"{loud_config_detail}"
                ),
            })
        if (
            r["expected_but_not_emitted"] >= 1
            and isinstance(r["backtest_signals_today"], int)
            and r["data_fresh"]
        ):
            # Issue #384 — execution cross-check. The emission counter
            # (`signals_emitted_today`) is unreliable: the executor does not
            # always log the `signal_emit:` marker on the same path that yields
            # an executed fill, so it can read 0 even while the strategy
            # demonstrably traded near its backtest count. The broker fill is
            # ground truth. Before raising a HARD alert for "live engine never
            # emitted these signals", confirm the strategy ALSO failed to
            # execute them. If executions are within the timing-drift band of
            # the backtest count, this is a counter artifact, not a real
            # non-emission — suppress the false-positive Category I alert.
            bt_count = r["backtest_signals_today"]
            executed = r["signals_executed_today"]
            executed_near_backtest = (
                executed >= 1
                and abs(bt_count - executed)
                <= EXPECTED_NOT_EMITTED_EXEC_DRIFT_TOLERANCE
            )
            if executed_near_backtest:
                lines.append(
                    f"  ℹ #384 suppressed Category I (expected_but_not_emitted) "
                    f"for strategy_id={r['strategy_id']}: emitted counter read "
                    f"{r['signals_emitted_today']} but {executed} fill(s) reached "
                    f"the broker vs backtest={bt_count} (within timing drift). "
                    f"Emission counter artifact, not a non-emission."
                )
            else:
                expected_gate = _expected_gap_explainable_gate(r)
                if expected_gate:
                    chronic_entries = _chronic_firm_floor_contributors(r)
                    representative_chronic_entry = next(
                        (
                            b for b in chronic_entries
                            if str(b.get("reason")) == str(expected_gate)
                        ),
                        None,
                    )
                    chronic_entry = (
                        representative_chronic_entry
                        or (chronic_entries[0] if chronic_entries else None)
                    )
                    ff_chronic = bool(chronic_entry)
                    ff_is_representative_gate = bool(representative_chronic_entry)
                    ff_span_secs = (
                        float(chronic_entry["span_secs"])
                        if chronic_entry else 0.0
                    )
                    ff_reason = (
                        str(chronic_entry["reason"])
                        if chronic_entry else str(expected_gate)
                    )
                    ff_count = (
                        int(chronic_entry.get("count", 0))
                        if chronic_entry else 0
                    )
                    gate_count = r["suppression_gates_fired"].get(expected_gate, 0)
                    explainable_hits = sum(
                        r["suppression_gates_fired"].get(name, 0)
                        for name in EXPLAINABLE_GATES
                    )
                    total_gap = (
                        r.get("emitted_but_not_executed", 0)
                        + r["expected_but_not_emitted"]
                    )
                    # Distinct subkind for downstream consumers (Telegram
                    # routing, JSONL filtering, roll-ups). Transient keeps
                    # the pre-#969 "demoted_to_risk_gate" so #581/#949
                    # consumers are unchanged. A mixed-gate row only gets the
                    # chronic subkind when the representative explainable gate
                    # is the same firm-floor reason; otherwise the chronic
                    # firm-floor block is contributor metadata, not the cause
                    # assigned to the whole covered gap.
                    finding_subkind = (
                        "chronic_firm_floor_gate" if ff_is_representative_gate
                        else "demoted_to_risk_gate"
                    )
                    finding_extra = (
                        {
                            "firm_floor_chronic": True,
                            "firm_floor_span_secs": ff_span_secs,
                            "firm_floor_reason": ff_reason,
                            "firm_floor_count": ff_count,
                        }
                        if ff_chronic else {}
                    )
                    lines.append(
                        f"  ℹ #949 demoted Category I (expected_but_not_emitted) "
                        f"→ D_RISK_GATE for strategy_id={r['strategy_id']}: "
                        f"aggregate explainable gates covered the expected gap "
                        f"(expected_gap={r['expected_but_not_emitted']}, "
                        f"total_gap={total_gap}, explainable_hits={explainable_hits}); "
                        f"dominant gate `{expected_gate}` count={gate_count}."
                    )
                    if ff_chronic:
                        ff_context = (
                            "representative gate for this covered gap"
                            if ff_is_representative_gate
                            else (
                                f"separate chronic contributor; dominant gate "
                                f"was `{expected_gate}`"
                            )
                        )
                        lines.append(
                            f"  ⚠ #969 chronic firm-floor: strategy_id={r['strategy_id']} "
                            f"reason=`{ff_reason}` duration={ff_span_secs:.0f}s "
                            f"(>= {RISK_GATE_SESSION_COVERAGE_SECONDS}s session-coverage "
                            f"threshold; {ff_context}). Lower-urgency operator warning — gate is "
                            f"protective, but the block has covered the session."
                        )
                    findings.append({
                        "kind": "I_DEMOTED_RISK_GATE",
                        "strategy_id": r["strategy_id"],
                        "subkind": finding_subkind,
                        "count": r["expected_but_not_emitted"],
                        "top_gate": expected_gate,
                        "gates": dict(r["suppression_gates_fired"]),
                        **finding_extra,
                        "detail": (
                            f"Backtest produced {r['backtest_signals_today']} signal(s) "
                            f"but live emitted {r['signals_emitted_today']}; "
                            f"aggregate explainable gates covered the expected gap "
                            f"({r['expected_but_not_emitted']} signal(s)); "
                            f"dominant gate `{expected_gate}` count={gate_count}. "
                            f"Classified D_RISK_GATE (#949), not Category I."
                            + (
                                (
                                    f" CHRONIC: same-reason span {ff_span_secs:.0f}s "
                                    f"for `{ff_reason}` "
                                    f">= {RISK_GATE_SESSION_COVERAGE_SECONDS}s "
                                    f"session-coverage threshold (#969)."
                                )
                                if ff_is_representative_gate else (
                                    f" Separate chronic firm-floor contributor "
                                    f"`{ff_reason}` count={ff_count} span "
                                    f"{ff_span_secs:.0f}s >= "
                                    f"{RISK_GATE_SESSION_COVERAGE_SECONDS}s "
                                    f"session-coverage threshold (#969); "
                                    f"not the dominant cause of the covered gap."
                                )
                                if ff_chronic else ""
                            )
                        ),
                    })
                    continue
                # Issue #581 — historical soft-block evidence remains Category
                # I under #2022. The executed==0 guard below is retained only
                # for any future permissible stop evidence; it cannot promote
                # the deprecated unloaded-balance marker into D_RISK_GATE.
                sb = r.get("risk_gate_softblock") or {}
                if (
                    executed == 0
                    and sb.get("session_covering")
                    # The unloaded-balance softblock is historical telemetry,
                    # not a permissible activation stop under #2022.
                    and sb.get("reason") not in DEPRECATED_DISCRETIONARY_POLICY_GATES
                ):
                    reason = sb.get("reason") or "risk_gate_softblock"
                    lines.append(
                        f"  ℹ #581 demoted Category I (expected_but_not_emitted) "
                        f"→ D_RISK_GATE for strategy_id={r['strategy_id']}: risk "
                        f"gate `{reason}` soft-blocked the session "
                        f"(blocks={sb.get('count', 0)}, span={sb.get('span_secs', 0)}s, "
                        f"persistent={sb.get('persistent', False)}); 0 fills — "
                        f"gate, not feed/eval drift."
                    )
                    findings.append({
                        "kind": "I_DEMOTED_RISK_GATE",
                        "strategy_id": r["strategy_id"],
                        "subkind": "demoted_to_risk_gate",
                        "count": r["expected_but_not_emitted"],
                        "top_gate": reason,
                        "gates": dict(sb),
                        "detail": (
                            f"Backtest produced {r['backtest_signals_today']} signal(s) "
                            f"but the seat executed 0 — risk gate `{reason}` "
                            f"soft-blocked entries for the session "
                            f"(blocks={sb.get('count', 0)}, "
                            f"persistent={sb.get('persistent', False)}). "
                            f"Classified D_RISK_GATE (#581), not Category I."
                        ),
                    })
                else:
                    loud_config_gate = _loud_firm_floor_config_gate(
                        r.get("suppression_gates_fired")
                    )
                    hard_top_gate = loud_config_gate
                    hard_gates = (
                        dict(r["suppression_gates_fired"])
                        if loud_config_gate else {}
                    )
                    loud_config_detail = (
                        _loud_firm_floor_config_detail(
                            loud_config_gate=loud_config_gate,
                            gates=hard_gates,
                            record_top_gate=r.get("top_gate"),
                        )
                        if loud_config_gate else ""
                    )
                    startup_forensic_detail = _startup_no_daily_loss_limit_forensic_detail(
                        r["suppression_gates_fired"]
                    )
                    historical_veto_detail = _historical_policy_veto_forensic_note(
                        r.get("historical_policy_vetoes")
                    )
                    findings.append({
                        "kind": "I_SUPPRESSION_DIVERGENCE",
                        "strategy_id": r["strategy_id"],
                        "subkind": "expected_but_not_emitted",
                        "count": r["expected_but_not_emitted"],
                        "top_gate": hard_top_gate,
                        "gates": hard_gates,
                        "detail": (
                            f"Backtest produced {r['backtest_signals_today']} signal(s) "
                            f"but live engine emitted only {r['signals_emitted_today']} "
                            f"and executed only {executed}. "
                            f"Bars are fresh ({r['data_fresh_reason']}) — possible "
                            f"market-data feed gap, bar-export issue, or strategy-eval drift."
                            f"{_entry_gate_evidence_gap_detail(r)}"
                            f"{historical_veto_detail}{loud_config_detail}{startup_forensic_detail}"
                        ),
                    })

    # Display only TRUE Category I findings under the Category I header — #581
    # demoted findings are reported via their own ℹ line above and routed into
    # D_RISK_GATE by the caller.
    category_i = [f for f in findings if f.get("kind") == "I_SUPPRESSION_DIVERGENCE"]
    if category_i:
        lines.append("")
        lines.append(
            f"  ⚠ CATEGORY I — SUPPRESSION DIVERGENCE: {len(category_i)} finding(s)"
        )
        for f in category_i:
            lines.append(
                f"    [I/{f['subkind']}] strategy_id={f['strategy_id']} "
                f"count={f['count']} top_gate={f['top_gate']}"
            )
            lines.append(f"      {f['detail']}")
    else:
        lines.append("  ✓ No Category I findings")

    return lines, findings


def route_demoted_risk_gate(categories: dict, strat_tuple, finding: dict) -> None:
    """Route an I_DEMOTED_RISK_GATE finding into categories['D_RISK_GATE'].

    De-dupes against the base classification: a 0-trade seat is ALREADY
    classified D_RISK_GATE (classify_strategy_log_based / classify_divergence
    BT>Live), so a blind append would double-count D_RISK_GATE roll-ups +
    compute_audit_degradation (Forge MEDIUM, PR #711). When the seat already has
    a D_RISK_GATE row, enrich its explanation with the specific gate reason
    (satisfies the "name the gate" goal of #949/#581); otherwise append a
    fresh row.
    """
    s = strat_tuple
    if finding.get("firm_floor_chronic") is True:
        reason = finding.get("firm_floor_reason") or finding.get("top_gate")
        span = finding.get("firm_floor_span_secs")
        count = finding.get("firm_floor_count", finding.get("count"))
        if finding.get("subkind") == "chronic_firm_floor_gate":
            role = "representative gate"
        else:
            role = (
                f"separate chronic contributor; top_gate="
                f"`{finding.get('top_gate')}`"
            )
        reason_note = (
            f"chronic firm-floor `{reason}` covered the session "
            f"(span={span}s, count={count}, {role}) — demoted from "
            f"Category I (#969)"
        )
    else:
        reason_note = (
            f"risk gate `{finding.get('top_gate')}` covered the expected "
            f"gap/session — demoted from Category I (#949/#581)"
        )
    existing = next(
        (row for row in categories["D_RISK_GATE"]
         if int(row.get("id", -1)) == int(s[0])),
        None,
    )
    if existing is not None:
        existing["explanation"] = (
            f"{existing.get('explanation', '')} | {reason_note}"
        ).strip(" |")
    else:
        categories["D_RISK_GATE"].append({
            "id": int(s[0]),
            "type": s[1],
            "instr": s[2],
            "account": s[4],
            "bt_count": finding.get("count"),
            "live_count": 0,
            "live_pnl": 0.0,
            "rejections": 0,
            "explanation": reason_note,
            "bt_entries": None,
            "live_trades": [],
        })


def write_signal_parity_jsonl(
    records: list[dict],
    findings: list[dict],
    target_date,
    demoted_findings: list[dict] | None = None,
) -> str | None:
    """Append one JSON line per audit run to the parity sidecar log.

    Loud on failure — never silently swallow a write error; the operator
    must know when the parity log went dark (gotcha #81). Returns the
    path written to, or None when the LOG_DIR is unwritable.

    `findings` is the TRUE Category I set; `demoted_findings` (#581) are the
    expected_but_not_emitted findings reclassified to D_RISK_GATE because a
    risk-gate soft-block covered the session — kept in their own key so the
    sidecar's `category_i_findings` stays a clean Category I record.
    """
    log_dir = os.path.expanduser("~/live/ralph-trades-v3/logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError as exc:
        print(
            f"signal_parity_jsonl: cannot create {log_dir}: {exc}",
            file=sys.stderr,
        )
        return None

    path = os.path.join(log_dir, "signal_parity.jsonl")
    payload = {
        "audit_date": target_date.isoformat(),
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signal_parity": [
            {
                "strategy_id": r["strategy_id"],
                "is_bench": r["is_bench"],
                # #2103 — additive: seat was disabled for the whole session.
                "disabled_all_session": bool(r.get("disabled_all_session", False)),
                # #2203 — additive: enabled seat the executor never loads.
                "entry_ineligible": bool(r.get("entry_ineligible", False)),
                "top_gate": r.get("top_gate"),
                "matched": r["matched"],
                "emitted_but_not_executed": r["emitted_but_not_executed"],
                "expected_but_not_emitted": r["expected_but_not_emitted"],
                # #586 review MEDIUM — the EXPECTED-MISS subtraction must be
                # auditable in the sidecar: the raw gap and how many signals were
                # subtracted as late-bucket discards (raw - late = reported).
                "expected_but_not_emitted_raw": r.get(
                    "expected_but_not_emitted_raw", r["expected_but_not_emitted"]
                ),
                "late_bucket_skips": r.get("late_bucket_skips", 0),
                "stale_move_rejects": r.get("stale_move_rejects", 0),
                "position_cap_declines": r.get("position_cap_declines", 0),
                "position_cap_applied": r.get("position_cap_applied", 0),
                "entry_gate_expected_misses": r.get("entry_gate_expected_misses") or {},
                "entry_gate_candidate_misses": r.get("entry_gate_candidate_misses") or {},
                "entry_gate_attribution_receipts": r.get("entry_gate_attribution_receipts") or [],
                "entry_gate_halt_evidence": r.get("entry_gate_halt_evidence") or {},
                # #1503 — transport attribution must be reconstructable from the
                # sidecar alone: what was observed, what was proven fill-less,
                # and whether that demoted the emit gap out of Category I.
                "order_outcome_unknown": r.get("order_outcome_unknown", 0),
                "order_outcome_unknown_discarded": r.get(
                    "order_outcome_unknown_discarded", 0
                ),
                "emitted_gap_outcome_unknown": bool(
                    r.get("emitted_gap_outcome_unknown", False)
                ),
                "signals_emitted_today": r["signals_emitted_today"],
                "signals_executed_today": r["signals_executed_today"],
                "backtest_signals_today": r["backtest_signals_today"],
                "historical_policy_vetoes": r.get("historical_policy_vetoes") or {},
                # #315 BLOCKER 4: tri-state freshness — surfaces 'unknown'
                # so operators see parquet-probe failures rather than
                # silently inheriting "stale → HARD gate closed".
                "data_freshness": r.get("data_freshness", "stale"),
                "data_fresh_reason": r.get("data_fresh_reason"),
                "firm_floor_blocks": r.get("firm_floor_blocks") or [],
            }
            for r in records
        ],
        "suppression_gates_fired": {
            str(r["strategy_id"]): r["suppression_gates_fired"]
            for r in records
            if r["suppression_gates_fired"]
        },
        "category_i_findings": findings,
        # #581 — risk-gate-demoted findings (Category I → D_RISK_GATE).
        "demoted_to_risk_gate": demoted_findings or [],
    }
    line = json.dumps(payload, separators=(",", ":"), default=str)
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        print(
            f"signal_parity_jsonl: write failed at {path}: {exc}",
            file=sys.stderr,
        )
        return None
    return path


def _resolve_telegram_creds(caller_label: str) -> tuple[str, str] | None:
    """Resolve TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID with loud-on-empty +
    loud-on-placeholder defenses. Returns (token, chat_id) or None.

    Shared by send_hard_telegram_alert and send_daily_signal_parity_summary
    so the placeholder-refusal logic (#285 / FU-2026-05-DORA-TELEGRAM-CREDS)
    is consistent across both Telegram paths.
    """
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        print(
            f"{caller_label}: TELEGRAM_BOT_TOKEN/CHAT_ID missing — "
            "skipping Telegram dispatch (findings still in stdout + jsonl).",
            file=sys.stderr,
        )
        return None
    if "your_" in bot_token.lower() or "placeholder" in bot_token.lower():
        print(
            f"{caller_label}: TELEGRAM_BOT_TOKEN looks like a placeholder "
            f"({bot_token[:10]}…) — refusing to POST. Set real creds in dora .env.",
            file=sys.stderr,
        )
        return None
    return bot_token, chat_id


def _post_telegram_loud(
    bot_token: str,
    chat_id: str,
    text_body: str,
    caller_label: str,
    transport: object | None = None,
) -> bool:
    """Dispatch through shared notify() with loud delivery-failure handling.

    ``transport`` is a deprecated compatibility argument and is intentionally
    ignored: the shared notifier owns Telegram transport selection and response
    handling. Returns True only when notify() confirms delivery.
    """
    alert_type = (
        "post_market_audit_daily_signal_parity_summary"
        if caller_label == "send_daily_signal_parity_summary"
        else "post_market_audit_signal_parity_hard"
    )
    severity = "DIGEST" if alert_type.endswith("summary") else "CRITICAL"
    date_match = re.search(r"\d{4}-\d{2}-\d{2}", text_body)
    subject_id = date_match.group(0) if date_match else "-"
    try:
        delivered = notify(
            alert_type,
            subject_id,
            severity,
            text_body,
            source="scripts/post_market_audit.py",
            parse_mode=None,
            timeout=15,
        )
        if delivered:
            return True
        print(
            f"{caller_label}: notifier delivery failed while dispatching "
            f"{alert_type} via shared notify()",
            file=sys.stderr,
        )
        return False
    except Exception as exc:
        print(
            f"{caller_label}: POST failed: {exc!s}",
            file=sys.stderr,
        )
        return False


def send_daily_signal_parity_summary(
    parity_records: list[dict],
    target_date,
    transport=None,
) -> bool:
    """Fire the daily signal-parity Telegram summary on EVERY non-bench-only
    audit run (issue #322 MEDIUM 2).

    Pre-fix, the audit only emitted Telegram traffic when
    `expected_but_not_emitted >= 1` triggered the HARD alert. Operators
    saw nothing on normal days — the new audit dimension was invisible
    during steady-state.

    Post-fix, on EVERY run with at least one non-bench strategy, emit:
        🎯 Signal parity: <matched>/<emitted>/<backtest> (gates: <top-gate>=<count>)

    Bench-only days (the entire enabled roster is on bench seats) skip the
    dispatch — bench fills are paper-trade observability with no fidelity
    obligation, so a daily ping would be noise.

    Loud on failure — returns False when the shared notifier rejects or
    raises during delivery.
    """
    non_bench = [r for r in parity_records if not r.get("is_bench")]
    if not non_bench:
        # Bench-only or empty roster — no daily summary. Surface to stdout
        # so operators see why no Telegram fired.
        print(
            "send_daily_signal_parity_summary: bench-only or empty roster — "
            "skipping daily Telegram summary.",
            file=sys.stderr,
        )
        return False

    matched = sum(r["matched"] for r in non_bench)
    emitted = sum(r["signals_emitted_today"] for r in non_bench)
    backtest_total = sum(
        r["backtest_signals_today"] for r in non_bench
        if isinstance(r["backtest_signals_today"], int)
    )
    # When no strategy had a backtest count (log-based mode, no --run-backtests)
    # render '-' rather than '0' so operators don't read it as "backtest produced
    # zero signals" — that's an unknown, not a zero.
    bt_known = any(
        isinstance(r["backtest_signals_today"], int) for r in non_bench
    )
    backtest_cell = str(backtest_total) if bt_known else "-"

    # Aggregate top-gate counts across all non-bench strategies. Pick the
    # gate that fired most across the cohort; if no gates fired, omit the
    # parenthetical so the line stays short.
    gate_totals: dict[str, int] = defaultdict(int)
    for r in non_bench:
        for gate_name, gate_count in (r.get("suppression_gates_fired") or {}).items():
            gate_totals[gate_name] += int(gate_count)

    if gate_totals:
        top_gate, top_count = max(gate_totals.items(), key=lambda kv: kv[1])
        gate_cell = f" (gates: {top_gate}={top_count})"
    else:
        gate_cell = ""
    # #969 — chronic firm-floor suffix; "" on clean/transient days.
    ff_suffix = _firm_floor_chronic_summary_suffix(parity_records)

    summary_line = (
        f"🎯 Signal parity: {matched}/{emitted}/{backtest_cell}{gate_cell}{ff_suffix}"
    )
    text_body = (
        f"POST-MARKET AUDIT — {target_date.isoformat()}\n{summary_line}"
    )

    creds = _resolve_telegram_creds("send_daily_signal_parity_summary")
    if creds is None:
        return False
    bot_token, chat_id = creds

    return _post_telegram_loud(
        bot_token, chat_id, text_body,
        "send_daily_signal_parity_summary",
        transport=transport,
    )


def build_suspect_pnl_line(pos_map) -> str | None:
    """#571 Ask #3b — separate stale-fill phantom P&L from legit P&L.

    A frozen-NT-feed round-trip (flagged by the #564/#570 detector via
    ``live_positions.entry_suspect``) books phantom profit — the 2026-06-10 GC
    incident reported +$9,724 while the real Apex follower LOST ~$920. Reporting
    the day's ``Total live P&L`` unqualified launders that phantom as profit.

    Returns a one-line breakout separating suspect P&L (to EXCLUDE) from the
    clean remainder, or ``None`` when no position this run is entry_suspect
    (so the byte-output of a clean day is unchanged). Pure over ``pos_map``
    (``{sid: [trade_dict, ...]}``) for direct unit testing.
    """
    suspect = [t for v in pos_map.values() for t in v if t.get("entry_suspect")]
    if not suspect:
        return None
    suspect_pnl = sum(t["pnl"] for t in suspect)
    total_pnl = sum(t["pnl"] for v in pos_map.values() for t in v)
    clean_pnl = total_pnl - suspect_pnl
    return (
        f"⚠️  Suspect-fill P&L (entry_suspect, stale NT feed #564/#571): "
        f"${suspect_pnl:,.2f} across {len(suspect)} position(s) — EXCLUDE from "
        f"legit; clean P&L ${clean_pnl:,.2f}"
    )


def _firm_floor_chronic_summary_suffix(parity_records: list[dict]) -> str:
    """#969 — optional chronic-firm-floor suffix for the daily Telegram
    summary. Returns "" when no chronic block exists so clean/transient
    output is byte-identical to pre-#969 builds. When at least one
    chronic block exists, renders `(firm-floor chronic: <N> strategy/reason;
    longest sid=<id> reason=<gate> duration=<X>s)`. The "longest" entry
    names strategy/reason/duration from a single Telegram line
    (#969 acceptance criterion). Deterministic on ties (sid, reason)."""
    chronic: list[tuple[int, dict]] = []
    for r in parity_records:
        if r.get("is_bench"):
            continue
        if _loud_firm_floor_config_gate(r.get("suppression_gates_fired")):
            continue
        sid = r.get("strategy_id")
        for entry in (r.get("firm_floor_blocks") or []):
            if entry.get("chronic"):
                chronic.append((sid, entry))
    if not chronic:
        return ""
    # Deterministic: longest span wins; tiebreak by (sid, reason).
    chosen_sid, chosen_entry = max(
        chronic,
        key=lambda item: (
            float(item[1].get("span_secs", 0.0)),
            int(item[0]) if item[0] is not None else -1,
            str(item[1].get("reason", "")),
        ),
    )
    span_secs = float(chosen_entry.get("span_secs", 0.0))
    return (
        f" (firm-floor chronic: {len(chronic)} strategy/reason; "
        f"longest sid={chosen_sid} "
        f"reason={chosen_entry.get('reason', '')} "
        f"duration={span_secs:.0f}s)"
    )


def build_daily_signal_parity_summary_line(parity_records: list[dict]) -> str | None:
    """Pure-function variant of the daily summary line — returns the
    `🎯 Signal parity: ...` string for non-bench-only runs, or None for
    bench-only / empty rosters. Exposed for callers (live-trading-check.sh
    wrapper, tests) that want to inject the line into an existing
    Telegram payload rather than dispatch a separate message.
    """
    non_bench = [r for r in parity_records if not r.get("is_bench")]
    if not non_bench:
        return None

    matched = sum(r["matched"] for r in non_bench)
    emitted = sum(r["signals_emitted_today"] for r in non_bench)
    backtest_total = sum(
        r["backtest_signals_today"] for r in non_bench
        if isinstance(r["backtest_signals_today"], int)
    )
    bt_known = any(
        isinstance(r["backtest_signals_today"], int) for r in non_bench
    )
    backtest_cell = str(backtest_total) if bt_known else "-"

    gate_totals: dict[str, int] = defaultdict(int)
    for r in non_bench:
        for gate_name, gate_count in (r.get("suppression_gates_fired") or {}).items():
            gate_totals[gate_name] += int(gate_count)

    if gate_totals:
        top_gate, top_count = max(gate_totals.items(), key=lambda kv: kv[1])
        gate_cell = f" (gates: {top_gate}={top_count})"
    else:
        gate_cell = ""
    # #969 — chronic firm-floor suffix (shared with send_daily_…_summary).
    ff_suffix = _firm_floor_chronic_summary_suffix(parity_records)

    return f"🎯 Signal parity: {matched}/{emitted}/{backtest_cell}{gate_cell}{ff_suffix}"


def send_hard_telegram_alert(
    findings: list[dict],
    target_date,
    transport=None,
) -> bool:
    """Fire a HARD Telegram alert for unexplained Category I findings.

    Loud on failure — fails the audit run when the shared notifier rejects
    or raises during delivery so silent suppression of HARD alerts cannot
    accumulate (feedback_curl_silent_telegram_failure.md). Returns True iff
    notify() acknowledges the message.
    """
    hard = [f for f in findings if f["subkind"] == "expected_but_not_emitted"]
    if not hard:
        return False

    creds = _resolve_telegram_creds("send_hard_telegram_alert")
    if creds is None:
        return False
    bot_token, chat_id = creds

    parts = [f"⚠️ HARD — POST-MARKET AUDIT — {target_date.isoformat()}"]
    for f in hard:
        parts.append(
            f"Strategy {f['strategy_id']}: live engine missed {f['count']} "
            f"signal(s) backtest saw. {f['detail']}"
        )
    text_body = "\n".join(parts)

    return _post_telegram_loud(
        bot_token, chat_id, text_body,
        "send_hard_telegram_alert",
        transport=transport,
    )


def _evidence_strategy_context(strategy) -> dict:
    """Extract the exact seat identity needed by the immutable evidence contract."""
    params = json.loads(strategy[3])
    try:
        from src.strategies import get_strategy
        slippage_tier = getattr(get_strategy(strategy[1]), "slippage_tier", "standard") or "standard"
    except Exception as exc:
        raise RuntimeError(
            f"cannot resolve canonical slippage tier for evidence seat {strategy[0]}"
        ) from exc
    if params.get("sl_ticks") is None:
        raise RuntimeError(f"cannot pin evidence fingerprint: seat {strategy[0]} has no sl_ticks")
    if len(strategy) < 16 or strategy[13] is None or strategy[15] is None:
        raise RuntimeError(f"cannot pin evidence identity: incomplete strategy row for seat {strategy[0]}")
    return {
        "seat_id": strategy[0],
        "winner_id": strategy[13],
        "winner_run_id": strategy[14],
        "account_id": strategy[15],
        "effective_account": strategy[4],
        "instrument_id": strategy[2],
        "strategy_type_id": strategy[1],
        "contract_size": strategy[5],
        "slippage_tier": slippage_tier,
        "sl_ticks": params["sl_ticks"],
        "session": (
            f"start={strategy[8]};end={strategy[9]};days={strategy[10]};"
            f"timeframe={params.get('base_timeframe', '1m')}"
        ),
        "parameters": params,
    }


def _evidence_rows_for_strategy(strategy, positions, orders) -> dict:
    sid = strategy[0]
    return {
        "live_strategy": _evidence_strategy_context(strategy),
        "live_positions": [
            {
                "live_strategy_id": row[0], "quantity": row[1], "avg_entry_price": row[2],
                "realized_pnl": row[3], "opened_at": row[4], "closed_at": row[5],
                "entry_suspect": bool(row[7]), "effective_account": row[8],
                "instrument_id": row[9],
            }
            for row in positions if row[0] == sid
        ],
        "live_orders": [
            {
                "live_strategy_id": row[0], "status": row[1], "error_message": row[2],
                "created_at": row[3], "signal_reason": row[4],
                "effective_account": row[5], "instrument_id": row[6],
            }
            for row in orders if row[0] == sid
        ],
    }


def _candidate_evidence_gap_flags(item: dict, category: str) -> list[str]:
    flags = ["linked_issue_numbers_unavailable", "repair_attempts_unavailable"]
    if item.get("bt_entries") is None:
        flags.append("counterfactual_not_available_in_log_based_or_reconciliation_finding")
    if category.startswith("F_BUG_") and category in {
        "F_BUG_PHANTOM_DB_FILL", "F_BUG_RACE_FILL_MISS", "F_BUG_ACCOUNT_COLLISION"
    }:
        flags.append("nt_csv_reconciliation_has_no_strategy_backtest_replay")
    return flags


def emit_execution_fidelity_evidence_bundles(
    *, target_date: date, categories: dict, nt_findings: list[dict], strats: list,
    positions: list, orders: list, log_info: dict, copy_trade_records: list[dict],
    crosstrade_rejections: dict,
) -> list[tuple[str, bool]]:
    """Persist candidate receipts from this audit only; classification remains upstream."""
    candidates: list[tuple[str, dict, dict | None]] = []
    skipped = 0
    for category, items in categories.items():
        if category not in fidelity_evidence.CANDIDATE_CATEGORIES:
            continue
        for item in items:
            candidates.append((category, item, None))

    strategies_by_id = {int(strategy[0]): strategy for strategy in strats}
    for nt_finding in nt_findings:
        category = nt_finding.get("kind")
        if category not in fidelity_evidence.CANDIDATE_CATEGORIES:
            continue
        candidate_sids = nt_finding.get("strategy_ids") or [nt_finding.get("strategy_id")]
        for sid in candidate_sids:
            try:
                strategy = strategies_by_id.get(int(sid)) if sid is not None else None
                if strategy is None:
                    raise RuntimeError(f"cannot persist {category} evidence without a resolved strategy ID")
                candidates.append((category, {
                    "id": int(sid), "type": strategy[1], "instr": strategy[2], "account": strategy[4],
                    "bt_entries": None, "live_trades": [], "explanation": nt_finding.get("detail", ""),
                    "nt_finding": nt_finding,
                }, nt_finding))
            except Exception:  # noqa: BLE001 — malformed evidence must not drop the batch
                skipped += 1
                continue

    if not candidates:
        if skipped:
            print(f"EXECUTION_FIDELITY_EVIDENCE_SKIPPED={skipped}")
        return []

    repo_root = os.path.dirname(SCRIPT_DIR)
    source_versions = fidelity_evidence.pinned_source_versions(repo_root)
    audit_run_id = os.getenv("RALPH_POST_MARKET_AUDIT_RUN_ID", "").strip() or (
        f"post-market-audit:{target_date.isoformat()}:{source_versions['executor_git_sha']}"
    )
    copy_by_seat = defaultdict(list)
    for record in copy_trade_records:
        if record.get("live_strategy_id") is not None:
            copy_by_seat[int(record["live_strategy_id"])].append(record)

    persisted: list[tuple[str, bool]] = []
    db = SyncSessionLocal()
    try:
        for category, item, nt_finding in candidates:
            try:
                sid = int(item["id"])
                strategy = strategies_by_id.get(sid)
                if strategy is None:
                    raise RuntimeError(f"cannot persist {category} evidence without strategy {sid}")
                context = _evidence_strategy_context(strategy)
                referenced_rows = _evidence_rows_for_strategy(strategy, positions, orders)
                referenced_rows["nt_reconciliation"] = nt_finding or {}
                referenced_rows["copy_trade_reconciliation"] = copy_by_seat.get(sid, [])
                referenced_rows["crosstrade_rejections"] = crosstrade_rejections.get(
                    context["effective_account"], []
                )
                referenced_rows["winner_run_id"] = context["winner_run_id"]
                counterfactual = {
                    "backtest_signal_entries": item.get("bt_entries") or [],
                    "signal_adapter": context["parameters"].get("base_timeframe", "1m"),
                    "status": "available" if item.get("bt_entries") is not None else "not_available",
                }
                live_timeline = {
                    "live_signals_and_gates": {
                        key: value for key, value in log_info.items()
                        if key.startswith(("ct_", "signal_", "risk_", "orphan_", "reconc"))
                    },
                    "orders": referenced_rows["live_orders"],
                    "positions": referenced_rows["live_positions"],
                    "nt_fills_and_reconciliation": nt_finding or {},
                }
                base_kwargs = {
                    "audit_date": target_date,
                    "audit_run_ids": {
                        "post_market_audit": audit_run_id,
                        "winner_run_id": str(context["winner_run_id"]),
                    },
                    "category": category,
                    "strategy": context,
                    "counterfactual": counterfactual,
                    "live_timeline": live_timeline,
                    "referenced_rows": referenced_rows,
                    "source_versions": source_versions,
                    "expected_vs_observed": {
                        "expected": "backtest counterfactual and live execution/reconciliation agree",
                        "observed": item.get("explanation", ""),
                    },
                    "confidence": "medium" if item.get("bt_entries") is None else "high",
                    "evidence_gap_flags": _candidate_evidence_gap_flags(item, category),
                }
                # Read prior receipts and append this receipt in one row-scoped
                # transaction; a failed insert leaves no partial evidence state.
                with db.begin():
                    preliminary = fidelity_evidence.build_bundle(**base_kwargs)
                    prior = fidelity_evidence.prior_occurrences(
                        db, preliminary["execution_fingerprint"], category,
                    )
                    base_kwargs["history"] = {
                        "prior_occurrences": prior,
                        "linked_issue_numbers": [],
                        "repair_attempts": [],
                        "deploy_versions": [source_versions["executor_git_sha"]],
                    }
                    bundle = fidelity_evidence.build_bundle(**base_kwargs)
                    persisted.append(fidelity_evidence.persist_bundle(db, bundle))
            except Exception:  # noqa: BLE001 — malformed evidence must not drop the batch
                skipped += 1
                continue
    finally:
        db.close()
    if skipped:
        print(f"EXECUTION_FIDELITY_EVIDENCE_SKIPPED={skipped}")
    return persisted


def _drift_follower_status(position: Mapping) -> tuple[str, str | None]:
    """Follower-leg attestation from the existing copy-trade parity assignment."""
    if position.get("possible_cross_follower_fills"):
        return "ambiguous", "possible cross-follower fills for the missing residual"
    if position.get("unrecorded_filled_entry_order") is not None:
        return "unresolved", "entry execution row missing (copied-order telemetry only)"
    if position.get("price_frame_divergence"):
        return "unresolved", "source/mirror price-frame divergence"
    if position.get("missing_or_bad_mirror_fills"):
        warnings = "; ".join(str(w) for w in position.get("warnings") or [])
        return "unresolved", "missing or incomplete mirror fills" + (f": {warnings}" if warnings else "")
    return "resolved", None


def build_drift_follower_legs(copy_trade_all_records: list[dict]) -> dict[int, list[dict]]:
    """Map source position_id -> follower legs, reusing copy-trade parity leg selection.

    The G/B split in ``build_copy_trade_parity_records`` can repeat a position in
    two records; each (position, mirror account) leg is emitted once.
    """
    legs: dict[int, list[dict]] = defaultdict(list)
    seen: set[tuple[int, str]] = set()
    for record in copy_trade_all_records or []:
        account = str(record.get("mirror_account") or "")
        for position in record.get("positions") or []:
            try:
                position_id = int(position.get("position_id"))
            except (TypeError, ValueError):
                continue
            if (position_id, account) in seen:
                continue
            seen.add((position_id, account))
            status, reason = _drift_follower_status(position)
            legs[position_id].append({
                "account": account,
                "status": status,
                "reason": reason,
                "fills": list(position.get("fills") or []),
            })
    return legs


def _split_legs_by_side(fills: list[dict], quantity) -> tuple[list[dict], list[dict]]:
    """Entry fills share the position's side; opposite-side fills are the exit leg."""
    entry_side = "long" if float(quantity or 0) > 0 else "short"
    entry, exit_ = [], []
    for fill in fills or []:
        side = str(fill.get("side") or "").strip().lower()
        if side == entry_side:
            entry.append(fill)
        elif side in {"long", "short"}:
            exit_.append(fill)
    return entry, exit_


_NT_ORDER_TERMINAL_STATES = frozenset({"filled", "fill", "cancelled", "canceled", "rejected", "reject", "expired"})


def _nt_contract(value) -> str:
    return " ".join(str(value or "").upper().split())


# Original submit or broker-confirmed resting states (prod nt_order_events vocabulary).
_NT_ORDER_ATTESTING_STATES = frozenset({"initialized", "submitted", "accepted", "working"})

# Strategy-parameter key fragments that would mean the stop/target is moved
# after placement (trailing stop, breakeven move, executor-side amendment).
# Audit 2026-10-09 (#1901 D): NO such mechanism exists — engine/src/live has no
# trailing/breakeven bracket management, no strategy declares one, and the NT
# addon never amends brackets. This list fails closed if one is ever added:
# such seats report ``unavailable: managed_bracket`` because the exporter's
# (order_id, state) dedup (RalphFillsExporter.cs, #752) drops repeated
# Working re-emits, so a moved price history can never be attested.
MANAGED_BRACKET_PARAM_FRAGMENTS = (
    "trail", "breakeven", "break_even", "move_stop", "stop_move", "ratchet", "amend_bracket",
)


def strategy_manages_bracket(parameters) -> tuple[bool, str | None]:
    """True when the seat's parameters declare a post-placement bracket modifier."""
    if parameters in (None, ""):
        return False, None
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters)
        except (TypeError, ValueError):
            return True, "strategy parameters unparseable; bracket management cannot be ruled out"
    if not isinstance(parameters, Mapping):
        return True, "strategy parameters malformed; bracket management cannot be ruled out"
    for key, value in parameters.items():
        name = str(key).lower()
        if any(fragment in name for fragment in MANAGED_BRACKET_PARAM_FRAGMENTS):
            if value in (None, False, 0, 0.0, "", "false", "False", "off", "none"):
                continue
            return True, f"strategy parameter {key}={value!r} modifies the bracket after placement"
    return False, None


def _nt_state(event: Mapping) -> str:
    return str(event.get("order_state") or "").strip().lower()


def _is_change_state(state: str) -> bool:
    return any(token in state for token in ("change", "amend", "replace", "modif"))


def _bracket_price(event: Mapping, field: str) -> float | None:
    try:
        price = float(event.get(field))
    except (TypeError, ValueError):
        return None
    # NT reports 0.0 for the unused price field; a non-positive price is never operative.
    return price if math.isfinite(price) and price > 0 else None


def _bracket_event_sort_key(event: Mapping) -> tuple:
    state = _nt_state(event)
    return (
        _ts_naive(event.get("nt_time")),
        1 if state in _NT_ORDER_TERMINAL_STATES else 0,
        state,
        str(event.get("stop_price")),
        str(event.get("limit_price")),
    )


def intended_exit_from_brackets(position: Mapping, exit_fills: list[dict],
                                bracket_events_by_order: Mapping[str, list[dict]],
                                *, window_start=None) -> dict:
    """Intended exit price from the position's own bracket order, scoped to its lifetime.

    NinjaTrader order ids are recycled, so the bare id is not an identity. An
    event is admitted only when ALL hold (#1901 review, PR #2172):

    * same account as the master exit fills (and the position's effective
      account when known) — nt_order_events has no connection/session column,
      so account + contract + lifetime is the strongest scope available;
    * same traded contract as the exit fills, when the event carries one;
    * inside the position's own lifetime: at/after ``window_start`` (the entry
      order submit, else ``opened_at``) and at/before the last exit fill.

    Attested-only rule (Sol review r3): the intended price counts only when
    (a) the lifetime carries exactly one price, present on an original-submit
    or broker-confirmed accepted/working event, with NO change/amend/replace
    event of any kind (pending or confirmed); (b) the seat declares no bracket
    modifier (else ``unavailable: managed_bracket``); (c) no same-timestamp
    events disagree on price. That single price applies to every partial fill
    of the exit. More than one lifetime, or any other gap, is ``unresolved``:
    excluded from drift, counted in coverage. Never the nearest/latest event.
    """
    def _result(status, price, kind, reason, **extra):
        return {"status": status, "price": price, "kind": kind, "reason": reason, **extra}

    if not exit_fills:
        return _result("unavailable", None, None, "no master exit fill")
    stop_id = str(position.get("stop_order_id") or "").strip()
    target_id = str(position.get("take_profit_order_id") or "").strip()
    order_ids = {str(f.get("order_id") or "").strip() for f in exit_fills}
    if "" in order_ids or len(order_ids) != 1:
        return _result("unavailable", None, "other",
                       "exit fills span multiple or unidentified orders; no single intended exit price")
    order_id = next(iter(order_ids))
    if order_id == stop_id:
        kind, field = "stop", "stop_price"
    elif order_id == target_id:
        kind, field = "target", "limit_price"
    else:
        return _result("unavailable", None, "other",
                       "non-bracket exit (not the position's stop/target order); "
                       "no intended exit price recorded")

    fill_accounts = {str(f.get("account") or "").strip() for f in exit_fills}
    position_account = str(position.get("effective_account") or "").strip()
    if "" in fill_accounts or len(fill_accounts) != 1:
        return _result("unresolved", None, kind, "exit fills do not identify a single source account")
    account = next(iter(fill_accounts))
    if position_account and position_account != account:
        return _result("unresolved", None, kind,
                       f"exit fill account {account} differs from position account {position_account}")
    contracts = {_nt_contract(f.get("instrument")) for f in exit_fills} - {""}
    if len(contracts) > 1:
        return _result("unresolved", None, kind, "exit fills span more than one contract")
    contract = next(iter(contracts), None)

    managed, managed_reason = strategy_manages_bracket(position.get("strategy_parameters"))
    if managed:
        return _result("unavailable", None, kind, f"managed_bracket: {managed_reason}")

    last_exit = max(_ts_naive(f.get("nt_time")) for f in exit_fills)
    start = window_start if window_start is not None else position.get("opened_at")
    if start is None:
        return _result("unresolved", None, kind, "order lifetime start unknown (no submit or open time)")
    start = _ts_naive(start)

    scoped = []
    for event in bracket_events_by_order.get(order_id, []):
        if str(event.get("account") or "").strip() != account:
            continue
        event_contract = _nt_contract(event.get("instrument"))
        if contract and event_contract and event_contract != contract:
            continue
        event_ts = _ts_naive(event.get("nt_time"))
        if event_ts < start or event_ts > last_exit:
            continue
        scoped.append(event)
    # Deterministic order: input order never decides anything. Within one
    # timestamp a terminal state sorts last, then by state name and price.
    scoped.sort(key=_bracket_event_sort_key)

    lifetimes = 0
    open_lifetime = False
    for event in scoped:
        if not open_lifetime:
            lifetimes += 1
            open_lifetime = True
        if _nt_state(event) in _NT_ORDER_TERMINAL_STATES:
            open_lifetime = False
    if lifetimes > 1:
        return _result("unresolved", None, kind,
                       f"{lifetimes} order lifetimes for recycled order id {order_id} on {account} "
                       "within the position window; intended exit is ambiguous")
    if not scoped:
        return _result("unavailable", None, kind,
                       f"no {account} nt_order_events for the {kind} order within the position lifetime")

    # (a) any change/amend/replace — pending OR confirmed — makes the operative
    # price unattestable: the exporter dedups (order_id, state), so post-change
    # Working/Accepted re-emits never arrive.
    changes = sorted({_nt_state(e) for e in scoped if _is_change_state(_nt_state(e))})
    if changes:
        return _result("unresolved", None, kind,
                       f"order amended ({', '.join(changes)}); exporter dedup makes the operative "
                       "price unattestable")

    priced = [(e, _bracket_price(e, field)) for e in scoped]
    priced = [(e, p) for e, p in priced if p is not None]
    # (c) same-timestamp events disagreeing on price are a conflict, whatever their order.
    by_time: dict = defaultdict(set)
    for event, price in priced:
        by_time[_ts_naive(event.get("nt_time"))].add(price)
    if any(len(prices) > 1 for prices in by_time.values()):
        return _result("unresolved", None, kind,
                       f"conflicting {field} values at the same timestamp")
    distinct = {price for _, price in priced}
    if len(distinct) > 1:
        return _result("unresolved", None, kind,
                       f"{len(distinct)} distinct {field} values in one order lifetime without a "
                       "recorded change; not attestable")
    attested = [p for e, p in priced if _nt_state(e) in _NT_ORDER_ATTESTING_STATES]
    if not attested:
        return _result("unresolved", None, kind,
                       f"no original-submit or broker-confirmed accepted/working {field}")
    # Exactly one price for the whole lifetime: every partial fill uses it.
    return _result("resolved", attested[0], kind, None, order_id=order_id, account=account,
                   basis="single attested price for the order lifetime (submit/confirmed state)")


def load_execution_drift_trades(db, target_date: date, strategy_ids, bench_strategy_ids,
                                copy_trade_all_records: list[dict]) -> list[dict]:
    """Read-only: normalized trades for ``execution_fill_drift`` (#1901 D).

    Every link is a durable identifier: nt_executions.matched_position_id /
    matched_order_id, live_orders.decision_fingerprint, and the position's own
    stop/target order ids. Follower legs reuse the copy-trade parity assignment.
    """
    start_dt, end_dt = (value.replace(tzinfo=None) for value in _mt_business_day_utc_range(target_date))
    sids = sorted({int(sid) for sid in strategy_ids})
    if not sids:
        return []
    position_rows = db.execute(text("""
        SELECT lp.id, lp.live_strategy_id, lp.quantity, lp.opened_at, lp.closed_at,
               lp.realized_pnl,
               COALESCE(NULLIF(BTRIM(lp.contract_symbol), ''), w.instrument_id) AS instrument,
               lp.stop_order_id, lp.take_profit_order_id,
               COALESCE(NULLIF(BTRIM(lp.effective_account), ''),
                        sa.broker_account_name, sa.name) AS effective_account,
               w.parameters::text AS strategy_parameters
        FROM live_positions lp
        LEFT JOIN live_strategies ls ON lp.live_strategy_id = ls.id
        LEFT JOIN winners w ON ls.winner_id = w.id
        LEFT JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE lp.opened_at >= :start AND lp.opened_at < :end_dt
          AND lp.live_strategy_id IN :sids
        ORDER BY lp.live_strategy_id, lp.opened_at, lp.id
    """).bindparams(bindparam("sids", expanding=True)),
        {"start": start_dt, "end_dt": end_dt, "sids": sids}).fetchall()
    positions = [
        {"position_id": int(r[0]), "strategy_id": int(r[1]), "quantity": r[2],
         "opened_at": r[3], "closed_at": r[4], "realized_pnl": r[5], "instrument": r[6],
         "stop_order_id": r[7], "take_profit_order_id": r[8], "effective_account": r[9],
         "strategy_parameters": r[10] if len(r) > 10 else None}
        for r in position_rows
    ]
    if not positions:
        return []
    position_ids = [p["position_id"] for p in positions]
    fill_rows = db.execute(text("""
        SELECT id, execution_id, native_execution_id, account, instrument, side, quantity,
               price, nt_time, matched_order_id, order_id, classification, matched_position_id
        FROM nt_executions
        WHERE matched_position_id IN :position_ids
          AND COALESCE(classification, '') <> 'mirror'
        ORDER BY nt_time, id
    """).bindparams(bindparam("position_ids", expanding=True)),
        {"position_ids": position_ids}).fetchall()
    fills_by_position: dict[int, list[dict]] = defaultdict(list)
    for r in fill_rows:
        fills_by_position[int(r[12])].append({
            "id": r[0], "execution_id": r[1], "native_execution_id": r[2], "account": r[3],
            "instrument": r[4], "side": r[5], "quantity": r[6], "price": r[7], "nt_time": r[8],
            "matched_order_id": r[9], "order_id": r[10], "classification": r[11],
        })
    order_ids = sorted({
        int(f["matched_order_id"]) for fills in fills_by_position.values() for f in fills
        if f.get("matched_order_id") is not None
    })
    orders_by_id: dict[int, dict] = {}
    if order_ids:
        order_rows = db.execute(text("""
            SELECT id, created_at, decision_fingerprint, action, order_type, quantity,
                   live_strategy_id
            FROM live_orders WHERE id IN :order_ids
        """).bindparams(bindparam("order_ids", expanding=True)), {"order_ids": order_ids}).fetchall()
        for r in order_rows:
            orders_by_id[int(r[0])] = {
                "id": int(r[0]), "created_at": r[1],
                "decision_fingerprint": str(r[2]).strip() if r[2] else None,
                "action": r[3], "order_type": r[4], "quantity": r[5],
                "live_strategy_id": int(r[6]) if r[6] is not None else None,
            }
    fingerprints = sorted({
        o["decision_fingerprint"] for o in orders_by_id.values() if o["decision_fingerprint"]
    })
    # Receipts are scoped by (strategy, fingerprint), never the bare fingerprint.
    decisions_by_strategy_fingerprint: dict[tuple[int, str], list[dict]] = defaultdict(list)
    if fingerprints:
        decision_rows = db.execute(text("""
            SELECT decision_fingerprint, candidate_time, action, live_strategy_id
            FROM live_signal_decisions WHERE decision_fingerprint IN :fps
            ORDER BY id
        """).bindparams(bindparam("fps", expanding=True)), {"fps": fingerprints}).fetchall()
        for r in decision_rows:
            if r[3] is None:
                continue
            decisions_by_strategy_fingerprint[(int(r[3]), str(r[0]).strip())].append(
                {"candidate_time": r[1], "action": r[2]}
            )
    bracket_ids = sorted({
        str(value).strip() for p in positions
        for value in (p["stop_order_id"], p["take_profit_order_id"])
        if value and str(value).strip()
    })
    bracket_accounts = sorted({
        str(f.get("account")).strip() for fills in fills_by_position.values() for f in fills
        if f.get("account") and str(f.get("account")).strip()
    } | {
        str(p["effective_account"]).strip() for p in positions
        if p.get("effective_account") and str(p["effective_account"]).strip()
    })
    bracket_events: dict[str, list[dict]] = defaultdict(list)
    if bracket_ids and bracket_accounts:
        # NT order ids recycle: account/contract/lifetime scoping is enforced
        # per position in intended_exit_from_brackets; the account filter here
        # only bounds the read.
        event_rows = db.execute(text("""
            SELECT order_id, stop_price, limit_price, nt_time, order_state, account, instrument
            FROM nt_order_events
            WHERE order_id IN :ids AND account IN :accounts
        """).bindparams(
            bindparam("ids", expanding=True), bindparam("accounts", expanding=True)
        ), {"ids": bracket_ids, "accounts": bracket_accounts}).fetchall()
        for r in event_rows:
            bracket_events[str(r[0]).strip()].append({
                "stop_price": r[1], "limit_price": r[2], "nt_time": r[3], "order_state": r[4],
                "account": r[5], "instrument": r[6],
            })

    follower_legs = build_drift_follower_legs(copy_trade_all_records)
    bench = {int(sid) for sid in bench_strategy_ids or set()}
    trades = []
    for position in positions:
        qty = float(position["quantity"] or 0)
        entry_fills, exit_fills = _split_legs_by_side(
            fills_by_position.get(position["position_id"], []), qty
        )
        followers = []
        for leg in follower_legs.get(position["position_id"], []):
            f_entry, f_exit = _split_legs_by_side(leg["fills"], qty)
            followers.append({"account": leg["account"], "status": leg["status"],
                              "reason": leg["reason"], "entry_fills": f_entry,
                              "exit_fills": f_exit})
        sid = position["strategy_id"]
        # Entry-side ids are scoped to this position's strategy: an order or
        # receipt belonging to another strategy is never borrowed.
        linked_order_ids = {
            int(f["matched_order_id"]) for f in entry_fills
            if f.get("matched_order_id") not in (None, "")
        }
        foreign = sorted(
            oid for oid in linked_order_ids
            if oid in orders_by_id and orders_by_id[oid].get("live_strategy_id") != sid
        )
        strategy_orders = {
            oid: order for oid, order in orders_by_id.items()
            if order.get("live_strategy_id") == sid
        }
        strategy_decisions = {
            fp: rows for (row_sid, fp), rows in decisions_by_strategy_fingerprint.items()
            if row_sid == sid
        }
        chain = fill_drift.resolve_entry_chain(entry_fills, strategy_orders, strategy_decisions)
        if foreign:
            chain = {**chain, "status": "unresolved",
                     "reason": f"matched live_orders {foreign} belong to another strategy"}
        trades.append({
            "strategy_id": sid,
            "position_id": position["position_id"],
            "side": "long" if qty > 0 else "short" if qty < 0 else "",
            "quantity": abs(qty),
            "instrument_root": _copy_trade_instrument_root(position["instrument"]),
            "realized_pnl": position["realized_pnl"],
            "is_bench": sid in bench,
            "entry_chain": chain,
            "master_entry_fills": entry_fills,
            "master_exit_fills": exit_fills,
            "intended_exit": intended_exit_from_brackets(
                position, exit_fills, bracket_events,
                window_start=chain.get("submit_time") or position.get("opened_at"),
            ),
            "followers": followers,
        })
    return trades


def build_drift_reference_by_strategy(strategy_ids, *, run_backtests: bool, bt_entry_map: Mapping,
                                      reference_entries_by_sid: Mapping,
                                      source_degradation_by_strategy: Mapping) -> dict[int, dict]:
    """Reference signals per strategy: the audit's post-filter BT entries + reference price."""
    out: dict[int, dict] = {}
    for sid in sorted({int(s) for s in strategy_ids}):
        if not run_backtests:
            out[sid] = {"status": "unavailable",
                        "reason": "backtests not run (--run-backtests absent)", "entries": []}
            continue
        if sid in (source_degradation_by_strategy or {}):
            out[sid] = {"status": "unavailable",
                        "reason": f"exact live-bar source degraded: {source_degradation_by_strategy[sid]}",
                        "entries": []}
            continue
        if sid not in (bt_entry_map or {}):
            out[sid] = {"status": "unavailable",
                        "reason": "no backtest signal entries for strategy", "entries": []}
            continue
        prices = {
            (_ts_naive(item["time"]), item["action"]): item
            for item in reference_entries_by_sid.get(sid) or []
        }
        entries = []
        for entry in bt_entry_map[sid] or []:
            priced = prices.get((_ts_naive(entry["time"]), entry["action"])) or {}
            entries.append({
                "time": entry["time"], "action": entry["action"],
                "reference_price": priced.get("reference_price"),
                "reference_time": priced.get("reference_time"),
            })
        out[sid] = {"status": "available", "reason": None, "entries": entries}
    return out


def write_execution_drift_jsonl(report: Mapping, target_date) -> str | None:
    """Append one structured line per run (summary + per-trade rows). Loud on failure."""
    log_dir = os.path.expanduser("~/live/ralph-trades-v3/logs")
    path = os.path.join(log_dir, "execution_drift.jsonl")
    payload = {
        "audit_date": target_date.isoformat(),
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **fill_drift.execution_drift_summary_payload(report),
        "trades": report.get("trades") or [],
    }
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")
    except OSError as exc:
        print(f"execution_drift_jsonl: write failed at {path}: {exc}", file=sys.stderr)
        return None
    return path


def run_execution_drift_section(*, target_date, strats, bench_strategy_ids, copy_trade_all_records,
                                run_backtests: bool, bt_entry_map, reference_entries_by_sid,
                                source_degradation_by_strategy, write_jsonl: bool = True) -> dict | None:
    """Print the #1901 D section and its structured summary line; never raises.

    ``AUDIT_EXECUTION_DRIFT_SUMMARY=`` is a new, additive marker: no wrapper
    parses it, and AUDIT_VERDICT / AUDIT_CAT_F_COUNT are untouched.
    """
    try:
        strategy_ids = [int(s[0]) for s in strats]
        db = SyncSessionLocal()
        try:
            trades = load_execution_drift_trades(
                db, target_date, strategy_ids, bench_strategy_ids, copy_trade_all_records
            )
        finally:
            db.close()
        reference = build_drift_reference_by_strategy(
            strategy_ids, run_backtests=run_backtests, bt_entry_map=bt_entry_map,
            reference_entries_by_sid=reference_entries_by_sid,
            source_degradation_by_strategy=source_degradation_by_strategy,
        )
        report = fill_drift.build_execution_drift_report(trades, reference, strategy_ids)
        # Render and serialize fully BEFORE printing, so a render failure can
        # never leave a half-printed section or skip the unavailable marker.
        lines = list(fill_drift.render_execution_drift_lines(report))
        overall = report["overall"]
        summary_line = "AUDIT_EXECUTION_DRIFT_SUMMARY=" + json.dumps({
            "status": "available",
            "decision_parity": overall["decision_parity"]["status"],
            "coverage": overall["coverage"],
            "tolerance_calibration": report["tolerance_calibration"]["status"],
        }, separators=(",", ":"), sort_keys=True, default=str)
    except Exception as exc:  # noqa: BLE001 — observational section must not abort the audit
        _print_execution_drift_unavailable(exc)
        return None
    try:
        for line in lines:
            print(line)
        print(summary_line)
    except Exception as exc:  # noqa: BLE001 — never block AUDIT_VERDICT
        _print_execution_drift_unavailable(exc)
        return None
    if write_jsonl:
        try:
            path = write_execution_drift_jsonl(report, target_date)
        except Exception as exc:  # noqa: BLE001 — sidecar is observational only
            print(f"execution_drift_jsonl: {_format_reader_error('write failed', exc)}", file=sys.stderr)
            path = None
        print(f"  ✓ Execution-drift record appended to {path}" if path
              else "  ⚠ Execution-drift JSONL write FAILED — see stderr")
    return report


def _print_execution_drift_unavailable(exc: BaseException) -> None:
    """Loud, single-line failure + explicit 'coverage unavailable' marker; never raises."""
    try:
        print(f"\n⚠ execution drift section unavailable: {_format_reader_error('error', exc)}")
        print("  EXECUTION DRIFT COVERAGE: unavailable (section failed; no drift or "
              "coverage numbers were produced for this run)")
        print("AUDIT_EXECUTION_DRIFT_SUMMARY=" + json.dumps({"status": "unavailable"}))
    except Exception:  # noqa: BLE001 — stdout itself failing must not escape either
        pass


def main() -> int:
    """Return exit code (0 = clean, non-zero = HARD-alert dispatch failure
    or other downstream silent-failure path the cron wrapper MUST see).

    Cron contract (gotcha #81): the wrapper greps for STARTING/FAILED + a
    non-zero exit. Returning 0 when a HARD alert silently failed to
    dispatch would re-create the V4.1.24-class blind spot. So:
      - exit 0 only when HARD alerts succeeded OR none were due
      - exit 2 when a HARD alert was DUE but dispatch failed (creds
        missing/placeholder, HTTP non-200, network)
    """
    parser = argparse.ArgumentParser(description="PostMarketCheck audit script")
    parser.add_argument("--date", type=str, default=None,
                        help="Audit date YYYY-MM-DD (default: today)")
    parser.add_argument("--run-backtests", action="store_true",
                        help="Run backtest signal generation per strategy for full A/B/C/D/E/F/G/H "
                             "classification. Default: log-based classification only.")
    parser.add_argument("--nt-csv", type=str, default=None,
                        help="Path to a NinjaTrader Grid CSV export. Default: auto-discover newest in ~/live/ninjatrader/backtests/.")
    parser.add_argument("--skip-nt-csv", action="store_true",
                        help="Skip NT CSV cross-reference even if a CSV is available.")
    parser.add_argument("--nt-csv-recheck", action="store_true",
                        help="Issue #784: re-run ONLY the NT CSV cross-reference for the date "
                             "(no backtests). Used by the orchestrator ~2h after the nightly batch "
                             "to upgrade a falsely-AUDIT_CSV_SKIPPED run once the CSV has synced.")
    args = parser.parse_args()

    target_date = date.fromisoformat(args.date) if args.date else date.today()

    # Issue #784: consumer-side CSV re-check. The nightly-batch audit runs its NT
    # CSV cross-reference ~5 min after the close, racing the NT Grid CSV
    # copy+Syncthing (which lands ~10-15 min later) → a clean day is falsely
    # AUDIT_CSV_SKIPPED. THIS path runs from the orchestrator ~2h later when the
    # CSV is present, re-running ONLY the cheap CSV layer (no backtests).
    if args.nt_csv_recheck:
        return run_nt_csv_recheck(target_date, args.nt_csv)

    mode_label = "FULL (backtests)" if args.run_backtests else "LOG-BASED (fast)"

    print("=" * 80)
    print(f"POST-MARKET AUDIT — {target_date}  [{mode_label}]")
    print("=" * 80)

    # Pre-pre-flight: count unique active-strategy instruments so the daily-bars
    # check can use the right threshold instead of the bogus hardcoded 15.
    db_pre0 = SyncSessionLocal()
    try:
        unique_instruments = db_pre0.execute(text(
            "SELECT COUNT(DISTINCT w.instrument_id) FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id WHERE ls.is_enabled = true"
        )).scalar() or 0
    finally:
        db_pre0.close()

    # Preflight
    warnings = check_preflight(target_date, expected_unique_instruments=int(unique_instruments))
    if warnings:
        print("\nPREFLIGHT WARNINGS:")
        for w in warnings:
            print(f"  ⚠ {w}")
    else:
        print("\nPREFLIGHT: All checks passed ✓")

    # Contract-roll awareness — G flag: divergence on roll days is expected
    db_pre = SyncSessionLocal()
    try:
        active_instruments = [r[0] for r in db_pre.execute(text(
            "SELECT DISTINCT w.instrument_id FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id WHERE ls.is_enabled = true"
        )).fetchall()]
    finally:
        db_pre.close()

    roll_events = detect_contract_roll_days(target_date, active_instruments)
    if roll_events:
        print("\nCONTRACT ROLL EVENTS (±2 days)")
        print("  ℹ Signal divergence on these instruments is EXPECTED, not a bug:")
        for r in roll_events:
            print(f"    {r['base']}: {r['from_contract']} -> {r['to_contract']} ({r['roll_between']})")
        rolled_instruments = {r['base'] for r in roll_events}
    else:
        rolled_instruments = set()

    db = SyncSessionLocal()
    try:
        strats, positions, orders, bench_strategy_ids = load_live_data(db, target_date)
        terminal_order_fingerprints = sorted({
            str(order[9])
            for order in orders
            if len(order) > 9
            and order[9]
            and str(order[1] or "").strip().lower() in {"unknown", "discarded"}
            and order[8] is None
        })
        candidate_decisions_by_strategy, candidate_decision_read_error = (
            load_candidate_decision_evidence(
                db, target_date, terminal_order_fingerprints
            )
        )
    finally:
        db.close()

    # #1901 GAP-1: every downstream reference (backtest re-run, evidence
    # context) uses the seat's FIRST persisted executable contract, never the
    # mutable current winner row. Drift is reported, not silently picked.
    strats, frozen_reference_info = load_frozen_reference(strats)
    print_frozen_reference(frozen_reference_info)

    # V4.1.16: BROKER-ORPHAN PREFLIGHT (CRITICAL)
    # Live-poll CrossTrade /positions. Any open broker position counts as an
    # orphan unless a strategy is explicitly quarantined for it. The 2026-04-22
    # incident left 4 funded-account positions open overnight — this surfaces
    # them at the top of the report next time.
    print("\nBROKER POSITIONS — Live CrossTrade /positions check")
    orphans = check_broker_orphans(strats)
    if orphans and "__error__" in orphans[0]:
        print(f"  ⚠ Could not fetch CT positions: {orphans[0]['__error__']}")
    elif not orphans:
        print("  ✓ No open broker positions on any active-strategy account")
    else:
        matched_orphans = [o for o in orphans if o["matched_strategy_id"] is not None]
        unmatched_orphans = [o for o in orphans if o["matched_strategy_id"] is None]

        if matched_orphans:
            print(f"  🚨 {len(matched_orphans)} OPEN POSITION(S) on tracked strategies:")
            for o in matched_orphans:
                print(f"    - {o['account']:24s} {o['instrument']:14s} qty={o['qty']:+d} avg={o['avg_price']} unrealized={o['unrealized']:.2f}  [strategy_id={o['matched_strategy_id']}]")
            print("  → Check quarantine: python -m src.live.clear_orphan --list")
            print("    Flatten in NinjaTrader, then: python -m src.live.clear_orphan --strategy-id <id> --confirm")

        if unmatched_orphans:
            print(f"  🚨 {len(unmatched_orphans)} OPEN POSITION(S) on accounts NOT tracked by Ralph (likely CrossTrade downstream mirrors):")
            for o in unmatched_orphans:
                base = (o["instrument"] or "").split(" ")[0]
                print(f"    - {o['account']:24s} {o['instrument']:14s} qty={o['qty']:+d} avg={o['avg_price']} unrealized={o['unrealized']:.2f}  [UNMATCHED — CT mirror]")
            print("  → Ralph's post-session sweep does NOT manage these accounts (not in sim_accounts).")
            print("    1. Check if the corresponding source strategy is quarantined:")
            print("         python -m src.live.clear_orphan --list")
            print("    2. If the source is flat but the mirror is still open (CrossTrade copy failure),")
            print("       flatten directly via:")
            for o in unmatched_orphans:
                base = (o["instrument"] or "").split(" ")[0]
                print(f"         python -m src.live.clear_orphan --account {o['account']} --instrument {base} --confirm")

    # Build position map
    pos_map = defaultdict(list)
    for p in positions:
        pos_map[p[0]].append({
            "action": "Buy" if p[1] > 0 else "Sell",
            "quantity": p[1],
            "entry_price": float(p[2]),
            "pnl": float(p[3]) if p[3] else 0,
            "opened_at": p[4],
            "closed_at": p[5],
            "duration_secs": float(p[6]) if p[6] else 0,
            # #571 Ask #3: stale-fill phantom join key (live_positions.entry_suspect,
            # set by the #564/#570 observe-only round-trip detector). p[7] is appended
            # LAST in load_live_data's SELECT so positional consumers (cross_check_nt
            # reads p[0..6]) are unaffected.
            "entry_suspect": bool(p[7]),
            # #2180: durable link to the entry order chain (None on legacy tuples).
            "position_id": int(p[11]) if len(p) > 11 and p[11] is not None else None,
        })

    db_copy = SyncSessionLocal()
    try:
        # #1901 D: load clean groups too so the fill-drift report reuses this
        # exact follower-leg assignment; findings lanes see only non-clean kinds.
        copy_trade_all_records = load_copy_trade_parity_records(
            db_copy, target_date, include_clean=True
        )
    finally:
        db_copy.close()
    copy_trade_records = [
        record for record in copy_trade_all_records
        if record.get("kind") != COPY_TRADE_CLEAN_KIND
    ]

    single_frame_assessment = {
        "cohorts": [], "outlier_count": 0, "outlier_cohort_count": 0,
        "basis_shift_count": 0, "unassessed_cohort_count": 0,
        "roll_transition_unassessed_count": 0,
        "unmatched_fill_count": 0, "assessed_cohort_count": 0,
        "sensitivity_usd_by_root": {},
    }
    try:
        db_single_frame = SyncSessionLocal()
        try:
            single_frame_assessment = load_single_frame_price_sanity(
                db_single_frame, target_date
            )
        finally:
            db_single_frame.close()
    except Exception as exc:  # noqa: BLE001 — optional sanity check must not abort the audit
        print(f"⚠ single-frame price sanity unavailable: {exc} — continuing audit")

    single_frame_findings = build_single_frame_findings(single_frame_assessment)

    frozen_tick_assessment = {
        "cohorts": [], "frozen_fill_count": 0, "frozen_cohort_count": 0,
        "unassessed_cohort_count": 0, "uncovered_fill_count": 0,
        "assessed_cohort_count": 0, "max_frozen_age_s": None,
    }
    try:
        db_frozen_tick = SyncSessionLocal()
        try:
            frozen_tick_assessment = load_frozen_tick_frames(db_frozen_tick, target_date)
        finally:
            db_frozen_tick.close()
    except Exception as exc:  # noqa: BLE001 — optional liveness check must not abort the audit
        print(f"⚠ frozen-tick frame check unavailable: {exc} — continuing audit")

    frozen_tick_findings = build_frozen_tick_findings(frozen_tick_assessment)

    terminal_seat_strategies = []
    try:
        db_terminal_seats = SyncSessionLocal()
        try:
            terminal_seat_strategies = load_terminal_seat_strategies(db_terminal_seats)
        finally:
            db_terminal_seats.close()
    except Exception as exc:  # noqa: BLE001 — optional seat-capacity check must not abort the audit
        print(
            f"⚠ terminal-seat capacity check unavailable: {exc} — continuing audit"
        )
    copy_trade_report_records, bench_copy_trade_observations = (
        partition_bench_copy_trade_records(copy_trade_records, bench_strategy_ids)
    )
    copy_trade_findings = [
        record for record in copy_trade_report_records
        if isinstance(record, Mapping)
        and record.get("kind") == "F_COPY_TRADE_PNL_DIVERGENCE"
    ]

    # Build rejection and terminal-attempt maps. ``avg_fill_price`` is appended
    # to the query row so legacy positional consumers retain their contracts.
    rej_map = defaultdict(list)
    persisted_order_outcomes_by_strategy = defaultdict(list)
    terminal_orders_by_strategy = defaultdict(list)
    for o in orders:
        if o[1] == "Rejected":
            rej_map[o[0]].append(o[2])
        status = str(o[1] or "").strip().lower()
        avg_fill_price = o[8] if len(o) > 8 else None
        if status in {"unknown", "discarded"} and avg_fill_price is None:
            persisted_order_outcomes_by_strategy[int(o[0])].append(status)
            terminal_orders_by_strategy[int(o[0])].append({
                "status": status,
                # Appended to the query tuple: old positional consumers retain
                # their contracts while terminal receipt matching is exact.
                "decision_fingerprint": o[9] if len(o) > 9 else None,
            })

    # Parse executor logs
    # Issue #322 MEDIUM 1: pass `target_date` so the MT-bounded UTC range
    # filter engages. Without it, signals emitted 21:00-23:59 MT (UTC-stamped
    # NEXT day) are silently missed by the legacy date-substring grep.
    log_info = parse_executor_logs(target_date.isoformat(), target_date=target_date)
    hydrate_permissible_stop_evidence(SyncSessionLocal, target_date, log_info)
    # Persisted operator-reconciled rejections may have no matching journal
    # line. Merge them as broker evidence, deduplicating by strategy against
    # the journal count; expected-gap arithmetic is deliberately unaffected.
    merge_persisted_order_rejections(log_info, orders)

    # #1195: a max-drawdown disable can predate this audit day's journal while
    # remaining latched in RiskManager across a strategy hot reload. Hydrate the
    # immutable breaker event only while current effective P&L still breaches;
    # on read failure leave Category I loud rather than guessing suppression.
    db_risk_evidence = SyncSessionLocal()
    try:
        hydrate_persisted_max_drawdown_evidence(
            db_risk_evidence, target_date, log_info
        )
    except Exception as exc:
        print(
            f"persisted_max_drawdown_evidence_unavailable: {exc} — "
            "leaving Category I fail-loud",
            file=sys.stderr,
        )
    finally:
        db_risk_evidence.close()

    # #2103 — seats disabled for the WHOLE session (per live_strategies_audit
    # history + current is_enabled) never raise Category I / HARD and never
    # count toward AUDIT_CAT_F_COUNT. Same-day live positions/orders override
    # the history; a read failure treats every seat as enabled (fail-loud).
    disabled_all_session_ids, enablement_note = resolve_disabled_all_session_ids(
        SyncSessionLocal,
        strats,
        target_date,
        active_strategy_ids=set(pos_map) | {int(o[0]) for o in orders},
    )
    # #2203 — enabled live seats that live_strategy_entry_eligible() rejects are
    # never loaded by the executor; their BT>live gap is an explained miss, not
    # Category I. Same live-activity override and fail-loud read as #2103.
    entry_ineligible_gates, entry_eligibility_note = resolve_entry_ineligible_strategy_gates(
        SyncSessionLocal,
        strats,
        active_strategy_ids=set(pos_map) | {int(o[0]) for o in orders},
        excluded_strategy_ids=disabled_all_session_ids,
    )

    if args.run_backtests:
        print(f"\n⏳ Running backtest signal generation for {len(strats)} strategies...")
        print("   (source reconciliation is reused per instrument/session; use without "
              "--run-backtests for fast mode)")

    print(f"\nSESSION SUMMARY")
    print(f"  Strategies audited (enabled or disabled during session): {len(strats)}")
    if enablement_note:
        print(f"  ⚠ {enablement_note}")
    else:
        print(
            "  Strategies disabled for the whole session (informational, no Category I/F): "
            f"{len(disabled_all_session_ids)}"
            + (f" {sorted(disabled_all_session_ids)}" if disabled_all_session_ids else "")
        )
    if entry_eligibility_note:
        print(f"  ⚠ {entry_eligibility_note}")
    else:
        print(
            "  Strategies enabled but NOT entry-eligible (executor never loads them; "
            f"explained miss, no Category I — #2203): {len(entry_ineligible_gates)}"
            + (
                " " + ", ".join(
                    f"{sid}[{gate}]" for sid, gate in sorted(entry_ineligible_gates.items())
                )
                if entry_ineligible_gates else ""
            )
        )
    print(f"  Strategies with trades: {len([s for s in strats if pos_map.get(s[0])])}")
    print(f"  Total live trades: {sum(len(v) for v in pos_map.values())}")
    print(f"  Total live P&L: ${sum(t['pnl'] for v in pos_map.values() for t in v):,.2f}")
    _suspect_line = build_suspect_pnl_line(pos_map)
    if _suspect_line:
        print(f"  {_suspect_line}")
    print(f"  Signal dedup skips: {log_info.get('signal_bar_dedup_skip', 0)}")
    print(f"  IBKR stale bar events: {log_info.get('ibkr_stale_bars_detected', 0)}")
    print(f"  Session flattens: {log_info.get('session_close_flattening', 0)}")
    print(f"  Post-session sweep flattens: {log_info.get('post_session_sweep_flattening', 0)}")
    print(f"  Flatten failures: {log_info.get('flatten_failed_after_retries', 0)}")
    # V4.1.16 telemetry
    cfa = log_info.get("ct_fill_assumed", 0)
    cfd = log_info.get("ct_fill_discarded", 0)
    clf = log_info.get("ct_late_fill_detected", 0)
    oq = log_info.get("orphan_quarantined", 0)
    oac = log_info.get("orphan_quarantine_auto_cleared", 0)
    print(f"  Phantom-fill events (ct_fill_assumed): {cfa}  {'⚠ V4.1.16 NOT DEPLOYED' if cfa > 0 else '✓'}")
    print(f"  Discards (ct_fill_discarded):          {cfd}")
    print(f"  Late fills (ct_late_fill_detected):    {clf}")
    print(f"  Orphan quarantines:                    {oq}")
    print(f"  Orphan auto-cleared (sweep recovered): {oac}")
    print_copy_trade_parity(copy_trade_report_records)
    print_bench_copy_trade_observations(bench_copy_trade_observations)
    print_single_frame_sanity(single_frame_assessment)
    print_frozen_tick_frames(frozen_tick_assessment)

    if log_info.get("emergency_disabled_strategy_ids"):
        ids = sorted(log_info["emergency_disabled_strategy_ids"])
        # Compatibility key retains the historical parser contract, but #2022
        # maxDD is diagnostic-only: this is not a live disabled-seat state.
        print(f"  {_format_historical_maxdd_policy_marker_strategies(ids)}")
    if log_info.get("daily_loss_limit_strategy_ids"):
        ids = sorted(log_info["daily_loss_limit_strategy_ids"])
        print(f"  Daily-loss-limit-hit strategies: {ids}")

    risk_reasons = log_info.get("_risk_reasons_aggregate", {})
    if risk_reasons:
        print(f"\nRISK GATE IMPACT")
        for reason, count in sorted(risk_reasons.items(), key=lambda x: -x[1]):
            print(f"  {reason}: {count}")

    print(f"\nDIVERGENCE CLASSIFICATION")

    categories = defaultdict(list)
    # Strategies sharing the exact instrument/session consume the same immutable
    # raw-source snapshot. Sort by that key and retain only the current group so
    # the expensive parquet/live reconciliation runs once per source without an
    # unbounded all-instrument dataframe cache. The report already sorts rows by
    # strategy id, so processing order is not an external contract.
    def _source_cache_key(strategy):
        return (
            str(strategy[2]),
            str(strategy[8] or ""),
            str(strategy[9] or ""),
            str(strategy[10] or ""),
        )

    source_as_of_utc = datetime.now(timezone.utc)
    # #1901 D: backtester reference entry prices per strategy (keyed later by
    # exact (time, action) against the post-filter bt_entry_map entries).
    reference_entries_by_sid: dict[int, list[dict]] = {}
    cached_source_key = None
    cached_source_value = None
    source_cache_hits = 0
    source_cache_misses = 0
    for s in sorted(strats, key=_source_cache_key):
        sid, stype, instr = s[0], s[1], s[2]
        params = json.loads(s[3])
        account = s[4]

        live_trades = pos_map.get(sid, [])
        rejections = rej_map.get(sid, [])

        source_metadata = None
        source_error = None
        pw_open_window_suppressed = 0  # #2204
        if args.run_backtests:
            # Full mode: reconcile raw sources before any resample or strategy code.
            source_key = _source_cache_key(s)
            if source_key == cached_source_key and cached_source_value is not None:
                raw_frame, source_metadata, source_error = cached_source_value
                source_cache_hits += 1
            else:
                source_cache_misses += 1
                source_db = None
                try:
                    source_db = SyncSessionLocal()
                    raw_frame, source_metadata, source_error = prepare_audit_bar_source(
                        source_db, s, target_date, as_of_utc=source_as_of_utc
                    )
                except Exception as exc:  # defensive: source reader failures must stay degraded
                    raw_frame = None
                    source_error = _format_reader_error("audit raw-source setup failed", exc)
                    source_metadata = {"selected_source": None, "reader_error": source_error}
                    # The normal preparation path records this itself. Keep the
                    # outer defensive boundary fail-closed too: if setup aborted
                    # before it could return metadata and no daily parquet exists,
                    # the exact live fallback was unavailable for this strategy.
                    try:
                        _, daily_path = _audit_parquet_paths(instr.split(".")[0], target_date)
                    except ValueError:
                        source_error = _mark_live_bar_source_degraded(
                            source_metadata, source_error
                        )
                    else:
                        if not os.path.exists(daily_path):
                            source_error = _mark_live_bar_source_degraded(
                                source_metadata, source_error
                            )
                finally:
                    if source_db is not None:
                        source_db.close()
                cached_source_key = source_key
                cached_source_value = (raw_frame, source_metadata, source_error)
            reference_out: dict = {}
            if source_error:
                entries, error = None, f"BT_DATA_DEGRADED: {source_error}"
            else:
                try:
                    entries, error = generate_signals_for_strategy(
                        stype,
                        instr,
                        params,
                        target_date,
                        session_start=s[8],
                        session_end=s[9],
                        trading_days=s[10],
                        raw_frame=raw_frame,
                        source_is_fresh_attested=has_live_attested_fallback(
                            source_metadata
                        ),
                        reference_out=reference_out,
                    )
                    reference_entries_by_sid[int(sid)] = reference_out.get("entries") or []
                except Exception as e:
                    error = str(e)[:160]
                    entries = None

            # #761 A2 — mirror live's risk gate into the BT counterfactual BEFORE
            # classification: drop BT entries after live's OWN logged risk-gate event for
            # this strategy so the BT declines the same trades live declined (D_RISK_GATE
            # divergence -> A_MATCH). Positive-evidence-only + BT-count-only (never masks a
            # live-side bug). No-op when there is no gate evidence for this strategy.
            gate_note = None
            pw_note = None
            if entries:
                _gate_tol = TF_MINUTES.get(params.get("base_timeframe", "1m"), 1) * 60 * 3
                _gate_base_tf = params.get("base_timeframe", "1m")
                entries, gate_note = apply_risk_gate_to_bt_entries(
                    entries, sid, log_info, live_trades, _gate_tol,
                    base_timeframe=_gate_base_tf,
                )
                # #895/#1195 — model live's max_positions / position-holding:
                # collapse signal-only BT re-entries strictly inside a proven live-held
                # position window. GATED by _position_window_applies: only single-position
                # seats (max_positions == 1) with BT>live; pyramiding/uncapped seats stay
                # byte-identical. Positive-evidence-only (no live position => no-op).
                _max_positions = s[12] if len(s) > 12 else None
                if _position_window_applies(_max_positions, len(entries), len(live_trades)):
                    _pre_pw_entries = list(entries)
                    entries, pw_note = apply_position_window_to_bt_entries(
                        entries, live_trades, _gate_tol
                    )
                    # #2204 — did the suppression lean on a still-open position?
                    if pw_note:
                        pw_open_window_suppressed = bt_entries_suppressed_by_open_live_window(
                            _pre_pw_entries, entries, live_trades
                        )

            if error and "No data" in error:
                cat = "G_DATA_QUALITY"
                explanation = error
            elif error and error.startswith("BT_DATA_DEGRADED"):
                base_tf = params.get("base_timeframe", "1m")
                tf_mins = TF_MINUTES.get(base_tf, 1)
                divergence_cat, divergence_explanation = classify_divergence(
                    s, entries, live_trades, rejections, tf_mins, log_info,
                    position_window_suppressed=bool(pw_note),
                )
                base_sym = instr.split(".")[0]
                if base_sym in rolled_instruments and divergence_cat.startswith("F_"):
                    divergence_cat = "B_DATA_SOURCE"
                    divergence_explanation = (
                        f"[ROLL DAY] {divergence_explanation} — expected divergence across contract change"
                    )
                cat = "G_DATA_QUALITY_DEGRADED"
                # #1155 — carry the same visible downgrade prefix the [BARS STALE] (#1156) and
                # [DAILY BAR MISSING] (#1155) paths use, so a human or LLM reading the
                # PER-STRATEGY SUMMARY sees at a glance that this row's F_ text is a retained
                # pre-downgrade label, not a live Category-F finding.
                explanation = f"[BT DATA DEGRADED] {divergence_cat}: {divergence_explanation}; {error}"
            elif error and error.startswith("BT_DATA_STALE"):
                # V4.1.15: BT feed doesn't cover today's session — cannot classify.
                # Prevents false "phantom_trades" reports when weekly backfill is
                # behind. Surface loudly so the operator knows to backfill.
                cat = "G_DATA_QUALITY"
                explanation = error
            elif error:
                cat = "ERROR"
                explanation = f"BT failed: {error}"
            else:
                base_tf = params.get("base_timeframe", "1m")
                tf_mins = TF_MINUTES.get(base_tf, 1)
                cat, explanation = classify_divergence(
                    s, entries, live_trades, rejections, tf_mins, log_info,
                    position_window_suppressed=bool(pw_note),
                )
                # #761 A2 — keep a trace when the risk-gate model aligned the BT to live.
                if gate_note:
                    explanation = f"{explanation} [risk-gate model: {gate_note}]"
                # #895 — trace when the max_positions position-window model collapsed the
                # signal-only grid re-entries to match live's held-position count.
                if pw_note:
                    explanation = f"{explanation} [max_positions model: {pw_note}]"
                # G: downgrade F_BUG to B_DATA_SOURCE if the instrument rolled today
                # (contract-roll divergence is expected, not an executor bug)
                base_sym = instr.split(".")[0]
                if base_sym in rolled_instruments and cat.startswith("F_"):
                    cat = "B_DATA_SOURCE"
                    explanation = f"[ROLL DAY] {explanation} — expected divergence across contract change"
        else:
            # Log-based mode: fast classification from logs + DB
            entries = None
            cat, explanation = classify_strategy_log_based(
                sid, stype, instr, live_trades, rejections, log_info
            )

        # #1156: stale IBKR bars manufacture false phantom/extra/direction BUG verdicts from
        # the backtest signal comparison — downgrade those (and only those) to
        # G_DATA_QUALITY_DEGRADED so cat_f is not inflated by data artifacts. Fresh bars
        # unaffected: a real bar-derived bug on fresh bars still surfaces as F_BUG.
        # A selected exact live fallback is already session/freshness-attested.
        # Applying legacy cache/daily freshness predicates would manufacture a
        # false downgrade solely because the daily parquet is intentionally absent.
        if not has_live_attested_fallback(source_metadata):
            cat, explanation = downgrade_signal_divergence_on_stale_bars(
                cat, explanation, s, target_date
            )

        # #1155: a MISSING day-of daily-bar parquet for the instrument makes the --run-backtests
        # counterfactual invalid (synthetic BT=0), so a faithful live trade reads as a
        # phantom/extra/direction bug. The #1156 stale-downgrade above does NOT catch this: when the
        # daily bar is absent, load_combined_data() falls back to the stitched cache, and an
        # intraday-fresh cache makes the freshness probe read 'fresh' -> no downgrade, while the
        # backtest still got 0 signals. Downgrade those bar-derived F_ verdicts to
        # G_DATA_QUALITY_DEGRADED so an absent-instrument-bar day is not misattributed as N
        # independent execution bugs. Scoped to run-backtests mode (entries is not None): a
        # log-based phantom does not consume the daily bar, so it must stay F_BUG.
        if entries is not None and not has_live_attested_fallback(source_metadata):
            cat, explanation = downgrade_signal_divergence_on_missing_daily_bar(
                cat, explanation, s, target_date
            )

        # #1987: an available daily/cache replay does not prove executor parity
        # when the exact live-bar ledger is explicitly unavailable, unattested,
        # or conflicting. The prior code kept the run-level PARTIAL marker but
        # still promoted the per-seat mismatch to Category F, which auto-filed a
        # false execution bug. Only the three bar-derived F categories are
        # downgraded; DB/NT and copy-trade findings retain their own evidence.
        cat, explanation = downgrade_signal_divergence_on_live_bar_degradation(
            cat, explanation, source_metadata
        )

        # #1170: a near-open phantom whose backtest RAW signal sits within ±1 bar of the
        # live entry (but was filtered pre-open) is a live-vs-audit bar-source phase shift,
        # not an executor phantom — reclassify to B_DATA_SOURCE with POSITIVE evidence.
        # Only meaningful in --run-backtests mode; the raw-signal recompute is lazy (invoked
        # only after the cheap near-open gates pass), so intraday phantoms pay nothing.
        if entries is not None:
            cat, explanation = reclassify_nearopen_datasource_phantom(
                cat, explanation, live_trades, s, target_date,
                params.get("base_timeframe", "1m"),
                lambda: _raw_actionable_signal_index(stype, instr, params, target_date),
                live_entry_chain_resolver=lambda pids, _sid=sid: _entry_signal_chains_readonly(_sid, pids),
                multi_timeframe=_strategy_is_multi_timeframe(stype),
            )
            # #2204 — a surviving bar-derived phantom is unattestable when the
            # parity freshness is stale or the BT counterfactual was trimmed by a
            # still-open (unreconciled) live position window → G_DATA_QUALITY_DEGRADED.
            cat, explanation = downgrade_phantom_on_unattestable_evidence(
                cat, explanation, s, target_date,
                open_window_suppressed=pw_open_window_suppressed,
                live_attested_fallback=has_live_attested_fallback(source_metadata),
            )

        # A timeout-originated candidate is material even when the broker was
        # later proven flat.  Keep it out of all clean/pass categories: absent
        # order-level candidate evidence means a replay cannot distinguish a
        # data reconstruction gap from a signal mismatch.
        outcome_kind, outcome_detail = classify_order_outcome_evidence(
            sid, log_info, persisted_order_outcomes_by_strategy.get(sid)
        )
        if outcome_kind:
            candidate_receipts = candidate_decisions_by_strategy.get(sid)
            reconstructed_inputs = None
            try:
                # Rebuild from the audit's own current raw 1m source before any
                # strategy resample. Exact receipt bounds make a changed source
                # frame visible as decision_input_drift rather than a false pass.
                current_raw_frame = load_combined_data(instr.split(".")[0], target_date)
                reconstructed_inputs = reconstruct_candidate_decision_inputs(
                    candidate_receipts,
                    _raw_source_bars_from_dataframe(current_raw_frame),
                    params,
                    params.get("base_timeframe", "1m"),
                    strategy_type_id=stype,
                )
            except Exception as exc:  # a failed reconstruction is a visible gap
                reconstructed_inputs = None
                logger_detail = f" current-source reconstruction unavailable: {type(exc).__name__}: {exc}."
            else:
                logger_detail = ""
            replay_status, replay_detail = assess_terminal_order_receipts(
                terminal_orders_by_strategy.get(sid),
                candidate_receipts,
                reconstructed_inputs,
            )
            evidence_reader_detail = (
                f" Evidence reader degraded: {candidate_decision_read_error}."
                if candidate_decision_read_error else ""
            ) + logger_detail
            cat = "G_EXECUTION_OUTCOME_DEGRADED"
            explanation = (
                f"[{outcome_kind}; {replay_status}] {outcome_detail}. {replay_detail}."
                f"{evidence_reader_detail} Do not claim no-trade parity; inspect broker "
                "reconciliation and candidate decision evidence."
            )

        # Preserve retired-policy evidence as a note after every terminal
        # classifier has run. This keeps actual broker/outcome visibility and
        # positively evidenced B/F/G categories intact.
        deprecated_blocks = (
            log_info.get("deprecated_policy_blocks_by_strategy") or {}
        ).get(sid, {})
        broker_rejection_count = max(
            len(rejections),
            int((log_info.get("order_rejected_by_strategy") or {}).get(sid, 0)),
        )
        cat, explanation = _apply_historical_policy_veto_context(
            cat,
            explanation,
            deprecated_blocks,
            live_count=len(live_trades),
            broker_rejection_count=broker_rejection_count,
            # A positive current-day DLL/operator/lifecycle receipt remains
            # stronger than retired policy-veto telemetry. This exact
            # per-strategy membership test prevents a historical marker from
            # manufacturing Category I after the counterfactual already
            # reached a quiet A_MATCH.
            permissible_stop_established=_strategy_had_risk_gate(s, log_info),
        )

        categories[cat].append({
            "id": sid, "type": stype, "instr": instr, "account": account,
            "bt_count": len(entries) if entries else None,
            "live_count": len(live_trades),
            "live_pnl": sum(t["pnl"] for t in live_trades),
            "rejections": len(rejections),
            "explanation": explanation,
            "bt_entries": entries,
            "live_trades": live_trades,
            # Audit-only source provenance: retained with the strategy verdict
            # rather than hidden in a process-local reader decision.
            "source_metadata": source_metadata,
            # Preserve the raw-source degradation independently of this row's
            # primary category. Terminal UNKNOWN/Discarded evidence can
            # correctly select G_EXECUTION_OUTCOME_DEGRADED later in the loop.
            "live_bar_source_degraded": bool(
                isinstance(source_metadata, Mapping)
                and source_metadata.get("live_bar_source_degraded") is True
            ),
            "live_bar_source_error": (
                source_metadata.get("live_bar_source_error")
                if isinstance(source_metadata, Mapping) else None
            ),
            "degraded_cause": (
                source_metadata.get("live_bar_source_reason")
                if isinstance(source_metadata, Mapping)
                and source_metadata.get("live_bar_source_degraded") is True
                else None
            ),
        })

    if args.run_backtests:
        print(
            "AUDIT_SOURCE_CACHE "
            f"unique={source_cache_misses} hits={source_cache_hits} "
            f"strategies={len(strats)}"
        )

    sid_to_strat_for_copy = {int(s[0]): s for s in strats}
    for f in copy_trade_records:
        sid = int(f["live_strategy_id"])
        s = sid_to_strat_for_copy.get(sid)
        cat = f.get("kind") or "F_COPY_TRADE_PNL_DIVERGENCE"
        if cat not in {
            "F_COPY_TRADE_PNL_DIVERGENCE",
            "B_COPY_TRADE_VARIANCE",
            "G_DATA_QUALITY_DEGRADED",
        }:
            continue
        if cat == "F_COPY_TRADE_PNL_DIVERGENCE":
            label = "copy-trade parity failure"
        elif cat == "B_COPY_TRADE_VARIANCE":
            label = (
                "copy-trade parity matched; source replay coverage incomplete"
                if f.get("audit_coverage_note") else "copy-trade complete fill variance"
            )
        else:
            label = {
                "mirror_account_terminal": "copy-trade divergence expected (mirror prop account terminal)",
                "mirror_entry_execution_missing": "copy-trade roundtrip corroborated; entry execution telemetry incomplete",
                "mirror_telemetry_absent": "copy-trade parity unverifiable (mirror telemetry absent)",
            }.get(f.get("degraded_cause"), "copy-trade parity data quality degraded")
        degraded_reason = f.get("degraded_reason")
        # #1283: report the NON-cancelling gross divergence and any never-mirrored
        # positions next to the net diff — a net-only headline let $31.00 of excess
        # mirror loss and one entirely un-mirrored position cancel to "$6.00".
        telemetry_unattestable = f.get("degraded_cause") == "mirror_entry_execution_missing"
        detail = (
            "mirror P&L and source-to-mirror diff are unattestable because the entry "
            "execution row is missing"
            if telemetry_unattestable else f"net diff ${f['diff']:,.2f}"
        )
        gross_diff = f.get("gross_diff")
        if gross_diff is not None and not telemetry_unattestable:
            detail += (
                f", gross divergence ${gross_diff:,.2f} across "
                f"{len(f.get('positions', []))} position(s)"
            )
        unmirrored_ids = f.get("unmirrored_position_ids") or []
        if unmirrored_ids:
            detail += (
                f"; {len(unmirrored_ids)} position(s) never mirrored: "
                f"{', '.join(str(i) for i in unmirrored_ids)}"
            )
        telemetry_ids = f.get("telemetry_incomplete_position_ids") or []
        if telemetry_ids:
            detail += (
                f"; {len(telemetry_ids)} position(s) have a corroborated copied-order "
                f"roundtrip with incomplete execution telemetry: "
                f"{', '.join(str(i) for i in telemetry_ids)}"
            )
        if telemetry_unattestable and f.get("verified_complete_position_count"):
            detail += (
                f"; {f['verified_complete_position_count']} other position(s) have complete fills: "
                f"verified diff ${f['verified_complete_diff']:,.2f}, "
                f"gross divergence ${f['verified_complete_gross_diff']:,.2f}"
            )
        mirror_rejection_count = int(f.get("mirror_rejection_count") or 0)
        if mirror_rejection_count:
            detail += (
                f"; {mirror_rejection_count} copied mirror entry order rejection(s) "
                "persisted in nt_order_events"
            )
        explanation = (
            f"{label}: source {f.get('source_account') or '?'} "
            f"${f['source_pnl']:,.2f} vs mirror {f.get('mirror_account') or '?'} "
            + ("P&L unattestable" if telemetry_unattestable else f"${f['mirror_pnl']:,.2f}")
            + f" ({detail}, "
            f"entry_suspect={f.get('entry_suspect_count', 0)})"
        )
        if degraded_reason:
            explanation += f"; {degraded_reason}"
        if f.get("audit_coverage_note"):
            explanation += f"; {f['audit_coverage_note']}"
        category_item = {
            "id": sid,
            "type": s[1] if s is not None else "unknown",
            "instr": s[2] if s is not None else f.get("instrument", "?"),
            "account": f.get("source_account") or "?",
            "bt_count": None,
            "live_count": len(f.get("positions", [])),
            "live_pnl": float(f.get("source_pnl") or 0.0),
            "rejections": mirror_rejection_count,
            "explanation": explanation,
            "bt_entries": None,
            "live_trades": pos_map.get(sid, []),
        }
        if cat == "G_DATA_QUALITY_DEGRADED":
            category_item["degraded_cause"] = (
                f.get("degraded_cause") or "mirror_telemetry_absent"
            )
        categories[cat].append(category_item)

    for terminal_seat in terminal_seat_strategies:
        sid = int(terminal_seat["live_strategy_id"])
        s = sid_to_strat_for_copy.get(sid)
        mirrors = terminal_seat.get("mirrors") or "unknown terminal account"
        categories["J_SEAT_NO_LIVE_ACCOUNT"].append({
            "id": sid,
            "type": s[1] if s is not None else "unknown",
            "instr": s[2] if s is not None else terminal_seat.get("instrument_id", "?"),
            "account": terminal_seat.get("source_account") or "?",
            "bt_count": None,
            "live_count": len(pos_map.get(sid, [])),
            "live_pnl": sum(t["pnl"] for t in pos_map.get(sid, [])),
            "rejections": len(rej_map.get(sid, [])),
            "explanation": (
                "enabled strategy on a seat with no live prop account: "
                f"sim_account_id={terminal_seat.get('sim_account_id')} maps only to terminal "
                f"accounts ({mirrors}) — capacity is burning on accounts that cannot pay out; "
                "disable or re-seat"
            ),
            "bt_entries": None,
            "live_trades": pos_map.get(sid, []),
        })

    # Issue #312 — Signal-Emission Parity. Compute BEFORE the summary
    # so Category I can appear alongside A-H in the all_cats roster, and
    # so the JSONL sidecar lands even when the rest of the audit later
    # raises (sidecar = primary observability artifact for #312).
    bt_entry_counts: dict[int, int] = {}
    # #1481 — the parity lane also needs the entry TIMES (not just the count) so
    # it can attribute a signal to live's position cap. These are the SAME
    # post-filter entries the classification lane used (risk-gate #761 and
    # position-window #895 already applied), so nothing is double-counted.
    bt_entry_map: dict[int, list] = {}
    if args.run_backtests:
        for cat_list in categories.values():
            for item in cat_list:
                if item.get("bt_entries") is not None:
                    bt_entry_counts[int(item["id"])] = len(item["bt_entries"])
                    bt_entry_map[int(item["id"])] = item["bt_entries"]

    # #1987 / Forward-Test F6: bench fills remain in the parity sidecar and
    # summary, but never enter Category F or its issue/evidence-filing lanes.
    # Extract only after capturing BT entries above so the separate bench parity
    # cohort retains its full counterfactual counts.
    # Preserve the run-level source-integrity gate before removing any
    # non-alerting bench signal-comparison rows.  This keeps a bench-only source
    # failure PARTIAL and prevents canary observations from claiming the audit
    # was complete even if classification/extraction ordering changes later.
    live_bar_degraded = collect_live_bar_source_degradation(categories)

    # #1988 — source authority is a per-strategy prerequisite for a HARD
    # signal-parity verdict. A fresh fallback parquet cannot override an exact
    # live-bar attestation failure. Build this before bench extraction so the
    # parity sidecar keeps provenance for both live and bench cohorts.
    source_degradation_by_strategy = {
        int(item["id"]): str(item.get("live_bar_source_error") or "unavailable")
        for item in live_bar_degraded
    }

    # #2013 — observe durable route halt context for receipts only. No current
    # route row can prove a historical strategy binding/policy continuity, so it
    # is never interval credit. Read failures remain explicit receipt evidence.
    halt_interval_evidence_by_strategy = {}
    halt_candidate_sids = {
        int(sid) for sid, markers in (
            log_info.get("entry_gate_block_markers_by_strategy", {}) or {}
        ).items()
        if sid in bt_entry_map
        and any(reason == "copy_episode_route_halted" for _ts, reason in markers)
    }
    if halt_candidate_sids:
        db_halt_evidence = None
        try:
            db_halt_evidence = SyncSessionLocal()
            strategies_by_id = {int(strategy[0]): strategy for strategy in strats}
            for sid in halt_candidate_sids:
                strategy = strategies_by_id.get(sid)
                if strategy is None:
                    halt_interval_evidence_by_strategy[sid] = {
                        "intervals": [], "observed_as_of": source_as_of_utc.isoformat(),
                        "observed": None, "withholding_reason": "strategy_identity_unavailable",
                    }
                else:
                    halt_interval_evidence_by_strategy[sid] = (
                        load_durable_route_halt_interval_evidence(
                            db_halt_evidence, strategy, source_as_of_utc
                        )
                    )
        except Exception as exc:
            failure = _format_reader_error("durable halt evidence unavailable", exc)
            for sid in halt_candidate_sids:
                halt_interval_evidence_by_strategy[sid] = {
                    "intervals": [], "observed_as_of": source_as_of_utc.isoformat(),
                    "observed": None, "withholding_reason": failure,
                }
        finally:
            if db_halt_evidence is not None:
                db_halt_evidence.close()

    bench_fidelity_observations = extract_bench_fidelity_observations(
        categories, bench_strategy_ids
    )

    parity_records = compute_signal_parity(
        strats=strats,
        pos_map=pos_map,
        log_info=log_info,
        bench_strategy_ids=bench_strategy_ids,
        target_date=target_date,
        run_backtests=args.run_backtests,
        bt_entry_counts=bt_entry_counts,
        bt_entry_map=bt_entry_map,
        source_degradation_by_strategy=source_degradation_by_strategy,
        halt_interval_evidence_by_strategy=halt_interval_evidence_by_strategy,
        disabled_all_session_ids=disabled_all_session_ids,
        entry_ineligible_gates=entry_ineligible_gates,
    )
    parity_lines, parity_findings = render_signal_parity(parity_records)
    for line in parity_lines:
        print(line)
    # Add Category I findings into the categorical roster so summary
    # roll-ups + recommendations downstream see them. We attach minimal
    # per-strategy rows compatible with the existing dict shape used by
    # the printed PER-STRATEGY SUMMARY block.
    if parity_findings:
        sid_to_strat = {int(s[0]): s for s in strats}
        for f in parity_findings:
            s = sid_to_strat.get(int(f["strategy_id"]))
            if s is None:
                continue
            # #581 — route by kind: a risk-gate-demoted finding belongs under
            # D_RISK_GATE (gate ate the session), NOT Category I. Naming the
            # right category in the roster is the whole point of this fix.
            if f.get("kind") == "I_DEMOTED_RISK_GATE":
                # #581 — de-duped routing into D_RISK_GATE (see helper). Naming
                # the right category in the roster is the whole point of the fix.
                route_demoted_risk_gate(categories, s, f)
            else:
                categories["I_SUPPRESSION_DIVERGENCE"].append({
                    "id": int(s[0]),
                    "type": s[1],
                    "instr": s[2],
                    "account": s[4],
                    "bt_count": None,
                    "live_count": 0,
                    "live_pnl": 0.0,
                    "rejections": 0,
                    "explanation": (
                        f"[{f['subkind']}] count={f['count']} top_gate={f['top_gate']}"
                    ),
                    "bt_entries": None,
                    "live_trades": [],
                })

    # #581 — split the parity findings so the JSONL sidecar keeps a clean
    # Category I record and a separate demoted-to-risk-gate record.
    true_category_i = [
        f for f in parity_findings if f.get("kind") == "I_SUPPRESSION_DIVERGENCE"
    ]
    demoted_risk_gate = [
        f for f in parity_findings if f.get("kind") == "I_DEMOTED_RISK_GATE"
    ]
    parity_jsonl_path = write_signal_parity_jsonl(
        parity_records, true_category_i, target_date,
        demoted_findings=demoted_risk_gate,
    )
    if parity_jsonl_path:
        print(f"  ✓ Signal-parity record appended to {parity_jsonl_path}")
    else:
        print("  ⚠ Signal-parity JSONL write FAILED — see stderr")

    # HARD alert dispatch — only for `expected_but_not_emitted` findings
    # (data is fresh + non-bench + not explainable). emitted_but_not_executed
    # is Category I but NOT HARD: the gate hit is already in the audit
    # log and the operator reads the summary.
    hard_due = any(
        f["subkind"] == "expected_but_not_emitted" for f in parity_findings
    )
    hard_sent = send_hard_telegram_alert(parity_findings, target_date)
    hard_alert_failed = hard_due and not hard_sent
    if hard_sent:
        print("  📨 HARD Telegram alert dispatched (Category I expected_but_not_emitted)")
    elif hard_due:
        # send_hard_telegram_alert already printed the failure reason to
        # stderr; surface it loudly in stdout too so the audit summary
        # is self-contained and operators don't need to grep stderr.
        print(
            "  🚨 HARD Telegram alert DUE but DISPATCH FAILED — "
            "see stderr for cause (placeholder creds, HTTP non-200, network). "
            "Exit code 2 → cron wrapper FAILED line."
        )

    # Daily signal-parity summary (#322 MEDIUM 2) — fires on EVERY non-bench-only
    # audit run regardless of HARD-alert state. Steady-state runs were invisible
    # pre-fix; operators only saw Telegram traffic on `expected_but_not_emitted`
    # findings. Now the daily 🎯 Signal parity line lands every day so the new
    # audit dimension is observable during normal operation.
    summary_line = build_daily_signal_parity_summary_line(parity_records)
    if summary_line is not None:
        # Print the line to stdout regardless of Telegram dispatch outcome so
        # the audit-run log captures it (cron wrapper greps stdout).
        print(f"\n  {summary_line}")
        summary_sent = send_daily_signal_parity_summary(parity_records, target_date)
        if summary_sent:
            print("  📨 Daily signal-parity summary dispatched to Telegram")
        else:
            # Loud-but-non-fatal: missing/placeholder creds, HTTP non-200, etc.
            # The reason is already on stderr from send_daily_signal_parity_summary.
            # Daily summary failure does NOT flip exit code 2 (only HARD alerts do)
            # — the line still landed in stdout + JSONL for downstream inspection.
            print(
                "  ⚠ Daily signal-parity summary NOT dispatched — see stderr "
                "(creds missing/placeholder, HTTP non-200, or network)."
            )
    else:
        print(
            "\n  ℹ Daily signal-parity summary skipped — bench-only or empty "
            "non-bench roster (no fidelity-checked strategies today)."
        )

    # #1901 D — fill drift / latency / coverage denominators. Observational
    # only: read-only DB access, never changes categories, AUDIT_CAT_F_COUNT or
    # the AUDIT_VERDICT line, and a failure here never aborts the audit.
    run_execution_drift_section(
        target_date=target_date,
        strats=strats,
        bench_strategy_ids=bench_strategy_ids,
        copy_trade_all_records=copy_trade_all_records,
        run_backtests=args.run_backtests,
        bt_entry_map=bt_entry_map,
        reference_entries_by_sid=reference_entries_by_sid,
        source_degradation_by_strategy=source_degradation_by_strategy,
    )

    # #2103 — bench and disabled-all-session rows (e.g. classifier BT>live
    # I_SUPPRESSION_DIVERGENCE on a seat that never ran) are observations,
    # not findings. Pull them before the roster/rollup/issue-filing lanes.
    bench_finding_observations, disabled_finding_observations = (
        extract_inactive_finding_observations(
            categories, bench_strategy_ids, disabled_all_session_ids
        )
    )
    bench_fidelity_observations.extend(bench_finding_observations)
    # #2203 — classifier BT>live Category I rows for entry-ineligible seats are
    # explained misses; keep them visible below but out of counts and filing.
    entry_ineligible_observations = extract_entry_ineligible_observations(
        categories, entry_ineligible_gates
    )

    # Summary
    for cat in CATEGORY_ROSTER:
        count = len(categories.get(cat, []))
        if count > 0:
            marker = (
                "⚠" if cat.startswith("F_")
                or cat in {
                    "G_DATA_QUALITY_DEGRADED",
                    "G_EXECUTION_OUTCOME_DEGRADED",
                    "UNKNOWN",
                    "I_SUPPRESSION_DIVERGENCE",
                    "J_SEAT_NO_LIVE_ACCOUNT",
                }
                else " "
            )
            print(f"  {marker} {cat:30} {count} strategies")

    if bench_fidelity_observations:
        print(
            "\n  ℹ BENCH FIDELITY OBSERVATIONS (NON-ALERTING): "
            f"{len(bench_fidelity_observations)} strategies "
            "(excluded from Category F and issue filing)"
        )
        for item in bench_fidelity_observations:
            print(
                "    bench observation: "
                f"{item['original_category']} Strategy {item['id']} "
                f"({item.get('type', '?')} on {item.get('instr', '?')}, "
                f"{item.get('account', '?')})"
            )

    if disabled_finding_observations:
        print(
            "\n  ℹ DISABLED-ALL-SESSION OBSERVATIONS (NON-ALERTING, #2103): "
            f"{len({item['id'] for item in disabled_finding_observations})} strategies "
            "(excluded from Category F/I count and issue filing)"
        )
        for item in disabled_finding_observations:
            print(
                "    disabled observation: "
                f"{item['original_category']} Strategy {item['id']} "
                f"({item.get('type', '?')} on {item.get('instr', '?')}, "
                f"{item.get('account', '?')})"
            )

    if entry_ineligible_observations:
        print(
            "\n  ℹ ENTRY-INELIGIBLE OBSERVATIONS (NON-ALERTING, #2203): "
            f"{len({item['id'] for item in entry_ineligible_observations})} strategies "
            "(enabled but never loaded by the executor — expected miss; "
            "excluded from Category F/I count and issue filing; disable or restore eligibility)"
        )
        for item in entry_ineligible_observations:
            print(
                "    entry-ineligible observation: "
                f"{item['original_category']} Strategy {item['id']} "
                f"({item.get('type', '?')} on {item.get('instr', '?')}, "
                f"{item.get('account', '?')}) top_gate={item['top_gate']}"
            )

    # Acceptable-variance rollup (issue #761 Workstream B): fold benign feed-drift
    # and live safety-gate categories into ONE matched/acceptable-variance subtotal
    # so the report visibly treats them as PASS — never as a finding or "unmatched".
    rollup = summarize_category_rollup(categories)
    print(
        f"\n  ✅ MATCHED + ACCEPTABLE VARIANCE: {rollup['acceptable_variance']} strategies"
        f"  (perfect matches, feed/timing drift, live risk/flat-gate suppression — counted as PASS)"
    )
    if rollup["needs_review"]:
        print(
            f"  ⚠ NEEDS REVIEW (data degraded / unknown): {rollup['needs_review']} strategies"
        )
    print(
        f"  {'⚠' if rollup['findings'] else '✓'} FINDINGS (Category F / I): "
        f"{rollup['findings']} strategies"
    )
    # #1155 — AUTHORITATIVE machine-readable Category F/I count for the verdict layer.
    # post-market-audit-wrapper.sh used to derive cat_f by text-grepping this artifact for
    # "F_BUG|CATEGORY F|...", which also matched the PRE-DOWNGRADE explanation text that the
    # BT_DATA_DEGRADED / [BARS STALE] (#1156) / [DAILY BAR MISSING] (#1155) paths deliberately
    # retain on rows whose FINAL category is G_DATA_QUALITY_DEGRADED. On 2026-07-24 that shipped
    # cat_f=28 for a session whose real finding count was 6 (25 of the hits were degraded NQ/YM
    # rows), which is the false-recurrence signature this issue kept reopening on. Emit the
    # rollup's OWN count so consumers key on classification, never on prose. Machine-readable
    # contract: exactly one line, `AUDIT_CAT_F_COUNT=<int>`, at column 0.
    # #2103: only enabled, non-bench F/I rows count; bench and disabled-all-session
    # counts follow on their own informational lines (never verdict-bearing).
    cat_f_lines = format_cat_f_count_lines(
        rollup["findings"], bench_fidelity_observations, disabled_finding_observations
    )
    print(f"\n{cat_f_lines[0]}")
    for line in cat_f_lines[1:]:
        print(line)

    audit_degradation = compute_audit_degradation(
        categories,
        enabled_strategy_count=len(strats),
        run_backtests=args.run_backtests,
    )
    print_audit_degradation(audit_degradation)
    if live_bar_degraded:
        print(_format_live_bar_degraded_marker(live_bar_degraded))
        print("AUDIT_VERDICT=PARTIAL")
    if categories.get("G_EXECUTION_OUTCOME_DEGRADED"):
        outcome_ids = sorted({item["id"] for item in categories["G_EXECUTION_OUTCOME_DEGRADED"]})
        print(
            "AUDIT_EXECUTION_OUTCOME_DEGRADED=true "
            f"strategies={outcome_ids}"
        )
        print("AUDIT_VERDICT=PARTIAL")

    if not args.run_backtests and categories.get("LIVE_NO_BT"):
        print(f"\n  ℹ {len(categories['LIVE_NO_BT'])} strategies classified as LIVE_NO_BT.")
        print(f"    Run with --run-backtests for full divergence analysis.")

    # Bugs (Category F) detail
    bug_cats = [c for c in categories if c.startswith("F_")]
    if bug_cats:
        print(f"\nEXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX")
        for cat in bug_cats:
            for item in categories[cat]:
                print(f"  [{cat}] Strategy {item['id']} ({item['type']} on {item['instr']}, {item['account']})")
                print(f"    {item['explanation']}")
                if item["bt_entries"]:
                    for e in item["bt_entries"][:5]:
                        print(f"      BT: {e['action']} @ {e['time']}")
                for t in item["live_trades"][:5]:
                    print(f"      Live: {t['action']} @ {t['opened_at']} pnl={t['pnl']:.2f}")

    # Tight-SL churn detection
    print(f"\nTIGHT-SL CHURN DETECTION")
    churn_found = False
    for cat_list in categories.values():
        for item in cat_list:
            if item["live_count"] >= 3:
                avg_duration = sum(t["duration_secs"] for t in item["live_trades"]) / item["live_count"]
                if avg_duration < 60:
                    churn_found = True
                    print(f"  ⚠ Strategy {item['id']} ({item['type']} on {item['instr']}): avg duration {avg_duration:.0f}s")
    if not churn_found:
        print(f"  ✓ No tight-SL churn detected")

    # Rejection summary (DB-side — sim accounts only)
    total_rejections = sum(len(rej_map.get(s[0], [])) for s in strats)
    if total_rejections > 0:
        print(f"\nREJECTIONS — DB (sim-account orders, {total_rejections} total)")
        for sid, errors in rej_map.items():
            error_counts = Counter(errors)
            for err, cnt in error_counts.items():
                cat_label = "G_DATA_QUALITY" if err and "Market data unavailable" in err else "transient"
                print(f"  Strategy {sid}: {cnt}x — {err}  [{cat_label}]")

    # CrossTrade-side rejections — catches silent copy failures on prop accounts
    # that the DB never sees (Apex CL MAY, MFFU MNQ, etc.)
    ct_rej = load_crosstrade_rejections_by_account(target_date)
    if "__error__" in ct_rej:
        print(f"\nREJECTIONS — CrossTrade fetch failed: {ct_rej['__error__']}")
    elif ct_rej:
        total_ct = sum(len(v) for v in ct_rej.values())
        print(f"\nREJECTIONS — CrossTrade (BY ACCOUNT, {total_ct} total)")
        prop_prefixes = ("APEX", "MFFU", "TDFY", "BLX", "LCDEV")
        for acct, rejs in sorted(ct_rej.items(), key=lambda x: -len(x[1])):
            is_prop = any(acct.startswith(p) for p in prop_prefixes)
            flag = "🚨 PROP-FIRM" if is_prop else "sim"
            print(f"  [{flag}] {acct}: {len(rejs)} rejections")
            # Show distinct error messages
            by_err = defaultdict(int)
            for r in rejs:
                by_err[(r['instrument'], r['native_error'][:80])] += 1
            for (instr, err), cnt in sorted(by_err.items(), key=lambda x: -x[1])[:3]:
                print(f"      {cnt}x {instr} — {err}")
    else:
        print(f"\nREJECTIONS — CrossTrade: none today ✓")

    # V4.1.16: NT CSV cross-reference (catches phantom DB fills + race-condition misses)
    nt_findings: list = []
    bench_nt_observations: list = []
    nt_csv_path = None
    nt_coverage_max_ts = None  # #2105: passed to the canary producer even without a CSV
    csv_skipped = False
    if not args.skip_nt_csv:
        nt_csv_path = args.nt_csv or find_nt_csv_for_date(target_date)
        if nt_csv_path and os.path.exists(nt_csv_path):
            print(f"\nNT EXECUTION CROSS-REFERENCE")
            print(f"  Source: {nt_csv_path}")
            nt_execs = parse_nt_executions(nt_csv_path, target_date)
            print(f"  NT executions for {target_date}: {len(nt_execs)}")
            persisted_nt_execs = None
            persistence_load_error = None
            persistence_db = None
            try:
                persistence_db = SyncSessionLocal()
                persisted_nt_execs = load_persisted_nt_executions(
                    persistence_db, target_date
                )
            except Exception as exc:  # fail closed: no physical proof, no race verdict
                persistence_load_error = repr(exc)
            finally:
                if persistence_db is not None:
                    persistence_db.close()
            nt_coverage_max_ts = parse_nt_grid_export_ts_from_filename(nt_csv_path) or max(
                (e.get("ts_utc") for e in nt_execs if e.get("ts_utc") is not None),
                default=None,
            )
            nt_findings = cross_check_nt(
                strats, orders, positions, nt_execs,
                nt_csv_coverage_max_ts=nt_coverage_max_ts,
                persisted_nt_execs=persisted_nt_execs,
            )
            nt_findings, bench_nt_observations = partition_bench_nt_findings(
                nt_findings, bench_strategy_ids
            )
            phantom_fills = [f for f in nt_findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]
            race_misses = [f for f in nt_findings if f["kind"] == "F_BUG_RACE_FILL_MISS"]
            print(f"  Phantom DB fills (Ralph Filled, no NT exec): {len(phantom_fills)}")
            print(f"  Race-condition misses (NT exec, no Ralph row): {len(race_misses)}")
            for f in phantom_fills[:10]:
                print(f"    [PHANTOM] sid={f['strategy_id']} {f['account']} {f['instrument']} @ {f['ralph_time']}")
            for f in race_misses[:10]:
                print(f"    [RACE]    sid={f['strategy_id']} {f['account']} {f['instrument']} @ {f['nt_time']}: {f['detail']}")
            acct_collisions = [f for f in nt_findings if f["kind"] == "F_BUG_ACCOUNT_COLLISION"]
            if acct_collisions:
                print(f"  ⚠ Account collisions (duplicate effective-account+base): {len(acct_collisions)}")
                for f in acct_collisions:
                    print(f"    [COLLISION] account={f['account']} base={f['instrument']} sids={f['strategy_ids']}: {f['detail']}")
            persistence_degraded = [
                f for f in nt_findings
                if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
            ]
            if persistence_degraded:
                reason = persistence_load_error or persistence_degraded[0]["detail"]
                print(
                    f"  ⚠ NT persistence reconciliation degraded: "
                    f"{len(persistence_degraded)} ambiguous/unavailable case(s)"
                )
                for f in persistence_degraded[:10]:
                    print(f"    [DEGRADED] {f['detail']}")
                print(
                    f"AUDIT_NT_PERSISTENCE_DEGRADED=true "
                    f"count={len(persistence_degraded)} reason={reason}"
                )
            if bench_nt_observations:
                print(
                    "  ℹ Bench NT/DB observations (non-alerting): "
                    f"{len(bench_nt_observations)}"
                )
                for finding in bench_nt_observations[:10]:
                    strategy_ids = finding.get("strategy_ids") or [
                        finding.get("strategy_id")
                    ]
                    print(
                        "    bench NT observation: "
                        f"{finding.get('kind', '?')} sids={strategy_ids} "
                        f"{_sanitize_line_text(finding.get('detail', ''))}"
                    )
        else:
            print(f"\nNT EXECUTION CROSS-REFERENCE: no CSV for {target_date} found; pass --nt-csv PATH or place export in ~/live/ninjatrader/backtests/")
            csv_skipped = True
            print("AUDIT_CSV_SKIPPED=true")
    else:
        csv_skipped = True
        print("AUDIT_CSV_SKIPPED=true")

    if log_info.get("_log_source_empty"):
        print("AUDIT_LOG_SOURCE_EMPTY=true")

    # #1097: persist an immutable receipt for every existing Category-F/I
    # candidate. No second classifier or shell boundary is introduced here.
    # LOUD-BUT-ISOLATED: the evidence bundle is a new downstream artifact; its
    # failure (missing/unmigrated table, incomplete provenance, broken payload)
    # must NOT abort the pre-existing money-path audit before its verdict is
    # produced. On failure we emit a degraded marker (the same shape as
    # AUDIT_CSV_SKIPPED, so the pipeline can alert/file on it) and continue to
    # the verdict/Telegram/issue-filing that ran before this feature existed.
    # This also covers the deploy window where code lands before the migration.
    evidence_receipts = []
    try:
        evidence_receipts = emit_execution_fidelity_evidence_bundles(
            target_date=target_date,
            categories=categories,
            nt_findings=nt_findings,
            strats=strats,
            positions=positions,
            orders=orders,
            log_info=log_info,
            copy_trade_records=copy_trade_records,
            crosstrade_rejections=ct_rej,
        )
    except Exception as exc:  # noqa: BLE001 — never let evidence emission abort the audit
        print(f"EXECUTION_FIDELITY_EVIDENCE_DEGRADED=true reason={exc!r}")
    if evidence_receipts:
        inserted = sum(1 for _bundle_hash, was_inserted in evidence_receipts if was_inserted)
        print(f"EXECUTION_FIDELITY_EVIDENCE_BUNDLES={len(evidence_receipts)} inserted={inserted}")

    # #1097: a new unattended, append-only production evidence writer. It
    # consumes this audit's own complete verdict; it cannot change that verdict,
    # strategy state, feature policy, or deployment eligibility thresholds.
    try:
        from canary_session_observations import emit_observations
        with SyncSessionLocal() as canary_db:
            # One consistent source snapshot, including immutable feature/seat
            # identity locks, prevents mixing reconciliation revisions.
            canary_db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            canary_result = emit_observations(
                canary_db, target_date=target_date, categories=categories,
                strategies={s[0]: s for s in strats}, strategy_context=_evidence_strategy_context,
                audit_complete=(
                    args.run_backtests and not warnings and not csv_skipped
                    and not log_info.get("_log_source_empty")
                    and nt_coverage_max_ts is not None
                    and not nt_findings and not live_bar_degraded
                    and not audit_degradation.get("blocked_count")
                    and not audit_degradation.get("degraded_signal_count")
                    and not orphans
                ),
                audit_run_id=(os.getenv("RALPH_POST_MARKET_AUDIT_RUN_ID", "").strip()
                              or f"post-market-audit:{target_date.isoformat()}"),
                audit_source_commit=AUDIT_SOURCE_COMMIT,
                # #2105: the 16:05-ET export never reaches the 17:00-ET close;
                # coverage is checked per seat against its own orders/fills.
                nt_coverage_max_ts=nt_coverage_max_ts,
            )
            canary_db.commit()
        print("CANARY_SESSION_OBSERVATIONS=" + json.dumps(canary_result, sort_keys=True))
    except Exception as exc:
        # Preserve the pre-existing detector output but explicitly degrade this
        # new evidence surface. No observation is committed after a failed load.
        print("CANARY_SESSION_OBSERVATIONS_DEGRADED=true reason=" + _sanitize_line_text(repr(exc)))

    # Audit-local source receipts are emitted with verdicts so a clean-looking
    # strategy row cannot hide whether it was evaluated on parquet or attested live bars.
    print("\nRAW BAR SOURCE PROVENANCE")
    for cat_list in categories.values():
        for item in sorted(cat_list, key=lambda row: row["id"]):
            provenance_line = _format_raw_bar_source_provenance(item)
            if provenance_line:
                print(provenance_line)

    # Per-strategy P&L table
    print(f"\nPER-STRATEGY SUMMARY")
    print(f"  {'ID':>4}  {'Type':<16}  {'Instrument':<12}  {'Trades':>6}  {'P&L':>10}  {'Rejections':>10}  Category")
    print(f"  {'-'*4}  {'-'*16}  {'-'*12}  {'-'*6}  {'-'*10}  {'-'*10}  {'-'*20}")
    for cat_list in categories.values():
        for item in sorted(cat_list, key=lambda x: x["id"]):
            bt_label = f"bt={item['bt_count']}" if item["bt_count"] is not None else "no-bt"
            print(
                f"  {item['id']:>4}  {item['type']:<16}  {item['instr']:<12}  "
                f"{item['live_count']:>6}  {item['live_pnl']:>10.2f}  {item['rejections']:>10}  "
                f"{item['explanation'][:45]}"
            )

    # Recommendations
    print(f"\nRECOMMENDATIONS")
    recs = []

    if bug_cats:
        recs.append("SYSTEM: Investigate Category F bugs in executor code — see detail above")
    if copy_trade_findings:
        recs.append(
            f"EXECUTION-FIDELITY: {len(copy_trade_findings)} source-vs-mirror copy-trade "
            f"P&L parity failure(s) — reconstruct mirror P&L from nt_executions.classification='mirror' "
            f"and investigate CrossTrade copy/fill divergence before trusting prop-seat P&L."
        )
    single_frame_alerts = [
        finding for finding in single_frame_findings
        if finding.get("kind") in {
            "H_SINGLE_FRAME_PRICE_OUTLIER", "H_SINGLE_FRAME_BASIS_SHIFT"
        }
    ]
    if single_frame_alerts:
        sensitivity_by_root = single_frame_assessment.get("sensitivity_usd_by_root", {})
        cohorts = sorted({
            format_single_frame_alert_cohort(finding, sensitivity_by_root)
            for finding in single_frame_alerts
        })
        recs.append(
            f"FRAME: {len(single_frame_alerts)} single-frame sanity signal(s) on seats with no mirror — "
            f"{'; '.join(cohorts)}. The frame — not the strategy — is what is in question; "
            "inspect source market-data/contract basis at the stated cohort sensitivity."
        )
    frozen_tick_alerts = [
        finding for finding in frozen_tick_findings
        if finding.get("kind") == "H_FROZEN_TICK_FRAME"
    ]
    if frozen_tick_alerts:
        cohorts = sorted({
            f"{finding.get('root', '?')} ({finding.get('frozen_count', 0)} frozen leg(s), "
            f"max {float(finding.get('max_frozen_age_s') or 0.0) / 60.0:.1f}m)"
            for finding in frozen_tick_alerts
        })
        recs.append(
            f"FROZEN-TICK: {len(frozen_tick_alerts)} sim-master tick-clock liveness signal(s) — "
            f"{'; '.join(cohorts)}. The last observed source tick clock was stale at the "
            "causal heartbeat boundary; inspect the attributed provider/source plus heartbeat "
            "receipt gaps to separate source Last-trade inactivity from downstream telemetry loss "
            "before trusting source fills."
        )
    for item in categories.get("F_BUG_EXTRA_TRADES", []):
        recs.append(f"SYSTEM: Strategy {item['id']} signal-bar dedup may have failed — check logs for signal_bar_dedup_skip events")
    for item in categories.get("F_BUG_PHANTOM_TRADES", []):
        recs.append(f"SYSTEM: Strategy {item['id']} produced phantom trades — check executor state machine")
    for item in categories.get("F_BUG_DIRECTION_MISMATCH", []):
        recs.append(f"DATA: Strategy {item['id']} has mid-session direction divergence — check IBKR vs NT data for this instrument")

    # #571 Ask #3 — surface entry_suspect stale-fill positions as an operator rec.
    # Their classification (B_DATA_SOURCE) folds into acceptable_variance (PASS), so
    # without this a phantom day is a silent pass; the rec + the SESSION SUMMARY
    # suspect-P&L breakout make it operator-visible (PR #894 Forge HIGH).
    _suspect_positions = [(sid, t) for sid, v in pos_map.items() for t in v if t.get("entry_suspect")]
    if _suspect_positions:
        _susp_sids = sorted({sid for sid, _ in _suspect_positions})
        recs.append(
            f"DATA: {len(_suspect_positions)} entry_suspect stale-fill position(s) on "
            f"strategies {_susp_sids} — phantom P&L (frozen NT feed #564/#571); EXCLUDE "
            f"from legit, investigate NT data-health (#571 Ask #2)"
        )

    if total_rejections > 5:
        recs.append(f"OPS: {total_rejections} rejections today — check CrossTrade/NinjaTrader account config")

    if log_info.get("flatten_failed_after_retries", 0) > 0:
        recs.append(f"CRITICAL: {log_info['flatten_failed_after_retries']} flatten failures — orphaned positions possible")

    # V4.1.16 telemetry-driven recs
    if log_info.get("ct_fill_assumed", 0) > 0:
        recs.append(
            f"CRITICAL: {log_info['ct_fill_assumed']} ct_fill_assumed events — V4.1.16 phantom-fill fix is NOT deployed. "
            "Re-run deploy and verify the executor restarted."
        )
    if log_info.get("orphan_quarantined_strategy_ids"):
        ids = sorted(log_info["orphan_quarantined_strategy_ids"])
        recs.append(
            f"OPS: Strategies {ids} are orphan-quarantined — manually verify broker is flat in NinjaTrader, "
            f"then run: python -m src.live.clear_orphan --strategy-id <id> --confirm"
        )
    phantom_fills_n = sum(1 for f in nt_findings if f.get("kind") == "F_BUG_PHANTOM_DB_FILL")
    race_misses_n = sum(1 for f in nt_findings if f.get("kind") == "F_BUG_RACE_FILL_MISS")
    if phantom_fills_n:
        recs.append(f"SYSTEM: {phantom_fills_n} Ralph 'Filled' rows have no matching NT execution — investigate executor fill detection.")
    if race_misses_n:
        recs.append(f"SYSTEM: {race_misses_n} NT executions never made it into Ralph's DB — fill-poll race condition; consider tightening polling cadence.")
    acct_collision_n = sum(1 for f in nt_findings if f.get("kind") == "F_BUG_ACCOUNT_COLLISION")
    if acct_collision_n:
        recs.append(
            f"SYSTEM: {acct_collision_n} duplicate effective-account+base mapping(s) — "
            f"two strategies share the same broker routing slot; fix by adding a uniqueness "
            f"constraint on sim_accounts.broker_account_name or rebalancing accounts (#569)"
        )
    outcome_degraded = categories.get("G_EXECUTION_OUTCOME_DEGRADED", [])
    if live_bar_degraded:
        recs.append(
            f"DATA: {len(live_bar_degraded)} strategy/strategies had unavailable, "
            "unattested, or conflicting exact live_bars evidence; do not claim "
            "signal/fill parity until the live-bar reader/attestation is restored."
        )
    if outcome_degraded:
        recs.append(
            f"EXECUTION OUTCOME: {len(outcome_degraded)} strategy/strategies had "
            "an attempted UNKNOWN/Discarded order with no auditable fill linkage — "
            "do not claim no-trade parity; inspect broker reconciliation and the "
            "bounded candidate-decision evidence."
        )
    degraded_rec = audit_degradation_recommendation(audit_degradation)
    if degraded_rec:
        recs.append(degraded_rec)
    if orphans and "__error__" not in orphans[0]:
        _matched = [o for o in orphans if o["matched_strategy_id"] is not None]
        _unmatched = [o for o in orphans if o["matched_strategy_id"] is None]
        if _matched:
            recs.append(
                f"CRITICAL: {len(_matched)} broker position(s) on tracked strategies still open — "
                f"check quarantine via clear_orphan --list, flatten in NinjaTrader, then clear."
            )
        if _unmatched:
            _names = ", ".join(o["account"] for o in _unmatched[:3])
            recs.append(
                f"CRITICAL: {len(_unmatched)} open position(s) on UNMATCHED accounts ({_names}) — "
                f"likely CrossTrade mirror accounts Ralph does not manage directly. "
                f"See BROKER POSITIONS section above for per-account clear_orphan --account commands."
            )

    for sid in sorted(log_info.get("emergency_disabled_strategy_ids", set())):
        recs.append(
            f"FORENSICS: Strategy {sid} has a historical maxDD policy marker — "
            "maxDD is diagnostic-only under #2022, not a live disable or current "
            "restart breaker. Inspect the historical receipt; do not infer broker rejection."
        )

    # Issue #312 — Category I roll-up recommendation. Surface unexplained
    # suppression divergence so the operator opens an investigation row
    # rather than dismissing the finding as "audit noise".
    if parity_findings:
        emit_gap = sum(
            f["count"] for f in parity_findings
            if f["subkind"] == "emitted_but_not_executed"
        )
        expect_gap = sum(
            f["count"] for f in parity_findings
            if f["subkind"] == "expected_but_not_emitted"
        )
        if emit_gap:
            recs.append(
                f"INVESTIGATE: {emit_gap} live signal(s) suppressed downstream of emission "
                f"(Category I — see SIGNAL-EMISSION PARITY above for which gate fired). "
                "This is the V4.1.24 class of bug — confirm each gate is firing intentionally."
            )
        if expect_gap:
            recs.append(
                f"HARD: {expect_gap} backtest signal(s) never emitted by live engine "
                "despite fresh bars — possible market-data feed gap or strategy-eval drift. "
                "See HARD Telegram alert and Category I details above."
            )

    if not recs:
        recs.append("No actionable issues found — executor is running faithfully")

    for i, r in enumerate(recs, 1):
        print(f"  {i}. {r}")

    print("\n" + "=" * 80)

    # Non-zero exit when a HARD alert was DUE but dispatch failed.
    # Cron wrapper must see this — silent dispatch failure is exactly the
    # blind spot issue #312 set out to eliminate.
    return 2 if hard_alert_failed else 0


if __name__ == "__main__":
    sys.exit(main())
