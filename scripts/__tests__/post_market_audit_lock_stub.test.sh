#!/usr/bin/env bash
# Hermetic regression for #1969's producer/fallback exclusion lock.

set -uo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$TEST_DIR/../.." && pwd)"
TARGET="$REPO_DIR/scripts/run_full_post_market_audit.sh"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

mkdir -p "$T/repo/scripts" "$T/repo/engine/.venv/bin" "$T/repo/engine/state"
cp "$TARGET" "$T/repo/scripts/run_full_post_market_audit.sh"
: > "$T/repo/scripts/post_market_audit.py"
cat > "$T/repo/engine/.venv/bin/python3" <<'EOF'
#!/usr/bin/env bash
sleep "${STUB_AUDIT_SLEEP:-0}"
printf 'stub audit complete\n'
EOF
chmod +x "$T/repo/engine/.venv/bin/python3"

RALPH_POST_MARKET_AUDIT_LOCK="$T/audit.lock" STUB_AUDIT_SLEEP=2 \
  bash "$T/repo/scripts/run_full_post_market_audit.sh" 2026-09-17 \
  >"$T/first.out" 2>&1 &
first_pid=$!
sleep 0.2

rc=0
RALPH_POST_MARKET_AUDIT_LOCK="$T/audit.lock" \
  bash "$T/repo/scripts/run_full_post_market_audit.sh" 2026-09-17 \
  >"$T/second.out" 2>&1 || rc=$?

if [[ "$rc" != "75" ]] || ! grep -q 'post-market audit already running' "$T/second.out"; then
  echo "FAIL: expected duplicate invocation rc=75, got rc=$rc" >&2
  kill "$first_pid" 2>/dev/null || true
  wait "$first_pid" 2>/dev/null || true
  exit 1
fi

wait "$first_pid"
grep -q 'stub audit complete' "$T/first.out"
echo "PASS: producer/fallback lock rejects duplicate heavyweight audit"
