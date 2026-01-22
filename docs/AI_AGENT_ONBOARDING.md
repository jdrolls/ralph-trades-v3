# AI Agent Onboarding - Ralph Trades V3

**Purpose:** This document provides a complete briefing for an AI agent (like Claude, GPT-4, etc.) to understand the Ralph Trades V3 project and continue development from the current state.

---

## Project Context

You are working on **Ralph Trades V3**, a self-learning strategy discovery engine for futures trading that uses machine learning to find profitable strategies and validates them against Apex Trader Funding evaluation criteria.

### Current Version
**3.1.0 (Apex Edition)** - Apex integration complete, ready for deployment

### Your Role
You are taking over development from the previous developer. Your immediate tasks are:
1. Deploy Apex integration to VPS
2. Begin V4 dashboard redesign
3. Continue with V4 roadmap

---

## Quick Start (First 5 Minutes)

### 1. Read These Files (In Order)
```bash
# Essential reading (15 minutes total)
1. ~/live/ralph-trades-v3/QUICK_REFERENCE.md          # 3 min - Commands and queries
2. ~/live/ralph-trades-v3/docs/PROJECT_OVERVIEW.md    # 7 min - Architecture and concepts
3. ~/live/ralph-trades-v3/docs/DEVELOPER_HANDOFF.md   # 5 min - Current state and next steps
```

### 2. Understand Current State
- **Code:** All in `~/live/ralph-trades-v3/`
- **Status:** Apex integration complete, not yet deployed
- **VPS:** Running V3.0.0 (pre-Apex), needs migration
- **Git:** Initialized locally, not yet pushed to GitHub

### 3. Immediate Next Steps
See `docs/DEVELOPER_HANDOFF.md` → "Next Steps (Immediate)" section

---

## System Architecture (30-Second Overview)

```
┌─────────────────────────────────────────────────────────┐
│  RALPH V3: ML-Powered Strategy Discovery Engine        │
├─────────────────────────────────────────────────────────┤
│                                                         │
│  ENGINE (Python)  →  API (Bun)  →  DASHBOARD (Next.js) │
│       ↓                                                 │
│  PostgreSQL (12 tables, 4 views)                       │
│                                                         │
│  KEY INNOVATION: Apex Phase Simulator                  │
│  • Tests strategies against Apex Phase 1/2/3 rules    │
│  • Pass rate > 50% required to win                    │
│  • Contract size optimized per strategy               │
│                                                         │
└─────────────────────────────────────────────────────────┘
```

**Performance:** 3.5-4.0 backtests/second, 5-10% win rate (Apex filter)

---

## Key Files You Need to Know

### Documentation (Start Here)
```
docs/PROJECT_OVERVIEW.md        # Complete architecture and concepts
docs/DEVELOPER_HANDOFF.md       # Current state and next steps
docs/APEX_INTEGRATION.md        # Apex integration details
QUICK_REFERENCE.md              # Commands and queries
CHANGELOG.md                    # Version history
```

### Core Code
```
engine/src/main.py              # Main discovery loop
engine/src/core/apex.py         # Apex Phase Simulator (NEW in V3.1)
engine/src/database/models.py   # ORM models with Apex columns
api/src/index.ts                # REST API (15 endpoints)
dashboard/src/app/              # Next.js pages
```

### Scripts
```
scripts/deploy_apex_integration.sh   # Deploy Apex to VPS
scripts/migrate_apex_columns.sql     # Database migration
scripts/restart_all.sh               # Restart all services
```

### Configuration
```
engine/src/config.py            # Engine settings
.env                            # Environment variables (not in git)
```

---

## What Just Happened (Last Session)

### Completed: Apex Trader Funding Integration

**Problem:** Ralph V3 was finding strategies with good Sharpe ratios, but no way to know if they'd pass Apex Trader Funding evaluations.

**Solution:** Integrated Apex Phase Simulator that tests every strategy against Phase 1, 2, and 3 requirements.

**Changes Made:**
1. Created `engine/src/core/apex.py` (450 lines)
   - Simulates Apex Phase 1, 2, 3 rules
   - Tests 10 contract sizes (0.1 to 5.0)
   - Calculates pass rates over 30, 90, 365-day lookbacks
   - Uses Numba JIT for performance

2. Updated `engine/src/main.py`
   - Integrated Apex evaluation into main loop
   - Changed passing criteria from "Sharpe > 1.5" to "Apex PR > 50%"
   - Backtest now returns trade-level data

