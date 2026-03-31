---
task: Synchronize documentation with V5.1.1 codebase
slug: 20260327-updatedocs
effort: Extended
phase: execute
progress: 10/10
mode: algorithm
started: 2026-03-27T00:00:00Z
updated: 2026-03-27T00:00:00Z
---

## Context

Documentation audit revealed specific gaps: missing API endpoint docs, version mismatch, duplicate root files, stale PRD statuses.

## Criteria

- [x] ISC-1: API_REFERENCE.md documents /api/live/strategies/:id/stats endpoint
- [x] ISC-2: Health endpoint version updated to 5.1.1 in api/src/index.ts
- [x] ISC-3: QUICKSTART.md version updated from V4.0.4 to V5.1.1
- [x] ISC-4: Duplicate .md files removed from repo root (15 files)
- [x] ISC-5: PRD_V4.md archived to docs/archive/plans/
- [x] ISC-6: V4_ROADMAP.md archived to docs/archive/plans/
- [x] ISC-7: RALPH_5.0_PRD.md status updated to IMPLEMENTED
- [x] ISC-8: AGENTS.md updated with strategy detail page feature
- [x] ISC-9: CLAUDE.md updated with strategy detail page gotcha (#15)
- [x] ISC-10: Root README.md points to docs/ and AGENTS.md

## Decisions

## Verification
