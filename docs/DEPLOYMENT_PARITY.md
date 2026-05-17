# Deployment Parity Check (Mac ↔ dora)

Filed as part of issue [#290](https://github.com/jdrolls/ralph-trades-v3/issues/290) (2026-05-17).

## Why this exists

Production `ralph-live` ran 3+ days on stale code (`engine/src/live/executor.py` was 37,415 bytes smaller on dora than Mac, `mtime` 2026-05-14 vs 2026-05-17). PRs #283 and #289 had been merged on the assumption Syncthing was propagating; it wasn't, because Mac's `.stignore` silently excluded `/ralph-trades-v3/engine/` with the comment "Trading-data heavy trees — stay jarvis-only" — an exclusion from an earlier operating model when engine code lived on Jarvis only.

The drift was invisible because nothing alerted. The RalphUpgrade Phase 1a hash-parity check (`~/.claude/skills/RalphUpgrade/Workflows/Audit.md:83`) catches this exact failure mode but only runs **weekly**. The continuous-cadence variant in this document closes the window between drift and detection from ~7 days to ~30 minutes.

## How it works

Two shell artifacts in `scripts/`:

| File | Role |
|------|------|
| `scripts/check-deploy-parity.sh` | Read-only hash differ. Computes SHA-256 of N canonical files on Mac (local) and on dora (via `ssh dora "sha256sum ..."`). Exits 0 on full parity, 1 on any mismatch, 2 on operational error (missing local repo, refusing to run on dora itself). |
| `scripts/check-deploy-parity-cron.sh` | launchctl/cron wrapper. Posts a STARTING line to Telegram unconditionally so silence is itself a diagnostic signal. Runs the parity script via gotcha-#81-safe `\|\| EXIT_CODE=$?` pattern. Posts OK or FAILED line with details. |

A stub-harness test (`scripts/test_check_deploy_parity.sh`) proves the wrapper handles the six failure shapes that matter: happy path, hash mismatch, remote-missing file, SSH failure, Telegram unreachable on STARTING, and missing chat-id credentials.

## Canonical file set

Five files. See `scripts/check-deploy-parity.sh` for the source-of-truth list and inline rationale per file.

```
engine/src/live/executor.py            # the file that was stale in #290
engine/src/main.py                     # discovery-loop entrypoint
engine/src/coordinator.py              # worker-pool entrypoint
scripts/refresh_bench.ts               # F3 cron entry; mirrors RalphUpgrade Phase 1a
services/nt-webhook/RalphFillsExporter.cs   # NT webhook actively touched
```

### Extending the set

When you add a file, the gate is "would it cause a silent production regression if it drifted?" Examples that **belong** in the set: any file the `ralph-live` systemd service reads at runtime, any cron-invoked script, any `.cs` addon that exports to disk. Examples that **don't** belong: test files (drift caught by CI), config templates that need per-host customization, generated artifacts.

If you add a file, also add it to RalphUpgrade Phase 1a (`~/.claude/skills/RalphUpgrade/Workflows/Audit.md:89-95`) and confirm it exists on both Mac (`$HOME/live/ralph-trades-v3/<path>`) and dora (`~/live/ralph-trades-v3/<path>`).

## Registering the cron (Mac, launchctl)

The check runs from Mac because Mac is source-of-truth. Save the plist below as `~/Library/LaunchAgents/com.jdrolls.parity-check.plist`, then bootstrap.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.jdrolls.parity-check</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/Users/jdrolls/live/ralph-trades-v3/scripts/check-deploy-parity-cron.sh</string>
  </array>
  <key>StartInterval</key>
  <integer>1800</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/Users/jdrolls/Library/Logs/parity-check.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/jdrolls/Library/Logs/parity-check.err.log</string>
</dict>
</plist>
```

Register:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jdrolls.parity-check.plist
```

Confirm running:

```bash
launchctl print gui/$(id -u)/com.jdrolls.parity-check
```

Force a run immediately (useful right after bootstrap to confirm Telegram credentials work):

```bash
launchctl kickstart -k gui/$(id -u)/com.jdrolls.parity-check
```

Tail the logs:

```bash
tail -f ~/Library/Logs/parity-check.out.log ~/Library/Logs/parity-check.err.log
```

Unregister:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.jdrolls.parity-check.plist
```

### Alternative: macOS crontab

If you prefer crontab over launchctl, `crontab -e` and add:

```
*/30 * * * * /Users/jdrolls/live/ralph-trades-v3/scripts/check-deploy-parity-cron.sh > /Users/jdrolls/Library/Logs/parity-check.out.log 2>&1
```

(launchctl is preferred on macOS — survives reboots more reliably and integrates with `pmset` sleep/wake.)

## Telegram alert interpretation

The wrapper sends three message shapes:

| Shape | Meaning | Action |
|-------|---------|--------|
| `🔍 [parity-check] STARTING <timestamp>` | Wrapper started. Fires every run. | None — silence in this slot means cron itself failed. |
| `✅ [parity-check] OK — Mac↔dora parity verified ...` | All canonical files hash-match. | None. |
| `🚨 [parity-check] FAILED exit=<N> ...` | One or more files diverged or ssh failed. Body includes per-file diff. | Investigate Syncthing health (`syncthing.service` on dora, Mac's `.stignore`, sync-conflict files). If a deploy was expected, manually push via `cat <local> \| ssh dora "cat > <remote>"` and re-run the check via `launchctl kickstart`. |

A `STARTING` without a following `OK`/`FAILED` within ~60s means the cron hung or crashed. Check `~/Library/Logs/parity-check.err.log`.

## Stub-harness test

Run before any change to the wrapper:

```bash
bash scripts/test_check_deploy_parity.sh
```

Pass condition: exits 0 and prints `ALL_TESTS_PASS`. Covers six scenarios: happy path, hash mismatch, remote-missing, ssh-failure, Telegram-404-on-STARTING, missing-chat-id. The harness stubs `curl`, `ssh`, and `shasum` so no live infrastructure is touched.

## Relationship to RalphUpgrade Phase 1a

| Aspect | This check (continuous) | RalphUpgrade Phase 1a (weekly) |
|--------|-------------------------|--------------------------------|
| Cadence | Every 30 min via launchctl | Weekly via `/ralphupgrade` skill |
| Output | Telegram alert on mismatch | Markdown report section + "Next session" recommendation |
| Action surface | Operator gets a push, can react in minutes | Operator reviews the audit, may include a remediation step |
| Failure mode it catches | Active sync drift during the week | Whatever drift accumulated since last audit |

Run them together. The weekly audit gives you context; the continuous check gives you latency.

## Operating model note (cross-reference)

The PAI memory entry from 2026-05-16 said "dora deploys via Syncthing, not git." That was the *intent*, and after issue #290's `.stignore` fix it is the *reality* for engine code as well. Until issue #290, the engine subtree was silently excluded on Mac; Syncthing was only carrying everything *except* engine, masquerading as a working deploy path. The parity check is the load-bearing alarm that the operating model still holds.
