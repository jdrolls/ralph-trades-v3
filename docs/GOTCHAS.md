# Critical Gotchas

> Operational landmines accumulated across Ralph Trades development. Original numbering preserved so historical PR/issue/commit references stay intact. Grouped by subsystem.
>
> **Numbering note:** Two gotchas were originally tagged `#79` in CLAUDE.md (a collision). The second one ("Prop balance auto-update") is labeled `#79b` here. `#75` was also inserted out of order historically — kept at its original number.
>
> **Where rules live:** the highest-blast-radius gotchas (rsync .env, sudo-systemctl distinction, atomic-restart trap, dashboard build flow, `signal` variable shadowing, mode-filtering, etc.) are also mirrored inline in `CLAUDE.md` so they load on every session. Everything else lives here and is read on demand.

## Engine (Python coordinator + workers)

**1. DB Schema Sync** — After any `parameter_schema` change: `TRUNCATE optimizer_state; systemctl --user restart ralph-engine`.

**2. System vs User Systemd** — System-level `ralph-engine.service` is DISABLED. Always `systemctl --user`. If 30+ processes: `sudo systemctl status ralph-engine`.

**3. Engine Logs via Journal** — `journalctl --user -u ralph-engine -f`. Old `engine.log` no longer exists — do not recreate.

**4. Config Caching** — Workers cache settings at startup. `.env` or `config.py` changes require FULL restart.

**5. Atomic Restart + Zombie Prevention** — Use separate SSH commands: `stop` then `start` (never `&&` chained). Engine `ExecStartPre` calls `scripts/cleanup-stray-coordinators.sh` **by path** — **NEVER inline `pkill -f "src.coordinator"`** in a wrapper; the wrapper's argv self-matches and SIGTERMs its own parent (crash loop, 2026-04-17, 83+ restarts). Never use `restart_all.sh` for the engine — escapes systemd cgroup. Service has `KillMode=control-group`, `TimeoutStopSec=120`.

**9. Score Fields (V5.1)** — Dual-mode: eval uses `score_for_eval()` (pass_rate × speed), PA uses `score_for_pa()` (survival_rate × avg_extraction). `optimization_score` stores mode-specific score. `optimization_mode` on `runs`, `winner_mode` on `winners`. V5.1 stats: `run_timestamp >= '2026-03-15 13:46:00'`. 50K accounts.

**10. Dual-Mode Engine (V5.1)** — Two independent loops: eval (default 5) and PA (default 7) workers with separate TS bandits + Bayesian optimizers. `mode.json` controls allocation. Dashboard WorkerControl adjusts live.

**11. Self-Maintaining Engine (V5.1.3)** — Coordinator auto-scales workers by cgroup memory (shed >80%, add <60% sustained 5 checks), cleans empty `optimizer_state` rows every 10 min, limits unfreezing to 50/restart. MemoryMax=28GB.

**12. Mode-Filtering is Critical (V5.1)** — EVERY DB query touching runs/bandits/optimizer_state MUST filter by `optimization_mode`/`mode`. Missing filter on `check_duplicate()` looped PA workers forever; missing on `count_trials()` broke exploration floors.

**15. Category Leaderboard Scoring** — Category views use `optimization_score` (not `apex_potential_score`). `category_leaderboard` excludes `archived` AND `winner_mode IS NULL`.

## Live Executor (ralph-live)

**8. Live Executor is System-Level** — `ralph-live.service` requires `sudo systemctl` (NOT `--user`). Logs: `journalctl -u ralph-live -f` (V4.1.14 switched from file-append to journal — old `live-executor.log` no longer written; do not rely on it).

**16. Faithful Execution Rules (V4.0.6+)** — (1) MTF strategies receive `{"1m": df, "Xm": df_htf}` dict, not bare DataFrame. (2) Entries only when `current_position == 0` (flat gate). (3) CrossTrade TP/SL in ticks natively; Tradovate needs `tp_points = tp_ticks * tick_size`.

**18. Executor Hot-Reload (V4.1)** — Polls DB every 60s for strategy changes. Wait up to 60s after dashboard enable.

**19. Exit Price IBKR Bar Lookup (V4.1)** — ALWAYS use `strategy.instrument_id` (e.g. `ES.v.0`) for IBKR bar lookup, NOT `live_instrument_id` (`MES.v.0`). IBKR subscribes to base instruments only — wrong id → empty bars → exit_price=0 → P&L never recorded. Same in `_update_position_prices()`.

**21. Base Timeframe Resampling + Bar Limits (V4.1.1/V4.1.3)** — Single-TF strategies with `base_timeframe != "1m"`: executor resamples 1m. Bar limit `max(500, 100 * tf_minutes)`. HTF EMA warmup: `bar_limit = max(base_limit, htf_ema_period * 3 * htf_minutes)`.

**25. Executor Restart via SSH** — `ssh dora 'sudo systemctl restart ralph-live'` works passwordlessly (restart-only sudoers rule). `status`/`journalctl` still need a tty.

**29. Session Flatten: Snapshot + Sweep (V4.1.6)** — Executor builds `_strategies_to_flatten` snapshot before loop. Post-session sweep catches `!is_active() && current_position != 0`. After flatten, verifies closed (3s, 3 retries, Telegram alert if open).

**30. Failure Handling (V4.1.2)** — 3 consecutive rejections → 30-min cooldown. Daily counter alerts at 10+/strategy. Recovery: 60s extra cooldown.

**33. Mid-Session Restart Hardening (V4.1.7)** — On restart: queries `live_positions` for actual daily P&L, replays signal history for warmup, checks last 3 bars for signals, `risk_block_breakdown` log shows blocking gate.

**36. Watchdog + Bar Staleness (V4.1.4/V4.1.5)** — Separate `_watchdog_loop()` asyncio task. `executor_heartbeat` every 30s; loop stalled >5 min → SIGTERM then SIGKILL. Auto-resubscribes IBKR instruments stale 5+ min (session-aware: 8 AM–6 PM ET).

**37. V4.1.9 Executor Behavior** — Max 10 entries/day per strategy. No new entries within 30 min of session end. Daily bar export to `engine/data/daily_bars/{YYYYMMDD}_{SYMBOL}.parquet` after close.

