#!/bin/bash
# Materialize the epoch-pinned firm-score producer tree (issue #2107).
#
# Usage: ensure-firm-score-producer-tree.sh <40-hex-rev> <primary_repo> <producer_dir>
#
# An immutable economic epoch records the ONE source revision that produced every
# row in it, and verify-firm-score-epoch-source.sh fences the nightly producer to
# that revision. Running the producer from the git-pull deploy checkout made the
# fence trip on every unrelated engine merge (mostly live-executor work), so
# scoring failed closed — and silently — every night from 2026-09-16. The fence was
# right; the tree it checked was wrong. The producer now runs from a dedicated
# DETACHED git worktree pinned at the epoch revision, and main keeps deploying.
#
# This script makes that worktree exist, sit at <rev>, and be clean:
#   - missing          → `git worktree add --detach <producer_dir> <rev>`
#   - present, clean   → `git checkout --detach <rev>` (the repin path)
#   - present, dirty   → refuse; a hand-edited producer would forge provenance
#   - not a worktree of the primary repo, or not its top level → refuse
#
# Runtime state is NOT duplicated. engine/.venv, engine/data and engine/.env in the
# producer are absolute symlinks into the primary checkout. Sharing the venv is
# only sound while the dependency-defining files are identical between the primary
# working tree and <rev>; when they differ this script refuses, because the epoch
# then needs a dedicated venv or a deliberate cutover (docs/INVENTORY_CUTOVER.md).
# An existing path that is anything other than the expected symlink is refused,
# never removed — engine/data holds the bar cache.
#
# Exit codes: 0 ready · 1 refused (state needs a human) · 2 usage / unknown revision.
set -euo pipefail

REV="${1:-}"
PRIMARY="${2:-}"
PRODUCER="${3:-}"

die() {
    local code="$1"
    shift
    echo "firm-score producer tree: $*" >&2
    exit "$code"
}

