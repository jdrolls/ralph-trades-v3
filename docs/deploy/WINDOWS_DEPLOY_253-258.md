# Windows Deploy — RalphFillsExporter (issues #253 + #258)

> Runbook for reloading the NT addon on the Windows NinjaTrader host so:
> 1. The auto-export Grid CSV lands in `%USERPROFILE%\Documents\backtests\`
>    (the actual Syncthing-watched folder on this host) instead of
>    `C:\backtests\` (issue #258).
> 2. The `/account_snapshot` push skips per-account stale rows instead of
>    shipping a frozen `observed_at` indefinitely (issue #253).

This deploy supersedes `WINDOWS_DEPLOY_220.md` for the path-target piece —
PR #225 retargeted the addon at `C:\backtests`, but gotcha #80's assumption
that "Syncthing watches `C:\backtests`" was wrong for this host. The
Syncthing-watched folder is actually `Documents\backtests`. This PR
collapses the operational bridge (gotcha #89's `CopyDailyNTGridCsv`
scheduled task) by pointing the addon directly at the synced folder.

---

## What changed

`services/nt-webhook/RalphFillsExporter.cs`:

1. **`ADDON_VERSION` bumped** to `v2026-05-16-issue253-258` so the running
   DLL version is visible in the NT Output tab on every load and every
   grid export.
2. **Grid export folder retargeted** at `%USERPROFILE%\Documents\backtests`
   via `Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments)` +
   `Path.Combine(docs, "backtests")`. Resolved once at `Configure` time
   into a new `_gridExportDir` field; `EnsureBacktestsDir()` and
   `FireGridExport()` both read from that field. Fallback to the literal
   `C:\Users\Administrator\Documents\backtests` if `MyDocuments` resolves
   to an empty string (corrupted user profile).
3. **Staleness guard added in `FireAccountSnapshots()`** — computes
   `DateTime.UtcNow - snap.LastUpdateUtc` per row, skips POST and emits
   `SNAPSHOT_STALE account=<name> staleness_min=<X> threshold_min=5.0 skipping_post`
   when the gap exceeds 5 minutes. Increments `skipped`, continues to the
   next account. Healthy accounts (lag <0.1 min) continue to POST every
   60s as before.

## Why it matters

**Issue #253:** BX103090-04 stalled 487 minutes while RalphFillsExporter
kept POSTing the same `observed_at`. The dashboard's `AccountHealthCell`
(PR #244) renders a real number every 60s and looks healthy — defeating
the #240A graceful-degradation em-dash contract. Worse, blown-account
auto-detection (#200 / PR #209) gates on snapshot freshness; a
stuck-but-still-arriving snapshot could mask a real DLL breach. The fix
makes the addon stop POSTing when the data is stale, so the dashboard
naturally falls back to em-dash and operators get a greppable
`SNAPSHOT_STALE` log line.

**Issue #258:** PR #225 (2026-05-13) correctly retargeted the addon at
`C:\backtests` per gotcha #80's intent — but gotcha #80 was wrong about
which folder Syncthing watches on this host. The actual Syncthing folder
is `Documents\backtests` (configured for legacy manual UI exports). The
operational bridge in gotcha #89 (`CopyDailyNTGridCsv` Windows scheduled
task + Mac LaunchAgent rsync) has been in place since 2026-05-14 to copy
files across, but it adds two moving parts. Writing direct to
`Documents\backtests` collapses the bridge.

---

## What you need to do on the Windows host

### 1. Get the latest source onto the Windows machine

Same as `WINDOWS_DEPLOY_220.md` step 1 — pick whichever applies (`git pull`,
Syncthing-synced source folder, or manual copy of `RalphFillsExporter.cs`).

The convenient path from Mac is:

```bash
ssh nt-windows "$env:USERPROFILE\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs"
```

…to confirm the current file content before overwriting.

### 2. Copy the .cs source into NinjaTrader's addon folder

The addon source lives at:

```
%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
```

Concretely on this host:
```
C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
```

**Before overwriting**, take a dated backup:

```powershell
$dst = "$env:USERPROFILE\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs"
Copy-Item $dst "$dst.bak-$(Get-Date -Format yyyy-MM-dd)"
```

Then copy the new file over the old one. Convenient one-liner from Mac:

```bash
scp services/nt-webhook/RalphFillsExporter.cs nt-windows:"'C:/Users/Administrator/Documents/NinjaTrader 8/bin/Custom/AddOns/RalphFillsExporter.cs'"
```

### 3. Compile inside NinjaTrader (NinjaScript Editor — F5)

Same as `WINDOWS_DEPLOY_220.md` step 3:

1. Open NinjaTrader → **NinjaScript Editor** (Tools menu).
2. Navigate to `AddOns → RalphFillsExporter.cs`.
3. Press **F5** to compile.
4. Zero errors = success. Warnings are OK.

If F5 produces errors, roll back per step 8 below.

### 4. Restart NinjaTrader

`File → Exit` (close the entire app — not just disconnect). Wait until
`NinjaTrader.exe` is fully gone from Task Manager. Relaunch.

### 5. Verify the new DLL loaded

Open the **Control Center → New → Output**, select tab **Output 1**, and
look for the addon's startup line. The new version + new path should be
visible:

```
[RalphFillsExporter] Configure complete version=v2026-05-16-issue253-258 grid_export_dir=C:\Users\Administrator\Documents\backtests — waiting for accounts
```

followed shortly by:

```
[RalphFillsExporter] Active — subscribed to N account(s)
```

**Success signals (both must be true):**
- `version=v2026-05-16-issue253-258` (not the prior `v2026-05-13-issue220`)
- `grid_export_dir=C:\Users\Administrator\Documents\backtests` (not `C:\backtests`)

### 6. Verify the staleness guard fires on synthetic-stall scenarios

The cleanest way to verify the staleness guard is to wait for the next
case where NT silently stops `AccountItemUpdate` for an account — but
that's the bug we're trying to detect and we can't reliably reproduce it
on demand. The deterministic verification options:

**Option A — synthetic stall via NT account disconnect:**
1. In Control Center, right-click an idle Sim101 / Sim account → Disconnect.
2. Wait 6+ minutes.
3. Watch NT Output for `SNAPSHOT_STALE account=Sim101 staleness_min=X.X threshold_min=5.0 skipping_post`.
4. Reconnect the account. After the next `AccountItemUpdate` lands,
   `SNAPSHOT_TICK` should resume posting normally.

**Option B — wait for the natural opportunity:**
The bug surfaces on real accounts during the trading day. Watch
post-market audit verdicts over the next 5 trading days; if no
`SNAPSHOT_STALE` lines fire AND no per-account `observed_at` drifts in
the lag query, the guard is silent because the stall hasn't recurred —
which is fine, it's defensive.

### 7. Run the lag query against dora (the canonical post-deploy check)

```bash
ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c "
SELECT account_name,
       EXTRACT(EPOCH FROM (MAX(received_at) - MAX(observed_at))) / 60 AS lag_min
