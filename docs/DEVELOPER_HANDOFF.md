# Ralph Trades V3 - Developer Handoff Guide

**Date:** 2026-01-22  
**Version:** 3.1.0 (Apex Edition)  
**Status:** Ready for Next Developer

---

## Current State

Ralph V3 is a **production-ready** self-learning strategy discovery engine with Apex Trader Funding integration. The system is fully functional and deployed on VPS.

### What's Complete ✅

1. **Core ML Engine**
   - Thompson Sampling for strategy selection
   - Bayesian Optimization for parameter search
   - Regime detection (4 market states)
   - Deflated Sharpe Ratio validation
   - Apex Phase Simulator (Phase 1, 2, 3)
   - Runs continuously at 3.5-4.0 backtests/second

2. **Database Schema**
   - 12 tables with full ORM models
   - 15 Apex-specific columns
   - 4 views for heatmaps and leaderboards
   - All migrations applied

3. **REST API**
   - 15 endpoints (Hono + Bun)
   - Stats, runs, winners, heatmap, regimes
   - Apex leaderboard endpoints

4. **Dashboard**
   - Next.js 14 with TailwindCSS
   - Real-time stats and visualizations
   - Run history, winners, heatmap, regimes pages

5. **Deployment**
   - VPS: dora (69.30.247.103)
   - All services running
   - Syncthing auto-sync from local

### What's NOT Complete ❌

1. **Real Backtest Engine**
   - Currently using mock data
   - Need to integrate actual backtest execution
   - DataBento integration pending

2. **Dashboard Apex Metrics**
   - Dashboard shows old Sharpe-based metrics
   - Need to redesign for Apex pass rates
   - `/apex` page not yet created

3. **Notifications**
   - No Telegram bot
   - No Google Sheets integration
   - No email alerts

4. **NinjaScript Generation**
   - Winners not auto-converted to NinjaScript
   - Manual deployment to Apex accounts

---

## Where We Are Right Now

### Last Completed Task
**Apex Integration** - Integrated Apex Trader Funding evaluation into the discovery loop. Every strategy is now tested against Phase 1, 2, and 3 requirements.

**Files Changed:**
- Created: `engine/src/core/apex.py` (450 lines)
- Modified: `engine/src/main.py` (integrated Apex evaluation)
- Modified: `engine/src/database/models.py` (added Apex columns)
- Created: `scripts/migrate_apex_columns.sql` (database migration)
- Created: `scripts/deploy_apex_integration.sh` (deployment automation)

**Status:** Code complete, ready for deployment to VPS

### Current System State

**Local:**
- All code in `~/live/ralph-trades-v3/`
- Git repo initialized (not yet pushed)
- Ready to commit and push

**VPS (dora):**
- Running V3.0.0 (pre-Apex)
- Database has 876 runs, 150 winners
- Services running continuously
- Needs Apex migration

---

## Next Steps (Immediate)

### Step 1: Commit and Push Code ⏳
**Priority:** HIGH  
**Estimated Time:** 5 minutes

```bash
cd ~/live/ralph-trades-v3

# Create GitHub repo (if not exists)
gh repo create ralph-trades-v3 --private --source=. --remote=origin

# Add all files
git add .

# Commit
git commit -m "feat: Apex Trader Funding integration complete

- Added ApexPhaseSimulator for Phase 1/2/3 evaluation
- Updated database schema with 15 Apex columns
- Modified main loop to evaluate every strategy against Apex criteria
- Changed passing criteria from Sharpe > 1.5 to Apex PR > 50%
- Created comprehensive documentation and deployment scripts

Version: 3.1.0 (Apex Edition)"

# Push
git push -u origin main
```

### Step 2: Deploy Apex Integration to VPS ⏳
**Priority:** HIGH  
**Estimated Time:** 10 minutes

```bash
# SSH to VPS
ssh dora

# Navigate to project
cd ~/live/ralph-trades-v3

# Pull latest code (if using git on VPS)
git pull

# OR sync via Syncthing (already configured)
# Wait for sync to complete

# Run deployment script
bash scripts/deploy_apex_integration.sh

# This script will:
# 1. Backup database
# 2. Run migration (add Apex columns)
# 3. Restart all services
# 4. Verify Apex metrics are being saved
```

