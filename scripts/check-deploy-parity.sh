#!/usr/bin/env bash
# =============================================================================
# check-deploy-parity.sh
#
# Continuous-cadence parity check for the dora git deploy plane (issue #743).
# git is now the SINGLE deploy plane — dora pulls origin/main over SSH and
# Syncthing is no longer in the ralph code path. The AUTHORITATIVE signal here
# is the working-tree drift check below: dora `HEAD == origin/main` AND a clean
# tree. Because git is content-addressed, a matching HEAD on a clean tree is a
# stronger guarantee than the per-file content hashes — the hashes are retained
# as cheap defense-in-depth (they will simply also pass under git-pull deploy).
#
# Filed originally against issue #290 (2026-05-17), when dora received code via
# Syncthing and ran 3+ days of stale code because Mac `.stignore` silently
# excluded `/ralph-trades-v3/engine/` with nothing alerting — the failure mode
# #743 structurally eliminated. RalphUpgrade Phase 1a does a related check
# WEEKLY (~/.claude/skills/RalphUpgrade/Workflows/Audit.md:83); this is the
# CONTINUOUS Telegram-alerting variant, run from Mac launchctl every 30 min
# (plist in docs/DEPLOYMENT_PARITY.md).
#
# READ-ONLY. Computes SHA-256 of the same N files on Mac (local) and dora
# (over ssh) AND compares git state on both hosts. Exits 0 on full parity,
# 1 on any mismatch or missing file.
#
# Canonical file set rationale (5 files):
#   - engine/src/live/executor.py   — the file that was 37,415 bytes stale
#                                     for 3 days when issue #290 was filed.
#                                     The ONE file that absolutely must not
#                                     drift again.
#   - engine/src/main.py            — discovery-loop entrypoint (101KB).
#                                     Mirrors RalphUpgrade Phase 1a coverage.
#   - engine/src/coordinator.py     — worker-pool entrypoint. If main.py is
#                                     fresh but coordinator is stale, workers
#                                     run stale logic. Mirrors Phase 1a sibling
#                                     reasoning.
#   - scripts/refresh_bench.ts      — the F3 cron's entry; PR #275 had to fix
#                                     this on dora directly when sync broke.
#                                     Mirrors RalphUpgrade Phase 1a.
#   - services/nt-webhook/RalphFillsExporter.cs
#                                   — NinjaTrader-side webhook. Stale here
#                                     means the prop-farm balance snapshot
#                                     pipeline runs old code.
#
# Mac is source-of-truth. If you change this list, also update
# RalphUpgrade Phase 1a (~/.claude/skills/RalphUpgrade/Workflows/Audit.md)
# and re-run the parity check to confirm the file exists on both sides.
#
# Working-tree drift detector (issue #464) — now the AUTHORITATIVE check (#743):
# this script asserts GIT STATE on both hosts — the Mac primary and dora must
# each be 0 tracked-dirty AND have HEAD == origin/main. Under git-pull-only
# deploy this is the strongest signal; the content hashes above are redundant
# defense-in-depth (a matching HEAD on a clean tree already guarantees matching
# content). Historically the hashes guarded the git-BYPASS class where the SAME
# uncommitted edit was Syncthing-mirrored to both hosts (hashes match, yet the
# code is in NO commit) — exactly how backtest-faithful mode ran untracked on
# dora for days (#463); #743 removed Syncthing from the code path, closing that
# class. dora CAN now fetch from GitHub over SSH, but this script still fetches
# origin/main once on the Mac side and compares BOTH hosts' HEAD against that
# single SHA — one source of truth, no double-fetch.
# =============================================================================

set -euo pipefail   # matches `forward-test-bench-refresh-wrapper.sh` convention.
                    # Gotcha #81 (`set -e + EXIT_CODE=$?` silently drops captured
                    # exits) is neutralized at the captured call site below via
                    # the `|| EXIT_CODE=$?` pattern, NOT by dropping `-e`
                    # globally — which would let unanticipated failures (broken
                    # `cd` resolution, missing `awk`, etc.) continue past the
                    # break point and surface as confusing later errors.

