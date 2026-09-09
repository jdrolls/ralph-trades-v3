"""
Ralph Trades V3 - Bayesian Optimization

Uses Gaussian Processes to model the strategy performance surface
and suggest optimal parameters to test next.

V3.8: Added timeframe as a categorical hyperparameter for exploration.
"""

import pickle
from datetime import datetime, timedelta
from typing import Optional, Any, List
from dataclasses import dataclass, field

import numpy as np
from skopt import Optimizer
from skopt.space import Real, Integer, Categorical

import structlog
from src.utils.research_provenance import deterministic_seed

log = structlog.get_logger()

# V3.8: Valid timeframes for exploration
VALID_TIMEFRAMES = ["1m", "2m", "5m", "10m", "15m", "30m", "60m"]
DEFAULT_EXPLORATION_TIMEFRAMES = ["1m", "5m", "15m"]

# V3.14: Valid contract sizes for exploration
# 0.1 = 1 micro, 0.2 = 2 micros, 0.5 = 5 micros, 1.0 = 1 full, 2.0 = 2 full
DEFAULT_CONTRACT_SIZES = [0.1, 0.2, 0.5, 1.0, 2.0]
TP_TARGET_MIN_USD = 50.0
TP_TARGET_MAX_USD = 2500.0
SL_TARGET_MIN_USD = 25.0
SL_TARGET_MAX_USD = 1250.0


