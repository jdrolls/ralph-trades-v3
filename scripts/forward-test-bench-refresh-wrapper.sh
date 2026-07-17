#!/usr/bin/env bash
# =============================================================================
# forward-test-bench-refresh-wrapper.sh
#
# F2 SHIPPED 2026-05-15 (commit on feat/f2-predicate-fills + PR closing issue #259):
# scripts/refresh_bench.ts type-checks clean, schema-conformance test + 7-scenario
# integration test green, local docker + dora-staging dry-runs exit 0. Timer is
# enabled in conservative dry-run posture; switch to live mode after ~3 successful
# refresh cycles (operator action — flip --emit-telegram + drop --dry-run if used).
#
# Wraps `bun scripts/refresh_bench.ts full --emit-telegram`, then records an
# observe-only #1099 evidence-velocity plan, with:
#   - gotcha #81 EXIT_CODE pattern (set -e + EXIT_CODE=$? is silently broken)
#   - STARTING Telegram line on every run (silence is diagnostic)
#   - FAILED  Telegram line on non-zero exit (ISC-51 — silent cron failure
#     is the worst mode per design ISA + feedback memo)
# Source spec: docs/forward-testing/PRD.md §7.4
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
# Resolve bun: an explicit BUN_BIN (unit EnvironmentFile / .env) wins; otherwise
# fall back to the first `bun` on PATH. The old hardcoded default was dora's home
# (/home/administrator/.bun/bin/bun), which does not exist on ralph-discovery where
# bun lives at /root/.bun/bin/bun — so the unit exited 127 every night after the
# dora cutover (issue #867). `|| true` keeps `command -v` from tripping `set -e`
# when bun is absent; the fail-loud guard below (after send_tg is defined) reports it.
BUN_BIN="${BUN_BIN:-$(command -v bun || true)}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

send_tg() {
    [ -z "${TELEGRAM_BOT_TOKEN}" ] && return 0
    [ -z "${TELEGRAM_CHAT_ID}"  ] && return 0
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=$1" \
        >/dev/null || true
}

# Fail loud if bun could not be resolved (issue #867). The old hardcoded
# /home/administrator/.bun/bin/bun exited 127 with no actionable signal on
# ralph-discovery. Name the host and the missing binary so the failure is
# self-explaining instead of a bare 127. Placed after send_tg is defined so the
# abort can reach Telegram.
if [ -z "${BUN_BIN}" ] || [ ! -x "${BUN_BIN}" ]; then
    _host="$(hostname 2>/dev/null || echo unknown-host)"
    _msg="🚨 forward-test-bench-refresh ABORTED on ${_host}: bun not found (BUN_BIN='${BUN_BIN}' unset/not-executable and no 'bun' on PATH). Install bun or set BUN_BIN in the unit EnvironmentFile (.env)."
    send_tg "${_msg}"
    echo "${_msg}" >&2
    exit 127
fi

# STARTING ping removed 2026-05-29 to cut daily Telegram noise; only a FAILED
# (non-zero exit) line and the bench digest reach Telegram now.

# ---------------------------------------------------------------------------
# Pre-step: reconcile sim_accounts against CrossTrade (issue #376)
#
# INSERTs missing SimRalph-* sims into sim_accounts so the bench picker
# always sees the full sim pool. Idempotent (ON CONFLICT DO NOTHING).
# Reserved names like SimRalph-test are skipped. Default --limit guards
# against runaway batch inserts.
#
# Same gotcha #81 EXIT_CODE-capture pattern as the main step. Reconcile is
# treated as best-effort — a non-zero exit emits a warning Telegram but does
# NOT abort the bench refresh; the picker still works with the existing pool.
# ---------------------------------------------------------------------------
RECONCILE_EXIT=0
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/reconcile_sim_accounts.ts" \
    || RECONCILE_EXIT=$?

if [ "${RECONCILE_EXIT}" -ne 0 ]; then
    send_tg "⚠️ reconcile_sim_accounts pre-step FAILED (exit=${RECONCILE_EXIT}) — bench refresh continuing with existing pool"
fi

# Gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts the script before
# capture. Use the `|| EXIT_CODE=$?` fallback pattern so a non-zero exit is
# captured into EXIT_CODE rather than terminating the script silently.
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/refresh_bench.ts" full --emit-telegram \
    || EXIT_CODE=$?

if [ "${EXIT_CODE}" -ne 0 ]; then
    send_tg "🚨 forward-test-bench-refresh FAILED (exit=${EXIT_CODE}) — investigate journalctl --user -u forward-test-bench-refresh"
    exit "${EXIT_CODE}"
fi

# #1099: this is deliberately part of the existing 00:00 UTC bench-refresh
# service, not a new timer. The prior chain has already produced its inputs:
# link-roundtrip (22:35) -> execution-verify (22:45) -> edge-validate (23:45)
# -> archetype-verify (23:55) -> bench refresh (00:00). Observe mode with
# --record persists an immutable plan and its actions but never applies a seat
# change. DATABASE_URL is inherited from the existing service environment.
ALLOCATOR_EXIT=0
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/evidence_velocity_allocator.ts" \
    --mode observe \
    --record \
    --input-as-of "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --max-age-hours 26 \
    || ALLOCATOR_EXIT=$?

if [ "${ALLOCATOR_EXIT}" -ne 0 ]; then
    send_tg "🚨 evidence-velocity-allocator FAILED (exit=${ALLOCATOR_EXIT}) after forward-test-bench-refresh — investigate journalctl --user -u forward-test-bench-refresh"
    exit "${ALLOCATOR_EXIT}"
fi

# Successful runs are silent unless refresh_bench.ts itself emits a digest.
exit 0
