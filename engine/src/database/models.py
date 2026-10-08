"""
Ralph Trades V3 - Database Models

SQLAlchemy ORM models for all tables.
"""

from datetime import datetime, date as DateObj
from typing import Optional
from uuid import UUID

from sqlalchemy import (
    String,
    Integer,
    BigInteger,
    Float,
    Boolean,
    DateTime,
    Date,
    Time,
    ForeignKey,
    Text,
    LargeBinary,
    ARRAY,
    Numeric,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    """Base class for all models."""

    pass


class Instrument(Base):
    """Tradeable instrument."""

    __tablename__ = "instruments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False)
    databento_symbol: Mapped[Optional[str]] = mapped_column(String)
    tick_size: Mapped[float] = mapped_column(Float, nullable=False)
    tick_value: Mapped[float] = mapped_column(Float, nullable=False)
    point_value: Mapped[float] = mapped_column(Float, nullable=False)
    fee: Mapped[float] = mapped_column(Float, nullable=False)
    slippage_ticks: Mapped[int] = mapped_column(Integer, nullable=False)
    slippage_pessimistic_ticks: Mapped[int] = mapped_column(Integer, nullable=False)
    family: Mapped[Optional[str]] = mapped_column(
        String
    )  # V3.15.1: e.g., 'indices', 'metals', 'energy', 'currencies', 'rates'
    tradovate_symbol: Mapped[Optional[str]] = mapped_column(String(20))  # V4.0
    default_regime: Mapped[Optional[str]] = mapped_column(String)
    description: Mapped[Optional[str]] = mapped_column(Text)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class StrategyType(Base):
    """Strategy type definition."""

    __tablename__ = "strategy_types"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    category: Mapped[Optional[str]] = mapped_column(String)
    parameter_schema: Mapped[dict] = mapped_column(JSONB, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Regime(Base):
    """Market regime classification."""

    __tablename__ = "regimes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    volatility_range: Mapped[Optional[str]] = mapped_column(String)
    trend_direction: Mapped[Optional[str]] = mapped_column(String)
    detection_rules: Mapped[Optional[dict]] = mapped_column(JSONB)
    color: Mapped[Optional[str]] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Run(Base):
    """Backtest run record."""

    __tablename__ = "runs"

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )

    # What was tested
    strategy_type_id: Mapped[str] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    parameters: Mapped[dict] = mapped_column(JSONB, nullable=False)
    parameter_hash: Mapped[str] = mapped_column(String, nullable=False)

    # Context
    regime_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("regimes.id"))
    backtest_start: Mapped[DateObj] = mapped_column(Date, nullable=False)
    backtest_end: Mapped[DateObj] = mapped_column(Date, nullable=False)
    run_timestamp: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    # Results
    net_profit: Mapped[Optional[float]] = mapped_column(Float)
    sharpe_ratio: Mapped[Optional[float]] = mapped_column(Float)
    sortino_ratio: Mapped[Optional[float]] = mapped_column(Float)
    max_drawdown: Mapped[Optional[float]] = mapped_column(Float)
    max_drawdown_pct: Mapped[Optional[float]] = mapped_column(Float)
    total_trades: Mapped[Optional[int]] = mapped_column(Integer)
    win_rate: Mapped[Optional[float]] = mapped_column(Float)
    avg_trade_value: Mapped[Optional[float]] = mapped_column(Float)
    profit_factor: Mapped[Optional[float]] = mapped_column(Float)

    # Outcome
    passed_filter: Mapped[bool] = mapped_column(Boolean, default=False)
    failure_reason: Mapped[Optional[str]] = mapped_column(Text)

    # Apex Evaluation Metrics
    apex_phase1_pr90: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase1_contracts: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase1_avg_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase2_pr90: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase2_contracts: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase2_avg_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_pr365: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_contracts: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_avg_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_best_phase: Mapped[Optional[int]] = mapped_column(Integer)
    apex_best_pr: Mapped[Optional[float]] = mapped_column(Float)
    apex_potential_score: Mapped[Optional[float]] = mapped_column(Float)

    # V3.4 Per-Phase Scoring
    phase1_score: Mapped[Optional[float]] = mapped_column(Float)
    phase2_score: Mapped[Optional[float]] = mapped_column(Float)
    phase3_score: Mapped[Optional[float]] = mapped_column(Float)
    optimization_score: Mapped[Optional[float]] = mapped_column(Float)
    dsr_confidence: Mapped[Optional[float]] = mapped_column(Float)
    metric_version: Mapped[Optional[str]] = mapped_column(String)  # session metric contract tag; NULL = legacy pre-#1712 scores
    phase_weights: Mapped[Optional[dict]] = mapped_column(JSONB)

    # V3.4 Additional Apex metrics for scoring
    apex_phase2_consistency_margin: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_consistency_margin: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_mini_cycles: Mapped[Optional[float]] = mapped_column(Float)

    # V3.4.1 Refinement tracking
    refinement_parent_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id")
    )
    is_refinement: Mapped[bool] = mapped_column(Boolean, default=False)

    # V3.5 Trading Calendar / Frequency Metrics
    tradeable_days_in_backtest: Mapped[Optional[int]] = mapped_column(Integer)
    trades_per_tradeable_day: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase1_tradeable_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase2_tradeable_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_phase3_tradeable_days: Mapped[Optional[float]] = mapped_column(Float)

    # V3.8 Timeframe Exploration
    base_timeframe: Mapped[Optional[str]] = mapped_column(String(10), default="1m")
    required_timeframes: Mapped[Optional[list]] = mapped_column(ARRAY(String))

    # V3.14 Fractional Contract Sizing
    contract_size: Mapped[Optional[float]] = mapped_column(Float, default=1.0)

    # V5.1 Dual-mode
    optimization_mode: Mapped[Optional[str]] = mapped_column(String(10))  # 'eval' or 'pa'

    # Research provenance (#1686).  The legacy backtest_start/backtest_end
    # fields remain for API compatibility; these fields are the exact bars and
    # identities used by the trial.  NULL is retained only for pre-migration
    # rows and must not be treated as compatible with a new optimizer state.
    evaluated_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    evaluated_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    train_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    train_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    holdout_boundary: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    holdout_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    dataset_hash: Mapped[Optional[str]] = mapped_column(String(64))
    dataset_manifest: Mapped[Optional[dict]] = mapped_column(JSONB)
    source_contract_policy: Mapped[Optional[str]] = mapped_column(String(100))
    code_revision: Mapped[Optional[str]] = mapped_column(String(128))
    fill_model_version: Mapped[Optional[str]] = mapped_column(String(100))
    calendar_version: Mapped[Optional[str]] = mapped_column(String(100))
    rule_version: Mapped[Optional[str]] = mapped_column(String(100))
    random_seed: Mapped[Optional[int]] = mapped_column(Integer)
    objective_identity: Mapped[Optional[str]] = mapped_column(String(64))
    trial_identity: Mapped[Optional[str]] = mapped_column(String(64))
    provenance: Mapped[Optional[dict]] = mapped_column(JSONB)

    # Metadata
    execution_time_ms: Mapped[Optional[int]] = mapped_column(Integer)
    engine_version: Mapped[str] = mapped_column(String, default="6.0.0")
    raw_results: Mapped[Optional[dict]] = mapped_column(JSONB)

    # Relationships
    strategy_type: Mapped["StrategyType"] = relationship()
    instrument: Mapped["Instrument"] = relationship()
    regime: Mapped["Regime"] = relationship()


