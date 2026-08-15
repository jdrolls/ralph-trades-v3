#!/usr/bin/env bash
# The functions/vars below are override SEAMS: redefined here and invoked
# INDIRECTLY by the sourced autodeploy.sh functions (shellcheck can't see the
# indirection), and `A && ok || die` is the intentional test assertion idiom.
# shellcheck disable=SC2329,SC2034,SC2015,SC2016
# scripts/__tests__/autodeploy_stub.test.sh
#
# #880 — mandatory stub-harness (FixIssue #52 ISC) for scripts/autodeploy.sh.
# Proves the deploy rails end-to-end with NO live box: classification, the
# ralph-live restart safety gate (each flat-check independently blocks),
# session-window awareness, the SHA-assert abort path, the exit-42 QUEUED line,
# rollback against a real bare repo, idempotency, and the gotcha #81 grep.
# #1375: a suite-wide PATH-level ssh/scp guard structurally enforces the
# no-live-box property. Runs on any host.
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

# The suite must never contact a real box; enforce its no-live-box claim rather
# than leaving it aspirational. Case 1 prepends its own ssh stub above this one.
LIVE_SSH_GUARD_BIN="$WORK/guardbin"
LIVE_SSH_LOG="$WORK/live-ssh.log"
mkdir -p "$LIVE_SSH_GUARD_BIN"
export LIVE_SSH_LOG
cat > "$LIVE_SSH_GUARD_BIN/ssh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$LIVE_SSH_LOG"
printf 'LIVE-SSH ESCAPE: ssh %s\n' "$*" >&2
exit 97
EOF
cat > "$LIVE_SSH_GUARD_BIN/scp" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$LIVE_SSH_LOG"
printf 'LIVE-SSH ESCAPE: scp %s\n' "$*" >&2
exit 97
EOF
chmod +x "$LIVE_SSH_GUARD_BIN/ssh" "$LIVE_SSH_GUARD_BIN/scp"
: > "$LIVE_SSH_LOG"
export PATH="$LIVE_SSH_GUARD_BIN:$PATH"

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

# Hermetic SHA: a real ANCESTOR commit that touches an OWNED service path, so
# classification is deterministically service-bearing regardless of the branch
# tip. Test/spec-only files are deliberately code-sync after #1018a, so select
# an executable service subtree rather than a broad directory that may end in a
# test fixture. `git log -n1 -- <paths>` from HEAD finds a runtime ancestor.
SVC_SHA="$(git -C "$REPO_ROOT" log --format=%H -n1 -- engine/src/live/ api/src/routes/ dashboard/src/app/)"
[ -n "$SVC_SHA" ] || die "Case1 — no service-bearing ancestor commit found"
OUT="$(cd "$REPO_ROOT" && PATH="$STUB:$PATH" bash "$SCRIPT" "$SVC_SHA" --dry-run 2>&1)"; RC=$?
[ "$RC" -eq 0 ] || die "Case1 — dry-run should exit 0 (got $RC)"
echo "$OUT" | grep -qE "classification: ralph" || die "Case1 — dry-run must classify a real service; got: $OUT"
echo "$OUT" | grep -q "DRY-RUN complete" || die "Case1 — dry-run must print completion line"
[ ! -s "$WORK/ssh.log" ] || die "Case1 — dry-run made ssh calls (must be ZERO): $(cat "$WORK/ssh.log")"
ok "Case1 (AC1) — dry-run on a service-bearing SHA prints classification+plan, ZERO ssh"

# From here on: source the script (main is guarded) and drive functions directly.
resource

# ── Case 2 (ISC-9): classification of synthetic path lists ──
[ "$(printf 'dashboard/src/app/page.tsx\n' | classify_paths)" = "ralph-dashboard" ] || die "Case2 — dashboard"
[ "$(printf 'api/src/routes/live.ts\n' | classify_paths)" = "ralph-api" ] || die "Case2 — api"
[ "$(printf 'services/nt-webhook/server.py\n' | classify_paths)" = "ralph-nt-webhook" ] || die "Case2 — nt webhook"
[ "$(printf 'engine/src/live/executor.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — engine live"
[ "$(printf 'engine/src/crosstrade/client.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — crosstrade→live"
[ "$(printf 'engine/src/tradovate/client.py\n' | classify_paths)" = "ralph-live" ] || die "Case2 — tradovate→live"
[ "$(printf 'engine/src/main.py\n' | classify_paths)" = "ralph-engine" ] || die "Case2 — engine else"
[ "$(printf 'docs/GIT_WORKFLOW.md\nAGENTS.md\n' | classify_paths)" = "docs-only" ] || die "Case2 — docs-only"
[ "$(printf '' | classify_paths)" = "none" ] || die "Case2 — empty→none"
# #918: scripts/** = code-sync — timer/audit tooling runs ON the boxes; a scripts-only merge
# must pull both boxes, not classify "none" and strand timer code until the parity self-heal.
[ "$(printf 'scripts/firm_score_worker.py\n' | classify_paths)" = "code-sync" ] || die "Case2 — scripts→code-sync"
[ "$(printf 'scripts/__tests__/x.test.sh\n' | classify_paths)" = "code-sync" ] || die "Case2 — nested scripts→code-sync"
# Non-owned code (not scripts/, not a service path) still classifies "none" — the orchestrator's
# no-op contract depends on this branch staying reachable.
[ "$(printf '.github/workflows/ci.yml\n' | classify_paths)" = "none" ] || die "Case2 — non-owned→none"
MULTI="$(printf 'dashboard/x.tsx\napi/y.ts\nengine/src/live/z.py\nengine/src/main.py\n' | classify_paths)"
[ "$MULTI" = "ralph-dashboard ralph-api ralph-live ralph-engine" ] || die "Case2 — multi: got '$MULTI'"
MULTI_SYNC="$(printf 'engine/src/main.py\nscripts/audit.py\n' | classify_paths)"
[ "$MULTI_SYNC" = "ralph-engine code-sync" ] || die "Case2 — engine+scripts multi: got '$MULTI_SYNC'"
ok "Case2 (ISC-9) — path classification correct for every service class + docs-only + code-sync + multi"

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

# ── Case 4g (knowledge_652): a real CT probe returning []/empty (the degraded
#    fail-OPEN shape) must NOT be trusted as flat — only literal FLAT passes. ──
resource
MERGE_SHA="deadbeef"; window_ok() { return 0; }; probe_db_open_positions() { echo 0; }
AUTODEPLOY_ORDERS_CMD="echo 0"
AUTODEPLOY_CT_CMD="printf []"          # degraded copier returns [] (fail-open shape)
ralph_live_restart_safe && die "Case4g — CT '[]' (degraded) must block, not pass"
[ "$BLOCK_REASON" = "crosstrade_not_flat_or_unverified" ] || die "Case4g — wrong reason: $BLOCK_REASON"
AUTODEPLOY_CT_CMD="true"               # empty output, exit 0
ralph_live_restart_safe && die "Case4g — empty CT output must block"
AUTODEPLOY_CT_CMD="echo FLAT"          # genuine live-and-flat → the ONLY pass token
ralph_live_restart_safe || die "Case4g — real FLAT + 0 orders must PASS (reason=$BLOCK_REASON)"
ok "Case4g — CT '[]'/empty (degraded fail-open) blocks; only literal FLAT passes the copier gate"

# ── Case 5 (session-awareness): window_safe_at vs the NY cash session ──
# Policy changed 2026-08-09 from a CME/Globex-shaped window to "avoid NY RTH
# only" (08:30-15:00 CT Mon-Fri). Case5d below is the flip: Globex reopening on
# Sunday evening used to be unsafe and is now safe, because the Globex session
# is not what gates a restart — the NY session and the flat-checks are.
resource
ep() { TZ='America/Chicago' date -j -f '%Y-%m-%d %H:%M' "$1" +%s 2>/dev/null \
       || TZ='America/Chicago' date -d "$1" +%s 2>/dev/null; }
sat=$(ep '2026-07-04 12:00');       wed_noon=$(ep '2026-07-01 12:00')
wed_evening=$(ep '2026-07-01 16:30'); sun_open=$(ep '2026-07-05 18:00')
fri_wknd=$(ep '2026-07-03 17:00')
wed_pre=$(ep '2026-07-01 08:29');   wed_open=$(ep '2026-07-01 08:30')
wed_last=$(ep '2026-07-01 14:59');  wed_close=$(ep '2026-07-01 15:00')
wed_night=$(ep '2026-07-01 23:00')
[ -n "$sat" ] && [ -n "$wed_noon" ] || die "Case5 — epoch helper produced nothing (date parsing failed)"
window_safe_at "$sat"        && ok "Case5a — Sat noon CT = weekend safe" || die "Case5a — Sat must be safe"
window_safe_at "$wed_noon"   && die "Case5b — Wed noon CT must be UNSAFE" ; ok "Case5b — Wed noon CT = unsafe (NY session)"
window_safe_at "$wed_evening" && ok "Case5c — Wed 16:30 CT = after the NY close, safe" || die "Case5c — Wed 16:30 must be safe"
window_safe_at "$sun_open"   && ok "Case5d — Sun 18:00 CT = safe (Globex open, no NY session)" || die "Case5d — Sun 18:00 must now be SAFE"
window_safe_at "$fri_wknd"   && ok "Case5e — Fri 17:00 CT = weekend safe" || die "Case5e — Fri 17:00 must be safe"
# Exact RTH boundaries, in CT. 08:30 inclusive, 15:00 exclusive.
window_safe_at "$wed_pre"    && ok "Case5f — Wed 08:29 CT = one minute before the open, safe" || die "Case5f — 08:29 must be safe"
window_safe_at "$wed_open"   && die "Case5g — Wed 08:30 CT must be UNSAFE (open)" ; ok "Case5g — Wed 08:30 CT = unsafe at the open"
window_safe_at "$wed_last"   && die "Case5h — Wed 14:59 CT must be UNSAFE" ; ok "Case5h — Wed 14:59 CT = unsafe until the close"
window_safe_at "$wed_close"  && ok "Case5i — Wed 15:00 CT = safe at the close" || die "Case5i — 15:00 must be safe"
window_safe_at "$wed_night"  && ok "Case5j — Wed 23:00 CT = safe (Globex open, no NY session)" || die "Case5j — 23:00 must be safe"
# Fail-closed on an unparseable epoch.
window_safe_at "not-an-epoch" && die "Case5k — an unparseable epoch must be UNSAFE" ; ok "Case5k — unparseable epoch = unsafe (fail-closed)"

# ── Case 6 (AC4): exit-42 QUEUED line from deploy_live when the gate blocks ──
resource
ALLOW_RESTART=1
pull_and_assert() { PRIOR_SHA="priorsha"; return 0; }
probe_remote_head() { echo "case6head"; }
window_ok() { return 1; }
DEPLOY_QUEUED=0
# Redirect to a file (NOT $(...)) so the DEPLOY_QUEUED global is set in THIS shell,
# not a command-substitution subshell.
deploy_live > "$WORK/q.out" 2>/dev/null
[ "${DEPLOY_QUEUED:-0}" -eq 1 ] || die "Case6 — DEPLOY_QUEUED must be set when gated"
grep -qE '^QUEUED: outside_safe_window next_window=' "$WORK/q.out" \
  || die "Case6 — missing machine-readable QUEUED line; got: $(cat "$WORK/q.out")"
ok "Case6 (AC4) — gated restart emits 'QUEUED: <reason> next_window=<ts>' (exit-42 path)"

# The same exit-42 flag is also produced by deferred HEAVY/DENY timer enables,
# so the top-level message must describe both queue producers honestly.
grep -Fq 'deploy partial — code on box(es); a restart or timer-enable is queued for the next safe window (exit 42).' "$SCRIPT" \
  || die "Case6b — top-level exit-42 message must cover restart and timer-enable queues"
if grep -Fq 'deploy partial — code on box(es), a ralph-live restart is queued (exit 42).' "$SCRIPT"; then
  die "Case6b — stale ralph-live-only exit-42 message remains"
fi
ok "Case6b (Finding 4) — exit-42 message accurately covers restart or timer-enable queues"

# ── Case 7 (AC2): SHA-assert (containment) failure aborts before any service ──
# After pull, merge_sha is NOT reachable from HEAD (pull broke / wrong sha) →
# rollback, service NEVER deployed. box_git fails the merge-base containment
# probe but succeeds fetch/pull.
resource
MERGE_SHA="target999"
: > "$WORK/service.log"; : > "$WORK/rollback.log"
box_git() { case "$*" in *merge-base*) return 1;; esac; return 0; }   # containment FAILS; fetch/pull ok
probe_remote_head() { echo "priorsha"; }
run_service_deploy() { echo "DEPLOY_CALLED $*" >> "$WORK/service.log"; }
rollback_box() { echo "ROLLBACK $*" >> "$WORK/rollback.log"; }
verify_web_service() { return 0; }
record_service_artifact_state() { return 0; }
deploy_web_service "ralph-api"; DRC=$?
[ "$DRC" -ne 0 ] || die "Case7 — SHA-assert(containment) failure must return non-zero (got $DRC)"
[ ! -s "$WORK/service.log" ] || die "Case7 — service deploy ran despite SHA-assert failure: $(cat "$WORK/service.log")"
grep -q ROLLBACK "$WORK/rollback.log" || die "Case7 — rollback must fire on SHA-assert failure"
ok "Case7 (AC2) — SHA-assert(containment) failure → non-zero, rollback fired, service NEVER deployed"

# ── Case 7b (Anvil HIGH-2): origin advanced PAST merge_sha → HEAD still CONTAINS
#    it → deploy proceeds, box is NOT rolled back to older code. ──
resource
MERGE_SHA="target999"
: > "$WORK/service.log"; : > "$WORK/rollback.log"
_mb=0
# 1st merge-base (pre-pull idempotency) = not-yet-contained → proceed to pull;
# 2nd (post-pull) = contained (HEAD advanced past merge_sha) → assert passes.
box_git() { case "$*" in *merge-base*) _mb=$((_mb+1)); [ "$_mb" -ge 2 ] && return 0 || return 1;; esac; return 0; }
probe_remote_head() { echo "newerhead"; }                # HEAD is ahead of merge_sha
run_service_deploy() { echo "DEPLOY $*" >> "$WORK/service.log"; }
rollback_box() { echo "ROLLBACK $*" >> "$WORK/rollback.log"; }
verify_web_service() { return 0; }
probe_service_artifact_state() { printf 'artifact_sha=%s\nmain_pid=%s\n' "newerhead" "4242"; }
box_ssh() { echo "4242"; }
deploy_web_service "ralph-api"; DRC=$?
[ "$DRC" -eq 0 ] || die "Case7b — advanced-origin deploy must succeed (got $DRC)"
grep -q DEPLOY "$WORK/service.log" || die "Case7b — service must deploy when HEAD contains merge_sha"
[ ! -s "$WORK/rollback.log" ] || die "Case7b — must NOT roll back to older code when origin advanced past merge_sha"
ok "Case7b (Anvil HIGH-2) — origin advanced past merge_sha → containment passes, NO false rollback"

