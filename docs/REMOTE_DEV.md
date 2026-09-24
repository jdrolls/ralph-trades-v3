# Remote deploy promotion

## Current deployment posture

GitHub Actions is disabled for this repository. The former `promote-deploy.yml` workflow has been removed, so Actions cannot create deploy tags or initiate a deployment, and there is no Actions environment approval.

No tag-triggered Mac deployment service is installed or supplied by this repository. The private-repository ruleset request returned HTTP 403, so this document does not assert that a tag ruleset exists.

The `com.ralph.deploy-poller` LaunchAgent was checked on the Mac and was already absent from both the user launchd domain and `~/Library/LaunchAgents/`. If another Mac or a restored backup still has the old agent, unload it before using that checkout: `launchctl bootout gui/$(id -u)/com.ralph.deploy-poller`. Remove its installed `~/Library/LaunchAgents/com.ralph.deploy-poller.plist` only after confirming it is unloaded. Any queued `deploy/queue/*` tags or prior retry state under `~/.ralph/deploy-poller/` are historical and must not be treated as deployment approval; inspect them manually before deciding whether to deploy with the operator scripts.

Manual deployment rails remain, including `scripts/autodeploy.sh` and the other existing manual deploy scripts. They are operator-invoked; Actions and tags do not trigger them.

`scripts/autodeploy.sh` still fails closed on its CrossTrade/orders flat-probes. A requested restart can remain gated with exit `42` until those probes are wired; operators must inspect that result rather than treating it as a completed deployment.

Removing the workflows also removes hosted CI, the scheduled dependency audit, and the campaign and canary checks. Install the tracked local guard with `bun scripts/install-git-hooks.ts`. The installer atomically places a stable, executable managed copy directly at `pre-push` in the effective Git hooks directory, so it remains valid if a linked worktree is deleted. It preserves `core.hooksPath` and other hooks, and refuses to replace an unrelated `pre-push` hook. Its pre-push hook checks only for whitespace errors in the outgoing diff and for forbidden `.github/workflows/*.yml` or `.yaml` files; it does not run tests, installs, or deploy commands. New remote branches fail closed when local `origin/main` is unavailable for the merge-base check; fetch `origin/main` before pushing if it is missing. Under the PAI Algorithm, choose and run the task-specific acceptance commands relevant to the change manually before pushing.

Rerun `bun scripts/install-git-hooks.ts` in each clone after updating the tracked guard so the installed managed copy stays current.

## Local verification guidance

- **Engine lock/import/contracts:** run `python3 scripts/check_engine_lock.py` and `python3 scripts/check_engine_lock.py --dev`; after installing the locked environment, run `python3 scripts/check_engine_imports.py` and the focused `engine` contract tests affected by the change.
- **API:** `cd api && bun test`.
- **Dashboard:** `cd dashboard && bun run typecheck && bun test`.
- **Dependency changes:** after frozen-lockfile installs, run `bun scripts/ci/dependency-audit.ts bun --cwd api` and/or `bun scripts/ci/dependency-audit.ts bun --cwd dashboard` for the affected package.

These are area-specific checks, not a blanket suite. On-box deploy verification remains an operator responsibility for manual deployments.

## Codex cloud environment

OpenAI Codex cloud tasks (chatgpt.com/codex + the ChatGPT mobile app) run this repo in an isolated container: the **setup script runs with internet ON**, then the **agent phase runs with internet OFF by default** (configurable allowlist) and secrets stripped. Codex auto-reads `AGENTS.md` (root + nested, 32 KiB combined cap, nearest-file-wins) and its GitHub code-review feature applies the root `## Review guidelines` section — which is why that section is pinned near the top of `AGENTS.md` (this file is over 32 KiB).

**This is additive review capacity, never a replacement.** Merge eligibility comes from deterministic acceptance checks plus dora's complete-diff independent cross-vendor review gate; Ralph money-path and other high-blast changes additionally require the dedicated security review. Codex comments/reviews and post-merge audits are optional presentation and defense-in-depth. Codex has no tailnet/SSH from the agent phase — never write tasks that expect VPS access.

### Operator setup (Codex UI, one-time)

1. **Connect the repo** — in Codex settings, connect the GitHub repo `jdrolls/ralph-trades-v3` and **create an environment** for it.
2. **Setup script** — set the environment's setup script to `scripts/cloud-env-setup.sh` (the shared cloud-env bootstrap; provided by the sibling Claude Code cloud-env issue — this environment reuses it, it is not defined here).
3. **Agent internet** — choose the **"Common dependencies"** preset for the agent phase. Do not open a broad allowlist.
4. **Secrets** — configure **none**. This repo needs no secrets in the Codex container, and production credentials must **NEVER** be added there (the agent phase strips secrets anyway; adding prod creds only creates leak surface).
5. **Automatic PR reviews** — enable automatic PR reviews in Codex settings. The manual path is a PR comment: `@codex review` (or `@codex <instruction>` for a targeted pass).

### Usage note

The local `codex` CLI and Codex cloud share **one 5-hour usage window** — heavy local codex use draws down the same budget cloud reviews use, and vice versa.

## Claude Code cloud environment

Claude Code cloud sessions (claude.ai/code + the mobile app) clone this repo into an Anthropic-managed VM. They auto-load the repository `CLAUDE.md` and any committed `.claude/` directory. The one-time **setup script** persists as a filesystem **snapshot**; environment variables arrive through `$CLAUDE_ENV_FILE`. There is **no Docker** (the setup script installs PostgreSQL natively) and no tailnet/VPS egress.

### Operator setup (one-time, UI-side)

1. Create the environment at claude.ai/code for `jdrolls/ralph-trades-v3`.
2. Point the environment's setup script at `scripts/cloud-env-setup.sh`.
3. Set `DATABASE_URL=postgresql://ralph:ralph@127.0.0.1:5432/ralph` via `$CLAUDE_ENV_FILE`.

### What runs in-sandbox (unit suites)

- `cd engine && source .venv/bin/activate && pytest tests -m "not requires_live_data" -q`
- `cd api && bun install --frozen-lockfile`
- `cd dashboard && ./node_modules/.bin/next build --no-lint` — per gotcha #7/#54-57, never use plain `bun run build` in SSH/non-interactive contexts; `--no-lint` is required because the ESLint 6 transitive dependency otherwise breaks the build.

### What cannot run

Anything that needs VPS data or services cannot run here, including the live database, backtest bars, live executor, and deploy operations; the VM has no tailnet egress.

### Snapshot caveat

The setup script runs ONCE and snapshots its result. Editing it invalidates the snapshot, so rebuild or re-run the environment.

### Marker note

The `requires_live_data` pytest marker tags tests that need populated VPS data. The engine suite is mock-first, so the current member set is minimal: only `test_855_rebacktest_strategy_loader.py::test_all_winner_strategy_types_resolve`, which already self-skips when no database is reachable. The first cloud run reconciles any straggler; a test that fails for a genuine *product* reason gets a follow-up issue, not a marker.
