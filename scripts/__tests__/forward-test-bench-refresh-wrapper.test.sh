#!/usr/bin/env bash
# #1099/#1198 wrapper integration harness. Stubs bun/Python/curl and never opens a DB or network.
# Run: bash scripts/__tests__/forward-test-bench-refresh-wrapper.test.sh
set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAPPER="$REPO_ROOT/scripts/forward-test-bench-refresh-wrapper.sh"
PASS=0
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[ -f "$WRAPPER" ] || die "wrapper not found: $WRAPPER"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PROJECT="$WORK/project"
STUB="$WORK/stubbin"
mkdir -p "$PROJECT/scripts" "$PROJECT/engine/.venv/bin" "$STUB"
cp "$WRAPPER" "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh"
# #1310: wrapper delivers through the notify chokepoint.
cp "$REPO_ROOT/scripts/notify.sh" "$REPO_ROOT/scripts/notify.endpoint" "$PROJECT/scripts/"
chmod +x "$PROJECT/scripts/notify.sh"

cat > "$STUB/bun" <<'EOF'
#!/usr/bin/env bash
set -eu
printf 'BUN DATABASE_URL=%s ARGS=' "${DATABASE_URL:-}" >> "$BUN_LOG"
printf '%q ' "$@" >> "$BUN_LOG"
printf '\n' >> "$BUN_LOG"
case "$1" in
  */reconcile_sim_accounts.ts) exit "${RECONCILE_RC:-0}" ;;
  */refresh_bench.ts) exit "${REFRESH_RC:-0}" ;;
  */evidence_velocity_controller_mode.ts)
    # #1242 resolver stub: emits the same strict env allowlist the real resolver does.
    printf '%s\n' "${CTRL_ENV_OVERRIDE:-$(cat <<ENV
EVIDENCE_VELOCITY_MODE=${CTRL_MODE:-observe}
EVIDENCE_VELOCITY_APPLY=${CTRL_APPLY:-0}
EVIDENCE_VELOCITY_MAX_APPLY=${CTRL_MAX_APPLY:-0}
EVIDENCE_VELOCITY_ARMED_STAGE=${CTRL_STAGE:-2}
EVIDENCE_VELOCITY_DEGRADED=${CTRL_DEGRADED:-0}
EVIDENCE_VELOCITY_REASONS=${CTRL_REASONS:-observe_only_stage_armed}
ENV
)}"
    exit "${CTRL_RC:-0}"
    ;;
  */evidence_velocity_allocator.ts)
    printf '{"plan_id":1,"plan_hash":"%s","plan":{},"outcomes":[]}\n' \
      "${PLAN_HASH:-1111111111111111111111111111111111111111111111111111111111111111}"
    for arg in "$@"; do
      if [ "$arg" = '--apply' ]; then exit "${APPLY_RC:-0}"; fi
    done
    exit "${ALLOCATOR_RC:-0}"
    ;;
  *) echo "unexpected bun script: $1" >&2; exit 97 ;;
esac
EOF
cat > "$PROJECT/engine/.venv/bin/python" <<'EOF'
#!/usr/bin/env bash
set -eu
printf 'PYTHON BIN=%s ARGS=' "$0" >> "$BUN_LOG"
printf '%q ' "$@" >> "$BUN_LOG"
printf '\n' >> "$BUN_LOG"
write_output() {
  local content="$1" output=""
  shift
  while [ "$#" -gt 0 ]; do
    if [ "$1" = '--output' ]; then output="$2"; break; fi
    shift
  done
  [ -n "$output" ] || { echo 'missing --output' >&2; exit 98; }
  printf '%s\n' "$content" > "$output"
}
case "$1" in
  */regime_capacity_snapshot.py)
    exit "${REGIME_CAPACITY_SNAPSHOT_RC:-0}"
    ;;
  */archetype_catalog_export.py)
    write_output '{"source":"stub"}' "$@"
    exit "${EXPORT_RC:-0}"
    ;;
  */archetype_catalog_snapshot.py)
    write_output '{"snapshot_hash":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' "$@"
    exit "${SNAPSHOT_RC:-0}"
    ;;
  */archetype_catalog_sync.py)
    # The wrapper calls the sync twice: validation-only, then #1099 publication.
    for arg in "$@"; do
      if [ "$arg" = '--apply' ]; then exit "${PUBLISH_RC:-0}"; fi
    done
    exit "${VALIDATE_RC:-0}"
    ;;
  -)
    # Two inline extractors share the `-` entry point: the catalog snapshot hash
    # and (#1242) the recorded plan hash. Dispatch on the artifact it was handed.
    if [ -n "${2:-}" ] && grep -q '"plan_hash"' "$2" 2>/dev/null; then
      sed -n 's/.*"plan_hash":"\([0-9a-f]*\)".*/\1/p' "$2" | head -1
      exit "${PLAN_HASH_RC:-0}"
    fi
    printf '%s\n' 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    exit "${HASH_RC:-0}"
    ;;
  *) echo "unexpected Python script: $1" >&2; exit 97 ;;