if [[ $# -ne 3 || -z "${PRIMARY}" || -z "${PRODUCER}" ]]; then
    die 2 "usage: $(basename "$0") <40-hex-rev> <primary_repo> <producer_dir>"
fi
if [[ ! "${REV}" =~ ^[0-9a-f]{40}$ ]]; then
    die 2 "expected a full 40-character git revision, got '${REV}'"
fi
[[ -d "${PRIMARY}" ]] || die 2 "primary checkout ${PRIMARY} does not exist"
PRIMARY="$(cd "${PRIMARY}" && pwd -P)"
if ! git -C "${PRIMARY}" cat-file -e "${REV}^{commit}" 2>/dev/null; then
    die 2 "revision ${REV} is not a commit in ${PRIMARY}"
fi

# Resolve the producer path through its (created-if-needed) parent so the lock,
# the worktree registration and every comparison below use one canonical path.
mkdir -p "$(dirname "${PRODUCER}")"
PRODUCER="$(cd "$(dirname "${PRODUCER}")" && pwd -P)/$(basename "${PRODUCER}")"
if [[ "${PRODUCER}" == "${PRIMARY}" || "${PRODUCER}" == "${PRIMARY}"/* ]]; then
    die 2 "producer dir ${PRODUCER} must live outside the primary checkout ${PRIMARY}"
fi

# Serialize concurrent invocations (timer + a manual run) on the same tree.
LOCKFILE="${PRODUCER}.lock"
exec 8>"${LOCKFILE}"
flock -w 120 8 || die 1 "timed out waiting for ${LOCKFILE}"

# The producer borrows the primary checkout's venv. That is only valid while the
# files that define the venv match the pinned revision.
DEPENDENCY_PATHS=(engine/pyproject.toml engine/requirements.lock)
if ! git -C "${PRIMARY}" diff --quiet "${REV}" -- "${DEPENDENCY_PATHS[@]}"; then
    die 1 "${DEPENDENCY_PATHS[*]} in ${PRIMARY} differ from ${REV}; the shared venv no longer matches the epoch — build a dedicated producer venv or run a deliberate epoch cutover (docs/INVENTORY_CUTOVER.md)"
fi

# Runtime links that live in the producer but must never count as tree changes.
# The repo's ignore rules (`engine/.venv/`, `data/`) match DIRECTORIES only, so a
# symlink at the same path shows as untracked unless excluded explicitly.
LINK_NAMES=(.venv data .env)
STATUS_PATHSPEC=(. ':(exclude)engine/.venv' ':(exclude)engine/data' ':(exclude)engine/.env')

tree_status() {
    git -C "${PRODUCER}" status --porcelain --untracked-files=all -- "${STATUS_PATHSPEC[@]}"
}

ACTION="ok"
if [[ ! -e "${PRODUCER}" && ! -L "${PRODUCER}" ]]; then
    # Drop a stale registration left by a deleted producer dir before re-adding.
    git -C "${PRIMARY}" worktree prune
    git -C "${PRIMARY}" worktree add --quiet --detach "${PRODUCER}" "${REV}" \
        || die 1 "git worktree add ${PRODUCER} ${REV} failed"
    ACTION="created"
else
    [[ -d "${PRODUCER}" && ! -L "${PRODUCER}" ]] \
        || die 1 "${PRODUCER} exists but is not a directory"
    producer_git="$(git -C "${PRODUCER}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
        || die 1 "${PRODUCER} exists but is not a git worktree"
    primary_common="$(cd "$(git -C "${PRIMARY}" rev-parse --path-format=absolute --git-common-dir)" && pwd -P)"
    producer_common="$(cd "${producer_git}" && pwd -P)"
    [[ "${producer_common}" == "${primary_common}" ]] \
        || die 1 "${PRODUCER} is a worktree of ${producer_common}, not of ${PRIMARY}"
    producer_top="$(cd "$(git -C "${PRODUCER}" rev-parse --show-toplevel)" && pwd -P)"
    [[ "${producer_top}" == "${PRODUCER}" ]] \
        || die 1 "${PRODUCER} is inside worktree ${producer_top}, not a worktree top level"

    if [[ "$(git -C "${PRODUCER}" rev-parse HEAD)" != "${REV}" ]]; then
        [[ -z "$(tree_status)" ]] \
            || die 1 "${PRODUCER} has local changes; refusing to repin a modified producer tree"
        git -C "${PRODUCER}" checkout --quiet --detach "${REV}" \
            || die 1 "git checkout --detach ${REV} failed in ${PRODUCER}"
        ACTION="repinned"
    fi
fi

[[ "$(git -C "${PRODUCER}" rev-parse HEAD)" == "${REV}" ]] \
    || die 1 "${PRODUCER} HEAD is not ${REV} after ensure"
if [[ -n "$(tree_status)" ]]; then
    die 1 "${PRODUCER} has local changes at ${REV}; the epoch producer must run from a clean tree"
fi

for name in "${LINK_NAMES[@]}"; do
    target="${PRIMARY}/engine/${name}"
    link="${PRODUCER}/engine/${name}"
    if [[ -L "${link}" ]]; then
        [[ "$(readlink "${link}")" == "${target}" ]] \
            || die 1 "${link} points at $(readlink "${link}"), expected ${target}"
    elif [[ -e "${link}" ]]; then
        die 1 "${link} exists and is not the expected symlink to ${target}; refusing to replace it"
    elif [[ -e "${target}" ]]; then
        ln -s "${target}" "${link}"
    fi
    # .env is optional (the unit also supplies Environment=); the venv and the bar
    # cache are not — scoring without them cannot produce the epoch. Checked for
    # existing links too, so a dangling link cannot pass as ready.
    if [[ "${name}" != ".env" && ! -e "${target}" ]]; then
        die 1 "primary ${target} is missing; the producer's engine/${name} cannot resolve"
    fi
done

echo "firm-score producer tree ${ACTION}: ${PRODUCER} @ ${REV:0:12}"
