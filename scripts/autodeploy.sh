#!/usr/bin/env bash
# ssh command strings in this script intentionally expand local vars (REPO_LIVE,
# $unit, $script, $health) on the CLIENT side before sending to the box — the
# same ssh idiom the rest of the repo uses (check-deploy-parity.sh,
# post_market_audit_pipeline.sh). Silence the client-side-expansion note.
# shellcheck disable=SC2029
# =============================================================================
# autodeploy.sh — deterministic, idempotent per-service deploy+verify rails
#
# ONE deploy entrypoint for the autonomous FixIssue loop (issue #880). The
# orchestrator (dora-cc IssueChain deploy stage) calls this instead of
# hand-rolling ssh command chains. git is the SINGLE deploy plane (#743): code
# reaches the boxes via `git pull --ff-only`, never rsync/Syncthing.
#
#   Usage:  scripts/autodeploy.sh <merge_sha> [--allow-restart] [--dry-run]
#
# Runs on the Mac orchestrator (has `ssh ralph-live` / `ssh ralph-discovery`).
# Classifies the merge commit's changed paths → per-service rails:
#   dashboard/**                                   -> ralph-dashboard (ralph-live)
#   api/**                                         -> ralph-api       (ralph-live)
#   engine/src/live|crosstrade|tradovate/**        -> ralph-live svc  (money path)
#   engine/** (else)                               -> ralph-engine    (ralph-discovery)
#   scripts/**                                     -> code-sync (pull BOTH boxes, no restart)
#   docs/** | *.md only                            -> no-op (docs-only)
#
# Deploy discipline:
#   - pull --ff-only on the target box, assert HEAD == <merge_sha> (SHA-assert).
#   - ralph-api / ralph-dashboard: run the box deploy script (build + restart),
#     then verify (systemctl is-active + health curl + journal error scan).
#   - ralph-engine: pull + SHA-assert, then restart (new code loads promptly).
#     Discovery is on its own box post-dora-split, so an engine restart has zero
#     money-path impact — it briefly drops discovery workers (seconds) then
#     respawns; it does not touch the live executor. The old market-hours
#     restart-deferral was retired with the discovery pause (#1046 / #1050).
#   - ralph-live (money path): pull + SHA-assert. DEFAULT = hot-reload, NO
#     restart (executor hot-reloads strategy config from DB within 60s —
#     knowledge_executor_hot_reload_60s). Restart ONLY with --allow-restart AND
#     ALL of: outside NY regular trading hours (08:30-15:00 CT Mon-Fri), DB flat, CrossTrade
#     copier live-and-flat (NOT []-on-degraded, knowledge_652_copier_liveness_probe),
#     zero working orders. Otherwise exit 42 (queued) with the blocking reason.
#
# Exit codes:
#   0   deployed + verified (or docs-only / hot-reload-verified / already-at-SHA)
#   42  restart requested but gated by an unsafe window / non-flat account
#   1   a verify failed and the box was rolled back to its prior SHA
#
# Gotcha #81: `set -euo pipefail` is on; every captured exit uses the
# `EXIT_CODE=0; cmd || EXIT_CODE=$?` pattern — NEVER a bare `cmd; EXIT_CODE=$?`
# (the shell aborts at set -e before the capture line).
#
# Testable seams (all overridable so the stub-harness can drive the gate/rollback
# without touching a live box): box_git, probe_remote_head, probe_db_open_positions,
# probe_crosstrade_flat, probe_working_orders, run_service_deploy,
# restart_ralph_live, box_ssh, list_expected_timers, changed_unit_files,
# sleep_between, now_epoch, and the AUTODEPLOY_DB_CMD / AUTODEPLOY_CT_CMD /
# AUTODEPLOY_ORDERS_CMD / AUTODEPLOY_LOG env knobs.
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# ---- Configuration ---------------------------------------------------------
# Tilde is intentionally NOT expanded locally — it must reach the remote box
# unexpanded so $HOME resolves there (same as check-deploy-parity.sh's REPO_DORA).
# shellcheck disable=SC2088
REPO_LIVE='~/live/ralph-trades-v3'        # literal $HOME on the remote box
LIVE_HOST="${AUTODEPLOY_LIVE_HOST:-ralph-live}"
DISCOVERY_HOST="${AUTODEPLOY_DISCOVERY_HOST:-ralph-discovery}"

# Read-only DB probe command (word-split with `read -ra`, like post_market_audit_pipeline.sh).
# Default streams SQL over ssh to ralph-live psql. Override for tests.
AUTODEPLOY_DB_CMD="${AUTODEPLOY_DB_CMD:-ssh ${LIVE_HOST} PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -t -A}"

# Optional real CrossTrade / working-orders probe commands. When UNSET the
# corresponding flat-check FAILS CLOSED (blocks the restart → exit 42) — a
# money-path-safe default: we never trust an unverified "flat", per the
# fail-open warning in knowledge_652_copier_liveness_probe. Wire these to a
# real liveness+positions probe (expected stdout: FLAT / NOTFLAT for CT; an
# integer count for orders) to enable autonomous restarts.
AUTODEPLOY_CT_CMD="${AUTODEPLOY_CT_CMD:-}"
AUTODEPLOY_ORDERS_CMD="${AUTODEPLOY_ORDERS_CMD:-}"

AUTODEPLOY_LOG="${AUTODEPLOY_LOG:-$HOME/Library/Logs/ralph-autodeploy.log}"
AUTODEPLOY_VERIFY_ATTEMPTS="${AUTODEPLOY_VERIFY_ATTEMPTS:-15}"
AUTODEPLOY_VERIFY_INTERVAL="${AUTODEPLOY_VERIFY_INTERVAL:-3}"

SSH_OPTS=(-o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 -o BatchMode=yes)

# Runtime flags (parsed in main).
DRY_RUN=0
ALLOW_RESTART=0
MERGE_SHA=""
TOUCHED_HOSTS=""
TOUCHED_SERVICES=""
LIVE_BASELINE_SHA=""
DISCOVERY_BASELINE_SHA=""

# Global set by ralph_live_restart_safe when it blocks.
BLOCK_REASON=""

# ---- Logging ---------------------------------------------------------------
log() {
  local ts
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  local line="[$ts] $*"
  echo "$line"
  # Best-effort logfile; never let a bad log path abort the deploy.
  if [ -n "${AUTODEPLOY_LOG:-}" ]; then
    mkdir -p "$(dirname "$AUTODEPLOY_LOG")" 2>/dev/null || true
    echo "$line" >> "$AUTODEPLOY_LOG" 2>/dev/null || true
  fi
}

record_touched_host() {
  case " $TOUCHED_HOSTS " in *" $1 "*) ;; *) TOUCHED_HOSTS+=" $1" ;; esac
}

record_touched_service() {
  case " $TOUCHED_SERVICES " in *" $1 "*) ;; *) TOUCHED_SERVICES+=" $1" ;; esac
}

transaction_baseline_for_host() {
  case "$1" in
    "$LIVE_HOST") printf '%s\n' "$LIVE_BASELINE_SHA" ;;
    "$DISCOVERY_HOST") printf '%s\n' "$DISCOVERY_BASELINE_SHA" ;;
    *) return 1 ;;
  esac
}

# Capture each host's rollback target exactly once, before any service mutates
# either shared checkout. A later service must never redefine "prior" to the
# failed merge SHA pulled by an earlier service in the same transaction.
capture_transaction_baselines() {
  local services="$1" need_live=0 need_discovery=0 svc sha ec=0
  for svc in $services; do
    case "$svc" in
      ralph-dashboard|ralph-api|ralph-live) need_live=1 ;;
      ralph-engine) need_discovery=1 ;;
      code-sync|systemd-units) need_live=1; need_discovery=1 ;;
    esac
  done
  if [ "$need_live" -eq 1 ] && [ -z "$LIVE_BASELINE_SHA" ]; then
    sha=""; ec=0; sha="$(probe_remote_head "$LIVE_HOST")" || ec=$?
    if [ "$ec" -ne 0 ] || [ -z "$sha" ]; then
      log "✗ [$LIVE_HOST] cannot capture pre-transaction HEAD — aborting before mutation"
      return 1
    fi
    LIVE_BASELINE_SHA="$sha"
    log "= [$LIVE_HOST] transaction baseline HEAD=$LIVE_BASELINE_SHA"
  fi
  if [ "$need_discovery" -eq 1 ] && [ -z "$DISCOVERY_BASELINE_SHA" ]; then
    sha=""; ec=0; sha="$(probe_remote_head "$DISCOVERY_HOST")" || ec=$?
    if [ "$ec" -ne 0 ] || [ -z "$sha" ]; then
      log "✗ [$DISCOVERY_HOST] cannot capture pre-transaction HEAD — aborting before mutation"
      return 1
    fi
    DISCOVERY_BASELINE_SHA="$sha"
    log "= [$DISCOVERY_HOST] transaction baseline HEAD=$DISCOVERY_BASELINE_SHA"
  fi
}