# ssh transport guards — defense against the silent-hang class that would
# block this very wrapper indefinitely under launchctl's `StartInterval=1800`
# semantics (PR review finding F2). ConnectTimeout limits the TCP handshake
# wait, ServerAliveInterval+CountMax detect a hung session post-connect, and
# BatchMode forbids interactive prompts that would never receive input.
SSH_OPTS=(
  -o ConnectTimeout=10
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=2
  -o BatchMode=yes
)

# Post dora→ralph-live split (#808): the money-path deploy target is now ralph-live.
# The DORA_* variable names are RETAINED (not renamed) so the Mac self-heal wrapper's
# output parsing stays byte-stable; only the default host value moved to ralph-live.
DORA_HOST="${DORA_HOST:-ralph-live}"
REPO_LOCAL="${HOME}/live/ralph-trades-v3"
REPO_DORA='~/live/ralph-trades-v3'   # literal $HOME on remote (single-quoted)

CANONICAL_FILES=(
  "engine/src/live/executor.py"
  "engine/src/main.py"
  "engine/src/coordinator.py"
  "scripts/refresh_bench.ts"
  "services/nt-webhook/RalphFillsExporter.cs"
)

# Refuse to run on a deploy box — this is a Mac-side check and ssh'ing to
# self would either fail or compare a host against itself. The deploy boxes
# (ralph-live, ralph-discovery) are Linux; the Mac primary is Darwin.
if [[ "$(uname -s 2>/dev/null)" != "Darwin" ]]; then
  echo "REFUSE_RUN_OFF_MAC: this script is Mac-side; the deploy boxes run nothing." >&2
  exit 2
fi

if [[ ! -d "$REPO_LOCAL" ]]; then
  echo "MISSING_LOCAL_REPO: $REPO_LOCAL does not exist" >&2
  exit 2
fi

EXIT_CODE=0
MISMATCH_LIST=()
OK_COUNT=0
# RUNTIME_DRIFT trips when a CANONICAL FILE hash or the live/*.py count diverges
# — i.e. the divergence reaches runtime-critical code, not just the HEAD pointer.
# Stays 0 when the ONLY failure is a HEAD-behind git-state check (dora lagging
# origin/main with every canonical file still hash-identical) — the common
# "merged but not yet pulled" case, safe to deploy by a plain fast-forward.
RUNTIME_DRIFT=0
# DORA_BEHIND trips specifically when dora's git-state check fails, so the
# actionable deploy command is emitted ONLY when pulling dora is the fix
# (NOT when the Mac primary is the drifted side — a different remediation).
DORA_BEHIND=0

