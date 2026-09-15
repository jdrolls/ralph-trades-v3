#!/usr/bin/env python3
"""
Firm Score Worker — PRD 06

Nightly sweep (and one-time backfill) that keeps winner_firm_scores fresh
for every non-archived winner × every configured firm × every account size.

Priority order:
  1. Unscored rows (winner has no row for a firm/size pair yet)
  2. Version mismatch (score_version < CURRENT_SCORE_VERSION)
  3. Stale data (data_end_timestamp < latest bar - 1 day)

Batched: loads data + backtests ONCE per winner, then runs firm-specific
eval/PA sims per (firm, size). Shared backtest cuts per-op cost ~6x vs.
score_winner_for_firm() called serially.

CPU-polite: wrap via scripts/run-firm-score.sh with nice + ionice.

Usage:
    python scripts/firm_score_worker.py \
        --max-hours 4 \
        --account-sizes 50000,100000 \
        [--firm tradeify]
        [--run-mode nightly|backfill|manual]
        [--dry-run]
    python scripts/firm_score_worker.py --run-mode backfill --only-priority 1 --shard 0/8
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text

from src.database.connection import get_db
from src.core.firm_configs import (
    APEX_ACCOUNTS,
    ALL_FIRM_CONFIGS,
    CURRENT_SCORE_VERSION,
    FIRM_ECONOMIC_EVALUATION_VERSION,
    FIRM_SCORE_EPOCH,
    FIRM_SIMULATION_CONTRACT_VERSION,
    canonical_pa_lifecycle_contract_for_firm,
    get_firm_config,
    score_winner_all_firms_batched,
)
# Issue #862 (audit epic #826, C1): this nightly sweep is the SECOND producer of
# winner_firm_scores. Without the honest floor it would re-INSERT (priority 0) every
# net-losing winner that scripts/score_winners_for_firms.py demotes — resurrecting
# losers as funded candidates within one cycle. It shares the exact same
# fails_honest_floor predicate so the two producers can never disagree.
from src.core.honest_floor import (
    fails_honest_floor,
    DEFAULT_MIN_FRESH_PF,
    DEFAULT_MIN_FRESH_SCORE,
)


DEFAULT_ACCOUNT_SIZES = [50000, 100000]
STALE_DATA_THRESHOLD_DAYS = 1  # Re-score if data_end older than latest - N days
DEFAULT_MAX_HOURS = 4.0
# Error rows carry the current producer version so invalidating a stale valid row
# is not rejected by the DB's anti-regression fence.  error_message keeps them in
# the retry queue; a failed refresh therefore cannot leave a healthy-looking old
# score in place.
UNSCORED_SCORE_VERSION = CURRENT_SCORE_VERSION
TARGET_EPOCH_OBJECTIVE_IDENTITY = "firm-score:eval-pass-plus-pa-net-cash:v1"
TARGET_COST_MODEL_VERSION = "round-trip-cost/v2"
TARGET_FILL_MODEL_VERSION = "explicit-baseline-fill/v3"


def lifecycle_contracts_for_pairs(
    pairs: list[tuple[str, int]], winner_row,
) -> tuple[dict[tuple[str, int], object], dict[tuple[str, int], str]]:
    """Resolve only the canonical product identities supported by firm_configs.

    The error map is retained for publication provenance.  An absent contract
    is intentional and means unsupported product economics, never a zero score.
    """
    params = winner_row[2] if winner_row and isinstance(winner_row[2], dict) else {}
    strategy_contracts = float(params.get("contract_size", 1.0))
    contracts = {}
    errors = {}
    for firm, size in pairs:
        config = get_firm_config(firm, size)
        contract, error = canonical_pa_lifecycle_contract_for_firm(
            config, strategy_contracts
        )
        if contract is not None:
            contracts[(firm, size)] = contract
        if error is not None:
            errors[(firm, size)] = error
    return contracts, errors


def score_supported_economic_pairs(
    winner_id: str,
    pairs: list[tuple[str, int]],
    winner_row,
) -> tuple[dict, dict[tuple[str, int], str]]:
    """Backtest only pairs with a complete canonical lifecycle contract.

    Unsupported product economics are knowable before loading market data. Keep
    their explicit deferred reason, but do not spend a full winner backtest only
    to discover the same missing contract afterward. Mixed batches still score
    their supported pairs with the exact resolved contracts.
    """
    lifecycle_contracts, lifecycle_errors = lifecycle_contracts_for_pairs(
        pairs, winner_row
    )
    supported_pairs = [pair for pair in pairs if pair in lifecycle_contracts]
    batch: dict = {}
    if supported_pairs:
        scorer_parameters = inspect.signature(
            score_winner_all_firms_batched
        ).parameters.values()
        accepts_lifecycle_contracts = any(
            parameter.name == "lifecycle_contracts"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in scorer_parameters
        )
        supported_contracts = {
            pair: lifecycle_contracts[pair] for pair in supported_pairs
        }
        if accepts_lifecycle_contracts:
            batch = score_winner_all_firms_batched(
                winner_id,
                supported_pairs,
                winner_row,
                lifecycle_contracts=supported_contracts,
            )
        else:
            # Compatibility for lightweight source-test doubles with the former
            # three-argument signature. Production always takes the explicit
            # lifecycle path above.
            batch = score_winner_all_firms_batched(
                winner_id, supported_pairs, winner_row
            )
    for pair in pairs:
        if pair in lifecycle_contracts:
            continue
        reason = lifecycle_errors.get(pair) or "canonical product economics unavailable"
        batch[pair] = {"error": f"economic_evaluation_unavailable: {reason}"}
    return batch, lifecycle_errors


def _json_default(value):
    """Stable JSON fallback for timestamps/NumPy scalar values in provenance."""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def current_source_revision() -> str:
    """Return the immutable code revision stamped on published evidence."""
    configured = os.environ.get("RALPH_CODE_REVISION", "").strip()
    if configured:
        return configured
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root,
        check=False, capture_output=True, text=True, timeout=10,
    )
    revision = result.stdout.strip()
    if result.returncode != 0 or not revision:
        raise RuntimeError("cannot resolve immutable source revision for economic evidence")
    return revision


def economic_evaluation_key(
    winner_id: str,
    firm: str,
    account_size: int,
    result: dict,
    data_end_ts,
    execution_contract: dict | None,
    dataset_hash: str,
    target_epoch: str,
    source_revision: str | None = None,
) -> str:
    """Derive an immutable idempotency key from all economic input identity."""
    lifecycle = (result.get("simulation_contract") or {}).get("cash_lifecycle") or {}
    identity = {
        "winner_id": str(winner_id),
        "firm": firm,
        "account_size": int(account_size),
        "score_epoch": target_epoch,
        "economic_evaluation_version": FIRM_ECONOMIC_EVALUATION_VERSION,
        "objective_identity": economic_objective_identity(result),
        "simulation_contract_version": FIRM_SIMULATION_CONTRACT_VERSION,
        "data_end_timestamp": data_end_ts,
        "dataset_hash": dataset_hash,
        "source_revision": source_revision,
        "strategy_contracts": result.get("strategy_contracts"),
        "lifecycle_identity": {
            key: lifecycle.get(key)
            for key in ("firm", "product", "plan", "phase", "rule_version", "effective_date")
        },
        "execution_assumptions_hash": (execution_contract or {}).get("identity_hash"),
    }
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=_json_default)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def economic_objective_identity(result: dict) -> str:
    """Return the explicit objective fence for a corrected economic result."""
    mode = str(result.get("winner_mode") or "pa").strip().lower()
    if mode == "pa":
        return "pa:net_received_cash:v1"
    return f"{mode}:evaluation_score:v1"


def latest_data_date() -> datetime | None:
    """Proxy for 'how fresh is the backtester's input data.'

    engine/data/daily_bars/ gets a new YYYYMMDD_SYMBOL.parquet after every
    session close, so max filename date is a cheap freshness signal that
    does not require loading any data.
    """
    daily_dir = Path(__file__).resolve().parent.parent / "engine" / "data" / "daily_bars"
    if not daily_dir.exists():
        return None
    max_d = None
    for p in daily_dir.glob("*.parquet"):
        try:
            d = datetime.strptime(p.name.split("_", 1)[0], "%Y%m%d")
        except (ValueError, IndexError):
            continue
        if max_d is None or d > max_d:
            max_d = d
    return max_d


def valid_firm_size_pairs(firms: list[str], account_sizes: list[int]) -> list[tuple[str, int]]:
    """Keep only (firm, size) pairs that have an explicit score configuration."""
    pairs = []
    for f in firms:
        accounts = (
            (APEX_ACCOUNTS or ALL_FIRM_CONFIGS.get(f, {}))
            if f == "apex" else ALL_FIRM_CONFIGS.get(f, {})
        )
        for s in account_sizes:
            if s in accounts:
                pairs.append((f, s))
    return pairs


def queue_scope_key(
    firms: list[str], account_sizes: list[int],
    only_priority: set[int] | None, shard: tuple[int, int] | None,
    winner_id: str | None = None,
    include_archived: bool = False,
    include_honest_floor_failures: bool = False,
) -> str:
    """Canonical identity of the queue universe this run swept.

    `unscored_remaining` counts slots within whatever universe the run's flags
    selected, so two runs' backlogs are only comparable when that universe matches.
    `--firm`, `--account-sizes`, `--only-priority` and `--shard` each change it.
    Stamped into `firm_score_runs.notes` (an existing, otherwise-unused column — no
    migration, and no consumer reads it) so the convergence check can compare
    like-for-like instead of against an arbitrary predecessor row (#1232).
    """
    return (
        f"scope=firms:{','.join(sorted(firms))}"
        f";sizes:{','.join(str(s) for s in sorted(account_sizes))}"
        f";priority:{','.join(str(p) for p in sorted(only_priority)) if only_priority else 'all'}"
        f";shard:{f'{shard[0]}/{shard[1]}' if shard else 'none'}"
        f";winner:{winner_id or 'all'}"
        f";archived:{str(include_archived).lower()}"
        f";floor_failures:{str(include_honest_floor_failures).lower()}"
    )


def parse_only_priorities(value: str | None) -> set[int] | None:
    """Parse and validate the queue priority filter supplied by the CLI."""
    if value is None:
        return None
    try:
        priorities = {int(part.strip()) for part in value.split(",")}
    except ValueError as e:
        raise ValueError("must be a comma-separated list drawn from 0,1,2") from e
    if not priorities or priorities - {0, 1, 2}:
        raise ValueError("must be a non-empty comma-separated list drawn from 0,1,2")
    return priorities


def build_priority_queue(
    db, firms: list[str], account_sizes: list[int],
    latest_bar_date: datetime | None,
    shard: tuple[int, int] | None = None,
    only_priority: set[int] | None = None,
    winner_id: str | None = None,
    include_archived: bool = False,
    include_honest_floor_failures: bool = False,
    target_epoch_id: int | None = None,
) -> list[tuple[str, str, int, int]]:
    """Return list of (winner_id, firm, account_size, priority) needing work.

    priority: 0=unscored, 1=version mismatch, 2=stale data
    """
    stale_cutoff = None
    if latest_bar_date is not None:
        stale_cutoff = latest_bar_date - timedelta(days=STALE_DATA_THRESHOLD_DAYS)

    # Build the cross-join of (winner × firm × size) we ought to have,
    # then LEFT JOIN to find what's missing / stale / version-mismatched.
    # NOTE: SQLAlchemy text() gets confused mixing :name binds with ::cast
    #       syntax, so we format stale_cutoff literally (as a safe SQL
    #       literal or NULL) instead of binding it.
    stale_sql = (
        f"'{stale_cutoff.strftime('%Y-%m-%d %H:%M:%S')}'::timestamp"
        if stale_cutoff is not None else "NULL::timestamp"
    )

    # Build valid (firm, size) pairs as a VALUES list so we don't cross-join
    # impossible combos (e.g., MFFU has 50K only; Tradeify has 50K+100K).
    pairs = valid_firm_size_pairs(firms, account_sizes)
    if not pairs:
        return []
    pair_values_sql = ",\n                ".join(
        f"('{f}', {s})" for f, s in pairs
    )

    # Shard filter: deterministic partition by hash(winner_id) % M == N.
    # Lets N parallel workers split the queue with zero coordination.
    shard_filter = ""
    if shard is not None:
        n, m = shard
        shard_filter = f"AND (abs(hashtext(w.id::text)) % {m}) = {n}"
    winner_filter = "AND w.id = CAST(:winner_id AS uuid)" if winner_id else ""
    archive_filter = "" if include_archived else "AND w.status != 'archived'"

    # A current-version unsupported product is a resolved inventory state, not
    # a transient compute failure.  Retry it after a future score-version bump,
    # but do not turn every nightly sweep into an infinite unsupported loop.
    retryable_error_sql = """(
        wfs.error_message IS NOT NULL
        AND NOT (
            wfs.score_version = :current_version
            AND wfs.error_message LIKE 'economic_evaluation_unavailable:%'
        )
    )"""
    priority_predicates = {
        0: f"(wfs.id IS NULL OR {retryable_error_sql})",
        1: "wfs.score_version < :current_version",
        2: (f"({stale_sql} IS NOT NULL "
            "AND wfs.data_end_timestamp IS NOT NULL "
            f"AND wfs.data_end_timestamp < {stale_sql})"),
    }
    selected_priorities = (0, 1, 2) if only_priority is None else tuple(sorted(only_priority))
    selection_sql = "\n          OR ".join(
        priority_predicates[priority] for priority in selected_priorities
    )

    sql = f"""
        WITH winner_list AS (
            SELECT w.id::text AS winner_id, w.apex_potential_score,
                   w.fresh_score, w.fresh_profit_factor, w.edge_status
            FROM winners w
            WHERE TRUE
              {archive_filter}
              AND w.winner_mode IS NOT NULL
              {winner_filter}
              {shard_filter}
        ),
        firm_sizes AS (
            SELECT firm, account_size FROM (VALUES
                {pair_values_sql}
            ) AS fs(firm, account_size)
        ),
        needed AS (
            SELECT wl.winner_id, fs.firm, fs.account_size, wl.apex_potential_score,
                   wl.fresh_score, wl.fresh_profit_factor, wl.edge_status
            FROM winner_list wl
            CROSS JOIN firm_sizes fs
        )
        SELECT n.winner_id, n.firm, n.account_size,
               CASE
                 WHEN wfs.id IS NULL OR {retryable_error_sql} THEN 0
                 WHEN wfs.score_version < :current_version THEN 1
                 WHEN {stale_sql} IS NOT NULL
                      AND wfs.data_end_timestamp IS NOT NULL
                      AND wfs.data_end_timestamp < {stale_sql} THEN 2
                 ELSE -1
               END AS priority,
               n.apex_potential_score, n.fresh_score, n.fresh_profit_factor
        FROM needed n
        LEFT JOIN winner_firm_score_epoch_results wfs
          ON wfs.winner_id::text = n.winner_id
         AND wfs.firm = n.firm
         AND wfs.account_size = n.account_size
         AND wfs.economic_epoch_id = COALESCE(:target_epoch_id, -1)
        WHERE
          {selection_sql}
        ORDER BY
          CASE WHEN n.edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC,
          priority ASC,
          n.apex_potential_score DESC NULLS LAST,
          n.winner_id ASC,
          n.firm ASC,
          n.account_size ASC
    """

    query_params = {
        "current_version": CURRENT_SCORE_VERSION,
        # A missing target must fail closed as an entirely unscored queue,
        # never accidentally read another epoch's cache rows.
        "target_epoch_id": target_epoch_id,
    }
    if winner_id:
        query_params["winner_id"] = winner_id
    rows = db.execute(text(sql), query_params).fetchall()

    # The CASE priority labels have precedence (unscored, then version, then stale),
    # so SQL predicate selection alone can still return a row labeled with a different
    # priority. Drop it here to make --only-priority exact without changing the CASE.
    priority_filtered = [
        r for r in rows if only_priority is None or int(r[3]) in only_priority
    ]

    # Issue #862 honest floor: exclude net-losing winners (causal fresh_profit_factor
    # < 1.0) from the funded scoring queue, using the SAME predicate as
    # score_winners_for_firms.py so this nightly writer can't resurrect a demoted
    # loser. Fail-open on missing fresh (default) — a never-re-scored winner is still
    # scored — matching the batch job's default; the coverage-gap is logged.
    # r[4]=apex_potential_score, r[5]=fresh_score, r[6]=fresh_profit_factor.
    kept = priority_filtered if include_honest_floor_failures else [
        r for r in priority_filtered
        if not fails_honest_floor(
            r[5], r[6], DEFAULT_MIN_FRESH_SCORE, DEFAULT_MIN_FRESH_PF, require_fresh=False
        )
    ]
    excluded = len(priority_filtered) - len(kept)
    if excluded:
        print(f"[honest-floor] excluded {excluded}/{len(priority_filtered)} scoring target(s) "
              f"(fresh_profit_factor < {DEFAULT_MIN_FRESH_PF}) — net-losers are not "
              f"re-scored as funded candidates (#862)")

    return [(r[0], r[1], r[2], int(r[3])) for r in kept]


def resolve_target_epoch(db, epoch_key: str) -> int:
    """Resolve the one explicit prepared/active producer epoch.

    The worker must establish this fence before creating run telemetry or
    computing a candidate.  No epoch means no safe write target, so this is a
    hard failure rather than a legacy-cache fallback.
    """
    row = db.execute(text("""
        SELECT id, objective_identity, model_version, cost_model_version,
               fill_model_version, rule_version, source_revision,
               source_snapshot_id, source_snapshot_hash, data_as_of
          FROM economic_model_epoch_current_state
         WHERE epoch_key = :epoch_key
           AND state IN ('activated', 'prepared')
         ORDER BY CASE WHEN state = 'activated' THEN 0 ELSE 1 END, id DESC
         LIMIT 1
    """), {"epoch_key": epoch_key}).fetchone()
    if row is None:
        raise RuntimeError(
            f"no prepared/active economic model epoch for target {epoch_key!r}; "
            "refusing to compute or write unbound scores"
        )
    expected = (
        TARGET_EPOCH_OBJECTIVE_IDENTITY,
        FIRM_ECONOMIC_EVALUATION_VERSION,
        TARGET_COST_MODEL_VERSION,
        TARGET_FILL_MODEL_VERSION,
        FIRM_SIMULATION_CONTRACT_VERSION,
    )
    if tuple(row[1:6]) != expected:
        raise RuntimeError(
            f"prepared target epoch {epoch_key!r} does not match the corrected producer contract"
        )
    if any(not value for value in row[6:10]):
        raise RuntimeError(f"prepared target epoch {epoch_key!r} has incomplete source identity")
    if str(row[6]) != current_source_revision():
        raise RuntimeError(
            f"prepared target epoch {epoch_key!r} source revision does not match this worker"
        )
    return int(row[0])


def upsert_score(
    db, winner_id: str, firm: str, account_size: int,
    result: dict, data_end_ts, duration_ms: int, publication: dict | None = None,
):
    """Upsert one (winner, firm, size) row with full metadata."""
    publication = publication or {}
    params_publication = {
        "economic_epoch_id": publication.get("epoch_id"),
        "economic_evaluation_id": publication.get("evaluation_id"),
        "economic_objective_identity": publication.get("objective_identity"),
        "economic_provenance": json.dumps(
            publication.get("provenance") or {}, default=_json_default
        ),
        "economic_evaluated_at": publication.get("evaluated_at"),
        "economic_available_at": publication.get("available_at"),
        "economic_publication_status": publication.get(
            "publication_status", "error" if result.get("error") else "published"
        ),
    }
    if result.get("error"):
        db.execute(text("""
            INSERT INTO winner_firm_score_epoch_results
                (winner_id, firm, account_size, contract_compatible,
                 error_message, score_version, scoring_duration_ms, scored_at,
                 economic_epoch_id, economic_evaluation_id,
                 economic_objective_identity, economic_provenance,
                 economic_evaluated_at, economic_available_at,
                 economic_publication_status)
            VALUES
                (:wid, :firm, :acct, false, :err, :ver, :dur, NOW(),
                 :economic_epoch_id, :economic_evaluation_id,
                 :economic_objective_identity, CAST(:economic_provenance AS jsonb),
                 :economic_evaluated_at, :economic_available_at,
                 :economic_publication_status)
            ON CONFLICT (winner_id, firm, account_size, economic_epoch_id)
            DO UPDATE SET
                eval_pass_rate = NULL,
                eval_avg_days = NULL,
                eval_score = NULL,
                pa_survival_rate = NULL,
                pa_avg_cycles = NULL,
                pa_avg_extracted = NULL,
                pa_score = NULL,
                pa_consistency_violation_rate = NULL,
                contract_compatible = false,
                data_end_timestamp = NULL,
                score_version = EXCLUDED.score_version,
                error_message = EXCLUDED.error_message,
                scoring_duration_ms = EXCLUDED.scoring_duration_ms,
                session_calendar_id = NULL,
                session_calendar_version = NULL,
                simulation_contract_version = NULL,
                entry_window_version = NULL,
                early_closes_version = NULL,
                evaluation_expiry_version = NULL,
                evaluation_expiry_days = NULL,
                payout_qualifying_rule_version = NULL,
                payout_qualifying_days = NULL,
                payout_min_day_profit = NULL,
                economic_epoch_id = EXCLUDED.economic_epoch_id,
                economic_evaluation_id = EXCLUDED.economic_evaluation_id,
                economic_objective_identity = EXCLUDED.economic_objective_identity,
                economic_provenance = EXCLUDED.economic_provenance,
                economic_evaluated_at = EXCLUDED.economic_evaluated_at,
                economic_available_at = EXCLUDED.economic_available_at,
                economic_publication_status = EXCLUDED.economic_publication_status,
                scored_at = NOW()
            WHERE EXCLUDED.score_version >= winner_firm_score_epoch_results.score_version
        """), {
            "wid": winner_id, "firm": firm, "acct": account_size,
            "err": str(result["error"])[:500],
            "ver": UNSCORED_SCORE_VERSION, "dur": duration_ms,
            **params_publication,
        })
        return

    simulation_contract = result.get("simulation_contract") or {}
    entry_window = simulation_contract.get("entry_window") or {}
    evaluation_expiry = simulation_contract.get("evaluation_expiry") or {}
    payout_rule = simulation_contract.get("payout_qualifying_rule") or {}

    db.execute(text("""
        INSERT INTO winner_firm_score_epoch_results
            (winner_id, firm, account_size, eval_pass_rate, eval_avg_days,
             eval_score, pa_survival_rate, pa_avg_cycles, pa_avg_extracted,
             pa_score, pa_consistency_violation_rate, contract_compatible, data_end_timestamp,
             score_version, error_message, scoring_duration_ms,
             session_calendar_id, session_calendar_version,
             simulation_contract_version, entry_window_version, early_closes_version,
             evaluation_expiry_version, evaluation_expiry_days,
             payout_qualifying_rule_version, payout_qualifying_days, payout_min_day_profit,
             news_safe, news_pct_pnl, news_n_trades_in_lockout, scored_at,
             economic_epoch_id, economic_evaluation_id, economic_objective_identity,
             economic_provenance, economic_evaluated_at, economic_available_at,
             economic_publication_status)
        VALUES
            (:wid, :firm, :acct, :epr, :ead, :es, :psr, :pac, :pae, :ps, :pvr,
             :cc, :det, :ver, NULL, :dur,
             :session_calendar_id, :session_calendar_version,
             :simulation_contract_version, :entry_window_version, :early_closes_version,
             :evaluation_expiry_version, :evaluation_expiry_days,
             :payout_qualifying_rule_version, :payout_qualifying_days, :payout_min_day_profit,
             :news_safe, :news_pct_pnl, :news_n, NOW(),
             :economic_epoch_id, :economic_evaluation_id, :economic_objective_identity,
             CAST(:economic_provenance AS jsonb), :economic_evaluated_at,
             :economic_available_at, :economic_publication_status)
        ON CONFLICT (winner_id, firm, account_size, economic_epoch_id)
        DO UPDATE SET
            eval_pass_rate = EXCLUDED.eval_pass_rate,
            eval_avg_days = EXCLUDED.eval_avg_days,
            eval_score = EXCLUDED.eval_score,
            pa_survival_rate = EXCLUDED.pa_survival_rate,
            pa_avg_cycles = EXCLUDED.pa_avg_cycles,
            pa_avg_extracted = EXCLUDED.pa_avg_extracted,
            pa_score = EXCLUDED.pa_score,
            pa_consistency_violation_rate = EXCLUDED.pa_consistency_violation_rate,
            contract_compatible = EXCLUDED.contract_compatible,
            data_end_timestamp = EXCLUDED.data_end_timestamp,
            score_version = EXCLUDED.score_version,
            error_message = NULL,
            scoring_duration_ms = EXCLUDED.scoring_duration_ms,
            session_calendar_id = EXCLUDED.session_calendar_id,
            session_calendar_version = EXCLUDED.session_calendar_version,
            simulation_contract_version = EXCLUDED.simulation_contract_version,
            entry_window_version = EXCLUDED.entry_window_version,
            early_closes_version = EXCLUDED.early_closes_version,
            evaluation_expiry_version = EXCLUDED.evaluation_expiry_version,
            evaluation_expiry_days = EXCLUDED.evaluation_expiry_days,
            payout_qualifying_rule_version = EXCLUDED.payout_qualifying_rule_version,
            payout_qualifying_days = EXCLUDED.payout_qualifying_days,
            payout_min_day_profit = EXCLUDED.payout_min_day_profit,
            economic_epoch_id = EXCLUDED.economic_epoch_id,
            economic_evaluation_id = EXCLUDED.economic_evaluation_id,
            economic_objective_identity = EXCLUDED.economic_objective_identity,
            economic_provenance = EXCLUDED.economic_provenance,
            economic_evaluated_at = EXCLUDED.economic_evaluated_at,
            economic_available_at = EXCLUDED.economic_available_at,
            economic_publication_status = EXCLUDED.economic_publication_status,
            news_safe = EXCLUDED.news_safe,
            news_pct_pnl = EXCLUDED.news_pct_pnl,
            news_n_trades_in_lockout = EXCLUDED.news_n_trades_in_lockout,
            scored_at = NOW()
        WHERE EXCLUDED.score_version >= winner_firm_score_epoch_results.score_version
    """), {
        "wid": winner_id, "firm": firm, "acct": account_size,
        "epr": result["eval_pass_rate"], "ead": result["eval_avg_days"],
        "es": result["eval_score"], "psr": result["pa_survival_rate"],
        "pac": result["pa_avg_cycles"], "pae": result["pa_avg_extracted"],
        "ps": result["pa_score"], "pvr": result.get("pa_violation_rate", 0.0),
        "cc": bool(result["contract_compatible"]),
        "det": data_end_ts, "ver": CURRENT_SCORE_VERSION, "dur": duration_ms,
        "session_calendar_id": (
            result.get("session_calendar_contract") or {}
        ).get("calendar_id"),
        "session_calendar_version": (
            result.get("session_calendar_contract") or {}
        ).get("version"),
        "simulation_contract_version": simulation_contract.get("simulation_contract_version"),
        "entry_window_version": entry_window.get("version"),
        "early_closes_version": entry_window.get("early_closes_version"),
        "evaluation_expiry_version": evaluation_expiry.get("version"),
        "evaluation_expiry_days": evaluation_expiry.get("days"),
        "payout_qualifying_rule_version": payout_rule.get("version"),
        "payout_qualifying_days": payout_rule.get("days"),
        "payout_min_day_profit": payout_rule.get("minimum_profit"),
        # News-exposure columns: only populated for firm='bulenox' by the
        # scorer (V4.1.33 / issue #186). For all other firms the result dict
        # carries None — we pass through unchanged so the row stores NULL.
        "news_safe": result.get("news_safe"),
        "news_pct_pnl": result.get("news_pct_pnl"),
        "news_n": result.get("news_n_trades_in_lockout"),
        **params_publication,
    })


def record_economic_failure(
    db, winner_id: str, firm: str, account_size: int, error: object,
    target_epoch: str | None = None, optimization_mode: str | None = None,
) -> dict:
    """Record a retryable non-result against the prepared/active epoch."""
    epoch = db.execute(text("""
        SELECT id, objective_identity
          FROM economic_model_epoch_current_state
         WHERE epoch_key = :target_epoch
           AND state IN ('prepared', 'activated')
         LIMIT 1
    """), {"target_epoch": target_epoch or FIRM_SCORE_EPOCH}).fetchone()
    if epoch is None:
        raise RuntimeError("cannot record economic failure before an epoch is prepared")
    epoch_id, objective_identity = epoch[0], epoch[1]
    if objective_identity != TARGET_EPOCH_OBJECTIVE_IDENTITY:
        raise RuntimeError("prepared target epoch has the wrong composite objective")
    now = datetime.now(timezone.utc)
    reason = str(error)[:500]
    deferred_markers = (
        "unavailable", "unsupported", "ineligible", "missing", "insufficient",
        "not eligible", "no artifact",
    )
    status = "deferred" if any(marker in reason.lower() for marker in deferred_markers) else "error"
    mode = optimization_mode if optimization_mode in {"eval", "pa"} else None
    # The retry identity describes the logical candidate, not the mutable error
    # wording.  Status remains part of the database uniqueness key, so a
    # deferred candidate may later record one error state without accumulating
    # a new row every time an exception message changes.
    attempt_key = f"{winner_id}:{firm}:{int(account_size)}:{mode or 'unknown'}"
    provenance = {
        "producer": "scripts/firm_score_worker.py",
        "objective_identity": objective_identity,
        "error": reason,
    }
    db.execute(text("""
        INSERT INTO economic_evaluation_attempts
            (attempt_key, epoch_id, winner_id, firm, account_size,
            objective_identity, optimization_mode, status, reason, available_at, provenance, result)
        VALUES
            (:attempt_key, :epoch_id, :winner_id, :firm, :account_size,
             :objective_identity, :optimization_mode, :status, :reason, :available_at,
             CAST(:provenance AS jsonb), '{}'::jsonb)
        ON CONFLICT (epoch_id, attempt_key, status) DO NOTHING
    """), {
        "attempt_key": attempt_key,
        "epoch_id": epoch_id,
        "winner_id": winner_id,
        "firm": firm,
        "account_size": int(account_size),
        "objective_identity": objective_identity,
        "optimization_mode": mode,
        "status": status,
        "reason": reason,
        "available_at": now,
        "provenance": json.dumps(provenance, sort_keys=True),
    })
    return {
        "epoch_id": epoch_id,
        "objective_identity": objective_identity,
        "provenance": provenance,
        "evaluated_at": None,
        "available_at": now,
        "publication_status": status,
    }


def insert_economic_evaluation(
    db, winner_id: str, firm: str, account_size: int,
    result: dict, data_end_ts, execution_contract: dict | None,
    dataset_provenance: dict | None, target_epoch: str | None = None,
) -> None:
    """Append one corrected lifecycle result to the immutable economics ledger.

    This is deliberately an INSERT-only publication surface.  The unique
    evaluation key makes retries idempotent, while the epoch is part of that
    key so a later corrected model retains history instead of rewriting it.
    ``winner_firm_scores`` remains a derived compatibility cache; this table is
    the source for corrected economic consumers.
    """
    simulation_contract = result.get("simulation_contract") or {}
    lifecycle = simulation_contract.get("cash_lifecycle") or {}
    lifecycle_result = result.get("pa_cash_lifecycle") or {}
    # The migration intentionally has no representation for guessed product
    # economics: unsupported rows stay in winner_firm_scores with a visible
    # NULL economic score and are not published as valid evidence.
    if lifecycle_result.get("supported") is not True:
        raise RuntimeError("cannot publish unsupported corrected economic evidence")
    starts = result.get("pa_cash_lifecycle_starts") or ()
    execution = execution_contract or {}
    dataset = dataset_provenance or {}
    epoch_key = target_epoch or FIRM_SCORE_EPOCH
    cost_model = execution.get("cost") or {}
    fill_model = execution.get("fill") or {}
    product_rule_version = str(lifecycle_result.get("rule_version") or "").strip()
    rule_version = str(
        simulation_contract.get("simulation_contract_version")
        or FIRM_SIMULATION_CONTRACT_VERSION
    ).strip()
    data_as_of = data_end_ts
    required_identity = {
        "rule_version": rule_version,
        "product_rule_version": product_rule_version,
        "cost_model_version": cost_model.get("version"),
        "fill_model_version": fill_model.get("version"),
        "execution_assumptions_hash": execution.get("identity_hash"),
        "dataset_hash": dataset.get("dataset_hash"),
        "data_start_at": dataset.get("start"),
    }
    missing_identity = [
        key for key, value in required_identity.items()
        if not isinstance(value, str) or not value.strip()
    ]
    if data_as_of is None or missing_identity:
        raise RuntimeError(
            "cannot publish economic evidence with missing provenance: "
            + ", ".join((["data_as_of"] if data_as_of is None else []) + missing_identity)
        )
    source_revision = current_source_revision()
    candidate_source_snapshot_id = f"{epoch_key}:{dataset['dataset_hash']}"
    candidate_source_snapshot_hash = hashlib.sha256(json.dumps({
        "source_snapshot_id": candidate_source_snapshot_id,
        "source_revision": source_revision,
        # Hash stable semantic identities only.  Full provenance remains in
        # the ledger below, but it can contain host-specific absolute paths.
        "dataset_hash": dataset["dataset_hash"],
        "execution_assumptions_hash": execution["identity_hash"],
        "simulation_contract_version": simulation_contract.get(
            "simulation_contract_version", FIRM_SIMULATION_CONTRACT_VERSION
        ),
    }, sort_keys=True, default=_json_default).encode("utf-8")).hexdigest()
    cost_model_version = str(cost_model["version"])
    fill_model_version = str(fill_model["version"])
    model_version = FIRM_ECONOMIC_EVALUATION_VERSION
    objective_identity = economic_objective_identity(result)
    optimization_mode = str(result.get("winner_mode") or "pa").strip().lower()
    if optimization_mode not in {"eval", "pa"}:
        raise RuntimeError(f"unsupported optimization mode {optimization_mode!r}")
    # The epoch is an operator-prepared cutover boundary, never a per-candidate
    # hash.  Candidate dataset/mode identity remains on the immutable result.
    # The inventory activation owns prepare/activate.  A producer may only use
    # that exact target and must inherit the epoch's immutable source identity.
    epoch_row = db.execute(text("""
        SELECT e.id, e.objective_identity, e.model_version,
               e.cost_model_version, e.fill_model_version, e.rule_version,
               e.source_revision, e.source_snapshot_id, e.source_snapshot_hash,
               e.data_as_of
          FROM economic_model_epochs e
          JOIN economic_model_epoch_current_state s ON s.id = e.id
         WHERE e.epoch_key = :epoch_key
           AND s.state IN ('prepared', 'activated')
         LIMIT 1
    """), {"epoch_key": epoch_key}).fetchone()
    if epoch_row is None:
        raise RuntimeError(f"economic target epoch {epoch_key!r} is not prepared or active")
    epoch_id, epoch_objective, epoch_model, epoch_cost, epoch_fill, epoch_rule, epoch_revision, epoch_snapshot_id, epoch_snapshot_hash, epoch_data_as_of = epoch_row
    if epoch_objective != TARGET_EPOCH_OBJECTIVE_IDENTITY:
        raise RuntimeError(
            f"economic target epoch {epoch_key!r} has objective {epoch_objective!r}, "
            f"expected {TARGET_EPOCH_OBJECTIVE_IDENTITY!r}"
        )
    if epoch_data_as_of is None:
        raise RuntimeError(f"economic target epoch {epoch_key!r} has incomplete identity")
    actual_identity = (
        model_version, cost_model_version, fill_model_version, rule_version, source_revision
    )
    epoch_identity = (epoch_model, epoch_cost, epoch_fill, epoch_rule, epoch_revision)
    if actual_identity != epoch_identity:
        raise RuntimeError("producer economic identity does not match prepared target epoch")
    # Only manifest-level source snapshot/data-as-of identity comes from the
    # target epoch. Per-candidate dataset hashes remain in provenance.
    source_snapshot_id = epoch_snapshot_id
    source_snapshot_hash = epoch_snapshot_hash
    data_as_of = epoch_data_as_of

    net_distribution = lifecycle_result.get("net_cash_distribution") or ()
    numeric_distribution = sorted(float(value) for value in net_distribution)
    if not numeric_distribution or any(not math.isfinite(value) for value in numeric_distribution):
        raise RuntimeError(
            "cannot publish economic evidence without a finite complete-start distribution"
        )
    sample_count = int(lifecycle_result.get("complete_count") or len(numeric_distribution))
    if sample_count != len(numeric_distribution):
        raise RuntimeError(
            "economic complete_count does not match net_cash_distribution length"
        )
    censored_count = int(lifecycle_result.get("censored_or_unsupported_count") or 0)
    integrity_status = "partial" if censored_count else "valid"
    integrity_reasons = (["censored_or_unsupported_starts"] if censored_count else [])

    def percentile(percent: float):
        if not numeric_distribution:
            return None
        position = (len(numeric_distribution) - 1) * percent
        lower = int(position)
        upper = min(lower + 1, len(numeric_distribution) - 1)
        fraction = position - lower
        return numeric_distribution[lower] + (
            numeric_distribution[upper] - numeric_distribution[lower]
        ) * fraction

    net_stddev = None
    if len(numeric_distribution) > 1:
        mean = sum(numeric_distribution) / len(numeric_distribution)
        net_stddev = (
            sum((value - mean) ** 2 for value in numeric_distribution)
            / (len(numeric_distribution) - 1)
        ) ** 0.5
    fee_components = {
        "evaluation": 0.0,
        "activation": 0.0,
        "renewal": 0.0,
    }
    for start in starts:
        if not isinstance(start, dict) or start.get("data_censored"):
            continue
        for event in start.get("ledger") or ():
            if not isinstance(event, dict):
                continue
            kind = str(event.get("kind") or "")
            component = kind.removeprefix("cost_")
            if component in fee_components:
                fee_components[component] += float(event.get("prop_cost_delta") or 0.0)
    component_denominator = max(sample_count, 1)
    fee_components = {
        key: value / component_denominator for key, value in fee_components.items()
    }
    mean_transfer_costs = float(lifecycle_result.get("mean_transfer_costs") or 0.0)
    mean_incremental_prop_costs = float(
        lifecycle_result.get("mean_incremental_prop_costs") or 0.0
    )
    provenance = {
        "score_epoch": epoch_key,
        "epoch_key": epoch_key,
        "epoch_id": epoch_id,
        "economic_evaluation_version": FIRM_ECONOMIC_EVALUATION_VERSION,
        "simulation_contract": simulation_contract,
        "execution_contract": execution_contract,
        "dataset_provenance": dataset,
        "candidate_source_snapshot_id": candidate_source_snapshot_id,
        "candidate_source_snapshot_hash": candidate_source_snapshot_hash,
        "data_end_timestamp": data_end_ts,
        "trade_count": result.get("trade_count"),
        "strategy_contracts": result.get("strategy_contracts"),
        "lifecycle_resolution_error": result.get("lifecycle_resolution_error"),
        "winner_mode": result.get("winner_mode"),
        "objective_identity": objective_identity,
        "product_rule_version": product_rule_version,
        "fee_component_method": "mean-complete-start-ledgers-v1",
        "transaction_fee_note": (
            "transaction costs are already included in trade Profit and are "
            "not subtracted again by the cash lifecycle"
        ),
    }
    evaluation_key = economic_evaluation_key(
        winner_id, firm, account_size, result, data_end_ts, execution_contract,
        str(dataset["dataset_hash"]), epoch_key, source_revision,
    )
    evaluated_at = datetime.now(timezone.utc)
    available_at = evaluated_at
    evaluation_result = db.execute(text("""
        WITH evaluation_insert AS (
          INSERT INTO winner_economic_evaluations
            (evaluation_key, winner_id, epoch_id, objective_identity, optimization_mode,
             firm, product, plan, stage,
             account_size, horizon_days, currency,
             model_version, cost_model_version, fill_model_version, rule_version,
             product_rule_version,
             source_snapshot_id, source_snapshot_hash, source_revision,
             data_start_at, data_end_at, data_as_of, evaluated_at, available_at,
             gross_cash_received, trader_cash_received, account_withdrawal_debits,
             evaluation_fees,
             activation_fees, renewal_fees, payout_fees, transaction_fees,
             total_fees, net_received_cash, expected_purchase_outlay,
             uncertainty_method, effective_sample_size, sample_count, censored_count,
             net_cash_stddev, net_cash_p05, net_cash_p50, net_cash_p95,
             integrity_status, integrity_reasons, source_completeness,
             lifecycle_result, lifecycle_starts, provenance)
          VALUES
            (:evaluation_key, :winner_id, :epoch_id, :objective_identity, :optimization_mode,
             :firm, :product, :plan, :stage,
             :account_size, :horizon_days, :currency,
            :model_version, :cost_model_version, :fill_model_version, :rule_version,
            :product_rule_version,
             :source_snapshot_id, :source_snapshot_hash, :source_revision,
             :data_start_at, :data_end_at, :data_as_of, :evaluated_at, :available_at,
             :gross_cash_received, :trader_cash_received, :account_withdrawal_debits,
             :evaluation_fees,
             :activation_fees, :renewal_fees, :payout_fees, NULL,
             :total_fees, :net_received_cash, :expected_purchase_outlay,
             :uncertainty_method, :effective_sample_size, :sample_count, :censored_count,
             :net_cash_stddev, :net_cash_p05, :net_cash_p50, :net_cash_p95,
             :integrity_status, CAST(:integrity_reasons AS jsonb), :source_completeness,
             CAST(:lifecycle_result AS jsonb), CAST(:lifecycle_starts AS jsonb),
             CAST(:provenance AS jsonb))
          ON CONFLICT (evaluation_key) DO NOTHING
          RETURNING id
        ), evaluation_row AS (
          SELECT id FROM evaluation_insert
          UNION ALL
          SELECT id FROM winner_economic_evaluations
           WHERE evaluation_key = :evaluation_key
        ), attempt AS (
          INSERT INTO economic_evaluation_attempts
            (attempt_key, epoch_id, economic_evaluation_id, winner_id, firm,
             product, plan, stage, account_size, horizon_days, currency,
            objective_identity, optimization_mode, product_rule_version,
            status, evaluated_at, available_at,
             provenance, result)
          SELECT :evaluation_key, :epoch_id, id, :winner_id, :firm,
                 :product, :plan, :stage, :account_size, :horizon_days, :currency,
                 :objective_identity, :optimization_mode, :product_rule_version,
                 'completed', :evaluated_at, :available_at,
                 CAST(:provenance AS jsonb), CAST(:lifecycle_result AS jsonb)
            FROM evaluation_row
          ON CONFLICT (epoch_id, attempt_key, status) DO NOTHING
          RETURNING attempt_id
        )
        SELECT id FROM evaluation_row LIMIT 1
    """), {
        "evaluation_key": evaluation_key,
        "winner_id": winner_id,
        "epoch_id": epoch_id,
        "objective_identity": objective_identity,
        "optimization_mode": optimization_mode,
        "product_rule_version": product_rule_version,
        "firm": firm,
        "product": str(lifecycle_result["product"]),
        "plan": str(lifecycle_result["plan"]),
        "stage": "fresh_pa_conditional",
        "account_size": int(lifecycle_result["account_size"]),
        "horizon_days": int(lifecycle_result["observation_horizon_days"]),
        "currency": "USD",
        "model_version": model_version,
        "cost_model_version": cost_model_version,
        "fill_model_version": fill_model_version,
        "rule_version": rule_version,
        "source_snapshot_id": source_snapshot_id,
        "source_snapshot_hash": source_snapshot_hash,
        "source_revision": source_revision,
        "data_start_at": dataset["start"],
        "data_end_at": data_end_ts,
        "data_as_of": data_as_of,
        "evaluated_at": evaluated_at,
        "available_at": available_at,
        "gross_cash_received": lifecycle_result.get("mean_gross_withdrawals"),
        "trader_cash_received": lifecycle_result.get("mean_received_cash"),
        "account_withdrawal_debits": lifecycle_result.get("mean_gross_withdrawals"),
        "evaluation_fees": fee_components["evaluation"],
        "activation_fees": fee_components["activation"],
        "renewal_fees": fee_components["renewal"],
        "payout_fees": mean_transfer_costs,
        "total_fees": mean_incremental_prop_costs + mean_transfer_costs,
        "net_received_cash": lifecycle_result.get("mean_net_cash"),
        "expected_purchase_outlay": (
            fee_components["evaluation"] + fee_components["activation"]
        ),
        # Starts have overlapping calendar paths and are not independent.  The
        # square-root cap is intentionally conservative and versioned; copied
        # paths therefore cannot turn N nearby starts into N independent samples.
        "uncertainty_method": "overlapping-calendar-starts-sqrt-cap-v1",
        "effective_sample_size": float(sample_count ** 0.5),
        "sample_count": sample_count,
        "censored_count": censored_count,
        "net_cash_stddev": net_stddev,
        "net_cash_p05": percentile(0.05),
        "net_cash_p50": percentile(0.50),
        "net_cash_p95": percentile(0.95),
        "integrity_status": integrity_status,
        "integrity_reasons": json.dumps(integrity_reasons),
        "source_completeness": (
            sample_count / (sample_count + censored_count)
            if sample_count + censored_count else None
        ),
        "lifecycle_result": json.dumps(lifecycle_result, sort_keys=True, default=_json_default),
        "lifecycle_starts": json.dumps(starts, sort_keys=True, default=_json_default),
        "provenance": json.dumps(provenance, sort_keys=True, default=_json_default),
    })
    evaluation_id = evaluation_result.scalar()
    if evaluation_id is None:
        raise RuntimeError(f"economic evaluation {evaluation_key!r} was not published")
    return {
        "epoch_id": epoch_id,
        "evaluation_id": evaluation_id,
        "objective_identity": objective_identity,
        "provenance": provenance,
        "evaluated_at": evaluated_at,
        "available_at": available_at,
        "publication_status": "published" if integrity_status == "valid" else "deferred",
    }


def persist_winner_outcome(outcome: dict) -> None:
    """Persist and commit one computed winner outcome.

    This intentionally opens a short-lived DB session *after* the expensive
    backtest/simulation has completed.  One winner per session means an upsert
    or commit failure cannot hold or roll back progress from any other winner.
    """
    winner_id = outcome["winner_id"]
    pairs = outcome["pairs"]
    with get_db() as db:
        try:
            # The SAVEPOINT keeps a multi-slot winner atomic: an error in one
            # firm/size row rolls back every row for this winner, and no other
            # winner shares this short-lived transaction.
            with db.begin_nested():
                if outcome["error"] is not None:
                    for firm, size in pairs:
                        publication = record_economic_failure(
                            db, winner_id, firm, size, outcome["error"],
                            outcome.get("target_epoch"), outcome.get("optimization_mode"),
                        )
                        upsert_score(
                            db, winner_id, firm, size,
                            {"error": outcome["error"]}, None, 0, publication,
                        )
                else:
                    batch = outcome["batch"] or {}
                    for firm, size in pairs:
                        result = batch.get((firm, size), {"error": "missing from batch"})
                        if result.get("error") is None:
                            publication = insert_economic_evaluation(
                                db, winner_id, firm, size, result,
                                outcome["data_end_ts"],
                                outcome.get("backtest_execution_contract"),
                                outcome.get("dataset_provenance"),
                                outcome.get("target_epoch"),
                            )
                            upsert_score(
                                db, winner_id, firm, size,
                                result, outcome["data_end_ts"], outcome["per_pair_ms"],
                                publication,
                            )
                        else:
                            publication = record_economic_failure(
                                db, winner_id, firm, size, result.get("error"),
                                outcome.get("target_epoch"), result.get("winner_mode") or outcome.get("optimization_mode"),
                            )
                            upsert_score(
                                db, winner_id, firm, size,
                                result, outcome["data_end_ts"], outcome["per_pair_ms"],
                                publication,
                            )
            db.commit()
        except Exception:
            # A failed SAVEPOINT has already rolled back this winner's writes.
            # Roll back a failed outer commit too, then let main record a
            # durable-telemetry failure and continue with the next winner.
            try:
                db.rollback()
            except Exception:
                pass
            raise


def maybe_alert_divergence(
    previous_remaining, run_mode: str, remaining: int, time_budget_hit: bool,
    shard: tuple[int, int] | None,
) -> bool:
    """Alert when an unsharded run's durable backlog exceeds its predecessor.

    Issue #1232: the nightly sweep hit its time cap every night while
    unscored_remaining GREW (223,583 → 296,490 over ten runs) with no alarm. This
    is that alarm.

    ``previous_remaining`` is read by main()'s existing telemetry session rather
    than here, so this function opens no DB session of its own — the #541 hygiene
    guards assert this module's DB access stays in short-lived ``with get_db()``
    blocks, and a second session at the tail would break that shape for a value
    the telemetry session can hand over for free.

    Sharded runs are skipped: each shard writes its own firm_score_runs row under
    the same run_mode, so shard N would compare its shard-sized backlog against a
    sibling shard's — spurious in both directions, during exactly the
    ``--only-priority 1 --shard N/M`` backfill this alarm exists to motivate.
    Cross-scope comparison is prevented upstream by the ``notes = :scope`` filter
    on the predecessor query (see ``queue_scope_key``).

    KNOWN LIMITATION (pre-existing, deliberately not changed here): ``remaining``
    is ``total_needed - (committed_scored + committed_errors)``, so a slot that
    committed an ERROR row counts as progress even though a stale
    ``data_end_timestamp`` can make it eligible again next run. The delta is
    computed from the same metric on both sides, so that bias cancels for
    growth detection — but it does mean a permanently-stuck backlog can read flat
    and stay silent. Detecting flat-but-capped stagnation is a follow-up; this
    alarm covers the observed failure mode (monotonic growth, #1232).
    """
    try:
        if shard is not None:
            print("Convergence check skipped because this run is sharded.")
            return False
        if previous_remaining is None or remaining <= previous_remaining:
            return False

        delta = remaining - previous_remaining
        message = (
            f"Firm-score backlog diverged: previous remaining={previous_remaining}, "
            f"current remaining={remaining}, delta=+{delta}, run_mode={run_mode}, "
            f"time_cap_hit={time_budget_hit}. Drain version-mismatch work with "
            f"--only-priority 1 (issue #1232)."
        )
        print(f"🚨 FIRM SCORE SWEEP DIVERGED: {message}")
        notify_script = Path(__file__).resolve().parent / "notify.sh"
        try:
            result = subprocess.run(
                [
                    str(notify_script),
                    "--type", "firm_score_divergence",
                    "--subject", "firm-score-sweep",
                    "--severity", "WARNING",
                    "--source", "firm_score_worker",
                    "--message", message,
                ],
                timeout=30,
                check=False,
            )
            if result.returncode != 0:
                print(f"🚨 CRITICAL: convergence alert FAILED to send: exit "
                      f"{result.returncode}")
        except Exception as e:
            print(f"🚨 CRITICAL: convergence alert FAILED to send: {e}")
        return True
    except Exception as e:
        print(f"🚨 CRITICAL: convergence check FAILED: {e}")
        return False


def main():
    p = argparse.ArgumentParser(description="Nightly firm-score sweep")
    p.add_argument("--max-hours", type=float, default=DEFAULT_MAX_HOURS,
                   help=f"Wall-clock cap in hours (default {DEFAULT_MAX_HOURS})")
    p.add_argument("--account-sizes", type=str,
                   default=",".join(str(s) for s in DEFAULT_ACCOUNT_SIZES),
                   help="Comma-separated account sizes")
    p.add_argument("--firm", type=str, default=None,
                   help="Single firm only (default: all configured)")
    p.add_argument("--run-mode", type=str, default="nightly",
                   choices=["nightly", "backfill", "manual"])
    p.add_argument("--dry-run", action="store_true",
                   help="Score but don't persist")
    p.add_argument(
        "--target-epoch", type=str, default=None,
        help=f"Exact prepared/active corrected producer epoch (default {FIRM_SCORE_EPOCH!r})",
    )
    p.add_argument("--limit", type=int, default=0,
                   help="Cap total winners processed (0 = no cap)")
    p.add_argument("--winner-id", type=str,
                   help="Score one exact manifest winner UUID")
    p.add_argument("--include-archived", action="store_true",
                   help="Include archived winners in an explicit backfill")
    p.add_argument("--include-honest-floor-failures", action="store_true",
                   help="Audit candidates excluded by the live honest floor")
    p.add_argument("--shard", type=str, default=None,
                   help="Run only shard N/M (e.g. '0/8' through '7/8'). "
                        "Partitions by hash(winner_id). Lets N workers run in parallel.")
    p.add_argument(
        "--only-priority", type=str, default=None,
        help="Only process comma-separated queue priorities from 0,1,2",
    )
    args = p.parse_args()

    if (args.include_archived or args.include_honest_floor_failures) and args.run_mode != "backfill":
        print("ERROR: archived/honest-floor audit flags require --run-mode backfill")
        sys.exit(1)
    if args.winner_id:
        try:
            args.winner_id = str(uuid.UUID(args.winner_id))
        except ValueError:
            print("ERROR: --winner-id must be a UUID")
            sys.exit(1)

    try:
        only_priority = parse_only_priorities(args.only_priority)
    except ValueError as e:
        print(f"ERROR: bad --only-priority {args.only_priority!r}: {e}")
        sys.exit(1)

    shard: tuple[int, int] | None = None
    if args.shard:
        try:
            n_str, m_str = args.shard.split("/")
            shard = (int(n_str), int(m_str))
            if not (0 <= shard[0] < shard[1]):
                raise ValueError("N must be in [0, M)")
        except Exception as e:
            print(f"ERROR: bad --shard '{args.shard}': {e}")
            sys.exit(1)

    sizes = [int(s) for s in args.account_sizes.split(",") if s.strip()]
    if args.firm:
        if args.firm.lower() not in {*ALL_FIRM_CONFIGS, "apex"}:
            print(
                f"ERROR: unknown firm {args.firm!r}. "
                f"Known: {list(ALL_FIRM_CONFIGS) + ['apex']}"
            )
            sys.exit(1)
        firms = [args.firm.lower()]
    else:
        firms = sorted(ALL_FIRM_CONFIGS.keys())

    # Validate firm × size combos
    for f in firms:
        for s in sizes:
            try:
                get_firm_config(f, s)
            except KeyError as e:
                print(f"WARN: {e}")

    deadline = time.monotonic() + args.max_hours * 3600

    data_end_date = latest_data_date()
    print(f"Run mode: {args.run_mode}")
    print(f"Firms: {firms}")
    print(f"Account sizes: {sizes}")
    print(f"Latest data date (from daily_bars): {data_end_date}")
    print(f"Max hours: {args.max_hours}")
    print(f"Score version: {CURRENT_SCORE_VERSION}")
    print(f"Target epoch: {args.target_epoch or FIRM_SCORE_EPOCH}")
    print(f"Priority filter: {sorted(only_priority) if only_priority is not None else 'all'}")
    scope_key = queue_scope_key(
        firms, sizes, only_priority, shard, args.winner_id,
        args.include_archived, args.include_honest_floor_failures,
    )
    print(f"Queue scope: {scope_key}")
    print()

    run_id = None
    started_at = datetime.now()

    with get_db() as db:
        target_epoch_id = resolve_target_epoch(db, args.target_epoch or FIRM_SCORE_EPOCH)
        if not args.dry_run:
            result = db.execute(text("""
                INSERT INTO firm_score_runs
                    (started_at, run_mode, data_end_timestamp, notes)
                VALUES (:s, :m, :d, :scope)
                RETURNING id
            """), {"s": started_at, "m": args.run_mode, "d": data_end_date,
                   "scope": scope_key})
            run_id = result.scalar()
            db.commit()

        queue_kwargs = {
            "shard": shard,
            "winner_id": args.winner_id,
            "include_archived": args.include_archived,
            "include_honest_floor_failures": args.include_honest_floor_failures,
            "target_epoch_id": target_epoch_id,
        }
        if only_priority is not None:
            queue_kwargs["only_priority"] = only_priority
        queue = build_priority_queue(db, firms, sizes, data_end_date, **queue_kwargs)
        total_needed = len(queue)
        if total_needed == 0:
            shard_tag = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
            print(f"Queue{shard_tag}: {total_needed} (winner × firm × size) slots need scoring")
            print("Nothing to do. Exiting.")
            if run_id:
                db.execute(text("""
                    UPDATE firm_score_runs
                    SET finished_at = NOW(), scored = 0, errors = 0,
                        skipped = 0, unscored_remaining = 0,
                        time_budget_hit = false
                    WHERE id = :r
                """), {"r": run_id})
                db.commit()
            return

        # Group queue by winner so we batch all (firm, size) for one winner
        from collections import defaultdict
        by_winner: dict[str, list[tuple[str, int]]] = defaultdict(list)
        winner_order: list[str] = []
        for winner_id, firm, size, _prio in queue:
            if winner_id not in by_winner:
                winner_order.append(winner_id)
            by_winner[winner_id].append((firm, size))

        # ``winner_order`` holds winner ids as Python ``str`` (build_priority_queue
        # SELECTs ``w.id::text``). ``winners.id`` is a PG ``UUID`` column, so binding
        # a ``str`` list makes psycopg2 send ``text[]`` and PG has no ``uuid = text``
        # operator (#907: firm-score nightly crashed with
        # ``operator does not exist: uuid = text``). Cast the bind to ``uuid[]`` so the
        # comparison is uuid = uuid; the whole codebase keys winner_id as text elsewhere
        # (e.g. ``wfs.winner_id::text = n.winner_id``), so the str-keyed downstream dict
        # stays correct.
        # Use ``CAST(:ids AS uuid[])`` and NOT the ``:name`` + ``::`` juxtaposition —
        # SQLAlchemy text()'s bindparam regex breaks when a bind name is immediately
        # followed by a ``::`` cast (it drops the ``:ids`` bind and matches a phantom
        # ``:id``, raising a missing-parameter error). This is the exact footgun
        # documented at ~line 112 for ``stale_cutoff``; ``CAST(...)`` sidesteps it
        # entirely. (Verified: text()._bindparams keeps ``ids``.)
        winner_rows_raw = db.execute(text("""
            SELECT id, strategy_type_id, instrument_id, parameters,
                   apex_potential_score, winner_mode
            FROM winners
            WHERE id = ANY(CAST(:ids AS uuid[]))
        """), {"ids": winner_order}).fetchall()
        winner_rows: dict[str, tuple] = {
            str(r[0]): (r[1], r[2], r[3], r[4], r[5])
            for r in winner_rows_raw
        }

    # ---- firm-score queue DB session is now CLOSED ----
    shard_tag = f" [shard {shard[0]}/{shard[1]}]" if shard else ""
    print(f"Queue{shard_tag}: {total_needed} (winner × firm × size) slots need scoring")
    print(f"Grouped into {len(winner_order)} unique winners")
    print()

    scored = 0
    errors = 0
    skipped = 0
    time_budget_hit = False
    processed_winners = 0
    committed_scored = 0
    committed_errors = 0
    persist_failures = 0

    for winner_id in winner_order:
        if time.monotonic() >= deadline:
            time_budget_hit = True
            print(f"\n[TIME CAP] {args.max_hours}h reached; stopping")
            break

        if args.limit and processed_winners >= args.limit:
            print(f"\n[LIMIT] --limit {args.limit} reached; stopping")
            break

        pairs = by_winner[winner_id]
        wid_short = winner_id[:8]
        print(f"[{processed_winners+1}/{len(winner_order)}] {wid_short}"
              f" — {len(pairs)} slot(s): {pairs}")

        t0 = time.time()
        outcome = {
            "winner_id": winner_id,
            "pairs": pairs,
            "batch": None,
            "error": None,
            "data_end_ts": None,
            "per_pair_ms": 0,
            "elapsed_ms": 0,
            # Per-winner scored/error tallies so the PERSIST phase can credit ONLY the
            # winners that actually committed toward the durable telemetry totals (#541).
            "n_scored": 0,
            "n_errors": 0,
            "target_epoch": args.target_epoch or FIRM_SCORE_EPOCH,
            "optimization_mode": (
                winner_rows.get(winner_id)[4]
                if winner_rows.get(winner_id) else None
            ),
        }
        try:
            batch, lifecycle_errors = score_supported_economic_pairs(
                winner_id, pairs, winner_rows.get(winner_id)
            )
        except Exception as e:
            print(f"  BATCH ERROR: {e}")
            errors += len(pairs)
            outcome["error"] = str(e)[:500]
            outcome["n_errors"] = len(pairs)
        else:
            meta = batch.pop("__meta__", {})
            data_end_ts = meta.get("data_end_timestamp")
            elapsed_ms = int((time.time() - t0) * 1000)
            per_pair_ms = elapsed_ms // max(len(pairs), 1)
            outcome.update({
                "batch": batch,
                "data_end_ts": data_end_ts,
                "per_pair_ms": per_pair_ms,
                "elapsed_ms": elapsed_ms,
                "backtest_execution_contract": meta.get("backtest_execution_contract"),
                "dataset_provenance": meta.get("dataset_provenance"),
            })

            for (firm, size) in pairs:
                result = batch.get((firm, size), {"error": "missing from batch"})
                if result.get("error") is None:
                    winner_row = winner_rows.get(winner_id)
                    params = winner_row[2] if winner_row and isinstance(winner_row[2], dict) else {}
                    result["strategy_contracts"] = float(params.get("contract_size", 1.0))
                    result["trade_count"] = meta.get("trade_count")
                    result["lifecycle_resolution_error"] = lifecycle_errors.get((firm, size))
                    lifecycle_result = result.get("pa_cash_lifecycle") or {}
                    if (
                        "pa_cash_lifecycle" in result
                        and lifecycle_result.get("supported") is not True
                    ):
                        reason = (
                            lifecycle_result.get("unsupported_reason")
                            or lifecycle_errors.get((firm, size))
                            or "corrected economic lifecycle is unavailable"
                        )
                        result["error"] = f"economic_evaluation_unavailable: {reason}"
                if result.get("error") is not None:
                    errors += 1
                    print(f"  {firm}/{size}: ERROR - {result['error']}")
                else:
                    scored += 1
                    compat = result["contract_compatible"]
                    tag = "" if compat else " [incompat]"
                    print(f"  {firm}/{size}: eval={result['eval_pass_rate']*100:.0f}%"
                          f" (score={result['eval_score']:.1f})"
                          f" pa_surv={result['pa_survival_rate']*100:.0f}%"
                          f" pa_score={result['pa_score']:.1f}{tag}")

            # Mirror the global scored/errors tally per winner (missing-from-batch counts
            # as an error, exactly like the loop above) so durable telemetry credits only
            # outcomes whose isolated persistence actually committed.
            outcome["n_scored"] = sum(
                1 for (firm, size) in pairs
                if batch.get((firm, size), {"error": "missing from batch"}).get("error") is None
            )
            outcome["n_errors"] = len(pairs) - outcome["n_scored"]
            print(f"  ({elapsed_ms}ms total, {per_pair_ms}ms/slot)")

        processed_winners += 1

        if not args.dry_run:
            try:
                persist_winner_outcome(outcome)
            except Exception as e:
                # This outcome's SAVEPOINT / transaction was rolled back. Continue so
                # later winners can still bank progress, but exit non-zero at the end.
                print(f"  🚨 CRITICAL: firm_score_worker persist FAILED for "
                      f"{winner_id[:8]} — 0 of {len(pairs)} firm scores persisted: {e}")
                persist_failures += 1
            else:
                committed_scored += outcome["n_scored"]
                committed_errors += outcome["n_errors"]

    finished_at = datetime.now()
    # Remaining is based only on outcomes whose own transaction committed, so an
    # internal time-cap reports the durable backlog rather than optimistic compute work.
    remaining = max(total_needed - (committed_scored + committed_errors), 0)

    previous_remaining = None
    if not args.dry_run and run_id:
        with get_db() as db:
            # Read the preceding matching run's durable backlog BEFORE stamping our own,
            # so the convergence check below needs no second DB session (#1232 / #541).
            # `notes = :scope` keeps the comparison like-for-like: a run scoped to one
            # firm, one account size, one priority class or one shard has a backlog
            # that is not comparable to a full sweep's, and comparing across scopes
            # would both fire falsely and mask real divergence.
            previous_remaining = db.execute(text("""
                SELECT unscored_remaining FROM firm_score_runs
                WHERE run_mode = :m AND notes = :scope
                  AND id <> :id AND unscored_remaining IS NOT NULL
                ORDER BY started_at DESC LIMIT 1
            """), {"m": args.run_mode, "scope": scope_key, "id": run_id}).scalar()
            db.execute(text("""
                UPDATE firm_score_runs
                SET finished_at = :f, scored = :s, errors = :e,
                    skipped = :sk, unscored_remaining = :r,
                    time_budget_hit = :t
                WHERE id = :id
            """), {
                "f": finished_at, "s": committed_scored, "e": committed_errors,
                "sk": skipped, "r": remaining, "t": time_budget_hit,
                "id": run_id,
            })
            db.commit()

    print()
    print("=" * 60)
    print(f"RUN SUMMARY ({args.run_mode})")
    print("=" * 60)
    print(f"  Duration:        {(finished_at - started_at).total_seconds()/60:.1f} min")
    print(f"  Winners:         {processed_winners}/{len(winner_order)}")
    print(f"  Scored:          {scored}")
    print(f"  Errors:          {errors}")
    if not args.dry_run:
        print(f"  Persisted:       scored={committed_scored} errors={committed_errors}")
        print(f"  Persist failures:{persist_failures}")
    print(f"  Time cap hit:    {time_budget_hit}")
    print(f"  Slots remaining: {remaining}")
    if args.dry_run:
        print("  (dry-run — no changes persisted)")

    # Check convergence only for persisted runs, after both telemetry and the human
    # summary are complete. Divergence is operationally urgent but does not alter
    # this worker's established exit-code semantics.
    if not args.dry_run and run_id:
        maybe_alert_divergence(
            previous_remaining, args.run_mode, remaining, time_budget_hit, shard,
        )

    # Escalate: a persist failure means firm scores silently did NOT land while the run
    # otherwise looks healthy. Surface it loudly and exit non-zero so the cron wrapper /
    # systemd unit reports FAILED instead of green (the run-firm-score.sh wrapper exec's
    # this script, so a non-zero exit propagates).
    if persist_failures:
        print(f"\n🚨 CRITICAL: firm_score_worker — {persist_failures} winner(s) FAILED to "
              f"persist; firm scores NOT written. Investigate before trusting the "
              f"leaderboard.")
        sys.exit(1)


if __name__ == "__main__":
    main()
