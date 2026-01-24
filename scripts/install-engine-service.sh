#!/bin/bash
# ═══════════════════════════════════════════════════════════════════════════
# Ralph Engine - Systemd Service Installation
# ═══════════════════════════════════════════════════════════════════════════
# Run this on the VPS to install the engine as a systemd service
# ═══════════════════════════════════════════════════════════════════════════

set -e

echo "Installing Ralph Engine systemd service..."

# Copy service file
sudo cp /home/administrator/live/ralph-trades-v3/scripts/ralph-engine.service /etc/systemd/system/

# Reload systemd
sudo systemctl daemon-reload

# Enable service (start on boot)
sudo systemctl enable ralph-engine

# Stop any existing nohup process
pkill -f "python.*src.main" 2>/dev/null || true
sleep 2

# Start service
sudo systemctl start ralph-engine

# Check status
sleep 3
sudo systemctl status ralph-engine --no-pager

echo ""
echo "═══════════════════════════════════════════════════════════════════════════"
echo "Service installed successfully!"
echo ""
echo "Useful commands:"
echo "  sudo systemctl status ralph-engine   # Check status"
echo "  sudo systemctl restart ralph-engine  # Restart"
echo "  sudo systemctl stop ralph-engine     # Stop"
echo "  sudo journalctl -u ralph-engine -f   # View logs"
echo "  tail -f ~/live/ralph-trades-v3/engine/engine.log  # Application logs"
echo "═══════════════════════════════════════════════════════════════════════════"