for REL in "${CANONICAL_FILES[@]}"; do
  LOCAL_FILE="$REPO_LOCAL/$REL"
  LOCAL_HASH="missing"
  DORA_HASH="missing"

  if [[ -f "$LOCAL_FILE" ]]; then
    # shasum is BSD/macOS-native; falls back to coreutils-compatible output.
    LOCAL_HASH="$(shasum -a 256 "$LOCAL_FILE" 2>/dev/null | awk '{print $1}')"
    [[ -z "$LOCAL_HASH" ]] && LOCAL_HASH="hash_failed"
  fi

  # Single ssh call per file (~50-200ms each). For 5 files that's <2s round-trip,
  # well under the 60s budget the cron wrapper enforces via `timeout`. ssh opts
  # cap any single call at 10s connect + ~10s post-connect hang detection.
  # `|| true` neutralizes `set -e` for the ssh non-zero exit so we fall into
  # the explicit sentinel-string check below.
  DORA_HASH="$(ssh "${SSH_OPTS[@]}" "$DORA_HOST" "if [ -f $REPO_DORA/$REL ]; then sha256sum $REPO_DORA/$REL | awk '{print \$1}'; else echo missing; fi" 2>/dev/null || true)"
  # ssh non-zero exit → DORA_HASH may be empty. Treat as "ssh_failed" so
  # an SSH outage is loud, not silently OK.
  [[ -z "$DORA_HASH" ]] && DORA_HASH="ssh_failed"

  # Defensive sentinel guards — both sides. If a future refactor allows
  # LOCAL_HASH or DORA_HASH to land on a sentinel string ("missing",
  # "hash_failed", "ssh_failed"), the equality check below MUST NOT silently
  # pass when both sides are the SAME sentinel.
  if [[ "$LOCAL_HASH" == "$DORA_HASH" ]] \
       && [[ "$LOCAL_HASH" != "missing" ]] && [[ "$LOCAL_HASH" != "hash_failed" ]] && [[ "$LOCAL_HASH" != "ssh_failed" ]] \
       && [[ "$DORA_HASH" != "missing" ]] && [[ "$DORA_HASH" != "hash_failed" ]] && [[ "$DORA_HASH" != "ssh_failed" ]]; then
    echo "OK:      $REL"
    OK_COUNT=$((OK_COUNT + 1))
  else
    echo "MISMATCH: $REL"
    echo "  Mac:  ${LOCAL_HASH:0:16}"
    echo "  dora: ${DORA_HASH:0:16}"
    MISMATCH_LIST+=("$REL (mac=${LOCAL_HASH:0:12} dora=${DORA_HASH:0:12})")
    EXIT_CODE=1
    RUNTIME_DRIFT=1   # a canonical runtime file diverged → not a safe blind FF
  fi
done

# ── F7 (issue #295) — Canonical-set drift detector ─────────────────────────
# The hand-curated CANONICAL_FILES list above leaves us blind to a NEW
# runtime-critical Python file landing under engine/src/live/ without anyone
# remembering to extend this script. That class of failure is the same shape
# as the original `.stignore`-silently-excludes-engine/ bug (issue #290): the
# meta-divergence is invisible because nothing alerts on the meta.
#
# Defence: count the *.py files under engine/src/live/ on Mac and on dora.
# Any count mismatch (file added or removed on either side without the other
# catching up) trips a count_drift mismatch. This sits BESIDE the hand-curated
# hash check — both must pass for ALL_PARITY_OK.
#
# Why count-drift and not glob-the-whole-directory: a glob would silently
# stretch the hash budget on every PR that adds a private helper module
# under engine/src/live/. The count check stays cheap (two `find | wc -l`),
# loud, and gives the operator a clear next step ("inspect the directory,
# extend CANONICAL_FILES if the new file is runtime-critical").
LIVE_DIR_REL="engine/src/live"
LOCAL_LIVE_COUNT="missing"
DORA_LIVE_COUNT="missing"

if [[ -d "$REPO_LOCAL/$LIVE_DIR_REL" ]]; then
  LOCAL_LIVE_COUNT="$(find "$REPO_LOCAL/$LIVE_DIR_REL" -maxdepth 1 -name '*.py' -type f 2>/dev/null | wc -l | awk '{print $1}')"
  [[ -z "$LOCAL_LIVE_COUNT" ]] && LOCAL_LIVE_COUNT="count_failed"
fi

# Single ssh call. The remote-side command runs entirely in dora's shell:
# `find ... 2>/dev/null | wc -l | awk '{print $1}'`. The `\$1` is escaped so
# awk sees `$1` on the remote side (not the local shell's positional arg).
# `|| true` neutralizes `set -e` so we always reach the sentinel-string check.
DORA_LIVE_COUNT="$(ssh "${SSH_OPTS[@]}" "$DORA_HOST" "find $REPO_DORA/$LIVE_DIR_REL -maxdepth 1 -name '*.py' -type f 2>/dev/null | wc -l | awk '{print \$1}'" 2>/dev/null || true)"
[[ -z "$DORA_LIVE_COUNT" ]] && DORA_LIVE_COUNT="ssh_failed"

