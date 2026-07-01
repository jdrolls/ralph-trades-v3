#!/usr/bin/env python3
"""
One-time backfill wrapper around firm_score_worker.py.

Runs with no time cap and --run-mode=backfill so the telemetry row is
distinguishable from nightly sweeps. Intended to be kicked off in tmux
on the VPS and left running for however many hours/days it takes.

Typical usage:
    ssh ralph-discovery 'tmux new-session -d -s firm-backfill \
        "cd ~/live/ralph-trades-v3/engine && \
         ../scripts/run-firm-score.sh --max-hours 999 --run-mode backfill \
         2>&1 | tee ~/logs/firm-backfill-$(date +%Y%m%d).log"'

Then `ssh ralph-discovery 'tmux attach -t firm-backfill'` to watch.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

# Simple shim: delegate to the worker with backfill defaults.
if __name__ == "__main__":
    from firm_score_worker import main
    # Inject sensible backfill defaults if the user didn't set them.
    if "--max-hours" not in sys.argv:
        sys.argv += ["--max-hours", "999"]
    if "--run-mode" not in sys.argv:
        sys.argv += ["--run-mode", "backfill"]
    main()