# ── Case 7c (#1375): process-bound artifact state must fail closed. ──
resource
MERGE_SHA="target999"
_mb=0
box_git() { case "$*" in *merge-base*) _mb=$((_mb+1)); [ "$_mb" -ge 2 ] && return 0 || return 1;; esac; return 0; }
probe_remote_head() { echo "newerhead"; }
run_service_deploy() { return 0; }
rollback_box() { return 0; }
verify_web_service() { return 0; }
probe_service_artifact_state() { printf 'artifact_sha=%s\nmain_pid=%s\n' "stalesha" "4242"; }
box_ssh() { echo "4242"; }
deploy_web_service "ralph-api"; DRC=$?
[ "$DRC" -ne 0 ] || die "Case7c — stale marker artifact_sha must fail the process-bound check closed"
ok "Case7c (#1375) — stale marker artifact_sha fails the process-bound check closed"

resource
MERGE_SHA="target999"
_mb=0
box_git() { case "$*" in *merge-base*) _mb=$((_mb+1)); [ "$_mb" -ge 2 ] && return 0 || return 1;; esac; return 0; }
probe_remote_head() { echo "newerhead"; }
run_service_deploy() { return 0; }
rollback_box() { return 0; }
verify_web_service() { return 0; }
probe_service_artifact_state() { printf 'artifact_sha=%s\nmain_pid=%s\n' "newerhead" "4242"; }
box_ssh() { echo "9999"; }
deploy_web_service "ralph-api"; DRC=$?
[ "$DRC" -ne 0 ] || die "Case7d — marker/current MainPID drift must fail the process-bound check closed"
ok "Case7d (#1375) — marker/current MainPID drift fails the process-bound check closed"

# ── Case 8 (ISC-10): idempotency — box already CONTAINS merge_sha → verify-only ──
resource
: > "$WORK/boxgit.log"
MERGE_SHA="samesha"
box_git() { echo "BOXGIT $*" >> "$WORK/boxgit.log"; return 0; }   # merge-base→0 (contained)
probe_remote_head() { echo "samesha"; }
PRIOR_SHA=""
pull_and_assert "ralph-live"; PRC=$?
[ "$PRC" -eq 0 ] || die "Case8 — already-contained pull_and_assert should return 0 (got $PRC)"
grep -qE 'BOXGIT (fetch|pull)' "$WORK/boxgit.log" && die "Case8 — no fetch/pull must run when already contained: $(cat "$WORK/boxgit.log")"
ok "Case8 (ISC-10) — already-contained SHA is verify-only (no fetch/pull mutation)"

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
BARE81="$(grep -nE ';[[:space:]]*(EXIT_CODE|ec|rec)=\$\?' "$SCRIPT" | grep -vE '^[0-9]+:[[:space:]]*#' || true)"
if [ -n "$BARE81" ]; then
  echo "$BARE81"
  die "Case10 — bare 'cmd; VAR=\$?' capture found (gotcha #81 — use '|| VAR=\$?')"
fi
grep -q 'set -euo pipefail' "$SCRIPT" || die "Case10 — script must run under set -euo pipefail"
ok "Case10 (AC6) — no bare exit-capture; set -euo pipefail present (gotcha #81 clean)"

# ── Case 11 (regression lock, Anvil re-verify LOW): classify_services on a REAL
#    2-parent `--no-ff` merge picks up the merged-in service (the Engineer-HIGH
#    fix — diff-tree's combined diff is empty for merges; first-parent diff is not). ──
resource
MREPO="$WORK/mergerepo"; mkdir -p "$MREPO"
git -C "$MREPO" init -q
DEFB="$(git -C "$MREPO" symbolic-ref --short HEAD)"
git -C "$MREPO" config user.email t@t; git -C "$MREPO" config user.name t
mkdir -p "$MREPO/engine/src/live"; echo a > "$MREPO/engine/src/live/x.py"
git -C "$MREPO" add .; git -C "$MREPO" commit -qm base
git -C "$MREPO" checkout -q -b feat
mkdir -p "$MREPO/api/src"; echo b > "$MREPO/api/src/r.ts"
git -C "$MREPO" add .; git -C "$MREPO" commit -qm feat-api
git -C "$MREPO" checkout -q "$DEFB"
echo c >> "$MREPO/engine/src/live/x.py"; git -C "$MREPO" add .; git -C "$MREPO" commit -qm base-advance
git -C "$MREPO" merge --no-ff -q -m "merge feat" feat
MSHA="$(git -C "$MREPO" rev-parse HEAD)"
[ "$(git -C "$MREPO" rev-list --parents -n1 "$MSHA" | wc -w | tr -d ' ')" -ge 3 ] || die "Case11 — setup: not a 2-parent merge"
[ "$(git -C "$MREPO" diff-tree --no-commit-id --name-only -r "$MSHA" | wc -l | tr -d ' ')" -eq 0 ] || die "Case11 — setup: expected empty diff-tree on the merge (the bug's precondition)"
CLS="$(cd "$MREPO" && classify_services "$MSHA")"
[ "$CLS" = "ralph-api" ] || die "Case11 — true-merge classify should be 'ralph-api' (merged-in service), got '$CLS'"
ok "Case11 — classify_services on a real --no-ff merge → correct service (diff-tree would give 'none')"