**Verification:**
```bash
# Check logs for Apex evaluations
tail -f /tmp/ralph-engine.log | grep apex

# Check database for Apex data
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT COUNT(*) FROM runs WHERE apex_best_pr IS NOT NULL;
"
```

### Step 3: Update Tech Stack Documentation ⏳
**Priority:** MEDIUM  
**Estimated Time:** 5 minutes

Update `~/.config/dora/skills/core/USER/TECHSTACKPREFERENCES.md` with Ralph V3 specifications.

---

## Next Steps (V4 Roadmap)

### Phase 1: Dashboard Redesign (Week 1)
**Goal:** Show Apex metrics instead of Sharpe metrics

**Tasks:**
1. Update main dashboard (`dashboard/src/app/page.tsx`)
   - Replace "Pass Rate" with "Apex Phase 1 Pass Rate"
   - Add "Apex Phase 2 Pass Rate" and "Apex Phase 3 Pass Rate"
   - Show contract size recommendations

2. Update winners page (`dashboard/src/app/winners/page.tsx`)
   - Show `apex_phase`, `apex_pass_rate`, `apex_contracts`
   - Sort by `apex_pass_rate DESC`
   - Add filters for phase (1, 2, or 3)

3. Update heatmap page (`dashboard/src/app/heatmap/page.tsx`)
   - Create 3 separate heatmaps (one per phase)
   - Use `apex_heatmap_phase1/2/3` views
   - Color by pass rate instead of win rate

4. Create new `/apex` page (`dashboard/src/app/apex/page.tsx`)
   - Phase 1 leaderboard (sorted by PR90)
   - Phase 2 leaderboard (sorted by PR90)
   - Phase 3 leaderboard (sorted by PR365)
   - Contract size recommendations

**Files to Modify:**
- `dashboard/src/app/page.tsx`
- `dashboard/src/app/winners/page.tsx`
- `dashboard/src/app/heatmap/page.tsx`
- `dashboard/src/app/apex/page.tsx` (NEW)

**API Endpoints Needed:**
- `GET /api/apex/phase1` - Phase 1 leaderboard
- `GET /api/apex/phase2` - Phase 2 leaderboard
- `GET /api/apex/phase3` - Phase 3 leaderboard

**Reference:**
- See `docs/APEX_INTEGRATION.md` for dashboard mockups
- See `scripts/migrate_apex_columns.sql` for view definitions

### Phase 2: Notifications (Week 2)
**Goal:** Alert when Apex-passable strategies are found

**Tasks:**
1. Create Telegram bot
   - Bot token from BotFather
   - Send message when winner found
   - Include: strategy, instrument, phase, pass rate, contracts

2. Google Sheets integration
   - Auto-populate leaderboard
   - One row per winner
   - Columns: timestamp, strategy, instrument, phase, PR, contracts, Sharpe, DSR

3. Email notifications (optional)
   - Send daily summary
   - Include top 10 winners

**Files to Create:**
- `engine/src/notifications/telegram.py`
- `engine/src/notifications/sheets.py`
- `engine/src/notifications/email.py`

**Configuration:**
- Add `TELEGRAM_BOT_TOKEN` to `.env`
- Add `TELEGRAM_CHAT_ID` to `.env`
- Add `GOOGLE_SHEETS_ID` to `.env`
- Add `GOOGLE_CREDENTIALS_PATH` to `.env`

**Reference:**
- See `~/.config/dora/skills/prop-firm-success/` for existing Telegram/Sheets code

### Phase 3: Deployment Automation (Week 3)
**Goal:** One-click deploy winners to Apex accounts

**Tasks:**
1. NinjaScript auto-generation
   - Read winner parameters from database
   - Generate NinjaScript code
   - Save to `winners.ninja_script` column

2. Apex account integration
   - API to deploy strategy to Apex account
   - Monitor strategy performance
   - Auto-disable if performance degrades

