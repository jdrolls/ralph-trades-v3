#!/bin/bash
# issue #2107 — the epoch-pinned firm-score producer runs from a dedicated detached
# worktree, so engine merges on main can deploy without tripping the source fence.
# Hermetic: temp git repos only; never touches the real checkout, a DB, or systemd.
#
# Part 1 exercises scripts/ensure-firm-score-producer-tree.sh end to end.
# Part 2 asserts scripts/systemd/ralph-firm-score.service stays self-consistent:
# one revision, one epoch, one producer dir, two required passes, and a failure pager.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENSURE="${ROOT}/scripts/ensure-firm-score-producer-tree.sh"
FENCE="${ROOT}/scripts/verify-firm-score-epoch-source.sh"
UNIT="${ROOT}/scripts/systemd/ralph-firm-score.service"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

PASS=0
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

# expect_exit <code> <description> -- <command...>
expect_exit() {
    local want="$1" what="$2" rc=0
    shift 3
    "$@" >"${WORK}/out" 2>"${WORK}/err" || rc=$?
    [[ "${rc}" == "${want}" ]] || die "${what}: exit ${rc}, expected ${want} (stderr: $(cat "${WORK}/err"))"
}

PRIMARY="${WORK}/primary"
PRODUCER="${WORK}/worktrees/firm-score-producer"

git init -q "${PRIMARY}"
git -C "${PRIMARY}" config user.email test@example.invalid
git -C "${PRIMARY}" config user.name test
mkdir -p "${PRIMARY}/engine/src" "${PRIMARY}/scripts"
# Mirror the repo's real ignore rules — directory-only patterns, which do NOT
# match a symlink at the same path (the reason the ensure script excludes them).
printf 'engine/.venv/\ndata/\n.env\n__pycache__/\n' > "${PRIMARY}/.gitignore"
printf 'model-v1\n' > "${PRIMARY}/engine/src/model.py"
printf '[project]\nname="fixture"\n' > "${PRIMARY}/engine/pyproject.toml"
printf 'locked\n' > "${PRIMARY}/engine/requirements.lock"
printf 'worker-v1\n' > "${PRIMARY}/scripts/firm_score_worker.py"
printf 'wrapper-v1\n' > "${PRIMARY}/scripts/run-firm-score.sh"
git -C "${PRIMARY}" add .
git -C "${PRIMARY}" commit -qm base
BASE="$(git -C "${PRIMARY}" rev-parse HEAD)"

# Main moves on: an engine change unrelated to the epoch.
printf 'model-v2\n' > "${PRIMARY}/engine/src/model.py"
git -C "${PRIMARY}" commit -qam engine-merge
NEXT="$(git -C "${PRIMARY}" rev-parse HEAD)"

# Runtime state that exists only in the primary checkout (all gitignored).
mkdir -p "${PRIMARY}/engine/.venv/bin" "${PRIMARY}/engine/data/daily_bars"
printf 'bars\n' > "${PRIMARY}/engine/data/daily_bars/ES.parquet"
printf 'POSTGRES_DB=ralph\n' > "${PRIMARY}/engine/.env"
PRIMARY_REAL="$(cd "${PRIMARY}" && pwd -P)"

echo "ensure-firm-score-producer-tree:"

# --- usage / revision validation -------------------------------------------
expect_exit 2 "short revision" -- "${ENSURE}" "${BASE:0:12}" "${PRIMARY}" "${PRODUCER}"
expect_exit 2 "uppercase revision" -- "${ENSURE}" "$(tr 'a-f' 'A-F' <<<"${BASE}")" "${PRIMARY}" "${PRODUCER}"
expect_exit 2 "unknown revision" -- "${ENSURE}" "$(printf 'd%.0s' {1..40})" "${PRIMARY}" "${PRODUCER}"
expect_exit 2 "missing producer arg" -- "${ENSURE}" "${BASE}" "${PRIMARY}"
expect_exit 2 "producer inside primary" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRIMARY}/producer"
[[ ! -e "${PRODUCER}" ]] || die "a rejected invocation created the producer tree"
ok "malformed or unknown revisions exit 2 and create nothing"

