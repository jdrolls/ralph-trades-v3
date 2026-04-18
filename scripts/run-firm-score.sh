#!/bin/bash
# CPU-polite wrapper around firm_score_worker.py.
# Used by ralph-firm-score.service. Takes all args through.
#
# Runs at nice=15 + ionice class 3 (idle) so the scorer only gets CPU/IO
# when discovery workers and the live executor are idle. This matters
# because the scorer shares the 16-core VPS with 12 discovery workers.

set -euo pipefail

REPO="/home/administrator/live/ralph-trades-v3"
PYTHON="${REPO}/engine/.venv/bin/python"
SCRIPT="${REPO}/scripts/firm_score_worker.py"
LOCKFILE="/tmp/ralph-firm-score.lock"

# If a backfill (or another scorer) is already running, skip this invocation.
# flock -n: non-blocking; exits immediately if someone else holds the lock.
# Used so the nightly timer doesn't collide with a long-running tmux backfill.
exec 9>"${LOCKFILE}"
if ! flock -n 9; then
    echo "[$(date -u +%FT%TZ)] firm-score: another run holds ${LOCKFILE}, skipping"
    exit 0
fi

# Defense in depth: also reject if a firm_score_worker.py is already running
# under a different lock (e.g. a backfill kicked off before lockfile was added).
if pgrep -f 'firm_score_worker\.py' > /dev/null; then
    echo "[$(date -u +%FT%TZ)] firm-score: pgrep found running worker, skipping"
    exit 0
fi

cd "${REPO}/engine"

exec nice -n 15 ionice -c 3 "${PYTHON}" "${SCRIPT}" "$@"
