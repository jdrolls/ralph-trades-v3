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

# #1242: the controller's planner mode is resolved from the #1240 ten-stage
# activation registry instead of being hardcoded. Until an operator arms
# `controller_bounded_write` (stage 3) this resolves to exactly the observe-only
# posture below, so the seeded production behaviour is unchanged; once armed,
# the same daily run drives bounded campaign progress rather than waiting for
# somebody to remember a manual CLI invocation. The resolver is read-only and
# fails closed to observe, so an unreadable registry degrades the mode but never
# blocks the nightly evidence record.
CONTROLLER_MODE=observe
CONTROLLER_APPLY=0
CONTROLLER_MAX_APPLY=0
CONTROLLER_ARMED_STAGE=0
CONTROLLER_DEGRADED=0
CONTROLLER_REASONS=resolver_not_run
CONTROLLER_ENV=""
CONTROLLER_RESOLVE_EXIT=0
CONTROLLER_ENV="$("${BUN_BIN}" "${PROJECT_ROOT}/scripts/evidence_velocity_controller_mode.ts" \
    "${ALLOCATOR_EXTRA_ARGS[@]+"${ALLOCATOR_EXTRA_ARGS[@]}"}")" || CONTROLLER_RESOLVE_EXIT=$?

if [ "${CONTROLLER_RESOLVE_EXIT}" -ne 0 ]; then
    CONTROLLER_DEGRADED=1
    CONTROLLER_REASONS="resolver_exit_${CONTROLLER_RESOLVE_EXIT}"
else
    # Line-oriented allowlist parse. `eval`/`source` would let a database-sourced
    # blocker string become shell; every accepted line is matched against its
    # exact permitted values instead, and anything unrecognised degrades to observe.
    while IFS= read -r _line; do
        [ -n "${_line}" ] || continue
        case "${_line}" in
            EVIDENCE_VELOCITY_MODE=observe|EVIDENCE_VELOCITY_MODE=bounded_write|EVIDENCE_VELOCITY_MODE=campaign)
                CONTROLLER_MODE="${_line#*=}" ;;
            EVIDENCE_VELOCITY_APPLY=0|EVIDENCE_VELOCITY_APPLY=1) CONTROLLER_APPLY="${_line#*=}" ;;
            EVIDENCE_VELOCITY_MAX_APPLY=[0-9]|EVIDENCE_VELOCITY_MAX_APPLY=10) CONTROLLER_MAX_APPLY="${_line#*=}" ;;
            EVIDENCE_VELOCITY_ARMED_STAGE=[0-9]|EVIDENCE_VELOCITY_ARMED_STAGE=10) CONTROLLER_ARMED_STAGE="${_line#*=}" ;;
            EVIDENCE_VELOCITY_DEGRADED=0|EVIDENCE_VELOCITY_DEGRADED=1) CONTROLLER_DEGRADED="${_line#*=}" ;;
            EVIDENCE_VELOCITY_REASONS=*) CONTROLLER_REASONS="${_line#*=}" ;;
            *) CONTROLLER_DEGRADED=1; CONTROLLER_REASONS="unparsable_resolver_line" ;;
        esac
    done <<CONTROLLER_EOF
${CONTROLLER_ENV}
CONTROLLER_EOF
fi

# A write mode and a write permission must agree, and a write must carry a
# non-zero budget. Any disagreement is a resolver contract break, not a licence.
if [ "${CONTROLLER_APPLY}" = "1" ] && { [ "${CONTROLLER_MODE}" = "observe" ] || [ "${CONTROLLER_MAX_APPLY}" -lt 1 ]; }; then
    CONTROLLER_DEGRADED=1
    CONTROLLER_REASONS="inconsistent_decision:${CONTROLLER_MODE}:${CONTROLLER_MAX_APPLY}"
fi
if [ "${CONTROLLER_DEGRADED}" = "1" ]; then
    CONTROLLER_MODE=observe
    CONTROLLER_APPLY=0
    CONTROLLER_MAX_APPLY=0
    send_tg "⚠️ evidence-velocity controller mode DEGRADED to observe (${CONTROLLER_REASONS}) — no campaign writes were attempted; the observe-only plan record still ran"