esac
EOF
cat > "$STUB/curl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CURL_LOG"
exit 0
EOF
chmod +x "$STUB/bun" "$PROJECT/engine/.venv/bin/python" "$STUB/curl"

run_case() {
    : > "$WORK/bun.log"
    : > "$WORK/curl.log"
    BUN_LOG="$WORK/bun.log" CURL_LOG="$WORK/curl.log" \
    BUN_BIN="$STUB/bun" DATABASE_URL='postgres://stub/no-network' \
    TELEGRAM_BOT_TOKEN='token' TELEGRAM_CHAT_ID='chat' \
    REFRESH_RC="$1" ALLOCATOR_RC="$2" EXPORT_RC="$3" SNAPSHOT_RC="$4" VALIDATE_RC="$5" HASH_RC="$6" RECONCILE_RC=0 REGIME_CAPACITY_SNAPSHOT_RC="${REGIME_CAPACITY_SNAPSHOT_RC:-0}" PUBLISH_RC="${PUBLISH_RC:-0}" \
    CTRL_MODE="${CTRL_MODE:-observe}" CTRL_APPLY="${CTRL_APPLY:-0}" CTRL_MAX_APPLY="${CTRL_MAX_APPLY:-0}" \
    CTRL_STAGE="${CTRL_STAGE:-2}" CTRL_DEGRADED="${CTRL_DEGRADED:-0}" CTRL_REASONS="${CTRL_REASONS:-observe_only_stage_armed}" \
    CTRL_RC="${CTRL_RC:-0}" CTRL_ENV_OVERRIDE="${CTRL_ENV_OVERRIDE:-}" APPLY_RC="${APPLY_RC:-0}" PLAN_HASH_RC="${PLAN_HASH_RC:-0}" \
    PATH="$STUB:$PATH" bash "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh"
}

line_for() { grep -n "$1" "$WORK/bun.log" | head -1 | cut -d: -f1; }
# The sync is invoked twice; only the second carries --apply.
publish_line() { grep -n 'archetype_catalog_sync.py' "$WORK/bun.log" | grep -F -- '--apply' | head -1 | cut -d: -f1; }
allocator_args() { grep -F 'evidence_velocity_allocator.ts' "$WORK/bun.log" | head -1; }

echo "═══ #1099/#1198 forward-test-bench-refresh wrapper stub harness ═══"

