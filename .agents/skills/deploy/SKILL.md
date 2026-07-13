---
name: deploy
description: Deploy ralph-trades-v3 to the ralph VPS boxes the canonical git-only way — merge to main, pull on the target box, restart the right services. USE WHEN deploy ralph, ship to dora, push to prod, restart ralph services, deploy api/dashboard/engine, deploy-api.sh, deploy-dashboard.sh, deployment parity, "did my merge take effect". NOT FOR editing strategy code or opening PRs (use the normal worktree + /FixIssue flow first — this skill deploys an already-merged main).
---

# deploy — ralph-trades-v3 → ralph-live / ralph-discovery

Repo-local skill. Deploys the **already-merged `origin/main`** to the ralph VPS boxes. Since
the dora split (#808) the workload lives on **two** boxes: `ralph-live` (money path — executor,
API, dashboard, DB, IBKR, webhook) and `ralph-discovery` (the discovery `ralph-engine`). Deploy
to whichever box(es) your change touched. This skill does **not** write code or open PRs — land
your change through the normal worktree → PR → merge flow first, then run this to push `main`
into production.

Invoke from a ralph-trades-v3 session as `ralph-trades-v3:deploy` (the `<dir>:<name>`
qualified form; from anywhere else it does not resolve — it is scoped to this repo).

---

## The one rule: deploy is git-only

**git is the single deploy plane (issue #743).** Each box reaches production code ONLY
through a committed git ref — it pulls from `git@github.com:jdrolls/ralph-trades-v3.git`
(SSH) and **Syncthing is not in the ralph code path.** Deploy by moving git refs:

> **merge to `main` → `git pull --ff-only origin main` on the target box → restart the affected services.**

Host-local files (`engine/data/`, `engine/state/*.json`, `.env`, build artifacts) are
gitignored/untracked and never propagated, so `git pull` stays clean. The primary
`~/live/ralph-trades-v3` checkout stays clean on `origin/main` — it is the deploy *source*
you pull from and the parity baseline, so all work happens in worktrees off `origin/main`,
never in the primary. (Historical: before #743, the old dora working tree was Syncthing-mirrored,
which let `backtest-faithful` reach prod untracked for days — that plane is now removed.)

---

## Procedure

### 1. Confirm main is what you intend to ship

```bash
git -C ~/live/ralph-trades-v3 fetch origin main -q
git -C ~/live/ralph-trades-v3 log origin/main --oneline -3
# Primary must be clean and ON origin/main (it is the deploy source + parity baseline):
git -C ~/live/ralph-trades-v3 status --short        # expect empty (modulo gitignored churn)
git -C ~/live/ralph-trades-v3 rev-list --left-right --count origin/main...HEAD   # expect "0 0"
```

If the primary is dirty or behind, STOP — fix the hub first (salvage real work to a branch,
reset to `origin/main`). Do not deploy from a drifting primary.

### 2. Pull main on the target box(es)

```bash
# Money-path change (executor / api / dashboard / webhook / IBKR / timers):
ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
# Discovery-engine change (strategies / learning / coordinator / scoring):
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
```

`--ff-only` guarantees the box fast-forwards to the merged commit and never creates a
divergent merge on the prod checkout. If it refuses, that box carries uncommitted/divergent
code — investigate (`ssh <box> "cd ~/live/ralph-trades-v3 && git status"`) before forcing
anything. (`ralph-live` is `ubuntu`; `ralph-discovery` is `root`; both use `~/live/ralph-trades-v3`.)

### 3. Restart the services your change touched

**Money-path services live on `ralph-live`:**

```bash
# Option A — per-service deploy scripts (kill + restart; dashboard runs `bun run build`):
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"

# Option B — user-level systemd (api + dashboard):
ssh ralph-live "systemctl --user restart ralph-api ralph-dashboard"
```

**The discovery engine lives on `ralph-discovery`** (root `--user` unit):

```bash
ssh ralph-discovery "systemctl --user restart ralph-engine"
```

**Live executor is SYSTEM-level on `ralph-live`** — `ralph-live.service` is not a `--user`
unit. The restart-only sudoers rule lets it restart passwordlessly:

```bash
ssh ralph-live "sudo systemctl restart ralph-live"
```

On `ralph-live` the `ralph-live.service` journal reads **without sudo** — `ssh ralph-live
"journalctl -u ralph-live.service -f"` works directly (no tty needed post-split).

### 4. Verify the deploy actually landed

```bash
# AUTHORITATIVE: the box's HEAD == the commit you shipped, working tree clean:
ssh ralph-live "cd ~/live/ralph-trades-v3 && git log --oneline -1 && git status --short"
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git log --oneline -1 && git status --short"
```

With each box on real git, `HEAD == origin/main` + a clean working tree **is** the proof the
new content is on disk — git is content-addressed, so a matching HEAD guarantees matching
files (no symbol-grep workaround needed; that was a relic of the frozen-git era). For a
behavioural change, additionally confirm the **running service** reflects it — restart
markers in the journal (`ssh ralph-live "journalctl -u ralph-live.service -n 150"`), or the
live behaviour itself.

---

## Deployment parity (the alarm)

A **daily** Mac launchctl job (`com.jdrolls.parity-check`, 02:00 MT → `ralph-parity-selfheal.sh`,
which calls the read-only `scripts/check-deploy-parity.sh`) hashes a canonical file set and
asserts `HEAD == origin/main` on the Mac primary and `ralph-live`. On drift it **auto-pulls**
whichever host is clean and cleanly behind, then re-verifies; Telegram fires **only** when the
auto-pull can't restore parity (issue #290, #464). (The every-30-min `check-deploy-parity-cron.sh`
STARTING/OK/FAILED wrapper was superseded 2026-06-22.)

**If a recent merge "isn't taking effect," check whether the daily run already pulled it
(and for a `🚨 [parity-selfheal]` Telegram) BEFORE re-tracing code** — the deploy plane is the
more common culprit than the merge being wrong. Full doc: `docs/DEPLOYMENT_PARITY.md`.

---

## Anti-patterns (do not)

- ❌ `rsync ... ~/live/ralph-trades-v3/ ralph-live:~/live/...` as the deploy mechanism — carries
  uncommitted/dirty state to prod and flattens directory layers. Git-only.
- ❌ Editing the primary working tree and expecting it to reach prod — it won't (Syncthing is
  off the code path now); if a change isn't committed + merged, it isn't deployed.
- ❌ Concluding "deployed" from a clean restart alone — verify the box's `HEAD == origin/main` (step 4).
- ❌ `git pull` on a box without `--ff-only` — risks a divergent merge commit on the prod checkout.
- ❌ Restarting `ralph-engine` on `ralph-live` (or api/dashboard on `ralph-discovery`) — the engine
  lives on `ralph-discovery`, the money-path services on `ralph-live`; restart on the right box.

---

## Related docs

- `docs/GIT_WORKFLOW.md` — keep the primary clean on `origin/main`; work in worktrees
- `docs/DEPLOYMENT_PARITY.md` — parity cron receipts (#290); git-state check is now authoritative
- `AGENTS.md` § Deployment — service list and the canonical git-pull deploy