probe_dashboard_artifact_sha() {
  local host="${1:-$LIVE_HOST}"
  box_ssh "$host" "cat $REPO_LIVE/dashboard/.next/ralph-artifact-sha"
}

probe_service_artifact_state() {
  local service="$1" host path
  case "$service" in
    ralph-dashboard) host="$LIVE_HOST"; path="$REPO_LIVE/dashboard/.next/ralph-artifact-sha" ;;
    ralph-api)       host="$LIVE_HOST"; path="/tmp/ralph-api-artifact-state" ;;
    ralph-engine)    host="$DISCOVERY_HOST"; path="/tmp/ralph-engine-artifact-state" ;;
    ralph-live)      host="$LIVE_HOST"; path="/tmp/ralph-live-artifact-state" ;;
    *) return 1 ;;
  esac
  box_ssh "$host" "cat $path"
}

record_service_artifact_state() {
  local service="$1" host="$2" scope="$3" activation="$4" expected_head="$5" head pid command artifact
  head="$(probe_remote_head "$host")" || return 1
  [ "$head" = "$expected_head" ] || {
    log "✗ [$service] checkout HEAD moved during activation: before=$expected_head after=$head"
    return 1
  }
  artifact="$expected_head"
  [ "$activation" != "hot-reload-no-restart" ] || artifact="unknown-not-restarted"
  case "$scope" in
    user)   command="systemctl --user show $service -p MainPID --value" ;;
    system) command="sudo -n /usr/bin/systemctl show $service -p MainPID --value" ;;
    *) return 1 ;;
  esac
  pid="$(box_ssh "$host" "$command")" || return 1
  box_ssh "$host" "printf 'artifact_sha=%s\\ncheckout_sha=%s\\nmain_pid=%s\\nactivation=%s\\n' '$artifact' '$head' '$pid' '$activation' > /tmp/$service-artifact-state"
}

# Version-stable recovery: after reset, the checked-out deploy script may be
# the exact broken revision we are fixing. Recovery therefore executes the safe
# systemd lifecycle from this orchestrator version, not from the reset tree.
recover_web_service_prior() {
  local service="$1" host="$LIVE_HOST" command
  case "$service" in
    ralph-dashboard)
      command="set -euo pipefail; repo=$REPO_LIVE; dash=\$repo/dashboard; systemctl --user stop ralph-dashboard.service; sha=\$(git -C \$repo rev-parse HEAD); cd \$dash; ~/.bun/bin/bun run build; [ \"\$(git -C \$repo rev-parse HEAD)\" = \"\$sha\" ]; printf '%s\\n' \"\$sha\" > .next/ralph-artifact-sha; systemctl --user start ralph-dashboard.service; sleep 3; systemctl --user is-active --quiet ralph-dashboard.service; code=\$(curl -sS -o /dev/null -w '%{http_code}' http://localhost:3000/deploy-health || true); [ \"\$code\" = 200 ] || [ \"\$code\" = 401 ]"
      ;;
    ralph-api)
      command="set -euo pipefail; repo=$REPO_LIVE; systemctl --user stop ralph-api.service; sha=\$(git -C \$repo rev-parse HEAD); systemctl --user start ralph-api.service; sleep 2; systemctl --user is-active --quiet ralph-api.service; curl -fsS http://localhost:4000/api/health >/dev/null; [ \"\$(git -C \$repo rev-parse HEAD)\" = \"\$sha\" ]; pid=\$(systemctl --user show ralph-api.service -p MainPID --value); printf 'artifact_sha=%s\\nmain_pid=%s\\n' \"\$sha\" \"\$pid\" > /tmp/ralph-api-artifact-state"
      ;;
    *) return 1 ;;
  esac
  box_ssh "$host" "$command"
}

probe_service_runtime_identity() {
  local service="$1" host command
  case "$service" in
    ralph-dashboard|ralph-api)
      host="$LIVE_HOST"
      command="systemctl --user show $service -p ActiveState,SubState,MainPID,ExecMainStartTimestamp --no-pager | tr '\\n' ';'"
      ;;
    ralph-engine)
      host="$DISCOVERY_HOST"
      command="systemctl --user show ralph-engine -p ActiveState,SubState,MainPID,ExecMainStartTimestamp --no-pager | tr '\\n' ';'"
      ;;
    ralph-live)
      host="$LIVE_HOST"
      command="sudo -n /usr/bin/systemctl show ralph-live -p ActiveState,SubState,MainPID,ExecMainStartTimestamp --no-pager | tr '\\n' ';'"
      ;;
    *) return 1 ;;
  esac
  box_ssh "$host" "$command"
}

# A failure report is based on fresh observations after rollback attempts. It
# never infers state from an earlier successful pull or claims rollback success
# merely because reset was requested.
report_failure_state() {
  local host service head ec state health artifact runtime source_head artifact_state
  log "FINAL STATE (authoritative observations after failure):"
  for host in $TOUCHED_HOSTS; do
    ec=0; head=""
    head="$(probe_remote_head "$host" 2>/dev/null)" || ec=$?
    if [ "$ec" -eq 0 ] && [ -n "$head" ]; then
      log "FINAL HEAD [$host]=$head"
    else
      log "FINAL HEAD [$host]=UNKNOWN (probe rc=$ec)"
    fi
  done
  for service in $TOUCHED_SERVICES; do
    state="unknown"; health="n/a"; artifact="unknown"; artifact_state="unknown"; runtime="unknown"; source_head="unknown"; ec=0
    case "$service" in
      ralph-dashboard)
        state="$(box_ssh "$LIVE_HOST" "systemctl --user is-active ralph-dashboard" 2>/dev/null)" || ec=$?
        if [ "$ec" -ne 0 ] && [ -z "$state" ]; then state="unknown(rc=$ec)"; fi
        if box_ssh "$LIVE_HOST" "curl -fsS localhost:3000/deploy-health" >/dev/null 2>&1; then health="healthy"; else health="unhealthy"; fi
        artifact="$(probe_dashboard_artifact_sha "$LIVE_HOST" 2>/dev/null)" || artifact="unknown"
        [ -n "$artifact" ] || artifact="unknown"
        ;;
      ralph-api)
        state="$(box_ssh "$LIVE_HOST" "systemctl --user is-active ralph-api" 2>/dev/null)" || ec=$?
        if [ "$ec" -ne 0 ] && [ -z "$state" ]; then state="unknown(rc=$ec)"; fi
        if box_ssh "$LIVE_HOST" "curl -fsS localhost:4000/api/health" >/dev/null 2>&1; then health="healthy"; else health="unhealthy"; fi
        ;;
      ralph-engine)
        state="$(box_ssh "$DISCOVERY_HOST" "systemctl --user is-active ralph-engine" 2>/dev/null)" || ec=$?
        if [ "$ec" -ne 0 ] && [ -z "$state" ]; then state="unknown(rc=$ec)"; fi
        ;;
      ralph-live)
        state="$(box_ssh "$LIVE_HOST" "sudo -n /usr/bin/systemctl is-active ralph-live" 2>/dev/null)" || ec=$?
        if [ "$ec" -ne 0 ] && [ -z "$state" ]; then state="unknown(rc=$ec)"; fi
        ;;
    esac
    runtime="$(probe_service_runtime_identity "$service" 2>/dev/null)" || runtime="unknown"
    [ -n "$runtime" ] || runtime="unknown"
    artifact_state="$(probe_service_artifact_state "$service" 2>/dev/null)" || artifact_state="unknown"
    [ -n "$artifact_state" ] || artifact_state="unknown"
    if [ "$service" != "ralph-dashboard" ]; then
      artifact="$(printf '%s\n' "$artifact_state" | sed -n 's/^artifact_sha=//p' | head -1)"
      [ -n "$artifact" ] || artifact="unknown"
    fi
    case "$service" in
      ralph-dashboard|ralph-api|ralph-live) source_head="$(probe_remote_head "$LIVE_HOST" 2>/dev/null || echo unknown)" ;;
      ralph-engine) source_head="$(probe_remote_head "$DISCOVERY_HOST" 2>/dev/null || echo unknown)" ;;
    esac
    log "FINAL SERVICE [$service] running=$state health=$health artifact_sha=$artifact source_head=$source_head artifact_state={$artifact_state} runtime={$runtime}"
  done
}