3. Strategy monitoring dashboard
   - Show live P&L for deployed strategies
   - Alert if strategy fails Apex rules
   - Auto-stop if drawdown exceeded

**Files to Create:**
- `engine/src/codegen/ninjascript.py`
- `engine/src/deployment/apex_api.py`
- `dashboard/src/app/deployed/page.tsx`

**Reference:**
- See `~/.config/dora/skills/prop-firm-success/src/tools/NinjaScriptGenerator.py`

### Phase 4: Real Backtest Integration (Week 4)
**Goal:** Replace mock data with real backtest engine

**Tasks:**
1. Integrate DataBento
   - Historical data fetching
   - Real-time data streaming
   - Cache locally for performance

2. Real backtest engine
   - Replace `run_backtest()` mock implementation
   - Execute strategies on historical data
   - Return trade-level results

3. Walk-forward optimization
   - Train on in-sample data
   - Test on out-of-sample data
   - Prevent overfitting

**Files to Modify:**
- `engine/src/main.py` (replace `run_backtest()`)
- `engine/src/backtest/` (NEW directory)
- `engine/src/data/` (NEW directory for DataBento)

**Reference:**
- See `~/.config/dora/skills/quant-analysis/` for DataBento integration examples

---

## File Locations Reference

### Documentation
- **Project Overview:** `docs/PROJECT_OVERVIEW.md`
- **Apex Integration:** `docs/APEX_INTEGRATION.md`
- **Deployment Status:** `docs/DEPLOYMENT_STATUS.md`
- **Quick Reference:** `QUICK_REFERENCE.md`
- **Changelog:** `CHANGELOG.md`
- **This File:** `docs/DEVELOPER_HANDOFF.md`

### Code
- **Main Loop:** `engine/src/main.py`
- **Apex Simulator:** `engine/src/core/apex.py`
- **Database Models:** `engine/src/database/models.py`
- **API Routes:** `api/src/index.ts`
- **Dashboard:** `dashboard/src/app/`

### Scripts
- **Database Migration:** `scripts/migrate_apex_columns.sql`
- **Deployment:** `scripts/deploy_apex_integration.sh`
- **Restart Services:** `scripts/restart_all.sh`

### Configuration
- **Engine Settings:** `engine/src/config.py`
- **Environment Variables:** `.env` (not in git)

---

## Development Workflow

### Local Development

1. **Make changes locally:**
   ```bash
   cd ~/live/ralph-trades-v3
   # Edit files
   ```

2. **Test locally:**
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

3. **Commit changes:**
   ```bash
   git add .
   git commit -m "feat: description of changes"
   git push
   ```

4. **Deploy to VPS:**
   ```bash
   # Option 1: Syncthing auto-syncs
   # Wait for sync to complete
   
   # Option 2: Manual sync
   rsync -avz ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
   
   # Restart services
   ssh dora "cd ~/live/ralph-trades-v3 && bash scripts/restart_all.sh"
   ```

### Database Changes

1. **Create migration script:**
   ```bash
   # Create new file: scripts/migrate_YYYYMMDD_description.sql
   ```

2. **Test locally:**
   ```bash
   psql -h localhost -U ralph -d ralph -f scripts/migrate_YYYYMMDD_description.sql
   ```

3. **Deploy to VPS:**
   ```bash
   ssh dora
   cd ~/live/ralph-trades-v3
   PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -f scripts/migrate_YYYYMMDD_description.sql
   ```

4. **Update ORM models:**
   ```bash
   # Edit engine/src/database/models.py
   # Add new columns to relevant models
   ```

### Adding New Strategy Types

1. **Define strategy:**
   ```python
   # Create entry in strategy_types table
   INSERT INTO strategy_types (id, name, description, parameter_schema) VALUES (
       'new_strategy',
       'New Strategy',
       'Description',
       '{"param1": {"type": "int", "min": 1, "max": 100}, ...}'::jsonb
   );
   ```

