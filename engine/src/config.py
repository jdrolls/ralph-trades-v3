"""
Ralph Trades V3 - Configuration Module

Loads settings from environment variables with validation.
"""

import os
from typing import Literal

from pydantic_settings import BaseSettings
from pydantic import Field, field_validator
from functools import lru_cache

# #2141: copy-episode timing knobs. One day is far beyond any copier lag or
# reconnect window and keeps every value safely inside ``timedelta``.
COPY_EPISODE_SECONDS_MAX = 86400.0
_COPY_EPISODE_SECONDS_DEFAULTS = {
    "ralph_copy_episode_exit_debounce_seconds": 5.0,
    "ralph_copy_episode_late_exit_tolerance_seconds": 120.0,
    "ralph_copy_episode_follower_flat_confirm_seconds": 30.0,
}


def bounded_copy_episode_seconds(value, default: float) -> float:
    """Garbage/bool/non-finite/negative -> ``default``; finite -> [0, max]."""
    import math

    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return min(parsed, COPY_EPISODE_SECONDS_MAX)


class Settings(BaseSettings):
    """Application settings loaded from environment."""

    # Database
    postgres_host: str = Field(default="localhost")
    postgres_port: int = Field(default=5432)
    postgres_db: str = Field(default="ralph")
    postgres_user: str = Field(default="ralph")
    postgres_password: str = Field(default="")

    @property
    def database_url(self) -> str:
        return f"postgresql://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def async_database_url(self) -> str:
        return f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    # DataBento (DEPRECATED - V3.6.2 uses NinjaTrader exports instead)
    # Kept for backwards compatibility but no longer required
    databento_api_key: str = Field(default="")

    # Engine settings
    engine_backtest_days: int = Field(default=365)
    engine_min_trades: int = Field(default=20)
    engine_min_sharpe: float = Field(default=1.5)
    engine_min_profit_factor: float = Field(default=1.5)

    # V3.5.1: Winner qualification thresholds
    # V3.11.1: Lowered PF threshold from 1.2 to 1.05 to allow strategies with
    # excellent Apex phase pass rates but marginally profitable backtests
    winner_min_profit_factor: float = Field(default=1.05)
    winner_min_trades_per_day: float = Field(default=0.5)

    # V3.4.3: Parallel performance settings
    ralph_workers: int = Field(default=12, description="Number of parallel workers")
    # V5.1: Dual-mode worker allocation
    ralph_eval_workers: int = Field(default=5, description="Default eval discovery workers")
    ralph_pa_workers: int = Field(default=7, description="Default PA discovery workers")
    ralph_blas_threads: int = Field(
        default=1,
        validation_alias="RALPH_BLAS_THREADS",
        description="BLAS/OpenMP/Numba threads per discovery worker process",
    )
    ralph_trial_lease_minutes: int = Field(default=60, description="Discovery trial claim lease")

    # V5.1.3: Memory-aware worker scaling
    ralph_memory_budget_gb: float = Field(default=24.0, description="Memory budget for all workers in GB (should be < MemoryMax)")
    ralph_memory_high_watermark: float = Field(default=0.80, description="Shed workers above this fraction of budget")
    ralph_memory_low_watermark: float = Field(default=0.60, description="Spawn workers below this fraction of budget (sustained)")
    ralph_worker_spawn_delay: float = Field(default=3.0, description="Seconds between spawning workers at startup")
    ralph_tiered_eval: bool = Field(
        default=True, description="Enable tiered evaluation"
    )
    ralph_quick_filter_sharpe: float = Field(
        default=0.5, description="Quick filter Sharpe threshold"
    )
    ralph_robust_filter_sharpe: float = Field(
        default=1.0, description="Robust filter Sharpe threshold"
    )
    ralph_loop_sleep_ms: int = Field(
        default=10, description="Sleep between iterations (ms)"
    )
    # #564: stale-fill round-trip detector. A booked round-trip whose realized
    # move magnitude exceeds the strategy's own widest bracket leg by more than
    # this multiple is physically impossible under correct fills (the 2026-06-10
    # GC 15:01 stale-fill phantom: 45.5pt realized move vs a 13.9pt TP bracket =
    # 3.3x). #570 (v2) drops the default 2.5 -> 1.5 now that two prior false-positive
    # sources are closed: the exit-kind gate (the detector only fires on bracket
    # TP/SL exits, never on market flattens that can legitimately exceed the
    # bracket) and the frame-consistent compare (entry vs exit resolved into a
    # single frame via live_positions.entry_v0_mark, so a normal gold round-trip's
    # ~25pt `.v.0` basis offset no longer registers as a spurious move). At 1.5 the
    # 243 live-funded phantom (45.5pt vs 13.9pt = 3.3x) still fires while wide-
    # bracket bench phantoms (259-class) are caught by the absolute cap below.
    # Observe-only: marks live_positions.entry_suspect and emits a loud alarm; it
    # never blocks a trade or rewrites P&L. Mirror the _DEFAULT_STALE_FILL_MOVE_MULT
    # fallback in executor.py if you change this.
    ralph_stale_fill_move_mult: float = Field(
        default=1.5,
        description="Flag a bracket round-trip suspect when frame-consistent |exit-entry| > this * max(tp,sl) bracket distance",
    )
    # #570 (M2, Forge): absolute per-contract dollar cap as a SECOND OR-gate on the
    # stale-fill detector, so a wide-bracket strategy (e.g. 259: tp=250 ticks=25pt
    # -> a 1.5x ratio threshold of 37.5pt) cannot hide a ~30pt (~$3k) phantom under
    # the ratio. Fires only when the frame-consistent realized move BOTH exceeds
    # this dollar cap (per contract) AND exceeds the bracket distance — so a legit
    # at-bracket exit on an even wider bracket (move ~= bracket) is never flagged.
    # $2800 sits above the widest legit Ralph bracket dollar move (259 TP = 25pt x
    # $100 = $2500) and below the ~$3k phantom class. 0.0 disables the cap. Mirror
    # _DEFAULT_STALE_FILL_ABS_MOVE_CAP_USD in executor.py if you change this.
    ralph_stale_fill_abs_move_cap_usd: float = Field(
        default=2800.0,
        description="Second OR-gate: flag a bracket round-trip when per-contract |move| dollars exceed this AND exceed the bracket (0 disables)",
    )
    # #837: bracket-scaled ceiling on how far the market may run IN THE SIGNAL'S
    # FAVOR (measured from the signal bar's close) before a stale / catch-up
    # entry is REJECTED at signal time. The 30-min staleness window (executor.py)
    # let the executor market-enter on a signal whose bar closed up to ~25 min
    # ago; the backtest entered at opens[i+1] immediately, so a run-away momentum
    # signal filled far from the assumed price (adverse selection). We reject when
    # the favorable adverse move exceeds min(this*sl_ticks, tp_ticks/2). Scaling
    # to the bracket preserves gap catch-up for slow, wide-bracket strategies
    # while clamping fast tight-bracket ones. 0 disables the gate. Mirror
    # _DEFAULT_STALE_SIGNAL_MOVE_K in executor.py if you change this.
    ralph_stale_signal_move_k: float = Field(
        default=0.5,
        description="#837: reject a stale/catch-up entry when the market has run in the signal's favor > min(this*sl_ticks, tp_ticks/2) ticks from the signal bar's close (0 disables)",
    )

    # #571 Ask #2 (stale-fill PREVENTION, NT data-health). Observe-only stale-tick
    # detector: the NT sim-master exports a per-instrument market-data liveness
    # heartbeat (last_tick_utc) via /tick_heartbeat -> nt_tick_heartbeats; the
    # executor compares the NT tick age against its OWN live IBKR bar freshness and
    # fires a stale_tick_suspect alarm when NT is frozen while IBKR is live. This is
    # DETECTION + ALARM only — entry-gating is a deferred follow-up ("only later
    # gates entries once the alarm has proven itself"). Fail-safe: a MISSING
    # heartbeat is UNKNOWN (never stale), so an empty table before the NT addon is
    # deployed produces ZERO alarms.
    ralph_stale_tick_detection_enabled: bool = Field(
        default=True,
        description="#571: enable the observe-only stale-tick detector (NT tick-clock frozen while IBKR live -> stale_tick_suspect alarm). Detection/alarm only; no entry-gating.",
    )
    ralph_stale_tick_nt_threshold_seconds: float = Field(
        default=60.0,
        description="#571: fire stale_tick_suspect when the NT master's last tick for an instrument is older than this (seconds) while the IBKR feed for it is live",
    )
    ralph_stale_tick_ibkr_fresh_max_age_seconds: float = Field(
        default=60.0,
        description="#571: the IBKR reference bar must be younger than this (seconds) to attribute an NT freeze — else IBKR may itself be quiet/halted and we cannot blame NT",
    )
    ralph_stale_tick_entry_gate_enabled: bool = Field(
        default=True,
        description="#904/#1437/#2140: ARMED entry gate; skip new entries whose traded NT contract is a PERSISTED stale_tick_suspect and whose root is in ralph_stale_tick_entry_gate_roots OR whose NT clock is a sustained freeze (ralph_stale_tick_entry_gate_sustained_freeze_seconds). Missing heartbeat / unresolved contract remains UNKNOWN and never gates; exits and flattens are never gated (the gate is only reachable from the flat-position entry path).",
    )
    ralph_stale_tick_entry_gate_roots: str = Field(
        default="GC,MGC",
        description=(
            "#1437: comma-separated roots the ARMED entry gate may block; empty or '*' = fleet-wide. "
            "Metals-only by default from the 2026-07-23→08-10 soak: gold's NT tick clock was frozen for "
            "most of RTH on 5 of 12 sessions (max age 4h02m) — the incident class that blew the Tradeify "
            "account — while every other root's suspect minutes collapse to two anomalous all-fleet days. "
            "Out-of-scope roots stay observe-only and log stale_tick_entry_gate_would_block on each entry "
            "they WOULD have blocked, so widening the scope is decided on a per-entry rate, not a per-probe one. "
            "#2140: an out-of-scope root IS gated once its suspect's NT clock is a sustained freeze — see "
            "ralph_stale_tick_entry_gate_sustained_freeze_seconds."
        ),
    )
    ralph_stale_tick_entry_gate_sustained_freeze_seconds: float = Field(
        default=900.0,
        description=(
            "#2140: the ARMED entry gate blocks ANY root (not just ralph_stale_tick_entry_gate_roots) when "
            "the persisted suspect's NT last tick is at least this old and its mode is not 'intermittent'. "
            "Per-entry evidence 2026-09-28→10-08 (ralph-live journal): every out-of-scope "
            "stale_tick_entry_gate_would_block was either <=600s old (thin-contract gaps — the #1437 false-block "
            "worry, which stays observe-only) or >3,600s old (the NT feed frozen fleet-wide; 2026-10-08 NG/ZB "
            "copier sources filled at a 5h-frozen price and the Apex Copier copied wrong absolute brackets to "
            "the prop followers). 900s sits in that empty band and matches the longest isolated thin-contract "
            "overnight gaps seen (NG/QM/ZB ~15-21 min). Age, not mode, is the signal: a real freeze flips to "
            "mode=unknown mid-run and a healthy thin contract reads mode=frozen at 63s. <=0 disables (metals-only)."
        ),
    )
    ralph_stale_tick_persistence_probes: int = Field(
        default=2,
        description="#571: require this many consecutive stale-tick detector probes for a root before sending the observe-only Telegram alert",
    )

    # #1323: right-edge-labelled HTF signals are already known at their 1m
    # label, so enter on that bar's open rather than one bar later. This is a
    # kill-switch for re-pricing non-1m single-timeframe backtests.
    htf_entry_index_fix: bool = Field(
        default=True,
        validation_alias="RALPH_HTF_ENTRY_INDEX_FIX",
    )
    ralph_trading_day_entries: bool = Field(
        default=False,
        description=(
            "#1388: allow entries during the 18:00-23:59 ET Globex reopen (the next "
            "CME trading day) instead of blocking them as 'after the calendar-day "
            "close'. OFF until the parity panel is reviewed and the ~28k winner "
            "population + 90 live-seat execution_verify baselines are re-scored."
        ),
        validation_alias="RALPH_TRADING_DAY_ENTRIES",
    )

    # V3.8: Timeframe exploration
    ralph_timeframe_exploration: bool = Field(
        default=True, description="Enable timeframe as hyperparameter"
    )
    ralph_exploration_timeframes: str = Field(
        default="1m,5m,15m", description="Comma-separated list of timeframes to explore"
    )

    # V3.8.1: Phase weight configuration
    # Weights control optimization priority. Higher weight = more emphasis on that phase.
    # Example: To prioritize Phase 2, set RALPH_PHASE2_WEIGHT=0.6
    ralph_phase1_weight: float = Field(
        default=0.33, description="Phase 1 (Sprint) weight in optimization score"
    )
    ralph_phase2_weight: float = Field(
        default=0.33, description="Phase 2 (PA Builder) weight in optimization score"
    )
    ralph_phase3_weight: float = Field(
        default=0.34, description="Phase 3 (Income) weight in optimization score"
    )

    # V3.11: Exploration/Exploitation Balance
    # These settings address the rich-get-richer exploitation bias
    ralph_exploration_epsilon: float = Field(
        default=0.15,
        description="Epsilon-greedy exploration rate (0.15 = 15% random exploration)",
    )
    ralph_min_trials_per_strategy: int = Field(
        default=200,
        description="Minimum trials per strategy before Thompson Sampling dominates",
    )
    ralph_min_trials_per_pair: int = Field(
        default=30,
        description="V5.1: Minimum trials per strategy-instrument pair per mode before TS (30 = 10 random + 20 Bayesian-guided)",
    )
    ralph_min_trials_per_instrument: int = Field(
        default=375,
        description="V4.0.2: Minimum total trials per instrument before uniform random selection resumes (375 = 25 per-pair × 15 strategies)",
    )
    ralph_phase_gate_threshold: float = Field(
        default=0.30,
        description="Minimum Phase 2/3 pass rate for score gating (0.30 = 30%)",
    )
    ralph_consistency_penalty_enabled: bool = Field(
        default=True,
        description="Enable consistency penalty for Phase 1 strategies that can't pass Phase 2",
    )
    ralph_realism_threshold: float = Field(
        default=0.5,
        description="SL realism filter threshold (sl_ticks / median_bar_range_in_ticks). Below this, apex_potential_score gets derated 0.5x at discovery time. Issue #314.",
    )
    ralph_use_ucb_acquisition: bool = Field(
        default=True,
        description="Use UCB/LCB acquisition instead of EI for more exploration",
    )
    ralph_ucb_kappa: float = Field(
        default=2.576,
        description="UCB exploration parameter (higher = more exploration, 2.576 = 99% CI)",
    )
    ralph_use_hierarchical_bandit: bool = Field(
        default=False,
        description="Use HierarchicalThompsonSampler for transfer learning across instruments",
    )
    ralph_hierarchical_prior_weight: float = Field(
        default=0.3,
        description="Weight for strategy-level prior in hierarchical bandit (0-1)",
    )

    # Issue #838 (H12): live->discovery feedback. A graduated arm that fails live
    # (degradation / exec-verify fail / blowout) increments its Beta failure mass
    # by this many pseudo-counts. "Hard" but bounded: a live failure is a much
    # stronger real-world signal than one backtest pass (which adds +1.0 alpha),
    # so ~5 backtest-equivalents of failure mass meaningfully counteracts an arm
    # inflated by the biased in-sample backtest without swamping the posterior.
    ralph_live_failure_beta_penalty: float = Field(
        default=5.0,
        description="Issue #838: Beta pseudo-counts added to a graduated bandit arm on a live-failure verdict (degradation). Larger than a single backtest reward, but bounded so it does not swamp the posterior.",
    )

    # V3.15.1: Walk-Forward Validation
    # After a candidate passes all quality gates, re-run backtest on unseen data.
    # If OOS profit factor is below threshold, reject winner as overfitted.
    ralph_wfv_enabled: bool = Field(
        default=True,
        description="Enable walk-forward validation before saving winners",
    )
    ralph_wfv_train_pct: float = Field(
        default=0.75,
        description="Fraction of data used for training (rest is out-of-sample)",
    )
    ralph_wfv_oos_min_pf: float = Field(
        default=0.8,
        description="Minimum OOS profit factor to accept winner (lenient: strategy can degrade but must stay profitable)",
    )
    # C2/#828: Leakage fix. When True, the final (1 - train_pct) slice of data is
    # held out of the optimizer's objective (the discovery-loop backtest that feeds
    # optimizer.record + winner metrics is truncated to the training window), so
    # WFV validates on data the optimizer never selected on — a genuine OOS gate.
    # Set False to restore pre-#828 full-window selection (leaky WFV).
    ralph_wfv_exclude_holdout_from_selection: bool = Field(
        default=True,
        description="C2/#828: hold the WFV OOS window out of the optimizer's objective",
    )
    # C2/#828: Fail-closed error-rate alarm. Every WFV error path now REJECTS
    # (fail-closed) instead of the old silent `return True`. If more than this
    # fraction of WFV evaluations fail-close on ERROR/uncomputable conditions
    # (not benign verdicts), emit a loud systemic-break alarm. Mirrors
    # edge_validate's ERROR_DEFER_ALARM_FRACTION.
    ralph_wfv_error_defer_alarm_fraction: float = Field(
        default=0.25,
        description="C2/#828: WFV error-reject fraction that triggers a systemic-break alarm",
    )
    ralph_wfv_error_alarm_min_sample: int = Field(
        default=20,
        description="C2/#828: minimum WFV evaluations before the error-reject alarm can fire",
    )

    # Issue #833: DSR multiplicity gate (H7).
    # The DSR was decorative: a confidence multiplier floored at 0.3, computed
    # against the GLOBAL trial counter (√(2·ln N) ≈ 5 expected max null Sharpe),
    # so it saturated at the floor for every candidate and had zero selective
    # power. This flag arms a REAL rejection gate: winner insertion requires the
    # deflated Sharpe (observed − expected-max-under-null) > 0, with n_trials
    # scoped to the SEARCH CELL (strategy × instrument × regime) rather than the
    # global counter. Default OFF for staged rollout — arm deliberately once the
    # dsr_confidence / deflated_sharpe distributions are confirmed on the box.
    ralph_dsr_gate_enabled: bool = Field(
        default=False,
        description="Reject winners whose cell-scoped deflated Sharpe <= 0 (multiplicity correction, issue #833). Default OFF for staged rollout.",
    )

    # V3.14: Fractional Contract Sizing
    ralph_contract_size_exploration: bool = Field(
        default=True,
        description="Enable contract_size as Bayesian hyperparameter",
    )
    ralph_contract_sizes: str = Field(
        default="0.1,0.2,0.5,1.0,2.0",
        description="Comma-separated contract sizes to explore (0.1 = 1 micro)",
    )

    # V5.0: Apex 4.0 Scoring
    ralph_apex_account_size: int = Field(
        default=50000, description="Target Apex account size for V5.1 scoring"
    )
    ralph_apex_drawdown_type: str = Field(
        default="eod", description="Drawdown type: 'intraday' or 'eod'"
    )
    ralph_v5_edge_weight: float = Field(
        default=0.60, description="Market edge weight in v5 score"
    )
    ralph_v5_pa_weight: float = Field(
        default=0.30, description="PA sustainability weight in v5 score"
    )
    ralph_v5_eval_weight: float = Field(
        default=0.10, description="Eval ease weight in v5 score"
    )
    ralph_pa_sim_days: int = Field(
        default=180, description="Days to simulate PA sustainability"
    )
    ralph_min_pa_survival: float = Field(
        default=0.05, description="V5.1: Min PA 90-day survival rate for PA winners (low to start, tighten after data)"
    )
    ralph_min_pa_payouts: float = Field(
        default=0.5, description="V5.1: Min avg payout cycles for PA winners"
    )
    ralph_min_pa_extraction_ev: float = Field(
        default=500.0, description="V5.1: Min dollar extraction EV for PA winners"
    )
    # V5.1: Eval winner thresholds
    ralph_eval_min_pass_rate: float = Field(
        default=0.70, description="V5.1: Min eval pass rate for eval winners"
    )
    ralph_eval_min_sharpe: float = Field(
        default=1.0, description="V5.1: Min Sharpe ratio for eval winners"
    )
    # V5.1: Burn-in Bayesian ramp-up
    ralph_burnin_random_runs: int = Field(
        default=10, description="V5.1: Pure random parameter runs before Bayesian kicks in per pair per mode"
    )

    # V4.0: Tradovate API
    tradovate_username: str = Field(default="")
    tradovate_password: str = Field(default="")
    tradovate_app_id: str = Field(default="RalphV4")
    tradovate_app_version: str = Field(default="1.0.0")
    tradovate_cid: str = Field(default="")
    tradovate_secret: str = Field(default="")
    tradovate_environment: str = Field(default="demo")

    # V4.0: Data Refresh
    ralph_data_refresh_enabled: bool = Field(default=True)
    ralph_data_refresh_time: str = Field(default="18:00")
    ralph_data_backfill_days: int = Field(default=365)

    # #2022: retained for startup/reload and broker-snapshot telemetry compatibility.
    # This former breaker arm is deprecated: it enables observed would-block
    # diagnostics only and cannot veto a configured entry.
    ralph_firm_floor_snapshot_breaker_enabled: bool = Field(default=False)
    # Snapshot telemetry freshness threshold. Keep 900s: changing it would alter
    # the existing operator alarm threshold, not merely retire entry vetoes.
    ralph_firm_floor_snapshot_max_age_seconds: float = Field(default=900.0)

    # #2151: the DLL decides on the IBKR .v.0 mark (GOTCHAS #127). While an
    # open-market instrument's latest COMPLETED 1m bar is older than this, the
    # mark is stale: it is flagged ``dll_mark_stale``, the unrealized P&L takes
    # the worse of the stale IBKR mark and a fresh exact-contract NT quote, and
    # (when the block flag is on) the seat refuses NEW entries until a fresh bar
    # arrives. Exits are never gated. Every instrument prints a bar every open
    # minute (gaps = maintenance halts / grain break only), so 300s has no
    # false-positive history. Must be > 0; garbage/non-finite/<=0 -> 300.
    ralph_dll_mark_max_age_seconds: float = Field(default=300.0)
    ralph_dll_mark_stale_entry_block_enabled: bool = Field(default=True)

    # V4.0: Performance Monitoring
    ralph_winner_reeval_enabled: bool = Field(default=True)
    ralph_degradation_profit_threshold: float = Field(default=0.5)
    ralph_degradation_sharpe_threshold: float = Field(default=0.5)
    ralph_degradation_auto_disable: bool = Field(default=False)
    # H10 / #836: hard-degradation kill-switch. The auto-disable path
    # (gated by ralph_degradation_auto_disable above, DEFAULT FALSE / inert) only
    # fires when the daily re-backtest is SEVERELY degraded — far past the
    # observe-only flag threshold — so it cannot kill a live seat on ordinary
    # noise. A seat is hard-degraded when the re-backtest, over at least
    # ralph_hard_degradation_min_trades trades, shows EITHER net profit collapsed
    # below ralph_hard_degradation_profit_ratio of original, OR Sharpe at/below
    # ralph_hard_degradation_sharpe_floor, OR Apex score below
    # ralph_hard_degradation_apex_ratio of original. When
    # ralph_hard_degradation_require_persistence is True (default) the seat must
    # ALSO have carried the observe-only degradation_flag on the prior eval, so a
    # single anomalous re-backtest never triggers a kill. Arming is a two-step,
    # deliberate cutover: flip ralph_degradation_auto_disable to True (never done
    # here). Mirrors the L3 monitor's staged l3_monitor_autodemote_enabled flag.
    ralph_hard_degradation_profit_ratio: float = Field(default=0.25)
    ralph_hard_degradation_sharpe_floor: float = Field(default=0.0)
    ralph_hard_degradation_apex_ratio: float = Field(default=0.5)
    ralph_hard_degradation_min_trades: int = Field(default=20)
    ralph_hard_degradation_require_persistence: bool = Field(default=True)

    # #878: Comparable-data guard for winner_reeval degradation.
    # The degradation check compares ABSOLUTE metrics (net profit, Apex score) of a
    # current re-backtest to the winner's full-history discovery original. That
    # comparison is only valid when the current re-backtest spans a window
    # comparable in LENGTH to the original discovery window. Where the box caches
    # only a thin slice (ralph-live holds ~4 days, #813), the current absolute net
    # profit is a fraction of the original purely as a data-window artifact —
    # profit_ratio≈0 for essentially every winner (100% false-positive degradation).
    # When the current re-backtest's calendar-day span is below this fraction of the
    # original discovery window, the row is marked ``insufficient_comparable_data``:
    # degradation_flag stays FALSE, hard-degradation is forced OFF (so arming
    # auto-disable can never mass-kill on thin data), and the transition Telegram +
    # bandit live-feedback contribution are suppressed. Default 0.9 is deliberately
    # conservative (favors suppression = safety); a box with full stitched history
    # re-backtests a window >= the original, so the guard is a pass-through there.
    ralph_reeval_min_comparable_ratio: float = Field(default=0.9)

    # CrossTrade API (replaces Tradovate for order execution)
    crosstrade_secret_key: str = Field(default="")
    crosstrade_webhook_url: str = Field(default="")
    ralph_live_broker: str = Field(default="crosstrade")  # "crosstrade" or "tradovate"

    # V4.0: Live Trading
    ralph_live_trading_enabled: bool = Field(default=False)
    ralph_live_tick_interval_ms: int = Field(default=1000)
    ralph_live_max_global_positions: int = Field(default=10)
    ralph_live_global_daily_loss_limit: float = Field(default=5000)
    # #453 compatibility setting. Under the #2022 activation contract, fleet
    # limits, firm-floor distance, and max drawdown are diagnostics in every
    # mode. Positive configured per-seat DLL and max_positions remain gates.
    ralph_live_backtest_faithful: bool = Field(default=False)
    # #516: dollar buffer added on top of (account_size + profit_target) before
    # the executor's real-time eval-take fires. Avoids flattening on a marginal
    # tick that the cron's settled-cash check wouldn't yet confirm.
    ralph_eval_pass_buffer: float = Field(default=50.0)
    # #407: dispatch same-tick signals concurrently via asyncio.gather instead
    # of serially. Identical strategies firing one bar-close signal otherwise
    # fill seconds apart at a moving price (median 12.3s spread at N=6, max
    # 67-tick fill divergence). Set False to fall back to the legacy serial
    # dispatch path (preserved verbatim) if a regression is suspected.
    ralph_live_concurrent_dispatch: bool = Field(default=True)

    # #654: event-driven fill detection — poll nt_executions (DB) at 200ms
    # intervals WITHIN the CT REST delay windows so the executor can detect fills
    # in ~200ms (via the NT→dora:8900→nt_executions push path) instead of waiting
    # for the T+1/T+3/T+5s CrossTrade REST poll. When DB finds the fill first,
    # the CT REST call for that window is skipped (saving rate budget). CT REST
    # remains the fallback if DB doesn't see the fill within the window.
    # Default True — the DB path is additive and fail-safe (never blocks a fill).
    # Set False to revert to CT-REST-only polling (legacy behaviour).
    ralph_event_driven_fills: bool = Field(default=True)

    # #750 (AC-4 follow-up): CrossTrade entry-order FORMAT selection for the
    # detect-lag A/B. "atomic" = the existing single-webhook MARKET-entry bracket
    # (place_bracket). "limit" = the marketable-LIMIT-entry bracket
    # (place_limit_bracket) — same single atomic webhook, limit entry leg. The
    # `analyze_detect_lag.py --compare-by order_format` harness A/Bs the two.
    #   ralph_crosstrade_order_format          — GLOBAL default format for every
    #       CrossTrade seat ("atomic" | "limit"). Leave "atomic" in production.
    #   ralph_crosstrade_limit_format_seats    — comma-separated live_strategies IDs
    #       that use "limit" REGARDLESS of the global default, so BOTH formats can
    #       run CONCURRENTLY on sim seats for a clean (non-time-confounded) A/B.
    #       Empty = none. SIM-ONLY intent.
    #   ralph_crosstrade_limit_buffer_ticks    — ticks to price the limit THROUGH
    #       the market (marketable-limit) so it still fills promptly. Default 4.
    # NOTE (gotcha #4): workers cache settings at startup — a change here needs a
    # full engine/executor restart to take effect.
    ralph_crosstrade_order_format: str = Field(default="atomic")
    ralph_crosstrade_limit_format_seats: str = Field(default="")
    ralph_crosstrade_limit_buffer_ticks: int = Field(default=4)

    # #1379: webhook timeout and burst-throttle controls. Gotcha #4: settings
    # are cached at startup, so changing these values requires an engine restart.
    ralph_crosstrade_webhook_timeout_s: float = Field(default=15.0)
    ralph_crosstrade_webhook_max_concurrency: int = Field(default=8)
    ralph_crosstrade_webhook_jitter_ms: int = Field(default=150)
    # #1379: copy-aware emergency flatten controls. Gotcha #4: settings are
    # cached at startup, so changing these values requires an engine restart.
    ralph_copy_aware_emergency_flatten: bool = Field(default=True)
    ralph_copy_aware_flatten_settle_s: float = Field(default=15.0)

    # V4.1.28 (issue #102): Auto-flatten copy-trade follower when sim is flat
    # but follower still holds a position (= no protective order). Default OFF
    # — first deploy ships alert-only; flip after one observed real divergence
    # with correct alert + manual flatten outcome.
    ralph_auto_flatten_follower_divergence: bool = Field(default=False)

    # #1432: retained alert streaks older than this reset before the next alert;
    # 0 disables expiry so a retained incident never ages out.
    ralph_follower_divergence_streak_ttl_minutes: int = Field(default=180)
    # Copy divergence and copy-episode state are evidence/alerting only; neither
    # is an autonomous source-entry lock.
    ralph_copy_episode_exit_debounce_seconds: float = Field(default=5.0, ge=0)
    # #2141: a follower observed still holding the copied leg more than this
    # long after the source exit is a follower_late_exit, not copier lag.
    ralph_copy_episode_late_exit_tolerance_seconds: float = Field(default=120.0, ge=0)
    # #2141: two consecutive follower-flat reads at/after the source exit must
    # span at least this long before the first is accepted as the follower
    # exit, so a broker reconnect blip cannot end the follower leg.
    ralph_copy_episode_follower_flat_confirm_seconds: float = Field(default=30.0, ge=0)

    @field_validator(
        "ralph_copy_episode_exit_debounce_seconds",
        "ralph_copy_episode_late_exit_tolerance_seconds",
        "ralph_copy_episode_follower_flat_confirm_seconds",
        mode="before",
    )
    @classmethod
    def _copy_episode_seconds_bounded(cls, value, info):
        """#2141 security: inf/1e100 overflowed ``timedelta`` at tracker
        construction, disabling copy-episode detection on every cycle. Following
        the #2112/#2140 precedent a bad env value never stops Settings
        construction: garbage, non-finite, or negative becomes the default and a
        finite value is clamped to ``COPY_EPISODE_SECONDS_MAX``."""
        return bounded_copy_episode_seconds(value, _COPY_EPISODE_SECONDS_DEFAULTS[info.field_name])

    # #2122: post-entry copy-follower fill divergence (alert-only, never gates a
    # trade). WARNING when |master fill - follower fill| exceeds this many ticks;
    # CRITICAL when the ADVERSE gap reaches this fraction of the dispatched
    # sl_ticks (the copied stop is likely at/through the follower's market).
    ralph_copy_fill_divergence_warn_ticks: float = Field(default=20.0)
    ralph_copy_fill_divergence_critical_sl_fraction: float = Field(default=0.5)

    @field_validator(
        "ralph_copy_fill_divergence_warn_ticks",
        "ralph_copy_fill_divergence_critical_sl_fraction",
        mode="before",
    )
    @classmethod
    def _copy_fill_divergence_bounded(cls, value, info):
        """#2122: same #2141 precedent — a bad env value never stops Settings
        construction; garbage/non-finite/negative falls back to the default."""
        default = {
            "ralph_copy_fill_divergence_warn_ticks": 20.0,
            "ralph_copy_fill_divergence_critical_sl_fraction": 0.5,
        }[info.field_name]
        return bounded_copy_episode_seconds(value, default)

    # #575: Auto-flatten a naked position when a bracket entry FILLS but the
    # protective TP/SL never become trackable Working orders (CrossTrade
    # returned success but a 3x500ms CT REST poll found no matching orders).
    # The #1337 soak completed on 2026-07-29: all 7/7 confirmed-naked detections
    # were true positives across a full trading day with dozens of healthy
    # brackets and zero false positives. The unremediated seat-755 event lost
    # $330 versus its designed $70 cap and locked the account at its daily loss
    # limit. Retain this as a kill switch: set
    # RALPH_AUTO_FLATTEN_ON_NAKED_BRACKET=false in engine/.env to revert without
    # a code change.
    ralph_auto_flatten_on_naked_bracket: bool = Field(default=True)

    # V4.1.29 (issue #159): IBKR keepUpToDate feed-freeze defenses.
    # Pre-export resubscribe sweeps stale instruments in the lead window
    # before each instrument's session_end so the daily-bar export reads
    # a fresh buffer. Watchdog cooldown rate-limits the existing per-tick
    # stale-sweep so simultaneous-stuck-instrument scenarios don't thrash
    # IB Gateway. All defaults preserve the existing safety net unchanged;
    # the new pre-export pass is additive.
    ralph_pre_export_resubscribe_lead_minutes: int = Field(default=10)
    ralph_pre_export_stale_threshold_seconds: int = Field(default=180)
    ralph_watchdog_resubscribe_cooldown_seconds: int = Field(default=300)

    # Issue #800: allow transient IBKR reconnect episodes to self-heal without
    # paging. The executor starts this clock when it first observes the stuck
    # condition (rather than using last-connect age, which can span an expected
    # weekend closure) and pages only if the condition persists this long.
    ralph_ibkr_stuck_recovery_threshold_seconds: int = Field(default=600)

    # Issue #1590 ISC-12: Ralph's IBKR client ID must be distinct from
    # NinjaTrader's IBKR connection so both can coexist on the same IB Gateway.
    # Default 10 preserves existing behavior; NT would use a different value
    # (e.g. 20). Configurable via RALPH_IBKR_CLIENT_ID env var.
    ralph_ibkr_client_id: int = Field(default=10)

    # Issue #2083: IBKR keepUpToDate keeps revising 1m bar T for a few seconds
    # after T+60s; its FINAL value arrives together with has_new_bar for T+1.
    # The feed therefore treats the trailing buffered bar as final only once a
    # successor bar is appended — or, fallback for thin instruments where no
    # successor may come, once wall-clock >= T + 60s + this grace.
    ralph_ibkr_bar_final_grace_seconds: float = Field(
        default=10.0,
        description=(
            "#2083: seconds past a 1m bar's close before the IBKR feed treats a "
            "trailing bar with no successor as final (thin-instrument fallback). "
            "#2112: clamped to [2, 30] (out-of-range values clamp to the bound "
            "with a warning); a non-numeric/non-finite value falls back to 10"
        ),
    )

    @field_validator("ralph_stale_tick_entry_gate_sustained_freeze_seconds", mode="before")
    @classmethod
    def _sustained_freeze_seconds_fail_toward_gating(cls, value):
        """#2140 review: nan/inf/garbage must not silently DISABLE the widening
        (nan >= x is False; inf never trips). Following the #2112 precedent, a bad
        env value never stops Settings construction (that would keep the executor
        from starting); it becomes the 900s default — fail toward gating. A
        FINITE value <= 0 is the documented explicit disable and passes through."""
        import math

        if isinstance(value, bool):
            return 900.0
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return 900.0
        return parsed if math.isfinite(parsed) else 900.0

    @field_validator("ralph_dll_mark_max_age_seconds", mode="before")
    @classmethod
    def _dll_mark_max_age_positive(cls, value):
        """#2151: a bad env value must never stop Settings construction, and
        must never disable the staleness check (nan > x is False; inf never
        trips; <= 0 would flag every mark). Anything that is not a finite
        positive float becomes the 300s default."""
        import math

        if isinstance(value, bool):
            return 300.0
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return 300.0
        return parsed if math.isfinite(parsed) and parsed > 0 else 300.0

    @field_validator("ralph_ibkr_bar_final_grace_seconds", mode="before")
    @classmethod
    def _grace_seconds_fail_safe(cls, value):
        """#2112: a garbage env value must never stop Settings construction
        (that would keep the executor from starting). Anything that does not
        parse to a finite float becomes the 10s default; range clamping stays
        in the feed reader (``ibkr_feed._bar_final_grace_seconds``)."""
        import math

        if isinstance(value, bool):
            return 10.0
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return 10.0
        return parsed if math.isfinite(parsed) else 10.0

    # #1591: canonical IBKR health is a fail-closed NEW-ENTRY predicate. The
    # executor persists the maintenance latch and must observe this many wholly
    # healthy SimRalph-Test canary cycles before normal entries can rearm.
    ralph_canonical_feed_ibkr_reference_max_age_seconds: float = Field(default=60.0)
    ralph_canonical_feed_nt_heartbeat_max_age_seconds: float = Field(default=60.0)
    ralph_canonical_feed_nt_tick_max_age_seconds: float = Field(default=60.0)
    ralph_canonical_feed_certification_max_age_seconds: float = Field(default=300.0)
    ralph_canonical_feed_rearm_healthy_cycles: int = Field(default=3)
    # #1591 (review repair): a cached HEALTHY verdict is honored at entry read
    # time only while it is this fresh on a monotonic clock. The health
    # watchdog evaluates on the 30s loop cadence, so the 45s default tolerates
    # exactly one missed refresh before new entries fail closed. Must be
    # positive; the executor caches the validated value at startup.
    ralph_canonical_feed_healthy_cache_ttl_seconds: float = Field(default=45.0, gt=0)

    # issue #448 Layer 2: kill-switch for the dark-instrument RECOVERY path
    # (advancing-bar resubscribe). When False, _check_dark_instruments still
    # DETECTS + Telegram-alerts dark instruments but never resubscribes — lets
    # the operator fall back to detection-only without a redeploy if recovery
    # ever misbehaves. Default True (recovery on). Recovery is additionally
    # cooldown-gated by ralph_watchdog_resubscribe_cooldown_seconds (shared
    # ledger) so the dark-path and stale-path can never double-resubscribe.
    ralph_dark_instrument_recovery_enabled: bool = Field(default=True)

    # V4.1.37 (issue #221): Post-quarantine auto-recovery for failed session
    # flattens. After 3x closeposition retries fail and the strategy is
    # quarantined, spawn a background task that attempts a second-path
    # flatten (cancelallorders + counter-direction market order) for this
    # many minutes before falling back to manual-intervention alert. Set
    # to 0 to disable auto-recovery entirely (alerts still single-shot).
    ralph_flatten_recovery_minutes: int = Field(default=10)

    # Notifications
    # Issue #800: routine entry pages are opt-in. In digest mode the durable
    # live_orders/live_positions records remain the source for the daily digest;
    # off likewise changes only Telegram delivery. Safety alerts are unaffected.
    ralph_trade_notify: Literal["digest", "realtime", "off"] = Field(
        default="digest"
    )
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    google_sheets_credentials_path: str = Field(default="")
    google_sheets_spreadsheet_id: str = Field(default="")

    # Research
    anthropic_api_key: str = Field(default="")
    research_exhaustion_threshold: int = Field(default=90)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


