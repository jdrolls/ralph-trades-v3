"""Coverage-aware OHLCV resampling shared by research and live execution.

Pandas emits a non-empty aggregate for a bucket when only one source row is
present.  That is normally useful for sparse instruments, but it is unsafe for
an interrupted feed: a five-minute bar made from four source minutes is not the
same evidence as a complete five-minute bar.  This module keeps the OHLCV
aggregation compatible with the existing loader/executor and adds a small,
explicit coverage contract beside it.

The policy deliberately does not infer that every absent minute is a feed
failure.  Callers can provide ``known_no_trade_intervals`` (a legitimate sparse
market interval) and ``known_feed_gaps`` (an observed feed outage).  A missing
minute with neither provenance is ``unknown_gap`` and is ineligible for both
research selection and live signal generation. Diagnostics remain available
in the unfiltered frame and its ``coverage_summary`` attributes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from typing import Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd


SOURCE_COUNT = "_source_count"
EXPECTED_INTERVAL_COUNT = "_expected_interval_count"
COVERAGE_RATIO = "_coverage_ratio"
LAST_SOURCE_TIMESTAMP = "_last_source_timestamp"
COVERAGE_STATUS = "_coverage_status"
GAP_STATUS = "_gap_status"
SELECTION_ELIGIBLE = "_coverage_selection_eligible"
SYNTHETIC_SOURCE_BAR = "_synthetic_source_bar"
SESSION_BOUNDARY_RELEVANT = "_session_boundary_relevant"

COVERAGE_COMPLETE = "complete"
COVERAGE_SPARSE_NO_TRADE = "known_no_trade"
COVERAGE_UNKNOWN_GAP = "unknown_gap"
COVERAGE_FEED_GAP = "known_feed_gap"

_OHLCV = ("Open", "High", "Low", "Close", "Volume")


@dataclass(frozen=True)
class CoverageInterval:
    """An explicitly classified source interval, half-open ``[start, end)``."""

    start: pd.Timestamp
    end: pd.Timestamp


def cme_globex_session_windows(
    index: pd.DatetimeIndex,
    instrument_id: Optional[str] = None,
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Build exchange-session provenance for a UTC 1-minute source index.

    CME Globex sessions run 18:00 ET on the prior calendar day through 17:00
    ET on the session-ending trading day, with weekends/full closures omitted.
    Product-specific early closes use the repository's canonical calendar.
    Returned timestamps use the input index's timezone convention (UTC-naive
    stays UTC-naive), ready for placement in ``DataFrame.attrs``.
    """
    if len(index) == 0:
        return []

    from src.utils.trading_calendar import (
        get_early_closes,
        get_trading_session_calendar,
        is_trading_day,
    )

    calendar = get_trading_session_calendar()
    eastern = ZoneInfo(calendar.timezone)
    source_index = pd.DatetimeIndex(index)
    utc_index = (
        source_index.tz_localize("UTC")
        if source_index.tz is None
        else source_index.tz_convert("UTC")
    )
    first_et = utc_index.min().tz_convert(eastern)
    last_et = utc_index.max().tz_convert(eastern)
    start_date = first_et.date() - pd.Timedelta(days=1)
    end_date = last_et.date() + pd.Timedelta(days=1)
    root = (instrument_id or "").split(".")[0].upper()
    early_closes = get_early_closes(start_date, end_date, root)

    windows: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for ending_ts in pd.date_range(start_date, end_date, freq="D"):
        ending_date: date = ending_ts.date()
        if not is_trading_day(ending_date):
            continue
        opening = pd.Timestamp.combine(
            ending_date - pd.Timedelta(days=1), time(calendar.reopen_hour, 0)
        ).tz_localize(eastern)
        closing = pd.Timestamp.combine(ending_date, time(17, 0)).tz_localize(
            eastern
        )
        early_close = early_closes.get(ending_date)
        if early_close is not None:
            closing = min(closing, pd.Timestamp(early_close).tz_convert(eastern))

        opening = opening.tz_convert("UTC")
        closing = closing.tz_convert("UTC")
        if source_index.tz is None:
            opening = opening.tz_localize(None)
            closing = closing.tz_localize(None)
        else:
            opening = opening.tz_convert(source_index.tz)
            closing = closing.tz_convert(source_index.tz)
        windows.append((opening, closing))
    return windows


