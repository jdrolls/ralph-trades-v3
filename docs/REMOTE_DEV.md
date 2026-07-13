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
