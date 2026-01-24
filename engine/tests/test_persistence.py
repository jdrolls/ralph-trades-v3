"""
Ralph Trades V3.4 - Persistence Tests

Tests for optimizer and regime detector state persistence.
"""

import pytest
import pickle
import numpy as np
from unittest.mock import MagicMock, patch

# We'll test the persistence logic in isolation


class TestBayesianOptimizerPersistence:
    """Tests for Bayesian optimizer save/load cycle."""

    def test_optimizer_save_state_returns_bytes(self):
        """Optimizer.save_state() should return pickleable bytes."""
        from src.learning.bayesian import BayesianParamOptimizer

        optimizer = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={
                "fast_period": {"type": "int", "min": 5, "max": 50},
                "slow_period": {"type": "int", "min": 20, "max": 200},
            },
        )

        # Record some observations
        optimizer.record({"fast_period": 10, "slow_period": 50}, 25.0)
        optimizer.record({"fast_period": 15, "slow_period": 60}, 30.0)

        state = optimizer.save_state()

        assert isinstance(state, bytes)
        assert len(state) > 0

        # Verify it's valid pickle
        loaded = pickle.loads(state)
        assert "optimizer" in loaded
        assert "observation_count" in loaded
        assert loaded["observation_count"] == 2

    def test_optimizer_load_state_restores_observations(self):
        """Optimizer.load_state() should restore observation count and best score."""
        from src.learning.bayesian import BayesianParamOptimizer

        # Create and train original optimizer
        original = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={
                "fast_period": {"type": "int", "min": 5, "max": 50},
                "slow_period": {"type": "int", "min": 20, "max": 200},
            },
        )

        original.record({"fast_period": 10, "slow_period": 50}, 25.0)
        original.record({"fast_period": 15, "slow_period": 60}, 35.0)
        original.record({"fast_period": 20, "slow_period": 70}, 30.0)

        state = original.save_state()

        # Create new optimizer and load state
        restored = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={
                "fast_period": {"type": "int", "min": 5, "max": 50},
                "slow_period": {"type": "int", "min": 20, "max": 200},
            },
        )
        restored.load_state(state)

        assert restored.observation_count == 3
        assert restored.best_score == 35.0
        assert restored.best_params == {"fast_period": 15, "slow_period": 60}

    def test_optimizer_exhaustion_persists(self):
        """Exhaustion state should persist across save/load."""
        from src.learning.bayesian import BayesianParamOptimizer

        optimizer = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={
                "period": {"type": "int", "min": 5, "max": 10},
            },
        )

        # Force exhaustion
        optimizer._exhausted = True
        state = optimizer.save_state()

        restored = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={
                "period": {"type": "int", "min": 5, "max": 10},
            },
        )
        restored.load_state(state)

        assert restored.is_exhausted == True


class TestOptimizerCachePersistence:
    """Tests for OptimizerCache with database integration."""

    def test_cache_uses_saved_state_when_provided(self):
        """OptimizerCache.get_or_create() should use saved_state if provided."""
        from src.learning.bayesian import OptimizerCache, BayesianParamOptimizer

        # Create a pre-trained optimizer state
        original = BayesianParamOptimizer(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={"period": {"type": "int", "min": 5, "max": 50}},
        )
        original.record({"period": 10}, 50.0)
        original.record({"period": 20}, 60.0)
        saved_state = original.save_state()

        # Use cache with saved state
        cache = OptimizerCache()
        optimizer = cache.get_or_create(
            strategy_type_id="test_strategy",
            instrument_id="NQ",
            regime_id=1,
            parameter_schema={"period": {"type": "int", "min": 5, "max": 50}},
            saved_state=saved_state,
        )

        assert optimizer.observation_count == 2
        assert optimizer.best_score == 60.0

    def test_cache_creates_fresh_without_saved_state(self):
        """OptimizerCache.get_or_create() should create fresh optimizer without saved_state."""
        from src.learning.bayesian import OptimizerCache

        cache = OptimizerCache()
        optimizer = cache.get_or_create(
            strategy_type_id="new_strategy",
            instrument_id="ES",
            regime_id=2,
            parameter_schema={"period": {"type": "int", "min": 5, "max": 50}},
            saved_state=None,
        )

        assert optimizer.observation_count == 0
        assert optimizer.best_score is None


class TestRegimeDetectorPersistence:
    """Tests for regime detector cluster center persistence."""

    def test_regime_detector_cluster_centers_exportable(self):
        """Regime detector should be able to export cluster centers."""
        from src.learning.regime import RegimeDetector
        import numpy as np

        detector = RegimeDetector(n_regimes=4)

        # Fit with sample data
        sample_features = np.array(
            [
                [0.5, 20, -2],  # LowVol, Ranging
                [0.5, 40, 3],  # LowVol, Trending
                [2.0, 20, -1],  # HighVol, Ranging
                [2.0, 45, 5],  # HighVol, Trending
                [0.6, 22, -3],
                [0.4, 38, 4],
                [1.8, 18, -2],
                [2.2, 50, 6],
            ]
        )

        detector.fit(sample_features)

        assert detector.is_fitted
        assert detector.model.cluster_centers_ is not None
        assert detector.model.cluster_centers_.shape == (4, 3)

    def test_regime_detector_scaler_exportable(self):
        """Regime detector scaler stats should be exportable."""
        from src.learning.regime import RegimeDetector
        import numpy as np

        detector = RegimeDetector(n_regimes=4)

        sample_features = np.array(
            [
                [0.5, 20, -2],
                [0.5, 40, 3],
                [2.0, 20, -1],
                [2.0, 45, 5],
            ]
        )

        detector.fit(sample_features)

        # Scaler should have learned mean/variance
        assert detector.scaler.n == 4
        assert len(detector.scaler.mean) == 3
        assert detector.scaler.M2 is not None


class TestMainPersistenceIntegration:
    """Integration tests for persistence in main engine."""

    def test_optimizer_saved_states_dict_initialized(self):
        """RalphEngine should have optimizer_saved_states dict."""
        # This will be added in the implementation
        pass

    def test_load_optimizer_states_from_db(self):
        """RalphEngine.load_from_database() should load optimizer states."""
        # This will be added in the implementation
        pass

    def test_checkpoint_saves_all_optimizers(self):
        """RalphEngine.save_optimizer_states() should save all cached optimizers."""
        # This will be added in the implementation
        pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