def attach_cme_coverage_provenance(
    df: pd.DataFrame,
    instrument_id: Optional[str] = None,
    *,
    known_feed_gaps: Optional[Iterable[CoverageInterval | Sequence[object]]] = None,
) -> pd.DataFrame:
    """Attach production session/feed provenance without copying OHLCV data.

    Attr values are stored as JSON-safe ``[start, end]`` ISO-string pairs
    (#1845): ``DataFrame.to_parquet`` serializes ``attrs`` into the parquet
    key-value metadata, and a single ``pd.Timestamp`` in there raises
    ``TypeError: Object of type Timestamp is not JSON serializable`` — which
    broke every daily bar export from 2026-09-08 onward. Consumers normalize
    the strings back to intervals via :func:`_normalize_intervals`, so
    ``resample_ohlcv_with_coverage`` accepts either form.
    """
    if df.empty or not isinstance(df.index, pd.DatetimeIndex):
        return df
    attrs = dict(getattr(df, "attrs", {}))
    if (
        attrs.get("coverage_instrument_id") != instrument_id
        or "coverage_session_windows" not in attrs
    ):
        attrs["coverage_session_windows"] = _jsonable_intervals(
            cme_globex_session_windows(pd.DatetimeIndex(df.index), instrument_id)
        )
    else:
        # Self-heal a value carried in from an older in-memory producer or a
        # parquet round-trip so a non-JSON-safe form can never survive here.
        try:
            attrs["coverage_session_windows"] = _jsonable_intervals(
                attrs["coverage_session_windows"]
            )
        except (TypeError, ValueError):
            attrs["coverage_session_windows"] = _jsonable_intervals(
                cme_globex_session_windows(pd.DatetimeIndex(df.index), instrument_id)
            )
    attrs["coverage_instrument_id"] = instrument_id
    if known_feed_gaps is not None:
        attrs["known_feed_gaps"] = _jsonable_intervals(known_feed_gaps)
    df.attrs = attrs
    return df


def _as_interval(value: CoverageInterval | Sequence[object]) -> CoverageInterval:
    if isinstance(value, CoverageInterval):
        interval = value
    else:
        if len(value) != 2:
            raise ValueError("coverage intervals must contain exactly (start, end)")
        interval = CoverageInterval(pd.Timestamp(value[0]), pd.Timestamp(value[1]))
    if pd.isna(interval.start) or pd.isna(interval.end) or interval.end <= interval.start:
        raise ValueError("coverage interval must have finite start < end")
    return interval


def _normalize_timestamp(ts: object, target_tz: object) -> pd.Timestamp:
    value = pd.Timestamp(ts)
    if pd.isna(value):
        raise ValueError("coverage timestamps must be finite")
    if target_tz is None:
        # Naive live IBKR frames are documented as UTC.  Aware timestamps are
        # converted before removing the zone so both callers share semantics.
        if value.tzinfo is not None:
            return value.tz_convert("UTC").tz_localize(None)
        return value
    if value.tzinfo is None:
        return value.tz_localize(target_tz)
    return value.tz_convert(target_tz)


def _jsonable_timestamp(ts: object) -> str:
    """ISO-8601 string for one interval endpoint (naive-UTC convention)."""
    return _normalize_timestamp(ts, None).isoformat()


def _jsonable_intervals(
    intervals: Iterable[CoverageInterval | Sequence[object]],
) -> list[list[str]]:
    """``[start, end]`` ISO-string pairs — JSON-safe for parquet attrs (#1845).

    Idempotent: already-string pairs round-trip to identical strings.
    """
    return [
        [_jsonable_timestamp(iv.start), _jsonable_timestamp(iv.end)]
        for iv in (_as_interval(raw) for raw in intervals)
    ]