# ---- Portable time helpers (BSD date on macOS, GNU date on Linux) -----------
now_epoch() { date +%s; }

# fmt_epoch <epoch> <strftime-fmt> — format an arbitrary epoch in America/Chicago.
fmt_epoch() {
  local epoch="$1" fmt="$2"
  # GNU date first, then BSD date.
  TZ='America/Chicago' date -d "@$epoch" +"$fmt" 2>/dev/null \
    || TZ='America/Chicago' date -r "$epoch" +"$fmt" 2>/dev/null
}

# window_safe_at <epoch> — 0 if <epoch> is OUTSIDE New York regular trading
# hours, i.e. a safe time to restart the live service.
#
# Policy (2026-08-09): the ONLY period we refuse to restart in is the NY cash
# session — 09:30–16:00 ET, which is 08:30–15:00 CT. Everything else is safe,
# including the Globex overnight session and Sunday's reopen.
#
# This deliberately REPLACED a CME/Globex-shaped window (weekend, plus the
# 16:00–16:59 CT maintenance hour). That permitted restarts in only 53 of the
# 168 hours in a week and left merged work sitting undeployed for days — issue
# #1432 shipped its code to the box on a Sunday morning and still had not
# restarted by that evening. The Globex session is not what we care about; the
# NY session is.
#
# The window is the SECOND layer, never the only one. The caller independently
# requires a flat DB, a live-and-flat CrossTrade copier, and zero working
# orders, and every one of those FAILS CLOSED. So a restart during the Globex
# overnight session still cannot happen while anything is actually open — the
# window now expresses "don't touch it during the session we trade", and
# flatness expresses "don't touch it while we hold risk".
window_safe_at() {
  local epoch="$1" dow hour minute mins
  dow="$(fmt_epoch "$epoch" %u)"     # 1=Mon .. 7=Sun
  hour="$(fmt_epoch "$epoch" %H)"    # 00..23
  minute="$(fmt_epoch "$epoch" %M)"  # 00..59
  # Guard against an unparseable epoch → treat as UNSAFE (fail-closed).
  [[ "$dow" =~ ^[1-7]$ && "$hour" =~ ^[0-9]{2}$ && "$minute" =~ ^[0-9]{2}$ ]] || return 1
  # Saturday and Sunday carry no NY session at all.
  if [ "$dow" -ge 6 ]; then
    return 0
  fi
  mins=$(( 10#$hour * 60 + 10#$minute ))
  # NY RTH expressed in CT: 08:30 (510) inclusive → 15:00 (900) exclusive.
  if [ "$mins" -ge 510 ] && [ "$mins" -lt 900 ]; then
    return 1
  fi
  return 0
}

window_ok() { window_safe_at "$(now_epoch)"; }

# next_window_ts — ISO-8601 (CT) start of the next safe restart window. Steps
# forward in 30-min increments (up to 7 days) to the first hour that satisfies
# window_safe_at, rounded to the top of that hour.
next_window_ts() {
  local now step epoch
  now="$(now_epoch)"
  for step in $(seq 1 336); do
    epoch=$(( now + step * 1800 ))
    if window_safe_at "$epoch"; then
      # Round down to the hour boundary for a clean window-start hint.
      local mm; mm="$(fmt_epoch "$epoch" %M)"
      epoch=$(( epoch - (10#$mm) * 60 ))
      fmt_epoch "$epoch" '%Y-%m-%dT%H:00%z'
      return 0
    fi
  done
  echo "unknown"
}

# ---- Remote seams (overridable for tests) ----------------------------------
# box_git <host> <git args...> — run `git <args>` in the repo on <host> via ssh.
box_git() {
  local host="$1"; shift
  ssh "${SSH_OPTS[@]}" "$host" "cd $REPO_LIVE && git $*"
}

# box_ssh <host> <command> — general remote command seam for unit deployment.
box_ssh() {
  local host="$1" command="$2"
  ssh "${SSH_OPTS[@]}" "$host" "$command"
}

# list_expected_timers <live|discovery> — query the timer class registry
# without contacting either box. Kept behind a seam for the stub harness.
list_expected_timers() {
  local box="$1"
  bash "$(dirname "${BASH_SOURCE[0]}")/smoke-audit-timers.sh" "$box" --list-expected
}

# manifest_box_for <unit-basename> — print the manifest box that owns a unit.
# A timer row wins when present; timer-less services use their service row.
# AUTODEPLOY_UNITS_MANIFEST_FILE is a hermetic-test seam only.
manifest_box_for() {
  local name="$1" manifest
  manifest="${AUTODEPLOY_UNITS_MANIFEST_FILE:-$(dirname "${BASH_SOURCE[0]}")/systemd/UNITS_MANIFEST.tsv}"
  [ -f "$manifest" ] || return 1
  awk -F $'\t' -v timer="${name}.timer" -v service="${name}.service" '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    $1 == timer { timer_box = $2; next }
    $1 == service { service_box = $2 }
    END {
      if (timer_box != "") print timer_box
      else if (service_box != "") print service_box
    }
  ' "$manifest"
}

# sleep_between <seconds> — verify polling seam; tests redefine this to a no-op.
sleep_between() { sleep "$1"; }

# probe_remote_head <host> — print the box's current HEAD sha.
probe_remote_head() { box_git "$1" rev-parse HEAD; }

# probe_db_open_positions — print the count of open live_positions, or "ERR"
# (fail-closed → the gate blocks) if the query fails.
probe_db_open_positions() {
  local sql="SELECT count(*) FROM live_positions WHERE closed_at IS NULL;"
  local out ec=0 dbc
  read -ra dbc <<< "$AUTODEPLOY_DB_CMD"
  out="$(printf '%s\n' "$sql" | "${dbc[@]}" 2>/dev/null)" || ec=$?
  if [ "$ec" -ne 0 ]; then echo "ERR"; return 0; fi
  echo "$out" | tr -d '[:space:]'
}

# probe_crosstrade_flat — 0 if the CrossTrade copier is LIVE and flat, 1
# otherwise. FAILS CLOSED (returns 1) when AUTODEPLOY_CT_CMD is unset or does
# not print exactly "FLAT" — we never trust a []-on-degraded flat.
probe_crosstrade_flat() {
  if [ -z "$AUTODEPLOY_CT_CMD" ]; then
    return 1
  fi
  local out ec=0 ctc
  read -ra ctc <<< "$AUTODEPLOY_CT_CMD"
  out="$("${ctc[@]}" 2>/dev/null)" || ec=$?
  if [ "$ec" -ne 0 ]; then return 1; fi
  [ "$(echo "$out" | tr -d '[:space:]')" = "FLAT" ]
}

# probe_working_orders — print the count of working orders/brackets, or "ERR"
# (fail-closed) when AUTODEPLOY_ORDERS_CMD is unset or the probe fails.
probe_working_orders() {
  if [ -z "$AUTODEPLOY_ORDERS_CMD" ]; then
    echo "ERR"; return 0
  fi
  local out ec=0 oc
  read -ra oc <<< "$AUTODEPLOY_ORDERS_CMD"
  out="$("${oc[@]}" 2>/dev/null)" || ec=$?
  if [ "$ec" -ne 0 ]; then echo "ERR"; return 0; fi
  echo "$out" | tr -d '[:space:]'
}

# run_service_deploy <host> <deploy-script-relpath> — run a box deploy script
# (build + restart) over ssh. bun is not on the non-interactive PATH (gotcha
# #7/#54-57) so export it before invoking.
run_service_deploy() {
  local host="$1" script="$2"
  ssh "${SSH_OPTS[@]}" "$host" \
    "export PATH=\$HOME/.bun/bin:\$PATH && cd $REPO_LIVE && bash $script"
}

# restart_ralph_live — restart the system-level money-path executor. NOPASSWD
# is scoped to the EXACT argv `/usr/bin/systemctl restart ralph-live` (full
# path, NO .service suffix — gotcha #8/#25).
restart_ralph_live() {
  ssh "${SSH_OPTS[@]}" "$LIVE_HOST" "sudo -n /usr/bin/systemctl restart ralph-live"
}

# ---- Service classification ------------------------------------------------
# classify_paths — read a newline-delimited changed-path list on stdin, print
# the target service tokens (space-sep) / "docs-only" / "none". Pure (no git):
# unit-testable with a synthetic file list.
classify_paths() {
  local want_dashboard=0 want_api=0 want_webhook=0 want_live=0 want_engine=0 want_sync=0 want_units=0 non_doc=0 seen=0
  local f
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    seen=1
    case "$f" in
      docs/*|*.md) : ;;                        # documentation — no service
      # Test/spec files sync to both boxes but never restart a service. This
      # precedes owned service paths so a test below api/ or dashboard/ cannot
      # become a money-path restart; a real path in the same merge still wins.
      *.test.ts|*.test.tsx|*.spec.ts|*.spec.tsx|*/__tests__/*|test_*.py|*/test_*.py|*_test.py|*.test.sh)
                   want_sync=1;      non_doc=1 ;;
      dashboard/*) want_dashboard=1; non_doc=1 ;;
      api/*)       want_api=1;       non_doc=1 ;;
      services/nt-webhook/*)
                   want_webhook=1;   non_doc=1 ;;
      engine/src/live/*|engine/src/crosstrade/*|engine/src/tradovate/*)
                   want_live=1;      non_doc=1 ;;
      engine/*)    want_engine=1;    non_doc=1 ;;
      # scripts/** runs ON the boxes via systemd timers (firm-score, FT pipeline, post-market
      # audits) — a scripts-only merge previously classified "none" (zero pulls), stranding
      # timer code until the daily parity self-heal AND tripping the orchestrator's no-marker
      # money-path assert (the 2026-07-05 #907 false SHA-MISMATCH halt, issue #918).
      scripts/systemd/*.timer|scripts/systemd/*.service)
                   want_sync=1;      want_units=1; non_doc=1 ;;
      scripts/*)   want_sync=1;      non_doc=1 ;;
      *)           non_doc=1 ;;                 # other code — no owned service
    esac
  done

  if [ "$seen" -eq 0 ]; then echo "none"; return 0; fi
  if [ "$non_doc" -eq 0 ]; then echo "docs-only"; return 0; fi

  local out=""
  [ "$want_dashboard" -eq 1 ] && out+=" ralph-dashboard"
  [ "$want_api" -eq 1 ]       && out+=" ralph-api"
  [ "$want_webhook" -eq 1 ]   && out+=" ralph-nt-webhook"
  [ "$want_live" -eq 1 ]      && out+=" ralph-live"
  [ "$want_engine" -eq 1 ]    && out+=" ralph-engine"
  [ "$want_sync" -eq 1 ]      && out+=" code-sync"
  [ "$want_units" -eq 1 ]     && out+=" systemd-units"
  # Trim; if only non-owned code changed, there is nothing to deploy.
  out="$(echo "$out" | sed 's/^ *//;s/ *$//')"
  [ -z "$out" ] && out="none"
  echo "$out"
}

# classify_services <merge_sha> — the target service tokens for a commit,
# derived from its changed paths. Uses the FIRST-PARENT diff (`<sha>^1..<sha>`)
# so it is correct for BOTH squash-merge commits (single parent — the default
# gh flow) AND true 2-parent merge commits (whose `git diff-tree` combined diff
# is empty, which would silently classify "none" — Engineer HIGH). Falls back to
# diff-tree for a parentless root commit. Guarded so a diff failure under set -e
# yields an empty list (→ "none"), not an abort (Anvil LOW-1).
classify_services() {
  local sha="$1" files
  if git rev-parse --verify -q "${sha}^1" >/dev/null 2>&1; then
    files="$(git diff --name-only "${sha}^1" "$sha" 2>/dev/null)" || files=""
  else
    files="$(git diff-tree --no-commit-id --name-only -r "$sha" 2>/dev/null)" || files=""
  fi
  printf '%s\n' "$files" | classify_paths
}

# changed_unit_files <merge_sha> — list first-parent changed systemd timer and
# service files. A service change is included so its paired timer can be
# reinstalled/verified too; a timer is the only unit ever enabled.
changed_unit_files() {
  local sha="$1" files
  if git rev-parse --verify -q "${sha}^1" >/dev/null 2>&1; then
    files="$(git diff --name-only "${sha}^1" "$sha" 2>/dev/null)" || files=""
  else
    files="$(git diff-tree --no-commit-id --name-only -r "$sha" 2>/dev/null)" || files=""
  fi
  printf '%s\n' "$files" | grep -E '^scripts/systemd/.*\.(timer|service)$' || true
}

# ---- ralph-live restart safety gate ----------------------------------------
# ralph_live_restart_safe — 0 if it is safe to restart the money-path executor;
# 1 (with BLOCK_REASON set) otherwise. Three flat-checks + the session window;
# each independently blocks. FAILS CLOSED on any ambiguous / errored probe.
ralph_live_restart_safe() {
  BLOCK_REASON=""
  if ! window_ok; then
    BLOCK_REASON="outside_safe_window"
    return 1
  fi
  local dbpos
  dbpos="$(probe_db_open_positions)"
  if [ "$dbpos" != "0" ]; then
    BLOCK_REASON="db_open_positions=$dbpos"
    return 1
  fi
  if ! probe_crosstrade_flat; then
    BLOCK_REASON="crosstrade_not_flat_or_unverified"
    return 1
  fi
  local orders
  orders="$(probe_working_orders)"
  if [ "$orders" != "0" ]; then
    BLOCK_REASON="working_orders=$orders"
    return 1
  fi
  return 0
}

# ---- Per-service deploy ----------------------------------------------------
# pull_and_assert <host> — record prior SHA, pull --ff-only, assert HEAD ==
# MERGE_SHA. Echoes the prior SHA on stdout for the caller's rollback record.
# Returns 0 on match, 1 on any failure (caller rolls back).
pull_and_assert() {
  local host="$1" prior head
  record_touched_host "$host"
  local ec=0
  prior="$(probe_remote_head "$host")" || ec=$?
  if [ "$ec" -ne 0 ] || [ -z "$prior" ]; then
    log "✗ [$host] cannot read prior HEAD — aborting before any pull"
    return 1
  fi
  PRIOR_SHA="$(transaction_baseline_for_host "$host" 2>/dev/null || true)"
  [ -n "$PRIOR_SHA" ] || PRIOR_SHA="$prior"

  # Idempotency / already-ahead: if the box already CONTAINS the merge sha
  # (HEAD == merge_sha, OR HEAD has advanced past it via a later merge),
  # verify-only — no pull mutation. Containment, not equality: a box that is
  # legitimately ahead of merge_sha is correctly deployed, never rolled back.
  if box_git "$host" merge-base --is-ancestor "$MERGE_SHA" HEAD >/dev/null 2>&1; then
    log "= [$host] already contains $MERGE_SHA (HEAD=$prior) — verify-only (no pull)"
    return 0
  fi

  ec=0
  box_git "$host" fetch origin main -q || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [$host] git fetch failed"; return 1; fi
  ec=0
  box_git "$host" pull --ff-only origin main || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [$host] git pull --ff-only failed"; return 1; fi

  ec=0
  head="$(probe_remote_head "$host")" || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [$host] cannot read HEAD after pull"; return 1; fi
  # SHA-assert = CONTAINMENT: merge_sha must be an ancestor of (or equal to) the
  # post-pull HEAD. Strict equality would false-fail — and then ROLL BACK the
  # money-path box to OLDER code — whenever origin/main legitimately advanced
  # past merge_sha between merge and deploy (a routine sequential FixIssue merge
  # or the parity self-heal cron's own pull). Roll back only on a real failure:
  # merge_sha NOT reachable from HEAD (pull broke / box diverged / wrong sha).
  if ! box_git "$host" merge-base --is-ancestor "$MERGE_SHA" HEAD >/dev/null 2>&1; then
    log "✗ [$host] SHA-assert FAILED: HEAD=$head does NOT contain expected=$MERGE_SHA"
    return 1
  fi
  if [ "$head" = "$MERGE_SHA" ]; then
    log "✓ [$host] pulled + SHA-assert OK (HEAD=$MERGE_SHA)"
  else
    log "✓ [$host] pulled + SHA-assert OK (HEAD=$head contains $MERGE_SHA — origin advanced)"
  fi
  return 0
}

# rollback_box <host> <prior_sha> — hard-reset the box to its prior SHA (the
# rollback path ONLY; never history rewrite on origin). Emits CRITICAL.
rollback_box() {
  local host="$1" prior="$2"
  log "CRITICAL: rolling back $host to prior SHA $prior"
  local ec=0
  box_git "$host" reset --hard "$prior" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "CRITICAL: rollback reset FAILED on $host — manual intervention required"
    return 1
  fi
  log "✓ [$host] rolled back to $prior"
  return 0
}

# verify_web_service <host> <systemd-unit> <health-url|-> — bounded is-active +
# health polling, then journal error scan. Returns 0 healthy, 1 unhealthy. Both
# required checks must pass on the same attempt; retries absorb startup lag.
verify_web_service() {
  local host="$1" unit="$2" health="$3" ec=0 attempt active=0 healthy=0 ok=0
  local attempts="$AUTODEPLOY_VERIFY_ATTEMPTS" interval="$AUTODEPLOY_VERIFY_INTERVAL"
  if [[ ! "$attempts" =~ ^[1-9][0-9]*$ ]] || [[ ! "$interval" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    log "✗ [$host] invalid verify retry settings: attempts=$attempts interval=$interval"
    return 1
  fi
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    active=0
    healthy=0
    ec=0
    box_ssh "$host" "systemctl --user is-active $unit" >/dev/null 2>&1 || ec=$?
    if [ "$ec" -eq 0 ]; then active=1; fi
    if [ "$health" != "-" ]; then
      ec=0
      box_ssh "$host" "curl -fsS $health" >/dev/null 2>&1 || ec=$?
      if [ "$ec" -eq 0 ]; then healthy=1; fi
    fi
    if [ "$active" -eq 1 ] && { [ "$health" = "-" ] || [ "$healthy" -eq 1 ]; }; then
      ok=1
      break
    fi
    if [ "$attempt" -lt "$attempts" ]; then
      ec=0
      sleep_between "$interval" || ec=$?
      if [ "$ec" -ne 0 ]; then
        log "✗ [$host] verify retry sleep failed (rc=$ec)"
        return 1
      fi
    fi
  done
  if [ "$ok" -eq 0 ]; then
    log "✗ [$host] $unit failed active/health verification after $attempts attempts"
    return 1
  fi
  # Journal error scan (ERROR/Traceback in the last 60s fails). If the journal
  # ssh itself flakes we must NOT silently fall through to "healthy" (that would
  # be fail-OPEN) — surface a loud WARN and rely on the authoritative is-active
  # + health checks above, which already passed.
  ec=0
  local errs
  errs="$(box_ssh "$host" \
    "journalctl --user -u $unit --since -60s --no-pager 2>/dev/null | grep -cE 'ERROR|Traceback' || true")" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "⚠ [$host] $unit journal scan unavailable (ssh rc=$ec) — relying on is-active+health"
  elif [ -n "$errs" ] && [ "$errs" != "0" ]; then
    log "✗ [$host] $unit: $errs ERROR/Traceback line(s) in journal (last 60s)"
    return 1
  fi
  log "✓ [$host] $unit healthy"
  return 0
}

# timer_list_contains <timer-basename> <newline-delimited-name<TAB>class-list>
# — exact first-field membership, kept local because list_expected_timers is
# the external seam.
timer_list_contains() {
  local timer="$1" list="$2" listed class
  while IFS=$'\t' read -r listed class; do
    [ "$listed" = "$timer" ] && return 0
  done <<< "$list"
  return 1
}

# timer_class_for <timer-basename> <newline-delimited-name<TAB>class-list> —
# print the exact class for a first-field match, or an empty line when absent.
timer_class_for() {
  local timer="$1" list="$2" listed class
  while IFS=$'\t' read -r listed class; do
    if [ "$listed" = "$timer" ]; then
      printf '%s\n' "$class"
      return 0
    fi
  done <<< "$list"
  echo ""
}

# enable_mode_for_timer_class <SAFE|HEAVY|DENY> — print the install enable
# mode. HEAVY/DENY preserve their safe-window deferral; invalid classes fail.
enable_mode_for_timer_class() {
  local class="$1"
  case "$class" in
    SAFE) echo now ;;
    HEAVY|DENY)
      if window_ok; then echo now; else echo schedule; fi
      ;;
    *) return 1 ;;
  esac
}

# install_and_verify_systemd_unit <host> <name> <enable-mode> — install the
# repo copies only when changed, daemon-reload after an install, and optionally
# enable the classified timer. Modes: none (install only), now (enable --now +
# active assertion), or schedule (enable without --now). Never enable a service:
# enabling a timer schedules work; enabling a service could start a money-path
# executor.
install_and_verify_systemd_unit() {
  local host="$1" name="$2" enable_mode="$3" remote ec=0
  record_touched_host "$host"
  remote="repo=$REPO_LIVE; unit=$name; installed=0; unit_dir=\$HOME/.config/systemd/user; mkdir -p \"\$unit_dir\"; for suffix in timer service; do src=\"\$repo/scripts/systemd/\$unit.\$suffix\"; dst=\"\$unit_dir/\$unit.\$suffix\"; if [ -f \"\$src\" ]; then if [ ! -f \"\$dst\" ] || ! diff -q \"\$src\" \"\$dst\" >/dev/null 2>&1; then install -m 644 \"\$src\" \"\$dst\" || exit 1; installed=1; fi; fi; done; if [ \"\$installed\" -eq 1 ]; then systemctl --user daemon-reload || exit 1; fi; repo_timer=\"\$repo/scripts/systemd/\$unit.timer\"; repo_service=\"\$repo/scripts/systemd/\$unit.service\"; installed_timer=\"\$unit_dir/\$unit.timer\"; installed_service=\"\$unit_dir/\$unit.service\""
  case "$enable_mode" in
    none) ;;
    now)
      remote+="; [ -f \"\$repo_timer\" ] && [ -f \"\$installed_timer\" ] || exit 1; if [ \"\$unit\" = ralph-incident-observer ]; then if [ -f \"\$repo/engine/.env\" ]; then set -a; . \"\$repo/engine/.env\" || exit 1; set +a; fi; \"\$repo/engine/.venv/bin/python\" \"\$repo/scripts/incident_observer_preflight.py\" || exit 1; fi; systemctl --user enable --now \"\$unit.timer\" || exit 1; [ \"\$(systemctl --user is-enabled \"\$unit.timer\")\" = enabled ] || exit 1; [ \"\$(systemctl --user is-active \"\$unit.timer\")\" = active ] || exit 1"
      ;;
    schedule)
      remote+="; [ -f \"\$repo_timer\" ] && [ -f \"\$installed_timer\" ] || exit 1; systemctl --user enable \"\$unit.timer\" || exit 1; [ \"\$(systemctl --user is-enabled \"\$unit.timer\")\" = enabled ] || exit 1"
      ;;
    *)
      log "✗ [$host] $name invalid systemd enable mode: $enable_mode"
      return 1
      ;;
  esac
  remote+="; if [ -f \"\$repo_timer\" ]; then [ -f \"\$installed_timer\" ] || exit 1; repo_oncalendar=\"\$(grep -E '^[[:space:]]*OnCalendar=' \"\$repo_timer\" || true)\"; installed_oncalendar=\"\$(grep -E '^[[:space:]]*OnCalendar=' \"\$installed_timer\" || true)\"; if [ -n \"\$repo_oncalendar\" ]; then [ \"\$repo_oncalendar\" = \"\$installed_oncalendar\" ] || exit 1; fi; fi; if [ -f \"\$repo_service\" ]; then [ -f \"\$installed_service\" ] || exit 1; repo_execstart=\"\$(grep -E '^[[:space:]]*ExecStart=' \"\$repo_service\" || true)\"; installed_execstart=\"\$(grep -E '^[[:space:]]*ExecStart=' \"\$installed_service\" || true)\"; if [ -n \"\$repo_execstart\" ]; then [ \"\$repo_execstart\" = \"\$installed_execstart\" ] || exit 1; fi; fi"
  box_ssh "$host" "$remote" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "✗ [$host] $name systemd unit install/verify failed"
    return 1
  fi
  case "$enable_mode" in
    now)      log "✓ [$host] $name.timer installed, enabled, active, and matches repo" ;;
    schedule) log "✓ [$host] $name.timer installed, enabled (not started — deferred to next safe window), and matches repo" ;;
    none)     log "✓ [$host] $name unit file(s) installed and match repo (not enabled)" ;;
  esac
  return 0
}

