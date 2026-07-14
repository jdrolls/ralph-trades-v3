# Ralph Trades V5.1 - AI Agent Entry Point

**AGENTS.md** - The authoritative entry point for AI agents working on this codebase.

> **Version:** 5.1.4 / V4.1.27 live executor (Persisted nt_executions.classification)
> **Updated:** 2026-05-03
> **Status:** DEPLOYED - Engine: dual-mode (eval + PA workers), 50K accounts, 32 active instruments. Live executor: CrossTrade execution, sibling-fill reconciler (V4.1.26), bar-range SL-proximity guard (V4.1.24), pre-session test fill classification (V4.1.24), persisted nt_executions.classification (V4.1.27).

---

## Quick Start (Read This First)

1. **Current Version:** See header above for current version
2. **Full Docs:** [`docs/INDEX.md`](./docs/INDEX.md) - Complete documentation index
3. **Codebase map:** [`docs/ONBOARDING.md`](./docs/ONBOARDING.md) - Auto-generated architecture/onboarding guide (9 layers, 13-step guided tour, complexity hotspots). Regenerate with the `/understand-onboard` command (Understand-Anything plugin); the underlying graph lives in the git-ignored `.understand-anything/`.
4. **Parallel work:** When sibling agents are running on this repo, spawn agents with `isolation: "worktree"` — see [`docs/GIT_WORKFLOW.md`](./docs/GIT_WORKFLOW.md)

---

## Review guidelines

