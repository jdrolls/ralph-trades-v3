#!/bin/bash
# ═══════════════════════════════════════════════════════════════════════════
# Ralph V3 - Apex Integration Deployment Script
# ═══════════════════════════════════════════════════════════════════════════
# Version: 1.0.0
# Date: 2026-01-22
# ═══════════════════════════════════════════════════════════════════════════

set -e  # Exit on error

echo "═══════════════════════════════════════════════════════════════════════════"
echo "Ralph V3 - Apex Integration Deployment"
echo "═══════════════════════════════════════════════════════════════════════════"
echo ""

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# Database credentials
DB_HOST="localhost"
DB_USER="ralph"
DB_NAME="ralph"
DB_PASSWORD="${POSTGRES_PASSWORD:-ralph}"

# Step 1: Verify we're in the right directory
echo -e "${YELLOW}Step 1: Verifying directory...${NC}"
if [ ! -f "scripts/migrate_apex_columns.sql" ]; then
    echo -e "${RED}ERROR: migrate_apex_columns.sql not found!${NC}"
    echo "Please run this script from the ralph-trades-v3 directory"
    exit 1
fi
echo -e "${GREEN}✓ Directory verified${NC}"
echo ""

# Step 2: Check database connection
echo -e "${YELLOW}Step 2: Testing database connection...${NC}"
if ! PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -c "SELECT 1;" > /dev/null 2>&1; then
    echo -e "${RED}ERROR: Cannot connect to database!${NC}"
    echo "Check that PostgreSQL is running and credentials are correct"
    exit 1
fi
echo -e "${GREEN}✓ Database connection successful${NC}"
echo ""

# Step 3: Backup current database
echo -e "${YELLOW}Step 3: Creating database backup...${NC}"
BACKUP_FILE="backups/ralph_pre_apex_$(date +%Y%m%d_%H%M%S).sql"
mkdir -p backups
PGPASSWORD="$DB_PASSWORD" pg_dump -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" > "$BACKUP_FILE"
echo -e "${GREEN}✓ Backup created: $BACKUP_FILE${NC}"
echo ""

# Step 4: Run migration
echo -e "${YELLOW}Step 4: Running database migration...${NC}"
if PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -f scripts/migrate_apex_columns.sql > /tmp/migration_output.log 2>&1; then
    echo -e "${GREEN}✓ Migration completed successfully${NC}"
else
    echo -e "${RED}ERROR: Migration failed!${NC}"
    echo "Check /tmp/migration_output.log for details"
    cat /tmp/migration_output.log
    exit 1
fi
echo ""

# Step 5: Verify migration
echo -e "${YELLOW}Step 5: Verifying migration...${NC}"
APEX_COLUMNS=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -c "
SELECT COUNT(*) 
FROM information_schema.columns 
WHERE table_name = 'runs' AND column_name LIKE 'apex%';
")

if [ "$APEX_COLUMNS" -ge 11 ]; then
    echo -e "${GREEN}✓ Found $APEX_COLUMNS Apex columns in runs table (minimum 11 required)${NC}"
else
    echo -e "${RED}ERROR: Expected at least 11 Apex columns, found $APEX_COLUMNS${NC}"
    exit 1
fi

WINNER_APEX_COLUMNS=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -c "
SELECT COUNT(*) 
FROM information_schema.columns 
WHERE table_name = 'winners' AND column_name LIKE 'apex%';
")

if [ "$WINNER_APEX_COLUMNS" -eq 4 ]; then
    echo -e "${GREEN}✓ All 4 Apex columns added to winners table${NC}"
else
    echo -e "${RED}ERROR: Expected 4 Apex columns in winners, found $WINNER_APEX_COLUMNS${NC}"
    exit 1
fi
echo ""

# Step 6: Stop running services
echo -e "${YELLOW}Step 6: Stopping Ralph services...${NC}"
pkill -f "python3 -m src.main" || true
pkill -f "bun run src/index" || true
pkill -f "next dev" || true
sleep 2
echo -e "${GREEN}✓ Services stopped${NC}"
echo ""

# Step 7: Restart services
echo -e "${YELLOW}Step 7: Restarting Ralph services...${NC}"
bash scripts/restart_all.sh
sleep 5
echo -e "${GREEN}✓ Services restarted${NC}"
echo ""

# Step 8: Verify engine is running
echo -e "${YELLOW}Step 8: Verifying engine is running...${NC}"
if pgrep -f "python.*src.main" > /dev/null; then
    echo -e "${GREEN}✓ Engine is running${NC}"
else
    echo -e "${RED}WARNING: Engine may not be running${NC}"
    echo "Check logs: tail -f ~/live/ralph-trades-v3/engine/engine.log"
fi
echo ""

# Step 9: Monitor for Apex metrics
echo -e "${YELLOW}Step 9: Waiting for first Apex evaluation...${NC}"
echo "Monitoring logs for 30 seconds..."

timeout 30 tail -f /tmp/ralph-engine.log 2>/dev/null | grep -m 1 "apex_evaluated" || true

echo ""
echo -e "${YELLOW}Step 10: Checking database for Apex data...${NC}"
sleep 5

RUNS_WITH_APEX=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -c "
SELECT COUNT(*) 
FROM runs 
WHERE apex_best_pr IS NOT NULL 
AND run_timestamp > NOW() - INTERVAL '5 minutes';
")

if [ "$RUNS_WITH_APEX" -gt 0 ]; then
    echo -e "${GREEN}✓ Found $RUNS_WITH_APEX runs with Apex metrics${NC}"
    
    # Show sample
    echo ""
    echo "Sample Apex metrics:"
    PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -c "
    SELECT 
        strategy_type_id,
        instrument_id,
        apex_best_phase,
        ROUND(apex_best_pr::numeric, 3) as best_pr,
        run_timestamp
    FROM runs 
    WHERE apex_best_pr IS NOT NULL 
    ORDER BY run_timestamp DESC 
    LIMIT 5;
    "
else
    echo -e "${YELLOW}⚠ No Apex metrics yet (this is normal if just started)${NC}"
    echo "Monitor logs: tail -f ~/live/ralph-trades-v3/engine/engine.log | grep apex"
fi

echo ""
echo "═══════════════════════════════════════════════════════════════════════════"
echo -e "${GREEN}Apex Integration Deployment Complete!${NC}"
echo "═══════════════════════════════════════════════════════════════════════════"
echo ""
echo "Next steps:"
echo "  1. Monitor logs: tail -f ~/live/ralph-trades-v3/engine/engine.log | grep -E '(apex|WINNER)'"
echo "  2. Check dashboard: http://$(hostname -I | awk '{print $1}'):3000"
echo "  3. Query Apex leaderboard: SELECT * FROM apex_leaderboard LIMIT 10;"
echo ""
echo "Documentation: docs/APEX_INTEGRATION.md"
echo ""
