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


def _space_dims(space_or_dims) -> list:
    """Return a list of skopt dimensions from a Space, Optimizer.space, or list."""
    if space_or_dims is None:
        return []
    dimensions = getattr(space_or_dims, "dimensions", None)
    if dimensions is not None:
        return list(dimensions)
    return list(space_or_dims)


def _dimension_fingerprint(dim) -> dict:
    """Ordered-independent description of one search-space dimension."""
    if isinstance(dim, Integer):
        kind = "Integer"
    elif isinstance(dim, Real):
        kind = "Real"
    elif isinstance(dim, Categorical):
        kind = "Categorical"
    else:
        kind = type(dim).__name__

    fingerprint: dict[str, Any] = {"name": getattr(dim, "name", None), "type": kind}
    if kind in {"Integer", "Real"}:
        low = getattr(dim, "low", None)
        high = getattr(dim, "high", None)
        fingerprint["low"] = int(low) if kind == "Integer" and low is not None else (
            float(low) if low is not None else None
        )
        fingerprint["high"] = int(high) if kind == "Integer" and high is not None else (
            float(high) if high is not None else None
        )
    categories = getattr(dim, "categories", None)
    if categories is not None:
        fingerprint["categories"] = tuple(categories)
    return fingerprint


def _space_fingerprint(space_or_dims) -> tuple:
    """Ordered tuple of per-dimension fingerprints."""
    return tuple(_dimension_fingerprint(dim) for dim in _space_dims(space_or_dims))


def _spaces_equal(a, b) -> bool:
    return _space_fingerprint(a) == _space_fingerprint(b)


def _named_specs(space) -> dict:
    """Map dimension name → fingerprint fields that do not depend on order."""
    specs = {}
    for fingerprint in _space_fingerprint(space):
        specs[fingerprint["name"]] = {
            key: value for key, value in fingerprint.items() if key != "name"
        }
    return specs


def _point_in_space(params: dict, dims) -> bool:
    """True when every current dimension's value is in-bounds / in-category."""
    for dim in _space_dims(dims):
        name = getattr(dim, "name", None)
        if name not in params or params[name] is None:
            return False
        value = params[name]
        categories = getattr(dim, "categories", None)
        if categories is not None:
            if value not in categories:
                return False
            continue
        low = getattr(dim, "low", None)
        high = getattr(dim, "high", None)
        if low is not None and value < low:
            return False
        if high is not None and value > high:
            return False
    return True


def _identities_compatible(saved_state: dict, dataset_hash: str, objective_identity: str) -> bool:
    """Compare dataset/objective identities when the pickle actually recorded them.

    Pre-#1690 checkpoints have neither key. Those are still space-checked; only a
    *recorded* identity that disagrees with the live worker is a hard reject.
    Empty-vs-empty (unit tests) and empty-saved-vs-live-hash (legacy prod rows)
    are therefore compatible.
    """
    saved_hash = saved_state.get("dataset_hash") or ""
    saved_objective = saved_state.get("objective_identity") or ""
    if saved_hash and saved_hash != (dataset_hash or ""):
        return False
    if saved_objective and saved_objective != (objective_identity or ""):
        return False
    return True


def _space_delta(saved, current) -> str:
    """Classify how a saved search space differs from the live one."""
    if _spaces_equal(saved, current):
        return "equal"

    saved_specs = _named_specs(saved)
    current_specs = _named_specs(current)
    if set(saved_specs) != set(current_specs):
        return "names_misaligned"

    for name, spec in saved_specs.items():
        if spec.get("type") != current_specs[name].get("type"):
            return "type_changed"

    for name, spec in saved_specs.items():
        if spec.get("categories") != current_specs[name].get("categories"):
            return "categories_changed"

    if saved_specs == current_specs:
        return "reordered_space"

    sl_saved = saved_specs.get("sl_ticks") or {}
    sl_current = current_specs.get("sl_ticks") or {}
    saved_low = sl_saved.get("low")
    current_low = sl_current.get("low")
    if saved_low is not None and current_low is not None and current_low > saved_low:
        return "raised_floor"
    return "bounds_changed"


