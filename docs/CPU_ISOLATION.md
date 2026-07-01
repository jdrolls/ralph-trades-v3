# CPU-Priority Isolation for the Live Executor (#681)

**Goal:** the live executor (`ralph-live`) and the IBKR market-data feed must win CPU contention
against the discovery engine (`ralph-engine`) **regardless of schedule** — closing the residual
gap that `#680`'s 08:00 ET discovery pause (issue `#621`) leaves open: an off-hours `ralph-live`
restart/warmup during a discovery peg (e.g. a 07:30 ET crash-restart) would contend for CPU and
the feed could go dark (`#621`: load 49, 8/13 instruments dark, `Error 162`). Not a money-path
event today (market closed in that window), but it becomes one when non-RTH/overnight seats
deploy (EPIC `#595`), and the protection is free when the executor is idle.

## Why slice-level CPUWeight (Option 1), not nice (Option 2) or affinity (Option 3)

The two services live in **different top-level cgroup-v2 subtrees**:

| service | unit type | cgroup path |
|---|---|---|
| `ralph-live` + IBKR java gateway (feed) + postgres | system-level | `system.slice/…` |
| `ralph-engine` (12 discovery workers) | **user**-level | `user.slice/user@<uid>.service/app.slice/ralph-engine.service` |

Under cgroup-v2 the cpu controller is **hierarchical**: a unit's `CPUWeight` (and a process's
`nice`) only arbitrate among **siblings inside the same cgroup**. Neither crosses the
`system.slice ↔ user.slice` boundary. So the only knob that makes the engine yield to the
executor+feed is the **weight at that slice boundary**.

- **Option 2 (bump engine `Nice` 5→19) — rejected.** `nice` is intra-cgroup; under cgroup-v2 it
  cannot make `app.slice`/`user.slice` yield to `system.slice`. The issue's framing ("globally
  effective under flat CFS") assumed flat CFS — but dora's cpu controller **is** delegated
  (verified), so scheduling is hierarchical, and nice is the wrong tool.
- **Option 3 (CPUAffinity/AllowedCPUs core reservation) — rejected.** Rigid: it wastes reserved
  cores when the executor is idle and hard-caps engine throughput always. Weight-based
  arbitration only bites under contention and **donates idle capacity** back.

### Live OBSERVE findings on dora (2026-06-21, why Option 1 is correct here)

- 16 cores; cgroup-v2 unified; **cpu controller enabled+delegated** at both `system.slice` and
  `user.slice` (so slice `CPUWeight` is honored — not inert).
- Both slices defaulted to `CPUWeight=100` (**equal**) — the root cause of contention: a
  12-worker discovery peg (~12.7 cores, load ~40) competes evenly with the feed.
- ralph-live's warmup gets ~1 core in its initial burst then goes **I/O-bound** (serial bar
  loads), so ralph-live's CPU *share* was never the `#621` bottleneck. What went dark was the
  **feed (java gateway) scheduling latency** under load-49 oversubscription — and the gateway is
  in `system.slice`, so raising system.slice's relative weight protects it directly.

## The fix

Two drop-ins set the boundary ratio to **system.slice : user.slice = 100 : 10**:

- `scripts/systemd/system.slice.d/50-ralph-cpu-isolation.conf` → `CPUWeight=100` (explicit; pins
  the high side so the ratio can't drift if the distro default changes — otherwise a no-op).
- `scripts/systemd/user.slice.d/50-ralph-cpu-isolation.conf` → `CPUWeight=10` (the engine side).

Under **full** CPU contention, *among the contending sibling slices at the root boundary*,
system.slice gets `100/(100+10) ≈ 91%` of the contended CPU (other active top-level slices such as
`init.scope`, and demand from other members inside `system.slice`, affect the absolute share that
`ralph-live` alone sees — this is a strong relative priority, not a hard per-service guarantee).
Otherwise idle capacity is donated back to the engine (proportional weights bite **only** under
contention → zero cost when ralph-live is quiet). Tune via the `user.slice` number (→100 = more
engine share; →1 = stronger executor priority).

## Apply / verify / revert (root on dora)

```bash
# Apply (persistent; idempotent; no service restart; validates live cpu.weight = 10/100):
ssh -t dora "sudo bash ~/live/ralph-trades-v3/scripts/apply-cpu-isolation.sh"

# Verify the #681 acceptance (DESTRUCTIVE: pegs all cores + restarts the executor — run in a
# maintenance window with market closed; refuses to run without the opt-in flag, and hard-blocks
# if there are open live positions unless ALLOW_OPEN_POSITIONS=1):
ssh ralph-live "ALLOW_PROD_STRESS=1 bash ~/live/ralph-trades-v3/scripts/verify-cpu-isolation.sh"

# Revert:
ssh -t dora "sudo rm /etc/systemd/system/{user,system}.slice.d/50-ralph-cpu-isolation.conf && sudo systemctl daemon-reload"
```

A runtime-only form (non-persistent, instantly reversible, used for the initial live check) is:
`sudo systemctl set-property --runtime user.slice CPUWeight=10`.

## Verification status

- **Applied + smoke-verified live (2026-06-21):** `set-property --runtime user.slice CPUWeight=10`
  applied (`cpu.weight=10` confirmed); ralph-live restarted+warmed cleanly 3× under the running
  engine with **no `Error 162` / crash**, ~1 core in its demand burst; the engine yielded
  gracefully (load fell as discovery wound down). The drop-ins in this PR persist that runtime
  change across reboot.
- **Deferred — clean A/B under sustained load-49 oversubscription:** not reproduced live because
  (a) ralph-live's warmup is I/O-bound (so its CPU draw is bursty, not a clean saturation
  witness) and (b) the engine's discovery load is intermittent and was below the `#621` stress
  level during the test window. `scripts/verify-cpu-isolation.sh` runs the deterministic
  synthetic-saturation acceptance test (2×cores hogs) — run it during a real pre-market discovery
  peg to confirm under production stress.

## Known drift (out of scope, noted for follow-up)

The deployed engine is a **user** unit at `~/.config/systemd/user/ralph-engine.service` (Nice=5),
while the repo carries two stale **system**-unit copies (`scripts/ralph-engine.service` and a stray
root-level `./ralph-engine.service`, which differ from each other and from the deployed user unit).
This drift was the prerequisite the issue flagged for Option 2; **Option 1 is slice-level and does
not touch the engine unit, so it sidesteps the drift entirely.** Reconciling/removing the stale
engine `.service` copies is left as a separate cleanup.