# A successful run must verify current source content before recording a plan.
set +e
run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 0 ] || die "Case1 — successful refresh + verification + allocator should exit 0 (got $RC)"
REFRESH_LINE="$(line_for 'refresh_bench.ts')"
REGIME_CAPACITY_LINE="$(line_for 'regime_capacity_snapshot.py')"
EXPORT_LINE="$(line_for 'archetype_catalog_export.py')"
SNAPSHOT_LINE="$(line_for 'archetype_catalog_snapshot.py')"
VALIDATE_LINE="$(line_for 'archetype_catalog_sync.py')"
HASH_LINE="$(line_for 'ARGS=- ' )"
ALLOCATOR_LINE="$(line_for 'evidence_velocity_allocator.ts')"
[ -n "$REFRESH_LINE" ] || die "Case1 — refresh was not called"
[ -n "$REGIME_CAPACITY_LINE" ] || die "Case1 — regime capacity snapshot was not called"
[ -n "$EXPORT_LINE" ] && [ -n "$SNAPSHOT_LINE" ] && [ -n "$VALIDATE_LINE" ] && [ -n "$HASH_LINE" ] || die "Case1 — canonical catalog verification pipeline incomplete"
[ -n "$ALLOCATOR_LINE" ] || die "Case1 — allocator was not called"
PUBLISH_LINE="$(publish_line)"
[ -n "$PUBLISH_LINE" ] || die "Case1 — catalog publication was not invoked"
[ "$REGIME_CAPACITY_LINE" -lt "$REFRESH_LINE" ] && [ "$REFRESH_LINE" -lt "$EXPORT_LINE" ] && [ "$EXPORT_LINE" -lt "$SNAPSHOT_LINE" ] && [ "$SNAPSHOT_LINE" -lt "$VALIDATE_LINE" ] && [ "$VALIDATE_LINE" -lt "$HASH_LINE" ] && [ "$HASH_LINE" -lt "$PUBLISH_LINE" ] && [ "$PUBLISH_LINE" -lt "$ALLOCATOR_LINE" ] || die "Case1 — regime-capacity snapshot, refresh, export, catalog snapshot, validation, hash, publication, allocator ordering violated"
# #1099: the plan must be built on the catalog this run just published.
grep -F 'archetype_catalog_sync.py' "$WORK/bun.log" | grep -F -- '--apply' | grep -Fq -- '--unattended' || die "Case1 — publication must run under the unattended envelope"
grep -F 'archetype_catalog_sync.py' "$WORK/bun.log" | grep -F -- '--apply' | grep -Fq -- '--expect-current-hash auto' || die "Case1 — publication must compare-and-swap inside the advisory lock"
grep -F 'archetype_catalog_sync.py' "$WORK/bun.log" | grep -F -- '--apply' | grep -Fq -- '--confirm-hash sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' || die "Case1 — publication must confirm the exact verified hash"
grep -F 'archetype_catalog_sync.py' "$WORK/bun.log" | grep -F -- '--apply' | grep -Fq -- '--expect-database ralph' || die "Case1 — publication must assert database identity"
grep -Fq "$PROJECT/engine/.venv/bin/python" "$WORK/bun.log" || die "Case1 — catalog pipeline must use the engine venv Python"
grep -Fq -- '--mode observe' "$WORK/bun.log" || die "Case1 — allocator must use observe mode"
grep -Fq -- '--record' "$WORK/bun.log" || die "Case1 — allocator must persist its plan"
grep -Fq -- '--catalog-content-hash sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' "$WORK/bun.log" || die "Case1 — allocator missing verified catalog hash"
grep -Fq -- '--input-as-of' "$WORK/bun.log" || die "Case1 — allocator needs deterministic input-as-of"
grep -Fq -- '--max-age-hours 26' "$WORK/bun.log" || die "Case1 — allocator freshness window missing"
! grep -Fq -- '--bench-refresh-degraded' "$WORK/bun.log" || die "Case1 — healthy refresh must not degrade allocator freshness"
grep -Fq 'BUN DATABASE_URL=postgres://stub/no-network' "$WORK/bun.log" || die "Case1 — allocator must inherit DATABASE_URL"
# The catalog publication owns the only --apply in this wrapper; the allocator's
# bounded-write apply stays unreachable from the scheduled run.
! allocator_args | grep -Fq -- '--apply' || die "Case1 — wrapper must never invoke the allocator with --apply"
[ ! -s "$WORK/curl.log" ] || die "Case1 — successful run must not add Telegram spam"
ok "Case1 — canonical content verification precedes observe-only plan recording"

# The producer is evidence-only: failure must not prevent refresh or alter its exit.
set +e
REGIME_CAPACITY_SNAPSHOT_RC=23 run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 0 ] || die "Case1b — snapshot failure must not alter successful refresh exit (got $RC)"
grep -Fq 'regime_capacity_snapshot.py' "$WORK/bun.log" || die "Case1b — snapshot producer was not invoked"
grep -Fq 'refresh_bench.ts' "$WORK/bun.log" || die "Case1b — refresh did not run after producer failure"
grep -Fq 'capacity measurement degrades to live_bars' "$WORK/curl.log" || die "Case1b — producer failure Telegram missing"
ok "Case1b — failed snapshot producer degrades safely and refresh still runs"

