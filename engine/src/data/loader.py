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

import hashlib
import json
import pandas as pd
import numpy as np
from pathlib import Path
from typing import Optional, Dict, List, Union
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
        # Read the file - NT uses semicolons
        df = pd.read_csv(
            path,
            sep=";",
            header=None,
            names=["DateTime", "Open", "High", "Low", "Close", "Volume"],
        )

        # Parse datetime - format is "YYYYMMDD HHMMSS"
        df["DateTime"] = pd.to_datetime(df["DateTime"], format="%Y%m%d %H%M%S")

        # NT exports in exchange local time (ET for US futures)
        # Convert to UTC for consistency
        # Handle DST transitions with nonexistent/ambiguous times
        df["DateTime"] = (
            df["DateTime"]
            .dt.tz_localize(EASTERN_TZ, ambiguous="infer", nonexistent="shift_forward")
            .dt.tz_convert("UTC")
        )

        df.set_index("DateTime", inplace=True)
        df.sort_index(inplace=True)

        log.info(
            "nt_export_loaded",
            path=str(path.name),
            rows=len(df),
            start=str(df.index[0]),
            end=str(df.index[-1]),
        )

        result = df[["Open", "High", "Low", "Close", "Volume"]]

        if resample:
            result = resample_to_continuous(result)

        return result

    except Exception as e:
        log.error("nt_export_load_failed", path=file_path, error=str(e))
        return pd.DataFrame()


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

    def __init__(self, cache_dir: Optional[str] = None, preload: bool = False):
        # V3.8.1: Instance-level cache (deprecated in V3.10, kept for compatibility)
        # V3.10: Now uses class-level _global_cache instead
        self._data_cache: Dict[str, pd.DataFrame] = DataLoader._global_cache

        # NT exports directory (primary source)
        # Path: engine/data/nt_exports (go up 3 levels from src/data/loader.py)
        self.nt_exports_dir = (
            Path(__file__).parent.parent.parent / "data" / "nt_exports"
        )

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
        for name in (f"{symbol}.c.0.parquet", f"{symbol}.HOT.parquet", f"{symbol}.v.0.parquet"):
            legacy = self.cache_dir / name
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
        if symbol in self._source_manifests:
            manifest = dict(self._source_manifests[symbol])
        else:
            # Record the bytes actually decoded, not every candidate on disk.
            # A malformed NT export can legitimately fall back to legacy
            # parquet; claiming the NT candidate would make reconstruction lie.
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
            self._source_manifests[symbol] = manifest
            self._pinned_source_signatures[symbol] = source_signature(
                self._matching_source_paths(symbol)
            )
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
                df = self._load_from_nt_exports(symbol)
                if not df.empty:
                    DataLoader._global_cache[symbol] = df
                    DataLoader._global_cache_signatures[symbol] = source_signature(
                        self._matching_source_paths(symbol)
                    )
                    DataLoader._global_cache_provenance[symbol] = self.get_source_manifest(
                        symbol, frame=df
                    )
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
        }

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the global cache (useful for testing)."""
        cls._global_cache.clear()
        cls._global_cache_signatures.clear()
        cls._global_cache_provenance.clear()
        cls._cache_initialized = False
        cls._cache_memory_mb = 0.0
        log.info("cache_cleared")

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
        df = self._load_from_nt_exports(base_symbol)
        if not df.empty:
            df = attach_cme_coverage_provenance(df, base_symbol)
            # Cache it for future use
            self._data_cache[base_symbol] = df
            DataLoader._global_cache_signatures[base_symbol] = source_signature(
                self._matching_source_paths(base_symbol)
            )
            DataLoader._global_cache_provenance[base_symbol] = self.get_source_manifest(
                base_symbol, frame=df
            )
            if resample:
                df = resample_to_continuous(df)
            return df

        # 2. Fallback to legacy parquet cache
        log.warning(
            "nt_data_not_found_trying_cache",
            symbol=base_symbol,
        )
        df = self._load_from_parquet_cache(base_symbol)
        if not df.empty:
            df = attach_cme_coverage_provenance(df, base_symbol)
            # Cache it for future use
            self._data_cache[base_symbol] = df
            DataLoader._global_cache_signatures[base_symbol] = source_signature(
                self._matching_source_paths(base_symbol)
            )
            DataLoader._global_cache_provenance[base_symbol] = self.get_source_manifest(
                base_symbol, frame=df
            )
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

        Cache invalidation: Rebuilds if any source file is newer than cache.
        """
        if not self.nt_exports_dir.exists():
            return pd.DataFrame()

        # Find all matching files for this symbol
        pattern = f"{symbol}_*_1min.txt"
        matches = list(self.nt_exports_dir.glob(pattern))

        # V3.8.2: parquet cache path (also the IBKR-backfill output path).
        cache_dir = self.nt_exports_dir / "cache"
        cache_path = cache_dir / f"{symbol}_stitched.parquet"

        # #813: No NinjaTrader .txt source files present (e.g. ralph-live post-#743,
        # where the NT exports were Syncthing-only and are no longer in the code
        # path). scripts/ibkr_backfill.py writes the stitched parquet DIRECTLY to
        # cache/ — its own docstring calls it "the parquet cache used by the engine's
        # DataLoader". With no source files there is nothing newer to invalidate the
        # cache against, so load the backfill-produced cache parquet directly.
        # Without this the freshly-filled cache is unreachable on ralph-live and
        # rebacktest_winners.py fails data_not_found for every symbol (#813).
        if not matches:
            if cache_path.exists():
                try:
                    df = pd.read_parquet(cache_path)
                    self._record_selected_source(symbol, "stitched_parquet", [cache_path])
                    log.info(
                        "parquet_cache_hit_no_source",
                        symbol=symbol,
                        rows=len(df),
                        cache_file=cache_path.name,
                    )
                    return df
                except Exception as e:
                    log.warning(
                        "parquet_cache_read_failed", symbol=symbol, error=str(e),
                    )
            return pd.DataFrame()

        # V3.8.2: Check parquet cache first
        if cache_path.exists():
            try:
                # Check if cache is fresh (newer than all source files)
                cache_mtime = cache_path.stat().st_mtime
                newest_source = max(f.stat().st_mtime for f in matches)

                if cache_mtime > newest_source:
                    # Cache is fresh - load it (fast path: ~300ms vs ~12s)
                    df = pd.read_parquet(cache_path)
                    self._record_selected_source(
                        symbol,
                        "stitched_parquet",
                        [cache_path],
                        identity_kind="ninjatrader_exports",
                        identity_paths=sorted(matches, key=lambda path: str(path)),
                    )
                    log.info(
                        "parquet_cache_hit",
                        symbol=symbol,
                        rows=len(df),
                        cache_file=cache_path.name,
                    )
                    return df
                else:
                    log.info(
                        "parquet_cache_stale",
                        symbol=symbol,
                        reason="source files newer than cache",
                    )
            except Exception as e:
                log.warning("parquet_cache_read_failed", symbol=symbol, error=str(e))

        # Cache miss or stale - stitch contracts from source files
        if len(matches) == 1:
            # Single file - just load it
            combined = load_ninjatrader_export(str(matches[0]))
        else:
            # Multiple contracts - stitch them together
            all_dfs = []
            for file_path in matches:
                df = load_ninjatrader_export(str(file_path))
                if not df.empty:
                    all_dfs.append(df)

            if not all_dfs:
                return pd.DataFrame()

            # Concatenate all dataframes
            combined = pd.concat(all_dfs)

            # Remove duplicate timestamps (keep first occurrence - earlier contract)
            combined = combined[~combined.index.duplicated(keep="first")]

            # Sort by timestamp
            combined.sort_index(inplace=True)

            log.info(
                "nt_contracts_stitched",
                symbol=symbol,
                contracts=len(all_dfs),
                total_rows=len(combined),
                start=str(combined.index[0]),
                end=str(combined.index[-1]),
            )

        if not combined.empty:
            self._record_selected_source(
                symbol, "ninjatrader_exports", sorted(matches, key=lambda path: str(path))
            )

        # V3.8.2: Save to parquet cache for next time
        # V3.9: Include pre-computed session close flags
        if not combined.empty:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)

                # V3.9: Pre-compute session close flags (expensive TZ conversion done once)
                log.info(
                    "computing_session_close_flags", symbol=symbol, rows=len(combined)
                )
                combined["is_session_close"] = compute_session_close_flags(combined)

                combined.to_parquet(cache_path, compression="snappy")
                log.info(
                    "parquet_cache_saved",
                    symbol=symbol,
                    rows=len(combined),
                    cache_file=cache_path.name,
                    has_session_close=True,
                )
            except Exception as e:
                log.warning("parquet_cache_save_failed", symbol=symbol, error=str(e))

        return combined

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

        for tf in timeframes:
            if tf == "1m":
                result["1m"] = df_1m_evidence
            else:
                # Research/selection consumers must never score a partial
                # aggregate as valid evidence.  Keep the rejected-bar counts
                # in DataFrame.attrs so a thin-data verdict is explainable;
                # direct resample_to_timeframe callers still receive all rows
                # with their explicit coverage status for diagnostics.
                raw_resampled = resample_to_timeframe(df_1m, tf)
                result[tf] = filter_selection_eligible(raw_resampled)
                rejected = int(len(raw_resampled) - len(result[tf]))
                if rejected:
                    log.warning(
                        "resample_selection_coverage_rejected",
                        instrument=instrument_id,
                        timeframe=tf,
                        rejected_bars=rejected,
                        coverage=raw_resampled.attrs.get("coverage_summary", {}),
                    )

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