# ── Case 12 (#918): deploy_code_sync pulls BOTH boxes in order, never restarts,
#    fails closed when either pull fails. ──
resource
SYNC_HOSTS=""
pull_and_assert() { SYNC_HOSTS+=" $1"; PRIOR_SHA=""; return 0; }
RESTART_CALLED=0
restart_ralph_live() { RESTART_CALLED=1; return 0; }
rollback_box() { die "Case12 — rollback must not run on the happy path"; }
deploy_code_sync || die "Case12 — code-sync should succeed when both pulls pass"
[ "$SYNC_HOSTS" = " $LIVE_HOST $DISCOVERY_HOST" ] || die "Case12 — hosts pulled: got '$SYNC_HOSTS' (want both, live first)"
[ "$RESTART_CALLED" -eq 0 ] || die "Case12 — code-sync must NEVER restart a service"
ok "Case12a (#918) — code-sync pulls ralph-live + ralph-discovery, zero restarts"
pull_and_assert() { PRIOR_SHA=""; [ "$1" = "$DISCOVERY_HOST" ] && return 1; return 0; }
rollback_box() { :; }
deploy_code_sync && die "Case12b — a failed pull must fail the code-sync deploy (fail-closed)"
ok "Case12b (#918) — code-sync fails closed when either box pull fails"
# Rollback actually fires for the failing host when its pre-pull HEAD was probed
# (PRIOR_SHA set), and targets THAT host only (Forge #919 LOW-1).
ROLLED=""
pull_and_assert() { PRIOR_SHA="cafe1234"; [ "$1" = "$DISCOVERY_HOST" ] && return 1; return 0; }
rollback_box() { ROLLED+=" $1:$2"; }
deploy_code_sync && die "Case12c — failed pull with PRIOR_SHA set must still fail"
[ "$ROLLED" = " $DISCOVERY_HOST:cafe1234" ] || die "Case12c — rollback target: got '$ROLLED' (want failing host only, its own prior sha)"
ok "Case12c (#918) — code-sync rollback fires for the failing host only, with its own prior SHA"

# ── Case 13 (#1018a): tests/specs code-sync, while runtime files still own
# their service and therefore win when both appear in one merge. ──
resource
[ "$(printf 'api/src/lib/backtest-window.test.ts\n' | classify_paths)" = "code-sync" ] \
  || die "Case13 — api test must be code-sync, not ralph-api"
[ "$(printf 'dashboard/x.spec.tsx\n' | classify_paths)" = "code-sync" ] \
  || die "Case13 — dashboard spec must be code-sync, not ralph-dashboard"
[ "$(printf 'api/src/routes/live.ts\n' | classify_paths)" = "ralph-api" ] \
  || die "Case13 — real api runtime file must remain ralph-api"
[ "$(printf 'api/foo.test.ts\napi/src/routes/live.ts\n' | classify_paths)" = "ralph-api code-sync" ] \
  || die "Case13 — real api file must win in a mixed test/runtime merge"
[ "$(printf 'engine/src/core/backtest_engine.py\n' | classify_paths)" = "ralph-engine" ] \
  || die "Case13 — backtest_engine.py is runtime, not a test_ basename"
[ "$(printf 'engine/src/live/latest_fill.py\n' | classify_paths)" = "ralph-live" ] \
  || die "Case13 — latest_fill.py is live runtime, not a test_ basename"
[ "$(printf 'engine/tests/test_executor.py\n' | classify_paths)" = "code-sync" ] \
  || die "Case13 — test_executor.py basename prefix must code-sync"
[ "$(printf 'api/src/x_test.py\n' | classify_paths)" = "code-sync" ] \
  || die "Case13 — x_test.py suffix must code-sync"
[ "$(printf 'engine/src/main.py\ntest_something.py\n' | classify_paths)" = "ralph-engine code-sync" ] \
  || die "Case13 — root test_ file must code-sync beside the real engine service"
ok "Case13 (#1018a/Finding 2) — basename-anchored Python tests code-sync without stripping runtime service ownership"

# ── Case 14 (#1018b/Finding 1): is-active AND health must pass on the same
# attempt; the bounded window still absorbs is-active startup lag. ──
resource
AUTODEPLOY_VERIFY_ATTEMPTS=2; AUTODEPLOY_VERIFY_INTERVAL=0
WEB_ACTIVE_CALLS=0; WEB_HEALTH_CALLS=0; WEB_SLEEP_CALLS=0
sleep_between() { WEB_SLEEP_CALLS=$((WEB_SLEEP_CALLS+1)); }
box_ssh() {
  case "$2" in
    *"systemctl --user is-active ralph-api"*) WEB_ACTIVE_CALLS=$((WEB_ACTIVE_CALLS+1)); return 0 ;;
    *"curl -fsS"*) WEB_HEALTH_CALLS=$((WEB_HEALTH_CALLS+1)); return 1 ;;
    *) die "Case14a — unexpected box command: $2" ;;
  esac
}
if verify_web_service live ralph-api localhost:4000/api/health; then
  die "Case14a — active service with failing health must be unhealthy"
fi
[ "$WEB_ACTIVE_CALLS" -eq 2 ] && [ "$WEB_HEALTH_CALLS" -eq 2 ] && [ "$WEB_SLEEP_CALLS" -eq 1 ] \
  || die "Case14a — bounded AND retries got active=$WEB_ACTIVE_CALLS health=$WEB_HEALTH_CALLS sleep=$WEB_SLEEP_CALLS"
ok "Case14a (#1018b/Finding 1) — active + failing health through the window returns unhealthy"

resource
AUTODEPLOY_VERIFY_ATTEMPTS=3; AUTODEPLOY_VERIFY_INTERVAL=0
WEB_ACTIVE_CALLS=0; WEB_HEALTH_CALLS=0; WEB_SLEEP_CALLS=0
sleep_between() { WEB_SLEEP_CALLS=$((WEB_SLEEP_CALLS+1)); }
box_ssh() {
  case "$2" in
    *"systemctl --user is-active ralph-api"*) WEB_ACTIVE_CALLS=$((WEB_ACTIVE_CALLS+1)); [ "$WEB_ACTIVE_CALLS" -ge 3 ] ;;
    *"curl -fsS"*) WEB_HEALTH_CALLS=$((WEB_HEALTH_CALLS+1)); return 0 ;;
    *"journalctl"*) echo 0; return 0 ;;
    *) die "Case14b — unexpected box command: $2" ;;
  esac
}
verify_web_service live ralph-api localhost:4000/api/health \
  || die "Case14b — healthy endpoint plus eventual is-active must pass within window"
[ "$WEB_ACTIVE_CALLS" -eq 3 ] && [ "$WEB_HEALTH_CALLS" -eq 3 ] && [ "$WEB_SLEEP_CALLS" -eq 2 ] \
  || die "Case14b — retry window got active=$WEB_ACTIVE_CALLS health=$WEB_HEALTH_CALLS sleep=$WEB_SLEEP_CALLS"
ok "Case14b (#1018b/Finding 1) — is-active lag is absorbed when both checks pass on the final attempt"

resource
AUTODEPLOY_VERIFY_ATTEMPTS=2; AUTODEPLOY_VERIFY_INTERVAL=0
WEB_ACTIVE_CALLS=0
sleep_between() { :; }
box_ssh() {
  case "$2" in
    *"systemctl --user is-active ralph-api"*) WEB_ACTIVE_CALLS=$((WEB_ACTIVE_CALLS+1)); return 1 ;;
    *"curl -fsS"*) return 1 ;;
    *) die "Case14c — unexpected box command: $2" ;;
  esac
}
if verify_web_service live ralph-api localhost:4000/api/health; then
  die "Case14c — both failed checks must remain unhealthy"
fi
[ "$WEB_ACTIVE_CALLS" -eq 2 ] || die "Case14c — bounded attempts got $WEB_ACTIVE_CALLS (want 2)"
ok "Case14c (#1018b/Finding 1) — both checks failing through the window returns unhealthy"

resource
AUTODEPLOY_VERIFY_ATTEMPTS=2; AUTODEPLOY_VERIFY_INTERVAL=0
WEB_ACTIVE_CALLS=0; WEB_SLEEP_CALLS=0
sleep_between() { WEB_SLEEP_CALLS=$((WEB_SLEEP_CALLS+1)); }
box_ssh() {
  case "$2" in
    *"systemctl --user is-active ralph-engine"*) WEB_ACTIVE_CALLS=$((WEB_ACTIVE_CALLS+1)); [ "$WEB_ACTIVE_CALLS" -ge 2 ] ;;
    *"curl -fsS"*) die "Case14d — health '-' must not issue curl" ;;
    *"journalctl"*) echo 0; return 0 ;;
    *) die "Case14d — unexpected box command: $2" ;;
  esac
}
verify_web_service discovery ralph-engine - \
  || die "Case14d — healthless service must pass when is-active settles within the window"
[ "$WEB_ACTIVE_CALLS" -eq 2 ] && [ "$WEB_SLEEP_CALLS" -eq 1 ] \
  || die "Case14d — healthless retry got active=$WEB_ACTIVE_CALLS sleep=$WEB_SLEEP_CALLS"
