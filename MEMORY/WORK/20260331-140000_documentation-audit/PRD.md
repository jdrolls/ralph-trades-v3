---
task: Documentation audit and sync to V5.1.1 reality
slug: 20260331-140000_documentation-audit
effort: extended
phase: complete
progress: 18/18
mode: algorithm
started: 2026-03-31T14:00:00Z
updated: 2026-03-31T14:00:00Z
---

## Context

Full documentation audit triggered by /UpdateDocs. Three exploration agents confirmed massive drift: most docs describe V3-V4.0 while codebase is V5.1.1 with V4.1 CrossTrade, live executor, dual-mode engine.

### Key Gaps
- No CrossTrade integration docs (V4.1 — primary execution path)
- No live executor operational docs (signal loop, fill detection, NinjaTrader data subscriptions)
- Version headers outdated across 6+ files
- RUNBOOK missing V4.1 live trading operations
- KNOWN_ISSUES missing today's bugs (failure pause, NT data subscriptions)
- APEX_INTEGRATION.md explicitly marked legacy but not archived

### Risks
- Over-scoping: touching every file leads to massive diff. Focus on highest-impact updates.
- Content accuracy: must verify against actual code, not memory.

## Criteria

- [x] ISC-1: INDEX.md updated to V5.1.1 with correct feature matrix
- [x] ISC-2: INDEX.md navigation includes CrossTrade and live executor docs
- [x] ISC-3: RUNBOOK.md includes V4.1 live executor operations section
- [x] ISC-4: RUNBOOK.md includes CrossTrade troubleshooting
- [x] ISC-5: RUNBOOK.md includes health check script documentation
- [x] ISC-6: KNOWN_ISSUES.md includes failure pause bug (found today)
- [x] ISC-7: KNOWN_ISSUES.md includes NinjaTrader data subscription issue
- [x] ISC-8: INFRASTRUCTURE.md version header updated to V5.1.1
- [x] ISC-9: INFRASTRUCTURE.md includes CrossTrade service architecture
- [x] ISC-10: DATABASE_REFERENCE.md version header updated
- [x] ISC-11: DATABASE_REFERENCE.md explains V5.1 dual-mode score semantics
- [x] ISC-12: PROJECT_OVERVIEW.md version header consistent
- [x] ISC-13: QUICKSTART.md updated with live trading quick reference
- [x] ISC-14: IBKR_DATA_INTEGRATION.md checklist items updated
- [x] ISC-15: APEX_INTEGRATION.md moved to archive
- [x] ISC-16: AGENTS.md updated with V4.1 CrossTrade and health check changes
- [x] ISC-17: CLAUDE.md updated with today's fixes (failure pause, health check V4.1)
- [x] ISC-18: STRATEGY_PAGE.md note about V5 scoring changes

## Decisions

- Focus on RUNBOOK, KNOWN_ISSUES, INDEX, INFRASTRUCTURE as highest impact
- Leave EXTENDING.md and RALPH_5.0_PRD.md as-is (correct for their purpose)
- Archive APEX_INTEGRATION.md rather than delete

## Verification

(populated during VERIFY phase)
