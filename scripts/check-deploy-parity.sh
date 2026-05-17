#!/usr/bin/env bash
# =============================================================================
# check-deploy-parity.sh
#
# Continuous-cadence hash-parity check for the Mac→dora Syncthing deploy path.
# Filed against issue #290 (2026-05-17): production ran 3+ day stale code
# because Mac `.stignore` silently excluded `/ralph-trades-v3/engine/`, and
# nothing alerted on the divergence. RalphUpgrade Phase 1a does this WEEKLY
# (~/.claude/skills/RalphUpgrade/Workflows/Audit.md:83) — this script is the
# CONTINUOUS Telegram-alerting variant intended to run from Mac launchctl on
# a much tighter cadence (default: every 30 min via plist in
# docs/DEPLOYMENT_PARITY.md).
#
# READ-ONLY. Computes SHA-256 of the same N files on Mac (local) and dora
# (over ssh). Exits 0 on full parity, 1 on any mismatch or missing file.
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

DORA_HOST="${DORA_HOST:-dora}"
REPO_LOCAL="${HOME}/live/ralph-trades-v3"
REPO_DORA='~/live/ralph-trades-v3'   # literal $HOME on remote (single-quoted)

CANONICAL_FILES=(
  "engine/src/live/executor.py"
  "engine/src/main.py"
  "engine/src/coordinator.py"
  "scripts/refresh_bench.ts"
  "services/nt-webhook/RalphFillsExporter.cs"
)

# Refuse to run on dora itself — this is a Mac-side check and ssh'ing to
# self would either fail or compare a host against itself.
if [[ "$(uname -n 2>/dev/null)" == dora* ]] || [[ "${HOSTNAME:-}" == dora* ]]; then
  echo "REFUSE_RUN_ON_DORA: this script is Mac-side; dora runs nothing." >&2
  exit 2
fi

if [[ ! -d "$REPO_LOCAL" ]]; then
  echo "MISSING_LOCAL_REPO: $REPO_LOCAL does not exist" >&2
  exit 2
fi

EXIT_CODE=0
MISMATCH_LIST=()
OK_COUNT=0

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
  fi
done

echo "---"
if [[ $EXIT_CODE -eq 0 ]]; then
  echo "ALL_PARITY_OK ($OK_COUNT / ${#CANONICAL_FILES[@]} files match)"
else
  echo "PARITY_FAILED (${#MISMATCH_LIST[@]} / ${#CANONICAL_FILES[@]} files diverged)"
  for entry in "${MISMATCH_LIST[@]}"; do
    echo "  - $entry"
  done
fi

exit "$EXIT_CODE"