# --- create ------------------------------------------------------------------
expect_exit 0 "create" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
grep -q '^firm-score producer tree created: ' "${WORK}/out" || die "create status line missing: $(cat "${WORK}/out")"
[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${BASE}" ]] || die "producer is not at the epoch revision"
grep -q 'model-v1' "${PRODUCER}/engine/src/model.py" || die "producer carries main's engine code, not the epoch's"
[[ -z "$(git -C "${PRODUCER}" symbolic-ref -q HEAD || true)" ]] || die "producer HEAD is on a branch, expected detached"
for name in .venv data .env; do
    [[ -L "${PRODUCER}/engine/${name}" ]] || die "engine/${name} is not a symlink"
    [[ "$(readlink "${PRODUCER}/engine/${name}")" == "${PRIMARY_REAL}/engine/${name}" ]] \
        || die "engine/${name} -> $(readlink "${PRODUCER}/engine/${name}"), expected absolute primary path"
done
[[ -f "${PRODUCER}/engine/data/daily_bars/ES.parquet" ]] || die "bar cache not reachable through the producer"
ok "creates a detached worktree at the epoch revision with absolute runtime links"

# The point of #2107: the fence passes on the pinned tree while main has moved.
"${FENCE}" "${BASE}" "${PRODUCER}" || die "fence rejected the freshly pinned producer tree"
if "${FENCE}" "${BASE}" "${PRIMARY}" 2>/dev/null; then
    die "fixture is wrong: the fence should reject the moved primary checkout"
fi
ok "source fence passes on the pinned tree while main has moved on"

# --- idempotent --------------------------------------------------------------
expect_exit 0 "second run" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
grep -q '^firm-score producer tree ok: ' "${WORK}/out" || die "second run did not report ok: $(cat "${WORK}/out")"
[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${BASE}" ]] || die "second run moved HEAD"
ok "second run is a no-op"

# --- repin -------------------------------------------------------------------
expect_exit 0 "repin" -- "${ENSURE}" "${NEXT}" "${PRIMARY}" "${PRODUCER}"
grep -q '^firm-score producer tree repinned: ' "${WORK}/out" || die "repin status line missing: $(cat "${WORK}/out")"
[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${NEXT}" ]] || die "repin did not move HEAD"
expect_exit 0 "repin back" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${BASE}" ]] || die "repin back did not move HEAD"
ok "repins a clean tree to a new revision in place"

# --- dirty tree ----------------------------------------------------------------
printf 'hand-edit\n' > "${PRODUCER}/engine/src/model.py"
expect_exit 1 "dirty repin" -- "${ENSURE}" "${NEXT}" "${PRIMARY}" "${PRODUCER}"
[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${BASE}" ]] || die "dirty tree was repinned"
grep -q 'hand-edit' "${PRODUCER}/engine/src/model.py" || die "dirty edit was discarded"
expect_exit 1 "dirty at same revision" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
git -C "${PRODUCER}" checkout -q -- engine/src/model.py
printf 'stray\n' > "${PRODUCER}/engine/src/stray.py"
expect_exit 1 "untracked producer file" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
rm -f "${PRODUCER}/engine/src/stray.py"
expect_exit 0 "clean again" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
ok "refuses a modified or untracked-file producer tree and never discards edits"

# --- non-symlink occupying a runtime path -----------------------------------------
rm "${PRODUCER}/engine/data"
mkdir -p "${PRODUCER}/engine/data"
printf 'real\n' > "${PRODUCER}/engine/data/keep.parquet"
expect_exit 1 "real engine/data" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
[[ -f "${PRODUCER}/engine/data/keep.parquet" ]] || die "ensure deleted a real engine/data directory"
rm -rf "${PRODUCER}/engine/data"
ln -s "${WORK}/elsewhere" "${PRODUCER}/engine/data"
expect_exit 1 "wrong symlink target" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
rm "${PRODUCER}/engine/data"
expect_exit 0 "relink" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
[[ -L "${PRODUCER}/engine/data" ]] || die "engine/data not relinked"
ok "refuses a real directory or foreign symlink at engine/data and never deletes it"

# --- dependency drift --------------------------------------------------------
printf '[project]\nname="fixture"\ndependencies=["x"]\n' > "${PRIMARY}/engine/pyproject.toml"
expect_exit 1 "pyproject drift" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
grep -q 'dedicated producer venv' "${WORK}/err" || die "drift refusal does not name the remedy: $(cat "${WORK}/err")"
git -C "${PRIMARY}" checkout -q -- engine/pyproject.toml
printf 'locked-v2\n' > "${PRIMARY}/engine/requirements.lock"
git -C "${PRIMARY}" commit -qam lock-bump
expect_exit 1 "requirements.lock drift" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
git -C "${PRIMARY}" revert --no-edit HEAD >/dev/null
expect_exit 0 "drift cleared" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
ok "refuses when the venv-defining files differ from the epoch revision"

# --- foreign / non-worktree producer dir ----------------------------------------
FOREIGN="${WORK}/worktrees/foreign"
git init -q "${FOREIGN}"
expect_exit 1 "foreign repo" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${FOREIGN}"
PLAIN="${WORK}/worktrees/plain"
mkdir -p "${PLAIN}"
expect_exit 1 "plain directory" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PLAIN}"
ok "refuses a producer dir that is not a worktree of the primary repo"

# --- deleted producer dir is recreated (stale registration pruned) ---------------
rm -rf "${PRODUCER}"
expect_exit 0 "recreate" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${PRODUCER}"
grep -q '^firm-score producer tree created: ' "${WORK}/out" || die "recreate status line missing"
ok "recreates a deleted producer tree after pruning its stale registration"

# --- runtime prerequisites -------------------------------------------------------
SECOND="${WORK}/worktrees/second"
mv "${PRIMARY}/engine/.env" "${WORK}/env.bak"
expect_exit 0 "no primary .env" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${SECOND}"
[[ ! -e "${SECOND}/engine/.env" && ! -L "${SECOND}/engine/.env" ]] || die ".env linked to a missing target"
mv "${PRIMARY}/engine/.venv" "${WORK}/venv.bak"
expect_exit 1 "no primary venv" -- "${ENSURE}" "${BASE}" "${PRIMARY}" "${SECOND}"
mv "${WORK}/venv.bak" "${PRIMARY}/engine/.venv"
mv "${WORK}/env.bak" "${PRIMARY}/engine/.env"
ok "optional .env is skipped; a missing venv refuses"

echo "ralph-firm-score.service consistency:"

field() { grep -E "^[[:space:]]*$1=" "${UNIT}" || true; }
PRE_LINES="$(field ExecStartPre)"
ENSURE_LINE="$(grep 'ensure-firm-score-producer-tree.sh' <<<"${PRE_LINES}" || true)"
FENCE_LINE="$(grep 'verify-firm-score-epoch-source.sh' <<<"${PRE_LINES}" || true)"
mapfile -t START_LINES < <(field ExecStart)
[[ -n "${ENSURE_LINE}" ]] || die "unit lacks the ensure-firm-score-producer-tree ExecStartPre"
[[ -n "${FENCE_LINE}" ]] || die "unit lacks the verify-firm-score-epoch-source ExecStartPre"
[[ "${#START_LINES[@]}" == "2" ]] || die "unit must have exactly two ExecStart= lines"
# Ordering matters: the fence must check the tree ensure just materialized.
[[ "$(head -1 <<<"${PRE_LINES}")" == "${ENSURE_LINE}" ]] || die "ensure must run before the fence"

read -r _ ENSURE_REV ENSURE_PRIMARY ENSURE_PRODUCER ENSURE_EXTRA <<<"${ENSURE_LINE#*=}"
read -r _ FENCE_REV FENCE_PRODUCER FENCE_EXTRA <<<"${FENCE_LINE#*=}"
[[ -z "${ENSURE_EXTRA}" && -z "${FENCE_EXTRA}" ]] || die "unexpected extra ExecStartPre arguments"
PYTHONPATH_VALUE="$(grep -oE '^Environment=PYTHONPATH=[^[:space:]]+' "${UNIT}" | cut -d= -f3)"

[[ "${ENSURE_REV}" =~ ^[0-9a-f]{40}$ ]] || die "ensure revision is not a full 40-hex sha: ${ENSURE_REV}"
[[ "${FENCE_REV}" == "${ENSURE_REV}" ]] || die "fence revision ${FENCE_REV} != ensure revision ${ENSURE_REV}"

ALL_FIRMS_COUNT=0
APEX_COUNT=0
START_EPOCH=""
START_RUN_MODE=""
MAX_HOURS_SECONDS=0
for START_LINE in "${START_LINES[@]}"; do
    if [[ "${START_LINE}" =~ --firm[[:space:]]+apex([[:space:]]|$) ]]; then
        APEX_COUNT=$((APEX_COUNT + 1))
    elif [[ "${START_LINE}" != *"--firm"* ]]; then
        ALL_FIRMS_COUNT=$((ALL_FIRMS_COUNT + 1))
    else
        die "ExecStart has an unexpected firm selector: ${START_LINE}"
    fi

    START_REV="$(grep -oE 'RALPH_CODE_REVISION=[^[:space:]]+' <<<"${START_LINE}" | cut -d= -f2)"
    LINE_EPOCH="$(grep -oE -- '--target-epoch [^[:space:]]+' <<<"${START_LINE}" | awk '{print $2}')"
    LINE_RUN_MODE="$(grep -oE -- '--run-mode [^[:space:]]+' <<<"${START_LINE}" | awk '{print $2}')"
    START_WRAPPER="$(awk '{for (i = 1; i <= NF; i++) if ($i ~ /run-firm-score\.sh$/) print $i}' <<<"${START_LINE#*=}")"
    LINE_MAX_HOURS="$(grep -oE -- '--max-hours [0-9]+' <<<"${START_LINE}" | awk '{print $2}')"

    [[ "${START_REV}" == "${ENSURE_REV}" ]] || die "RALPH_CODE_REVISION ${START_REV} != ensure revision ${ENSURE_REV}"
    [[ -n "${LINE_EPOCH}" ]] || die "ExecStart lacks --target-epoch"
    grep -q -- "-${ENSURE_REV:0:8}-" <<<"${LINE_EPOCH}" \
        || die "epoch key ${LINE_EPOCH} does not carry the revision's short sha ${ENSURE_REV:0:8}"
    [[ "${LINE_RUN_MODE}" == "nightly" ]] || die "ExecStart run mode is ${LINE_RUN_MODE}, expected nightly"
    [[ "${START_WRAPPER}" == "${ENSURE_PRODUCER}/scripts/run-firm-score.sh" ]] \
        || die "ExecStart runs ${START_WRAPPER}, not the pinned producer's wrapper"
    [[ "${LINE_MAX_HOURS}" =~ ^[0-9]+$ ]] || die "ExecStart lacks a numeric --max-hours: ${START_LINE}"

    if [[ -z "${START_EPOCH}" ]]; then
        START_EPOCH="${LINE_EPOCH}"
        START_RUN_MODE="${LINE_RUN_MODE}"
    else
        [[ "${LINE_EPOCH}" == "${START_EPOCH}" ]] || die "ExecStart epoch ${LINE_EPOCH} != ${START_EPOCH}"
        [[ "${LINE_RUN_MODE}" == "${START_RUN_MODE}" ]] || die "ExecStart run mode ${LINE_RUN_MODE} != ${START_RUN_MODE}"
    fi
    MAX_HOURS_SECONDS=$((MAX_HOURS_SECONDS + LINE_MAX_HOURS * 3600))
done

[[ "${ALL_FIRMS_COUNT}" == "1" ]] || die "unit must have exactly one all-firms ExecStart without --firm"
[[ "${APEX_COUNT}" == "1" ]] || die "unit must have exactly one ExecStart with --firm apex"
ok "two ExecStart passes cover all configured firms and Apex"
ok "one 40-hex revision across ensure, fence, and both RALPH_CODE_REVISION values"
ok "both epoch keys ${START_EPOCH} name revision ${ENSURE_REV:0:8} and run nightly"

TIMEOUT_START_SEC="$(field TimeoutStartSec | cut -d= -f2-)"
[[ "${TIMEOUT_START_SEC}" =~ ^[0-9]+$ ]] || die "TimeoutStartSec must be a numeric second count: ${TIMEOUT_START_SEC}"
(( MAX_HOURS_SECONDS < TIMEOUT_START_SEC )) \
    || die "ExecStart max-hours total ${MAX_HOURS_SECONDS}s must be less than TimeoutStartSec ${TIMEOUT_START_SEC}s"
ok "combined ExecStart max-hours ${MAX_HOURS_SECONDS}s stays below TimeoutStartSec ${TIMEOUT_START_SEC}s"

[[ "${ENSURE_PRIMARY}" == "%h/live/ralph-trades-v3" ]] || die "ensure primary checkout is ${ENSURE_PRIMARY}"
[[ "${ENSURE_PRODUCER}" != "${ENSURE_PRIMARY}" && "${ENSURE_PRODUCER}" != "${ENSURE_PRIMARY}"/* ]] \
    || die "producer dir must not be the git-pull deploy checkout (#2107)"
[[ "${FENCE_PRODUCER}" == "${ENSURE_PRODUCER}" ]] || die "fence checks ${FENCE_PRODUCER}, ensure builds ${ENSURE_PRODUCER}"
[[ "${PYTHONPATH_VALUE}" == "${ENSURE_PRODUCER}/engine" ]] \
    || die "PYTHONPATH=${PYTHONPATH_VALUE} does not point at the producer engine"
ok "producer dir ${ENSURE_PRODUCER} is identical in ensure, fence, both ExecStart lines, and PYTHONPATH"

WORKDIR="$(field WorkingDirectory | cut -d= -f2-)"
[[ "${WORKDIR}" == "%h/live/ralph-trades-v3/engine" ]] \
    || die "WorkingDirectory=${WORKDIR} — must be the always-present primary engine dir (systemd checks it before ExecStartPre)"
ok "WorkingDirectory stays on the always-present primary checkout"

grep -qE '^ExecStopPost=/bin/bash %h/live/ralph-trades-v3/scripts/notify-unit-failure\.sh ralph-firm-score\.service$' "${UNIT}" \
    || die "unit lacks the ExecStopPost notify-unit-failure pager — a fence refusal would be silent again (#2107)"
ok "ExecStopPost failure pager is wired"

echo "PASS (${PASS} assertions)"
