"""Canonical versioned session-return metrics for discovery and market-edge scoring."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Iterable, Optional

import numpy as np
import pandas as pd

from src.utils.trading_calendar import (
    DEFAULT_TRADING_SESSION_CALENDAR_ID,
    TRADING_SESSION_CALENDAR_VERSION,
    TRADING_SESSION_REOPEN_HOUR,
    TRADING_SESSION_TIMEZONE,
    trading_session_contract,
    trading_session_date,
)

METRIC_VERSION = "session-return-v2"
SESSION_TIMEZONE = TRADING_SESSION_TIMEZONE
SESSION_BOUNDARY_HOUR = TRADING_SESSION_REOPEN_HOUR
ANNUALIZATION_FREQUENCY = 252
SAMPLE_DDOF = 1
DOWNSIDE_TARGET = 0.0
MINIMUM_OBSERVATIONS = 2
MINIMUM_DSR_OBSERVATIONS = 4
DEFAULT_CAPITAL_DENOMINATOR = 50_000.0


@dataclass(frozen=True)
class SessionMetricContract:
    metric_version: str = METRIC_VERSION
    trading_session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID
    trading_session_calendar_version: str = TRADING_SESSION_CALENDAR_VERSION
    timezone: str = SESSION_TIMEZONE
    session_boundary_hour: int = SESSION_BOUNDARY_HOUR
    annualization_frequency: int = ANNUALIZATION_FREQUENCY
    sample_ddof: int = SAMPLE_DDOF
    downside_target: float = DOWNSIDE_TARGET
    initial_equity_origin: str = "fixed_capital_denominator"
    minimum_observations: int = MINIMUM_OBSERVATIONS
    minimum_dsr_observations: int = MINIMUM_DSR_OBSERVATIONS


def session_key(
    value: Any,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> pd.Timestamp:
    """Map a raw timestamp to the selected shared trading-session ID."""
    return trading_session_date(value, calendar_id=calendar_id)


def _session_keys(
    values: Iterable[Any],
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> list[pd.Timestamp]:
    return [session_key(value, calendar_id=calendar_id) for value in values]


def _bar_timestamps(evaluated_bars: Optional[pd.DataFrame]) -> Optional[pd.Index]:
    if evaluated_bars is None:
        return None
    if not isinstance(evaluated_bars, pd.DataFrame):
        return pd.Index([], dtype="datetime64[ns]")
    if isinstance(evaluated_bars.index, pd.DatetimeIndex):
        return evaluated_bars.index
    if "CloseTime" in evaluated_bars.columns:
        return pd.Index(evaluated_bars["CloseTime"])
    return None


def _validated_session_labels(
    evaluated_session_labels: Optional[Iterable[Any]],
) -> Optional[pd.Index]:
    if evaluated_session_labels is None:
        return None
    try:
        values = list(evaluated_session_labels)
    except TypeError:
        return pd.Index([], dtype="datetime64[ns]")
    labels: list[pd.Timestamp] = []
    for value in values:
        if isinstance(value, pd.Timestamp):
            if value.tzinfo is not None or value != value.normalize():
                return pd.Index([], dtype="datetime64[ns]")
            parsed = value
        elif isinstance(value, datetime):
            return pd.Index([], dtype="datetime64[ns]")
        elif isinstance(value, str):
            try:
                parsed = pd.Timestamp(value)
            except (TypeError, ValueError):
                return pd.Index([], dtype="datetime64[ns]")
            if parsed.tzinfo is not None or parsed != parsed.normalize() or value != parsed.date().isoformat():
                return pd.Index([], dtype="datetime64[ns]")
        elif isinstance(value, date):
            parsed = pd.Timestamp(value)
        else:
            return pd.Index([], dtype="datetime64[ns]")
        labels.append(parsed.normalize())
    return pd.Index(sorted(set(labels)))


def empirical_standardized_moments(values: Any) -> Optional[tuple[float, float]]:
    """Return finite population standardized central-moment skew and Pearson kurtosis."""
    try:
        sample = np.asarray(values, dtype=float)
    except (TypeError, ValueError):
        return None
    if sample.ndim != 1 or len(sample) < MINIMUM_DSR_OBSERVATIONS:
        return None
    if not np.all(np.isfinite(sample)):
        return None
    centered = sample - np.mean(sample)
    second_moment = float(np.mean(np.square(centered)))
    if not np.isfinite(second_moment) or second_moment <= 0.0:
        return None
    skewness = float(np.mean(np.power(centered, 3)) / second_moment ** 1.5)
    kurtosis = float(np.mean(np.power(centered, 4)) / second_moment ** 2)
    if not np.isfinite(skewness) or not np.isfinite(kurtosis) or kurtosis < 1.0:
        return None
    return skewness, kurtosis


def _invalid_metrics(
    capital_denominator: float,
    status: str,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> dict[str, Any]:
    try:
        calendar = trading_session_contract(calendar_id)
    except ValueError:
        calendar = {
            "calendar_id": calendar_id,
            "version": "unsupported",
            "timezone": None,
            "reopen_hour": None,
        }
    return {
        "metric_version": METRIC_VERSION,
        "trading_session_calendar_id": calendar["calendar_id"],
        "trading_session_calendar_version": calendar["version"],
        "return_frequency": "trading_session",
        "annualization_frequency": ANNUALIZATION_FREQUENCY,
        "capital_denominator": float(capital_denominator),
        "calendar_verified": False,
        "observation_count": 0,
        "downside_observation_count": 0,
        "status": status,
        "sharpe_status": "unavailable",
        "sortino_status": "unavailable",
        "dsr_status": "ineligible",
        "dsr_eligible": False,
        "session_dates": [],
        "session_returns": [],
        "session_pnl": [],
        "sharpe_per_session": 0.0,
        "sharpe": 0.0,
        "sortino": 0.0,
        "max_drawdown": 0.0,
        "max_drawdown_pct": 0.0,
        "skewness": 0.0,
        "kurtosis": 3.0,
    }


def _calendar_from_bars(
    evaluated_bars: pd.DataFrame,
    calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> Optional[pd.Index]:
    bar_times = _bar_timestamps(evaluated_bars)
    if bar_times is None:
        return None
    try:
        parsed_bar_times = pd.to_datetime(bar_times, utc=True, errors="coerce")
    except (TypeError, ValueError):
        return None
    if parsed_bar_times.isna().any():
        return None
    return pd.Index(sorted(set(_session_keys(parsed_bar_times, calendar_id=calendar_id))))


def calculate_session_metrics(
    trades_df: pd.DataFrame,
    evaluated_bars: Optional[pd.DataFrame] = None,
    capital_denominator: float = DEFAULT_CAPITAL_DENOMINATOR,
    *,
    evaluated_session_labels: Optional[Iterable[Any]] = None,
    session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> dict[str, Any]:
    """Calculate canonical metrics from net P&L and an evidenced session calendar.

    ``evaluated_bars`` is the primary calendar source. ``evaluated_session_labels``
    is a validated seam for a caller that retained already-derived session-ending
    dates; labels are not interpreted as UTC bar timestamps.
    """
    if not np.isfinite(capital_denominator) or capital_denominator <= 0:
        raise ValueError("capital_denominator must be a finite positive number")
    try:
        calendar = trading_session_contract(session_calendar_id)
    except ValueError:
        return _invalid_metrics(
            capital_denominator,
            "unsupported_session_calendar",
            session_calendar_id,
        )
    if evaluated_bars is not None and evaluated_session_labels is not None:
        return _invalid_metrics(capital_denominator, "ambiguous_calendar", session_calendar_id)

    calendar_verified = False
    if evaluated_bars is not None:
        session_index = _calendar_from_bars(evaluated_bars, session_calendar_id)
        if session_index is None:
            return _invalid_metrics(capital_denominator, "malformed_calendar", session_calendar_id)
        if session_index.empty:
            return _invalid_metrics(capital_denominator, "empty_calendar", session_calendar_id)
        calendar_verified = True
    elif evaluated_session_labels is not None:
        session_index = _validated_session_labels(evaluated_session_labels)
        if session_index is None or session_index.empty:
            return _invalid_metrics(capital_denominator, "malformed_calendar", session_calendar_id)
        calendar_verified = True
    else:
        session_index = None

    if not isinstance(trades_df, pd.DataFrame):
        return _invalid_metrics(capital_denominator, "malformed", session_calendar_id)
    if trades_df.empty:
        if session_index is None:
            return _invalid_metrics(capital_denominator, "empty", session_calendar_id)
        trade_sessions = pd.Series(dtype=float)
    else:
        if "Profit" not in trades_df.columns or "CloseTime" not in trades_df.columns:
            return _invalid_metrics(capital_denominator, "malformed", session_calendar_id)
        try:
            profits = pd.to_numeric(trades_df["Profit"], errors="coerce").to_numpy(dtype=float)
            close_times = pd.to_datetime(trades_df["CloseTime"], utc=True, errors="coerce")
        except (TypeError, ValueError):
            return _invalid_metrics(capital_denominator, "malformed", session_calendar_id)
        if len(profits) == 0 or not np.all(np.isfinite(profits)) or close_times.isna().any():
            return _invalid_metrics(capital_denominator, "malformed", session_calendar_id)
        trade_sessions = pd.DataFrame(
            {
                "session": _session_keys(close_times, calendar_id=session_calendar_id),
                "profit": profits,
            }
        ).groupby("session", sort=True)["profit"].sum()

    if session_index is None:
        session_index = trade_sessions.index
    elif not set(trade_sessions.index).issubset(set(session_index)):
        return _invalid_metrics(capital_denominator, "trade_outside_calendar", session_calendar_id)

    session_pnl = trade_sessions.reindex(session_index, fill_value=0.0).sort_index()
    returns = session_pnl.to_numpy(dtype=float) / capital_denominator
    observation_count = len(returns)
    downside = np.minimum(returns - DOWNSIDE_TARGET, 0.0)
    downside_count = int(np.count_nonzero(downside < 0.0))
    result = _invalid_metrics(capital_denominator, "valid", session_calendar_id)
    result.update(
        calendar_verified=calendar_verified,
        trading_session_calendar_id=calendar["calendar_id"],
        trading_session_calendar_version=calendar["version"],
        observation_count=int(observation_count),
        downside_observation_count=downside_count,
        session_pnl=[float(value) for value in session_pnl.to_numpy()],
        session_returns=[float(value) for value in returns],
        session_dates=[value.date().isoformat() for value in session_pnl.index],
    )

    equity = capital_denominator + np.cumsum(session_pnl.to_numpy(dtype=float))
    equity_with_origin = np.concatenate(([capital_denominator], equity))
    drawdowns = np.maximum.accumulate(equity_with_origin) - equity_with_origin
    result["max_drawdown"] = float(np.max(drawdowns))
    result["max_drawdown_pct"] = float(np.max(drawdowns) / capital_denominator)

    downside_deviation = float(np.sqrt(np.mean(np.square(downside)))) if observation_count else 0.0
    if np.isfinite(downside_deviation) and downside_deviation > 0.0:
        result["sortino"] = float(
            np.mean(returns) / downside_deviation * np.sqrt(ANNUALIZATION_FREQUENCY)
        )
        result["sortino_status"] = "valid"
    else:
        result["sortino_status"] = "no_downside"

    if observation_count < MINIMUM_OBSERVATIONS:
        result["status"] = "insufficient_observations"
        result["sharpe_status"] = "insufficient_observations"
        return result

    sample_std = float(np.std(returns, ddof=SAMPLE_DDOF))
    mean_return = float(np.mean(returns))
    if not np.isfinite(sample_std) or sample_std == 0.0:
        result["status"] = "constant_returns"
        result["sharpe_status"] = "constant_returns"
        return result

    per_session_sharpe = mean_return / sample_std
    result["sharpe_per_session"] = float(per_session_sharpe)
    result["sharpe"] = float(per_session_sharpe * np.sqrt(ANNUALIZATION_FREQUENCY))
    result["sharpe_status"] = "valid"
    if result["sortino_status"] == "no_downside":
        result["status"] = "no_downside"

    moments = empirical_standardized_moments(returns)
    if moments is not None:
        result["skewness"], result["kurtosis"] = moments
        result["dsr_eligible"] = bool(calendar_verified)
        result["dsr_status"] = "eligible" if result["dsr_eligible"] else "ineligible"
    return result


def metric_contract(
    session_calendar_id: str = DEFAULT_TRADING_SESSION_CALENDAR_ID,
) -> dict[str, Any]:
    """Return serializable contract metadata for persisted result payloads."""
    calendar = trading_session_contract(session_calendar_id)
    return asdict(
        SessionMetricContract(
            trading_session_calendar_id=calendar["calendar_id"],
            trading_session_calendar_version=calendar["version"],
            timezone=calendar["timezone"],
            session_boundary_hour=calendar["reopen_hour"],
        )
    )