def _canonical_observation(point) -> tuple:
    """Stable identity for an observation vector, including categoricals."""
    items = []
    for value in point:
        if isinstance(value, (bool, str)):
            items.append(value)
            continue
        try:
            items.append(round(float(value), 12))
        except (TypeError, ValueError):
            items.append(value)
    return tuple(items)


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

    # skopt default model_queue_size=None keeps every fitted GP. EI/LCB ask() uses
    # models[-1] only, so a queue of 1 is semantically identical for acquisition.
    MODEL_QUEUE_SIZE = 1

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
        # Issue #1690: persist identities so restore can refuse a different objective/dataset.
        self.dataset_hash = dataset_hash or ""
        self.objective_identity = objective_identity or ""
        self.seed = seed if seed is not None else deterministic_seed(
            strategy_type_id=strategy_type_id, instrument_id=instrument_id,
            parameters={"regime_id": regime_id, "worker_id": worker_id, "mode": mode},
            dataset_hash_value=dataset_hash, objective_identity_value=objective_identity,
        ) % (2**31 - 1)

        self.space = self._build_space(parameter_schema)
        self.param_names = [d.name for d in self.space]

        self.optimizer = self._make_skopt_optimizer(n_initial_points=10)
        self._checkpoint_dirty = True

        self.observation_count = 0
        self.best_score: Optional[float] = None
        self.best_params: Optional[dict] = None
        self.no_improvement_count = 0
        self._exhausted = False
        self._cooldown_until: Optional[datetime] = None
        log.debug("optimizer_seed", seed=self.seed, strategy=strategy_type_id,
                  instrument=instrument_id, worker=worker_id)

    def _apply_model_queue_bound(self) -> bool:
        """Cap retained GPs on a loaded/saved Optimizer. Return True if trimmed."""
        optimizer = getattr(self, "optimizer", None)
        if optimizer is None:
            return False
        if hasattr(optimizer, "max_model_queue_size"):
            optimizer.max_model_queue_size = self.MODEL_QUEUE_SIZE
        models = getattr(optimizer, "models", None)
        if not models or len(models) <= self.MODEL_QUEUE_SIZE:
            return False
        optimizer.models = models[-self.MODEL_QUEUE_SIZE:]
        self._checkpoint_dirty = True
        return True

    @property
    def needs_checkpoint(self) -> bool:
        return bool(self._checkpoint_dirty)

    def mark_checkpointed(self) -> None:
        self._checkpoint_dirty = False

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
        self._checkpoint_dirty = True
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
        new_optimizer = self._make_skopt_optimizer(n_initial_points=0)
        new_optimizer.tell(Xi_pruned, yi_pruned)
        self.optimizer = new_optimizer
        self._checkpoint_dirty = True

        log.info(
            "optimizer_pruned",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            before=n_points,
            after=len(Xi_pruned),
        )

    def _make_skopt_optimizer(self, n_initial_points: int) -> Optimizer:
        """Build a skopt Optimizer on the current live search space."""
        acq_func = "LCB" if self.use_ucb_acquisition else "EI"
        return Optimizer(
            dimensions=self.space,
            base_estimator="GP",
            acq_func=acq_func,
            acq_func_kwargs={"kappa": self.ucb_kappa} if self.use_ucb_acquisition else None,
            n_initial_points=n_initial_points,
            random_state=self.seed,
            model_queue_size=self.MODEL_QUEUE_SIZE,
        )

    def _rebuild_optimizer_from_observations(self, xi: list, yi: list) -> None:
        """Replace the live Optimizer with one fitted on remapped observations."""
        new_optimizer = self._make_skopt_optimizer(n_initial_points=0)
        if xi:
            new_optimizer.tell(xi, yi)
        self.optimizer = new_optimizer
        self._checkpoint_dirty = True
        self.observation_count = len(xi)
        if yi:
            best_idx = min(range(len(yi)), key=lambda i: yi[i])
            self.best_score = -float(yi[best_idx])
            self.best_params = dict(zip(self.param_names, xi[best_idx]))
        else:
            self.best_score = None
            self.best_params = None

    def _named_params_from_point(self, point, saved_names: list) -> Optional[dict]:
        """Remap a saved Xi vector onto current param_names. Never zip by position."""
        params = dict(zip(saved_names, point))
        if any(name not in params for name in self.param_names):
            return None
        return {name: params[name] for name in self.param_names}

    def _migrate_named_observations(self, saved_optimizer) -> tuple[list, list, int]:
        """Keep saved points that fit the live space, remapped by name."""
        saved_names = [dim.name for dim in _space_dims(saved_optimizer.space)]
        xi: list = []
        yi: list = []
        dropped = 0
        saved_xi = getattr(saved_optimizer, "Xi", None) or []
        saved_yi = getattr(saved_optimizer, "yi", None) or []
        for point, score in zip(saved_xi, saved_yi):
            params = self._named_params_from_point(point, saved_names)
            if params is None or not _point_in_space(params, self.space):
                dropped += 1
                continue
            xi.append([params[name] for name in self.param_names])
            yi.append(score)
        return xi, yi, dropped

    def _space_mismatch_log(
        self,
        event: str,
        *,
        reason: str,
        state: dict,
        saved_optimizer,
        action: str,
        migrated: int = 0,
        dropped: int = 0,
        level: str = "warning",
    ) -> None:
        payload = dict(
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            reason=reason,
            saved_dataset_hash=state.get("dataset_hash") or "",
            current_dataset_hash=self.dataset_hash or "",
            saved_objective_identity=state.get("objective_identity") or "",
            current_objective_identity=self.objective_identity or "",
            saved_names=[dim.name for dim in _space_dims(getattr(saved_optimizer, "space", None))],
            current_names=list(self.param_names),
            migrated=migrated,
            dropped=dropped,
            action=action,
        )
        logger = getattr(log, level, log.warning)
        logger(event, **payload)

    def save_state(self) -> bytes:
        """Serialize optimizer state for database storage.

        V5.1.4: Prunes history before serializing to cap pickle size.
        """
        self._prune_optimizer()
        self._apply_model_queue_bound()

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
            # Issue #1690: space/objective identity so restore cannot silently
            # reuse an optimizer built for a different floor, dataset, or objective.
            "dataset_hash": self.dataset_hash,
            "objective_identity": self.objective_identity,
            "sl_floor_ticks": self.sl_floor_ticks,
            "param_overrides": self.param_overrides,
        }
        return pickle.dumps(state)

    def merge_observations(self, remote_state_bytes: bytes) -> int:
        """Merge missing compatible skopt observations without replacing local work."""
        state = pickle.loads(remote_state_bytes)
        if "optimizer" not in state:
            return 0
        remote = state["optimizer"]
        if not _identities_compatible(state, self.dataset_hash, self.objective_identity):
            self._space_mismatch_log(
                "bayesian_space_mismatch",
                reason="objective_or_dataset_identity",
                state=state,
                saved_optimizer=remote,
                action="skip_merge",
            )
            return 0

        delta = _space_delta(remote.space, self.space)
        if delta in {"names_misaligned", "type_changed"}:
            self._space_mismatch_log(
                "bayesian_space_mismatch",
                reason=delta,
                state=state,
                saved_optimizer=remote,
                action="skip_merge",
            )
            return 0

        saved_names = [dim.name for dim in _space_dims(remote.space)]
        known = {_canonical_observation(point) for point in (self.optimizer.Xi or [])}
        merged = 0
        for point, yi in zip(getattr(remote, "Xi", None) or [], getattr(remote, "yi", None) or []):
            params = self._named_params_from_point(point, saved_names)
            if params is None or not _point_in_space(params, self.space):
                continue
            remapped = [params[name] for name in self.param_names]
            canonical = _canonical_observation(remapped)
            if canonical in known:
                continue
            self.record(params, -float(yi), reconciliation=True)
            known.add(canonical)
            merged += 1
        if merged > 0:
            self._checkpoint_dirty = True
        return merged

    def _restore_exact_optimizer(self, state: dict, saved_optimizer) -> None:
        """Restore a pickled optimizer whose ordered space matches the live one."""
        self.seed = state.get("seed", self.seed)
        self.optimizer = saved_optimizer
        trimmed = self._apply_model_queue_bound()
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
        # Only restore exploration flags when they already match the live space
        # so self.space cannot desync from self.optimizer.space.
        saved_tf = state.get("enable_timeframe_exploration", self.enable_timeframe_exploration)
        saved_tf_values = state.get("exploration_timeframes", self.exploration_timeframes)
        saved_cs = state.get(
            "enable_contract_size_exploration", self.enable_contract_size_exploration
        )
        saved_cs_values = state.get("contract_sizes", self.contract_sizes)
        if (
            saved_tf == self.enable_timeframe_exploration
            and list(saved_tf_values) == list(self.exploration_timeframes)
            and saved_cs == self.enable_contract_size_exploration
            and list(saved_cs_values) == list(self.contract_sizes)
        ):
            self.enable_timeframe_exploration = saved_tf
            self.exploration_timeframes = saved_tf_values
            self.enable_contract_size_exploration = saved_cs
            self.contract_sizes = saved_cs_values

        log.info(
            "bayesian_loaded",
            strategy=self.strategy_type_id,
            instrument=self.instrument_id,
            observation_count=self.observation_count,
            timeframe_exploration=self.enable_timeframe_exploration,
        )
        if not trimmed:
            self._checkpoint_dirty = False

    def load_state(self, state_bytes: bytes):
        """Load optimizer state from database."""
        state = pickle.loads(state_bytes)
        if "optimizer" not in state:
            return

        saved_optimizer = state["optimizer"]
        if not _identities_compatible(state, self.dataset_hash, self.objective_identity):
            self._space_mismatch_log(
                "bayesian_space_mismatch",
                reason="objective_or_dataset_identity",
                state=state,
                saved_optimizer=saved_optimizer,
                action="starting_fresh",
            )
            return

        delta = _space_delta(saved_optimizer.space, self.space)
        if delta == "equal":
            self._restore_exact_optimizer(state, saved_optimizer)
            return

        # Issue #1690: never assign a pickled optimizer whose space is not
        # an ordered match for the live dimensions / floors / categories.
        if delta in {"names_misaligned", "type_changed"}:
            self._space_mismatch_log(
                "bayesian_space_mismatch",
                reason=delta,
                state=state,
                saved_optimizer=saved_optimizer,
                action="starting_fresh",
            )
            return

        xi, yi, dropped = self._migrate_named_observations(saved_optimizer)
        if delta == "reordered_space":
            if xi:
                self._space_mismatch_log(
                    "bayesian_observations_migrated",
                    reason="reordered_space",
                    state=state,
                    saved_optimizer=saved_optimizer,
                    action="migrated",
                    migrated=len(xi),
                    dropped=dropped,
                    level="info",
                )
                self._rebuild_optimizer_from_observations(xi, yi)
            else:
                self._space_mismatch_log(
                    "bayesian_space_mismatch",
                    reason="reordered_space",
                    state=state,
                    saved_optimizer=saved_optimizer,
                    action="starting_fresh",
                    migrated=0,
                    dropped=dropped,
                )
            return

        action = "migrating" if xi else "starting_fresh"
        self._space_mismatch_log(
            "bayesian_space_mismatch",
            reason=delta,
            state=state,
            saved_optimizer=saved_optimizer,
            action=action,
            migrated=len(xi),
            dropped=dropped,
        )
        if xi:
            self._space_mismatch_log(
                "bayesian_observations_migrated",
                reason=delta,
                state=state,
                saved_optimizer=saved_optimizer,
                action="migrated",
                migrated=len(xi),
                dropped=dropped,
                level="info",
            )
            self._rebuild_optimizer_from_observations(xi, yi)
        # else: keep the freshly-initialized optimizer from __init__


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
