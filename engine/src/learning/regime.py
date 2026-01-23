"""
Ralph Trades V3 - Regime Detection

Uses K-Means clustering to classify market states based on:
- Volatility (20-day ATR as % of price)
- Trend Strength (14-day ADX)
- Trend Direction (Price vs 200 SMA)
"""

import numpy as np
import pandas as pd
from sklearn.cluster import MiniBatchKMeans
from typing import Optional
from dataclasses import dataclass
from datetime import date

import structlog

log = structlog.get_logger()


@dataclass
class RegimeFeatures:
    """Features used for regime classification."""

    atr_pct: float  # ATR as % of price
    adx: float  # 14-day ADX
    price_vs_sma200: float  # % above/below 200 SMA

    def to_array(self) -> np.ndarray:
        return np.array([self.atr_pct, self.adx, self.price_vs_sma200])


class WelfordScaler:
    """Online Standard Scaler using Welford's algorithm for streaming data."""

    def __init__(self, n_features: int = 3):
        self.n = 0
        self.mean = np.zeros(n_features)
        self.M2 = np.zeros(n_features)  # Sum of squares of differences

    def update(self, x: np.ndarray):
        """Update stats with new data point x."""
        self.n += 1
        delta = x - self.mean
        self.mean += delta / self.n
        delta2 = x - self.mean
        self.M2 += delta * delta2

    def transform(self, x: np.ndarray) -> np.ndarray:
        """Standardize x using current running stats."""
        if self.n < 2:
            return np.zeros_like(x)

        var = self.M2 / (self.n - 1)
        std = np.sqrt(var)
        # Avoid division by zero
        return (x - self.mean) / (std + 1e-8)

    def inverse_transform(self, x: np.ndarray) -> np.ndarray:
        """Reverse standardization."""
        if self.n < 2:
            return x

        var = self.M2 / (self.n - 1)
        std = np.sqrt(var)
        return (x * (std + 1e-8)) + self.mean