# --- V5.2: Box-aware default sizing (issue #1002) ---
# Env vars that, when set (typically by the per-box systemd unit), override the derived default.
_SIZING_ENV = {
    "ralph_eval_workers": "RALPH_EVAL_WORKERS",
    "ralph_pa_workers": "RALPH_PA_WORKERS",
    "ralph_workers": "RALPH_WORKERS",
    "ralph_memory_budget_gb": "RALPH_MEMORY_BUDGET_GB",
}


def is_sizing_env_override(field: str) -> bool:
    """True if an explicit env var overrides the derived default for `field` (#1002)."""
    ev = _SIZING_ENV.get(field)
    return bool(ev) and os.environ.get(ev) is not None


# Historical eval:pa ratio was 5:7 (total 12). Preserve it when scaling.
_EVAL_RATIO = 5 / 12
# COW preload keeps per-worker RSS small; ~1.5 GB is a safe memory-cap divisor.
_PER_WORKER_GB = 1.5


def _detect_cpu_count() -> int:
    return os.cpu_count() or 2


def _own_cgroup_v2_path() -> str:
    """This process's cgroup v2 unified-hierarchy path (the '0::<path>' line of
    /proc/self/cgroup), or '' when unavailable / not cgroup v2. Shared UID-agnostic
    cgroup-dir resolver used by both the memory.max LIMIT read and the memory.current
    USAGE read — works whether the engine runs as root (user@0) or a user (user@1000)."""
    try:
        with open("/proc/self/cgroup") as f:
            for line in f:
                parts = line.strip().split(":", 2)
                if len(parts) == 3 and parts[0] == "0":  # cgroup v2 unified line
                    return parts[2]
    except (FileNotFoundError, PermissionError, OSError):
        return ""
    return ""