FROM nt_account_snapshots
WHERE account_name NOT LIKE '\''Sim%'\''
  AND received_at > NOW() - INTERVAL '\''30 minutes'\''
GROUP BY account_name
ORDER BY lag_min DESC;
"'
```

**Pass criteria:** every real (non-Sim) account shows `lag_min < 5`.
Healthy is `lag_min < 0.1`. Anything between 0.1 and 5 indicates a
transient slowdown that will self-recover. Anything ≥ 5 will trip the
guard and stop appearing in the table — that's the intended fallback.

### 8. Rollback (if needed)

Same as `WINDOWS_DEPLOY_220.md` step 8. Restore the
`.bak-YYYY-MM-DD` backup, recompile, restart NT.

---

## Operator follow-up (not part of this PR)

Once the new DLL is loaded and 3+ consecutive successful post-market
audits have run with auto-exports landing direct in `Documents\backtests`,
the operational bridge from gotcha #89 can be retired:

- **Windows scheduled task** `CopyDailyNTGridCsv` is now redundant — the
  addon writes direct to the Syncthing-watched folder. It can be left in
  place as a no-op (it'll find nothing to copy in `C:\backtests`) or
  unregistered via `Unregister-ScheduledTask -TaskName CopyDailyNTGridCsv`.
- **Mac LaunchAgent** `com.ralph.nt-grid-rsync-to-dora` remains useful —
  it's the Mac→dora hop, independent of the Windows→Mac Syncthing hop.

This PR deliberately does NOT delete `CopyDailyNTGridCsv` — that's
operator action after verification, per #258's "DO NOT delete the
scheduled task in this PR" instruction. Track at follow-up.

---

## Verification — what success looks like

The day after this deploy lands:

- ✅ NT Output tab shows
  `version=v2026-05-16-issue253-258 grid_export_dir=C:\Users\Administrator\Documents\backtests`
  at startup.
- ✅ `~/live/ninjatrader/backtests/` on Mac shows a new file dated TODAY,
  named `NinjaTrader Grid YYYY-MM-DD HH-MM PM.csv`, with a 4:05–4:07 PM
  timestamp — synced direct from Windows `Documents\backtests`.
- ✅ Same file present on dora at `~/live/ninjatrader/backtests/`.
- ✅ Post-market audit JSONL at
  `~/.claude/PAI/MEMORY/REPORTS/post-market/` shows verdict `PASS` (or
  `FAIL` on real bugs) — **never** `⚠️ PARTIAL` with `AUDIT_CSV_SKIPPED=true`.
- ✅ Lag query (step 7) shows all real accounts with `lag_min < 5`.
- ✅ No `SNAPSHOT_STALE` lines in NT Output OR — if any fire — the
  affected account drops out of the dashboard (em-dash) and operator
  knows to restart NT.

---

## Related

- Issue #253 — staleness guard.
- Issue #258 — Syncthing folder consolidation.
- PR #244 / issue #240A — `AccountHealthCell` graceful-degradation
  contract that this fix re-enables.
- PR #209 / issue #201 — original snapshot push (no staleness handling).
- Gotcha #80 + #89 (`docs/GOTCHAS.md`) — folder-path investigation.
- `WINDOWS_DEPLOY_220.md` — prior deploy that this one supersedes for the
  path-target piece.
