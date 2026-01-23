"""
Data Loader for Ralph Trades V3.

Loads historical market data from local parquet cache.
Supports DataBento format (Open, High, Low, Close, Volume).
"""

import pandas as pd
import numpy as np
from pathlib import Path
from typing import Optional, Dict
import structlog
import os
import databento as db
from datetime import date, timedelta
from src.config import get_settings

log = structlog.get_logger()
settings = get_settings()


class DataLoader:
    def __init__(self, cache_dir: Optional[str] = None):
        if cache_dir:
            self.cache_dir = Path(cache_dir)
        else:
            # Default to Vault location if available, otherwise engine data dir
            vault_path = Path.home() / "vault" / "Trading" / "data" / "cache"
            if vault_path.exists():
                self.cache_dir = vault_path
            else:
                self.cache_dir = Path(__file__).parent.parent.parent / "data" / "cache"

        if not self.cache_dir.exists():
            log.warning("cache_dir_not_found", path=str(self.cache_dir))
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                log.error("cache_dir_creation_failed", error=str(e))

        # Initialize DataBento client if key is available
        self.db_client = None
        if settings.databento_api_key:
            try:
                self.db_client = db.Historical(settings.databento_api_key)
            except Exception as e:
                log.error("databento_init_failed", error=str(e))

    def fetch_from_databento(self, symbol: str) -> Optional[pd.DataFrame]:
        """Fetch historical data from DataBento."""
        if not self.db_client:
            return None

        log.info("fetching_from_databento", symbol=symbol)
        try:
            # Map symbol to DataBento format (simplified mapping)
            # This might need a proper mapping table in database
            db_symbol = symbol
            dataset = "GLBX.MDP3"  # Default for futures

            # Simple mapping for common symbols
            if "NQ" in symbol:
                db_symbol = "NQ.c.0"  # Continuous contract
            elif "ES" in symbol:
                db_symbol = "ES.c.0"
            elif "CL" in symbol:
                db_symbol = "CL.c.0"
            elif "GC" in symbol:
                db_symbol = "GC.c.0"

            # Request last 365 days
            end = date.today()
            start = end - timedelta(days=365)

            data = self.db_client.timeseries.get_range(
                dataset=dataset,
                symbols=db_symbol,
                start=start,
                end=end,
                stype_in="continuous",  # Use continuous contracts
                schema="ohlcv-1m",  # 1-minute bars
            )

            # Convert to DataFrame
            df = data.to_pandas()

            # Transform to Ralph format
            # DataBento returns lowercase columns: open, high, low, close, volume
            df.columns = [c.capitalize() for c in df.columns]

            # Ensure index is datetime and utc
            df.index = pd.to_datetime(df.index, utc=True)

            # Save to cache
            cache_path = self.cache_dir / f"{symbol}.v.0.parquet"
            df.to_parquet(cache_path)
            log.info(
                "databento_fetch_success",
                symbol=symbol,
                rows=len(df),
                path=str(cache_path),
            )

            return df

        except Exception as e:
            log.error("databento_fetch_failed", symbol=symbol, error=str(e))
            return None

    def get_data(self, instrument_id: str, timeframe: str = "1m") -> pd.DataFrame:
        """
        Load data for an instrument.
        """
        # 1. Try exact match (e.g. NQ.c.0.parquet)
        base_symbol = instrument_id.split(".")[0]

        # Priority: Continuous Contract (.c.0) > Hot Contract (.HOT) > Versioned (.v.0)
        candidates = [
            f"{base_symbol}.c.0.parquet",
            f"{base_symbol}.HOT.parquet",
            f"{base_symbol}.v.0.parquet",
        ]

        file_path = None
        for cand in candidates:
            p = self.cache_dir / cand
            if p.exists():
                file_path = p
                break

        if not file_path:
            # Try DataBento fetch
            df = self.fetch_from_databento(base_symbol)
            if df is not None and not df.empty:
                return df[["Open", "High", "Low", "Close", "Volume"]]

            log.error("data_not_found", symbol=instrument_id, path=str(self.cache_dir))
            return pd.DataFrame()

        try:
            df = pd.read_parquet(file_path)

            # Normalize Columns (DataBento is lowercase)
            df.columns = [c.capitalize() for c in df.columns]

            # Ensure required columns exist
            required = ["Open", "High", "Low", "Close", "Volume"]
            if not all(col in df.columns for col in required):
                log.error(
                    "missing_columns", required=required, found=df.columns.tolist()
                )
                return pd.DataFrame()

            # Ensure index is datetime
            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index, utc=True)

            # Sort
            df.sort_index(inplace=True)

            # Basic validation
            if df.empty:
                log.warning("empty_data", symbol=instrument_id)
                return df

            log.info(
                "data_loaded",
                symbol=instrument_id,
                rows=len(df),
                start=str(df.index[0]),
                end=str(df.index[-1]),
            )
            return df[required]

        except Exception as e:
            log.error("load_error", error=str(e), symbol=instrument_id)
            return pd.DataFrame()


if __name__ == "__main__":
    # Test
    loader = DataLoader()
    df = loader.get_data("NQ")
    print(df.head())
    print(df.tail())