def _read_cgroup_v2_memory_max() -> tuple[int, str]:
    """Walk this process's own cgroup v2 hierarchy for the nearest numeric memory.max
    (the systemd MemoryMax the OOM killer enforces). UID-agnostic — works whether the
    engine runs as root (user@0) or a normal user (user@1000). Returns (bytes, source),
    or (0, "") when no numeric limit is found / not cgroup v2."""
    rel = _own_cgroup_v2_path()
    if not rel:
        return 0, ""
    segs = rel.strip("/").split("/") if rel.strip("/") else []
    # Leaf first, then walk up to root — take the nearest enforced numeric limit.
    for i in range(len(segs), -1, -1):
        sub = "/".join(segs[:i])
        path = f"/sys/fs/cgroup/{sub}/memory.max" if sub else "/sys/fs/cgroup/memory.max"
        try:
            with open(path) as f:
                raw = f.read().strip()
        except (FileNotFoundError, PermissionError, OSError):
            continue
        if raw and raw != "max":
            try:
                b = int(raw)
            except ValueError:
                continue
            if b > 0:
                return b, f"cgroup:{path}"
    return 0, ""


def _read_cgroup_v2_memory_current() -> tuple[int, str]:
    """Read this process's own cgroup v2 leaf memory.current (subtree USAGE in bytes —
    the value the OOM killer accounts, correctly counting shared COW pages across forked
    workers). UID-agnostic via _own_cgroup_v2_path(); returns (bytes, source) or (0, "")
    when unavailable / not cgroup v2. Counterpart to _read_cgroup_v2_memory_max (LIMIT)."""
    rel = _own_cgroup_v2_path()
    if not rel:
        return 0, ""
    sub = rel.strip("/")
    path = f"/sys/fs/cgroup/{sub}/memory.current" if sub else "/sys/fs/cgroup/memory.current"
    try:
        with open(path) as f:
            raw = f.read().strip()
    except (FileNotFoundError, PermissionError, OSError):
        return 0, ""
    try:
        b = int(raw)
    except ValueError:
        return 0, ""
    return (b, f"cgroup:{path}") if b > 0 else (0, "")


