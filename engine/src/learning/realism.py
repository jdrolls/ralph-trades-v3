"""
Discovery-side stop-loss realism scoring for winner candidates.

Implements the issue #314 bar-range filter used to compare a candidate's
configured stop size against recent observed median bar movement.
The score is defined as `sl_ticks / median_bar_range_in_ticks` over the latest
lookback window of parquet-backed market data.
Scores below the configured threshold indicate a stop that is tight relative to
recent bar ranges and return a discovery penalty reason for downstream handling.
"""

from __future__ import annotations

from typing import Optional, Tuple

import pandas as pd
import structlog
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from src.data.loader import DataLoader, resample_to_timeframe
from src.data.resampling import filter_selection_eligible
from src.database.connection import get_db
from src.database.models import Instrument

log = structlog.get_logger(__name__)


def _resolve_tick_size(db: Session, instrument_id: str) -> Optional[float]:
    """Resolve tick size using exact instrument id first, then base symbol.

    Returns None whenever the resolved tick_size is missing OR <= 0 so the
    call site emits 'instrument_not_found' instead of relying on the outer
    try/except to catch ZeroDivisionError (which would mask the root cause
    behind a generic 'error:ZeroDivisionError' taxonomy bucket). Per
    issue #317 silent-failure-hunter mitigation.
    """
    instrument = (
        db.query(Instrument).filter(Instrument.id == instrument_id).first()
    )
    if (
        instrument is not None
        and instrument.tick_size is not None
        and float(instrument.tick_size) > 0
    ):
        return float(instrument.tick_size)

    base_symbol = instrument_id.split(".")[0].upper()
    if base_symbol == instrument_id:
        return None

    instrument = db.query(Instrument).filter(Instrument.id == base_symbol).first()
    if (
        instrument is not None
        and instrument.tick_size is not None
        and float(instrument.tick_size) > 0
    ):
        return float(instrument.tick_size)

    return None


def check_sl_floor(
    instrument_id: str,
    sl_ticks: int,
) -> Tuple[bool, Optional[int]]:
    """Check whether sl_ticks falls below the per-instrument minimum floor.

    Queries the instrument_sl_floor view (Issue #653 Component 1 migration).
    The floor = GREATEST(4, ceil(2*(slippage_pessimistic_ticks+1))).

    Returns:
        (True,  min_sl_ticks) — sub-floor: winner should not be emitted.
        (False, min_sl_ticks) — in-floor: safe to emit.
        (True,  None)         — floor unknown (no view row): fail-CLOSED per
                                Component 1 contract ("absent row => fail-closed").
        (False, None)         — transient DB error only; logged via log.exception.
                                Programming errors (bad SQL, wrong types) propagate.
    """
    try:
        with get_db() as db:
            row = db.execute(
                text(
                    "SELECT min_sl_ticks FROM instrument_sl_floor"
                    " WHERE instrument_id = :id"
                ),
                {"id": instrument_id},
            ).fetchone()
    except (OperationalError, InterfaceError) as exc:
        # Transient DB failures (connection refused, timeout) — don't halt discovery.
        # ProgrammingError (view missing) and other errors propagate; they indicate
        # a deployment bug (missing migration) and should be loud, not silently allowed.
        log.exception(
            "sl_floor_check_failed",
            instrument_id=instrument_id,
            sl_ticks=sl_ticks,
            error_code=f"error:{exc.__class__.__name__}",
        )
        return False, None

    if row is None:
        # No entry in instrument_sl_floor (slippage_pessimistic_ticks IS NULL).
        # Component 1 contract: "absent row => floor unknown => fail-CLOSED."
        log.info(
            "sl_floor_unknown_fail_closed",
            instrument_id=instrument_id,
            sl_ticks=sl_ticks,
        )
        return True, None

    min_sl = int(row[0])
    return sl_ticks < min_sl, min_sl


def load_instrument_sl_floors() -> dict[str, int]:
    """Bulk-load every per-instrument sl_ticks floor from `instrument_sl_floor`.

    One query, at engine startup, for the Bayesian parameter-space floor (issue
    #1336). Rows without a measured floor are excluded so discovery retains its
    existing behavior; check_sl_floor remains the fail-closed winner authority.
    """
    try:
        with get_db() as db:
            rows = db.execute(
                text("SELECT instrument_id, min_sl_ticks FROM instrument_sl_floor")
            ).fetchall()
    except (OperationalError, InterfaceError) as exc:
        log.exception(
            "sl_floor_bulk_load_failed",
            error_code=f"error:{exc.__class__.__name__}",
        )
        return {}

    floors = {str(row[0]): int(row[1]) for row in rows if row[1] is not None}
    log.info("sl_floor_bulk_loaded", count=len(floors))
    return floors


def compute_bar_range_realism_score(
    instrument_id: str,
    base_timeframe: str,
    sl_ticks: int,
    lookback_days: int = 180,
    k: float = 0.5,
) -> Tuple[Optional[float], Optional[str]]:
    """Score SL realism against the latest median bar range in ticks."""
    if sl_ticks <= 0:
        return None, "invalid_sl_ticks"

    try:
        with get_db() as db:
            tick_size = _resolve_tick_size(db, instrument_id)
        if tick_size is None:
            return None, "instrument_not_found"

        df = DataLoader().get_data(instrument_id)
        if df.empty:
            return None, "no_bars_in_lookback"

        if base_timeframe != "1m":
            bars = filter_selection_eligible(
                resample_to_timeframe(df, base_timeframe)
            )
        else:
            bars = df
    except Exception as exc:
        error_code = f"error:{exc.__class__.__name__}"
        log.exception(
            "bar_range_realism_data_load_failed",
            instrument_id=instrument_id,
            base_timeframe=base_timeframe,
            sl_ticks=sl_ticks,
            lookback_days=lookback_days,
            error_code=error_code,
        )
        return None, error_code

    cutoff = bars.index.max() - pd.Timedelta(days=lookback_days)
    bars = bars.loc[bars.index >= cutoff]
    if len(bars) == 0:
        return None, "no_bars_in_lookback"

    median_range = (bars["High"] - bars["Low"]).median()
    if pd.isna(median_range) or median_range <= 0:
        return None, "no_bars_in_lookback"

    median_bar_range_in_ticks = median_range / tick_size
    if median_bar_range_in_ticks <= 0:
        return None, "no_bars_in_lookback"

    score = sl_ticks / median_bar_range_in_ticks
    if score < k:
        return float(score), "tight_sl_vs_bar_range"

    return float(score), None
