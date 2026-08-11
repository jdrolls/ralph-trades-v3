# Deployment Parity Check (Mac ↔ ralph-live ↔ ralph-discovery)

Filed as part of issue [#290](https://github.com/jdrolls/ralph-trades-v3/issues/290) (2026-05-17).

> **⚠️ CURRENT BEHAVIOR (updated 2026-06-22) — read this first.** The parity check is now **daily + self-healing**, not every-30-min + alert-only. Most of the prose below describes the original 2026-05 design and is being progressively updated; where it conflicts with this banner, **this banner wins**.
>
> - **Schedule:** once **daily at 02:00 MT** (launchd `StartCalendarInterval`), not `StartInterval=1800`.
> - **Entry point:** `~/live/scripts/ralph-parity-selfheal.sh` (operator wrapper, lives in the `jdrolls/live` repo — deliberately OUTSIDE this repo so editing it can't trip the Mac-primary parity baseline). It calls the unchanged read-only `scripts/check-deploy-parity.sh`.
> - **Self-heal:** on drift, it auto-runs `git pull --ff-only origin main` on **whichever host (ralph-live, ralph-discovery, and/or the Mac primary) is clean and strictly behind origin/main**, then re-verifies. A dirty/diverged/unreachable host is NOT auto-pulled.
> - **Telegram is exception-only:** success and auto-heal are **silent** (logged to `~/Library/Logs/ralph-parity-selfheal.log`). Exactly ONE `🚨 [parity-selfheal]` message fires, and only when an auto-pull could not restore parity (dirty/diverged tree, host unreachable, origin/main unresolved, or still-mismatched after the pull). No more STARTING / OK spam.
> - **The old wrapper** `scripts/check-deploy-parity-cron.sh` (every-30-min STARTING/OK/FAILED) is **superseded and no longer wired** to launchd. Left in-tree for now; safe to retire in a follow-up.
> - The "## Telegram alert interpretation", "## Registering the cron", and cadence tables below still describe the old wrapper — treat them as historical until rewritten.

## Why this exists

Production `ralph-live` ran 3+ days on stale code (`engine/src/live/executor.py` was 37,415 bytes smaller on dora than Mac, `mtime` 2026-05-14 vs 2026-05-17). PRs #283 and #289 had been merged on the assumption Syncthing was propagating; it wasn't, because Mac's `.stignore` silently excluded `/ralph-trades-v3/engine/` with the comment "Trading-data heavy trees — stay jarvis-only" — an exclusion from an earlier operating model when engine code lived on Jarvis only.

The drift was invisible because nothing alerted. The RalphUpgrade Phase 1a hash-parity check (`~/.claude/skills/RalphUpgrade/Workflows/Audit.md:83`) catches this exact failure mode but only runs **weekly**. The continuous-cadence variant in this document closes the window between drift and detection from ~7 days to ~30 minutes.

## How it works

Two shell artifacts in `scripts/`:

| File | Role |
|------|------|
| `scripts/check-deploy-parity.sh` | Read-only hash differ. Computes SHA-256 of N canonical files on Mac (local) and on ralph-live (via `ssh ralph-live "sha256sum ..."`). Exits 0 on full parity, 1 on any mismatch, 2 on operational error (missing local repo, refusing to run on ralph-live itself). |
| `scripts/check-deploy-parity-cron.sh` | launchctl/cron wrapper. Posts a STARTING line to Telegram unconditionally so silence is itself a diagnostic signal. Runs the parity script via gotcha-#81-safe `\|\| EXIT_CODE=$?` pattern. Posts OK or FAILED line with details. |

A stub-harness test (`scripts/test_check_deploy_parity.sh`) proves the wrapper handles every failure shape that matters. The set grew across PRs #291 / #296 / and the post-merge ultrareview hot-fix; rather than enumerate here (it goes stale fast), read the `run_case` invocations in the test file for the current canonical list. `bash scripts/test_check_deploy_parity.sh` prints `ALL_TESTS_PASS` when every case lands.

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

### Relationship to RalphUpgrade Phase 1a (intentional divergence)

This check and `~/.claude/skills/RalphUpgrade/Workflows/Audit.md:89-95` are NOT the same canonical set, and intentionally so:

| Check | Cadence | Surface it protects |
|-------|---------|---------------------|
| This (continuous) | Every 30 min | **Production runtime invariants** — `executor.py`, `coordinator.py`, `main.py`, `refresh_bench.ts`, `RalphFillsExporter.cs`. These five files are what `ralph-live`, the F3 cron, and the NinjaTrader addon read at runtime. Drift here = real-money silent regression. |
| RalphUpgrade Phase 1a (weekly) | Weekly | **User-visible feature surface** — `refresh_bench.ts`, `forward_test_weekly_digest.ts`, `api/src/routes/forward-test.ts`, `dashboard/src/app/forward-test/page.tsx`, `main.py`. Drift here = a dashboard feature looks fresh but isn't, or an audit emails the wrong digest. |

Only `refresh_bench.ts` and `main.py` overlap. That's by design: the two checks have different blast radii and different urgency tiers. Don't reconcile them under the misconception that "they should mirror each other"; treat them as overlapping concentric circles.

If you add a file, ask: is the failure mode "production trades wrong / runs stale code" (continuous set) or "user-visible feature shows wrong state" (weekly set)? Pick the right list. If both, add to both.

## Registering the cron (Mac, launchctl)

The check runs from Mac because Mac is source-of-truth.

**Pre-bootstrap step** (silent-failure review F3): the plist below hardcodes `/Users/jdrolls/Library/Logs/parity-check.{out,err}.log`. If the `Logs` directory doesn't exist (fresh user, or you're adapting this to another machine), launchctl silently redirects stderr to `/dev/null` and you lose your only diagnostic when Telegram itself fails. Run this first:

```bash
mkdir -p ~/Library/Logs && touch ~/Library/Logs/parity-check.out.log ~/Library/Logs/parity-check.err.log
```

Then save the plist below as `~/Library/LaunchAgents/com.jdrolls.parity-check.plist` and bootstrap.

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
    <string>/Users/jdrolls/live/scripts/ralph-parity-selfheal.sh</string>
  </array>
  <!-- Daily, overnight at 02:00 local (MT). Replaced StartInterval=1800
       (every 30 min) on 2026-06-22. Self-heals silently; Telegram exception-only. -->
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>2</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>RunAtLoad</key>
  <false/>
  <key>StandardOutPath</key>
  <string>/Users/jdrolls/Library/Logs/ralph-parity-selfheal.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/jdrolls/Library/Logs/ralph-parity-selfheal.err.log</string>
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
*/30 * * * * /Users/jdrolls/live/ralph-trades-v3/scripts/check-deploy-parity-cron.sh >> /Users/jdrolls/Library/Logs/parity-check.out.log 2>&1
```

(launchctl is preferred on macOS — survives reboots more reliably, integrates with `pmset` sleep/wake, and uses `O_APPEND` by default on `StandardOutPath`. Under crontab the `>>` (append) redirect is intentional: a single `>` would truncate the log on every 30-min run and silently destroy the wrapper's `FATAL:` lines before the operator could read them.)

## Telegram alert interpretation

The wrapper sends four message shapes:

| Shape | Meaning | Action |
|-------|---------|--------|
| `🔍 [parity-check] STARTING <timestamp>` | Wrapper started. Fires every run. | None — silence in this slot means the alarm itself is down (see fallback sentinel below). |
| `✅ [parity-check] OK — Mac↔ralph-live↔ralph-discovery parity verified ...` | All canonical files hash-match. | None. |
| `🚨 [parity-check] FAILED exit=<N> ...` | A deploy host's git state diverged (HEAD ≠ origin/main or tracked-dirty), a content hash mismatched, or ssh failed. Body includes the per-check diff. | **Investigate git, not Syncthing (#743).** On whichever host the diff names, `ssh ralph-live` (or `ssh ralph-discovery`) `"cd ~/live/ralph-trades-v3 && git status && git log --oneline -1"` — if the host is behind, a deploy `git pull --ff-only origin main` was missed; if it is tracked-dirty, salvage the un-gitted edit to a branch + PR. Re-run via `launchctl kickstart` after fixing. |
| `🚨 [parity-check] HUNG exit=124 ...` | Parity script exceeded its 90s wall-clock budget. A deploy host is likely unreachable or sshd is slow. | Check `ssh ralph-live "true"` (and `ssh ralph-discovery "true"`) from Mac. If unreachable, the alarm is correctly reporting an infra problem — investigate the Tailscale + ssh path before chasing parity drift. |

The 90s wall-clock budget comes from `timeout 90 "$PARITY_SCRIPT"` in the wrapper (PR #291 review F2). Without it, a hung ssh would block the wrapper indefinitely under launchctl's `StartInterval=1800` semantics, accumulating parallel hung processes.

### Fallback sentinel — when Telegram itself is unreachable

If the wrapper hits exit 4 (STARTING Telegram post failed), it writes a sentinel file at `~/Library/Logs/parity-check.alarm-down` with the failure timestamp. This is the non-Telegram channel that distinguishes "Mac asleep" from "alarm dead" — silence in Telegram could be either, but presence of the sentinel narrows it to alarm-dead.

A separate watcher (RalphUpgrade Phase 1a in the weekly audit, or a future Pulse module) reads the sentinel's mtime to surface "the alarm has been Telegram-blind for N hours." The wrapper auto-clears the sentinel on the first successful STARTING after recovery.

### Body-OK guard (review C2 / F5)

The wrapper greps the Telegram response body for `"ok":true` in addition to checking the HTTP status code. The Bot API can return HTTP 200 with `{"ok":false,...}` in obscure edge cases (revoked-but-format-valid token, chat-migrated, deprecated-method warning). HTTP-200-alone is no longer sufficient — the body assertion catches the 401-flavored silent fail that `feedback_curl_silent_telegram_failure.md` was filed for.

## Stub-harness test

Run before any change to the wrapper:

```bash
bash scripts/test_check_deploy_parity.sh
```

Pass condition: exits 0 and prints `ALL_TESTS_PASS`. The harness stubs `curl`, `ssh`, and `shasum` so no live infrastructure is touched. The case list lives in the script's `run_case` invocations — read those as the source of truth rather than relying on a count documented here that will drift.

## Relationship to RalphUpgrade Phase 1a

| Aspect | This check (continuous) | RalphUpgrade Phase 1a (weekly) |
|--------|-------------------------|--------------------------------|
| Cadence | Every 30 min via launchctl | Weekly via `/ralphupgrade` skill |
| Output | Telegram alert on mismatch | Markdown report section + "Next session" recommendation |
| Action surface | Operator gets a push, can react in minutes | Operator reviews the audit, may include a remediation step |
| Failure mode it catches | Active sync drift during the week | Whatever drift accumulated since last audit |

Run them together. The weekly audit gives you context; the continuous check gives you latency.

## nt-windows is covered by a separate check, not by this one (issue #1534)

This script compares the Mac, ralph-live and ralph-discovery. **`nt-windows` is not a participant and cannot be one** — it is a Windows box with no repo checkout, and its NinjaScript reaches production by being copied into `%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns` and recompiled inside NinjaTrader, not by `git pull`. `services/nt-webhook/RalphFillsExporter.cs` is in the canonical set above, so this check proves the **repo-side** copy is consistent across the three git hosts; it says nothing about what is loaded on the NT box. That blind spot let the deployed addon sit three merged commits stale for three months while every signal here stayed green (#1360).

| | `check-deploy-parity.sh` | `nt_addon_parity.py` |
|---|---|---|
| Hosts | Mac ↔ ralph-live ↔ ralph-discovery | ralph-live → nt-windows |
| Runs on | Mac, launchctl, every 30 min | ralph-live, `ralph-nt-addon-parity.timer`, daily 11:30 UTC |
| Compares | canonical file hashes + `HEAD == origin/main` + clean tree | deployed `AddOns\*.cs` vs `services/nt-webhook/*.cs` at `origin/main` |
| Remediation | auto-heal `git pull --ff-only` where safe | **manual only** — an NT recompile needs a restart, therefore a market-closed window and a human (#1360) |
| Alert | Telegram, exception-only | `scripts/notify.sh` at WARNING, naming each drifted file and its deployed `ADDON_VERSION` |

Do not try to fold nt-windows into this script's host loop, and do not add auto-deploy to the NT check. Details and the two limits worth remembering (the `ADDON_VERSION` string is GUI-only *and* is not bumped by hand-patching; a source hash cannot see what the running NT process actually loaded) are in `docs/GOTCHAS.md` #116.

**There is a third checker, and it answers a different question.** `scripts/nt_addon_parity.py` compares *source* — it proves the `.cs` on the box matches `origin/main`, for every tracked addon, on a schedule. It cannot see whether that source was ever recompiled or loaded. `scripts/nt_addon_loaded_check.sh` (#1360) can: it reads the compiled `NinjaTrader.Custom.dll` and the running NT process start times, but only for `RalphFillsExporter.cs` and only when a human runs it. Use the parity timer to learn *that* the box drifted; use the loaded check, per `docs/NT_ADDON_DEPLOY.md`, to learn *which deploy step* was skipped.

## Operating model note (cross-reference)

**As of issue #743, the operating model is git-only: both ralph-live and ralph-discovery deploy via `git pull --ff-only origin main` (SSH remote), and Syncthing is no longer in the ralph code path.** An older 2026-05-16 PAI memory entry said "dora deploys via Syncthing, not git" — that described the pre-#743 reality (and the #290 `.stignore` saga, where the engine subtree was silently excluded and Syncthing masqueraded as a working deploy path). That whole class of failure is gone: code reaches the VPS boxes only through a committed git ref. This parity check's **git-state assertion** (each box's `HEAD == origin/main`, clean tree) is now the load-bearing, authoritative alarm; the per-file content hashes are retained as cheap defense-in-depth.
