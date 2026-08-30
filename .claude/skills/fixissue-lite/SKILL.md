---
name: fixissue-lite
description: Repo-scoped issue-fix discipline for cloud sessions — worktree/branch rules, review routing, PR flow, gotcha checks. USE WHEN fixing a GitHub issue, implementing a fix, opening a PR from a cloud session. NOT FOR deploying (use the deploy skill) or work requiring VPS/tailnet access.
---

# fixissue-lite — cloud-session fix discipline

Repo-scoped, slimmed fix-discipline for Claude Code **cloud sessions** on `ralph-trades-v3`.
Cloud sessions load repo-committed `.claude/skills/` but not any user-scope private skill, so
this file carries the house rules that keep a fix safe and reviewable. This is **discipline +
routing only** — not the full fix pipeline (no verifier fan-out, no deploy chaining).

Ralph is real-money trading code. Follow every section below on any non-trivial fix.

---

## 1. Branch / worktree rules

- Branch off **`origin/main`**, never off a stale local `HEAD`. `git fetch origin main` first.
- In a **cloud session, a plain branch is fine** — the sandbox is already isolated, so you do
  not need a separate git worktree (worktrees exist to protect the shared Mac primary checkout,
  which the cloud sandbox is not).
- **Never commit to `main` directly.** All work lands through a branch → PR.
- **Stage only the files you intended to change** — enumerate them and `git add` each. Never
  `git add -A` / `git commit -a`; a stray auto-staged file poisons a `Closes #N` commit.

_Source: `docs/GIT_WORKFLOW.md` ("git is the single deploy plane — keep the primary clean, work in worktrees"; "Worktree location standard") + `CLAUDE.md` (multi-agent pre-flight worktree check, pre-commit staged-file guard)._

---

## 2. Before writing code

- **Grep `docs/GOTCHAS.md` for the subsystem you are touching** (NT / Rithmic / CrossTrade /
  IBKR / dashboard / cron) before editing it. The full catalog is 87+ entries grouped by
  subsystem; a condensed blast-radius subset is inline in `CLAUDE.md`.
- **Read `AGENTS.md`** for architecture and common tasks — it is the authoritative entry point.
- **Any DB query touching runs / bandits / optimizer_state MUST filter by
  `optimization_mode` / `mode`** (gotcha #12) — a missing filter has looped workers forever.
- **Any shell script uses `EXIT_CODE=0; cmd || EXIT_CODE=$?`** to capture exits (gotcha #81) —
  under `set -euo pipefail`, `cmd; EXIT_CODE=$?` silently aborts before the capture line.

_Source: `CLAUDE.md` ("Critical Gotchas (Inline)" #12, #81; "Documentation Index") + `docs/GOTCHAS.md` + `AGENTS.md`._

---

## 3. PR flow + review routing

Run these **in order** on every non-trivial PR (Ralph is real-money code, so this is nearly all PRs):

1. **Independent review gate:** run dora's fail-closed `ReviewGate` with the actual builder vendor family. It supplies the complete `ReviewBundle` diff to Cato outside the builder's family; inline GitHub comments are optional presentation, not the gate.
2. **`/security-review` additionally** for credentials, auth/bearer middleware, SQL/DB queries, order-execution or risk paths, webhook/CrossTrade payloads, deploy/hook changes, or untrusted-input parsing.
3. **Never merge with failing checks or an unverified review artifact.** Put `Closes #N` in the PR body only when it is the issue's owning repository.
4. **Open the PR early** so work survives, then iterate review findings on the branch.

_Source: `CLAUDE.md` ("PR Review Routing" — independent audit and separate security gate) + this repo's FixIssue entry contract (open PR early, issue linkage)._

---

## 4. What a cloud session must NOT attempt

- **No deploys.** Code reaches the VPS boxes only via `git pull` after merge — a cloud session
  cannot and must not deploy. Deploy is a separate, already-merged-`main` operation.
- **No VPS SSH, no production DB access, no tailnet hostnames.** GitHub never connects to a
  Ralph box; the deploy path is Mac-mediated (`workflow_dispatch → approval → tag → Mac poller`).
- If a fix genuinely **needs on-box verification** (live executor, real DB state, market data),
  do NOT fake it — add a **`## Needs on-box verification`** heading to the PR body describing
  exactly what an operator must run on the box after merge.

_Source: `ralph-trades-v3:deploy` skill (deploys already-merged `main`, git-only) + `docs/REMOTE_DEV.md` (phone → workflow_dispatch → approval → tag → Mac launchd poller; GitHub holds no SSH key / tailnet credential / box hostname)._

---

## 5. Verification discipline

- **Ship evidence, not adjectives.** Tests that pass, or a reproduction (before/after output),
  belong in the PR body. **"Should work" is not evidence.**
- Exercise the **real artifact / consumer path**, not a nearby proxy — a static presence check
  is not a behavior check.
- If the change is shell-, cron-, or migration-shaped and can only be fully proven on a box,
  prove what you can locally and defer the rest under `## Needs on-box verification` (§4).

_Source: `CLAUDE.md` ("Verify before claiming success — evidence required") + `AGENTS.md` (verification expectations)._

---

## Reminders

- **Keep this skill lean** (<~150 lines). Skills load descriptions at session start and full
  content on invocation — a bloated skill taxes every cloud session.
- The deploy skill is scoped **`ralph-trades-v3:deploy`** — reference it by that name.
