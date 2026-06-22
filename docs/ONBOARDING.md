# ralph-trades-v3 — Onboarding Guide

> Generated from the [Understand-Anything](https://github.com/) knowledge graph
> (884 files, 2,266 nodes, 2,590 edges, commit `c36f2f7`). Regenerate with `/understand`.

## 1. Project Overview

**ralph-trades-v3** is an algorithmic trading platform that **discovers, backtests, forward-tests, and live-executes** trading strategies across funded prop-firm accounts. An ML-powered Python engine (16 parallel workers using Thompson Sampling + Bayesian optimization) finds winning strategies, validates them against prop-firm rules, and trades the survivors with real money.

- **Languages:** Python, TypeScript, SQL, Shell, Markdown, YAML, Dockerfile
- **Frameworks:** Next.js 14 + React (dashboard), Hono on Bun (API), standalone Python 3.11 (engine)
- **The one-line architecture:**

```
Engine (Python, 16 workers) ──writes──▶ PostgreSQL ◀──reads── API (Bun/Hono) ◀──fetches── Dashboard (Next.js)
```

## 2. Architecture Layers (9)

| Layer | Files | Complex | What lives here |
|---|---|---|---|
| **Discovery & ML Engine** | 43 | 20 | Discovery loop, parallel coordinator, Apex simulator, Thompson/Bayesian/regime learning |
| **Trading Strategies** | 17 | 4 | The 15+ pluggable strategy implementations (single- & multi-timeframe) |
| **Live Execution & Brokers** | 22 | 13 | System-level live executor + risk/session control, CrossTrade & Tradovate adapters |
| **Data & Persistence** | 174 | 20 | PostgreSQL schema, SQL migrations/tables, ORM models, data loaders |
| **API Layer** | 23 | 12 | Bun/Hono per-feature routers, bearer-auth middleware, db client |
| **Dashboard / Frontend** | 70 | 26 | Next.js 14 app routes (incl. live UI), components, charts |
| **Operational Scripts & Tooling** | 297 | 124 | Deploy/cron wrappers, audit & backfill tools, test suites |
| **Infrastructure & Services** | 75 | 4 | systemd `.service`/`.timer` units, Dockerfiles, compose, CI |
| **Documentation** | 218 | 68 | GOTCHAS, RUNBOOK, prop-farming guides, plans, agent MEMORY |

## 3. Key Concepts

- **Discovery → Validation → Execution pipeline.** Strategies aren't hand-picked — a bandit/Bayesian loop searches the space, Apex simulation gates survivors against funded-account rules, and only validated "winners" reach live execution.
- **PostgreSQL is the contract.** Every tier communicates through the DB (`winners`, `runs`, `bandit_weights`, `optimizer_state`, `live_strategies`, `live_positions`). Engine writes; API reads.
- **Mode-filtering is mandatory.** Every query touching `runs`/`bandits`/`optimizer_state` must filter by `optimization_mode` — or eval-mode and PA-mode work cross-contaminate.
- **Live execution is the danger zone.** `engine/src/live/executor.py` runs as a sudo-managed systemd unit; silent failures mean orphaned positions or missed fills.
- **git is the single deploy plane.** Code reaches the VPS via `git pull` + service restart; a parity cron alarms on drift.

## 4. Guided Tour (13 steps — the recommended reading path)

1. **Orientation** — `README.md`, `AGENTS.md`, `CLAUDE.md` (mission + operational rules)
2. **Discovery entry** — `engine/src/main.py` (~101KB loop) + `engine/src/config.py` (all settings)
3. **Parallel orchestration** — `engine/src/coordinator.py` (1 coordinator + 16 workers)
4. **Learning core** — `learning/{bandit,family_bandit,bayesian,regime}.py` (Thompson + Bayesian + regime)
5. **Strategy library** — `strategies/__init__.py` registry + `trend_mtf.py`, `orb.py`, `vwap_bands.py`, `bb_fade.py`
6. **Prop-firm simulation** — `core/apex.py` + `core/firm_configs.py` (the survival gate)
7. **Live execution** — `live/{executor,risk,session}.py` (real-money trading)
8. **Broker integrations** — `crosstrade/{client,trading}.py`, `tradovate/ibkr_feed.py`
9. **Persistence** — `init_db.sql` core tables (`winners`, `runs`, `bandit_weights`, `optimizer_state`)
10. **API tier** — `api/src/index.ts` bootstrap, `api/src/db.ts`, routers (`winners`, `live`, …) + `middleware/auth.ts`
11. **Dashboard tier** — `dashboard/src/api.ts` client + `app/` routes (home, leaderboard, `live/`)
12. **Containerization** — `docker-compose.yml` + per-service Dockerfiles
13. **Operations** — `deploy-api.sh`, `deploy-dashboard.sh`, `check-deploy-parity-cron.sh`

## 5. File Map (key files by layer)

- **Engine core:** `main.py` (discovery loop), `coordinator.py` (workers), `config.py` (settings), `core/apex.py` (prop-firm sim), `core/firm_configs.py` (per-firm rules)
- **Learning:** `learning/bandit.py`, `family_bandit.py`, `bayesian.py`, `regime.py`
- **Live:** `live/executor.py` (the service), `live/risk.py`, `live/session.py`
- **Brokers:** `crosstrade/{auth,client,trading}.py`, `tradovate/ibkr_feed.py`
- **Data:** `database/models.py` (SQLAlchemy ORM), `init_db.sql`, migrations under `engine/scripts/`
- **API:** `api/src/index.ts`, `api/src/db.ts` (most-depended-upon), `routes/*.ts`, `middleware/auth.ts`
- **Dashboard:** `dashboard/src/api.ts` (shared client), `app/page.tsx`, `app/live/*`
- **Ops:** `deploy-*.sh`, `services/*.service|.timer`, `check-deploy-parity-cron.sh`

## 6. Complexity Hotspots (approach carefully — ranked by connectivity)

| File | Edges | Why it's central |
|---|---|---|
| `engine/src/core/apex.py` | 55 | Prop-firm phase simulator + Numba scoring kernels |
| `engine/src/live/executor.py` | 51 | Live trading executor — bracket orders, risk gates, recovery |
| `engine/src/indicators/numba_lib.py` | 48 | JIT-compiled indicator library (EMA/RSI/ATR/…) |
| `engine/src/database/models.py` | 38 | ORM models for the entire schema |
| `scripts/refresh_bench.ts` | 32 | Bench-management orchestrator (enroll/verify/promote/rotate) |

Additional high-connectivity files worth caution: the post-market audit suite (`engine/tests/test_post_market_audit_*.py`), `engine/scripts/bar_drift_analyzer.py`, and `engine/scripts/concurrency_harness.py`.

---

### Notes & limitations

- **Imports edges are sparse (30).** The deterministic scanner stored its import map per-file rather than at the top level, so the graph's import-recovery backfill no-op'd. Module dependency structure is still well-represented via `exports` (983) and `contains` (1,337) edges.
- This guide reflects the repo at commit `c36f2f7`. Re-run `/understand` after significant changes; incremental updates are enabled (fingerprint baseline written for 884 files).
