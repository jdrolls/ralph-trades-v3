#!/usr/bin/env bash
#
# install_stats_refresh_timer.sh — installs the ralph-stats-refresh systemd
# user units that refresh `runs_stats_cache` every 5 minutes (issue #168).
#
# Idempotent: safe to rerun. Reloads the user daemon, enables and starts the
# timer, and runs the service once so the MV is fresh before the next tick.
#
# Run on dora (the VPS where the API and engine live):
#   bash engine/scripts/install_stats_refresh_timer.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SOURCE_DIR="${REPO_ROOT}/scripts"
TARGET_DIR="${HOME}/.config/systemd/user"

if [[ ! -f "${SOURCE_DIR}/ralph-stats-refresh.service" ]]; then
  echo "ERROR: ${SOURCE_DIR}/ralph-stats-refresh.service not found" >&2
  exit 1
fi
if [[ ! -f "${SOURCE_DIR}/ralph-stats-refresh.timer" ]]; then
  echo "ERROR: ${SOURCE_DIR}/ralph-stats-refresh.timer not found" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}"
install -m 0644 "${SOURCE_DIR}/ralph-stats-refresh.service" "${TARGET_DIR}/"
install -m 0644 "${SOURCE_DIR}/ralph-stats-refresh.timer"   "${TARGET_DIR}/"

systemctl --user daemon-reload
systemctl --user enable --now ralph-stats-refresh.timer

# Run once immediately so the view is current and any failure surfaces now,
# not five minutes from now.
systemctl --user start ralph-stats-refresh.service || {
  echo "WARN: initial refresh failed — check 'journalctl --user -u ralph-stats-refresh'" >&2
}

systemctl --user list-timers ralph-stats-refresh.timer --no-pager
