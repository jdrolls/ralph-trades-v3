#!/bin/bash
# Cleanup stray Ralph engine coordinator processes before engine (re)start.
#
# Called from ralph-engine.service ExecStartPre.
#
# IMPORTANT: The previous inline ExecStartPre bash wrapper's own command line
# contained the literal string 'src.coordinator', which made pkill -f match
# its own parent bash process, killing it before the real pkill could run.
# Keeping the kill pattern out of this script's argv (script is invoked by
# path, not by string) avoids that self-kill crash loop.

set -u

PATTERN='python.*-m[[:space:]]src\.coordinator'
PROCESS_USER="${RALPH_COORDINATOR_USER:-$(id -u)}"

# First pass: polite SIGTERM
pgrep -u "$PROCESS_USER" -f "$PATTERN" | while read -r pid; do
    # Don't kill ourselves or our parent shell
    if [[ "$pid" != "$$" && "$pid" != "$PPID" ]]; then
        kill -TERM "$pid" 2>/dev/null || true
    fi
done

sleep 5

# Second pass: SIGKILL anything still alive
pgrep -u "$PROCESS_USER" -f "$PATTERN" | while read -r pid; do
    if [[ "$pid" != "$$" && "$pid" != "$PPID" ]]; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
done

exit 0