def _detect_total_memory_gb() -> tuple[float, str]:
    """Return (total_gb, source). Prefer the cgroup v2 memory.max LIMIT via the process's
    own hierarchy (UID-agnostic), then the legacy hardcoded engine-service paths, then
    /proc/meminfo MemTotal, else (0.0, 'unavailable') on non-Linux / detection failure."""
    b, src = _read_cgroup_v2_memory_max()
    if b > 0:
        return b / (1024 ** 3), src
    # Legacy explicit fallbacks (pre-#1002 hardcoded paths, kept belt-and-suspenders).
    for path in (
        "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/ralph-engine.service/memory.max",
        "/sys/fs/cgroup/memory.max",
    ):
        try:
            with open(path) as f:
                raw = f.read().strip()
        except (FileNotFoundError, PermissionError, OSError):
            continue
        if raw and raw != "max":
            try:
                v = int(raw)
            except ValueError:
                continue
            if v > 0:
                return v / (1024 ** 3), f"cgroup:{path}"
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    if kb > 0:
                        return kb / (1024 ** 2), "proc_meminfo"
    except (FileNotFoundError, PermissionError, OSError, ValueError, IndexError):
        pass
    return 0.0, "unavailable"


def resolve_box_sizing(settings: "Settings") -> dict:
    """Derive safe worker/memory defaults from the box's actual CPU + memory.
    An explicit env override (see _SIZING_ENV) always WINS over the derived value.
    Returns a dict with the four resolved field values plus a '_meta' sub-dict for logging.
    Pure/read-only — does NOT mutate settings (the caller applies the values)."""
    cpu = _detect_cpu_count()
    total_gb, mem_source = _detect_total_memory_gb()

    if total_gb <= 0:
        # Non-Linux / undetectable box: keep the static config defaults, derive workers from cpu only.
        derived_budget = settings.ralph_memory_budget_gb
        mem_cap = cpu
    else:
        derived_budget = round(total_gb, 1)
        mem_cap = max(2, int(total_gb / _PER_WORKER_GB))

    total_workers = max(2, min(cpu, mem_cap))
    derived_eval = max(1, round(total_workers * _EVAL_RATIO))
    derived_pa = max(1, total_workers - derived_eval)
    derived_total = derived_eval + derived_pa

    def pick(field: str, derived):
        # Env override wins; else derived default.
        return getattr(settings, field) if os.environ.get(_SIZING_ENV[field]) is not None else derived

    resolved = {
        "ralph_eval_workers": pick("ralph_eval_workers", derived_eval),
        "ralph_pa_workers": pick("ralph_pa_workers", derived_pa),
        "ralph_workers": pick("ralph_workers", derived_total),
        "ralph_memory_budget_gb": pick("ralph_memory_budget_gb", derived_budget),
    }
    resolved["_meta"] = {
        "cpu_count": cpu,
        "total_memory_gb": round(total_gb, 1),
        "memory_source": mem_source,
        "derived_eval": derived_eval,
        "derived_pa": derived_pa,
        "derived_total_workers": derived_total,
        "derived_budget_gb": derived_budget,
        "env_overrides": sorted(f for f, ev in _SIZING_ENV.items() if os.environ.get(ev) is not None),
    }
    return resolved


