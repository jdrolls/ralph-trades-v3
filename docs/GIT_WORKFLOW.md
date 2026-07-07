# Git Workflow Best Practices

Conventions for working in this repo, especially when multiple agents are operating in parallel.

> **Updated:** 2026-07-07

---

## git is the single deploy plane — keep the primary clean, work in worktrees

**git is the only way code reaches the VPS boxes (issues #743, #863).** ralph-live and ralph-discovery each pull production code directly from `git@github.com:jdrolls/ralph-trades-v3.git` (SSH) and **Syncthing is not in the ralph code path.** ralph-discovery does **not** receive code through dora-legacy, ralph-live, rsync, or any relay; its checkout has its own GitHub deploy key and fetches `origin/main` itself. The canonical deploy is:

> **merge to `main` → `git pull --ff-only origin main` on each affected VPS → restart the affected services.**

The primary `~/live/ralph-trades-v3` checkout is therefore the deploy *source* and the parity baseline — not a workbench. Treat it as a pinned hub:

- **Keep it clean and on `origin/main`.** The primary should sit on a clean `main` at `origin/main` with zero tracked-dirty files. All work happens in **worktrees off `origin/main`** — which `/FixIssue` already does (`git worktree add … origin/main -b <type>/<N>-<desc>`). Never branch, edit, or commit in the primary checkout itself; an uncommitted edit in the primary does **not** deploy (Syncthing no longer carries it), it just makes the primary drift off its baseline. If a change isn't committed and merged, it isn't deployed.
- **Host-local files stay host-local.** `engine/data/` (self-generated parquets), `engine/state/*.json` (runtime), `.env`, and build artifacts are gitignored/untracked and never propagated — so `git pull` on each VPS stays perfectly clean.

**Why keep it clean (enforced, not advisory):** the deploy-parity check (`scripts/check-deploy-parity.sh`) asserts **git state** on the Mac primary plus ralph-live and ralph-discovery — each must be 0 tracked-dirty AND `HEAD == origin/main` — and Telegram-alerts on drift (#464). With both VPS boxes on direct GitHub pulls, this git-state check is the **authoritative** parity signal: a matching HEAD on a clean tree guarantees matching content. Don't route around it; if it fires, the named host has un-gitted state or missed a pull that needs correcting through git.

> **History:** before #743, dora's working tree was Syncthing-mirrored, so an uncommitted edit WAS a silent, un-gitted production change — that is how `backtest-faithful` mode ran untracked on dora for days (2026-06-03, #463) and how the primary drifted 27 commits behind with ~39 uncommitted files (2026-06-04, #443). #743 removed Syncthing from the code path, closing that bypass class.

---

## Deploy auth — repo-scoped read-only deploy keys (issue #746)

Both VPS boxes reach `origin` over SSH using a **read-only, repo-scoped GitHub deploy key** — **not** the broad personal `jdrolls` key. A deploy key can only read/write the one repo it is attached to (and here write is disabled), so a compromise of either host collapses to "read `ralph-trades-v3`" instead of "write to every repo the `jdrolls` account can touch." This is the least-privilege posture for a real-money host that only needs to `git pull` one repo.

**Current state (verified 2026-07-07):**

| Host | Key file | GitHub deploy key | Access |
|------|----------|-------------------|--------|
| ralph-live (dora) | `~/.ssh/id_ed25519` (comment `ralph-live`) | `ralph-live (deploy plane #743)` | read-only |
| ralph-discovery | `~/.ssh/id_ed25519` (comment `ralph-discovery`) | `ralph-discovery (deploy plane #743)` | read-only |

- ralph-discovery is a first-class deploy target, not a downstream mirror: `origin` is `git@github.com:jdrolls/ralph-trades-v3.git`, `git fetch origin main` resolves GitHub `origin/main` directly, and deploy waits only on the normal remote `main` ref being advanced.
- Each host carries **only** its deploy keypair as `~/.ssh/id_ed25519[.pub]` — the broad personal `jdrolls` key was **removed**, and no `ssh-agent` runs. So there is nothing for git to fall back to: the deploy key is the only identity available, which is a stronger guarantee than merely pinning it.
- `~/.ssh/config` additionally pins `github.com` to that key with `IdentitiesOnly yes`, so even if a personal key is ever dropped into `~/.ssh/` later, git will still only offer the deploy key:

  ```
  Host github.com
      HostName github.com
      User git
      IdentityFile ~/.ssh/id_ed25519
      IdentitiesOnly yes
  ```

- `authorized_keys` on each host governs **inbound** SSH (operator/Mac access) and is unrelated to this **outbound** git auth.

**Verify the deploy-key path works (read-only, repo-scoped):**

```bash
# Confirms auth is the REPO (deploy key), not a USER (personal key):
ssh <host> 'ssh -T git@github.com'
#   → "Hi jdrolls/ralph-trades-v3! You've successfully authenticated…"   (deploy key ✓)
#     (a personal key would say "Hi jdrolls!" instead)

# End-to-end fetch using only the deploy key:
ssh <host> 'cd ~/live/ralph-trades-v3 && git fetch --ff-only origin main'
```

**Rollback (re-point to a personal key if the deploy key must be revoked):** on the affected host, drop a personal key at `~/.ssh/id_personal`, then either delete `~/.ssh/config` (falls back to default key discovery) **or** re-point it in one line:

```bash
# One-liner rollback: point github.com at a personal key instead of the deploy key
printf 'Host github.com\n    HostName github.com\n    User git\n    IdentityFile ~/.ssh/id_personal\n    IdentitiesOnly yes\n' > ~/.ssh/config
```

Then confirm with `ssh <host> 'ssh -T git@github.com'` (now shows `Hi jdrolls!`) and a `git fetch`. The GitHub-side deploy keys live at **repo Settings → Deploy keys** (`gh api repos/jdrolls/ralph-trades-v3/keys`); revoke a key there to cut a host off entirely.

---

## Worktree location standard

`/FixIssue` and agent worktrees live **outside the repo and outside `~/live`** — at `~/ralph-worktrees/<branch>` — so they never pollute the primary's `git status` or any sync surface:

```bash
git worktree add ~/ralph-worktrees/<N>-<desc> -b <type>/<N>-<desc> origin/main
```

Do **not** create worktrees inside the repo (`.claude/worktrees/…`) or as `~/live/ralph-trades-v3-<x>` siblings — both land under `~/live`, which is still Syncthing-mirrored to jarvis (backup) and would carry worktree churn into the sync mesh. Clean up finished worktrees with `git worktree remove <path>` (add `--force` if locked).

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