def effective_int_parameter_range(
    param_name: str,
    config: dict,
    *,
    tick_value: Optional[float] = None,
    override: Optional[dict[str, int]] = None,
    sl_floor_ticks: Optional[int] = None,
) -> tuple[int, int]:
    """Return the exact integer range the production optimizer can emit.

    The optional sl_ticks safety floor is applied after override, tick-scaling,
    or schema resolution, so it wins over every other range source.
    """
    if override is not None:
        minimum, maximum = int(override["min"]), int(override["max"])
    elif tick_value and tick_value > 0 and param_name == "tp_ticks":
        minimum = max(2, int(TP_TARGET_MIN_USD / tick_value))
        maximum = max(minimum + 10, int(TP_TARGET_MAX_USD / tick_value))
    elif tick_value and tick_value > 0 and param_name == "sl_ticks":
        minimum = max(2, int(SL_TARGET_MIN_USD / tick_value))
        maximum = max(minimum + 10, int(SL_TARGET_MAX_USD / tick_value))
    else:
        minimum, maximum = int(config["min"]), int(config["max"])

    if param_name == "sl_ticks" and sl_floor_ticks is not None and sl_floor_ticks > 0:
        minimum = max(minimum, int(sl_floor_ticks))
        # A floor above the old maximum collapses the valid range to that floor.
        maximum = max(maximum, minimum)

    return minimum, maximum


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

    V3.8: Optionally includes base_timeframe as a categorical hyperparameter.
    """

    # Maximum observations before considering space exhausted (permanent)
    MAX_OBSERVATIONS = 200

    # V5.1.4: Prune optimizer history to cap pickle size.
    # GP kernel matrix is O(n²) — 100 obs ≈ 5 MB pickle, 300 obs ≈ 150 MB.
    # Keep best 20 + most recent 80 = 100 max points for save.
    PRUNE_THRESHOLD = 100

    # Minimum improvement to continue (prevents endless refinement)
    MIN_IMPROVEMENT_THRESHOLD = 0.01

    # No-improvement cooldown: pause for 2 hours, then reset and retry
    NO_IMPROVEMENT_THRESHOLD = 50
    COOLDOWN_HOURS = 2

    # V5.1.3: Batch unfreezing — limit how many exhausted optimizers get
    # migrated to cooldown per process restart to prevent memory spikes
    MAX_UNFREEZES_PER_RESTART = 50
    _unfreeze_count = 0  # Class-level counter, shared across all instances in a process

    def __init__(
        self,
        strategy_type_id: str,
        instrument_id: str,
        regime_id: int,
        parameter_schema: dict,
        enable_timeframe_exploration: bool = False,
        exploration_timeframes: List[str] = None,
        use_ucb_acquisition: bool = False,
        ucb_kappa: float = 2.576,
        enable_contract_size_exploration: bool = False,
        contract_sizes: List[float] = None,
        tick_value: Optional[float] = None,
        param_overrides: Optional[dict[str, dict[str, int]]] = None,
        sl_floor_ticks: Optional[int] = None,
        seed: Optional[int] = None,
        worker_id: str = "0",
        mode: str = "eval",
        dataset_hash: str = "",
        objective_identity: str = "",
    ):
        self.strategy_type_id = strategy_type_id
        self.instrument_id = instrument_id
        self.regime_id = regime_id
        self.parameter_schema = parameter_schema
        self.enable_timeframe_exploration = enable_timeframe_exploration
        self.exploration_timeframes = (
            exploration_timeframes or DEFAULT_EXPLORATION_TIMEFRAMES
        )
        self.use_ucb_acquisition = use_ucb_acquisition
        self.ucb_kappa = ucb_kappa
        # V3.14: Contract size exploration
        self.enable_contract_size_exploration = enable_contract_size_exploration
        self.contract_sizes = contract_sizes or DEFAULT_CONTRACT_SIZES
        # V3.15.1: Instrument tick value for scaling tp_ticks/sl_ticks ranges
        self.tick_value = tick_value
        # Issue #169: Per-instrument parameter range overrides.
        # When set, wins over schema default AND V3.15.1 tick-scaling for the
        # named params. Only int params are currently supported.
        self.param_overrides = param_overrides or {}
        # Issue #1336: Per-instrument stop-loss safety floor.
        self.sl_floor_ticks = sl_floor_ticks
        self.seed = seed if seed is not None else deterministic_seed(
            strategy_type_id=strategy_type_id, instrument_id=instrument_id,
            parameters={"regime_id": regime_id, "worker_id": worker_id, "mode": mode},
            dataset_hash_value=dataset_hash, objective_identity_value=objective_identity,
        ) % (2**31 - 1)

        self.space = self._build_space(parameter_schema)
        self.param_names = [d.name for d in self.space]

        # V3.11: Use UCB/LCB for more exploration vs EI for exploitation
        # LCB = Lower Confidence Bound (equivalent to UCB when minimizing)
        # kappa controls exploration: higher = more exploration
        # kappa=2.576 corresponds to 99% confidence interval
        acq_func = "LCB" if use_ucb_acquisition else "EI"

        self.optimizer = Optimizer(
            dimensions=self.space,
            base_estimator="GP",
            acq_func=acq_func,
            acq_func_kwargs={"kappa": ucb_kappa} if use_ucb_acquisition else None,
            n_initial_points=10,
            random_state=self.seed,
        )

        self.observation_count = 0
        self.best_score: Optional[float] = None
        self.best_params: Optional[dict] = None
        self.no_improvement_count = 0
        self._exhausted = False
        self._cooldown_until: Optional[datetime] = None
        log.debug("optimizer_seed", seed=self.seed, strategy=strategy_type_id,
                  instrument=instrument_id, worker=worker_id)

    # V3.15.1: Target dollar ranges for tick-scaled parameters
    TP_TARGET_MIN_USD = TP_TARGET_MIN_USD
    TP_TARGET_MAX_USD = TP_TARGET_MAX_USD
    SL_TARGET_MIN_USD = SL_TARGET_MIN_USD
    SL_TARGET_MAX_USD = SL_TARGET_MAX_USD

    def _build_space(self, schema: dict) -> list:
        """Convert JSON parameter schema to skopt dimensions.

        V3.15.1: When tick_value is available, scales tp_ticks and sl_ticks
        ranges to target consistent dollar exposure across instruments.
        """
        dimensions = []

        for param_name, config in schema.items():
            param_type = config.get("type", "int")

            if param_type == "int":
                override = self.param_overrides.get(param_name)
                minimum, maximum = effective_int_parameter_range(
                    param_name,
                    config,
                    tick_value=self.tick_value,
                    override=override,
                    sl_floor_ticks=self.sl_floor_ticks,
                )
                dimensions.append(Integer(low=minimum, high=maximum, name=param_name))
                if (
                    param_name == "sl_ticks"
                    and self.sl_floor_ticks is not None
                    and self.sl_floor_ticks > 0
                ):
                    # Re-resolve without the floor purely to report whether it bit.
                    # Only paid for sl_ticks when a floor exists, not per int param.
                    base_minimum, _ = effective_int_parameter_range(
                        param_name,
                        config,
                        tick_value=self.tick_value,
                        override=override,
                    )
                    if minimum > base_minimum:
                        log.debug(
                            "sl_floor_applied",
                            param=param_name,
                            instrument=self.instrument_id,
                            floor=self.sl_floor_ticks,
                            range=f"{minimum}-{maximum}",
                        )
                if override is not None:
                    log.debug(
                        "param_override_applied",
                        param=param_name,
                        instrument=self.instrument_id,
                        override=f"{minimum}-{maximum}",
                    )
                elif self.tick_value and param_name in {"tp_ticks", "sl_ticks"}:
                    log.debug(
                        "tick_scaled_range",
                        param=param_name,
                        tick_value=self.tick_value,
                        original=f"{config['min']}-{config['max']}",
                        scaled=f"{minimum}-{maximum}",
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

        # V3.8: Add base_timeframe as categorical hyperparameter
        if self.enable_timeframe_exploration:
            dimensions.append(
                Categorical(
                    categories=self.exploration_timeframes, name="base_timeframe"
                )
            )

        # V3.14: Add contract_size as categorical hyperparameter
        if self.enable_contract_size_exploration:
            dimensions.append(
                Categorical(categories=self.contract_sizes, name="contract_size")
            )

        return dimensions

    @property
    def is_exhausted(self) -> bool:
        """Check if the parameter space has been sufficiently explored."""
        # Permanent exhaustion: hit the hard observation cap
        if self._exhausted:
            return True

        if self.observation_count >= self.MAX_OBSERVATIONS:
            self._exhausted = True
            return True

        # Cooldown: no improvement for too long — pause, don't kill
        if self._cooldown_until is not None:
            if datetime.now() < self._cooldown_until:
                return True
            # Cooldown expired — reset and let it explore again
            log.info(
                "cooldown_expired_resuming",
                strategy=self.strategy_type_id,
                instrument=self.instrument_id,
                observation_count=self.observation_count,
            )
            self._cooldown_until = None
            self.no_improvement_count = 0
            return False

        if self.no_improvement_count >= self.NO_IMPROVEMENT_THRESHOLD:
            self._cooldown_until = datetime.now() + timedelta(
                hours=self.COOLDOWN_HOURS
            )
            log.info(
                "no_improvement_cooldown",
                strategy=self.strategy_type_id,
                instrument=self.instrument_id,
                observation_count=self.observation_count,
                cooldown_until=self._cooldown_until.isoformat(),
            )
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

    def record(self, params: dict, score: float, reconciliation: bool = False):
        """
        Record a backtest result to update the Gaussian Process model.

        Args:
            params: The parameters that were tested
            score: The performance score (higher is better, e.g., Sharpe ratio)
            reconciliation: If True, this is a duplicate reconciliation from restart —
                skip no_improvement_count tracking to avoid premature exhaustion.
        """
        # Convert params to list in correct order
        point = [params.get(name) for name in self.param_names]

        # skopt minimizes, so negate the score
        self.optimizer.tell(point, -score)
        self.observation_count += 1

        # Track best (skip improvement tracking for reconciliation —
        # feeding back old scores shouldn't count against exploration budget)
        if self.best_score is None or score > self.best_score:
            improvement = score - (self.best_score or 0)
            self.best_score = score
            self.best_params = params.copy()

            if not reconciliation:
                if improvement < self.MIN_IMPROVEMENT_THRESHOLD:
                    self.no_improvement_count += 1
                else:
                    self.no_improvement_count = 0
        elif not reconciliation:
            self.no_improvement_count += 1

        log.debug(
            "bayesian_recorded",
            score=score,
            observation_count=self.observation_count,
            best_score=self.best_score,
        )

    def _prune_optimizer(self):
        """V5.1.4: Prune optimizer history to cap pickle size.

        The skopt Optimizer stores all tested points (Xi) and scores (yi).
        The GP kernel matrix is O(n²), so 300 observations → 150 MB pickle.
        This keeps the best 20% + most recent 80% up to PRUNE_THRESHOLD total,
        then rebuilds the optimizer on the pruned data.
        """
        if not hasattr(self.optimizer, 'Xi') or not self.optimizer.Xi:
            return

        n_points = len(self.optimizer.Xi)
        if n_points <= self.PRUNE_THRESHOLD:
            return

        Xi = list(self.optimizer.Xi)
        yi = list(self.optimizer.yi)

        # Keep top 20% by score (yi is negated — lower is better in skopt)
        n_best = max(1, self.PRUNE_THRESHOLD // 5)  # 20 for threshold=100
        n_recent = self.PRUNE_THRESHOLD - n_best

        # Indices sorted by score (best first = lowest yi since negated)
        score_order = sorted(range(n_points), key=lambda i: yi[i])
        best_indices = set(score_order[:n_best])

        # Most recent indices (excluding any already in best set)
        recent_candidates = [i for i in range(n_points - 1, -1, -1) if i not in best_indices]
        recent_indices = set(recent_candidates[:n_recent])

        keep_indices = sorted(best_indices | recent_indices)

        Xi_pruned = [Xi[i] for i in keep_indices]
        yi_pruned = [yi[i] for i in keep_indices]

        # Rebuild optimizer with pruned data
        acq_func = "LCB" if self.use_ucb_acquisition else "EI"
        new_optimizer = Optimizer(
            dimensions=self.space,
            base_estimator="GP",
            acq_func=acq_func,
            acq_func_kwargs={"kappa": self.ucb_kappa} if self.use_ucb_acquisition else None,
            n_initial_points=0,  # No random points — we have real data
            random_state=self.seed,
        )
        new_optimizer.tell(Xi_pruned, yi_pruned)
        self.optimizer = new_optimizer

        log.info(
            "optimizer_pruned",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            before=n_points,
            after=len(Xi_pruned),
        )

    def save_state(self) -> bytes:
        """Serialize optimizer state for database storage.

        V5.1.4: Prunes history before serializing to cap pickle size.
        """
        self._prune_optimizer()

        state = {
            "optimizer": self.optimizer,
            "observation_count": self.observation_count,
            "best_score": self.best_score,
            "best_params": self.best_params,
            "no_improvement_count": self.no_improvement_count,
            "exhausted": self._exhausted,
            "cooldown_until": self._cooldown_until,
            # V3.8: Save timeframe exploration settings
            "enable_timeframe_exploration": self.enable_timeframe_exploration,
            "exploration_timeframes": self.exploration_timeframes,
            # V3.14: Save contract size exploration settings
            "enable_contract_size_exploration": self.enable_contract_size_exploration,
            "contract_sizes": self.contract_sizes,
            "seed": self.seed,
        }
        return pickle.dumps(state)

    def merge_observations(self, remote_state_bytes: bytes) -> int:
        """Merge missing compatible skopt observations without replacing local work."""
        state = pickle.loads(remote_state_bytes)
        remote = state["optimizer"]
        if len(remote.space.dimensions) != len(self.space):
            return 0
        known = {tuple(round(float(v), 12) for v in point) for point in self.optimizer.Xi}
        merged = 0
        for point, yi in zip(remote.Xi, remote.yi):
            canonical = tuple(round(float(v), 12) for v in point)
            if canonical in known:
                continue
            self.record(dict(zip(self.param_names, point)), -float(yi), reconciliation=True)
            known.add(canonical)
            merged += 1
        return merged

    def load_state(self, state_bytes: bytes):
        """Load optimizer state from database."""
        state = pickle.loads(state_bytes)

        # V3.15: Safety guard — if the saved optimizer has a different number
        # of dimensions than the current space (e.g., new hyperparameters added),
        # discard the saved state and start fresh instead of crashing.
        saved_optimizer = state["optimizer"]
        if len(saved_optimizer.space.dimensions) != len(self.space):
            log.warning(
                "bayesian_dimension_mismatch",
                strategy=self.strategy_type_id,
                instrument=self.instrument_id,
                saved_dims=len(saved_optimizer.space.dimensions),
                current_dims=len(self.space),
                action="starting_fresh",
            )
            return  # Keep the freshly-initialized optimizer from __init__

        self.seed = state.get("seed", self.seed)
        self.optimizer = saved_optimizer
        self.observation_count = state["observation_count"]
        self.best_score = state["best_score"]
        self.best_params = state["best_params"]
        self.no_improvement_count = state.get("no_improvement_count", 0)
        self._exhausted = state.get("exhausted", False)
        self._cooldown_until = state.get("cooldown_until", None)

        # V5.1.3: Migrate old permanent exhaustion to cooldown.
        # Previously no_improvement >= 50 set _exhausted=True permanently.
        # Now only MAX_OBSERVATIONS is permanent — convert old ones to expired cooldown.
        # Batched: only unfreeze MAX_UNFREEZES_PER_RESTART per process to prevent
        # memory spikes from all workers actively computing at once after restart.
        if self._exhausted and self.observation_count < self.MAX_OBSERVATIONS:
            if BayesianParamOptimizer._unfreeze_count < BayesianParamOptimizer.MAX_UNFREEZES_PER_RESTART:
                self._exhausted = False
                self.no_improvement_count = 0
                self._cooldown_until = None
                BayesianParamOptimizer._unfreeze_count += 1
                log.info(
                    "migrated_exhausted_to_cooldown",
                    strategy=self.strategy_type_id,
                    instrument=self.instrument_id,
                    observation_count=self.observation_count,
                    unfreezes_remaining=BayesianParamOptimizer.MAX_UNFREEZES_PER_RESTART - BayesianParamOptimizer._unfreeze_count,
                )
            else:
                log.debug(
                    "unfreeze_deferred_batch_limit",
                    strategy=self.strategy_type_id,
                    instrument=self.instrument_id,
                    observation_count=self.observation_count,
                )
        # V3.8: Load timeframe exploration settings (with backwards compatibility)
        self.enable_timeframe_exploration = state.get(
            "enable_timeframe_exploration", False
        )
        self.exploration_timeframes = state.get(
            "exploration_timeframes", DEFAULT_EXPLORATION_TIMEFRAMES
        )
        # V3.14: Load contract size exploration settings
        self.enable_contract_size_exploration = state.get(
            "enable_contract_size_exploration", False
        )
        self.contract_sizes = state.get("contract_sizes", DEFAULT_CONTRACT_SIZES)

        log.info(
            "bayesian_loaded",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            observation_count=self.observation_count,
            timeframe_exploration=self.enable_timeframe_exploration,
        )


class OptimizerCache:
    """
    Cache of Bayesian optimizers for each strategy/instrument/regime combo.
    Handles loading from database and creating new optimizers.

    V3.8: Supports timeframe exploration configuration.
    V3.11: Supports UCB acquisition function for more exploration.
    V3.14: Supports contract_size exploration for fractional contracts.
    V4.0.4: Per-instrument contract sizes (only has-mini instruments get fractional).
    """

    def __init__(
        self,
        enable_timeframe_exploration: bool = False,
        exploration_timeframes: List[str] = None,
        use_ucb_acquisition: bool = False,
        ucb_kappa: float = 2.576,
        enable_contract_size_exploration: bool = False,
        contract_sizes: List[float] = None,
        instrument_contract_sizes: Optional[dict[str, List[float]]] = None,
        instrument_param_overrides: Optional[dict[str, dict[str, dict[str, int]]]] = None,
        instrument_sl_floors: Optional[dict[str, int]] = None,
    ):
        self.cache: dict[tuple[str, str, int], BayesianParamOptimizer] = {}
        self.enable_timeframe_exploration = enable_timeframe_exploration
        self.exploration_timeframes = (
            exploration_timeframes or DEFAULT_EXPLORATION_TIMEFRAMES
        )
        self.use_ucb_acquisition = use_ucb_acquisition
        self.ucb_kappa = ucb_kappa
        # V3.14: Contract size exploration
        self.enable_contract_size_exploration = enable_contract_size_exploration
        self.contract_sizes = contract_sizes or DEFAULT_CONTRACT_SIZES
        # V4.0.4: Per-instrument contract sizes override
        self.instrument_contract_sizes = instrument_contract_sizes or {}
        # Issue #169: Per-instrument parameter range overrides
        self.instrument_param_overrides = instrument_param_overrides or {}
        # Issue #1336: Per-instrument stop-loss safety floors.
        self.instrument_sl_floors = instrument_sl_floors or {}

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
        tick_value: Optional[float] = None,
        seed: Optional[int] = None,
        worker_id: str = "0",
        mode: str = "eval",
        dataset_hash: str = "",
        objective_identity: str = "",
    ) -> BayesianParamOptimizer:
        """
        Get an optimizer from cache or create a new one.

        Args:
            strategy_type_id: The strategy type
            instrument_id: The instrument
            regime_id: The regime
            parameter_schema: The parameter schema for this strategy
            saved_state: Optional pickled state from database
            tick_value: V3.15.1 - Instrument tick value for scaling tp/sl ranges
        """
        key = self._get_key(strategy_type_id, instrument_id, regime_id)

        if key in self.cache:
            return self.cache[key]

        # V4.0.4: Use per-instrument contract sizes if available, else global default
        sizes = self.instrument_contract_sizes.get(instrument_id, self.contract_sizes)
        # Issue #169: Per-instrument parameter range overrides (e.g. FX tp/sl ticks)
        param_overrides = self.instrument_param_overrides.get(instrument_id)
        # Issue #1336: Missing floor means no parameter-space clamp. The
        # winner-emission check_sl_floor gate remains the fail-closed authority;
        # failing closed here would halt discovery for an unmeasured instrument.
        sl_floor_ticks = self.instrument_sl_floors.get(instrument_id)

        optimizer = BayesianParamOptimizer(
            strategy_type_id=strategy_type_id,
            instrument_id=instrument_id,
            regime_id=regime_id,
            parameter_schema=parameter_schema,
            enable_timeframe_exploration=self.enable_timeframe_exploration,
            exploration_timeframes=self.exploration_timeframes,
            use_ucb_acquisition=self.use_ucb_acquisition,
            ucb_kappa=self.ucb_kappa,
            enable_contract_size_exploration=self.enable_contract_size_exploration,
            contract_sizes=sizes,
            tick_value=tick_value,
            param_overrides=param_overrides,
            sl_floor_ticks=sl_floor_ticks,
            seed=seed, worker_id=worker_id, mode=mode,
            dataset_hash=dataset_hash, objective_identity=objective_identity,
        )

        if saved_state:
            optimizer.load_state(saved_state)

        self.cache[key] = optimizer
        return optimizer

    def get_exhausted_combos(self) -> list[tuple[str, str, int]]:
        """Get list of exhausted strategy/instrument/regime combos."""
        return [key for key, opt in self.cache.items() if opt.is_exhausted]