class RunTradeArtifact(Base):
    """Checksummed gzip-json trade series for one research run (#1704)."""

    __tablename__ = "run_trade_artifacts"

    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id"), primary_key=True
    )
    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    codec: Mapped[str] = mapped_column(Text, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BanditWeight(Base):
    """Thompson Sampling weight for strategy selection."""

    __tablename__ = "bandit_weights"
    __table_args__ = (
        UniqueConstraint(
            "strategy_type_id",
            "instrument_id",
            "regime_id",
            "mode",
            name="uq_bandit_weights_cell",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_type_id: Mapped[str] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    regime_id: Mapped[int] = mapped_column(Integer, ForeignKey("regimes.id"))
    mode: Mapped[str] = mapped_column(String(10), default="eval", nullable=False)  # V5.1: 'eval' or 'pa'

    alpha: Mapped[float] = mapped_column(Float, default=1.0)
    beta: Mapped[float] = mapped_column(Float, default=1.0)

    total_trials: Mapped[int] = mapped_column(Integer, default=0)
    total_wins: Mapped[int] = mapped_column(Integer, default=0)

    last_updated: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class OptimizerState(Base):
    """Bayesian optimizer state checkpoint."""

    __tablename__ = "optimizer_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_type_id: Mapped[str] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    regime_id: Mapped[int] = mapped_column(Integer, ForeignKey("regimes.id"))
    mode: Mapped[str] = mapped_column(String(10), default="eval")  # V5.1: 'eval' or 'pa'
    # Research objective + source identity. NULL legacy checkpoints are
    # intentionally incompatible and are ignored by the loader.
    compatibility_key: Mapped[Optional[str]] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_worker_id: Mapped[Optional[str]] = mapped_column(String(64))
    seed: Mapped[Optional[int]] = mapped_column(BigInteger)

    model_pickle: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    observation_count: Mapped[int] = mapped_column(Integer, default=0)
    best_score: Mapped[Optional[float]] = mapped_column(Float)
    best_params: Mapped[Optional[dict]] = mapped_column(JSONB)
    exhausted: Mapped[bool] = mapped_column(Boolean, default=False)

    last_updated: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TrialClaim(Base):
    """Durable reservation for one versioned discovery trial."""

    __tablename__ = "trial_claims"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trial_identity: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_type_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument_id: Mapped[str] = mapped_column(String(32), nullable=False)
    regime_id: Mapped[Optional[int]] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(10), default="eval", nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PGUUID(as_uuid=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class RegimeHistory(Base):
    """Daily regime classification history."""

    __tablename__ = "regime_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[DateObj] = mapped_column(Date, nullable=False)
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    regime_id: Mapped[int] = mapped_column(Integer, ForeignKey("regimes.id"))

    atr_20d: Mapped[Optional[float]] = mapped_column(Float)
    atr_pct: Mapped[Optional[float]] = mapped_column(Float)
    adx_14d: Mapped[Optional[float]] = mapped_column(Float)
    price_vs_sma200: Mapped[Optional[float]] = mapped_column(Float)

    raw_features: Mapped[Optional[dict]] = mapped_column(JSONB)


class Winner(Base):
    """Winning strategy that passed all filters."""

    __tablename__ = "winners"

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("runs.id"))

    name: Mapped[Optional[str]] = mapped_column(String)  # Added via migration
    strategy_type_id: Mapped[Optional[str]] = mapped_column(String)
    instrument_id: Mapped[Optional[str]] = mapped_column(String)
    parameters: Mapped[Optional[dict]] = mapped_column(JSONB)

    net_profit: Mapped[Optional[float]] = mapped_column(Float)
    sharpe_ratio: Mapped[Optional[float]] = mapped_column(Float)
    deflated_sharpe: Mapped[Optional[float]] = mapped_column(Float)
    metric_version: Mapped[Optional[str]] = mapped_column(String)  # session metric contract tag; NULL = legacy pre-#1712 scores
    trials_at_discovery: Mapped[Optional[int]] = mapped_column(Integer)

    # Apex Metrics
    apex_phase: Mapped[Optional[int]] = mapped_column(Integer)
    apex_pass_rate: Mapped[Optional[float]] = mapped_column(Float)
    apex_contracts: Mapped[Optional[float]] = mapped_column(Float)
    apex_avg_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_potential_score: Mapped[Optional[float]] = mapped_column(Float)
    # V5.2.2: Discovery-side SL realism
    bar_range_realism_score: Mapped[Optional[float]] = mapped_column(Float)
    discovery_realism_penalty: Mapped[Optional[str]] = mapped_column(Text)

    # V3.5.1: Winner qualification metrics
    profit_factor: Mapped[Optional[float]] = mapped_column(Float)
    trades_per_tradeable_day: Mapped[Optional[float]] = mapped_column(Float)

    # V3.8 Timeframe Exploration
    base_timeframe: Mapped[Optional[str]] = mapped_column(String(10), default="1m")
    required_timeframes: Mapped[Optional[list]] = mapped_column(ARRAY(String))

    # V3.14 Fractional Contract Sizing
    contract_size: Mapped[Optional[float]] = mapped_column(Float, default=1.0)
    discovery_source: Mapped[Optional[str]] = mapped_column(String(50), default="live")

    status: Mapped[str] = mapped_column(String, default="discovered")

    # V3.4.1 Refinement status and sensitivity
    sensitivity_scores: Mapped[Optional[dict]] = mapped_column(JSONB)
    refinement_status: Mapped[str] = mapped_column(String, default="pending")
    refined_run_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id")
    )
    refined_improvement_pct: Mapped[Optional[float]] = mapped_column(Float)
    robustness_score: Mapped[Optional[float]] = mapped_column(Float)
    critical_params: Mapped[Optional[list]] = mapped_column(ARRAY(String))
    robustness_validated: Mapped[bool] = mapped_column(Boolean, default=False)
    robustness_queued_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    robustness_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # V5.1: Dual-mode winner classification
    winner_mode: Mapped[Optional[str]] = mapped_column(String(10))  # 'eval' or 'pa'

    # V4.0: Live trading
    live_enabled: Mapped[bool] = mapped_column(Boolean, default=False)

    ninja_script: Mapped[Optional[str]] = mapped_column(Text)

    notified_telegram: Mapped[bool] = mapped_column(Boolean, default=False)
    notified_sheets: Mapped[bool] = mapped_column(Boolean, default=False)
    sheets_row_id: Mapped[Optional[str]] = mapped_column(String)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    validated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    deployed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # Relationships
    run: Mapped["Run"] = relationship(foreign_keys=[run_id])
    refined_run: Mapped[Optional["Run"]] = relationship(foreign_keys=[refined_run_id])


class ResearchPaper(Base):
    """Research paper in knowledge base."""

    __tablename__ = "research_papers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    authors: Mapped[Optional[str]] = mapped_column(Text)
    source: Mapped[Optional[str]] = mapped_column(String)
    url: Mapped[Optional[str]] = mapped_column(Text)
    abstract: Mapped[Optional[str]] = mapped_column(Text)
    full_text: Mapped[Optional[str]] = mapped_column(Text)

    summary: Mapped[Optional[str]] = mapped_column(Text)
    extracted_strategies: Mapped[Optional[dict]] = mapped_column(JSONB)
    relevance_score: Mapped[Optional[float]] = mapped_column(Float)

    fetched_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    analyzed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False)


class StrategyIdea(Base):
    """Strategy idea extracted from research."""

    __tablename__ = "strategy_ideas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    source_paper_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("research_papers.id")
    )

    logic_pseudocode: Mapped[Optional[str]] = mapped_column(Text)
    entry_rules: Mapped[Optional[str]] = mapped_column(Text)
    exit_rules: Mapped[Optional[str]] = mapped_column(Text)
    suitable_instruments: Mapped[Optional[list]] = mapped_column(ARRAY(String))

    estimated_complexity: Mapped[Optional[str]] = mapped_column(String)
    parameter_suggestions: Mapped[Optional[dict]] = mapped_column(JSONB)

    implemented: Mapped[bool] = mapped_column(Boolean, default=False)
    strategy_type_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    implementation_notes: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SpaceExhaustion(Base):
    """Track exploration progress for strategy/instrument/regime combos."""

    __tablename__ = "space_exhaustion"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_type_id: Mapped[str] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    regime_id: Mapped[int] = mapped_column(Integer, ForeignKey("regimes.id"))

    total_possible: Mapped[Optional[int]] = mapped_column(Integer)
    total_tested: Mapped[int] = mapped_column(Integer, default=0)
    coverage_pct: Mapped[float] = mapped_column(Float, default=0)
    exhausted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class GlobalStat(Base):
    """Global engine statistics for DSR calculation."""

    __tablename__ = "global_stats"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value_int: Mapped[Optional[int]] = mapped_column(Integer)
    value_float: Mapped[Optional[float]] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


