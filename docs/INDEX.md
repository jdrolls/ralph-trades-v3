# Ralph Trades V3.7 Documentation Index

**Version:** 3.7 "Multi-Timeframe"  
**Last Updated:** 2026-01-31

---

## Quick Start

| Document | Purpose |
|----------|---------|
| [../AGENTS.md](../AGENTS.md) | **AI Agent entry point - start here** |
| [../PLAN_v3-7.md](../PLAN_v3-7.md) | **Current version plan and status** |
| [QUICKSTART.md](QUICKSTART.md) | Local development setup |

---

## V3.7 Features (Multi-Timeframe)

| Feature | Description |
|---------|-------------|
| **On-the-fly Resampling** | 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime |
| **Zero Storage Overhead** | Single source of truth (1m bars), no duplicate data |
| **Strategy Timeframe Declaration** | Strategies declare `required_timeframes = ["1m", "15m"]` |
| **Backward Compatible** | All 9 existing strategies work unchanged |
| **New Strategy: trend_mtf** | EMA crossover with 15-minute trend confirmation |
| **10 Total Strategies** | orb, trend, trend_mtf, mr, donchian, va, keltner, bb_squeeze, stoch_pop, session_mom |

---

## Operations

| Document | Purpose |
|----------|---------|
| [RUNBOOK.md](RUNBOOK.md) | **Operations playbook - start/stop/monitor/troubleshoot** |
| [OPERATIONS.md](OPERATIONS.md) | **Process management, deployment, common issues** |
| [API_REFERENCE.md](API_REFERENCE.md) | **Full API endpoint documentation with params** |
| [DATABASE_REFERENCE.md](DATABASE_REFERENCE.md) | Schema reference and common queries |
| [WINNER_MODEL.md](WINNER_MODEL.md) | **Winner field definitions (status vs refinement_status!)** |
| [INFRASTRUCTURE.md](INFRASTRUCTURE.md) | VPS setup and deployment |
| [KNOWN_ISSUES.md](KNOWN_ISSUES.md) | Bug tracker and workarounds |

---

## Dashboard

| Document | Purpose |
|----------|---------|
| [STRATEGY_PAGE.md](STRATEGY_PAGE.md) | **Strategy detail page documentation** |

### V3.6 Features (Inherited)

| Feature | Description |
|---------|-------------|
| **Category Leaderboard** | Group strategies by (type, instrument, timeframe) with sortable columns |
| **Phase Toggle** | Combined/P1/P2/P3 segmented control affects displayed metrics |
| **Confidence Tiers** | Heat bars show variant count: emerging/validated/confident/converged |
| **Sortable Columns** | Click Score, Pass Rate, Avg Days, or Variants to sort |

---

## Core Documentation

| Document | Purpose |
|----------|---------|
| [PROJECT_OVERVIEW.md](PROJECT_OVERVIEW.md) | Architecture, components, data flow |
| [APEX_INTEGRATION.md](APEX_INTEGRATION.md) | Apex Trader Funding phase simulation |
| [EXTENDING.md](EXTENDING.md) | **Adding new strategies (includes multi-timeframe guide)** |
| [DEVELOPER_HANDOFF.md](DEVELOPER_HANDOFF.md) | Context for new developers |

---

## Roadmap

| Document | Purpose |
|----------|---------|
| [V4_ROADMAP.md](V4_ROADMAP.md) | Future enhancements and ideas |

---

## Archive

Historical documents organized by type:

### Plans (Completed Versions)
| Document | Version |
|----------|---------|
| [archive/plans/PLAN_v3-5.md](archive/plans/PLAN_v3-5.md) | V3.5 Full Spectrum |
| [archive/plans/PLAN_V3-4.md](archive/plans/PLAN_V3-4.md) | V3.4 Continuous Scoring |
| [archive/plans/PLAN_V3-4-1.md](archive/plans/PLAN_V3-4-1.md) | V3.4.1 Refinement Phase |
| [archive/plans/PLAN_v3-4-2.md](archive/plans/PLAN_v3-4-2.md) | V3.4.2 Dashboard Redesign |
| [archive/plans/PLAN_v3-4-3.md](archive/plans/PLAN_v3-4-3.md) | V3.4.3 Parallel Performance |
| [archive/plans/PLAN_PHASE4.md](archive/plans/PLAN_PHASE4.md) | Phase 4 Original |

### Reports (Session/Update Reports)
| Document | Description |
|----------|-------------|
| [archive/reports/CHANGELOG_V3-4-5.md](archive/reports/CHANGELOG_V3-4-5.md) | V3.4.5 Histogram |
| [archive/reports/CHANGELOG_V3-4-6.md](archive/reports/CHANGELOG_V3-4-6.md) | V3.4.6 Avg Days |
| [archive/reports/UPDATE_REPORT_V3.3.md](archive/reports/UPDATE_REPORT_V3.3.md) | V3.3 Update |
| [archive/reports/UPDATE_REPORT_V3.2.5.md](archive/reports/UPDATE_REPORT_V3.2.5.md) | V3.2.5 Update |

### Legacy (Superseded Documents)
| Document | Reason |
|----------|--------|
| [archive/legacy/AI_AGENT_ONBOARDING.md](archive/legacy/AI_AGENT_ONBOARDING.md) | Replaced by AGENTS.md |
| [archive/legacy/DEPLOYMENT_STATUS.md](archive/legacy/DEPLOYMENT_STATUS.md) | Merged into RUNBOOK.md |
| [archive/legacy/REFINEMENT.md](archive/legacy/REFINEMENT.md) | Integrated into V3.5 |
| [archive/legacy/ROBUSTNESS_UPGRADE.md](archive/legacy/ROBUSTNESS_UPGRADE.md) | Completed |

---

## Directory Structure

```
docs/
├── INDEX.md                 # This file
├── QUICKSTART.md            # Getting started
├── PROJECT_OVERVIEW.md      # Architecture
├── RUNBOOK.md               # Operations
├── OPERATIONS.md            # Process management
├── API_REFERENCE.md         # Full API documentation
├── DATABASE_REFERENCE.md    # Schema
├── WINNER_MODEL.md          # Winner field definitions
├── INFRASTRUCTURE.md        # VPS/Deployment
├── APEX_INTEGRATION.md      # Apex phases
├── EXTENDING.md             # Adding strategies (includes multi-TF)
├── DEVELOPER_HANDOFF.md     # Onboarding
├── KNOWN_ISSUES.md          # Bugs
├── V4_ROADMAP.md            # Future
└── archive/
    ├── plans/               # Completed version plans
    ├── reports/             # Session/changelog reports
    └── legacy/              # Superseded documents
```

---

## Quick Links

- **Dashboard:** http://69.30.247.103:3000
- **API:** http://69.30.247.103:4000
- **VPS:** `ssh dora`
- **GitHub:** https://github.com/apexedgeagency/ralph-trades-v3

---

## Document Standards

1. **Keep documents current** - Update when features change
2. **Use clear headings** - Enable quick scanning
3. **Include code examples** - Show, don't just tell
4. **Archive, don't delete** - Historical context is valuable
5. **One source of truth** - No duplicates between docs/ root and archive/
