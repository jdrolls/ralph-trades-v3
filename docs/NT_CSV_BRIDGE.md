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
  future remote-user change), then **verifies the effect** (Grid CSVs actually present
  on the remote). **Fails loud** — non-zero exit **and** a Telegram alert — so it can
  never rot silently again.
- **`scripts/launchd/com.ralph.nt-grid-rsync-to-dora.plist`** — version-controlled
  launchd source of truth; delegates to the script instead of an inline rsync. Runs
  daily 14:30 MT (after Syncthing delivers the 14:05 CSV, before the ~16:00 MT / 22:00
  UTC orchestrator recheck `run_nt_csv_recheck.sh`).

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