# ============================================================================
# V4.0: Performance Monitoring
# ============================================================================


class WinnerPerformance(Base):
    """Daily performance tracking for live-enabled winners."""

    __tablename__ = "winner_performance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    winner_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("winners.id"), nullable=False
    )
    eval_date: Mapped[DateObj] = mapped_column(Date, nullable=False)

    current_net_profit: Mapped[Optional[float]] = mapped_column(Numeric)
    current_sharpe: Mapped[Optional[float]] = mapped_column(Numeric)
    current_profit_factor: Mapped[Optional[float]] = mapped_column(Numeric)
    current_max_drawdown: Mapped[Optional[float]] = mapped_column(Numeric)
    current_win_rate: Mapped[Optional[float]] = mapped_column(Numeric)
    current_total_trades: Mapped[Optional[int]] = mapped_column(Integer)

    current_p1_pass_rate: Mapped[Optional[float]] = mapped_column(Numeric)
    current_p2_pass_rate: Mapped[Optional[float]] = mapped_column(Numeric)
    current_p3_pass_rate: Mapped[Optional[float]] = mapped_column(Numeric)
    current_apex_score: Mapped[Optional[float]] = mapped_column(Numeric)

    profit_delta: Mapped[Optional[float]] = mapped_column(Numeric)
    sharpe_delta: Mapped[Optional[float]] = mapped_column(Numeric)
    apex_score_delta: Mapped[Optional[float]] = mapped_column(Numeric)

    degradation_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    degradation_reason: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ============================================================================
