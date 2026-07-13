# Remote deploy promotion

## Architecture

`phone -> workflow_dispatch -> production-deploy approval -> annotated deploy tag -> Mac launchd poller -> scripts/autodeploy.sh`

The workflow has one capability: it creates an annotated `deploy/queue/<run_id>` tag on `main`. It has no SSH key, tailnet credential, or box hostname in GitHub secrets. GitHub never connects to a Ralph box; the Mac pulls the tag using its existing GitHub access and hands the approved SHA to the existing deploy rails.

The workflow is `workflow_dispatch` only. It is protected twice: GitHub's `production-deploy` environment approval and an actor allowlist for `jdrolls`.

## One-time operator setup

1. In GitHub, open **Settings -> Environments -> New environment**, name it `production-deploy`, and configure required reviewer `jdrolls`.
2. Open **Settings -> Rules -> New tag ruleset**. Use pattern `deploy/**` and restrict tag creation to the workflow/admins.
3. On the Mac, from a current checkout, install the launch agent:

   ```bash
   cp scripts/com.ralph.deploy-poller.plist ~/Library/LaunchAgents/
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ralph.deploy-poller.plist
   ```

   To uninstall it:

   ```bash
   launchctl bootout gui/$(id -u)/com.ralph.deploy-poller
   ```

## Operation and safety behavior

Use **Actions -> Promote deploy tag -> Run workflow**, choose whether a restart is requested, provide a note, then approve the environment deployment. The workflow tags the then-current `main` HEAD. The Mac poller runs every five minutes and processes only the oldest eligible tag.

The poller uses an atomic `mkdir` lock because macOS has no `flock`; a live holder makes an overlapping launchd fire a no-op and a dead PID holder is reclaimed. Its state is deliberately outside the Git checkout at `~/.ralph/deploy-poller/state.json`, with atomic temporary-file-and-rename writes.

Tags that are malformed, not ancestors of the just-fetched `origin/main`, or more than 30 commits behind HEAD are quarantined. An `autodeploy.sh` exit of `0` is consumed as success; `1` is consumed as rolled back; restart-gated `42` retries for twelve polls and then quarantines so newer tags can proceed. Alerts include the tag, SHA, commit subject, staleness, and result.

`autodeploy.sh` remains the only deploy implementation. Its CrossTrade/orders flat-probes fail closed by default, so requested restarts stay gated with exit `42` until those probes are wired; ordinary hot-reload deploys can still complete safely.

## Codex cloud environment

OpenAI Codex cloud tasks (chatgpt.com/codex + the ChatGPT mobile app) run this repo in an isolated container: the **setup script runs with internet ON**, then the **agent phase runs with internet OFF by default** (configurable allowlist) and secrets stripped. Codex auto-reads `AGENTS.md` (root + nested, 32 KiB combined cap, nearest-file-wins) and its GitHub code-review feature applies the root `## Review guidelines` section — which is why that section is pinned near the top of `AGENTS.md` (this file is over 32 KiB).

**This is additive review capacity, never a replacement.** The human review chain (`/security-review` → `/code-review` → post-merge audit) stays mandatory. Codex has no tailnet/SSH from the agent phase — never write tasks that expect VPS access.

### Operator setup (Codex UI, one-time)

1. **Connect the repo** — in Codex settings, connect the GitHub repo `jdrolls/ralph-trades-v3` and **create an environment** for it.
2. **Setup script** — set the environment's setup script to `scripts/cloud-env-setup.sh` (the shared cloud-env bootstrap; provided by the sibling Claude Code cloud-env issue — this environment reuses it, it is not defined here).
3. **Agent internet** — choose the **"Common dependencies"** preset for the agent phase. Do not open a broad allowlist.
4. **Secrets** — configure **none**. This repo needs no secrets in the Codex container, and production credentials must **NEVER** be added there (the agent phase strips secrets anyway; adding prod creds only creates leak surface).
5. **Automatic PR reviews** — enable automatic PR reviews in Codex settings. The manual path is a PR comment: `@codex review` (or `@codex <instruction>` for a targeted pass).

### Usage note

The local `codex` CLI and Codex cloud share **one 5-hour usage window** — heavy local codex use draws down the same budget cloud reviews use, and vice versa.