# A failed refresh preserves its existing fail-loud behavior and never reaches verification/allocator.
set +e
run_case 41 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 41 ] || die "Case2 — refresh failure should propagate exit 41 (got $RC)"
! grep -Fq 'archetype_catalog_export.py' "$WORK/bun.log" || die "Case2 — verification ran after refresh failure"
! grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case2 — allocator ran after refresh failure"
grep -Fq 'forward-test-bench-refresh FAILED' "$WORK/curl.log" || die "Case2 — refresh failure Telegram missing"
ok "Case2 — refresh failure skips catalog verification and allocator"

# #1431 configuration alarms remain loud but must not starve catalog verification or allocation.
set +e
run_case 7 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 7 ] || die "Case2b — coverage gap should propagate exit 7 after downstream work (got $RC)"
grep -Fq 'archetype_catalog_export.py' "$WORK/bun.log" || die "Case2b — catalog export was not invoked after coverage gap"
grep -Fq 'archetype_catalog_snapshot.py' "$WORK/bun.log" || die "Case2b — catalog snapshot was not invoked after coverage gap"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case2b — allocator was not invoked after coverage gap"
grep -Fq 'FORWARD-TEST COVERAGE GAP' "$WORK/curl.log" || die "Case2b — coverage-gap Telegram missing"
! grep -Fq 'forward-test-bench-refresh FAILED' "$WORK/curl.log" || die "Case2b — generic failure Telegram sent for coverage gap"
! grep -Fq -- '--bench-refresh-degraded' "$WORK/bun.log" || die "Case2b — coverage gap must not degrade trustworthy seat state"
ok "Case2b — coverage gap completes downstream catalog and allocator work before reporting exit 7"

# #1099 safety-guard refusals are loud and non-zero, but their no-write contract
# permits the downstream read-only catalog verification and allocator work.
set +e
run_case 8 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 8 ] || die "Case2c — guard refusal should propagate exit 8 after downstream work (got $RC)"
grep -Fq 'archetype_catalog_export.py' "$WORK/bun.log" || die "Case2c — catalog export was not invoked after guard refusal"
grep -Fq 'archetype_catalog_snapshot.py' "$WORK/bun.log" || die "Case2c — catalog snapshot was not invoked after guard refusal"
grep -Fq 'archetype_catalog_sync.py' "$WORK/bun.log" || die "Case2c — catalog sync was not invoked after guard refusal"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case2c — allocator was not invoked after guard refusal"
grep -Fq -- '--bench-refresh-degraded' "$WORK/bun.log" || die "Case2c — guard refusal must degrade allocator freshness"
grep -Fq 'SAFETY-GUARD REFUSAL' "$WORK/curl.log" || die "Case2c — guard-refusal Telegram missing"
ok "Case2c — guard refusal completes read-only downstream work before reporting exit 8"

# Generic systemic failures remain an immediate hard stop; only exit 8 is deferred.
set +e
run_case 5 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 5 ] || die "Case2d — systemic refresh failure should propagate exit 5 (got $RC)"
! grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case2d — allocator ran after systemic refresh failure"
ok "Case2d — systemic refresh failure still skips allocator"

# The allocator remains mandatory after successful content verification.
set +e
run_case 0 42 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 42 ] || die "Case3 — allocator failure should propagate exit 42 (got $RC)"
grep -Fq 'archetype_catalog_sync.py' "$WORK/bun.log" || die "Case3 — verification was not invoked"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case3 — allocator was not invoked"
grep -Fq 'evidence-velocity-allocator FAILED' "$WORK/curl.log" || die "Case3 — allocator failure Telegram missing"
! allocator_args | grep -Fq -- '--apply' || die "Case3 — failure path must never invoke the allocator with --apply"
ok "Case3 — allocator failure sends named Telegram and fails service"

# Allocator failure remains more actionable than the deferred no-write guard signal.
set +e
run_case 8 42 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 42 ] || die "Case3b — allocator failure must outrank deferred guard refusal (got $RC)"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case3b — allocator was not invoked after guard refusal"
grep -Fq 'evidence-velocity-allocator FAILED' "$WORK/curl.log" || die "Case3b — allocator failure Telegram missing"
ok "Case3b — allocator failure is not masked by deferred guard refusal"

