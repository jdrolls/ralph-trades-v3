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
COVERAGE_GAP_EXIT=0
GUARD_REFUSAL_EXIT=0
CATALOG_PUBLISH_EXIT=0
ALLOCATOR_EXTRA_ARGS=()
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
# The catalog exporter imports engine modules and SQLAlchemy, both supplied by the
# engine venv on ralph-discovery. Do not fall back to host /usr/bin/python3.
CATALOG_PYTHON_BIN="${CATALOG_PYTHON_BIN:-${PROJECT_ROOT}/engine/.venv/bin/python}"
CATALOG_EXPECT_DATABASE="${CATALOG_EXPECT_DATABASE:-ralph}"

send_tg() {
    local msg="$1" alert_type="${2:-forward_test_bench_refresh}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/forward-test-bench-refresh-wrapper.sh --message "$msg" \
        --parse-mode none --silent-on-missing-creds >/dev/null || true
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

# #1462: regenerate capacity from the certifier's parquet/DataLoader source before
# allocation. This is intentionally fail-open: live_bars remains the documented
# fallback if the engine venv/cache is unavailable.
REGIME_CAPACITY_SNAPSHOT_EXIT=0
if [ ! -x "${CATALOG_PYTHON_BIN}" ]; then
    _msg="⚠️ regime capacity snapshot unavailable: engine venv Python not executable (${CATALOG_PYTHON_BIN}); capacity measurement degrades to live_bars"
    send_tg "${_msg}"
    echo "${_msg}" >&2
else
    "${CATALOG_PYTHON_BIN}" "${PROJECT_ROOT}/scripts/regime_capacity_snapshot.py" \
        || REGIME_CAPACITY_SNAPSHOT_EXIT=$?
    if [ "${REGIME_CAPACITY_SNAPSHOT_EXIT}" -ne 0 ]; then
        _msg="⚠️ regime capacity snapshot FAILED (exit=${REGIME_CAPACITY_SNAPSHOT_EXIT}); capacity measurement degrades to live_bars"
        send_tg "${_msg}"
        echo "${_msg}" >&2
    fi
fi

# Gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts the script before
# capture. Use the `|| EXIT_CODE=$?` fallback pattern so a non-zero exit is
# captured into EXIT_CODE rather than terminating the script silently.
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/refresh_bench.ts" full --emit-telegram \
    || EXIT_CODE=$?

if [ "${EXIT_CODE}" -eq 7 ]; then
    # #1431/#1441: a firm holds non-terminal prop_farm_accounts rows without forward-test
    # bench coverage. Page loudly, but DO NOT abort — the bench steps all succeeded,
    # and skipping the #1198 catalog verification + #1099 allocator every night until
    # the config is fixed would starve unrelated evidence pipelines.
    send_tg "🚨 forward-test-bench: FORWARD-TEST COVERAGE GAP (exit=${EXIT_CODE}) — a firm holds non-terminal prop_farm_accounts rows without forward-test bench coverage (no/disabled config capacity, or its bench decayed to zero and the first-run guard will not refill it). Run: bun scripts/refresh_bench.ts status. Downstream catalog/allocator steps still ran."
    COVERAGE_GAP_EXIT="${EXIT_CODE}"
    EXIT_CODE=0
elif [ "${EXIT_CODE}" -eq 8 ]; then
    # #375: guard refused before its mutation, so catalog verification and the
    # observe-only allocator remain safe to run.
    send_tg "🚨 forward-test-bench: SAFETY-GUARD REFUSAL (exit=${EXIT_CODE}) — mass-disable blast radius / real-account link refused; no write executed. Downstream catalog + allocator steps still ran. Investigate: journalctl --user -u forward-test-bench-refresh"
    GUARD_REFUSAL_EXIT="${EXIT_CODE}"
    # A guard refusal rolls back selected retires, so enabled bench seats are
    # untrustworthy. A coverage gap ran correctly and must not degrade them.
    ALLOCATOR_EXTRA_ARGS=(--bench-refresh-degraded)
    EXIT_CODE=0
elif [ "${EXIT_CODE}" -ne 0 ]; then
    send_tg "🚨 forward-test-bench-refresh FAILED (exit=${EXIT_CODE}) — investigate journalctl --user -u forward-test-bench-refresh"
    exit "${EXIT_CODE}"
fi

# #1198: Content-addressed snapshots have no wall-clock freshness guarantee.
# Before recording a plan, rebuild the canonical catalog from current authorities
# in the engine venv, validate it through the snapshot pipeline, and pass its hash
# to the allocator for equality against the persisted is_current snapshot. Export
# is repeatable-read/read-only; this sync invocation is validation-only. The
# publication step that follows the hash read is the only writer (#1099).
if [ ! -x "${CATALOG_PYTHON_BIN}" ]; then
    _msg="🚨 catalog content verification ABORTED: engine venv Python not executable (${CATALOG_PYTHON_BIN}); allocator was not invoked"
    send_tg "${_msg}"
    echo "${_msg}" >&2
    exit 127
fi
CATALOG_WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/forward-test-catalog.XXXXXX")" || {
    _msg="🚨 catalog content verification ABORTED: unable to create temporary artifact directory; allocator was not invoked"
    send_tg "${_msg}"
    echo "${_msg}" >&2
    exit 1
}
trap 'rm -rf "${CATALOG_WORKDIR}"' EXIT
CATALOG_SOURCE="${CATALOG_WORKDIR}/source.json"
CATALOG_SNAPSHOT="${CATALOG_WORKDIR}/snapshot.json"
CATALOG_VERIFY_EXIT=0
"${CATALOG_PYTHON_BIN}" "${PROJECT_ROOT}/scripts/archetype_catalog_export.py" \
    --database-url "${DATABASE_URL:-}" \
    --expect-database "${CATALOG_EXPECT_DATABASE}" \
    --output "${CATALOG_SOURCE}" \
    || CATALOG_VERIFY_EXIT=$?
if [ "${CATALOG_VERIFY_EXIT}" -ne 0 ]; then
    send_tg "🚨 catalog content verification FAILED during export (exit=${CATALOG_VERIFY_EXIT}) — allocator was not invoked"
    exit "${CATALOG_VERIFY_EXIT}"
fi
chmod 0444 "${CATALOG_SOURCE}" || {
    send_tg "🚨 catalog content verification FAILED while locking export artifact — allocator was not invoked"
    exit 1
}

CATALOG_VERIFY_EXIT=0
"${CATALOG_PYTHON_BIN}" "${PROJECT_ROOT}/scripts/archetype_catalog_snapshot.py" \
    --input "${CATALOG_SOURCE}" \
    --output "${CATALOG_SNAPSHOT}" \
    || CATALOG_VERIFY_EXIT=$?
if [ "${CATALOG_VERIFY_EXIT}" -ne 0 ]; then
    send_tg "🚨 catalog content verification FAILED during snapshot (exit=${CATALOG_VERIFY_EXIT}) — allocator was not invoked"
    exit "${CATALOG_VERIFY_EXIT}"
fi
chmod 0444 "${CATALOG_SNAPSHOT}" || {
    send_tg "🚨 catalog content verification FAILED while locking snapshot artifact — allocator was not invoked" forward_test_bench_catalog_lock_failed CRITICAL
    exit 1
}

CATALOG_VERIFY_EXIT=0
"${CATALOG_PYTHON_BIN}" "${PROJECT_ROOT}/scripts/archetype_catalog_sync.py" "${CATALOG_SNAPSHOT}" \
    || CATALOG_VERIFY_EXIT=$?
if [ "${CATALOG_VERIFY_EXIT}" -ne 0 ]; then
    send_tg "🚨 catalog content verification FAILED during validation (exit=${CATALOG_VERIFY_EXIT}) — allocator was not invoked"
    exit "${CATALOG_VERIFY_EXIT}"
fi

CATALOG_HASH=""
CATALOG_VERIFY_EXIT=0
CATALOG_HASH="$("${CATALOG_PYTHON_BIN}" - "${CATALOG_SNAPSHOT}" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    snapshot_hash = json.load(handle).get("snapshot_hash")
if not isinstance(snapshot_hash, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", snapshot_hash):
    raise SystemExit("snapshot_hash is not a canonical SHA-256 hash")
print(snapshot_hash)
PY
)" || CATALOG_VERIFY_EXIT=$?
if [ "${CATALOG_VERIFY_EXIT}" -ne 0 ]; then
    send_tg "🚨 catalog content verification FAILED while reading snapshot hash (exit=${CATALOG_VERIFY_EXIT}) — allocator was not invoked"
    exit "${CATALOG_VERIFY_EXIT}"
fi

# #1099: publish the snapshot that was just rebuilt and validated, so the plan
# below is built on the catalog derived from tonight's authorities.
#
# Why this must be scheduled and not left to a reviewed operator apply: the
# catalog is content-addressed and its content changes continuously (every
# nightly rebuild between 2026-07-28 and 2026-08-10 produced a distinct
# snapshot_hash, and two exports 20 minutes apart already differ), while the
# published pointer had not moved since 2026-07-17. The allocator's catalog gate
# compares the published hash against this recomputed one, so with no scheduled
# publication it reported catalog_stale on every plan and #1099's three-clean-
# session precondition was unsatisfiable by construction. #1108 already granted
# the runtime role exactly the INSERT/UPDATE needed for this publication.
#
# `--unattended` is what makes an unreviewed apply safe: it resolves the
# compare-and-swap target inside the advisory lock, no-ops when the content is
# unchanged, and refuses any publication whose schema versions moved or whose
# target/denominator count shrank beyond the envelope. A refusal is deliberately
# NOT fatal here — the published catalog simply stays where it is, so the
# allocator below reports catalog_stale and the session cannot count as clean.
CATALOG_PUBLISH_EXIT=0
"${CATALOG_PYTHON_BIN}" "${PROJECT_ROOT}/scripts/archetype_catalog_sync.py" "${CATALOG_SNAPSHOT}" \
    --apply --unattended \
    --database-url "${DATABASE_URL:-}" \
    --expect-database "${CATALOG_EXPECT_DATABASE}" \
    --expect-current-hash auto \
    --confirm-hash "${CATALOG_HASH}" \
    || CATALOG_PUBLISH_EXIT=$?
if [ "${CATALOG_PUBLISH_EXIT}" -ne 0 ]; then
    send_tg "🚨 catalog publication REFUSED (exit=${CATALOG_PUBLISH_EXIT}) — the published catalog stays at its prior snapshot, so the allocator will report catalog_stale and this session cannot count as a clean #1099 shadow session. Review and publish by hand per docs/prop-farming/18-ARCHETYPE-CATALOG.md. Investigate: journalctl --user -u forward-test-bench-refresh"
    CATALOG_PUBLISH_EXIT=9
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
    --catalog-content-hash "${CATALOG_HASH}" \
    --input-as-of "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --max-age-hours 26 \
    "${ALLOCATOR_EXTRA_ARGS[@]+"${ALLOCATOR_EXTRA_ARGS[@]}"}" \
    || ALLOCATOR_EXIT=$?

if [ "${ALLOCATOR_EXIT}" -ne 0 ]; then
    send_tg "🚨 evidence-velocity-allocator FAILED (exit=${ALLOCATOR_EXIT}) after forward-test-bench-refresh — investigate journalctl --user -u forward-test-bench-refresh"
    exit "${ALLOCATOR_EXIT}"
fi

# Deferred publish/guard/coverage exits remain non-zero on purpose: systemd stays failed
# and Telegram still fires; only the ordering of the read-only downstream steps changed.
# A publication refusal outranks the other two for the exit code because it is the rare,
# shape-driven signal, while the guard refusal currently recurs nightly and would mask it.
# Every one of them sent its own named Telegram above, so no signal is lost either way.
if [ "${CATALOG_PUBLISH_EXIT}" -ne 0 ]; then
    exit "${CATALOG_PUBLISH_EXIT}"
fi
if [ "${GUARD_REFUSAL_EXIT}" -ne 0 ]; then
    exit "${GUARD_REFUSAL_EXIT}"
fi
exit "${COVERAGE_GAP_EXIT}"
