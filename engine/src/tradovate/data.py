"""
Tradovate Historical Data Fetcher

Fetches 1-minute OHLCV bars from Tradovate API and stores them in
parquet format compatible with the existing data loader.
"""

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

from src.tradovate.client import TradovateClient
from src.tradovate.contracts import ContractManager, get_front_month_symbol

log = logging.getLogger(__name__)

# Default cache directory (same as existing NinjaTrader exports)
CACHE_DIR = Path(__file__).parent.parent.parent / "data" / "nt_exports" / "cache"


class TradovateDataFetcher:
    """Fetches and caches historical bar data from Tradovate API."""

    def __init__(
        self,
        client: TradovateClient,
        cache_dir: Optional[Path] = None,
    ):
        self.client = client
        self.contracts = ContractManager(client)
        self.cache_dir = cache_dir or CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    async def fetch_bars(
        self,
        symbol: str,
        start_date: datetime,
        end_date: Optional[datetime] = None,
        bar_size_minutes: int = 1,
    ) -> pd.DataFrame:
        """Fetch historical OHLCV bars from Tradovate.

        Args:
            symbol: Base symbol (e.g., 'ES', 'NQ')
            start_date: Start of data range
            end_date: End of data range (default: now)
            bar_size_minutes: Bar size in minutes (default: 1)

        Returns:
            DataFrame with columns: Open, High, Low, Close, Volume
            Index: DatetimeIndex (UTC)
        """
        end_date = end_date or datetime.utcnow()

        # Get the contract symbol for Tradovate
        contract_symbol = get_front_month_symbol(symbol, end_date)

        chart_description = {
            "underlyingType": "MinuteBar",
            "elementSize": bar_size_minutes,
            "elementSizeUnit": "UnderlyingUnits",
            "withHistogram": False,
        }

        time_range = {
            "asFarAsTimestamp": start_date.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "closestTimestamp": end_date.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
        }

        log.info(
            "fetching_bars: symbol=%s start=%s end=%s bar_size=%d",
            contract_symbol,
            start_date.isoformat(),
            end_date.isoformat(),
            bar_size_minutes,
        )

        data = await self.client.get_chart(
            symbol=contract_symbol,
            chart_description=chart_description,
            time_range=time_range,
        )

        bars = data.get("bars", [])
        if not bars:
            # Surface the upstream getchart error instead of swallowing it
            # (issue #371). /md/getchart returns HTTP 200 with NO `bars` key and
            # an `errorCode`/`mode` body when the account lacks a market-data
            # entitlement for REST historical pulls — e.g.
            # {"errorCode": "OperationNotSupported", "mode": "None"} when the
            # Tradovate login carries only a TRIAL TradingView plugin and no
            # market-data subscription. Logging just "no_bars_returned" hid this
            # root cause for weeks; emit the actual error so the next operator
            # sees OperationNotSupported / mode=None directly.
            error_code = data.get("errorCode")
            mode = data.get("mode")
            if error_code or mode:
                log.warning(
                    "no_bars_returned: symbol=%s errorCode=%s mode=%s "
                    "(getchart returned an error body, not bars — likely a "
                    "market-data entitlement issue; see issue #371)",
                    contract_symbol,
                    error_code,
                    mode,
                )
            else:
                log.warning("no_bars_returned: symbol=%s", contract_symbol)
            return pd.DataFrame()

        df = self._parse_bars(bars)
        log.info(
            "bars_fetched: symbol=%s count=%d start=%s end=%s",
            contract_symbol,
            len(df),
            df.index[0] if len(df) else None,
            df.index[-1] if len(df) else None,
        )
        return df

    def _parse_bars(self, bars: list[dict]) -> pd.DataFrame:
        """Parse Tradovate bar data into a DataFrame.

        Tradovate returns bars as:
        {
            "timestamp": "2025-01-15T14:30:00+00:00",
            "open": 5985.25,
            "high": 5986.00,
            "low": 5984.50,
            "close": 5985.75,
            "upVolume": 1234,
            "downVolume": 567,
            "upTicks": 89,
            "downTicks": 45,
            "bidVolume": 600,
            "offerVolume": 634
        }
        """
        records = []
        for bar in bars:
            ts = pd.Timestamp(bar["timestamp"]).tz_localize(None)
            records.append(
                {
                    "datetime": ts,
                    "Open": bar["open"],
                    "High": bar["high"],
                    "Low": bar["low"],
                    "Close": bar["close"],
                    "Volume": bar.get("upVolume", 0) + bar.get("downVolume", 0),
                }
            )

        df = pd.DataFrame(records)
        if df.empty:
            return df

        df.set_index("datetime", inplace=True)
        df.sort_index(inplace=True)

        # Remove duplicates (can happen at session boundaries)
        df = df[~df.index.duplicated(keep="last")]

        return df

    async def fetch_and_cache(
        self,
        symbol: str,
        start_date: datetime,
        end_date: Optional[datetime] = None,
    ) -> Path:
        """Fetch bars and save to parquet cache.

        Compatible with existing DataLoader cache format.
        Appends to existing parquet if present.
        """
        cache_path = self.cache_dir / f"{symbol}_1m.parquet"

        # Fetch new data
        new_data = await self.fetch_bars(symbol, start_date, end_date)
        if new_data.empty:
            log.warning("no_new_data: symbol=%s", symbol)
            return cache_path

        # Add data_source column for tracking
        new_data["data_source"] = "tradovate"

        # Merge with existing cache if present
        if cache_path.exists():
            existing = pd.read_parquet(cache_path)

            # Add data_source to existing if missing
            if "data_source" not in existing.columns:
                existing["data_source"] = "ninjatrader"

            # Combine and deduplicate
            combined = pd.concat([existing, new_data])
            combined = combined[~combined.index.duplicated(keep="last")]
            combined.sort_index(inplace=True)

            log.info(
                "cache_merged: symbol=%s existing_bars=%d new_bars=%d total_bars=%d",
                symbol,
                len(existing),
                len(new_data),
                len(combined),
            )
            combined.to_parquet(cache_path)
        else:
            new_data.to_parquet(cache_path)
            log.info("cache_created: symbol=%s bars=%d", symbol, len(new_data))

        return cache_path

    async def fetch_daily_update(self, symbol: str) -> pd.DataFrame:
        """Fetch today's bars only. Used by the daily refresh job."""
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return await self.fetch_bars(symbol, today)

    def validate_cache(self, symbol: str) -> dict:
        """Validate cached data for gaps and integrity.

        Returns dict with validation results.
        """
        cache_path = self.cache_dir / f"{symbol}_1m.parquet"
        if not cache_path.exists():
            return {"valid": False, "error": "no_cache_file"}

        df = pd.read_parquet(cache_path)
        if df.empty:
            return {"valid": False, "error": "empty_cache"}

        # Check for date range
        date_range = (df.index[-1] - df.index[0]).days

        # Check for large gaps (>2 hours during trading hours)
        diffs = df.index.to_series().diff()
        large_gaps = diffs[diffs > timedelta(hours=2)]

        return {
            "valid": True,
            "bars": len(df),
            "start": df.index[0].isoformat(),
            "end": df.index[-1].isoformat(),
            "days": date_range,
            "large_gaps": len(large_gaps),
            "data_sources": df["data_source"].value_counts().to_dict()
            if "data_source" in df.columns
            else {"unknown": len(df)},
        }