ok "Case14d (Finding 1) — health '-' omits curl but still requires is-active within the retry window"

# ── Case 15 (#1421): manifest lookup prefers a timer row and supports a
# timer-less service row, with no access to the checked-out manifest required. ──
resource
MANIFEST_FIXTURE="$WORK/units-manifest.tsv"
printf '%s\n' \
  '# comment' \
  $'timer-wins.timer\tboth\ttimer row wins over service row' \
  $'timer-wins.service\tlive\tignored because timer row exists' \
  $'service-only.service\tnone\ttimer-less handler ships inert' \
  > "$MANIFEST_FIXTURE"
AUTODEPLOY_UNITS_MANIFEST_FILE="$MANIFEST_FIXTURE"
[ "$(manifest_box_for timer-wins)" = both ] \
  || die "Case15 — manifest lookup must prefer timer row"
[ "$(manifest_box_for service-only)" = none ] \
  || die "Case15 — manifest lookup must fall back to timer-less service row"
[ -z "$(manifest_box_for absent-unit)" ] \
  || die "Case15 — absent manifest row must return empty"
unset AUTODEPLOY_UNITS_MANIFEST_FILE
ok "Case15 (#1421) — manifest lookup prefers timer ownership and falls back to timer-less service"

# ── Case 15a (#1017): systemd classification/ownership and the unit rail. ──
resource
UNITS_CLASS="$(printf 'scripts/systemd/ralph-post-market-audit.timer\n' | classify_paths)"
[ "$UNITS_CLASS" = "code-sync systemd-units" ] \
  || die "Case15a — timer classification got '$UNITS_CLASS'"
LIVE_EXPECTED="$(bash "$REPO_ROOT/scripts/smoke-audit-timers.sh" live --list-expected)"; LRC=$?
[ "$LRC" -eq 0 ] || die "Case15a — live --list-expected failed ($LRC)"
printf '%s\n' "$LIVE_EXPECTED" | grep -Fxq $'ralph-post-market-audit\tSAFE' \
  || die "Case15a — live expected list misses ralph-post-market-audit"
printf '%s\n' "$LIVE_EXPECTED" | grep -Fxq $'ralph-daily-digest\tSAFE' \
  || die "Case15a — live expected list misses ralph-daily-digest"
printf '%s\n' "$LIVE_EXPECTED" | grep -Fxq $'ralph-dark-follower-liveness\tSAFE' \
  || die "Case15a — live expected list misses ralph-dark-follower-liveness"
printf '%s\n' "$LIVE_EXPECTED" | grep -Fxq $'ralph-daily-ibkr-backfill\tDENY' \
  || die "Case15a — live expected list misses DENY classification"
DISCOVERY_EXPECTED="$(bash "$REPO_ROOT/scripts/smoke-audit-timers.sh" discovery --list-expected)"; DRC=$?
[ "$DRC" -eq 0 ] || die "Case15a — discovery --list-expected failed ($DRC)"
if printf '%s\n' "$DISCOVERY_EXPECTED" | grep -Fq $'ralph-post-market-audit\t'; then
  die "Case15a — discovery must not own ralph-post-market-audit"
fi
if printf '%s\n' "$DISCOVERY_EXPECTED" | grep -Fq $'ralph-daily-digest\t'; then
  die "Case15a — discovery must not own ralph-daily-digest"
fi
if printf '%s\n' "$DISCOVERY_EXPECTED" | grep -Fq $'ralph-dark-follower-liveness\t'; then
  die "Case15a — discovery must not own ralph-dark-follower-liveness"
fi
printf '%s\n' "$DISCOVERY_EXPECTED" | grep -Fxq $'ralph-nightly-batch\tHEAVY' \
  || die "Case15a — discovery expected list misses HEAVY classification"
timer_list_contains ralph-post-market-audit $'ralph-post-market-audit\tSAFE' \
  || die "Case15a — first-field timer match must find the exact name"
timer_list_contains ralph-post $'ralph-post-market-audit\tSAFE' \
  && die "Case15a — first-field timer match must not accept a prefix"
ok "Case15a (#1017) — systemd timer classifies code-sync+units; pure ownership query selects live"

resource
MERGE_SHA="units-sha"
UNIT_CALLS=""
changed_unit_files() { printf '%s\n' scripts/systemd/unknown.timer; }
manifest_box_for() { echo ""; }
list_expected_timers() {
  case "$1" in
    live) : ;;
    discovery) : ;;
    *) die "Case15b — unexpected ownership box: $1" ;;
  esac
}
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
DRC=0; deploy_systemd_units > "$WORK/case15b.out" || DRC=$?
[ "$DRC" -eq 1 ] || die "Case15b — unregistered unit must fail the rail (got $DRC)"
printf '%b' "$UNIT_CALLS" | grep -Fq "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=unknown" \
  || die "Case15b — unknown unit not install-only on live"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|repo=~/live/ralph-trades-v3; unit=unknown" \
  || die "Case15b — unknown unit not install-only on discovery"
UNKNOWN_CALLS="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=unknown' || true)"
printf '%s\n' "$UNKNOWN_CALLS" | grep -Fq 'systemctl --user enable' \
  && die "Case15b — unknown unit must remain install-only (no enable command)"
grep -Fq '✗ [systemd-units] unknown not registered in scripts/systemd/UNITS_MANIFEST.tsv (no owning box) — installed but NOT enabled; add a manifest row + redeploy' "$WORK/case15b.out" \
  || die "Case15b — loud unregistered failure message missing: $(cat "$WORK/case15b.out")"
ok "Case15b (#1017/Finding 3) — unregistered timer installs on both boxes but fails loudly"

resource
MERGE_SHA="units-sha"
UNIT_CALLS=""
changed_unit_files() { printf '%s\n' scripts/systemd/unknown.timer scripts/systemd/ralph-post-market-audit.timer; }
manifest_box_for() {
  case "$1" in
    unknown) echo "" ;;
    ralph-post-market-audit) echo live ;;
    *) die "Case15c — unexpected manifest lookup: $1" ;;
  esac
}
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'ralph-post-market-audit\tSAFE' ;;
    discovery) : ;;
    *) die "Case15c — unexpected ownership box: $1" ;;
  esac
}
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
DRC=0; deploy_systemd_units > "$WORK/case15c.out" || DRC=$?
[ "$DRC" -eq 1 ] || die "Case15c — mixed registered/unregistered rail must report failure (got $DRC)"
printf '%b' "$UNIT_CALLS" | grep -Fq "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=ralph-post-market-audit" \
  || die "Case15c — registered timer after unknown sibling was not installed: $UNIT_CALLS"
REGISTERED_CALLS="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=ralph-post-market-audit' || true)"
printf '%s\n' "$REGISTERED_CALLS" | grep -Fq 'systemctl --user enable --now "$unit.timer"' \
  || die "Case15c — registered timer after unknown sibling was not enabled --now"
ok "Case15c (Finding 3) — unregistered timer does not abort the loop; registered sibling still installs+enables, overall rc=1"

# ── Case 15d (#1421): manifest both installs/enables on both hosts. ──
resource
MERGE_SHA="units-sha"; UNIT_CALLS=""
changed_unit_files() { printf '%s\n' scripts/systemd/dual-owner.timer; }
manifest_box_for() { [ "$1" = dual-owner ] || die "Case15d — unexpected manifest lookup: $1"; echo both; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'dual-owner\tSAFE' ;;
    discovery) printf '%s\n' $'dual-owner\tSAFE' ;;
    *) die "Case15d — unexpected class box: $1" ;;
  esac
}
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
DRC=0; deploy_systemd_units > "$WORK/case15d.out" || DRC=$?
[ "$DRC" -eq 0 ] || die "Case15d — manifest both must deploy (got $DRC): $(cat "$WORK/case15d.out")"
printf '%b' "$UNIT_CALLS" | grep -Fq "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=dual-owner" \
  || die "Case15d — both unit not installed on live"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|repo=~/live/ralph-trades-v3; unit=dual-owner" \
  || die "Case15d — both unit not installed on discovery"
DUAL_CALLS="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=dual-owner' || true)"
[ "$(printf '%s\n' "$DUAL_CALLS" | grep -Fc 'systemctl --user enable --now "$unit.timer"' || true)" -eq 2 ] \
  || die "Case15d — both unit must enable --now twice: $DUAL_CALLS"
ok "Case15d (#1421) — manifest both installs + enables on live and discovery without ownership conflict"

# ── Case 15e (#1421): manifest none ships inert without a false failure. ──
resource
MERGE_SHA="units-sha"; UNIT_CALLS=""
changed_unit_files() { printf '%s\n' scripts/systemd/deliberately-inert.timer; }
manifest_box_for() { [ "$1" = deliberately-inert ] || die "Case15e — unexpected manifest lookup: $1"; echo none; }
list_expected_timers() { :; }
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
DRC=0; deploy_systemd_units > "$WORK/case15e.out" || DRC=$?
[ "$DRC" -eq 0 ] || die "Case15e — manifest none must succeed (got $DRC): $(cat "$WORK/case15e.out")"
printf '%b' "$UNIT_CALLS" | grep -Fq "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=deliberately-inert" \
  || die "Case15e — inert unit not installed on live"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|repo=~/live/ralph-trades-v3; unit=deliberately-inert" \
  || die "Case15e — inert unit not installed on discovery"
INERT_CALLS="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=deliberately-inert' || true)"
printf '%s\n' "$INERT_CALLS" | grep -Fq 'systemctl --user enable' \
  && die "Case15e — manifest none must never enable a timer"
grep -Fq 'not registered' "$WORK/case15e.out" \
  && die "Case15e — manifest none must not claim unregistered: $(cat "$WORK/case15e.out")"
ok "Case15e (#1421) — manifest none installs on both boxes without enable or false unregistered failure"