# V4.0: Live Trading
# ============================================================================


class SimAccount(Base):
    """Tradovate SIM account for live trading."""

    __tablename__ = "sim_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    tradovate_account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    environment: Mapped[str] = mapped_column(String(10), default="demo")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    balance: Mapped[Optional[float]] = mapped_column(Numeric, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class LiveStrategyModel(Base):
    """Strategy enabled for live trading on a sim account."""

    __tablename__ = "live_strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    winner_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("winners.id"), nullable=False
    )
    sim_account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sim_accounts.id"), nullable=False
    )

    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    contract_size: Mapped[Optional[float]] = mapped_column(Numeric, default=1.0)
    max_positions: Mapped[int] = mapped_column(Integer, default=1)

    session_start: Mapped[Optional[datetime]] = mapped_column(Time)
    session_end: Mapped[Optional[datetime]] = mapped_column(Time)
    trading_days: Mapped[str] = mapped_column(
        String(20), default="Mon,Tue,Wed,Thu,Fri"
    )

    daily_loss_limit: Mapped[Optional[float]] = mapped_column(Numeric, default=None)
    max_drawdown: Mapped[Optional[float]] = mapped_column(Numeric, default=None)

    current_position: Mapped[int] = mapped_column(Integer, default=0)
    daily_pnl: Mapped[Optional[float]] = mapped_column(Numeric, default=0)
    total_pnl: Mapped[Optional[float]] = mapped_column(Numeric, default=0)
    last_signal_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_trade_date: Mapped[Optional[DateObj]] = mapped_column(Date)

    # V4.1.44 (issue #313): Per-strategy entry-timing A/B flag.
    # 'signal_close' (DEFAULT) preserves V4.1.43 behavior verbatim — order
    # submitted at the signal bar's close. 'next_bar_open' defers the order
    # until the next bar prints in the live md_feed, matching backtest
    # semantics (engine/src/backtest/vectorized.py:185 enters at next bar's
    # open). Migration scripts/migrate_v4-1-44_entry_timing_mode.sql guards
    # the column with NOT NULL + CHECK (entry_timing_mode IN
    # ('signal_close', 'next_bar_open')) so a NULL or unknown value can never
    # reach the executor's branch.
    entry_timing_mode: Mapped[str] = mapped_column(
        String, nullable=False, server_default="signal_close", default="signal_close"
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    winner: Mapped["Winner"] = relationship()
    sim_account: Mapped["SimAccount"] = relationship()


class LiveOrder(Base):
    """Order placed by the live trading system."""

    __tablename__ = "live_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    live_strategy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("live_strategies.id"), nullable=False
    )
    tradovate_order_id: Mapped[Optional[int]] = mapped_column(Integer)

    contract_symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    order_type: Mapped[str] = mapped_column(String(20), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Optional[float]] = mapped_column(Numeric)
    stop_price: Mapped[Optional[float]] = mapped_column(Numeric)

    status: Mapped[str] = mapped_column(String(20), default="Pending")
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0)
    avg_fill_price: Mapped[Optional[float]] = mapped_column(Numeric)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    filled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    signal_reason: Mapped[Optional[str]] = mapped_column(Text)
    error_message: Mapped[Optional[str]] = mapped_column(Text)

    # v5.2.3 / issue #320: per-fill snapshot of the strategy's entry_timing_mode
    # at the moment the order was created. Immutable after INSERT — the A/B
    # report (scripts/entry_timing_ab_report.py) groups by this column instead
    # of the mutable live_strategies.entry_timing_mode so a mid-window flip
    # does not silently re-attribute historical fills to the new mode. NULL on
    # legacy rows pre-migration (backfilled to 'signal_close' by
    # engine/migrations/v5.2.3_entry_timing_mode_per_fill.sql).
    entry_timing_mode: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # v5.2.9 / issue #1583: immutable effective broker account captured when
    # the order is created. NULL identifies a legacy pre-migration row.
    effective_account: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # v5.2.11 / issue #1653: exact link to the immutable candidate receipt.
    # NULL remains legal for legacy rows and candidates whose evidence build
    # failed; observability must never block an entry order.
    decision_fingerprint: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )


