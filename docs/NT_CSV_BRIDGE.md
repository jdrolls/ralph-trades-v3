# NT Grid CSV Delivery (nt-windows → ralph-live)

**Purpose:** deliver the daily NinjaTrader Grid CSV to the host where the post-market
audit reads it, so the audit's **NT CSV cross-reference** (second attestation layer)
can run. Fixes issue [#824](https://github.com/jdrolls/ralph-trades-v3/issues/824) and
its daily recurrences (#861, #887).

**There are two independent delivery paths to the same destination directory.** Both
are idempotent; either one alone satisfies the audit.

| Path | Runs on | Depends on | Unit |
|---|---|---|---|
| **A — direct pull** (#1560) | ralph-live | SSH to `nt-windows` only | `ralph-nt-csv-pull.timer`, Mon–Fri 14:20/14:50/15:50 MT |
| **B — Mac bridge** (#824) | Mac | Syncthing (Windows→Mac) **and** the Mac being awake | launchd `com.ralph.nt-grid-rsync-to-dora` |

Path B was the original and remained the only one until 2026-08-10. Every hop it
depends on has failed in production at least once — see "Why path A exists" below.
Path A is the one to reach for when diagnosing a missing CSV, because it has the
shortest dependency chain.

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

`services/nt-webhook/RalphAccountSync.cs` and its `/api/live/nt-session-log` endpoint
were removed in issue #1505. Its balance sync was superseded by the `/account_snapshot`
pipeline above, and it was unreachable from the NT host anyway because the API binds
loopback-only on :4000. If a future audit needs richer NT session data, extend the
canonical `RalphFillsExporter.cs` / webhook path with dynamic account discovery rather
than restoring the legacy add-on.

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

## Why path A exists (the direct pull, issue #1560)

Path B routes a money-path attestation layer through a laptop, and every hop in it has
failed in production:

| Date | Issue | Hop that failed |
|---|---|---|
| 2026-07-01 | #824 | bridge rsync'd to the stale pre-split `/home/administrator` path |
| 2026-07-06 | #932 | launchd invoked the non-executable script (`Permission denied`, rc=126) |
| 2026-07-10 | #976 | NinjaTrader itself was down (producer, not transport) |
| 2026-08-04 | #1433 | Mac slept through the calendar run; CSV arrived 54s after it |
| 2026-08-10 | #1560 | **Syncthing Windows→Mac stalled** — link CONNECTED, `needItems=2`, `needBytes=224267` two hours after the export; the Mac never received the CSV, so the bridge correctly shipped a set that did not contain it |

The #1560 shape is the one that motivated path A: hops 1 and 2 were clean, the copy
task exited 0, the launchd bridge fired on time at 14:30 MT and reported success — and
the CSV still never reached the audit host, because the one hop nobody was watching
had silently stopped moving bytes. No amount of hardening on the Mac side detects that
from ralph-live.

`scripts/pull_nt_csv_from_windows.sh` runs **on ralph-live** and fetches the day's CSV
straight from the Windows host over the SSH access ralph-live already has (the same
access `copier_coverage_reconcile.py` uses for `CopyTrading.xml`). It prefers hop1
(`C:/backtests`, the exporter's own output) and falls back to hop2, so it depends on
neither the copy task, nor Syncthing, nor the Mac.

```bash
# On ralph-live. Date defaults to today on the NT host's clock (America/Chicago).
bash ~/live/ralph-trades-v3/scripts/pull_nt_csv_from_windows.sh [YYYY-MM-DD]
# → exactly one verdict line:
#   NT_CSV_PULL=pulled|already-present|absent-upstream
```

Contract:

- **Idempotent** — a byte-identical local copy is a no-op (`already-present`, no SCP).
- **`absent-upstream` is exit 0, not an alert.** A weekend, holiday, or dead NT means
  there is genuinely nothing to pull; the post-market audit already files its own
  audit-degraded issue for a real miss, and a second alert would just duplicate it.
- **Fails loud** (exit 1 + CRITICAL Telegram through `notify.sh`) on an unreachable or
  garbled Windows probe, a failed SCP, or a size mismatch. A probe that returns 0
  without the `NTPULL_OK` sentinel is a transport failure, never a quiet "no files" —
  that fail-open is exactly how a broken path masquerades as a quiet week.
- **Verifies the effect**: the landed byte count must equal the size the Windows
  listing reported, and the file is staged under a `.part` name so a racing audit can
  never read a partial CSV.

Harness: `bash scripts/__tests__/pull_nt_csv_from_windows.test.sh` (8 control-flow
cases, no network) and `bash scripts/__tests__/nt_csv_pull_unit_deployable.test.sh`
(manifest + smoke-audit ownership, so the timer cannot merge and sit dark).

### 2026-08-04 late-arrival incident

The Mac slept through the normal schedule. launchd ran the deferred bridge at
23:14:32 UTC, but Syncthing created the CSV at 23:15:26 UTC—54 seconds later. The
single calendar run correctly shipped what existed, then never ran again that day;
the audit remained degraded until manual recovery roughly 13 hours later. `WatchPaths`
removes this late-arrival race while the calendar trigger remains the safety floor.

## Deploy path A (ralph-live)

Autodeploy installs and enables the unit from `scripts/systemd/` once the manifest row
exists. To do it by hand or to verify:

```bash
ssh ralph-live "cd ~/live/ralph-trades-v3 && git pull --ff-only origin main"
ssh ralph-live "install -m 644 ~/live/ralph-trades-v3/scripts/systemd/ralph-nt-csv-pull.{service,timer} ~/.config/systemd/user/ \
  && systemctl --user daemon-reload && systemctl --user enable --now ralph-nt-csv-pull.timer"
ssh ralph-live "systemctl --user list-timers ralph-nt-csv-pull --all"
# One-shot backfill for a date:
ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/pull_nt_csv_from_windows.sh 2026-08-10"
```

## Deploy path B (Mac)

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

Hops 3 and 4 belong to **path B only**. Since #1560 a `hop3:syncthing-mac` or
`hop4:ralph-live-bridge` verdict no longer implies the audit is degraded — check
whether path A already landed the file on ralph-live before treating either as the
cause. A `hop1`/`hop2` verdict still means no upstream export exists and neither path
can deliver.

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

That ralph-live default path is what production preExec actually runs. As of
issue [#1711](https://github.com/jdrolls/ralph-trades-v3/issues/1711) it is no
longer look-only: if the local recheck is `absent`, the wrapper invokes Path A
(`pull_nt_csv_from_windows.sh`) once and re-runs the consumer. A CSV that
already exists on nt-windows therefore self-heals on the audit host even when
the timer missed or was not installed. `absent-upstream` or a pull failure
still emits the original `AUDIT_CSV_RECHECK=absent` (exit 0, stay PARTIAL) —
exactly one verdict line either way. Mac `--recover` remains the Path B hop
probe; it is not a substitute for this consumer-side pull.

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

## Related: the per-fill audit CSV (not the Grid CSV)

`RalphFillsExporter.cs` also appends every execution, **before** POSTing it, to
`Documents\NinjaTrader 8\outputs\RalphFills-YYYYMMDD.csv` on `nt-windows` (UTC date of the
write; no header; `timestamp,account,instrument,side,quantity,price,order_id,execution_id`).
It is the durable record when a `/fills` POST is lost. The reconciler's `nt_fill_webhook_gap`
page (#2097) points at the attended re-POST tool:

```bash
# on ralph-live, repo root — dry-run first, then add --apply
engine/.venv/bin/python3 scripts/backfill_nt_fills_from_csv.py --date YYYYMMDD --order-id <nt-order-id>
```

It fetches the CSV over `ssh nt-windows`, rebuilds the addon's exact payload, skips rows
already in `nt_executions` in any id form, and POSTs through the webhook. See gotcha #122.
