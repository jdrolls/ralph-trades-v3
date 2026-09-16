"""
Data Loader for Ralph Trades V3.

V3.6.2: Refactored to use NinjaTrader exported data as primary source.
Removes DataBento dependency for cleaner, more accurate backtesting.

V3.8.2: Added parquet cache for stitched contract data.
- First load: Stitches all contract files and saves to parquet (~12s)
- Subsequent loads: Reads single parquet file (~0.3s) - 40x faster
- Auto-invalidates when new contract files are added

V3.9: Added pre-computed session close flags to parquet cache.
- Session close detection now instant in backtester (was 8s per run)
- Flags stored as 'is_session_close' column in parquet

V3.10: Class-level singleton cache with optional preloading.
- Zero-copy data access after first load (~0.001s vs ~0.3s)
- Preload all instruments at startup for maximum throughput
- Shared across all DataLoader instances in same process

NinjaTrader data provides:
- Actual exchange tick data (not sparse/sampled)
- Consistent with live trading behavior
- No forward-fill artifacts
"""

import fcntl
import hashlib
import io
import json
import os
import re
import stat as stat_module
import tempfile
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import pandas as pd
import numpy as np
from pathlib import Path
from typing import Any, Iterator, Optional, Dict, List, Union
import structlog
import pytz

from src.data.resampling import (
    SYNTHETIC_SOURCE_BAR,
    attach_cme_coverage_provenance,
    filter_selection_eligible,
    resample_ohlcv_with_coverage,
)
from src.utils.research_provenance import (
    DatasetRevisionChanged,
    SOURCE_CONTRACT_POLICY,
    source_manifest,
    source_signature,
)

log = structlog.get_logger()

# Supported timeframes for multi-timeframe analysis
VALID_TIMEFRAMES = {"1m", "2m", "5m", "10m", "15m", "30m", "60m"}

# Map our shorthand to pandas resample frequency strings
TIMEFRAME_TO_FREQ = {
    "1m": "1min",
    "2m": "2min",
    "5m": "5min",
    "10m": "10min",
    "15m": "15min",
    "30m": "30min",
    "60m": "60min",
}

# Eastern timezone (NinjaTrader exports in ET)
EASTERN_TZ = pytz.timezone("America/New_York")

# Session close configuration (Apex Trader Funding rules)
SESSION_CLOSE_HOUR = 16  # 4 PM ET
SESSION_CLOSE_MINUTE = 59  # :59

# Holiday early close times (hour, minute) - ET
HOLIDAY_EARLY_CLOSES = {
    # 2025 Early Closes
    "2025-01-20": (13, 0),
    "2025-05-23": (13, 0),
    "2025-07-03": (13, 0),
    "2025-11-28": (13, 0),  # Friday after Thanksgiving half-day (Wed 11-26 trades a full session)
    "2025-12-24": (13, 0),
    "2025-12-31": (13, 0),
    # 2026 Early Closes
    "2026-01-19": (13, 0),
    "2026-05-22": (13, 0),
    "2026-07-02": (13, 0),
    "2026-11-27": (13, 0),  # Friday after Thanksgiving half-day (Wed 11-25 trades a full session)
    "2026-12-24": (13, 0),
    "2026-12-31": (13, 0),
}

# #1684: Historical contract selection is a dataset property, not an incidental
# consequence of filesystem enumeration. Bump this identifier whenever any
# boundary or tie-break rule changes; it is persisted in each stitched manifest.
HISTORICAL_STITCH_POLICY_VERSION = "nt-history-roll-v1"
STITCH_MANIFEST_SCHEMA_VERSION = 1
SOURCE_QUIESCENCE_SECONDS = 2.0
MAX_NT_SOURCE_BYTES = 512 * 1024 * 1024

_INDEX_CONTRACTS = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD"}
_NON_INDEX_QUARTERLY = {
    "6A", "M6A", "6B", "M6B", "6C", "6E", "M6E", "6J", "6S", "6N", "6M",
    "SR3", "PA", "HE", "LE", "GF",
}
_MONTHLY_EARLY_ROLL_DAYS = {"CL": 7, "MCL": 7}
_QUARTERLY_MONTHS = {3, 6, 9, 12}
_VALID_CONTRACT_MONTHS = {
    **{symbol: _QUARTERLY_MONTHS for symbol in _INDEX_CONTRACTS | _NON_INDEX_QUARTERLY},
    **{symbol: _QUARTERLY_MONTHS for symbol in {"ZN", "ZB", "ZF", "ZT", "UB", "SR3"}},
    **{symbol: set(range(1, 13)) for symbol in {"CL", "MCL", "QM", "NG", "MNG"}},
    **{symbol: {2, 4, 6, 8, 12} for symbol in {"GC", "MGC"}},
    **{symbol: {3, 5, 7, 9, 12} for symbol in {"SI", "SIL", "HG", "ZC"}},
    "PL": {1, 4, 7, 10},
    "ZS": {1, 3, 5, 7, 8, 9, 11},
}
_MONTH_NAMES = {
    "JAN": 1, "JANUARY": 1, "FEB": 2, "FEBRUARY": 2,
    "MAR": 3, "MARCH": 3, "APR": 4, "APRIL": 4,
    "MAY": 5, "JUN": 6, "JUNE": 6, "JUL": 7, "JULY": 7,
    "AUG": 8, "AUGUST": 8, "SEP": 9, "SEPT": 9, "SEPTEMBER": 9,
    "OCT": 10, "OCTOBER": 10, "NOV": 11, "NOVEMBER": 11,
    "DEC": 12, "DECEMBER": 12,
}

HISTORICAL_STITCH_POLICY = {
    "version": HISTORICAL_STITCH_POLICY_VERSION,
    "selection": "all parseable <SYMBOL>_<CONTRACT>_1min.txt sources",
    "precedence": "one active contract per timestamp; intervals are [previous contract roll, this contract roll), with an open-ended latest contract",
    # Historical index caches intentionally use the established volume-roll
    # convention from Plans/ibkr-cache-rebuild.md. Live execution rolls later
    # (Tuesday of expiry week) for broker acceptance; the two policies serve
    # different purposes and must not be silently conflated.
    "index_roll": "third Friday of delivery month minus 8 calendar days, 00:00 America/New_York",
    "non_index_quarterly_roll": "delivery month day 15, 00:00 America/New_York",
    "physical_delivery_roll": "prior month day 25, 00:00 America/New_York",
    "physical_delivery_overrides": {"CL": "prior month day 18", "MCL": "prior month day 18"},
    "timezone": "America/New_York; ambiguous fall-back times use the standard-time occurrence; nonexistent spring-forward times shift forward one hour",
}


class SourceSnapshotError(RuntimeError):
    """A complete, stable historical source snapshot could not be proven."""


def stitch_manifest_path(cache_path: Path) -> Path:
    """Return the deterministic provenance sidecar path for a stitched cache."""
    return cache_path.with_name(cache_path.name.replace(".parquet", ".manifest.json"))


@contextmanager
def cache_file_lock(cache_path: Path) -> Iterator[None]:
    """Serialize read/merge/publish cycles for one cache across processes."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_name(f"{cache_path.name}.lock")
    if cache_path.parent.is_symlink() or lock_path.is_symlink():
        raise SourceSnapshotError(f"cache lock path is a symlink: {lock_path}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise SourceSnapshotError(f"cannot securely open cache lock {lock_path}: {exc}") from exc
    with os.fdopen(lock_fd, "a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _fsync_directory(path: Path) -> None:
    """Durably record a rename where the platform supports directory fsync."""
    try:
        dir_fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def atomic_write_parquet(df: pd.DataFrame, destination: Path, **kwargs: Any) -> None:
    """Publish parquet by same-directory write + fsync + atomic replace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp_path = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temp_path = Path(raw_temp_path)
    try:
        with os.fdopen(fd, "w+b") as temp_file:
            df.to_parquet(temp_file, **kwargs)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, destination)
        _fsync_directory(destination.parent)
    finally:
        temp_path.unlink(missing_ok=True)