class LivePosition(Base):
    """Active or historical position from live trading."""

    __tablename__ = "live_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    live_strategy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("live_strategies.id"), nullable=False
    )

    contract_symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    avg_entry_price: Mapped[float] = mapped_column(Numeric, nullable=False)
    current_price: Mapped[Optional[float]] = mapped_column(Numeric)
    unrealized_pnl: Mapped[Optional[float]] = mapped_column(Numeric, default=0)

    # V4.1.25 (issue #141): TEXT to hold CrossTrade UUID order IDs (32-char hex).
    stop_order_id: Mapped[Optional[str]] = mapped_column(String)
    take_profit_order_id: Mapped[Optional[str]] = mapped_column(String)

    opened_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    realized_pnl: Mapped[Optional[float]] = mapped_column(Numeric)

    # v5.2.9 / issue #1583: immutable effective broker account captured when
    # the position is created. NULL identifies a legacy pre-migration row.
    effective_account: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class LiveFill(Base):
    """Fill event from a live order."""

    __tablename__ = "live_fills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    live_order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("live_orders.id"), nullable=False
    )
    tradovate_fill_id: Mapped[Optional[int]] = mapped_column(Integer)

    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[float] = mapped_column(Numeric, nullable=False)
    fee: Mapped[Optional[float]] = mapped_column(Numeric, default=0)

    filled_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # #2064: receipt identity behind the partial unique index
    # uq_live_fills_receipt_key. NULL on pre-#2064 rows.
    receipt_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
