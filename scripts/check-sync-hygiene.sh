#!/usr/bin/env bash
# =============================================================================
# check-sync-hygiene.sh
#
# Sync-hygiene guard for leftover Syncthing artifacts in the engine source tree:
#   - *.sync-conflict-* files (Syncthing conflict copies)
#   - .syncthing.*.tmp files (in-progress / stalled transfer temp targets)
#
# SCOPE NOTE (issue #743): git is now the single deploy plane for dora, and
# **dora is off Syncthing entirely** — so the dora-side scan below is now
# essentially VACUOUS (dora can no longer produce sync-conflict / .tmp files).
# It is retained as a cheap, harmless defense-in-depth tripwire. The remaining
# real source of conflict copies is the **Mac↔jarvis** Syncthing link (the Mac
# still mirrors ~/live to jarvis for backup): a `*.sync-conflict-*` landing in
# the Mac working tree would be a stray file that must not ride into a commit.
# The AUTHORITATIVE deploy-integrity signal is now check-deploy-parity.sh's
# git-state check (dora `HEAD == origin/main`, clean tree) — git content-
# addressing makes a matching HEAD a stronger guarantee than any artifact scan.
#
# Filed against issue #428 (2026-05-31): dora carried four stale
# `*.sync-conflict-*` copies plus THREE persistent `.syncthing.*.tmp` files on
# the exact runtime files we deployed (executor.py, apex.py, ibkr_feed.py) back
# when dora received code via Syncthing — the failure mode #743 structurally
# eliminated by moving dora to git-pull-only.
#
# Companion to check-deploy-parity.sh (issue #290). Where parity-check answers
# "is dora's git state == origin/main?", this answers "is the tree CLEAN of
# half-finished Syncthing state?". Both run for a trustworthy deploy plane.
#
# READ-ONLY. Runs `find` over the engine source tree on dora (over ssh) and on
# Mac (local). Exits 0 when both trees are clean, 1 when any artifact is found,
# 2 on an operational error (missing repo, refusing to run on dora).
#
# Scope rationale (engine/src + scripts, NOT the whole repo):
#   - engine/src/  — the runtime that the live executor imports. A stale .tmp
#                    here is the issue-#428 failure shape exactly.
#   - scripts/     — cron/deploy entrypoints (refresh_bench.ts, the wrappers).
#                    A conflict copy here means a cron could pick up old logic.
#   We deliberately do NOT scan .claude/worktrees/ — those are ephemeral agent
#   worktrees (see root-cause note in issue #428 / docs/DEPLOYMENT_PARITY.md)
#   and are not part of the deploy surface. Scanning them would be perpetual
#   false-positive noise.
# =============================================================================

set -euo pipefail   # matches check-deploy-parity.sh convention. Gotcha #81
                    # (`set -e` drops captured non-zero exits) is neutralized at
                    # the captured ssh call site via `|| true`, NOT by dropping
                    # `-e` globally.

# ssh transport guards — same defense as check-deploy-parity.sh against the
# silent-hang class under launchctl/systemd timer cadence.
SSH_OPTS=(
  -o ConnectTimeout=10
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=2
  -o BatchMode=yes
)

# Post dora→ralph-live split (#808): scan the money-path box. DORA_* var names retained
# for parity with check-deploy-parity.sh (self-heal wrapper output stays byte-stable).
DORA_HOST="${DORA_HOST:-ralph-live}"
REPO_LOCAL="${HOME}/live/ralph-trades-v3"
REPO_DORA='~/live/ralph-trades-v3'   # literal $HOME on remote (single-quoted)

# Directories under the repo that constitute the deploy surface. Keep this in
# sync with check-deploy-parity.sh's coverage reasoning.
SCAN_DIRS=(
  "engine/src"
  "scripts"
)

# The two artifact name patterns. Kept as find-compatible globs.
#   *.sync-conflict-*   — Syncthing conflict copies
#   .syncthing.*.tmp    — in-progress / stalled transfer temp targets
# Expressed as a single `find ... \( -name A -o -name B \)` expression below.

# Refuse to run on a deploy box — this is a Mac-side check that ssh's to the box.
if [[ "$(uname -s 2>/dev/null)" != "Darwin" ]]; then
  echo "REFUSE_RUN_OFF_MAC: this script is Mac-side; it ssh's to the deploy box itself." >&2
  exit 2