# ── Case 15f (#1421): an inert manifest unit may not have a smoke class. ──
resource
MERGE_SHA="units-sha"
changed_unit_files() { printf '%s\n' scripts/systemd/inert-contradiction.timer; }
manifest_box_for() { [ "$1" = inert-contradiction ] || die "Case15f — unexpected manifest lookup: $1"; echo none; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'inert-contradiction\tSAFE' ;;
    discovery) : ;;
    *) die "Case15f — unexpected class box: $1" ;;
  esac
}
box_ssh() { die "Case15f — contradiction must fail before install"; }
DRC=0; deploy_systemd_units > "$WORK/case15f.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case15f — classified manifest none must fail"
grep -Fq 'timer ownership contradiction: inert-contradiction' "$WORK/case15f.out" \
  || die "Case15f — contradiction message missing: $(cat "$WORK/case15f.out")"
ok "Case15f (#1421) — classified manifest none fails loudly with named contradiction"

# ── Case 15j (#1421): system-scope units never enter the user-unit rail. ──
resource
MERGE_SHA="units-sha"
changed_unit_files() { printf '%s\n' scripts/systemd/system-live-only.service; }
manifest_box_for() { [ "$1" = system-live-only ] || die "Case15j — unexpected manifest lookup: $1"; echo system:live; }
list_expected_timers() { :; }
box_ssh() { die "Case15j — system-scope unit must never be installed by the rail"; }
DRC=0; deploy_systemd_units > "$WORK/case15j.out" || DRC=$?
[ "$DRC" -eq 0 ] || die "Case15j — system:live must succeed (got $DRC): $(cat "$WORK/case15j.out")"
grep -Fq 'SYSTEM-scope unit' "$WORK/case15j.out" || die "Case15j — system-scope skip message missing: $(cat "$WORK/case15j.out")"
grep -Fq 'system-live-only' "$WORK/case15j.out" || die "Case15j — skip message omitted unit: $(cat "$WORK/case15j.out")"
grep -Fq 'not registered' "$WORK/case15j.out" && die "Case15j — system:live must not claim unregistered"
ok "Case15j (#1421) — system:live skips the user-unit rail without install"

# ── Case 15k (#1421): classified system units fail before any user install. ──
resource
MERGE_SHA="units-sha"
changed_unit_files() { printf '%s\n' scripts/systemd/system-discovery-contradiction.timer; }
manifest_box_for() { [ "$1" = system-discovery-contradiction ] || die "Case15k — unexpected manifest lookup: $1"; echo system:discovery; }
list_expected_timers() {
  case "$1" in
    live) : ;;
    discovery) printf '%s\n' $'system-discovery-contradiction\tSAFE' ;;
    *) die "Case15k — unexpected class box: $1" ;;
  esac
}
box_ssh() { die "Case15k — system-scope contradiction must fail before install"; }
DRC=0; deploy_systemd_units > "$WORK/case15k.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case15k — classified system:discovery must fail"
grep -Fq 'timer ownership contradiction' "$WORK/case15k.out" || die "Case15k — contradiction message missing: $(cat "$WORK/case15k.out")"
grep -Fq 'system-discovery-contradiction' "$WORK/case15k.out" || die "Case15k — contradiction omitted unit: $(cat "$WORK/case15k.out")"
ok "Case15k (#1421) — classified system:discovery fails before user-unit install"

# ── Case 15g (#1421): manifest live routes only to the live host. ──
resource
MERGE_SHA="units-sha"; UNIT_CALLS=""
changed_unit_files() { printf '%s\n' scripts/systemd/live-only.timer; }
manifest_box_for() { [ "$1" = live-only ] || die "Case15g — unexpected manifest lookup: $1"; echo live; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'live-only\tSAFE' ;;
    discovery) : ;;
    *) die "Case15g — unexpected class box: $1" ;;
  esac
}
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
deploy_systemd_units || die "Case15g — manifest live must deploy"
printf '%b' "$UNIT_CALLS" | grep -Fq "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=live-only" \
  || die "Case15g — live unit not installed on live"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|repo=~/live/ralph-trades-v3; unit=live-only" \
  && die "Case15g — live unit must not install on discovery"
ok "Case15g (#1421) — manifest live installs only on live"

# A live-owned timer-less OnFailure handler installs without a smoke-audit timer
# class, while its sibling observer timer still follows SAFE enable --now. This
# is the exact #1584 three-file activation set, not a synthetic timer proxy.
resource
SAVED_REPO_ROOT="$REPO_ROOT"
unset REPO_ROOT
MERGE_SHA="units-sha"; UNIT_CALLS=""
changed_unit_files() {
  printf '%s\n' \
    scripts/systemd/ralph-incident-observer-onfailure@.service \
    scripts/systemd/ralph-incident-observer.service \
    scripts/systemd/ralph-incident-observer.timer
}
manifest_box_for() {
  case "$1" in
    ralph-incident-observer-onfailure@|ralph-incident-observer) echo live ;;
    *) die "Case15g2 — unexpected manifest lookup: $1" ;;
  esac
}
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'ralph-incident-observer\tSAFE' ;;
    discovery) : ;;
    *) die "Case15g2 — unexpected class box: $1" ;;
  esac
}
box_ssh() { UNIT_CALLS+="$1|$2\n"; return 0; }
deploy_systemd_units || die "Case15g2 — observer activation set must deploy"
HANDLER_CALL="$(printf '%b' "$UNIT_CALLS" | grep -F "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=ralph-incident-observer-onfailure@")"
OBSERVER_CALL="$(printf '%b' "$UNIT_CALLS" | grep -F "$LIVE_HOST|repo=~/live/ralph-trades-v3; unit=ralph-incident-observer")"
[ -n "$HANDLER_CALL" ] || die "Case15g2 — timer-less failure handler not installed on live"
printf '%s\n' "$HANDLER_CALL" | grep -Fq 'systemctl --user enable' \
  && die "Case15g2 — timer-less failure handler must never be enabled"
[ -n "$OBSERVER_CALL" ] || die "Case15g2 — observer timer/service not installed on live"
printf '%s\n' "$OBSERVER_CALL" | grep -Fq 'systemctl --user enable --now "$unit.timer"' \
  || die "Case15g2 — live SAFE observer timer must enable --now"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|" \
  && die "Case15g2 — observer activation set must not target discovery"
case "$OBSERVER_CALL" in
  *'incident_observer_preflight.py'*'systemctl --user enable --now "$unit.timer"'*) ;;
  *) die "Case15g2 — exact preflight must run before observer enable --now" ;;
esac
ok "Case15g2 (#1588) — timer-less handler installs only; exact preflight runs before live SAFE observer timer enables now"
REPO_ROOT="$SAVED_REPO_ROOT"

# A failed preflight is a hard activation stop: no enable call and no discovery
# call are allowed. The handler was installed first and remains install-only.
resource
MERGE_SHA="units-sha"; UNIT_CALLS=""
changed_unit_files() {
  printf '%s\n' scripts/systemd/ralph-incident-observer-onfailure@.service scripts/systemd/ralph-incident-observer.service scripts/systemd/ralph-incident-observer.timer
}
manifest_box_for() {
  case "$1" in
    ralph-incident-observer-onfailure@|ralph-incident-observer) echo live ;;
    *) die "Case15g2b — unexpected manifest lookup: $1" ;;
  esac
}
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'ralph-incident-observer\tSAFE' ;;
    discovery) : ;;
    *) die "Case15g2b — unexpected class box: $1" ;;
  esac
}
box_ssh() {
  UNIT_CALLS+="$1|$2\n"
  case "$2" in *incident_observer_preflight.py*) return 19 ;; esac
  return 0
}
DRC=0; deploy_systemd_units > "$WORK/case15g2b.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case15g2b — failed preflight must fail deployment"
FAILED_OBSERVER_CALL="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=ralph-incident-observer' | grep -v 'onfailure@' || true)"
[ -n "$FAILED_OBSERVER_CALL" ] || die "Case15g2b — observer preflight was not attempted"
printf '%s\n' "$FAILED_OBSERVER_CALL" | grep -Fq 'systemctl --user enable --now "\$unit.timer"' \
  && die "Case15g2b — failed preflight must make zero enable calls"
printf '%b' "$UNIT_CALLS" | grep -Fq "$DISCOVERY_HOST|" \
  && die "Case15g2b — failed preflight must make zero discovery calls"
HANDLER_FAILED_CALL="$(printf '%b' "$UNIT_CALLS" | grep -F 'unit=ralph-incident-observer-onfailure@' || true)"
printf '%s\n' "$HANDLER_FAILED_CALL" | grep -Fq 'systemctl --user enable' \
  && die "Case15g2b — handler must remain install-only when preflight fails"
ok "Case15g2b (#1588) — failed preflight aborts before enable with zero discovery calls"

# A dual-box unit obtains its class independently on each host; safe live work
# can start now while disruptive discovery work is only scheduled.
resource
MERGE_SHA="units-sha"; DEPLOY_QUEUED=0
changed_unit_files() { printf '%s\n' scripts/systemd/per-host-class.timer; }
manifest_box_for() { [ "$1" = per-host-class ] || die "Case15h — unexpected manifest lookup: $1"; echo both; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'per-host-class\tSAFE' ;;
    discovery) printf '%s\n' $'per-host-class\tHEAVY' ;;
    *) die "Case15h — unexpected class box: $1" ;;
  esac
}
window_ok() { return 1; }
box_ssh() {
  case "$1" in
    "$LIVE_HOST") printf '%s' "$2" > "$WORK/case15h.live.remote" ;;
    "$DISCOVERY_HOST") printf '%s' "$2" > "$WORK/case15h.discovery.remote" ;;
    *) die "Case15h — unexpected install host: $1" ;;
  esac
  return 0
}
deploy_systemd_units > "$WORK/case15h.out" || die "Case15h — per-host classes must deploy"
grep -Fq 'systemctl --user enable --now "$unit.timer"' "$WORK/case15h.live.remote" \
  || die "Case15h — live SAFE class must enable now"