# #1099: a refused publication leaves the published catalog where it was. The allocator
# still runs — it will compare the verified hash against the unchanged published one and
# report catalog_stale itself, which is what keeps the session out of the clean count.
set +e
PUBLISH_RC=9 run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 9 ] || die "Case6 — publication refusal should surface exit 9 (got $RC)"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case6 — allocator must still run after a refused publication"
grep -Fq 'catalog publication REFUSED' "$WORK/curl.log" || die "Case6 — publication refusal Telegram missing"
! grep -Fq 'catalog content verification FAILED' "$WORK/curl.log" || die "Case6 — refusal must not be reported as a verification failure"
ok "Case6 — refused publication is loud, non-fatal, and still records a plan"

# Only the sync tool's typed exit 9 is an envelope refusal. A crash/DB/tooling
# failure must preserve its real exit and stop before the allocator records a plan.
set +e
PUBLISH_RC=47 run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 47 ] || die "Case6a — publication failure should preserve exit 47 (got $RC)"
! grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case6a — allocator ran after an unknown publication failure"
grep -Fq 'catalog publication FAILED' "$WORK/curl.log" || die "Case6a — publication failure Telegram missing"
! grep -Fq 'catalog publication REFUSED' "$WORK/curl.log" || die "Case6a — generic failure mislabeled as envelope refusal"
ok "Case6a — unknown publication failures preserve diagnostics and stop allocation"

# Publication is the rare, shape-driven signal; the nightly guard refusal must not mask it.
set +e
PUBLISH_RC=9 run_case 8 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 9 ] || die "Case6b — publication refusal should outrank the deferred guard refusal (got $RC)"
grep -Fq 'SAFETY-GUARD REFUSAL' "$WORK/curl.log" || die "Case6b — guard refusal Telegram must still fire"
grep -Fq 'catalog publication REFUSED' "$WORK/curl.log" || die "Case6b — publication refusal Telegram must still fire"
ok "Case6b — both deferred signals alert; publication refusal owns the exit code"

# An allocator failure is still the most actionable outcome and reports itself.
set +e
PUBLISH_RC=9 run_case 0 42 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 42 ] || die "Case6c — allocator failure must outrank a refused publication (got $RC)"
ok "Case6c — allocator failure is not masked by a refused publication"

# Every canonical verification stage is a hard gate; no stale plan may be recorded after it fails.
for case_name in export snapshot validation hash; do
    export_rc=0 snapshot_rc=0 validate_rc=0 hash_rc=0
    case "$case_name" in
      export) export_rc=43 ;;
      snapshot) snapshot_rc=44 ;;
      validation) validate_rc=45 ;;
      hash) hash_rc=46 ;;
    esac
    set +e
    run_case 0 0 "$export_rc" "$snapshot_rc" "$validate_rc" "$hash_rc" >/dev/null 2>&1
    RC=$?
    set -e
    case "$case_name" in export) expected_rc=43;; snapshot) expected_rc=44;; validation) expected_rc=45;; hash) expected_rc=46;; esac
    [ "$RC" -eq "$expected_rc" ] || die "Case4/$case_name — expected exit $expected_rc (got $RC)"
    ! grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case4/$case_name — allocator ran after verification failure"
    grep -Fq 'catalog content verification FAILED' "$WORK/curl.log" || die "Case4/$case_name — failure Telegram missing"
done
ok "Case4 — exporter, snapshot, validation, and hash failures abort loudly before allocator"

# A missing BUN_BIN must retain the wrapper's existing loud 127 contract.
: > "$WORK/curl.log"
set +e
BUN_LOG="$WORK/bun.log" CURL_LOG="$WORK/curl.log" \
PATH="$STUB:/usr/bin:/bin" BUN_BIN="$WORK/missing-bun" DATABASE_URL='postgres://stub/no-network' \
TELEGRAM_BOT_TOKEN='token' TELEGRAM_CHAT_ID='chat' \
bash "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh" >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 127 ] || die "Case5 — missing bun should exit 127 (got $RC)"
grep -Fq 'bun not found' "$WORK/curl.log" || die "Case5 — missing bun Telegram missing"
ok "Case5 — missing bun fails loud without a real invocation"