class RegimeDetector:
    """
    Online K-Means clustering for market regime detection.

    Uses MiniBatchKMeans and WelfordScaler to learn regimes incrementally
    without look-ahead bias.
    """

    REGIME_NAMES = {
        0: "LowVol_Ranging",
        1: "LowVol_Trending",
        2: "HighVol_Ranging",
        3: "HighVol_Trending",
    }

    def __init__(self, n_regimes: int = 4):
        self.n_regimes = n_regimes
        self.model = MiniBatchKMeans(n_clusters=n_regimes, random_state=42, n_init=10)
        self.scaler = WelfordScaler(n_features=3)
        self.is_fitted = False
        self._regime_id_mapping: dict[int, int] = {}  # cluster -> db regime id

    def detect(self, ohlc: pd.DataFrame) -> str:
        """
        Detect regime from OHLC dataframe.

        This is the main public API. It handles feature extraction
        and prediction, and returns the regime name.

        If not fitted, it uses a simple rule-based fallback.
        """
        try:
            features = self.calculate_features(ohlc)

            if not self.is_fitted:
                # Rule-based fallback if K-Means isn't ready
                # ATR % > 1.0 = High Vol
                # ADX > 25 = Trending
                is_high_vol = features.atr_pct > 1.0
                is_trending = features.adx > 25.0

                if not is_high_vol and not is_trending:
                    return "LowVol_Ranging"
                elif not is_high_vol and is_trending:
                    return "LowVol_Trending"
                elif is_high_vol and not is_trending:
                    return "HighVol_Ranging"
                else:
                    return "HighVol_Trending"

            # Use K-Means model
            regime_id = self.predict(features)
            return self.get_regime_name(regime_id)

        except Exception as e:
            log.warning("regime_detection_error", error=str(e))
            # Safe default
            return "LowVol_Trending"

    def calculate_features(self, ohlc: pd.DataFrame) -> RegimeFeatures:
        """
        Calculate regime features from OHLC data.

        Args:
            ohlc: DataFrame with columns: open, high, low, close
                  Must have at least 200 rows.

        Returns:
            RegimeFeatures for the most recent bar
        """
        if len(ohlc) < 200:
            raise ValueError(f"Need at least 200 bars, got {len(ohlc)}")

        # Handle capitalization (Ralph uses capitalized columns)
        close = ohlc["Close"] if "Close" in ohlc.columns else ohlc["close"]
        high = ohlc["High"] if "High" in ohlc.columns else ohlc["high"]
        low = ohlc["Low"] if "Low" in ohlc.columns else ohlc["low"]

        # ATR (20-day)
        tr = pd.concat(
            [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
            axis=1,
        ).max(axis=1)
        atr_20 = tr.rolling(20).mean().iloc[-1]
        atr_pct = (atr_20 / close.iloc[-1]) * 100

        # ADX (14-day) - simplified calculation
        plus_dm = (high - high.shift()).clip(lower=0)
        minus_dm = (low.shift() - low).clip(lower=0)

        atr_14 = tr.rolling(14).mean()
        plus_di = 100 * (plus_dm.rolling(14).mean() / atr_14)
        minus_di = 100 * (minus_dm.rolling(14).mean() / atr_14)

        dx = 100 * ((plus_di - minus_di).abs() / (plus_di + minus_di))
        adx = dx.rolling(14).mean().iloc[-1]

        # Price vs 200 SMA
        sma_200 = close.rolling(200).mean().iloc[-1]
        price_vs_sma200 = ((close.iloc[-1] - sma_200) / sma_200) * 100

        return RegimeFeatures(atr_pct=atr_pct, adx=adx, price_vs_sma200=price_vs_sma200)

    def fit(self, historical_features: np.ndarray):
        """
        Fit the K-Means model on historical feature data.

        Args:
            historical_features: Array of shape (n_samples, 3)
                                 Columns: [atr_pct, adx, price_vs_sma200]
        """
        # Batch initialize scaler (much faster than iterative update for initial fit)
        self.scaler.n = len(historical_features)
        self.scaler.mean = np.mean(historical_features, axis=0)
        var = np.var(historical_features, axis=0, ddof=1)
        self.scaler.M2 = var * (self.scaler.n - 1)

        # Scale features
        std = np.sqrt(var)
        scaled = (historical_features - self.scaler.mean) / (std + 1e-8)

        # Fit K-Means
        self.model.fit(scaled)
        self.is_fitted = True

        # Map clusters to logical regime names based on centroids
        self._assign_regime_mapping()

        log.info("regime_detector_fitted", n_samples=len(historical_features))

    def _assign_regime_mapping(self):
        """
        Map K-Means clusters to logical regime names.
        Uses centroid positions to determine which cluster is which regime.
        """
        # Get cluster centers in original scale
        centers = self.scaler.inverse_transform(self.model.cluster_centers_)

        # Centers: [atr_pct, adx, price_vs_sma200]
        # High volatility = high atr_pct
        # Trending = high adx

        median_atr = np.median(centers[:, 0])
        median_adx = np.median(centers[:, 1])

        for cluster_id in range(self.n_regimes):
            atr_pct = centers[cluster_id, 0]
            adx = centers[cluster_id, 1]

            is_high_vol = atr_pct >= median_atr
            is_trending = adx >= median_adx

            if not is_high_vol and not is_trending:
                regime_name = "LowVol_Ranging"
            elif not is_high_vol and is_trending:
                regime_name = "LowVol_Trending"
            elif is_high_vol and not is_trending:
                regime_name = "HighVol_Ranging"
            else:
                regime_name = "HighVol_Trending"

            # Find the regime name's index
            regime_idx = list(self.REGIME_NAMES.values()).index(regime_name)
            self._regime_id_mapping[cluster_id] = regime_idx

    def predict(self, features: RegimeFeatures) -> int:
        """
        Predict the regime for given features.

        Args:
            features: RegimeFeatures instance

        Returns:
            Regime ID (0-3)
        """
        if not self.is_fitted:
            raise ValueError("Model not fitted. Call fit() first.")

        scaled = self.scaler.transform(features.to_array().reshape(1, -1))
        cluster = self.model.predict(scaled)[0]

        return self._regime_id_mapping.get(cluster, cluster)

    def predict_from_ohlc(self, ohlc: pd.DataFrame) -> int:
        """
        Convenience method to predict regime directly from OHLC data.
        """
        features = self.calculate_features(ohlc)
        return self.predict(features)

    def get_regime_name(self, regime_id: int) -> str:
        """Get human-readable regime name."""
        return self.REGIME_NAMES.get(regime_id, f"Unknown_{regime_id}")


def create_default_detector() -> RegimeDetector:
    """
    Create a RegimeDetector with sensible defaults.

    Uses rule-based classification instead of K-Means when not fitted.
    """
    return RegimeDetector(n_regimes=4)
