#!/usr/bin/env bash
# #1003 — Hermetic worker-count regression coverage for health-check.sh.
# Runs only its sourceable helper functions with synthetic mode/config files and
# process-family counts. It does not invoke Telegram, PostgreSQL, systemd, or a
# live host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/health-check.sh"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SCRIPT" ]] || die "health-check script not found: $SCRIPT"

# health-check.sh returns immediately when sourced, exposing only the pure
# worker-count helpers and avoiding every production integration.
# shellcheck disable=SC1090
source "$SCRIPT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
MODE_FILE="$WORK/mode.json"
ENV_FILE="$WORK/engine.env"
printf 'RALPH_EVAL_WORKERS=5\nRALPH_PA_WORKERS=7\n' > "$ENV_FILE"
UNIT_ENVIRONMENT='RALPH_EVAL_WORKERS=6 RALPH_PA_WORKERS=8 RALPH_WORKERS=14'

expected_from_fixture() {
    expected_worker_count "$MODE_FILE" "$ENV_FILE" "$UNIT_ENVIRONMENT"
}

assert_case() {
    local name="$1"
    local process_count="$2"
    local expected_info active_workers expected_workers alert

    expected_info="$(expected_from_fixture)"
    expected_workers="${expected_info%%|*}"
    active_workers="$(active_workers_from_process_count "$process_count")"
    alert=""
    if worker_count_is_short "$active_workers" "$expected_workers"; then
        alert="$(worker_shortfall_alert "$active_workers" "$expected_workers")"
    fi

    printf '%s|%s|%s|%s\n' "$expected_info" "$active_workers" "$expected_workers" "$alert"
}

# Exact configured count: coordinator + 12 workers must be healthy.
printf '{"eval_workers":5,"pa_workers":3,"refinement_workers":4}\n' > "$MODE_FILE"
RESULT="$(assert_case exact 13)"
[[ "$RESULT" == '12|mode.json|12|12|' ]] || die "exact count must be healthy; got: $RESULT"
ok "exact configured worker count does not alert"

# One missing worker is deliberately tolerated.
RESULT="$(assert_case one_short 12)"
[[ "$RESULT" == '12|mode.json|11|12|' ]] || die "one short must be healthy; got: $RESULT"
ok "one missing worker does not alert"

# Two missing workers must include actual and expected counts in the alert.
RESULT="$(assert_case two_short 11)"
[[ "$RESULT" == '12|mode.json|10|12|WORKER SHORTFALL - 10 worker(s) active (expected 12)' ]] \
    || die "two short must alert with accurate counts; got: $RESULT"
ok "two missing workers alert with active and expected counts"

# A malformed mode file must prefer the engine unit environment (not the
# health-check process or .env) and still alert when two workers are missing.
printf '{"eval_workers":5,"pa_workers":3,\n' > "$MODE_FILE"
RESULT="$(assert_case malformed 13)"
[[ "$RESULT" == '14|engine unit eval/PA environment|12|14|WORKER SHORTFALL - 12 worker(s) active (expected 14)' ]] \
    || die "malformed mode must prefer engine unit environment and alert; got: $RESULT"
ok "malformed mode file uses engine unit eval/PA environment"

# Missing mode file follows the same explicit fallback path.
rm "$MODE_FILE"
RESULT="$(assert_case missing 13)"
[[ "$RESULT" == '14|engine unit eval/PA environment|12|14|WORKER SHORTFALL - 12 worker(s) active (expected 14)' ]] \
    || die "missing mode must use engine unit environment and alert; got: $RESULT"
ok "missing mode file uses engine unit eval/PA environment"

# The legacy unit variable remains supported when dual-mode values are absent.
UNIT_ENVIRONMENT='RALPH_WORKERS=9'
RESULT="$(assert_case legacy_unit 8)"
[[ "$RESULT" == '9|engine unit legacy environment|7|9|WORKER SHORTFALL - 7 worker(s) active (expected 9)' ]] \
    || die "legacy engine unit environment must be honored; got: $RESULT"
ok "legacy engine unit worker count is honored"

echo "PASS: $PASS worker-count health-check cases"