# ─── #1242 activation-gated controller ──────────────────────────────────────
# The seeded posture is unchanged (Case1 above proves observe-only + no --apply).
# These cases prove the armed posture actually drives bounded campaign progress,
# and that every path off the happy one falls back to observe rather than writing.

# An armed bounded-write stage records ONCE in the armed mode and applies that
# exact plan. Recording an observe plan first would pin the UNIQUE plan_hash row
# to mode='observe' and make every subsequent apply refuse as "not write-fresh".
set +e
CTRL_MODE=bounded_write CTRL_APPLY=1 CTRL_MAX_APPLY=3 CTRL_STAGE=3 CTRL_REASONS='armed_stage:3' \
    run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 0 ] || die "Case6 — armed bounded-write run should exit 0 (got $RC)"
! grep -Fq -- '--mode observe' "$WORK/bun.log" || die "Case6 — armed run must not also record an observe plan"
grep -Fq -- '--mode bounded_write' "$WORK/bun.log" || die "Case6 — armed run must record in bounded_write mode"
grep -F 'evidence_velocity_allocator.ts' "$WORK/bun.log" | grep -Fq -- '--apply' \
    || die "Case6 — armed run must apply the recorded plan"
grep -Fq -- '--confirm' "$WORK/bun.log" || die "Case6 — apply must be explicitly confirmed"
grep -Fq -- '--plan-hash 1111111111111111111111111111111111111111111111111111111111111111' "$WORK/bun.log" \
    || die "Case6 — apply must pin the exact recorded plan hash"
grep -Fq -- '--max-apply 3' "$WORK/bun.log" || die "Case6 — bounded apply must carry its seat-change budget"
RECORD_LINE="$(grep -n 'evidence_velocity_allocator.ts' "$WORK/bun.log" | head -1 | cut -d: -f1)"
APPLY_LINE="$(grep -n 'evidence_velocity_allocator.ts' "$WORK/bun.log" | grep -F -- '--apply' | head -1 | cut -d: -f1)"
RESOLVER_LINE="$(line_for 'evidence_velocity_controller_mode.ts')"
[ -n "$RESOLVER_LINE" ] || die "Case6 — controller-mode resolver was not consulted"
[ "$RESOLVER_LINE" -lt "$RECORD_LINE" ] || die "Case6 — mode must be resolved before the allocator runs"
[ "$RECORD_LINE" -lt "$APPLY_LINE" ] || die "Case6 — the plan must be recorded before it is applied"
AS_OF_COUNT="$(grep -o -- '--input-as-of [^ ]*' "$WORK/bun.log" | sort -u | wc -l | tr -d ' ')"
[ "$AS_OF_COUNT" -eq 1 ] || die "Case6 — record and apply must share one deterministic input-as-of (got $AS_OF_COUNT)"
grep -Fq 'bounded_write apply completed' "$WORK/curl.log" || die "Case6 — successful apply must be reported"
ok "Case6 — an armed bounded-write stage records once and applies that exact plan"

# Stage 4 widens the write scope to campaign at the database's own daily breaker.
set +e
CTRL_MODE=campaign CTRL_APPLY=1 CTRL_MAX_APPLY=10 CTRL_STAGE=4 CTRL_REASONS='armed_stage:4' \
    run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 0 ] || die "Case6b — armed campaign run should exit 0 (got $RC)"
grep -Fq -- '--mode campaign' "$WORK/bun.log" || die "Case6b — armed stage 4 must record in campaign mode"
grep -Fq -- '--max-apply 10' "$WORK/bun.log" || die "Case6b — campaign apply must carry the full budget"
ok "Case6b — stage 4 drives campaign writes at the database seat-change ceiling"

# A failed write is the most actionable signal the run can produce.
set +e
CTRL_MODE=bounded_write CTRL_APPLY=1 CTRL_MAX_APPLY=3 CTRL_STAGE=3 APPLY_RC=52 \
    run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 52 ] || die "Case7 — a failed apply must fail the service (got $RC)"
