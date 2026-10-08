#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CHECK="${ROOT}/scripts/verify-firm-score-epoch-source.sh"
FIXTURE="$(mktemp -d)"
trap 'rm -rf "${FIXTURE}"' EXIT

git -C "${FIXTURE}" init -q
git -C "${FIXTURE}" config user.email test@example.invalid
git -C "${FIXTURE}" config user.name test
mkdir -p "${FIXTURE}/engine/src" "${FIXTURE}/scripts"
printf 'model-v1\n' > "${FIXTURE}/engine/src/model.py"
printf '[project]\nname="fixture"\n' > "${FIXTURE}/engine/pyproject.toml"
printf 'locked\n' > "${FIXTURE}/engine/requirements.lock"
printf 'worker-v1\n' > "${FIXTURE}/scripts/firm_score_worker.py"
printf 'wrapper-v1\n' > "${FIXTURE}/scripts/run-firm-score.sh"
git -C "${FIXTURE}" add .
git -C "${FIXTURE}" commit -qm base
BASE="$(git -C "${FIXTURE}" rev-parse HEAD)"

"${CHECK}" "${BASE}" "${FIXTURE}"

mkdir -p "${FIXTURE}/api"
printf 'api-only\n' > "${FIXTURE}/api/change.ts"
git -C "${FIXTURE}" add api/change.ts
git -C "${FIXTURE}" commit -qm api-only
"${CHECK}" "${BASE}" "${FIXTURE}"

printf 'model-v2\n' > "${FIXTURE}/engine/src/model.py"
if "${CHECK}" "${BASE}" "${FIXTURE}" 2>/dev/null; then
    echo "producer source fence accepted a changed engine tree" >&2
    exit 1
fi

printf 'model-v1\n' > "${FIXTURE}/engine/src/model.py"
printf 'worker-v2\n' > "${FIXTURE}/scripts/firm_score_worker.py"
if "${CHECK}" "${BASE}" "${FIXTURE}" 2>/dev/null; then
    echo "producer source fence accepted a changed worker" >&2
    exit 1
fi
printf 'worker-v1\n' > "${FIXTURE}/scripts/firm_score_worker.py"
"${CHECK}" "${BASE}" "${FIXTURE}"

# #2107: an untracked module under engine/src is importable code that
# `git diff` cannot see — the fence must reject it.
printf 'stray\n' > "${FIXTURE}/engine/src/stray.py"
if "${CHECK}" "${BASE}" "${FIXTURE}" 2>/dev/null; then
    echo "producer source fence accepted an untracked producer file" >&2
    exit 1
fi
rm -f "${FIXTURE}/engine/src/stray.py"

# Ignored files (bytecode caches) are not producer source.
printf '__pycache__/\n' > "${FIXTURE}/.gitignore"
git -C "${FIXTURE}" add .gitignore
git -C "${FIXTURE}" commit -qm ignore
mkdir -p "${FIXTURE}/engine/src/__pycache__"
printf 'bytecode\n' > "${FIXTURE}/engine/src/__pycache__/model.pyc"
"${CHECK}" "${BASE}" "${FIXTURE}"

# Untracked files outside the producer paths do not matter.
printf 'note\n' > "${FIXTURE}/api/scratch.ts"
"${CHECK}" "${BASE}" "${FIXTURE}"

echo "firm-score source fence tests passed"
