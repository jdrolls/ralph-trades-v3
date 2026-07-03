#!/usr/bin/env bash
# The functions/vars below are override SEAMS: redefined here and invoked
# INDIRECTLY by the sourced autodeploy.sh functions (shellcheck can't see the
# indirection), and `A && ok || die` is the intentional test assertion idiom.
# shellcheck disable=SC2329,SC2034,SC2015
# scripts/__tests__/autodeploy_stub.test.sh
#
# #880 — mandatory stub-harness (FixIssue #52 ISC) for scripts/autodeploy.sh.
# Proves the deploy rails end-to-end with NO live box: classification, the
# ralph-live restart safety gate (each flat-check independently blocks),
# session-window awareness, the SHA-assert abort path, the exit-42 QUEUED line,
# rollback against a real bare repo, idempotency, and the gotcha #81 grep.
# Runs on any host.
#   Run: bash scripts/__tests__/autodeploy_stub.test.sh
#
# NOTE: autodeploy.sh runs `set -euo pipefail` at top level, so `source`-ing it
# turns on -e in THIS shell. We `set +e` immediately after every source so the
# test's own `; RC=$?` / `|| die` capture patterns work (the test itself must
# not fall into the gotcha #81 trap it verifies). `resource` restores every
# function to its real definition between cases.