# deploy_systemd_units — install changed user units after code-sync. Manifest
# boxes own placement and enablement; smoke-audit supplies only the per-box
# SAFE/HEAVY/DENY class. system:* rows are skipped entirely because their units
# are installed by hand with sudo at system scope. Unknown units install on both
# boxes but are intentionally not enabled, so an omitted manifest row remains a fail-closed deploy error.
deploy_systemd_units() {
  local units live_timers discovery_timers ec=0 unit file name processed="" class enable_mode nw units_failed=0 manifest_box live_listed discovery_listed has_timer
  units="$(changed_unit_files "$MERGE_SHA")" || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [systemd-units] cannot derive changed unit files"; return 1; fi
  [ -n "$units" ] || { log "= [systemd-units] no changed timer/service files"; return 0; }
  ec=0
  live_timers="$(list_expected_timers live)" || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [systemd-units] cannot list live timer ownership"; return 1; fi
  ec=0
  discovery_timers="$(list_expected_timers discovery)" || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [systemd-units] cannot list discovery timer ownership"; return 1; fi
  for unit in $units; do
    file="${unit##*/}"; name="${file%.*}"
    case " $processed " in *" $name "*) continue ;; esac
    processed+=" $name"

    manifest_box="$(manifest_box_for "$name")" || {
      log "✗ [systemd-units] cannot read scripts/systemd/UNITS_MANIFEST.tsv"
      return 1
    }
    live_listed=0; discovery_listed=0
    timer_list_contains "$name" "$live_timers" && live_listed=1
    timer_list_contains "$name" "$discovery_timers" && discovery_listed=1
    has_timer=0
    [ -f "$LOCAL_REPO_ROOT/scripts/systemd/$name.timer" ] && has_timer=1

    if [ -z "$manifest_box" ]; then
      log "✗ [systemd-units] $name not registered in scripts/systemd/UNITS_MANIFEST.tsv (no owning box) — installed but NOT enabled; add a manifest row + redeploy"
      install_and_verify_systemd_unit "$LIVE_HOST" "$name" none || return 1
      install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" none || return 1
      units_failed=1
      continue
    fi

    # A manifest-owned timer-less service is install-only on its owning user
    # manager. Smoke-audit classifies timers, so requiring SAFE/HEAVY/DENY for an
    # OnFailure= handler would make the deploy rail reject a valid service before
    # its sibling timer can activate. A service with a sibling timer is processed
    # under the timer's shared basename and still follows the timer path below.
    if [ "$has_timer" -eq 0 ] && [ "$file" = "$name.service" ]; then
      if [ "$live_listed" -eq 1 ] || [ "$discovery_listed" -eq 1 ]; then
        log "✗ [systemd-units] timer-less service ownership contradiction: $name is classified by smoke-audit"
        return 1
      fi
      case "$manifest_box" in
        live) install_and_verify_systemd_unit "$LIVE_HOST" "$name" none || return 1 ;;
        discovery) install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" none || return 1 ;;
        both)
          install_and_verify_systemd_unit "$LIVE_HOST" "$name" none || return 1
          install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" none || return 1
          ;;
        none)
          install_and_verify_systemd_unit "$LIVE_HOST" "$name" none || return 1
          install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" none || return 1
          ;;
        system:live|system:discovery)
          log "= [systemd-units] $name is manifest $manifest_box — SYSTEM-scope unit lives in /etc/systemd/system and is installed by hand with sudo; the user-unit rail skips it (#1421)"
          ;;
        *) log "✗ [systemd-units] $name has invalid manifest box: $manifest_box"; return 1 ;;
      esac
      continue
    fi

    # A dual smoke-audit registration is valid only for an explicitly dual-box
    # manifest row. `none` and system:* take their more specific classified-unit
    # contradiction below; every other disagreement remains fail-closed.
    if [ "$live_listed" -eq 1 ] && [ "$discovery_listed" -eq 1 ] && [ "$manifest_box" != both ] && [ "$manifest_box" != none ] && [ "$manifest_box" != system:live ] && [ "$manifest_box" != system:discovery ]; then
      log "✗ [systemd-units] timer ownership conflict: $name is listed on live and discovery (manifest box=$manifest_box)"
      return 1
    fi

    case "$manifest_box" in
      discovery)
        if [ "$discovery_listed" -ne 1 ]; then
          log "✗ [systemd-units] timer ownership mismatch: $name is manifest discovery but not listed by smoke-audit for discovery"
          return 1
        fi
        class="$(timer_class_for "$name" "$discovery_timers")"
        enable_mode="$(enable_mode_for_timer_class "$class")" || {
          log "✗ [systemd-units] timer $name has invalid ownership class: ${class:-missing}"
          return 1
        }
        install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" "$enable_mode" || return 1
        ;;
      live)
        if [ "$live_listed" -ne 1 ]; then
          log "✗ [systemd-units] timer ownership mismatch: $name is manifest live but not listed by smoke-audit for live"
          return 1
        fi
        class="$(timer_class_for "$name" "$live_timers")"
        enable_mode="$(enable_mode_for_timer_class "$class")" || {
          log "✗ [systemd-units] timer $name has invalid ownership class: ${class:-missing}"
          return 1
        }
        install_and_verify_systemd_unit "$LIVE_HOST" "$name" "$enable_mode" || return 1
        ;;
      both)
        if [ "$live_listed" -ne 1 ] || [ "$discovery_listed" -ne 1 ]; then
          log "✗ [systemd-units] timer ownership mismatch: $name is manifest both but not listed by smoke-audit for both live and discovery"
          return 1
        fi
        class="$(timer_class_for "$name" "$live_timers")"
        enable_mode="$(enable_mode_for_timer_class "$class")" || {
          log "✗ [systemd-units] timer $name has invalid ownership class: ${class:-missing}"
          return 1
        }
        install_and_verify_systemd_unit "$LIVE_HOST" "$name" "$enable_mode" || return 1
        # A `both` unit produces up to TWO deferrals — one per host — and the
        # per-host class may legitimately differ. Emit each QUEUED line NAMED
        # with its host and `continue` out of the loop body, so the shared
        # single-host block below never fires a second, unlabelled line for the
        # same unit (which is what a bare fall-through did).
        if [ "$enable_mode" = schedule ]; then
          DEPLOY_QUEUED=1
          nw="$(next_window_ts)"
          echo "QUEUED: systemd-unit $name enable --now deferred on $LIVE_HOST ($class, unsafe window) next_window=$nw"
          log "QUEUED: systemd-unit $name enable --now deferred on $LIVE_HOST ($class, unsafe window) next_window=$nw"
        fi
        class="$(timer_class_for "$name" "$discovery_timers")"
        enable_mode="$(enable_mode_for_timer_class "$class")" || {
          log "✗ [systemd-units] timer $name has invalid ownership class: ${class:-missing}"
          return 1
        }
        install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" "$enable_mode" || return 1
        if [ "$enable_mode" = schedule ]; then
          DEPLOY_QUEUED=1
          nw="$(next_window_ts)"
          echo "QUEUED: systemd-unit $name enable --now deferred on $DISCOVERY_HOST ($class, unsafe window) next_window=$nw"
          log "QUEUED: systemd-unit $name enable --now deferred on $DISCOVERY_HOST ($class, unsafe window) next_window=$nw"
        fi
        continue
        ;;
      none)
        if [ "$live_listed" -eq 1 ] || [ "$discovery_listed" -eq 1 ]; then
          log "✗ [systemd-units] timer ownership contradiction: $name is manifest none but classified by smoke-audit"
          return 1
        fi
        install_and_verify_systemd_unit "$LIVE_HOST" "$name" none || return 1
        install_and_verify_systemd_unit "$DISCOVERY_HOST" "$name" none || return 1
        continue
        ;;
      system:live|system:discovery)
        if [ "$live_listed" -eq 1 ] || [ "$discovery_listed" -eq 1 ]; then
          log "✗ [systemd-units] timer ownership contradiction: $name is manifest $manifest_box (SYSTEM-scope, installed by hand with sudo) but classified by smoke-audit"
          return 1
        fi
        log "= [systemd-units] $name is manifest $manifest_box — SYSTEM-scope unit lives in /etc/systemd/system and is installed by hand with sudo; the user-unit rail skips it (#1421)"
        continue
        ;;
      *)
        log "✗ [systemd-units] $name has invalid manifest box: $manifest_box"
        return 1
        ;;
    esac

    if [ "$enable_mode" = schedule ]; then
      DEPLOY_QUEUED=1
      nw="$(next_window_ts)"
      echo "QUEUED: systemd-unit $name enable --now deferred ($class, unsafe window) next_window=$nw"
      log "QUEUED: systemd-unit $name enable --now deferred ($class, unsafe window) next_window=$nw"
    fi
  done
  return "$units_failed"
}