fi

if [[ ! -d "$REPO_LOCAL" ]]; then
  echo "MISSING_LOCAL_REPO: $REPO_LOCAL does not exist" >&2
  exit 2
fi

EXIT_CODE=0
FINDING_LIST=()

# ── dora scan (over ssh) ────────────────────────────────────────────────────
# One ssh call. The remote `find` runs entirely in dora's shell. The find
# patterns are single-quoted so the LOCAL shell does not glob them; the remote
# find receives them verbatim. `2>/dev/null` swallows permission noise on
# unrelated subtrees. `|| true` neutralizes `set -e` if find exits non-zero
# (e.g. a scan dir is absent) so we always reach the parsing below.
DORA_SCAN_PATHS=""
for D in "${SCAN_DIRS[@]}"; do
  DORA_SCAN_PATHS="${DORA_SCAN_PATHS} $REPO_DORA/$D"
done

# Distinguish "ssh failed" (loud) from "clean" (empty + ssh ok). Probe
# reachability FIRST with a trivial command so an SSH outage is not silently
# read as "tree is clean".
SSH_PROBE="$(ssh "${SSH_OPTS[@]}" "$DORA_HOST" "echo dora_reachable" 2>/dev/null || true)"
if [[ "$SSH_PROBE" != "dora_reachable" ]]; then
  echo "SSH_FAILED: could not reach $DORA_HOST — dora hygiene UNKNOWN, treating as failure." >&2
  FINDING_LIST+=("dora: SSH unreachable (hygiene unknown)")
  EXIT_CODE=1
else
  DORA_HITS="$(ssh "${SSH_OPTS[@]}" "$DORA_HOST" \
    "find${DORA_SCAN_PATHS} \( -name '*.sync-conflict-*' -o -name '.syncthing.*.tmp' \) 2>/dev/null" \
    2>/dev/null || true)"
  if [[ -n "$DORA_HITS" ]]; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      echo "DORA_ARTIFACT: $line"
      FINDING_LIST+=("dora: $line")
      EXIT_CODE=1
    done <<< "$DORA_HITS"
  fi
fi

# ── Mac scan (local) ────────────────────────────────────────────────────────
# Mac is source-of-truth, but Syncthing conflict copies can land on EITHER
# side. A conflict copy on Mac means the next sync could propagate it to dora.
LOCAL_SCAN_PATHS=()
for D in "${SCAN_DIRS[@]}"; do
  [[ -d "$REPO_LOCAL/$D" ]] && LOCAL_SCAN_PATHS+=("$REPO_LOCAL/$D")
done
if [[ ${#LOCAL_SCAN_PATHS[@]} -gt 0 ]]; then
  LOCAL_HITS="$(find "${LOCAL_SCAN_PATHS[@]}" \( -name '*.sync-conflict-*' -o -name '.syncthing.*.tmp' \) 2>/dev/null || true)"
  if [[ -n "$LOCAL_HITS" ]]; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      echo "MAC_ARTIFACT: $line"
      FINDING_LIST+=("mac: $line")
      EXIT_CODE=1
    done <<< "$LOCAL_HITS"
  fi
fi

echo "---"
if [[ $EXIT_CODE -eq 0 ]]; then
  echo "SYNC_HYGIENE_OK (no sync-conflict / .syncthing.*.tmp artifacts under: ${SCAN_DIRS[*]})"
else
  echo "SYNC_HYGIENE_FAILED (${#FINDING_LIST[@]} artifact(s) found)"
  for entry in "${FINDING_LIST[@]}"; do
    echo "  - $entry"
  done
  echo ""
  echo "Remediation (operator — verify canonical .py matches origin/main FIRST):"
  echo "  1. git hash-object <file>  vs  git rev-parse origin/main:<file>"
  echo "  2. If they match, the artifact is leftover cruft — delete it (git restore/clean)."
  echo "  3. Since #743 dora is OFF Syncthing — a dora-side hit is unexpected; investigate why"
  echo "     Syncthing ran on dora at all. A Mac-side hit comes from the Mac↔jarvis link:"
  echo "     check that the Mac 'live' folder is 'Up to Date', then remove the stray copy."
fi

exit "$EXIT_CODE"