# Defensive sentinel guard — same shape as the per-file hash check above.
# If LOCAL or DORA count landed on a sentinel string, treat as drift even
# when both sides happen to share the same sentinel (e.g. both "missing" =
# both directories missing = silent failure mode).
if [[ "$LOCAL_LIVE_COUNT" == "$DORA_LIVE_COUNT" ]] \
     && [[ "$LOCAL_LIVE_COUNT" != "missing" ]] && [[ "$LOCAL_LIVE_COUNT" != "count_failed" ]] && [[ "$LOCAL_LIVE_COUNT" != "ssh_failed" ]]; then
  echo "OK:      $LIVE_DIR_REL/*.py count=$LOCAL_LIVE_COUNT (meta-drift check)"
  OK_COUNT=$((OK_COUNT + 1))
else
  echo "COUNT_DRIFT: $LIVE_DIR_REL/*.py"
  echo "  Mac:  $LOCAL_LIVE_COUNT files"
  echo "  dora: $DORA_LIVE_COUNT files"
  MISMATCH_LIST+=("$LIVE_DIR_REL/*.py count drift (mac=$LOCAL_LIVE_COUNT dora=$DORA_LIVE_COUNT)")
  EXIT_CODE=1
  RUNTIME_DRIFT=1   # live/*.py inventory changed → not a safe blind FF
fi

# ── Working-tree drift detector (issue #464) ───────────────────────────────
# The hash + count checks above compare CONTENT Mac↔dora. They do NOT catch the
# git-BYPASS class: production code that was never committed — working-tree edits
# Syncthing-mirrored to dora without a commit (exactly how backtest-faithful mode
# ran untracked for days, #463; and how the primary silently drifted 27 commits
# behind with ~39 uncommitted files, #443). This section asserts GIT STATE:
#   - Mac primary: 0 tracked-dirty AND HEAD == origin/main.
#   - dora:        0 tracked-dirty AND HEAD == origin/main.
# Mac's freshly-fetched origin/main is the shared source of truth; we compare
# dora's HEAD against that single Mac-fetched SHA rather than fetching on dora
# (dora CAN fetch over SSH since #743, but one source of truth avoids a race
# where the two hosts fetch slightly different origin/main tips). Untracked files
# (`??`) are warning-only on both sides (worktree churn, reports, scratch) —
# matches the /FixIssue Step 0.6 cleanliness-gate posture.

# Mac is the only host that can reach GitHub; refresh origin/main here so both
# the Mac-HEAD and dora-HEAD comparisons use a current source of truth. `|| true`
# keeps a transient fetch outage from aborting under `set -e` — the
# origin_main_unresolved sentinel below then trips drift LOUDLY rather than
# silently passing.
git -C "$REPO_LOCAL" fetch origin main -q 2>/dev/null || true
ORIGIN_MAIN_SHA="$(git -C "$REPO_LOCAL" rev-parse origin/main 2>/dev/null || true)"
[[ -z "$ORIGIN_MAIN_SHA" ]] && ORIGIN_MAIN_SHA="origin_main_unresolved"

# --- Mac primary working-tree state ---
MAC_HEAD_SHA="$(git -C "$REPO_LOCAL" rev-parse HEAD 2>/dev/null || true)"
[[ -z "$MAC_HEAD_SHA" ]] && MAC_HEAD_SHA="head_unresolved"
# Tracked-dirty only (exclude untracked `??`). Capture `git status` exit
# SEPARATELY so a status failure flags drift LOUDLY instead of reading clean —
# the `|| true` on a piped one-liner would otherwise swallow a `git status`
# error into an empty (= "clean") result (silent-failure-hunter, Mac axis).
if ! MAC_STATUS_RAW="$(git -C "$REPO_LOCAL" status --porcelain 2>/dev/null)"; then
  MAC_TRACKED_DIRTY="git_status_failed"
else
  # grep-no-match exit 1 is the expected clean case → `|| true`.
  MAC_TRACKED_DIRTY="$(printf '%s\n' "$MAC_STATUS_RAW" | grep -v '^??' || true)"
fi

