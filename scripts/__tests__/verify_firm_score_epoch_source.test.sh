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

echo "firm-score source fence tests passed"