# V4.0.4: Per-Instrument Contract Size Configuration
# Instruments that have a tradeable mini equivalent (10:1 ratio).
# These can explore fractional sizes: [0.1, 0.2, 0.5, 1.0, 2.0]
# All other instruments only get: [1.0, 2.0]
HAS_MINI_INSTRUMENTS = {
    "ES.v.0", "NQ.v.0", "YM.v.0", "RTY.v.0",
    "CL.v.0",
    # Removed: "GC.v.0" — suspended on Apex 4.0
    # Removed: "NG.v.0" — MNG not available on Tradovate for Apex
}

# Mapping from full-size instrument → mini equivalent
# Used by live executor to translate fractional contract_size to integer mini quantity
MINI_INSTRUMENT_MAP = {
    "ES.v.0": "MES.v.0",
    "NQ.v.0": "MNQ.v.0",
    "YM.v.0": "MYM.v.0",
    "RTY.v.0": "M2K.v.0",
    "GC.v.0": "MGC.v.0",
    "CL.v.0": "MCL.v.0",
    # Removed: "NG.v.0": "MNG.v.0" — MNG not available on Tradovate for Apex
}


# Issue #169: Per-instrument parameter range overrides for the Bayesian optimizer.
# Override wins over the strategy-type parameter_schema default AND over V3.15.1
# tick-value dollar-target scaling. Only specify overrides where the global ranges
# produce poor exploration (e.g. FX: 90–100% no-trade outcomes on default ranges).
# Forward-compatible: dict supports any param name; today only tp_ticks/sl_ticks ship.
INSTRUMENT_PARAM_OVERRIDES: dict[str, dict[str, dict[str, int]]] = {
    "6E.v.0":  {"tp_ticks": {"min": 20, "max": 80},  "sl_ticks": {"min": 10, "max": 40}},
    "6J.v.0":  {"tp_ticks": {"min": 30, "max": 120}, "sl_ticks": {"min": 15, "max": 60}},
    "M6E.v.0": {"tp_ticks": {"min": 20, "max": 80},  "sl_ticks": {"min": 10, "max": 40}},
    "6A.v.0":  {"tp_ticks": {"min": 15, "max": 60},  "sl_ticks": {"min": 10, "max": 40}},
    "6B.v.0":  {"tp_ticks": {"min": 25, "max": 100}, "sl_ticks": {"min": 12, "max": 50}},
}


# V3.15: Per-Strategy Slippage Tiers
# Maps order execution style to eta (volatility impact constant).
# Scalpers use limit orders (~0 slippage), breakout strategies chase with market orders.
# The backtester uses: impact = eta * (ATR / price), applied per side.
SLIPPAGE_TIERS: dict[str, float] = {
    "aggressive": 0.02,  # Scalping: limit orders, ~1 tick/side equivalent
    "standard": 0.05,  # Default: market orders, ~2-3 ticks/side equivalent
    "pessimistic": 0.10,  # Breakout/momentum: chasing, ~4-5 ticks/side equivalent
}
