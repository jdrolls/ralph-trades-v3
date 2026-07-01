# Windows Deploy — RalphFillsExporter (issue #220)

> Runbook for reloading the NT addon on the Windows NinjaTrader host so the
> auto-export Grid CSV lands in `C:\backtests\` (Syncthing-watched) instead of
> the un-synced `%USERPROFILE%\live\ninjatrader\backtests\`.

---

## What changed

`services/nt-webhook/RalphFillsExporter.cs` had two hardcoded path locations
that wrote the auto-export Grid CSV to `%USERPROFILE%\live\ninjatrader\backtests\`
on the Windows NT host. That folder is NOT under Syncthing's watched set, so
every auto-exported CSV was stranded on the Windows box and never reached Mac
or dora. The path was corrected to literal `@"C:\backtests"` (the
Syncthing-watched folder) in PR #187. A new `ADDON_VERSION` constant
(`v2026-05-13-issue220`) has been added so the running DLL version is visible
in the NT Output tab on every load and every grid export.

The defensive `Directory.CreateDirectory(@"C:\backtests")` call in
`EnsureBacktestsDir()` is already present — a missing directory will be
created at addon startup.

## Why it matters

Until the new DLL is recompiled and reloaded on the Windows host, every
post-market audit at 20:30 UTC will continue to ship as `⚠️ PARTIAL` with
`AUDIT_CSV_SKIPPED=true`. This deploy is the only thing standing between
us and PASS/FAIL verdicts on every weekday close.

---

## What you need to do on the Windows host

### 1. Get the latest source onto the Windows machine

How you pull the C# source onto the Windows host depends on how it's set up
on that machine — I can't tell from this side. Pick whichever applies:

**Option A — git on Windows:**
```powershell
cd C:\path\to\ralph-trades-v3
git pull --ff-only origin main
```

**Option B — Syncthing-synced source folder:**
The repo is replicated by Syncthing onto the Windows host. Confirm in the
Syncthing UI that the `ralph-trades-v3` folder is "Up to Date" — no extra
step needed.

**Option C — manual copy:**
Open `services\nt-webhook\RalphFillsExporter.cs` from the latest source
(GitHub or any synced copy) and copy it directly to the NinjaTrader addon
location in step 3.

> **Uncertainty flag:** I don't know which of A/B/C is your current setup on
> the Windows machine. Pick the one that matches.

### 2. Copy the .cs source into NinjaTrader's addon folder

The header of `RalphFillsExporter.cs` documents this location explicitly:

```
%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
```

Concretely, that's typically:
```
C:\Users\<your-username>\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
```

**Before overwriting**, make a dated backup of the currently-loaded file:

```powershell
$dst = "$env:USERPROFILE\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs"
Copy-Item $dst "$dst.bak-$(Get-Date -Format yyyy-MM-dd)"
```

Then copy the new file over the old one.

### 3. Compile inside NinjaTrader (NinjaScript Editor — F5)

This project does **NOT** use Visual Studio, `dotnet build`, or `msbuild`.
NinjaTrader compiles AddOns in-process via the NinjaScript Editor. From
the addon header (`RalphFillsExporter.cs:8`):

> In NinjaScript Editor press F5 to compile, then restart NinjaTrader.

Steps:
1. In NinjaTrader, open the **NinjaScript Editor** (Tools → NinjaScript Editor,
   or the keyboard shortcut if you've set one).
2. In the file tree on the left, navigate to `AddOns → RalphFillsExporter.cs`
   and open it.
3. Press **F5** to compile.
4. Watch the Errors window at the bottom of the Editor. **Zero errors** is
   the success signal. Warnings are OK.

> **Uncertainty flag:** If F5 produces compile errors you don't expect,
> stop the deploy, copy the `.bak-YYYY-MM-DD` file back over, and ping me
> with the error text. Do not restart NinjaTrader on a broken compile —
> the addon will fail to load and you'll lose fill-export coverage.

### 4. Restart NinjaTrader

NinjaScript compiles the addon DLL in-process, but the AddOn lifecycle only
re-binds on a fresh NT start. So:

1. **File → Exit** (close the entire NinjaTrader app — not just disconnect).
2. Wait until the NT process is fully gone (check Task Manager if you want
   to be sure — there should be NO `NinjaTrader.exe` running).
3. Relaunch NinjaTrader.

### 5. Verify the new DLL loaded

Open the **Control Center → New → Output**, select tab **Output 1**, and
look for the addon's startup line. The new version constant makes this
trivial — the log line at startup is now:

```
[RalphFillsExporter] Configure complete version=v2026-05-13-issue220 grid_export_dir=C:\backtests — waiting for accounts
```

followed shortly by:

```
[RalphFillsExporter] Active — subscribed to N account(s)
```

**Success signal:** the `version=v2026-05-13-issue220` string is in the
Output tab. If you see an older `Configure complete — waiting for accounts`
without a `version=` segment, the OLD DLL is still loaded — re-do step 2
(the file copy probably didn't land in the right folder) and restart NT
again.

### 6. Wait for next session close (or force a grid export)

The addon fires `FireGridExport` on the next polling tick at or after
**16:05 ET** on a weekday. There is no manual export endpoint built into
the addon — you wait for the natural fire.

If you want to test before market close, you can run an evening "no-fill"
test: simply wait until 16:06 ET on the next trading day and check.
Holidays / weekends are explicitly skipped (`MaybeFireGridExport()`).

### 7. Verify the CSV landed

After 16:05 ET on the next trading day:

**On Windows (the source):**
```powershell
dir C:\backtests\
```
You should see `NinjaTrader Grid 2026-MM-DD HH-MM PM.csv` with today's
date and a 4:05 PM timestamp.

**On Mac (Syncthing target — typically syncs in <30s):**
```bash
ls -la ~/live/ninjatrader/backtests/ | grep "$(date +%Y-%m-%d)"
```

**On dora (Syncthing target):**
```bash
ssh ralph-live 'ls -la ~/live/ninjatrader/backtests/ | grep "$(date +%Y-%m-%d)"'
```

You should also see the `GRID_EXPORT_DONE` log line in the NT Output tab
with the version stamp:

```
[RalphFillsExporter] GRID_EXPORT_DONE file=NinjaTrader Grid 2026-MM-DD 04-05 PM.csv rows=N session_date=2026-MM-DD dir=C:\backtests version=v2026-05-13-issue220
```

---

## Rollback

If anything goes sideways after restart (addon fails to load, NT crashes,
unexpected behavior):

1. **Close NinjaTrader.**
2. Restore the backup you took in step 2:
   ```powershell
   $dst = "$env:USERPROFILE\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs"
   Copy-Item "$dst.bak-$(Get-Date -Format yyyy-MM-dd)" $dst -Force
   ```
3. Open NinjaScript Editor, open the file, press **F5** to recompile the
   old version.
4. Restart NinjaTrader.
5. Ping me with the failure mode so we can debug before redeploy.

The rollback puts you back to where you are right now: auto-export writing
to the un-synced UserProfile folder, audit shipping as PARTIAL, manual
exports still required to bridge the gap. That's the baseline — rolling
back is safe.

---

## Verification — what success looks like

The day after this deploy lands:

- ✅ `~/live/ninjatrader/backtests/` on Mac shows a new file dated TODAY,
  named `NinjaTrader Grid YYYY-MM-DD HH-MM PM.csv`, with a 4:05–4:07 PM
  timestamp.
- ✅ Same file present on dora at `~/live/ninjatrader/backtests/`.
- ✅ Post-market audit JSONL at `~/.claude/PAI/MEMORY/REPORTS/post-market/`
  shows verdict `PASS` (or `FAIL` on real bugs) — **never** `⚠️ PARTIAL`
  with `AUDIT_CSV_SKIPPED=true`.
- ✅ Five consecutive weekdays of clean automatic exports with zero
  manual intervention confirms the fix is durable.

If you see `AUDIT_CSV_SKIPPED=true` again the day after deploy:
1. Check the NT Output tab for the `GRID_EXPORT_DONE` line — confirms the
   addon fired.
2. If the export fired but the file didn't reach Mac, the issue is
   Syncthing, not the addon. Check the Syncthing UI for `C:\backtests`
   folder sync state on both ends.
3. If the export didn't fire at all, the new DLL didn't load — re-verify
   step 5 in the NT Output tab.

---

## Related

- Issue #220 — this deploy.
- PR #187 — the C# code fix that landed in main.
- Gotcha #80 (`CLAUDE.md`) — the original investigation that pinpointed
  the wrong-folder bug.
- Issue #219 — auto-filed PARTIAL audit for 2026-05-13 that triggered #220.