if [[ "$MAC_HEAD_SHA" == "$ORIGIN_MAIN_SHA" ]] \
     && [[ "$ORIGIN_MAIN_SHA" != "origin_main_unresolved" ]] \
     && [[ "$MAC_HEAD_SHA" != "head_unresolved" ]] \
     && [[ -z "$MAC_TRACKED_DIRTY" ]]; then
  echo "OK:      Mac primary clean @ origin/main (working-tree drift check)"
  OK_COUNT=$((OK_COUNT + 1))
else
  echo "GIT_DRIFT: Mac primary (dirty or off origin/main)"
  echo "  HEAD:        ${MAC_HEAD_SHA:0:12}"
  echo "  origin/main: ${ORIGIN_MAIN_SHA:0:12}"
  if [[ -n "$MAC_TRACKED_DIRTY" ]]; then
    echo "  tracked-dirty (first 10):"
    printf '%s\n' "$MAC_TRACKED_DIRTY" | head -10 | sed 's/^/    /'
  fi
  MISMATCH_LIST+=("Mac primary git-drift (HEAD=${MAC_HEAD_SHA:0:12} origin/main=${ORIGIN_MAIN_SHA:0:12} tracked_dirty=$([[ -n "$MAC_TRACKED_DIRTY" ]] && echo yes || echo no))")
  EXIT_CODE=1
fi

# --- dora working-tree state (over ssh; compared vs Mac-fetched origin/main) ---
# SINGLE ssh round-trip returning BOTH axes, framed by @@SEP@@/@@END@@ markers.
# A split two-call design let a failure of the SECOND (dirty) call read as
# "clean" while the first (HEAD) call still passed — a silent-pass on the dirty
# axis (silent-failure-hunter). With one call, ANY ssh/connection failure means
# the @@END@@ marker is absent → BOTH axes flag as ssh_failed (loud). The
# remote `grep -v '^??'` runs in dora's shell; its no-match exit 1 is harmless
# because the trailing `echo '@@END@@'` still fires (no `set -e` on that line).
DORA_GIT="$(ssh "${SSH_OPTS[@]}" "$DORA_HOST" "git -C $REPO_DORA rev-parse HEAD 2>/dev/null; echo '@@SEP@@'; git -C $REPO_DORA status --porcelain 2>/dev/null | grep -v '^??'; echo '@@END@@'" 2>/dev/null || true)"
if [[ "$DORA_GIT" != *"@@END@@"* ]]; then
  # No end-marker ⇒ ssh never completed the remote script ⇒ flag both axes loud.
  DORA_HEAD_SHA="ssh_failed"
  DORA_TRACKED_DIRTY="ssh_failed"
else
  DORA_HEAD_SHA="$(printf '%s' "$DORA_GIT" | sed -n '1p' | tr -d '[:space:]')"
  [[ -z "$DORA_HEAD_SHA" ]] && DORA_HEAD_SHA="head_unresolved"
  # Lines strictly between the markers, minus blanks = real tracked-dirty rows.
  DORA_TRACKED_DIRTY="$(printf '%s' "$DORA_GIT" | sed -n '/@@SEP@@/,/@@END@@/p' | sed '/@@SEP@@/d;/@@END@@/d;/^[[:space:]]*$/d')"
fi

if [[ "$DORA_HEAD_SHA" == "$ORIGIN_MAIN_SHA" ]] \
     && [[ "$ORIGIN_MAIN_SHA" != "origin_main_unresolved" ]] \
     && [[ "$DORA_HEAD_SHA" != "ssh_failed" ]] \
     && [[ -z "$DORA_TRACKED_DIRTY" ]]; then
  echo "OK:      dora clean @ origin/main (working-tree drift check)"
  OK_COUNT=$((OK_COUNT + 1))
