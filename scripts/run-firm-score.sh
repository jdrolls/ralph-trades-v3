#!/bin/bash
# CPU-polite wrapper around firm_score_worker.py.
# Used by ralph-firm-score.service. Takes all args through.
#
# Runs at nice=15 + ionice class 3 (idle) so the scorer only gets CPU/IO
# when discovery workers and the live executor are idle. This matters
# because the scorer shares the 16-core VPS with 12 discovery workers.

set -euo pipefail

# Derive REPO from this script's own location so the wrapper is portable across
# hosts/users (issue #822). The hardcoded /home/administrator path — the old
# dora-legacy user — made `cd "${REPO}/engine"` fail under `set -e` every night
# on ralph-discovery (which runs as root at /root/live/ralph-trades-v3),
# silently killing the nightly firm-scoring chain since ~2026-06-09.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${REPO}/engine/.venv/bin/python"
SCRIPT="${REPO}/scripts/firm_score_worker.py"

# Parse --shard from args (if present) to choose lockfile + skip pgrep.
# With --shard, we EXPECT parallel siblings; without, we don't.
SHARD_VAL=""
for arg in "$@"; do
    case "${SHARD_VAL}" in
        expect) SHARD_VAL="$(echo "$arg" | tr '/' '_')"; break ;;
    esac
    case "$arg" in
        --shard) SHARD_VAL="expect" ;;
        --shard=*) SHARD_VAL="$(echo "${arg#--shard=}" | tr '/' '_')"; break ;;
    esac
done
[ "${SHARD_VAL}" = "expect" ] && SHARD_VAL=""  # bad CLI — fall through to single-scorer lock

if [ -n "${SHARD_VAL}" ]; then
    LOCKFILE="/tmp/ralph-firm-score-shard-${SHARD_VAL}.lock"
else
    LOCKFILE="/tmp/ralph-firm-score.lock"
fi

# If a backfill (or another scorer) is already running this shard, skip.
exec 9>"${LOCKFILE}"
if ! flock -n 9; then
    echo "[$(date -u +%FT%TZ)] firm-score: another run holds ${LOCKFILE}, skipping"
    exit 0
fi

# Defense in depth: reject if a single-scorer is already running (no shard mode).
# Skipped when we're a shard, since parallel shards should coexist.
if [ -z "${SHARD_VAL}" ] && pgrep -f 'firm_score_worker\.py' > /dev/null; then
    echo "[$(date -u +%FT%TZ)] firm-score: pgrep found running worker, skipping"
    exit 0
fi

cd "${REPO}/engine"

exec nice -n 15 ionice -c 3 "${PYTHON}" "${SCRIPT}" "$@"
