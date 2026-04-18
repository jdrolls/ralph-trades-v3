---
task: Prevent zombie coordinator accumulation on engine restart
slug: 20260416-prevent-zombie-coordinators
effort: Standard
phase: complete
progress: 10/10
mode: ALGORITHM
started: 2026-04-16T00:00:00Z
updated: 2026-04-16T00:00:00Z
---

## Context

13 zombie coordinator processes accumulated on the VPS (Apr 11–13), each running --workers 12, causing load average 22 and dashboard timeouts. Root cause: coordinators started outside systemd's cgroup tracking (likely via restart_all.sh nohup pattern or manual starts) were never killed on subsequent restarts.

KillMode=control-group is already set — so systemd-managed restarts kill all tracked processes. The gap is: processes started outside systemd escape cgroup tracking entirely.

Three-layer defense:
1. ExecStartPre in service file — kills any stray coordinators before starting (catches escaped processes)
2. ibkr_backfill.py restart_engine() — replace sleep(3) with pgrep wait loop (matches weekend_winner_refresh.sh pattern which already does this correctly)
3. restart_all.sh — add pkill before engine start to neutralize any stray processes

## Criteria

- [x] ISC-1: Service file has ExecStartPre that kills stray coordinators
- [x] ISC-2: ExecStartPre always exits 0 (never blocks service start)
- [x] ISC-3: ibkr_backfill.py restart_engine() waits for processes to die after stop
- [x] ISC-4: ibkr_backfill.py falls back to SIGKILL if processes linger >60s
- [x] ISC-5: restart_all.sh kills stray coordinators before engine start
- [x] ISC-6: Service file deployed to VPS and daemon-reload run
- [x] ISC-7: Service file change does not disrupt currently-running coordinator
- [x] ISC-8: CLAUDE.md updated with the zombie prevention pattern
- [x] ISC-9: Local service file matches VPS service file after deploy
- [x] ISC-10: No existing coordinator process killed by the deploy (non-destructive)

## Decisions

## Verification
