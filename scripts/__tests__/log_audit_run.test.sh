#!/usr/bin/env bash
# Regression coverage for scripts/log_audit_run.sh issue #821:
# ralph-discovery may not have jq, but nightly-batch still must append a valid
# audit-runs JSONL row.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="$REPO_ROOT/scripts/log_audit_run.sh"
[ -r "$TARGET" ] || { echo "FATAL: target not found: $TARGET" >&2; exit 1; }

PASS=0
FAIL=0

ok() { PASS=$((PASS + 1)); echo "  PASS  $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL  $*" >&2; }

REAL_DIRNAME="$(command -v dirname)"
REAL_MKDIR="$(command -v mkdir)"
REAL_CAT="$(command -v cat)"
REAL_CHMOD="$(command -v chmod)"
REAL_RM="$(command -v rm)"
REAL_BASH="$(command -v bash)"
REAL_JQ="$(command -v jq || true)"

TMP_BASE="$(mktemp -d)"
cleanup() { "$REAL_RM" -rf "$TMP_BASE"; }
trap cleanup EXIT

make_path() {
  local mode="$1"
  STUB_DIR="$TMP_BASE/path-$mode"
  "$REAL_MKDIR" -p "$STUB_DIR"

  "$REAL_CAT" > "$STUB_DIR/date" <<STUB
#!$REAL_BASH
printf '2026-07-07T12:34:56Z\n'
STUB
  "$REAL_CHMOD" +x "$STUB_DIR/date"

  "$REAL_CAT" > "$STUB_DIR/hostname" <<STUB
#!$REAL_BASH
printf 'audit-host\n'
STUB
  "$REAL_CHMOD" +x "$STUB_DIR/hostname"

  "$REAL_CAT" > "$STUB_DIR/dirname" <<STUB
#!$REAL_BASH
exec "$REAL_DIRNAME" "\$@"
STUB
  "$REAL_CHMOD" +x "$STUB_DIR/dirname"

  "$REAL_CAT" > "$STUB_DIR/mkdir" <<STUB
#!$REAL_BASH
exec "$REAL_MKDIR" "\$@"
STUB
  "$REAL_CHMOD" +x "$STUB_DIR/mkdir"

  if [[ "$mode" == "jq" ]]; then
    if [[ -n "$REAL_JQ" ]]; then
      "$REAL_CAT" > "$STUB_DIR/jq" <<STUB
#!$REAL_BASH
exec "$REAL_JQ" "\$@"
STUB
    else
      "$REAL_CAT" > "$STUB_DIR/jq" <<STUB
#!$REAL_BASH
printf '{"via":"jq-stub"}\n'
STUB
    fi
    "$REAL_CHMOD" +x "$STUB_DIR/jq"
  fi
}

assert_eq() {
  local label="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    ok "$label"
  else
    bad "$label"$'\n'"        expected: $expected"$'\n'"        actual:   $actual"
  fi
}

assert_rc() {
  local label="$1" expected="$2" actual="$3"
  if [[ "$expected" -eq "$actual" ]]; then
    ok "$label"
  else
    bad "$label expected rc=$expected got rc=$actual"
  fi
}

echo "Test 1 - no jq fallback writes escaped one-line JSON"
make_path no-jq
LOG1="$TMP_BASE/no-jq/audit-runs.jsonl"
SUMMARY=$'quote " backslash \\ tab \t cr \r lf \n backspace \b form \f ctrl \001 end'
ISSUES=$'#821 "quoted"'
ERROR_MSG=$'bad \\ err\nline'
out="$(PATH="$STUB_DIR" RALPH_AUDIT_LOG="$LOG1" "$REAL_BASH" "$TARGET" post_market nightly-batch partial "$SUMMARY" "$ISSUES" "$ERROR_MSG" "2026-07-07T12:00:00Z" 2>&1)"
rc=$?
assert_rc "no-jq fallback exits 0" 0 "$rc"
line="$("$REAL_CAT" "$LOG1" 2>/dev/null || true)"
expected='{"started_at":"2026-07-07T12:00:00Z","completed_at":"2026-07-07T12:34:56Z","check_type":"post_market","source":"nightly-batch","result":"partial","summary":"quote \" backslash \\ tab \t cr \r lf \n backspace \b form \f ctrl \u0001 end","github_issues":"#821 \"quoted\"","error":"bad \\ err\nline","host":"audit-host"}'
assert_eq "no-jq fallback JSON is exactly escaped" "$expected" "$line"
case "$line" in
  *$'\n'*|*$'\r'*|*$'\t'*|*$'\b'*|*$'\f'*|*$'\001'*) bad "fallback JSON contains raw control characters" ;;
  *) ok "fallback JSON contains no raw control characters" ;;
esac

echo
echo "Test 2 - jq present keeps jq path"
make_path jq
LOG2="$TMP_BASE/with-jq/audit-runs.jsonl"
out="$(PATH="$STUB_DIR" RALPH_AUDIT_LOG="$LOG2" "$REAL_BASH" "$TARGET" pre_market cron pass "ok" 2>&1)"
rc=$?
assert_rc "jq-present path exits 0" 0 "$rc"
line="$("$REAL_CAT" "$LOG2" 2>/dev/null || true)"
if [[ -n "$REAL_JQ" ]]; then
  actual="$(printf '%s' "$line" | "$REAL_JQ" -r '[.check_type,.source,.result,.summary,.host] | @tsv')"
  assert_eq "jq-present path writes contract fields" $'pre_market\tcron\tpass\tok\taudit-host' "$actual"
else
  assert_eq "jq-present path used jq stub output" '{"via":"jq-stub"}' "$line"
fi

echo
echo "Test 3 - validation still rejects invalid result before append"
make_path no-jq
LOG3="$TMP_BASE/invalid/audit-runs.jsonl"
out="$(PATH="$STUB_DIR" RALPH_AUDIT_LOG="$LOG3" "$REAL_BASH" "$TARGET" post_market nightly-batch bogus "summary" 2>&1)"
rc=$?
assert_rc "invalid result exits 2" 2 "$rc"
if [[ ! -s "$LOG3" ]]; then
  ok "invalid result appends no row"
else
  bad "invalid result unexpectedly appended a row"
fi

echo
echo "----------------------------------------"
printf 'PASS: %d   FAIL: %d\n' "$PASS" "$FAIL"
echo "----------------------------------------"

if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
