# AI Agent Starting Prompt

**Use this prompt when handing off Ralph Trades V3 to a new AI agent:**

---

I'm taking over development of **Ralph Trades V3**, a self-learning strategy discovery engine with Apex Trader Funding integration.

## Current State

- **Version:** 3.3.0 (Apex Edition with Real Data)
- **Status:** Production - Engine running on VPS
- **VPS:** dora (69.30.247.103) - Ralph V3 with Apex integration
- **SSH:** `ssh dora` (configured in ~/.ssh/config)

## Quick Health Check (Run First!)
```bash
ssh dora "cd ~/live/ralph-trades-v3 && pgrep -f 'python.*src.main' && echo 'Engine: OK' || echo 'Engine: DOWN'"
```

## What I've Read

I've reviewed the following documentation:
1. `docs/PROJECT_OVERVIEW.md` - Complete architecture and concepts
2. `docs/DEVELOPER_HANDOFF.md` - Current state and next steps
3. `docs/AI_AGENT_ONBOARDING.md` - AI agent briefing
4. `QUICK_REFERENCE.md` - Commands and queries

## What I Understand

Ralph V3 is a machine learning-powered strategy discovery engine that:
- Uses Thompson Sampling for strategy selection
- Uses Bayesian Optimization for parameter search
- Evaluates strategies against Apex Trader Funding Phase 1, 2, 3 requirements
- Runs continuously at 3.5-4.0 backtests/second
- Stores all results in PostgreSQL with 15 Apex-specific columns

**Key Innovation:** Every strategy is tested against real Apex evaluation rules, ensuring winners are immediately deployable to funded accounts.

## My Immediate Tasks

### Task 1: Deploy Apex Integration to VPS ⏳
**Priority:** HIGH  
**Time:** 10 minutes  
**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Step 2"

```bash
ssh dora
cd ~/live/ralph-trades-v3
git pull  # Get latest code
bash scripts/deploy_apex_integration.sh
```

**This will:**
1. Backup database
2. Run migration (add 15 Apex columns)
3. Restart all services
4. Verify Apex metrics are being saved

**Verification:**
```bash
# Check logs for Apex evaluations
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log | grep apex"

# Check database for Apex data
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \"SELECT COUNT(*) FROM runs WHERE apex_best_pr IS NOT NULL;\""
```

### Task 2: Begin V4 Dashboard Redesign 📊
**Priority:** MEDIUM  
**Time:** 1 week  
**Reference:** `docs/DEVELOPER_HANDOFF.md` → "Phase 1: Dashboard Redesign"

**Goal:** Show Apex metrics instead of Sharpe metrics

**Subtasks:**
1. Update main dashboard (`dashboard/src/app/page.tsx`)
   - Replace "Pass Rate" with "Apex Phase 1/2/3 Pass Rates"
   - Show contract size recommendations

2. Update winners page (`dashboard/src/app/winners/page.tsx`)
   - Show `apex_phase`, `apex_pass_rate`, `apex_contracts`
   - Add filters for phase (1, 2, or 3)

3. Update heatmap page (`dashboard/src/app/heatmap/page.tsx`)
   - Create 3 separate heatmaps (one per phase)
   - Use `apex_heatmap_phase1/2/3` views

4. Create new `/apex` page (`dashboard/src/app/apex/page.tsx`)
   - Phase 1/2/3 leaderboards
   - Contract size recommendations

## Questions I Have

1. Should I deploy Apex integration immediately, or wait for your approval?
2. For the dashboard redesign, should I keep the old Sharpe-based views or completely replace them?
3. Are there any specific Apex metrics you want prioritized in the dashboard?

## How I'll Proceed

1. **First:** Deploy Apex integration to VPS and verify it's working
2. **Then:** Start dashboard redesign, beginning with main dashboard page
3. **Throughout:** Commit and push after every significant change
4. **Finally:** Test thoroughly before marking tasks complete

## Resources I'll Reference

- **Documentation:** `docs/` folder (especially PROJECT_OVERVIEW.md and DEVELOPER_HANDOFF.md)
- **Code:** `engine/src/core/apex.py` for Apex simulator logic
- **Database:** `scripts/migrate_apex_columns.sql` for schema
- **Queries:** `QUICK_REFERENCE.md` for common SQL queries

---

**Ready to start. Please confirm I should proceed with Task 1 (Deploy Apex Integration).**
