#!/usr/bin/env bash
# apply-cpu-isolation.sh — install the #681 CPU-priority isolation drop-ins on dora.
#
# Installs the persistent systemd slice drop-ins (system.slice CPUWeight=100, user.slice
# CPUWeight=10) so the live executor + IBKR feed (system.slice) win CPU contention against the
# discovery engine (user.slice) regardless of schedule — the residual gap #680's 08:00 ET pause
# leaves open (an off-hours ralph-live restart during a discovery peg). See docs/CPU_ISOLATION.md.
#
# MUST be run as root ON dora (writes /etc/systemd/system, runs daemon-reload). It is idempotent
# and instantly reversible (see the bottom of this file / docs). It does NOT restart any service.
#
#   ssh -t dora "sudo bash ~/live/ralph-trades-v3/scripts/apply-cpu-isolation.sh"
#
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "✗ must run as root (writes /etc/systemd/system + daemon-reload). Re-run: sudo bash $0" >&2
  exit 1
fi

# Locate the repo's drop-in sources relative to this script (resolves through symlinks/cwd).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$SCRIPT_DIR/systemd"
USER_SRC="$SRC_DIR/user.slice.d/50-ralph-cpu-isolation.conf"
SYS_SRC="$SRC_DIR/system.slice.d/50-ralph-cpu-isolation.conf"

for f in "$USER_SRC" "$SYS_SRC"; do
  [ -f "$f" ] || { echo "✗ missing source drop-in: $f" >&2; exit 1; }
done

# cgroup-v2 + delegated cpu controller is a hard precondition — without it slice CPUWeight is
# inert and this whole approach is wrong (Option 2/3 territory). Fail loud rather than silently
# install a no-op.
if [ ! -e /sys/fs/cgroup/cgroup.controllers ]; then
  echo "✗ /sys/fs/cgroup/cgroup.controllers absent — host is not cgroup-v2 unified. Aborting." >&2
  exit 1
fi
# What makes system.slice and user.slice ARBITRATE by cpu.weight at the root is `cpu` in the ROOT
# subtree_control (authoritative); each slice's own cgroup.controllers should then also list it.
# Check both (Forge #742 MED). The post-apply live cpu.weight read below is the final proof.
if ! grep -qw cpu /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null; then
  echo "✗ root /sys/fs/cgroup/cgroup.subtree_control lacks 'cpu' — sibling slice CPUWeight is inert." >&2
  echo "  Enable it (echo '+cpu' > /sys/fs/cgroup/cgroup.subtree_control) before relying on this. Aborting." >&2
  exit 1
fi
if ! grep -qw cpu /sys/fs/cgroup/system.slice/cgroup.controllers 2>/dev/null \
   || ! grep -qw cpu /sys/fs/cgroup/user.slice/cgroup.controllers 2>/dev/null; then
  echo "✗ cpu controller NOT available in system.slice and/or user.slice — slice CPUWeight would" >&2
  echo "  be inert. Check the parent cgroup.subtree_control. Aborting (do not install a no-op)." >&2
  exit 1
fi

install -d -m 0755 /etc/systemd/system/user.slice.d /etc/systemd/system/system.slice.d
install -m 0644 "$USER_SRC" /etc/systemd/system/user.slice.d/50-ralph-cpu-isolation.conf
install -m 0644 "$SYS_SRC"  /etc/systemd/system/system.slice.d/50-ralph-cpu-isolation.conf
echo "✓ installed drop-ins under /etc/systemd/system/{user,system}.slice.d/"

systemctl daemon-reload
echo "✓ daemon-reload done"

# Verify the LIVE cgroup weights reflect the install (daemon-reload applies slice props to the
# running cgroup). Assert, don't assume.
UW="$(cat /sys/fs/cgroup/user.slice/cpu.weight)"
SW="$(cat /sys/fs/cgroup/system.slice/cpu.weight)"
echo "  live weights → user.slice=$UW  system.slice=$SW  (expected 10 / 100)"
if [ "$UW" != "10" ] || [ "$SW" != "100" ]; then
  echo "✗ live cpu.weight did not match expected (10/100). Investigate before relying on it." >&2
  exit 1
fi
echo "✓ CPU isolation applied and verified (user.slice=10, system.slice=100)."
echo
echo "Next: run scripts/verify-cpu-isolation.sh during a real/synthetic discovery peg to confirm"
echo "ralph-live holds >=1 core under load (issue #681 acceptance)."
echo
echo "Revert: rm /etc/systemd/system/{user,system}.slice.d/50-ralph-cpu-isolation.conf && systemctl daemon-reload"