3. Updated `engine/src/database/models.py`
   - Added 11 Apex columns to `runs` table
   - Added 4 Apex columns to `winners` table

4. Created `scripts/migrate_apex_columns.sql`
   - Database migration to add Apex columns
   - Created 4 new views for Apex leaderboards

5. Created comprehensive documentation
   - Deployment guide, quick reference, changelog

**Status:** Code complete, ready for deployment

---

## Your Immediate Tasks

### Task 1: Commit and Push to GitHub ⏳
**Priority:** HIGH  
**Time:** 5 minutes  
**File:** `docs/DEVELOPER_HANDOFF.md` → "Step 1"

```bash
cd ~/live/ralph-trades-v3

# Create GitHub repo
gh repo create ralph-trades-v3 --private --source=. --remote=origin

# Commit
git add .
git commit -m "feat: Apex Trader Funding integration complete"
git push -u origin main
```

### Task 2: Deploy Apex Integration to VPS ⏳
**Priority:** HIGH  
**Time:** 10 minutes  
**File:** `docs/DEVELOPER_HANDOFF.md` → "Step 2"

```bash
ssh dora
cd ~/live/ralph-trades-v3
bash scripts/deploy_apex_integration.sh
```

**This script will:**
1. Backup database
2. Run migration (add Apex columns)
3. Restart all services
4. Verify Apex metrics are being saved

**Verification:**
```bash
# Check logs
tail -f /tmp/ralph-engine.log | grep apex

# Check database
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT COUNT(*) FROM runs WHERE apex_best_pr IS NOT NULL;
"
```

### Task 3: Update Tech Stack Documentation ⏳
**Priority:** MEDIUM  
**Time:** 5 minutes  
**File:** `docs/DEVELOPER_HANDOFF.md` → "Step 3"

Update `~/.config/dora/skills/core/USER/TECHSTACKPREFERENCES.md` with Ralph V3 specifications.

---

## Your Next Tasks (V4 Roadmap)

### Phase 1: Dashboard Redesign (Week 1)
**Goal:** Show Apex metrics instead of Sharpe metrics

**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Phase 1: Dashboard Redesign"

**Tasks:**
1. Update main dashboard to show Apex pass rates
2. Update winners page to show Apex phase and contracts
3. Create 3 separate heatmaps (one per phase)
4. Create new `/apex` page with phase-specific leaderboards

**Files to Modify:**
- `dashboard/src/app/page.tsx`
- `dashboard/src/app/winners/page.tsx`
- `dashboard/src/app/heatmap/page.tsx`
- `dashboard/src/app/apex/page.tsx` (NEW)

### Phase 2: Notifications (Week 2)
**Goal:** Alert when Apex-passable strategies are found

**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Phase 2: Notifications"

**Tasks:**
1. Create Telegram bot for winner alerts
2. Google Sheets integration for leaderboard
3. Email notifications (optional)

### Phase 3: Deployment Automation (Week 3)
**Goal:** One-click deploy winners to Apex accounts

**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Phase 3: Deployment Automation"

**Tasks:**
1. NinjaScript auto-generation
2. Apex account integration
3. Strategy monitoring dashboard

### Phase 4: Real Backtest Integration (Week 4)
**Goal:** Replace mock data with real backtest engine

**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Phase 4: Real Backtest Integration"

**Tasks:**
1. Integrate DataBento for historical data
2. Real backtest engine implementation
3. Walk-forward optimization

---

## Key Concepts You Need to Understand

### 1. Apex Phase Simulator
**File:** `engine/src/core/apex.py`

Simulates Apex Trader Funding evaluation rules:
- **Phase 1:** $3,000 profit, 1 day min, no consistency rule
- **Phase 2:** $3,000 profit, 8 days min, 30% consistency rule
- **Phase 3:** $3,200 profit, 8 days min, 30% consistency rule

For each strategy, it:
1. Tests 10 contract sizes (0.1, 0.2, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0)
2. Calculates pass rates over 30, 90, 365-day lookbacks
3. Selects optimal contract size
4. Returns best phase and pass rate

### 2. Thompson Sampling
**File:** `engine/src/learning/bandit.py`

Decides which strategy type to test next. Balances exploration (trying new strategies) vs exploitation (testing promising strategies).

### 3. Bayesian Optimization
**File:** `engine/src/learning/optimizer.py`

Suggests optimal parameters for each strategy. Uses Gaussian Process to model parameter space.