def atomic_write_json(payload: Dict[str, Any], destination: Path) -> None:
    """Publish canonical JSON without exposing a partially written sidecar."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd, raw_temp_path = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temp_path = Path(raw_temp_path)
    try:
        with os.fdopen(fd, "wb") as temp_file:
            temp_file.write(encoded)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, destination)
        _fsync_directory(destination.parent)
    finally:
        temp_path.unlink(missing_ok=True)


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def _parse_contract_identity(symbol: str, path: Path) -> Dict[str, Any]:
    prefix, suffix = f"{symbol}_", "_1min.txt"
    if not path.name.startswith(prefix) or not path.name.endswith(suffix):
        raise SourceSnapshotError(f"unexpected source filename: {path.name}")
    token = path.name[len(prefix):-len(suffix)].upper().replace("_", "-")
    named = re.fullmatch(r"([A-Z]+)-?(\d{2}|\d{4})", token)
    numeric = re.fullmatch(r"(\d{1,2})-(\d{2}|\d{4})", token)
    if named:
        month = _MONTH_NAMES.get(named.group(1))
        year_text = named.group(2)
    elif numeric:
        month = int(numeric.group(1))
        year_text = numeric.group(2)
    else:
        month, year_text = None, ""
    if month is None or not 1 <= month <= 12:
        raise SourceSnapshotError(f"unparseable contract in source filename: {path.name}")
    year = int(year_text)
    if len(year_text) == 2:
        year += 2000
    if not 2000 <= year <= 2199:
        raise SourceSnapshotError(f"unsupported contract year in source filename: {path.name}")
    valid_months = _VALID_CONTRACT_MONTHS.get(symbol)
    if valid_months is None:
        raise SourceSnapshotError(
            f"no versioned contract cycle is declared for {symbol}: {path.name}"
        )
    if month not in valid_months:
        raise SourceSnapshotError(
            f"contract month {month:02d} is not valid for {symbol}: {path.name}"
        )
    return {
        "contract": f"{year:04d}-{month:02d}",
        "contract_token": token,
        "year": year,
        "month": month,
    }


def _historical_roll_start(symbol: str, year: int, month: int) -> pd.Timestamp:
    """Resolve the v1 historical activation boundary for a contract."""
    if symbol in _INDEX_CONTRACTS:
        boundary = _third_friday(year, month) - timedelta(days=8)
    elif symbol in _NON_INDEX_QUARTERLY:
        boundary = date(year, month, 15)
    else:
        previous_year = year if month > 1 else year - 1
        previous_month = month - 1 if month > 1 else 12
        day = 25 - _MONTHLY_EARLY_ROLL_DAYS.get(symbol, 0)
        boundary = date(previous_year, previous_month, day)
    local = EASTERN_TZ.localize(datetime.combine(boundary, datetime.min.time()))
    return pd.Timestamp(local.astimezone(pytz.UTC))


def stable_dataframe_hash(df: pd.DataFrame) -> str:
    """Content hash independent of source enumeration and parquet metadata."""
    digest = hashlib.sha256()
    digest.update(json.dumps([str(c) for c in df.columns], separators=(",", ":")).encode())
    digest.update(json.dumps([str(t) for t in df.dtypes], separators=(",", ":")).encode())
    digest.update(pd.util.hash_pandas_object(df, index=True, categorize=True).values.tobytes())
    return digest.hexdigest()


def _manifest_hash(payload: Dict[str, Any]) -> str:
    material = dict(payload)
    material.pop("manifest_sha256", None)
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _read_regular_source_bytes(path: Path, source_root: Path) -> tuple[bytes, os.stat_result]:
    """Read a bounded regular file without following a replaceable symlink."""
    root = source_root.resolve(strict=True)
    if path.is_symlink() or path.parent.resolve(strict=True) != root:
        raise SourceSnapshotError(f"source escapes export root or is a symlink: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SourceSnapshotError(f"cannot securely open source {path.name}: {exc}") from exc
    with os.fdopen(fd, "rb") as source_file:
        before = os.fstat(source_file.fileno())
        if not stat_module.S_ISREG(before.st_mode):
            raise SourceSnapshotError(f"source is not a regular file: {path.name}")
        age_seconds = (time.time_ns() - before.st_mtime_ns) / 1_000_000_000
        if age_seconds < SOURCE_QUIESCENCE_SECONDS:
            raise SourceSnapshotError(
                f"source is not quiescent ({age_seconds:.3f}s old): {path.name}"
            )
        if before.st_size > MAX_NT_SOURCE_BYTES:
            raise SourceSnapshotError(
                f"source exceeds {MAX_NT_SOURCE_BYTES} byte admission limit: {path.name}"
            )
        payload = source_file.read(MAX_NT_SOURCE_BYTES + 1)
        after_fd = os.fstat(source_file.fileno())
    if len(payload) > MAX_NT_SOURCE_BYTES or len(payload) != before.st_size:
        raise SourceSnapshotError(f"oversized or short source read: {path.name}")
    after_path = path.stat()
    identity_before = (
        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
    )
    identity_after_fd = (
        after_fd.st_dev, after_fd.st_ino, after_fd.st_size, after_fd.st_mtime_ns
    )
    identity_after_path = (
        after_path.st_dev, after_path.st_ino, after_path.st_size, after_path.st_mtime_ns
    )
    if identity_before != identity_after_fd or identity_before != identity_after_path:
        raise SourceSnapshotError(f"source changed while being read: {path.name}")
    return payload, before


def _source_fingerprint(path: Path) -> Dict[str, Any]:
    """Hash one quiescent file while proving its stat identity stayed fixed."""
    payload, snapshot = _read_regular_source_bytes(path, path.parent)
    return {
        "size_bytes": snapshot.st_size,
        "mtime_ns": snapshot.st_mtime_ns,
        "source_sha256": hashlib.sha256(payload).hexdigest(),
    }


def _validate_manifested_cache(
    cached: pd.DataFrame,
    manifest: Dict[str, Any],
    source_paths: Optional[List[Path]],
    symbol: str,
) -> bool:
    """Validate manifest/data identity and, when available, every source byte."""
    if not isinstance(manifest, dict):
        return False
    if (
        manifest.get("schema_version") != STITCH_MANIFEST_SCHEMA_VERSION
        or manifest.get("writer") != "ninjatrader-contract-stitch"
        or manifest.get("symbol") != symbol
        or manifest.get("policy") != HISTORICAL_STITCH_POLICY
    ):
        return False
    if manifest.get("manifest_sha256") != _manifest_hash(manifest):
        return False
    output = manifest.get("output", {})
    expected_output = {
        "rows": len(cached),
        "columns": [str(column) for column in cached.columns],
        "timestamp_start": cached.index[0].isoformat(),
        "timestamp_end": cached.index[-1].isoformat(),
        "dataset_sha256": stable_dataframe_hash(cached),
        "hash_algorithm": "pandas-hash-v1",
    }
    if output != expected_output:
        return False
    manifest_sources = manifest.get("sources")
    if not isinstance(manifest_sources, list) or not manifest_sources:
        return False
    if not all(isinstance(entry, dict) for entry in manifest_sources):
        return False
    selected_counts = [entry.get("selected_rows") for entry in manifest_sources]
    if not all(isinstance(count, int) and count > 0 for count in selected_counts):
        return False
    if sum(selected_counts) != len(cached):
        return False
    if source_paths is None:
        return True

    recorded = {entry.get("file"): entry for entry in manifest_sources}
    if len(recorded) != len(manifest_sources) or set(recorded) != {
        path.name for path in source_paths
    }:
        return False
    for path in sorted(source_paths):
        current = _source_fingerprint(path)
        expected = recorded[path.name]
        if any(expected.get(key) != value for key, value in current.items()):
            return False
    return True


def _revalidate_snapshot_sources(
    source_paths: List[Path],
    manifest: Dict[str, Any],
    *,
    source_root: Optional[Path] = None,
    symbol: Optional[str] = None,
) -> None:
    """Close the multi-file TOCTOU window immediately before publication."""
    if source_root is not None and symbol is not None:
        source_paths = sorted(source_root.glob(f"{symbol}_*_1min.txt"))
    recorded = {entry["file"]: entry for entry in manifest["sources"]}
    if set(recorded) != {path.name for path in source_paths}:
        raise SourceSnapshotError("source set changed during snapshot construction")
    for path in sorted(source_paths):
        current = _source_fingerprint(path)
        expected = recorded[path.name]
        if any(expected.get(key) != value for key, value in current.items()):
            raise SourceSnapshotError(f"source changed before publication: {path.name}")


def compute_session_close_flags(df: pd.DataFrame) -> np.ndarray:
    """
    V3.9: Pre-compute session close flags for all bars.

    This is done once at data load time and cached with the parquet file.
    Moves the expensive TZ conversion from backtest time to load time.

    Args:
        df: DataFrame with UTC DatetimeIndex

    Returns:
        Boolean numpy array indicating session close for each bar
    """
    # Convert to Eastern Time (this is the slow operation)
    times_idx = df.index
    if times_idx.tzinfo is None:
        times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
    else:
        times_et = times_idx.tz_convert(EASTERN_TZ)

    # Extract hours and minutes as numpy arrays
    hours = times_et.hour.values
    minutes = times_et.minute.values
    dates = times_et.strftime("%Y-%m-%d").values

    # Default: after 16:59 ET
    is_session_close = (hours > SESSION_CLOSE_HOUR) | (
        (hours == SESSION_CLOSE_HOUR) & (minutes >= SESSION_CLOSE_MINUTE)
    )

    # Handle holiday early closes
    for date_str, (close_h, close_m) in HOLIDAY_EARLY_CLOSES.items():
        mask = dates == date_str
        if mask.any():
            is_session_close[mask] = (hours[mask] > close_h) | (
                (hours[mask] == close_h) & (minutes[mask] >= close_m)
            )

    return is_session_close.astype(bool)


def _parse_ninjatrader_export(source: Any, source_name: str) -> pd.DataFrame:
    """Parse one NT export stream and enforce the minimum OHLCV contract."""
    if hasattr(source, "read"):
        raw = source.read()
    else:
        raw = Path(source).read_bytes()
    if isinstance(raw, str):
        raw = raw.encode()
    for line_number, line in enumerate(raw.splitlines(), start=1):
        if len(line.split(b";")) != 6:
            raise SourceSnapshotError(
                f"expected 6 fields at {source_name}:{line_number}"
            )
    df = pd.read_csv(
        io.BytesIO(raw),
        sep=";",
        header=None,
        names=["DateTime", "Open", "High", "Low", "Close", "Volume"],
    )
    if df.empty:
        raise SourceSnapshotError(f"empty NinjaTrader source: {source_name}")
    df["DateTime"] = pd.to_datetime(df["DateTime"], format="%Y%m%d %H%M%S")
    if df["DateTime"].isna().any():
        raise SourceSnapshotError(f"missing timestamp in NinjaTrader source: {source_name}")
    numeric_columns = ["Open", "High", "Low", "Close", "Volume"]
    for column in numeric_columns:
        df[column] = pd.to_numeric(df[column], errors="raise")
    if df[numeric_columns].isna().any().any():
        raise SourceSnapshotError(f"missing OHLCV value in NinjaTrader source: {source_name}")
    numeric_values = df[numeric_columns].to_numpy(dtype=float, copy=False)
    if not np.isfinite(numeric_values).all():
        raise SourceSnapshotError(f"non-finite OHLCV value in NinjaTrader source: {source_name}")
    invalid_ohlc = (
        (df["High"] < df[["Open", "Close", "Low"]].max(axis=1))
        | (df["Low"] > df[["Open", "Close", "High"]].min(axis=1))
        | (df["Volume"] < 0)
    )
    if invalid_ohlc.any():
        raise SourceSnapshotError(f"invalid OHLCV relationship in NinjaTrader source: {source_name}")

    # NT exports in exchange local time (ET for US futures). A fall-back hour can
    # appear only once in an individual contract export, so pandas cannot infer
    # which occurrence it represents. Pin it to standard time (ambiguous=False)
    # as part of the versioned stitch policy. Retained NT exports also contain a
    # sparse bar in the nonexistent spring-forward hour; advance such bars by one
    # hour while preserving their minutes, rather than collapsing them all onto
    # 03:00. A resulting collision is still rejected by the duplicate check.
    df["DateTime"] = (
        df["DateTime"]
        .dt.tz_localize(
            EASTERN_TZ,
            ambiguous=False,
            nonexistent=timedelta(hours=1),
        )
        .dt.tz_convert("UTC")
    )
    df.set_index("DateTime", inplace=True)
    df.sort_index(inplace=True)
    if df.index.has_duplicates:
        raise SourceSnapshotError(f"duplicate timestamp in NinjaTrader source: {source_name}")
    return df[numeric_columns]


def load_ninjatrader_export(file_path: str, resample: bool = False) -> pd.DataFrame:
    """
    Load NinjaTrader exported data file.

    NinjaTrader exports in format:
    YYYYMMDD HHMMSS;Open;High;Low;Close;Volume

    Example:
    20250126 230100;31.01;31.045;30.67;30.78;238

    Args:
        file_path: Path to NT export file (.txt)
        resample: If True, resample to continuous 1-min bars (usually not needed for NT data)

    Returns:
        DataFrame with Open, High, Low, Close, Volume and DatetimeIndex (UTC)
    """
    path = Path(file_path)
    if not path.exists():
        log.error("nt_export_not_found", path=file_path)
        return pd.DataFrame()

    try:
        df = _parse_ninjatrader_export(path, path.name)

        log.info(
            "nt_export_loaded",
            path=str(path.name),
            rows=len(df),
            start=str(df.index[0]),
            end=str(df.index[-1]),
        )

        result = df

        if resample:
            result = resample_to_continuous(result)

        return result

    except Exception as e:
        log.error("nt_export_load_failed", path=file_path, error=str(e))
        return pd.DataFrame()


def _capture_stable_nt_source(
    symbol: str, path: Path, source_root: Path
) -> Dict[str, Any]:
    """Read exactly one quiescent source version or reject the whole snapshot."""
    identity = _parse_contract_identity(symbol, path)
    payload, snapshot = _read_regular_source_bytes(path, source_root)
    frame = _parse_ninjatrader_export(io.BytesIO(payload), path.name)
    after_parse = path.stat()
    if (
        snapshot.st_dev, snapshot.st_ino, snapshot.st_size, snapshot.st_mtime_ns
    ) != (
        after_parse.st_dev, after_parse.st_ino, after_parse.st_size, after_parse.st_mtime_ns
    ):
        raise SourceSnapshotError(f"source changed while being parsed: {path.name}")

    return {
        **identity,
        "path": path,
        "frame": frame,
        "size_bytes": snapshot.st_size,
        "mtime_ns": snapshot.st_mtime_ns,
        "source_sha256": hashlib.sha256(payload).hexdigest(),
    }


def _build_stitched_snapshot(
    symbol: str, source_paths: List[Path], source_root: Optional[Path] = None
) -> tuple[pd.DataFrame, Dict[str, Any]]:
    """Build one deterministic historical dataset and its provenance manifest."""
    if not source_paths:
        raise SourceSnapshotError("no NinjaTrader sources matched")
    root = source_root or source_paths[0].parent
    sources = [
        _capture_stable_nt_source(symbol, path, root) for path in sorted(source_paths)
    ]
    sources.sort(key=lambda source: (source["year"], source["month"], source["path"].name))
    contracts = [source["contract"] for source in sources]
    if len(contracts) != len(set(contracts)):
        duplicates = sorted({contract for contract in contracts if contracts.count(contract) > 1})
        raise SourceSnapshotError(f"multiple sources declare the same contract: {duplicates}")

    roll_boundaries = [
        _historical_roll_start(symbol, source["year"], source["month"])
        for source in sources
    ]
    selected_frames: List[pd.DataFrame] = []
    manifest_sources: List[Dict[str, Any]] = []
    for position, source in enumerate(sources):
        frame = source["frame"]
        # A contract becomes front month when the preceding listed contract
        # rolls out, then remains active until its own roll boundary.
        active_from = None if position == 0 else roll_boundaries[position - 1]
        active_until = (
            None if position == len(sources) - 1 else roll_boundaries[position]
        )
        selected = frame
        if active_from is not None:
            selected = selected[selected.index >= active_from]
        if active_until is not None:
            selected = selected[selected.index < active_until]
        if selected.empty:
            raise SourceSnapshotError(
                f"roll policy selected zero rows from matched source: {source['path'].name}"
            )
        selected_frames.append(selected)
        manifest_sources.append(
            {
                "contract": source["contract"],
                "contract_token": source["contract_token"],
                "file": source["path"].name,
                "size_bytes": source["size_bytes"],
                "mtime_ns": source["mtime_ns"],
                "source_sha256": source["source_sha256"],
                "source_rows": len(frame),
                "source_timestamp_start": frame.index[0].isoformat(),
                "source_timestamp_end": frame.index[-1].isoformat(),
                "declared_roll_out": roll_boundaries[position].isoformat(),
                "selected_from": active_from.isoformat() if active_from is not None else None,
                "selected_until_exclusive": (
                    active_until.isoformat() if active_until is not None else None
                ),
                "selected_rows": len(selected),
            }
        )

    if not selected_frames:
        raise SourceSnapshotError("roll policy selected zero source rows")
    combined = pd.concat(selected_frames).sort_index()
    if combined.index.has_duplicates:
        raise SourceSnapshotError("roll policy produced duplicate output timestamps")

    manifest: Dict[str, Any] = {
        "schema_version": STITCH_MANIFEST_SCHEMA_VERSION,
        "writer": "ninjatrader-contract-stitch",
        "symbol": symbol,
        "policy": HISTORICAL_STITCH_POLICY,
        "sources": manifest_sources,
    }
    return combined, manifest


def _complete_stitch_manifest(
    manifest: Dict[str, Any], combined: pd.DataFrame
) -> Dict[str, Any]:
    completed = {
        **manifest,
        "output": {
            "rows": len(combined),
            "columns": [str(column) for column in combined.columns],
            "timestamp_start": combined.index[0].isoformat(),
            "timestamp_end": combined.index[-1].isoformat(),
            "dataset_sha256": stable_dataframe_hash(combined),
            "hash_algorithm": "pandas-hash-v1",
        },
    }
    completed["manifest_sha256"] = _manifest_hash(completed)
    return completed


def _validate_market_frame(df: pd.DataFrame, artifact_name: str) -> None:
    required = ["Open", "High", "Low", "Close", "Volume"]
    if df.empty:
        raise SourceSnapshotError(f"empty market-data artifact: {artifact_name}")
    missing = [column for column in required if column not in df.columns]
    if missing:
        raise SourceSnapshotError(
            f"market-data artifact missing {missing}: {artifact_name}"
        )
    if not isinstance(df.index, pd.DatetimeIndex):
        raise SourceSnapshotError(f"market-data index is not datetime: {artifact_name}")
    if df.index.hasnans or df.index.has_duplicates or not df.index.is_monotonic_increasing:
        raise SourceSnapshotError(
            f"market-data index is invalid, duplicate, or unsorted: {artifact_name}"
        )
    try:
        values = df[required].to_numpy(dtype=float, copy=False)
    except (TypeError, ValueError) as exc:
        raise SourceSnapshotError(
            f"market-data OHLCV is not numeric: {artifact_name}"
        ) from exc
    if not np.isfinite(values).all():
        raise SourceSnapshotError(f"market-data OHLCV is non-finite: {artifact_name}")
    invalid_ohlc = (
        (df["High"] < df[["Open", "Close", "Low"]].max(axis=1))
        | (df["Low"] > df[["Open", "Close", "High"]].min(axis=1))
        | (df["Volume"] < 0)
    )
    if invalid_ohlc.any():
        raise SourceSnapshotError(f"market-data OHLCV relationship is invalid: {artifact_name}")


def _read_complete_cache(cache_path: Path, symbol: str) -> pd.DataFrame:
    """Read and validate a complete cache artifact or fail closed."""
    try:
        with _open_regular_artifact(cache_path) as cache_file:
            cached = pd.read_parquet(cache_file)
        _validate_market_frame(cached, cache_path.name)
        return cached
    except Exception as exc:
        log.error("parquet_cache_read_failed", symbol=symbol, error=str(exc))
        if isinstance(exc, SourceSnapshotError):
            raise
        raise SourceSnapshotError(
            f"unreadable stitched cache for {symbol}: {exc}"
        ) from exc


@contextmanager
def _open_regular_artifact(path: Path) -> Iterator[Any]:
    """Open a cache artifact without following symlinks or path replacements."""
    if path.parent.is_symlink() or path.is_symlink():
        raise SourceSnapshotError(f"cache artifact is a symlink: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SourceSnapshotError(f"cannot securely open cache artifact {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as artifact:
        before = os.fstat(artifact.fileno())
        if not stat_module.S_ISREG(before.st_mode):
            raise SourceSnapshotError(f"cache artifact is not a regular file: {path}")
        yield artifact
        after_fd = os.fstat(artifact.fileno())
    try:
        after_path = path.stat()
    except OSError as exc:
        raise SourceSnapshotError(f"cache artifact changed while being read: {path}") from exc
    before_identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    after_fd_identity = (
        after_fd.st_dev, after_fd.st_ino, after_fd.st_size, after_fd.st_mtime_ns
    )
    after_path_identity = (
        after_path.st_dev, after_path.st_ino, after_path.st_size, after_path.st_mtime_ns
    )
    if before_identity != after_fd_identity or before_identity != after_path_identity:
        raise SourceSnapshotError(f"cache artifact changed while being read: {path}")


def _read_manifest(path: Path) -> Dict[str, Any]:
    """Read a provenance sidecar through the same secure artifact boundary."""
    with _open_regular_artifact(path) as manifest_file:
        return json.load(manifest_file)


def _read_fresh_source_cache(
    cache_path: Path, source_paths: List[Path], symbol: str
) -> Optional[pd.DataFrame]:
    """Return a proven-fresh cache, including legacy mtime-only compatibility."""
    if not cache_path.exists():
        return None
    manifest_path = stitch_manifest_path(cache_path)
    if cache_path.is_symlink() or manifest_path.is_symlink():
        return None
    try:
        cache_mtime = cache_path.stat().st_mtime_ns
        newest_source = max(path.stat().st_mtime_ns for path in source_paths)
        if cache_mtime <= newest_source:
            return None

        # Production caches created before #1684 have no sidecar. Preserve their
        # established mtime-based fast path so a deploy cannot replace a newer
        # canonical IBKR cache with the legacy NT source set merely because the
        # provenance format is new.
        cached = _read_complete_cache(cache_path, symbol)
        if cached.empty:
            return None
        if manifest_path.exists():
            manifest = _read_manifest(manifest_path)
            embedded = cached.attrs.get("ralph_stitch_manifest")
            if embedded != manifest:
                return None
        else:
            embedded = cached.attrs.get("ralph_stitch_manifest")
            manifest = embedded or None
        if manifest is not None and not _validate_manifested_cache(
            cached, manifest, source_paths, symbol
        ):
            return None
        # Fingerprinting can be slow enough for a newly delivered contract to
        # appear during validation. The accepted source set is the final
        # directory snapshot, not the first glob result.
        current_paths = sorted(cache_path.parent.parent.glob(f"{symbol}_*_1min.txt"))
        if [path.name for path in current_paths] != [path.name for path in source_paths]:
            return None
        return cached
    except Exception as exc:
        log.warning("parquet_cache_freshness_failed", symbol=symbol, error=str(exc))
        return None


def _no_source_cache_is_valid(
    cache_path: Path, cached: pd.DataFrame, symbol: str
) -> bool:
    """Validate embedded/sidecar provenance when a cache has no local sources."""
    manifest_path = stitch_manifest_path(cache_path)
    embedded = cached.attrs.get("ralph_stitch_manifest")
    if manifest_path.is_symlink():
        return False
    if manifest_path.exists():
        try:
            sidecar = _read_manifest(manifest_path)
        except Exception:
            return False
        if embedded != sidecar:
            return False
        return _validate_manifested_cache(cached, sidecar, None, symbol)
    if embedded:
        return _validate_manifested_cache(cached, embedded, None, symbol)
    return True


def resample_to_continuous(df: pd.DataFrame, freq: str = "1min") -> pd.DataFrame:
    """
    Resample sparse OHLCV data to continuous bars.

    Generally NOT needed for NinjaTrader data (which is already complete),
    but kept for compatibility with any sparse data sources.

    Args:
        df: Sparse OHLCV DataFrame with DatetimeIndex
        freq: Resample frequency (default "1min")

    Returns:
        DataFrame with continuous bars, gaps forward-filled
    """
    if df.empty:
        return df

    required = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in df.columns for col in required):
        log.warning("resample_missing_columns", found=df.columns.tolist())
        return df

    original_rows = len(df)

    full_range = pd.date_range(
        start=df.index.min(), end=df.index.max(), freq=freq, tz=df.index.tz
    )

    df_continuous = df.reindex(full_range)
    # Preserve provenance for downstream timeframe resampling.  The prices
    # below are intentionally retained for legacy display/indicator callers,
    # but they must never count as source coverage or selection evidence.
    original_slots = pd.DatetimeIndex(df.index).floor("min").unique()
    df_continuous[SYNTHETIC_SOURCE_BAR] = ~df_continuous.index.floor("min").isin(
        original_slots
    )

    # Forward-fill prices (OHLC)
    df_continuous["Close"] = df_continuous["Close"].ffill()
    df_continuous["Open"] = df_continuous["Open"].fillna(df_continuous["Close"])
    df_continuous["High"] = df_continuous["High"].fillna(df_continuous["Close"])
    df_continuous["Low"] = df_continuous["Low"].fillna(df_continuous["Close"])

    # Zero-fill volume
    df_continuous["Volume"] = df_continuous["Volume"].fillna(0)

    df_continuous = df_continuous.dropna(subset=["Close"])

    log.info(
        "resampled_to_continuous",
        original_rows=original_rows,
        continuous_rows=len(df_continuous),
        fill_ratio=round(len(df_continuous) / original_rows, 2)
        if original_rows > 0
        else 0,
    )

    return df_continuous[required + [SYNTHETIC_SOURCE_BAR]]


def resample_to_timeframe(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """
    Resample 1-minute OHLCV data to a higher timeframe.

    Uses proper OHLC aggregation:
    - Open: first value in period
    - High: max in period
    - Low: min in period
    - Close: last value in period
    - Volume: sum of period

    Args:
        df: DataFrame with OHLCV columns and DatetimeIndex (assumed 1-minute bars)
        timeframe: Target timeframe (e.g., "5m", "15m", "60m")

    Returns:
        DataFrame resampled to the target timeframe

    Raises:
        ValueError: If timeframe is not in VALID_TIMEFRAMES
    """
    if timeframe == "1m":
        return df

    if timeframe not in VALID_TIMEFRAMES:
        raise ValueError(
            f"Invalid timeframe '{timeframe}'. Must be one of: {VALID_TIMEFRAMES}"
        )

    if df.empty:
        return df

    # #827 (look-ahead fix): the shared helper keeps the aggregated bar at the
    # RIGHT edge of its [start, end) window while preserving the old closed-left
    # membership.  It also records source coverage rather than allowing
    # ``dropna()`` to mistake a partial source bucket for complete evidence.
    provenance = getattr(df, "attrs", {})
    resampled = resample_ohlcv_with_coverage(
        df,
        timeframe,
        freq=TIMEFRAME_TO_FREQ[timeframe],
        label="right",
        closed="left",
        session_windows=provenance.get("coverage_session_windows"),
        known_feed_gaps=provenance.get("known_feed_gaps"),
        known_no_trade_intervals=provenance.get("known_no_trade_intervals"),
    )

    log.debug(
        "resampled_to_timeframe",
        source_bars=len(df),
        target_timeframe=timeframe,
        target_bars=len(resampled),
        coverage=resampled.attrs.get("coverage_summary", {}),
    )

    return resampled


class DataLoader:
    """
    Data loader for Ralph Trades V3.

    V3.6.2: Uses NinjaTrader exports as primary data source.
    Falls back to parquet cache if NT data not available.

    V3.8.1: Added in-memory caching to avoid repeated disk loads.
    V3.8.2: Added parquet cache for stitched contract data.
            - First load: ~12s (stitch all contracts, save parquet)
            - Subsequent loads: ~0.3s (read single parquet file)
            - Auto-invalidates when new contract files arrive

    V3.10: Class-level singleton cache with preloading.
           - Shared across all instances in same process
           - Preload all instruments at startup for ~0.001s access
           - ~300x faster than disk access per call
    """

    # V3.10: Class-level singleton cache (shared across all instances)
    _global_cache: Dict[str, pd.DataFrame] = {}
    _global_cache_signatures: Dict[str, tuple] = {}
    _global_cache_provenance: Dict[str, dict] = {}
    _cache_initialized: bool = False
    _cache_memory_mb: float = 0.0
    # #1693: immutable HTF resamples keyed independently of 1m frames.
    _MAX_TF_CACHE = 64
    _tf_cache: OrderedDict = OrderedDict()
    _tf_hits: int = 0
    _tf_misses: int = 0

    def __init__(self, cache_dir: Optional[str] = None, preload: bool = False,
                 nt_exports_dir: Optional[str] = None,
                 strict_nt_exports: bool = False):
        # V3.8.1: Instance-level cache (deprecated in V3.10, kept for compatibility)
        # V3.10: Now uses class-level _global_cache instead
        self._data_cache: Dict[str, pd.DataFrame] = DataLoader._global_cache

        # NT exports directory (primary source)
        # Path: engine/data/nt_exports (go up 3 levels from src/data/loader.py)
        self.nt_exports_dir = (
            Path(nt_exports_dir).resolve()
            if nt_exports_dir
            else Path(__file__).parent.parent.parent / "data" / "nt_exports"
        )
        # A frozen discovery generation must never silently fall back to the
        # mutable legacy cache when its pinned canonical partition is absent.
        # Ordinary engine callers retain the historical fallback behavior.
        self.strict_nt_exports = bool(strict_nt_exports)

        # Load manifest if available
        self.manifest: Dict = {}
        manifest_path = self.nt_exports_dir / "manifest.json"
        if manifest_path.exists():
            try:
                with open(manifest_path) as f:
                    self.manifest = json.load(f)
                log.info(
                    "nt_manifest_loaded",
                    instruments=len(self.manifest.get("instruments", {})),
                )
            except Exception as e:
                log.warning("nt_manifest_load_failed", error=str(e))

        # Legacy parquet cache (fallback)
        if cache_dir:
            self.cache_dir = Path(cache_dir)
        else:
            vault_path = Path.home() / "vault" / "Trading" / "data" / "cache"
            if vault_path.exists():
                self.cache_dir = vault_path
            else:
                self.cache_dir = Path(__file__).parent.parent / "data" / "cache"

        if not self.cache_dir.exists():
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                log.warning("cache_dir_creation_failed", error=str(e))

        # A worker owns one immutable data epoch.  Source files changing under a
        # live worker are a correctness failure, not a reason to silently mix
        # bars from two revisions in one search cell.  The coordinator's forked
        # workers inherit the same already-loaded global cache and epoch source.
        self._pinned_source_signatures: Dict[str, tuple] = {}
        self._source_manifests: Dict[str, dict] = {}
        self._selected_source_paths: Dict[str, list[Path]] = {}
        self._selected_source_kinds: Dict[str, str] = {}
        self._selected_source_signatures: Dict[str, tuple] = {}
        self._identity_source_paths: Dict[str, list[Path]] = {}
        self._identity_source_kinds: Dict[str, str] = {}
        self.epoch_id = self._compute_epoch_id()

        # V3.10: Preload all instruments if requested
        if preload and not DataLoader._cache_initialized:
            self.preload_all_instruments()

    def _matching_source_paths(self, symbol: str) -> list[Path]:
        """Return all files that can contribute to ``symbol``'s dataset."""
        paths = list(self.nt_exports_dir.glob(f"{symbol}_*_1min.txt"))
        stitched = self.nt_exports_dir / "cache" / f"{symbol}_stitched.parquet"
        if stitched.exists():
            paths.append(stitched)
        legacy_cache_dir = getattr(self, "cache_dir", None)
        if legacy_cache_dir is not None:
            for name in (
                f"{symbol}.c.0.parquet",
                f"{symbol}.HOT.parquet",
                f"{symbol}.v.0.parquet",
            ):
                legacy = legacy_cache_dir / name
                if legacy.exists():
                    paths.append(legacy)
        return paths

    def _record_selected_source(
        self, symbol: str, kind: str, paths: List[Path], *,
        identity_kind: Optional[str] = None,
        identity_paths: Optional[List[Path]] = None,
    ) -> None:
        """Remember the exact decoder input (also supports legacy test loaders)."""
        if not hasattr(self, "_selected_source_paths"):
            self._selected_source_paths = {}
        if not hasattr(self, "_selected_source_kinds"):
            self._selected_source_kinds = {}
        if not hasattr(self, "_identity_source_paths"):
            self._identity_source_paths = {}
        if not hasattr(self, "_identity_source_kinds"):
            self._identity_source_kinds = {}
        self._selected_source_paths[symbol] = list(paths)
        self._selected_source_kinds[symbol] = kind
        self._identity_source_paths[symbol] = list(
            paths if identity_paths is None else identity_paths
        )
        self._identity_source_kinds[symbol] = identity_kind or kind
        if not hasattr(self, "_selected_source_signatures"):
            self._selected_source_signatures = {}
        self._selected_source_signatures[symbol] = source_signature(
            self._matching_source_paths(symbol)
        )

    def _assert_selected_source_unchanged(self, symbol: str) -> None:
        """Prove provenance still describes the snapshot that was decoded."""
        expected = getattr(self, "_selected_source_signatures", {}).get(symbol)
        if expected is None:
            return
        current = source_signature(self._matching_source_paths(symbol))
        if current != expected:
            raise DatasetRevisionChanged(
                f"dataset source changed between decode and provenance for {symbol}"
            )

    def _compute_epoch_id(self) -> str:
        """Cheap process-epoch marker; byte hashes live in per-symbol manifests."""
        all_paths = []
        if self.nt_exports_dir.exists():
            all_paths.extend(self.nt_exports_dir.glob("*_1min.txt"))
            all_paths.extend((self.nt_exports_dir / "cache").glob("*_stitched.parquet"))
        all_paths.extend(self.cache_dir.glob("*.parquet"))
        signature = source_signature(
            sorted(set(all_paths), key=lambda path: str(path))
        )
        return hashlib.sha256(
            json.dumps(signature, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _assert_epoch_unchanged(self, symbol: str) -> None:
        """Fail closed if a source revision changes after this worker pins it."""
        if symbol not in self._pinned_source_signatures:
            return
        current = source_signature(self._matching_source_paths(symbol))
        if current != self._pinned_source_signatures[symbol]:
            raise DatasetRevisionChanged(
                f"dataset source changed during pinned epoch {self.epoch_id} for {symbol}; "
                "start a new worker epoch deliberately"
            )

    def start_new_epoch(self, *, clear_cache: bool = True) -> str:
        """Deliberately adopt current source bytes after a refresh.

        This is intentionally explicit; ordinary ``get_data`` calls never
        switch epochs.  Callers should invoke it only between trials.
        """
        if clear_cache:
            DataLoader.clear_cache()
        self._pinned_source_signatures.clear()
        self._source_manifests.clear()
        self._selected_source_paths.clear()
        self._selected_source_kinds.clear()
        self._selected_source_signatures.clear()
        self._identity_source_paths.clear()
        self._identity_source_kinds.clear()
        self.epoch_id = self._compute_epoch_id()
        return self.epoch_id

    def get_source_manifest(
        self, instrument_id: str, *, frame: Optional[pd.DataFrame] = None,
        timeframes: Optional[List[str]] = None,
    ) -> dict:
        """Return the pinned, reconstructable manifest for an instrument."""
        symbol = instrument_id.split(".")[0].upper()
        self._assert_epoch_unchanged(symbol)
        self._assert_selected_source_unchanged(symbol)
        if symbol in self._source_manifests:
            manifest = dict(self._source_manifests[symbol])
        else:
            # Record the bytes actually decoded, not every candidate on disk.
            # Legacy parquet is eligible only when the canonical plane is
            # absent; a present-but-rejected NT source/cache fails closed.
            decoder_paths = getattr(self, "_selected_source_paths", {}).get(symbol, [])
            decoder_kind = getattr(self, "_selected_source_kinds", {}).get(
                symbol, "unavailable"
            )
            paths = getattr(self, "_identity_source_paths", {}).get(
                symbol, decoder_paths
            )
            kind = getattr(self, "_identity_source_kinds", {}).get(
                symbol, decoder_kind
            )
            manifest = source_manifest(
                symbol=symbol,
                source_kind=kind,
                paths=paths,
                rows=len(frame) if frame is not None else None,
                start=frame.index[0] if frame is not None and not frame.empty else None,
                end=frame.index[-1] if frame is not None and not frame.empty else None,
                timeframes=timeframes or ["1m"],
                source_contract_policy=SOURCE_CONTRACT_POLICY,
                decoder_kind=decoder_kind,
                decoder_paths=decoder_paths,
            )
            self._assert_selected_source_unchanged(symbol)
            stitch_manifest = (
                frame.attrs.get("ralph_stitch_manifest")
                if frame is not None
                else None
            )
            if stitch_manifest and kind == "ninjatrader_exports":
                stitched_files = {
                    entry["file"]: (
                        entry["size_bytes"], entry["source_sha256"]
                    )
                    for entry in stitch_manifest.get("sources", [])
                }
                research_files = {
                    entry["name"]: (entry["size"], entry["sha256"])
                    for entry in manifest.get("files", [])
                }
                if research_files != stitched_files:
                    raise DatasetRevisionChanged(
                        f"research provenance disagrees with stitched snapshot for {symbol}"
                    )
            self._source_manifests[symbol] = manifest
            selected_signature = getattr(
                self, "_selected_source_signatures", {}
            ).get(symbol)
            if selected_signature is None:
                selected_signature = source_signature(
                    self._matching_source_paths(symbol)
                )
            self._pinned_source_signatures[symbol] = selected_signature
        # Bounds/row count are properties of the evaluated frame and may differ
        # between train and holdout slices; they are not source identity.
        if frame is not None and not frame.empty:
            manifest["rows"] = len(frame)
            manifest["start"] = frame.index[0].isoformat()
            manifest["end"] = frame.index[-1].isoformat()
        if timeframes is not None:
            # Resampling requests are reconstruction metadata, not source-byte
            # identity, so widening this list must not invalidate the dataset.
            manifest["timeframes"] = sorted(
                set(manifest.get("timeframes", [])) | set(timeframes)
            )
        return manifest

    def get_dataset_provenance(self, instrument_id: str, frame: Optional[pd.DataFrame] = None,
                               timeframes: Optional[List[str]] = None) -> dict:
        """Compatibility alias used by the engine persistence layer."""
        return self.get_source_manifest(instrument_id, frame=frame, timeframes=timeframes)

    def preload_all_instruments(self) -> None:
        """
        V3.10: Preload all available instruments into memory.

        Call this at engine startup for maximum throughput.
        After preloading, get_data() returns in ~0.001s (vs ~0.3s from disk).

        Memory impact: ~100-200MB per instrument, ~2-3GB total for 25 instruments.
        """
        if DataLoader._cache_initialized:
            log.info(
                "cache_already_initialized", instruments=len(DataLoader._global_cache)
            )
            return

        instruments = self.get_available_instruments()
        log.info("preloading_all_instruments", count=len(instruments))

        loaded_count = 0
        total_rows = 0

        for symbol in instruments:
            if symbol not in DataLoader._global_cache:
                try:
                    df = self._load_from_nt_exports(symbol)
                    if df.empty:
                        continue
                    provenance = self.get_source_manifest(symbol, frame=df)
                    selected_signature = self._pinned_source_signatures[symbol]
                except (SourceSnapshotError, DatasetRevisionChanged) as exc:
                    # Reject only the affected instrument. Its absence is safer
                    # than either using a stale fallback or aborting preload for
                    # every otherwise healthy symbol.
                    log.error(
                        "preload_historical_snapshot_rejected",
                        symbol=symbol,
                        error=str(exc),
                    )
                    continue
                DataLoader._global_cache[symbol] = df
                DataLoader._global_cache_signatures[symbol] = selected_signature
                DataLoader._global_cache_provenance[symbol] = provenance
                loaded_count += 1
                total_rows += len(df)

        # Calculate memory usage
        total_bytes = sum(
            df.memory_usage(deep=True).sum() for df in DataLoader._global_cache.values()
        )
        DataLoader._cache_memory_mb = total_bytes / (1024 * 1024)
        DataLoader._cache_initialized = True

        log.info(
            "preload_complete",
            instruments=loaded_count,
            total_rows=total_rows,
            memory_mb=round(DataLoader._cache_memory_mb, 1),
        )

    @classmethod
    def get_cache_stats(cls) -> Dict:
        """Return cache statistics for monitoring."""
        return {
            "initialized": cls._cache_initialized,
            "instruments_cached": len(cls._global_cache),
            "memory_mb": round(cls._cache_memory_mb, 1),
            "symbols": list(cls._global_cache.keys()),
            "tf_cache_size": len(cls._tf_cache),
            "tf_hits": cls._tf_hits,
            "tf_misses": cls._tf_misses,
        }

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the global cache (useful for testing)."""
        cls._global_cache.clear()
        cls._global_cache_signatures.clear()
        cls._global_cache_provenance.clear()
        cls._tf_cache.clear()
        cls._tf_hits = 0
        cls._tf_misses = 0
        cls._cache_initialized = False
        cls._cache_memory_mb = 0.0
        from src.backtest.prepared_inputs import clear_prepared_cache

        clear_prepared_cache()
        log.info("cache_cleared")

    @staticmethod
    def _jsonable_coverage_value(value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if hasattr(value, "isoformat"):
            try:
                return value.isoformat()
            except (TypeError, ValueError):
                return str(value)
        if isinstance(value, dict):
            return {str(key): DataLoader._jsonable_coverage_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [DataLoader._jsonable_coverage_value(item) for item in value]
        return str(value)

    @staticmethod
    def _coverage_provenance_stamp(frame: pd.DataFrame) -> str:
        """Stable hash of 1m coverage attrs. Missing keys become an explicit 'none'."""
        attrs = getattr(frame, "attrs", {}) or {}
        payload: Dict[str, Any] = {}
        for key in (
            "coverage_session_windows",
            "known_feed_gaps",
            "known_no_trade_intervals",
        ):
            if key not in attrs or attrs[key] is None:
                payload[key] = "none"
            else:
                payload[key] = DataLoader._jsonable_coverage_value(attrs[key])
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_tf_cache_key(
        *,
        symbol: str,
        signature: tuple,
        timeframe: str,
        resample: bool,
        selection_eligible: bool,
        coverage_stamp: str,
    ) -> tuple:
        from src.utils import trading_calendar as trading_calendar_mod

        return (
            symbol,
            signature,
            timeframe,
            bool(resample),
            trading_calendar_mod.DEFAULT_TRADING_SESSION_CALENDAR_ID,
            trading_calendar_mod.TRADING_SESSION_CALENDAR_VERSION,
            trading_calendar_mod.APEX_EARLY_CLOSES_VERSION,
            bool(selection_eligible),
            coverage_stamp,
        )

    @classmethod
    def _tf_cache_get(cls, key: tuple) -> Optional[pd.DataFrame]:
        cached = cls._tf_cache.get(key)
        if cached is None:
            cls._tf_misses += 1
            return None
        cls._tf_cache.move_to_end(key)
        cls._tf_hits += 1
        return cached.copy()

    @classmethod
    def _tf_cache_put(cls, key: tuple, frame: pd.DataFrame) -> pd.DataFrame:
        stored = frame.copy()
        cls._tf_cache[key] = stored
        cls._tf_cache.move_to_end(key)
        while len(cls._tf_cache) > cls._MAX_TF_CACHE:
            cls._tf_cache.popitem(last=False)
        return stored.copy()

    @classmethod
    def _drop_tf_cache_for_symbol(cls, symbol: str) -> None:
        stale = [key for key in cls._tf_cache if key and key[0] == symbol]
        for key in stale:
            del cls._tf_cache[key]

    def get_available_instruments(self) -> List[str]:
        """Return list of instruments with NT data available."""
        if self.manifest and "instruments" in self.manifest:
            return list(self.manifest["instruments"].keys())

        # Fallback: scan directory
        if self.nt_exports_dir.exists():
            files = list(self.nt_exports_dir.glob("*_1min.txt"))
            return [f.stem.split("_")[0] for f in files]

        return []

    def get_data(
        self, instrument_id: str, timeframe: str = "1m", resample: bool = False
    ) -> pd.DataFrame:
        """
        Load data for an instrument.

        V3.6.2: Prioritizes NinjaTrader exports over legacy parquet cache.
        V3.8.1: Added in-memory caching for massive speedup.

        Args:
            instrument_id: Instrument symbol (e.g., "NQ", "ES", "SIL")
            timeframe: Data timeframe (default "1m", only 1m supported currently)
            resample: If True, resample sparse data to continuous bars (default False)
                      Note: NT data is already complete, so this is usually not needed.
        """
        # Normalize symbol (strip any suffix like .v.0)
        base_symbol = instrument_id.split(".")[0].upper()
        if not re.fullmatch(r"[A-Z0-9]+", base_symbol):
            log.error("invalid_instrument_id", instrument_id=instrument_id)
            return pd.DataFrame()

        self._assert_epoch_unchanged(base_symbol)

        # V3.8.1: Check in-memory cache first.  The old symbol-only cache was
        # unsafe after a refresh; compare the cheap source signature before
        # reusing inherited/preloaded bytes.
        if base_symbol in self._data_cache:
            cached_signature = DataLoader._global_cache_signatures.get(base_symbol)
            current_signature = source_signature(self._matching_source_paths(base_symbol))
            if cached_signature is not None and current_signature != cached_signature:
                log.warning(
                    "dataset_cache_revision_changed",
                    symbol=base_symbol,
                    epoch=self.epoch_id,
                )
                DataLoader._global_cache.pop(base_symbol, None)
                DataLoader._global_cache_signatures.pop(base_symbol, None)
                DataLoader._global_cache_provenance.pop(base_symbol, None)
                self._source_manifests.pop(base_symbol, None)
                DataLoader._drop_tf_cache_for_symbol(base_symbol)
                from src.backtest.prepared_inputs import clear_prepared_cache

                clear_prepared_cache()
            else:
                df = self._data_cache[base_symbol]
                df = attach_cme_coverage_provenance(df, base_symbol)
                if base_symbol not in self._source_manifests:
                    cached_manifest = DataLoader._global_cache_provenance.get(base_symbol)
                    if cached_manifest is not None:
                        self._source_manifests[base_symbol] = dict(cached_manifest)
                        if cached_signature is not None:
                            self._pinned_source_signatures[base_symbol] = cached_signature
                if resample:
                    df = resample_to_continuous(df)
                self.get_source_manifest(base_symbol, frame=self._data_cache[base_symbol])
                return df

        # 1. Try NinjaTrader export (primary source)
        try:
            df = self._load_from_nt_exports(base_symbol)
        except SourceSnapshotError as exc:
            # A present-but-rejected canonical source/cache is not equivalent to
            # "NT data absent". Fail closed for this symbol without falling
            # through to the legacy DataBento plane or aborting a multi-symbol
            # batch that can safely skip the affected instrument.
            log.error(
                "canonical_historical_snapshot_rejected",
                symbol=base_symbol,
                error=str(exc),
            )
            return pd.DataFrame()
        if not df.empty:
            df = attach_cme_coverage_provenance(df, base_symbol)
            # Cache it for future use
            provenance = self.get_source_manifest(base_symbol, frame=df)
            selected_signature = self._pinned_source_signatures[base_symbol]
            self._data_cache[base_symbol] = df
            DataLoader._global_cache_signatures[base_symbol] = selected_signature
            DataLoader._global_cache_provenance[base_symbol] = provenance
            if resample:
                df = resample_to_continuous(df)
            return df

        # 2. Fallback to legacy parquet cache.  A pinned discovery replay is
        # intentionally fail-closed here: using a different cache would mix
        # data generations while producing a seemingly valid replay.
        if self.strict_nt_exports:
            log.error("pinned_nt_data_not_found", symbol=base_symbol)
            self._record_selected_source(base_symbol, "unavailable", [])
            self.get_source_manifest(base_symbol)
            return pd.DataFrame()
        log.warning(
            "nt_data_not_found_trying_cache",
            symbol=base_symbol,
        )
        df = self._load_from_parquet_cache(base_symbol)
        if not df.empty:
            df = attach_cme_coverage_provenance(df, base_symbol)
            # Cache it for future use
            provenance = self.get_source_manifest(base_symbol, frame=df)
            selected_signature = self._pinned_source_signatures[base_symbol]
            self._data_cache[base_symbol] = df
            DataLoader._global_cache_signatures[base_symbol] = selected_signature
            DataLoader._global_cache_provenance[base_symbol] = provenance
            if resample:
                df = resample_to_continuous(df)
            return df

        log.error("data_not_found", symbol=instrument_id)
        self._record_selected_source(base_symbol, "unavailable", [])
        self.get_source_manifest(base_symbol)
        return pd.DataFrame()

    def _load_from_nt_exports(self, symbol: str) -> pd.DataFrame:
        """
        Load data from NinjaTrader exports directory.

        V3.6.3: Stitches multiple contract files together for continuous data.
        V3.8.2: Added parquet cache for 40x faster subsequent loads.
        #1684: Versioned roll policy, stable source snapshots, provenance, and
        atomic/serialized cache publication.

        Cache invalidation: Rebuilds if any source file is newer than cache.
        """
        if not self.nt_exports_dir.exists():
            return pd.DataFrame()
        if not re.fullmatch(r"[A-Z0-9]+", symbol):
            raise SourceSnapshotError(f"invalid instrument symbol: {symbol!r}")

        pattern = f"{symbol}_*_1min.txt"

        # V3.8.2: parquet cache path (also the IBKR-backfill output path).
        cache_dir = self.nt_exports_dir / "cache"
        cache_path = cache_dir / f"{symbol}_stitched.parquet"

        # Every existence/freshness decision occurs inside the per-symbol lock.
        # Multiple workers can miss together at startup, and a new source can be
        # delivered while another process is validating the prior source set.
        with cache_file_lock(cache_path):
            matches = sorted(self.nt_exports_dir.glob(pattern))
            source_set_appeared = False
            if not matches:
                # #813: On hosts without retained NT exports, IBKR backfill's
                # complete cache is the canonical historical input.
                if not cache_path.exists():
                    matches = sorted(self.nt_exports_dir.glob(pattern))
                    if not matches:
                        return pd.DataFrame()
                    source_set_appeared = True
                else:
                    cached = _read_complete_cache(cache_path, symbol)
                    if not _no_source_cache_is_valid(cache_path, cached, symbol):
                        log.error("parquet_cache_manifest_invalid", symbol=symbol)
                        raise SourceSnapshotError(
                            f"stitched cache manifest/hash invalid for {symbol}"
                        )
                    matches = sorted(self.nt_exports_dir.glob(pattern))
                    if not matches:
                        self._record_selected_source(
                            symbol, "stitched_parquet", [cache_path]
                        )
                        log.info(
                            "parquet_cache_hit_no_source",
                            symbol=symbol,
                            rows=len(cached),
                            cache_file=cache_path.name,
                        )
                        return cached
                    source_set_appeared = True
                if source_set_appeared:
                    log.info(
                        "nt_source_set_appeared_during_cache_read",
                        symbol=symbol,
                        contracts=len(matches),
                    )
            fresh = (
                None
                if source_set_appeared
                else _read_fresh_source_cache(cache_path, matches, symbol)
            )
            if fresh is not None:
                self._record_selected_source(
                    symbol,
                    "stitched_parquet",
                    [cache_path],
                    identity_kind="ninjatrader_exports",
                    identity_paths=matches,
                )
                log.info(
                    "parquet_cache_hit",
                    symbol=symbol,
                    rows=len(fresh),
                    cache_file=cache_path.name,
                )
                return fresh
            matches = sorted(self.nt_exports_dir.glob(pattern))

            try:
                combined, manifest = _build_stitched_snapshot(
                    symbol, matches, self.nt_exports_dir
                )

                # V3.9: Pre-compute session close flags (expensive TZ conversion done once)
                log.info(
                    "computing_session_close_flags", symbol=symbol, rows=len(combined)
                )
                combined["is_session_close"] = compute_session_close_flags(combined)
                manifest = _complete_stitch_manifest(manifest, combined)
                # The same deterministic manifest is embedded in the parquet so
                # provenance remains inseparable from the data even if a crash
                # occurs between the two atomic final-path renames.
                combined.attrs["ralph_stitch_manifest"] = manifest
                _revalidate_snapshot_sources(
                    matches,
                    manifest,
                    source_root=self.nt_exports_dir,
                    symbol=symbol,
                )

                # A stale sidecar must never describe a newly published parquet.
                # If publication is interrupted, readers see either the prior full
                # cache or the new full cache; no direct write touches the final path.
                manifest_path = stitch_manifest_path(cache_path)
                manifest_path.unlink(missing_ok=True)
                atomic_write_parquet(combined, cache_path, compression="snappy")
                atomic_write_json(manifest, manifest_path)
                log.info(
                    "parquet_cache_saved",
                    symbol=symbol,
                    rows=len(combined),
                    cache_file=cache_path.name,
                    has_session_close=True,
                    policy_version=HISTORICAL_STITCH_POLICY_VERSION,
                    manifest_file=manifest_path.name,
                )
                log.info(
                    "nt_contracts_stitched",
                    symbol=symbol,
                    contracts=len(matches),
                    total_rows=len(combined),
                    start=str(combined.index[0]),
                    end=str(combined.index[-1]),
                )
                self._record_selected_source(
                    symbol, "ninjatrader_exports", matches
                )
                return combined
            except Exception as exc:
                # Fail loudly on the new source revision. Returning the prior
                # cache as an ordinary non-empty frame would make callers cache
                # stale evidence without any degraded status; falling through to
                # a different data plane would be equally ambiguous.
                log.error("nt_snapshot_build_failed", symbol=symbol, error=str(exc))
                raise SourceSnapshotError(
                    f"refusing incomplete historical snapshot for {symbol}: {exc}"
                ) from exc

    def _load_from_parquet_cache(self, symbol: str) -> pd.DataFrame:
        """Load data from legacy parquet cache (DataBento format)."""
        candidates = [
            f"{symbol}.c.0.parquet",
            f"{symbol}.HOT.parquet",
            f"{symbol}.v.0.parquet",
        ]

        file_path = None
        for cand in candidates:
            p = self.cache_dir / cand
            if p.exists():
                file_path = p
                break

        if not file_path:
            return pd.DataFrame()

        try:
            df = pd.read_parquet(file_path)
            self._record_selected_source(symbol, "legacy_parquet", [file_path])

            # Normalize columns
            df.columns = [c.capitalize() for c in df.columns]

            required = ["Open", "High", "Low", "Close", "Volume"]
            if not all(col in df.columns for col in required):
                log.error(
                    "missing_columns", required=required, found=df.columns.tolist()
                )
                return pd.DataFrame()

            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index, utc=True)

            df.sort_index(inplace=True)

            log.info(
                "parquet_cache_loaded",
                symbol=symbol,
                rows=len(df),
                start=str(df.index[0]),
                end=str(df.index[-1]),
            )

            return df[required]

        except Exception as e:
            log.error("parquet_load_error", error=str(e), symbol=symbol)
            return pd.DataFrame()

    def get_multi_timeframe_data(
        self,
        instrument_id: str,
        timeframes: List[str] = None,
        resample: bool = False,
    ) -> Dict[str, pd.DataFrame]:
        """
        Load 1-minute data and resample to multiple timeframes.

        This is the primary method for multi-timeframe strategy support.
        Loads 1m data once and efficiently resamples to all requested timeframes.

        Args:
            instrument_id: Instrument symbol (e.g., "NQ", "ES", "SIL")
            timeframes: List of timeframes to return (default: ["1m"])
                       Valid: "1m", "2m", "5m", "10m", "15m", "30m", "60m"
            resample: If True, resample sparse 1m data to continuous bars first

        Returns:
            Dict mapping timeframe strings to DataFrames.
            Example: {"1m": df_1m, "5m": df_5m, "15m": df_15m}

        Example:
            >>> loader = DataLoader()
            >>> data = loader.get_multi_timeframe_data("NQ", ["1m", "5m", "15m"])
            >>> df_1m = data["1m"]  # Original 1-minute bars
            >>> df_5m = data["5m"]  # Resampled 5-minute bars
        """
        if timeframes is None:
            timeframes = ["1m"]

        # Validate timeframes
        for tf in timeframes:
            if tf not in VALID_TIMEFRAMES:
                raise ValueError(
                    f"Invalid timeframe '{tf}'. Must be one of: {VALID_TIMEFRAMES}"
                )

        # Load base 1-minute data
        df_1m = self.get_data(instrument_id, resample=resample)

        if df_1m.empty:
            # Return empty DataFrames for all requested timeframes
            return {tf: pd.DataFrame() for tf in timeframes}

        # ``resample=True`` is a legacy display/compatibility option that may
        # insert forward-filled 1m rows. Multi-timeframe loading is a strategy-
        # selection path, so its 1m member must expose only real source bars.
        df_1m_evidence = df_1m
        if SYNTHETIC_SOURCE_BAR in df_1m.columns:
            df_1m_evidence = df_1m.loc[
                ~df_1m[SYNTHETIC_SOURCE_BAR].fillna(False).astype(bool)
            ].copy()
            df_1m_evidence.attrs.update(df_1m.attrs)

        # Build result dict
        result: Dict[str, pd.DataFrame] = {}
        base_symbol = instrument_id.split(".")[0].upper()
        # Only cache HTF frames against a pinned dataset identity. An invented
        # empty signature cannot be invalidated later (mismatch requires a
        # stored signature), so unpinned loads recompute.
        pinned_signature = DataLoader._global_cache_signatures.get(base_symbol)
        coverage_stamp = DataLoader._coverage_provenance_stamp(df_1m)

        for tf in timeframes:
            if tf == "1m":
                result["1m"] = df_1m_evidence
            else:
                # Research/selection consumers must never score a partial
                # aggregate as valid evidence.  Keep the rejected-bar counts
                # in DataFrame.attrs so a thin-data verdict is explainable;
                # direct resample_to_timeframe callers still receive all rows
                # with their explicit coverage status for diagnostics.
                tf_key = None
                if pinned_signature is not None:
                    tf_key = DataLoader._build_tf_cache_key(
                        symbol=base_symbol,
                        signature=pinned_signature,
                        timeframe=tf,
                        resample=bool(resample),
                        selection_eligible=True,
                        coverage_stamp=coverage_stamp,
                    )
                    cached_tf = DataLoader._tf_cache_get(tf_key)
                    if cached_tf is not None:
                        result[tf] = cached_tf
                        continue
                else:
                    DataLoader._tf_misses += 1
                raw_resampled = resample_to_timeframe(df_1m, tf)
                filtered = filter_selection_eligible(raw_resampled)
                rejected = int(len(raw_resampled) - len(filtered))
                if rejected:
                    log.warning(
                        "resample_selection_coverage_rejected",
                        instrument=instrument_id,
                        timeframe=tf,
                        rejected_bars=rejected,
                        coverage=raw_resampled.attrs.get("coverage_summary", {}),
                    )
                if tf_key is not None:
                    result[tf] = DataLoader._tf_cache_put(tf_key, filtered)
                else:
                    result[tf] = filtered.copy()

        log.info(
            "multi_timeframe_data_loaded",
            instrument=instrument_id,
            timeframes=timeframes,
            bars_1m=len(df_1m),
            bars_per_tf={tf: len(result[tf]) for tf in timeframes},
        )

        return result


if __name__ == "__main__":
    # Test
    loader = DataLoader()

    print("Available instruments:", loader.get_available_instruments())
    print()

    # Test loading
    for symbol in ["NQ", "SIL", "GC"]:
        df = loader.get_data(symbol)
        if not df.empty:
            print(f"{symbol}: {len(df)} bars from {df.index[0]} to {df.index[-1]}")
        else:
            print(f"{symbol}: No data")

    # Test multi-timeframe loading
    print("\n--- Multi-Timeframe Test ---")
    data = loader.get_multi_timeframe_data("NQ", ["1m", "5m", "15m", "60m"])
    for tf, df in data.items():
        if not df.empty:
            print(f"  {tf}: {len(df)} bars")
        else:
            print(f"  {tf}: No data")
