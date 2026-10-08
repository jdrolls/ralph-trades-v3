#!/usr/bin/env bash
# pmc_route_finding.test.sh — stub-gh tests for scripts/pmc_route_finding.sh.
#
# Usage: bash scripts/__tests__/pmc_route_finding.test.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROUTER="$(dirname "$SCRIPT_DIR")/pmc_route_finding.sh"
KEY="F_COPY_TRADE_PNL_DIVERGENCE: Strategy 561 M2K.v.0"
DATE="2026-10-08"
# 2026-10-08T12:00:00Z
export PMC_NOW_EPOCH=1791460800

PASS=0
FAIL=0

assert() {
  local name="$1" expr="$2"
  if eval "$expr"; then
    printf '  PASS  %s\n' "$name"; PASS=$((PASS+1))
  else
    printf '  FAIL  %s  [expr: %s]\n' "$name" "$expr"; FAIL=$((FAIL+1))
  fi
}

# The stub reads canned JSON from $STUB_DIR and logs every call.
setup() {
  STUB_DIR="$(mktemp -d)"
  export STUB_DIR
  printf '[]' > "$STUB_DIR/open.json"
  printf '[]' > "$STUB_DIR/closed.json"
  : > "$STUB_DIR/comments.txt"
  : > "$STUB_DIR/calls.log"
  cat > "$STUB_DIR/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/calls.log"
case "$1 $2" in
  "issue list")
    [[ -f "$STUB_DIR/fail_list" ]] && exit 1
    state=""; prev=""
    for a in "$@"; do [[ "$prev" == "--state" ]] && state="$a"; prev="$a"; done
    cat "$STUB_DIR/$state.json" ;;
  "issue view") [[ -f "$STUB_DIR/fail_view" ]] && exit 1; cat "$STUB_DIR/comments.txt" ;;
  "issue comment")
    [[ -f "$STUB_DIR/fail_comment" ]] && exit 1
    prev=""; for a in "$@"; do [[ "$prev" == "--body-file" ]] && cp "$a" "$STUB_DIR/last_body"; prev="$a"; done ;;
  "issue reopen") [[ -f "$STUB_DIR/fail_reopen" ]] && exit 1; echo reopened ;;
  "issue create") [[ -f "$STUB_DIR/fail_create" ]] && exit 1; echo "https://github.com/jdrolls/ralph-trades-v3/issues/9001" ;;
esac
STUB
  chmod +x "$STUB_DIR/gh"
  export PMAUDIT_GH_CMD="$STUB_DIR/gh"
  BODY="$STUB_DIR/body.md"
  printf 'evidence with $0.00 and `backticks` and $(echo pwned)\n' > "$BODY"
}

run() { OUT="$(bash "$ROUTER" --date "$DATE" --key "$KEY" --body-file "$BODY" 2>"$STUB_DIR/stderr")"; RC=$?; }
calls() { grep -c "^issue $1" "$STUB_DIR/calls.log"; }

echo "open tracker gets a recurrence comment, no new issue"
setup
printf '[{"number":2092,"title":"[Post-Market 2026-10-07] %s","closedAt":null},{"number":2080,"title":"[Post-Market 2026-09-30] %s","closedAt":null},{"number":2091,"title":"[Post-Market 2026-10-06] F_COPY_TRADE_PNL_DIVERGENCE: Strategy 1308 CL.v.0","closedAt":null}]' "$KEY" "$KEY" > "$STUB_DIR/open.json"
run
assert "routes to the oldest matching issue" '[[ "$OUT" == "RECURRENCE #2080" && $RC -eq 0 ]]'
assert "never creates" '[[ $(calls create) -eq 0 ]]'
assert "comment carries the idempotency marker" 'grep -qF "<!-- pmc-recurrence:$DATE:$KEY -->" "$STUB_DIR/last_body"'
assert "evidence is not shell-expanded" 'grep -qF "\$(echo pwned)" "$STUB_DIR/last_body"'