### 4. Deflated Sharpe Ratio
**File:** `engine/src/learning/dsr.py`

Adjusts Sharpe ratio based on number of trials to prevent false positives from multiple testing.

### 5. Regime Detection
**File:** `engine/src/learning/regime.py`

Classifies market conditions into 4 regimes:
- LowVol_Ranging
- LowVol_Trending
- HighVol_Ranging
- HighVol_Trending

---

## Common Commands

### Check System Status
```bash
ssh dora
cd ~/live/ralph-trades-v3

# Check services
ps aux | grep -E '(python3 -m src.main|bun run|next dev)'

# Check logs
tail -f /tmp/ralph-engine.log

# Check database
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT COUNT(*) as total_runs,
       COUNT(*) FILTER (WHERE apex_best_pr > 0.50) as apex_passable
FROM runs;
"
```

### Restart Services
```bash
ssh dora
cd ~/live/ralph-trades-v3
bash scripts/restart_all.sh
```

### View Recent Winners
```sql
SELECT 
    strategy_type_id,
    instrument_id,
    apex_phase,
    ROUND(apex_pass_rate::numeric, 2) as pr,
    apex_contracts,
    created_at
FROM winners
WHERE apex_pass_rate > 0.60
ORDER BY created_at DESC
LIMIT 10;
```

---

## Development Workflow

### 1. Make Changes Locally
```bash
cd ~/live/ralph-trades-v3
# Edit files
```

### 2. Test Locally
```bash
# Engine
cd engine
source .venv/bin/activate
python3 -m src.main

# API
cd api
bun run src/index.ts

# Dashboard
cd dashboard
npm run dev
```

### 3. Commit and Push
```bash
git add .
git commit -m "feat: description"
git push
```

### 4. Deploy to VPS
```bash
# Syncthing auto-syncs, OR:
rsync -avz ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# Restart services
ssh dora "cd ~/live/ralph-trades-v3 && bash scripts/restart_all.sh"
```

---

## Troubleshooting

### Engine Not Running
```bash
tail -50 /tmp/ralph-engine.log
grep -i error /tmp/ralph-engine.log
```

### No Apex Metrics
```bash
# Check if migration ran
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT column_name FROM information_schema.columns 
WHERE table_name = 'runs' AND column_name LIKE 'apex%';
"
# Should return 11 rows
```

### Dashboard Not Loading
```bash
curl http://localhost:4000/api/stats
curl http://localhost:3000
```

---

## Important Reminders

1. **Always commit after changes** - Git workflow is critical
2. **Test locally first** - Don't deploy untested code
3. **Backup database before migrations** - `pg_dump > backup.sql`
4. **Check logs after deployment** - Verify no errors
5. **Monitor Apex metrics** - Ensure pass rates are reasonable

---

## Resources

### Documentation
- **Project Overview:** `docs/PROJECT_OVERVIEW.md`
- **Developer Handoff:** `docs/DEVELOPER_HANDOFF.md`
- **Apex Integration:** `docs/APEX_INTEGRATION.md`
- **Quick Reference:** `QUICK_REFERENCE.md`

### Code
- **Main Loop:** `engine/src/main.py`
- **Apex Simulator:** `engine/src/core/apex.py`
- **Database Models:** `engine/src/database/models.py`

### VPS Access
- **Host:** dora (69.30.247.103)
- **User:** jdrolls
- **Password:** Acidfree1!
- **Database:** ralph / ralph_v3_secret

---

## Your First Prompt

When you're ready to start, use this prompt:

```
I'm taking over development of Ralph Trades V3, a self-learning strategy 
discovery engine with Apex Trader Funding integration.

Current state:
- Version 3.1.0 (Apex Edition)
- Apex integration complete, not yet deployed
- Code in ~/live/ralph-trades-v3/
- VPS running V3.0.0 (pre-Apex)

I've read:
- docs/PROJECT_OVERVIEW.md
- docs/DEVELOPER_HANDOFF.md
- QUICK_REFERENCE.md

My immediate tasks:
1. Commit and push code to GitHub
2. Deploy Apex integration to VPS
3. Verify Apex metrics are being saved

Please help me with Task 1: Creating the GitHub repo and pushing the code.
```

---

**Version:** 3.1.0 (Apex Edition)  
**Last Updated:** 2026-01-22  
**Status:** Ready for AI Agent Onboarding  
**Next Action:** Read documentation, commit code, deploy Apex integration
