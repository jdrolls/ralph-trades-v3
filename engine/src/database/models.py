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
    Float,
    Boolean,
    DateTime,
    Date,
    ForeignKey,
    Text,
    LargeBinary,
    ARRAY,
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

    # Metadata
    execution_time_ms: Mapped[Optional[int]] = mapped_column(Integer)
    engine_version: Mapped[str] = mapped_column(String, default="3.0.0")
    raw_results: Mapped[Optional[dict]] = mapped_column(JSONB)

    # Relationships
    strategy_type: Mapped["StrategyType"] = relationship()
    instrument: Mapped["Instrument"] = relationship()
    regime: Mapped["Regime"] = relationship()


class BanditWeight(Base):
    """Thompson Sampling weight for strategy selection."""

    __tablename__ = "bandit_weights"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_type_id: Mapped[str] = mapped_column(
        String, ForeignKey("strategy_types.id")
    )
    instrument_id: Mapped[str] = mapped_column(String, ForeignKey("instruments.id"))
    regime_id: Mapped[int] = mapped_column(Integer, ForeignKey("regimes.id"))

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

    model_pickle: Mapped[Optional[bytes]] = mapped_column(LargeBinary)
    observation_count: Mapped[int] = mapped_column(Integer, default=0)
    best_score: Mapped[Optional[float]] = mapped_column(Float)
    best_params: Mapped[Optional[dict]] = mapped_column(JSONB)
    exhausted: Mapped[bool] = mapped_column(Boolean, default=False)

    last_updated: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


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
    trials_at_discovery: Mapped[Optional[int]] = mapped_column(Integer)

    # Apex Metrics
    apex_phase: Mapped[Optional[int]] = mapped_column(Integer)
    apex_pass_rate: Mapped[Optional[float]] = mapped_column(Float)
    apex_contracts: Mapped[Optional[float]] = mapped_column(Float)
    apex_avg_days: Mapped[Optional[float]] = mapped_column(Float)
    apex_potential_score: Mapped[Optional[float]] = mapped_column(Float)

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