**43. NEVER name variable `signal` inside `executor.py:run()`** — `import signal` is module-top for SIGTERM handler. Local `signal =` shadows stdlib → `UnboundLocalError` at every `signal.SIGTERM` ref. **Result variable MUST be `trade_signal`**. Comment in code.

**48. `SessionConfig` Field is `end_time`, NOT `session_end`** — Dataclass uses `start_time`/`end_time`. `session_start`/`session_end` don't exist → AttributeError crash-loop invisible to watchdog heartbeat.

**51. Signal-Bar Dedup + Trade Cooldown (V4.1.12)** — `_last_entry_bar_time` per strategy; skips same bar after exit (matches backtester one-trade-per-bar). Post-trade cooldown: 60s for 1m, 300s for 5m, 900s for 15m+.

**52. Post-Session Fill Gate (V4.1.13)** — `_check_fills_crosstrade()` gates pending orders after session end: real CT fill → flatten; no fill → discard. `PYTHONUNBUFFERED=1` in service file ensures log flush.

**53. ORB Strategy Fires All Day** — `orb` entries continue throughout full session. `range_period × base_timeframe` establishes bias only. s54 fires ~25 trades/day. Verify win rate + R:R, not entry timing.

**59. Fast-Poll Entry Fill Detection (V4.1.15)** — `_fast_poll_after_send()` fires at T+1.0/2.5/4.0s after every bracket. Catches entry+SL trades closing inside the 5s `_check_fills_crosstrade` poll window. Before fix: 8.4–18% race-miss. After: 0%. **`live_orders.order_type`/`.status` use Title Case** (`'Bracket'`, `'Filled'`, `'Cancelled'`) — match case in SQL or use `ILIKE`.

**60. Daily Bar Export Completeness Check + Gap Fill (V4.1.17)** — `_export_daily_bars_per_instrument()` (async) checks `last_bar_time >= session_end - 5min`. If short: `IBKRFeed.fetch_gap_bars()` (one-shot `keepUpToDate=False`), merges, writes. Fires `daily_bar_export_short` log + Telegram alert if still short. Partial parquet always written. Watchdog stale-bar window 16→17 ET.

**63. Bar Export Pre-Session Guard (V4.1.18)** — `_export_daily_bars_per_instrument` gates on `datetime.utcnow() >= session_end_utc`, NOT `not is_active()`. Pre-session `is_active()` is False → would falsely trigger export, burn `_bars_exported_today`, real post-session export skipped. Log `daily_bar_export_no_bars` on empty; set flag before `continue`.

**64. Periodic Position Reconcile + Immediate Rejection Alert (V4.1.18)** — `_reconcile_positions()` every 300s during active sessions (CT-only). `_last_reconcile_check = monotonic()` after startup defers first call by 5min. Mismatch → `_notify_reconcile_mismatch()` Telegram, deduped 300s/strategy. Entry-rejection alert fires on 1st rejection (was 10+).

**65. NT Recovery Exit-Fill Linking (V4.1.20)** — `_try_nt_execution_recovery` fires up to 120s after NT execution. Reconciler 60s window can't bridge → orphaned exits. Fix: after `_close_position`, query position back and set `matched_position_id` + `reconciled_at` directly (`AND reconciled_at IS NULL` guard). Also: `current_position = 0` + `_save_strategy_state` after nt_recovery `_close_position` — open+close in one shot, fill-send already incremented counter.

**68. Bar-Range SL-Proximity Guard (V4.1.24)** — `execute_signal()` skips entries where signal bar's range covers SL: LONG `bar_low ≤ entry − sl_dist`; SHORT `bar_high ≥ entry + sl_dist`. Prevents sub-tick churn (S74 sl=2 on 15m QM, avg 6s; S75 sl=5 on 5m YM, avg 14s). Fail-safe: no IBKR bar → guard bypassed. Uses latest 1m IBKR bar at signal time.

## CrossTrade Integration

**17. CrossTrade Integration (V4.1)** — Webhook: semicolon-delimited `key=value` (NOT JSON). Instrument: `{BASE} {MM-YY}` (e.g. `MES 06-26`). Config: `CROSSTRADE_SECRET_KEY`, `CROSSTRADE_WEBHOOK_URL`, `RALPH_LIVE_BROKER=crosstrade`. 5 sim accounts SimRalph-1..5; SimRalph-1 copy-trades to APEX PA.

**22. CrossTrade REST API Filtering** — `/positions?account=X` and `/orders?account=X` are BROKEN — return all data. Filter client-side by `account` field. `/executions` returns 404. `cancelallorders` webhook is GLOBAL — cancels ALL orders on ALL accounts. `closeposition` IS account-scoped.

**28. Computed Exit Prices (V4.1.2/V4.1.14)** — CT `/executions` returns 404. Executor computes exit from `entry ± (tp/sl_ticks × tick_size)`, uses IBKR bar direction. If >50 ticks from IBKR close, falls back to IBKR close — UNLESS `|ibkr_close - entry| > max(tp,sl)_ticks × 10`, treats IBKR bar as bogus (V4.1.14 fix for 2026-04-17 Alpha Monk $5170 phantom: IBKR returned 80.2 on CL while market at 83.27).

**35. `_QUARTERLY` Set Must Include All Quarterly Instruments** — In `engine/src/crosstrade/trading.py`. Missing → wrong month → "Instrument not found." Quarterly: ES/MES/NQ/MNQ/YM/MYM/RTY/M2K/UB/ZB/ZN/ZT/6A/6B/6C/6E/6J/6S + micros.