fi
echo "evidence-velocity controller: mode=${CONTROLLER_MODE} apply=${CONTROLLER_APPLY} max_apply=${CONTROLLER_MAX_APPLY} armed_stage=${CONTROLLER_ARMED_STAGE} reasons=${CONTROLLER_REASONS}"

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
if [ "${CATALOG_PUBLISH_EXIT}" -eq 9 ]; then
    # Exit 9 is emitted only by the sync tool's typed unattended-envelope
    # refusal. The snapshot is valid, but outside the shape a timer may publish.
    send_tg "🚨 catalog publication REFUSED (exit=${CATALOG_PUBLISH_EXIT}) — the published catalog stays at its prior snapshot, so the allocator will report catalog_stale and this session cannot count as a clean #1099 shadow session. Review and publish by hand per docs/prop-farming/18-ARCHETYPE-CATALOG.md. Investigate: journalctl --user -u forward-test-bench-refresh"
elif [ "${CATALOG_PUBLISH_EXIT}" -ne 0 ]; then
    # Any other exit is an execution failure, not an envelope decision. Preserve
    # its exact code and stop before recording a plan against an unknown DB state.
    send_tg "🚨 catalog publication FAILED (exit=${CATALOG_PUBLISH_EXIT}) — the publication tool crashed or could not reach/verify the database; allocator was not invoked. Investigate: journalctl --user -u forward-test-bench-refresh"
    exit "${CATALOG_PUBLISH_EXIT}"
fi

# #1099: this is deliberately part of the existing 00:00 UTC bench-refresh
# service, not a new timer. The prior chain has already produced its inputs:
# link-roundtrip (22:35) -> execution-verify (22:45) -> edge-validate (23:45)
# -> archetype-verify (23:55) -> bench refresh (00:00). Observe mode with
# --record persists an immutable plan and its actions but never applies a seat
# change. DATABASE_URL is inherited from the existing service environment.
#
# One as-of serves every allocator call in this run: the write path re-derives
# the plan under --apply and refuses unless the regenerated hash is identical,
# which is only a meaningful check when the input time is held fixed.
ALLOCATOR_AS_OF="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
ALLOCATOR_EXIT=0
CAMPAIGN_EXIT=0

if [ "${CONTROLLER_APPLY}" != "1" ]; then
    "${BUN_BIN}" "${PROJECT_ROOT}/scripts/evidence_velocity_allocator.ts" \
        --mode observe \
        --record \
        --catalog-content-hash "${CATALOG_HASH}" \
        --input-as-of "${ALLOCATOR_AS_OF}" \
        --max-age-hours 26 \
        "${ALLOCATOR_EXTRA_ARGS[@]+"${ALLOCATOR_EXTRA_ARGS[@]}"}" \
        || ALLOCATOR_EXIT=$?

    if [ "${ALLOCATOR_EXIT}" -ne 0 ]; then
        send_tg "🚨 evidence-velocity-allocator FAILED (exit=${ALLOCATOR_EXIT}) after forward-test-bench-refresh — investigate journalctl --user -u forward-test-bench-refresh"
        exit "${ALLOCATOR_EXIT}"
    fi
else
    # #1242 armed write path. `evidence_velocity_plans.plan_hash` is UNIQUE and the
    # hash does not cover the mode, so an observe record of this same plan would be
    # resolved by the allocator's ON CONFLICT DO NOTHING and pin the row to
    # mode='observe' — after which every apply is refused as "not write-fresh".
    # The armed run therefore records ONCE, in the armed mode, and never in observe.
    CAMPAIGN_PLAN="${CATALOG_WORKDIR}/campaign-plan.json"
    "${BUN_BIN}" "${PROJECT_ROOT}/scripts/evidence_velocity_allocator.ts" \
        --mode "${CONTROLLER_MODE}" \
        --record \
        --catalog-content-hash "${CATALOG_HASH}" \
        --input-as-of "${ALLOCATOR_AS_OF}" \
        --max-age-hours 26 \
        "${ALLOCATOR_EXTRA_ARGS[@]+"${ALLOCATOR_EXTRA_ARGS[@]}"}" \
        > "${CAMPAIGN_PLAN}" \
        || ALLOCATOR_EXIT=$?
    cat "${CAMPAIGN_PLAN}" 2>/dev/null || true

    if [ "${ALLOCATOR_EXIT}" -ne 0 ]; then
        send_tg "🚨 evidence-velocity-allocator FAILED (exit=${ALLOCATOR_EXIT}) recording a ${CONTROLLER_MODE} plan after forward-test-bench-refresh — no write was attempted; investigate journalctl --user -u forward-test-bench-refresh"
        exit "${ALLOCATOR_EXIT}"
    fi

    CAMPAIGN_PLAN_HASH=""
    PLAN_HASH_EXIT=0
    CAMPAIGN_PLAN_HASH="$("${CATALOG_PYTHON_BIN}" - "${CAMPAIGN_PLAN}" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    plan_hash = json.load(handle).get("plan_hash")
