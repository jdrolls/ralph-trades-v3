# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Quick Start

**Read [AGENTS.md](AGENTS.md) first** - It's the authoritative entry point with complete context on V5.1 features, architecture, and common tasks.

**Multi-agent repo — pre-flight worktree check.** Before any branch op (`checkout -b`, `reset --hard`, `rebase`, `branch -d`), run `git branch -a | grep -E 'worktree-agent-|isolation/' | head`. If matches exist, branch a worktree off `origin/main` (`git worktree add ../$(basename $PWD)-issue<N> -b <type>/<N>-<desc> origin/main`) before mutating refs. Full rules: [docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md).

**Verifying dashboard changes against real VPS data — use the render-proof pattern.** Pages hang through `ssh -L` tunnels because they fan out to many slow endpoints. Curl the endpoint via the dashboard proxy, write a static HTML that renders the JSON, screenshot. Procedure: [docs/VPS_VERIFICATION.md](docs/VPS_VERIFICATION.md).

**Gotchas live in [docs/GOTCHAS.md](docs/GOTCHAS.md).** A condensed "blast-radius" subset is inline below; the full catalog (110+ entries, grouped by subsystem) is in `docs/GOTCHAS.md`. Read on demand when working in a specific subsystem.

**Deploy parity (Mac ↔ ralph-live ↔ ralph-discovery) is monitored AND self-heals — assume it works, but check the log if a merge isn't live.** A **daily** Mac launchctl job (`com.jdrolls.parity-check`, 02:00 MT) runs `~/live/scripts/ralph-parity-selfheal.sh`, which calls the read-only `scripts/check-deploy-parity.sh` (hashes the canonical file set + asserts `HEAD == origin/main` on both hosts). On drift it **auto-pulls whichever host — ralph-live, ralph-discovery, or the Mac primary — is clean and cleanly behind origin/main** (`git pull --ff-only`), then re-verifies. **Telegram is exception-only now**: a single alert fires ONLY when an auto-pull can't restore parity (dirty/diverged tree, host unreachable, or still-mismatched after the pull). Success and auto-heal are silent — see `~/Library/Logs/ralph-parity-selfheal.log`. So if a recent merge isn't taking effect, first check whether the daily run already pulled it (the deploy plane is the more common culprit than the merge being wrong); a `🚨 [parity-selfheal]` Telegram means it couldn't and needs you. (Was every-30-min STARTING/OK/FAILED Telegram via `check-deploy-parity-cron.sh` until 2026-06-22; that wrapper is now superseded.) Full doc: [docs/DEPLOYMENT_PARITY.md](docs/DEPLOYMENT_PARITY.md). Issue [#290](https://github.com/jdrolls/ralph-trades-v3/issues/290) (2026-05-17) for the receipts.

**git is the single deploy plane for the VPS boxes (issue #743).** Both ralph-live (money path) and ralph-discovery (engine) reach production code ONLY via `git pull` from `git@github.com:jdrolls/ralph-trades-v3.git` (SSH) — **Syncthing is not in the ralph code path.** Canonical deploy: **merge to `main` → `git pull --ff-only origin main` on the target box (ralph-live for money-path services, ralph-discovery for the engine) → restart the affected services.** Keep the primary `~/live/ralph-trades-v3` checkout clean on `origin/main` (it is the deploy source + parity baseline), do ALL work in worktrees off `origin/main` (at `~/ralph-worktrees/<branch>`, outside the repo and `~/live`). An uncommitted edit in the primary does NOT deploy — if it isn't committed and merged, it isn't deployed. Worktree-local runtime/data (`engine/data/`, `engine/state/*.json`, `.env`) is gitignored, so `git pull` stays clean. The parity cron's git-state check (each box's `HEAD == origin/main`, clean tree) is authoritative. Full rule: [docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md#git-is-the-single-deploy-plane--keep-the-primary-clean-work-in-worktrees). Issues [#743](https://github.com/jdrolls/ralph-trades-v3/issues/743), [#464](https://github.com/jdrolls/ralph-trades-v3/issues/464).

**Git remotes on the Mac primary: Buzz-primary, GitHub backup (2026-08-01).** On this Mac, `origin` = the self-hosted Buzz relay (`https://buzz.rhds.dev/git/2da62bdf…/ralph-trades-v3`, bound to private channel `#ralph-ops`) with **two pushurls (buzz + GitHub)** — one `git push origin` updates both; `github` is kept as an explicit remote. The VPS boxes (ralph-live, ralph-discovery) still pull **GitHub** via SSH deploy keys, and a Jarvis cron (`buzz-mirror01`, hourly at :21) mirrors buzz→GitHub non-force as backstop. Consequences:
- **GitHub-side PR merges auto-reconcile to buzz within 15 min** via `com.pai.buzz-reverse-sync` (Mac launchd, FF-only branch-head push to the relay, never force/delete/tags; installed 2026-08-03, dora-cc#1275; logs `~/.claude/PAI/MEMORY/OBSERVABILITY/buzz-reverse-sync.out.log`). Manual fallback if the job is down: `git fetch github && git push origin refs/remotes/github/main:refs/heads/main`. Merges landed by pushing main from the Mac need nothing (dual-push covers it).
- **Large pushes need the (already-set) `http.https://buzz.rhds.dev.postBuffer=512MiB`.** Without a buffered body, git cannot replay the relay's 401-challenged receive-pack POST and a big push dies `RPC failed; HTTP 401` — while dual-pushurl output can still look green. Verify any bulk ref operation with `git ls-remote origin` parity against `github`, never with push output.
- **Never push a `refs/remotes/github/*:refs/heads/*` wildcard without excluding `HEAD`** — it creates a literal `HEAD` branch on both remotes (delete with `git push <remote> :refs/heads/HEAD`; buzz deletion requires channel owner).
- Buzz ref deletion needs channel owner/admin (Jonathan's key); loop children and bots cannot delete buzz branches — expected, not an error.

## Build & Run Commands

### Engine (Python 3.11+)
```bash
cd engine
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run locally (single worker, debug)
python -m src.main

# Run production (16 parallel workers)
python -m src.coordinator --workers 16

# Run tests
pytest tests/
```

### API (Bun + Hono)
```bash
cd api
bun install
bun run dev      # Development (port 4000, watch mode)
bun run start    # Production
```

### Dashboard (Next.js 14)
```bash
cd dashboard
bun install
bun run dev      # Development (port 3000)
bun run build    # Production build
bun run lint     # ESLint
```

### Docker (local dev)
```bash
docker-compose up -d postgres    # Database only
docker-compose up                # All services
```

## Architecture

```
Engine (Python) ──writes──> PostgreSQL <──reads── API (Bun/Hono) <──fetches── Dashboard (Next.js)
     │                          │
     └── state/status.json      └── winners, runs, bandit_weights, optimizer_state
```

**Three-tier system:**
1. **Engine** - ML-powered discovery loop with 16 parallel workers. Thompson Sampling selects strategy+instrument, Bayesian Optimization suggests parameters, Apex Simulator validates against funded trading rules.
2. **API** - Routes split per-feature under `api/src/routes/*.ts` (PR #78, issue #30). Bootstrap in `api/src/index.ts` mounts each router. Bearer auth in `api/src/middleware/auth.ts`. Reads from PostgreSQL, returns JSON.
3. **Dashboard** - Polls API every 30-60s. Route components in `dashboard/src/app/`.

## Key Directories

| Path | Purpose |
|------|---------|
| `engine/src/config.py` | All settings (V5.1: `ralph_eval_workers`, `ralph_pa_workers`, `ralph_min_trials_per_pair`) |
| `engine/src/main.py` | Discovery loop (101KB - read carefully) |
| `engine/src/coordinator.py` | Parallel worker management |
| `engine/src/strategies/` | 15 strategy implementations |
| `engine/src/learning/` | Thompson Sampling, Bayesian, Regime Detection |
| `engine/src/core/apex.py` | Apex phase simulator |
| `engine/src/crosstrade/` | V4.1: CrossTrade API (auth, client, trading) — webhook order execution + REST state queries |
| `engine/src/tradovate/` | V4.0: Tradovate API (auth, client, contracts, data, trading, websocket) — kept as fallback |
| `engine/src/live/` | V4.0: Live execution (executor, risk manager, session). **System-level** service (`sudo systemctl` required) |
| `engine/src/jobs/` | V4.0: Scheduled jobs (data_refresh, winner_reeval) |
| `engine/src/monitoring/` | V4.0: Degradation detection |
| `api/src/index.ts` | Bootstrap (60 lines): CORS, logger, router mounts |
| `api/src/middleware/auth.ts` | Bearer-auth middleware (mutating routers attach it; read-only ones skip it) |
| `api/src/routes/engine.ts` | `/api/engine/*`, `/api/stats*`, `/api/refinement/*` (mutations: bearer-auth) |
| `api/src/routes/winners.ts` | `/api/winners/*`, `/api/apex/*`, `/api/export/*`, `/api/performance/*` |
| `api/src/routes/leaderboard.ts` | `/api/leaderboard/*`, `/api/categories/*` |
| `api/src/routes/live.ts` | `/api/live/*` (mutations: bearer-auth) |
| `api/src/routes/prop-farm.ts` | `/api/prop-farm/*` (mutations: bearer-auth) |
| `api/src/routes/learning.ts` | `/api/learning/*` |
| `api/src/routes/health.ts` | `/api/health/*`, `/api/notifications/subscribe` |
| `api/src/routes/risk.ts` | `/api/risk/*`, `/api/firm-score/*` |
| `api/src/routes/scaling.ts` | `/api/scaling/*` |
| `api/src/routes/home.ts` | `/api/home/today` |
| `dashboard/src/app/live/` | V4.0: Live trading UI (overview, strategies, positions, accounts) |
| `docs/` | Full documentation (start with INDEX.md; gotchas in GOTCHAS.md) |

## VPS Operations

**⚠️ Resolve the ssh alias before ANY ops on a 'ralph' box — aliases have drifted (issue #675).** `ssh dora` now points at the **money-path box** (`ralph-live` = `100.92.182.40`, user `ubuntu`), NOT the engine. The engine is `ralph-discovery` = `100.127.125.6`, user `root`. Before any start/stop/deploy/edit, confirm the target: `ssh -G <alias> | grep -iE '^hostname|^user '`. A stale memory note once re-enabled a retired engine on the live box before revert (dora-cc #675, ralph #993) — verify the host, don't trust the alias name.

```bash
# SSH access — ⚠️ `ssh dora` resolves to ralph-live (money path), NOT the engine (issue #675).
#              Verify any alias before ops: ssh -G <alias> | grep -iE '^hostname|^user '
ssh ralph-live        # money path: DB, live executor, api, dashboard, IBKR, webhook  (= `dora` alias · 100.92.182.40 · ubuntu)
ssh ralph-discovery   # discovery engine: coordinator + 16 workers  (100.127.125.6 · root)

# Engine control (user-level systemd - NO sudo) — on ralph-discovery
systemctl --user start ralph-engine
systemctl --user stop ralph-engine
systemctl --user restart ralph-engine
journalctl --user -u ralph-engine -f

# Health check (should show 17: 1 coordinator + 16 workers) — on ralph-discovery
ps aux | grep coordinator | grep -v grep | wc -l

# Database — on ralph-live
PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph
```

## Windows NinjaTrader Host

The Windows machine running NinjaTrader 8 (`ninjatrader-jdr` on Tailscale, 100.70.48.95) has persistent SSH access from both Mac and ralph-live. Default shell over SSH is PowerShell 5.1. Use this for any NinjaScript / addon / NT runtime inspection or fix.

```bash
# SSH access (PowerShell shell)
ssh nt-windows
ssh nt-windows "Get-Process NinjaTrader | Select Id, StartTime"
ssh nt-windows "Get-ChildItem 'C:\backtests' | Sort LastWriteTime -Descending | Select -First 5"

# Common inspection targets
#   NT process state         : Get-Process NinjaTrader
#   NT addon source          : %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\
#   NT compiled assembly     : %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\NinjaTrader.Custom.dll
#   Addon auto-export target : C:\backtests\          (per gotcha #80)
#   Syncthing-watched folder : %USERPROFILE%\Documents\backtests   (bridged daily by scheduled task, gotcha #89)
#   Syncthing config XML     : %LOCALAPPDATA%\Syncthing\config.xml
#   Syncthing REST API       : http://localhost:8384/rest/...

# Scheduled tasks we maintain
#   CopyDailyNTGridCsv  → daily 15:15 CT, copies grid CSVs into Syncthing-watched folder
```

**NT Grid CSV delivery — TWO independent paths, both landing in `~/live/ninjatrader/backtests/` on ralph-live.** The audit's NT CSV cross-reference (`post_market_audit.py` → `find_nt_csv_for_date`) reads that dir on the host it runs on — **ralph-live** since the dora-split — but Syncthing delivers the Grid CSVs to the **Mac** only. **Path A (preferred, #1560):** `ralph-nt-csv-pull.timer` on ralph-live (Mon–Fri 14:20/14:50/15:50 MT) runs `scripts/pull_nt_csv_from_windows.sh`, which SCPs the day's CSV straight off `nt-windows` — no Syncthing, no Mac. **Path B (original, #824):** a Mac launchd job (`com.ralph.nt-grid-rsync-to-dora`, 14:30 MT + WatchPaths) rsyncs the Syncthing-delivered copies onward. Both are idempotent; either alone satisfies the audit. When the CSV layer is missing, diagnose path A first — it has the shortest dependency chain, and every hop of path B has failed in production (#824 #932 #1433 #1560). Full topology + deploy: [docs/NT_CSV_BRIDGE.md](docs/NT_CSV_BRIDGE.md).

Authorized keys live in `C:\ProgramData\ssh\administrators_authorized_keys` (Windows OpenSSH treats Administrators-group accounts specially — keys in `%USERPROFILE%\.ssh\authorized_keys` are silently ignored for admins). Provisioning details + the GitHub-sideload workaround for DISM-stuck hosts are documented in gotcha #89.

## Critical Gotchas (Inline)

Cross-cutting rules that bite in nearly every session. The full catalog is in [docs/GOTCHAS.md](docs/GOTCHAS.md) — read on demand when working in a specific subsystem. Numbering preserved from the original list so issue/PR references stay aligned.

**#1 DB Schema Sync** — After any `parameter_schema` change: `TRUNCATE optimizer_state; systemctl --user restart ralph-engine`.

**#2 System vs User Systemd (engine)** — Engine = `systemctl --user` (system-level `ralph-engine.service` is DISABLED). If 30+ processes appear: `sudo systemctl status ralph-engine`.

**#4 Config Caching** — Workers cache settings at startup. `.env` or `config.py` changes require FULL restart.

**#5 Atomic Restart + Zombie Prevention** — Separate SSH commands: `stop` then `start` (never `&&` chained). `ExecStartPre` calls `scripts/cleanup-stray-coordinators.sh` **by path** — **NEVER inline `pkill -f "src.coordinator"`** in a wrapper; argv self-matches and SIGTERMs its own parent (2026-04-17 crash loop, 83+ restarts). Never use `restart_all.sh` for the engine — escapes systemd cgroup.

**#6 rsync `.env` exclude** — ALWAYS `--exclude '.env'`. VPS has different production credentials.

**#8 + #25 Live Executor is System-Level** — `ralph-live.service` requires `sudo systemctl` (NOT `--user`). `ssh ralph-live 'sudo systemctl restart ralph-live'` works passwordlessly (restart-only sudoers rule). On ralph-live the journal now reads WITHOUT sudo: `ssh ralph-live 'journalctl -u ralph-live.service -f'`. Logs: `journalctl -u ralph-live -f`.

**#12 Mode-Filtering is Critical (V5.1)** — EVERY DB query touching runs/bandits/optimizer_state MUST filter by `optimization_mode`/`mode`. Missing filter on `check_duplicate()` looped PA workers forever; missing on `count_trials()` broke exploration floors.

**#7 + #54-57 Dashboard build flow** — Changes invisible until `bun run build` on VPS + restart. `bun` not in PATH for non-interactive SSH — prefix `export PATH=$HOME/.bun/bin:$PATH`. Pre-flight `pgrep` gate before `systemctl --user restart ralph-dashboard` to avoid half-built `.next/`. `pgrep -f` self-matches its argv — capture PID first, poll with `kill -0 $PID 2>/dev/null`. ESLint 6 transitive dep breaks build → use `./node_modules/.bin/next build --no-lint`. ssh-launched builds: `nohup ./node_modules/.bin/next build --no-lint > /tmp/build.log 2>&1 & echo "PID: $!"` — never `Bash run_in_background` (harness auto-backgrounds >15.1KB stdout and leaves orphaned bun on ralph-live).

**#43 NEVER name variable `signal` inside `executor.py:run()`** — `import signal` is module-top for SIGTERM handler. Local `signal =` shadows stdlib → `UnboundLocalError` at every `signal.SIGTERM` ref, crash-loop invisible to watchdog. **Result variable MUST be `trade_signal`.**

**#81 `set -e` + `EXIT_CODE=$?` silent-failure trap in cron wrappers** — In `set -euo pipefail` shells, `python3 ...; EXIT_CODE=$?` does NOT capture non-zero exits (shell aborts at `set -e` before the capture line). Four consecutive Sunday cron runs silently failed. **Fix pattern:** `EXIT_CODE=0; python3 ... || EXIT_CODE=$?`. Also emit a Telegram "STARTING" line at the top of every cron run so silence is diagnostic. Audit `weekend_winner_refresh.sh` and siblings when modifying.

**#83 Never disable a `live_strategies` row that has an open `live_positions` row** — executor stops monitoring it, position becomes orphaned. Migration `DO $$` block must raise if a position is open. Same gotcha covers the cross-broker slippage rule for new instrument deployment — measure cross-broker slippage over a 30-day window BEFORE follower deployment (`sl_ticks ≥ 2 × median_slip_ticks` AND `p95_slip_ticks × tick_value × contract_size ≤ 0.5 × DLL`). Failing either floor → sim-only. Full rule: `docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md`.

**#87 "trades can only be executed by administrators" on Rithmic = BLOWN ACCOUNT** — NOT a permission issue. Confirm via `SELECT account_name, status, blown_date FROM prop_farm_accounts WHERE account_name='<ACCT>'`. Do NOT chase Rithmic Risk Manager permission checks or firm support tickets — the account is gone.

**Alerting goes through the chokepoint — never write a fresh `api.telegram.org` curl (issue #1310).** As of 2026-07-29 all ~63 non-money-path callers send via `scripts/notify.sh` (bash) or `notify()` from `scripts/notify.py` (python), which delivers AND appends an append-only `alert_fires` audit row. The only two sanctioned exceptions are `engine/src/live/{executor,risk}.py` (money path) — and since #1315 they are no longer audit blind spots: they keep their own `httpx`/`requests` send and their `_alert_dedup` gate untouched, but every fire, drop, and dedup-suppression appends an `alert_fires` row through `record_fire()` in `engine/src/live/_alert_audit.py`. That helper never awaits, never raises, and bounds its own queue, so an audit write cannot stall or fail the executor event loop. If you add a `_notify_*` there — or a new `self._send_telegram(...)` caller — add its `record_fire()` too; the static guard in `engine/tests/test_alert_fires_audit.py` fails the build if you forget. A new inline curl silently bypasses the audit log and starves the #1311/#1312 routines that read it. Severity matters: INFO/DIGEST map to `DeliveryAction.BATCH` and **there is no batch drain**, so an INFO alert is logged and never sent — use WARNING or above for anything that must reach a phone. See gotchas #104-105.

**Alerts dual-send to Buzz `#ralph-alerts` as well as Telegram.** Both chokepoints also invoke `scripts/buzz_alert.sh`, a POSIX-sh sink that publishes to the relay as the dedicated **"Ralph Alerts"** machine identity (`30c7ec9f…`) — deliberately not as any agent, so a human reading the channel can tell machine output from a person. Telegram is unchanged and remains primary; the sink is strictly additive and every failure in it is swallowed into `~/logs/ralph-buzz-alert.log` so a chat outage can never take down the job that alerted. Notes for anyone touching it:
- **Config lives outside the repo** at `~/.config/ralph/buzz-alerts.env` + `ralph-alerts.key` (0600) on the Mac, ralph-live, and ralph-discovery, with a `$HOME`-independent fallback at `/etc/ralph/buzz-alerts.env` (absolute paths, no secret material) on both VPS boxes. **Absent config = silent no-op**, which is why dev machines and the stub harnesses are unaffected — but that same silence hid a five-day outage for every `User=root` unit, which had no `$HOME` config to find (issue #1539, gotcha #118). A production caller sets `RALPH_BUZZ_ALERT_REQUIRED=1` to make the gap loud; provision or verify a box with `sudo bash scripts/provision_buzz_alert_config.sh [--check]`. `ralph-buzz-parity-canary.timer` reconciles `alert_fires` against `#ralph-alerts` twice daily and pages on any source that reached Telegram and never reached Buzz.
- **Unlike Telegram, BATCH/INFO/DIGEST alerts DO reach Buzz** — there is no phone-push cost, so the alerts that the missing batch drain currently swallows are visible there.
- **The sink resolves `timeout` from fixed absolute paths, never via PATH.** PATH lookup broke it two ways: exit 127 on macOS (Homebrew puts it outside the minimal PATH) and silent contamination of harnesses that stub `timeout` and assert it was never called (`weekend_winner_refresh.test.sh`). Do not "simplify" it back to a bare `timeout`.

> See [docs/GOTCHAS.md](docs/GOTCHAS.md) for: engine internals (#3, #9-11, #13-15), live executor details (#16-21, #28-37, #41-42, #48, #51-53, #59-60, #63-65, #68, #70, #75, #85), CrossTrade integration (#17, #22, #28, #35, #70), IBKR / market data (#13, #26-27, #34, #39-42, #61-62, #75-77, #85), NinjaTrader integration (#23, #67, #69, #71-73, #80), dashboard internals (#24), API routing (#58), prop farm / multi-firm / copy-trade (#44-47, #49-50, #74, #79b, #82, #84), **forward-test bench / FT pipeline (#100-101 — two-phase graduation trap, owner-only reconciliation migrations)**, audit / post-market (#31, #66, #79, #86), instruments / contract months (#14, #20, #32, #35, #35b, #78, **#115 — cycle sets are keyed by settlement type, and only a live broker probe proves a contract exists**), deployment / cron (#38, **#104-105 — systemd shell-outs get the system python3; widening a notify-helper signature aborts under `set -u`**).

## PR Review Routing

Ralph is real-money trading code. Open PRs get a layered pre-merge review, then a post-merge cloud audit. Pick the surface by merge state and run them in this order on every non-trivial PR:

**1. Security guidance (pre-merge, run FIRST) — `/security-review`**
- **Invocation:** check out the PR branch (`gh pr checkout <PR#>`), then run `/security-review` (the built-in Claude Code security skill — completes a security review of the pending changes on the current branch). It ships with the harness; no plugin install required.
- **When to run:** on every open PR that touches credentials, auth/bearer middleware, SQL/DB queries, order-execution or risk paths, webhook/CrossTrade payloads, or any input parsing — i.e. effectively all Ralph PRs, since this is real-money code. Run it BEFORE `/code-review` so security anti-patterns (injection, secret leakage, unsafe deserialization, missing authZ, unvalidated external input) are surfaced first.
- **Output:** findings are reported on the changes in the branch diff; triage them inline before merge. Pair with `--comment` on the code-review pass below to post the combined pre-merge findings to the PR.
- **Why this tool:** `/security-review` is the dedicated, security-only pass. It is distinct from `/code-review` (bugs + quality) and from the general-purpose `code-reviewer` agent in the installed `pr-review-toolkit` plugin (which treats security as one concern among many). For a security-anti-pattern safety net on real-money code, the dedicated skill is the correct fit — and it's native, so there is no third-party supply-chain surface.

**2. Inline scan (pre-merge, cheap, local) — `/code-review high --comment`**
- claude-code v2.1.147 renamed `/simplify` to `/code-review` and added `--comment` to post findings as inline GitHub PR comments. Use on open PRs to catch bugs before merge. Runs after the security pass.

**3. Cloud audit (post-merge, billed) — `/ultrareview <PR#>`**
- claude-code 2.1.111+ cloud-multi-agent review; the canonical post-merge audit (also invoked automatically by FixIssue Step 11a after each merge). Cost is user-billed cloud-side — one run per PR; do not fan out across a batch without explicit confirmation.

## Deployment

**Deploy = git-only (issues #743, #863).** Code reaches the VPS boxes (ralph-live, ralph-discovery) through a committed git ref, never rsync/Syncthing and never a dora-legacy relay. ralph-discovery pulls **directly** from GitHub over SSH using its own read-only repo deploy key; its `origin` is `git@github.com:jdrolls/ralph-trades-v3.git`. Land your change through the normal worktree → PR → merge flow first, then:

```bash
# 1. Pull the merged main on each affected box (SSH remote git@github.com:jdrolls/ralph-trades-v3.git)
ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"        # money-path services
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"   # discovery engine

# 2. Restart the services your change touched — Option A: per-service deploy scripts (kill + restart)
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"  # includes bun run build
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"  # includes bun run build

# Option B: Use systemd (user-level services — now split across two boxes)
ssh ralph-live "systemctl --user restart ralph-api ralph-dashboard"
ssh ralph-discovery "systemctl --user restart ralph-engine"

# Live executor (SYSTEM-LEVEL — requires sudo, must be run manually on VPS)
# ssh ralph-live then: sudo systemctl restart ralph-live
```

**Copier coverage pre-deploy gate (#1380).** The Apex Copier binds ONE sim master + ONE instrument per tab; changing a seat's instrument silently unbinds the money-path follower while every Ralph-side signal stays green (gotcha #113). Before enabling a money-path `live_strategies` row, run the gate **on ralph-live** (it reads `CopyTrading.xml` from `nt-windows` over SSH and the money-path DB):
```bash
ssh ralph-live "cd ~/live/ralph-trades-v3/engine && .venv/bin/python3 ../scripts/copier_coverage_reconcile.py \
  --check-seat <sim-master> --check-instrument <SYMBOL> \
  --check-follower <broker-account> --check-firm <firm>"
```
Only enable when the gate exits 0. **`--check-follower`/`--check-firm` are required pre-deploy** — without them no enabled seat exists yet, so only the tab-existence check could run and the gate fails closed with `insufficient_input` rather than passing on a check it never performed. Omit them only when re-checking an already-enabled seat. The same reconcile runs hourly through the session via `ralph-copier-coverage-reconcile.timer`.

**V4.0 Scheduled Jobs:**
- ~~`ralph-data-refresh.timer`~~ — **RETIRED (issue #371)** — Tradovate REST fetch had no market-data entitlement (0 bars nightly). Bars come from IBKR via `ralph-daily-ibkr-backfill.timer`.
- `ralph-winner-reeval.timer` — 23:30 UTC daily (winner degradation check)
- `ralph-live-eval.timer` — 00:30 UTC daily (live vs backtest strategy evaluation)
- `ralph-schema-snapshot-refresh.timer` — **ralph-live**, 04:00 UTC Sunday (#263, #1303). Function-aware drift detector for `scripts/__tests__/fixtures/dora_schema_snapshot.txt` (columns + `FUNCTION|proname|identity_args` rows) plus `scripts/check_migrations_applied.sh` (asserts every `migrate_*.sql`-declared function exists in prod; tripwires expired deferrals in `scripts/migrations/DEFERRED_MIGRATIONS.tsv`). The checker also reports live non-extension `public` functions/tables/views with no `CREATE` declaration in any repo `*.sql` as a warning tier that never changes its exit code, acknowledged through `scripts/migrations/UNDECLARED_LIVE_OBJECTS.tsv` and surfaced by the wrapper as a WARNING Telegram (#1564). Alerts Telegram via `notify.sh`. Installed/enabled by autodeploy from `scripts/systemd/` since 2026-07-29 — it had been installed nowhere since the dora-split. On-box DB locality comes from `RALPH_DB_LOCAL=1` in the service file (gotcha #107).
- `ralph-weekend-refresh.timer` — **ralph-discovery**, daily 23:30 UTC (after the 23:15 parquet sync). Runs cache preflight before touching the engine, then refreshes the surviving full winner population, **including archived**, unbounded with `bulk_refresh_winners.py --all`.
  The wrapper pauses the engine for the duration — measured 39m39s for the 20.4k non-archived population (2026-07-29); archived-inclusive (~28k) projects to ~55 min. The coordinator reconciler defers to the sweep lock until the wrapper restarts it.
- `ralph-weekend-refresh-catchup.timer` — **ralph-discovery**, Saturday and Sunday 14:00 UTC. Uses the same wrapper but self-skips within 96 hours of any successful daily sweep, so a transient preflight failure does not leave coverage stale.
- `ralph-contract-preflight.timer` — **ralph-live**, 12:45 UTC (Mon–Fri, #1455): ~45 min before the 13:30 RTH open, asserts every enabled instrument's resolved contract is (a) not already inside its delivery period and (b) actually accepted by NinjaTrader. Resolution goes through the production `_instrument_for_nt` — never a reimplementation. Broker probe is a 1-lot round trip on `SimRalph-Test` (unmirrored), flattened and verified flat in a `finally` on every exit path, and fires only when the resolved contract changed or its last validation is ≥7 days old. Exits non-zero and alerts at WARNING (CRITICAL if the test account can't be verified flat). Exists because #1451 shipped a gold fix that passed every offline test and would still have rejected every gold order at the open — see gotcha #115.
- `ralph-post-market-audit.timer` — **ralph-live**, 15:05 MT (Mon–Fri, #821, #1155): five minutes after the 15:00 MT / 17:00 ET final normal-session close, so every traded instrument can export its daily bar before the audit backtests. Runs the money-path post-market fidelity audit (`scripts/post-market-audit-standalone.sh`) and sends the one daily `AUDIT_VERDICT:` baseline Telegram. This is the producer the PostMarketCheck skill's ORCHESTRATOR mode consumes; co-located with the money-path DB + consumer on ralph-live after the dora-split stranded the old `ralph-nightly-batch`-embedded audit on ralph-discovery. The discovery `ralph-nightly-batch.timer` no longer runs `post-market-audit` by default (still available via `NIGHTLY_BATCH_JOBS`).
- `ralph-nt-addon-parity.timer` — **ralph-live**, 11:30 UTC daily (#1534): the deploy-parity coverage `nt-windows` never had. `scripts/nt_addon_parity.py` hashes the deployed `AddOns\*.cs` over ssh against `services/nt-webhook/*.cs` at `origin/main` and alerts at WARNING via `notify.sh`, naming each drifted file **and** its deployed `ADDON_VERSION`. Read-only and alert-only by design — remediation is an NT recompile, which needs a restart and therefore a market-closed window and a human (#1360). The addon's own version string is GUI-only and is not bumped by hand-patching, so it cannot be trusted as the drift signal: gotcha #116.

## Documentation Index

| Document | Purpose |
|----------|---------|
| [AGENTS.md](AGENTS.md) | **Start here** - Full context for AI agents |
| [docs/INDEX.md](docs/INDEX.md) | Documentation navigation hub |
| [docs/GOTCHAS.md](docs/GOTCHAS.md) | Full gotcha catalog (110+ entries, grouped by subsystem) |
| [docs/EXTENDING.md](docs/EXTENDING.md) | Adding strategies (single-TF, multi-TF) |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations playbook |
| [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) | Bug tracker with fixes |
| [docs/DATABASE_REFERENCE.md](docs/DATABASE_REFERENCE.md) | Schema reference |
| [docs/prop-farming/](docs/prop-farming/) | Prop farming plan, firm comparison, PA data, dashboard spec |