echo "rerun on the same date is idempotent"
cp "$STUB_DIR/last_body" "$STUB_DIR/comments.txt"
: > "$STUB_DIR/calls.log"
run
assert "reports EXISTING" '[[ "$OUT" == "EXISTING #2080" ]]'
assert "no second comment" '[[ $(calls comment) -eq 0 ]]'

echo "same-date open issue is reported, not re-commented"
setup
printf '[{"number":2100,"title":"[Post-Market %s] %s","closedAt":null}]' "$DATE" "$KEY" > "$STUB_DIR/open.json"
run
assert "EXISTING same-day issue" '[[ "$OUT" == "EXISTING #2100" && $(calls comment) -eq 0 && $(calls create) -eq 0 ]]'

echo "a different strategy never matches (prefix collision 561 vs 5610)"
setup
printf '[{"number":3000,"title":"[Post-Market 2026-10-07] F_COPY_TRADE_PNL_DIVERGENCE: Strategy 5610 M2K.v.0","closedAt":null}]' > "$STUB_DIR/open.json"
run
assert "files fresh" '[[ "$OUT" == "FILED #9001" && $(calls comment) -eq 0 ]]'

echo "recently closed tracker is reopened with the recurrence"
setup
printf '[{"number":1639,"title":"[Post-Market 2026-09-01] %s","closedAt":"2026-09-20T00:00:00Z"},{"number":1700,"title":"[Post-Market 2026-09-25] %s","closedAt":"2026-10-01T00:00:00Z"}]' "$KEY" "$KEY" > "$STUB_DIR/closed.json"
run
assert "reopens the most recently closed" '[[ "$OUT" == "REOPENED #1700" && $(calls create) -eq 0 ]]'

echo "a tracker closed outside the window is not reopened"
setup
printf '[{"number":1500,"title":"[Post-Market 2026-07-01] %s","closedAt":"2026-07-02T00:00:00Z"}]' "$KEY" > "$STUB_DIR/closed.json"
run
assert "files fresh" '[[ "$OUT" == "FILED #9001" && $(calls reopen) -eq 0 ]]'

echo "lookup failure never files (would duplicate on retry)"
setup
touch "$STUB_DIR/fail_list"
run
assert "exit 3 and no create" '[[ $RC -eq 3 && $(calls create) -eq 0 && -z "$OUT" ]]'

echo "comment-history failure never files"
setup
printf '[{"number":2080,"title":"[Post-Market 2026-09-30] %s","closedAt":null}]' "$KEY" > "$STUB_DIR/open.json"
touch "$STUB_DIR/fail_view"
run
assert "exit 3 and no write" '[[ $RC -eq 3 && $(calls create) -eq 0 && $(calls comment) -eq 0 ]]'

echo "failed comment falls back to a fresh issue (a lost recurrence is worse)"
setup
printf '[{"number":2080,"title":"[Post-Market 2026-09-30] %s","closedAt":null}]' "$KEY" > "$STUB_DIR/open.json"
touch "$STUB_DIR/fail_comment"
run
assert "FILED fallback" '[[ "$OUT" == "FILED #9001" && $RC -eq 0 ]]'

echo "every write failing exits 4"
touch "$STUB_DIR/fail_create"
run
assert "exit 4" '[[ $RC -eq 4 ]]'

echo "bad arguments are rejected"
setup
OUT="$(bash "$ROUTER" --date 2026-10-08 --key "not a key" --body-file "$BODY" 2>/dev/null)"; RC=$?
assert "bad key exits 2" '[[ $RC -eq 2 && $(wc -l < "$STUB_DIR/calls.log") -eq 0 ]]'
OUT="$(bash "$ROUTER" --date 10/08/2026 --key "$KEY" --body-file "$BODY" 2>/dev/null)"; RC=$?
assert "bad date exits 2" '[[ $RC -eq 2 ]]'

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ $FAIL -eq 0 ]]
