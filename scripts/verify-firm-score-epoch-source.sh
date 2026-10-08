#!/bin/bash
# Refuse to run an epoch-pinned scorer when its deployed producer tree differs
# from the source revision recorded by that immutable epoch.
#
# Since #2107 the nightly unit points this at the dedicated pinned worktree that
# scripts/ensure-firm-score-producer-tree.sh maintains, never at the git-pull
# deploy checkout. Untracked files under the producer paths are rejected too:
# `git diff` cannot see them, yet a stray engine/src module is importable code.
set -euo pipefail

EXPECTED_REVISION="${1:-}"
REPO="${2:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

if [[ ! "${EXPECTED_REVISION}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "firm-score source fence: expected a full 40-character git revision" >&2
    exit 2
fi

if ! git -C "${REPO}" cat-file -e "${EXPECTED_REVISION}^{commit}" 2>/dev/null; then
    echo "firm-score source fence: configured revision is unavailable" >&2
    exit 2
fi

PRODUCER_PATHS=(
    engine/src
    engine/pyproject.toml
    engine/requirements.lock
    scripts/firm_score_worker.py
    scripts/run-firm-score.sh
)

if ! git -C "${REPO}" diff --quiet "${EXPECTED_REVISION}" -- "${PRODUCER_PATHS[@]}"; then
    echo "firm-score source fence: deployed producer tree differs from epoch revision" >&2
    exit 1
fi

UNTRACKED="$(git -C "${REPO}" ls-files --others --exclude-standard -- "${PRODUCER_PATHS[@]}")"
if [[ -n "${UNTRACKED}" ]]; then
    echo "firm-score source fence: untracked files in producer tree:" >&2
    printf '%s\n' "${UNTRACKED}" | sed 's/^/  /' >&2
    exit 1
fi
