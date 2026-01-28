# Ralph Trades V3.6 - AI Agent Entry Point

**AGENTS.md** - The authoritative entry point for AI agents working on this codebase.

> **Version:** 3.6 (Category Leaderboard)  
> **Updated:** 2026-01-27  
> **Status:** ACTIVE - Production Ready

---

## Quick Start (Read This First)

1. **Current Version:** V3.6 "Category Leaderboard" - **ACTIVE**
2. **Version Plan:** [`PLAN_v3-5.md`](./PLAN_v3-5.md) - Implementation details and history
3. **Full Docs:** [`docs/INDEX.md`](./docs/INDEX.md) - Complete documentation index

---

## What is Ralph Trades?

Ralph is a **self-learning strategy discovery engine** for futures trading. It:

1. **Discovers** profitable trading strategies via Thompson Sampling + Bayesian Optimization
2. **Validates** against Apex Trader Funding's 3-phase evaluation criteria
3. **Exports** winning strategies as NinjaTrader C# code for live trading

### V3.6 New Features (Category Leaderboard)

- **Category View:** Groups strategies by (type, instrument, timeframe) to reduce clutter
- **Phase Toggle:** Combined/P1/P2/P3 affects which score/pass rate/avg days displayed
- **Sortable Columns:** Click Score, Pass Rate, Avg Days, Variants to sort
- **Confidence Tiers:** Heat bars show variant count (emerging → converged)
- **Expandable Rows:** Click to see parameter ranges and all variants

### Previous Version Features

### Previous Version Features

- **Fixed NinjaScript Compilation:** All exports now compile in NinjaTrader 8
- **Complete Using Declarations:** 20 required namespaces including DataAnnotations
- **Apex Guardrails:** Daily loss limit and drawdown alert in generated strategies
- **8 Strategy Types with Logic:** donchian, trend, mr, orb, keltner, bb_squeeze, stochastic_pop, session_momentum
- **Single Generator:** Archived Python generator, TypeScript is now the only source

### V3.5 Capabilities

- **9 Strategy Types:** ORB, Trend, Mean Reversion, Donchian, Value Area + 4 new (Keltner, BB Squeeze, Stochastic Pop, Session Momentum)
- **5 Instrument Families:** Indices, Metals, Energy, Currencies, Rates
- **Family-Aware Bandit:** Two-level Thompson Sampling (family → instrument)
- **Trading Calendar:** Accurate tradeable days for phase scoring
- **Auto-Robustness:** Automatic mode switching based on winner queue

---

## Architecture Overview

```
ralph-trades-v3/
├── engine/              # Python 3.12 - Strategy discovery + backtesting
│   ├── src/main.py      # Coordinator & main loop
│   ├── src/core/apex.py # Apex Phase Simulator
│   └── src/strategies/  # V3.5: Modular strategy registry
├── api/                 # TypeScript (Bun + Hono) - REST API
├── dashboard/           # TypeScript (Next.js 14) - Real-time UI
├── scripts/             # Deployment & migration scripts
└── docs/                # All documentation (see INDEX.md)
```

---

## Current Workstreams (V3.5)

| Workstream | Branch | Focus | Status |
|------------|--------|-------|--------|
| **Alpha** | `feature/3.5-alpha-engine` | Engine: tick fix, strategies, families | **Merged** |
| **Bravo** | `feature/3.5-bravo-scoring` | Phase scoring, trading calendar | **Merged** |
| **Charlie** | `feature/3.5-charlie-dashboard` | Dashboard: tooltips, About Ralph | **Merged** |
| **Delta** | `feature/3.5-delta-docs` | Documentation cleanup | **Merged** |

---

## Key Files for AI Agents

| Purpose | File | Notes |
|---------|------|-------|
| This entry point | `AGENTS.md` | Start here |
| Current plan | `PLAN_v3-5.md` | V3.5 implementation details |
| Doc index | `docs/INDEX.md` | Navigation hub |
| Quick start | `docs/QUICKSTART.md` | Setup instructions |
| Operations | `docs/RUNBOOK.md` | VPS management |
| Database | `docs/DATABASE_REFERENCE.md` | Schema reference |
| Apex rules | `docs/APEX_INTEGRATION.md` | Phase 1/2/3 logic |