> **Placement matters.** OpenAI Codex reads the first **32 KiB** of AGENTS.md (root + nested combined) and its automatic PR-review feature applies the guidelines in *this* section. As of issue [#1043](https://github.com/jdrolls/ralph-trades-v3/issues/1043) the whole file is back under 32 KiB (the historical changelog moved to [`docs/CHANGELOG_AGENTS.md`](./docs/CHANGELOG_AGENTS.md)), so Codex reads all of it — but keep this section near the top anyway as defense-in-depth, and **do not let AGENTS.md grow back past the 32 KiB boundary** (`wc -c AGENTS.md`). Operator setup for Codex cloud review lives in [`docs/REMOTE_DEV.md`](./docs/REMOTE_DEV.md) ("Codex cloud environment").

**Ralph is real-money trading code. Review with money-path failure as the default risk.** Prioritize findings in this order:

1. **Money-path correctness** — order execution, risk gates, and any write to `live_strategies` or `prop_farm_accounts`. A wrong fill, a skipped risk check, or a mis-scoped `live_strategies` update can blow a funded account. Flag any unfiltered or role/seat-wide write to these tables.
2. **Silent-failure patterns** — flag `set -e` shells that capture an exit code on a separate line (`cmd; EXIT=$?` aborts before the capture — use `EXIT=0; cmd || EXIT=$?`; gotcha #81), and any `catch`/fallback that proceeds on degraded or empty data instead of failing loud. Fail-open on missing market data or a degraded feed is a defect, not resilience.
3. **Mode-filtering on DB queries** — every query touching `runs`, `bandit_weights`, or `optimizer_state` MUST filter by `optimization_mode`/`mode` (gotcha #12). A missing filter loops workers or breaks exploration floors.
4. **SQL schema drift** — a referenced column must both **exist AND be populated**. New/renamed columns need a migration; a column that exists but is always NULL silently breaks the consumer. Presence is not population.
5. **Secrets / credential leakage** — no production credential, hostname secret, `.env` value, or API token in source, logs, comments, test fixtures, or committed config.

**Always explicitly flag:**
- Any **new unattended write path to the production DB** (a cron/job/script that writes prod without a human in the loop).
- Any change to a **deploy trigger** (deploy tags, `autodeploy.sh`, deploy workflows/scripts, launchd/systemd deploy units).

Codex review is **additive** — it never replaces the human review chain (`/security-review` → `/code-review` → post-merge audit), which stays mandatory on every non-trivial PR.

---

## What is Ralph Trades?

Ralph is a **self-learning strategy discovery engine** for futures trading. It:

1. **Discovers** profitable trading strategies via dual-mode Thompson Sampling + Bayesian Optimization
2. **Validates** against Apex Trader Funding's V4.0 rules (simplified eval + PA sustainability gauntlet)
3. **Ranks** two independent winner categories: Eval Winners (pass rate × speed) and PA Winners (dollar extraction EV)
4. **Executes** winning strategies live via CrossTrade webhooks (V4.1, primary) with IBKR market data. Tradovate kept as fallback.

---

## Current Version — V5.1.1

Ralph Trades runs the **V5.1 dual-mode engine** (Eval + PA) on the **Apex 4.0** edge-first scoring core, executing live via **CrossTrade webhooks (V4.1, primary)** with IBKR market data (Tradovate kept as fallback). The V5.1.1 point release added leaderboard fixes and the strategy detail page.

📜 **Full per-version feature history** — every V5.x / V4.x / V3.x release note, migration, and the version-history table — lives in [`docs/CHANGELOG_AGENTS.md`](./docs/CHANGELOG_AGENTS.md). It was moved out of this file (issue [#1043](https://github.com/jdrolls/ralph-trades-v3/issues/1043)) so the entire AGENTS.md stays within OpenAI Codex's 32 KiB read window and Codex sees every gotcha, key-file, and VPS-ops section below.

## Current Capabilities

### Data
- **40 Instruments** (32 active / 8 inactive as of 2026-06-20) across 7 families (Indices, Metals, Energy, Currencies, Rates, Agriculture, Crypto) — availability is DB-driven via `instruments.active`; see the [per-firm matrix](docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md)
- **7 Timeframes:** 1m, 2m, 5m, 10m, 15m, 30m, 60m (all derived from 1m)
- **Data Source:** NinjaTrader exports (primary) with Tradovate API refresh (nightly) and DataBento parquet fallback

### Strategies (15 total)

#### Original Strategies (10)
| Strategy | Type | Timeframes | Description |
|----------|------|------------|-------------|
| `orb` | breakout | 1m | Opening Range Breakout |
| `trend` | trend_following | 1m | EMA Crossover |
| `trend_mtf` | trend_following | 1m, 15m | EMA with HTF confirmation |
| `mr` | mean_reversion | 1m | RSI/Z-Score Mean Reversion |
| `donchian` | breakout | 1m | Donchian Channel Breakout |
| `va` | mean_reversion | 1m | VWAP + ATR Band Reversion (V3.15 rewrite) |
| `keltner` | volatility | 1m | Keltner Channel Breakout |
| `bb_squeeze` | volatility | 1m | Bollinger Squeeze Breakout |
| `stoch_pop` | momentum | 1m | Stochastic Pop |
| `session_mom` | time_based | 1m | Asian/London Session Momentum |

#### V3.13 Scalping Suite (5) - For Phase 2/3 Consistency
| Strategy | Type | Trades/Day | Description |
|----------|------|------------|-------------|
| `rsi_bounce` | mean_reversion | 20-40 | RSI extremes + ATR bands + rejection |
| `vwap_bands` | mean_reversion | 10-20 | VWAP deviation + RSI confirmation |
| `micro_scalp` | trend_following | 15-30 | EMA trend + RSI pullback |
| `bb_fade` | mean_reversion | 15-25 | Bollinger Band touch fade |
| `grid_scalp` | mean_reversion | 30-50+ | Range grid trading |

### Learning
- **Thompson Sampling:** Family-aware strategy selection
- **Bayesian Optimization:** Gaussian Process parameter search
- **Regime Detection:** 4 market states (LowVol/HighVol × Ranging/Trending)
- **Deflated Sharpe Ratio:** Multiple testing correction

---

## Architecture Overview

```
ralph-trades-v3/
├── engine/                    # Python 3.12 - Strategy discovery + backtesting
│   ├── src/main.py            # Main discovery loop
│   ├── src/coordinator.py     # Parallel worker management
│   ├── src/core/apex.py       # Apex Phase Simulator
│   ├── src/data/loader.py     # Multi-timeframe data loading (V3.7)
│   ├── src/strategies/        # Modular strategy registry (15 strategies)
│   │   ├── __init__.py        # BaseStrategy + registry
│   │   ├── trend.py           # Single-timeframe example
│   │   └── trend_mtf.py       # Multi-timeframe example (V3.7)
│   ├── src/tradovate/        # V4.0: Tradovate API client
│   ├── src/live/             # V4.0: Live trading engine
│   ├── src/jobs/             # V4.0: Scheduled jobs
│   └── src/monitoring/       # V4.0: Performance monitoring
├── api/                       # TypeScript (Bun + Hono) - REST API
├── dashboard/                 # TypeScript (Next.js 14) - Real-time UI
├── scripts/                   # Deployment & migration scripts
└── docs/                      # All documentation (see INDEX.md)
```

---

## Key Files for AI Agents

| Purpose | File | Notes |
|---------|------|-------|
| This entry point | `AGENTS.md` | Start here |
| V3.11 plan | `docs/archive/plans/PLAN_v3-11.md` | Exploration/exploitation rebalancing |
| V3.8 plan | `docs/archive/plans/PLAN_v3-8.md` | Timeframe exploration implementation |
| V3.7 plan | `docs/archive/plans/PLAN_v3-7.md` | Multi-timeframe implementation |
| Doc index | `docs/INDEX.md` | Navigation hub |
| Add strategies | `docs/EXTENDING.md` | **Includes multi-timeframe guide** |
| Operations | `docs/RUNBOOK.md` | VPS management |
| Database | `docs/DATABASE_REFERENCE.md` | Schema reference |
| V4.0 migration | `scripts/migrate_v4-0_all.sql` | 6 new tables for live trading |

---

## Multi-Timeframe Development Guide

### Creating a Multi-Timeframe Strategy

```python
# engine/src/strategies/your_mtf_strategy.py

from typing import Dict, Union
import pandas as pd
from . import BaseStrategy

class YourMTFStrategy(BaseStrategy):
    name = "your_mtf"
    category = "trend_following"
    
    # Declare required timeframes
    required_timeframes = ["1m", "5m", "15m"]
    
    parameter_schema = {
        "fast_period": {"type": "int", "min": 5, "max": 20, "default": 9},
        # ...
    }
    
    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        # Extract timeframes from data dict
        df_1m = data["1m"]
        df_5m = data["5m"]
        df_15m = data["15m"]
        
        # Use higher timeframes for trend filter
        # Generate signals on 1m index
        # Return DataFrame indexed on 1m bars
```

### Register the Strategy

```python
# In engine/src/strategies/__init__.py

from .your_mtf import YourMTFStrategy

STRATEGY_REGISTRY = {
    # ... existing strategies
    "your_mtf": YourMTFStrategy(),
}
```

### Using the Data Loader

```python
from src.data.loader import DataLoader

loader = DataLoader()

# Single timeframe (backward compatible)
df = loader.get_data("NQ")

# Multi-timeframe
data = loader.get_multi_timeframe_data("NQ", ["1m", "5m", "15m", "60m"])
# Returns: {"1m": df_755k, "5m": df_151k, "15m": df_51k, "60m": df_13k}
```

---

## Infrastructure

| Component | Location | Port |
|-----------|----------|------|
| Engine | VPS: `~/live/ralph-trades-v3/engine/` | N/A |
| API | VPS: `~/live/ralph-trades-v3/api/` | 4000 |
| Dashboard | VPS: `~/live/ralph-trades-v3/dashboard/` | 3000 |
| PostgreSQL | VPS: localhost | 5432 |
| Data | VPS: `engine/data/nt_exports/` | N/A |

**SSH Access:**
- `ssh ralph-live` — Linux VPS (money path): ralph-api / ralph-dashboard / ralph-live / IBKR / webhook / Postgres
- `ssh ralph-discovery` — Linux VPS (research): ralph-engine discovery coordinator + 16 workers
- `ssh nt-windows` — Windows NinjaTrader 8 host (Tailscale: `ninjatrader-jdr` 100.70.48.95). PowerShell 5.1 shell. Used for NT addon/runtime inspection, scheduled-task management, Syncthing config queries. See CLAUDE.md "Windows NinjaTrader Host" section and GOTCHAS.md #89 for paths and gotchas.

**NinjaTrader restart/login:** the desktop password is stored in the Mac
Keychain item `ralph-ninjatrader-login` for account `jdrolls2`; never put it in
the repo `.env`. Use `scripts/nt-login-keychain.sh status|copy|clear`. After
login, connect Tradeify first and the other firms afterward, then verify live
tick lag. Full procedure: `docs/RUNBOOK.md` § "NinjaTrader Restart, Login, and
Market-Data Priority."

**DB Connection:** `postgresql://ralph:ralph@localhost:5432/ralph`  
**Dashboard:** http://38.247.148.8:3000  
**API:** http://38.247.148.8:4000

---

## Apex Trader Funding Rules (V4.0 — March 2026)

| Mode | Goal | Rules |
|------|------|-------|
| **Eval** | Hit profit target ($3K on 50K) | No min days, no consistency, 30-day expiration, TDD or EOD drawdown |
| **PA** | Sustained profitability | Contract scaling (start half), safety net floor, 50% consistency, 5 qualifying days/payout |

**Note:** The old 3-phase system (Sprint / PA Builder / Income) is replaced by the 2-mode system above. See `docs/RALPH_5.0_PRD.md` for full rule details.

---

## Common Tasks

### Closing a Post-Market (PMC) issue — apply exactly one `fix:*` label (issue #983)

When you CLOSE a PMC-chain issue (one carrying `execution-fidelity` or `audit-degraded`) with a fix, tag it with **exactly one** `fix:*` label at merge time so the weekly loop-efficacy metric can tell whether the loop improved the live system or just the measuring stick:

- `fix:live-execution` — the fix changed live trading behavior (executor, risk, copier, order path).
- `fix:audit-classifier` — the fix changed detection/classification/reconstruction in the audit layer.
- `fix:infra` — the fix changed delivery/scheduling/plumbing (bridges, launchd, cron, ssh).

Exactly one label per closed-by-fix issue. A mixed fix takes the **most-downstream** label (live > classifier > infra) with a comment noting the secondary. Closed-as-duplicate / no-action closes get none. This is a convention (not hook-enforced) — mislabeled weeks self-correct at the next weekly review. The RalphUpgrade weekly audit consumes these labels; closing guidance also lives in the PostMarketCheck `Audit.md` §4e.

### Check Engine Status
```bash
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && cat engine/state/status.json | jq"
```

### View Recent Winners
```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT name, strategy_type_id, apex_potential_score FROM winners ORDER BY created_at DESC LIMIT 5;\""
```

### Deploy Changes
```bash
# Deploy = git-only (issue #743): merge to main first, then pull + restart on the target box.
# Syncthing is NOT in the ralph code path; never rsync the working tree to prod.
# Money-path services live on ralph-live; the discovery engine lives on ralph-discovery.
ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"   # restart money-path services (engine restart in it now targets ralph-discovery)
```
See the `deploy` skill and `docs/GIT_WORKFLOW.md` for the full procedure + verification.

### Test Multi-Timeframe Locally
```bash
cd engine && .venv/bin/python3 -c "
from src.data.loader import DataLoader
loader = DataLoader()
data = loader.get_multi_timeframe_data('NQ', ['1m', '5m', '15m'])
for tf, df in data.items():
    print(f'{tf}: {len(df)} bars')
"
```

---

## Documentation Map

```
docs/
├── INDEX.md              # Start here for navigation
├── QUICKSTART.md         # Local dev setup
├── EXTENDING.md          # Adding strategies (includes multi-TF)
├── PROJECT_OVERVIEW.md   # Full architecture
├── APEX_INTEGRATION.md   # Phase simulation details
├── DATABASE_REFERENCE.md # Schema & migrations
├── INFRASTRUCTURE.md     # VPS setup
├── RUNBOOK.md            # Operations guide
├── API_REFERENCE.md      # Full API docs
├── KNOWN_ISSUES.md       # Current bugs
├── V4_ROADMAP.md         # Future plans
└── archive/              # Historical docs
```

---

**End of AGENTS.md** - For detailed docs, see [`docs/INDEX.md`](./docs/INDEX.md)