if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
    raise SystemExit("plan_hash is not a canonical SHA-256 hash")
print(plan_hash)
PY
)" || PLAN_HASH_EXIT=$?
    if [ "${PLAN_HASH_EXIT}" -ne 0 ] || [ -z "${CAMPAIGN_PLAN_HASH}" ]; then
        send_tg "🚨 evidence-velocity ${CONTROLLER_MODE} apply ABORTED: recorded plan hash unreadable (exit=${PLAN_HASH_EXIT}) — the plan is recorded but nothing was applied"
        CAMPAIGN_EXIT=${PLAN_HASH_EXIT:-1}
    else
        # The apply re-derives the plan from current inputs and refuses unless it
        # is byte-identical to the hash just recorded. That equality — not a human
        # in the loop at 00:00 UTC — is what makes an unattended write safe: any
        # source drift between record and apply aborts before a seat changes.
        APPLY_EXIT=0
        "${BUN_BIN}" "${PROJECT_ROOT}/scripts/evidence_velocity_allocator.ts" \
            --mode "${CONTROLLER_MODE}" \
            --record \
            --apply \
            --confirm \
            --plan-hash "${CAMPAIGN_PLAN_HASH}" \
            --max-apply "${CONTROLLER_MAX_APPLY}" \
            --catalog-content-hash "${CATALOG_HASH}" \
            --input-as-of "${ALLOCATOR_AS_OF}" \
            --max-age-hours 26 \
            "${ALLOCATOR_EXTRA_ARGS[@]+"${ALLOCATOR_EXTRA_ARGS[@]}"}" \
            || APPLY_EXIT=$?
        if [ "${APPLY_EXIT}" -ne 0 ]; then
            send_tg "🚨 evidence-velocity ${CONTROLLER_MODE} APPLY FAILED (exit=${APPLY_EXIT}, stage=${CONTROLLER_ARMED_STAGE}, plan=${CAMPAIGN_PLAN_HASH}) — the write transaction rolled back; investigate journalctl --user -u forward-test-bench-refresh"
            CAMPAIGN_EXIT="${APPLY_EXIT}"
        else
            send_tg "✅ evidence-velocity ${CONTROLLER_MODE} apply completed (stage=${CONTROLLER_ARMED_STAGE}, max_apply=${CONTROLLER_MAX_APPLY}, plan=${CAMPAIGN_PLAN_HASH}) — seat changes are capped and reversible via rollback_evidence_velocity_action"
        fi
    fi
fi

# Deferred campaign/publish/guard/coverage exits remain non-zero on purpose: systemd
# stays failed and every named Telegram above remains visible. A failed campaign write
# outranks publication because it attempted a seat-state mutation; a publication refusal
# then outranks the two recurring refresh signals because it prevents a clean #1099 session.
if [ "${CAMPAIGN_EXIT}" -ne 0 ]; then
    exit "${CAMPAIGN_EXIT}"
fi
if [ "${CATALOG_PUBLISH_EXIT}" -ne 0 ]; then
    exit "${CATALOG_PUBLISH_EXIT}"
fi
if [ "${GUARD_REFUSAL_EXIT}" -ne 0 ]; then
    exit "${GUARD_REFUSAL_EXIT}"
fi
exit "${COVERAGE_GAP_EXIT}"
