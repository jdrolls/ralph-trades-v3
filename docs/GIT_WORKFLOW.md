# Git Workflow Best Practices

Conventions for working in this repo, especially when multiple agents are operating in parallel.

> **Updated:** 2026-06-04

---

## The primary checkout is a pinned hub — never branch, edit, or deploy from it

The primary `~/live/ralph-trades-v3` checkout is a **Syncthing-mirrored deploy surface**: dora runs the files that live in this working tree. That makes it a deploy plane, not a workbench. Treat it as a **pinned hub**:

- **Keep it clean and on `origin/main`.** The primary should sit on a clean, detached `origin/main` (or `main` at `origin/main`) with zero tracked-dirty files. All work happens in **worktrees off `origin/main`** — which `/FixIssue` already does (`git worktree add … origin/main -b <type>/<N>-<desc>`). Never branch, edit, or commit in the primary checkout itself.
- **Deploy is git-only: merge to `main` → `git pull` on dora.** Never deploy by editing the primary working tree and letting Syncthing carry the uncommitted change to dora. That lands production code that is **not in git** — exactly how `backtest-faithful` mode ran untracked on dora for days (2026-06-03, #463) and how the primary silently drifted 27 commits behind with ~39 uncommitted files (2026-06-04, #443). If a change isn't committed and merged, it isn't deployed — it's drift.

**Why this is enforced, not advisory:** the working tree reaching prod via Syncthing means an uncommitted edit IS a silent production change with no review, no history, and no rollback. The continuous deploy-parity check (`scripts/check-deploy-parity.sh`, run every 30 min via `check-deploy-parity-cron.sh`) now includes a **working-tree drift detector** (#464) that Telegram-alerts when the Mac primary is dirty/behind `origin/main` **or** when dora carries uncommitted production code — turning weeks-of-silent-drift into a same-day alert. Don't route around it; if it fires, the primary or dora has un-gitted state that needs salvaging to a branch + PR.

---

## Use a worktree when sibling agents are mid-flight

When tackling an audit issue (or any branch work) while other agents are simultaneously working on the same checkout, **spawn the agent in an isolated git worktree**.

### Pre-flight detection (mandatory before any branch op)

Before `git checkout -b`, `git reset`, `git rebase`, `git branch -d`, or any other branch-level operation, run this check first:

```bash
git branch -a | grep -E 'worktree-agent-|isolation/' | head
```

If matches exist, another agent is active in this repo. Pivot to your own worktree before doing anything that mutates `.git/HEAD` or branch refs:

```bash
git worktree add ../$(basename $PWD)-issue<N> -b <type>/<N>-<description> origin/main
cd ../$(basename $PWD)-issue<N>
```

`origin/main` is the right base — branching off the main checkout's `HEAD` is unsafe because a sibling agent's `checkout` may have moved it since you last looked. Hit this 2026-04-27 on issue #41: started a session on `fix/21-api-auth-bearer` (stale uncommitted changes from a prior session) with four `worktree-agent-*` branches active; without the pre-flight check, a `git checkout -b` would have either cross-contaminated branches or clobbered another agent's WIP. Running the grep + worktree-add catches this in seconds.

### When this rule applies

- Any time you delegate work via the `Agent` tool and another agent is already running against this repo
- Audit-issue sweeps where multiple `fix/<issue>-*` branches are open at once
- Any session where `git branch -a` shows other `worktree-agent-*` branches
- Any session where `git status` shows uncommitted changes you didn't make — they likely belong to a sibling agent's branch

### How

When invoking the `Agent` tool, pass `isolation: "worktree"`:

```
Agent({
  description: "Fix audit issue #N",
  prompt: "...",
  isolation: "worktree"
})
```

The harness creates a temporary git worktree, runs the agent in isolation, and returns the path + branch when done. If the agent makes no changes the worktree is auto-cleaned up.

### Why this matters

A shared checkout cross-contaminates branches when multiple agents commit to it concurrently:

- **2026-04-27 incident.** Four parallel agents were fixing dashboard-audit issues #22–#25 in the same checkout. PR #48 (intended for #22 only) ended up bundling an unrelated CORS commit (`870e040`) authored by the sibling agent on `fix/24-cors-origin-allowlist`. Mid-session `git status` also showed `HEAD` had switched from the working branch to `fix/23-sql-injection`. The PR still merged cleanly — the bundled commit happened to be a correct, scoped fix — but the bundling was *accidental*, not intentional.
- The same conditions can produce the inverse: a partial commit landing on the wrong branch, a stale rebase target, or a lost edit.

---

## Pre-merge checklist

Before merging any PR, run these three checks:

```bash
gh pr view <N> --json commits,mergeStateStatus,mergeable
gh pr diff <N>
git log origin/main..origin/<branch> --oneline
```

If commits appear that you didn't author, decide before merging:

- **Keep them?** Update the PR title/body so the bundled fix's issue auto-closes (`Closes #X`).
- **Drop them?** `git rebase -i origin/main` on the branch and force-push, OR open a fresh branch off `origin/main` and cherry-pick only the commits you want.

---

## Push hygiene

- **Rebase onto `origin/main` immediately before opening the PR.** During audit sweeps `origin/main` moves fast, and a branch created off a stale base produces a noisy PR diff that includes file changes already on main (or, worse, *re-introduces* lines that another PR removed). Run `git fetch origin main && git rebase origin/main` right before `gh pr create`. If you're already past `gh pr create` and discover drift, rebase + `git push --force-with-lease`. Hit this 2026-04-27 on PR #63 — origin/main had advanced 2 commits (#59 bearer-auth, #60 hardening) between worktree creation and PR open; the pre-rebase PR diff falsely showed `.env.example`, `api/src/index.ts`, and `scripts/install-api-internal-secret.sh` as part of the change.
- Always create the PR immediately after the first push so the diff on GitHub matches your local state.
- Before a follow-up push, `git pull --rebase origin <branch>` to absorb anything a sibling agent may have pushed to the same branch.
- For pushes to `main` (e.g., a quick docs commit), `git pull --rebase origin main` first — `origin/main` moves quickly during audit sweeps.

---

## Commit messages

- Reference the issue in the subject (`fix(api): /api/health alias (#22)`).
- Use `Closes #N` in the body for any issue the commit fully resolves — GitHub auto-closes on merge.
- For squash-merged PRs, the **PR title and body** become the commit — make sure the body lists every issue closed (e.g., `Closes #22, #24` when commits were bundled).

---

## See also

- [`AGENTS.md`](../AGENTS.md) — AI agent entry point
- [`docs/RUNBOOK.md`](RUNBOOK.md) — operations playbook (deploy procedures)
- [`CLAUDE.md`](../CLAUDE.md) — Gotcha #6 (rsync `--exclude '.env'`) and other deploy hazards
