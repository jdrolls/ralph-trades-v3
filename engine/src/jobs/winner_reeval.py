"""
Winner Re-Evaluation Pipeline

Daily re-backtest of all live-enabled winners against latest data.
Compares current metrics to original and flags degradation.
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, date

import requests
from sqlalchemy import text

from src.config import get_settings
from src.utils.research_provenance import current_research_objective_identity
from src.monitoring.degradation import (
    check_degradation,
    check_hard_degradation,
    DegradationResult,
    DegradationThresholds,
    HardDegradationResult,
    HardDegradationThresholds,
)

log = logging.getLogger(__name__)

# Telegram config from environment (mirrors eval_threshold_monitor.py). No
# parse_mode is set — a stray '<' in a strategy name or reason must never make
# Telegram 400 and silently drop a money-path kill alert.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10
# Bound the daily stop-floor page: a bad floor-data refresh can affect many
# winners, but it must never turn one scheduled run into a Telegram flood.
STOP_FLOOR_ALERT_SAMPLE_CAP = 10


def _get_db():
    """Lazy DB accessor so unit tests can patch src.database.connection.get_db
    (the FakeDB convention) without importing a real engine at module load."""
    from src.database.connection import get_db
    return get_db()


def send_telegram(message: str, no_telegram: bool = False) -> None:
    """Send re-evaluation alerts through the shared notification chokepoint."""
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return

    import sys

    scripts_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../../scripts")
    )
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify

    if "ALL " in message and "failed to re-evaluate" in message:
        alert_type, severity = "winner_reeval_failure", "CRITICAL"
    elif "AUTO-KILL" in message and ("DISABLED" in message or "FAILURE" in message):
        alert_type, severity = "winner_reeval_auto_kill", "CRITICAL"
    else:
        alert_type, severity = "winner_reeval_degraded", "WARNING"
    notify(
        alert_type,
        "-",
        severity,
        message,
        source="engine/src/jobs/winner_reeval.py",
        parse_mode=None,
        timeout=TELEGRAM_HTTP_TIMEOUT,
    )


def should_hard_kill(
    hard: HardDegradationResult,
    was_degraded_before: bool,
    settings,
) -> bool:
    """Decide whether a hard-degraded winner should be auto-killed.

    The single, defense-in-depth gate for the money-path kill. Returns False
    (inert) unless EVERY condition holds:

      1. ``settings.ralph_degradation_auto_disable`` is True — the deliberate
         arming flag. DEFAULT FALSE, so the whole kill path is a no-op until an
         operator flips it. This is the primary staged-flag gate.
      2. The latest re-backtest is hard-degraded (severe + evidence floor met).
      3. If ``ralph_hard_degradation_require_persistence`` is True (default), the
         seat ALSO carried the observe-only degradation_flag on the prior eval —
         so a single anomalous re-backtest can never trigger a kill.
    """
    if not getattr(settings, "ralph_degradation_auto_disable", False):
        return False
    if not hard.is_hard:
        return False
    if getattr(settings, "ralph_hard_degradation_require_persistence", True):
        return bool(was_degraded_before)
    return True


# Prop-account statuses that mean "this seat is on an account that costs real money
# and is currently counting" — an eval burning its clock, an eval awaiting activation,
# a pending or active PA, a funded account, or an account still trading after a payout.
# A seat on one of these is NEVER auto-removed (#1325 operator directive). 'blown' and
# 'closed' are terminal: nothing is being burned, so the legacy cleanup still applies.
# Keep this tuple in sync with money_account_statuses() in
# migrate_2026-07-31_money_seat_demote_guard.sql, the canonical SQL definition.
MONEY_ACCOUNT_STATUSES = (
    "eval", "eval_passed", "pa_pending", "pa_active", "funded", "payout_received",
)


def _money_seats_for_winner(db, winner_id: str) -> set:
    """Seat ids whose sim_account maps to a LIVE-MONEY prop account.

    Firm attribution goes through `prop_farm_accounts.sim_account_id =
    live_strategies.sim_account_id` — NOT `prop_farm_accounts.id`, which is a
    different id space and would mis-attribute on a coincidental collision (the
    canonical chain, see firm_instrument_matrix._run_audit_cli).

    Note a sim_account can carry MORE THAN ONE prop_farm_accounts row (an old blown
    account and the current eval share the sim account). Any non-terminal row makes
    the seat a money seat — the safe direction, since guessing wrong here means
    stranding a paid account, which is the failure this whole change exists to stop.
    """
    rows = db.execute(
        text(
            """
            SELECT DISTINCT ls.id AS seat_id
              FROM live_strategies ls
              JOIN prop_farm_accounts pf ON pf.sim_account_id = ls.sim_account_id
             WHERE ls.winner_id = :wid
               AND ls.is_enabled = TRUE
               AND pf.status = ANY(:statuses)
            """
        ),
        {"wid": winner_id, "statuses": list(MONEY_ACCOUNT_STATUSES)},
    ).fetchall()
    return {r[0] if not hasattr(r, "seat_id") else r.seat_id for r in rows}


def _block_winner_assignment(db, winner_id: str, reason: str) -> dict:
    """Bar a winner from NEW account assignment WITHOUT touching its existing seats.

    The #1325 replacement for auto-removal on a money seat. Delegates to the
    ``mark_winner_assignment_ineligible()`` SQL function, which takes the same
    advisory lock as ``demote_live_strategy()`` and — deliberately — contains no
    UPDATE against live_strategies at all.

    Returns {newly_blocked: bool, detail: str} (or an 'error' key on failure).
    """
    try:
        row = db.execute(
            text(
                "SELECT winner_id, newly_blocked, reason "
                "FROM mark_winner_assignment_ineligible(:wid, :rs, :actor)"
            ),
            {"wid": winner_id, "rs": reason, "actor": "winner_reeval"},
        ).fetchone()
        db.commit()
        newly = bool(row[1]) if row is not None else False
        detail = row[2] if row is not None else "no row returned"
        log.warning(
            "winner_reeval_assignment_blocked: winner=%s newly=%s %s",
            winner_id, newly, detail,
        )
        return {"newly_blocked": newly, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        log.error(
            "winner_reeval_assignment_block_failed: winner=%s err=%s", winner_id, exc
        )
        return {"newly_blocked": False, "detail": str(exc), "error": str(exc)}


def _auto_disable_winner(db, winner_id: str, reason: str) -> dict:
    """Hard-degradation handling for a winner's live seats (#1325 semantics).

    Two populations, two different actions:

      * MONEY seats (the sim_account maps to a non-terminal prop_farm_accounts row —
        a funded account or an eval burning its clock) are **never auto-removed**.
        Per the 2026-07-29 operator directive on #1325: "a hard degradation on a live
        money account should not auto-remove. It should notify me and let me decide."
        Ripping the strategy off is the MORE expensive action — the account keeps
        costing money while sitting flat, which is exactly what stranded Apex eval
        APEX2573690000058 with zero enabled seats. These seats are counted as `kept`,
        the winner is marked ineligible for NEW assignment, and the operator is paged.
      * SIM-ONLY seats (no live-money account behind them) keep the legacy
        orphan-safe disable via ``demote_live_strategy()`` — nothing is being burned,
        so cleaning them up costs nothing.

    ``demote_live_strategy()`` still owns the #83 open-position guard for the sim
    path: it takes advisory lock 1163218053 and REFUSES to disable a seat holding an
    OPEN live_positions row, returning demoted=FALSE with a 'deferred_open_position'
    audit event.

    Returns {disabled, deferred, errors, kept, assignment_blocked}.
    """
    result = {
        "winner_id": winner_id,
        "disabled": [],
        "deferred": [],
        "errors": [],
        # #1325: seats deliberately LEFT RUNNING on a money account.
        "kept": [],
        "assignment_blocked": None,
    }

    seats = db.execute(
        text(
            """
            SELECT id FROM live_strategies
             WHERE winner_id = :wid
               AND role = 'live'
               AND is_enabled = TRUE
            """
        ),
        {"wid": winner_id},
    ).fetchall()

    money_seats = _money_seats_for_winner(db, winner_id)

    # Any money seat at all => the winner is barred from new accounts. Do this FIRST,
    # so a later failure on the sim-disable path cannot leave a degraded winner still
    # eligible for fresh assignment.
    if money_seats:
        result["assignment_blocked"] = _block_winner_assignment(db, winner_id, reason)

    for seat in seats:
        sid = seat[0] if not hasattr(seat, "id") else seat.id
        # #1325 — the money-seat carve-out. Record it as KEPT and move on; do not
        # call demote_live_strategy() at all. Skipping the call (rather than calling
        # it and ignoring the result) is what makes the guarantee structural.
        if sid in money_seats:
            result["kept"].append(sid)
            log.warning(
                "winner_reeval_seat_kept: seat=%s winner=%s on a live-money account — "
                "NOT auto-removed (#1325); winner barred from new assignment instead",
                sid, winner_id,
            )
            continue
        try:
            row = db.execute(
                text(
                    "SELECT id, demoted, reason FROM demote_live_strategy("
                    ":id, :ts, :vd, :rs, NULL, NULL, NULL, NULL, NULL, :actor)"
                ),
                {
                    "id": sid,
                    "ts": "quarantined",
                    "vd": "hard_degradation",
                    "rs": reason,
                    "actor": "winner_reeval",
                },
            ).fetchone()
            db.commit()
            if row is not None and row[1]:
                result["disabled"].append(sid)
                log.warning(
                    "winner_reeval_auto_kill: seat=%s winner=%s %s",
                    sid, winner_id, row[2],
                )
            else:
                # demoted=FALSE => #83 open-position defer OR concurrently-non-live.
                defer_reason = row[2] if row is not None else "no-op (seat not live)"
                result["deferred"].append((sid, defer_reason))
                log.warning(
                    "winner_reeval_auto_kill_deferred: seat=%s winner=%s %s",
                    sid, winner_id, defer_reason,
                )
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            result["errors"].append((sid, str(exc)))
            log.error(
                "winner_reeval_auto_kill_failed: seat=%s winner=%s err=%s",
                sid, winner_id, exc,
            )

    return result


def _instrument_config_for(symbol: str):
    """Backtester config for a symbol, sourced from the SAME table the discovery
    engine and scripts/refresh_winner_scores.py use (ApexPhaseSimulator.INSTRUMENT_CONFIG).

    Returns None when the symbol has no config — callers must treat that as a
    real error, not a fabricated default, so a mis-typed instrument never silently
    backtests with ES economics. Mirrors refresh_winner_scores.get_instrument_config.
    """
    from src.core.apex import ApexPhaseSimulator
    from src.backtest.execution_profile import build_instrument_backtest_config

    base = symbol.split(".")[0]
    cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not cfg:
        return None
    try:
        from src.config import SLIPPAGE_TIERS

        eta = SLIPPAGE_TIERS.get("standard", 0.1)
    except Exception:
        eta = 0.1
    return build_instrument_backtest_config(
        base, cfg, slippage_eta=eta, historical_replay=False,
        fill_profile="baseline",
    )


def _window_days_from_index(df) -> int:
    """Inclusive calendar-day span of a bar frame's datetime index.

    Returns ``(last - first).days + 1`` (a 4-day cache like 06-28..07-02 → 5), or
    0 when the span is not measurable (empty / non-datetime index). A 0 span makes
    the comparability guard treat the window as insufficient — the safe direction,
    since an unmeasurable window can never be trusted for an absolute-metric
    comparison.
    """
    try:
        idx = df.index
        if idx is None or len(idx) == 0:
            return 0
        delta = idx[-1] - idx[0]
        days = getattr(delta, "days", None)
        if days is None:
            return 0
        return int(days) + 1
    except Exception:  # noqa: BLE001 — a span we cannot measure is treated as 0.
        return 0


# Stable marker prefix so the insufficient-data verdict is greppable in
# winner_performance.degradation_reason and never collides with a real reason.
INSUFFICIENT_COMPARABLE_PREFIX = "insufficient_comparable_data"


def assess_window_comparability(
    current_days: int,
    original_days: int,
    min_ratio: float,
) -> tuple[bool, str]:
    """Decide whether a current re-backtest window is comparable to the original.

    The degradation check compares ABSOLUTE metrics (net profit, Apex score) of the
    current re-backtest against the winner's full-history discovery original — valid
    ONLY when the current window spans a comparable LENGTH. This returns
    ``(insufficient, reason)``:

      * insufficient=True (comparison must be SUPPRESSED) when the original span is
        unknown/non-positive (cannot judge → suppress, the safe direction), the
        current span is unmeasurable (<= 0), or the current span is below
        ``min_ratio`` of the original span.
      * insufficient=False (comparison is trustworthy) otherwise — including when the
        current window is LONGER than the original (a full-history box), so the guard
        is a pass-through there and never over-suppresses real degradation.

    ``reason`` carries the ``INSUFFICIENT_COMPARABLE_PREFIX`` marker when insufficient
    and is empty otherwise.
    """
    cur = int(current_days or 0)
    orig = int(original_days or 0)
    if orig <= 0:
        return True, (
            f"{INSUFFICIENT_COMPARABLE_PREFIX}: original discovery window unknown "
            f"(orig_days={orig}); cannot compare absolute metrics"
        )
    if cur <= 0:
        return True, (
            f"{INSUFFICIENT_COMPARABLE_PREFIX}: current re-backtest window "
            f"unmeasurable (cur_days={cur}) vs original {orig}d"
        )
    if cur < min_ratio * orig:
        return True, (
            f"{INSUFFICIENT_COMPARABLE_PREFIX}: current re-backtest window {cur}d "
            f"< {min_ratio:.0%} of original {orig}d — absolute-metric degradation "
            f"comparison invalid (see #878)"
        )
    return False, ""


# Economic comparisons are meaningful only when both observations identify the
# same executable cash model.  A numeric score from a legacy row is not an
# approximation of the corrected result; it is a different measurement.
ECONOMIC_EPOCH_FIELDS = (
    "economics_epoch",
    "cost_model_version",
    "fill_model_version",
    "lifecycle_model_version",
)


def _provenance_versions(provenance) -> dict:
    """Return the typed version block from a persisted run provenance document."""
    if not isinstance(provenance, dict):
        return {}
    versions = provenance.get("versions")
    return dict(versions) if isinstance(versions, dict) else {}


def economic_epochs_comparable(
    original_provenance,
    current: dict,
    original_mode: str,
    original_objective_identity: str | None = None,
) -> tuple[bool, str]:
    """Check the strict epoch/mode fence used by degradation and kill paths."""
    if not isinstance(original_provenance, dict) or not original_provenance:
        return False, "economic_epoch_incomparable: original provenance is missing"
    original_versions = _provenance_versions(original_provenance)
    if original_provenance.get("mode") != original_mode:
        return False, (
            "economic_epoch_incomparable: original provenance mode does not "
            f"match winner mode ({original_provenance.get('mode')!r} != {original_mode!r})"
        )
    provenance_objective = original_provenance.get("objective_identity")
    current_objective = current.get("objective_identity")
    if not original_objective_identity or not provenance_objective or not current_objective:
        return False, "economic_epoch_incomparable: objective identity is missing"
    if len({original_objective_identity, provenance_objective, current_objective}) != 1:
        return False, "economic_epoch_incomparable: objective identity mismatch"
    original_settings = original_provenance.get("objective_settings")
    if not isinstance(original_settings, dict):
        return False, "economic_epoch_incomparable: objective settings are missing"
    for field in ("apex_account_size", "apex_drawdown_type"):
        if original_settings.get(field) != current.get(field):
            return False, f"economic_epoch_incomparable: mismatched {field}"
    current_values = {field: current.get(field) for field in ECONOMIC_EPOCH_FIELDS}
    original_values = {field: original_versions.get(field) for field in ECONOMIC_EPOCH_FIELDS}
    if original_mode not in {"eval", "pa"}:
        return False, f"economic_epoch_incomparable: invalid winner mode {original_mode!r}"
    missing = [field for field, value in original_values.items() if not value]
    missing += [field for field, value in current_values.items() if not value]
    if missing:
        return False, (
            "economic_epoch_incomparable: missing typed economics fields "
            + ", ".join(sorted(set(missing)))
        )
    mismatched = [
        field for field in ECONOMIC_EPOCH_FIELDS
        if original_values[field] != current_values[field]
    ]
    if mismatched:
        return False, (
            "economic_epoch_incomparable: mismatched "
            + ", ".join(mismatched)
        )
    if current.get("winner_mode") not in {None, original_mode}:
        return False, (
            "economic_epoch_incomparable: mode mismatch "
            f"original={original_mode!r} current={current.get('winner_mode')!r}"
        )
    if current.get("comparison_eligible") is False:
        return False, "economic_epoch_incomparable: current evaluation is not eligible"
    return True, ""


def run_reeval_backtest(
    strategy_type_id,
    instrument_id,
    params,
    base_timeframe,
    contract_size,
    loader=None,
):
    """Re-backtest a winner on current data + evaluate Apex phases.

    The compute core of the nightly re-eval, kept DB-free and dependency-injectable
    (``loader``) so it is unit-testable with fakes. Mirrors the proven path in
    ``scripts/refresh_winner_scores.run_backtest_on_window`` (data load +
    ``VectorizedBacktester``), ``src/main.py`` metric formulas, and
    ``src.core.apex.evaluate_strategy_for_apex`` for phase pass rates.

    Returns a ``current``-metrics dict on success, or ``{"error": <str>}`` on any
    load/config/backtest failure (the caller records the error; it never raises so
    one bad winner cannot zero the run). An empty trade set is a real, non-error
    outcome and returns zeroed metrics.
    """
    import numpy as np

    from src.strategies import STRATEGY_REGISTRY
    from src.data.loader import DataLoader
    from src.backtest.vectorized import VectorizedBacktester
    from src.backtest.signal_align import align_signals_to_1m
    from src.core.apex import (
        APEX_SIMULATION_CONTRACT_VERSION,
        PHASE_SIMULATION_COST_VERSION,
        evaluate_strategy_v5,
        score_for_eval,
    )
    from src.core.firm_configs import (
        APEX_ACCOUNTS,
        canonical_pa_lifecycle_contract_for_firm,
    )
    from src.utils.research_provenance import (
        COST_MODEL_VERSION,
        ECONOMICS_EPOCH,
        FILL_MODEL_VERSION,
        LIFECYCLE_MODEL_VERSION,
    )

    strategy = STRATEGY_REGISTRY.get(strategy_type_id)
    if not strategy:
        return {"error": f"Strategy {strategy_type_id} not registered"}

    symbol = str(instrument_id).split(".")[0]
    inst_config = _instrument_config_for(symbol)
    if inst_config is None:
        return {"error": f"No instrument config for {symbol}"}

    loader = loader or DataLoader()
    params = dict(params or {})
    winner_mode = params.pop("_reeval_winner_mode", None)
    reeval_objective_identity = params.pop("_reeval_objective_identity", None)
    if winner_mode not in {"eval", "pa"}:
        return {"error": f"winner_mode must be explicitly eval or pa, got {winner_mode!r}"}
    try:
        # reeval_winner injects the operator settings explicitly.  The pure
        # compute core keeps the current production default when called by a
        # direct test/tool, avoiding an ambient settings fallback.
        account_size = int(params.pop("_reeval_account_size", 50000))
    except (TypeError, ValueError):
        return {"error": "unsupported Apex account size for re-evaluation"}
    drawdown_type = str(
        params.pop("_reeval_drawdown_type", "eod")
    ).lower()
    if account_size not in APEX_ACCOUNTS:
        return {"error": f"unsupported Apex account_size={account_size}"}
    if drawdown_type not in {"eod", "intraday"}:
        return {"error": f"unsupported Apex drawdown_type={drawdown_type!r}"}
    params.pop("contract_size", None)
    base_tf = base_timeframe or params.get("base_timeframe", "1m")

    is_mtf = (
        hasattr(strategy, "required_timeframes")
        and len(strategy.required_timeframes) > 1
    )
    try:
        if is_mtf or base_tf != "1m":
            tfs = list(
                set(
                    (list(strategy.required_timeframes) if is_mtf else [base_tf])
                    + ["1m"]
                )
            )
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m") if isinstance(data, dict) else data
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load failed: {e}"}

    if df_1m is None or (hasattr(df_1m, "empty") and df_1m.empty):
        return {"error": "No data available"}

    # #878: measure the current re-backtest's calendar-day span so the caller can
    # gate the ABSOLUTE-metric degradation comparison on window comparability. On a
    # box with only a thin data cache (ralph-live, ~4 days) this is tiny; on a box
    # with full stitched history it spans the whole discovery window or more.
    data_days = _window_days_from_index(df_1m)

    try:
        signals = strategy.generate_signals(data, params)
    except Exception as e:
        return {"error": f"Signal generation failed: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))
    try:
        bt = VectorizedBacktester(inst_config)
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest failed: {e}"}

    if trades_df is None or trades_df.empty:
        # No trades on current data is a legitimate outcome, not a failure.
        return {
            "net_profit": 0.0,
            "sharpe_ratio": 0.0,
            "max_drawdown": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "total_trades": 0,
            "apex_score": 0.0,
            "p1_pass_rate": 0.0,
            "p2_pass_rate": 0.0,
            "p3_pass_rate": 0.0,
            "apex_simulation_cost_version": PHASE_SIMULATION_COST_VERSION,
            "apex_evaluation_error": None,
            "data_days": data_days,
            "backtest_execution_contract": bt.execution_assumptions,
            "winner_mode": winner_mode,
            "objective_identity": reeval_objective_identity,
            "apex_account_size": account_size,
            "apex_drawdown_type": drawdown_type,
            "economics_epoch": ECONOMICS_EPOCH,
            "cost_model_version": COST_MODEL_VERSION,
            "fill_model_version": FILL_MODEL_VERSION,
            "lifecycle_model_version": LIFECYCLE_MODEL_VERSION,
            "apex_simulation_contract_version": APEX_SIMULATION_CONTRACT_VERSION,
            "comparison_eligible": winner_mode == "eval",
        }

    # Raw metrics — same formulas as src/main.py:791-825 (the discovery engine).
    profit = trades_df["Profit"]
    net_profit = float(profit.sum())
    win_rate = float((profit > 0).mean())
    std = float(profit.std())
    sharpe = float((profit.mean() / std) * np.sqrt(252 * 23)) if std != 0 else 0.0
    cum = profit.cumsum()
    max_drawdown = float(abs((cum - cum.cummax()).min()))
    wins_sum = float(profit[profit > 0].sum())
    losses_sum = float(abs(profit[profit < 0].sum()))
    profit_factor = float(wins_sum / losses_sum) if losses_sum > 0 else 10.0
    total_trades = int(len(trades_df))

    # Run the same corrected V5 evaluator as discovery.  In PA mode the
    # product-specific lifecycle contract is mandatory; never fall back to the
    # legacy Apex phase score when the cash model cannot be resolved.
    apex_evaluation_error = None
    lifecycle_contract = None
    if winner_mode == "pa":
        if drawdown_type != "eod":
            return {
                "error": "PA re-evaluation requires the supported Apex EOD contract"
            }
        lifecycle_contract, lifecycle_error = canonical_pa_lifecycle_contract_for_firm(
            APEX_ACCOUNTS[account_size], 1.0
        )
        if lifecycle_contract is None:
            return {"error": f"unsupported PA lifecycle economics: {lifecycle_error}"}
    try:
        apex = evaluate_strategy_v5(
            trades_df,
            str(instrument_id),
            base_contracts=1.0,
            account_size=account_size,
            drawdown_type=drawdown_type,
            lifecycle_contract=lifecycle_contract,
            lifecycle_strategy_identity=(
                f"apex:{instrument_id};contracts:1;fixed"
                if lifecycle_contract is not None else None
            ),
        )
    except Exception as e:  # noqa: BLE001
        apex_evaluation_error = str(e)
        log.warning(
            "reeval_apex_eval_failed: instrument=%s err=%s", instrument_id, e
        )
        apex = {}

    if winner_mode == "pa":
        pa = apex.get("pa") or {}
        economic_score = pa.get("pa_economic_score_90d")
        if economic_score is None:
            apex_evaluation_error = (
                "corrected PA cash lifecycle score unavailable; comparison suppressed"
            )
    else:
        eval_result = apex.get("eval") or {}
        economic_score = score_for_eval(eval_result, apex.get("market_edge") or {})

    return {
        "net_profit": net_profit,
        "sharpe_ratio": sharpe,
        "max_drawdown": max_drawdown,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "total_trades": total_trades,
        "apex_score": float(economic_score or 0.0),
        "optimization_score": float(economic_score or 0.0),
        "p1_pass_rate": float((apex.get("eval") or {}).get("pass_rate_90d", 0.0) or 0.0),
        "p2_pass_rate": float((apex.get("pa") or {}).get("survival_rate_90d", 0.0) or 0.0),
        "p3_pass_rate": float((apex.get("pa") or {}).get("survival_rate_365d", 0.0) or 0.0),
        "apex_simulation_cost_version": PHASE_SIMULATION_COST_VERSION,
        "apex_evaluation_error": apex_evaluation_error,
        "data_days": data_days,
        "backtest_execution_contract": bt.execution_assumptions,
        "winner_mode": winner_mode,
        "objective_identity": reeval_objective_identity,
        "apex_account_size": account_size,
        "apex_drawdown_type": drawdown_type,
        "economics_epoch": ECONOMICS_EPOCH,
        "cost_model_version": COST_MODEL_VERSION,
        "fill_model_version": FILL_MODEL_VERSION,
        "lifecycle_model_version": LIFECYCLE_MODEL_VERSION,
        "apex_simulation_contract_version": APEX_SIMULATION_CONTRACT_VERSION,
        "comparison_eligible": apex_evaluation_error is None,
    }


async def reeval_winner(winner_id: str, settings=None) -> dict:
    """Re-evaluate a single winner with latest data.

    Steps:
    1. Load winner's strategy, instrument, and parameters
    2. Load latest data (including recent bars)
    3. Re-run backtest with exact parameters
    4. Re-run Apex simulation
    5. Compare to original metrics
    6. Store results in winner_performance table
    """
    settings = settings or get_settings()

    with _get_db() as db:
        winner = db.execute(
            text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                       w.net_profit, w.sharpe_ratio, w.apex_potential_score,
                       w.base_timeframe, w.contract_size,
                       r.max_drawdown, r.win_rate, r.profit_factor, r.total_trades,
                       r.apex_phase1_pr90, r.apex_phase2_pr90, r.apex_phase3_pr365,
                       r.optimization_score,
                       r.backtest_start, r.backtest_end,
                       w.winner_mode, r.optimization_mode, r.provenance,
                       r.objective_identity, r.fill_model_version
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE w.id = :wid
                  AND w.winner_mode IN ('eval', 'pa')
                  AND r.optimization_mode = w.winner_mode
            """),
            {"wid": winner_id},
        ).fetchone()

    if not winner:
        return {"error": f"Winner {winner_id} not found"}

    # ── Retroactive sl_floor check (#1401) ──
    # Existing winners discovered before instrument_sl_floor existed may have
    # sub-floor sl_ticks (structural safety violation, not data degradation).
    sl_floor_violation = False
    sl_floor_min = None
    params = winner.parameters or {}
    raw_sl = params.get("sl_ticks")
    if raw_sl is not None:
        try:
            sl_ticks_val = int(raw_sl)
            floor_row = db.execute(
                text(
                    "SELECT min_sl_ticks FROM instrument_sl_floor"
                    " WHERE instrument_id = :id"
                ),
                {"id": winner.instrument_id},
            ).fetchone()
            if floor_row is not None:
                floor_min = int(floor_row[0])
                sl_floor_violation = sl_ticks_val < floor_min
                sl_floor_min = floor_min
            else:
                sl_floor_violation = True
                sl_floor_min = None
        except (ValueError, TypeError):
            pass

    winner_mode = getattr(winner, "winner_mode", None)
    optimization_mode = getattr(winner, "optimization_mode", None)
    if winner_mode not in {"eval", "pa"} or optimization_mode != winner_mode:
        return {"error": "winner has no exact supported optimization mode"}

    # Re-backtest on current data + evaluate Apex phases (real entry points —
    # #865). run_reeval_backtest returns {"error": ...} on any failure and never
    # raises, so a single bad winner cannot sink the nightly run.
    reeval_params = dict(winner.parameters or {})
    current_objective_identity = current_research_objective_identity(
        mode=winner_mode,
        settings=settings,
    )
    reeval_params.update(
        {
            "_reeval_winner_mode": winner_mode,
            "_reeval_objective_identity": current_objective_identity,
            "_reeval_account_size": getattr(settings, "ralph_apex_account_size", 50000),
            "_reeval_drawdown_type": getattr(settings, "ralph_apex_drawdown_type", "eod"),
        }
    )
    current = run_reeval_backtest(
        winner.strategy_type_id,
        winner.instrument_id,
        reeval_params,
        winner.base_timeframe,
        winner.contract_size,
    )
    if "error" in current:
        return {"error": current["error"]}

    # Original metrics
    original = {
        "net_profit": float(winner.net_profit or 0),
        "sharpe_ratio": float(winner.sharpe_ratio or 0),
        "max_drawdown": float(winner.max_drawdown or 0),
        "win_rate": float(winner.win_rate or 0),
        "apex_score": float(winner.optimization_score or 0),
    }

    # #1899 owns the stored-score epoch migration. The newly versioned Apex
    # result cannot be compared to an unversioned historical optimization_score
    # without risking a false degradation alert/feedback write. Keep storing the
    # current score for observation, but neutralize only the cross-epoch Apex
    # component until both sides carry a comparable typed version.
    original_provenance = getattr(winner, "provenance", None)
    epochs_match, epoch_reason = economic_epochs_comparable(
        original_provenance,
        current,
        winner_mode,
        getattr(winner, "objective_identity", None),
    )
    if epochs_match:
        comparison_original = dict(original)
        degradation = check_degradation(comparison_original, current)
        hard = check_hard_degradation(
            comparison_original,
            current,
            HardDegradationThresholds(
                profit_ratio=getattr(settings, "ralph_hard_degradation_profit_ratio", 0.25),
                sharpe_floor=getattr(settings, "ralph_hard_degradation_sharpe_floor", 0.0),
                apex_score_ratio=getattr(settings, "ralph_hard_degradation_apex_ratio", 0.5),
                min_trades=getattr(settings, "ralph_hard_degradation_min_trades", 20),
            ),
        )
    else:
        # No degradation, kill, transition, or feedback comparison is valid
        # across missing/mismatched typed economic epochs.
        comparison_original = dict(original)
        degradation = DegradationResult(
            is_degraded=False, reasons=[epoch_reason], metrics={}
        )
        hard = HardDegradationResult(is_hard=False, reasons=[], metrics={})

    # #878: comparable-data guard. The degradation verdicts above compare ABSOLUTE
    # metrics (net profit, Apex score) of the current re-backtest to the winner's
    # full-history discovery original — only valid when the current window spans a
    # comparable LENGTH. When the current re-backtest window is materially shorter
    # than the original discovery window (e.g. ralph-live's ~4-day cache vs a
    # ~1-year discovery window, #813), the verdict is a data-window artifact, not
    # real degradation. Mark it insufficient and NEUTRALIZE both the observe flag
    # (no false transition Telegram, no bandit live-feedback contribution — both key
    # off degradation_flag=TRUE) and the hard verdict (so arming auto-disable can
    # never mass-kill a whole live book on thin data).
    original_days = 0
    bt_start = winner.backtest_start
    bt_end = winner.backtest_end
    if bt_start is not None and bt_end is not None:
        try:
            original_days = int((bt_end - bt_start).days) + 1
        except Exception:  # noqa: BLE001
            original_days = 0
    current_days = int(current.get("data_days", 0) or 0)
    insufficient, insufficient_reason = assess_window_comparability(
        current_days,
        original_days,
        getattr(settings, "ralph_reeval_min_comparable_ratio", 0.9),
    )
    if insufficient and epochs_match:
        degradation = DegradationResult(
            is_degraded=False, reasons=[insufficient_reason], metrics=degradation.metrics
        )
        hard = HardDegradationResult(is_hard=False, reasons=[], metrics=hard.metrics)
        log.info(
            "winner_reeval_insufficient_comparable_data: winner_id=%s "
            "current_days=%d original_days=%d min_ratio=%.2f",
            winner_id, current_days, original_days,
            getattr(settings, "ralph_reeval_min_comparable_ratio", 0.9),
        )

    if insufficient and insufficient_reason not in degradation.reasons:
        degradation_reasons = [*degradation.reasons, insufficient_reason]
    else:
        degradation_reasons = degradation.reasons
    apex_epoch_note = epoch_reason if not epochs_match else (
        "economic_epoch_comparable: "
        f"{current.get('economics_epoch')}"
    )
    persisted_reasons = [*degradation_reasons, apex_epoch_note]

    # Store in winner_performance table
    today = date.today()
    with _get_db() as db:
        # Prior degradation state (most recent eval BEFORE today) — used for
        # transition alerts and the kill-path persistence guard.
        prior = db.execute(
            text("""
                SELECT degradation_flag FROM winner_performance
                WHERE winner_id = :wid AND eval_date < :today
                ORDER BY eval_date DESC
                LIMIT 1
            """),
            {"wid": winner_id, "today": today},
        ).fetchone()
        was_degraded_before = bool(prior[0]) if prior is not None else False

        db.execute(
            text("""
                INSERT INTO winner_performance
                (winner_id, eval_date,
                 current_net_profit, current_sharpe, current_profit_factor,
                 current_max_drawdown, current_win_rate, current_total_trades,
                 current_p1_pass_rate, current_p2_pass_rate, current_p3_pass_rate,
                 current_apex_score,
                 profit_delta, sharpe_delta, apex_score_delta,
                 degradation_flag, degradation_reason)
                VALUES
                (:wid, :date,
                 :np, :sr, :pf, :mdd, :wr, :tt,
                 :p1, :p2, :p3, :apex,
                 :pd, :sd, :ad,
                 :flag, :reason)
                ON CONFLICT (winner_id, eval_date) DO UPDATE SET
                    current_net_profit = EXCLUDED.current_net_profit,
                    current_sharpe = EXCLUDED.current_sharpe,
                    current_profit_factor = EXCLUDED.current_profit_factor,
                    current_max_drawdown = EXCLUDED.current_max_drawdown,
                    current_win_rate = EXCLUDED.current_win_rate,
                    current_total_trades = EXCLUDED.current_total_trades,
                    current_p1_pass_rate = EXCLUDED.current_p1_pass_rate,
                    current_p2_pass_rate = EXCLUDED.current_p2_pass_rate,
                    current_p3_pass_rate = EXCLUDED.current_p3_pass_rate,
                    current_apex_score = EXCLUDED.current_apex_score,
                    profit_delta = EXCLUDED.profit_delta,
                    sharpe_delta = EXCLUDED.sharpe_delta,
                    apex_score_delta = EXCLUDED.apex_score_delta,
                    degradation_flag = EXCLUDED.degradation_flag,
                    degradation_reason = EXCLUDED.degradation_reason
            """),
            {
                "wid": winner_id,
                "date": today,
                "np": current["net_profit"],
                "sr": current["sharpe_ratio"],
                "pf": current["profit_factor"],
                "mdd": current["max_drawdown"],
                "wr": current["win_rate"],
                "tt": current["total_trades"],
                "p1": current["p1_pass_rate"],
                "p2": current["p2_pass_rate"],
                "p3": current["p3_pass_rate"],
                "apex": current["apex_score"],
                "pd": current["net_profit"] - original["net_profit"]
                if epochs_match and not insufficient else None,
                "sd": current["sharpe_ratio"] - original["sharpe_ratio"]
                if epochs_match and not insufficient else None,
                "ad": (current["apex_score"] - original["apex_score"])
                if epochs_match and not insufficient else None,
                "flag": degradation.is_degraded,
                "reason": "; ".join(persisted_reasons),
            },
        )

    log.info(
        "winner_reeval_complete: winner_id=%s degraded=%s reasons=%s",
        winner_id, degradation.is_degraded,
        degradation.reasons if degradation.is_degraded else None,
    )

    return {
        "sl_floor_violation": sl_floor_violation,
        "sl_floor_min": sl_floor_min,
        "winner_id": winner_id,
        "current": current,
        "original": original,
        "was_degraded_before": was_degraded_before,
        "insufficient_comparable_data": insufficient,
        "current_days": current_days,
        "original_days": original_days,
        "economic_epoch_comparable": epochs_match,
        "apex_epoch_comparable": epochs_match,
        "apex_epoch_note": apex_epoch_note,
        "degradation": {
            "is_degraded": degradation.is_degraded,
            "reasons": degradation.reasons,
            "metrics": degradation.metrics,
        },
        "hard_degradation": {
            "is_hard": hard.is_hard,
            "reasons": hard.reasons,
            "metrics": hard.metrics,
        },
    }


