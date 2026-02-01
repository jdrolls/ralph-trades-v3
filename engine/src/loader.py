"""
Data Loader for Ralph Trades V3.

V3.6.2: Refactored to use NinjaTrader exported data as primary source.
Removes DataBento dependency for cleaner, more accurate backtesting.

NinjaTrader data provides:
- Actual exchange tick data (not sparse/sampled)
- Consistent with live trading behavior
- No forward-fill artifacts
"""

import json
import pandas as pd
import numpy as np
from pathlib import Path
from typing import Optional, Dict, List
import structlog
import pytz

log = structlog.get_logger()

# Eastern timezone (NinjaTrader exports in ET)
EASTERN_TZ = pytz.timezone("America/New_York")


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

    return df_continuous[required]


class DataLoader:
    """
    Data loader for Ralph Trades V3.

    V3.6.2: Uses NinjaTrader exports as primary data source.
    Falls back to parquet cache if NT data not available.
    """

    def __init__(self, cache_dir: Optional[str] = None):
        # NT exports directory (primary source)
        self.nt_exports_dir = Path(__file__).parent.parent / "data" / "nt_exports"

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

        Args:
            instrument_id: Instrument symbol (e.g., "NQ", "ES", "SIL")
            timeframe: Data timeframe (default "1m", only 1m supported currently)
            resample: If True, resample sparse data to continuous bars (default False)
                      Note: NT data is already complete, so this is usually not needed.
        """
        # Normalize symbol (strip any suffix like .v.0)
        base_symbol = instrument_id.split(".")[0].upper()

        # 1. Try NinjaTrader export (primary source)
        df = self._load_from_nt_exports(base_symbol)
        if not df.empty:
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
            if resample:
                df = resample_to_continuous(df)
            return df

        log.error("data_not_found", symbol=instrument_id)
        return pd.DataFrame()

    def _load_from_nt_exports(self, symbol: str) -> pd.DataFrame:
        """
        Load data from NinjaTrader exports directory.

        V3.6.3: Stitches multiple contract files together for continuous data.
        Files are sorted by date and concatenated, with duplicates removed.
        """
        if not self.nt_exports_dir.exists():
            return pd.DataFrame()

        # Find all matching files for this symbol
        pattern = f"{symbol}_*_1min.txt"
        matches = list(self.nt_exports_dir.glob(pattern))

        if not matches:
            return pd.DataFrame()

        if len(matches) == 1:
            # Single file - just load it
            return load_ninjatrader_export(str(matches[0]))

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