grep -Fq 'systemctl --user enable "$unit.timer"' "$WORK/case15h.discovery.remote" \
  || die "Case15h — discovery HEAVY class must schedule"
grep -Fq 'systemctl --user enable --now' "$WORK/case15h.discovery.remote" \
  && die "Case15h — discovery HEAVY class must not enable now outside the safe window"
[ "$DEPLOY_QUEUED" -eq 1 ] || die "Case15h — deferred per-host HEAVY class must queue"
ok "Case15h (#1421) — manifest both uses independent per-host smoke classes and preserves HEAVY deferral"

# Invalid smoke classes remain hard failures for manifest-owned units.
resource
MERGE_SHA="units-sha"
changed_unit_files() { printf '%s\n' scripts/systemd/invalid-class.timer; }
manifest_box_for() { [ "$1" = invalid-class ] || die "Case15i — unexpected manifest lookup: $1"; echo live; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'invalid-class\tMYSTERY' ;;
    discovery) : ;;
    *) die "Case15i — unexpected class box: $1" ;;
  esac
}
box_ssh() { die "Case15i — invalid class must fail before install"; }
DRC=0; deploy_systemd_units > "$WORK/case15i.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case15i — invalid class must fail"
grep -Fq 'timer invalid-class has invalid ownership class: MYSTERY' "$WORK/case15i.out" \
  || die "Case15i — invalid class message missing: $(cat "$WORK/case15i.out")"
ok "Case15i (#1421) — invalid smoke class remains a hard failure before install"

# ── Case 16: HEAVY/DENY timer --now is gated by the market-safe window. ──
resource
MERGE_SHA="units-sha"; DEPLOY_QUEUED=0
changed_unit_files() { printf '%s\n' scripts/systemd/ralph-daily-ibkr-backfill.timer; }
manifest_box_for() { [ "$1" = ralph-daily-ibkr-backfill ] || die "Case16a — unexpected manifest lookup: $1"; echo live; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'ralph-daily-ibkr-backfill\tDENY' ;;
    discovery) : ;;
    *) die "Case16a — unexpected ownership box: $1" ;;
  esac
}
window_ok() { return 1; }
next_window_ts() { echo '2030-01-01T16:00-0600'; }
box_ssh() { printf '%s' "$2" > "$WORK/case16a.remote"; return 0; }
DRC=0; deploy_systemd_units > "$WORK/case16a.out" || DRC=$?
[ "$DRC" -eq 0 ] || die "Case16a — unsafe DENY deploy must queue successfully (got $DRC)"
[ "$DEPLOY_QUEUED" -eq 1 ] || die "Case16a — unsafe DENY deploy must set DEPLOY_QUEUED"
grep -Fxq 'QUEUED: systemd-unit ralph-daily-ibkr-backfill enable --now deferred (DENY, unsafe window) next_window=2030-01-01T16:00-0600' "$WORK/case16a.out" \
  || die "Case16a — exact QUEUED line missing: $(cat "$WORK/case16a.out")"
grep -Fq 'systemctl --user enable "$unit.timer"' "$WORK/case16a.remote" \
  || die "Case16a — schedule command must use bare enable"
grep -Fq 'systemctl --user enable --now' "$WORK/case16a.remote" \
  && die "Case16a — schedule command must never contain enable --now"
grep -Fq 'systemctl --user is-active' "$WORK/case16a.remote" \
  && die "Case16a — schedule command must not assert is-active"
ok "Case16a — unsafe DENY timer schedules without --now, queues successfully, and omits is-active"

resource
MERGE_SHA="units-sha"; DEPLOY_QUEUED=0
changed_unit_files() { printf '%s\n' scripts/systemd/ralph-nightly-batch.timer; }
manifest_box_for() { [ "$1" = ralph-nightly-batch ] || die "Case16b — unexpected manifest lookup: $1"; echo discovery; }
list_expected_timers() {
  case "$1" in
    live) : ;;
    discovery) printf '%s\n' $'ralph-nightly-batch\tHEAVY' ;;
    *) die "Case16b — unexpected ownership box: $1" ;;
  esac
}
window_ok() { return 0; }
box_ssh() { printf '%s' "$2" > "$WORK/case16b.remote"; return 0; }
deploy_systemd_units || die "Case16b — safe-window HEAVY deploy must succeed"
[ "$DEPLOY_QUEUED" -eq 0 ] || die "Case16b — safe-window HEAVY deploy must not queue"
grep -Fq 'systemctl --user enable --now "$unit.timer"' "$WORK/case16b.remote" \
  || die "Case16b — safe-window HEAVY timer must enable --now"
grep -Fq 'systemctl --user is-active "$unit.timer"' "$WORK/case16b.remote" \
  || die "Case16b — now mode must assert is-active"
ok "Case16b — safe-window HEAVY timer enables --now and asserts active without queueing"

resource
MERGE_SHA="units-sha"; DEPLOY_QUEUED=0
changed_unit_files() { printf '%s\n' scripts/systemd/ralph-post-market-audit.timer; }
manifest_box_for() { [ "$1" = ralph-post-market-audit ] || die "Case16c — unexpected manifest lookup: $1"; echo live; }
list_expected_timers() {
  case "$1" in
    live) printf '%s\n' $'ralph-post-market-audit\tSAFE' ;;
    discovery) : ;;
    *) die "Case16c — unexpected ownership box: $1" ;;
  esac
}
window_ok() { return 1; }
box_ssh() { printf '%s' "$2" > "$WORK/case16c.remote"; return 0; }
deploy_systemd_units || die "Case16c — unsafe-window SAFE deploy must succeed"
[ "$DEPLOY_QUEUED" -eq 0 ] || die "Case16c — SAFE deploy must not queue"
grep -Fq 'systemctl --user enable --now "$unit.timer"' "$WORK/case16c.remote" \
  || die "Case16c — SAFE timer must enable --now even outside safe window"
ok "Case16c — SAFE timer always enables --now, including outside the safe window"

# ── Case 17: literal remote command capture protects schedule-mode semantics. ──
resource
CAPTURE_MODE=now
box_ssh() { printf '%s' "$2" > "$WORK/capture-$CAPTURE_MODE.remote"; return 0; }
install_and_verify_systemd_unit capture-host capture-timer now || die "Case17 — now command capture failed"
CAPTURE_MODE=schedule
install_and_verify_systemd_unit capture-host capture-timer schedule || die "Case17 — schedule command capture failed"
grep -Fq 'systemctl --user enable --now "$unit.timer"' "$WORK/capture-now.remote" \
  || die "Case17 — captured now command misses enable --now"
grep -Fq 'systemctl --user enable "$unit.timer"' "$WORK/capture-schedule.remote" \
  || die "Case17 — captured schedule command misses bare enable"
grep -Fq 'systemctl --user enable --now' "$WORK/capture-schedule.remote" \
  && die "Case17 — captured schedule command contains --now"
grep -Fq 'systemctl --user is-active' "$WORK/capture-schedule.remote" \
  && die "Case17 — captured schedule command contains is-active assertion"
ok "Case17 — literal now/schedule remote captures prove enable and active assertions are mode-correct"

# ── Case 17b (Finding 5): execute the actual captured remote command against
# matching timer/service copies whose optional compared directives are absent.
# OnUnitActiveSec is a valid non-OnCalendar timer schedule.
resource
box_ssh() { printf '%s' "$2" > "$WORK/capture-no-oncalendar.remote"; return 0; }
install_and_verify_systemd_unit capture-host no-oncalendar none \
  || die "Case17b — no-OnCalendar command capture failed"
NO_CAL_HOME="$WORK/no-oncalendar-home"
mkdir -p "$NO_CAL_HOME/live/ralph-trades-v3/scripts/systemd" "$NO_CAL_HOME/.config/systemd/user"
printf '%s\n' '[Unit]' 'Description=No OnCalendar timer' '[Timer]' 'OnUnitActiveSec=5m' \
  > "$NO_CAL_HOME/live/ralph-trades-v3/scripts/systemd/no-oncalendar.timer"
cp "$NO_CAL_HOME/live/ralph-trades-v3/scripts/systemd/no-oncalendar.timer" \
  "$NO_CAL_HOME/.config/systemd/user/no-oncalendar.timer"
printf '%s\n' '[Unit]' 'Description=No ExecStart service' '[Service]' 'Type=oneshot' 'RemainAfterExit=yes' \
  > "$NO_CAL_HOME/live/ralph-trades-v3/scripts/systemd/no-oncalendar.service"
cp "$NO_CAL_HOME/live/ralph-trades-v3/scripts/systemd/no-oncalendar.service" \
  "$NO_CAL_HOME/.config/systemd/user/no-oncalendar.service"
NO_CAL_REMOTE="$(<"$WORK/capture-no-oncalendar.remote")"
NO_CAL_RC=0; HOME="$NO_CAL_HOME" bash -c "$NO_CAL_REMOTE" || NO_CAL_RC=$?
[ "$NO_CAL_RC" -eq 0 ] || die "Case17b — matching no-OnCalendar/no-ExecStart copies exited $NO_CAL_RC"
printf '%s\n' "$NO_CAL_REMOTE" | grep -Fq 'if [ -n "$repo_oncalendar" ]; then' \
  || die "Case17b — OnCalendar comparison is not presence-gated"
printf '%s\n' "$NO_CAL_REMOTE" | grep -Fq 'if [ -n "$repo_execstart" ]; then' \
  || die "Case17b — ExecStart comparison is not presence-gated"
ok "Case17b (Finding 5) — actual remote string exits 0 for matching OnUnitActiveSec timer with no OnCalendar"