async def run_daily_reeval(settings=None, no_telegram: bool = False) -> dict:
    """Re-evaluate all live-enabled winners.

    Adds three behaviors on top of the observe-only re-backtest:

      * Telegram on degradation_flag TRANSITIONS (a winner that was not degraded
        on its prior eval and is now flagged) — degradation is no longer silent.
      * A gated hard-degradation response: when ``ralph_degradation_auto_disable``
        is armed (DEFAULT FALSE, but TRUE in production via .env), a hard-degraded
        winner is handled by ``_auto_disable_winner()``, which since #1325 splits
        its seats:
          - MONEY seats (funded / eval account behind them) are KEPT RUNNING and the
            winner is barred from NEW assignment, with an operator-decision Telegram.
            There is no auto-removal path on a money seat, at any threshold.
          - SIM-ONLY seats keep the legacy orphan-safe ``demote_live_strategy()``
            disable (#83 open-position guard intact).
      * A retroactive model stop-floor detector. A sub-floor winner is logged and
        paged for an operator decision only; it NEVER disables a seat, demotes a
        strategy, or mutates the winner (#2022).
    """
    settings = settings or get_settings()

    with _get_db() as db:
        winners = db.execute(
            text("""
                SELECT DISTINCT w.id
                FROM winners w
                WHERE w.live_enabled = TRUE
                   OR w.id IN (SELECT winner_id FROM live_strategies WHERE is_enabled = TRUE)
            """)
        ).fetchall()

    winner_ids = [str(row.id) for row in winners]

    log.info("daily_reeval_starting: winners=%d", len(winner_ids))

    results = {}
    degraded = []
    transitions = []   # newly-degraded this run (was not degraded before)
    kill_candidates = []
    eval_errors = []   # winners that produced NO winner_performance row this run
    insufficient = []  # #878: window too short vs original — verdict suppressed
    sl_floor_violators = []     # #1401: sub-floor sl_ticks (structural, not degradation)

    for wid in winner_ids:
        # Per-winner isolation: a raise here (or an {"error": ...} return) must not
        # zero the whole run — #865, where every winner silently returned a
        # swallowed compute error and the job still reported errors=0.
        try:
            result = await reeval_winner(wid, settings=settings)
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"reeval raised: {exc}"}
            log.error("winner_reeval_raised: winner=%s err=%s", wid, exc)
        results[wid] = result

        # An error result means winner_performance got NOTHING for this winner.
        # Surface it loudly and count it so a systemic dead-API / data outage can
        # never again masquerade as a healthy 'errors=0' run.
        if "error" in result:
            eval_errors.append((wid, result["error"]))
            log.error("winner_reeval_no_write: winner=%s error=%s", wid, result["error"])
            continue

        # #878: a suppressed (insufficient-comparable-data) winner never sets the
        # observe flag or a hard verdict, so it is intrinsically excluded from
        # degraded/transitions/kill_candidates below AND from apply_live_feedback
        # (which keys off degradation_flag=TRUE). Count it for the summary/log.
        if result.get("insufficient_comparable_data"):
            insufficient.append(wid)

        deg = result.get("degradation", {})
        if deg.get("is_degraded"):
            degraded.append(wid)
            if not result.get("was_degraded_before"):
                transitions.append((wid, deg.get("reasons", [])))
        hard = result.get("hard_degradation", {})
        if should_hard_kill(
            HardDegradationResult(
                is_hard=bool(hard.get("is_hard")),
                reasons=hard.get("reasons", []),
                metrics=hard.get("metrics", {}),
            ),
            result.get("was_degraded_before", False),
            settings,
        ):
            kill_candidates.append((wid, hard.get("reasons", [])))

        # #1401: retroactive sl_floor check. A sub-floor winner is a structural
        # safety violation distinct from data-driven degradation. Not added to
        # kill_candidates (which gates behind ralph_degradation_auto_disable);
        # processed independently in its own enforcement block below.
        if result.get("sl_floor_violation"):
            sl_floor_violators.append((wid, result.get("sl_floor_min")))

    # A run where EVERY winner errored is the #865 signature — alert on it so the
    # dead-pipeline state is never silent again.
    if winner_ids and len(eval_errors) == len(winner_ids):
        log.error(
            "winner_reeval_ALL_FAILED: %d/%d winners produced no winner_performance "
            "row — nightly degradation pipeline wrote NOTHING", len(eval_errors),
            len(winner_ids),
        )
        send_telegram(
            "🚨 Ralph winner_reeval: ALL "
            f"{len(winner_ids)} winners failed to re-evaluate — "
            "winner_performance wrote 0 rows this run. Degradation detection is "
            "DEAD until fixed.\n"
            f"first error: {eval_errors[0][1][:200]}",
            no_telegram,
        )

    # #878: an all-insufficient run is the EXPECTED, SAFE state on a thin-data box
    # (ralph-live's ~4-day cache vs full-history discovery originals) — degradation
    # detection is correctly suppressed rather than mass-firing false positives. Log
    # it clearly for observability, but do NOT Telegram-spam (it is expected until
    # the box has full history, #813, or the job runs on ralph-discovery).
    if winner_ids and len(insufficient) == (len(winner_ids) - len(eval_errors)) \
            and insufficient:
        log.warning(
            "winner_reeval_ALL_INSUFFICIENT_COMPARABLE_DATA: %d/%d evaluated winners "
            "had a re-backtest window too short vs their discovery original — "
            "degradation verdicts SUPPRESSED (no alerts, no bandit feedback). "
            "Expected on a thin-data box; give it full history (#813) or run on "
            "ralph-discovery. See #878.",
            len(insufficient), len(winner_ids) - len(eval_errors),
        )

    # ── Retroactive model stop-floor observation (#1401, #2022) ──
    # A sub-floor sl_ticks value is a model guardrail violation, not evidence that a
    # currently enabled strategy must be changed without an operator. Keep it loud,
    # but do not route it through _auto_disable_winner(), demote_live_strategy(), or
    # assignment eligibility. Those mutations remain reserved for their independent
    # degradation/authorization/broker-protection paths.
    sl_floor_enabled_seats = []
    sl_floor_alert_details = []
    if sl_floor_violators:
        for wid, floor_min in sl_floor_violators:
            try:
                # Keep this optional observation in its own transaction. A failed
                # PostgreSQL SELECT aborts its transaction; catching it only after
                # the context exits prevents one violator from poisoning later
                # lookups or the independent degradation/auto-disable paths.
                with _get_db() as db:
                    seats = db.execute(
                        text(
                            "SELECT id FROM live_strategies"
                            " WHERE winner_id = :wid"
                            "   AND is_enabled = TRUE"
                            " ORDER BY id"
                        ),
                        {"wid": wid},
                    ).fetchall()
                    seat_ids = [
                        str(seat[0] if not hasattr(seat, "id") else seat.id)
                        for seat in seats
                    ]
            except Exception as exc:  # noqa: BLE001
                # The alert still goes out when the optional seat lookup fails.
                seat_ids = None
                log.error(
                    "winner_reeval_sl_floor_seat_lookup_failed: winner=%s err=%s",
                    wid, exc,
                )

            if seat_ids is None:
                seat_note = "enabled_seats=unavailable (lookup failed)"
            elif seat_ids:
                seat_note = f"enabled_seats={', '.join(seat_ids)}"
                sl_floor_enabled_seats.extend((wid, sid) for sid in seat_ids)
            else:
                seat_note = "enabled_seats=(none)"
            log.warning(
                "winner_reeval_model_stop_floor_violation: winner=%s "
                "instrument_sl_floor=%s %s — operator action required; "
                "no strategy or winner was changed automatically (#2022)",
                wid, floor_min, seat_note,
            )
            if len(sl_floor_alert_details) < STOP_FLOOR_ALERT_SAMPLE_CAP:
                sl_floor_alert_details.append(
                    f"winner={wid}; instrument_sl_floor={floor_min} ticks; {seat_note}"
                )

        omitted_violators = len(sl_floor_violators) - len(sl_floor_alert_details)
        alert_lines = [
            "🚨 Ralph MODEL STOP-FLOOR VIOLATIONS — operator action required",
            f"total_violators={len(sl_floor_violators)}",
            "sample:",
            *sl_floor_alert_details,
        ]
        if omitted_violators:
            alert_lines.append(
                f"... {omitted_violators} additional violator(s) omitted"
            )
        alert_lines.extend(
            [
                "No enabled strategy or winner was changed automatically.",
                "Review the stop floor and decide manually.",
            ]
        )
        send_telegram("\n".join(alert_lines), no_telegram)

    # Telegram on degradation transitions (observe surface — no mutation).
    for wid, reasons in transitions:
        send_telegram(
            "⚠️ Ralph degradation flag SET\n"
            f"winner={wid}\n"
            f"reasons: {'; '.join(reasons) if reasons else '(none)'}\n"
            "(observe-only re-backtest; no seat disabled by this alert)",
            no_telegram,
        )

    # Gated, orphan-safe auto-kill. Whole branch is inert unless the operator has
    # armed ralph_degradation_auto_disable (default FALSE).
    disabled_total = []
    deferred_total = []
    errors_total = []
    kept_total = []       # #1325: money seats deliberately left running
    blocked_total = []    # #1325: winners newly barred from new assignment
    if getattr(settings, "ralph_degradation_auto_disable", False) and kill_candidates:
        with _get_db() as db:
            for wid, reasons in kill_candidates:
                reason = "hard degradation: " + (
                    "; ".join(reasons) if reasons else "severe re-backtest degradation"
                )
                outcome = _auto_disable_winner(db, wid, reason)
                disabled_total.extend([(wid, s) for s in outcome["disabled"]])
                deferred_total.extend([(wid, s, r) for (s, r) in outcome["deferred"]])
                errors_total.extend([(wid, s, e) for (s, e) in outcome["errors"]])
                kept_total.extend([(wid, s, reason) for s in outcome["kept"]])
                blk = outcome.get("assignment_blocked")
                # Only page on the TRANSITION. A hard-degraded winner stays degraded
                # every subsequent night; re-alerting nightly would train the operator
                # to ignore the alert, which is how a real one gets missed.
                if blk and blk.get("newly_blocked"):
                    blocked_total.append((wid, reason))
                if blk and blk.get("error"):
                    errors_total.append((wid, None, f"assignment-block write failed: {blk['error']}"))

        # #1325 — the operator decision page. This is the alert that replaces the
        # silent removal: the seat is STILL TRADING, and a human has to decide.
        if kept_total or blocked_total:
            lines = [
                "🟡 Ralph HARD DEGRADATION — seat KEPT, your call",
                "",
                "Per your #1325 directive, a degraded strategy on a live-money account "
                "is NOT auto-removed. It is still trading right now.",
                "",
            ]
            for wid, reason in blocked_total:
                lines.append(f"winner={wid}")
                lines.append(f"  {reason}")
                seats_for_w = [s for (w, s, _r) in kept_total if w == wid]
                if seats_for_w:
                    lines.append(
                        f"  seat(s) LEFT ENABLED: {', '.join(str(s) for s in seats_for_w)}"
                    )
                lines.append("  → barred from NEW account assignment")
            lines.append("")
            lines.append(
                "Decide: leave it running, or pull it manually "
                "(demote_live_strategy) and assign a replacement."
            )
            send_telegram("\n".join(lines), no_telegram)

        if disabled_total:
            send_telegram(
                "🚨 Ralph AUTO-KILL: live seat(s) DISABLED on hard degradation\n"
                + "\n".join(f"winner={w} seat={s}" for (w, s) in disabled_total),
                no_telegram,
            )
        if deferred_total:
            send_telegram(
                "⚠️ Ralph AUTO-KILL DEFERRED (seat NOT disabled — see reason)\n"
                + "\n".join(
                    f"winner={w} seat={s}: {r}" for (w, s, r) in deferred_total
                )
                + "\nMost commonly an OPEN position (#83 orphan guard) — the seat "
                "was left live; close the position and it is killed on the next run.",
                no_telegram,
            )
        if errors_total:
            send_telegram(
                "❌ Ralph AUTO-KILL write FAILURE (seat NOT confirmed disabled)\n"
                + "\n".join(
                    f"winner={w} seat={s}: {e}" for (w, s, e) in errors_total
                ),
                no_telegram,
            )

    summary = {
        "total": len(winner_ids),
        # evaluated = winners that actually wrote a winner_performance row (NOT
        # len(results), which counts errored winners too — the #865 masking).
        "evaluated": len(winner_ids) - len(eval_errors),
        "eval_errors": len(eval_errors),
        "eval_error_ids": [w for (w, _e) in eval_errors],
        "degraded": len(degraded),
        "degraded_ids": degraded,
        "insufficient_comparable_data": len(insufficient),
        "insufficient_comparable_data_ids": insufficient,
        "transitions": len(transitions),
        "auto_disable_armed": bool(
            getattr(settings, "ralph_degradation_auto_disable", False)
        ),
        "kill_candidates": len(kill_candidates),
        "auto_disabled": len(disabled_total),
        "auto_deferred_open_position": len(deferred_total),
        "auto_kill_errors": len(errors_total),
        # #1325 — money seats left running, and winners barred from new assignment.
        "sl_floor_violators": len(sl_floor_violators),
        "sl_floor_violator_ids": [w for (w, _m) in sl_floor_violators],
        # #2022: model stop-floor detections are observation-only. Keep the
        # established disabled fields at zero for summary consumers, and expose the
        # enabled seats surfaced to the operator separately.
        "sl_floor_disabled_seats": 0,
        "sl_floor_disabled_seat_ids": [],
        "sl_floor_enabled_seats": len(sl_floor_enabled_seats),
        "sl_floor_enabled_seat_ids": [s for (_w, s) in sl_floor_enabled_seats],
        "money_seats_kept": len(kept_total),
        "money_seats_kept_ids": [s for (_w, s, _r) in kept_total],
        "assignment_blocked": len(blocked_total),
        "assignment_blocked_ids": [w for (w, _r) in blocked_total],
        "timestamp": datetime.utcnow().isoformat(),
    }

    log.info(
        "daily_reeval_complete: total=%d evaluated=%d eval_errors=%d degraded=%d "
        "insufficient_comparable_data=%d transitions=%d armed=%s killed=%d "
        "deferred=%d errors=%d",
        summary["total"], summary["evaluated"], summary["eval_errors"],
        summary["degraded"], summary["insufficient_comparable_data"],
        summary["transitions"], summary["auto_disable_armed"],
        summary["auto_disabled"], summary["auto_deferred_open_position"],
        summary["auto_kill_errors"],
    )

    # Issue #838 (H12): close the live->discovery loop. Now that today's
    # degradation verdicts are written, feed them back into the bandit priors.
    # Best-effort: a feedback failure must never sink the re-eval run.
    try:
        from src.jobs.live_feedback import apply_live_feedback

        feedback = apply_live_feedback()
        summary["live_feedback"] = feedback
        log.info(
            "daily_reeval_live_feedback: applied=%s unmapped=%s",
            feedback.get("applied"), feedback.get("skipped_unmapped"),
        )
    except Exception as e:  # noqa: BLE001
        log.error("daily_reeval_live_feedback_error: %s", e)
        summary["live_feedback"] = {"error": str(e)}

    return summary


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Ralph V4 Winner Re-Evaluation")
    parser.add_argument("--winner-id", help="Re-evaluate a specific winner")
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Suppress Telegram alerts (job still evaluates and, if armed, disables).",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.winner_id:
        result = asyncio.run(reeval_winner(args.winner_id))
    else:
        result = asyncio.run(run_daily_reeval(no_telegram=args.no_telegram))

    print(result)


if __name__ == "__main__":
    main()