else
  echo "GIT_DRIFT: dora carries uncommitted/divergent production code"
  echo "  HEAD:        ${DORA_HEAD_SHA:0:12}"
  echo "  origin/main: ${ORIGIN_MAIN_SHA:0:12}"
  if [[ -n "$DORA_TRACKED_DIRTY" ]] && [[ "$DORA_TRACKED_DIRTY" != "ssh_failed" ]]; then
    echo "  tracked-dirty (first 10):"
    printf '%s\n' "$DORA_TRACKED_DIRTY" | head -10 | sed 's/^/    /'
  fi
  MISMATCH_LIST+=("dora git-drift (HEAD=${DORA_HEAD_SHA:0:12} origin/main=${ORIGIN_MAIN_SHA:0:12} tracked_dirty=$([[ -n "$DORA_TRACKED_DIRTY" ]] && echo yes || echo no))")
  EXIT_CODE=1
  DORA_BEHIND=1   # dora is the drifted side → pulling dora is the remediation
fi

# Total checks = canonical files + meta-drift (1) + Mac/dora git-drift (2).
TOTAL_CHECKS=$(( ${#CANONICAL_FILES[@]} + 1 + 2 ))

echo "---"
if [[ $EXIT_CODE -eq 0 ]]; then
  echo "ALL_PARITY_OK ($OK_COUNT / ${TOTAL_CHECKS} checks match)"
else
  echo "PARITY_FAILED (${#MISMATCH_LIST[@]} / ${TOTAL_CHECKS} checks diverged)"
  for entry in "${MISMATCH_LIST[@]}"; do
    echo "  - $entry"
  done
  # ── Actionable footer (issue #755) ───────────────────────────────────────
  # The alarm's whole job is to be acted on. When dora is the drifted side,
  # emit the exact remediation AND a runtime-safety verdict so the operator can
  # decide deploy-now vs investigate-first straight from Telegram without
  # ssh'ing in. Only fires when dora's git-state check failed — a Mac-primary
  # drift has a different fix (commit/clean the primary), so no command there.
  # Four sub-cases, because a blind "safe fast-forward" is only honest when
  # dora is reachable AND its tree is clean AND no runtime file drifted:
  if [[ $DORA_BEHIND -eq 1 ]]; then
    DEPLOY_CMD="ssh $DORA_HOST 'cd ~/live/ralph-trades-v3 && git pull --ff-only origin main'"
    echo ""
    if [[ "$ORIGIN_MAIN_SHA" == "origin_main_unresolved" ]]; then
      # Mac's own `git fetch origin main` failed → we have NO source of truth to
      # compare against, so dora's "drift" is unproven. Emitting a deploy command
      # here would assert deploy-now on unverified state (code-review #756 finding).
      echo "  origin/main unresolved on Mac (fetch failed) — fix the Mac-side fetch first; cannot verify dora is actually behind. Not a deploy signal."
    elif [[ "$DORA_HEAD_SHA" == "ssh_failed" ]] || [[ "$DORA_HEAD_SHA" == "head_unresolved" ]]; then
      # dora unreachable / HEAD unresolved → this is NOT a deploy signal.
      echo "  dora unreachable or HEAD unresolved — fix connectivity first; this is not a deploy-now signal."
    elif [[ -n "$DORA_TRACKED_DIRTY" ]] && [[ "$DORA_TRACKED_DIRTY" != "ssh_failed" ]]; then
      # dora carries uncommitted tracked edits → a plain --ff-only may refuse.
      echo "  ⚠ dora has uncommitted tracked changes — resolve them BEFORE pulling (a plain --ff-only may refuse)."
      echo "  Inspect: ssh $DORA_HOST 'cd ~/live/ralph-trades-v3 && git status'"
    elif [[ $RUNTIME_DRIFT -eq 0 ]]; then
      # reachable + clean + no canonical/count drift → genuinely safe blind FF.
      echo "  Runtime-safe: no canonical engine file drifted — dora is HEAD-behind only (safe fast-forward)."
      echo "  Deploy: ${DEPLOY_CMD}"
    else
      # reachable + clean but a runtime file diverged → deploy only after review.
      echo "  ⚠ RUNTIME DRIFT: a canonical engine file or live/*.py count also diverged — review the mismatch above BEFORE deploying."
      echo "  Deploy (after review): ${DEPLOY_CMD}"
    fi
  fi
fi

exit "$EXIT_CODE"