# deploy_web_service <service> — ralph-api or ralph-dashboard on ralph-live.
deploy_web_service() {
  local service="$1" script unit health activation_sha
  case "$service" in
    ralph-api)       script="scripts/deploy-api.sh";       unit="ralph-api";       health="localhost:4000/api/health" ;;
    ralph-dashboard) script="scripts/deploy-dashboard.sh"; unit="ralph-dashboard"; health="localhost:3000/deploy-health" ;;
    *) log "✗ unknown web service: $service"; return 1 ;;
  esac
  record_touched_service "$service"

  PRIOR_SHA=""
  if ! pull_and_assert "$LIVE_HOST"; then
    [ -n "$PRIOR_SHA" ] && rollback_box "$LIVE_HOST" "$PRIOR_SHA"
    return 1
  fi
  activation_sha="$(probe_remote_head "$LIVE_HOST")" || return 1
  local ec=0
  run_service_deploy "$LIVE_HOST" "$script" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "✗ [$service] deploy script failed — rolling back + redeploying prior"
    local rb=0
    rollback_box "$LIVE_HOST" "$PRIOR_SHA" || rb=$?
    if [ "$rb" -ne 0 ]; then
      log "CRITICAL: [$service] rollback FAILED (rc=$rb) — refusing to redeploy while HEAD is untrusted; manual intervention required"
      return 1
    fi
    local rec=0
    recover_web_service_prior "$service" || rec=$?
    if [ "$rec" -ne 0 ]; then
      log "CRITICAL: [$service] prior-build redeploy FAILED (rc=$rec) during rollback — $service may be DOWN; manual intervention required"
    fi
    return 1
  fi
  if ! verify_web_service "$LIVE_HOST" "$unit" "$health"; then
    log "✗ [$service] verify failed — rolling back + redeploying prior"
    local rb=0
    rollback_box "$LIVE_HOST" "$PRIOR_SHA" || rb=$?
    if [ "$rb" -ne 0 ]; then
      log "CRITICAL: [$service] rollback FAILED (rc=$rb) — refusing to redeploy while HEAD is untrusted; manual intervention required"
      return 1
    fi
    local rec=0
    recover_web_service_prior "$service" || rec=$?
    if [ "$rec" -ne 0 ]; then
      log "CRITICAL: [$service] prior-build redeploy FAILED (rc=$rec) during rollback — $service may be serving a stale/broken build; manual intervention required"
    fi
    return 1
  fi
  if [ "$service" = "ralph-dashboard" ]; then
    local head artifact aec=0 hec=0
    head="$(probe_remote_head "$LIVE_HOST")" || hec=$?
    artifact="$(probe_dashboard_artifact_sha "$LIVE_HOST")" || aec=$?
    if [ "$hec" -ne 0 ] || [ "$aec" -ne 0 ] || [ -z "$artifact" ] || [ "$artifact" != "$head" ]; then
      log "✗ [$service] running artifact mismatch: artifact=${artifact:-UNKNOWN} checkout=${head:-UNKNOWN} — rolling back + redeploying prior"
      local rb=0
      rollback_box "$LIVE_HOST" "$PRIOR_SHA" || rb=$?
      if [ "$rb" -ne 0 ]; then
        log "CRITICAL: [$service] rollback FAILED (rc=$rb) — refusing to redeploy while HEAD is untrusted; manual intervention required"
        return 1
      fi
      local rec=0
      recover_web_service_prior "$service" || rec=$?
      if [ "$rec" -ne 0 ]; then
        log "CRITICAL: [$service] prior-build redeploy FAILED (rc=$rec) during rollback — $service may be serving a stale/broken build; manual intervention required"
      fi
      return 1
    fi
    log "✓ [$service] running artifact matches checkout HEAD=$head"
  fi
  if [ "$service" = "ralph-api" ]; then
    local api_state api_artifact api_pid current_pid
    api_state="$(probe_service_artifact_state ralph-api)" || api_state=""
    api_artifact="$(printf '%s\n' "$api_state" | sed -n 's/^artifact_sha=//p' | head -1)"
    api_pid="$(printf '%s\n' "$api_state" | sed -n 's/^main_pid=//p' | head -1)"
    current_pid="$(box_ssh "$LIVE_HOST" "systemctl --user show ralph-api -p MainPID --value")" || current_pid=""
    if [ "$api_artifact" != "$activation_sha" ] || [ -z "$api_pid" ] || [ "$api_pid" != "$current_pid" ]; then
      log "✗ [$service] process-bound artifact state mismatch: marker_sha=${api_artifact:-UNKNOWN} expected=$activation_sha marker_pid=${api_pid:-UNKNOWN} current_pid=${current_pid:-UNKNOWN}"
      return 1
    fi
  fi
  log "✓ [$service] deployed + verified"
  return 0
}