grep -Fq 'bounded_write APPLY FAILED' "$WORK/curl.log" || die "Case7 — failed apply Telegram missing"
ok "Case7 — a failed campaign apply fails the service loudly"

# A write failure outranks the deferred coverage-gap exit it would otherwise mask.
set +e
CTRL_MODE=bounded_write CTRL_APPLY=1 CTRL_MAX_APPLY=3 CTRL_STAGE=3 APPLY_RC=52 \
    run_case 7 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 52 ] || die "Case7b — apply failure must outrank the deferred coverage gap (got $RC)"
ok "Case7b — a failed write is not masked by a deferred coverage-gap exit"

# An unreadable recorded hash must stop before the write, not guess at one.
set +e
CTRL_MODE=bounded_write CTRL_APPLY=1 CTRL_MAX_APPLY=3 CTRL_STAGE=3 PLAN_HASH_RC=53 \
    run_case 0 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 53 ] || die "Case7c — an unreadable plan hash must fail the service (got $RC)"
! grep -F 'evidence_velocity_allocator.ts' "$WORK/bun.log" | grep -Fq -- '--apply' \
    || die "Case7c — allocator apply ran without a verified plan hash"
grep -Fq 'recorded plan hash unreadable' "$WORK/curl.log" || die "Case7c — unreadable-hash Telegram missing"
ok "Case7c — an unreadable recorded hash blocks the write instead of guessing"

# Every degraded resolver path falls back to the observe-only posture, loudly,
# without blocking the nightly evidence record.
for degradation in resolver_exit unparsable inconsistent; do
    unset CTRL_ENV_OVERRIDE
    ctrl_rc=0
    case "$degradation" in
      resolver_exit) ctrl_rc=9 ;;
      unparsable) CTRL_ENV_OVERRIDE='EVIDENCE_VELOCITY_MODE=bounded_write
EVIDENCE_VELOCITY_APPLY=1
EVIDENCE_VELOCITY_SURPRISE=1' ;;
      inconsistent) CTRL_ENV_OVERRIDE='EVIDENCE_VELOCITY_MODE=observe
EVIDENCE_VELOCITY_APPLY=1
EVIDENCE_VELOCITY_MAX_APPLY=0
EVIDENCE_VELOCITY_ARMED_STAGE=3
EVIDENCE_VELOCITY_DEGRADED=0
EVIDENCE_VELOCITY_REASONS=armed_stage:3' ;;
    esac
    set +e
    CTRL_RC="$ctrl_rc" CTRL_ENV_OVERRIDE="${CTRL_ENV_OVERRIDE:-}" run_case 0 0 0 0 0 0 >/dev/null 2>&1
    RC=$?
    set -e
    [ "$RC" -eq 0 ] || die "Case8/$degradation — a degraded resolver must not block the observe record (got $RC)"
    grep -Fq -- '--mode observe' "$WORK/bun.log" || die "Case8/$degradation — observe plan was not recorded"
    ! grep -F 'evidence_velocity_allocator.ts' "$WORK/bun.log" | grep -Fq -- '--apply' \
        || die "Case8/$degradation — a degraded resolver must never authorise an allocator write"
    grep -Fq 'controller mode DEGRADED to observe' "$WORK/curl.log" || die "Case8/$degradation — degradation Telegram missing"
    unset CTRL_ENV_OVERRIDE
done
ok "Case8 — resolver failure, unparsable output, and inconsistent decisions all fall back to observe"

# A guard refusal already means enabled seat state is untrustworthy: the resolver
# must be told, so it can refuse to promote off observe.
set +e
CTRL_MODE=bounded_write CTRL_APPLY=1 CTRL_MAX_APPLY=3 CTRL_STAGE=3 run_case 8 0 0 0 0 0 >/dev/null 2>&1
RC=$?
set -e
grep -Fq 'evidence_velocity_controller_mode.ts --bench-refresh-degraded' "$WORK/bun.log" \
    || die "Case9 — resolver was not told the bench refresh degraded"
ok "Case9 — a degraded bench refresh reaches the controller-mode decision"

echo "═══ stub harness PASSED ($PASS checks) ═══"
