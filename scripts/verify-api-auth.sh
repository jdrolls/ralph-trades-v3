#!/usr/bin/env bash
# Issue #21 — verify the API bearer-auth middleware is enforcing in production.
# Run AFTER a deploy that lands origin/main onto dora. Exits non-zero on any
# probe mismatch so it composes into post-deploy gates.
#
# Usage:
#   RALPH_API_INTERNAL_SECRET=<32+ hex chars> ./scripts/verify-api-auth.sh
#
# What it checks (all run from inside dora — :4000 is UFW-blocked publicly):
#   1. GET  /api/health                          → 200  (read-only, exempt)
#   2. POST /api/engine/mode  (no auth)          → 401  (mutation gate)
#   3. POST /api/engine/mode  (bogus bearer)     → 401  (mutation gate)
#   4. POST /api/engine/mode  (correct bearer)   → 200  (legitimate caller)
#
# Probe #4 sends an idempotent body that matches the running mode shape, so a
# 200 confirms auth without changing engine behavior.

set -euo pipefail

if [[ -z "${RALPH_API_INTERNAL_SECRET:-}" ]]; then
  echo "FATAL: RALPH_API_INTERNAL_SECRET env var is not set." >&2
  echo "       Pass the value used in dora's systemd units." >&2
  exit 2
fi

SECRET="$RALPH_API_INTERNAL_SECRET"

# Capture the engine's current mode so probe #4 is a no-op write.
CURRENT_MODE=$(ssh ralph-live "curl -s http://127.0.0.1:4000/api/engine/mode" 2>/dev/null || echo '{}')

PASS=0
FAIL=0

check() {
  local label="$1"
  local expected="$2"
  local actual="$3"
  if [[ "$actual" == "$expected" ]]; then
    printf "  ✓ %-50s → %s\n" "$label" "$actual"
    PASS=$((PASS+1))
  else
    printf "  ✗ %-50s → got %s (expected %s)\n" "$label" "$actual" "$expected"
    FAIL=$((FAIL+1))
  fi
}

echo
echo "── Verifying API auth on dora (PR #59 / closes #21) ──────────"

# Probe 1 — GET health, expect 200
code=$(ssh ralph-live 'curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:4000/api/health')
check "GET /api/health" "200" "$code"

# Probe 2 — POST no auth, expect 401
code=$(ssh ralph-live 'curl -s -o /dev/null -w "%{http_code}" -X POST http://127.0.0.1:4000/api/engine/mode -H "content-type: application/json" -d "{}"')
check "POST /api/engine/mode (no auth)" "401" "$code"

# Probe 3 — POST bogus bearer, expect 401
code=$(ssh ralph-live 'curl -s -o /dev/null -w "%{http_code}" -X POST http://127.0.0.1:4000/api/engine/mode -H "authorization: Bearer wrong" -H "content-type: application/json" -d "{}"')
check "POST /api/engine/mode (bogus bearer)" "401" "$code"

# Probe 4 — POST correct bearer, expect 200. Echo the current mode so this is a no-op.
code=$(ssh ralph-live "curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:4000/api/engine/mode -H 'authorization: Bearer $SECRET' -H 'content-type: application/json' -d '$CURRENT_MODE'")
check "POST /api/engine/mode (correct bearer)" "200" "$code"

# Probe 5 — confirm the dashboard end-to-end: rewrite injects bearer and hits API.
# /api/engine/status is a benign GET so this measures dashboard → API plumbing
# rather than auth, but it catches a class of breakage where a deploy succeeded
# at the source level but the dashboard build didn't pick up the new middleware.
code=$(ssh ralph-live 'curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:3000/api/engine/status')
check "Dashboard rewrite → API GET" "200" "$code"

echo
echo "── Summary ──────────────────────────────────────────────────"
printf "  pass: %d   fail: %d\n" "$PASS" "$FAIL"
echo

if [[ $FAIL -gt 0 ]]; then
  echo "Auth verification FAILED. Likely causes:"
  echo "  • dora rsync didn't replace api/src/index.ts (check dora git state)"
  echo "  • ralph-api wasn't restarted after rsync"
  echo "  • RALPH_API_INTERNAL_SECRET in dora systemd doesn't match the value passed here"
  echo "  • Dashboard wasn't rebuilt with the new middleware"
  exit 1
fi

echo "✓ All auth probes pass. #21 is enforcing in production."