# deploy_nt_webhook — snapshot/fill ingestion on ralph-live. The stdlib server
# is a persistent process, so code-sync without restart leaves stale handlers.
deploy_nt_webhook() {
  local service="ralph-nt-webhook" activation_sha ec=0
  record_touched_service "$service"
  PRIOR_SHA=""
  if ! pull_and_assert "$LIVE_HOST"; then
    [ -n "$PRIOR_SHA" ] && rollback_box "$LIVE_HOST" "$PRIOR_SHA"
    return 1
  fi
  activation_sha="$(probe_remote_head "$LIVE_HOST")" || return 1
  box_ssh "$LIVE_HOST" "systemctl --user restart $service" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "✗ [$service] restart failed — rolling back"
    rollback_box "$LIVE_HOST" "$PRIOR_SHA"
    return 1
  fi
  if ! verify_web_service "$LIVE_HOST" "$service" "localhost:8900/health"; then
    log "✗ [$service] verification failed — rolling back + restarting prior"
    rollback_box "$LIVE_HOST" "$PRIOR_SHA" || return 1
    box_ssh "$LIVE_HOST" "systemctl --user restart $service" || return 1
    return 1
  fi
  record_service_artifact_state "$service" "$LIVE_HOST" user restart "$activation_sha" || {
    log "✗ [$service] could not record process-bound artifact state"
    return 1
  }
  log "✓ [$service] restarted + verified"
  return 0
}