def _normalize_intervals(
    intervals: Optional[Iterable[CoverageInterval | Sequence[object]]],
    target_tz: object,
) -> list[CoverageInterval]:
    out: list[CoverageInterval] = []
    for raw in intervals or ():
        interval = _as_interval(raw)
        out.append(
            CoverageInterval(
                _normalize_timestamp(interval.start, target_tz),
                _normalize_timestamp(interval.end, target_tz),
            )
        )
    return out


def _interval_membership(
    values_ns: np.ndarray, intervals: Sequence[CoverageInterval]
) -> np.ndarray:
    """Vectorized half-open interval membership for timestamp nanoseconds."""
    if not intervals:
        return np.zeros(values_ns.shape, dtype=bool)
    ordered = sorted(intervals, key=lambda item: item.start)
    starts_ns = np.asarray([item.start.value for item in ordered], dtype="int64")
    ends_ns = np.maximum.accumulate(
        np.asarray([item.end.value for item in ordered], dtype="int64")
    )
    positions = np.searchsorted(starts_ns, values_ns, side="right") - 1
    valid = positions >= 0
    safe_positions = np.maximum(positions, 0)
    return valid & (values_ns < ends_ns[safe_positions])


def _interval_overlap_minutes(
    starts_ns: np.ndarray,
    bucket_minutes: int,
    intervals: Sequence[CoverageInterval],
) -> np.ndarray:
    """Count minute slots where each bucket overlaps non-overlapping sessions."""
    if not intervals:
        return np.full(len(starts_ns), bucket_minutes, dtype="int64")
    ordered = sorted(intervals, key=lambda item: item.start)
    interval_starts = np.asarray(
        [item.start.value for item in ordered], dtype="int64"
    )
    interval_ends = np.asarray([item.end.value for item in ordered], dtype="int64")
    minute_ns = pd.Timedelta(minutes=1).value
    bucket_ends = starts_ns + bucket_minutes * minute_ns
    positions = np.searchsorted(
        interval_starts, bucket_ends - minute_ns, side="right"
    ) - 1
    valid = positions >= 0
    safe_positions = np.maximum(positions, 0)
    overlap_starts = np.maximum(starts_ns, interval_starts[safe_positions])
    overlap_ends = np.minimum(bucket_ends, interval_ends[safe_positions])
    overlap_ns = np.maximum(overlap_ends - overlap_starts, 0)
    return np.where(valid, overlap_ns // minute_ns, 0).astype("int64")


def _sorted_membership(values_ns: np.ndarray, candidates_ns: np.ndarray) -> np.ndarray:
    """Membership without ``np.isin``'s full-source hash/unique allocation."""
    if candidates_ns.size == 0:
        return np.zeros(values_ns.shape, dtype=bool)
    if candidates_ns.size > 1 and np.any(candidates_ns[1:] < candidates_ns[:-1]):
        candidates_ns = np.sort(candidates_ns)
    positions = np.searchsorted(candidates_ns, values_ns, side="left")
    valid = positions < len(candidates_ns)
    safe_positions = np.minimum(positions, len(candidates_ns) - 1)
    return valid & (candidates_ns[safe_positions] == values_ns)


def resample_ohlcv_with_coverage(
    df: pd.DataFrame,
    timeframe: str,
    *,
    freq: Optional[str] = None,
    label: str = "right",
    closed: str = "left",
    session_windows: Optional[Iterable[CoverageInterval | Sequence[object]]] = None,
    known_feed_gaps: Optional[Iterable[CoverageInterval | Sequence[object]]] = None,
    known_no_trade_intervals: Optional[
        Iterable[CoverageInterval | Sequence[object]]
    ] = None,
) -> pd.DataFrame:
    """Resample OHLCV and attach per-bar source-coverage metadata.

    ``session_windows`` contains half-open 1-minute windows in the same local
    time convention as ``df``.  When omitted, every minute in each timeframe
    bucket is expected.  Supplying windows is important for the first/last
    bucket of a shortened trading session: a three-minute bucket at a session
    boundary can then be complete when it contains all three permitted minutes.

    The returned frame retains the original OHLCV columns and adds underscore-
    prefixed metadata columns.  The extra columns are intentionally strategy-
    safe: all existing strategies select OHLCV columns by name.  A compact
    summary is also stored in ``DataFrame.attrs['coverage_summary']``.

    Sparse intervals are eligible only when explicitly classified through
    ``known_no_trade_intervals``.  Bar count alone cannot distinguish a thin
    market from a feed outage, so unknown absence always fails closed.
    """
    if df.empty:
        return df.copy()
    required = [column for column in _OHLCV if column in df.columns]
    if len(required) != len(_OHLCV):
        missing = sorted(set(_OHLCV) - set(required))
        raise ValueError(f"missing OHLCV columns: {missing}")
    if timeframe == "1m":
        return df

    source = df.sort_index()
    if not isinstance(source.index, pd.DatetimeIndex):
        raise TypeError("OHLCV source index must be a DatetimeIndex")
    try:
        offset = pd.tseries.frequencies.to_offset(freq or timeframe.replace("m", "min"))
        tf_minutes = int(offset.nanos // pd.Timedelta(minutes=1).value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid timeframe frequency: {timeframe!r}") from exc
    if tf_minutes <= 1:
        return source

    target_tz = source.index.tz
    session = _normalize_intervals(session_windows, target_tz)
    feed_gaps = _normalize_intervals(known_feed_gaps, target_tz)
    no_trade = _normalize_intervals(known_no_trade_intervals, target_tz)

    synthetic = source.get(
        SYNTHETIC_SOURCE_BAR,
        pd.Series(False, index=source.index),
    ).fillna(False).astype(bool)
    source_slots = pd.DatetimeIndex(source.index).floor("min")
    # Coverage is about unique source-minute slots, not input row count.  A
    # duplicate print cannot compensate for a different missing minute.
    duplicated_slot = pd.Index(source_slots).duplicated(keep="last")
    real_source_mask = (~synthetic.to_numpy()) & ~duplicated_slot
    aggregate_source = source.loc[:, list(_OHLCV)].copy()
    if session:
        in_session_source = _interval_membership(
            source_slots.as_unit("ns").asi8, session
        )
        # Provider prints outside the declared exchange session are not market
        # evidence and must not contaminate a boundary bucket's OHLCV.
        aggregate_source.loc[~in_session_source, list(_OHLCV)] = np.nan
        real_source_mask &= in_session_source
    aggregate_source["_coverage_real_source"] = real_source_mask.astype("int64")
    last_real = pd.Series(pd.NaT, index=source.index, dtype=source.index.dtype)
    last_real.iloc[np.flatnonzero(real_source_mask)] = source.index[real_source_mask]
    aggregate_source["_coverage_last_real_source"] = last_real

    # Keep the exact bucket membership contract of #827.  ``label='right'``
    # places a completed [09:00,09:15) bucket at 09:15; ``closed='left'``
    # keeps its OHLC values identical to the live executor's historical code.
    result = aggregate_source.resample(
        offset, label=label, closed=closed
    ).agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
        "_coverage_real_source": "sum",
        "_coverage_last_real_source": "max",
    })
    # Only OHLCV NaN rows are empty buckets.  Do this before attaching metadata
    # so NaT in a diagnostic column cannot erase a valid aggregate.
    result = result.dropna(subset=list(_OHLCV))
    if result.empty:
        result.attrs["coverage_summary"] = {"total_bars": 0, "status_counts": {}}
        return result

    # Resample labels are the right edge for the historical loader and the left
    # edge for the live executor.  This derives the same source bucket start for
    # either caller instead of relying on a label convention in the metadata.
    result_index = pd.DatetimeIndex(result.index)
    if label == "right":
        starts = result_index - pd.Timedelta(minutes=tf_minutes)
    else:
        starts = result_index

    source_counts = result["_coverage_real_source"].astype("int64").to_numpy()
    last_sources = result["_coverage_last_real_source"].array

    if not session and not feed_gaps and not no_trade:
        # Production fast path: dense histories contain tens of thousands of
        # target bars and are resampled for every optimizer trial.  The common
        # case needs no per-bucket Python scan; aggregate counts fully determine
        # the default policy.  Explicit provenance takes the slower branch.
        expected_counts = np.full(len(result), tf_minutes, dtype="int64")
        coverage_ratios = np.minimum(source_counts, tf_minutes) / tf_minutes
        boundary_relevance = np.zeros(len(result), dtype=bool)
        complete = source_counts == tf_minutes
        statuses = np.where(
            complete,
            COVERAGE_COMPLETE,
            COVERAGE_UNKNOWN_GAP,
        ).tolist()
        gaps = np.where(
            complete,
            "none",
            "unknown_gap",
        ).tolist()
    else:
        # Explicit session provenance is present on every production frame, so
        # this path must remain optimizer-fast. Regular full buckets are proved
        # by unique source count plus session overlap; only incomplete/boundary
        # buckets need per-minute classification.
        minute_ns = pd.Timedelta(minutes=1).value
        starts_ns = starts.as_unit("ns").asi8
        expected_counts = _interval_overlap_minutes(starts_ns, tf_minutes, session)
        detail_mask = (expected_counts != tf_minutes) | (source_counts != tf_minutes)
        detail_positions = np.flatnonzero(detail_mask)
        detail_slots_ns = starts_ns[detail_positions, None] + (
            np.arange(tf_minutes, dtype="int64")[None, :] * minute_ns
        )
        expected_detail = (
            _interval_membership(detail_slots_ns, session)
            if session
            else np.ones(detail_slots_ns.shape, dtype=bool)
        )
        observed_counts = expected_counts.copy()
        missing_counts = np.zeros(len(result), dtype="int64")
        missing_detail = np.zeros(expected_detail.shape, dtype=bool)
        if len(detail_positions):
            real_slots_ns = (
                source_slots[real_source_mask].as_unit("ns").asi8
            )
            observed_detail = expected_detail & _sorted_membership(
                detail_slots_ns, real_slots_ns
            )
            missing_detail = expected_detail & ~observed_detail
            observed_counts[detail_positions] = observed_detail.sum(axis=1)
            missing_counts[detail_positions] = missing_detail.sum(axis=1)
        coverage_ratios = np.divide(
            observed_counts,
            expected_counts,
            out=np.zeros(len(result), dtype="float64"),
            where=expected_counts > 0,
        )

        has_feed_gap = np.zeros(len(result), dtype=bool)
        all_missing_no_trade = np.zeros(len(result), dtype=bool)
        if len(detail_positions):
            feed_missing = missing_detail & _interval_membership(
                detail_slots_ns, feed_gaps
            )
            no_trade_missing = missing_detail & _interval_membership(
                detail_slots_ns, no_trade
            )
            has_feed_gap[detail_positions] = feed_missing.any(axis=1)
            detail_missing_counts = missing_counts[detail_positions]
            all_missing_no_trade[detail_positions] = (
                detail_missing_counts > 0
            ) & (no_trade_missing.sum(axis=1) == detail_missing_counts)
        complete = (expected_counts > 0) & (missing_counts == 0)
        outside_session = expected_counts == 0
        statuses_array = np.full(len(result), COVERAGE_UNKNOWN_GAP, dtype=object)
        gaps_array = np.full(len(result), "unknown_gap", dtype=object)
        statuses_array[complete] = COVERAGE_COMPLETE
        gaps_array[complete] = "none"
        statuses_array[all_missing_no_trade] = COVERAGE_SPARSE_NO_TRADE
        gaps_array[all_missing_no_trade] = "known_no_trade"
        statuses_array[has_feed_gap] = COVERAGE_FEED_GAP
        gaps_array[has_feed_gap] = "known_feed_gap"
        gaps_array[outside_session] = "outside_session"
        statuses = statuses_array.tolist()
        gaps = gaps_array.tolist()

        boundary_relevance = expected_counts != tf_minutes
        if session:
            boundaries_ns = np.sort(
                np.asarray(
                    [
                        boundary.value
                        for window in session
                        for boundary in (window.start, window.end)
                    ],
                    dtype="int64",
                )
            )
            ends_ns = starts_ns + tf_minutes * minute_ns
            boundary_relevance |= (
                np.searchsorted(boundaries_ns, ends_ns, side="right")
                > np.searchsorted(boundaries_ns, starts_ns, side="left")
            )

    result[SOURCE_COUNT] = source_counts
    result[EXPECTED_INTERVAL_COUNT] = expected_counts
    result[COVERAGE_RATIO] = coverage_ratios
    result[SESSION_BOUNDARY_RELEVANT] = boundary_relevance
    result[LAST_SOURCE_TIMESTAMP] = last_sources
    result[COVERAGE_STATUS] = statuses
    result[GAP_STATUS] = gaps
    result[SELECTION_ELIGIBLE] = [
        status in (COVERAGE_COMPLETE, COVERAGE_SPARSE_NO_TRADE)
        for status in statuses
    ]
    result = result.drop(
        columns=["_coverage_real_source", "_coverage_last_real_source"]
    )

    result.attrs["coverage_summary"] = {
        "total_bars": len(result),
        "status_counts": pd.Series(statuses).value_counts().to_dict(),
        "source_count": int(np.sum(source_counts)),
        "expected_interval_count": int(np.sum(expected_counts)),
        "known_feed_gap_bars": int(statuses.count(COVERAGE_FEED_GAP)),
        "unknown_gap_bars": int(statuses.count(COVERAGE_UNKNOWN_GAP)),
        "session_boundary_policy_applied": bool(session),
        "session_boundary_bars": int(np.sum(boundary_relevance)),
    }
    return result