**70. CT order IDs are UUID strings — `live_positions.{stop,take_profit}_order_id` is TEXT (V4.1.25)** — CT `/orders` returns 32-char hex UUIDs, NOT integers. Pre-V4.1.25 `_try_save_bracket_order_ids()` cast `int(o_id)` and crashed `ValueError` (caught, but IDs silently NULL since V4.1.19). Consumers: post-restart protective-order cancellation (issue #100 RC2), V4.1.23 reconciler bracket-exit `order_id` direct match. Fix: columns INTEGER→TEXT via `scripts/migrate_v4-1-25_text_order_ids.sql`; ORM `Mapped[Optional[str]]`; executor stores `str(o_id)`. **Migration order: SQL first, then redeploy.**

## IBKR / Market Data

**13. IBKR Data Backfill** — 7 instruments (ZS/ZL/ZW/ZC/ZM/MET/6S) disabled until backfilled. Timer: `ralph-sunday-ibkr-backfill.timer` (Sun 22:30 UTC). Manual: `python3 scripts/ibkr_backfill.py --instruments ZS,ZL --wait-for-gateway`. Cache health (no IB Gateway): `python3 scripts/refresh_parquet_cache.py`.

**26. Disabled Instruments Need `active=false` in DB** — `UPDATE instruments SET active = false WHERE id IN ('ZS','ZL','ZW','ZC','ZM','MET','6S');` Missing-data blacklist is in-memory (lost on restart) — `active=true` wastes cycles.

**27. Health Check + Data Freshness** — `scripts/live-trading-check.sh` (every 30 min Mon-Fri + Sun): CT API, NT data rejections, IBKR bar staleness (>3d), stuck-reconnect (2h). `health-check.sh` (daily 12:00 UTC) globs all 38 `*_stitched.parquet` — DELETE orphaned parquets when removing instruments. Standalone diagnosis: `python3 scripts/refresh_parquet_cache.py`.

**34. Graceful IBKR Shutdown + CLOSE-WAIT Recovery (V4.1.8)** — SIGTERM → `_graceful_shutdown()` for clean disconnect. Systemd: `KillMode=mixed`, `TimeoutStopSec=15`. Pre-connect: ≥10 CLOSE-WAIT zombies → auto-restart Docker gateway.

**39. Winner Revalidation** — `scripts/revalidate_winners.py --check --live` re-backtests active winners. Run after IBKR backfill.

**40. Winner Score Tracking (V4.1.9)** — Four scores: `apex_potential_score` (original, never overwritten), `fresh_score`, `forward_score`, `recent_score` (30d). Score is `min(100, (net_profit/max_drawdown)*20)` — NOT comparable to `apex_potential_score`. Weekly refresh: `ralph-winner-refresh.timer` (Mon 11:00 UTC).

**41. Weekend Bulk Refresh (V4.1.14)** — Friday 22:00 UTC: stop engine, IBKR backfill (`timeout 21600`=6h), `bulk_refresh_winners.py --stale-days 1` (`timeout 36000`=10h), restart via EXIT trap. Service `TimeoutStartSec=43200`. Big-winner instruments (NG 517, 6J 414) can hit 10h cap; daily `ralph-winner-reeval.timer` covers stragglers. Services need explicit `Environment=POSTGRES_*` directives — EnvironmentFile alone silently fails.

**42. IBKR Stuck-Reconnect Self-Healing (V4.1.10)** — After `STUCK_RECONNECT_THRESHOLD=5` failures (~5 min), `connect()` auto-restarts Docker gateway and resets counter. Suppressed during 23:45-00:15 ET maintenance. One-time Telegram alert per stuck episode.

**61. Discovery Data vs Databento Scoring — Two Pipelines** — (1) **Discovery**: NT `.txt` exports → `nt_exports/cache/*_stitched.parquet`, supplemented by `scripts/ibkr_backfill.py`. (2) **Scoring**: Databento parquet at `~/vault/Trading/data/cache/*.parquet`, used only by `bulk_refresh_winners.py` and `firm_score_worker.py`. Dashboard "Databento-era" cutoff `2026-04-26 15:11 UTC` is a SCORING boundary, not discovery. Clarify pipeline before acting on "Databento data."

**62. Reset Learning State After Major Data Source Change** — `bandit_weights` and `optimizer_state` accumulate. After contaminated/stale prior data: `TRUNCATE bandit_weights; TRUNCATE optimizer_state;` then restart. Engine re-seeds Bayesian from existing `runs` rows (V5.1.2 fix) — won't cold-start. Last reset: 2026-04-29 (NT data ended 2026-01-29).

**75. IBKR keepUpToDate Three-Layer Defense (V4.1.29 — issue #159)** — `reqHistoricalDataAsync(keepUpToDate=True)` silently stops invoking the bar callback feed-wide on some session days (2026-04-28, 2026-05-01: 9 instruments). Trap: live exits keep firing on point-in-time fetches while rolling buffer for daily-bar export is frozen for hours. Three layers: (1) `_pre_export_resubscribe_check` every main-loop tick in `[session_end - lead_minutes (default 10), session_end)` per instrument; force-resubscribes any stale per `md_feed.get_stale_instruments(max_age_seconds=180)`; idempotent per `(instrument, today_iso)`; `asyncio.wait_for(timeout=15)`; respects 17–18 ET maintenance + watchdog cooldown. (2) Watchdog stale-sweep: per-instrument cooldown 300s (`ralph_watchdog_resubscribe_cooldown_seconds`); shared with pre-export check. (3) `IBKRFeed.fetch_gap_bars(max_chunk_hours=1)` — splits into hour chunks with 0.3s pacing, advances cursor `chunk_end + 60s`, merges per-chunk; default behavior unchanged. Telegram formatter pinned by `tests/test_bar_export_alert.py` — renders `gap_minutes` parameter verbatim.

**76. `--reenable` in backfill scripts must be conditional on per-instrument success (issue #174)** — `ibkr_backfill.py --reenable` previously re-enabled instruments unconditionally after each Sunday backfill, even when those instruments returned `no_data`. This created a perpetual-alert cycle: disable → re-enable Sunday → stale alert resumes every 30 min. Fix: reenable only instruments where `results[id]["status"] == "ok"`. When adding new `--reenable` calls in any script, always filter against the per-instrument result status. Instruments that return no_data stay `active=false` until the underlying IBKR subscription/availability issue is resolved.

**77. Health check staleness loop must skip `active=false` instruments (issue #174)** — `live-trading-check.sh` section 7b loops over ALL `*_stitched.parquet` files in cache, regardless of whether the instrument is still active in the DB. Orphaned parquets (e.g. SIL removed from INSTRUMENT_MAP but parquet still on disk) and intentionally disabled instruments both produce false stale alerts. Fix: query `SPLIT_PART(id, '.', 1) FROM instruments WHERE active = false` before the loop; `is_inactive()` helper short-circuits per-parquet check. Always maintain this filter when modifying the staleness block.

**85. IBKR stale-bar watchdog must key off completed bars, not in-progress keepUpToDate ticks (V4.1.35 / issue #215).** On 2026-04-28, 2026-05-01, and 2026-05-12, IBKR kept emitting in-progress updates for the current unfinished minute while silently stopping delivery of completed 1-minute bars; `_on_bar_update` was refreshing `_last_bar_update` on every callback, so the watchdog saw a fresh monotonic heartbeat and missed 5-hour blind spots. Fix: move the `_last_bar_update` write inside the `has_new_bar` path only, because `has_new_bar=True` is the load-bearing signal that a completed bar arrived. Belt-and-suspenders: `get_stale_instruments()` still uses the monotonic check first, then also verifies the buffered last bar timestamp is within `max_age_seconds` of UTC wall clock so stale content is flagged even if callback timing looks healthy.

## NinjaTrader Integration

**23. NinjaTrader Sim Data Subscriptions** — Sim accounts need open chart or Market Analyzer per instrument. Without it: "Market data unavailable." NG drops subscription often.

**67. NT Reconciler `instr_like` Must Use `base_symbol()`, NOT `normalize_instrument()` (V4.1.22)** — Reconciler uses `base_symbol(instrument) + "%"` against `live_orders.contract_symbol`/`live_positions.contract_symbol`. DB stores executor's translated micro (`MES.v.0`/`MES`), NOT strategy's standard (`ES`). `normalize_instrument()` maps "MES"→"ES" → `LIKE 'ES%'` always fails for micros. Also: `POSITION_MATCH_SQL` needs `ABS(p.quantity)` — Shorts store negative; without ABS, capacity check is always FALSE.

**69. Pre-Session NT Test Fills → `pre_session_test` (V4.1.24)** — NT fires connectivity-test trades on ALL accounts ~12:33–12:52 UTC (before 14:30 UTC / 09:30 ET). Reconciler classifies unmatched fills with `nt_time < 14:30 UTC` as `pre_session_test` (excluded from orphan counter). Uses fill's `nt_time`, NOT `now_utc`. `RalphFillsExporter.cs` logs `PRESESSION_FILL` + sets `is_pre_session: true`. Do NOT re-add account filtering to RalphFillsExporter (issue #126 regression).

**71. NT CSV Selection Uses Proximity, Not Recency (issue #147)** — `post_market_audit.py`'s `find_nt_csv_for_date()` picks CSV closest to `target_date` within 1 day, not newest. Old `(date DESC, mtime DESC)` sort let backtest grid CSVs win → 60 false-positive `F_BUG_PHANTOM_DB_FILL`. New sort: `(days_proximity ASC, mtime DESC)` with `> 1 day` guard. Accepts `target_date + 1` only for midnight-straddle.

**72. Partial-Fill Exit Orphans → `partial_fill` Sibling Detection (V4.1.26)** — NT splits bracket SL/TP into multiple partial fills (qty=2 + qty=3 for 5-contract pos). Subsequent partials fail normal match → permanent orphans (~2/day on S75). Fix: `try_match_as_partial_fill()` runs BEFORE grace-period classification; finds sibling `nt_executions` (same account/instrument/side within `PARTIAL_FILL_WINDOW_SECONDS` default 2s) with `matched_position_id` set. Ambiguity: 2 siblings → 2 different positions → refuse (bail not guess). Stats counter `partial_fill` separate from `orphan`.

**73. `nt_executions.classification` Persists Reconciler's Verdict (V4.1.27)** — Reconciler classifies into 7 buckets (`matched_order`, `matched_position`, `mirror`, `pre_session_test`, `possibly_external`, `partial_fill`, `orphan`); old audit SQL derived 6 on-the-fly, lumping 3 into `orphan` (2026-04-29: 14 real → 48 reported). Fix: `scripts/migrate_v4-1-27_classification_column.sql` adds TEXT column + 2 indexes + backfill. Reconciler writes label inline with `reconciled_at = NOW()`. **Migration order: SQL first, redeploy reconciler second** — reconciler not forward-compat without column. PAI skill workflows `PostMarketCheck/Audit.md` and `PreMarketCheck/Check.md` updated in lockstep.

**80. NT Grid CSV is auto-exported by RalphFillsExporter at 16:05 ET — output path is `C:\backtests\` on the Windows NT host, NOT `%USERPROFILE%\live\ninjatrader\backtests\`.** `services/nt-webhook/RalphFillsExporter.cs` buffers every `Account.ExecutionUpdate` event into `_execBuffer` and fires `FireGridExport` at 16:05 ET (1-min polling timer). The C# source as of 2026-05-06 hardcodes `Environment.GetFolderPath(SpecialFolder.UserProfile) + "\live\ninjatrader\backtests"` (lines 302-304 and 350-351) — **this is wrong for our host**. The Syncthing-watched folder on the Windows server is `C:\backtests\`, so any export to the UserProfile path is stranded and never propagates to Mac (`~/live/ninjatrader/backtests/`) or dora. On 2026-05-06 the export fired (`GRID_EXPORT_DONE rows=104`) but the produced `NinjaTrader Grid 2026-05-06 04-05 PM.csv` was written to the wrong folder and the 20:30 UTC audit ran without a CSV cross-reference. Verdict from `nt_executions.classification` was still authoritative (0 orphans), but the second layer was lost. **Fix:** change the path constant to `@"C:\backtests"` in both spots and recompile the addon. Until then, manual exports landing in `C:\backtests\` are the only ones that sync. `post_market_audit.py`'s `find_nt_csv_for_date()` picks up whichever CSV reaches Mac/dora before the 20:30 UTC cron. On holidays (no fills), a header-only CSV is written — `parse_nt_executions` returns `[]` and the audit reports zero NT fills (expected). The C# source fix is committed, but the DLL on the Windows NinjaTrader host still must be recompiled and reloaded in NinjaTrader before the auto-export lands in the synced folder. **2026-05-14 update:** gotcha #80's assumption that "Syncthing watches `C:\backtests\`" was wrong for this Windows host. The 2026-05-13 DLL recompile correctly retargeted the addon at `C:\backtests\` — confirmed exports landing there daily — but the actual Syncthing folder path on this host is `C:\Users\Administrator\Documents\backtests` (configured for legacy manual UI exports). Result: 7+ days of auto-exports stranded on Windows. See gotcha #89 for the operational fix.

**89. NT auto-export → Syncthing path mismatch on this host is bridged by a Windows scheduled task + Mac LaunchAgent (2026-05-14, issue #242).** RalphFillsExporter writes to `C:\backtests\` per gotcha #80's intent, but Syncthing on `ninjatrader-jdr` was historically configured to watch `C:\Users\Administrator\Documents\backtests` (where NT's UI "Export to CSV" defaults). Closing the gap with a path change risked dumping ~8,000 legacy `Executions_*.csv` files onto Mac/dora. **Operational fix shipped:** (1) Windows scheduled task `CopyDailyNTGridCsv` runs `C:\Users\Administrator\Scripts\Copy-DailyGridCsv.ps1` daily at 15:15 CT (= 16:15 ET, 10 min after addon export). The script copies `NinjaTrader Grid YYYY-MM-DD *.csv` from `C:\backtests\` → `Documents\backtests\` idempotently, logs to `Documents\backtests\.copy-daily-grid.log`. Registered with `SYSTEM` principal so it runs without a logged-in user. (2) Mac LaunchAgent `com.ralph.nt-grid-rsync-to-dora` at `~/Library/LaunchAgents/` runs `rsync -avz --update ~/live/ninjatrader/backtests/ dora:/home/administrator/live/ninjatrader/backtests/` daily at 14:30 MDT (15 min after Syncthing has had time to propagate Windows → Mac). Logs at `/tmp/com.ralph.nt-grid-rsync-to-dora.{out,err}.log`. **Verification next session:** post-market audit at 20:30 UTC the day after deploy should ship PASS/FAIL with the CSV cross-reference present (no `AUDIT_CSV_SKIPPED`). If it skips again, check (a) the scheduled task last-result via `Get-ScheduledTaskInfo`, (b) Syncthing sync state for the Backtests folder on Windows, (c) the Mac LaunchAgent log. **Persistent SSH access to Windows** was set up alongside this fix: `ssh nt-windows` works from Mac via Tailscale, OpenSSH server installed via the GitHub sideload (not via DISM `Add-WindowsCapability`, which hung indefinitely on Windows Server 2025 Image Version 10.0.26100 — Windows Update was stuck). Authorized keys live in `C:\ProgramData\ssh\administrators_authorized_keys` because the Windows user is in the Administrators group (Windows OpenSSH treats admins specially — keys in `%USERPROFILE%\.ssh\authorized_keys` are silently ignored for admin accounts).

**88. Bulenox `@RPT-`-prefixed license keys are Rithmic NT-Brokerage entitlements — attach them at ninjatrader.com (account profile), NOT in NT8 via Tools → License Key Management.** When Bulenox provisions a new eval (e.g. `BX103090-04` on 2026-05-13) they issue a fresh per-eval key like `@RPT-BULE-NOX1-TRAD-E319-T6V2-1W53-PG84`. Until the key is attached at the NinjaTrader **account level** (ninjatrader.com → sign in → Account → License Keys → paste → save) and NT8 is fully restarted so the NT-username signin pulls the new entitlement, the Bulenox-Rithmic connection fails with this exact error: **"Bulenox - Rithmic: The IB you are trying to connect to is not authorized to use NinjaTrader with Rithmic for NinjaTrader Brokerage (Logon failed)"**. The entitlement check happens BEFORE credential validation, which is why password rotation and password resets never fix it — the failure looks like an auth error but is actually an unattached entitlement. Distinct from gotcha #87 (admin-only error on Rithmic = blown account): same vendor surface, different root cause. **Diagnostic tell:** the `@RPT-` prefix. Verify settings are System=`Rithmic Paper Trading`, Gateway=`Chicago` for Bulenox EOD/Scaling/DLL accounts — that's canonical, don't change it. If steps still fail after key attach + full NT restart, only then ping Bulenox helpdesk about per-account Rithmic provisioning lag. Verified 2026-05-14 on BX103090-04.

## Dashboard

**7. Dashboard Rebuilds** — Changes invisible until `bun run build` on VPS + restart. `bun` not in PATH for non-interactive SSH — prefix with `export PATH=$HOME/.bun/bin:$PATH`.

**24. Strategy Detail Page** — Stats use `live_positions` (not `live_orders`). Postgres DECIMAL → string in JS — always `Number()`/`parseFloat()` before `.toFixed()`. Positions before 2026-03-25 excluded (pre-V4.0.6 TP/SL bug data).

**54. pgrep gate before `systemctl --user restart ralph-dashboard`** — Restart during in-flight `bun run build`/`next build` picks up half-written `.next/` (no BUILD_ID) → Next.js crashloops via `Restart=always`. Pre-flight: `ssh dora 'pgrep -f "bun run build|next build"'` — wait if any match. API restarts always safe (Bun runs TS at runtime).

**55. `pgrep -f PATTERN` self-matches its own argv** — Polling loops via `until ssh dora 'pgrep -f "X"'` always find themselves → infinite loop. Same family as gotcha #5. **Capture PID first, poll with `kill -0 $PID 2>/dev/null`** — exits cleanly when process gone.

**56. Dashboard build hits "ESLint 6.4.0" → use `--no-lint`** — Despite `eslint@^8.57.0` declared, transitive dep finds ESLint 6 first. Compile succeeds; lint fails; `.next/` left half-built. Workaround: `./node_modules/.bin/next build --no-lint`. TODO: `eslint: { ignoreDuringBuilds: true }` in `dashboard/next.config.js`.

**57. ssh-launched dora builds via `nohup` + captured PID, never `Bash run_in_background`** — Harness auto-backgrounds Bash >15.1KB stdout. Local bash exits, SSH closes, but bun child keeps running on dora. Starting a 2nd build → `.next/` race. **Always:** `nohup ./node_modules/.bin/next build --no-lint > /tmp/build.log 2>&1 & echo "PID: $!"`. Wait via `Monitor` `until ! ssh dora "kill -0 $PID 2>/dev/null"; do sleep 30; done`.

## API

**58. Router Split (PR #78)** — Endpoints in `api/src/routes/{engine,winners,leaderboard,live,prop-farm,learning,health,risk,scaling,home}.ts`. `index.ts` is 60-line bootstrap. Bearer-auth at `api/src/middleware/auth.ts`, attached per-router (mutating routers carry it). When adding an endpoint: pick the router file, attach `authMiddleware` if mutation. Don't put endpoints in `index.ts`.

## Prop Farm / Multi-Firm / Copy-Trade

**44. Prop Farm Tracking (V4.1.11)** — Tables: `prop_farm_accounts`, `prop_farm_payouts`, `prop_farm_decisions`. Dashboard: `/prop-farm`. Sim naming: `SimCT-{Firm}-N` (NT forces `Sim` prefix). Each account → `sim_accounts` + `live_strategies` + `prop_farm_accounts` rows.

**45. Multi-Firm Scoring (V4.1.11)** — `winner_firm_scores` per-winner per-firm. `engine/src/core/firm_configs.py` defines `FirmConfig`. Tradeify's 40% consistency rule drops orb 90%+→<10% eval pass. Batch: `scripts/score_winners_for_firms.py --top 100`. Always check `winner_firm_scores` before deploying non-Apex — Apex scores NOT comparable.

**46. Tradeify Select Rules** — 50K: $3K target, $2K trailing DD (EOD), 40% consistency, 4 std/40 micro contracts. Funded Flex: NO consistency, locked DD, 90/10 split. CRITICAL: cannot trade mini AND micro of same instrument simultaneously.

**47. Contract Size Fractions** — 0.1=1 micro, 0.2=2 micros, 1.0=1 standard. Use micro instrument in NT with corresponding qty.

**49. Active Tradeify Strategies** — s54: Vortex Giant (ORB RTY→M2K x2) on `SimCT-Tradeify-1`, 88% pass, 11.5d. s55: Donchian MNQ on `SimCT-Tradeify-2`, 92% pass, 11d. Always check `winner_firm_scores` before deploying.

**50. CT Account Names Must Exactly Match NT** — NT may add double `Sim` prefix. Verify via CT `/accounts` API before assuming.

**74. Copy-Trade Follower Divergence Detection (V4.1.28 — issue #102)** — V4.1.18 reconciler queried only sim master; real follower accounts (BX/TDFY/MFFU/LTE) can have rejected stops/TPs leaving follower open with no protection (2026-04-29 Bulenox: sim stopped clean, real eval open ~10 min unprotected). Fix: `LiveStrategy.follower_accounts` from `prop_farm_accounts` JOIN at load (status `IN ('eval','pa','active')`). `_check_follower_divergence` polls CT `/positions` (client-side filter per #22), requires 2 consecutive divergent reads ~3s apart (anti-flap). Layers: post-bracket fast-poll at +5s/+15s; periodic reconcile sweep at end of `_reconcile_positions`. Telegram dedup 300s/`(strategy,follower)`; CRITICAL when sim flat AND follower non-zero. Auto-flatten gated by `RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE` (default false); uses CT `closeposition` (account-scoped per #22). All alerts write to `nt_rejection_events` (DB errors swallowed). **Migration order:** apply `scripts/migrate_v4-1-28_rejection_events.sql` BEFORE executor restart.

**79b. Prop balance auto-update (issue #177) — balance write logic must stay in sync.** *(Note: originally also tagged `#79` in CLAUDE.md, colliding with `#79 cross_check_nt`. Renamed to `#79b` here.)* `scripts/update_prop_farm_balances.py` replicates the UPDATE logic from `PATCH /api/prop-farm/accounts/:id/balance` (routes/prop-farm.ts). If you change one, change the other. Fields kept in sync: `current_balance`, `balance_updated_at = NOW()`, `high_water_mark = GREATEST(COALESCE(high_water_mark,0), new_balance)`, `updated_at = NOW()`. Timer fires Mon–Fri 20:05 UTC via `ralph-prop-farm-balance.timer`. Date boundary for P&L: `COALESCE(pa_activation_date, eval_start_date, created_at)` — PA accounts need pa_activation_date as floor to avoid counting eval-phase trades as PA P&L.

**82. Bulenox news-lockout gate is hardcoded — refresh the calendar monthly (V4.1.33 / issue #186).** `engine/src/core/firm_news_calendar.py` ships a hardcoded list `BULENOX_LOCKOUT_WINDOWS` covering 2026-2027 FOMC / CPI / NFP / ECB / Powell pressers / Treasury refunding. Coverage expires — `scripts/refresh_news_calendar.py` is a staleness check (exits non-zero when newest event < today + 30 days). Monthly cron + manual on policy change updates the file. Suppression report at `engine/data/news_suppressions/YYYYMMDD.jsonl`. Live executor gate fires only when a strategy has a Bulenox `follower_firms` entry — sim-only strategies bypass. Adding a new firm: see `docs/prop-farming/11-BULENOX-NEWS-LOCKOUTS.md` "How to add a new firm".

**83. Cross-broker entry-slippage on copy-trade prop deployment is structural for thin-tick high-vol instruments — silver pulled 2026-05-07 (issue #196).** Sixty days of `nt_executions` show median 35.5-tick worse fills for the BX-* PA follower vs `SimCT-Bulenox-2` sim master on SI, P95 130.5 ticks, max 148 ticks. Every other instrument we trade (GC/MES/MCL/MNQ/ES/MYM/M2K/QM) shows median 0 ticks across the same query. Math: a 5-tick SL on SI is 7× below median slippage (follower stops out instantly while sim rides the trade); the SL width that absorbs P95 slippage (130 ticks = $3,263 risk on a single contract) exceeds Bulenox 50K's $2,500 daily loss limit — one losing trade blows the account. **Pre-deployment rule for every new instrument:** measure cross-broker slippage over a 30-day window before follower deployment; require `sl_ticks ≥ 2 × median_slip_ticks` AND `p95_slip_ticks × tick_value × contract_size ≤ 0.5 × DLL`. Failing either floor → sim-only for that account/firm pair. Full rule, query, and re-enable triggers at `docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md`. The migration that removed silver: `scripts/migrate_2026-05-07_pull-silver-deployment.sql`. **Never disable a `live_strategies` row that has an open `live_positions` row** — executor stops monitoring it and the position becomes orphaned. The migration's `DO $$` block raises if a position is open.

**84. Follower divergence check delays must exceed the slowest CT propagation path — Goat Tradovate takes >8s (2026-05-12).** `_post_bracket_follower_check` fires at T+20s/T+50s with a 10s anti-flap reconfirm. Original T+5s/T+15s with 3s anti-flap caused false-positive alerts: Goat Tradovate (Tradovate broker) propagates copy-trade fills to the CT API in 10-15s, so both anti-flap reads saw `+0` before the fill landed. Real missed fills persist far longer than 20s — false positives don't. If adding a new broker/firm, check its copy-trade propagation latency before trusting divergence alerts; if you see consistent false-positives on entries, the propagation delay exceeds the check window. Fix: `_check_follower_divergence` anti-flap sleep `asyncio.sleep(10.0)`, `_post_bracket_follower_check` delays `(20.0, 30.0)`.

**87. "trades can only be executed by administrators" on a Rithmic-backed account = BLOWN ACCOUNT, not a permission issue (issue #217, 2026-05-12).** When a Bulenox / Rithmic-broker account hits drawdown and is blown, Rithmic flips it to read-only / admin-only and rejects every incoming order with that exact string. Do NOT spend time on Rithmic Risk Manager permission checks or Bulenox support tickets for algo-trading enablement — the account is already gone. Confirm via `SELECT account_name, status, blown_date FROM prop_farm_accounts WHERE account_name='<ACCT>'` and the firm's portal balance. Same string can theoretically appear on a genuinely-unprivileged Rithmic account, but in our deployment pattern (CrossTrade copy-trade from sim master) we set up algo perms before the first eval, so 100% of historical occurrences have been blown-account signatures. The 2026-05-12 incident on BX-M103090052061 was correct refusal: account had blown before the copy-trade fired. Update the row's `status='blown'` + `blown_date` and stop sending orders to it.

**88. CRITICAL Follower-Has-No-Stop alert is most often a broker-side PARTIAL fill of a working SL bracket, NOT a rejected stop (issue #326, 2026-05-19).** Strategy 56 (Azure Ranger M2K orb) on APEX2573690000054 fired the alert at 07:53 MT. Sim master fully closed (qty=2 @ 2746.9 at 07:49:05); the follower's copy-trade SL bracket order at the broker filled in TWO parts — Long qty=1 @ 2746.9 at 07:49:03, then Long qty=1 @ 2747.1 at 07:54:30 (same broker order id `494267341216`). The follower sat at -1 with no apparent stop for ~5min 25s — but the broker order was still working the whole time; it just executed in pieces. Final outcome: 6 closed positions netted to ~$0 for the day; the second leg of the SL filled 0.2 points worse than the first, $1 of slippage on a 1-contract micro. Detection on micros (M2K, MES, MNQ, MCL) where bid/offer depth at the price is thin enough for partial fills is structural — expect this to recur. **The alert's recommendation text was misleading** ("likely protective stop rejected") because (a) `nt_rejection_events` for this strategy has the row but `action_taken='telegram_sent'`, nothing rejected, and (b) the eventual fill was at the SL price, not a market cover. **Decision on `RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE`: keep default `false`.** Flipping it on would have closed the position at 13:53 market (~2746 area) instead of letting the broker complete the SL at 2747.1 — same direction, similar price, but with one extra round-trip of commissions and slippage. Auto-flatten is the right answer when the stop was genuinely rejected and the broker order is gone; it is the wrong answer when the order is still working. The current convention (alert, do not auto-flatten, let operator look at the broker GUI) is correct. **Recovery cadence:** `_check_and_track_follower_divergences` runs from `_reconcile_positions` every 300s. The 07:46 entry → 07:49 sim close → 07:53 alert path is one reconcile cycle of detection latency (~4 min). Two prior `_post_bracket_follower_check` calls at T+5s/T+15s relative to bracket placement at 07:46 do NOT cover SL exits — they only fire on new bracket placements. **Audit:** PostMarketCheck Audit Step 3i (added with this commit) now queries `nt_rejection_events` for `event_type='follower_divergence'` rows per session and cross-references the sim-master fill timeline to classify each alert as either (a) partial-fill (resolved by broker), (b) genuine stop rejection, or (c) other. See `docs/prop-farming/14-FOLLOWER-DIVERGENCE.md` for the full triage and operator response playbook.

## Audit / Post-Market

**31. Daily Live vs Backtest Eval** — `scripts/daily_live_vs_backtest.py` runs 00:30 UTC via `ralph-live-eval.timer`. Checks signal alignment, HTF bars, R:R, trade count/win rate.

**66. Audit BT_DATA_STALE Threshold is 10 Min (V4.1.21)** — `post_market_audit.py` uses `_session_close - timedelta(minutes=10)`, NOT strict `<`. IBKR 1m bars are open-timestamped: 16:00 ET close → last bar 15:59 (19:59 UTC) fails strict `< 20:00 UTC`. 10-min tolerance aligns with executor's 5-min completeness threshold.

**79. `cross_check_nt()` must filter pre-session NT test fills and use 30s exit-fill window (V4.1.32 — issue #176)** — NT fires connectivity-test trades on all accounts at ~12:33–12:52 UTC (before 09:30 ET / 13:30 UTC) that never produce DB rows. Without a pre-session filter, `cross_check_nt()` flags all of them as `F_BUG_RACE_FILL_MISS`. Fix: add `SESSION_START_UTC_MINUTES = 13 * 60 + 30` and `continue` for execs before that threshold — consistent with the reconciler's `pre_session_test` classification (Gotcha #69). Also: the exit-fill matching window was too tight at 10s (CT poll ≤5s + round-trip + NT skew); widened to 30s. When extending `cross_check_nt()` or adding similar cross-check functions, always mirror the reconciler's pre-session boundary and use ≥30s exit windows.

**86. Post-market signal comparison falls back to prior-session bars when today's IBKR bars are stale (V4.1.36)** — when `daily_bars` parquet content is stale (IBKR keepUpToDate froze mid-session) but the stitched parquet covers through the previous session close, the audit now runs signal comparison in DEGRADED mode rather than blocking with G_DATA_QUALITY. Result: execution bugs are still caught even on days with IBKR bar gaps. Full G_DATA_QUALITY block still applies when stitched data is also stale (> 2 trading days). New category `G_DATA_QUALITY_DEGRADED` in the audit divergence summary; new helper `_check_bar_freshness` in `scripts/post_market_audit.py` returns OK/DEGRADED/STALE. Execution-fidelity verdict (DB↔NT reconciliation, NT CSV cross-check, Category F bugs) is unaffected and remains authoritative.

## Instruments / Contract Months

**14. NG Contract Size** — MNG (Micro NG) NOT available on Tradovate for Apex. NG explores `[1.0, 2.0]` only. All other micros (MES/MNQ/MYM/M2K/MCL) ARE available.

**20. Monthly Contract Roll** — Quarterly (ES/NQ/YM/RTY): roll after 14th of delivery month. Monthly (NG/CL/HG/PL): expires ~25th of month BEFORE delivery — roll after 25th of prior month.

**32. INSTRUMENT_CONFIG Must Match DB** — `ApexPhaseSimulator.INSTRUMENT_CONFIG` in `engine/src/core/apex.py` is authoritative for tick_value/point_value/fee. Missing → silent ES default fallback (50 vs 100K for currency = 2,000x P&L error). When adding to DB, ALWAYS add to INSTRUMENT_CONFIG. `engine/src/apex.py` is dead code.

**78. Silver (SI/SIL) contract months are 3/5/7/9/12 — NOT the Gold even-month cycle** — `engine/src/crosstrade/trading.py` classifies instruments into `_QUARTERLY`, `_BIMONTHLY` (Gold: even months 2/4/6/8/10/12), `_SILVER` (months 3/5/7/9/12), or monthly. SI/SIL previously sat in `_BIMONTHLY`, causing the executor to generate "SI 06-26" (June, not a Silver delivery month) → CT rejected "Instrument not found." Strategy #92 was locked in a 30-min cooldown loop all session. When adding new precious-metals instruments, check CME month codes: Gold H/J/M/Q/V/Z = 2/4/6/8/10/12; Silver H/K/N/U/Z = 3/5/7/9/12.

## Deployment / Cron / Scripts

**6. rsync .env** — ALWAYS `--exclude '.env'`. VPS has different production credentials.

**38. Deployment Gate** — `scripts/deploy-gate.sh` blocks deploys during RTH (09:00-16:30 ET Mon-Fri). `--force` for emergencies.

**81. `set -e` + `EXIT_CODE=$?` is a silent-failure trap in cron wrappers (issue #181, recurrence #205)** — In `scripts/sunday-ibkr-backfill.sh` (and any operational shell wrapper using `set -euo pipefail`), the pattern `python3 ...; EXIT_CODE=$?` does NOT capture the non-zero exit when the python3 invocation fails. `set -e` aborts the shell at the failing command, the `EXIT_CODE=$?` line never runs, and any conditional Telegram-on-failure block below it is unreachable. Four consecutive Sunday cron runs (Apr 12 / Apr 19 / Apr 26 / May 3) failed silently because of this. **Fix pattern:** initialize `EXIT_CODE=0` first, then run the command with `|| EXIT_CODE=$?` so the recovery operator both captures the exit and prevents `set -e` from aborting. Audit other wrappers (`weekend_winner_refresh.sh`, etc.) when modifying. Also: emit a Telegram "STARTING" message at the top of every cron run so silence itself becomes diagnostic — silence is ambiguous (script never fired vs. script aborted before reaching alert), and a START signal disambiguates. **Recurrence note (issue #205, 2026-05-09):** the parquet cache went 20 days stale before the post-market health check surfaced it again. Investigation showed (a) the original fix from PR #191 was correctly deployed and the recovery operator is intact (md5sum-verified on dora and local), (b) the silent-failure window covered Apr 12/19/26 + May 3 — those were pre-fix cron runs that landed in the historical record before PR #191 merged on May 6, and (c) the May 3 run produced no `Starting Sunday...` line in the log because that fire pre-dated the fix. **Regression test:** `scripts/test_sunday_backfill_set_e.sh` stubs `python3` to exit non-zero and asserts (1) STARTING Telegram fires before redirect, (2) FAILED Telegram fires AFTER python3 (proving the recovery operator wired correctly), (3) FAILED body includes `Exit code:`, (4) wrapper exits with the python3 exit code. Negative-test verified: with the buggy `EXIT_CODE=$?` form, assertions 3 and 4 fail. Run before merging any change to `sunday-ibkr-backfill.sh` or sibling cron wrappers. **Operational implication:** when you see "stale parquet cache" alerts, before assuming a regression, `git log --oneline scripts/sunday-ibkr-backfill.sh` and check whether the silent-failure dates pre-date the fix commit (`62320c2`) — historical silence and active regression look identical from the parquet-mtime side.

---

## Gotcha lifecycle

When you discover a new gotcha:
1. **Always file here first**, in the right subsystem section.
2. Use the next free integer for the number — don't reuse `#79` / `#75` / etc.
3. Promote inline to `CLAUDE.md` ONLY if all three are true:
   - Blast radius spans most/all sessions (not area-specific)
   - Forgetting it has caused a real incident or near-miss
   - The one-line rule is short enough to live inline without doubling the file

The inline `CLAUDE.md` section is the *operating-room kit*. This file is the *manual*. Most gotchas belong here.