# deploy_engine — discovery engine on ralph-discovery. Pull + SHA-assert, then
# restart ralph-engine so new code loads promptly. Safe anytime post-dora-split
# (discovery is on its own box — zero money-path impact; #1050). If
# RALPH_COORDINATOR_MARKET_PAUSE is ever re-armed, the reconciler still owns
# up/down state and re-corrects a restarted engine within ~15 min (#1046).
# Restart is NOT gated on the market window or --allow-restart (both were
# vestigial once discovery and live stopped sharing a box).
deploy_engine() {
  record_touched_service "ralph-engine"
  PRIOR_SHA=""
  if ! pull_and_assert "$DISCOVERY_HOST"; then
    [ -n "$PRIOR_SHA" ] && rollback_box "$DISCOVERY_HOST" "$PRIOR_SHA"
    return 1
  fi
  local ec=0 activation_sha
  activation_sha="$(probe_remote_head "$DISCOVERY_HOST")" || return 1
  ssh "${SSH_OPTS[@]}" "$DISCOVERY_HOST" "systemctl --user restart ralph-engine" || ec=$?
  if [ "$ec" -ne 0 ]; then log "✗ [ralph-engine] restart failed"; return 1; fi
  record_service_artifact_state "ralph-engine" "$DISCOVERY_HOST" user restart "$activation_sha" || {
    log "✗ [ralph-engine] could not record process-bound artifact state"
    return 1
  }
  log "✓ [ralph-engine] restarted (new code live)"
  return 0
}

# deploy_code_sync — scripts/tooling that runs on the boxes via systemd timers
# (firm-score, FT pipeline, post-market audits). Pull + SHA-assert BOTH boxes;
# NO service restart ever — timers load the new code on their next fire. The
# pull_and_assert host markers ("✓ [ralph-live] pulled + SHA-assert OK") are
# what the IssueChain orchestrator parses to know which boxes to verify (#918).
deploy_code_sync() {
  local host
  for host in "$LIVE_HOST" "$DISCOVERY_HOST"; do
    PRIOR_SHA=""
    if ! pull_and_assert "$host"; then
      # Roll back ONLY the failing host. Deliberately NO cross-rollback of an
      # already-pulled sibling: reverting the money-path box after a discovery
      # failure is a bigger mutation than the split it fixes — code-sync never
      # restarts anything, the split is scripts/timer code only, and the exit-1
      # is fail-closed (orchestrator halts + reports). (Forge #919 LOW-2)
      [ -n "$PRIOR_SHA" ] && rollback_box "$host" "$PRIOR_SHA"
      return 1
    fi
  done
  log "= [code-sync] scripts/tooling pulled on both boxes — no restart (timers load new code on next fire)"
  return 0
}

