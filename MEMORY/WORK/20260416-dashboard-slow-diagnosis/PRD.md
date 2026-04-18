---
task: Diagnose slow Ralph dashboard loading
slug: 20260416-dashboard-slow-diagnosis
effort: Extended
phase: execute
progress: 0/16
mode: ALGORITHM
started: 2026-04-16T00:00:00Z
updated: 2026-04-16T00:00:00Z
---

## Context

Jonathan reports the Ralph dashboard at https://ralph.rhds.dev is loading very slowly. Need to investigate the engine, dashboard service, API service, and system resources (CPU, RAM, disk) on the VPS to identify the root cause.

The system is a 3-tier stack: Python engine → PostgreSQL → Bun/Hono API (port 4000) → Next.js dashboard (port 3000). Dashboard is a static Next.js build that polls the API every 30-60s.

## Criteria

- [x] ISC-1: VPS CPU utilization measured and reported
- [x] ISC-2: VPS RAM utilization measured and reported
- [x] ISC-3: VPS disk I/O and disk space measured and reported
- [x] ISC-4: ralph-engine service status confirmed (running/stopped/degraded)
- [x] ISC-5: ralph-api service status confirmed (running/stopped/degraded)
- [x] ISC-6: ralph-dashboard service status confirmed (running/stopped/degraded)
- [x] ISC-7: Worker count verified (expect 17: 1 coordinator + 16 workers)
- [x] ISC-8: API response time measured via curl timing
- [x] ISC-9: Dashboard process memory usage measured
- [x] ISC-10: PostgreSQL query performance checked (slow queries, connections)
- [ ] ISC-11: Engine log checked for errors or warnings in last 30 min
- [x] ISC-12: API log checked for errors or slow request patterns
- [ ] ISC-13: Network latency to VPS measured
- [x] ISC-14: Root cause identified and stated clearly
- [x] ISC-15: Specific fix or recommendation provided for root cause
- [x] ISC-16: Any secondary issues noted even if not primary cause

## Decisions

Root causes identified (ordered by severity):
1. **13 zombie coordinator processes** — each with `--workers 12` (156 Python workers total). Load average: 22.44 on 16 cores. 
2. **Syncthing at 69% CPU** — PID 1324, unrelated to Ralph but stealing a full CPU core.
3. **/api/live/strategies times out (8.8s, returns 000)** — DB overwhelmed by zombie workers doing COUNT(*) on 46GB runs table.
4. **Dashboard ECONNRESET** — Next.js server timing out waiting for API responses.

## Verification
