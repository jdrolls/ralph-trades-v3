#!/usr/bin/env bash
# verify-cpu-isolation.sh — #681 acceptance harness: prove ralph-live holds >=1 core while a
# synthetic full discovery-style load pegs user.slice. Run ON dora.
#
#   ssh dora "bash ~/live/ralph-trades-v3/scripts/verify-cpu-isolation.sh"
#   ssh dora "HOGS=32 THRESHOLD=0.90 bash ~/live/ralph-trades-v3/scripts/verify-cpu-isolation.sh"
#
# It spawns HOGS busy-loops as the invoking user (→ user.slice, the throttled side), restarts
# ralph-live (passwordless via the dora sudoers rule), samples ralph-live's cgroup CPU during
# warmup, and asserts its PEAK interval reaches THRESHOLD cores. The hogs are ALWAYS reaped on
# exit (trap), even on Ctrl-C / error. Read-only except the ralph-live restart + the hogs.
#
# Interpreting the result: ralph-live's warmup is partly I/O-bound (serial bar loads), so its
# per-interval CPU is bursty — the meaningful metric is the PEAK (does it get a full core WHEN it
# demands one under contention), not the mean. With the #681 drop-ins applied (user.slice=10),
# the peak should reach ~1 core even under deep oversubscription; without them (user.slice=100,
# equal) a 12-worker peg can hold it below that.
set -euo pipefail

HOGS="${HOGS:-$(( $(nproc) * 2 ))}"   # default 2x cores → guaranteed oversubscription
INTERVALS="${INTERVALS:-6}"
STEP="${STEP:-12}"                    # seconds per sample
THRESHOLD="${THRESHOLD:-0.90}"        # cores the warmup peak must reach to PASS
LIVE_CG="${LIVE_CG:-/sys/fs/cgroup/system.slice/ralph-live.service/cpu.stat}"  # overridable for the stub-harness
USER_W="${USER_W:-/sys/fs/cgroup/user.slice/cpu.weight}"
SYS_W="${SYS_W:-/sys/fs/cgroup/system.slice/cpu.weight}"
HOG_LABEL="ralph-cpuiso-hog-$$"
HOG_PIDS=()

cleanup() { for p in "${HOG_PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; pkill -f "$HOG_LABEL" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

command -v systemctl >/dev/null || { echo "✗ no systemctl — run this ON dora, not the Mac." >&2; exit 1; }
[ -e "$LIVE_CG" ] || { echo "✗ $LIVE_CG absent — is ralph-live running / cgroup-v2 active?" >&2; exit 1; }

echo "=== #681 CPU-isolation acceptance harness ==="
echo "  user.slice cpu.weight = $(cat "$USER_W" 2>/dev/null || echo NA)  (10 = drop-ins applied, 100 = default)"
echo "  system.slice cpu.weight = $(cat "$SYS_W" 2>/dev/null || echo NA)"
echo "  cores=$(nproc)  hogs=$HOGS  intervals=$INTERVALS x ${STEP}s  pass-threshold=${THRESHOLD} cores"

# Spawn the synthetic load (user.slice). exec -a labels each for clean reaping.
for _ in $(seq 1 "$HOGS"); do
  ( exec -a "$HOG_LABEL" bash -c 'while :; do :; done' ) &
  HOG_PIDS+=("$!")
done
sleep 5
echo "  load after $HOGS hogs: $(awk '{print $1}' /proc/loadavg)"

echo "  restarting ralph-live under load..."
sudo systemctl restart ralph-live
sleep 3

read_usec() { awk '/^usage_usec/{print $2}' "$LIVE_CG" 2>/dev/null || echo 0; }
prev="$(read_usec)"; peak="0.00"
for i in $(seq 1 "$INTERVALS"); do
  sleep "$STEP"
  cur="$(read_usec)"
  cores="$(awk -v a="$prev" -v b="$cur" -v s="$STEP" 'BEGIN{printf "%.2f",(b-a)/s/1000000}')"
  gw="$(ps -eo %cpu,comm | awk '$2=="java"{print $1; exit}')"
  echo "    interval $i (${STEP}s): ralph-live=${cores} cores | load1=$(awk '{print $1}' /proc/loadavg) | java-feed=${gw:-NA}%"
  awk -v c="$cores" -v p="$peak" 'BEGIN{exit !(c>p)}' && peak="$cores"
  prev="$cur"
done

ACTIVE="$(sudo systemctl is-active ralph-live || true)"
echo "  ralph-live peak warmup = ${peak} cores | service=${ACTIVE}"

PASS=1
awk -v p="$peak" -v t="$THRESHOLD" 'BEGIN{exit !(p>=t)}' || PASS=0
[ "$ACTIVE" = "active" ] || PASS=0

if [ "$PASS" -eq 1 ]; then
  echo "✓ PASS — ralph-live held >=${THRESHOLD} cores under $HOGS-hog saturation and stayed active (#681)."
  exit 0
else
  echo "✗ FAIL — ralph-live peak ${peak} < ${THRESHOLD} cores OR service not active. If user.slice.weight=100,"
  echo "  apply the drop-ins (scripts/apply-cpu-isolation.sh) and re-run; if =10 and still failing, the"
  echo "  bottleneck is not slice CPU share (investigate feed/IBKR latency, docs/CPU_ISOLATION.md)."
  exit 1
fi