set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/autodeploy.sh"
PASS=0
ok()  { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[ -f "$SCRIPT" ] || die "script not found: $SCRIPT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
export AUTODEPLOY_LOG="$WORK/autodeploy.log"   # keep tests off ~/Library/Logs

# shellcheck disable=SC1090
resource() { source "$SCRIPT"; set +e; }

echo "═══ #880 autodeploy stub-harness ═══"

# ─────────────────────────────────────────────────────────────────────────────
# Case 1 (AC1): --dry-run on a real merge SHA → classification + plan, ZERO ssh.
#   A PATH-stub `ssh` records every call; the log must stay empty in dry-run.
# ─────────────────────────────────────────────────────────────────────────────
STUB="$WORK/stubbin"; mkdir -p "$STUB"
cat > "$STUB/ssh" <<EOF
#!/usr/bin/env bash
echo "SSH_CALLED \$*" >> "$WORK/ssh.log"
exit 0
EOF
chmod +x "$STUB/ssh"
: > "$WORK/ssh.log"

REAL_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
OUT="$(cd "$REPO_ROOT" && PATH="$STUB:$PATH" bash "$SCRIPT" "$REAL_SHA" --dry-run 2>&1)"; RC=$?
[ "$RC" -eq 0 ] || die "Case1 — dry-run should exit 0 (got $RC)"
echo "$OUT" | grep -q "classification:" || die "Case1 — dry-run must print classification"
echo "$OUT" | grep -q "DRY-RUN complete" || die "Case1 — dry-run must print completion line"
[ ! -s "$WORK/ssh.log" ] || die "Case1 — dry-run made ssh calls (must be ZERO): $(cat "$WORK/ssh.log")"
ok "Case1 (AC1) — dry-run prints classification+plan, ZERO ssh mutations"

# From here on: source the script (main is guarded) and drive functions directly.
resource

# ── Case 2 (ISC-9): classification of synthetic path lists ──
[ "$(printf 'dashboard/src/app/page.tsx\n' | classify_paths)" = "ralph-dashboard" ] || die "Case2 — dashboard"
[ "$(printf 'api/src/routes/live.ts\n' | classify_paths)" = "ralph-api" ] || die "Case2 — api"
[ "$(printf 'engine/src/live/executor.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — engine live"
[ "$(printf 'engine/src/crosstrade/client.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — crosstrade→live"
[ "$(printf 'engine/src/tradovate/client.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — tradovate→live"
[ "$(printf 'engine/src/main.py\n' | classify_paths)" = "ralph-engine" ] || die "Case2 — engine else"
[ "$(printf 'docs/GIT_WORKFLOW.md\nAGENTS.md\n' | classify_paths)" = "docs-only" ] || die "Case2 — docs-only"
[ "$(printf '' | classify_paths)" = "none" ] || die "Case2 — empty→none"
MULTI="$(printf 'dashboard/x.tsx\napi/y.ts\nengine/src/live/z.py\nengine/src/main.py\n' | classify_paths)"
[ "$MULTI" = "ralph-dashboard ralph-api ralph-live ralph-engine" ] || die "Case2 — multi: got '$MULTI'"
ok "Case2 (ISC-9) — path classification correct for every service class + docs-only + multi"

# ── Case 3: docs/*.md never spuriously trigger a service; mixed doc+code deploys code ──
[ "$(printf 'docs/a.md\ndocs/prop-farming/b.md\n' | classify_paths)" = "docs-only" ] || die "Case3 — nested docs"
[ "$(printf 'README.md\nengine/src/main.py\n' | classify_paths)" = "ralph-engine" ] || die "Case3 — md+engine mixes to engine"
ok "Case3 — docs/*.md never spuriously classify a service; mixed doc+code deploys the code"

# ── Case 4 (AC3): ralph-live restart gate — each flat-check independently blocks ──
MERGE_SHA="deadbeef"
window_ok() { return 0; }
probe_db_open_positions() { echo 0; }
probe_crosstrade_flat()   { return 0; }
probe_working_orders()    { echo 0; }
ralph_live_restart_safe && ok "Case4a — all flat + open window → gate PASSES" \
  || die "Case4a — all-flat should pass (reason=$BLOCK_REASON)"
probe_db_open_positions() { echo 2; }
ralph_live_restart_safe && die "Case4b — db_open_positions=2 must block"
[ "$BLOCK_REASON" = "db_open_positions=2" ] || die "Case4b — wrong reason: $BLOCK_REASON"
ok "Case4b — DB open positions independently blocks ($BLOCK_REASON)"
probe_db_open_positions() { echo 0; }
probe_crosstrade_flat()   { return 1; }
ralph_live_restart_safe && die "Case4c — crosstrade not-flat must block"
[ "$BLOCK_REASON" = "crosstrade_not_flat_or_unverified" ] || die "Case4c — wrong reason: $BLOCK_REASON"
ok "Case4c — CrossTrade copier not-flat/unverified independently blocks ($BLOCK_REASON)"
probe_crosstrade_flat() { return 0; }
probe_working_orders()  { echo 3; }
ralph_live_restart_safe && die "Case4d — working_orders=3 must block"
[ "$BLOCK_REASON" = "working_orders=3" ] || die "Case4d — wrong reason: $BLOCK_REASON"
ok "Case4d — working orders/brackets independently blocks ($BLOCK_REASON)"
probe_working_orders() { echo 0; }
window_ok() { return 1; }
ralph_live_restart_safe && die "Case4e — closed window must block"
[ "$BLOCK_REASON" = "outside_safe_window" ] || die "Case4e — wrong reason: $BLOCK_REASON"
ok "Case4e — outside safe window independently blocks ($BLOCK_REASON)"
# Fail-closed default: unset CT/orders probes → block (never trust unverified flat).
resource
MERGE_SHA="deadbeef"; window_ok() { return 0; }; probe_db_open_positions() { echo 0; }
AUTODEPLOY_CT_CMD=""; AUTODEPLOY_ORDERS_CMD=""
ralph_live_restart_safe && die "Case4f — unset CT/orders probes must FAIL CLOSED"
[ "$BLOCK_REASON" = "crosstrade_not_flat_or_unverified" ] || die "Case4f — expected fail-closed crosstrade, got: $BLOCK_REASON"
ok "Case4f — unset CrossTrade/orders probes FAIL CLOSED (money-path safe default)"

# ── Case 5 (session-awareness): window_safe_at across CT sessions ──
resource
ep() { TZ='America/Chicago' date -j -f '%Y-%m-%d %H:%M' "$1" +%s 2>/dev/null \
       || TZ='America/Chicago' date -d "$1" +%s 2>/dev/null; }
sat=$(ep '2026-07-04 12:00'); wed_noon=$(ep '2026-07-01 12:00')
wed_break=$(ep '2026-07-01 16:30'); sun_open=$(ep '2026-07-05 18:00')
fri_wknd=$(ep '2026-07-03 17:00')
[ -n "$sat" ] && [ -n "$wed_noon" ] || die "Case5 — epoch helper produced nothing (date parsing failed)"
window_safe_at "$sat"       && ok "Case5a — Sat noon CT = weekend safe" || die "Case5a — Sat must be safe"
window_safe_at "$wed_noon"  && die "Case5b — Wed noon CT must be UNSAFE" ; ok "Case5b — Wed noon CT = unsafe (market open)"
window_safe_at "$wed_break" && ok "Case5c — Wed 16:30 CT = daily maintenance break safe" || die "Case5c — Wed 16:30 must be safe"
window_safe_at "$sun_open"  && die "Case5d — Sun 18:00 CT must be UNSAFE" ; ok "Case5d — Sun 18:00 CT = unsafe (Globex reopened)"
window_safe_at "$fri_wknd"  && ok "Case5e — Fri 17:00 CT = weekend safe" || die "Case5e — Fri 17:00 must be safe"

# ── Case 6 (AC4): exit-42 QUEUED line from deploy_live when the gate blocks ──
resource
ALLOW_RESTART=1
pull_and_assert() { PRIOR_SHA="priorsha"; return 0; }
window_ok() { return 1; }
DEPLOY_QUEUED=0
# Redirect to a file (NOT $(...)) so the DEPLOY_QUEUED global is set in THIS shell,
# not a command-substitution subshell.
deploy_live > "$WORK/q.out" 2>/dev/null
[ "${DEPLOY_QUEUED:-0}" -eq 1 ] || die "Case6 — DEPLOY_QUEUED must be set when gated"
grep -qE '^QUEUED: outside_safe_window next_window=' "$WORK/q.out" \
  || die "Case6 — missing machine-readable QUEUED line; got: $(cat "$WORK/q.out")"
ok "Case6 (AC4) — gated restart emits 'QUEUED: <reason> next_window=<ts>' (exit-42 path)"

# ── Case 7 (AC2): SHA-assert failure aborts before any service is touched ──
resource
MERGE_SHA="target999"
: > "$WORK/service.log"; : > "$WORK/rollback.log"
box_git() { return 0; }                                  # fetch/pull succeed
_head_calls=0
probe_remote_head() { _head_calls=$((_head_calls+1)); if [ "$_head_calls" -eq 1 ]; then echo "priorsha"; else echo "WRONGSHA"; fi; }
run_service_deploy() { echo "DEPLOY_CALLED $*" >> "$WORK/service.log"; }
rollback_box() { echo "ROLLBACK $*" >> "$WORK/rollback.log"; }
verify_web_service() { return 0; }
deploy_web_service "ralph-api"; DRC=$?
[ "$DRC" -ne 0 ] || die "Case7 — SHA mismatch must make deploy_web_service return non-zero (got $DRC)"
[ ! -s "$WORK/service.log" ] || die "Case7 — service deploy ran despite SHA mismatch: $(cat "$WORK/service.log")"
grep -q ROLLBACK "$WORK/rollback.log" || die "Case7 — rollback must fire on SHA mismatch"
ok "Case7 (AC2) — SHA-assert failure → non-zero, rollback fired, service NEVER deployed"

# ── Case 8 (ISC-10): idempotency — already at SHA → verify-only, no pull ──
resource
: > "$WORK/boxgit.log"
MERGE_SHA="samesha"
box_git() { echo "BOXGIT $*" >> "$WORK/boxgit.log"; return 0; }
probe_remote_head() { echo "samesha"; }
PRIOR_SHA=""
pull_and_assert "ralph-live"; PRC=$?
[ "$PRC" -eq 0 ] || die "Case8 — already-at-SHA pull_and_assert should return 0 (got $PRC)"
grep -qE 'BOXGIT (fetch|pull)' "$WORK/boxgit.log" && die "Case8 — no fetch/pull must run when already at SHA: $(cat "$WORK/boxgit.log")"
ok "Case8 (ISC-10) — already-at-SHA is verify-only (no fetch/pull mutation)"

# ── Case 9 (AC5): rollback restores prior SHA on a real bare/test repo ──
resource
TREPO="$WORK/testrepo"; mkdir -p "$TREPO"
git -C "$TREPO" init -q
git -C "$TREPO" config user.email t@t; git -C "$TREPO" config user.name t
echo v1 > "$TREPO/f"; git -C "$TREPO" add f; git -C "$TREPO" commit -qm c1
C1="$(git -C "$TREPO" rev-parse HEAD)"
echo v2 > "$TREPO/f"; git -C "$TREPO" add f; git -C "$TREPO" commit -qm c2
C2="$(git -C "$TREPO" rev-parse HEAD)"
[ "$C1" != "$C2" ] || die "Case9 — test repo setup failed"
box_git() { shift; git -C "$TREPO" "$@"; }               # route the box at the test repo
rollback_box "ralph-live" "$C1"; RBRC=$?
[ "$RBRC" -eq 0 ] || die "Case9 — rollback_box should return 0 (got $RBRC)"
NOW="$(git -C "$TREPO" rev-parse HEAD)"
[ "$NOW" = "$C1" ] || die "Case9 — rollback did not restore prior SHA (HEAD=$NOW expected=$C1)"
ok "Case9 (AC5) — rollback hard-resets the box to the prior SHA (verified on a real repo)"

# ── Case 10 (AC6): gotcha #81 — no bare `cmd; EXIT_CODE=$?` (or ec=$?) ──
# Exclude full-line comments (the header documents the anti-pattern itself).
BARE81="$(grep -nE ';[[:space:]]*(EXIT_CODE|ec)=\$\?' "$SCRIPT" | grep -vE '^[0-9]+:[[:space:]]*#' || true)"
if [ -n "$BARE81" ]; then
  echo "$BARE81"
  die "Case10 — bare 'cmd; VAR=\$?' capture found (gotcha #81 — use '|| VAR=\$?')"
fi
grep -q 'set -euo pipefail' "$SCRIPT" || die "Case10 — script must run under set -euo pipefail"
ok "Case10 (AC6) — no bare exit-capture; set -euo pipefail present (gotcha #81 clean)"

echo "═══ stub-harness PASSED ($PASS checks) ═══"