---

## Infrastructure

| Component | Location | Port |
|-----------|----------|------|
| Engine | VPS: `~/live/ralph-trades-v3/engine/` | N/A |
| API | VPS: `~/live/ralph-trades-v3/api/` | 4000 |
| Dashboard | VPS: `~/live/ralph-trades-v3/dashboard/` | 3000 |
| PostgreSQL | VPS: localhost | 5432 |
| Data Cache | VPS: `~/vault/Trading/data/cache/` | N/A |

**SSH Access:** `ssh dora` (configured in ~/.ssh/config)  
**DB Connection:** `postgresql://ralph:ralph@localhost:5432/ralph`

---

## Critical Context

### Apex Trader Funding Phases

| Phase | Goal | Rules |
|-------|------|-------|
| **Phase 1 (Sprint)** | $3k profit fast | No min days, no consistency rule |
| **Phase 2 (PA Builder)** | $3k in 8+ days | 30% consistency rule applies |
| **Phase 3 (Income)** | 365-day survival | $800 mini-cycles, consistency rule |

### Key Decisions

- **DSR (Deflated Sharpe):** ENABLED globally to prevent false discoveries
- **Robustness First:** Prioritize parameter plateaus over peaks
- **Real Data Only:** DataBento 1-min bars, no synthetic data

---

## Common Tasks

### Check Engine Status
```bash
ssh dora "cd ~/live/ralph-trades-v3 && cat engine/state/status.json | jq"
```

### View Recent Winners
```bash
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"SELECT name, strategy_type_id, apex_potential_score FROM winners ORDER BY created_at DESC LIMIT 5;\""
```

### Deploy Changes
```bash
# Full sync + deploy (recommended)
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"

# Deploy specific service
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh api"
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh dashboard"

# Check status only
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh status"
```

---

## Pre-Session Checklist (AI Agents)

Before starting work, verify:

```bash
# 1. Git status clean?
git status  # Should show "nothing to commit" or known changes

# 2. Correct branch?
git branch --show-current  # Should be 'main' or your feature branch

# 3. VPS services running?
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh status"

# 4. Recent commits context?
git log --oneline -5  # Understand recent changes
```

### Common VPS Issues

| Issue | Fix |
|-------|-----|
| `bun: command not found` | Use `scripts/deploy.sh` (handles PATH) |
| `Port 4000 in use` | `ssh dora "pkill -f 'bun.*api'"` then redeploy |
| Dashboard shows old content | Rebuild: `ssh dora "bash scripts/deploy.sh dashboard"` |
| API returns 404 | Check route prefix: `/api/winners` not `/winners` |

---

## Documentation Map

```
docs/
├── INDEX.md              # Start here for navigation
├── QUICKSTART.md         # Local dev setup
├── APEX_INTEGRATION.md   # Phase simulation details
├── DATABASE_REFERENCE.md # Schema & migrations
├── INFRASTRUCTURE.md     # VPS setup
├── RUNBOOK.md            # Operations guide
├── DEVELOPER_HANDOFF.md  # Onboarding
├── EXTENDING.md          # Adding strategies
├── KNOWN_ISSUES.md       # Current bugs
├── V4_ROADMAP.md         # Future plans
└── archive/              # Historical docs
    ├── plans/            # Old version plans
    ├── reports/          # Update reports
    └── legacy/           # Superseded docs
```

---

## Git Workflow

### Branch Naming
- `fix/short-description` - Bug fixes
- `feature/short-description` - New features  
- `refactor/short-description` - Code improvements

### Commit Format
```
type: [TASK#] short description

- Detail 1
- Detail 2
```

Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`

---

## Need More Context?

1. **Implementation details:** Read `PLAN_v3-5.md`
2. **Database schema:** Read `docs/DATABASE_REFERENCE.md`
3. **Deployment:** Read `docs/RUNBOOK.md`
4. **Adding strategies:** Read `docs/EXTENDING.md`

---

**End of AGENTS.md** - For detailed docs, see [`docs/INDEX.md`](./docs/INDEX.md)
