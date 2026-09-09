#!/usr/bin/env bash
# issue #1707 — sourced money-path backup table list is the single source of truth.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LIB="$ROOT/scripts/lib/money-path-backup-tables.sh"
[[ -f "$LIB" ]] || { echo "FAIL: missing $LIB"; exit 1; }

# shellcheck source=../lib/money-path-backup-tables.sh
source "$LIB"

PASS=0
ok() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
die() { echo "FAIL: $*" >&2; exit 1; }

[[ ${#MONEY_PATH_BACKUP_TABLES[@]} -gt 0 ]] || die "MONEY_PATH_BACKUP_TABLES is empty"
ok "list is non-empty (${#MONEY_PATH_BACKUP_TABLES[@]} tables)"

in_list() {
    local want="$1" t
    for t in "${MONEY_PATH_BACKUP_TABLES[@]}"; do
        [[ "$t" == "$want" ]] && return 0
    done
    return 1
}

for t in prop_farm_accounts prop_farm_payouts sim_accounts forward_test_bench \
         live_strategies live_positions bandit_weights winners nt_executions; do
    in_list "$t" || die "original table missing: $t"
done
ok "includes original 9"

for t in live_orders live_fills follower_copy_episodes; do
    in_list "$t" || die "expanded table missing: $t"
done
ok "includes live_orders, live_fills, follower_copy_episodes"

PRINTED="$(money_path_backup_tables | wc -l | tr -d ' ')"
[[ "$PRINTED" == "${#MONEY_PATH_BACKUP_TABLES[@]}" ]] || die "printer count $PRINTED != array ${#MONEY_PATH_BACKUP_TABLES[@]}"
ok "printer emits one name per array entry"

for t in runs optimizer_state nt_account_snapshots nt_tick_heartbeats live_bars \
         winner_fresh_trades winner_score_history winner_firm_scores live_strategies_audit; do
    in_list "$t" && die "excluded table was included: $t"
done
ok "excludes regenerable / large tables"

echo "PASS ($PASS assertions)"