2. **Implement backtest logic:**
   ```python
   # In run_backtest(), add logic for new strategy type
   if strategy_type["id"] == "new_strategy":
       # Execute strategy logic
       pass
   ```

3. **Test:**
   ```bash
   # Run engine and verify new strategy is tested
   tail -f /tmp/ralph-engine.log | grep new_strategy
   ```

### Adding New Instruments

1. **Add to database:**
   ```bash
   cd ~/live/ralph-trades-v3
   python3 scripts/seed_instruments.py
   # OR manually:
   # INSERT INTO instruments (id, symbol, ...) VALUES (...);
   ```

2. **Update Apex simulator:**
   ```python
   # Edit engine/src/core/apex.py
   # Add instrument to INSTRUMENT_CONFIG dict
   ```

3. **Verify:**
   ```sql
   SELECT * FROM instruments WHERE id = 'new_instrument';
   ```

---

## Common Tasks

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
SELECT 
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE apex_best_pr > 0.50) as apex_passable,
    COUNT(DISTINCT id) FILTER (WHERE passed_filter) as winners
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

### Export Winner to CSV
```bash
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
COPY (
    SELECT * FROM winners WHERE apex_pass_rate > 0.60
) TO '/tmp/winners.csv' WITH CSV HEADER;
"
```

---

## Troubleshooting

### Engine Not Running
```bash
# Check logs
tail -50 /tmp/ralph-engine.log

# Check for errors
grep -i error /tmp/ralph-engine.log

# Restart
cd ~/live/ralph-trades-v3/engine
POSTGRES_PASSWORD='ralph_v3_secret' nohup python3 -m src.main > /tmp/ralph-engine.log 2>&1 &
```

### No Apex Metrics
```bash
# Check if migration ran
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT column_name FROM information_schema.columns 
WHERE table_name = 'runs' AND column_name LIKE 'apex%';
"

# Should return 11 rows
# If not, run migration:
cd ~/live/ralph-trades-v3
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -f scripts/migrate_apex_columns.sql
```

### Dashboard Not Loading
```bash
# Check API is running
curl http://localhost:4000/api/stats

# Check dashboard is running
curl http://localhost:3000

# Restart dashboard
cd ~/live/ralph-trades-v3/dashboard
pkill -f "next dev"
NEXT_PUBLIC_API_URL='http://69.30.247.103:4000' nohup npm run dev > /tmp/ralph-dashboard.log 2>&1 &
```

---

## Important Notes

### Security
- **DO NOT** commit `.env` files
- **DO NOT** commit database credentials
- **DO NOT** commit API keys
- All secrets in `.gitignore`

### Database
- Backup before migrations: `pg_dump > backup.sql`
- Test migrations locally first
- Migrations are idempotent (safe to re-run)

### Performance
- Engine uses ~40-60% CPU (1 core)
- Database grows ~100MB/day
- Monitor disk space: `df -h`

### Git Workflow
- Commit after every significant change
- Use conventional commits: `feat:`, `fix:`, `docs:`, `refactor:`
- Push to GitHub after each commit

---

## Contact Information

**VPS Access:**
- Host: dora (69.30.247.103)
- User: jdrolls
- Password: Acidfree1!

**Database:**
- Host: localhost:5432
- Database: ralph
- User: ralph
- Password: ralph_v3_secret

**URLs:**
- Dashboard: http://69.30.247.103:3000
- API: http://69.30.247.103:4000

**GitHub:**
- Repo: (to be created)
- Owner: jdrolls

---

## Questions?

If you're stuck, check these resources in order:

1. **Quick Reference:** `QUICK_REFERENCE.md`
2. **Project Overview:** `docs/PROJECT_OVERVIEW.md`
3. **Apex Integration:** `docs/APEX_INTEGRATION.md`
4. **Logs:** `/tmp/ralph-engine.log`
5. **Database:** Query `runs` and `winners` tables

---

**Version:** 3.1.0 (Apex Edition)  
**Last Updated:** 2026-01-22  
**Status:** Ready for Next Developer  
**Next Action:** Commit code, deploy Apex integration, start V4 dashboard redesign
