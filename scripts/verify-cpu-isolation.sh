#!/usr/bin/env bash
# verify-cpu-isolation.sh — #681 acceptance harness: prove ralph-live holds >=1 core while a
# synthetic full discovery-style load pegs user.slice. Run ON dora.
#
#   ssh ralph-live "ALLOW_PROD_STRESS=1 bash ~/live/ralph-trades-v3/scripts/verify-cpu-isolation.sh"
#   ssh ralph-live "ALLOW_PROD_STRESS=1 HOGS=32 THRESHOLD=0.90 bash ~/live/ralph-trades-v3/scripts/verify-cpu-isolation.sh"
#
# It spawns HOGS busy-loops as the invoking user (→ user.slice, the throttled side), RESTARTS
# ralph-live (passwordless via the dora sudoers rule), samples ralph-live's cgroup CPU during
# warmup, and asserts its PEAK interval reaches THRESHOLD cores. The hogs are ALWAYS reaped on
# exit (trap), even on Ctrl-C / error. Read-only except the ralph-live restart + the hogs.
#
# ⚠️ THIS IS A DESTRUCTIVE STRESS TEST ON A MONEY HOST. It pegs every core AND restarts the live
# executor (interrupting signal generation / IBKR subscriptions / position reconciliation for the
# warmup window). It therefore REFUSES TO RUN by default and requires opt-in (Forge review #742):
#   * ALLOW_PROD_STRESS=1     — REQUIRED. Acknowledge the synthetic peg + executor restart.
#   * Open live positions     — HARD-BLOCKED (restarting the executor with an open position is the
#                               gotcha-#83 orphan-monitoring risk) unless ALLOW_OPEN_POSITIONS=1.
#   * SKIP_DB_CHECK=1         — skip the psql open-position probe (used by the stub-harness only).
# Run it in a MAINTENANCE WINDOW (market closed) — futures trade ~24/5, so there is no safe
# auto-detected window; the operator owns that judgment via the opt-in flag.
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
ALLOW_PROD_STRESS="${ALLOW_PROD_STRESS:-0}"
ALLOW_OPEN_POSITIONS="${ALLOW_OPEN_POSITIONS:-0}"
SKIP_DB_CHECK="${SKIP_DB_CHECK:-0}"
HOG_LABEL="ralph-cpuiso-hog-$$"
HOG_PIDS=()

cleanup() { for p in "${HOG_PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; pkill -f "$HOG_LABEL" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

command -v systemctl >/dev/null || { echo "✗ no systemctl — run this ON dora, not the Mac." >&2; exit 1; }
[ -e "$LIVE_CG" ] || { echo "✗ $LIVE_CG absent — is ralph-live running / cgroup-v2 active?" >&2; exit 1; }

# --- Safety gate (Forge #742 CRITICAL/HIGH): destructive stress on a money host needs opt-in. ---
if [ "$ALLOW_PROD_STRESS" != "1" ]; then
  echo "✗ REFUSING TO RUN — this pegs every core AND restarts the live executor on a money host." >&2
  echo "  Re-run in a maintenance window (market closed) with ALLOW_PROD_STRESS=1 to acknowledge." >&2
  exit 1
fi
if [ "$SKIP_DB_CHECK" != "1" ]; then
  # FAIL-CLOSED on missing psql (Forge #742 re-verify CRITICAL): the documented invocation is
  # non-interactive `ssh ralph-live "..."`, and repo gotcha #7 documents tools dropping off the
  # non-interactive SSH PATH. A `&& command -v psql` short-circuit would SKIP the open-position
  # block when psql is absent and still peg cores + restart the executor — a side door. So a
  # missing psql is a hard refusal, sharing the psql-ERR fail-closed path.
  command -v psql >/dev/null || {
    echo "✗ psql not on PATH — cannot verify open positions before restarting the executor." >&2
    echo "  Set SKIP_DB_CHECK=1 ONLY if you have confirmed no open positions another way." >&2
    exit 1; }
  OPEN="$(PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -tAc \
          'SELECT COUNT(*) FROM live_positions WHERE closed_at IS NULL' 2>/dev/null || echo ERR)"
  if [ "$OPEN" = "ERR" ]; then
    echo "✗ could not query open positions (psql failed) — refusing to restart the executor blind." >&2
    echo "  Set SKIP_DB_CHECK=1 only if you have confirmed no open positions another way." >&2
    exit 1
  fi
  if [ "$OPEN" != "0" ] && [ "$ALLOW_OPEN_POSITIONS" != "1" ]; then
    echo "✗ $OPEN OPEN live position(s) — restarting the executor risks orphaned monitoring (gotcha #83)." >&2
    echo "  Close them or set ALLOW_OPEN_POSITIONS=1 to override (only if you understand the risk)." >&2
    exit 1
  fi
  echo "  open-position check: ${OPEN} open (proceeding)"
fi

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

# Re-check the cgroup exists post-restart (its path is recreated on restart). Without this, a slow
# restart leaves read_usec reading a missing file → a false verdict (Forge #742 MED).
for _ in 1 2 3 4 5; do [ -r "$LIVE_CG" ] && break; sleep 2; done
[ -r "$LIVE_CG" ] || { echo "✗ $LIVE_CG not readable after restart — aborting (cannot measure)." >&2; exit 1; }

# Fail loud on an unreadable/empty sample rather than echoing 0 (which would fabricate a delta).
read_usec() {
  local v; v="$(awk '/^usage_usec/{print $2}' "$LIVE_CG" 2>/dev/null)"
  [ -n "$v" ] || { echo "✗ cpu.stat unreadable mid-run ($LIVE_CG) — aborting." >&2; exit 1; }
  echo "$v"
}
prev="$(read_usec)"; peak="0.00"
for i in $(seq 1 "$INTERVALS"); do
  sleep "$STEP"
  cur="$(read_usec)"
  # Guard against a non-monotonic reading (cgroup recreated mid-run) → clamp negative to 0.
  cores="$(awk -v a="$prev" -v b="$cur" -v s="$STEP" 'BEGIN{d=(b-a)/s/1000000; if(d<0)d=0; printf "%.2f",d}')"
  gw="$(ps -eo %cpu,comm | awk '$2=="java"{print $1; exit}')"
  echo "    interval $i (${STEP}s): ralph-live=${cores} cores | load1=$(awk '{print $1}' /proc/loadavg) | java-feed=${gw:-NA}%"
  if awk -v c="$cores" -v p="$peak" 'BEGIN{exit !(c>p)}'; then peak="$cores"; fi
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
