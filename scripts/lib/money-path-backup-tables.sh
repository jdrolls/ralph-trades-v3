#!/usr/bin/env bash
# Shared money-path backup table inventory (#1707).
# Sourced by backup / inventory / restore-drill / tests. Safe to `source`.

# Irreplaceable + small FK targets. Reconstruction-impossible or cheap to dump.
# Deliberately excludes regenerable/large tables listed below.
MONEY_PATH_BACKUP_TABLES=(
    # Original 9 (#585)
    prop_farm_accounts
    prop_farm_payouts
    sim_accounts
    forward_test_bench
    live_strategies
    live_positions
    bandit_weights
    winners
    nt_executions
    # Newer execution
    live_orders
    live_fills
    live_signal_decisions
    live_risk_block_events
    execution_intents
    execution_transport_attempts
    execution_finality_events
    nt_order_events
    nt_rejection_events
    session_events
    # Copy path
    follower_copy_episodes
    follower_copy_route_halts
    copy_path_canary_leases
    # Capability / recovery (small, irreplaceable)
    production_capability_grants
    production_capability_leases
    production_capability_kill_switch
    production_capability_authorizations
    production_capability_intents
    production_capability_receipts
    production_capability_preconditions
    production_capability_risk_attestations
    production_capability_audit
    production_capability_issuer_config
    production_capability_execution_sources
    production_capability_receipt_outbox
    sim_recovery_intents
    sim_recovery_leases
    sim_recovery_grants
    sim_recovery_receipts
    sim_recovery_transitions
    sim_recovery_kill_switch
    sim_recovery_issuer_config
    # Other irreplaceable / small
    contract_preflight_validations
    payout_eligibility_snapshots
    eval_auto_transitions
    eval_manual_overrides
    blowout_events
    prop_farm_decisions
    executor_feature_flags
    canary_rollout_config
    firm_hft_policy
    firm_instrument_policy
    alert_fires
    alert_dedup
    # FK targets needed to restore the set without dangling names
    instruments
    strategy_types
    regimes
    forward_test_config
)

# Named exclusions: regenerable from the discovery engine / score pipeline.
MONEY_PATH_REGENERABLE_TABLES=(
    runs
    optimizer_state
    winner_fresh_trades
    winner_score_history
    winner_firm_scores
    live_strategies_audit
)

# Named exclusions: large append-only telemetry / bar caches.
MONEY_PATH_EXCLUDED_LARGE_TABLES=(
    nt_account_snapshots
    nt_tick_heartbeats
    live_bars
)

money_path_backup_tables() {
    printf '%s\n' "${MONEY_PATH_BACKUP_TABLES[@]}"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    money_path_backup_tables
fi