# deploy_live — money-path executor on ralph-live. Pull + SHA-assert. DEFAULT
# hot-reload (no restart). Restart only with --allow-restart AND the safety
# gate. Sets DEPLOY_QUEUED=1 (→ overall exit 42) when a restart is gated.
deploy_live() {
  record_touched_service "ralph-live"
  PRIOR_SHA=""
  if ! pull_and_assert "$LIVE_HOST"; then
    [ -n "$PRIOR_SHA" ] && rollback_box "$LIVE_HOST" "$PRIOR_SHA"
    return 1
  fi
  local activation_sha
  activation_sha="$(probe_remote_head "$LIVE_HOST")" || return 1
  if [ "$ALLOW_RESTART" -ne 1 ]; then
    record_service_artifact_state "ralph-live" "$LIVE_HOST" system hot-reload-no-restart "$activation_sha" || {
      log "✗ [ralph-live] could not record process-bound artifact state"
      return 1
    }
    log "= [ralph-live] hot-reload path — code deployed, NO restart (executor hot-reloads config within 60s)"
    return 0
  fi
  if ralph_live_restart_safe; then
    local ec=0
    restart_ralph_live || ec=$?
    if [ "$ec" -ne 0 ]; then
      log "✗ [ralph-live] restart failed — rolling back"
      rollback_box "$LIVE_HOST" "$PRIOR_SHA"; return 1
    fi
    if ! verify_ralph_live; then
      log "✗ [ralph-live] post-restart verify failed — rolling back"
      rollback_box "$LIVE_HOST" "$PRIOR_SHA"
      local rec=0
      restart_ralph_live || rec=$?
      if [ "$rec" -ne 0 ]; then
        log "CRITICAL: [ralph-live] prior-code restart FAILED (rc=$rec) during rollback — the money-path executor may be DOWN; manual intervention required NOW"
      fi
      return 1
    fi
    record_service_artifact_state "ralph-live" "$LIVE_HOST" system restart "$activation_sha" || {
      log "✗ [ralph-live] could not record process-bound artifact state"
      return 1
    }
    log "✓ [ralph-live] restarted + verified"
    return 0
  fi
  # Gated: code is on the box, restart queued.
  DEPLOY_QUEUED=1
  local nw; nw="$(next_window_ts)"
  echo "QUEUED: $BLOCK_REASON next_window=$nw"
  log "QUEUED: ralph-live restart gated ($BLOCK_REASON) next_window=$nw"
  return 0
}

# verify_ralph_live — system-level executor health after a restart.
verify_ralph_live() {
  local ec=0 state
  state="$(ssh "${SSH_OPTS[@]}" "$LIVE_HOST" \
    "sudo -n /usr/bin/systemctl show ralph-live -p ActiveState --value" 2>/dev/null)" || ec=$?
  if [ "$ec" -ne 0 ] || [ "$state" != "active" ]; then
    log "✗ [ralph-live] ActiveState=$state (expected active)"
    return 1
  fi
  log "✓ [ralph-live] ActiveState=active"
  return 0
}

# ---- Dry-run planning ------------------------------------------------------
print_plan() {
  local services="$1"
  log "DRY-RUN plan for merge $MERGE_SHA (allow_restart=$ALLOW_RESTART)"
  log "  classification: $services"
  local svc
  for svc in $services; do
    case "$svc" in
      ralph-dashboard|ralph-api)
        log "  [$svc] would: box_git $LIVE_HOST fetch+pull --ff-only; assert HEAD==$MERGE_SHA;"
        log "         run_service_deploy $LIVE_HOST scripts/deploy-${svc#ralph-}.sh; verify is-active+health+journal" ;;
      ralph-nt-webhook)
        log "  [ralph-nt-webhook] would: box_git $LIVE_HOST fetch+pull --ff-only; assert HEAD==$MERGE_SHA;"
        log "         restart user service; verify is-active + localhost:8900/health + journal" ;;
      ralph-engine)
        log "  [ralph-engine] would: box_git $DISCOVERY_HOST fetch+pull --ff-only; assert HEAD==$MERGE_SHA;"
        log "         restart ralph-engine (safe anytime post-dora-split; reconciler re-corrects if ever paused)" ;;
      code-sync)
        log "  [code-sync] would: box_git $LIVE_HOST + $DISCOVERY_HOST fetch+pull --ff-only; assert containment; NO restart (timers load on next fire)" ;;
      systemd-units)
        log "  [systemd-units] would: install changed user-unit files; daemon-reload if changed; route ownership from UNITS_MANIFEST.tsv and SAFE/HEAVY/DENY class from smoke-audit; skip system:* rows entirely; enable --now owned .timer only (never a .service, no --allow-restart gate)" ;;
      ralph-live)
        log "  [ralph-live] would: box_git $LIVE_HOST fetch+pull --ff-only; assert HEAD==$MERGE_SHA;"
        if [ "$ALLOW_RESTART" -eq 1 ]; then
          local win="CLOSED(unsafe)"
          window_ok && win="OPEN(safe)"
          log "         --allow-restart set: window is currently $win; would then check db-flat + crosstrade-flat + working-orders; restart iff all pass, else exit 42"
        else
          log "         hot-reload path — NO restart (config hot-reloads within 60s)"
        fi ;;
    esac
  done
  log "DRY-RUN complete — zero ssh, zero mutations."
}

# ---- Main ------------------------------------------------------------------
usage() {
  echo "Usage: $0 <merge_sha> [--allow-restart] [--dry-run]" >&2
  exit 2
}

deploy_services() {
  local services="$1" failed=0 svc
  capture_transaction_baselines "$services" || return 1
  for svc in $services; do
    case "$svc" in
      ralph-api|ralph-dashboard) deploy_web_service "$svc" || failed=1 ;;
      ralph-nt-webhook)          deploy_nt_webhook          || failed=1 ;;
      ralph-engine)              deploy_engine       || failed=1 ;;
      ralph-live)                deploy_live         || failed=1 ;;
      code-sync)                 deploy_code_sync    || failed=1 ;;
      systemd-units)             deploy_systemd_units || failed=1 ;;
    esac
    # Transactional fail-fast: once a service rolls back, no later service or
    # code-sync pull may reintroduce the failed merge SHA on that host.
    [ "$failed" -eq 0 ] || return 1
  done
  return 0
}

main() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      --allow-restart) ALLOW_RESTART=1 ;;
      --dry-run)       DRY_RUN=1 ;;
      -h|--help)       usage ;;
      -*)              echo "unknown flag: $arg" >&2; usage ;;
      *)
        if [ -z "$MERGE_SHA" ]; then MERGE_SHA="$arg"; else echo "unexpected arg: $arg" >&2; usage; fi ;;
    esac
  done
  [ -n "$MERGE_SHA" ] || usage

  # Resolve/validate the SHA against the local repo (must be a known commit).
  local ec=0 resolved
  resolved="$(git rev-parse --verify "${MERGE_SHA}^{commit}" 2>/dev/null)" || ec=$?
  if [ "$ec" -ne 0 ]; then
    log "✗ merge sha not found in local repo: $MERGE_SHA"
    exit 1
  fi
  MERGE_SHA="$resolved"

  local services
  services="$(classify_services "$MERGE_SHA")"

  if [ "$services" = "docs-only" ]; then
    log "docs-only change ($MERGE_SHA) — no service deploy needed."
    exit 0
  fi
  if [ "$services" = "none" ]; then
    log "no owned service changed by $MERGE_SHA — nothing to deploy."
    exit 0
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    print_plan "$services"
    exit 0
  fi

  log "deploying $MERGE_SHA → services: $services (allow_restart=$ALLOW_RESTART)"

  DEPLOY_QUEUED=0
  if ! deploy_services "$services"; then
    log "✗ deploy FAILED — halted after first failure; no later service/code-sync ran."
    report_failure_state
    exit 1
  fi
  if [ "${DEPLOY_QUEUED:-0}" -eq 1 ]; then
    log "deploy partial — code on box(es); a restart or timer-enable is queued for the next safe window (exit 42)."
    exit 42
  fi
  log "✓ deploy complete + verified."
  exit 0
}

# Guard so the stub-harness can `source` this file and drive individual
# functions without running main.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
