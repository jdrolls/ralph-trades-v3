#!/usr/bin/env python3
"""
Ralph Trades V3 - Main Engine Entry Point

The self-learning strategy discovery loop.

Usage:
    python main.py              # Run discovery loop (default)
    python main.py --refine     # Run refinement on pending winners
    python main.py --refine-one # Refine one winner and exit
"""

import argparse
import asyncio
import json
import random
import signal
import sys
import uuid
from collections import OrderedDict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional, Any

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.thread_budget import apply_thread_budget
from src.config import get_settings, HAS_MINI_INSTRUMENTS, INSTRUMENT_PARAM_OVERRIDES

# Apply after Settings (picks up engine/.env) and BEFORE pandas/numpy/OpenBLAS.
apply_thread_budget(get_settings().ralph_blas_threads)

import pandas as pd

import numpy as np
import structlog
from sqlalchemy import func as sa_func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from src.utils.logging import configure_logging, RunContext
from src.utils.hashing import hash_params
from src.utils.research_provenance import (
    CALENDAR_VERSION,
    COST_MODEL_VERSION,
    ECONOMICS_EPOCH,
    FILL_MODEL_VERSION,
    LIFECYCLE_MODEL_VERSION,
    SOURCE_CONTRACT_POLICY,
    DatasetRevisionChanged,
    build_provenance,
    code_revision,
    deterministic_seed,
    engine_version,
    objective_identity,
    optimizer_compatibility_identity,
    research_code_identity,
    timestamp_or_none,
    trial_identity,
)
from src.utils.trading_calendar import count_trading_days
from src.learning import (
    ThompsonSampler,
    OptimizerCache,
    create_default_detector,
    quick_hurdle,
    deflated_sharpe_ratio,
    dsr_gate_verdict,
    get_dsr_confidence,
    RefinementOptimizer,
    RefinementResult,
)
from src.learning.realism import check_sl_floor, compute_bar_range_realism_score, load_instrument_sl_floors  # Issues #314, #657, #1336
from src.core.session_metrics import calculate_session_metrics, metric_contract
from src.core.statistics import dsr_inputs_from_session_metrics, serializable_dsr_inputs
from src.core.apex import (
    evaluate_strategy_for_apex,
    evaluate_strategy_for_apex_v310,
    calculate_phase1_score,
    calculate_phase2_score,
    calculate_phase3_score,
    calculate_all_phase_scores,
    calculate_optimization_target,
    PhaseWeights,
    ApexPhaseSimulator,
    # V5.0: New Apex 4.0 scoring
    evaluate_strategy_v5,
    calculate_market_edge,
    calculate_v5_score,
    scale_trades_for_contract_size,
    # V5.1: Dual-mode scoring
    score_for_eval,
    APEX_V4_ACCOUNTS,
)
from src.core.firm_configs import CURRENT_SCORE_VERSION
from src.data.loader import DataLoader
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.execution_profile import build_instrument_backtest_config
from src.backtest.signal_align import align_signals_to_1m
from src.strategies import get_strategy, STRATEGY_REGISTRY
from src.utils.namer import generate_name
from src.database.connection import get_db
from src.database.models import (
    Instrument,
    StrategyType,
    Run,
    BanditWeight,
    OptimizerState,
    RegimeHistory,
    Winner,
    Regime,
    GlobalStat,
)
from src.database.trade_artifacts import (
    encode_trades,
    publish_artifact,
)
from src.learning.trial_claims import ClaimOutcome, TrialClaimManager


settings = get_settings()
log = structlog.get_logger()
RESEARCH_RULE_VERSION = f"apex-v4-score-{CURRENT_SCORE_VERSION}"

# Global shutdown flag
shutdown_requested = False


def require_pa_economic_score(v5_result: dict, horizon_days: int = 90) -> float:
    """Return corrected PA cash or fail closed with a visible reason.

    A missing lifecycle result is not a zero-dollar observation and must never
    let refinement fall back to Sharpe or another legacy scalar.
    """
    key = f"pa_economic_score_{horizon_days}d"
    value = (v5_result.get("pa") or {}).get(key)
    if value is None:
        lifecycle = (v5_result.get("pa") or {}).get(
            f"cash_lifecycle_{horizon_days}d"
        ) or {}
        reason = lifecycle.get("unsupported_reason") or "corrected PA cash is unavailable"
        raise ValueError(f"{key} unavailable: {reason}")
    return float(value)


def pa_winner_qualifies(v5_result: dict, minimum_net_cash: float) -> bool:
    """Gate PA winners in the corrected objective's dollar unit only.

    Survival, payout cadence, fees, and consistency enforcement are already
    represented in unconditional net cash. Reapplying them here would restore
    the retired multiplicative proxy under a new label.
    """
    return require_pa_economic_score(v5_result) >= float(minimum_net_cash)


def require_apex_account_config(account_size: int):
    """Resolve an exact Apex product size without substituting nearby rules."""
    try:
        return APEX_V4_ACCOUNTS[int(account_size)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"unsupported Apex account_size={account_size}; refusing to score"
        ) from exc


def handle_shutdown(signum, frame):
    """Handle graceful shutdown."""
    global shutdown_requested
    log.info("shutdown_requested", signal=signum)
    shutdown_requested = True


def convert_numpy_types(obj: Any) -> Any:
    """Convert numpy types to Python native types for JSON serialization."""
    import pandas as pd
    from datetime import datetime, date

    if isinstance(obj, pd.DataFrame):
        # Convert DataFrame to list of dicts, converting timestamps to strings
        df_dict = obj.to_dict("records")
        return convert_numpy_types(df_dict)  # Recursively convert timestamps
    elif isinstance(obj, (pd.Timestamp, datetime, date)):
        # Convert pandas Timestamp/datetime/date to ISO format string
        return obj.isoformat()
    elif isinstance(obj, (np.bool_, bool)):
        # Convert numpy bool to Python bool
        return bool(obj)
    elif isinstance(obj, np.integer):
        return int(obj)
    elif isinstance(obj, np.floating):
        if np.isnan(obj):
            return None
        return float(obj)
    elif isinstance(obj, np.ndarray):
        return convert_numpy_types(obj.tolist())
    elif isinstance(obj, dict):
        return {k: convert_numpy_types(v) for k, v in obj.items()}
    elif isinstance(obj, float):  # Catch standard python float('nan')
        import math

        if math.isnan(obj):
            return None
        return obj
    elif isinstance(obj, (list, tuple)):
        return [convert_numpy_types(item) for item in obj]
    return obj


def _write_local_trade_cache(run_id, trades_df) -> None:
    """Best-effort discovery-local parquet cache. Not durability (#1704)."""
    if trades_df is None or not isinstance(trades_df, pd.DataFrame) or trades_df.empty:
        return
    today = date.today()
    results_dir = (
        Path(__file__).parent.parent
        / "data"
        / "results"
        / f"{today.year}"
        / f"{today.month:02d}"
        / f"{today.day:02d}"
    )
    results_dir.mkdir(parents=True, exist_ok=True)
    file_path = results_dir / f"{run_id}.parquet"
    cached = trades_df.copy()
    if "ExitTime" in cached.columns:
        cached["ExitTime"] = pd.to_datetime(cached["ExitTime"])
    tmp_path = file_path.with_suffix(".parquet.tmp")
    cached.to_parquet(tmp_path, index=False, compression="snappy")
    tmp_path.replace(file_path)
    log.debug("trades_saved_parquet", run_id=str(run_id), path=str(file_path))


