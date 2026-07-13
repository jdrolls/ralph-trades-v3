# Dora → ralph-live + ralph-discovery Migration (PRD + Runbook)

> **Status:** Phases 0–3 COMPLETE. Phase 2 (money-path cutover to ralph-live) done 2026-06-28; **Phase 3 (discovery cut to the ralph-live DB + timers enabled) done 2026-06-29 — Gate 3 passed (#804).** Discovery now runs research 24/7 on ralph-live's DB at 0% steal; dora is quiesced (0 active ralph timers) and powered as the rollback baseline. **Next: Phase 4 — ≥48 h two-box soak, then Phase 5 (docs) + Phase 6 (decommission dora).**
> **Author:** Jonathan + Dora · **Created:** 2026-06-13 · **Updated:** 2026-06-29 (Phase 3 cutover complete)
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
                    │  OVH VPS-4 · 8 vCore · 24 GB · US    │                              │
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
| **ralph-discovery** | **Netcup RS 4000 G12** (12-month term — **annual chosen 2026-06-27**) | 12 dedicated EPYC 9645 (Zen5) cores · 32 GB DDR5 ECC · 1 TB NVMe | EU (Nuremberg or Vienna) | **€33.54/mo net** (~$37) | **€0** |
| **ralph-live** | **OVH Cloud VPS-4** (monthly) | 8 vCore · 24 GB · 200 GB NVMe | **US — Vint Hill VA (Ashburn metro) or Hillsboro OR** | **$27.50/mo** (verified 2026-06-27) | none |

> **Why ralph-live is OVH, not Hetzner (so future-me doesn't "fix" it back):** the original plan named **Hetzner CPX41 (~$33–37/mo)**. Hetzner's **June 15, 2026 price adjustment raised the CPX line +144–176%** — the current equivalent (CPX42, 8 vCPU/16 GB) is now **~$70/mo**, double the estimate. OVH's US VPS-4 delivers **more RAM (24 GB vs 16 GB)** in the same US regions for **$27.50/mo** monthly with no setup fee. ralph-live is not CPU-bound (executor is latency-tolerant, ~3.5 s round-trips), so shared vCPU is fine on the money path.

**Sizing notes:**
- `ralph-live` hosts Postgres (51 GB) + IBKR Gateway (java ~1.5 GB) + executor + API + dashboard + webhook + ~12 timers. **OVH VPS-4's 24 GB RAM is comfortable** for Postgres + java. Shared vCPU is fine here (none of it is CPU-bound; steal doesn't hurt a mostly-idle, latency-tolerant workload). If OVH VPS-4 is ever unavailable in a US region, a ~16 GB US box from any reputable provider works — the requirement is US-region + uptime + isolation, not raw cores.
- `ralph-discovery` is where dedicated cores matter — do **not** substitute a shared-vCPU box here (e.g. Contabo's oversubscribed vCPUs) or you re-create the steal problem. Netcup RS dedicated EPYC cores are the pick; the **annual term was chosen 2026-06-27** to hedge rising compute costs (~16% cheaper than monthly, €0 setup) — accepted tradeoff vs the month-to-month bail option.

**Cost reality:** ~$37 (Netcup annual) + $27.50 (OVH monthly) ≈ **~$64.50/mo total** vs dora's $38.39 today. This is **+~$26/mo** for ~4× research throughput **and** a US-isolated money path. (The only cheaper path was consolidating everything onto one EU box (~$37) — rejected for money-path safety: real orders shouldn't ride a transatlantic link or share CPU with a backtest swarm.)

---

## 2.1 As-Built — Phase 0 (recorded 2026-06-27)

> Provisioning, hardening, and Tailscale mesh are done. Ground truth for the two boxes:

| | ralph-live | ralph-discovery |
|---|---|---|
| Provider / plan | OVH VPS-4 (monthly, $27.50) | Netcup RS 4000 G12 (**annual**) |
| OS as provisioned | **Ubuntu 26.04** (resolute) | **Debian 13** (trixie) |
| CPU / RAM / disk | 8 vCore / 22 GiB / 191 G free | 12 dedicated EPYC 9645 / 31 GiB / 965 G free |
| Public IP | 135.148.42.225 | 159.195.139.71 |
| Tailscale IP | 100.92.182.40 | 100.127.125.6 |
| SSH | key-only (`sshd_config.d/00-ralph-hardening.conf`; password auth OFF) | key-only (same) |
| sudo | NOPASSWD (user `ubuntu`) | root |

- **dora** stays on the tailnet at `100.82.174.29` (parquet source + DB host until the Phase 3 cutover).
- **Mac** `~/.ssh/config` has `ralph-live` / `ralph-discovery` aliases (Tailscale IPs; public IPs kept as fallback).
- Cross-box link verified: discovery→live `tailscale ping` = **94 ms direct** (transatlantic RTT — as the architecture budgets for: local parquet, only batched DB metadata crosses the link).
- Base packages on both: git, curl, build-essential, rsync, ca-certificates, **Tailscale 1.98.4**.
- **Python pin (decision 2026-06-27):** system interpreters are 3.14 (live) / 3.13 (discovery); dora's engine runs **3.12.3** (`requires-python >=3.11`). We **pin Python 3.12 via `uv`** on both — numerical parity with dora's backtests + ML-wheel availability. Do NOT build the venv on the system interpreter.
- **OS divergence accepted:** the runbook originally specified "Ubuntu 24.04 on both"; actual is Ubuntu 26.04 / Debian 13. Proceeding as-is — the engine is venv-based and OS-agnostic; re-imaging for parity was judged not worth the rebuild.

**Gate 0: PASSED** — `ssh ralph-live` + `ssh ralph-discovery` succeed key-only; both on Tailscale; sudo works; cross-box link verified.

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
- [ ] Buy **Netcup RS 4000 G12** (EU, annual term) and **OVH Cloud VPS-4** (US Vint Hill/Hillsboro, monthly). Choose Ubuntu 24.04 LTS on both.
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
  - [ ] **Use `enable --now`, never bare `enable`, for every interval `--user` timer** (issue #806). `enable` alone wires the boot symlink but does NOT start the timer — it stays `enabled` yet `inactive` (fires nothing) until the next reboot. `enable --now` enables AND starts in one step. This is exactly how `ralph-nt-reconciler.timer` went dead after the #805 cutover: fills round-tripped into `nt_executions` but never reconciled. Concretely, for **each** interval timer (esp. `ralph-nt-reconciler.timer` and `ralph-fill-parity-check.timer`):
    ```bash
    ssh ralph-live 'systemctl --user enable --now ralph-nt-reconciler.timer ralph-fill-parity-check.timer \
                       ralph-eval-threshold-monitor.timer ralph-prop-farm-balance.timer \
                       ralph-canary-live-strategies.timer ralph-stats-refresh.timer \
                       ralph-daily-ibkr-backfill.timer'
    ```
  - [ ] **Post-step assertion — every started timer is actually `active`** (issue #806). Bare `is-enabled` would pass a never-started timer; assert `is-active`:
    ```bash
    ssh ralph-live 'for t in ralph-nt-reconciler.timer ralph-fill-parity-check.timer \
                            ralph-eval-threshold-monitor.timer ralph-prop-farm-balance.timer \
                            ralph-canary-live-strategies.timer ralph-stats-refresh.timer \
                            ralph-daily-ibkr-backfill.timer; do
        printf "%-40s %s\n" "$t" "$(systemctl --user is-active "$t")"
      done'
    # EVERY line must read `active`. Any `inactive` → `systemctl --user start <timer>` and re-check.
    ```

**Gate 2 (run `/PreMarketCheck` equivalents):**
- [ ] Executor log shows clean startup: IBKR connected, contracts qualified, strategies + follower accounts loaded, `NRestarts=0`.
- [ ] Fire a **test fill** (or wait for the first live signal) → confirm it lands in `nt_executions` via `ralph-nt-webhook` on ralph-live.
- [ ] **Reconciler/parity timers are `active` AND reconciling** (issue #806): `systemctl --user is-active ralph-nt-reconciler.timer ralph-fill-parity-check.timer` both `active`; the test fill's `nt_executions` row gets `classification`/`matched_position_id`/`reconciled_at` populated within ~2 reconciler cycles (≤2 min). An `enabled & inactive` timer is functionally dead — `live-trading-check.sh` Section 9b now flags this as a distinct CRITICAL, but assert it here too at bring-up.
- [ ] `ralph.rhds.dev` dashboard renders live (Interceptor verify).
- [ ] Heartbeat watchdog green; canary running.

### Phase 3 — Cut discovery to the new DB + enable timers — ✅ COMPLETE (2026-06-29, #804)
- [x] Repoint discovery's DB connection dora → ralph-live. **Done by repointing the `ralph-db-tunnel.service` SSH endpoint** (`administrator@dora` → `ubuntu@100.92.182.40`, keeping `127.0.0.1:5432:127.0.0.1:5432`) rather than editing `.env` — discovery's `DATABASE_URL`/`POSTGRES_HOST` already target `127.0.0.1:5432` through the tunnel. Added discovery's key to ralph-live `authorized_keys`. Verified discovery queries ralph-live (`live_strategies=294`, `runs` matches ralph-live not dora).
- [x] Parquet sync ralph-live → discovery: `ralph-parquet-sync.timer` on discovery (daily 23:15 UTC, `Persistent`), **additive pull** (`rsync -a`, **no `--delete`** to protect discovery's 32 GB history).
- [x] Enable + start discovery timers on ralph-discovery — installed as **root-user units** (`/root/.config/systemd/user/`, `enable-linger root`; nightly-batch is a `--user` unit that drives the engine via `systemctl --user`). Engine runs **24/7 self-healing** (`Restart=always`, `default.target`); the `coordinator-market-schedule` RTH-pause is **deliberately NOT enabled** (discovery is a dedicated research box with no co-located executor) and nightly-batch is patched so it won't resurrect it. Issue #1046 (2026-07-13) aligns the script itself with this as-built state: it keeps the engine up 24/7 unless `RALPH_COORDINATOR_MARKET_PAUSE=true` explicitly restores the legacy Mon-Fri 08:00–16:15 ET pause. Discovery's timezone set to **UTC** (matching dora) so bare-`OnCalendar` timers fire at the intended UTC times. Timers pre-stamped on enable to avoid a Persistent catch-up burst.
- [x] **Disable ALL dora timers/services** so nothing double-runs: discovery research set + all 13 money-monitor `--user` timers disabled (`systemctl --user disable --now`); system `ralph-live-heartbeat.timer` disabled via `sudo`. ralph-live runs its own full monitoring set, so dora's were confirmed redundant. dora's engine `inactive`, 0 active ralph timers.

**Gate 3:** ✅ **PASSED (2026-06-29).** Discovery's engine/timers run on ralph-discovery only (`systemctl --user list-timers` on dora shows nothing ralph-active). Discovery reads+writes the **ralph-live** DB. A manual cycle (`edge-validate` + `winner-refresh`, in lieu of waiting for the scheduled nightly-batch) completed on discovery writing to ralph-live: edge-validate re-scored 2,433 winners, winner-refresh wrote 238 score updates, the engine added ~4,900 `runs` (418,536 → 423,415) — both jobs exit 0, no errors, **CPU steal = 0.0%** under full load (vs dora's ~70%). `runs` present on ralph-live (423,415) + both `winners→runs` FKs restored & validated (0 orphan winners).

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

#### Phase 6.0 — Neutralize the old stack FIRST (split-brain prevention, issue #809)

> **🛑 TARGET THE REAL OLD BOX — NOT the `ssh dora` alias.** Post-migration (Phase 5)
> `ssh dora` is an **interim alias that points at the LIVE `ralph-live` box**, and
> the real old box is reached via a distinct host entry (e.g. `ssh dora-legacy`,
> or its direct IP `38.247.148.8`, user `administrator`). Every command in this
> section is destructive (`mask`, `pkill -9`, `crontab` rewrite). Running any of
> them against `dora` would **mask the LIVE executor and no-op the LIVE
> health-check — the split-brain inverted.** In the commands below, `<old-box>`
> means the real decommissioned host, never the alias.
>
> **Pre-flight identity assertion — run this FIRST and confirm the output before ANY step:**
> ```bash
> ssh <old-box> 'echo "host=$(hostname) user=$(whoami)"; echo "ralph-live=$(sudo -n systemctl is-active ralph-live 2>/dev/null || echo unknown)"'
> # Must be the OLD box (its hostname/administrator user), and its ralph-live must
> # already be inactive/dead. If this shows the LIVE box (ralph-live's hostname,
> # user ubuntu, ralph-live=active) — STOP: you are on the alias. Do NOT proceed.
> ```

> **Why this is step one.** A "stopped but not neutralized" old box will resurrect
> itself. On **2026-06-29** the old dora `live-trading-check.sh` cron
> (`sudo systemctl restart ralph-live` at each session open) restarted the
> decommissioned executor; dora then queried the shared CrossTrade sim accounts,
> saw ralph-live's real open positions as "orphans," and **`reconcile_flattening_orphan`
> force-flattened 3 opening trades** (~−$130, mislabeled as SL exits). `systemctl
> disable` does **not** block an explicit `restart`, so disabling is not enough. Run
> ALL of the following on the OLD box and verify zero processes BEFORE power-off.

- [ ] **Stop + kill the escapee.** The executor escapes the systemd cgroup (gotcha #5), so `stop` alone leaves the python process alive:
      ```bash
      ssh -t <old-box> 'sudo systemctl stop ralph-live; sudo pkill -9 -f "src\.live"'
      ```
- [ ] **Mask the live unit** (defense-in-depth — a mask DOES block `restart`; `disable` does not). Needs a real sudo tty (not the passwordless allowlist):
      ```bash
      ssh -t <old-box> 'sudo systemctl mask --now ralph-live'
      ```
- [ ] **Relocate/remove the unit files** so they cannot be re-enabled by mistake. `ralph-live.service` is a **system** unit (`/etc/systemd/system/`, needs sudo); the discovery `ralph-engine.service` `--user` unit is relocated by moving the file (mask fails on a real file, only works on a symlink):
      ```bash
      ssh -t <old-box> 'sudo mv /etc/systemd/system/ralph-live.service /etc/systemd/system/ralph-live.service.DECOMMISSIONED; sudo systemctl daemon-reload'
      # discovery unit (user): mv ~/.config/systemd/user/ralph-engine.service ~/.config/systemd/user/ralph-engine.service.DISABLED-<date>
      ```
- [ ] **Remove (not just comment) the cron resurrection lines.** Comments rot back in; delete them. Back up the crontab first:
      ```bash
      ssh <old-box> 'crontab -l > ~/crontab.backup.$(date +%Y%m%d-decommission); crontab -l | grep -v "live-trading-check.sh" | crontab -'
      ```
- [ ] **Drop the code-level backstop sentinel** so that even if a cron line or the unit ever comes back, `live-trading-check.sh` is a no-op on this host (issue #809 — the gate short-circuits before Section 2's `sudo systemctl restart ralph-live`). The sentinel is gitignored + per-host, so it never gates a live box:
      ```bash
      ssh <old-box> 'touch ~/live/ralph-trades-v3/.ralph-decommissioned'
      ```
- [ ] **Audit for OTHER resurrection vectors** — confirm no remaining cron/timer/script on the old box issues `systemctl start/restart ralph-*`:
      ```bash
      ssh <old-box> 'crontab -l | grep -vE "^\s*#" | grep -nE "ralph|systemctl|\.sh"; systemctl --user list-timers --all | grep -i ralph; grep -rlE "systemctl (restart|start).*ralph-(live|engine)" ~/live/scripts ~/live/ralph-trades-v3/scripts 2>/dev/null'
      ```
      (Read-only journalctl watchers like `gold-fill-watch.sh` do NOT restart anything — those are fine.)

**Gate 6.0 — old stack neutralized:** on the old box, `sudo systemctl is-active ralph-live` = `inactive` AND `is-enabled` = `masked`; `ps -eo pid,cmd | grep -E "src[.]live|src[.]coordinator" | grep -v grep` = empty; `systemctl --user list-timers --all | grep -i ralph` = empty; the `live-trading-check.sh` cron lines are **gone** (not commented); `.ralph-decommissioned` present. Only after this passes → power off.

#### Phase 6.1 — Delete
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
