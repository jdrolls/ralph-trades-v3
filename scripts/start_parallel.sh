#!/bin/bash
#
# Ralph Trades V3.4.3 - Parallel Worker Launcher
#
# Starts the parallel coordinator with N workers.
# Includes proper environment setup for the VPS.
#
# Usage:
#   ./start_parallel.sh          # Start with default 5 workers
#   ./start_parallel.sh 3        # Start with 3 workers
#   ./start_parallel.sh --single # Start single worker (debugging)
#

set -e

# Change to engine directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
cd "$ENGINE_DIR"

# Activate virtual environment
source .venv/bin/activate

# Set environment variables
export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-ralph}"

# Parse arguments
WORKERS="${1:-5}"
if [ "$1" = "--single" ] || [ "$1" = "-s" ]; then
    WORKERS="--single"
fi

echo "========================================"
echo "Ralph Trades V3.4.3 Parallel Coordinator"
echo "========================================"
echo "Workers: $WORKERS"
echo "Directory: $ENGINE_DIR"
echo "========================================"

# Start coordinator
exec python3 -m src.coordinator $WORKERS