class RalphEngine:
    """
    The main Ralph V3 engine.

    Orchestrates the self-learning strategy discovery loop:
    1. Regime Detection - What is the market doing?
    2. Strategy Selection - Which strategy type to test? (Thompson Sampling)
    3. Parameter Suggestion - What parameters to use? (Bayesian Optimization)
    4. Deduplication - Have we tested this before?
    5. Backtest Execution - Run the pessimistic backtest
    6. Learning - Update bandit and optimizer
    7. Validation - Apply DSR to winners
    """

    def __init__(self, mode: str = "eval"):
        """
        Initialize the Ralph engine.

        Args:
            mode: 'eval' or 'pa' — determines scoring function, winner criteria,
                  and which TS/Bayesian state to load. V5.1 dual-mode support.
        """
        self.mode = mode  # V5.1: 'eval' or 'pa'
        self.settings = get_settings()
        self.code_revision = code_revision()
        self.research_code_identity = research_code_identity()
        self._research_metric_version = metric_contract().get("metric_version", "unknown")
        # Persist and hash effective runtime settings that can alter scores,
        # gates, explored parameter domains, or optimizer observations.  Env
        # changes therefore cannot silently reuse incompatible evidence.
        self._research_objective_settings = {
            "apex_account_size": self.settings.ralph_apex_account_size,
            "apex_drawdown_type": self.settings.ralph_apex_drawdown_type,
            "contract_size_exploration": self.settings.ralph_contract_size_exploration,
            "contract_sizes": self.settings.ralph_contract_sizes,
            "dsr_gate_enabled": self.settings.ralph_dsr_gate_enabled,
            "engine_min_profit_factor": self.settings.engine_min_profit_factor,
            "engine_min_sharpe": self.settings.engine_min_sharpe,
            "engine_min_trades": self.settings.engine_min_trades,
            "eval_min_pass_rate": self.settings.ralph_eval_min_pass_rate,
            "eval_min_sharpe": self.settings.ralph_eval_min_sharpe,
            "exploration_epsilon": self.settings.ralph_exploration_epsilon,
            "exploration_timeframes": self.settings.ralph_exploration_timeframes,
            "hierarchical_prior_weight": self.settings.ralph_hierarchical_prior_weight,
            "htf_entry_index_fix": self.settings.htf_entry_index_fix,
            "min_pa_extraction_ev": self.settings.ralph_min_pa_extraction_ev,
            "min_pa_payouts": self.settings.ralph_min_pa_payouts,
            "min_pa_survival": self.settings.ralph_min_pa_survival,
            "min_trials_per_instrument": self.settings.ralph_min_trials_per_instrument,
            "min_trials_per_pair": self.settings.ralph_min_trials_per_pair,
            "quick_filter_sharpe": self.settings.ralph_quick_filter_sharpe,
            "realism_threshold": self.settings.ralph_realism_threshold,
            "tiered_eval": self.settings.ralph_tiered_eval,
            "timeframe_exploration": self.settings.ralph_timeframe_exploration,
            "ucb_kappa": self.settings.ralph_ucb_kappa,
            "use_hierarchical_bandit": self.settings.ralph_use_hierarchical_bandit,
            "use_ucb_acquisition": self.settings.ralph_use_ucb_acquisition,
            "winner_min_profit_factor": self.settings.winner_min_profit_factor,
        }
        self._research_objective_identity = objective_identity(
            mode=getattr(self, "mode", "eval"),
            metric_version=self._research_metric_version,
            fill_model_version=FILL_MODEL_VERSION,
            cost_model_version=COST_MODEL_VERSION,
            lifecycle_model_version=LIFECYCLE_MODEL_VERSION,
            economics_epoch=ECONOMICS_EPOCH,
            calendar_version=CALENDAR_VERSION,
            rule_version=RESEARCH_RULE_VERSION,
            wfv_enabled=self.settings.ralph_wfv_enabled,
            wfv_exclude_holdout=self.settings.ralph_wfv_exclude_holdout_from_selection,
            wfv_train_pct=self.settings.ralph_wfv_train_pct,
            wfv_min_pf=self.settings.ralph_wfv_oos_min_pf,
            research_code_identity_value=self.research_code_identity,
            objective_settings=self._research_objective_settings,
        )

        # V3.11: Use hierarchical bandit if configured (for transfer learning)
        if self.settings.ralph_use_hierarchical_bandit:
            from src.learning import HierarchicalThompsonSampler

            self.bandit = HierarchicalThompsonSampler(
                strategy_prior_weight=self.settings.ralph_hierarchical_prior_weight
            )
        else:
            self.bandit = ThompsonSampler()

        # V3.8: Initialize optimizer cache with timeframe exploration settings
        # V3.11: Added UCB acquisition function for more exploration
        # V3.14: Added contract_size exploration
        # V4.0.4: Per-instrument contract sizes (only has-mini instruments get fractional)
        exploration_tfs = self.settings.ralph_exploration_timeframes.split(",")
        contract_sizes = [
            float(x) for x in self.settings.ralph_contract_sizes.split(",")
        ]
        # Build per-instrument size map: has-mini gets full range, others get [1.0, 2.0]
        instrument_contract_sizes: dict[str, list[float]] = {}
        # Will be populated in load_instruments() once we know which instruments exist
        self._all_contract_sizes = contract_sizes
        self.optimizer_cache = OptimizerCache(
            enable_timeframe_exploration=self.settings.ralph_timeframe_exploration,
            exploration_timeframes=exploration_tfs,
            use_ucb_acquisition=self.settings.ralph_use_ucb_acquisition,
            ucb_kappa=self.settings.ralph_ucb_kappa,
            enable_contract_size_exploration=self.settings.ralph_contract_size_exploration,
            contract_sizes=contract_sizes,
            instrument_contract_sizes=instrument_contract_sizes,
            instrument_param_overrides=INSTRUMENT_PARAM_OVERRIDES,
            # Issue #1336: One-shot startup read; floor changes require engine restart.
            instrument_sl_floors=load_instrument_sl_floors(),
        )

        self.regime_detector = create_default_detector()
        # V3.10: Workers use preload=False - coordinator handles preloading before fork
        # Workers inherit the pre-populated DataLoader._global_cache via COW
        self.data_loader = DataLoader(preload=False)
        # Cache for instrument configs (for backtester init)
        self.instrument_configs = {}

        # Cache for database entities (stored as dicts to avoid SQLAlchemy detached instances)
        self.instruments: list[dict] = []
        self.strategy_types: list[dict] = []
        self.regimes: dict[str, int] = {}  # name -> id

        # V3.4: Bounded LRU for lazily loaded optimizer saved states from DB.
        self.optimizer_saved_states: OrderedDict[
            tuple[str, str, int], Optional[bytes]
        ] = OrderedDict()
        self.optimizer_state_versions: dict[tuple[str, str, int], int] = {}
        self.trial_claim_manager = TrialClaimManager(self.mode)
        self.claims_won = 0
        self.claims_busy = 0
        self.claims_completed_elsewhere = 0
        self.claims_reclaimed = 0
        self.trials_completed = 0
        self.total_claim_attempts = 0

        # Missing data blacklist (instrument_id -> valid_after_datetime)
        self.missing_data_blacklist: dict[str, datetime] = {}

        # V3.15 P6: In-memory cache for pair trial counts
        # Keyed by (strategy_type_id, instrument_id) -> count
        # Bulk-loaded at startup, incremented on save_run()
        self._pair_trial_cache: dict[tuple[str, str], int] = {}

        # V4.0.2: In-memory cache for per-instrument total trial counts
        # Keyed by instrument_id -> count (summed across all strategies)
        # Used by select_instrument() exploration floor
        self._instrument_trial_cache: dict[str, int] = {}

        # V3.4: Checkpoint interval (save optimizer state every N runs)
        self.checkpoint_interval = 100
        self.runs_since_checkpoint = 0

        # Stats
        self.runs_this_session = 0
        self.winners_this_session = 0
        self.start_time = datetime.now()

        # C2/#828: WFV fail-closed error-rate alarm counters (per worker process).
        # Every WFV error path now rejects (fail-closed) instead of silently
        # passing; these track the running error-reject fraction so a systemic
        # break (a single raise fleet-wide that used to disable the gate) surfaces.
        self._wfv_total = 0
        self._wfv_error_rejects = 0
        self._wfv_alarm_fired = False

        # V3.4.3: Parallel worker support
        self.worker_id: int = 0
        self.shutdown_event: Optional[any] = (
            None  # multiprocessing.Event when in parallel mode
        )

    def check_status(self) -> bool:
        """Check status.json for running state."""
        try:
            status_path = Path(__file__).parent.parent / "state" / "status.json"
            if not status_path.exists():
                return True  # Default to running if no file

            with open(status_path, "r") as f:
                data = json.load(f)
                return data.get("running", True)
        except Exception:
            return True

    def _trial_coordination_metrics(self) -> dict[str, float]:
        elapsed = max((datetime.now() - self.start_time).total_seconds(), 0.0)
        return {
            "duplicate_work_fraction": (
                (self.claims_busy + self.claims_completed_elsewhere) / self.total_claim_attempts
                if self.total_claim_attempts else 0.0
            ),
            "unique_valid_trials_per_sec": self.trials_completed / elapsed if elapsed else 0.0,
        }

    def update_status(self, task: str):
        """Update current task in status.json."""
        try:
            status_path = Path(__file__).parent.parent / "state" / "status.json"
            status_path.parent.mkdir(parents=True, exist_ok=True)

            # Read existing to preserve running state
            current_data = {"running": True}
            if status_path.exists():
                try:
                    with open(status_path, "r") as f:
                        current_data = json.load(f)
                except:
                    pass

            current_data["current_task"] = task
            current_data["last_update"] = datetime.now().isoformat()
            current_data.update(self._trial_coordination_metrics())

            with open(status_path, "w") as f:
                json.dump(current_data, f)
        except Exception as e:
            log.warning("status_update_failed", error=str(e))

    def load_from_database(self):
        """Load instruments, strategies, bandit weights, and optimizer states from database."""
        with get_db() as db:
            # Load instruments - convert to dicts to avoid detached instance errors
            instruments = db.query(Instrument).filter(Instrument.active == True).all()
            self.instruments = [
                {
                    "id": i.id,
                    "symbol": i.symbol,
                    "description": i.description,
                    "tick_value": i.tick_value,
                    "point_value": i.point_value,
                }
                for i in instruments
            ]
            log.info("loaded_instruments", count=len(self.instruments))

            # V4.0.4: Populate per-instrument contract sizes
            # Has-mini instruments get the full range, all others get [1.0, 2.0]
            for inst in self.instruments:
                if inst["id"] in HAS_MINI_INSTRUMENTS:
                    self.optimizer_cache.instrument_contract_sizes[inst["id"]] = self._all_contract_sizes
                else:
                    self.optimizer_cache.instrument_contract_sizes[inst["id"]] = [1.0, 2.0]

            # Load strategy types - convert to dicts
            strategies = (
                db.query(StrategyType).filter(StrategyType.active == True).all()
            )
            self.strategy_types = [
                {"id": s.id, "name": s.name, "parameter_schema": s.parameter_schema}
                for s in strategies
            ]
            log.info("loaded_strategy_types", count=len(self.strategy_types))

            # Load regimes
            regimes = db.query(Regime).all()
            self.regimes = {r.name: r.id for r in regimes}
            log.info("loaded_regimes", count=len(self.regimes))

            # V5.1: Load bandit weights filtered by mode
            weights = db.query(BanditWeight).filter(BanditWeight.mode == self.mode).all()
            weight_dicts = [
                {
                    "strategy_type_id": w.strategy_type_id,
                    "instrument_id": w.instrument_id,
                    "regime_id": w.regime_id,
                    "alpha": w.alpha,
                    "beta": w.beta,
                    "total_trials": w.total_trials,
                    "total_wins": w.total_wins,
                }
                for w in weights
            ]
            self.bandit.load_from_db(weight_dicts)
            log.info("loaded_bandit_weights", count=len(weight_dicts), mode=self.mode)

            log.info(
                "optimizer_state_lazy_loading_enabled",
                cache_capacity=256,
                mode=self.mode,
            )

            # Bulk-load only trials from this source/objective epoch.  Legacy
            # rows remain auditable but cannot satisfy current exploration
            # floors or inflate current DSR multiplicity.
            pair_counts = (
                db.query(
                    Run.strategy_type_id,
                    Run.instrument_id,
                    Run.dataset_hash,
                    Run.objective_identity,
                    sa_func.count(),
                )
                .filter(
                    Run.optimization_mode == self.mode,
                    Run.objective_identity == self._research_objective_identity,
                )
                .group_by(
                    Run.strategy_type_id,
                    Run.instrument_id,
                    Run.dataset_hash,
                    Run.objective_identity,
                )
                .all()
            )
            current_hashes: dict[str, str] = {}
            for instrument in self.instruments:
                instrument_id = instrument["id"]
                try:
                    frame = self.data_loader.get_data(instrument_id)
                    if frame.empty:
                        continue
                    current_hashes[instrument_id] = self.data_loader.get_dataset_provenance(
                        instrument_id, frame=frame
                    )["dataset_hash"]
                except (FileNotFoundError, ValueError):
                    # Missing datasets cannot contribute usable current trials.
                    continue
            self._pair_trial_cache = {
                (row[0], row[1]): row[4]
                for row in pair_counts
                if current_hashes.get(row[1]) == row[2]
            }
            log.info("loaded_pair_trial_cache", pairs=len(self._pair_trial_cache))

            # V4.0.2: Derive per-instrument trial counts from pair cache
            self._instrument_trial_cache = {}
            for (_, inst_id), count in self._pair_trial_cache.items():
                self._instrument_trial_cache[inst_id] = (
                    self._instrument_trial_cache.get(inst_id, 0) + count
                )
            log.info("loaded_instrument_trial_cache", instruments=len(self._instrument_trial_cache))

    def _get_optimizer_saved_state(
        self, optimizer_key: tuple[str, str, int]
    ) -> Optional[bytes]:
        """Return a mode-scoped optimizer checkpoint from the bounded LRU or database."""
        if optimizer_key in self.optimizer_saved_states:
            self.optimizer_saved_states.move_to_end(optimizer_key)
            return self.optimizer_saved_states[optimizer_key]

        strategy_type_id, instrument_id, regime_id = optimizer_key
        try:
            compatibility_key = self._optimizer_compatibility_key(instrument_id)
            with get_db() as db:
                saved_state = (
                    db.query(OptimizerState.model_pickle, OptimizerState.version)
                    .filter(
                        OptimizerState.strategy_type_id == strategy_type_id,
                        OptimizerState.instrument_id == instrument_id,
                        OptimizerState.regime_id == regime_id,
                        OptimizerState.mode == self.mode,
                        OptimizerState.compatibility_key == compatibility_key,
                    )
                    .order_by(OptimizerState.last_updated.desc())
                    .first()
                )
        except Exception as exc:
            # A read-side DB blip must not abort a fresh discovery cell — the
            # eager version made no per-cell read. Degrade to "no saved state"
            # (start fresh) rather than raising into the loop handler.
            log.warning(
                "optimizer_state_lazy_load_failed",
                strategy_type_id=strategy_type_id,
                instrument_id=instrument_id,
                regime_id=regime_id,
                mode=self.mode,
                error=str(exc),
            )
            return None

        saved_state, version = (saved_state or None, 0) if saved_state is None else (saved_state[0], saved_state[1])
        self.optimizer_saved_states[optimizer_key] = saved_state
        self.optimizer_state_versions[optimizer_key] = version
        if len(self.optimizer_saved_states) > 256:
            self.optimizer_saved_states.popitem(last=False)

        return saved_state

    def _optimizer_compatibility_key(self, instrument_id: str) -> str:
        """Return source/objective identity for optimizer checkpoints."""
        manifest = self.data_loader.get_dataset_provenance(instrument_id)
        return optimizer_compatibility_identity(
            dataset_hash_value=manifest.get("dataset_hash", ""),
            objective_identity_value=self._research_objective_identity,
            code_revision_value=self.code_revision,
        )

    def refresh_bandit_from_db(self):
        """
        V3.4.3: Reload bandit weights from database.
        Called periodically by workers to sync with other workers' discoveries.
        V5.1: Filtered by mode.
        """
        with get_db() as db:
            weights = db.query(BanditWeight).filter(BanditWeight.mode == self.mode).all()
            weight_dicts = [
                {
                    "strategy_type_id": w.strategy_type_id,
                    "instrument_id": w.instrument_id,
                    "regime_id": w.regime_id,
                    "alpha": w.alpha,
                    "beta": w.beta,
                    "total_trials": w.total_trials,
                    "total_wins": w.total_wins,
                }
                for w in weights
            ]
            self.bandit.load_from_db(weight_dicts)
        log.debug("bandit_refreshed", worker_id=self.worker_id)

    def get_current_regime(self, instrument_id: str) -> int:
        """
        Get the current regime for an instrument.
        Uses recent data to classify market state.
        """
        # Load recent data to detect regime
        try:
            # Find symbol from ID
            symbol = next(
                (i["symbol"] for i in self.instruments if i["id"] == instrument_id),
                None,
            )
            if not symbol:
                return self.regimes.get("LowVol_Trending", 1)

            # Get data (last 30 days is enough for regime)
            # The loader caches, so this is fast
            df = self.data_loader.get_data(symbol)

            if df.empty:
                return self.regimes.get("LowVol_Trending", 1)

            # Detect regime
            # We use the last available day
            last_date = df.index[-1].date()

            # Check if we have history for this date
            with get_db() as db:
                history = (
                    db.query(RegimeHistory)
                    .filter(
                        RegimeHistory.instrument_id == instrument_id,
                        RegimeHistory.date == last_date,
                    )
                    .first()
                )

                if history:
                    return history.regime_id

            # If not in DB, calculate it live
            regime_name = self.regime_detector.detect(df)
            return self.regimes.get(regime_name, 1)

        except DatasetRevisionChanged:
            # A pinned epoch must never be silently replaced by fallback regime
            # data; stop this trial and let the worker adopt a fresh epoch.
            raise
        except Exception as e:
            log.warning("regime_detection_failed", error=str(e))
            return self.regimes.get("LowVol_Trending", 1)

    def select_instrument(self, available_instruments: list[dict] | None = None) -> dict:
        """
        V4.0.2: Select instrument with per-instrument exploration floor.

        Ensures every instrument gets at least ralph_min_trials_per_instrument
        total runs before falling back to uniform random selection. This prevents
        newly added instruments from being starved by random chance.

        Args:
            available_instruments: Pre-filtered list (excluding blacklisted).
                                   Falls back to self.instruments if None.
        """
        candidates = available_instruments or self.instruments
        min_trials = self.settings.ralph_min_trials_per_instrument

        # Find under-explored instruments
        under_explored = [
            i for i in candidates
            if self._instrument_trial_cache.get(i["id"], 0) < min_trials
        ]

        if under_explored:
            selected = random.choice(under_explored)
            log.debug(
                "instrument_exploration_selected",
                instrument=selected["id"],
                trials=self._instrument_trial_cache.get(selected["id"], 0),
                min_required=min_trials,
                under_explored_count=len(under_explored),
            )
            return selected

        return random.choice(candidates)

    def _select_strategy_with_exploration_floor(
        self,
        available_strategies: list[str],
        instrument_id: str,
        regime_id: int,
    ) -> str:
        """
        V3.14.4: Strategy selection with per-pair exploration floor.

        Ensures every strategy-instrument pair gets sufficient trials before
        Thompson Sampling can deprioritize it. This prevents "lucky starvation"
        where a profitable combination is never discovered due to random chance.

        The per-pair minimum (default 25) implicitly satisfies the global minimum
        (25 pairs × 25 instruments = 625 trials per strategy > 200 global minimum).

        Args:
            available_strategies: List of strategy type IDs
            instrument_id: Current instrument
            regime_id: Current regime

        Returns:
            Selected strategy_type_id
        """
        settings = self.settings
        min_per_pair = settings.ralph_min_trials_per_pair

        # Step 1: Find strategies under-explored FOR THIS INSTRUMENT
        under_explored = []
        pair_counts = {}

        for s_id in available_strategies:
            count = self._count_pair_trials(s_id, instrument_id)
            pair_counts[s_id] = count
            if count < min_per_pair:
                under_explored.append(s_id)

        if under_explored:
            # Force exploration of under-explored pairs for this instrument
            selected = random.choice(under_explored)
            log.debug(
                "pair_exploration_selected",
                strategy=selected,
                instrument=instrument_id,
                pair_trials=pair_counts[selected],
                min_required=min_per_pair,
                under_explored_count=len(under_explored),
            )
            return selected

        # Step 2: All pairs for this instrument have sufficient coverage
        # Use Thompson Sampling with epsilon-greedy exploration
        return self.bandit.select_strategy(
            instrument_id=instrument_id,
            regime_id=regime_id,
            available_strategies=available_strategies,
            epsilon=settings.ralph_exploration_epsilon,
        )

    def _count_strategy_trials(self, strategy_type_id: str) -> int:
        """
        V3.11: Count total trials for a strategy type across ALL instruments and regimes.

        This provides a global exploration floor, ensuring each strategy type
        gets sufficient exploration before Thompson Sampling dominates.

        Note: With V3.14.4 per-pair minimum of 25, this is largely superseded
        (25 pairs × 25 instruments = 625 > 200 global minimum).
        """
        with get_db() as db:
            query = db.query(Run).filter(Run.strategy_type_id == strategy_type_id)
            # V5.1: Filter by mode so eval and PA have independent exploration floors
            if self.mode:
                query = query.filter(Run.optimization_mode == self.mode)
            count = query.count()
        return count

    def _count_pair_trials(self, strategy_type_id: str, instrument_id: str) -> int:
        """
        V3.14.4: Count trials for a specific strategy-instrument pair.
        V3.15 P6: Now reads from in-memory cache (bulk-loaded at startup,
        incremented on save_run). Eliminates per-trial DB query.
        """
        return self._pair_trial_cache.get((strategy_type_id, instrument_id), 0)

    def check_duplicate(
        self, strategy_type_id: str, instrument_id: str, params: dict, regime_id: int
    ) -> Optional[float]:
        """Check if this exact configuration has been tested in this regime and mode.
        V5.1: Filter by optimization_mode so eval and PA can test the same params independently.

        Returns:
            None if no duplicate exists, or the optimization_score of the existing run.
            This allows callers to feed the score back to the optimizer on restart
            (when saved optimizer state lags behind actual runs).
        """
        # Parameter equality alone is unsafe: a source refresh or score-rule
        # change makes old evidence non-comparable.  The loader has already
        # loaded this instrument while detecting its regime, so this resolves
        # the pinned epoch identity without another data read.
        dataset_manifest = self.data_loader.get_dataset_provenance(instrument_id)
        trial_id = self._trial_identity(
            strategy_type_id, instrument_id, params, regime_id,
            dataset_manifest.get("dataset_hash", ""),
        )

        with get_db() as db:
            query = db.query(Run.optimization_score).filter(
                Run.trial_identity == trial_id,
                Run.regime_id == regime_id,
            )
            # V5.1: Only count duplicates within the same mode
            if self.mode:
                query = query.filter(Run.optimization_mode == self.mode)
            row = query.first()

        if row is None:
            return None
        return float(row[0] or 0.0)

    def _complete_trial_claim(self, trial_identity_value: Optional[str], regime_id: int,
                              run_id: str, acquired: bool) -> None:
        if not acquired or not trial_identity_value:
            return
        try:
            completed = self.trial_claim_manager.complete(
                trial_identity_value, regime_id, self.mode,
                f"{self.mode}-{self.worker_id}", run_id,
            )
            if completed:
                self.trials_completed += 1
        except Exception as exc:
            log.warning("trial_claim_complete_failed", error=str(exc), trial_identity=trial_identity_value)

    def _trial_identity(
        self, strategy_type_id: str, instrument_id: str, params: dict,
        regime_id: int, dataset_hash_value: str, *, mode: str | None = None,
        objective_identity_value: str | None = None,
    ) -> str:
        identity_params = dict(params)
        valid_timeframes = {"1m", "2m", "5m", "10m", "15m", "30m", "60m"}
        base_timeframe = identity_params.get("base_timeframe")
        if base_timeframe not in valid_timeframes:
            try:
                strategy = get_strategy(strategy_type_id)
                required = getattr(strategy, "required_timeframes", None) or ["1m"]
                base_timeframe = required[0]
            except ValueError:
                base_timeframe = "1m"
            identity_params["base_timeframe"] = base_timeframe
        return trial_identity(
            strategy_type_id=strategy_type_id,
            instrument_id=instrument_id,
            regime_id=regime_id,
            parameters=identity_params,
            mode=mode or getattr(self, "mode", "eval"),
            dataset_hash_value=dataset_hash_value,
            objective_identity_value=(
                objective_identity_value
                or getattr(self, "_research_objective_identity", "legacy-objective")
            ),
            code_revision_value=getattr(self, "code_revision", "unknown"),
        )

    def _objective_identity_for_mode(self, mode: str) -> str:
        """Build the exact objective identity for a claimed refinement mode."""
        if mode not in {"eval", "pa"}:
            raise ValueError(f"unsupported refinement mode: {mode!r}")
        return objective_identity(
            mode=mode,
            metric_version=self._research_metric_version,
            fill_model_version=FILL_MODEL_VERSION,
            cost_model_version=COST_MODEL_VERSION,
            lifecycle_model_version=LIFECYCLE_MODEL_VERSION,
            economics_epoch=ECONOMICS_EPOCH,
            calendar_version=CALENDAR_VERSION,
            rule_version=RESEARCH_RULE_VERSION,
            wfv_enabled=self.settings.ralph_wfv_enabled,
            wfv_exclude_holdout=self.settings.ralph_wfv_exclude_holdout_from_selection,
            wfv_train_pct=self.settings.ralph_wfv_train_pct,
            wfv_min_pf=self.settings.ralph_wfv_oos_min_pf,
            research_code_identity_value=self.research_code_identity,
            objective_settings=self._research_objective_settings,
        )

    def _bind_refinement_mode(self, mode: str) -> None:
        """Bind a shared refinement worker to its newly claimed objective.

        Refinement workers service both queues.  Binding before any backtest is
        essential: scoring, WFV, run provenance, and persistence all consult
        ``self.mode`` while the grid is evaluated.
        """
        self._research_objective_identity = self._objective_identity_for_mode(mode)
        self.mode = mode

    def _build_run_provenance(
        self, strategy_type_id: str, instrument_id: str, params: dict,
        regime_id: int, manifest: dict, evaluated_frame: pd.DataFrame,
        holdout_boundary: Optional[pd.Timestamp],
    ) -> dict:
        """Build provenance from the exact train frame used by the objective."""
        evaluated_start = evaluated_frame.index[0] if not evaluated_frame.empty else None
        evaluated_end = evaluated_frame.index[-1] if not evaluated_frame.empty else None
        source_start = manifest.get("start")
        source_end = manifest.get("end")
        # Empty means no bars were evaluated.  Keep those bounds NULL rather
        # than borrowing the source range and claiming work that did not occur.
        train_start = evaluated_start
        train_end = evaluated_end
        dataset_hash_value = manifest.get("dataset_hash", "")
        trial_id = self._trial_identity(
            strategy_type_id, instrument_id, params, regime_id, dataset_hash_value,
        )
        objective_id = getattr(self, "_research_objective_identity", "legacy-objective")
        metric_version = getattr(self, "_research_metric_version", "session-return-v1")
        code_rev = getattr(self, "code_revision", "unknown")
        seed = deterministic_seed(
            strategy_type_id=strategy_type_id,
            instrument_id=instrument_id,
            parameters=params,
            dataset_hash_value=dataset_hash_value,
            objective_identity_value=objective_id,
        )
        # Holdout bounds come from the same full source frame as the WFV split;
        # the objective frame remains strictly before the boundary (#828).
        return build_provenance(
            manifest=manifest,
            evaluated_start=evaluated_start,
            evaluated_end=evaluated_end,
            train_start=train_start,
            train_end=train_end,
            holdout_boundary=holdout_boundary,
            holdout_end=source_end if holdout_boundary is not None else None,
            mode=getattr(self, "mode", "eval"),
            metric_version=metric_version,
            rule_version=RESEARCH_RULE_VERSION,
            fill_model_version=FILL_MODEL_VERSION,
            cost_model_version=COST_MODEL_VERSION,
            lifecycle_model_version=LIFECYCLE_MODEL_VERSION,
            economics_epoch=ECONOMICS_EPOCH,
            calendar_version=CALENDAR_VERSION,
            seed=seed,
            code_revision_value=code_rev,
            objective_identity_value=objective_id,
            trial_identity_value=trial_id,
            objective_settings=getattr(self, "_research_objective_settings", {}),
        )

    def run_backtest(
        self,
        strategy_type: dict,
        instrument: dict,
        params: dict,
        holdout_boundary: Optional[pd.Timestamp] = None,
        regime_id: int = 0,
    ) -> dict:
        """
        Run a REAL vectorized backtest using historical data.

        V3.7: Multi-timeframe support - loads additional timeframes if strategy requires them.
        V3.8: base_timeframe can be a hyperparameter from Bayesian optimizer.
        """
        # V3.8.1: Use strategy ID, not name - registry uses short IDs like "orb", not full names
        st_id = strategy_type.get("id") or strategy_type.get("name", "").lower()

        # Get strategy instance from registry
        try:
            strategy = get_strategy(st_id)
        except ValueError:
            log.warning("strategy_not_in_registry", name=st_id)
            strategy = None

        # V3.8: Extract base_timeframe from params (if present from Bayesian optimizer)
        # Otherwise use strategy's required_timeframes[0] or default to "1m"
        # V3.8.1: Validate that base_timeframe is a valid string timeframe
        VALID_TIMEFRAMES = {"1m", "2m", "5m", "10m", "15m", "30m", "60m"}
        base_tf = params.pop("base_timeframe", None)

        # Validate the timeframe is a valid string - corrupted optimizer states may have bad values
        if base_tf is not None and (
            not isinstance(base_tf, str) or base_tf not in VALID_TIMEFRAMES
        ):
            log.warning("invalid_base_timeframe", value=str(base_tf), using="1m")
            base_tf = None  # Fall through to default logic

        if base_tf is None:
            if (
                strategy
                and hasattr(strategy, "required_timeframes")
                and strategy.required_timeframes
            ):
                base_tf = strategy.required_timeframes[0]
            else:
                base_tf = "1m"

        # V3.8.1: Put base_timeframe back into params so optimizer.record() can use it
        # This is needed when timeframe exploration is enabled
        params["base_timeframe"] = base_tf

        # Build the list of required timeframes
        # For MTF strategies with HTF filters, we need base_tf + any additional higher timeframes
        if strategy and hasattr(strategy, "required_timeframes"):
            # If strategy declares specific timeframes, respect them but swap the base
            strategy_tfs = strategy.required_timeframes
            if len(strategy_tfs) > 1:
                # Multi-TF strategy - keep the higher timeframes, swap the base
                higher_tfs = [tf for tf in strategy_tfs if tf != strategy_tfs[0]]
                timeframes = [base_tf] + higher_tfs
            else:
                timeframes = [base_tf]
        else:
            timeframes = [base_tf]

        # Store timeframes for result tracking
        result_timeframes = timeframes.copy()

        # 1. Load Data (multi-timeframe if needed)
        if len(timeframes) > 1 or base_tf != "1m":
            # Multi-timeframe load - always need 1m for proper backtesting
            all_tfs_needed = list(set(timeframes + ["1m"]))
            data = self.data_loader.get_multi_timeframe_data(
                instrument["symbol"], all_tfs_needed
            )
            # Use base_tf for signal generation, 1m for backtesting
            df = data.get("1m", pd.DataFrame())
        else:
            # Single 1m timeframe (backward compatible)
            df = self.data_loader.get_data(instrument["symbol"])
            data = df  # Pass DataFrame directly for single-timeframe strategies

        # Capture the complete source manifest before slicing the WFV holdout.
        # The manifest describes all available bytes; the evaluated bounds below
        # describe the exact train frame consumed by this trial.
        full_df = df
        dataset_manifest = self.data_loader.get_dataset_provenance(
            instrument["symbol"], frame=full_df, timeframes=timeframes,
        )

        # C2/#828: Exclude the WFV holdout from the optimizer's objective. When a
        # boundary is supplied, keep only bars strictly BEFORE it (train window) so
        # optimizer.record() + winner metrics never see the OOS slice that WFV
        # scores. Timestamp-keyed (shared with walk_forward_validate) so the split
        # is identical across timeframes. No-op when holdout_boundary is None.
        if holdout_boundary is not None and not df.empty:
            df = df[df.index < holdout_boundary]
            if isinstance(data, dict):
                data = {
                    tf: (frame[frame.index < holdout_boundary]
                         if hasattr(frame, "index") else frame)
                    for tf, frame in data.items()
                }
            else:
                data = df

        if df.empty:
            log.warning("no_data_for_backtest", symbol=instrument["symbol"])
            # Blacklist this instrument for 1 hour
            self.missing_data_blacklist[instrument["id"]] = datetime.now() + timedelta(
                hours=1
            )
            log.info(
                "instrument_blacklisted", symbol=instrument["symbol"], duration="1h"
            )
            provenance = self._build_run_provenance(
                st_id, instrument["id"], params, regime_id, dataset_manifest, df,
                holdout_boundary,
            )
            return {
                "provenance": provenance,
                "dataset_manifest": dataset_manifest,
                "dataset_hash": provenance.get("dataset_hash"),
                "random_seed": provenance.get("seed"),
            }

        provenance = self._build_run_provenance(
            st_id, instrument["id"], params, regime_id, dataset_manifest, df,
            holdout_boundary,
        )

        # 2. Initialize Backtester (if not cached)
        # Get instrument config from ApexPhaseSimulator (authoritative source)
        sym = instrument["symbol"]
        base_symbol = sym.split(".")[0]  # Handle symbols like "ES.v.0" -> "ES"

        # Get config from ApexPhaseSimulator's INSTRUMENT_CONFIG
        apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base_symbol, {})

        # V3.15: Resolve per-strategy slippage eta from tier.
        from src.config import SLIPPAGE_TIERS

        _tier = (
            getattr(strategy, "slippage_tier", "standard")
            if strategy
            else "standard"
        )
        _eta = SLIPPAGE_TIERS.get(_tier, SLIPPAGE_TIERS["standard"])
        if not apex_cfg:
            # #1900: an unknown symbol is not economically verified evidence.
            log.error("unknown_instrument_cost_contract", symbol=base_symbol)
            return {
                "provenance": provenance,
                "dataset_manifest": dataset_manifest,
                "dataset_hash": provenance.get("dataset_hash"),
                "random_seed": provenance.get("seed"),
                "error": "unknown_instrument_cost_contract",
            }
        # #1899 fenced producer cutover: all new discovery uses the corrected
        # round-trip cost and explicit baseline fill contracts.  Historical
        # reproduction remains available only to explicit replay tools.
        config = build_instrument_backtest_config(
            base_symbol,
            apex_cfg,
            slippage_eta=_eta,
            historical_replay=False,
            fill_profile="baseline",
        )
        log.debug(
            "instrument_config_loaded",
            symbol=base_symbol,
            tick_size=config["tick_size"],
            point_value=config["point_value"],
            slippage_eta=_eta,
            slippage_tier=_tier,
            cost_model_version=config.get("cost_model_version", "unavailable"),
        )

        bt = VectorizedBacktester(config)
        provenance["execution_contract"] = bt.execution_assumptions

        # 3. Generate Signals
        try:
            if strategy:
                # V3.7: Use strategy registry with multi-timeframe support
                signals = strategy.generate_signals(data, params)
            else:
                # Fallback: inline legacy logic for unregistered strategies
                signals = self._generate_legacy_signals(df, st_id, params)

            # Right-edge-labelled HTF bars are first knowable at their label.
            # The shared helper aligns the signal frame and selects offset=0 only
            # for that actual HTF-to-1m reindex; native-1m semantics stay offset=1.
            signals, entry_offset_bars = align_signals_to_1m(
                signals, df.index, base_timeframe=base_tf
            )

            # 4. Run Backtest
            # V3.4.3 FIX: Support both tp_ticks/sl_ticks (new) and tp/sl (legacy)
            tp = int(params.get("tp_ticks", params.get("tp", 40)))
            sl = int(params.get("sl_ticks", params.get("sl", 20)))

            trades_df = bt.run(
                df, signals, tp_ticks=tp, sl_ticks=sl,
                entry_offset_bars=entry_offset_bars,
            )

            if trades_df.empty:
                return {
                    "provenance": provenance,
                    "dataset_manifest": dataset_manifest,
                    "dataset_hash": provenance.get("dataset_hash"),
                    "random_seed": provenance.get("seed"),
                    "evaluated_start": provenance["evaluated"]["start"],
                    "evaluated_end": provenance["evaluated"]["end"],
                }

            total_profit = trades_df["Profit"].sum()
            win_rate = (trades_df["Profit"] > 0).mean()
            session_calendar_id = require_apex_account_config(
                self.settings.ralph_apex_account_size
            ).session_calendar_id
            session_metrics = calculate_session_metrics(
                trades_df,
                evaluated_bars=df,
                capital_denominator=float(self.settings.ralph_apex_account_size),
                session_calendar_id=session_calendar_id,
            )

            return {
                "net_profit": float(total_profit),
                "sharpe_ratio": float(session_metrics["sharpe"]),
                "sortino_ratio": float(session_metrics["sortino"]),
                "max_drawdown": float(session_metrics["max_drawdown"]),
                "max_drawdown_pct": float(session_metrics["max_drawdown_pct"]),
                "session_metrics": session_metrics,
                "evaluated_session_labels": session_metrics["session_dates"],
                "metric_contract": metric_contract(session_calendar_id),
                "dsr_inputs": serializable_dsr_inputs(session_metrics),
                "total_trades": int(len(trades_df)),
                "win_rate": float(win_rate),
                "avg_trade_value": float(trades_df["Profit"].mean()),
                "profit_factor": float(
                    abs(
                        trades_df[trades_df["Profit"] > 0]["Profit"].sum()
                        / trades_df[trades_df["Profit"] < 0]["Profit"].sum()
                    )
                    if not trades_df[trades_df["Profit"] < 0].empty
                    else 10.0
                ),
                "trades": trades_df,
                "equity_path_contract": bt.equity_path_contract,
                # V3.8: Timeframe tracking
                "base_timeframe": base_tf,
                "required_timeframes": result_timeframes,
                "provenance": provenance,
                "dataset_manifest": dataset_manifest,
                "dataset_hash": provenance.get("dataset_hash"),
                "random_seed": provenance.get("seed"),
            }

        except DatasetRevisionChanged:
            raise
        except Exception as e:
            log.error("backtest_failed", error=str(e), strategy=strategy_type["name"])
            return {
                "provenance": provenance,
                "dataset_manifest": dataset_manifest,
                "dataset_hash": provenance.get("dataset_hash"),
                "random_seed": provenance.get("seed"),
            }

    def _generate_legacy_signals(
        self, df: pd.DataFrame, st_id: str, params: dict
    ) -> pd.DataFrame:
        """
        Legacy inline signal generation for backward compatibility.

        Used when a strategy is not found in the registry.
        """
        signals = pd.DataFrame(index=df.index)
        signals["entry_long"] = False
        signals["entry_short"] = False

        close = df["Close"]
        high = df["High"]
        low = df["Low"]

        if "orb" in st_id or "breakout" in st_id:
            period = int(params.get("range_period", 30))
            rolling_high = high.rolling(period).max().shift(1)
            rolling_low = low.rolling(period).min().shift(1)
            signals["entry_long"] = close > rolling_high
            signals["entry_short"] = close < rolling_low

        elif "mean" in st_id or "rsi" in st_id:
            period = int(params.get("rsi_period", 14))
            upper = float(params.get("rsi_upper", 70))
            lower = float(params.get("rsi_lower", 30))
            delta = close.diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
            rs = gain / loss
            rsi = 100 - (100 / (1 + rs))
            signals["entry_long"] = rsi < lower
            signals["entry_short"] = rsi > upper

        elif "trend" in st_id or "ema" in st_id:
            fast = int(params.get("fast_period", 9))
            slow = int(params.get("slow_period", 21))
            ema_fast = close.ewm(span=fast).mean()
            ema_slow = close.ewm(span=slow).mean()
            signals["entry_long"] = (ema_fast > ema_slow) & (
                ema_fast.shift(1) <= ema_slow.shift(1)
            )
            signals["entry_short"] = (ema_fast < ema_slow) & (
                ema_fast.shift(1) >= ema_slow.shift(1)
            )

        else:
            # Momentum fallback
            mom_period = int(params.get("period", 10))
            mom = close.diff(mom_period)
            signals["entry_long"] = mom > 0
            signals["entry_short"] = mom < 0

        return signals

    def run_robust_backtest(
        self,
        strategy_type: dict,
        instrument: dict,
        params: dict,
        holdout_boundary: Optional[pd.Timestamp] = None,
        regime_id: int = 0,
        base_result: Optional[dict] = None,
    ) -> dict:
        """
        Run a robust backtest using Noise Injection (Plateau Selection).
        Tests params, params+5%, params-5% and averages the results.

        C2/#828: holdout_boundary is threaded to every run_backtest call so the
        robust (optimizer-objective) score is also computed train-only.
        """
        # 1. Base Run
        if not (base_result and isinstance(base_result, dict) and "sharpe_ratio" in base_result):
            base_result = self.run_backtest(
                strategy_type, instrument, params, holdout_boundary=holdout_boundary,
                regime_id=regime_id,
            )
        if not base_result or "sharpe_ratio" not in base_result:
            return base_result

        # 2. Jitter Runs
        try:
            schema = self.optimizer.parameter_schema
        except AttributeError:
            schema = strategy_type.get("parameter_schema", {})

        # The optimizer space contains the effective per-instrument bounds,
        # which may differ from the strategy schema.
        try:
            from skopt.space import Categorical as _SkCategorical, Real as _SkReal

            for dim in (self.optimizer.space or []):
                name = getattr(dim, "name", None)
                if name is None or isinstance(dim, _SkCategorical):
                    continue
                entry = schema.setdefault(name, {})
                entry["min"], entry["max"] = dim.low, dim.high
                if entry.get("type") != "categorical":
                    entry["type"] = "float" if isinstance(dim, _SkReal) else "int"
        except AttributeError:
            pass

        jitter_params_up, jitter_params_down, jittered_keys = self._jitter_params(
            params, schema
        )

        if not jittered_keys:
            return base_result

        variant_results = []
        variants_failed = 0
        for side, jittered_params in (("up", jitter_params_up), ("down", jitter_params_down)):
            try:
                variant = self.run_backtest(
                    strategy_type, instrument, jittered_params,
                    holdout_boundary=holdout_boundary,
                    regime_id=regime_id,
                )
                if not variant or "sharpe_ratio" not in variant:
                    raise ValueError("missing valid sharpe_ratio result")
                variant_results.append((side, variant, jittered_params))
            except Exception as exc:
                variants_failed += 1
                log.warning("robust_variant_failed", side=side, error=str(exc))

        # 3. Average Metrics
        s_base = base_result.get("sharpe_ratio", 0)
        included_results = [base_result] + [variant for _, variant, _ in variant_results]
        robust_sharpe = sum(res.get("sharpe_ratio", 0) for res in included_results) / len(included_results)

        # Also average profit to avoid "stable loser" bias
        robust_profit = sum(res.get("net_profit", 0) for res in included_results) / len(included_results)

        # V5.0: Robust V5 Score
        # Evaluate V5 on all 3 jittered results and average
        def get_v5_score(res, inst_id, score_params):
            if res and "trades" in res and not res["trades"].empty:
                try:
                    contract_size = float(score_params.get("contract_size", 1.0))
                    scaled_trades = res["trades"]
                    if contract_size != 1.0:
                        scaled_trades = scale_trades_for_contract_size(
                            scaled_trades, contract_size, inst_id,
                            base_contract_size=1.0,
                        )
                    session_calendar_id = require_apex_account_config(
                        self.settings.ralph_apex_account_size
                    ).session_calendar_id
                    v5_res = evaluate_strategy_v5(
                        scaled_trades,
                        inst_id,
                        base_contracts=contract_size,
                        account_size=self.settings.ralph_apex_account_size,
                        drawdown_type=self.settings.ralph_apex_drawdown_type,
                        evaluated_session_labels=res.get("evaluated_session_labels"),
                        session_calendar_id=session_calendar_id,
                        expected_equity_path_contract=res.get("equity_path_contract"),
                    )
                    if self.mode == "eval":
                        return score_for_eval(v5_res["eval"], v5_res["market_edge"])
                    return require_pa_economic_score(v5_res)
                except Exception as exc:
                    log.warning("robust_economic_score_unavailable", error=str(exc))
                    return None if self.mode == "pa" else 0.0
            return None if self.mode == "pa" else 0.0

        score_base = get_v5_score(base_result, instrument["id"], params)
        scores = [score_base]
        for _, variant, variant_params in variant_results:
            scores.append(get_v5_score(variant, instrument["id"], variant_params))

        robust_v5_score = (
            sum(scores) / len(scores)
            if variant_results and all(score is not None for score in scores)
            else None
        )

        # Update base result
        base_result["robustness_penalty_sharpe"] = s_base - robust_sharpe

        # Store robust scores for main loop
        base_result["robust_apex_score"] = robust_v5_score
        base_result["robust_v5_score"] = robust_v5_score
        base_result["robust"] = {
            "sharpe": robust_sharpe,
            "net_profit": robust_profit,
            "v5_score": robust_v5_score,
            "base_v5_score": score_base,
            "variants_evaluated": len(variant_results),
            "variants_failed": variants_failed,
            "jittered_params": jittered_keys,
        }
        if not variant_results:
            log.warning(
                "robust_all_variants_failed",
                variants_failed=variants_failed,
                jittered_params=jittered_keys,
            )

        return base_result

    def _jitter_params(
        self, params: dict, schema: dict
    ) -> tuple[dict, dict, list[str]]:
        """Create bounded +/-5% parameter variants for robustness testing."""
        jitter_params_up = params.copy()
        jitter_params_down = params.copy()
        jittered_keys = []

        for key, value in params.items():
            if (
                key == "contract_size"
                or value is None
                or isinstance(value, (bool, str, list, dict))
                or value == 0
                or not isinstance(value, (int, float))
            ):
                continue

            entry = (schema.get(key, {}) if isinstance(schema, dict) else {}) or {}
            if entry.get("fixed") is True or entry.get("type") == "categorical":
                continue

            lower = entry.get("min", entry.get("low"))
            upper = entry.get("max", entry.get("high"))
            is_int = isinstance(value, int) and not isinstance(value, bool)
            if is_int:
                delta = (
                    max(1, int(round(abs(value) * 0.05)))
                    if lower is not None or upper is not None
                    else max(1, int(abs(value) * 0.05))
                )
                up = value + delta
                down = value - delta
                if lower is not None:
                    down = max(down, int(lower))
                    up = max(up, int(lower))
                if upper is not None:
                    up = min(up, int(upper))
                    down = min(down, int(upper))
            else:
                up = value * 1.05
                down = value * 0.95
                if lower is not None:
                    up = max(up, lower)
                    down = max(down, lower)
                if upper is not None:
                    up = min(up, upper)
                    down = min(down, upper)

            if up == value and down == value:
                continue
            jitter_params_up[key] = up
            jitter_params_down[key] = down
            jittered_keys.append(key)

        return jitter_params_up, jitter_params_down, jittered_keys

    def _apply_robustness_discount(self, result: dict) -> None:
        """Apply the declared #1687 plateau discount to the final objective."""
        robust = result.get("robust") or {}
        base_v5 = robust.get("base_v5_score") or 0.0
        if robust.get("variants_evaluated", 0) > 0 and base_v5 > 0:
            plateau_ratio = min(
                1.0,
                max(0.0, (robust.get("v5_score") or 0.0) / base_v5),
            )
            result["optimization_score"] *= plateau_ratio
            result["robustness_discount_applied"] = plateau_ratio
            if plateau_ratio < 0.5:
                log.info(
                    "robust_point_sensitive_candidate",
                    plateau_ratio=round(plateau_ratio, 3),
                )

    @staticmethod
    def _align_signals_to_index(signals, index, base_timeframe=None, return_offset=False):
        """Align signals through the shared HTF entry-offset contract.

        ``return_offset=False`` preserves this internal helper's historical
        DataFrame return for callers/tests that only need alignment.
        """
        aligned, entry_offset_bars = align_signals_to_1m(
            signals, index, base_timeframe=base_timeframe
        )
        return (aligned, entry_offset_bars) if return_offset else aligned

    def _compute_holdout_boundary(self, symbol: str):
        """C2/#828: single source of truth for the train/holdout split boundary.

        Returns the timezone-aware Timestamp of the 1m bar at ``train_pct`` through
        the cached 1m series. ``run_backtest`` (train side) keeps bars strictly
        BEFORE this; ``walk_forward_validate`` (OOS side) scores bars AT-OR-AFTER
        it. Timestamp-keyed (not index-fraction) so the split is identical across
        timeframes and between the optimizer's objective and the WFV gate. Returns
        None when data is missing/too short so the caller fail-closes.
        """
        try:
            df1m = self.data_loader.get_data(symbol)
        except DatasetRevisionChanged:
            raise
        except Exception:
            return None
        if df1m is None or df1m.empty:
            return None
        train_pct = self.settings.ralph_wfv_train_pct
        split_idx = int(len(df1m) * train_pct)
        if split_idx <= 0 or split_idx >= len(df1m):
            return None
        return df1m.index[split_idx]

    def _record_wfv_outcome(self, is_error_reject: bool) -> None:
        """C2/#828: track the WFV fail-closed error rate and emit a loud
        systemic-break alarm when it exceeds the configured threshold.

        Every WFV error path now REJECTS (fail-closed) instead of the old silent
        ``return True``. A single ``raise`` in any signal/backtest helper fleet-wide
        would previously disable the gate invisibly; now it rejects and, if it
        happens at scale, this alarm fires (mirrors edge_validate's
        ERROR_DEFER_ALARM_FRACTION). Latches once per worker process to avoid spam.
        """
        self._wfv_total += 1
        if is_error_reject:
            self._wfv_error_rejects += 1
        if self._wfv_alarm_fired:
            return
        min_sample = self.settings.ralph_wfv_error_alarm_min_sample
        frac_threshold = self.settings.ralph_wfv_error_defer_alarm_fraction
        if self._wfv_total >= min_sample and (
            self._wfv_error_rejects / self._wfv_total
        ) > frac_threshold:
            self._wfv_alarm_fired = True
            log.error(
                "wfv_error_reject_alarm",
                error_rejects=self._wfv_error_rejects,
                total=self._wfv_total,
                fraction=round(self._wfv_error_rejects / self._wfv_total, 3),
                threshold=frac_threshold,
                message=(
                    "WFV fail-closed on ERROR/uncomputable conditions above "
                    "threshold — suspect a systemic break (loader/data/signal), "
                    "NOT benign rejections. The gate is rejecting candidates it "
                    "cannot evaluate; investigate before trusting this run."
                ),
            )

    def walk_forward_validate(
        self,
        strategy_type: dict,
        instrument: dict,
        params: dict,
    ) -> tuple[bool, dict]:
        """
        V3.15.1 / C2 #828: Walk-Forward Validation (WFV) — the only pre-winner OOS
        gate. Re-runs the backtest on the out-of-sample (OOS) holdout. Signals are
        generated on the FULL dataset (indicators need warmup), but only the OOS
        bars (AT-OR-AFTER the train/holdout boundary) are scored.

        #828 hardening:
          * FAIL-CLOSED: every error/uncomputable path now REJECTS (returns False)
            instead of the old silent ``return True``; an error-rate alarm fires if
            error-rejects exceed the configured fraction.
          * NON-1m: signals are reindexed to the 1m index and length-asserted
            before slicing, so a base_tf != 1m frame can't yield an empty/misaligned
            OOS set (which used to fail-open via the exception path or auto-reject
            via <5 trades).
          * LEAKAGE: the OOS window is defined by the SAME boundary the discovery
            loop uses to truncate the optimizer's objective (when
            ``ralph_wfv_exclude_holdout_from_selection`` is on), so the holdout is
            data the optimizer never selected on.

        Returns (passed, info); info["reason"] labels rejections.
        """
        passed, info, is_error_reject = self._walk_forward_validate_inner(
            strategy_type, instrument, params
        )
        self._record_wfv_outcome(is_error_reject)
        return passed, info

    def _refinement_wfv_gate(
        self,
        strategy_type: dict,
        instrument: dict,
        best_params: Optional[dict],
    ) -> tuple[bool, dict]:
        """C2 follow-up (#848): OOS gate for refined params before promotion.

        The refinement loop re-optimizes params over a dense grid; its scoring
        backtests are truncated to the training window (holdout_boundary), exactly
        like the discovery loop. This gate mirrors the discovery loop's winner gate
        (walk_forward_validate before save_winner): the refined BEST params must
        pass WFV — scored on the holdout the refinement backtests were truncated
        away from — or refinement must NOT promote ``status='validated'`` / write
        ``refined_run_id``. Before #848 refinement could not fail WFV, re-opening
        the #828 leakage class on the secondary (refinement) path.

        Returns (promote, info):
          * no valid refined result   -> (False, {"reason": "no_refined_result"})
          * WFV disabled              -> (True,  {"reason": "wfv_disabled"})  (legacy)
          * WFV enabled + best_params -> walk_forward_validate(best_params) verdict

        The no-refined-result check comes FIRST so "nothing was refined -> never
        mint 'validated'" holds unconditionally, even when WFV is disabled (strict
        fail-closed symmetry — there is nothing to promote regardless of the gate).
        """
        if best_params is None:
            # No grid point produced a valid backtest — nothing to OOS-validate, so
            # there is nothing to promote. Fail-closed (do not mint 'validated').
            return False, {"reason": "no_refined_result"}
        if not self.settings.ralph_wfv_enabled:
            return True, {"reason": "wfv_disabled"}
        return self.walk_forward_validate(strategy_type, instrument, best_params)

    def _walk_forward_validate_inner(
        self,
        strategy_type: dict,
        instrument: dict,
        params: dict,
    ) -> tuple[bool, dict, bool]:
        """Core WFV logic. Returns (passed, info, is_error_reject).

        is_error_reject flags rejections stemming from an ERROR/uncomputable
        condition (feeds the systemic-break alarm) vs a benign verdict-based
        rejection. EVERY return is fail-closed on failure — no ``return True`` on
        an uncomputable criterion.
        """
        train_pct = self.settings.ralph_wfv_train_pct
        min_pf = self.settings.ralph_wfv_oos_min_pf

        st_id = strategy_type.get("id") or strategy_type.get("name", "").lower()
        try:
            strategy = get_strategy(st_id)
        except ValueError:
            # No registered strategy — cannot validate → FAIL-CLOSED (#828).
            return False, {"reason": "unregistered_strategy"}, True

        # Use the same timeframe logic as run_backtest
        VALID_TIMEFRAMES = {"1m", "2m", "5m", "10m", "15m", "30m", "60m"}
        # Don't pop base_timeframe — we need params intact for the caller
        base_tf = params.get("base_timeframe", "1m")
        if not isinstance(base_tf, str) or base_tf not in VALID_TIMEFRAMES:
            base_tf = "1m"

        # Build timeframe list
        if hasattr(strategy, "required_timeframes") and strategy.required_timeframes:
            strategy_tfs = strategy.required_timeframes
            if len(strategy_tfs) > 1:
                higher_tfs = [tf for tf in strategy_tfs if tf != strategy_tfs[0]]
                timeframes = [base_tf] + higher_tfs
            else:
                timeframes = [base_tf]
        else:
            timeframes = [base_tf]

        # Load FULL data (uses cached data — near instant). WFV keeps the full
        # window for signal warmup, then scores only the holdout slice.
        try:
            if len(timeframes) > 1 or base_tf != "1m":
                all_tfs_needed = list(set(timeframes + ["1m"]))
                data = self.data_loader.get_multi_timeframe_data(
                    instrument["symbol"], all_tfs_needed
                )
                df = data.get("1m", pd.DataFrame())
            else:
                df = self.data_loader.get_data(instrument["symbol"])
                data = df
        except Exception as e:
            log.warning("wfv_data_load_error", error=str(e))
            return False, {"reason": "data_load_error"}, True

        if df is None or df.empty:
            # No data to validate on → FAIL-CLOSED (#828).
            return False, {"reason": "no_data"}, True

        # Boundary = single source of truth shared with the optimizer-objective
        # truncation in run_backtest. Bars AT-OR-AFTER it are the true OOS holdout.
        boundary = self._compute_holdout_boundary(instrument["symbol"])
        if boundary is None:
            # Data too short to define a split — reject (fail-closed) but classify
            # as BENIGN (is_error_reject=False), consistent with the sub-100-bar
            # branch below. A genuine loader failure is already alarmed by the
            # data_load_error path above; this branch is dominated by short-history
            # symbols, so counting it toward the error-rate alarm would cry wolf.
            return False, {"reason": "insufficient_data", "total_bars": len(df)}, False

        # Sanity on split sizes (need warmup in-sample AND enough OOS bars).
        oos_mask = df.index >= boundary
        n_oos = int(oos_mask.sum())
        n_train = int(len(df) - n_oos)
        if n_train < 100 or n_oos < 100:
            return (
                False,
                {"reason": "insufficient_data", "total_bars": len(df),
                 "train_bars": n_train, "oos_bars": n_oos},
                False,
            )

        # Generate signals on FULL data (indicators need warmup from IS period).
        try:
            oos_params = params.copy()
            signals = strategy.generate_signals(data, oos_params)
        except Exception as e:
            log.warning("wfv_signal_error", error=str(e))
            return False, {"reason": "signal_error"}, True

        # C2/#828: reindex signals to the 1m index BEFORE slicing (the reindex
        # present in run_backtest but missing here). Assert alignment so a non-1m
        # frame can't silently produce an empty/misaligned OOS set. Guard the
        # reindex itself (a duplicate-label index raises) so we fail-closed with a
        # reject rather than crashing the worker.
        try:
            signals, entry_offset_bars = self._align_signals_to_index(
                signals, df.index, base_timeframe=base_tf, return_offset=True
            )
        except Exception as e:
            log.warning("wfv_signal_reindex_error", error=str(e), base_tf=base_tf)
            return False, {"reason": "signal_alignment_error"}, True
        if len(signals) != len(df):
            log.warning(
                "wfv_signal_alignment_error",
                signal_len=len(signals), df_len=len(df), base_tf=base_tf,
            )
            return False, {"reason": "signal_alignment_error"}, True

        # Slice to OOS via the boolean mask (guarantees df/signals stay aligned).
        oos_df = df[oos_mask]
        oos_signals = signals[oos_mask]
        if len(oos_df) != len(oos_signals) or oos_df.empty:
            log.warning(
                "wfv_oos_slice_error",
                oos_df_len=len(oos_df), oos_signal_len=len(oos_signals),
            )
            return False, {"reason": "oos_slice_error"}, True

        # Get instrument config for backtester
        sym = instrument["symbol"]
        base_symbol = sym.split(".")[0]
        apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base_symbol, {})

        from src.config import SLIPPAGE_TIERS

        _tier = getattr(strategy, "slippage_tier", "standard")
        _eta = SLIPPAGE_TIERS.get(_tier, SLIPPAGE_TIERS["standard"])

        if not apex_cfg:
            return False, {"reason": "unknown_instrument_cost_contract"}, True
        config = build_instrument_backtest_config(
            base_symbol,
            apex_cfg,
            slippage_eta=_eta,
            historical_replay=False,
            fill_profile="baseline",
        )

        bt = VectorizedBacktester(config)
        execution_contract = {}
        tp = int(params.get("tp_ticks", params.get("tp", 40)))
        sl = int(params.get("sl_ticks", params.get("sl", 20)))

        try:
            execution_contract = {
                "backtest_execution_contract": bt.execution_assumptions
            }
            trades_df = bt.run(
                oos_df, oos_signals, tp_ticks=tp, sl_ticks=sl,
                entry_offset_bars=entry_offset_bars,
            )
        except Exception as e:
            log.warning("wfv_backtest_error", error=str(e))
            # Cannot compute OOS result → FAIL-CLOSED (#828).
            return False, {"reason": "backtest_error", **execution_contract}, True

        if trades_df is None or trades_df.empty or len(trades_df) < 5:
            # Too few OOS trades to judge — reject (benign, not an error).
            return (
                False,
                {"reason": "too_few_oos_trades",
                 "oos_trades": 0 if trades_df is None or trades_df.empty else len(trades_df),
                 "oos_bars": len(oos_df),
                 **execution_contract},
                False,
            )

        # Calculate OOS profit factor
        winners = trades_df[trades_df["Profit"] > 0]["Profit"].sum()
        losers = abs(trades_df[trades_df["Profit"] < 0]["Profit"].sum())
        oos_pf = winners / losers if losers > 0 else 10.0
        oos_profit = trades_df["Profit"].sum()

        info = {
            "oos_profit_factor": round(oos_pf, 3),
            "oos_profit": round(float(oos_profit), 2),
            "oos_trades": len(trades_df),
            "oos_bars": len(oos_df),
            "oos_win_rate": round(float((trades_df["Profit"] > 0).mean()), 3),
            "train_pct": train_pct,
            "min_pf": min_pf,
            "holdout_excluded": bool(
                self.settings.ralph_wfv_exclude_holdout_from_selection
            ),
            **execution_contract,
        }

        passed = bool(oos_pf >= min_pf and oos_profit > 0)
        return passed, info, False

    def save_run(
        self,
        strategy_type: dict,
        instrument: dict,
        params: dict,
        regime_id: int,
        result: dict,
        passed: bool,
        failure_reason: Optional[str],
        execution_time_ms: float,
        is_refinement: bool = False,
        refinement_parent_id: Optional[str] = None,
    ) -> str:
        """Save a run to the database and trades to Parquet (Data Lake)."""
        param_hash = hash_params(strategy_type["id"], instrument["id"], params)

        # Convert numpy types to Python types for JSON serialization
        clean_params = convert_numpy_types(params)

        # Convert trades DataFrame to list of dicts for the durable artifact.
        # Full series no longer go into raw_results JSONB (#1704).
        trades_for_db = None
        encoded_trades = None
        if "trades" in result:
            trades_df = result.get("trades")
            if (
                trades_df is not None
                and hasattr(trades_df, "to_dict")
                and len(trades_df) > 0
            ):
                trades_for_db = convert_numpy_types(trades_df.to_dict(orient="records"))
                encoded_trades = encode_trades(trades_for_db)

        # Remove trades DataFrame from result before serialization (stored separately)
        result_for_db = {k: v for k, v in result.items() if k != "trades"}
        clean_result = convert_numpy_types(result_for_db)

        if encoded_trades is not None:
            clean_result["trade_artifact"] = encoded_trades.pointer()
            clean_result.pop("trades", None)

        # Extract Apex metrics if available
        apex_data = clean_result.get("apex")

        run_provenance = clean_result.get("provenance")
        if not run_provenance:
            # Legacy callers/tests may call save_run directly.  Still persist a
            # usable identity (an unavailable source is explicit, not guessed).
            loader = getattr(self, "data_loader", None)
            if clean_result.get("dataset_manifest"):
                manifest = clean_result["dataset_manifest"]
            elif loader is not None:
                manifest = loader.get_dataset_provenance(instrument["symbol"])
            else:
                manifest = {
                    "schema_version": "research-provenance/v1",
                    "source_contract_policy": SOURCE_CONTRACT_POLICY,
                    "symbol": instrument.get("symbol", instrument.get("id", "unknown")),
                    "source_kind": "unavailable",
                    "files": [],
                    "dataset_hash": "0" * 64,
                }
            run_provenance = self._build_run_provenance(
                strategy_type["id"], instrument["id"], clean_params, regime_id,
                manifest, pd.DataFrame(), None,
            )
        versions = run_provenance.get("versions", {})
        evaluated = run_provenance.get("evaluated", {})
        train = run_provenance.get("train", {})
        holdout = run_provenance.get("holdout", {})
        dataset_manifest = run_provenance.get("dataset") or clean_result.get("dataset_manifest")
        evaluated_start = timestamp_or_none(evaluated.get("start"))
        evaluated_end = timestamp_or_none(evaluated.get("end"))
        train_start = timestamp_or_none(train.get("start"))
        train_end = timestamp_or_none(train.get("end"))
        holdout_boundary = timestamp_or_none(holdout.get("boundary"))
        holdout_end = timestamp_or_none(holdout.get("end"))
        legacy_start = evaluated_start.date() if evaluated_start else date.today() - timedelta(days=365)
        legacy_end = evaluated_end.date() if evaluated_end else date.today()

        with get_db() as db:
            run = Run(
                strategy_type_id=strategy_type["id"],
                instrument_id=instrument["id"],
                parameters=clean_params,
                parameter_hash=param_hash,
                regime_id=regime_id,
                backtest_start=legacy_start,
                backtest_end=legacy_end,
                net_profit=float(clean_result.get("net_profit"))
                if clean_result.get("net_profit") is not None
                else None,
                sharpe_ratio=float(clean_result.get("sharpe_ratio"))
                if clean_result.get("sharpe_ratio") is not None
                else None,
                sortino_ratio=float(clean_result.get("sortino_ratio"))
                if clean_result.get("sortino_ratio") is not None
                else None,
                max_drawdown=float(clean_result.get("max_drawdown"))
                if clean_result.get("max_drawdown") is not None
                else None,
                max_drawdown_pct=float(clean_result.get("max_drawdown_pct"))
                if clean_result.get("max_drawdown_pct") is not None
                else None,
                total_trades=int(clean_result.get("total_trades"))
                if clean_result.get("total_trades") is not None
                else None,
                win_rate=float(clean_result.get("win_rate"))
                if clean_result.get("win_rate") is not None
                else None,
                avg_trade_value=float(clean_result.get("avg_trade_value"))
                if clean_result.get("avg_trade_value") is not None
                else None,
                profit_factor=float(clean_result.get("profit_factor"))
                if clean_result.get("profit_factor") is not None
                else None,
                # Apex metrics
                apex_phase1_pr90=float(apex_data["phase1"]["pr90"])
                if apex_data
                else None,
                apex_phase1_contracts=float(apex_data["phase1"]["contracts"])
                if apex_data
                else None,
                apex_phase1_avg_days=float(apex_data["phase1"]["avg_days"])
                if apex_data
                else None,
                apex_phase2_pr90=float(apex_data["phase2"]["pr90"])
                if apex_data
                else None,
                apex_phase2_contracts=float(apex_data["phase2"]["contracts"])
                if apex_data
                else None,
                apex_phase2_avg_days=float(apex_data["phase2"]["avg_days"])
                if apex_data
                else None,
                apex_phase3_pr365=float(apex_data["phase3"]["pr365"])
                if apex_data
                else None,
                apex_phase3_contracts=float(apex_data["phase3"]["contracts"])
                if apex_data
                else None,
                apex_phase3_avg_days=float(apex_data["phase3"]["avg_days"])
                if apex_data
                else None,
                apex_best_phase=int(apex_data["best_phase"]) if apex_data else None,
                apex_best_pr=float(apex_data["best_pr"]) if apex_data else None,
                apex_potential_score=float(clean_result.get("apex_potential_score"))
                if clean_result.get("apex_potential_score") is not None
                else None,
                # V3.4: Per-phase scores
                phase1_score=float(clean_result.get("phase1_score"))
                if clean_result.get("phase1_score") is not None
                else None,
                phase2_score=float(clean_result.get("phase2_score"))
                if clean_result.get("phase2_score") is not None
                else None,
                phase3_score=float(clean_result.get("phase3_score"))
                if clean_result.get("phase3_score") is not None
                else None,
                optimization_score=float(clean_result.get("optimization_score"))
                if clean_result.get("optimization_score") is not None
                else None,
                dsr_confidence=float(clean_result.get("dsr_confidence"))
                if clean_result.get("dsr_confidence") is not None
                else None,
                metric_version=(clean_result.get("metric_contract") or {}).get("metric_version")
                or versions.get("metric_version"),
                phase_weights=clean_result.get("phase_weights"),
                passed_filter=passed,
                failure_reason=failure_reason,
                execution_time_ms=execution_time_ms,
                raw_results=clean_result,
                # V3.4.1: Refinement tracking
                is_refinement=is_refinement,
                refinement_parent_id=refinement_parent_id,
                # V3.5: Tradeable days tracking
                tradeable_days_in_backtest=int(
                    clean_result.get("tradeable_days_in_backtest")
                )
                if clean_result.get("tradeable_days_in_backtest") is not None
                else None,
                trades_per_tradeable_day=float(
                    clean_result.get("trades_per_tradeable_day")
                )
                if clean_result.get("trades_per_tradeable_day") is not None
                else None,
                # V3.8: Timeframe tracking
                base_timeframe=clean_result.get("base_timeframe", "1m"),
                required_timeframes=clean_result.get("required_timeframes", ["1m"]),
                # V3.14: Contract size tracking
                contract_size=float(clean_params.get("contract_size", 1.0)),
                # V5.1: Dual-mode tracking
                # Refinement workers claim both modes while the worker process
                # itself remains an Eval engine.  Persist the mode bound to the
                # result provenance, never the process default.
                optimization_mode=run_provenance.get("mode", self.mode),
                engine_version=engine_version(),
                # #1686: typed provenance columns plus the immutable document.
                evaluated_start=evaluated_start,
                evaluated_end=evaluated_end,
                train_start=train_start,
                train_end=train_end,
                holdout_boundary=holdout_boundary,
                holdout_end=holdout_end,
                dataset_hash=run_provenance.get("dataset_hash"),
                dataset_manifest=dataset_manifest,
                source_contract_policy=run_provenance.get(
                    "source_contract_policy", SOURCE_CONTRACT_POLICY
                ),
                code_revision=versions.get("code_revision", getattr(self, "code_revision", "unknown")),
                fill_model_version=versions.get("fill_model_version", FILL_MODEL_VERSION),
                calendar_version=versions.get("calendar_version", CALENDAR_VERSION),
                rule_version=versions.get("rule_version", RESEARCH_RULE_VERSION),
                random_seed=run_provenance.get("seed"),
                objective_identity=run_provenance.get("objective_identity"),
                trial_identity=run_provenance.get("trial_identity"),
                provenance=run_provenance,
            )
            db.add(run)
            db.flush()  # Get run ID

            # Durable artifact must land in the same transaction as the run.
            # Failure here rolls back so we never persist an apparently complete
            # run whose trade series was not published (#1704).
            if encoded_trades is not None:
                publish_artifact(db, run.id, encoded_trades, source="save_run")

            db.commit()
            persisted_run_id = str(run.id)

        # Host-local parquet is a cache only — never the source of truth,
        # and it must not hold the DB connection (#1704).
        if encoded_trades is not None:
            try:
                _write_local_trade_cache(persisted_run_id, result.get("trades"))
            except Exception as e:
                log.error("trades_cache_failed", error=str(e), run_id=persisted_run_id)

        # V3.15 P6: Increment in-memory pair trial cache
        pair_key = (strategy_type["id"], instrument["id"])
        self._pair_trial_cache[pair_key] = (
            self._pair_trial_cache.get(pair_key, 0) + 1
        )

        # V4.0.2: Increment per-instrument trial cache
        self._instrument_trial_cache[instrument["id"]] = (
            self._instrument_trial_cache.get(instrument["id"], 0) + 1
        )

        return persisted_run_id

    def check_duplicate_winner(
        self,
        strategy_type_id: str,
        instrument_id: str,
        net_profit: float,
        sharpe: float,
    ) -> bool:
        """
        Check if a winner with identical metrics already exists.
        Avoids cluttering the leaderboard with 50 clones of the same strategy.
        """
        with get_db() as db:
            # Check for same strategy type, instrument, and very similar profit/sharpe
            # Floating point tolerance
            tolerance = 0.001

            exists = (
                db.query(Winner)
                .filter(
                    Winner.strategy_type_id == strategy_type_id,
                    Winner.instrument_id == instrument_id,
                    Winner.net_profit >= net_profit * (1 - tolerance),
                    Winner.net_profit <= net_profit * (1 + tolerance),
                    Winner.sharpe_ratio >= sharpe * (1 - tolerance),
                    Winner.sharpe_ratio <= sharpe * (1 + tolerance),
                )
                .first()
            )

            return exists is not None

    def save_winner(
        self,
        run_id: str,
        strategy_type: dict,
        instrument: dict,
        params: dict,
        result: dict,
        n_trials: int,
        cell_trials: int = 0,
    ) -> bool:
        """Save a winner to the database.

        Returns True if the winner was persisted, False if it was rejected
        (duplicate, sub-floor SL, or the issue-#833 DSR multiplicity gate) so
        the caller does not miscount a rejected candidate as a WINNER_FOUND.

        Args:
            n_trials: GLOBAL trial counter at discovery. Persisted verbatim to
                winners.trials_at_discovery (the bench forward-score denominator
                in refresh_bench.ts) and used for the stored deflated_sharpe —
                its scope/semantics are intentionally UNCHANGED by #833.
            cell_trials: per-search-cell (strategy × instrument × regime) trial
                count. Used ONLY for the #833 DSR rejection gate, never stored,
                so the bench denominator is untouched when the gate is off.
        """

        # Deduplication check
        if self.check_duplicate_winner(
            strategy_type["id"],
            instrument["id"],
            float(result["net_profit"]),
            float(result["sharpe_ratio"]),
        ):
            log.info(
                "duplicate_winner_skipped",
                strategy=strategy_type["id"],
                instrument=instrument["id"],
            )
            return False

        dsr_inputs = dsr_inputs_from_session_metrics(result.get("session_metrics", {}))
        if not dsr_inputs.eligible:
            log.info(
                "winner_rejected_ineligible_dsr_sample",
                strategy=strategy_type["id"],
                instrument=instrument["id"],
                metric_version=(result.get("metric_contract") or {}).get("metric_version"),
            )
            return False
        dsr_observed_sharpe = dsr_inputs.observed_sharpe
        dsr_result = deflated_sharpe_ratio(
            observed_sharpe=dsr_observed_sharpe,
            n_trials=n_trials,
            skewness=dsr_inputs.skewness,
            kurtosis=dsr_inputs.kurtosis,
            n_observations=dsr_inputs.n_observations,
        )
        if not dsr_result.eligible:
            log.info(
                "winner_rejected_invalid_dsr_inputs",
                strategy=strategy_type["id"],
                instrument=instrument["id"],
            )
            return False

        # Issue #833 (H7): real multiplicity REJECTION gate, staged behind a
        # flag (default OFF). The old DSR was decorative — a 0.3-floored
        # confidence multiplier on a score the winner gates never read, computed
        # against the saturated GLOBAL counter (never rejected anything). The
        # gate instead deflates the Sharpe by the expected max under the null
        # over the candidate's OWN search cell (cell_trials): an overfit arm
        # drilled thousands of times faces a large hurdle (deflated Sharpe goes
        # negative → rejected), while a genuine edge found in few cell trials
        # keeps a positive deflated Sharpe. Only the reject/accept decision is
        # cell-scoped; nothing cell-scoped is persisted.
        gate_dsr = dsr_gate_verdict(
            self.settings.ralph_dsr_gate_enabled,
            dsr_observed_sharpe,
            cell_trials,
            skewness=dsr_inputs.skewness,
            kurtosis=dsr_inputs.kurtosis,
            n_observations=dsr_inputs.n_observations,
            eligible=dsr_inputs.eligible,
        )
        if gate_dsr is not None:
            log.info(
                "winner_rejected_dsr",
                strategy=strategy_type["id"],
                instrument=instrument["id"],
                observed_sharpe_per_session=round(dsr_observed_sharpe, 6),
                cell_deflated_sharpe=round(float(gate_dsr.deflated_sharpe), 3),
                cell_minimum_required=round(float(gate_dsr.minimum_required), 3),
                cell_trials=int(cell_trials),
                global_trials=int(n_trials),
                is_significant=bool(gate_dsr.is_significant),
                mode=self.mode,
            )
            return False

        # Convert numpy types
        clean_params = convert_numpy_types(params)

        # Extract Apex metrics
        apex_data = result.get("apex")
        apex_best_phase = result.get("apex_best_phase")
        apex_best_pr = result.get("apex_best_pr")

        # Get phase-specific metrics
        # V5.1: apex_best_phase may be account_size (50000) not a phase number
        if apex_data and apex_best_phase and apex_best_phase in (1, 2, 3):
            phase_key = f"phase{apex_best_phase}"
            apex_contracts = apex_data.get(phase_key, {}).get("contracts")
            apex_avg_days = apex_data.get(phase_key, {}).get("avg_days")
        else:
            apex_contracts = result.get("v5", {}).get("eval", {}).get("avg_days_to_pass") if result.get("v5") else None
            apex_avg_days = apex_contracts  # Use eval avg days as best metric

        # Mint winner_id upfront so the hero_name carries its deterministic suffix (issue #348).
        winner_id = uuid.uuid4()
        hero_name = generate_name(
            strategy_type["id"], instrument["symbol"], clean_params, winner_id
        )

        # Issue #314 / #657: Discovery-side SL checks.
        # Both run BEFORE the get_db() block to avoid nested sessions
        # (each check opens its own session).
        # Strategies without sl_ticks (e.g. ATR-based stops) get None/None
        # and are not affected.
        settings = get_settings()
        base_timeframe_for_realism = result.get("base_timeframe", "1m")
        raw_sl_ticks = clean_params.get("sl_ticks")
        if raw_sl_ticks is not None:
            # Issue #657 Component 2: hard-block sub-floor stops at discovery time.
            # Reuses instrument_sl_floor view (Component 1) — shared floor derivation.
            # Unknown floor (no view row) → fail-CLOSED (block), per Component 1 contract.
            # Transient DB error → fail-open (allow); programming errors propagate.
            is_sub_floor, floor_min = check_sl_floor(instrument["id"], int(raw_sl_ticks))
            if is_sub_floor:
                log.info(
                    "discovery_sl_floor_blocked",
                    instrument_id=instrument["id"],
                    sl_ticks=int(raw_sl_ticks),
                    min_sl_ticks=floor_min,
                    strategy_type=strategy_type["id"],
                )
                return False

            try:
                realism_score, realism_penalty = compute_bar_range_realism_score(
                    instrument_id=instrument["id"],
                    base_timeframe=base_timeframe_for_realism,
                    sl_ticks=int(raw_sl_ticks),
                    lookback_days=180,
                    k=float(settings.ralph_realism_threshold),
                )
            except Exception as exc:
                # Loud-on-failure: log but do not block winner promotion.
                log.exception(
                    "realism_score_compute_failed",
                    instrument_id=instrument["id"],
                    base_timeframe=base_timeframe_for_realism,
                    sl_ticks=raw_sl_ticks,
                    error_class=exc.__class__.__name__,
                )
                realism_score, realism_penalty = None, f"error:{exc.__class__.__name__}"
        else:
            realism_score, realism_penalty = None, None

        # Derate apex_potential_score on penalty (NEW discovery only — backfill
        # does NOT mutate apex_potential_score per ISC-11/23).
        raw_apex_potential_score = float(result.get("apex_potential_score", 0))
        if realism_penalty == "tight_sl_vs_bar_range":
            derated_apex_potential_score = raw_apex_potential_score * 0.5
            log.info(
                "winner_apex_score_derated_for_realism",
                instrument_id=instrument["id"],
                sl_ticks=raw_sl_ticks,
                realism_score=realism_score,
                raw_apex_potential_score=raw_apex_potential_score,
                derated_apex_potential_score=derated_apex_potential_score,
                threshold=float(settings.ralph_realism_threshold),
            )
        else:
            derated_apex_potential_score = raw_apex_potential_score

        with get_db() as db:
            winner = Winner(
                id=winner_id,
                run_id=run_id,
                name=hero_name,
                strategy_type_id=strategy_type["id"],
                instrument_id=instrument["id"],
                parameters=clean_params,
                net_profit=float(result["net_profit"]),
                sharpe_ratio=float(result["sharpe_ratio"]),
                deflated_sharpe=float(dsr_result.deflated_sharpe),
                metric_version=(result.get("metric_contract") or {}).get("metric_version"),
                trials_at_discovery=int(n_trials),
                # Apex metrics
                apex_phase=int(apex_best_phase) if apex_best_phase else None,
                apex_pass_rate=float(apex_best_pr) if apex_best_pr else None,
                apex_contracts=float(apex_contracts) if apex_contracts else None,
                apex_avg_days=float(apex_avg_days) if apex_avg_days else None,
                apex_potential_score=derated_apex_potential_score,
                # Issue #314: discovery-side SL realism
                bar_range_realism_score=realism_score,
                discovery_realism_penalty=realism_penalty,
                # V3.5.1: Winner qualification metrics
                profit_factor=float(result.get("profit_factor", 0)),
                trades_per_tradeable_day=float(
                    result.get("trades_per_tradeable_day", 0)
                ),
                # V3.8: Timeframe tracking
                base_timeframe=result.get("base_timeframe", "1m"),
                required_timeframes=result.get("required_timeframes", ["1m"]),
                # V3.14: Contract size tracking
                contract_size=float(clean_params.get("contract_size", 1.0)),
                # V5.1: Dual-mode winner classification
                winner_mode=self.mode,
            )
            db.add(winner)
            db.commit()

            # V5.0: Tag with rule_version if column exists
            try:
                db.execute(
                    __import__("sqlalchemy").text(
                        "UPDATE winners SET rule_version = 'v4.0' WHERE id = :wid"
                    ),
                    {"wid": str(winner.id)},
                )
                db.commit()
            except Exception:
                pass  # Column may not exist yet (pre-Phase 0 migration)

            # V4.1.10: Seed fresh_score_at with created_at so this newly discovered
            # winner counts as "validated" for the leaderboard Updated column.
            # The engine just backtested it against the current parquet cache, so it
            # IS fresh by construction. The bulk_refresh script will only reprocess
            # winners where fresh_score_at < NOW() - INTERVAL '1 day'.
            try:
                db.execute(
                    __import__("sqlalchemy").text(
                        "UPDATE winners SET fresh_score_at = created_at WHERE id = :wid"
                    ),
                    {"wid": str(winner.id)},
                )
                db.commit()
            except Exception:
                pass  # fresh_score_at may not exist yet (pre-V4.1.9 schema)

            # #869: Seed discovery_data_end with created_at — the OOS boundary that
            # edge_validate re-scores strictly AFTER. This winner was just backtested
            # against the current parquet cache (same fresh-by-construction logic as
            # fresh_score_at above), so created_at is the conservative discovery-data
            # end: it slightly OVERSHOOTS the true last bar → a smaller, fail-safe OOS
            # window that never leaks in-sample data into OOS. Mirrors the 2026-06-06
            # backfill migration's created_at fallback. WITHOUT this, every new winner
            # gets NULL discovery_data_end and can NEVER edge-validate — the winner
            # just piles up in the 'discovered' backlog as a permanent
            # "NULL discovery_data_end" fail-safe defer (issue #869). The column is in
            # the schema (added 2026-06-06), so a failure here is a real error, not a
            # benign pre-schema case — log it at WARNING (surfaced in the engine
            # journal) rather than silently swallow, or a regression to NULL
            # boundaries recurs invisibly. Not failing the winner-save is intentional:
            # a lost boundary is recoverable via the idempotent backfill, a lost
            # winner is not.
            try:
                db.execute(
                    __import__("sqlalchemy").text(
                        "UPDATE winners SET discovery_data_end = created_at "
                        "WHERE id = :wid AND discovery_data_end IS NULL"
                    ),
                    {"wid": str(winner.id)},
                )
                db.commit()
            except Exception as e:
                log.warning(
                    "discovery_data_end_seed_failed",
                    winner_id=str(winner.id),
                    error=str(e),
                )

            log.info(
                "winner_saved",
                strategy=strategy_type["id"],
                instrument=instrument["id"],
                sharpe=result["sharpe_ratio"],
                deflated_sharpe=dsr_result.deflated_sharpe,
                apex_phase=apex_best_phase,
                apex_pr=apex_best_pr,
                profit_factor=result.get("profit_factor"),
                tpd=result.get("trades_per_tradeable_day"),
                apex_score=result.get("apex_potential_score"),
                v5_score=result.get("optimization_score"),
                contract_size=clean_params.get("contract_size", 1.0),
                rule_version="v4.0",
            )

        return True

    def update_bandit_in_db(
        self, strategy_type_id: str, instrument_id: str, regime_id: int, success: bool
    ):
        """Atomically update one mode-scoped bandit cell.

        The unique cell constraint plus a dialect-native upsert is required here:
        a read followed by an ORM write loses concurrent increments, and a
        first-insert race otherwise creates duplicate cells.

        The retry path exists for constraint-rejection races only.  Ambiguous
        post-commit outcomes fail loud and can never double-count because
        get_db() rolls back any non-committed work.
        """
        table = BanditWeight.__table__
        for attempt in range(1, 4):
            try:
                with get_db() as db:
                    insert = (
                        pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
                    )
                    stmt = insert(table).values(
                        strategy_type_id=strategy_type_id,
                        instrument_id=instrument_id,
                        regime_id=regime_id,
                        mode=self.mode,
                        alpha=2.0 if success else 1.0,
                        beta=1.0 if success else 2.0,
                        total_trials=1,
                        total_wins=1 if success else 0,
                        last_updated=datetime.now(),
                    )
                    db.execute(
                        stmt.on_conflict_do_update(
                            index_elements=[
                                table.c.strategy_type_id,
                                table.c.instrument_id,
                                table.c.regime_id,
                                table.c.mode,
                            ],
                            set_={
                                "alpha": table.c.alpha + (1.0 if success else 0.0),
                                "beta": table.c.beta + (0.0 if success else 1.0),
                                "total_trials": table.c.total_trials + 1,
                                "total_wins": table.c.total_wins + (1 if success else 0),
                                "last_updated": datetime.now(),
                            },
                        )
                    )
                    db.commit()
                return
            except IntegrityError as exc:
                if attempt == 3:
                    log.error(
                        "bandit_atomic_update_failed",
                        strategy_type_id=strategy_type_id,
                        instrument_id=instrument_id,
                        regime_id=regime_id,
                        mode=self.mode,
                        attempt=attempt,
                        error=str(exc),
                    )
                    raise
                log.warning(
                    "bandit_atomic_update_retry",
                    strategy_type_id=strategy_type_id,
                    instrument_id=instrument_id,
                    regime_id=regime_id,
                    mode=self.mode,
                    attempt=attempt,
                    error=str(exc),
                )
            except Exception as exc:
                log.error(
                    "bandit_atomic_update_failed",
                    strategy_type_id=strategy_type_id,
                    instrument_id=instrument_id,
                    regime_id=regime_id,
                    mode=self.mode,
                    attempt=attempt,
                    error=str(exc),
                )
                raise

    def save_optimizer_states(self):
        """
        V3.4: Save all cached optimizer states to database.
        Called periodically and on graceful shutdown.
        V5.1: Each key saved in its own session to prevent deadlock cascades.
        """
        saved_count = 0
        skipped_count = 0
        for key, optimizer in self.optimizer_cache.cache.items():
            if not optimizer.needs_checkpoint:
                skipped_count += 1
                continue
            strategy_type_id, instrument_id, regime_id = key
            try:
                compatibility_key = self._optimizer_compatibility_key(instrument_id)
                safe_best_params = convert_numpy_types(optimizer.best_params) if optimizer.best_params else None
                safe_best_score = float(optimizer.best_score) if optimizer.best_score is not None else None
                seen_version = self.optimizer_state_versions.get(key, 0)
                for _attempt in range(3):
                    state_bytes = optimizer.save_state()
                    with get_db() as db:
                        existing = db.query(OptimizerState).filter(
                            OptimizerState.strategy_type_id == strategy_type_id,
                            OptimizerState.instrument_id == instrument_id,
                            OptimizerState.regime_id == regime_id,
                            OptimizerState.mode == self.mode,
                        ).first()
                        if existing and existing.compatibility_key == compatibility_key and existing.version > seen_version:
                            merged = optimizer.merge_observations(existing.model_pickle)
                            log.info("optimizer_state_merged", key=key, count=merged)
                            state_bytes = optimizer.save_state()
                            seen_version = existing.version
                        elif existing and existing.compatibility_key != compatibility_key:
                            # Dataset/objective identities are not comparable; replace wholesale.
                            seen_version = existing.version
                        if existing:
                            new_version = max(existing.version, seen_version) + 1
                            updated = db.query(OptimizerState).filter(
                                OptimizerState.id == existing.id,
                                OptimizerState.version == seen_version,
                            ).update({
                                "model_pickle": state_bytes, "observation_count": optimizer.observation_count,
                                "best_score": safe_best_score, "best_params": safe_best_params,
                                "exhausted": optimizer.is_exhausted, "compatibility_key": compatibility_key,
                                "last_worker_id": f"{self.mode}-{self.worker_id}", "seed": optimizer.seed,
                                "version": new_version, "last_updated": datetime.now(),
                            })
                            if updated == 1:
                                db.commit()
                                self.optimizer_state_versions[key] = new_version
                                optimizer.mark_checkpointed()
                                saved_count += 1
                                break
                            db.rollback()
                            continue
                        try:
                            db.add(OptimizerState(
                                strategy_type_id=strategy_type_id, instrument_id=instrument_id,
                                regime_id=regime_id, mode=self.mode, compatibility_key=compatibility_key,
                                model_pickle=state_bytes, observation_count=optimizer.observation_count,
                                best_score=safe_best_score, best_params=safe_best_params,
                                exhausted=optimizer.is_exhausted, version=1,
                                last_worker_id=f"{self.mode}-{self.worker_id}", seed=optimizer.seed,
                            ))
                            db.commit()
                            self.optimizer_state_versions[key] = 1
                            optimizer.mark_checkpointed()
                            saved_count += 1
                            break
                        except Exception:
                            db.rollback()
                            continue
                else:
                    log.warning("optimizer_state_publish_conflict", key=key)
            except Exception as e:
                log.warning("optimizer_save_failed", key=key, error=str(e))

        log.info("optimizer_states_saved", count=saved_count, skipped=skipped_count)

    def count_trials(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> int:
        """Count total trials for a strategy/instrument/regime search cell.

        Issue #833: this is the per-search-cell multiplicity family size used to
        scope the DSR (deflated Sharpe) gate. Filtered by optimization_mode
        (gotcha #12) so eval and PA drilling of the same cell are counted
        independently — an eval winner should be deflated only by the eval
        trials that hunted for it, not the PA ones.
        """
        with get_db() as db:
            count = (
                db.query(Run)
                .filter(
                    Run.strategy_type_id == strategy_type_id,
                    Run.instrument_id == instrument_id,
                    Run.regime_id == regime_id,
                    Run.optimization_mode == self.mode,
                    Run.dataset_hash
                    == self.data_loader.get_dataset_provenance(instrument_id)["dataset_hash"],
                    Run.objective_identity == self._research_objective_identity,
                )
                .count()
            )
        return count

    def get_global_trials(self) -> int:
        """Get the total number of trials run by the engine globally."""
        with get_db() as db:
            stat = db.query(GlobalStat).filter(GlobalStat.key == "total_trials").first()
            if stat and stat.value_int is not None:
                return stat.value_int
            return 0

    def increment_global_trials(self):
        """Atomically increment the global trial counter, including legacy NULL rows.

        The retry path exists for constraint-rejection races only.  Ambiguous
        post-commit outcomes fail loud and can never double-count because
        get_db() rolls back any non-committed work.
        """
        table = GlobalStat.__table__
        for attempt in range(1, 4):
            try:
                with get_db() as db:
                    insert = (
                        pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
                    )
                    stmt = insert(table).values(key="total_trials", value_int=1)
                    db.execute(
                        stmt.on_conflict_do_update(
                            index_elements=[table.c.key],
                            set_={
                                "value_int": sa_func.coalesce(table.c.value_int, 0) + 1,
                                "updated_at": datetime.now(),
                            },
                        )
                    )
                    db.commit()
                return
            except IntegrityError as exc:
                if attempt == 3:
                    log.error(
                        "global_trials_atomic_increment_failed",
                        attempt=attempt,
                        error=str(exc),
                    )
                    raise
                log.warning(
                    "global_trials_atomic_increment_retry",
                    attempt=attempt,
                    error=str(exc),
                )
            except Exception as exc:
                log.error(
                    "global_trials_atomic_increment_failed",
                    attempt=attempt,
                    error=str(exc),
                )
                raise

    async def run_loop(self):
        """The main discovery loop."""
        global shutdown_requested

        log.info("engine_starting")
        self.load_from_database()

        if not self.instruments or not self.strategy_types:
            log.error(
                "no_data",
                instruments=len(self.instruments),
                strategies=len(self.strategy_types),
            )
            return

        strategy_type_ids = [s["id"] for s in self.strategy_types]

        while not shutdown_requested:
            # V3.4.3: Check multiprocessing shutdown event (for parallel mode)
            if self.shutdown_event is not None and self.shutdown_event.is_set():
                log.info("shutdown_event_received", worker_id=self.worker_id)
                break

            try:
                trial_identity_value = None
                claim_acquired = False
                # 0. Check status file
                if not self.check_status():
                    self.update_status("Paused")
                    await asyncio.sleep(1)
                    continue

                self.update_status("Selecting strategy")

                # 1. Select instrument (no preference)
                # Filter out blacklisted instruments
                now = datetime.now()
                available_instruments = [
                    i
                    for i in self.instruments
                    if i["id"] not in self.missing_data_blacklist
                    or now > self.missing_data_blacklist[i["id"]]
                ]

                # Cleanup blacklist
                if random.random() < 0.05:  # Occasional cleanup
                    self.missing_data_blacklist = {
                        k: v for k, v in self.missing_data_blacklist.items() if now < v
                    }

                if not available_instruments:
                    # If all blacklisted, clear blacklist to force retry
                    log.warning("all_instruments_blacklisted_clearing")
                    self.missing_data_blacklist.clear()
                    available_instruments = self.instruments

                instrument = self.select_instrument(available_instruments)

                # 2. Get current regime
                regime_id = self.get_current_regime(instrument["id"])

                # 3. Select strategy type (Thompson Sampling with V3.11 exploration)
                # V3.11: Check for under-explored strategies first
                strategy_type_id = self._select_strategy_with_exploration_floor(
                    strategy_type_ids, instrument["id"], regime_id
                )
                strategy_type = next(
                    s for s in self.strategy_types if s["id"] == strategy_type_id
                )

                # 4. Get or create optimizer (V3.4: with saved state)
                # #993: get_or_create ignores saved_state once the optimizer is
                # already cached, so only pay the lazy DB read on a cache MISS.
                # This fetches each cell's model_pickle at most once per worker
                # instead of thrashing a wasted SELECT every loop iteration.
                optimizer_key = (strategy_type_id, instrument["id"], regime_id)
                if optimizer_key in self.optimizer_cache.cache:
                    saved_state = None
                else:
                    saved_state = self._get_optimizer_saved_state(optimizer_key)
                optimizer = self.optimizer_cache.get_or_create(
                    strategy_type_id=strategy_type_id,
                    instrument_id=instrument["id"],
                    regime_id=regime_id,
                    parameter_schema=strategy_type["parameter_schema"],
                    saved_state=saved_state,
                    tick_value=instrument.get("tick_value"),
                    seed=deterministic_seed(
                        strategy_type_id=strategy_type_id,
                        instrument_id=instrument["id"],
                        parameters={"regime_id": regime_id, "worker_id": f"{self.mode}-{self.worker_id}", "mode": self.mode},
                        dataset_hash_value=self.data_loader.get_dataset_provenance(instrument["id"]).get("dataset_hash", ""),
                        objective_identity_value=getattr(self, "_research_objective_identity", "legacy-objective"),
                    ) % (2**31 - 1),
                    worker_id=f"{self.mode}-{self.worker_id}", mode=self.mode,
                    dataset_hash=self.data_loader.get_dataset_provenance(instrument["id"]).get("dataset_hash", ""),
                    objective_identity=getattr(self, "_research_objective_identity", "legacy-objective"),
                )

                # 5. Check if space exhausted
                if optimizer.is_exhausted:
                    log.debug(
                        "space_exhausted",
                        strategy=strategy_type_id,
                        instrument=instrument["id"],
                    )
                    continue

                # 6. Suggest parameters
                suggestion = optimizer.suggest()
                if suggestion.is_exhausted:
                    continue

                params = suggestion.suggested_params

                # 7. Check for duplicate — if found, feed existing score back to
                # optimizer so it advances past stale saved state (V5.1.2 restart fix)
                dup_score = self.check_duplicate(
                    strategy_type_id, instrument["id"], params, regime_id
                )
                if dup_score is not None:
                    optimizer.record(params, dup_score, reconciliation=True)
                    log.debug("duplicate_reconciled", strategy=strategy_type_id, score=dup_score)
                    continue

                dataset_hash_value = self.data_loader.get_dataset_provenance(instrument["id"])["dataset_hash"]
                trial_identity_value = self._trial_identity(
                    strategy_type_id, instrument["id"], params, regime_id, dataset_hash_value
                )
                try:
                    self.total_claim_attempts += 1
                    outcome = self.trial_claim_manager.claim(
                        trial_identity_value, strategy_type_id, instrument["id"], regime_id,
                        f"{self.mode}-{self.worker_id}",
                        self.settings.ralph_trial_lease_minutes * 60,
                    )
                    if outcome == ClaimOutcome.BUSY:
                        reconciled = self.check_duplicate(strategy_type_id, instrument["id"], params, regime_id)
                        if reconciled is not None:
                            self.claims_completed_elsewhere += 1
                            optimizer.record(params, reconciled, reconciliation=True)
                            log.info("trial_already_completed", trial_identity=trial_identity_value)
                        else:
                            self.claims_busy += 1
                        log.debug("trial_claim_busy", trial_identity=trial_identity_value)
                        continue
                    if outcome == ClaimOutcome.COMPLETED:
                        self.claims_completed_elsewhere += 1
                        reconciled = self.check_duplicate(strategy_type_id, instrument["id"], params, regime_id)
                        if reconciled is not None:
                            optimizer.record(params, reconciled, reconciliation=True)
                            log.info("trial_already_completed", trial_identity=trial_identity_value)
                        continue
                    if outcome == ClaimOutcome.RECLAIMED:
                        self.claims_reclaimed += 1
                        reconciled = self.check_duplicate(strategy_type_id, instrument["id"], params, regime_id)
                        if reconciled is not None:
                            optimizer.record(params, reconciled, reconciliation=True)
                            log.info("trial_reclaimed_with_existing_run", trial_identity=trial_identity_value)
                            continue
                    else:
                        self.claims_won += 1
                    claim_acquired = True
                except Exception as exc:
                    # Coordination is an optimization; duplicate checking remains the correctness backstop.
                    log.warning("trial_claim_failed", error=str(exc), trial_identity=trial_identity_value)

                # C2/#828: Exclude the WFV holdout from the optimizer's objective.
                # Compute the train/holdout boundary once and truncate every
                # scoring backtest to the training window, so the params the
                # optimizer selects were NOT fit on the OOS slice WFV later scores.
                # No-op (boundary=None) when the leakage fix is disabled.
                holdout_boundary = None
                if (
                    self.settings.ralph_wfv_enabled
                    and self.settings.ralph_wfv_exclude_holdout_from_selection
                ):
                    holdout_boundary = self._compute_holdout_boundary(
                        instrument["symbol"]
                    )

                # 8. Run backtest - V3.4.3: TIERED EVALUATION
                with RunContext(
                    strategy=strategy_type_id, instrument=instrument["id"]
                ) as ctx:
                    self.update_status(
                        f"Testing {strategy_type_id} on {instrument['id']}"
                    )
                    start_ms = datetime.now()

                    # STAGE 1: Quick single backtest (no jitter)
                    result = self.run_backtest(
                        strategy_type, instrument, params,
                        holdout_boundary=holdout_boundary, regime_id=regime_id,
                    )

                    # V3.4.3 FIX: Save failed runs instead of skipping
                    if not result or "sharpe_ratio" not in result:
                        execution_time_ms = int(
                            (datetime.now() - start_ms).total_seconds() * 1000
                        )
                        # Create minimal result for failed run
                        empty_result = {
                            "net_profit": 0.0,
                            "sharpe_ratio": 0.0,
                            "sortino_ratio": 0.0,
                            "max_drawdown": 0.0,
                            "max_drawdown_pct": 0.0,
                            "total_trades": 0,
                            "win_rate": 0.0,
                            "avg_trade_value": 0.0,
                            "profit_factor": 0.0,
                            "apex": None,
                            "apex_best_phase": None,
                            "apex_best_pr": None,
                            "apex_potential_score": 0.0,
                            "phase1_score": 0.0,
                            "phase2_score": 0.0,
                            "phase3_score": 0.0,
                            "optimization_score": 0.0,
                            "dsr_confidence": 0.0,
                            "phase_weights": None,
                            "metric_contract": metric_contract(),
                            "session_metrics": calculate_session_metrics(
                                pd.DataFrame(), capital_denominator=float(self.settings.ralph_apex_account_size)
                            ),
                            "dsr_inputs": serializable_dsr_inputs(
                                calculate_session_metrics(
                                    pd.DataFrame(), capital_denominator=float(self.settings.ralph_apex_account_size)
                                )
                            ),
                            "provenance": result.get("provenance") if result else None,
                            "dataset_manifest": result.get("dataset_manifest") if result else None,
                            "dataset_hash": result.get("dataset_hash") if result else None,
                            "random_seed": result.get("random_seed") if result else None,
                        }
                        log.debug("empty_result_saved", strategy=strategy_type["id"])
                        run_id = self.save_run(
                            strategy_type=strategy_type,
                            instrument=instrument,
                            params=params,
                            regime_id=regime_id,
                            result=empty_result,
                            passed=False,
                            failure_reason="No trades generated",
                            execution_time_ms=execution_time_ms,
                        )
                        self._complete_trial_claim(trial_identity_value, regime_id, run_id, claim_acquired)
                        claim_acquired = False
                        # Still update optimizer with zero score
                        optimizer.record(params, 0.0)
                        self.bandit.update(
                            strategy_type_id, instrument["id"], regime_id, False
                        )
                        self.update_bandit_in_db(
                            strategy_type_id, instrument["id"], regime_id, False
                        )
                        self.runs_this_session += 1
                        self.increment_global_trials()
                        continue

                    quick_sharpe = result.get("sharpe_ratio", 0)
                    quick_profit = result.get("net_profit", 0)
                    retained_session_labels = result.get("evaluated_session_labels")

                    # STAGE 2: Only run robust backtest if promising
                    # V3.4.3: Tiered evaluation - saves ~50% compute on failures
                    if self.settings.ralph_tiered_eval:
                        if (
                            quick_sharpe > self.settings.ralph_quick_filter_sharpe
                            and quick_profit > 0
                        ):
                            # Promising - run robust backtest (3x with jitter)
                            result = self.run_robust_backtest(
                                strategy_type, instrument, params,
                                holdout_boundary=holdout_boundary, regime_id=regime_id,
                                base_result=result,
                            )
                            if not result or "sharpe_ratio" not in result:
                                # V3.4.3 FIX: Save failed robust run
                                execution_time_ms = int(
                                    (datetime.now() - start_ms).total_seconds() * 1000
                                )
                                empty_result = {
                                    "net_profit": 0.0,
                                    "sharpe_ratio": 0.0,
                                    "sortino_ratio": 0.0,
                                    "max_drawdown": 0.0,
                                    "max_drawdown_pct": 0.0,
                                    "total_trades": 0,
                                    "win_rate": 0.0,
                                    "avg_trade_value": 0.0,
                                    "profit_factor": 0.0,
                                    "apex": None,
                                    "apex_best_phase": None,
                                    "apex_best_pr": None,
                                    "apex_potential_score": 0.0,
                                    "phase1_score": 0.0,
                                    "phase2_score": 0.0,
                                    "phase3_score": 0.0,
                                    "optimization_score": 0.0,
                                    "dsr_confidence": 0.0,
                                    "phase_weights": None,
                                    "metric_contract": metric_contract(),
                                    "session_metrics": calculate_session_metrics(
                                        pd.DataFrame(),
                                        capital_denominator=float(self.settings.ralph_apex_account_size),
                                        evaluated_session_labels=retained_session_labels,
                                    ),
                                    "dsr_inputs": serializable_dsr_inputs(
                                        calculate_session_metrics(
                                            pd.DataFrame(),
                                            capital_denominator=float(self.settings.ralph_apex_account_size),
                                            evaluated_session_labels=retained_session_labels,
                                        )
                                    ),
                                    "provenance": result.get("provenance") if result else None,
                                    "dataset_manifest": result.get("dataset_manifest") if result else None,
                                    "dataset_hash": result.get("dataset_hash") if result else None,
                                    "random_seed": result.get("random_seed") if result else None,
                                }
                                log.debug(
                                    "robust_empty_result_saved",
                                    strategy=strategy_type["id"],
                                )
                                run_id = self.save_run(
                                    strategy_type=strategy_type,
                                    instrument=instrument,
                                    params=params,
                                    regime_id=regime_id,
                                    result=empty_result,
                                    passed=False,
                                    failure_reason="No trades in robust backtest",
                                    execution_time_ms=execution_time_ms,
                                )
                                self._complete_trial_claim(trial_identity_value, regime_id, run_id, claim_acquired)
                                claim_acquired = False
                                optimizer.record(params, 0.0)
                                self.bandit.update(
                                    strategy_type_id, instrument["id"], regime_id, False
                                )
                                self.update_bandit_in_db(
                                    strategy_type_id, instrument["id"], regime_id, False
                                )
                                self.runs_this_session += 1
                                self.increment_global_trials()
                                continue
                            log.debug(
                                "tiered_passed_stage2",
                                strategy=strategy_type_id,
                                quick_sharpe=round(quick_sharpe, 2),
                                robust_sharpe=round(result.get("sharpe_ratio", 0), 2),
                            )
                        else:
                            # Not promising - skip robust and Apex
                            log.debug(
                                "tiered_quick_filter_failed",
                                strategy=strategy_type_id,
                                sharpe=round(quick_sharpe, 2),
                                profit=round(quick_profit, 2),
                            )
                    else:
                        # Original behavior: always run robust
                        result = self.run_robust_backtest(
                            strategy_type, instrument, params,
                            holdout_boundary=holdout_boundary, regime_id=regime_id,
                            base_result=result,
                        )
                        if not result or "sharpe_ratio" not in result:
                            # V3.4.3 FIX: Save failed run
                            execution_time_ms = int(
                                (datetime.now() - start_ms).total_seconds() * 1000
                            )
                            empty_result = {
                                "net_profit": 0.0,
                                "sharpe_ratio": 0.0,
                                "sortino_ratio": 0.0,
                                "max_drawdown": 0.0,
                                "max_drawdown_pct": 0.0,
                                "total_trades": 0,
                                "win_rate": 0.0,
                                "avg_trade_value": 0.0,
                                "profit_factor": 0.0,
                                "apex": None,
                                "apex_best_phase": None,
                                "apex_best_pr": None,
                                "apex_potential_score": 0.0,
                                "phase1_score": 0.0,
                                "phase2_score": 0.0,
                                "phase3_score": 0.0,
                                "optimization_score": 0.0,
                                "dsr_confidence": 0.0,
                                "phase_weights": None,
                                "metric_contract": metric_contract(),
                                "session_metrics": calculate_session_metrics(
                                    pd.DataFrame(),
                                    capital_denominator=float(self.settings.ralph_apex_account_size),
                                    evaluated_session_labels=retained_session_labels,
                                ),
                                "dsr_inputs": serializable_dsr_inputs(
                                    calculate_session_metrics(
                                        pd.DataFrame(),
                                        capital_denominator=float(self.settings.ralph_apex_account_size),
                                        evaluated_session_labels=retained_session_labels,
                                    )
                                ),
                                # Preserve source bounds and identity even when
                                # a no-trade/error result is persisted.
                                "provenance": result.get("provenance") if result else None,
                                "dataset_manifest": result.get("dataset_manifest") if result else None,
                                "dataset_hash": result.get("dataset_hash") if result else None,
                                "random_seed": result.get("random_seed") if result else None,
                            }
                            log.debug(
                                "empty_result_saved", strategy=strategy_type["id"]
                            )
                            run_id = self.save_run(
                                strategy_type=strategy_type,
                                instrument=instrument,
                                params=params,
                                regime_id=regime_id,
                                result=empty_result,
                                passed=False,
                                failure_reason="No trades generated",
                                execution_time_ms=execution_time_ms,
                            )
                            self._complete_trial_claim(trial_identity_value, regime_id, run_id, claim_acquired)
                            claim_acquired = False
                            optimizer.record(params, 0.0)
                            self.bandit.update(
                                strategy_type_id, instrument["id"], regime_id, False
                            )
                            self.update_bandit_in_db(
                                strategy_type_id, instrument["id"], regime_id, False
                            )
                            self.runs_this_session += 1
                            self.increment_global_trials()
                            continue

                    execution_time_ms = int(
                        (datetime.now() - start_ms).total_seconds() * 1000
                    )

                    ctx.add("sharpe", round(result["sharpe_ratio"], 2))
                    ctx.add("profit", round(result["net_profit"], 2))

                # 8b. V5.1: Mode-aware evaluation
                if "trades" in result and not result["trades"].empty:
                    try:
                        trades_df = result["trades"]

                        # V5.2: Scale trades by contract_size before evaluation
                        # Backtest runs at 1.0 contracts; scale P&L to actual size
                        contract_size = float(params.get("contract_size", 1.0))
                        if contract_size != 1.0:
                            trades_df = scale_trades_for_contract_size(
                                trades_df, contract_size, instrument["id"],
                                base_contract_size=1.0,
                            )

                        evaluated_session_labels = result.get("evaluated_session_labels")
                        session_calendar_id = require_apex_account_config(
                            self.settings.ralph_apex_account_size
                        ).session_calendar_id
                        session_metrics = calculate_session_metrics(
                            trades_df,
                            capital_denominator=float(self.settings.ralph_apex_account_size),
                            evaluated_session_labels=evaluated_session_labels,
                            session_calendar_id=session_calendar_id,
                        )
                        v5_results = evaluate_strategy_v5(
                            trades_df=trades_df,
                            instrument=instrument["id"],
                            base_contracts=contract_size,
                            account_size=self.settings.ralph_apex_account_size,
                            drawdown_type=self.settings.ralph_apex_drawdown_type,
                            evaluated_session_labels=evaluated_session_labels,
                            session_calendar_id=session_calendar_id,
                            expected_equity_path_contract=result.get("equity_path_contract"),
                        )

                        result["v5"] = v5_results
                        result["market_edge"] = v5_results["market_edge"]
                        result["equity_path_metrics_version"] = v5_results.get("equity_path_metrics_version")
                        result["equity_path_verified"] = bool(v5_results.get("equity_path_verified", False))
                        result["eval_equity_path_verified"] = bool(v5_results.get("eval_equity_path_verified", False))
                        result["pa_equity_path_verified"] = bool(v5_results.get("pa_equity_path_verified", False))
                        result["session_metrics"] = session_metrics
                        result["evaluated_session_labels"] = session_metrics["session_dates"]
                        result["metric_contract"] = metric_contract(session_calendar_id)
                        result["dsr_inputs"] = serializable_dsr_inputs(session_metrics)
                        result["sharpe_ratio"] = v5_results["market_edge"]["sharpe"]
                        result["sortino_ratio"] = v5_results["market_edge"]["sortino"]
                        result["max_drawdown"] = v5_results["market_edge"]["max_drawdown"]
                        result["max_drawdown_pct"] = v5_results["market_edge"]["max_drawdown_pct"]

                        # V5.1: Mode-specific scoring
                        if self.mode == "eval":
                            result["optimization_score"] = score_for_eval(
                                v5_results["eval"], v5_results["market_edge"]
                            )
                        else:  # pa mode
                            # #1899: PA discovery optimizes the corrected,
                            # unconditional cash lifecycle.  The old survival ×
                            # extraction proxy remains in pa_score only as a
                            # labeled legacy analytic.
                            result["optimization_score"] = require_pa_economic_score(
                                v5_results
                            )

                        result["apex_potential_score"] = v5_results["pa"]["pa_score"]
                        # phase1_score = eval pass rate × 100
                        result["phase1_score"] = v5_results["eval"]["pass_rate_90d"] * 100
                        # phase2_score = PA survival rate × 100
                        result["phase2_score"] = v5_results["pa"]["survival_rate_90d"] * 100
                        # phase3_score = PA avg payout cycles × 10
                        result["phase3_score"] = v5_results["pa"]["avg_payout_cycles"] * 10

                        # Map to legacy apex columns for DB storage
                        result["apex_phase1_pr90"] = v5_results["eval"]["pass_rate_90d"]
                        result["apex_phase2_pr90"] = v5_results["pa"]["survival_rate_90d"]
                        result["apex_phase3_pr365"] = v5_results["pa"]["survival_rate_365d"]
                        result["apex_best_phase"] = self.settings.ralph_apex_account_size
                        result["apex_best_pr"] = v5_results["eval"]["pass_rate_90d"]
                        result["apex_phase2_consistency_margin"] = v5_results["pa"]["consistency_violation_rate"]
                        result["apex_phase3_mini_cycles"] = v5_results["pa"]["avg_payout_cycles"]

                        # Legacy compatibility: build apex dict for save_run
                        result["apex"] = {
                            "phase1": {
                                "pr90": v5_results["eval"]["pass_rate_90d"],
                                "pr365": v5_results["eval"]["pass_rate_365d"],
                                "contracts": 1.0,
                                "avg_days": v5_results["eval"]["avg_days_to_pass"],
                            },
                            "phase2": {
                                "pr90": v5_results["pa"]["survival_rate_90d"],
                                "contracts": 1.0,
                                "avg_days": v5_results["pa"]["avg_payout_cycles"],
                                "consistency_margin": 1.0 - v5_results["pa"]["consistency_violation_rate"],
                            },
                            "phase3": {
                                "pr365": v5_results["pa"]["survival_rate_365d"],
                                "contracts": 1.0,
                                "avg_days": v5_results["pa"]["avg_payout_cycles"],
                                "mini_cycles_completed": v5_results["pa"]["avg_payout_cycles"],
                                "consistency_margin": 1.0 - v5_results["pa"]["consistency_violation_rate"],
                            },
                            "best_phase": self.settings.ralph_apex_account_size,
                            "best_pr": v5_results["eval"]["pass_rate_90d"],
                            "potential_score": v5_results["pa"]["pa_score"],
                        }

                        # V5.0: Calculate trades_per_tradeable_day (still needed for filtering)
                        if not trades_df.empty and "CloseTime" in trades_df.columns:
                            trade_dates = pd.to_datetime(trades_df["CloseTime"])
                            backtest_start = trade_dates.min().date()
                            backtest_end = trade_dates.max().date()
                            tradeable_days = count_trading_days(
                                backtest_start, backtest_end
                            )
                            total_trades = len(trades_df)
                            trades_per_tradeable_day = (
                                total_trades / tradeable_days
                                if tradeable_days > 0
                                else 0.0
                            )
                            result["tradeable_days_in_backtest"] = tradeable_days
                            result["trades_per_tradeable_day"] = trades_per_tradeable_day
                        else:
                            result["tradeable_days_in_backtest"] = None
                            result["trades_per_tradeable_day"] = None

                        n_global_trials = self.get_global_trials()
                        dsr_inputs = dsr_inputs_from_session_metrics(session_metrics)
                        if dsr_inputs.eligible:
                            dsr_conf = get_dsr_confidence(
                                n_global_trials,
                                dsr_inputs.observed_sharpe,
                                skewness=dsr_inputs.skewness,
                                kurtosis=dsr_inputs.kurtosis,
                                n_observations=dsr_inputs.n_observations,
                            )
                        else:
                            dsr_conf = 0.0
                        result["dsr_confidence"] = dsr_conf
                        result["optimization_score"] *= dsr_conf

                        # #1687: declared robustness rule — plateau discount on the final objective.
                        self._apply_robustness_discount(result)

                        result["phase_weights"] = None  # No longer used in V5

                        log.debug(
                            "v5_evaluated",
                            strategy=strategy_type_id,
                            instrument=instrument["id"],
                            sharpe=round(v5_results["market_edge"]["sharpe"], 2),
                            eval_pr=round(v5_results["eval"]["pass_rate_90d"], 3),
                            pa_survival=round(v5_results["pa"]["survival_rate_90d"], 3),
                            pa_cycles=round(v5_results["pa"]["avg_payout_cycles"], 1),
                            v5_score=round(v5_results["v5_score"], 1),
                            opt_score=round(result["optimization_score"], 1),
                        )
                    except Exception as e:
                        log.warning("v5_evaluation_failed", error=str(e))
                        result["economic_evaluation_error"] = str(e)
                        result["apex"] = None
                        result["v5"] = None
                        result["market_edge"] = None
                        result["apex_best_phase"] = None
                        result["apex_best_pr"] = None
                        result["apex_potential_score"] = 0.0
                        result["phase1_score"] = 0.0
                        result["phase2_score"] = 0.0
                        result["phase3_score"] = 0.0
                        result["optimization_score"] = 0.0
                        result["dsr_confidence"] = 0.0
                        result["phase_weights"] = None
                        if "tradeable_days_in_backtest" not in result:
                            result["tradeable_days_in_backtest"] = 0
                            result["trades_per_tradeable_day"] = 0.0
                else:
                    result["apex"] = None
                    result["v5"] = None
                    result["market_edge"] = None
                    result["apex_best_phase"] = None
                    result["apex_best_pr"] = None
                    result["apex_potential_score"] = 0.0
                    result["phase1_score"] = 0.0
                    result["phase2_score"] = 0.0
                    result["phase3_score"] = 0.0
                    result["optimization_score"] = 0.0
                    result["dsr_confidence"] = 0.0
                    result["phase_weights"] = None
                    result["tradeable_days_in_backtest"] = 0
                    result["trades_per_tradeable_day"] = 0.0

                # 9. V5.0: Evaluate using market edge + Apex viability
                sharpe = result.get("sharpe_ratio", 0)
                profit_factor = result.get("profit_factor", 0)
                total_trades = result.get("total_trades", 0)
                net_profit = result.get("net_profit", 0)
                apex_score = result.get("apex_potential_score", 0)
                trades_per_day = result.get("trades_per_tradeable_day", 0)
                v5 = result.get("v5")

                if v5 is not None:
                    # V5.1: Mode-specific pass criteria
                    path_eligible = bool(
                        v5.get("eval_equity_path_verified", v5.get("equity_path_verified", False))
                        if self.mode == "eval"
                        else v5.get("pa_equity_path_verified", False)
                    )
                    if not path_eligible:
                        passed = False
                        failure_reason = "Ineligible equity-path data"
                    elif net_profit <= 0:
                        passed = False
                        failure_reason = f"Negative Profit: ${net_profit:,.0f}"
                    elif profit_factor < self.settings.winner_min_profit_factor:
                        passed = False
                        failure_reason = f"Low PF: {profit_factor:.2f} (min {self.settings.winner_min_profit_factor})"
                    elif v5["market_edge"]["sharpe"] < 1.0:
                        passed = False
                        failure_reason = f"Low Sharpe: {v5['market_edge']['sharpe']:.2f}"
                    elif self.mode == "eval" and not v5["eval"]["passes_eval"]:
                        passed = False
                        failure_reason = f"Eval fail: PR={v5['eval']['pass_rate_90d']:.2%}"
                    else:
                        passed = True
                        failure_reason = None
                else:
                    # PA discovery cannot fall back to a Sharpe/PF winner when
                    # corrected cash economics are unavailable.  That would
                    # silently mix the retired objective into the new epoch.
                    if self.mode == "pa" and result.get("economic_evaluation_error"):
                        passed = False
                        failure_reason = (
                            "Corrected PA economics unavailable: "
                            f"{result['economic_evaluation_error']}"
                        )
                    else:
                        # Legacy non-PA compatibility for paths that do not run
                        # the V5 evaluator.
                        passed = (
                            sharpe >= self.settings.engine_min_sharpe
                            and profit_factor >= self.settings.engine_min_profit_factor
                            and total_trades >= self.settings.engine_min_trades
                        )
                        failure_reason = None
                    if not passed and failure_reason is None:
                        if sharpe < self.settings.engine_min_sharpe:
                            failure_reason = f"Low Sharpe: {sharpe:.2f}"
                        elif profit_factor < self.settings.engine_min_profit_factor:
                            failure_reason = f"Low PF: {profit_factor:.2f}"
                        else:
                            failure_reason = f"Few trades: {total_trades}"

                # 10. Save run
                run_id = self.save_run(
                    strategy_type=strategy_type,
                    instrument=instrument,
                    params=params,
                    regime_id=regime_id,
                    result=result,
                    passed=passed,
                    failure_reason=failure_reason,
                    execution_time_ms=execution_time_ms,
                )
                self._complete_trial_claim(trial_identity_value, regime_id, run_id, claim_acquired)
                claim_acquired = False

                # 11. Update learning systems
                # V3.4: Use the new optimization_score (DSR-adjusted weighted phase scores)
                # Falls back to apex_potential_score for compatibility
                optimization_score = result.get("optimization_score", apex_score)
                economic_observation_available = not (
                    self.mode == "pa" and result.get("economic_evaluation_error")
                )

                if economic_observation_available:
                    optimizer.record(params, optimization_score)
                else:
                    log.warning(
                        "pa_learning_observation_skipped",
                        reason=result["economic_evaluation_error"],
                    )

                # V5.1: Mode-specific bandit success criteria
                v5 = result.get("v5")
                if v5 and passed:
                    if self.mode == "eval":
                        bandit_success = (
                            v5["market_edge"]["sharpe"] >= 1.5
                            and v5["eval"]["passes_eval"]
                            and v5["pa"]["survival_rate_90d"] >= 0.30
                        )
                    else:  # pa mode
                        bandit_success = require_pa_economic_score(v5) > 0.0
                    log.debug(
                        "v5_bandit_check",
                        mode=self.mode,
                        sharpe=round(v5["market_edge"]["sharpe"], 2),
                        eval_pass=v5["eval"]["passes_eval"],
                        pa_survival=round(v5["pa"]["survival_rate_90d"], 3),
                        bandit_success=bandit_success,
                    )
                else:
                    bandit_success = passed

                if economic_observation_available:
                    self.bandit.update(
                        strategy_type_id, instrument["id"], regime_id, bandit_success
                    )
                    self.update_bandit_in_db(
                        strategy_type_id, instrument["id"], regime_id, bandit_success
                    )

                self.runs_this_session += 1
                self.runs_since_checkpoint += 1

                # V3.4: Periodic checkpoint of optimizer states
                # V5.1: Wrapped in try/except to prevent deadlock cascades from crashing worker
                if self.runs_since_checkpoint >= self.checkpoint_interval:
                    try:
                        self.save_optimizer_states()
                        log.info(
                            "trial_coordination_metrics",
                            **self._trial_coordination_metrics(),
                        )
                    except Exception as e:
                        log.warning("checkpoint_save_error", error=str(e), worker_id=self.worker_id)
                    self.runs_since_checkpoint = 0
                    # V3.4.3: Also refresh bandit weights from DB (sync with other workers)
                    try:
                        self.refresh_bandit_from_db()
                    except Exception as e:
                        log.warning("bandit_refresh_error", error=str(e), worker_id=self.worker_id)

                # 11b. Increment global trials for DSR
                if economic_observation_available:
                    self.increment_global_trials()

                # 12. V5.1: Mode-specific winner criteria
                v5 = result.get("v5")
                if passed and v5:
                    if self.mode == "eval":
                        # Eval winner: passes eval reliably with decent market edge
                        is_winner = (
                            v5["eval"]["passes_eval"]
                            and v5["eval"]["pass_rate_90d"] >= self.settings.ralph_eval_min_pass_rate
                            and v5["market_edge"]["sharpe"] >= self.settings.ralph_eval_min_sharpe
                        )
                    else:
                        # PA winner: corrected unconditional net cash only.
                        is_winner = pa_winner_qualifies(
                            v5, self.settings.ralph_min_pa_extraction_ev
                        )

                    if is_winner:
                        # V3.15.1: Walk-Forward Validation gate
                        wfv_passed = True
                        if self.settings.ralph_wfv_enabled:
                            wfv_passed, wfv_info = self.walk_forward_validate(
                                strategy_type, instrument, params
                            )
                            if not wfv_passed:
                                log.info(
                                    "winner_rejected_wfv",
                                    strategy=strategy_type_id,
                                    instrument=instrument["id"],
                                    **wfv_info,
                                )

                        if wfv_passed:
                            # Issue #833 (H7): global counter is persisted as-is;
                            # cell_trials feeds ONLY the DSR multiplicity gate.
                            saved = self.save_winner(
                                run_id=run_id,
                                strategy_type=strategy_type,
                                instrument=instrument,
                                params=params,
                                result=result,
                                n_trials=self.get_global_trials(),
                                cell_trials=self.count_trials(
                                    strategy_type_id, instrument["id"], regime_id
                                ),
                            )
                            if saved:
                                self.winners_this_session += 1
                                log.info(
                                    "WINNER_FOUND",
                                    strategy=strategy_type_id,
                                    instrument=instrument["id"],
                                    sharpe=round(v5["market_edge"]["sharpe"], 2),
                                    eval_pr=round(v5["eval"]["pass_rate_90d"], 3),
                                    pa_survival=round(v5["pa"]["survival_rate_90d"], 3),
                                    pa_cycles=round(v5["pa"]["avg_payout_cycles"], 1),
                                    v5_score=round(v5["v5_score"], 1),
                                    wfv="passed"
                                    if self.settings.ralph_wfv_enabled
                                    else "disabled",
                                )
                    else:
                        log.debug(
                            "winner_rejected_v5",
                            strategy=strategy_type_id,
                            instrument=instrument["id"],
                            sharpe=round(v5["market_edge"]["sharpe"], 2),
                            eval_pass=v5["eval"]["passes_eval"],
                            pa_survival=round(v5["pa"]["survival_rate_90d"], 3),
                            pa_cycles=round(v5["pa"]["avg_payout_cycles"], 1),
                        )
                elif passed:
                    # Fallback for non-V5 evaluation
                    wfv_passed = True
                    if self.settings.ralph_wfv_enabled:
                        wfv_passed, wfv_info = self.walk_forward_validate(
                            strategy_type, instrument, params
                        )
                        if not wfv_passed:
                            log.info(
                                "winner_rejected_wfv",
                                strategy=strategy_type_id,
                                instrument=instrument["id"],
                                **wfv_info,
                            )

                    if wfv_passed:
                        # Issue #833 (H7): global counter is persisted as-is;
                        # cell_trials feeds ONLY the DSR multiplicity gate.
                        saved = self.save_winner(
                            run_id=run_id,
                            strategy_type=strategy_type,
                            instrument=instrument,
                            params=params,
                            result=result,
                            n_trials=self.get_global_trials(),
                            cell_trials=self.count_trials(
                                strategy_type_id, instrument["id"], regime_id
                            ),
                        )
                        if saved:
                            self.winners_this_session += 1
                            log.info(
                                "WINNER_FOUND",
                                strategy=strategy_type_id,
                                instrument=instrument["id"],
                                sharpe=sharpe,
                            )

                # 13. Pace - V3.4.3: Reduced sleep for higher throughput
                sleep_seconds = self.settings.ralph_loop_sleep_ms / 1000.0
                await asyncio.sleep(sleep_seconds)

            except DatasetRevisionChanged as exc:
                # Source refreshes happen between trials.  Exit this worker
                # loudly so the coordinator can spawn a new process with a new
                # pinned epoch; retrying this instance would wedge forever on
                # the deliberately immutable snapshot.
                self.update_status("Dataset epoch changed; restarting worker")
                log.critical(
                    "dataset_epoch_changed_worker_exit",
                    error=str(exc),
                    worker_id=self.worker_id,
                    epoch=self.data_loader.epoch_id,
                )
                raise
            except Exception as e:
                if claim_acquired and trial_identity_value:
                    try:
                        self.trial_claim_manager.release(
                            trial_identity_value, regime_id, self.mode,
                            f"{self.mode}-{self.worker_id}",
                        )
                    except Exception as release_exc:
                        log.warning("trial_claim_release_failed", error=str(release_exc))
                log.error("loop_error", error=str(e), worker_id=self.worker_id)
                await asyncio.sleep(1)

        # Shutdown
        # V3.4: Save optimizer states on graceful shutdown
        log.info("saving_optimizer_states_on_shutdown")
        self.save_optimizer_states()

        duration = datetime.now() - self.start_time
        log.info(
            "engine_stopped",
            runs=self.runs_this_session,
            winners=self.winners_this_session,
            duration_minutes=round(duration.total_seconds() / 60, 1),
        )

    async def run_refinement_loop(self, single: bool = False):
        """
        Run refinement on pending winners.

        V3.14.6 Refinement Phase (Atomic Claim Fix):
        1. Atomically claim ONE winner using FOR UPDATE SKIP LOCKED
        2. Generate a dense grid around their params
        3. Run backtests on all grid points
        4. Calculate sensitivity and robustness
        5. Update winner with best refined params
        6. Repeat until no pending winners

        Args:
            single: If True, refine only one winner and exit
        """
        log.info(
            "refinement_loop_starting",
            single_mode=single,
            worker_id=getattr(self, "worker_id", 0),
        )
        self.load_from_database()

        from sqlalchemy import text

        while not shutdown_requested:
            # V3.14.6: Atomically claim ONE winner using FOR UPDATE SKIP LOCKED
            # This prevents race conditions where multiple workers grab the same winner
            winner = None

            with get_db() as db:
                # V5.1: Mode-cycling refinement selection
                # Alternates between eval and PA winners based on which mode has
                # fewer completed refinements (round-robin fairness). Within each
                # mode, picks the best winner: eval by apex_pass_rate, PA by
                # apex_potential_score. Falls back to the other mode if one is empty.
                claim_query = text("""
                    WITH mode_counts AS (
                        SELECT
                            winner_mode as mode,
                            COUNT(*) FILTER (WHERE refinement_status = 'completed') as completed,
                            COUNT(*) FILTER (WHERE refinement_status = 'pending') as pending
                        FROM winners
                        WHERE created_at >= '2026-03-15 13:46:00'
                        AND winner_mode IN ('eval', 'pa')
                        GROUP BY winner_mode
                    ),
                    next_mode AS (
                        SELECT mode FROM mode_counts
                        WHERE pending > 0
                        ORDER BY completed ASC, mode ASC
                        LIMIT 1
                    ),
                    candidate AS (
                        SELECT w.id FROM winners w
                        JOIN instruments i ON i.id = w.instrument_id
                        JOIN runs r ON r.id = w.run_id
                        WHERE w.refinement_status = 'pending'
                          AND w.status NOT IN ('invalid_contract_size', 'archived')
                          AND i.active = true
                          AND w.created_at >= '2026-03-15 13:46:00'
                          AND COALESCE(r.optimization_score, 0) >= 30
                          AND w.winner_mode IN ('eval', 'pa')
                          AND r.optimization_mode = w.winner_mode
                          AND w.winner_mode = (SELECT mode FROM next_mode)
                        ORDER BY r.optimization_score DESC NULLS LAST
                        LIMIT 1
                        FOR UPDATE OF w SKIP LOCKED
                    )
                    UPDATE winners w
                    SET refinement_status = 'in_progress',
                        refinement_claimed_at = NOW()
                    FROM candidate c
                    WHERE w.id = c.id
                    RETURNING w.id, w.run_id, w.name, w.strategy_type_id, w.instrument_id,
                              w.parameters, w.sharpe_ratio, w.apex_pass_rate,
                              w.winner_mode
                """)

                result = db.execute(claim_query)
                row = result.fetchone()
                db.commit()

                if row:
                    # Get the strategy type schema
                    strat = (
                        db.query(StrategyType)
                        .filter(StrategyType.id == row.strategy_type_id)
                        .first()
                    )
                    schema = strat.parameter_schema if strat else {}

                    winner = {
                        "id": str(row.id),
                        "run_id": str(row.run_id) if row.run_id else None,
                        "name": row.name,
                        "strategy_type_id": row.strategy_type_id,
                        "instrument_id": row.instrument_id,
                        "parameters": row.parameters,
                        "sharpe_ratio": row.sharpe_ratio,
                        "apex_pass_rate": row.apex_pass_rate,
                        "winner_mode": row.winner_mode,
                        "parameter_schema": schema,
                    }

            if not winner:
                log.info(
                    "no_pending_winners_sleeping",
                    worker_id=getattr(self, "worker_id", 0),
                )
                await asyncio.sleep(60)
                if single:
                    break
                continue

            # The coordinator starts a shared refinement process in Eval mode,
            # but each claim carries its exact objective.  Switch before grid
            # generation/backtesting so a PA winner can never be scored or
            # persisted with Eval semantics (or vice versa).
            self._bind_refinement_mode(winner["winner_mode"])

            log.info(
                "claimed_winner_for_refinement",
                winner_id=winner["id"],
                name=winner["name"],
                strategy=winner["strategy_type_id"],
                instrument=winner["instrument_id"],
                worker_id=getattr(self, "worker_id", 0),
            )

            try:
                # 2. Create refinement optimizer
                optimizer = RefinementOptimizer(
                    base_params=winner["parameters"],
                    parameter_schema=winner["parameter_schema"],
                    range_pct=0.30,
                    resolution=7,
                )

                # 3. Generate grid
                grid = optimizer.generate_grid()
                log.info(
                    "refinement_grid_size",
                    count=len(grid),
                    worker_id=getattr(self, "worker_id", 0),
                )

                # Get instrument and strategy type
                instrument = next(
                    (i for i in self.instruments if i["id"] == winner["instrument_id"]),
                    None,
                )
                strategy_type = next(
                    (
                        s
                        for s in self.strategy_types
                        if s["id"] == winner["strategy_type_id"]
                    ),
                    None,
                )

                if not instrument or not strategy_type:
                    log.warning(
                        "missing_instrument_or_strategy",
                        winner=winner["id"],
                        instrument_id=winner["instrument_id"],
                        strategy_type_id=winner["strategy_type_id"],
                    )
                    # Mark as skipped — instrument likely inactive or strategy removed
                    with get_db() as db:
                        db.query(Winner).filter(Winner.id == winner["id"]).update(
                            {"refinement_status": "pending"}  # stays pending, but claim query now skips inactive instruments
                        )
                        db.commit()
                    continue

                # C2 follow-up (#828/#848): Exclude the WFV holdout from the
                # refinement optimizer's objective, mirroring the discovery loop.
                # Compute the train/holdout boundary once per winner (not per grid
                # point — no per-iteration re-fetch) and truncate every refinement
                # scoring backtest to the training window, so the refined params are
                # NOT selected on the OOS slice WFV re-scores below. No-op
                # (boundary=None) when the leakage fix is disabled.
                holdout_boundary = None
                if (
                    self.settings.ralph_wfv_enabled
                    and self.settings.ralph_wfv_exclude_holdout_from_selection
                ):
                    holdout_boundary = self._compute_holdout_boundary(
                        instrument["symbol"]
                    )

                # 4. Run backtests on grid
                results = []
                best_run_id = None
                best_params = None
                best_score = -float("inf")

                for i, params in enumerate(grid):
                    if shutdown_requested:
                        break

                    self.update_status(
                        f"Refining {winner['name']}: {i + 1}/{len(grid)}"
                    )

                    # Run backtest (train-only when the leakage fix is enabled)
                    result = self.run_backtest(
                        strategy_type, instrument, params,
                        holdout_boundary=holdout_boundary, regime_id=1,
                    )

                    if not result or "sharpe_ratio" not in result:
                        continue

                    # V5.0: Run V5 evaluation on refinement backtest
                    score = 0.0
                    if "trades" in result and not result["trades"].empty:
                        try:
                            scaled_trades = scale_trades_for_contract_size(
                                result["trades"], float(params.get("contract_size", 1.0)), instrument["id"],
                                base_contract_size=1.0,
                            )
                            v5_ref = evaluate_strategy_v5(
                                scaled_trades,
                                instrument["id"],
                                base_contracts=float(params.get("contract_size", 1.0)),
                                account_size=self.settings.ralph_apex_account_size,
                                drawdown_type=self.settings.ralph_apex_drawdown_type,
                                evaluated_session_labels=result.get("evaluated_session_labels"),
                                session_calendar_id=require_apex_account_config(
                                    self.settings.ralph_apex_account_size
                                ).session_calendar_id,
                                expected_equity_path_contract=result.get("equity_path_contract"),
                            )
                            score = (
                                score_for_eval(v5_ref["eval"], v5_ref["market_edge"])
                                if self.mode == "eval"
                                else require_pa_economic_score(v5_ref)
                            )
                            result["optimization_score"] = score
                            result["apex_potential_score"] = v5_ref["pa"]["pa_score"]
                        except Exception as exc:
                            if self.mode == "pa":
                                log.warning(
                                    "refinement_economic_score_unavailable",
                                    winner_id=winner["id"], error=str(exc),
                                )
                                continue
                            score = result.get("sharpe_ratio", 0)
                    else:
                        score = result.get("sharpe_ratio", 0)

                    results.append(
                        {
                            "params": params,
                            "score": score,
                            "sharpe": result.get("sharpe_ratio", 0),
                            "net_profit": result.get("net_profit", 0),
                        }
                    )

                    # Track best and save to DB
                    if score > best_score:
                        best_score = score
                        best_params = params

                        # Save refinement run to DB
                        run_id = self.save_run(
                            strategy_type=strategy_type,
                            instrument=instrument,
                            params=params,
                            regime_id=1,  # TODO: proper regime
                            result=result,
                            passed=True,
                            failure_reason=None,
                            execution_time_ms=0,
                            is_refinement=True,
                            refinement_parent_id=winner["run_id"],
                        )
                        best_run_id = run_id

                    # Pace - don't overwhelm
                    if i % 10 == 0:
                        await asyncio.sleep(0.1)

                # V4.1.7: If shutdown interrupted the grid, reset to pending and retry later
                if shutdown_requested:
                    log.info(
                        "refinement_interrupted_by_shutdown",
                        winner_id=winner["id"],
                        tests_completed=len(results),
                        grid_total=len(grid),
                        worker_id=getattr(self, "worker_id", 0),
                    )
                    with get_db() as db:
                        db.query(Winner).filter(Winner.id == winner["id"]).update(
                            {"refinement_status": "pending"}
                        )
                        db.commit()
                    break

                # 5. Analyze results
                original_score = winner.get("sharpe_ratio", 0) or 0
                analysis = optimizer.analyze_results(results, original_score)

                # C2 follow-up (#848): OOS-gate the refined params before promoting.
                # Refinement re-optimized params over the grid (train-only when the
                # leakage fix is on); the winning refined params must pass the same
                # walk_forward_validate holdout gate the discovery loop applies, or
                # we do NOT promote status='validated' / write refined_run_id. This
                # closes the leakage-class the #828 fix left open on this path
                # (refined params selected on the holdout with no OOS re-validation).
                refined_promote, refined_wfv_info = self._refinement_wfv_gate(
                    strategy_type, instrument, best_params
                )
                if not refined_promote:
                    log.info(
                        "refinement_rejected_wfv",
                        winner_id=winner["id"],
                        name=winner["name"],
                        **refined_wfv_info,
                    )

                # 6. Update winner with refinement results
                improvement_pct = (
                    float(analysis.improvement_pct)
                    if analysis.improvement_pct is not None
                    else 0.0
                )

                with get_db() as db:
                    update_data = {
                        "refinement_status": "completed",
                        "robustness_validated": True,
                        "robustness_completed_at": sa_func.now(),
                        "sensitivity_scores": analysis.sensitivity,
                        "robustness_score": float(analysis.robustness_score)
                        if analysis.robustness_score is not None
                        else 0.0,
                        "critical_params": analysis.critical_params,
                        "refined_improvement_pct": improvement_pct,
                    }

                    # Promote to 'validated' + adopt the refined run ONLY when the
                    # refined params passed the OOS WFV gate (or WFV is disabled).
                    # On a WFV rejection the winner keeps its prior status/params —
                    # refinement ran to completion but could not clear the holdout.
                    if refined_promote:
                        update_data["status"] = "validated"
                        if best_run_id:
                            update_data["refined_run_id"] = best_run_id

                    db.query(Winner).filter(Winner.id == winner["id"]).update(
                        update_data
                    )
                    db.commit()

                log.info(
                    "winner_refined",
                    winner_id=winner["id"],
                    name=winner["name"],
                    tests_run=len(results),
                    improvement_pct=round(improvement_pct, 2),
                    robustness=round(analysis.robustness_score, 3),
                    critical_params=analysis.critical_params,
                    wfv="passed"
                    if refined_promote and self.settings.ralph_wfv_enabled
                    else ("rejected" if not refined_promote else "disabled"),
                    promoted=refined_promote,
                    worker_id=getattr(self, "worker_id", 0),
                )

            except DatasetRevisionChanged as exc:
                # Release the claimed winner before exiting.  The coordinator
                # will respawn this refinement worker with a fresh pinned data
                # epoch; retrying inside the old process would wedge forever.
                with get_db() as db:
                    db.query(Winner).filter(Winner.id == winner["id"]).update(
                        {"refinement_status": "pending"}
                    )
                    db.commit()
                log.critical(
                    "refinement_dataset_epoch_changed_worker_exit",
                    winner_id=winner["id"],
                    error=str(exc),
                    worker_id=getattr(self, "worker_id", 0),
                )
                raise
            except Exception as e:
                log.error(
                    "refinement_failed",
                    winner_id=winner["id"],
                    error=str(e),
                    worker_id=getattr(self, "worker_id", 0),
                )
                # Mark as pending again to retry later
                with get_db() as db:
                    db.query(Winner).filter(Winner.id == winner["id"]).update(
                        {"refinement_status": "pending"}
                    )
                    db.commit()

            if single:
                break

            # Brief pause before claiming next winner
            await asyncio.sleep(1)

        log.info("refinement_loop_stopped", worker_id=getattr(self, "worker_id", 0))


async def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Ralph Trades V3 Engine")
    parser.add_argument(
        "--refine",
        action="store_true",
        help="Run refinement mode on pending winners",
    )
    parser.add_argument(
        "--refine-one",
        action="store_true",
        help="Refine one winner and exit",
    )
    args = parser.parse_args()

    configure_logging(level="INFO")

    # Register signal handlers
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    engine = RalphEngine()

    if args.refine or args.refine_one:
        await engine.run_refinement_loop(single=args.refine_one)
    else:
        await engine.run_loop()


if __name__ == "__main__":
    asyncio.run(main())
