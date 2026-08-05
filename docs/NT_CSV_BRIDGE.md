# NT Grid CSV Bridge (Mac → ralph-live)

**Purpose:** deliver the daily NinjaTrader Grid CSV to the host where the post-market
audit reads it, so the audit's **NT CSV cross-reference** (second attestation layer)
can run. Fixes issue [#824](https://github.com/jdrolls/ralph-trades-v3/issues/824) and
its daily recurrences (#861, #887).

## The pipeline

```
Windows NT host                 Mac (Syncthing endpoint)            ralph-live (audit host)
─────────────────               ────────────────────────           ────────────────────────
RalphFillsExporter →            ~/live/ninjatrader/backtests/       ~/live/ninjatrader/backtests/
CopyDailyNTGridCsv  ──Syncthing──►  "NinjaTrader Grid              ──rsync (this bridge)──►  same files
(15:15 CT, gotcha #89)              YYYY-MM-DD HH-MM PM.csv"          (14:30 MT daily)
                                                                     ▲
                                              post_market_audit.py find_nt_csv_for_date()
                                              reads THIS dir on the host it runs on
```

- **Producer:** the Windows NT host auto-exports the Grid CSV and a scheduled task
  copies it into the Syncthing-watched folder (CLAUDE.md → "Windows NinjaTrader Host",
  gotchas #80/#89). Syncthing delivers it to the **Mac** only.
- **Consumer:** `scripts/post_market_audit.py` → `find_nt_csv_for_date()` globs
  `~/live/ninjatrader/backtests/` for `NinjaTrader Grid YYYY-MM-DD HH-MM (AM|PM).csv`
  **on the host the audit runs on**. Since the dora-split that host is **ralph-live**.
- **The gap this bridge fills:** Syncthing delivers to the Mac, but the audit runs on
  ralph-live, which never had the directory. Without a bridge, `find_nt_csv_for_date`
  returns `None` every day → `AUDIT_CSV_SKIPPED=true` → a redundant "[Audit Degraded]
  NT CSV cross-reference skipped" issue is auto-filed daily.

## Canonical NT ownership

`services/nt-webhook/RalphFillsExporter.cs` is the canonical NinjaTrader producer for
both account snapshots and the end-of-session Grid CSV. Its 60-second
`/account_snapshot` posts feed `nt_account_snapshots`; the prop-farm balance updater
and live risk gates consume that broker-truth stream. Its Grid export feeds the
post-market audit through the bridge documented here.

Do **not** deploy or revive `services/nt-webhook/RalphAccountSync.cs`. That dormant
legacy add-on predates the snapshot pipeline, hard-codes account-to-database IDs, and
would create a second writer for `prop_farm_accounts.current_balance`. Its
`/api/live/nt-session-log` path is not part of the current post-market audit. If a
future audit needs richer NT session data, extend the canonical exporter/webhook path
with dynamic account discovery rather than restoring the legacy add-on.

## Why the old bridge silently rotted

A launchd job `com.ralph.nt-grid-rsync-to-dora` already existed, but:

1. It rsync'd to the **stale pre-split path** `dora:/home/administrator/live/ninjatrader/backtests/`.
   `dora` now resolves to ralph-live, whose user is **`ubuntu`** (`/home/ubuntu`), so every
   run failed with `mkdir "/home/administrator/..." failed: No such file or directory`.
2. Its inline wrapper used `rsync ... && echo ok || echo "failed rc=$?"` — the `$?` after
   `||` captures the *echo's* exit, not rsync's, so it logged `rc=0` on failure to a
   `/tmp` log nobody reads. **It failed every day for weeks with no alert.** The daily
   audit-degraded GitHub issue was the only symptom.

## The fix

- **`scripts/ship_nt_csv_to_ralph_live.sh`** — runs on the Mac. Ensures the remote dir
  (openrsync on macOS has no `--mkpath`), rsyncs to the **corrected** relative
  destination (`dora:live/ninjatrader/backtests/` → `/home/ubuntu/...`, robust to a
  future remote-user change), then **verifies the effect** by confirming every local
  `NinjaTrader Grid *.csv` basename is present on the remote (not merely that the
  remote has some historical CSV). **Fails loud** — non-zero exit **and** a Telegram
  alert — so it can never rot silently again. It deliberately does not require a
  current-day CSV, avoiding weekend and holiday false alarms.
- **`scripts/launchd/com.ralph.nt-grid-rsync-to-dora.plist`** — version-controlled
  launchd source of truth; delegates to the script instead of an inline rsync. It has
  a dual trigger: `WatchPaths` watches `/Users/jdrolls/live/ninjatrader/backtests` so
  a Syncthing arrival ships immediately, while the daily 14:30 MT calendar run remains
  a backstop if a watch event is missed. The job writes only to ralph-live, not the
  watched directory, so this does not create a feedback loop.

### 2026-08-04 late-arrival incident

The Mac slept through the normal schedule. launchd ran the deferred bridge at
23:14:32 UTC, but Syncthing created the CSV at 23:15:26 UTC—54 seconds later. The
single calendar run correctly shipped what existed, then never ran again that day;
the audit remained degraded until manual recovery roughly 13 hours later. `WatchPaths`
removes this late-arrival race while the calendar trigger remains the safety floor.

## Deploy (Mac)

```bash
cd ~/live/ralph-trades-v3 && git pull --ff-only origin main
cp scripts/launchd/com.ralph.nt-grid-rsync-to-dora.plist ~/Library/LaunchAgents/
launchctl unload ~/Library/LaunchAgents/com.ralph.nt-grid-rsync-to-dora.plist 2>/dev/null || true
launchctl load   ~/Library/LaunchAgents/com.ralph.nt-grid-rsync-to-dora.plist
# One-shot backfill + verify:
bash scripts/ship_nt_csv_to_ralph_live.sh
ssh dora "ls ~/live/ninjatrader/backtests/ | grep -c 'NinjaTrader Grid'"
```

## Verify the layer is restored

```bash
# On ralph-live, the recheck should report present (not absent):
ssh dora "bash ~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh $(date -u +%F)" | grep AUDIT_CSV_RECHECK
# → AUDIT_CSV_RECHECK=present phantom=<n> race=<n> collisions=<n>
```

## Four-hop recovery (issue #981)

The CSV must cross these exact hops for a target date. The probe looks at the date
embedded in `NinjaTrader Grid YYYY-MM-DD *.csv`; it never uses file mtimes.

1. `C:\backtests\` on `nt-windows` — `hop1:windows-export` means the NT exporter did not produce the day's Grid CSV.
2. `%USERPROFILE%\Documents\backtests` on `nt-windows` — `hop2:windows-copy-task` means `CopyDailyNTGridCsv` did not copy it into Syncthing's watched folder.
3. `~/live/ninjatrader/backtests` on the Mac — `hop3:syncthing-mac` means Syncthing did not deliver the Windows copy.
4. `live/ninjatrader/backtests` on `ralph-live` — `hop4:ralph-live-bridge` means the Mac-to-live bridge did not deliver it.

Run from the Mac:

```bash
bash scripts/nt_csv_hop_status.sh 2026-07-10
bash scripts/run_nt_csv_recheck.sh --recover 2026-07-10
```

The probe emits exactly one JSON line. Its `*_matching_basenames` arrays contain only
safe `NinjaTrader Grid YYYY-MM-DD … .csv` basenames whose embedded date equals the
requested target and are sorted chronologically by their canonical `HH-MM AM|PM.csv`
suffix (then by basename as a stable tie-breaker). Invalid hour/minute suffixes are rejected.
Remote directory/read failures propagate through `pipefail` and are reported as
`hop_unreachable`; they are never parsed as an empty directory.
When multiple exports share the target date, recovery selects the final chronological basename,
including when same-day candidates already exist on the Mac.
Recovery first runs the normal remote recheck.
The SSH wrapper transmits the validated path without a `~/` prefix and anchors it to
`$HOME` inside the remote stdin program; this avoids login-shell tilde expansion changing argv.
If it is absent, it buffers that initial machine verdict, prints `NT_CSV_HOP_STATUS=<json>`, selects the latest confirmed
upstream filename and pulls that exact CSV from the Windows copy folder (or exporter
folder) when it is not already on the Mac, ships it with the existing fail-loud bridge,
and reruns the recheck. Recovery emits exactly one final `AUDIT_CSV_RECHECK` verdict:
the original present result when no repair is needed, final present plus
`AUDIT_CSV_SELF_HEALED=true` after a successful repair, or absent alongside hop status
when unresolved. A successful repair sends one Telegram notice through the trusted
`${PAI_DIR}/Tools/SendTelegramDM.ts` helper via `bun`, with
the message on stdin. `NT_CSV_NOTIFY_BIN` is a test seam with the same stdin-consumer
contract. The script resolves `PAI_DIR` when it is not already set and defaults Bun to
`${BUN_BIN:-$HOME/.bun/bin/bun}` for launchd/cron's minimal PATH. After a successful repair it
emits the proven final present verdict and `AUDIT_CSV_SELF_HEALED=true` before attempting the
notification; a notification failure remains loud/nonzero without hiding those markers. It does not file an issue. A genuine miss files the normal exact-title
date-specific audit-degraded issue early, with the exact hop JSON in its body. The later
PostMarketCheck deduplicates that title.

A missing Windows probe directory is an ordinary empty listing: it identifies the
corresponding exporter/copy-task hop rather than a transport failure. A failed Windows
probe is reported as `hop_unreachable`; if hop1 succeeded before hop2 fails, hop1's
target evidence remains available for recovery. An unavailable Mac Syncthing directory
is likewise `hop3:hop_unreachable`, because the bridge state cannot be determined.

The PowerShell probe directory settings remain `NT_CSV_WINDOWS_HOP1_DIR` and
`NT_CSV_WINDOWS_HOP2_DIR`. SCP recovery uses separate literal SFTP paths:
`NT_CSV_WINDOWS_HOP1_SCP_DIR` (default `C:/backtests`) and
`NT_CSV_WINDOWS_HOP2_SCP_DIR` (default
`C:/Users/Administrator/Documents/backtests`). These must be safe absolute
Windows paths using forward slashes; do not use `%USERPROFILE%`, backslashes, or shell quotes.

Both recovery SCP paths are live-proven. The coordinator smoke copied hop1
`nt-windows:C:/backtests/NinjaTrader Grid 2026-07-09 04-05 PM.csv` successfully (80,641 bytes);
hop2's separate literal SFTP path above was also live-proven.

The default remote-local diagnostic remains available:

```bash
ssh ralph-live 'bash ~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh 2026-07-10'
```

### Deploy requirement

After deploying, change the active Mac `post-market-audit` cron `preExec`: replace the
SSH call to ralph-live's default wrapper with the Mac-local recovery invocation, using
`$HOME` and relative paths (not a hard-coded user home), for example:

```bash
cd "$HOME/live/ralph-trades-v3" && bash scripts/run_nt_csv_recheck.sh --recover
```

Run the shell harness before deployment:

```bash
bash scripts/__tests__/nt_csv_hop_recovery.test.sh
bash scripts/__tests__/ship_nt_csv_to_ralph_live.test.sh
```
