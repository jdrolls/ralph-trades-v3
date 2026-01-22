"""
Ralph Trades V3 - Bayesian Optimization

Uses Gaussian Processes to model the strategy performance surface
and suggest optimal parameters to test next.
"""

import pickle
from typing import Optional, Any
from dataclasses import dataclass, field

import numpy as np
from skopt import Optimizer
from skopt.space import Real, Integer, Categorical

import structlog

log = structlog.get_logger()


@dataclass
class OptimizationResult:
    """Result of a Bayesian optimization step."""

    suggested_params: dict
    is_exhausted: bool = False
    observation_count: int = 0
    best_score: Optional[float] = None
    best_params: Optional[dict] = None


class BayesianParamOptimizer:
    """
    Bayesian optimization for strategy parameters.

    Uses scikit-optimize with Gaussian Process surrogate model
    and Expected Improvement acquisition function.
    """

    # Maximum observations before considering space exhausted
    MAX_OBSERVATIONS = 500

    # Minimum improvement to continue (prevents endless refinement)
    MIN_IMPROVEMENT_THRESHOLD = 0.01

    def __init__(
        self,
        strategy_type_id: str,
        instrument_id: str,
        regime_id: int,
        parameter_schema: dict,
    ):
        self.strategy_type_id = strategy_type_id
        self.instrument_id = instrument_id
        self.regime_id = regime_id
        self.parameter_schema = parameter_schema

        self.space = self._build_space(parameter_schema)
        self.param_names = [d.name for d in self.space]

        self.optimizer = Optimizer(
            dimensions=self.space,
            base_estimator="GP",
            acq_func="EI",  # Expected Improvement
            n_initial_points=10,
            random_state=42,
        )

        self.observation_count = 0
        self.best_score: Optional[float] = None
        self.best_params: Optional[dict] = None
        self.no_improvement_count = 0
        self._exhausted = False

    def _build_space(self, schema: dict) -> list:
        """Convert JSON parameter schema to skopt dimensions."""
        dimensions = []

        for param_name, config in schema.items():
            param_type = config.get("type", "int")

            if param_type == "int":
                dimensions.append(
                    Integer(low=config["min"], high=config["max"], name=param_name)
                )
            elif param_type == "float":
                dimensions.append(
                    Real(low=config["min"], high=config["max"], name=param_name)
                )
            elif param_type == "bool":
                dimensions.append(
                    Categorical(categories=[True, False], name=param_name)
                )
            elif param_type == "categorical":
                dimensions.append(
                    Categorical(categories=config["choices"], name=param_name)
                )

        return dimensions

    @property
    def is_exhausted(self) -> bool:
        """Check if the parameter space has been sufficiently explored."""
        if self._exhausted:
            return True

        # Too many observations
        if self.observation_count >= self.MAX_OBSERVATIONS:
            self._exhausted = True
            return True

        # No improvement for too long
        if self.no_improvement_count >= 50:
            self._exhausted = True
            return True

        return False

    def suggest(self) -> OptimizationResult:
        """
        Suggest the next parameter set to test.

        Returns:
            OptimizationResult with suggested parameters
        """
        if self.is_exhausted:
            return OptimizationResult(
                suggested_params={},
                is_exhausted=True,
                observation_count=self.observation_count,
                best_score=self.best_score,
                best_params=self.best_params,
            )

        suggestion = self.optimizer.ask()
        params = dict(zip(self.param_names, suggestion))

        log.debug(
            "bayesian_suggested",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            params=params,
        )

        return OptimizationResult(
            suggested_params=params,
            is_exhausted=False,
            observation_count=self.observation_count,
            best_score=self.best_score,
            best_params=self.best_params,
        )

    def record(self, params: dict, score: float):
        """
        Record a backtest result to update the Gaussian Process model.

        Args:
            params: The parameters that were tested
            score: The performance score (higher is better, e.g., Sharpe ratio)
        """
        # Convert params to list in correct order
        point = [params.get(name) for name in self.param_names]

        # skopt minimizes, so negate the score
        self.optimizer.tell(point, -score)
        self.observation_count += 1

        # Track best
        if self.best_score is None or score > self.best_score:
            improvement = score - (self.best_score or 0)
            self.best_score = score
            self.best_params = params.copy()

            if improvement < self.MIN_IMPROVEMENT_THRESHOLD:
                self.no_improvement_count += 1
            else:
                self.no_improvement_count = 0
        else:
            self.no_improvement_count += 1

        log.debug(
            "bayesian_recorded",
            score=score,
            observation_count=self.observation_count,
            best_score=self.best_score,
        )

    def save_state(self) -> bytes:
        """Serialize optimizer state for database storage."""
        state = {
            "optimizer": self.optimizer,
            "observation_count": self.observation_count,
            "best_score": self.best_score,
            "best_params": self.best_params,
            "no_improvement_count": self.no_improvement_count,
            "exhausted": self._exhausted,
        }
        return pickle.dumps(state)

    def load_state(self, state_bytes: bytes):
        """Load optimizer state from database."""
        state = pickle.loads(state_bytes)
        self.optimizer = state["optimizer"]
        self.observation_count = state["observation_count"]
        self.best_score = state["best_score"]
        self.best_params = state["best_params"]
        self.no_improvement_count = state.get("no_improvement_count", 0)
        self._exhausted = state.get("exhausted", False)

        log.info(
            "bayesian_loaded",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            observation_count=self.observation_count,
        )


class OptimizerCache:
    """
    Cache of Bayesian optimizers for each strategy/instrument/regime combo.
    Handles loading from database and creating new optimizers.
    """

    def __init__(self):
        self.cache: dict[tuple[str, str, int], BayesianParamOptimizer] = {}

    def _get_key(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> tuple:
        return (strategy_type_id, instrument_id, regime_id)

    def get_or_create(
        self,
        strategy_type_id: str,
        instrument_id: str,
        regime_id: int,
        parameter_schema: dict,
        saved_state: Optional[bytes] = None,
    ) -> BayesianParamOptimizer:
        """
        Get an optimizer from cache or create a new one.

        Args:
            strategy_type_id: The strategy type
            instrument_id: The instrument
            regime_id: The regime
            parameter_schema: The parameter schema for this strategy
            saved_state: Optional pickled state from database
        """
        key = self._get_key(strategy_type_id, instrument_id, regime_id)

        if key in self.cache:
            return self.cache[key]

        optimizer = BayesianParamOptimizer(
            strategy_type_id=strategy_type_id,
            instrument_id=instrument_id,
            regime_id=regime_id,
            parameter_schema=parameter_schema,
        )

        if saved_state:
            optimizer.load_state(saved_state)

        self.cache[key] = optimizer
        return optimizer

    def get_exhausted_combos(self) -> list[tuple[str, str, int]]:
        """Get list of exhausted strategy/instrument/regime combos."""
        return [key for key, opt in self.cache.items() if opt.is_exhausted]