def filter_selection_eligible(df: pd.DataFrame) -> pd.DataFrame:
    """Drop bars that cannot support strategy-selection evidence.

    Frames without the metadata column are returned unchanged for backwards
    compatibility.  The rejection count and original summary remain available
    in ``attrs`` for callers that need to explain a thin-data result.
    """
    if SELECTION_ELIGIBLE not in df.columns:
        return df
    # Provider prints wholly outside a declared exchange session are excluded,
    # but an expected market closure is not a feed gap and must not reset the
    # rolling-history run across sessions.
    selection_frame = df
    if GAP_STATUS in df.columns:
        selection_frame = df.loc[df[GAP_STATUS] != "outside_session"]
    eligibility = selection_frame[SELECTION_ELIGIBLE].astype(bool).to_numpy()
    # Never bridge an invalid bucket by simply deleting it: rolling indicators
    # would then treat the bars on either side as consecutive market evidence.
    # Keep the newest contiguous eligible run. If the newest row is an
    # incomplete tail, this selects the completed run immediately before it;
    # after an interior gap it selects only fresh post-gap warmup.
    true_positions = np.flatnonzero(eligibility)
    if len(true_positions) == 0:
        eligible = selection_frame.iloc[0:0].copy()
    else:
        run_end = int(true_positions[-1] + 1)
        run_start = int(true_positions[-1])
        while run_start > 0 and eligibility[run_start - 1]:
            run_start -= 1
        eligible = selection_frame.iloc[run_start:run_end].copy()
    summary = dict(df.attrs.get("coverage_summary", {}))
    summary["selection_rejected_bars"] = int(len(df) - len(eligible))
    eligible.attrs.update(df.attrs)
    eligible.attrs["coverage_summary"] = summary
    return eligible
