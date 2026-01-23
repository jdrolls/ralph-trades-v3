#!/bin/bash
# cleanup_mock_data.sh
# Removes all mock data from database and filesystem.

echo "🧹 Starting Cleanup Protocol..."

# 1. Stop Engine
echo "🛑 Stopping engine..."
pkill -f "python3 -m src.main"
sleep 2

# 2. Database Cleanup
echo "🗑️  Truncating database tables..."
# Using the correct password 'ralph' based on recent updates
export PGPASSWORD='ralph'

psql -h localhost -U ralph -d ralph <<EOF
TRUNCATE TABLE runs CASCADE;
TRUNCATE TABLE winners CASCADE;
TRUNCATE TABLE bandit_weights CASCADE;
TRUNCATE TABLE optimizer_state CASCADE;
TRUNCATE TABLE heatmap_data CASCADE;
TRUNCATE TABLE regime_history CASCADE;
EOF

if [ $? -eq 0 ]; then
    echo "✅ Database cleared."
else
    echo "❌ Database cleanup failed. Check password/connection."
    exit 1
fi

# 3. Filesystem Cleanup
echo "📂 Removing trade CSVs..."
rm -f engine/data/trades/*.csv
echo "✅ Trade files removed."

# 4. Reset Status
echo "🔄 Resetting engine status..."
echo '{"running": true, "current_task": "Fresh Start", "last_update": ""}' > engine/state/status.json

echo "✨ Cleanup Complete. Ready for Phase 4."