# ── Case 18 (#1080): execute the real dashboard deploy script against command
# stubs and prove systemd exclusively owns stop → build → start → verify. ──
DASH_HOME="$WORK/dashboard-home"
DASH_BIN="$WORK/dashboard-bin"
mkdir -p "$DASH_HOME/live/ralph-trades-v3/dashboard" "$DASH_HOME/.bun/bin" "$DASH_BIN"
: > "$WORK/dashboard-deploy.log"
cat > "$DASH_HOME/.bun/bin/bun" <<EOF
#!/usr/bin/env bash
echo "bun \$*" >> "$WORK/dashboard-deploy.log"
mkdir -p .next
printf 'stub-build-id\n' > .next/BUILD_ID
EOF
cat > "$DASH_BIN/systemctl" <<EOF
#!/usr/bin/env bash
echo "systemctl \$*" >> "$WORK/dashboard-deploy.log"
case " \$* " in *" -p MainPID "*) echo 777 ;; esac
exit 0
EOF
cat > "$DASH_BIN/curl" <<EOF
#!/usr/bin/env bash
echo "curl \$*" >> "$WORK/dashboard-deploy.log"
exit 0
EOF
cat > "$DASH_BIN/sleep" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$DASH_BIN/git" <<EOF
#!/usr/bin/env bash
echo "git \$*" >> "$WORK/dashboard-deploy.log"
echo "artifact-sha"
EOF
chmod +x "$DASH_HOME/.bun/bin/bun" "$DASH_BIN/systemctl" "$DASH_BIN/curl" "$DASH_BIN/sleep" "$DASH_BIN/git"
HOME="$DASH_HOME" PATH="$DASH_BIN:$PATH" bash "$REPO_ROOT/scripts/deploy-dashboard.sh" >/dev/null \
  || die "Case18 — real dashboard deploy script failed against healthy stubs"
EXPECTED_DASH=$'systemctl --user stop ralph-dashboard.service\ngit -C '"$DASH_HOME"$'/live/ralph-trades-v3 rev-parse HEAD\nbun run build\ngit -C '"$DASH_HOME"$'/live/ralph-trades-v3 rev-parse HEAD\nsystemctl --user start ralph-dashboard.service\nsystemctl --user is-active --quiet ralph-dashboard.service\ncurl -fsS http://localhost:3000/deploy-health'
[ "$(cat "$WORK/dashboard-deploy.log")" = "$EXPECTED_DASH" ] \
  || die "Case18 — stop/build/start/verify order wrong: $(cat "$WORK/dashboard-deploy.log")"
if grep -Eq 'fuser.*3000|pkill.*next|nohup.*(next|bun run start)' \
  "$REPO_ROOT/deploy-dashboard.sh" "$REPO_ROOT/scripts/deploy-dashboard.sh" \
  "$REPO_ROOT/scripts/deploy.sh" "$REPO_ROOT/scripts/restart_all.sh" \
  "$REPO_ROOT/scripts/install-api-internal-secret.sh"; then
  die "Case18 — dashboard deploy scripts retain unmanaged process control"
fi
cmp -s "$REPO_ROOT/deploy-dashboard.sh" "$REPO_ROOT/scripts/deploy-dashboard.sh" \
  || die "Case18 — dashboard deploy script copies differ"
ok "Case18 (#1080) — real dashboard deploy is systemd-only stop → build → start → active + /deploy-health"

# The coupled dashboard→API transaction shares the same Restart=always box;
# API must also remain systemd-owned or it can race and invalidate rollback.
: > "$WORK/dashboard-deploy.log"; mkdir -p "$DASH_HOME/live/ralph-trades-v3/api"
HOME="$DASH_HOME" PATH="$DASH_BIN:$PATH" bash "$REPO_ROOT/scripts/deploy-api.sh" >/dev/null \
  || die "Case18b — real API deploy script failed against healthy stubs"
EXPECTED_API=$'systemctl --user stop ralph-api.service\ngit -C '"$DASH_HOME"$'/live/ralph-trades-v3 rev-parse HEAD\nsystemctl --user start ralph-api.service\nsystemctl --user is-active --quiet ralph-api.service\ncurl -fsS http://localhost:4000/api/health\ngit -C '"$DASH_HOME"$'/live/ralph-trades-v3 rev-parse HEAD\nsystemctl --user show ralph-api.service -p MainPID --value\ncurl -s http://localhost:4000/api/stats'
[ "$(cat "$WORK/dashboard-deploy.log")" = "$EXPECTED_API" ] \
  || die "Case18b — API systemd lifecycle/marker order wrong: $(cat "$WORK/dashboard-deploy.log")"
if grep -Eq 'fuser.*4000|pkill.*(bun|api)|nohup.*bun' \
  "$REPO_ROOT/deploy-api.sh" "$REPO_ROOT/scripts/deploy-api.sh" \
  "$REPO_ROOT/scripts/deploy.sh" "$REPO_ROOT/scripts/restart_all.sh" \
  "$REPO_ROOT/scripts/deploy_apex_integration.sh" \
  "$REPO_ROOT/scripts/install-api-internal-secret.sh"; then
  die "Case18b — API deploy scripts retain unmanaged process control"
fi
cmp -s "$REPO_ROOT/deploy-api.sh" "$REPO_ROOT/scripts/deploy-api.sh" \
  || die "Case18b — API deploy script copies differ"
ok "Case18b (#1080) — coupled API deploy is systemd-only and records a process-bound artifact marker"

# A checkout move between API start and marker write must fail without creating
# an authoritative-looking marker for the wrong SHA.
GIT_MOVE_COUNT="$WORK/api-git-move-count"; echo 0 > "$GIT_MOVE_COUNT"
cat > "$DASH_BIN/git" <<EOF
#!/usr/bin/env bash
n=\$(cat "$GIT_MOVE_COUNT"); n=\$((n+1)); echo "\$n" > "$GIT_MOVE_COUNT"
if [ "\$n" -eq 1 ]; then echo before-sha; else echo after-sha; fi
EOF
chmod +x "$DASH_BIN/git"; rm -f /tmp/ralph-api-artifact-state
API_MOVE_RC=0
HOME="$DASH_HOME" PATH="$DASH_BIN:$PATH" bash "$REPO_ROOT/scripts/deploy-api.sh" >/dev/null 2>&1 || API_MOVE_RC=$?
[ "$API_MOVE_RC" -ne 0 ] || die "Case18c — moving API checkout must fail activation"
[ ! -e /tmp/ralph-api-artifact-state ] || die "Case18c — moving checkout wrote a false API artifact marker"
ok "Case18c (#1080/reviewer HIGH) — API activation refuses a HEAD move before process-bound marker write"

# Secret rotation is also an executable deployment path. It must delegate both
# services and must never grow its own dashboard build/restart sequence again.
SECRET_INSTALL="$REPO_ROOT/scripts/install-api-internal-secret.sh"
grep -Fq 'bash ~/live/ralph-trades-v3/scripts/deploy-api.sh' "$SECRET_INSTALL" \
  || die "Case18d — secret rotation does not delegate API to canonical deploy"
grep -Fq 'bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh' "$SECRET_INSTALL" \
  || die "Case18d — secret rotation does not delegate dashboard to canonical deploy"
if grep -Eq 'bun run build|systemctl --user (restart|start) ralph-dashboard|pkill.*next|nohup.*start' "$SECRET_INSTALL"; then
  die "Case18d — secret rotation retains a direct dashboard build/process lifecycle"
fi
grep -Fq "IFS= read -r SECRET; export SECRET; exec bash -s" "$SECRET_INSTALL" \
  || die "Case18d — secret rotation does not transport the secret through stdin"
if grep -Eq 'ssh .*\$SECRET|sed -i\.bak|sed -i\.bak2' "$SECRET_INSTALL"; then
  die "Case18d — secret rotation exposes secret in argv or retains secret-bearing backups"
fi
ok "Case18d (#1080/blinded GAP-1) — secret rotation delegates API/dashboard and owns no direct build/restart lifecycle"

# ── Case 19 (#1080): a failed first service rolls back/redeploys its prior
# artifact, halts before API/code-sync, and reports freshly probed final state. ──
resource
MERGE_SHA="failed-sha"; TOUCHED_HOSTS=""; TOUCHED_SERVICES=""
DEPLOY_CALLS=0; RECOVERY_CALLS=0; LATER_CALLS=0; ROLLBACK_CALLS=0
pull_and_assert() { PRIOR_SHA="prior-sha"; record_touched_host "$1"; return 0; }
run_service_deploy() {
  DEPLOY_CALLS=$((DEPLOY_CALLS+1))
  return 1
}
recover_web_service_prior() { RECOVERY_CALLS=$((RECOVERY_CALLS+1)); return 0; }
rollback_box() { ROLLBACK_CALLS=$((ROLLBACK_CALLS+1)); return 0; }
deploy_code_sync() { LATER_CALLS=$((LATER_CALLS+1)); return 0; }
probe_remote_head() { echo "authoritative-prior-sha"; }
box_ssh() {
  case "$2" in
    *"systemctl --user is-active ralph-dashboard"*) echo active; return 0 ;;
    *"systemctl --user show ralph-dashboard"*) echo 'ActiveState=active;SubState=running;MainPID=123;ExecMainStartTimestamp=now;'; return 0 ;;
    *"cat "*"dashboard/.next/ralph-artifact-sha"*) echo authoritative-prior-sha; return 0 ;;
    *"curl -fsS localhost:3000/deploy-health"*) return 0 ;;
    *) return 1 ;;
  esac
}
DRC=0; deploy_services "ralph-dashboard ralph-api code-sync" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case19 — failed dashboard deploy must fail transaction"
[ "$DEPLOY_CALLS" -eq 1 ] || die "Case19 — expected one failed checked-out deploy (got $DEPLOY_CALLS calls)"
[ "$RECOVERY_CALLS" -eq 1 ] || die "Case19 — expected one version-stable prior recovery (got $RECOVERY_CALLS calls)"
[ "$ROLLBACK_CALLS" -eq 1 ] || die "Case19 — expected exactly one rollback (got $ROLLBACK_CALLS)"
[ "$LATER_CALLS" -eq 0 ] || die "Case19 — later code-sync ran after service failure"
report_failure_state > "$WORK/case19.out"
grep -Fq 'FINAL HEAD [ralph-live]=authoritative-prior-sha' "$WORK/case19.out" \
  || die "Case19 — authoritative final HEAD missing: $(cat "$WORK/case19.out")"
