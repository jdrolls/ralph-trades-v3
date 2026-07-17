#!/usr/bin/env bash
# #1099 wrapper integration harness. Stubs bun/curl and never opens a DB or network.
# Run: bash scripts/__tests__/forward-test-bench-refresh-wrapper.test.sh
set -uo pipefail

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
mkdir -p "$PROJECT/scripts" "$STUB"
cp "$WRAPPER" "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh"

cat > "$STUB/bun" <<'EOF'
#!/usr/bin/env bash
set -eu
printf 'DATABASE_URL=%s ARGS=' "${DATABASE_URL:-}" >> "$BUN_LOG"
printf '%q ' "$@" >> "$BUN_LOG"
printf '\n' >> "$BUN_LOG"
case "$1" in
  */reconcile_sim_accounts.ts) exit "${RECONCILE_RC:-0}" ;;
  */refresh_bench.ts) exit "${REFRESH_RC:-0}" ;;
  */evidence_velocity_allocator.ts) exit "${ALLOCATOR_RC:-0}" ;;
  *) echo "unexpected bun script: $1" >&2; exit 97 ;;
esac
EOF
cat > "$STUB/curl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CURL_LOG"
exit 0
EOF
chmod +x "$STUB/bun" "$STUB/curl"

run_case() {
    : > "$WORK/bun.log"
    : > "$WORK/curl.log"
    BUN_LOG="$WORK/bun.log" CURL_LOG="$WORK/curl.log" \
    BUN_BIN="$STUB/bun" DATABASE_URL='postgres://stub/no-network' \
    TELEGRAM_BOT_TOKEN='token' TELEGRAM_CHAT_ID='chat' \
    REFRESH_RC="$1" ALLOCATOR_RC="$2" RECONCILE_RC=0 \
    PATH="$STUB:$PATH" bash "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh"
}

echo "═══ #1099 forward-test-bench-refresh wrapper stub harness ═══"

# Refresh success records an observe plan, in order, without success Telegram noise.
set +e
run_case 0 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 0 ] || die "Case1 — successful refresh + allocator should exit 0 (got $RC)"
REFRESH_LINE="$(grep -n 'refresh_bench.ts' "$WORK/bun.log" | cut -d: -f1)"
ALLOCATOR_LINE="$(grep -n 'evidence_velocity_allocator.ts' "$WORK/bun.log" | cut -d: -f1)"
[ -n "$REFRESH_LINE" ] || die "Case1 — refresh was not called"
[ -n "$ALLOCATOR_LINE" ] || die "Case1 — allocator was not called"
[ "$ALLOCATOR_LINE" -gt "$REFRESH_LINE" ] || die "Case1 — allocator must run after refresh"
grep -Fq -- '--mode observe' "$WORK/bun.log" || die "Case1 — allocator must use observe mode"
grep -Fq -- '--record' "$WORK/bun.log" || die "Case1 — allocator must persist its plan"
grep -Fq -- '--input-as-of' "$WORK/bun.log" || die "Case1 — allocator needs deterministic input-as-of"
grep -Fq -- '--max-age-hours 26' "$WORK/bun.log" || die "Case1 — allocator freshness window missing"
grep -Fq 'DATABASE_URL=postgres://stub/no-network' "$WORK/bun.log" || die "Case1 — allocator must inherit DATABASE_URL"
! grep -Fq -- '--apply' "$WORK/bun.log" || die "Case1 — wrapper must never invoke --apply"
[ ! -s "$WORK/curl.log" ] || die "Case1 — successful run must not add Telegram spam"
ok "Case1 — refresh success records observe-only plan with no --apply"

# A failed refresh preserves its existing fail-loud behavior and never reaches allocator.
set +e
run_case 41 0 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 41 ] || die "Case2 — refresh failure should propagate exit 41 (got $RC)"
! grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case2 — allocator ran after refresh failure"
grep -Fq 'forward-test-bench-refresh FAILED' "$WORK/curl.log" || die "Case2 — refresh failure Telegram missing"
ok "Case2 — refresh failure skips allocator and remains loud"

# The allocator is mandatory integration: failure marks the existing service failed.
set +e
run_case 0 42 >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 42 ] || die "Case3 — allocator failure should propagate exit 42 (got $RC)"
grep -Fq 'evidence_velocity_allocator.ts' "$WORK/bun.log" || die "Case3 — allocator was not invoked"
grep -Fq 'evidence-velocity-allocator FAILED' "$WORK/curl.log" || die "Case3 — allocator failure Telegram missing"
! grep -Fq -- '--apply' "$WORK/bun.log" || die "Case3 — failure path must never invoke --apply"
ok "Case3 — allocator failure sends named Telegram and fails service"

# A missing BUN_BIN must retain the wrapper's existing loud 127 contract.
: > "$WORK/curl.log"
set +e
BUN_LOG="$WORK/bun.log" CURL_LOG="$WORK/curl.log" \
PATH="$STUB:/usr/bin:/bin" BUN_BIN="$WORK/missing-bun" DATABASE_URL='postgres://stub/no-network' \
TELEGRAM_BOT_TOKEN='token' TELEGRAM_CHAT_ID='chat' \
bash "$PROJECT/scripts/forward-test-bench-refresh-wrapper.sh" >/dev/null 2>&1
RC=$?
set -e
[ "$RC" -eq 127 ] || die "Case4 — missing bun should exit 127 (got $RC)"
grep -Fq 'bun not found' "$WORK/curl.log" || die "Case4 — missing bun Telegram missing"
ok "Case4 — missing bun fails loud without a real invocation"

echo "═══ stub harness PASSED ($PASS checks) ═══"
