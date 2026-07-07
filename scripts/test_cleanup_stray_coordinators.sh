#!/usr/bin/env bash
# Stub-harness for scripts/cleanup-stray-coordinators.sh.
#
# Run: bash scripts/test_cleanup_stray_coordinators.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${SCRIPT_DIR}/cleanup-stray-coordinators.sh"

WORK="$(mktemp -d -t cleanup-stray-coordinators-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

BIN="${WORK}/bin"
mkdir -p "$BIN"
PGREP_LOG="${WORK}/pgrep.log"
KILL_LOG="${WORK}/kill.log"
SLEEP_LOG="${WORK}/sleep.log"

cat > "$BIN/pgrep" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$STUB_PGREP_LOG"
if [[ "$1" != "-u" ]]; then
  echo "expected first pgrep arg to be -u, got: $*" >&2
  exit 64
fi
if [[ "$2" != "$STUB_EXPECTED_USER" ]]; then
  echo "expected pgrep user $STUB_EXPECTED_USER, got: $2" >&2
  exit 65
fi
printf '%s\n' 424242
STUB
chmod +x "$BIN/pgrep"

run_case() {
  local name="$1"
  local expected_user="$2"
  shift 2

  : > "$PGREP_LOG"
  : > "$KILL_LOG"
  : > "$SLEEP_LOG"

  env \
    PATH="$BIN:$PATH" \
    STUB_EXPECTED_USER="$expected_user" \
    STUB_PGREP_LOG="$PGREP_LOG" \
    STUB_KILL_LOG="$KILL_LOG" \
    STUB_SLEEP_LOG="$SLEEP_LOG" \
    "$@" bash -c '
      kill() { echo "$*" >> "$STUB_KILL_LOG"; }
      sleep() { echo "$*" >> "$STUB_SLEEP_LOG"; }
      source "$1"
    ' _ "$TARGET"

  [[ "$(wc -l < "$PGREP_LOG" | tr -d ' ')" == "2" ]] || {
    echo "FAIL $name: expected two pgrep calls"
    cat "$PGREP_LOG"
    exit 1
  }
  grep -q -- "-TERM 424242" "$KILL_LOG" || {
    echo "FAIL $name: missing SIGTERM kill"
    cat "$KILL_LOG"
    exit 1
  }
  grep -q -- "-KILL 424242" "$KILL_LOG" || {
    echo "FAIL $name: missing SIGKILL kill"
    cat "$KILL_LOG"
    exit 1
  }
  [[ "$(cat "$SLEEP_LOG")" == "5" ]] || {
    echo "FAIL $name: sleep was not stubbed as expected"
    cat "$SLEEP_LOG"
    exit 1
  }
  echo "PASS $name"
}

run_case "defaults to effective uid" "$(id -u)" env
run_case "honors explicit process user override" "root" env RALPH_COORDINATOR_USER=root

echo "ALL_TESTS_PASS"