grep -Fq 'FINAL SERVICE [ralph-dashboard] running=active health=healthy artifact_sha=authoritative-prior-sha source_head=authoritative-prior-sha artifact_state={authoritative-prior-sha} runtime={ActiveState=active;SubState=running;MainPID=123;ExecMainStartTimestamp=now;}' "$WORK/case19.out" \
  || die "Case19 — final dashboard state missing: $(cat "$WORK/case19.out")"
grep -Fq 'localhost:3000/deploy-health' "$SCRIPT" \
  || die "Case19 — autodeploy dashboard health target is not /deploy-health"
ok "Case19 (#1080) — first failure rolls back, halts later pulls, and reports authoritative HEAD + service health"

# A failed reset leaves HEAD untrusted. Never call the deploy script again and
# accidentally rebuild/restart the failed SHA while describing it as prior.
resource
MERGE_SHA="failed-sha"; TOUCHED_HOSTS=""; TOUCHED_SERVICES=""
DEPLOY_CALLS=0
pull_and_assert() { PRIOR_SHA="prior-sha"; record_touched_host "$1"; return 0; }
probe_remote_head() { echo "failed-sha"; }
run_service_deploy() { DEPLOY_CALLS=$((DEPLOY_CALLS+1)); return 1; }
rollback_box() { return 9; }
DRC=0; deploy_web_service "ralph-dashboard" > "$WORK/case19b.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case19b — rollback failure must fail closed"
[ "$DEPLOY_CALLS" -eq 1 ] || die "Case19b — failed rollback must not redeploy untrusted HEAD"
grep -Fq 'rollback FAILED (rc=9) — refusing to redeploy while HEAD is untrusted' "$WORK/case19b.out" \
  || die "Case19b — loud fail-closed rollback message missing: $(cat "$WORK/case19b.out")"
ok "Case19b (#1080) — rollback failure refuses prior redeploy against an untrusted HEAD"

# Dashboard can succeed first and pull the shared live checkout forward before
# API fails. The API rollback target must remain the immutable transaction
# baseline, not the merge SHA now at HEAD; later services must still not run.
resource
TOUCHED_HOSTS=""; TOUCHED_SERVICES=""; LIVE_BASELINE_SHA=""; DISCOVERY_BASELINE_SHA=""
PROBE_COUNT_FILE="$WORK/case19c-probes"; echo 0 > "$PROBE_COUNT_FILE"
probe_remote_head() {
  local n; n="$(cat "$PROBE_COUNT_FILE")"; n=$((n+1)); echo "$n" > "$PROBE_COUNT_FILE"
  if [ "$n" -eq 1 ]; then echo prior-live-sha; else echo failed-merge-sha; fi
}
pull_and_assert() { record_touched_host "$1"; PRIOR_SHA="$(transaction_baseline_for_host "$1")"; return 0; }
probe_dashboard_artifact_sha() { echo failed-merge-sha; }
verify_web_service() { return 0; }
API_DEPLOY_CALLS=0
run_service_deploy() {
  case "$2" in
    *deploy-dashboard.sh) return 0 ;;
    *deploy-api.sh)
      API_DEPLOY_CALLS=$((API_DEPLOY_CALLS+1))
      [ "$API_DEPLOY_CALLS" -ge 2 ]
      ;;
  esac
}
recover_web_service_prior() { API_DEPLOY_CALLS=$((API_DEPLOY_CALLS+1)); return 0; }
ROLLBACK_TARGET=""; rollback_box() { ROLLBACK_TARGET="$1:$2"; return 0; }
DRC=0; deploy_services "ralph-dashboard ralph-api" > "$WORK/case19c.out" || DRC=$?
[ "$DRC" -ne 0 ] || die "Case19c — later API failure must fail transaction"
[ "$LIVE_BASELINE_SHA" = prior-live-sha ] || die "Case19c — immutable live baseline was not captured"
[ "$ROLLBACK_TARGET" = "$LIVE_HOST:prior-live-sha" ] \
  || die "Case19c — API rolled back to '$ROLLBACK_TARGET' instead of pre-transaction prior-live-sha"
[ "$API_DEPLOY_CALLS" -eq 2 ] || die "Case19c — expected failed API deploy + prior redeploy"
ok "Case19c (#1080/reviewer HIGH) — later API failure rolls shared checkout back to immutable pre-transaction HEAD"

# Recovery must remain safe after the checkout has been reset to a revision
# whose deploy-dashboard.sh is the known-broken pkill/nohup implementation.
# Execute the current orchestrator's captured recovery command against a real
# two-revision git fixture and command stubs.
resource
REC_HOME="$WORK/recovery-home"; REC_REPO="$REC_HOME/live/ralph-trades-v3"; REC_BIN="$WORK/recovery-bin"
mkdir -p "$REC_REPO/dashboard" "$REC_REPO/scripts" "$REC_HOME/.bun/bin" "$REC_BIN"
git -C "$REC_REPO" init -q
git -C "$REC_REPO" config user.email t@t; git -C "$REC_REPO" config user.name t
printf '%s\n' '#!/bin/bash' 'pkill -f next-server' 'nohup bun run start &' > "$REC_REPO/scripts/deploy-dashboard.sh"
printf '%s\n' old-dashboard > "$REC_REPO/dashboard/source.txt"
git -C "$REC_REPO" add .; git -C "$REC_REPO" commit -qm prior-broken
REC_PRIOR="$(git -C "$REC_REPO" rev-parse HEAD)"
printf '%s\n' new-dashboard > "$REC_REPO/dashboard/source.txt"
git -C "$REC_REPO" commit -qam failed-merge
git -C "$REC_REPO" reset --hard -q "$REC_PRIOR"
: > "$WORK/recovery.log"
cat > "$REC_HOME/.bun/bin/bun" <<EOF
#!/usr/bin/env bash
echo "bun \$*" >> "$WORK/recovery.log"
mkdir -p .next; printf 'legacy-build\n' > .next/BUILD_ID
EOF
cat > "$REC_BIN/systemctl" <<EOF
#!/usr/bin/env bash
echo "systemctl \$*" >> "$WORK/recovery.log"
exit 0
EOF
cat > "$REC_BIN/curl" <<'EOF'
#!/usr/bin/env bash
printf '401'
exit 0
EOF
cat > "$REC_BIN/sleep" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$REC_HOME/.bun/bin/bun" "$REC_BIN/systemctl" "$REC_BIN/curl" "$REC_BIN/sleep"
box_ssh() { HOME="$REC_HOME" PATH="$REC_BIN:$PATH" bash -c "$2"; }
recover_web_service_prior ralph-dashboard \
  || die "Case19d — version-stable dashboard recovery failed against prior revision"
[ "$(cat "$REC_REPO/dashboard/.next/ralph-artifact-sha")" = "$REC_PRIOR" ] \
  || die "Case19d — recovered build stamp does not match reset prior SHA"
grep -Fq 'systemctl --user stop ralph-dashboard.service' "$WORK/recovery.log" \
  || die "Case19d — safe recovery did not stop systemd unit"
grep -Fq 'systemctl --user start ralph-dashboard.service' "$WORK/recovery.log" \
  || die "Case19d — safe recovery did not start systemd unit"
grep -Fq 'pkill -f next-server' "$REC_REPO/scripts/deploy-dashboard.sh" \
  || die "Case19d — fixture no longer represents the broken prior script"
ok "Case19d (#1080/reviewer HIGH) — rollback uses current version-stable systemd recovery after resetting to broken prior script"

resource
probe_remote_head() { echo moved-after-activation; }
MARKER_WRITE=0
box_ssh() { case "$2" in *" > /tmp/ralph-engine-artifact-state"*) MARKER_WRITE=1;; esac; echo 321; return 0; }
if record_service_artifact_state ralph-engine "$DISCOVERY_HOST" user restart before-activation; then
  die "Case19e — helper accepted a checkout move across engine activation"
fi
[ "$MARKER_WRITE" -eq 0 ] || die "Case19e — helper wrote a false marker after checkout move"
ok "Case19e (#1080/reviewer HIGH) — engine/live activation marker helper rejects post-restart HEAD drift"

# The bypass is deliberately exact: only /deploy-health is public, while the
# existing /health operator UI and all other paths remain authenticated.
grep -Fq "request.nextUrl.pathname === '/deploy-health'" "$REPO_ROOT/dashboard/src/middleware.ts" \
  || die "Case20 — exact /deploy-health middleware bypass missing"
grep -Fq "service: 'ralph-dashboard'" "$REPO_ROOT/dashboard/src/app/deploy-health/route.ts" \
  || die "Case20 — dashboard-local health route missing"
grep -Fq 'cat $REPO_LIVE/dashboard/.next/ralph-artifact-sha' "$SCRIPT" \
  || die "Case20 — autodeploy does not read dashboard artifact identity directly over SSH"
ok "Case20 (#1080) — dashboard-local /deploy-health has an exact bypass; operator /health stays protected"

# ── Case 21 (#1375): the whole suite made ZERO real ssh/scp calls to a live box ──
if [ -s "$LIVE_SSH_LOG" ]; then
  die "Case21 — live ssh/scp escape(s): $(cat "$LIVE_SSH_LOG")"
fi
ok "Case21 (#1375) — suite made ZERO live-box ssh/scp calls (guard log empty)"

echo "═══ stub-harness PASSED ($PASS checks) ═══"
