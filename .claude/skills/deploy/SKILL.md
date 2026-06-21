---
name: deploy
description: Deploy ralph-trades-v3 to the dora VPS the canonical git-only way — merge to main, pull on dora, restart the right services. USE WHEN deploy ralph, ship to dora, push to prod, restart ralph services, deploy api/dashboard/engine, deploy-api.sh, deploy-dashboard.sh, deployment parity, "did my merge take effect". NOT FOR editing strategy code or opening PRs (use the normal worktree + /FixIssue flow first — this skill deploys an already-merged main).
---

# deploy — ralph-trades-v3 → dora

Repo-local skill. Deploys the **already-merged `origin/main`** to the dora VPS. It does
**not** write code or open PRs — land your change through the normal worktree → PR → merge
flow first, then run this to push `main` into production.

Invoke from a ralph-trades-v3 session as `ralph-trades-v3:deploy` (the `<dir>:<name>`
qualified form; from anywhere else it does not resolve — it is scoped to this repo).

---

## The one rule: deploy is git-only

**git is the single deploy plane for dora (issue #743).** dora reaches production code ONLY
through a committed git ref — it pulls from `git@github.com:jdrolls/ralph-trades-v3.git`
(SSH) and **Syncthing is not in the ralph code path.** Deploy by moving git refs:

> **merge to `main` → `git pull --ff-only origin main` on dora → restart the affected services.**

Host-local files (`engine/data/`, `engine/state/*.json`, `.env`, build artifacts) are
gitignored/untracked and never propagated, so `git pull` stays clean. The primary
`~/live/ralph-trades-v3` checkout stays clean on `origin/main` — it is the deploy *source*
you pull from and the parity baseline, so all work happens in worktrees off `origin/main`,
never in the primary. (Historical: before #743, dora's working tree was Syncthing-mirrored,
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

### 2. Pull main on dora

```bash
ssh dora "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
```

`--ff-only` guarantees dora fast-forwards to the merged commit and never creates a
divergent merge on the prod checkout. If it refuses, dora carries uncommitted/divergent
code — investigate (`ssh dora "cd ~/live/ralph-trades-v3 && git status"`) before forcing
anything.

### 3. Restart the services your change touched

```bash
# Option A — per-service deploy scripts (kill + restart; dashboard runs `bun run build`):
ssh dora "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
ssh dora "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"

# Option B — user-level systemd (engine + api + dashboard together):
ssh dora "systemctl --user restart ralph-engine ralph-api ralph-dashboard"
```

**Live executor is SYSTEM-level** — `ralph-live.service` is not a `--user` unit. The
restart-only sudoers rule lets it restart passwordlessly:

```bash
ssh dora "sudo systemctl restart ralph-live"
```

`status` / `journalctl` for `ralph-live` still need a tty — `ssh dora`, then
`journalctl -u ralph-live -f`.

### 4. Verify the deploy actually landed

```bash
# AUTHORITATIVE: dora's HEAD == the commit you shipped, working tree clean:
ssh dora "cd ~/live/ralph-trades-v3 && git log --oneline -1 && git status --short"
```

With dora on real git, `HEAD == origin/main` + a clean working tree **is** the proof the
new content is on disk — git is content-addressed, so a matching HEAD guarantees matching
files (no symbol-grep workaround needed; that was a relic of the frozen-git era). For a
behavioural change, additionally confirm the **running service** reflects it — restart
markers in the journal (`journalctl -u ralph-live -n 150`), or the live behaviour itself.

---

## Deployment parity (the alarm)

A Mac launchctl job (`scripts/check-deploy-parity-cron.sh`, every 30 min) hashes a canonical
file set on both sides and posts to Telegram (STARTING / OK / FAILED), and drift-alerts when
the Mac primary is dirty/behind or dora carries uncommitted code (issue #290, #464).

**If a recent merge "isn't taking effect," check for a `🚨 [parity-check] FAILED` Telegram
message BEFORE re-tracing code** — the deploy plane is the more common culprit than the merge
being wrong. Full doc: `docs/DEPLOYMENT_PARITY.md`.

---

## Anti-patterns (do not)

- ❌ `rsync ... ~/live/ralph-trades-v3/ dora:~/live/...` as the deploy mechanism — carries
  uncommitted/dirty state to prod and flattens directory layers. Git-only.
- ❌ Editing the primary working tree and expecting it to reach prod — it won't (Syncthing is
  off the code path now); if a change isn't committed + merged, it isn't deployed.
- ❌ Concluding "deployed" from a clean restart alone — verify `dora HEAD == origin/main` (step 4).
- ❌ `git pull` on dora without `--ff-only` — risks a divergent merge commit on the prod checkout.

---

## Related docs

- `docs/GIT_WORKFLOW.md` — keep the primary clean on `origin/main`; work in worktrees
- `docs/DEPLOYMENT_PARITY.md` — parity cron receipts (#290); git-state check is now authoritative
- `CLAUDE.md` § Deployment — service list and the canonical git-pull deploy
