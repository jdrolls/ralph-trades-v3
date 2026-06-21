# Dora → ralph-live + ralph-discovery Migration (PRD + Runbook)

> **Status:** Planned — execute on first market-closed window (CME closed Sat 16:00 CT → Sun 17:00 CT is the ideal flat-book window).
> **Author:** Jonathan + Dora · **Created:** 2026-06-13
> **One-line:** Retire the single oversubscribed `dora` VPS; split its workload onto two purpose-built boxes — `ralph-live` (US, money path) and `ralph-discovery` (EU, research) — then delete dora.
>
> **Deploy plane (per #743):** code reaches every box via **`git pull --ff-only`** only — Syncthing is NOT in the ralph code path. When this split executes, `ralph-live` and `ralph-discovery` each get an SSH git remote and pull `origin/main`; only host-local **data** (parquets) may move host→host (rsync over Tailscale). Do not reintroduce Syncthing as a code carrier.

---

## 1. PRD

### 1.1 Problem

`dora` is a single ~$38.39/mo KVM VPS (Intel Xeon E3-12xx v2 "Ivy Bridge", 2012-era) that runs **both** the real-money live-trading path **and** the CPU-bound research/discovery engine on the same box. Two defects:

1. **~70% hypervisor steal + ancient cores.** Measured `/proc/stat` steal ≈ 70% over 26-day uptime; load average 14–27 on 16 nominal vCPUs. The discovery engine is starved — it gets ~5 effective cores out of 16 nominal.
2. **No fault isolation between research and money.** The 12–16-worker discovery/scoring swarm saturates the box (load 27 observed). The live executor, its heartbeat watchdog, and the IBKR Gateway share that CPU. A runaway backtest or nightly-scoring spike can starve the executor's heartbeat → watchdog SIGTERM → missed exit → blown funded account.

### 1.2 Goal

Replace dora with two right-sized boxes:

- **`ralph-discovery`** — cheap, many **dedicated** modern cores for the embarrassingly-parallel backtest/scoring workload. Outages here only delay research; **zero money at risk.**
- **`ralph-live`** — a stable, isolated, **US**-located box that owns the entire money path (executor, IBKR Gateway, NT-fills webhook, Postgres, API, dashboard, monitoring timers). Never shares CPU with research.

Then **decommission dora.**

### 1.3 Non-Goals / Out of Scope

- Moving NinjaTrader / the order-matching path. **The Windows NT host (`ninjatrader-jdr`, Chicago, Tailscale `100.70.48.95`) is the actual CME execution venue and does NOT move.** The latency-critical hop is already there.
- Re-architecting the engine, DB schema, or strategy logic. This is a **lift-and-shift split**, not a rewrite.
- Pruning the 51 GB Postgres DB or 35 GB parquet (a separate housekeeping task).
- Changing prop-firm accounts, strategies, or any trading behavior.

### 1.4 Target Architecture

```
                       ┌─────────────────────────────┐
                       │  ralph-discovery  (EU)       │
                       │  Netcup RS 4000 G12          │
                       │  12 dedicated EPYC 9645 cores│
                       │  32 GB · 1 TB NVMe           │
                       │                              │
                       │  • ralph-engine (coordinator)│
                       │  • nightly-batch orchestrator│
                       │  • firm-score / edge-validate│
                       │  • winner-refresh            │
                       │  • forward-test bench/digest │
                       │  • ft-funnel / health-check  │
                       │  • parquet market data (local)│
                       └──────────────┬───────────────┘
                                      │ Tailscale (batched DB metadata r/w)
                                      ▼
   live IBKR feed   ┌─────────────────────────────────────┐      order webhooks
   ───────────────► │  ralph-live  (US — Ashburn/Hillsboro)│ ───────────────────►  CrossTrade (US SaaS)
                    │  Hetzner CPX41 · 8 vCPU · 16 GB      │                              │
                    │                                      │                              ▼
                    │  • ralph-live executor + heartbeat   │                    ┌──────────────────────┐
                    │  • IBKR Gateway (user ibg) + VNC     │                    │ NinjaTrader (Chicago) │
                    │  • daily/sunday IBKR backfill        │ ◄── fills webhook ─│ NT + Copier  (UNCHANGED)│
                    │  • ralph-nt-webhook (fills in)       │                    │ 100.70.48.95          │
                    │  • nt-reconciler / fill-parity       │                    └──────────────────────┘
                    │  • eval-threshold / prop-balance     │
                    │  • canary / live-eval / stats-refresh│
                    │  • Postgres (51 GB) — money-path local│
                    │  • API + dashboard + cloudflared     │
                    └─────────────────────────────────────┘
```

**Why this split (the reasoning, so future-me doesn't undo it):**
- The executor is light + latency-tolerant (≈3.5 s CrossTrade round-trips already), so it does **not** need exchange proximity — the NT host owns that. It needs **uptime + isolation + US-region clustering** with CrossTrade and the Chicago NT host, NOT raw cores.
- Discovery is CPU-bound and latency-irrelevant → cheap **dedicated** EU cores (Netcup) are the optimal $/throughput, and an outage just delays a backtest.
- **Postgres lives with `ralph-live`** (money path must have its DB local — a network blip must never stall a `live_positions` write). Discovery reaches the DB over Tailscale; this is fine because discovery's **heavy** data is the **parquet** bars (local on discovery), and only lower-volume, **batched** winners/scores metadata crosses the link.

### 1.5 Constraints

- **C1 — Flat book cutover.** The `ralph-live` executor cutover MUST happen with **zero open `live_positions`** (confirm via SQL). Ideal window: CME closed (weekend). Discovery setup has no such constraint.
- **C2 — One IBKR Gateway.** IBKR Gateway moves to `ralph-live` (live feed for signals). The nightly IBKR backfill also runs on `ralph-live` (needs IBKR), and its parquet output **syncs to `ralph-discovery`**. Do not stand up a second gateway.
- **C3 — `.env` is per-host.** Never copy dora's `.env` blindly — re-create credentials per box (gotcha #6). The DB password, IBKR creds, CrossTrade keys, Telegram tokens move deliberately.
- **C4 — Rollback intact.** Keep dora **powered and unchanged** (services stopped, not deleted) until ≥48 h of clean two-box operation. Delete only after sign-off.
- **C5 — 24/5 discovery is a *consequence* of this split, never a pre-split hack.** Do **NOT** add a cgroup / `nice` / CPU-pinning hack to run the discovery engine 24/5 on the single `dora` box to "get more research throughput" ahead of the split. §1.1 is the reason: research and the money path share dora's CPU with **no fault isolation**, so a runaway backtest or nightly-scoring spike can starve the executor's heartbeat → watchdog SIGTERM → missed exit → **blown funded account**. `nice=5` already exists on the coordinator and did **not** prevent this. 24/5 discovery becomes safe only once `ralph-discovery` owns **dedicated** cores (§1.4) with zero money on the box. **Until the split lands, keep the schedule-managed coordinator pauses** — `ralph-coordinator-schedule.timer` pauses discovery during the market window, and a 24/5 hack would also defeat that pause. Sequencing: the box-split is a prerequisite for 24/5 discovery, which is itself a prerequisite for any non-RTH deploy (EPIC #595 P3 cutover).

### 1.6 Risks

| Risk | Mitigation |
|---|---|
| IBKR Gateway 2FA/VNC re-auth fails on new box | Do it FIRST in Phase 2, well before stopping dora's executor; keep dora's gateway alive as fallback. VNC on `ralph-live:5800`. |
| Open position during cutover | Hard gate: `SELECT count(*) FROM live_positions WHERE status='open'` must be 0. Abort otherwise. |
| Cross-Atlantic DB latency slows discovery | Discovery reads parquet locally; DB traffic is batched. If still slow, fallback = US discovery box or local read-replica (documented, not built). |
| NT fills stop posting (webhook URL changed) | Update NT Copier / webhook target on the Windows host to `ralph-live` Tailscale IP **during** Phase 2; verify a test fill round-trips. |
| `ssh dora` hardcoded across skills/docs breaks tooling | Phase 5 reference sweep + an interim `dora`→`ralph-live` SSH alias to avoid a flag-day break. |
| Data loss on dora deletion | Final snapshot/backup of DB + repo + `/home` before deletion (Phase 6). |

---

## 2. Servers to Buy (Phase 0)

| Box | Provider / Plan | Specs | Region | Price | Setup |
|---|---|---|---|---|---|
| **ralph-discovery** | **Netcup RS 4000 G12** (12-month term) | 12 dedicated EPYC 9645 (Zen5) cores · 32 GB DDR5 ECC · 1 TB NVMe | EU (Nuremberg or Vienna) | **€33.54/mo net** (~$37) | **€0** |
| **ralph-live** | **Hetzner Cloud CPX41** | 8 vCPU (shared AMD) · 16 GB · 240 GB NVMe | **US — Ashburn VA or Hillsboro OR** | ~$33–37/mo | none |

**Sizing notes:**
- `ralph-live` hosts Postgres (51 GB) + IBKR Gateway (java ~1.5 GB) + executor + API + dashboard + webhook + ~12 timers. **16 GB RAM (CPX41) is the comfortable pick.** Budget-minimum is **CPX31** (4 vCPU / 8 GB / 160 GB, ~$18–22) — workable but tight with Postgres + java; only if cost-cutting. Shared vCPU is fine here (none of it is CPU-bound; steal doesn't hurt a mostly-idle, latency-tolerant workload).
- `ralph-discovery` is where dedicated cores matter — do **not** substitute a shared-vCPU box here or you re-create the steal problem.

**Cost reality:** ~$52–67/mo total vs dora's $38.39 today. This is **+$14–29/mo** for ~4× research throughput **and** a US-isolated money path. (The only cheaper path was consolidating everything onto one EU box (~$37) — rejected for money-path safety: real orders shouldn't ride a transatlantic link or share CPU with a backtest swarm.)

---

## 3. Service Allocation

> Source of truth for "what runs where." Derived from dora's live `systemctl` inventory 2026-06-13.

### → `ralph-live` (US, money path)
| Unit | Type | Notes |
|---|---|---|
| `ralph-live.service` | system (sudo) | the executor (`python -m src.live`) |
| `ralph-live-heartbeat.service` + `.timer` | system | #203 watchdog safety net |
| IBKR Gateway (user `ibg`) | login session | + VNC on `:5800` for 2FA recovery |
| `ralph-nt-webhook.service` | user | receives NT fills — **money path** |
| `ralph-nt-reconciler.timer` | user | reconcile `nt_executions` every 60 s |
| `ralph-eval-threshold-monitor.service` + `.timer` | user | auto-flatten on profit target (#336) |
| `ralph-prop-farm-balance.timer` | user | balance updates pre/post-close |
| `ralph-fill-parity-check.timer` | user | #352 |
| `ralph-canary-live-strategies.timer` | user | mass-change canary (every 5 min) |
| `ralph-live-eval.timer` | user | live vs backtest eval |
| `ralph-stats-refresh.timer` | user | refresh `runs_stats_cache` matview (#168) — DB-local |
| `diff-live-vs-bt-bars.timer` | user | live-bars drift diff |
| daily + sunday IBKR backfill + `ralph-backfill-silent-watchdog` | user | need IBKR Gateway; **emit parquet → sync to discovery** |
| `ralph-api.service` + `ralph-dashboard.service` | user | DB-local read views |
| `cloudflared` tunnel (`ralph.rhds.dev`) | @reboot cron | repoint to ralph-live |
| **Postgres** (`ralph` DB, 51 GB) | system | **money-path local DB** |

### → `ralph-discovery` (EU, research)
| Unit | Type | Notes |
|---|---|---|
| `ralph-engine.service` | system | coordinator / discovery (schedule-managed) |
| `ralph-coordinator-schedule.timer` | user | auto pause/resume windows |
| `ralph-nightly-batch.timer` | user | #535 orchestrator (14:05 MT) |
| `ralph-firm-score.timer` | user | nightly firm-score sweep |
| `ralph-edge-validate.timer` | user | FT-pipeline P1 |
| `ralph-winner-refresh.timer` | user | daily winner scoring (Mon-Fri) |
| `forward-test-bench-refresh.timer` | user | bench picker |
| `forward-test-weekly-digest.timer` | user | weekly digest |
| `ralph-ft-funnel.timer` | user | morning funnel (~07:00 MT) |
| `ralph-health-check.timer` | user | engine health |
| **parquet market data** (`engine/data/`, ~35 GB) | files | local — backtests read it; synced from ralph-live backfill |

### Stays on the Windows NT host (Chicago) — UNCHANGED
NinjaTrader 8, NT Copier, CrossTrade routing, the `CopyDailyNTGridCsv` task. **Only change:** repoint the NT→Ralph fills webhook to `ralph-live`'s Tailscale IP.

---

## 4. Migration Runbook

> Run top-to-bottom. Phases 0–1 carry **zero money-path risk** (do anytime). Phase 2 is the careful one — **flat book only**. Each phase ends with a validation gate that must pass before proceeding.

### Phase 0 — Provision (no risk, do first)
- [ ] Buy **Netcup RS 4000 G12** (EU) and **Hetzner CPX41** (US Ashburn/Hillsboro). Choose Ubuntu 24.04 LTS on both.
- [ ] Record the public IPs. On each box, create a non-root sudo user matching dora (`administrator`) and an `ibg` user on ralph-live.
- [ ] Install Tailscale on both, bring up, set hostnames:
      `sudo tailscale up --hostname ralph-discovery` / `--hostname ralph-live`
- [ ] In the Tailscale admin, confirm both appear; note their `100.x` IPs.
- [ ] On the **Mac**, add to `~/.ssh/config`:
      ```
      Host ralph-live
          HostName <ralph-live-tailscale-ip>
          User administrator
      Host ralph-discovery
          HostName <ralph-discovery-tailscale-ip>
          User administrator
      ```
- [ ] Verify `ssh ralph-live` and `ssh ralph-discovery` both land. Confirm passwordless sudo is set up the same as dora (esp. the `ralph-live` restart rule — see gotcha #8/#25).
- [ ] Base install on both: `git`, `bun`, Python 3.11+, build deps. On ralph-live also: Postgres 16, a VNC server for IBKR (`:5800`), and the IBKR Gateway installer.

**Gate 0:** `ssh ralph-live true && ssh ralph-discovery true` succeed; both on Tailscale; sudo works.

### Phase 1 — Stand up ralph-discovery (no money-path risk)
- [ ] `git clone` the repo to `~/live/ralph-trades-v3` on ralph-discovery; build `engine/.venv` (`pip install -e ".[dev]"`).
- [ ] `rsync` parquet from dora → discovery: `rsync -avz --progress dora:~/live/ralph-trades-v3/engine/data/ ralph-discovery:~/live/ralph-trades-v3/engine/data/` (run from Mac, or dora→discovery direct over Tailscale).
- [ ] Create discovery `.env` (NOT copied from dora) with `DATABASE_URL` pointing at **dora's** Postgres over Tailscale for now (`postgresql://ralph:***@dora:5432/ralph`) — validates the engine before the DB moves.
- [ ] Validate WITHOUT enabling timers (avoid double-runs against dora):
  - [ ] Run a single backtest: confirm parquet loads (`parquet_cache_loaded end=` recent), result sane.
  - [ ] `python scripts/edge_validate.py --winner-id <one> --dry-run` → completes.
  - [ ] Confirm 12 cores are real: `nproc` = 12, `cat /proc/stat` steal ≈ 0.

**Gate 1:** a backtest + an edge-validate dry-run complete on discovery against the live DB; steal ≈ 0; timers still disabled.

### Phase 2 — Stand up ralph-live + cut the money path over (FLAT BOOK ONLY)
- [ ] **Confirm flat book:** `psql -h dora -U ralph -d ralph -c "SELECT count(*) FROM live_positions WHERE status='open';"` → **must be 0.** If not, wait for a flat window. Ideal: CME weekend close.
- [ ] **IBKR Gateway first (highest risk):** install on ralph-live, log in, complete 2FA, confirm market data via VNC `ralph-live:5800`. Leave dora's gateway running as fallback until ralph-live's executor is proven.
- [ ] `git clone` repo + build `engine/.venv` on ralph-live.
- [ ] **Move Postgres:** on dora `pg_dump -Fc ralph > /tmp/ralph.dump`; copy to ralph-live; `createdb ralph`; `pg_restore -d ralph /tmp/ralph.dump`. Verify row counts on key tables (`live_strategies`, `prop_farm_accounts`, `winners`, `nt_executions`, `live_positions`) match dora.
- [ ] Create ralph-live `.env` with the **local** `DATABASE_URL` (`localhost:5432`), real IBKR/CrossTrade/Telegram creds.
- [ ] Install all `ralph-live` systemd units (section 3). Do **NOT** start the executor yet.
- [ ] **Repoint NT fills webhook:** on the Windows NT host, change the Ralph fills webhook target from dora's Tailscale IP to `ralph-live`'s. (Check NT Copier / CrossTrade webhook config + any `ralph-nt-webhook` URL.)
- [ ] Repoint the `cloudflared` tunnel (`ralph.rhds.dev`) config to ralph-live; start it.
- [ ] **Cutover:** `ssh dora 'sudo systemctl stop ralph-live'` → `ssh ralph-live 'sudo systemctl start ralph-live'`. (Brief gap is safe at flat book.)
- [ ] Start the rest of the ralph-live units (webhook, reconciler, threshold-monitor, balance, parity, canary, stats-refresh, api, dashboard, backfill).

**Gate 2 (run `/PreMarketCheck` equivalents):**
- [ ] Executor log shows clean startup: IBKR connected, contracts qualified, strategies + follower accounts loaded, `NRestarts=0`.
- [ ] Fire a **test fill** (or wait for the first live signal) → confirm it lands in `nt_executions` via `ralph-nt-webhook` on ralph-live.
- [ ] `ralph.rhds.dev` dashboard renders live (Interceptor verify).
- [ ] Heartbeat watchdog green; canary running.

### Phase 3 — Cut discovery to the new DB + enable timers
- [ ] Repoint ralph-discovery `.env` `DATABASE_URL` → `ralph-live:5432` (over Tailscale) — now the canonical DB.
- [ ] Set up parquet sync ralph-live → ralph-discovery (scheduled `rsync` over Tailscale, or add to the existing Syncthing mesh).
- [ ] Enable + start discovery timers on ralph-discovery (section 3).
- [ ] **Disable ALL dora timers/services** so nothing double-runs: `systemctl --user disable --now <each>`; `sudo systemctl disable --now ralph-live ralph-engine`.

**Gate 3:** discovery timers run on ralph-discovery only; `ListActiveCrons` / `systemctl --user list-timers` on dora shows nothing ralph-active; one nightly-batch cycle completes on discovery writing to the ralph-live DB.

### Phase 4 — Full-cycle validation (soak ≥48 h, dora still powered)
- [ ] `/PreMarketCheck` passes against ralph-live.
- [ ] A full trading session executes: signals fire, orders route CrossTrade→NT, fills return, balances update, eval-threshold + parity + canary all green.
- [ ] `/PostMarketCheck` passes (execution fidelity).
- [ ] A nightly batch + winner-refresh + edge-validate complete on discovery.
- [ ] Deploy-parity / drift alarms quiet.

**Gate 4:** ≥48 h clean two-box operation, one full live session + one full nightly cycle verified.

### Phase 5 — Update all docs & references (both repos + infra)
- [ ] **Interim alias** (prevents a flag-day break): keep an `ssh dora` alias pointing at `ralph-live` until the sweep is done.
- [ ] **ralph-trades-v3 repo:** `CLAUDE.md` (VPS Operations, Deployment), `AGENTS.md`, `docs/RUNBOOK.md`, `docs/DEPLOYMENT_PARITY.md`, `docs/VPS_VERIFICATION.md`, `docs/GOTCHAS.md` — replace `ssh dora` / dora-specific paths with `ralph-live` / `ralph-discovery`, and the systemd unit homes.
- [ ] **dora-cc (`~/.claude`):** skills that `ssh dora` — **PreMarketCheck, PostMarketCheck, FixIssue, RalphUpgrade** — plus `CLAUDE.md` dora references, `scripts/check-deploy-parity-cron.sh`, and memory `feedback_*` files that name dora. Route structural skill edits through `Skill("CreateSkill")`.
- [ ] **Mac:** `~/.ssh/config` (done in Phase 0), the launchctl deploy-parity job (repoint host set or retire), Tailscale ACLs if any.
- [ ] **NT Windows host:** confirm fills webhook now targets ralph-live (done Phase 2); update any dora references in scheduled-task scripts.
- [ ] **cloudflared:** confirm tunnel config committed/documented for ralph-live.

**Gate 5:** `grep -rni "ssh dora\|dora:~\|@dora" ` across both repos returns only intentional/historical references; the interim alias can be removed.

### Phase 6 — Decommission dora
- [ ] Final backup: `pg_dump` (sanity, even though DB already moved), `tar` of `~/live` + `/home`, snapshot the VPS if the provider supports it. Store off-box.
- [ ] Power off dora; wait 24 h with everything green on the new boxes.
- [ ] **Delete the dora VPS** at the provider; cancel billing.
- [ ] Remove the `dora` node from Tailscale; drop the interim SSH alias.

**Gate 6:** dora deleted, billing cancelled, no broken references, two-box system green.

---

## 5. Rollback

At any gate failure before Phase 6:
1. Re-enable dora's services (`sudo systemctl start ralph-live`; `systemctl --user start <timers>`).
2. Repoint the NT fills webhook + cloudflared back to dora.
3. Point discovery `.env` back at dora's DB (or stop discovery).
4. dora's DB is the source of truth until Phase 3 completes; after Phase 3, re-sync dora from ralph-live before rolling back.

Because dora stays powered and unchanged through Phase 5, rollback is "flip services back" — no data reconstruction needed pre-Phase-3.

---

## 6. Morning Quick-Start (do these first)

1. **Verify the day/window:** confirm CME is closed (weekend) or the book is provably flat before touching the money path. `psql -h dora -U ralph -d ralph -c "SELECT count(*) FROM live_positions WHERE status='open';"` → 0.
2. **Buy both servers** (section 2). Pick Ubuntu 24.04 LTS, US region for ralph-live (Ashburn), EU for ralph-discovery.
3. **Phase 0** — Tailscale + SSH + base packages on both. Get `ssh ralph-live` / `ssh ralph-discovery` working.
4. **Phase 1** — stand up ralph-discovery (safe, no money risk). Prove a backtest runs on real dedicated cores.
5. **Only once the book is flat** — **Phase 2** (IBKR Gateway → DB move → executor cutover → webhook repoint). This is the careful one.
6. Then Phases 3–4 (discovery DB cutover + soak), 5 (docs), 6 (delete dora).

**Hard rules:** flat book for Phase 2 · keep dora powered until Phase 6 · never copy `.env` between hosts · IBKR Gateway 2FA before stopping dora's executor · verify a test fill round-trips before walking away.
